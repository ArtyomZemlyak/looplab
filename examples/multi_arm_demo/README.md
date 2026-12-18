# Universal Multi-Arm Demo (`1..N` Branches)

This self-contained CPU example compiles and executes three experimental arms from
[`recipe.json`](recipe.json) using `looplab.runtime.multi_arm` (`plan_multi_arm` and
`submit_multi_arm`) with `0%` GPU requirement.

```bash
CUDA_VISIBLE_DEVICES="" python3 examples/multi_arm_demo/run_demo.py
```

To target heterogeneous GPU or multi-node topologies (such as `1+3`, `3+1`, `2+2`,
`10+10`, ROCm, or TPU), set `"topology"`, `"vendor"`, `"accelerators"`, or
`"gpu_indices"` per arm in `recipe.json`.
