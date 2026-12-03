"""FOREAGENT-adapted predict-before-execute (arXiv:2601.05930, "Can We Predict Before Executing
Machine Learning Agents?"). The Generate-Execute-Feedback loop has an EXECUTION BOTTLENECK: every
hypothesis is judged only by an expensive sandbox run. FOREAGENT internalizes execution priors — it
uses the LLM as an IMPLICIT WORLD MODEL to predict, WITHOUT executing, which candidate will score
best, primed with a "Verified Data Analysis Report", then verifies only the top pick
(Predict-then-Verify). On AI4Science that buys ~6x faster convergence and a wider search at a fixed
execution budget.

Adapted to LoopLab's two existing "predict before you spend an eval" seams so the mechanism
COMPOSES with what's here instead of replacing it:

* code candidates — best-of-N (search/best_of_n.py) calls `rank` over the statically-tied top
  candidates, upgrading from an execution-free STATIC score (+ a tie-break) into a real predictive
  ranker; the static score stays a cheap validity PRE-FILTER.
* hypotheses / ideas — `ForesightPanelResearcher` ranks K candidate ideas the numeric k-NN
  surrogate (search/panel.py) is BLIND to (structural / text ideas), priming the predictor with the
  data profile AND the accumulated experiment memory (the EvoScientist-style synergy: memory feeds
  the world model, the world model turns memory into a pre-execution prediction). It ALSO
  prioritizes the OPEN-hypothesis board — the batch of untested beliefs that arrives from deep
  research, a human "+ Add", or the strategist — predicting which to test first instead of the
  arbitrary insertion order `_state_brief` shows today.

Replay-safety: the predictor only chooses WHICH already-generated candidate/idea becomes the node;
that choice is recorded in `node_created` (the code / the idea), so replay re-folds it and never
re-invokes the predictor — exactly like best-of-N and the researcher panel do today. The predictor
is purely advisory and FAILS OPEN: any malformed/absent LLM output makes it abstain, and the caller
falls back to its prior behavior.
"""
from __future__ import annotations

import functools
import json
import math
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from looplab.agents.roles import (
    BOARD_SEED_CHARS_MAX, WrapsResearcher, bind_idea_to_board_card, forward_hints,
    is_researcher_fallback, next_board_prompt_cards, researcher_budget_exhausted,
)
from looplab.agents.propose_receipts import (note_propose_receipt, propose_receipt_scope,
                                             scoped_budget_exhausted)
from looplab.core.llm import BudgetExceeded
from looplab.core.config import MAX_FORESIGHT_VERIFY_SAMPLES
from looplab.core.models import NodeStatus
from looplab.core.parse import parse_structured
from looplab.core.phase_events import run_halted
from looplab.core.prompts import render

_REPORT_CAP = 2000     # per-source char bound for the priming "Verified Data Analysis Report"
_ITEM_CAP = 2000       # max chars rendered per candidate
# A hypothesis candidate is a whole seed STATEMENT, not a rendered summary, so it gets the board's
# own per-seed bound plus room for the row's framing rather than `_ITEM_CAP`. Named because it was
# inlined twice as a bare `4_020` keyed on `kind == "hypothesis"`, in a module that already had a
# named constant for exactly this budget — so a reader met two magic numbers and one name for one
# concept. Derived from `BOARD_SEED_CHARS_MAX` so it cannot drift from what the board will show.
_HYPOTHESIS_ITEM_CAP = BOARD_SEED_CHARS_MAX + 20
_MAX_ITEMS = 20        # cap on candidates presented together in one predictive call (prompt-size bound;
                       # items beyond it are TRUNCATED before the call — never scored, never in `order`
                       # (a caller indexing its own longer list simply never sees those indices ranked)


class _Ranking(BaseModel):
    """The predictor's output: candidate indices ordered best->worst, plus a calibrated confidence."""
    order: list[int] = Field(default_factory=list)
    confidence: float = 0.0
    reason: str = ""


    @field_validator("order", mode="before")
    @classmethod
    def _drop_booleans(cls, order):
        # Pydantic otherwise coerces JSON true/false to indices 1/0.
        if isinstance(order, (list, tuple)):
            return [index for index in order if not isinstance(index, bool)]
        return order


_SYSTEM = (
    "You are an ML research world-model. PREDICT, WITHOUT EXECUTING any code, which of several "
    "candidates will achieve the BEST metric on the task — internalizing execution priors the way an "
    "experienced researcher does. Reason from the Verified Data Analysis Report and the prior results "
    "about likely correctness, data-fit, overfitting / leakage risk, and the expected metric; do NOT "
    "assume anything you cannot infer from what you are given. Call `emit` with `order` = the "
    "candidate indices from BEST to WORST (0-based), `confidence` in [0,1] = how sure you are "
    "(well-calibrated: low when the candidates look equivalent), and `reason` = one short line on "
    "why this order (it is recorded as your analysis trace).")

# Appended AFTER the `foresight_system` render for the BOARD-prioritization path (untested belief
# statements, not code): the code-flavored correctness/leakage framing above doesn't apply there,
# so reframe the ask as expected-payoff ranking. Post-render, so a PromptStore override keeps it.
_HYP_BOARD_SUFFIX = (
    " These candidates are untested HYPOTHESES — belief statements with no results yet, not code: "
    "rank them by EXPECTED PAYOFF (which belief, tested next, is most likely to improve the "
    "objective), not by code correctness or leakage risk.")


