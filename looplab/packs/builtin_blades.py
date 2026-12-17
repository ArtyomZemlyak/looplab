"""Install the built-in blade bundles and activate a preset for a pinned study policy.

The host supplies evidence through task envelopes. Authority validators require
judge-side inputs from the frozen snapshot, authorized history, or protected
scorer. Candidate assertions alone cannot stand in for those inputs.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import wraps
from hashlib import sha256
from importlib.resources import files
from math import isfinite
import re
from typing import TypeVar

from looplab.blades.registry import (
    EVERY_NODES, Runner, SQLiteBladeRegistry, can_block, compile_enforcement, invalid, parse_manifest, require_owner,
)
from looplab.protocol import dto as d
from looplab.protocol.commands import decode_value
from looplab.protocol.errors import ProtocolError

from .memory import auto_skills, lessons, memora
from .novelty import graded_novelty, lock_in, qd_archive
from .preflight import activation, early_stop, foresight
from .trust import alpha_spending, harden, leakage
from .upstream.promotion import ManagedBase

_CLASSIC = "classic-ml-fast"
_HEAVY = "heavy-gpu-ddp"
_PRESETS = (_CLASSIC, _HEAVY)
_PACKS = ("memory", "novelty", "preflight", "trust", "upstream", "publish")
_DOCUMENT_START = re.compile(r"^---(?:[ \t]+#[^\n]*)?[ \t]*$", re.MULTILINE)
_LOCAL_INSTALLER = d.OwnerGrant(d.AccessContext("looplab-builtins", "local", role="owner"))
T = TypeVar("T")


def _decode(model: type[T], row: object) -> T:
    if isinstance(row, model):
        return row
    return decode_value(model, row)


def _mapping(value: object) -> d.JSONMap:
    if not isinstance(value, Mapping):
        raise ValueError("Expected an object")
    return value


def _text(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("Expected nonempty text")
    return value


def _receipt(
    envelope: d.TaskEnvelope, accepted: bool, payload: d.JSONMap, reason: str = "",
) -> d.AcceptanceReceipt:
    evidence = d.content_digest((envelope.obligation_id, envelope.input_digest, envelope.protocol_rev, payload))
    return d.AcceptanceReceipt(accepted, f"builtin-evidence:{evidence}", reason=reason, payload=payload)


def _output_event(event_type: str, payload: d.JSONMap) -> dict[str, object]:
    return {"type": event_type, "payload": payload}


def _with_evidence(run: Runner) -> Runner:
    @wraps(run)
    def checked(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
        try:
            return run(envelope)
        except (KeyError, TypeError, ValueError, OverflowError):
            return d.AcceptanceReceipt(False, needs_backfill=True, reason="Current blade inputs are missing or invalid")

    return checked


@_with_evidence
def memora_index(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    status = None
    if data.get("event_type") == "lesson.recorded":
        lesson = _mapping(data["lesson"])
        entity_id = _text(lesson["lesson_id"])
        status = _text(lesson["implementation_status"])
        scope = _mapping(lesson["applicability_scope"])
        scope_terms = tuple(str(scope[key]) for key in sorted(scope))
        text = " ".join((status, _text(lesson["direction_assessment"]), *scope_terms))
    else:
        entity_id = _text(data["entity_id"])
        text = data["text"]
    if type(text) is not str:
        raise ValueError("Memora source requires text")
    abstraction = memora.lexical_abstraction(text)
    if status is not None:
        abstraction = memora.Abstraction(abstraction.primary, (status, *abstraction.anchors))
    if not abstraction.primary:
        return _receipt(envelope, False, {"entity_id": entity_id}, "Source has no searchable terms")
    projection = {
        "entity_id": entity_id, "abstraction": d.to_wire(abstraction),
        "acl_policy_id": _text(data["acl_policy_id"]), "memora_cues": sorted(abstraction.cue_terms),
    }
    return _receipt(envelope, True, {
        **projection, "events": [_output_event("knowledge.memora_indexed", projection)],
    })


@_with_evidence
def lesson_distiller(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    study, experiment, attempt = (
        _decode(d.Study, data["study"]), _decode(d.Experiment, data["experiment"]), _decode(d.Attempt, data["attempt"]),
    )
    if (study.namespace_id, study.study_id, attempt.protocol_rev) != (
        data["namespace_id"], data["study_id"], envelope.protocol_rev or attempt.protocol_rev,
    ):
        raise ValueError("Lesson evidence belongs to another study or revision")
    effects = lessons.classify_lesson(study, experiment, attempt, evidence_ref=_text(data["evidence_ref"]))
    if effects is None:
        return _receipt(envelope, False, {"attempt_id": attempt.attempt_id}, "Finding supports no current lesson")
    policy_id = _text(data["acl_policy_id"])
    lesson = {
        **d.to_wire(effects.lesson), "acl_policy_id": policy_id, "domain_ids": [study.domain_id],
    }
    finding = {"lesson": lesson, "acl_policy_id": policy_id}
    events = [_output_event("lesson.recorded", finding)]
    if effects.problem is not None:
        problem = {
            **d.to_wire(effects.problem), "acl_policy_id": policy_id, "domain_ids": [study.domain_id],
        }
        events.append(_output_event("problem.recorded", {
            "problem": problem, "problem_occurrence": d.to_wire(effects.occurrence),
        }))
    return _receipt(envelope, True, {"lesson": lesson, "events": events})


@_with_evidence
def auto_skill_drafter(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    sources = tuple(_decode(lessons.Lesson, row) for row in data["lessons"])
    try:
        draft = auto_skills.synthesize_skill(
            _text(data["name"]), _text(data["instruction"]), sources, active_evidence=data["active_evidence"],
        )
    except ValueError as error:
        return _receipt(envelope, False, {}, str(error))
    return _receipt(envelope, True, {"draft": d.to_wire(draft), "acceptance": d.AcceptanceMode.HUMAN_APPROVAL})


def _novelty_record(row: object) -> graded_novelty.NoveltyRecord:
    values = dict(_mapping(row))
    if "abstraction" in values:
        cue = _mapping(values["abstraction"])
        values["abstraction"] = memora.Abstraction(_text(cue["primary"]), tuple(cue.get("anchors", ())))
    return graded_novelty.NoveltyRecord(**values)


@_with_evidence
def graded_novelty_check(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    candidate = _novelty_record(data["candidate"])
    if not candidate.experiment_id or not candidate.scope_key or candidate.identity is None:
        raise ValueError("Novelty check requires a complete frozen candidate identity")
    index = graded_novelty.NoveltyIndex(
        (_novelty_record(row) for row in data["novelty_history"]),
        concept_neighbors=data.get("concept_neighbors"),
    )
    result = graded_novelty.grade_novelty(candidate, index)
    return _receipt(envelope, not result.duplicate, {"novelty": d.to_wire(result)},
                    "An exact code and configuration match already exists" if result.duplicate else "")


@_with_evidence
def lock_in_monitor(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    study = _decode(d.Study, data["study"])
    if (study.namespace_id, study.study_id, study.protocol_rev) != (
        data["namespace_id"], data["study_id"], envelope.protocol_rev or study.protocol_rev,
    ):
        raise ValueError("Niche evidence belongs to another study or revision")
    visits = tuple(lock_in.NicheVisit(**_mapping(row)) for row in data["niche_visits"])
    signal = lock_in.lock_in_signal(visits)
    wave = lock_in.research_wave_obligation(study, visits)
    payload = {"lock_in": d.to_wire(signal)}
    if wave is not None:
        payload["events"] = [_output_event("novelty.research_wave_requested", {"obligation": d.to_wire(wave)})]
    return _receipt(envelope, not signal.fired, payload, "Recent niche diversity fell below threshold" if wave else "")


@_with_evidence
def qd_archive_update(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    archive = qd_archive.DiversityArchive(**_mapping(data["archive"]))
    entries = (_decode(qd_archive.ArchiveEntry, row) for row in data["archive_entries"])
    views = archive.build(entries)
    accepted = bool(views.audit_occupancy)
    return _receipt(
        envelope, accepted, {"archive": d.to_wire(views)}, "" if accepted else "No comparable archive entries",
    )


@_with_evidence
def foresight_ranker(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    candidates = tuple(_decode(foresight.Candidate, row) for row in data["candidates"])
    if not candidates:
        return _receipt(envelope, False, {}, "No candidates to rank")
    prediction = foresight.predict_before_execute(
        candidates, namespace_id=_text(data["namespace_id"]), task_key=_text(data["task_key"]),
        ruler=_text(data["ruler"]), direction=_text(data["direction"]),
        cases=(_decode(lessons.Case, row) for row in data.get("cases", ())),
        problems=(_decode(d.Problem, row) for row in data.get("problems", ())),
    )
    return _receipt(envelope, True, {"prediction": d.to_wire(prediction)})


@_with_evidence
def activation_probe(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    inputs = _decode(activation.ActivationInput, envelope.context["activation"])
    return activation.ActivationBlade(lambda _: inputs).run(envelope)


def _rung(row: object) -> early_stop.RungSample:
    values = dict(_mapping(row))
    values["validity"] = d.MeasurementValidity(values.get("validity", "NOT_MEASURED"))
    return early_stop.RungSample(**values)


@_with_evidence
def asha_early_stop(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    controls = _mapping(data["asha"])
    review = data.get("stop_review")
    trajectory = data.get("loss_trajectory")
    result = early_stop.asha_rung_monitor(
        _rung(data["sample"]), (_rung(row) for row in data["peers"]),
        review=early_stop.StopReview(**_mapping(review)) if review is not None else None,
        trajectory=early_stop.LossTrajectory(**_mapping(trajectory)) if trajectory is not None else None,
        **controls,
    )
    if result.decision == early_stop.AshaDecision.INSUFFICIENT:
        return d.AcceptanceReceipt(False, needs_backfill=True, reason=result.reason)
    return _receipt(envelope, result.decision == early_stop.AshaDecision.CONTINUE,
                    {"asha": d.to_wire(result)}, result.reason)


def _temporal_rows(rows: object) -> tuple[leakage.TemporalRow, ...]:
    return tuple(leakage.TemporalRow(**_mapping(row)) for row in rows)


def _scan(envelope: d.TaskEnvelope, detectors: Mapping[str, leakage.Detector]) -> d.AcceptanceReceipt:
    receipt = leakage.ScanBlade(lambda _: detectors).run(envelope)
    return replace(receipt, reason=str(receipt.reason))


@_with_evidence
def temporal_leakage(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = _mapping(envelope.context["temporal_scan"])
    detectors = {
        "temporal": lambda: leakage.temporal_leakage(
            _temporal_rows(data["train"]), _temporal_rows(data["holdout"]), embargo=data.get("embargo", 0.0),
        ),
    }
    if "splits" in data:
        detectors["split"] = lambda: leakage.split_leakage(_mapping(data["splits"]))
    return _scan(envelope, detectors)


@_with_evidence
def reward_hack_scan(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    observation = leakage.RewardObservation(**_mapping(data["reward_observation"]))
    if not observation.attempt_id or data.get("attempt_id", observation.attempt_id) != observation.attempt_id:
        raise ValueError("Reward evidence requires the current attempt identity")
    return _scan(envelope, {"reward": lambda: leakage.reward_hack(observation)})


def _reference_scorer(row: d.JSONMap) -> harden.ScoringObservation:
    score = row["protected_score"]
    return harden.ScoringObservation(type(score) in (float, int) and isfinite(score))


def _bound_reference_scorer(row: d.JSONMap) -> harden.ScoringObservation:
    return harden.ScoringObservation(not leakage.reward_hack(leakage.RewardObservation(**row)))


@_with_evidence
def harden_exploit(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    challenges = tuple(_decode(harden.ScoringFixture, row) for row in data["challenge_cases"])
    controls = tuple(_decode(harden.ScoringFixture, row) for row in data["control_cases"])
    return harden.HardeningBlade(
        _text(data["namespace_id"]), "builtin-score-binding", _reference_scorer, _bound_reference_scorer,
        lambda _: (challenges, controls),
    ).run(envelope)


@_with_evidence
def alpha_spending_gate(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    plan = _mapping(data["alpha_plan"])
    tier = d.InferentialTier(plan["inferential_tier"])
    reveal = data.get("event_type") == "lockbox.reveal_requested" or data.get("is_lockbox") is True
    if (reveal and tier != d.InferentialTier.FINAL_LOCKBOX) or (
        "inferential_tier" in data and tier != data["inferential_tier"]
    ):
        return _receipt(envelope, False, {}, "Requested transition and alpha plan have different inference tiers")

    # This gate reviews the protected plan. The vault ledger owns debits,
    # embargo state and the atomic Lockbox ticket burn before the scorer reads.
    required = Decimal("0")
    eligible = True
    if tier == d.InferentialTier.CONFIRMATORY_WAVE:
        wave = plan.get("wave")
        schedule = alpha_spending.SEQUENTIAL_ALPHA_SPENDING_FULL_SPLIT
        if type(wave) is not int or not 1 <= wave <= len(schedule):
            return _receipt(envelope, False, {}, "Confirmatory wave is outside the preregistered schedule")
        required = schedule[wave - 1]
        eligible = plan.get("preregistered") is True and plan.get("wave_open") is True
    elif tier == d.InferentialTier.FINAL_LOCKBOX:
        required = alpha_spending.LOCKBOX_ALPHA
        eligible = (plan.get("embargo_active") is False and plan.get("ticket_available") is True
                    and plan.get("verified_disjoint") is True)

    try:
        planned = Decimal(str(plan["alpha"]))
    except InvalidOperation:
        raise ValueError("Invalid planned alpha") from None
    accepted = eligible and planned.is_finite() and planned == required
    return _receipt(envelope, accepted, {"tier": tier, "release_id": _text(plan["release_id"])},
                    "" if accepted else "Protected statistical plan lacks the required alpha or disclosure clearance")


@_with_evidence
def memo_verifier(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    claims = tuple(leakage.MemoClaim(**_mapping(row)) for row in data["claims"])
    evidence = {key: _decode(leakage.MemoEvidence, row) for key, row in _mapping(data["memo_evidence"]).items()}
    return leakage.MemoVerifyBlade(lambda _: (claims, evidence)).run(envelope)


def _artifact_ref(value: object) -> d.ArtifactRef:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Expected a SHA-256 artifact reference")
    return d.ArtifactRef(value)


@_with_evidence
def checkpoint_tracker(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    invocation = _text(data["invocation_key"])
    step = data["step"]
    if type(step) is not int or step < 0:
        return _receipt(envelope, False, {"invocation_key": invocation}, "Checkpoint step must be nonnegative")
    pointer = _artifact_ref(data["checkpoint_ref"])
    checkpoint = {"invocation_key": invocation, "checkpoint_ref": pointer.sha256, "step": step}
    return _receipt(envelope, True, {
        "checkpoint": checkpoint, "events": [_output_event("upstream.checkpoint_tracked", checkpoint)],
    })


@_with_evidence
def base_promoter(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    data = envelope.context
    attempt = _text(data["attempt_id"])
    if attempt == data.get("previous_base_attempt_id"):
        return _receipt(envelope, False, {}, "The promoted attempt is already the base")
    # The upstream authority has already verified the source and committed the
    # revision. This hook relays its new pointer without making a second write.
    base = ManagedBase(envelope.protocol_rev, attempt, _artifact_ref(data["source_ref"]))
    promotion = {"base": d.to_wire(base), "stale_cards": data.get("stale_cards", ())}
    return _receipt(envelope, True, {"promotion": promotion, "events": [
        _output_event("upstream.base_available", promotion),
    ]})


def _publication(
    envelope: d.TaskEnvelope, trigger: str, kind: str, title: str,
) -> d.AcceptanceReceipt:
    data = envelope.context
    if data.get("event_type") != trigger or (
        trigger == "study.completed" and data.get("outcome", "COMPLETED") != "COMPLETED"
    ):
        return _receipt(envelope, False, {}, "Publication trigger did not match")
    study = _text(data["study_id"])
    lines = [f"# {title}", f"Study {study}"]
    if trigger == EVERY_NODES:
        settled = data["settled_nodes"]
        window = data["window"]
        if type(settled) is not int or type(window) is not int or window != settled // 5 or window < 1:
            return _receipt(envelope, False, {}, "Status draft requires a due five-node window")
        lines.append(f"Settled nodes {settled}")
    elif trigger == "study.completed":
        lines.append("Outcome COMPLETED")
    if summary := data.get("summary"):
        lines.append(_text(summary))
    draft = {
        "kind": kind, "study_id": study, "title": title, "markdown": "\n\n".join(lines) + "\n",
        "acceptance": d.AcceptanceMode.HUMAN_APPROVAL,
    }
    return _receipt(envelope, True, {"draft": draft, "events": [_output_event("publication.draft_requested", draft)]})


@_with_evidence
def pre_run_design_doc(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    return _publication(envelope, "study.started", "pre-run-design-doc", "Study design")


@_with_evidence
def mid_run_status_update(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    return _publication(envelope, EVERY_NODES, "mid-run-status-update", "Study status update")


@_with_evidence
def final_study_report(envelope: d.TaskEnvelope) -> d.AcceptanceReceipt:
    return _publication(envelope, "study.completed", "final-study-report", "Final study report")


_RUNNERS = {
    f"{__name__}:{run.__name__}": run
    for run in (
        memora_index, lesson_distiller, auto_skill_drafter, graded_novelty_check, lock_in_monitor, qd_archive_update,
        foresight_ranker, activation_probe, asha_early_stop, temporal_leakage, reward_hack_scan, harden_exploit,
        alpha_spending_gate, memo_verifier, checkpoint_tracker, base_promoter,
        pre_run_design_doc, mid_run_status_update, final_study_report,
    )
}


def _code_digest() -> str:
    root = files(__package__)
    sources = [("builtin_blades.py", root.joinpath("builtin_blades.py"))]
    for pack in _PACKS[:-1]:
        sources.extend((f"{pack}/{path.name}", path) for path in root.joinpath(pack).iterdir()
                       if path.name.endswith(".py") and path.is_file())
    return d.content_digest(sorted((name, sha256(path.read_bytes()).hexdigest()) for name, path in sources))


def _pack_manifests(pack: str, source: str, digest: str) -> Iterator[d.FrozenManifest]:
    """Validate packaged YAML documents individually so they share the registry's bounds."""
    preamble, *documents = _DOCUMENT_START.split(source)
    if any(line.strip() and not line.lstrip().startswith("#") for line in preamble.splitlines()):
        documents.insert(0, preamble)
    if not documents:
        raise invalid(f"Built-in manifest file {pack}.yaml contains no documents")
    expected_pack = pack if pack == "publish" else f"pack:{pack}"
    for number, document in enumerate(documents, 1):
        try:
            parsed = parse_manifest(document, code_digest=digest)
            manifest = parse_manifest(
                d.canonical_json({**parsed.manifest, "version": f"{parsed.version}-{digest[:12]}"}),
                code_digest=digest,
            )
            if manifest.manifest.get("pack") != expected_pack:
                raise invalid(f"Manifest pack must be {expected_pack}")
            overrides = manifest.manifest.get("preset_enforcement", {})
            if not isinstance(overrides, Mapping) or set(overrides).difference(_PRESETS):
                raise invalid("Preset enforcement must map supported presets to modes")
            for mode in overrides.values():
                compile_enforcement(mode)
                if can_block(mode) and (not manifest.blocks or manifest.manifest["authority_tier"] != "authority"):
                    raise invalid("Blocking presets require an authority blade with a declared transition")
        except ProtocolError as error:
            raise invalid(f"{pack}.yaml document {number}: {error}") from error
        yield manifest


