"""Evaluator binary epochs and calibration bridges within one harness run."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError

from looplab.core.atomicio import strict_atomic_write_bytes
from looplab.core.binary_cas import SHA256_RE
from looplab.core.errors import OperatorRefusal
from looplab.events.eventstore import interprocess_lock

CalibrationArm = Literal["anchor", "stock"]
_ARMS = ("anchor", "stock")


class ProtocolEpochError(OperatorRefusal):
    """Evaluator epoch evidence is invalid or unavailable."""


class UnbridgedProtocolEpochError(ProtocolEpochError):
    """Two epoch scores cannot be compared without matched calibration."""


class _Epoch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    binary_sha256: Annotated[str, Field(pattern=SHA256_RE.pattern)]
    calibration: dict[CalibrationArm, FiniteFloat]
    metric_calibration: dict[str, dict[CalibrationArm, FiniteFloat]] = Field(default_factory=dict)


class _Ledger(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: Literal[1]
    run_id: str
    epochs: list[_Epoch]
    attempts: dict[str, int] = Field(default_factory=dict)


def _finite_score(value: float) -> float:
    if type(value) not in (int, float):
        raise ProtocolEpochError("An evaluator score must be a finite number")
    try:
        if math.isfinite(value):
            return float(value)
    except OverflowError as exc:
        raise ProtocolEpochError("An evaluator score must be a finite number") from exc
    raise ProtocolEpochError("An evaluator score must be a finite number")


class ProtocolEpochLedger:
    """Track evaluator changes separately from the protected evaluator-contract digest.

    Register the verified binary digest before dispatch and retain the returned 1-based epoch
    with the score it produces. Record each measured calibration against its dispatch epoch.
    Compare scores through this ledger using the epoch from each score, including the incumbent.
    """

    def __init__(self, run_dir: str | Path, run_id: str):
        if not isinstance(run_id, str) or not run_id.strip():
            raise ProtocolEpochError("The protocol epoch ledger requires a run_id")
        self.run_id = run_id
        self.path = Path(run_dir) / "protocol_epochs.json"
        self._lock_path = self.path.with_suffix(".lock")

    def _read(self) -> _Ledger:
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return _Ledger(version=1, run_id=self.run_id, epochs=[])
        try:
            ledger = _Ledger.model_validate_json(data)
        except ValidationError as exc:
            raise ProtocolEpochError(
                f"Invalid protocol epoch ledger {self.path}. Restore it before comparing scores."
            ) from exc
        if ledger.run_id != self.run_id:
            raise ProtocolEpochError(f"Protocol epoch ledger {self.path} belongs to run {ledger.run_id!r}, "
                                     f"expected {self.run_id!r}")
        return ledger

    def _write(self, ledger: _Ledger) -> None:
        strict_atomic_write_bytes(self.path, ledger.model_dump_json().encode("utf-8") + b"\n")

    @staticmethod
    def _epoch(ledger: _Ledger, protocol_epoch: int) -> _Epoch:
        if type(protocol_epoch) is not int or not 1 <= protocol_epoch <= len(ledger.epochs):
            raise ProtocolEpochError(f"Unknown protocol_epoch {protocol_epoch!r} in run {ledger.run_id!r}")
        return ledger.epochs[protocol_epoch - 1]

    def register_binary(self, sha256: str) -> int:
        """Return the active epoch, advancing it when the binary SHA256 changes."""
        if not isinstance(sha256, str) or SHA256_RE.fullmatch(sha256) is None:
            raise ProtocolEpochError("Expected a lowercase 64-hex evaluator binary SHA256")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with interprocess_lock(self._lock_path, required=True):
            ledger = self._read()
            if not ledger.epochs or ledger.epochs[-1].binary_sha256 != sha256:
                ledger.epochs.append(_Epoch(binary_sha256=sha256, calibration={}))
                self._write(ledger)
            return len(ledger.epochs)

    @staticmethod
    def _attempt_key(node_id: int, attempt: int, terminal_seq: int) -> str:
        fields = (node_id, attempt, terminal_seq)
        if any(type(value) is not int or value < 0 for value in fields):
            raise ProtocolEpochError("Invalid evaluator attempt identity")
        return ":".join(map(str, fields))

    def bind_attempt(self, protocol_epoch: int, *, node_id: int, attempt: int, terminal_seq: int) -> None:
        """Bind the exact terminal attempt to the evaluator epoch retained at dispatch."""
        key = self._attempt_key(node_id, attempt, terminal_seq)
        with interprocess_lock(self._lock_path, required=True):
            ledger = self._read()
            self._epoch(ledger, protocol_epoch)
            previous = ledger.attempts.get(key)
            if previous is not None and previous != protocol_epoch:
                raise ProtocolEpochError("Evaluator attempt is already bound to another epoch")
            if previous is None:
                ledger.attempts[key] = protocol_epoch
                self._write(ledger)

    def attempt_epoch(self, upload: dict) -> int:
        key = self._attempt_key(upload.get("node_id"), upload.get("node_generation"),
                                upload.get("node_terminal_seq"))
        with interprocess_lock(self._lock_path, required=True):
            ledger = self._read()
        epoch = ledger.attempts.get(key)
        self._epoch(ledger, epoch)
        return epoch

    def record_calibration(self, protocol_epoch: int, arm: CalibrationArm, score: float, *,
                           test_id: str | None = None, metric: str | None = None) -> None:
        """Record a completed anchor or stock re-evaluation in its own epoch."""
        if arm not in _ARMS:
            raise ProtocolEpochError("Calibration arm must be 'anchor' or 'stock'")
        score = _finite_score(score)
        with interprocess_lock(self._lock_path, required=True):
            ledger = self._read()
            epoch = self._epoch(ledger, protocol_epoch)
            scope = self._scope(test_id, metric)
            calibration = (epoch.calibration if scope is None else
                           epoch.metric_calibration.setdefault(scope, {}))
            if arm in calibration:
                if calibration[arm] != score:
                    raise ProtocolEpochError(f"Calibration for {arm!r} is already recorded in "
                                             f"protocol_epoch {protocol_epoch}")
                return
            calibration[arm] = score
            self._write(ledger)

    @staticmethod
    def _scope(test_id, metric):
        if test_id is None and metric is None:
            return None
        if not all(isinstance(value, str) and value and ":" not in value for value in (test_id, metric)):
            raise ProtocolEpochError("Comparison calibration needs both test id and metric")
        return f"{test_id}:{metric}"

    def _bridge(self, candidate_epoch: int, incumbent_epoch: int, *,
                test_id: str | None = None, metric: str | None = None) -> tuple[float, float]:
        # Serialize the open with replacement because a Windows reader can deny a writer's rename.
        with interprocess_lock(self._lock_path, required=True):
            ledger = self._read()
        candidate = self._epoch(ledger, candidate_epoch)
        incumbent = self._epoch(ledger, incumbent_epoch)
        if candidate_epoch == incumbent_epoch:
            return 0.0, 0.0
        scope = self._scope(test_id, metric)
        left = candidate.calibration if scope is None else candidate.metric_calibration.get(scope, {})
        right = incumbent.calibration if scope is None else incumbent.metric_calibration.get(scope, {})
        for arm in _ARMS:
            if arm in left and arm in right:
                return left[arm], right[arm]
        raise UnbridgedProtocolEpochError(
            f"Cannot compare protocol_epoch {candidate_epoch} with {incumbent_epoch} in "
            f"run {self.run_id!r}. Re-evaluate the same anchor or stock arm in each epoch "
            "missing that calibration, then record its measured score before ranking.")

    def assert_epoch_comparable(self, candidate_epoch: int, incumbent_epoch: int) -> None:
        """Refuse cross-epoch ranking until both epochs share a measured calibration arm."""
        self._bridge(candidate_epoch, incumbent_epoch)

    def compare_across_epochs(self, candidate_epoch: int, candidate_score: float,
                              incumbent_epoch: int, incumbent_score: float) -> float:
        """Return the calibrated candidate-minus-incumbent delta in the original metric units.

        For maximization a positive delta favors the candidate. For minimization a negative
        delta favors it. When both arms match, the anchor is used.
        """
        candidate_anchor, incumbent_anchor = self._bridge(candidate_epoch, incumbent_epoch)
        delta = ((_finite_score(candidate_score) - candidate_anchor)
                 - (_finite_score(incumbent_score) - incumbent_anchor))
        return _finite_score(delta)

    def metric_offset(self, candidate_epoch: int, reference_epoch: int, *, test_id: str, metric: str) -> float:
        """Offset to subtract from a candidate scored on the same test and metric."""
        candidate, reference = self._bridge(candidate_epoch, reference_epoch, test_id=test_id, metric=metric)
        return _finite_score(candidate - reference)
