"""Exploratory UT1 evaluation. The eight public inputs are constructed here, never read from a job file."""

from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import subprocess

from looplab.packs.trust.stats import paired_bootstrap
from looplab.runtime.workspace import secure_regular

IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}\Z")
QUERIES = {
    "eval_992k": "test_b_half_992k_v4inp",
    "eval_575k": "test_zero_prefix_575k_v4inp",
    "eval_oot_blike": "w5_oot_dev_v4_blike",
    "eval_oot_zp": "w5_oot_dev_v4_zp",
}
SPLITS = ("mb3x", "dated5k")
VIEWS = ("full", "a0", "b1")


def public_only(value) -> None:
    if isinstance(value, (str, Path)):
        text = str(value)
        if re.search(r"new[\W_]*19|val[\W_]*confirm", text, re.I):
            raise ValueError("Protected releases require the trusted scorer and a registered window")
        if ("/" in text or isinstance(value, Path)) and len(text) < 4096:
            try:
                resolved = str(Path(text).resolve(strict=False))
            except OSError:
                resolved = ""
            if resolved and re.search(r"new[\W_]*19|val[\W_]*confirm", resolved, re.I):
                raise ValueError("Protected releases require the trusted scorer and a registered window")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            public_only(k)
            public_only(v)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            public_only(item)
        return
    if re.search(r"new[\W_]*19|val[\W_]*confirm", str(value), re.I):
        raise ValueError("Protected releases require the trusted scorer and a registered window")


def digest(path) -> str:
    target = Path(path)
    with secure_regular(target) as stream:
        if not os.fstat(stream.fileno()).st_size:
            raise ValueError(f"Empty input: {target.name}")
        return file_digest(stream, "sha256").hexdigest()


def manifest(cfg, arm, full, *, cross=False) -> dict:
    public_only((cfg, arm))
    if type(full) is not bool or not isinstance(arm, str) or not IDENTIFIER.fullmatch(arm) or arm == "sla":
        raise ValueError("Invalid arm or Live-Cart contract")
    timeline = Path(cfg["timeline"])
    root = Path(cfg["predictions"]) / arm
    jobs = []
    if not cross:
        for split in reversed(SPLITS):
            name = "eval_" + split
            jobs.append({"task": "rec", "arm": f"{arm}_{name}", "timeline_dir": str(timeline / name),
                             "eval_view": "all", "strict_strip_lag1h": True, "output_dir": str(root / name),
                             "l_cap": 1024, "top_k": 400})
        for name, dataset in QUERIES.items():
            jobs.append({"task": "query", "arm": f"{arm}_{name}", "timeline_root": str(timeline),
                             "timeline_dir": str(timeline / name), "query_v4_dir": str(Path(cfg["query"]) / dataset),
                             "splits": [name], "eval_protocol": "eval_v3_fixed", "strict_strip_lag1h": True,
                             "out_json": str(root / name / "query_summary.json"), "out_preds_dir": str(root / name),
                             "l_cap": 1024})
    for split in SPLITS:
        jobs.append({"task": "live_cart", "arm": f"{arm}_lc_{split}", "timeline_dir": str(timeline / ("eval_" + split)),
                         "live_cart_npz": cfg["cart"], "live_cart_split_prefix": split, "live_cart_full_mask": True,
                         "live_cart_full_ic_contract": full, "out_json": str(root / f"live_cart_{split}.json"),
                         "out_preds_dir": str(root / f"live_cart_{split}"), "l_cap": 1024, "top_k": 200})
    return {"arm": arm, "mode": "live_cart_cross_control_c57" if cross else "open8_only_no_new19", "jobs": jobs}


