"""Filesystem CAS and namespace-scoped implementation of the artifact port."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from hashlib import sha256
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile, SpooledTemporaryFile
import threading
from typing import BinaryIO

from looplab.protocol.dto import (
    AccessContext, ArtifactMetadata, ArtifactReceipt, ArtifactRef, BlobPut, ByteRange,
    MaterializationReceipt, MaterializationTarget, canonical_json,
)
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.scratch import resolve_scratch_dir

CHUNK_SIZE = 1024 * 1024
_SHA256 = re.compile(r"[a-f0-9]{64}")


class ArtifactIntegrityError(OSError):
    """Stored artifact bytes or metadata failed verification."""


def require_digest(digest: str) -> str:
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ProtocolError(ErrorCode.INVALID_REQUEST, "Expected a lowercase SHA-256 digest")
    return digest


def file_chunks(source: BinaryIO) -> Iterator[bytes]:
    yield from iter(lambda: source.read(CHUNK_SIZE), b"")


@contextmanager
def open_regular(path: Path) -> Iterator[BinaryIO]:
    """Open one regular file without following its final component or blocking on a FIFO."""
    def open_no_follow(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_no_follow) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ArtifactIntegrityError(f"Expected a regular file: {path.name}")
        yield source


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_directory(path: Path) -> None:
    """Persist newly created directory entries before publishing a file beneath them."""
    if path.is_dir():
        return
    ensure_directory(path.parent)
    try:
        path.mkdir()
    except FileExistsError:
        if not path.is_dir():
            raise
    else:
        sync_directory(path.parent)


_DIR_LOCKS_GUARD = threading.Lock()
_DIR_LOCKS: dict[Path, threading.Lock] = {}


def _dir_lock(directory: Path) -> threading.Lock:
    key = directory.resolve(strict=False)
    with _DIR_LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DIR_LOCKS[key] = lock
        return lock


def publish_file_exclusive(temp: Path, destination: Path, mode: int | None = None) -> None:
    """Publish temp at destination without overwriting an existing target, even on FUSE without hardlinks."""
    try:
        os.link(temp, destination)
        return
    except OSError as error:
        if error.errno not in {errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP, errno.EXDEV}:
            raise
    resolved_mode = mode if mode is not None else (stat.S_IMODE(temp.lstat().st_mode) or 0o600)
    lock_path = destination.parent / ".looplab-publish.lock"
    with _dir_lock(destination.parent):
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                destination.lstat()
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination)) from None
            staged: Path | None = None
            try:
                with NamedTemporaryFile(dir=destination.parent, delete=False) as target:
                    staged = Path(target.name)
                    with open_regular(temp) as source:
                        for chunk in file_chunks(source):
                            target.write(chunk)
                    target.flush()
                    os.fchmod(target.fileno(), resolved_mode)
                    os.fsync(target.fileno())
                os.replace(staged, destination)
                staged = None
                sync_directory(destination.parent)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def ephemeral_file(source: BinaryIO, digest: str, destination: Path, mode: int = 0o444) -> None:
    """Project a verified private inode into a disposable stage-work tree without per-file fsync."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(destination, flags, 0o600)
    hashed = sha256()
    ok = False
    try:
        for chunk in file_chunks(source):
            hashed.update(chunk)
            view = memoryview(chunk)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        if hashed.hexdigest() != digest:
            raise ArtifactIntegrityError("Projected artifact SHA-256 verification failed")
        os.fchmod(fd, mode)
        ok = True
    finally:
        os.close(fd)
        if not ok:
            destination.unlink(missing_ok=True)


def atomic_file(path: Path, chunks: Iterable[bytes], mode: int = 0o444) -> None:
    """Publish a complete file exclusively. A concurrent winner is never replaced."""
    ensure_directory(path.parent)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as target:
            temp = Path(target.name)
            for chunk in chunks:
                target.write(chunk)
            target.flush()
            os.fchmod(target.fileno(), mode)
            os.fsync(target.fileno())
        publish_file_exclusive(temp, path, mode)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    sync_directory(path.parent)


