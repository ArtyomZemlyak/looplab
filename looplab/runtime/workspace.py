"""Private source snapshots and explicit Git promotion without source Git writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
import re
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

from looplab.adapters.artifacts.local_cas import atomic_file, file_chunks, open_regular
from looplab.protocol.dto import WorkspaceSnapshot, content_digest
from looplab.protocol.errors import ErrorCode, ProtocolError


def relative_path(value: str) -> PurePosixPath:
    if (
        not isinstance(value, str) or not value or "\\" in value or "\0" in value
        or PurePosixPath(value).is_absolute() or ".." in PurePosixPath(value).parts
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected a workspace-relative path")
    return PurePosixPath(value)


def contained_path(root: Path, value: str) -> Path:
    relative = relative_path(value)
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Workspace paths cannot traverse symbolic links")
    return current


def tree_entries(root: Path, *, excluded: frozenset[Path] = frozenset()) -> Iterator[tuple[Path, bool]]:
    """Yield regular files and real directories in a stable traversal order."""
    for item in sorted(root.iterdir()):
        if item in excluded:
            continue
        mode = item.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield item, True
            yield from tree_entries(item, excluded=excluded)
        elif stat.S_ISREG(mode):
            yield item, False
        else:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, f"Unsupported snapshot entry: {item.name}")


@contextmanager
def _new_workspace(path: Path) -> Iterator[None]:
    """Reserve a fresh directory and clean it up if preparation fails."""
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield
    except BaseException as error:
        try:
            shutil.rmtree(path)
        except OSError as cleanup_error:
            error.add_note(f"Could not remove partial workspace {path}: {cleanup_error}")
        raise


SKILL_FILE_LIMIT = 64 * 1024
SKILL_TREE_LIMIT = 256 * 1024
_SKILL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


def git_provenance(root: Path, *, timeout_s: float = 5.0) -> dict:
    """Capture branch, commit and dirty status in one bounded Git invocation."""
    unknown = {"git_head_sha": None, "git_branch": None, "git_dirty": None}
    if not (root / ".git").exists():
        return unknown
    try:
        raw = _git(
            root, "status", "--porcelain=v2", "--branch", "-z",
            "--untracked-files=normal", "--ignore-submodules=all",
            read_only=True, timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return unknown
    head = branch = None
    dirty = False
    for part in raw.split(b"\0"):
        if part.startswith(b"# branch.oid "):
            value = part[len(b"# branch.oid "):].decode("ascii", "replace")
            if re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value):
                head = value
        elif part.startswith(b"# branch.head "):
            value = os.fsdecode(part[len(b"# branch.head "):])
            if value != "(detached)":
                branch = value
        elif part and not part.startswith(b"# "):
            dirty = True
    return {"git_head_sha": head, "git_branch": branch, "git_dirty": dirty}


def _skill_error(reason: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, reason)


def project_skill_files(root: Path) -> dict[str, bytes]:
    """Read only bounded declarative files, without following symbolic links."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise _skill_error("Expected a real workspace directory")
    root = root.resolve(strict=True)
    skill_root = contained_path(root, ".looplab/skills")
    if not skill_root.exists():
        return {}
    if not skill_root.is_dir():
        raise _skill_error("The skills root must be a directory")
    result: dict[str, bytes] = {}
    total = 0
    for directory in sorted(skill_root.iterdir()):
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise _skill_error("Symbolic links are forbidden in project skills")
        if not stat.S_ISDIR(info.st_mode) or not _SKILL_ID.fullmatch(directory.name):
            raise _skill_error("Expected a valid project skill directory")
        for path, is_dir in tree_entries(directory):
            relative = path.relative_to(root).as_posix()
            checked = contained_path(root, relative)
            if checked.resolve(strict=True) != checked or not checked.is_relative_to(skill_root):
                raise _skill_error("Project skill escaped the workspace")
            if is_dir:
                if path.name.lower() in {".git", ".looplab"}:
                    raise _skill_error("Nested metadata is forbidden in project skills")
                continue
            if path.suffix not in {".md", ".json"}:
                continue
            with open_regular(checked) as stream:
                start = os.fstat(stream.fileno())
                if not stat.S_ISREG(start.st_mode) or start.st_size > SKILL_FILE_LIMIT:
                    raise _skill_error("Project skill file exceeds 64 KiB")
                data = stream.read(SKILL_FILE_LIMIT + 1)
                end = os.fstat(stream.fileno())
            if len(data) > SKILL_FILE_LIMIT or len(data) != start.st_size:
                raise _skill_error("Project skill file exceeded its declared size")
            def identity(s: os.stat_result) -> tuple[int, int, int, int, int]:
                return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            if identity(start) != identity(end) or identity(end) != identity(checked.lstat()):
                raise _skill_error("Project skill changed during snapshot")
            total += len(data)
            if total > SKILL_TREE_LIMIT:
                raise _skill_error("Project skills exceed 256 KiB")
            result[relative] = data
    return result


