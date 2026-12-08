"""Executable contracts for documentation surfaces that previously drifted silently.

These checks intentionally derive their inventories from the repository and the real Typer app.
They do not pin a hand-maintained command/doc list: adding a numbered document, command, relative
link or architecture-ledger status must update its human-facing authority in the same change.
"""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"

_MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
# Commands are written on one line. \s would cross a code block's line break after
# `cd looplab` and misread the next `python3`/`py` command as a LoopLab subcommand.
_LOOPLAB_COMMAND = re.compile(r"\blooplab[ \t]+([a-z][a-z0-9-]*)")
_FINDING = re.compile(
    r"^#### ([A-Z]{2}-\d{2})\b.* — \*\*"
    r"((?:PARTIALLY )?RESOLVED|DEFERRED|DECLINED|OPEN) \([^)]*\)\*\*$",
    re.M,
)
# DECLINED joined the heading vocabulary on 2026-09-08 with doc 25 SE-12, and it is the
# PERMANENT form of "not done" that CLAUDE.md's open-item index already spells
# `DECLINED[<slug>] … measured: <number>`: a finding weighed against a measurement and refused,
# as against DEFERRED, which is "not now, and here is what would decide it". The doc's
# human-facing rollup sentence has four buckets and is not being widened to five — a reader
# counting "how many of these were not done" wants one number — so `_ROLLUP_DEFERRED` below
# states the mapping instead of burying it: the sentence's `deferred` count is DEFERRED plus
# DECLINED, and the heading is where the two are told apart.
_ROLLUP_DEFERRED = ("DEFERRED", "DECLINED")


def _registered_command_names() -> set[str]:
    from looplab.cli import app

    names = set()
    for command in app.registered_commands:
        name = command.name or (command.callback.__name__.replace("_", "-")
                                if command.callback is not None else None)
        if name:
            names.add(name)
    return names


