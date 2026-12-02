import { uiPlural } from './uiLanguage.js'
// Pure boundary for agent-authored report narratives. Deterministic report analysis still reads the
// folded run state; only this optional, untrusted narrative is projected into a bounded render shape.

export const REPORT_LIMITS = Object.freeze({
  totalChars: 64_000,
  headlineChars: 800,
  paragraphChars: 4_000,
  listItems: 32,
  listItemChars: 1_200,
  triggerChars: 64,
})

export const REPORT_LIST_FIELDS = Object.freeze([
  'what_worked', 'learnings', 'what_didnt', 'next_directions', 'caveats',
])

const {
  totalChars: TOTAL_CHARS, headlineChars: HEADLINE_CHARS, paragraphChars: PARAGRAPH_CHARS,
  listItems: MAX_LIST_ITEMS, listItemChars: LIST_ITEM_CHARS, triggerChars: TRIGGER_CHARS,
} = REPORT_LIMITS

const CONTROL_CHARS = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g
const SINGLE_LINE_SPACE = /[\t\r\n]+/g

export const isAdvisoryRecord = value => value != null && typeof value === 'object' && !Array.isArray(value)
export const advisoryArrayLength = value => Array.isArray(value) ? value.length : 0

// A report can download and render source code, so a merely successful node-detail response is not
// enough: it must prove that it belongs to the champion currently shown. Historical reads also have
// to echo the exact snapshot fence or live code could be presented as old evidence.
export function normalizeReportNodeDetail(value, { nodeId, historySeq = null,
  expectedGeneration = null } = {}) {
  if (!isAdvisoryRecord(value) || value.id !== nodeId || typeof value.code !== 'string') return null
  if (expectedGeneration && value.run_generation !== expectedGeneration) return null
  if (historySeq != null && (value.historical_seq !== historySeq
      || value.historical_generation !== expectedGeneration)) return null
  return { code: value.code }
}

const field = (value, key) => isAdvisoryRecord(value) ? value[key] : undefined
const primitiveText = value => {
  if (typeof value === 'string') return value
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  if (typeof value === 'boolean') return String(value)
  return ''
}

export function boundedAdvisoryText(value, maximum, budget, singleLine = false) {
  const room = Math.min(Math.max(0, maximum), budget.remaining)
  if (!room) return ''
  // Work only over the prefix we can retain; regex-scanning a discarded megabyte is avoidable work.
  let clean = primitiveText(value).slice(0, room).replace(CONTROL_CHARS, '')
  if (singleLine) clean = clean.replace(SINGLE_LINE_SPACE, ' ')
  clean = clean.trim()
  budget.remaining = Math.max(0, budget.remaining - clean.length)
  return clean
}

function boundedList(value, budget) {
  // Some pre-structured reports persisted a list as one string. Keep that text as ONE item; treating
  // it as an iterable would render one <li> per character and can freeze the page.
  if (typeof value === 'string') {
    const legacy = boundedAdvisoryText(value, LIST_ITEM_CHARS, budget, true)
    return legacy ? [legacy] : []
  }
  if (!Array.isArray(value)) return []
  const length = Math.min(value.length, MAX_LIST_ITEMS)
  const out = []
  for (let index = 0; index < length && budget.remaining > 0; index++) {
    const clean = boundedAdvisoryText(value[index], LIST_ITEM_CHARS, budget, true)
    if (clean) out.push(clean)
  }
  return out
}

