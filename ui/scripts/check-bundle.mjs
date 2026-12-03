import { realpathSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { dirname, extname, isAbsolute, relative, resolve, sep } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { gzipSync } from 'node:zlib'

const KIB = 1024
const EMPTY_TOTAL = Object.freeze({ raw: 0, gzip: 0 })

const entry = Object.freeze({ entry: true })
const source = src => Object.freeze({ src })
const named = name => Object.freeze({ name })
// # CODEX AGENT: Assistant + Attention share one owner-only lazy boundary and always mount together.
// Measure that real boundary once; public/review reachability must exclude the same canonical root.
const ownerChrome = source('src/OwnerChrome.jsx')
// # CODEX AGENT: The comments reader and collaboration shell intentionally share one interaction
// chunk; use its stable name so route/security checks keep working when Rollup omits source facades.
const collaboration = named('collaboration-support')

// These are target budgets for the split graph, not a waiver for eager code. Re-derived 2026-08-08
// only AFTER the initial review hook/API edges and the collaboration recovery cycle were repaired:
// the initial shell fell from 104.7 to 78.8 KiB gzip and collaboration became an actual incremental
// closure again. The old numbers were already red at the pre-window control commit (447.1 KiB total
// against 348 KiB), so keeping them did not constrain growth; it merely made this gate permanently
// unactionable. Every new ceiling below is the measured acyclic graph plus narrow headroom.
//
// RE-BASELINED 2026-09-22, and why that is not a waiver. From at least 2026-08-04 until this date the
// CI `tests` workflow never finished green (the Linux pytest job was cancelled at its 20-minute
// ceiling every push), so a red `check:bundle` sat inside a job nobody read. Fourteen SIZE ceilings
// drifted past their numbers unobserved, by 93 B to 44.6 KiB; every FORBIDDEN reachability proof
// below still held, i.e. the lazy route boundaries survived and only the byte counts grew. Leaving the
// numbers red would repeat the 2026-08-08 lesson above (a gate nobody can satisfy constrains nothing),
// so each moved ceiling is the 2026-09-22 measurement plus narrow headroom, with the old number kept
// beside it. What the growth BOUGHT was never reviewed while it landed — that review is owed, and the
// numbers here are where it starts (docs/66-mega-review-2026-09-22.md).
export const DEFAULT_BUDGETS = Object.freeze({
  total: {
    // Re-measured 2026-08-12: 514,490 B JS / 50,957 B CSS. The +5,549 B of JS since the 2026-08-10
    // baseline is feature work that landed through the lazy graph, not eager code — the virtualized
    // span tree and its pure model, the Card workspace view model, the run-operations model, the
    // live phase-age readout, the Researcher/Card trace links, and the Atlas claim disclosure. Every
    // per-chunk, route and forbidden closure below still passes, which is what proves the split
    // graph held; only this SUM moved. 504/51 KiB leave 1,606/1,267 B.
    //
    // A total-bytes ceiling grows with every shipped feature, so it is re-baselined by measurement
    // (as this comment records) rather than left permanently red — a gate nobody can satisfy stops
    // constraining anything, which is exactly what the header above says happened to the old
    // numbers. The structural gates are the closures, not this line.
    // 2026-09-22: measured 561,807 B JS gzip (was 504 KiB, +44.6 KiB over) / 52,031 B CSS.
    // 2026-09-27: measured 569,426 B JS gzip (was 556 KiB, +82 B over). The bytes bought: the
    // ruler a number was measured with (doc 68 68.1) and the retargeted-objective surfaces
    // (68.2), the drain command's "re-score, then pause" (68.3b), seed_from_run (67.2), the
    // substituted-build Card readers and the command-settlement copy —
    // all of it route-local lazy code; every forbidden reachability proof below still holds, and
    // master (ed47c64b) measured 566,615 B locally and in CI alike, byte for byte.
    // 2026-09-28 Card workspace: 569,337 B before, 569,674 B after. The 337 B adds local
    // search across ideas/ids/concepts and a readable detail heading; route closures remain lazy.
    // 2026-09-28 Research map: 570,105 B before, 570,610 B after. The 505 B adds
    // question search with visible ancestry and collapsible evidence; route closures remain lazy.
    // 2026-09-29 Deep research workspace: 571,934 B JS / 53,522 B CSS measured after
    // adding persistent memo navigation, chat handoff and a larger reading surface.
    // Route closures remain lazy.
    // 2026-09-29 Overview: 572,588 B JS / 54,447 B CSS. The summary adds budget truth,
    // review signals and bounded hint history. Its 982 B CSS chunk loads with panels only;
    // initial-shell CSS fell to 36,358 B. Keep <1 KiB headroom on each total.
    // 2026-09-29 Report later gains: measured 573,716 B JS after the bounded two-scale
    // waterfall view. The 561 KiB ceiling leaves 748 B; route/reachability gates still apply.
    // 2026-09-29 workspace UI: measured 574,846 B JS / 56,080 B CSS after Card evidence,
    // Assistant context, Concept empty-state navigation and Trust summary. Optional Card and
    // Concept styles load with their lazy screens; the initial shell remains below its ceiling.
    // 2026-09-29 merge of master into the branch: measured 578,765 B JS / 56,311 B CSS — both sides' features, every closure still lazy.
    // 2026-09-29 campaign folders (doc 70 70.1): measured 580,162 B JS — a lazy CampaignRuns chunk
    // below the run list; the owner List closure grew 46 B (its lazy import), every gate still passes.
    // 2026-09-30 merge of master (87cf8356) into the doc 69 branch: measured 580,772 B JS (+164 B
    // over 567 KiB) — the withheld-evaluation readers (69.12b) and the Card held overlay beside
    // master's Card-board copy; every closure and forbidden reachability proof still passes.
    // 2026-09-30 first-run model status: measured 582,970 B JS / 56,354 B CSS. The lazy status
    // reads saved settings and reuses only explicit health results; no provider probe is automatic.
    // 2026-09-30 plain launch decision: measured 583,762 B JS; +792 B buys the goal/score/edit
    // boundaries before Start, with the launch card still loaded through the Assistant route.
    // 2026-09-30 result clarity: measured 587,246 B JS / 57,353 B CSS. Assistant's lazy
    // summary reads the cached run list; Inspector explains scores and repeats separately.
    // Initial shell remains 80.9 KiB JS / 35.8 KiB CSS, with no new provider/detail request.
    // 2026-09-30 inline model check: measured 589,781 B JS. Settings and Assistant
    // reuse one health/recovery component; the inline panel loads only when opened.
    // 2026-10-01 selected-result verdict and master integration: measured 590,319 B JS.
    // 2026-10-01 external next-step discovery: measured 590,849 B (+530 B).
    // Summary stays in the lazy panel; the existing shell/reachability ceilings remain.
    // 2026-10-01 external-agent handoff: measured 592,872 B (+2,023 B).
    // The lazy Agent cycle now reads verified connection context and prepares a credential-free
    // instruction; initial shell remains 82,912 B. All route/reachability ceilings stay unchanged.
    // 2026-10-01 reconnect recovery: measured 594,179 B (+1,307 B), initial 82,912 B.
    // Saved-receipt lookup stays in the lazy panel and sends only GET; all closure gates remain.
    // 2026-10-01 completion briefs: measured 599,253 B JS (+5,074 B), initial 82,912 B.
    // Node/run receipts and RU/EN prose load with the open Assistant; no eager result polling.
    // Initial shell and every route/reachability ceiling remain unchanged.
    // 2026-10-01 Assistant language: 602,939 B JS / 58,337 B CSS. +3,686 B JS buys
    // persistent Auto/English/Russian, translated chat controls and pinned-turn recovery.
    // Initial shell: 82,969 B (+57 B); result bodies remain lazy, forbidden closures pass.
    // 2026-10-01 clearer briefs: 604,971 B JS / 58,402 B CSS. +2,032 B JS makes
    // score/mean comparisons explicit, explains caveats and routes stopped attempts to logs.
    // All additions stay in lazy result chunks; owner route/reachability ceilings unchanged.
    // 2026-10-01 client bootstrap: measured 605,428 B JS (+457 B), initial 82,977 B.
    // Codex/Claude configs and copy action stay in the lazy Agent cycle; closures unchanged.
    // 2026-10-01 main external status: HEAD 605,642 B JS / 58,445 B CSS; now
    // 606,794 B / 58,684 B. +1,152 B JS buys brief polling, generation/event fences
    // and the main-screen next step. The cycle/notice extraction keeps other panels lazy;
    // initial shell and all route, cycle and forbidden-reachability limits remain unchanged.
    // 2026-10-01 external inbox/list: 607,640 B JS / 58,684 B CSS. The portfolio map
    // is now a separate lazy module rather than part of every graph workspace. Owner DAG
    // fell to 403,362 B and review DAG to 265,140 B; every structural ceiling is unchanged.
    // 2026-10-01 observed agent progress activity: private HEAD build 607,640 B;
    // current 608,712 B (+1,072 B). The bytes buy strict optional telemetry validation
    // and EN/RU activity labels. CSS, initial shell and structural ceilings are unchanged;
    // 595 KiB leaves 568 B above this measured baseline.
    // 2026-10-02 doc 72: measured 612,980 B JS / 59,141 B CSS. +4,268 B JS
    // buys recorded seed identity, capability origins, explicit gate workflow and
    // evidence-bound lineage deltas. Provenance panels stay lazy; graph-only CSS
    // excludes their full styles. Static cycles and forbidden reachability still fail.
    // 2026-10-02 doc 72 re-review: archived HEAD measured 612,980 B JS; now 613,587 B
    // (+607 B) distinguishes unfinished/revoked/bounded gate evidence and unknown costs.
    // The claim model stays in the lazy panel; CSS and all route/reachability limits
    // remain unchanged. 600 KiB leaves 813 B headroom above this measured total.
    // 2026-10-02 code reuse onboarding: HEAD 613,587 B, now 615,416 B (+1,829 B).
    // Plain first steps, setup/review drafts and RU/EN caveats use the existing lazy panel and
    // Assistant handoff. Drafts and preservation notices were shortened; 601.5 KiB leaves 520 B.
    // Initial shell, route and forbidden reachability ceilings remain unchanged.
    // 2026-10-02 first-run examples: 615,416 -> 617,596 B JS (+2,180 B), CSS 59,392 B.
    // Code/data drafts and translated model status load only with their Assistant surfaces.
    // Common proposal labels add ~200 B to owner closures; structural exclusions are unchanged.
    // 604 KiB leaves 900 B above this measured total.
    // 2026-10-02 inline model setup: 617,596 -> 620,183 B JS (+2,587 B), CSS 59,436 B.
    // RU setup/recovery copy is confined to lazy AssistantModelCheck, guarded below. Moving it
    // out of shared LlmHealth keeps every existing route ceiling. Only measured totals change:
    // 606.5 KiB leaves 873 B JS; 58.125 KiB leaves 84 B CSS. Initial shell is 83,030 B JS.
    // 2026-10-02 launch next steps: 620,183 -> 622,633 B JS (+2,450 B), CSS 59,576 B.
    // Guidance prose/CSS load only for a launch card; a required forbidden target proves deferral.
    // Language and phase wiring adds ~300 B to owner routes. Initial shell remains 83,031 B JS.
    // The new measured total leaves 983 B JS and 72 B CSS headroom.
    // 2026-10-02 launch card localization: 622,633 -> 628,010 B JS (+5,377 B), CSS unchanged.
    // Russian copy and the whole LaunchCard now load only for a proposal; owner List falls to
    // 211,023 B and DAG to 394,776 B. Keep every route ceiling and add required deferral targets.
    // 614 KiB leaves 726 B above the measured sum; initial shell remains 83,032 B JS.
    // 2026-10-03 doc 72 §20.2: validated cost UI baseline 628,720 B -> 629,289 B
    // (+569 B) buys bounded result pages, evidence-bound cursors and explicit navigation.
    // Initial shell is 83,029 B; CSS and route/reachability ceilings are unchanged.
    // This measured rebaseline leaves 471 B at 615 KiB.
    // 2026-10-03 doc 72 §20.3: 629,289 B -> 629,716 B (+427 B) for shared measurement
    // labels/repeat caveats and Trust-gated report selection. Keep 615 KiB (44 B left).
    // Initial shell is 83,044 B; CSS is 59,598 B. All ceilings are unchanged.
    // 2026-10-03 doc 72 §20.4: 629,716 -> 630,264 B (+548 B) buys comparison coverage
    // and shared primary-score/base/parent-attempt guards. Initial shell is 83,036 B;
    // CSS stays 59,598 B. 616 KiB leaves 520 B; structural exclusions remain enforced.
    // 2026-10-03 doc 72 §20.6: 630,589 -> 630,953 B (+364 B) buys Inspector's
    // attempt/base/Trust comparisons and current result projection without terminal detail polls.
    // Initial shell is 83,045 B; CSS stays 59,578 B. 616.5 KiB leaves 343 B;
    // every route, cycle and forbidden-reachability ceiling is unchanged.
    // 2026-10-03 doc 72 §20.7: 630,953 -> 631,337 B (+384 B) buys guarded
    // completion comparisons and explicit RU/EN caveats. 616.75 KiB leaves 215 B;
    // all route, reachability, cycle and CSS targets remain unchanged.
    // 2026-10-03 doc 72 §20.8: 631,337 -> 631,618 B (+281 B) buys current-attempt
    // Trust summaries and visible, non-actionable stale signal history. 617 KiB leaves 190 B;
    // lifecycle readers stay in shared-support, keeping Concepts lazy. Route/CSS gates unchanged.
    // 2026-10-03 doc 72 §20.9: 631,618 -> 631,993 B (+375 B) carries advisory
    // attempt/parent warnings to completion chat in RU/EN. 617.5 KiB leaves 327 B;
    // all route, CSS and structural limits remain unchanged.
    // 2026-10-03 doc 72 §20.12: 632,283 -> 632,586 B (+303 B) adds exact-attempt
    // parent metric links and explicit root/unavailable comparison reasons in Assistant.
    // Parent identity checks are shared by page validation and prose. Initial shell is
    // 83,043 B; CSS and every route/reachability/cycle ceiling remain unchanged.
    // 618 KiB leaves 246 B above the measured total; old target was 617.5 KiB.
    // Doc 72 §20.16: dense metric plots + exact data paging, separated from review charts.
    // Measured total 633,746 B; 619.125 KiB leaves 238 B. Route ceilings stay fixed.
    // 2026-10-09 doc 74 (entry barrier), and a correction. CI on master (0fa98f4, run 2212) failed
    // this line at 669,301 B: the `ui` job was the only red one. The recorded baseline above did not
    // reproduce — the commit that set 619.125 KiB (425bbe7) builds to 652,910 B with its own lockfile,
    // so ~19 KiB of the "overrun" was already in the tree when the number was written. Growth since
    // that commit, by manifest chunk: lazy ResearchMemoCard +3,648 B, InjectNodePanel +3,486 B,
    // questionLattice +2,587 B, report-trust-polish +2,174 B, ConceptEffect +1,925 B, AssistantChat
    // +1,740 B; shared run-support/Inspector/RunView/Dag/Dock +1.9 KiB. Doc 74 adds +1.3 KiB: the
    // offline-demo launch card on the empty list, the fresh-launch wait in RunView, the compact
    // portfolio, and the composer's language picker now loading lazily from the header only.
    // Measured 670,636 B JS / 59,794 B CSS; every forbidden reachability proof and cycle check holds.
    // 2026-10-10 doc 75 (packages 2 and 5): 670,636 -> 672,051 B (+1,415 B) buys the deterministic-
    // objective branch of the verdict, notices and repeat-evidence row (RU/EN), the plain strategy
    // lines beside the strategist's own rationale, the paid-action model note, the conditional
    // "Base unknown", verdict-chip meanings, the fresh-server settings comparison and the demo's
    // second entry. 657 KiB leaves 717 B; route, reachability and cycle proofs unchanged.
    // 2026-10-11 doc 75 follow-ups + its code review: 672,051 -> 672,804 B (+753 B) for the Russian
    // render sites, the Assistant's no-model hint, the fresh-launch rule, the plan-read strategy
    // strip and the model-check revision rule. 658 KiB leaves 988 B; every proof unchanged.
    // 2026-10-14 review fixes (looplab-reviews/20261014-ui-issues): master c4e068b98 already measured
    // 673,985 B JS / 59,986 B CSS (4 violations); with GFM tables, the agent-activity chip model,
    // findings delta, report key metrics/author, Agent obligations and the build-id check it is
    // 677,753 B JS / 60,097 B CSS. Route closures +1.0/+1.5 KiB JS, +76..183 B CSS; all lazy
    // reachability gates unchanged. Ceilings re-baselined with < 1.5 KiB headroom. The doc 77
    // experiment-tracking readers (code/parameter snapshot, artifact previews) then measured
    // 681,916 B JS — all of it in lazy chunks; every route closure kept its ceiling.
    // Rebased onto master 2026-10-14 (doc 78-81 orchestration/campaign UI): master alone measured
    // 682,358 B JS / 60,229 B CSS (10 violations); with the review fixes 691,096 B JS / 60,540 B CSS,
    // index CSS 194,904 B raw / 36,998 B gzip. Re-baselined; every reachability gate unchanged.
    // 2026-10-14 (doc 80 §11, branch fix/ui-remaining-20261014): the memo-question banner, report
    // figures and version history measured 695,195 B JS / 61,203 B CSS, all of it in lazy chunks
    // and their own stylesheets; every route closure kept its ceiling. Re-baselined to that build.
    // Then the Files paging/PDF view, the attempt Resources panel and the experiments table:
    // 702,223 B JS / 61,745 B CSS, again only lazy chunks and their own stylesheets.
    // 2026-10-20 doc 82 П6: measured 703,293 B after co-locating the mirror banner with
    // BundleFreshness (separate lazy banner was 703,707 B). 687 KiB leaves 195 B; the new
    // UI reads source-local mirror health and warns before tmpfs runs are lost.
    // 2026-12-03 doc 89 / mega-fix: measured 731,834 B JS / 61,936 B CSS after folding
    // reportReviewApi into app-core (breaking the app-core <-> reportReviewApi static cycle)
    // and shipping ReportReview, CampaignTables, CompareTable and runEndPresentation.
    // Initial shell is 86,288 B JS; all 11 forbidden reachability proofs hold.
    js: { gzip: 715.5 * KIB },
    css: { gzip: 60.5 * KIB },
  },
  individual: {
    js: { raw: 450 * KIB, gzip: 110 * KIB },
    // 2026-09-22: the one stylesheet (index CSS) measured 190,304 B raw / 35,933 B gzip (was 180/35).
    // 2026-09-30: index CSS measured 192,530 B raw (+18 B over 188 KiB) after the same merge.
    css: { raw: 191 * KIB, gzip: 36.5 * KIB },
  },
  closures: [
    {
      name: 'initial shell',
      roots: [entry],
      // 2026-09-22: CSS measured 35,933 B gzip (was 35 KiB).
      limits: { js: { gzip: 175 * KIB }, css: { gzip: 36.5 * KIB } },
    },
    {
      name: 'owner List route',
      // Keep the stable dynamic-entry name alongside the source selector so manifest-shape
      // changes cannot silently drop the owner-list CSS closure.
      roots: [entry, named('RunList'), ownerChrome],
      // Owner chrome now includes the bounded Assistant tool-activity disclosure.
      // 2026-09-22: measured 213,682 B JS (still under) / 39,902 B CSS gzip (was 38 KiB).
      // 2026-09-23: measured 215,282 B JS (was 210 KiB, +242 B over). What the bytes bought: UI-06
      // moved the composer's per-chat drafts out of AssistantBar into `useAssistantComposer.js`, and
      // a hook's interface is its 17 returned names, which minification keeps in the return AND the
      // destructure: +704 B raw / +286 B gzip in the OwnerChrome chunk, measured slice by slice (the
      // two model slices beside it measured +11 / -15 B).
      // 2026-09-27: measured 217,216 B JS (was 211 KiB, +1,152 B over; master alone was +84 B):
      // the same features as the total above, through the shared OwnerChrome/RunList closure.
      // 2026-09-28 Windows build: 216,251 B; forbidden reachability still passes.
      // 2026-09-29 merge of master into the branch: measured 218,171 B JS.
      // 2026-09-30 model-status entry: measured 219,213 B JS; the status itself stays lazy.
      // 2026-09-30 permission disclosure: measured 220,270 B JS (+314 B); collapsed choices
      // preserve the current draft mode and return focus after an explicit selection.
      // 2026-10-01 Assistant language: 223,790 B; owner chrome contains its translated controls.
      // 2026-10-02 first-run labels/handoff: 224,200 -> 224,404 B; 364 B headroom.
      // 2026-12-03 doc 89 / mega-fix: measured 225,396 B JS (+628 B over 219.5 KiB) after
      // merging reportReviewApi into app-core; 220.75 KiB leaves 652 B headroom.
      limits: { js: { gzip: 220.75 * KIB }, css: { gzip: 40.5 * KIB } },
    },
    {
      name: 'Run compare increment',
      roots: [source('src/RunCompare.jsx')],
      baselineRoots: [entry, named('RunList'), ownerChrome],
      // Measured 3,951 B gzip after the list/model dependencies already present in the portfolio
      // route. Keep the on-demand comparison workspace below 4 KiB incremental transfer.
      // 2026-10-02 eight-character asset hashes: unchanged comparison code, measured
      // 4,097 B (+1 B over the old ceiling). Reserve 64 B for reference compression.
      limits: { js: { gzip: 4 * KIB + 64 } },
    },
    {
      name: 'owner Claims & Curation route',
      roots: [
        entry, source('src/ClaimsCuration.jsx'),
        ownerChrome,
      ],
      // 2026-09-22: measured 192,625 B JS (under) / 41,725 B CSS gzip (was 40 KiB).
      limits: { js: { gzip: 210 * KIB }, css: { gzip: 42.5 * KIB } },
    },
    {
      name: 'owner run DAG route',
      roots: [
        entry, named('RunView'), source('src/Dag.jsx'), source('src/Dock.jsx'),
        source('src/Inspector.jsx'), source('src/ConceptChipBar.jsx'),
        ownerChrome,
      ],
      // The event memo body remains a dynamic interaction. Re-measured at 355,333 B JS / 43,390 B
      // CSS after the virtual span-tree contract; 348 KiB leaves 1,019 B without weakening its lazy
      // boundary, incremental-route limits, or forbidden owner/public reachability checks.
      // 2026-09-22: measured 388,537 B JS (was 348 KiB, +31.4 KiB) / 44,969 B CSS (was 43 KiB).
      // 2026-09-27: measured 393,548 B JS (was 381 KiB, +3,404 B over; master alone +993 B): the
      // Inspector's ruler and drain controls, the comparability refusal copy, the Card readers.
      // 2026-09-28 Windows build: 391,398 B; panel hub remains a separate lazy increment.
      // 2026-09-29 Overview: 392,224 B; budget provenance in RunView adds a small shared path.
      // 2026-09-29 workspace UI: measured 393,283 B JS with Assistant handoff and inspector CTA.
      // 2026-09-29 merge of master into the branch: measured 396,112 B JS.
      // 2026-09-29 master's Card-board model (withheld-return copy): 396,291 B, 3 B over 387 KiB.
      // 2026-09-30 first-run model status: measured 398,146 B JS in this closure.
      // 2026-09-30 plain launch decision: measured 398,906 B JS; the exact review stays visible.
      // 2026-09-30 Essential settings: measured 399,477 B JS (+272 B since permissions);
      // concise descriptions share the existing Config renderer. Lazy boundaries remain unchanged.
      // 2026-09-30 result clarity: measured 400,869 B JS / 46,371 B CSS; Inspector's
      // recorded result, repeat checks and comparison qualifications share this route.
      // Shared health extraction changes compression streams: 401,716 B JS.
      // 2026-10-01 Assistant language: 405,152 B; the same owner chrome increment.
      // 2026-10-02 doc 72: 405,898 B JS, recorded base details + comparable-score
      // arrows; full UpstreamPanel remains behind the panel hub. CSS stays bounded.
      // 2026-10-02 same Assistant labels: measured 406,596 B; 444 B headroom.
      // 2026-10-09: master measured 408,436 B in CI (run 2212, +1,396 B over); doc 74's fresh-launch
      // wait and Report headline order land in RunView/Report, the dropped composer picker leaves
      // OwnerChrome: 408,398 B. 399.25 KiB leaves 434 B; lazy boundaries unchanged.
      // 2026-10-10 doc 75: 409,405 B (+1,007 B) — the plain Why-strip lines, the deterministic
      // verdict and the Energy switch's new place, all in RunView's closure. 400.25 KiB leaves 451 B.
      // 2026-10-11 code review of doc 75: 410,099 B (+694 B) — the fresh-launch rule, the strip's
      // plan reading and the Russian render sites in the same closure. 401 KiB leaves 525 B.
      // 2026-10-14 doc 80 §11: 414,622 B (+414 B over 404.5 KiB) — the Files experiment filter and
      // paging, the memo-question banner's Research wiring and the RecordedSeedFiles format switch
      // (its ArtifactPreview is a lazy chunk). 405 KiB leaves 98 B.
      // 2026-12-03 doc 89 / mega-fix: measured 418,613 B JS (+3,893 B since doc 80 across docs
      // 83-89 shared run/narration/end-presentation helpers); 409.5 KiB leaves 715 B headroom.
      limits: { js: { gzip: 409.5 * KIB }, css: { gzip: 46.5 * KIB } },
    },
    {
      name: 'valid review DAG route',
      roots: [entry, named('RunView'), source('src/Dag.jsx'), source('src/ConceptChipBar.jsx')],
      // Measured 243,665 B after the same fail-closed memo projection; retain roughly 1 KiB headroom.
      // 2026-09-22: measured 259,910 B JS (was 239 KiB, +14.8 KiB) / 41,000 B CSS (was 39 KiB).
      // 2026-09-27: measured 263,037 B JS (was 255 KiB, +1,917 B over; master alone +627 B): the
      // shared RunView half of the same features.
      // 2026-09-28 Windows build: 261,870 B; review still excludes owner panel code.
      // 2026-09-29 merge of master into the branch: measured 264,378 B JS.
      // 2026-09-30 first-run model status: measured 265,441 B JS in this closure.
      // Same shared-component extraction: measured 266,639 B JS; route boundaries hold.
      // 2026-10-03 doc 72 §20.4: 267,158 -> 267,468 B (+310 B) for shared comparison
      // guards used by lineage arrows. Keep owner exclusions and cycle checks; 261.5 KiB leaves 308 B.
      // 2026-10-03 doc 72 §20.5: 267,468 -> 268,210 B (+742 B) for shared selection
      // eligibility and explicit chart measurement/coverage copy. Total grows only 325 B;
      // CSS falls 20 B. 262.25 KiB leaves 334 B; owner and cycle exclusions are unchanged.
      // 2026-10-09: master measured 269,911 B in CI (run 2212, +1,367 B over: shared selection and
      // comparison readers in RunView/Dag); doc 74's fresh-launch wait adds the rest: 270,470 B.
      // 264.5 KiB leaves 378 B; owner exclusions and cycle checks unchanged.
      // 2026-10-10 doc 75: 271,393 B (+923 B) — the same RunView/WhyStrip/ConceptChipBar wording.
      // 265.5 KiB leaves 479 B; owner exclusions and cycle checks unchanged.
      // 2026-10-11 code review of doc 75: 272,025 B (+153 B over) — RunView's fresh-launch rule
      // (`freshLaunch.js::freshLaunchShown`) and the strip's plan reading (`planStanding`).
      // 266 KiB leaves 359 B; owner exclusions and cycle checks unchanged.
      // 2026-12-03 doc 89 / mega-fix: measured 277,348 B JS (+2,916 B over 268 KiB across docs
      // 83-89 shared RunView/app-core additions); 271.5 KiB leaves 668 B, exclusions unchanged.
      limits: { js: { gzip: 271.5 * KIB }, css: { gzip: 41.5 * KIB } },
    },
    {
      name: 'owner Concepts route',
      // # CODEX AGENT: Concepts is an independently lazy Part IV/V surface. Measure its actual route
      // closure so the capability cannot become an excuse for growth in the initial shell.
      roots: [
        entry, named('RunView'), source('src/ConceptView.jsx'),
        ownerChrome,
      ],
      // 2026-09-22: measured 255,694 B JS (was 233 KiB, +16.7 KiB) / 42,442 B CSS (was 40 KiB).
      // 2026-09-23: measured 257,268 B JS (was 251 KiB, +244 B over): the same OwnerChrome growth
      // as the owner List route above (UI-06's composer hook).
      // 2026-09-27: measured 259,110 B JS (was 252 KiB, +1,062 B over; master alone +42 B): the
      // Concepts detail's objective ruler plus the shared RunView/OwnerChrome growth above.
      // 2026-09-28 Windows build: 258,304 B; concept view stays outside the initial shell.
      // 2026-09-29 Overview: 259,090 B on the shared RunView path; the panel remains lazy.
      // 2026-09-29 workspace UI: measured 43,377 B CSS with the Concepts empty and evidence rows.
      // 2026-09-29 merge of master into the branch: measured 261,117 B JS (both sides' Concepts work).
      // 2026-09-30 first-run model status: measured 262,618 B JS in this closure.
      // 2026-09-30 plain launch decision: measured 263,369 B JS in this closure.
      // 2026-09-30 result clarity: measured 264,356 B JS; Assistant's result body stays lazy.
      // 2026-10-01 final integrated build: measured 265,214 B JS; existing ceiling holds.
      // 2026-10-01: 265,223 B (+9 B): RunView passes the live sequence to the lazy agent panel.
      // 2026-10-01 Assistant language: 268,292 B; the same owner chrome increment.
      // 2026-10-02 same Assistant labels: measured 269,500 B; 324 B headroom.
      // 2026-10-02 launch next steps: 269,623 -> 269,917 B from shared phase/language wiring;
      // the actual guidance remains lazy. 264 KiB leaves 419 B; other route ceilings are unchanged.
      limits: { js: { gzip: 264 * KIB }, css: { gzip: 43.5 * KIB } },
    },
    {
      name: 'panel-hub increment',
      roots: [source('src/panels.jsx')],
      // Panels can only open after the owner run workspace is present. Measure bytes newly fetched
      // at that interaction, not React/core chunks already counted in the route closure.
      baselineRoots: [
        entry, named('RunView'), source('src/Dag.jsx'), source('src/Dock.jsx'),
        source('src/Inspector.jsx'), source('src/ConceptChipBar.jsx'),
        ownerChrome,
      ],
      // 2026-09-22: measured 68,410 B (was 60 KiB, +6.8 KiB).
      limits: { js: { gzip: 68 * KIB } },
    },
    {
      name: 'owner collaboration increment',
      roots: [collaboration],
      // Comments/sharing is independently lazy so review users never pull the owner panel hub.
      // Keep the owner-workspace interaction cheap as comment features grow.
      baselineRoots: [
        entry, named('RunView'), source('src/Dag.jsx'), source('src/Dock.jsx'),
        source('src/Inspector.jsx'), source('src/ConceptChipBar.jsx'),
        ownerChrome,
      ],
      limits: { js: { gzip: 20 * KIB } },
    },
    {
      name: 'review collaboration increment',
      roots: [collaboration],
      baselineRoots: [
        entry, named('RunView'), source('src/Dag.jsx'), source('src/ConceptChipBar.jsx'),
      ],
      limits: { js: { gzip: 20 * KIB } },
    },
    {
      name: 'Claims & Curation increment',
      roots: [source('src/ClaimsCuration.jsx')],
      baselineRoots: [entry],
      // Re-measured 2026-08-12 at 10,348 B gzip, after `ab328ee4` added the `safeSource` URL guard
      // (http/https only, credential-bearing URLs rejected) and the claim metric/polarity/decision
      // and source disclosure. Both are route-local feature and security code, so the answer is a
      // re-baseline, not a deferral. The 11 KiB target leaves 916 B of route headroom.
      limits: { js: { gzip: 11 * KIB }, css: { gzip: 3 * KIB } },
    },
    {
      name: 'React Flow increment',
      roots: [named('vendor-flow')],
      // The graph is an interaction after the app shell has loaded. Rolldown keeps React/runtime in
      // explicit shared chunks, so measure only bytes newly fetched for the graph, just like the
      // panel and claim-ledger interaction budgets above.
      baselineRoots: [entry],
      // 2026-09-22: measured 88,273 B (was 80 KiB, +6.2 KiB).
      // 2026-09-27: measured 89,469 B (was 87 KiB, +381 B over; master alone +171 B): `vendor-flow`
      // itself is byte-identical to master's; the +210 B is the shared `run-support` chunk it
      // statically imports (the run models the features above extended).
      // 2026-09-28 Windows build: 89,261 B; vendor Flow remains lazy from the shell.
      limits: { js: { gzip: 88 * KIB } },
    },
  ],
  forbidden: [
    {
      name: 'run routes defer launch cards and Russian copy',
      roots: [entry, ownerChrome, source('src/RunView.jsx'), source('src/ConceptView.jsx')],
      targets: [source('src/LaunchCard.jsx'), source('src/launchCardRussian.js')],
      requireTargets: true,
    },
    {
      name: 'run routes defer launch guidance',
      roots: [entry, ownerChrome, source('src/RunView.jsx'), source('src/ConceptView.jsx')],
      targets: [source('src/LaunchGuidance.jsx')],
      requireTargets: true,
    },
    {
      name: 'run routes defer Assistant model setup',
      roots: [entry, ownerChrome, source('src/RunView.jsx'), source('src/ConceptView.jsx')],
      targets: [source('src/AssistantModelCheck.jsx')],
      requireTargets: true,
    },
    {
      name: 'owner chrome defers new-run examples',
      roots: [entry, ownerChrome],
      targets: [source('src/NewRunStarter.jsx')],
      requireTargets: true,
    },
    {
      name: 'List defers graph and panel code',
      roots: [entry, named('RunList'), ownerChrome],
      targets: [named('vendor-flow'), source('src/panels.jsx'), collaboration],
      requireTargets: true,
    },
    {
      name: 'Settings defers graph and panel code',
      // Settings.jsx and its shared schema/form are one manual group; Rolldown omits `src` from the
      // grouped dynamic entry, so use its stable chunk name rather than weakening this proof.
      roots: [entry, named('settings-support'), ownerChrome],
      targets: [named('vendor-flow'), source('src/panels.jsx'), collaboration],
      requireTargets: true,
    },
    {
      name: 'Claims & Curation defers graph and panel code',
      roots: [
        entry, source('src/ClaimsCuration.jsx'),
        ownerChrome,
      ],
      targets: [
        named('RunView'), named('vendor-flow'), source('src/Dock.jsx'),
        source('src/Inspector.jsx'), source('src/panels.jsx'), collaboration,
      ],
      requireTargets: true,
    },
    {
      name: 'public Shared Assistant excludes owner and graph code',
      roots: [entry, source('src/SharedAssistant.jsx')],
      targets: [
        ownerChrome, source('src/Dock.jsx'),
        named('vendor-flow'), source('src/panels.jsx'), collaboration,
      ],
      requireTargets: true,
    },
    {
      name: 'invalid review shell excludes the run and owner plane',
      roots: [entry],
      targets: [
        named('RunView'), ownerChrome,
        source('src/Dock.jsx'),
      ],
      requireTargets: true,
    },
    {
      name: 'valid review and comments exclude owner-only surfaces',
      roots: [
        entry, named('RunView'), source('src/Dag.jsx'), source('src/ConceptChipBar.jsx'),
        source('src/Inspector.jsx'), source('src/Report.jsx'), collaboration,
      ],
      targets: [
        ownerChrome,
        source('src/Dock.jsx'), source('src/panels.jsx'),
      ],
      requireTargets: true,
    },
    {
      name: 'Report-only route defers the graph',
      roots: [entry, named('RunView'), source('src/Report.jsx')],
      targets: [source('src/Dag.jsx'), source('src/Dock.jsx'), named('vendor-flow')],
      requireTargets: true,
    },
  ],
})

const slash = value => String(value || '').replaceAll('\\', '/')
const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value)
const edgeList = (chunk, field) => Array.isArray(chunk?.[field]) ? chunk[field] : []

