"""Route verification using explicit coverage and findings."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class VerificationStatus(StrEnum):
    NOT_RUN = "NOT_RUN"
    PARTIAL = "PARTIAL"
    ABSTAINED = "ABSTAINED"
    FAILED = "FAILED"
    CLEAN = "CLEAN"


class VerificationAction(StrEnum):
    VERIFY = "verify"
    COMPLETE = "complete"
    REVIEW = "review"
    REMEDIATE = "remediate"
    FINALIZE = "finalize"


@dataclass(frozen=True, slots=True)
class VerificationResult:
    status: VerificationStatus
    checked: int = 0
    expected: int = 0
    findings: tuple[str, ...] = ()


def route_after_verification(
    verification: VerificationResult | Mapping[str, object] | None,
) -> VerificationStatus:
    """Return CLEAN only after an affirmative, complete and finding-free run."""
    if verification is None:
        return VerificationStatus.NOT_RUN
    if isinstance(verification, Mapping):
        try:
            status = VerificationStatus(str(verification.get("status", "PARTIAL")).upper())
        except ValueError:
            return VerificationStatus.PARTIAL
        findings = verification.get("findings", ())
        if not isinstance(findings, (tuple, list)):
            return VerificationStatus.PARTIAL
        verification = VerificationResult(
            status,
            int(verification["checked"]) if type(verification.get("checked")) is int else 0,
            int(verification["expected"]) if type(verification.get("expected")) is int else 0,
            tuple(str(finding) for finding in findings),
        )
    try:
        status = VerificationStatus(verification.status)
    except ValueError:
        return VerificationStatus.PARTIAL
    if verification.findings or status == VerificationStatus.FAILED:
        return VerificationStatus.FAILED
    if status == VerificationStatus.CLEAN and (
        type(verification.checked) is not int or type(verification.expected) is not int
        or not 0 < verification.checked == verification.expected
    ):
        return VerificationStatus.PARTIAL
    return status


def next_action(status: VerificationStatus) -> VerificationAction:
    return {
        VerificationStatus.NOT_RUN: VerificationAction.VERIFY,
        VerificationStatus.PARTIAL: VerificationAction.COMPLETE,
        VerificationStatus.ABSTAINED: VerificationAction.REVIEW,
        VerificationStatus.FAILED: VerificationAction.REMEDIATE,
        VerificationStatus.CLEAN: VerificationAction.FINALIZE,
    }[status]
