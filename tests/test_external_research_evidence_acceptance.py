"""CPU acceptance of the external evidence graph and its read-only legacy projection."""
import json
import hashlib
import sys
import time

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from looplab.adapters.repo_task import EvalSpec, RepoTask
from looplab.core.config import Settings
from looplab.core.runtime_build import runtime_build_info
from looplab.engine.options import EngineOptions
from looplab.events.eventstore import EventStore, interprocess_lock
from looplab.events.invalidation import revoke_evidence
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness import composite
from looplab.harness.mcp_server import HarnessAPI
from looplab.harness.per_query import test_id_for as query_test_id
from looplab.serve.server import make_app
from looplab.serve.run_commands import RunCommandService
from tests.factories import command_terminal, make_engine, post_command
from tests.test_external_run_mode import NoInternalRole


_RUN = '/api/runs/study'
_METRIC = 'loss'
_KEYS = [f'q{i}' for i in range(8)]
_TEST = query_test_id(_KEYS, _KEYS)
_SETTINGS = dict(backend='toy', external_harness=True, deep_research_every=-1, report_every=0,
                 track_hypotheses=False, concept_pivot=False, concept_run_base=False,
                 cross_run_concepts=False, novelty_mode='off', foresight=False, eval_canary=False,
                 inline_repair=False, lessons_every=0, reflection_priors=False,
                 cross_run_curation=False)


@pytest.fixture(autouse=True)
def zero_gpu_and_model(monkeypatch):
    monkeypatch.setenv('LOOPLAB_UI_ANONYMOUS', '1')
    monkeypatch.setenv('LOOPLAB_AGENT_EVENTS', '0')
    monkeypatch.delenv('LOOPLAB_UI_TOKEN', raising=False)
    monkeypatch.delenv('LOOPLAB_UI_REQUIRE_AUTH', raising=False)
    monkeypatch.setattr('looplab.engine.orchestrator._detect_gpu_ids', lambda: [])
    monkeypatch.setattr('looplab.engine.resources.detect_gpus', lambda: [])
    monkeypatch.setattr('looplab.engine.resources.physical_gpu_identities', lambda: [])


def _api(client):
    def forward(request):
        response = client.request(request.method, request.url.raw_path.decode(),
                                  content=request.content, headers=request.headers)
        return httpx.Response(response.status_code, content=response.content, headers=response.headers)

    return HarnessAPI('http://testserver/', transport=httpx.MockTransport(forward))


def _get(client, path, generation, **params):
    response = client.get(_RUN + path, params={'expected_generation': generation, **params})
    assert response.status_code == 200, response.text
    return response.json()


def _wait_for(store, predicate):
    deadline = time.monotonic() + 15
    while True:
        state = fold(store.read_all())
        if predicate(state):
            return state
        assert time.monotonic() < deadline, state.model_dump(mode='json')
        time.sleep(0.03)


def _registration(name, arms, **fields):
    return {'experiment_id': name, 'title': fields.pop('title'),
            'hypothesis': fields.pop('hypothesis'), 'arms': arms,
            'tests': [{'label': 'heldout', 'test_id': _TEST, 'description': 'Eight held-out cases'}],
            'metrics': [{'name': _METRIC, 'kind': 'mean', 'direction': 'min'}], **fields}


def _upload(api, gen, node, source, experiment, arm, action):
    return composite.upload_per_query(
        api, 'study', gen, node_id=node, path=str(source), action_id=action,
        metrics={_METRIC: {'array': _METRIC}}, cluster_key=None, test_label='heldout',
        experiment_id=experiment, arm=arm, measured_check={'metric': _METRIC, 'node_metric': _METRIC})


