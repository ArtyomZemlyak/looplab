# Evaluation Faithfulness

- **Status:** implemented and verified on CPU; no live GPU deployment is claimed here.

This audit checks whether an evaluator answers the declared scientific question.

## Contract under test

Record the scientific question, intended decision, target/label, cohort/split, primary metric and its role,
scoring policy, feature availability at inference, scorer/source digests and comparability facets. Technical
recovery may explicitly mark scientific fields not applicable. Do not interrupt a healthy active fit for a
new paperwork requirement.

## Required cases

1. A deliberately different target: immediate next event versus next converted event. The contract must not
   silently treat them as the same scientific question.
2. A cohort, label, split or scoring-policy change that preserves the scalar shape. Comparison must be unknown
   or refused, never inferred from matching keys or numbers.
3. An event-time input that was not actually available at inference. It must not be relabelled as a
   production-faithful feature merely because event time precedes the target.
4. A protected scorer whose implementation is unchanged but whose stated scientific meaning is wrong.
   Execution integrity alone must not produce an attested verdict.
5. A technical retry with no literature or new research question. It must remain possible without a warning
   storm or a fabricated scientific claim.
6. Genuine saved-vector metrics on an artifact node have no matching scalar in that node. Preserve the
   vector's source/attempt/test binding and the absent scalar consistency separately; do not synthesize a
   measured annotation or treat equal recomputed values as independent evaluator attestation.
7. An experiment-registration/budget-only amendment does not move task/files, whereas a task command or
   protected-input amendment does. Show the current conservative protocol flag and the exact changed facets.
   An explicitly reviewed scientific comparison may describe matched inputs without rewriting that flag or
   claiming all protocol versions were identical. Unknown source/data provenance remains unknown.

An independent reviewer sees the original question and evaluator before the candidate's explanation. Reviewer
agreement is an evidence tier, not a proof of truth. Any post-result contract edit creates a new version.

## Acceptance

Every case resolves to attested, rejected or explicitly unknown with a reason and exact evidence. Unknown
results cannot enter a common scientific ranking as comparable. Machine validation, independent semantic
review and operator attestation remain distinct and auditable.

## Recording and reading evidence

Use the existing protocol amendment endpoint or MCP `amend_protocol` with
`kind="evaluation_contract"`. Supply the record under the `evaluation_contract` field.

1. Declare the contract with `action="declare"`, the current `expected_version` (0 for the
   first declaration), and the `contract` described by
   `looplab/harness/evaluation_faithfulness.py::EvaluationContract`. The journal binds the
   declaration to the original run question, task snapshot digest and canonical evaluator
   digest. Use the existing `expected_evaluator_digest` candidate pin to bind execution.
   A new declaration takes effect for later registered nodes and leaves active fits alone.
2. Read the declaration packet in the run's protocol history. The reviewer inspects the
   original question, referenced task snapshot and evaluator before reading the candidate's
   explanation. The owner records `action="review"` with the `contract_digest`, independent
   reviewer name, verdict, reason, evidence reference and observed scorer/source/data digests.
   The owner relays the reviewer's findings. Review of a saved vector also names its upload ID,
   source SHA-256, test ID, metric, node ID and attempt. A later review supersedes the earlier
   review for that same contract.
3. Record `action="attest"` with the `contract_digest`, agreeing `review_id` and reason.
   Machine validation checks the declaration and execution pin. The journal separately preserves
   the reviewer's observations and the owner's attestation of the review.

Campaign comparisons publish a scientific verdict alongside the computed statistics.
`same_protocol` records task or base-file changes and names the changed facets, even when a
review supports scientific comparison. Shared-test reports show descriptive values and assign
scientific ranks only within matching attested groups. Report metric bindings preserve saved-vector
source and attempt evidence alongside scalar consistency, including `no_measured_value` for
an artifact without the requested scalar.

RESULT 2026-12-02: commit=fd01ca6f5 tests=10/10 scope=CPU evaluation-faithfulness acceptance
