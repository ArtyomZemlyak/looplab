"""Plan or submit 1..N independent UT1 pilot DAGs through the existing local LoopLab client."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import re
import sys

from looplab.clients.cli import _fences, _source_reference, _state_dir, _study_context, client_from_environment
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode
from looplab.runtime.workspace import checked_git_provenance

from . import pilot_worker
from .ml_pipeline import (
    ArtifactPinRegistry, LAUNCH_PROFILES, UT1MLRunner, _override_flags, h200, load_param_contract, param_groups_digest,
)
from .open8 import IDENTIFIER, compare_arms, digest, inventory, normalize_compare_to, public_only


def _identifier(name):
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or name == "sla":
        raise ValueError("Invalid pilot name")
    return name


def _abs_path(value, label: str) -> str:
    if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError(f"{label} must be absolute")
    return value


def _parse_gpu_indices(raw, *, count: int) -> tuple[int, ...]:
    if raw is None or raw == () or raw == [] or raw == "":
        return ()
    if isinstance(raw, str):
        parts = [part.strip() for part in raw.split(",") if part.strip() != ""]
        if not parts or not all(part.isdigit() for part in parts):
            raise ValueError("Invalid GPU index list")
        indices = tuple(int(part) for part in parts)
    elif isinstance(raw, (list, tuple)) and all(type(x) is int and x >= 0 for x in raw):
        indices = tuple(raw)
    else:
        raise ValueError("Invalid GPU index list")
    if len(indices) != count or len(set(indices)) != count:
        raise ValueError(f"Expected {count} distinct GPU indices")
    return indices


def _arm(common, arm, pins):
    name, run = _identifier(arm["arm"]), _identifier(arm["run"])
    _abs_path(common["root"], "root")
    _abs_path(arm["workspace"], "workspace")
    _abs_path(arm["param_manifest"], "param_manifest")
    profile_name = arm.get("profile", common.get("profile", "pilot_2gpu"))
    if profile_name not in LAUNCH_PROFILES or LAUNCH_PROFILES[profile_name].count not in (2, 4):
        raise ValueError("Unsupported UT1 pilot profile")
    profile = LAUNCH_PROFILES[profile_name]
    world_size = profile.count
    indices = _parse_gpu_indices(arm.get("gpus", arm.get("gpu_indices")), count=world_size)
    root = Path(common["root"])
    controls = arm.get("controls", {})
    checksums = arm.get("checksums", {})
    if not isinstance(controls, dict) or not isinstance(checksums, dict):
        raise ValueError("Controls and checksums must be mappings")
    for path, expected in checksums.items():
        _abs_path(path, "checksum path")
        if not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected):
            raise ValueError("Invalid input checksum")
    refs = normalize_compare_to(common, arm)
    primary = refs[0]
    anchor_arm = _identifier(common.get("anchor", primary["arm"]))
    anchor_sha = common.get("anchor_sha", primary["sha256"])
    anchor_path = common.get("anchor_path", "")
    needs_anchor_weights = any(isinstance(ctrl, dict) and ctrl.get("anchor") is True for ctrl in controls.values())
    if needs_anchor_weights and not anchor_path:
        raise ValueError("anchor_path is required when cross-controls use anchor weights")
    if anchor_path:
        _abs_path(anchor_path, "anchor_path")
    cfg = {key: common[key] for key in ("python", "torchrun", "durable", "timeline", "query", "priors", "cart")}
    q_sla_max = float(arm.get("query_l1024_p95_max_ms", common.get("query_l1024_p95_max_ms", 20.0)))
    if not 0.0 < q_sla_max <= 20.0:
        raise ValueError("Invalid query_l1024_p95_max_ms")
    sla_mode = arm.get("sla_mode", common.get("sla_mode", "fail_closed"))
    if sla_mode not in ("fail_closed", "hold"):
        raise ValueError("Invalid sla_mode")
    sla_quiet_host = arm.get("sla_quiet_host", common.get("sla_quiet_host", False))
    if type(sla_quiet_host) is not bool:
        raise ValueError("sla_quiet_host must be boolean")
    decision_policy = arm.get("decision_policy", common.get("decision_policy"))
    if decision_policy is not None and (
        not isinstance(decision_policy, dict)
        or any(type(decision_policy.get(k, 0)) is not int for k in ("min_sig_wins", "max_sig_losses"))
    ):
        raise ValueError("Invalid decision_policy")
    cfg.update(arm=name, run=run, output=str(root / name), predictions=str(root / "scores" / "preds"),
               pins=str(pins), steps=arm.get("steps", 11494), soa=arm["soa"], plan_fp=arm["plan_fp"],
               controls=controls, full=arm.get("full", False), discard=arm.get("discard", False),
               checksums=checksums, indices=",".join(map(str, indices)), world_size=world_size,
               anchor=anchor_arm, anchor_path=anchor_path, anchor_sha=anchor_sha, compare_to=refs,
               query_l1024_p95_max_ms=q_sla_max, sla_mode=sla_mode,
               worker=pilot_worker.worker_digest(), param_sha=arm["param_sha"])
    if decision_policy is not None:
        cfg["decision_policy"] = decision_policy
    for key in ("output", "predictions", "soa", "python", "torchrun", "durable", "timeline", "query", "priors", "cart",
                "pins"):
        _abs_path(cfg[key], key)
    if (type(cfg["discard"]) is not bool or type(cfg["full"]) is not bool
            or not isinstance(cfg["anchor_sha"], str) or not re.fullmatch("[a-f0-9]{64}", cfg["anchor_sha"])
            or not isinstance(cfg["param_sha"], str) or not re.fullmatch("[a-f0-9]{64}", cfg["param_sha"])
            or type(cfg["steps"]) is not int or cfg["steps"] < 1
            or not isinstance(cfg["plan_fp"], str) or not cfg["plan_fp"].strip()):
        raise ValueError("Invalid pilot policy")
    if Path(arm["param_manifest"]).is_file():
        cfg["param_groups"] = param_groups_digest(Path(arm["param_manifest"]))
    for tag, control in controls.items():
        _identifier(tag)
        if (not isinstance(control, dict) or set(control) != {"anchor", "full"}
                or any(type(v) is not bool for v in control.values())):
            raise ValueError("Cross-controls select anchor weights and full contract independently")
    cmd = (sys.executable, "-I", str(Path(pilot_worker.__file__).resolve()), d.canonical_json(cfg).decode())
    overrides = {**arm.get("overrides", {}), "--soa-plan-cache-dir": cfg["soa"],
                 "--durable-dir": cfg["durable"], "--output-dir": cfg["output"], "--run-name": run}
    template = ("ut1/source/train_ut1_v12.py", *common["flags"], *arm.get("switches", ()))
    args, flags = _override_flags(template, overrides)
    options = [arg.split("=")[0].replace("_", "-") for arg in args if arg.startswith("--")]
    if len(set(options)) != len(options) or set(options) & {
        "--resume-fullstate", "--ignore-config-fingerprint", "--stop-after-step", "--master-port",
        "--master-addr", "--rdzv-endpoint", "--manifest-json", "--prebuild-soa-plan-only",
    }:
        raise ValueError("Duplicate or reserved pilot option")
    if any(opt.replace("_", "-") in {"--soa-plan-cache-dir", "--run-name", "--durable-dir", "--output-dir"}
           for opt in arm.get("overrides", {})):
        raise ValueError("Use the explicit pilot output and plan fields")
    parsed_flags, parsed_switches = pilot_worker.parse_cli_flags(args[1:])
    if not {"--seed", "--ic-modality-dropout-probs"} <= parsed_flags.keys():
        raise ValueError("Provide explicit seed and IC exposure probabilities")
    if ("--replenishment-cycle-npz" in parsed_switches
            or ("--replenishment-cycle-npz" in parsed_flags
                and parsed_flags["--replenishment-cycle-npz"] not in cfg["checksums"])):
        raise ValueError("Pin the replenishment table checksum")
    if ("--live-cart-max-skus" in parsed_switches
            or ("--live-cart-max-skus" in parsed_flags
                and int(parsed_flags["--live-cart-max-skus"]) not in (32, 64))):
        raise ValueError("Unsupported Live-Cart SKU window")
    env = {"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "4", "TOKENIZERS_PARALLELISM": "false",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTORCH_ALLOC_CONF": "expandable_segments:True",
           "UT1_COMPILE_MLP": "1", "UT1_EXACT_NORM": "1", "UT1_EXACT_ROPE": "1",
           "UT1_FUSE_HEADS": "1", "UT1_HEAD_TILE_ROWS": "256", "UT1_HEAD_REPLAY": "none",
           "UT1_REDUCE_SYNC": "1", "UT1_FAST_ALLREDUCE": "1",
           **common.get("env", {}), **arm.get("env", {}),
           "TORCHINDUCTOR_CACHE_DIR": str(root / ("inductor_" + name))}
    resources = h200(world_size, gpu_indices=indices)
    sla_resources = replace(h200(1, gpu_indices=indices[:1]), reserve_node=sla_quiet_host)
    stages = [
        d.StageSpec("fit", "fit", (*cmd, *args), argv_overrides=flags, env=env, resources=resources,
                    timeout_s=profile.fit_timeout_s, outputs={"fit": "fit.json"}),
        d.StageSpec("mirror", "post", cmd, needs=("fit",), inputs={"fit": "stage:fit/fit"},
                    outputs={"ema": "ema.json"}, timeout_s=common.get("mirror_timeout_s", 600)),
    ]
    outputs = {}
    for index, tag in enumerate((name, *controls)):
        stage = "predict" if index == 0 else f"cross_{index}"
        previous = stages[-1].stage_id
        stages.append(d.StageSpec(
            stage, "predict" if not index else "diagnostic", (*cmd, tag), env=env, resources=resources,
            needs=tuple(dict.fromkeys(("mirror", previous))), inputs={"ema": "stage:mirror/ema"},
            outputs={"predictions": "predictions.json", "manifest": "manifest.json"},
            timeout_s=profile.predict_timeout_s if not index else 900,
        ))
        outputs[tag] = f"stage:{stage}/predictions"
    stages.append(d.StageSpec("sla", "benchmark", cmd, needs=("mirror", stages[-1].stage_id),
                              inputs={"ema": "stage:mirror/ema"}, outputs={"sla": "sla.json"}, env=env,
                              resources=sla_resources, timeout_s=1800))
    stages.append(d.StageSpec("bootstrap", "post", cmd, needs=tuple(s.stage_id for s in stages[2:]),
                              inputs={**outputs, "sla": "stage:sla/sla"}, outputs={"verdict": "verdict.json"},
                              resources=d.ResourceSpec(cpu_cores=4, ram_mib=32768), timeout_s=7200,
                              env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}))
    if not all(s.valid_environment() and type(s.timeout_s) in (float, int) and 0 < s.timeout_s <= 86400
               for s in stages):
        raise ValueError("Invalid environment or timeout")
    return tuple(stages)


def plan_pair(recipe) -> dict:
    public_only(recipe)
    if (not isinstance(recipe, dict) or not isinstance(recipe.get("common"), dict)
            or not isinstance(recipe.get("arms"), list) or not (1 <= len(recipe["arms"]) <= 8)
            or not all(isinstance(x, dict) for x in recipe["arms"])):
        raise ValueError("Expected a pilot recipe with common settings and 1..8 arms")
    arms = recipe["arms"]
    common = recipe["common"]
    output_tags = []
    ref_tags = {ref["arm"] for ref in normalize_compare_to(common)}
    if "anchor" in common:
        ref_tags.add(_identifier(common["anchor"]))
    for arm in arms:
        output_tags.append(_identifier(arm["arm"]))
        controls = arm.get("controls", {})
        if not isinstance(controls, dict):
            raise ValueError("Controls and checksums must be mappings")
        output_tags.extend(_identifier(tag) for tag in controls)
        for ref in normalize_compare_to(common, arm):
            ref_tags.add(ref["arm"])
    runs = [_identifier(arm["run"]) for arm in arms]
    soa_conflict = any(
        Path(arms[i]["soa"]) == Path(arms[j]["soa"]) and arms[i]["plan_fp"] != arms[j]["plan_fp"]
        for i in range(len(arms))
        for j in range(i + 1, len(arms))
    )
    if (
        len(set(output_tags)) != len(output_tags)
        or (ref_tags & set(output_tags))
        or len(set(runs)) != len(runs)
        or soa_conflict
    ):
        raise ValueError("Colliding predictions, publications or incompatible SoA plans")
    pins = _state_dir().resolve() / "ut1_pack" / "pins.sqlite"
    return {arm["arm"]: _arm(common, arm, pins) for arm in arms}


plan_arms = plan_pair


def _check_common_inputs(common: dict, *, arms: list[dict] | None = None, verify_anchor_digest: bool = False) -> None:
    require_anchor_file = any(
        isinstance(ctrl, dict) and ctrl.get("anchor") is True
        for arm in (arms or ())
        for ctrl in arm.get("controls", {}).values()
    )
    required_files = ["cart"]
    if common.get("anchor_path") or require_anchor_file:
        required_files.append("anchor_path")
    for key in required_files:
        target = Path(common.get(key, ""))
        if not common.get(key) or target.is_symlink() or not target.is_file() or not target.stat().st_size:
            raise ValueError(f"Missing or empty shared input: {key}")
    refs_to_check: dict[str, str] = {}
    for ref in normalize_compare_to(common):
        refs_to_check[ref["arm"]] = ref["sha256"]
    for arm in arms or ():
        for ref in normalize_compare_to(common, arm):
            if ref["arm"] in refs_to_check and refs_to_check[ref["arm"]] != ref["sha256"]:
                raise ValueError(f"Conflicting sha256 for compare_to arm {ref['arm']}")
            refs_to_check[ref["arm"]] = ref["sha256"]
    if verify_anchor_digest and "anchor_path" in required_files:
        expected_anchor_sha = common.get("anchor_sha", normalize_compare_to(common)[0]["sha256"])
        if digest(Path(common["anchor_path"])) != expected_anchor_sha:
            raise ValueError("Anchor checkpoint digest mismatch")
    for ref_arm, ref_sha in refs_to_check.items():
        anchor_preds = Path(common["root"]) / "scores" / "preds" / ref_arm
        inventory(anchor_preds, ref_sha)


def _check_arm_inputs(arm, stages, *, profile_id: str = "pilot_2gpu"):
    argv = stages[0].argv
    cfg = json.loads(argv[3])
    pilot_worker.check_inputs(cfg, argv[4:])
    effective_profile = arm.get("profile", profile_id)
    contract = load_param_contract(Path(arm["param_manifest"]), profile_id=effective_profile)
    if contract.manifest_sha256 != arm["param_sha"] or cfg.get("param_groups") != param_groups_digest(
        Path(arm["param_manifest"]),
    ):
        raise ValueError("Pilot parameter contract changed")
    return contract


def _verify_source(arm, provenance):
    if (provenance["git_dirty"] is not False or provenance["git_head_sha"] != arm["source_sha"]
            or arm.get("branch", provenance["git_branch"]) != provenance["git_branch"]):
        raise ValueError("Pilot requires the exact clean worktree revision")


def _satisfy(client, study, payload, evidence, runner):
    # Only claim this submission's frozen guards. Never ACK unrelated queued work.
    snapshot = client.status(study_id=study, detail="full")
    for obligation in snapshot["obligations"]:
        if obligation["kind"] != "blade_verdict" or obligation["state"] not in ("PENDING", "RETRY_WAIT"):
            continue
        envelope = obligation["envelope"]
        ctx = envelope["context"]
        if (ctx["attempt_id"] != payload.attempt_id or ctx["source_digest"] != payload.source_digest
                or ctx["applied_config_digest"] != payload.applied_config_digest
                or envelope["protocol_rev"] != next(s["protocol_rev"] for s in snapshot["studies"]
                                                    if s["study_id"] == study)):
            continue
        digest = envelope["input_digest"]
        proof = evidence(envelope)
        if proof["source_digest"] != payload.source_digest:
            raise ValueError("Evidence source differs")
        runner.record_cpu_evidence(digest, proof)
        claimed = client.next(study_id=study, kinds=["blade_verdict"], claim=True,
                              target_obligation_id=obligation["obligation_id"])["response"]["obligation"]
        receipt = client.ack(obligation_id=claimed["obligation_id"], claim_rev=claimed["claim_rev"],
                             status="ok", envelope=claimed["envelope"], payload={"input_digest": digest})
        if receipt["response"]["obligation"]["state"] != "SATISFIED":
            raise ValueError(f"CPU gate failed: {ctx['blade_id']}")


def submit_pair(recipe, *, client=None, evidence=None, parked=False) -> dict:
    """Submit parked arms, then release them with one revision-fenced amendment."""
    plans = plan_pair(recipe)
    study = recipe["study_id"]
    client = client or client_from_environment()
    snapshot, current, rev = _study_context(client, study)
    if not any(row["blade_id"] == "ut1-cpu-guards" and str(row["version"]).startswith("2.1.")
               for row in rev["blade_manifests"]):
        raise ValueError("Activate the UT1 2.1 pack first")
    pack = _state_dir() / "ut1_pack"
    if not (pack / "pins.sqlite").is_file():
        raise ValueError("Local UT1 pack state does not match the client")
    runner = UT1MLRunner(pack, ArtifactPinRegistry(pack / "pins.sqlite"))
    _check_common_inputs(recipe["common"], arms=recipe["arms"], verify_anchor_digest=True)
    profile_id = recipe["common"].get("profile", "pilot_2gpu")
    prepared = []
    for arm in recipe["arms"]:
        contract = _check_arm_inputs(arm, plans[arm["arm"]], profile_id=profile_id)
        ref, git, _ = _source_reference(Path(arm["workspace"]).resolve(), snapshot["namespace_id"],
                                        forbid_dirty_git=True)
        _verify_source(arm, git)
        name = arm["arm"]
        argv = plans[name][0].argv
        parsed_flags, _ = pilot_worker.parse_cli_flags(argv[4:])
        cap = int(parsed_flags.get("--live-cart-max-skus", 32))
        policy = {"param_contract": contract, "cart_cap": cap, "require_packing_invariance":
                  arm.get("packing", False) or any("bidir" in opt or "prefix-lm" in opt for opt in argv[4:])}
        stages = runner.bind_policy(plans[name], policy)
        payload = c.ExperimentPayload(
            name, name, name, recipe.get("eval_contract_id", "open"), ref.sha256, d.content_digest(stages),
            stages, start_parked=True, source_ref=ref, git_provenance=git, seed=int(parsed_flags["--seed"]),
            estimated_device_hours=sum(s.resources.accelerator_count * s.timeout_s for s in stages) / 3600,
            intervention=arm["intervention"], scope_key=arm.get("scope_key", "default"),
            parent_attempt_ids=tuple(arm.get("parents", ())), control_exp_id=arm.get("control_exp_id"),
        )
        prepared.append(payload)
    held = {}
    for payload in prepared:
        name = payload.attempt_id
        prior = next((a for a in snapshot["attempts"] if a["attempt_id"] == name), None)
        if prior:
            exp = next(r for r in snapshot["experiments"] if r["experiment_id"] == prior["experiment_id"])
            if (prior["state"] != "READY" or exp["eval_contract"]["eval_contract_id"] != payload.eval_contract_id
                    or exp["control_exp_id"] != payload.control_exp_id or exp["intervention"] != payload.intervention
                    or exp["scope_key"] != payload.scope_key
                    or tuple(prior.get("parent_attempt_ids", ())) != payload.parent_attempt_ids
                    or prior["source_digest"] != payload.source_digest
                    or prior["applied_config_digest"] != payload.applied_config_digest
                    or prior["git_provenance"] != payload.git_provenance
                    or not prior.get("plan", {}).get("parked")):
                raise ValueError(f"Attempt {name} already exists. Inspect lineage before changing it")
            continue
        request = c.SubmitExperiment(study, payload, **_fences(current))
        reply = client.invoke("submit", request)
        error = reply.error()
        if error and error.code == ErrorCode.ADMISSION_REFUSED and str(error.detail.guard_id).startswith("gate:"):
            if evidence:
                _satisfy(client, study, payload, evidence, runner)
                reply = client.invoke("submit", request)
            else:
                held[name] = error.detail.guard_id
                continue
        if error := reply.error():
            raise error
    if held:
        return {"held": held, "released": []}
    if parked:
        return {"parked": list(plans), "released": []}
    plan = {"attempts": {name: {"action": "resume"} for name in plans}}
    result = client.submit(c.SubmitAmend(study, c.AmendPayload("Release verified pilot arms", plan=plan),
                                         **_fences(current)))
    return {"released": list(plans), "committed_seq": result["committed_seq"]}


submit_arms = submit_pair


def pair_status(recipe, *, client=None) -> dict:
    """Collect return-code vectors and only the verdicts bound to successful managed stages."""
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.runtime.bash_reconcile import read_output_receipt

    public_only(recipe)
    snapshot, _, _ = _study_context(client or client_from_environment(), recipe["study_id"])
    access = d.AccessContext("local-runtime", snapshot["namespace_id"], role="owner")
    store = LocalCASArtifactStore(_state_dir() / "artifacts")
    arms = {}
    for spec in recipe["arms"]:
        name = spec["arm"]
        expected_control = normalize_compare_to(recipe["common"], spec)[0]["arm"]
        row = next((a for a in snapshot["attempts"] if a["attempt_id"] == name), None)
        stages = {s["stage_id"]: s for s in snapshot["stages"] if s["attempt_id"] == name}
        result = {"state": row["state"] if row else "NOT_ADMITTED",
                  "stages": {k: {"state": s["state"], "rc": s.get("exit_code")} for k, s in stages.items()}}
        arms[name] = result
        if not row:
            continue
        result.update(plan=row.get("plan"), device_hours=row["device_hours_spent"], source=row["source_digest"],
                      config=row["applied_config_digest"], git=row.get("git_provenance"))
        if row["state"] != "SUCCEEDED":
            continue
        stage = stages.get("bootstrap")
        if not stage or not stage.get("output_manifest_ref"):
            raise ValueError("Unverified bootstrap")
        ref = d.ArtifactRef(stage["output_manifest_ref"])
        if (stage["state"] != "SUCCEEDED" or d.to_wire(ref) not in row["artifact_refs"]
                or row["git_provenance"]["git_head_sha"] != spec["source_sha"]):
            raise ValueError("Unverified bootstrap")
        output = read_output_receipt(ref, store, access)
        if (output["attempt_id"], output["stage_id"], output["invocation"]) != (
                name, "bootstrap", stage["invocation_key"]):
            raise ValueError("Unrelated verdict manifest")
        entry, = output["outputs"]["verdict"]["entries"]
        verdict = read_output_receipt(d.ArtifactRef(entry["sha256"]), store, access)
        if verdict["arm"] != name or verdict["control"] != expected_control:
            raise ValueError("Unrelated comparison")
        result.update(verdict=verdict, verdict_sha256=entry["sha256"])
    expected_count = len(recipe["arms"])
    return {
        "arms": arms,
        "complete": bool(arms) and len(arms) == expected_count and all("verdict" in r for r in arms.values()),
    }


arms_status = pair_status


def _resolve_scored_ckpt_sha(preds_root: Path, arm: str) -> str:
    meta_path = preds_root / arm / "live_cart_mb3x.json"
    if not meta_path.is_file():
        raise ValueError(f"Scored predictions not found for {arm}: {meta_path}")
    sha = json.loads(meta_path.read_bytes()).get("ckpt_sha256")
    if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError(f"Invalid ckpt_sha256 in {meta_path}")
    return sha


def main() -> int:
    import tempfile

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--submit", action="store_true")
    action.add_argument("--status", action="store_true")
    action.add_argument(
        "--head-to-head",
        nargs=2,
        metavar=("CANDIDATE", "REFERENCE"),
        help="Run CPU Open-8 paired bootstrap between two scored arms in root/scores/preds",
    )
    parser.add_argument("--parked", action="store_true")
    parser.add_argument("--evidence-dir", type=Path)
    options = parser.parse_args()
    recipe = json.loads(options.recipe.read_bytes())
    if options.head_to_head:
        public_only(recipe)
        cand, base = options.head_to_head
        common = recipe["common"]
        preds_root = Path(common["root"]) / "scores" / "preds"
        cand_sha = _resolve_scored_ckpt_sha(preds_root, cand)
        base_sha = _resolve_scored_ckpt_sha(preds_root, base)
        workspace = Path(recipe["arms"][0]["workspace"])
        with tempfile.TemporaryDirectory(prefix="ut1_h2h_") as scratch:
            prev_cwd = Path.cwd()
            try:
                import os

                os.chdir(workspace)
                comp = compare_arms(
                    preds_root,
                    cand,
                    cand_sha,
                    base,
                    base_sha,
                    python_exe=common["python"],
                    out_dir=Path(scratch),
                )
            finally:
                os.chdir(prev_cwd)
        print(json.dumps({"arm": cand, "control": base, **comp}, allow_nan=False))
        return 0
    if options.status:
        status = pair_status(recipe)
        print(json.dumps(status, allow_nan=False))
        return 0 if status["complete"] else 1
    if not options.submit:
        plans = plan_pair(recipe)
        _check_common_inputs(recipe["common"], arms=recipe["arms"])
        profile_id = recipe["common"].get("profile", "pilot_2gpu")
        for arm in recipe["arms"]:
            _check_arm_inputs(arm, plans[arm["arm"]], profile_id=profile_id)
            _verify_source(arm, checked_git_provenance(Path(arm["workspace"]), forbid_dirty_git=True))
        print(json.dumps(d.to_wire(plans), indent=2))
        return 0

    def evidence(envelope) -> dict:
        path = options.evidence_dir / (envelope["input_digest"] + ".json")
        if not path.is_file():
            ctx = envelope.get("context", {})
            raise FileNotFoundError(
                f"Missing evidence for {ctx.get('attempt_id')} ({ctx.get('blade_id')}): {path}"
            )
        return json.loads(path.read_bytes())

    result = submit_pair(recipe, evidence=evidence if options.evidence_dir else None, parked=options.parked)
    print(json.dumps(result))
    return 2 if result.get("held") else 0


if __name__ == "__main__":
    sys.exit(main())
