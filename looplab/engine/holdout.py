"""Host-side grading + D1 holdout-gated promotion for the engine (extracted from
orchestrator.py): the B1+ out-of-process grade applied to every eval's predictions file, the
per-partition scoring split, the deterministic holdout partition builder, and the end-of-run
holdout phase that re-scores the val-top-k on the reserved unseen rows.

`HoldoutGrader` wraps the engine instance (`self._e`) rather than owning copies of its state:
the method bodies are verbatim moves from the Engine, reading the engine's knobs/store/grader
through `self._e` and calling sibling cluster methods through the Engine's thin delegators
(so a test monkeypatching e.g. `engine._host_score_split` still intercepts every internal
call). The holdout-owned MUTABLE state (`_holdout_idx`, `_holdout_fraction`, `_holdout_select`,
`_holdout_top_k`) deliberately stays on the Engine: `__init__` and `run()`'s resume block
assign it directly (and tests read `eng._holdout_idx`), so plain attributes are lower churn
than lessons-style property indirection.

Layering: this module must not import the orchestrator (TYPE_CHECKING only) and never imports
serve — it touches only engine.triage, events, core, runtime/adapters (lazily) and stdlib."""
from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import anyio

from looplab.core.atomicio import atomic_write_text
from looplab.core.errors import ConfigRefusal
from looplab.core.models import RunState
from looplab.engine.triage import _holdout_indices
from looplab.events.types import EV_HOLDOUT_EVALUATED

if TYPE_CHECKING:  # engine type hint only — no runtime import of the orchestrator
    from looplab.engine.orchestrator import Engine


def _candidate_output(workdir, name: str, default: str) -> Optional[Path]:
    """Resolve a CANDIDATE-WRITTEN output file inside `workdir`, or None if it can't be trusted.

    This is a host confused-deputy boundary: the file is named by the task config but WRITTEN by
    untrusted candidate code, and both `Path.resolve()` and `Path.is_file()` follow symlinks. Without
    this guard a candidate could plant `submission.csv -> <data_dir>/prepared/private/test.csv` and
    have the HOST grader read the answer key as the submission — defeating the whole point of
    out-of-process grading ("there is no answer key to read or self-report", see mlebench.py's
    `host_grading`), or point the generic reader at arbitrary host JSON outside the workdir.

    Refuses: an absolute or `..`-bearing configured name, a symlinked final component, a non-regular
    file, and anything whose RESOLVED path escapes this exact attempt workdir (which also covers a
    symlinked intermediate directory, since `resolve()` follows the whole chain before we compare).
    """
    rel = Path(str(name or default))
    if rel.is_absolute() or ".." in rel.parts:
        return None
    try:
        workspace = Path(workdir)
        if workspace.is_symlink():
            return None
        wd = workspace.resolve(strict=True)
        raw = wd / rel
        if raw.is_symlink():
            return None
        resolved = raw.resolve(strict=True)
        if not resolved.is_relative_to(wd) or not resolved.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved


def run_external_score(*, stage, split_mode, argv, cwd, timeout, read_scores,
                       env=None, allow=(), guard=None, disclosure=None, launch_options=None,
                       engine_env=None):
    """Run a trusted external score command with explicit split provenance.

    A final scorer receives the disclosed bytes on stdin. The vault, credentials, and
    plaintext paths are not passed to the command. The caller owns the score policy and
    must use the same vault for every request against that sealed split.
    """
    import os
    import sys
    import tempfile

    from looplab.core.envsafe import validate_env_map
    from looplab.core.lockbox import LockboxAccessDenied, external_split_evidence
    from looplab.runtime import landlock, read_fence
    from looplab.runtime.sandbox import require_hermetic_fence, run_argv

    evidence = external_split_evidence(split_mode)
    trusted_engine_env = {
        key: str(value) for key, value in dict(engine_env or {}).items()
        if isinstance(key, str) and (key == "CUDA_VISIBLE_DEVICES" or key.startswith("LOOPLAB_GROUP_"))
    }
    if stage != "score":
        raise LockboxAccessDenied("stage_forbidden", "external split access requires a score stage")
    if split_mode == "exploratory_reusable":
        if guard is not None or disclosure is not None:
            raise LockboxAccessDenied("sealed_split_requires_final", "sealed split requires final mode")
        child_env = {**dict(env or {}), **trusted_engine_env}
        rc, out, _err, timed_out = run_argv(
            argv, cwd, timeout, child_env, inherit_env=False, **dict(launch_options or {}))
        return {**evidence, "metrics": read_scores(out) if rc == 0 and not timed_out else None}
    if guard is None or disclosure is None:
        raise LockboxAccessDenied("guard_required", "external final score requires a disclosure guard")

    if disclosure.get("operator_override") is not None:
        raise LockboxAccessDenied("override_forbidden", "external final score is strictly one-shot")
    declared, refusal = validate_env_map("external scorer env", {} if env is None else env)
    if refusal or any(key.startswith(("LD_", "DYLD_", "PYTHON"))
                      or key in {"GCONV_PATH", "GLIBC_TUNABLES"} for key in declared):
        raise LockboxAccessDenied("environment_forbidden", "unsafe external scorer environment")
    child_env = {"PATH": os.defpath, "CUDA_VISIBLE_DEVICES": "", **declared,
                 **trusted_engine_env}
    try:
        child_env[landlock.LANDLOCK_ENV] = read_fence.external_score_allowlist(
            guard.vault_dir, cwd, allow)
        receipt = {}
        rc, _, _, timed_out = run_argv(
            [sys.executable, "-I", "-S", "-c", "pass"], cwd, min(float(timeout), 10),
            child_env, launch_receipt=receipt, hermetic=True, inherit_env=False,
        )
        require_hermetic_fence(receipt.get("isolation_tier"))
        if rc != 0 or timed_out:
            raise ValueError("kernel fence preflight failed")
    except (ConfigRefusal, landlock.LandlockUnavailable, TypeError, ValueError, OSError) as exc:
        raise LockboxAccessDenied("isolation_unavailable", "external final score needs a kernel fence") from exc

    def score_bytes(plaintext):
        with tempfile.TemporaryFile() as sealed_input:
            sealed_input.write(plaintext)
            sealed_input.seek(0)
            options = dict(launch_options or {})
            receipt = options.setdefault("launch_receipt", {})
            rc, out, _err, timed_out = run_argv(
                argv, cwd, timeout, child_env, stdin=sealed_input,
                hermetic=True, inherit_env=False, **options,
            )
        require_hermetic_fence(receipt.get("isolation_tier"))
        if rc != 0 or timed_out:
            raise RuntimeError("external final scorer failed")
        metrics = read_scores(out)
        if not isinstance(metrics, dict):
            raise RuntimeError("external final scorer returned no valid metrics")
        return metrics

    outcome = guard.disclose_and_score_once(
        **disclosure, scorer_fn=score_bytes, split_mode=split_mode,
    )
    return {**outcome, **external_split_evidence(split_mode, receipt=outcome)}


