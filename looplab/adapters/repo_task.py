"""RepoTask (kind="repo", ADR-7): the R&D agent works inside an EXISTING repo — it edits
experiment code within an allow-listed surface, and success is measured by running the
OPERATOR'S OWN eval command and reading the metric it emits. The agent never authors the
metric (trust boundary): the eval command, the FILE that command executes when the repo
already ships it (`entrypoint_candidates` / `_entrypoint_protect`) and its output files are
task-owned and protected from edits (same mechanism that guards the mlebench grader).

Phase 1: ONE editable repo + read-only references mounted for runtime + an explicit
operator-written `eval_spec`. The agent backend (opencode) edits the repo worktree;
offline / on agent failure a NoOp developer leaves the repo at baseline.

See the architecture study (plans/) for the full workspace/eval model and phases.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
import json
import math
import os
import posixpath
from pathlib import Path
import random
import re
from typing import Literal, NamedTuple, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationInfo, field_validator, model_validator, model_serializer

from looplab.core.comparison import ComparisonContract
from looplab.core.models import Idea, Node, RunState, validate_direction
from looplab.core.parse import LLMClient
from looplab.agents.roles import LLMResearcher

# A python interpreter's basename, as `engine/eval_stages.py::_PY_INTERPRETER_RE` spells it (same set,
# `.exe` for Windows). `RepoTask.task_python` reads a command's argv[0] with it.
_PY_ARGV0 = re.compile(r"^(python|pypy)[\d.]*(\.exe)?$", re.I)


def _which_on(name: str, path: str) -> str:
    """The executable `name` in the first directory the declared `path` NAMES ABSOLUTELY that holds
    one — "" when there is none. Looked up by hand, never through `shutil.which`:

      * a RELATIVE entry (`.venv/bin`, `.`, an empty one) names a directory under the EVAL's cwd,
        which is the node's workdir and not known here; `which` resolved it against the ENGINE's
        cwd and answered with whatever sat there (critic 2026-09-27, driven);
      * on Windows `which` looks in the current directory first, which is the engine's too;
      * a refused hit must not end the lookup: the next named directory may hold the answer.
    `RepoTask.task_python`'s argv[0] rule is the one caller."""
    exts = [""]
    if os.name == "nt":
        exts += [e for e in os.environ.get("PATHEXT", ".EXE").split(os.pathsep) if e]
    for directory in (path or "").split(os.pathsep):
        if not directory or not os.path.isabs(directory):
            continue
        for ext in exts:
            candidate = os.path.join(directory, name + ext)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return os.path.abspath(candidate)
    return ""


# HOISTED ABOVE THE MODELS (2026-09-02), not because the placement reads better but because
# `refuse_unknown_task_keys` is referenced by a decorator on `ReferenceSpec` below and a
# decorator resolves its names at CLASS-DEFINITION time. Both helpers moved together: the
# refusal cannot answer without `_grandfathered`.
def _grandfathered(info: ValidationInfo) -> bool:
    """True when this task document is being RE-loaded for a run that ALREADY EXISTS.

    `resume`/`finalize` rebuild the task by re-validating the verbatim `task.snapshot.json` the run
    was started with, so a validator that raises retroactively makes every pre-existing run
    unresumable — the same trap that made `DataSpec._mount_edit_consistent` coerce instead of reject.
    A new refusal therefore has to distinguish "someone is submitting this spec" from "this spec is
    already the recorded truth of a run in progress", and the pydantic validation CONTEXT is that
    signal: `adapters/tasks.py::validate_task(..., existing_run=True)` sets it, direct construction
    (`EvalSpec(...)`, `RepoTask(**d)`) never does, so the strict path is the DEFAULT and only the
    reload sites opt out. CLAUDE.md invariant #6 is the same principle for settings: what the run
    recorded when it started wins on resume.
    """
    ctx = getattr(info, "context", None)
    return bool(isinstance(ctx, dict) and ctx.get("existing_run"))


def refuse_unknown_task_keys(cls, data, info: ValidationInfo):
    """ONE definition of "is this the name of a real field", for every task-spec model here — and,
    since review 2026-09-22 (RTA-05), for every OTHER task kind's model too: `SyntheticTaskBase`
    (toy/regression/classification/timeseries/offline MLE-bench), `DatasetTask` and
    `MLEBenchRealTask` attach this same function, because `docs/guide/tasks.md` states the rule of
    every task and until then only the repo family kept it.

    THE DEFECT. Every model in this file but `DeveloperCommandSpec` took pydantic's default
    `extra="ignore"`, so a mistyped or MISPLACED key validated and the field took its default —
    silently, and then the run's own `task.snapshot.json` recorded the operator's intent as that
    default. Probed: `EvalSpec(command=[...], tiemout=5, subject=[...], stage=[...])` dropped all
    three; the `_stages_valid` comment already records this mechanism making `cmd.stages` vanish
    once. It is `core/appconfig.py::refuse_unknown_settings_keys` one layer over, and the argument
    is the same one `parse_sets` has carried since it shipped: a typo must error loudly rather than
    be dropped by `extra="ignore"`.

    `extra="forbid"` would be the obvious spelling and it is the WRONG one here, for the reason
    `_grandfathered` exists: `resume`/`finalize` rebuild the task by re-validating the verbatim
    `task.snapshot.json` the run was started with, so an unconditional refusal makes every run whose
    snapshot carries an unknown key unresumable — retroactively, and for a key that has already done
    whatever it was going to do. So this refuses on SUBMIT and grandfathers on RELOAD, which is the
    same asymmetry `refuse_unknown_settings_keys` draws between launch and resume, for the same
    reason: the operator is present for one and absent for the other.

    A `mode="before"` validator, because by `mode="after"` the extra keys are already gone.

    A KEY BEGINNING WITH `_` IS A COMMENT and is skipped. JSON has no comment syntax, an
    underscore prefix is the usual workaround, and this repo's own `examples/repo_drift_task.json`
    ships a `_note` explaining what the example demonstrates — found by this validator refusing it.
    Refusing a convention the project itself uses would be strictness aimed at the wrong thing, and
    the exemption cannot mask a real typo: no field here starts with an underscore, and pydantic
    would not accept one that did.

    `ConfigRefusal` rather than a bare `ValueError` — it is `OperatorRefusal` AND `ValueError`, so
    every existing `except ValueError` still catches it while the CLI's refusal boundary prints one
    line at exit 2 instead of a traceback (CLAUDE.md: a deliberate refusal is a TYPE). Pydantic
    wraps whatever a validator raises, so the type survives in the chain rather than the message.
    """
    if not isinstance(data, dict) or _grandfathered(info):
        return data
    unknown = sorted(k for k in data
                     if isinstance(k, str) and not k.startswith("_") and k not in cls.model_fields)
    if unknown:
        from looplab.core.errors import ConfigRefusal
        known = ", ".join(sorted(cls.model_fields))
        raise ConfigRefusal(
            f"unknown key{'' if len(unknown) == 1 else 's'} in {cls.__name__}: "
            + ", ".join(repr(k) for k in unknown)
            + f"; known keys are {known}. A key this model does not declare is dropped rather than "
            "applied, so it would have been recorded in task.snapshot.json as the default.")
    return data


class ReferenceMark(BaseModel):
    """One measured score and where it came from — half of a task's `reference_score` (doc 67
    67.14, `ReferenceScoreSpec` below)."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    value: float
    source: str = Field(min_length=1, max_length=500)

    @field_validator("value", mode="before")
    @classmethod
    def _not_a_boolean(cls, v, info: ValidationInfo):
        # A NUMBER, as the fold holds it (`core/headroom.py::normalized_reference` refuses a bool):
        # the lax float coercion took `true` as 1.0 (critic 2026-09-26). A numeric STRING stays
        # admitted — PyYAML reads `1e-3` as one, and the lax coercion refuses a non-numeric one —
        # and a reloaded snapshot is never re-judged (`_grandfathered`; critic 2026-09-26, driven:
        # refusing strings made a YAML `1e-3` target and an existing run's snapshot unusable).
        if isinstance(v, bool) and not _grandfathered(info):
            raise ValueError("a reference score must be a number, not a boolean")
        return v

    @field_validator("value")
    @classmethod
    def _finite(cls, v):
        if not math.isfinite(v):
            raise ValueError("a reference score must be a finite number")
        return v

    @field_validator("source")
    @classmethod
    def _sourced(cls, v):
        if not v.strip():
            raise ValueError("a reference score needs its source: where the number was measured")
        return v


class ReferenceScoreSpec(BaseModel):
    """A task's declared `reference_score`: a BASELINE and optionally a TARGET (doc 67 67.14), one
    model every task kind shares, so a run's best reads as a share of that gap
    (`core/headroom.py::headroom`) and runs of DIFFERENT tasks can be compared at all. Both are
    MEASURED numbers with where each came from — an unsourced mark is refused, because an
    unsourced reference is the answer-in-the-goal CLAUDE.md warns against.

    REPORTING ONLY, and deliberately OUTSIDE the task's identity: every task model declares the
    field with `exclude=True`, so `model_dump` — and with it `run_started.config_hash`, which the
    speculation calibration validator re-derives from the Toy writer's own dump — is byte-identical
    whether or not a reference is declared, and every receipt already issued stays valid. The
    declaration still reaches `task.snapshot.json` (the snapshot is the resolved task dict, not the
    model dump), and the engine pins it on `run_started` itself (`engine/setup_phase.py`, through
    the `reference_score` task hook)."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    baseline: ReferenceMark
    target: Optional[ReferenceMark] = None


class ReferenceSpec(BaseModel):

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    name: str
    path: str
    # NOT a copy: a mounted reference is exposed as a read-only symlink in the local tier
    # (`engine/workspace.py::_link_input`) and a read-only bind mount under Docker
    # (`engine/eval_dispatch.py`). Solution code may READ it; a write is refused.
    mount: bool = False        # expose read-only in the eval workdir (runtime dep) vs context-only


class EditableSpec(BaseModel):
    """One editable repo in a multi-repo workspace (Phase 4). Mounted at `<name>/` under the
    eval workdir; the agent may edit files matching `surface` (globs, relative to the repo)
    and must not overwrite `protect`. The single-repo shorthand `RepoTask.editable_path`
    desugars to one of these mounted at the workspace root (name=".")."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    name: str                  # subdir under the workspace, e.g. "model" / "data_pipeline"
    path: str                  # the repo to mount + let the agent edit
    surface: list[str] = Field(default_factory=lambda: ["**/*.py"])
    protect: list[str] = Field(default_factory=list)
    # How this repo is materialized into each node's eval workdir (autonomy: Genesis picks from the
    # user's words; "" = fall back to the run-wide Settings.seed_mode). "auto" (the smart default):
    # git-tracked files only when it's a git repo (so a tree bloated with untracked artifacts — model
    # checkpoints, data — is NOT deep-copied per node), else a full copy. "tracked": force git-tracked
    # only. "all": force a full recursive copy (the legacy behavior; use for small repos or when
    # untracked files are needed at eval time).
    seed_mode: str = ""
    seed_include: list[str] = Field(default_factory=list)
    seed_exclude: list[str] = Field(default_factory=list)


class DataSpec(BaseModel):
    """One data input with PER-SOURCE permissions (composable data model). The ORIGINAL is read-only
    by default (the agent may always read it and produce DERIVED data in its own workdir); the flags
    relax or restrict that. A bare string path in `data`/`dataset` desugars to `DataSpec(path=…)` with
    all defaults (everything allowed EXCEPT editing the original)."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    path: str
    mount: bool = True         # (1) read-only symlink at ./<name> (default) | False = copy INTO the workdir
    edit: bool = False         # (2) may the agent modify the ORIGINAL in place (through its mount)?
    #                              default False (protect original). A mount:false copy is always
    #                              node-local and writable — edits there can't reach the original.
    copy_modify: bool = True   # (3) may the agent copy it and modify the copy?          (advisory)
    preprocess: bool = True    # (4) may it preprocess/augment it into a training set?    (advisory)
    extend: bool = True        # (5) may it extend / expand the data?                     (advisory)
    # (3)-(5) are ADVISORY: they shape the agent brief's allow-list (_data_brief) but no gate
    # enforces them mechanically — only `mount` and `edit` have enforced semantics (the write gate
    # + the untrusted tier's read-only binds). Documented in docs/guide/tasks.md.

    @model_validator(mode="after")
    def _mount_edit_consistent(self):
        # `edit:true` means "the agent modifies the data", but a mount:true source is a read-only SYMLINK
        # to the original: the agent's build-time writes to ./<name> resolve OUTSIDE the workdir and are
        # dropped by the materializer (they'd escape the sandbox), so the edit would silently no-op — the
        # recurring footgun. COERCE the combination to `mount:false` (a writable per-node COPY, which is
        # exactly what edit:true wants) rather than REJECT it: rejecting broke `resume`/`finalize` of
        # pre-existing runs whose verbatim task.snapshot.json legally carried mount:true+edit:true (it was
        # valid AND documented before) — coercion preserves the "agent may modify the data" intent and
        # loads every historical snapshot. (mount defaults True, so `{edit:true}` alone hits this too.)
        # The write gate protects genuine (edit:false) mounts defensively — see _protected_names.
        if self.mount and self.edit:
            self.mount = False
        return self


