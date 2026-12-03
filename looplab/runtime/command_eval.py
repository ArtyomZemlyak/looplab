"""Command-based evaluation (RepoTask, ADR-7) — generalizes the solution.py-prints-metric
model into "run an operator-declared command in a workdir, then read a metric from a
declared source". The metric reader is pluggable:

  - stdout_json(key)        — last stdout JSON line containing `key` (the current model)
  - stdout_regex(pattern)   — regex over stdout, a capture group cast to float
  - file_json(path, key)    — a metrics file the framework writes (dotted key supported)
  - file_regex(path, ...)   — regex over a file the framework writes

This covers most ML frameworks (TensorBoard/MLflow/W&B all also write local files). A
fully custom tracker is handled by the agent-written `adapter` mode (Phase 3) — not here.

Process management mirrors SubprocessSandbox exactly (reused `_kill_tree`, `RunResult`,
Windows process-group flags, UTF-8 capture) so timeouts/tree-kill behave identically.
"""
from __future__ import annotations

import json
import logging
import math
import os
import posixpath
import re
import sys
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from looplab.core.jsonutil import bounded_json_loads
# The replacement-only file-identity tier the stage-log cursor keys on (`_stage_log_cursor`).
from looplab.core.atomicio import same_file_entry
from looplab.core.node_evidence import open_untrusted_regular, read_bounded_regular_target
# The DECLARED ENVIRONMENT rule lives in `core/envsafe.py` — `core/config.py::Settings.eval_env`
# is the third declarer of the same contract and `core` may not import `runtime`, so the rule sits
# where all three can reach it. Re-exported here because THIS is where the stage contract is read.
from looplab.core.envsafe import (ENGINE_OWNED_ENV, MAX_ENV_VALUE_CHARS,  # noqa: F401 (re-export)
                                  MAX_STAGE_ENV_VARS, merge_env, validate_env_map)
# The operator's spend ceiling, which the engine's PAID stage checker re-raises and this module
# must let through (`_run_stages`). `core/errors.py` is the light half of the provider vocabulary.
from looplab.core.errors import BudgetExceeded
# The `extra_metrics` CHANNEL vocabulary. It lives in `core/models.py` beside
# `normalize_extra_metrics` because the fold, the UI projections and this writer must all spell the
# two channels the same way — `runtime` may import `core`, and this is the site that KNOWS which
# door each value came through.
from looplab.core.models import DIRECTIONS, EXTRA_METRIC_AUTO, EXTRA_METRIC_DECLARED
# The two stage-row identity slots and the derivation behind them. A LEAF under this module — it
# reaches back for `_confined`/`normalize_declared_path` through deferred, function-local imports
# only (`metric_subject`'s precedent), so this module-level import closes no cycle.
from looplab.runtime.numeric_contract import (last_json_string, last_values,
                                              numeric_contract_defects, validate_numeric)
from looplab.runtime.stage_identity import (STAGE_INPUT_KEY, STAGE_KEY_REASON,  # noqa: F401
                                            STAGE_OUTPUTS_KEY, stage_output_identity)
from looplab.runtime.sandbox import (RunResult, _to_float, docker_gpu_argv,
                                     docker_gpu_env, docker_run_argv, docker_timed_out,
                                     finite_timeout, json_line_extras, json_line_fingerprint,
                                     json_line_metric, json_line_trials, readonly_rootfs_argv,
                                     require_docker_cli, run_argv)

# A stage name is interpolated into a log FILE PATH (`<name>.log`) and shown in the trace, so it must
# be a short filesystem-safe SLUG — no path separators, drive letters, control chars, NUL, or dot
# segments (`.`/`..`). Without this a stage named `../escape` (or `C:\x`, or an embedded NUL that
# raises ValueError only AFTER the child spawned) writes/redirects its log outside the run dir
# (arch-review §3 P0-7). The allowlist is deliberately strict: an alnum start, then alnum/_/-/.  with
# no `..` anywhere, bounded length. Both authoring (declare_stages) and consume (EvalSpec.stages)
# validate through validate_stages, so a bad name can never reach the runner.
# `\Z` (not `$`): Python's `$` also matches just BEFORE a trailing newline, so `$` would accept
# `"train\n"` — a control char the "filesystem-safe slug" contract promises to reject (it would land
# in a log filename and trace/span attributes). `\Z` anchors the true end of string.
_STAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
MAX_STAGE_COUNT = 16
# The ONE value a stage manifest may put in `role`, and it exists to be CLAIMED, never withheld.
# `train_monitor.eval_log_plan` grants kill authority only to a log it can prove is the run's own
# training; a multi-stage pipeline carries no such proof, so every stage of one is advisory
# (`LOG_ROLE_WORK`) and the early-stop path is UNREACHABLE for the pipelines this engine actually
# runs. Measured: `e5small-dr-unified-v2` node 2 drew 31 `broken` verdicts at confidence 0.85-0.95
# ("loss frozen at exactly 8.8534, IQR=0, ~46k steps, grad_norm ~4e-4"), ran all 57,600 steps and
# scored RECALL@100 = 0.000000 — the judge was right every time and had no authority any tick.
# A declaration closes that gap without reopening what the role rule was built to stop, because it
# only ever moves a stage TOWARD liability: a manifest that says nothing keeps exactly today's
# advisory role, and the only thing `role: "training"` can buy its declarer is the power to have
# its own stage killed. There is no spelling of this key that makes a stage LESS killable, so it
# is not a lever a candidate can pull in its own favour.
STAGE_ROLE_TRAINING = "training"


# --- The per-stage SUCCESS CONTRACT (`expect`) --------------------------------------------------
# WHAT A STAGE'S SUCCESS MEANS, declared by whoever declared the stage. Exit 0 is not an answer:
# measured live on `runs/rubert-dr-0807`, a model-invented `mine` stage exited 0 having written
# `hard_negs.pkl` for 9,364 of 764,676 unique queries — 1.2% — and `train` was then handed
# `--n_hard_negatives 4` as if every query had them. Nothing objected, because the only two things
# LoopLab checked were the exit code and an LLM sanity read of the log tail whose prompt CORRECTLY
# forbids quality judgements (ranking is the search's job, not the checker's).
#
# The two halves answer the two different questions failure raises, and neither subsumes the other —
# which is exactly why the BACKLOG's existence-only sketch would not have caught this one:
#   • `files` — TECHNICAL, deterministic, no LLM: the artifacts this stage claims to produce must
#     exist inside the workdir, be non-empty, and be FRESH (written by THIS stage, not left over by
#     a previous attempt or a foreign experiment). `hard_negs.pkl` passes this. It is still worth
#     having: it is the half that catches the stale/foreign artifact, and it costs a stat().
#   • `assert` — ONE LINE stating the condition the stage's success MEANS, in the declarer's own
#     words ("hard negatives for at least 90% of the training queries"). This is the half that
#     catches 1.2%, and it is NOT a quality judgement: the search ranks metrics, this asks whether
#     the stage did the job it itself declared. A checker with no contract cannot tell those apart,
#     which is why it was right to forbid it the attempt; a checker holding the declarer's own
#     sentence can.
#
# IT LIVES IN THE STAGE MANIFEST, NOT IN THE SCRIPT, and that is load-bearing. The scorer script is
# Developer-authored on most repo tasks and operator-PROTECTED on some (the write gate refuses the
# agent any edit to it), so a contract that could only be expressed as an assert INSIDE the script
# would be undeclarable exactly when the operator owns the file. A manifest field is declarable in
# both modes: the operator writes it on `cmd.stages`, the Developer writes it on
# `looplab_stages.json`. The in-script assert is the recommended belt (see the repo-Developer
# prompt's STAGE CHECKS block); this is the braces, and it is the half the ENGINE can enforce.
#
# THE OTHER HALF, added 2026-08-13: `needs` — what a stage READS.
#
# `expect` describes only what a stage WRITES, so nothing in the manifest ever stated what a stage
# consumes, and every failure of that kind arrived as a crash deep inside somebody's loader — or, far
# worse, did not arrive at all. Both of the run-killing path defects on this box are of that shape:
# `rubertlite-dr-unified-v5` node 0 wrote its checkpoint exactly where it declared and the scorer read
# a different directory; `v6` node 4 trained a 0.726 model and then SCORED A HUMAN'S JULY CHECKPOINT
# because an absolute path in an editable config named it, with the artifact contract PASSING (the
# stage did write everything it promised) and the run recording 0.225 as a real result.
#
# `needs` is deliberately NOT inside `expect`: `expect` is a claim about this stage's own output,
# checked AFTER it runs, and a precondition is a different fact checked BEFORE — with a different
# remedy. A missing output means the code or the declaration is wrong; a missing input means this
# stage should not have started, and usually that an EARLIER stage put the file somewhere else. That
# distinction is what the check buys: when a declared input is absent, the engine names the earlier
# stage whose `expect.files` promised it, so "train wrote the checkpoint one directory over" is
# reported as that sentence instead of as a traceback in a loader.
#
# It is a stat() before the command, so it costs nothing and it fails BEFORE the GPU-hours, not after.
MAX_STAGE_EXPECT_FILES = 16
MAX_STAGE_NEEDS_FILES = 16
MAX_STAGE_ASSERT_CHARS = 300
# THE THIRD HALF, added 2026-09-06 (doc 52 row 24): `numeric` — a declared RELATION the ENGINE
# evaluates against a named value the stage PRINTS (`{"key": "params", "op": "<=", "value": 2e6}`;
# CapCode's cap and Arbor's margin are the shape). `assert` is a sentence a model judges against a
# tail; a number needs no judge and no tail — the last value the stage printed for the key, held to
# the bound, deterministically. It fails the stage exactly as `files` does and fails CLOSED on a key
# the stage never printed. `runtime/numeric_contract.py` owns the parsing and the rule; this module
# owns where it runs. A numeric failure is NEVER salvaged (`metric_salvage._salvage_condition`): a
# number produced past the declared bound is not a measurement of the intended protocol.
# Closed key set. An unknown key is REFUSED, not ignored: `expect`'s whole value is that a declared
# condition is actually checked, so a silently-dropped `"assets"` typo would leave a stage
# advertising a contract nothing enforces — which is the failure this field exists to end.
STAGE_EXPECT_KEYS = ("files", "assert", "numeric")

# The SAME closed-key rule one level UP, and the argument is `STAGE_EXPECT_KEYS`' own. `expect`
# refuses an unknown key because a dropped `"assets"` typo leaves a stage advertising a contract
# nothing enforces; the STAGE object was open, so the identical typo one level out dropped the
# contract entirely. Probed: a stage spelling `needs_files` / `expects` / `time_out` / `roles`
# validated with `err=None` and came back holding only `name` and `command` — declared inputs,
# declared outputs, the wall clock and kill-eligibility all silently gone.
#
# This module already argues the rule twice for individual keys: `env` and `role` are REFUSED rather
# than dropped when unusable, "because a manifest that reads as if the stage carries a role nothing
# applies is the failure the closed key sets exist to end". An unknown key is the same failure with
# no key to hang the refusal on.
#
# `check` is here even though it is read as a bare truthiness flag: the set is what a stage MAY
# carry, not what `validate_stages` happens to canonicalize.
STAGE_KEYS = ("name", "command", "timeout", "check", "role", "expect", "needs", "env")


def normalize_declared_path(path) -> str:
    """The ONE canonical spelling of a workdir-relative declared path.

    Every site that keys one declaration against another has to agree on this, byte for byte: the
    manifest validator, `stage_output_producers`' map, `verify_stage_inputs`' lookup into it, and
    `metric_salvage._decl_key`. They did not — the validator stripped `./` REPEATEDLY while
    `_decl_key` stripped it once — so `././ckpt/model.pt` canonicalized to `ckpt/model.pt` on the
    validated side and stayed `./ckpt/model.pt` on the salvage side, and the F1e re-check compared
    mismatched spellings forever. Interior `.` segments and duplicate separators are collapsed for
    the same reason: `train` declaring `ckpt/model.pt` and `score` needing `ckpt/./model.pt` both
    validate, so an exact string compare would silently lose the producer link and hand the repair
    loop a generic message instead of the one sentence that names the disagreeing stage."""
    rel = str(path or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or "\x00" in rel:
        return rel
    # ESCAPING SHAPES ARE RETURNED UNCHANGED, never canonicalized. Collapsing segments in an
    # absolute, drive-lettered or `..`-bearing path would rewrite a declaration the validator must
    # REFUSE into one it accepts — `/etc/passwd` losing its leading separator is a refusal turning
    # into a workdir-relative read. Canonicalization is for comparing two legal spellings of the
    # same path; it is not a sanitizer, and it must never be the thing that makes a path legal.
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":") or ".." in rel.split("/"):
        return rel
    return "/".join(p for p in rel.split("/") if p and p != ".")


def _validate_rel_paths(nm: str, field: str, values, cap: int) -> tuple[Optional[list], Optional[str]]:
    """The path-SHAPE rule every artifact declaration goes through: workdir-relative, no traversal,
    no NUL, de-duplicated, order preserved, bounded.

    One function rather than copies because the lists are read by different halves of the same
    contract — `expect.files` after the stage, `needs` before it, and (since 2026-08-13) the metric's
    `subject`, which is the artifact the NUMBER is about — and a shape one side accepts and another
    refuses would be a declaration that validates and then behaves differently depending on which
    check reaches it first. Containment is re-decided at check time against the REAL workdir by
    `_confined` — a symlink the candidate plants at eval time is invisible from a manifest.

    `cap` is a PARAMETER rather than a dispatch on `field`, because `field` is the human-readable
    name spliced into every refusal below. Selecting the bound by string-matching that name meant a
    third declaration list would silently inherit the `expect` cap simply by not being spelled
    `"needs"` — no error, just a wrong bound."""
    if not isinstance(values, list) or not all(isinstance(f, str) for f in values):
        return None, f"stage {nm!r} `{field}` must be a list of workdir-relative path strings."
    if len(values) > cap:
        return None, f"stage {nm!r} `{field}` may name at most {cap} paths."
    out: list = []
    for f in values:
        rel = normalize_declared_path(f)
        if "\x00" in rel:
            # A separate sentence from the empty case on purpose: this vocabulary feeds the
            # automated repair loop, and telling a Developer whose manifest carries an embedded NUL
            # that the path is EMPTY sends it hunting for a blank entry that does not exist —
            # a wasted paid attempt on a refusal it cannot act on.
            return None, (f"stage {nm!r} `{field}` entry {f!r} contains a NUL byte; a declared path "
                          "must be plain text.")
        if not rel:
            return None, f"stage {nm!r} `{field}` contains an empty path."
        if os.path.isabs(rel) or (len(rel) > 1 and rel[1] == ":"):
            return None, (f"stage {nm!r} `{field}` entry {f!r} must be RELATIVE to the eval "
                          "workdir — an absolute path names something outside this node.")
        if ".." in rel.replace("\\", "/").split("/"):
            return None, (f"stage {nm!r} `{field}` entry {f!r} escapes the eval workdir.")
        if rel not in out:
            out.append(rel)
    return out, None


def _validate_expect(nm: str, expect) -> tuple[Optional[dict], Optional[str]]:
    """Validate one stage's `expect` block into its canonical form: (clean, None) or (None, reason).

    Split out of `validate_stages` rather than inlined because it is the half a DECLARER reads its
    error message from — the `declare_stages` tool bounces these strings straight back to the model —
    so each refusal has to name the fix, and that is a lot of text to bury inside a loop body.

    Paths are checked for SHAPE here (relative, no traversal, no NUL); actual containment is
    re-decided at verification time against the real workdir by `_confined`, because a symlink the
    candidate creates at eval time cannot be seen from a manifest.
    """
    if not isinstance(expect, dict):
        return None, (f"stage {nm!r} `expect` must be an object like "
                      "{\"files\":[\"ckpt/model.pt\"],\"assert\":\"what success means\"}.")
    unknown = [k for k in expect if k not in STAGE_EXPECT_KEYS]
    if unknown:
        return None, (f"stage {nm!r} `expect` has unknown key(s) {sorted(unknown)!r}; only "
                      f"{list(STAGE_EXPECT_KEYS)!r} are checked. A key nothing reads would advertise "
                      "a contract that is never enforced.")
    clean: dict = {}
    files = expect.get("files")
    if files is not None:
        # No pre-checks here: the type test and the cap were duplicated from `_validate_rel_paths`
        # and short-circuited it, so `expect.files` answered from the stale copy while `needs`
        # answered from the shared one — exactly the two-answers-to-one-question drift the helper
        # was extracted to remove.
        out, err = _validate_rel_paths(nm, "expect.files", files, MAX_STAGE_EXPECT_FILES)
        if err is not None:
            return None, err
        if out:
            clean["files"] = out
    a = expect.get("assert")
    if a is not None:
        if not isinstance(a, str):
            return None, f"stage {nm!r} `expect.assert` must be a one-line string."
        a = " ".join(a.split())[:MAX_STAGE_ASSERT_CHARS]
        if a:
            clean["assert"] = a
    numeric = expect.get("numeric")
    if numeric is not None:
        rels, err = validate_numeric(nm, numeric)
        if err is not None:
            return None, err
        if rels:
            clean["numeric"] = rels
    if not clean:
        # An `expect` that declares nothing is worse than no `expect`: it reads, to anyone auditing
        # the manifest, like the stage carries a contract. Refuse it at authoring time.
        return None, (f"stage {nm!r} `expect` declares nothing — give it `files` (the artifacts this "
                      "stage produces), `assert` (one line stating what its success MEANS) and/or "
                      "`numeric` (relations the engine evaluates against values the stage prints), "
                      "or drop the key.")
    return clean, None


# STALL watchdog window: a stage (train/eval) that emits NOTHING for this long while still ALIVE is
# treated as hung (a distributed/DataParallel finalize deadlock, a wedged CUDA op, a lock never
# released) and tree-killed early — instead of sitting until the full, often multi-hour, stage
# deadline. Bounded generously so a legitimately slow-but-quiet phase (hard-negative mining, a large
# FAISS build, a checkpoint save) is not falsely killed; a real deadlock still dies in ~minutes.
# The DEFAULT stall cap (30 min). It is now OPERATOR-OVERRIDABLE: the engine threads
# `Settings.eval_stall_timeout_s` in as `run_command_eval(stall_cap=...)`, so a legitimately quiet
# stage (non-Python train wrapper with block-buffered stdout, a repo script logging only to its own
# file — PYTHONUNBUFFERED helps Python children only) can raise the cap or set it to 0 to disable the
# watchdog. Surfaced to the Developer (agents/roles.py) so its code emits periodic progress to stay alive.
_MAX_STALL_S = 1800.0


def _stall_window(timeout: float, cap: Optional[float] = None) -> Optional[float]:
    """Silence-before-kill for a stage, capped at `cap` (default `_MAX_STALL_S`) and never longer than
    the stage's own DECLARED budget. A `cap` of 0/None DISABLES the watchdog (only the hard deadline
    bounds the stage).

    THE CLAMP'S INVARIANT USED TO BE "for a short scorer the deadline fires first, so the stall check
    is a harmless no-op", AND THAT IS NO LONGER TRUE — `sandbox._tee_drain` gained a judge-granted
    deadline GRACE, so `timeout` is the budget the stage was DECLARED, not the wall clock it can
    actually reach (that is `timeout + deadline_grace_max_s`). What the clamp still buys is a real,
    narrower thing: for a stage shorter than `cap` the window equals the budget, so a child that is
    silent from birth is killed as STALLED — the salvageable verdict — a hair before the deadline
    would call the same kill a plain timeout. What it costs is that for every such stage the two
    clocks come due within one 250 ms poll of each other, which is precisely the collision a grace
    lands in: the reviewer's repro (4 s budget, 600 s granted) killed the child 0.26 s into its
    extension and recorded `deadline_grace_s: 600.0` for it.
    THE FIX IS NOT HERE. Widening this window would only move the collision — the production regime
    (`cap` 1800 against a multi-hour budget) is not clamped at all and stalls a graced child just as
    fast, because 61 minutes of silence already exceeds a 30-minute window at the moment the grace is
    granted. It is `_tee_drain`'s `grace_until`: a granted grace DEFERS the silence kill for exactly
    the window it bought. Read that comment before changing this one."""
    if not timeout or timeout <= 0:
        return None
    if cap is None:
        cap = _MAX_STALL_S
    if cap <= 0:                    # operator opt-out: no silence-based kill, only the hard deadline
        return None
    return min(float(cap), float(timeout))


def _salvageable_stall(signals: dict) -> bool:
    """The authenticated STALL verdict, minus the case DIVERGED already condemned.

    `RunResult.stalled` exists to let evaluate.py's gate (`metric is not None and not timed_out and
    (exit == 0 or stalled)`) rescue a train+eval that printed its metric and then hung on teardown.
    But BOTH watchdogs can fire on one stage: a run that logs non-finite records and then goes silent
    is stall-killed first, and the drain's final decoder flush confirms the divergence afterwards.
    Reporting that as a plain stall handed the salvage gate a self-reported metric from a training the
    DIVERGE watchdog deliberately failed closed on. Divergence is the stronger, fail-closed verdict,
    so it wins — `RunResult` carries no `diverged` field, which is why the pair is resolved here."""
    return bool(signals.get("stalled")) and not signals.get("diverged")


def safe_stage_name(name: str) -> bool:
    """True when `name` is a filesystem-safe stage slug (see `_STAGE_NAME_RE`): rejects separators,
    drives, control/NUL bytes, and `.`/`..` dot segments that would escape the log directory."""
    return bool(name) and ".." not in name and bool(_STAGE_NAME_RE.match(name))


def _dig(obj, key: str):
    """Fetch a possibly-dotted key from nested dicts: 'metrics.val_acc'.

    `key` comes from the eval spec, which Genesis authors from LLM JSON and `_valid_metric_kind`
    validates only for `kind` — so a natural model error like `"key": ["metrics", "val_acc"]` (a list
    instead of the dotted string) used to raise AttributeError from `key.split(".")`. That escaped
    `read_metric` into the eval worker, whose only handler is `except GpuPinUnenforceable`, tearing the
    run down with NO terminal event for the node and re-crashing on every resume. Abstain instead —
    the node fails with no_metric, exactly as the sibling `group` coercion does.
    """
    if not isinstance(key, str):
        return None
    cur = obj
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _regex_metric(text: str, pattern: str, group=1) -> Optional[float]:
    # A bad operator-supplied pattern (re.error), an out-of-range group (IndexError), OR a non-integer
    # `group` (int() raising TypeError/ValueError on e.g. "x"/"1.5"/None) must all read as "no metric",
    # not crash the eval — every other malformed-spec branch in read_metric fails the NODE, not the run.
    # Coerce inside the try so a hostile/typo'd `group` can't propagate out of read_metric and tear the
    # eval task down with no terminal event (which then re-crashes deterministically on every resume).
    try:
        group = int(group)
        rx = re.compile(pattern)

        def _last(s):
            last = None
            for m in rx.finditer(s):   # take the LAST match in this window (final epoch, etc.)
                last = m
            return last

        # Bound the input: an operator/agent-authored pattern run over the FULL stdout can ReDoS-hang
        # the engine thread on a pathological regex. The metric is usually at the TAIL (final epoch),
        # so scan the last ~200k chars first; but a script that prints the metric EARLY and then dumps
        # a long report/prediction log would lose it to a tail-only cap, so fall back to the HEAD 200k
        # when the tail has no match. Bounded to 2×200k either way — the ReDoS ceiling is preserved.
        if len(text) > 200_000:
            last = _last(text[-200_000:]) or _last(text[:200_000])
        else:
            last = _last(text)
        return _to_float(last.group(group)) if last else None
    except (re.error, IndexError, TypeError, ValueError):
        return None


# Freshness-gate slack (seconds): allow a metric file whose mtime is up to this far BEFORE the eval
# start to still count as fresh, absorbing coarse filesystem mtime granularity (some mounts floor to
# 1s) + minor clock skew. Small vs. the real staleness case (a prior attempt's artifact is seconds-to-
# minutes old, well past this), so it never lets a genuinely stale file through.
_FRESH_EPS = 2.0


def _file_is_fresh(p: Path, since: Optional[float]) -> bool:
    """True if the metric-source file `p` was (re)written by the CURRENT eval — its mtime is at/after
    the eval start (minus _FRESH_EPS). `since=None` disables the gate (non-eval / legacy callers).
    Guards the workdir-reuse trap: a successful-looking command that produced NO new output would else
    let a STALE prior-attempt artifact (predictions/metrics file lingering in a coarsely-keyed, un-
    cleaned workdir) be read as this eval's result and promote a false metric (doc 17 §6.3)."""
    if since is None:
        return True
    try:
        return p.stat().st_mtime >= since - _FRESH_EPS
    except OSError:
        return False


# Ceiling on a HOST read of a CANDIDATE-written metric/prediction file. The stdout path is already
# bounded (`max_output_bytes`) because unbounded host-RAM buffering is a DoS (sandbox.run_argv); the
# file readers were NOT. Under the untrusted tier the candidate writes into its bind-mounted workdir,
# so an adversarial multi-GB predictions.json / metrics file, slurped whole via read_text on the HOST,
# OOM-kills the engine — not just the one node. A real metric line is a few bytes and even a large
# held-out prediction set is tens of MB, so reject a file above this ceiling as pathological (fail the
# NODE, not the run). Labels are host-held (trusted) and read separately, so this bounds only the
# candidate's own output.
_MAX_METRIC_FILE_BYTES = 256 * 1024 * 1024   # 256 MiB


def read_candidate_file(p) -> Optional[str]:
    """Read a candidate-written metric/prediction/submission file, size-bounded so a huge adversarial
    file cannot OOM the host. Returns None if the file is missing, unreadable, or larger than
    _MAX_METRIC_FILE_BYTES. The eval command has already exited before this runs, so stat().st_size is
    a stable, race-free gate (no concurrent writer). utf-8-sig strips a UTF-8 BOM (common on
    Windows-written files) that would otherwise make json.loads fail / a first-line regex miss.

    PUBLIC, AND THE ONE DOOR (review 2026-09-22, RTA-02). It was `_read_metric_file`, private to this
    module, so every other host-side reader of the SAME candidate bytes — the MLE-bench search-split
    grade, the generic host grade, the holdout scorer, the private grade — re-spelled `read_text` and
    got no bound: a sparse multi-GB `predictions.json` took down the ENGINE, not the node. Path
    CONFINEMENT stays the caller's (`_candidate_output`, `_confined`); this owns only the SIZE rule."""
    # A REGULAR file, opened without blocking, the entry opened the one checked, a link FOLLOWED
    # (confinement is the caller's) — `core/node_evidence.py::read_bounded_regular_target`, whose
    # docstring has the FIFO this used to wait on forever (critic 2026-09-26).
    data = read_bounded_regular_target(p, _MAX_METRIC_FILE_BYTES, refuse_larger=True)
    if data is None:
        return None
    # `read_text`'s own decoding, universal newlines included, so no reader sees other text.
    return data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


_read_metric_file = read_candidate_file


def _confined(workdir, rel) -> Optional[Path]:
    """``workdir / rel``, resolved — or None when it does not land INSIDE ``workdir``.

    THE containment guard for every metric-source path, written once (doc 25 RA-05) instead of the
    three hand-copies it replaces. `.resolve()` collapses `..` and symlinks, so an absolute `path` in
    the spec, a `../` traversal, and a symlink pointing out of the sandbox all fail here alike.

    What it is guarding is not uniform, which is why a fourth reader forgetting it is the plausible
    next bug rather than a cosmetic one: for the file readers and for `host_score`'s predictions it
    stops an answer-key (or planted-result) read; for the `adapter` reader it stops an arbitrary
    HOST .py being handed to `runpy`, i.e. code execution.

    A failure out of `.resolve()` is a REFUSAL, not a crash: a malformed spec must fail the NODE,
    like every other malformed-spec branch here, not take down the run.

    `RuntimeError` is in that list deliberately, and it is a FIX, not a widening for tidiness. All
    three hand-copies caught only `(OSError, ValueError)`, but `Path.resolve()` raises
    `RuntimeError("Symlink loop from ...")` — and the candidate can CREATE that loop inside its own
    workdir at eval time (`ln -s b a; ln -s a b`, then a `file_json` spec naming `a`). Pre-extraction
    that escaped `read_metric` and took down the run instead of failing the node.
    """
    # `resolve_refusing_loops`: Python 3.13's non-strict `resolve()` stopped raising on a loop, and
    # this guard then ACCEPTED one; the helper restores the refusal on every version.
    from looplab.core.pathsafe import resolve_refusing_loops
    try:
        path = resolve_refusing_loops(Path(workdir) / rel)
        return path if _is_within(path, Path(workdir).resolve()) else None
    except (OSError, ValueError, RuntimeError):
        return None



def declared_failure_reason(stdout: str) -> Optional[str]:
    """A reason the operator-pinned eval STATED about its own outcome, or None.

    Read from the same last-JSON-line channel the metric uses, under the key
    `looplab_failure_reason`, and validated against `engine/triage.py::DECLARABLE_REASONS` THERE
    rather than here — this function reports what was said; that set decides what may be said. An
    unparseable or absent value is None, never an exception: an eval that says nothing is the
    ordinary case, and a malformed line must not change how the node is classified.
    """
    for line in reversed(str(stdout or "").splitlines()[-200:]):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            row = bounded_json_loads(line)
        except (ValueError, RecursionError):
            # RecursionError too: this runs on EVERY command-eval result, outside any guard, and a
            # line nested past ~1,000 levels raised it straight out of the eval (critic 2026-09-26).
            continue
        if isinstance(row, dict) and isinstance(row.get("looplab_failure_reason"), str):
            return row["looplab_failure_reason"][:64]
    return None


def _read_stdout_json(stdout, workdir, spec, wrap, since, env=None) -> Optional[float]:
    return json_line_metric(stdout, spec.get("key", "metric"))


