"""Content-addressed storage for immutable binary artifacts."""
from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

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
_FICLONE = 0x40049409  # Linux file range clone ioctl
_LINK_UNAVAILABLE = {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EMLINK}


class BinaryCasIntegrityError(OperatorRefusal):
    """The requested digest has no intact, read-only blob."""


@contextmanager
def _staged_blob(parent: Path):
    temp = parent / f".cas-{os.getpid()}-{os.urandom(8).hex()}.tmp"
    try:
        yield temp
    finally:
        try:
            if os.name == "nt":
                info = temp.lstat()
                if stat.S_ISREG(info.st_mode) and not is_reparse(info) and info.st_nlink == 1:
                    temp.chmod(0o600)
            temp.unlink()
        except FileNotFoundError:
            pass


@contextmanager
def _open_artifact(path: Path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or is_reparse(before):
        raise BinaryCasIntegrityError(f"Binary artifact is not a regular file: {path}")

    def open_regular(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=open_regular) as source:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or same_file_entry(opened) != same_file_entry(before):
            raise BinaryCasIntegrityError(f"Binary artifact changed before reading: {path}")
        yield source, before


def _read_artifact(path: Path, *, copy_to: Path | None = None,
                   expected: str | None = None, hash_bytes: bool = True) -> str:
    """Stream bytes with bounded memory and verify the source stayed stable during the read."""
    digest = hashlib.sha256() if hash_bytes else None
    try:
        with _open_artifact(path) as (source, before):
            if expected is not None and before.st_mode & _WRITE_BITS:
                raise BinaryCasIntegrityError(f"CAS blob {expected} is writable: {path}")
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

    def _check_storage(self, shard: Path | None = None, *, create: bool = False) -> None:
        # The supplied root is caller-owned. Never follow links in the CAS-managed subtree.
        directories = (self.path.parent, self.path)
        if shard is not None:
            directories += (shard,)
        for directory in directories:
            try:
                info = directory.lstat()
            except FileNotFoundError as exc:
                if not create:
                    raise BinaryCasIntegrityError(f"CAS directory is missing or unreadable: {directory}") from exc
                try:
                    directory.mkdir()
                except FileExistsError:
                    pass  # A concurrent ingest created the entry. Validate the winner below.
                info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or is_reparse(info):
                raise BinaryCasIntegrityError(f"CAS directory must be a real directory: {directory}")

    def put_file(self, source: str | os.PathLike) -> tuple[str, Path, bool]:
        """Ingest a private snapshot and publish it atomically, retaining any concurrent winner."""
        self.path.parent.parent.mkdir(parents=True, exist_ok=True)
        self._check_storage(create=True)
        with _staged_blob(self.path) as temp:
            sha256 = _read_artifact(Path(source), copy_to=temp)
            blob = self._blob(sha256)
            self._check_storage(blob.parent, create=True)
            with _staged_blob(blob.parent) as local_temp:
                os.replace(temp, local_temp)
                # The digest identifies bytes alone. Executable projections get private inodes.
                local_temp.chmod(0o444)
                try:
                    durable_no_replace_rename(local_temp, blob, label="CAS ingest")
                except OSError as exc:
                    # The Win32 write-through rename may report the native collision codes.
                    if not isinstance(exc, FileExistsError) and exc.errno not in (80, 183):
                        raise
                    _read_artifact(blob, expected=sha256)
                    return sha256, blob, True
                return sha256, blob, False

    def materialize(self, sha256: str, dest_path: str | os.PathLike, verify: bool = True, *,
                    private: bool = False, executable: bool = False) -> Path:
        """Publish a verified private projection or a read-only projection for a trusted consumer.

        Verification hashes the blob before linking, and hashes the copied bytes on fallback.
        Set `executable=True` for a native executable and `private=True` for candidate workspaces.
        Private projections verify the result and use a copy-on-write clone where supported.
        Set `verify=False` only when the trusted caller can establish integrity separately.
        """
        blob = self._blob(sha256)
        self._check_storage(blob.parent)
        dest = Path(dest_path)
        _read_artifact(blob, expected=sha256, hash_bytes=False)
        if private or executable:
            # Candidate code may chmod its own files. Give it a distinct inode, even on POSIX.
            dest.parent.mkdir(parents=True, exist_ok=True)
            return self._copy_projection(blob, dest, sha256, verify=True, clone=True,
                                         mode=0o555 if executable else 0o444)
        dest.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(blob.lstat().st_mode)
        if mode != 0o444 or not verify:
            # Preserve native executability for previously ingested 0555 blobs.
            return self._copy_projection(blob, dest, sha256, verify=verify,
                                         mode=0o555 if mode & 0o111 else 0o444)
        if os.name == "nt":
            # The CRT read handle denies deletion while held. Keep the verified name pinned
            # while linking, since cleaning up a staged read-only hardlink would require chmod
            # on the shared CAS inode.
            with _open_artifact(blob):
                _read_artifact(blob, expected=sha256)
                try:
                    os.link(blob, dest)
                except OSError as exc:
                    if (exc.errno not in _LINK_UNAVAILABLE
                            and getattr(exc, "winerror", None) not in (1, 17, 50)):
                        raise
                    return self._copy_projection(blob, dest, sha256, verify=verify)
            return dest
        with _staged_blob(dest.parent) as temp:
            try:
                os.link(blob, temp)
            except FileNotFoundError:
                _read_artifact(blob, expected=sha256, hash_bytes=False)
                raise
            except OSError as exc:
                if exc.errno not in _LINK_UNAVAILABLE:
                    raise
                return self._copy_projection(blob, dest, sha256, verify=verify)
            # Verify the linked inode itself before exposing it at the destination name.
            _read_artifact(temp, expected=sha256)
            durable_no_replace_rename(temp, dest, label="CAS projection")
        return dest

    @staticmethod
    def _copy_projection(blob: Path, dest: Path, sha256: str, *, verify: bool,
                         clone: bool = False, mode: int = 0o444) -> Path:
        with _staged_blob(dest.parent) as temp:
            if clone and sys.platform == "linux":
                import fcntl

                with _open_artifact(blob) as (source, before), temp.open("xb") as target:
                    if before.st_mode & _WRITE_BITS:
                        raise BinaryCasIntegrityError(f"CAS blob {sha256} is writable: {blob}")
                    try:
                        fcntl.ioctl(target, _FICLONE, source.fileno())
                    except OSError as exc:
                        if exc.errno not in _LINK_UNAVAILABLE | {errno.EINVAL, errno.ENOTTY}:
                            raise
                    else:
                        os.fsync(target.fileno())
                        clone = False
                if clone:
                    temp.unlink()
            if temp.exists():
                temp.chmod(mode)
                _read_artifact(temp, expected=sha256)
            else:
                _read_artifact(blob, copy_to=temp, expected=sha256, hash_bytes=verify)
                temp.chmod(mode)
            durable_no_replace_rename(temp, dest, label="CAS projection")
        return dest