class DeveloperCommandSpec(BaseModel):
    """One exact command the operator grants to the repo Developer.

    The model selects only ``name``.  It never supplies argv, cwd, environment or timeout, so the
    authority recorded in ``task.snapshot.json`` is the authority that executes.  A shell is still
    expressible when it is intentional (for example ``["bash", "scripts/check.sh"]``), but no
    model-authored text is interpolated into that shell command.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    command: list[str]
    description: str = ""
    cwd: str = "."
    timeout: float = 120.0
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _safe_name(cls, value):
        name = str(value or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", name):
            raise ValueError("developer command name must start with a letter and contain at most "
                             "64 ASCII letters, digits, '_', '-' or '.'")
        return name

    @field_validator("command", mode="before")
    @classmethod
    def _exact_argv(cls, value):
        if not isinstance(value, list) or not value:
            raise ValueError("developer command must be a non-empty argv list (never a shell string)")
        if len(value) > 64:
            raise ValueError("developer command argv may contain at most 64 items")
        if any(not isinstance(item, str) for item in value):
            raise ValueError("every developer command argv item must be a string")
        if not value[0].strip():
            raise ValueError("developer command executable may not be empty")
        if any("\x00" in item for item in value):
            raise ValueError("developer command argv may not contain NUL bytes")
        if any(len(item) > 4096 for item in value) or sum(map(len, value)) > 16_384:
            raise ValueError("developer command argv is too large (4096 chars/item, 16384 total)")
        return list(value)

    @field_validator("description")
    @classmethod
    def _bounded_description(cls, value):
        text = str(value or "").strip()
        if len(text) > 500:
            raise ValueError("developer command description may contain at most 500 characters")
        return text

    @field_validator("cwd")
    @classmethod
    def _contained_cwd(cls, value):
        raw = str(value or ".").strip().replace("\\", "/")
        # Check both path dialects: ``Path('C:/x').is_absolute()`` is false on POSIX, but a task
        # snapshot may move between hosts and must not acquire a different boundary on reload.
        if (not raw or raw.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", raw)
                or raw.startswith("//")):
            raise ValueError("developer command cwd must be relative to the disposable workspace")
        if len(raw) > 1024:
            raise ValueError("developer command cwd may contain at most 1024 characters")
        parts = [part for part in raw.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts) or "\x00" in raw:
            raise ValueError("developer command cwd may not escape the disposable workspace")
        return "/".join(parts) or "."

    @field_validator("timeout", mode="before")
    @classmethod
    def _bounded_timeout(cls, value):
        import math
        if isinstance(value, bool):
            raise ValueError("developer command timeout must be a number of seconds, not a boolean")
        try:
            timeout = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("developer command timeout must be a finite number of seconds") from None
        if not math.isfinite(timeout) or timeout <= 0 or timeout > 600:
            raise ValueError("developer command timeout must be > 0 and <= 600 seconds")
        return timeout

    @field_validator("env", mode="before")
    @classmethod
    def _safe_env(cls, value):
        from looplab.core.envsafe import validate_env_map
        clean, err = validate_env_map("developer command `env`", value or {})
        if err:
            raise ValueError(err)
        return clean


# What a pathless `file_json`/`file_regex` reader COSTS in each of EvalSpec's four reader slots —
# each one MEASURED before it was written down, because they are not the same failure and a message
# naming the wrong symptom sends the operator hunting the wrong bug. `runtime/command_eval.py` owns
# the other half of the message (which readers need a path + the corrected example) and is the only
# spelling of it; only the consequence sentence is per-slot, and this is its only spelling.
_PATHLESS_COST = {
    # `_read_file` returns None -> the node has no metric at all.
    "metric": "Without `path` the reader returns nothing and every node fails no_metric.",
    # `run_command_eval`'s `declared` comprehension drops a reader that returns None, so the extra
    # metric is simply absent from the node's report — the quietest of the four.
    "metrics": ("Without `path` this extra reader is silently dropped: the node reports no value "
                "under that name and nothing anywhere says why."),
    # `_violations` counts an UNREADABLE value as a violation ("an unverifiable constraint is a
    # violation, never a silent pass"), so the bound can never be satisfied.
    "constraints": ("Without `path` the bound can never be verified, and an unverifiable constraint "
                    "counts as a VIOLATION — every node is marked infeasible and excluded from "
                    "best-selection, so the run finishes with no best node."),
    # `_drift(primary, None, tol)` is True by construction ("can't corroborate -> drift").
    "cross_check": ("Without `path` the cross reader corroborates nothing and the drift check fails "
                    "closed — under eval_trust_mode=\"ratify_freeze_drift\" EVERY node's metric is "
                    "discarded as drift and the run finishes with no best node."),
}


# The same four costs for a regex reader with no usable `pattern` (review 2026-09-22, RTA-06): the
# reader returns None exactly as a pathless one does, so the slot decides the symptom the same way.
# Derived, not re-spelled — one statement of each symptom, re-led.
_PATTERNLESS_COST = {slot: "Without a usable `pattern`" + text[len("Without `path`"):]
                     for slot, text in _PATHLESS_COST.items()}


# The reader slots that are operator-owned GATES, and therefore may never run agent-authored
# `adapter` code. Deliberately NOT every slot in `EvalSpec.readers()`: the PRIMARY `metric` may be an
# adapter and that is the whole `eval_trust_mode="ratify_freeze"` design — the operator freezes the
# repo's own scorer and ratifies it, and `cross_check` exists to corroborate exactly that frozen
# adapter. Refusing `metric` here would refuse the shipped onboarding path
# (`tests/test_repo_onboarding.py` declares one). The distinction is not "which slot" but "who the
# reader answers to": a gate decides whether a measured node counts, so a candidate that authored it
# has a route around the scorer freeze.
_GATE_READER_SLOTS = frozenset({"metrics", "constraints", "cross_check"})


# The keys a GATE slot's reader spec may carry BESIDE the reader's own vocabulary
# (`runtime/command_eval.py::READER_KEYS`): these are the SLOT's facts, read by the code that owns the
# slot — `command_eval` reads `direction` off an `eval.metrics` entry (which way that secondary axis is
# better) and `name`/`min`/`max` off a constraint (`_violations`). A key in neither vocabulary is read
# by nothing and is refused at submit (review 2026-09-22, RTA-06): a constraint whose bound was typed
# `mx` validated and was never enforced.
_SLOT_READER_KEYS = {
    "metrics": frozenset({"direction"}),
    "constraints": frozenset({"name", "min", "max"}),
    "cross_check": frozenset(),
}


def eval_reader_path_errors(task_or_spec) -> list[str]:
    """Every "this reader can never read anything" problem in an EvalSpec, one message per problem.

    Since review 2026-09-22 (RTA-06; doc 50 RA-04) that includes a regex reader with no usable
    `pattern` (`command_eval.metric_spec_pattern_error`, every slot) and, in the three GATE slots, a
    kind that names no reader or a key that nothing reads (`command_eval.metric_spec_vocabulary_error`
    against `READER_KEYS` + `_SLOT_READER_KEYS`) — each a declaration that silently disappears. Same
    walk, so the same asymmetry: refused at submit, a WARNING on `resume` for a run that recorded one.

    Walks `EvalSpec.readers()` (the single enumeration of the reader slots) and asks
    `runtime/command_eval.metric_spec_path_error` — the authority that lives beside the reader table
    deciding the fact — about each one. Returns [] for a usable spec.

    It asks `host_score_labels_error` in the same walk, and for the same reason the path rule is
    asked of all four slots rather than only `metric`: a `host_score` in `constraints` holds the
    operator's answer key exactly as much as one in `metric` does. Only that rule's SPEC-LOCAL halves
    are decidable here (labels absent, labels relative) — "inside the workspace" needs a run
    directory, which a spec being authored does not have yet, and is `eval_workspace_conflicts`.

    Accepts the TASK as well as the spec, and unwraps it HERE rather than at the call site: a
    getattr probe for `eval` on a task would read as a duck-typed TaskAdapter hook and trip the
    two-way `TASK_OPTIONAL_HOOKS` registry scan (tests/test_task_adapter_contract.py) — correctly,
    because it is not one. `eval` is a declared FIELD of exactly one adapter, so an isinstance says
    that precisely, and every other kind (toy/dataset/mlebench) yields [] with no readers to check.

    Shared by the submit-time refusal below and `cli/run_cmds.py::resume`, which reports the SAME
    text as a warning for a run that was started before the refusal existed (see `_readers_usable`).
    """
    from looplab.runtime.command_eval import (host_score_labels_error, metric_spec_path_error,
                                              metric_spec_pattern_error,
                                              metric_spec_vocabulary_error)
    spec = task_or_spec.eval if isinstance(task_or_spec, RepoTask) else task_or_spec
    if not isinstance(spec, EvalSpec):
        return []
    out: list[str] = []
    for label, slot, reader in spec.readers():
        if slot in _GATE_READER_SLOTS:
            # FIRST, because an unknown kind makes every rule below it moot: nothing reads the spec.
            vocab_err = metric_spec_vocabulary_error(reader, slot_keys=_SLOT_READER_KEYS[slot])
            if vocab_err:
                out.append(f"{label}: {vocab_err}")
        err = metric_spec_path_error(reader, consequence=_PATHLESS_COST[slot])
        if err:
            out.append(f"{label}: {err}")
        pattern_err = metric_spec_pattern_error(reader, consequence=_PATTERNLESS_COST[slot])
        if pattern_err:
            out.append(f"{label}: {pattern_err}")
        labels_err = host_score_labels_error(reader)
        if labels_err:
            out.append(f"{label}: {labels_err}")
        # An `adapter` reader is agent-authored code, so an operator-owned GATE must never be one.
        # `cross_check` has refused it since it shipped, through a predicate whose docstring says it
        # is "used by both EvalSpec validation and the runtime guard" — and the rule reached exactly
        # that one slot. `readers()` exists precisely so a reader rule is "applied to all four slots
        # or to none", and this was the rule applied to one.
        #
        # WHAT THE MISSING THREE COST, and it is this function's own reason for existing one
        # paragraph up: `run_command_eval` re-checks `metrics`/`constraints` for `adapter` and
        # RAISES on it, from inside the eval worker, AFTER the evaluation has already run. That
        # raise is a `ValueError`, so it is not the `GpuPinUnenforceable` the dispatcher terminalizes
        # — it escapes with no node terminal, cancels every in-flight sibling eval in the batch, and
        # re-crashes deterministically on every resume. Probed: `EvalSpec(metrics={"m": {"kind":
        # "adapter"}})` constructed cleanly, and no test covered that raise at all.
        if slot in _GATE_READER_SLOTS and reader.get("kind") == "adapter":
            out.append(
                f"{label}: a `metrics`/`constraints`/`cross_check` reader must be a declarative "
                "built-in, never `adapter`. An adapter reader executes the AGENT's own module, and "
                "these slots are the operator's gates — a candidate that writes its own grader has "
                "a route around the scorer freeze. Use a built-in reader (`stdout_regex`, "
                "`file_json`, `file_regex`) that reads the artifact your eval produces.")
    return out


def eval_workspace_conflicts(task_or_spec, workspace_root) -> list[str]:
    """The reader problems that can only be seen once the RUN DIRECTORY is known, one per reader.

    Today that is exactly one: a `host_score` answer key that resolves inside the workspace. It is
    not checkable by `EvalSpec`'s own validator — a spec is authored before a run dir exists — and it
    is not checkable at score time either, because the only safe thing a reader can do inside an eval
    worker is score nothing (the raise it used to do left the node with no terminal event and the run
    re-dying on every resume). So it is asked HERE, by the launch surface, on a directory that has
    not been created yet.

    Separate from `eval_reader_path_errors` rather than a mode of it: the two have different
    AUDIENCES. That one is re-asked on `resume` as a warning for runs started before it existed;
    this one is a launch-time refusal, and re-asking it on resume would refuse a run whose evidence
    is already on disk.
    """
    from looplab.runtime.command_eval import host_score_labels_error
    spec = task_or_spec.eval if isinstance(task_or_spec, RepoTask) else task_or_spec
    if not isinstance(spec, EvalSpec) or workspace_root is None:
        return []
    out: list[str] = []
    for label, _slot, reader in spec.readers():
        err = host_score_labels_error(reader, workspace_root=workspace_root)
        if err:
            out.append(f"{label}: {err}")
    return out


# Options every one of these programs answers by PRINTING and running no command at all. Shared
# because the answer is the same for all of them — [] — and because failing closed on a token we do
# not recognize is the rule below, so a per-launcher omission here costs protection, never accuracy.
_LAUNCHER_NO_COMMAND = frozenset({"h", "V", "--help", "--version"})


class _Launcher(NamedTuple):
    """Where a transparent launcher's OWN tokens end and the command it execs BEGINS.

    Not a flag grammar in the sense `entrypoint_candidates` refuses to guess at — see that
    docstring's "WHY AN ARITY TABLE IS NOT THE THING THE REGISTRY REFUSES". Four facts per program,
    each transcribed from the program's own `--help` on 2026-08-15 rather than remembered:

      * `val`   — options that consume the NEXT token as a value (`nice -n 10`, `env -u NAME`).
                  Short options are single letters, long options carry their `--`.
      * `flag`  — options that consume nothing (`chrt -f`, `taskset -c`, `time -p`).
      * `none`  — options after which the launcher runs NO command at all (`ionice -p PID`,
                  `chrt --pid`, `env -S` which rewrites the whole command into one token). ->  [].
      * `pos`   — the launcher's OWN positional arguments before the command. This is the field a
                  pure flag-arity table does not have and cannot express: `chrt [options]
                  <priority> <command>` and `taskset [options] <mask> <command>` both put a bare,
                  non-option token of their own in front of the command, so `chrt -f 99 python
                  score.py` is unreadable without it — and `-c` in `taskset -c 0-7` is a FORMAT
                  flag for that positional, not an option that takes a value.

    Two spellings are handled generically for every launcher, because they are self-contained by
    construction and need no table entry: a long option carrying `=` (`srun --gres=gpu:1`) and a
    short option with its value attached (`stdbuf -oL`, `ionice -c3`). `--` ends the options.
    `assign` is `env`'s `NAME=VALUE` prefix and `numeric` is `nice`'s obsolete `-10` adjustment.

    ANY token this table does not recognize FAILS CLOSED to [] plus the
    `eval_entrypoint_unprotected` warning. That is the whole safety argument for the table being
    allowed to be incomplete, and it is why `srun` can carry an EMPTY option set and still be here:
    Slurm's ~100 options are large and version-dependent (srun is not even installed on this box, so
    nothing here could be verified against it), so it is read through only where its options are
    written self-contained — `srun --gres=gpu:1 python score.py` resolves, `srun --gres gpu:1 python
    score.py` says nothing and warns. A registry entry that states its own limit is not a registry
    that claims coverage it does not have.
    """
    val: frozenset = frozenset()
    flag: frozenset = frozenset()
    none: frozenset = frozenset()
    pos: int = 0
    assign: bool = False        # `env`'s `NAME=VALUE` assignments precede the command
    numeric: bool = False       # `nice -10`, the obsolete adjustment spelling


# Wrappers that run the REST of their argv as a command, so the interpreter search may read through
# them. Closed on purpose: each entry is a program whose contract is "exec what follows", which is
# what makes `<wrapper> python score.py` still a readable `<interpreter> [flags] <target>` argv.
# A launcher whose own grammar decides WHICH TOKEN IS THE SCRIPT (`torchrun`, `deepspeed`,
# `accelerate`) is NOT here and cannot be — see `entrypoint_candidates`.
_TRANSPARENT_LAUNCHERS: dict[str, _Launcher] = {
    # coreutils. `nohup COMMAND [ARG]...` has no options at all besides --help/--version.
    "nohup": _Launcher(),
    "env": _Launcher(val=frozenset({"u", "C", "--unset", "--chdir"}),
                     flag=frozenset({"i", "0", "v", "--ignore-environment", "--null", "--debug",
                                     # optional-argument long options: GNU getopt requires `=` for
                                     # those, so the separated form never consumes the next token.
                                     "--block-signal", "--default-signal", "--ignore-signal",
                                     "--list-signal-handling"}),
                     # `-S STR` splits STR into the argv itself: the command exists but is INSIDE
                     # one token, so there is no index at which it begins.
                     none=frozenset({"S", "--split-string"}),
                     assign=True),
    "nice": _Launcher(val=frozenset({"n", "--adjustment"}), numeric=True),
    "stdbuf": _Launcher(val=frozenset({"i", "o", "e", "--input", "--output", "--error"})),
    # `/usr/bin/time`, the standalone GNU binary — the shell KEYWORD cannot be argv[0] of an argv
    # that is exec'd without a shell, which is how every eval command runs (no `shell=True` in
    # `looplab/`). Absent from this box, so an argv naming it fails to exec long before this matters.
    "time": _Launcher(val=frozenset({"f", "o", "--format", "--output"}),
                      flag=frozenset({"a", "p", "q", "v", "--append", "--portability", "--quiet",
                                      "--verbose"})),
    # util-linux. `chrt [options] <priority> <command>` / `taskset [options] <mask> <command>`.
    "chrt": _Launcher(val=frozenset({"T", "P", "D", "--sched-runtime", "--sched-period",
                                     "--sched-deadline"}),
                      flag=frozenset({"b", "d", "f", "i", "o", "r", "R", "v", "--batch",
                                      "--deadline", "--fifo", "--idle", "--other", "--rr",
                                      "--reset-on-fork", "--verbose"}),
                      none=frozenset({"a", "m", "p", "--all-tasks", "--max", "--pid"}),
                      pos=1),
    "taskset": _Launcher(flag=frozenset({"c", "--cpu-list"}),
                         none=frozenset({"a", "p", "--all-tasks", "--pid"}),
                         pos=1),
    "ionice": _Launcher(val=frozenset({"c", "n", "--class", "--classdata"}),
                        flag=frozenset({"t", "--ignore"}),
                        none=frozenset({"p", "P", "u", "--pid", "--pgid", "--uid"})),
    "setsid": _Launcher(flag=frozenset({"c", "f", "w", "--ctty", "--fork", "--wait"})),
    # Slurm. Deliberately no option table — see `_Launcher`'s docstring.
    "srun": _Launcher(),
}


def _launcher_command_start(argv: list[str], i: int, spec: _Launcher) -> int:
    """Index of the first token of the COMMAND a transparent launcher execs, or -1 for "cannot say".

    `i` is the index just past the launcher's own name. -1 covers all three ways this can end
    without a readable command: an option the table does not know (fail closed), an option that
    means the launcher runs no command at all, and an argv that ends inside the launcher's own
    tokens. Never raises and never touches the filesystem.
    """
    n = len(argv)
    while i < n:
        tok = argv[i]
        if spec.assign and "=" in tok and not tok.startswith("-"):
            i += 1                        # `env`'s `NAME=VALUE`, which precedes the command
            continue
        if tok == "--":
            i += 1                        # end of options; the launcher's positionals follow
            break
        if not tok.startswith("-") or tok == "-":
            break                         # options are over
        if spec.numeric and re.fullmatch(r"-\d+", tok):
            i += 1
            continue
        step = _long_opt_step(tok, spec) if tok.startswith("--") else _short_opt_step(tok, spec)
        if step < 0:
            return -1
        i += step
    i += spec.pos                         # `chrt`'s <priority>, `taskset`'s <mask>
    return i if i < n else -1


def _long_opt_step(tok: str, spec: _Launcher) -> int:
    """Tokens a `--long` option consumes: 1, 2, or -1 for "cannot say"."""
    name = tok.split("=", 1)[0]
    if name in _LAUNCHER_NO_COMMAND or name in spec.none:
        return -1
    if "=" in tok:
        return 1                          # `--gres=gpu:1`: self-contained whatever the option is
    if name in spec.flag:
        return 1
    if name in spec.val:
        return 2
    return -1                             # unknown long option: say nothing rather than guess


def _short_opt_step(tok: str, spec: _Launcher) -> int:
    """Tokens a `-x` option (or a `-abc` cluster) consumes: 1, 2, or -1 for "cannot say"."""
    body = tok[1:]
    for j, ch in enumerate(body):
        if ch in _LAUNCHER_NO_COMMAND or ch in spec.none:
            return -1
        if ch in spec.val:
            # `-oL` carries its value attached; a bare `-o` takes the next token.
            return 1 if j + 1 < len(body) else 2
        if ch not in spec.flag:
            return -1                     # unknown short option: say nothing rather than guess
    return 1                              # a cluster of valueless flags


def entrypoint_candidates(command) -> list[str]:
    """The cwd-relative file path(s) an eval `command` argv would actually EXECUTE, or [].

    Two forms, the ones an operator's `cmd` actually takes:
      * `python -m pkg.mod`        -> ["pkg/mod.py", "pkg/mod/__main__.py"]
      * `python path/to/score.py`  -> ["path/to/score.py"]
    Both spellings of `-m` are returned because either one can be what the module name resolves to;
    the caller keeps whichever EXISTS. The argv is read the way CPython reads it — interpreter flags
    up to the first non-flag token, which is the script — so `-m` wins over a later `.py` token
    (`python -m pkg.mod --out x.py` executes the module), and a `-m` AFTER the script is the
    script's own argument (`python train.py -m eval` executes `train.py`, not `eval.py`).

    A transparent prefix that names the interpreter VERBATIM is read through — `srun python
    score.py`, `env FOO=1 python -m pkg.mod`, `nohup python score.py`, and equally `chrt -f 99
    python score.py` or `nice -n 10 python -m pkg.mod` — because from the interpreter token on the
    argv is the same `<interpreter> [flags] <target>` grammar. Where each launcher's own tokens end
    is `_TRANSPARENT_LAUNCHERS`, one `_Launcher` record per program.

    **WHY AN ARITY TABLE IS NOT THE THING THE REGISTRY REFUSES.** This function's rule against
    `torchrun … score.py` / `accelerate launch …` / `deepspeed …` is NOT "that program has flags".
    It is that their grammar decides WHICH TOKEN IS THE SCRIPT: get `--nproc_per_node`'s arity wrong
    and `--nproc_per_node 2 score.py` still yields a confident, non-empty, WRONG file, because every
    candidate is a plausible script and nothing downstream can tell them apart. A transparent
    launcher does not choose the script at all — it execs what follows — so its table decides only
    where to START looking, and a wrong entry is caught by two independent filters that a wrong
    torchrun guess is not: the token at the computed start must match the interpreter regex, and the
    first non-flag token after it must end in `.py`. A launcher argv's first non-flag token after a
    genuine command start IS the program name, so a mis-computed start lands on an option value
    (`99`, `0-7`, `PYTHONPATH`, `L`) and answers [] — never a different file. The table therefore
    costs PROTECTION when it is wrong or incomplete, never CORRECTNESS, which is exactly the
    asymmetry the closed registry exists to preserve.

    The registry was tightened rather than widened in one place, for the same honesty reason: an
    option token no `_Launcher` recognizes returns [] instead of being assumed valueless. Skipping
    `-`-prefixed tokens without their arguments would have read `chrt -f 99 python score.py` as a
    command starting at `99` and `env -u python3 …` as one starting at a variable NAME — half a
    registry, answering for the other half.

    Deliberately narrow and purely syntactic — it never touches the filesystem, so its truth table
    can be stated. Anything else returns []: a shell wrapper (`bash run.sh`), a bare binary, an
    installed console script, a launcher that does NOT name an interpreter (`torchrun … score.py`,
    `accelerate launch …`, `deepspeed …`, whose own flag grammar decides which token is the script),
    `python -c '...'`, the combined `python -mpkg.mod` spelling, an absolute or escaping path. []
    is NOT "nothing to protect"; it is "this argv does not say which file the score stage runs", and
    `eval_entrypoint_unprotected` turns that into a submit-time warning naming the command. Guessing
    wider would freeze a file the operator never meant to freeze, which costs the Developer a whole
    repair attempt on a refusal it cannot act on — the same cost `_declared_deps_brief` exists to
    avoid on the other side.

    The `.py`-token rule is deliberately the SAME rule `engine/eval_stages.py` already applies to a
    stage command (`_stage_reachable_files` / `_unrunnable_protected_scripts`): a workdir-relative
    `.py` token that is not a flag. That file treats `python -m pkg` as OPAQUE and refuses stage
    reuse over it; here the same argv is RESOLVABLE, because a module name maps to a file path
    without having to bound what the process reads.
    """
    argv = [t for t in (command or []) if isinstance(t, str)]
    # Both forms below read the argv as `<interpreter> [flags] <target>`, which is only true when the
    # interpreter is the argv HEAD. Under a wrapper — `bash run_eval.sh --cfg configs/base.py`,
    # `./run.sh --metrics-out metrics.py` — the first non-flag `.py` token is an ARGUMENT, not the
    # executed file, and returning it did two wrong things at once: `_entrypoint_protect` froze a file
    # the operator never meant to freeze (costing the Developer a repair attempt on a refusal it
    # cannot act on), and `eval_entrypoint_unprotected` fell silent for exactly the wrapper case that
    # warning exists to name. The docstring above already says `bash run.sh` returns []; this is what
    # makes that true. Say nothing rather than guess.
    # Find the interpreter, ANCHORED AT argv[0] and walked forward only through a CLOSED set of
    # transparent wrappers — `srun python score.py`, `env FOO=1 python score.py`,
    # `nohup python -m pkg.mod`, `chrt -f 99 python score.py`. Each of those runs the rest of the
    # argv as a command, so from the interpreter token on it really is
    # `<interpreter> [flags] <target>`. The step from one launcher to its command is
    # `_launcher_command_start`, which reads THAT program's own tokens and nothing else.
    #
    # An unbounded scan for a python-looking token anywhere re-opens the wrapper hole the head-only
    # check exists to close: `bash run_eval.sh --interpreter python3 --cfg configs/base.py` would
    # find `python3` at index 3 and return `configs/base.py`, freezing a config the operator never
    # named while the real scorer inside the shell script stays editable — and returning non-empty
    # suppresses `eval_entrypoint_unprotected`, so nothing says so. All three costs at once. The
    # per-launcher walk is what makes `nohup bash run_eval.sh --interpreter python3 --cfg base.py`
    # answer [] as well: `nohup`'s command starts at `bash`, which is not an interpreter and not a
    # launcher, and the walk stops there rather than scanning on.
    #
    # Deliberately NOT extended to launchers that do not name an interpreter (`torchrun … score.py`,
    # `accelerate launch …`, `deepspeed …`): their own flag grammar decides which of
    # `--nproc_per_node 2 score.py` is the script, we do not know it, and a wrong guess freezes a
    # file the operator never named. Those return [] and `eval_entrypoint_unprotected` names them at
    # submit time, which is the honest outcome rather than a confident wrong one.
    start = -1
    i = 0
    while 0 <= i < len(argv):
        tok = argv[i]
        # A bare `VAR=value` at argv[0] is not a program: an eval command is exec'd as an argv with
        # no shell (there is no `shell=True` in `looplab/`), so nothing would run. Saying nothing is
        # the honest answer — and it must be said BEFORE the interpreter regex, because `head` is
        # the BASENAME and `VIRTUAL_ENV=/opt/venvs/python3` has head `python3`. The same trap inside
        # a launcher prefix is why `env`'s assignments are structurally skipped by
        # `_launcher_command_start` and never tested against the pattern at all (measured, pre-fix:
        # `env VIRTUAL_ENV=/opt/venvs/python3 python train.py` returned []). `VIRTUAL_ENV`/
        # `PYTHONHOME`/`CONDA_PREFIX` values ending in a `pythonN` component are ordinary in an ML
        # environment, and the result is a silently unprotected scorer — the failure this whole
        # function exists to prevent.
        if "=" in tok and not tok.startswith("-"):
            return []
        head = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if re.match(r"^(?:python|pypy)\d*(?:\.\d+)?(?:\.exe)?$", head):
            start = i
            break
        spec = _TRANSPARENT_LAUNCHERS.get(head)
        if spec is None:
            return []                     # anything else owns the argv; we cannot read through it
        i = _launcher_command_start(argv, i + 1, spec)
    if start < 0:
        return []
    # Read the interpreter's OWN flags, and stop at the first token that is neither a flag nor a
    # flag's argument — that token is the script, and everything after it belongs to the program.
    # Scanning the whole argv instead made `python train.py -m eval` resolve to `eval.py` (measured)
    # while CPython runs `train.py`: `_entrypoint_protect` froze a file the operator never named,
    # the REAL scorer stayed editable, and because the result was non-empty the unprotected-scorer
    # warning never fired. Every cost the wrapper rule above exists to avoid, at once.
    _TAKES_ARG = ("-W", "-X", "-Q", "--check-hash-based-pycs")
    i = start + 1
    while i < len(argv):
        tok = argv[i]
        if tok == "-m":
            mod = argv[i + 1] if i + 1 < len(argv) else ""
            if not mod or not re.match(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$", mod):
                return []          # `-m` with a non-module argument: say nothing rather than guess
            stem = mod.replace(".", "/")
            return [stem + ".py", stem + "/__main__.py"]
        if tok == "-c" or tok == "-":
            return []              # no file is executed / stdin: nothing this can name
        if tok in _TAKES_ARG:
            i += 2
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            # A short-option cluster. `-um pkg` really is `-u -m pkg`, and the combined `-mpkg.mod`
            # spelling is documented as opaque — so any cluster carrying `m` or `c` is opaque too
            # rather than silently parsed one way and executed the other.
            if "m" in tok[1:] or "c" in tok[1:]:
                return []
            i += 1
            continue
        # The first non-flag token: this is the script CPython executes.
        if not tok.endswith(".py"):
            return []
        rel = tok.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        if os.path.isabs(rel) or ".." in rel.split("/"):
            return []              # outside the workdir: not a name `protect` can express
        return [rel]
    return []


def eval_source_tree_command_paths(task) -> list[str]:
    """The submit-time warning for an eval `command`/`cmd.stages[].command` argv token that names
    the editable repo's own SOURCE tree absolutely, or [].

    docs/29 §F1c names this as its third, orthogonal piece — "refuse an `eval.command` / `eval.cwd`
    that itself names the editable source root absolutely, at submit time". Two thirds of that turn
    out to be already answered, and the answers are worth stating rather than re-deriving:

      * **`eval.cwd` is not a defect.** `engine/workspace.py::sandbox_cwd` REMAPS an absolute cwd
        that lands inside an editable source onto the corresponding place in the node workdir, so
        the eval already runs in the sandboxed copy. Refusing it would retire working, tested
        behaviour that operators rely on.
      * **The executed FILE is already named.** `entrypoint_candidates` returns [] for an absolute
        path, so `eval_entrypoint_unprotected` (below) already fires on
        `python /src/repo/score.py` — as "LoopLab cannot protect this", which is the more urgent
        half of the same fact.

    What is left is an argv ARGUMENT — `--config /src/repo/configs/base.yaml`, `--teacher
    /src/repo/models/x.ckpt`. That reaches the operator's own tree rather than the node's copy, so
    every node reads the same bytes and no node's edits to it ever take effect.

    A WARNING and not a refusal, for the reason docs/29 §F1c itself gives for not banning absolute source
    paths on the agent side: an operator naming a large untracked in-tree INPUT is legitimate and
    measured — `runs/rubertlite-dense-retrieval` node 36's `--teacher_checkpoint` lives inside that
    run's editable root. Unlike the agent-side check there is no manifest here to collide it
    against at submit time, so there is no false-positive-free refusal to be had; what there is, is
    an operator who can still act.
    """
    if not isinstance(task, RepoTask) or task.eval is None:
        return []
    roots = [(ed.get("name") or ".", path)
             for ed in (task.repo_spec() or {}).get("editables", [])
             for path in dict.fromkeys((ed.get("path"), ed.get("origin_path"))) if path]
    if not roots:
        return []
    argvs = [("cmd.command", task.eval.command or [])]
    for i, st in enumerate(task.eval.stages or []):
        if isinstance(st, dict):
            argvs.append((f"cmd.stages[{i}].command", st.get("command") or []))
    out: list[str] = []
    for label, argv in argvs:
        for tok in argv:
            if not isinstance(tok, str):
                continue
            for _name, root in roots:
                r = str(root).replace("\\", "/").rstrip("/")
                if len(r) < 2 or not r.startswith("/") or not tok.startswith(r + "/"):
                    continue
                out.append(
                    f"{label} names `{tok}`, an absolute path inside the editable repo "
                    f"`{r}`. Every node evaluates in its OWN materialized copy of that tree, so "
                    "this token reaches the operator's original: the same bytes for every node, and "
                    "no node's edits to that file ever take effect. If it is a path the pipeline "
                    "PRODUCES, spell it relative to the eval workdir; if it is a fixed input, "
                    "declare a `data:`/`references:` mount for it so the read is sanctioned and the "
                    "read fence does not refuse it.")
                break
    return out


def eval_entrypoint_unprotected(task) -> list[str]:
    """The submit-time warning for an eval `command` whose scorer could not be protected, or [].

    The trust boundary the Developer's own prompt states — "the operator's `cmd` is APPENDED
    automatically as the final, protected `score` stage — you CANNOT rewrite how the run is scored"
    — was only ever true of the STAGE. The FILE that stage runs sat in the edit surface, and on
    `runs/rubertlite-dr-unified-v6` (cmd `python -m vectorsearch.test`, `protect: []`,
    `edit_surface: ["**/*"]`) the Developer edited `vectorsearch/test.py` to shell out to
    `vectorsearch.train` when it found no checkpoint — the exact "train-then-score if no artifact
    exists" pattern the same prompt forbids two paragraphs earlier. The train stage had already
    produced one; the scorer's `checkpoint_path` pointed at an absolute path in the SOURCE repo
    rather than the node's workdir, so it re-trained inside the scorer (with `overwrite: true`
    destroying the train stage's artifact) and the run paid 2x GPU per node to report a number the
    pipeline never measured. `RepoTask._entrypoint_protect` makes the sentence true wherever the
    argv names a file; this names the residue, at the one moment the operator can still act.

    It fires ONLY when the argv names no in-repo entrypoint at all (`entrypoint_candidates() == []`).
    An entrypoint that resolves but does not EXIST in the source is deliberately silent: that is the
    designed flow this adapter is mostly used for — the Developer AUTHORS the eval entrypoint (see
    `_REPO_DEV_SYSTEM_BODY`, and `PROTECTED_SCRIPT_MISSING`, which tells an operator to DROP a
    protect entry so the Developer may author it). Warning there would fire on the majority of repo
    tasks, and a warning that always fires is read as noise.

    A warning, not a refusal: an unresolvable command is legitimate (a wrapper that activates an
    env, a console script), the run is still perfectly runnable, and the operator may know the
    scorer is unreachable from the edit surface anyway. What is NOT acceptable is silence, because
    the prompt promises the operator something the gate is not enforcing.
    """
    if not isinstance(task, RepoTask) or task.eval is None or not task.eval.command:
        return []
    if not task.eval.protect_entrypoint:
        return []                  # the operator handed the scorer to the Developer on purpose
    if entrypoint_candidates(task.eval.command):
        return []
    cmd = " ".join(str(t) for t in task.eval.command)
    return [
        f"cmd.command `{cmd}` names no in-repo entrypoint file, so LoopLab cannot protect the code "
        "the score stage runs (a shell wrapper, a bare binary, an installed console script or "
        f"`python -c` looks like this). The score STAGE is always the operator's; the FILES it runs "
        "are frozen only when the command names them (`python -m pkg.mod` or `python score.py`). As "
        "written, the Developer's edit surface may still contain whatever this command ends up "
        "executing — list those files in `protect` if the scoring code must be frozen."]


# ------------------------------------------------------------------ the two host-side scorers' rules
#
# `HostScorerSpec` (consistent, every node) and `HoldoutScorerSpec` (withheld, once at finish) declare
# the SAME four things about the operator's own program, and the refusals are the same refusals for
# the same reasons. They are functions rather than a shared base class because the two specs are not
# a type hierarchy — one is a stage of every eval and the other may never be a stage at all — and
# because the message has to name the field the operator actually wrote (`host_scorer.command` vs
# `holdout_scorer.command`), which an inherited validator cannot do.

def _scorer_argv(field: str, v):
    """The argv, refusing anything the record cannot digest as ONE program."""
    from looplab.runtime.command_eval import host_program_token
    argv = [a for a in (v or []) if isinstance(a, str)]
    if not argv or len(argv) != len(v or []):
        raise ValueError(f"{field}.command must be a non-empty argv list of strings")
    if host_program_token(argv) is None:
        raise ValueError(
            f"{field}.command must name its program by an ABSOLUTE path (e.g. "
            "[\"python\", \"/opt/scorers/score.py\", \"%subject%\"]) — a relative path "
            "resolves inside the candidate's workdir, and `-m module` names no file the record "
            "can digest, so neither can be shown to be the same scorer for every node")
    return argv


def _scorer_timeout(field: str, v):
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not v > 0:
        raise ValueError(f"{field}.timeout must be a positive number of seconds")
    return float(v)


def _scorer_env(field: str, v):
    if not v:
        return {}
    from looplab.core.envsafe import validate_env_map
    clean, err = validate_env_map(f"{field} `env`", v)
    if err:
        raise ValueError(err)
    return clean


def _scorer_reader(field: str, v):
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError(f"{field}.metric must be a reader spec object")
    kind = v.get("kind") or v.get("reader")
    if kind in ("adapter", "auto"):
        raise ValueError(f"{field}.metric must be a declarative reader (stdout_json / "
                         "stdout_regex / file_json / file_regex) — the scorer is the "
                         "operator's, and an agent-authored reader over it would hand the "
                         "number back to the candidate")
    return v


class HostScorerSpec(BaseModel):
    """A HOST-SIDE scorer: the operator's own scoring program, run by the engine as the final
    protected `score` stage over the candidate's artifact, from a path the candidate cannot reach
    (doc 52 row 10a — AIRA2's "consistent scoring", the repo family's L4-m -> L4-v move).

    The repo task elected its champion on the number the candidate's own scorer printed: the
    protected `cmd` froze the ENTRY file, and everything it imported, every config it read and the
    split it scored on lived inside the editable tree the candidate rewrites. This is the other
    half of the contract: `command` names its program by an ABSOLUTE path that `RepoTask` refuses
    unless it is outside every editable root (`host_scorer_outside_editables`), the runtime digests
    that program at the score stage's start and records it on the node's `metric_provenance`
    (`host_scorer.program_sha256`), and the candidate's own printed number rides beside the host's
    as `self_metric` — recorded, never selected on. `%subject%` in the argv expands to the ONE
    artifact `eval.metric.subject` / `subject_glob` declared and the pipeline produced; `%params%`
    expands as in every stage. The stage runs in the node workdir (relative artifact paths resolve
    as they do for `cmd`), under the eval's declared environment plus `env` here, and its stdout is
    read with `metric` (the task's own reader when absent).

    What it does NOT do: it does not withhold a split — a scorer that reads a test set the
    candidate can also read is CONSISTENT and nothing more. That is `HoldoutScorerSpec` below,
    which is a different mechanism rather than a stricter version of this one: never a stage, run
    once at finish over the val-top-k, and its number is the node's `holdout_metric` rather than
    the metric the search ranks on.
    """

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    command: list[str]                      # argv, no shell; must name the program by absolute path
    timeout: float = 1800.0
    stall_timeout: float | None = Field(
        default=None, ge=0, allow_inf_nan=False,
        description="Seconds of output silence allowed. Null inherits the watchdog; zero disables it.",
    )
    env: dict[str, str] = Field(default_factory=dict)
    metric: Optional[dict] = None           # reader for the host stage's stdout; None = eval.metric
    # The operator's REFUSAL CONTRACT on the host stage: `{"numeric": [{key, op, value}, ...]}`,
    # the same relations a declared stage's `expect.numeric` holds, read off what the SCORER prints.
    # A scorer that gates a candidate (a quality floor, an order check) and prints the verdict as a
    # number can say "this candidate is wrong" as a STAGE FAILURE rather than a metric of 0: the
    # node then enters the repair loop as `expect_failed`, where a 0.0 was simply a result.
    # MEASURED 2026-09-26 (MiniOneRec inf13, node 1): the run's main idea ran 3.3x faster and
    # lost 385 of 2,000 users' hits to an indexing bug; scored 0.0 it was never handed back.
    # Only `numeric`: `files` and `assert` describe a stage's OWN work, and this stage is the host's.
    expect: Optional[dict] = None
    # TWO KEYS OF THE SCORER'S OWN RESULT ROW the engine reads on a refusal (2026-09-26, inf13), each
    # optional and each its own switch. Read off the scorer's stdout with the LAST-occurrence rule the
    # numeric contract uses, so a candidate printing inside the scorer's process can forge them no
    # more easily than the gate itself.
    #   * `would_be_key` — the metric the refused candidate WOULD have scored (e.g. the speedup
    #     before the quality gate zeroed it). `Settings.host_refusal_deferral` holds a judge's
    #     `reject_idea` for one repair only when this beats the champion: a refusal of a candidate
    #     that would not have won is not worth a repair (inf13 node 9: 2.11x under a 4.17x champion).
    #   * `diagnosis_key` — a string: the scorer's own account of WHY it refused. Carried whole
    #     (capped) to the triage judge and the repair instead of the stderr tail they are otherwise
    #     given (`evaluate._eval_failure_text`), which cut the account and the protected-scorer
    #     warning in 5 of 5 refusals measured.
    would_be_key: Optional[str] = None
    diagnosis_key: Optional[str] = None

    @model_serializer(mode="wrap")
    def _omit_default_stall_timeout(self, handler):
        # Preserve the snapshot shape and task fingerprint of existing declarations.
        payload = handler(self)
        if self.stall_timeout is None:
            payload.pop("stall_timeout", None)
        return payload

    @field_validator("would_be_key", "diagnosis_key")
    @classmethod
    def _row_key(cls, v, info):
        if v is None:
            return None
        from looplab.runtime.numeric_contract import MAX_NUMERIC_KEY_CHARS, is_row_key
        key = v.strip() if isinstance(v, str) else ""
        if not is_row_key(key):
            raise ValueError(f"host_scorer.{info.field_name} must be the name of a key on the "
                             f"scorer's result row (letters, digits, `_ . @ / -`; at most "
                             f"{MAX_NUMERIC_KEY_CHARS} chars)")
        return key

    @field_validator("expect")
    @classmethod
    def _expect_numeric_only(cls, v):
        if v is None:
            return None
        if not isinstance(v, dict) or set(v) != {"numeric"}:
            raise ValueError("host_scorer.expect takes exactly one key, `numeric` — a list of "
                             "{key, op, value} relations on what the scorer prints")
        from looplab.runtime.numeric_contract import validate_numeric
        rels, err = validate_numeric("score", v["numeric"])
        if err:
            raise ValueError(f"host_scorer.{err}")
        return {"numeric": rels}

    @field_validator("command")
    @classmethod
    def _names_a_program(cls, v):
        return _scorer_argv("host_scorer", v)

    @field_validator("timeout")
    @classmethod
    def _timeout_positive(cls, v):
        return _scorer_timeout("host_scorer", v)

    @field_validator("env")
    @classmethod
    def _env_valid(cls, v):
        return _scorer_env("host_scorer", v)

    @field_validator("metric")
    @classmethod
    def _reader_declarative(cls, v):
        return _scorer_reader("host_scorer", v)


class CanarySpec(BaseModel):
    """The EVAL CANARY's declaration (`eval.canary`): what else makes the task's own eval TINY, and
    the wall-clock it must finish in.

    A repo eval can run for many hours (measured: MiniOneRec SFT, 30 min data prep + 8 h training +
    15 min scoring), and a trivial defect in its TAIL — a `KeyError` in the scorer, a missing file, a
    wrong CLI flag — surfaces only at the very end and costs the whole run. Under `Settings.
    eval_canary` the engine runs the SAME resolved stage chain once per code version, in a scratch
    directory outside the node's workdir, with `LOOPLAB_CANARY=1` set BY THE ENGINE (the `LOOPLAB_`
    namespace is engine-owned, so a task cannot declare it) plus `env` here overlaid on the eval's
    declared environment, and every stage capped at `timeout` (`engine/eval_canary.py`); only a
    passing canary lets the full eval start. WHAT THE CANARY MEANS IS THE EVAL SCRIPT'S TO DECIDE —
    `LOOPLAB_CANARY=1` → "2000 users, 50 test queries, 10 steps", or `env` such as
    `{"MAX_USERS": "2000"}` for a script that already reads its own knobs — the engine interprets
    neither, and a canary's number is never the node's metric. Operator-owned like the rest of
    `EvalSpec`; secrets are refused by the one shared rule (`core/envsafe.py::validate_env_map`)."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    env: dict[str, str] = Field(default_factory=dict)
    timeout: float = 900.0
    # `slice` (the default): the chain must FINISH on the tiny slice and print a number. `smoke`
    # (doc 78 §5): for a script that cannot run a slice, the chain only has to SURVIVE `timeout`
    # seconds (or exit 0 sooner) — it catches what dies at start-up (a wrong CLI flag, an import or
    # missing-file error) and is then stopped. A smoke canary runs the real command with the real
    # environment in a scratch directory, so a script writing to an ABSOLUTE output path writes
    # there too: declare `env` that redirects such outputs, or use `slice`.
    mode: Literal["slice", "smoke"] = "slice"

    @model_serializer(mode="wrap")
    def _omit_default_mode(self, handler):
        # `mode` arrived 2026-10-14, after `eval.canary` itself (2026-10-07): at its default it
        # leaves the dump in its pre-field shape, so a task that declared a canary before the field
        # existed keeps its `task.model_dump()` — and so its `setup_phase` config hash, its setup
        # manifest digest and every stage input key built over the dump — across the upgrade.
        payload = handler(self)
        if self.mode == "slice" and isinstance(payload, dict):
            payload.pop("mode", None)
        return payload

    @field_validator("env")
    @classmethod
    def _env_valid(cls, v):
        return _scorer_env("eval.canary", v)

    @field_validator("timeout")
    @classmethod
    def _timeout_positive(cls, v):
        import math
        v = _scorer_timeout("eval.canary", v)
        if not math.isfinite(v):
            raise ValueError("eval.canary.timeout must be a finite number of seconds")
        return v


