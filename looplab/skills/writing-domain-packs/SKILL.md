---
name: writing-domain-packs
description: Package project-specific workflows, schemas, blades, and skills outside LoopLab core using entry_points, .looplab/skills, and --factory.
roles: [architect, operator, driver]
---

# Writing External Domain Packs, Custom Factories & Project Skills

## 1. When to Use
Load this skill when adapting LoopLab to a specific ML codebase, company
infrastructure, or research domain **without** hardcoding domain names, dataset
cuts, hardware SKUs, or wiki page IDs inside LoopLab itself.

## 2. Canonical Patterns & Recipes

### Pattern A: Zero-Install Project Skills (`<workspace>/.looplab/skills/`)
Drop declarative Markdown playbooks and strict JSON configs directly inside your
ML repository:
```text
my-ml-repo/
└── .looplab/
    └── skills/
        └── domain-eval-rules/
            ├── SKILL.md
            └── slices.json
```
```markdown
---
name: Domain Evaluation Playbook
description: Cohort cuts, latency SLAs, and preflight checks for our ranking repo.
roles: [driver, reviewer]
---
Run `python3 tools/preflight_check.py` before submitting 4-GPU stages...
```
LoopLab automatically discovers `project/domain-eval-rules` in `ll guide --skills`,
`ll guide --skill domain-eval-rules`, and freezes its SHA-256 in every managed
attempt's `project_skill_index`!

### Pattern B: Installable Python Domain Pack (`pyproject.toml`)
```toml
[project]
name = "my-looplab-pack"
version = "0.1.0"
dependencies = ["looplab>=2.1.0"]

[project.entry-points."looplab.packs"]
my-domain = "my_looplab_pack:install"

[project.entry-points."looplab.skills"]
my-domain = "my_looplab_pack.skills:load_skills"
```

```python
# my_looplab_pack/__init__.py
from looplab.bootstrap import LocalRuntime

PACK_VERSION = "0.1.0"
AGENT_GUIDE = "Use my_looplab_pack.runner:submit_wave for domain preflight + paired eval."

def install(runtime: LocalRuntime) -> None:
    runtime.register_schema("my-domain.gate/v1", {
        "type": "object",
        "required": ["passed", "max_diff"],
        "properties": {"passed": {"const": True}, "max_diff": {"type": "number"}},
    })
```

### Pattern C: Turnkey Daemon Composition (`ll serve --factory` / `ll ui --factory`)
```python
# my_looplab_pack/composition.py
from pathlib import Path
import os
from looplab.bootstrap import LocalRuntime, build_local_runtime
from my_looplab_pack import install

def from_env() -> LocalRuntime:
    state_dir = Path(os.getenv("LOOPLAB_STATE_DIR", ".looplab"))
    runtime = build_local_runtime(state_dir, preset="heavy-gpu-ddp", install_packs=False)
    install(runtime)
    return runtime
```
Start the customized control plane or web UI:
```bash
ll ui --state-dir "$LOOPLAB_STATE_DIR" --factory my_looplab_pack.composition:from_env
```

### Verify Custom Adapter Conformance (`ll port-test`)
```bash
ll port-test authority sqlite
ll port-test artifacts local-cas
```

## 3. Invariants & Guardrails
- **Core purity boundary:** Keep `looplab` 100% domain-neutral. Compose universal
  building blocks from `looplab.runtime.multi_arm`, `looplab.packs.upstream`,
  `looplab.packs.preflight`, `looplab.packs.trust`, `looplab.packs.review`, and
  `looplab.packs.publish` inside your external pack.
- **Bounded, safe project skills:** `.looplab/skills/` enforces regular UTF-8 files
  only (no symlinks, no `..`, no NUL bytes, valid UTF-8, strict duplicate-key-free
  JSON, `<=64 KiB` per file, `<=256 KiB` total) using descriptor-relative
  `O_NOFOLLOW` I/O and fails closed on unreadable or malformed skill files during
  workspace snapshotting.
- **Blade selftests:** Every blade manifest registered by a pack must pass both
  its positive and negative selftest fixtures (`protocol_rev == 0`) before activation.

## 4. Common Pitfalls & Recovery
- **Symlink inside `.looplab/skills/`:** Refused fail-closed with
  `Symbolic links are forbidden in project skills`. Copy real `.md`/`.json` files
  into `.looplab/skills/<skill-id>/`.
- **`recover-local` with custom `--factory`:** Ensure your factory callable returns
  a `LocalRuntime` instance (not a bare `FastAPI` app) so `ll recover-local --factory ...`
  can access `runtime.supervisor`.

## 5. Related API References
- 8-Port SPI & entry-point groups: [`docs/api/ports-and-packs.md`](../../docs/api/ports-and-packs.md)
- Universal Python building blocks: [`docs/api/python-sdk.md`](../../docs/api/python-sdk.md)
