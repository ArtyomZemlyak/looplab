"""Content-addressed storage for immutable binary artifacts."""
from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp

from looplab.core.atomicio import (
    durable_no_replace_rename,
    rmtree_readonly_aware,
    same_file_entry,
    same_file_kind,
)
from looplab.core.errors import OperatorRefusal
from looplab.core.pathsafe import is_reparse

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 1024 * 1024
_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
_LINK_UNAVAILABLE = {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EMLINK}


class BinaryCasIntegrityError(OperatorRefusal):
    """The requested digest has no intact, read-only blob."""


@contextmanager
def _staged_blob(parent: Path):
    staging = Path(mkdtemp(prefix=".cas-", dir=parent))
    try:
        yield staging / "blob"
    finally:
        rmtree_readonly_aware(staging)


def _read_artifact(path: Path, *, copy_to: Path | None = None,
                   expected: str | None = None, hash_bytes: bool = True) -> str:
    """Stream bytes with bounded memory and verify the source stayed stable during the read."""
    digest = hashlib.sha256() if hash_bytes else None
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or is_reparse(before):
            raise BinaryCasIntegrityError(f"Binary artifact is not a regular file: {path}")
        if expected is not None and before.st_mode & _WRITE_BITS:
            raise BinaryCasIntegrityError(f"CAS blob {expected} is writable: {path}")
        with path.open("rb") as source:
            # Windows reports executable mode bits differently by descriptor and by path.
            if same_file_entry(os.fstat(source.fileno())) != same_file_entry(before):
                raise BinaryCasIntegrityError(f"Binary artifact changed before reading: {path}")
            if copy_to is not None:
                with copy_to.open("xb") as target:
                    for chunk in iter(lambda: source.read(_CHUNK_SIZE), b""):
                        target.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                    target.flush()
                    os.fsync(target.fileno())
            elif digest is not None:
                for chunk in iter(lambda: source.read(_CHUNK_SIZE), b""):
                    digest.update(chunk)
            after = path.lstat()
    except OSError as exc:
        if expected is None:
            raise
        raise BinaryCasIntegrityError(f"CAS blob {expected} is missing or unreadable: {path}") from exc
    # Creating another hardlink changes ctime on POSIX. Identity, size, mtime and the digest
    # remain stable while other nodes project the same immutable bytes.
    if (same_file_kind(before) != same_file_kind(after)
            or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns):
        raise BinaryCasIntegrityError(f"Binary artifact changed while reading: {path}")
    actual = digest.hexdigest() if digest is not None else ""
    if expected is not None and digest is not None and actual != expected:
        raise BinaryCasIntegrityError(f"CAS SHA256 mismatch for {path}: expected {expected}, got {actual}")
    return actual


class BinaryCAS:
    """Store one immutable blob per SHA256 under a caller-owned root.

    A projection must be treated as immutable by its consumer. Hardlinks share the blob's inode,
    so changing permissions or writing through a projection can invalidate the store.
    """

    def __init__(self, root: str | os.PathLike):
        self.path = Path(root) / "cas" / "sha256"

    def _blob(self, sha256: str) -> Path:
        if not isinstance(sha256, str) or SHA256_RE.fullmatch(sha256) is None:
            raise BinaryCasIntegrityError("Expected a lowercase 64-hex CAS SHA256")
        return self.path / sha256[:2] / sha256

    def put_file(self, source: str | os.PathLike) -> tuple[str, Path, bool]:
        """Ingest a private snapshot and publish it atomically, retaining any concurrent winner."""
        self.path.mkdir(parents=True, exist_ok=True)
        with _staged_blob(self.path) as temp:
            sha256 = _read_artifact(Path(source), copy_to=temp)
            blob = self._blob(sha256)
            blob.parent.mkdir(exist_ok=True)
            # The digest identifies bytes alone. Uniform permissions keep even a blob
            # first ingested as data usable later as a native executable.
            temp.chmod(0o555)
            try:
                durable_no_replace_rename(temp, blob, label="CAS ingest", cross_directory=True)
            except OSError as exc:
                # The Win32 write-through rename may report the native collision codes.
                if not isinstance(exc, FileExistsError) and exc.errno not in (80, 183):
                    raise
                _read_artifact(blob, expected=sha256)
                return sha256, blob, True
            return sha256, blob, False

    def materialize(self, sha256: str, dest_path: str | os.PathLike, verify: bool = True) -> Path:
        """Publish a read-only hardlink or copy at a fresh destination.

        Verification hashes the blob before linking, and hashes the copied bytes on fallback.
        Set `verify=False` only when the caller can establish content integrity separately.
        """
        blob = self._blob(sha256)
        _read_artifact(blob, expected=sha256, hash_bytes=verify)
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(blob, dest)
        except FileNotFoundError:
            # A vanished blob must produce the same integrity error as a missing initial blob.
            _read_artifact(blob, expected=sha256, hash_bytes=False)
            raise
        except OSError as exc:
            # Windows may report INVALID_FUNCTION, NOT_SAME_DEVICE or NOT_SUPPORTED.
            if exc.errno not in _LINK_UNAVAILABLE and getattr(exc, "winerror", None) not in (1, 17, 50):
                raise
            with _staged_blob(dest.parent) as temp:
                _read_artifact(blob, copy_to=temp, expected=sha256, hash_bytes=verify)
                temp.chmod(0o555)
                durable_no_replace_rename(temp, dest, label="CAS projection", cross_directory=True)
        return dest