def regex_pattern(spec) -> object:
    """The regex a `*_regex` reader applies: `pattern`, else `key` — the tolerant fallback kept for
    composable authoring. The ONE resolution both readers and `metric_spec_pattern_error` read, so
    the submit-time check cannot accept a spec the reader would resolve differently."""
    return spec.get("pattern") or spec.get("key")


def _read_stdout_regex(stdout, workdir, spec, wrap, since, env=None) -> Optional[float]:
    pat = regex_pattern(spec)
    return _regex_metric(stdout, pat, spec.get("group", 1)) if pat else None


def _read_file(stdout, workdir, spec, wrap, since, env=None) -> Optional[float]:
    """`file_json` / `file_regex`: parse a file the candidate wrote into its own workdir."""
    fp = spec.get("path")
    if not fp:
        return None                                 # malformed spec must fail the NODE, not crash the run
    p = _confined(workdir, fp)
    if p is None or not p.is_file():
        return None
    if not _file_is_fresh(p, since):
        return None                                 # stale prior-attempt file in a reused workdir
    text = _read_metric_file(p)                      # size-bounded: a huge candidate file can't OOM the host
    if text is None:
        return None
    if spec.get("kind") == "file_regex":
        pat = regex_pattern(spec)
        return _regex_metric(text, pat, spec.get("group", 1)) if pat else None
    try:
        return _to_float(_dig(bounded_json_loads(text), spec.get("key", "metric")))
    except (ValueError, RecursionError):
        # A file the CANDIDATE wrote: malformed (`JSONDecodeError` is a `ValueError`), an integer
        # literal past 4,300 digits (a plain `ValueError`) or nested past ~1,000 levels
        # (`RecursionError`) is no metric — and must not raise out of the eval (critic 2026-09-26,
        # driven: `node_failed engine_error`, run paused, through the metric AND a constraint).
        return None


def _read_host_score(stdout, workdir, spec, wrap, since, env=None) -> Optional[float]:
    # B1 host-side scoring (trust): the candidate WRITES predictions into its workdir; the HOST
    # scores them against held-out labels it holds at a path OUTSIDE the candidate's workspace
    # (never mounted under the untrusted tier, never writable by the candidate). The metric is
    # computed here, on the host — the candidate cannot self-report or see the labels. This turns
    # `stdout_json` self-reporting into an enforced guarantee for untrusted real tasks.
    #
    # Contain the CANDIDATE-controlled predictions path INSIDE the workdir. A `../preds.json` (or an
    # absolute path, or a symlink out) would read a stale/planted file outside the attempt workspace
    # and could return a perfect score (arch-review §3 P0-7). Labels are guarded to be OUTSIDE the
    # workspace below; predictions must be INSIDE it.
    preds_path = _confined(workdir, spec.get("predictions", "predictions.json"))
    if preds_path is None:
        return None
    # A host_score spec with no `labels` path is malformed — `_valid_metric_kind` accepts it (it
    # only checks `kind`), so guard here and FAIL THE NODE (return None) rather than raising a
    # KeyError that has no terminal event and crashes the whole run (like every other malformed-spec
    # branch in this function).
    _lbl = spec.get("labels")
    if not _lbl:
        return None
    labels_path = Path(_lbl).resolve()   # operator-declared host path (trusted)
    # Enforce the invariant the docstring asserts: the answer key must live OUTSIDE the
    # candidate's workspace. Under the untrusted/hostile tier the whole MOUNT ROOT (the run root)
    # is bind-mounted into the container — not just the eval cwd — so a labels path anywhere under
    # the mount root is readable AND writable by the candidate, defeating held-out grading. Guard
    # against the mounted root when a docker wrap is active (it's a strict superset of the cwd);
    # fall back to the cwd otherwise. Fail loud on misconfig.
    guard_root = Path(workdir).resolve()
    mount_root = getattr(wrap, "_mount_root", None) if wrap is not None else None
    if mount_root:
        guard_root = Path(mount_root).resolve()
    if _is_within(labels_path, guard_root):
        # FAIL THE NODE, NOT THE RUN. "Fail loud on a misconfiguration" was loud in the wrong
        # direction: this raise escapes `read_metric`, `run_command_eval` AND `_run_eval` — measured
        # — and `engine/evaluate.py`'s only handler around the eval worker is
        # `except GpuPinUnenforceable`, while the orchestrator's dispatchers wrap `_evaluate` in
        # try/FINALLY, not except. So an operator whose held-out labels happen to sit under the run
        # root got NO TERMINAL EVENT and a run that re-died on every resume. That is exactly the
        # failure class `READER_PATH_KEYS` exists to prevent, one reader over. Reachable from three
        # call sites (the primary read, `_violations`, and the drift `cross_check`), and every other
        # malformed-spec branch in this module returns None — this was the one that did not.
        #
        # The loudness belongs at SUBMIT time, where the operator can still fix it, not at score time
        # inside a worker thread. Here it scores nothing and says so — and the submit-time refusal
        # that makes "scores nothing" something an operator hears about is `host_score_labels_error`,
        # asked by `adapters/repo_task.py::EvalSpec` before the run starts. This branch stays because
        # that refusal cannot reach every spec that gets here: `_grandfathered` reloads a run's
        # recorded `task.snapshot.json` without re-validating it (invariant #6).
        logging.getLogger(__name__).error(
            "host_score labels path %s is inside the candidate workspace %s — it would be "
            "mounted/writable by the candidate. Place the held-out labels outside the eval "
            "workspace. This eval scores nothing.", labels_path, guard_root)
        return None
    if not preds_path.is_file() or not labels_path.is_file():
        return None
    if not _file_is_fresh(preds_path, since):
        # The candidate's predictions must be written by THIS eval — a stale predictions.json from a
        # prior attempt in a reused workdir could otherwise score as a perfect result (false promo).
        return None
    preds_text = _read_metric_file(preds_path)      # candidate-controlled: size-bounded against host OOM
    if preds_text is None:
        return None
    try:
        preds = bounded_json_loads(preds_text)
        labels = bounded_json_loads(labels_path.read_text(encoding="utf-8-sig", errors="replace"))
    except (ValueError, RecursionError, OSError):   # candidate predictions: see `_read_file`
        return None
    return _to_float(host_score(spec.get("scorer", "rmse"), preds, labels, key=spec.get("key")))


def _read_adapter(stdout, workdir, spec, wrap, since, env=None) -> Optional[float]:
    # A (human-ratified, frozen) agent-written module exposing read_metric(workdir)->
    # float, for an arbitrary tracker (TensorBoard/ClearML/custom). Run as a SUBPROCESS
    # in the workdir (not in-process) so it inherits the same timeout/tree-kill harness
    # and can't hang or crash the orchestrator; its printed metric is parsed back.
    rel = spec.get("path", "LOOPLAB_adapter.py")
    # Contain the adapter module INSIDE the workdir before EXECing it: an absolute or `../` path
    # (or a symlink out) would runpy an arbitrary host .py — a code-exec escape the file readers
    # already guard but this branch did not (arch-review §3 P0-7).
    ap = _confined(workdir, rel)
    if ap is None or not ap.is_file():
        return None
    runner = ("import json, runpy; "
              f"_ns = runpy.run_path({rel!r}); "
              "print(json.dumps({'metric': _ns['read_metric']('.')}))")
    # In the container use its `python` (the host sys.executable path doesn't exist there);
    # locally use the same interpreter that runs the engine.
    argv = (["python", "-c", runner] if wrap else [sys.executable, "-c", runner])
    if wrap:
        argv = wrap(argv, str(workdir))
    # INSIDE THE EVAL'S OWN ENVIRONMENT. This is the one reader that EXECs candidate-lineage code,
    # and it used to pass `env=None` — so it ran in the ENGINE's environment minus secret-named
    # vars: no fence marker, no GPU pin, and none of the operator's declared eval env, which
    # `EvalSpec.env` promises reaches every stage. `run_argv`'s own comment listed the metric
    # adapter among what passes through the fence; it passed through the FUNCTION, not the fence.
    #
    # One parameter buys all three, because `run_argv` derives them from this dict: it reads
    # `FENCE_DIR_ENV` out of it to prepend the fence directory to `PYTHONPATH`, and
    # `CUDA_VISIBLE_DEVICES` out of it for the device pin. `None` still means what it always did
    # (build the default environment), so an eval that declares nothing is byte-identical.
    #
    # The eval-level env, not a stage's: a stage's declared `env` is stage-scoped by declaration and
    # this exec happens after every stage, in the workdir, to read what the eval as a whole produced.
    rc, out, _, to = run_argv(argv, str(workdir),
                               finite_timeout(spec.get("timeout", 120), 120), env, 64_000)
    return json_line_metric(out, "metric") if (rc == 0 and not to) else None


# THE closed set of metric readers, and the only enumeration of it. The kinds used to be spelled out
# three times — this if-chain, `repo_task.EvalSpec._valid_metric_kind`'s local set, and a
# `METRIC_READERS` constant whose docstring claimed to be shared but had zero consumers (doc 25
# RA-04/RA-05). The validator now reads THIS dict, so a new reader is unconfigurable until it is
# registered here, and registering it is what routes it past `_confined`.
METRIC_READERS = {
    "stdout_json": _read_stdout_json,
    "stdout_regex": _read_stdout_regex,
    "file_json": _read_file,
    "file_regex": _read_file,
    "host_score": _read_host_score,
    "adapter": _read_adapter,
}


# The readers whose spec is DEAD without a `path`, registered beside the reader table that decides
# it: `_read_file` returns None the instant `spec["path"]` is missing, while `_read_adapter` DEFAULTS
# its path and the stdout readers have none — so "needs a path" is a per-reader fact, not a property
# of file-ness, and it belongs next to `METRIC_READERS` for the same reason the kind set does (doc 25
# RA-04/RA-05). Without a submit-time check the omission is invisible: `key` is the key INSIDE the
# file (never the file name), so a `{"kind":"file_json","key":"metric"}` spec validates on its kind,
# the run starts, and EVERY node fails `no_metric` with nothing naming the cause.
READERS_REQUIRING_PATH = frozenset({"file_json", "file_regex"})


# The readers whose spec is DEAD without a regex to apply — the `READERS_REQUIRING_PATH` failure for
# the other half of a regex reader's spec (review 2026-09-22, RTA-06). `_read_stdout_regex` and the
# regex branch of `_read_file` return None the instant `regex_pattern` resolves to nothing, and
# `_regex_metric` returns None for a pattern that does not compile or has no group `group` — every one
# of them, deliberately, a node failure rather than a crash. So `{"kind": "stdout_regex"}` validated
# on its kind, the run started, and EVERY node failed `no_metric` with nothing naming the cause, the
# shape `metric_spec_path_error` exists to refuse at submit. 83 of 83 corpus metrics are
# `stdout_regex` (`runtime/metric_subject.py`), so this is the reader the omission would hit.
READERS_REQUIRING_PATTERN = frozenset({"stdout_regex", "file_regex"})

_PATTERN_EXAMPLES = {
    "stdout_regex": '{"kind": "stdout_regex", "pattern": "RECALL@100: ([0-9.]+)"}',
    "file_regex": '{"kind": "file_regex", "path": "train.log", "pattern": "val_loss=([0-9.]+)"}',
}
_PATTERNLESS_COST = "Without a usable `pattern` this reader can never return a value."


def metric_spec_pattern_error(spec, *, consequence: Optional[str] = None) -> Optional[str]:
    """Why a regex reader in `spec` can never read a metric — or None when it can (or when `spec` is
    not a regex reader). The submit-time statement of exactly what `_regex_metric` turns into None:
    no pattern (or a non-string one), a pattern that does not compile, a `group` that `int()` cannot
    read, a group the pattern does not have. `consequence` is the caller's per-slot cost, as for
    `metric_spec_path_error`."""
    if not isinstance(spec, dict):
        return None
    kind = spec_kind(spec)
    if kind not in READERS_REQUIRING_PATTERN:
        return None
    tail = consequence or _PATTERNLESS_COST
    pattern = regex_pattern(spec)
    if not isinstance(pattern, str) or not pattern:
        return (f"metric reader {kind!r} needs a `pattern`: a regex whose capture group (`group`, "
                f"default 1) is the number, e.g. {_PATTERN_EXAMPLES[kind]}. " + tail)
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return f"metric reader {kind!r} `pattern`={pattern[:80]!r} does not compile ({exc}). " + tail
    group = spec.get("group", 1)
    try:
        index = int(group)                     # exactly `_regex_metric`'s coercion
    except (TypeError, ValueError):
        return (f"metric reader {kind!r} `group`={group!r} is not a capture-group number. " + tail)
    if not 0 <= index <= compiled.groups:
        return (f"metric reader {kind!r} reads capture group {index}, but `pattern`="
                f"{pattern[:80]!r} has {compiled.groups}. " + tail)
    return None


def spec_kind(spec) -> str:
    """`spec["kind"]` as something safe to look a reader up BY, defaulting like the readers do.

    Every `kind` lookup in this module goes through here, because the raw value is operator- or
    model-authored JSON and `dict.get` is not total over it: `{"kind": ["file_json"]}` raises an
    uncaught `TypeError: unhashable type: 'list'` out of `METRIC_READERS.get(...)`, which escapes
    `read_metric` into the eval worker exactly as a non-string path slot did — no node terminal, and
    a run that re-dies on every resume. It escaped `metric_spec_path_error` too, so the submit-time
    refusal that exists to catch malformed specs crashed on this one instead of naming it.

    An unhashable or non-string kind resolves to a sentinel that is in no reader table, so it takes
    the SAME route an unknown kind already takes — `read_metric` returns None and the node fails
    `no_metric`, `_valid_metric_kind` refuses it at submit. Deliberately not `"stdout_json"`: that is
    the default for an ABSENT kind, and silently scoring a malformed spec with the default reader
    would turn a typo into a plausible-looking metric.
    """
    kind = spec.get("kind", "stdout_json") if isinstance(spec, dict) else "stdout_json"
    return kind if isinstance(kind, str) else "\x00unhashable-or-non-string-kind"


# The spec keys each reader turns into a FILESYSTEM PATH, and the only enumeration of them. This is
# NOT `READERS_REQUIRING_PATH` and must not be folded into it: "needs a path" and "names a path" are
# different facts about a reader. `_read_adapter` DEFAULTS its path (so it needs none) and still
# builds one out of `spec["path"]` whenever the operator supplies one; `_read_host_score` names TWO
# files, under other key names entirely, and one of them (`labels`) is the HOST-held answer key that
# goes to `Path(...)` DIRECTLY rather than through `_confined` — so it is not even a `_confined`
# call site, and a table keyed on "does this reader call `_confined`" would miss it.
# It sits beside `METRIC_READERS` for the same reason the kind set does: a new reader whose path slot
# is missing here is one `Path(workdir) / 123` away from taking the RUN down (see
# `metric_spec_path_error` and `read_metric`, which are its two consumers).
READER_PATH_KEYS = {
    "file_json": ("path",),
    "file_regex": ("path",),
    "adapter": ("path",),
    "host_score": ("predictions", "labels"),
}


# The corrected spec shown alongside a refusal, per reader. `file_json`/`file_regex` keep verbatim the
# example the missing-`path` message has always shown (tests pin the literal); `adapter` and
# `host_score` are reachable only through the non-string check and need their own, because telling a
# `host_score` author to put the file in `path` sends them to a spec that reads nothing.
_PATH_EXAMPLES = {
    "file_json": '{"kind": "file_json", "path": "metrics.json", "key": "metric"}',
    "file_regex": '{"kind": "file_regex", "path": "metrics.json", "key": "metric"}',
    "adapter": '{"kind": "adapter", "path": "LOOPLAB_adapter.py"}',
    "host_score": ('{"kind": "host_score", "predictions": "predictions.json", '
                   '"labels": "/held-out/labels.json", "scorer": "rmse"}'),
}


# EVERY key each reader reads — its whole VOCABULARY — and the only enumeration of it (review
# 2026-09-22, RTA-06; doc 50 RA-04). It sits beside `METRIC_READERS`, `READERS_REQUIRING_PATH` and
# `READER_PATH_KEYS` for their reason: it is a per-reader fact, decided by the reader functions above
# (`tests/test_eval_reader_paths.py` holds each function's `spec` reads to its kind's row by AST, and
# the row set to the reader table, both ways). What it is FOR: a key a reader never reads is not an
# error the reader can report — it is simply ignored, so a typo in a declaration VANISHES. Measured
# with the readers as they are: `{"kind": "stdout_regex", "patern": …}` reads nothing on every node,
# and a constraint whose bound is typed `mx` is never enforced — the gate the operator declared does
# not exist, and nothing anywhere says so. The slot-level keys a reader spec may ALSO carry
# (`direction` on an `eval.metrics` entry, `name`/`min`/`max` on a constraint) are the SLOT's facts
# and live with the slots (`adapters/repo_task.py::_SLOT_READER_KEYS`).
READER_KEYS = {
    "stdout_json": frozenset({"kind", "key"}),
    "stdout_regex": frozenset({"kind", "pattern", "key", "group"}),
    "file_json": frozenset({"kind", "path", "key"}),
    "file_regex": frozenset({"kind", "path", "pattern", "key", "group"}),
    "host_score": frozenset({"kind", "predictions", "labels", "scorer", "key"}),
    "adapter": frozenset({"kind", "path", "timeout"}),
}


def metric_spec_vocabulary_error(spec, *, slot_keys: frozenset = frozenset()) -> Optional[str]:
    """Why `spec` declares something no reader will read — or None when every key is read.

    Two halves, in the order they can be decided. The KIND first: an unknown one (a typo, or a
    non-string `spec_kind` cannot even hash) reads nothing — `read_metric` returns None, which a
    gate slot turns into a dropped metric, an unverifiable constraint or a drift failure on every
    node. Then the KEYS: anything outside the reader's `READER_KEYS` row and the slot's own
    `slot_keys` is ignored by every reader, so what it says is dropped. A key starting with `_` is a
    COMMENT (`refuse_unknown_task_keys`' convention), never refused.

    Asked of the three GATE slots (`metrics`, `constraints`, `cross_check`); the primary `metric`
    has its own kind refusal (`EvalSpec._valid_metric_kind`) and a wider vocabulary of its own.
    """
    if not isinstance(spec, dict):
        return None
    kind = spec_kind(spec)
    if kind not in READER_KEYS:
        return (f"`kind` {spec.get('kind')!r} is not a metric reader, so this reader reads nothing "
                f"on every node. Use one of {sorted(READER_KEYS)} (HOW to read the value, e.g. "
                f"stdout_json).")
    allowed = READER_KEYS[kind] | slot_keys
    unknown = sorted(str(k) for k in spec
                     if not (isinstance(k, str) and (k.startswith("_") or k in allowed)))
    if not unknown:
        return None
    one = len(unknown) == 1
    return (f"unknown key{'' if one else 's'} {', '.join(repr(k) for k in unknown)} for a "
            f"{kind!r} reader: nothing reads {'it' if one else 'them'}, so what "
            f"{'it declares' if one else 'they declare'} is silently dropped. Known keys here: "
            f"{', '.join(sorted(allowed))}.")


def _nonstring_path_slot(spec) -> Optional[tuple]:
    """The first `(key, value)` of `spec` that names a metric-source FILE but is not a string.

    ONE statement of the rule for two consumers whose jobs differ: `metric_spec_path_error` turns it
    into a submit-time refusal naming the field, and `read_metric` into a runtime ABSTENTION (the node
    fails `no_metric`, like every other malformed-spec branch here) for the documents that refusal can
    never reach — `adapters/repo_task.py::_grandfathered` reloads a run's recorded `task.snapshot.json`
    WITHOUT re-validating it, which is exactly the spec that has already proved it crashes.

    An ABSENT slot is not this function's business — whether a reader is dead without its path is the
    per-reader fact `READERS_REQUIRING_PATH` holds. `str` is the only accepted spelling on purpose:
    these specs are authored as JSON, where a path is a string, and every other type either raises
    TypeError out of the path constructor (int/float/list/dict, and `bytes` too) or would need
    confinement re-derived for a second representation.
    """
    for slot in READER_PATH_KEYS.get(spec_kind(spec), ()):
        value = spec.get(slot)
        if value is not None and not isinstance(value, str):
            return slot, value
    return None


# The slot-agnostic tail of the refusal. WHAT a pathless reader costs depends on which slot it is
# in, and the four costs are genuinely different — measured: a pathless `metrics` entry is dropped
# from the node's report, a pathless `constraints` entry reads as unverifiable (which `_violations`
# counts as a violation, so EVERY node is excluded from best-selection), a pathless `cross_check`
# makes `_drift` fail closed (so every node's metric is discarded), and only the primary `metric`
# fails `no_metric`. A message naming the WRONG symptom is worse than one naming none — it sends the
# operator hunting the wrong failure — so the consequence sentence is the CALLER's
# (`adapters/repo_task.py::_PATHLESS_COST` holds the four), and only this always-true fallback,
# "which readers need a path", and the corrected example live here.
_PATHLESS_COST = "Without `path` this reader can never return a value."


def metric_spec_path_error(spec, *, consequence: Optional[str] = None) -> Optional[str]:
    """Why `spec` can never read a metric for want of a usable `path` — or None when it can.

    A PRESENT but NON-STRING path slot is rejected too, and is the worse of the two failures: it takes
    down the RUN rather than failing the node. `_confined` catches only
    (OSError, ValueError, RuntimeError), so `Path(workdir) / 123` raises an uncaught TypeError out of
    `read_metric`, as does `_read_host_score`'s `Path(<labels>).resolve()`; the eval worker's only
    handler is `except GpuPinUnenforceable` (`engine/evaluate.py`), so the node gets NO terminal event
    and the run re-dies on every resume.

    That check is asked of EVERY reader that builds a path out of the spec (`READER_PATH_KEYS`), not
    only the two that REQUIRE one. It used to sit INSIDE the `kind not in READERS_REQUIRING_PATH`
    early exit, which is why it protected `file_json`/`file_regex` alone and left `adapter`'s `path`
    and `host_score`'s `predictions`/`labels` behind it — all three measured to raise TypeError out of
    a real `read_metric` call. Do NOT fix that by adding those kinds to `READERS_REQUIRING_PATH`: a
    MISSING path is a per-reader fact and stays exactly as it was (`_read_adapter` defaults its path,
    the stdout readers have none), while a non-string one is universal.

    `consequence`: the caller's MEASURED failure mode for its own reader slot (see `_PATHLESS_COST`).
    """
    if not isinstance(spec, dict):
        return None
    kind = spec_kind(spec)
    bad = _nonstring_path_slot(spec)
    if bad is not None:
        slot, value = bad
        return (f"metric reader {kind!r} needs `{slot}` to be a STRING file path, got "
                f"{type(value).__name__}: {str(value)[:60]!r}. e.g. {_PATH_EXAMPLES[kind]}")
    if kind not in READERS_REQUIRING_PATH:
        return None
    path = spec.get("path")
    if isinstance(path, str) and path.strip():
        return None
    example = _PATH_EXAMPLES[kind]
    return (f"metric reader {kind!r} needs a `path`: the file the eval writes, relative to the node's "
            f"eval workdir. e.g. {example} — `key` is the key INSIDE that file, not the file name. "
            + (consequence or _PATHLESS_COST))


# The submit-time half of `_read_host_score`'s held-out-labels invariant, and the reason it has to
# exist SEPARATELY from the runtime check. The runtime one used to RAISE, which killed the run (no
# terminal event, re-dying on every resume — see `_read_host_score`); it now logs and scores nothing,
# which is the only safe thing to do inside an eval worker. But "this eval scores nothing" is a
# whisper: every node fails `no_metric` and the run finishes with no best node, exactly the shape
# `_PATHLESS_COST` was written for. An operator has to hear about it while they can still move the
# file, so the loudness moved HERE — asked once, before the run starts, by
# `adapters/repo_task.py::EvalSpec`.
_LABELS_REQUIRED = (
    'metric reader \'host_score\' needs `labels`: the HOST-held answer key it scores the '
    'candidate\'s predictions against, e.g. {"kind": "host_score", "predictions": '
    '"predictions.json", "labels": "/held-out/labels.json", "scorer": "rmse"}. Without it the '
    'reader scores nothing and every node fails no_metric.')
_LABELS_RELATIVE = (
    "host_score `labels`={path!r} is a RELATIVE path. It is resolved against whatever working "
    "directory the ENGINE process happens to have — not the eval workdir — so which file is graded "
    "depends on where the run was launched from, and a run started inside the run directory grades "
    "against a file the candidate can write. Give the absolute host path to the held-out labels.")
_LABELS_INSIDE = (
    "host_score `labels`={path!r} resolves INSIDE the candidate workspace {root!r}. Held-out labels "
    "are the one thing the candidate must not be able to read or rewrite — under the untrusted tier "
    "the whole run root is bind-mounted into the container — so this defeats host-side grading "
    "entirely. Place the labels outside the run directory. (At score time the reader refuses this "
    "spec and the node gets NO metric, so the run would produce no best node either.)")


def host_score_labels_error(spec, *, workspace_root=None) -> Optional[str]:
    """Why this `host_score` spec's held-out labels are unusable — or None when they are fine.

    The rule `_read_host_score` enforces at score time, stated once so a submit surface can refuse it
    while the operator can still act. Three failures, and they are not the same failure:

      * ABSENT `labels` — the reader returns None for every node, and nothing anywhere says why.
      * RELATIVE `labels` — `Path(labels).resolve()` binds to the ENGINE process's cwd. Which file is
        graded then depends on the launch directory, and this is also the most common way a labels
        path ends up inside the workspace by accident.
      * INSIDE the workspace — the invariant itself. `workspace_root` is the run directory (the
        docker tier bind-mounts the whole of it, so it is the guard root a real eval uses); omit it
        and only the two spec-local rules are checked, which is what a caller that does not yet know
        where the run will live can honestly say.

    Non-`host_score` specs are None: this is one reader's rule, asked of every reader slot.
    """
    if not isinstance(spec, dict) or spec_kind(spec) != "host_score":
        return None
    labels = spec.get("labels")
    if labels is None or (isinstance(labels, str) and not labels.strip()):
        return _LABELS_REQUIRED
    if not isinstance(labels, str):
        return None                       # `metric_spec_path_error` owns the non-string slot message
    if not os.path.isabs(labels):
        return _LABELS_RELATIVE.format(path=labels)
    if workspace_root is None:
        return None
    try:
        inside = _is_within(Path(labels).resolve(), Path(workspace_root).resolve())
    except (OSError, ValueError, RuntimeError):
        return None                       # an unresolvable path is not evidence of a violation
    return _LABELS_INSIDE.format(path=labels, root=str(workspace_root)) if inside else None


def read_metric(stdout: str, workdir: str, spec: dict, wrap=None,
                since: Optional[float] = None, env: Optional[dict] = None) -> Optional[float]:
    """Read the metric for one eval according to `spec` (an eval_spec['metric']). Built-in
    readers parse host files/stdout in-process (data, never code). The `adapter` reader EXECS
    agent-authored code, so under the untrusted tier it must run in the same sandbox as the
    eval — pass `wrap` (from make_docker_wrap) to run it inside the container.

    `since` (eval start time, from run_command_eval): FILE-based readers reject a metric-source file
    older than it — a stale artifact left in a reused workdir must not read as this eval's result.

    An unknown `kind` returns None (the node fails with no_metric) exactly as the old if-chain's
    fall-through did; `_valid_metric_kind` is what turns it into a submit-time error instead."""
    # A PRESENT but non-string path slot is a REFUSAL here, not a crash — the same rule
    # `metric_spec_path_error` refuses at SUBMIT, asked again at RUNTIME because the submit-time
    # refusal cannot reach every spec that gets here: `adapters/repo_task.py::_grandfathered` reloads
    # a run's recorded `task.snapshot.json` without re-validating it (CLAUDE.md invariant #6), so a
    # document authored before the refusal existed still runs. Without this the malformed spec raises
    # TypeError out of `_confined`/`Path(...)` (neither of which catches it) into the eval worker,
    # whose only handler is `except GpuPinUnenforceable` — the node gets no terminal event and the RUN
    # dies, then re-dies on every resume. Failing the node is what every other malformed-spec branch
    # in this module does.
    if _nonstring_path_slot(spec) is not None:
        return None
    reader = METRIC_READERS.get(spec_kind(spec))
    return reader(stdout, workdir, spec, wrap, since, env) if reader is not None else None


def _is_within(child: Path, parent: Path) -> bool:
    """True if `child` is `parent` or nested under it (both already resolved)."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


# Default keys probed when coercing a dict payload to a list. The CANDIDATE-controlled
# predictions payload is restricted to a single canonical key so a candidate can't ship
# several arrays and let key-precedence pick the most favorable one (it must be a bare list
# or live under the explicit `key`/"predictions"). The host-held labels keep the full set.
_PRED_KEYS = ("predictions",)
_LABEL_KEYS = ("predictions", "preds", "y", "labels", "values")


def _as_list(obj, key: Optional[str], fallbacks: tuple[str, ...] = _LABEL_KEYS):
    """Coerce a predictions/labels payload to a flat list: a bare list, or `obj[key]` (e.g.
    {"predictions": [...]}), or the first of `fallbacks` present in the dict."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        if key and key in obj:
            return obj[key]
        for cand in fallbacks:
            if cand in obj:
                return obj[cand]
    return None


def _label_eq(a, b) -> bool:
    """Discrete-label equality for accuracy/error_rate. Treats numerically-equal encodings
    as equal (int 1 == float 1.0 == str "1") so a JSON-stringified or float-encoded class
    label still matches, while a genuine non-label value (a probability 0.999) stays unequal."""
    if a == b:
        return True
    try:
        return float(a) == float(b)
    except (TypeError, ValueError, OverflowError):   # a 401-digit int is no label a float can hold
        return False