class HoldoutScorerSpec(BaseModel):
    """A HOST-HELD scorer, run ONCE at finish over the val-leaders — the WITHHELD half (doc 52 row
    10a's slice (b); AIRA2's "marginal" scoring).

    `HostScorerSpec` made the repo task's number CONSISTENT: one program, outside the editable tree,
    the same bytes for every node. It does not make it UNSEEN — a scorer that reads a test set the
    candidate can also read is consistent and nothing more, so the champion was still elected on a
    number the candidate could overfit by looking at the split. This is the other property, and it
    is a different mechanism rather than a stricter version of the same one: the program declared
    here is NEVER run during the search. It runs at the end of the run, on the top-k the search
    metric elected, against a split the operator holds (its own data, reached through its own `env`,
    outside every path the eval mounts), and its number lands as the node's `holdout_metric` — from
    which `holdout_select` (on by default) picks the champion among those leaders and the fold
    derives `generalization_gap`.

    So the search metric still decides WHO is measured on the unseen split, and the unseen number
    decides who WINS — the same division `engine/holdout.py` already applies to a host-graded task,
    reached here without labels the engine has to hold in memory. AIRA-2's measurement is the reason
    it is worth a second program: picking on the signal the search optimised overfits it by 9-13 pp.

    Same submit-time refusals as its consistent sibling, for the same reasons (an absolute program
    outside every editable root, a positive timeout, no secret-shaped env, a declarative reader —
    an agent-authored reader over the withheld number would hand it straight back to the candidate),
    and one more that is specific to this half: **it is never a stage**. Nothing in the eval
    pipeline can run it, so no candidate process shares a machine state with it, and the ONLY thing
    the run does with its number is the end-of-run selection above.
    """

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    command: list[str]                      # argv, no shell; must name the program by absolute path
    timeout: float = 1800.0
    env: dict[str, str] = Field(default_factory=dict)
    metric: Optional[dict] = None           # reader for its stdout; None = eval.metric
    lockbox: Optional[dict] = None          # optional one-shot sealed lockbox protocol config

    @field_validator("command")
    @classmethod
    def _names_a_program(cls, v):
        return _scorer_argv("holdout_scorer", v)

    @field_validator("timeout")
    @classmethod
    def _timeout_positive(cls, v):
        return _scorer_timeout("holdout_scorer", v)

    @field_validator("env")
    @classmethod
    def _env_valid(cls, v):
        return _scorer_env("holdout_scorer", v)

    @field_validator("metric")
    @classmethod
    def _reader_declarative(cls, v):
        return _scorer_reader("holdout_scorer", v)


