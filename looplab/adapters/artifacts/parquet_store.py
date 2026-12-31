"""Write and read ordered, digest-bound scoring and prediction tables."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from tempfile import SpooledTemporaryFile
from typing import Literal

import pyarrow as pa
import pyarrow.parquet as pq

from looplab.core.ports import ArtifactStore
from looplab.protocol.dto import AccessContext, ArtifactRef, BlobPut, canonical_json
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.protocol.scratch import resolve_scratch_dir

from .local_cas import CHUNK_SIZE, ArtifactIntegrityError, file_chunks, require_digest

PER_QUERY_SCHEMA = pa.schema([
    pa.field("query_id", pa.string(), nullable=False),
    pa.field("cluster_id", pa.string(), nullable=False),
    pa.field("cohort", pa.string(), nullable=False),
    pa.field("weight", pa.float64(), nullable=False),
    pa.field("eligible", pa.bool_(), nullable=False),
    pa.field("metric_name", pa.string(), nullable=False),
    pa.field("value", pa.float64(), nullable=False),
    pa.field("baseline_value", pa.float64()),
])
_PARQUET = "application/vnd.apache.parquet"
_BINDING = b"looplab.parquet/v1"
TableKind = Literal["per_query", "predictions"]


@dataclass(frozen=True, slots=True)
class ParquetManifest:
    kind: TableKind
    release_id: str
    scorer_closure_sha256: str
    attempt_id: str
    row_count: int
    schema_hash: str
    row_ids_sha256: str
    parquet_sha256: str

    @property
    def artifact(self) -> ArtifactRef:
        return ArtifactRef(self.parquet_sha256)


def _invalid(message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.INVALID_REQUEST, message)


def _validate_table(
    table: pa.Table, kind: TableKind, expected_row_ids: Sequence[str],
    expected_cohorts: Sequence[str] = (),
) -> None:
    id_column = "query_id" if kind == "per_query" else "row_id"
    if (
        len(set(table.column_names)) != table.num_columns
        or id_column not in table.column_names
        or table.schema.field(id_column).type != pa.string()
    ):
        raise _invalid(f"Table requires a unique string {id_column} column")
    if len(expected_row_ids) != table.num_rows:
        raise _invalid("Table row count differs from the expected row count")
    row_ids = table[id_column].to_pylist()
    if any(not row_id or type(row_id) is not str for row_id in row_ids) or (
        len(set(row_ids)) != len(row_ids)
    ):
        raise _invalid(f"Table contains null, empty, or duplicate {id_column} values")
    if row_ids != list(expected_row_ids):
        raise _invalid(f"Table {id_column} values differ from the expected order")
    if kind == "per_query":
        if not table.schema.equals(PER_QUERY_SCHEMA):
            raise _invalid("Unexpected per-query schema")
        for field in PER_QUERY_SCHEMA:
            if not field.nullable and table[field.name].null_count:
                raise _invalid(f"Per-query field {field.name} contains nulls")
        cohorts = set(table["cohort"].to_pylist())
        if not set(expected_cohorts) <= cohorts:
            raise _invalid("Per-query table is missing a required cohort")
        for name in ("cluster_id", "cohort", "metric_name"):
            if "" in table[name].to_pylist():
                raise _invalid(f"Per-query field {name} contains empty values")
        for name in ("weight", "value", "baseline_value"):
            if any(value is not None and (not isfinite(value) or name == "weight" and value < 0)
                   for value in table[name].to_pylist()):
                raise _invalid(f"Per-query field {name} contains invalid numbers")


def _binding(
    kind: TableKind, release_id: str, scorer_closure_sha256: str, attempt_id: str,
    expected_row_ids: Sequence[str],
) -> dict[str, object]:
    if not release_id or not attempt_id:
        raise _invalid("Parquet release and attempt IDs are required")
    return {"kind": kind, "release_id": release_id,
            "scorer_closure_sha256": require_digest(scorer_closure_sha256), "attempt_id": attempt_id,
            "row_count": len(expected_row_ids),
            "row_ids_sha256": sha256(canonical_json(tuple(expected_row_ids))).hexdigest()}


class ParquetStore:
    """Persist the Parquet bytes and a separate CAS manifest, both immutable."""

    def __init__(self, artifacts: ArtifactStore) -> None:
        self.artifacts = artifacts

    def write_per_query(
        self, rows: pa.Table | Iterable[Mapping[str, object]], *, expected_row_ids: Sequence[str],
        release_id: str, scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
        expected_cohorts: Sequence[str] = (),
    ) -> ArtifactRef:
        if not isinstance(rows, pa.Table):
            rows = pa.Table.from_pylist(list(rows), schema=PER_QUERY_SCHEMA)
        if rows.column_names != PER_QUERY_SCHEMA.names or any(
            rows.schema.field(field.name).type != field.type for field in PER_QUERY_SCHEMA
        ):
            raise _invalid("Unexpected per-query schema")
        if any(rows[field.name].null_count for field in PER_QUERY_SCHEMA if not field.nullable):
            raise _invalid("Per-query table contains nulls in required fields")
        table = pa.Table.from_arrays(rows.columns, schema=PER_QUERY_SCHEMA)
        return self._write(table, "per_query", expected_row_ids, release_id, scorer_closure_sha256,
                           attempt_id, access, expected_cohorts)

    def write_predictions(
        self, table: pa.Table, *, expected_row_ids: Sequence[str], release_id: str,
        scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
    ) -> ArtifactRef:
        return self._write(table, "predictions", expected_row_ids, release_id, scorer_closure_sha256,
                           attempt_id, access)

    def _write(
        self, table: pa.Table, kind: TableKind, expected_row_ids: Sequence[str], release_id: str,
        scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
        expected_cohorts: Sequence[str] = (),
    ) -> ArtifactRef:
        _validate_table(table, kind, expected_row_ids, expected_cohorts)
        bound = _binding(kind, release_id, scorer_closure_sha256, attempt_id, expected_row_ids)
        table = table.replace_schema_metadata({_BINDING: canonical_json(bound)})
        with SpooledTemporaryFile(max_size=CHUNK_SIZE, dir=str(resolve_scratch_dir())) as stream:
            pq.write_table(table, stream, compression="zstd")
            size = stream.tell()
            stream.seek(0)
            with pq.ParquetFile(stream) as parquet:
                schema = parquet.schema_arrow.remove_metadata()
            stream.seek(0)
            artifact = self.artifacts.put(BlobPut(_PARQUET, size), file_chunks(stream), access)
        if not artifact.verified:
            raise ArtifactIntegrityError("Parquet bytes failed storage verification")
        manifest = {**bound, "schema_hash": sha256(schema.serialize().to_pybytes()).hexdigest(),
                    "parquet_sha256": artifact.ref.sha256}
        receipt = self.artifacts.put(BlobPut("application/json"), (canonical_json(manifest),), access)
        if not receipt.verified:
            raise ArtifactIntegrityError("Parquet manifest failed storage verification")
        return receipt.ref

    def manifest(self, ref: ArtifactRef, access: AccessContext) -> ParquetManifest:
        with self.artifacts.open(ref, None, access) as stream:
            try:
                encoded = stream.read(65537)
                if len(encoded) > 65536:
                    raise ValueError("Parquet manifest exceeds the size limit")
                result = ParquetManifest(**json.loads(encoded))
            except (TypeError, ValueError, RecursionError) as exc:
                raise ArtifactIntegrityError("Invalid Parquet manifest") from exc
        return result

    def read_per_query(
        self, ref: ArtifactRef, *, expected_row_ids: Sequence[str], release_id: str,
        scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
        expected_cohorts: Sequence[str] = (),
    ) -> pa.Table:
        return self._read(ref, "per_query", expected_row_ids, release_id, scorer_closure_sha256,
                          attempt_id, access, expected_cohorts)

    def read_registered_per_query(
        self, ref: ArtifactRef, *, release_id: str, scorer_closure_sha256: str,
        attempt_id: str, access: AccessContext,
    ) -> pa.Table:
        """Verify an attached producer manifest and its ordered row commitment."""
        manifest = self.manifest(ref, access)
        if (manifest.kind, manifest.release_id, manifest.scorer_closure_sha256, manifest.attempt_id) != (
            "per_query", release_id, scorer_closure_sha256, attempt_id,
        ):
            raise ArtifactIntegrityError("Per-query evidence belongs to another contract or attempt")
        with self.artifacts.open(manifest.artifact, None, access) as stream, pq.ParquetFile(stream) as parquet:
            if parquet.metadata.num_rows != manifest.row_count:
                raise ArtifactIntegrityError("Per-query row count differs from the producer manifest")
            row_ids = parquet.read(columns=["query_id"])["query_id"].to_pylist()
        return self.read_per_query(ref, expected_row_ids=row_ids, release_id=release_id,
                                   scorer_closure_sha256=scorer_closure_sha256, attempt_id=attempt_id, access=access)

    def read_predictions(
        self, ref: ArtifactRef, *, expected_row_ids: Sequence[str], release_id: str,
        scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
    ) -> pa.Table:
        return self._read(ref, "predictions", expected_row_ids, release_id, scorer_closure_sha256,
                          attempt_id, access)

    def _read(
        self, ref: ArtifactRef, kind: TableKind, expected_row_ids: Sequence[str], release_id: str,
        scorer_closure_sha256: str, attempt_id: str, access: AccessContext,
        expected_cohorts: Sequence[str] = (),
    ) -> pa.Table:
        bound = _binding(kind, release_id, scorer_closure_sha256, attempt_id, expected_row_ids)
        manifest = self.manifest(ref, access)
        if any(type(getattr(manifest, key)) is not type(value) or getattr(manifest, key) != value
               for key, value in bound.items()):
            raise ArtifactIntegrityError("Parquet manifest differs from the required identity or row alignment")
        with self.artifacts.open(manifest.artifact, None, access) as stream, pq.ParquetFile(stream) as parquet:
            schema = parquet.schema_arrow
            if (schema.metadata or {}).get(_BINDING) != canonical_json(bound) or (
                parquet.metadata.num_rows != manifest.row_count
                or sha256(schema.remove_metadata().serialize().to_pybytes()).hexdigest() != manifest.schema_hash
            ):
                raise ArtifactIntegrityError("Parquet data does not match its manifest")
            table = parquet.read().replace_schema_metadata(None)
        _validate_table(table, kind, expected_row_ids, expected_cohorts)
        return table