def inventory(root, sha, *, cross=False, full=None) -> dict:
    """Bind the external prediction trees without copying gigabytes into every stage workspace."""
    result = {}

    def record(meta, data, **expected) -> None:
        with secure_regular(meta) as stream:
            row = json.loads(stream.read())
        if row.get("ckpt_sha256") != sha or any(row.get(k) != v for k, v in expected.items()):
            raise ValueError(f"Score provenance mismatch: {meta}")
        for path in (meta, *data):
            result[str(path.relative_to(root))] = digest(path)

    for split in SPLITS:
        cart = f"live_cart_{split}"
        contract = {} if full is None else {"live_cart_full_ic_contract": full}
        record(root / (cart + ".json"), [only(root / cart, "*_scores.npz")],
               split_prefix=split, full_cart_mask=True, **contract)
        if not cross:
            for view in VIEWS:
                directory = root / ("eval_" + split) / ("view_" + view)
                data = []
                for task in ("ic", "nb"):
                    parts = sorted((directory / "by_task" / task).glob("part-*.npz"))
                    if not parts:
                        raise ValueError("Missing recommendation shards")
                    data.extend(parts)
                record(directory / "SCORE_COMPLETE.json", data, eval_view=view, strict_strip_lag1h=True)
    if not cross:
        for name in QUERIES:
            record(root / name / "query_summary.json", [only(root / name, "*_preds_top5.npz")],
                   eval_protocol="eval_v3_fixed")
    return result


def only(root, pattern) -> Path:
    matches = sorted(Path(root).glob(pattern))
    if len(matches) != 1:
        raise ValueError(f"Expected one {pattern} in {root}, found {len(matches)}")
    return matches[0]


def cart_bootstrap(left, right, *, seed=42, replicates=2500) -> dict:
    import numpy as np

    def load(directory) -> dict:
        with np.load(only(directory, "*_scores.npz"), allow_pickle=False) as data:
            return {k: data[k] for k in ("row_id", "client_id", "anchor_ts_ms", "ord_ts_ms", "cart_len",
                                         "scored_mask", "pr20", "pr200", "hit20", "hit200", "leak20", "leak200")}

    a, b = load(left), load(right)
    size = len(a["row_id"])
    if (not size or any(v.shape != (size,) for v in (*a.values(), *b.values()))
            or len(np.unique(a["row_id"])) != size
            or any(not np.array_equal(a[k], b[k]) for k in
                   ("row_id", "client_id", "anchor_ts_ms", "ord_ts_ms", "cart_len", "scored_mask"))):
        raise ValueError("Live-Cart keys, clocks or eligibility differ")
    eligible = a["scored_mask"]
    length = a["cart_len"]
    if (eligible.dtype != np.bool_ or not eligible.any() or np.any(length[eligible] < 1)
            or any(np.any(row[k][eligible] != 0) for row in (a, b) for k in ("leak20", "leak200"))):
        raise ValueError("Invalid Live-Cart mask or leak")
    cuts = {"all": eligible, "le32": length <= 32, "gt32": length > 32,
            "b_1_2": length <= 2, "b_3_16": (length > 2) & (length <= 16),
            "b_17_32": (length > 16) & (length <= 32), "b_33_64": (length > 32) & (length <= 64),
            "b_65_plus": length > 64}
    result = {}
    for cut, mask in cuts.items():
        keep = eligible & mask
        users = a["client_id"][keep]
        metrics = {}
        result[cut] = {"n_rows": len(users), "n_clients": len(np.unique(users)), "metrics": metrics}
        if result[cut]["n_clients"] < 2:
            result[cut]["reason"] = "insufficient_clients"
            continue
        for key, label in (("pr20", "PR@20"), ("pr200", "PR@200"), ("hit20", "Hit@20"), ("hit200", "Hit@200")):
            before, after = (row[key][keep].astype(float) * 100 for row in (a, b))
            if any(np.any((v < 0) | (v > 100)) for v in (before, after)):
                raise ValueError("Invalid recall or hit rate")
            ci = paired_bootstrap(after, before, clusters=users, seed=seed, replicates=replicates)
            metrics[label] = {"A": float(before.mean()), "B": float(after.mean()), "delta_pp": ci.delta,
                                  "ci95_lo": ci.lower, "ci95_hi": ci.upper}
    return result


