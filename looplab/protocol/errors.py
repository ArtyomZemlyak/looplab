"""Typed refusals shared across transports."""

from dataclasses import dataclass
from enum import StrEnum


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN_CAPABILITY = "FORBIDDEN_CAPABILITY"
    STALE_DRIVER_TERM = "STALE_DRIVER_TERM"
    STALE_CLAIM_REV = "STALE_CLAIM_REV"
    PROTOCOL_REV_CONFLICT = "PROTOCOL_REV_CONFLICT"
    IDEMPOTENCY_PAYLOAD_MISMATCH = "IDEMPOTENCY_PAYLOAD_MISMATCH"
    ISOLATION_UNENFORCEABLE = "ISOLATION_UNENFORCEABLE"
    ADMISSION_REFUSED = "ADMISSION_REFUSED"
    RESOURCE_BUSY = "RESOURCE_BUSY"
    LOCKBOX_EXHAUSTED = "LOCKBOX_EXHAUSTED"
    EMBARGO_ACTIVE = "EMBARGO_ACTIVE"
    EXECUTION_UNKNOWN = "EXECUTION_UNKNOWN"


HTTP_STATUS = {
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.FORBIDDEN_CAPABILITY: 403,
    ErrorCode.STALE_DRIVER_TERM: 409,
    ErrorCode.STALE_CLAIM_REV: 409,
    ErrorCode.PROTOCOL_REV_CONFLICT: 409,
    ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH: 409,
    ErrorCode.ISOLATION_UNENFORCEABLE: 412,
    ErrorCode.ADMISSION_REFUSED: 422,
    ErrorCode.RESOURCE_BUSY: 423,
    ErrorCode.LOCKBOX_EXHAUSTED: 423,
    ErrorCode.EMBARGO_ACTIVE: 423,
    ErrorCode.EXECUTION_UNKNOWN: 503,
}


@dataclass(frozen=True, slots=True)
class ErrorDetail:
    code: ErrorCode
    message: str
    retryable: bool = False
    guard_id: str | None = None
    evidence_ref: str | None = None
    owner_override: str | None = None


class ProtocolError(Exception):
    def __init__(
        self, code: ErrorCode, message: str, *, retryable: bool = False,
        guard_id: str | None = None, evidence_ref: str | None = None,
        owner_override: str | None = None,
    ) -> None:
        super().__init__(message)
        self.detail = ErrorDetail(code, message, retryable, guard_id, evidence_ref, owner_override)

    @property
    def code(self) -> ErrorCode:
        return self.detail.code

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]


def refuse_admission(guard_id: str, evidence_ref: str, message: str) -> ProtocolError:
    return ProtocolError(ErrorCode.ADMISSION_REFUSED, message, guard_id=guard_id, evidence_ref=evidence_ref)
