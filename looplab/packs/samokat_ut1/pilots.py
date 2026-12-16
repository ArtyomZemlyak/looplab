"""Plan or submit two independent pilot DAGs through the existing local LoopLab client."""

import argparse
import json
from pathlib import Path
import re
import sys

from looplab.clients.cli import _fences, _source_reference, _state_dir, _study_context, client_from_environment
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode
from looplab.runtime.workspace import checked_git_provenance

from . import pilot_worker
from .ml_pipeline import ArtifactPinRegistry, LAUNCH_PROFILES, UT1MLRunner, _override_flags, h200, load_param_contract
from .open8 import public_only


def _identifier(name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", name) or name == "sla":
        raise ValueError("Invalid pilot name")
    return name


def _arm(common, arm, indices, pins):
    name, run = _identifier(arm["arm"]), _identifier(arm["run"])
    root = Path(common["root"])
    controls = arm.get("controls", {})
    cfg = {key: common[key] for key in ("python", "torchrun", "durable", "timeline", "query", "priors",
                                       "cart", "anchor", "anchor_path", "anchor_sha")}
    cfg.update(arm=name, run=run, output=str(root / name), predictions=str(root / "scores" / "preds"),
               pins=str(pins), steps=arm.get("steps", 11494), soa=arm["soa"], plan_fp=arm["plan_fp"],
               controls=controls, full=arm.get("full", False), discard=arm.get("discard", False),
               checksums=arm.get("checksums", {}), indices=",".join(map(str, indices)),
               worker=pilot_worker.worker_digest(), param_sha=arm["param_sha"])
    for key in ("output", "soa", "python", "torchrun", "durable", "timeline", "query", "priors", "cart",
                "anchor_path", "pins"):
        if not Path(cfg[key]).is_absolute() or ".." in Path(cfg[key]).parts:
            raise ValueError(f"{key} must be absolute")
    if (type(cfg["discard"]) is not bool or type(cfg["full"]) is not bool
            or not re.fullmatch("[a-f0-9]{64}", cfg["anchor_sha"])
            or type(cfg["steps"]) is not int or cfg["steps"] < 1 or not cfg["plan_fp"]):
        raise ValueError("Invalid pilot policy")
    for tag, control in controls.items():
        _identifier(tag)
        if set(control) != {"anchor", "full"} or any(type(v) is not bool for v in control.values()):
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
    if any(opt in arm.get("overrides", {}) for opt in ("--soa-plan-cache-dir", "--run-name", "--durable-dir",
                                                      "--output-dir")):
        raise ValueError("Use the explicit pilot output and plan fields")
    if not {"--seed", "--ic-modality-dropout-probs"} <= set(args):
        raise ValueError("Provide explicit seed and IC exposure probabilities")
    if "--replenishment-cycle-npz" in args and args[args.index("--replenishment-cycle-npz")+1] not in cfg["checksums"]:
        raise ValueError("Pin the replenishment table checksum")
    env = {"OMP_NUM_THREADS": "4", "MKL_NUM_THREADS": "4", "TOKENIZERS_PARALLELISM": "false",
           "PYTHONDONTWRITEBYTECODE": "1", "UT1_COMPILE_MLP": "1",
           **common.get("env", {}), **arm.get("env", {}),
           "TORCHINDUCTOR_CACHE_DIR": str(root / ("inductor_" + name))}
    resources = h200(2, gpu_indices=indices)
    profile = LAUNCH_PROFILES["pilot_2gpu"]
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
                              resources=h200(1, gpu_indices=indices[:1]), timeout_s=1800))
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
    a, b = recipe["arms"]
    common = recipe["common"]
    tags = [_identifier(common["anchor"]), a["arm"], b["arm"], *a.get("controls", {}), *b.get("controls", {})]
    if (len(set(tags)) != len(tags) or a["run"] == b["run"] or
            (Path(a["soa"]) == Path(b["soa"]) and a["plan_fp"] != b["plan_fp"])):
        raise ValueError("Colliding predictions, publications or incompatible SoA plans")
    pins = _state_dir().resolve() / "ut1_pack" / "pins.sqlite"
    return {arm["arm"]: _arm(common, arm, indices, pins)
            for arm, indices in ((a, (0, 1)), (b, (2, 3)))}


