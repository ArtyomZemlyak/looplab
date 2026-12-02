import test from 'node:test'
import assert from 'node:assert/strict'
import { fetchStub, mountLive, until, click } from './_mount.js'

test('report bindings display upload consistency without claiming policy matches', async () => {
  const h = await mountLive()
  try {
    const { default: ReportMetricBindings } = await h.load('/src/ReportMetricBindings.jsx')
    globalThis.fetch = fetchStub({ ['GET /api/runs/r/report/versions/5/metric-bindings']: {
      upload_history_complete: true, bindings: [{ node_id: 2, metric: 'Product@200', test_id: 'test1',
        node_generation: 0, cohort: 'Held-out queries', policy: 'Protected scorer', measurement: { value: 0 },
        uploads: [{ upload_id: 'upload1', uploaded_metric: 'product', n_queries: 100, attempt: 0, attempt_verified: true, consistency: 'matches_measured' }] }],
      claims: [{ claim_id: 'c', statement: 'Observed only on held-out queries', evidence_tier: 'measured', status: 'linked',
        sources: ['https://example.test/fixture'], nodes: [{ node_id: 2, attempt: 0,
          code_api: '/api/runs/r/code/diff?commit=123', result_api: '/api/runs/r/log-page?anchor_seq=4' }] }],
    } })
    const view = await h.mount(ReportMetricBindings, { runId: 'r', generation: 'a'.repeat(64), seq: 5 })
    try {
      await click(view.container.querySelector('button'))
      await until(() => view.container.textContent.includes('upload1'), 'upload')
      assert.match(view.container.textContent, /matches_measured/)
      assert.match(view.container.textContent, /does not establish matching GT/)
      assert.match(view.container.textContent, /Attempt 0 · 0 · Held-out queries · Protected scorer/)
      assert.match(view.container.textContent, /Evidence tier: measured/)
      assert.deepEqual([...view.container.querySelectorAll('a')].map(a => a.getAttribute('href')), [
        '/api/runs/r/code/diff?commit=123', '/api/runs/r/log-page?anchor_seq=4', 'https://example.test/fixture',
      ])
    } finally { await view.unmount() }
  } finally { await h.close() }
})