def test_index_mentions_every_numbered_document():
    index = (DOCS / "00-INDEX.md").read_text(encoding="utf-8")
    numbered = sorted(path for path in DOCS.glob("[0-9][0-9]-*.md")
                      if path.name != "00-INDEX.md")
    # Deliberately a literal, not a derived count: this is the tripwire that a document was added or
    # REMOVED without anyone touching the index, and the `missing` check below cannot see a deletion.
    # Moving it is part of adding a doc. It cannot see a doc NUMBER collision — two files may both
    # start "34-" and satisfy the count AND the membership check, which happened twice on 2026-08-13
    # (the fence audit vs the review residue, and the decision-sites survey vs the worktree
    # measurement). If you find this red, ADD THE MISSING ROW; do not just move the number.
    #   41 -> 42 (2026-08-14): a THIRD number collision, and the first one this count actually
    #   caught — which is what the paragraph above predicted it could not do on its own. Two
    #   concurrent sessions each wrote a `41-`: the external-works synergy doc (from origin/master)
    #   and the pre-chewed evidence survey (the log/metric tools branch). Both are real and neither
    #   supersedes the other, so the survey was RENUMBERED to `42-` — glob, index row, index first
    #   column and `mkdocs.yml` nav together — rather than one being dropped. Note the collision
    #   itself still slipped past the membership check exactly as the comment says; what went red
    #   was the count, because after renumbering there genuinely is one more document.
    #   42 -> 43 (2026-08-19): the operator-list audit (doc 43). No collision this time — the
    #   number was claimed by checking the glob AND the index table together, which is the
    #   procedure the three earlier collisions existed for.
    #   43 -> 45 (2026-08-20): TWO documents in one day, and the fourth collision this table has
    #   had — two agents working in parallel worktrees each claimed 44 by checking the glob and the
    #   index together, which is the correct procedure and cannot see an unmerged sibling. Resolved
    #   at the merge by renumbering the second to 45; the procedure is unchanged because nothing
    #   short of a lock could have prevented it, and a lock on doc numbers costs more than a rename.
    #   45 -> 46 (2026-08-20): the params proposed-vs-run root cause (doc 46).
    #   46 -> 47 (2026-08-20): the day report (doc 47).
    #   46 -> 47 (2026-08-20): the early-stop blind-class audit. FIFTH collision, same day
    #   and the same cause as the fourth: 46 was claimed by checking the glob and the index
    #   together while a sibling worktree held an unmerged `46-`. Renumbered to 47 —
    #   glob, index row, index first column, mkdocs nav and the two in-tree citations
    #   (`CLAUDE.md`, the DECLINED marker in `engine/train_monitor.py`) together.
    #   48 -> 49 (2026-08-21): the day report (doc 49). No collision — the number was claimed by
    #   checking the glob AND the index table together, and no sibling worktree held an unmerged
    #   `49-` at the time.
    #   49 -> 52 (2026-08-21, REBASE onto master): the SIXTH collision, and the largest so far.
    #   This branch held 47/48/49 (benchmark landscape, AlgoTune arm notes, the second box) while
    #   master concurrently landed 47/48/49 of its own (a day report, early-stop blind classes, a
    #   second day report). Both sides were right when they looked; nothing short of a lock prevents
    #   it, which every earlier entry here has already weighed and rejected. Resolved the same way
    #   as the fifth: the LATER-merged trio is renumbered, to 50/51/52, keeping master's three in
    #   place because they are cross-referenced from `train_monitor.py` and from each other while
    #   ours were referenced only from `benchmarks/algotune/` and from one another.
    #   52 -> 53 (2026-08-26): doc 53, the AlgoTune campaign read as evidence about our own
    #   loop. No collision this time — 53 was free, and the row went into the index in the
    #   same change that moved this number, which is the whole point of the literal.
    #   54 -> 55 (2026-08-28): doc 56, where arm B's budget goes. Row and count moved in ONE
    #   change, which is the lesson 55 paid for.
    #   53 -> 54 (2026-08-27): doc 55, the eleven probe results on one ruler. No collision — 54 was
    #   never allocated and 55 was free, and the row went into the index in the same change that
    #   moves this number, which is the whole point of the literal. It did NOT go in together the
    #   first time: `af0c99c0` added the document alone and left both guards red for half an hour,
    #   which is exactly the drift this count exists to catch, caught by it.
    #   55 -> 56 (2026-08-30): doc 57, the mega-review of the rnd branch. No collision — 57 was
    #   free. The document, its index row, its mkdocs nav row and this count move in one change;
    #   the same change also wires 53/55/56 into the nav, which their own changes had not.
    #   56 -> 57 (2026-08-31): doc 58, the audit of what this programme has actually established.
    #   57 was taken by the mega-review, so it landed at 58. The row went into `00-INDEX.md` and this number did NOT move
    #   with it: `f316f392` added the document and the index row together and left this guard red,
    #   the same half-hour drift `af0c99c0` paid for one entry up, and the reason it is caught at
    #   all is that the count is a separate literal from the membership check. Two guards, because
    #   a document ADDED to the index still moves the inventory and only one of them can see that.
    #   57 -> 58 (2026-09-06): doc 59, the bench-results analysis. The document, its index row, its
    #   mkdocs nav row and this count move in one change — and the same change wires doc 58 into the
    #   nav, which `f316f392` had not (57 was there, 58 was not; `omitted_files: info` cannot see it).
    #   NOTE for the merge: `origin/master` independently holds a `50-` and a `51-` with different
    #   content from this branch's 50/51 — the SEVENTH collision, two blocks this time.
    #   58 -> 59 (2026-09-06): doc 60, the SOTA plan derived from the benches. Document, index row,
    #   nav row and this count in one change.
    #   49 -> 50 (2026-09-02): the whole-tree architecture review (doc 50). No collision — the number
    #   was claimed by checking the glob AND the index table together.
    #   50 -> 51 (2026-09-03): the second external-works synergy pass (doc 51). No collision — the
    #   number was claimed by checking the glob AND the index table together, and no sibling
    #   worktree held an unmerged `51-` at the time.
    #   61 + 2 -> 63 (2026-09-07), at the MERGE with master, and the EIGHTH collision. Master's
    #   block (50/51 architecture-review + external-works-synergy, and its own 53) is the
    #   published line and keeps its numbers, as the seventh entry decided; this branch's two
    #   (52-development-plan-2026-09-05 and 53-agent-guide-narratives-2026-09-06) meet it.
    #   Only ONE number actually collided —
    #   `53-agent-guide-narratives-2026-09-06` against master's
    #   `53-looplab-loop-defects-from-algotune-2026-08-26` — so the LATER-merged document is
    #   renumbered 53 -> 64, with `CLAUDE.md`'s two prose `doc 53` references, the mkdocs nav,
    #   the index's first column and `docs/50`'s link moved in this same change. 52 did not
    #   collide (master renumbered its own 52 to 63 at the seventh). The pre-existing DOUBLE 18
    #   is on both parents and is not this merge's to resolve.
    #   59 + 2 -> 61 (2026-09-06), at the MERGE with master, and this is the SEVENTH
    #   collision — the first where two BLOCKS met rather than two documents. Master held
    #   `50-architecture-review-2026-09-02` and `51-external-works-synergy-2026-09-03`;
    #   this branch held `50-benchmark-landscape`, `51-algotune-arm-operational-notes` and
    #   `52-bench-box-jhub-l40s`. Resolved as the SIXTH was: master's numbers stay (they
    #   are the published line, and the two are cross-referenced from each other and from
    #   the index), and the LATER-merged block is renumbered — 50/51/52 -> 61/62/63,
    #   contiguous so the trio that cross-references itself stays together, with every
    #   link, every prose `doc NN`, the index's first column, the mkdocs nav and
    #   `benchmarks/algotune/README.md` moved in this same change. 54 remains the gap it
    #   already was. Master's two documents are the +2; nothing was dropped.
    #   63 -> 64 (2026-09-10): doc 65, the review of the 2026-09-03..09-10 week. No collision — 65
    #   was claimed by checking the glob, the index table AND the mkdocs nav together (the procedure
    #   the eight entries above exist for), and the document, its index row, its nav row and this
    #   count move in ONE change, which is what `af0c99c0` and `f316f392` each paid half an hour for.
    #   64 -> 65 (2026-09-22): doc 66, the architecture mega-review. No collision — 66 was claimed by
    #   checking the glob, the index table and the mkdocs nav together, and the document, its index
    #   row, its nav row and this count move in one change.
    #   65 -> 66 (2026-09-25): doc 67, the September external-works synergy (RPM, ScientistTwo,
    #   Agora, OpenResearch, DisCo, GLM, RSI). No collision — 67 was claimed by checking the glob,
    #   the index table and the mkdocs nav together; all four move in this one change.
    #   66 -> 67 (2026-09-26): doc 68, operator lessons from minionerec-backbones-v10 (a draft that
    #   still needs verification and critique). No collision — 68 was claimed by checking the glob,
    #   the index table and the mkdocs nav together; all four move in this one change.
    #   67 -> 68 (2026-09-26): doc 69, the review of the engine's agents on minionerec-backbones-v10.
    #   No collision — 69 was claimed by checking the glob, the index table and the mkdocs nav
    #   together; all four move in this one change.
    #   68 -> 69 (2026-09-29): doc 70, Hyperresearch/RRSI/Dream-RSI/OpenScience and three operator
    #   reports. No collision — 70 was claimed by checking the glob, the index table and the mkdocs
    #   nav together; all four move in this one change.
    #   69 -> 70 (2026-09-30): doc 71, the Assistant/external-agent onboarding audit.
    #   The numbered inventory, index and MkDocs nav were checked and updated together.
    #   70 -> 71 (2026-10-01): doc 72, upstreaming a node's capabilities into the base repo. No
    #   collision — 71 was taken by the onboarding audit, so 72 was claimed by checking the glob, the
    #   index table and the mkdocs nav together; all four move in this one change.
    #   72 -> 73 (2026-10-09): doc 74, the entry-barrier inspection (README, CLI, docs, UI). No
    #   collision — 74 was claimed by checking the glob, the index table and the mkdocs nav
    #   together; all four move in this one change.
    #   73 -> 74 (2026-10-10): doc 75, the functionality/usability/comprehension review of the
    #   "eleventh minute" after the entry barrier. No collision — 75 was claimed by checking the
    #   glob, the index table and the mkdocs nav together; all four move in this one change.
    # 74 -> 76 (2026-10-13): docs 76/77, index and mkdocs nav added together.
    # 76 -> 77 (2026-10-14): doc 78, external-agent orchestration (waking, GPU order, forensics).
    # 77 -> 78 (2026-10-14): doc 79, attempt git identity and code export; index and nav together.
    # 78 -> 79 (2026-10-14): doc 80, the open-items triage; index and nav together.
    # 79 -> 80 (2026-10-14): doc 81, the campaign-in-one-run contract (79 was taken in parallel);
    #   index and nav together.
    # 80 -> 81 (2026-10-19): doc 82, the simplicity plan for the two beginner entries (Assistant,
    #   external agent); index and nav together.
    # 81 -> 82 (2026-11-06): doc 83, autoresearch and harness improvement; index and nav together.
    # 82 -> 83 (2026-11-17): doc84, external-engine idle audit, index/nav together.
    # 83 -> 84 (2026-11-29): doc 85, 10-agent external audit, skills synergy & OPEN reconciliation; index/nav together.
    # 84 -> 85 (2026-12-01): doc 86, LoopLab vs bash/OpenResearch/Skills/harnesses & OPEN-86 backlog; index/nav together.
    # 85 -> 86 (2026-12-02): doc 87, rts-vox Codex field audit & universal LoopLab upgrades; index/nav together.
    # 86 -> 87 (2026-12-02): doc 88, MiniOneRec R&D stack vs LoopLab mega-analysis & OPEN-88 registry; index/nav together.
    # 87 -> 88 (2026-12-03): doc 89, RTS Vox follow-up field audit & OPEN-89; index/nav together.
    # 88 -> 90 (2026-12-03): docs 90 & 91, Master Blueprint v2 (Authority Kernel / Ideal LoopLab 2.0) & Opus adversarial review; index/nav together.
    # 90 -> 91 (2026-12-08): doc 92, LoopLab 2.0 Master Architecture Specification & 10-Worker Build Contract (Stage A synthesis); index/nav together.
    assert len(numbered) == 91, "the derived numbered-document inventory changed"
    #   51 -> 52 (2026-09-05): the development plan (doc 52). No collision — the number was
    #   claimed by checking the glob AND the index table together.
    #   52 -> 53 (2026-09-06): the agent guide's narratives, archived verbatim when `CLAUDE.md`
    #   went on a byte budget (doc 53, doc 52 row 20). No collision — the number was claimed by
    #   checking the glob AND the index table together.
    missing = [path.name for path in numbered if path.name not in index]
    assert not missing, f"numbered document(s) missing from docs/00-INDEX.md: {missing}"
    assert "| 09 |" in index and "No document was allocated" in index