def _cpu_engine(tmp_path, rd):
    source = tmp_path / 'task'
    source.mkdir()
    ready = tmp_path / 'recovery-input'
    (source / 'score.py').write_text(f"""
import json
import os
from pathlib import Path
from candidate import MODE

if MODE == 'recovery' and not Path({str(ready)!r}).exists():
    raise SystemExit('fixture input unavailable')
if MODE == 'score':
    weights = Path(os.environ['LOOPLAB_USES_WORKDIRS']) / 'weights.json'
    x = json.loads(weights.read_text()) + 1
elif MODE == 'fit':
    x = json.loads(Path('weights.json').read_text())
else:
    x = 3
loss = (x - 3) ** 2
Path('per-query.json').write_text(json.dumps({{'keys': {_KEYS!r}, 'loss': [loss] * 8}}))
print(json.dumps({{'metric': loss, 'loss': loss}}))
""", encoding='utf-8')
    task = RepoTask(id='cpu-evidence', goal='Measure generalization loss after a fitted shift',
                    direction='min', editable_path=str(source), edit_surface=['*.py', '*.json'],
                    protect=['score.py'],
                    eval=EvalSpec(command=[sys.executable, 'score.py'], timeout=10,
                                  metric={'kind': 'stdout_json', 'key': 'metric'},
                                  metrics={'loss': {'kind': 'stdout_json', 'key': 'loss'}}))
    settings = Settings(**_SETTINGS)
    rd.mkdir()
    (rd / 'task.snapshot.json').write_text(task.model_dump_json(), encoding='utf-8')
    (rd / 'config.snapshot.json').write_text(settings.model_dump_json(), encoding='utf-8')
    engine = make_engine(rd, task=task, researcher=NoInternalRole(), developer=NoInternalRole(),
                         options=EngineOptions.from_settings(settings))
    return engine, ready


def _submit(api, store, generation, nid, *, role, files, experiment, question=None, **options):
    result = composite.submit_experiment(
        api, 'study', generation, key=f'submit-{nid}', idea={'operator': 'draft',
            'rationale': experiment['hypothesis']}, files=files, job_role=role,
        research_question=question, experiment=experiment, **options)
    assert result['ok'], result
    return _wait_for(store, lambda state: nid in state.nodes
                     and state.nodes[nid].status in ('evaluated', 'failed')).nodes[nid]