def host_score(scorer: str, preds, labels, *, key: Optional[str] = None) -> Optional[float]:
    """B1: compute a metric on the HOST from candidate predictions + held-out labels. Built-in,
    dependency-free scorers (data, never agent code). Returns None on shape/empty mismatch."""
    yp = _as_list(preds, key, _PRED_KEYS)            # candidate payload: no key-shopping
    yt = _as_list(labels, key, _LABEL_KEYS)          # host labels: full fallback set
    if not isinstance(yp, list) or not isinstance(yt, list) or not yt or len(yp) != len(yt):
        return None
    try:
        if scorer in ("rmse", "mse", "mae"):
            errs = [(float(a) - float(b)) for a, b in zip(yp, yt)]
            if scorer == "mae":
                return sum(abs(e) for e in errs) / len(errs)
            mse = sum(e * e for e in errs) / len(errs)
            return mse if scorer == "mse" else mse ** 0.5
        if scorer in ("accuracy", "acc"):
            return sum(1 for a, b in zip(yp, yt) if _label_eq(a, b)) / len(yt)
        if scorer == "error_rate":
            return 1.0 - sum(1 for a, b in zip(yp, yt) if _label_eq(a, b)) / len(yt)
    except (TypeError, ValueError, OverflowError, RecursionError):
        # The predictions are the CANDIDATE's: `float()` of a 401-digit integer overflows, and two
        # deeply nested values compared recurse. Unscorable is no metric, never an exception out of
        # the eval (critic 2026-09-26, driven: `node_failed engine_error`, run paused).
        return None
    return None


def _fmt(v) -> str:
    """Format a param value for a CLI override: integral floats as ints (epochs=50, not
    epochs=50.0), everything else as-is."""
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return str(v)
    if not math.isfinite(f):        # inf/-inf/nan: int(f) below raises OverflowError/ValueError, which
        return repr(f)              # would crash build_command with no terminal event — pass it through
    return str(int(f)) if f == int(f) else repr(f)


def expand_params(argv: list, params: Optional[dict]) -> list:
    """Substitute a standalone `%params%` token in an argv list with the node's params rendered as
    `--key value` items (integral floats as ints). This is the EXPLICIT, opt-in way hyperparameters
    reach a command or a pipeline stage: the Developer/operator writes `%params%` exactly where the
    flags belong. No `%params%` token -> the argv is returned unchanged (params are baked into the
    code by the Developer, or the run doesn't tune params). Passing no params just drops a stray
    token. Used for both the single `cmd` and each stage command."""
    if "%params%" not in argv:
        return list(argv)
    out = []
    for a in argv:
        if a == "%params%":
            for k, v in (params or {}).items():
                out.append(f"--{k}")
                out.append(_fmt(v))
        else:
            out.append(a)
    return out


# ----------------------------------------------------------- the HOST scorer stage (doc 52 row 10a)
# The one stage of a pipeline the CANDIDATE did not write and cannot reach: the operator's own scoring
# program, named by an ABSOLUTE path outside every editable tree (`adapters/repo_task.py::
# HostScorerSpec` refuses anything else at submit), appended by `engine/eval_stages.py::
# _resolve_stages` as the final `score` stage and stamped with `HOST_STAGE_KEY`. The key is
# ENGINE-STAMPED and never declarable: it is deliberately absent from `STAGE_KEYS`, so a Developer
# manifest or an operator `cmd.stages` entry carrying it is refused by `validate_stages` like any
# other unknown key, and only the engine-built stage can carry it.
#
# What it buys is the AIRA2 property the repo family lacked — the number every candidate is ranked
# by is computed by code and data the host holds constant — and the record that proves it:
# `host_scorer_receipt` digests the program at the stage's start, so two nodes scored by different
# bytes are distinguishable after the fact. The candidate's own printed number is still read (off
# the stage BEFORE this one) and recorded as `RunResult.self_metric`, never selected on.
HOST_STAGE_KEY = "host"
# The engine-stamped names under which `_host_scorer_stage` hands the host stage the task's
# `host_scorer.would_be_key` / `diagnosis_key` — the keys of the SCORER'S result row read on a
# refusal (`_host_refusal_readings`). Engine-owned like `HOST_STAGE_KEY`: no declarer writes them.
HOST_WOULD_BE_KEY = "host_would_be_key"
HOST_DIAGNOSIS_KEY = "host_diagnosis_key"
# The most of the scorer's diagnosis the engine carries to the judge and the repair.
HOST_DIAGNOSIS_CHARS = 2000


def _host_refusal_readings(stage: dict, text: str) -> tuple:
    """`(would_be, diagnosis)` a refusing host stage's own result row carries, under the keys the
    task declared and the engine stamped (`HOST_WOULD_BE_KEY` / `HOST_DIAGNOSIS_KEY`); None for a key
    not declared or not printed. The LAST occurrence decides for both, as for the numeric contract
    itself, and the diagnosis is capped at `HOST_DIAGNOSIS_CHARS`."""
    stage = stage if isinstance(stage, dict) else {}
    wb_key, dg_key = stage.get(HOST_WOULD_BE_KEY), stage.get(HOST_DIAGNOSIS_KEY)
    would_be = last_values(text, [wb_key]).get(wb_key) if isinstance(wb_key, str) and wb_key else None
    diagnosis = last_json_string(text, dg_key) if isinstance(dg_key, str) and dg_key else None
    diagnosis = (diagnosis.strip()[:HOST_DIAGNOSIS_CHARS] or None) if diagnosis else None
    return would_be, diagnosis
# The standalone argv token a host scorer writes where the candidate's artifact path belongs:
# expanded at the score stage's start from the metric subject the engine has just bound, i.e. the
# ONE artifact `eval.metric.subject` / `subject_glob` declared and the pipeline produced.
SUBJECT_TOKEN = "%subject%"


def host_program_token(argv) -> Optional[str]:
    """The host scorer's PROGRAM: the first argv token that is an absolute path (`python
    /opt/scorers/score.py …` -> `/opt/scorers/score.py`), or None when the argv names none.

    ONE rule for the submit-time refusal (`HostScorerSpec`) and the runtime receipt
    (`host_scorer_receipt`), so what the operator was told is outside the editable tree is the file
    whose digest lands on the record. An interpreter token (`python`, `python3.11`, a venv binary)
    is skipped even when absolute; a `-m module` form names no file and is refused at submit for
    exactly that reason — a program the receipt cannot digest cannot be shown constant.
    """
    for tok in (argv or []):
        if not isinstance(tok, str) or not os.path.isabs(tok):
            continue
        base = os.path.basename(tok)
        if re.match(r"^python(\d+(\.\d+)?)?(\.exe)?$", base):
            continue
        return tok
    return None


def host_scorer_receipt(argv, workdir) -> dict:
    """What produced this host-scored number: `{argv, program, program_sha256, program_size}`.

    Digested at the score stage's START (the same instant the metric subject is bound), so a
    scorer rewritten while the stage runs is caught at the next node, and a reader comparing two
    nodes' receipts compares the bytes that actually ran. `program_sha256` is None when the
    program cannot be read, which the receipt SAYS rather than omits — "held constant" must never
    be inferable from an absent field.
    """
    import hashlib
    receipt: dict = {"argv": [str(a) for a in (argv or [])], "program": None,
                     "program_sha256": None, "program_size": None}
    program = host_program_token(argv)
    if program is None:
        return receipt
    receipt["program"] = program
    digest = hashlib.sha256()
    size = 0
    try:
        with open_untrusted_regular(Path(program).resolve(strict=True)) as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
    except (OSError, ValueError, RuntimeError):
        return receipt
    receipt["program_sha256"] = digest.hexdigest()
    receipt["program_size"] = size
    return receipt


def expand_subject(argv: list, metric_subject: Optional[dict],
                   workdir: Optional[str] = None) -> tuple[list, Optional[str]]:
    """Substitute a standalone `%subject%` token with the ONE bound subject path, or say why not.

    `(argv, None)` when the token is absent or exactly one subject bound; `(argv, problem)` when the
    token is present and no unique bound subject exists — an undeclared subject, an unbound one
    (`missing`/`ambiguous`/`stale`, in the record's own words), or several. The problem is phrased
    for the stage row: it is the candidate's declared INPUT that is not there, the same fact
    `verify_stage_inputs` reports for `needs`, so the caller files it as `needs_failed`.

    The bound subject is recorded workdir-RELATIVE (the declaration's own spelling); the scorer gets
    it ABSOLUTE under `workdir` when one is given, because a host program that `chdir`s into its own
    tree would otherwise resolve the artifact against the wrong directory.
    """
    argv = list(argv or [])
    if SUBJECT_TOKEN not in argv:
        return argv, None
    ms = metric_subject if isinstance(metric_subject, dict) else None
    bound = [row.get("path") for row in ((ms or {}).get("subjects") or [])
             if isinstance(row, dict) and row.get("bound") and isinstance(row.get("path"), str)]
    if ms is None:
        return argv, (f"{SUBJECT_TOKEN} in the host scorer's command but the task declares no "
                      "`eval.metric.subject` / `subject_glob` to expand it from")
    if not ms.get("subject_bound") or len(bound) != 1:
        why = ms.get("unbound_reason") or ("several subjects" if len(bound) > 1 else "none bound")
        return argv, (f"{SUBJECT_TOKEN} in the host scorer's command but the metric subject did "
                      f"not bind to exactly one artifact ({why}) — the pipeline must produce the "
                      "declared artifact before the host scorer can score it")
    path = bound[0]
    if workdir and not os.path.isabs(path):
        path = str(Path(workdir) / path)
    return [path if tok == SUBJECT_TOKEN else tok for tok in argv], None


# GPU CLI flags reconciled to a SINGLE device when the eval is pinned to one GPU (see
# run_command_eval::_bound). Deliberately a TIGHT allowlist of unambiguous device selectors from the
# DL-training world — capping an unrelated numeric flag would corrupt a command, so anything not
# clearly a GPU/device selector is left untouched. Split by SEMANTICS, because the same number means
# different things: a COUNT flag ("how MANY gpus", `--gpus 2`) caps to "1"; an INDEX flag ("WHICH gpu",
# `--gpu 3`) caps to "0" — under the pin the sole visible ordinal is 0, so a count-style "1" would
# still be an invalid ordinal and crash. `--gpus` is this run's own flag; the rest cover the common
# pytorch-lightning / torchrun / DDP spellings so the fix is universal, not per-repo.
_GPU_COUNT_FLAGS = frozenset({
    "--gpus", "--num_gpus", "--num-gpus", "--n_gpus", "--n-gpus", "--ngpus",
    "--num_devices", "--num-devices", "--devices", "--gpu_count", "--gpu-count",
    "--world_size", "--world-size", "--nproc_per_node", "--nproc-per-node",
})
_GPU_INDEX_FLAGS = frozenset({
    "--gpu", "--gpu_id", "--gpu-id", "--gpu_index", "--gpu-index",
    "--cuda_device", "--cuda-device", "--device_id", "--device-id",
})
_RANGE_RE = re.compile(r"\d+-\d+")   # a device RANGE like "0-3" (distinct from a negative "-1")


def _cap_gpu_value(val: str, *, index: bool = False) -> Optional[str]:
    """Cap ONE gpu-flag value for a command that will run PINNED to a single visible GPU (ordinal 0),
    or return None to leave it unchanged.

    INDEX flag (`--gpu 3` = WHICH gpu): the only visible ordinal is 0, so ANY positive index / list /
    range -> "0"; "0", "-1" ("all"/"auto") and non-numeric are left as-is.
    COUNT flag (`--gpus 2` = HOW MANY): a plain COUNT >1 -> "1"; a device LIST ("0,1") or RANGE ("0-3")
    is really an index spec -> "0"; a single "0"/"1"/non-numeric is left as-is."""
    v = (val or "").strip()
    if not v:
        return None
    is_list = "," in v                                     # "0,1" or single-element "3,"
    is_range = bool(_RANGE_RE.fullmatch(v))                # "0-3" (NOT "-1")
    if index:
        if is_list or is_range:
            return "0"
        if v.lstrip("+").isdigit():                        # a plain non-negative index
            return "0" if int(v) != 0 else None
        return None                                        # "auto" / "-1" / non-numeric
    if is_list or is_range:                                # count flag carrying an index LIST/RANGE
        return "0"
    if v.isdigit():                                        # a plain COUNT (or single index)
        return "1" if int(v) > 1 else None
    return None                                            # "auto" / "-1" / non-numeric


def cap_gpu_flags(argv: list) -> list:
    """Return `argv` with any explicit MULTI-GPU request capped to a SINGLE device, for a command that
    will run PINNED to one GPU (a single-index CUDA_VISIBLE_DEVICES). Handles both `--gpus 2` (flag +
    separate value token) and `--gpus=2` (=-joined) forms for the tight count/index allowlists, and
    caps device COUNTS, INDICES, lists and ranges by their flag's semantics (see `_cap_gpu_value`).
    Pure list[str]->list[str] (mirrors expand_params); unrecognized/ambiguous values pass through
    unchanged so a non-GPU command is never corrupted. Gated by the pin check in run_command_eval::
    _bound — this makes the pin's 'transparent remap to cuda:0' promise TRUE even for a command (the
    editable train stage OR the PROTECTED score command the agent cannot edit) that hardcodes >1 GPU."""
    out: list = []
    i, n = 0, len(argv)
    while i < n:
        a = argv[i]
        if isinstance(a, str) and a.startswith("--") and "=" in a:          # `--flag=value` form
            flag, _, val = a.partition("=")
            if flag in _GPU_COUNT_FLAGS or flag in _GPU_INDEX_FLAGS:
                capped = _cap_gpu_value(val, index=flag in _GPU_INDEX_FLAGS)
                out.append(f"{flag}={capped}" if capped is not None else a)
                i += 1
                continue
        if (isinstance(a, str) and (a in _GPU_COUNT_FLAGS or a in _GPU_INDEX_FLAGS)   # `--flag value`
                and i + 1 < n and isinstance(argv[i + 1], str)):
            capped = _cap_gpu_value(argv[i + 1], index=a in _GPU_INDEX_FLAGS)
            out.append(a)
            out.append(capped if capped is not None else argv[i + 1])
            i += 2
            continue
        out.append(a)
        i += 1
    return out


def validate_stages(stages, *, reserved: tuple = (), allow_env: bool = False,
                    existing_run: bool = False) -> tuple[Optional[list], Optional[str]]:
    """Validate a stage list ({name, command:[argv...], timeout?, check?, role?}) into its canonical clean
    form: (clean, None) on success, (None, reason) on the first problem. This is the SINGLE
    definition of "a valid stage", shared by the Developer's `declare_stages` tool (authoring time),
    `EvalSpec.stages` (the operator's cmd pipeline, submit time) and the engine's `_resolve_stages`
    (consume time) — so the two ends of the manifest handshake can't drift: a stage one side accepts
    is never silently dropped or re-interpreted by the other. `reserved` names are refused — the
    engine appends the operator's protected `score` stage to a DEVELOPER manifest, so the tool passes
    ("score",); operator-declared stages reserve nothing (the operator owns scoring).

    `allow_env` is the OTHER half of the same declarer distinction, and it defaults to False for the
    opposite reason `reserved` defaults to empty: a stage `env` is operator-only (see the DECLARED
    ENVIRONMENT block), so the fail-closed direction is to refuse it and let the four operator call
    sites opt in explicitly. A new call site that forgets gets the refusal, not the smuggle.

    `existing_run` is the RELOAD half of the closed-key rule, and it exists because this validator
    is re-run on resume against the verbatim `task.snapshot.json` — where a refusal does not reach
    the operator at all. `engine/eval_stages.py` maps `err is not None` onto "fall back to the bare
    `eval.command`", a conservative reading written when the only way to be unusable was a MALFORMED
    stage; against a retroactive refusal it silently discards the operator's whole `mine -> train ->
    score` pipeline, so later nodes of one run are measured by a different pipeline than earlier
    ones, with no refusal and no event saying so. It is `adapters/repo_task.py::_grandfathered` and
    `core/appconfig.py::refuse_unknown_settings_keys` one module over, and only the UNKNOWN-KEY
    clause softens: the key was never read, which is the refusal's own argument, so dropping it with
    a warning preserves exactly the behaviour that run already had. Every other clause here refuses
    on both paths, because a malformed `command` or a duplicate name really is unusable."""
    if not isinstance(stages, list) or not stages:
        return None, "`stages` must be a non-empty array of {name, command:[argv...]} objects."
    if len(stages) > MAX_STAGE_COUNT:
        return None, f"`stages` may contain at most {MAX_STAGE_COUNT} entries."
    seen, clean = set(), []
    training_stage: Optional[str] = None
    for i, s in enumerate(stages):
        if not isinstance(s, dict):
            return None, f"stage {i} is not an object — expected {{name, command:[...]}}."
        nm = str(s.get("name") or "").strip()
        if not nm:
            return None, f"stage {i} has no `name`."
        if not safe_stage_name(nm):
            # The name becomes a `<name>.log` path + a trace label — keep it a filesystem-safe slug so
            # it can't traverse out of the log dir (`../escape`, `C:\x`, control/NUL). See safe_stage_name.
            return None, (f"stage name {nm!r} must be a short slug (letters, digits, '_', '-', '.'; "
                          "no path separators, drive letters, control characters, or '..').")
        if nm.lower() in reserved:
            return None, ("'score' is reserved for the operator's final scoring stage. Name "
                          "your PRECEDING stages e.g. data_prep, train — the cmd is appended after them.")
        if nm in seen:
            return None, f"duplicate stage name {nm!r}."
        seen.add(nm)
        unknown = [k for k in s if k not in STAGE_KEYS]
        if unknown and not existing_run:
            # BEFORE the `command` check, so `commands: [...]` is reported as the unknown key it is
            # rather than as a missing `command` — the two have different fixes and the declarer
            # reads this string straight out of the `declare_stages` bounce.
            return None, (f"stage {nm!r} has unknown key(s) {sorted(unknown)!r}; only "
                          f"{list(STAGE_KEYS)!r} are read. A key nothing reads would declare "
                          "inputs, outputs, a wall clock or a role that is never applied.")
        if unknown:
            # RELOAD: the key was never read, so dropping it resumes the run with the pipeline it
            # already had. Refusing here reaches nobody — `eval_stages` turns it into a silent
            # degrade to the bare `eval.command`. See `existing_run` in the docstring.
            logging.getLogger(__name__).warning(
                f"stage {nm!r} in this run's recorded pipeline carries unknown key(s) "
                f"{sorted(unknown)!r}; ignoring them for resume compatibility — nothing reads them, "
                "and refusing would silently drop the whole declared pipeline")
        cmd = s.get("command")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            return None, (f"stage {nm!r} needs a `command` as a non-empty list of string argv "
                          "items, e.g. [\"python\",\"train.py\",\"%params%\"].")
        st = {"name": nm, "command": list(cmd)}
        if "timeout" in s:
            try:
                _t = float(s["timeout"])
            except (TypeError, ValueError, OverflowError):
                return None, f"stage {nm!r} `timeout` must be a number of seconds."
            if not math.isfinite(_t) or _t <= 0:
                # A NaN/inf/negative/zero stage timeout would disable (or trivially trip) the wall-clock
                # deadline — reject at authoring time rather than coerce silently (arch-review §4 P1-5).
                return None, f"stage {nm!r} `timeout` must be a finite, positive number of seconds."
            st["timeout"] = _t
        if s.get("check"):
            st["check"] = True
        if s.get("role") is not None:
            # Opt-in kill eligibility (see `STAGE_ROLE_TRAINING`). REFUSED rather than dropped when
            # it is unusable, for the reason `env` is refused: a manifest that reads as if a stage
            # carries a role nothing applies is the failure the closed key sets exist to end.
            role = str(s.get("role") or "").strip().lower()
            if role != STAGE_ROLE_TRAINING:
                return None, (f"stage {nm!r} `role` must be {STAGE_ROLE_TRAINING!r} (the only "
                              "declarable role) or omitted — it marks WHICH stage is the training "
                              "loop, so the training watchdog may stop that stage early when it is "
                              "provably broken. Omitting it leaves the stage advisory-only.")
            if training_stage is not None:
                # Two training stages is the old rule ("every stage that is not `score` is
                # training") wearing a declaration, and it is the rule that let a `data_prep` log
                # hold a gun. The manifest must name ONE.
                return None, (f"stage {nm!r} declares role {STAGE_ROLE_TRAINING!r} but stage "
                              f"{training_stage!r} already does — exactly one stage may be the "
                              "training loop.")
            training_stage = nm
            st["role"] = STAGE_ROLE_TRAINING
        if s.get("expect") is not None:
            # The per-stage SUCCESS CONTRACT (see `_validate_expect` and the block above it). Shared
            # here rather than at each declaring site for the same reason every other stage rule is:
            # `declare_stages` (authoring), `EvalSpec.stages` (operator submit) and `_resolve_stages`
            # (consume) must accept exactly the same thing, or a contract one side records is a
            # contract the other silently never checks.
            exp, err = _validate_expect(nm, s["expect"])
            if err is not None:
                return None, err
            st["expect"] = exp
        if s.get("needs") is not None:
            # The stage's INPUT contract — see the block above `MAX_STAGE_EXPECT_FILES`. Validated
            # here beside `expect` for the same reason: `declare_stages`, `EvalSpec.stages` and
            # `_resolve_stages` must accept exactly the same manifest.
            needs, err = _validate_rel_paths(nm, "needs", s["needs"], MAX_STAGE_NEEDS_FILES)
            if err is not None:
                return None, err
            if needs:
                st["needs"] = needs
        if s.get("env") is not None:
            # The stage's DECLARED ENVIRONMENT — see the block above `MAX_STAGE_ENV_VARS`. REFUSED
            # rather than dropped when this declarer may not set it: silently ignoring the key would
            # leave a manifest that reads as if the stage carries an environment nothing applies,
            # which is the same failure `expect`'s closed key set exists to end — and here it would
            # also hide the trust boundary from the agent that just tried to cross it.
            if not allow_env:
                return None, (
                    f"stage {nm!r} may not declare `env`: the environment a stage runs in is the "
                    "OPERATOR's to set, not the Developer's (an agent that can set environment for "
                    "the protected `score` stage has a route around the scorer freeze). Ask the "
                    "operator to put it on the task's `cmd.stages[].env`, `cmd.env`, or the run's "
                    "`eval_env` setting. If your code needs a value, read it with a documented "
                    "default instead.")
            envmap, err = validate_env_map(f"stage {nm!r} `env`", s["env"])
            if err is not None:
                return None, err
            if envmap:
                st["env"] = envmap
        clean.append(st)
    return clean, None


# What `verify_stage_artifacts` reports when a declared artifact is absent/empty/stale. Hoisted as a
# constant family so the three refusals can be pinned and so the repair loop reads ONE vocabulary:
# each names the DECLARATION as the thing that was broken, because that is what tells the Developer
# whether to fix the code or the manifest. `{stage}`/`{path}` are the only placeholders.
EXPECT_MISSING = ("stage {stage!r} exited 0 but did NOT produce its declared artifact {path!r}. The "
                  "stage manifest DECLARES this stage produces it, so either the stage's code never "
                  "wrote it (fix the code) or the declaration names the wrong path (fix "
                  "looplab_stages.json). Do not delete the declaration to make this pass.")
# Appended to EXPECT_MISSING when a file of the SAME NAME was in fact written somewhere else during
# this stage. That is the difference between "your training produced nothing" and "your training
# worked and you named the output wrong" — and the two need opposite repairs.
EXPECT_MISSING_NEARBY = (" A file of that name WAS written by this stage at {found!r} — so the code "
                         "ran and produced output; the declared path is what disagrees with it.")
# How much of the workdir the near-miss scan may look at. It runs ONLY on a failure that has already
# cost the stage's full runtime, so a bounded walk is free by comparison — but a node workdir holds a
# materialized repo plus every checkpoint, on a FUSE mount, so it must still be bounded rather than
# merely "fast enough here".
_NEARBY_MAX_DIRS = 4000
_NEARBY_SKIP = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
                          ".pytest_cache", ".ipynb_checkpoints"})


def _artifacts_written_elsewhere(workdir: str, rel: str, since: Optional[float]) -> list[str]:
    """EVERY place a fresh file with this basename was written during the stage, sorted.

    Answers the question the operator asks first and the message could not: "did it not run, or did
    it write somewhere else?". Measured case that motivated it — `rubertlite-dr-unified-v5` node 0
    trained for 76 minutes on two H200s, exited 0, wrote a complete checkpoint, and died because the
    testbed composes its output directory as `<run_name>_<model>` while the manifest declared
    `<run_name>`. The metric it had already computed was recall@100 = 0.743, and nothing said so.

    FRESH ONLY (`since`), for the same reason the main contract has a staleness rule: a leftover from
    an earlier attempt or a foreign experiment would send the repair at the wrong file. Bounded, and
    best-effort — a scan that fails contributes nothing rather than turning a stage failure into an
    eval crash.

    ALL of them, sorted, rather than the first `os.walk` hit, because the two callers need different
    things from an AMBIGUOUS answer and neither may have "whichever the filesystem yielded first":
    the diagnostic (`verify_stage_artifacts`) shows a human the nearest miss and a human can weigh a
    second one; `engine/metric_salvage._relocated` promotes a NUMBER out of the file it names, and a
    metric chosen by directory-walk order is a metric that can differ between two reads of the same
    workdir. `os.walk` order is filesystem order (`os.scandir`), not lexical — two fresh
    same-basename files are enough to make the choice unstable, so the ordering is imposed here and
    the ambiguity is left visible to the caller.
    """
    name = os.path.basename(str(rel or ""))
    if not name:
        return []
    root = Path(workdir)
    visited = 0
    found: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            visited += 1
            if visited > _NEARBY_MAX_DIRS:
                break
            dirnames[:] = [d for d in dirnames if d not in _NEARBY_SKIP and not d.startswith(".")]
            if name not in filenames:
                continue
            candidate = Path(dirpath) / name
            try:
                if candidate.stat().st_size <= 0 or not _file_is_fresh(candidate, since):
                    continue
            except OSError:
                continue
            here = candidate.relative_to(root) if candidate.is_relative_to(root) else candidate
            # Compare the DECLARED path AS A PATH, never as text. `rel` is the operator's spec string
            # — POSIX-spelled by convention, and possibly `./sub/x` — while `here` renders with the
            # HOST separator, so on Windows `sub\x` never equalled `sub/x` and the declared file
            # reported itself as written "elsewhere". That flips the outcome by OS: what
            # `metric_salvage._relocated` would salvage from a single candidate becomes the ambiguous
            # pair it refuses (`len(found) != 1`), on the same run against the same workdir.
            if here != Path(str(rel or "")):
                # ...and it is REPORTED in the spec's own spelling too: `str(here)` wrote the near-miss
                # as `sub\x` on Windows beside a declared `sub/x`, and `_relocated` put that spelling
                # into the salvaged metric spec (review 2026-09-22).
                found.append(here.as_posix())
    except Exception:  # noqa: BLE001 — a diagnostic must never be the thing that fails the eval
        return []
    return sorted(found)


def _artifact_written_elsewhere(workdir: str, rel: str, since: Optional[float]) -> Optional[str]:
    """The nearest miss to SHOW, or None — the diagnostic half of `_artifacts_written_elsewhere`.

    First in sorted order, so the message an operator reads is the same on every run over the same
    workdir. A caller that must not choose between two candidates asks for the list instead.
    """
    found = _artifacts_written_elsewhere(workdir, rel, since)
    return found[0] if found else None
EXPECT_EMPTY = ("stage {stage!r} exited 0 but its declared artifact {path!r} is EMPTY (0 bytes). The "
                "stage reported success while producing nothing — fix the code that writes it.")
EXPECT_STALE = ("stage {stage!r} exited 0 but its declared artifact {path!r} was NOT written by this "
                "run of the stage (its mtime predates the stage start), so what the next stage would "
                "read is a leftover from an earlier attempt or another experiment. The stage must "
                "(re)write it every time it runs — a 'skip if it already exists' shortcut is exactly "
                "what freezes the metric.")
EXPECT_ESCAPES = ("stage {stage!r} declares artifact {path!r}, which does not resolve inside the eval "
                  "workdir (an absolute path, a `..` traversal, or a symlink out of the sandbox). "
                  "Declared artifacts are workdir-relative.")

# THE FLOOR THE CONTRACT WAS HELD TO, recorded on the stage row a contract failure produces.
#
# `verify_stage_artifacts`' freshness half compares `st_mtime` against the stage's OWN wall-clock
# start (`_w0` below), and that number existed nowhere outside `_run_stages`' frame. It has to,
# because the engine now RE-ASKS this same check after a repair corrected the declaration
# (`engine/metric_salvage.py::recheck_floor` — the F1e re-check), and a re-check held to a LATER
# floor would refuse the very artifact the stage wrote, while one held to an EARLIER floor (the
# attempt's start, the eval's) would let a leftover from a previous attempt of this deliberately
# reused workdir satisfy the corrected path. The only floor that means "this run of this stage
# produced it" is the one the original check used, so it is written down rather than re-derived.
#
# Additive and fold-ignored: `replay._on_stage_finished` copies exactly name/status/exit_code/
# seconds out of the row, so this rides on `stage_finished` without changing folded state (the same
# way `concern` already does), and every reader of an older log sees it absent.
EXPECT_SINCE_KEY = "expect_since"