def test_claude_md_does_not_grow():
    """A RATCHET, not a target: `CLAUDE.md` may shrink freely and may not grow.

    It is read in full at the head of every agent turn in this repository — 247,023 bytes here,
    about 58,000 tokens, paid again on every turn of every session. The 2026-09-02 whole-tree
    review named the absence of any bound on it (`claude-md-has-no-size-budget`); this is that
    bound, in the only form that costs nothing to adopt. It deliberately does NOT prescribe a
    smaller size — half the file is measurements that belong in `docs/` and moving them is real
    work with real judgement in it — it only stops the file getting worse while nobody is looking.

    RAISING THE NUMBER IS THE THING THIS EXISTS TO MAKE DELIBERATE. A row that genuinely belongs
    here (a new package, a rule an agent must not rediscover) is worth its bytes; a paragraph of
    measurement is worth a doc and a one-line pointer. If you are about to raise it, ask which of
    the two you have — and if it is the first, raise it and say in the note below what bought it.
    """
    #   247,023 -> 252,338 at the 2026-09-06 MERGE with master, and this is the one raise the
    #   docstring above says to make deliberately: master's own additions to the `core/` and
    #   `events/` rows (`run_identity.py`, `trust_gate.py`) plus its 99 commits' worth of rules,
    #   meeting this branch's. Both sides' bytes are rules an agent must not rediscover, which is
    #   the first of the two cases named above; not one byte of measurement was added by the merge.
    size = (ROOT / "CLAUDE.md").stat().st_size
    assert size <= 252_338, (
        f"CLAUDE.md grew to {size:,} bytes (the ratchet is 252,338). Every agent turn in this "
        "repository pays for it. Move the measurement into docs/ and leave a pointer, or raise "
        "the ratchet here and say what bought the bytes.")


