"""End-to-end integration and concrete-adapter contract tests over the real wired runtime."""

from __future__ import annotations

from hashlib import sha256
from io import StringIO
import json
import subprocess
import sys
from pathlib import Path
import warnings

import pytest
import yaml
from starlette.exceptions import StarletteDeprecationWarning

with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r"Using `httpx` with `starlette\.testclient` is deprecated.*",
        category=StarletteDeprecationWarning,
        module=r"fastapi\.testclient",
    )
    from fastapi.testclient import TestClient

from looplab_v2.adapters.agents.exec_backend import BackendRegistry, BackendSpec, ExecBackend
from looplab_v2.adapters.agents.worker_pool import WorkerPool
from looplab_v2.adapters.artifacts.local_cas import LocalCASArtifactStore
from looplab_v2.adapters.authority.sqlite_store import SQLiteAuthorityStore
from looplab_v2.adapters.compute.accelerators import LocalInventoryProvider
from looplab_v2.adapters.compute.allocator import GangResourceAllocator
from looplab_v2.adapters.compute.local_process import LocalProcessBackend
from looplab_v2.adapters.delivery import (
    ApprovalSelection,
    ConfluencePublisher,
    FencedPublisher,
    FileTracker,
    MLflowSink,
    Page,
    PublicationDraft,
    PublicationOutbox,
    PublicationPhase,
    PublicationPreview,
)
from looplab_v2.adapters.isolation.profiles import ProfileIsolationProvider
from looplab_v2.adapters.knowledge.sqlite_kg import SQLiteKnowledgeStore
from looplab_v2.adapters.knowledge.sync_connectors import MarkdownWikiKnowledgeSync
from looplab_v2.blades import SQLiteBladeRegistry, parse_manifest
from looplab_v2.bootstrap import build_local_runtime
from looplab_v2.clients import cli, http_server
from looplab_v2.clients.sdk import OWNER_HEADER, WORKER_HEADER, LoopLabClient
from looplab_v2.clients.stdlib_mcp import MCPServer
from looplab_v2.port_test.contracts import ContractFixtures
from looplab_v2.port_test.runner import run_port_tests
from looplab_v2.protocol import dto as d
from looplab_v2.protocol.errors import ErrorCode, ProtocolError
from looplab_v2.runtime.bash_reconcile import adopt_run
from looplab_v2.runtime.stage_dag import StageDAG


class _FakeConfluenceRemote:
    """In-process versioned page endpoint backing ConfluencePublisher contract checks."""

    def __init__(self) -> None:
        self.pages: dict[str, Page] = {}

    def get(self, page_id: str) -> Page | None:
        return self.pages.get(page_id)

    def find(self, space: str, title: str) -> Page | None:
        return next((p for p in self.pages.values() if (p.space, p.title) == (space, title)), None)

    def write(self, preview: PublicationPreview, storage: str, base_version: str | None, key: d.ActionKey) -> Page:
        page_id = preview.page_id or "page-1"
        existing = self.pages.get(page_id)
        if existing is not None:
            if base_version != existing.version:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Remote page version changed")
            version = str(int(existing.version) + 1)
        else:
            if base_version is not None:
                raise ProtocolError(ErrorCode.PROTOCOL_REV_CONFLICT, "Unexpected base version for new page")
            version = "1"
        page = Page(page_id, preview.space, preview.title, version, storage)
        self.pages[page_id] = page
        return page


def _git_digest(repo: Path) -> dict[str, str]:
    git_dir = repo / ".git"
    return {
        p.relative_to(git_dir).as_posix(): sha256(p.read_bytes()).hexdigest()
        for p in sorted(git_dir.rglob("*"))
        if p.is_file()
    }


def _mcp_call(server: MCPServer, verb: str, arguments: dict) -> tuple[bytes, bool]:
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": verb, "arguments": arguments}}
    result = server.handle(req)["result"]
    return result["content"][0]["text"].encode(), result["isError"]