# THE DECLARATION THAT FAILED, recorded beside the floor and for the same reason: the F1e re-check
# needs to know what the contract SAID, not only when it was held.
#
# Without it the re-check can only ask "did the repair write the manifest?" — a question about a
# FILENAME, which is not the same question as "did the repair reach the declaration that failed".
# The gap is a real, first-class shape, not a defensive hypothetical: in operator `cmd.stages` mode
# the failing declaration lives in the task snapshot and `looplab_stages.json` is ignored entirely,
# while the cause-repair prompt tells the Developer to fix `looplab_stages.json` — so the file-set
# gate passes on a repair that corrected NOTHING, and the promotion then turns on whether a second
# `stat()` of the same unchanged path answers differently from the first, across a window containing
# a full Developer LLM round trip. Driven end to end on a real Engine: the node was promoted with the
# still-wrong path recorded as its corrected `expect_files`.
#
# Additive and fold-ignored, exactly like `EXPECT_SINCE_KEY`: `replay._on_stage_finished` copies only
# name/status/exit_code/seconds, and a reader of an older log sees it absent — which the re-check
# treats as "cannot establish", i.e. no promotion.
EXPECT_DECLARED_KEY = "expect_declared"
# The NUMERIC half's own two keys on a `stage_finished` row (doc 52 row 24), additive and
# fold-ignored like the pair above: the relations the row was held to, and the values the engine read
# for them — on a PASS as well as a failure, so a reader can see what the bound was checked against.
# `metric_salvage._salvage_condition` reads `NUMERIC_DECLARED_KEY` to refuse salvage on this failure.
NUMERIC_DECLARED_KEY = "numeric_declared"
NUMERIC_VALUES_KEY = "numeric_values"
# How much of a stage log's tail the numeric half reads: an end-of-stage summary sits in the last
# lines, and a multi-GB training log must never be loaded to find it.
_NUMERIC_LOG_TAIL_BYTES = 1_048_576


def _stage_log_cursor(path) -> Optional[tuple]:
    """`(same_file_entry, size)` of a stage log BEFORE an attempt appends to it; None when absent.

    The stage log is opened in append mode (`sandbox._tee_drain`) inside a workdir the repair loop
    deliberately reuses, so without a cursor a reader of "the log" reads every earlier attempt too.
    The identity half is `core/atomicio.py::same_file_entry` — the REPLACEMENT-only tier, because
    growth is exactly what an append cursor must survive (doc 25 SC-11's vocabulary; a hand-rolled
    `(st_dev, st_ino)` here is what `tests/test_file_identity_tiers.py` refuses).
    """
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (same_file_entry(st), st.st_size)


def _attempt_log_tail(path, cursor: Optional[tuple], cap: int = _NUMERIC_LOG_TAIL_BYTES) -> Optional[str]:
    """The last `cap` bytes THIS attempt wrote to `path`, or None when the log cannot be read.

    Bytes before the cursor belong to an earlier attempt and are never returned. A log that is not
    the file the cursor saw (replaced), or that is shorter than it was (truncated and regrown), holds
    nothing older than this attempt, so it is read from its start. RTA-01 (review 2026-09-22): the
    numeric contract used to read the file's last MiB unconditionally, and a rerun that no longer
    printed its declared key passed on the value a DEAD attempt had printed.
    """
    try:
        # The stage's own log, in a workdir the stage writes: a stage that swapped it for a FIFO hung
        # `run_command_eval` here (critic 2026-09-26, driven), so it is read by the untrusted rule.
        with open_untrusted_regular(path) as fh:
            st = os.fstat(fh.fileno())
            size = max(0, int(st.st_size))
            floor = 0
            if cursor is not None and same_file_entry(st) == cursor[0] and size >= cursor[1]:
                floor = cursor[1]
            fh.seek(max(floor, size - cap))
            return fh.read().decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return None


def verify_stage_artifacts(expect, workdir, since: Optional[float], *, stage: str = "") -> Optional[str]:
    """The TECHNICAL half of the stage success contract: None when every declared artifact is there,
    otherwise a one-line reason naming the first one that is not. Deterministic, no LLM, one stat per
    path.

    THREE conditions, not one, and the reason each is separate is that they fail differently:
      • ABSENT — the stage claimed to produce it and did not. This is the BACKLOG's existence check.
      • EMPTY — a 0-byte file passes existence and carries nothing. Cheap to check, and the shape a
        crashed-then-swallowed writer leaves behind (`open(p,"wb")` then an exception the script ate).
      • STALE — it exists and is non-empty but predates this stage's start, so the next stage would
        read a PREVIOUS attempt's artifact or a foreign experiment's. This is the one that matters
        most on a repaired node, because the workdir deliberately persists across attempts so a
        completed `train` can be reused: everything else in that design is what makes a stale
        artifact plausible here, and `_safe_reuse_start` only bounds the stages the engine SKIPS,
        never the ones it re-runs.

    `since` is the stage's own wall-clock start (`time.time()`), not the eval's — a stage that
    re-runs on attempt 3 must rewrite its artifact on attempt 3. `None` disables the freshness gate
    for callers that have no start time (the check then degrades to existence + non-empty, which is
    still strictly more than exit-code-only).

    A DIRECTORY counts as produced when it exists and is non-empty (a checkpoint dir, a HF
    `save_pretrained` output); its freshness is its own mtime, which POSIX updates when an entry is
    created or removed inside it. Deliberately not a recursive newest-child walk: that is O(tree) in
    the eval path for a checkpoint dir with thousands of shards, and the coarse answer is the
    conservative one here — it can only ever report an untouched directory as stale, never a stale
    one as fresh.
    """
    for rel in ((expect or {}).get("files") or []):
        p = _confined(workdir, rel)
        if p is None:
            return EXPECT_ESCAPES.format(stage=stage, path=rel)
        try:
            st = p.stat()
        except OSError:
            message = EXPECT_MISSING.format(stage=stage, path=rel)
            elsewhere = _artifact_written_elsewhere(workdir, rel, since)
            return message + EXPECT_MISSING_NEARBY.format(found=elsewhere) if elsewhere else message
        if p.is_dir():
            try:
                empty = not any(p.iterdir())
            except OSError:
                empty = True
            if empty:
                return EXPECT_EMPTY.format(stage=stage, path=rel)
        elif st.st_size <= 0:
            return EXPECT_EMPTY.format(stage=stage, path=rel)
        if not _file_is_fresh(p, since):
            return EXPECT_STALE.format(stage=stage, path=rel)
    return None


# What `verify_stage_inputs` reports. Same family shape as the EXPECT_* constants above and for the
# same reason — the repair loop reads ONE vocabulary — but every sentence here names the thing that
# is different about an input: the stage has NOT run, so nothing about its code is implicated yet.
NEEDS_ESCAPES = ("stage {stage!r} declares an input {path!r} that resolves outside the eval workdir. "
                 "Declared inputs are workdir-relative.")
NEEDS_MISSING = ("stage {stage!r} did not start: it DECLARES that it reads {path!r}, and that path "
                 "does not exist in the eval workdir. Either an earlier stage was supposed to write "
                 "it and wrote it somewhere else, or this stage reads a different path than it "
                 "declares. Fix whichever is wrong — do not delete the declaration to make this pass.")
# Appended when an EARLIER stage in this same pipeline declared the missing path as its own output.
# This is the whole point of the input contract: it turns a mismatch between two declarations into
# one sentence naming both stages, instead of a crash inside somebody's loader three stages later.
NEEDS_MISSING_PRODUCER = (" Stage {producer!r} DECLARES this path as one of its own outputs "
                          "(`expect.files`), so the two declarations disagree about where the file "
                          "is, or that stage did not really produce it.")
# Appended when a file of the same NAME exists elsewhere in the workdir — the same near-miss signal
# `EXPECT_MISSING_NEARBY` gives the output side, and the same repair: one of the two paths is wrong.
NEEDS_MISSING_NEARBY = (" A file of that name DOES exist at {found!r}.")
NEEDS_EMPTY = ("stage {stage!r} did not start: its declared input {path!r} exists but is EMPTY. "
               "Whatever was supposed to produce it did not finish — running this stage on a 0-byte "
               "input would either crash inside a loader or silently train on nothing.")
# Appended when the failing input is the metric's DECLARED SUBJECT on the engine-appended, protected
# `score` stage — the one `needs` no agent authored and no agent may edit. `NEEDS_MISSING` offers
# "fix whichever is wrong" between the producer and the declaration, and on THIS stage the second
# door is locked twice over: the write gate refuses the protected score stage, and
# `eval.metric.subject` is the operator's field on the operator's spec (`metric_subject.py`, WHY IT
# IS THE OPERATOR'S FIELD). Repair is still the right loop — the artifact is produced by the agent's
# own pipeline — so this narrows the message to the ONE move the agent has rather than refusing, and
# names the operator for the case where the declaration is what is wrong.
NEEDS_IS_METRIC_SUBJECT = (
    " This input is the METRIC'S DECLARED SUBJECT (`eval.metric.subject`) — the artifact the "
    "recorded number is a claim about — and the engine derives it onto its own protected `score` "
    "stage. You cannot edit that stage and you cannot change the declaration: the only repair "
    "available to you is to make the pipeline actually PRODUCE this path (write it there, or declare "
    "the producing stage's `expect.files` to match where it really lands). If the path itself is "
    "wrong, only the OPERATOR can fix it, by correcting `eval.metric.subject` in the task.")


def _confined_input(workdir, rel) -> Optional[Path]:
    """`workdir / rel` for a DECLARED INPUT, or None when the declaration escapes the workdir.

    Deliberately LEXICAL where `_confined` resolves, and the difference is a mounted dataset.
    `engine/workspace.py::link_input` materializes a `mount:true` data/reference source as a SYMLINK
    at `<workdir>/<name>` pointing at the operator's path outside the workdir; `.resolve()` follows
    it, containment fails, and every stage declaring an input under that mount was refused
    `NEEDS_ESCAPES` before it ran — with the sibling message explicitly forbidding the only fix the
    model can apply ("do not delete the declaration to make this pass"), so the repair loop burnt
    its attempts on a contract the engine's own seeding made unsatisfiable.

    Safe to be lexical HERE, and only here, for two reasons that have to hold together:

      * WHAT THIS PATH DOES WITH THE ANSWER is `stat()` it. It never opens the file, never parses
        it, never hands it to `runpy` — the three things `_confined`'s docstring names as what
        containment guards (an answer-key read, a planted result, code execution). What a stage may
        actually READ is owned by `runtime/read_fence.py`, which allow-lists mount SOURCES for the
        same reason this does.
      * AND IT GRANTS THE CANDIDATE NOTHING IT DOES NOT ALREADY HAVE. The residual is a symlink the
        candidate plants inside its own workdir pointing out: it can then learn that some path
        exists and is non-empty, from the refusal message. But the candidate AUTHORS AND RUNS the
        stage command — it can `os.stat` anything its process can reach, directly and without a
        declaration. This is an existence oracle over a capability it already holds, not a new one.

    The escaping shapes that ARE a capability question — an absolute path, a `..` traversal, a
    drive letter, a NUL — are refused here and again by `_validate_rel_paths` at authoring time."""
    text = normalize_declared_path(rel)
    if not text or "\x00" in text or os.path.isabs(text) or (len(text) > 1 and text[1] == ":"):
        return None
    if ".." in text.split("/"):
        return None
    try:
        return Path(workdir) / text
    except (OSError, ValueError):
        return None


def verify_stage_inputs(needs, workdir, *, stage: str = "",
                        producers: Optional[dict] = None) -> Optional[str]:
    """The stage's INPUT contract: None when every declared input is present and non-empty, otherwise
    a one-line reason naming the first one that is not. Checked BEFORE the command runs.

    TWO conditions, not the output side's three, and the missing one is deliberate: an input has NO
    freshness rule. A stage legitimately reads things that predate it by any amount — the seeded
    repo, a mounted dataset, a base checkpoint, a `train` output the engine deliberately REUSED
    across attempts (`_safe_reuse_start`). Applying `expect`'s staleness gate here would refuse the
    reuse the persistent workdir exists for. There is deliberately no `since` parameter: one was
    accepted and immediately `del`'d "so the signature matches its output twin", which only misled
    — the next freshness rule would be passed in, change nothing, and be debugged at the caller.

    `producers` maps a declared output path to the EARLIER stage that promised it, which is what lets
    the refusal name both sides of a disagreement between two declarations. Absent, the message is
    still correct, just less specific.
    """
    for rel in (needs or []):
        p = _confined_input(workdir, rel)
        if p is None:
            return NEEDS_ESCAPES.format(stage=stage, path=rel)
        try:
            st = p.stat()
        except OSError:
            message = NEEDS_MISSING.format(stage=stage, path=rel)
            # Keyed on the CANONICAL spelling, like the map itself: `train` declaring
            # `ckpt/model.pt` and `score` needing `ckpt/./model.pt` both validate, and an exact
            # string compare silently dropped the one sentence naming the disagreeing stage.
            producer = (producers or {}).get(normalize_declared_path(rel))
            if producer:
                message += NEEDS_MISSING_PRODUCER.format(producer=producer)
            # `since=None`: the near-miss scan's freshness filter is about "did THIS stage write it",
            # which is meaningless for an input — any copy of that name is worth reporting.
            elsewhere = _artifact_written_elsewhere(workdir, rel, None)
            if elsewhere:
                message += NEEDS_MISSING_NEARBY.format(found=elsewhere)
            return message
        if p.is_dir():
            try:
                if not any(p.iterdir()):
                    return NEEDS_EMPTY.format(stage=stage, path=rel)
            except OSError:
                return NEEDS_EMPTY.format(stage=stage, path=rel)
        elif st.st_size <= 0:
            return NEEDS_EMPTY.format(stage=stage, path=rel)
    return None


def stage_output_producers(stages, upto: int) -> dict:
    """{declared output path -> the name of the FIRST stage before `upto` that declares it}.

    First rather than last on purpose: when two stages claim the same output, the one a later stage's
    input contract should point at is the one that established the path.

    Keyed on `normalize_declared_path`, not the raw string: this map is joined against another
    stage's `needs`, and two spellings of one path (`ckpt/model.pt` vs `ckpt/./model.pt`) both
    validate. An exact compare lost the link silently and handed the repair loop a generic message
    instead of the sentence naming the disagreeing stage — the whole reason the map exists."""
    out: dict = {}
    for s in (stages or [])[:max(0, upto)]:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "")
        expect = s.get("expect") if isinstance(s.get("expect"), dict) else {}
        for rel in (expect.get("files") or []):
            out.setdefault(normalize_declared_path(rel), name)
    return out


# The largest `looplab_stages.json` any reader of it takes — the engine's pipeline resolution
# (`engine/eval_stages.py::_resolve_stages`) and the server's log view (`serve/routers/runs.py`) —
# ONE bound, since both read the same candidate-written file. A real manifest is a few hundred bytes.
STAGE_MANIFEST_MAX_BYTES = 1024 * 1024


def materialized_stages(manifest_obj, *, reserved: tuple = ("score",)) -> Optional[list]:
    """The validated PRECEDING stage list from a PARSED `looplab_stages.json` object, or None when it
    declares no usable pipeline / fails validation. Accepts BOTH the wrapped ``{"stages":[...]}`` shape
    `declare_stages` authors AND a bare top-level JSON list (hand-written / write_file / pre-redesign
    manifests): ``dev = obj.get("stages") if isinstance(obj, dict) else obj``. The SINGLE source of
    truth for reading a materialized dev manifest, shared by the eval's `_resolve_stages` (consume
    time) and the repo-Developer's implement-prompt `_materialized_stage_list` (authoring time) — so
    the two can't drift and advertise a pipeline different from the one the eval runs (M7). An invalid
    manifest the eval would DROP to the single command returns None here too. It keeps
    `validate_stages`' fail-closed `allow_env=False`: this is the DEVELOPER's manifest, and a stage
    `env` in it is refused — which, at THIS reader, means the whole manifest is dropped rather than
    the key. The loud version of that refusal is at the authoring tool (`declare_stages`), which is
    where an agent that tries it actually gets told why."""
    dev = manifest_obj.get("stages") if isinstance(manifest_obj, dict) else manifest_obj
    if not isinstance(dev, list) or not dev:
        return None
    clean, err = validate_stages(dev, reserved=reserved)
    return clean if (err is None and clean) else None


def eval_spec_time_budget(eval_spec: Optional[dict]) -> Optional[float]:
    """The OPERATOR-declared per-eval wall-clock ceiling of an eval spec, in seconds (docs/29 F1h).

    The LARGEST of the base `timeout` and every profile `timeout`, because a node runs under
    whichever profile it selects and the largest is therefore the real budget an experiment has to
    fit. `600.0` when a spec is active but declares no timeout at all — that is `build_command`'s
    own default, i.e. the number the eval would actually be given. ``None`` means "no spec, no
    number": a caller with nothing to resolve must say nothing rather than a plausible wrong figure.

    It lives HERE, beside `build_command`, because it is the same fact `build_command` resolves per
    profile and because it has THREE readers that straddle the layering line: the engine's proposal
    cue (`engine/proposal_cues.py::_experiment_time_budget`), the Researcher's TIME BUDGET hint
    (`engine/shared.py::effective_eval_time_budget`), and the repo Developer's stage-authoring prompt
    (`adapters/repo_developer.py`), which may not import `engine`. A role told one number while the
    engine plans around another is exactly the defect F1h is about, so the derivation is shared
    rather than re-spelled per reader.

    NOT the number a STAGE is necessarily killed at, and the difference is load-bearing:
    `_run_stages` takes each stage's own `timeout` and falls back to this one only when the stage
    declares none (`finite_timeout(_stg.get("timeout", timeout), timeout)` — a fallback, never a
    clamp). So a Developer-authored `looplab_stages.json` can declare a longer leash than the
    operator's budget, and on `rubertlite-dr-unified-v7` node 0 it declared 172800 s against a
    21600 s budget. This is the number the run is PLANNED around and the one the protected `score`
    stage always runs under; a stage that outlives it is spending GPU-hours the run did not budget.

    Since 2026-08-14 that divergence is REFUSED WHERE IT IS AUTHORED and RECORDED where it is not —
    see `stages_over_time_budget` below. `_run_stages` is deliberately unchanged: a clamp at the
    wall costs more than the overspend it prevents (the arithmetic is in that helper's docstring).

    A LIVE operator override (`budget_extend{eval_timeout}`) is not read here: this answers for the
    spec it is HANDED, and every caller that must see the override hands it `with_eval_timeout(es,
    override)` (below) — the engine through `engine/shared.py::effective_eval_spec`, the repo
    Developer through `_eval_time_budget`. One rule for the override, applied to the spec, so no
    reader of the budget can come to disagree with `build_command` about it.
    """
    es = eval_spec or {}
    if not es:
        return None
    vals = [raw for _label, raw in _budget_declarations(es)]
    if not vals:                        # spec active but no explicit budget -> build_command's default
        vals.append(600.0)
    cand = max((finite_timeout(v, 0.0) for v in vals), default=0.0)
    return cand if math.isfinite(cand) and cand > 0 else None


def _budget_declarations(es: dict) -> list:
    """`[(label, raw value)]` for the timeouts that make up the per-eval BUDGET — the base `timeout`
    and every profile's — exactly as declared (unparsed, unclamped). The one walk both
    `eval_spec_time_budget` (the budget) and `operator_declared_timeouts` (every operator wall clock)
    read, so the two cannot come to disagree about which keys are the budget's."""
    out: list = []
    if es.get("timeout") is not None:
        out.append(("eval.timeout", es["timeout"]))
    profiles = es.get("profiles")
    if isinstance(profiles, dict):
        for name, prof in profiles.items():
            if isinstance(prof, dict) and "timeout" in prof:
                out.append((f"eval.profiles[{name!r}].timeout", prof["timeout"]))
    return out


def _declared_seconds(raw) -> Optional[float]:
    """A declared timeout as seconds, UNCLAMPED, or None when it is not a usable wall clock (a bool,
    unparseable, NaN, or <= 0 — the values `finite_timeout` already maps to a fallback). `+inf` is
    KEPT: at submit it is a declaration above every limit and is refused as one, rather than dropped
    as junk and silently run at a fallback. (The engine-start install skips it, because at a launch
    `finite_timeout` really does run it at the fallback — see `sandbox.install_launch_timeout_ceiling`.)"""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if math.isnan(value) or value <= 0:
        return None
    return value


def operator_declared_timeouts(eval_spec: Optional[dict]) -> list:
    """EVERY wall clock the OPERATOR declared in an eval spec, as `[(label, seconds)]`, UNCLAMPED.

    THE ENUMERATION the launch ceiling is lifted by (incident 2026-10-01, `minionerec-backbones-v11`:
    a declared 28 h `eval.timeout` was SIGKILLed at the 24 h default ceiling, and nothing said so at
    submit or start). Two readers, one walk:
      * engine start, `cli/__init__.py::_engine` -> `sandbox.install_launch_timeout_ceiling`: the
        ceiling becomes at least the largest of these (at most the 7-day `LAUNCH_TIMEOUT_LIMIT_S`), so
        no operator-declared launch is cut by a ceiling the operator never chose;
      * submit, `adapters/repo_task.py::EvalSpec._wall_clocks_within_launch_limit`: any of these above
        the week is REFUSED, naming it.

    What is in it, and why each: the per-eval budget (`_budget_declarations` — base and profile
    timeouts, the same walk `eval_spec_time_budget` takes), each operator-declared `stages[].timeout`
    (`cmd.stages` — the stage is killed at its OWN declared timeout, `_run_stages`), the canary's
    per-stage cap, the host scorer's and the holdout scorer's timeouts, and the `setup` /
    `run_setup` timeouts — every one of them reaches `run_argv` through `finite_timeout`, so every one
    of them could be cut. NOT in it: a Developer's `looplab_stages.json` (agent-authored, recorded
    against the budget rather than enforced, and bounded by the ceiling by design), a Researcher's
    `eval_timeout` (clamped by `max_eval_timeout`), and a live `budget_extend{eval_timeout}` (the
    operator's too, but it lives in the log, not the spec — `engine/width_settling.py::
    lift_launch_ceiling` raises the ceiling for it).

    Values are kept as declared (`_declared_seconds`): a non-number is skipped, `+inf` kept (for the
    submit gate; the install skips non-finite values), and nothing is clamped — this is the input the ceiling is derived from, so reading it through the
    ceiling (`finite_timeout`) would only ever reproduce the old one. Defaults present in a dumped
    spec (`setup_timeout` 600, `run_setup_timeout` 1800) are included; they are below every ceiling
    and so never move it."""
    es = eval_spec or {}
    if not isinstance(es, dict) or not es:
        return []
    raw: list = list(_budget_declarations(es))
    stages = es.get("stages")
    if isinstance(stages, list):
        for i, stage in enumerate(stages):
            if isinstance(stage, dict) and stage.get("timeout") is not None:
                raw.append((f"eval.stages[{stage.get('name', i)!r}].timeout", stage["timeout"]))
    for key in ("canary", "host_scorer", "holdout_scorer"):
        sub = es.get(key)
        if isinstance(sub, dict) and sub.get("timeout") is not None:
            raw.append((f"eval.{key}.timeout", sub["timeout"]))
    for key in ("setup_timeout", "run_setup_timeout"):
        if es.get(key) is not None:
            raw.append((f"eval.{key}", es[key]))
    out = []
    for label, value in raw:
        seconds = _declared_seconds(value)
        if seconds is not None:
            out.append((label, seconds))
    return out


# ------------------------------------------------------------------ the operator's LIVE eval budget
#
# `budget_extend{eval_timeout}` (2026-09-24). The key the fold stores the operator's override under in
# `RunState.budget_overrides`, spelled once: the engine (`engine/width_settling.py::
# _apply_control_overrides`) and the repo Developer (`adapters/repo_developer.py::_eval_time_budget`,
# through the state it is bound to before every call) both read it through `eval_timeout_override`.
EVAL_TIMEOUT_OVERRIDE_KEY = "eval_timeout"


def eval_timeout_override(overrides, *, clamp: bool = True) -> Optional[float]:
    """The operator's live per-eval budget off a folded `budget_overrides` map, or None.

    TOTAL over junk: the fold already refuses a non-finite/non-positive value, but a manually built
    or forward-version `RunState` reaches this too, and a poison ceiling must read as "no override",
    never as a NaN deadline that is never reached. Capped at the launch ceiling IN FORCE
    (`sandbox.launch_timeout_ceiling()`) — the ceiling every launch is clamped to anyway
    (`finite_timeout`), so a larger number would be announced to the roles and then not run.

    Since 2026-10-02 the engine LIFTS that ceiling to the override before it reads it here
    (`engine/width_settling.py::lift_launch_ceiling`), so in the engine the cap bites only above the
    7-day `LAUNCH_TIMEOUT_LIMIT_S`. The repo Developer reads this in the same process, after the same
    lift. `clamp=False` is the number the operator ASKED for, for the one reader that has to say when
    the two differ: the server refuses a value above the week, so a clamp here means the event
    reached the log past the server (a hand edit, an older build)."""
    from looplab.runtime.sandbox import launch_timeout_ceiling
    if not isinstance(overrides, dict):
        return None
    raw = overrides.get(EVAL_TIMEOUT_OVERRIDE_KEY)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return min(value, launch_timeout_ceiling()) if clamp else value


def leashed_timeout(declared, budget: Optional[float], override: Optional[float]):
    """One declared timeout under the operator's live budget `override`. THE rule, as a truth table.

    `budget` is the budget the declaration was SIZED AGAINST — `eval_spec_time_budget` of the task's
    own recorded spec, i.e. the ceiling in force before any override.

      * no override (None)                 -> `declared`, untouched (byte-identical to before);
      * `declared >= budget`               -> `override`: a leash that sat AT (or above) the old
        ceiling was bounded BY that ceiling, so it moves with it — up when the operator raises it,
        down when they lower it;
      * `declared <  budget`               -> `min(declared, override)`: a shorter leash is its
        author's own estimate (a 600 s `data_prep`, a 60 s smoke profile). Raising the ceiling does
        not lengthen it; lowering the ceiling below it cuts it.

    Idempotent (`leashed(leashed(t)) == leashed(t)`), so a timeout the spec-level rewrite already
    moved can be passed through the chain-level one again without drift. A declaration that is not a
    number is returned as-is: `finite_timeout` at the launch is the defensive back-stop for it.

    WHY THIS SHAPE AND NOT "replace every timeout with the override". A pipeline's timeouts are
    CEILINGS per piece, and only the pieces that were bounded by the operator's number are the
    operator's to move. Replacing them all would give a hung 600 s `data_prep` a twelve-hour leash the
    moment the budget is raised for training, and would give the smoke profile the full profile's
    wall. And why not "raise only the base timeout": on the shape that motivated this
    (`minionerec-backbones`, one `eval.command` plus a Developer-declared `train` stage) the stage
    that is killed is the Developer's, declared AT the budget it was told — the base timeout alone
    moves only the protected `score` stage, which was never the one running out of time.
    """
    if override is None:
        return declared
    if isinstance(declared, bool):
        return declared
    try:
        value = float(declared)
    except (TypeError, ValueError, OverflowError):
        return declared
    if not math.isfinite(value):
        return declared
    if budget is not None and value >= budget:
        return float(override)
    return min(value, float(override))


def with_eval_timeout(eval_spec: Optional[dict], override: Optional[float]) -> dict:
    """The eval spec as the operator's live budget `override` makes it — a COPY, never the input.

    Every timeout the operator declared in the spec goes through `leashed_timeout` against the spec's
    own budget: the base `timeout` (set to the override outright when the spec declares none, since
    then `build_command`'s 600 s default was the budget), each profile's, and each operator-declared
    `stages[].timeout`. So `eval_spec_time_budget(with_eval_timeout(es, N)) == N` for any active spec,
    and `build_command` over the result is what a stage that declares no timeout falls back to.

    `None`/empty in -> the input unchanged (the same object for an empty/None override, so the no-
    override path is byte-identical). Setup/run_setup/holdout timeouts are NOT the evaluation's budget
    and are left alone: they bound installs and the private grade, which the operator declares on
    their own axes."""
    es = eval_spec or {}
    if override is None or not es:
        return eval_spec if isinstance(eval_spec, dict) else {}
    budget = eval_spec_time_budget(es)
    out = dict(es)
    out["timeout"] = (leashed_timeout(es["timeout"], budget, override)
                      if es.get("timeout") is not None else float(override))
    profiles = es.get("profiles")
    if isinstance(profiles, dict):
        out["profiles"] = {
            name: (dict(prof, timeout=leashed_timeout(prof["timeout"], budget, override))
                   if isinstance(prof, dict) and "timeout" in prof else prof)
            for name, prof in profiles.items()}
    stages = es.get("stages")
    if isinstance(stages, list):
        out["stages"] = leashed_stages(stages, budget, override)
    return out


def leashed_stages(stages, budget: Optional[float], override: Optional[float]):
    """A resolved stage chain with every DECLARED stage `timeout` through `leashed_timeout`.

    A stage that declares no timeout is left without one — it already falls back to the eval's own
    (override-resolved) timeout in `_run_stages`. `None` override or a non-list in -> the input as-is.
    Entries are copied, never mutated: the chain a planner holds and the one the dispatcher runs are
    derived separately and must not alias."""
    if override is None or not isinstance(stages, list):
        return stages
    out = []
    for stage in stages:
        if isinstance(stage, dict) and stage.get("timeout") is not None:
            stage = dict(stage, timeout=leashed_timeout(stage["timeout"], budget, override))
        out.append(stage)
    return out


def format_time_budget(budget: float) -> str:
    """`21600s (~6.0h)` — the ONE spelling of the budget in operator-facing text. Split out because
    `repo_developer._time_budget_note` already said it this way and the refusal below must say the
    SAME number the same way: a prompt that announces `21600s (~6.0h)` and a refusal that says
    `21600.0` read as two different bounds to the role being held to them."""
    return f"{budget:.0f}s" + (f" (~{budget / 3600.0:.1f}h)" if budget >= 600.0 else "")


