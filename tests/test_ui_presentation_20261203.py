import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SLOTS = re.compile(r"\{(\d+)\}")


def test_russian_catalogue_preserves_placeholder_indices():
    # English source strings are the keys in this repo's catalogue.
    locale = json.loads((ROOT / "ui/src/locales/ru.json").read_text(encoding="utf-8"))
    assert locale["count"] == len(locale["messages"])
    for key, message in locale["messages"].items():
        assert set(SLOTS.findall(message)) == set(SLOTS.findall(key)), key
    for key, forms in locale["plurals"].items():
        for form, message in forms.items():
            assert set(SLOTS.findall(message)) == set(SLOTS.findall(key)), (key, form)


@pytest.mark.parametrize("script", [
    """
    import { authorLabel, campaignView, comparisonView, fmtCI, fmtP, fmtStat,
      runNodeLabel } from './ui/src/campaignModel.js'
    assert.equal(authorLabel('__proto__'), 'unknown')
    assert.equal(authorLabel('constructor'), 'unknown')
    assert.equal(runNodeLabel('run', 0), 'run#0')
    assert.equal(runNodeLabel('run', null), 'run')
    assert.equal(runNodeLabel('', null), '—')
    for (const value of [undefined, null, '', NaN, Infinity, -Infinity]) {
      assert.equal(fmtStat(value), '—')
      assert.equal(fmtP(value), '—')
      assert.equal(fmtCI(value, 1), '—')
    }
    assert.equal(fmtStat(0), '0')
    assert.equal(fmtP(1), '1.0000')
    assert.equal(fmtP(-0.2), '—')
    assert.equal(fmtP(1.2), '—')
    assert.equal(fmtCI(2, 1), '—')
    assert.equal(comparisonView({ contrasts: [null, 1] }).rows.length, 0)
    const view = campaignView({ runs: [null, { experiments: [null, {}, {
      experiment_id: 'x', contrasts: [null, { status: 'unavailable', significant: true }]
    }] }], narrative: 'invalid' })
    assert.equal(view.narrative, null)
    assert.equal(view.runs.length, 1)
    assert.equal(view.runs[0].experiments.length, 1)
    assert.equal(view.runs[0].experiments[0].rows[0].significant, false)
    """,
    """
    import { compareCell, compareCsv, compareRows, sortRows } from './ui/src/compareTableModel.js'
    const rows = compareRows({ nodes: {
      0: { idea: { params: { x: 2 } } }, 1: { idea: { params: { x: 10 } } },
      2: { idea: { params: { x: '11', constructor: 'recorded' } } },
      3: { idea: { params: { x: Infinity } } }, 4: { idea: { params: { x: null } } },
      5: null,
    } })
    const x = { group: 'params', name: 'x' }
    const own = { group: 'params', name: 'constructor' }
    assert.equal(compareCell(rows[0], own), undefined)
    assert.equal(compareCell(rows[2], own), 'recorded')
    for (const perm of [rows, [...rows].reverse(), rows.slice(2).concat(rows.slice(0, 2))]) {
      assert.deepEqual(sortRows(perm, x).map(r => r.id), [0, 1, 2, 3, 4])
      assert.deepEqual(sortRows(perm, x, true).map(r => r.id), [2, 1, 0, 3, 4])
    }
    const csv = compareCsv(rows, [x, own])
    assert.ok(!/Infinity|function Object/.test(csv))
    """,
    """
    import { resultNoticeBrief, resultNoticeText } from './ui/src/resultNoticeModel.js'
    const run = { kind: 'run', status: 'finished', evaluated: 10, failed: 0,
      score: null, confirmed_mean: null, selected_node: null }
    for (const [reason, expected] of [
      ['finalized', /Серия завершена/], ['aborted', /причина не уточнена/],
      ['error', /остановлена из-за ошибки/], ['stopped', /Серия прервана/],
      ['some_internal_reason', /Работа серии завершена/],
    ]) {
      const notice = { ...run, reason }
      assert.match(resultNoticeText(notice, 'ru').title, expected)
      assert.match(resultNoticeBrief(notice, 'ru'), expected)
      assert.doesNotMatch(resultNoticeBrief(notice, 'ru'), /aborted|some_internal_reason/)
    }
    const node = { kind: 'node', status: 'aborted', node_id: 0, attempt: 0,
      score: null, confirmed_mean: null }
    assert.match(resultNoticeText(node, 'ru').outcome, /Завершённого результата нет/)
    """,
], ids=["campaign-gaps", "comparison-sort", "terminal-copy"])
def test_ui_presentation_models(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the UI models")
    subprocess.run(
        [node, "--input-type=module", "-e", "import assert from 'node:assert/strict';\n" + script],
        cwd=ROOT, timeout=30, check=True,
    )
