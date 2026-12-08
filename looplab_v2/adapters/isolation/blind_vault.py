"""Data-only Lockbox scoring inside the vault authority's trust boundary."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
import hmac
import json
from math import fsum, isfinite
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import sqlite3
import ssl
import stat
import struct
from time import monotonic
from typing import Any, Protocol

from looplab_v2.adapters.isolation.owner_auth import PrincipalAuthenticator, PrincipalKind, _peer_uid
from looplab_v2.protocol.dto import canonical_json, content_digest
from looplab_v2.protocol.errors import ErrorCode, ProtocolError

VAULT_AUDIENCE = "looplab-blind-vault"
SCORE_CAPABILITY = "vault:score"
MAX_PREDICTION_BYTES = 8 * 1024 * 1024
MAX_PREDICTION_ROWS = 100_000
_MAX_ROW_GROUPS = 128
_MAX_FOOTER_BYTES = 64 * 1024
_MAX_NUMBER = 1e100
_HEX_DIGEST = re.compile(r"[a-f0-9]{64}")
_NONCE = re.compile(r"[a-f0-9]{48}")


class TicketState(StrEnum):
    MINTED = "MINTED"
    PRE_READ_BURNED = "PRE_READ_BURNED"
    SCORED = "SCORED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"


@dataclass(frozen=True, slots=True)
class ScoringBinding:
    store_incarnation_id: str
    attempt_id: str
    closure_sha256: str
    row_ids_sha256: str

    def __post_init__(self) -> None:
        if not self.store_incarnation_id or not self.attempt_id or not all(
            _HEX_DIGEST.fullmatch(value) for value in (self.closure_sha256, self.row_ids_sha256)
        ):
            raise ValueError("Invalid authority scoring binding")


@dataclass(frozen=True, slots=True)
class LockboxManifest:
    namespace_id: str
    study_id: str
    release_id: str
    release_digest: str
    row_count: int
    binding: ScoringBinding | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(item, str) and 0 < len(item) <= 128
                   for item in (self.namespace_id, self.study_id, self.release_id)) or (
            not isinstance(self.release_digest, str) or not _HEX_DIGEST.fullmatch(self.release_digest)
        ) or type(self.row_count) is not int or not 1 <= self.row_count <= MAX_PREDICTION_ROWS:
            raise ValueError("Invalid protected release manifest")


@dataclass(frozen=True, slots=True)
class ScoreReceipt:
    ticket_id: str
    nonce: str
    manifest_digest: str
    prediction_digest: str
    score: float
    signature: str


def _score_signature(key: bytes, receipt: ScoreReceipt) -> str:
    payload = (receipt.ticket_id, receipt.nonce, receipt.manifest_digest, receipt.prediction_digest, receipt.score)
    return hmac.digest(key, b"looplab-lockbox-mae-v1\x00" + canonical_json(payload), "sha256").hex()


def verify_score_receipt(key: bytes, receipt: ScoreReceipt) -> bool:
    """Verify a score at a trusted authority that also holds the receipt key."""
    signature = receipt.signature
    return isinstance(signature, str) and signature.isascii() and hmac.compare_digest(
        _score_signature(key, receipt), signature,
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS lockbox_ticket (
    ticket_id TEXT PRIMARY KEY,
    principal_id TEXT NOT NULL,
    namespace_id TEXT NOT NULL,
    study_id TEXT NOT NULL,
    release_id TEXT NOT NULL UNIQUE,
    release_digest TEXT NOT NULL UNIQUE,
    row_count INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('MINTED', 'PRE_READ_BURNED', 'SCORED', 'OUTCOME_UNKNOWN')),
    burned_at TEXT,
    prediction_digest TEXT,
    score_receipt BLOB,
    retracted_at TEXT
);
CREATE TABLE IF NOT EXISTS score_nonce (
    namespace_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (namespace_id, principal_id, nonce)
);
CREATE INDEX IF NOT EXISTS score_nonce_expiry ON score_nonce(expires_at);
"""


_FENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS authority_fence (
    namespace_id TEXT PRIMARY KEY, incarnation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ticket_binding (
    ticket_id TEXT PRIMARY KEY REFERENCES lockbox_ticket(ticket_id), binding BLOB NOT NULL
);
"""

def _exhausted() -> ProtocolError:
    return ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "The Lockbox ticket has already been consumed")


def _unknown() -> ProtocolError:
    return ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "The vault could not confirm a scoring outcome")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LockboxLedger:
    """Vault-local durable authority. Existing deployments reopen in read/write mode.

    Keep the database and SQLite sidecars in an operator-controlled local directory.
    The vault store has its own recovery lineage and must not be rolled back with a run.
    """

    def __init__(self, path: str | Path, *, create: bool = False) -> None:
        self.path = Path(path).absolute()
        parent = self.path.parent.stat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o022:
            raise ValueError("The vault ledger requires a protected directory")
        if create:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("The vault ledger requires a private regular file")
        with closing(self._connect()) as db:
            if create:
                if db.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                    raise RuntimeError("The vault ledger requires SQLite WAL mode")
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            elif db.execute("PRAGMA journal_mode").fetchone()[0] != "wal" or db.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('lockbox_ticket', 'score_nonce')"
            ).fetchone()[0] != 2:
                raise RuntimeError("The vault ledger schema or durability mode is unavailable")

            db.executescript("BEGIN IMMEDIATE;\n" + _FENCE_SCHEMA + "\nCOMMIT;")

    def fence_authority(self, namespace: str, expected: str | None, incarnation: str) -> tuple[str, ...]:
        """Advance the vault-local fence and atomically read back consumed tickets."""
        if not namespace or not incarnation:
            raise ValueError("An authority fence requires a namespace and incarnation")
        with self._write() as db:
            row = db.execute("SELECT incarnation FROM authority_fence WHERE namespace_id=?", (namespace,)).fetchone()
            current = row[0] if row else None
            if current not in (expected, incarnation):
                raise _unknown()
            db.execute("INSERT INTO authority_fence VALUES (?, ?) ON CONFLICT(namespace_id) "
                       "DO UPDATE SET incarnation=excluded.incarnation", (namespace, incarnation))
            return tuple(row[0] for row in db.execute(
                "SELECT ticket_id FROM lockbox_ticket WHERE namespace_id=? AND state <> 'MINTED' ORDER BY ticket_id",
                (namespace,),
            ))

    @staticmethod
    def _require_fence(db: sqlite3.Connection, namespace: str, binding: ScoringBinding | None) -> None:
        row = db.execute("SELECT incarnation FROM authority_fence WHERE namespace_id=?", (namespace,)).fetchone()
        if (row[0] if row else None) != (binding.store_incarnation_id if binding else None):
            raise _unknown()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=5, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error:
            db.close()
            raise
        return db

    def ready(self) -> bool:
        """Check storage availability without reading a ticket or label."""
        try:
            with closing(self._connect()) as db, db:
                # Test writer access without altering the ledger.
                db.execute("BEGIN IMMEDIATE")
                return (db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                        and db.execute("PRAGMA synchronous").fetchone()[0] == 2
                        and db.execute("SELECT COUNT(*) FROM sqlite_schema WHERE name IN "
                                       "('lockbox_ticket', 'score_nonce') AND type = 'table'").fetchone()[0] == 2)
        except sqlite3.Error:
            return False

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def mint(self, ticket_id: str, manifest: LockboxManifest, *, principal_id: str) -> None:
        """Register a verified, disjoint release through the owner-only vault interface."""
        if not isinstance(ticket_id, str) or not 0 < len(ticket_id) <= 128 or (
            not principal_id.startswith("worker:") or len(principal_id) <= len("worker:")
        ):
            raise ValueError("A Lockbox ticket requires a worker identity and a valid ticket ID")
        try:
            with self._write() as db:
                self._require_fence(db, manifest.namespace_id, manifest.binding)
                db.execute(
                    """INSERT INTO lockbox_ticket
                       (ticket_id, principal_id, namespace_id, study_id, release_id, release_digest, row_count, state)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'MINTED')""",
                    (ticket_id, principal_id, manifest.namespace_id, manifest.study_id, manifest.release_id,
                     manifest.release_digest, manifest.row_count),
                )
                if manifest.binding is not None:
                    db.execute("INSERT INTO ticket_binding VALUES (?, ?)",
                               (ticket_id, canonical_json(manifest.binding)))
        except sqlite3.IntegrityError:
            raise ProtocolError(ErrorCode.LOCKBOX_EXHAUSTED, "A ticket or release is already registered") from None

    def ticket_state(self, ticket_id: str) -> TicketState | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT state FROM lockbox_ticket WHERE ticket_id = ?", (ticket_id,)).fetchone()
        return TicketState(row[0]) if row else None

    def retract(self, ticket_id: str) -> None:
        """Record retraction without undoing consumption or deleting score evidence."""
        with self._write() as db:
            changed = db.execute(
                """UPDATE lockbox_ticket SET retracted_at = COALESCE(retracted_at, ?)
                   WHERE ticket_id = ? AND state <> 'MINTED'""", (_utc_now(), ticket_id),
            ).rowcount
            if changed != 1:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Retraction requires a consumed ticket")

    def _reserve_nonce(
        self, ticket_id: str, namespace: str, principal: str, nonce: str, expires: int, now: float,
    ) -> LockboxManifest:
        with self._write() as db:
            row = db.execute(
                """SELECT study_id, release_id, release_digest, row_count, state FROM lockbox_ticket
                   WHERE ticket_id = ? AND namespace_id = ? AND principal_id = ?""",
                (ticket_id, namespace, principal),
            ).fetchone()
            if row is None:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Credential cannot use this Lockbox ticket")
            if now >= expires:
                raise ProtocolError(ErrorCode.UNAUTHENTICATED, "The vault workload credential has expired")
            db.execute("DELETE FROM score_nonce WHERE expires_at <= ?", (now,))
            try:
                db.execute("INSERT INTO score_nonce VALUES (?, ?, ?, ?)", (namespace, principal, nonce, expires))
            except sqlite3.IntegrityError:
                raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Vault request nonce was already used") from None
            if row[4] != TicketState.MINTED:
                raise _exhausted()
            record = db.execute("SELECT binding FROM ticket_binding WHERE ticket_id=?", (ticket_id,)).fetchone()
            binding = ScoringBinding(**json.loads(record[0])) if record else None
            self._require_fence(db, namespace, binding)
        return LockboxManifest(namespace, row[0], row[1], row[2], row[3], binding)

    def _burn(self, ticket_id: str, prediction_digest: str, manifest: LockboxManifest | None = None) -> None:
        with self._write() as db:
            if manifest is None:
                ticket = db.execute(
                    "SELECT namespace_id FROM lockbox_ticket WHERE ticket_id=? "
                    "AND ticket_id NOT IN (SELECT ticket_id FROM ticket_binding)", (ticket_id,),
                ).fetchone()
                if ticket is None:
                    raise _unknown()
                self._require_fence(db, ticket[0], None)
            else:
                self._require_fence(db, manifest.namespace_id, manifest.binding)
            changed = db.execute(
                """UPDATE lockbox_ticket SET state = 'PRE_READ_BURNED', burned_at = ?, prediction_digest = ?
                   WHERE ticket_id = ? AND state = 'MINTED'""", (_utc_now(), prediction_digest, ticket_id),
            ).rowcount
            if changed != 1:
                raise _exhausted()

    def _settle(self, ticket_id: str, receipt: ScoreReceipt | None) -> bool:
        with self._write() as db:
            row = db.execute(
                """UPDATE lockbox_ticket SET state = ?, score_receipt = ?
                   WHERE ticket_id = ? AND state = 'PRE_READ_BURNED' RETURNING retracted_at""",
                (TicketState.SCORED if receipt else TicketState.OUTCOME_UNKNOWN,
                 canonical_json(receipt) if receipt else None, ticket_id),
            ).fetchone()
            if row is None:
                raise _unknown()
        return row[0] is None


def _bounded_number(value: object) -> bool:
    return type(value) in (float, int) and -_MAX_NUMBER <= value <= _MAX_NUMBER


def _invalid_predictions() -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, "Expected bounded, aligned numeric Parquet predictions")


def _read_predictions(payload: bytes, row_count: int, binding: ScoringBinding | None = None) -> list[float]:
    # The wire format accepts a single flat table and forbids embedded Arrow schemas,
    # extension types, external column paths, and compressed pages.
    if len(payload) < 12 or payload[:4] != b"PAR1" or payload[-4:] != b"PAR1":
        raise _invalid_predictions()
    footer_size = struct.unpack_from("<I", payload, len(payload) - 8)[0]
    if not 0 < footer_size <= min(_MAX_FOOTER_BYTES, len(payload) - 12):
        raise _invalid_predictions()
    # Compact Thrift stores string bytes verbatim. Reject embedded Arrow schemas
    # before opening an Arrow reader, including schema conversion during setup.
    data_end = len(payload) - footer_size - 8
    if b"ARROW:schema" in payload[data_end:-8]:
        raise _invalid_predictions()
    import pyarrow as pa
    import pyarrow.parquet as pq

    try:
        with pq.ParquetFile(
            pa.BufferReader(payload), pre_buffer=False, thrift_string_size_limit=_MAX_FOOTER_BYTES,
            thrift_container_size_limit=_MAX_FOOTER_BYTES, schema_depth_limit=3, page_checksum_verification=True,
            arrow_extensions_enabled=False,
        ) as file:
            metadata = file.metadata
            schema = metadata.schema
            expected = {b"looplab.binding": canonical_json(binding)} if binding else {}
            if (
                (metadata.metadata or {}) != expected or metadata.num_rows != row_count
                or not 1 <= metadata.num_row_groups <= _MAX_ROW_GROUPS
                or schema.names != ["row_index", "prediction"] or len(schema) != 2
            ):
                raise _invalid_predictions()
            for i, physical_type in enumerate(("INT64", "DOUBLE")):
                col = schema.column(i)
                if (
                    col.path != col.name or col.physical_type != physical_type or col.max_repetition_level
                    or col.max_definition_level > 1 or col.converted_type != "NONE" or str(col.logical_type) != "None"
                ):
                    raise _invalid_predictions()
            total_rows = 0
            total_bytes = 0
            for i in range(metadata.num_row_groups):
                group = metadata.row_group(i)
                total_rows += group.num_rows
                if group.num_rows < 1 or total_rows > row_count:
                    raise _invalid_predictions()
                for j in range(2):
                    col = group.column(j)
                    start = col.data_page_offset
                    size = col.total_uncompressed_size
                    total_bytes += size
                    if (col.file_path or col.has_dictionary_page or col.compression != "UNCOMPRESSED"
                            or not set(col.encodings) <= {"PLAIN", "RLE", "BIT_PACKED"}
                            or col.num_values != group.num_rows
                            or col.total_compressed_size != size or start is None or start < 4
                            or size <= 0 or start + size > data_end or total_bytes > data_end - 4):
                        raise _invalid_predictions()
            if total_rows != row_count:
                raise _invalid_predictions()
            table = file.read(use_threads=False)
            rows = table.column(0).to_pylist()
            predictions = table.column(1).to_pylist()
    except (pa.ArrowException, ValueError, OSError, TypeError, OverflowError):
        raise _invalid_predictions() from None
    if rows != list(range(row_count)) or len(predictions) != row_count or not all(map(_bounded_number, predictions)):
        raise _invalid_predictions()
    return predictions


def encode_predictions(values: Sequence[float], *, binding: ScoringBinding | None = None) -> bytes:
    """Encode a numeric vector as the vault's bounded, data-only Parquet format."""
    if not 1 <= len(values) <= MAX_PREDICTION_ROWS or not all(map(_bounded_number, values)):
        raise _invalid_predictions()
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table({"row_index": pa.array(range(len(values)), type=pa.int64()),
                      "prediction": pa.array(values, type=pa.float64())})
    with pa.BufferOutputStream() as sink:
        with pq.ParquetWriter(sink, table.schema, compression="NONE", use_dictionary=False, store_schema=False,
                              write_statistics=False, write_page_checksum=True) as writer:
            if binding is not None:
                writer.add_key_value_metadata({b"looplab.binding": canonical_json(binding)})
            writer.write_table(table)
        return sink.getvalue().to_pybytes()


