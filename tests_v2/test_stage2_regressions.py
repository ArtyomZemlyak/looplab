"""Regression coverage for the integrated Stage 2 execution and authority fixes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import errno
from io import StringIO
import json
import os
from pathlib import Path
import socket
import sys
from threading import Event
from time import monotonic

import pytest

from looplab_v2.adapters.authority.sqlite_store import ExecutionReadback, SQLiteAuthorityStore, VaultReadback
from looplab_v2.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab_v2.adapters.delivery.mlflow_sink import MLflowSink
from looplab_v2.bootstrap import build_local_runtime
from looplab_v2.clients import cli, http_server
from looplab_v2.clients.sdk import LoopLabClient, Reply
from looplab_v2.protocol import commands as c, dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.runtime.bash_reconcile import wrap_command
from looplab_v2.runtime.stage_dag import StageDAG
from tests_v2.test_runtime_supervisor import OWNER, _snapshot, _start, _submit, _until


@pytest.fixture
def runtime(tmp_path):
    with build_local_runtime(
        tmp_path / "state", volatile_demo=True, inventory_provider=SimulatedAcceleratorProvider(count=2),
    ) as local:
        yield local


def _client(runtime):
    return LoopLabClient(runtime.service, OWNER, retries=0)


def _cli(runtime, *args):
    out = StringIO()
    status = cli.main(["--json", *args], client=_client(runtime), stdout=out)
    return status, json.loads(out.getvalue())


def test_submit_executes_frozen_tree_and_seals_outputs(runtime, tmp_path, monkeypatch):
    _start(runtime)
    source = tmp_path / "source"
    source.mkdir()
    script = source / "train.sh"
    script.write_text("printf frozen > result")
    manifest = source / "stages.yaml"
    manifest.write_text("""api_version: looplab.stages/v1
stages:
  - id: train
    role: fit
    run: {argv: [bash, train.sh]}
    outputs: {result: result}
  - id: scan
    role: postprocess
    needs: [train]
    inputs: {result: "stage:train/result"}
    run: {argv: [bash, -c, 'test "$(cat "$LOOPLAB_STAGE_DIR/inputs/result")" = frozen']}