def test_all_relative_markdown_links_resolve():
    # `.ipynb_checkpoints` is EXCLUDED, and not as tidiness: this repo is edited on a JupyterHub
    # box, where saving any doc mints `docs/guide/.ipynb_checkpoints/<name>-checkpoint.md`. Its
    # relative links resolve from one directory deeper, so every sibling link in it "breaks" — a red
    # suite for a file nobody publishes and nobody reads. The rest of the codebase already skips
    # this directory by name (`tools/reposcout.py::_SKIP_DIRS`,
    # `runtime/stage_identity.py::SKIP_DIRS`); this walker simply had not.
    files = [ROOT / "README.md", ROOT / "CLAUDE.md",
             *sorted(p for p in DOCS.rglob("*.md")
                     if ".ipynb_checkpoints" not in p.parts)]
    broken = []
    for source in files:
        text = source.read_text(encoding="utf-8-sig")
        for raw_target in _MARKDOWN_LINK.findall(text):
            target = raw_target.strip().split(maxsplit=1)[0].strip("<>")
            if (not target or target.startswith(("#", "http://", "https://", "mailto:"))):
                continue
            path_text = unquote(target.split("#", 1)[0].split("?", 1)[0])
            if not path_text:
                continue
            resolved = (source.parent / path_text).resolve()
            if not resolved.exists():
                broken.append(f"{source.relative_to(ROOT)} -> {target}")
    assert not broken, "broken relative Markdown link(s):\n  " + "\n  ".join(broken)


def test_readme_and_guide_name_only_real_cli_commands_and_cover_the_registry():
    sources = [ROOT / "README.md",
               *sorted(p for p in (DOCS / "guide").glob("*.md")
                       if ".ipynb_checkpoints" not in p.parts)]
    documented = set()
    for path in sources:
        documented.update(_LOOPLAB_COMMAND.findall(path.read_text(encoding="utf-8")))
    registered = _registered_command_names()
    assert len(registered) >= 40 and len(documented) >= 40, (
        "command inventories must remain non-vacuous")
    assert not documented - registered, (
        f"maintained docs name unknown command(s): {sorted(documented - registered)}")
    assert not registered - documented, (
        f"registered command(s) missing from README/user guide: {sorted(registered - documented)}")


def test_the_examples_map_names_every_example_and_the_demo_runs_offline(tmp_path, monkeypatch):
    """doc 74 EB-07/EB-03: `examples/README.md` is the one place that says which example needs a
    model, so every runnable file in `examples/` must have its row; and `examples/demo.yaml` is the
    offline demo every entry page points at, so it must finish with NO flag and NO model."""
    readme = (ROOT / "examples" / "README.md").read_text(encoding="utf-8")
    files = sorted(p.name for p in (ROOT / "examples").iterdir()
                   if p.is_file() and p.suffix in {".json", ".yaml", ".yml"})
    seeds = [name for name in files if name.startswith("speculation_gate_seed_")]
    missing = [name for name in files if f"`{name}`" not in readme and name not in seeds]
    assert not missing, f"examples/README.md has no row for: {missing}"
    assert seeds and "`speculation_gate_seed_0.json`" in readme
    from typer.testing import CliRunner
    from looplab.cli import app
    import shutil
    shutil.copy(ROOT / "examples" / "demo.yaml", tmp_path / "demo.yaml")
    monkeypatch.chdir(tmp_path)            # the file's `out: runs/demo` is relative to the cwd
    result = CliRunner().invoke(app, ["run", "demo.yaml"])
    assert result.exit_code == 0, result.output
    assert "finished=True" in result.output and "nodes=6 evaluated=6" in result.output

    # The documented NEXT step — `looplab init`, then `looplab run looplab.yaml` — must start a run of
    # its own. The scaffold used to write `out: runs/demo`, the demo's directory: it reopened the
    # finished demo and appended its nodes to the demo's log (code review, reproduced).
    demo_log = (tmp_path / "runs" / "demo" / "events.jsonl").read_bytes()
    assert CliRunner().invoke(app, ["init", "--kind", "quadratic"]).exit_code == 0
    mine = CliRunner().invoke(app, ["run", "looplab.yaml", "--backend", "toy", "--max-nodes", "2"])
    assert mine.exit_code == 0, mine.output
    assert "reopening" not in mine.output, mine.output
    assert (tmp_path / "runs" / "demo" / "events.jsonl").read_bytes() == demo_log


