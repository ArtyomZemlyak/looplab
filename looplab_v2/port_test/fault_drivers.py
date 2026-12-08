"""One-shot failures and corrupt observations at adapter boundaries."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from functools import wraps
from io import BytesIO
from math import isfinite
from threading import Lock
from typing import BinaryIO, Literal, cast

from looplab_v2.protocol.dto import ReadbackReceipt, RemoteRevision


class LostReply(ConnectionError):
    """The operation returned at the adapter and the caller lost the response."""


class CrashBeforeAck(ConnectionError):
    """The consumer stopped after the external effect and before acknowledging it."""


class SerializationConflict(RuntimeError):
    sqlstate = pgcode = "40001"


class RateLimited(RuntimeError):
    status_code = 429

    def __init__(self, retry_after_s: float = 0.0) -> None:
        if not isfinite(retry_after_s) or retry_after_s < 0:
            raise ValueError("Retry delay must be finite and nonnegative")
        super().__init__("Injected rate limit")
        self.retry_after_s = retry_after_s


@dataclass(frozen=True, slots=True)
class Fault:
    method: str
    timing: Literal["before", "after"]
    effect: Callable[[object], object]

    @classmethod
    def raising(
        cls, method: str, timing: Literal["before", "after"], error: Exception,
    ) -> Fault:
        def raise_error(_: object) -> object:
            raise error

        return cls(method, timing, raise_error)


class FaultAdapter:
    """Proxy an adapter and consume one scheduled fault per matching call.

    Faults are selected before invoking the adapter. An after-fault only runs once
    the wrapped operation returns successfully. Neither timing retries the call.
    """

    def __init__(self, adapter: object, *faults: Fault) -> None:
        self._adapter = adapter
        self._faults = list(faults)
        self._lock = Lock()

    @property
    def pending(self) -> tuple[Fault, ...]:
        with self._lock:
            return tuple(self._faults)

    def __getattr__(self, name: str) -> object:
        member = getattr(self._adapter, name)
        if not callable(member):
            return member

        @wraps(member)
        def call(*args: object, **kwargs: object) -> object:
            with self._lock:
                index = next(
                    (i for i, fault in enumerate(self._faults) if fault.method == name), None,
                )
                fault = self._faults.pop(index) if index is not None else None
            if fault is None:
                return member(*args, **kwargs)
            if fault.timing == "before":
                fault.effect(None)
                return member(*args, **kwargs)
            return fault.effect(member(*args, **kwargs))

        return call


def lost_reply(method: str = "transact") -> Fault:
    return Fault.raising(method, "after", LostReply("Injected lost reply after successful operation"))


def serialization_conflict(method: str = "transact") -> Fault:
    return Fault.raising(method, "before", SerializationConflict("Injected SQLSTATE 40001"))


def crash_before_ack(method: str = "deliver") -> Fault:
    return Fault.raising(method, "after", CrashBeforeAck("Injected crash before acknowledgement"))


def rate_limit(method: str = "invoke", *, retry_after_s: float = 0.0) -> Fault:
    return Fault.raising(method, "before", RateLimited(retry_after_s))


def tamper_artifact() -> Fault:
    """Corrupt one download without changing the receipt, metadata, or backing blob."""

    @contextmanager
    def corrupt(stream: object) -> Iterator[BinaryIO]:
        with cast(AbstractContextManager[BinaryIO], stream) as source:
            data = source.read()
        changed = bytes((data[0] ^ 1,)) + data[1:] if data else b"corrupt"
        with BytesIO(changed) as result:
            yield result

    return Fault("open", "after", corrupt)


def readback_mismatch(method: str = "readback") -> Fault:
    """Substitute one response digest while retaining the other remote assertions."""

    def mismatch(receipt: object) -> ReadbackReceipt | RemoteRevision:
        if not isinstance(receipt, (ReadbackReceipt, RemoteRevision)):
            raise TypeError("Readback mismatch requires a typed publication or sync receipt")
        first = "1" if receipt.digest.startswith("0") else "0"
        return replace(receipt, digest=first + receipt.digest[1:])

    return Fault(method, "after", mismatch)