def normalize_compare_to(cfg: dict, arm_override: dict | None = None) -> list[dict[str, str]]:
    """Normalize legacy single-anchor fields or an explicit compare_to reference stack."""
    raw = None
    if isinstance(arm_override, dict) and "compare_to" in arm_override:
        raw = arm_override["compare_to"]
    elif "compare_to" in cfg:
        raw = cfg["compare_to"]
    if raw is None:
        anchor = cfg.get("anchor")
        anchor_sha = cfg.get("anchor_sha")
        if not isinstance(anchor, str) or not isinstance(anchor_sha, str):
            raise ValueError("Provide compare_to or anchor and anchor_sha")
        raw = [{"arm": anchor, "sha256": anchor_sha}]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("compare_to must be a non-empty list of reference arms")
    refs: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each compare_to item must be a mapping with arm and sha256")
        ref_arm = item.get("arm")
        ref_sha = item.get("sha256", item.get("sha"))
        if (
            not isinstance(ref_arm, str)
            or not IDENTIFIER.fullmatch(ref_arm)
            or ref_arm == "sla"
            or ref_arm in seen
        ):
            raise ValueError("Invalid or duplicate compare_to arm")
        if not isinstance(ref_sha, str) or not re.fullmatch("[a-f0-9]{64}", ref_sha):
            raise ValueError(f"Invalid compare_to sha256 for {ref_arm}")
        seen.add(ref_arm)
        refs.append({"arm": ref_arm, "sha256": ref_sha})
    return refs


def _count_ci_signals(node, wins_losses: list[int]) -> None:
    if isinstance(node, dict):
        lo, hi = node.get("ci95_lo"), node.get("ci95_hi")
        if (
            isinstance(lo, (int, float))
            and isinstance(hi, (int, float))
            and not isinstance(lo, bool)
            and not isinstance(hi, bool)
        ):
            if lo > 0:
                wins_losses[0] += 1
            elif hi < 0:
                wins_losses[1] += 1
            return
        for value in node.values():
            _count_ci_signals(value, wins_losses)
    elif isinstance(node, list):
        for item in node:
            _count_ci_signals(item, wins_losses)


def _summarize_comparison(arm: str, base: str, comp: dict) -> dict[str, int]:
    counts = [0, 0]
    for panel in comp["rec"].values():
        _count_ci_signals(panel.get("tasks", {}), counts)
    for panel in comp["query"].values():
        _count_ci_signals(panel, counts)
    for key, panel in comp["live_cart"].items():
        if key.endswith(f"_{arm}_vs_{base}"):
            _count_ci_signals(panel.get("all", {}).get("metrics", {}), counts)
    panels = [*comp["rec"].values(), *comp["query"].values()]
    go_panels = sum(1 for row in panels if row.get("experiment_go") is True)
    return {
        "sig_wins": counts[0],
        "sig_losses": counts[1],
        "go_panels": go_panels,
        "total_panels": len(panels),
    }


def compare_arms(
    predictions_root,
    arm: str,
    arm_sha: str,
    base: str,
    base_sha: str,
    *,
    python_exe: str,
    scores: dict | None = None,
    controls: dict | None = None,
    out_dir: Path | None = None,
) -> dict:
    """Run paired Open-8 bootstrap comparison of candidate `arm` against reference `base` on CPU."""
    root = Path(predictions_root)
    if (
        not isinstance(arm, str)
        or not IDENTIFIER.fullmatch(arm)
        or arm == "sla"
        or not isinstance(base, str)
        or not IDENTIFIER.fullmatch(base)
        or base == "sla"
        or arm == base
    ):
        raise ValueError("Invalid comparison arm")
    active_scores = scores if scores is not None else {arm: {"sha256": arm_sha, "full": None}}
    active_controls = controls or {}
    reference = inventory(root / base, base_sha)
    comp: dict = {
        "control": base,
        "control_sha256": base_sha,
        "reference": reference,
        "rec": {},
        "query": {},
        "live_cart": {},
    }
    scratch = Path(out_dir) if out_dir is not None else Path(".")
    scratch.mkdir(parents=True, exist_ok=True)

    def evaluate(kind: str, name: str, script: str, *args) -> None:
        path = scratch / f"{base}__{name}.json"
        subprocess.run(
            [
                python_exe,
                "-O",
                "ut1/source/" + script,
                *map(str, args),
                "--label-a",
                base,
                "--label-b",
                arm,
                "--n-boot",
                "2500",
                "--seed",
                "42",
                "--out-json",
                str(path),
            ],
            check=True,
        )
        row = json.loads(path.read_bytes())
        if type(row.get("experiment_go")) is not bool:
            raise ValueError("Missing paired verdict")
        if kind == "rec" and (
            set(row["tasks"]) != {"IC", "NB"}
            or row["strict_strip_lag1h"] is not True
            or (row["ckpt_sha256_a"], row["ckpt_sha256_b"]) != (base_sha, arm_sha)
        ):
            raise ValueError("Unbound REC comparison")
        if kind == "query" and (
            row["banned_in_top5_a"] or row["banned_in_top5_b"] or row["n_clusters_client_id"] <= 0
        ):
            raise ValueError("Invalid query comparison")
        comp[kind][name] = row

    for split in SPLITS:
        for view in VIEWS:
            suffix = Path("eval_" + split) / ("view_" + view)
            evaluate(
                "rec",
                f"{split}_{view}",
                "eval_rec_mb3x_dated5k_v71.py",
                "--split",
                "mb3x" if split == "mb3x" else "dated5k_in10k",
                "--score-a",
                root / base / suffix,
                "--score-b",
                root / arm / suffix,
            )
        pairs = [(base, tag) for tag in active_scores]
        for tag, cross in active_controls.items():
            if cross["anchor"] and base == active_controls.get("_anchor_arm", base):
                pairs.append((tag, arm))
        for left, right in dict.fromkeys(pairs):
            cart = f"live_cart_{split}"
            comp["live_cart"][f"{split}_{right}_vs_{left}"] = cart_bootstrap(
                root / left / cart, root / right / cart
            )
    for name in QUERIES:
        evaluate(
            "query",
            name,
            "eval_query_cluster_bootstrap_v71.py",
            "--preds-a",
            only(root / base / name, "*_preds_top5.npz"),
            "--preds-b",
            only(root / arm / name, "*_preds_top5.npz"),
        )
    comp["summary"] = _summarize_comparison(arm, base, comp)
    return comp


