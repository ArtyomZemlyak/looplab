import React, { useState } from 'react'
import { get, runApiPath } from './api.js'
import { uiText, useUILanguage } from './uiLanguage.js'

export default function ReportMetricBindings({ runId, generation, seq }) {
  useUILanguage()
  const [data, setData] = useState(null), [error, setError] = useState(false)
  if (!runId || !Number.isSafeInteger(seq) || !/^[a-f0-9]{64}$/.test(generation || '')) return null
  const load = async () => {
    setError(false)
    try {
      setData(await get(`${runApiPath(runId, `/report/versions/${seq}/metric-bindings`)}?expected_generation=${generation}`, { cache: 'no-store' }))
    } catch { setError(true) }
  }
  return <section>
    <button type="button" onClick={load}>{uiText('Inspect report evidence')}</button>
    {error && <p role="status">{uiText('Metric bindings are unavailable. Refresh before acting.')}</p>}
    {data && <>
      <p>{uiText('Matching test and attempt does not establish matching GT, cohort or policy.')}</p>
      {!data.upload_history_complete && <p role="status">{uiText('Upload history is incomplete; missing evidence is unknown.')}</p>}
      {data.truncated && <p>{uiText('Additional bindings are not shown.')}</p>}
      {data.bindings.map((b, i) => <article key={i}>
        <h5>#{b.node_id} · {b.metric} · {b.test_id || uiText('test not declared')}</h5>
        <p>{uiText('Attempt')} {b.node_generation ?? 'N/A'} · {b.measurement?.value ?? uiText('not measured')}
          {b.cohort && ` · ${b.cohort}`}{b.policy && ` · ${b.policy}`}{b.evidence_status && ` · ${b.evidence_status}`}</p>
        {!b.uploads.length && <p>{uiText('No matching upload found; this is not a zero measurement.')}</p>}
        {b.uploads.map((u, j) => <p key={j}>{u.upload_id} · {u.uploaded_metric} · N {u.n_queries ?? 'N/A'} · {uiText('Attempt')} {u.attempt ?? 'N/A'} · {u.consistency}
          {!u.attempt_verified && ` · ${uiText('attempt not verified')}`}{u.experiment_id && ` · ${u.experiment_id} / ${u.arm}`}</p>)}
        {b.additional_uploads > 0 && <p>{uiText('Additional bindings are not shown.')}</p>}
      </article>)}
      {(data.claims || []).map(claim => <article key={claim.claim_id}>
        <h5>{claim.statement || claim.claim_id}</h5>
        <p>{uiText('Evidence tier')}: {uiText(claim.evidence_tier)} · {uiText(claim.status)}</p>
        {claim.contrast_ref && <p>{uiText('Declared contrast')}: {claim.contrast_ref}</p>}
        <ul>{claim.nodes.map(node => <li key={node.node_id}>
          #{node.node_id} · {uiText('Attempt')} {node.attempt ?? 'N/A'}
          {node.code_api && <> · <a href={node.code_api}>{uiText('Code')}</a></>}
          {node.result_api && <> · <a href={node.result_api}>{uiText('Terminal event')}</a></>}
        </li>)}</ul>
        {claim.sources.map((url, i) => /^https?:\/\//i.test(url)
          ? <p key={i}><a href={url}>{url}</a></p> : <p key={i}>{url}</p>)}
        {!!(claim.omitted_sources || claim.omitted_nodes || claim.statement_truncated)
          && <p>{uiText('Details shortened; inspect the original research memo.')}</p>}
      </article>)}
    </>}
  </section>
}
