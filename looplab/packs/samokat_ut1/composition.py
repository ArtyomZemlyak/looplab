"""Opt-in deployment composition and turnkey server assembly for selected Unified-OneRec studies."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
import json
import os
from pathlib import Path

from looplab.adapters.agents.exec_backend import BackendRegistry
from looplab.adapters.authority.sqlite_store import check_local_filesystem
from looplab.adapters.isolation.protected_vault import ProtectedSigner, ProtectedVault
from looplab.blades.registry import ACCELERATOR_GATE
from looplab.bootstrap import LocalRuntime, build_local_runtime
from looplab.packs.builtin_blades import apply_preset
from looplab.packs.trust.alpha_spending import AlphaSpendingLedger
from looplab.protocol import dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError, refuse_admission

from . import BLADE_GUARD, GUARD_ENFORCEMENT, Services, guard_verifier, register
from .open8 import public_only
from .ml_pipeline import ArtifactPinRegistry, UT1MLRunner, simulated_h200_inventory, validate_fit_outputs
from .reporting_governance import (
    PublicationBundleCoordinator, RegistryJournal, ReportInput, ReportRunner,
)
from .research_redteam import (
    ARCHIVE_SCHEMA, LITERATURE_OUTPUT_SCHEMA, ROLE_OUTPUT_SCHEMA, ReviewQueue, ReviewWorker, Role, literature_runner,
)


@dataclass
class UT1Runtime(LocalRuntime):
    """LocalRuntime enriched with cohesive Unified-OneRec runners, queues, pins, and registries."""

    ut1_studies: frozenset[str] = frozenset()
    ut1_pins: ArtifactPinRegistry | None = None
    ut1_ml: UT1MLRunner | None = None
    ut1_reviews: ReviewQueue | None = None
    ut1_review_worker: ReviewWorker | None = None
    ut1_registries: Mapping[str, RegistryJournal] | None = None
    ut1_bundles: PublicationBundleCoordinator | None = None
    ut1_vault: ProtectedVault | None = None
    ut1_alpha: AlphaSpendingLedger | None = None
    backup_dir: Path | None = None
    volatile_demo: bool = False

    def backup_journals(self, *, timeout_s: float = 60, keep_last: int = 5) -> Path:
        """Explicit snapshot for an operator or scheduler, outside the supervisor tick."""
        from looplab.adapters.authority.state_backup import backup_state_bundle

        if self.backup_dir is None:
            raise ValueError("Configure a journal backup destination")
        return backup_state_bundle(self.state_dir, self.backup_dir, timeout_s=timeout_s,
                                   keep_last=keep_last, volatile_demo=self.volatile_demo)


def _default_builtin_gate(
    obligation: d.Obligation, payload: d.JSONMap, *, runtime: LocalRuntime | None = None,
    runner: UT1MLRunner | None = None,
) -> d.AcceptanceReceipt:
    envelope = obligation.envelope
    context = envelope.context
    evidence = runner.read_cpu_evidence(envelope.input_digest) if runner else None
    if (not runtime or not evidence or not context.get("blade_version")
            or payload.get("input_digest") != envelope.input_digest
            or evidence.get("input_digest") != envelope.input_digest
            or not context.get("source_ref") or evidence.get("source_digest") != context["source_digest"]):
        return d.AcceptanceReceipt(False, retryable=True, reason="Missing frozen built-in guard inputs")
    selection = d.BladeSelection(context["blade_id"], context["blade_version"])
    manifest = runtime.blades.resolve(selection)
    if manifest.manifest_digest != context["manifest_digest"]:
        return d.AcceptanceReceipt(False, reason="Built-in guard revision changed")
    return runtime.blades.execute(manifest, replace(envelope, context={**evidence, **context}))


def _default_services(
    runtime: LocalRuntime, *,
    ml_runner: UT1MLRunner,
    review_queue: ReviewQueue,
    registries: Mapping[str, RegistryJournal],
    literature_fetch: Callable[[Mapping], bytes] | None = None,
    literature_decide: Callable[[Mapping, Mapping], str] | None = None,
    xhtml_validator: Callable[[bytes], Mapping] | None = None,
    report_routes: Mapping[str, str] | None = None,
) -> Services:
    def persist(body: bytes, namespace: str) -> d.ArtifactRef:
        if namespace != runtime.namespace_id:
            raise ProtocolError(ErrorCode.FORBIDDEN_CAPABILITY, "Artifact namespace mismatch")
        return runtime.artifacts.put(d.BlobPut(media_type="application/json"), (body,), runtime.owner).ref

    def freeze_review(envelope: d.TaskEnvelope) -> d.JSONMap:
        study_id = str(envelope.context["study_id"])
        explicit = envelope.context.get("inputs", {})
        inputs_map = explicit if isinstance(explicit, Mapping) else {}
        snap = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, study_id), runtime.owner)
        journal = registries.get(study_id)
        reg_head = journal.snapshot()[0] if journal is not None else "empty-registry"
        input_hashes = list(inputs_map.get("input_hashes") or [
            row.source_digest for row in snap.attempts if row.study_id == study_id
        ] or [f"protocol-rev-{envelope.protocol_rev}"])
        registry_heads = list(inputs_map.get("registry_heads") or [reg_head or "genesis-head"])
        evidence_refs = list(inputs_map.get("evidence_refs") or list(snap.study_fact_refs.get(study_id, ())) or [
            f"study:{study_id}:rev:{envelope.protocol_rev}",
        ])
        return {
            "input_hashes": input_hashes,
            "registry_heads": registry_heads,
            "evidence_refs": evidence_refs,
        }

    def read_candidates(envelope: d.TaskEnvelope) -> Sequence[Mapping]:
        raw_inputs = envelope.context.get("inputs", {})
        if isinstance(raw_inputs, Mapping) and isinstance(raw_inputs.get("candidates"), Sequence):
            return tuple(item for item in raw_inputs["candidates"] if isinstance(item, Mapping))
        return ()

    def active_kill_list(envelope: d.TaskEnvelope) -> Sequence[Mapping]:
        study_id = str(envelope.context.get("study_id", ""))
        items: list[Mapping] = []
        journal = registries.get(study_id)
        if journal is not None:
            _, projected = journal.snapshot()
            items.extend(
                entry for entry in projected["kill_list_registry"].values() if entry.get("state") == "ACTIVE"
            )
        snap = runtime.authority.snapshot(d.AuthorityQuery(runtime.namespace_id, study_id or None), runtime.owner)
        for guard in snap.guards:
            if guard.active and guard.guard_kind == "KILL_LIST_BAN":
                items.append({"id": guard.guard_id, "scope": guard.scope_key, "fingerprint": guard.fingerprint})
        return tuple(items)

    def fetch_material(source_row: Mapping) -> bytes:
        if literature_fetch is not None:
            return literature_fetch(source_row)
        inline = source_row.get("inline_material")
        if isinstance(inline, str):
            return inline.encode("utf-8")
        path = source_row.get("local_fixture_path")
        if isinstance(path, str) and path:
            return Path(path).read_bytes()
        raise ValueError("Configure literature_fetch or supply verified inline_material")

    def decide_overlap(candidate: Mapping, active_entry: Mapping) -> str:
        if literature_decide is not None:
            return literature_decide(candidate, active_entry)
        declared = candidate.get("mechanism_overlaps", ())
        if isinstance(declared, Sequence) and active_entry.get("id") in declared:
            return "overlap"
        if candidate.get("mechanism_key") and candidate.get("mechanism_key") == active_entry.get("mechanism_key"):
            return "overlap"
        verdict = candidate.get("default_overlap_decision", "distinct")
        return str(verdict)

    def validate_page(raw: bytes) -> Mapping:
        if xhtml_validator is not None:
            return xhtml_validator(raw)
        text = raw.decode("utf-8")
        valid = bool(text.strip()) and "<" in text and ">" in text
        return {"errors": 0 if valid else 1}

    def prepare_report(envelope: d.TaskEnvelope) -> ReportInput:
        raw_inputs = envelope.context.get("inputs", {})
        if not isinstance(raw_inputs, Mapping):
            raise ValueError("Reporting blade requires a JSON object in inputs")
        body = raw_inputs.get("content", "")
        if not isinstance(body, str) or not body.strip():
            raise ValueError("Reporting blade requires nonempty XHTML content")
        return ReportInput(
            space=str(raw_inputs["space"]),
            title=str(raw_inputs["title"]),
            kind=str(raw_inputs["kind"]),
            expected_parent_id=str(raw_inputs["expected_parent_id"]),
            parent_anchor=str(raw_inputs["parent_anchor"]),
            approved_anchor=str(raw_inputs["approved_anchor"]),
            content=body.encode("utf-8"),
            page_id=str(raw_inputs["page_id"]) if raw_inputs.get("page_id") is not None else None,
            base_version=str(raw_inputs["base_version"]) if raw_inputs.get("base_version") is not None else None,
        )

    report = ReportRunner(
        runtime.publications, prepare=prepare_report, store=persist,
        validate=validate_page, routes=report_routes,
    )
    literature = literature_runner(
        read_candidates, active=active_kill_list, fetch=fetch_material, decide=decide_overlap, store=persist,
    )
    redteam = review_queue.runner(freeze_review)
    return Services(ml_runner.read_cpu_evidence, redteam, literature, report)


def build_runtime(
    state_dir: Path, *, studies: frozenset[str],
    services: Services | Callable[[LocalRuntime], Services] | None = None,
    registries: Mapping[str, RegistryJournal] | None = None,
    open_evaluators: Mapping[str, tuple[str, ...]] | None = None,
    review_roles: Mapping[str, Role] | None = None,
    literature_fetch: Callable[[Mapping], bytes] | None = None,
    literature_decide: Callable[[Mapping, Mapping], str] | None = None,
    xhtml_validator: Callable[[bytes], Mapping] | None = None,
    report_routes: Mapping[str, str] | None = None,
    protected_signer: ProtectedSigner | None = None,
    alpha_family_id: str | None = None,
    backup_dir: Path | None = None,
    **runtime_options,
) -> UT1Runtime:
    """Select the pack on named studies, wire cohesive runners, and pin manifests before admission."""
    if protected_signer is not None and not alpha_family_id:
        raise ValueError("Protected scoring requires a statistical family")
    if not studies:
        raise ValueError("Select the studies on which to activate the pack")
    root = Path(state_dir).resolve()
    check_local_filesystem(root, volatile_demo=bool(runtime_options.get("volatile_demo", False)))
    pack_dir = root / "ut1_pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    if registries is None:
        resolved_registries = {
            study_id: RegistryJournal(pack_dir / f"registry-{study_id}.sqlite")
            for study_id in sorted(studies)
        }
    else:
        resolved_registries = dict(registries)
        if not resolved_registries.keys() <= studies:
            raise ValueError("Register research journals only for selected studies")
    preset = "heavy-gpu-ddp"
    selections = None
    verify_pack_guard = None

    def configure(registry, owner) -> Callable[[d.Study], tuple[d.FrozenManifest, ...]]:
        def resolve(study: d.Study) -> tuple[d.FrozenManifest, ...]:
            base = apply_preset(registry, study.preset_id, actor=owner)
            if study.study_id not in studies:
                return base
            if study.preset_id not in {preset, "classic-ml-fast"}:
                raise ProtocolError(
                    ErrorCode.INVALID_REQUEST, "Selected studies must use heavy-gpu-ddp or classic-ml-fast",
                )
            revision = d.ProtocolRevision(study.study_id, study.protocol_rev, "", "")
            if selections is None:
                raise RuntimeError("Pack registration is incomplete")
            policy = d.PolicySnapshot(revision)
            adjusted_base = tuple(
                registry.activate(
                    d.BladeSelection(row.blade_id, row.version), policy, owner, enforcement=GUARD_ENFORCEMENT,
                )
                if ACCELERATOR_GATE in row.blocks and row.enforcement == "blocking"
                else row
                for row in base
            )
            return (*adjusted_base, *(registry.activate(selection, policy, owner) for selection in selections))
        return resolve

    extra = dict(runtime_options.pop("accept", {}))
    builtin_verifier = extra.get(d.AcceptanceMode.BLADE_RECEIPT)
    inherited_admission = runtime_options.pop("validate_admission", None)
    if protected_signer is not None and "verify_protected" not in runtime_options:
        runtime_options["verify_protected"] = protected_signer.verify

    def validate_admission(study: d.Study, experiment: d.Experiment, stages: tuple[d.StageSpec, ...]) -> None:
        journal = resolved_registries.get(study.study_id)
        if study.study_id in studies:
            try:
                public_only((experiment.eval_contract.eval_contract_id, experiment.eval_contract.release_id))
                for stage in stages:
                    public_only((stage.argv, stage.argv_overrides, stage.env, stage.inputs, stage.outputs, stage.cwd))
                    if any(arg.partition("=")[0].replace("_", "-") == "--manifest-json" for arg in stage.argv):
                        raise ValueError("Use the generated Open-8 manifest for public evaluation")
            except ValueError as exc:
                raise refuse_admission("protected_release", experiment.eval_contract.release_id, str(exc)) from exc
        if journal is not None and any(stage.resources.accelerator_count for stage in stages):
            _, projected = journal.snapshot()
            for entry in projected["kill_list_registry"].values():
                if (entry["state"] == "ACTIVE" and entry["scope"] in {"global", experiment.scope_key}
                    and entry.get("fingerprint") == experiment.fingerprint):
                    raise refuse_admission(entry["id"], entry["evidence"][0], "The accepted registry holds this design")
        if inherited_admission is not None:
            inherited_admission(study, experiment, stages)

    def verify_guards(obligation: d.Obligation, payload: d.JSONMap) -> d.AcceptanceReceipt:
        if obligation.envelope.context.get("blade_id") == BLADE_GUARD:
            if verify_pack_guard is None:
                raise RuntimeError("Guard verifier is unavailable")
            return verify_pack_guard(obligation, payload)
        if builtin_verifier:
            return builtin_verifier(obligation, payload)
        return _default_builtin_gate(obligation, payload, runtime=base_runtime, runner=ml_runner)

    extra[d.AcceptanceMode.BLADE_RECEIPT] = verify_guards
    base_runtime = build_local_runtime(
        root, preset=preset, allocator_aging_s=0, configure_blades=configure,
        open_evaluators=open_evaluators, accept=extra, validate_admission=validate_admission, **runtime_options,
    )
    try:
        pins = ArtifactPinRegistry(pack_dir / "pins.sqlite")
        ml_runner = UT1MLRunner(pack_dir, pins)
        ml_runner.attach(base_runtime)
        base_runtime.supervisor._stage_files.validate_outputs = partial(
            validate_fit_outputs, runtime=base_runtime, runner=ml_runner,
        )
        review_queue = ReviewQueue(pack_dir / "reviews.sqlite")
        bundles = PublicationBundleCoordinator(
            pack_dir / "publication_bundles.sqlite", base_runtime.publications,
            base_runtime.artifacts, base_runtime.knowledge, base_runtime.owner,
        )
        base_runtime.register_schema("ut1-review-archive/v1", ARCHIVE_SCHEMA)
        base_runtime.register_schema("samokat-review/v2", ROLE_OUTPUT_SCHEMA)
        base_runtime.register_schema("samokat-literature/v2", LITERATURE_OUTPUT_SCHEMA)
        if services is None:
            configured = _default_services(
                base_runtime, ml_runner=ml_runner, review_queue=review_queue, registries=resolved_registries,
                literature_fetch=literature_fetch, literature_decide=literature_decide,
                xhtml_validator=xhtml_validator, report_routes=report_routes,
            )
        else:
            configured = services(base_runtime) if callable(services) else services
        verify_pack_guard = guard_verifier(configured, policy_for=ml_runner.guard_policy)
        redteam_cron = bool(
            runtime_options.get("agent_registry")
            or review_roles
            or os.getenv("LOOPLAB_UT1_REDTEAM_CRON", "").strip().lower() in {"1", "true", "yes"}
        )
        selections = register(
            base_runtime.blades, d.OwnerGrant(base_runtime.owner), services=configured,
            enable_redteam_cron=redteam_cron,
        )
        for study, journal in resolved_registries.items():
            journal.project(base_runtime.knowledge, base_runtime.owner, study=study)
        review_worker = ReviewWorker(base_runtime, review_queue, roles=review_roles)
        alpha_ledger: AlphaSpendingLedger | None = None
        vault: ProtectedVault | None = None
        if protected_signer is not None:
            vault_dir = pack_dir / "vault"
            vault_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if alpha_family_id:
                alpha_ledger = AlphaSpendingLedger(vault_dir / "alpha_ledger.sqlite", alpha_family_id)
            vault_path = vault_dir / "protected_vault.sqlite"
            vault = ProtectedVault(
                vault_path, protected_signer,
                registered=lambda bound: base_runtime.service.protected_registered(bound, base_runtime.owner),
                authorize=lambda actor, _action, bound: (
                    actor.role == "owner" and actor.namespace_id == bound.namespace_id and bool(actor.session_id)
                ),
                create=not vault_path.exists(),
                alpha_ledger=alpha_ledger,
            )
    except Exception:
        base_runtime.close()
        raise
    runtime = UT1Runtime(
        state_dir=base_runtime.state_dir,
        namespace_id=base_runtime.namespace_id,
        owner=base_runtime.owner,
        authority=base_runtime.authority,
        knowledge=base_runtime.knowledge,
        knowledge_sync=base_runtime.knowledge_sync,
        artifacts=base_runtime.artifacts,
        allocator=base_runtime.allocator,
        compute=base_runtime.compute,
        isolation=base_runtime.isolation,
        agent=base_runtime.agent,
        waves=base_runtime.waves,
        event_sink=base_runtime.event_sink,
        publications=base_runtime.publications,
        blades=base_runtime.blades,
        dispatcher=base_runtime.dispatcher,
        supervisor=base_runtime.supervisor,
        service=base_runtime.service,
        schema_verifier=base_runtime.schema_verifier,
        ut1_studies=studies,
        ut1_pins=pins,
        ut1_ml=ml_runner,
        ut1_reviews=review_queue,
        ut1_review_worker=review_worker,
        ut1_registries=resolved_registries,
        ut1_bundles=bundles,
        ut1_vault=vault,
        ut1_alpha=alpha_ledger,
        backup_dir=backup_dir, volatile_demo=bool(runtime_options.get("volatile_demo", False)),
    )
    ml_runner.attach(runtime)
    review_worker.runtime = runtime
    return runtime


def from_env() -> UT1Runtime:
    """Zero-argument factory for `ll serve --factory` and `ll ui --factory`."""
    state_dir = Path(os.getenv("LOOPLAB_STATE_DIR", ".looplab")).resolve()
    namespace = os.getenv("LOOPLAB_NAMESPACE", "local")
    volatile = os.getenv("LOOPLAB_VOLATILE_DEMO", "").lower() in {"1", "true", "yes"}
    raw_studies = os.getenv("LOOPLAB_UT1_STUDIES", "ut1-main")
    studies = frozenset(item.strip() for item in raw_studies.split(",") if item.strip())
    simulate_h200 = os.getenv("LOOPLAB_UT1_SIMULATE_H200", "").lower() in {"1", "true", "yes"}
    inventory = simulated_h200_inventory() if simulate_h200 else None
    registry_paths = [
        Path(item.strip()) for item in os.getenv("LOOPLAB_AGENT_REGISTRY", "").split(os.pathsep) if item.strip()
    ]
    agent_registry = BackendRegistry.from_yaml(registry_paths) if registry_paths else None
    open_eval_cmd = os.getenv("LOOPLAB_UT1_OPEN_EVAL_SH")
    open_evaluators = {"contract:open": ("sh", "-c", open_eval_cmd)} if open_eval_cmd else None
    if raw := os.getenv("LOOPLAB_UT1_OPEN_EVALUATORS_JSON"):
        commands = json.loads(raw)
        if not isinstance(commands, dict) or not all(
            name.startswith("contract:") and name.removeprefix("contract:").strip() and isinstance(argv, list) and argv
            and all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv)
            for name, argv in commands.items()
        ):
            raise ValueError("Expected contract names mapped to evaluator argument vectors")
        open_evaluators = {**(open_evaluators or {}), **{name: tuple(args) for name, args in commands.items()}}
    backup = os.getenv("LOOPLAB_BACKUP_DIR")
    report_routes: dict[str, str] | None = None
    if raw_routes := os.getenv("LOOPLAB_UT1_REPORT_ROUTES_JSON"):
        loaded_routes = json.loads(raw_routes)
        if not isinstance(loaded_routes, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) and v for k, v in loaded_routes.items()
        ):
            raise ValueError("LOOPLAB_UT1_REPORT_ROUTES_JSON must map report kinds to parent page IDs")
        report_routes = loaded_routes
    xhtml_validator: Callable[[bytes], Mapping] | None = None
    if validator_cmd := os.getenv("LOOPLAB_UT1_XHTML_VALIDATOR"):
        import subprocess
        import sys
        from tempfile import NamedTemporaryFile

        def _external_xhtml_validator(raw: bytes, script: str = validator_cmd) -> Mapping:
            with NamedTemporaryFile(suffix=".xhtml") as tmp:
                tmp.write(raw)
                tmp.flush()
                proc = subprocess.run(
                    [sys.executable, script, tmp.name], capture_output=True, text=True, timeout=30, check=False,
                )
            return {"errors": 0 if proc.returncode == 0 else 1, "returncode": proc.returncode}

        xhtml_validator = _external_xhtml_validator
    vault_key_hex = os.getenv("LOOPLAB_UT1_VAULT_KEY_HEX")
    signer = ProtectedSigner(bytes.fromhex(vault_key_hex)) if vault_key_hex else None
    alpha_family = os.getenv("LOOPLAB_UT1_ALPHA_FAMILY")
    return build_runtime(
        state_dir,
        studies=studies,
        namespace_id=namespace,
        volatile_demo=volatile,
        inventory_provider=inventory,
        agent_registry=agent_registry,
        open_evaluators=open_evaluators,
        report_routes=report_routes,
        xhtml_validator=xhtml_validator,
        protected_signer=signer,
        alpha_family_id=alpha_family,
        backup_dir=Path(backup) if backup else None,
    )


__all__ = ["UT1Runtime", "build_runtime", "from_env"]
