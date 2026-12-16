"""One process per managed stage. The supervisor owns deadlines, child trees and return codes."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __name__ == "__main__":
    # Use this pack installation, not a possibly unrelated editable install in the model environment.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from looplab.adapters.sqlite import connect
from looplab.packs.samokat_ut1.open8 import digest, inventory, manifest, public_only, verdict
from looplab.runtime.workspace import directory_fd


def _write(name, data):
    with Path(name).open("x") as stream:
        json.dump(data, stream, allow_nan=False, sort_keys=True)


def _ddp(cfg, args):
    port = os.environ["LOOPLAB_MASTER_PORT"]
    if (os.environ["MASTER_PORT"] != port or os.environ["MASTER_ADDR"] != "127.0.0.1"
            or os.environ["LOOPLAB_GPU_INDICES"] != cfg["indices"]):
        raise ValueError("Unexpected device or rendezvous binding")
    subprocess.run([cfg["torchrun"], "--nproc_per_node=2", "--master_port=" + port, *args], check=True)


def check_inputs(cfg, args) -> None:
    for path, expected in cfg["checksums"].items():
        if digest(Path(path)) != expected:
            raise ValueError("Training input checksum mismatch")
    plan = json.loads((Path(cfg["soa"]) / "plan_meta.json").read_bytes())
    contract = plan["plan_contract"]
    flags = dict(zip(args, args[1:], strict=False))
    probs = list(map(float, flags["--ic-modality-dropout-probs"].split(",")))
    if (plan["plan_contract_fp"] != cfg["plan_fp"]
            or contract["seed"] != int(flags["--seed"])
            or contract["ic_modality_dropout_probs"] != probs
            or any(bool(contract.get(k)) != ("--" + k.replace("_", "-") in args) for k in
                   ("ic_eligibility_aware_views", "use_distinct_pass_cart_snapshots"))):
        raise ValueError("Stale SoA plan or mismatched exposure contract")
    for block in range(4):
        for table in ("bigram_top64", "skip_top32", "i2q_top24"):
            path = Path(cfg["priors"]) / f"prior_{table}_blk{block}.npz"
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f"Missing prior table {path.name}")


def _fit(cfg, args):
    check_inputs(cfg, args)
    out = Path(cfg["output"])
    out.mkdir(parents=True, exist_ok=False)
    Path(os.environ["TORCHINDUCTOR_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    durable = Path(cfg["durable"])
    durable.mkdir(parents=True, exist_ok=True)
    if any((durable / (cfg["run"] + suffix)).exists() for suffix in ("_ema_fp32.pt", "_FIT_COMPLETE.json")):
        raise ValueError("Refusing to overwrite an existing publication")
    _ddp(cfg, args)
    if digest(out / "trainable_param_manifest.json") != cfg["param_sha"]:
        raise ValueError("Trainer parameter manifest differs from the frozen CPU contract")
    Path("fit.json").write_bytes((out / "FIT_COMPLETE.json").read_bytes())


def _prune(cfg):
    """Discard only disposable optimizer files after a completed pilot. Never rotate a resume checkpoint."""
    out, run = Path(cfg["output"]), cfg["run"]
    pins = Path(cfg["pins"])
    if not pins.is_file():
        raise ValueError("Pin ledger unavailable")
    removed = []
    with directory_fd(out) as parent, closing(connect(pins, isolation_level=None)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        held = db.execute("SELECT target_id, target_path FROM artifact_pins WHERE active=1").fetchall()
        candidates = []
        for path in sorted(out.glob("*fullstate.pt")):
            if not re.fullmatch(re.escape(run) + r"_(step[0-9]+|final)_fullstate\.pt", path.name):
                continue
            info = path.lstat()
            if path.is_symlink() or not path.is_file() or info.st_nlink != 1:
                raise ValueError("Shared or unsafe checkpoint")
            if any(name and (path.is_relative_to(name) or Path(name).is_relative_to(path))
                   or target in (str(path), path.name, run, cfg["arm"]) for target, name in held):
                raise ValueError("Pinned checkpoint")
            if (any(re.fullmatch("[a-f0-9]{64}", target) for target, _ in held)
                    and digest(path) in {target for target, _ in held}):
                raise ValueError("Pinned checkpoint digest")
            candidates.append((path.name, info))
        for name, info in candidates:
            now = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(info, now) or now.st_ctime_ns != info.st_ctime_ns:
                raise ValueError("Checkpoint changed during verification")
            os.unlink(name, dir_fd=parent)
            removed.append({"name": name, "bytes": info.st_size})
    return removed


def mirror(cfg, fit) -> dict:
    out, durable, run = Path(cfg["output"]), Path(cfg["durable"]), cfg["run"]
    local = out / (run + "_ema_fp32.pt")
    remote = durable / local.name
    report = durable / (run + "_FIT_COMPLETE.json")
    info = json.loads(fit)
    if (info["status"] != run.upper() + "_FIT_COMPLETE" or info["ema_ckpt"] != str(local)
            or info["world_size"] != 2 or info["total_steps"] != cfg["steps"]
            or info["plan_meta"]["plan_contract_fp"] != cfg["plan_fp"]
            or not info["config_fingerprint"] or local.samefile(remote)
            or report.samefile(out / "FIT_COMPLETE.json") or report.is_symlink()
            or fit != (out / "FIT_COMPLETE.json").read_bytes() or fit != report.read_bytes()
            or digest(local) != info["ema_ckpt_sha256"] or digest(remote) != info["ema_ckpt_sha256"]):
        raise ValueError("Incomplete fit or publication mismatch")
    return {"path": str(local), "sha256": info["ema_ckpt_sha256"], "fit_sha256": sha256(fit).hexdigest(),
            "mirror": str(remote), "storage": "mounted_readback", "remote_commit": "unknown",
            "discarded": _prune(cfg) if cfg["discard"] else []}


def _predict(cfg, weights, arm):
    cross = arm != cfg["arm"]
    control = cfg["controls"].get(arm, {})
    full = control.get("full", cfg["full"])
    if control.get("anchor"):
        weights = {"path": cfg["anchor_path"], "sha256": cfg["anchor_sha"]}
    if digest(Path(weights["path"])) != weights["sha256"]:
        raise ValueError("Checkpoint changed")
    batch = manifest(cfg, arm, full, cross=cross)
    _write("manifest.json", batch)
    root = Path(cfg["predictions"]) / arm
    root.mkdir(parents=True, exist_ok=False)
    _ddp(cfg, ["ut1/source/score_ut1_v12.py", "--task", "batch_manifest", "--arm", arm,
               "--ckpt-path", weights["path"], "--ckpt-sha256", weights["sha256"],
               "--manifest-json", str(Path.cwd() / "manifest.json"),
               "--eval-bf16-trunk", "--fused-proj", "--batch-size", "128", "--max-batch-tokens", "65536",
               "--prefetch", "4", "--cache-dir", cfg["priors"]])
    return {"arm": arm, "full": full, "sha256": weights["sha256"],
            "files": inventory(root, weights["sha256"], cross=cross, full=full)}


def _sla(cfg, receipt):
    if os.environ["LOOPLAB_GPU_INDICES"] != cfg["indices"].split(",")[0]:
        raise ValueError("Expected one leased device")
    subprocess.run([cfg["python"], "-O", "ut1/c51_prep/bench_ut1_v40_honest_e2e_sla_v2.py",
                    "--source-dir", "ut1/source", "--ckpt", receipt["path"], "--ema-receipt", "ema",
                    "--device", "cuda", "--mode", "full-graph", "--fused-bf16-trunk", "--certify-sla",
                    "--priors-root", cfg["priors"], "--n-iters", "500", "--n-verify", "500",
                    "--rec-timeline", cfg["timeline"] + "/eval_mb3x",
                    "--query-timeline", cfg["timeline"] + "/eval_oot_blike",
                    "--query-dataset", cfg["query"] + "/w5_oot_dev_v4_blike", "--live-cart-npz", cfg["cart"],
                    "--out", "sla.json"], check=True)
    report = json.loads(Path("sla.json").read_bytes())
    expected = {f"{route}_L{cap}" for route in ("rec", "query", "live_cart") for cap in (192, 1024)}
    if (report["checkpoint_sha256"] != receipt["sha256"] or report["mode"] != "full-graph"
            or report["n_iters"] != 500 or set(report["results"]) != expected
            or report["fallback_count"] != 0 or report["device"] != "cuda" or report["fp8_trunk"] is not False
            or any(report[k] is not True for k in ("certified_sla_pass", "benchmark_pass", "matrix_complete",
                                                   "forward_chaining_priors_verified", "fused_bf16_trunk"))
            or any(report["parity"][key]["n_verified"] != 500 or
                   report["parity"][key]["exact_topk_matches_vs_bf16_eager"] != 500 or
                   report["parity"][key]["cart_and_ban_leaks"] != 0 or
                   report["aba_isolation"][key]["exact_id_match"] is not True or
                   report["aba_isolation"][key]["max_score_diff"] != 0 or
                   report["results"][key]["n_iters"] != 500 or
                   not 0 < report["results"][key]["p95_ms"] <= 20 for key in expected)):
        raise ValueError("Missing or invalid cert500 evidence")


def main() -> None:
    cfg = json.loads(sys.argv[1])
    public_only(cfg)
    if cfg["worker"] != worker_digest() or os.environ["LOOPLAB_ATTEMPT_ID"] != cfg["arm"]:
        raise ValueError("Pilot code or attempt binding changed")
    stage = os.environ["LOOPLAB_STAGE_ID"]
    files = {k: Path(v) for k, v in json.loads(os.environ["LOOPLAB_STAGE_INPUTS"]).items()}
    if stage == "fit":
        _fit(cfg, sys.argv[2:])
    elif stage == "mirror":
        _write("ema.json", mirror(cfg, files["fit"].read_bytes()))
    elif stage == "sla":
        receipt = json.loads(files["ema"].read_bytes())
        _write("ema", receipt)
        _sla(cfg, receipt)
    elif stage == "bootstrap":
        sla = json.loads(files.pop("sla").read_bytes())
        scores = {k: json.loads(v.read_bytes()) for k, v in files.items()}
        _write("verdict.json", verdict(cfg, scores, sla))
    elif stage == "predict" or stage.startswith("cross_"):
        _write("predictions.json", _predict(cfg, json.loads(files["ema"].read_bytes()), sys.argv[2]))
    else:
        raise ValueError("Unknown pilot stage")


def worker_digest() -> str:
    return sha256(Path(__file__).read_bytes() + Path(__file__).with_name("open8.py").read_bytes()).hexdigest()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode if error.returncode >= 0 else 128 - error.returncode)
