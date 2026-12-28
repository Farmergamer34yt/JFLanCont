let devicesCache = [];
let metricsCache = {};
let latencyHistory = [];
let settingsCache = { custom_snippets: [] };
const cmdHistory = {};
const histIndex = {};
const activeStreams = {};
const $ = (id) => document.getElementById(id);

async function api(method, url, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
  let res;
  try { res = await fetch(url, opts); } catch (_) { return { ok: false, error: 'JFLanCont could not be reached' }; }
  if (res.status === 401) { showGate(); return { ok: false, error: 'Sign in first' }; }
  return res.json().catch(() => ({ ok: false, error: 'Unexpected answer from the server' }));
}

function esc(str) {
  return String(str ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2600);
}

function logEvent(msg, level = 'info') {
  const el = document.getElementById('activityLog');
  if (!el) return;
  const time = new Date().toLocaleTimeString();
  const row = document.createElement('div');
  row.className = 'log-entry';
  row.innerHTML = `<span class="log-time">[${time}]</span><span class="log-${level}">${esc(msg)}</span>`;
  el.prepend(row);
  while (el.children.length > 40) el.removeChild(el.lastChild);
}

function clearActivityLog() {
  document.getElementById('activityLog').innerHTML = '';
}

function toggleModal(id, open) {
  document.getElementById(id).classList.toggle('open', open);
}

function switchTab(name, btn) {
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('view-' + name).classList.add('active');
  if (btn) btn.classList.add('active');
  if (name === 'terminal') { loadXterm(); requestAnimationFrame(fitTerm); }
}

function copyCode(btn) {
  const text = btn.nextElementSibling.textContent;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => toast('Copied to clipboard')).catch(() => fallbackCopy(text));
  } else {
    fallbackCopy(text);
  }
}

function fallbackCopy(text) {
  const ta = document.createElement('textarea');
  ta.value = text;
  document.body.appendChild(ta);
  ta.select();
  document.execCommand('copy');
  document.body.removeChild(ta);
  toast('Copied to clipboard');
}

function applyTerminalText(current, chunk) {
  const clean = chunk.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, '').replace(/\x1b\][^\x07]*\x07/g, '');
  let lines = current.split('\n');
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i];
    if (ch === '\r') {
      if (clean[i + 1] === '\n') { lines.push(''); i++; }
      else { lines[lines.length - 1] = ''; }
    } else if (ch === '\n') {
      lines.push('');
    } else {
      lines[lines.length - 1] += ch;
    }
  }
  return lines.slice(-250).join('\n');
}

async function init() {
  const auth = await api('GET', '/api/auth/status');
  if (auth.error) { setTimeout(init, 2000); return; }
  $('securityPanel').hidden = !auth.auth;
  $('revokeBtn').hidden = !auth.has_token;
  if (!auth.signed_in) return showGate(auth.needs_setup);
  await loadSettings();
  connectEvents();
  if (!termNode) resumeTerminal();
}

// ==================== SIGN-IN ====================
let gateSetup = false;
async function showGate(setup) {
  if (setup === undefined) setup = (await fetch('/api/auth/status').then(r => r.json()).catch(() => ({}))).needs_setup;
  gateSetup = Boolean(setup);
  if (eventSocket) { const s = eventSocket; eventSocket = null; s.close(); }
  $('linkState').classList.remove('open');
  $('gateTitle').textContent = gateSetup ? 'Set a password' : 'Sign in to JFLanCont';
  $('gateText').textContent = gateSetup ? 'JFLanCont can run commands on your PCs, so it needs a password. Use at least 8 characters.' : '';
  $('gatePass').autocomplete = gateSetup ? 'new-password' : 'current-password';
  $('gateBtn').textContent = gateSetup ? 'Save and continue' : 'Sign in';
  $('gate').classList.add('open');
  $('gatePass').focus();
}
$('gateForm').onsubmit = async (e) => {
  e.preventDefault();
  $('gateBtn').disabled = true;
  const res = await api('POST', gateSetup ? '/api/auth/setup' : '/api/auth/login', { password: $('gatePass').value });
  $('gateBtn').disabled = false;
  $('gateError').textContent = res.ok ? '' : res.error;
  if (!res.ok) return;
  $('gatePass').value = '';
  $('gate').classList.remove('open');
  init();
};
async function signOut() { await api('POST', '/api/auth/logout'); location.reload(); }
$('passwordForm').onsubmit = async (e) => {
  e.preventDefault();
  const res = await api('POST', '/api/auth/password', { current: $('curPass').value, password: $('newPass').value });
  if (res.ok) e.target.reset();
  toast(res.ok ? 'Password changed' : res.error);
};
async function makeToken() {
  const res = await api('POST', '/api/auth/token');
  if (!res.ok) return toast(res.error);
  $('tokenOut').hidden = false;
  $('tokenOut').textContent = res.token;
  $('revokeBtn').hidden = false;
  toast('Copy the token now. It is shown once.');
}
async function revokeToken() {
  const res = await api('DELETE', '/api/auth/token');
  if (res.ok) { $('tokenOut').hidden = true; $('revokeBtn').hidden = true; }
  toast(res.ok ? 'Token removed' : res.error);
}

