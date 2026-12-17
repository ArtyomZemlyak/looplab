"""CPU-only Wave 33 acceptance through the SDK, real SQLite authority, allocator and supervised children."""

from hashlib import sha256
import json
import sys

from .test_v21_upgrade import git

# No torch import, no physical devices, no external data. Exit checks also run under -O.
FAKE = """
import json, os, sys, time, hashlib
from pathlib import Path
if os.environ['CUDA_VISIBLE_DEVICES'] != '':
    raise RuntimeError('GPU exposed')
def arg(k):
    return sys.argv[sys.argv.index(k)+1]
def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
if '--nproc_per_node=2' in sys.argv and '--master_port='+os.environ['MASTER_PORT'] not in sys.argv:
    raise RuntimeError('Wrong rendezvous')
if '--run-name' in sys.argv:
    run = arg('--run-name')
    out = Path(arg('--output-dir'))
    durable = Path(arg('--durable-dir'))
    write(out/'started', [os.environ['LOOPLAB_GPU_INDICES'],os.environ['MASTER_PORT'],os.environ['ARM'],sys.argv])
    while not (out.parent/'release').exists():
        time.sleep(.02)
    plan = json.loads((Path(arg('--soa-plan-cache-dir'))/'plan_meta.json').read_text())
    weights = out/(run+'_ema_fp32.pt')
    weights.write_bytes(run.encode())
    (durable/weights.name).write_bytes(weights.read_bytes())
    (out/(run+'_step8000_fullstate.pt')).write_bytes(b'disposable')
    (out/'other_final_fullstate.pt').write_bytes(b'other')
    r = dict(ema_ckpt=str(weights),ema_ckpt_sha256=digest(weights),config_fingerprint='model',plan_meta=plan,
             world_size=2,total_steps=11494,status=run.upper()+'_FIT_COMPLETE')
    write(out/'trainable_param_manifest.json',dict(
        arch='unified_qwen05b_ut1_v12',serves_tasks=['IC','NB','QUERY'],plan_meta=plan,
        manifest=json.loads((out.parent/'params.json').read_text())))
    write(out/'FIT_COMPLETE.json',r)
    write(durable/(run+'_FIT_COMPLETE.json'),r)
elif '--manifest-json' in sys.argv:
    sha = digest(Path(arg('--ckpt-path')))
    for job in json.loads(Path(arg('--manifest-json')).read_text())['jobs']:
        if job['task']=='rec':
            for view in ('full','a0','b1'):
                root = Path(job['output_dir'])/('view_'+view)
                write(root/'SCORE_COMPLETE.json',dict(ckpt_sha256=sha,eval_view=view,strict_strip_lag1h=True))
                for task in ('ic','nb'):
                    write(root/'by_task'/task/'part-00000.npz',{})
        elif job['task']=='query':
            write(Path(job['out_json']),dict(ckpt_sha256=sha,eval_protocol=job['eval_protocol']))
            write(Path(job['out_preds_dir'])/'fake_preds_top5.npz',{})
        else:
            import numpy as np
            write(Path(job['out_json']),dict(ckpt_sha256=sha,split_prefix=job['live_cart_split_prefix'],
                  full_cart_mask=True,live_cart_full_ic_contract=job['live_cart_full_ic_contract']))
            root=Path(job['out_preds_dir'])
            root.mkdir()
            rows=np.arange(5)
            v=np.zeros(5)
            np.savez(root/'fake_scores.npz',row_id=rows,client_id=[1,1,2,2,3],cart_len=[1,9,20,34,72],
                     anchor_ts_ms=rows,ord_ts_ms=rows+1,scored_mask=rows>=0,pr20=v,pr200=v,hit20=v,hit200=v,
                     leak20=v,leak200=v)
elif '--certify-sla' in sys.argv:
    if (',' in os.environ['LOOPLAB_GPU_INDICES'] or arg('--mode')!='full-graph' or '--fused-bf16-trunk' not in sys.argv
        or '--stress-query-oot' not in sys.argv or '--query-l1024-sla-ms' not in sys.argv
        or arg('--n-iters')!='500' or arg('--n-verify')!='500' or not Path(arg('--priors-root')).is_dir()):
        raise RuntimeError('Invalid SLA job')
    q_sla = float(arg('--query-l1024-sla-ms'))
    keys = [f'{t}_L{cap}' for t in ('rec','query','live_cart') for cap in (192,1024)]
    write(Path(arg('--out')),dict(checkpoint_sha256=digest(Path(arg('--ckpt'))),mode='full-graph',n_iters=500,
          device='cuda',fp8_trunk=False,fallback_count=0,qwen_layer_count=24,stress_query_oot_pass=True,
          query_l1024_sla_ms=q_sla,
          aba_isolation={k:dict(exact_id_match=True,max_score_diff=0) for k in keys},
          results={k:dict(p95_ms=10,n_iters=500,
                          **({'mean_eff_len_unrounded':1024.0} if k=='query_L1024' else {})) for k in keys},
          matrix_complete=True,benchmark_pass=True,certified_sla_pass=True,
          parity={k:dict(n_verified=500,cart_and_ban_leaks=0,exact_topk_matches_vs_bf16_eager=500) for k in keys},
          forward_chaining_priors_verified=True,fused_bf16_trunk=True))
else:
    if '--score-a' in sys.argv:
        def score(key):
            return json.loads((Path(arg(key))/'SCORE_COMPLETE.json').read_text())['ckpt_sha256']
        result=dict(tasks={'IC':{},'NB':{}},ckpt_sha256_a=score('--score-a'),ckpt_sha256_b=score('--score-b'),
                    strict_strip_lag1h=True)
    else:
        result=dict(n_clusters_client_id=3,banned_in_top5_a=0,banned_in_top5_b=0)
    write(Path(arg('--out-json')),dict(experiment_go=False,**result))
"""


