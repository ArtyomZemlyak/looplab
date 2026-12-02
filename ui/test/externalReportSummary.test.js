import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import React from 'react'
import { contrastRow } from '../src/campaignModel.js'
import { reportSummaryMarkdown } from '../src/reportSummaryModel.js'
import { fetchStub, mountLive, until } from './_mount.js'
import { generation, node, payload } from './_resultNoticesFixtures.js'

const figureHref = '/api/runs/family%2Fdemo/report-figures/' + 'a'.repeat(64)
const summary = {
  headline: 'Проверили `node_12`. Дальше сверим.',
  limitations: ['Одна выборка'], limitation_codes: ['declared_baseline'],
  next_steps: ['Сверить второй тест'],
  artifacts: [{ kind: 'figure', label: 'Plot', href: figureHref }, { kind: 'figure', href: 'javascript:alert(1)' }],
  freshness: { status: 'stale', at_node: 2, current_nodes: 3, reasons: [{ code: 'newer_terminal' }] },
  metrics: [
    { key: 'objective', node_id: 1, attempt: 0, value: 0, baseline_node_id: 0, baseline_attempt: 0,
      baseline_value: .5, delta: -.5, basis: 'declared_baseline' },
    { key: 'metric_name', value: null, test_id: 'test_17', basis: 'recorded_values' },
    { key: 'contrast', value: .4, baseline_value: .3, baseline_node_id: 0, delta: .1, ci95_low: -.1,
      ci95_high: .3, basis: 'paired_control' },
  ],
  display_normalized: true,
  raw_text: { headline: 'Проверили`node_12`.Дальше сверим.' },
}

test('Markdown report summary has zero, missing, comparison basis, CI and a bounded artifact list', () => {
  const markdown = reportSummaryMarkdown(summary)
  assert.match(markdown, /Review needed · Covers 2 of 3 experiments/)
  assert.match(markdown, /Objective = 0 .*Declared baseline.*#0.*0.5 · Δ -0.5/)
  assert.match(markdown, /metric_name = not measured .*Test test_17/)
  assert.match(markdown, /95% CI \[-0.1, 0.3\]/)
  assert.match(markdown, /Author’s interpretation\*\*\nПроверили `node_12`/)
  assert.ok(markdown.includes(figureHref))
  assert.doesNotMatch(markdown, /javascript:|raw_text|display_normalized/)
})

test('Russian report and campaign table preserve authored text and technical identifiers', async () => {
  const h = await mountLive()
  try {
    const locale = await h.load('/src/uiLanguage.js')
    const { default: ReportSummary } = await h.load('/src/ReportSummary.jsx')
    const { ContrastTable } = await h.load('/src/CampaignTables.jsx')
    const { reportSummaryMarkdown: localizedMarkdown } = await h.load('/src/reportSummaryModel.js')
    localStorage.setItem('looplab.language', 'en')
    const rows = [contrastRow({ id: 'a', status: 'computed', metric: 'metric_name', test: 'test_17',
      treatment: 'node_12', control: 'baseline_1', treatment_source: { stale: true, consistency: 'differs_from_measured' },
      scientific_comparability: { status: 'unknown', reason: 'scientific comparability requires two attested contracts' } })]
    const view = await h.mount(() => React.createElement(React.Fragment, null,
      React.createElement(ReportSummary, { card: summary }),
      React.createElement(ContrastTable, { rows, caption: 'Paired comparison' })))
    assert.match(view.container.textContent, /Recorded measurements/)
    await React.act(async () => { locale.setUILanguage('ru'); await locale.loadUILanguage() })
    const content = view.container.textContent
    for (const phrase of ['Сводка отчёта', 'Нужно обновить', 'Указанная база сравнения',
      'Записанные измерения', 'Одна выборка', 'Сверить второй тест', 'Данные эксперимента устарели',
      'Результат эксперимента расходится с измерением', 'Тест test_17', 'metric_name', 'node_12', 'baseline_1'])
      assert.ok(content.includes(phrase), phrase)
    assert.equal(view.container.querySelector('.report-summary code').textContent, 'node_12')
    assert.equal(view.container.querySelector('.report-summary a').getAttribute('href'), figureHref)
    assert.match(localizedMarkdown(summary), /Измерения|Записанные измерения/)
    assert.match(localizedMarkdown(summary), /metric_name = не измерено/i)
    assert.doesNotMatch(content, /scientific comparability requires two attested contracts/)
    assert.ok(view.container.querySelector('[title="Для сопоставления нужны два подтверждённых протокола оценки"]'))
    const catalogue = JSON.parse(readFileSync(new URL('../src/locales/ru.json', import.meta.url), 'utf8'))
    assert.equal(catalogue.count, Object.keys(catalogue.messages).length)
  } finally { await h.close() }
})

test('result notices show normalized prose with an accessible original and measured evidence', async () => {
  const raw = 'Проверили`metric_name`на `node_12`.Дальше сверим.'
  const h = await mountLive({ routes: {
    'GET /api/runs/r/result-notices': payload([{ ...node, commentary_status: 'published',
      commentary_source: 'external', commentary: 'Проверили `metric_name` на `node_12`. Дальше сверим.',
      raw_text: raw, display_normalized: true }]),
  } })
  try {
    localStorage.setItem('looplab.language', 'en')
    const { default: AssistantResults } = await h.load('/src/AssistantResults.jsx')
    const view = await h.mount(AssistantResults, { runId: 'r', generation })
    await until(() => view.container.querySelector('.asst-result-notice'), 'result notice')
    const result = view.container.querySelector('.asst-result-notice')
    assert.deepEqual([...result.querySelectorAll('code')].map(code => code.textContent), ['metric_name', 'node_12'])
    assert.match(result.textContent, /Display spacing corrected/)
    assert.ok(result.textContent.includes(raw))
    assert.match(result.textContent, /Measurements and caveats/)
    assert.match(result.textContent, /External agent · interpretation/)
  } finally { await h.close() }
})