def _copy_skills(destination: Path, files: dict[str, bytes]) -> list[tuple[str, str, bool]]:
    entries = []
    directories = set()
    for name, data in sorted(files.items()):
        relative = relative_path(name)
        for parent in reversed(relative.parents):
            if parent == PurePosixPath(".") or parent in directories:
                continue
            (destination / parent).mkdir(exist_ok=True)
            directories.add(parent)
            entries.append((parent.as_posix(), "directory", False))
        target = destination / relative
        with target.open("xb") as stream:
            stream.write(data)
        target.chmod(0o644)
        entries.append((name, sha256(data).hexdigest(), False))
    return entries


def _snapshot_file(path: Path, target: Path, name: str) -> tuple[str, str, bool]:
    """Copy and hash one source file, checking that it stayed stable."""
    hashed = sha256()
    with open_regular(path) as old, target.open("xb") as new:
        before = os.fstat(old.fileno())
        executable = bool(before.st_mode & stat.S_IXUSR)
        for chunk in file_chunks(old):
            hashed.update(chunk)
            new.write(chunk)
        after = os.fstat(old.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns
        ):
            raise OSError(f"Source changed while taking a snapshot: {name}")
    target.chmod(0o755 if executable else 0o644)
    return name, hashed.hexdigest(), executable


def snapshot_workspace(
    source: Path, destination: Path, *, excluded: frozenset[Path] = frozenset(),
    forbid_dirty_git: bool = False,
) -> WorkspaceSnapshot:
    """Capture working bytes and optional Git provenance without changing the source."""
    source, destination = Path(source), Path(destination)
    provenance = git_provenance(source)
    if forbid_dirty_git and provenance["git_dirty"] is True:
        raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "A clean Git workspace is required")
    skills = project_skill_files(source)
    source_root = source.resolve()
    destination_root = destination.resolve()
    if destination_root.is_relative_to(source_root):
        excluded |= {source / destination_root.relative_to(source_root)}
    entries = tree_entries(source, excluded=excluded | {source / ".git", source / ".looplab"})
    identity: list[tuple[str, str, bool]] = []
    with _new_workspace(destination):
        for path, is_dir in entries:
            name = path.relative_to(source).as_posix()
            target = destination / name
            if is_dir:
                target.mkdir()
                identity.append((name, "directory", False))
            else:
                identity.append(_snapshot_file(path, target, name))
        identity.extend(_copy_skills(destination, skills))
        return WorkspaceSnapshot(content_digest(identity), **provenance)


def snapshot_tree(
    source: Path, destination: Path, *, excluded: frozenset[Path] = frozenset(),
    forbid_dirty_git: bool = False,
) -> str:
    """Preserve the original digest-only snapshot API."""
    return snapshot_workspace(
        source, destination, excluded=excluded, forbid_dirty_git=forbid_dirty_git,
    ).source_digest