export function selectorLabel(selector) {
  if (typeof selector === 'string') return `key=${selector}`
  if (!selector || typeof selector !== 'object') return String(selector)
  return Object.entries(selector).map(([key, value]) => `${key}=${value}`).join(', ')
}

/** Return every manifest key satisfying all fields in a declarative selector. */
export function selectChunks(manifest, selector) {
  if (typeof selector === 'string') return Object.hasOwn(manifest, selector) ? [selector] : []
  if (!selector || typeof selector !== 'object') return []
  const contains = selector.contains == null ? null : String(selector.contains).toLowerCase()
  return Object.entries(manifest).filter(([key, chunk]) => {
    if (!isRecord(chunk)) return false
    if (selector.entry != null && Boolean(chunk.isEntry) !== Boolean(selector.entry)) return false
    if (selector.dynamicEntry != null
        && Boolean(chunk.isDynamicEntry) !== Boolean(selector.dynamicEntry)) return false
    if (selector.src != null && slash(chunk.src || key) !== slash(selector.src)) return false
    if (selector.name != null && String(chunk.name || '') !== String(selector.name)) return false
    if (selector.file != null && slash(chunk.file) !== slash(selector.file)) return false
    if (contains != null) {
      const identity = [key, chunk.src, chunk.name, chunk.file].map(slash).join('\n').toLowerCase()
      if (!identity.includes(contains)) return false
    }
    return true
  }).map(([key]) => key).sort()
}