// ==================== LIVE UPDATES ====================
const wsUrl = (path) => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${path}`;
let eventSocket = null;
let eventDelay = 500;
function connectEvents() {
  const ws = eventSocket = new WebSocket(wsUrl('/api/events'));
  ws.onopen = () => { eventDelay = 500; $('linkState').classList.remove('open'); };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === 'devices') { devicesCache = msg.devices; updateTermNodeSelect(); updateKpiStrip(); renderDevices(); }
    if (msg.type === 'metrics') {
      if (msg.data.ok) metricsCache[msg.id] = msg.data;
      updateCardMetricsDOM(msg.id, msg.data);
    }
    if (msg.type === 'event') { logEvent(msg.text, msg.level); toast(msg.text); }
  };
  ws.onclose = async () => {
    if (ws !== eventSocket) return;
    $('linkState').classList.add('open');
    setTimeout(async () => {
      if (ws !== eventSocket) return;
      const auth = await fetch('/api/auth/status').then(r => r.json()).catch(() => null);
      if (auth && !auth.signed_in) return showGate(auth.needs_setup);
      connectEvents();
    }, eventDelay);
    eventDelay = Math.min(eventDelay * 2, 8000);
  };
}
function refreshAll() {
  if (eventSocket && eventSocket.readyState === 1) eventSocket.send('refresh');
}

async function loadSettings() {
  settingsCache = await api('GET', '/api/settings');
  $('setRefresh').value = settingsCache.refresh_seconds;
  $('setMetrics').value = settingsCache.metrics_seconds;
  $('setSshPort').value = settingsCache.default_ssh_port;
  $('setFontSize').value = settingsCache.term_font_size;
  renderSnippetsSettings();
  renderTermSnippets();
}

function updateKpiStrip() {
  const total = devicesCache.length;
  const online = devicesCache.filter(d => d.online);
  $('kpiOnline').textContent = online.length;
  $('kpiTotal').textContent = total;
  $('kpiOfflineText').textContent = total === online.length ? 'Everything is on' : `${total - online.length} off or asleep`;
  const lats = online.map(d => d.latency_ms).filter(v => typeof v === 'number');
  if (!lats.length) { $('kpiAvgLatency').textContent = '—'; $('kpiLatencyRange').textContent = ''; return; }
  const avg = +(lats.reduce((a, b) => a + b, 0) / lats.length).toFixed(1);
  $('kpiAvgLatency').textContent = avg;
  $('kpiLatencyRange').textContent = `${Math.min(...lats)} to ${Math.max(...lats)}`;
  latencyHistory.push(avg);
  if (latencyHistory.length > 40) latencyHistory.shift();
  drawSparkline('latencySpark', latencyHistory);
}

function drawSparkline(svgId, values) {
  const svg = document.getElementById(svgId);
  if (!svg || values.length < 2) return;
  const max = Math.max(...values, 1);
  const min = Math.min(...values, 0);
  const span = Math.max(max - min, 0.5);
  const pts = values.map((v, i) => {
    const x = (i / (values.length - 1)) * 160;
    const y = 25 - ((v - min) / span) * 20;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(' ');
  svg.innerHTML = `<polyline fill="none" stroke="#38bdf8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" points="${pts}" />`;
}

function metric(label, value, pct, bar) {
  const width = Math.min(100, Math.max(0, pct));
  return `<div class="metric-item"><div class="metric-head"><span>${label}</span><strong>${value}</strong></div>
    <div class="bar-track"><div class="bar-fill ${pct >= 85 ? 'bar-high' : bar}" style="width:${width}%"></div></div></div>`;
}

function updateCardMetricsDOM(devId, m) {
  const box = $('metrics-' + devId);
  if (!box || !m) return;
  if (!m.ok) { if (!metricsCache[devId]) box.innerHTML = `<div class="metrics-footer" style="border:none;padding:0;margin:0"><span>${esc(m.error)}</span></div>`; return; }
  box.classList.toggle('has-gpu', Boolean(m.gpu));
  box.innerHTML = metric('CPU', `${m.cpu}%`, m.cpu, 'bar-cpu') + metric('RAM', `${m.ram_pct}%`, m.ram_pct, 'bar-ram')
    + metric('Disk', `${m.disk_pct}%`, m.disk_pct, 'bar-disk') + (m.gpu ? metric('GPU', `${m.gpu.load}%`, m.gpu.load, 'bar-gpu') : '')
    + `<div class="metrics-footer"><span>RAM ${esc(m.ram_text)}${m.gpu ? ` · GPU memory ${esc(m.gpu.mem_text)} · ${m.gpu.temp}°C` : ''}</span><span>Up ${esc(m.uptime)}</span></div>`;
}

// A card is built once and then only its changing parts are updated, so typing and output are never interrupted.
const cards = new Map();
function cardKey(d) { return JSON.stringify([d.name, d.ip, d.ssh_port, d.mac, d.os, d.ha_entity_id, d.custom_cmd, d.custom_cmd_label, settingsCache.custom_snippets]); }

function buildCard(d) {
  const snips = (settingsCache.custom_snippets || []).filter(s => s.os === 'all' || s.os === d.os);
  const chips = (mode, label, cls) => {
    const list = snips.filter(s => s.mode === mode);
    return list.length ? `<div class="chip-label">${label}</div><div class="chips">${list.map(s => `<button class="chip ${cls}" data-do="snippet" data-snip="${esc(s.id)}">${esc(s.label)}</button>`).join('')}</div>` : '';
  };
  const card = document.createElement('div');
  card.className = 'card';
  card.dataset.id = d.id;
  card.innerHTML = `
    <div class="row">
      <div><strong style="font-size:1.02rem">${esc(d.name)}</strong> <span style="font-size:0.71rem;color:var(--dim)">#${esc(d.id)}</span></div>
      <span class="badge"><span class="dot"></span><span class="state"></span></span>
    </div>
    <div class="meta">${esc(d.ip)}:${esc(d.ssh_port)}${d.mac ? ' · ' + esc(d.mac) : ''} · ${d.os === 'windows' ? 'Windows' : 'Linux'}${d.ha_entity_id ? ' · ' + esc(d.ha_entity_id) : ''}</div>
    <div class="metrics-box" id="metrics-${esc(d.id)}"></div>
    <div class="row">
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        <button class="btn-wake" data-do="wake">Wake</button>
        <button class="btn-term" data-do="terminal">Terminal</button>
        <button class="btn-warn" data-do="reboot">Reboot</button>
        <button class="btn-off" data-do="shutdown">Shut down</button>
        ${d.custom_cmd ? `<button class="btn-accent" data-do="custom">${esc(d.custom_cmd_label || 'Run action')}</button>` : ''}
      </div>
      <div style="display:flex;gap:5px">
        <button class="btn-icon" data-do="files">Files</button>
        <button class="btn-icon" data-do="edit">Edit</button>
        <button class="btn-icon" data-do="remove">Remove</button>
      </div>
    </div>
    ${chips('run', 'Run now', '')}${chips('fill', 'Fill in, then run', 'chip-fill')}
    <div class="cmd-bar">
      <input id="cmd-${esc(d.id)}" aria-label="Command for ${esc(d.name)}" placeholder="Run a command (up and down for history)" autocapitalize="none" autocomplete="off" spellcheck="false">
      <button data-do="run">Run</button>
      <button id="stop-${esc(d.id)}" class="btn-off" style="display:none" data-do="stop">Stop</button>
    </div>
    <pre id="out-${esc(d.id)}">Ready.</pre>`;
  return card;
}

function renderDevices() {
  const q = $('nodeSearch').value.toLowerCase();
  const want = $('statusFilter').value;
  const container = $('devices');
  const shown = devicesCache.filter(d => `${d.name} ${d.ip} ${d.os}`.toLowerCase().includes(q) && (want === 'all' || (want === 'online') === d.online));
  const keep = new Set(shown.map(d => d.id));
  for (const [id, entry] of cards) if (!keep.has(id)) { entry.el.remove(); if (!devicesCache.some(d => d.id === id)) cards.delete(id); }
  let empty = $('emptyNote');
  if (!shown.length && !empty) {
    empty = document.createElement('div');
    empty.id = 'emptyNote'; empty.className = 'panel'; empty.style.cssText = 'grid-column:1/-1;text-align:center;color:var(--muted)';
    container.append(empty);
  }
  if (empty) { if (shown.length) empty.remove(); else empty.textContent = devicesCache.length ? 'No PCs match that filter.' : 'No PCs yet. Choose Add PC to set up your first one.'; }
  shown.forEach((d, i) => {
    const key = cardKey(d);
    let entry = cards.get(d.id);
    if (!entry || entry.key !== key) {
      const el = buildCard(d);
      if (entry) {
        el.querySelector('pre').textContent = entry.el.querySelector('pre').textContent;
        el.querySelector('.cmd-bar input').value = entry.el.querySelector('.cmd-bar input').value;
        entry.el.replaceWith(el);
      }
      cards.set(d.id, entry = { el, key });
    }
    if (container.children[i] !== entry.el) container.insertBefore(entry.el, container.children[i] || null);
    const badge = entry.el.querySelector('.badge');
    badge.className = 'badge ' + (d.online ? 'on' : d.waking ? 'wait' : 'off');
    entry.el.querySelector('.state').textContent = d.online ? `Online · ${d.latency_ms} ms` : d.waking ? 'Waking' : 'Offline';
    if (!d.online) {
      delete metricsCache[d.id];
      const box = $('metrics-' + d.id);
      box.classList.remove('has-gpu');
      box.innerHTML = '<div class="metrics-footer" style="border:none;padding:0;margin:0"><span>Readings appear when this PC is on</span></div>';
    } else if (metricsCache[d.id]) updateCardMetricsDOM(d.id, metricsCache[d.id]);
  });
}

$('devices').addEventListener('click', (e) => {
  const btn = e.target.closest('[data-do]');
  if (!btn) return;
  const id = btn.closest('.card').dataset.id;
  const d = devicesCache.find(x => x.id === id);
  ({
    wake: () => action(id, 'wake'), terminal: () => launchTerminalFor(id),
    reboot: () => confirmAction(id, 'reboot', d.name), shutdown: () => confirmAction(id, 'shutdown', d.name),
    custom: () => runCustomCmd(id), files: () => openSftp(id), edit: () => openNodeModal(id), remove: () => delDevice(id),
    snippet: () => triggerNodeSnippet(id, btn.dataset.snip), run: () => streamCmd(id), stop: () => stopStream(id),
  })[btn.dataset.do]();
});
$('devices').addEventListener('keydown', (e) => {
  if (e.target.matches('.cmd-bar input')) cmdKey(e, e.target.closest('.card').dataset.id);
});

function runCustomCmd(devId) {
  const d = devicesCache.find(x => x.id === devId);
  const cmd = d && (d.custom_cmd || d.ai_cmd);
  if (cmd) streamCmd(devId, cmd);
}

function triggerNodeSnippet(devId, snipId) {
  const s = (settingsCache.custom_snippets || []).find(x => x.id === snipId);
  if (!s) return;
  if (s.mode === 'run') streamCmd(devId, s.cmd);
  else fillCmd(devId, s.cmd);
}

function fillCmd(id, prefix) {
  const input = document.getElementById('cmd-' + id);
  input.value = prefix;
  input.focus();
  input.setSelectionRange(prefix.length, prefix.length);
}

function cmdKey(e, id) {
  const input = document.getElementById('cmd-' + id);
  cmdHistory[id] = cmdHistory[id] || [];
  if (e.key === 'Enter') streamCmd(id);
  else if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (!cmdHistory[id].length) return;
    histIndex[id] = histIndex[id] === undefined ? cmdHistory[id].length - 1 : Math.max(0, histIndex[id] - 1);
    input.value = cmdHistory[id][histIndex[id]];
  } else if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (!cmdHistory[id].length || histIndex[id] === undefined) return;
    histIndex[id] = Math.min(cmdHistory[id].length, histIndex[id] + 1);
    input.value = cmdHistory[id][histIndex[id]] || '';
  }
}

async function streamCmd(id, preset) {
  const out = document.getElementById('out-' + id);
  const input = document.getElementById('cmd-' + id);
  const stopBtn = document.getElementById('stop-' + id);
  const cmd = preset || input.value.trim();
  if (!cmd) return;

  if (!preset) {
    cmdHistory[id] = cmdHistory[id] || [];
    if (cmdHistory[id][cmdHistory[id].length - 1] !== cmd) cmdHistory[id].push(cmd);
    histIndex[id] = cmdHistory[id].length;
    input.value = '';
  }

  stopStream(id);
  const controller = new AbortController();
  activeStreams[id] = controller;
  stopBtn.style.display = 'inline-flex';
  out.textContent = `$ ${cmd}\n`;
  logEvent(`Exec on #${id}: ${cmd}`, 'info');

  try {
    const res = await fetch(`/api/devices/${id}/exec_stream`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ command: cmd }),
      signal: controller.signal
    });
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      out.textContent = applyTerminalText(out.textContent, decoder.decode(value, { stream: true }));
      out.scrollTop = out.scrollHeight;
    }
  } catch (err) {
    out.textContent += err.name === 'AbortError' ? '\n[Stopped]' : `\n[Error: ${err.message}]`;
  } finally {
    if (activeStreams[id] === controller) delete activeStreams[id];
    stopBtn.style.display = 'none';
  }
}