def _drive_campaign(client, engine, ready):
    api, store = _api(client), engine.store
    gen = run_generation_token(store.read_all())
    q_fit = {'id': 'q-fit', 'statement': 'Does a grid fit recover the target on held-out cases?'}
    q_shift = {'id': 'q-shift', 'statement': 'Does shifting that fitted value improve held-out loss?'}
    fit = _registration('fit', {'fit': {'node_id': 0, 'work_kind': 'fit'}},
                        title='Fitted grid', hypothesis='Grid fitting lowers held-out loss.',
                        question_card_id=q_fit['id'], research_context={'control': 'known target',
                            'criterion': 'zero held-out loss', 'motivation': 'establish the control'})
    trained = _submit(
        api, store, gen, 0, role='fit', experiment=fit, question=q_fit, node_kind='artifact',
        files={'candidate.py': "MODE = 'fit'\n", 'fit.py': (
            "from pathlib import Path\n"
            "x = min(range(6), key=lambda x: (x - 3) ** 2)\n"
            "Path('weights.json').write_text(str(x))\n")},
        pre_stages=[{'name': 'fit', 'command': [sys.executable, 'fit.py'],
                     'expect': {'files': ['weights.json']}}])
    assert trained.status == 'evaluated' and trained.job_role == 'fit', trained
    score = _registration('shift', {'fit': {'node_id': 0, 'work_kind': 'fit'},
                                    'shift': {'node_id': 1, 'work_kind': 'score_only'}},
                          title='Rescore the shifted fit', hypothesis='A unit shift reduces held-out loss.',
                          question_card_id=q_shift['id'], research_context={'criterion': 'negative paired loss delta',
                              'motivation': 'test a shift of the fitted parameter'},
                          contrasts=[{'id': 'shift-vs-fit', 'control': 'fit', 'treatment': 'shift'}],
                          relationships=[{'kind': 'model_producer', 'subject_arm': 'shift',
                                          'node_id': 0, 'node_generation': 0}])
    scored = _submit(api, store, gen, 1, role='score', experiment=score, question=q_shift,
                     files={'candidate.py': "MODE = 'score'\n"}, uses=[0])
    assert scored.status == 'evaluated' and scored.job_role == 'score', scored
    assert scored.metric == 1 and trained.extra_metrics[_METRIC] == 0
    assert not (engine.run_dir / 'nodes/node_1/weights.json').exists()

    recovery = _registration('recovery', {'repair': {'node_id': 2, 'work_kind': 'engineering_recovery'}},
                             title='Retry an unavailable fixture input',
                             hypothesis='Repair the fixture input path.', question_not_applicable_reason=(
                                 'Restores a missing input without changing the scientific procedure.'))
    failed = _submit(api, store, gen, 2, role='recovery', experiment=recovery,
                     files={'candidate.py': "MODE = 'recovery'\n"})
    assert failed.status == 'failed' and failed.metric is None and failed.attempt == 0
    first_notices = _get(client, '/result-notices', gen, limit=1)
    assert [(n['id'], n['score']) for n in first_notices['items']] == [('node:2:0', None)]
    ready.touch()
    retry = composite.retry_node(api, 'study', gen, node_id=2, generation=0, key='retry-input')
    assert retry['ok'], retry
    state = _wait_for(store, lambda s: s.nodes[2].attempt == 1 and s.nodes[2].status == 'evaluated')
    assert state.nodes[2].job_role == 'recovery' and state.nodes[2].idea == failed.idea

    receipts = []
    for nid, arm in [(0, 'fit'), (1, 'shift')]:
        path = engine.run_dir / 'nodes' / f'node_{nid}' / 'per-query.json'
        accepted = _upload(api, gen, nid, path, 'shift', arm, f'upload-{arm}')
        assert accepted['status'] == 200, accepted
        receipts.append(accepted['body']['upload'])
    comparison = _get(client, '/experiments/shift/comparison', gen)['contrasts'][0]
    assert comparison['status'] == 'computed' and comparison['delta'] == 1
    assert comparison['test_id'] == _TEST

    memo = {'summary': 'The shift was adverse on the held-out cases.',
            'reasoning': 'The paired cases used the same fitted inputs and score program.',
            'open_questions': ['Would a smaller shift avoid the loss?'],
            'next_experiments': ['Test a half-unit shift.'],
            'sources': [{'title': 'Fixture design', 'url': 'https://example.test/fixture-design'}],
            'claims': [{'statement': 'A unit shift increased loss by one on the held-out cases.',
                        'node_ids': [0, 1], 'urls': ['https://example.test/fixture-design'],
                        'author_status': 'refuted', 'evidence_tier': 'measured',
                        'contrast_ref': 'shift/shift-vs-fit', 'limitation': 'Eight synthetic cases.'}]}
    for key, payload in [('science', memo), ('technical', {'summary': 'Restored fixture input.'})]:
        record = post_command(client, 'research_completed', {'memo': payload}, key=key, run_id='study')
        assert record.status_code == 200 and command_terminal(client, record.json(), run_id='study')['status'] == 'succeeded'
    replayed = fold(store.read_all())
    claim = next(c for m in replayed.research for c in m['claims'])
    assert claim['node_attempts'] == {'0': 0, '1': 0}
    content = {'headline': 'A unit shift worsened held-out loss', 'summary': memo['summary'],
               'verdict': 'The improvement hypothesis was refuted.', 'champion_summary': 'Fit control.',
               'what_worked': ['Grid fit.'], 'what_didnt': ['Unit shift.'], 'learnings': ['Keep the fit.'],
               'next_directions': ['Test a smaller shift.'], 'caveats': ['Eight synthetic cases.'],
               'key_metrics': {'metrics': [{'key': _METRIC, 'test_id': _TEST, 'cohort': 'held-out grid',
                                            'policy': 'protected score.py'}], 'nodes': [0, 1]},
               'claim_refs': [claim['claim_id']]}
    finish = composite.finish_run(api, 'study', gen, key='finish-cpu', report=content)
    assert finish['ok'], json.dumps(finish)
    state = _wait_for(store, lambda s: s.finished)
    seq = state.report['published_seq']
    return gen, seq, claim, receipts