def _blade_bundle(blade_id: str, *, enforcement: str = "advisory", blocks: list[str] | None = None,
                  events: list[str] | None = None, cron: str | None = None,
                  authority_tier: str = "non_authority") -> d.VerifiedBundle:
    code = sha256(f"runner:{blade_id}".encode()).hexdigest()
    on_spec: dict[str, object] = {"events": events or ["study.started"]}
    if cron:
        on_spec["cron"] = cron
    doc = {
        "api_version": "looplab.blade/v1",
        "id": blade_id,
        "version": "1.0.0",
        "kind": "validator",
        "authority_tier": authority_tier,
        "on": on_spec,
        "blocks": blocks or [],
        "enforcement": enforcement,
        "origin": {"type": "incident", "ref": "issue:e2e"},
        "selftest": {
            "positive": [{"input": {"bad": True}, "expected": "fail"}],
            "negative": [{"input": {"bad": False}, "expected": "pass"}],
        },
        "implementation": {"adapter": "python-pure", "entry": "example:run", "digest": code},
    }
    manifest = parse_manifest(yaml.safe_dump(doc))
    return d.VerifiedBundle(manifest, d.ArtifactRef(manifest.manifest_digest))


def test_all_concrete_adapters_pass_port_contracts(tmp_path: Path) -> None:
    """Every frozen port's real concrete adapter passes run_port_tests() with zero skips."""
    ns = "concrete-port-suite"
    owner = d.AccessContext("port-test-owner", ns, ns, "owner")

    # Port 1: AuthorityStore (SQLiteAuthorityStore)
    authority = SQLiteAuthorityStore(tmp_path / "authority.sqlite")
    auth_report = run_port_tests("authority", authority, namespace=ns)
    assert auth_report.passed, auth_report.summary
    assert all(case.status == "pass" for case in auth_report.cases)

    # Port 2: KnowledgeStore (SQLiteKnowledgeStore) + KnowledgeSync (MarkdownWikiKnowledgeSync)
    with SQLiteKnowledgeStore(tmp_path / "knowledge.sqlite") as kg:
        sync = MarkdownWikiKnowledgeSync(
            tmp_path / "wiki", kg, owner, connector_id="port-test", state_path=tmp_path / "wiki_sync.sqlite",
        )

        def kg_seed(namespace: str) -> tuple[d.AuthorityEvent, ...]:
            return (
                d.AuthorityEvent(f"{namespace}:g1", namespace, "project", owner.principal_id,
                                 {"acl_grant": {"acl_policy_id": "default", "principal_pattern": "*", "permission": "read"}}, seq=2),
                d.AuthorityEvent(f"{namespace}:g2", namespace, "project", owner.principal_id,
                                 {"acl_grant": {"acl_policy_id": "default", "principal_pattern": owner.principal_id, "permission": "sync"}}, seq=3),
                d.AuthorityEvent(f"{namespace}:g3", namespace, "project", owner.principal_id,
                                 {"acl_grant": {"acl_policy_id": "owner_only", "principal_pattern": owner.principal_id, "permission": "read"}}, seq=4),
                d.AuthorityEvent(f"{namespace}:e1", namespace, "project", owner.principal_id,
                                 {"entity": {"type_id": "Concept", "entity_id": "port-test-concept",
                                             "canonical_title": "Shared Concept",
                                             "domain_ids": ["search", "embeddings"], "acl_policy_id": "default"}}, seq=5),
                d.AuthorityEvent(f"{namespace}:e2", namespace, "project", owner.principal_id,
                                 {"entity": {"type_id": "Concept", "entity_id": "port-test-secret",
                                             "canonical_title": "port-test-private-alias",
                                             "domain_ids": ["search"], "acl_policy_id": "owner_only"}}, seq=6),
                d.AuthorityEvent(f"{namespace}:e3", namespace, "project", owner.principal_id,
                                 {"entity": {"type_id": "Concept", "entity_id": "entity",
                                             "canonical_title": "Sync Entity",
                                             "domain_ids": ["search"], "acl_policy_id": "default"}}, seq=7),
            )

        def render_md(namespace: str, entity_id: str, body: str) -> str:
            wm = kg.watermark(namespace)
            next_seq = wm.last_authority_seq + 1
            kg.apply(d.ProjectionBatch(namespace, (
                d.AuthorityEvent(
                    f"{namespace}:sync-{next_seq}", namespace, "project", owner.principal_id,
                    {"entity": {"type_id": "Concept", "entity_id": entity_id,
                                "canonical_title": "Sync Entity", "summary_text": body,
                                "domain_ids": ["search"], "acl_policy_id": "default"}}, seq=next_seq,
                ),
            ), d.ProjectionWatermark(namespace, next_seq)), wm)
            target = d.PublicationTarget("port-test", "concepts/entity.md", namespace)
            return sync.export_intent(entity_id, target).content

        kg_report = run_port_tests("knowledge", (kg, sync), namespace=ns, fixtures=ContractFixtures(
            connector_id="port-test",
            sync_remote_id="concepts/entity.md",
            knowledge_events=kg_seed,
            sync_render=render_md,
        ))
        assert kg_report.passed, kg_report.summary
        assert all(case.status == "pass" for case in kg_report.cases)

    # Port 3: ArtifactStore (LocalCASArtifactStore)
    cas = LocalCASArtifactStore(tmp_path / "cas")

    def corrupt_blob(ref: d.ArtifactRef, _access: d.AccessContext) -> None:
        for file_path in (tmp_path / "cas").rglob(f"*{ref.sha256}*"):
            if file_path.is_file():
                file_path.chmod(0o600)
                file_path.write_bytes(b"corrupted-cas-bytes")

    cas_report = run_port_tests("artifact", cas, namespace=ns, fixtures=ContractFixtures(corrupt_blob=corrupt_blob))
    assert cas_report.passed, cas_report.summary
    assert all(case.status == "pass" for case in cas_report.cases)

    # Port 4: ComputeBackend (LocalProcessBackend) + ResourceAllocator (GangResourceAllocator)
    inc = authority.health().store_incarnation_id
    alloc_c = GangResourceAllocator(LocalInventoryProvider(), database=tmp_path / "alloc_c.sqlite", store_incarnation=lambda: inc)
    compute = LocalProcessBackend(tmp_path / "proc", allocator=alloc_c, store_incarnation=lambda: inc)
    inv = alloc_c.inventory(d.PoolRef("port-test"))
    pre_res = alloc_c.reserve(alloc_c.plan(d.ResourceSpec(), inv), d.ActionKey("pre-reserve-compute"))
    stage = d.StageSpec("test", "eval", (sys.executable, "-c", "print('ok')"))
    comp_report = run_port_tests("ComputeBackend", compute, namespace=ns, fixtures=ContractFixtures(
        stage=stage, reservation=pre_res.ref, store_incarnation_id=inc,
    ))
    assert comp_report.passed, comp_report.summary
    alloc_c.close()

    alloc = GangResourceAllocator(LocalInventoryProvider(), database=tmp_path / "alloc.sqlite", store_incarnation=lambda: inc)
    alloc_report = run_port_tests("ResourceAllocator", alloc, namespace=ns, fixtures=ContractFixtures(
        store_incarnation_id=inc,
        bind_reservation=lambda ref, inv_key, fence: alloc.bind_execution(ref, inv_key, fence),
    ))
    assert alloc_report.passed, alloc_report.summary
    alloc.close()

    # Port 5: IsolationProvider (ProfileIsolationProvider)
    iso_report = run_port_tests("isolation", ProfileIsolationProvider(), namespace=ns)
    assert iso_report.passed, iso_report.summary

    # Port 6: AgentBackend (ExecBackend) + WaveExecutor (WorkerPool)
    registry = BackendRegistry({
        "fake": BackendSpec(
            command=(sys.executable, "-c", "import json; print(json.dumps(dict(ok=True)))"),
            family="fake", models=("fixture",), prompt_stdin=False,
        ),
    })
    agent = ExecBackend(registry)
    pool = WorkerPool(agent, min_families=1)
    agent_report = run_port_tests("agent", (agent, pool), namespace=ns, fixtures=ContractFixtures(
        provider="fake", model="fixture",
    ))
    assert agent_report.passed, agent_report.summary
    assert all(case.status == "pass" for case in agent_report.cases)

    # Port 7: EventSink (MLflowSink) + Publisher (FencedPublisher + ConfluencePublisher)
    sink = MLflowSink(tmp_path / "mlflow_spool")
    tracker = FileTracker(tmp_path / "mlflow_events.jsonl")
    pub_content = b"<p>Verified report</p>"
    pub_ref = d.ArtifactRef(sha256(pub_content).hexdigest())
    outbox = PublicationOutbox(tmp_path / "publications.sqlite")
    remote = _FakeConfluenceRemote()
    pub_target = d.PublicationTarget("confluence", "page-1", ns)
    draft = PublicationDraft(pub_target, PublicationPreview("SPACE", "Report", None), pub_ref, PublicationPhase.POST_RUN)
    job = outbox.enqueue(draft, d.ActionKey(f"{ns}:publish"))
    approved = outbox.approve_many([ApprovalSelection(job.key, job.revision, job.draft.digest)], owner)
    inner_pub = ConfluencePublisher(outbox, remote, lambda _ref, _ns: pub_content, connector_id="confluence", namespace_id=ns)
    fenced_pub = FencedPublisher(outbox, inner_pub)
    delivery_report = run_port_tests("delivery", (sink, fenced_pub), namespace=ns, fixtures=ContractFixtures(
        drain_delivery=lambda: sink.drain(tracker),
        connector_id="confluence",
        publication_remote_id="page-1",
        publication_content=pub_content,
        approval_ref=approved[0].approval_ref,
    ))
    assert delivery_report.passed, delivery_report.summary
    assert all(case.status == "pass" for case in delivery_report.cases)

    # Port 8: BladeRegistry (SQLiteBladeRegistry)
    with SQLiteBladeRegistry(tmp_path / "blades.sqlite") as blades:
        bundle = _blade_bundle("port.test.blade", events=["port-test.started"])
        installed = blades.install(bundle, d.OwnerGrant(owner))
        blades.bind_runner(
            installed,
            lambda env: d.AcceptanceReceipt(not env.context.get("bad", False), "ev:ok"),
            d.OwnerGrant(owner),
        )
        blade_report = run_port_tests("blades", blades, namespace=ns, fixtures=ContractFixtures(blade_bundle=bundle))
        assert blade_report.passed, blade_report.summary