function stopStream(id) {
  if (activeStreams[id]) { activeStreams[id].abort(); delete activeStreams[id]; }
}

function confirmAction(id, type, name) {
  if (!confirm(type === 'reboot' ? `Reboot ${name}?` : `Shut down ${name}?`)) return;
  action(id, type);
}

async function action(id, type) {
  const out = $('out-' + id);
  const name = devicesCache.find(d => d.id === id)?.name || id;
  if (out) out.textContent = 'Sending…';
  const data = await api('POST', `/api/devices/${id}/${type}`);
  if (out) out.textContent = data.ok ? data.message : data.error;
  toast(data.ok ? data.message : data.error);
  logEvent(`${name}: ${data.ok ? data.message : data.error}`, data.ok ? 'ok' : 'err');
}

async function wakeAll() {
  const targets = devicesCache.filter(d => !d.online);
  if (!targets.length) return toast('Every PC is already on');
  const results = await Promise.all(targets.map(d => api('POST', `/api/devices/${d.id}/wake`)));
  const sent = results.filter(r => r.ok).length;
  toast(`Wake signal sent to ${sent} of ${targets.length} PCs`);
  results.forEach((r, i) => { if (!r.ok) logEvent(`${targets[i].name}: ${r.error}`, 'err'); });
}

// ==================== ADD / EDIT NODE MODAL ====================
function openNodeModal(editId) {
  const f = document.getElementById('nodeForm');
  f.reset();
  $('trustRow').style.display = editId ? 'flex' : 'none';
  if (editId) {
    const d = devicesCache.find(x => x.id === editId);
    document.getElementById('nodeModalTitle').textContent = `Edit ${d.name}`;
    f.id.value = d.id;
    f.name.value = d.name;
    f.ip.value = d.ip;
    f.mac.value = d.mac || '';
    f.os.value = d.os;
    f.ssh_user.value = d.ssh_user || '';
    f.ssh_port.value = d.ssh_port || 22;
    f.power_method.value = d.power_method || 'wol';
    f.ha_entity_id.value = d.ha_entity_id || '';
    f.plug_cutoff_delay.value = d.plug_cutoff_delay || 15;
    f.custom_cmd_label.value = d.custom_cmd_label || '';
    f.custom_cmd.value = d.custom_cmd || d.ai_cmd || '';
    f.ssh_pass.required = false;
  } else {
    document.getElementById('nodeModalTitle').textContent = 'Add a PC';
    f.id.value = '';
    f.ssh_port.value = settingsCache.default_ssh_port || 22;
    f.power_method.value = 'wol';
    f.plug_cutoff_delay.value = 15;
    f.ssh_pass.required = true;
  }
  toggleModal('nodeModal', true);
}

