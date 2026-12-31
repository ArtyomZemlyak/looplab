"""Default local composition root wiring all concrete LoopLab 2.0 adapters."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
import os
import subprocess
import sys
from typing import TYPE_CHECKING

from looplab import create_kernel
from looplab.protocol.scratch import resolve_scratch_dir, scratch_tempdir
from looplab.adapters.agents.exec_backend import BackendRegistry, ExecBackend
from looplab.adapters.agents.worker_pool import WorkerPool
from looplab.adapters.artifacts.local_cas import LocalCASArtifactStore
from looplab.adapters.artifacts.parquet_store import ParquetStore
from looplab.adapters.authority.sqlite_store import SQLiteAuthorityStore, check_local_filesystem
from looplab.adapters.compute.accelerators import InventoryProvider, LocalInventoryProvider
from looplab.adapters.compute.allocator import GangResourceAllocator
from looplab.adapters.compute.local_process import LocalProcessBackend
from looplab.adapters.compute.remote_worker import CompositeComputeBackend
from looplab.adapters.delivery.confluence_plugin import ConfluenceDataCenterREST, ConfluencePublisher
from looplab.adapters.delivery.markdown_publisher import MarkdownReportPublisher
from looplab.adapters.delivery.mlflow_sink import MLflowSink
from looplab.adapters.delivery.outbox_publisher import FencedPublisher, PublicationOutbox
from looplab.adapters.isolation.backends import L0CooperativeBoundary, L1SupervisedBoundary
from looplab.adapters.isolation.profiles import BoundaryBackend, ProfileIsolationProvider
from looplab.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab.adapters.knowledge.sync_connectors import MarkdownWikiKnowledgeSync
from looplab.blades.dispatcher import BladeDispatcher
from looplab.blades.registry import FixtureLoader, SQLiteBladeRegistry
from looplab.core.policy import PRESETS
from looplab.core.ports import Publisher
from looplab.core.service import KernelService
from looplab.packs.builtin_blades import apply_preset, install_builtin_packs
from looplab.protocol import dto as d
from looplab.runtime.acceptance import SchemaReadbackVerifier, WaveManifestVerifier
from looplab.runtime.managed_stage import ManagedStageFiles
from looplab.runtime.paired_comparison import LocalComparison
from looplab.runtime.project_config import ProjectConfig, discover_project_config
from looplab.runtime.receipts import build_report_bundle
from looplab.runtime.supervisor import RuntimeSupervisor, SupervisorTickReport
from looplab.runtime.workspace import contained_path
from looplab.web.approval_controls import human_acceptance

if TYPE_CHECKING:
    from fastapi import FastAPI
    from looplab.clients.http_server import HeaderAuth
    from looplab.web.app import Director


@dataclass
class LocalRuntime:
    """Coherent local LoopLab 2.0 runtime backed by concrete durable adapters."""

    state_dir: Path
    namespace_id: str
    owner: d.AccessContext
    authority: SQLiteAuthorityStore
    knowledge: SQLiteKnowledgeStore
    knowledge_sync: MarkdownWikiKnowledgeSync
    artifacts: LocalCASArtifactStore
    allocator: GangResourceAllocator
    compute: LocalProcessBackend | CompositeComputeBackend
    isolation: ProfileIsolationProvider
    agent: ExecBackend
    waves: WorkerPool
    event_sink: MLflowSink
    publications: PublicationOutbox
    blades: SQLiteBladeRegistry
    dispatcher: BladeDispatcher
    supervisor: RuntimeSupervisor
    service: KernelService
    schema_verifier: SchemaReadbackVerifier | None = None
    stage_files: ManagedStageFiles | None = None
    project_config: ProjectConfig | None = None
    external_pack_errors: tuple[dict[str, str], ...] = ()
    bundle_extensions: list[Callable[[d.AuthoritySnapshot, str, d.AccessContext], Mapping[str, object]]] = field(
        default_factory=list,
    )

    def register_bundle_extension(
        self, extension: Callable[[d.AuthoritySnapshot, str, d.AccessContext], Mapping[str, object]],
    ) -> None:
        """Register an extension hook merged into looplab.report-bundle/v1 domain_extensions."""
        if not callable(extension):
            raise ValueError("Bundle extension must be callable")
        self.bundle_extensions.append(extension)

    def register_schema(self, schema_ref: str, schema: Mapping[str, object]) -> None:
        """Register a named JSON Schema on the local SCHEMA_READBACK acceptance verifier."""
        if self.schema_verifier is None:
            raise RuntimeError("No schema readback verifier is attached to this runtime")
        self.schema_verifier.register(schema_ref, schema)

    def register_report_validator(
        self,
        schema_ref: str,
        validator: Callable[[d.Obligation, Mapping[str, object]], d.AcceptanceReceipt | Mapping[str, object] | None],
    ) -> None:
        """Register a deterministic project validator invoked during SCHEMA_READBACK acceptance."""
        if self.schema_verifier is None:
            raise RuntimeError("No schema readback verifier is attached to this runtime")
        self.schema_verifier.register_validator(schema_ref, validator)

    def tick(self) -> SupervisorTickReport:
        """Advance projection, blade dispatch, outbox delivery, and stage reconciliation once."""
        return self.supervisor.tick()

    def apply_preset(
        self, preset: str, *, policy: d.PolicySnapshot | None = None, actor: d.OwnerGrant | None = None,
    ) -> tuple[d.FrozenManifest, ...]:
        """Switch built-in pack enforcement to the named preset for the active policy."""
        return apply_preset(self.blades, preset, policy=policy, actor=actor or d.OwnerGrant(self.owner))

    def sync_knowledge(self, access: d.AccessContext, *, limit: int = 500) -> d.ProjectionReceipt:
        """Project newly committed authority events into the local knowledge graph."""
        from looplab.protocol.errors import ErrorCode, ProtocolError

        total = 0
        current = self.knowledge.watermark(access.namespace_id)
        stale_retries = 0
        while True:
            page = self.authority.events(d.Cursor(current.last_authority_seq), limit, access)
            if not page.items:
                return d.ProjectionReceipt(current, total)
            target = d.ProjectionWatermark(access.namespace_id, page.items[-1].seq)
            try:
                receipt = self.knowledge.apply(d.ProjectionBatch(access.namespace_id, page.items, target), current)
            except ProtocolError as err:
                if err.code == ErrorCode.PROTOCOL_REV_CONFLICT and stale_retries < 8:
                    stale_retries += 1
                    current = self.knowledge.watermark(access.namespace_id)
                    continue
                raise
            stale_retries = 0
            total += receipt.applied
            current = receipt.watermark
            if page.next_cursor is None:
                return d.ProjectionReceipt(current, total)

    def create_http_app(self, *, auth: HeaderAuth | None = None) -> FastAPI:
        from looplab.clients.http_server import create_app
        from looplab.web.app import mount_json_projections

        app = create_app(self.service, auth=auth)
        mount_json_projections(
            app,
            self.service,
            publications=self.publications,
            run_blade=self.supervisor.run_blade,
        )
        app.state.external_pack_errors = self.external_pack_errors
        app.state.state_dir = str(self.state_dir)
        if self.project_config is not None and self.project_config.workspace is not None:
            app.state.workspace = str(self.project_config.workspace)
        app.state.on_mutation = self.supervisor.wake
        return app

    def create_web_app(
        self, *, auth: HeaderAuth | None = None, director: Director | None = None,
        attempt_detail: Callable[[d.Attempt, d.AccessContext], Mapping] | None = None,
        approve_obligation: Callable[[d.Obligation, d.AccessContext, Mapping], object] | None = None,
    ) -> FastAPI:
        from looplab.web.app import create_app

        app = create_app(
            self.service, auth=auth, director=director, publications=self.publications,
            attempt_detail=attempt_detail, approve_obligation=approve_obligation, run_blade=self.supervisor.run_blade,
        )
        app.state.external_pack_errors = self.external_pack_errors
        app.state.state_dir = str(self.state_dir)
        if self.project_config is not None and self.project_config.workspace is not None:
            app.state.workspace = str(self.project_config.workspace)
        app.state.on_mutation = self.supervisor.wake
        return app

    def close(self) -> None:
        """Stop background work before closing every persistent adapter handle."""
        timeout_s = float(os.getenv("LOOPLAB_SHUTDOWN_TIMEOUT_S", "15.0"))
        if not self.supervisor.stop(timeout_s=timeout_s):
            raise TimeoutError("The runtime supervisor is still draining; call close again after it stops")
        for store_obj in (
            self.blades, self.allocator, self.publications, self.knowledge, self.knowledge_sync,
        ):
            with suppress(Exception):
                db_handle = getattr(store_obj, "_db", None)
                if db_handle is not None:
                    db_handle.execute("PRAGMA wal_checkpoint(PASSIVE)")
                elif callable(conn_fn := getattr(store_obj, "_connect", None)):
                    with closing(conn_fn()) as conn:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        try:
            with ExitStack() as cleanup:
                cleanup.callback(self.blades.close)
                cleanup.callback(self.allocator.close)
                cleanup.callback(self.knowledge.close)
                cleanup.callback(self.knowledge_sync.close)
        finally:
            with suppress(Exception):
                with closing(self.authority._connect()) as conn:
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

    def __enter__(self) -> LocalRuntime:
        """Return the constructed runtime for use in a context manager."""
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _build_knowledge(
    root: Path, owner: d.AccessContext, wiki_dir: str | Path | None, cleanup: ExitStack, incarnation: str,
) -> tuple[SQLiteKnowledgeStore, MarkdownWikiKnowledgeSync]:
    """Open the knowledge store and its wiki journal, registering both for rollback."""
    # A restored journal can reuse sequence numbers with different content.
    # Preserve the old projection and rebuild into the current generation.
    knowledge = SQLiteKnowledgeStore(root / f"knowledge-{incarnation}.sqlite")
    cleanup.callback(knowledge.close)
    knowledge.grant_access(owner.namespace_id, owner.principal_id)
    sync = MarkdownWikiKnowledgeSync(
        wiki_dir if wiki_dir is not None else root / "wiki",
        knowledge, owner, state_path=root / "wiki_sync.sqlite",
    )
    cleanup.callback(sync.close)
    return knowledge, sync


def _install_external_packs(runtime: LocalRuntime) -> tuple[dict[str, str], ...]:
    """Invoke external domain pack installers registered via `entry_points(group='looplab.packs')`."""
    from importlib.metadata import entry_points

    errors: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    eps = sorted(entry_points(group="looplab.packs"), key=lambda ep: (ep.name, ep.value))
    for ep in eps:
        identity = (ep.name, ep.value)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            target = ep.load()
            installer = target if callable(target) else getattr(target, "install", None)
            if callable(installer):
                installer(runtime)
        except Exception as exc:  # noqa: BLE001 — broken external pack must not break runtime bootstrap
            errors.append({"pack": ep.name, "entry_point": ep.value, "error": f"{type(exc).__name__}: {exc}"})
    return tuple(errors)


def _make_reporting_subprocess_validator(
    reporting: Mapping[str, object], workspace: Path, artifacts: LocalCASArtifactStore, access: d.AccessContext,
) -> Callable[[d.Obligation, Mapping[str, object]], d.AcceptanceReceipt] | None:
    raw_cmd = reporting.get("validator_cmd")
    raw_script = reporting.get("validator_script")
    if not raw_cmd and not raw_script:
        return None
    timeout_s = float(reporting.get("validator_timeout_s", 20.0))
    if timeout_s <= 0:
        timeout_s = 20.0

    def _validate(_obligation: d.Obligation, target: Mapping[str, object]) -> d.AcceptanceReceipt:
        with scratch_tempdir(prefix="looplab-report-val-") as tmp:
            tmp_dir = Path(tmp)
            draft_json = tmp_dir / "report_card.json"
            content_path = tmp_dir / "content.body"
            bundle_path = tmp_dir / "report_bundle.json"
            attachments_dir = tmp_dir / "attachments"
            attachments_dir.mkdir(parents=True, exist_ok=True)
            output_json = tmp_dir / "validator_output.json"
            draft_json.write_bytes(d.canonical_json(target))

            bundle_sha = (
                target.get("bundle_ref")
                or (_obligation.envelope.context.get("bundle_ref") if isinstance(_obligation.envelope.context, Mapping) else None)
                or (_obligation.envelope.inputs.get("bundle_ref") if isinstance(_obligation.envelope.inputs, Mapping) else None)
            )
            if isinstance(bundle_sha, Mapping):
                bundle_sha = bundle_sha.get("sha256")
            if isinstance(bundle_sha, str) and len(bundle_sha) == 64:
                try:
                    with artifacts.open(d.ArtifactRef(bundle_sha), None, access) as stream:
                        raw_bundle = stream.read()
                    if sha256(raw_bundle).hexdigest() != bundle_sha:
                        return d.AcceptanceReceipt(False, reason="Report bundle_ref failed SHA-256 verification")
                    bundle_path.write_bytes(raw_bundle)
                except Exception as exc:  # noqa: BLE001
                    return d.AcceptanceReceipt(False, reason=f"Unable to materialize report bundle_ref: {exc}")

            content_sha = target.get("content_ref")
            if not content_sha and isinstance(target.get("publication_draft"), Mapping):
                cref = target["publication_draft"].get("content_ref")
                content_sha = cref.get("sha256") if isinstance(cref, Mapping) else cref
            if isinstance(content_sha, str) and len(content_sha) == 64:
                try:
                    with artifacts.open(d.ArtifactRef(content_sha), None, access) as stream:
                        raw_content = stream.read()
                    if sha256(raw_content).hexdigest() != content_sha:
                        return d.AcceptanceReceipt(False, reason="Report content_ref failed SHA-256 verification")
                    content_path.write_bytes(raw_content)
                except Exception as exc:  # noqa: BLE001
                    return d.AcceptanceReceipt(False, reason=f"Unable to materialize report content_ref: {exc}")

            raw_attachments = (
                target.get("attachments")
                or (target.get("target", {}).get("attachments") if isinstance(target.get("target"), Mapping) else None)
                or (
                    target.get("publication_draft", {}).get("attachments")
                    if isinstance(target.get("publication_draft"), Mapping) else None
                )
                or ()
            )
            if isinstance(raw_attachments, (list, tuple)):
                for item in raw_attachments:
                    if not isinstance(item, Mapping):
                        return d.AcceptanceReceipt(False, reason="Report attachment entry must be an object")
                    fname = item.get("filename")
                    if (
                        not isinstance(fname, str) or not fname or fname in {".", ".."}
                        or any(ch in fname for ch in ("/", "\\", '"', "\r", "\n", "\0"))
                    ):
                        return d.AcceptanceReceipt(False, reason=f"Unsafe report attachment filename {fname!r}")
                    att_sha = str(item.get("artifact_ref") or item.get("sha256") or "").strip().lower()
                    exp_sha = str(item.get("sha256") or att_sha).strip().lower()
                    if len(att_sha) != 64 or att_sha != exp_sha:
                        return d.AcceptanceReceipt(False, reason=f"Report attachment {fname!r} lacks a 64-hex SHA-256")
                    try:
                        with artifacts.open(d.ArtifactRef(att_sha), None, access) as stream:
                            att_bytes = stream.read()
                        if sha256(att_bytes).hexdigest() != exp_sha:
                            return d.AcceptanceReceipt(False, reason=f"Report attachment {fname!r} failed SHA-256 check")
                        (attachments_dir / fname).write_bytes(att_bytes)
                    except Exception as exc:  # noqa: BLE001
                        return d.AcceptanceReceipt(False, reason=f"Unable to materialize attachment {fname!r}: {exc}")

            page_id = ""
            if isinstance(target.get("publication_draft"), Mapping):
                prev = target["publication_draft"].get("preview")
                if isinstance(prev, Mapping) and prev.get("page_id"):
                    page_id = str(prev["page_id"])
            subs = {
                "draft_json": str(draft_json),
                "content_path": str(content_path),
                "bundle_path": str(bundle_path),
                "attachments_dir": str(attachments_dir),
                "output_json": str(output_json),
                "page_id": page_id,
            }
            if isinstance(raw_cmd, (list, tuple)) and raw_cmd:
                argv = [str(tok).format(**subs) for tok in raw_cmd]
            else:
                script_p = Path(str(raw_script))
                if not script_p.is_absolute():
                    script_p = contained_path(workspace, str(raw_script))
                argv = [sys.executable, str(script_p), str(draft_json)]
            env = {
                **os.environ,
                "CUDA_VISIBLE_DEVICES": "",
                "LOOPLAB_REPORT_CARD_JSON": str(draft_json),
                "LOOPLAB_REPORT_CONTENT_PATH": str(content_path),
                "LOOPLAB_REPORT_BUNDLE_JSON": str(bundle_path),
                "LOOPLAB_REPORT_ATTACHMENTS_DIR": str(attachments_dir),
                "LOOPLAB_REPORT_OUTPUT_JSON": str(output_json),
            }
            try:
                proc = subprocess.run(
                    argv, capture_output=True, text=True, timeout=timeout_s, cwd=str(workspace), env=env,
                )
            except subprocess.TimeoutExpired:
                return d.AcceptanceReceipt(False, retryable=True, reason="Project report validator timed out")
            except OSError as exc:
                return d.AcceptanceReceipt(False, reason=f"Project report validator failed to execute: {exc}")

            parsed: dict[str, object] = {}
            for raw_src in (
                output_json.read_text(encoding="utf-8") if output_json.is_file() else "",
                proc.stdout.strip(),
            ):
                if raw_src:
                    try:
                        val = json.loads(raw_src)
                        if isinstance(val, Mapping):
                            parsed = dict(val)
                            break
                    except ValueError:
                        continue
            errors_val = parsed.get("errors")
            errors_cnt = parsed.get("errors_count")
            has_errors = (
                (isinstance(errors_val, int) and errors_val > 0)
                or (isinstance(errors_val, list) and len(errors_val) > 0)
                or (isinstance(errors_cnt, int) and errors_cnt > 0)
                or parsed.get("overall_ok") is False
            )
            if proc.returncode != 0 or has_errors:
                reason = str(
                    parsed.get("reason")
                    or proc.stderr.strip()
                    or f"Project report validator rejected draft (exit={proc.returncode})"
                )
                return d.AcceptanceReceipt(False, reason=reason, payload=parsed)
            return d.AcceptanceReceipt(True, payload=parsed)

    return _validate


def _auto_build_publisher(
    root: Path, publications: PublicationOutbox, artifacts: LocalCASArtifactStore,
    default_owner: d.AccessContext, namespace_id: str, project_config: ProjectConfig | None,
) -> Publisher | None:
    reporting = project_config.reporting if project_config is not None else {}
    env_mode = os.getenv("LOOPLAB_PUBLISHER", "").strip().lower()
    raw_pub = reporting.get("publisher")
    pub_mode = env_mode
    connector_id = "markdown"
    reports_dir_raw: object = None
    if not pub_mode:
        if isinstance(raw_pub, str):
            pub_mode = raw_pub.strip().lower()
        elif isinstance(raw_pub, Mapping):
            pub_mode = str(raw_pub.get("mode") or raw_pub.get("type") or "").strip().lower()
            connector_id = str(raw_pub.get("connector_id") or connector_id)
            reports_dir_raw = raw_pub.get("reports_dir")
        elif isinstance(reporting.get("confluence"), Mapping):
            pub_mode = "confluence_dc"
    if isinstance(raw_pub, Mapping) and raw_pub.get("connector_id"):
        connector_id = str(raw_pub["connector_id"])
    if pub_mode == "markdown":
        reports_dir = Path(str(reports_dir_raw or reporting.get("reports_dir") or (root / "reports")))
        if not reports_dir.is_absolute():
            reports_dir = root / reports_dir
        inner = MarkdownReportPublisher(reports_dir, artifacts, default_owner, connector_id=connector_id)
        return FencedPublisher(publications, inner)
    if pub_mode in {"confluence", "confluence_dc"}:
        url = os.getenv("CONFLUENCE_URL", "").strip()
        token = os.getenv("CONFLUENCE_TOKEN", "").strip()
        if not url or not token:
            return None
        auth_header = token if token.lower().startswith(("bearer ", "basic ")) else f"Bearer {token}"
        conf_cfg = reporting.get("confluence") if isinstance(reporting.get("confluence"), Mapping) else {}
        conf_connector = str(conf_cfg.get("connector_id") or (connector_id if connector_id != "markdown" else "confluence"))

        def _read_blob(ref: d.ArtifactRef, ns: str) -> bytes:
            access = d.AccessContext(default_owner.principal_id, ns, default_owner.session_id, default_owner.role)
            with artifacts.open(ref, None, access) as stream:
                return stream.read()

        remote = ConfluenceDataCenterREST(url, auth_header)
        inner = ConfluencePublisher(
            publications, remote, read_blob=_read_blob, connector_id=conf_connector, namespace_id=namespace_id,
        )
        return FencedPublisher(publications, inner)
    return None


def _build_isolation(
    root: Path, overrides: Mapping[d.IsolationContour, BoundaryBackend] | None,
) -> ProfileIsolationProvider:
    """Create the standard local contours and apply operator-supplied backends."""
    isolation_dir = root / "isolation"
    isolation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    boundaries: dict[d.IsolationContour, BoundaryBackend] = {
        d.IsolationContour.L0: L0CooperativeBoundary(),
        d.IsolationContour.L1: L1SupervisedBoundary(root=isolation_dir),
    }
    if overrides:
        boundaries.update(overrides)
    return ProfileIsolationProvider(boundaries, state_dir=isolation_dir / ".boundaries")


def build_local_runtime(
    state_dir: str | Path, *, namespace_id: str = "local", owner_principal: str = "local-owner",
    preset: str | None = "classic-ml-fast", install_packs: bool = True,
    volatile_demo: bool = False, inventory_provider: InventoryProvider | None = None,
    prefetch_depth: int | None = None, allocator_path: str | Path | None = None, allocator_aging_s: float = 30,
    isolation_backends: Mapping[d.IsolationContour, BoundaryBackend] | None = None,
    agent_registry: BackendRegistry | None = None, provider_limits: Mapping[str, int] | None = None,
    publisher: Publisher | None = None, wiki_dir: str | Path | None = None,
    publisher_factory: Callable[[PublicationOutbox, LocalCASArtifactStore, d.AccessContext], Publisher] | None = None,
    validate_admission: Callable[[d.Study, d.Experiment, tuple[d.StageSpec, ...]], None] | None = None,
    fixture_loader: FixtureLoader | None = None,
    accept: Mapping[d.AcceptanceMode, Callable[[d.Obligation, d.JSONMap], d.AcceptanceReceipt]] | None = None,
    open_evaluators: Mapping[str, tuple[str, ...]] | None = None,
    workspace: str | Path | None = None,
    configure_blades: Callable[
        [SQLiteBladeRegistry, d.OwnerGrant], Callable[[d.Study], tuple[d.FrozenManifest, ...]],
    ] | None = None,
    verify_protected: Callable[[d.ProtectedAdmission | d.ProtectedDisclosure], bool] | None = None,
    protected_execution: Callable[[d.Attempt, tuple[d.StageSpec, ...], d.AccessContext], None] | None = None,
    wait_for_change: Callable[[d.Cursor, float, d.AccessContext], None] | None = None,
    remote_workers: Sequence[Mapping[str, str]] | None = None,
    enable_local_compute: bool = True,
    worker_token_file: str | Path | None = None,
    default_worker_token: str | None = None,
    min_free_disk_gib: float | None = None,
    min_root_free_gib: float | None = None,
    min_shm_free_gib: float | None = None,
    min_state_free_gib: float | None = None,
    scratch_dir: str | Path | None = None,
    auto_report_obligations: bool | None = None,
    report_max_silence_hours: float | None = None,
    report_target_ref: str | None = None,
    reporting_config: Mapping[str, object] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> LocalRuntime:
    """Wire all concrete local adapters and return a runnable LocalRuntime."""
    if publisher is not None and publisher_factory is not None:
        raise ValueError("Configure a publisher or its factory once")
    root = Path(state_dir).resolve()
    check_local_filesystem(root, volatile_demo=volatile_demo)
    root.mkdir(parents=True, exist_ok=True)

    allocator: GangResourceAllocator | None = None

    def lookup_reservation(ref: d.ReservationRef) -> d.ReservationReceipt | None:
        return allocator.lookup_reservation(ref) if allocator is not None else None

    def incarnation() -> str:
        return authority.health().store_incarnation_id

    authority = SQLiteAuthorityStore(
        root / "authority.sqlite", volatile_demo=volatile_demo, reservation_lookup=lookup_reservation, clock=clock,
    )
    default_owner = d.AccessContext(owner_principal, namespace_id, owner_principal, "owner")
    effective_prefetch = (
        prefetch_depth if prefetch_depth is not None
        else (PRESETS[preset].prefetch_depth if preset in PRESETS else 0)
    )

    with ExitStack() as cleanup:
        knowledge, knowledge_sync = _build_knowledge(root, default_owner, wiki_dir, cleanup, incarnation())
        artifacts = LocalCASArtifactStore(root / "artifacts")
        if allocator_path is None:
            configured_allocator = os.getenv("LOOPLAB_ALLOCATOR_PATH")
            allocator_path = (
                Path(configured_allocator).resolve()
                if configured_allocator and inventory_provider is None and not volatile_demo
                else root / "allocator.sqlite"
            )
        if str(allocator_path) != ":memory:":
            allocator_file = Path(allocator_path).resolve()
            check_local_filesystem(allocator_file.parent, volatile_demo=volatile_demo)
            allocator_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            allocator_path = allocator_file
        local_inventory: InventoryProvider | None = None
        if enable_local_compute:
            local_inventory = (
                inventory_provider
                if inventory_provider is not None
                else LocalInventoryProvider(accelerators=() if volatile_demo else None)
            )
        resolved_scratch = resolve_scratch_dir(scratch_dir=scratch_dir, state_dir=root)
        compute = CompositeComputeBackend(
            local=None,
            local_inventory=local_inventory,
            state_dir=root / "processes",
            store_incarnation=incarnation,
            default_worker_token=default_worker_token,
            default_worker_token_file=worker_token_file,
            min_free_disk_gib=min_free_disk_gib,
            min_root_free_gib=min_root_free_gib,
            min_shm_free_gib=min_shm_free_gib,
            min_state_free_gib=min_state_free_gib,
            scratch_dir=resolved_scratch,
        )
        allocator = GangResourceAllocator(
            compute, database=allocator_path, prefetch_depth=effective_prefetch, store_incarnation=incarnation,
            aging_s=allocator_aging_s,
        )
        cleanup.callback(allocator.close)
        if enable_local_compute:
            local_compute = LocalProcessBackend(
                root / "processes",
                allocator=allocator,
                store_incarnation=incarnation,
                local_inventory=local_inventory,
                min_free_disk_gib=min_free_disk_gib,
                min_root_free_gib=min_root_free_gib,
                min_shm_free_gib=min_shm_free_gib,
                min_state_free_gib=min_state_free_gib,
                disk_health_provider=compute.local_disk_health,
            )
            compute.attach_local(local_compute)
        compute.attach_allocator(allocator)
        for worker_spec in remote_workers or ():
            spec_tok_file = worker_spec.get("token_file") or worker_token_file
            compute.register_worker(
                url=str(worker_spec["url"]),
                token=str(worker_spec["token"]),
                host_id=str(worker_spec["host_id"]),
                verify=False,
                token_file=spec_tok_file,
            )
        isolation = _build_isolation(root, isolation_backends)
        agent = ExecBackend(agent_registry, state_path=root / "agent_invocations.sqlite")
        waves = WorkerPool(agent, provider_limits=provider_limits, state_path=root / "waves.sqlite")
        event_sink = MLflowSink(root / "mlflow_spool")
        publications = PublicationOutbox(root / "publications.sqlite")
        blades = SQLiteBladeRegistry(root / "blades.sqlite", fixture_loader=fixture_loader)
        cleanup.callback(blades.close)
        if install_packs and preset is not None:
            install_builtin_packs(blades, preset=preset, actor=d.OwnerGrant(default_owner))
        dispatcher = BladeDispatcher(blades)
        project_dir_raw = workspace if workspace is not None else os.getenv("LOOPLAB_PROJECT_DIR")
        project_config = (
            discover_project_config(Path(project_dir_raw))
            if project_dir_raw is not None and str(project_dir_raw).strip()
            else None
        )
        if publisher_factory is not None:
            publisher = publisher_factory(publications, artifacts, default_owner)
        elif publisher is None:
            publisher = _auto_build_publisher(
                root, publications, artifacts, default_owner, namespace_id, project_config,
            )
        stage_files = ManagedStageFiles(
            root / "stage-work", artifacts, protected_execution=protected_execution,
            open_evaluators=open_evaluators,
            open_evaluator_specs=project_config.evaluator_specs if project_config is not None else None,
            workspace=project_config.workspace if project_config is not None else None,
        )
        resolve_blades = (
            (lambda study: apply_preset(blades, study.preset_id if study.preset_id in PRESETS else "classic-ml-fast",
                                        actor=d.OwnerGrant(default_owner)))
            if install_packs and preset is not None else None
        )

        if configure_blades is not None:
            resolve_blades = configure_blades(blades, d.OwnerGrant(default_owner))

        schema_verifier = SchemaReadbackVerifier(artifacts, default_owner)
        if project_config is not None and project_config.reporting:
            report_validator = _make_reporting_subprocess_validator(
                project_config.reporting, project_config.workspace, artifacts, default_owner,
            )
            if report_validator is not None:
                schema_verifier.register_validator("looplab.report-card/v1", report_validator)
        wave_verifier = WaveManifestVerifier(waves, artifacts, default_owner)
        verifiers = {
            d.AcceptanceMode.HUMAN_APPROVAL: human_acceptance,
            d.AcceptanceMode.KERNEL_RECOMPUTE: LocalComparison(authority, ParquetStore(artifacts), default_owner),
            d.AcceptanceMode.SCHEMA_READBACK: schema_verifier,
            d.AcceptanceMode.WAVE_MANIFEST: wave_verifier,
            **(accept or {}),
        }
        bundle_extensions: list[Callable[[d.AuthoritySnapshot, str, d.AccessContext], Mapping[str, object]]] = []

        def _build_and_store_report_bundle(
            snapshot: d.AuthoritySnapshot, attempt_id: str, access: d.AccessContext,
        ) -> tuple[str, d.JSONMap]:
            merged_ext: dict[str, object] = {}
            for ext_fn in bundle_extensions:
                extra = ext_fn(snapshot, attempt_id, access)
                if isinstance(extra, Mapping):
                    merged_ext.update(extra)
            bundle = build_report_bundle(
                snapshot, attempt_id, artifacts=artifacts, access=access, extensions=merged_ext or None,
            )
            raw = d.canonical_json(bundle)
            receipt = artifacts.put(
                d.BlobPut(
                    media_type="application/json",
                    size_bytes=len(raw),
                    expected_sha256=sha256(raw).hexdigest(),
                ),
                (raw,),
                access,
            )
            return receipt.ref.sha256, bundle

        effective_reporting: dict[str, object] = {}
        if project_config is not None and project_config.reporting:
            effective_reporting.update(project_config.reporting)
        if reporting_config:
            effective_reporting.update(reporting_config)
        env_auto_rep = os.getenv("LOOPLAB_AUTO_REPORT_OBLIGATIONS", "").strip().lower()
        if env_auto_rep in {"1", "true", "yes"}:
            effective_reporting["auto_obligations"] = True
        elif env_auto_rep in {"0", "false", "no"}:
            effective_reporting["auto_obligations"] = False
        env_silence = os.getenv("LOOPLAB_REPORT_MAX_SILENCE_HOURS", "").strip()
        if env_silence:
            with suppress(ValueError):
                effective_reporting["max_silence_hours"] = float(env_silence)
        env_target_ref = os.getenv("LOOPLAB_REPORT_TARGET_REF", "").strip()
        if env_target_ref:
            effective_reporting["target_ref"] = env_target_ref
        if auto_report_obligations is not None:
            effective_reporting["auto_obligations"] = bool(auto_report_obligations)
        if report_max_silence_hours is not None:
            effective_reporting["max_silence_hours"] = float(report_max_silence_hours)
        if report_target_ref is not None and str(report_target_ref).strip():
            effective_reporting["target_ref"] = str(report_target_ref).strip()

        def _record_external_publication(
            study: d.Study, obligation: d.Obligation, receipt: d.AcceptanceReceipt,
        ) -> None:
            rcpt_p = receipt.payload if isinstance(receipt.payload, Mapping) else {}
            publications.record_external_publication(
                namespace_id=study.namespace_id,
                study_id=study.study_id,
                obligation_id=obligation.obligation_id,
                target_ref=str(rcpt_p.get("target_ref") or obligation.envelope.context.get("target_ref") or ""),
                version=str(rcpt_p.get("version") or "1"),
                published_at_utc=str(rcpt_p.get("published_at_utc") or ""),
                covered_attempt_ids=tuple(
                    str(a) for a in (rcpt_p.get("covered_attempt_ids") or ()) if isinstance(a, str) and a.strip()
                ),
                validator_passed=bool(rcpt_p.get("validator_passed") is True and receipt.accepted),
                evidence_ref=str(rcpt_p.get("evidence_ref") or receipt.evidence_ref or ""),
                connector_id=str(
                    rcpt_p.get("connector_id") or obligation.envelope.context.get("connector_id") or "external"
                ),
                validation_report_ref=(
                    str(rcpt_p["validation_report_ref"]) if rcpt_p.get("validation_report_ref") else None
                ),
            )

        def _list_external_publications(ns_id: str, study_id: str | None = None) -> tuple[d.JSONMap, ...]:
            return publications.external_publication_records(ns_id, study_id=study_id)

        service = create_kernel(
            authority, knowledge=knowledge, knowledge_sync=knowledge_sync, artifacts=artifacts, compute=compute,
            allocator=allocator, isolation=isolation, agent=agent, waves=waves, event_sink=event_sink,
            publisher=publisher, blades=blades, accept=verifiers, wait_for_change=wait_for_change,
            validate_execution=stage_files.validate, validate_admission=validate_admission,
            verify_fidelity=stage_files.verify_fidelity,
            resolve_blades=resolve_blades, verify_protected=verify_protected,
            build_report_bundle=_build_and_store_report_bundle,
            reporting_config=effective_reporting or None,
            record_external_publication=_record_external_publication,
            list_external_publications=_list_external_publications,
        )
        if project_config is not None and project_config.workspace is not None:
            service._workspace = str(project_config.workspace)
        elif workspace is not None:
            service._workspace = str(Path(workspace).resolve())
        if getattr(service, "_workspace", None):
            from looplab.runtime.project_config import load_project_default_gate_id, load_project_gates

            _gate_ws = Path(str(service._workspace))

            def _load_default_gate_spec() -> Mapping[str, object] | None:
                gid = load_project_default_gate_id(_gate_ws)
                if not gid:
                    return None
                gates_map = load_project_gates(_gate_ws)
                return gates_map.get(gid)

            service._default_gate_spec_loader = _load_default_gate_spec
        supervisor = RuntimeSupervisor(
            service, default_owner, state_path=root / "supervisor.sqlite",
            dispatcher=dispatcher, publications=publications, stage_files=stage_files,
        )
        service.publication_preview = supervisor.publication_preview
        @cache
        def legacy_positions() -> tuple[int, ...]:
            return authority.legacy_public_positions(namespace_id)

        def translate(position: int) -> int:
            return bisect_right(legacy_positions(), position) if position > 0 else position

        knowledge.migrate_feed_cursor(namespace_id, translate)
        supervisor.migrate_feed_cursor(translate)
        runtime = LocalRuntime(
            state_dir=root, namespace_id=namespace_id, owner=default_owner, authority=authority, knowledge=knowledge,
            knowledge_sync=knowledge_sync, artifacts=artifacts, allocator=allocator, compute=compute,
            isolation=isolation, agent=agent, waves=waves, event_sink=event_sink, publications=publications,
            blades=blades, dispatcher=dispatcher, supervisor=supervisor, service=service,
            schema_verifier=schema_verifier, stage_files=stage_files, project_config=project_config,
            bundle_extensions=bundle_extensions,
        )
        if install_packs:
            runtime.external_pack_errors = _install_external_packs(runtime)
        cleanup.pop_all()
        return runtime


__all__ = ["LocalRuntime", "build_local_runtime"]
