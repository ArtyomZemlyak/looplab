"""Single-file dashboard with no build-time or browser dependencies."""

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LoopLab</title>
<style>
:root { color-scheme: light; --ink:#17243a; --muted:#4b5c72; --line:#dbe4ed; --paper:#f3f6fa;
  --white:#fff; --accent:#2056a9; --nav:#112039; font-family:system-ui,sans-serif; }
* { box-sizing:border-box; }
[hidden] { display:none !important; }
body { margin:0; color:var(--ink); background:var(--paper); }
header { background:var(--nav); color:#f9fbff; }
.header-inner, main { max-width:1370px; margin:auto; padding:0 clamp(16px,4vw,48px); }
.header-inner { min-height:68px; display:flex; align-items:center; gap:clamp(18px,4vw,56px); flex-wrap:wrap; }
.brand { font-size:22px; font-weight:740; letter-spacing:-.04em; }
nav { display:flex; gap:6px; flex-wrap:wrap; }
nav a { color:#d5e0f0; text-decoration:none; padding:12px 10px; border-bottom:3px solid transparent; }
nav a[aria-current="page"] { color:white; border-color:#70aaff; }
main { padding-top:30px; padding-bottom:60px; }
h1 { margin:0 0 18px; font-size:clamp(26px,4vw,38px); letter-spacing:-.043em; }
h2 { font-size:19px; margin:0 0 14px; } h3 { font-size:15px; margin:0 0 8px; }
p { line-height:1.55; }
button, select, input { font:inherit; }
button, input, select {
  min-height:38px; border:1px solid #adbed1; border-radius:6px; color:var(--ink); background:white; padding:6px 10px;
}
button { cursor:pointer; font-weight:600; }
button:hover { background:#e9f1fb; }
:focus-visible { outline:3px solid #2862bb; outline-offset:3px; }
.primary { color:white; background:var(--accent); border-color:var(--accent); }
.primary:hover { background:#184685; }
.controls { display:flex; gap:12px; align-items:end; flex-wrap:wrap; margin-bottom:16px; }
label { display:inline-flex; flex-direction:column; gap:5px; font-size:14px; }
label.check { flex-direction:row; align-items:center; gap:8px; }
input[type=checkbox] { width:17px; min-height:17px; }
.status { color:var(--muted); min-height:22px; margin:0 0 12px; }
.status.error { color:#962b31; }
.panel { background:var(--white); border:1px solid var(--line); border-radius:12px; padding:18px; margin:0 0 15px; }
.tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(156px,1fr)); gap:12px; margin:0 0 16px; }
.tile { margin:0; min-height:94px; }
.tile small, .muted, .empty, .metric-label { color:var(--muted); }
.tile strong { display:block; font-size:24px; margin-top:5px; overflow-wrap:anywhere; }
.meter-details { margin:0 0 20px; }
.shelf-row {
  display:flex; align-items:center; flex-wrap:wrap; gap:10px 24px; padding:12px 0; border-top:1px solid var(--line);
}
.shelf-row > div { flex:1 1 270px; }
.shelf-row p { margin:5px 0 0; }
.band { display:flex; gap:12px; flex-wrap:wrap; border-top:1px solid var(--line); padding:12px 0; }
.depth { flex:0 0 62px; padding-top:10px; color:var(--muted); font-size:13px; }
.group { padding:10px; border:1px solid var(--line); border-radius:8px; max-width:100%; overflow-wrap:anywhere; }
.group summary { font-weight:600; cursor:pointer; }
.members { display:grid; grid-template-columns:repeat(var(--columns),minmax(114px,1fr)); gap:8px; margin-top:10px; }
.attempt {
  display:flex; flex-direction:column; gap:6px; border:1px solid var(--line); border-radius:7px;
  padding:8px; min-width:0;
}
.attempt button { text-align:left; overflow-wrap:anywhere; padding:4px 6px; }
.badge {
  display:inline-block; background:#eaf1fa; color:#274b76; border-radius:5px; padding:3px 6px;
  font-size:11px; margin:2px; overflow-wrap:anywhere;
}
.links button { min-height:26px; font-size:11px; margin:2px; }
.krow { border-top:1px solid var(--line); padding:10px 0; }
.krow p { margin:6px 0; }
.preview { border-top:1px solid var(--line); padding:12px 0; overflow-wrap:anywhere; }
pre { white-space:pre-wrap; overflow-wrap:anywhere; font-size:13px; }
table { border-collapse:collapse; width:100%; font-size:14px; }
th, td { padding:7px; border-bottom:1px solid var(--line); text-align:left; overflow-wrap:anywhere; }
.table-wrap { overflow:auto; }
.lineage-view { overflow:auto; max-height:72vh; border:1px solid var(--line); border-radius:8px; }
.lineage-view svg { display:block; background:#fbfdff; }
.lineage-view text { fill:var(--ink); font-family:system-ui,sans-serif; font-size:12px; }
.lineage-view g[tabindex] { cursor:pointer; }
.lineage-view g[tabindex]:focus rect { stroke:var(--accent); stroke-width:3; }
.knowledge-tabs { display:flex; flex-wrap:wrap; gap:7px; margin:0 0 16px; }
.knowledge-tabs button[aria-pressed=true] { color:white; background:var(--accent); }
dialog {
  width:min(660px,100%); max-width:100%; max-height:100dvh; height:100dvh;
  margin:0 0 0 auto; border:0; border-left:1px solid var(--line); padding:22px;
}
dialog::backdrop { background:#0b193188; }
dialog form { display:flex; justify-content:space-between; align-items:center; margin-bottom:22px; }
dialog h2 { margin:0; }
@media (max-width:620px) {
  .header-inner { padding-top:10px; gap:5px; } nav { width:100%; } nav a { font-size:14px; }
  .members { grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); } .depth { flex-basis:100%; }
  .group { width:100%; }
}
</style>
</head>
<body>
<header><div class="header-inner"><span class="brand">LoopLab</span>
<nav aria-label="Dashboard">
<a href="/overview">Overview / Graph / Attempt</a>
<a href="/pipeline">Pipeline</a>
<a href="/approvals">Approvals &amp; Knowledge</a>
</nav></div></header>
<main>
<h1 id="title"></h1>
<form class="controls" id="connect">
<label>Credential role<select id="role"><option>Owner</option><option>Worker</option></select></label>
<label>Access token<input id="token" type="password" autocomplete="off"></label>
<button class="primary" type="submit">Connect</button>
<button type="button" id="logout" hidden>Logout</button>
</form>
<div class="controls" id="filters" hidden>
<label>Study<select id="study"><option value="">All studies</option></select></label>
<label class="check" id="collapse-label">
  <input id="collapse" type="checkbox" checked> Auto-collapse settled groups
</label>
<button type="button" id="refresh">Refresh</button>
</div>
<p class="status" id="status" role="status"></p>
<small id="freshness"></small>
<div id="screen"></div>
</main>
<dialog id="attempt-drawer"><form method="dialog"><h2>Attempt evidence</h2><button>Close</button></form>
<div id="attempt-evidence"></div></dialog>
<dialog id="approval-drawer"><form method="dialog"><h2>Review approval</h2><button>Close</button></form>
<div id="approval-evidence"></div></dialog>
<script>
'use strict';
const byId = id => document.getElementById(id);
const sections = {'/overview':'Overview / Graph / Attempt','/pipeline':'Pipeline','/approvals':'Approvals & Knowledge'};
let path = location.pathname in sections ? location.pathname : '/overview';
let auth, selected = '', knowledgeKind = 'Problem', domain = '', knowledgeAfter = 0, renderId = 0;
let lastPainting = '', detailId = 0, knowledgeScope = '', knowledgeSearch = '', provenOnly = false;
let affectedBy = '', defectStage = '', validOnlyLeaderboard = false;
const AUTH_STORE_KEY = 'looplab.ui.auth.v1';
const openGroups = new Map();
const screen = byId('screen');
const node = (tag, text, cls) => {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (cls) item.className = cls;
  return item;
};
const button = (label, action) => {
  const item = node('button', label); item.type = 'button'; item.onclick = action; return item;
};
const panel = title => {
  const item = node('section', undefined, 'panel'); item.append(node('h2', title)); return item;
};
function fmtDuration(sec) {
  if (sec == null || !Number.isFinite(Number(sec))) return '—';
  const s = Math.max(0, Math.floor(Number(sec)));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return [h, m, r].map(v => String(v).padStart(2, '0')).join(':');
}
function fmtBytes(bytes) {
  if (bytes == null || !Number.isFinite(Number(bytes))) return '—';
  const b = Number(bytes);
  if (b >= 1073741824) return (b / 1073741824).toFixed(2) + ' GiB';
  if (b >= 1048576) return (b / 1048576).toFixed(1) + ' MiB';
  return b + ' B';
}
function formatTelemetry(telemetry) {
  if (!telemetry || typeof telemetry !== 'object') return telemetry;
  const out = {};
  for (const [sid, info] of Object.entries(telemetry)) {
    if (!info || typeof info !== 'object') { out[sid] = info; continue; }
    out[sid] = {
      ...info,
      memory_human: fmtBytes(info.rss_bytes),
      elapsed_human: fmtDuration(info.elapsed_s),
    };
  }
  return out;
}
function saveSessionAuth(role, token) {
  try { window.sessionStorage.setItem(AUTH_STORE_KEY, JSON.stringify({role, token})); } catch (_) {}
}
function clearSessionAuth() {
  try { window.sessionStorage.removeItem(AUTH_STORE_KEY); } catch (_) {}
}
function message(text, error = false) {
  const item = byId('status'); item.textContent = text; item.classList.toggle('error', error);
}
async function api(url, method='GET', value) {
  const response = await fetch(url, {method, headers:{...auth, 'Content-Type':'application/json'},
    signal:method === 'GET' ? AbortSignal.timeout(30000) : undefined,
    body:value === undefined ? undefined : JSON.stringify(value)});
  if (response.status === 401) {
    clearSessionAuth();
    byId('logout').hidden = true;
  }
  const data = await response.json();
  if (!response.ok) throw Error(data.error?.message || data.message || 'Request could not be completed.');
  return data;
}
function studyQuery() {
  const params = new URLSearchParams();
  if (selected) params.set('study_id', selected);
  return params;
}
function updateStudies(studies) {
  const control = byId('study');
  if (selected) return;
  control.replaceChildren(new Option('All studies', ''),
    ...studies.map(row => new Option(row.study_id + ' · ' + row.domain_id, row.study_id)));
  control.value = selected;
}
function paintBadges(badges) {
  const group = node('div');
  for (const [label, value] of Object.entries(badges)) {
    const badge = node('span', value, 'badge'); badge.title = label; group.append(badge);
  }
  return group;
}
function dagTable(stageViews, stages) {
  const rows = stageViews && stageViews.length ? stageViews : (stages || []).map(s => ({
    stage_id: s.stage_id, role: s.role, state: s.state, needs: s.spec?.needs || [],
    level: 0, duration_s: null, resource_summary: '—', exit_code: s.exit_code, error: null,
  }));
  const wrap = node('div', undefined, 'table-wrap');
  wrap.dataset.dagTable = '';
  const table = node('table'), head = table.createTHead().insertRow();
  for (const label of ['Level', 'Stage', 'Role', 'Needs', 'Resources', 'State', 'Time']) {
    const th = node('th', label); th.scope = 'col'; head.append(th);
  }
  const tbody = table.createTBody();
  for (const row of rows) {
    const tr = tbody.insertRow();
    tr.insertCell().textContent = 'L' + (row.level ?? 0);
    tr.insertCell().textContent = row.stage_id;
    tr.insertCell().textContent = row.role || '—';
    tr.insertCell().textContent = (row.needs || []).join(', ') || '—';
    tr.insertCell().textContent = row.resource_summary || '—';
    const stateLabel = row.display_state || row.state;
    const stateText = [stateLabel, row.exit_code == null ? '' : 'rc=' + row.exit_code, row.error ? 'ERR' : '']
      .filter(Boolean).join(' · ');
    const stateCell = tr.insertCell();
    stateCell.textContent = stateText;
    if (row.error) stateCell.title = row.error;
    tr.insertCell().textContent = fmtDuration(row.duration_s);
  }
  wrap.append(table);
  return wrap;
}
function renderLogsBody(section, logs) {
  const prevScroll = Array.from(section.querySelectorAll('pre')).map(p => p.scrollTop);
  const summary = section.querySelector('summary');
  section.replaceChildren(summary);
  if (logs && logs.length) {
    logs.forEach((log, idx) => {
      const label = [log.stage_id, log.name || log.stream, log.truncated ? 'tail' : null]
        .filter(Boolean).join(' · ');
      const pre = node('pre', log.text ?? JSON.stringify(log));
      section.append(node('h3', label || 'Output'), pre);
      if (prevScroll[idx] != null) pre.scrollTop = prevScroll[idx];
    });
  } else {
    section.append(node('pre', 'No evidence available.'));
  }
}
let activeDetail, detailBusy = false, refreshBusy = false;
async function detail(id, polling = false) {
  activeDetail = id; detailBusy = true;
  const drawer = byId('attempt-drawer'), body = byId('attempt-evidence'), requestId = ++detailId;
  if (!polling) body.replaceChildren(node('p', 'Loading attempt…'));
  if (!polling && !drawer.open) drawer.showModal();
  try {
    const data = await api('/api/attempts/' + encodeURIComponent(id));
    if (requestId !== detailId || !drawer.open) return;
    const formattedTelemetry = formatTelemetry(data.telemetry);
    if (polling && body.querySelectorAll('details').length) {
      const oldTable = body.querySelector('[data-dag-table]');
      if (oldTable) oldTable.replaceWith(dagTable(data.stage_views, data.stages));
      const sections = body.querySelectorAll('details');
      [data.attempt.progress, formattedTelemetry, data.attempt.metrics, data.stages].forEach((value, i) => {
        const pre = sections[i]?.querySelector('pre');
        const present = value != null && (typeof value !== 'object' || Object.keys(value).length > 0);
        if (pre) pre.textContent = present ? JSON.stringify(value, null, 2) : 'No evidence available.';
      });
      const logsSection = Array.from(sections).find(s => s.dataset.section === 'Logs');
      if (logsSection) renderLogsBody(logsSection, data.logs);
      return;
    }
    body.replaceChildren(node('h3', id), paintBadges(data.badges), dagTable(data.stage_views, data.stages));
    for (const [title, value] of Object.entries({
        'Progress':data.attempt.progress, 'Telemetry':formattedTelemetry,
        'Metrics':data.attempt.metrics, 'Stages':data.stages,
        'Plan & runtime':{eval_contract_id:data.experiment?.eval_contract?.eval_contract_id,
          plan:data.attempt.plan, launch_overrides:data.attempt.launch_overrides,
          runtime_gate:data.attempt.runtime_gate, git_provenance:data.attempt.git_provenance},
        'Artifacts':data.attempt.artifact_refs,
        'Diff':data.diff, 'Logs':data.logs, 'Parquet cohorts':data.cohorts})) {
      const section = node('details');
      section.dataset.section = title;
      section.append(node('summary', title));
      const present = value != null && (typeof value !== 'object' || Object.keys(value).length > 0);
      if (title === 'Logs') {
        renderLogsBody(section, present ? value : []);
      } else if (present && title === 'Parquet cohorts') {
        section.append(cohortTable(value));
      } else if (present && title === 'Diff' && value.patch != null) {
        const {patch, ...summary} = value;
        section.append(node('pre', JSON.stringify(summary, null, 2)), node('pre', patch));
      } else {
        section.append(node('pre', present ? JSON.stringify(value, null, 2) : 'No evidence available.'));
      }
      body.append(section);
    }
  } catch (error) { if (requestId === detailId) body.replaceChildren(node('p', error.message)); }
  finally { if (requestId === detailId) detailBusy = false; }
}
function cohortTable(rows) {
  const keys = {cohort:'Cohort', metric:'Metric', rows:'Rows', eligible_rows:'Eligible', weight:'Weight',
    mean:'Weighted mean', baseline_mean:'Baseline mean'};
  const wrapper = node('div', undefined, 'table-wrap'), table = node('table'), head = table.createTHead().insertRow();
  for (const label of Object.values(keys)) {
    const cell = node('th', label); cell.scope = 'col'; head.append(cell);
  }
  const body = table.createTBody();
  for (const cohort of rows) {
    const row = body.insertRow();
    for (const key of Object.keys(keys)) {
      const value = cohort[key];
      row.insertCell().textContent = typeof value === 'number' ? value.toLocaleString(undefined,
        {maximumSignificantDigits:6}) : value ?? '—';
    }
  }
  wrapper.append(table);
  return wrapper;
}
function graph(data) {
  const section = panel('Experiment graph');
  const plans = Object.values(data.strategy_summaries || (data.strategy_summary ? {0:data.strategy_summary} : {}));
  for (const plan of plans) section.append(planSummary(plan));
  if (!data.bands.length) section.append(node('p', 'No attempts in this view.', 'empty'));
  const predecessors = new Map();
  for (const edge of data.edges) {
    if (!predecessors.has(edge.to)) predecessors.set(edge.to, []);
    predecessors.get(edge.to).push(edge.from);
  }
  for (const band of data.bands) {
    const row = node('div', undefined, 'band');
    row.append(node('span', 'Band ' + (band.depth + 1), 'depth'));
    for (const group of band.groups) {
      const details = node('details', undefined, 'group');
      details.append(node('summary', group.label + ' · ' + group.attempts.length));
      details.open = openGroups.get(group.id) ?? !group.collapsed;
      let painted = false;
      function paintMembers() {
        if (!details.open || painted) return;
        painted = true;
        const members = node('div', undefined, 'members');
        members.style.setProperty('--columns', Math.min(group.attempts.length, group.columns));
        for (const attempt of group.attempts) {
          const card = node('article', undefined, 'attempt');
          const title = (attempt.is_anchor ? '⚓ ANCHOR · ' : '') + attempt.id;
          card.append(button(title, () => detail(attempt.id)),
            node('small', attempt.arm + ' · ' + attempt.study_id, 'muted'), paintBadges(attempt.badges));
          if (attempt.progress && (attempt.progress.step != null || attempt.progress.loss != null)) {
            const p = attempt.progress;
            const stepTxt = p.step != null && p.total_steps != null
              ? 'step ' + p.step + '/' + p.total_steps : (p.step != null ? 'step ' + p.step : '');
            const lossTxt = p.loss != null ? 'loss ' + Number(p.loss).toFixed(4) : '';
            const etaTxt = p.eta_s != null ? 'ETA ' + fmtDuration(p.eta_s) : '';
            card.append(node('small', [attempt.active_stage, stepTxt, lossTxt, etaTxt].filter(Boolean).join(' · ')));
          }
          if (attempt.plan?.action || attempt.git_head_sha || attempt.eval_contract_id ||
              Object.keys(attempt.launch_overrides || {}).length) {
            const overrides = Object.keys(attempt.launch_overrides || {}).length
              ? JSON.stringify(attempt.launch_overrides) : '';
            card.append(node('small', [attempt.eval_contract_id, attempt.plan_status,
              'Priority ' + (attempt.plan?.priority || 0),
              attempt.plan?.reason, String(attempt.git_head_sha || '').slice(0, 12),
              attempt.runtime_gate?.status, overrides].filter(Boolean).join(' · ')));
          }
          const ids = predecessors.get(attempt.id) || [];
          if (ids.length) {
            const links = node('div', 'Parents ', 'links');
            links.append(...ids.map(id => button(id, () => detail(id)))); card.append(links);
          }
          members.append(card);
        }
        details.append(members);
      }
      paintMembers();
      details.querySelector('summary').addEventListener('click', () => {
        openGroups.set(group.id, !details.open);
      });
      details.addEventListener('toggle', paintMembers);
      row.append(details);
    }
    section.append(row);
  }
  return section;
}
function leaderboardPanel(rows) {
  const section = panel('Anchor & Contract Leaderboard');
  const filterWrap = node('div', undefined, 'controls');
  const cb = node('input'), lbl = node('label', undefined, 'check');
  cb.type = 'checkbox'; cb.checked = validOnlyLeaderboard;
  cb.onchange = () => { validOnlyLeaderboard = cb.checked; lastPainting = ''; refresh(); };
  lbl.append(cb, node('span', 'VALID_OBSERVED / VALID_PROTECTED only'));
  filterWrap.append(lbl);
  section.append(filterWrap);
  const filtered = (rows || []).filter(r => !validOnlyLeaderboard ||
    r.measurement_validity === 'VALID_OBSERVED' || r.measurement_validity === 'VALID_PROTECTED');
  if (!filtered.length) {
    section.append(node('p', 'No evaluated rows yet.', 'empty'));
    return section;
  }
  const wrap = node('div', undefined, 'table-wrap'), table = node('table');
  const head = table.createTHead().insertRow();
  for (const label of ['Attempt', 'Arm', 'Contract', 'Endpoint', 'Value', 'Δ vs ctrl', 'Validity', 'Verdict']) {
    const th = node('th', label); th.scope = 'col'; head.append(th);
  }
  const tbody = table.createTBody();
  for (const row of filtered) {
    const tr = tbody.insertRow();
    const idCell = tr.insertCell();
    idCell.append(button((row.is_anchor ? '⚓ ' : '') + row.attempt_id, () => detail(row.attempt_id)));
    tr.insertCell().textContent = row.arm || '—';
    tr.insertCell().textContent = row.eval_contract_id || '—';
    tr.insertCell().textContent = row.endpoint || '—';
    tr.insertCell().textContent = row.value == null ? '—' : String(row.value);
    tr.insertCell().textContent = row.delta_vs_ctrl == null ? '—' : (row.delta_vs_ctrl >= 0 ? '+' : '') + row.delta_vs_ctrl;
    tr.insertCell().textContent = row.measurement_validity || '—';
    tr.insertCell().textContent = row.scientific_assessment || '—';
  }
  wrap.append(table);
  section.append(wrap);
  return section;
}
function gpuTelemetryPanel(tel) {
  if (!tel || tel.status === 'NO_GPU' || !Array.isArray(tel.devices) || !tel.devices.length) return null;
  const section = panel('Accelerators (' + (tel.status || 'LIVE') + ')');
  const wrap = node('div', undefined, 'table-wrap'), table = node('table');
  const head = table.createTHead().insertRow();
  for (const label of ['Device', 'Model', 'State', 'SM Util', 'VRAM', 'Temp / Power', 'Assigned Run']) {
    const th = node('th', label); th.scope = 'col'; head.append(th);
  }
  const tbody = table.createTBody();
  for (const dev of tel.devices) {
    const tr = tbody.insertRow();
    tr.insertCell().textContent = dev.id ?? ('gpu:' + (dev.index ?? '?'));
    tr.insertCell().textContent = dev.name || dev.model || '—';
    tr.insertCell().textContent = dev.occupancy || dev.state || (dev.occupied ? 'OCCUPIED' : (dev.reserved ? 'RESERVED' : 'IDLE'));
    const util = dev.sm_util_pct ?? dev.util_gpu_pct ?? dev.utilization_gpu_pct ?? dev.utilization_pct ?? dev.sm_pct;
    tr.insertCell().textContent = util == null ? '—' : util + '%';
    const usedMib = dev.vram_used_mib ?? dev.mem_used_mib ?? dev.memory_used_mib;
    const totMib = dev.vram_total_mib ?? dev.mem_total_mib ?? dev.memory_total_mib ?? dev.memory_mib;
    tr.insertCell().textContent = (usedMib != null && totMib != null)
      ? (usedMib / 1024).toFixed(1) + ' / ' + (totMib / 1024).toFixed(1) + ' GiB'
      : (totMib != null ? (totMib / 1024).toFixed(1) + ' GiB' : '—');
    const temp = dev.temperature_c != null ? dev.temperature_c + '°C' : '';
    const pwr = dev.power_w != null ? Math.round(dev.power_w) + 'W' : '';
    tr.insertCell().textContent = [temp, pwr].filter(Boolean).join(' · ') || '—';
    const asg = dev.assigned;
    const asgCell = tr.insertCell();
    if (asg && asg.attempt_id) {
      asgCell.append(button(asg.arm + ' · ' + asg.stage_id, () => detail(asg.attempt_id)));
    } else {
      asgCell.textContent = '—';
    }
  }
  wrap.append(table);
  section.append(wrap);
  return section;
}
function activeRunsPanel(runs) {
  if (!Array.isArray(runs) || !runs.length) return null;
  const section = panel('Active Runs (' + runs.length + ')');
  const wrap = node('div', undefined, 'table-wrap'), table = node('table');
  const head = table.createTHead().insertRow();
  for (const label of ['Arm', 'Stage', 'State', 'Progress', 'Loss', 'Rate', 'ETA', 'Log Age', 'Resources']) {
    const th = node('th', label); th.scope = 'col'; head.append(th);
  }
  const tbody = table.createTBody();
  for (const r of runs) {
    const tr = tbody.insertRow();
    const armCell = tr.insertCell();
    armCell.append(button(r.arm || r.attempt_id, () => detail(r.attempt_id)));
    tr.insertCell().textContent = r.stage_id + ' (' + r.role + ')';
    tr.insertCell().textContent = r.state || '—';
    if (r.step != null && r.total_steps != null && r.total_steps > 0) {
      const pct = ((100 * Number(r.step)) / Number(r.total_steps)).toFixed(1);
      tr.insertCell().textContent = r.step + ' / ' + r.total_steps + ' (' + pct + '%)';
    } else {
      tr.insertCell().textContent = r.step != null ? String(r.step) : '—';
    }
    tr.insertCell().textContent = r.loss == null ? '—' : Number(r.loss).toFixed(4);
    tr.insertCell().textContent = r.sec_per_step == null ? '—' : Number(r.sec_per_step).toFixed(3) + ' s/step';
    tr.insertCell().textContent = fmtDuration(r.eta_s);
    const ageTxt = r.last_log_age_s == null ? '—' : r.last_log_age_s + 's' + (r.last_log_age_s > 120 ? ' (STALE)' : '');
    tr.insertCell().textContent = ageTxt;
    tr.insertCell().textContent = r.resource_summary || '—';
  }
  wrap.append(table);
  section.append(wrap);
  return section;
}
function comparisonMatrixPanel(matrix) {
  if (!matrix || !Array.isArray(matrix.rows) || !matrix.rows.length || !Array.isArray(matrix.metrics) || !matrix.metrics.length) {
    return null;
  }
  const metricNames = matrix.metrics.slice(0, 12);
  const hasAnchor = Boolean(matrix.anchor);
  const section = panel('Branch Comparison Matrix');
  const wrap = node('div', undefined, 'table-wrap'), table = node('table');
  const head = table.createTHead().insertRow();
  const cols = ['Arm', 'State', 'Validity', 'Verdict'];
  for (const mk of metricNames) {
    cols.push(mk);
    if (hasAnchor) cols.push('Δ ' + mk);
  }
  for (const label of cols) {
    const th = node('th', label); th.scope = 'col'; head.append(th);
  }
  const tbody = table.createTBody();
  for (const row of matrix.rows) {
    const tr = tbody.insertRow();
    const idCell = tr.insertCell();
    idCell.append(button((row.is_anchor ? '⚓ ' : '') + (row.arm_name || row.attempt_id), () => detail(row.attempt_id)));
    tr.insertCell().textContent = row.state || '—';
    tr.insertCell().textContent = row.measurement_validity || '—';
    tr.insertCell().textContent = row.scientific_assessment || '—';
    const cells = row.metrics || {};
    for (const mk of metricNames) {
      const entry = cells[mk] || {};
      const val = entry.value;
      tr.insertCell().textContent = val == null ? '—' : (typeof val === 'number' ? Number(val.toPrecision(5)).toString() : String(val));
      if (hasAnchor) {
        const d = entry.delta_vs_anchor;
        tr.insertCell().textContent = d == null ? '—' : ((d >= 0 ? '+' : '') + Number(d.toPrecision(4)).toString());
      }
    }
  }
  wrap.append(table);
  section.append(wrap);
  return section;
}
function overview(data, gpuTelemetry) {
  updateStudies(data.studies);
  const meter = data.meter, tiles = node('div', undefined, 'tiles');
  const budget = (spent, cap) => spent == null ? '—' : cap == null ? spent : spent + ' / ' + cap;
  const metrics = {'Study':meter.study, 'State':meter.state, 'Attempts':meter.science?.attempts,
    'Best metric':meter.science?.best?.metric, 'Delta vs control':meter.science?.best?.delta_vs_ctrl,
    'Active slots':meter.resources?.active_slots,
    'Cluster active slots':data.cluster_active_slots,
    'Reserved device hours':meter.resources?.gpu_h_reserved,
    'Observed devices':meter.resources?.observed_accelerators,
    'Step':budget(meter.resources?.step, meter.resources?.total_steps),
    'Device hours':budget(meter.resources?.gpu_h_spent, meter.resources?.gpu_h_cap),
    'Spend (USD)':budget(meter.resources?.usd_spent, meter.resources?.usd_cap),
    'Alpha remaining':meter.science?.alpha_remaining, 'Active Kill-List':meter.guards?.kill_list_active,
    'Resumable attempts':meter.resumable_count};
  for (const [label, value] of Object.entries(metrics)) {
    const card = node('div', undefined, 'tile panel');
    card.append(node('small', label), node('strong', value ?? '—')); tiles.append(card);
  }
  const compact = node('details', undefined, 'meter-details');
  compact.append(node('summary', 'Scientific & resource meter'), node('pre', JSON.stringify(meter, null, 2)));
  const nodes = [tiles];
  const gpuNode = gpuTelemetryPanel(gpuTelemetry);
  if (gpuNode) nodes.push(gpuNode);
  const activeNode = activeRunsPanel(data.active_runs);
  if (activeNode) nodes.push(activeNode);
  nodes.push(compact);
  if (data.leaderboard && data.leaderboard.length) nodes.push(leaderboardPanel(data.leaderboard));
  const matrixNode = comparisonMatrixPanel(data.comparison_matrix);
  if (matrixNode) nodes.push(matrixNode);
  nodes.push(graph(data.graph));
  screen.replaceChildren(...nodes);
}
function pipeline(data) {
  screen.replaceChildren();
  for (const shelf of data.shelves) {
    const group = panel(shelf.name);
    if (!shelf.blades.length) group.append(node('p', 'No configured blades.', 'empty'));
    for (const blade of shelf.blades) {
      const row = node('div', undefined, 'shelf-row'), text = node('div');
      const on = blade.on || {};
      const triggers = [...(on.events || []), ...['cron', 'every_s', 'every_nodes']
        .filter(key => on[key] != null).map(key => key.replaceAll('_', ' ') + ' ' + on[key])];
      if (on.manual) triggers.push('manual');
      const blocks = blade.blocks?.join(', ') || 'No blocked transitions';
      const origin = blade.origin?.ref ? ' · ' + blade.origin.ref : '';
      text.append(node('h3', blade['id@version'] || blade.id + '@' + blade.version),
        node('p', blocks + origin, 'muted'));
      if (triggers.length) text.append(node('p', 'Runs on ' + triggers.join(', '), 'muted'));
      const util = blade.telemetry_30d || {};
      text.append(node('p', 'Last 30 days · ' + ['caught', 'false_alarms', 'p95_ms', 'usd']
        .map(key => key.replaceAll('_', ' ') + ' ' + (util[key] ?? '—')).join(' · '), 'muted'));
      const mode = node('select');
      mode.setAttribute('aria-label', 'Enforcement for ' + blade.id);
      for (const option of ['off','async','advisory','blocking']) mode.add(new Option(option, option));
      if (!Array.from(mode.options).some(option => option.value === blade.enforcement)) {
        mode.add(new Option(blade.enforcement, blade.enforcement));
      }
      mode.value = blade.enforcement; mode.disabled = !data.can_configure;
      mode.onchange = async () => {
        mode.disabled = true;
        try {
          await api('/api/pipeline/' + encodeURIComponent(blade.id) + '/enforcement?' + studyQuery(),
            'POST', {enforcement:mode.value});
          await refresh();
        } catch (error) { mode.value = blade.enforcement; message(error.message, true); mode.disabled = false; }
      };
      row.append(text, mode); group.append(row);
    }
    screen.append(group);
  }
}
function previewLine(target, label, value) {
  const line = node('div', undefined, 'preview');
  line.append(node('h3', label), node('p', value)); target.append(line);
}
function approvalDrawer(rows, kernel) {
  const drawer = byId('approval-drawer'), body = byId('approval-evidence');
  body.replaceChildren();
  for (const row of rows) {
    if (kernel) {
      body.append(node('h3', row.obligation.kind),
        node('pre', JSON.stringify(row.obligation.envelope.context, null, 2)));
    } else {
      const draft = row.job.draft;
      previewLine(body, draft.preview.space + ' / ' + draft.preview.title,
        (draft.preview.page_id ? 'Page ID ' + draft.preview.page_id : 'New page') +
        ' · ' + (draft.base_version ? 'Base version ' + draft.base_version : 'No existing version') +
        ' · ' + draft.phase.replaceAll('_', ' ') + ' · SHA-256 ' + draft.content_ref.sha256);
    }
  }
  if (!kernel || kernel.enabled) {
    const controls = node('div', undefined, 'controls');
    for (const decision of ['approve', 'reject']) {
      const verb = decision === 'approve' ? 'Approve' : 'Reject';
      const confirm = button(verb + (rows.length === 1 ? ' selection' : ' ' + rows.length + ' pages'), async () => {
        for (const button of controls.children) button.disabled = true;
        try {
          for (const row of rows) {
            const id = kernel ? row.obligation.obligation_id : row.obligation_id;
            const data = {decision, preview_digest:kernel ? row.preview_digest : row.decision_digest};
            if (!kernel) data.publication = {
              action_id:row.job.key.action_id, revision:row.job.revision, preview_digest:row.preview_digest,
            };
            const response = await api('/api/approvals/' + encodeURIComponent(id) + '/decision', 'POST', data);
            const settled = (response.acknowledgement || response).response?.obligation;
            if (settled?.state !== (decision === 'approve' ? 'SATISFIED' : 'FAILED')) {
              throw Error(settled?.receipt?.reason || 'The decision is awaiting accepted evidence.');
            }
          }
          drawer.close();
          await refresh();
          message(decision === 'approve' ? 'Approval recorded.' : 'Rejection recorded.');
        } catch (error) {
          body.append(node('p', error.message, 'error'));
          for (const button of controls.children) button.disabled = false;
        }
      });
      if (decision === 'approve') confirm.className = 'primary';
      controls.append(confirm);
    }
    body.append(controls);
  }
  drawer.showModal();
}
function approvals(data) {
  const inbox = panel('Approval inbox');
  if (!data) inbox.append(node('p', 'Connect an owner credential to review approvals.', 'empty'));
  else {
    if (!data.obligations.length && !data.publications.length) {
      inbox.append(node('p', 'No pending approvals.', 'empty'));
    }
    const selectedRows = [];
    if (data.publications.length) {
      const review = button('Review selected pages', () => approvalDrawer([...selectedRows]));
      review.disabled = true;
      for (const row of data.publications) {
        const label = node('label', undefined, 'preview check'), check = node('input');
        check.type = 'checkbox';
        check.onchange = () => {
          if (check.checked) selectedRows.push(row);
          else selectedRows.splice(selectedRows.indexOf(row), 1);
          review.disabled = !selectedRows.length;
        };
        const target = row.job.draft.preview;
        const pageLabel = target.space + ' / ' + target.title + (target.page_id ? ' · ' + target.page_id : '');
        label.append(check, node('span', pageLabel));
        inbox.append(label);
      }
      inbox.append(review);
    }
    for (const row of data.obligations) {
      const item = node('div', undefined, 'preview');
      item.append(button('Review ' + row.obligation.kind,
        () => approvalDrawer([row], {enabled: data.can_acknowledge})));
      inbox.append(item);
    }
    if (data.delivery?.length) {
      const delivery = node('details');
      delivery.append(node('summary', 'Recent publication delivery'));
      for (const job of data.delivery) {
        const target = job.draft.preview;
        const id = job.receipt?.target?.remote_id || target.page_id;
        previewLine(delivery, target.space + ' / ' + target.title + (id ? ' · ' + id : ''),
          job.status + (job.reason ? ' · ' + job.reason : ''));
      }
      inbox.append(delivery);
    }
  }
  return inbox;
}
function planSummary(plan) {
  const gate = plan.runtime_gate || {};
  return node('p', [plan.study_id, 'rev ' + plan.protocol_rev, plan.mode,
    'Anchor ' + (plan.anchor_attempt_id || '—') + ' (' + plan.anchor_source + ')', plan.reason,
    'Runtime ' + (gate.git_head_sha || '—'), 'Fidelity ' + (gate.status || 'UNBOUND'),
    gate.attempt_id].filter(Boolean).join(' · '));
}
function lineageView(data) {
  const box = node('div', undefined, 'lineage-view');
  const svgNode = (tag, attrs = {}, text) => {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, String(value));
    if (text !== undefined) element.textContent = String(text);
    return element;
  };
  const svg = svgNode('svg', {width:data.width, height:data.height, role:'img',
    'aria-label':'Experiment dependencies and scientific decisions'});
  const defs = svgNode('defs');
  const marker = svgNode('marker', {id:'lineage-arrow', markerWidth:8, markerHeight:8,
    refX:7, refY:4, orient:'auto'});
  marker.append(svgNode('path', {d:'M0 0 L7 4 L0 8 Z', fill:'#62758a'}));
  defs.append(marker); svg.append(defs);
  for (const plan of Object.values(data.strategy_summaries || {})) {
    box.append(planSummary(plan));
    for (const card of plan.planned_cards) {
      box.append(node('p', [card.id, card.status, 'Priority ' + card.priority, card.reason].join(' · ')));
    }
    const history = node('details');
    history.append(node('summary', 'Plan revisions'));
    for (const change of plan.revisions) history.append(node('p', change.revision + ' · ' + change.reason));
    box.append(history);
  }
  const summary = data.strategy_summary;
  if (summary) {
    const status = [
      summary.mode, '⚓ ' + (summary.anchor_attempt_id || '—'),
      'Spokes ' + summary.fanout + '/' + summary.target_fanout,
      'Clean wins ' + summary.clean_wins_since_anchor + '/' + summary.min_clean_wins_to_stack,
      summary.ready_for_stack ? 'READY TO STACK' : ''
    ].filter(Boolean).join(' · ');
    svg.append(svgNode('text', {x:24, y:28}, status));
  }
  svg.append(svgNode('text', {x:24, y:56},
    'Solid dependency · Dashed comparison · Blue merge · Green clean GO · Amber review'));
  const records = new Map(data.nodes.map(row => [row.id, row]));
  for (const edge of data.edges) {
    const source = records.get(edge.from), target = records.get(edge.to);
    if (!source || !target) continue;
    const x = source.x + 240, y = source.y + 48, end = target.x, bottom = target.y + 48;
    const middle = (x + end) / 2;
    const line = svgNode('path', {
      d:`M${x} ${y} C${middle} ${y} ${middle} ${bottom} ${end} ${bottom}`,
      stroke:edge.type === 'stack' ? '#2056a9' : '#62758a',
      'stroke-width':edge.type === 'stack' ? 2 : 1.4,
      'stroke-dasharray':edge.type === 'compared_to' ? '5 4' : 'none',
      fill:'none', 'marker-end':'url(#lineage-arrow)'
    });
    line.append(svgNode('title', {}, edge.type)); svg.append(line);
  }
  for (const row of data.nodes) {
    const group = svgNode('g', {transform:`translate(${row.x} ${row.y})`});
    const fill = row.review ? '#fff1df' : row.ready_to_stack ? '#ddf5e5' :
      row.is_anchor ? '#dce9ff' : row.kind === 'artifact' ? '#edf7ef' : '#edf4ff';
    group.append(svgNode('rect', {width:240, height:96, rx:8, stroke:'#8ca7c5', fill}));
    group.append(svgNode('title', {}, [
      row.label, row.id, row.eval_contract_id, row.verdict, row.implementation_assessment, row.action,
      row.plan_status, row.plan?.reason, row.git_head_sha, row.fidelity,
      Object.keys(row.launch_overrides || {}).length ? JSON.stringify(row.launch_overrides) : ''
    ].filter(Boolean).join(' · ')));
    const delta = Number.isFinite(row.metric_delta) ? row.metric_delta.toPrecision(4) : '—';
    const hours = Number.isFinite(row.gpu_hours) ? row.gpu_hours.toFixed(2) : '—';
    const lines = [
      String(row.label || row.id).slice(0, 29),
      [row.is_anchor ? '⚓ ANCHOR' : row.role, row.verdict || row.kind].filter(Boolean).join(' · '),
      `${row.eval_contract_id || '—'} · Δ ${delta} · GPU h ${hours}`,
      row.plan_status === 'PARKED' || row.plan_status === 'SUPERSEDED' ? row.plan_status :
        row.review || (row.ready_to_stack ? 'READY TO STACK' : row.implementation_assessment) || ''
    ];
    lines.forEach((value, i) => group.append(svgNode('text', {x:9, y:18 + i * 19}, value)));
    if (row.kind === 'attempt') {
      group.setAttribute('tabindex', '0');
      group.setAttribute('role', 'button');
      group.setAttribute('aria-label', 'Inspect ' + row.id);
      group.onclick = () => detail(row.id);
      group.onkeydown = event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault(); detail(row.id);
        }
      };
    }
    svg.append(group);
  }
  box.append(svg);
  const fallback = node('details');
  fallback.append(node('summary', 'Accessible experiment table'));
  const table = node('table'), head = table.createTHead().insertRow();
  for (const label of ['Attempt', 'Role', 'Contract', 'Parents', 'Decision', 'Implementation', 'Delta',
    'State', 'Priority', 'Git', 'Fidelity', 'Overrides', 'Reason']) {
    const cell = node('th', label); cell.scope = 'col'; head.append(cell);
  }
  const body = table.createTBody();
  for (const item of data.nodes.filter(row => row.kind === 'attempt')) {
    const line = body.insertRow();
    const overrides = Object.keys(item.launch_overrides || {}).length
      ? JSON.stringify(item.launch_overrides) : null;
    const values = [item.id, item.role, item.eval_contract_id, item.parent_attempt_ids.join(', '),
      item.verdict, item.implementation_assessment, item.metric_delta, item.plan_status, item.priority,
      item.git_head_sha, item.fidelity, overrides, item.plan?.reason];
    for (const value of values) line.insertCell().textContent = value ?? '—';
  }
  fallback.append(table); box.append(fallback);
  return box;
}


function knowledge(data) {
  const group = panel('Global knowledge');
  const toolbar = node('div', undefined, 'controls'), select = node('select'), input = node('input');
  select.setAttribute('aria-label', 'Knowledge type');
  const tabs = node('div', undefined, 'knowledge-tabs');
  for (const [option, label] of [['Problem','Problems'], ['Concept','Concepts'],
      ['Hypothesis','Hypotheses'], ['Lesson','Lessons'], ['Lineage','Lineage'], ['Kill-List','Kill-List']]) {
    select.add(new Option(label, option));
    const tab = button(label, () => {
      knowledgeKind = option; knowledgeAfter = 0; lastPainting = ''; refresh();
    });
    tab.setAttribute('aria-pressed', String(option === knowledgeKind));
    tabs.append(tab);
  }
  group.append(tabs);
  select.value = knowledgeKind;
  select.onchange = () => { knowledgeKind = select.value; knowledgeAfter = 0; refresh(); };
  input.placeholder = 'Filter by domain'; input.value = domain; input.setAttribute('aria-label', 'Filter by domain');
  input.onchange = () => { domain = input.value.trim(); knowledgeAfter = 0; refresh(); };
  const searchBox = node('input');
  searchBox.placeholder = 'Search knowledge (FTS)'; searchBox.value = knowledgeSearch;
  searchBox.setAttribute('aria-label', 'Search knowledge');
  searchBox.onchange = () => { knowledgeSearch = searchBox.value.trim(); knowledgeAfter = 0; refresh(); };
  toolbar.append(select, input, searchBox);
  if (knowledgeKind === 'Kill-List') {
    const scope = node('input');
    scope.placeholder = 'Filter by scope'; scope.value = knowledgeScope;
    scope.setAttribute('aria-label', 'Filter by scope');
    scope.onchange = () => { knowledgeScope = scope.value.trim(); knowledgeAfter = 0; refresh(); };
    toolbar.append(scope);
  } else if (knowledgeKind === 'Problem') {
    const checkbox = node('input'), label = node('label', undefined, 'check');
    checkbox.type = 'checkbox'; checkbox.checked = provenOnly;
    checkbox.onchange = () => { provenOnly = checkbox.checked; knowledgeAfter = 0; refresh(); };
    label.append(checkbox, node('span', 'Proven problems')); toolbar.append(label);
  }
  if (knowledgeKind === 'Lineage') {
    const affected = node('input'), stage = node('select');
    affected.placeholder = 'Attempt or artifact ID';
    affected.value = affectedBy;
    affected.setAttribute('aria-label', 'Affected reference');
    stage.setAttribute('aria-label', 'Defect stage');
    stage.add(new Option('Choose defect stage', ''));
    for (const item of ['train_data','infer_input','metric_code','gate_rule','report'])
      stage.add(new Option(item.replaceAll('_', ' '), item));
    stage.value = defectStage;
    toolbar.append(affected, stage, button('Trace impact', () => {
      if (!affected.value.trim() || !stage.value) {
        message('Choose a reference and defect stage.', true); return;
      }
      affectedBy = affected.value.trim(); defectStage = stage.value;
      lastPainting = ''; refresh();
    }), button('Clear impact', () => {
      affectedBy = ''; defectStage = ''; lastPainting = ''; refresh();
    }));
    group.append(toolbar, node('p',
      'Solid arrows show dependencies. Dashed arrows show comparisons. Amber nodes require review.',
      'muted'), lineageView(data));
    if (!data.nodes.length) group.append(node('p', 'No attempts in this view.', 'empty'));
    if (affectedBy) {
      for (const item of data.nodes.filter(row => row.review)) {
        group.append(node('p', [item.id, item.classification, item.action].filter(Boolean).join(' · ')));
      }
    }
    return group;
  }
  group.append(toolbar);
  for (const row of data.items) {
    const item = node('details', undefined, 'krow');
    const title = row.canonical_title || row.title || row.name || row.problem_id ||
      row.guard_id || row.entity_id || knowledgeKind;
    item.append(node('summary', title), node('pre', JSON.stringify(row, null, 2)));
    group.append(item);
  }
  if (!data.items.length) group.append(node('p', 'No matching records.', 'empty'));
  if (knowledgeAfter) group.append(button('First page', () => { knowledgeAfter = 0; refresh(); }));
  if (data.next_cursor) group.append(button('Next page', () => { knowledgeAfter = data.next_cursor.seq; refresh(); }));
  return group;
}
async function refresh() {
  if (!auth) return;
  refreshBusy = true;
  const id = ++renderId, query = studyQuery();
  try {
    let paint, signature;
    if (path === '/overview') {
      query.set('collapse', String(byId('collapse').checked));
      const [data, gpuTel] = await Promise.all([
        api('/api/overview?' + query),
        api('/api/telemetry').catch(() => null),
      ]);
      paint = () => overview(data, gpuTel);
      signature = JSON.stringify([data.meter, data.cluster_active_slots, data.active_runs,
        data.leaderboard, data.comparison_matrix, data.graph, data.studies, gpuTel]);
    } else if (path === '/pipeline') {
      const data = await api('/api/pipeline?' + query); paint = () => pipeline(data);
      signature = JSON.stringify(data);
    } else {
      const data = await Promise.all([
        auth['X-LoopLab-Owner'] ? api('/api/approvals?' + query) : Promise.resolve(null),
        api('/api/knowledge?' + new URLSearchParams({kind:knowledgeKind, domain, q:knowledgeSearch,
          scope:knowledgeKind === 'Kill-List' ? knowledgeScope : '', proven:provenOnly, after:knowledgeAfter,
          ...(knowledgeKind === 'Lineage' ? {study_id:selected, affected_by:affectedBy,
            defect_stage:defectStage} : {})})),
      ]);
      paint = () => screen.replaceChildren(approvals(data[0]), knowledge(data[1]));
      signature = JSON.stringify(data);
    }
    if (id !== renderId) return;
    if (signature !== lastPainting) { lastPainting = signature; paint(); }
    byId('freshness').textContent = 'Updated ' + new Date().toLocaleTimeString();
    message('');
  } catch (error) {
    if (id === renderId) { message(error.message, true); byId('freshness').textContent = 'Stale data'; }
  } finally { if (id === renderId) refreshBusy = false; }
}
function navigate(next) {
  path = next;
  byId('title').textContent = sections[path];
  byId('collapse-label').style.display = path === '/overview' ? '' : 'none';
  for (const link of document.querySelectorAll('nav a')) {
    if (link.getAttribute('href') === path) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  lastPainting = ''; screen.replaceChildren(); refresh();
}
for (const link of document.querySelectorAll('nav a')) link.addEventListener('click', event => {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const next = link.getAttribute('href'); history.pushState({}, '', next); navigate(next);
});
window.addEventListener('popstate', () => navigate(location.pathname in sections ? location.pathname : '/overview'));
byId('connect').onsubmit = async event => {
  event.preventDefault();
  const token = byId('token').value;
  if (!token) { message('Enter an access token.', true); return; }
  const role = byId('role').value;
  auth = {['X-LoopLab-' + role]:token};
  selected = ''; lastPainting = ''; openGroups.clear();
  try {
    const data = await api('/api/overview');
    saveSessionAuth(role, token);
    byId('token').value = ''; byId('filters').hidden = false; byId('logout').hidden = false;
    updateStudies(data.studies); refresh();
  } catch (error) {
    auth = undefined;
    clearSessionAuth();
    ++renderId;
    screen.replaceChildren();
    byId('filters').hidden = true;
    byId('logout').hidden = true;
    message(error.message, true);
  }
};
byId('logout').onclick = () => {
  auth = undefined;
  clearSessionAuth();
  selected = ''; lastPainting = ''; openGroups.clear();
  ++renderId;
  screen.replaceChildren();
  byId('filters').hidden = true;
  byId('logout').hidden = true;
  message('Signed out.');
};
byId('study').onchange = event => { selected = event.target.value; refresh(); };
byId('collapse').onchange = () => { openGroups.clear(); refresh(); };
byId('refresh').onclick = () => { lastPainting = ''; refresh(); };
navigate(path);
(() => {
  try {
    const raw = window.sessionStorage.getItem(AUTH_STORE_KEY);
    if (raw) {
      const saved = JSON.parse(raw);
      if (saved && saved.role && saved.token) {
        byId('role').value = saved.role;
        auth = {['X-LoopLab-' + saved.role]: saved.token};
        api('/api/overview').then(data => {
          byId('filters').hidden = false; byId('logout').hidden = false;
          updateStudies(data.studies); refresh();
        }).catch(() => {
          auth = undefined; clearSessionAuth(); byId('logout').hidden = true;
        });
        return;
      }
    }
  } catch (_) {}
  fetch('/api/overview').then(response => response.ok ? response.json() : null).then(data => {
    if (!data || auth) return;
    auth = {}; byId('filters').hidden = false; updateStudies(data.studies); refresh();
  }).catch(() => {});
})();
async function poll() {
  try {
    if (document.hidden || !auth || refreshBusy || detailBusy || byId('approval-drawer').open) return;
    if (byId('attempt-drawer').open) await detail(activeDetail, true);
    else if (path === '/overview' || !screen.contains(document.activeElement)) await refresh();
  } finally { setTimeout(poll, 3000); }
}
setTimeout(poll, 3000);
</script>
</body>
</html>
"""