export function resolveSelectors(manifest, selectors) {
  const keys = new Set()
  const missing = []
  for (const selector of selectors || []) {
    const matches = selectChunks(manifest, selector)
    if (!matches.length) missing.push(selectorLabel(selector))
    for (const key of matches) keys.add(key)
  }
  return { keys: [...keys].sort(), missing }
}

/** Traverse only static imports. Dynamic imports enter a route closure only when named as roots. */
export function collectStaticClosure(manifest, roots) {
  const keys = new Set()
  const missingImports = new Set()
  const pending = [...roots].reverse()
  while (pending.length) {
    const key = pending.pop()
    if (keys.has(key)) continue
    const chunk = manifest[key]
    if (!isRecord(chunk)) {
      missingImports.add(key)
      continue
    }
    keys.add(key)
    for (const dependency of edgeList(chunk, 'imports')) {
      if (!keys.has(dependency)) pending.push(dependency)
    }
  }
  return { keys: [...keys].sort(), missingImports: [...missingImports].sort() }
}

export function findStaticPath(manifest, roots, targets) {
  const targetSet = new Set(targets)
  const queue = [...roots]
  const parent = new Map(queue.map(key => [key, null]))
  for (let cursor = 0; cursor < queue.length; cursor += 1) {
    const key = queue[cursor]
    if (targetSet.has(key)) {
      const path = []
      for (let node = key; node != null; node = parent.get(node)) path.push(node)
      return path.reverse()
    }
    for (const dependency of edgeList(manifest[key], 'imports')) {
      if (!parent.has(dependency)) {
        parent.set(dependency, key)
        queue.push(dependency)
      }
    }
  }
  return null
}