document.getElementById('nodeForm').onsubmit = async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  const id = data.id;
  delete data.id;
  const out = await api(id ? 'PUT' : 'POST', id ? `/api/devices/${id}` : '/api/devices', data);
  if (!out.ok) return toast(out.error);
  toggleModal('nodeModal', false);
  toast(id ? 'Saved' : `${data.name} added`);
};

async function delDevice(id) {
  const name = devicesCache.find(d => d.id === id)?.name;
  if (!confirm(`Remove ${name} from JFLanCont?`)) return;
  const res = await api('DELETE', '/api/devices/' + id);
  toast(res.ok ? `${name} removed` : res.error);
}

// ==================== TERMINAL ====================
let term = null;
let fitAddon = null;
let termSocket = null;
let termSid = null;
let termNode = null;
let termRetry = 0;
let termPing = null;
let ctrlHeld = false;
const encoder = new TextEncoder();

let xtermReady = null;
function loadXterm() {
  const add = (src) => new Promise((ok, bad) => { const s = document.createElement('script'); s.src = src; s.async = false; s.onload = ok; s.onerror = bad; document.head.append(s); });
  return xtermReady ||= Promise.all(['xterm-6.0.0', 'addon-fit-0.11.0', 'addon-webgl-0.19.0'].map(f => add(`/static/vendor/${f}.js`)));
}