def recipe(tmp_path):
    repo = tmp_path / "model"
    repo.mkdir()
    git(repo, "init")
    for name in ("source/eval_rec_mb3x_dated5k_v71.py", "source/eval_query_cluster_bootstrap_v71.py",
                 "c51_prep/bench_ut1_v40_honest_e2e_sla_v2.py"):
        path = repo / "ut1" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FAKE)
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-m", "speedup")
    work = tmp_path / "feature"
    git(repo, "worktree", "add", "-b", "speedup", str(work))
    launcher = tmp_path / "torchrun"
    launcher.write_text(f"#!{sys.executable}\n" + FAKE)
    launcher.chmod(0o700)
    for i in range(4):
        for table in ("bigram_top64", "skip_top32", "i2q_top24"):
            (tmp_path / f"prior_{table}_blk{i}.npz").write_bytes(b"fixture")
    anchor = tmp_path / "anchor.pt"
    anchor.write_bytes(b"anchor")
    (tmp_path / "cart.npz").write_bytes(b"fixture")
    common = {"python": sys.executable, "torchrun": str(launcher), "root": str(tmp_path),
              "durable": str(tmp_path / "mirror"), "timeline": str(tmp_path), "query": str(tmp_path),
              "priors": str(tmp_path), "cart": str(tmp_path / "cart.npz"), "anchor": "anchor_ema",
              "anchor_path": str(anchor), "anchor_sha": sha256(anchor.read_bytes()).hexdigest(),
              "flags": ["--ic-modality-dropout-probs", "0.75,0.15,0.10", "--live-cart-lambda", "0.06",
                        "--live-cart-min-lambda", "0.02", "--seed", "42"]}
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"FROZEN_ALL": ["item_bias", "query_bias", "qwen.embed_tokens.weight"],
                                  "SHARED": ["updated"], "REC_SHARED": [], "IC_HEAD": [], "NB_HEAD": [],
                                  "QUERY_HEAD": []}))
    arms = []
    for side, workspace in (("a", repo), ("b", work)):
        soa = tmp_path / ("soa_plan_0p7m_s42" if side == "a" else "soa_plan_0p7m_w33b_s42")
        soa.mkdir()
        (soa / "plan_meta.json").write_text(json.dumps({
            "plan_contract_fp": side, "plan_contract": {
                "ic_modality_dropout_probs": [.75, .15, .10] if side == "a" else [.70, .10, .20],
                "ic_eligibility_aware_views": side == "b", "use_distinct_pass_cart_snapshots": side == "b",
                "seed": 42,
            }}))
        arms.append({"arm": f"w33{side}_ema", "run": f"pilot33{side}", "env": {"ARM": side},
                     "param_manifest": str(params), "param_sha": sha256(params.read_bytes()).hexdigest(),
                     "workspace": str(workspace), "source_sha": git(workspace, "rev-parse", "HEAD"),
                     "soa": str(soa), "plan_fp": side, "discard": True, "intervention": "wave33" + side})
    arms[0].update(switches=["--use-rec-intracat-hardneg-loss"],
                   overrides={"--rec-intracat-nb-weight": 0.0, "--rec-intracat-nb-min-weight": 0.0,
                              "--rec-intracat-ic-weight": "0.20", "--rec-intracat-ic-min-weight": "0.05",
                              "--rec-intracat-struct-weight": "0.30", "--cat-id-dropout": 0.0},
                   controls={"anchor_ema_lcfull1": {"anchor": True, "full": True},
                             "w33a_ema_lcfull1": {"anchor": False, "full": True}})
    arms[1].update(switches=["--ic-eligibility-aware-views", "--use-distinct-pass-cart-snapshots"],
                   overrides={"--ic-modality-dropout-probs": "0.70,0.10,0.20", "--live-cart-lambda": "0.02505165",
                              "--live-cart-min-lambda": "0.00835055"})
    return {"study_id": "ml", "common": common, "arms": arms}