def verdict(cfg, scores, sla) -> dict:
    root, arm = Path(cfg["predictions"]), cfg["arm"]
    if not isinstance(arm, str) or not IDENTIFIER.fullmatch(arm) or arm == "sla":
        raise ValueError("Invalid comparison arm")
    refs = normalize_compare_to(cfg)
    if any(ref["arm"] == arm for ref in refs):
        raise ValueError("Invalid comparison arm")
    for tag, receipt in scores.items():
        if inventory(root / tag, receipt["sha256"], cross=tag != arm, full=receipt["full"]) != receipt["files"]:
            raise ValueError("Predictions changed since scoring")
    primary = refs[0]
    base = primary["arm"]
    comparisons: dict[str, dict] = {}
    quality_summary: dict[str, dict[str, int]] = {}
    anchor_arm = cfg.get("anchor", base)
    for index, ref in enumerate(refs):
        controls = cfg.get("controls", {}) if ref["arm"] == anchor_arm and index == 0 else {}
        comp = compare_arms(
            root,
            arm,
            scores[arm]["sha256"],
            ref["arm"],
            ref["sha256"],
            python_exe=cfg["python"],
            scores=scores if index == 0 else {arm: scores[arm]},
            controls=controls,
        )
        comparisons[ref["arm"]] = comp
        quality_summary[ref["arm"]] = comp["summary"]
    primary_comp = comparisons[base]
    sla_pass = bool(sla["certified_sla_pass"])
    policy = cfg.get("decision_policy")
    if not sla_pass:
        decision = "HOLD_SLA"
    elif isinstance(policy, dict):
        min_wins = int(policy.get("min_sig_wins", 1))
        max_losses = int(policy.get("max_sig_losses", 0))
        if any(summary["sig_losses"] > max_losses for summary in quality_summary.values()):
            decision = "REJECT_REGRESSION"
        elif all(summary["sig_wins"] >= min_wins for summary in quality_summary.values()):
            decision = "PROMOTE_CANDIDATE"
        else:
            decision = "REVIEW"
    else:
        decision = "REVIEW"
    return {
        "arm": arm,
        "control": base,
        "compare_to": refs,
        "tier": "exploratory",
        "sla": sla,
        "sla_pass": sla_pass,
        "reference": primary_comp["reference"],
        "scores": scores,
        "rec": primary_comp["rec"],
        "query": primary_comp["query"],
        "live_cart": primary_comp["live_cart"],
        "comparisons": comparisons,
        "quality_summary": quality_summary,
        "decision": decision,
    }
