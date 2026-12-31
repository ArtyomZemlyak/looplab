"""Transactional coordinator shared by all transports.

Authority callbacks read a consistent snapshot and return an atomic CommitPlan.
Durable outbox consumers own any effect that can outlive that transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import isfinite
from threading import Condition
from time import monotonic
from types import ModuleType
from typing import Any, TypeGuard
from uuid import uuid4

from looplab.protocol import commands as cmd, dto as d
from looplab.protocol.errors import ErrorCode as E, ProtocolError, refuse_admission

_WriteRequest = (
    cmd.StartCommand | cmd.SubmitCommand | cmd.AckCommand | cmd.NextCommand | cmd.FinishCommand
    | d.StagePlacement | d.StageUpdate | d.StageCustodyUpdate
)
_WriteResult = tuple[
    d.JSONMap | ProtocolError, tuple[d.AuthorityEvent, ...], d.AuthorityChanges, tuple[d.OutboxItem, ...],
]


def _finite_float(value: object) -> TypeGuard[int | float]:
    """Check that the value is numeric and representable as a finite float."""
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class KernelRules:
    """Pure kernel modules supplied by the package composition root."""

    leases: ModuleType
    meter: ModuleType
    policy: ModuleType
    state_machine: ModuleType


class KernelService:
    def __init__(
        self, authority: Any, *, rules: KernelRules, knowledge: Any = None, knowledge_sync: Any = None,
        artifacts: Any = None, compute: Any = None, allocator: Any = None, isolation: Any = None, agent: Any = None,
        waves: Any = None, event_sink: Any = None, publisher: Any = None, blades: Any = None,
        accept: Mapping[d.AcceptanceMode, Callable[[d.Obligation, d.JSONMap], d.AcceptanceReceipt]] | None = None,
        wait_for_change: Callable[[d.Cursor, float, d.AccessContext], None] | None = None,
        validate_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
        validate_admission: Callable[[d.Study, d.Experiment, tuple[d.StageSpec, ...]], None] | None = None,
        verify_fidelity: Callable[[d.Attempt, d.StageRun, d.AccessContext], d.JSONMap] | None = None,
        verify_protected: Callable[[d.ProtectedAdmission | d.ProtectedDisclosure], bool] | None = None,
        resolve_blades: Callable[[d.Study], tuple[d.FrozenManifest, ...]] | None = None,
        build_report_bundle: Callable[[d.AuthoritySnapshot, str, d.AccessContext], tuple[str, d.JSONMap]] | None = None,
        reporting_config: Mapping[str, object] | None = None,
        record_external_publication: Callable[[d.Study, d.Obligation, d.AcceptanceReceipt], None] | None = None,
        list_external_publications: Callable[[str, str | None], tuple[d.JSONMap, ...]] | None = None,
    ) -> None:
        # The composition root types injected adapters against the ports to keep this module independent.
        self._rules = rules
        self.authority = authority
        self.knowledge = knowledge
        self.knowledge_sync = knowledge_sync
        self.artifacts = artifacts
        self.compute = compute
        self.allocator = allocator
        self.isolation = isolation
        self.agent = agent
        self.waves = waves
        self.event_sink = event_sink
        self.publisher = publisher
        self.publication_preview: Callable[[d.Study, str], d.JSONMap] | None = None
        self.blades = blades
        self._accept = dict(accept or {})
        self._wait_hook = wait_for_change
        self._validate_execution = validate_execution
        self._validate_admission = validate_admission
        self._resolve_blades = resolve_blades
        self._verify_protected = verify_protected
        self._verify_fidelity = verify_fidelity
        self._build_report_bundle = build_report_bundle
        self._reporting_config = dict(reporting_config or {})
        self.record_external_publication = record_external_publication
        self.list_external_publications = list_external_publications
        self._condition = Condition()
        self._latest: dict[str, int] = {}

    def dispatch(
        self, verb: str, arguments: d.JSONMap, access: d.AccessContext,
    ) -> d.CommandReceipt | d.AuthoritySnapshot | dict[str, object]:
        """Transport boundary. Authenticated access is always supplied separately."""
        request = cmd.parse_command(verb, arguments)
        if isinstance(request, cmd.WaitCommand):
            return self.wait(request, access)
        return getattr(self, verb)(request, access)

    @staticmethod
    def _require(access: d.AccessContext, *capabilities: str) -> None:
        if not access.principal_id or not access.namespace_id:
            raise ProtocolError(E.UNAUTHENTICATED, "An authenticated principal is required")
        if access.role in {"owner", "driver"} and capabilities == ("read",):
            return
        if access.role != "owner" and not set(capabilities).intersection(access.capabilities):
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "The principal lacks the requested capability")

    @staticmethod
    def _study(snapshot: d.AuthoritySnapshot, study_id: str) -> d.Study:
        study = next((row for row in snapshot.studies if row.study_id == study_id and
                      row.namespace_id == snapshot.namespace_id), None)
        if study is None:
            raise ProtocolError(E.INVALID_REQUEST, "Study is unavailable")
        return study

    @staticmethod
    def _protocol(snapshot: d.AuthoritySnapshot, study: d.Study) -> d.ProtocolRevision:
        revision = next((row for row in snapshot.revisions
                         if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)), None)
        if revision is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The active protocol revision is unavailable")
        return revision

    @staticmethod
    def _driver(snapshot: d.AuthoritySnapshot, study: d.Study) -> d.DriverLease | None:
        return next((row for row in snapshot.drivers
                     if (row.study_id, row.driver_term) == (study.study_id, study.driver_term)), None)

    @staticmethod
    def _event(
        key: d.CommandKey, actor: d.AccessContext, time: d.AuthorityTime, study: d.Study | None,
        event_type: str, payload: d.JSONMap, *, discriminator: str = "",
    ) -> d.AuthorityEvent:
        attempt = payload.get("attempt")
        if isinstance(attempt, d.Attempt):
            discriminator_rev = attempt.protocol_rev
        else:
            discriminator_rev = study.protocol_rev if study else None
        return d.AuthorityEvent(
            d.content_digest((key, event_type, discriminator)),
            actor.namespace_id, event_type, actor.principal_id, payload,
            study.study_id if study else None, discriminator_rev, created_at_utc=time.now,
        )

    @staticmethod
    def _outbox(key: d.CommandKey, study: d.Study, kind: str, subject_id: str, **payload: object) -> d.OutboxItem:
        return d.OutboxItem(d.ActionKey(d.content_digest((key, kind, subject_id))), study.namespace_id,
                            study.study_id, kind, subject_id, payload)

    def _notify(self, namespace: str, cursor: d.Cursor) -> None:
        with self._condition:
            if cursor.seq > self._latest.get(namespace, 0):
                self._latest[namespace] = cursor.seq
                self._condition.notify_all()

    def _wait_change(self, cursor: d.Cursor, remaining: float, access: d.AccessContext) -> None:
        if self._wait_hook is not None:
            self._wait_hook(cursor, remaining, access)
        else:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._latest.get(access.namespace_id, 0) > cursor.seq, min(remaining, 0.1),
                )

    def _write(
        self, verb: str, request: _WriteRequest, access: d.AccessContext, scope_id: str | None,
        apply: Callable[[d.AuthoritySnapshot, d.AuthorityTime, d.CommandKey], _WriteResult], *, claim: bool = False,
    ) -> d.CommitReceipt:
        if not access.principal_id or not access.namespace_id:
            raise ProtocolError(E.UNAUTHENTICATED, "An authenticated principal is required")
        command_id = request.idempotency_key or uuid4().hex
        key = d.CommandKey(access.principal_id, d.content_digest((access.namespace_id, scope_id)), command_id)
        digest = d.content_digest((verb, access.session_id, request))

        transient_receipt: d.CommandReceipt | None = None

        def transaction(view: Any, time: d.AuthorityTime) -> d.CommitPlan:
            nonlocal transient_receipt
            transient_receipt = None
            existing = view.get_receipt(key)
            if existing is not None:
                if existing.request_digest != digest:
                    raise ProtocolError(
                        E.IDEMPOTENCY_PAYLOAD_MISMATCH, "The command key already binds different arguments",
                    )
                return d.CommitPlan(receipt=existing, replayed=True)
            query = d.AuthorityQuery(access.namespace_id, scope_id if verb == "finish" else None)
            snapshot = view.get_snapshot(query)
            if snapshot.namespace_id != access.namespace_id:
                raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Authority snapshot scope differs from the principal")
            try:
                response, events, changes, outbox = apply(snapshot, time, key)
            except ProtocolError as error:
                receipt = d.CommandReceipt(key, digest, http_status=error.http_status, error=error.detail)
                if error.detail.retryable:
                    # Retryable failures must not poison command_receipts for exact caller retries.
                    transient_receipt = receipt
                    return d.CommitPlan()
                # Refusals commit only a receipt. A caller may use a new key after recovery.
                return d.CommitPlan(receipt)
            if isinstance(response, ProtocolError):
                receipt = d.CommandReceipt(key, digest, http_status=response.http_status, error=response.detail)
                if response.detail.retryable and not events and changes == d.AuthorityChanges() and not outbox:
                    transient_receipt = receipt
                    return d.CommitPlan()
                return d.CommitPlan(receipt, events, changes, outbox)
            if claim and not events:
                return d.CommitPlan()
            return d.CommitPlan(d.CommandReceipt(key, digest, response), events, changes, outbox)

        # The namespace lock serializes cross-study guards and unscoped claims.
        committed = self.authority.transact(d.LockScope(access.namespace_id, ("namespace",)), transaction)
        if transient_receipt is not None:
            return d.CommitReceipt(transient_receipt, committed.cursor, replayed=False)
        if not committed.replayed and committed.receipt is not None:
            self._notify(access.namespace_id, committed.cursor)
        return committed

    def _revision(
        self, study: d.Study, spec: cmd.ProtocolSpec, access: d.AccessContext, reason: str,
        manifests: tuple[d.FrozenManifest, ...] | None = None,
    ) -> d.ProtocolRevision:
        ids = {contract.eval_contract_id for contract in spec.eval_contracts}
        if len(ids) != len(spec.eval_contracts) or any(
            not contract.eval_contract_id or not contract.closure_sha256 or not contract.endpoint
            or contract.direction not in {"min", "max"}
            or bool(contract.protected_release_digest) != (contract.inferential_tier != d.InferentialTier.EXPLORATORY)
            or (contract.protected_release_digest and (
                len(contract.protected_release_digest) != 64
                or set(contract.protected_release_digest) - set("0123456789abcdef")
            ))
            or (contract.inferential_tier == d.InferentialTier.EXPLORATORY and any(
                other.release_id == contract.release_id and other.protected_release_digest
                for other in spec.eval_contracts
            )) for contract in spec.eval_contracts
        ):
            raise ProtocolError(
                E.INVALID_REQUEST, "Evaluation contracts need unique IDs, closure digests, and valid directions",
            )
        try:
            for contract in spec.eval_contracts:
                d.validate_vector_contract(
                    contract.inferential_tier, contract.required_check_ids,
                    contract.primary_check_ids, contract.ordered_arm_sequence,
                )
            d.experiment_strategy_defaults(spec.experiment_strategy, ids)
            self._rules.policy.validate_strategy_predicates(spec.experiment_strategy)
        except (TypeError, ValueError, RecursionError) as error:
            raise ProtocolError(E.INVALID_REQUEST, "Invalid vector contract or experiment strategy") from error
        self._rules.policy.validate_isolation_capabilities(spec.required_capabilities)
        if study.mode == "isolated" and spec.isolation_minimum == d.IsolationContour.L0:
            raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "Isolated mode requires an enforceable isolation contour")
        defaults = self._rules.policy.PRESETS.get(study.preset_id, self._rules.policy.PRESETS["classic-ml-fast"])
        prefetch = spec.prefetch_depth if spec.prefetch_depth is not None else defaults.prefetch_depth
        measurement = d.content_digest((spec.eval_contracts, spec.scientific_policy))
        if manifests is None:
            manifests = self._resolve_blades(study) if self._resolve_blades is not None else ()
        admission = d.content_digest((study.preset_id, study.guidance_dial, study.mode, spec.isolation_minimum,
                                      sorted(spec.required_capabilities), prefetch, spec.device_hours_cap, spec.usd_cap,
                                      spec.publication_barrier, spec.publishers, manifests))
        return d.ProtocolRevision(
            study.study_id, study.protocol_rev, measurement, admission,
            spec.scientific_policy, spec.eval_contracts, spec.isolation_minimum, spec.required_capabilities,
            d.Budget(spec.device_hours_cap, spec.usd_cap), prefetch,
            spec.publication_barrier, spec.publishers, access.principal_id, reason, blade_manifests=manifests,
            experiment_strategy=spec.experiment_strategy,
        )

    @staticmethod
    def _check_release_history(spec: cmd.ProtocolSpec, snapshot: d.AuthoritySnapshot) -> None:
        histories = (
            *(contract for revision in snapshot.revisions for contract in revision.eval_contracts),
            *spec.eval_contracts,
        )
        incoming_ids = {contract.release_id for contract in spec.eval_contracts}
        by_id: dict[str, set[tuple[str | None, d.InferentialTier]]] = {}
        by_digest: dict[str, set[d.InferentialTier]] = {}
        for contract in histories:
            digest = contract.protected_release_digest
            if contract.release_id in incoming_ids:
                by_id.setdefault(contract.release_id, set()).add((digest or None, contract.inferential_tier))
            if digest:
                by_digest.setdefault(digest, set()).add(contract.inferential_tier)
        if any(len(values) > 1 for values in by_id.values()) or any(
            len(by_digest[contract.protected_release_digest]) > 1
            for contract in spec.eval_contracts if contract.protected_release_digest
        ):
            raise ProtocolError(E.INVALID_REQUEST, "A release cannot change its protected identity or inference tier")

    def start(self, request: cmd.StartCommand, access: d.AccessContext) -> d.CommandReceipt:
        self._require(access, "start", "drive")
        create = request.create_spec
        if (create is None) == (request.study_id is None) or create is not None and not request.domain:
            raise ProtocolError(E.INVALID_REQUEST, "Choose explicit study_id or a create_spec with domain")
        study_id = create.study_id if create else request.study_id

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            prior = next((row for row in snapshot.studies if row.study_id == study_id), None)
            revisions = ()
            if create:
                self._require(access, "create_study")
                if not all(map(self._rules.state_machine.valid_knowledge_text, (study_id, request.domain))):
                    raise ProtocolError(E.INVALID_REQUEST, "Creating a study requires a valid study and domain ID")
                if prior is not None:
                    raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Study ID is already in use")
                preset = request.preset or "classic-ml-fast"
                if preset not in self._rules.policy.PRESETS and request.protocol is None:
                    raise ProtocolError(E.INVALID_REQUEST, "A custom preset requires a protocol specification")
                study = d.Study(study_id, access.namespace_id, request.domain, create.task_key, create.campaign_id,
                                preset_id=preset, mode=request.mode, required_evidence=create.required_evidence)
                spec = request.protocol or cmd.ProtocolSpec()
                self._check_release_history(spec, snapshot)
                revisions = (self._revision(study, spec, access, "study created"),)
                if spec.experiment_strategy.get("anchor_attempt_id"):
                    raise ProtocolError(E.INVALID_REQUEST, "An empty study cannot have an anchor")
                self._probe_isolation(study, revisions[0], d.ResourceSpec())
            else:
                study = self._study(snapshot, study_id)
                if request.protocol is not None or request.preset is not None:
                    raise ProtocolError(E.INVALID_REQUEST, "Join existing studies with their active protocol")
                if request.domain is not None and request.domain != study.domain_id:
                    raise ProtocolError(E.INVALID_REQUEST, "Study does not belong to the requested domain")
                if study.state not in {d.StudyState.OPEN, d.StudyState.PAUSED}:
                    raise ProtocolError(E.INVALID_REQUEST, "The study is closed to driver acquisition")
            old = self._driver(snapshot, study)
            driver = self._rules.leases.acquire_driver(study, old, access, time, takeover=request.takeover)
            study = replace(study, driver_term=driver.driver_term)
            drivers = (driver,)
            if old is not None and old.driver_term != driver.driver_term:
                drivers = (replace(old, revoked_at_utc=time.now), driver)
            event_type = "study.started" if create else "driver_handoff" if len(drivers) > 1 else "driver_acquired"
            payload = {"driver_term": study.driver_term}
            outbox = ()
            if create:
                payload["study"] = study
                outbox = (self._outbox(key, study, "project_knowledge", study.study_id),)
            event = self._event(key, access, time, study, event_type, payload)
            changes = d.AuthorityChanges(studies=(study,), revisions=revisions, drivers=drivers)
            return {"study": study, "driver": driver}, (event,), changes, outbox

        return self._write("start", request, access, study_id, apply).receipt

    def _probe_isolation(self, study: d.Study, revision: d.ProtocolRevision, resources: d.ResourceSpec) -> None:
        if study.mode != "isolated" and revision.isolation_minimum == d.IsolationContour.L0 and (
            not revision.required_capabilities
        ):
            return
        requested = d.IsolationRequest(revision.isolation_minimum, revision.required_capabilities, resources)
        supported = self.isolation.probe(requested) if self.isolation else None
        if supported is None or requested.contour not in supported.contours or (
            not set(requested.required_capabilities) <= set(supported.capabilities)
        ):
            raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "Required isolation capabilities are unavailable")

    def submit(self, request: cmd.SubmitCommand, access: d.AccessContext) -> d.CommandReceipt:
        self._require(access, "drive")
        if isinstance(request, cmd.SubmitAmend) and access.role != "owner":
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Only the owner can amend a protocol")
        preload_refs: tuple[d.ArtifactRef, ...] = ()
        if isinstance(request, cmd.SubmitArtifact):
            preload_refs = (request.payload.artifact,)
        elif isinstance(request, cmd.SubmitAdopt):
            preload_refs = request.payload.artifacts
        elif isinstance(request, cmd.SubmitDisclosure):
            preload_refs = (request.payload.receipt.artifact,)
        preverified = self._preverify_artifacts(preload_refs, access)

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            study = self._study(snapshot, request.study_id)
            revision = self._protocol(snapshot, study)
            self._rules.leases.require_revision(study, request.protocol_rev)
            if isinstance(request, cmd.SubmitDisclosure):
                return self._disclose(request.payload, snapshot, study, access, time, key, preverified=preverified)
            if isinstance(request, cmd.SubmitAmend):
                if request.payload.plan and request.protocol_rev is None:
                    raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Plan changes require the current protocol_rev")
                return self._amend(request.payload, snapshot, study, revision, access, time, key)
            post_run_tail_retry = (
                study.state in {d.StudyState.DRAINING, d.StudyState.COMPLETED}
                and isinstance(request, cmd.SubmitExperiment)
                and request.payload.allow_completed_study
                and bool(request.payload.retry_of_attempt_id)
                and bool(request.payload.stages)
                and all(
                    s.role != "fit" or s.stage_id in request.payload.reuse_stages
                    for s in request.payload.stages
                )
            )
            post_run_evidence = (
                study.state in {d.StudyState.DRAINING, d.StudyState.COMPLETED, d.StudyState.ABORTED}
                and isinstance(
                    request,
                    (cmd.SubmitVerdict, cmd.SubmitProblem, cmd.SubmitLesson, cmd.SubmitArtifact),
                )
            ) or post_run_tail_retry
            if post_run_tail_retry and access.role != "owner":
                raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Retrying stages in a completed study requires owner role")
            if not (post_run_evidence and study.state in self._rules.state_machine.TERMINAL_STUDIES):
                self._rules.leases.require_driver(
                    study, self._driver(snapshot, study), access, time, request.driver_term,
                )
            closing_observation = (
                study.state in {d.StudyState.DRAINING, d.StudyState.ABORTING}
                and isinstance(request, cmd.SubmitAdopt) and request.payload.update_existing
                and any(row.attempt_id == request.payload.attempt_id and row.observed_process
                        for row in snapshot.attempts)
            )
            if study.state != d.StudyState.OPEN and not closing_observation and not post_run_evidence:
                raise refuse_admission("study_open", study.study_id, "The study is closed to new submissions")
            if isinstance(request, cmd.SubmitCard):
                return self._card(request.payload, snapshot, study, revision, access, time, key)
            if isinstance(request, cmd.SubmitArtifact):
                return self._artifact(request.payload, study, access, time, key, preverified=preverified)
            if isinstance(request, cmd.SubmitProblem):
                return self._problem(request.payload, snapshot, study, access, time, key)
            if isinstance(request, cmd.SubmitLesson):
                return self._lesson(request.payload, study, access, time, key)
            if isinstance(request, cmd.SubmitVerdict):
                return self._verdict(request.payload, snapshot, study, access, time, key)
            return self._experiment(request, snapshot, study, revision, access, time, key, preverified=preverified)

        return self._write("submit", request, access, request.study_id, apply).receipt

    @staticmethod
    def _is_cancel_only_amendment(payload: cmd.AmendPayload) -> bool:
        plan = payload.plan
        if (
            not isinstance(plan, Mapping) or not plan
            or payload.protocol is not None or payload.preset is not None
            or payload.guidance is not None or payload.blade_enforcement
            or set(plan) - {"attempts", "stages"}
        ):
            return False
        attempts = plan.get("attempts", {})
        stages = plan.get("stages", {})
        if not isinstance(attempts, Mapping) or not isinstance(stages, Mapping) or not (attempts or stages):
            return False
        return (
            all(isinstance(v, Mapping) and v.get("action") == "cancel" for v in attempts.values())
            and all(isinstance(v, Mapping) and v.get("action") == "cancel" for v in stages.values())
        )

    @staticmethod
    def _is_post_run_obligation_amendment(payload: cmd.AmendPayload) -> bool:
        plan = payload.plan
        if (
            not isinstance(plan, Mapping)
            or set(plan) != {"obligations"}
            or payload.protocol is not None
            or payload.preset is not None
            or payload.guidance is not None
            or payload.blade_enforcement
        ):
            return False
        raw_obs = plan.get("obligations")
        if not isinstance(raw_obs, (list, tuple)) or not raw_obs:
            return False
        return all(
            isinstance(item, Mapping)
            and item.get("kind") in {"author_report_card", "review_cycle", "report_publication"}
            for item in raw_obs
        )

    def _authority_now(self) -> datetime:
        clock = getattr(self.authority, "authority_time", None)
        if callable(clock):
            with suppress(Exception):
                return clock().now.astimezone(timezone.utc)
        raw_now = getattr(self.authority, "now", None)
        if isinstance(raw_now, datetime):
            return raw_now.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    def _external_publications(
        self, namespace_id: str, study_id: str | None = None,
    ) -> tuple[d.JSONMap, ...]:
        if self.list_external_publications is None:
            return ()
        with suppress(Exception):
            return tuple(self.list_external_publications(namespace_id, study_id))
        return ()

    def _maybe_upsert_report_publications(
        self,
        snapshot: d.AuthoritySnapshot,
        study: d.Study,
        revision: d.ProtocolRevision | None,
        *,
        reason: str,
        now_utc: datetime,
        attempt: d.Attempt | None = None,
        experiment: d.Experiment | None = None,
        report_age_hours: float | None = None,
        force: bool = False,
        extra_context: Mapping[str, object] | None = None,
    ) -> tuple[tuple[d.Obligation, bool], ...]:
        rep_mod = self._rules.policy
        if rep_mod is None:
            return ()
        policy = rep_mod.resolve_reporting_policy(self._reporting_config, revision)
        if not force:
            if study.state in {d.StudyState.ABORTING, d.StudyState.ABORTED}:
                return ()
            if attempt is not None and attempt.attempt_kind == "eval":
                return ()
            if not policy.auto_obligations:
                return ()
            if reason == "attempt_admitted" and not policy.on_admit:
                return ()
            if reason == "attempt_settled" and not policy.on_settle:
                return ()
        merged_cfg = rep_mod._merge_reporting_dict(self._reporting_config, revision)
        extra_target = extra_context.get("target_ref") if isinstance(extra_context, Mapping) else None
        if isinstance(extra_target, str) and extra_target.strip():
            req_ref = extra_target.strip()
            found_spec = rep_mod.find_configured_target(merged_cfg, req_ref)
            if found_spec is not None:
                resolved_targets = [found_spec]
            else:
                resolved_targets = [{"id": None, "target_ref": req_ref}]
        else:
            arm_name = experiment.arm_name if experiment is not None else None
            tags = rep_mod.extract_attempt_report_tags(
                attempt=attempt,
                experiment=experiment,
                merged_cfg=merged_cfg,
                extra_context=extra_context,
            )
            resolved_targets = rep_mod.resolve_report_targets(
                merged_cfg,
                study.study_id,
                arm_name,
                tags=tags,
            )

        results: list[tuple[d.Obligation, bool]] = []
        working_snap = snapshot
        for tspec in resolved_targets:
            t_policy = rep_mod.policy_for_target(policy, tspec)
            if not force and not t_policy.auto_obligations and (reason != "report_stale" or t_policy.max_silence_hours is None):
                continue
            t_extra: dict[str, object] = dict(extra_context) if isinstance(extra_context, Mapping) else {}
            if tspec.get("target_ref"):
                t_extra["target_ref"] = tspec["target_ref"]
            if tspec.get("id") and not t_extra.get("target_id"):
                t_extra["target_id"] = tspec["id"]
            ob, is_new = rep_mod.upsert_report_publication_obligation(
                working_snap,
                study,
                t_policy,
                reason=reason,
                now_utc=now_utc,
                attempt=attempt,
                experiment=experiment,
                report_age_hours=report_age_hours,
                extra_context=t_extra or None,
            )
            working_snap = self._project(working_snap, d.AuthorityChanges(obligations=(ob,)))
            results.append((ob, is_new))
        return tuple(results)

    def _maybe_upsert_report_publication(
        self,
        snapshot: d.AuthoritySnapshot,
        study: d.Study,
        revision: d.ProtocolRevision | None,
        *,
        reason: str,
        now_utc: datetime,
        attempt: d.Attempt | None = None,
        experiment: d.Experiment | None = None,
        report_age_hours: float | None = None,
        force: bool = False,
        extra_context: Mapping[str, object] | None = None,
    ) -> tuple[d.Obligation | None, bool]:
        items = self._maybe_upsert_report_publications(
            snapshot,
            study,
            revision,
            reason=reason,
            now_utc=now_utc,
            attempt=attempt,
            experiment=experiment,
            report_age_hours=report_age_hours,
            force=force,
            extra_context=extra_context,
        )
        return items[0] if items else (None, False)

    def ensure_stale_report_obligations(self, access: d.AccessContext) -> tuple[d.Obligation, ...]:
        """Idempotently open/update per-target report_publication obligations when studies exceed max_silence_hours."""
        self._require(access, "drive", "outbox:deliver")
        rep_mod = self._rules.policy
        if rep_mod is None:
            return ()

        updated_obs: list[d.Obligation] = []

        def apply(view: Any, time: d.AuthorityTime) -> d.CommitPlan:
            nonlocal updated_obs
            updated_obs = []
            snapshot = view.get_snapshot(d.AuthorityQuery(access.namespace_id))
            ext_pubs = self._external_publications(access.namespace_id, None)
            debt = rep_mod.compute_reporting_debt(
                snapshot,
                reporting_config=self._reporting_config,
                now_utc=time.now,
                external_publications=ext_pubs,
            )
            by_study = debt.get("by_study") if isinstance(debt.get("by_study"), Mapping) else {}
            if not by_study:
                return d.CommitPlan()
            studies_by_id = {row.study_id: row for row in snapshot.studies}
            revs_by_key = {(row.study_id, row.protocol_rev): row for row in snapshot.revisions}
            new_obs: list[d.Obligation] = []
            events: list[d.AuthorityEvent] = []
            outbox: list[d.OutboxItem] = []
            working_snap = snapshot
            for sid, info in by_study.items():
                if not isinstance(info, Mapping) or not info.get("report_stale"):
                    continue
                study = studies_by_id.get(sid)
                if study is None or study.state != d.StudyState.OPEN:
                    continue
                rev = revs_by_key.get((sid, study.protocol_rev))
                merged_cfg = rep_mod._merge_reporting_dict(self._reporting_config, rev)
                policy = rep_mod.resolve_reporting_policy(self._reporting_config, rev)
                study_by_target = info.get("by_target") if isinstance(info.get("by_target"), Mapping) else {}
                stale_targets_to_process: list[tuple[str | None, Mapping[str, object]]] = []
                if study_by_target:
                    for tref, tinfo in study_by_target.items():
                        if isinstance(tinfo, Mapping) and tinfo.get("report_stale"):
                            stale_targets_to_process.append((str(tref), tinfo))
                if not stale_targets_to_process:
                    stale_targets_to_process.append((None, info))

                for tref, tinfo in stale_targets_to_process:
                    tspec = rep_mod.find_configured_target(merged_cfg, tref) if tref is not None else None
                    t_policy = rep_mod.policy_for_target(policy, tspec) if tspec is not None else (
                        replace(policy, target_ref=tref) if tref is not None else policy
                    )
                    if not t_policy.auto_obligations and t_policy.max_silence_hours is None:
                        continue
                    already_stale = any(
                        ob.study_id == sid
                        and ob.kind == rep_mod.REPORT_PUBLICATION_KIND
                        and ob.state not in self._rules.state_machine.TERMINAL_OBLIGATIONS
                        and ob.envelope.context.get("report_stale") is True
                        and (
                            (
                                str(ob.envelope.context.get("target_ref")).strip()
                                if isinstance(ob.envelope.context.get("target_ref"), str)
                                and ob.envelope.context.get("target_ref").strip()
                                else None
                            ) == tref
                        )
                        for ob in working_snap.obligations
                    )
                    if already_stale:
                        continue
                    age_val = tinfo.get("report_age_hours")
                    extra_ctx: dict[str, object] = {}
                    if tref is not None:
                        extra_ctx["target_ref"] = tref
                    if tinfo.get("target_id"):
                        extra_ctx["target_id"] = tinfo["target_id"]
                    ob, is_new = rep_mod.upsert_report_publication_obligation(
                        working_snap,
                        study,
                        t_policy,
                        reason="report_stale",
                        now_utc=time.now,
                        report_age_hours=float(age_val) if type(age_val) in (int, float) else None,
                        extra_context=extra_ctx or None,
                    )
                    working_snap = self._project(working_snap, d.AuthorityChanges(obligations=(ob,)))
                    key = d.CommandKey(
                        access.principal_id,
                        d.content_digest((access.namespace_id, sid, tref or "")),
                        f"report-stale:{ob.obligation_id}:{ob.envelope.input_digest}",
                    )
                    new_obs.append(ob)
                    events.append(self._event(
                        key, access, time, study, "report.stale_detected",
                        {
                            "obligation_id": ob.obligation_id,
                            "target_ref": tref,
                            "report_age_hours": age_val,
                            "max_silence_hours": tinfo.get("max_silence_hours"),
                        },
                        discriminator=ob.obligation_id,
                    ))
                    if is_new:
                        outbox.append(self._outbox(key, study, "obligation_available", ob.obligation_id))
            if not new_obs:
                return d.CommitPlan()
            updated_obs = new_obs
            return d.CommitPlan(
                events=tuple(events),
                changes=d.AuthorityChanges(obligations=tuple(new_obs)),
                outbox=tuple(outbox),
            )

        committed = self.authority.transact(d.LockScope(access.namespace_id, ("namespace",)), apply)
        if updated_obs:
            self._notify(access.namespace_id, committed.cursor)
        return tuple(updated_obs)

    def _amend(
        self, payload: cmd.AmendPayload, snapshot: d.AuthoritySnapshot, study: d.Study, current: d.ProtocolRevision,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        post_run_obs = self._is_post_run_obligation_amendment(payload)
        if study.state in self._rules.state_machine.TERMINAL_STUDIES and not post_run_obs:
            raise ProtocolError(E.INVALID_REQUEST, "A terminal study cannot take amendments")
        preset = payload.preset or study.preset_id
        if payload.preset and preset not in self._rules.policy.PRESETS and payload.protocol is None:
            raise ProtocolError(E.INVALID_REQUEST, "A custom preset requires a protocol specification")
        study = replace(study, protocol_rev=study.protocol_rev + 1, preset_id=preset,
                        guidance_dial=payload.guidance or study.guidance_dial)
        spec = payload.protocol or cmd.ProtocolSpec(
            current.scientific_policy, current.eval_contracts, current.isolation_minimum, current.required_capabilities,
            None if payload.preset else current.prefetch_depth, current.budget.device_hours_cap, current.budget.usd_cap,
            current.publication_barrier, current.publishers, current.experiment_strategy,
        )
        plan = payload.plan
        cancel_only = self._is_cancel_only_amendment(payload)
        if plan:
            allowed_study = (
                study.state == d.StudyState.OPEN
                or (cancel_only and study.state in {d.StudyState.DRAINING, d.StudyState.ABORTING})
                or (post_run_obs and study.state in {d.StudyState.DRAINING, *self._rules.state_machine.TERMINAL_STUDIES})
            )
            allowed_plan_keys = {"attempts", "cards", "stages", "runtime_gate", "strategy", "pipeline", "obligations"}
            if (not isinstance(plan, Mapping) or set(plan) - allowed_plan_keys
                    or not payload.reason.strip() or len(payload.reason) > 256 or len(d.canonical_json(plan)) > 65536
                    or not allowed_study or not isinstance(plan.get("strategy", {}), Mapping)):
                raise ProtocolError(E.INVALID_REQUEST, "Invalid plan update or reason")
            spec = replace(spec, experiment_strategy={**spec.experiment_strategy, **plan.get("strategy", {})})
        self._check_release_history(spec, snapshot)
        manifests = None if payload.preset else current.blade_manifests
        if payload.blade_enforcement:
            if payload.preset:
                raise ProtocolError(E.INVALID_REQUEST, "Apply a preset and custom enforcement in separate revisions")
            pinned = {row.blade_id: row for row in current.blade_manifests}
            for blade_id, mode in payload.blade_enforcement.items():
                manifest = pinned.get(blade_id)
                if manifest is None or (mode == "blocking" and (
                    not manifest.blocks or manifest.manifest.get("authority_tier") != "authority"
                )):
                    raise ProtocolError(E.INVALID_REQUEST, "Invalid enforcement for the pinned blade")
                pinned[blade_id] = replace(manifest, enforcement=mode)
            manifests = tuple(pinned.values())
        revision_reason = current.reason if self._is_cancel_only_amendment(payload) else payload.reason
        revision = self._revision(study, spec, access, revision_reason, manifests)
        self._probe_isolation(study, revision, d.ResourceSpec())
        study_attempts = tuple(row for row in snapshot.attempts if row.study_id == study.study_id)
        live_attempts = tuple(
            row for row in study_attempts
            if row.pending_cost_invocations or row.state not in self._rules.state_machine.TERMINAL_ATTEMPTS
        )
        if (
            revision.budget.device_hours_cap is not None
            and revision.budget.device_hours_cap != current.budget.device_hours_cap
        ):
            committed_hours = (
                sum(row.device_hours_spent for row in study_attempts)
                + sum(max(0.0, row.estimated_device_hours - row.device_hours_spent) for row in live_attempts)
            )
            if revision.budget.device_hours_cap + 1e-9 < committed_hours:
                raise refuse_admission(
                    "device_hours_cap",
                    study.study_id,
                    f"Cannot set device_hours_cap ({revision.budget.device_hours_cap:.2f}h) below already "
                    f"spent + reserved ({committed_hours:.2f}h)",
                )
        if revision.budget.usd_cap is not None and revision.budget.usd_cap != current.budget.usd_cap:
            committed_usd = (
                sum(row.usd_spent for row in study_attempts)
                + sum(max(0.0, row.estimated_usd - row.usd_spent) for row in live_attempts)
            )
            if revision.budget.usd_cap + 1e-9 < committed_usd:
                raise refuse_admission(
                    "usd_cap",
                    study.study_id,
                    f"Cannot set usd_cap ({revision.budget.usd_cap:.2f}) below already "
                    f"spent + reserved ({committed_usd:.2f})",
                )
        anchor = revision.experiment_strategy.get("anchor_attempt_id")
        if anchor and not any(
            row.attempt_id == anchor and row.study_id == study.study_id
            and row.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
            for row in snapshot.attempts
        ):
            raise ProtocolError(E.INVALID_REQUEST, "Planning anchor must be successful and in this study")
        gate = current.runtime_gate
        if "runtime_gate" in plan:
            gate = self._runtime_gate(snapshot, study, plan["runtime_gate"], access)
        merged_pipeline = dict(current.pipeline_spec)
        pipeline_stages: tuple[d.StageRun, ...] = ()
        pipeline_attempts: tuple[d.Attempt, ...] = ()
        pipeline_outbox: tuple[d.OutboxItem, ...] = ()
        if "pipeline" in plan:
            merged_pipeline, pipeline_stages, pipeline_attempts, pipeline_outbox = self._apply_pipeline_patch(
                snapshot, study, revision, plan["pipeline"], current.pipeline_spec, access, key,
            )
        revision = replace(revision, runtime_gate=gate, pipeline_spec=merged_pipeline)
        cards = self._rules.state_machine.stale_cards(snapshot.cards, revision)
        changed_cards, attempts, stages, outbox = self._revise_queue(
            snapshot, study, revision, cards, plan, key, default_reason=payload.reason,
        )
        if pipeline_attempts:
            by_aid = {row.attempt_id: row for row in pipeline_attempts}
            for row in attempts:
                by_aid[row.attempt_id] = row
            attempts = tuple(by_aid.values())
        if pipeline_stages:
            by_inv = {row.invocation_key: row for row in pipeline_stages}
            for row in stages:
                by_inv[row.invocation_key] = row
            stages = tuple(by_inv.values())
        if pipeline_outbox:
            outbox = (*outbox, *pipeline_outbox)
        merged_cards = tuple({card.card_id: card for card in (*cards, *changed_cards)}.values())
        affected = {card.card_id for card in merged_cards
                    if card.state in {d.CardState.STALE, d.CardState.SUPERSEDED}}
        obligations_by_id: dict[str, d.Obligation] = {}
        for ob in snapshot.obligations:
            if (
                ob.study_id == study.study_id
                and ob.state not in self._rules.state_machine.TERMINAL_OBLIGATIONS
                and ob.kind == "prepare_card"
                and ob.envelope.context.get("card_id") in affected
            ):
                sup = self._rules.state_machine.transition_obligation(ob, d.ObligationState.SUPERSEDED)
                obligations_by_id[sup.obligation_id] = sup
        # Trigger 2 for attempts directly cancelled during queue revision
        prior_states = {row.attempt_id: row.state for row in snapshot.attempts if row.study_id == study.study_id}
        exps_by_id = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
        working_snap = snapshot
        for att_row in attempts:
            if (
                att_row.state == d.AttemptState.CANCELLED
                and prior_states.get(att_row.attempt_id) != d.AttemptState.CANCELLED
            ):
                for rep_ob, is_new in self._maybe_upsert_report_publications(
                    working_snap, study, revision, reason="attempt_settled",
                    now_utc=time.now, attempt=att_row, experiment=exps_by_id.get(att_row.experiment_id),
                ):
                    obligations_by_id[rep_ob.obligation_id] = rep_ob
                    working_snap = self._project(working_snap, d.AuthorityChanges(obligations=(rep_ob,)))
                    if is_new:
                        outbox = (*outbox, self._outbox(key, study, "obligation_available", rep_ob.obligation_id))
        plan_obligations: tuple[d.Obligation, ...] = ()
        plan_ob_outbox: tuple[d.OutboxItem, ...] = ()
        if "obligations" in plan:
            plan_obligations, plan_ob_outbox = self._build_plan_obligations(
                working_snap, study, revision, plan["obligations"], key, access, now_utc=time.now,
            )
            for ob in plan_obligations:
                obligations_by_id[ob.obligation_id] = ob
            outbox = (*outbox, *plan_ob_outbox)
        obligations = tuple(obligations_by_id.values())
        event = self._event(key, access, time, study, "protocol_amended",
                            {"reason": payload.reason, "measurement_digest": revision.measurement_digest,
                             "admission_digest": revision.admission_digest, "stale_cards": sorted(affected),
                             "experiment_strategy": revision.experiment_strategy,
                             "pipeline_spec": merged_pipeline,
                             "plan": plan, "runtime_gate": gate, "previous_revision": current.protocol_rev})
        resp_body: dict[str, object] = {
            "protocol": revision, "patched_stages": [s.invocation_key for s in pipeline_stages],
        }
        if plan_obligations:
            resp_body["created_obligations"] = [ob.obligation_id for ob in plan_obligations]
        return resp_body, (event,), (
            d.AuthorityChanges(
                studies=(study,), revisions=(revision,), cards=merged_cards, obligations=obligations,
                attempts=attempts, stages=stages,
            )
        ), outbox

    def _make_report_obligation(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, attempt: d.Attempt,
        experiment: d.Experiment, access: d.AccessContext | None = None,
    ) -> d.Obligation | None:
        report_ctx: dict[str, object] = {
            "attempt_id": attempt.attempt_id,
            "experiment_id": attempt.experiment_id,
            "study_id": study.study_id,
            "eval_contract_id": experiment.eval_contract.eval_contract_id,
            "measurement_validity": attempt.measurement_validity.value,
            "protocol_rev": attempt.protocol_rev,
        }
        if self._build_report_bundle is not None and access is not None:
            bundle_ref, _ = self._build_report_bundle(snapshot, attempt.attempt_id, access)
            report_ctx["bundle_ref"] = bundle_ref
        renderer = self._reporting_config.get("renderer_script")
        if isinstance(renderer, str) and renderer.strip():
            report_ctx["renderer_script"] = renderer.strip()
        report_digest = d.content_digest(("report-card", {
            "attempt_id": attempt.attempt_id,
            "experiment_id": attempt.experiment_id,
            "study_id": study.study_id,
            "eval_contract_id": experiment.eval_contract.eval_contract_id,
            "measurement_validity": attempt.measurement_validity.value,
            "protocol_rev": attempt.protocol_rev,
        }))
        report_ob_id = f"report:{report_digest}"
        if any(row.obligation_id == report_ob_id for row in snapshot.obligations):
            return None
        report_env = d.TaskEnvelope(
            report_ob_id, report_digest, attempt.protocol_rev,
            "looplab.report-card/v1", report_ctx,
        )
        return d.Obligation(
            report_ob_id, study.namespace_id, study.study_id, "author_report_card",
            report_env, d.PriorityClass.SHOULD, acceptance=d.AcceptanceMode.SCHEMA_READBACK,
        )

    def _build_plan_obligations(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision,
        raw_items: object, key: d.CommandKey, access: d.AccessContext,
        *, now_utc: datetime | None = None,
    ) -> tuple[tuple[d.Obligation, ...], tuple[d.OutboxItem, ...]]:
        if not isinstance(raw_items, (list, tuple)) or not raw_items or len(raw_items) > 20:
            raise ProtocolError(E.INVALID_REQUEST, "plan.obligations requires a nonempty list of up to 20 items")
        created: list[d.Obligation] = []
        outbox: list[d.OutboxItem] = []
        existing_ids = {row.obligation_id for row in snapshot.obligations}
        attempts_by_id = {row.attempt_id: row for row in snapshot.attempts if row.study_id == study.study_id}
        experiments_by_id = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
        effective_now = now_utc or datetime.now(timezone.utc)
        working_snap = snapshot
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                raise ProtocolError(E.INVALID_REQUEST, "Each obligation entry must be a mapping")
            kind = str(raw.get("kind") or "").strip()
            if kind == "author_report_card":
                aid = str(raw.get("attempt_id") or "").strip()
                attempt = attempts_by_id.get(aid)
                if attempt is None:
                    raise ProtocolError(E.INVALID_REQUEST, f"Attempt {aid!r} is unavailable in study {study.study_id!r}")
                experiment = experiments_by_id.get(attempt.experiment_id)
                if experiment is None:
                    raise ProtocolError(E.INVALID_REQUEST, f"Experiment for attempt {aid!r} is unavailable")
                ob = self._make_report_obligation(snapshot, study, attempt, experiment, access)
                if ob is not None and ob.obligation_id not in existing_ids:
                    existing_ids.add(ob.obligation_id)
                    created.append(ob)
                    outbox.append(self._outbox(key, study, "obligation_available", ob.obligation_id))
            elif kind == "report_publication":
                reason = str(raw.get("reason") or "manual").strip() or "manual"
                for ob, is_new in self._maybe_upsert_report_publications(
                    working_snap, study, revision, reason=reason, now_utc=effective_now,
                    force=True, extra_context=raw,
                ):
                    working_snap = self._project(working_snap, d.AuthorityChanges(obligations=(ob,)))
                    created = [row for row in created if row.obligation_id != ob.obligation_id]
                    created.append(ob)
                    if is_new and ob.obligation_id not in existing_ids:
                        existing_ids.add(ob.obligation_id)
                        outbox.append(self._outbox(key, study, "obligation_available", ob.obligation_id))
            elif kind == "review_cycle":
                role = str(raw.get("role") or "arbiter").strip()
                attempt_ids = tuple(str(a) for a in (raw.get("attempt_ids") or ()) if str(a).strip())
                for aid in attempt_ids:
                    if aid not in attempts_by_id:
                        raise ProtocolError(E.INVALID_REQUEST, f"Review target attempt {aid!r} is unavailable")
                raw_refs = raw.get("allowed_evidence_refs") or raw.get("evidence_refs") or ()
                evidence_refs = tuple(dict.fromkeys(str(r) for r in raw_refs if isinstance(r, str) and r.strip()))
                bundle_refs = dict(raw.get("bundle_refs") or {}) if isinstance(raw.get("bundle_refs"), Mapping) else {}
                round_no = int(raw.get("round", 1))
                if round_no < 1:
                    raise ProtocolError(E.INVALID_REQUEST, "Review round must be >= 1")
                cycle_id = str(raw.get("cycle_id") or "").strip()
                if not cycle_id:
                    cycle_id = "review-" + d.content_digest(
                        (study.study_id, revision.protocol_rev, role, attempt_ids, evidence_refs)
                    )[:12]
                input_digest = str(raw.get("input_digest") or "").strip().lower()
                if not input_digest:
                    input_digest = d.content_digest({
                        "study_id": study.study_id,
                        "cycle_id": cycle_id,
                        "role": role,
                        "round": round_no,
                        "attempt_ids": attempt_ids,
                        "bundle_refs": bundle_refs,
                        "allowed_evidence_refs": evidence_refs,
                    })
                ob_id = f"review:{d.content_digest((study.study_id, cycle_id, role, round_no))}"
                if ob_id in existing_ids:
                    continue
                ctx: dict[str, object] = {
                    "study_id": study.study_id,
                    "cycle_id": cycle_id,
                    "role": role,
                    "round": round_no,
                    "input_digest": input_digest,
                    "attempt_ids": list(attempt_ids),
                    "bundle_refs": bundle_refs,
                    "allowed_evidence_refs": list(evidence_refs),
                }
                env = d.TaskEnvelope(ob_id, input_digest, revision.protocol_rev, "looplab-review/v1", ctx)
                ob = d.Obligation(
                    ob_id, study.namespace_id, study.study_id, "review_cycle",
                    env, d.PriorityClass.SHOULD, acceptance=d.AcceptanceMode.SCHEMA_READBACK,
                )
                existing_ids.add(ob_id)
                created.append(ob)
                outbox.append(self._outbox(key, study, "obligation_available", ob_id))
            else:
                raise ProtocolError(E.INVALID_REQUEST, f"Unsupported plan obligation kind {kind!r}")
        return tuple(created), tuple(outbox)

    def _apply_pipeline_patch(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision,
        patch: object, current_spec: d.JSONMap, access: d.AccessContext, key: d.CommandKey,
    ) -> tuple[dict[str, object], tuple[d.StageRun, ...], tuple[d.Attempt, ...], tuple[d.OutboxItem, ...]]:
        """Hot-amend future and WAITING stages or append new tail stages in-flight without touching running stages."""
        if not isinstance(patch, Mapping) or set(patch) - {
            "stages", "add_stages", "apply_to_waiting", "attempt_ids", "source_ref", "strict",
        }:
            raise ProtocolError(E.INVALID_REQUEST, "Invalid pipeline amendment specification")
        raw_stages = patch.get("stages") or {}
        raw_add_stages = patch.get("add_stages") or ()
        if not isinstance(raw_stages, Mapping) or not isinstance(raw_add_stages, (list, tuple)):
            raise ProtocolError(E.INVALID_REQUEST, "Pipeline amendment requires stages mapping and/or add_stages list")
        if not raw_stages and not raw_add_stages:
            raise ProtocolError(E.INVALID_REQUEST, "Pipeline amendment requires a nonempty stages mapping or add_stages")
        allowed_stage_fields = {
            "argv", "cwd", "inputs", "outputs", "resources", "timeout_s", "cache",
            "evaluator_ref", "env", "argv_overrides", "optional", "priority_boost", "source_ref",
        }
        source_override: d.ArtifactRef | None = None
        if "source_ref" in patch and patch["source_ref"] is not None:
            raw_src = patch["source_ref"]
            source_override = (
                raw_src if isinstance(raw_src, d.ArtifactRef)
                else cmd.decode_value(d.ArtifactRef, raw_src)
            )
            self._verified_artifacts((source_override,), access)
        attempts_by_id = {row.attempt_id: row for row in snapshot.attempts if row.study_id == study.study_id}
        score_stage_ids = {
            row.stage_id for row in snapshot.stages
            if row.attempt_id in attempts_by_id and row.role == "score"
        }
        merged_spec = dict(current_spec)
        stored_stages = dict(merged_spec.get("stages", {})) if isinstance(merged_spec.get("stages"), Mapping) else {}
        validated_patches: dict[str, dict[str, object]] = {}
        for stage_id, update in raw_stages.items():
            if not isinstance(stage_id, str) or not stage_id.strip() or not isinstance(update, Mapping):
                raise ProtocolError(E.INVALID_REQUEST, "Pipeline stage patch must map stage_id to a field object")
            if set(update) - allowed_stage_fields:
                raise ProtocolError(E.INVALID_REQUEST, f"Unsupported stage field in pipeline patch for {stage_id!r}")
            cleaned = dict(update)
            if "source_ref" in cleaned and cleaned["source_ref"] is not None:
                sref = (
                    cleaned["source_ref"] if isinstance(cleaned["source_ref"], d.ArtifactRef)
                    else cmd.decode_value(d.ArtifactRef, cleaned["source_ref"])
                )
                self._verified_artifacts((sref,), access)
                cleaned["source_ref"] = d.to_wire(sref)
            elif source_override is not None:
                cleaned["source_ref"] = d.to_wire(source_override)
            # Validate patch fields unconditionally, even when zero WAITING stages are currently active.
            is_score_stage = (
                stage_id == "score"
                or stage_id in score_stage_ids
                or cleaned.get("evaluator_ref") is not None
            )
            if is_score_stage and cleaned.get("argv"):
                raise refuse_admission(
                    "protected_scorer", stage_id,
                    "Score stages must bind the authority-owned evaluation contract and cannot contain user argv",
                )
            probe_wire: dict[str, object] = {
                "stage_id": stage_id,
                "role": "score" if is_score_stage else "postprocess",
                "argv": () if is_score_stage else ("probe",),
                **cleaned,
            }
            probe_spec = cmd.decode_value(d.StageSpec, probe_wire)
            if not probe_spec.valid_environment():
                raise ProtocolError(E.INVALID_REQUEST, "Invalid or reserved stage environment")
            res = probe_spec.resources
            if min(res.cpu_cores, res.ram_mib, res.accelerator_count, res.accelerator_memory_mib) < 0:
                raise ProtocolError(E.INVALID_REQUEST, "Stage resource requests must be nonnegative")
            if probe_spec.cache not in {"hermetic", "declared", "disabled"} or (
                probe_spec.timeout_s is not None
                and (not _finite_float(probe_spec.timeout_s) or probe_spec.timeout_s <= 0)
            ):
                raise ProtocolError(E.INVALID_REQUEST, "Stage cache policy or deadline is invalid")
            if type(probe_spec.priority_boost) is not int or not -10000 <= probe_spec.priority_boost <= 10000:
                raise ProtocolError(E.INVALID_REQUEST, "Stage priority_boost must be an integer in [-10000, 10000]")
            if not is_score_stage and "argv" in cleaned and not probe_spec.argv:
                raise ProtocolError(E.INVALID_REQUEST, "Non-score stages require an argument vector")
            if "cwd" in cleaned and (
                not probe_spec.cwd or probe_spec.cwd.startswith("/") or ".." in probe_spec.cwd.split("/")
            ):
                raise ProtocolError(E.INVALID_REQUEST, "Stage cwd must be a safe relative path")
            for out_path in probe_spec.outputs.values():
                if not out_path or out_path.startswith("/") or ".." in out_path.split("/"):
                    raise ProtocolError(E.INVALID_REQUEST, "Stage outputs must be safe relative paths")
            self._probe_isolation(study, revision, res)
            validated_patches[stage_id] = cleaned
            stored_stages[stage_id] = {**dict(stored_stages.get(stage_id, {})), **cleaned}
        validated_add_stages: list[d.StageSpec] = []
        seen_added: set[str] = set()
        for raw_add in raw_add_stages:
            add_spec = raw_add if isinstance(raw_add, d.StageSpec) else cmd.decode_value(d.StageSpec, raw_add)
            if add_spec.stage_id in seen_added:
                raise ProtocolError(E.INVALID_REQUEST, f"Duplicate stage_id {add_spec.stage_id!r} in add_stages")
            seen_added.add(add_spec.stage_id)
            if add_spec.source_ref is not None:
                self._verified_artifacts((add_spec.source_ref,), access)
            elif source_override is not None:
                add_spec = replace(add_spec, source_ref=source_override)
            if not add_spec.cwd or add_spec.cwd.startswith("/") or ".." in add_spec.cwd.split("/"):
                raise ProtocolError(E.INVALID_REQUEST, "Added stage cwd must be a safe relative path")
            for out_path in add_spec.outputs.values():
                if not out_path or out_path.startswith("/") or ".." in out_path.split("/"):
                    raise ProtocolError(E.INVALID_REQUEST, "Added stage outputs must be safe relative paths")
            self._probe_isolation(study, revision, add_spec.resources)
            validated_add_stages.append(add_spec)
        merged_spec["stages"] = stored_stages
        if validated_add_stages:
            existing_added = list(merged_spec.get("add_stages", ())) if isinstance(merged_spec.get("add_stages"), list) else []
            existing_added.extend(d.to_wire(spec) for spec in validated_add_stages)
            merged_spec["add_stages"] = existing_added
        if source_override is not None:
            merged_spec["source_ref"] = d.to_wire(source_override)
        apply_to_waiting = patch.get("apply_to_waiting", True)
        if type(apply_to_waiting) is not bool:
            raise ProtocolError(E.INVALID_REQUEST, "apply_to_waiting must be a boolean")
        if not apply_to_waiting:
            return merged_spec, (), (), ()
        target_attempts = patch.get("attempt_ids")
        target_set: set[str] | None = None
        if target_attempts is not None:
            if not isinstance(target_attempts, (list, tuple)) or any(not isinstance(a, str) for a in target_attempts):
                raise ProtocolError(E.INVALID_REQUEST, "attempt_ids must be a list of attempt identifiers")
            target_set = set(target_attempts)
        strict = bool(patch.get("strict", False))
        experiments = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
        stages_by_attempt: dict[str, list[d.StageRun]] = {}
        for row in snapshot.stages:
            if row.attempt_id in attempts_by_id:
                stages_by_attempt.setdefault(row.attempt_id, []).append(row)
        study_attempts = tuple(attempts_by_id.values())
        live_attempts = [
            row for row in study_attempts
            if row.pending_cost_invocations or row.state not in self._rules.state_machine.TERMINAL_ATTEMPTS
        ]
        reserved_delta_total = 0.0
        patched_runs: list[d.StageRun] = []
        patched_attempts: list[d.Attempt] = []
        pipeline_outbox: list[d.OutboxItem] = []
        passed_states = {d.StageState.SUCCEEDED, d.StageState.REUSED}
        failed_terminal = self._rules.state_machine.TERMINAL_STAGES - passed_states
        for attempt_id, attempt_stages in sorted(stages_by_attempt.items()):
            if target_set is not None and attempt_id not in target_set:
                continue
            attempt_row = attempts_by_id[attempt_id]
            if attempt_row.state in self._rules.state_machine.TERMINAL_ATTEMPTS:
                continue
            experiment = experiments.get(attempt_row.experiment_id)
            if experiment is None:
                continue
            updated_map: dict[str, d.StageRun] = {s.stage_id: s for s in attempt_stages}
            changed_any = False
            added_ids: list[str] = []
            for stage_id, field_patch in validated_patches.items():
                existing = updated_map.get(stage_id)
                if existing is None or existing.spec is None:
                    continue
                if existing.state != d.StageState.WAITING or existing.execution_fence is not None:
                    if strict:
                        raise ProtocolError(
                            E.PROTOCOL_REV_CONFLICT,
                            f"Stage {stage_id!r} on attempt {attempt_id!r} is already started or terminal",
                        )
                    continue
                spec_wire = d.to_wire(existing.spec)
                if not isinstance(spec_wire, dict):
                    continue
                if "env" in field_patch and isinstance(field_patch["env"], Mapping):
                    spec_wire["env"] = {**dict(spec_wire.get("env") or {}), **dict(field_patch["env"])}
                for key_name, val in field_patch.items():
                    if key_name != "env":
                        spec_wire[key_name] = val
                new_spec = cmd.decode_value(d.StageSpec, spec_wire)
                updated_map[stage_id] = replace(existing, spec=new_spec)
                changed_any = True
            for add_spec in validated_add_stages:
                if add_spec.stage_id in updated_map:
                    if strict:
                        raise ProtocolError(
                            E.PROTOCOL_REV_CONFLICT,
                            f"Stage {add_spec.stage_id!r} already exists on attempt {attempt_id!r}",
                        )
                    continue
                inv_key = d.content_digest((study.namespace_id, attempt_id, add_spec.stage_id, 1))
                prereqs = tuple(updated_map[need] for need in add_spec.needs if need in updated_map)
                all_needs_present = len(prereqs) == len(add_spec.needs)
                req_failed = all_needs_present and any(
                    not (p.spec and p.spec.optional) and p.state in failed_terminal for p in prereqs
                )
                all_satisfied = all_needs_present and all(
                    (p.state in self._rules.state_machine.TERMINAL_STAGES)
                    if (p.spec and p.spec.optional) else (p.state in passed_states)
                    for p in prereqs
                )
                initial_state = (
                    d.StageState.SKIPPED if req_failed
                    else (d.StageState.READY if all_satisfied else d.StageState.WAITING)
                )
                updated_map[add_spec.stage_id] = d.StageRun(
                    attempt_id, add_spec.stage_id, 1, add_spec.role, inv_key, initial_state, add_spec,
                )
                added_ids.append(add_spec.stage_id)
                changed_any = True
            if changed_any:
                specs_tuple = tuple(s.spec for s in updated_map.values() if s.spec is not None)
                self._validate_pipeline(specs_tuple, study, revision, experiment.eval_contract)
                updated_attempt = replace(attempt_row, applied_config_digest=d.content_digest(specs_tuple))
                if self._validate_execution is not None:
                    self._validate_execution(updated_attempt, specs_tuple, access)
                if revision.budget.device_hours_cap is not None:
                    non_reused_accel = tuple(
                        s.spec for s in updated_map.values()
                        if s.spec is not None
                        and s.state != d.StageState.REUSED
                        and s.spec.resources.accelerator_count > 0
                    )
                    if any(spec.timeout_s is None for spec in non_reused_accel):
                        raise refuse_admission(
                            "device_budget", study.study_id, "A capped accelerator stage needs a deadline",
                        )
                    new_est = max(
                        updated_attempt.estimated_device_hours,
                        sum(spec.resources.accelerator_count * spec.timeout_s / 3600.0 for spec in non_reused_accel),
                    )
                    delta_hours = new_est - updated_attempt.estimated_device_hours
                    if delta_hours > 0:
                        budget_view = replace(
                            revision.budget,
                            device_hours_spent=sum(row.device_hours_spent for row in study_attempts),
                            usd_spent=sum(row.usd_spent for row in study_attempts),
                            device_hours_reserved=(
                                sum(max(0.0, row.estimated_device_hours - row.device_hours_spent)
                                    for row in live_attempts)
                                + reserved_delta_total
                            ),
                            usd_reserved=sum(max(0.0, row.estimated_usd - row.usd_spent) for row in live_attempts),
                        )
                        self._rules.policy.reserve_budget(budget_view, delta_hours, 0.0, study.study_id)
                        reserved_delta_total += delta_hours
                        updated_attempt = replace(updated_attempt, estimated_device_hours=new_est)
                patched_attempts.append(updated_attempt)
                for stage_id in validated_patches:
                    candidate = updated_map.get(stage_id)
                    if candidate is not None and candidate.state == d.StageState.WAITING:
                        orig = next(s for s in attempt_stages if s.stage_id == stage_id)
                        if candidate != orig:
                            patched_runs.append(candidate)
                for stage_id in added_ids:
                    new_run = updated_map[stage_id]
                    patched_runs.append(new_run)
                    if new_run.state == d.StageState.READY:
                        pipeline_outbox.append(
                            self._outbox(
                                key, study, "place_stage", new_run.invocation_key,
                                attempt_id=attempt_id, stage_id=stage_id,
                            )
                        )
        return merged_spec, tuple(patched_runs), tuple(patched_attempts), tuple(pipeline_outbox)

    def _runtime_gate(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, identity: object, access: d.AccessContext,
    ) -> d.JSONMap:
        if identity is None:
            return {}
        attempt = next((row for row in snapshot.attempts
                        if row.study_id == study.study_id and row.attempt_id == identity), None)
        stages = [row for row in snapshot.stages if row.attempt_id == identity and row.role == "preflight"]
        if not attempt or len(stages) != 1 or not self._verify_fidelity or snapshot.reconciliation_required:
            raise ProtocolError(E.ADMISSION_REFUSED, "A verifiable preflight in this study is required")
        return self._verify_fidelity(attempt, stages[0], access)

    @staticmethod
    def _plan_change(
        row: d.Card | d.Attempt, change: d.JSONMap, revision: d.ProtocolRevision, default_reason: str = "",
    ) -> dict:
        if (
            not isinstance(change, Mapping)
            or set(change) - {"action", "priority", "replacement", "reason"}
            or not isinstance(change.get("reason", ""), str)
        ):
            raise ProtocolError(E.INVALID_REQUEST, "Expected a branch action and optional priority or replacement")
        action = change.get("action")
        priority = change.get("priority", row.plan.get("priority", 0))
        parked = row.plan.get("parked", False)
        if (action not in ("park", "resume", "reprioritize", "supersede", "cancel")
                or type(priority) is not int or not -10000 <= priority <= 10000
                or action == "reprioritize" and "priority" not in change
                or action == "cancel" and ("priority" in change or "replacement" in change)
                or action == "resume" and not parked or action == "park" and parked
                or "replacement" in change and action != "supersede"):
            raise ProtocolError(E.INVALID_REQUEST, "Invalid action for this branch or priority outside ±10000")
        reason = change.get("reason") or default_reason or revision.reason
        return {**change, "priority": priority, "revision": revision.protocol_rev, "reason": reason,
                "parked": action == "park" or action == "reprioritize" and parked}

    def _revise_queue(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision,
        stale: tuple[d.Card, ...], plan: d.JSONMap, key: d.CommandKey, *, default_reason: str = "",
    ) -> tuple[tuple[d.Card, ...], tuple[d.Attempt, ...], tuple[d.StageRun, ...], tuple[d.OutboxItem, ...]]:
        """Revise queued branches or request live cancellation. Old placement messages become cleanup-only."""
        machine = self._rules.state_machine
        stale_by_id = {card.card_id: card for card in stale}
        dead_states = {"SUPERSEDED", "CANCELLED", "FAILED", "CRASHED", "SKIPPED"}
        cards, attempts, stages, outbox = [], [], [], []
        stage_changes = plan.get("stages", {})
        if not isinstance(stage_changes, Mapping):
            raise ProtocolError(E.INVALID_REQUEST, "Expected stage changes by invocation key")
        for kind, rows, field in (("cards", snapshot.cards, "card_id"), ("attempts", snapshot.attempts, "attempt_id")):
            changes = plan.get(kind, {})
            if not isinstance(changes, Mapping):
                raise ProtocolError(E.INVALID_REQUEST, "Expected branch changes by ID")
            if not changes:
                continue
            available = {
                getattr(row, field): stale_by_id.get(row.card_id, row) if isinstance(row, d.Card) else row
                for row in rows if row.study_id == study.study_id
            }
            for identity, change in changes.items():
                row = available.get(identity)
                if not row:
                    raise ProtocolError(E.INVALID_REQUEST, "Branch unavailable in this study")
                update = self._plan_change(row, change, revision, default_reason=default_reason)
                supersede = update["action"] == "supersede"
                cancel = update["action"] == "cancel"
                if "replacement" in update:
                    target = update["replacement"]
                    if (not isinstance(target, str) or target == identity or target not in available
                            or available[target].state.value in dead_states
                            or not isinstance(changes.get(target, {}), Mapping)
                            or changes.get(target, {}).get("action") in {"supersede", "cancel"}):
                        raise ProtocolError(E.INVALID_REQUEST, "Replacement requires a distinct live branch")
                if isinstance(row, d.Card):
                    if cancel or row.state not in {d.CardState.PREPARING, d.CardState.PREPARED, d.CardState.STALE}:
                        raise ProtocolError(E.INVALID_REQUEST, "Only pending cards may change")
                    card = (machine.transition_card(row, d.CardState.SUPERSEDED) if supersede
                            else replace(row, card_rev=row.card_rev + 1))
                    cards.append(replace(card, plan=update))
                    continue
                if cancel:
                    if row.state in machine.TERMINAL_ATTEMPTS or row.attempt_kind == "adopted":
                        raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Attempt is settled or unmanaged")
                    own_stages = [stage for stage in snapshot.stages if stage.attempt_id == identity]
                    occupied = False
                    for stage in own_stages:
                        if stage.state in machine.TERMINAL_STAGES:
                            continue
                        if stage.execution_fence is not None or stage.state in self._rules.leases.OCCUPIED_STAGES:
                            occupied = True
                            stages.append(replace(stage, cancel_requested=True))
                            outbox.append(self._outbox(key, study, "cancel_stage", stage.invocation_key))
                        else:
                            stages.append(machine.transition_stage(stage, d.StageState.CANCELLED))
                    if not occupied:
                        settled_row = (
                            machine.transition_attempt(row, d.AttemptState.EXITED)
                            if row.state in {d.AttemptState.STARTING, d.AttemptState.RUNNING, d.AttemptState.UNKNOWN}
                            else row
                        )
                        attempts.append(replace(
                            machine.transition_attempt(settled_row, d.AttemptState.CANCELLED), plan=update,
                        ))
                        design = next((e for e in snapshot.experiments if e.experiment_id == row.experiment_id), None)
                        if design and design.card_id:
                            for ad in snapshot.cards:
                                if ad.card_id == design.card_id and ad.state == d.CardState.ADMITTED:
                                    cards.append(machine.transition_card(ad, d.CardState.CONSUMED))
                    else:
                        attempts.append(replace(row, plan=update))
                    continue
                if row.state != d.AttemptState.READY:
                    raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Only unstarted attempts may change")
                if supersede:
                    row = machine.transition_attempt(row, d.AttemptState.SUPERSEDED)
                attempts.append(replace(row, plan=update))
                for stage in snapshot.stages:
                    if stage.attempt_id != identity:
                        continue
                    if stage.execution_fence or stage.state not in {d.StageState.READY, d.StageState.WAITING}:
                        raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Stage already has physical custody")
                    if supersede:
                        stages.append(machine.transition_stage(stage, d.StageState.SUPERSEDED))
                    elif stage.state == d.StageState.READY:
                        stages.append(replace(stage, placement_rev=revision.protocol_rev))
                        if not update["parked"]:
                            outbox.append(self._outbox(
                                key, study, "place_stage", stage.invocation_key, attempt_id=identity,
                                stage_id=stage.stage_id, protocol_rev=row.protocol_rev,
                                placement_rev=revision.protocol_rev,
                            ))
        if stage_changes:
            attempts_by_id = {row.attempt_id: row for row in snapshot.attempts if row.study_id == study.study_id}
            already_attempts = {row.attempt_id for row in attempts}
            stages_by_key = {
                stage.invocation_key: stage for stage in snapshot.stages if stage.attempt_id in attempts_by_id
            }
            study_attempts_all = tuple(attempts_by_id.values())
            live_attempts_all = [
                row for row in study_attempts_all
                if row.pending_cost_invocations or row.state not in machine.TERMINAL_ATTEMPTS
            ]
            timeout_delta_total = 0.0
            for invocation_key, change in stage_changes.items():
                stage = stages_by_key.get(invocation_key)
                valid_cancel = (
                    isinstance(change, Mapping)
                    and set(change) <= {"action", "reason"}
                    and change.get("action") == "cancel"
                    and isinstance(change.get("reason", ""), str)
                )
                valid_extend = (
                    isinstance(change, Mapping)
                    and set(change) <= {"action", "timeout_s", "reason"}
                    and change.get("action") == "extend_timeout"
                    and isinstance(change.get("reason", ""), str)
                )
                if stage is None or not (valid_cancel or valid_extend):
                    raise ProtocolError(
                        E.INVALID_REQUEST,
                        "Stage plan updates require a live invocation and action 'cancel' or 'extend_timeout'",
                    )
                owner_attempt = attempts_by_id[stage.attempt_id]
                if stage.attempt_id in already_attempts or stage.state in machine.TERMINAL_STAGES:
                    raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Stage is already settled or modified in this plan")
                if valid_extend:
                    if stage.cancel_requested or owner_attempt.state in machine.TERMINAL_ATTEMPTS:
                        raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Cannot extend timeout of a cancelling stage")
                    if stage.spec is None:
                        raise ProtocolError(E.INVALID_REQUEST, "Stage timeout extension requires a frozen StageSpec")
                    raw_new_t = change.get("timeout_s")
                    if (
                        type(raw_new_t) not in (int, float)
                        or not _finite_float(float(raw_new_t))
                        or float(raw_new_t) <= 0.0
                        or float(raw_new_t) > 604800.0
                    ):
                        raise ProtocolError(
                            E.INVALID_REQUEST,
                            "Stage timeout_s must be a finite number in (0, 604800]",
                        )
                    new_timeout_s = float(raw_new_t)
                    old_timeout_s = stage.spec.timeout_s
                    if old_timeout_s is None or new_timeout_s <= float(old_timeout_s):
                        raise ProtocolError(
                            E.INVALID_REQUEST,
                            f"Stage timeout extension must strictly exceed current timeout_s ({old_timeout_s})",
                        )
                    accel_count = stage.spec.resources.accelerator_count
                    delta_hours = (
                        (new_timeout_s - float(old_timeout_s)) * accel_count / 3600.0
                        if accel_count > 0 else 0.0
                    )
                    if delta_hours > 0.0 and revision.budget.device_hours_cap is not None:
                        budget_view = replace(
                            revision.budget,
                            device_hours_spent=sum(row.device_hours_spent for row in study_attempts_all),
                            usd_spent=sum(row.usd_spent for row in study_attempts_all),
                            device_hours_reserved=(
                                sum(max(0.0, row.estimated_device_hours - row.device_hours_spent)
                                    for row in live_attempts_all)
                                + timeout_delta_total
                            ),
                            usd_reserved=sum(
                                max(0.0, row.estimated_usd - row.usd_spent) for row in live_attempts_all
                            ),
                        )
                        self._rules.policy.reserve_budget(budget_view, delta_hours, 0.0, study.study_id)
                        timeout_delta_total += delta_hours
                    updated_spec = replace(stage.spec, timeout_s=new_timeout_s)
                    updated_stage = replace(stage, spec=updated_spec)
                    stages.append(updated_stage)
                    updated_owner = replace(
                        owner_attempt,
                        estimated_device_hours=owner_attempt.estimated_device_hours + delta_hours,
                    )
                    attempts.append(updated_owner)
                    already_attempts.add(stage.attempt_id)
                    if stage.execution_fence is not None or stage.state in self._rules.leases.OCCUPIED_STAGES:
                        outbox.append(self._outbox(
                            key, study, "update_stage_timeout", stage.invocation_key,
                            fence=stage.execution_fence, timeout_s=new_timeout_s,
                        ))
                    continue
                cancel_spec: dict[str, object] = {"action": "cancel"}
                if change.get("reason"):
                    cancel_spec["reason"] = change["reason"]
                update = self._plan_change(owner_attempt, cancel_spec, revision)
                if stage.execution_fence is not None or stage.state in self._rules.leases.OCCUPIED_STAGES:
                    stages.append(replace(stage, cancel_requested=True))
                    outbox.append(self._outbox(key, study, "cancel_stage", stage.invocation_key))
                    attempts.append(replace(owner_attempt, plan=update))
                    already_attempts.add(stage.attempt_id)
                else:
                    cancelled_stage = machine.transition_stage(stage, d.StageState.CANCELLED)
                    sibling_map = {s.stage_id: s for s in snapshot.stages if s.attempt_id == stage.attempt_id}
                    sibling_map[stage.stage_id] = cancelled_stage
                    stages.append(cancelled_stage)
                    for other in sibling_map.values():
                        if other.stage_id != stage.stage_id and other.state not in machine.TERMINAL_STAGES and (
                            other.execution_fence is None and other.state not in self._rules.leases.OCCUPIED_STAGES
                        ):
                            cancelled_other = machine.transition_stage(other, d.StageState.CANCELLED)
                            sibling_map[other.stage_id] = cancelled_other
                            stages.append(cancelled_other)
                    if all(s.state in machine.TERMINAL_STAGES for s in sibling_map.values()):
                        settled_row = (
                            machine.transition_attempt(owner_attempt, d.AttemptState.EXITED)
                            if owner_attempt.state in {
                                d.AttemptState.STARTING, d.AttemptState.RUNNING, d.AttemptState.UNKNOWN,
                            } else owner_attempt
                        )
                        attempts.append(replace(
                            machine.transition_attempt(settled_row, d.AttemptState.CANCELLED), plan=update,
                        ))
                    else:
                        attempts.append(replace(owner_attempt, plan=update))
                    already_attempts.add(stage.attempt_id)
        if "runtime_gate" in plan or attempts:
            updated = {row.attempt_id: row for row in attempts}
            stages_by_attempt: dict[str, list[d.StageRun]] = {}
            for stage in snapshot.stages:
                stages_by_attempt.setdefault(stage.attempt_id, []).append(stage)
            for original in snapshot.attempts:
                row = updated.get(original.attempt_id, original)
                own_stages = stages_by_attempt.get(row.attempt_id, ())
                preflight_only = bool(own_stages) and all(stage.role == "preflight" for stage in own_stages)
                if (row.study_id == study.study_id and row.state == d.AttemptState.READY
                        and row.attempt_kind == "experiment" and not preflight_only
                        and not row.plan.get("parked") and row.runtime_gate != revision.runtime_gate):
                    raise ProtocolError(E.ADMISSION_REFUSED, "Park or supersede work pinned to another runtime")
        return tuple(cards), tuple(attempts), tuple(stages), tuple(outbox)

    @staticmethod
    def _parents(
        snapshot: d.AuthoritySnapshot, study: d.Study, parents: tuple[str, ...],
        *, singular: str | None = None, child: str | None = None,
    ) -> tuple[str, ...]:
        if not parents and singular:
            parents = (singular,)
        if (not isinstance(parents, tuple) or len(parents) > 256
                or any(not isinstance(item, str) or not item.strip() for item in parents)
                or len(set(parents)) != len(parents)
                or singular is not None and parents != (singular,)
                or child is not None and child in parents):
            raise ProtocolError(E.INVALID_REQUEST, "Invalid, duplicate or cyclic parent references")
        attempts = {row.attempt_id: row for row in snapshot.attempts if row.study_id == study.study_id}
        if not set(parents) <= attempts.keys():
            raise ProtocolError(E.INVALID_REQUEST, "A parent is unavailable in this study")
        if child is not None:
            pending = list(parents)
            visited = set()
            while pending:
                identity = pending.pop()
                if identity == child:
                    raise ProtocolError(E.INVALID_REQUEST, "Attempt ancestry contains a cycle")
                if identity in visited:
                    continue
                visited.add(identity)
                parent = attempts.get(identity)
                if parent is None:
                    raise ProtocolError(E.INVALID_REQUEST, "An ancestor is unavailable in this study")
                pending.extend(parent.parent_attempt_ids)
                if parent.parent_attempt_id:
                    pending.append(parent.parent_attempt_id)
        return parents

    def _card(
        self, payload: cmd.CardPayload, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        card = next((row for row in snapshot.cards if row.card_id == payload.card_id), None)
        dependencies = payload.depends_on
        if dependencies.measurement_digest not in (None, revision.measurement_digest) or (
            dependencies.admission_digest not in (None, revision.admission_digest)
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Card dependencies differ from the active protocol")
        parents = self._parents(
            snapshot, study, dependencies.parent_attempt_ids, singular=dependencies.parent_attempt_id,
        )
        dependencies = replace(
            dependencies, measurement_digest=revision.measurement_digest,
            admission_digest=revision.admission_digest, parent_attempt_ids=parents,
            parent_attempt_id=parents[0] if len(parents) == 1 else None,
        )
        if card is None:
            if payload.card_rev is not None:
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Card has no existing revision")
            card = d.Card(payload.card_id, study.study_id, payload.hypothesis_id, depends_on=dependencies)
        elif card.study_id != study.study_id or card.hypothesis_id != payload.hypothesis_id or (
            payload.card_rev != card.card_rev
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Card identity or revision has changed")
        if card.plan.get("parked"):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Resume this card before preparing it")
        if card.state in {d.CardState.DRAFT, d.CardState.STALE}:
            card = self._rules.state_machine.transition_card(card, d.CardState.PREPARING)
        if card.state != d.CardState.PREPARING:
            raise ProtocolError(E.INVALID_REQUEST, "Card is unavailable for preparation")
        card = replace(card, depends_on=dependencies, workspace_ref=payload.workspace_ref,
                       payload_blob_ref=payload.payload_blob_ref)
        if payload.prepared:
            card = self._rules.state_machine.transition_card(card, d.CardState.PREPARED)
        event = self._event(key, access, time, study, "card_submitted", {"card": card})
        return {"card": card}, (event,), d.AuthorityChanges(cards=(card,)), ()

    def _preverify_artifacts(
        self, refs: tuple[d.ArtifactRef, ...], access: d.AccessContext,
    ) -> dict[d.ArtifactRef, d.ArtifactVerification]:
        if not refs or self.artifacts is None:
            return {}
        verified: dict[d.ArtifactRef, d.ArtifactVerification] = {}
        for ref in dict.fromkeys(refs):
            try:
                receipt = self.artifacts.verify(ref, access)
            except Exception:  # noqa: BLE001 — defer verification errors to the transactional apply path
                continue
            if receipt is not None and receipt.verified and receipt.ref == ref:
                verified[ref] = receipt
        return verified

    def _verified_artifacts(
        self, refs: tuple[d.ArtifactRef, ...], access: d.AccessContext,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
    ) -> None:
        for ref in refs:
            receipt = preverified.get(ref) if preverified else None
            if receipt is None:
                receipt = self.artifacts.verify(ref, access) if self.artifacts else None
            if receipt is None or not receipt.verified or receipt.ref != ref:
                raise refuse_admission("artifact_integrity", ref.sha256, "Artifact could not be verified")

    def _artifact(
        self, payload: cmd.ArtifactPayload, study: d.Study, access: d.AccessContext,
        time: d.AuthorityTime, key: d.CommandKey,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
    ) -> _WriteResult:
        self._verified_artifacts((payload.artifact,), access, preverified=preverified)
        if payload.fact_ref not in (None, payload.artifact.sha256):
            raise ProtocolError(E.INVALID_REQUEST, "Artifact fact reference must match the verified digest")
        event = self._event(key, access, time, study, "artifact_registered",
                            {"artifact": payload.artifact, "fact_ref": payload.artifact.sha256})
        return {"artifact": payload.artifact}, (event,), d.AuthorityChanges(), (
            self._outbox(key, study, "project_knowledge", payload.artifact.sha256),
        )

    def _problem(
        self, payload: cmd.ProblemPayload, snapshot: d.AuthoritySnapshot, study: d.Study,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        valid_text = self._rules.state_machine.valid_knowledge_text
        if not valid_text(payload.problem_id) or not all(map(valid_text, payload.question_ids)):
            raise ProtocolError(E.INVALID_REQUEST, "Problem and question IDs must be valid knowledge identifiers")
        problem = next((row for row in snapshot.problems
                        if (row.namespace_id, row.problem_id) == (study.namespace_id, payload.problem_id)), None)
        ref = payload.evidence_ref
        if ref is not None and not valid_text(ref):
            raise ProtocolError(E.INVALID_REQUEST, "Problem evidence must be a nonempty reference")
        occurrences = ()
        event_payload = {"evidence_ref": ref, "criteria_met": payload.criteria_met}
        if problem is None:
            if payload.state != d.ProblemState.SUSPECTED or not valid_text(payload.resolution_criteria):
                raise ProtocolError(
                    E.INVALID_REQUEST, "Record a suspected problem with predeclared resolution criteria",
                )
            problem = d.Problem(
                study.namespace_id, payload.problem_id, payload.resolution_criteria, payload.severity or "medium",
                evidence_refs=(ref,) if ref else (), question_ids=tuple(dict.fromkeys(payload.question_ids)),
            )
            occurrence_id = "occurrence:" + d.content_digest((study.namespace_id, study.study_id, problem.problem_id))
            occurrence = d.ProblemOccurrence(occurrence_id, study.namespace_id, problem.problem_id,
                                             study.study_id, study.domain_id, evidence_ref=ref)
            occurrences = (occurrence,)
            event_payload["problem_occurrence"] = occurrence
            event_type = "problem.recorded"
        else:
            if payload.resolution_criteria not in (None, problem.resolution_criteria):
                raise ProtocolError(E.INVALID_REQUEST, "A problem's predeclared resolution criteria cannot be replaced")
            event_payload["previous_state"] = problem.state
            problem = self._rules.state_machine.transition_problem(
                problem, payload.state, evidence_ref=ref, criteria_met=payload.criteria_met,
            )
            problem = replace(problem, severity=payload.severity or problem.severity,
                              question_ids=tuple(dict.fromkeys((*problem.question_ids, *payload.question_ids))))
            event_type = "problem.transitioned"
        event_payload["problem"] = {**d.to_wire(problem), "domain_id": study.domain_id}
        event = self._event(key, access, time, study, event_type, event_payload)
        return {"problem": problem}, (event,), d.AuthorityChanges(problems=(problem,), occurrences=occurrences), (
            self._outbox(key, study, "project_knowledge", problem.problem_id),
        )

    def _lesson(
        self, payload: cmd.LessonPayload, study: d.Study, access: d.AccessContext,
        time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        lesson = self._rules.state_machine.record_lesson(d.Lesson(
            study.namespace_id, payload.lesson_id, payload.direction_assessment, payload.implementation_status,
            payload.applicability_scope, payload.evidence_refs, study.domain_id,
        ))
        event = self._event(key, access, time, study, "lesson.recorded", {"lesson": lesson})
        return {"lesson": lesson}, (event,), d.AuthorityChanges(), (
            self._outbox(key, study, "project_knowledge", lesson.lesson_id),
        )

    def _verdict(
        self, payload: cmd.VerdictPayload, snapshot: d.AuthoritySnapshot, study: d.Study,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        attempt = next((
            row for row in snapshot.attempts
            if row.study_id == study.study_id and row.attempt_id == payload.attempt_id
        ), None)
        revision = next((
            row for row in snapshot.revisions
            if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)
        ), None)
        exploratory = (
            attempt is not None
            and attempt.inferential_tier == d.InferentialTier.EXPLORATORY
            and (revision is None or revision.scientific_policy == d.ScientificPolicy.EXPLORATORY)
        )
        valid_measured = (
            attempt is not None
            and attempt.measurement_validity in {
                d.MeasurementValidity.VALID_OBSERVED, d.MeasurementValidity.VALID_PROTECTED,
            }
            and bool(attempt.metrics)
        )
        exploratory_evidenced = (
            exploratory
            and (
                attempt.measurement_validity == d.MeasurementValidity.UNVERIFIED_SELF_REPORTED
                or bool(attempt.evidence_refs)
            )
        )
        verdict = payload.scientific_assessment
        implementation = payload.implementation_assessment
        failed_impl_verdict = (
            attempt is not None
            and attempt.state in {d.AttemptState.FAILED, d.AttemptState.CRASHED, d.AttemptState.CANCELLED}
            and verdict == d.ScientificAssessment.INCONCLUSIVE
            and implementation != d.ImplementationAssessment.CLEAN
            and bool(attempt.evidence_refs)
        )
        if (attempt is None
                or (attempt.state not in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED} and not failed_impl_verdict)
                or not attempt.evidence_refs
                or not (valid_measured or exploratory_evidenced or failed_impl_verdict)):
            raise refuse_admission(
                "verdict_evidence", payload.attempt_id, "A settled and measured attempt is required",
            )
        refs = set(payload.evidence_refs)
        accepted = set(attempt.evidence_refs)
        scoped = set(snapshot.study_fact_refs.get(study.study_id, ()))
        foreign_attempt_refs = {
            ref
            for row in snapshot.attempts
            if row.study_id == study.study_id and row.attempt_id != attempt.attempt_id
            for ref in (row.attempt_id, *row.evidence_refs)
        } - accepted
        if (
            not refs
            or not (refs & accepted)
            or not refs <= (accepted | scoped)
            or attempt.attempt_id in refs
            or bool(refs & foreign_attempt_refs)
        ):
            raise refuse_admission(
                "verdict_evidence", payload.attempt_id, "Evidence must belong to this measured attempt",
            )
        experiment = next((
            row for row in snapshot.experiments
            if row.experiment_id == attempt.experiment_id and row.study_id == study.study_id
        ), None)
        if experiment is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The attempt design is unavailable")
        if verdict in {d.ScientificAssessment.GO, d.ScientificAssessment.KILL} and (
            implementation != d.ImplementationAssessment.CLEAN
        ):
            raise ProtocolError(E.INVALID_REQUEST, "A scientific decision requires a clean implementation")
        if attempt.implementation_assessment not in {
            d.ImplementationAssessment.NOT_CHECKED, implementation,
        } or attempt.scientific_assessment not in {
            d.ScientificAssessment.PENDING, d.ScientificAssessment.EXPLORATORY_ONLY, verdict,
        }:
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "The existing assessment requires explicit review")
        if any(
            ob.study_id == study.study_id and ob.kind == "paired_comparison"
            and ob.envelope.context.get("attempt_id") == attempt.attempt_id
            and ob.state != d.ObligationState.SATISFIED
            for ob in snapshot.obligations
        ):
            raise refuse_admission(
                "paired_comparison", attempt.attempt_id, "The required paired comparison is unresolved",
            )
        updated_plan = dict(attempt.plan)
        if payload.tactical_decision is not None:
            updated_plan["tactical_decision"] = payload.tactical_decision
        else:
            updated_plan.pop("tactical_decision", None)
        merged_evidence_refs = tuple(dict.fromkeys((*attempt.evidence_refs, *payload.evidence_refs)))
        updated = replace(
            attempt, scientific_assessment=verdict, implementation_assessment=implementation,
            plan=updated_plan, evidence_refs=merged_evidence_refs,
        )
        guards = ()
        if verdict == d.ScientificAssessment.KILL and attempt.scientific_assessment != verdict:
            if not experiment.fingerprint:
                raise ProtocolError(E.INVALID_REQUEST, "A scoped design fingerprint is required")
            guards = (self._rules.policy.KillList.strike(
                snapshot.guards, study.namespace_id, study.domain_id, experiment.scope_key,
                experiment.fingerprint, payload.evidence_refs[0],
            ),)
        status = {
            d.ImplementationAssessment.CLEAN: d.ImplementationStatus.VALID_IMPL,
            d.ImplementationAssessment.INERT_PATH: d.ImplementationStatus.INERT_PATH,
            d.ImplementationAssessment.DEFECTIVE_IMPL: d.ImplementationStatus.REFUTED_DESIGN_INSTANCE,
            d.ImplementationAssessment.LEAKAGE_DETECTED: d.ImplementationStatus.LEAKY_IMPL,
        }[implementation]
        direction = d.DirectionAssessment.UNTESTED_DUE_TO_IMPL
        if implementation == d.ImplementationAssessment.CLEAN:
            direction = {
                d.ScientificAssessment.GO: d.DirectionAssessment.SUPPORTED,
                d.ScientificAssessment.KILL: d.DirectionAssessment.REFUTED,
                d.ScientificAssessment.INCONCLUSIVE: d.DirectionAssessment.INCONCLUSIVE,
            }[verdict]
        lesson_scope: dict[str, object] = {
            "attempt_id": attempt.attempt_id, "scope_key": experiment.scope_key, "summary": payload.summary,
        }
        if payload.tactical_decision is not None:
            lesson_scope["tactical_decision"] = payload.tactical_decision
        lesson = cmd.LessonPayload(
            "assessment-" + d.content_digest((study.study_id, payload)),
            direction, status,
            lesson_scope,
            payload.evidence_refs,
        )
        _, lesson_events, _, outbox = self._lesson(lesson, study, access, time, key)
        decision = payload.tactical_decision or verdict.value
        event = self._event(
            key, access, time, study, "attempt.assessed",
            {"attempt": updated, "summary": payload.summary, "evidence_refs": payload.evidence_refs,
             "decision": decision},
        )
        changes = d.AuthorityChanges(attempts=(updated,), guards=guards)
        return {
            "attempt": updated, "lesson_id": lesson.lesson_id, "decision": decision,
        }, (event, *lesson_events), changes, outbox

    @staticmethod
    def _eval_contract(revision: d.ProtocolRevision, contract_id: str) -> d.EvalContract:
        contract = next((row for row in revision.eval_contracts if row.eval_contract_id == contract_id), None)
        if contract is None:
            raise refuse_admission(
                "eval_contract", contract_id, "Evaluation contract is unavailable in the active protocol",
            )
        return contract

    def _experiment(
        self, request: cmd.SubmitExperiment | cmd.SubmitEval | cmd.SubmitAdopt, snapshot: d.AuthoritySnapshot,
        study: d.Study, revision: d.ProtocolRevision, access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
    ) -> _WriteResult:
        """Freeze a submission and admit it, or record the gate that holds it."""
        payload = request.payload
        previous = next((row for row in snapshot.attempts if row.attempt_id == payload.attempt_id), None)
        if previous and not (isinstance(payload, cmd.AdoptPayload) and payload.update_existing):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Attempt ID is already in use")
        contract = self._eval_contract(revision, payload.eval_contract_id)
        admission = getattr(payload, "protected_admission", None)
        requested_tier = getattr(payload, "inferential_tier", d.InferentialTier.EXPLORATORY)
        if (admission is not None or requested_tier != d.InferentialTier.EXPLORATORY
            or contract.inferential_tier != d.InferentialTier.EXPLORATORY or contract.protected_release_digest):
            return self._admit_protected(request, snapshot, study, contract, access, time, key)
        if any(row.protected_binding and row.protected_binding.attempt_id == payload.attempt_id
               for row in snapshot.experiments):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Attempt ID is already registered for protected scoring")
        card = None
        if isinstance(request, cmd.SubmitEval):
            experiment, attempt = self._evaluation_design(request, snapshot, study, contract, access)
        else:
            experiment, attempt, card = self._new_experiment_design(request, snapshot, study, contract)
        if previous is not None:
            current = next((r for r in snapshot.experiments if r.experiment_id == previous.experiment_id), None)
            if (not current or previous.attempt_kind != "adopted" or not previous.observed_process
                or previous.provenance_level != d.ExecutionProvenance.UNMANAGED_ADOPTED
                or previous.state not in {d.AttemptState.RUNNING, d.AttemptState.UNKNOWN}
                or previous.study_id != study.study_id or not any(
                    r.study_id == study.study_id and r.protocol_rev == previous.protocol_rev
                    and r.measurement_digest == revision.measurement_digest
                    for r in snapshot.revisions
                )
                or previous.experiment_id != experiment.experiment_id or current.eval_contract != contract
                or previous.source_digest != attempt.source_digest
                or previous.applied_config_digest != attempt.applied_config_digest
                or payload.parent_attempt_ids and payload.parent_attempt_ids != previous.parent_attempt_ids
                or payload.control_exp_id and payload.control_exp_id != current.control_exp_id
                or payload.card_id and payload.card_id != current.card_id):
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Cannot replace an unrelated or settled attempt")
            pinned = replace(study, protocol_rev=previous.protocol_rev)
            body, events, changes, outbox = self._adopt_experiment(
                payload, pinned, current, previous, access, time, key, preverified=preverified,
                snapshot=snapshot, revision=revision,
            )
            changes, terminal = self._settle_study(snapshot, changes, study, key, access, time)
            return body, (*events, *terminal), changes, outbox
        self._validate_experiment_identity(snapshot, experiment, attempt)
        fingerprint = d.content_digest(
            experiment.intervention or (attempt.source_digest, attempt.applied_config_digest),
        )
        experiment = replace(experiment, fingerprint=fingerprint)
        if isinstance(request, cmd.SubmitAdopt):
            body, events, changes, outbox = self._adopt_experiment(
                request.payload, study, experiment, attempt, access, time, key, preverified=preverified,
                snapshot=snapshot, revision=revision,
            )
            if card is not None:
                admitted = self._rules.state_machine.transition_card(card, d.CardState.ADMITTED)
                consumed = self._rules.state_machine.transition_card(admitted, d.CardState.CONSUMED)
                changes = replace(changes, cards=(consumed,))
            return body, events, changes, outbox

        if snapshot.reconciliation_required or snapshot.store_incarnation_id != time.store_incarnation_id:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The authority must reconcile before admitting new work")
        guard = self._rules.policy.KillList.matching(
            snapshot.guards, study.namespace_id, study.domain_id, experiment.scope_key, fingerprint,
        )
        if guard is not None:
            raise refuse_admission(
                guard.guard_id, next(iter(guard.evidence_refs), guard.guard_id),
                "A scoped admission guard holds this design",
            )
        payload = request.payload
        if isinstance(request, cmd.SubmitExperiment) and payload.retry_of_attempt_id is None:
            stored_pipe = revision.pipeline_spec.get("stages") if isinstance(revision.pipeline_spec, Mapping) else None
            if isinstance(stored_pipe, Mapping) and stored_pipe:
                merged_stages: list[d.StageSpec] = []
                pipe_applied = False
                for spec in payload.stages:
                    patch_fields = stored_pipe.get(spec.stage_id)
                    if (
                        isinstance(patch_fields, Mapping)
                        and patch_fields
                        and spec.stage_id not in payload.reuse_stages
                    ):
                        spec_wire = d.to_wire(spec)
                        if isinstance(spec_wire, dict):
                            if "env" in patch_fields and isinstance(patch_fields["env"], Mapping):
                                spec_wire["env"] = {
                                    **dict(spec_wire.get("env") or {}), **dict(patch_fields["env"]),
                                }
                            for key_name, val in patch_fields.items():
                                if key_name != "env":
                                    spec_wire[key_name] = val
                            merged_stages.append(cmd.decode_value(d.StageSpec, spec_wire))
                            pipe_applied = True
                            continue
                    merged_stages.append(spec)
                if pipe_applied:
                    new_stages = tuple(merged_stages)
                    payload = replace(payload, stages=new_stages)
                    attempt = replace(attempt, applied_config_digest=d.content_digest(new_stages))
        order = self._validate_pipeline(payload.stages, study, revision, contract)
        overrides = {s.stage_id: s.argv_overrides for s in payload.stages if s.argv_overrides}
        if overrides:
            attempt = replace(attempt, launch_overrides=overrides)
        is_preflight = bool(payload.stages) and all(stage.role == "preflight" for stage in payload.stages)
        if revision.runtime_gate and isinstance(request, cmd.SubmitExperiment) and not is_preflight:
            gate = revision.runtime_gate
            if (not attempt.source_ref or attempt.source_digest != gate["source_digest"]
                    or attempt.source_ref.sha256 != attempt.source_digest
                    or attempt.git_provenance.get("git_head_sha") != gate["git_head_sha"]
                    or attempt.git_provenance.get("git_dirty") is not False):
                raise refuse_admission("runtime_gate", gate["attempt_id"], "Runtime differs from verified preflight")
            attempt = replace(attempt, runtime_gate=gate)
        if isinstance(request, cmd.SubmitExperiment) and payload.plan_metadata:
            safe_meta = {
                str(k): v for k, v in payload.plan_metadata.items()
                if str(k) not in {"parked", "priority", "action"}
            }
            if safe_meta:
                attempt = replace(attempt, plan={**attempt.plan, **safe_meta})
        if isinstance(request, cmd.SubmitExperiment) and payload.allow_completed_study:
            attempt = replace(attempt, plan={**attempt.plan, "allow_completed_study": True})
        if isinstance(request, cmd.SubmitExperiment) and payload.priority:
            if type(payload.priority) is not int or not -10000 <= payload.priority <= 10000:
                raise ProtocolError(E.INVALID_REQUEST, "Attempt priority must be an integer in [-10000, 10000]")
            attempt = replace(attempt, plan={**attempt.plan, "priority": payload.priority})
        if isinstance(request, cmd.SubmitExperiment) and payload.start_parked:
            attempt = replace(attempt, plan=self._plan_change(attempt, {"action": "park"}, revision))
        for spec in payload.stages:
            if spec.source_ref is not None:
                self._verified_artifacts((spec.source_ref,), access)
        if self._validate_admission is not None:
            self._validate_admission(study, experiment, payload.stages)
        if self._validate_execution is not None:
            self._validate_execution(attempt, payload.stages, access)
        attempt = self._reserve_experiment_budget(snapshot, study, revision, attempt, payload)
        specs = {spec.stage_id: spec for spec in payload.stages}
        reuse_map = payload.reuse_stages if isinstance(request, cmd.SubmitExperiment) else {}
        if reuse_map and not set(reuse_map) <= set(specs):
            raise ProtocolError(E.INVALID_REQUEST, "Reuse map references an unknown stage_id")
        reused_refs: list[d.ArtifactRef] = []
        reused_evidence_refs: list[str] = []
        built_stages: list[d.StageRun] = []
        satisfied_upstream_ids: set[str] = set()
        reused_source_attempts: list[d.Attempt] = []
        attempts_in_namespace = {
            row.attempt_id: row for row in snapshot.attempts
        }
        experiments_in_study = {
            row.experiment_id: row for row in snapshot.experiments
        }
        for stage_id in order:
            spec = specs[stage_id]
            inv_key = d.content_digest((study.namespace_id, attempt.attempt_id, stage_id, 1))
            if stage_id in reuse_map:
                info = reuse_map[stage_id]
                if not isinstance(info, Mapping):
                    raise ProtocolError(E.INVALID_REQUEST, f"Invalid reuse specification for stage {stage_id!r}")
                from_attempt = info.get("from_attempt_id") or info.get("from_attempt")
                if info.get("skipped_optional") is True or info.get("explicit_skip") is True:
                    explicit_skip = info.get("explicit_skip") is True
                    if (
                        (not spec.optional and not explicit_skip)
                        or not isinstance(from_attempt, str)
                        or from_attempt not in attempts_in_namespace
                    ):
                        raise ProtocolError(
                            E.INVALID_REQUEST,
                            f"Optional stage skip reuse for {stage_id!r} requires optional=True and a valid from_attempt_id",
                        )
                    base_skip = d.StageRun(
                        attempt.attempt_id, stage_id, 1, spec.role, inv_key,
                        d.StageState.READY, spec, finished_at_utc=time.now,
                    )
                    built_stages.append(
                        self._rules.state_machine.transition_stage(base_skip, d.StageState.SKIPPED),
                    )
                    satisfied_upstream_ids.add(stage_id)
                    continue
                manifest_ref = info.get("output_manifest_ref")
                if isinstance(manifest_ref, Mapping):
                    manifest_ref = manifest_ref.get("sha256")
                if not isinstance(from_attempt, str) or not from_attempt.strip() or not isinstance(manifest_ref, str):
                    raise ProtocolError(
                        E.INVALID_REQUEST,
                        f"Stage reuse for {stage_id!r} requires from_attempt_id and output_manifest_ref",
                    )
                source_attempt = attempts_in_namespace.get(from_attempt)
                if source_attempt is None:
                    raise refuse_admission(
                        "stage_reuse", from_attempt, f"Reuse producer attempt {from_attempt!r} is unavailable",
                    )
                artifact = d.ArtifactRef(manifest_ref)
                self._verified_artifacts((artifact,), access)
                reused_refs.append(artifact)
                source_candidates = [
                    row for row in snapshot.stages
                    if row.attempt_id == from_attempt and row.stage_id == stage_id
                ]
                source_stage = max(source_candidates, key=lambda r: r.run_no) if source_candidates else None
                inherited_metrics: dict[str, object] = {}
                effective_origin = from_attempt
                if (
                    source_stage is not None
                    and source_stage.state in {d.StageState.SUCCEEDED, d.StageState.REUSED}
                    and source_stage.output_manifest_ref == manifest_ref
                ):
                    if source_stage.metrics:
                        inherited_metrics = dict(source_stage.metrics)
                    if source_stage.state == d.StageState.REUSED and source_stage.reused_from_attempt:
                        effective_origin = source_stage.reused_from_attempt
                    if source_attempt not in reused_source_attempts:
                        reused_source_attempts.append(source_attempt)
                ext_ckpt = info.get("external_checkpoint", {})
                if not ext_ckpt and source_stage is not None and source_stage.external_checkpoint:
                    ext_ckpt = source_stage.external_checkpoint
                if not isinstance(ext_ckpt, Mapping):
                    raise ProtocolError(E.INVALID_REQUEST, "Reused stage external_checkpoint must be an object")
                base_stage = d.StageRun(
                    attempt.attempt_id, stage_id, 1, spec.role, inv_key,
                    d.StageState.READY, spec,
                    cache_key=str(info["cache_key"]) if isinstance(info.get("cache_key"), str) else None,
                    reused_from_attempt=effective_origin,
                    output_manifest_ref=manifest_ref,
                    metrics=inherited_metrics,
                    external_checkpoint=dict(ext_ckpt),
                    finished_at_utc=time.now,
                )
                reused_stage = self._rules.state_machine.transition_stage(
                    base_stage, d.StageState.REUSED, producer_verified=True,
                )
                built_stages.append(reused_stage)
                satisfied_upstream_ids.add(stage_id)
            else:
                initial_state = (
                    d.StageState.READY
                    if all(need in satisfied_upstream_ids for need in spec.needs)
                    else d.StageState.WAITING
                )
                built_stages.append(d.StageRun(
                    attempt.attempt_id, stage_id, 1, spec.role, inv_key, initial_state, spec,
                ))
        for src_att in reused_source_attempts:
            reused_refs.extend(src_att.artifact_refs)
            reused_evidence_refs.extend(src_att.evidence_refs)
        reused_measured_stages = [s for s in built_stages if s.state == d.StageState.REUSED and s.metrics]
        if reused_measured_stages:
            primary_ref = f"contract:{contract.eval_contract_id}"
            has_primary_score = any(
                s.role == "score" and s.spec is not None and s.spec.evaluator_ref == primary_ref
                for s in built_stages
            )
            reused_primary_score = any(
                s.role == "score" and s.spec is not None and s.spec.evaluator_ref == primary_ref and s.metrics
                for s in reused_measured_stages
            )
            reused_any_score = any(s.role == "score" and s.metrics for s in reused_measured_stages)
            merged_reused_metrics: dict[str, object] = {}
            for s in reused_measured_stages:
                if s.role != "score":
                    merged_reused_metrics.update(s.metrics)
            for s in reused_measured_stages:
                if s.role == "score" and (s.spec is None or s.spec.evaluator_ref != primary_ref):
                    merged_reused_metrics.update(s.metrics)
            for s in reused_measured_stages:
                if s.role == "score" and s.spec is not None and s.spec.evaluator_ref == primary_ref:
                    merged_reused_metrics.update(s.metrics)
            inherited_validity = d.MeasurementValidity.UNVERIFIED_SELF_REPORTED
            if reused_primary_score or (reused_any_score and not has_primary_score):
                best_src_validity = d.MeasurementValidity.VALID_OBSERVED
                for src_att in reused_source_attempts:
                    src_exp = experiments_in_study.get(src_att.experiment_id)
                    if (
                        src_att.measurement_validity == d.MeasurementValidity.VALID_PROTECTED
                        and src_exp is not None
                        and src_exp.eval_contract == contract
                    ):
                        best_src_validity = d.MeasurementValidity.VALID_PROTECTED
                        break
                inherited_validity = best_src_validity
            attempt = replace(
                attempt,
                metrics=merged_reused_metrics,
                measurement_validity=inherited_validity,
            )
        if reused_refs or reused_evidence_refs:
            attempt = replace(
                attempt,
                artifact_refs=tuple(dict.fromkeys((*attempt.artifact_refs, *reused_refs))),
                evidence_refs=tuple(dict.fromkeys((*attempt.evidence_refs, *reused_evidence_refs))),
            )
        stages = tuple(built_stages)
        gates, blocker = self._blocking_gates(snapshot, study, revision, attempt, stages)
        if blocker:
            event = self._event(
                key, access, time, study, "admission_held",
                {"guard_id": blocker, "attempt_id": attempt.attempt_id},
            )
            return (
                refuse_admission(blocker, blocker, "A blocking blade requires current accepted evidence"),
                (event,),
                d.AuthorityChanges(obligations=gates),
                tuple(self._outbox(key, study, "obligation_available", ob.obligation_id) for ob in gates),
            )
        return self._admit_experiment(
            study, experiment, attempt, card, stages, order, access, time, key,
            snapshot=snapshot, revision=revision,
        )

    def _admit_protected(
        self, request: cmd.SubmitExperiment | cmd.SubmitEval | cmd.SubmitAdopt, snapshot: d.AuthoritySnapshot,
        study: d.Study, contract: d.EvalContract, access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
    ) -> _WriteResult:
        """Register public input metadata. The vault owns all execution under embargo."""
        refusal = refuse_admission("protected_release", contract.release_id, "Current protected admission is required")
        if not isinstance(request, (cmd.SubmitExperiment, cmd.SubmitEval)):
            raise refusal
        payload = request.payload
        admission = payload.protected_admission
        if (admission is None or self._verify_protected is None or snapshot.reconciliation_required
            or snapshot.store_incarnation_id != time.store_incarnation_id
            or contract.inferential_tier == d.InferentialTier.EXPLORATORY or not contract.protected_release_digest):
            raise refusal
        binding = admission.binding
        if (not binding.lockbox_ticket or not binding.slot_id or binding != d.ProtectedBinding(
            study.namespace_id, study.study_id, study.protocol_rev, time.store_incarnation_id,
            payload.attempt_id, d.content_digest(contract), contract.protected_release_digest,
            d.content_digest(replace(payload, protected_admission=None)), binding.slot_id,
            binding.lockbox_ticket, contract.inferential_tier, binding.prediction_digest,
            required_check_ids=contract.required_check_ids,
            primary_check_ids=contract.primary_check_ids,
            ordered_arm_sequence=contract.ordered_arm_sequence,
        ) or not self._verify_protected(admission)):
            raise refusal
        if (
            len(payload.stages) != 1
            or payload.stages[0].role != "score"
            or payload.stages[0].argv or payload.stages[0].needs or payload.stages[0].argv_overrides
            or payload.stages[0].evaluator_ref != f"contract:{contract.eval_contract_id}"
            or payload.stages[0].inputs.get("predictions") != f"artifact:{binding.prediction_digest}"
            or len(binding.prediction_digest) != 64 or set(binding.prediction_digest) - set("0123456789abcdef")
            or payload.stages[0].resources.accelerator_count
            or payload.estimated_device_hours or payload.estimated_usd
        ):
            raise refusal
        if isinstance(request, cmd.SubmitEval):
            experiment, _ = self._evaluation_design(request, snapshot, study, contract, access)
        else:
            if not isinstance(payload, cmd.ExperimentPayload):
                raise refusal
            self._parents(snapshot, study, payload.parent_attempt_ids, child=payload.attempt_id)
            if payload.inferential_tier != binding.tier or payload.card_id:
                raise refusal
            experiment = d.Experiment(
                payload.experiment_id, study.study_id, payload.arm_name, contract, study.protocol_rev,
                control_exp_id=payload.control_exp_id, intervention=payload.intervention,
                contrast=payload.contrast, scope_key=payload.scope_key, wave_id=payload.wave_id,
            )
        if any(
            row.experiment_id == experiment.experiment_id
            or (row.protected_binding and (
                row.protected_binding.lockbox_ticket == binding.lockbox_ticket
                or row.protected_binding.attempt_id == binding.attempt_id
                or (row.protected_binding.release_digest, row.protected_binding.slot_id)
                == (binding.release_digest, binding.slot_id)
            ))
            for row in snapshot.experiments
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Protected admission identity is already registered")
        if experiment.control_exp_id is not None and not any(
            row.experiment_id == experiment.control_exp_id and row.study_id == study.study_id
            and row.eval_contract == contract and row.protected_binding is not None
            for row in snapshot.experiments
        ):
            raise refusal
        experiment = replace(experiment, inferential_tier=binding.tier, protected_binding=binding)
        body = {"experiment_id": experiment.experiment_id, "binding": binding}
        if isinstance(payload, cmd.ExperimentPayload) and payload.parent_attempt_ids:
            body["parent_attempt_ids"] = payload.parent_attempt_ids
        elif isinstance(payload, cmd.EvalPayload):
            body["parent_attempt_ids"] = (payload.parent_attempt_id,)
        event = self._event(key, access, time, study, "protected_registered", body)
        study = replace(study, unresolved_disclosures=(*study.unresolved_disclosures, binding.attempt_id))
        return body, (event,), d.AuthorityChanges(studies=(study,), experiments=(experiment,)), ()

    def _disclose(
        self, receipt: d.ProtectedDisclosure, snapshot: d.AuthoritySnapshot, study: d.Study,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
    ) -> _WriteResult:
        if access.role != "owner" or not access.session_id:
            raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Protected disclosure requires an authenticated owner")
        binding = receipt.binding
        experiment = next((row for row in snapshot.experiments
                           if row.study_id == study.study_id and row.protected_binding == binding), None)
        if (experiment is None or self._verify_protected is None
            or binding.store_incarnation_id != time.store_incarnation_id or snapshot.reconciliation_required
            or not self._verify_protected(receipt)):
            raise refuse_admission("protected_disclosure", study.study_id, "A current signed disclosure is required")
        body = {"attempt_id": binding.attempt_id, "artifact": receipt.artifact}
        if experiment.disclosed_artifact is not None:
            if experiment.disclosed_artifact != receipt.artifact:
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "The protected result was already disclosed")
            return body, (), d.AuthorityChanges(), ()
        self._verified_artifacts((receipt.artifact,), access, preverified=preverified)
        event = self._event(key, access, time, study, "protected_disclosed", {
            **body, "fact_ref": receipt.artifact.sha256, "settled_target": binding.attempt_id,
        })
        updated = replace(experiment, disclosed_artifact=receipt.artifact)
        study = replace(study, unresolved_disclosures=tuple(
            target for target in study.unresolved_disclosures if target != binding.attempt_id
        ))
        changes = d.AuthorityChanges(studies=(study,), experiments=(updated,))
        facts = {**snapshot.study_fact_refs,
                 study.study_id: (*snapshot.study_fact_refs.get(study.study_id, ()), receipt.artifact.sha256)}
        snapshot = replace(snapshot, study_fact_refs=facts)
        changes, terminal = self._settle_study(snapshot, changes, study, key, access, time)
        return body, (event, *terminal), changes, ()

    def protected_registered(self, binding: d.ProtectedBinding, access: d.AccessContext) -> bool:
        """Pull current vault registration without treating a restored registration as live."""
        self._require(access, "protected:verify")
        if binding.namespace_id != access.namespace_id:
            return False
        snapshot = self.authority.snapshot(d.AuthorityQuery(access.namespace_id, binding.study_id), access)
        return (
            not snapshot.reconciliation_required and binding.store_incarnation_id == snapshot.store_incarnation_id
            and any(row.protected_binding == binding for row in snapshot.experiments)
        )

    def _evaluation_design(
        self, request: cmd.SubmitEval, snapshot: d.AuthoritySnapshot, study: d.Study,
        contract: d.EvalContract, access: d.AccessContext,
    ) -> tuple[d.Experiment, d.Attempt]:
        """Bind an evaluation to verified frozen artifacts and its parent's design."""
        payload = request.payload
        parent = next(
            (row for row in snapshot.attempts
             if row.attempt_id == payload.parent_attempt_id and row.study_id == study.study_id),
            None,
        )
        if parent is None or parent.state not in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED} or (
            not parent.artifact_refs
        ):
            raise refuse_admission(
                "frozen_predictions", payload.parent_attempt_id, "A settled parent with frozen artifacts is required",
            )
        self._verified_artifacts(parent.artifact_refs, access)
        previous = next((row for row in snapshot.experiments if row.experiment_id == parent.experiment_id), None)
        if previous is None:
            raise refuse_admission(
                "parent_experiment", payload.parent_attempt_id, "The parent experiment is unavailable",
            )
        experiment_id = payload.experiment_id or previous.experiment_id
        attempt_no = 1
        control = None
        if experiment_id == previous.experiment_id:
            if previous.eval_contract != contract:
                raise refuse_admission(
                    "pinned_eval_contract", experiment_id,
                    "A different evaluation contract requires a new experiment ID",
                )
            attempt_no = 1 + max(row.attempt_no for row in snapshot.attempts if row.experiment_id == experiment_id)
            control = previous.control_exp_id
        roles = {stage.role for stage in payload.stages}
        if "score" not in roles or roles - {"score", "postprocess"}:
            raise ProtocolError(
                E.INVALID_REQUEST, "An evaluation requires a score stage and allows only scoring and postprocessing",
            )
        experiment = d.Experiment(
            experiment_id, study.study_id, previous.arm_name, contract, study.protocol_rev,
            control_exp_id=control, intervention=previous.intervention, contrast=previous.contrast,
            scope_key=previous.scope_key,
        )
        attempt = d.Attempt(
            payload.attempt_id, experiment_id, study.study_id, attempt_no, study.protocol_rev,
            parent.source_digest, parent.applied_config_digest, attempt_kind=request.kind,
            parent_attempt_id=parent.attempt_id, parent_attempt_ids=(parent.attempt_id,), seed=parent.seed,
        )
        return experiment, attempt

    @staticmethod
    def _new_experiment_design(
        request: cmd.SubmitExperiment | cmd.SubmitAdopt, snapshot: d.AuthoritySnapshot, study: d.Study,
        contract: d.EvalContract,
    ) -> tuple[d.Experiment, d.Attempt, d.Card | None]:
        """Resolve the card and design metadata for a fresh experiment or adoption."""
        card = None
        seed = None
        payload = request.payload
        experiment = d.Experiment(
            payload.experiment_id, study.study_id, payload.arm_name, contract, study.protocol_rev,
            control_exp_id=payload.control_exp_id,
        )
        if payload.card_id:
            card = next((
                row for row in snapshot.cards if row.card_id == payload.card_id
                and row.study_id == study.study_id and row.state == d.CardState.PREPARED
            ), None)
            if card is None or card.plan.get("parked"):
                raise refuse_admission(
                    "prepared_card", payload.card_id, "Admission requires the referenced prepared card",
                )
            experiment = replace(experiment, card_id=card.card_id)
        parents = payload.parent_attempt_ids
        if card is not None:
            inherited = KernelService._parents(
                snapshot, study, card.depends_on.parent_attempt_ids,
                singular=card.depends_on.parent_attempt_id, child=payload.attempt_id,
            )
            if parents and parents != inherited:
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Attempt parents differ from the frozen card")
            parents = inherited
        parents = KernelService._parents(snapshot, study, parents, child=payload.attempt_id)
        provenance = {}
        skills = ()
        attempt_no = 1
        if isinstance(request, cmd.SubmitExperiment):
            if payload.inferential_tier != d.InferentialTier.EXPLORATORY:
                raise refuse_admission(
                    "protected_release", contract.release_id,
                    "Confirmatory work requires the protected release workflow",
                )
            retry_source = None
            if payload.retry_of_attempt_id:
                retry_source = next(
                    (row for row in snapshot.attempts
                     if row.attempt_id == payload.retry_of_attempt_id and row.study_id == study.study_id),
                    None,
                )
                if retry_source is None:
                    retry_source = next(
                        (row for row in snapshot.attempts if row.attempt_id == payload.retry_of_attempt_id),
                        None,
                    )
                if retry_source is None:
                    raise refuse_admission(
                        "retry_source", payload.retry_of_attempt_id, "Original attempt is unavailable in this study",
                    )
                previous_exp = next(
                    (row for row in snapshot.experiments if row.experiment_id == retry_source.experiment_id), None,
                )
                if previous_exp is None:
                    raise refuse_admission(
                        "retry_source", payload.retry_of_attempt_id, "Original experiment is unavailable",
                    )
                if retry_source.study_id == study.study_id and payload.experiment_id == previous_exp.experiment_id:
                    if previous_exp.eval_contract != contract:
                        raise refuse_admission(
                            "pinned_eval_contract", previous_exp.experiment_id,
                            "Retrying on the same experiment requires the same evaluation contract",
                        )
                    attempt_no = 1 + max(
                        row.attempt_no for row in snapshot.attempts if row.experiment_id == previous_exp.experiment_id
                    )
                    experiment = replace(
                        experiment,
                        control_exp_id=payload.control_exp_id or previous_exp.control_exp_id,
                        wave_id=payload.wave_id or previous_exp.wave_id,
                    )
                if not parents and retry_source.study_id == study.study_id:
                    parents = (retry_source.attempt_id,)
            experiment = replace(
                experiment, intervention=payload.intervention, contrast=payload.contrast,
                scope_key=payload.scope_key, wave_id=payload.wave_id or experiment.wave_id,
            )
            seed = payload.seed
            provenance = payload.git_provenance
            skills = payload.project_skill_index
            if (set(provenance) - {"git_head_sha", "git_branch", "git_dirty"}
                    or len(d.canonical_json(provenance)) > 2048):
                raise ProtocolError(E.INVALID_REQUEST, "Invalid diagnostic Git provenance")
            if len(skills) > 1024 or len(d.canonical_json(skills)) > 262144:
                raise ProtocolError(E.INVALID_REQUEST, "Invalid project skill index size")
            for item in skills:
                identifier = item.get("id")
                digest = item.get("sha256")
                if (set(item) != {"id", "sha256"} or not isinstance(identifier, str)
                        or not identifier.startswith("project/") or len(identifier) > 104
                        or not isinstance(digest, str) or len(digest) != 64
                        or set(digest) - set("0123456789abcdef")):
                    raise ProtocolError(E.INVALID_REQUEST, "Invalid project skill index entry")
        prov_level = (
            d.ExecutionProvenance.STAGED_VERIFIED
            if isinstance(request, cmd.SubmitExperiment) and payload.source_ref is not None
            else d.ExecutionProvenance.WRAPPED_OBSERVED
        )
        attempt = d.Attempt(
            payload.attempt_id, experiment.experiment_id, study.study_id, attempt_no, study.protocol_rev,
            payload.source_digest, payload.applied_config_digest, attempt_kind=request.kind, seed=seed,
            provenance_level=prov_level,
            source_ref=payload.source_ref if isinstance(request, cmd.SubmitExperiment) else None,
            parent_attempt_id=parents[0] if len(parents) == 1 else None, parent_attempt_ids=parents,
            git_provenance=provenance, project_skill_index=skills, plan=card.plan if card else {},
        )
        return experiment, attempt, card

    @staticmethod
    def _validate_experiment_identity(
        snapshot: d.AuthoritySnapshot, experiment: d.Experiment, attempt: d.Attempt,
    ) -> None:
        """Fence new IDs and require a comparable control in the same study."""
        if attempt.attempt_no == 1 and any(
            row.experiment_id == experiment.experiment_id for row in snapshot.experiments
        ):
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Experiment ID is already in use")
        control = experiment.control_exp_id
        if control is not None and not any(
            row.experiment_id == control and row.study_id == experiment.study_id
            and row.eval_contract == experiment.eval_contract for row in snapshot.experiments
        ):
            raise refuse_admission(
                "designated_control", control, "Control must use the same evaluation contract in this study",
            )

    def _adopt_experiment(
        self, payload: cmd.AdoptPayload, study: d.Study, experiment: d.Experiment, attempt: d.Attempt,
        access: d.AccessContext, time: d.AuthorityTime, key: d.CommandKey,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
        snapshot: d.AuthoritySnapshot | None = None,
        revision: d.ProtocolRevision | None = None,
    ) -> _WriteResult:
        """Record adopted artifacts without promoting self-reported metrics to measured evidence."""
        self._verified_artifacts(payload.artifacts, access, preverified=preverified)
        validity = (
            d.MeasurementValidity.UNVERIFIED_SELF_REPORTED if payload.self_reported_metrics
            else d.MeasurementValidity.NOT_MEASURED
        )
        process = {}
        if payload.observed_pid is not None:
            process = {"pid": payload.observed_pid, "started": payload.observed_process_start_time,
                       "boot_id": payload.observed_boot_id, "run_dir": payload.observed_run_dir}
            if (payload.wrapped or not payload.observed_boot_id or not payload.observed_run_dir
                or not payload.observed_process_start_time or payload.observed_pid < 1
                or (attempt.observed_process and attempt.observed_process != process)
                or (not attempt.observed_process and not payload.observe_only)):
                raise ProtocolError(E.INVALID_REQUEST, "Process identity is incomplete or changed")
        if (payload.observe_only and (not process or payload.observed_exit_code is not None)
            or attempt.observed_process and not process or not _finite_float(payload.observed_device_hours)
            or payload.observed_device_hours < 0 or payload.observed_accelerator_count < 0):
            raise ProtocolError(E.INVALID_REQUEST, "Invalid process observation")
        if payload.wrapped and payload.observed_exit_code is None:
            raise ProtocolError(E.INVALID_REQUEST, "A wrapped terminal requires an observed exit code")
        failed = payload.observed_exit_code not in (0, None)
        attempt = replace(
            attempt, attempt_kind="adopted",
            state=(d.AttemptState.RUNNING if payload.observe_only else
                   d.AttemptState.UNKNOWN if process and payload.observed_exit_code is None else
                   d.AttemptState.FAILED if failed else d.AttemptState.SUCCEEDED),
            observed_process=process, observed_accelerator_count=payload.observed_accelerator_count,
            device_hours_spent=max(attempt.device_hours_spent, payload.observed_device_hours),
            progress=payload.progress,
            execution_outcome=(None if payload.observed_exit_code is None else
                               d.ExecutionOutcome.FAILED if failed else d.ExecutionOutcome.SUCCEEDED),
            measurement_validity=validity,
            provenance_level=(d.ExecutionProvenance.WRAPPED_OBSERVED if payload.wrapped
                              else d.ExecutionProvenance.UNMANAGED_ADOPTED),
            scientific_assessment=d.ScientificAssessment.EXPLORATORY_ONLY,
            metrics=payload.self_reported_metrics, artifact_refs=payload.artifacts,
        )
        if process and payload.observed_exit_code is None:
            body = {"observation_id": attempt.attempt_id, "observe_only": True, "attempt": attempt}
            event = self._event(key, access, time, study, "attempt_adoption_observed", body)
            admit_obs: tuple[d.Obligation, ...] = ()
            admit_outbox: tuple[d.OutboxItem, ...] = ()
            if snapshot is not None and payload.observe_only:
                admit_list: list[d.Obligation] = []
                outbox_list: list[d.OutboxItem] = []
                for rep_ob, is_new in self._maybe_upsert_report_publications(
                    snapshot, study, revision, reason="attempt_admitted",
                    now_utc=time.now, attempt=attempt, experiment=experiment,
                ):
                    admit_list.append(rep_ob)
                    if is_new:
                        outbox_list.append(self._outbox(key, study, "obligation_available", rep_ob.obligation_id))
                admit_obs = tuple(admit_list)
                admit_outbox = tuple(outbox_list)
            return (
                body,
                (event,),
                d.AuthorityChanges(experiments=(experiment,), attempts=(attempt,), obligations=admit_obs),
                admit_outbox,
            )
        fact_ref = (
            payload.artifacts[-1].sha256
            if (attempt.state in {d.AttemptState.SUCCEEDED, d.AttemptState.FAILED} and payload.artifacts)
            else None
        )
        if fact_ref:
            attempt = replace(attempt, evidence_refs=tuple(dict.fromkeys((*attempt.evidence_refs, fact_ref))))
        event_body: dict[str, object] = {"attempt": attempt}
        if fact_ref:
            event_body["fact_ref"] = fact_ref
        event = self._event(key, access, time, study, "attempt_adopted", event_body)
        settle_obs: tuple[d.Obligation, ...] = ()
        extra_outbox: tuple[d.OutboxItem, ...] = ()
        if snapshot is not None and attempt.state in self._rules.state_machine.TERMINAL_ATTEMPTS:
            settle_list: list[d.Obligation] = []
            extra_out_list: list[d.OutboxItem] = []
            for rep_ob, is_new in self._maybe_upsert_report_publications(
                snapshot, study, revision, reason="attempt_settled",
                now_utc=time.now, attempt=attempt, experiment=experiment,
            ):
                settle_list.append(rep_ob)
                if is_new:
                    extra_out_list.append(self._outbox(key, study, "obligation_available", rep_ob.obligation_id))
            settle_obs = tuple(settle_list)
            extra_outbox = tuple(extra_out_list)
        return (
            {"attempt": attempt},
            (event,),
            d.AuthorityChanges(experiments=(experiment,), attempts=(attempt,), obligations=settle_obs),
            (self._outbox(key, study, "project_knowledge", attempt.attempt_id), *extra_outbox),
        )

    def _validate_pipeline(
        self, stages: tuple[d.StageSpec, ...], study: d.Study, revision: d.ProtocolRevision, contract: d.EvalContract,
    ) -> tuple[str, ...]:
        """Validate stage order, protected scoring, and enforceable resource requests."""
        order = self._rules.state_machine.stage_order(stages)
        allowed_score_refs = {f"contract:{c.eval_contract_id}": c for c in revision.eval_contracts}
        allowed_score_refs.setdefault(f"contract:{contract.eval_contract_id}", contract)
        primary_score_ref = f"contract:{contract.eval_contract_id}"
        for stage in stages:
            if stage.argv_overrides:
                if (stage.role == "score" or not isinstance(stage.argv_overrides, Mapping)
                        or len(d.canonical_json(stage.argv_overrides)) > 8192):
                    raise ProtocolError(E.INVALID_REQUEST, "Invalid stage overrides")
                for flag, value in stage.argv_overrides.items():
                    if not flag.startswith("--"):
                        raise ProtocolError(E.INVALID_REQUEST, "Override must match the frozen argument vector")
                    matches = [i for i, arg in enumerate(stage.argv) if arg.partition("=")[0] == flag]
                    if value in {"false", "null"}:
                        if matches:
                            raise ProtocolError(E.INVALID_REQUEST, "Removed override flag is still present in argv")
                        continue
                    if len(matches) != 1:
                        raise ProtocolError(E.INVALID_REQUEST, "Override must match the frozen argument vector")
                    idx = matches[0]
                    pair_ok = stage.argv[idx:idx + 2] == (flag, value)
                    eq_ok = stage.argv[idx] == f"{flag}={value}"
                    bool_switch_ok = (
                        value == "true"
                        and stage.argv[idx] == flag
                        and (idx + 1 == len(stage.argv) or stage.argv[idx + 1].startswith("-"))
                    )
                    if not (pair_ok or eq_ok or bool_switch_ok):
                        raise ProtocolError(E.INVALID_REQUEST, "Override must match the frozen argument vector")
            if not stage.valid_environment():
                raise ProtocolError(E.INVALID_REQUEST, "Invalid or reserved stage environment")
            resource = stage.resources
            if min(
                resource.cpu_cores, resource.ram_mib, resource.accelerator_count, resource.accelerator_memory_mib,
            ) < 0:
                raise ProtocolError(E.INVALID_REQUEST, "Stage resource requests must be nonnegative")
            if stage.cache not in {"hermetic", "declared", "disabled"} or (
                stage.timeout_s is not None and (not _finite_float(stage.timeout_s) or stage.timeout_s <= 0)
            ):
                raise ProtocolError(E.INVALID_REQUEST, "Stage cache policy or deadline is invalid")
            if type(stage.priority_boost) is not int or not -10000 <= stage.priority_boost <= 10000:
                raise ProtocolError(E.INVALID_REQUEST, "Stage priority_boost must be an integer in [-10000, 10000]")
            if stage.role == "score":
                if stage.evaluator_ref not in allowed_score_refs or stage.argv:
                    raise refuse_admission(
                        "protected_scorer", contract.eval_contract_id,
                        "Score stages must bind an authority-owned evaluation contract in the active revision",
                    )
            elif not stage.argv:
                raise ProtocolError(E.INVALID_REQUEST, "Non-score stages require an argument vector")
            self._probe_isolation(study, revision, resource)
        if revision.scientific_policy != d.ScientificPolicy.EXPLORATORY and not any(
            stage.role == "score" and stage.evaluator_ref == primary_score_ref for stage in stages
        ):
            raise refuse_admission(
                "required_score", contract.eval_contract_id, "This protocol requires a protected score stage",
            )
        return order

    def _reserve_experiment_budget(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision, attempt: d.Attempt,
        payload: cmd.ExperimentPayload | cmd.EvalPayload,
    ) -> d.Attempt:
        """Account for observed spend and live reservations before reserving this attempt."""
        if any(
            not _finite_float(value) or value < 0 for value in (payload.estimated_device_hours, payload.estimated_usd)
        ):
            raise ProtocolError(E.INVALID_REQUEST, "Estimated costs must be finite nonnegative numbers")
        attempts = tuple(row for row in snapshot.attempts if row.study_id == study.study_id)
        live = [row for row in attempts
                if row.pending_cost_invocations or row.state not in self._rules.state_machine.TERMINAL_ATTEMPTS]
        budget = replace(
            revision.budget, device_hours_spent=sum(row.device_hours_spent for row in attempts),
            usd_spent=sum(row.usd_spent for row in attempts),
            device_hours_reserved=sum(max(0, row.estimated_device_hours - row.device_hours_spent) for row in live),
            usd_reserved=sum(max(0, row.estimated_usd - row.usd_spent) for row in live),
        )
        device_hours = payload.estimated_device_hours
        if budget.device_hours_cap is not None:
            if any(row.pending_cost_invocations and row.estimated_device_hours <= row.device_hours_spent
                   for row in live):
                raise refuse_admission("device_budget", study.study_id, "Unbounded recovery costs require settlement")
            reused_stage_ids = set(getattr(payload, "reuse_stages", ()) or ())
            accelerated = tuple(
                stage for stage in payload.stages
                if stage.resources.accelerator_count and stage.stage_id not in reused_stage_ids
            )
            if any(stage.timeout_s is None for stage in accelerated):
                raise refuse_admission("device_budget", study.study_id, "A capped accelerator stage needs a deadline")
            device_hours = max(device_hours, sum(stage.resources.accelerator_count * stage.timeout_s / 3600
                                                 for stage in accelerated))
        self._rules.policy.reserve_budget(budget, device_hours, payload.estimated_usd, study.study_id)
        return replace(attempt, estimated_device_hours=device_hours, estimated_usd=payload.estimated_usd)

    def _admit_experiment(
        self, study: d.Study, experiment: d.Experiment, attempt: d.Attempt, card: d.Card | None,
        stages: tuple[d.StageRun, ...], order: tuple[str, ...], access: d.AccessContext, time: d.AuthorityTime,
        key: d.CommandKey, *, snapshot: d.AuthoritySnapshot | None = None,
        revision: d.ProtocolRevision | None = None,
    ) -> _WriteResult:
        """Commit the frozen entities and placement intent for ready stages."""
        attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.READY)
        admitted = (self._rules.state_machine.transition_card(card, d.CardState.ADMITTED),) if card else ()
        event = self._event(
            key, access, time, study, "attempt.snapshot_frozen",
            {"attempt": attempt, "experiment": experiment.experiment_id, "stage_order": order,
             "eval_contract_id": experiment.eval_contract.eval_contract_id},
        )
        outbox = tuple(
            self._outbox(
                key, study, "place_stage", stage.invocation_key, attempt_id=attempt.attempt_id,
                stage_id=stage.stage_id, protocol_rev=attempt.protocol_rev,
            )
            for stage in stages if stage.state == d.StageState.READY and not attempt.plan.get("parked")
        )
        admit_obs: tuple[d.Obligation, ...] = ()
        if snapshot is not None:
            admit_list_exp: list[d.Obligation] = []
            for rep_ob, is_new in self._maybe_upsert_report_publications(
                snapshot, study, revision, reason="attempt_admitted",
                now_utc=time.now, attempt=attempt, experiment=experiment,
            ):
                admit_list_exp.append(rep_ob)
                if is_new:
                    outbox = (*outbox, self._outbox(key, study, "obligation_available", rep_ob.obligation_id))
            admit_obs = tuple(admit_list_exp)
        return {"attempt": attempt, "stages": stages}, (event,), d.AuthorityChanges(
            cards=admitted, experiments=(experiment,) if attempt.attempt_no == 1 else (),
            attempts=(attempt,), stages=stages, obligations=admit_obs,
        ), outbox

    def _blocking_gates(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision, attempt: d.Attempt,
        stages: tuple[d.StageRun, ...],
    ) -> tuple[tuple[d.Obligation, ...], str | None]:
        if self.blades is None:
            return (), None
        new_obligations = {}
        blocking = []
        prior = {row.obligation_id: row for row in snapshot.obligations}
        for stage in stages:
            context = {
                "estimated_device_hours": attempt.estimated_device_hours, "estimated_usd": attempt.estimated_usd,
                "accelerator_count": stage.spec.resources.accelerator_count,
                "isolation_tier": revision.isolation_minimum.value,
                "inferential_tier": attempt.inferential_tier.value, "provenance_level": attempt.provenance_level.value,
                "attempt_kind": attempt.attempt_kind, "domain": study.domain_id, "preset": study.preset_id,
                "is_lockbox": False, "stage_role": stage.role,
            }
            trigger = d.Trigger(
                "attempt.snapshot_frozen", study.namespace_id, study.study_id, attempt.attempt_id, context,
            )
            for manifest in self.blades.match(trigger, d.PolicySnapshot(revision)):
                if "accelerator_lease_grant" not in manifest.blocks or not self._rules.policy.is_blocking(
                    manifest.enforcement, context,
                ):
                    continue
                digest = d.content_digest((revision.protocol_rev, attempt, stage.spec, manifest.manifest_digest))
                obligation_id = f"gate:{digest}"
                old = prior.get(obligation_id)
                if old and old.state == d.ObligationState.SATISFIED:
                    continue
                blocking.append(obligation_id)
                if old is None:
                    envelope = d.TaskEnvelope(obligation_id, digest, revision.protocol_rev,
                                              manifest.manifest.get("output_schema_ref", manifest.manifest_digest),
                                              {"stage_id": stage.stage_id, "blade_id": manifest.blade_id,
                                               "blade_version": manifest.version,
                                               "manifest_digest": manifest.manifest_digest,
                                               "required_check_ids": manifest.manifest.get(
                                                   "required_check_ids", (),
                                               ),
                                               "project_skill_index": attempt.project_skill_index,
                                               "inferential_tier": attempt.inferential_tier.value,
                                               "source_ref": d.to_wire(attempt.source_ref),
                                               "source_digest": attempt.source_digest,
                                               "applied_config_digest": attempt.applied_config_digest,
                                               "stage_policy_digest": (stage.spec.checkpoint.get("policy_digest")
                                                                       if stage.spec else None),
                                               "attempt_id": attempt.attempt_id})
                    new_obligations[obligation_id] = d.Obligation(
                        obligation_id, study.namespace_id, study.study_id, "blade_verdict", envelope,
                        acceptance=d.AcceptanceMode.BLADE_RECEIPT, blocks_transition="accelerator_lease_grant",
                    )
        return tuple(new_obligations.values()), min(blocking, default=None)

    def ack(self, request: cmd.AckCommand, access: d.AccessContext) -> d.CommandReceipt:
        self._require(access, "ack", "drive", *(cap for cap in access.capabilities if cap.startswith("ack:")))
        post_commit_pub: tuple[d.Study, d.Obligation, d.AcceptanceReceipt] | None = None

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            nonlocal post_commit_pub
            post_commit_pub = None
            ob = next((row for row in snapshot.obligations if row.obligation_id == request.obligation_id), None)
            if ob is None:
                raise ProtocolError(E.INVALID_REQUEST, "Obligation is unavailable")
            self._require(access, "ack", f"ack:{ob.kind}")
            self._rules.leases.require_claim(ob, request.claim_rev, access, time)
            if ob.envelope != request.envelope:
                raise ProtocolError(
                    E.PROTOCOL_REV_CONFLICT, "The acknowledgement does not bind the frozen task envelope",
                )
            study = self._study(snapshot, ob.study_id) if ob.study_id is not None else None
            if ob.state == d.ObligationState.CLAIMED:
                ob = self._rules.state_machine.transition_obligation(ob, d.ObligationState.RUNNING)
            if request.status == "ok":
                if ob.acceptance == d.AcceptanceMode.HUMAN_APPROVAL and access.role != "owner":
                    raise ProtocolError(E.FORBIDDEN_CAPABILITY, "An authenticated owner must approve this obligation")
                validate = self._accept.get(ob.acceptance)
                if validate is None:
                    raise refuse_admission("acceptance_unavailable", ob.envelope.output_schema_ref,
                                           "The obligation has no configured acceptance verifier")
                receipt = validate(ob, request.payload)
                if (receipt.accepted and ob.envelope.output_schema_ref == "looplab.gate_receipt/v1"
                        and ob.acceptance != d.AcceptanceMode.SCHEMA_READBACK):
                    schema_verifier = self._accept.get(d.AcceptanceMode.SCHEMA_READBACK)
                    if schema_verifier is None:
                        raise refuse_admission(
                            "gate_schema", ob.obligation_id, "A gate schema verifier is required",
                        )
                    checked = schema_verifier(ob, request.payload)
                    if not checked.accepted:
                        receipt = checked
                target = self._acceptance_target(receipt)
            elif request.status == "partial":
                receipt = d.AcceptanceReceipt(False, retryable=True, reason="Partial acknowledgement")
                target = d.ObligationState.RETRY_WAIT
            else:
                receipt = d.AcceptanceReceipt(False, reason="Worker reported failure")
                target = d.ObligationState.FAILED
            extra_events: tuple[d.AuthorityEvent, ...] = ()
            delivery_ref: str | None = ob.delivery_ref
            if (
                ob.kind == "report_publication"
                and receipt.accepted
                and target == d.ObligationState.SATISFIED
            ):
                rcpt_payload = dict(receipt.payload)
                pub_at = rcpt_payload.get("published_at_utc")
                if not isinstance(pub_at, str) or not pub_at.strip():
                    pub_at = time.now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                    rcpt_payload["published_at_utc"] = pub_at
                target_ref = str(
                    rcpt_payload.get("target_ref")
                    or ob.envelope.context.get("target_ref")
                    or ""
                )
                version_str = str(rcpt_payload.get("version") or "")
                connector_id = str(
                    rcpt_payload.get("connector_id")
                    or ob.envelope.context.get("connector_id")
                    or "external"
                )
                covered = list(
                    rcpt_payload.get("covered_attempt_ids")
                    or ob.envelope.context.get("pending_attempt_ids")
                    or ()
                )
                rcpt_payload["target_ref"] = target_ref
                rcpt_payload["version"] = version_str
                rcpt_payload["connector_id"] = connector_id
                rcpt_payload["covered_attempt_ids"] = covered
                rcpt_payload["validator_passed"] = True
                receipt = replace(receipt, payload=rcpt_payload)
                delivery_ref = d.content_digest((
                    "report_publication",
                    study.study_id if study is not None else "",
                    ob.obligation_id,
                    target_ref,
                    version_str,
                    pub_at,
                ))
            ob = self._rules.state_machine.transition_obligation(replace(ob, receipt=receipt), target)
            if delivery_ref is not None and ob.delivery_ref != delivery_ref:
                ob = replace(ob, delivery_ref=delivery_ref)
            if (
                study is not None
                and ob.kind == "report_publication"
                and ob.state == d.ObligationState.SATISFIED
                and receipt.accepted
            ):
                rcpt_p = receipt.payload
                extra_events = (self._event(
                    key, access, time, study, "report.published",
                    {
                        "obligation_id": ob.obligation_id,
                        "study_id": study.study_id,
                        "target_ref": rcpt_p.get("target_ref"),
                        "connector_id": rcpt_p.get("connector_id"),
                        "version": rcpt_p.get("version"),
                        "published_at_utc": rcpt_p.get("published_at_utc"),
                        "covered_attempt_ids": rcpt_p.get("covered_attempt_ids", ()),
                        "validator_passed": True,
                        "evidence_ref": rcpt_p.get("evidence_ref") or receipt.evidence_ref,
                        "validation_report_ref": rcpt_p.get("validation_report_ref"),
                        "delivery_ref": ob.delivery_ref,
                        "fact_ref": receipt.evidence_ref,
                    },
                    discriminator=ob.obligation_id,
                ),)
                post_commit_pub = (study, ob, receipt)
            event = self._event(key, access, time, study, "obligation_acknowledged", {"obligation": ob})
            changes = d.AuthorityChanges(obligations=(ob,))
            events, outbox = (event, *extra_events), ()
            if study and receipt.accepted and ob.kind == "paired_comparison":
                changes, findings = self._accept_comparison(snapshot, study, ob, changes, key, access, time)
                events += findings
            if study is not None:
                emitted_facts = tuple(
                    fact for item in events if isinstance(fact := item.payload.get("fact_ref"), str) and fact
                )
                scoped_facts = (*snapshot.study_fact_refs.get(study.study_id, ()), *emitted_facts)
                scoped_snapshot = replace(
                    snapshot, study_fact_refs={**snapshot.study_fact_refs, study.study_id: scoped_facts},
                )
                changes, terminal = self._settle_study(scoped_snapshot, changes, study, key, access, time)
                events += terminal
                if receipt.accepted and ob.kind == "publish":
                    outbox = (self._outbox(key, study, "deliver_publication", ob.obligation_id),)
                elif receipt.accepted and ob.kind == "author_report_card":
                    draft = receipt.payload.get("publication_draft") or request.payload.get("publication_draft")
                    if isinstance(draft, Mapping):
                        draft_copy = dict(draft)
                        if not draft_copy.get("attachments"):
                            card_attachments = (
                                receipt.payload.get("attachments")
                                or (
                                    receipt.payload.get("target", {}).get("attachments")
                                    if isinstance(receipt.payload.get("target"), Mapping) else None
                                )
                                or request.payload.get("attachments")
                                or (
                                    request.payload.get("target", {}).get("attachments")
                                    if isinstance(request.payload.get("target"), Mapping) else None
                                )
                            )
                            if isinstance(card_attachments, (list, tuple)) and card_attachments:
                                draft_copy["attachments"] = [dict(row) for row in card_attachments if isinstance(row, Mapping)]
                        outbox = (self._outbox(key, study, "publish", ob.obligation_id, draft=draft_copy),)
            return {"obligation": ob}, events, changes, outbox

        committed = self._write("ack", request, access, request.obligation_id, apply)
        if (
            post_commit_pub is not None
            and self.record_external_publication is not None
            and not committed.replayed
            and committed.receipt is not None
            and committed.receipt.http_status < 400
        ):
            pub_study, pub_ob, pub_rcpt = post_commit_pub
            self.record_external_publication(pub_study, pub_ob, pub_rcpt)
        return committed.receipt

    @staticmethod
    def _acceptance_target(receipt: d.AcceptanceReceipt) -> d.ObligationState:
        if receipt.accepted and receipt.evidence_ref:
            return d.ObligationState.SATISFIED
        if receipt.accepted:
            raise ProtocolError(E.INVALID_REQUEST, "An acceptance pass requires an evidence reference")
        if receipt.needs_backfill:
            return d.ObligationState.NEEDS_BACKFILL
        return d.ObligationState.RETRY_WAIT if receipt.retryable else d.ObligationState.FAILED

    def _accept_comparison(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, ob: d.Obligation, changes: d.AuthorityChanges,
        key: d.CommandKey, access: d.AccessContext, time: d.AuthorityTime,
    ) -> tuple[d.AuthorityChanges, tuple[d.AuthorityEvent, ...]]:
        subject = ob.envelope.context["attempt_id"]
        attempt = next((row for row in snapshot.attempts if row.attempt_id == subject), None)
        if attempt is None:
            raise ProtocolError(E.INVALID_REQUEST, "The paired attempt is unavailable")
        experiment = next(row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id)
        try:
            verdict = d.ScientificAssessment(ob.receipt.payload["scientific_assessment"])
            implementation = d.ImplementationAssessment(ob.receipt.payload["implementation_assessment"])
        except (ValueError, KeyError):
            raise ProtocolError(E.INVALID_REQUEST, "Comparison receipt lacks an assessment") from None
        ref = ob.receipt.evidence_ref
        updated = replace(attempt, scientific_assessment=verdict, implementation_assessment=implementation,
                          evidence_refs=tuple(dict.fromkeys((*attempt.evidence_refs, ref))))
        guards = ()
        event_type = "comparison_committed"
        if implementation != d.ImplementationAssessment.CLEAN and (
            implementation != d.ImplementationAssessment.NOT_CHECKED
            or verdict in {d.ScientificAssessment.GO, d.ScientificAssessment.KILL}
        ):
            event_type = "REFUTED_DESIGN_INSTANCE"
            updated = replace(updated, scientific_assessment=d.ScientificAssessment.INCONCLUSIVE)
        elif verdict == d.ScientificAssessment.KILL and implementation == d.ImplementationAssessment.CLEAN:
            guards = (self._rules.policy.KillList.strike(
                snapshot.guards, study.namespace_id, study.domain_id, experiment.scope_key, experiment.fingerprint, ref,
            ),)
        event = self._event(key, access, time, study, event_type, {"attempt": updated, "fact_ref": ref})
        return replace(changes, attempts=(updated,), guards=guards), (event,)

    def _claimable(self, ob: d.Obligation, time: d.AuthorityTime) -> bool:
        if ob.state in {d.ObligationState.PENDING, d.ObligationState.RETRY_WAIT}:
            return True
        return ob.state in {d.ObligationState.CLAIMED, d.ObligationState.RUNNING} and not self._rules.leases.live_claim(
            ob.claim, time,
        )

    def _eligible(
        self, snapshot: d.AuthoritySnapshot, request: cmd.NextCommand, access: d.AccessContext,
        time: d.AuthorityTime,
    ) -> d.Obligation | None:
        priority = {"must": 0, "should": 1, "info": 2}
        return next(iter(sorted((
            row for row in snapshot.obligations
            if row.namespace_id == access.namespace_id
            and (request.study_id is None or row.study_id == request.study_id)
            and (request.target_obligation_id is None or row.obligation_id == request.target_obligation_id)
            and (not request.kinds or row.kind in request.kinds)
            and (access.role == "owner" or row.acceptance != d.AcceptanceMode.HUMAN_APPROVAL and (
                "claim" in access.capabilities or f"claim:{row.kind}" in access.capabilities
            ))
            and self._claimable(row, time)
        ), key=lambda row: (priority[row.priority_class], row.obligation_id))), None)

    def next(self, request: cmd.NextCommand, access: d.AccessContext) -> d.CommandReceipt | dict[str, object]:
        self._require(access, "claim", *(cap for cap in access.capabilities if cap.startswith("claim:")))
        if (request.renew_obligation_id is not None or request.claim_rev is not None) and (
            not request.claim or request.renew_obligation_id is None or request.claim_rev is None
        ):
            raise ProtocolError(
                E.INVALID_REQUEST, "Lease renewal requires claim=True, renew_obligation_id, and claim_rev",
            )
        if request.lease_ttl_s is not None and not request.claim:
            raise ProtocolError(E.INVALID_REQUEST, "A custom lease duration requires claim=True")
        if request.claim and not access.session_id:
            raise ProtocolError(E.UNAUTHENTICATED, "Claiming an obligation requires an authenticated session")
        if request.renew_obligation_id is not None:
            def renew(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
                ob = next(
                    (row for row in snapshot.obligations
                     if row.obligation_id == request.renew_obligation_id and row.namespace_id == access.namespace_id),
                    None,
                )
                if ob is None or (request.study_id is not None and ob.study_id != request.study_id):
                    raise ProtocolError(E.INVALID_REQUEST, "Obligation is unavailable")
                self._require(access, "claim", f"claim:{ob.kind}")
                if ob.state not in {d.ObligationState.CLAIMED, d.ObligationState.RUNNING}:
                    raise ProtocolError(E.STALE_CLAIM_REV, "Only an active obligation claim can be renewed")
                if request.claim_rev is None:
                    raise ProtocolError(E.STALE_CLAIM_REV, "Lease renewal requires a claim revision")
                token = self._rules.leases.renew_claim(
                    ob, request.claim_rev, access, time, ttl_s=request.lease_ttl_s,
                )
                ob = replace(ob, claim_rev=token.claim_rev, claim=token)
                study = self._study(snapshot, ob.study_id) if ob.study_id is not None else None
                event = self._event(key, access, time, study, "obligation_lease_renewed",
                                    {"obligation_id": ob.obligation_id, "claim_rev": ob.claim_rev})
                return {"obligation": ob, "claim": token}, (event,), d.AuthorityChanges(obligations=(ob,)), ()

            return self._write("next", request, access, request.renew_obligation_id, renew).receipt
        deadline = monotonic() + request.timeout_s
        query = d.AuthorityQuery(access.namespace_id, request.study_id)
        while True:
            if request.claim:
                def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
                    ob = self._eligible(snapshot, request, access, time)
                    if ob is None:
                        return {}, (), d.AuthorityChanges(), ()
                    token = self._rules.leases.issue_claim(ob, access, time, ttl_s=request.lease_ttl_s)
                    if ob.state != d.ObligationState.PENDING:
                        ob = self._rules.state_machine.transition_obligation(ob, d.ObligationState.PENDING)
                    ob = self._rules.state_machine.transition_obligation(
                        replace(ob, claim=token), d.ObligationState.CLAIMED,
                    )
                    study = self._study(snapshot, ob.study_id) if ob.study_id is not None else None
                    event = self._event(key, access, time, study, "obligation_claimed",
                                        {"obligation_id": ob.obligation_id, "claim_rev": ob.claim_rev})
                    return {"obligation": ob, "claim": token}, (event,), d.AuthorityChanges(obligations=(ob,)), ()

                committed = self._write("next", request, access, request.study_id or "queue", apply, claim=True)
                if committed.receipt is not None:
                    return committed.receipt
                cursor = committed.cursor
            else:
                snapshot = self.authority.snapshot(query, access)
                cursor = snapshot.cursor
                clock = getattr(self.authority, "authority_time", None)
                now = clock() if clock else d.AuthorityTime(self.authority.now, snapshot.store_incarnation_id)
                ob = self._eligible(snapshot, request, access, now)
                if ob is not None:
                    return {"obligation": ob, "cursor": cursor}
            remaining = deadline - monotonic()
            if remaining <= 0:
                return {"obligation": None, "cursor": cursor}
            self._wait_change(cursor, remaining, access)

    def _compact_gate_summary_for_meter(
        self, snapshot: d.AuthoritySnapshot, study_id: str | None,
    ) -> dict[str, object] | None:
        rep_mod = self._rules.policy
        if rep_mod is None:
            return None
        eval_fn = getattr(rep_mod, "evaluate_gate_spec", None)
        if not callable(eval_fn):
            return None
        if study_id is not None:
            study = next((row for row in snapshot.studies if row.study_id == study_id), None)
        elif snapshot.studies:
            active_states = {d.StageState.RUNNING, d.StageState.STARTING, d.StageState.GRANTED, d.StageState.READY}
            attempt_study = {row.attempt_id: row.study_id for row in snapshot.attempts}
            active_by_study: dict[str, int] = {}
            for st in snapshot.stages:
                if st.state in active_states:
                    sid_st = attempt_study.get(st.attempt_id)
                    if sid_st is not None:
                        active_by_study[sid_st] = active_by_study.get(sid_st, 0) + 1
            attempts_by_study: dict[str, int] = {}
            for att in snapshot.attempts:
                attempts_by_study[att.study_id] = attempts_by_study.get(att.study_id, 0) + 1
            study = max(
                enumerate(snapshot.studies),
                key=lambda pair: (
                    active_by_study.get(pair[1].study_id, 0),
                    1 if pair[1].state == d.StudyState.OPEN else 0,
                    attempts_by_study.get(pair[1].study_id, 0),
                    pair[0],
                ),
            )[1]
        else:
            return None
        if study is None:
            return None
        revision = next(
            (row for row in snapshot.revisions if (row.study_id, row.protocol_rev) == (study.study_id, study.protocol_rev)),
            None,
        )
        gate_spec: Mapping[str, object] | None = None
        if revision is not None and isinstance(revision.experiment_strategy, Mapping):
            raw_gs = revision.experiment_strategy.get("gate_spec")
            if isinstance(raw_gs, Mapping):
                gate_spec = raw_gs
        if gate_spec is None:
            loader = getattr(self, "_default_gate_spec_loader", None)
            if callable(loader):
                with suppress(Exception):
                    loaded_spec = loader()
                    if isinstance(loaded_spec, Mapping):
                        gate_spec = loaded_spec
        if gate_spec is None:
            return None
        measured = [
            att for att in snapshot.attempts
            if att.study_id == study.study_id
            and att.attempt_kind != "eval"
            and att.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
            and att.measurement_validity in {d.MeasurementValidity.VALID_OBSERVED, d.MeasurementValidity.VALID_PROTECTED}
            and att.metrics
        ]
        if not measured:
            return None
        target_att = max(measured, key=lambda row: (row.attempt_no, row.attempt_id))
        with suppress(Exception):
            ge = eval_fn(
                gate_spec,
                candidate_metrics=target_att.metrics,
                measurement_validity=target_att.measurement_validity.value,
            )
            if int(ge.get("checks_passed", 0)) + int(ge.get("checks_failed", 0)) <= 0:
                return None
            return {
                "gate_id": ge.get("gate_id"),
                "attempt_id": target_att.attempt_id,
                "status": ge.get("status"),
                "layer_a_passed": ge.get("layer_a_passed", 0),
                "layer_a_total": ge.get("layer_a_total", 0),
                "layer_b_passed": ge.get("layer_b_passed", 0),
                "layer_b_total": ge.get("layer_b_total", 0),
            }
        return None

    def status(self, request: cmd.StatusCommand, access: d.AccessContext) -> d.AuthoritySnapshot | dict[str, object]:
        self._require(access, "read")
        query = d.AuthorityQuery(access.namespace_id, request.study_id, cursor=request.cursor)
        snapshot = self.authority.snapshot(query, access)
        if request.cursor is not None and snapshot.cursor != request.cursor:
            raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "The requested snapshot cursor is no longer current")
        if request.study_id is not None:
            self._study(snapshot, request.study_id)
        rep_mod = self._rules.policy
        debt: dict[str, object] | None = None
        if rep_mod is not None:
            debt = rep_mod.compute_reporting_debt(
                snapshot,
                reporting_config=self._reporting_config,
                study_id=request.study_id,
                now_utc=self._authority_now(),
                external_publications=self._external_publications(access.namespace_id, request.study_id),
            )
            if (
                debt.get("has_debt")
                or debt.get("report_stale")
                or debt.get("last_published_at_utc") is not None
                or debt.get("max_silence_hours") is not None
                or bool(self._reporting_config)
            ):
                snapshot = replace(snapshot, reporting_debt=debt)
        if request.detail == "full":
            return snapshot
        compact_debt = (
            rep_mod.compact_reporting_debt_for_meter(debt)
            if (rep_mod is not None and debt is not None) else None
        )
        gate_summary = self._compact_gate_summary_for_meter(snapshot, request.study_id)
        return self._rules.meter.build_meter(
            snapshot, request.study_id, scope_key=request.scope_key,
            reporting_debt=compact_debt, gate_summary=gate_summary,
        )

    @staticmethod
    def _resolve_wait_targets(snapshot: d.AuthoritySnapshot, raw_targets: tuple[str, ...]) -> set[str]:
        known = (
            {row.study_id for row in snapshot.studies}
            | {row.attempt_id for row in snapshot.attempts}
            | {row.invocation_key for row in snapshot.stages}
            | {row.obligation_id for row in snapshot.obligations}
            | set(snapshot.settled_targets)
            | {row.protected_binding.attempt_id for row in snapshot.experiments if row.protected_binding is not None}
        )
        resolved: set[str] = set()
        for target in raw_targets:
            if target in known or len(target) < 8:
                resolved.add(target)
                continue
            matches = [
                row.attempt_id for row in snapshot.attempts
                if row.attempt_id.startswith(target) or row.attempt_id.removeprefix("observed-").startswith(target)
            ]
            stage_matches = [
                row.invocation_key for row in snapshot.stages
                if row.invocation_key.startswith(target) and row.invocation_key not in matches
            ]
            combined = [*matches, *stage_matches]
            if len(combined) > 1:
                raise ProtocolError(
                    E.INVALID_REQUEST, f"Ambiguous wait target prefix {target!r} matches {len(combined)} targets",
                )
            resolved.add(combined[0] if len(combined) == 1 else target)
        return resolved

    def wait(self, request: cmd.WaitCommand, access: d.AccessContext) -> dict[str, object]:
        self._require(access, "read")
        deadline = monotonic() + request.timeout_s
        machine = self._rules.state_machine
        stage_filter = set(request.on_stage)
        ignore_initial_settled = (
            not request.targets
            and request.study_id is not None
            and request.mode == "any"
            and request.after_cursor is None
        )
        baseline_settled: set[str] | None = None
        active_at_start: int | None = None
        def _stage_log_extras(st: d.StageRun) -> dict[str, object]:
            if st.state not in {d.StageState.FAILED, d.StageState.CRASHED}:
                return {}
            extras: dict[str, object] = {
                "exit_code": st.exit_code,
                "logs_cmd": f"ll logs {st.attempt_id} --stage {st.stage_id}",
            }
            read_tail = getattr(self.compute, "read_log_tail", None)
            if callable(read_tail):
                with suppress(Exception):
                    tail = read_tail(st.invocation_key, max_bytes=4096, max_lines=20)
                    if tail:
                        extras["log_tail"] = tail
            return extras

        def _collect_failed_stages(settled_keys: Sequence[str]) -> list[dict[str, object]]:
            failed_rows: list[dict[str, object]] = []
            seen_inv: set[str] = set()
            settled_set = set(settled_keys)
            for st in snapshot.stages:
                if st.state not in {d.StageState.FAILED, d.StageState.CRASHED}:
                    continue
                if st.invocation_key in settled_set or st.attempt_id in settled_set:
                    if st.invocation_key in seen_inv:
                        continue
                    seen_inv.add(st.invocation_key)
                    failed_rows.append({
                        "invocation_key": st.invocation_key,
                        "attempt_id": st.attempt_id,
                        "stage_id": st.stage_id,
                        "role": st.role,
                        "state": st.state.value,
                        **_stage_log_extras(st),
                    })
            return failed_rows

        while True:
            snapshot = self.authority.snapshot(d.AuthorityQuery(access.namespace_id), access)
            raw_targets = request.targets
            if not raw_targets and request.study_id is not None:
                study_attempts = [
                    row.attempt_id for row in snapshot.attempts
                    if row.study_id == request.study_id and row.state != d.AttemptState.SUPERSEDED
                ]
                raw_targets = tuple(study_attempts)
            resolved = self._resolve_wait_targets(snapshot, raw_targets)
            studies_by_id = {row.study_id: row for row in snapshot.studies}
            stages_by_inv = {row.invocation_key: row for row in snapshot.stages}
            if stage_filter:
                expanded: set[str] = set()
                for target in resolved:
                    if target in stages_by_inv:
                        expanded.add(target)
                        continue
                    if target in studies_by_id:
                        study_attempt_ids = {
                            row.attempt_id for row in snapshot.attempts
                            if row.study_id == target and row.state != d.AttemptState.SUPERSEDED
                        }
                        matched = [
                            row.invocation_key for row in snapshot.stages
                            if row.attempt_id in study_attempt_ids
                            and (row.stage_id in stage_filter or row.role in stage_filter)
                        ]
                        expanded.update(matched)
                    else:
                        matched = [
                            row.invocation_key for row in snapshot.stages
                            if row.attempt_id == target
                            and (row.stage_id in stage_filter or row.role in stage_filter)
                        ]
                        expanded.update(matched)
                targets = expanded
            else:
                targets = resolved
            visible = {row.study_id for row in snapshot.studies if row.state in machine.TERMINAL_STUDIES}
            visible.update(row.attempt_id for row in snapshot.attempts if row.state in machine.TERMINAL_ATTEMPTS)
            visible.update(row.invocation_key for row in snapshot.stages if row.state in machine.TERMINAL_STAGES)
            visible.update(
                row.obligation_id for row in snapshot.obligations if row.state in machine.TERMINAL_OBLIGATIONS
            )
            visible.update(snapshot.settled_targets)
            visible.update(row.protected_binding.attempt_id for row in snapshot.experiments
                           if row.protected_binding is not None and row.disclosed_artifact is not None)
            if ignore_initial_settled and baseline_settled is None:
                baseline_pending = targets - visible
                active_at_start = len(baseline_pending)
                if not baseline_pending:
                    settled = sorted(targets & visible)
                    response: dict[str, object] = {
                        "settled": settled,
                        "pending": [],
                        "active_at_start": 0,
                        "timed_out": False,
                        "mode": request.mode,
                        "cursor": snapshot.cursor,
                        "meter": self._rules.meter.build_meter(snapshot, request.study_id),
                    }
                    if stage_filter:
                        response["settled_stages"] = [
                            {
                                "invocation_key": key,
                                "attempt_id": stages_by_inv[key].attempt_id,
                                "stage_id": stages_by_inv[key].stage_id,
                                "role": stages_by_inv[key].role,
                                "state": stages_by_inv[key].state.value,
                                **_stage_log_extras(stages_by_inv[key]),
                            }
                            for key in settled if key in stages_by_inv
                        ]
                    failed_rows = _collect_failed_stages(settled)
                    if failed_rows:
                        response["failed_stages"] = failed_rows
                    return response
                baseline_settled = set(targets & visible)
            cursor_ok = request.after_cursor is None or snapshot.cursor.seq >= request.after_cursor.seq
            if baseline_settled is not None:
                settled = sorted((targets - baseline_settled) & visible)
                done = bool(settled) and cursor_ok
            else:
                settled = sorted(targets & visible)
                if request.mode == "any":
                    done = bool(settled) and cursor_ok
                else:
                    done = bool(targets) and len(settled) == len(targets) and cursor_ok
            remaining = deadline - monotonic()
            if done or remaining <= 0:
                response = {
                    "settled": settled,
                    "pending": sorted(targets - visible),
                    "timed_out": not done,
                    "mode": request.mode,
                    "cursor": snapshot.cursor,
                    "meter": self._rules.meter.build_meter(snapshot, request.study_id),
                }
                if active_at_start is not None:
                    response["active_at_start"] = active_at_start
                if stage_filter:
                    response["settled_stages"] = [
                        {
                            "invocation_key": key,
                            "attempt_id": stages_by_inv[key].attempt_id,
                            "stage_id": stages_by_inv[key].stage_id,
                            "role": stages_by_inv[key].role,
                            "state": stages_by_inv[key].state.value,
                            **_stage_log_extras(stages_by_inv[key]),
                        }
                        for key in settled if key in stages_by_inv
                    ]
                failed_rows = _collect_failed_stages(settled)
                if failed_rows:
                    response["failed_stages"] = failed_rows
                return response
            self._wait_change(snapshot.cursor, remaining, access)

    @staticmethod
    def _project(snapshot: d.AuthoritySnapshot, changes: d.AuthorityChanges) -> d.AuthoritySnapshot:
        identities = {
            "studies": lambda row: row.study_id, "attempts": lambda row: row.attempt_id,
            "stages": lambda row: row.invocation_key, "obligations": lambda row: row.obligation_id,
            "experiments": lambda row: row.experiment_id,
        }
        merged = {}
        for name, identity in identities.items():
            items = {identity(row): row for row in getattr(snapshot, name)}
            items.update((identity(row), row) for row in getattr(changes, name))
            merged[name] = tuple(items.values())
        return replace(snapshot, **merged)

    def _settle_study(
        self, snapshot: d.AuthoritySnapshot, changes: d.AuthorityChanges, study: d.Study,
        key: d.CommandKey, access: d.AccessContext, time: d.AuthorityTime,
    ) -> tuple[d.AuthorityChanges, tuple[d.AuthorityEvent, ...]]:
        if study.state not in {d.StudyState.DRAINING, d.StudyState.ABORTING}:
            return changes, ()
        abort = study.state == d.StudyState.ABORTING
        snapshot = replace(snapshot, fact_refs=snapshot.study_fact_refs.get(study.study_id, ()))
        blockers = self._rules.state_machine.completion_blockers(self._project(snapshot, changes), study, abort=abort)
        if blockers:
            return changes, ()
        target = d.StudyState.ABORTED if abort else d.StudyState.COMPLETED
        settled = self._rules.state_machine.transition_study(study, target, blockers=())
        event = self._event(key, access, time, settled, "run_finished", {"outcome": settled.state})
        return replace(changes, studies=(settled,)), (event,)

    def finish(self, request: cmd.FinishCommand, access: d.AccessContext) -> d.CommandReceipt:
        self._require(access, "drive")

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            study = self._study(snapshot, request.study_id)
            self._rules.leases.require_revision(study, request.protocol_rev)
            self._rules.leases.require_driver(study, self._driver(snapshot, study), access, time, request.driver_term)
            requested_refs = set(request.fact_refs)
            incomplete_refs = requested_refs - set(snapshot.fact_refs)
            if incomplete_refs:
                raise refuse_admission(
                    "finish_fact_refs", min(incomplete_refs), "Finish refers to unavailable evidence",
                )
            if request.force_reason and access.role != "owner":
                raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Only the owner can record a force reason")
            revision = self._protocol(snapshot, study)
            abort = request.intent == "abort"
            pending_verdicts = sorted(
                row.attempt_id
                for row in snapshot.attempts
                if row.study_id == study.study_id
                and row.attempt_kind != "eval"
                and row.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
                and row.scientific_assessment == d.ScientificAssessment.PENDING
            )
            if not abort and request.require_verdicts and pending_verdicts:
                raise refuse_admission(
                    "pending_verdicts",
                    pending_verdicts[0],
                    f"{len(pending_verdicts)} settled attempt(s) still have PENDING scientific_assessment: "
                    f"{', '.join(pending_verdicts[:5])}",
                )
            if not abort and any(row.study_id == study.study_id and row.state == d.AttemptState.READY
                                 and row.plan.get("parked") for row in snapshot.attempts):
                raise ProtocolError(E.INVALID_REQUEST, "Resume or supersede parked attempts before draining")
            target = d.StudyState.ABORTING if abort else d.StudyState.DRAINING
            begin = study.state != target
            events = ()
            if begin:
                study = self._rules.state_machine.transition_study(study, target)
                findings = tuple(
                    {"text": finding.text, "fact_refs": finding.fact_refs,
                     "exploratory": not finding.fact_refs or not set(finding.fact_refs) <= requested_refs}
                    for finding in request.findings
                )
                events = (self._event(
                    key, access, time, study, "run_abort" if abort else "run_finish",
                    {"summary": request.summary, "fact_refs": request.fact_refs, "findings": findings,
                     "force_reason": request.force_reason},
                ),)
            changes = d.AuthorityChanges(studies=(study,))
            outbox = ()
            extra_obligations: list[d.Obligation] = []
            if begin and abort:
                attempts, stages, outbox = self._abort(snapshot, study, key)
                changes = replace(changes, attempts=attempts, stages=stages)
            if abort or request.skip_report_obligations or bool(request.force_reason):
                for ob_row in snapshot.obligations:
                    if (
                        ob_row.study_id == study.study_id
                        and ob_row.kind == "report_publication"
                        and ob_row.state not in self._rules.state_machine.TERMINAL_OBLIGATIONS
                    ):
                        extra_obligations.append(
                            self._rules.state_machine.transition_obligation(ob_row, d.ObligationState.CANCELLED)
                        )
            if begin and not abort and revision.publishers:
                publications = []
                for target_id in dict.fromkeys(revision.publishers):
                    ob_id = "publish:" + d.content_digest((study.study_id, study.protocol_rev, target_id))
                    context = {"target": target_id, "summary": request.summary, "fact_refs": request.fact_refs}
                    if self.publication_preview:
                        context.update(self.publication_preview(study, target_id))
                        if revision.publication_barrier and not context.get("action_id"):
                            raise refuse_admission("publication", study.study_id,
                                                   "Queue one post-run draft per required publisher before finish")
                    envelope = d.TaskEnvelope(ob_id, d.content_digest(context), study.protocol_rev,
                                              "looplab.human_approval/v1", context)
                    publications.append(d.Obligation(ob_id, study.namespace_id, study.study_id, "publish", envelope,
                                                     acceptance=d.AcceptanceMode.HUMAN_APPROVAL))
                extra_obligations.extend(publications)
            if extra_obligations:
                changes = replace(changes, obligations=tuple(extra_obligations))
            changes, terminal = self._settle_study(snapshot, changes, study, key, access, time)
            current = changes.studies[0]
            projected_after = self._project(snapshot, changes)
            blockers = () if terminal else self._rules.state_machine.completion_blockers(
                projected_after, study, abort=abort,
            )
            result_body: dict[str, object] = {"study": current, "blockers": blockers}
            finish_warnings: list[str] = []
            if not abort and pending_verdicts:
                result_body["pending_verdict_attempts"] = pending_verdicts
                finish_warnings.append(
                    f"{len(pending_verdicts)} settled attempt(s) still have PENDING scientific_assessment "
                    f"({', '.join(pending_verdicts[:5])}). Post-run SubmitVerdict remains open on COMPLETED studies."
                )
            blocking_rep_obs = [
                ob_row.obligation_id for ob_row in projected_after.obligations
                if ob_row.study_id == study.study_id
                and ob_row.kind == "report_publication"
                and ob_row.obligation_id in blockers
            ]
            if not abort and blocking_rep_obs:
                result_body["pending_report_obligations"] = blocking_rep_obs
                finish_warnings.append(
                    f"Study {study.study_id!r} entered DRAINING waiting for report_publication "
                    f"({', '.join(blocking_rep_obs)}). Run 'll report record --study {study.study_id} ...' "
                    f"to complete automatically, or 'll finish {study.study_id} --no-require-report' "
                    f"(or '--force-reason ...') to close immediately."
                )
            if finish_warnings:
                result_body["warnings"] = finish_warnings
            return result_body, events + terminal, changes, outbox

        return self._write("finish", request, access, request.study_id, apply).receipt

    def record_publication(
        self, subject: str, action: str, draft_digest: str, delivery: d.PublicationReceipt, access: d.AccessContext,
    ) -> None:
        """Only the trusted delivery consumer may attach verified readback to a human approval."""
        self._require(access, "outbox:deliver")

        def confirm(view: Any, time: d.AuthorityTime) -> d.CommitPlan:
            snapshot = view.get_snapshot(d.AuthorityQuery(access.namespace_id))
            ob = next((row for row in snapshot.obligations if row.obligation_id == subject), None)
            if (not ob or ob.kind != "publish" or ob.state != d.ObligationState.SATISFIED
                    or not ob.receipt or not ob.receipt.accepted or not ob.study_id
                    or ob.envelope.context.get("action_id") != action
                    or ob.envelope.context.get("draft_digest") != draft_digest
                    or delivery.target.namespace_id != access.namespace_id or not delivery.version
                    or delivery.digest != ob.envelope.context.get("content_sha256")):
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Delivery does not match approval")
            ref = d.content_digest((action, draft_digest, delivery))
            if ob.delivery_ref == ref:
                return d.CommitPlan()
            study = self._study(snapshot, ob.study_id)
            key = d.CommandKey(access.principal_id, subject, ref)
            changes = d.AuthorityChanges(obligations=(replace(ob, delivery_ref=ref),))
            changes, terminal = self._settle_study(snapshot, changes, study, key, access, time)
            event = self._event(key, access, time, study, "publication.confirmed",
                                {"obligation_id": subject, "action_id": action, "delivery": delivery})
            return d.CommitPlan(events=(event, *terminal), changes=changes)

        committed = self.authority.transact(d.LockScope(access.namespace_id, ("namespace",)), confirm)
        self._notify(access.namespace_id, committed.cursor)

    def _abort(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, key: d.CommandKey,
    ) -> tuple[tuple[d.Attempt, ...], tuple[d.StageRun, ...], tuple[d.OutboxItem, ...]]:
        attempts = {row.attempt_id: row for row in snapshot.attempts if row.study_id == study.study_id}
        updates, outbox, held = [], [], set()
        for stage in snapshot.stages:
            if stage.attempt_id not in attempts or stage.state in self._rules.state_machine.TERMINAL_STAGES:
                continue
            if stage.state in self._rules.leases.OCCUPIED_STAGES:
                held.add(stage.attempt_id)
                updates.append(replace(stage, cancel_requested=True))
                outbox.append(self._outbox(key, study, "cancel_stage", stage.invocation_key))
            else:
                updates.append(self._rules.state_machine.transition_stage(stage, d.StageState.CANCELLED))
        cancelled = tuple(
            self._rules.state_machine.transition_attempt(
                self._rules.state_machine.transition_attempt(row, d.AttemptState.EXITED)
                if row.state in {d.AttemptState.STARTING, d.AttemptState.RUNNING} else row,
                d.AttemptState.CANCELLED,
            ) for row in attempts.values()
            if row.attempt_id not in held and row.state not in self._rules.state_machine.TERMINAL_ATTEMPTS
            and row.state != d.AttemptState.UNKNOWN
        )
        return cancelled, tuple(updates), tuple(outbox)

    def _stage_context(
        self, snapshot: d.AuthoritySnapshot, invocation_key: str,
    ) -> tuple[d.Study, d.ProtocolRevision, d.Attempt, d.StageRun]:
        stage = next((row for row in snapshot.stages if row.invocation_key == invocation_key), None)
        attempt = next(
            (row for row in snapshot.attempts if stage is not None and row.attempt_id == stage.attempt_id), None,
        )
        if stage is None or attempt is None:
            raise ProtocolError(E.INVALID_REQUEST, "Stage invocation is unavailable")
        study = self._study(snapshot, attempt.study_id)
        revision = next((row for row in snapshot.revisions
                         if (row.study_id, row.protocol_rev) == (study.study_id, attempt.protocol_rev)), None)
        if revision is None:
            raise ProtocolError(E.EXECUTION_UNKNOWN, "The attempt's pinned revision is unavailable")
        return study, revision, attempt, stage

    def grant_stage(self, request: d.StagePlacement, access: d.AccessContext) -> d.CommandReceipt:
        """Commit a fenced launch intent before a consumer can launch a process."""
        self._require(access, "compute:place")

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            study, revision, attempt, stage = self._stage_context(snapshot, request.stage_key)
            if study.state not in {d.StudyState.OPEN, d.StudyState.DRAINING} and not (
                study.state == d.StudyState.COMPLETED and bool(attempt.plan.get("allow_completed_study"))
            ):
                raise refuse_admission("study_running", study.study_id, "The study is closed to stage grants")
            if snapshot.store_incarnation_id != time.store_incarnation_id or (
                request.store_incarnation_id != time.store_incarnation_id
            ):
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Placement belongs to a prior store incarnation")
            if attempt.plan.get("parked") or request.placement_rev != stage.placement_rev:
                raise ProtocolError(E.PROTOCOL_REV_CONFLICT, "Placement invalidated by a plan revision")
            if stage.state != d.StageState.READY or stage.spec is None:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "The invocation cannot receive a second launch grant")
            if request.reservation.plan.request != stage.spec.resources:
                raise refuse_admission(
                    "resource_request", stage.invocation_key, "Reservation does not match the frozen stage",
                )
            isolated = study.mode == "isolated" or revision.isolation_minimum != d.IsolationContour.L0 or (
                bool(revision.required_capabilities)
            )
            if isolated and (request.boundary.nonce != request.attestation.nonce or not request.boundary.nonce or
                             not self._rules.policy.qualifies_isolation(request.attestation, revision.isolation_minimum,
                                                             revision.required_capabilities)):
                raise ProtocolError(E.ISOLATION_UNENFORCEABLE, "The physical boundary lacks required attestation")
            health = d.StoreHealth(
                time.store_incarnation_id, reconciliation_required=snapshot.reconciliation_required,
            )
            previous = (d.ExecutionFence(health.store_incarnation_id, stage.placement_rev)
                        if stage.placement_rev else None)
            fence = self._rules.leases.issue_execution_fence(health, previous)
            stage = replace(
                stage, execution_fence=fence, reservation_ref=request.reservation.ref, boundary=request.boundary.ref,
                reserved_resource_ids=request.reservation.plan.resource_ids,
            )
            stage = self._rules.state_machine.transition_stage(stage, d.StageState.GRANTED)
            if attempt.state == d.AttemptState.READY:
                attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.STARTING)
            provenance = attempt.provenance_level
            if isolated and provenance != d.ExecutionProvenance.UNMANAGED_ADOPTED:
                provenance = d.ExecutionProvenance.ISOLATED_ATTESTED
            attempt = replace(
                attempt, isolation_attestation=request.attestation if isolated else attempt.isolation_attestation,
                provenance_level=provenance,
            )
            grant = d.ExecutionGrant(stage.invocation_key, d.content_digest(stage.spec), fence,
                                     request.reservation.ref, request.boundary.ref, stage.spec)
            event = self._event(key, access, time, replace(study, protocol_rev=attempt.protocol_rev),
                                "execution_intent", {"grant": grant})
            return {"grant": grant}, (event,), d.AuthorityChanges(attempts=(attempt,), stages=(stage,)), (
                self._outbox(key, study, "launch_stage", stage.invocation_key, grant=grant),
            )

        return self._write("grant_stage", request, access, request.stage_key, apply).receipt

    def observe_stage(self, request: d.StageUpdate, access: d.AccessContext) -> d.CommandReceipt:
        """Accept runner observations only through an authenticated, fenced consumer."""
        self._require(access, "compute:observe")
        observed = request.observation
        preverified = self._preverify_artifacts(request.evidence.artifact_refs, access)

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            study, revision, attempt, stage = self._stage_context(snapshot, observed.invocation_key)
            self._rules.leases.require_execution_fence(stage.execution_fence, observed.fence, time.store_incarnation_id)
            if observed.ref is not None and (
                observed.ref.invocation_key != observed.invocation_key
                or not observed.ref.native_id or not observed.ref.boot_id
            ):
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Runner identity does not bind this invocation")
            native = d.to_wire(observed.ref) if observed.ref else stage.native_handle
            if stage.native_handle and native != stage.native_handle:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Runner identity changed for the same invocation")
            if observed.state == d.StageState.RUNNING and not native:
                raise ProtocolError(E.EXECUTION_UNKNOWN, "Running observation requires a native execution identity")
            stage = replace(stage, native_handle=native,
                            output_manifest_ref=observed.output_manifest_ref or stage.output_manifest_ref)
            if observed.state in {d.StageState.STARTING, d.StageState.RUNNING} and stage.started_at_utc is None:
                stage = replace(stage, started_at_utc=time.now)
            terminal_states = {
                d.StageState.SUCCEEDED, d.StageState.FAILED, d.StageState.CANCELLED, d.StageState.CRASHED,
            }
            collecting = observed.state == d.StageState.EXITED and observed.exit_code == 0
            first_exit = (collecting or observed.state in terminal_states) and not stage.termination_confirmed
            if collecting or observed.state in terminal_states:
                self._rules.leases.require_release_proof(stage, observed.release_proof, time.store_incarnation_id)
                if (observed.state == d.StageState.SUCCEEDED and attempt.source_ref and stage.spec
                        and stage.spec.outputs and not observed.output_manifest_ref):
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "Managed stage requires verified outputs")
                if (collecting or observed.state == d.StageState.SUCCEEDED) and (
                    observed.exit_code != 0 or observed.release_proof.never_spawned or not native
                ):
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "Successful execution requires a confirmed zero exit")
                stage = replace(
                    stage, termination_confirmed=True,
                    exit_code=observed.exit_code if observed.exit_code is not None else stage.exit_code,
                    release_pending=stage.release_pending or first_exit and stage.reservation_ref is not None
                    and self.authority.capabilities().get("physical_release_confirmation", False),
                )
                if not collecting and observed.state != d.StageState.CRASHED and stage.state != d.StageState.EXITED:
                    stage = self._rules.state_machine.transition_stage(stage, d.StageState.EXITED)
            if observed.state == stage.state == d.StageState.RUNNING and observed.progress:
                stage = replace(stage, observation_rev=stage.observation_rev + 1)
            else:
                stage = self._rules.state_machine.transition_stage(stage, observed.state)
                stage = replace(stage, observation_rev=stage.observation_rev + 1)
            if stage.state in terminal_states and stage.finished_at_utc is None:
                stage = replace(stage, finished_at_utc=time.now)
            evidence = request.evidence
            self._validate_stage_evidence(evidence, stage, access, preverified=preverified)
            if evidence.metrics:
                stage = replace(stage, metrics=dict(evidence.metrics))
            if evidence.external_checkpoint:
                merged_ext = {**stage.external_checkpoint, **evidence.external_checkpoint}
                stage = replace(stage, external_checkpoint=merged_ext)
            if observed.progress:
                attempt = replace(attempt, progress={**attempt.progress, **observed.progress})
            changes, outbox = self._advance_attempt(
                snapshot, study, revision, attempt, stage, evidence, key, access=access, now_utc=time.now,
            )
            settled_attempt = changes.attempts[0]
            fact_ref = evidence.evidence_ref
            if (settled_attempt.state in {
                    d.AttemptState.SUCCEEDED, d.AttemptState.FAILED,
                    d.AttemptState.CRASHED, d.AttemptState.CANCELLED,
                }
                    and not settled_attempt.evidence_refs
                    and settled_attempt.inferential_tier == d.InferentialTier.EXPLORATORY):
                fallback_fact = (
                    stage.output_manifest_ref
                    or (settled_attempt.artifact_refs[-1].sha256 if settled_attempt.artifact_refs else None)
                    or (settled_attempt.source_ref.sha256 if settled_attempt.source_ref else None)
                    or (
                        f"stage-exit:{stage.invocation_key}"
                        if settled_attempt.state != d.AttemptState.SUCCEEDED else None
                    )
                )
                if fallback_fact:
                    settled_attempt = replace(settled_attempt, evidence_refs=(fallback_fact,))
                    changes = replace(changes, attempts=(settled_attempt,))
                    fact_ref = fact_ref or fallback_fact
            if collecting:
                exit_record = d.to_wire(replace(observed, state=d.StageState.SUCCEEDED))
                outbox += (self._outbox(key, study, "collect_outputs", stage.invocation_key, exit=exit_record),)
            if first_exit:
                outbox += (self._outbox(key, study, "release_stage", stage.invocation_key,
                                        reservation=stage.reservation_ref, proof=observed.release_proof),)
            event = self._event(key, access, time, study, "stage_observed",
                                {"stage": stage, "attempt": settled_attempt, "fact_ref": fact_ref})
            events = (event,)
            if settled_attempt.state in self._rules.state_machine.TERMINAL_ATTEMPTS:
                events += (self._event(key, access, time, study, "attempt.settled", {"attempt": settled_attempt}),)
            scoped_facts = snapshot.study_fact_refs.get(study.study_id, ())
            facts = scoped_facts if not fact_ref else (*scoped_facts, fact_ref)
            changes, terminal = self._settle_study(
                replace(snapshot, study_fact_refs={**snapshot.study_fact_refs, study.study_id: facts}),
                changes, study, key, access, time,
            )
            return {"attempt": settled_attempt, "stage": stage}, events + terminal, changes, outbox

        return self._write("observe_stage", request, access, observed.invocation_key, apply).receipt

    def record_stage_custody(self, request: d.StageCustodyUpdate, access: d.AccessContext) -> d.CommandReceipt:
        """Record a fenced physical release or a delivered cancellation independently of exit."""
        self._require(access, "compute:observe")

        def apply(snapshot: d.AuthoritySnapshot, time: d.AuthorityTime, key: d.CommandKey) -> _WriteResult:
            study, revision, _, stage = self._stage_context(snapshot, request.invocation_key)
            self._rules.leases.require_execution_fence(stage.execution_fence, request.fence, time.store_incarnation_id)
            if request.release is not None and request.cancellation is None:
                self._rules.leases.require_release_proof(stage, request.release, time.store_incarnation_id)
                if not stage.termination_confirmed:
                    raise ProtocolError(E.EXECUTION_UNKNOWN, "Release must follow confirmed termination")
                stage = replace(stage, release_pending=False)
                event_type = "stage.released"
            elif request.release is None and request.cancellation is not None and stage.cancel_requested and (
                request.cancellation.requested and request.cancellation.delivered
            ):
                stage = replace(stage, cancel_delivered=True)
                event_type = "stage.cancel_delivered"
            else:
                raise ProtocolError(E.INVALID_REQUEST, "Missing or inconsistent physical custody receipt")
            event = self._event(key, access, time, replace(study, protocol_rev=revision.protocol_rev),
                                event_type, {"stage": stage})
            scoped = replace(snapshot, fact_refs=snapshot.study_fact_refs.get(study.study_id, ()))
            changes, terminal = self._settle_study(
                scoped, d.AuthorityChanges(stages=(stage,)), study, key, access, time,
            )
            return {"stage": stage}, (event, *terminal), changes, ()

        return self._write("stage_custody", request, access, request.invocation_key, apply).receipt

    def _validate_stage_evidence(
        self, evidence: d.StageEvidence, stage: d.StageRun, access: d.AccessContext,
        *, preverified: Mapping[d.ArtifactRef, d.ArtifactVerification] | None = None,
    ) -> None:
        cost = (evidence.device_hours_spent, evidence.usd_spent)
        if any(not _finite_float(value) or value < 0 for value in cost):
            raise ProtocolError(E.INVALID_REQUEST, "Stage accounting requires finite nonnegative measurements")
        if stage.state not in self._rules.state_machine.TERMINAL_STAGES and evidence != d.StageEvidence():
            raise ProtocolError(E.INVALID_REQUEST, "Stage results require settled execution")
        if evidence.metrics or evidence.measurement_validity != d.MeasurementValidity.NOT_MEASURED:
            observed = evidence.measurement_validity in {
                d.MeasurementValidity.VALID_OBSERVED,
                d.MeasurementValidity.VALID_PROTECTED,
                d.MeasurementValidity.UNVERIFIED_SELF_REPORTED,
            }
            if (
                stage.state != d.StageState.SUCCEEDED
                or not evidence.evidence_ref or not evidence.metrics or not observed
            ):
                raise ProtocolError(
                    E.INVALID_REQUEST, "Measured results require a successful stage and attributed evidence",
                )
            if evidence.measurement_validity == d.MeasurementValidity.VALID_PROTECTED:
                if "compute:score" not in access.capabilities:
                    raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Protected evidence requires the scorer capability")
                if stage.spec is None or stage.role != "score" or not stage.spec.evaluator_ref:
                    raise ProtocolError(E.FORBIDDEN_CAPABILITY, "Protected measurement requires a bound score stage")
            if not all(map(_finite_float, evidence.metrics.values())):
                raise ProtocolError(E.INVALID_REQUEST, "Metrics must be finite numbers")
        self._verified_artifacts(evidence.artifact_refs, access, preverified=preverified)

    def _resolve_attempt_metrics(
        self, snapshot: d.AuthoritySnapshot, attempt: d.Attempt, stages: Mapping[str, d.StageRun],
        evidence: d.StageEvidence,
    ) -> tuple[d.JSONMap, d.MeasurementValidity, tuple[str, ...]]:
        validity_rank = {
            d.MeasurementValidity.NOT_MEASURED: 0,
            d.MeasurementValidity.UNVERIFIED_SELF_REPORTED: 1,
            d.MeasurementValidity.VALID_OBSERVED: 2,
            d.MeasurementValidity.VALID_PROTECTED: 3,
        }
        if not evidence.metrics or (
            attempt.measurement_validity == d.MeasurementValidity.VALID_PROTECTED
            and evidence.measurement_validity != d.MeasurementValidity.VALID_PROTECTED
        ):
            return attempt.metrics, attempt.measurement_validity, ()
        if evidence.measurement_validity == d.MeasurementValidity.VALID_PROTECTED:
            return evidence.metrics, evidence.measurement_validity, ()
        experiment = next((row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id), None)
        primary_ref = f"contract:{experiment.eval_contract.eval_contract_id}" if experiment is not None else None
        endpoint = experiment.eval_contract.endpoint if experiment is not None else None
        has_primary_score = bool(
            primary_ref and any(
                row.role == "score" and row.spec is not None and row.spec.evaluator_ref == primary_ref
                for row in stages.values()
            )
        )
        primary_score_succeeded = bool(
            primary_ref and any(
                row.role == "score"
                and row.spec is not None
                and row.spec.evaluator_ref == primary_ref
                and row.state in {d.StageState.SUCCEEDED, d.StageState.REUSED}
                and row.metrics
                for row in stages.values()
            )
        )
        # Monotonic validity lock: a subsequent self-reported stage (e.g. benchmark/postprocess)
        # must NEVER downgrade VALID_OBSERVED back to UNVERIFIED_SELF_REPORTED or overwrite score metrics.
        if (
            attempt.measurement_validity == d.MeasurementValidity.VALID_OBSERVED
            and (
                validity_rank.get(evidence.measurement_validity, 0)
                < validity_rank[d.MeasurementValidity.VALID_OBSERVED]
            )
        ):
            merged_safe: dict[str, object] = dict(evidence.metrics)
            merged_safe.update(attempt.metrics)
            for row in stages.values():
                if row.role == "score" and row.metrics and (not primary_ref or row.spec is None or row.spec.evaluator_ref != primary_ref):
                    merged_safe.update(row.metrics)
            for row in stages.values():
                if row.role == "score" and row.metrics and primary_ref and row.spec is not None and row.spec.evaluator_ref == primary_ref:
                    merged_safe.update(row.metrics)
            return merged_safe, d.MeasurementValidity.VALID_OBSERVED, ()
        if evidence.measurement_validity == d.MeasurementValidity.VALID_OBSERVED:
            if has_primary_score and not primary_score_succeeded:
                resolved_validity = (
                    attempt.measurement_validity
                    if attempt.measurement_validity != d.MeasurementValidity.NOT_MEASURED
                    else d.MeasurementValidity.UNVERIFIED_SELF_REPORTED
                )
            else:
                resolved_validity = d.MeasurementValidity.VALID_OBSERVED
        else:
            resolved_validity = (
                d.MeasurementValidity.VALID_OBSERVED
                if primary_score_succeeded
                else (
                    attempt.measurement_validity
                    if validity_rank.get(attempt.measurement_validity, 0) > validity_rank.get(evidence.measurement_validity, 0)
                    else evidence.measurement_validity
                )
            )
        measured = {sid: row for sid, row in stages.items() if row.metrics}
        if len(measured) <= 1:
            return evidence.metrics, resolved_validity, ()
        specs = tuple(row.spec for row in stages.values() if row.spec)
        if len(specs) == len(stages):
            topo_order = [sid for sid in self._rules.state_machine.stage_order(specs) if sid in measured]
        else:
            topo_order = sorted(measured)

        def _non_ancestors(subset: Sequence[d.StageRun]) -> list[d.StageRun]:
            ancestors: set[str] = set()
            for row in subset:
                stack = list(row.spec.needs) if row.spec else []
                while stack:
                    parent_id = stack.pop()
                    if parent_id in ancestors:
                        continue
                    ancestors.add(parent_id)
                    parent_row = stages.get(parent_id)
                    if parent_row is not None and parent_row.spec:
                        stack.extend(parent_row.spec.needs)
            return [row for row in subset if row.stage_id not in ancestors] or list(subset)

        ambiguous: tuple[str, ...] = ()
        endpoint_rows = (
            [
                stages[sid] for sid in topo_order
                if endpoint in stages[sid].metrics and _finite_float(stages[sid].metrics[endpoint])
            ]
            if endpoint else []
        )
        if endpoint_rows:
            leaves = _non_ancestors(endpoint_rows)
            score_leaves = [row for row in leaves if row.role == "score"]
            if score_leaves:
                primary_score_leaves = [
                    row for row in score_leaves
                    if primary_ref and row.spec is not None and row.spec.evaluator_ref == primary_ref
                ]
                leaves = primary_score_leaves or score_leaves
            else:
                eval_leaves = [row for row in leaves if row.role == "postprocess"]
                if eval_leaves:
                    leaves = eval_leaves
            if len(leaves) > 1:
                ambiguous = tuple(row.stage_id for row in leaves)
            primary = leaves[-1]
        else:
            all_leaves = _non_ancestors([stages[sid] for sid in topo_order])
            eval_leaves = [row for row in all_leaves if row.role in {"score", "postprocess"}]
            candidates = eval_leaves or all_leaves
            primary = candidates[-1]

        merged: dict[str, object] = {}
        for sid in topo_order:
            merged.update(stages[sid].metrics)
        for sid in topo_order:
            row = stages[sid]
            if row.role == "score" and row.metrics and (not primary_ref or row.spec is None or row.spec.evaluator_ref != primary_ref):
                merged.update(row.metrics)
        merged.update(primary.metrics)
        if resolved_validity == d.MeasurementValidity.VALID_OBSERVED:
            for sid in topo_order:
                row = stages[sid]
                if row.role == "score" and row.metrics and primary_ref and row.spec is not None and row.spec.evaluator_ref == primary_ref:
                    merged.update(row.metrics)
            if not primary_score_succeeded:
                for sid in topo_order:
                    row = stages[sid]
                    if row.role == "score" and row.metrics:
                        merged.update(row.metrics)
        return merged, resolved_validity, ambiguous

    def _advance_attempt(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision, attempt: d.Attempt,
        current: d.StageRun, evidence: d.StageEvidence, key: d.CommandKey, *,
        access: d.AccessContext | None = None, now_utc: datetime | None = None,
    ) -> tuple[d.AuthorityChanges, tuple[d.OutboxItem, ...]]:
        stages = {row.stage_id: row for row in snapshot.stages if row.attempt_id == attempt.attempt_id}
        stages[current.stage_id] = current
        updates, outbox, obligations = [current], (), ()
        passed = {d.StageState.SUCCEEDED, d.StageState.REUSED}
        failed_terminal = self._rules.state_machine.TERMINAL_STAGES - passed
        if study.state != d.StudyState.ABORTING:
            order = self._rules.state_machine.stage_order(tuple(row.spec for row in stages.values() if row.spec))
            for stage_id in order:
                stage = stages[stage_id]
                if stage.state != d.StageState.WAITING or stage.spec is None:
                    continue
                prereqs = tuple(stages[need] for need in stage.spec.needs)
                req_failed = any(
                    not (p.spec and p.spec.optional) and p.state in failed_terminal
                    for p in prereqs
                )
                all_satisfied = all(
                    (p.state in self._rules.state_machine.TERMINAL_STAGES)
                    if (p.spec and p.spec.optional) else (p.state in passed)
                    for p in prereqs
                )
                if req_failed:
                    skipped = self._rules.state_machine.transition_stage(stage, d.StageState.SKIPPED)
                    updates.append(skipped)
                    stages[stage.stage_id] = skipped
                elif all_satisfied:
                    ready = self._rules.state_machine.transition_stage(stage, d.StageState.READY)
                    updates.append(ready)
                    stages[stage.stage_id] = ready
                    outbox += (self._outbox(key, study, "place_stage", ready.invocation_key,
                                            attempt_id=attempt.attempt_id, stage_id=ready.stage_id),)
        states = {row.state for row in stages.values()}
        if d.StageState.UNKNOWN in states and attempt.state in {d.AttemptState.STARTING, d.AttemptState.RUNNING,
                                                               d.AttemptState.EXITED}:
            attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.UNKNOWN)
        elif d.StageState.UNKNOWN not in states and d.StageState.RUNNING in states and (
            attempt.state in {d.AttemptState.STARTING, d.AttemptState.UNKNOWN}
        ):
            attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.RUNNING)
        if evidence != d.StageEvidence():
            resolved_metrics, resolved_validity, ambiguous_stages = self._resolve_attempt_metrics(
                snapshot, attempt, stages, evidence,
            )
            refs = (*attempt.evidence_refs, evidence.evidence_ref) if evidence.evidence_ref else attempt.evidence_refs
            updated_plan = dict(attempt.plan)
            if ambiguous_stages:
                updated_plan["ambiguous_endpoint_stages"] = list(ambiguous_stages)
            else:
                updated_plan.pop("ambiguous_endpoint_stages", None)
            attempt = replace(
                attempt, metrics=resolved_metrics,
                measurement_validity=resolved_validity,
                artifact_refs=tuple(dict.fromkeys((*attempt.artifact_refs, *evidence.artifact_refs))),
                evidence_refs=tuple(dict.fromkeys(refs)),
                device_hours_spent=attempt.device_hours_spent + evidence.device_hours_spent,
                usd_spent=attempt.usd_spent + evidence.usd_spent,
                plan=updated_plan,
            )
        card_updates = ()
        unparked_attempts: list[d.Attempt] = []
        if states <= self._rules.state_machine.TERMINAL_STAGES:
            success = {d.StageState.SUCCEEDED, d.StageState.REUSED}
            required_stages = [row for row in stages.values() if not (row.spec and row.spec.optional)]
            check_states = {row.state for row in required_stages} if required_stages else states
            if attempt.state == d.AttemptState.UNKNOWN and d.StageState.CRASHED in check_states:
                attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.CRASHED)
            else:
                attempt = self._rules.state_machine.transition_attempt(attempt, d.AttemptState.EXITED)
                cancelled = (
                    study.state == d.StudyState.ABORTING
                    or d.StageState.CANCELLED in check_states
                    or attempt.plan.get("action") == "cancel"
                )
                target = d.AttemptState.SUCCEEDED if check_states <= success else (
                    d.AttemptState.CANCELLED if cancelled else d.AttemptState.FAILED
                )
                attempt = self._rules.state_machine.transition_attempt(attempt, target)
            experiment = next(row for row in snapshot.experiments if row.experiment_id == attempt.experiment_id)
            card_updates = tuple(
                self._rules.state_machine.transition_card(row, d.CardState.CONSUMED)
                for row in snapshot.cards if row.card_id == experiment.card_id and row.state == d.CardState.ADMITTED
            )
            obligations = self._comparison_obligations(snapshot, study, attempt)
            for rep_pub_ob, _ in self._maybe_upsert_report_publications(
                snapshot, study, revision, reason="attempt_settled",
                now_utc=now_utc or datetime.now(timezone.utc), attempt=attempt, experiment=experiment,
            ):
                obligations += (rep_pub_ob,)
            if (
                attempt.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
                and revision.experiment_strategy.get("auto_report_obligation") is True
            ):
                updated_attempts_snap = tuple(
                    attempt if row.attempt_id == attempt.attempt_id else row
                    for row in snapshot.attempts
                )
                updated_stages_by_inv = {row.invocation_key: row for row in snapshot.stages}
                for row in updates:
                    updated_stages_by_inv[row.invocation_key] = row
                effective_snap = replace(
                    snapshot,
                    attempts=updated_attempts_snap,
                    stages=tuple(updated_stages_by_inv.values()),
                )
                report_ob = self._make_report_obligation(effective_snap, study, attempt, experiment, access)
                if report_ob is not None:
                    obligations += (report_ob,)
            if (
                attempt.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
                and revision.experiment_strategy.get("execution_mode") == "auto_unpark"
                and revision.experiment_strategy.get("promote_if")
            ):
                control_metrics: Mapping[str, object] | None = None
                exp_by_id = {
                    row.experiment_id: row for row in snapshot.experiments
                    if row.study_id == study.study_id
                }
                att_by_id = {
                    row.attempt_id: row for row in snapshot.attempts
                    if row.study_id == study.study_id
                }
                effective_ctrl_id = experiment.control_exp_id
                if not effective_ctrl_id and attempt.attempt_kind == "eval" and attempt.parent_attempt_id:
                    parent_att = att_by_id.get(attempt.parent_attempt_id)
                    parent_exp = exp_by_id.get(parent_att.experiment_id) if parent_att is not None else None
                    if parent_exp is not None:
                        effective_ctrl_id = parent_exp.control_exp_id
                if effective_ctrl_id:
                    ctrl_parent_ids = {
                        row.attempt_id for row in snapshot.attempts
                        if row.study_id == study.study_id
                        and row.experiment_id == effective_ctrl_id
                        and row.attempt_kind != "eval"
                    }
                    ctrl_candidates = [
                        row for row in snapshot.attempts
                        if row.study_id == study.study_id
                        and row.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED}
                        and row.measurement_validity == attempt.measurement_validity
                        and exp_by_id.get(row.experiment_id) is not None
                        and exp_by_id[row.experiment_id].eval_contract == experiment.eval_contract
                        and (
                            row.experiment_id == effective_ctrl_id
                            or (row.attempt_kind == "eval" and row.parent_attempt_id in ctrl_parent_ids)
                        )
                    ]
                    if ctrl_candidates:
                        best_ctrl = max(ctrl_candidates, key=lambda r: (r.attempt_no, r.attempt_id))
                        control_metrics = best_ctrl.metrics
                ctx = self._rules.policy.build_strategy_candidate(
                    attempt_id=attempt.attempt_id,
                    eval_contract_id=experiment.eval_contract.eval_contract_id,
                    endpoint=experiment.eval_contract.endpoint,
                    direction=experiment.eval_contract.direction,
                    measurement_validity=attempt.measurement_validity.value,
                    metrics=attempt.metrics,
                    control_metrics=control_metrics,
                    verdict=attempt.scientific_assessment.value,
                    implementation_assessment=attempt.implementation_assessment.value,
                    state=attempt.state.value,
                    gpu_hours=attempt.device_hours_spent,
                )
                if self._rules.policy.evaluate_strategy_predicate(
                    str(revision.experiment_strategy["promote_if"]), ctx,
                ):
                    parent_matches = {attempt.attempt_id}
                    if attempt.attempt_kind == "eval" and attempt.parent_attempt_id:
                        parent_matches.add(attempt.parent_attempt_id)
                    for candidate in snapshot.attempts:
                        if (
                            candidate.study_id == study.study_id
                            and candidate.state == d.AttemptState.READY
                            and candidate.plan.get("parked")
                            and bool(parent_matches.intersection(candidate.parent_attempt_ids))
                        ):
                            resumed_plan = {**candidate.plan, "parked": False, "action": "resume",
                                            "reason": "Auto-unparked by strategy promote_if"}
                            unparked_attempts.append(replace(candidate, plan=resumed_plan))
                            for c_stage in snapshot.stages:
                                if c_stage.attempt_id == candidate.attempt_id and c_stage.state == d.StageState.READY:
                                    bumped = replace(c_stage, placement_rev=c_stage.placement_rev + 1)
                                    updates.append(bumped)
                                    outbox += (self._outbox(
                                        key, study, "place_stage", bumped.invocation_key,
                                        attempt_id=candidate.attempt_id, stage_id=bumped.stage_id,
                                        protocol_rev=candidate.protocol_rev, placement_rev=bumped.placement_rev,
                                    ),)
            outbox += tuple(self._outbox(key, study, "obligation_available", ob.obligation_id) for ob in obligations)
            outbox += (self._outbox(key, study, "project_knowledge", attempt.attempt_id),)
        elif current.state == d.StageState.RUNNING and study.state == d.StudyState.OPEN:
            obligations = self._prefetch(snapshot, study, revision, current)
            outbox += tuple(self._outbox(key, study, "obligation_available", ob.obligation_id) for ob in obligations)
        changes = d.AuthorityChanges(
            cards=card_updates, attempts=(attempt, *unparked_attempts), stages=tuple(updates), obligations=obligations,
        )
        return changes, outbox

    def _prefetch(
        self, snapshot: d.AuthoritySnapshot, study: d.Study, revision: d.ProtocolRevision, stage: d.StageRun,
    ) -> tuple[d.Obligation, ...]:
        attempts = [row for row in snapshot.attempts if row.study_id == study.study_id]
        live = [row for row in attempts
                if row.pending_cost_invocations or row.state not in self._rules.state_machine.TERMINAL_ATTEMPTS]
        if any(cap is not None and spent + reserved >= cap for cap, spent, reserved in (
            (
                revision.budget.device_hours_cap,
                sum(row.device_hours_spent for row in attempts),
                sum(max(0, row.estimated_device_hours - row.device_hours_spent) for row in live),
            ),
            (
                revision.budget.usd_cap,
                sum(row.usd_spent for row in attempts),
                sum(max(0, row.estimated_usd - row.usd_spent) for row in live),
            ),
        )):
            return ()
        prepared = sum(
            row.study_id == study.study_id and not row.plan.get("parked")
            and row.state in {d.CardState.PREPARING, d.CardState.PREPARED}
            for row in snapshot.cards
        )
        ongoing = sum(
            row.study_id == study.study_id and row.kind == "prepare_card"
            and row.state not in self._rules.state_machine.TERMINAL_OBLIGATIONS
            for row in snapshot.obligations
        )
        obligations = []
        for slot in range(max(0, revision.prefetch_depth - prepared - ongoing)):
            context = {"stage": stage.invocation_key, "slot": slot, "accelerators": 0}
            producer = next((row for row in attempts if row.attempt_id == stage.attempt_id), None)
            if producer and producer.project_skill_index:
                context["project_skill_index"] = producer.project_skill_index
            digest = d.content_digest((study.study_id, revision.protocol_rev, context))
            ob_id = f"prepare:{digest}"
            envelope = d.TaskEnvelope(ob_id, digest, revision.protocol_rev, "looplab.card/v1", context)
            obligations.append(d.Obligation(ob_id, study.namespace_id, study.study_id, "prepare_card", envelope))
        return tuple(obligations)

    @staticmethod
    def _comparison_obligations(
        snapshot: d.AuthoritySnapshot, study: d.Study, settled: d.Attempt,
    ) -> tuple[d.Obligation, ...]:
        def measured(row: d.Attempt) -> bool:
            return row.state in {d.AttemptState.SUCCEEDED, d.AttemptState.REUSED} and row.measurement_validity in {
                d.MeasurementValidity.VALID_PROTECTED, d.MeasurementValidity.VALID_OBSERVED,
            } and bool(row.evidence_refs)
        if not measured(settled):
            return ()
        experiments = {row.experiment_id: row for row in snapshot.experiments if row.study_id == study.study_id}
        attempts = [row for row in snapshot.attempts if row.study_id == study.study_id
                    and row.attempt_id != settled.attempt_id and measured(row)]
        by_experiment = {}
        for row in sorted(attempts, key=lambda row: (row.attempt_no, row.attempt_id)):
            by_experiment[row.experiment_id] = row
        design = experiments[settled.experiment_id]
        pairs = []
        if design.control_exp_id in by_experiment:
            pairs.append((settled, by_experiment[design.control_exp_id]))
        pairs.extend((row, settled) for row in attempts
                     if experiments[row.experiment_id].control_exp_id == settled.experiment_id)
        results = []
        for treatment, control in pairs:
            if treatment.measurement_validity != control.measurement_validity or (
                experiments[treatment.experiment_id].eval_contract != experiments[control.experiment_id].eval_contract
            ):
                continue
            context = {"attempt_id": treatment.attempt_id, "control_attempt_id": control.attempt_id,
                       "attempt_facts": treatment.evidence_refs, "control_facts": control.evidence_refs}
            digest = d.content_digest(context)
            ob_id = f"compare:{digest}"
            if any(row.obligation_id == ob_id for row in snapshot.obligations):
                continue
            envelope = d.TaskEnvelope(ob_id, digest, treatment.protocol_rev, "looplab.paired_comparison/v1", context)
            results.append(d.Obligation(ob_id, study.namespace_id, study.study_id, "paired_comparison", envelope,
                                        d.PriorityClass.MUST, acceptance=d.AcceptanceMode.KERNEL_RECOMPUTE))
        return tuple(results)