class BlindVaultService:
    """Read labels only after an authenticated, validated submission burns its ticket."""

    def __init__(
        self, authenticator: PrincipalAuthenticator, ledger: LockboxLedger,
        read_labels: Callable[[LockboxManifest], Sequence[float]], *, signing_key: bytes,
    ) -> None:
        if len(signing_key) < 32:
            raise ValueError("Vault receipt key must contain at least 32 bytes")
        self.authenticator = authenticator
        self.ledger = ledger
        self._read_labels = read_labels
        self._signing_key = signing_key

    def score(self, token: str, ticket_id: str, nonce: str, predictions: bytes) -> ScoreReceipt:
        if not isinstance(ticket_id, str) or not 0 < len(ticket_id) <= 128 or (
            not isinstance(nonce, str) or not _NONCE.fullmatch(nonce)
        ):
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "A valid vault ticket and nonce are required")
        principal = self.authenticator.verify_token(token, audience=VAULT_AUDIENCE, scope=ticket_id)
        if principal.kind != PrincipalKind.WORKER or principal.access.capabilities != (SCORE_CAPABILITY,) or (
            principal.expires_at is None
        ):
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "A scoped scoring workload credential is required")
        if type(predictions) is not bytes or len(predictions) > MAX_PREDICTION_BYTES:
            raise _invalid_predictions()
        try:
            manifest = self.ledger._reserve_nonce(
                ticket_id, principal.access.namespace_id, principal.access.principal_id, nonce, principal.expires_at,
                self.authenticator.credential_time(),
            )
            values = _read_predictions(predictions, manifest.row_count, manifest.binding)
            self.authenticator.verify_token(token, audience=VAULT_AUDIENCE, scope=ticket_id)
            digest = sha256(predictions).hexdigest()
            # SQLite FULL commits this transaction before control reaches the label reader.
            self.ledger._burn(ticket_id, digest, manifest)
        except sqlite3.Error:
            raise _unknown() from None
        try:
            labels = self._read_labels(manifest)
            if len(labels) != manifest.row_count or not all(map(_bounded_number, labels)):
                raise ValueError("Protected release failed validation")
            score = fsum(abs(value - label) / manifest.row_count for value, label in zip(values, labels, strict=True))
            manifest_record = asdict(manifest)
            if manifest.binding is None:
                del manifest_record["binding"]
            unsigned = ScoreReceipt(ticket_id, nonce, content_digest(manifest_record), digest, score, "")
            receipt = replace(unsigned, signature=_score_signature(self._signing_key, unsigned))
        except Exception:  # noqa: BLE001 — contain label-reader failures without disclosing protected data.
            try:
                self.ledger._settle(ticket_id, None)
            except sqlite3.Error:
                raise _unknown() from None
            raise _unknown() from None
        try:
            visible = self.ledger._settle(ticket_id, receipt)
        except sqlite3.Error:
            raise _unknown() from None
        if not visible:
            raise _exhausted()
        return receipt