def stages_over_time_budget(stages, budget: Optional[float]) -> list:
    """`[(stage name, declared timeout)]` for every stage declaring a LONGER wall-clock leash than
    the operator's whole per-eval budget (`eval_spec_time_budget`), in declaration order.

    THE RULE IS PER STAGE, NOT THE SUM, and that is a measurement rather than a preference. A stage
    `timeout` is a CEILING, not an estimate — a `data_prep` reserving 3600 s may finish in 60 — so
    summing ceilings refuses manifests that would have fitted comfortably, and the protected `score`
    stage runs at the operator's number ON TOP of whatever precedes it, which means a sum rule that
    counted it would refuse every manifest ever written. Measured over every `looplab_stages.json`
    in `runs/` against its own run's `task.snapshot.json` budget (31 manifests declaring at least
    one stage timeout): the per-stage rule refuses 17, the sum rule 18 — one extra
    (`rubertlite-dr-unified-v6` node 3, 14400 + 900 against 14400). Three percent more coverage is
    not worth a rule that fires on ceilings nobody intended to spend. A stage over the budget ALONE,
    by contrast, is a statement that cannot be true under any reading of the operator's number.

    What the 17 are: `rubertlite-dr-unified-v7` node 0 at 172800 s against 21600 s (8.0x),
    `rubert-dr-0807` nodes 0-4/7 at 86400 s against 14400 s (6.0x), v7 node 1 at 4.2x, 0807 nodes
    8/9 at 3.8x, and six more between 1.5x and 2.0x — 5 runs, 44 % of the declarations that have
    both numbers to compare.

    `budget is None` (no eval spec — an onboarding/toy Developer) means there is no ceiling to hold
    anything to, so nothing is over it. A non-numeric/absent stage timeout is likewise not over: the
    stage then INHERITS the budget through `_run_stages`' fallback, which is the correct behaviour
    this whole rule exists to restore."""
    if budget is None or not isinstance(stages, list):
        return []
    over = []
    for s in stages:
        if not isinstance(s, dict) or "timeout" not in s:
            continue
        try:
            t = float(s["timeout"])
        except (TypeError, ValueError):
            continue                      # `validate_stages` refuses this separately, and first
        if math.isfinite(t) and t > float(budget):
            over.append((str(s.get("name") or "?"), t))
    return over


def record_stages_over_time_budget(stages, budget: Optional[float], *, at: str,
                                   enforced: bool) -> int:
    """Emit ONE zero-work marker span per over-budget stage; return how many. The evidence half.

    `stages_over_time_budget` above answers WHICH stages are over; this is the only way that answer
    reaches an operator after the session that produced it. It had TWO bodies — `engine/eval_stages.py`
    (`at="resolve"`, `enforced=False`: a manifest that got past the authoring gate by being
    hand-written, carried over from a parent, or resumed from a run predating the gate) and
    `adapters/repo_developer.py` (`at="declare"`, `enforced=True`: the emit-spec refusal) — differing
    only in those two literals. Nothing type-checks a `tracing.operation` kwarg, so an attribute added
    or a span renamed on one side emitted a differently-shaped row into the SAME trace under the same
    name, and the operator's evidence that their budget is too small would have depended on which
    door the manifest came through. One writer, two literals.

    It lives here rather than in either caller because they straddle the layering line — the repo
    Developer may not import `engine` — and beside `stages_over_time_budget`, which both already
    import from this module for the very list it renders. `at`/`enforced` are keyword-ONLY and have
    no defaults: a third call site must say which moment it is recording and whether anything was
    refused, rather than inheriting a neighbour's answer.

    Never raises. This is diagnostics on the path of a real evaluation or a real authoring turn, and
    a tracer that is not wired (or a span that fails to open) must not take either down.
    """
    over = stages_over_time_budget(stages, budget)
    if not over:
        return 0
    from looplab.core import tracing
    for name, declared in over:
        try:
            with tracing.operation("stage_timeout_over_budget", stage=name, declared_s=declared,
                                   budget_s=budget, at=at, enforced=bool(enforced)):
                pass
        except Exception:  # noqa: BLE001 — a marker span may never fail the work it marks
            pass
    return len(over)


def stage_time_budget_refusal(stages, budget: Optional[float]) -> Optional[str]:
    """The AUTHORING-time refusal for the first over-budget stage, or None when the manifest fits.

    WHY THE ENFORCEMENT IS HERE AND NOT AT THE WALL (docs/36). The per-eval budget is an
    operator-declared resource CEILING, so whether it holds is not an ambiguity for an agent to
    reinterpret — but the DEADLINE is the one place enforcing it is ruinous. On the measured case,
    `rubertlite-dr-unified-v7` node 0 needed ~27960 s against a 21600 s budget: clamping at the wall
    discards 21600 s of GPU time AND returns no metric, to avoid 6360 s of unbudgeted spend — 3.4x
    worse than the overrun it prevents, and the operator learns nothing until it dies. At AUTHORING
    time the same correction costs nothing at all: the Developer has spent no GPU seconds yet and
    can still cut the schedule. So the bound is deterministic (it is the operator's) and the
    RESPONSE is the agent's — which of fewer epochs, a subsample or a larger batch to spend, stated
    with reasons. A wider action space, not a widened trusted set.

    The message names BOTH numbers on purpose. A refusal that says only "too long" leaves the agent
    guessing at the ceiling, which is the F1h defect one rung down; and the ASKED-FOR number is the
    only evidence an operator whose budget is genuinely too small ever gets, so the message tells the
    Developer to declare a real estimate rather than a leash and to say what it cut. `_declare_stages_phase`
    records the pair (see `stage_timeout_over_budget` spans) so that evidence outlives the session."""
    over = stages_over_time_budget(stages, budget)
    if not over:
        return None
    name, declared = over[0]
    span = format_time_budget(float(budget))
    return (
        f"stage {name!r} declares `timeout: {declared:.0f}` — LONGER than the operator's whole "
        f"per-eval wall-clock budget of {span}, which this node does not get to raise. A stage "
        "timeout is not extra budget: it only removes the guard, and the protected `score` stage "
        "still runs under the operator's number regardless. Size the EXPERIMENT to the budget — "
        "fewer epochs or steps, a subsample, a larger batch if the memory allows — and declare the "
        "time you actually ESTIMATE this stage needs, not a generous leash. If the experiment "
        "genuinely cannot fit, declare your honest estimate up to the budget and say in your notes "
        "how long it really needs: that is what tells the operator to raise it.")


def resolved_profile(eval_spec: dict, profile: Optional[str] = None) -> Optional[dict]:
    """The declared profile an eval at `profile` runs under, or None — `build_command`'s rule,
    spelled once so the command and the PROTOCOL record (`eval_protocol`) cannot disagree.

    An explicitly-requested name that isn't defined uses NO overrides (the base/full command) —
    never a cheaper fallback, so confirm("full") can't silently run the smoke eval. profile=None
    means "search default" -> the conventional "smoke".

    Returns the RAW declared value, unguarded, exactly as `build_command` always read it: a
    grandfathered snapshot's malformed profile must keep failing (or not) the way it did when it
    was recorded, so the tolerance lives in the one reader that needs it (`eval_protocol`)."""
    profiles = eval_spec.get("profiles") or {}
    return profiles.get(profile) if profile else profiles.get("smoke")


def eval_protocol(eval_spec: dict, profile: Optional[str] = None) -> dict:
    """WHAT THIS EVAL MEASURES UNDER that is the same for every node at one profile: the profile's
    override tokens, which `build_command` appends to the score command.

    Recorded beside the metric (`RunResult.eval_protocol`) so two numbers measured under DIFFERENT
    overrides can be refused a ranking (`engine/comparability.py::protocol_record`). The live case
    (doc 68 §1, critic 2026-09-26): `idea.eval_profile` or the Strategist's fidelity puts search
    nodes on `smoke` and endgame nodes on `full`, `select_best_node` ranks them in one pool, and
    nothing on either record said which profile its number came from.

    THE OVERRIDES, NOT THE NAME, and not the timeout. Two names with the same overrides run the same
    measurement (an undeclared `smoke` and an undeclared `full` both run the base command); a
    timeout decides whether a run FINISHES, and `budget_extend{eval_timeout}` moves it mid-run, so
    folding it in would refuse every pair either side of an operator's extension. The node's own
    `%params%` are deliberately absent: they differ per node by design and are what is being
    compared, not the ruler it is compared on."""
    # `build_command`'s OWN expression, so the two agree on every input it accepts — including a
    # grandfathered snapshot whose `overrides` is a bare string, which it appends character by
    # character. On an input it refuses (a non-dict profile) this is never reached through
    # `_eval_pipeline`, and answers `[]` rather than raising when called directly.
    try:
        prof = resolved_profile(eval_spec, profile)
        overrides = [str(token) for token in list((prof or {}).get("overrides", []))]
    except (AttributeError, TypeError):
        prof, overrides = None, []
    return {"profile": (profile or "smoke") if prof else None, "overrides": overrides}


def build_command(eval_spec: dict, params: Optional[dict] = None,
                  profile: Optional[str] = None) -> tuple[list[str], float]:
    """Build the eval argv + timeout from an eval_spec, an eval profile (smoke/full), and
    the node's params. Returns (command, timeout).

    - profiles: named override sets, e.g. {"smoke": {"overrides": ["max_steps=20"],
      "timeout": 60}}. `profile=None` (search default) resolves to "smoke"; an explicitly
      REQUESTED name that isn't defined uses NO overrides (the base/full command), never a
      cheaper fallback — so confirm("full") can't silently run the smoke eval.
    - params reach the command via a `%params%` token (see `expand_params`) — the explicit,
      composable-schema way. Legacy `params_style == "cli_overrides"` still appends `key=value`
      tokens (Hydra-style) for old tasks that set it.
    """
    _argv = list(eval_spec["command"])
    _had_token = "%params%" in _argv
    cmd = expand_params(_argv, params)                        # %params% token -> --key value
    prof = resolved_profile(eval_spec, profile)
    overrides = list((prof or {}).get("overrides", []))
    # Explicit presence check (not `or`) keeps this defensive dict-level function deterministic for
    # snapshots/callers that bypass task admission. New EvalSpec profiles require timeout > 0.
    timeout = prof["timeout"] if (prof and "timeout" in prof) else eval_spec.get("timeout", 600.0)
    if eval_spec.get("params_style") == "cli_overrides" and not _had_token:  # legacy Hydra append …
        overrides += [f"{k}={_fmt(v)}" for k, v in (params or {}).items()]   # … skip if %params% already injected
    # Bound the timeout to a finite, positive, capped value: a NaN/inf here would flow into the
    # deadline (never fires) and into the docker `timeout -k` prefix as int(nan) (ValueError). P1-5.
    return cmd + overrides, finite_timeout(timeout, 600.0)


_CROSS_CHECK_ADAPTER_MSG = ("cross_check must be an independent built-in reader, not "
                            "'adapter' (an agent-authored cross-check defeats the purpose).")


def validate_cross_check(spec: Optional[dict]) -> Optional[dict]:
    """The drift cross_check must be a declarative built-in reader, never agent-authored
    `adapter` code. One predicate used by both EvalSpec validation and the runtime guard."""
    if spec is not None and spec.get("kind") == "adapter":
        raise ValueError(_CROSS_CHECK_ADAPTER_MSG)
    return spec


def _gate_reader_refusal(metrics, constraints, cross_check) -> Optional[str]:
    """The gate-reader trust rule as a MESSAGE rather than a raise: None when every gate reader is a
    declarative built-in, else the sentence explaining which one is not.

    A gate decides whether a measured node counts, so it must never execute the agent's own module —
    the same trust rule `validate_cross_check` states, asked of all three gate slots instead of one.
    The PRIMARY `metric` is deliberately not among them: an adapter there is the
    `eval_trust_mode="ratify_freeze"` design (see `adapters/repo_task.py::_GATE_READER_SLOTS`).

    Returns instead of raising because its caller runs inside the eval worker after the evaluation
    has already run; see the block that calls it for what a raise there cost.
    """
    slots = (("metrics", (metrics or {}).values()),
             ("constraints", constraints or ()),
             ("cross_check", (cross_check,) if cross_check else ()))
    for slot, specs in slots:
        for spec in specs:
            if isinstance(spec, dict) and spec.get("kind") == "adapter":
                return (f"eval.{slot} declares an `adapter` reader. A gate reader must be a "
                        "declarative built-in, never agent-authored code — an adapter gate defeats "
                        "the scorer freeze. This node is failed rather than scored; fix the task "
                        "spec and resume.")
    return None


def _drift(primary: Optional[float], cross: Optional[float], tol: float) -> bool:
    """True if the frozen adapter's `primary` metric is not corroborated by the independent
    `cross` reader: either the cross reader produced nothing (can't confirm) or the two
    diverge beyond `tol` (relative+absolute, so it scales with the metric's magnitude).
    Only called when there IS a primary to corroborate."""
    import math
    if cross is None or not math.isfinite(primary) or not math.isfinite(cross):
        return True                                    # can't corroborate -> drift (defense)
    return abs(primary - cross) > tol * (1.0 + abs(cross))


# Where `eval.setup`'s Python packages land inside the container so they survive to the eval. Under
# the /work bind (= the node's own workdir on the host), so it is per-node and disappears with it.
_DOCKER_DEPS_DIR = "/work/.looplab-deps"


def make_docker_wrap(mount_root: str, image: str, network: str = "none",
                     mem: Optional[str] = None, cpus: Optional[str] = None,
                     runtime: Optional[str] = None, binds: Optional[list] = None,
                     env: Optional[dict] = None, readonly_rootfs: str = ""):
    """untrusted tier (ADR-13, Phase 4): return a `wrap(argv, host_cwd) -> argv` that runs the
    command inside `docker run` with the run workspace bind-mounted at /work and the network
    off by default — a real isolation boundary for executing an arbitrary framework. The bind
    mount means files the container writes (metrics, logs) appear on the host, so metric
    reading still happens on host paths afterward. Fails LOUDLY if the docker CLI is absent
    rather than silently running unsandboxed (mirrors sandbox.DockerSandbox).

    `binds`: extra (host_path, read_only) mounts, bound at the SAME absolute path inside the
    container. Symlink-mounted data/reference sources need this — the /work bind carries only the
    symlink, which would otherwise dangle in the container — and binding a non-editable source
    `:ro` is the MOUNT-LAYER enforcement of the per-source `edit:false` permission: code running
    in the sandbox physically cannot write the operator's original, matching the write-tool gate
    (mega-review fix; the write gate alone couldn't stop a declared train stage from mutating the
    original through ./<name>).

    `readonly_rootfs`: "" (default) leaves the container's own filesystem writable, exactly as
    before; a size like "1g" adds `--read-only` plus a tmpfs scratch of that size at each of
    `sandbox.READONLY_SCRATCH_DIRS`. The `/work` bind and the extra `binds` are UNAFFECTED — a
    read-only ROOT filesystem does not change a bind mount's own mode — which is the whole reason
    this is expressible at all: the eval's checkpoints, logs and metric file keep landing on the
    host. Read `sandbox.readonly_rootfs_argv` for what it costs."""
    require_docker_cli("eval")
    # Eagerly, beside the docker probe: `wrap` builds its argv per COMMAND, so an unparseable size
    # would otherwise refuse inside the first stage of the first node instead of at wrap construction.
    readonly_rootfs_argv(readonly_rootfs)
    root = Path(mount_root).resolve()
    gpu_args = docker_gpu_argv(env, runtime=runtime)
    extra: list[str] = []
    for bind in (binds or []):
        # `(host_path, read_only)`, or `(host_path, read_only, container_path)` when the caller maps
        # the source to a destination of its own — a Windows host's path is no Linux container path
        # (`engine/eval_dispatch.py::docker_use_binds`). The pair keeps the same-path rule below.
        p, ro = bind[0], bind[1]
        dst = bind[2] if len(bind) > 2 else None
        raw = os.fspath(p)
        # A task may deliberately carry a POSIX-absolute source path even when the Docker
        # client runs on Windows.  WindowsPath.resolve() treats `/data/raw` as rooted on the
        # current drive and silently rewrites it to `C:/data/raw`, so the same-path mount no
        # longer matches the symlink target inside the Linux container.  Preserve that path
        # dialect (while lexically normalizing `.`/`..`); drive/UNC and relative host paths
        # still go through the native resolver as before.
        if os.name == "nt" and raw.startswith("/") and not raw.startswith("//"):
            ap = posixpath.normpath(raw)
        else:
            ap = Path(raw).resolve().as_posix()
        # Use `--mount` (comma-separated key=value) instead of `-v host:container[:ro]`: the colon form
        # is MALFORMED for a resolved Windows host path — `C:/data:C:/data:ro` -> Docker Desktop "too
        # many colons" — so untrusted Windows RepoTasks with extra inputs failed (arch-review §4 P1-8).
        # `--mount` parses src/dst as explicit keys with no colon ambiguity. dst mirrors the symlink
        # target (same absolute path) so the in-/work symlink resolves in the container. Only real
        # symlinks reach here (see _data_binds), so on POSIX ap is a valid Linux container path; a
        # copied-in source (the common Windows case) rides in the /work bind and is never bound here.
        spec = f"type=bind,src={ap},dst={dst or ap}" + (",readonly" if ro else "")
        extra += ["--mount", spec]

    def _build(env: Optional[dict]):
        """The wrap closure over ONE environment. Parametrized (rather than closing over the
        `make_docker_wrap` argument directly) so a stage that declares its own `env` can get a wrap
        that forwards it — see `rebind_env` below. `gpu_args` stays computed ONCE from the engine's
        env: the GPU pin is the engine's, `validate_env_map` refuses a declared CUDA_VISIBLE_DEVICES,
        and re-deriving `--gpus` per stage from a declaration would be exactly the override it refuses.
        """

        def wrap(argv: list[str], host_cwd: str) -> list[str]:
            rel = os.path.relpath(Path(host_cwd).resolve(), root).replace(os.sep, "/")
            if rel == ".." or rel.startswith("../"):     # cwd outside the mounted root -> never escape
                raise ValueError(f"eval cwd {host_cwd!r} is outside the mounted workspace {str(root)!r}")
            cdir = "/work" if rel in (".", "") else f"/work/{rel}"
            # Forward engine-provided env INTO the container: `docker run` does not inherit the host
            # client's environment, so without `-e` the LOOPLAB_EVAL_SEED (and any eval env) never
            # reaches the eval — every confirm seed would read the default seed and the variance gate
            # would collapse. Mirrors DockerSandbox.run's `-e` forwarding.
            # `docker_gpu_env` is the shared choke point that reconciles the GPU/CPU env AND strips
            # secret-named host vars (its SECURITY note) — so both this tier and DockerSandbox.run get the
            # same fail-closed `-e` boundary; nothing extra to filter here.
            envs: list[str] = []
            for k, v in docker_gpu_env(env, gpu_args=gpu_args).items():
                envs += ["-e", f"{k}={v}"]
            # MAKE `setup` STICK. Every call here is its own `docker run --rm`, so a dependency the
            # task's `eval.setup` installs used to die with that container and the eval ran in a pristine
            # one — "installs dependencies before each eval" silently installed nothing, and every node
            # failed on `ModuleNotFoundError` while the operator paid for the repair loop. The mount root
            # is the NODE's workdir (eval_dispatch passes it), so a directory inside it is per-node,
            # already writable by that node's own container, and carries nothing between nodes.
            # `PYTHONUSERBASE` + `PIP_USER` is the mechanism rather than PIP_TARGET/PYTHONPATH because
            # Python adds the user site directory to sys.path natively — no version-dependent path for us
            # to reconstruct and get wrong. Deliberately NOT also overriding PATH: the value would have to
            # be spelled out in full from out here, which would clobber an image that puts its interpreter
            # somewhere non-standard (conda images — the MLE-bench tier — are exactly that), so persisting
            # console scripts is not worth breaking those. KNOWN LIMITS: importable Python packages
            # persist; a setup-installed console script and anything `apt-get` installs do not.
            envs += ["-e", f"PYTHONUSERBASE={_DOCKER_DEPS_DIR}", "-e", "PIP_USER=1"]
            # Resource + privilege hardening comes from the ONE builder both untrusted Docker tiers
            # share (`sandbox.docker_run_argv`), so this command-eval path and the solution.py path
            # cannot drift apart again — they had, and this tier once ran with default caps as root.
            # The two docs (generating-code.md untrusted-tier command, configuration.md
            # sandbox_memory/cpus rows) promise exactly those flags for this tier; the engine threads
            # settings.sandbox_* into `mem`/`cpus` here.
            return docker_run_argv(
                image, network=network, mount_root=str(root), workdir=cdir, runtime=runtime,
                gpu_args=gpu_args, mem=mem, cpus=cpus, env_args=envs,
                extra_mounts=extra, readonly_rootfs=readonly_rootfs) + list(argv)

        wrap._docker = True   # marks a real container wrap -> run_command_eval adds in-container timeout
        wrap._mount_root = str(root)   # host_score guards the held-out labels against the MOUNTED root
        # THE TWO TIERS MUST AGREE. On the subprocess tier a stage's declared `env` reaches the child
        # by being merged into `run_argv`'s env dict; `docker run` inherits NOTHING from the host
        # client, so on this tier the only way in is another `-e` pair — i.e. a different wrap. This
        # is what `_run_stages` asks for when a stage declares `env`, and its absence is what
        # `_stage_wrap` treats as "this wrap cannot carry the declaration", refusing the stage rather
        # than running it in an environment the operator did not declare.
        wrap.rebind_env = lambda extra: _build(merge_env(env, extra))
        return wrap

    return _build(env)


def _violations(out, wd, constraints, wrap, since=None, env=None) -> list[dict]:
    """Read each constraint (a reader spec + a `max`/`min` bound) and return the ones not
    satisfied (incl. a value that couldn't be read — an unverifiable constraint is a
    violation, never a silent pass). Multi-objective gate (#2/#5): a violating node is still
    measured but excluded from best-selection. `since` applies the same freshness gate as the
    primary read — a stale constraint file reads as unverifiable -> violation (fail-closed)."""
    out_list = []
    for c in (constraints or []):
        val = read_metric(out, wd, c, wrap=wrap, since=since, env=env)
        bad = (val is None
               or (c.get("max") is not None and val > c["max"])
               or (c.get("min") is not None and val < c["min"]))
        if bad:
            out_list.append({"name": c.get("name", "constraint"), "value": val,
                             "max": c.get("max"), "min": c.get("min")})
    return out_list


def _timed_out(to: bool, rc: int, is_docker: bool) -> bool:
    """Fold a DOCKER timeout exit code into the subprocess-level timed-out flag (doc 25 RA-02).

    Under the container tier the deadline is enforced by coreutils `timeout` INSIDE the container,
    so the host subprocess exits normally and `run_argv` reports `to=False`; the timeout shows up
    only as exit 124 (SIGTERM) or 137 (SIGKILL escalation). Written out at all three run sites, and
    a site that forgets it reports a timed-out eval as an ordinary non-zero failure — which sends
    the Developer to repair code that never got to finish.
    """
    return bool(to or (is_docker and docker_timed_out(rc)))


def _stall_window_for(stall_timeout: Optional[float], budget: float,
                      stall_cap: Optional[float]) -> Optional[float]:
    """The no-output window for one command: an explicit `stall_timeout` wins, else derive it from
    that command's own budget. Two sites spelled this, and they must agree — a staged pipeline whose
    stages derived a different window from the single-command path would kill healthy long stages.
    """
    return stall_timeout if stall_timeout is not None else _stall_window(budget, stall_cap)


@dataclass(frozen=True)
class _EvalExec:
    """The execution knobs both eval paths hand to `run_argv` unchanged (doc 25 RA-02).

    Ten values were threaded identically through the staged loop and the single-command branch, so
    the two run sites read as different code while differing only in what they run and how long for.
    `bound`, `wrap_argv`, `log` and `span` are the closures `run_command_eval` builds once: the
    GPU-flag cap plus the in-container `timeout` prefix, the docker wrap, the live log path, and the
    tracer span.
    """
    wd: Path
    env: Optional[dict]
    cancel: object
    max_output_bytes: int
    grace: float
    is_docker: bool
    wrap: object
    stall_timeout: Optional[float]
    stall_cap: Optional[float]
    # The one-shot deadline judge and its clamp (`sandbox._granted_grace`). Carried HERE, beside the
    # stall knobs, because both eval paths hand them to `run_argv` unchanged and neither may grow its
    # own copy of the policy — a grace the staged path grants and the single-command path does not
    # would be an unexplained difference in how long the same node is allowed to run.
    bound: object
    wrap_argv: object
    log: object
    span: object
    on_deadline: object = None
    deadline_grace_max_s: Optional[float] = None
    # Whether the SINGLE-command path arms the deterministic divergence watchdog. Defaulted here
    # (and last, so the non-default fields above keep their order) so a bare construction gains no
    # kill authority it did not ask for — the same rule the LEGACY snapshot row states for a resume.
    divergence_watch: bool = False
    # THE LIVE STAGE CURSOR, published to whoever injected it. Defaulted to None for the reason
    # every other instrument here is: `run_command_eval` is the public library entry point, and a
    # caller that injects nothing must behave byte-identically to one from before this existed.
    on_stage_event: object = None


def _with_process_ownership(result: RunResult, record: dict) -> RunResult:
    """Attach in-memory quarantine evidence without widening RunResult's durable schema."""
    if record:
        result.process_ownership = record
    return result


@dataclass
class _EvalRun:
    """What one eval path produced, for the metric read that follows it.

    Every field has a default ON PURPOSE. The tail of `run_command_eval` reads rc/out/err/timed_out
    and the watchdog signals from whichever branch ran, and a branch that left one unbound raised
    UnboundLocalError out of the eval worker — so the node got no terminal event at all. That is the
    `_sig` bug doc 25 RA-02 cites as its evidence, and it was fixed by adding one more pre-binding
    to one branch. Reading the tail off a single object with defaults makes the whole CLASS of
    cross-branch leak unrepresentable instead of fixing its latest instance.

    `early` is a RunResult the caller returns AS IS: a failed stage, or one whose inter-stage check
    raised a concern, is terminal and never reaches the metric read.
    """
    rc: int = 0
    out: str = ""
    err: str = ""
    timed_out: bool = False
    signals: dict = field(default_factory=dict)
    # In-memory process identities across every stage, never part of RunResult's serialized schema.
    process_ownership: dict = field(default_factory=dict)
    stage_results: Optional[list] = None
    early: Optional[RunResult] = None
    # HOST-SIDE SCORING (doc 52 row 10a): the stdout of the last candidate-side stage before the
    # host scorer ran (what the candidate said about itself), and the host scorer's receipt.
    self_out: str = ""
    host_receipt: Optional[dict] = None
    # The METRIC SUBJECT binding, captured at the FINAL stage's start (see `_bind_subject`). It is
    # on this object rather than returned separately for the reason every other field here is: the
    # tail must never read a name the branch that ran happened not to bind.
    metric_subject: Optional[dict] = None
    # WHOSE STDOUT `out` CURRENTLY IS — this stage's, or the previous one's. `out` is overwritten
    # only when a stage's command actually RUNS, and three of the early returns fire BEFORE that
    # (the host-scorer subject expansion, the `needs` input contract, the declared-environment
    # refusal), so at those the field still holds the stdout of the stage that PASSED. Anything that
    # reads a stage's own words off `out` has to be able to tell the two apart:
    # `declared_failure_reason` could not, and stamped a reason a PASSING stage declared onto a
    # later stage's unrelated failure — which `triage._failure_reason` ranks above the exit code, so
    # an engine-measured, REPAIRABLE `needs_failed` was reclassified as a non-repairable
    # `rules_violation` and the node was abandoned instead of repaired. Cleared at the top of every
    # stage iteration and set beside `out`, so it is a fact about THIS stage and not a convention.
    out_is_this_stage: bool = False


# --- The inter-stage checker's VERDICT vocabulary ----------------------------------------------
# WHETHER THIS STAGE PHYSICALLY FAILED. Until 2026-08-13 the checker had exactly two things it could
# say — the literal "OK", or anything else, which failed the node — and the fixed rule that read it
# was `startswith("OK")`. That collapses three different facts into the most expensive one, and the
# corpus says so: `stage_finished.status == "check_failed"` discarded **46.6 GPU-hours across 21
# stages**, more than every crash, timeout and artifact-contract failure in `runs/` put together, and
# 43 % of all the compute that ever produced a usable metric (109 h). Two of those stages —
# `rubert-dr-0807` nodes 1 and 3 — were 14.7 h and 14.9 h of training that exited 0.
#
# The three facts, and why only the first may kill a stage:
#   * the stage physically failed — a traceback, a NaN/inf loss, no checkpoint, a silent fallback to
#     a stale model, a loss literally unchanged from step one. Naming one of these is a claim about
#     MECHANISM that the log either shows or does not.
#   * the checker judged QUALITY, which the prompt has forbidden since the incident where it failed
#     the run's BEST model. It kept doing it: `rubertlite-dense-retrieval` node 21 was killed with
#     "validation recall (0.79) is below previous best (0.8491)" — the banned comparison, verbatim,
#     in the concern that ended the node. The prompt rung is SPENT; a rule is needed.
#   * the checker COULD NOT TELL — "No output provided for stage 'prep', cannot confirm success"
#     (`rubertlite-dr-unified-v4` nodes 1, 4 and 8). An absence of evidence is not evidence of
#     failure, and a silent-but-successful data-prep stage produces the identical bytes. No wording
#     could separate those two, which is exactly the shape doc 36 names.
#
# So the LINE IS MECHANICAL, NOT DESCRIPTIVE, the same way `triage.py`'s two engine-minted verdicts
# are: a stage dies only when the checker names a member of this CLOSED set. Everything else — an
# out-of-enum kind, prose, a quality comparison, an empty answer — coerces to `inconclusive`, which
# is RECORDED on the stage row and does not fail anything. Fail-OPEN is right here and is not a
# weakening, because this decision is "what happens NEXT" and nothing about the RECORD rests on it:
# the deterministic `expect.files` artifact contract has ALREADY run and passed before the checker is
# ever consulted, the metric still comes from the operator's own reader over the protected `score`
# stage, and `metric_salvage.VETO_STAGE_STATUSES` still refuses to salvage anything the checker DID
# condemn. What a wrong `inconclusive` costs is one more stage's runtime; what a wrong `check_failed`
# costs is measured above.
STAGE_CHECK_INCONCLUSIVE = "inconclusive"
# The stage-row key an inconclusive verdict is recorded under. DELIBERATELY NOT `concern`, and
# deliberately not the value constant above: `concern` means "this is why the stage FAILED" to the
# repair loop and to `metric_salvage`, and an inconclusive stage did not fail. A reader keying on
# `status` sees nothing new; a reader who wants the doubt asks for it by name.
STAGE_CHECK_INCONCLUSIVE_KEY = "check_inconclusive"
# The kind an UNSTRUCTURED answer carries. It is HARD, on purpose and only for back-compat: a
# `check_fn` that returns a bare string is the historical contract (a library caller, and the doubles
# throughout the suite), and silently downgrading those to advisory would retire the gate for every
# caller that never migrated. The engine's own checker never produces it.
STAGE_CHECK_UNSTRUCTURED = "unstructured"
# The physical-failure classes a checker may kill a stage with. `declared_condition_violated` is the
# one non-physical member and is admissible only because the condition was DECLARED — see
# `engine/eval_stages.py`, which refuses that kind outright when the stage declared no `expect.assert`
# (a checker may not invoke a contract that does not exist).
# The one member of that set whose evidence the ENGINE can also read — see the epoch-floor block
# below. Named rather than spelled inline because the veto is scoped to exactly this kind and a
# typo'd literal would silently widen it to the five PHYSICAL failures, which no derivation here
# may touch.
STAGE_CHECK_DECLARED_CONDITION = "declared_condition_violated"
STAGE_CHECK_HARD_KINDS = ("crash", "nan_or_inf_loss", "no_artifact_written", "silent_fallback",
                          "loss_unchanged_from_first_step", STAGE_CHECK_DECLARED_CONDITION,
                          STAGE_CHECK_UNSTRUCTURED)


