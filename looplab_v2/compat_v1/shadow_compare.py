"""Measure Gate 0 using paired raw-bash and LoopLab v2 evidence."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import json
from math import fsum, isfinite
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

HEALTHY_OVERHEAD_LIMIT_PCT = 10.0

# The CPU sidecar benchmark's fault matrix. Pass its reported fault_schedule to
# sidecar_cases when replaying a specific legacy benchmark configuration.
SIDECAR_FAULT_SCHEDULE = (
    ("task-00", "concurrent_duplicate_retry_race_2x"),
    ("task-01", "lost_reply_sequential_retry"),
    ("task-02", "cold_subprocess_orchestrator_restart"),
)


@dataclass(frozen=True, slots=True)
class Gate0Case:
    case_id: str
    verified_claims: frozenset[str]
    fault: str | None = None
    required_work: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.case_id, str) or not self.case_id:
            raise ValueError("Each Gate 0 case needs a nonempty ID")
        if self.fault is not None and (not isinstance(self.fault, str) or not self.fault):
            raise ValueError("Faulted cases need a nonempty fault label")


def sidecar_cases(
    verified_claims: frozenset[str], required_work: frozenset[str], *,
    fault_schedule: Mapping[str, str] | None = None,
) -> tuple[Gate0Case, ...]:
    """Reuse the legacy paired benchmark's fault labels with the same truth in both arms."""
    schedule = SIDECAR_FAULT_SCHEDULE if fault_schedule is None else sorted(fault_schedule.items())
    return (Gate0Case("healthy", verified_claims, required_work=required_work), *(
        Gate0Case(case_id, verified_claims, fault, required_work) for case_id, fault in schedule
    ))


@dataclass(frozen=True, slots=True)
class ComputeRecord:
    """One physical execution of a logical unit of work.

    The work key includes every distinguishing input, including a seed or
    requested replicate. Receipts for one physical execution share its ID.
    """

    work_key: str
    execution_id: str
    compute_seconds: float

    def __post_init__(self) -> None:
        if (not isinstance(self.work_key, str) or not self.work_key
                or not isinstance(self.execution_id, str) or not self.execution_id):
            raise ValueError("A compute record needs work identity, execution identity, and a duration")
        if (type(self.compute_seconds) not in (int, float)
                or not isfinite(self.compute_seconds) or self.compute_seconds < 0):
            raise ValueError("Compute duration must be finite and nonnegative")


@dataclass(frozen=True, slots=True)
class ArmObservation:
    wall_seconds: float
    claimed_improvements: tuple[str, ...]
    compute: tuple[ComputeRecord, ...]

    def __post_init__(self) -> None:
        if type(self.wall_seconds) not in (int, float) or not isfinite(self.wall_seconds) or self.wall_seconds <= 0:
            raise ValueError("Wall duration must be finite and positive")
        if any(not isinstance(claim, str) or not claim for claim in self.claimed_improvements):
            raise ValueError("Each claimed improvement must have a nonempty ID")


@dataclass(frozen=True, slots=True)
class PairedObservation:
    case: Gate0Case
    raw_bash: ArmObservation
    looplab_v2: ArmObservation


@dataclass(frozen=True, slots=True)
class ArmMetrics:
    wall_seconds: float
    false_positive_claims: int
    duplicate_executions: int
    duplicate_compute_seconds: float
    verified_claims: tuple[str, ...]
    missing_work: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PairMetrics:
    case_id: str
    fault: str | None
    raw_bash: ArmMetrics
    looplab_v2: ArmMetrics


@dataclass(frozen=True, slots=True)
class Gate0Report:
    pairs: tuple[PairMetrics, ...]
    healthy_overhead_pct: float | None
    false_positives_prevented: int
    duplicate_executions_prevented: int
    duplicate_compute_seconds_saved: float
    duplicate_compute_reduction_pct: float | None
    failures: tuple[str, ...]

    @property
    def healthy_overhead_ok(self) -> bool:
        return (self.healthy_overhead_pct is not None
                and self.healthy_overhead_pct <= HEALTHY_OVERHEAD_LIMIT_PCT)

    @property
    def passed(self) -> bool:
        return not self.failures


def _metrics(case: Gate0Case, observation: ArmObservation) -> ArmMetrics:
    seen: dict[str, ComputeRecord] = {}
    occurrences: Counter[str] = Counter()
    duplicate_seconds = []
    for record in observation.compute:
        if record.execution_id in seen:
            if seen[record.execution_id] != record:
                raise ValueError(f"{case.case_id}: inconsistent evidence for one physical execution")
            continue
        seen[record.execution_id] = record
        if occurrences[record.work_key]:
            duplicate_seconds.append(record.compute_seconds)
        occurrences[record.work_key] += 1
    claims = set(observation.claimed_improvements)
    return ArmMetrics(
        observation.wall_seconds, len(claims - case.verified_claims),
        sum(number - 1 for number in occurrences.values()), fsum(duplicate_seconds),
        tuple(sorted(claims & case.verified_claims)), tuple(sorted(case.required_work - occurrences.keys())),
    )


