"""Recompute an exploratory paired comparison from accepted producer evidence."""

from pyarrow import ArrowException

from looplab.adapters.artifacts.parquet_store import ParquetStore
from looplab.core.ports import AuthorityStore
from looplab.packs.trust.stats import paired_bootstrap
from looplab.protocol import dto as d
from looplab.protocol.errors import ProtocolError


class LocalComparison:
    def __init__(self, authority: AuthorityStore, parquet: ParquetStore, access: d.AccessContext) -> None:
        self.authority = authority
        self.parquet = parquet
        self.access = access

    def __call__(self, obligation: d.Obligation, _payload: d.JSONMap) -> d.AcceptanceReceipt:
        if obligation.kind != "paired_comparison" or obligation.namespace_id != self.access.namespace_id:
            return d.AcceptanceReceipt(False, reason="Unsupported acceptance scope")
        try:
            payload = self._recompute(obligation)
        except (ArrowException, ProtocolError, OSError, KeyError, TypeError, ValueError):
            return d.AcceptanceReceipt(False, needs_backfill=True,
                                       reason="Paired comparison needs two aligned, verified per-query files")
        return d.AcceptanceReceipt(True, "paired:" + d.content_digest(payload), payload=payload)

    def _recompute(self, obligation: d.Obligation) -> dict:
        context = obligation.envelope.context
        snapshot = self.authority.snapshot(d.AuthorityQuery(obligation.namespace_id, obligation.study_id), self.access)
        attempts = {row.attempt_id: row for row in snapshot.attempts}
        designs = {row.experiment_id: row for row in snapshot.experiments}
        attempt = attempts[context["attempt_id"]]
        control = attempts[context["control_attempt_id"]]
        contract = designs[attempt.experiment_id].eval_contract
        if (contract != designs[control.experiment_id].eval_contract
                or attempt.protocol_rev != obligation.envelope.protocol_rev
                or not all(set(context[name]) <= set(row.evidence_refs)
                           for row, name in ((attempt, "attempt_facts"), (control, "control_facts")))):
            raise ValueError("The pair no longer binds the frozen evidence")
        treatment_ref, treatment = self._rows(attempt, contract)
        baseline_ref, baseline = self._rows(control, contract)
        columns = ("query_id", "cluster_id", "cohort", "weight", "eligible", "metric_name")
        if [tuple(row[key] for key in columns) for row in treatment] != [
            tuple(row[key] for key in columns) for row in baseline
        ]:
            raise ValueError("Paired rows have different identities or estimands")
        eligible = [(left, right) for left, right in zip(treatment, baseline, strict=True)
                    if left["eligible"] and left["metric_name"] == contract.endpoint]
        if any(left["weight"] != 1 for left, _ in eligible):
            raise ValueError("This comparator requires unit weights")
        bootstrap = paired_bootstrap(
            [left["value"] for left, _ in eligible], [right["value"] for _, right in eligible],
            clusters=[left["cluster_id"] for left, _ in eligible],
        )
        return {"statistical_family": contract.statistical_family, "endpoint": contract.endpoint,
                "attempt_manifest": treatment_ref, "control_manifest": baseline_ref,
                "delta": bootstrap.delta, "ci95": (bootstrap.lower, bootstrap.upper), "pairs": bootstrap.rows,
                "n_train_runs": 1, "between_run_variance_known": False, "resampling_unit": "cluster",
                "clusters": bootstrap.clusters, "scientific_assessment": d.ScientificAssessment.EXPLORATORY_ONLY,
                "implementation_assessment": d.ImplementationAssessment.NOT_CHECKED}

    def _rows(self, attempt: d.Attempt, contract: d.EvalContract) -> tuple[d.ArtifactRef, list[dict]]:
        candidates = []
        for ref in attempt.artifact_refs:
            metadata = self.parquet.artifacts.stat(ref, self.access)
            if metadata is None or metadata.media_type != "application/json" or metadata.size_bytes > 65_536:
                continue
            try:
                manifest = self.parquet.manifest(ref, self.access)
            except (OSError, ValueError, ProtocolError):
                continue
            if manifest.kind == "per_query":
                candidates.append(ref)
        if len(candidates) != 1:
            raise ValueError("Expected one producer manifest")
        (ref,) = candidates
        table = self.parquet.read_registered_per_query(
            ref, release_id=contract.release_id, scorer_closure_sha256=contract.closure_sha256,
            attempt_id=attempt.attempt_id, access=self.access,
        )
        return ref, table.to_pylist()