def test_core_task_examples_load_and_optional_real_examples_are_explicit():
    from looplab.adapters.tasks import load_task_file as load_task   # a USER's file, not a snapshot

    examples = sorted((ROOT / "examples").glob("*task*.json"))
    assert len(examples) >= 15, "the example inventory unexpectedly became vacuous"
    for path in examples:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("kind") == "mlebench_real":
            assert "competition" in payload
            continue  # loading needs the documented optional mlebench package + prepared data
        task = load_task(path)
        assert task is not None, f"{path.name} did not produce a TaskAdapter"


def test_architecture_ledger_has_one_current_status_per_finding_and_exact_rollup():
    text = (DOCS / "25-architecture-modularity-review-2026-08-01.md").read_text(
        encoding="utf-8")
    all_ids = re.findall(r"^#### ([A-Z]{2}-\d{2})\b", text, re.M)
    statuses = _FINDING.findall(text)
    assert len(all_ids) == len(set(all_ids)) == 188
    assert len(statuses) == 188, "every finding heading must carry exactly one disposition"
    counts = Counter(status for _, status in statuses)
    # The tally is DERIVED, never pinned — changed 2026-08-19. It used to be four literals
    # (`147/39/2/0`) asserted here, and CLAUDE.md's "open-item index" section names that as the
    # counter-example that decided the whole convention: closing a finding meant editing a TEST's
    # constants, so the guard made closing a finding MORE expensive than leaving it open. A status
    # guard that penalises closing is how 39 PARTIALLY RESOLVED findings sat unre-derived for
    # eleven days. What is worth guarding is that the doc's human-facing rollup AGREES with its own
    # headings, and that the inventory has not silently lost a finding — both derived, so closing a
    # finding is one edit to the heading plus one to the sentence it is a summary of.
    assert set(counts) <= {"RESOLVED", "PARTIALLY RESOLVED", *_ROLLUP_DEFERRED, "OPEN"}
    summary = re.search(
        r"Status totals: (\d+) resolved, (\d+) partially resolved, (\d+) deferred, "
        r"(\d+) open \((\d+) total\)", text)
    assert summary, "the ledger must carry a `Status totals:` rollup sentence"
    derived = (counts.get("RESOLVED", 0), counts.get("PARTIALLY RESOLVED", 0),
               sum(counts.get(status, 0) for status in _ROLLUP_DEFERRED),
               counts.get("OPEN", 0), len(statuses))
    assert tuple(map(int, summary.groups())) == derived, (
        "the ledger's `Status totals:` sentence disagrees with its own finding headings: "
        f"sentence says {summary.groups()}, headings derive {derived}")


def test_current_user_docs_have_no_hidden_review_handoffs():
    current = [
        ROOT / "README.md",
        ROOT / "CLAUDE.md",
        DOCS / "00-INDEX.md",
        DOCS / "22-agent-parallelism-2026-07-19.md",
        DOCS / "23-hypothesis-card-kanban-2026-07-20.md",
        DOCS / "24-ui-phase3-validation.md",
        DOCS / "27-agent-system-mega-review-2026-08-09.md",
        DOCS / "28-deep-research-sota-roadmap-2026-08-10.md",
        DOCS / "29-operator-backlog-2026-08-11.md",
        *sorted((DOCS / "guide").glob("*.md")),
    ]
    stale = []
    for path in current:
        text = path.read_text(encoding="utf-8-sig")
        if "<!-- CODEX AGENT:" in text or "<!-- CLAUDE REVIEW" in text:
            stale.append(str(path.relative_to(ROOT)))
    assert not stale, f"hidden review handoff(s) remain in current docs: {stale}"
    maintained = "\n".join(path.read_text(encoding="utf-8-sig") for path in current)
    assert "looplab governance" not in maintained
    stale_agent_copy = [
        "fall back to the LLM developer",
        "fall back to the in-house LLM Developer",
        "one LLM identity",
        "one identity across stages",
        "from `--kind`/`--set` alone",
        "boss plans + launches",
        "boss launches a run",
    ]
    assert not [claim for claim in stale_agent_copy if claim in maintained]
    assert "unified control facade" in maintained
    assert "boss proposes → operator launches" in maintained
    assert "`--set` only changes engine settings" in maintained


def test_load_bearing_source_comments_match_current_identity_and_replay_contracts():
    """Guard exact phrases that previously outlived the behavior they described."""
    from tests._source_scan import iter_sources

    source = "\n".join(text for _path, text in iter_sources())
    stale_claims = [
        "1 card = 1 hypothesis",
        "Never mutated except by `replay.fold`",
        "the engine is the sole writer of events.jsonl",
        "Replay — the single source of truth",
        "Audit-only: the allow is recorded",
        "back to the in-house LLM Developer",
        "typically the in-house",
        "fallback is LLM anyway",
        "One identity, replay",
        "--kind/--set",
        "boss launches a run",
    ]
    assert not [claim for claim in stale_claims if claim in source]
    # The one POSITIVE phrase is a docstring, so the docstring is what is read: anywhere in
    # `novelty.py`'s text, a comment carrying the sentence satisfied it (review 2026-09-22, TST-05).
    from looplab.engine.novelty import NoveltyGateMixin

    assert "This is a behavioral admission decision" in (
        NoveltyGateMixin._graded_novelty_precheck.__doc__ or "")