def verified_report(*, brief: str = "", data_profile: Optional[dict] = None, memory: str = "",
                    cap: int = _REPORT_CAP) -> str:
    """Assemble the FOREAGENT priming context — the "Verified Data Analysis Report" the predictor
    reasons from: the task / data contract (`brief`), a compact view of the profiled data
    (`data_profile`), and the accumulated experiment memory (`memory`). Each source is bounded and
    any may be empty; returns "" when nothing is available (the caller then abstains)."""
    parts: list[str] = []
    if brief and brief.strip():
        parts.append("TASK / DATA CONTRACT:\n" + brief.strip()[:cap])
    if data_profile:
        try:
            prof = json.dumps(data_profile, default=str, sort_keys=True)
        except (TypeError, ValueError):
            prof = str(data_profile)
        parts.append("DATA PROFILE:\n" + prof[: cap // 2])
    if memory and memory.strip():
        parts.append("PRIOR RESULTS (experiment memory):\n" + memory.strip()[:cap])
    return "\n\n".join(parts)[: cap * 2]


def _rank_system(prompts, kind: str) -> str:
    """The predictor's system prompt: the (overridable) `foresight_system` body, plus the
    board-reframing suffix when the candidates are HYPOTHESES rather than code/ideas."""
    return (render(prompts, "foresight_system", _SYSTEM)
            + (_HYP_BOARD_SUFFIX if kind == "hypothesis" else ""))


def rank(client, report: str, items: list[str], *, goal: str = "", direction: str = "min",
         parser: str = "tool_call", prompts=None, kind: str = "idea"
         ) -> Optional[tuple[list[int], float, str]]:
    """Predict a best->worst ordering over `items` (already-rendered candidate strings) with ONE LLM
    call. Returns `(order, confidence, reason)` where `order` is DISTINCT valid indices best-first (a
    partial order is tolerated — any index the model omitted is appended in input order) and `reason`
    is the model's one-line justification (the analysis trace, "" if none), or None on any failure /
    abstention. `kind="hypothesis"` reframes the system prompt for the board-prioritize path (see
    `_HYP_BOARD_SUFFIX`). Never raises — the predictor is advisory and fails open — EXCEPT the run's
    spend ceiling, which is not a failure to fail open on (review 2026-09-22, TAT-01/SCJ-03)."""
    if client is None or len(items) < 2:
        return None
    items = items[:_MAX_ITEMS]
    try:
        msgs = [{"role": "system", "content": _rank_system(prompts, kind)},
                {"role": "user", "content": _rank_user_msg(
                    report, items, goal, direction,
                    item_cap=_HYPOTHESIS_ITEM_CAP if kind == "hypothesis" else _ITEM_CAP)}]
        out = parse_structured(client, msgs, _Ranking, parser or "tool_call")
    except BudgetExceeded:  # a hard budget stop must propagate, never degrade (core/containment.py)
        raise
    except Exception:  # noqa: BLE001 — advisory predictor: fall back on ANY error (parse/transport)
        return None
    return _sanitize_ranking(out, len(items))


def _sanitize_ranking(out, n: int) -> Optional[tuple[list[int], float, str]]:
    """Turn a raw `_Ranking` into (order, confidence, reason): DISTINCT valid indices best-first (any
    the model dropped are appended in input order), confidence clamped to [0,1]. None if unusable."""
    if out is None:
        return None
    seen: set[int] = set()
    order: list[int] = []
    raw_order = getattr(out, "order", None)
    if not isinstance(raw_order, (list, tuple)):
        return None
    for idx in raw_order:
        if type(idx) is int and 0 <= idx < n and idx not in seen:
            seen.add(idx)
            order.append(idx)
    if not order:
        return None
    order.extend(i for i in range(n) if i not in seen)
    # Untrusted model output: NaN/+inf confidence slips through the min/max clamp AS 1.0 —
    # min(1.0, nan) is 1.0 because every NaN comparison is False, and min(1.0, +inf) is 1.0 — so a
    # garbage confidence would read as MAXIMUM and pass best_of_n's `conf >= min_confidence` gate,
    # committing a low-quality pick as a "confident" foresight_selected. Fail open for the advisory
    # predictor: neutralize any non-finite value to 0.0 (lowest -> abstain) before clamping. (`x != x`
    # is the portable NaN test; the ±inf equality catches the infinities without a math import.) A bool
    # is coerced to 0.0/1.0 at the pydantic `_Ranking` boundary before it reaches here, so rejecting it
    # would need strict schema fields — a deeper change that raises the abstention rate — and is deferred.
    conf = getattr(out, "confidence", None)
    try:
        conf = float(conf) if type(conf) in (int, float) else 0.0
    except OverflowError:
        conf = 0.0
    if not math.isfinite(conf):
        conf = 0.0
    reason = getattr(out, "reason", "")
    return order, max(0.0, min(1.0, conf)), reason.strip()[:600] if isinstance(reason, str) else ""


def _rank_user_msg(
    report: str, items: list[str], goal: str, direction: str, *, item_cap: int = _ITEM_CAP,
) -> str:
    """The ONE user-message template shared by `rank` and `rank_agentic` (they used to carry
    byte-identical inline twins that could desync silently)."""
    blocks = "\n\n".join(f"--- CANDIDATE {i} ---\n{c[:item_cap]}" for i, c in enumerate(items))
    rep = (report or "").strip()
    return ((("VERIFIED DATA ANALYSIS REPORT\n" + rep + "\n\n") if rep else "")
            + f"Goal: {goal or '(unspecified)'} | optimize direction: {direction}.\n\n"
            + blocks + "\n\n"
            + f"Predict the best->worst order of candidates 0..{len(items) - 1} and your confidence.")


def rank_agentic(client, tools, report: str, items: list[str], *, goal: str = "", direction: str = "min",
                 parser: str = "tool_call", prompts=None, max_turns: int = 4, kind: str = "idea",
                 tool_result_label: str = "") -> Optional[tuple[list[int], float, str]]:
    """AGENTIC variant of `rank`: the world-model runs a TOOL-USING loop (`drive_tool_loop`) so it can
    PULL specific evidence — actual experiment results, data facts — via `tools` before committing to
    an order, instead of reasoning only from a pre-baked report. Emits the same `_Ranking`; returns
    the same `(order, confidence, reason)`. Falls back to the single-call `rank` when there are no
    tools, and on ANY loop error (advisory — never raises).

    `tool_result_label` fences what `tools` return — the candidates' own code and trials, the task's
    data (`core/evidence.py`; review 2026-09-22, TAT-02). The toolset is the caller's and so is the
    label; "" (the default, and the loop's own) fences nothing, so the historical request is sent
    byte for byte."""
    if client is None or len(items) < 2:
        return None
    if tools is None:
        return rank(client, report, items, goal=goal, direction=direction, parser=parser,
                    prompts=prompts, kind=kind)
    items = items[:_MAX_ITEMS]
    try:
        from looplab.agents.agent import drive_tool_loop
        emit_spec = {"type": "function", "function": {
            "name": "emit",
            "description": ("Emit the predicted best->worst order + confidence; also set `reason`: "
                            "one short line on why this order (recorded as your analysis trace)."),
            "parameters": _Ranking.model_json_schema()}}
        msgs = [{"role": "system", "content": _rank_system(prompts, kind)
                 + " You MAY consult tools to check actual results before deciding; then call `emit`."},
                {"role": "user", "content": _rank_user_msg(
                    report, items, goal, direction,
                    item_cap=_HYPOTHESIS_ITEM_CAP if kind == "hypothesis" else _ITEM_CAP)}]
        box: dict = {}

        def _finalize(args):
            try:
                box["out"] = _Ranking.model_validate(args)
            except Exception:  # noqa: BLE001
                box["out"] = None
            return box.get("out")

        drive_tool_loop(client, tools, msgs, emit_spec, max_turns=max_turns,
                        finalize=_finalize, fallback=lambda _m: None,
                        nudge_prompt="Now call `emit` with the order.",
                        stuck_prompt="Stop ({reason}). Call `emit` with the order now.",
                        # A KEYWORD, not a conditional `**` spread: this call names `max_turns`
                        # beside it, and a spread next to a loop option is the shape
                        # `tests/test_loop_options.py` refuses. "" is the loop's own default.
                        tool_result_label=tool_result_label)
        got = _sanitize_ranking(box.get("out"), len(items))
        return got if got is not None else rank(client, report, items, goal=goal, direction=direction,
                                                parser=parser, prompts=prompts, kind=kind)
    except BudgetExceeded:  # a hard budget stop must propagate, never degrade (core/containment.py)
        raise
    except Exception:  # noqa: BLE001 — agentic path is best-effort; fall back to the one-shot predictor
        return rank(client, report, items, goal=goal, direction=direction, parser=parser,
                    prompts=prompts, kind=kind)


def _idea_prose(idea) -> str:
    """Render an idea for the predictor: the HYPOTHESIS (the belief under test) first, then the
    rationale + params/grid — so the ranking is over WHAT each experiment tests, not just its
    numbers (which is exactly where the numeric surrogate is blind).

    Named `_idea_prose`, not `_idea_text` (doc 25 SE-15): `search/` had two unrelated module-level
    `_idea_text`s rendering an Idea for different consumers, so a reader who found one had no way to
    know the other existed. See `concept_tagging.node_text` for the map of the four renderers.
    """
    parts: list[str] = []
    hyp = getattr(idea, "hypothesis", None)
    if hyp:
        parts.append("Hypothesis: " + str(hyp))
    if getattr(idea, "rationale", ""):
        parts.append("Rationale: " + idea.rationale)
    if getattr(idea, "params", None):
        parts.append("Params: " + ", ".join(f"{k}={v}" for k, v in idea.params.items()))
    if getattr(idea, "space", None):
        parts.append("Sweep grid: " + "; ".join(f"{k} in {v}" for k, v in idea.space.items()))
    return "\n".join(parts) or (getattr(idea, "operator", "") or "idea")


def _novelty_rank_directive(stance: str) -> str:
    """The novelty clause appended to the predictor's report for the K->1 idea pick (slice 3). Empty
    for the default "balanced" stance (ranking stays a pure predicted-metric choice); "explore" tells
    the world-model to break near-ties toward the MORE DIVERGENT candidate so breadth isn't silently
    discarded; "exploit" reinforces backing the safest predicted improvement."""
    if stance == "explore":
        return ("\n\nNOVELTY DIRECTIVE (strategist stance = explore): the search is narrowing. When "
                "two candidates are close on predicted metric, PREFER the one that explores a more "
                "DIFFERENT direction / theme (broaden the hypothesis space); do not rank a near-"
                "duplicate of an already-tried idea first.")
    if stance == "exploit":
        return ("\n\nNOVELTY DIRECTIVE (strategist stance = exploit): back the candidate with the "
                "safest predicted improvement to the current leader; novelty is not a priority now.")
    return ""


def foresight_scoreboard(state, last_n: int = 12) -> str:
    """Signal-delivery (§1) — CLOSE the predict→outcome loop. The world model's own track record on
    its recent predict-before-execute picks: of the last `last_n` foresight-picked nodes that have
    since been evaluated (and have a parent baseline), how many actually beat the parent, at what
    mean predicted confidence. Priming the predictor with 'you were right K/N times at confidence C'
    is the missing feedback that lets its calibration improve instead of every prediction landing
    with equal weight. Pure projection of the folded `foresight_selected` list + node outcomes — no
    events, replay-safe. Empty until a few picks have outcomes."""
    picks = getattr(state, "foresight_selected", None) or []
    if not picks or last_n <= 0:
        return ""
    # De-dup by node_id BEFORE scoring: one node can fold TWO foresight_selected entries — the
    # researcher's idea-pick AND the developer's best-of-N solution-pick (foresight_panel>1 +
    # best_of_n>1). Scoring both would double-weight dual-pick nodes 2:1 and halve the effective
    # lookback. Keep the LAST pick per node, then take the last `last_n` DISTINCT nodes, so the
    # track record reflects distinct predicted nodes.
    by_node: dict = {}
    for p in picks:
        nid = p.get("node_id")
        if nid is not None:
            # Re-inserting under an existing key keeps that key's ORIGINAL position, so a plain
            # overwrite would order the window by each node's FIRST pick. That is fine for the
            # adjacent dual-pick this dedup targets, but a node re-picked much later in the log
            # would count as old and be evicted from the recency window while genuinely older nodes
            # stayed. Delete first so the key takes the LATEST pick's position and insertion order
            # really is event order, as the window below assumes.
            by_node.pop(nid, None)
            by_node[nid] = p          # last-wins per node, at the last pick's position
    graded = beat = 0
    confs: list[float] = []
    for p in list(by_node.values())[-last_n:]:
        n = state.nodes.get(p.get("node_id"))
        # Skip picks not yet judgeable — node uncreated, or still pending/evaluating (no outcome). But
        # a FAILED pick (terminal, metric None) is NOT skipped: a crash is the strongest possible miss,
        # and the old `n.metric is None: continue` dropped every crashed pick from the DENOMINATOR too,
        # inflating the hit rate toward over-confidence — the opposite of this L4 close-the-loop signal.
        if (n is None or n.status is NodeStatus.pending
                or (n.metric is not None and not math.isfinite(n.metric))):
            continue
        pm = [state.nodes[pi].metric for pi in n.parent_ids
              if pi in state.nodes and state.nodes[pi].metric is not None
              and math.isfinite(state.nodes[pi].metric)]
        if not pm:                               # a draft pick has no parent baseline to score against
            continue
        base = max(pm) if state.direction == "max" else min(pm)
        improved = n.metric is not None and state.is_better(n.metric, base)
        graded += 1
        beat += 1 if improved else 0
        c = p.get("confidence")
        if type(c) in (int, float) and 0.0 <= c <= 1.0:
            confs.append(float(c))
    if graded == 0:
        return ""
    mc = f", mean predicted confidence {sum(confs) / len(confs):.2f}" if confs else ""
    return (f"\nForesight track record: of your last {graded} predict-before-execute pick(s), "
            f"{beat} improved over the parent{mc}. Calibrate your confidence to this hit rate.")


def _memory_brief(state, parent) -> str:
    """The accumulated experiment memory that primes the hypothesis predictor (EvoScientist-style):
    the whole-search working set + the lineage lessons under the node being refined + the predictor's
    OWN calibration track record (§1). Best-effort; "" when there's nothing yet. Local import keeps
    `search` import-time free of `events.digest`."""
    try:
        from looplab.events.digest import experiments_digest, lineage_lessons
        parts = [experiments_digest(state, char_cap=1200), lineage_lessons(state, parent),
                 foresight_scoreboard(state)]
        return "\n".join(p for p in parts if p)
    except Exception:  # noqa: BLE001 — priming is best-effort; never break a proposal
        return ""


class ForesightPanelResearcher(WrapsResearcher):
    """FOREAGENT-adapted predict-before-execute panel for HYPOTHESES / ideas. Generate K candidate
    ideas from the wrapped Researcher, then predict — WITHOUT executing — which will most improve the
    objective, using the LLM as an implicit world model primed with a Verified Data Analysis Report
    (`state.data_profile`) AND the accumulated experiment memory (the synergy). This ranks the
    STRUCTURAL / text ideas the numeric k-NN surrogate (search/panel.py) cannot compare; on abstain
    (no client / malformed output / no signal) it returns the first proposal, so it degrades to a
    plain proposer rather than blocking the search.

    Behind the same `Researcher` Protocol, so it drops into `_engine`'s researcher-wrapper chain with
    no orchestrator change (parity with `PanelResearcher`). K=1 or a missing client is a transparent
    pass-through. Replay-safe: the chosen idea is recorded in `node_created`; replay never re-ranks.

    ALTERNATIVES (2026-09-29, `alternatives=` / `Settings.foresight_alternatives`). Off, the K
    candidates are K independent `propose` calls — for the agentic Researcher, K full research
    sessions from one identical prompt, which converge (MiniOneRec inf13: 86 + 100 minutes for two
    candidates the ranker called "effectively the same bet"). On, and when the base can hand back
    its session (`agents/agent.py::ToolUsingResearcher.propose_with_session`, directly or through
    the unified facade — never through the surrogate, whose warmed-up point makes no call),
    candidate 1 is that session and candidates 2..K CONTINUE it (`propose_alternative`): one more
    turn each, asking for a different mechanism, bound to the board window candidate 1 was shown.
    A base with no session for the call (the one-shot Researcher) still samples independently. An
    alternative that fails is simply absent — never replaced by a full `propose`, never a degraded
    `fallback (…)` Idea for the ranker to pick; a degraded candidate is dropped BEFORE ranking, and
    with fewer than two left there is nothing to rank. Two effects to know, both by design:
      * under the Strategist's `explore` stance (`_novelty_rank_directive`) the ranker prefers the
        MORE DIVERGENT of close candidates — which is now the alternative, researched in a few
        turns on top of candidate 1's investigation rather than in a session of its own;
      * the base's board rotation (`_board_prompt_attempt`, the tail slot of
        `agents/state_brief.py::next_board_prompt_cards`) advances ONCE per proposal instead of K
        times, because only candidate 1 renders the board.
    The telemetry marks each ranked candidate (`alternatives`), and the budget receipt the engine
    reads (`roles.RESEARCHER_OUTPUT_ATTRS`) is the CHOSEN candidate's, not the last call's.
    """

    # A CLASS default, not only an instance one: this panel is a `__getattr__` proxy, so a bare
    # `__new__`-built instance that never ran `__init__` would otherwise answer this name from the
    # WRAPPED role — a different object's switch. OFF here is the historical ranker call.
    evidence_envelope = False
    # …and the same for the alternatives switch: OFF (K independent sessions) is the historical call.
    alternatives = False

    def __init__(self, base, k: int = 2, *, client=None, bounds=None,
                 parser: Optional[str] = None, prompts=None, tools=None,
                 min_confidence: float = 0.0, verify_score: bool = False,
                 verify_samples: int = 3, evidence_envelope: bool = False,
                 alternatives: bool = False):
        self.base = base
        self.k = max(1, k)
        # Candidates 2..K CONTINUE candidate 1's research session (see the class docstring). OFF at
        # the constructor like every flag that changes a prompt and the paid calls; the ONE Settings
        # reader is `search/researcher_stack.py::with_foresight_panel`.
        self.alternatives = bool(alternatives)
        # §1 confidence gate: below this predicted confidence the K->1 pick is NOT acted on (fall back
        # to the first proposal). 0.0 (default) = off — byte-identical to the historical behavior.
        self.min_confidence = max(0.0, float(min_confidence))
        # PART IV 2c: replace the world model's self-reported confidence (Pearson≈0 with outcome, §21.12)
        # with a CALIBRATED §12-verifier score for the chosen candidate. Opt-in; degrades to the
        # self-reported confidence without a client or on any verifier error.
        self.verify_score = bool(verify_score)
        self.verify_samples = min(
            MAX_FORESIGHT_VERIFY_SAMPLES, max(1, int(verify_samples)))
        self.client = client if client is not None else getattr(base, "client", None)
        self.bounds = bounds if bounds is not None else getattr(base, "bounds", None)
        # The panel must reflect the base's configured structured-output parser (mirroring the
        # `prompts` propagation below) so chain-walkers like `engine/lessons.py::_merge_prompt_opts`
        # see the real value — a hardcoded "tool_call" default here shadowed the run's parser. No
        # bake-in for a parser-less base either (inherit None, not "tool_call"): the downstream
        # readers — rank()/rank_agentic here, hybrid_merge, lessons — all default a falsy parser to
        # "tool_call" themselves, and a baked literal would shadow a parser found DEEPER in the chain.
        self.parser = parser if parser is not None else getattr(base, "parser", None)
        self.prompts = prompts if prompts is not None else getattr(base, "prompts", None)
        # When `tools` is wired, ranking runs in AGENTIC mode (a drive_tool_loop that can pull actual
        # experiment/data evidence before deciding); else it's the one-shot predictor. Optional.
        self.tools = tools
        # The untrusted-evidence FENCE on those tools' results (`core/evidence.py`; review
        # 2026-09-22, TAT-02): they return the candidates' own code and trials. OFF at the
        # constructor like every prompt flag; the CLI's panel builder fills it from the Settings.
        self.evidence_envelope = bool(evidence_envelope)
        self.last_foresight: Optional[dict] = None       # telemetry: last idea ranking + confidence
        self.last_hyp_priority: Optional[dict] = None     # telemetry: last board prioritization
        self._board_attempt_cursor = 0

    def _rank(self, report: str, items: list[str], *, goal: str, direction: str, kind: str = "idea"):
        """Dispatch to the agentic ranker when tools are wired, else the one-shot predictor. Runs in its
        OWN named trace so the ranking's LLM spans are isolated from the node's propose/implement trace —
        the captured (trace_id, span_id) rides on the telemetry dict and stamps the hypothesis_ranked /
        foresight_selected event, scoping its trace in the UI to JUST the ranking.

        `kind` names the span so the two DISTINCT ranking steps don't collapse into look-alike bands:
        board prioritization (`kind="board"`, runs BEFORE propose — picks which open hypothesis to
        pursue) traces as `hyp_prioritize`; idea predict-before-execute (`kind="idea"`, runs AFTER
        propose — scores the chosen proposal) traces as `foresight_rank`. Without this the UI showed
        two identical "Researcher · foresight" bands and the first read as a superfluous duplicate."""
        import contextlib
        from looplab.core import tracing
        tr = tracing._current_tracer.get()
        span_name = "hyp_prioritize" if kind == "board" else "foresight_rank"
        cm = tr.span(span_name, new_trace=True) if tr is not None else contextlib.nullcontext()
        # The rankers' prompt-side `kind` vocabulary: the board path ranks untested BELIEF statements
        # ("hypothesis" — gets the reframing suffix); the idea path keeps the default framing.
        rank_kind = "hypothesis" if kind == "board" else "idea"
        with cm:
            self._last_rank_ids = tracing.current_ids() if tr is not None else (None, None)
            if self.tools is not None:
                from looplab.core.evidence import fence_kwargs
                return rank_agentic(self.client, self.tools, report, items, goal=goal, direction=direction,
                                    parser=self.parser, prompts=self.prompts, kind=rank_kind,
                                    **fence_kwargs(self.evidence_envelope))
            return rank(self.client, report, items, goal=goal, direction=direction,
                        parser=self.parser, prompts=self.prompts, kind=rank_kind)

    def __getattr__(self, name):
        """Delegate every attribute NOT defined here (implement / repair / choose_action / assets /
        last_files / last_footprint / …) to the wrapped agent. This lets the panel wrap a UNIFIED
        agent (where the researcher IS the developer): `propose` is intercepted for predict-before-execute + board
        prioritization, while the whole DEVELOPER surface passes straight through to the SAME object,
        so the two handles never diverge (the R1 hazard that made the engine skip wrappers in unified
        mode). Only reached for names missing on the instance — `base`/`client`/`propose`/… are real
        attrs and never hit this. Guard dunders so copy/pickle/introspection don't misfire."""
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(object.__getattribute__(self, "base"), name)


    def _forward_hints(self) -> None:
        """Mirror the engine-set steering hints onto the base Researcher so the panel stays
        transparent to novelty-gate feedback / complexity / sweep cues (the engine setattrs them on
        THIS wrapper — the active researcher — after construction). P2: `roles.forward_hints` owns
        the registry + `track_hypotheses` rule. NB `hasattr`/`getattr` on self fall through
        `__getattr__` to the base, so an attr the engine never set forwards the base's own value
        back onto it — a no-op by construction."""
        forward_hints(self, self.base)

    def _prioritize_board(self, state, parent) -> None:
        """FOREAGENT prioritization of distinct OPEN research beliefs. Untested beliefs arrive in batches
        from many sources — deep-research `recommended_directions`, a human "+ Add", the strategist —
        and all land as `open` work-item cards. ``open_research_beliefs`` collapses cards sharing one
        ``belief_id`` before `_state_brief` shows the top five; without ranking, their order is arbitrary
        insertion order, so which gets tested (and which is silently
        dropped) is luck. Here the world model PREDICTS which is most likely to pay off (primed with
        the data profile + experiment memory) and steers the base Researcher to test it first, by
        setting `_hyp_order` (read by `_state_brief` to order the board best-first). No-op with <2
        open hypotheses or on abstain; the resulting node's `idea.hypothesis` is what's recorded, so
        replay never re-ranks."""
        self.last_hyp_priority = None
        # Rank the open Card board as distinct BELIEFS (peer review): `open_research_beliefs` collapses
        # two work-item cards that reuse the exact wording into one, so the model does not rank
        # indistinguishable duplicates; the representative card's id is what `_hyp_order` (read back by
        # roles._state_brief) and the audit receipt carry. Card fields shadow the old Hypothesis.
        hyps = list(state.open_research_beliefs())
        if len(hyps) < 2:
            setattr(self.base, "_hyp_order", None)
            return
        # Rank and execute the same immutable semantics. Display edits are presentation-only; a semantic
        # revision must mint a new Card identity rather than making prioritization and execution disagree.
        start = self._board_attempt_cursor % len(hyps)
        self._board_attempt_cursor += 1
        rotated = hyps[start:] + hyps[:start]
        window = []
        considered_chars = 0
        for card in rotated:
            size = len(card.seed_statement or "")
            # Same per-seed bound the board's prompt builders apply — a seed too large to SHOW is
            # not a seed worth ranking. The 21k total and the 20-card window are this call's own
            # budget and deliberately not the builders' (see `BOARD_SEED_CHARS_MAX`'s note).
            if size and size <= BOARD_SEED_CHARS_MAX and considered_chars + size <= 21_000:
                window.append(card)
                considered_chars += size
            if len(window) == _MAX_ITEMS:
                break
        if len(window) < 2:
            setattr(self.base, "_hyp_order", [card.id for card in rotated])
            return
        if run_halted():
            # THE RUN'S STOP (WP-STOP): the board ranking is an OPTIONAL paid call, so a halted run
            # abstains from it exactly as an `r is None` below does
            # (`core/phase_events.py::run_halted`).
            setattr(self.base, "_hyp_order", None)
            return
        r = self._rank(
                 verified_report(data_profile=state.data_profile, memory=_memory_brief(state, parent)),
                 ["Hypothesis: " + h.seed_statement for h in window],
                 goal=state.goal, direction=state.direction, kind="board")
        if r is None:
            setattr(self.base, "_hyp_order", None)
            return
        order, conf, reason = r
        predicted = [window[i].id for i in order]
        tail = [card.id for card in rotated if card.id not in predicted]
        ids = predicted + tail
        setattr(self.base, "_hyp_order", ids)
        # Telemetry the ENGINE reads after propose() to emit the `hypothesis_ranked` audit event
        # (engine = sole event writer): the predicted board order + confidence + the model's analysis
        # trace (`reason`). `ranked` pairs id->statement so the event/UI needn't re-resolve ids.
        _tid, _sid = getattr(self, "_last_rank_ids", (None, None))
        self.last_hyp_priority = {
            "order": ids[:256], "confidence": conf, "reason": reason, "n": len(hyps),
            "ranked": [{"id": window[i].id, "statement": window[i].seed_statement} for i in order],
            "considered": [card.id for card in window],
            "considered_chars": considered_chars,
            "predicted_order": predicted,
            "next_considered": tail[0] if tail else None,
            "_trace_id": _tid, "_span_id": _sid}   # stamped onto the hypothesis_ranked event by the engine

    def _verifier_confidence(self, state, idea, report: str) -> Optional[float]:
        """PART IV 2c: a CALIBRATED confidence-of-improvement for the chosen idea via the §12 verifier —
        replacing the world model's own (Pearson≈0, §21.12) self-reported confidence. Runs the grounded +
        repeated + criteria-decomposed scorer over the idea text + the Verified Data Analysis Report;
        returns the `improves_objective` criterion mean in [0,1], or None to DEGRADE to the self-reported
        confidence (no client, verifier unavailable, or any error). Best-effort — never raises, except
        the run's spend ceiling, which `verify` re-raises and so does this (review 2026-09-22)."""
        if self.client is None:
            return None
        try:
            from looplab.trust.verifier import foresight_criteria, verify
            subject = ("This proposed experiment will improve the objective metric over the current best "
                       f"result (optimize direction: {state.direction}).")
            evidence = _idea_prose(idea) + (("\n\n" + report) if report else "")
            # Grounding + repetition ARE applied: `samples=self.verify_samples` runs the criteria-decomposed
            # verifier repeatedly (agreement/spread is captured in each criterion's mean), over the idea text
            # + the Verified Data Analysis REPORT (already-grounded evidence). No live run-tools by design —
            # this scores a PRE-EXECUTION proposal, so there is nothing built yet to read. This score is
            # ADVISORY: E2 (§21.12) found even the verifier's foresight barely correlates with realized
            # outcome, so it only ever REPLACES the (equally weak) self-reported confidence — it never
            # overrides ground truth in selection (§21.7).
            rep = verify(subject, evidence, foresight_criteria(), client=self.client,
                         samples=self.verify_samples, parser=self.parser or "tool_call")
            if rep is None or rep.method == "unavailable":
                return None
            # `improves_objective` is the primary signal, but COMPOSE `sound_and_feasible` so a
            # plausible-but-broken proposal (high improves, low soundness/feasibility) can't earn a top
            # confidence: dampen multiplicatively — confidence = improves × feasible, both in
            # [0,1]. A missing feasibility grade (criterion not scored) leaves improves undampened rather
            # than penalizing an ungraded proposal. Falls back to the weighted overall if improves wasn't
            # graded at all.
            imp = ((rep.per_criterion or {}).get("improves_objective") or {}).get("mean")
            feas = ((rep.per_criterion or {}).get("sound_and_feasible") or {}).get("mean")
            if imp is None:
                return float(rep.score) if rep.score is not None else None
            return float(imp) * float(feas) if feas is not None else float(imp)
        except BudgetExceeded:  # `verify` re-raises the ceiling (doc 50 AG-01); so must its caller
            raise
        except Exception:  # noqa: BLE001 — advisory: degrade to the self-reported confidence
            return None

    def _base_board_window(self, state) -> list:
        """The card window the BASE researcher actually showed the model, for re-binding.

        `bind_idea_to_board_card` resolves a proposal's CARD_ID claim against a window and NULLS the
        claim when the card is not in it. The base already bound the Idea it returned, against a
        window derived from its own `_board_prompt_attempt`; re-binding here against a window from
        this panel's independent `_board_attempt_cursor` therefore stripped valid claims whenever
        the two cursors had drifted — and they drift as a matter of course, because the base
        advances k per panel propose while the panel advances 1 (under `alternatives` the base
        advances 1 too: only candidate 1 renders the board), and `_prioritize_board` skips its
        increment on a <2-belief board. With more than 5 open beliefs the two 5-card rotations
        differ in the rotated slot (reproduced: attempts 3 vs 1 over 7 cards), so a card the model
        was legitimately SHOWN went missing and the proposal fell back to statement-hash linkage —
        resurrecting exactly the lost-claim/twin-card shape the Card work closed.

        Both base researchers publish `_visible_board_cards` INSIDE `propose` — right after
        bumping `_board_prompt_attempt`, before the prompt is even assembled, so it is already the
        CURRENT call's window by the time the model is asked and it survives the `except`/fallback
        path that still returns an Idea. What matters here is only that the assignment happens
        inside the call: reading it BEFORE `propose` therefore yields the PREVIOUS call's window,
        which is not a drift but a guaranteed one-call lag, and for k>1 binds all k ideas — each
        from a different base attempt — against one stale window. `_bind_base_proposal` is the only
        caller for that reason. The recomputation is a fallback for a base that publishes nothing,
        where this panel's own cursor is the sole rotation there is."""
        published = getattr(self.base, "_visible_board_cards", None)
        if isinstance(published, list):
            return published
        return next_board_prompt_cards(
            state, getattr(self.base, "_hyp_order", None),
            attempt=max(0, self._board_attempt_cursor - 1))

    def _bind_base_proposal(self, state, parent):
        """One base proposal, bound to the window the base showed the model FOR THAT CALL."""
        idea = self.base.propose(state, parent)
        return bind_idea_to_board_card(idea, self._base_board_window(state))

    def _member(self, state, parent, receipts: list):
        """One of the K independent members, its receipt read from its OWN scope into `receipts` —
        the members note theirs as they run, so the caller's scope ended with the LAST member's
        whichever was picked (crit_v58 L3); `_chosen` notes the pick's last."""
        with propose_receipt_scope() as box:
            idea = self._bind_base_proposal(state, parent)
        receipts.append(scoped_budget_exhausted(box, self.base))
        return idea

    def propose(self, state, parent):
        # Forward hints FIRST, even on the no-client pass-through: the engine setattrs them on THIS
        # wrapper (the active researcher), so skipping the mirror would shadow them (P2).
        self._forward_hints()
        # A budget receipt this panel published for an EARLIER call must never answer for this one
        # (`_chosen`); without one of its own the engine's read falls through to the base's, as ever.
        self.__dict__.pop("last_propose_budget_exhausted", None)
        if self.client is None:
            self._board_attempt_cursor += 1
            return self._bind_base_proposal(state, parent)
        if self.tools is not None and hasattr(self.tools, "bind_state"):
            self.tools.bind_state(state)                 # let the agentic ranker read the live run
        self._prioritize_board(state, parent)            # rank the open-hypothesis board, steer the base
        if self.k == 1:
            return self._bind_base_proposal(state, parent)
        if (self.alternatives and callable(getattr(self.base, "propose_with_session", None))
                and callable(getattr(self.base, "propose_alternative", None))):
            return self._propose_alternatives(state, parent)
        # THE RUN'S STOP (WP-STOP, MiniOneRec inf13): members 2..K, the K->1 ranking and its verifier
        # are each a NEW paid call inside this one `propose`, where the engine's own gates cannot
        # reach. The operator's pause landed while member 2 was proposing and the ranking still ran
        # after it — for a pick the engine then refused. So each asks the run's stop first, and a
        # halted run abstains exactly as `r is None` does below: the first member comes back, which
        # is the one proposal this method must return, and nothing is recorded as a foresight pick.
        # Outside a run `run_halted()` is always False, so every other call is byte-identical.
        receipts: list = []
        ideas = [self._member(state, parent, receipts)]
        while len(ideas) < self.k and not run_halted():
            ideas.append(self._member(state, parent, receipts))
        if len(ideas) < self.k or run_halted():
            self.last_foresight = None
            return self._chosen(ideas, 0, receipts)
        return self._pick(state, parent, ideas, receipts=receipts)

    def _propose_alternatives(self, state, parent):
        """Candidate 1 as a session, candidates 2..K as alternatives continuing it (class docstring).

        The per-candidate budget receipt is read right after each call — the session's own cutoff
        when the base held one (`_receipt`), else the base's attribute, which the next call
        overwrites — and the ENGINE must read the chosen candidate's: with the alternatives' turn
        cap a converged candidate 1 would otherwise be logged TRUNCATED whenever an alternative after
        it was cut (`engine/node_build.py::_prepare_node_idea`'s `_link`). The panel still publishes
        it on a shared attribute (doc 69, 69.37)."""
        first, session = self.base.propose_with_session(state, parent)
        cards = getattr(session, "visible_board_cards", None)
        window = list(cards) if isinstance(cards, list) else self._base_board_window(state)
        ideas = [bind_idea_to_board_card(first, window)]
        def _receipt() -> str:
            # THE CANDIDATE'S OWN CUTOFF when the base held a session (critic 2026-09-30, crit_v51
            # F3, driven): the base's attribute is the SHARED instance's last write — a proposal on
            # another thread cut by its ceiling made a converged pick here read `tokens`. The
            # session holds each candidate's own (`agents/agent.py::ProposalSession.hold`).
            cutoff = getattr(session, "cutoff", None) if session is not None else None
            return cutoff if isinstance(cutoff, str) else researcher_budget_exhausted(self.base)

        alternative, receipts = [False], [_receipt()]
        # The session's handoff brief, DEFERRED by `propose` to the candidate chosen here: candidate
        # `i` of the session is summarized from the transcript up to its own end, once, after the
        # pick (`agents/agent.py::ProposalSession.publish_brief`). None where there is no session.
        publish = getattr(session, "publish_brief", None)
        briefs = [functools.partial(publish, 0) if callable(publish) else None]
        for _ in range(self.k - 1):
            if run_halted():
                break               # the run's stop: no further member (WP-STOP, see `propose`)
            if session is None:
                # The base holds no session for this call (a one-shot Researcher behind the unified
                # facade): independent sampling, exactly as without the switch.
                ideas.append(self._bind_base_proposal(state, parent))
                alternative.append(False)
                briefs.append(None)
            else:
                alt = self.base.propose_alternative(state, parent, session, list(ideas))
                if alt is None:
                    break           # a failed continuation ends it; nothing is paid to replace it
                briefs.append(functools.partial(publish, len(ideas)) if callable(publish) else None)
                ideas.append(bind_idea_to_board_card(alt, window))
                alternative.append(True)
            receipts.append(_receipt())
        # A degraded candidate is the ABSENCE of a proposal: ranked first it would pause the run
        # (`orchestrator.py::_refuse_degraded_proposal`). Only when nothing else is left is it
        # returned — so a dead provider still reaches that circuit breaker.
        kept = [index for index, idea in enumerate(ideas) if not is_researcher_fallback(idea)]
        if run_halted():
            # The run's stop landed while the members were proposing: no ranking, no verifier and
            # no deferred brief (each a new paid call no build on this halted run will read); the
            # first kept member comes back exactly as the independent path's abstain does.
            self.last_foresight = None
            return self._chosen(ideas, kept[0] if kept else 0, receipts, None)
        if len(kept) < 2:
            self.last_foresight = None
            return self._chosen(ideas, kept[0] if kept else 0, receipts, briefs)
        return self._pick(state, parent, [ideas[i] for i in kept],
                          alternative=[alternative[i] for i in kept],
                          receipts=[receipts[i] for i in kept],
                          briefs=[briefs[i] for i in kept])

    def _chosen(self, ideas, index: int, receipts, briefs=None):
        """Return `ideas[index]`, publishing its own budget receipt — and contributing its deferred
        handoff brief — when the call gathered them."""
        if receipts is not None:
            self.last_propose_budget_exhausted = receipts[index]
            # The chosen candidate's receipt, noted LAST into the caller's scope so the engine
            # reads this candidate's and not whichever member ran last (doc 69 69.37).
            note_propose_receipt(receipts[index])
        if briefs is not None and callable(briefs[index]):
            briefs[index]()
        return ideas[index]

    def _pick(self, state, parent, ideas, *, alternative=None, receipts=None, briefs=None):
        """Rank `ideas` with the world model, record the pick, return it (the first on abstain).

        `alternative` / `briefs` come from `_propose_alternatives` and are None on the historical path,
        whose telemetry and returned Idea are byte-identical to before they existed. `receipts` rides
        both paths since crit_v58 L3: the pick's own receipt, noted into the caller's scope and
        published on this panel's attribute — the returned Idea and the telemetry do not move."""
        # Slice 3: the Strategist's novelty stance biases the K->1 pick. "balanced" (default) leaves
        # the ranking a pure predicted-metric choice — byte-identical to today; "explore" appends a
        # directive so that when candidates are close the ranker PREFERS the more novel/divergent one
        # (breadth is otherwise silently discarded here). Injected via the report, so `_SYSTEM` and
        # the ranker signatures are untouched.
        stance = getattr(self, "_novelty_stance", "balanced")
        report = verified_report(data_profile=state.data_profile, memory=_memory_brief(state, parent))
        report += _novelty_rank_directive(stance)
        r = self._rank(report, [_idea_prose(i) for i in ideas],
                       goal=state.goal, direction=state.direction)
        if r is None:
            self.last_foresight = None
            return self._chosen(ideas, 0, receipts, briefs)
        order, conf, reason = r
        best = ideas[order[0]]
        # PART IV 2c: replace the self-reported confidence (Pearson≈0 with outcome, §21.12) with a
        # CALIBRATED §12-verifier score for the CHOSEN candidate, so the gate + telemetry read a signal
        # that tracks the realized outcome. Computed here (before the gate) so it drives the abstain too;
        # degrades to the self-reported `conf` when the verifier is unavailable. Recorded as
        # `confidence_source` so the track record shows which signal was in force.
        conf_source = "self"
        if self.verify_score and not run_halted():
            vconf = self._verifier_confidence(state, best, report)
            if vconf is not None:
                conf, conf_source = vconf, "verifier"
        # §1 confidence gate: below the configured threshold the predictor ABSTAINS (fall back to the
        # first proposal, record nothing) — mirroring the `r is None` abstain above, so only picks the
        # model actually committed to are recorded and later scored by the foresight track record.
        # 0.0 (default) = off: conf >= 0 is always true, so the behavior is byte-identical to before.
        if conf is not None and conf < self.min_confidence:
            self.last_foresight = None
            return self._chosen(ideas, 0, receipts, briefs)
        # Telemetry the engine reads after propose() to emit `foresight_selected` (engine = sole event
        # writer): WHICH of the K generated ideas won + the discarded alternatives + confidence + the
        # model's analysis trace + the novelty stance in force. Without it only the winner survives.
        # `alternatives` (the switch's path only): per ranked candidate, whether it CONTINUED
        # candidate 1's session — what a track record comparing pick quality before/after reads.
        _tid, _sid = getattr(self, "_last_rank_ids", (None, None))
        self.last_foresight = {
            "kind": "idea", "method": "foresight", "n": len(ideas), "k": self.k,
            "chosen": order[0], "order": order, "confidence": conf, "reason": reason,
            "confidence_source": conf_source, "novelty_stance": stance,
            "candidates": [" ".join(_idea_prose(i).split())[:160] for i in ideas],
            **({"alternatives": list(alternative)} if alternative is not None else {}),
            "_trace_id": _tid, "_span_id": _sid}   # stamped onto the foresight_selected event by the engine
        # "of N" is the number RANKED — `self.k` on the historical path, where every call yields one.
        best.rationale = (best.rationale
                          + f" [foresight: predicted best of {len(ideas)} pre-execution]").strip()
        return self._chosen(ideas, order[0], receipts, briefs)