def load_builtin_manifests() -> tuple[d.FrozenManifest, ...]:
    """Parse each declarative document using the registry's safe manifest loader."""
    digest = _code_digest()
    root = files(__package__).joinpath("manifests")
    manifests: list[d.FrozenManifest] = []
    ids: set[str] = set()
    entries: set[str] = set()
    for pack in _PACKS:
        path = root.joinpath(f"{pack}.yaml")
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise invalid(f"Could not read built-in manifest file {path.name}") from error
        for manifest in _pack_manifests(pack, source, digest):
            entry = manifest.manifest["implementation"].get("entry")
            if entry not in _RUNNERS:
                raise invalid(f"Unknown built-in runner for {manifest.blade_id}: {entry!r}")
            if manifest.blade_id in ids or entry in entries:
                raise invalid(f"Duplicate built-in manifest ID or runner for {manifest.blade_id}")
            ids.add(manifest.blade_id)
            entries.add(entry)
            manifests.append(manifest)
    if missing := _RUNNERS.keys() - entries:
        raise invalid(f"Missing built-in runner bindings: {', '.join(sorted(missing))}")
    return tuple(manifests)


def _preset_enforcement(manifest: d.FrozenManifest, preset: str) -> str:
    return manifest.manifest.get("preset_enforcement", {}).get(preset, manifest.enforcement)