def test_e2e_wired_study_lifecycle_and_git_untouched(tmp_path: Path) -> None:
    """Full end-to-end study on the real local composition root without touching user .git."""
    # 0. Initialize a real user git repository and fingerprint .git before running anything.
    user_repo = tmp_path / "user-repo"
    user_repo.mkdir()
    (user_repo / "train.py").write_text("print('baseline')\n", encoding="utf-8")
    git_env = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com", "PATH": "/usr/bin:/bin:/usr/local/bin"}
    subprocess.run(["git", "init", "-q"], cwd=user_repo, env=git_env, check=True)
    subprocess.run(["git", "add", "train.py"], cwd=user_repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=user_repo, env=git_env, check=True)
    head_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=user_repo, env=git_env, text=True).strip()
    git_before = _git_digest(user_repo)

    state_dir = tmp_path / "looplab-state"
    ns = "e2e"
    owner = d.AccessContext("alice", ns, "sess-owner", "owner")
    worker = d.AccessContext("bob", ns, "sess-worker", "worker", capabilities=("read", "claim", "ack"))
    owner_hdr = {OWNER_HEADER: "tok-owner"}
    worker_hdr = {WORKER_HEADER: "tok-worker"}

    with build_local_runtime(state_dir, namespace_id=ns, owner_principal="alice") as runtime:
        client = LoopLabClient(runtime.service, owner)
        mcp = MCPServer(client)
        auth = http_server.HeaderAuth(owners={"tok-owner": owner}, workers={"tok-worker": worker})
        app = runtime.create_web_app(auth=auth)

        with TestClient(app) as http:
            # 1. Start study in classic-ml-fast preset (0 ms pre-run blocking overhead).
            start_req = {
                "create_spec": {"study_id": "study-e2e", "task_key": "ranker-v2"},
                "domain": "search",
                "preset": "classic-ml-fast",
                "protocol": {
                    "eval_contracts": [{
                        "eval_contract_id": "ndcg10",
                        "closure_sha256": sha256(b"eval-closure-v1").hexdigest(),
                        "release_id": "rel-1",
                        "endpoint": "ndcg@10",
                    }],
                },
                "idempotency_key": "start-e2e",
            }
            cli_out = StringIO()
            assert cli.main(["start", "--json", "--request", json.dumps(start_req)], client=client, stdout=cli_out) == 0
            started = json.loads(cli_out.getvalue())
            assert started["response"]["study"]["preset_id"] == "classic-ml-fast"
            assert started["response"]["study"]["driver_term"] == 1
            snap_after_start = runtime.authority.snapshot(d.AuthorityQuery(ns, "study-e2e"), owner)
            assert snap_after_start.obligations == ()  # zero blocking pre-run gates

            # 2. Staged bash (prep -> train -> eval) + --resume-from eval (REUSED, train NOT re-run!).
            train_counter = tmp_path / "train_runs.txt"
            stages = (
                d.StageSpec(
                    "prep", "prep",
                    (sys.executable, "-c", "from pathlib import Path; Path('features.txt').write_text('f1,f2')"),
                    outputs={"features": "features.txt"},
                ),
                d.StageSpec(
                    "train", "train",
                    (sys.executable, "-c",
                     f"from pathlib import Path; c=Path({str(train_counter)!r}); "
                     "c.write_text(c.read_text()+'x' if c.exists() else 'x'); "
                     "Path('model.bin').write_bytes(b'weights-v1')"),
                    needs=("prep",),
                    inputs={"features": "stage:prep/features"},
                    outputs={"model": "model.bin"},
                ),
                d.StageSpec(
                    "eval", "eval",
                    (sys.executable, "-c",
                     "import json, os; from pathlib import Path; "
                     "score = float(os.getenv('EVAL_SCORE', '0.81')); "
                     "Path('metrics.json').write_text(json.dumps({'ndcg@10': score}))"),
                    needs=("train",),
                    inputs={"model": "stage:train/model"},
                    outputs={"metrics": "metrics.json"},
                ),
            )
            dag = StageDAG(stages, cache_dir=state_dir / "stage-cache", store=runtime.artifacts, access=owner)
            first_run = dag.run(user_repo, tmp_path / "stage-run-1", attempt_id="att-staged-1")
            assert all(res.state == d.StageState.SUCCEEDED for res in first_run.values())
            assert train_counter.read_text() == "x"

            # Tweak ONLY the eval stage (e.g. calibrated threshold) and resume from eval: prep & train MUST be REUSED.
            updated_eval = d.StageSpec(
                "eval", "eval",
                (sys.executable, "-c",
                 "import json; from pathlib import Path; "
                 "Path('metrics.json').write_text(json.dumps({'ndcg@10': 0.84}))"),
                needs=("train",),
                inputs={"model": "stage:train/model"},
                outputs={"metrics": "metrics.json"},
            )
            resumed_dag = StageDAG(
                (stages[0], stages[1], updated_eval),
                cache_dir=state_dir / "stage-cache", store=runtime.artifacts, access=owner,
            )
            resumed_run = resumed_dag.run(
                user_repo, tmp_path / "stage-run-2",
                attempt_id="att-staged-2", resume_of="att-staged-1", resume_from="eval",
            )
            assert resumed_run["prep"].state == d.StageState.REUSED
            assert resumed_run["train"].state == d.StageState.REUSED
            assert resumed_run["eval"].state == d.StageState.SUCCEEDED
            assert train_counter.read_text() == "x"  # train was NOT re-executed!

            # Submit staged experiment into authority + exercise REAL allocator + isolation + compute + grant_stage + observe_stage!
            staged_submit = client.submit({
                "study_id": "study-e2e", "protocol_rev": 1, "driver_term": 1,
                "idempotency_key": "submit-staged-1", "kind": "experiment",
                "payload": {
                    "experiment_id": "exp-staged", "attempt_id": "att-staged-1", "arm_name": "Staged Baseline",
                    "eval_contract_id": "ndcg10", "source_digest": "src-1", "applied_config_digest": "cfg-1",
                    "stages": [d.to_wire(s) for s in stages],
                },
            })
            assert staged_submit["error"] is None
            inc = runtime.authority.health().store_incarnation_id
            inv = runtime.allocator.inventory(d.PoolRef("local"))
            plan = runtime.allocator.plan(d.ResourceSpec(), inv)
            assert isinstance(plan, d.AllocationPlan)
            for idx, st in enumerate(staged_submit["response"]["stages"]):
                inv_key = st["invocation_key"]
                fence = d.ExecutionFence(inc, 1)
                reservation = runtime.allocator.reserve(plan, d.ActionKey(f"res-st-{idx}"))
                assert runtime.allocator.lookup_reservation(reservation.ref) == reservation
                boundary = runtime.isolation.prepare(
                    d.BoundaryPlan(d.IsolationRequest(), inv_key, fence), d.ActionKey(f"bnd-st-{idx}"),
                )
                attestation = runtime.isolation.attest(boundary.ref, boundary.nonce)
                grant_receipt = runtime.service.grant_stage(
                    d.StagePlacement(inv_key, reservation, boundary, attestation, inc, f"grant-{idx}"), owner,
                )
                assert grant_receipt.error is None
                # Launch a real OS process through LocalProcessBackend using the granted fence & reservation.
                exec_stage = d.StageSpec(st["stage_id"], stages[idx].role, (sys.executable, "-c", "print('stage-ok')"))
                exec_grant = d.ExecutionGrant(
                    inv_key, d.content_digest(exec_stage), fence, reservation.ref, boundary.ref, exec_stage,
                )
                launched = runtime.compute.launch(exec_grant)
                starting_obs = runtime.service.observe_stage(
                    d.StageUpdate(
                        d.ExecutionObservation(inv_key, fence, d.StageState.STARTING, ref=launched.ref),
                        idempotency_key=f"obs-start-{idx}",
                    ),
                    owner,
                )
                assert starting_obs.error is None
                observed = runtime.compute.reconcile(d.ExecutionLookup(inv_key, fence, launched.ref))
                for _ in range(100):
                    if observed.state == d.StageState.SUCCEEDED and observed.release_proof is not None:
                        break
                    import time
                    time.sleep(0.02)
                    observed = runtime.compute.reconcile(d.ExecutionLookup(inv_key, fence, launched.ref))
                assert observed.state == d.StageState.SUCCEEDED
                assert observed.release_proof is not None
                assert runtime.allocator.release(reservation.ref, observed.release_proof).released
                obs = runtime.service.observe_stage(
                    d.StageUpdate(
                        d.ExecutionObservation(
                            inv_key, fence, d.StageState.SUCCEEDED,
                            ref=observed.ref,
                            exit_code=observed.exit_code,
                            output_manifest_ref=first_run[st["stage_id"]].output_manifest_ref.sha256,
                            release_proof=observed.release_proof,
                        ),
                        idempotency_key=f"obs-{idx}",
                    ),
                    owner,
                )
                assert obs.error is None
                assert runtime.isolation.destroy(boundary.ref, fence).destroyed

            # 3. Raw out-of-band bash adopted via adopt_run (UNMANAGED_ADOPTED) + submitted.
            raw_dir = tmp_path / "raw-bash-run"
            raw_dir.mkdir()
            (raw_dir / "artifacts").mkdir()
            subprocess.run(
                [sys.executable, "-c",
                 "import json; from pathlib import Path; "
                 "Path('metrics.json').write_text(json.dumps({'ndcg@10': 0.86})); "
                 "Path('artifacts/model.bin').write_bytes(b'raw-weights')"],
                cwd=raw_dir, check=True,
            )
            adopted = adopt_run(raw_dir, store=runtime.artifacts, access=owner)
            assert adopted.provenance_level == d.ExecutionProvenance.UNMANAGED_ADOPTED
            assert adopted.measurement_validity == d.MeasurementValidity.UNVERIFIED_SELF_REPORTED
            assert adopted.metrics["ndcg@10"] == pytest.approx(0.86)
            adopt_reply = client.submit({
                "study_id": "study-e2e", "protocol_rev": 1, "driver_term": 1,
                "idempotency_key": "submit-adopted", "kind": "adopt",
                "payload": {
                    "experiment_id": "exp-adopted", "attempt_id": "att-adopted", "arm_name": "Raw Bash",
                    "eval_contract_id": "ndcg10", "source_digest": "src-raw", "applied_config_digest": "cfg-raw",
                    "self_reported_metrics": dict(adopted.metrics),
                    "artifacts": [d.to_wire(ref) for ref in adopted.artifacts.values()],
                },
            })
            assert adopt_reply["error"] is None
            assert adopt_reply["response"]["attempt"]["provenance_level"] == "UNMANAGED_ADOPTED"

            # 4. KnowledgeStore cross-domain Concept + first-class Problem (SUSPECTED -> PROVEN).
            sync_receipt = runtime.sync_knowledge(owner)
            assert sync_receipt.applied > 0
            wm = runtime.knowledge.watermark(ns)
            base_seq = wm.last_authority_seq
            kg_events = (
                d.AuthorityEvent("kg-acl", ns, "project", owner.principal_id,
                                 {"acl_grant": {"acl_policy_id": "default", "principal_pattern": "*", "permission": "read"}}, seq=base_seq + 1),
                d.AuthorityEvent("kg-concept", ns, "project", owner.principal_id,
                                 {"entity": {"type_id": "Concept", "entity_id": "hard-negative-mining",
                                             "canonical_title": "Hard Negative Mining",
                                             "domain_ids": ["search", "embeddings"]}}, seq=base_seq + 2),
                d.AuthorityEvent("kg-prob-suspected", ns, "project", owner.principal_id,
                                 {"entity": {"type_id": "Problem", "entity_id": "train-val-leakage",
                                             "canonical_title": "Train/Val Split Leakage",
                                             "domain_ids": ["search"],
                                             "payload": {"state": "SUSPECTED", "resolution_criteria": "Zero overlap"}}}, seq=base_seq + 3),
                d.AuthorityEvent("kg-prob-proven", ns, "project", owner.principal_id,
                                 {"entity": {"type_id": "Problem", "entity_id": "train-val-leakage",
                                             "canonical_title": "Train/Val Split Leakage",
                                             "domain_ids": ["search"],
                                             "payload": {"state": "PROVEN", "resolution_criteria": "Zero overlap"}},
                                  "evidence_ref": "artifact:overlap-audit-1"}, seq=base_seq + 4),
            )
            runtime.knowledge.apply(d.ProjectionBatch(ns, kg_events, d.ProjectionWatermark(ns, base_seq + 4)), wm)
            for domain in ("search", "embeddings"):
                resp = http.get("/api/knowledge", params={"kind": "Concept", "domain": domain}, headers=owner_hdr)
                assert resp.status_code == 200
                assert any(item["entity_id"] == "hard-negative-mining" for item in resp.json()["items"])
            prob_resp = http.get("/api/knowledge", params={"kind": "Problem", "domain": "search"}, headers=owner_hdr)
            assert prob_resp.status_code == 200
            prob_row = next(item for item in prob_resp.json()["items"] if item["entity_id"] == "train-val-leakage")
            assert prob_row["payload"]["state"] == "PROVEN"

            # 5. Three-shelf ll pipeline (Blocking Gates / Advisory / Parallel Background & Cron) + live toggle.
            policy = d.PolicySnapshot(snap_after_start.revisions[0])
            corpus = d.FixtureRef(d.ArtifactRef(sha256(b"e2e-corpus").hexdigest()))
            for blade_id, mode, blocks, cron, tier in (
                ("gate.leakage", "blocking", ["admit"], None, "authority"),
                ("adv.novelty", "advisory", [], None, "non_authority"),
                ("bg.research", "async", [], "0 * * * *", "non_authority"),
            ):
                b = _blade_bundle(blade_id, enforcement=mode, blocks=blocks, cron=cron, authority_tier=tier)
                rev = runtime.blades.install(b, d.OwnerGrant(owner))
                runtime.blades.bind_runner(
                    rev, lambda env: d.AcceptanceReceipt(not env.context.get("bad", False), "ev:checked"), d.OwnerGrant(owner),
                )
                if tier == "authority":
                    assert runtime.blades.selftest(rev, corpus).passed
                runtime.blades.activate(rev.selection, policy, d.OwnerGrant(owner))

            pipe_resp = http.get("/api/pipeline", params={"study_id": "study-e2e"}, headers=owner_hdr)
            assert pipe_resp.status_code == 200
            shelves = {shelf["name"]: [b["id"] for b in shelf["blades"]] for shelf in pipe_resp.json()["shelves"]}
            assert list(shelves) == ["Blocking Gates", "Advisory", "Parallel Background & Cron"]
            assert "gate.leakage" in shelves["Blocking Gates"]
            assert "adv.novelty" in shelves["Advisory"]
            assert "bg.research" in shelves["Parallel Background & Cron"]

            # Worker cannot toggle enforcement; owner can.
            assert http.put("/api/pipeline/adv.novelty", params={"study_id": "study-e2e"},
                            json={"enforcement": "off"}, headers=worker_hdr).status_code == 403
            toggled = http.put("/api/pipeline/adv.novelty", params={"study_id": "study-e2e"},
                               json={"enforcement": "off"}, headers=owner_hdr)
            assert toggled.status_code == 200
            assert toggled.json()["enforcement"] == "off"

            # 6. Compact status meter <= 2,048 UTF-8 bytes with exact SDK / CLI / MCP / HTTP parity.
            status_args = {"study_id": "study-e2e"}
            sdk_status = client.invoke("status", status_args)
            cli_status_out = StringIO()
            assert cli.main(["status", "--json", "--request", json.dumps(status_args)], client=client, stdout=cli_status_out) == 0
            mcp_bytes, mcp_err = _mcp_call(mcp, "status", status_args)
            http_status = http.post("/v1/status", json=status_args, headers=owner_hdr)
            assert not mcp_err and http_status.status_code == 200 == sdk_status.status
            raw_meter = d.canonical_json(sdk_status.body)
            assert len(raw_meter) <= 2048
            assert http_status.content == mcp_bytes == raw_meter == cli_status_out.getvalue().encode()

            # 7. Finish with intent="complete" -> honest COMPLETED (never ABORTED), plus approvals & overview UI.
            finish_reply = client.finish({
                "study_id": "study-e2e", "protocol_rev": 1, "driver_term": 1,
                "intent": "complete", "summary": "Adopted baseline improved NDCG@10",
                "fact_refs": [],
                "idempotency_key": "finish-e2e",
            })
            assert finish_reply["error"] is None
            assert finish_reply["response"]["study"]["state"] == "COMPLETED"

            overview = http.get("/api/overview", params={"study_id": "study-e2e"}, headers=owner_hdr)
            assert overview.status_code == 200
            assert overview.json()["studies"][0]["state"] == "COMPLETED"

            draft = PublicationDraft(
                d.PublicationTarget("confluence", "page-report", ns),
                PublicationPreview("SPACE", "E2E Study Summary"),
                d.ArtifactRef(sha256(b"report").hexdigest()),
                PublicationPhase.POST_RUN,
                study_id="study-e2e",
            )
            runtime.publications.enqueue(draft, d.ActionKey("pub-e2e"))
            approvals = http.get("/api/approvals", params={"study_id": "study-e2e"}, headers=owner_hdr)
            assert approvals.status_code == 200
            assert len(approvals.json()["publications"]) == 1

    # 8. User repository .git stayed 100% untouched.
    head_after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=user_repo, env=git_env, text=True).strip()
    status_after = subprocess.check_output(["git", "status", "--porcelain"], cwd=user_repo, env=git_env, text=True)
    assert head_after == head_before
    assert status_after == ""
    assert _git_digest(user_repo) == git_before