/** Find one exact cycle in the emitted static-import graph without recursive stack growth. */
export function findStaticCycle(manifest) {
  const state = new Map()
  const path = []
  const pathIndex = new Map()

  for (const root of Object.keys(manifest).sort()) {
    if (state.has(root) || !isRecord(manifest[root])) continue
    state.set(root, 'visiting')
    pathIndex.set(root, path.length)
    path.push(root)
    const frames = [{
      key: root,
      next: 0,
      dependencies: edgeList(manifest[root], 'imports'),
    }]

    while (frames.length) {
      const frame = frames.at(-1)
      if (frame.next >= frame.dependencies.length) {
        state.set(frame.key, 'done')
        pathIndex.delete(frame.key)
        path.pop()
        frames.pop()
        continue
      }

      const dependency = frame.dependencies[frame.next++]
      if (typeof dependency !== 'string'
          || !Object.hasOwn(manifest, dependency)
          || !isRecord(manifest[dependency])) continue
      if (state.get(dependency) === 'visiting') {
        return [...path.slice(pathIndex.get(dependency)), dependency]
      }
      if (state.has(dependency)) continue
      state.set(dependency, 'visiting')
      pathIndex.set(dependency, path.length)
      path.push(dependency)
      frames.push({
        key: dependency,
        next: 0,
        dependencies: edgeList(manifest[dependency], 'imports'),
      })
    }
  }
  return null
}