class VaultTransport(Protocol):
    def score(self, token: str, ticket_id: str, nonce: str, predictions: bytes) -> ScoreReceipt: ...


class BlindVaultClient:
    """Submit with a fresh nonce and check that the receipt binds the request."""

    def __init__(self, transport: VaultTransport) -> None:
        self.transport = transport

    def score(self, token: str, ticket_id: str, predictions: bytes) -> ScoreReceipt:
        nonce = secrets.token_hex(24)
        receipt = self.transport.score(token, ticket_id, nonce, predictions)
        if (receipt.ticket_id, receipt.nonce, receipt.prediction_digest) != (
            ticket_id, nonce, sha256(predictions).hexdigest(),
        ):
            raise _unknown()
        return receipt


# A bounded header frame carries only routing and authentication data. Prediction bytes
# travel in a second frame. There is one request per connection and no streaming reply.
_MAX_WIRE_HEADER = 8192
_REQUEST_FRAME = struct.Struct("!II")
_REPLY_FRAME = struct.Struct("!I")
_WIRE_VERSION = 1


def _recv(connection: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray(size)
    position = 0
    view = memoryview(data)
    while position < size:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Vault frame deadline expired")
        connection.settimeout(remaining)
        received = connection.recv_into(view[position:])
        if not received:
            raise OSError("Incomplete vault request or response")
        position += received
    return bytes(data)


class _VaultHandler(socketserver.BaseRequestHandler):
    request: socket.socket
    server: VaultUnixServer | VaultTLSServer

    def handle(self) -> None:
        try:
            timeout = self.request.gettimeout()
            if timeout is None:
                raise OSError("Vault connections require a finite receive deadline")
            deadline = monotonic() + timeout
            header_size, payload_size = _REQUEST_FRAME.unpack(_recv(self.request, _REQUEST_FRAME.size, deadline))
            if not 0 < header_size <= _MAX_WIRE_HEADER or payload_size > MAX_PREDICTION_BYTES:
                raise _invalid_predictions()
            header = json.loads(_recv(self.request, header_size, deadline))
            if type(header) is not dict or (
                "version" not in header or
                type(header["version"]) is not int or header["version"] != _WIRE_VERSION
            ):
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid vault request header")
            vault = self.server.vault
            if set(header) == {"version", "probe"} and payload_size == 0:
                nonce = header["probe"]
                if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
                    raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid vault probe challenge")
                if not vault.ledger.ready():
                    raise ProtocolError(ErrorCode.ISOLATION_UNENFORCEABLE, "The durable vault ledger is unavailable")
                response = {"version": _WIRE_VERSION, "probe": nonce}
            elif set(header) == {"version", "token", "ticket", "nonce"} and payload_size:
                predictions = _recv(self.request, payload_size, deadline)
                response = {"receipt": vault.score(header["token"], header["ticket"], header["nonce"], predictions)}
            else:
                raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid vault request header")
        except ProtocolError as error:
            response = {"code": error.code, "message": error.detail.message}
        except (ValueError, RecursionError):
            response = {"code": ErrorCode.INVALID_REQUEST, "message": "Invalid vault request header"}
        except OSError:
            return
        payload = canonical_json(response)
        try:
            self.request.sendall(_REPLY_FRAME.pack(len(payload)) + payload)
        except OSError:
            # The caller may have disconnected after an irreversible burn.
            return


class VaultUnixServer(socketserver.UnixStreamServer):
    """Local vault listener. The socket directory must be protected from replacement."""

    def __init__(
        self, path: str | Path, vault: BlindVaultService, *, timeout_s: float = 10, worker_gid: int | None = None,
    ) -> None:
        if not isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("The vault requires a finite positive socket timeout")
        self.vault = vault
        self._timeout_s = timeout_s
        self._path = Path(path).absolute()
        parent = self._path.parent.stat()
        if parent.st_mode & 0o022 or parent.st_uid not in (0, os.geteuid()):
            raise ValueError("The vault socket requires a protected directory")
        if worker_gid is not None and (type(worker_gid) is not int or worker_gid <= 0):
            raise ValueError("The vault socket group must be unprivileged")
        self._socket_identity: tuple[int, int] | None = None
        super().__init__(str(self._path), _VaultHandler, bind_and_activate=False)
        with ExitStack() as cleanup:
            cleanup.callback(self.server_close)
            self.server_bind()
            info = self._path.lstat()
            self._socket_identity = info.st_dev, info.st_ino
            if worker_gid is not None:
                os.chown(self._path, -1, worker_gid)
            self._path.chmod(0o600 if worker_gid is None else 0o660)
            self.server_activate()
            cleanup.pop_all()

    def get_request(self) -> tuple[socket.socket, str]:
        connection, address = super().get_request()
        with ExitStack() as cleanup:
            cleanup.enter_context(connection)
            connection.settimeout(self._timeout_s)
            cleanup.pop_all()
        return connection, address

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if self._socket_identity is not None:
                with suppress(FileNotFoundError):
                    info = self._path.lstat()
                    if (info.st_dev, info.st_ino) == self._socket_identity:
                        self._path.unlink()
                self._socket_identity = None


class VaultTLSServer(socketserver.TCPServer):
    """TCP listener with mandatory client certificates and scoped workload tokens."""

    def __init__(
        self, address: tuple[str, int], vault: BlindVaultService, context: ssl.SSLContext,
        *, timeout_s: float = 10,
    ) -> None:
        if context.protocol != ssl.PROTOCOL_TLS_SERVER or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("The vault requires a mutual TLS server context")
        if not isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("The vault requires a finite positive socket timeout")
        self.vault = vault
        self._context = context
        self._timeout_s = timeout_s
        super().__init__(address, _VaultHandler)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        connection, address = super().get_request()
        with ExitStack() as cleanup:
            cleanup.enter_context(connection)
            connection.settimeout(self._timeout_s)
            if self._context.verify_mode != ssl.CERT_REQUIRED:
                raise OSError("The vault requires a mutual TLS server context")
            secure = cleanup.enter_context(self._context.wrap_socket(connection, server_side=True))
            if not secure.getpeercert():
                raise OSError("Client certificate is required")
            cleanup.pop_all()
        return secure, address


class VaultSocketTransport:
    """Client for a private Unix socket or an authenticated TLS endpoint."""

    def __init__(
        self, address: str | Path | tuple[str, int], *, context: ssl.SSLContext | None = None,
        server_hostname: str | None = None, timeout_s: float = 10, expected_uid: int | None = None,
    ) -> None:
        if not isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("The vault requires a finite positive socket timeout")
        if isinstance(address, tuple):
            if (context is None or context.protocol != ssl.PROTOCOL_TLS_CLIENT or
                    context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname):
                raise ValueError("Remote vaults require verified TLS with hostname checking")
            if expected_uid is not None:
                raise ValueError("A peer UID requires a Unix endpoint")
        elif context is not None or server_hostname is not None:
            raise ValueError("TLS configuration requires a TCP endpoint")
        if expected_uid is not None and (type(expected_uid) is not int or expected_uid < 0):
            raise ValueError("A valid vault UID is required")
        self._address = address if isinstance(address, tuple) else Path(address).absolute()
        self._context = context
        self._hostname = server_hostname
        self._timeout_s = timeout_s
        self._expected_uid = os.geteuid() if expected_uid is None else expected_uid

    def separates_worker(self, worker_uid: int) -> bool:
        """The local profile requires a distinct worker UID and trusted judge directory."""
        if isinstance(self._address, tuple):
            return True
        if worker_uid <= 0 or worker_uid == self._expected_uid:
            return False
        try:
            parent = self._address.parent.stat()
            return (
                parent.st_uid in (0, self._expected_uid) and not parent.st_mode & 0o022
                and all(part.stat().st_uid != worker_uid and not part.stat().st_mode & 0o002
                        for part in self._address.parent.parents)
            )
        except OSError:
            return False

    @contextmanager
    def _connect(self) -> Iterator[socket.socket]:
        address = self._address
        if isinstance(address, tuple):
            context = self._context
            if context is None or not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
                raise _unknown()
            with (
                socket.create_connection(address, timeout=self._timeout_s) as connection,
                context.wrap_socket(connection, server_hostname=self._hostname or address[0]) as secure,
            ):
                yield secure
        else:
            with socket.socket(socket.AF_UNIX) as connection:
                connection.settimeout(self._timeout_s)
                connection.connect(os.fspath(address))
                if _peer_uid(connection) != self._expected_uid:
                    raise _unknown()
                yield connection

    def _exchange(self, header: bytes, payload: bytes) -> dict[str, Any]:
        with self._connect() as connection:
            connection.sendall(_REQUEST_FRAME.pack(len(header), len(payload)) + header)
            if payload:
                connection.sendall(payload)
            deadline = monotonic() + self._timeout_s
            size, = _REPLY_FRAME.unpack(_recv(connection, _REPLY_FRAME.size, deadline))
            if not 0 < size <= _MAX_WIRE_HEADER:
                raise _unknown()
            response = json.loads(_recv(connection, size, deadline))
        if type(response) is not dict:
            raise _unknown()
        if set(response) == {"code", "message"} and isinstance(response["message"], str):
            raise ProtocolError(ErrorCode(response["code"]), response["message"])
        return response

    def probe(self, nonce: str) -> str:
        """Challenge the configured peer without submitting a scoring ticket."""
        request = {"version": _WIRE_VERSION, "probe": nonce}
        try:
            if not _NONCE.fullmatch(nonce) or self._exchange(canonical_json(request), b"") != request:
                raise _unknown()
        except (OSError, ValueError, RecursionError, TypeError):
            raise _unknown() from None
        return "vault-probe:" + content_digest((str(self._address), nonce))

    def score(self, token: str, ticket_id: str, nonce: str, predictions: bytes) -> ScoreReceipt:
        header = canonical_json({"version": _WIRE_VERSION, "token": token, "ticket": ticket_id, "nonce": nonce})
        if len(header) > _MAX_WIRE_HEADER or not 0 < len(predictions) <= MAX_PREDICTION_BYTES:
            raise _invalid_predictions()
        try:
            response = self._exchange(header, predictions)
            if set(response) != {"receipt"}:
                raise _unknown()
            receipt = ScoreReceipt(**response["receipt"])
            if (not all(isinstance(item, str) and _HEX_DIGEST.fullmatch(item) for item in (
                receipt.prediction_digest, receipt.manifest_digest, receipt.signature,
            )) or (receipt.ticket_id, receipt.nonce) != (ticket_id, nonce)
                    or type(receipt.score) not in (float, int) or not 0 <= receipt.score <= 2 * _MAX_NUMBER
                    or receipt.prediction_digest != sha256(predictions).hexdigest()):
                raise _unknown()
            return receipt
        except (OSError, ValueError, RecursionError, TypeError, KeyError):
            raise _unknown() from None
