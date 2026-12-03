"""Resolve the attempt, measurements and claims referenced by a published report."""
from pathlib import Path
import re
from urllib.parse import quote, urlencode

from fastapi import HTTPException

from looplab.core.comparability_rule import record_of
from looplab.core.fitness import is_usable_metric
from looplab.core.run_ref import run_address
from looplab.events.invalidation import invalidated, node_evidence
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness import evaluation_faithfulness as faithfulness
from looplab.harness.campaign import read_journal
from looplab.harness.journals import read_event_source
from looplab.harness.per_query import _measured, current_uploads, read_manifest


def claim_index(state) -> dict:
    return {claim['claim_id']: (memo.get('memo_id'), claim)
            for memo in state.research for claim in memo.get('claims', []) if claim.get('claim_id')}


def claim_dependencies(claim: dict) -> list[str]:
    return [node_evidence(nid, attempt) for nid, attempt in claim.get('node_attempts', {}).items()]


def _claim_bindings(report, published, current, events, api_root, generation):
    from looplab.engine.code_identity import recorded_snapshots

    claims = claim_index(published)
    refs = report.get('claim_refs', [])
    dependencies = {ref: claim_dependencies(claims[ref][1]) for ref in refs if ref in claims}
    report_id = f"report:{report['published_seq']}"
    metric_nodes = (report.get('key_metrics') or {}).get('nodes', [])
    direct_evidence = [node_evidence(node['node_id'], node['node_generation'])
                       for node in metric_nodes if 'node_generation' in node]
    withdrawals = invalidated(events, {**dependencies, report_id: [*refs, *direct_evidence]})
    if not refs:
        return [], withdrawals.get(report_id)
    terminal_seqs = {(event.data['node_id'], event.data['generation']): event.seq
                     for event in events if event.seq < report['published_seq']
                     and event.type in ('node_evaluated', 'node_failed')
                     and type(event.data.get('node_id')) is int
                     and type(event.data.get('generation')) is int}
    code = {}
    for (nid, attempt, _), row in recorded_snapshots(
            event for event in events if event.seq < report['published_seq']).items():
        commit = row.get('commit')
        if row.get('status') == 'recorded' and isinstance(commit, str) and re.fullmatch(r'[0-9a-f]{40,64}', commit):
            code[nid, attempt] = commit
    rows = []
    for ref in refs:
        memo_id, claim = claims.get(ref, (None, {}))
        nodes = []
        node_ids = claim.get('node_ids', [])
        for nid in node_ids[:8]:
            attempt = claim.get('node_attempts', {}).get(str(nid))
            node = published.nodes.get(nid)
            live = current.nodes.get(nid)
            seq = (node.terminal_event_seq if node is not None and node.attempt == attempt
                   else terminal_seqs.get((nid, attempt)))
            commit = code.get((nid, attempt)) if seq is not None else None
            result_api = f'{api_root}/log-page?' + urlencode({
                'direction': 'around', 'anchor_seq': seq, 'limit': 1, 'generation': generation
            }) if seq is not None else None
            nodes.append({'node_id': nid, 'attempt': attempt, 'attempt_verified': seq is not None,
                          'stale': bool(seq is not None and (live is None or live.attempt != attempt
                                                           or live.tombstoned)),
                          'terminal_seq': seq, 'result_api': result_api, 'code_commit': commit,
                          'code_api': f'{api_root}/code/diff?commit={commit}' if commit else None,
                          'evidence_status': withdrawals.get(node_evidence(nid, attempt))})
        urls = claim.get('urls', [])
        sources = [url for url in urls if len(url) <= 500][:4]
        statement = claim.get('statement', '')
        rows.append({'claim_id': ref, 'memo_id': memo_id, 'statement': statement[:500],
                     'evidence_tier': claim.get('evidence_tier', 'unknown'),
                     'sources': sources, 'contrast_ref': claim.get('contrast_ref'),
                     'nodes': nodes, 'omitted_sources': len(urls) - len(sources),
                     'omitted_nodes': len(node_ids) - len(nodes), 'statement_truncated': len(statement) > 500,
                     'status': withdrawals.get(ref, 'linked' if claim else 'unknown')})
    return rows, withdrawals.get(report_id)


def _measurement(node, key, objective_key) -> dict:
    if node is None or node.status != 'evaluated':
        return {'status': 'unknown', 'value': None, 'channel': None}
    if key == 'objective':
        value, channel = node.metric, 'objective'
    elif key in node.extra_metrics:
        value = node.extra_metrics[key]
        channel = (node.extra_metrics_provenance or {}).get(key, 'unknown')
    elif key in ('metric', objective_key):
        value, channel = node.metric, 'objective'
    else:
        value, channel = None, None
    available = is_usable_metric(value)
    return {'status': 'recorded' if available else 'unknown',
            'value': value if available else None, 'channel': channel if available else None}


