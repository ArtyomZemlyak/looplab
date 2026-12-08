"""Private source snapshots and explicit Git promotion without source Git writes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

from looplab_v2.adapters.artifacts.local_cas import atomic_file, file_chunks, open_regular
from looplab_v2.protocol.dto import content_digest
from looplab_v2.protocol.errors import ErrorCode, ProtocolError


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


def snapshot_tree(source: Path, destination: Path, *, excluded: frozenset[Path] = frozenset()) -> str:
    """Copy a stable tree into a new directory and return its full-byte identity."""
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
        return content_digest(identity)


def _git(
    root: Path, *args: str, data: bytes | None = None, index: Path | None = None,
    read_only: bool = False, allow_no_match: bool = False,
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
        input=data, capture_output=True, env=env, check=False,
    )
    if proc.returncode and not (allow_no_match and proc.returncode == 1):
        operation = "read source repository" if read_only else "update private repository"
        raise OSError(f"Could not {operation}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def _index_tree(root: Path, index: Path) -> str:
    rows: list[bytes] = []
    paths = tree_entries(root, excluded=frozenset({root / ".git", root / ".looplab"}))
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


def materialize_workspace(
    source: str | os.PathLike[str], name: str, *, root: str | os.PathLike[str] | None = None,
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
        _git(destination, "init", "--quiet", "--initial-branch=looplab-private")
        tree = _index_tree(destination, destination / ".git" / "index")
        base = _git(destination, "commit-tree", tree, "-m", "LoopLab source snapshot").decode().strip()
        _git(destination, "update-ref", "refs/heads/looplab-private", base)
    return PrivateWorkspace(source, destination, base)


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