export function normalizeRunReport(value) {
  if (!isAdvisoryRecord(value)) return null
  const budget = { remaining: TOTAL_CHARS }
  const result = {
    headline: boundedAdvisoryText(field(value, 'headline'), HEADLINE_CHARS, budget, true),
    // `summary` is retained for old report events that predate verdict/champion_summary.
    summary: boundedAdvisoryText(field(value, 'summary'), PARAGRAPH_CHARS, budget),
    verdict: boundedAdvisoryText(field(value, 'verdict'), PARAGRAPH_CHARS, budget),
    champion_summary: boundedAdvisoryText(field(value, 'champion_summary'), PARAGRAPH_CHARS, budget),
  }
  // Trust-significant caveats get budget before ordinary narrative lists. Otherwise a valid, saturated
  // what_worked/learnings payload can erase the warning while its positive prose remains.
  result.caveats = boundedList(field(value, 'caveats'), budget)
  for (const key of REPORT_LIST_FIELDS) {
    if (key !== 'caveats') result[key] = boundedList(field(value, key), budget)
  }
  const atNode = field(value, 'at_node')
  result.at_node = Number.isSafeInteger(atNode) && atNode >= 0 ? atNode : null
  // Replay owns this publication metadata. Advisory prose exhausting its shared text budget must
  // never erase the authoritative trigger from the provenance strip or exports.
  result.trigger = boundedAdvisoryText(field(value, 'trigger'), TRIGGER_CHARS,
    { remaining: TRIGGER_CHARS }, true)
  const publishedSeq = field(value, 'published_seq')
  result.published_seq = Number.isSafeInteger(publishedSeq) && publishedSeq >= 0 ? publishedSeq : null
  // Review 2026-10-14 section 6: an authored GFM body, the metric/node REFERENCES whose values LoopLab fills
  // from the recorded nodes (`reportKeyMetricRows`), and the server-stamped publisher.
  result.body_markdown = boundedAdvisoryText(field(value, 'body_markdown'), REPORT_BODY_CHARS,
    { remaining: REPORT_BODY_CHARS })
  result.key_metrics = normalizeKeyMetrics(field(value, 'key_metrics'))
  const claimRefs = field(value, 'claim_refs')
  if (Array.isArray(claimRefs)) result.claim_refs = claimRefs.slice(0, 32)
    .filter(ref => typeof ref === 'string' && /^claim:sha256:[a-f0-9]{64}$/.test(ref))
  result.publisher = normalizePublisher(field(value, 'publisher'))
  const publishedAt = field(value, 'published_at')
  result.published_at = typeof publishedAt === 'number' && Number.isFinite(publishedAt)
    && publishedAt > 0 && publishedAt <= 253_402_300_799 ? publishedAt : null
  return result
}

// at_node is a bounded node-count watermark, not a full state-revision watermark. Equal counts prove
// node coverage only: confirmations, trust checks, resets, and other events may still have changed.
export function reportNarrativeCoverage(report, currentNodeCount) {
  const total = Number.isSafeInteger(currentNodeCount) && currentNodeCount >= 0
    ? currentNodeCount : null
  const atNode = report && Number.isSafeInteger(report.at_node) && report.at_node >= 0
    ? report.at_node : null
  const base = { status: report ? 'unknown' : 'absent', atNode, currentNodeCount: total, staleBy: null }
  if (!report || atNode == null || total == null) return base
  if (atNode < total) return { ...base, status: 'stale', staleBy: total - atNode }
  if (atNode > total) return { ...base, status: 'inconsistent' }
  // Equal counts prove only that every currently visible node was in scope. They do not prove
  // freshness for confirmations, trust checks, resets, or any other same-count event.
  return { ...base, status: 'node_count_matched' }
}

export function reportCoverageText(coverage) {
  if (!coverage || coverage.status === 'absent') return 'No agent narrative is published.'
  if (coverage.status === 'stale') {
    // One sentence per English number form: a glued `s` capture leaks into the Russian copy.
    return uiPlural(coverage.staleBy, 'Covers {0} of {1} nodes · stale by {2} node.',
      'Covers {0} of {1} nodes · stale by {2} nodes.', [coverage.atNode, coverage.currentNodeCount, coverage.staleBy])
  }
  if (coverage.status === 'inconsistent') {
    return uiPlural(coverage.atNode, 'Claims {0} nodes, but this view has {1} · inconsistent provenance.', 'Claims {0} nodes, but this view has {1} · inconsistent provenance.', [coverage.atNode, coverage.currentNodeCount])
  }
  if (coverage.status === 'node_count_matched') {
    return `Covers ${coverage.atNode} of ${coverage.currentNodeCount} nodes · node coverage complete, not full state freshness.`
  }
  return coverage.currentNodeCount == null
    ? 'Node coverage unknown.'
    : `Node coverage unknown for ${coverage.currentNodeCount} current nodes.`
}

export const REPORT_BODY_CHARS = 24_000
const PUBLISHER_KINDS = ['external_agent', 'looplab_model', 'operator']