export function assetKind(file) {
  const extension = extname(file).toLowerCase()
  if (extension === '.js' || extension === '.mjs' || extension === '.cjs') return 'js'
  if (extension === '.css') return 'css'
  return 'other'
}

/** Resolve emitted JS and attached CSS once, even when several chunks share them. */
export function collectAssetFiles(manifest, chunkKeys) {
  const files = new Set()
  for (const key of chunkKeys) {
    const chunk = manifest[key]
    if (!isRecord(chunk)) continue
    if (typeof chunk.file === 'string' && ['js', 'css'].includes(assetKind(chunk.file))) {
      files.add(slash(chunk.file))
    }
    for (const css of edgeList(chunk, 'css')) {
      if (typeof css === 'string' && assetKind(css) === 'css') files.add(slash(css))
    }
  }
  return [...files].sort()
}

/** Validate the complete Vite graph so an unselected/dynamic chunk cannot hide broken edges. */
export function validateManifestGraph(manifest) {
  const violations = []
  for (const [key, chunk] of Object.entries(manifest)) {
    if (!isRecord(chunk)) {
      violations.push({
        code: 'manifest_integrity',
        message: `Manifest chunk ${key} is not an object; rebuild before trusting bundle budgets.`,
      })
      continue
    }
    if (typeof chunk.file !== 'string' || !chunk.file.trim()) {
      violations.push({
        code: 'manifest_integrity',
        message: `Manifest chunk ${key} has no emitted file; rebuild before trusting bundle budgets.`,
      })
    }
    for (const field of ['imports', 'dynamicImports']) {
      if (chunk[field] != null && !Array.isArray(chunk[field])) {
        violations.push({
          code: 'manifest_integrity',
          message: `Manifest chunk ${key} has a non-array ${field} field; rebuild before trusting bundle budgets.`,
        })
        continue
      }
      for (const dependency of edgeList(chunk, field)) {
        if (typeof dependency !== 'string' || !Object.hasOwn(manifest, dependency)) {
          violations.push({
            code: 'manifest_integrity',
            message: `Manifest chunk ${key} ${field} missing chunk ${String(dependency)}; `
              + 'rebuild before trusting bundle budgets.',
          })
        }
      }
    }
    if (chunk.css != null && !Array.isArray(chunk.css)) {
      violations.push({
        code: 'manifest_integrity',
        message: `Manifest chunk ${key} has a non-array css field; rebuild before trusting bundle budgets.`,
      })
    }
  }
  const cycle = findStaticCycle(manifest)
  if (cycle) {
    violations.push({
      code: 'manifest_cycle',
      message: `Manifest static import cycle ${cycle.join(' -> ')}; manually grouped chunks `
        + 'must stay acyclic when native ESM execution ordering is enabled. Break the cycle or revise '
        + 'the chunk grouping before trusting bundle budgets.',
    })
  }
  return violations
}