# --- THE DECLARED-EPOCH FLOOR: the one question the checker kept getting wrong -------------------
# `declared_condition_violated` is the only hard kind that is not a claim about MECHANISM, and it is
# the only one whose evidence is a NUMBER the trainer prints about itself. That is what made it
# unstable: on `runs/rubertlite-dr-unified-v9` node 0 the SAME stage, re-run, produced two verdicts
# on evidence that differs only in its noise —
#   attempt A  {'train_runtime': 5137.504, …, 'epoch': 14.87}  -> FAIL declared_condition_violated
#                "training ended at epoch 14.87, not all 15 epochs completed."
#   attempt B  {'train_runtime': 5128.1169, …, 'epoch': 14.87} -> OK
# — and the refusal bought a full re-train: 8,399.9 stage seconds, 2.33 GPU-h, for a result that
# came back byte-for-byte the same shape. The two prompts are 4,710 characters each and every loss
# line in them differs, because two runs of the same training are not bit-identical; NOTHING that
# bears on "did the declared epochs run" differs between them. So the divergence is in the JUDGE,
# not in its input, and canonicalizing the input cannot reach it.
#
# WHAT THE MODEL IS ACTUALLY BEING ASKED. `epoch: 14.87` against `n_epochs: 15` is not the trainer
# stopping early. HF derives `max_steps` from a FLOORED updates-per-epoch and then takes the CEILED
# number each epoch, so the step budget runs out inside the last epoch: measured on that node's own
# log, 114 optimizer steps per epoch (logging_steps=10, 0.0877 epoch per logged line) against a
# 1,695-step schedule = 14.868 epochs, and the bar reached `1695/1695`. The shortfall is 15 steps of
# 1,710, it is a property of the library's arithmetic, and it is UNREPAIRABLE — the re-train the
# refusal bought reported 14.87 again. Deciding that by asking a model is asking it to know a third
# party's rounding convention, at temperature, from a 4,000-character tail.
#
# WHY THE STEP COUNTER IS THE WRONG DETERMINISTIC ANSWER, and this is the measurement that shaped
# this block. "Did the counter reach its total?" is TRUE for every one of the five
# `declared_condition_violated` rows in `runs/`, the genuine shrinkages included: v8 node 8 reached
# `11232/11232`, v8 node 9 `4236/4236`, v9 node 1 `5652/5652`, each with its own `train_runtime`
# summary — all three had had their SCHEDULE shrunk and then completed it. A pre-answer keyed on the
# bar would have said "complete" about exactly the node the rung exists to refuse. It is also not
# reachable from here at all: the bar is written to STDERR and the checker is handed `run.out`, so
# the string `1695/1695` appears in none of the four v9 prompts.
#
# WHAT IS DECIDABLE is the trainer's own final epoch against the DECLARED one, and the corpus says
# the two populations do not touch. Replaying all 42 stage-check calls in `runs/` that carried an
# `expect.assert` (v6/v8/v9 — no other run has ever declared one): 18 land inside the last declared
# epoch with a shortfall of 0.00-0.13 epochs, 4 fall short by 4.01-49.00. A one-epoch boundary sits
# in a gap 7.7x above the largest benign shortfall and 4.0x below the smallest genuine one.
#
# WHAT THIS MAY AND MAY NOT DO (docs/36). The numbers come from text the candidate's own training
# script wrote, so this derivation may only ever ACQUIT — it downgrades a `declared_condition_violated`
# refusal to `inconclusive` and can never raise a verdict, never fail a stage, and never touch the
# five PHYSICAL kinds. That is not a new authority for the candidate: a script that wants this rung
# silent can already have it by printing no epoch at all (the checker's own prompt says "if the
# output does not say either way, reply OK"), so a reading that requires it to print a HIGH epoch
# adds no route that was not already open and wider. Nothing on the RECORD side moves either — the
# metric still comes from the operator's reader over the protected `score` stage, `expect.files` has
# already been verified on disk, and a vetoed row is still marked and still visible.
EPOCH_COMPLETION_REACHED = "reached"
EPOCH_COMPLETION_SHORT = "short"
EPOCH_COMPLETION_UNKNOWN = "unknown"
# How much of the stage's stdout the derivation reads. Deliberately WIDER than the 4,000 characters
# the model is shown: the model's window is a context budget, this one only has to contain the
# trainer's end-of-training summary, and a script that prints a few pages after training would push
# that summary out of a 4,000-char tail and turn a decidable case into `unknown`. Fail-closed either
# way — `unknown` leaves the refusal standing.
#
# In the SHIPPED configuration this is the whole of `run.out`: `run_argv` already clamps each stream
# to `max_output_bytes` (64,000, and `engine/eval_dispatch.py` passes no other value — the
# speculation envelope even pins it), so the bound below can never bind there. It is written down
# anyway because `run_command_eval` is a public entry point a library caller can hand a larger cap,
# and a derivation on the eval's critical path owes its own bound rather than inheriting somebody
# else's.
DECLARED_EPOCH_SCAN_CHARS = 65536
# The boundary, in epochs. ONE, because a trainer that completed N epochs reports a final epoch in
# (N-1, N] — the fraction is where the step budget ran out inside the last one — while a shrunken
# schedule reports a whole number of epochs less. See the 0.13 / 4.01 measurement above.
DECLARED_EPOCH_TOLERANCE = 1.0
# The stage-row key the veto is recorded under. A THIRD key beside `concern` and
# `check_inconclusive`, not a reuse of either: `concern` means "this is why the stage FAILED" and
# this stage did not fail, `check_inconclusive` carries what the MODEL said, and this carries what
# the ENGINE read that contradicts it. Folding them would make the row unable to say that the two
# disagreed, which is the whole event worth recording.
STAGE_CHECK_EPOCH_VETO_KEY = "check_epoch_reached"

# "all <N> [word]{0,4} epochs" — the declaration shape, and deliberately only that shape. It must
# see `all 15 training epochs`, `all 50 epochs of DCL+R-Drop nll_cos training` and
# `all 10 epochs completed with mined negatives disabled`, and it must NOT try to read a bare
# `15 epochs` out of prose, because the veto's whole safety rests on the number being the
# declarer's own TARGET rather than any epoch count that happens to be in the sentence.
_DECLARED_EPOCHS_RE = re.compile(
    r"\ball\s+(\d{1,4})\s+(?:[A-Za-z][A-Za-z0-9_+.\-]*\s+){0,4}?epochs?\b", re.IGNORECASE)
# The trainer's END-OF-TRAINING summary and the epoch INSIDE it. One regex, not two, and that is
# the point: reading the last `'epoch':` anywhere and separately asking whether a `train_runtime`
# record exists would accept a script that trains twice and is killed inside the second training,
# because the FIRST training's summary is still in the window. Binding the epoch to the summary
# record makes "the trainer finished" and "this is where it finished" one fact.
_TRAIN_SUMMARY_EPOCH_RE = re.compile(
    r"['\"]train_runtime['\"]\s*:.{0,400}?['\"]epoch['\"]\s*:\s*(\d+(?:\.\d+)?)", re.DOTALL)


def declared_epoch_target(assertion: str) -> Optional[int]:
    """The epoch count a stage's `expect.assert` DECLARES, or None when it declares none — or more
    than one, which is the same answer for the same reason.

    Two distinct numbers ("all 15 epochs … then all 3 fine-tuning epochs") mean the sentence has no
    single target, and a veto that picked one would be choosing which half of the declaration to
    hold the stage to. None is the fail-closed answer: the refusal stands."""
    found = {int(m) for m in _DECLARED_EPOCHS_RE.findall(assertion or "")}
    if len(found) != 1:
        return None
    n = found.pop()
    return n if n >= 1 else None


def training_summary_epoch(text: str) -> Optional[float]:
    """The epoch the trainer reported in its own END-OF-TRAINING summary, or None if it never
    wrote one.

    None is not "zero epochs" — it is "the trainer did not say it finished", which is exactly the
    state a killed or crashed training leaves behind, and which must never satisfy the floor."""
    found = _TRAIN_SUMMARY_EPOCH_RE.findall(text or "")
    if not found:
        return None
    try:
        return float(found[-1])
    except (TypeError, ValueError):        # pragma: no cover — the group is a float literal
        return None


def declared_epoch_completion(assertion: str, text: str) -> tuple:
    """`(state, target, observed)` — did the trainer's own summary reach the DECLARED epoch count?

    TOTAL and pure; the one derivation the veto turns on, hoisted so it has a truth table
    (`tests/test_stage_epoch_floor.py`) rather than living inside `_run_stages`' frame.

      • `reached` — a target was declared, the trainer wrote its end-of-training summary, and that
        summary's epoch is inside the LAST declared epoch (> target - 1). The only state that
        acquits.
      • `short`   — a target was declared and the summary is a whole declared epoch or more below
        it. The shrunken-experiment state; the refusal stands and this says so explicitly.
      • `unknown` — no single declared target, or no end-of-training summary. Also the refusal
        standing, but for the opposite reason: nothing here has an opinion.
    """
    target = declared_epoch_target(assertion)
    if target is None:
        return EPOCH_COMPLETION_UNKNOWN, None, None
    observed = training_summary_epoch(text)
    if observed is None:
        return EPOCH_COMPLETION_UNKNOWN, target, None
    if observed > target - DECLARED_EPOCH_TOLERANCE:
        return EPOCH_COMPLETION_REACHED, target, observed
    return EPOCH_COMPLETION_SHORT, target, observed


def epoch_floor_acquits(kind: str, assertion: str, text: str, *, artifact_contract: bool) -> tuple:
    """`(acquitted, note)` for one checker verdict. The whole veto, in one statable place.

    FOUR conjuncts, and each is a separate way to fail closed:
      1. the verdict is `declared_condition_violated` — the five PHYSICAL kinds are claims about
         mechanism that no epoch reading contradicts, and this must never reach them;
      2. the stage DECLARED artifacts (`expect.files`), which `verify_stage_artifacts` has already
         checked on disk before the checker was consulted. This is what lets the veto rescue the
         WHOLE verdict rather than only its epoch clause: every declaration in the corpus that
         names something besides an epoch count names a SAVED ARTIFACT, and that clause is the one
         the engine has already answered deterministically. A declaration whose second clause is
         something else again — "and validation loss below 5" — is a QUALITY judgement the base
         prompt has forbidden the checker to fail a stage for since the incident where it failed the
         run's best model, so the only clauses this can wrongly acquit are ones that were never
         admissible;
      3. a single declared epoch target;
      4. the trainer's own end-of-training summary, inside the last declared epoch.

    Returns the ENGINE's sentence when it acquits, so the row records what contradicted the model
    rather than only that something did."""
    if kind != STAGE_CHECK_DECLARED_CONDITION or not artifact_contract:
        return False, ""
    state, target, observed = declared_epoch_completion(assertion, text)
    if state != EPOCH_COMPLETION_REACHED:
        return False, ""
    return True, (f"the stage declared {target} epochs and its own end-of-training summary reports "
                  f"epoch {observed:g}, inside the last declared epoch, so the declared-condition "
                  f"refusal is not acted on (a fractional final epoch is how the trainer reports a "
                  f"step budget that ran out inside the last epoch, not a shortened run)")


@dataclass(frozen=True)
class StageCheckVerdict:
    """A structured answer from the inter-stage checker: `kind` decides, `concern` explains.

    Returned INSTEAD of a bare concern string by a checker that speaks the vocabulary. `_run_stages`
    accepts both shapes forever — the string path is byte-for-byte what it always was."""
    kind: str
    concern: str


def coerce_stage_check_kind(value) -> str:
    """Normalize a checker-supplied failure kind to a member of `STAGE_CHECK_HARD_KINDS`, failing
    to `STAGE_CHECK_INCONCLUSIVE`.

    The one place "did the checker name a hard failure?" is spelled. It refuses
    `STAGE_CHECK_UNSTRUCTURED` off this path deliberately: that kind marks the legacy string return
    and is minted by `_stage_check_outcome` alone, so a model that emits the literal word cannot
    borrow the back-compat branch's authority to kill a node."""
    v = str(value or "").strip().lower()
    if v == STAGE_CHECK_UNSTRUCTURED:
        return STAGE_CHECK_INCONCLUSIVE
    return v if v in STAGE_CHECK_HARD_KINDS else STAGE_CHECK_INCONCLUSIVE


def _stage_check_outcome(verdict) -> tuple:
    """`(kind, concern)` for whatever the duck-typed `check_fn` returned. Total — never raises.

    Three accepted shapes: falsy => the stage passed; a `StageCheckVerdict` (or anything carrying
    `.kind`/`.concern`) => the structured path; anything else => the historical bare concern string,
    which stays HARD so no existing caller silently loses the gate."""
    if not verdict:
        return "", ""
    kind = getattr(verdict, "kind", None)
    if kind is not None:
        concern = str(getattr(verdict, "concern", "") or "")
        if not concern:
            return "", ""          # a verdict with nothing to say is not a failure
        return coerce_stage_check_kind(kind), concern
    return STAGE_CHECK_UNSTRUCTURED, str(verdict)
# What `_run_stages` reports when a stage declares `env` and the tier it is about to run on cannot
# carry the declaration into the child. Only reachable on a DOCKER wrap that predates `rebind_env`
# (an operator-supplied or test double marked `_docker`): the subprocess tier merges the map into
# `run_argv`'s env dict and always can. The refusal is loud and terminal on purpose — running the
# stage with the declaration silently dropped is how the two tiers would stop agreeing, and the
# failure that would produce (a loader reaching S3 because VS_LOCAL_DATA_ROOT is unset) is exactly the
# one this field exists to prevent, except now with a declaration in the manifest saying it can't happen.
#
# It is phrased for the OPERATOR, and says so, for the same reason `eval_stages.PROTECTED_SCRIPT_MISSING`
# does: it exits non-zero, so `triage._failure_reason` classifies it as `crash` and the inline-repair
# loop would otherwise spend its whole budget asking the Developer to fix something no edit can reach —
# the declaration is the operator's and so is the wrap.
STAGE_ENV_UNSUPPORTED = ("stage {stage!r} declares `env` but this run's container wrap cannot forward "
                         "environment into the container, so the declared variables would silently "
                         "not be set. Refusing rather than running the stage in an environment the "
                         "task did not declare. This is NOT a repairable code error and the agent "
                         "must not be asked to fix it: the declaration belongs to the operator and "
                         "so does the sandbox tier. Fix the TASK — drop the stage's `env` (and set it "
                         "through `eval_env` / `cmd.env` instead), or run on a tier whose wrap can "
                         "carry it.")


def _deadline_wrap(ex: "_EvalExec", wrap_argv, container_env: dict, timeout: float):
    """`(wrap_argv, env)` with the eval's own clock added (`sandbox.eval_deadline_env`).

    The subprocess tier needs nothing here — `run_argv` sets the pair from its own `timeout` — so
    the returned wrap is the caller's own unless the wrap is a REAL docker wrap that can be rebound,
    in which case the container gets the same two variables the host process gets. A docker wrap
    that cannot be rebound keeps its wrap: unlike a DECLARED stage `env` (refused by `_stage_wrap`,
    because the operator asked for it), the clock is advisory and silently absent is the honest
    fallback for a container the runtime cannot reach into.
    """
    from looplab.runtime.sandbox import eval_deadline_env
    clock = eval_deadline_env(timeout)
    if not clock:
        return wrap_argv, dict(container_env or {})
    rebind = getattr(ex.wrap, "rebind_env", None)
    merged = {**(container_env or {}), **clock}
    if getattr(ex.wrap, "_docker", False) and callable(rebind):
        stage_wrap = rebind(merged)
        return (lambda argv, hc: stage_wrap(argv, hc)), merged
    return wrap_argv, merged


def _stage_wrap(ex: "_EvalExec", stage_env: dict):
    """`(wrap_argv, problem)` for a stage whose declared `env` must reach the child on THIS tier.

    The subprocess tier needs nothing here — its env travels as `run_argv`'s dict — so a run with no
    container wrap (and any non-docker passthrough wrap, which the same dict reaches) keeps
    `ex.wrap_argv` unchanged and is byte-identical to a run without the declaration. A REAL docker
    wrap has to be rebound, because `docker run` inherits none of the host client's environment;
    `make_docker_wrap` grows exactly that seam. A wrap that claims to be docker and cannot be rebound
    is refused (see `STAGE_ENV_UNSUPPORTED`) — never run with the declaration dropped."""
    if not stage_env or not getattr(ex.wrap, "_docker", False):
        return ex.wrap_argv, None
    rebind = getattr(ex.wrap, "rebind_env", None)
    if not callable(rebind):
        return None, STAGE_ENV_UNSUPPORTED
    stage_wrap = rebind(stage_env)
    return (lambda argv, hc: stage_wrap(argv, hc)), None


def _call_stage_check(check_fn, stage: str, tail: str, assertion: str):
    """Call the inter-stage checker, handing it the stage's DECLARED success condition when it has
    one and the callee can take it.

    The signature grew a third argument, and `check_fn` is a duck-typed callback with doubles all
    over the suite and an operator-replaceable engine factory behind it. Calling three-arg
    unconditionally would raise `TypeError` inside `_run_stages`' `except Exception`, which SWALLOWS
    it and returns None — i.e. every two-arg checker would go on being called and silently never
    fire again. That is the "silent narrowing" shape CLAUDE.md warns about, so the arity is decided
    by INSPECTION (the same reasoning as `engine/crash_repair.py::_accepted_kwargs`) and an
    un-inspectable callable keeps the historical two-arg call rather than the new one.

    No assertion declared => the two-arg call, byte-identical to what it always was, so a stage using
    only `check: true` reaches the checker exactly as before.
    """
    if not assertion:
        return check_fn(stage, tail)
    import inspect
    try:
        params = inspect.signature(check_fn).parameters
    except (TypeError, ValueError):
        return check_fn(stage, tail)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()) or "expect" in params:
        return check_fn(stage, tail, expect=assertion)
    positional = [p for p in params.values()
                  if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(positional) >= 3 or any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()):
        return check_fn(stage, tail, assertion)
    return check_fn(stage, tail)


def reused_stage_count(stages, start_stage) -> int:
    """How many LEADING stages this attempt REUSES instead of running — the index `_run_stages`
    starts its loop at, and the one fact "what counts as fresh for this attempt" turns on.

    ONE derivation, because it was derived twice and the two disagreed. `_run_stages` resolves the
    name against the stage list and an UNKNOWN name leaves it at 0 — a FULL re-run, the fail-safe
    direction, since reusing on a typo would score a stale artifact. The freshness relaxation 300
    lines below tested `start_stage` for mere TRUTHINESS. On a name that matches no stage (a typo, a
    renamed stage, a `rerun_stage` carried onto a task with no `stages` at all) those two say
    opposite things: the pipeline runs from the top and reuses nothing, while every secondary reader
    has its freshness gate dropped anyway. Answer it once, from the stage list that decides it.
    """
    if not start_stage or not stages:
        return 0
    for i, s in enumerate(stages):
        name = s.get("name") if isinstance(s, dict) else None
        if str(name) == str(start_stage):
            return i
    return 0


def attempt_freshness_floor(eval_started: float, stages=None,
                            start_stage: Optional[str] = None) -> Optional[float]:
    """The mtime an on-disk artifact must clear to be THIS attempt's, or None when there is no such
    floor because the engine itself chose to REUSE an earlier attempt's stages.

    THE FRESHNESS RULE IS NOT DELETED HERE, IT IS SCOPED. A normal attempt keeps it in full: an
    artifact older than `eval_started` is a leftover from an earlier repair attempt in the
    deliberately-reused workdir (v6 nodes ran up to 4 of them), and admitting it is how a number ends
    up describing a checkpoint from two attempts ago. That is why `metric_subject.bind_one` enforces
    freshness while `verify_stage_inputs` deliberately does not — an INPUT may legitimately predate
    its stage, this attempt's NUMBER may not predate this attempt.

    A STAGE-SCOPED RE-RUN IS THE ONE ATTEMPT THAT ARGUMENT DOES NOT COVER, and it is the engine's own
    decision, not the candidate's: `_safe_reuse_start` proved the repair did not touch the earlier
    stages, so it skipped them to avoid paying for the re-train (`inline_repair_retrain_cap` is the
    budget that makes the skip worth having). The whole POINT of that skip is that the earlier
    attempt's checkpoint IS this attempt's subject — so calling it `stale` here calls the engine's
    own reuse a defect, and under `metric_subject="require"` it excludes the node from selection for
    it. The reused stages' artifacts keep their prior-eval mtime by construction; no floor derived
    from THIS attempt's clock can be satisfied by them.

    Two callers, deliberately the same rule (`_run_stages`' subject binding at the score stage, and
    the tail's secondary readers — constraints, extra metrics, the drift cross-check). What still
    keeps its floor unconditionally is the PRIMARY metric read and the stall-salvage read beside it:
    the number comes from the FINAL, re-RUN stage, so a no-op stage must never be able to promote an
    old value. Same for `verify_stage_artifacts`, which is held to its own stage's start — a stage
    that RAN owes fresh output whatever else the attempt reused.
    """
    return None if reused_stage_count(stages, start_stage) else eval_started


def bind_metric_subject(subject, workdir, *, since: Optional[float], stages=None,
                        upto: Optional[int] = None, stage: str = "",
                        subject_glob=None) -> dict:
    """The `metric_provenance` subject record for this eval — `runtime/metric_subject.bind`, called
    with THIS module's containment rule and THIS module's producer map.

    One wrapper rather than four call sites so the two facts that make the record trustworthy are
    stated once: containment is `_confined` (the same guard every metric-source path goes through,
    which resolves symlinks and `..` against the REAL workdir at eval time), and the producer map is
    `stage_output_producers` (which stage's `expect` promised this path). Given both, `expect` and
    `needs` stop being two unrelated lints and become two projections of one relation — this stage
    produced / that stage consumed THIS artifact — which is the asymmetry doc 35 §1 names as the
    actual defect behind "the contract is write-only".

    `subject_glob` rides the SAME wrapper for the same reason: a pattern's unique match is bound
    through the same `bind_one`, so it reaches the same `_confined`, the same identity and digest, the
    same producer lookup and the same freshness floor a literal does. That matters here rather than
    being a tidiness point — `Path.glob` FOLLOWS a symlinked directory, so a match can land outside
    the workdir, and it is `_confined` at the bind (not a filter inside the resolver) that refuses
    it.
    """
    from looplab.runtime import metric_subject as _ms
    producers = stage_output_producers(stages, upto if upto is not None else len(stages or []))
    return _ms.bind(subject, workdir, since=since, producers=producers, confine=_confined,
                    stage=stage, globs=subject_glob)


def absent_metric_subject() -> dict:
    """The provenance record for a metric whose task declared no subject — see
    `runtime/metric_subject.absent_declaration`. Re-exported here because the engine already reaches
    the whole eval vocabulary through `command_eval`, and a second import path for one dict is how
    two spellings of "no subject" come to exist."""
    from looplab.runtime import metric_subject as _ms
    return _ms.absent_declaration()


def _stage_beacon(ex: _EvalExec, name: str, index: int, total: int, status: str, extra: Optional[dict] = None) -> None:
    """Publish the live stage cursor, and NEVER fail the eval for it.

    Contained exactly as `stage_key_fn` is, and for the reason `Engine._progress` states: an
    instrument that can take down the multi-hour work it reports on is a downgrade, not an
    improvement. There is no `assert_progress_phase`-shaped escape hatch at THIS layer because
    `runtime` may not import `looplab.events` at all — the registered-phase check lives in the
    injected callback, on the engine side. Note what the containment below therefore costs: a
    callback raising on an unregistered triple is SWALLOWED here rather than surfaced, so the
    registry protects a developer calling `Engine._emit_progress` directly (where it raises, and
    `tests/test_eval_stage_cursor.py` drives that) and not one who typos a status into this call.
    That is the deliberate trade — the only alternative is letting an instrument kill a multi-hour
    training — and it is why the two `status` values below are literals at their call sites.

    `index`/`total` are 0-based and the DECLARED pipeline length, so a reader renders "2 of 3"
    without re-deriving the plan.
    """
    callback = getattr(ex, "on_stage_event", None)
    if callback is None:
        return
    try:
        callback({"name": name, "index": index, "total": total, "status": status,
                  **(extra or {})})
    except Exception:  # noqa: BLE001 - observability must never take down the work it reports on
        pass


# The `outcome` vocabulary of a closing stage beacon, the same words a stage ROW uses for the same
# three cases (`ok` / `fail` / `timeout` below are the row's; the beacon says `failed`, a word for a
# reader, plus `error` for a body that raised). A literal set so a reader can branch on it.
BEACON_OUTCOMES = ("ok", "failed", "timeout", "error")


def _beacon_outcome(rc, timed_out) -> str:
    return "timeout" if timed_out else ("ok" if rc == 0 else "failed")


@contextmanager
def _stage_cursor(ex: _EvalExec, name: str, index: int, total: int):
    """Bracket the region in which a process of this stage is running.

    A CONTEXT MANAGER rather than two bare calls, for two reasons that are both about the close.
    First, `finally`: a cancelled eval, a tree-kill surfacing as an exception, or a bug in the span
    machinery must all still CLOSE the cursor, because an unclosed beacon reads as live work forever
    — `buildingModel.js::openPhases` keeps a `started` with no `finished` open by design, since
    that is exactly the live case, so on a dead node it would report training that ended hours ago.
    That is the one failure mode which makes a live signal worse than no signal.

    Second, composition: entered as the FIRST item of the existing `with` statement, it adds no
    indentation to the stage body, so the block's comments stay where they are and at the width they
    were written for.
    """
    _stage_beacon(ex, name, index, total, "started")
    # HOW THE STAGE LEFT (doc 78 leftover, 2026-10-14). The close beacon used to say only
    # "finished", so a stage that crashed read exactly like one that succeeded on every surface that
    # reads beacons — the failure was visible only on the later `stage_finished` row and in
    # `failure_forensics`. The body records `exit_code`/`outcome` in `close` once its process
    # returns; a body that RAISES (a cancel, a tree-kill surfacing as an exception) closes as
    # `error`. The status word stays `finished` so every reader keyed on the open/closed PAIR
    # (`buildingModel.js::openPhases`, `stop_account`) is unchanged; `outcome` is additive.
    close: dict = {}
    returned = False
    try:
        yield close
        returned = True
    finally:
        if not returned:
            close.setdefault("outcome", "error")
        _stage_beacon(ex, name, index, total, "finished", close)


# WHAT A STAGE ROW'S `status` MAY SAY. `_run_stages` below is the only writer of these; every other
# module in the tree READS them, and until this registry existed they were bare literals spelled
# across thirteen files, with `RunResult.stages` documenting three of the eight and
# `metric_salvage.VETO_STAGE_STATUSES` naming one.
#
# A typo does not fail anywhere. It rides onto the durable `stage_finished` row and then reads as an
# unknown status at every consumer: the salvage veto stops vetoing, the UI strip draws no glyph, and
# the reuse predicate sees a stage that neither succeeded nor failed. That is the same shape as
# `TRIAGE_ACTIONS` and `CARD_BUILD_SKIP_REASONS`, both of which have a registry and a two-way scan.
#
# Ordered by lifecycle rather than alphabetically, because the ORDER is the story a row tells: a
# stage is skipped, or it runs and exits, and then its declared contract is checked.
STAGE_STATUSES: tuple[str, ...] = (
    # never ran — its inputs were reused or refused before the command was spawned
    "reused", "needs_failed", "env_unsupported",
    # ran, and this is how the process ended
    "ok", "fail", "timeout",
    # ran and exited 0, and then its own DECLARED contract refused it
    "expect_failed", "check_failed",
)

# The subset meaning "this stage did not do its job". `ok` and `reused` are the complement, and
# `reused` belongs there because a reuse is a previous run of this stage whose result still stands.
STAGE_FAILED_STATUSES: frozenset[str] = frozenset(set(STAGE_STATUSES) - {"ok", "reused"})