def test_the_package_map_names_each_package_exactly_once():
    """Two rows for one package is invisible, and it silently reverted a fix for 2.7 days.

    CLAUDE.md's package map is the first thing every coding agent reads, and its rows are 3-26 KB
    long, so they are EDITED BY SPLICING text into them. A splice lands in whichever row it matches
    first. On 2026-08-13 a conflict was resolved by keeping both sides of four rows, and on
    2026-08-14 a fifth; the engine row's PRE-FIX copy became the one a reader meets first, so
    `a8d43b50`'s correction of two false statements (that a `metric_salvaged` node can NEVER become
    champion — `metric_salvage_repair` is the exception, default on; and that `widths.py` holds ONE
    rule — it holds two) was reverted for every reader while still present further down. The
    asymmetry was total: `per_experiment_gpu_budget` appeared only in the corrected copy and
    `occupancy_due` only in the stale one, so neither was simply newer. 52 commits touched this file
    in the 2.7 days it lived and none noticed, because nothing looked.

    Deliberately keyed on the PATH cell alone. It cannot see a unique row with wrong content (the
    `trust/` row credits redaction to it while `core/redact.py` owns it — a different defect,
    recorded in the backlog), and it is not meant to: this asserts the one property whose violation
    is undetectable by reading, since both copies look correct in isolation.
    """
    rows = re.findall(r"^\| (`looplab/[^`]*`) \|", (ROOT / "CLAUDE.md").read_text(encoding="utf-8"),
                      re.M)
    assert rows, "the package map has no `looplab/...` rows — the table moved or its shape changed"
    duplicated = sorted(name for name, n in Counter(rows).items() if n > 1)
    assert not duplicated, (
        f"{duplicated} appear more than once in CLAUDE.md's package map. Two rows for one package "
        "means a reader — and a splice — takes whichever comes first, and the other copy's content "
        "is invisible. Merge them into one row rather than adding a second.")


# The number-words the three surfaces below spell out. Short on purpose: a registry that outgrew
# this map would be a registry whose enumerations should stop being written by hand at all.
_COUNT_WORDS = {8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve", 13: "thirteen",
                14: "fourteen", 15: "fifteen", 16: "sixteen", 17: "seventeen"}


def _table_cells(line: str):
    """The cells of one markdown table row, or None when the line is not one.

    Split on BARE pipes only: a `\\|` is an escaped literal (`min \\| max`) and a pipe inside a
    code span is data, not a column edge — mis-counting either turns a correct row into a finding
    and teaches the reader to widen the guard.
    """
    s = line.strip()
    if not s.startswith("|"):
        return None
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, buf, in_code, escaped = [], [], False, False
    for ch in s[1:]:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            buf.append(ch)
            continue
        if ch == "`":
            in_code = not in_code
        if ch == "|" and not in_code:
            cells.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    cells.append("".join(buf))
    return cells


def test_every_guide_table_row_has_the_columns_its_header_declares():
    # RAW docstring: the incident it quotes contains `\``, which is not a Python escape. An unknown
    # escape is preserved with its backslash, so the text is unchanged either way — but it is a
    # DeprecationWarning today, a SyntaxWarning from 3.12 and an error later, and the suite's own
    # warning summary is where a real one has to stay visible.
    r"""A row with an EXTRA cell loses it — silently, and exactly where a reader needs it.

    Markdown renders a row against the header's column count and DROPS the overflow. The
    `hide_empty_tools` row landed in llm-and-agents.md's two-column "Setting | What it adds" table
    as three cells (`| key | \`false\` | Stop ADVERTISING ... |`), so the only place that guide
    explained the setting rendered as the single word `false` and the whole explanation was thrown
    away by the renderer. `mkdocs build --strict` does not warn: the table is well-formed, it just
    means something else. Nothing in the suite could see it, because every check on that guide reads
    the SOURCE, where the text is still present.

    Only whole guide pages are scanned, and only against their own header — this is a shape rule,
    not a content one.
    """
    problems = []
    for path in sorted((DOCS / "guide").glob("*.md")):
        width = None
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            cells = _table_cells(line)
            if cells is None:                       # a non-row ends the table
                width = None
                continue
            if width is None:                       # the header decides the column count
                width = len(cells)
                continue
            joined = "".join(cells).strip()
            if joined and set(joined) <= set("-: "):        # the `|---|---|` separator
                continue
            if len(cells) != width:
                problems.append(
                    f"{path.relative_to(ROOT)}:{number} has {len(cells)} cells in a "
                    f"{width}-column table (the renderer keeps {width}): {line.strip()[:110]}")
    assert not problems, (
        "markdown table rows whose extra cells are dropped when rendered:\n  "
        + "\n  ".join(problems))