def test_synthetic_cpu_campaign_traverses_the_real_evidence_graph(tmp_path):
    root = tmp_path / 'runs'
    root.mkdir()
    engine, ready = _cpu_engine(tmp_path, root / 'study')
    store = engine.store
    app = make_app(root)
    srv = app.state.looplab
    srv.commands = RunCommandService(srv, spawn_engine=lambda *args, **kw: pytest.fail(
        'the CPU acceptance must use its single in-process engine'))
    with TestClient(app) as client:
        async def drive_engine():
            with interprocess_lock(engine.run_dir / 'engine.lock', required=True):
                await engine.run()

        async def run():
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(drive_engine)
                await anyio.to_thread.run_sync(lambda: _wait_for(store, lambda state: state.setup_done))
                return await anyio.to_thread.run_sync(_drive_campaign, client, engine, ready)

        gen, seq, claim, receipts = anyio.run(run)
        page = _get(client, '/research-map', gen)
        cards = {card['card_id']: card for card in page['cards']['items']}
        experiments = {exp['experiment_id']: exp for exp in page['experiments']['items']}
        nodes = {node['node_id']: node for node in page['nodes']['items']}
        for q, experiment, nid, role in [('q-fit', 'fit', 0, 'fit'), ('q-shift', 'shift', 1, 'score')]:
            assert cards[q]['linked_experiment_ids'] == [experiment]
            assert experiments[experiment]['question_context'] == {'status': 'linked'}
            assert experiments[experiment]['question_card_id'] == nodes[nid]['parent_card_id'] == q
            assert cards[q]['linked_node_ids'] == [nid]
            assert nodes[nid]['job_role'] == role
        assert nodes[1]['uses'] == [0] and nodes[1]['experiment_arms'] == [{'experiment_id': 'shift', 'arm': 'shift'}]
        assert nodes[2]['attempt'] == 1 and nodes[2]['parent_card_id'] is None
        assert experiments['recovery']['question_context']['status'] == 'not_applicable'
        assert page['quality']['engineering_nodes_excluded'] == 1
        assert page['quality']['research_link_actions'] == {}
        assert page['quality']['report_fields_empty'] == []
        assert all(action['owner'] and action['action'] for action in page['quality']['remediation'].values())
        assert page['reports']['items'][0]['claim_refs'] == [claim['claim_id']]
        projected = next(c for m in page['research_memos']['items'] for c in m['claims'])
        assert projected['claim_id'] == claim['claim_id'] and projected['report_seqs'] == [seq]
        assert projected['evidence_tier'] == 'measured' and projected['author_status'] == 'refuted'
        assert projected['verdict'] != 'verified'
        assert not any(e.type in ('llm_usage', 'llm_cost') for e in store.read_all())
        measured_builds = [e.data['runtime_builds'] for e in store.read_all()
                           if e.type == 'node_evaluated']
        assert len(measured_builds) == 3
        assert all(row['worker'] == runtime_build_info() for row in measured_builds)
        assert [event.data.get('generation', 0) for event in store.read_all()
                if event.type in ('node_failed', 'node_evaluated') and event.data.get('node_id') == 2] == [0, 1]

        export = _get(client, '/research-export', gen, report_seq=[seq], question_card_id='q-shift')
        assert export['direction']['matched_registrations'] == 1
        link = export['reports'][0]['metric_bindings_api']
        resolved = client.get(link).json()
        assert resolved['claims'][0]['claim_id'] == claim['claim_id']
        assert resolved['claims'][0]['sources'] == claim['urls']
        assert resolved['claims'][0]['status'] == 'linked'
        assert 'cannot establish identical' in resolved['caveat']
        code = _get(client, '/code', gen)
        commits = {(row['node_id'], row['generation']): row['commit'] for row in code['attempts']}
        assert all(commits[key] for key in [(0, 0), (1, 0), (2, 0), (2, 1)])
        for ref in resolved['claims'][0]['nodes']:
            assert ref['code_commit'] == commits[ref['node_id'], ref['attempt']]
            diff = client.get(ref['code_api'])
            assert diff.status_code == 200 and 'candidate.py' in diff.text
            result = client.get(ref['result_api'])
            assert result.status_code == 200 and 'node_evaluated' in result.text
        for binding, receipt in zip(resolved['bindings'], receipts, strict=True):
            assert binding['attempt_verified'] and binding['node_generation'] == 0
            assert binding['terminal_seq'] == receipt['node_terminal_seq']
            assert (binding['test_id'], binding['cohort'], binding['policy']) == (
                _TEST, 'held-out grid', 'protected score.py')
            assert binding['measurement']['value'] == receipt['metrics'][_METRIC]['value']
            assert binding['measurement']['channel'] == 'declared'
            assert binding['uploads'][0]['upload_id'] == receipt['upload_id']
            assert binding['uploads'][0]['consistency'] == 'matches_measured'
        notices = _get(client, '/result-notices', gen)
        assert {n['id'] for n in notices['items']} == {'node:0:0', 'node:1:0', 'node:2:1', 'run'}
        revoke_evidence(store, 'node:1:0', 'fixture invalidation after report')
        stale = client.get(link).json()
        assert stale['evidence_status'] == stale['claims'][0]['status'] == 'STALE'
        assert client.get(_RUN + '/research-export', params={'expected_generation': gen,
                          'report_seq': seq}).status_code == 409