def _upload_bindings(uploads, key, test_id, expected, node_id, node, result, history_complete: bool):
    candidates = []
    for upload in uploads:
        if upload.get('node_id') != node_id or not test_id or upload.get('test_id') != test_id:
            continue
        check = upload.get('consistency') or {}
        metric_name = check.get('metric') if check.get('node_metric') == key else key
        if metric_name not in (upload.get('metrics') or {}):
            continue
        attempt = upload.get('node_generation')
        verified = (node is not None and not upload.get('stale')
                    and expected is not None and type(attempt) is int and attempt == expected)
        matched_check = check.get('metric') == metric_name and check.get('node_metric') == key
        consistency = 'unchecked'
        if verified:
            scalar = _measured(node, None if key == 'objective' else key)
            if scalar is None:
                consistency = 'no_measured_value'
            elif matched_check:
                consistency = check.get('status', 'unchecked')
        science = faithfulness.vector_verdict(result, upload, metric_name)
        if not verified or not history_complete:
            science = {**science, 'status': 'unknown', 'reason': 'report binding unavailable'}
        candidates.append({'upload_id': upload.get('upload_id'), 'attempt': attempt,
                           'attempt_verified': verified, 'stale': upload.get('stale'),
                           'node_terminal_seq': upload.get('node_terminal_seq'),
                           'n_queries': upload.get('n_queries'), 'uploaded_metric': metric_name,
                           'experiment_id': upload.get('experiment_id'), 'arm': upload.get('arm'),
                           'source': upload.get('source'), 'consistency': consistency,
                           'evaluation_faithfulness': science})
    candidates.sort(key=lambda row: not row['attempt_verified'])
    return candidates


def snapshot(rd: Path, generation: str, seq: int, *, root: Path | None = None) -> dict:
    from looplab.serve.report_history import report_version

    events = read_event_source(rd)
    if run_generation_token(events) != generation:
        raise HTTPException(409, 'run generation changed')
    report = report_version(events, seq)
    if report is None:
        raise HTTPException(404, 'report version unavailable')
    state = fold(events)
    published = fold([event for event in events if event.seq < seq])
    rows, health = read_manifest(rd)
    uploads = current_uploads([u for u in rows if u.get('run_uid') == state.run_uid
                               and u.get('generation') == generation], state, by_attempt=True)
    protocol, protocol_health = read_journal(rd)
    protocol = [row for row in protocol if (row.get('at_event_seq') or 0) < seq]
    history_complete = bool(health.get('read_complete', False))
    refs = report.get('key_metrics') or {}
    bindings = []
    for node_ref in refs.get('nodes', []):
        nid, expected = node_ref.get('node_id'), node_ref.get('node_generation')
        pub_node = published.nodes.get(nid)
        if pub_node is not None and expected is None:
            expected = pub_node.attempt
        node = pub_node if (pub_node is not None and expected == pub_node.attempt) else None
        live = state.nodes.get(nid)
        withdrawn = node_evidence(nid, expected) in state.invalidated_evidence
        result = faithfulness.node_verdict(protocol, published, node,
                                           complete=protocol_health['read_complete'])
        for metric in refs.get('metrics', []):
            key, test_id = metric.get('key'), metric.get('test_id')
            candidates = _upload_bindings(uploads, key, test_id, expected if node else None,
                                          nid, node, result, history_complete)
            node_result = result
            if (node is None or node.terminal_event_seq is None or node.terminal_event_seq >= seq
                    or key != result.get('facets', {}).get('primary_metric')
                    or _measured(node, None if key == 'objective' else key) is None):
                node_result = {'status': 'unknown', 'reason': 'bound primary scalar unavailable'}
            bindings.append({'node_id': nid, 'node_generation': node_ref.get('node_generation'),
                             'attempt_verified': node is not None,
                             'terminal_seq': node.terminal_event_seq if node else None,
                             'stale': bool(node and (live is None or live.attempt != expected or live.tombstoned)),
                             'evidence_status': 'INVALIDATED' if withdrawn else None,
                             'metric': key, 'test_id': test_id, 'cohort': metric.get('cohort'),
                             'policy': metric.get('policy'), 'comparability_record': record_of(node),
                             'measurement': _measurement(node, key, published.objective_key),
                             'evaluation_faithfulness': node_result,
                             'uploads': candidates[:3], 'additional_uploads': max(0, len(candidates) - 3)})
    api_root = '/api/runs/' + quote(run_address(root if root is not None else rd.parent, rd), safe='')
    claims, evidence_status = _claim_bindings(report, published, state, events, api_root, generation)
    return {'generation': generation, 'report_seq': seq, 'bindings': bindings[:128], 'total': len(bindings),
            'truncated': len(bindings) > 128, 'upload_history_complete': history_complete,
            'claims': claims, 'evidence_status': evidence_status,
            'caveat': 'Test identity covers query and cluster IDs. Numeric consistency cannot establish identical ground truth, cohort or evaluation policy. Cohort and policy labels are report declarations.'}


def bind_report_facts(cells, *, evidence, evidence_revision: int, read_artifact,
                      destination: Path | None = None):
    """Use one provenance check for native and externally imported report cells."""
    from looplab.harness.report_facts import build_fact_manifest

    return build_fact_manifest(cells, evidence=evidence, expected_revision=evidence_revision,
                               read_artifact=read_artifact, destination=destination)
