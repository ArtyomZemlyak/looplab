"""One process per managed stage. The supervisor owns deadlines, child trees and return codes."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

if __name__ == "__main__":
    # Use this pack installation, not a possibly unrelated editable install in the model environment.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from looplab.packs.samokat_ut1.contracts import param_groups_digest
from looplab.packs.samokat_ut1.ml_pipeline import ArtifactPinRegistry
from looplab.packs.samokat_ut1.open8 import digest, inventory, manifest, public_only, verdict
from looplab.runtime.workspace import secure_regular


def _write(name, data):
    with Path(name).open("x") as stream:
        json.dump(data, stream, allow_nan=False, sort_keys=True)


def _read_regular(path: Path) -> bytes:
    with secure_regular(path) as stream:
        return stream.read()


def parse_cli_flags(args) -> tuple[dict[str, str], set[str]]:
    scalars: dict[str, str] = {}
    switches: set[str] = set()
    items = tuple(args)
    i = 0
    while i < len(items):
        token = items[i]
        if not token.startswith("--"):
            i += 1
            continue
        key, sep, inline = token.partition("=")
        norm = key.replace("_", "-")
        if sep:
            scalars[norm] = inline
            i += 1
        elif i + 1 < len(items) and not items[i + 1].startswith("--"):
            scalars[norm] = items[i + 1]
            i += 2
        else:
            switches.add(norm)
            i += 1
    return scalars, switches


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_rec_split_overlap(parity: dict) -> bool:
    pct_fields = (
        "mean_top5_overlap_ic_pct",
        "mean_top5_overlap_nb_pct",
        "mean_top20_overlap_ic_pct",
        "mean_top20_overlap_nb_pct",
    )
    split_fields = ("top5_overlap_ic", "top5_overlap_nb", "top20_overlap_ic", "top20_overlap_nb")
    if any(field in parity for field in pct_fields):
        if not all(_is_num(parity.get(field)) and 99.5 <= parity[field] <= 100.0 for field in pct_fields):
            return False
        for pf, sf in zip(pct_fields, split_fields, strict=True):
            if sf in parity and (
                not _is_num(parity[sf])
                or not (0.995 <= parity[sf] <= 1.0)
                or abs(float(parity[pf]) - float(parity[sf]) * 100.0) > 0.05
            ):
                return False
        return True
    all_pct = all(_is_num(parity.get(field)) and 99.5 <= parity[field] <= 100.0 for field in split_fields)
    all_frac = all(_is_num(parity.get(field)) and 0.995 <= parity[field] <= 1.0 for field in split_fields)
    return all_pct or all_frac


def _ddp(cfg, args):
    port = os.environ["LOOPLAB_MASTER_PORT"]
    world_size = int(cfg.get("world_size", 2))
    raw_indices = os.environ.get("LOOPLAB_GPU_INDICES", "")
    leased = [part for part in raw_indices.split(",") if part != ""]
    pinned = cfg.get("indices", "")
    if (
        os.environ.get("MASTER_PORT") != port
        or os.environ.get("MASTER_ADDR") != "127.0.0.1"
        or len(leased) != world_size
        or len(set(leased)) != world_size
        or not all(part.isdigit() for part in leased)
        or (pinned and raw_indices != pinned)
    ):
        raise ValueError("Unexpected device or rendezvous binding")
    subprocess.run([cfg["torchrun"], f"--nproc_per_node={world_size}", "--master_port=" + port, *args], check=True)


def check_inputs(cfg, args) -> None:
    for path, expected in cfg["checksums"].items():
        target = Path(path)
        if not target.is_absolute() or ".." in target.parts or digest(target) != expected:
            raise ValueError("Training input checksum mismatch")
    plan = json.loads(_read_regular(Path(cfg["soa"]) / "plan_meta.json"))
    contract = plan["plan_contract"]
    flags, switches = parse_cli_flags(args)
    present = flags.keys() | switches
    probs = list(map(float, flags["--ic-modality-dropout-probs"].split(",")))
    if (plan["plan_contract_fp"] != cfg["plan_fp"]
            or contract["seed"] != int(flags["--seed"])
            or contract["ic_modality_dropout_probs"] != probs
            or any(bool(contract.get(k)) != ("--" + k.replace("_", "-") in present) for k in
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
    out.mkdir(parents=True, exist_ok=True)
    if (
        (out / "FIT_COMPLETE.json").exists()
        or (out / (cfg["run"] + "_ema_fp32.pt")).exists()
        or any(out.glob("*fullstate.pt"))
    ):
        raise ValueError("Refusing to overwrite an existing fit output directory")
    Path(os.environ["TORCHINDUCTOR_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    durable = Path(cfg["durable"])
    durable.mkdir(parents=True, exist_ok=True)
    if any((durable / (cfg["run"] + suffix)).exists() for suffix in ("_ema_fp32.pt", "_FIT_COMPLETE.json")):
        raise ValueError("Refusing to overwrite an existing publication")
    _ddp(cfg, args)
    expected_groups = cfg.get("param_groups")
    if expected_groups is not None:
        actual_groups = param_groups_digest(out / "trainable_param_manifest.json", expected_plan_fp=cfg["plan_fp"])
        if actual_groups != expected_groups:
            raise ValueError("Trainer parameter manifest differs from the frozen CPU contract")
    elif digest(out / "trainable_param_manifest.json") != cfg["param_sha"]:
        raise ValueError("Trainer parameter manifest differs from the frozen CPU contract")
    Path("fit.json").write_bytes(_read_regular(out / "FIT_COMPLETE.json"))


def _prune(cfg):
    """Discard only disposable optimizer files after a completed pilot. Never rotate a resume checkpoint."""
    pins = Path(cfg["pins"])
    if not pins.is_file():
        raise ValueError("Pin ledger unavailable")
    return ArtifactPinRegistry(pins).prune_disposable_fullstates(
        Path(cfg["output"]), run_name=cfg["run"], arm_name=cfg["arm"],
    )


def mirror(cfg, fit) -> dict:
    out, durable, run = Path(cfg["output"]), Path(cfg["durable"]), cfg["run"]
    local = out / (run + "_ema_fp32.pt")
    local_report = out / "FIT_COMPLETE.json"
    remote = durable / local.name
    report = durable / (run + "_FIT_COMPLETE.json")
    info = json.loads(fit)
    expected_world = int(cfg.get("world_size", 2))
    if (info["status"] != run.upper() + "_FIT_COMPLETE" or info["ema_ckpt"] != str(local)
            or info["world_size"] != expected_world or info["total_steps"] != cfg["steps"]
            or info["plan_meta"]["plan_contract_fp"] != cfg["plan_fp"]
            or not info["config_fingerprint"] or local.samefile(remote)
            or report.samefile(local_report) or report.is_symlink() or local_report.is_symlink()
            or fit != _read_regular(local_report) or fit != _read_regular(report)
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
    if root.exists():
        for meta in root.rglob("*.json"):
            if meta.is_file():
                meta_row = json.loads(_read_regular(meta))
                if (
                    isinstance(meta_row, dict)
                    and "ckpt_sha256" in meta_row
                    and meta_row["ckpt_sha256"] != weights["sha256"]
                ):
                    raise ValueError("Refusing to overwrite predictions from a different checkpoint")
        try:
            existing = inventory(root, weights["sha256"], cross=cross, full=full)
        except (OSError, ValueError, json.JSONDecodeError):
            existing = None
        if existing is not None:
            return {"arm": arm, "full": full, "sha256": weights["sha256"], "files": existing}
    root.mkdir(parents=True, exist_ok=True)
    _ddp(cfg, ["ut1/source/score_ut1_v12.py", "--task", "batch_manifest", "--arm", arm,
               "--ckpt-path", weights["path"], "--ckpt-sha256", weights["sha256"],
               "--manifest-json", str(Path.cwd() / "manifest.json"),
               "--eval-bf16-trunk", "--fused-proj", "--batch-size", "128", "--max-batch-tokens", "65536",
               "--prefetch", "4", "--cache-dir", cfg["priors"]])
    return {"arm": arm, "full": full, "sha256": weights["sha256"],
            "files": inventory(root, weights["sha256"], cross=cross, full=full)}


def _sla(cfg, receipt):
    leased = [part for part in os.environ.get("LOOPLAB_GPU_INDICES", "").split(",") if part != ""]
    pinned = [part for part in cfg.get("indices", "").split(",") if part != ""]
    if len(leased) != 1 or not leased[0].isdigit() or (pinned and leased[0] != pinned[0]):
        raise ValueError("Expected one leased device")
    q_p95_limit = float(cfg.get("query_l1024_p95_max_ms", 20.0))
    if not 0 < q_p95_limit <= 20.0:
        raise ValueError("Invalid query_l1024_p95_max_ms limit")
    sla_mode = cfg.get("sla_mode", "fail_closed")
    if sla_mode not in ("fail_closed", "hold"):
        raise ValueError("Invalid sla_mode")
    cmd = [cfg["python"], "-O", "ut1/c51_prep/bench_ut1_v40_honest_e2e_sla_v2.py",
           "--source-dir", "ut1/source", "--ckpt", receipt["path"], "--ema-receipt", "ema",
           "--device", "cuda", "--mode", "full-graph", "--fused-bf16-trunk", "--certify-sla",
           "--stress-query-oot",
           "--query-l1024-sla-ms", f"{q_p95_limit:.6g}",
           "--priors-root", cfg["priors"], "--n-iters", "500", "--n-verify", "500",
           "--rec-timeline", cfg["timeline"] + "/eval_mb3x",
           "--query-timeline", cfg["timeline"] + "/eval_oot_blike",
           "--query-dataset", cfg["query"] + "/w5_oot_dev_v4_blike", "--live-cart-npz", cfg["cart"],
           "--out", "sla.json"]
    proc = subprocess.run(cmd, check=False)
    if proc.returncode not in (0, 1) or not Path("sla.json").is_file():
        raise subprocess.CalledProcessError(proc.returncode or 1, cmd)
    report = json.loads(Path("sla.json").read_bytes())
    reported_q_sla = report.get("query_l1024_sla_ms")
    if reported_q_sla is not None and (
        not _is_num(reported_q_sla) or abs(float(reported_q_sla) - q_p95_limit) > 1e-6
    ):
        raise ValueError("Missing or invalid cert500 evidence: query_l1024_sla_ms mismatch")
    expected = {f"{route}_L{cap}" for route in ("rec", "query", "live_cart") for cap in (192, 1024)}
    q_res = report.get("results", {}).get("query_L1024", {})
    q_len = q_res.get("mean_eff_len_unrounded")
    layers = report.get("qwen_layer_count")
    q_len_ok = _is_num(q_len) and 1020 <= q_len <= 1024
    if (report.get("checkpoint_sha256") != receipt["sha256"] or report.get("mode") != "full-graph"
            or report.get("n_iters") != 500 or set(report.get("results", ())) != expected
            or set(report.get("parity", ())) != expected or set(report.get("aba_isolation", ())) != expected
            or report.get("fallback_count") != 0 or report.get("device") != "cuda"
            or report.get("fp8_trunk") is not False
            or report.get("stress_query_oot_pass") is not True
            or not q_len_ok
            or layers != 24
            or any(report.get(k) is not True for k in (
                "matrix_complete", "forward_chaining_priors_verified", "fused_bf16_trunk",
            ))
            or type(report.get("certified_sla_pass")) is not bool
            or type(report.get("benchmark_pass")) is not bool
            or (proc.returncode == 0 and (
                report["certified_sla_pass"] is not True or report["benchmark_pass"] is not True
            ))):
        raise ValueError("Missing or invalid cert500 evidence")
    for key in expected:
        parity = report["parity"][key]
        aba = report["aba_isolation"][key]
        res = report["results"][key]
        eager_exact = parity.get("exact_topk_matches_vs_bf16_eager") == 500
        split_ok = _valid_rec_split_overlap(parity) if key.startswith("rec_") else True
        fused_graph_exact = (
            report.get("stress_query_oot_pass") is True
            and parity.get("fused_bf16_graph_vs_nongraph_exact") == 500
            and parity.get("fused_bf16_graph_vs_nongraph_max_abs_diff") == 0
            and _is_num(parity.get("mean_top5_overlap_pct"))
            and parity["mean_top5_overlap_pct"] >= 99.5
            and _is_num(parity.get("mean_top20_overlap_pct"))
            and parity["mean_top20_overlap_pct"] >= 99.5
            and split_ok
        )
        p95_limit = q_p95_limit if key == "query_L1024" else 20.0
        p95_val = res.get("p95_ms")
        p95_num = _is_num(p95_val) and p95_val > 0
        p95_ok = p95_num and p95_val <= p95_limit
        hold_allowed = (
            sla_mode == "hold"
            and proc.returncode == 1
            and report["certified_sla_pass"] is False
            and p95_num
        )
        if (parity.get("n_verified") != 500 or parity.get("cart_and_ban_leaks") != 0
                or aba.get("exact_id_match") is not True or aba.get("max_score_diff") != 0
                or res.get("n_iters") != 500 or (not p95_ok and not hold_allowed)
                or (report["certified_sla_pass"] and not (eager_exact or fused_graph_exact))
                or (not eager_exact and not fused_graph_exact)):
            raise ValueError(f"Missing or invalid cert500 evidence for {key}")


def main() -> None:
    cfg = json.loads(sys.argv[1])
    public_only((cfg, sys.argv[2:]))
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