def _legacy_run(root, *, current_disposition):
    rd = root / 'study'
    rd.mkdir()
    store = EventStore(rd / 'events.jsonl')
    store.append('run_started', {'run_id': 'study', 'run_uid': 'legacy-study', 'task_id': 'archived',
                                 'direction': 'min', 'goal': 'An archived CPU sweep'})
    generation = run_generation_token(store.read_all())
    direction = 'Retain the original split and prospective decision criteria. ' * 135
    for i in range(7):
        ev = store.append('hint', {'text': f'{i} {direction}', 'source': 'operator'})
    directions_seq = ev.seq
    store.append('hypothesis_added', {'id': 'q-legacy', 'source': 'operator',
                                     'statement': 'Do historical metrics support a production change?'})
    for i in range(3):
        store.append('node_created', {'node_id': i, 'operator': 'fit', 'parent_ids': [],
                                      'idea': {'operator': 'fit', 'parent_card_id': 'q-legacy'}})
        store.append('node_evaluated', {'node_id': i, 'generation': 0, 'metric': None,
              'extra_metrics': {'loss': 0.25, 'throughput': 17.0},
              'extra_metrics_provenance': {'loss': 'declared', 'throughput': 'engine'}})
    store.append_many([('research_completed', {'memo': {
        'summary': f'Memo {i}', 'reasoning': direction,
        'claims': [{'statement': 'Observed auxiliary loss on the archived corpus.', 'node_ids': [1]}]}})
        for i in range(57)])
    store.append_many([('report_generated', {'content': {'headline': f'Archived version {i}',
        'body_markdown': f'The original production note for trial {i}.'}}) for i in range(205)])
    report = store.append('report_generated', {'content': {'headline': 'Archived auxiliary measurements',
        'key_metrics': {'metrics': [{'key': 'loss', 'test_id': _TEST, 'cohort': 'split A',
                                     'policy': 'archived ruler'}, {'key': 'metric', 'test_id': _TEST}],
                        'nodes': [{'node_id': 1, 'node_generation': 0}]}}})
    (rd / 'config.snapshot.json').write_text(Settings(**_SETTINGS).model_dump_json(), encoding='utf-8')
    (rd / 'task.snapshot.json').write_text('{"kind":"quadratic"}', encoding='utf-8')
    registration = _registration('archived', {'recorded': {'node_id': 1}},
                                 title='Archived sweep', hypothesis='Inspect retained output',
                                 question_card_id='q-legacy')
    (rd / 'protocol_amendments.jsonl').write_text(json.dumps({
        'amendment_id': 'am1-legacy', 'version': 1, 'kind': 'experiment', 'run_uid': 'legacy-study',
        'generation': generation, 'payload': registration}) + '\n', encoding='utf-8')

    commands = rd / '.commands'
    commands.mkdir()
    ids = ['cmd_' + character * 32 for character in ('a', 'b')]
    notice = {'kind': 'truncated', 'field': 'summary', 'count': 3}
    for command_id in ids:
        (commands / f'{command_id}.json').write_text(json.dumps({
            'id': command_id, 'status': 'succeeded', 'event_type': 'research_completed',
            'event_seq': 1, 'run_generation': generation, 'intake_notices': [notice]}), encoding='utf-8')
    notice_id = hashlib.sha256(json.dumps([generation, ids[0], 0, notice],
                                          sort_keys=True).encode()).hexdigest()
    notices = rd / 'research_notice_dispositions.jsonl'
    notices.write_text(json.dumps({
        'action_id': 'historical-review', 'command_id': ids[0], 'notice_id': notice_id,
        'generation': generation if current_disposition else '0' * 64, 'disposition': 'resolved',
        'reason': 'Reviewed retained memo in original run.'}) + '\n', encoding='utf-8')
    workdir = rd / 'nodes' / 'node_1'
    workdir.mkdir(parents=True)
    output = workdir / 'per-query.json'
    output.write_text(json.dumps({'keys': _KEYS, _METRIC: [0.25] * 8}), encoding='utf-8')
    (workdir / 'score.log').write_text('loss=0.25. throughput=17.0.\n', encoding='utf-8')
    return rd, store, generation, report.seq, directions_seq, output