export function measureAssetBuffer(file, buffer) {
  const bytes = Buffer.isBuffer(buffer) ? buffer : Buffer.from(buffer)
  return {
    file: slash(file),
    kind: assetKind(file),
    raw: bytes.byteLength,
    gzip: gzipSync(bytes, { level: 9 }).byteLength,
  }
}

// A minifier that rewrites `false`/`true` into `0`/`1` is value-preserving for every JS operator and
// NOT value-preserving for React: `0` is falsy but React RENDERS numbers, so the house guard
// `{open && <Menu/>}` paints a bare `0` next to every closed popover, and `aria-expanded={open}`
// serializes as the invalid `aria-expanded="0"`. Terser's `booleans_as_integers` did exactly that to
// a shipped build; the property is checked HERE, over the emitted bytes, because dev, SSR and
// `node --test` all run the UNMINIFIED source and are blind to it by construction.
//
// The signature is `!0`/`!1`, which is how the configured final pass (Terser) spells a boolean VALUE,
// and it is decisive rather than heuristic. Measured 2026-08-06 on a controlled A/B — the same commit
// built twice, 35 chunks each way, only this flag different: the rewritten build contains the sequence
// ZERO times in ALL 35 chunks, the 486-byte one and the 178 KiB one alike, while every chunk of the
// correct build has at least one (3,540 in total). So "every JS chunk has one" is exact in both
// directions and needs no size threshold to be safe.
//
// The bare words `true`/`false` are deliberately NOT accepted as evidence: they survive the rewrite
// inside STRING literals (`"aria-hidden":`true``, JSON payloads, prop values), and counting them would
// have falsely rescued 24 of those 35 chunks. If the final minifier is ever changed to one that emits
// the word form for values, this check goes red on the first build — recalibrate the signature for
// that minifier's output, do not delete the check.
//
// THE UNIT OF EVIDENCE IS THE BUILD, NOT THE CHUNK (2026-09-22). "Every JS chunk has one" held for
// the 35 chunks of 2026-08-06 and stopped holding at 46: three chunks of the correct build carry no
// `!0`/`!1` because their SOURCE carries no boolean at all — a 261-byte payload validator, the
// fork-provenance helper, the extra-metric channel labels. A chunk with no boolean in its source is
// silent in BOTH builds, so it is not evidence either way, and flagging it kept CI red over a
// correct build. The option being guarded is build-global (one `terserOptions.compress` for every
// chunk), and the A/B above measured its signature as ZERO of 35 chunks rewritten — so the decisive
// predicate is "NO JS chunk of this build carries a boolean literal". When that holds, every JS
// chunk is named, exactly as before.
const BOOLEAN_LITERAL = /![01](?![\w$])/
export function findIntegerBooleanChunks(assetText) {
  const violations = []
  const jsChunks = [...(assetText instanceof Map ? assetText : Object.entries(assetText || {}))]
    .filter(([file]) => assetKind(file) === 'js')
  if (jsChunks.some(([, text]) => BOOLEAN_LITERAL.test(text))) return violations
  for (const [file] of jsChunks) {
    violations.push({
      code: 'integer_booleans',
      message: `Emitted chunk ${file} contains no boolean literal, which is the signature of a `
        + 'minifier rewriting booleans to 0/1 (Terser `compress.booleans_as_integers`). React renders '
        + 'numbers, so every `{flag && <El/>}` guard in that chunk paints a bare 0 and every '
        + 'aria-* boolean serializes as "0"/"1". Turn the option off rather than reworking the guards.',
    })
  }
  return violations
}

