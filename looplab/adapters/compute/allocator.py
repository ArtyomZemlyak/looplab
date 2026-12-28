"""Transactional placement, exclusive leases, and aging for a physical device pool."""

from __future__ import annotations
import json
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from threading import RLock
from typing import NamedTuple

from looplab.adapters.sqlite import connect as connect_journal, retry_sqlite_busy
from looplab.protocol.dto import (
    ActionKey, AllocationPlan, AllocationSnapshot, ComputeCapabilities, ExecutionFence, InventorySnapshot, JSONMap,
    NoPlacement, PoolRef, ReleaseProof, ReleaseReceipt, ReservationReceipt, ReservationRef,
    ResourceSpec, canonical_json, content_digest,
)
from looplab.protocol.errors import ErrorCode, ProtocolError

from .accelerators import AcceleratorVendor, InventoryProvider, LocalInventoryProvider, normalize_vendor

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY, pool TEXT NOT NULL, plan BLOB NOT NULL,
        state TEXT NOT NULL DEFAULT 'RESERVED',
        invocation TEXT UNIQUE, fence BLOB, runner TEXT, release_proof BLOB
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS occupancy (
        resource_id TEXT PRIMARY KEY, reservation TEXT NOT NULL REFERENCES reservations(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS queue (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, pool TEXT NOT NULL,
        request BLOB NOT NULL, queued_at REAL NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0
    )
    """,
)


@dataclass(frozen=True, slots=True)
class _Requirements:
    count: int
    vendor: AcceleratorVendor | None
    groups: tuple[int, ...]
    gpu_only: bool


@dataclass(frozen=True, slots=True)
class PrefetchTarget:
    """Advisory execution slot for one CPU-only card preparation."""

    slot_index: int
    placement: AllocationPlan
    available_in_s: float
    groups: tuple[PrefetchGroup, ...]


class PrefetchGroup(NamedTuple):
    node: str
    group: str
    resource_ids: tuple[str, ...]


def _requirements(request: ResourceSpec) -> _Requirements:
    counts = (request.cpu_cores, request.ram_mib, request.accelerator_count,
              request.accelerator_memory_mib)
    if any(type(value) is not int or value < 0 for value in counts):
        raise ValueError("Resource quantities must be nonnegative integers")
    vendor = normalize_vendor(request.accelerator_vendor)
    if request.gpu_indices and vendor not in (None, AcceleratorVendor.NVIDIA_GPU):
        raise ValueError("Physical GPU indices require a local NVIDIA inventory")
    topology = (request.topology or "").lower().strip()
    if topology.endswith(" ddp"):
        topology = topology[:-4].strip()
    count = request.accelerator_count
    groups: tuple[int, ...] = ()
    gpu_only = False
    if request.gpu_groups:
        widths = request.gpu_groups
        if min(widths) < 1 or count != sum(widths):
            raise ValueError("GPU topology and device count disagree")
        groups = widths if "+" in topology else ()
        gpu_only = True
    elif topology == "tpu" or vendor == AcceleratorVendor.GOOGLE_TPU or request.tpu_slice:
        if vendor not in (None, AcceleratorVendor.GOOGLE_TPU):
            raise ValueError("TPU topology requires a TPU vendor")
        vendor, count = AcceleratorVendor.GOOGLE_TPU, count or 1
    elif topology not in ("", "cpu", "slurm", "ddp", "gpu"):
        raise ValueError("Unsupported resource topology")
    if request.gang is True and count and not groups:
        groups = (count,)
    elif type(request.gang) is int:
        width = request.gang
        if width < 0 or width and (not count or count % width or any(size != width for size in groups)):
            raise ValueError("Gang width must partition the device count")
        if width:
            groups = (width,) * (count // width)
    if count and (vendor == AcceleratorVendor.CPU or topology == "cpu"):
        raise ValueError("A CPU placement cannot request accelerators")
    if gpu_only and (vendor == AcceleratorVendor.GOOGLE_TPU or request.tpu_slice):
        raise ValueError("GPU topology cannot request TPUs")
    if not count and (request.accelerator_memory_mib or vendor not in (None, AcceleratorVendor.CPU)):
        raise ValueError("Accelerator requirements need a device count")
    if not (request.cpu_cores or request.ram_mib or count):
        raise ValueError("An allocation must request resources")
    return _Requirements(count, vendor, groups, gpu_only)


def _plan_from_json(data: bytes) -> AllocationPlan:
    record = json.loads(data)
    return AllocationPlan(PoolRef(**record["pool"]), record["inventory_rev"],
                          tuple(record["resource_ids"]), ResourceSpec(**record["request"]))


def _prefetch_headroom(depth: int, prepared: int, preparing: int, admission_open: bool) -> int:
    if any(type(value) is not int or value < 0 for value in (depth, prepared, preparing)):
        raise ValueError("Prefetch depth and queue counts must be nonnegative integers")
    return max(0, depth - prepared - preparing) if admission_open else 0


def _prefetch_seconds(seconds: float) -> float:
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
        raise ValueError("Prefetch timing must be finite and nonnegative")
    return float(seconds)


def _match_device_groups(
    groups: Mapping[tuple[str, str], list[JSONMap]], sizes: tuple[int, ...], anchor: str | None,
    *, allow_same_node: bool = True,
) -> tuple[JSONMap, ...] | None:
    """Prefer distinct groups (multi-node / multi-island), falling back to slicing when allowed."""
    passes = (True, False) if allow_same_node else (True,)
    for distinct in passes:
        available = {key: list(members) for key, members in groups.items()}
        selected: list[JSONMap] = []
        needed_anchor = anchor
        matched = True
        for index, size in enumerate(sizes):
            required_node = needed_anchor if index == len(sizes) - 1 else None
            chosen_key: tuple[str, str] | None = None
            for key, members in available.items():
                if len(members) >= size and required_node in (None, key[0]):
                    chosen_key = key
                    break
            if chosen_key is None:
                matched = False
                break
            members = available[chosen_key]
            selected.extend(members[:size])
            if not allow_same_node:
                chosen_node = chosen_key[0]
                for key in [k for k in available if k[0] == chosen_node]:
                    del available[key]
            elif distinct or len(members) == size:
                del available[chosen_key]
            else:
                available[chosen_key] = members[size:]
            if chosen_key[0] == needed_anchor:
                needed_anchor = None
        if matched:
            return tuple(selected)
    return None


def _device_sets(
    devices: Sequence[JSONMap], requirements: _Requirements, anchor: str | None,
    *, allow_same_node: bool = True,
) -> Iterator[tuple[JSONMap, ...]]:
    # Keep one model and vendor per gang, and keep TPU chips in one slice.
    compatible: dict[tuple[str, str, str], list[JSONMap]] = defaultdict(list)
    for device in devices:
        compatible[str(device["vendor"]), str(device.get("model", "")),
                   str(device.get("tpu_slice") or "")].append(device)
    sizes = tuple(sorted(requirements.groups, reverse=True))
    for cohort in compatible.values():
        groups: dict[tuple[str, str], list[JSONMap]] = defaultdict(list)
        if not sizes:
            for device in cohort:
                groups[str(device["node"]), ""].append(device)
            for (node, _), members in groups.items():
                if len(members) >= requirements.count and anchor in (None, node):
                    yield tuple(members[:requirements.count])
            continue
        for device in cohort:
            groups[str(device["node"]), str(device.get("group", ""))].append(device)
        if (matched := _match_device_groups(groups, sizes, anchor, allow_same_node=allow_same_node)) is not None:
            yield matched


def _nvidia_model_name(name: str) -> str:
    name = " ".join(name.casefold().split())
    name = name.removeprefix("nvidia ").removeprefix("tesla ")
    return re.sub(r" \d+\s*(?:gb|gib)(?: hbm\d+e?)?$", "", name)


def _placement(
    request: ResourceSpec, inventory: InventorySnapshot, *, allowed: set[str] | None = None,
    protected: set[str] | None = None, protected_ram: tuple[str, int] | None = None,
    allow_same_node_groups: bool = True,
) -> AllocationPlan | NoPlacement:
    try:
        requirements = _requirements(request)
    except ValueError as exc:
        return NoPlacement(str(exc), retryable=False)
    cpus: dict[str, list[JSONMap]] = defaultdict(list)
    anchors: dict[str, JSONMap] = {}
    devices = []
    for row in inventory.resources:
        identity, node = str(row["id"]), str(row["node"])
        if row.get("busy") or (request.node_exclusive and row.get("node_busy")):
            continue
        if request.host_id and node != request.host_id:
            continue
        if request.slurm_partition and row.get("slurm_partition") != request.slurm_partition:
            continue
        if protected is not None and (identity in protected or request.node_exclusive and node in protected):
            continue
        if allowed is not None and identity not in allowed:
            continue
        if row["kind"] == "cpu":
            cpus[node].append(row)
            anchors[node] = row
        elif row["kind"] == "ram":
            anchors[node] = row
        else:
            vendor = row["vendor"]
            if request.gpu_indices and (
                vendor != AcceleratorVendor.NVIDIA_GPU or row.get("gpu_index") not in request.gpu_indices
            ):
                continue
            if requirements.vendor and vendor != requirements.vendor:
                continue
            if requirements.gpu_only and vendor == AcceleratorVendor.GOOGLE_TPU:
                continue
            if request.accelerator_model:
                wanted = request.accelerator_model.casefold()
                model = str(row.get("model", "")).casefold()
                canonical_match = (
                    vendor == AcceleratorVendor.NVIDIA_GPU
                    and _nvidia_model_name(wanted) == _nvidia_model_name(model)
                )
                if not canonical_match and wanted != model and wanted not in model.split():
                    continue
            if request.tpu_slice and request.tpu_slice != row.get("tpu_slice"):
                continue
            if int(row.get("memory_mib", 0)) >= request.accelerator_memory_mib:
                devices.append(row)
    for node in sorted(anchors) if request.cpu_cores or request.ram_mib else (None,):
        base: list[JSONMap] = []
        if node is not None:
            ram = int(anchors[node]["free_ram_mib"])
            if protected_ram is not None and node == protected_ram[0]:
                ram -= protected_ram[1]
            if len(cpus[node]) < request.cpu_cores or ram < request.ram_mib:
                continue
            base = cpus[node][:request.cpu_cores] or [anchors[node]]
        gangs = (
            _device_sets(devices, requirements, node, allow_same_node=allow_same_node_groups)
            if requirements.count else iter(((),))
        )
        for gang in gangs:
            if request.gpu_indices and (
                len({row["node"] for row in gang}) != 1
                or {row["gpu_index"] for row in gang} != set(request.gpu_indices)
            ):
                continue
            ids = tuple(sorted(str(row["id"]) for row in (*base, *gang)))
            return AllocationPlan(inventory.pool, inventory.inventory_rev, ids, request)
    return NoPlacement("No available resources match the requested topology")


def _static_inventory_digest(rows: Sequence[JSONMap]) -> str:
    dynamic = {"gpu_index", "externally_busy", "external_pids", "busy", "node_busy", "free_ram_mib"}
    return content_digest([{k: v for k, v in row.items() if k not in dynamic} for row in rows])


class GangResourceAllocator:
    """One allocator database per physical inventory, shared by every dispatcher on the host.

    A scheduler registers competing requests with enqueue and grants them via dispatch.
    Synchronous plan/reserve callers also respect the aged queue. The reservation's
    authoritative execution fence is bound separately when the launch grant arrives.
    """

    supports_priority = True

    def __init__(
        self, provider: InventoryProvider | None = None, *,
        database: str | Path = ":memory:", aging_s: float = 30,
        prefetch_depth: int = 0, clock: Callable[[], float] = time.monotonic,
        store_incarnation: Callable[[], str] | None = None,
        allow_same_node_groups: bool = True,
    ) -> None:
        if not isfinite(aging_s) or aging_s < 0 or type(prefetch_depth) is not int or prefetch_depth < 0:
            raise ValueError("Aging and prefetch depth must be nonnegative")
        self.provider = provider if provider is not None else LocalInventoryProvider()
        self.aging_s = aging_s
        self.prefetch_depth = prefetch_depth
        self.allow_same_node_groups = allow_same_node_groups
        self._clock = clock
        self._store_incarnation = store_incarnation
        self._lock = RLock()
        db = connect_journal(database, isolation_level=None, check_same_thread=False, timeout=15)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")

            def bootstrap_schema() -> None:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA_STATEMENTS:
                        db.execute(statement)
                    if "priority" not in {row["name"] for row in db.execute("PRAGMA table_info(queue)")}:
                        db.execute("ALTER TABLE queue ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")

            retry_sqlite_busy(bootstrap_schema, timeout=15)
        except sqlite3.Error:
            db.close()
            raise
        self._db = db

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                with self._db:
                    retry_sqlite_busy(lambda: self._db.execute("BEGIN IMMEDIATE"), timeout=15)
                    yield self._db
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or "locked" in str(error).lower():
                    raise ProtocolError(
                        ErrorCode.RESOURCE_BUSY, "Allocator database lock is busy", retryable=True,
                    ) from error
                raise

    def _rows(self, pool: PoolRef) -> tuple[JSONMap, ...]:
        rows = list(self.provider.resources(pool))
        nodes = {}
        for row in rows:
            if row["kind"] == "cpu":
                nodes[str(row["node"])] = row
        rows.extend({"id": f"ram:{node}", "kind": "ram", "node": node, "ram_mib": info["ram_mib"],
                     "slurm_partition": info.get("slurm_partition")} for node, info in nodes.items())
        if len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Physical resource IDs must be unique in the inventory")
        return tuple(sorted(rows, key=lambda row: str(row["id"])))

    @staticmethod
    def _inventory(db: sqlite3.Connection, pool: PoolRef, rows: tuple[JSONMap, ...]) -> InventorySnapshot:
        plans = tuple(_plan_from_json(record["plan"])
                      for record in db.execute("SELECT plan FROM reservations WHERE state != 'RELEASED'"))
        return GangResourceAllocator._project_inventory(pool, rows, plans)

    @staticmethod
    def _project_inventory(
        pool: PoolRef, rows: tuple[JSONMap, ...], plans: Sequence[AllocationPlan],
        *, inventory_rev: str | None = None,
    ) -> InventorySnapshot:
        resources = {row["id"]: row for row in rows}
        occupied = {item for plan in plans for item in plan.resource_ids
                    if not item.startswith("ram:")}
        busy_nodes = {str(resources[item]["node"]) for item in occupied if item in resources}
        busy_nodes.update(str(row["node"]) for row in rows if row.get("externally_busy"))
        exclusive_nodes: set[str] = set()
        ram_used: dict[str, int] = defaultdict(int)
        for plan in plans:
            active_rows = [resources[item] for item in plan.resource_ids if item in resources]
            if plan.request.node_exclusive:
                exclusive_nodes.update(str(row["node"]) for row in active_rows)
            anchor = next((str(row["node"]) for row in active_rows if row["kind"] in {"cpu", "ram"}), None)
            if anchor is not None:
                ram_used[anchor] += plan.request.ram_mib
                busy_nodes.add(anchor)
        projected = tuple({
            **row, "free_ram_mib": int(row.get("ram_mib", 0)) - ram_used[str(row["node"])],
            "busy": row["id"] in occupied or bool(row.get("externally_busy")) or str(row["node"]) in exclusive_nodes,
            "node_busy": str(row["node"]) in busy_nodes,
        } for row in rows)
        return InventorySnapshot(pool, inventory_rev or _static_inventory_digest(rows), projected)

    def inventory(self, pool: PoolRef) -> InventorySnapshot:
        rows = self._rows(pool)
        with self._transaction() as db:
            return self._inventory(db, pool, rows)

    def configure_backend_capabilities(self, capabilities: ComputeCapabilities) -> None:
        """Align multi-group placement policy with the attached compute backend."""
        with self._lock:
            self.allow_same_node_groups = "distinct_host_groups" not in capabilities.features

    def plan(
        self, request: ResourceSpec, inventory: InventorySnapshot, *,
        allow_same_node_groups: bool | None = None,
    ) -> AllocationPlan | NoPlacement:
        allow = self.allow_same_node_groups if allow_same_node_groups is None else allow_same_node_groups
        return _placement(request, inventory, allow_same_node_groups=allow)

    @staticmethod
    def _held_reservations(db: sqlite3.Connection) -> tuple[tuple[AllocationPlan, str, str], ...]:
        return tuple(
            (_plan_from_json(record["plan"]), str(record["state"]), str(record["id"]))
            for record in db.execute("SELECT id, state, plan FROM reservations WHERE state != 'RELEASED'")
        )

    def plan_for(
        self, request: ResourceSpec, pool: PoolRef, key: ActionKey, *,
        allow_same_node_groups: bool | None = None, priority: int | None = None,
    ) -> AllocationPlan | NoPlacement:
        """Plan placement while respecting any higher-priority or aged reservation ahead of key in the queue."""
        allow = self.allow_same_node_groups if allow_same_node_groups is None else allow_same_node_groups
        rows = self._rows(pool)
        with self._transaction() as db:
            held = self._held_reservations(db)
            active = tuple(plan for plan, _, _ in held)
            own_active = tuple(plan for plan, state, _ in held if state in {"ACTIVE", "UNKNOWN_HELD"})
            inventory = self._project_inventory(pool, rows, active)
            queue = self._queue(db, pool)
            req_prio = self._requester_priority(queue, key.action_id, priority)
            protected, ram = self._blocking_protection(
                queue, inventory, active, own_active,
                requester_id=key.action_id, requester_priority=req_prio, allow_same_node_groups=allow,
            )
            return _placement(
                request, inventory, protected=protected, protected_ram=ram, allow_same_node_groups=allow,
            )

    @staticmethod
    def _requester_priority(queue: Sequence[sqlite3.Row], action_id: str, explicit: int | None) -> int:
        if explicit is not None:
            return int(explicit)
        for row in queue:
            if row["id"] == action_id:
                return int(row["priority"])
        return 0

    @staticmethod
    def _prior(db: sqlite3.Connection, key: ActionKey) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM reservations WHERE id=?", (key.action_id,)).fetchone()

    @staticmethod
    def _queue(db: sqlite3.Connection, pool: PoolRef) -> list[sqlite3.Row]:
        return db.execute(
            "SELECT * FROM queue WHERE pool=? ORDER BY priority DESC, sequence", (pool.pool_id,),
        ).fetchall()

    @staticmethod
    def _save(db: sqlite3.Connection, plan: AllocationPlan, key: ActionKey) -> ReservationReceipt:
        db.execute("INSERT INTO reservations(id, pool, plan) VALUES (?, ?, ?)",
                   (key.action_id, plan.pool.pool_id, canonical_json(plan)))
        db.executemany("INSERT INTO occupancy VALUES (?, ?)",
                       ((identity, key.action_id) for identity in plan.resource_ids
                        if not identity.startswith("ram:")))
        db.execute("DELETE FROM queue WHERE id=?", (key.action_id,))
        return ReservationReceipt(ReservationRef(key.action_id), plan)

    @staticmethod
    def _empty_host_inventory(inventory: InventorySnapshot, active: Sequence[AllocationPlan]) -> InventorySnapshot:
        own_occupied = {
            item for plan in active for item in plan.resource_ids
            if not item.startswith("ram:")
        }
        ordered = sorted(
            inventory.resources,
            key=lambda row: (
                not bool(row.get("busy")) if row["kind"] == "cpu" else bool(row.get("busy")),
                str(row["id"]),
            ),
        )
        # Only truly foreign external processes (not our own active reservations whose PIDs also
        # appear in nvidia-smi) should disqualify a device from the empty-host aging projection.
        foreign_busy_nodes = {
            str(row["node"]) for row in ordered
            if bool(row.get("externally_busy")) and str(row["id"]) not in own_occupied
        }
        return InventorySnapshot(inventory.pool, inventory.inventory_rev, tuple({
            **row,
            "busy": bool(row.get("externally_busy")) and str(row["id"]) not in own_occupied,
            "node_busy": str(row["node"]) in foreign_busy_nodes,
            "free_ram_mib": row.get("ram_mib", 0),
        } for row in ordered))

    def _aged(
        self, queue: Sequence[sqlite3.Row], inventory: InventorySnapshot,
        active: Sequence[AllocationPlan] = (), *, allow_same_node_groups: bool | None = None,
        requester_id: str | None = None, requester_priority: int | None = None,
    ) -> tuple[sqlite3.Row, AllocationPlan] | None:
        allow = self.allow_same_node_groups if allow_same_node_groups is None else allow_same_node_groups
        now = self._clock()
        static = self._empty_host_inventory(inventory, active)
        for row in queue:
            if requester_id is not None and row["id"] == requester_id:
                continue
            higher_prio = requester_priority is not None and int(row["priority"]) > requester_priority
            is_aged = not (0 <= now - row["queued_at"] < self.aging_s)
            if not higher_prio and not is_aged:
                continue
            request = ResourceSpec(**json.loads(row["request"]))
            live = _placement(request, inventory, allow_same_node_groups=allow)
            if isinstance(live, AllocationPlan):
                return row, live
            candidate = _placement(request, static, allow_same_node_groups=allow)
            if isinstance(candidate, AllocationPlan):
                return row, candidate
        return None

    def _blocking_protection(
        self, queue: Sequence[sqlite3.Row], inventory: InventorySnapshot,
        active: Sequence[AllocationPlan], own_active: Sequence[AllocationPlan], *,
        requester_id: str, requester_priority: int, allow_same_node_groups: bool | None = None,
    ) -> tuple[set[str] | None, tuple[str, int] | None]:
        """Accumulate resource protection from all strictly higher-priority or aged queue entries ahead of requester."""
        allow = self.allow_same_node_groups if allow_same_node_groups is None else allow_same_node_groups
        now = self._clock()
        static = self._empty_host_inventory(inventory, own_active)
        accum_protected: set[str] = set()
        accum_ram: dict[str, int] = defaultdict(int)
        for row in queue:
            if row["id"] == requester_id or int(row["priority"]) < requester_priority:
                # Queue is ordered by priority DESC, sequence ASC: only entries strictly ahead of requester
                # (with priority > requester_priority, or equal priority and earlier sequence) can block it.
                break
            higher_prio = int(row["priority"]) > requester_priority
            is_aged = not (0 <= now - row["queued_at"] < self.aging_s)
            if not higher_prio and not is_aged:
                continue
            request = ResourceSpec(**json.loads(row["request"]))
            hold = _placement(request, inventory, allow_same_node_groups=allow)
            if not isinstance(hold, AllocationPlan):
                hold = _placement(request, static, allow_same_node_groups=allow)
            if isinstance(hold, AllocationPlan):
                prot, ram = self._protection(hold, inventory, active)
                accum_protected.update(prot)
                if ram is not None:
                    accum_ram[ram[0]] += ram[1]
                # A single aged/higher-priority blocker is enough unless multiple nodes/GPUs are held;
                # stop after the first aged blocker to match classic head-of-line aging semantics,
                # while keeping all strictly higher-priority blockers protected.
                if is_aged and not higher_prio:
                    break
        if not accum_protected and not accum_ram:
            return None, None
        ram_tuple = next(iter(accum_ram.items())) if len(accum_ram) == 1 else (
            max(accum_ram.items(), key=lambda kv: kv[1]) if accum_ram else None
        )
        return accum_protected or None, ram_tuple

    @staticmethod
    def _protection(
        plan: AllocationPlan, inventory: InventorySnapshot, active: Sequence[AllocationPlan] = (),
    ) -> tuple[set[str], tuple[str, int] | None]:
        all_ids = set(plan.resource_ids)
        ids = {item for item in all_ids if plan.request.node_exclusive or not item.startswith("ram:")}
        selected = [row for row in inventory.resources if row["id"] in all_ids]
        nodes = {str(row["node"]) for row in selected}
        protected = ids | nodes
        if plan.request.node_exclusive:
            protected.update(str(row["id"]) for row in inventory.resources if row["node"] in nodes)
        anchor = next((str(row["node"]) for row in selected if row["kind"] in {"cpu", "ram"}), None)
        if not anchor or not plan.request.ram_mib:
            return protected, None
        by_id = {str(row["id"]): row for row in inventory.resources}
        reclaimed = sum(
            held.request.ram_mib for held in active
            if held.request.ram_mib and any(
                by_id.get(item, {}).get("node") == anchor for item in held.resource_ids
            ) and (plan.request.node_exclusive or not all_ids.isdisjoint(held.resource_ids))
        )
        needed = max(0, plan.request.ram_mib - reclaimed)
        return protected, (anchor, needed) if needed else None

    def reserve(
        self, plan: AllocationPlan, key: ActionKey, *, priority: int | None = None,
    ) -> ReservationReceipt:
        if not key.action_id:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "A reservation needs an action key")
        rows = self._rows(plan.pool)
        with self._transaction() as db:
            previous = self._prior(db, key)
            if previous is not None:
                if previous["plan"] != canonical_json(plan):
                    raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Reservation plan changed")
                return ReservationReceipt(ReservationRef(key.action_id), plan)
            held = self._held_reservations(db)
            active = tuple(plan for plan, _, _ in held)
            own_active = tuple(plan for plan, state, _ in held if state in {"ACTIVE", "UNKNOWN_HELD"})
            inventory = self._project_inventory(plan.pool, rows, active)
            queued = db.execute("SELECT * FROM queue WHERE id=?", (key.action_id,)).fetchone()
            if queued is not None and (queued["pool"], queued["request"]) != (
                plan.pool.pool_id, canonical_json(plan.request)
            ):
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Queued request changed")
            queue = self._queue(db, plan.pool)
            req_prio = self._requester_priority(queue, key.action_id, priority)
            protected, ram = self._blocking_protection(
                queue, inventory, active, own_active,
                requester_id=key.action_id, requester_priority=req_prio,
                allow_same_node_groups=self.allow_same_node_groups,
            )
            current = _placement(
                plan.request, inventory, allowed=set(plan.resource_ids),
                protected=protected, protected_ram=ram,
                allow_same_node_groups=self.allow_same_node_groups,
            )
            if current != plan:
                raise ProtocolError(
                    ErrorCode.RESOURCE_BUSY, "Placement requires a fresh available gang", retryable=True,
                )
            return self._save(db, plan, key)

    def enqueue(self, request: ResourceSpec, pool: PoolRef, key: ActionKey, *, priority: int = 0) -> None:
        if type(priority) is not int or not -10000 <= priority <= 10000:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "Invalid placement priority")
        try:
            _requirements(request)
        except ValueError as exc:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
        if not key.action_id:
            raise ProtocolError(ErrorCode.INVALID_REQUEST, "A queue entry needs an action key")
        with self._transaction() as db:
            prior = self._prior(db, key)
            queued = db.execute("SELECT * FROM queue WHERE id=?", (key.action_id,)).fetchone()
            if prior is not None:
                plan = _plan_from_json(prior["plan"])
                matches = (plan.pool, plan.request) == (pool, request)
            elif queued is not None:
                matches = (queued["pool"], queued["request"], queued["priority"]) == (
                    pool.pool_id, canonical_json(request), priority,
                )
            else:
                db.execute("INSERT INTO queue(id, pool, request, queued_at, priority) VALUES (?, ?, ?, ?, ?)",
                           (key.action_id, pool.pool_id, canonical_json(request), self._clock(), priority))
                return
            if not matches:
                raise ProtocolError(ErrorCode.IDEMPOTENCY_PAYLOAD_MISMATCH, "Queued request changed")

    def withdraw(self, key: ActionKey) -> bool:
        with self._transaction() as db:
            return db.execute("DELETE FROM queue WHERE id=?", (key.action_id,)).rowcount == 1

    def dispatch(self, pool: PoolRef) -> ReservationReceipt | None:
        rows = self._rows(pool)
        with self._transaction() as db:
            held = self._held_reservations(db)
            active = tuple(plan for plan, _, _ in held)
            own_active = tuple(plan for plan, state, _ in held if state in {"ACTIVE", "UNKNOWN_HELD"})
            inventory = self._project_inventory(pool, rows, active)
            queue = self._queue(db, pool)
            aged = self._aged(queue, inventory, own_active)
            if aged:
                aged_row, aged_hold = aged
                aged_plan = _placement(
                    aged_hold.request, inventory, allow_same_node_groups=self.allow_same_node_groups,
                )
                if isinstance(aged_plan, AllocationPlan):
                    return self._save(db, aged_plan, ActionKey(aged_row["id"]))
            for row in queue:
                req_prio = int(row["priority"])
                protected, ram = self._blocking_protection(
                    queue, inventory, active, own_active,
                    requester_id=str(row["id"]), requester_priority=req_prio,
                    allow_same_node_groups=self.allow_same_node_groups,
                )
                request = ResourceSpec(**json.loads(row["request"]))
                plan = _placement(
                    request, inventory, protected=protected, protected_ram=ram,
                    allow_same_node_groups=self.allow_same_node_groups,
                )
                if isinstance(plan, AllocationPlan):
                    return self._save(db, plan, ActionKey(row["id"]))
            return None

    def prefetch_capacity(
        self, *, prepared: int, preparing: int, admission_open: bool = True,
    ) -> int:
        """Calculate CPU-only preparation headroom without reserving execution slots."""
        return _prefetch_headroom(self.prefetch_depth, prepared, preparing, admission_open)

    def plan_prefetch(
        self, pool: PoolRef, target_slots: Sequence[ResourceSpec], *,
        prepared: int = 0, preparing: int = 0, admission_open: bool = True,
        running_eta_s: Mapping[ReservationRef, float] | None = None,
        prepare_within_s: float | None = None, prefetch_depth: int | None = None,
    ) -> tuple[PrefetchTarget, ...]:
        """Earmark up to the remaining backlog capacity in caller priority order.

        Each input slot represents one card. Known running leases may free slots
        within the lead time. Other leases and earlier earmarks stay occupied
        throughout the forecast. This method neither queues nor reserves any work.
        """
        depth = self.prefetch_depth if prefetch_depth is None else prefetch_depth
        headroom = _prefetch_headroom(depth, prepared, preparing, admission_open)
        if not headroom or not target_slots:
            return ()
        horizon = _prefetch_seconds(prepare_within_s) if prepare_within_s is not None else float("inf")
        etas = {ref.reservation_id: _prefetch_seconds(eta) for ref, eta in (running_eta_s or {}).items()}
        rows = self._rows(pool)
        with self._transaction() as db:
            held_rows = self._held_reservations(db)
            active = tuple(
                (plan, etas.get(rid) if state == "ACTIVE" else None)
                for plan, state, rid in held_rows
            )
            active_plans = [plan for plan, _, _ in held_rows]
            own_active = tuple(plan for plan, state, _ in held_rows if state in {"ACTIVE", "UNKNOWN_HELD"})
            current = self._project_inventory(pool, rows, active_plans)
            aged = self._aged(
                self._queue(db, pool), current, own_active, allow_same_node_groups=self.allow_same_node_groups,
            )
        windows = sorted({0.0, *(eta for _, eta in active if eta is not None and eta <= horizon)})
        provisioned = {row["id"]: row for row in rows}
        targets = []
        for index, request in enumerate(target_slots):
            protected, ram = (
                self._protection(aged[1], current, active_plans)
                if aged and aged[1].request != request else (None, None)
            )
            for when in windows:
                held = [plan for plan, eta in active if eta is None or eta > when]
                held.extend(target.placement for target in targets)
                inventory = self._project_inventory(pool, rows, held, inventory_rev=current.inventory_rev)
                plan = _placement(
                    request, inventory, protected=protected, protected_ram=ram,
                    allow_same_node_groups=self.allow_same_node_groups,
                )
                if isinstance(plan, AllocationPlan):
                    groups = defaultdict(list)
                    for identity in plan.resource_ids:
                        row = provisioned[identity]
                        if row["kind"] == "accelerator":
                            groups[str(row["node"]), str(row.get("group", ""))].append(identity)
                    targets.append(PrefetchTarget(index, plan, when, tuple(
                        PrefetchGroup(node, group, tuple(ids)) for (node, group), ids in sorted(groups.items())
                    )))
                    break
                if not plan.retryable:
                    raise ValueError(plan.reason)
            if len(targets) == headroom:
                break
        return tuple(sorted(targets, key=lambda target: (target.available_in_s, target.slot_index)))

    @staticmethod
    def _reservation(db: sqlite3.Connection, ref: ReservationRef) -> sqlite3.Row:
        record = db.execute("SELECT * FROM reservations WHERE id=?", (ref.reservation_id,)).fetchone()
        if record is None:
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Reservation custody is unavailable")
        return record

    def reconcile(self, ref: ReservationRef) -> AllocationSnapshot:
        with self._transaction() as db:
            row = self._reservation(db, ref)
            return AllocationSnapshot(ref, row["state"], _plan_from_json(row["plan"]).resource_ids)

    def lookup_reservation(self, ref: ReservationRef) -> ReservationReceipt | None:
        """Return the durable reservation receipt for authority custody recording."""
        with self._transaction() as db:
            row = db.execute("SELECT plan FROM reservations WHERE id=?", (ref.reservation_id,)).fetchone()
            if row is None:
                return None
            return ReservationReceipt(ref, _plan_from_json(row["plan"]))

    def validate_fence(self, invocation_key: str, fence: ExecutionFence) -> None:
        if not invocation_key or not fence.store_incarnation_id or type(fence.execution_fence) is not int or (
            fence.execution_fence < 1 or self._store_incarnation is not None
            and fence.store_incarnation_id != self._store_incarnation()
        ):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Execution fence is stale or invalid")

    def bind_execution(
        self, ref: ReservationRef, invocation_key: str, fence: ExecutionFence,
        request: ResourceSpec | None = None, *, runner_id: str | None = None,
    ) -> None:
        self.validate_fence(invocation_key, fence)
        with self._transaction() as db:
            row = self._reservation(db, ref)
            if row["state"] == "RELEASED" or (request is not None and request != _plan_from_json(row["plan"]).request):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Reservation does not authorize this launch")
            if row["invocation"] is not None:
                self._require_binding(row, invocation_key, fence)
                if runner_id is not None and row["runner"] != runner_id:
                    if row["runner"] is not None:
                        raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Another runner holds this execution")
                    db.execute("UPDATE reservations SET runner=? WHERE id=?", (runner_id, ref.reservation_id))
                return
            try:
                db.execute("UPDATE reservations SET invocation=?, fence=?, runner=?, state='ACTIVE' WHERE id=?",
                           (invocation_key, canonical_json(fence), runner_id, ref.reservation_id))
            except sqlite3.IntegrityError as exc:
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Invocation already has physical custody") from exc

    @staticmethod
    def _require_binding(row: sqlite3.Row, invocation_key: str, fence: ExecutionFence) -> None:
        if (row["invocation"], row["fence"]) != (invocation_key, canonical_json(fence)):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Execution fence does not hold this reservation")

    def mark_unknown(
        self, ref: ReservationRef | None, invocation_key: str, fence: ExecutionFence, unknown: bool,
    ) -> None:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM reservations WHERE invocation=?", (invocation_key,)).fetchone() if (
                ref is None
            ) else self._reservation(db, ref)
            if row is None:
                return
            self._require_binding(row, invocation_key, fence)
            if row["state"] != "RELEASED":
                db.execute("UPDATE reservations SET state=? WHERE id=?",
                           ("UNKNOWN_HELD" if unknown else "ACTIVE", row["id"]))

    def leased_devices(self, ref: ReservationRef) -> tuple[JSONMap, ...]:
        return tuple(row for row in self.leased_resources(ref) if row["kind"] == "accelerator")

    def leased_resources(self, ref: ReservationRef) -> tuple[JSONMap, ...]:
        """Return the held physical inventory rows, including host CPU and RAM anchors."""
        with self._transaction() as db:
            record = self._reservation(db, ref)
            if record["state"] == "RELEASED":
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Reservation was already released")
            plan = _plan_from_json(record["plan"])
        rows = self._rows(plan.pool)
        selected = [row for row in rows if row["id"] in plan.resource_ids]
        dynamic_hosts = bool(getattr(self.provider, "dynamic_hosts", False))
        if len(selected) != len(plan.resource_ids) or (
            not dynamic_hosts and _static_inventory_digest(rows) != plan.inventory_rev
        ):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Physical inventory changed after reservation")
        if plan.request.gpu_indices:
            if {
                row.get("gpu_index") for row in selected if row["kind"] == "accelerator"
            } != set(plan.request.gpu_indices):
                raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Physical GPU indices changed after reservation")
            order = {index: position for position, index in enumerate(plan.request.gpu_indices)}
            selected.sort(key=lambda row: (
                row["kind"] == "accelerator",
                order.get(row.get("gpu_index"), 0),
                str(row["id"]),
            ))
        if any(row.get("externally_busy") for row in selected):
            raise ProtocolError(ErrorCode.RESOURCE_BUSY, "Reserved device now in use", retryable=True)
        return tuple(selected)

    def release(self, ref: ReservationRef, proof: ReleaseProof) -> ReleaseReceipt:
        self.validate_fence(proof.invocation_key, proof.fence)
        if not proof.evidence_ref or type(proof.tree_terminated) is not bool or (
            type(proof.never_spawned) is not bool or proof.tree_terminated == proof.never_spawned
        ):
            raise ProtocolError(ErrorCode.EXECUTION_UNKNOWN, "Release requires physical termination or no-spawn proof")
        with self._transaction() as db:
            row = self._reservation(db, ref)
            self._require_binding(row, proof.invocation_key, proof.fence)
            if row["state"] != "RELEASED":
                db.execute("DELETE FROM occupancy WHERE reservation=?", (ref.reservation_id,))
                db.execute("UPDATE reservations SET state='RELEASED', release_proof=? WHERE id=?",
                           (canonical_json(proof), ref.reservation_id))
            return ReleaseReceipt(ref, True)
