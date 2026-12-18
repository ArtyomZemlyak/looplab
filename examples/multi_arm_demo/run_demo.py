"""Self-contained CPU multi-arm demonstration using LoopLab's universal StageDAG planner."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from looplab.bootstrap import build_local_runtime
from looplab.clients.sdk import LoopLabClient
from looplab.runtime.multi_arm import plan_multi_arm, submit_multi_arm

_TRAIN_SCRIPT = """\
import argparse, json, math, os

parser = argparse.ArgumentParser()
parser.add_argument("--lr", type=float, default=0.05)
parser.add_argument("--steps", type=int, default=40)
args = parser.parse_args()

# Convex quadratic toy objective around lr=0.10
rmse = round(0.15 + abs(args.lr - 0.10) * 1.8 + 1.0 / max(args.steps, 1), 5)
metrics_path = os.environ["LOOPLAB_METRICS_PATH"]
with open(metrics_path, "w", encoding="utf-8") as fh:
    json.dump({"rmse": rmse, "lr": args.lr, "steps": float(args.steps)}, fh)
"""


def run_demo() -> dict[str, object]:
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    recipe_path = Path(__file__).with_name("recipe.json")
    recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    planned = plan_multi_arm(recipe)

    with TemporaryDirectory(prefix="looplab-multi-arm-demo-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "train_synthetic.py").write_text(_TRAIN_SCRIPT, encoding="utf-8")
        state_dir = root / "state"
        with build_local_runtime(state_dir, volatile_demo=True) as runtime:
            runtime.supervisor.start()
            client = LoopLabClient(runtime.service, runtime.owner)
            client.start(
                create_spec={"study_id": recipe["study_id"], "task_key": "regression"},
                domain="tabular",
                protocol={
                    "eval_contracts": [{
                        "eval_contract_id": recipe["eval_contract_id"],
                        "closure_sha256": "synthetic-open-v1",
                        "release_id": "synthetic-v1",
                        "endpoint": "rmse",
                        "direction": "min",
                    }],
                },
            )
            prev_state_dir = os.environ.get("LOOPLAB_STATE_DIR")
            os.environ["LOOPLAB_STATE_DIR"] = str(state_dir)
            try:
                replies = submit_multi_arm(client, recipe, workspace=workspace)
            finally:
                if prev_state_dir is None:
                    os.environ.pop("LOOPLAB_STATE_DIR", None)
                else:
                    os.environ["LOOPLAB_STATE_DIR"] = prev_state_dir
            attempt_ids = [r.body["response"]["attempt"]["attempt_id"] for r in replies.values()]
            client.wait(targets=attempt_ids, timeout_s=30.0)
            snap = client.status(study_id=recipe["study_id"], detail="full")
            results = {
                row["attempt_id"]: {"state": row["state"], "metrics": row["metrics"]}
                for row in snap["attempts"]
            }
            return {"planned_arms": list(planned), "results": results}


if __name__ == "__main__":
    print(json.dumps(run_demo(), indent=2))