function updateTermNodeSelect() {
  const sel = $('termNodeSelect');
  const html = devicesCache.map(d => `<option value="${esc(d.id)}">${esc(d.name)} (${d.online ? 'online' : 'offline'})</option>`).join('');
  if (sel.dataset.html === html) return;
  const prev = sel.value;
  sel.dataset.html = html;
  sel.innerHTML = html;
  if (devicesCache.some(d => d.id === prev)) sel.value = prev;
}

function renderTermSnippets() {
  $('termSnippets').innerHTML = (settingsCache.custom_snippets || []).map((s, i) =>
    `<button class="chip ${s.mode === 'fill' ? 'chip-fill' : ''}" onclick="triggerTermSnippet(${i})">${esc(s.label)}</button>`).join('');
}
function triggerTermSnippet(i) {
  const s = settingsCache.custom_snippets[i];
  if (s) sendTermRaw(s.mode === 'run' ? s.cmd + '\r' : s.cmd);
}

function launchTerminalFor(devId) {
  $('termNodeSelect').value = devId;
  switchTab('terminal', document.querySelectorAll('.tab-btn')[1]);
  connectSelectedTerminal();
}

async function openTerm() {
  await loadXterm();
  if (term) term.dispose();
  const box = $('xtermContainer');
  box.replaceChildren();
  term = new Terminal({
    cursorBlink: true, scrollback: 5000, fontSize: parseInt(settingsCache.term_font_size || 14, 10),
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    theme: { background: '#04070e', foreground: '#e2e8f0', cursor: '#38bdf8' }
  });
  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(box);
  try {
    const gl = new WebglAddon.WebglAddon();
    gl.onContextLoss(() => gl.dispose());
    term.loadAddon(gl);
  } catch (_) {}
  fitAddon.fit();
  term.focus();
  term.onSelectionChange(() => { const sel = term.getSelection(); if (sel && navigator.clipboard) navigator.clipboard.writeText(sel).catch(() => {}); });
  term.attachCustomKeyEventHandler((ev) => {
    const mod = ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey);
    if (mod && ev.key.toLowerCase() === 'v') return false;
    if (mod && ev.key.toLowerCase() === 'c' && term.hasSelection()) { ev.preventDefault(); term.clearSelection(); toast('Copied'); return false; }
    return true;
  });
  box.oncontextmenu = (e) => { e.preventDefault(); pasteToTerminal(); };
  term.onData((text) => {
    if (ctrlHeld && text.length === 1) { text = String.fromCharCode(text.toUpperCase().charCodeAt(0) & 31); holdCtrl(false); }
    sendTermRaw(text, false);
  });
  term.onBinary((data) => { if (termSocket?.readyState === 1) termSocket.send(Uint8Array.from(data, c => c.charCodeAt(0))); });
  term.onResize(({ cols, rows }) => { if (termSocket?.readyState === 1) termSocket.send(JSON.stringify({ type: 'resize', cols, rows })); });
}