function normalizeKeyMetrics(value) {
  if (!isAdvisoryRecord(value)) return null
  const metrics = (Array.isArray(value.metrics) ? value.metrics : []).slice(0, 12)
    .filter(m => isAdvisoryRecord(m) && typeof m.key === 'string' && m.key)
    .map(m => ({ key: m.key.slice(0, 200), label: typeof m.label === 'string' ? m.label.slice(0, 120) : '',
      ...Object.fromEntries(['test_id', 'cohort', 'policy'].filter(k => typeof m[k] === 'string' && m[k]).map(k => [k, m[k].slice(0, 200)])),
      ...(['primary', 'secondary', 'transport'].includes(m.role) ? { role: m.role } : {}) }))
  const nodes = (Array.isArray(value.nodes) ? value.nodes : []).slice(0, 24)
    .filter(n => isAdvisoryRecord(n) && Number.isSafeInteger(n.node_id) && n.node_id >= 0)
    .map(n => ({ node_id: n.node_id, label: typeof n.label === 'string' ? n.label.slice(0, 120) : '',
      ...(Number.isSafeInteger(n.node_generation) && n.node_generation >= 0 ? { node_generation: n.node_generation } : {}) }))
  const baseline = Number.isSafeInteger(value.baseline_node_id) && value.baseline_node_id >= 0
    ? value.baseline_node_id : null
  return metrics.length || nodes.length ? { metrics, nodes, baseline_node_id: baseline } : null
}

function normalizePublisher(value) {
  if (!isAdvisoryRecord(value)) return null
  const kind = PUBLISHER_KINDS.includes(value.kind) ? value.kind : 'unknown'
  const claim = typeof value.author_claim === 'string' ? value.author_claim.slice(0, 120) : ''
  return { kind, author_claim: claim }
}

// Who wrote the narrative: the server-stamped publisher, else the trigger ('external' is the agent).
export function reportAuthor(report) {
  if (!report) return null
  const kind = report.publisher?.kind && report.publisher.kind !== 'unknown' ? report.publisher.kind
    : report.trigger === 'external' ? 'external_agent' : 'looplab_model'
  return { kind, claim: report.publisher?.author_claim || '' }
}

// The key-metric table's rows: every referenced node (or the champion when none is named) × every
// referenced metric, VALUES READ FROM THE RECORDED NODES — never from the author's prose. A key the
// node did not record is `null` ("not measured"), never 0; a node the run does not hold is flagged.
export function reportKeyMetricRows(keyMetrics, nodes, championId = null) {
  if (!keyMetrics || !keyMetrics.metrics.length) return null
  const byId = nodes || {}
  const refs = keyMetrics.nodes.length ? keyMetrics.nodes
    : (championId != null ? [{ node_id: championId, label: '' }] : [])
  const valueOf = (node, key) => {
    if (!node) return null
    const extra = node.extra_metrics?.[key]
    if (typeof extra === 'number' && Number.isFinite(extra)) return extra
    if (key === 'metric') {
      const m = node.confirmed_mean ?? node.metric
      return typeof m === 'number' && Number.isFinite(m) ? m : null
    }
    return null
  }
  const baselineRef = refs.find(ref => ref.node_id === keyMetrics.baseline_node_id)
  const baselineNode = keyMetrics.baseline_node_id != null ? byId[keyMetrics.baseline_node_id] : null
  const baseline = baselineRef?.node_generation != null && baselineNode?.attempt !== baselineRef.node_generation ? null : baselineNode
  return refs.map(ref => {
    const node = byId[ref.node_id]
    const attemptMismatch = ref.node_generation != null && node?.attempt !== ref.node_generation
    return {
      node_id: ref.node_id, label: ref.label, missing: !node, attemptMismatch,
      baseline: ref.node_id === keyMetrics.baseline_node_id,
      values: keyMetrics.metrics.map(m => {
        const value = attemptMismatch ? null : valueOf(node, m.key)
        const base = baseline && ref.node_id !== keyMetrics.baseline_node_id ? valueOf(baseline, m.key) : null
        return { key: m.key, value, delta: value != null && base != null ? value - base : null }
      }),
    }
  })
}
