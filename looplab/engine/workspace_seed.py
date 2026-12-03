"""The candidate-workspace materialization rule: four primitives, and the ORDER they run in.

The engine's ``WorkspaceSeeder`` owns tracing and domain events.  This module owns the four
side-effecting primitives underneath it — and, since 2026-08-19, ``seed_candidate_workspace``, the
ORDER they are driven in — so a second candidate-workspace consumer cannot quietly acquire a
different definition of ``seed_mode``, protected files, input mounts or of the sequence itself.
They live beside the engine workspace policy: ``runtime`` is reserved for child-process execution
mechanics, while an agent-facing tool may depend on engine domain services when it needs them.

THE ORDER IS THE SAFETY ARGUMENT, not an implementation detail, which is why it is shared rather
than described: the shadow guard has to run AFTER the editables are materialized (only a real tree
can shadow a mount) and BEFORE the protected files (a `protect` entry like ``datasets/labels.csv``
would otherwise manufacture a top-level ``datasets/`` and raise a FALSE collision), and the
protected files have to land BEFORE the mounts (afterwards, the same entry writes THROUGH a
read-only mount symlink into the operator's original data).  ``tools/dev_commands.py`` re-derived
that whole sequence by hand until 2026-08-19, so the next fix to it would have landed in one body.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
import shutil
import stat as _stat
import subprocess
import sys
import tempfile
from typing import Callable, Optional

from looplab.core.errors import EnvironmentRefusal

_LOG = logging.getLogger(__name__)

# How long `git ls-files` may take before the listing counts as WEDGED rather than slow. The value it
# always had; named because the refusal and the warning below both quote it.
LS_FILES_TIMEOUT_S = 120

# The reason a full copy was a FALLBACK nobody asked for, as `SeedCount.fallback` and the engine's
# `workspace_seeded` row spell it (`.[auto]:copytree:git_timeout`).
GIT_TIMEOUT_FALLBACK = "git_timeout"

# A diagnostic over the COPIED editable bytes, never a sampled/archive claim.
MAX_BASE_REVISION_ENTRIES = 20_000
MAX_BASE_REVISION_BYTES = 64 * 1024 * 1024


def seeded_base_digest(rows) -> str:
    """One version-1 encoding for observed seeds and validated virtual patches."""
    import hashlib
    import json
    preimage = json.dumps([1, "seeded_editables_before_mounts_and_overlay", sorted(rows)], ensure_ascii=True)
    return hashlib.sha256(preimage.encode("ascii")).hexdigest()


def seeded_base_revision(root, *, on_file=None) -> dict:
    """Doc 72.2: effective seed before mounts/overlay/assets, not live source HEAD.

    Full regular-file content and executable bits; no suffix filter (env is code
    provenance too), no symlink traversal or partial digest. This bounded read
    cannot reject evaluation or certify an atomic source snapshot/reproducibility.
    Optional on_file consumes these exact hashed bytes; it must contain its own
    storage errors so failed archiving does not erase the observed seed identity.
    """
    import hashlib
    from looplab.core.atomicio import file_identity
    from looplab.core.node_evidence import read_bounded_regular_file
    from looplab.core.pathsafe import is_reparse

    receipt = {"version": 1, "scope": "seeded_editables_before_mounts_and_overlay",
               "complete": False, "digest": None, "reason": "unreadable_seed",
               "file_count": 0, "bytes": 0, "max_entries": MAX_BASE_REVISION_ENTRIES,
               "max_bytes": MAX_BASE_REVISION_BYTES}
    base, rows, entries = Path(root), [], 1
    def fail(reason):
        return {**receipt, "reason": reason}
    try:
        if is_reparse(os.lstat(base)) or not base.is_dir():
            return fail("unsupported_seed_entry")
        pending = [base]
        while pending:
            # Stream entries: os.walk lists a whole directory before a caller can
            # enforce the cap, so one huge flat seed would defeat the read bound.
            with os.scandir(pending.pop()) as scan:
                for entry in scan:
                    entries += 1
                    if entries > MAX_BASE_REVISION_ENTRIES:
                        return fail("too_many_entries")
                    path = Path(entry.path)
                    before = os.lstat(path)
                    if is_reparse(before):
                        return fail("unsupported_seed_entry")
                    if _stat.S_ISDIR(before.st_mode):
                        pending.append(path)
                        continue
                    if not _stat.S_ISREG(before.st_mode):
                        return fail("unsupported_seed_entry")
                    if receipt["bytes"] + before.st_size > MAX_BASE_REVISION_BYTES:
                        return fail("too_many_bytes")
                    data = read_bounded_regular_file(path, before.st_size + 1)
                    if data is None:
                        return fail("unreadable_seed")
                    if (len(data) != before.st_size or
                            file_identity(before) != file_identity(os.lstat(path))):
                        return fail("unstable_seed")
                    rows.append([path.relative_to(base).as_posix(), before.st_mode & 0o111,
                                 hashlib.sha256(data).hexdigest()])
                    if on_file is not None:
                        on_file(rows[-1][0], data, rows[-1][1])
                    receipt["file_count"] += 1
                    receipt["bytes"] += len(data)
    except OSError:
        return fail("unreadable_seed")
    return {**receipt, "complete": True, "digest": seeded_base_digest(rows),
            "reason": None}


class SeedCount(int):
    """What `seed_repo_tree` returns: the count it always returned, plus two facts the walk learned.

    AN `int` SUBCLASS, deliberately. The contract is "the number of tracked files copied, or ``-1``
    for a full copytree", and it is a patch seam three delegators deep (`SeedOps`,
    `WorkspaceSeeder.seed_repo_tree`, `Engine._seed_repo_tree`) that tests replace with functions
    answering a plain int. A tuple or a record would break every one of them; an int that carries two
    attributes passes through all three unchanged and still compares, formats and serializes as the
    count. `seed_candidate_workspace` reads the extras with `getattr(..., None)`, so a plain int from
    a patched seam means "not measured" — never a guess.

    * ``nbytes`` — the bytes the seed copied (docs/29 F3, `f3-workspace-byte-total`): summed off the
      one `stat` the tracked walk takes per file anyway, or, after a full copy, off the tree the
      copy just wrote. ``None`` when not measured.
    * ``fallback`` — why a full copy was taken that the MODE did not ask for, when there is a reason
      beyond "this source is not a git worktree": ``GIT_TIMEOUT_FALLBACK`` (review 2026-09-22,
      ES1-05). ``None`` otherwise.
    """

    nbytes: Optional[int]
    fallback: Optional[str]

    def __new__(cls, count: int, *, nbytes: Optional[int] = None, fallback: Optional[str] = None):
        self = super().__new__(cls, count)
        self.nbytes = nbytes
        self.fallback = fallback
        return self


class TrackedSeedTimeout(EnvironmentRefusal):
    """An EXPLICIT ``seed_mode: tracked`` whose `git ls-files` timed out: refused, not deep-copied.

    `tracked` is the operator saying "copy the code, never the untracked tree", and a listing that
    hangs is the one case where the full-copy fallback would do precisely what they excluded — a
    wedged listing is, on the mounts this repo documents, a LARGE tree. `auto` keeps its fallback (it
    asked for "tracked when you can"), loudly; `tracked` fails closed. An `EnvironmentRefusal`: the
    configuration is not wrong, the box cannot serve it right now. Raised inside an evaluation, the
    containment closes that node (`engine_error`) and pauses the run, which is the right shape — the
    next node would hit the same wedged listing.
    """

    def __init__(self, src, timeout):
        self.src = str(src)
        self.timeout = timeout
        super().__init__(
            f"`git ls-files` timed out after {timeout:g} s listing {self.src}, and this editable's "
            "seed_mode is `tracked`: refusing the full-copy fallback, which would deep-copy every "
            "untracked file (checkpoints, datasets) into every node workspace. Make the source "
            "listable (a wedged network mount or a stuck `.git/index.lock` is the usual cause), or "
            "set seed_mode to `auto` to accept that fallback (recorded as `copytree:git_timeout`) or "
            "to `all` to copy the full tree deliberately.")


def _tree_bytes(root: Path) -> Optional[int]:
    """The bytes of every regular file under ``root``, symlinks NOT followed — a full copy's total.

    A second walk, and the only one the byte total costs anything on: `shutil.copytree` hands a
    custom `copy_function` a PATH instead of its cached `DirEntry`, so sizing inside the copy would
    cost MORE `stat`s than this one per file. Measured 2026-09-23 on this repo's own checkout (2,230
    tracked files, 50 MB, ext4): one extra `stat` per copied file is 0.58 % of a seed (2.45 us of
    ~420 us per file). ``None`` if any of it cannot be read back — a
    total that silently skipped a directory would read as a smaller workspace, which is worse than
    no total at all.
    """
    total = 0
    stack = [root]
    try:
        while stack:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return None
    return total


def _match_seed_glob(rel_posix: str, pattern: str) -> bool:
    import fnmatch
    from pathlib import PurePosixPath

    pat = pattern.replace("\\", "/").strip("/")
    if not pat:
        return False
    if pat == "**":
        return True
    if pat.endswith("/**"):
        prefix = pat[:-3]
        path = PurePosixPath(rel_posix)
        return any(
            parent != PurePosixPath(".") and fnmatch.fnmatchcase(parent.as_posix(), prefix)
            for parent in (path, *path.parents)
        ) or ("**/" in prefix and _match_seed_glob(rel_posix, pat.replace("**/", "", 1)))
    p = PurePosixPath(rel_posix)
    if p.match(pat) or fnmatch.fnmatchcase(rel_posix, pat):
        return True
    if "**/" in pat:
        return _match_seed_glob(rel_posix, pat.replace("**/", "", 1))
    return False


def _seed_rel_allowed(rel_posix: str, include=(), exclude=()) -> bool:
    if include and not any(_match_seed_glob(rel_posix, pat) for pat in include):
        return False
    if exclude and any(_match_seed_glob(rel_posix, pat) for pat in exclude):
        return False
    return True


@contextmanager
def _seed_directory(path: Path):
    """Anchor Linux file operations to a directory opened without following aliases."""
    if not sys.platform.startswith("linux") or not Path("/proc/self/fd").is_dir():
        yield path
        return
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield Path("/proc/self/fd") / str(descriptor)
    finally:
        os.close(descriptor)


def _copy_editable_file(source, destination):
    """Publish a private inode only after copying a stable regular source."""
    source, target = Path(source), Path(destination)
    with _seed_directory(source.parent) as source_dir, _seed_directory(target.parent) as dest_dir:
        _copy_seed_inode(source, target, source_dir, dest_dir)
    return target


def _copy_seed_inode(source, target, source_dir, dest_dir):
    from looplab.core.atomicio import file_identity, file_size_mtime, same_file_entry
    from looplab.core.pathsafe import is_reparse

    opened_source, opened_target = source_dir / source.name, dest_dir / target.name
    expected = opened_source.lstat()
    if not _stat.S_ISREG(expected.st_mode) or is_reparse(expected):
        raise EnvironmentRefusal(f"seed source is not a regular file: {source}")
    parent = dest_dir.stat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(opened_source, flags), "rb") as reader:
        opened = os.fstat(reader.fileno())
        if (same_file_entry(opened) != same_file_entry(expected)
                or file_size_mtime(opened) != file_size_mtime(expected)):
            raise EnvironmentRefusal(f"seed source changed before copying: {source}")
        with tempfile.NamedTemporaryFile(dir=dest_dir, delete=False) as writer:
            temporary = Path(writer.name)
            try:
                with writer:
                    shutil.copyfileobj(reader, writer)
                    if (file_identity(os.fstat(reader.fileno())) != file_identity(opened)
                            or file_identity(source.lstat()) != file_identity(expected)):
                        raise EnvironmentRefusal(f"seed source changed while copying: {source}")
                os.chmod(temporary, _stat.S_IMODE(opened.st_mode))
                atime_ns, mtime_ns = opened.st_atime_ns, opened.st_mtime_ns
                os.utime(temporary, ns=(atime_ns, mtime_ns))
                if (same_file_entry(target.parent.stat()) != same_file_entry(parent)
                        or target.parent.resolve(strict=True) != target.parent):
                    raise EnvironmentRefusal(f"seed destination changed while copying: {target}")
                os.replace(temporary, opened_target)
            finally:
                temporary.unlink(missing_ok=True)


def _seed_source(root: Path, source: Path) -> Optional[Path]:
    try:
        resolved = source.resolve(strict=True)
    except (FileNotFoundError, NotADirectoryError, RuntimeError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None
        raise
    if not resolved.is_relative_to(root):
        return None
    return resolved


def seed_repo_tree(src, dst, ignore, mode: str = "auto", *,
                   include=(), exclude=(), hardlink_readonly: bool = False) -> int:
    """Materialize an editable repo's *source* into a candidate under a seeding ``mode``:

    - ``auto`` (default) / ``tracked``: copy git-tracked files so a tree bloated with untracked
      artifacts is not deep-copied. Both fall back to a full copy outside a git worktree.
    - ``all``: force a full recursive copy.

    Returns the number of tracked files copied, or ``-1`` for a full copytree — as a `SeedCount`,
    which also carries the bytes copied and why a full copy was a fallback (see there).

    A WEDGED LISTING IS NOT A MISSING GIT (review 2026-09-22, ES1-05). A `git ls-files` that times
    out used to take the same blind `except` as "git is not installed", i.e. the full-copy branch,
    silently: every untracked checkpoint and dataset deep-copied into every node workdir, with only
    the `workspace_seeded` row's `copytree` to betray it — the same word a non-git source earns. The
    timeout is now its own case: `auto` still falls back, at WARNING and recorded as
    `GIT_TIMEOUT_FALLBACK`; an explicit `tracked` raises `TrackedSeedTimeout` instead.
    """
    from looplab.runtime.sandbox import git_subprocess_env

    src = Path(src)
    dst = Path(dst)
    tracked = None
    fallback = None
    if mode != "all":
        # Ask git directly (no `.git`-at-root check): the editable repo is often a SUBDIR of a
        # larger git repo whose `.git` lives in a parent, so `(src/'.git').exists()` is False even
        # though `git -C src ls-files` correctly lists the files tracked under src. Use it whenever
        # git returns a non-empty tracked set; otherwise (non-git / nothing tracked) fall back.
        # UTF-8, NOT THE LOCALE CODEC: `-z` turns git's path quoting off, so a non-ASCII path
        # arrives as its raw UTF-8 bytes. Decoded as cp1252 (a Windows runner's codec) `données.csv`
        # became `donnÃ©es.csv`, which does not exist, and the tracked file was silently left out of
        # every candidate -- or a byte cp1252 leaves undefined (`с` is D1 81) raised, and the whole
        # untracked tree was copied instead (review 2026-09-22).
        try:
            out = subprocess.run(["git", "-C", str(src), "ls-files", "-z"],
                                 capture_output=True, text=True, encoding="utf-8",
                                 timeout=LS_FILES_TIMEOUT_S, env=git_subprocess_env())
            if out.returncode == 0:
                files = [p for p in out.stdout.split("\0") if p]
                if files:
                    tracked = files
        except subprocess.TimeoutExpired as exc:
            # BEFORE the blind clause below, which would otherwise take it as "git missing".
            if mode == "tracked":
                raise TrackedSeedTimeout(src, exc.timeout) from exc
            fallback = GIT_TIMEOUT_FALLBACK
            _LOG.warning(
                "`git ls-files` timed out after %gs listing %s, so this candidate is a FULL COPY "
                "of the tree — every untracked file (checkpoints, datasets) included — instead of "
                "the tracked files `seed_mode=%s` asked for. Recorded as `copytree:%s` on the "
                "node's workspace_seeded row. Make the source listable, or set seed_mode to "
                "`tracked` to refuse this fallback or to `all` to copy the full tree deliberately.",
                exc.timeout, src, mode, GIT_TIMEOUT_FALLBACK)
        except Exception:  # noqa: BLE001 - git missing / not a repo -> copytree fallback
            tracked = None
    src = src.resolve(strict=True)
    dst = Path(os.path.abspath(dst))
    if dst.resolve() != dst:
        raise EnvironmentRefusal(f"seed destination traverses a symlink: {dst}")
    if tracked is None:
        def _filtered_ignore(directory, names):
            skipped = set(ignore(directory, names)) if callable(ignore) else set()
            relative = Path(directory).relative_to(src)
            target_dir = dst / relative
            if target_dir.resolve() != target_dir:
                raise EnvironmentRefusal(f"seed destination traverses a symlink: {target_dir}")
            for name in set(names) - skipped:
                rel = (relative / name).as_posix()
                entry = Path(directory) / name
                real = _seed_source(src, entry)
                if real is None or any(_match_seed_glob(rel, pat) for pat in exclude):
                    skipped.add(name)
                elif real.is_dir():
                    # Directory aliases can recurse back into the tree or bypass path filters.
                    if real != entry:
                        skipped.add(name)
                elif not _seed_rel_allowed(rel, include=include):
                    skipped.add(name)
            return skipped

        def _copy_contained(source, target):
            real = _seed_source(src, Path(source))
            if real is None:
                raise EnvironmentRefusal(f"seed source changed while walking: {source}")
            return _copy_editable_file(real, target)

        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=_filtered_ignore,
                        copy_function=_copy_contained)
        return SeedCount(-1, nbytes=_tree_bytes(dst), fallback=fallback)
    dst.mkdir(parents=True, exist_ok=True)
    copied = 0
    nbytes = 0
    for rel in tracked:
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts:
            raise EnvironmentRefusal(f"invalid tracked seed path: {rel}")
        rel_posix = path.as_posix()
        if not _seed_rel_allowed(rel_posix, include=include, exclude=exclude):
            continue
        if any(_match_seed_glob(parent.as_posix(), pat)
               for parent in path.parents if parent != Path(".") for pat in exclude):
            continue
        source = _seed_source(src, src / path)
        if source is None or source.is_dir():
            continue
        target = dst / path
        if target.parent.resolve() != target.parent:
            raise EnvironmentRefusal(f"seed destination traverses a symlink: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        # hardlink_readonly remains accepted for old snapshots. Editable inodes are always private.
        _copy_editable_file(source, target)
        copied += 1
        nbytes += target.stat().st_size
    return SeedCount(copied, nbytes=nbytes)


def seed_protected_files(src, dst, protect, *, reserved_top=()) -> list[str]:
    """Materialize operator-protected files regardless of the source seeding mode.

    Deliberately takes the per-editable protect list rather than the derived protected-name set:
    the latter also contains data mounts and output files, neither of which should be copied from
    source. Tree entries (``dir/**``) are skipped before glob expansion. A match resolving outside
    the source or a destination resolving outside the candidate is dropped. ``reserved_top`` keeps
    a protected source path from shadowing a declared data/reference mount.
    """
    src = Path(src)
    dst = Path(dst)
    try:
        root = src.resolve()
        base = dst.resolve()
    except (OSError, RuntimeError):              # unreadable source/destination -> nothing to seed
        return []
    if base != Path(os.path.abspath(dst)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in (protect or []):
        rel = str(entry).replace("\\", "/").strip()
        while rel.startswith("./"):
            rel = rel[2:]
        if not rel or rel in (".", "/") or rel.endswith("/**"):
            continue
        # `Path.glob` on a pattern with no magic still works, but it silently yields NOTHING for a
        # pattern carrying a `..` segment, so a literal name is resolved directly and then checked
        # against the root — an escape is dropped, not quietly ignored as "no match".
        matches = sorted(root.glob(rel)) if any(c in rel for c in "*?[") else [root / rel]
        for match in matches:
            try:
                real = match.resolve()
                relpath = real.relative_to(root)    # never copy from OUTSIDE the editable source
            except (OSError, ValueError, RuntimeError):
                continue
            if not real.is_file():                  # missing entry / directory has nothing to copy
                continue
            key = relpath.as_posix()
            if key in seen or relpath.parts[0] in tuple(reserved_top):
                continue
            target = dst / relpath
            try:                                    # …and never WRITE outside the candidate
                target.resolve().relative_to(base)
            except (OSError, ValueError):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            parent = target.parent.resolve(strict=True)
            if parent != base / relpath.parent:
                continue
            _copy_editable_file(real, parent / target.name)
            seen.add(key)
            out.append(key)
    return out


def copy_input(src, dst, ignore=None) -> None:
    """The one copy-in path for data/reference sources.

    Idempotent. For a directory, try a CoW clone first; without filesystem support this falls back
    to a normal recursive copy. Edits to either representation stay candidate-local.
    """
    src = Path(src)
    dst = Path(dst)
    if dst.is_symlink() or dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        if sys.platform != "win32" and shutil.which("cp"):
            result = subprocess.run(
                ["cp", "-R", "--reflink=always", "--", str(src), str(dst)],
                capture_output=True)
            if result.returncode == 0:
                return
            shutil.rmtree(dst, ignore_errors=True)   # discard a partial clone before fallback
        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)
    elif src.is_file():
        shutil.copy2(src, dst)


def link_input(src, dst, copy_fallback=None) -> None:
    """Expose a large task input by symlink, falling back to a COPY.

    `copy_fallback` is the seam, and it is not decoration. Before this rule was extracted out of
    `workspace.py` the fallback read `self.copy_input(src, dst)` — instance dispatch — so a
    subclass override or a monkeypatch of `WorkspaceSeeder.copy_input` covered it. As a direct
    module-level call such a patch still intercepts the `mount:false` copy branch in
    `seed_workspace` and silently stops reaching THIS one: the "patch resolves but reaches nothing"
    shape the repo's seam rules exist to prevent, and invisible until a symlink actually fails at
    runtime — on geesefs, where symlinks flatten, that is not a hypothetical path.

    `WorkspaceSeeder.link_input` passes `self.copy_input`, so the two branches go through one
    dispatch again; a caller that passes nothing gets the module function, which is what every
    non-seeder caller wants.
    """
    src = Path(src)
    dst = Path(dst)
    if dst.is_symlink() or dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(src, dst, target_is_directory=src.is_dir())
    except OSError:
        (copy_fallback or copy_input)(src, dst)


# The names a candidate tree never carries over from the operator's source: VCS metadata, python
# bytecode and the two dependency trees a repo checkout routinely holds. One spelling because the
# engine's eval workspace and the Developer's disposable candidate must contain the same repo — a
# tool that seeded `.venv` and an eval that did not would answer different questions about one edit.
IGNORE_NAMES = (".git", "__pycache__", "*.pyc", ".venv", "node_modules")


def candidate_ignore():
    """The `shutil.copytree` ignore callable for `IGNORE_NAMES`."""
    return shutil.ignore_patterns(*IGNORE_NAMES)


class MountCollision(RuntimeError):
    """A declared data/reference mount whose name a top-level entry of the seeded ROOT editable
    already occupies.

    A TYPE rather than two hand-written messages, because both raisers needed the same sentence and
    the reason it must be LOUD is subtle: `link_input`/`copy_input` are idempotent, so they SKIP a
    destination that already exists, and their `dst.exists()` guard cannot tell a repo file from a
    resumed mount. Left unraised, the eval reads the repo's placeholder instead of the declared
    source while the workspace receipt claims the mount succeeded.
    """

    def __init__(self, name: str, root_path: str):
        self.name = str(name)
        self.root_path = str(root_path)
        super().__init__(
            f"mount name {self.name!r} collides with a top-level entry of the root repo "
            f"({self.root_path}): the repo is seeded at the workspace root first, so the "
            f"mount would be silently shadowed and the eval would read the repo's copy "
            f"instead of the declared source. Rename the mount or the repo entry.")


def root_seed_top_level(src, *, seed_mode: str = "auto", ignore=None) -> list[str]:
    """The top-level names seeding the ROOT editable from `src` WOULD produce, without copying it.

    The same rule `seed_repo_tree` applies: under ``auto``/``tracked`` the first path component of
    every git-tracked file, when git lists any; otherwise the source listing through the copy's own
    `ignore`. A timed-out or failing listing answers the full listing -- the copy's own fallback.
    """
    from looplab.runtime.sandbox import git_subprocess_env

    src = Path(src)
    if seed_mode != "all":
        try:
            out = subprocess.run(["git", "-C", str(src), "ls-files", "-z"],
                                 capture_output=True, text=True, encoding="utf-8",
                                 timeout=LS_FILES_TIMEOUT_S, env=git_subprocess_env())
            if out.returncode == 0:
                tops = sorted({p.split("/", 1)[0] for p in out.stdout.split("\0") if p})
                if tops:
                    return tops
        except Exception:  # noqa: BLE001 - git missing / wedged -> the copy's full-listing fallback
            pass
    try:
        names = os.listdir(src)
    except OSError:
        return []
    ignore = candidate_ignore() if ignore is None else ignore
    dropped = set(ignore(str(src), names) or ())
    return sorted(n for n in names if n not in dropped)


def preflight_mount_collision(repo_spec, *, seed_mode: str = "auto", ignore=None) -> None:
    """Raise the `MountCollision` the first node's seed WOULD raise, at run start instead.

    MEASURED 2026-09-26 (MiniOneRec inf13): a root repo copied from a previous run's node directory
    carried that node's `assets` mount symlink. Nothing noticed until the first EVALUATION seeded a
    workspace -- 27 minutes and a deep-research pass, a proposal and a full build later -- and the
    same build had already copied the 5.2 GB the link pointed at into the node directory. The
    collision is a fact about the task's inputs, knowable before anything is spent.
    Reads the SOURCE through the seed's own rule (`root_seed_top_level`), so a gitignored top-level
    `data/` beside a `data:` mount, which `auto` never copies, is not a false collision.
    """
    editables = list((repo_spec or {}).get("editables") or [])
    root = next((e for e in editables if e.get("name") in (".", "")), None)
    if root is None:
        return
    mounts = [name for name in ([r["name"] for r in (repo_spec.get("references") or [])
                                 if r.get("mount")] + list(repo_spec.get("data") or {})) if name]
    if not mounts:
        return
    if repo_spec.get("seed_base") is not None:
        tops = {p.name for p in Path(root["path"]).iterdir()}
    else:
        tops = set(root_seed_top_level(root["path"], seed_mode=root.get("seed_mode") or seed_mode
                                      or "auto", ignore=ignore))
    clash = next((name for name in mounts if name in tops), None)
    if clash is not None:
        raise MountCollision(clash, root.get("path", ""))


@dataclass(frozen=True)
class SeedOps:
    """The four primitives `seed_candidate_workspace` drives, injectable as a bundle.

    An UNSET slot means "this module's function", and it stays unset rather than being defaulted to
    the function OBJECT — a dataclass default would bind at import and make
    `monkeypatch.setattr(workspace_seed, "seed_repo_tree", …)` resolve and reach nothing, which is
    the same "patch resolves but reaches nothing" shape `link_input`'s own docstring records and
    which `tests/test_dev_commands.py` caught the moment this bundle was introduced.

    The ENGINE fills all four, and that is not decoration either: `WorkspaceSeeder`'s delegators are
    documented patch seams (`Engine._seed_repo_tree`, `Engine._link_input`, and `copy_input`, whose
    override must reach BOTH the `mount:false` copy and `link_input`'s symlink-failure fallback).
    """

    seed_repo_tree: "Callable | None" = None
    seed_protected_files: "Callable | None" = None
    link_input: "Callable | None" = None
    copy_input: "Callable | None" = None


def _seed_binary_artifacts(work: Path, artifacts: list, mounts: list[str]) -> list[dict]:
    from looplab.core.binary_cas import BinaryCAS
    from looplab.core.pathsafe import is_reparse
    from looplab.events.node_import import portable_relative_name

    rows = []
    if artifacts and is_reparse(work.lstat()):
        raise EnvironmentRefusal("CAS artifacts require an ordinary workspace directory")
    reserved = {".git", *(m.split("/")[0].lower() for m in mounts)}
    for spec in artifacts:
        name, defect = portable_relative_name(spec["path"])
        if defect or name.split("/")[0].lower() in reserved:
            raise EnvironmentRefusal("Invalid or colliding CAS artifact destination")
        target = work / name
        for parent in target.parents:
            if parent == work:
                break
            if parent.exists() or parent.is_symlink():
                info = parent.lstat()
                if not _stat.S_ISDIR(info.st_mode) or is_reparse(info):
                    raise EnvironmentRefusal(f"CAS artifact parent is not a workspace directory: {name}")
        cas = BinaryCAS(spec["cas_root"])
        cas.materialize(spec["sha256"], target, private=True, executable=spec.get("executable", False))
        rows.append({"kind": "binary_cas", "name": name, "sha256": spec["sha256"],
                     "action": "copy", "read_only": True})
    return rows


def seed_candidate_workspace(repo_spec, workdir, *, seed_mode: str = "auto", ignore=None,
                             ops: "SeedOps | None" = None, capture_base_revision=False,
                             base_archive_dir=None) -> list[dict]:
    """Materialize `repo_spec` into `workdir` in the ONE order (module docstring), and RECEIPT it.

    Returns one row per thing materialized, in the order it happened — the ingredients each caller
    renders its own way rather than a rendered string, because the two callers report to different
    audiences (a `workspace_seeded` event for the operator, a `seed=` line in a tool result for the
    model) and a shared sentence would have made the receipt the reason they diverge again:

        {"kind": "editable",  "name", "mode", "count",          name AS DECLARED; count -1 == copytree
                              "bytes", "fallback"}              both None unless the seed said (`SeedCount`)
        {"kind": "protected", "name", "files"}                  only when something was protected
        {"kind": "reference", "name", "source", "action", "symlink", "read_only"}
        {"kind": "data",      "name", "source", "action", "symlink", "read_only"}

    `symlink` is observed AFTER the input is materialized, because `link_input` falls back to a COPY
    (geesefs flattens symlinks) and a Docker bind list built from the DECLARATION rather than from
    the result would bind a path the candidate is not actually reading through.

    Engine-only `capture_base_revision` adds the copied editable/protected digest to the first
    editable row, before mounts. Other consumers keep the existing receipts and read cost.
    `base_archive_dir`, when supplied, preserves those same bytes in a run-owned archive.

    Raises `MountCollision`; see that class for what it prevents. Everything the two callers do NOT
    share — the tracing span, the domain event, the overlay of the Developer's staged edits — stays
    with them, and the overlay in particular MUST: an engine workspace gets the node's files from
    `_write_node_files`, so applying them here would give an eval a second, earlier writer.
    """
    ops = ops or SeedOps()
    # Every unset primitive is looked up HERE, by module-global name, so a patch of this module is
    # still what runs (see `SeedOps`).
    _seed_tree = ops.seed_repo_tree or seed_repo_tree
    _seed_protected = ops.seed_protected_files or seed_protected_files
    _link = ops.link_input or link_input
    _copy = ops.copy_input or copy_input
    ignore = candidate_ignore() if ignore is None else ignore
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    editables = list(repo_spec.get("editables") or [])
    references = list(repo_spec.get("references") or [])
    data = dict(repo_spec.get("data") or {})
    rows: list[dict] = []

    def _target(editable):
        return work if editable.get("name") in (".", "") else work / editable["name"]

    pin = repo_spec.get("effective_seed_base") or repo_spec.get("seed_base")
    if pin is not None:
        from looplab.engine.seed_base import seed_pinned_workspace
        rows.extend(seed_pinned_workspace(pin, editables, work))
    for editable in (() if pin is not None else editables):
        mode = editable.get("seed_mode") or seed_mode or "auto"
        inc = tuple(editable.get("seed_include") or ())
        exc = tuple(editable.get("seed_exclude") or ())
        if inc or exc:
            count = seed_repo_tree(editable["path"], _target(editable), ignore, mode,
                                   include=inc, exclude=exc)
        else:
            count = _seed_tree(editable["path"], _target(editable), ignore, mode)
        # The name is the DECLARED one, verbatim: each caller renders it its own way (the engine
        # prints it raw into `workspace_seeded`, the tool normalizes a root "" to "."), and a
        # normalization here would silently rewrite one of two existing receipts. `bytes` and
        # `fallback` are read OFF the result, never inferred: a patched seam answering a plain int
        # leaves both None (see `SeedCount`).
        rows.append({"kind": "editable", "name": editable.get("name"), "mode": mode,
                     "count": count, "bytes": getattr(count, "nbytes", None),
                     "fallback": getattr(count, "fallback", None)})

    # Fail loud on a data/reference mount name that collides with a top-level entry of the ROOT
    # editable (name "."/"" — seeded at the workspace root). The root repo is materialized FIRST,
    # so the mount's dst (`wd/<name>`) is already occupied and link_input/copy_input silently skip
    # it — their `dst.exists()` idempotency guard can't tell a repo file from a resumed mount — so
    # the eval reads the repo's placeholder instead of the declared source AND the WORKSPACE_SEEDED
    # record falsely claims the mount succeeded, silently invalidating the whole run's metrics.
    # (Non-root editables mount at `wd/<name>`, already guarded against name collisions at task
    # build.) The check runs AFTER the editables are seeded and reads the REAL workspace, not the
    # source listdir, because only the materialized tree can actually shadow a mount. Reading the
    # source instead produced two false RuntimeErrors that aborted every node of a valid task:
    #   * `seed_mode="auto"` copies only git-TRACKED files, so a gitignored top-level `data/` —
    #     the standard layout, datasets are never committed — was "shadowing" a `data:` mount that
    #     in fact seeded fine;
    #   * `_mounts` listed EVERY reference, but only `ref.get("mount")` ones are materialized
    #     below, so a context-only reference collided with nothing yet still raised.
    # Post-seed `dst.exists()` is exactly the condition link_input/copy_input silently skip on, so
    # it has no false positives by construction and stays correct across resume.
    mounts = [name for name in ([r["name"] for r in references if r.get("mount")] + list(data))
              if name]
    root_editable = next((e for e in editables if e.get("name") in (".", "")), None)
    if root_editable is not None:
        clash = next((name for name in mounts if (work / name).exists()), None)
        if clash is not None:
            raise MountCollision(clash, root_editable.get("path", ""))

    # The operator's PROTECTED files, materialized whatever the seed mode says (see
    # `seed_protected_files`). This position between the shadow guard and the mounts IS the
    # safety argument: BEFORE the guard, a protect entry like `datasets/labels.csv` would
    # manufacture a top-level `datasets/` and raise a FALSE collision that aborts every node of
    # a valid task; AFTER the mounts, the same entry would write THROUGH the read-only mount
    # symlink into the operator's original data. `reserved_top` covers the residue for the ROOT
    # editable (whose files land at the workspace root, where the mounts also live); a non-root
    # editable mounts under its own subdir, which `_names_distinct_and_safe` already keeps
    # disjoint from every mount name.
    for editable in (() if pin is not None else editables):
        protected = _seed_protected(
            editable["path"], _target(editable), editable.get("protect"),
            reserved_top=(set(mounts) if editable.get("name") in (".", "") else set()))
        if protected:
            rows.append({"kind": "protected", "name": editable.get("name"),
                         "files": list(protected)})

    # Engine-only diagnostic. The first editable row carries the aggregate seed,
    # before mounted inputs can be mistaken for base bytes. Developer/tools keep
    # their existing receipt/cost. This does not inspect the operator tree again.
    if capture_base_revision and editables:
        from looplab.core.scorer_boundary import BoundaryCapture
        boundary = BoundaryCapture(repo_spec["scorer_boundary"]) if repo_spec.get("scorer_boundary") else None
        observer = boundary.add if boundary is not None else None
        if base_archive_dir is None:
            receipt = seeded_base_revision(work, on_file=observer)
        else:
            from looplab.engine.seed_archive import capture_seed_archive
            receipt = capture_seed_archive(work, base_archive_dir, on_file=observer)
        if boundary is not None:
            receipt["scorer_boundary"] = boundary.receipt(receipt)
        if pin is not None:
            if not receipt["complete"] or receipt["digest"] != pin["digest"]:
                from looplab.core.errors import ConfigRefusal
                raise ConfigRefusal("seed_base no longer matches the copied candidate; no evaluation permitted")
            receipt["selection"] = {"kind": "recorded_seed", **pin}
        rows[0]["base_revision"] = receipt

    rows.extend(_seed_binary_artifacts(work, repo_spec.get("binary_cas_artifacts") or [], mounts))

    for ref in references:
        if not ref.get("mount"):                 # context-only reference: nothing is materialized
            continue
        # a runtime dependency -> symlink read-only input
        _link(ref["path"], work / ref["name"])
        rows.append({"kind": "reference", "name": ref["name"], "source": ref["path"],
                     "action": "link", "symlink": (work / ref["name"]).is_symlink(),
                     "read_only": True})
    for name, raw in data.items():
        # A DataSpec {path, mount, edit, …}; a bare string path is back-compat (all defaults).
        spec = raw if isinstance(raw, dict) else {"path": raw, "mount": True, "edit": False}
        dst = work / name
        if spec.get("mount", True):
            _link(spec["path"], dst)
            rows.append({"kind": "data", "name": name, "source": spec["path"], "action": "link",
                         "symlink": dst.is_symlink(), "read_only": not spec.get("edit", False)})
        else:                                    # copy INTO the candidate (editable if edit=true)
            _copy(spec["path"], dst, ignore)
            rows.append({"kind": "data", "name": name, "source": spec["path"], "action": "copy",
                         "symlink": False, "read_only": not spec.get("edit", False)})
    return rows