class HoldoutGrader:
    """The engine's host-grading + holdout cluster. See the module docstring for the
    `self._e` (engine handle) convention."""

    def __init__(self, engine: "Engine") -> None:
        self._e = engine

    def graded_output_name(self) -> Optional[str]:
        """The filename the candidate must write for out-of-process grading (the file
        `_apply_host_grade` scores), or None when grading is in-workdir. Single source of truth
        for the host-grader output name so the host-grading audit event and the critic's
        submission-output check resolve it identically and can't drift."""
        hg = self._e._host_grader
        if not hg:
            return None
        # Mirror `_apply_host_grade` EXACTLY so the name can't drift: real MLE-bench scores the
        # `submission` file; every other host grader scores the `predictions` file.
        if hg.get("kind") == "mlebench":
            return hg.get("submission", "submission.csv")
        return hg.get("predictions", "predictions.json")

    def apply_host_grade(self, res, workdir):
        """B1+ out-of-process grading: read the candidate's predictions file from its workdir and score
        it on the HOST against the held-out labels (held in engine memory, never on the candidate FS).
        Overrides `res.metric`; missing/malformed predictions -> no metric (the node fails, so a
        candidate that doesn't actually produce predictions can't pass)."""
        import json as _json
        from looplab.runtime.command_eval import host_score
        g = self._e._host_grader
        # Real MLE-bench: the candidate writes submission.csv; mle-bench's REAL grader scores it
        # out-of-process against private/test.csv answers (in the mle-bench data dir, never copied
        # into the candidate workdir). The official score replaces any self-report. The medal /
        # above-median report is written to `mlebench_report.json` and read from there by the trust
        # panel and the final report — NOT to `res.extra_metrics`, which is a typed dict[str, float]
        # and feeds the node's Pareto objectives (see the branch's own note below). This comment used
        # to say extra_metrics, sending anyone looking for medal data to the wrong place.
        if g.get("kind") == "mlebench":
            from looplab.adapters.mlebench_grade import (grade_in_subprocess,
                                                         grade_search_split_in_subprocess)
            # Resolve so the grader subprocess (run from the repo root) reads the submission from the
            # node workdir regardless of whether run_dir was relative — but through the confused-deputy
            # guard, so a candidate-planted symlink can't aim the HOST grader at the private answer CSV.
            sub = _candidate_output(workdir, g.get("submission", ""), "submission.csv")
            answers = getattr(self._e, "_search_answers", None)
            if self._e._holdout_idx and answers:
                # THE SEARCH PROTOCOL (doc 52 §5.1 row 3; AIRA₂'s D_search). The number the search
                # sees is the HIDDEN slice's score under the competition's own grader; the private
                # answers are not consulted, no medal report is written, and `holdout_phase` grades
                # the search champion ONCE at finish. Until 2026-09-06 this branch graded every node
                # on the private answers, so the champion was a max over N private draws.
                res.metric = (grade_search_split_in_subprocess(
                    g["competition"], sub, answers, self._e._search_hidden_ids, g.get("data_dir"),
                    timeout=float(g.get("timeout", 300.0))) if sub is not None else None)
                return res
            # LEGACY PROTOCOL — `holdout_fraction=0`, recorded as `host_grading.protocol =
            # "private_per_node"`: every node graded on the private answers. Explicit, never a
            # silent fallback (an undecidable split REFUSES the run instead; see
            # `apply_search_split`).
            metric, report = (None, None)
            if sub is not None:
                metric, report = grade_in_subprocess(
                    g["competition"], sub, g.get("data_dir"),
                    timeout=float(g.get("timeout", 300.0)))
            res.metric = metric
            # The official medal/above-median report is a STRUCTURED dict, not a scalar — it must NOT
            # go into extra_metrics (typed dict[str, float]; the UI treats each value as a numeric
            # Pareto objective). Persist it as a per-node artifact instead: files-as-truth, inspectable.
            if report is not None:
                try:
                    # Through a rename: the workdir is the candidate's, and a `write_text` through a
                    # planted `mlebench_report.json -> ../../events.jsonl` truncated the run's event
                    # log (critic 2026-09-26, driven).
                    atomic_write_text(Path(workdir) / "mlebench_report.json", _json.dumps(report))
                except OSError:
                    pass
            return res
        # Same confused-deputy boundary as the MLE branch above: without the guard a candidate can
        # symlink this at host JSON outside the workdir. (The separate FRESHNESS gap — a clean no-op
        # repair promoting predictions left by an abandoned attempt — needs a per-attempt eval-start
        # fence and is not addressed here.)
        preds_path = _candidate_output(workdir, g.get("predictions", ""), "predictions.json")
        m = None
        if preds_path is not None:
            from looplab.runtime.command_eval import read_candidate_file
            from looplab.runtime.sandbox import _to_float
            try:
                _preds_text = read_candidate_file(preds_path)   # size-bounded: candidate bytes
                if _preds_text is None:
                    raise ValueError("predictions unreadable or over the candidate-file ceiling")
                preds = _json.loads(_preds_text)
                # D1 holdout: when a holdout partition is reserved, the SEARCH signal is the score
                # on the complement rows only — the holdout rows are scored exactly once, at
                # finish, for the val-top-k (see _holdout_phase). No partition => legacy full score.
                if self._e._holdout_idx:
                    m = self._e._host_score_split(preds, g, holdout=False)
                else:
                    # .get (not g["labels"]): a host_grader() dict missing labels yields metric None
                    # (node fails) rather than an uncaught KeyError that would crash the eval worker.
                    # _to_float: a non-finite (NaN/Inf) host score reads as None so an untrusted candidate
                    # can't self-elect champion via a crafted prediction (mirrors command_eval/sweep paths).
                    m = _to_float(host_score(g.get("scorer", "rmse"), preds, g.get("labels"), key=g.get("key")))
            except (ValueError, OSError, RecursionError):
                # RecursionError too: `json.loads` of CANDIDATE predictions nested past ~1,000 levels
                # raised it out of the eval (critic 2026-09-26, driven: engine_error, run paused).
                m = None
        res.metric = m
        return res

    def host_score_split(self, preds, g: dict, *, holdout: bool) -> Optional[float]:
        """D1: score predictions on ONE side of the holdout partition — the search side
        (complement) for every regular/confirm eval, the holdout side once at finish. Length
        mismatch or an empty side yields None (the node fails / gets no holdout metric), the
        same contract as host_score itself."""
        from looplab.runtime.command_eval import _LABEL_KEYS, _PRED_KEYS, _as_list, host_score
        from looplab.runtime.sandbox import _to_float
        yp = _as_list(preds, g.get("key"), _PRED_KEYS)
        yt = _as_list(g.get("labels"), g.get("key"), _LABEL_KEYS)
        if not isinstance(yp, list) or not isinstance(yt, list) or len(yp) != len(yt):
            return None
        keep = (lambda i: i in self._e._holdout_idx) if holdout else \
               (lambda i: i not in self._e._holdout_idx)
        yp2 = [v for i, v in enumerate(yp) if keep(i)]
        yt2 = [v for i, v in enumerate(yt) if keep(i)]
        if not yt2:
            return None
        return _to_float(host_score(g.get("scorer", "rmse"), yp2, yt2))

    def _public_assets(self) -> dict:
        """The assets as the task handed them over — never the carved ones, or a re-carve on re-entry
        would draw over a shrunken train file and name different rows than the launch did."""
        public = getattr(self._e, "_assets_public", None)
        return public if public is not None else (self._e._assets or {})

    def build_holdout_idx(self, fraction: float, epoch: int = 0) -> frozenset:
        """D1: the reserved holdout partition for a given fraction (+ the split salt, P0-2 —
        `RunState.split_salt`, doc 68 68.3c: the disclosures consumed, or the search epoch on a log
        older than that rule), or empty
        when holdout doesn't apply (no host grader, non-list labels, or fraction<=0).

        For real MLE-bench the partition is the SEARCH SPLIT over the public train rows (doc 52
        §5.1 row 3): until 2026-09-06 this returned empty for the kind, which is exactly how the
        search came to hill-climb the private grade."""
        if self._e._host_grader is None or float(fraction) <= 0:
            return frozenset()
        if self._e._host_grader.get("kind") == "mlebench":
            from looplab.adapters import mlebench_split
            n = mlebench_split.train_row_count(self._public_assets())
            return _holdout_indices(n, float(fraction), epoch) if n >= 2 else frozenset()
        from looplab.runtime.command_eval import _LABEL_KEYS, _as_list
        yt = _as_list(self._e._host_grader.get("labels"), self._e._host_grader.get("key"), _LABEL_KEYS)
        if isinstance(yt, list) and len(yt) >= 2:
            return _holdout_indices(len(yt), float(fraction), epoch)
        return frozenset()

    def apply_search_split(self, *, refuse: bool = True) -> None:
        """Carve the pinned partition out of the PUBLIC assets for a real MLE-bench run: what every
        node is materialized from becomes the carved files, and the engine keeps the hidden slice's
        answers (`_search_answers`) and ids (`_search_hidden_ids`) in memory. Called wherever
        `_holdout_idx` is (re)built — `Engine.__init__`, the in-process epoch rebuild, `_reentry_repin`
        — so a reopened run re-carves the epoch's own split from the original files.

        A slice that cannot be carved in the private format is a `ConfigRefusal` at run start, naming
        the two ways out; it is never a silent fall-through to grading on the private answers, because
        that is the defect this exists to end and the log must be able to tell the protocols apart."""
        e = self._e
        g = e._host_grader
        if not g or g.get("kind") != "mlebench":
            return
        if getattr(e, "_assets_public", None) is None:
            e._assets_public = dict(e._assets or {})
        public = e._assets_public
        if not e._holdout_idx:
            # AN EMPTY PARTITION WITH A FRACTION DECLARED IS UNDECIDABLE, NOT "LEGACY". This branch
            # is the legitimate `holdout_fraction=0` protocol and it was ALSO the silent fall-through
            # the docstring above says never happens: `carve()` — and therefore `SplitUndecidable`
            # and the refusal below it — is only reached once `_holdout_idx` is non-empty, and
            # `build_holdout_idx` answers `frozenset()` for the mlebench kind whenever
            # `train_row_count` cannot read a train CSV (an image competition's `train/` directory, a
            # parquet, any layout `_asset_named` does not match) or the file will not parse. So a
            # real competition launched with `holdout_fraction=0.1` graded EVERY node on the private
            # answers — the champion is again a max over N private draws, which is the exact defect
            # this module exists to end — while recording `protocol = private_per_node` beside a
            # snapshot saying 0.1, and no operator-facing refusal anywhere.
            #
            # `_holdout_indices` reserves `k = max(1, ...)` rows whenever `fraction > 0` and
            # `n >= 2`, so with a fraction declared an empty partition means exactly "n < 2": the
            # rows could not be counted. Same refusal and the same two ways out as the carve below,
            # because it is the same question one step earlier.
            # `refuse=False` DEFERS the decision, and invariant #6 is why. `Engine.__init__` builds
            # the split from the LIVE `holdout_fraction`, and `_reentry_repin` then overwrites it
            # with the value `run_started` recorded — the log wins, so that pre-pin construction is
            # not the moment to refuse a run. Driven: a competition whose train is not a readable
            # CSV, launched once with the explicit legacy protocol (`run_started
            # {holdout_fraction: 0.0}`) and resumed in an environment whose live setting is the
            # 0.25 default, was refused at `__init__` before the pin could restore 0.0 — a
            # permanently unresumable run, told to set the very value its own log already carries.
            # `_reentry_repin` re-applies the split against the PINNED fraction and refuses there,
            # which is correct for a resume AND for a fresh run (whose `run_started` is appended by
            # `_setup_phase` a few lines earlier, so the re-pin sees the live value as the pinned
            # one). The epoch rebuild keeps the default: by then the fraction is already pinned.
            # Read BARE, like `_host_grader`/`_assets`/`_holdout_idx` above and the message below:
            # the `getattr(..., 0.0)` it replaced let a double lacking the fraction skip a refusal a
            # real Engine (0.25) makes (review 2026-09-22, ENG1-03).
            if refuse and float(e._holdout_fraction or 0.0) > 0:
                raise ConfigRefusal(
                    f"MLE-bench competition {g.get('competition')!r}: `holdout_fraction=" 
                    f"{float(e._holdout_fraction):g}` was declared but the search split cannot be "
                    "drawn — the public train rows could not be counted, so the layout does not "
                    "decide the split. The search may not be scored on the private answers (doc 52 "
                    "row 3), so either set holdout_fraction=0 to run the explicit legacy protocol — "
                    "every node graded on the private answers, recorded as `host_grading.protocol = "
                    "private_per_node` — or run a competition whose train/test/sample_submission "
                    "layout decides the answers' format.")
            e._assets = dict(public)
            e._search_answers = None
            e._search_hidden_ids = frozenset()
            return
        from looplab.adapters import mlebench_split
        try:
            carved = mlebench_split.carve(public, e._holdout_idx)
        except mlebench_split.SplitUndecidable as exc:
            if not refuse:
                # Deferred for the same invariant-6 reason as the sibling refusal above: this may be
                # the pre-pin construction, and the fraction the log recorded is what decides.
                # Leaving the split UNCARVED here is safe — the re-pin re-enters and either carves
                # or refuses against the pinned value, and nothing dispatches in between.
                e._assets = dict(public)
                e._search_answers = None
                e._search_hidden_ids = frozenset()
                return
            raise ConfigRefusal(
                f"MLE-bench competition {g.get('competition')!r}: the search split cannot be carved "
                f"from the public files ({exc}). The search may not be scored on the private answers "
                "(doc 52 row 3), so either set holdout_fraction=0 to run the explicit legacy "
                "protocol — every node graded on the private answers, recorded as "
                "`host_grading.protocol = private_per_node` — or run a competition whose "
                "train/test/sample_submission layout decides the answers' format.") from exc
        e._assets = carved.assets
        e._search_answers = carved.answers_csv
        e._search_hidden_ids = frozenset(carved.hidden_ids)

    def holdout_topk(self, state: RunState) -> list[int]:
        """The val-leaders that get a holdout evaluation: top-k feasible by the robust search
        metric (confirmed mean when the confirm phase ran, else the single metric). EXCLUDES
        trust-gate-flagged nodes under gate/block — exactly as fold's holdout pick does — so a
        flagged node can't consume a holdout slot the legitimate runner-up needs (else, under
        `gate`, the winner is flagged, fold drops it from the holdout pool, and no clean node ever
        received a holdout eval → the discipline silently no-ops)."""
        from looplab.core.fitness import SearchFitness
        from looplab.events.replay import promotion_eligible_nodes
        # Same ranked-scalar key as the fold's mean pick — `promotion_key` owns the `(robust_metric, id)`
        # tuple (plus the R1-c verifier tie-break slot when `select_verifier` is on) so this holdout-slot
        # ranking can't drift from `_select_best`. Crucially, with the verifier tie-break on, a
        # robust_metric-tied but verifier-PREFERRED leader must not be denied a holdout slot (else the
        # holdout override would pick a winner from a pool that excluded the sound node — the very node the
        # mean pick chose). Byte-identical to `selection_key` when the flag is off. The pool base
        # (feasible_nodes + flagged) is a different-but-agreeing spelling of the same eligibility.
        from looplab.events.replay_selection import simpler_slots, simpler_tie
        fit = SearchFitness(state.direction, verifier_tiebreak=state.select_verifier_tiebreak)
        pool = fit.rank_promotion(promotion_eligible_nodes(state))
        hs = self.holdout_scorer()
        is_sealed_lockbox = isinstance(hs, dict) and isinstance(hs.get("lockbox"), dict)
        if (self._e._host_grader is not None and self._e._host_grader.get("kind") == "mlebench") or is_sealed_lockbox:
            # ONE private grade / ONE sealed lockbox disclosure, by protocol: the search champion
            # alone. Grading the top-k and letting `holdout_select` pick among them is the
            # test-selection the split / one-shot lockbox exists to end. The champion is the node
            # the selector would crown — "on a tie, simpler" (doc 67 67.5) included, or a
            # simplification that holds the tie is never graded and can never win.
            return [simpler_tie(state, pool[0], pool).id] if pool else []
        # "On a tie, simpler" gets an EXTRA slot, never a better node's (`simpler_slots`).
        return [n.id for n in simpler_slots(state, pool, self._e._holdout_top_k)]

    def holdout_scorer(self) -> Optional[dict]:
        """The task's WITHHELD scorer (`adapters/repo_task.py::HoldoutScorerSpec`), or None.

        Read off `self._e._eval_spec` at use time rather than copied onto the Engine at
        construction: the eval spec is itself replaced when an onboarding proposal is ratified
        (`_adopt_proposed_spec`), and a copy taken in `__init__` would be the pre-ratification
        one — a withheld scorer that silently never runs, which is the failure mode this whole
        slice exists to end. A declaration with no `command` is no declaration.
        """
        spec = getattr(self._e, "_eval_spec", None)
        hs = spec.get("holdout_scorer") if isinstance(spec, dict) else None
        return hs if isinstance(hs, dict) and hs.get("command") else None

    def holdout_pending(self, state: RunState) -> bool:
        # TWO SOURCES OF AN UNSEEN NUMBER, and they are alternatives rather than layers: the engine's
        # own reserved partition (a host-graded task, where the engine holds the labels) or the
        # operator's withheld scorer (a repo task, where the operator holds the split and the engine
        # holds nothing). The grader wins when both are present — it is the one the engine can
        # account for row by row — and `holdout_phase` branches the same way for the same reason.
        if not ((self._e._holdout_idx and self._e._host_grader is not None)
                or self.holdout_scorer() is not None):
            return False
        # NONE UNDER A RETARGETED OBJECTIVE (doc 68 68.2): both sources score the TASK's own metric,
        # so their number would rank leaders chosen on another scale — the fold ignores such a row
        # (`events/replay.py::_on_holdout_evaluated`), and without this the phase would re-run forever.
        if state.objective_key is not None:
            return False
        return any(nid not in state.holdout_evaluated_ids for nid in self._e._holdout_topk(state))

    async def holdout_phase(self, state: RunState) -> None:
        """D1 holdout-gated promotion: re-score the val-top-k's EXISTING predictions on the
        reserved holdout partition (no re-training — free), emit `holdout_evaluated` per node.
        The fold then (a) surfaces the val-holdout generalization gap in the Trust panel and
        (b) under holdout_select picks the champion by the unseen signal among these leaders.
        Replay/resume-safe: gated per node on holdout_evaluated_ids; an event is emitted even
        when the predictions file is gone (metric None) so the gate always closes.

        THE TWO EVALUATOR LAUNCHES RUN IN A WORKER, and each row says what it cost (review
        2026-09-22, ENG2-15). The withheld scorer is the operator's own program (its timeout defaults
        to 30 minutes) and the MLE-bench private grade a grader subprocess (5 minutes); both ran
        synchronously ON the event loop, freezing every other task for their duration, and neither
        second reached the eval budget. They are awaited through `anyio.to_thread.run_sync` — each
        touches only its node's own workdir and the engine's read-only grading state — and the row
        carries `eval_seconds`, which the fold charges once per (node, generation, epoch) into its
        own `holdout` bucket (`replay.py::_on_holdout_evaluated`). The partition re-score below
        stays inline: it re-reads predictions already on disk, in-process, with no evaluator."""
        import json as _json
        g = self._e._host_grader
        scorer = self.holdout_scorer() if g is None else None
        if g is None and scorer is None:
            return          # neither source of an unseen number; `holdout_pending` already says so
        for nid in self._e._holdout_topk(state):
            if nid in state.holdout_evaluated_ids:
                continue
            n = state.nodes[nid]
            if scorer is not None:
                if isinstance(scorer.get("lockbox"), dict):
                    from looplab.events.invalidation import invalidated
                    events_snapshot = self._e.store.read_all()
                    revoked = set(
                        invalidated(
                            events_snapshot,
                            dependencies=scorer["lockbox"].get("evidence_dependencies"),
                        )
                    ) | set(state.invalidated_evidence)
                    started = time.monotonic()
                    sealed_res = await anyio.to_thread.run_sync(
                        self._run_sealed_lockbox_scorer, n, scorer, revoked
                    )
                    seconds = round(time.monotonic() - started, 3)
                    m = sealed_res["metric"]
                    gap = None
                    if m is not None and n.metric is not None:
                        gap = (n.metric - m) if state.direction == "max" else (m - n.metric)
                    row = {
                        "node_id": nid,
                        "generation": n.attempt,
                        "search_epoch": state.search_epoch,
                        "metric": m,
                        "gap": gap,
                        "n_holdout": 0,
                        "protocol": "sealed_lockbox",
                        "partition_disclosed": False,
                        "eval_seconds": seconds,
                        "lockbox_status": sealed_res["lockbox_status"],
                    }
                    if sealed_res.get("program_sha256"):
                        row["program_sha256"] = sealed_res["program_sha256"]
                    if sealed_res.get("disclosure_id"):
                        row["disclosure_id"] = sealed_res["disclosure_id"]
                    if sealed_res.get("gate_receipt_sha256"):
                        row["gate_receipt_sha256"] = sealed_res["gate_receipt_sha256"]
                    async with self._e._write_lock:
                        self._e.store.append(EV_HOLDOUT_EVALUATED, row)
                    continue
                # THE WITHHELD REPO SCORER (doc 52 row 10a slice (b)): the operator's own program
                # over the split it holds, run ONCE here and never during the search, against the
                # node's existing artifacts. Its number is the node's `holdout_metric` — the fold
                # derives `generalization_gap` from it and, under `holdout_select`, elects the
                # champion by it among these leaders. An event is emitted even when the program
                # fails (metric None), exactly as the partition branch does, so the gate closes and
                # a resume does not re-run a paid scorer.
                started = time.monotonic()
                m, program_sha256 = await anyio.to_thread.run_sync(
                    self._run_holdout_scorer, n, scorer)
                seconds = round(time.monotonic() - started, 3)
                gap = None
                if m is not None and n.metric is not None:
                    gap = (n.metric - m) if state.direction == "max" else (m - n.metric)
                row = {"node_id": nid, "generation": n.attempt,
                       "search_epoch": state.search_epoch,
                       "metric": m, "gap": gap,
                       # The engine does not hold this split — the operator's program does — so
                       # there is no partition it can count. `protocol` is what tells a reader
                       # which kind of holdout row this is; the count is not a claim about size.
                       "n_holdout": 0,
                       "protocol": "holdout_scorer",
                       # …and it disclosed none of the rows the search is scored on (doc 68
                       # 68.3d): a reopen after it re-measures no incumbent.
                       "partition_disclosed": False,
                       "eval_seconds": seconds}
                if program_sha256:
                    row["program_sha256"] = program_sha256
                async with self._e._write_lock:
                    self._e.store.append(EV_HOLDOUT_EVALUATED, row)
                continue
            if g.get("kind") == "mlebench":
                # THE ONE PRIVATE GRADE (doc 52 §5.1 row 3): the search champion's public-test rows
                # against the private answers, once, at finish — its medal report beside it.
                started = time.monotonic()
                m, gap = await anyio.to_thread.run_sync(self._private_grade, n, state)
                seconds = round(time.monotonic() - started, 3)
                async with self._e._write_lock:
                    self._e.store.append(EV_HOLDOUT_EVALUATED, {
                        "node_id": nid, "generation": n.attempt,
                        "search_epoch": state.search_epoch,
                        "metric": m, "gap": gap,
                        "n_holdout": len(self._e._search_hidden_ids),
                        "protocol": "private_grade",
                        # The competition's TEST answers, never a row of the search split (doc
                        # 68 68.3d): a reopen after it neither re-carves the split nor re-measures
                        # the leaders.
                        "partition_disclosed": False,
                        "eval_seconds": seconds})
                continue
            preds = None
            # Same host confused-deputy boundary as `apply_host_grade` — this file is named by the
            # task config but WRITTEN by untrusted candidate code, and `read_text` follows symlinks.
            # This reader is if anything the more sensitive of the two: under `holdout_select` its
            # score picks the champion on the unseen partition, and it runs at finish where no
            # reward-hack tell re-fires. It was building the path by hand, so a planted
            # `predictions.json -> <data_dir>/prepared/private/test.csv` was refused by the sibling
            # and then read here.
            p = _candidate_output(
                self._e.run_dir / "nodes" / f"node_{nid}",
                g.get("predictions", ""), "predictions.json")
            from looplab.runtime.command_eval import read_candidate_file
            try:
                _preds_text = read_candidate_file(p) if p is not None else None   # size-bounded
                preds = _json.loads(_preds_text) if _preds_text is not None else None
            except (OSError, ValueError, RecursionError):   # candidate bytes: see the search grade
                preds = None
            m = self._e._host_score_split(preds, g, holdout=True) if preds is not None else None
            gap = None
            if m is not None and n.metric is not None:
                gap = (n.metric - m) if state.direction == "max" else (m - n.metric)
            async with self._e._write_lock:
                self._e.store.append(EV_HOLDOUT_EVALUATED, {
                    "node_id": nid, "generation": n.attempt,
                    "search_epoch": state.search_epoch,
                    "metric": m, "gap": gap,
                    "n_holdout": len(self._e._holdout_idx)})

    def _run_holdout_scorer(self, n, scorer: dict) -> tuple:
        """Run the withheld scorer over ONE node's workdir. `(metric, program_sha256)`.

        Where it runs: the node's own workdir, so the artifacts the node produced are found exactly
        where its eval left them, under the eval's DECLARED environment plus the scorer's own — the
        same composition every stage gets (`core/envsafe.py::merge_env` through
        `_declared_eval_env`), which is how the operator points the program at the split it holds
        without that path ever being mounted for a candidate. `%params%` expands as it does in every
        stage; `%subject%` deliberately does NOT — that token is bound by the runtime at the score
        stage's start from the pipeline that just ran, and there is no such binding at finish.

        What it is NOT allowed to do is fail quietly INTO a number: an unreadable stdout, a non-zero
        exit, a timeout and a missing workdir all give `None`, which reaches the event as a null
        `metric` and simply leaves that leader without an unseen number. The alternative — falling
        back to the search metric — would put the number the search optimised into the field
        selection reads as unseen, which is the defect this half exists to remove.
        """
        import hashlib

        from looplab.runtime.command_eval import expand_params, host_program_token, read_metric
        from looplab.runtime.sandbox import run_argv
        workdir = self._e.run_dir / "nodes" / f"node_{n.id}"
        if not workdir.is_dir():
            return None, None
        argv = expand_params([str(a) for a in (scorer.get("command") or [])],
                             dict(getattr(n.idea, "params", {}) or {}))
        program = host_program_token(argv)
        digest = None
        if program:
            try:
                digest = hashlib.sha256(Path(program).read_bytes()).hexdigest()
            except OSError:
                digest = None          # the program vanished between submit and finish; say nothing
        env = self._e._declared_eval_env(None, self._e._eval_spec)
        if isinstance(scorer.get("env"), dict) and scorer["env"]:
            env = {**(env or {}), **{str(k): str(v) for k, v in scorer["env"].items()}}
        rc, out, _err, timed_out = run_argv(
            argv, str(workdir), float(scorer.get("timeout") or 1800.0), env, 256_000)
        if rc != 0 or timed_out:
            return None, digest
        reader = scorer.get("metric")
        if not isinstance(reader, dict):
            reader = (self._e._eval_spec or {}).get("metric") or {}
        return read_metric(out, str(workdir), reader), digest

    def _run_sealed_lockbox_scorer(self, n, scorer: dict, revoked_subjects: set[str]) -> dict:
        """Execute a one-shot sealed lockbox evaluation guarded by ``LockboxDisclosureGuard``.

        Binds the candidate artifact SHA256, recomputes the live ``evaluate_gate_contract`` verdict
        against the declared Dev Composite Gate contract + evidence, enforces the fresh
        ``Invalidation Ledger`` projection, and runs the withheld scorer over an ephemeral 0o600
        unsealed file outside every candidate workdir.
        """
        import hashlib
        import json as _json
        import os
        import shutil
        import tempfile

        from looplab.core.gate_contract import evaluate_gate_contract
        from looplab.core.lockbox import LockboxAccessDenied, LockboxDisclosureGuard
        from looplab.events.invalidation import node_evidence
        from looplab.runtime.command_eval import expand_params, host_program_token, read_metric
        from looplab.runtime.sandbox import run_argv
        from looplab.trust import paired

        lb = scorer["lockbox"]
        workdir = self._e.run_dir / "nodes" / f"node_{n.id}"
        if not workdir.is_dir():
            return {"metric": None, "lockbox_status": "missing_workdir"}

        argv = expand_params(
            [str(a) for a in (scorer.get("command") or [])],
            dict(getattr(n.idea, "params", {}) or {}),
        )
        program = host_program_token(argv)
        program_digest = None
        if program:
            try:
                program_digest = hashlib.sha256(Path(program).read_bytes()).hexdigest()
            except OSError:
                program_digest = None

        artifact_rel = lb.get("producer_artifact")
        if artifact_rel:
            art_path = _candidate_output(workdir, str(artifact_rel), str(artifact_rel))
            if art_path is None:
                return {
                    "metric": None,
                    "program_sha256": program_digest,
                    "lockbox_status": "denied:producer_artifact_missing",
                }
            try:
                import stat
                from looplab.core.atomicio import file_identity, file_size_mtime, same_file_entry
                from looplab.core.pathsafe import is_reparse

                entry = art_path.lstat()
                if is_reparse(entry):
                    raise ValueError("linked producer artifact")
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                flags |= getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(art_path, flags), "rb") as artifact:
                    before = os.fstat(artifact.fileno())
                    if (not stat.S_ISREG(before.st_mode) or not before.st_size
                            or same_file_entry(entry) != same_file_entry(before)
                            or file_size_mtime(entry) != file_size_mtime(before)
                            or art_path.resolve(strict=True) != art_path):
                        raise ValueError("producer artifact must be a stable, non-empty regular file")
                    weights_sha = hashlib.file_digest(artifact, "sha256").hexdigest()
                    if (file_identity(os.fstat(artifact.fileno())) != file_identity(before)
                            or file_identity(art_path.lstat()) != file_identity(entry)):
                        raise ValueError("producer artifact changed during hashing")
            except (OSError, ValueError):
                return {
                    "metric": None,
                    "program_sha256": program_digest,
                    "lockbox_status": "denied:producer_artifact_unreadable",
                }
        else:
            canonical_node = _json.dumps(
                {"code": getattr(n, "code", "") or "", "files": getattr(n, "files", {}) or {}},
                sort_keys=True,
            ).encode("utf-8")
            weights_sha = hashlib.sha256(canonical_node).hexdigest()

        producer_id = str(lb.get("producer_id") or node_evidence(n.id, n.attempt))
        evidence_refs = [
            node_evidence(n.id, n.attempt),
            producer_id,
            *[str(r) for r in (lb.get("evidence_refs") or ()) if str(r)],
        ]
        producer = {
            "producer_id": producer_id,
            "weights_sha256": weights_sha,
            "evidence_refs": sorted(set(evidence_refs)),
        }

        def _contrast(kind: str, vectors: dict, clusters) -> dict:
            if kind == "mean":
                return paired.paired_mean_delta(vectors["treatment"], vectors["control"], clusters)
            if kind == "ratio":
                return paired.paired_ratio_delta(
                    vectors["num_t"], vectors["den_t"], vectors["num_c"], vectors["den_c"], clusters
                )
            raise paired.PairedInputError(f"unknown composite metric kind {kind!r}")

        def _load_json_or_dict(val):
            if isinstance(val, dict):
                return val
            if isinstance(val, str) and val:
                return _json.loads(Path(val).read_text(encoding="utf-8"))
            return None

        try:
            gate_contract = _load_json_or_dict(lb.get("gate_contract"))
            gate_evidence = _load_json_or_dict(lb.get("gate_evidence"))
            signed_receipt = _load_json_or_dict(lb.get("signed_gate_receipt"))
            operator_override = _load_json_or_dict(lb.get("operator_override"))
        except (OSError, ValueError):
            return {
                "metric": None,
                "program_sha256": program_digest,
                "lockbox_status": "denied:gate_inputs_unreadable",
            }
        if not isinstance(gate_contract, dict) or not isinstance(gate_evidence, dict) or not isinstance(signed_receipt, dict):
            return {
                "metric": None,
                "program_sha256": program_digest,
                "lockbox_status": "denied:gate_inputs_missing",
            }

        computed_verdict = evaluate_gate_contract(
            gate_contract,
            gate_evidence,
            contrast=_contrast,
            holm=paired.holm,
            validator_keys=lb.get("validator_keys"),
        )

        creds_env = lb.get("credentials_env") if isinstance(lb.get("credentials_env"), dict) else {}
        seal_key = os.environ.get(str(creds_env.get("seal_key") or "LOOPLAB_LOCKBOX_SEAL_KEY"), "")
        gate_key = os.environ.get(str(creds_env.get("gate_signing_key") or "LOOPLAB_LOCKBOX_GATE_KEY"), "")
        eval_token = os.environ.get(str(creds_env.get("evaluator_token") or "LOOPLAB_LOCKBOX_EVALUATOR_TOKEN"), "")
        override_env_name = creds_env.get("override_signing_key")
        override_key = os.environ.get(str(override_env_name), "") if override_env_name else None
        if not seal_key or not gate_key or not eval_token:
            return {
                "metric": None,
                "program_sha256": program_digest,
                "lockbox_status": "denied:credentials_unavailable",
            }

        vault_dir = Path(str(lb.get("vault_dir") or ""))
        holdout_id = str(lb.get("holdout_id") or "")
        claim_key = str(lb.get("claim_key") or f"holdout-n{n.id}-g{n.attempt}")

        guard = LockboxDisclosureGuard(
            vault_dir,
            seal_key=seal_key,
            gate_signing_key=gate_key,
            evaluator_token=eval_token,
            override_signing_key=override_key or None,
        )

        def _read_scores(out: str) -> dict:
            reader = scorer.get("metric")
            if not isinstance(reader, dict):
                reader = (self._e._eval_spec or {}).get("metric") or {}
            val = read_metric(out, str(workdir), reader)
            if val is None:
                raise RuntimeError("sealed holdout scorer produced no valid metric")
            return {"metric": float(val)}

        def _score_bytes(plaintext: bytes) -> dict:
            tmp_dir = Path(tempfile.mkdtemp(prefix="looplab-sealed-holdout-"))
            try:
                os.chmod(tmp_dir, 0o700)
                holdout_file = tmp_dir / "holdout.unsealed"
                fd = os.open(str(holdout_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(plaintext)
                env = self._e._declared_eval_env(None, self._e._eval_spec)
                if isinstance(scorer.get("env"), dict) and scorer["env"]:
                    env = {**(env or {}), **{str(k): str(v) for k, v in scorer["env"].items()}}
                env = {**(env or {}), "LOOPLAB_SEALED_HOLDOUT_PATH": str(holdout_file)}
                rc, out, _err, timed_out = run_argv(
                    argv, str(workdir), float(scorer.get("timeout") or 1800.0), env, 256_000
                )
                if rc != 0 or timed_out:
                    raise RuntimeError(f"sealed holdout scorer failed (rc={rc}, timed_out={timed_out})")
                return _read_scores(out)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        gate_sha = signed_receipt.get("signed_payload_sha256")
        disclosure = {
            "claim_key": claim_key,
            "principal": "lockbox_evaluator",
            "evaluator_token": eval_token,
            "producer": producer,
            "holdout_id": holdout_id,
            "signed_gate_receipt": signed_receipt,
            "invalidated_subjects": revoked_subjects,
            "computed_gate_verdict": computed_verdict,
            "require_invalidation_ledger": True,
            "operator_override": operator_override,
        }
        try:
            if "external_score_allowlist" in lb:
                outcome = run_external_score(
                    stage="score", split_mode="final_one_shot", argv=argv, cwd=workdir,
                    timeout=float(scorer.get("timeout") or 1800.0), read_scores=_read_scores,
                    env=scorer.get("env"), allow=lb["external_score_allowlist"],
                    guard=guard, disclosure=disclosure,
                )
            else:
                outcome = guard.disclose_and_score_once(**disclosure, scorer_fn=_score_bytes)
        except LockboxAccessDenied as exc:
            return {
                "metric": None,
                "program_sha256": program_digest,
                "gate_receipt_sha256": gate_sha if isinstance(gate_sha, str) else None,
                "lockbox_status": f"denied:{exc.code}",
            }
        except RuntimeError:
            return {
                "metric": None,
                "program_sha256": program_digest,
                "gate_receipt_sha256": gate_sha if isinstance(gate_sha, str) else None,
                "lockbox_status": "outcome_unknown",
            }

        if outcome.get("outcome_unknown"):
            return {
                "metric": None,
                "program_sha256": program_digest,
                "disclosure_id": outcome.get("disclosure_id"),
                "gate_receipt_sha256": gate_sha if isinstance(gate_sha, str) else None,
                "lockbox_status": "outcome_unknown",
            }
        metrics_map = outcome.get("metrics") or {}
        return {
            "metric": metrics_map.get("metric"),
            "program_sha256": program_digest,
            "disclosure_id": outcome.get("disclosure_id"),
            "gate_receipt_sha256": gate_sha if isinstance(gate_sha, str) else None,
            "lockbox_status": "disclosed",
        }

    def _private_grade(self, n, state: RunState) -> tuple:
        """Grade ONE node's submission, restricted to the public test ids, against the private
        answers; write its official report beside it. `(metric, gap)`, gap = search score minus
        private grade in the run's direction (how much better the search signal looked)."""
        import json as _json
        import shutil
        import tempfile

        from looplab.adapters.mlebench_grade import grade_in_subprocess
        from looplab.adapters.mlebench_split import filter_submission
        g = self._e._host_grader
        workdir = self._e.run_dir / "nodes" / f"node_{n.id}"
        sub = _candidate_output(workdir, g.get("submission", ""), "submission.csv")
        metric, report = None, None
        if sub is not None:
            tmp = Path(tempfile.mkdtemp(prefix="looplab-private-grade-"))
            try:
                public_only = tmp / "submission.csv"
                from looplab.runtime.command_eval import read_candidate_file
                try:
                    _sub_text = read_candidate_file(sub)            # size-bounded: candidate bytes
                    if _sub_text is None:
                        raise ValueError("submission unreadable or over the candidate-file ceiling")
                    public_only.write_text(filter_submission(
                        _sub_text, self._e._search_hidden_ids, keep=False), encoding="utf-8")
                except (OSError, ValueError):
                    public_only = None
                if public_only is not None:
                    metric, report = grade_in_subprocess(
                        g["competition"], public_only, g.get("data_dir"),
                        timeout=float(g.get("timeout", 300.0)))
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        if report is not None:
            try:
                atomic_write_text(workdir / "mlebench_report.json", _json.dumps(report))   # see above
            except OSError:
                pass
        gap = None
        if metric is not None and n.metric is not None:
            gap = (n.metric - metric) if state.direction == "max" else (metric - n.metric)
        return metric, gap

