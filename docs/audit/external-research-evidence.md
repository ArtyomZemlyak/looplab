# External Research Evidence Acceptance

- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

## Goal

Verify that a fresh external agent and a human can traverse a scientific campaign in both directions:

`question → card → experiment/arm → attempt/metric → claim → report`, and back from a report claim to the
actual code, test and measurement. Unknown and not-applicable are explicit and are never converted to zero or
success.

## Fixtures

1. Synthetic CPU campaign with two related scientific questions, one fit, one score-only arm, one negative
   result and one technical recovery. Use genuine existing command APIs and replay; no GPU or model call.
2. A production-sized read-only fixture containing long directions, many memos/reports, unclassified legacy
   nodes, extra metrics without a scalar and notices with and without dispositions. No historical record is
   rewritten to manufacture completeness.

## Checks

- Each applicable experiment names a question/card or a reason it is not applicable; retry inherits context
  rather than minting fake science.
- Every report metric binding resolves to the exact node/attempt, test/cohort/policy and available evidence;
  missing scalar does not hide present extra metrics and matching numbers alone do not prove comparability.
- Each material claim has source/code/result links and a declared evidence tier. A link or filled claim is
  not itself verification.
- Question cards, work kinds, reports and notice dispositions have concrete supported remediation and owner.
  Transient/historical notices remain unknown when no durable record exists.
- `notice_resolution` reflects the existing disposition journal and never states that no journal exists
  merely because no disposition was recorded.
- Bounded reads preserve omissions and continuation links; a new agent can resume without the full history.
- Engineering-only work may skip literature and a separate scientific question without a warning storm.
- Published source, a local unpublished fix, the deployed runtime and an accepted end-to-end result are
  separate facts. In particular, exercise job-role materialization and historical unknown roles on the actual
  tested revision; a green isolated test cannot certify production deployment.
- A deliberately unregistered upload arm refuses without deleting genuine outputs or changing the
  preregistration automatically. Metadata preflight is a separate capability under its own acceptance
  protocol; this graph check is not a second declaration of that item.

## Acceptance

The above graph is navigable in UI/API/export, old logs replay without fabricated fields, and the report
contains no contradictory source-health statement. Record actual coverage and each unresolved warning with a
reason. A quality score, auto-acknowledgement or new mandatory field alone does not pass this protocol.

## Result

RESULT 2026-12-02: commit=46772ed36 tests=3/3 scope=CPU campaign command API and replay, legacy read-only evidence and notice variants

- The campaign uses two direction Cards, a fit stage that writes weights, a score-only arm that consumes
  those weights, and a technical retry of the same node. The protected scorer recorded a paired
  loss increase of 1 over eight synthetic cases. The report links the refuted claim to the exact code
  diff, terminal event and test receipt. Withdrawing an attempt marks the claim and report stale.
- The legacy fixture pages 57 memos and 206 reports, follows the original long-direction reference,
  distinguishes a missing scalar from recorded auxiliary metrics, and checks the same notice journal
  with and without a disposition for the current generation. The refused upload leaves the saved
  outputs and preregistration byte-identical.
- Historical job roles and unrecorded notice dispositions remain unknown because the sources lack
  those records. Historical protocol comparability remains unknown because the matching numeric
  values carry no common protocol receipt. Technical recovery needs no literature or separate
  question. The tested worker package digest comes from the CPU terminal receipts. Source publication
  and deployment require their own evidence.

The report and research-map UI regression tests also exercise the forward report link and the reverse
code, result and source links. See `tests/test_external_research_evidence_acceptance.py`.