def _run_stages(stages: list, ex: _EvalExec, *, timeout: float, start_stage: Optional[str],
                metric: dict, eval_started: float, check_fn,
                subject: Optional[list] = None,
                subject_glob: Optional[list] = None,
                stage_key_fn=None) -> _EvalRun:
    """Run the declared stage pipeline in order; the LAST stage's output feeds the metric read.

    Multi-stage pipeline (data_prep → train → eval): run each stage in ORDER in the SAME workdir
    (artifacts persist across stages), each in its own span + <name>.log, tracking pass/fail. The
    FIRST failure stops the pipeline and returns "failed at stage <name>" — so a crash in `train`
    is pinpointed (not hidden behind an opaque single command) and the good earlier stages' outputs
    stay on disk for a later stage-scoped re-run. The LAST stage's stdout carries the metric.
    Stage-scoped re-run (Phase 2): `start_stage` re-runs the pipeline FROM that stage, reusing the
    earlier stages' on-disk artifacts (the checkpoint `train` wrote survives in the workdir). So a
    crashed `eval` is fixed without paying to re-`train`. Stages before it are marked "reused".
    An UNKNOWN name leaves `_run_from` at 0 — a FULL re-run, the fail-safe direction, since
    reusing on a typo would score a stale artifact. Pinned end-to-end (reuse, the zero-work
    markers, and that fallback) by tests/test_command_eval.py::
    test_start_stage_reuses_earlier_stages_instead_of_paying_for_them_again.

    SUCCESS CONTRACT (`expect`): a stage that exits 0 is then held to whatever it DECLARED. The
    technical half runs first and unconditionally (`verify_stage_artifacts` — declared artifacts
    exist, are non-empty, and were written by THIS run of the stage); only if that passes is the
    declared `assert` sentence handed to the LLM checker, which is the half that can see "9,364 of
    764,676". Order matters and is not cosmetic: the cheap deterministic check must not be gated
    behind a model call that may be unwired, rate-limited, or simply absent — an operator running
    without a reflect client still gets artifact verification, which is most of the value for none
    of the cost.
    There is a THIRD rung and it runs AFTER the model, not before: `epoch_floor_acquits` is the
    deterministic answer to the one declared-condition question the checker measurably could not
    hold steady (a completed training whose last logged epoch is a fraction below its declared
    count), and it may only ever downgrade that ONE kind to `inconclusive`. Nothing here may fail a
    stage on the candidate's own text.

    DECLARED ENVIRONMENT (`env`): the per-stage overlay on top of `ex.env` (which already carries the
    run- and task-level layers). It is resolved per stage rather than hoisted, because it is the one
    stage field that changes what the CHILD PROCESS is, and both tiers have to be given it the way
    that tier accepts — see `_stage_wrap`.
    """
    # WHICH stages this attempt reuses, and therefore what counts as fresh for it — one derivation,
    # shared with the tail's reader relaxation (see `attempt_freshness_floor`). The unknown-name
    # fallback lives inside `reused_stage_count`.
    _run_from = reused_stage_count(stages, start_stage)
    _fresh_since = attempt_freshness_floor(eval_started, stages, start_stage)
    run = _EvalRun(stage_results=[])
    stage_results = run.stage_results
    for _i, _stg in enumerate(stages):
        # `run.out` still holds the PREVIOUS stage's stdout until this stage's command runs.
        run.out_is_this_stage = False
        _sname = str(_stg.get("name") or f"stage{_i}")
        _scmd = list(_stg.get("command") or [])
        if _i < _run_from:
            # Reused: an earlier repair attempt already ran this stage and its on-disk artifacts
            # (e.g. the train checkpoint) are kept, so it does NOT re-run. Still emit a zero-work
            # marker span so the trace SHOWS the stage on this re-eval (labeled "reused") instead of
            # the band silently vanishing — otherwise the user sees no Train span after a repair.
            with ex.span(_sname, kind="operation", stage=_sname, reused=True):
                pass
            stage_results.append({"name": _sname, "status": "reused", "exit_code": 0, "seconds": 0.0})
            continue
        _sto = finite_timeout(_stg.get("timeout", timeout), timeout)
        if not _scmd:
            continue
        # THE METRIC SUBJECT, bound at the SCORE stage's start — i.e. the identity the artifact had
        # at the instant the stage that produces the number began looking at it. Deliberately not
        # after the pipeline: a score stage that rewrites its own input would then be recorded
        # against bytes that postdate the measurement, and "the identity the scorer saw" is the only
        # reading that makes the record a claim about the number rather than about the workdir.
        #
        # It is a READ, not a side effect (invariant #3): one `stat` plus a bounded digest, no event,
        # nothing gated on it here. The enforcement lives at the terminal, in `engine/evaluate.py`.
        #
        # `_fresh_since`, NOT `eval_started`: on a stage-scoped re-run the subject is precisely the
        # artifact the engine chose to REUSE, so binding it against this attempt's clock calls the
        # engine's own reuse `stale` and — under `metric_subject="require"` — excludes the node from
        # selection for it. The rule and the reason it is scoped rather than dropped are stated once,
        # in `attempt_freshness_floor`, which the tail's secondary readers share.
        #
        # IT RUNS BEFORE THE INPUT CONTRACT BELOW, and that ORDER is the fix for a record that lied.
        # Under `metric_subject="require"` the score stage's `needs` IS the declared subject
        # (`engine/eval_stages.py` derives one from the other), so a missing subject fails the input
        # contract and early-returns — and with the bind below that return, `run.metric_subject`
        # stayed None and `eval_dispatch`'s fallback stamped `absent_metric_subject()`, i.e.
        # `unbound_reason: "not_declared"`, on a metric whose subject WAS declared and was missing.
        # Those two states need opposite fixes (declare one vs. produce the file) and telling them
        # apart is the stated reason `UNBOUND_REASONS` is a closed vocabulary at all; under `require`
        # the wrong slug also rides into the `metric_salvaged` violation row the operator reads.
        # Nothing else moves with it: the bind is a stat plus a bounded digest of the SAME artifact
        # `verify_stage_inputs` is about to stat, one iteration of one loop earlier.
        if (subject or subject_glob) and _i == len(stages) - 1:
            run.metric_subject = bind_metric_subject(subject, str(ex.wd), since=_fresh_since,
                                                     stages=stages, upto=_i, stage=_sname,
                                                     subject_glob=subject_glob)
        # THE HOST SCORER (doc 52 row 10a): keep what the candidate said about itself (the previous
        # stage's stdout, which `run.out` is about to be overwritten with), expand `%subject%` from
        # the subject bound one line up, and take the receipt of the program that is about to run.
        # The expansion refuses exactly like `needs` does, because it IS the same fact: the input
        # the scorer was declared to read is not there. The receipt is taken BEFORE the run for the
        # reason the subject is bound before the run — a scorer rewritten while it runs must show
        # in the next node's receipt, not be hidden by a digest taken after.
        if _stg.get(HOST_STAGE_KEY):
            run.self_out = run.out
            _scmd, _subject_problem = expand_subject(_scmd, run.metric_subject, str(ex.wd))
            if _subject_problem:
                stage_results.append({"name": _sname, "status": "needs_failed", "exit_code": 0,
                                      "seconds": 0.0, "concern": _subject_problem[:700]})
                run.early = RunResult(
                    exit_code=0, stdout=run.out, metric=None, timed_out=False,
                    stderr=f"stage '{_sname}' failed its declared input contract: {_subject_problem}",
                    stages=stage_results, failed_stage=_sname, metric_subject=run.metric_subject)
                return run
            run.host_receipt = host_scorer_receipt(_scmd, str(ex.wd))
        # THE INPUT CONTRACT, before anything is spent. A stage whose declared input is not there
        # cannot succeed, and every second it runs before discovering that is a second bought at GPU
        # prices — v5 node 0 spent 76 minutes on a pipeline whose scorer read a directory the trainer
        # never wrote to. The refusal is shaped exactly like the `expect` one (a stage row, an early
        # return, `failed_stage` set) so it flows through the SAME repair loop and stage-scoped re-run
        # with no new mid-loop vocabulary — the status is different only because the remedy is.
        # `isinstance`, not `or []`: `run_command_eval(stages=...)` is public, and a raw
        # `"needs": "ckpt.pt"` string must degrade to "no contract" rather than iterate per character.
        _needs = _stg.get("needs") if isinstance(_stg.get("needs"), list) else []
        _input_problem = (verify_stage_inputs(_needs, str(ex.wd), stage=_sname,
                                              producers=stage_output_producers(stages, _i))
                          if _needs else None)
        if _input_problem:
            # WHOSE FAILURE THIS IS, when the failing input is the metric's declared SUBJECT. That
            # `needs` is not in any manifest an agent wrote: the engine DERIVES it onto its own
            # protected `score` stage from the operator's `eval.metric.subject`, so two of the three
            # fixes `NEEDS_MISSING` names are unavailable here — the Developer may not edit the score
            # stage and may not touch the operator's declaration. Repair eligibility is still RIGHT
            # (the artifact is produced by the agent's own pipeline, which it fully owns), and this is
            # deliberately NOT the `PROTECTED_SCRIPT_MISSING` shape, where no edit could ever help.
            # What was wrong was the message: it invited an edit to a stage the write gate refuses,
            # on the one failure where "make the producer write this path" is the only move the agent
            # has. So the sentence names that move, and names the operator as the only party who can
            # change the declaration itself.
            _concern = str(_input_problem)
            if subject and _i == len(stages) - 1 and any(
                    normalize_declared_path(r) in {normalize_declared_path(s) for s in subject}
                    for r in _needs):
                _concern += NEEDS_IS_METRIC_SUBJECT
            stage_results.append({"name": _sname, "status": "needs_failed", "exit_code": 0,
                                  "seconds": 0.0, "concern": _concern[:900]})
            run.early = RunResult(
                exit_code=0, stdout=run.out, metric=None, timed_out=False,
                stderr=f"stage '{_sname}' failed its declared input contract: {_concern}",
                stages=stage_results, failed_stage=_sname, metric_subject=run.metric_subject)
            return run
        # THE DECLARED ENVIRONMENT, resolved for THIS stage. `ex.env` already carries the run- and
        # task-level layers (the engine composed them into the process env before the eval started);
        # this is the per-stage overlay, applied last because it is the most specific. `isinstance`
        # for the same reason `needs` uses it: `run_command_eval(stages=...)` is public, and a raw
        # string must degrade to "no declaration" rather than being iterated.
        _senv_decl = _stg.get("env") if isinstance(_stg.get("env"), dict) else {}
        _senv = merge_env(ex.env, _senv_decl) if _senv_decl else ex.env
        _swrap_argv, _env_problem = _stage_wrap(ex, _senv_decl)
        if _env_problem:
            # The two exit codes differ ON PURPOSE and neither is a typo. The stage ROW carries 0
            # because no process ran — the same value the `needs_failed` row uses, and the only
            # honest one for a command that was never spawned. The `RunResult` carries 2, which is
            # what `eval_stages.PROTECTED_SCRIPT_MISSING` uses for the other refusal no agent edit
            # can satisfy: a zero there would send this down the "exit 0 but no metric" path and have
            # the repair loop ask the Developer to make the metric appear.
            stage_results.append({"name": _sname, "status": "env_unsupported", "exit_code": 0,
                                  "seconds": 0.0, "concern": _env_problem.format(stage=_sname)})
            # `metric_subject` rides out with EVERY early return, this one included. `run_command_eval`
            # returns `_run.early` BEFORE its own backstop bind, so a subject this loop already bound
            # (the bind runs at the top of the final stage's iteration, above) is simply lost if the
            # field is omitted — and `eval_dispatch`'s fallback then stamps `absent_metric_subject()`,
            # i.e. `unbound_reason: "not_declared"`, about a declaration the operator DID write. Same
            # defect the bind-before-`needs` ordering above was moved for, and under
            # `metric_subject="require"` the wrong slug rides into the operator-facing
            # `metric_salvaged` violation row and points the repair at the wrong fix.
            run.early = RunResult(
                exit_code=2, stdout=run.out, metric=None, timed_out=False,
                stderr=_env_problem.format(stage=_sname),
                stages=stage_results, failed_stage=_sname, metric_subject=run.metric_subject)
            return run
        # THE STAGE'S INPUT KEY, derived BEFORE the command runs because that is the only instant the
        # workdir holds this stage's inputs and not its outputs. It records; nothing branches on it —
        # see `runtime/stage_identity.py` for the 4-of-7 wrong-hit measurement that decided a cache
        # would NOT be built and for what the key does and does not cover. `stage_key_fn` is injected
        # (the closure it needs lives in `looplab/engine/`, and `runtime` imports nothing above
        # `core`); absent, the rows carry no key and every reader treats that as "cannot establish".
        # NO injected function means NO row field at all, not a reason slug: "this eval ran without
        # the instrument" (a library caller, an older engine) and "the instrument looked and could
        # not bound this stage" are different facts, and only the second names something fixable.
        _skey, _skey_reason = (None, "")
        if stage_key_fn is not None:
            try:
                _skey, _skey_reason = stage_key_fn(stages, _i)
            except Exception:  # noqa: BLE001 — an instrument may never take down an eval
                _skey, _skey_reason = None, "unreadable_workdir"
        _t0 = time.monotonic()
        # WALL-CLOCK stage start, beside the monotonic one that measures duration: the freshness half
        # of the success contract compares against `st_mtime`, which is wall clock, and monotonic
        # seconds are not comparable with it (on this box they differ by the machine's uptime — every
        # declared artifact would read as stale). Taken here, before the command runs, so an artifact
        # written by a PREVIOUS attempt of this same stage cannot pass as this one's.
        _w0 = time.time()
        # THE LIVE STAGE CURSOR, opened here and closed however this stage leaves. Deliberately NOT
        # at the top of the loop body: everything above (the reuse short-circuit, the `needs`
        # contract, the env overlay, the subject bind) either runs no process or returns early, so a
        # cursor opened there would name a stage that is not running. Its sibling `stage_started`
        # span just below answers the same question for the TRACE; this answers it for the run-level
        # status surfaces, which do not read spans.
        with _stage_cursor(ex, _sname, _i, len(stages)) as _close, \
                ex.span(_sname, kind="operation", sandboxed=bool(ex.wrap), stage=_sname) as _sh:
            # Live-band anchor: a training subprocess emits NO child LLM/tool spans, and this stage's
            # operation span is written to spans.jsonl only on CLOSE (tracing.Tracer.span), so without
            # a live child the trace view shows nothing for the whole ~hour of training and the
            # "Train"/"Evaluate" block appears only at the end. A zero-work child span carries the
            # phase stamp (see tracing._phase_ctx), which the live view bands under this stage the
            # instant it opens — the intended live mechanism, just given something to anchor on.
            with ex.span("stage_started", kind="tool", stage=_sname):
                pass
            # health_check: a declared stage is where TRAINING runs (often multi-hour). Watch its live
            # stdout for a diverged (non-finite) loss and tree-kill early instead of burning the whole
            # timeout on a model that can no longer learn — the killed stage then fails with a DIVERGED
            # marker the agent reads. Off for the short scorer `cmd` (it is not a training loop).
            # `run.signals` is the AUTHENTICATED watchdog verdict. `err` mixes the watchdog marker with
            # the CANDIDATE's own stderr, so `STALL_SENTINEL in err` is forgeable — and this is the
            # only health_check=True path, where the DIVERGE watchdog forces a non-zero exit against
            # the candidate's will. A forged stall marker turned that fail-closed verdict back into
            # an accepted self-reported metric; read the out-of-band flag instead.
            run.signals = {}
            # The eval's own clock rides both tiers (`LOOPLAB_EVAL_DEADLINE`, doc 52 row 15):
            # `run_argv` sets it for the host process from `_sto`; a container needs it forwarded.
            _swrap_argv_dl, _senv_dl = _deadline_wrap(ex, _swrap_argv, _senv_decl, _sto)
            # Where THIS attempt's bytes will start in the stage log, taken before the command runs:
            # the log is appended across attempts, and the numeric contract below must read only what
            # this attempt printed (`_attempt_log_tail`).
            _log_cursor = _stage_log_cursor(ex.log(f"{_sname}.log"))
            _raw_stall = _stg.get("stall_timeout") if _stg.get(HOST_STAGE_KEY) else None
            _stall = (float(_raw_stall)
                      if (type(_raw_stall) in (int, float)
                          and 0 <= _raw_stall <= sys.float_info.max)
                      else None)
            run.rc, run.out, run.err, run.timed_out = run_argv(
                _swrap_argv_dl(ex.bound(_scmd, _sto), str(ex.wd)), ex.wd, _sto + ex.grace,
                merge_env(_senv, _senv_dl) if _senv_dl else _senv,
                ex.max_output_bytes, ex.cancel,
                log_path=ex.log(f"{_sname}.log"), health_check=True,
                stall_timeout=_stall_window_for(
                    ex.stall_timeout if _stall is None else _stall, _sto, ex.stall_cap),
                signals=run.signals, on_deadline=ex.on_deadline,
                deadline_grace_max_s=ex.deadline_grace_max_s,
                process_ownership=run.process_ownership)
            run.timed_out = _timed_out(run.timed_out, run.rc, ex.is_docker)
            run.out_is_this_stage = True
            _close.update(exit_code=run.rc, outcome=_beacon_outcome(run.rc, run.timed_out))
            if _sh is not None:
                _sh.set_many(exit_code=run.rc, timed_out=run.timed_out, stage=_sname)
        _status = "timeout" if run.timed_out else ("ok" if run.rc == 0 else "fail")
        stage_results.append({"name": _sname, "status": _status, "exit_code": run.rc,
                              "seconds": round(time.monotonic() - _t0, 3)})
        # The key rides on EVERY row, failed ones included: "this stage has no key" and "this stage's
        # key did not match" are the two halves of a cache's yield, and only the first names anything
        # anybody could fix. A failed row is never a reuse SOURCE — `reuse_refusal`'s callers filter
        # on status — but it is evidence about the key's reach, which is what this instrument is for.
        if _skey:
            stage_results[-1][STAGE_INPUT_KEY] = _skey
        elif _skey_reason:
            stage_results[-1][STAGE_KEY_REASON] = _skey_reason
        # A stage that ran longer than its declared budget must SAY why. `seconds` alone would report
        # a 6 h stage as 6 h 20 m with nothing naming the extra twenty minutes, and the corpus reader
        # who reconstructs where the compute went (that is how the 22.0 discarded GPU-hours behind
        # this feature were found) would have no way to tell a raised budget from a granted grace.
        # From `signals`, the out-of-band channel, never from the log text.
        if run.signals.get("deadline_grace_s"):
            stage_results[-1]["deadline_grace_s"] = round(float(run.signals["deadline_grace_s"]), 3)
        if _status != "ok":
            # STALL-SALVAGE parity with the single-command path: that path reads the metric whenever
            # the run was not a hard timeout and reports the same authenticated `_sig` verdict, so
            # evaluate.py's gate (`metric is not None and not timed_out and (exit==0 or stalled)`)
            # can rescue a train+eval that printed its metric then hung on teardown (a wedged CUDA
            # finalize, a distributed barrier) and was tree-killed by the stall watchdog. Mirror it
            # for the FINAL (metric-producing) stage — an earlier stage's failure has no metric to
            # salvage, and the read is only attempted when it wasn't a hard timeout, via the call-site
            # `not to` gate below (the same gate the single-command path uses). A plain crash reads a
            # value too but stays unsalvaged (stalled False, exit!=0), exactly as in single-command mode.
            _salvaged = (read_metric(run.out, str(ex.wd), metric, wrap=ex.wrap,
                                     since=eval_started, env=ex.env)
                         if (_i == len(stages) - 1 and not run.timed_out) else None)
            run.early = RunResult(
                exit_code=run.rc, stdout=run.out, stderr=f"stage '{_sname}' failed:\n{run.err}",
                metric=_salvaged, timed_out=run.timed_out, stages=stage_results,
                failed_stage=_sname, stalled=_salvageable_stall(run.signals),
                diverged=bool(run.signals.get("diverged")), metric_subject=run.metric_subject)
            return run
        # THE SUCCESS CONTRACT, technical half. Runs on every stage that declared `expect`, needs no
        # model, and fails the stage exactly the way a non-zero exit does — same `failed_stage`, same
        # early return — so it flows into the EXISTING repair loop, the EXISTING `_safe_reuse_start`
        # and the EXISTING stage-scoped re-run with no new mid-loop vocabulary. That is the answer to
        # the BACKLOG's open question "what does verification failure DO": the stage FAILED, because a
        # stage that did not produce what it declared did not succeed, whatever it exited with.
        # `isinstance`, not `or {}`: every stage reaching a RUN has been through `validate_stages`,
        # but `run_command_eval(stages=...)` is a public entry point a library caller can hand raw
        # dicts to, and `"expect": "hard_negs.pkl"` would then raise AttributeError out of the eval
        # WORKER — no node terminal, and the run re-dies on every resume. Same failure class as the
        # unregistered metric-reader path slot in CLAUDE.md; a malformed declaration must degrade to
        # "no contract", never take down the run.
        _expect = _stg.get("expect") if isinstance(_stg.get("expect"), dict) else {}
        _artifact_problem = (verify_stage_artifacts(_expect, str(ex.wd), _w0, stage=_sname)
                             if _expect.get("files") else None)
        if _artifact_problem:
            stage_results[-1]["status"] = "expect_failed"
            # 700, not the 300 the AGENTIC concern below gets. That one is model prose and bounding
            # it is the point; this one is a fixed, code-owned sentence that is 375 characters before
            # the near-miss path is appended — at 300 the row lost its own remediation ("Do not
            # delete the declaration to make this pass") and would now lose the one part that says
            # the stage actually worked. A cap that truncates the answer is not a bound, it is a bug.
            stage_results[-1]["concern"] = str(_artifact_problem)[:700]
            # The floor this contract was checked against, so a re-check of a CORRECTED declaration
            # is held to the identical one — see `EXPECT_SINCE_KEY`.
            stage_results[-1][EXPECT_SINCE_KEY] = _w0
            # The DECLARATION that failed, verbatim, so a re-check can establish that the repair
            # actually reached IT — see `EXPECT_DECLARED_KEY`.
            stage_results[-1][EXPECT_DECLARED_KEY] = list(_expect.get("files") or [])
            run.early = RunResult(
                exit_code=0, stdout=run.out, metric=None, timed_out=False,
                stderr=f"stage '{_sname}' failed its declared artifact contract: {_artifact_problem}",
                stages=stage_results, failed_stage=_sname, metric_subject=run.metric_subject)
            return run
        # THE NUMERIC HALF (doc 52 row 24), after the artifact half and before the model: the last
        # value the stage printed for each declared key, read off its own log (the tail `run.out`
        # keeps is enough for an end-of-stage summary, and the log file is read when it is there),
        # held to the declared relation by `numeric_contract_defects`. Same status, same early
        # return and the same repair loop as the artifact half; the row records the relations and
        # the values on a pass too. Refused for salvage — see `metric_salvage._salvage_condition`.
        _numeric = _expect.get("numeric") if isinstance(_expect.get("numeric"), list) else None
        if _numeric:
            _text = run.out or ""
            _log_file = ex.log(f"{_sname}.log")              # None without a log dir (a library caller)
            _tail = _attempt_log_tail(_log_file, _log_cursor) if _log_file else None
            if _tail is not None:
                _text = _tail
            _defects, _values = numeric_contract_defects(_text, _numeric)
            stage_results[-1][NUMERIC_DECLARED_KEY] = list(_numeric)
            stage_results[-1][NUMERIC_VALUES_KEY] = _values
            if _defects:
                stage_results[-1]["status"] = "expect_failed"
                _problem = (("the OPERATOR'S host scorer REFUSED this candidate: "
                             + "; ".join(_defects) + ". The scorer and its contract are protected and "
                             "are not the fault: they measured the candidate's OUTPUT. Its printed row "
                             "in score.log says what was wrong (quality, order, speed) — repair the "
                             "candidate's code so that row passes.")
                            if _stg.get(HOST_STAGE_KEY) else
                            ("exited 0 but did NOT satisfy its declared numeric contract: "
                            + "; ".join(_defects) + ". The relation is the declarer's own bound on what "
                            "this stage produces — fix the stage or the declaration, do not delete "
                            "the declaration to make this pass."))
                stage_results[-1]["concern"] = _problem[:700]
                stage_results[-1][EXPECT_SINCE_KEY] = _w0
                _stderr = f"stage '{_sname}' failed its declared numeric contract: {'; '.join(_defects)}"
                _would_be = _diagnosis = None
                if _stg.get(HOST_STAGE_KEY):
                    # …and what the scorer's own row says about the refusal, under the keys the task
                    # declared: the number the candidate WOULD have scored and the scorer's account
                    # of why it did not (`_host_refusal_readings`). Read from the same attempt-bounded
                    # text the contract was just held to.
                    _would_be, _diagnosis = _host_refusal_readings(_stg, _text)
                    # WHAT THE REPAIR ACTUALLY READS. Every consumer downstream -- the repair prompt,
                    # the triage history, `node_repaired.error_in`, the terminal error -- is built
                    # from the TAIL of this stderr (`evaluate.py::_eval_failure_text`), never from the
                    # stage row's `concern`. So the refusal says here that the scorer is not the
                    # stage to edit, and the scorer's OWN stderr follows it, last, where a tail cut
                    # keeps it: that is where a gating scorer names the cause and the numbers
                    # (critic review 2026-09-26 of the host refusal contract).
                    _own = (run.err or "").strip()
                    _stderr = ("the host scorer REFUSED this candidate (" + "; ".join(_defects)
                               + "). Do NOT edit the score stage: it is the operator's, protected. "
                               "Repair the candidate's own code."
                               + (f"\nThe scorer said:\n{_own[-1200:]}" if _own else ""))
                run.early = RunResult(
                    exit_code=0, stdout=run.out, metric=None, timed_out=False,
                    stderr=_stderr,
                    stages=stage_results, failed_stage=_sname, metric_subject=run.metric_subject,
                    host_would_be=_would_be, host_diagnosis=_diagnosis,
                    # Which relations broke, as the fact (`RunResult.host_defects`): the failure
                    # text that replaces the stderr tail with the scorer's account must still name
                    # them (`evaluate._eval_failure_text`).
                    host_defects=list(_defects) if _stg.get(HOST_STAGE_KEY) else None)
                return run
        # WHICH BYTES the stage produced, bound at the instant the contract PASSED and against the
        # identical `_w0` floor it was just held to. `verify_stage_artifacts` proves the artifact is
        # there, non-empty and written by THIS run; only the content identity can later prove a reuse
        # candidate is still the artifact its key names, which is why `reuse_refusal` requires both
        # and why this is bound HERE rather than at the end of the pipeline — a later stage that
        # rewrites an earlier one's output must not be able to change what this row says was made.
        if _expect.get("files"):
            _outs = stage_output_identity(_expect, str(ex.wd), _w0, stage=_sname)
            if _outs:
                stage_results[-1][STAGE_OUTPUTS_KEY] = _outs
        # Phase 3 — optional inter-stage verify: a stage flagged `"check": true` hands its output tail
        # to an agentic checker (Researcher/Developer) BEFORE the next stage runs; a returned concern
        # stops the pipeline early ("failed verification") so a bad artifact (e.g. a diverged train)
        # doesn't silently feed the next stage. No check_fn / no flag => never called (zero overhead).
        #
        # A declared `expect.assert` IMPLIES the gate. Requiring `check: true` as well would mean a
        # stage that states its own success condition is silently never held to it — which is the
        # whole defect, re-created one field over. `check: true` alone keeps its historical meaning:
        # the contract-free sanity read, whose prompt still forbids quality judgements.
        _assertion = str(_expect.get("assert") or "")
        if (_stg.get("check") or _assertion) and check_fn is not None:
            try:
                _concern = _call_stage_check(check_fn, _sname, run.out[-4000:], _assertion)
            except BudgetExceeded:
                # The checker is the engine's PAID judge and re-raises the operator's spend
                # ceiling; contained below it read as "no concern" and the pipeline ran on to its
                # next paid call (review 2026-09-22, RTA-04). Safe to let through HERE: the check
                # runs between stages, so no child of this pipeline is alive to be orphaned, and the
                # eval driver's terminal-first handling expects a stage check's stop to propagate.
                raise
            except Exception:  # noqa: BLE001 — a checker failure must not crash the eval
                _concern = None
            # THE VERDICT, not the string. `_stage_check_outcome` is the one rule that decides
            # whether what came back may end a node — see `STAGE_CHECK_HARD_KINDS` for the 46.6
            # GPU-hours that motivated splitting "this stage failed" from "I cannot tell".
            _kind, _text = _stage_check_outcome(_concern)
            # THE DECLARED-EPOCH FLOOR. The one question this checker keeps getting wrong is one
            # the log states exactly, so it is not left to the model: see `epoch_floor_acquits` and
            # the block above it for the 8,399.9 s the instability cost and for why the STEP
            # COUNTER — the obvious deterministic answer — is true of every genuine shrinkage in the
            # corpus and therefore useless. It reads a WIDER window than the model was shown, and it
            # may only ACQUIT: `_kind` is only ever moved DOWN to `inconclusive`, so no derivation
            # over the candidate's own text can fail a stage, and the four physical kinds are out of
            # its reach by name.
            _epoch_ok, _epoch_note = epoch_floor_acquits(
                _kind, _assertion, run.out[-DECLARED_EPOCH_SCAN_CHARS:],
                artifact_contract=bool(_expect.get("files")))
            if _epoch_ok:
                _kind = STAGE_CHECK_INCONCLUSIVE
                # The ENGINE's reading, beside the MODEL's, and never instead of it: the row has to
                # be able to say the two disagreed, or the next reader cannot tell a stage nobody
                # doubted from one whose refusal was overridden.
                stage_results[-1][STAGE_CHECK_EPOCH_VETO_KEY] = _epoch_note[:300]
            if _text and _kind != STAGE_CHECK_INCONCLUSIVE:
                stage_results[-1]["status"] = "check_failed"
                stage_results[-1]["concern"] = str(_text)[:300]
                run.early = RunResult(
                    exit_code=0, stdout=run.out, metric=None, timed_out=False,
                    stderr=f"stage '{_sname}' failed verification: {_text}",
                    stages=stage_results, failed_stage=_sname,
                    metric_subject=run.metric_subject)
                return run
            if _text:
                # INCONCLUSIVE. The pipeline continues, and the row says the checker looked and could
                # not tell — a separate key from `concern`, which is read as "this is why the stage
                # FAILED" by the repair loop and by `metric_salvage`. Recorded rather than dropped so
                # the operator (and a later reader of the trace) can see the doubt that was raised
                # and, if it turns out to matter, declare an `expect` that states it as a contract.
                stage_results[-1][STAGE_CHECK_INCONCLUSIVE_KEY] = str(_text)[:300]
    # all stages passed -> the LAST stage's `out`/`rc`/`to` flow into read_metric below.
    return run


