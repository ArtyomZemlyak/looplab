"""Reference adapters for a mounted NFS root or an injected S3-compatible client."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import BinaryIO, Protocol

from looplab.protocol.scratch import resolve_scratch_dir

from .local_cas import CHUNK_SIZE, ArtifactIntegrityError, LocalCASArtifactStore, file_chunks


class S3Client(Protocol):
    def put_object(
        self, *, Bucket: str, Key: str, Body: BinaryIO, ContentLength: int, IfNoneMatch: str,
    ) -> object: ...

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, BinaryIO]: ...


class NFSArtifactStore(LocalCASArtifactStore):
    """Apply the local CAS contract on a mounted filesystem supporting atomic links."""

    def capabilities(self) -> dict[str, bool]:
        return {**super().capabilities(), "nfs": True}


class S3ParquetArtifactStore(LocalCASArtifactStore):
    """Use conditional S3 writes and full-byte verification, or a local test mirror."""

    def __init__(
        self, root: str | Path | None = None, *, client: S3Client | None = None,
        bucket: str = "", prefix: str = "",
    ) -> None:
        if client is None and root is None:
            raise ValueError("An S3 client or local mirror root is required")
        if client is not None and not bucket:
            raise ValueError("An S3 bucket is required with a client")
        if root is not None:
            super().__init__(root)
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def capabilities(self) -> dict[str, bool]:
        return {**super().capabilities(), "s3": self.client is not None}

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    @staticmethod
    def _status(exc: Exception) -> tuple[object, object]:
        response = getattr(exc, "response", {})
        return (response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
                response.get("Error", {}).get("Code"))

    def _write(self, key: str, source: BinaryIO, size: int) -> None:
        if self.client is None:
            raise RuntimeError("S3 client is not configured")
        try:
            self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=source,
                                   ContentLength=size, IfNoneMatch="*")
        except Exception as exc:  # noqa: BLE001 — translate only the injected client's conditional conflict.
            status, code = self._status(exc)
            if status != 412 and code != "PreconditionFailed":
                raise

    @contextmanager
    def _read(self, key: str) -> Iterator[BinaryIO]:
        if self.client is None:
            raise RuntimeError("S3 client is not configured")
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        except Exception as exc:  # noqa: BLE001 — preserve all client failures other than missing keys.
            status, code = self._status(exc)
            if status == 404 or code in {"NoSuchKey", "NotFound"}:
                raise FileNotFoundError(key) from exc
            raise
        with closing(response["Body"]) as source:
            yield source

    def _read_metadata(self, key: str) -> bytes:
        if self.client is None:
            return super()._read_metadata(key)
        with self._read(key) as source:
            return source.read()

    def _write_metadata(self, key: str, data: bytes) -> None:
        if self.client is None:
            super()._write_metadata(key, data)
        else:
            with BytesIO(data) as source:
                self._write(key, source, len(data))

    def _publish_blob(self, digest: str, source: BinaryIO, size: int) -> None:
        if self.client is None:
            super()._publish_blob(digest, source, size)
            return
        self._write(f"cas/sha256/{digest[:2]}/{digest}", source, size)
        with self._open_blob(digest):
            return

    @contextmanager
    def _open_blob(self, digest: str) -> Iterator[BinaryIO]:
        if self.client is None:
            with super()._open_blob(digest) as source:
                yield source
            return
        with SpooledTemporaryFile(max_size=CHUNK_SIZE, dir=str(resolve_scratch_dir())) as snapshot:
            hashed = sha256()
            with self._read(f"cas/sha256/{digest[:2]}/{digest}") as source:
                for chunk in file_chunks(source):
                    hashed.update(chunk)
                    snapshot.write(chunk)
            if hashed.hexdigest() != digest:
                raise ArtifactIntegrityError("S3 artifact SHA-256 verification failed")
            snapshot.seek(0)
            yield snapshot