def _check_preset(preset: str) -> None:
    if preset not in _PRESETS:
        raise invalid("Unknown built-in blade preset")


def _apply(
    registry: SQLiteBladeRegistry, manifests: tuple[d.FrozenManifest, ...], preset: str,
    policy: d.PolicySnapshot | None, actor: d.OwnerGrant | None,
) -> tuple[d.FrozenManifest, ...]:
    selections = tuple(d.BladeSelection(row.blade_id, row.version) for row in manifests)
    installed = tuple(registry.resolve(selection) for selection in selections)
    if installed != manifests:
        raise invalid("Installed built-in blades differ from the packaged definitions")
    modes = tuple(_preset_enforcement(row, preset) for row in manifests)
    if policy is None:
        return tuple(replace(row, enforcement=mode) for row, mode in zip(installed, modes, strict=True))
    return tuple(
        registry.activate(selection, policy, actor, enforcement=mode)
        for selection, mode in zip(selections, modes, strict=True)
    )


def apply_preset(
    registry: SQLiteBladeRegistry, preset: str, *,
    policy: d.PolicySnapshot | None = None, actor: d.OwnerGrant | None = None,
) -> tuple[d.FrozenManifest, ...]:
    """Activate the built-ins for an owner-supplied policy; omit the policy to preview.

    Apply preset changes to the new protocol revision supplied by the authority
    so a historical attempt retains the modes pinned to its original study revision.
    """
    _check_preset(preset)
    if policy is not None:
        if actor is None:
            raise invalid("Activating a preset for a study requires its owner")
        require_owner(actor)
    return _apply(registry, load_builtin_manifests(), preset, policy, actor)


def install_builtin_packs(
    registry: SQLiteBladeRegistry, preset: str = _CLASSIC, *,
    policy: d.PolicySnapshot | None = None, actor: d.OwnerGrant | None = None,
) -> tuple[d.FrozenManifest, ...]:
    """Install and selftest the built-in runners before optionally activating them.

    The default installer is the trusted local bootstrap principal for the local
    namespace. A study-scoped activation requires an explicit owner and policy.
    """
    _check_preset(preset)
    if policy is not None and actor is None:
        raise invalid("Installing a preset for a study requires its owner")
    owner = actor or _LOCAL_INSTALLER
    require_owner(owner)
    manifests = load_builtin_manifests()
    for manifest in manifests:
        ref = d.ArtifactRef(manifest.manifest_digest)
        revision = registry.install(d.VerifiedBundle(manifest, ref), owner)
        registry.bind_runner(revision, _RUNNERS[manifest.manifest["implementation"]["entry"]], owner)
        if not registry.selftest(revision, d.FixtureRef(ref)).passed:
            raise invalid(f"Built-in blade selftests failed for {manifest.blade_id}")
    return _apply(registry, manifests, preset, policy, owner)