""")
    monkeypatch.chdir(source)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(runtime.state_dir))
    code, receipt = _cli(runtime, "submit", "study", "--stages", str(manifest), "--idempotency-key", "frozen")
    assert code == 0, receipt
    script.write_text("exit 72")
    _until(lambda: _snapshot(runtime).attempts[0].state == d.AttemptState.SUCCEEDED, tick=runtime.tick)
    snapshot = _snapshot(runtime)
    assert all(stage.output_manifest_ref for stage in snapshot.stages)
    assert snapshot.attempts[0].source_ref.sha256 == snapshot.attempts[0].source_digest
    assert not (source / "result").exists()


def test_run_uses_authority_and_keeps_empty_cuda_mask(runtime, tmp_path, monkeypatch):
    _start(runtime)
    source = tmp_path / "source"
    source.mkdir()
    monkeypatch.chdir(source)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(runtime.state_dir))
    runtime.supervisor.start()
    code, body = _cli(
        runtime, "run", "--study-id", "study", "--idempotency-key", "managed",
        "--cmd", 'test "${CUDA_VISIBLE_DEVICES+x}" = x && test -z "$CUDA_VISIBLE_DEVICES"',
    )
    assert code == 0, body
    assert body["attempt_id"] == _snapshot(runtime).attempts[0].attempt_id == "managed"


def test_protected_stage_refused_before_any_reservation(runtime):
    _start(runtime)
    stage = d.StageSpec("score", "score", evaluator_ref="contract:eval")
    submitted = runtime.service.submit(c.SubmitExperiment(
        "study", c.ExperimentPayload("exp", "score", "score", "eval", "src", "cfg", (stage,)),
    ), OWNER)
    assert submitted.error.code == ErrorCode.ISOLATION_UNENFORCEABLE
    assert not _snapshot(runtime).attempts
    assert runtime.tick().outbox_deferred == 0


def test_failed_stage_skips_all_descendants_even_with_reverse_ids(runtime, tmp_path):
    _start(runtime)
    _submit(runtime, tmp_path, ("z-fit", "exit 7"), ("m-child", "true"), ("a-grandchild", "true"))
    _until(lambda: _snapshot(runtime).attempts[0].state == d.AttemptState.FAILED, tick=runtime.tick)
    assert {row.stage_id: row.state for row in _snapshot(runtime).stages} == {
        "z-fit": d.StageState.FAILED, "m-child": d.StageState.SKIPPED, "a-grandchild": d.StageState.SKIPPED,
    }


def test_abort_between_stages_finishes_without_launching_second_stage(runtime, tmp_path):
    _start(runtime)
    _submit(runtime, tmp_path, ("first", "true"), ("second", "touch must-not-exist"))
    _until(lambda: any(
        row.stage_id == "second" and row.state == d.StageState.READY for row in _snapshot(runtime).stages
    ), tick=runtime.tick)
    receipt = runtime.service.finish(c.FinishCommand("study", "abort", "", ()), OWNER)
    assert receipt.error is None, receipt.error
    _until(lambda: _snapshot(runtime).studies[0].state == d.StudyState.ABORTED, tick=runtime.tick)
    assert not (tmp_path / "must-not-exist").exists()


def test_parallel_studies_cannot_borrow_finish_facts(runtime):
    from looplab_v2.protocol.dto import BlobPut

    _start(runtime)
    ref = runtime.artifacts.put(BlobPut(), (b"fact",), OWNER).ref
    recorded = runtime.service.submit(c.SubmitArtifact("study", c.ArtifactPayload(ref)), OWNER)
    assert recorded.error is None, recorded.error
    opened = runtime.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("other", "task", required_evidence=(ref.sha256,)), domain="domain",
    ), OWNER)
    assert opened.error is None, opened.error
    refused = runtime.service.finish(c.FinishCommand("other", "complete", "", (ref.sha256,)), OWNER)
    assert refused.error.code == ErrorCode.ADMISSION_REFUSED


def test_supervisor_reopens_after_reconciled_restore(tmp_path):
    root = tmp_path / "state"
    backup = tmp_path / "backup"
    with build_local_runtime(root, volatile_demo=True) as original:
        _start(original)
        assert original.tick().projected_events == 1
        original.authority.backup(backup)
    for file in root.glob("authority.sqlite*"):
        file.unlink()
    restored = SQLiteAuthorityStore.restore(backup, root / "authority.sqlite", volatile_demo=True)
    incarnation = restored.health().store_incarnation_id
    restored.reconcile_restore(
        incarnation, lambda _old, _ids: VaultReadback(incarnation, {}, "vault-readback"),
        lambda _old, _new: ExecutionReadback(incarnation, "empty-native-inventory"),
    )
    with build_local_runtime(root, volatile_demo=True) as fresh:
        report = fresh.tick()
        assert not report.errors
        assert report.projected_events
        assert len(list(root.glob("knowledge-*.sqlite"))) == 2


def test_capped_accelerator_admission_cannot_default_to_zero(runtime):
    opened = runtime.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("study", "task"), domain="domain",
        protocol=c.ProtocolSpec(
            eval_contracts=(d.EvalContract("eval", "scorer", "release", "accuracy"),), device_hours_cap=0,
        ),
    ), OWNER)
    assert opened.error is None, opened.error
    stage = d.StageSpec("train", "fit", ("true",), timeout_s=10, resources=d.ResourceSpec(accelerator_count=1))
    refused = runtime.service.submit(c.SubmitExperiment(
        "study", c.ExperimentPayload("experiment", "attempt", "arm", "eval", "code", "config", (stage,)),
    ), OWNER)
    assert refused.error.code == ErrorCode.ADMISSION_REFUSED


def test_host_allocator_path_shares_gpu_uuid_custody(tmp_path):
    provider = SimulatedAcceleratorProvider(count=2)
    pool = d.PoolRef("local")
    request = d.ResourceSpec(accelerator_count=2, gang=True)
    shared = tmp_path / "host.sqlite"
    with (
        build_local_runtime(tmp_path / "a", volatile_demo=True, inventory_provider=provider,
                            allocator_path=shared) as first,
        build_local_runtime(tmp_path / "b", volatile_demo=True, inventory_provider=provider,
                            allocator_path=shared) as second,
    ):
        plan = first.allocator.plan(request, first.allocator.inventory(pool))
        first.allocator.reserve(plan, d.ActionKey("a"))
        assert isinstance(second.allocator.plan(request, second.allocator.inventory(pool)), d.NoPlacement)


def test_native_inventory_honors_masks_and_external_occupancy(monkeypatch):
    from looplab_v2.adapters.compute import accelerators

    calls = []

    def query(argv, **_kwargs):
        calls.append(argv)
        if argv[1].startswith("--query-gpu"):
            return "0,GPU-a,fixture,1024\n1,GPU-b,fixture,1024\n2,GPU-c,fixture,1024\n"
        return "GPU-a\n"

    monkeypatch.setattr(accelerators, "_query", query)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert accelerators.NvidiaGPUProvider().devices() == () and not calls
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-a,GPU-b")
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", "all")
    assert [row.binding_id for row in accelerators.NvidiaGPUProvider().devices()] == ["GPU-b"]


def test_supervisor_waiting_placements_enter_aging_queue(runtime, tmp_path, monkeypatch):
    _start(runtime)
    _submit(runtime, tmp_path, ("train", "true"))
    enqueue = runtime.allocator.enqueue
    queued = []

    def capture(spec, pool, key):
        queued.append((spec, pool, key))
        return enqueue(spec, pool, key)

    monkeypatch.setattr(runtime.allocator, "enqueue", capture)
    assert not runtime.tick().errors and len(queued) == 1


def test_cas_retry_confirms_directory_sync_after_lost_publication_ack(tmp_path, monkeypatch):
    from looplab_v2.adapters.artifacts import local_cas

    store = local_cas.LocalCASArtifactStore(tmp_path / "store")
    sync_directory = local_cas.sync_directory
    failures = []
    synced = []

    def inject(path):
        if len(path.name) == 2 and path.parent.name == "sha256" and any(path.iterdir()) and not failures:
            failures.append(path)
            raise OSError(errno.ENOSPC, "simulated failure after link")
        synced.append(path)
        return sync_directory(path)

    monkeypatch.setattr(local_cas, "sync_directory", inject)
    with pytest.raises(OSError, match="after link"):
        store.put(d.BlobPut(), [b"payload"], OWNER)
    receipt = store.put(d.BlobPut(), [b"payload"], OWNER)
    assert receipt.verified and failures[0] in synced


def test_abort_delivers_fenced_cancellation_receipt(runtime, tmp_path):
    _start(runtime)
    _submit(runtime, tmp_path, ("fit", "sleep 30"))
    _until(lambda: _snapshot(runtime).stages[0].state == d.StageState.RUNNING, tick=runtime.tick)
    receipt = runtime.service.finish(c.FinishCommand("study", "abort", "", ()), OWNER)
    assert receipt.error is None, receipt.error
    _until(lambda: _snapshot(runtime).studies[0].state == d.StudyState.ABORTED, tick=runtime.tick)
    assert _snapshot(runtime).stages[0].cancel_delivered
    with closing(runtime.authority._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM journal_events WHERE event_type='stage.cancel_delivered'").fetchone()[0]


def test_drawer_requires_a_verified_per_query_producer(runtime):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from looplab_v2.adapters.artifacts.parquet_store import PER_QUERY_SCHEMA, ParquetStore
    from looplab_v2.web.attempt_evidence import read_evidence

    contract = d.EvalContract("eval", "a" * 64, "release", "score")
    experiment = d.Experiment("exp", "study", "arm", contract, 1)
    attempt = d.Attempt("try", "exp", "study", 1, 1, "source", "cfg")
    rows = [{"query_id": row_id, "cluster_id": row_id, "cohort": "head", "weight": 1.0,
             "eligible": True, "metric_name": "score", "value": 0.75} for row_id in ("a", "b")]
    store = ParquetStore(runtime.artifacts)
    trusted = store.write_per_query(
        rows, expected_row_ids=["a", "b"], release_id="release", scorer_closure_sha256=contract.closure_sha256,
        attempt_id="try", access=OWNER,
    )
    info = store.manifest(trusted, OWNER)
    with runtime.artifacts.open(info.artifact, None, OWNER) as source:
        metadata = pq.read_schema(source).metadata
    fake = pa.Table.from_pylist([rows[0], rows[0]], schema=PER_QUERY_SCHEMA).replace_schema_metadata(metadata)
    with pa.BufferOutputStream() as stream:
        pq.write_table(fake, stream)
        raw = runtime.artifacts.put(d.BlobPut("application/vnd.apache.parquet"), [stream.getvalue().to_pybytes()],
                                    OWNER).ref
    forged = runtime.artifacts.put(
        d.BlobPut("application/json"), [d.canonical_json(replace(info, parquet_sha256=raw.sha256))], OWNER,
    ).ref
    full = d.AuthoritySnapshot()
    result = read_evidence(runtime.service, full, replace(attempt, artifact_refs=(forged,)), experiment, [], OWNER)
    assert result["cohort_status"] == "invalid" and not result["cohorts"]
    result = read_evidence(runtime.service, full, replace(attempt, artifact_refs=(trusted,)), experiment, [], OWNER)
    assert result["cohort_status"] == "available" and result["cohorts"][0]["mean"] == 0.75


def test_supervisor_computes_a_pair_from_attached_producer_manifests(runtime, tmp_path):
    from looplab_v2.adapters.artifacts.parquet_store import ParquetStore

    scorer = "a" * 64
    contract = d.EvalContract("eval", scorer, "release", "score")
    opened = runtime.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("study", "task"), domain="domain",
        protocol=c.ProtocolSpec(eval_contracts=(contract,)),
    ), OWNER)
    assert opened.error is None, opened.error
    parquet = ParquetStore(runtime.artifacts)
    evidence = {}
    runtime.supervisor._evidence = lambda observed: evidence[observed.invocation_key]
    for arm, value in (("control", 0.5), ("treatment", 0.75)):
        stage = d.StageSpec("eval", "postprocess", ("true",), cwd=str(tmp_path))
        submitted = runtime.service.submit(c.SubmitExperiment("study", c.ExperimentPayload(
            arm, arm, arm, "eval", "src", "cfg", (stage,), control_exp_id="control" if arm == "treatment" else None,
        )), OWNER)
        assert submitted.error is None, submitted.error
        binding = parquet.write_per_query(
            [{"query_id": row, "cluster_id": row, "cohort": "head", "weight": 1.0,
              "eligible": True, "metric_name": "score", "value": value} for row in ("a", "b")],
            expected_row_ids=["a", "b"], release_id="release", scorer_closure_sha256=scorer,
            attempt_id=arm, access=OWNER,
        )
        invocation = submitted.response["stages"][0].invocation_key
        evidence[invocation] = d.StageEvidence(
            d.MeasurementValidity.VALID_OBSERVED, {"score": value}, (binding,), binding.sha256,
        )
    _until(lambda: any(
        row.kind == "paired_comparison" and row.state == d.ObligationState.SATISFIED
        for row in _snapshot(runtime).obligations
    ), tick=runtime.tick)
    pair = next(row for row in _snapshot(runtime).obligations if row.kind == "paired_comparison")
    assert pair.receipt.payload["delta"] == 0.25
    assert pair.receipt.payload["scientific_assessment"] == d.ScientificAssessment.EXPLORATORY_ONLY


def test_study_drains_until_physical_release(runtime, tmp_path, monkeypatch):
    _start(runtime)
    _submit(runtime, tmp_path, ("train", "true"))
    release = runtime.allocator.release

    def fail_release(*_args):
        raise OSError("injected release failure")

    monkeypatch.setattr(runtime.allocator, "release", fail_release)
    _until(lambda: _snapshot(runtime).attempts[0].state == d.AttemptState.SUCCEEDED, tick=runtime.tick)
    halted = runtime.service.finish(c.FinishCommand("study", "complete", "", ()), OWNER)
    assert halted.response["study"].state == d.StudyState.DRAINING
    assert _snapshot(runtime).stages[0].release_pending
    monkeypatch.setattr(runtime.allocator, "release", release)
    _until(lambda: _snapshot(runtime).studies[0].state == d.StudyState.COMPLETED, tick=runtime.tick)


def test_watermark_read_failure_cannot_stop_physical_queue(runtime, tmp_path, monkeypatch):
    _start(runtime)
    _submit(runtime, tmp_path, ("train", "true"))

    def broken(_namespace):
        raise OSError("unavailable projection")

    monkeypatch.setattr(runtime.knowledge, "watermark", broken)
    def tick():
        report = runtime.tick()
        assert any("unavailable projection" in error for error in report.errors)
        return replace(report, errors=())

    _until(lambda: _snapshot(runtime).attempts[0].state == d.AttemptState.SUCCEEDED, tick=tick)


def test_sink_retries_exact_event_and_rejects_empty_ack(runtime):
    _start(runtime)
    actions = []

    class Sink:
        def deliver(self, batch, key):
            actions.append((batch, key))
            if len(actions) == 1:
                return d.DeliveryReceipt(d.Cursor(), 0)
            return d.DeliveryReceipt(batch.cursor, len(batch.events))

    runtime.service.event_sink = Sink()
    assert runtime.tick().errors
    runtime.service.start(c.StartCommand(create_spec=c.CreateStudySpec("later", "task"), domain="domain"), OWNER)
    assert runtime.tick().sink_events_queued == 2
    assert actions[0] == actions[1]


def test_tracker_has_one_drainer_per_spool(tmp_path):
    sink = MLflowSink(tmp_path / "spool")
    event = d.AuthorityEvent("event", "ns", "run", "study.started", seq=1)
    sink.deliver(d.DeliveryBatch((event,), d.Cursor(1)), d.ActionKey("key"))
    entered, finish = Event(), Event()
    delivered = []

    class Tracker:
        def record(self, row):
            delivered.append(row["event_id"])
            entered.set()
            assert finish.wait(5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(sink.drain, Tracker())
        assert entered.wait(5)
        next_drain = pool.submit(sink.drain, Tracker())
        finish.set()
        assert sorted((first.result(5), next_drain.result(5))) == [0, 1]
    assert delivered == ["event"]


def test_agent_restart_replays_durable_invocation_receipt(tmp_path):
    from looplab_v2.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend

    marker = tmp_path / "ran"
    registry = BackendRegistry({"fixture": BackendSpec(
        (sys.executable, "-c", f"open({str(marker)!r}, 'a').write('x'); print('done')"), "fixture",
    )})
    journal = tmp_path / "invocations.sqlite"
    key = d.ActionKey("stable")
    claim = d.ClaimToken("ob", 1, "operator", datetime.now(timezone.utc) + timedelta(minutes=5))
    invocation = d.AgentInvocation(d.TaskEnvelope("ob", "digest", 1, "schema"), "fixture", "cpu", claim, 5)
    original = ExecBackend(registry, state_path=journal)
    ref = original.invoke(invocation, key).ref
    expected = original.wait(ref, 8)
    assert expected.state == "SUCCEEDED"
    reopened = ExecBackend(registry, state_path=journal)
    assert reopened.invoke(invocation, key) == expected
    assert marker.read_text() == "x"


def test_vault_checks_revised_fence_before_burning_ticket(tmp_path):
    from looplab_v2.adapters.isolation.blind_vault import (
        SCORE_CAPABILITY, VAULT_AUDIENCE, BlindVaultService, LockboxLedger, LockboxManifest, ScoringBinding,
        TicketState, encode_predictions,
    )
    from looplab_v2.adapters.isolation.owner_auth import PrincipalAuthenticator

    ledger = LockboxLedger(tmp_path / "vault", create=True)
    ledger.fence_authority("ns", None, "old")
    binding = ScoringBinding("old", "attempt", "b" * 64, "c" * 64)
    manifest = LockboxManifest("ns", "study", "release", "a" * 64, 2, binding)
    auth = PrincipalAuthenticator(worker_key=b"v" * 32)
    token = auth.issue_worker("scorer", "ns", (SCORE_CAPABILITY,), audience=VAULT_AUDIENCE, scope="ticket")
    ledger.mint("ticket", manifest, principal_id="worker:scorer")
    reads = []
    vault = BlindVaultService(auth, ledger, lambda plan: reads.append(plan) or (1.0, 0.0), signing_key=b"r" * 32)
    with pytest.raises(ProtocolError) as wrong:
        vault.score(token, "ticket", "a" * 48, encode_predictions([1.0, 0.0]))
    assert wrong.value.code == ErrorCode.INVALID_REQUEST
    assert ledger.fence_authority("ns", "old", "new") == ()
    with pytest.raises(ProtocolError) as stale:
        vault.score(token, "ticket", "b" * 48, encode_predictions([1.0, 0.0], binding=binding))
    assert stale.value.code == ErrorCode.EXECUTION_UNKNOWN
    assert not reads and ledger.ticket_state("ticket") == TicketState.MINTED


def test_owner_can_replace_stale_socket_but_not_live_socket(tmp_path):
    address = tmp_path / "ll.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(address))
        listener.listen()
        with pytest.raises(ValueError, match="live listener"), http_server._socket_lock(address):
            pytest.fail("live socket was replaced")
    with http_server._socket_lock(address):
        assert not address.exists()


def test_sdk_refuses_unbound_success_and_retries_same_key():
    arguments = []

    def fetch(_verb, request):
        arguments.append(request)
        return Reply(200, {"response": {"study": {}}})

    client = LoopLabClient(transport=fetch, retries=1, backoff_s=0)
    reply = client.invoke("start", {"domain": "demo", "create_spec": {"study_id": "s", "task_key": "toy"},
                                    "idempotency_key": "one"})
    assert reply.error().code == ErrorCode.EXECUTION_UNKNOWN
    assert len(arguments) == 2 and arguments[0] == arguments[1]


def test_wrapped_nonzero_exit_is_not_a_successful_attempt(runtime, tmp_path, monkeypatch):
    _start(runtime)
    monkeypatch.setenv("LOOPLAB_STATE_DIR", str(runtime.state_dir))
    code, body = _cli(runtime, "wrap", "--study-id", "study", "--run-dir", str(tmp_path / "wrapped"),
                      "--", "bash", "-c", "exit 7")
    assert code == 7
    assert body["submission"]["response"]["attempt"]["execution_outcome"] == "FAILED"


def test_wrap_confirms_background_tree_is_gone(tmp_path):
    marker = tmp_path / "late"
    wrap_command(("bash", "-c", f'(sleep 1; touch "{marker}") & echo $!'), tmp_path / "wrap")
    pid = int((tmp_path / "wrap" / "stdout.log").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_doc92_stage_resources_are_loadable(tmp_path):
    doc = Path(__file__).resolve().parents[1] / "docs" / "92-looplab-2-master-architecture-2026-12-08.md"
    content = doc.read_text().split("# stages.yaml", 1)[1].split("```", 1)[0].split("\n", 1)[1]
    file = tmp_path / "stages.yaml"
    file.write_text(content)
    stages = StageDAG.from_yaml(file, cache_dir=tmp_path / "cache").stages
    assert stages[1].resources.accelerator_count == 2 and stages[1].resources.gang


def test_sqlite_version_checked_before_creating_state(tmp_path, monkeypatch):
    from looplab_v2.adapters.authority import sqlite_store

    monkeypatch.setattr(sqlite_store.sqlite3, "sqlite_version_info", (3, 44, 9))
    file = tmp_path / "authority"
    with pytest.raises(ProtocolError, match="3.45"):
        SQLiteAuthorityStore(file)
    assert not file.exists()


def test_wait_notices_a_commit_from_an_independent_kernel(runtime):
    _start(runtime)
    from looplab_v2 import create_kernel

    independent = create_kernel(runtime.authority)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_wait = Event()
        started = monotonic()

        def wait_for_finish():
            in_wait.set()
            return runtime.service.wait(c.WaitCommand(("study",), timeout_s=4), OWNER)

        result = pool.submit(wait_for_finish)
        assert in_wait.wait(2)
        independent.finish(c.FinishCommand("study", "complete", "", ()), OWNER)
        assert result.result(2)["settled"] == ["study"]
        assert monotonic() - started < 2


def test_builtin_enforcement_is_frozen_per_revision(runtime):
    owner = OWNER
    start = runtime.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("heavy", "toy"), domain="domain", preset="heavy-gpu-ddp",
    ), owner)
    assert start.error is None, start.error
    original = runtime.authority.snapshot(d.AuthorityQuery(owner.namespace_id, "heavy"), owner).revisions[0]
    prior = {row.blade_id: row.enforcement for row in original.blade_manifests}
    assert prior["temporal-leakage"] == "blocking"
    updated = runtime.service.submit(c.SubmitAmend(
        "heavy", c.AmendPayload("change gate", blade_enforcement={"temporal-leakage": "off"}), protocol_rev=1,
    ), owner).response["protocol"]
    assert updated.admission_digest != original.admission_digest
    assert updated.protocol_rev == 2
    old_active = runtime.blades.active(owner.namespace_id, d.PolicySnapshot(original))
    new_active = runtime.blades.active(owner.namespace_id, d.PolicySnapshot(updated))
    assert "temporal-leakage" in {row.blade_id for row in old_active}
    assert "temporal-leakage" not in {row.blade_id for row in new_active}
