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
import subprocess
import sys
from threading import Event
from time import monotonic

import pytest

from looplab.adapters.authority.sqlite_store import ExecutionReadback, SQLiteAuthorityStore, VaultReadback
from looplab.adapters.compute.accelerators import SimulatedAcceleratorProvider
from looplab.adapters.delivery.mlflow_sink import MLflowSink
from looplab.bootstrap import build_local_runtime
from looplab.clients import cli, http_server
from looplab.clients.sdk import LoopLabClient, Reply
from looplab.protocol import commands as c, dto as d
from looplab.protocol.errors import ErrorCode, ProtocolError
from looplab.runtime.bash_reconcile import wrap_command
from looplab.runtime.stage_dag import StageDAG
from tests.test_runtime_supervisor import OWNER, _snapshot, _start, _submit, _until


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
    script.write_text('test "$STAGE_VALUE" = frozen && printf "$STAGE_VALUE" > result')
    manifest = source / "stages.yaml"
    manifest.write_text("""api_version: looplab.stages/v1
stages:
  - id: train
    role: fit
    run: {argv: [bash, train.sh], env: {STAGE_VALUE: frozen}}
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
    from looplab.protocol.dto import BlobPut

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
    from looplab.adapters.compute import accelerators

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
    rows = accelerators.NvidiaGPUProvider().devices()
    assert [row.binding_id for row in rows if not row.externally_busy] == ["GPU-b"]
    assert rows[0].externally_busy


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
    from looplab.adapters.artifacts import local_cas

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

    from looplab.adapters.artifacts.parquet_store import PER_QUERY_SCHEMA, ParquetStore
    from looplab.web.attempt_evidence import read_evidence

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
    from looplab.adapters.artifacts.parquet_store import ParquetStore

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
    assert pair.receipt.payload["n_train_runs"] == 1 and pair.receipt.payload["between_run_variance_known"] is False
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
    from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend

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
    from looplab.adapters.isolation.blind_vault import (
        SCORE_CAPABILITY, VAULT_AUDIENCE, BlindVaultService, LockboxLedger, LockboxManifest, ScoringBinding,
        TicketState, encode_predictions,
    )
    from looplab.adapters.isolation.owner_auth import PrincipalAuthenticator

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


def test_owner_can_replace_stale_socket_but_not_live_socket(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    address = Path("ll.sock")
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
    from looplab.adapters.authority import sqlite_store

    monkeypatch.setattr(sqlite_store.sqlite3, "sqlite_version_info", (3, 44, 9))
    file = tmp_path / "authority"
    with pytest.raises(ProtocolError, match="3.45"):
        SQLiteAuthorityStore(file)
    assert not file.exists()


def test_wait_notices_a_commit_from_an_independent_kernel(runtime):
    _start(runtime)
    from looplab import create_kernel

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


def test_persistent_allocator_respects_state_dir_and_filesystem_guard(tmp_path, monkeypatch):
    from looplab import bootstrap

    checked_paths = []
    monkeypatch.setattr(
        bootstrap, "check_local_filesystem",
        lambda path, *, volatile_demo=False: checked_paths.append((Path(path), volatile_demo)),
    )
    def stop_init(self, *_args, **_kwargs):
        raise RuntimeError("stop")

    monkeypatch.setattr(SQLiteAuthorityStore, "__init__", stop_init)
    monkeypatch.delenv("LOOPLAB_ALLOCATOR_PATH", raising=False)
    state_dir = tmp_path / "durable-state"
    with pytest.raises(RuntimeError, match="stop"):
        build_local_runtime(state_dir, volatile_demo=False)
    assert all(not str(path).startswith("/tmp/looplab-v2-allocator-") for path, _ in checked_paths)
    assert (state_dir.resolve(), False) in checked_paths


def test_nvidia_occupancy_ignores_blank_lines_and_filters_mig(monkeypatch):
    from looplab.adapters.compute import accelerators

    def query(argv, **_kwargs):
        if argv[1].startswith("--query-gpu"):
            return "0,GPU-a,fixture,1024\n1,GPU-b,fixture,1024\n"
        return "\n\nGPU-a\nMIG-other\n"

    monkeypatch.setattr(accelerators, "_query", query)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("NVIDIA_VISIBLE_DEVICES", raising=False)
    rows = accelerators.NvidiaGPUProvider().devices()
    assert [row.binding_id for row in rows if not row.externally_busy] == ["GPU-b"]
    assert rows[0].externally_busy


def test_exec_backend_capabilities_searches_configured_and_env_path(tmp_path):
    from looplab.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend

    bin_dir = tmp_path / "custom-bin"
    bin_dir.mkdir()
    launcher = bin_dir / "custom-agent-cli"
    launcher.write_text(f"#!{sys.executable}\nimport sys\nprint('ok-from-custom-path')\n")
    launcher.chmod(0o755)
    registry = BackendRegistry({
        "custom": BackendSpec(("custom-agent-cli",), "custom", env={"PATH": str(bin_dir)}),
    })
    backend = ExecBackend(registry, state_path=tmp_path / "agents.sqlite")
    caps = backend.capabilities()
    assert caps.providers == ("custom",)
    assert caps.unavailable_providers == ()


def test_worker_pool_does_not_probe_unused_executables_at_startup(monkeypatch):
    from looplab.adapters.agents.exec_backend import ExecBackend
    from looplab.adapters.agents.worker_pool import WorkerPool

    probes = []

    def missing(command, **_kwargs):
        probes.append(command)
        return None

    monkeypatch.setattr("looplab.adapters.agents.exec_backend.shutil.which", missing)
    pool = WorkerPool(ExecBackend())
    assert not probes
    claim = d.ClaimToken("task", 1, "operator", datetime.now(timezone.utc) + timedelta(seconds=30))
    invocation = d.AgentInvocation(d.TaskEnvelope("task", "input", 1, "schema"), "codex", "model", claim, 10, 0)
    with pytest.raises(ProtocolError, match="no worker capacity"):
        pool.dispatch(d.WaveOrder("test", (invocation,), 1), d.ActionKey("test"))
    assert probes == ["codex"]


def test_unix_socket_peercred_authenticates_owner_and_preserves_worker_token_scope(runtime, monkeypatch):
    from tempfile import TemporaryDirectory
    from threading import Thread
    from time import sleep
    import uvicorn

    worker = d.AccessContext("worker-1", OWNER.namespace_id, "sess-worker", "worker", capabilities=("read",))
    auth = http_server.HeaderAuth(
        owners={"tok-owner": OWNER},
        workers={"tok-worker": worker},
        unix_owners={os.getuid(): OWNER},
    )
    app = http_server.create_app(runtime.service, auth=auth)
    servers = []
    orig_run = uvicorn.Server.run

    def tracked_run(self, sockets=None):
        servers.append(self)
        return orig_run(self, sockets=sockets)

    monkeypatch.setattr(uvicorn.Server, "run", tracked_run)
    with TemporaryDirectory(dir="/tmp", prefix="ll-s-") as short_dir:
        sock_path = Path(short_dir) / "c.sock"
        thread = Thread(
            target=http_server.serve, args=(app,), kwargs={"unix_socket": str(sock_path)}, daemon=True,
        )
        thread.start()
        try:
            deadline = monotonic() + 5.0
            while not (servers and servers[0].started):
                assert monotonic() < deadline, "Unix socket server did not start in time"
                sleep(0.02)
            peer_owner = LoopLabClient(url="http://localhost", unix_socket=str(sock_path), retries=0)
            started = peer_owner.invoke("start", {
                "domain": "demo", "create_spec": {"study_id": "peer-study", "task_key": "toy"},
            })
            assert started.status == 200, started.body
            scoped_worker = LoopLabClient(
                url="http://localhost", unix_socket=str(sock_path), worker_token="tok-worker", retries=0,
            )
            assert scoped_worker.invoke("status", {"study_id": "peer-study"}).status == 200
            forbidden = scoped_worker.invoke("start", {
                "domain": "demo", "create_spec": {"study_id": "worker-study", "task_key": "toy"},
            })
            assert forbidden.status == 403 and forbidden.error().code == ErrorCode.FORBIDDEN_CAPABILITY
            bad_token = LoopLabClient(
                url="http://localhost", unix_socket=str(sock_path), owner_token="wrong-token", retries=0,
            )
            rejected = bad_token.invoke("status", {"study_id": "peer-study"})
            assert rejected.status == 401 and rejected.error().code == ErrorCode.UNAUTHENTICATED
        finally:
            if servers:
                servers[0].should_exit = True
            thread.join(timeout=5)
        assert not sock_path.exists()


def test_cli_sigterm_unlinks_the_listener_before_restart():
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir="/tmp", prefix="ll-stop-") as directory:
        address = Path(directory) / "control.sock"
        command = [sys.executable, "-m", "looplab.clients.cli", "serve", "--volatile-demo",
                   "--state-dir", directory, "--socket", str(address)]
        client = LoopLabClient(url="http://localhost", unix_socket=str(address), retries=0)
        for _ in range(2):
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
                try:
                    _until(lambda: client.invoke("status", {}).status == 200)
                    process.terminate()
                    assert process.wait(timeout=10) == 0
                    assert not address.exists()
                finally:
                    if process.poll() is None:
                        process.kill()


def test_ack_paired_comparison_fact_settles_draining_study_and_postgres_capability(runtime, tmp_path):
    from looplab.adapters.artifacts.parquet_store import ParquetStore
    from looplab.adapters.authority.postgres_store import PostgresAuthorityStore
    from tests.test_authority_store import TIME, _PostgresHarness

    harness = _PostgresHarness(tmp_path / "pg.sqlite")
    pg_plain = PostgresAuthorityStore(harness.connect, retry_delay_s=0, clock=lambda: TIME)
    assert pg_plain.capabilities()["physical_release_confirmation"] is False
    pg_bound = PostgresAuthorityStore(
        harness.connect, retry_delay_s=0, clock=lambda: TIME, reservation_lookup=lambda _ref: None,
    )
    assert pg_bound.capabilities()["physical_release_confirmation"] is True

    scorer = "b" * 64
    contract = d.EvalContract("eval", scorer, "release", "score")
    parquet = ParquetStore(runtime.artifacts)
    evidence = {}
    runtime.supervisor._evidence = lambda observed: evidence[observed.invocation_key]
    opened = runtime.service.start(c.StartCommand(
        create_spec=c.CreateStudySpec("study", "task"), domain="domain",
        protocol=c.ProtocolSpec(eval_contracts=(contract,), prefetch_depth=2, usd_cap=5.0),
    ), OWNER)
    assert opened.error is None, opened.error
    for arm, value in (("control", 0.4), ("treatment", 0.7)):
        stage = d.StageSpec("eval", "postprocess", ("true",), cwd=str(tmp_path))
        submitted = runtime.service.submit(c.SubmitExperiment("study", c.ExperimentPayload(
            arm, arm, arm, "eval", "src", "cfg", (stage,),
            control_exp_id="control" if arm == "treatment" else None,
            estimated_usd=5.0 if arm == "control" else 0.0,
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
        if arm == "control":
            # While control is live and reserves the full $5 cap, prefetch must not mint paid prepare_card work.
            runtime.supervisor._drain(
                _snapshot(runtime).store_incarnation_id, _snapshot(runtime), d.ProjectionWatermark("ns"), [],
            )
            assert not [row for row in _snapshot(runtime).obligations if row.kind == "prepare_card"]
            _until(lambda: _snapshot(runtime).attempts[0].state == d.AttemptState.SUCCEEDED, tick=runtime.tick)
            runtime.authority.transact(d.LockScope(OWNER.namespace_id, ("namespace",)), lambda view, _now: d.CommitPlan(
                changes=d.AuthorityChanges(attempts=(replace(view.get_snapshot(
                    d.AuthorityQuery(OWNER.namespace_id),
                ).attempts[0], usd_spent=0.0, estimated_usd=0.0),)),
            ))

    # Settle stages without running _compare yet so we can require the comparison's evidence_ref on finish.
    orig_compare = runtime.supervisor._compare
    runtime.supervisor._compare = lambda _ob: False
    _until(lambda: all(row.state == d.AttemptState.SUCCEEDED and not any(
        s.release_pending for s in _snapshot(runtime).stages
    ) for row in _snapshot(runtime).attempts), tick=runtime.tick)
    pair = next(row for row in _snapshot(runtime).obligations if row.kind == "paired_comparison")
    expected_ref = runtime.service._accept[d.AcceptanceMode.KERNEL_RECOMPUTE](pair, pair.envelope).evidence_ref
    runtime.authority.transact(d.LockScope(OWNER.namespace_id, ("namespace",)), lambda view, _now: d.CommitPlan(
        changes=d.AuthorityChanges(studies=(replace(
            view.get_snapshot(d.AuthorityQuery(OWNER.namespace_id, "study")).studies[0],
            required_evidence=(expected_ref,),
        ),)),
    ))
    halted = runtime.service.finish(c.FinishCommand("study", "complete", "", ()), OWNER)
    assert halted.response["study"].state == d.StudyState.DRAINING
    runtime.supervisor._compare = orig_compare
    stale = replace(_snapshot(runtime), obligations=())
    effects = runtime.authority.pending_outbox(
        runtime.supervisor.access, expected_incarnation=stale.store_incarnation_id, limit=100,
    )
    work = next(item for item in effects if item.subject_id == pair.obligation_id)
    assert runtime.supervisor._consume(work, stale.store_incarnation_id, stale, d.ProjectionWatermark("ns"))
    assert _snapshot(runtime).studies[0].state == d.StudyState.COMPLETED
    _until(lambda: _snapshot(runtime).studies[0].state == d.StudyState.COMPLETED, tick=runtime.tick)


def test_recover_local_drains_physical_release_and_failed_checkpoint_cleans_run_dir(runtime, tmp_path, monkeypatch):
    _start(runtime)
    stage = d.StageSpec("train", "fit", ("true",), cwd=str(tmp_path), resources=d.ResourceSpec(accelerator_count=1))
    submitted = runtime.service.submit(c.SubmitExperiment(
        "study", c.ExperimentPayload("exp", "att", "arm", "eval", "src", "cfg", (stage,)),
    ), OWNER)
    assert submitted.error is None, submitted.error
    invocation = submitted.response["stages"][0].invocation_key
    # Place and launch the stage, then recover while supervisor loop is stopped.
    incarnation = _snapshot(runtime).store_incarnation_id
    runtime.supervisor._drain(incarnation, _snapshot(runtime), d.ProjectionWatermark(OWNER.namespace_id), [])
    runtime.supervisor._drain(incarnation, _snapshot(runtime), d.ProjectionWatermark(OWNER.namespace_id), [])
    _until(lambda: runtime.service.compute.reconcile(
        runtime.supervisor._lookup(_snapshot(runtime).stages[0]),
    ).state == d.StageState.SUCCEEDED)
    pending = runtime.authority.pending_outbox
    backlog = tuple(d.OutboxItem(d.ActionKey(f"other-{i}"), "local", "study", "other", str(i)) for i in range(125))

    def paged(actor, *, expected_incarnation, limit):
        items = pending(actor, expected_incarnation=expected_incarnation, limit=limit)
        return (*backlog, *items)[:limit]

    monkeypatch.setattr(runtime.authority, "pending_outbox", paged)
    recovered = runtime.supervisor.recover_local_execution(invocation)
    spent = _snapshot(runtime).attempts[0].device_hours_spent
    runtime.supervisor.recover_local_execution(invocation)
    assert spent > 0 and _snapshot(runtime).attempts[0].device_hours_spent == spent
    assert recovered.state == d.StageState.SUCCEEDED
    assert recovered.release_pending is False
    plan = runtime.allocator.plan(
        d.ResourceSpec(accelerator_count=2, gang=True), runtime.allocator.inventory(d.PoolRef("local")),
    )
    assert not isinstance(plan, d.NoPlacement)

    # Also verify StageDAG cleans up requested_root on failed checkpoint validation so retry succeeds.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "code.txt").write_text("v1")
    manifest = tmp_path / "stages.yaml"
    manifest.write_text(
        'api_version: looplab.stages/v1\nstages:\n  - id: fit\n    role: fit\n    run: {argv: ["true"]}\n',
    )
    dag = StageDAG.from_yaml(manifest, cache_dir=tmp_path / "dag-cache")
    run_dir = tmp_path / "attempt-retry"
    bad_ckpt = tmp_path / "bad-ckpt.json"
    bad_ckpt.write_text("{}")
    with pytest.raises(ProtocolError):
        dag.run(workspace, run_dir, resume_from="fit", resume_from_checkpoint=bad_ckpt)
    assert not run_dir.exists()
    results = dag.run(workspace, run_dir)
    assert results["fit"].state == d.StageState.SUCCEEDED