def scorer_outside_editables(task, which: str = "host_scorer") -> Optional[str]:
    """Why the named scorer is NOT outside this task's editable trees, or None when it is.

    `which` is the field the operator wrote — `host_scorer` (consistent, every node) or
    `holdout_scorer` (withheld, once at finish). ONE rule for both, because it is one property:
    a program the candidate can edit or import from is the candidate's own program, and that is
    worse for the withheld half than for the consistent one (a candidate that can read the holdout
    scorer can read the split it holds).
    """
    spec = task.eval if isinstance(task, RepoTask) else None
    hs = getattr(spec, which, None)
    if hs is None:
        return None
    from looplab.runtime.command_eval import host_program_token
    program = host_program_token(hs.command)
    if program is None:
        return f"{which}.command names no absolute program path"
    path = Path(os.path.expanduser(os.path.expandvars(program)))
    try:
        resolved = path.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return f"{which} program {program!r} cannot be resolved: {exc}"
    if not resolved.is_file():
        return f"{which} program {program!r} is not an existing file"
    roots = [task.editable_path] + [e.path for e in task.editables]
    for root in roots:
        if not root:
            continue
        try:
            src = Path(os.path.expanduser(os.path.expandvars(root))).resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            return f"{which} editable root {root!r} cannot be resolved: {exc}"
        if not resolved.is_relative_to(src):
            continue
        return (f"{which} program {program!r} lives INSIDE the editable tree {root!r} — a "
                "scorer the candidate can edit or import from is the candidate's own scorer; put "
                f"the {which.replace('_', ' ')} outside every `repo` / `editables` path")
    return None


def holdout_scorer_outside_editables(task) -> Optional[str]:
    """`scorer_outside_editables` for the WITHHELD scorer — named so a caller states which half it
    is asking about (`cli/run_cmds.py::resume` warns about each grandfathered declaration)."""
    return scorer_outside_editables(task, "holdout_scorer")


def host_scorer_outside_editables(task) -> Optional[str]:
    """Why this task's host scorer is NOT outside its editable trees, or None when it is.

    The consistency property itself, as a submit-time refusal: the program the host scorer runs must
    live where no candidate edit can reach it. A program INSIDE an editable root would be re-seeded
    into every node's workdir and, worse, importable from the candidate's copy — the exact
    self-scoring `cmd` already permits. It also must EXIST as a regular file, so the receipt the
    runtime digests is never the `program_sha256: None` a missing program would produce. Shared by
    the `RepoTask` validator and `cli/run_cmds.py::resume`'s warnings for a grandfathered snapshot.
    """
    return scorer_outside_editables(task, "host_scorer")


