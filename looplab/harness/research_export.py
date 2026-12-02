"""Portable, bounded report bundle assembled from existing sanitized run evidence."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from fastapi import HTTPException

from looplab.events.run_generation import run_generation_token
from looplab.core.metric_profile import profile_for_run
from looplab.core.run_ref import run_address
from looplab.harness.journals import read_event_source
from looplab.harness.research_map import snapshot

if TYPE_CHECKING:
    from looplab.harness.evidence_edges import EvidenceEdges
    from looplab.harness.report_facts import FactManifest


def export(rd: Path, generation: str, selected: list[int], question_card_id: str | None = None, *,
           root: Path | None = None, rulepack: dict | None = None,
           extra_dependencies: dict[str, list[str]] | None = None,
           fact_manifest: FactManifest | None = None, evidence: EvidenceEdges | None = None) -> dict:
    root = root if root is not None else rd.parent
    from looplab.serve.report_history import report_version, report_digest
    from looplab.serve.report_summary import report_display, run_summary, summary_markdown
    if len(selected) > 10 or len(set(selected)) != len(selected) or any(type(s) is not int or s < 0 for s in selected):
        raise HTTPException(400, 'select at most ten distinct report sequences')
    research = snapshot(rd, generation, limit=100, root=root)
    events = read_event_source(rd)
    if run_generation_token(events) != generation:
        raise HTTPException(409, 'run generation changed')
    from looplab.events.invalidation import invalidated, node_evidence
    from looplab.events.replay import fold
    from looplab.harness.report_bindings import claim_dependencies, claim_index

    state = fold(events)
    dependencies = {ref: claim_dependencies(claim) for ref, (_, claim) in claim_index(state).items()}
    from looplab.harness.rulepacks import (
        RulepackValidationError,
        resolve_rulepack_for_run,
        validate_report_against_rulepack,
        validate_rulepack,
    )
    active_rulepack = None
    effective_deps = dict(extra_dependencies or {})
    rulepack_meta: dict = {'state': 'unconfigured'}
    try:
        if rulepack is not None:
            active_rulepack = validate_rulepack(rulepack)
            rulepack_meta = {
                'state': 'enforced',
                'source': 'explicit',
                'rulepack_id': active_rulepack['rulepack_id'],
                'rulepack_version': active_rulepack['rulepack_version'],
                'rulepack_sha256': active_rulepack['rulepack_sha256'],
            }
        else:
            resolved_rp = resolve_rulepack_for_run(root, rd)
            if resolved_rp.get('extra_dependencies'):
                for k, v in resolved_rp['extra_dependencies'].items():
                    effective_deps.setdefault(k, list(v))
            if resolved_rp['state'] == 'enforced' and resolved_rp.get('rulepack') is not None:
                active_rulepack = resolved_rp['rulepack']
                rulepack_meta = {
                    'state': 'enforced',
                    'source': resolved_rp.get('source'),
                    'rulepack_id': active_rulepack['rulepack_id'],
                    'rulepack_version': active_rulepack['rulepack_version'],
                    'rulepack_sha256': active_rulepack['rulepack_sha256'],
                }
    except RulepackValidationError as exc:
        raise HTTPException(409, {'code': exc.code, 'message': str(exc), 'defects': exc.defects}) from exc

    raw_report_by_seq: dict[int, dict] = {}
    for ev in events:
        if getattr(ev, "type", None) == "report_generated" and type(getattr(ev, "seq", None)) is int:
            ev_data = ev.data if isinstance(ev.data, dict) else {}
            ev_content = ev_data.get("content") if isinstance(ev_data.get("content"), dict) else ev_data
            if isinstance(ev_content, dict):
                raw_report_by_seq[ev.seq] = ev_content

    reports = []
    for seq in selected:
        content = report_version(events, seq)
        if content is None:
            raise HTTPException(404, f'report version {seq} unavailable')
        claim_refs = content.get('claim_refs', [])
        report_id = f'report:{seq}'
        withdrawals = invalidated(events, {**dependencies, report_id: claim_refs})
        km = content.get("key_metrics") or {}
        refs = list(km.get("nodes") or [])
        baseline_id = km.get("baseline_node_id")
        if baseline_id is not None and not any(ref.get("node_id") == baseline_id for ref in refs):
            refs.append({"node_id": baseline_id})
        # Historical reports remain inspectable as historical prose. Their explicit references
        # can never be exported as current evidence after a withdrawal.
        if report_id in withdrawals or any(
                node_evidence(ref.get("node_id"), ref.get("node_generation",
                              getattr(state.nodes.get(ref.get("node_id")), "attempt", None)))
                in withdrawals for ref in refs):
            raise HTTPException(409, "report evidence is STALE")
        if active_rulepack is not None:
            raw_src = raw_report_by_seq.get(seq, {})
            report_for_rulepack = {**content, "report_id": f"report:{seq}"}
            for extra_key in ("comparison_tables", "claim_refs"):
                if extra_key in raw_src and extra_key not in report_for_rulepack:
                    report_for_rulepack[extra_key] = raw_src[extra_key]
            try:
                validate_report_against_rulepack(
                    report_for_rulepack,
                    rulepack=active_rulepack,
                    run_dir=rd,
                    events=events,
                    extra_dependencies=effective_deps or None,
                )
            except RulepackValidationError as exc:
                raise HTTPException(409, {"code": exc.code, "message": str(exc),
                                          "defects": exc.defects}) from exc
        reports.append(content)

    overview_for_check = research.get('campaign_overview')
    if active_rulepack is not None and not selected and isinstance(overview_for_check, dict):
        ov_content = overview_for_check.get('content')
        if isinstance(ov_content, dict):
            try:
                validate_report_against_rulepack(
                    {**ov_content, "report_id": f"report:{overview_for_check.get('published_seq', 'overview')}"},
                    rulepack=active_rulepack,
                    run_dir=rd,
                    events=events,
                    extra_dependencies=effective_deps or None,
                )
            except RulepackValidationError as exc:
                raise HTTPException(409, {"code": exc.code, "message": str(exc),
                                          "defects": exc.defects}) from exc
    direction = None
    if question_card_id is not None:
        from looplab.harness.campaign import experiments_of, read_journal
        from looplab.harness.research_map import _text
        card = state.cards.get(question_card_id)
        if card is None:
            raise HTTPException(404, 'question card unavailable')
        rows, health = read_journal(rd)
        if not health.get('read_complete'):
            raise HTTPException(409, 'protocol history incomplete; direction export unavailable')
        matches = [e for e in experiments_of(rows, state.run_uid).values()
                   if e.get('question_card_id') == question_card_id]
        direction = {'card_id': question_card_id, 'statement': _text(card.statement),
                     'kind': _text(card.card_kind, 64), 'status': _text(card.status, 64),
                     'matched_registrations': len(matches)}
        direction_experiments = [{**{k: _text(e.get(k), 1000) for k in ('title', 'question', 'hypothesis', 'primary_metric')},
                                  'registration': e.get('registration') or {}} for e in matches[:100]]
    lines = ['# Research campaign export', '', f"Run: {research['run_id']}",
             f"Generation: {generation}", f"Event prefix: {events[-1].seq}", '',
             research.get('goal') or 'Campaign goal is unavailable in this bounded map; inspect the original run context.']
    map_budget = research.get('response_budget')
    if map_budget and (map_budget.get('limited') or map_budget.get('omitted_sections')):
        omitted = ', '.join(map_budget.get('omitted_sections') or [])
        lines += ['', '## Bounded research context',
                  'This export includes one bounded map page. Read the research map with its exact collection cursors and section selection for remaining context.']
        if omitted:
            lines += ['Omitted map summaries: ' + omitted + '.']
    profile = profile_for_run(root, run_address(root, rd))
    if profile.get('state') == 'configured':
        value = profile['profile']
        lines += ['', f"## Project metric profile at export: {value['name']}",
                  'Author-declared presentation settings; not evidence of a measured value.']
        for metric in value['metrics']:
            lines.append(f"- {metric['label'] or metric['key']} ({metric['key']}, {metric['role']}): {metric['denominator'] or 'denominator not recorded'}")
        if value['slices']:
            lines += ['', 'Requested slices: ' + ', '.join(value['slices'])]
    overview = research.get('campaign_overview')
    if overview:
        content = overview.get('display_content') or overview.get('content') or {}
        lines += ['', f"## Campaign overview (report {overview['published_seq']})", '', content.get('summary') or '']
        version = report_version(events, overview['published_seq'])
        if version and version.get('campaign_overview'):
            lines += summary_markdown(run_summary(events, state, version, research['run_id'], overview=True))
        for key in ('recommendation', 'recommendation_limits'):
            if content.get(key):
                lines += ['', f'### {key}', content[key]]
        if content.get('report_seqs'):
            lines += ['', 'Related report versions: ' + ', '.join(f'#{n}' for n in content['report_seqs'])]
        for key in ('what_worked', 'what_didnt', 'learnings', 'next_directions', 'caveats'):
            if content.get(key):
                lines += ['', f'### {key}'] + [f'- {value}' for value in content[key]]
        lines += ['', '## Registered questions']
    if not overview:
        lines += ['', '## Registered questions']
    if direction is not None:
        lines += ['', f"## Direction: {direction['statement']}",
                  f"Card: {direction['card_id']} · {direction['kind']} · {direction['status']}",
                  'Only registrations explicitly linked to this card are included.']
    selected_experiments = direction_experiments if direction is not None else research['experiments']['items']
    for exp in selected_experiments:
        lines += ['', f"### {exp.get('title', '')}", exp.get('question', ''), '', exp.get('hypothesis', ''),
                  '', f"Primary metric: {exp.get('primary_metric', 'not available')}",
                  f"Registration: {(exp.get('registration') or {}).get('amendment_id') or 'unknown'}"]
    if (direction is not None and direction['matched_registrations'] > len(direction_experiments)) or (direction is None and research['experiments']['has_more']):
        lines += ['', 'Additional registrations are available through the paginated research map.']
    manifest = []
    api_root = f'/api/runs/{quote(research["run_id"], safe="")}'
    if not reports:
        card = run_summary(events, state, state.report, research['run_id'])
        if card:
            lines += ['', '## Latest local report'] + summary_markdown(card)
    for content in reports:
        seq = content['published_seq']
        digest = report_digest(content)
        card = run_summary(events, state, content, research['run_id'])
        content = report_display(content) if card else content
        lines += ['', f'## Report version {seq}', f'Content SHA-256: {digest}']
        if card:
            lines += summary_markdown(card)
        lines += ['', content.get('headline') or '', '',
                  content.get('summary') or '', '', content.get('verdict') or '', '',
                  content.get('body_markdown') or '']
        if content.get('champion_summary'):
            lines += ['', '### Selected result', content['champion_summary']]
        refs = content.get('key_metrics') or {}
        if refs.get('metrics') or refs.get('nodes'):
            lines += ['', '### Metric references' if card else '### Metric references (values not embedded)']
            lines += [f"- {m.get('label') or m.get('key')} ({m.get('key')})" for m in refs.get('metrics', [])]
            lines += [f"- node #{n.get('node_id')}" + (f" attempt {n['node_generation']}" if n.get('node_generation') is not None else '')
                      for n in refs.get('nodes', [])]
        for key in ('what_worked', 'what_didnt', 'learnings', 'next_directions', 'caveats'):
            values = content.get(key) or []
            if values:
                lines += ['', f'### {key}'] + [f'- {value}' for value in values]
        figures = [f.get('figure_id') for f in content.get('figures') or [] if f.get('figure_id')]
        figure_refs = [{'figure_id': fid, 'sha256': fid, 'api': f'{api_root}/report-figures/{fid}'} for fid in figures]
        if figure_refs:
            lines += ['', '### Figure references'] + [f'- [{ref["figure_id"]}]({ref["api"]}) (SHA-256 {ref["sha256"]})' for ref in figure_refs]
        report_api = f'{api_root}/report/versions/{seq}'
        bindings_api = f'{report_api}/metric-bindings?expected_generation={generation}'
        if content.get('claim_refs'):
            lines += ['', '### Research claim references',
                      *[f'- {ref}' for ref in content['claim_refs']]]
        if refs.get('metrics') or content.get('claim_refs'):
            lines += ['', f'[Report evidence bindings]({bindings_api})']
        manifest.append({'report_seq': seq, 'figures': figures, 'figure_refs': figure_refs,
                         'report_api': report_api, 'metric_bindings_api': bindings_api,
                         'claim_refs': content.get('claim_refs', []), 'content_sha256': digest})
    from looplab.harness.telemetry import project as project_telemetry
    telemetry = project_telemetry(events, state, generation, include_items=True, limit=20)
    lines += ['', '## External harness identity and spend at export', telemetry['meaning'],
              'Receipt state: ' + telemetry['state'],
              'LLM subtotals with coverage: ' + json.dumps(telemetry['llm'], ensure_ascii=False),
              'Agent-reported wall segments (seconds): ' + json.dumps(telemetry['agent_reported_wall_seconds']),
              'Native ledgers (separate): ' + json.dumps(telemetry['native'], ensure_ascii=False)]
    for row in telemetry['items']:
        lines += [f"- node #{row['node_id']} attempt {row['attempt']}: revision {row['revision_id']}; "
                  f"{row['revision']['provider']} / {row['revision']['model']}; {row['observation_level']}; "
                  f"recorded {row['recorded_at']}; receipt {row['receipt_id']}"]
    if telemetry['has_more']:
        lines += ['Only the latest twenty sanitized receipts are embedded; page /external-telemetry with prefix_digest for earlier revisions.']
    publication = (profile.get('profile') or {}).get('publication') if profile.get('state') == 'configured' else None
    adapter = ({'state': 'configured', **publication, 'operation': 'manual download only'}
               if publication else {'state': 'unconfigured'})
    markdown = '\n'.join(lines).strip() + '\n'
    if active_rulepack is not None:
        rendered_rulepack = {
            **active_rulepack,
            "report_rules": {
                **active_rulepack["report_rules"],
                "max_body_bytes": max(int(active_rulepack["report_rules"]["max_body_bytes"]), 4096),
                "require_synced_evidence": False,
            },
        }
        try:
            validate_report_against_rulepack(
                {"report_id": "export:rendered_markdown", "body_markdown": markdown},
                rulepack=rendered_rulepack,
                run_dir=rd,
                events=events,
            )
        except RulepackValidationError as exc:
            raise HTTPException(409, {"code": exc.code, "message": str(exc),
                                      "defects": exc.defects}) from exc
    if len(markdown.encode('utf-8')) > 192 * 1024:
        raise HTTPException(413, 'Export exceeds the response limit; select fewer reports.')
    result = {'version': 1, 'run_id': research['run_id'], 'run_uid': research['run_uid'],
            'generation': generation, 'event_seq': events[-1].seq, 'markdown': markdown,
            'map_response_budget': map_budget, 'external_telemetry': telemetry,
            'observation': {'map_event_seq': research['event_seq'], 'same_event_prefix': research['event_seq'] == events[-1].seq, 'atomic_across_sources': False},
            'markdown_sha256': hashlib.sha256(markdown.encode()).hexdigest(), 'reports': manifest, 'metric_profile': profile, 'rulepack': rulepack_meta, 'direction': direction, 'publication_adapter': adapter,
            'limits': 'Figures are references, not copied bytes; sources are independently read, not an atomic snapshot.'}
    if fact_manifest is not None:
        from looplab.harness.evidence_edges import EvidenceRevisionConflict

        if evidence is None:
            raise HTTPException(400, "fact manifest requires its evidence ledger")
        try:
            graph = evidence.snapshot(expected_revision=fact_manifest.evidence_revision)
        except EvidenceRevisionConflict as exc:
            raise HTTPException(409, "fact manifest evidence revision changed") from exc
        withdrawals = invalidated(events)
        for cell in fact_manifest.cells:
            if cell.status in {"MEASURED", "EXTERNAL_REFERENCE"} and (
                    graph["kinds"].get(cell.cell_id) != "report_cell"
                    or cell.cell_id in graph["status"] or cell.attempt_id in graph["status"]
                    or cell.attempt_id in withdrawals):
                raise HTTPException(409, "fact manifest contains stale or unregistered evidence")
        result["fact_manifest"] = fact_manifest.model_dump(mode="json")
        result["fact_manifest_sha256"] = fact_manifest.sha256
    if len(json.dumps(result, ensure_ascii=False).encode('utf-8')) > 240 * 1024:
        raise HTTPException(413, 'Export exceeds the response limit; select fewer reports.')
    return result