def _check_arm_inputs(arm, stages):
    argv = stages[0].argv
    pilot_worker.check_inputs(json.loads(argv[3]), argv[4:])
    contract = load_param_contract(Path(arm["param_manifest"]), profile_id="pilot_2gpu")
    if contract.manifest_sha256 != arm["param_sha"]:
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
    """Submit parked arms, then release both with one revision-fenced amendment."""
    plans = plan_pair(recipe)
    study = recipe["study_id"]
    client = client or client_from_environment()
    snapshot, current, rev = _study_context(client, study)
    if not any(row["blade_id"] == "ut1-cpu-guards" and row["version"] == "2.1.0"
               for row in rev["blade_manifests"]):
        raise ValueError("Activate the UT1 2.1 pack first")
    pack = _state_dir() / "ut1_pack"
    if not (pack / "pins.sqlite").is_file():
        raise ValueError("Local UT1 pack state does not match the client")
    runner = UT1MLRunner(pack, ArtifactPinRegistry(pack / "pins.sqlite"))
    prepared = []
    for arm in recipe["arms"]:
        contract = _check_arm_inputs(arm, plans[arm["arm"]])
        ref, git, _ = _source_reference(Path(arm["workspace"]).resolve(), snapshot["namespace_id"],
                                        forbid_dirty_git=True)
        _verify_source(arm, git)
        name = arm["arm"]
        argv = plans[name][0].argv
        cap = int(argv[argv.index("--live-cart-max-skus")+1]) if "--live-cart-max-skus" in argv else 32
        policy = {"param_contract": contract, "cart_cap": cap, "require_packing_invariance":
                  arm.get("packing", False) or any("bidir" in opt or "prefix-lm" in opt for opt in argv[4:])}
        stages = runner.bind_policy(plans[name], policy)
        payload = c.ExperimentPayload(
            name, name, name, recipe.get("eval_contract_id", "open"), ref.sha256, d.content_digest(stages),
            stages, start_parked=True, source_ref=ref, git_provenance=git, seed=int(
                stages[0].argv[stages[0].argv.index("--seed") + 1]),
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
    result = client.submit(c.SubmitAmend(study, c.AmendPayload("Release verified pilot pair", plan=plan),
                                         **_fences(current)))
    return {"released": list(plans), "committed_seq": result["committed_seq"]}


def pair_status(recipe, *, client=None) -> dict:
    """Collect both return-code vectors and only the verdicts bound to successful managed stages."""
    from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
    from looplab.runtime.bash_reconcile import read_output_receipt

    snapshot, _, _ = _study_context(client or client_from_environment(), recipe["study_id"])
    access = d.AccessContext("local-runtime", snapshot["namespace_id"], role="owner")
    store = LocalCASArtifactStore(_state_dir() / "artifacts")
    arms = {}
    for spec in recipe["arms"]:
        name = spec["arm"]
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
        stage = stages["bootstrap"]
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
        if verdict["arm"] != name or verdict["control"] != recipe["common"]["anchor"]:
            raise ValueError("Unrelated comparison")
        result.update(verdict=verdict, verdict_sha256=entry["sha256"])
    return {"arms": arms, "complete": len(arms) == 2 and all("verdict" in r for r in arms.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--submit", action="store_true")
    action.add_argument("--status", action="store_true")
    parser.add_argument("--parked", action="store_true")
    parser.add_argument("--evidence-dir", type=Path)
    options = parser.parse_args()
    recipe = json.loads(options.recipe.read_bytes())
    if options.status:
        status = pair_status(recipe)
        print(json.dumps(status, allow_nan=False))
        return 0 if status["complete"] else 1
    if not options.submit:
        plans = plan_pair(recipe)
        for arm in recipe["arms"]:
            _check_arm_inputs(arm, plans[arm["arm"]])
            _verify_source(arm, checked_git_provenance(Path(arm["workspace"]), forbid_dirty_git=True))
        print(json.dumps(d.to_wire(plans), indent=2))
        return 0

    def evidence(envelope) -> dict:
        return json.loads((options.evidence_dir / (envelope["input_digest"] + ".json")).read_bytes())

    result = submit_pair(recipe, evidence=evidence if options.evidence_dir else None, parked=options.parked)
    print(json.dumps(result))
    return 2 if result.get("held") else 0


if __name__ == "__main__":
    sys.exit(main())