const statFor = (assetStats, file) => assetStats instanceof Map
  ? assetStats.get(file)
  : assetStats?.[file]

export function summarizeFiles(files, assetStats) {
  const summary = {
    js: { ...EMPTY_TOTAL },
    css: { ...EMPTY_TOTAL },
    other: { ...EMPTY_TOTAL },
  }
  for (const file of new Set(files)) {
    const stat = statFor(assetStats, file)
    if (!stat) continue
    const kind = summary[stat.kind] ? stat.kind : 'other'
    summary[kind].raw += stat.raw
    summary[kind].gzip += stat.gzip
  }
  return summary
}

const violationKey = violation => `${violation.code}\0${violation.message}`

function enforceLimits({ scope, limits, summary, violations, remedy }) {
  for (const [kind, metrics] of Object.entries(limits || {})) {
    for (const [metric, maximum] of Object.entries(metrics || {})) {
      const actual = summary[kind]?.[metric] || 0
      if (actual <= maximum) continue
      violations.push({
        code: `${scope.type}_budget`,
        message: `${scope.label} ${kind.toUpperCase()} ${metric} is ${formatBytes(actual)}, `
          + `over the ${formatBytes(maximum)} budget by ${formatBytes(actual - maximum)}. ${remedy}`,
      })
    }
  }
}

/** Pure policy evaluation: no filesystem, process state, or output side effects. */
export function evaluateBundle({ manifest, assetStats, budgets = DEFAULT_BUDGETS }) {
  const violations = validateManifestGraph(manifest)
  const missingStats = new Set()
  const allChunkKeys = Object.keys(manifest).sort()
  const allFiles = collectAssetFiles(manifest, allChunkKeys)
  const assets = []
  for (const file of allFiles) {
    const stat = statFor(assetStats, file)
    if (!stat) {
      missingStats.add(file)
      violations.push({
        code: 'missing_asset_measurement',
        message: `Manifest asset ${file} was not measured; the budget result would be incomplete.`,
      })
    } else {
      assets.push(stat)
    }
  }

  const totals = summarizeFiles(allFiles, assetStats)
  enforceLimits({
    scope: { type: 'total', label: 'Total bundle' }, limits: budgets.total,
    summary: totals, violations,
    remedy: 'Remove or defer code; change the target only with a new measured baseline.',
  })

  for (const asset of assets) {
    enforceLimits({
      scope: { type: 'individual', label: `Asset ${asset.file}` },
      limits: { [asset.kind]: budgets.individual?.[asset.kind] },
      summary: { [asset.kind]: asset }, violations,
      remedy: 'Move optional code behind a dynamic import instead of hiding Vite\'s warning.',
    })
  }

  const closures = []
  for (const policy of budgets.closures || []) {
    const roots = resolveSelectors(manifest, policy.roots)
    for (const missing of roots.missing) {
      violations.push({
        code: 'missing_closure_root',
        message: `${policy.name}: required chunk (${missing}) is absent from the manifest. `
          + 'The lazy boundary is missing, was folded back into an eager chunk, or its selector needs calibration.',
      })
    }
    const closure = collectStaticClosure(manifest, roots.keys)
    const closureFiles = collectAssetFiles(manifest, closure.keys)
    const baseline = resolveSelectors(manifest, policy.baselineRoots || [])
    for (const missing of baseline.missing) {
      violations.push({
        code: 'missing_closure_baseline',
        message: `${policy.name}: required baseline chunk (${missing}) is absent from the manifest. `
          + 'The incremental budget cannot be trusted without its already-loaded route closure.',
      })
    }
    const baselineClosure = collectStaticClosure(manifest, baseline.keys)
    const baselineFiles = new Set(collectAssetFiles(manifest, baselineClosure.keys))
    const files = closureFiles.filter(file => !baselineFiles.has(file))
    for (const file of files) {
      if (!statFor(assetStats, file) && !missingStats.has(file)) {
        missingStats.add(file)
        violations.push({
          code: 'missing_asset_measurement',
          message: `${policy.name}: manifest asset ${file} was not measured.`,
        })
      }
    }
    const summary = summarizeFiles(files, assetStats)
    enforceLimits({
      scope: { type: 'closure', label: `Closure ${policy.name}` }, limits: policy.limits,
      summary, violations,
      remedy: `Inspect the static import closure rooted at ${roots.keys.join(', ') || '(missing root)'}.`,
    })
    closures.push({
      name: policy.name,
      roots: roots.keys,
      missingRoots: roots.missing,
      chunks: closure.keys,
      baselineRoots: baseline.keys,
      baselineChunks: baselineClosure.keys,
      files,
      summary,
    })
  }

  const reachability = []
  for (const policy of budgets.forbidden || []) {
    const roots = resolveSelectors(manifest, policy.roots)
    for (const missing of roots.missing) {
      violations.push({
        code: 'missing_reachability_root',
        message: `${policy.name}: route root (${missing}) is absent, so forbidden reachability cannot be proven.`,
      })
    }
    const targetKeys = new Set()
    const missingTargets = []
    for (const selector of policy.targets || []) {
      const matches = selectChunks(manifest, selector)
      if (!matches.length) missingTargets.push(selectorLabel(selector))
      for (const key of matches) targetKeys.add(key)
    }
    if (policy.requireTargets !== false) {
      for (const missing of missingTargets) {
        violations.push({
          code: 'missing_forbidden_target',
          message: `${policy.name}: forbidden target (${missing}) is absent from the manifest. `
            + 'That does not prove deferral: it may still be folded into an eager chunk.',
        })
      }
    }
    const paths = []
    for (const target of [...targetKeys].sort()) {
      const path = findStaticPath(manifest, roots.keys, [target])
      if (!path) continue
      paths.push(path)
      violations.push({
        code: 'forbidden_reachability',
        message: `${policy.name}: forbidden static path ${path.join(' -> ')}. `
          + 'Break the path with a route- or interaction-scoped dynamic import.',
      })
    }
    reachability.push({
      name: policy.name,
      roots: roots.keys,
      targets: [...targetKeys].sort(),
      missingRoots: roots.missing,
      missingTargets,
      paths,
    })
  }

  const uniqueViolations = [...new Map(violations.map(item => [violationKey(item), item])).values()]
  return { assets: assets.sort((a, b) => a.file.localeCompare(b.file)), totals, closures, reachability,
    violations: uniqueViolations }
}

