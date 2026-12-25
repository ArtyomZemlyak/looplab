"""Private source snapshots and explicit Git promotion without source Git writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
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


_SECRET_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})


def _is_untracked_secret(rel_posix: str) -> bool:
    """Block accidental capture of untracked secret files (.env, PEM/key/p12, SSH keys, credentials)."""
    base = PurePosixPath(rel_posix).name.lower()
    if base in _SECRET_TEMPLATES:
        return False
    return (
        base in {".env", ".envrc", ".netrc", "credentials.json", "id_rsa", "id_ed25519", "id_ecdsa"}
        or base.startswith(".env.")
        or base.endswith((".pem", ".key", ".p12"))
    )


def tree_entries(root: Path, *, excluded: frozenset[Path] = frozenset()) -> Iterator[tuple[Path, bool]]:
    """Yield regular files and real directories in a stable traversal order, skipping symlinks."""
    for item in sorted(root.iterdir()):
        if item in excluded:
            continue
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            continue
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


def _inside_git(root: Path) -> bool:
    """A broken Git marker must not silently turn a repository into a plain directory."""
    root = Path(root).absolute()
    for parent in (root, *root.parents):
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


def checked_git_provenance(root: Path, *, forbid_dirty_git: bool = False) -> dict:
    root = Path(root)
    inside = _inside_git(root)
    result = git_provenance(root)
    if inside and forbid_dirty_git and result["git_dirty"] is not False:
        raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "A verified clean Git workspace is required")
    if inside:
        try:
            index = _git(root, "ls-files", "--stage", "-z", "--", ".", read_only=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            if forbid_dirty_git:
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED, "Git index could not be verified",
                ) from error
        else:
            if any(row.startswith(b"160000 ") for row in index.split(b"\0")):
                raise ProtocolError(
                    ErrorCode.ADMISSION_REFUSED,
                    "Git submodules require a separately materialized source snapshot",
                )
    return result


@contextmanager
def directory_fd(path: Path) -> Iterator[int]:
    """Open every directory component without following symbolic links."""
    path = Path(path)
    if ".." in path.parts:
        raise ValueError("Parent traversal is forbidden")
    path = path.absolute()
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("Descriptor-relative directory traversal is unavailable")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def secure_regular(path: Path) -> Iterator:
    """Pin the parent and file descriptors and recheck the pathname on exit."""
    path = Path(path).absolute()
    if not path.name or ".." in path.parts:
        raise ValueError("Expected a regular file path")
    with directory_fd(path.parent) as parent:
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Expected a regular file without symbolic links")
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path.name, flags, dir_fd=parent)
        with os.fdopen(descriptor, "rb", buffering=0) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _file_identity(before) != _file_identity(opened):
                raise ValueError("File changed before opening")
            yield stream
            after = os.fstat(stream.fileno())
            if _file_identity(opened) != _file_identity(after):
                raise ValueError("File changed while reading")
            with directory_fd(path.parent) as checked_parent:
                final = os.stat(path.name, dir_fd=checked_parent, follow_symlinks=False)
                if _file_identity(after) != _file_identity(final):
                    raise ValueError("File path changed while reading")


def git_provenance(root: Path, *, timeout_s: float = 5.0) -> dict:
    """Capture branch, commit and dirty status in one bounded Git invocation."""
    unknown = {"git_head_sha": None, "git_branch": None, "git_dirty": None}
    if not _inside_git(root):
        return unknown
    try:
        raw = _git(
            root, "status", "--porcelain=v2", "--branch", "-z",
            "--untracked-files=normal", "--ignore-submodules=none",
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
    if not raw or b"# branch.oid " not in raw or b"# branch.head " not in raw:
        return unknown
    return {"git_head_sha": head, "git_branch": branch, "git_dirty": dirty}


def _skill_error(reason: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, reason)


def project_skill_files(root: Path) -> dict[str, bytes]:
    """Read declarative project skills with bounded traversal and descriptor-relative I/O."""
    root = Path(root).absolute()
    result: dict[str, bytes] = {}
    total = 0
    count = 0
    skill_root = root / ".looplab" / "skills"

    def invalid_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant {value}")

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        values = {}
        for key, value in pairs:
            if key in values:
                raise ValueError("Duplicate project skill JSON key")
            values[key] = value
        return values

    def scan(directory: Path, depth: int) -> None:
        nonlocal count, total
        if depth > 12:
            raise _skill_error("Project skills exceed the directory depth limit")
        with directory_fd(directory) as descriptor:
            start = os.fstat(descriptor)
            names = []
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    count += 1
                    if count > 1024:
                        raise _skill_error("Project skills exceed the entry limit")
                    names.append(entry.name)
            for name in sorted(names):
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                path = directory / name
                if stat.S_ISLNK(info.st_mode):
                    raise _skill_error("Symbolic links are forbidden in project skills")
                if depth == 0 and (
                    not stat.S_ISDIR(info.st_mode) or not _SKILL_ID.fullmatch(name)
                ):
                    raise _skill_error("Expected a valid project skill directory")
                if stat.S_ISDIR(info.st_mode):
                    if name.lower() in {".git", ".looplab"}:
                        raise _skill_error("Nested metadata is forbidden in project skills")
                    scan(path, depth + 1)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise _skill_error("Project skills require regular files")
                if path.suffix not in {".md", ".json"}:
                    continue
                if info.st_size > SKILL_FILE_LIMIT or total + info.st_size > SKILL_TREE_LIMIT:
                    raise _skill_error("Project skill byte limit exceeded")
                with secure_regular(path) as stream:
                    opened = os.fstat(stream.fileno())
                    if _file_identity(opened) != _file_identity(info):
                        raise _skill_error("Project skill changed before reading")
                    data = stream.read(SKILL_FILE_LIMIT + 1)
                if len(data) != info.st_size or len(data) > SKILL_FILE_LIMIT:
                    raise _skill_error("Project skill exceeded its declared size")
                text = data.decode("utf-8-sig")
                if "\0" in text:
                    raise _skill_error("NUL is forbidden in declarative skills")
                if path.suffix == ".json":
                    json.loads(text, parse_constant=invalid_constant, object_pairs_hook=unique_object)
                total += len(data)
                if total > SKILL_TREE_LIMIT:
                    raise _skill_error("Project skills exceed 256 KiB")
                result[path.relative_to(root).as_posix()] = data
            end = os.fstat(descriptor)
            if _file_identity(start) != _file_identity(end):
                raise _skill_error("Project skill directory changed while reading")

    try:
        with directory_fd(root):
            pass
        try:
            with directory_fd(skill_root):
                pass
        except FileNotFoundError:
            return {}
        scan(skill_root, 0)
    except (OSError, ValueError, UnicodeError, RecursionError) as error:
        raise _skill_error("Invalid, unreadable or unsafe project skill") from error
    return result


def project_evaluators_file(source: Path) -> dict[str, bytes]:
    """Read optional declarative .looplab/evaluators.yaml safely without capturing runtime state dirs."""
    root = Path(source)
    cfg_dir = root / ".looplab"
    eval_path = cfg_dir / "evaluators.yaml"
    try:
        with directory_fd(root):
            pass
        with directory_fd(cfg_dir):
            pass
        if not eval_path.exists():
            return {}
        with secure_regular(eval_path) as stream:
            data = stream.read(SKILL_TREE_LIMIT + 1)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, ProtocolError):
        return {}
    if len(data) > SKILL_TREE_LIMIT:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, ".looplab/evaluators.yaml exceeds 256 KiB snapshot limit")
    return {".looplab/evaluators.yaml": data}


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


def _git_snapshot_filters(source: Path) -> tuple[frozenset[Path], frozenset[str]]:
    """Return gitignored paths to exclude and explicitly tracked relative POSIX paths."""
    if not _inside_git(source):
        return frozenset(), frozenset()
    ignored_paths: set[Path] = set()
    tracked_files: set[str] = set()
    try:
        ignored_raw = _git(
            source, "ls-files", "--others", "-i", "--exclude-standard", "--directory", "-z", "--", ".",
            read_only=True, timeout=15,
        )
        for row in ignored_raw.split(b"\0"):
            if not row:
                continue
            rel = os.fsdecode(row).rstrip("/")
            if rel:
                ignored_paths.add(source / rel)
        tracked_raw = _git(source, "ls-files", "--cached", "-z", "--", ".", read_only=True, timeout=15)
        for row in tracked_raw.split(b"\0"):
            if row:
                tracked_files.add(PurePosixPath(os.fsdecode(row)).as_posix())
    except (OSError, subprocess.SubprocessError) as error:
        if isinstance(error, OSError) and "not a git repository" in str(error).lower():
            return frozenset(), frozenset()
        raise ProtocolError(
            ErrorCode.ADMISSION_REFUSED,
            "Git index query failed or timed out while building workspace snapshot filters; "
            "retry on a responsive local filesystem",
            retryable=True,
        ) from error
    return frozenset(ignored_paths), frozenset(tracked_files)


def snapshot_workspace(
    source: Path, destination: Path, *, excluded: frozenset[Path] = frozenset(),
    forbid_dirty_git: bool = False,
) -> WorkspaceSnapshot:
    """Capture working bytes and optional Git provenance without changing the source."""
    source, destination = Path(source), Path(destination)
    provenance = checked_git_provenance(source, forbid_dirty_git=forbid_dirty_git)
    skills = {**project_skill_files(source), **project_evaluators_file(source)}
    source_root = source.resolve()
    destination_root = destination.resolve()
    if destination_root.is_relative_to(source_root):
        excluded |= {source / destination_root.relative_to(source_root)}
    git_ignored, git_tracked = _git_snapshot_filters(source)
    all_excluded = excluded | git_ignored | {source / ".git", source / ".looplab"}
    for rel in sorted(git_tracked):
        candidate = source / rel
        if any(parent in all_excluded for parent in (candidate, *candidate.parents)):
            continue
        try:
            if stat.S_ISLNK(candidate.lstat().st_mode):
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST,
                    f"Tracked Git symbolic link cannot be snapshotted safely: {rel} "
                    "(replace with a regular file or untrack/exclude it)",
                )
        except FileNotFoundError:
            continue
    entries = tree_entries(source, excluded=all_excluded)
    identity: list[tuple[str, str, bool]] = []
    with _new_workspace(destination):
        for path, is_dir in entries:
            name = path.relative_to(source).as_posix()
            if not is_dir and name not in git_tracked and _is_untracked_secret(name):
                continue
            target = destination / name
            if is_dir:
                target.mkdir()
                identity.append((name, "directory", False))
            else:
                identity.append(_snapshot_file(path, target, name))
        identity.extend(_copy_skills(destination, skills))
        if forbid_dirty_git and checked_git_provenance(source, forbid_dirty_git=True) != provenance:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Git provenance changed during capture")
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

    skills = {**project_skill_files(root), **project_evaluators_file(root)}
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
    provenance = checked_git_provenance(source, forbid_dirty_git=forbid_dirty_git)
    skills = {**project_skill_files(source), **project_evaluators_file(source)}
    listed = _git(source, "ls-files", "--cached", "--others", "--exclude-standard", "-z", read_only=True)
    tracked_raw = _git(source, "ls-files", "--cached", "-z", read_only=True)
    git_tracked = {PurePosixPath(os.fsdecode(row)).as_posix() for row in tracked_raw.split(b"\0") if row}
    destination = managed / name
    with _new_workspace(destination):
        for encoded in sorted(set(listed.split(b"\0")) - {b""}):
            member = os.fsdecode(encoded)
            rel_posix = relative_path(member).as_posix()
            if any(part.lower() in {".git", ".looplab"} for part in relative_path(member).parts):
                continue
            if rel_posix not in git_tracked and _is_untracked_secret(rel_posix):
                continue
            original = contained_path(source, member)
            if original.is_symlink():
                if rel_posix in git_tracked:
                    raise ProtocolError(
                        ErrorCode.INVALID_REQUEST,
                        f"Tracked Git symbolic link cannot be snapshotted safely: {rel_posix} "
                        "(replace the symlink with a regular file or untrack it)",
                    )
                continue
            if not original.exists():
                continue  # Tracked file deleted in the source working tree.
            target = destination / member
            with open_regular(original) as stream:
                executable = bool(os.fstat(stream.fileno()).st_mode & stat.S_IXUSR)
                atomic_file(target, file_chunks(stream), 0o755 if executable else 0o644)
        _copy_skills(destination, skills)
        if forbid_dirty_git and checked_git_provenance(source, forbid_dirty_git=True) != provenance:
            raise ProtocolError(ErrorCode.ADMISSION_REFUSED, "Git provenance changed during capture")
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


_INLINE_ABS_PATH = re.compile(r"""(?:^|[\s"'=:(;])(/(?:[^\s"'`;|&()<>])+)""")


def _git_root(path: Path) -> Path | None:
    current = Path(path).resolve()
    for parent in (current, *current.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _path_inside(candidate: Path, root: Path) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        resolved = candidate
    return resolved == root or resolved.is_relative_to(root)


def lint_stage_argv_paths(stages: object, workspace: Path) -> list[dict[str, str]]:
    """Detect absolute paths inside the mutable live workspace/Git tree that bypass the frozen snapshot."""
    ws_root = Path(workspace).resolve()
    roots = [ws_root]
    git_root = _git_root(ws_root)
    if git_root is not None and git_root != ws_root:
        roots.append(git_root)
    violations: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for stage in stages:
        stage_id = getattr(stage, "stage_id", str(stage))
        argv = getattr(stage, "argv", ()) or ()
        for arg in argv:
            if not isinstance(arg, str) or not arg:
                continue
            candidates: list[str] = []
            if arg.startswith("/"):
                candidates.append(arg)
            else:
                if "=" in arg:
                    _, _, rhs = arg.partition("=")
                    if rhs.startswith("/"):
                        candidates.append(rhs)
                for match in _INLINE_ABS_PATH.finditer(arg):
                    candidates.append(match.group(1))
            for raw_token in candidates:
                cleaned = raw_token.rstrip(".,;:'\"")
                if not cleaned.startswith("/"):
                    continue
                target = Path(cleaned)
                for root in roots:
                    if _path_inside(target, root):
                        key = (stage_id, cleaned)
                        if key in seen:
                            break
                        seen.add(key)
                        try:
                            rel = target.resolve().relative_to(ws_root).as_posix()
                        except ValueError:
                            rel = target.name or "."
                        hint_path = rel if rel else "."
                        reason_text = (
                            "Absolute path points into the mutable live workspace instead of the frozen snapshot"
                        )
                        violations.append({
                            "stage_id": stage_id,
                            "arg": cleaned,
                            "reason": reason_text,
                            "message": reason_text,
                            "hint": (
                                f"Replace {cleaned!r} with workspace-relative path {hint_path!r} "
                                "(runs from snapshot $PWD)"
                            ),
                        })
                        break
    return violations