def test_every_failure_reason_surface_names_all_of_them():
    """The three places that ENUMERATE `FAILURE_REASONS`, derived from the registry.

    This is the repo's most-repeated documentation defect and it has now recurred inside its own
    fix. The list is written out in prose three times; each time a reason is added, all three go
    stale, and each correction so far has been a hand-count of a hand-list:

      * 2026-08-13 — concepts.md said "eight" and omitted `diverged`/`stalled`/`needs_failed`;
      * 2026-08-14 — a merge left BOTH generations of that bullet in place, one naming eleven and
        one naming eight;
      * 2026-08-20 (`2933423c`) — the count was corrected to "twelve" and the LIST left at eleven,
        so the sentence miscounted its own enumeration. `not_learning` had been in the registry
        since `364cef55` the previous day, and `50ab168e` edited the settings row that omits it
        without noticing.

    `tests/test_config_docs_sync.py` cannot catch any of this: it asserts every `Settings` field is
    NAMED somewhere in configuration.md and never reads a DEFAULT — which CLAUDE.md's docs-sync rule
    explicitly requires to be correct ("every `Settings` field must have a row with the CORRECT
    default"). The settings table's own row for `inline_repair_reasons` prints that default as a
    JSON array, so here it is parsed and compared to the tuple.

    Additive-only by construction: adding a reason fails this until the three surfaces name it, and
    nothing here penalises REMOVING one.
    """
    from looplab.core.models import FAILURE_REASONS

    # The two doc surfaces describe REPAIR eligibility, so they are checked against the repairable
    # subset — the registry gained its first non-repairable member on 2026-08-21
    # (`rules_violation`), and a guard that kept demanding the whole registry would have forced the
    # guide to claim a repair that does not happen.
    from looplab.core.models import NON_REPAIRABLE_REASONS, REPAIRABLE_REASONS

    reasons = list(REPAIRABLE_REASONS)
    word = _COUNT_WORDS.get(len(reasons))
    assert word, f"REPAIRABLE_REASONS has {len(reasons)} members — extend _COUNT_WORDS"
    # The REGISTRY's own size, which is a different number from the eligible one as soon as any
    # member is non-repairable — and the two being different is exactly what let a surface keep
    # saying "ALL <eligible-count> FAILURE_REASONS" after the registry grew past it.
    registry_word = _COUNT_WORDS.get(len(FAILURE_REASONS))
    assert registry_word, f"FAILURE_REASONS has {len(FAILURE_REASONS)} members — extend _COUNT_WORDS"
    problems = []

    # 1. The settings table's DEFAULT cell, parsed as the JSON array it is printed as.
    config = (DOCS / "guide" / "configuration.md").read_text(encoding="utf-8")
    row = [line for line in config.splitlines() if line.startswith("| `inline_repair_reasons`")]
    assert len(row) == 1, "the inline_repair_reasons settings row moved or was duplicated"
    arrays = re.findall(r"`(\[\"crash\"[^`]*\])`", row[0])
    assert len(arrays) == 1, "the inline_repair_reasons row no longer prints its default as an array"
    documented = json.loads(arrays[0])
    if documented != reasons:
        problems.append(
            f"docs/guide/configuration.md `inline_repair_reasons` default is {documented} but "
            f"`core/models.py::FAILURE_REASONS` is {reasons}")

    # 2. The concepts bullet: a spelled count AND the members it then lists.
    concepts = (DOCS / "guide" / "concepts.md").read_text(encoding="utf-8")
    # `\s+` on the tail anchor, not a literal space: this bullet is a wrapped markdown paragraph, and
    # "mechanical three" straddled the line break the day two branches wrapped it differently. A
    # registry-derivation check that a REFLOW can redden teaches "re-wrap until green", which is the
    # opposite of what it is for — the rule is about which reasons are named, never about where the
    # line ends.
    bullet = re.search(r"\*\*(any but one|every one but two)\*\* of the (\w+) `FAILURE_REASONS`"
                       r"(.{0,600}?)mechanical\s+three", concepts, re.S)
    assert bullet, "the concepts.md inline-repair bullet moved — re-derive this check"
    # The EXCEPTION count is a claim too, and it went stale the same way the others did: the phrase
    # read "any but one" until `canary_timeout` became the second non-repairable reason (doc 69
    # 69.10), so it is derived from the registry like the two counts beside it.
    except_phrase = {1: "any but one", 2: "every one but two"}.get(len(NON_REPAIRABLE_REASONS))
    assert except_phrase, (f"NON_REPAIRABLE_REASONS has {len(NON_REPAIRABLE_REASONS)} members — "
                           "extend the phrase table and this regex")
    if bullet.group(1) != except_phrase:
        problems.append(f"docs/guide/concepts.md says {bullet.group(1)!r} of FAILURE_REASONS is "
                        f"repairable, but {len(NON_REPAIRABLE_REASONS)} are not: "
                        f"{except_phrase!r}")
    # The count word here is the REGISTRY's, not the eligible subset's ("any but one OF the N"),
    # and it was matched as a bare `\w+` — i.e. not checked at all. A surface that names a count
    # has to name the right one, which is the whole rule this test exists for.
    if bullet.group(2).lower() != registry_word:
        problems.append(f"docs/guide/concepts.md says FAILURE_REASONS has "
                        f"{bullet.group(2)!r} members, not {registry_word!r}")
    missing = [r for r in reasons if f"`{r}`" not in bullet.group(3)]
    # ...and the exception has to be NAMED, right after the list it is an exception to. A bullet
    # that says "any but one" without saying which one is worse than the miscounts this guard was
    # written for: the reader now knows there is a rule they have not been told.
    for excluded in NON_REPAIRABLE_REASONS:
        if f"`{excluded}`" not in concepts[concepts.index("mechanical"):][:800]:
            problems.append(f"docs/guide/concepts.md excludes {excluded} from repair without "
                            f"naming it beside the list")
    if missing:
        problems.append(f"docs/guide/concepts.md's inline-repair list omits {missing}")

    # 3. The process diagram (CLAUDE.md: stale diagram is a bug, in the SAME change).
    #
    # BOTH counts, and the exclusion BY NAME — the same three obligations the concepts.md half
    # above carries, because this surface is the one that got them wrong. When the registry gained
    # `rules_violation` the diagram kept saying "ALL FOURTEEN FAILURE_REASONS": the eligible count
    # was still fourteen, so a check that read only the count word stayed GREEN while the sentence
    # around it had become false — `FAILURE_REASONS` was fifteen and "ALL" of it was no longer the
    # default. A count word is not the claim; the claim is the whole phrase, so the phrase is what
    # is derived here. `ALL` is refused outright while any member is non-repairable, in the text
    # rather than through the count, because that is the word that made the sentence a lie.
    diagram = (DOCS / "infographic" / "agent-architecture.html").read_text(encoding="utf-8")
    claim = re.search(r"reasons = [^·(]*?FAILURE_REASONS by default", diagram)
    assert claim, "the diagram's inline-repair block moved — re-derive this check"
    if NON_REPAIRABLE_REASONS and re.search(r"\bALL\b", claim.group(0)):
        problems.append(
            f"the process diagram claims ALL of FAILURE_REASONS are repairable by default, but "
            f"{list(NON_REPAIRABLE_REASONS)} are not: {claim.group(0)!r}")
    block = re.search(r"reasons = (\w+) of the (\w+) FAILURE_REASONS by default(.{0,500}?)"
                      r"inline_repair_reasons narrows it", diagram, re.S)
    if block is None:
        # An unparseable claim is only tolerated when the sentence has ALREADY been convicted
        # above — otherwise the block genuinely moved and this check has to be re-derived rather
        # than silently skipped.
        assert problems, "the diagram's inline-repair block moved — re-derive this check"
    else:
        eligible, registry, listed = block.group(1).lower(), block.group(2).lower(), block.group(3)
        if eligible != word:
            problems.append(f"the process diagram says {eligible!r} reasons are eligible, "
                            f"not {word!r}")
        if registry != registry_word:
            problems.append(f"the process diagram says FAILURE_REASONS has {registry!r} members, "
                            f"not {registry_word!r}")
        missing = [r for r in reasons if r not in listed]
        if missing:
            problems.append(f"the process diagram's inline-repair list omits {missing}")
        for excluded in NON_REPAIRABLE_REASONS:
            if excluded not in listed:
                problems.append(f"the process diagram excludes {excluded} from repair without "
                                "naming it beside the list")

    assert not problems, (
        "FAILURE_REASONS surfaces disagree with the registry — update them in the SAME change as "
        "the registry (CLAUDE.md docs-sync rule):\n  " + "\n  ".join(problems))