def _check_case_ids(cases: Iterable[Gate0Case]) -> None:
    seen = set()
    for case in cases:
        if case.case_id in seen:
            raise ValueError(f"Repeated Gate 0 case ID {case.case_id!r}")
        seen.add(case.case_id)


def compare_gate0(observations: Iterable[PairedObservation]) -> Gate0Report:
    """Compare equally weighted claim IDs and sum physical waste across matched pairs.

    Execution records are chronological within each arm. Only repetitions of a
    logical work key contribute to duplicate compute time; repeated receipts do
    not. Healthy wall time uses a ratio of sums and excludes faulted pairs.
    """
    observations = tuple(observations)
    _check_case_ids(row.case for row in observations)
    pairs = tuple(PairMetrics(row.case.case_id, row.case.fault,
                              _metrics(row.case, row.raw_bash), _metrics(row.case, row.looplab_v2))
                  for row in observations)

    healthy = tuple(row for row in pairs if row.fault is None)
    baseline_wall = fsum(row.raw_bash.wall_seconds for row in healthy)
    candidate_wall = fsum(row.looplab_v2.wall_seconds for row in healthy)
    wall_delta = candidate_wall - baseline_wall
    overhead = 100.0 * (wall_delta / baseline_wall) if healthy else None
    # Compare against a delta in seconds to keep 110 / 100 and similar exact
    # threshold cases inclusive. Round only insignificant floating point noise.
    overhead = round(overhead, 12) if overhead is not None else None
    false_positives = sum(row.raw_bash.false_positive_claims - row.looplab_v2.false_positive_claims for row in pairs)
    duplicate_count = sum(row.raw_bash.duplicate_executions - row.looplab_v2.duplicate_executions for row in pairs)
    baseline_waste = fsum(row.raw_bash.duplicate_compute_seconds for row in pairs)
    candidate_waste = fsum(row.looplab_v2.duplicate_compute_seconds for row in pairs)
    saved = baseline_waste - candidate_waste
    failures = []
    if overhead is None:
        failures.append("No healthy pair measured")
    elif overhead > HEALTHY_OVERHEAD_LIMIT_PCT:
        failures.append("Healthy overhead exceeds 10%")
    if false_positives <= 0:
        failures.append("False-positive claims did not decrease")
    if duplicate_count <= 0 or saved <= 0:
        failures.append("Duplicate executions and wasted compute time did not both decrease")
    for row in pairs:
        if row.raw_bash.missing_work or row.looplab_v2.missing_work:
            failures.append(f"{row.case_id}: required work was missing")
        if set(row.raw_bash.verified_claims) - set(row.looplab_v2.verified_claims):
            failures.append(f"{row.case_id}: LoopLab lost verified claims")
    return Gate0Report(pairs, overhead, false_positives, duplicate_count, saved,
                       100.0 * (saved / baseline_waste) if baseline_waste else None, tuple(failures))


Arm = Callable[[Gate0Case, Path], ArmObservation]


@dataclass(frozen=True, slots=True)
class CommandArm:
    """Run an operator-supplied argv and read a JSON evidence ledger from stdout.

    The ledger has `claimed_improvements` and `compute` arrays. Compute objects
    contain `work_key`, `execution_id`, and `compute_seconds`. Timing is collected
    outside the command. Each process receives the same case ID and fault label.
    """

    argv: tuple[str, ...]
    timeout_s: float = 300.0

    def __call__(self, case: Gate0Case, workspace: Path) -> ArmObservation:
        if not self.argv or not isfinite(self.timeout_s) or self.timeout_s <= 0:
            raise ValueError("Command arm needs argv and a finite positive timeout")
        env = {
            **os.environ,
            "LOOPLAB_GATE0_CASE": case.case_id,
            "LOOPLAB_GATE0_FAULT": case.fault or "",
        }
        start = perf_counter()
        run = subprocess.run(self.argv, cwd=workspace, env=env, timeout=self.timeout_s,
                             capture_output=True, check=True)
        elapsed = perf_counter() - start
        try:
            ledger = json.loads(run.stdout)
            claims = ledger["claimed_improvements"]
            compute = ledger["compute"]
            if not isinstance(claims, list) or not isinstance(compute, list):
                raise TypeError("Evidence must contain two arrays")
            return ArmObservation(elapsed, tuple(claims), tuple(ComputeRecord(**record) for record in compute))
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"{case.case_id}: invalid command evidence ledger") from error


def run_gate0(
    cases: Iterable[Gate0Case], raw_bash: Arm, looplab_v2: Arm, *, workspace: Path | None = None,
) -> Gate0Report:
    """Run both arms in separate workspaces, alternating which arm goes first."""
    cases = tuple(cases)
    _check_case_ids(cases)
    pairs = []
    with TemporaryDirectory(prefix="looplab-gate0-", dir=workspace) as directory:
        root = Path(directory)
        arms = (("raw-bash", raw_bash), ("looplab-v2", looplab_v2))
        for index, case in enumerate(cases):
            results = {}
            order = arms if index % 2 == 0 else tuple(reversed(arms))
            for name, run in order:
                work_dir = root / f"{index}-{name}"
                work_dir.mkdir()
                results[name] = run(case, work_dir)
            pairs.append(PairedObservation(case, results["raw-bash"], results["looplab-v2"]))
    return compare_gate0(pairs)
