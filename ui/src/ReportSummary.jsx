import React, { useState } from 'react'
import Markdown from './markdown.jsx'
import { apiUrl, getBlob } from './api.js'
import { downloadBlob } from './accessibility.jsx'
import { metricBasisText as metricBasis, reportSummaryView } from './reportSummaryModel.js'
import { uiText, useUILanguage } from './uiLanguage.js'
import './report-summary.css'

export default function ReportSummary({ card, headingLevel = 2 }) {
  useUILanguage()
  const [unavailable, setUnavailable] = useState('')
  const view = reportSummaryView(card)
  if (!view) return null
  const Heading = headingLevel === 2 ? 'h2' : headingLevel === 3 ? 'h3' : 'h4'
  return <section className="report-summary" style={{ overflowWrap: 'anywhere' }} aria-label={uiText('Report summary')}>
    <header className="agent-report-head">
      <Heading>{uiText('Report summary')}</Heading>
      <span className={view.stale ? 'pill warn' : 'pill'}>{view.freshnessText}</span>
      {view.coverage && <span className="muted">{view.coverage}</span>}
    </header>
    {view.reasons.length > 0 && <p className="report-coverage-warning">{view.reasons.join(' ')}</p>}
    {view.metrics.length > 0 && <div>
      <strong>{uiText('Recorded measurements')}</strong>
      <dl className="report-summary-metrics">
        {view.metrics.map((row, i) => <div key={i}>
          <dt>{row.metricName}</dt>
          <dd><b>{row.value}</b>{row.origin && <span>{row.origin}</span>}<small>{metricBasis(row)}</small></dd>
        </div>)}
      </dl>
    </div>}
    {view.headline && <div>
      <strong>{uiText('Author’s interpretation')}</strong>
      <Markdown text={view.headline} externalOnly />
    </div>}
    {(view.limits.length > 0 || view.limitations.length > 0) && <div>
      <strong>{uiText('Limitations')}</strong>
      <ul>{view.limits.map((item, i) => <li key={i}>{item}</li>)}
        {view.limitations.map((item, i) => <li key={`authored-${i}`}><Markdown text={item} externalOnly /></li>)}</ul>
    </div>}
    {view.artifacts.length > 0 && <div>
      <strong>{uiText('Artifacts')}</strong>
      <ul>{view.artifacts.map(row => <li key={row.href}>
        <a href={apiUrl(row.href)} onClick={row.kind === 'figure' ? async event => {
          event.preventDefault()
          setUnavailable('')
          try {
            const blob = await getBlob(row.href)
            const ext = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp' }[blob.type]
            if (!ext || !downloadBlob(`report-figure.${ext}`, [blob], blob.type)) setUnavailable(row.href)
          } catch {
            setUnavailable(row.href)
          }
        } : undefined}>{row.name}</a>
        {row.artifactName && <> · {row.artifactName}</>}
        {unavailable === row.href && <p role="status">{uiText('This figure is no longer available.')}</p>}
      </li>)}</ul>
    </div>}
    {view.nextSteps.length > 0 && <div>
      <strong>{uiText('Next steps from the author')}</strong>
      <ul>{view.nextSteps.map((item, i) => <li key={i}><Markdown text={item} externalOnly /></li>)}</ul>
    </div>}
    {view.normalized && <p className="muted">{uiText('Display spacing corrected')}</p>}
  </section>
}