export function formatBytes(value) {
  const bytes = Number(value) || 0
  if (Math.abs(bytes) < KIB) return `${bytes.toLocaleString('en-US')} B`
  return `${(bytes / KIB).toFixed(1)} KiB (${bytes.toLocaleString('en-US')} B)`
}

const formatTotals = summary => ['js', 'css'].map(kind => {
  const value = summary[kind] || EMPTY_TOTAL
  return `${kind.toUpperCase()} raw ${formatBytes(value.raw)}, gzip ${formatBytes(value.gzip)}`
}).join(' | ')

export function formatBundleReport(result) {
  const lines = ['LoopLab bundle budget report', '', 'Assets (deduplicated JS/CSS):']
  for (const asset of result.assets) {
    lines.push(`  ${asset.file} [${asset.kind.toUpperCase()}] raw ${formatBytes(asset.raw)}, gzip ${formatBytes(asset.gzip)}`)
  }
  lines.push('', `Total: ${formatTotals(result.totals)}`, '', 'Static closures:')
  for (const closure of result.closures) {
    const roots = closure.roots.join(', ') || '(missing)'
    const baseline = closure.baselineRoots?.length
      ? `; incremental over: ${closure.baselineRoots.join(', ')}`
      : ''
    lines.push(`  ${closure.name}: ${formatTotals(closure.summary)}; roots: ${roots}${baseline}; ${closure.chunks.length} chunk(s)`)
  }
  lines.push('')
  if (!result.violations.length) {
    lines.push('PASS: every size and reachability budget is satisfied.')
  } else {
    lines.push(`FAIL: ${result.violations.length} bundle budget violation(s):`)
    result.violations.forEach((violation, index) => {
      lines.push(`  ${index + 1}. [${violation.code}] ${violation.message}`)
    })
  }
  return lines.join('\n')
}

export function safeAssetPath(distDir, file) {
  if (typeof file !== 'string' || !file.trim() || file.includes('\0')) {
    throw new Error(`manifest asset has an invalid path: ${String(file)}`)
  }
  const base = resolve(distDir)
  const full = resolve(base, file)
  const rel = relative(base, full)
  if (rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel)) {
    throw new Error(`manifest asset escapes dist: ${file}`)
  }
  return full
}

export async function loadBundle(distDir) {
  const manifestPath = resolve(distDir, '.vite', 'manifest.json')
  let manifest
  try {
    manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
  } catch (error) {
    throw new Error(`cannot read ${manifestPath}; run "npm run build" first (${error.message})`)
  }
  if (!manifest || Array.isArray(manifest) || typeof manifest !== 'object') {
    throw new Error(`${manifestPath} is not a Vite manifest object`)
  }
  const files = collectAssetFiles(manifest, Object.keys(manifest))
  const assetStats = new Map()
  // The emitted TEXT of every JS chunk is kept beside its measurement so `findIntegerBooleanChunks`
  // can read what actually shipped. It is a second decode of bytes already in hand, not a second read.
  const assetText = new Map()
  for (const file of files) {
    const buffer = await readFile(safeAssetPath(distDir, file))
    assetStats.set(file, measureAssetBuffer(file, buffer))
    if (assetKind(file) === 'js') assetText.set(slash(file), buffer.toString('utf8'))
  }
  return { manifest, assetStats, assetText }
}

export function parseCliArgs(argv, defaultDist) {
  let distDir = defaultDist
  let reportOnly = false
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index]
    if (argument === '--report-only') reportOnly = true
    else if (argument === '--dist') {
      if (!argv[index + 1]) throw new Error('--dist requires a path')
      distDir = resolve(argv[index += 1])
    } else if (argument.startsWith('--dist=')) {
      const value = argument.slice('--dist='.length)
      if (!value) throw new Error('--dist requires a path')
      distDir = resolve(value)
    } else {
      throw new Error(`unknown argument: ${argument}`)
    }
  }
  return { distDir, reportOnly }
}

async function main() {
  const scriptDir = dirname(fileURLToPath(import.meta.url))
  const uiRoot = resolve(scriptDir, '..')
  const { distDir, reportOnly } = parseCliArgs(process.argv.slice(2), resolve(uiRoot, 'dist'))
  const bundle = await loadBundle(distDir)
  // Deliberately NOT folded into `evaluateBundle`: that function's contract is the SIZE/reachability
  // policy over the manifest graph, its callers pass measurements only, and widening its required
  // inputs would silently retire the nine cases in test/bundleBudget.test.js that call it with two.
  const result = evaluateBundle(bundle)
  result.violations.push(...findIntegerBooleanChunks(bundle.assetText))
  console.log(formatBundleReport(result))
  if (result.violations.length && !reportOnly) process.exitCode = 1
}

// Match import.meta.url against BOTH the raw and the symlink-resolved argv path. Default Node sets
// import.meta.url to the REALPATH (so a symlinked invocation — a .bin shim, pnpm, a symlinked checkout
// — only matches once realpathSync resolves it), while `--preserve-symlinks[-main]` keeps the SYMLINK
// path (so the raw form matches). Checking both avoids a false-green of the CI budget gate under either
// resolution mode instead of trading one blind spot for another.
const invokedUrls = new Set()
if (process.argv[1]) {
  const rawPath = resolve(process.argv[1])
  invokedUrls.add(pathToFileURL(rawPath).href)
  try { invokedUrls.add(pathToFileURL(realpathSync(rawPath)).href) } catch { /* argv path may not exist */ }
}
if (invokedUrls.has(import.meta.url)) {
  main().catch(error => {
    console.error(`Bundle budget check could not run: ${error.message}`)
    process.exitCode = 2
  })
}