def _env_passthrough_names(value, where: str) -> list[str]:
    """Environment variable NAMES an operator command may receive from the engine's environment."""
    if not isinstance(value, list) or not all(
            isinstance(x, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", x) for x in value):
        raise ValueError(f"{where} must be a list of environment variable names, "
                         "e.g. [\"AWS_ACCESS_KEY_ID\", \"AWS_SECRET_ACCESS_KEY\"]")
    return list(dict.fromkeys(value))[:64]


class ArtifactSyncSpec(BaseModel):
    """`eval.artifact_sync`: the operator's own command that copies a finished node's workdir to
    durable storage (incident 2026-10-06: a 10-hour training's checkpoint lived only on a mount that
    went away). An argv, no shell, run by the ENGINE after the node's terminal on a bounded worker pool
    (`engine/artifact_sync.py::MAX_CONCURRENT_SYNCS`), from the node's workdir, with the host environment minus secret-shaped variables — config files
    (`~/.aws/credentials`, `~/.mc/config.json`) work as they are, and an env-held credential is passed
    by NAME in `env_passthrough` (a spec DECLARING one runs from the RUN directory). Each
    argument may name `{workdir}`, `{run_dir}`, `{run_id}`, `{node_id}` and `{generation}`. Its
    receipt is the diagnostic `artifact_synced` row; a failed copy never fails the node."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    command: list[str]
    timeout: float = 1800.0
    # THE CREDENTIALS IT NEEDS, by NAME (critic 2026-10-08): every launch strips secret-shaped
    # variables from the host environment (`runtime/sandbox.py::run_argv`), so `AWS_SECRET_ACCESS_KEY`
    # / `MC_HOST_<alias>` never reached `aws`/`mc` and every copy-out failed on the pods that inject
    # them. Each name listed here is read from the ENGINE's environment at copy time and handed to
    # this one command; values are never stored in the task or the receipt.
    env_passthrough: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_passthrough(self, handler):
        # As `CanarySpec._omit_default_mode`: `env_passthrough` (2026-10-08) postdates
        # `eval.artifact_sync` (2026-10-07), so empty it keeps the pre-field dump.
        payload = handler(self)
        if not self.env_passthrough and isinstance(payload, dict):
            payload.pop("env_passthrough", None)
        return payload

    @field_validator("env_passthrough")
    @classmethod
    def _env_names(cls, value):
        return _env_passthrough_names(value, "eval.artifact_sync.env_passthrough")

    @field_validator("command")
    @classmethod
    def _non_empty(cls, value):
        if not value or not all(isinstance(x, str) and x for x in value):
            raise ValueError("eval.artifact_sync.command must be a non-empty argv of strings, e.g. "
                             "[\"mc\", \"cp\", \"-r\", \"{workdir}\", \"minio/bucket/{run_id}/node_{node_id}/\"]")
        return value

    @field_validator("timeout")
    @classmethod
    def _positive(cls, value):
        if not (value > 0):
            raise ValueError("eval.artifact_sync.timeout must be a positive number of seconds")
        return value


class TrackSpec(BaseModel):
    """One `eval.tracks.<name>` entry: a further evaluation the OPERATOR declares, run on demand
    (`looplab evaluate-track`) over an already evaluated node's preserved workdir — drift weeks,
    @200 where the search scored @20, any second ruler (doc 73 §1.4). An argv, no shell; arguments
    may name `{workdir}`, `{run_dir}`, `{run_id}`, `{node_id}`, `{generation}`. Its stdout's LAST
    JSON object holds the numbers: every finite numeric value, or only `keys` when declared, each
    recorded as `key_prefix + key`. The track never touches the node's own metric."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    command: list[str]
    timeout: float = 3600.0
    keys: Optional[list[str]] = None
    key_prefix: str = ""
    # As `ArtifactSyncSpec.env_passthrough`: a scoring service's API key by NAME.
    env_passthrough: list[str] = Field(default_factory=list)
    # Devices a LIVE engine leases for it from the run's own pool (`engine/track_lane.py`), waiting
    # while evaluations hold them; 0 runs it with no device visible. The offline command ignores it.
    gpus: int = Field(default=0, ge=0, le=64)

    @model_serializer(mode="wrap")
    def _omit_absent_track_fields(self, handler):
        # As `CanarySpec._omit_default_mode`: `env_passthrough` and `gpus` (2026-10-08) postdate
        # `eval.tracks` (2026-10-07), so at their defaults a track keeps its pre-field dump.
        payload = handler(self)
        if isinstance(payload, dict):
            if not self.env_passthrough:
                payload.pop("env_passthrough", None)
            if self.gpus == 0:
                payload.pop("gpus", None)
        return payload

    @field_validator("env_passthrough")
    @classmethod
    def _track_env_names(cls, value):
        return _env_passthrough_names(value, "eval.tracks.<name>.env_passthrough")

    @field_validator("command")
    @classmethod
    def _track_argv(cls, value):
        if not value or not all(isinstance(x, str) and x for x in value):
            raise ValueError("eval.tracks.<name>.command must be a non-empty argv of strings")
        return value

    @field_validator("timeout")
    @classmethod
    def _track_timeout(cls, value):
        if not (value > 0):
            raise ValueError("eval.tracks.<name>.timeout must be a positive number of seconds")
        return value


class EvalSpec(BaseModel):
    """The operator's trusted evaluation (the agent does not author this)."""

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    command: list[str] = Field(default_factory=list)   # argv, no shell; carries env activation
    # Operator-declared ordered pipeline (data_prep → train → …); when set these ARE the canonical
    # stages the engine runs — the Developer implements the scripts, not the structure, and its
    # looplab_stages.json is IGNORED (see Engine._resolve_stages). Each stage is
    # {name, command:[argv], timeout?, check?}; the LAST stage's stdout carries the metric. When
    # empty, the single `command` runs (and the Developer MAY declare PRECEDING stages before it).
    # Validated by the SAME shared rules as the declare_stages tool
    # (runtime/command_eval.validate_stages); a stage named 'score' is allowed HERE — the operator
    # owns scoring, the reservation only guards Developer manifests.
    stages: list[dict] = Field(default_factory=list)
    # HOST-SIDE SCORING (doc 52 row 10a): the operator's own scorer, run by the engine as the final
    # protected `score` stage from a path outside every editable tree — see `HostScorerSpec`. When
    # declared, `command` (if any) runs BEFORE it as the candidate-side `self_score` stage whose
    # printed number is recorded as the node's `self_metric`, and a `stages` entry named `score` is
    # refused (the host scorer is the score stage).
    host_scorer: Optional[HostScorerSpec] = None
    # Explicit operator-owned files, workspace-relative; never an inferred dependency closure.
    scorer_boundary: Optional[dict] = None

    @field_validator("scorer_boundary", mode="before")
    @classmethod
    def _scorer_boundary_valid(cls, value):
        from looplab.core.scorer_boundary import normalize_scorer_boundary
        return normalize_scorer_boundary(value)

    @model_serializer(mode="wrap")
    def _omit_absent_scorer_boundary(self, handler):
        # Pydantic 2.6-compatible: old snapshots/setup hashes must retain their shape.
        payload = handler(self)
        if self.scorer_boundary is None and isinstance(payload, dict):
            payload.pop("scorer_boundary", None)
        # …and the same for `parent_workdirs_env` while it is off: every snapshot written before it
        # existed, and every task that does not ask for it, keeps its byte-identical dump.
        if not self.parent_workdirs_env and isinstance(payload, dict):
            payload.pop("parent_workdirs_env", None)
        if self.artifact_sync is None and isinstance(payload, dict):
            payload.pop("artifact_sync", None)
        if not self.tracks and isinstance(payload, dict):
            payload.pop("tracks", None)
        return payload
    # FURTHER EVALUATIONS, run on demand over a settled node's artifacts (`TrackSpec`, doc 73 §1.4).
    # Empty (the default) = none, and the dump keeps its pre-field shape.
    tracks: dict[str, TrackSpec] = Field(default_factory=dict)
    # THE OPERATOR'S COPY-OUT (`ArtifactSyncSpec`, `engine/artifact_sync.py`): None (the default) =
    # nothing runs and the dump keeps its pre-field shape.
    artifact_sync: Optional["ArtifactSyncSpec"] = None
    # THE PARENT'S ARTIFACTS, NAMED (incident 2026-10-06: "continue node 43 for a second epoch").
    # True: every stage of a node's eval gets `LOOPLAB_PARENT_WORKDIRS`, the absolute workdirs of
    # the node's parents that exist, joined by `os.pathsep` in `parent_ids` order — so an operator's
    # runner can warm-start or fine-tune from a parent's final weights without an absolute path
    # copied into an idea. Host tiers only (the Docker tiers bind no other node's workdir). READ
    # access is the run directory's existing tier (`runtime/read_allowlist.py`); the record rule still
    # refuses a write there. Off (the default) = byte-identical: no variable, no dump key.
    parent_workdirs_env: bool = False
    # THE EVAL CANARY (`CanarySpec`): the env that makes this eval tiny + its wall-clock cap. Read
    # only under `Settings.eval_canary`; None (the default) = no canary, whatever the setting says.
    canary: Optional[CanarySpec] = None
    # THE WITHHELD HALF (doc 52 row 10a slice (b)): the operator's own scorer over a split the HOST
    # holds, run ONCE at finish over the val-top-k and never during the search — see
    # `HoldoutScorerSpec` and `engine/holdout.py`. Its number is the node's `holdout_metric`, which
    # `Settings.holdout_select` uses to elect the champion among those leaders; it is never the
    # search metric, so nothing the search optimises can be measured on it more than once.
    holdout_scorer: Optional[HoldoutScorerSpec] = None
    # The DECLARED ENVIRONMENT for this task's eval — applied to `setup`, to the single `command`,
    # and to EVERY stage, with a stage's own `env` overlaying it (most specific wins). This is where
    # a fact about the TASK belongs: `VS_LOCAL_DATA_ROOT=/home/jovyan/data/dr-local` says where this
    # repo's data lives, which is true of the repo and not of the engine, and stating it here means
    # every node inherits it instead of each one spending a repair attempt rediscovering it (backlog
    # F1d). It rides in `task.snapshot.json` verbatim, so a resume re-validates and re-applies the
    # SAME environment the run's results were produced under. Operator-authored, like the rest of
    # this model — the Developer has no surface for it, by design. Secrets are REFUSED; see
    # `core/envsafe.py::validate_env_map`, the ONE rule all three declaring levels go through.
    env: dict[str, str] = Field(default_factory=dict)
    # THE INTERPRETER THE CANDIDATE'S CODE RUNS UNDER, when it is not the engine's. Absolute path;
    # empty (the default) derives it from the commands above -- see `RepoTask.task_python`.
    #
    # WHY A TASK FACT AND NOT AN ENGINE ONE. The Developer's probe answered every question in the
    # ENGINE's interpreter, and a repo task usually brings its own. Measured 2026-09-23 on a MiniOneRec
    # inference run: the eval ran on a conda env with transformers 5.7.0, the engine's venv had no
    # transformers at all, and a node that wrote `cache.key_cache` -- an attribute transformers 5
    # removed -- could not have checked it with a probe even had it tried, because `import
    # transformers` in the probe would have raised ModuleNotFoundError. It died at eval warmup instead,
    # hours later, behind a fallback that printed one line. Operator-authored like the rest of this
    # model. Existence is NOT checked here: a task may build its env in `setup`, after admission.
    python: str = ""
    # ENVIRONMENT FOR THE DEVELOPER'S PROBE ONLY, where `{scratch}` expands to that probe's own
    # disposable, writable TMPDIR -- the one place a probe may write. For a library that WRITES at
    # import into a directory of its own choosing: measured 2026-09-23, `import flashinfer` opens a
    # JIT log for writing under `FLASHINFER_WORKSPACE_BASE` (default `~`), so on the task's own
    # interpreter the probe refused it and the Developer could not import the attention library its
    # whole task is about. `{"FLASHINFER_WORKSPACE_BASE": "{scratch}"}` points it at the scratch.
    # DECLARED and never derived, like `protect_packages`: only the operator knows which of a task's
    # libraries does this. Validated by the same rule as `env`; the probe's own safety variables
    # (`CUDA_VISIBLE_DEVICES`, the fence, bytecode) are applied after it and cannot be overridden.
    probe_env: dict[str, str] = Field(default_factory=dict)
    # INSTALLED packages the Developer's environment inspector may not read -- the GRADER FENCE.
    # `tools/env_inspect.py` answers "what does this installed library look like", and an eval
    # harness pip-installed into the same venv is, to it, just another library: `read_installed` /
    # `grep_installed` reach the checker, the timer and the scorer exactly as they reach numpy.
    # Measured 2026-08-20, an AlgoTune node made 213 of its 216 env-inspection calls against
    # `AlgoTuner`/`AlgoTuneTasks`, among them `is_solution`, `run_isolated_benchmark` and
    # `mean_speedup`. Same rule as `runtime/read_fence.py` for file reads and `tools/dev_probe.py`
    # for the probe: a candidate may not read the code that grades it.
    #
    # DECLARED and never derived, for the reason `metric_subject`'s pattern is resolved by the
    # engine: only the operator, who wrote `command`, knows which distribution is the grader. A
    # heuristic over names would refuse a legitimate dependency and still miss a grader called
    # something else. Top-level names; a dotted spelling is normalized, so `AlgoTuner` also fences
    # `AlgoTuner.utils.isolated_benchmark`. Empty (the default) fences nothing, which is the
    # historical behaviour byte for byte.
    protect_packages: list[str] = Field(default_factory=list)
    # URL prefixes the Researcher's `web_fetch` may not reach -- the WEB twin of the grader fence.
    # The open web holds PUBLISHED SOLUTIONS to benchmark tasks, and measured over the AlgoTune
    # probe corpus (docs/56 §150 finding 13) 52 of 76 runs fetched the published solver source for
    # the very task they were graded on, through `tools/web.py`, while the card's fence was prose.
    # DECLARED and never derived, on `protect_packages`' grounds: only the operator who built the
    # task knows where its solutions, leaderboard and grader are published, and a heuristic over
    # URLs would refuse a legitimate write-up and still miss the mirror it did not know. Each entry
    # is an absolute http(s) URL prefix (validated at submit, see `tools/web.py::normalize_web_deny`
    # for the match rule); a fetch under one is refused with a message naming this declaration and
    # the refusal is stamped on the tool span. Empty (the default) fences nothing.
    web_deny: list[str] = Field(default_factory=list)
    cwd: str = "."                           # relative to the node eval workdir
    # Freeze the FILE the `command` executes, when the argv names one that the editable source
    # actually ships (`python -m pkg.mod`, `python score.py` — see `entrypoint_candidates`). ON by
    # default, because that is what the Developer's own prompt already promises the operator ("the
    # operator's `cmd` is APPENDED automatically as the final, protected `score` stage — you CANNOT
    # rewrite how the run is scored"), and only the STAGE was ever protected.
    #
    # It is a DEFAULT rather than an unconditional rule because the opposite arrangement is a
    # first-class, documented flow: on most repo tasks the Developer AUTHORS the eval entrypoint,
    # and `eval_stages.PROTECTED_SCRIPT_MISSING` tells an operator to drop a protect entry so it
    # can. A repo that HAPPENS to ship a file at the scorer's path (a committed `looplab_eval.py`
    # from an earlier run) would otherwise silently stop being authorable with no way to say so.
    #
    # The off-switch is deliberately NOT "the operator listed their own `protect`". `protect` only
    # ADDS, so an operator who protects `data/**` would silently give up the scorer freeze that
    # `protect` is the very vocabulary for — the surprising direction. This field says the thing
    # itself, and the run's `task.snapshot.json` records the decision.
    #
    # The run's `task.snapshot.json` records the decision FOR RUNS STARTED AFTER THIS FIELD EXISTED.
    # A pre-field snapshot simply has no key, so a resumed run picks the `True` default up and its
    # edit surface TIGHTENS mid-run: later nodes refuse edits earlier nodes were allowed, and
    # `seed_protected_files` starts materializing a file earlier nodes never received. That is
    # deliberate and is the one direction worth taking without asking — the resumed run gets the fix
    # rather than keeping the hole it was started with, and the cost is a refusal the Developer can
    # act on rather than a corrupt metric nobody can see. It is pinned by
    # `tests/test_eval_entrypoint_protection.py::test_an_existing_runs_snapshot_reloads_with_the_freeze`.
    #
    # Contrast `config.py::LEGACY_CONFIG_SNAPSHOT_DEFAULTS`, which pins the OPPOSITE answer at the
    # Settings layer (`read_fence` is listed there). The two differ on what a wrong answer costs: an
    # unexpected read-fence denial FAILS the node outright and buys paid repairs, while an
    # unexpected entrypoint freeze refuses one edit and says why. Tightening is safe when the run
    # can still make progress; it is not when the run stops.
    protect_entrypoint: bool = True
    metric: dict = Field(default_factory=lambda: {"kind": "stdout_json", "key": "metric"})
    params_style: str = "none"               # none | cli_overrides
    timeout: float = 600.0
    # Optional setup command run in the workdir BEFORE the eval each time (e.g.
    # ["pip", "install", "-r", "requirements.txt"]). This is how an e2e Developer's
    # dependency changes take effect reproducibly: the agent edits requirements (in the
    # edit-surface), setup installs them, then the eval runs. Setup failure -> node_failed
    # (stderr fed back to the Developer's repair, so it can fix missing deps).
    setup: list[str] = Field(default_factory=list)
    setup_timeout: float = 600.0
    # Run-level setup: runs ONCE at run start (before the first node), in the editable repo root,
    # NOT per node. Use for a one-time, stable dependency install into the shared interpreter (the
    # autonomy default when deps don't change between experiments) — vs the per-node `setup` above,
    # which reinstalls before EVERY eval (use when the agent edits requirements and each node needs
    # its own deps). Genesis picks which to author from the task's words; both may be set. A failed
    # run_setup aborts the run (env is unusable). Empty -> no run-level setup.
    run_setup: list[str] = Field(default_factory=list)
    run_setup_timeout: float = 1800.0
    # Eval profiles (Phase 2): named override+timeout sets the Researcher selects per node,
    # e.g. {"smoke": {"overrides": ["max_steps=20"], "timeout": 60},
    #       "full":  {"overrides": ["max_steps=2000"], "timeout": 1800}}.
    # The boundary below deliberately keeps the values as dicts for public/back-compat access, but
    # gives them a closed schema: only argv-string overrides and a finite positive timeout. Search
    # uses a declared cheap profile; the confirm phase requests "full" (base eval when absent).
    profiles: dict[str, dict] = Field(default_factory=dict)
    # Drift cross-check (Phase 4, eval_trust_mode="ratify_freeze_drift"): an INDEPENDENT
    # built-in reader (stdout_json/regex | file_json/regex — never `adapter`) that re-reads
    # the same metric from a source the agent can't forge (e.g. the framework's real stdout).
    # When it can't corroborate the frozen adapter within `drift_tolerance`, the metric is
    # discarded and a `spec_drift` event is recorded. None disables the check.
    cross_check: Optional[dict] = None
    # Validated below as a finite non-negative number: `NaN` makes every drift comparison False
    # (fail-OPEN — the drift cross-check silently stops corroborating), and a negative tolerance
    # rejects even identical metrics. See `_finite_non_negative_tolerance`.
    drift_tolerance: float = 1e-6
    # Multi-objective (#5). `metrics`: extra named readers reported alongside the primary
    # (audit/observability), e.g. {"latency_ms": {"kind": "stdout_json", "key": "latency"}}.
    # `constraints`: reader specs with a `max`/`min` bound; a node that violates ANY (or whose
    # constraint value can't be read) is still measured but EXCLUDED from best-selection —
    # "optimize the metric subject to latency_ms <= 100". Operator-owned (trust boundary).
    metrics: dict[str, dict] = Field(default_factory=dict)
    constraints: list[dict] = Field(default_factory=list)
    # WHAT THE NUMBER IS MEASURED AGAINST — the operator's list of the files whose CONTENT decides
    # the metric independently of the model: the test set, the product index, an id map, a frozen
    # judged-positive table. Each is bound to its content identity at the metric read
    # (`runtime/metric_inputs.py`) and folds into `metric_provenance.comparability`, which is what
    # every ranking surface consults before it orders two numbers (`engine/comparability.py`).
    #
    # Paths may be ABSOLUTE and are resolved against the node workdir when relative — the opposite
    # rule to `metric.subject`, which must be confined. An input is by definition something this node
    # did NOT produce and shares with every other node and run; requiring it inside the workdir would
    # refuse every real one. That is safe precisely because this is the operator's spec: the agent
    # cannot author or edit it (`protect_entrypoint`), so an absolute path here is the operator
    # naming their own file, not a candidate reaching out of its sandbox.
    #
    # DECLARING NOTHING IS NOT AN ERROR AND NOT A DEFAULT COMPARABILITY. It records `unknown`, which
    # every surface renders as "these numbers are observations, not a ranking" — never as agreement.
    # That is the state every task shipped before 2026-08-20 is in, including the ones whose numbers
    # this box has been comparing.
    #
    # NO GLOBS, unlike `metric.subject_glob`: the operator chose these paths and they are stable for
    # the whole run, so a pattern could only introduce the `ambiguous` outcome on the one declaration
    # whose entire job is to be unambiguous.
    inputs: list[str] = Field(default_factory=list)

    @field_validator("profiles", mode="before")
    @classmethod
    def _valid_profiles(cls, value, info: ValidationInfo):
        """Reject new profile shapes that the dispatcher would reinterpret or crash on.

        ``build_command`` intentionally accepts a plain mapping because it also consumes durable
        dict snapshots, so the operator-authored task boundary is where the stronger contract must
        live. Existing runs are different: before this validator, ``dict[str, dict]`` accepted extra
        profile metadata, tuple/string ``overrides`` and non-positive/unparseable ``timeout`` values.
        Their snapshots must keep reaching the same defensive runtime normalization they used when
        recorded; rejecting or cleaning them now would make a run unresumable or change its treatment.
        ``_grandfathered`` therefore preserves the raw nested values only on the explicit reload path.

        Keep the field's historical ``dict[str, dict]`` API rather than replacing values with nested
        model instances; valid callers that index ``eval.profiles[name]["timeout"]`` keep working.
        """
        import math

        if _grandfathered(info):
            return value

        if not isinstance(value, Mapping):
            raise ValueError("eval.profiles must be an object keyed by profile name")

        clean: dict[str, dict] = {}
        allowed = frozenset({"overrides", "timeout"})
        for name, raw_profile in value.items():
            # Validate before pydantic's dict[str, ...] coercion so 1 never quietly becomes "1".
            if not isinstance(name, str) or not name.strip():
                raise ValueError("eval profile names must be non-empty strings")
            if not isinstance(raw_profile, Mapping):
                raise ValueError(f"eval profile {name!r} must be an object")

            unknown = [key for key in raw_profile if key not in allowed]
            if unknown:
                rendered = ", ".join(sorted((repr(key) for key in unknown)))
                raise ValueError(
                    f"eval profile {name!r} has unsupported keys: {rendered}; "
                    "allowed keys are 'overrides' and 'timeout'")

            profile = dict(raw_profile)
            if "overrides" in profile:
                overrides = profile["overrides"]
                if (not isinstance(overrides, list)
                        or any(not isinstance(token, str) for token in overrides)):
                    raise ValueError(
                        f"eval profile {name!r} overrides must be a list of strings")
            if "timeout" in profile:
                timeout = profile["timeout"]
                numeric = not isinstance(timeout, bool) and isinstance(timeout, (int, float))
                try:
                    seconds = float(timeout) if numeric else float("nan")
                except (TypeError, ValueError, OverflowError):
                    seconds = float("nan")
                if not math.isfinite(seconds) or seconds <= 0:
                    raise ValueError(
                        f"eval profile {name!r} timeout must be a finite positive number")
            clean[name] = profile
        return clean

    @field_validator("drift_tolerance")
    @classmethod
    def _finite_non_negative_tolerance(cls, v):
        # A NaN tolerance makes `abs(a - b) <= tol` False for EVERY pair, so the Phase-4 drift
        # cross-check silently stops corroborating (fail-open on the exact trust boundary it exists
        # to enforce); a negative one rejects even identical metrics. Reject at task admission —
        # `EvalSpec` is operator-authored, so this is a clear config error, not untrusted input.
        import math
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError("drift_tolerance must be a finite number")
        if float(v) < 0:
            raise ValueError("drift_tolerance must be >= 0")
        return float(v)

    @field_validator("python")
    @classmethod
    def _python_is_absolute(cls, v):
        # Absolute or nothing: a bare `python` would be resolved on the ENGINE's PATH, which is the
        # very interpreter this field exists to stop answering for the task.
        v = str(v or "").strip()
        if v and not os.path.isabs(v):
            raise ValueError("eval.python must be an absolute path to the task's interpreter")
        return v

    @field_validator("web_deny")
    @classmethod
    def _web_deny_is_absolute_prefixes(cls, v):
        # At SUBMIT, like every other field here: a prefix that can never match (no scheme, no
        # host, a bare path) is a fence that fences nothing while the task file says it does, and
        # the operator only ever finds out from a span that should not exist. ONE rule, owned by the
        # tool that applies it, so the validator and the fence cannot disagree about what a prefix is.
        from looplab.tools.web import normalize_web_deny
        return list(normalize_web_deny(v or []))

    @field_validator("constraints")
    @classmethod
    def _finite_constraint_bounds(cls, v):
        # `check_constraints` compares a read float against `c["max"]`/`c["min"]` directly, and
        # `_evaluate` catches only GpuPinUnenforceable — so a string bound raises TypeError
        # ("'>' not supported between 'float' and 'str'") that escapes the eval worker, cancels the
        # whole eval batch with NO terminal event for the node, and re-raises on every resume,
        # wedging the run permanently. A bool is an int in Python and would silently mean 0/1.
        import math
        for c in (v or []):
            if not isinstance(c, dict):
                raise ValueError("each constraint must be an object")
            for bound in ("min", "max"):
                b = c.get(bound)
                if b is None:
                    continue
                if isinstance(b, bool) or not isinstance(b, (int, float)) or not math.isfinite(float(b)):
                    raise ValueError(
                        f"constraint {c.get('name', '?')!r} {bound} must be a finite number")
        return v

    @field_validator("metric")
    @classmethod
    def _valid_metric_kind(cls, v):
        # `kind` is HOW to READ the metric, not the optimization direction — catch the common mix-up of
        # putting "max"/"min" here (that goes in the task's `direction`). An unknown kind makes the metric
        # unreadable → every node fails with no_metric, so reject it at submit with a clear message.
        # The reader table in `runtime/command_eval.py` is the authority; validating against a local
        # copy is how the kinds came to be enumerated in three places (doc 25 RA-04/RA-05).
        # A KNOWN kind is not yet a USABLE spec — the `path` half of that moved to `_readers_usable`
        # below, which applies it to ALL FOUR reader slots instead of only this one.
        # The lookup goes through `command_eval.spec_kind`, like every other `kind` lookup (review
        # 2026-09-22, RTA-10): the raw value is operator-authored JSON, and `{"kind": ["file_json"]}`
        # raised `TypeError: unhashable type` out of `k not in _KINDS` — which pydantic does not turn
        # into a ValidationError — so the refusal that exists to name a malformed spec crashed on
        # this one. The message still quotes what the operator WROTE, not the sentinel.
        from looplab.runtime.command_eval import METRIC_READERS, spec_kind
        _KINDS = set(METRIC_READERS)
        if isinstance(v, dict):
            k = spec_kind(v)
            if k not in _KINDS:
                raise ValueError(
                    f"eval.metric.kind {v.get('kind', 'stdout_json')!r} is not a metric reader. Use "
                    f"one of {sorted(_KINDS)} (HOW to "
                    "read the printed metric, e.g. stdout_json). The max/min DIRECTION belongs in the "
                    "task's `direction`, not here.")
        # THE ONE PLACE A `direction` KEY IS MEANINGFUL, stated here because this message is where a
        # reader will be sent to ask. The warning above is about `eval.metric`, the PRIMARY, whose
        # direction is the task's own and must not be restated per-reader. An `eval.metrics` entry —
        # a SECONDARY objective — has no task-level direction to inherit, so `direction: "min"|"max"`
        # on one of those is read by `runtime/command_eval.py` into `extra_metrics_direction` and is
        # what lets a ranking surface order that axis at all (`core/models.py::
        # normalize_extra_metric_directions`). Absent there, the axis is simply not ranked on.
        return v

    @field_validator("metric")
    @classmethod
    def _valid_metric_subject(cls, v):
        """`metric.subject` — WHAT THE NUMBER IS ABOUT — validated by the shared path-shape rule.

        The operator's field, on the operator's protected `score` stage, and deliberately not
        something the agent authors: the subject is what the metric MEANS, and the trust boundary
        `engine/metric_salvage.py` states is that the agent writes the training script and therefore
        writes the very text an extractor would read.

        Same `_validate_rel_paths` that `expect.files` and `needs` already go through, so a path
        shape one declaration accepts is never a shape another silently reinterprets — and the
        containment is re-decided at eval time against the REAL workdir by `_confined`, because a
        symlink the candidate plants at eval time is invisible from a manifest.

        Absent is ACCEPTED here and is not a submit-time refusal. Whether an unbound metric is a
        violation is `Settings.metric_subject`'s rung, and refusing at submit would make every task
        file written before this shipped unloadable — including the `task.snapshot.json` of a run
        being RESUMED, which `_grandfathered` reloads without re-validating precisely because a
        recorded run must keep reaching the treatment it had.

        `subject_glob` IS THE SAME DECLARATION FOR A PATH THE OPERATOR CANNOT WRITE DOWN, and it goes
        through the identical shape rule. Measured over `runs/` (2026-08-15): every one of the 17
        nodes with a declared output in the four repo runs that train anything writes to
        `vectorsearch/experiments/<a name the AGENT chose>/final/model.safetensors`, 10 distinct
        names — so on the flagship task a literal is unwritable at submit and the mechanism recorded
        `not_declared` on 3 of 3 evaluated nodes. A pattern is resolved by the ENGINE against the
        real workdir (`runtime/metric_subject.bind_glob`) and binds only on a UNIQUE match; nothing
        the candidate authored is read to resolve it, so the trust boundary this validator's own
        docstring states is unchanged.

        Two shapes are NOT refused here and both are deliberate. A pattern with no magic character is
        just a literal spelled the long way and behaves identically. And `**` is allowed: recursion
        is what makes a pattern match the several same-sized `checkpoint-*/model.safetensors` beside
        `final/`, and that case is already a refusal (`ambiguous`) at bind time — a second, weaker
        submit-time guard against a case the first one covers is how two rules come to disagree.
        """
        # The cap became a REQUIRED argument upstream on 2026-08-14. A subject is an
        # output-side declaration, so it takes `expect.files`' cap rather than `needs`'.
        from looplab.runtime.command_eval import (MAX_STAGE_EXPECT_FILES,
                                                  _validate_rel_paths)
        _WHAT = {
            "subject": (" `subject` names the artifact the metric is a CLAIM ABOUT (the checkpoint, "
                        "the predictions file), relative to the node's eval workdir."),
            "subject_glob": (" `subject_glob` names the SHAPE of that artifact's path, for a pipeline "
                             "that chooses its own output directory (e.g. "
                             "\"experiments/*/final/model.safetensors\"), relative to the node's eval "
                             "workdir. It binds only when it matches exactly ONE artifact."),
        }
        for field in ("subject", "subject_glob"):
            if not isinstance(v, dict) or v.get(field) is None:
                continue
            clean, err = _validate_rel_paths("score", field, v[field], MAX_STAGE_EXPECT_FILES)
            if err is not None:
                raise ValueError(err.replace("stage 'score'", "eval.metric") + _WHAT[field])
            v = dict(v)
            v[field] = clean
        return cls._valid_applied_config_glob(v)

    @classmethod
    def _valid_applied_config_glob(cls, v):
        """`metric.applied_config_glob` — WHAT THE NUMBER'S COORDINATES ARE — same shape rule.

        A SINGLE pattern and not a list, which is the one place this declaration's shape differs from
        `subject_glob`'s and the difference is load-bearing. A metric may legitimately be about
        several artifacts; a number has exactly ONE applied configuration, and a list would make the
        engine choose between two documents that disagree — the tie-break
        `runtime/applied_params.py` refuses by construction. Two matches of the one pattern are
        already `ambiguous`, and a list would be a way around that refusal rather than a use for it.

        Undeclared is the state every task on this box is in and is not a refusal: the record then
        falls back to the carriers the engine itself committed and says so (`resolved_refused`).
        """
        from looplab.runtime.command_eval import (MAX_STAGE_EXPECT_FILES,
                                                  _validate_rel_paths)
        if not isinstance(v, dict) or v.get("applied_config_glob") is None:
            return v
        raw = v["applied_config_glob"]
        clean, err = _validate_rel_paths("score", "applied_config_glob",
                                         [raw] if isinstance(raw, str) else raw,
                                         MAX_STAGE_EXPECT_FILES)
        if err is not None:
            raise ValueError(
                err.replace("stage 'score'", "eval.metric")
                + " `applied_config_glob` names the SHAPE of the path the eval writes its RESOLVED "
                  "configuration to (e.g. \"experiments/*/final/config.yaml\"), relative to the "
                  "node's eval workdir. It binds only when it matches exactly ONE document.")
        if len(clean) != 1:
            raise ValueError(
                "eval.metric.applied_config_glob takes exactly ONE pattern (a number has one applied "
                f"configuration), got {len(clean)}. Two documents that disagree is the case this "
                "declaration exists to REFUSE, not a set to choose from.")
        v = dict(v)
        v["applied_config_glob"] = clean[0]
        return v

    @field_validator("cross_check")
    @classmethod
    def _cross_check_not_adapter(cls, v):
        from looplab.runtime.command_eval import validate_cross_check
        return validate_cross_check(v)

    def readers(self) -> list[tuple[str, str, dict]]:
        """Every metric-reader spec this eval declares, as `(label, slot, spec)` — THE enumeration of
        "where a reader can appear", so a rule about readers is applied to all four slots or to none.

        It was not: the submit-time `path` check covered only the primary `metric`, and the same
        pathless `file_json` in `metrics` / `constraints` / `cross_check` still validated, started a
        run, and failed it three different quiet ways (`_PATHLESS_COST`). `_eval_protected` had
        already had to hand-write this same walk for the write-gate's protected-name list.

        `label` is what the operator wrote in the task file (`eval.constraints[0]`), so a refusal can
        name the field; `slot` is the FIELD, for looking up a per-slot rule. Order matches the order
        `run_command_eval` reads them in, and is what `_eval_protected`'s dedupe preserves."""
        out: list[tuple[str, str, dict]] = []
        if isinstance(self.metric, dict):
            out.append(("eval.metric", "metric", self.metric))
        for name, r in (self.metrics or {}).items():
            if isinstance(r, dict):
                out.append((f"eval.metrics[{name!r}]", "metrics", r))
        for i, c in enumerate(self.constraints or []):
            if isinstance(c, dict):
                nm = c.get("name")
                out.append((f"eval.constraints[{i}]" + (f" (name={nm!r})" if nm else ""),
                            "constraints", c))
        if isinstance(self.cross_check, dict):
            out.append(("eval.cross_check", "cross_check", self.cross_check))
        # The host scorer's reader reads the SCORE stage's stdout, i.e. it stands in the `metric`
        # slot's place — same consequence when it cannot read (every node fails `no_metric`).
        if self.host_scorer is not None and isinstance(self.host_scorer.metric, dict):
            out.append(("eval.host_scorer.metric", "metric", self.host_scorer.metric))
        # …and the WITHHELD scorer's reader, in the same slot for the same reason: it reads a
        # scorer's stdout, and when it cannot read there is no holdout number for the node. It is
        # here rather than in a slot of its own so every rule about readers — the submit-time path
        # check, the protected-name list — covers it without being told about this half separately.
        if self.holdout_scorer is not None and isinstance(self.holdout_scorer.metric, dict):
            out.append(("eval.holdout_scorer.metric", "metric", self.holdout_scorer.metric))
        return out

    @model_validator(mode="after")
    def _readers_usable(self, info: ValidationInfo):
        """Refuse a reader that can never read anything — or that grades against the wrong file — in
        ANY of the four slots, at SUBMIT time.

        The second half is `host_score`'s held-out labels (`host_score_labels_error`). It belongs
        with the first because the SYMPTOM is identical: at score time the reader returns None, every
        node fails `no_metric`, and the run finishes with no best node — the reader used to RAISE
        there, which killed the run outright with no terminal event for the node, so the check had to
        move somewhere it can refuse instead of crash. This validator sees a spec without a run
        directory, so it applies only the two spec-local rules (labels absent, labels relative); the
        "inside the workspace" half needs a run root and is asked by the launch surface that has one.

        Deliberately NOT inside `validate_cross_check`: that predicate is ALSO the runtime guard
        `run_command_eval` calls per eval, so a raise there would abort the eval worker mid-run with
        no terminal event for the node — the failure mode `_dig`/`_regex_metric`/`_confined` each have
        a comment about. Submit time is the only place this can refuse without changing runtime
        behaviour, and a model validator is the one seam every submit surface (CLI, `/api/start`,
        Genesis, the agent-facing run tools) already goes through.

        The reload escape hatch is `_grandfathered`: `resume`/`finalize` re-validate the run's own
        `task.snapshot.json`, and a run that already exists must stay resumable even when the spec it
        recorded is one we would now refuse. Resume reports these as warnings instead (see
        `cli/run_cmds.py::resume`), so the diagnosis is not lost — only the refusal is.
        """
        if _grandfathered(info):
            return self
        errs = eval_reader_path_errors(self)
        if errs:
            # ALL of them, not the first: a spec that mis-authors `metrics` AND `constraints` the same
            # way (the natural case — the author had one wrong idea about `key`, not four) would
            # otherwise cost one submit round-trip per slot.
            raise ValueError("\n".join(errs))
        return self

    @model_validator(mode="after")
    def _wall_clocks_within_launch_limit(self, info: ValidationInfo):
        """Refuse, at SUBMIT, any operator-declared wall clock above the 7-day absolute launch limit.

        Every timeout this spec declares is now honoured AS DECLARED: the engine lifts its launch
        ceiling to the largest of them at start (`sandbox.install_launch_timeout_ceiling`, incident
        2026-10-01 — a declared 28 h `eval.timeout` was SIGKILLed at the 24 h default ceiling with no
        word at submit or start). The one bound left is `LAUNCH_TIMEOUT_LIMIT_S`, which exists so a
        fat-fingered value cannot wedge a launch forever — and a value above it can only be cut, so
        it is refused here, where the operator is still at the keyboard, rather than discovered at
        the kill. ALL offending fields at once, like `_readers_usable`. `+inf` is above the limit and
        refused with them (no other gate bounded `eval.timeout` above).

        The walk is `command_eval.operator_declared_timeouts`, the SAME enumeration the engine-start
        install reads, so the field set refused here is exactly the field set that lifts the ceiling.
        A model validator rather than per-field ones for that reason, and because the nested
        canary/scorer models would otherwise each grow their own copy of the bound.

        `_grandfathered` (a `resume`/`finalize` re-validating the run's own `task.snapshot.json`): NOT
        refused. A recorded run must stay resumable; its over-limit launches are clamped to the week
        with a WARNING naming each field at engine start instead."""
        if _grandfathered(info):
            return self
        from looplab.core.numeric import LAUNCH_TIMEOUT_LIMIT_S
        from looplab.runtime.command_eval import operator_declared_timeouts
        over = [(label, seconds) for label, seconds in operator_declared_timeouts(self.model_dump())
                if seconds > LAUNCH_TIMEOUT_LIMIT_S]
        if over:
            raise ValueError(
                "operator-declared wall clock above the 7-day absolute launch limit "
                f"({LAUNCH_TIMEOUT_LIMIT_S:.0f} s): "
                + ", ".join(f"{label} = {seconds:.0f} s" for label, seconds in over)
                + ". Every timeout up to the limit is honoured as declared (the engine raises its "
                  "launch ceiling to it); above it a launch could only be cut, so lower it to at "
                  f"most {LAUNCH_TIMEOUT_LIMIT_S:.0f}.")
        return self

    @field_validator("stages")
    @classmethod
    def _stages_valid(cls, v):
        # Reject a malformed operator pipeline at SUBMIT time with the shared stage rules — without
        # this, a bad `cmd.stages` entry silently vanished (pydantic ignored the unknown key entirely
        # before this field existed) and the Developer's manifest quietly took over the pipeline.
        if not v:
            return v
        from looplab.runtime.command_eval import validate_stages
        # `allow_env=True`: THIS is the operator's own pipeline (the same reason no name is reserved
        # here), and a stage `env` is operator-only. The Developer's two surfaces — the
        # `declare_stages` tool and a hand-written `looplab_stages.json` — keep the fail-closed
        # default and are refused.
        clean, err = validate_stages(v, allow_env=True)   # no reserved names: the operator owns `score`
        if err:
            raise ValueError(f"cmd.stages invalid: {err}")
        return clean

    @field_validator("env")
    @classmethod
    def _env_valid(cls, v):
        # The eval-wide half of the DECLARED ENVIRONMENT, validated by the SAME shared rule as the
        # per-stage block and the run-level setting (`core/envsafe.py::validate_env_map`) — three
        # levels that get MERGED must agree about what a legal declaration is, or an operator's
        # variable would change meaning depending on which line they wrote it on. Imported from
        # its HOME rather than through `command_eval`'s re-export: this is not a stage, and
        # `adapters` may import `core` directly.
        if not v:
            return {}
        from looplab.core.envsafe import validate_env_map
        clean, err = validate_env_map("cmd/eval `env`", v)
        if err:
            raise ValueError(err)
        return clean

    @field_validator("probe_env")
    @classmethod
    def _probe_env_valid(cls, v):
        if not v:
            return {}
        from looplab.core.envsafe import validate_env_map
        clean, err = validate_env_map("cmd/eval `probe_env`", v)
        if err:
            raise ValueError(err)
        return clean

    @model_validator(mode="after")
    def _command_or_stages(self):
        # The documented cmd shape is {"command" | "stages" | "host_scorer", ...}: one of the three
        # must actually run. A host scorer alone is a complete pipeline (the Developer's manifest
        # supplies the preceding stages, exactly as it does for a single `command`).
        if not self.command and not self.stages and self.host_scorer is None:
            raise ValueError("cmd/eval needs a `command` (argv list), a `stages` pipeline or a "
                             "`host_scorer` — nothing would run otherwise.")
        if self.host_scorer is not None:
            # THE HOST SCORER IS THE SCORE STAGE. An operator pipeline that also names one would
            # have two scorers, and the engine appends the host's after the declared list — so the
            # declared `score` would be the stage BEFORE the one that scores, a name that lies.
            for st in self.stages:
                if isinstance(st, dict) and str(st.get("name") or "").lower() == "score":
                    raise ValueError("cmd.stages may not name a `score` stage when `host_scorer` "
                                     "is declared: the host scorer IS the final score stage")
        return self


class RepoResearcher:
    """Minimal proposer for repo tasks: a draft, then improve-from-best. Params are free-
    form (the agent edits code from the rationale); numeric params are optional."""

    def __init__(self, seed: int = 0):
        self.rng = random.Random(seed)

    def propose(self, state: RunState, parent: Optional[Node]) -> Idea:
        if parent is None:
            return Idea(operator="draft", params={},
                        rationale="Establish a working baseline change to the experiment.")
        return Idea(operator="improve", params=dict(parent.idea.params),
                    rationale=(f"Improve on node {parent.id} (metric={parent.metric}). "
                               "Make one focused change to raise the eval metric."))


class RepoParamResearcher:
    """Hyperparameter proposer for the cli_overrides framework mode (Phase 2): random
    within bounds, then Gaussian hill-climb around the best. It selects the conventional cheap
    `smoke` profile only when the composed task declares one (the confirm phase still requests
    `full`, which resolves to the base eval when absent)."""

    def __init__(self, bounds: dict, seed: int = 0, step: float = 0.3,
                 eval_profiles: Collection[str] | None = None):
        self.bounds = bounds
        self.rng = random.Random(seed)
        self.step = step
        # ``None`` preserves the historical direct-construction behavior. Product composition passes
        # the task's exact profile keys, including an explicit empty view when it declares none.
        self.eval_profile = "smoke" if eval_profiles is None or "smoke" in eval_profiles else None

    def propose(self, state: RunState, parent: Optional[Node]) -> Idea:
        keys = list(self.bounds)
        if parent is None:
            params = {k: round(self.rng.uniform(*self.bounds[k]), 6) for k in keys}
            return Idea(operator="draft", params=params, rationale="random hyperparameters",
                        eval_profile=self.eval_profile)
        params = {}
        for k in keys:
            lo, hi = self.bounds[k]
            v = parent.idea.params.get(k, (lo + hi) / 2) + self.rng.gauss(0.0, (hi - lo) * self.step)
            params[k] = round(max(lo, min(hi, v)), 6)
        return Idea(operator="improve", params=params, eval_profile=self.eval_profile,
                    rationale=f"perturb node {parent.id} (params={parent.idea.params})")


class NoOpRepoDeveloper:
    """Baseline developer: makes no edits (empty file set). Used offline and as the agent's
    fallback, so a failed/absent agent leaves the repo unmodified and the eval measures the
    baseline rather than poisoning the search."""

    def __init__(self) -> None:
        self.last_files: dict[str, str] = {}

    def implement(self, idea: Idea) -> str:
        self.last_files = {}
        return ""

    def repair(self, idea: Idea, code: str, error: str) -> str:
        return ""


class BinaryCasArtifact(BaseModel):
    """An operator-owned digest projected to a fresh workspace-relative destination."""

    model_config = ConfigDict(extra="forbid")
    cas_root: str
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    executable: bool = False

    @model_validator(mode="after")
    def _safe_paths(self):
        from looplab.events.node_import import portable_relative_name

        name, defect = portable_relative_name(self.path)
        if defect or name != self.path or name.split("/")[0].lower() == ".git":
            raise ValueError("binary CAS artifact needs a portable workspace-relative path")
        if not Path(self.cas_root).is_absolute():
            raise ValueError("binary CAS root must be absolute")
        return self


class RepoTask(BaseModel):

    _refuse_unknown = model_validator(mode="before")(
        classmethod(refuse_unknown_task_keys))

    kind: str = "repo"
    id: str = "repo_task"
    goal: str = ""
    direction: str = "max"                    # "min" | "max"
    comparison_contract: ComparisonContract | None = None
    # doc 67 67.14: the declared baseline/target scores — reporting only, EXCLUDED from the dump so
    # `run_started.config_hash` and every calibration receipt are unchanged (`ReferenceScoreSpec`).
    reference_score: Optional[ReferenceScoreSpec] = Field(default=None, exclude=True)
    seed: int = 0

    editable_path: str = ""                   # the repo the agent may modify (mounts at root)
    edit_surface: list[str] = Field(default_factory=lambda: ["**/*.py"])
    protect: list[str] = Field(default_factory=list)   # paths the agent must NOT overwrite
    # How the root editable_path is materialized per node; see EditableSpec.seed_mode.
    seed_mode: str = ""                        # "" -> Settings.seed_mode | auto | tracked | all
    seed_include: list[str] = Field(default_factory=list)
    seed_exclude: list[str] = Field(default_factory=list)
    seed_base: Optional[dict] = None           # immutable initial run/bundle seed reference (doc 72)
    upstream: Optional[dict] = None            # operator-declared gate; absent preserves legacy behavior
    _upstream_run_dir: Optional[str] = PrivateAttr(default=None)

    def bind_run_directory(self, run_dir):
        self._upstream_run_dir = str(Path(run_dir).resolve()) if self.upstream is not None else None

    def effective_seed_base(self):
        if self.upstream is not None and self._upstream_run_dir is not None:
            from looplab.engine.upstream_state import active_base, events_for
            rd = Path(self._upstream_run_dir)
            if (rd / "events.jsonl").exists():
                return active_base(events_for(rd), self.seed_base)["selector"]
        return self.seed_base

    @field_validator("upstream", mode="before")
    @classmethod
    def _upstream_valid(cls, value):
        from looplab.engine.upstream_spec import normalize_upstream
        return normalize_upstream(value)

    @model_validator(mode="after")
    def _upstream_obligations(self):
        if self.upstream is not None and (self.seed_base is None or self.eval is None or self.eval.scorer_boundary is None):
            raise ValueError("upstream requires an initial seed_base and operator-declared cmd.scorer_boundary")
        return self

    @field_validator("seed_base", mode="before")
    @classmethod
    def _seed_base_valid(cls, value):
        from looplab.engine.seed_base import normalize_seed_base
        return normalize_seed_base(value)

    @model_serializer(mode="wrap")
    def _omit_absent_seed_base(self, handler):
        payload = handler(self)
        if self.seed_base is None and isinstance(payload, dict):
            payload.pop("seed_base", None)
        if not self.binary_cas_artifacts and isinstance(payload, dict):
            payload.pop("binary_cas_artifacts", None)
        if self.upstream is None and isinstance(payload, dict):
            payload.pop("upstream", None)
        if self.resource_key is None and isinstance(payload, dict):
            payload.pop("resource_key", None)
        return payload
    # Multi-repo workspace (Phase 4): additional editable repos, each mounted at its `name`
    # subdir with its own surface/protect. Use this (optionally with editable_path for a
    # root repo) to let the agent edit across several repos in one experiment.
    editables: list[EditableSpec] = Field(default_factory=list)
    binary_cas_artifacts: list[BinaryCasArtifact] = Field(default_factory=list)
    references: list[ReferenceSpec] = Field(default_factory=list)
    # name -> data input. A value may be a bare abs-path string (all-default permissions) or a
    # DataSpec {path, mount, edit, copy_modify, preprocess, extend}. Mounted read-only at ./<name> unless
    # its spec says otherwise. See DataSpec for the per-source permission semantics.
    data: dict[str, DataSpec] = Field(default_factory=dict)
    # Optional execution surface for the in-house repo Developer. Each entry pins the complete
    # operation in the task snapshot; the agent can choose a name but cannot author an argv. Empty
    # preserves the historical no-command behaviour and prompt byte-for-byte.
    developer_commands: list[DeveloperCommandSpec] = Field(default_factory=list)

    @field_validator("data", mode="before")
    @classmethod
    def _coerce_data(cls, v):
        """Accept a bare path string per source (name -> "/abs/path") as shorthand for a DataSpec with
        all defaults, alongside the full object form (name -> {path, mount, edit, …})."""
        if isinstance(v, dict):
            return {k: ({"path": val} if isinstance(val, str) else val) for k, val in v.items()}
        return v

    @field_validator("developer_commands")
    @classmethod
    def _commands_distinct(cls, value):
        if len(value or []) > 32:
            raise ValueError("a repo task may declare at most 32 developer commands")
        seen: set[str] = set()
        duplicate = next((spec.name for spec in (value or [])
                          if spec.name in seen or seen.add(spec.name)), None)
        if duplicate is not None:
            raise ValueError(f"duplicate developer command name {duplicate!r}")
        return value

    eval: Optional[EvalSpec] = None            # operator-given eval; None when onboard=True
    resource_key: Optional[str] = Field(
        default=None, strict=True, min_length=1, max_length=128,
        description="JSON field emitted beside the objective for ASHA's resource coordinate.")
    # cli_overrides hyperparameter space (Phase 2): name -> (lo, hi). When set with
    # eval.params_style="cli_overrides", the Researcher tunes these and they become CLI
    # overrides on the eval command — driving an existing framework with NO code edits
    # (developer_backend stays "default" -> the NoOp baseline developer).
    params: dict[str, tuple[float, float]] = Field(default_factory=dict)
    # Onboarding (Phase 3): the agent proposes the trusted eval. The operator gives the
    # framework's command; the Developer writes a metric `adapter` for its tracker; a human
    # ratifies it. `eval` is then left None until ratified.
    onboard: bool = False
    onboard_command: list[str] = Field(default_factory=list)
    onboard_timeout: float = 600.0

    @field_validator("direction")
    @classmethod
    def _direction_valid(cls, v):
        return validate_direction(v)

    @model_validator(mode="after")
    def _resource_key_valid(self):
        if self.resource_key is not None:
            if not self.resource_key.strip():
                raise ValueError("resource_key must name a non-blank stdout_json field")
            if self.eval is not None:
                self._resource_metric(self.eval.metric)
        return self

    def _resource_metric(self, metric: dict) -> dict:
        if metric.get("kind", "stdout_json") != "stdout_json":
            raise ValueError("resource_key requires a stdout_json objective metric")
        if self.resource_key == metric.get("key", "metric"):
            raise ValueError("resource_key must differ from the objective metric key")
        nested_key = metric.get("resource_key")
        if nested_key is not None and nested_key != self.resource_key:
            raise ValueError("resource_key conflicts with eval.metric.resource_key")
        return {**metric, "resource_key": self.resource_key}

    @model_validator(mode="after")
    def _expand_repo_paths(self):
        """Expand ~ and $ENV in every filesystem path the task points at, so a natural
        `editable_path: "~/data/vectorizer/dense-retrieval"` (or "$HOME/…") actually resolves —
        without this the `~` is treated as a literal directory and the repo mounts/scout tools come
        up EMPTY. Runs once; the resolved absolute path is what gets recorded + mounted. (A repo task
        is inherently tied to a local path, so resuming on a DIFFERENT machine/user whose home differs
        already needs editable_path re-pointed — the absolute snapshot just makes that explicit instead
        of silently re-resolving `~` to a different repo.)"""
        def exp(p):
            return os.path.expanduser(os.path.expandvars(p)) if isinstance(p, str) and p else p
        self.editable_path = exp(self.editable_path)
        for e in self.editables:
            e.path = exp(e.path)
        for r in self.references:
            r.path = exp(r.path)
        for spec in self.data.values():
            spec.path = exp(spec.path)
        return self

    @field_validator("editables")
    @classmethod
    def _names_distinct_and_safe(cls, v):
        seen = set()
        for e in v:
            if e.name in (".", "") or "/" in e.name or "\\" in e.name or ".." in e.name:
                raise ValueError(f"editable name must be a simple subdir, got {e.name!r}")
            if e.name in seen:
                raise ValueError(f"duplicate editable name: {e.name!r}")
            seen.add(e.name)
        return v

    @model_validator(mode="after")
    def _host_scorer_outside_editables(self, info: ValidationInfo):
        # The consistency property (doc 52 row 10a), refused at SUBMIT: see
        # `host_scorer_outside_editables`. Runs after `_expand_repo_paths`, so `~`/`$VAR` roots are
        # compared resolved. `_grandfathered` for the reason every other retroactive rule here is —
        # a run that already recorded such a task must stay resumable; `resume` warns instead.
        if _grandfathered(info):
            return self
        for problem in (host_scorer_outside_editables(self),
                        holdout_scorer_outside_editables(self)):
            if problem:
                raise ValueError(problem)
        return self

    @model_validator(mode="after")
    def _at_least_one_editable(self):
        if not self.editable_path and not self.editables:
            raise ValueError("RepoTask needs an editable source: set `editable_path` "
                             "and/or `editables`.")
        # reference/data mount names are used directly as `wd / name` in _seed_workspace, so
        # they must be safe simple subdir names and not collide with each other or an editable.
        used = {e.name for e in self.editables}
        for label, name in ([("reference", r.name) for r in self.references]
                            + [("data", k) for k in self.data]):
            if not name or "/" in name or "\\" in name or ".." in name.split("/"):
                raise ValueError(f"{label} mount name must be a simple subdir, got {name!r}")
            if name in used:
                raise ValueError(f"mount name collision: {name!r} used by more than one source")
            used.add(name)
        return self

    # ------- TaskAdapter hooks -------
    def assets(self) -> dict[str, str]:
        return {}                              # repo/data are tree-mounted, not flat assets

    # THE PERCEPTION HOOK (doc 52 row 17; doc 51 §6). Data profiling is gated at setup on the task
    # exposing `columns`, and until 2026-09-06 this family — every real GPU run on the operator's
    # box — exposed neither `columns` nor `data_samples`: `data_profiled` never fired,
    # `state.data_profile` stayed None, and `foresight.verified_report` primed predict-before-execute
    # with no view of the data at all. Both hooks read ONLY the declared `data:` mounts (the sources
    # `runtime/read_allowlist.py` already sanctions), bounded by `adapters/perception.py`'s rows /
    # bytes / tables / columns caps, deterministic, never executing anything; a mount that holds
    # nothing tabular (a checkpoint, a corpus of shards) profiles as `{}` — recorded, not guessed.
    def columns(self) -> dict[str, list]:
        """`{"<mount>:<column>": values}` over the first `perception.SAMPLE_ROWS` rows of the
        primary table of each declared data mount (the file itself when it is tabular, else a
        top-level `train*`, else the first CSV/TSV/JSON/JSONL/Parquet), at most `MAX_TABLES`
        tables and `MAX_COLUMNS` columns in declaration order."""
        from looplab.adapters import perception as _perception
        out: dict[str, list] = {}
        tables = 0
        for name, spec in self.data.items():
            table = _perception.mount_table(spec.path)
            if table is None:
                continue
            cols = _perception.tabular_columns(
                table, _perception.SAMPLE_ROWS, max_json_bytes=_perception.MAX_JSON_BYTES)
            if not cols:
                continue
            tables += 1
            for col, values in cols.items():
                if len(out) >= _perception.MAX_COLUMNS:
                    break
                out[f"{name}:{col}"] = values
            if tables >= _perception.MAX_TABLES or len(out) >= _perception.MAX_COLUMNS:
                break
        return out

    def shift_inputs(self) -> dict:
        """For the distribution-shift record (docs/BACKLOG.md §15): the training sample and the
        deployment one off the SAME declared `data:` mounts `columns()` profiles, under the same
        bounds. A mount that holds a `train*` table beside a `test*`/`valid*`/`holdout*`/`eval*` one
        offers the pair (the first that does, in declaration order); everything else answers `{}` and
        the engine records "not compared" rather than comparing two arbitrary tables."""
        from looplab.adapters import perception as _perception
        for name, spec in self.data.items():
            pair = _perception.split_tables(spec.path)
            if pair is None:
                continue
            reference = _perception.tabular_columns(
                pair[0], _perception.SAMPLE_ROWS, max_json_bytes=_perception.MAX_JSON_BYTES)
            current = _perception.tabular_columns(
                pair[1], _perception.SAMPLE_ROWS, max_json_bytes=_perception.MAX_JSON_BYTES)
            if reference and current:
                return {"reference": reference, "current": current,
                        "source": (f"{name}: {os.path.basename(pair[0])} vs "
                                   f"{os.path.basename(pair[1])}")}
        return {}

    def data_samples(self) -> dict[str, str]:
        """Bounded previews of each declared data mount for `DataTools` (`read_asset`,
        `data_schema`, `data_profile`): a directory mount lists its entries and samples its primary
        table; a file mount samples its head, or its size when it is binary. Keyed by mount name
        (`<name>/` for a directory) and by table file name; best-effort, never raises."""
        from looplab.adapters import perception as _perception
        out: dict[str, str] = {}
        for name, spec in self.data.items():
            path = spec.path
            try:
                if os.path.isdir(path):
                    entries = sorted(os.listdir(path))
                    _perception.add_sample(out, name.rstrip("/") + "/", _perception.dir_listing(entries))
                    pick = _perception.primary_table(path, entries, _perception.TABULAR_SUFFIXES)
                    if pick:
                        _perception.add_sample(
                            out, pick, _perception.file_sample(os.path.join(path, pick)))
                elif os.path.isfile(path):
                    _perception.add_sample(out, os.path.basename(path), _perception.file_sample(path))
            except OSError:
                continue
        return out

    def _declared_editable_mounts(self) -> list[dict]:
        """Normalize the single-repo shorthand + the multi `editables` into one list of
        {name, path, surface, protect, seed_mode}. name="." mounts at the workspace root.
        seed_mode is per-repo; "" defers to the run-wide Settings.seed_mode at seed time.

        The operator's DECLARED lists verbatim. `_editable_mounts` is what every consumer calls;
        this exists only so the entrypoint derivation below has mounts to resolve against without
        calling back into its own caller."""
        out: list[dict] = []
        if self.editable_path:
            root_mount = {"name": ".", "path": self.editable_path,
                          "surface": list(self.edit_surface), "protect": list(self.protect),
                          "seed_mode": self.seed_mode}
            if self.seed_include:
                root_mount["seed_include"] = list(self.seed_include)
            if self.seed_exclude:
                root_mount["seed_exclude"] = list(self.seed_exclude)
            out.append(root_mount)
        for e in self.editables:
            sub_mount = {"name": e.name, "path": e.path,
                         "surface": list(e.surface), "protect": list(e.protect),
                         "seed_mode": (e.seed_mode or self.seed_mode)}
            inc = e.seed_include or self.seed_include
            exc = e.seed_exclude or self.seed_exclude
            if inc:
                sub_mount["seed_include"] = list(inc)
            if exc:
                sub_mount["seed_exclude"] = list(exc)
            out.append(sub_mount)
        if self.seed_base is not None:
            from looplab.engine.seed_base import pinned_editables
            out = pinned_editables(out, self.effective_seed_base())
        return out

    def _entrypoint_protect(self, mounts: list[dict]) -> dict[str, list[str]]:
        """`{editable name -> [source-relative paths]}` for the file the eval `command` EXECUTES,
        when the argv names one AND that editable actually ships it. `{}` otherwise.

        This is what makes the Developer prompt's trust-boundary sentence true. The score STAGE was
        always protected; the FILE it runs was in the edit surface, so on a task with
        `protect: []` + `edit_surface: ["**/*"]` the Developer could — and did, on
        `runs/rubertlite-dr-unified-v6` — edit the scorer to retrain when it found no checkpoint.
        See `eval_entrypoint_unprotected` for what that cost.

        THE FILE MUST EXIST IN THE SOURCE, and that condition is the whole safety argument, not an
        optimization. A repo task's normal shape is that the Developer AUTHORS the eval entrypoint
        the operator's cmd names; protecting a path that is not there would refuse the one write
        that makes such a task runnable, and `_unrunnable_protected_scripts` would then refuse every
        node for a file nothing can create. Existing-in-the-source is exactly the line between "the
        operator's scorer" and "the file the agent is supposed to write".

        The result is folded into the owning editable's `protect`, NOT appended to
        `_protected_names()` directly, because `protect` is read by two consumers that must agree:
        the write gates (via `_protected_names`) and `engine/workspace.py::seed_protected_files`,
        which materializes protected files into every node workdir whatever the seed mode says. An
        entrypoint frozen for writes but absent from the workdir under `seed_mode="auto"` is the
        failure `tests/test_repo_protected_seed.py` was written for; routing through `protect` means
        it cannot come back through this door.

        Scope: the entrypoint FILE only — deliberately NOT what it imports. A scorer's import
        closure is unbounded (it is the repo's own model/data/config modules; on the live task
        `vectorsearch.test` reaches most of `vectorsearch/`), so freezing it would freeze the repo
        and leave the Developer nothing to change — the adapter would stop being able to run an
        experiment at all. The residual hole is real and is stated rather than papered over: a
        scorer that reads its checkpoint path from an editable config can still be pointed
        somewhere else.

        `cmd.scorer_boundary` can explicitly protect additional operator-owned files;
        `_editable_mounts` adds that declared set separately, without import inference.

        What closes THAT is `runtime/read_fence.py`. This docstring used to name the stage `expect`
        contract and the Developer prompt instead, and both were measured NOT to close it: `expect`
        checks what a stage WRITES and never what it READS, so `runs/rubertlite-dr-unified-v6`
        node 4 passed its artifact contract while scoring a HUMAN's checkpoint that an absolute path
        in exactly such an editable config named (its own train.log records RECALL@100 0.726; the
        score.log the run recorded, 0.225) — and the prompt-level advisory that fires on that very
        edit is in the node's `spans.jsonl` verbatim and was committed over anyway. The fence is a
        read-side mechanism rather than a wider protect list precisely because the protect list is
        the thing this docstring explains cannot be widened.
        """
        if self.eval is None or not self.eval.protect_entrypoint:
            return {}
        cands = entrypoint_candidates(self.eval.command)
        if not cands:
            return {}
        # The argv is resolved relative to the eval `cwd` (the command's working directory, and for
        # `-m` also sys.path[0]); `protect` names are relative to the OWNING editable's root. Same
        # join `_eval_protected` makes on the other side of the same namespace.
        cwd = self._normp((self.eval.cwd or ".").strip()).strip("/")
        pre = "" if cwd in (".", "") else cwd + "/"
        out: dict[str, list[str]] = {}
        for cand in cands:
            # NORMALIZED: `python sub/./score.py` protected `sub/./score.py`, a name no write
            # reaches, while `sub/score.py` stayed editable (critic 2026-09-30).
            ws = self._normp(posixpath.normpath(self._normp(pre + cand)))
            # Named mounts first: a named editable owns `name/...` outright, and only what no named
            # mount claims can belong to the root repo (the same ownership rule `_in_surface` uses).
            for ed in sorted(mounts, key=lambda m: m["name"] in (".", "")):
                nm = str(ed["name"]).rstrip("/")
                if nm in (".", ""):
                    rel = ws
                elif ws.startswith(nm + "/"):
                    rel = ws[len(nm) + 1:]
                else:
                    continue
                try:
                    exists = (Path(ed["path"]) / rel).is_file()
                except OSError:            # unreadable source -> nothing we can claim to protect
                    exists = False
                if exists:
                    out.setdefault(ed["name"], []).append(rel)
                    break                  # one file, one owner
        return out

    def _editable_mounts(self) -> list[dict]:
        """`_declared_editable_mounts` plus entrypoint and explicit scorer-boundary protection,
        folded into the owning repo's `protect` so every consumer of a
        mount — the write gates, the agent brief, workspace seeding — sees one list and cannot
        disagree about what the operator owns."""
        mounts = self._declared_editable_mounts()
        derived = self._entrypoint_protect(mounts)
        from looplab.core.scorer_boundary import boundary_protection
        boundary = boundary_protection(mounts, self.eval.scorer_boundary if self.eval else None,
            reserved=[*self.data, *(r.name for r in self.references if r.mount)])
        for ed in mounts:
            additions = dict.fromkeys((*derived.get(ed["name"], []), *boundary.get(ed["name"], [])))
            ed["protect"] = ed["protect"] + [p for p in additions
                                             if p not in ed["protect"]]
        return mounts

    @model_validator(mode="after")
    def _scorer_boundary_sources(self, info: ValidationInfo):
        from looplab.core.scorer_boundary import boundary_protection, validate_boundary_sources
        declaration = self.eval.scorer_boundary if self.eval else None
        mounts = self._declared_editable_mounts()
        reserved = [*self.data, *(r.name for r in self.references if r.mount)]
        boundary_protection(mounts, declaration, reserved=reserved)  # ownership on resume too
        if not _grandfathered(info):
            validate_boundary_sources(mounts, declaration, reserved=reserved)
        return self

    @model_validator(mode="after")
    def _pinned_cwd_valid(self):
        if self.seed_base is not None and self.eval is not None:
            from pathlib import PureWindowsPath
            cwd = str(self.eval.cwd or ".").replace("\\", "/")
            mounts = self._declared_editable_mounts()
            roots = [Path(p).resolve() for ed in mounts for p in (ed["path"], ed["origin_path"])]
            if Path(cwd).is_absolute():
                path = Path(cwd).resolve()
                if not any(path == root or root in path.parents for root in roots):
                    raise ValueError("seed_base cmd.cwd must be inside the workspace or remappable editable")
            elif PureWindowsPath(cwd).drive or ".." in cwd.split("/"):
                raise ValueError("seed_base requires cmd.cwd without drive or parent escapes")
            argvs = [self.eval.command, *(st.get("command", []) for st in self.eval.stages)]
            for argv in argvs:
                for i, tok in enumerate(argv):
                    if i == 0 and _PY_ARGV0.fullmatch(Path(tok).name):
                        continue  # interpreter/environment identity is outside the copied base
                    value = tok.split("=", 1)[-1] if tok.startswith("--") else tok
                    path = Path(value)
                    if path.is_absolute():
                        path = path.resolve()
                        if any(path == root or root in path.parents for root in roots):
                            raise ValueError("seed_base commands must use workspace-relative source paths; declare inputs as data mounts")
        return self

    def eval_spec(self) -> dict:
        spec = self.eval.model_dump() if self.eval else {}
        if spec and self.resource_key is not None:
            spec["metric"] = self._resource_metric(spec["metric"])
        return spec

    def onboarder_llm_roles(self, settings) -> frozenset[str]:
        """Pure consumer declaration matching `make_onboarder`'s activation gate exactly."""
        return (frozenset({"developer"})
                if self.onboard and getattr(settings, "backend", "toy") == "llm"
                else frozenset())

    def make_onboarder(self, settings):
        """Build the onboarder (Phase 3) when `onboard` is set and a live LLM is available;
        otherwise None (offline runs inject one in tests, or use an explicit eval)."""
        if not self.onboard or settings.backend != "llm":
            return None
        from looplab.adapters.tasks import make_llm_client
        from looplab.core.llm import make_llm_client_for
        from looplab.core.prompts import PromptStore
        repo_path = self.editable_path or (self.editables[0].path if self.editables else "")
        return LLMOnboarder(make_llm_client_for(
            settings, role="developer", factory=make_llm_client), repo_path, self.goal,
                            self.direction, self.onboard_command, self.onboard_timeout,
                            prompts=(PromptStore(settings.prompt_dir)
                                     if getattr(settings, "prompt_dir", None) else None))

    @staticmethod
    def _normp(p: str) -> str:
        """Canonicalize a protected path to match git-diff paths (forward slashes, no leading
        './') so exact-string membership in `_write_node_files` actually fires for operator
        entries like './secret.py' or 'src\\secret.py'.

        Deliberately NOT `tools.patch.SurfacePolicy` (the write-gate value object): this is the
        read-side *builder* of the protected-name list, not a path gate — it normalizes operator
        input and never rejects, and its rules differ from the write gates' canonicalizers
        (RepoWriteTools._safe_rel also strips whitespace and rejects `~`/`..`; patch._escapes
        rejects rather than normalizes). The names built here are what SurfacePolicy consumers
        then match against."""
        p = str(p).replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        return p

    def _eval_protected(self) -> list[str]:
        """Files the metric is READ from — the agent must not be able to forge the score by
        writing them. Covers a metric FILE (`file_json`/`file_regex`) AND an agent-authored
        `adapter` module, across EVERY reader the eval uses: the primary `metric`, the extra
        `metrics`, each `constraints` reader, and the drift `cross_check` (review C1 — secondary
        reader paths were left unprotected, so constraint/aux/drift values could be forged).
        Namespaced under the eval `cwd` so the protected name matches the workspace-relative path
        the agent edits.

        The "every reader the eval uses" walk is `EvalSpec.readers()` — the one enumeration, so this
        list and the submit-time path check (`_readers_usable`) cannot come to disagree about which
        slots exist. `str(path)` because a non-string `path` reaches here on the RELOAD path
        (grandfathered, see `_grandfathered`) and `pre + 123` used to raise TypeError out of
        `repo_spec()`, i.e. out of `Engine.__init__` — a crash instead of a resumable run."""
        if not self.eval:
            return []
        cwd = self._normp((self.eval.cwd or ".").strip()).strip("/")
        pre = "" if cwd in (".", "") else cwd + "/"
        out: list[str] = []
        for _label, _slot, reader in self.eval.readers():
            kind = reader.get("kind", "")
            if (kind.startswith("file_") or kind == "adapter") and reader.get("path"):
                out.append(self._normp(pre + str(reader["path"])))
        seen: set[str] = set()
        return [p for p in out if not (p in seen or seen.add(p))]   # dedupe, keep order

    def _protected_names(self) -> list[str]:
        """Files the agent's edits may never overwrite, namespaced across all editable repos:
        each repo's `protect` (prefixed by its subdir) + the eval metric file. The onboarding
        adapter is added at ratification time."""
        names: list[str] = []
        for ed in self._editable_mounts():
            pre = "" if ed["name"] in (".", "") else ed["name"].rstrip("/") + "/"
            names += [self._normp(pre + p) for p in ed["protect"]]
        # Defense-in-depth (the DataSpec validator already coerces mount:true+edit:true → mount:false): a
        # MOUNTED source is a read-only symlink to the original, so the agent's build-time writes under
        # ./<name> can't reach it anyway (the materializer drops workdir escapes) — protect it so the write
        # TOOL refuses VISIBLY instead of silently no-opping. A `mount:false` source is a PHYSICAL per-node
        # copy the brief calls "a writable copy" (copy+modify/preprocess/extend) — protecting it made
        # copy-in mode unusable (every write under ./<name> was refused), so only mounts guard.
        for name, spec in self.data.items():
            if spec.mount:
                nm = name.rstrip("/")
                names += [self._normp(nm), self._normp(nm + "/**")]
        return names + self._eval_protected() + [a.path for a in self.binary_cas_artifacts]

    def agent_brief(self) -> str:
        """Instruction for the editing agent (used by make_roles as the CliAgentDeveloper
        brief): the goal, the editable surface, the protected files, and the eval command.
        Phase 4: when several editable repos are mounted, the surface is namespaced per repo
        subdir so the agent knows where it may edit across the workspace."""
        goal = "maximize" if self.direction == "max" else "minimize"
        surf_globs: list[str] = []
        for ed in self._editable_mounts():
            pre = "" if ed["name"] in (".", "") else ed["name"].rstrip("/") + "/"
            surf_globs += [pre + g for g in ed["surface"]]
        surf = ", ".join(surf_globs)
        prot = ", ".join(self._protected_names()) or "(none)"
        # A stages-only cmd (the composable pipeline form) has no single command line to show —
        # render the declared stage chain instead of an empty ``.
        if self.eval and self.eval.command:
            cmd = " ".join(self.eval.command)
        elif self.eval and self.eval.stages:
            cmd = ("the operator-declared stage pipeline: "
                   + " → ".join(str(s.get("name", "?")) for s in self.eval.stages))
        else:
            cmd = "(proposed during onboarding)"
        setup = " ".join(self.eval.setup) if (self.eval and self.eval.setup) else ""
        deps = (f" Dependencies are installed before each eval by `{setup}`, so to add a "
                "package, edit the requirements file it reads (if it is in your allowed "
                "paths).") if setup else self._declared_deps_brief()
        return (f"You are improving an existing experiment repository to {goal} the eval "
                f"metric. Goal: {self.goal}\n"
                f"You may ONLY edit files matching: {surf}. Do NOT modify (the operator "
                f"runs the evaluation): {prot}. The eval is run as: `{cmd}`.{deps}"
                f"{self._data_brief()} Make one "
                f"focused change to make the eval succeed and improve the metric, then stop.")

    def _declared_deps_brief(self) -> str:
        """The dependency sentence for a repo whose deps LoopLab installs itself.

        Two facts the agent cannot discover and repeatedly got wrong without them. (1) The repo's
        declared versions ARE installed now — before this, a run's environment was whatever the
        crash-time bare-name installer happened to resolve, so the Developer was routinely writing
        code against a library version the repo never asked for and then "fixing" the repo to match
        it. On `runs/rubert-dr-0807` that migration ran the wrong way for 7 of node 0's 12 repair
        attempts. (2) Whether it may CHANGE them. The direct `RepoTask` edit_surface default is
        `["**/*.py"]`, which does not match `requirements.txt`, while the composable `repo:` default
        is `["**/*"]`, which does — so the same sentence is true for one task and a lie for the
        other. Telling an agent to edit a file the write gate will refuse costs a whole repair
        attempt on the refusal, which is exactly what the old sentence's "(if it is in your allowed
        paths)" parenthetical was papering over.

        Silent when the repo declares nothing we act on: an absent sentence is correct there, and a
        "there is no requirements.txt" sentence would invite the agent to create one."""
        from looplab.runtime import deps
        from looplab.tools.patch import SurfacePolicy
        mounts = self._editable_mounts()
        if not mounts:
            return ""
        ed = mounts[0]
        decl = deps.find_declaration(ed["path"])
        if not decl.found:
            return ""
        pre = "" if ed["name"] in (".", "") else ed["name"].rstrip("/") + "/"
        rel = pre + decl.filename
        # Ask the REAL write gate, not a glob comparison of our own: `SurfacePolicy` is what will
        # actually refuse the agent's write, and a second implementation of "is this in the surface"
        # is how a brief starts promising something the gate denies. Constructed exactly as
        # `RepoWriteTools._gate` constructs it (`protected_exact=True`, `check_escapes=False`,
        # namespaced prefixes) — the same object with different flags answers a different question.
        surf: list[str] = []
        prefixes: list[str] = []
        for m in mounts:
            p = "" if m["name"] in (".", "") else m["name"].rstrip("/") + "/"
            surf += [p + g for g in m["surface"]]
            if p:
                prefixes.append(p.rstrip("/"))
        writable = SurfacePolicy(surf, self._protected_names(), prefixes,
                                 protected_exact=True, check_escapes=False).check(rel) is None
        if writable:
            return (f" Dependencies come from `{rel}`, which is installed for you before the eval — "
                    "the versions it pins are the versions you have. To use a new library or a "
                    f"different version, edit `{rel}`; it is re-installed when you change it.")
        return (f" Dependencies come from `{rel}`, which is installed for you before the eval — the "
                "versions it pins are the versions you have. You may NOT edit it, so write code "
                "against those versions rather than migrating to a newer API.")

    def _data_brief(self) -> str:
        """Tell the agent what it may do with each mounted data source (per-source permissions)."""
        if not self.data:
            return ""
        parts = []
        for name, s in self.data.items():
            where = f"./{name}" + (" (read-only mount)" if s.mount else " (a writable copy)")
            allow = [w for w, on in (("edit-in-place", s.edit), ("copy+modify", s.copy_modify),
                                     ("preprocess/augment", s.preprocess), ("extend", s.extend)) if on]
            # The "don't edit" warning applies only to a MOUNTED original: a mount:false copy is
            # node-local and writable (matching _protected_names, which no longer guards copies). A
            # mounted source is always edit:false (mount+edit is coerced to a copy), so `not s.mount`
            # alone decides — a writable copy needs no warning.
            deny = ("" if not s.mount
                    else " — do NOT edit the original; write any derived data elsewhere in the workdir")
            parts.append(f"{where}: may {', '.join(allow) or 'read'}{deny}")
        return " Data inputs: " + "; ".join(parts) + "."

    def repo_spec(self) -> dict:
        mounts = self._editable_mounts()
        surface: list[str] = []
        for ed in mounts:
            pre = "" if ed["name"] in (".", "") else ed["name"].rstrip("/") + "/"
            surface += [pre + g for g in ed["surface"]]
        # A WRITABLE data source must be editable regardless of the repo's edit_surface, else a narrow
        # surface like ["src/**"] refuses writes the brief promised. The only agent-writable data is a
        # `mount:false` per-node COPY (the agent may "copy+modify, preprocess, extend" it); a mounted
        # source is a read-only symlink the agent can't write. This is the exact COMPLEMENT of
        # `_protected_names` (which guards every mount), so each source is either surfaced or protected.
        # Surface BOTH the bare name and the `/**` tree: a single-FILE copy materializes at ./<name>
        # (not ./<name>/…), and the surface matcher has no "dir/** matches dir" special case (that lives
        # on the protect side only), so `name/**` alone would refuse writes to a file-typed copy.
        for name, spec in self.data.items():
            if not spec.mount:
                nm = name.rstrip("/")
                surface += [nm, nm + "/**"]
        return {
            "editables": mounts,                         # Phase 4: every editable repo + mount
            "edit_surface": surface,                     # namespaced union over all repos
            "protected_names": self._protected_names(),
            **({"binary_cas_artifacts": [a.model_dump() for a in self.binary_cas_artifacts]}
               if self.binary_cas_artifacts else {}),
            **({"seed_base": dict(self.seed_base)} if self.seed_base is not None else {}),
            **({"upstream": self.upstream, "effective_seed_base": self.effective_seed_base()}
               if self.upstream is not None else {}),
            **({"scorer_boundary": self.eval.scorer_boundary}
               if self.eval and self.eval.scorer_boundary is not None else {}),
            "references": [r.model_dump() for r in self.references],
            "data": {name: spec.model_dump() for name, spec in self.data.items()},
            "developer_commands": [spec.model_dump() for spec in self.developer_commands],
            "eval_env": dict(self.eval.env) if self.eval is not None else {},
            # The interpreter the probe answers in -- "" keeps it on the engine's own.
            "task_python": self.task_python(),
            "probe_env": dict(self.eval.probe_env) if self.eval is not None else {},
            # Back-compat single-seed hint (first editable): consumers that still seed one dir.
            "editable_path": mounts[0]["path"] if mounts else "",
        }

    def task_python(self) -> str:
        """The interpreter the candidate's code runs under, or "" when that is the engine's own.

        `eval.python` when the operator declared it. Otherwise the FIRST python interpreter named
        as argv[0] by the task's own commands, most candidate-specific first: an operator stage,
        then `eval.command`, then the host scorer (which imports the candidate in the arrangements
        that have one, and is the last resort because it need not). An absolute argv[0] is taken as
        written; a bare `python3` is resolved only on a PATH the TASK declares, never on the
        engine's -- resolving it there returns the engine's interpreter, which is the answer this
        method exists to replace. A task that names no interpreter keeps "" and the probe stays on
        `sys.executable`, byte-identical to before.

        A pipeline launched through a SHELL (`bash run.sh`) names no interpreter, and none is guessed
        for it: the PATH's `python3` was tried (doc 69 69.35) and withdrawn — a script that activates
        another env, `uv`/`conda`/`poetry run`, `srun`/`nice` over an absolute interpreter, or a PATH
        opening with the engine's own bin directory each got the wrong interpreter under a confident
        label, and it ran ENGINE-side with the engine's environment (critic 2026-09-27, driven). Such a
        task declares `eval.python`; without it the probe and the environment block say they measured
        the ENGINE's interpreter. A bare argv[0] is looked up only in the directories the declared PATH
        names absolutely (`_which_on`).

        Not checked for existence: a task may build its env in `setup`. The probe checks at use and
        says so when the path is missing (`tools/dev_probe.py::DevProbeTools._interpreter`)."""
        ev = self.eval
        if ev is None:
            return ""
        if ev.python:
            return ev.python
        declared = []
        for stage in ev.stages or ():
            if isinstance(stage, dict):
                declared.append((stage.get("command"), {**ev.env, **(stage.get("env") or {})}))
        declared.append((ev.command, dict(ev.env)))
        if ev.host_scorer is not None:
            declared.append((ev.host_scorer.command, {**ev.env, **ev.host_scorer.env}))
        for argv, env in declared:
            if not argv or not isinstance(argv, list) or not isinstance(argv[0], str):
                continue
            argv0 = argv[0].strip()
            if not _PY_ARGV0.match(argv0.replace("\\", "/").rsplit("/", 1)[-1]):
                continue
            if os.path.isabs(argv0):
                return argv0
            found = _which_on(argv0, str(env.get("PATH") or ""))
            if found:
                return found
        return ""

    def _bounds(self) -> dict:
        return {k: (float(lo), float(hi)) for k, (lo, hi) in self.params.items()}

    def build_roles(self):                     # offline: no edits (baseline / param search)
        if self.params:                        # cli_overrides hyperparameter search
            profile_names = self.eval.profiles.keys() if self.eval is not None else ()
            return (RepoParamResearcher(
                self._bounds(), seed=self.seed, eval_profiles=profile_names), NoOpRepoDeveloper())
        return (RepoResearcher(seed=self.seed), NoOpRepoDeveloper())

    def _eval_profile_researcher_hint(self) -> str:
        """Render only the named eval profiles this task can actually execute.

        ``Idea.eval_profile`` is a real command-dispatch input, but the generic Researcher cannot
        advertise it: most task adapters do not have named eval profiles at all.  Keep the contract
        task-local and derive every selectable name from the operator-owned ``EvalSpec`` so a task
        with ``preview``/``audit`` profiles is never prompted with conventional-but-absent
        ``smoke``/``full`` names.

        Unknown names remain tolerated at the durable/runtime boundary for compatibility (where
        ``build_command`` deliberately resolves them to the base command), but they are not part of
        the proposal action space and therefore are explicitly discouraged here.
        """
        if self.eval is None or not self.eval.profiles:
            return ""

        # The ceiling IN FORCE, not the `MAX_TIMEOUT_S` default: a run that raised
        # `max_launch_timeout_s`, or whose operator declared a longer timeout (which lifts the
        # ceiling to it, `sandbox.install_launch_timeout_ceiling`), has it installed before its roles
        # are built (`cli/__init__.py::_engine`), so the cap quoted here is the one `finite_timeout`
        # applies below — and no profile timeout is reported cut. Unraised, it is the same 86400 as
        # ever, so the prompt's bytes do not move.
        from looplab.runtime.sandbox import finite_timeout, launch_timeout_ceiling

        rows: list[str] = []
        for name, spec in self.eval.profiles.items():
            details: list[str] = []
            overrides = spec.get("overrides")
            if overrides:
                details.append("appends argv overrides " + json.dumps(
                    overrides, ensure_ascii=False, separators=(",", ":"), default=str))
            else:
                details.append("uses the base argv")
            # This is the same normalization/cap used by build_command, so the Researcher sees the
            # budget it will actually receive rather than an ineffective over-cap declaration.
            timeout = finite_timeout(spec.get("timeout", self.eval.timeout), 600.0)
            details.append(f"effective runtime timeout {timeout:g} seconds")
            rows.append(f"- {json.dumps(name, ensure_ascii=False)}: " + "; ".join(details))

        default = (f"omitting it (or emitting null) selects the declared "
                   f"{json.dumps('smoke')} profile"
                   if "smoke" in self.eval.profiles
                   else "omitting it (or emitting null) uses the base eval command and timeout")
        return ("\nEvaluation profile contract (operator-owned): set the optional `eval_profile` "
                "field only to one of these exact declared names:\n"
                + "\n".join(rows)
                + f"\nFor search, {default}. An unknown explicit name safely uses the base eval "
                  "command and timeout, but is not a valid named profile: never invent one. A "
                  "profile changes only the declared eval argv/timeout, not the objective or your "
                  f"edit permissions. Reported timeouts are effective after the runtime cap of "
                  f"{launch_timeout_ceiling():g} seconds.")

    def llm_roles(self, client: LLMClient, parser: str = "tool_call"):
        """When `params` is set: an LLM hyperparameter proposer over the bounds (framework
        cli_overrides mode). Otherwise a free-form code-edit proposer; the editing agent is
        wired in make_roles from repo_spec, and this NoOp developer is the validator's
        baseline fallback."""
        if self.params:
            goal = "maximize" if self.direction == "max" else "minimize"
            hint = (f"Propose hyperparameters to {goal} the eval metric, within bounds: "
                    + ", ".join(f"{k} in [{lo}, {hi}]" for k, (lo, hi) in self._bounds().items())
                    + self._eval_profile_researcher_hint())
            return (LLMResearcher(client, space_hint=hint, bounds=self._bounds(),
                                  parser=parser), NoOpRepoDeveloper())
        hint = ("You are improving an existing experiment repository. Propose the next "
                "concrete change to try (as a short rationale); leave params empty unless "
                "the experiment exposes numeric knobs."
                + self._eval_profile_researcher_hint())
        return (LLMResearcher(client, space_hint=hint, bounds=None, parser=parser),
                NoOpRepoDeveloper())

    def external_fallback_uses_llm(self) -> bool:
        return False  # validation deliberately falls back to the unmodified repo baseline


# Back-compat: the Developer half (RepoWriteTools, the in-house LLM developer, onboarding, the
# xlsx renderer) moved to adapters/repo_developer.py (BACKLOG §4 "repo_task split"). Re-imported
# HERE, at the END of the module — after every spec/task definition above is bound — so existing
# imports from `looplab.adapters.repo_task` (and the flat `looplab.repo_task` alias) keep
# resolving, without a circular-import trap if repo_developer ever imports a spec from here.
from looplab.adapters.repo_developer import (  # noqa: E402,F401
    LLMOnboarder, LLMRepoDeveloper, RepoWriteTools, _xlsx_to_markdown,
)