async function connectSelectedTerminal() {
  const devId = $('termNodeSelect').value;
  if (!devId) return toast('Add a PC first');
  disconnectTerminal();
  termNode = devId;
  termRetry = 0;
  await openTerm();
  openTermSocket();
}

function openTermSocket() {
  setTermBadge(termRetry ? 'Reconnecting' : 'Connecting', 'wait');
  const name = devicesCache.find(d => d.id === termNode)?.name || 'PC';
  const ws = termSocket = new WebSocket(wsUrl(`/api/term?node=${encodeURIComponent(termNode)}&sid=${termSid || ''}&cols=${term.cols}&rows=${term.rows}`));
  ws.binaryType = 'arraybuffer';
  let failed = false;
  ws.onmessage = (e) => {
    if (typeof e.data !== 'string') { term.write(new Uint8Array(e.data)); return; }
    const msg = JSON.parse(e.data);
    if (msg.type === 'pong') {
      const ms = performance.now() - msg.t;
      const text = ms < 10 ? ms.toFixed(1) : Math.round(ms);
      setTermBadge(`Live · ${text} ms`, 'on');
      $('kpiRtt').textContent = text;
    }
    if (msg.type === 'ready') {
      if (msg.resumed) term.reset();
      termSid = msg.sid;
      sessionStorage.setItem('jflancont_term', JSON.stringify({ sid: msg.sid, node: termNode }));
      termRetry = 0;
      setTermBadge('Live', 'on');
      logEvent(`${msg.resumed ? 'Resumed' : 'Opened'} a terminal on ${name}`, 'ok');
      const ping = () => { if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'ping', t: performance.now() })); };
      ping();
      clearInterval(termPing);
      termPing = setInterval(ping, 2000);
    }
    if (msg.type === 'error') {
      failed = true;
      term.writeln(`\x1b[31m${msg.error}\x1b[0m`);
      logEvent(`${name}: ${msg.error}`, 'err');
    }
  };
  ws.onclose = (e) => {
    if (ws !== termSocket) return;
    clearInterval(termPing);
    termSocket = null;
    $('kpiRtt').textContent = '—';
    if (failed || e.code === 4000 || e.code === 4001) {
      termSid = null;
      sessionStorage.removeItem('jflancont_term');
      if (!failed) term.writeln(`\r\n\x1b[33m${e.code === 4001 ? 'This terminal was opened in another window.' : 'Session closed.'}\x1b[0m`);
      return setTermBadge(failed ? 'Failed' : 'Closed', 'off');
    }
    if (termRetry >= 20) return setTermBadge('Disconnected', 'off');
    setTermBadge('Reconnecting', 'wait');
    setTimeout(() => { if (!termSocket && termNode) openTermSocket(); }, Math.min(4000, 250 * 2 ** termRetry++));
  };
}