def _run_single(command: list, ex: _EvalExec, *, timeout: float) -> _EvalRun:
    """Run the eval as ONE command; its stdout feeds the metric read."""
    run = _EvalRun()
    # THE LIVE STAGE CURSOR for the path that declares no stages. It reports ONE step named `eval`,
    # which is what this branch is: `eval_log_plan` grants this command `LOG_ROLE_TRAINING` on the
    # ground that it "IS the training (train->eval in one process, often multi-hour)", so the cursor
    # must not go silent here just because nobody wrote a manifest. `1 of 1` is the honest count.
    with _stage_cursor(ex, "eval", 0, 1) as _close, \
            ex.span("command", sandboxed=bool(ex.wrap)) as _h:
        # Live-band anchor (see the multi-stage branch): flush a child the instant the single eval
        # command starts, so the "Evaluate" block shows live instead of only when the command ends.
        with ex.span("stage_started", kind="tool", phase="evaluate"):
            pass
        # A single-command RepoTask eval IS the training (train->eval in one process, often
        # multi-hour), not just a short scorer — so it gets the STALL watchdog too (health_check
        # stays off here: the NaN scan is for declared training stages, and a scorer may legitimately
        # print 'nan'; the stall watchdog is output-based and safe for any command).
        # THE DIVERGENCE WATCHDOG IS ARMED HERE TOO SINCE 2026-08-30, under
        # `Settings.single_command_divergence_watch`. The stated worry was a SCORER inside such a run
        # legitimately printing `loss: nan`, and the number had never been taken: replaying the
        # shipped `_StageHealthMonitor` over every preserved log on this box, it fires on 0 of 110
        # `score.log` scoring phases (30 MB) and 0 of 1 `eval.log`, against 2 of 133 `train.log`
        # which are the TRUE positives this rung exists for. It stays a SWITCH because that
        # population is a property of the deployment's scorers, not of the engine.
        # `run.signals` is the AUTHENTICATED watchdog verdict, exactly as the staged branch above uses
        # it. `err` mixes the watchdog's marker with the CANDIDATE's own stderr, so
        # `STALL_SENTINEL in err` is forgeable: a solution that prints its metric, echoes the
        # marker to stderr and exits non-zero used to report stalled=True, and evaluate.py's
        # salvage gate (`metric is not None and not timed_out and (exit == 0 or stalled)`) then
        # accepted a CRASHED run's self-reported score. This path is the common RepoTask eval, so
        # it needs the out-of-band flag just as much as the staged one.
        run.signals = {}
        _wrap_dl, _env_dl = _deadline_wrap(ex, ex.wrap_argv, {}, timeout)   # the eval's own clock
        run.rc, run.out, run.err, run.timed_out = run_argv(
            _wrap_dl(ex.bound(command, timeout), str(ex.wd)), ex.wd, timeout + ex.grace,
            merge_env(ex.env, _env_dl) if _env_dl else ex.env,
            ex.max_output_bytes, ex.cancel,
            log_path=ex.log("eval.log"), health_check=bool(ex.divergence_watch),
            stall_timeout=_stall_window_for(ex.stall_timeout, timeout, ex.stall_cap),
            signals=run.signals, on_deadline=ex.on_deadline,
            deadline_grace_max_s=ex.deadline_grace_max_s,
            process_ownership=run.process_ownership)
        run.timed_out = _timed_out(run.timed_out, run.rc, ex.is_docker)
        _close.update(exit_code=run.rc, outcome=_beacon_outcome(run.rc, run.timed_out))
        if _h is not None:
            _h.set_many(exit_code=run.rc, timed_out=run.timed_out)
    return run


def captured_result_fields(out: str, workdir: str, metric: dict, m: Optional[float], *,
                           timed_out: bool = False, metrics: Optional[dict] = None,
                           constraints: Optional[list] = None, cross_check: Optional[dict] = None,
                           enforce_drift: bool = False, drift_tolerance: float = 1e-6, wrap=None,
                           since: Optional[float] = None, env: Optional[dict] = None) -> dict:
    """Everything a `RunResult` records ABOUT the captured output once the primary metric `m` has
    been read: the drift cross-check, the declared and auto-captured extra metrics with their
    channels and directions, the constraint violations and the sweep trials.

    ONE SPELLING, for two callers that must agree: `run_command_eval` below, over the output it has
    just captured, and `engine/settled_recovery.py`, which finalizes an evaluator invocation that
    settled `ok` in a process that died before writing the node's terminal — re-reading the SAME
    captured bytes under the CURRENT spec rather than re-running hours of paid evaluation. A second
    hand-written copy of this block is how the two would have disagreed about which extras and
    which violations a recovered node carries.

    Returns the keyword arguments for `RunResult` (`metric` included, because the drift check can
    withhold it)."""
    to = timed_out
    drift = None
    if enforce_drift and cross_check and m is not None:
        cross = read_metric(out, workdir, cross_check, wrap=wrap, since=since, env=env)
        if _drift(m, cross, drift_tolerance):
            drift = {"primary": m, "cross": cross, "tolerance": drift_tolerance}
            m = None                                   # uncorroborated -> not trusted
    declared = ({name: v for name, spec in metrics.items()
                 if (v := read_metric(out, workdir, spec, wrap=wrap, since=since,
                                      env=env)) is not None}
                if (metrics and not to) else {})   # a MISSED reader (None) must not erase a
    #                                                successfully auto-captured value of the same name
    # Auto-capture: every other numeric key on the metric's own JSON line is also reported (no config
    # needed), so an experiment that prints {"metric": x, "recall@10": y, ...} surfaces them all. A
    # declared spec wins over the auto-captured value of the same name.
    auto = (json_line_extras(out, metric.get("key", "metric"))
            if (not to and metric.get("kind", "stdout_json") == "stdout_json") else {})
    # DECLARED FIRST: the map is bounded downstream (`normalize_extra_metrics`), and with the
    # declared names after ~600 auto-captured ones the bound kept the noise and dropped the task's
    # key metrics (review 2026-10-14 section 7). The values are unchanged — a declared value still wins.
    extra = ({**declared, **{k: v for k, v in auto.items() if k not in declared}} or None)
    # WHICH DOOR EACH VALUE CAME THROUGH, recorded beside the values themselves. These two channels
    # are not equally trustworthy and until 2026-08-14 the record could not tell them apart: the
    # `declared` half is operator-owned and refuses an agent-authored `adapter` reader (the check
    # ten lines up), while `auto` is EVERY other numeric key on the candidate's own stdout — no
    # declaration, no reader spec, no gate. On the preserved corpus `declared` produced 0 of the
    # 1,642 recorded values and `auto` produced all of them, including a schema VERSION number
    # recorded as a metric, and all of them reached the operator, MLflow and the reviewer beside the
    # protected primary. Tagging (rather than dropping) is what docs/36 asks for here: the RECORD
    # stays deterministic over authenticated evidence by SAYING which evidence is authenticated, and
    # the `auto_extra_metrics` gate one layer up is then expressible over the TAG instead of a
    # second, drift-prone re-derivation of the same question.
    #
    # ONLY TWO CHANNELS HERE, and that is a fact about this tier rather than an omission. The third,
    # `EXTRA_METRIC_ENGINE`, names keys printed by source the ENGINE spliced into the artifact — and
    # the one splicer that exists, `agents/toy_roles.py::ToyObjectiveDeveloper`'s CUDA probe, produces a
    # `solution.py` artifact and never a repo eval COMMAND. A repo task's argv runs the operator's
    # own program over the agent's working set; nothing the engine authored is inside it, so every
    # undeclared number on its stdout really is the candidate's. If that ever stops being true, the
    # third arm is granted where the engine can ATTEST it wrote the artifact
    # (`engine/eval_dispatch.py` over `core/models.py::apply_engine_extra_metric_channels`) —
    # never from the artifact's own bytes here, which are the candidate's, and never from a name list.
    # Same precedence as the values (`declared` wins a name collision), for the same reason.
    extra_channels = ({**{k: EXTRA_METRIC_AUTO for k in auto},
                       **{k: EXTRA_METRIC_DECLARED for k in declared}} or None)
    # WHICH WAY IS BETTER, from the DECLARING spec and nowhere else. Only names that actually
    # produced a value are oriented, so a spec whose reader missed contributes no orphan direction
    # for a key the record does not carry — the same rule the `declared` dict one line up follows.
    # `auto` keys are deliberately absent: nothing declared them, so nothing said which way is
    # better, and inventing an answer here is exactly the silent inversion this map exists to stop.
    extra_directions = ({name: d for name in declared
                         if (d := (metrics.get(name) or {}).get("direction")) in DIRECTIONS}
                        or None)
    viol = (_violations(out, workdir, constraints, wrap, since=since, env=env)
            if (constraints and not to and m is not None) else None)
    # Intra-node sweep: a RepoTask command may emit the same `{"trials": [...]}` stdout line; carry
    # it so the engine can collapse it to the node's best metric (no eval_spec change required).
    trials = json_line_trials(out) if not to else None
    return {"metric": m, "drift": drift, "extra_metrics": extra,
            "extra_metrics_provenance": extra_channels,
            "extra_metrics_direction": extra_directions,
            "violations": (viol or None), "trials": trials,
            # What the eval said about the CONDITIONS it measured under (doc 68 §1), off the same
            # stdout the primary was read from; a record that can only refuse a comparison.
            "eval_fingerprint": json_line_fingerprint(out) if not to else None}


def run_command_eval(command: list[str], cwd: str, timeout: float, metric: dict,
                     env: Optional[dict] = None, max_output_bytes: int = 64_000,
                     setup: Optional[list] = None, setup_timeout: float = 600.0,
                     setup_cwd: Optional[str] = None, cross_check: Optional[dict] = None,
                     drift_tolerance: float = 1e-6, enforce_drift: bool = False,
                     wrap=None, metrics: Optional[dict] = None,
                     constraints: Optional[list] = None, tracer=None, cancel=None,
                     log_dir: Optional[str] = None,
                     stages: Optional[list] = None,
                     start_stage: Optional[str] = None,
                     stall_timeout: Optional[float] = None,
                     stall_cap: Optional[float] = None,
                     check_fn=None,
                     on_deadline=None,
                     deadline_grace_max_s: Optional[float] = None,
                     subject: Optional[list] = None,
                     subject_glob: Optional[list] = None,
                     stage_key_fn=None,
                     on_stage_event=None,
                     divergence_watch: bool = False,
                     self_metric: Optional[dict] = None) -> RunResult:
    """Run `command` (argv, no shell) in `cwd`, capped + timeout + tree-kill, then read the
    metric.

    `self_metric` (doc 52 row 10a): the reader for the CANDIDATE's own printed number when the
    pipeline ends in a host scorer stage (`HOST_STAGE_KEY`) — applied to the last candidate-side
    stage's stdout and recorded as `RunResult.self_metric`, never selected on. None means the
    primary `metric` reader; it is only ever consulted when a host stage actually ran. If `setup` is given (e.g. a dependency install), it runs FIRST in `setup_cwd`
    (defaults to the repo/workdir root, NOT the eval `cwd` subdir — so a root-level
    requirements file is reachable); a non-zero/timed-out setup short-circuits to a failed
    RunResult (its stderr is the error fed back to the Developer's repair).

    Drift cross-check (Phase 4): when `enforce_drift` and a `cross_check` reader are given,
    the metric is read a SECOND time via that independent (declarative, never `adapter`)
    reader; if it can't corroborate the primary within `drift_tolerance`, the metric is
    discarded (set to None) and `RunResult.drift` records the divergence. This catches a
    metric faked through the eval workdir even when the adapter file itself is frozen.

    `subject` (metric provenance): the operator's workdir-relative declaration of what the metric is
    a claim ABOUT (`EvalSpec.metric["subject"]`). The returned `RunResult.metric_subject` carries the
    artifact's content identity at the score stage's start — the referent a bare `float` does not
    have. `None`/`[]` records nothing here; whether an unbound metric is then a VIOLATION is the
    engine's rung (`Settings.metric_subject`), never this function's, because this is also the
    library entry point tests and a future non-engine caller use.

    `on_stage_event(payload)` is the LIVE STAGE CURSOR — called once with `status="started"` when
    a stage's process is about to run and once with `"finished"` however it leaves, carrying
    `{name, index, total, status}`. Injected for the same layering reason `stage_key_fn` is, and
    contained for the same reason `check_fn` is: it may never fail the eval. It exists because
    `stage_finished` lands only at COMPLETION, so between two stage rows nothing could say which of
    `mine`/`train`/`score` was running — `train_monitor.resolve_stage_log` had to guess it from
    freshest-mtime, and every UI status surface simply called the whole pipeline "training".

    `stage_key_fn(stages, index) -> (key, reason)` is the STAGE-IDENTITY instrument (see
    `runtime/stage_identity.py`). It is INJECTED rather than imported because the import closure the
    key needs lives in `looplab/engine/` and `runtime` imports nothing above `core` — the same shape
    `check_fn` already has. It is asked once per stage, BEFORE the command, and its answer rides on
    the stage row; nothing here branches on it, an exception from it is contained, and `None` leaves
    the rows exactly as they were before it shipped.

    `subject_glob` (`EvalSpec.metric["subject_glob"]`) is the same declaration for a pipeline that
    names its OWN output directory — the shape of the path rather than the path, resolved here
    against the real workdir and bound only when it matches exactly one artifact. Either argument
    alone is a declaration; only both absent is `not_declared`.

    `wrap` (untrusted tier): a `wrap(argv, host_cwd) -> argv` from `make_docker_wrap` that
    runs each command inside a container. The host cwd is still passed to the subprocess (the
    docker CLI ignores it); metric reading stays on host paths via the bind mount.
    Returns the sandbox `RunResult` shape."""
    # Bound both deadlines up front (finite, positive, capped): the docker `_bound` prefix does
    # int(secs), which raises on NaN/inf, and a non-finite deadline never fires (arch-review §4 P1-5).
    timeout = finite_timeout(timeout, 600.0)
    setup_timeout = finite_timeout(setup_timeout, 600.0)
    wd = Path(cwd).resolve()
    wd.mkdir(parents=True, exist_ok=True)
    _w = (lambda argv, hc: wrap(argv, hc)) if wrap else (lambda argv, hc: argv)
    # Live, tail-able logs of the setup + eval subprocesses (e.g. training epochs), so a long
    # eval isn't opaque until it returns. None -> buffered fast path (unchanged).
    def _log(name):
        return str(Path(log_dir) / name) if log_dir else None

    def _sp(name, **attrs):                              # child span when a tracer is wired
        return tracer.span(name, **attrs) if tracer is not None else nullcontext(None)

    # Only a REAL docker wrap gets the in-container `timeout` prefix (a non-docker passthrough
    # wrap, e.g. in tests, must not get a host `timeout` prepended — that is timeout.exe on
    # Windows and would break the command).
    is_docker = bool(getattr(wrap, "_docker", False))

    # GPU-pin reconciliation gate: the engine pins a PARALLEL eval to exactly ONE GPU by setting a
    # single-index CUDA_VISIBLE_DEVICES in `env` (engine/resources.py::_acquire_gpus). When it did, cap any
    # explicit multi-device request in the command down to one device (below) — the subprocess sees
    # only 1 GPU, so `--gpus 2`/`--devices 2`/`--gpus 0,1` would otherwise crash (pytorch-lightning
    # pick_multiple_gpus), including the PROTECTED score command the agent cannot edit. No-op when
    # unpinned (env None, or CVD names multiple devices — a serial run legitimately has the whole box).
    _cvd = (env or {}).get("CUDA_VISIBLE_DEVICES")
    _pinned_one_gpu = bool(_cvd) and "," not in str(_cvd)

    def _bound(argv, secs):
        # Reconcile multi-GPU flags FIRST (before the docker wrap, so docker's own `--gpus` is
        # untouched), then apply the docker `timeout` prefix. Under the docker wrap, self-limit the
        # container with coreutils `timeout` so a runaway exits from INSIDE (+ --rm cleanup) even if
        # the host kills the `docker run` client — killing the CLI does not stop the daemon-owned
        # container.
        argv = cap_gpu_flags(list(argv)) if _pinned_one_gpu else list(argv)
        return (["timeout", "-k", "5", str(max(1, int(secs)))] + argv) if is_docker else argv

    grace = 15.0 if is_docker else 0.0
    # A Docker wrap creates a fresh `docker run --rm` for every call below, so setup and eval do NOT
    # share a container: what makes the setup-installed packages reach the eval is the shared
    # `PYTHONUSERBASE` under the /work bind that `make_docker_wrap` exports (see _DOCKER_DEPS_DIR).
    if setup:
        swd = Path(setup_cwd).resolve() if setup_cwd else wd
        swd.mkdir(parents=True, exist_ok=True)
        with _sp("setup", sandboxed=bool(wrap)):
            rc, out, err, to = run_argv(_w(_bound(setup, setup_timeout), str(swd)), swd,
                                         setup_timeout + grace, env, max_output_bytes, cancel,
                                         log_path=_log("setup.log"))
        to = _timed_out(to, rc, is_docker)
        if rc != 0 or to:
            # `setup_failed` is the AUTHENTICATED half and the prefix below is the readable half.
            # This branch is the only place in the tree that knows a SETUP command failed, and until
            # 2026-08-20 it published that knowledge only as twelve characters of stderr, which the
            # classifier then parsed back out — see `RunResult.setup_failed` and
            # `engine/failure_diagnosis.py` for the rule and for what the round trip cost.
            return RunResult(exit_code=rc, stdout=out, stderr="setup failed:\n" + err,
                             metric=None, timed_out=to, setup_failed=True)
    # Freshness gate (§6.3): the eval's OWN work starts now (after setup, which installs deps, not
    # results). Every FILE-based metric/constraint reader below must find a source file written at/after
    # this instant — a stale artifact left by a prior attempt in a reused workdir is rejected, so a
    # command that produced no new output can't promote an old metric. Captured before the child so its
    # writes are strictly newer. stdout readers are inherently this-run and unaffected.
    _eval_started = time.time()
    _ex = _EvalExec(wd=wd, env=env, cancel=cancel, max_output_bytes=max_output_bytes, grace=grace,
                    is_docker=is_docker, wrap=wrap, stall_timeout=stall_timeout,
                    stall_cap=stall_cap, bound=_bound, wrap_argv=_w, log=_log, span=_sp,
                    on_deadline=on_deadline, deadline_grace_max_s=deadline_grace_max_s,
                    divergence_watch=bool(divergence_watch), on_stage_event=on_stage_event)
    # ONE object carries what either path produced into the metric read below, so the tail can never
    # read a name the branch that ran happened not to bind (doc 25 RA-02).
    _run = (_run_stages(stages, _ex, timeout=timeout, start_stage=start_stage, metric=metric,
                        eval_started=_eval_started, check_fn=check_fn, subject=subject,
                        stage_key_fn=stage_key_fn,
                        subject_glob=subject_glob)
            if stages else _run_single(command, _ex, timeout=timeout))
    if _run.early is not None:
        # THE DECLARED REASON TRAVELS ON EVERY EXIT, not only the all-stages-passed tail below.
        # `declared_failure_reason` was read once, there, so the STAGED path never carried it — and
        # the staged path is what `_resolve_stages` builds for every repo task and what
        # `benchmarks/algotune/make_task.py` emits. The AlgoTune bridge prints
        # `{"looplab_failure_reason": "rules_violation"}` and exits 2; `_run_stages` returned at the
        # failed stage with the field unset, `engine/triage.py::_failure_reason` fell through to
        # `exit_code != 0` and answered `crash`, which is in `REPAIRABLE_REASONS` — so the engine
        # paid a triage judge plus `inline_repair_attempts` Developer repairs, on every node, trying
        # to fix a candidate the arena had refused before it was imported, and told the next
        # proposer a lie about why. Driven: the same bridge through the single-command path answered
        # `rules_violation`; through a one-stage manifest it answered `crash`.
        #
        # Set here rather than at the seven `run.early = RunResult(` sites: one funnel every exit
        # passes through cannot be the one an eighth site forgets. Never OVERWRITTEN — a producer
        # that already stated a reason keeps it.
        # …AND ONLY FROM A STAGE THAT RAN. `_EvalRun.out_is_this_stage` says whether `stdout` is the
        # FAILING stage's own words or the last passing stage's; three early returns fire before the
        # command does. Deriving from the wrong one is not a missing reason but a WRONG one, and a
        # wrong one is worse: `triage._failure_reason` reads `declared_reason` above the exit code
        # and above the stage row, so a `rules_violation` declared by a stage that PASSED turned a
        # repairable `needs_failed` into a non-repairable terminal (driven).
        if _run.out_is_this_stage:
            _run.early.declared_reason = declared_failure_reason(_run.early.stdout)
        return _with_process_ownership(_run.early, _run.process_ownership)
    # THE SUBJECT BINDING for the single-command path, and the backstop for a staged one that never
    # reached its final stage. The staged path binds at the SCORE stage's start (see `_run_stages`),
    # which is the reading that makes the record a claim about the number; a single command is BOTH
    # the producer and the scorer, so there is no earlier instant to bind at and "as it stands at the
    # metric read" is the only honest one. `attempt_freshness_floor` either way: an artifact that
    # predates this attempt cannot be what this attempt's number is about — unless this attempt is a
    # stage-scoped re-run, where the earlier attempt's artifact IS the subject by construction. A
    # single command reuses nothing (no stages), so that floor is `_eval_started`, unchanged.
    if (subject or subject_glob) and _run.metric_subject is None:
        _run.metric_subject = bind_metric_subject(
            subject, str(wd), since=attempt_freshness_floor(_eval_started, stages, start_stage),
            stages=stages, stage="", subject_glob=subject_glob)
    rc, out, err, to, _sig = _run.rc, _run.out, _run.err, _run.timed_out, _run.signals
    stage_results = _run.stage_results
    with _sp("read_metric", kind=metric.get("kind", "stdout_json")):
        m = (read_metric(out, str(wd), metric, wrap=wrap, since=_eval_started, env=env)
             if not to else None)
    # F13 stage-reuse: on a stage-scoped re-run (`start_stage`), the earlier stages are DELIBERATELY
    # reused — their on-disk artifacts keep their prior-eval mtime — so a constraint / extra / cross-check
    # reader that points at a reused stage's file is legitimately "old" and the `_eval_started` gate would
    # falsely reject it (a spurious violation → the node is wrongly excluded from best). Relax those
    # secondary readers to no freshness gate in that mode. The PRIMARY metric stays strict: it comes from
    # the final (re-RUN) stage, so it MUST be freshly produced — a no-op stage can't promote an old value.
    # Pinned in BOTH directions (relaxed under start_stage, strict without it) by
    # tests/test_command_eval.py::
    # test_a_reused_stages_artifact_still_feeds_the_secondary_readers_but_only_under_start_stage.
    #
    # THE SAME derivation the SUBJECT binding uses (`attempt_freshness_floor`), not a second spelling
    # of it: this relaxation and the subject's freshness rule are one question — "what counts as
    # produced by THIS attempt" — and while they were derived 300 lines apart they answered it
    # differently, so a reuse the engine itself chose kept its constraint readers and lost its
    # metric's referent. Deriving it here also fixed a real hole in this line's own rule: a
    # `start_stage` naming no stage in the list reuses NOTHING, and the old truthiness test dropped
    # the gate anyway.
    _reader_since = attempt_freshness_floor(_eval_started, stages, start_stage)
    # THE GATE-READER TRUST RULE, RE-ASKED HERE — and it FAILS THE NODE rather than raising.
    #
    # `EvalSpec` refuses an `adapter` in all three gate slots at submit (`_GATE_READER_SLOTS`), so on
    # any spec authored through a submit surface this is unreachable. What still reaches it is a
    # `task.snapshot.json` recorded before that refusal existed — `_grandfathered` deliberately keeps
    # such a run resumable — and a library caller building the dict directly, since
    # `run_command_eval(metrics=...)` is public.
    #
    # It used to `raise`, from inside the eval worker, AFTER the evaluation had already run. A plain
    # `ValueError` is not the `GpuPinUnenforceable` the dispatcher terminalizes, so per that
    # handler's own comment it escaped "with no node terminal", cancelled "every in-flight sibling
    # eval in the batch" and re-crashed "deterministically on every resume". Returning is the trade
    # this tree has already made for exactly this class: `_readers_usable`' docstring records that
    # `host_score`'s reader "used to RAISE there, which killed the run outright with no terminal
    # event for the node, so the check had to move somewhere it can refuse instead of crash".
    #
    # So the NODE fails with no metric and the RUN survives to report it. If the spec is broken every
    # node fails the same way and the run finishes with no best node, which is loud, bounded, and
    # recoverable — unlike a run that dies without a terminal and dies again on resume.
    bad_gate = _gate_reader_refusal(metrics, constraints, cross_check if enforce_drift else None)
    if bad_gate is not None:
        # CARRIES WHAT THE PIPELINE ACTUALLY DID. The refusal is about the SPEC, not about the run:
        # a full `mine -> train -> score` may have taken hours to get here, and returning a bare
        # 5-field result folded no `stage_finished` rows at all — so the eval-pipeline strip drew
        # nothing, `_safe_reuse_start` saw no completed stage and made the retry re-run from stage 0,
        # the watchdog signals were lost, and the `metric_subject` bound at the score stage was
        # discarded. Every one of these is already in scope; the normal return below carries them.
        #
        # `gate_readers_refused` is the out-of-band half: see `RunResult.gate_readers_refused` for
        # why salvage must not paper over gates that were never evaluated.
        return _with_process_ownership(RunResult(
            exit_code=rc, stdout=out, stderr=(err or "") + "\n" + bad_gate,
            metric=None, timed_out=to, gate_readers_refused=True,
            trials=(json_line_trials(out) if not to else None),
            stages=stage_results, stalled=_salvageable_stall(_sig),
            diverged=bool(_sig.get("diverged")), metric_subject=_run.metric_subject),
            _run.process_ownership)
    _fields = captured_result_fields(
        out, str(wd), metric, m, timed_out=to, metrics=metrics, constraints=constraints,
        cross_check=cross_check, enforce_drift=enforce_drift, drift_tolerance=drift_tolerance,
        wrap=wrap, since=_reader_since, env=env)
    # THE CANDIDATE'S OWN NUMBER, beside the host's (doc 52 row 10a). Read with the TASK's reader off
    # the last candidate-side stage's stdout, only when a host scorer actually ran — `out` is the
    # host stage's stdout, so the primary read above cannot see the self-report, and a reader that
    # is not the candidate's must not be pointed at what the candidate printed. Absent, not zero,
    # when the candidate printed nothing readable: silence is not an over-report.
    _self_m = None
    if _run.host_receipt is not None and _run.self_out and not to:
        with _sp("read_self_metric", kind=(self_metric or metric).get("kind", "stdout_json")):
            _self_m = read_metric(_run.self_out, str(wd), self_metric or metric, wrap=wrap,
                                  since=_eval_started, env=env)
    return _with_process_ownership(RunResult(
        exit_code=rc, stdout=out, stderr=err, timed_out=to, **_fields,
        stages=stage_results, stalled=_salvageable_stall(_sig),
        diverged=bool(_sig.get("diverged")), metric_subject=_run.metric_subject,
        self_metric=_self_m, host_scorer=_run.host_receipt,
        declared_reason=declared_failure_reason(out)), _run.process_ownership)


# PUBLIC ALIASES for the three helpers `engine/metric_salvage.py` needs. They were reached as
# `command_eval._violations` / `._drift` / `._artifacts_written_elsewhere` from another package,
# which put a cross-package contract on names whose leading underscore says there is none: a rename
# or signature change here — exactly what a refactor is free to do to a private helper — breaks the
# salvage gate, and because `salvage_gates` is wrapped in `except Exception`, the breakage degrades
# to "constraint reader raised" / "no drift" rather than a red test. A salvaged metric would then be
# admitted under `select` with the operator's hard bounds silently unevaluated.
#
# Aliases rather than renames: the private spellings have many in-module call sites and appear in
# comments across the tree, and this file's own callers are not the ones at risk.
#
# FORWARDERS, not `name = _private`. A by-value binding snapshots the function at import, so the
# public and private spellings become two independently patchable objects: a
# `monkeypatch.setattr(command_eval, "_violations", …)` — the spelling every in-module comment and
# `tests/test_stage_artifact_near_miss.py` use for this family — would be honoured by
# `run_command_eval` and INVISIBLE to `metric_salvage.salvage_gates`, which reaches the public name.
# And because `salvage_gates` is wrapped in `except Exception`, the divergence has no symptom: the
# test passes while proving nothing about the path that decides whether a salvaged metric competes
# for champion under `metric_salvage="select"`. One object, one seam.
def constraint_violations(*args, **kwargs):
    """Public spelling of `_violations` — see the block above for why it forwards."""
    return _violations(*args, **kwargs)


def metric_drift_exceeds(*args, **kwargs):
    """Public spelling of `_drift` — see the block above for why it forwards."""
    return _drift(*args, **kwargs)


def artifacts_written_elsewhere(*args, **kwargs):
    """Public spelling of `_artifacts_written_elsewhere` — see the block above."""
    return _artifacts_written_elsewhere(*args, **kwargs)