class BinaryCAS:
    """Store one immutable blob per digest in a caller-owned storage root."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).resolve()

    def blob_path(self, digest: str) -> Path:
        require_digest(digest)
        return self.root / "cas" / "sha256" / digest[:2] / digest

    def _checked_path(self, digest: str, *, create: bool = False) -> Path:
        path = self.blob_path(digest)
        if create:
            ensure_directory(self.root)
        for directory in (self.root / "cas", self.root / "cas" / "sha256", path.parent):
            if create:
                ensure_directory(directory)
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise ArtifactIntegrityError("CAS directories must be real directories")
        return path

    def publish(self, digest: str, source: BinaryIO) -> None:
        path = self._checked_path(digest, create=True)
        # Verify the concurrent or pre-existing blob before acknowledging it.
        start_pos = source.tell() if source.seekable() else None
        with suppress(FileExistsError):
            self.materialize(digest, source, path)
        try:
            with self.open(digest):
                pass
        except ArtifactIntegrityError:
            if start_pos is None:
                raise
            source.seek(start_pos)
            self._heal_corrupt(digest, source, path)
            with self.open(digest):
                pass
        sync_directory(path.parent)

    @staticmethod
    def _heal_corrupt(digest: str, source: BinaryIO, path: Path) -> None:
        """Atomically replace a pre-existing corrupt or truncated blob with verified bytes."""
        hashed = sha256()
        staged: Path | None = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as target:
                staged = Path(target.name)
                for chunk in file_chunks(source):
                    hashed.update(chunk)
                    target.write(chunk)
                if hashed.hexdigest() != digest:
                    raise ArtifactIntegrityError("Projected artifact SHA-256 verification failed")
                target.flush()
                os.fchmod(target.fileno(), 0o444)
                os.fsync(target.fileno())
            os.replace(staged, path)
            staged = None
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    @contextmanager
    def open(self, digest: str) -> Iterator[BinaryIO]:
        path = self._checked_path(digest)
        with open_regular(path) as source:
            before = os.fstat(source.fileno())
            if before.st_mode & 0o222:
                raise ArtifactIntegrityError("CAS blob is writable")
            hashed = sha256()
            for chunk in file_chunks(source):
                hashed.update(chunk)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_mode) != (
                after.st_size, after.st_mtime_ns, after.st_mode
            ) or hashed.hexdigest() != digest:
                raise ArtifactIntegrityError("CAS blob SHA-256 verification failed")
            source.seek(0)
            yield source

    @staticmethod
    def materialize(
        digest: str, source: BinaryIO, destination: Path, *, executable: bool = False, ephemeral: bool = False,
    ) -> None:
        """Publish a private inode only after checking the exact bytes being copied."""
        mode = 0o555 if executable else 0o444
        if ephemeral:
            ephemeral_file(source, digest, destination, mode)
            return
        hashed = sha256()

        def checked_chunks() -> Iterator[bytes]:
            for chunk in file_chunks(source):
                hashed.update(chunk)
                yield chunk
            if hashed.hexdigest() != digest:
                raise ArtifactIntegrityError("Projected artifact SHA-256 verification failed")

        atomic_file(destination, checked_chunks(), mode)


class LocalCASArtifactStore:
    """Local content deduplication with separate immutable metadata per namespace.

    The caller authenticates access and owns the storage root and materialization targets.
    Publishing identical bytes again preserves the namespace's first registration.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.cas = BinaryCAS(root)

    def capabilities(self) -> dict[str, bool]:
        return {"full_byte_verify": True, "byte_ranges": True, "private_materialization": True,
                "namespace_acl": True, "parquet": True}

    @staticmethod
    def _metadata_key(ref: ArtifactRef, access: AccessContext) -> str:
        if not access.principal_id or not access.namespace_id:
            raise ProtocolError(ErrorCode.UNAUTHENTICATED, "An authenticated namespace is required")
        namespace = sha256(access.namespace_id.encode()).hexdigest()
        return f"namespaces/{namespace}/{require_digest(ref.sha256)}.json"

    def _read_metadata(self, key: str) -> bytes:
        with open_regular(self.cas.root / key) as source:
            return source.read()

    def _write_metadata(self, key: str, data: bytes) -> None:
        path = self.cas.root / key
        try:
            atomic_file(path, (data,))
        except FileExistsError:
            with open_regular(path):
                pass
            sync_directory(path.parent)

    def _metadata(self, ref: ArtifactRef, access: AccessContext) -> ArtifactMetadata:
        try:
            row = json.loads(self._read_metadata(self._metadata_key(ref, access)))
            if row["sha256"] != ref.sha256 or type(row["size_bytes"]) is not int or (
                row["size_bytes"] < 0 or not isinstance(row["media_type"], str)
                or not isinstance(row["metadata"], dict)
            ):
                raise ValueError("Invalid metadata fields")
            return ArtifactMetadata(ref, row["size_bytes"], row["media_type"], row["metadata"])
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise ArtifactIntegrityError("Invalid artifact metadata") from exc

    def _publish_blob(self, digest: str, source: BinaryIO, size: int) -> None:
        self.cas.publish(digest, source)

    @contextmanager
    def _open_blob(self, digest: str) -> Iterator[BinaryIO]:
        with self.cas.open(digest) as source:
            yield source

    def put(self, spec: BlobPut, chunks: Iterable[bytes], access: AccessContext) -> ArtifactReceipt:
        if not access.principal_id or not access.namespace_id:
            raise ProtocolError(ErrorCode.UNAUTHENTICATED, "An authenticated namespace is required")
        if spec.expected_sha256 is not None:
            require_digest(spec.expected_sha256)
        if spec.size_bytes is not None and (type(spec.size_bytes) is not int or spec.size_bytes < 0):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Artifact size must be a nonnegative integer")
        if not isinstance(spec.media_type, str) or not spec.media_type:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "An artifact media type is required")
        hashed = sha256()
        size = 0
        cas_obj = getattr(self, "cas", None)
        state_hint = cas_obj.root.parent if cas_obj is not None and hasattr(cas_obj, "root") else None
        with SpooledTemporaryFile(
            max_size=CHUNK_SIZE, dir=str(resolve_scratch_dir(state_dir=state_hint)),
        ) as source:
            for chunk in chunks:
                if not isinstance(chunk, bytes):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Artifact chunks must be bytes")
                size += len(chunk)
                if spec.size_bytes is not None and size > spec.size_bytes:
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Artifact size differs from the declared size")
                hashed.update(chunk)
                source.write(chunk)
            ref = ArtifactRef(hashed.hexdigest())
            if spec.expected_sha256 not in (None, ref.sha256) or spec.size_bytes not in (None, size):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Artifact does not match the declared digest or size")
            key = self._metadata_key(ref, access)
            metadata = canonical_json({"sha256": ref.sha256, "size_bytes": size,
                                       "media_type": spec.media_type, "metadata": spec.metadata})
            source.seek(0)
            self._publish_blob(ref.sha256, source, size)
            self._write_metadata(key, metadata)
        if self._metadata(ref, access).size_bytes != size:
            raise ArtifactIntegrityError("Registered artifact size differs from verified bytes")
        return ArtifactReceipt(ref, size, True)

    def stat(self, ref: ArtifactRef, access: AccessContext) -> ArtifactMetadata | None:
        try:
            info = self._metadata(ref, access)
        except FileNotFoundError:
            return None
        with self._verified_blob(info):
            return info

    @contextmanager
    def _verified_blob(self, info: ArtifactMetadata) -> Iterator[BinaryIO]:
        with ExitStack() as stack:
            try:
                source = stack.enter_context(self._open_blob(info.ref.sha256))
            except FileNotFoundError as exc:
                raise ArtifactIntegrityError("Registered artifact bytes are missing") from exc
            if source.seek(0, os.SEEK_END) != info.size_bytes:
                raise ArtifactIntegrityError("Artifact size differs from registered size")
            source.seek(0)
            yield source

    @contextmanager
    def open(self, ref: ArtifactRef, span: ByteRange | None, access: AccessContext) -> Iterator[BinaryIO]:
        info = self._metadata(ref, access)
        with self._verified_blob(info) as source:
            if span is None:
                yield source
                return
            end = span.end if span.end is not None else info.size_bytes
            if type(span.start) is not int or type(end) is not int or not 0 <= span.start <= end <= info.size_bytes:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Byte range lies outside the artifact")
            source.seek(span.start)
            cas_obj = getattr(self, "cas", None)
            state_hint = cas_obj.root.parent if cas_obj is not None and hasattr(cas_obj, "root") else None
            with SpooledTemporaryFile(
                max_size=CHUNK_SIZE, dir=str(resolve_scratch_dir(state_dir=state_hint)),
            ) as limited:
                remaining = end - span.start
                while remaining:
                    data = source.read(min(CHUNK_SIZE, remaining))
                    if not data:
                        raise ArtifactIntegrityError("Artifact changed during range read")
                    limited.write(data)
                    remaining -= len(data)
                limited.seek(0)
                yield limited

    def verify(self, ref: ArtifactRef, access: AccessContext) -> ArtifactReceipt:
        try:
            metadata = self.stat(ref, access)
        except OSError:
            return ArtifactReceipt(ref, 0, False)
        return ArtifactReceipt(ref, metadata.size_bytes if metadata else 0, metadata is not None)

    def materialize(
        self, ref: ArtifactRef, target: MaterializationTarget, access: AccessContext,
    ) -> MaterializationReceipt:
        if not target.read_only:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Artifact projections must be read-only")
        info = self._metadata(ref, access)
        executable = info.metadata.get("executable") is True
        if target.ephemeral:
            blob_path = self.cas._checked_path(ref.sha256)
            try:
                with open_regular(blob_path) as source:
                    before = os.fstat(source.fileno())
                    if before.st_mode & 0o222:
                        raise ArtifactIntegrityError("CAS blob is writable")
                    if before.st_size != info.size_bytes:
                        raise ArtifactIntegrityError("Artifact size differs from registered size")
                    BinaryCAS.materialize(
                        ref.sha256, source, Path(target.path), executable=executable, ephemeral=True,
                    )
                    after = os.fstat(source.fileno())
                    if (before.st_size, before.st_mtime_ns, before.st_mode) != (
                        after.st_size, after.st_mtime_ns, after.st_mode
                    ):
                        Path(target.path).unlink(missing_ok=True)
                        raise ArtifactIntegrityError("CAS blob changed during ephemeral projection")
            except FileNotFoundError as exc:
                raise ArtifactIntegrityError("Registered artifact bytes are missing") from exc
            return MaterializationReceipt(ref, target, True)
        with self._verified_blob(info) as source:
            BinaryCAS.materialize(ref.sha256, source, Path(target.path), executable=executable)
        return MaterializationReceipt(ref, target, True)