@pytest.mark.parametrize('current_disposition', [True, False], ids=['mixed-notices', 'journal-without-current-dispositions'])
def test_legacy_evidence_preserves_unknowns_and_read_only_continuations(tmp_path, current_disposition):
    rd, store, gen, report_seq, direction_seq, output = _legacy_run(
        tmp_path, current_disposition=current_disposition)
    before = {path.relative_to(rd): path.read_bytes() for path in rd.rglob('*') if path.is_file()}
    with TestClient(make_app(tmp_path)) as client:
        first = _get(client, '/research-map', gen, max_bytes=4096, max_items=3)
        assert first['response_budget']['limited']
        assert 'operator_directions' in first['response_budget']['omitted_sections']
        assert first['source_health']['notice_dispositions']['file_present'] is True
        assert first['source_health']['notice_dispositions']['read_complete'] is True
        full = _get(client, '/research-map', gen, collections=['operator_directions', 'quality', 'nodes'])
        coverage = full['quality']
        assert coverage['unclassified_nodes'] == 3 and coverage['job_role_counts'] == {}
        assert coverage['notice_dispositions']['counts']['resolved'] == int(current_disposition)
        assert coverage['notice_dispositions']['file_present'] is True
        assert 'journal' not in coverage['notice_resolution']
        assert 'remain unknown' in coverage['notice_resolution']
        assert all(row['job_role'] is None and not row['metric_present']
                   and row['extra_metric_keys'] == ['loss', 'throughput'] for row in full['nodes']['items'])
        last = full['operator_directions']['item_details'][-1]
        assert last['text_truncated'] and last['event_seq'] == direction_seq
        detail = client.get(last['full_ref'])
        assert detail.status_code == 200, detail.text
        event, = detail.json()['events']
        assert event['seq'] == direction_seq
        assert hashlib.sha256(event['data']['text'].strip().encode()).hexdigest() == last['text_sha256']

        noticed = _get(client, '/research-notices', gen, limit=1)
        item = noticed['items'][0]
        assert item['disposition_recorded'] is current_disposition
        assert item['disposition'] == ('resolved' if current_disposition else 'unreviewed')
        more = _get(client, '/research-notices', gen, limit=1, offset=noticed['next_offset'])
        assert not more['items'][0]['disposition_recorded'] and more['next_offset'] is None
        assert noticed['remediation']['owner'] and noticed['remediation']['action']

        cursors = {}
        seen = {'research_memos': [], 'reports': []}
        for _ in range(110):
            page = _get(client, '/research-map', gen, max_bytes=7000, max_items=9,
                        collections=list(seen), cursors=json.dumps(cursors))
            assert page['response_budget']['bytes'] <= 7000
            assert page['response_budget']['items_returned'] <= 9
            for name in seen:
                seen[name].extend(page[name]['items'])
                cursors[name] = page[name]['next_cursor']
            if not any(page[name]['has_more'] for name in seen):
                break
        assert [x['seq'] for x in seen['reports']] == list(reversed(
            [e.seq for e in store.read_all() if e.type == 'report_generated']))
        assert [x['summary'] for x in seen['research_memos']] == [f'Memo {i}' for i in reversed(range(57))]
        assert any(row['detail_truncated'] for row in seen['research_memos'])

        bound = _get(client, f'/report/versions/{report_seq}/metric-bindings', gen)
        loss, scalar = bound['bindings']
        assert loss['measurement'] == {'status': 'recorded', 'value': 0.25, 'channel': 'declared'}
        assert loss['attempt_verified'] and loss['cohort'] == 'split A' and loss['policy'] == 'archived ruler'
        assert scalar['measurement'] == {'status': 'unknown', 'value': None, 'channel': None}
        assert loss['comparability_record'] is None and not loss['uploads']
        page = _get(client, '/result-notices', gen, limit=1)
        assert page['items'][0]['score'] is None and page['items'][0]['secondary_metrics'][0]['value'] == 0.25
        next_page = _get(client, '/result-notices', gen, limit=1, cursor=page['next_cursor'])
        assert next_page['items'][0]['id'] != page['items'][0]['id']
        receipt = _upload(_api(client), gen, 1, output, 'archived', 'not-registered', 'unregistered')
        assert receipt['status'] == 400 and 'has no arm' in str(receipt)

    replayed = fold(store.read_all())
    assert all(n.job_role is None and n.metric is None for n in replayed.nodes.values())
    assert {path.relative_to(rd): path.read_bytes() for path in rd.rglob('*') if path.is_file()} == before