async function resumeTerminal() {
  let saved;
  try { saved = JSON.parse(sessionStorage.getItem('jflancont_term')); } catch (_) {}
  if (!saved?.sid) return;
  termSid = saved.sid;
  termNode = saved.node;
  switchTab('terminal', document.querySelectorAll('.tab-btn')[1]);
  await openTerm();
  $('termNodeSelect').value = saved.node;
  openTermSocket();
}

function disconnectTerminal() {
  const ws = termSocket;
  termSocket = null; termSid = null; termNode = null;
  clearInterval(termPing);
  sessionStorage.removeItem('jflancont_term');
  if (ws) { if (ws.readyState === 1) ws.send(JSON.stringify({ type: 'close' })); ws.close(); }
  $('kpiRtt').textContent = '—';
  setTermBadge('Not connected', 'off');
}

async function pasteToTerminal() {
  if (!termSocket) return toast('Connect to a PC first');
  if (navigator.clipboard && navigator.clipboard.readText) {
    try { const text = await navigator.clipboard.readText(); if (text) term.paste(text); term.focus(); return; } catch (_) {}
  }
  $('manualPasteBox').value = '';
  toggleModal('pasteModal', true);
  setTimeout(() => $('manualPasteBox').focus(), 50);
}
function submitManualPaste() {
  const text = $('manualPasteBox').value;
  toggleModal('pasteModal', false);
  if (text && term) { term.paste(text); term.focus(); }
}

function setTermBadge(label, state) {
  $('termStatus').className = 'badge ' + state;
  $('termStatus').innerHTML = `<span class="dot"></span>${esc(label)}`;
}
function sendTermRaw(text, focus = true) {
  if (termSocket?.readyState === 1) termSocket.send(encoder.encode(text));
  if (focus && term) term.focus();
}
function adjustFont(delta) {
  if (!term) return;
  term.options.fontSize = Math.min(24, Math.max(9, term.options.fontSize + delta));
  fitTerm();
}
function fitTerm() { if (fitAddon && term && $('view-terminal').classList.contains('active')) fitAddon.fit(); }
new ResizeObserver(() => requestAnimationFrame(fitTerm)).observe($('xtermContainer'));

function holdCtrl(on) { ctrlHeld = on; $('ctrlKey').classList.toggle('held', on); }
[['Esc', '\x1b'], ['Tab', '\t'], ['Ctrl', null], ['↑', '\x1b[A'], ['↓', '\x1b[B'], ['←', '\x1b[D'], ['→', '\x1b[C'], ['|', '|'], ['/', '/'], ['-', '-'], ['~', '~']].forEach(([label, seq]) => {
  const b = document.createElement('button');
  b.textContent = label;
  if (seq === null) b.id = 'ctrlKey';
  b.onpointerdown = (e) => e.preventDefault();
  b.onclick = () => (seq === null ? holdCtrl(!ctrlHeld) : sendTermRaw(seq));
  $('termKeys').append(b);
});

// ==================== SETTINGS & SNIPPETS ====================
async function saveSettings() {
  const res = await api('POST', '/api/settings', settingsCache);
  if (!res.ok) toast(res.error);
}

async function saveGeneralSettings() {
  settingsCache.refresh_seconds = parseInt(document.getElementById('setRefresh').value, 10) || 5;
  settingsCache.metrics_seconds = parseInt(document.getElementById('setMetrics').value, 10) || 10;
  settingsCache.default_ssh_port = parseInt(document.getElementById('setSshPort').value, 10) || 22;
  settingsCache.term_font_size = parseInt(document.getElementById('setFontSize').value, 10) || 14;
  await saveSettings();
  if (term) { term.options.fontSize = settingsCache.term_font_size; fitTerm(); }
  toast('Settings saved');
}

function renderSnippetsSettings() {
  const el = document.getElementById('snippetsList');
  el.innerHTML = (settingsCache.custom_snippets || []).map(s => `
    <div class="snip-row">
      <div><strong>${esc(s.label)}</strong> <code style="color:#7dd3fc;margin-left:8px">${esc(s.cmd)}</code> <span class="meta">(${esc(s.mode)} • ${esc(s.os)})</span></div>
      <button class="btn-off" style="padding:4px 8px;font-size:0.74rem" data-snip="${esc(s.id)}">Remove</button>
    </div>
  `).join('');
}