def _git(
    root: Path, *args: str, data: bytes | None = None, index: Path | None = None,
    read_only: bool = False, allow_no_match: bool = False,
    timeout: float = 30.0,
) -> bytes:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="LoopLab", GIT_AUTHOR_EMAIL="looplab@localhost",
               GIT_COMMITTER_NAME="LoopLab", GIT_COMMITTER_EMAIL="looplab@localhost",
               GIT_AUTHOR_DATE="2000-01-01T00:00:00+00:00", GIT_COMMITTER_DATE="2000-01-01T00:00:00+00:00")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    proc = subprocess.run(
        ("git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", "-C", str(root), *args),
        input=data, capture_output=True, env=env, check=False, timeout=timeout,
    )
    if proc.returncode and not (allow_no_match and proc.returncode == 1):
        operation = "read source repository" if read_only else "update private repository"
        raise OSError(f"Could not {operation}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def _index_tree(root: Path, index: Path) -> str:
    rows: list[bytes] = []
    from itertools import chain

    skills = project_skill_files(root)
    paths = chain(
        tree_entries(root, excluded=frozenset({root / ".git", root / ".looplab"})),
        ((root / name, False) for name in sorted(skills)),
    )
    for path, is_dir in paths:
        if is_dir:
            continue
        relative = path.relative_to(root)
        if any(part.lower() == ".git" for part in relative.parts):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Nested Git metadata is outside the snapshot surface")
        digest = _git(root, "hash-object", "-w", "--no-filters", "--", relative.as_posix()).strip()
        mode = b"100755" if path.stat().st_mode & stat.S_IXUSR else b"100644"
        rows.append(mode + b" " + digest + b"\t" + os.fsencode(relative.as_posix()) + b"\0")
    _git(root, "read-tree", "--empty", index=index)
    _git(root, "update-index", "-z", "--index-info", data=b"".join(rows), index=index)
    return _git(root, "write-tree", index=index).decode().strip()


@dataclass(frozen=True, slots=True)
class PrivateWorkspace:
    source: Path
    path: Path
    base_commit: str
    git_head_sha: str | None = None
    git_branch: str | None = None
    git_dirty: bool | None = None


def materialize_workspace(
    source: str | os.PathLike[str], name: str, *, root: str | os.PathLike[str] | None = None,
    forbid_dirty_git: bool = False,
) -> PrivateWorkspace:
    """Snapshot the working bytes of tracked and non-ignored untracked source files."""
    source = Path(source).resolve(strict=True)
    if relative_path(name).parts != (name,) or name.lower() == ".git":
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "A single workspace name is required")
    top = Path(os.fsdecode(_git(source, "rev-parse", "--show-toplevel", read_only=True).rstrip(b"\n"))).resolve()
    if top != source:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Workspace source must be the repository root")
    if root is None:
        managed = contained_path(source, ".looplab/worktrees")
        ignored = _git(source, "check-ignore", "--no-index", ".looplab/worktrees/",
                       read_only=True, allow_no_match=True)
        if not ignored:
            managed = source.parent / ".looplab" / "worktrees" / content_digest(str(source))[:16]
    else:
        managed = Path(root).resolve()
    git_dir = Path(os.fsdecode(_git(source, "rev-parse", "--absolute-git-dir", read_only=True).rstrip(b"\n")))
    common = Path(os.fsdecode(_git(source, "rev-parse", "--git-common-dir", read_only=True).rstrip(b"\n")))
    if any(part.lower() == ".git" for part in managed.parts) or any(
        managed.is_relative_to((source / directory).resolve()) for directory in (git_dir, common)
    ):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Workspace root cannot be in Git metadata")
    if managed.is_relative_to(source):
        if not managed.is_relative_to(source / ".looplab" / "worktrees"):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "In-repository workspaces belong under .looplab/worktrees")
        ignored = _git(source, "check-ignore", "--no-index", (managed / name).relative_to(source).as_posix() + "/",
                       read_only=True, allow_no_match=True)
        if not ignored:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "In-repository workspace path must be ignored")
    provenance = git_provenance(source)
    if forbid_dirty_git and provenance["git_dirty"] is True:
        raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "A clean Git workspace is required")
    skills = project_skill_files(source)
    listed = _git(source, "ls-files", "--cached", "--others", "--exclude-standard", "-z", read_only=True)
    destination = managed / name
    with _new_workspace(destination):
        for encoded in sorted(set(listed.split(b"\0")) - {b""}):
            member = os.fsdecode(encoded)
            if any(part.lower() in {".git", ".looplab"} for part in relative_path(member).parts):
                continue
            original = contained_path(source, member)
            if not original.exists():
                continue  # Tracked file deleted from the source working tree.
            target = destination / member
            with open_regular(original) as stream:
                executable = bool(os.fstat(stream.fileno()).st_mode & stat.S_IXUSR)
                atomic_file(target, file_chunks(stream), 0o755 if executable else 0o644)
        _copy_skills(destination, skills)
        _git(destination, "init", "--quiet", "--initial-branch=looplab-private")
        tree = _index_tree(destination, destination / ".git" / "index")
        base = _git(destination, "commit-tree", tree, "-m", "LoopLab source snapshot").decode().strip()
        _git(destination, "update-ref", "refs/heads/looplab-private", base)
    return PrivateWorkspace(source, destination, base, **provenance)


def _promotion_target(workspace: PrivateWorkspace, destination: str | os.PathLike[str]) -> Path:
    path = Path(destination).absolute()
    parent = path.parent.resolve()
    if (parent.is_relative_to(workspace.source) and not parent.is_relative_to(workspace.source / ".looplab")
            or any(part.lower() == ".git" for part in (*parent.parts, path.name.lower()))):
        raise ProtocolError(
            ErrorCode.INVALID_REQUEST, "Export destination must be outside the source checkout or in .looplab",
        )
    return parent / path.name


def export_patch(workspace: PrivateWorkspace, destination: str | os.PathLike[str]) -> Path:
    """Export a binary-capable Git patch against the captured working-tree baseline."""
    path = _promotion_target(workspace, destination)
    with TemporaryDirectory(dir=workspace.path / ".git") as temp:
        index = Path(temp) / "index"
        _index_tree(workspace.path, index)
        patch = _git(workspace.path, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                     "--no-textconv", workspace.base_commit, index=index)
    atomic_file(path, (patch,))
    return path


def export_bundle(workspace: PrivateWorkspace, destination: str | os.PathLike[str]) -> Path:
    """Export the baseline and a promotion commit as a self-contained Git bundle."""
    path = _promotion_target(workspace, destination)
    with TemporaryDirectory(dir=workspace.path / ".git") as temp:
        temporary = Path(temp)
        tree = _index_tree(workspace.path, temporary / "index")
        commit = _git(workspace.path, "commit-tree", tree, "-p", workspace.base_commit,
                      "-m", "LoopLab workspace changes").decode().strip()
        # A content-derived ref allows concurrent exports of different trees.
        ref = f"refs/heads/looplab-export/{commit}"
        _git(workspace.path, "update-ref", ref, commit)
        bundle = temporary / "export.bundle"
        _git(workspace.path, "bundle", "create", str(bundle), ref)
        with open_regular(bundle) as source:
            atomic_file(path, file_chunks(source))
    return path
