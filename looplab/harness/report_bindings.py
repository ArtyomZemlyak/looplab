"""Resolve report references to native per-query metadata, without reading arrays."""
from pathlib import Path
from fastapi import HTTPException
from looplab.events.replay import fold
from looplab.events.run_generation import run_generation_token
from looplab.harness import evaluation_faithfulness as faithfulness
from looplab.harness.campaign import read_journal
from looplab.harness.journals import read_event_source
from looplab.harness.per_query import _measured, current_uploads, read_manifest


def snapshot(rd: Path, generation: str, seq: int) -> dict:
    from looplab.serve.report_history import report_version
    events = read_event_source(rd)
    if run_generation_token(events) != generation:
        raise HTTPException(409, 'run generation changed')
    state = fold(events)
    report = report_version(events, seq)
    if report is None:
        raise HTTPException(404, 'report version unavailable')
    rows, health = read_manifest(rd)
    uploads = current_uploads([u for u in rows if u.get('run_uid') == state.run_uid and u.get('generation') == generation], state)
    protocol, protocol_health = read_journal(rd)
    # A saved report can cite only contract and review evidence already recorded when it was written.
    protocol = [row for row in protocol if (row.get("at_event_seq") or 0) < seq]
    refs = report.get('key_metrics') or {}
    bindings = []
    for node_ref in refs.get('nodes', []):
        node = state.nodes.get(node_ref.get('node_id'))
        result = faithfulness.node_verdict(protocol, state, node, complete=protocol_health["read_complete"])
        for metric in refs.get('metrics', []):
            key, test_id = metric.get('key'), metric.get('test_id')
            candidates = []
            for upload in uploads:
                if upload.get('node_id') != node_ref.get('node_id') or not test_id or upload.get('test_id') != test_id:
                    continue
                check = upload.get('consistency') or {}
                metric_name = check.get('metric') if check.get('node_metric') == key else key
                if metric_name not in (upload.get('metrics') or {}):
                    continue
                attempt = upload.get('node_generation')
                expected = node_ref.get('node_generation')
                attempt_verified = (node is not None and not upload.get("stale")
                                    and type(attempt) is int and attempt == node.attempt
                                    and (expected is None or expected == attempt))
                matched_check = check.get('metric') == metric_name and check.get('node_metric') == key
                consistency = "unchecked"
                if attempt_verified:
                    scalar = _measured(node, None if key == "objective" else key)
                    if scalar is None:
                        consistency = "no_measured_value"
                    elif matched_check:
                        consistency = check.get("status", "unchecked")
                science = faithfulness.vector_verdict(result, upload, metric_name)
                if not attempt_verified or not health["read_complete"]:
                    science = {**science, "status": "unknown", "reason": "report binding unavailable"}
                candidates.append({'upload_id': upload.get('upload_id'), 'attempt': attempt,
                                   'attempt_verified': attempt_verified, 'stale': upload.get('stale'),
                                   'n_queries': upload.get('n_queries'), 'uploaded_metric': metric_name,
                                   'experiment_id': upload.get('experiment_id'),
                                   'arm': upload.get('arm'),
                                   'source': upload.get('source'), 'consistency': consistency,
                                   'evaluation_faithfulness': science})
            node_result = result
            if (node is None or node.terminal_event_seq is None or node.terminal_event_seq >= seq
                    or (node_ref.get("node_generation") is not None
                        and node_ref["node_generation"] != node.attempt)
                    or key != result.get("facets", {}).get("primary_metric")
                    or _measured(node, None if key == "objective" else key) is None):
                node_result = {"status": "unknown", "reason": "bound primary scalar unavailable"}
            bindings.append({'node_id': node_ref.get('node_id'), 'node_generation': node_ref.get('node_generation'),
                             'metric': key, 'test_id': test_id, 'uploads': candidates[:3],
                             'evaluation_faithfulness': node_result,
                             'additional_uploads': max(0, len(candidates) - 3)})
    return {'generation': generation, 'report_seq': seq, 'bindings': bindings[:128], 'total': len(bindings),
            'truncated': len(bindings) > 128, 'upload_history_complete': health.get('read_complete', False),
            'caveat': 'Only matching declared test and metric keys are shown. Attempt and numeric consistency do not prove identical GT, cohort or policy; report labels are declarations.'}