# THE AGENT GUIDE'S BYTE BUDGET (doc 52 row 20). `CLAUDE.md` is read on EVERY agent turn: at 260,266
# bytes on 2026-09-06 it was about 60k tokens — 29 % of a 200k window before a single file was
# read — and 75 % of it was package-map narrative whose measurements are also recorded in the
# numbered docs and the module docstrings. The rules stayed; the stories moved, verbatim, to doc 53.
# The budget is a CEILING with headroom for rules, not a target: a rule added here costs a line,
# a story added here costs the budget, and the remedy is doc 53 or a docstring, never the ceiling.
CLAUDE_MD_MAX_BYTES = 100_000
_NARRATIVES = DOCS / "64-agent-guide-narratives-2026-09-06.md"


def test_the_agent_guide_stays_under_its_byte_budget():
    size = len((ROOT / "CLAUDE.md").read_bytes())
    assert size <= CLAUDE_MD_MAX_BYTES, (
        f"CLAUDE.md is {size:,} bytes, over the {CLAUDE_MD_MAX_BYTES:,}-byte budget every agent turn pays "
        f"for. Keep the RULE here and move the measurement / incident / alternatives to "
        f"{_NARRATIVES.name} or the module docstring — do not raise the budget.")


def test_the_archived_narratives_still_cover_every_package_map_row():
    """The archive is what made the budget honest: every row the guide keeps has its full story
    there, one `### <path>` section per row, so a compact row is a pointer and not a deletion."""
    rows = re.findall(r"^\| (`(?:looplab/[^`]*|ui/)`) \|", (ROOT / "CLAUDE.md").read_text(encoding="utf-8"), re.M)
    assert rows, "the package map has no rows"
    archive = _NARRATIVES.read_text(encoding="utf-8")
    missing = [path for path in rows if f"### {path}\n" not in archive]
    assert not missing, f"package-map rows with no archived narrative section: {missing}"
    assert "## Engine invariants (the full account)" in archive
    assert "## Conventions and traps (the full account)" in archive


def test_the_engine_row_states_the_real_mixin_count():
    """The package map calls `Engine` "N mixins" and then lists ~35 modules, most of which are not
    mixins. The number said twenty-one while `Engine.__bases__` held twenty — and CLAUDE.md's own
    rule for exactly this shape is "the count comes from the parser, never a person". Derived here
    so the sentence cannot drift again without a red test."""
    import re

    from looplab.engine.orchestrator import Engine

    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8-sig")
    stated = re.search(r"and (\d+) mixins:", claude)
    assert stated, "the engine row no longer states a mixin count — restate it or drop this guard"
    assert int(stated.group(1)) == len(Engine.__bases__), (
        f"CLAUDE.md says {stated.group(1)} mixins; `Engine.__bases__` holds "
        f"{len(Engine.__bases__)}")
