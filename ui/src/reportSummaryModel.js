import { resultCaveatText } from './resultNoticeModel.js'
import { effectiveUILanguage, uiMessage, uiText } from './uiLanguage.js'

const BASIS = {
  recorded_values: 'Recorded values',
  declared_baseline: 'Declared baseline',
  same_parent_conditions: 'Parent with matching recorded conditions',
  paired_control: 'Paired contrast with control',
}
const LIMIT = {
  recorded_values_only: 'Recorded values alone do not establish comparable improvement.',
  declared_baseline: 'A declared baseline gives a numeric difference. Matching conditions and statistical significance require separate evidence.',
  paired_comparability_unverified: 'Scientific comparability has yet to be verified for some displayed contrasts.',
  missing_metrics: 'Some requested measurements are unavailable.',
  withdrawn_evidence: 'Evidence was withdrawn. Affected measurements have been withheld.',
}
const FRESHNESS = { current: 'Current evidence', stale: 'Review needed', unknown: 'Freshness unknown' }
const ARTIFACT = { figure: 'Report figure', comparison: 'Paired comparison' }

const fmt = value => Number(value.toPrecision(8)).toString()
const measured = value => Number.isFinite(value) ? fmt(value) : uiText('not measured')
export const reportArtifactHref = value => typeof value === 'string'
  && /^\/api\/runs\/[\w.%~-]+\/(?:report-figures\/[0-9a-f]{64}|experiments\/[\w.%~-]+\/comparison)$/.test(value)
  ? value : null

function nodeLabel(runId, nodeId, attempt) {
  if (!Number.isSafeInteger(nodeId)) return ''
  const node = runId ? `${runId}#${nodeId}` : `#${nodeId}`
  return Number.isSafeInteger(attempt) ? uiMessage('Experiment {0} · attempt {1}', [node, attempt])
    : uiMessage('Experiment {0}', [node])
}

export function reportSummaryView(card) {
  if (!card || !Object.hasOwn(FRESHNESS, card.freshness?.status)) return null
  const fresh = card.freshness
  const reasons = (fresh.reasons || []).map(row => {
    if (row.code === 'newer_terminal') return uiText('A newer evaluation result is available.')
    if (row.code === 'newer_operator_direction') return uiText('The operator gave a newer direction.')
    if (row.code === 'newer_nodes') return uiText('The run contains newer experiments.')
    if (row.code === 'superseded_report') return uiText('A newer report version is available.')
    if (row.code === 'report_not_current') return uiText('This version is outside the current report.')
    if (row.code === 'attempt_changed') return uiText('A referenced attempt has changed.')
    if (row.code === 'measurement_changed') return uiText('A referenced measurement has changed.')
    if (row.code === 'incomplete_evidence') return uiText('Report evidence is incomplete.')
    if (row.code === 'newer_campaign_evidence') return uiText('Campaign evidence changed after publication.')
    if (row.code === 'coverage_inconsistent') return uiText('The report claims more experiments than are visible.')
    return ''
  }).filter(Boolean)
  const coverage = Number.isSafeInteger(fresh.at_node) && Number.isSafeInteger(fresh.current_nodes)
    ? uiMessage('Covers {0} of {1} experiments', [fresh.at_node, fresh.current_nodes])
    : ''
  return {
    headline: card.headline,
    stale: fresh.status === 'stale',
    freshnessText: uiText(FRESHNESS[fresh.status]),
    coverage, reasons,
    normalized: card.display_normalized === true,
    metrics: (card.metrics || []).slice(0, 4).map(row => ({
      metricName: row.label || (row.key === 'objective' ? uiText('Objective') : row.key),
      value: measured(row.value),
      origin: nodeLabel(row.run_id, row.node_id, row.attempt),
      basis: uiText(BASIS[row.basis] || BASIS.recorded_values),
      test: row.test_id ? uiMessage('Test {0}', [row.test_id]) : '',
      cohort: row.cohort ? uiMessage('Cohort {0}', [row.cohort]) : '',
      policy: row.policy ? uiMessage('Policy {0}', [row.policy]) : '',
      baseline: nodeLabel(row.baseline_run_id, row.baseline_node_id, row.baseline_attempt),
      baselineValue: measured(row.baseline_value),
      delta: Number.isFinite(row.delta) ? fmt(row.delta) : '',
      ci: Number.isFinite(row.ci95_low) && Number.isFinite(row.ci95_high)
        ? `${uiText('95% CI')} [${fmt(row.ci95_low)}, ${fmt(row.ci95_high)}]` : '',
    })),
    limits: (card.limitation_codes || []).map(code => LIMIT[code] ? uiText(LIMIT[code])
      : resultCaveatText(code, effectiveUILanguage())),
    limitations: card.limitations || [],
    nextSteps: card.next_steps || [],
    artifacts: (card.artifacts || []).filter(row => reportArtifactHref(row.href)).map(row => ({
      href: row.href, kind: row.kind, artifactName: row.label, name: uiText(ARTIFACT[row.kind] || 'Artifact'),
    })),
  }
}

export function metricBasisText(row) {
  return [row.basis, row.test, row.cohort, row.policy, row.baseline && `${row.baseline} = ${row.baselineValue}`,
    row.delta && `Δ ${row.delta}`, row.ci].filter(Boolean).join(' · ')
}

export function reportSummaryMarkdown(card) {
  const view = reportSummaryView(card)
  if (!view) return ''
  const lines = [`### ${uiText('Report summary')}`, [view.freshnessText, view.coverage].filter(Boolean).join(' · ')]
  lines.push(...view.reasons)
  if (view.metrics.length) {
    lines.push('', `**${uiText('Recorded measurements')}**`)
    for (const row of view.metrics) {
      lines.push(`- ${row.metricName} = ${row.value} · ${[row.origin, metricBasisText(row)].filter(Boolean).join(' · ')}`)
    }
  }
  if (view.headline) lines.push('', `**${uiText('Author’s interpretation')}**`, view.headline)
  for (const [label, items] of [
    ['Limitations', [...view.limits, ...view.limitations]],
    ['Artifacts', view.artifacts.map(row => `[${row.name}](${row.href}) ${row.artifactName || ''}`.trim())],
    ['Next steps from the author', view.nextSteps],
  ]) {
    if (items.length) lines.push('', `**${uiText(label)}**`, ...items.map(item => `- ${item}`))
  }
  if (view.normalized) lines.push('', uiText('Display spacing corrected'))
  return lines.join('\n')
}