def test_cli_serve_wires_full_local_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ll ui boots the full wired LocalRuntime (knowledge, blades, publications, compute, isolation)."""
    captured = {}

    def fake_serve(app, **_kwargs):
        with TestClient(app) as http:
            hdr = {OWNER_HEADER: "secret-owner"}
            captured["overview"] = http.get("/api/overview", headers=hdr).status_code
            captured["pipeline"] = http.get("/api/pipeline", headers=hdr).json()
            captured["approvals"] = http.get("/api/approvals", headers=hdr).json()
            captured["knowledge"] = http.get("/api/knowledge", params={"kind": "Concept"}, headers=hdr).status_code

    monkeypatch.setenv("LOOPLAB_OWNER_TOKEN", "secret-owner")
    monkeypatch.setattr(http_server, "serve", fake_serve)
    rc = cli.main(["ui", "--state-dir", str(tmp_path / "cli-state"), "--namespace", "cli-ns"])
    assert rc == 0
    assert captured["overview"] == 200
    assert [s["name"] for s in captured["pipeline"]["shelves"]] == [
        "Blocking Gates", "Advisory", "Parallel Background & Cron",
    ]
    assert captured["pipeline"]["can_configure"] is True
    assert captured["approvals"]["publications"] == []
    assert captured["knowledge"] == 200