$('snippetsList').addEventListener('click', (e) => { if (e.target.dataset.snip) removeSnippet(e.target.dataset.snip); });

async function addSnippet() {
  const label = document.getElementById('snipLabel').value.trim();
  const cmd = document.getElementById('snipCmd').value;
  if (!label || !cmd) return toast('Enter a label and command');
  settingsCache.custom_snippets.push({
    id: 'snip_' + Date.now(),
    label,
    cmd,
    mode: document.getElementById('snipMode').value,
    os: document.getElementById('snipOs').value
  });
  await saveSettings();
  document.getElementById('snipLabel').value = '';
  document.getElementById('snipCmd').value = '';
  renderSnippetsSettings();
  renderTermSnippets();
  renderDevices();
  toast('Snippet added');
}

async function removeSnippet(id) {
  settingsCache.custom_snippets = settingsCache.custom_snippets.filter(s => s.id !== id);
  await saveSettings();
  renderSnippetsSettings();
  renderTermSnippets();
  renderDevices();
  toast('Snippet removed');
}

async function importBackup() {
  const file = document.getElementById('importFile').files[0];
  if (!file) return toast('Select a JSON file first');
  let list;
  try { list = JSON.parse(await file.text()); } catch (_) { return toast('That is not a JFLanCont backup file'); }
  if (!confirm('Replace the current list of PCs with this backup?')) return;
  const data = await api('POST', '/api/backup/import', list);
  toast(data.ok ? `Restored ${data.count} PCs` : data.error);
}

// ==================== FILES ====================
let sftpId = null;
let sftpDir = '';
function openSftp(devId) {
  sftpId = devId;
  $('sftpTitle').textContent = `Files on ${devicesCache.find(d => d.id === devId).name}`;
  $('sftpFiles').replaceChildren();
  toggleModal('sftpModal', true);
  listDir('');
}
const join = (name) => `${sftpDir.replace(/\/$/, '')}/${name}`;
function goUp() { listDir(sftpDir.replace(/\/[^/]*\/?$/, '') || '/'); }
$('pathForm').onsubmit = (e) => { e.preventDefault(); listDir($('sftpPath').value.trim().replace(/\\/g, '/')); };
function fileSize(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return `${n.toFixed(i && n < 10 ? 1 : 0)} ${units[i]}`;
}
async function listDir(path) {
  $('sftpOut').textContent = 'Loading…';
  const data = await api('GET', `/api/devices/${sftpId}/sftp/list?path=${encodeURIComponent(path)}`);
  $('sftpOut').textContent = data.ok ? '' : data.error;
  if (!data.ok) return;
  sftpDir = data.path;
  $('sftpPath').value = data.path;
  $('sftpFiles').replaceChildren(...data.entries.map((f) => {
    const b = document.createElement('button');
    const name = document.createElement('span'); name.className = 'name'; name.textContent = f.dir ? `${f.name}/` : f.name;
    const size = document.createElement('span'); size.className = 'size'; size.textContent = f.dir ? 'Folder' : fileSize(f.size);
    b.append(name, size);
    if (f.dir) b.className = 'dir';
    b.title = f.dir ? 'Open folder' : 'Download';
    b.onclick = () => {
      if (f.dir) return listDir(join(f.name));
      const a = document.createElement('a');
      a.href = `/api/devices/${sftpId}/sftp/download?path=${encodeURIComponent(join(f.name))}`;
      a.click();
    };
    return b;
  }));
  if (!data.entries.length) $('sftpFiles').textContent = 'This folder is empty.';
}
$('sftpFile').onchange = async (e) => {
  const files = [...e.target.files];
  e.target.value = '';
  for (const file of files) {
    const path = join(file.name);
    const result = await new Promise((done) => {
      const fd = new FormData();
      fd.append('remote_path', path);
      fd.append('file', file);
      const x = new XMLHttpRequest();
      x.upload.onprogress = (p) => { $('sftpOut').textContent = `Uploading ${file.name}: ${Math.round(p.loaded / p.total * 100)}%`; };
      x.onload = () => { try { done(JSON.parse(x.response)); } catch (_) { done({ ok: false, error: 'Upload failed' }); } };
      x.onerror = () => done({ ok: false, error: 'Upload failed' });
      x.open('POST', `/api/devices/${sftpId}/sftp/upload`);
      x.send(fd);
    });
    if (!result.ok) { $('sftpOut').textContent = `${file.name}: ${result.error}`; return; }
    logEvent(`Uploaded ${path}`, 'ok');
  }
  await listDir(sftpDir);
  toast(files.length === 1 ? `${files[0].name} uploaded` : `${files.length} files uploaded`);
};

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') document.querySelectorAll('.modal-backdrop.open').forEach(m => m.classList.remove('open'));
});

init();
