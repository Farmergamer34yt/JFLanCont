import io
import json
import os
import queue
import socket
import threading
import time
import uuid
from flask import Flask, Response, jsonify, render_template_string, request, send_file
import paramiko
from wakeonlan import send_magic_packet

app = Flask(__name__)
DATA_FILE = "/data/devices.json"
PORT = int(os.environ.get("PORT", 47291))

# Active interactive PTY SSH sessions: sid -> dict
TERM_SESSIONS = {}
TERM_LOCK = threading.Lock()


def load_devices():
    if not os.path.exists(DATA_FILE):
        return []
    with open(DATA_FILE, "r") as f:
        return json.load(f)


def save_devices(devices):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w") as f:
        json.dump(devices, f, indent=2)


def probe_node(ip, port=22, timeout=0.8):
    start = time.perf_counter()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            ms = round((time.perf_counter() - start) * 1000, 1)
            return True, ms
    except OSError:
        return False, None


def get_ssh_client(device, timeout=8):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=device["ip"],
        port=int(device.get("ssh_port", 22)),
        username=device["ssh_user"],
        password=device["ssh_pass"],
        timeout=timeout,
    )
    return client


def run_ssh(device, command):
    client = None
    try:
        client = get_ssh_client(device, timeout=6)
        _, stdout, stderr = client.exec_command(command, timeout=30)
        out = stdout.read().decode("utf-8", errors="replace").strip()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        return {"ok": True, "stdout": out, "stderr": err}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if client:
            client.close()


def cleanup_term_session(sid):
    with TERM_LOCK:
        sess = TERM_SESSIONS.pop(sid, None)
    if sess:
        sess["alive"] = False
        try:
            sess["channel"].close()
        except Exception:
            pass
        try:
            sess["client"].close()
        except Exception:
            pass


HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>JFLanCont • LAN Node &amp; Live SSH Controller</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css">
<script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
<script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js"></script>
<style>
  :root {
    --bg: #090d16;
    --surface: #111827;
    --surface-2: #1e293b;
    --border: #283548;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #2563eb;
    --green: #22c55e;
    --red: #ef4444;
    --amber: #f59e0b;
    --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body {
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at top right, #132238 0%, var(--bg) 48%);
    color: var(--text);
    margin: 0;
    min-height: 100vh;
  }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    padding: 16px 26px; border-bottom: 1px solid var(--border);
    background: rgba(17, 24, 39, 0.88); backdrop-filter: blur(10px);
    position: sticky; top: 0; z-index: 20; gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 38px; height: 38px; border-radius: 10px;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    display: grid; place-items: center; font-weight: 800; color: #fff; font-size: 1.1rem;
    box-shadow: 0 4px 16px rgba(56, 189, 248, 0.3);
  }
  .brand h1 { margin: 0; font-size: 1.2rem; letter-spacing: -0.02em; }
  .brand span { font-size: 0.8rem; color: var(--muted); }
  .nav-actions { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  main { max-width: 1340px; margin: 0 auto; padding: 22px; }
  .stats { display: flex; gap: 12px; margin-bottom: 18px; flex-wrap: wrap; }
  .stat-pill {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 9px 15px; font-size: 0.84rem; color: var(--muted);
  }
  .stat-pill strong { color: var(--text); font-size: 0.98rem; margin-right: 4px; }
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 16px 18px; margin-bottom: 20px; box-shadow: 0 10px 30px rgba(0,0,0,0.25);
  }
  .panel-title { font-size: 0.88rem; font-weight: 700; color: var(--accent); margin: 0 0 12px; text-transform: uppercase; letter-spacing: 0.05em; display: flex; justify-content: space-between; align-items: center; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 9px; }
  input, select, button {
    background: #0b1120; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 11px; font-size: 0.85rem; transition: 0.15s ease;
  }
  input:focus, select:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; gap: 5px; }
  button:hover { border-color: #475569; background: var(--surface-2); }
  .btn-primary { background: linear-gradient(135deg, #0284c7, #2563eb); border: none; color: #fff; }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-wake { background: rgba(34, 197, 94, 0.14); border-color: rgba(34, 197, 94, 0.38); color: #86efac; }
  .btn-wake:hover { background: rgba(34, 197, 94, 0.25); }
  .btn-off { background: rgba(239, 68, 68, 0.14); border-color: rgba(239, 68, 68, 0.38); color: #fca5a5; }
  .btn-off:hover { background: rgba(239, 68, 68, 0.25); }
  .btn-ai { background: rgba(56, 189, 248, 0.14); border-color: rgba(56, 189, 248, 0.38); color: #7dd3fc; }
  .btn-ai:hover { background: rgba(56, 189, 248, 0.25); }
  .btn-term { background: rgba(168, 85, 247, 0.16); border-color: rgba(168, 85, 247, 0.42); color: #d8b4fe; }
  .btn-term:hover { background: rgba(168, 85, 247, 0.28); }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(410px, 1fr)); gap: 18px; }
  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 18px; display: flex; flex-direction: column; gap: 11px;
    transition: transform 0.15s ease, border-color 0.15s ease;
  }
  .card:hover { border-color: #3b4f6b; }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 7px; flex-wrap: wrap; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.72rem; font-weight: 700;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; }
  .on { background: rgba(34, 197, 94, 0.15); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.3); }
  .on .dot { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .off { background: rgba(239, 68, 68, 0.12); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.28); }
  .off .dot { background: var(--red); }
  .meta { font-size: 0.78rem; color: var(--muted); font-family: ui-monospace, monospace; }
  .chip-group-label { font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.06em; color: #64748b; margin-bottom: -5px; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .chip {
    font-size: 0.73rem; padding: 4px 8px; border-radius: 6px;
    background: #0b1120; border: 1px solid var(--border); color: var(--muted);
  }
  .chip:hover { color: var(--text); border-color: var(--accent); }
  .chip-fill {
    border-style: dashed; border-color: rgba(56, 189, 248, 0.4); color: #7dd3fc;
  }
  .chip-fill:hover { background: rgba(56, 189, 248, 0.14); border-style: solid; }
  .cmd-bar { display: flex; gap: 6px; }
  .cmd-bar input { flex: 1; font-family: ui-monospace, monospace; font-size: 0.81rem; }
  pre {
    background: #050810; border: 1px solid #1e293b; padding: 10px 12px;
    border-radius: 8px; overflow: auto; font-size: 0.77rem; max-height: 190px; min-height: 54px;
    white-space: pre-wrap; margin: 0; color: #cbd5e1; font-family: ui-monospace, monospace;
    line-height: 1.4;
  }
  /* Modals */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; background: rgba(2, 6, 23, 0.84);
    backdrop-filter: blur(4px); z-index: 50; place-items: center; padding: 18px;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
    max-width: 780px; width: 100%; max-height: 88vh; overflow-y: auto; padding: 22px;
  }
  .modal-wide {
    max-width: 1120px; width: 96vw; height: 86vh; display: flex; flex-direction: column;
    overflow: hidden; padding: 16px;
  }
  .modal h2 { margin: 0; color: var(--accent); font-size: 1.15rem; }
  .modal h3 { margin: 18px 0 6px; font-size: 0.96rem; color: #e2e8f0; border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .modal p, .modal li { font-size: 0.86rem; color: var(--muted); line-height: 1.55; }
  .code-box {
    background: #050810; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; font-family: ui-monospace, monospace; font-size: 0.79rem;
    color: #7dd3fc; overflow-x: auto; margin: 6px 0; white-space: pre;
  }
  .term-toolbar {
    display: flex; gap: 6px; flex-wrap: wrap; align-items: center;
    padding: 10px 0; border-bottom: 1px solid var(--border); margin-bottom: 10px;
  }
  #xtermContainer {
    flex: 1; background: #050810; border: 1px solid var(--border);
    border-radius: 10px; padding: 8px; overflow: hidden;
  }
</style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="logo">JF</div>
      <div>
        <h1>JFLanCont</h1>
        <span>LAN Node, Live SSH Terminal &amp; AI Controller</span>
      </div>
    </div>
    <div class="nav-actions">
      <button onclick="load()">↻ Refresh</button>
      <button class="btn-ai" onclick="toggleModal('docsModal', true)">📘 Docs &amp; Setup</button>
    </div>
  </header>

  <main>
    <div class="stats" id="statsBar"></div>

    <div class="panel">
      <div class="panel-title">
        <span id="formTitle">+ Register Network Node</span>
        <button id="cancelEditBtn" style="display:none;font-size:0.74rem;padding:4px 9px" onclick="resetForm()">Cancel Edit</button>
      </div>
      <form id="addForm" class="form-grid">
        <input type="hidden" name="id" id="editId">
        <input name="name" placeholder="Name (e.g. Desktop-RTX)" required>
        <input name="ip" placeholder="IP (e.g. 192.168.1.50)" required>
        <input name="mac" placeholder="MAC (AA:BB:CC:DD:EE:FF)" required>
        <select name="os">
          <option value="windows">Windows</option>
          <option value="linux">Linux</option>
        </select>
        <input name="ssh_user" placeholder="SSH Username" required>
        <input name="ssh_pass" type="password" placeholder="SSH Password (leave blank to keep)" id="sshPassInput" required>
        <input name="ai_cmd" placeholder="Start AI Cmd (optional)">
        <button type="submit" class="btn-primary" id="submitBtn">Add Node</button>
      </form>
    </div>

    <div id="devices" class="grid"></div>
  </main>

  <!-- Live Interactive PTY Terminal Modal -->
  <div id="termModal" class="modal-backdrop">
    <div class="modal modal-wide">
      <div class="row">
        <div style="display:flex;align-items:center;gap:10px">
          <h2 id="termTitle">🖥 Live SSH Terminal</h2>
          <span id="termStatus" class="badge off"><span class="dot"></span>CONNECTING</span>
        </div>
        <div style="display:flex;gap:6px">
          <button class="chip" onclick="sendTermRaw('\\x03')" title="Send Ctrl+C">Ctrl+C</button>
          <button class="chip" onclick="sendTermRaw('\\x0c')" title="Clear screen">Clear</button>
          <button class="btn-off" onclick="closeTerminal()">✕ Disconnect</button>
        </div>
      </div>
      <div class="term-toolbar" id="termSnippets"></div>
      <div id="xtermContainer"></div>
    </div>
  </div>

  <!-- SFTP File Transfer Modal -->
  <div id="sftpModal" class="modal-backdrop" onclick="if(event.target===this)toggleModal('sftpModal',false)">
    <div class="modal">
      <div class="row" style="margin-bottom:12px">
        <h2 id="sftpTitle">📁 SFTP File Transfer</h2>
        <button onclick="toggleModal('sftpModal',false)">✕ Close</button>
      </div>
      <h3>Upload File to Node</h3>
      <form id="uploadForm" style="display:flex;flex-direction:column;gap:8px">
        <input type="file" id="sftpFile" required>
        <input id="sftpRemotePath" placeholder="Remote destination path (e.g. C:/Users/you/Desktop/script.py)" required>
        <button type="submit" class="btn-primary">⬆ Upload via SFTP</button>
      </form>
      <h3>Download File from Node</h3>
      <div style="display:flex;gap:8px">
        <input id="sftpDownloadPath" style="flex:1" placeholder="Remote file path to download">
        <button class="btn-ai" onclick="downloadSftp()">⬇ Download</button>
      </div>
      <pre id="sftpOut" style="margin-top:12px">Ready.</pre>
    </div>
  </div>

  <!-- Built-in Documentation Modal -->
  <div id="docsModal" class="modal-backdrop" onclick="if(event.target===this)toggleModal('docsModal',false)">
    <div class="modal">
      <div class="row">
        <h2>📘 JFLanCont Setup &amp; API Docs</h2>
        <button onclick="toggleModal('docsModal',false)">✕ Close</button>
      </div>
      <p><strong>Live SSH + Wake-on-LAN:</strong> Broadcasts Layer-2 UDP magic packets to wake sleeping Wi-Fi PCs (WoWLAN) or cold-boot Ethernet PCs (S5), and opens real-time streaming or interactive PTY SSH sessions directly in your browser.</p>

      <h3>1. Prepare a Windows Target PC (PowerShell Admin)</h3>
      <div class="code-box">Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
[System.Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0:11434", "Machine")
New-NetFirewallRule -Name "Ollama-LAN-In" -DisplayName "Ollama LAN API (11434)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 11434</div>

      <h3>2. Recommended "Start AI" Command</h3>
      <div class="code-box">powershell -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden"</div>

      <h3>3. REST API Endpoints (For Scripts &amp; AI Agents)</h3>
      <div class="code-box">GET  http://127.0.0.1:{{ port }}/api/devices
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/wake
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/shutdown
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/exec  {"command": "nvidia-smi"}</div>
    </div>
  </div>

<script>
let devicesCache = [];
const cmdHistory = {};
const histIndex = {};
const activeStreams = {};

// Live Terminal State
let term = null;
let fitAddon = null;
let currentSid = null;
let termEventSource = null;
let currentSftpId = null;

function toggleModal(id, open) {
  document.getElementById(id).classList.toggle('open', open);
}

// Handles carriage returns (\r) and strips ANSI codes for clean live progress bars in card <pre>
function applyTerminalText(current, chunk) {
  const clean = chunk.replace(/\x1b\[[0-9;?]*[a-zA-Z]/g, '').replace(/\x1b\][^\x07]*\x07/g, '');
  let lines = current.split('\n');
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i];
    if (ch === '\r') {
      if (clean[i + 1] === '\n') {
        lines.push('');
        i++;
      } else {
        lines[lines.length - 1] = '';
      }
    } else if (ch === '\n') {
      lines.push('');
    } else {
      lines[lines.length - 1] += ch;
    }
  }
  return lines.slice(-250).join('\n');
}

async function load() {
  const res = await fetch('/api/devices');
  devicesCache = await res.json();
  const onlineCount = devicesCache.filter(d => d.online).length;
  document.getElementById('statsBar').innerHTML = `
    <div class="stat-pill"><strong>${devicesCache.length}</strong> Registered Nodes</div>
    <div class="stat-pill"><strong style="color:#86efac">${onlineCount}</strong> Online</div>
    <div class="stat-pill"><strong style="color:#fca5a5">${devicesCache.length - onlineCount}</strong> Offline</div>
  `;

  const container = document.getElementById('devices');
  // Preserve existing card outputs across auto-refresh
  const prevOut = {};
  const prevCmd = {};
  devicesCache.forEach(d => {
    const o = document.getElementById('out-' + d.id);
    const c = document.getElementById('cmd-' + d.id);
    if (o) prevOut[d.id] = o.textContent;
    if (c) prevCmd[d.id] = c.value;
  });

  container.innerHTML = '';
  for (const d of devicesCache) {
    const instantChips = d.os === 'windows'
      ? [
          ['GPU', 'nvidia-smi'],
          ['Ollama PS', 'ollama ps'],
          ['Models', 'ollama list'],
          ['Sleep PC', 'rundll32.exe powrprof.dll,SetSuspendState 0,1,0']
        ]
      : [
          ['GPU', 'nvidia-smi'],
          ['Ollama PS', 'ollama ps'],
          ['Uptime', 'uptime'],
          ['Reboot', 'sudo -n reboot']
        ];

    const fillChips = d.os === 'windows'
      ? [
          ['+ ollama pull …', 'ollama pull '],
          ['+ ollama rm …', 'ollama rm '],
          ['+ taskkill …', 'taskkill /F /IM '],
          ['+ winget …', 'winget install -e --id '],
          ['+ ping …', 'ping -n 4 ']
        ]
      : [
          ['+ ollama pull …', 'ollama pull '],
          ['+ docker logs …', 'docker logs -f --tail 50 '],
          ['+ systemctl …', 'sudo systemctl restart '],
          ['+ ping …', 'ping -c 4 ']
        ];

    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <div class="row">
        <div>
          <strong style="font-size:1.05rem">${d.name}</strong>
          <span style="font-size:0.72rem;color:#64748b;margin-left:6px">#${d.id}</span>
        </div>
        <span class="badge ${d.online ? 'on' : 'off'}">
          <span class="dot"></span>${d.online ? `ONLINE • ${d.latency_ms}ms` : 'OFFLINE'}
        </span>
      </div>
      <div class="meta">${d.ip} • ${d.mac} • ${d.os.toUpperCase()}</div>
      <div class="row">
        <button class="btn-wake" onclick="action('${d.id}','wake')">⚡ Wake</button>
        <button class="btn-term" onclick="openTerminal('${d.id}')">🖥 Live Terminal</button>
        <button class="btn-off" onclick="action('${d.id}','shutdown')">⏻ Off</button>
        ${d.ai_cmd ? `<button class="btn-ai" onclick="streamCmd('${d.id}', ${JSON.stringify(d.ai_cmd)})">🤖 AI</button>` : ''}
        <button onclick="openSftp('${d.id}')" title="SFTP File Transfer">📁</button>
        <button onclick="editDevice('${d.id}')" title="Edit Node">✏️</button>
        <button onclick="delDevice('${d.id}')" title="Delete Node">🗑</button>
      </div>
      <div class="chip-group-label">Instant Run</div>
      <div class="chips">
        ${instantChips.map(([label, cmd]) => `<button class="chip" onclick="streamCmd('${d.id}', ${JSON.stringify(cmd)})">${label}</button>`).join('')}
      </div>
      <div class="chip-group-label">Type-For-Me Snippets (click to fill &amp; finish)</div>
      <div class="chips">
        ${fillChips.map(([label, prefix]) => `<button class="chip chip-fill" onclick="fillCmd('${d.id}', ${JSON.stringify(prefix)})">${label}</button>`).join('')}
      </div>
      <div class="cmd-bar">
        <input id="cmd-${d.id}" placeholder="Run command on ${d.name} (↑/↓ history)..." onkeydown="cmdKey(event, '${d.id}')">
        <button onclick="streamCmd('${d.id}')">Run</button>
        <button id="stop-${d.id}" class="btn-off" style="display:none" onclick="stopStream('${d.id}')">⏹</button>
      </div>
      <pre id="out-${d.id}">${prevOut[d.id] || 'Ready.'}</pre>
    `;
    container.appendChild(card);
    if (prevCmd[d.id]) document.getElementById('cmd-' + d.id).value = prevCmd[d.id];
  }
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
  if (e.key === 'Enter') {
    streamCmd(id);
  } else if (e.key === 'ArrowUp') {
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
      const text = decoder.decode(value, { stream: true });
      out.textContent = applyTerminalText(out.textContent, text);
      out.scrollTop = out.scrollHeight;
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      out.textContent += '\n[Stopped by user]';
    } else {
      out.textContent += '\n[Error: ' + err.message + ']';
    }
  } finally {
    delete activeStreams[id];
    stopBtn.style.display = 'none';
  }
}

function stopStream(id) {
  if (activeStreams[id]) {
    activeStreams[id].abort();
    delete activeStreams[id];
  }
}

// Add / Edit Node
document.getElementById('addForm').onsubmit = async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  const editId = data.id;
  delete data.id;
  if (editId) {
    await fetch(`/api/devices/${editId}`, { method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
  } else {
    await fetch('/api/devices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
  }
  resetForm();
  load();
};

function editDevice(id) {
  const d = devicesCache.find(x => x.id === id);
  if (!d) return;
  const f = document.getElementById('addForm');
  f.id.value = d.id;
  f.name.value = d.name;
  f.ip.value = d.ip;
  f.mac.value = d.mac;
  f.os.value = d.os;
  f.ssh_user.value = d.ssh_user || '';
  f.ssh_pass.value = '';
  f.ssh_pass.required = false;
  f.ai_cmd.value = d.ai_cmd || '';
  document.getElementById('formTitle').textContent = `Editing Node: ${d.name}`;
  document.getElementById('submitBtn').textContent = 'Save Changes';
  document.getElementById('cancelEditBtn').style.display = 'inline-flex';
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function resetForm() {
  const f = document.getElementById('addForm');
  f.reset();
  f.id.value = '';
  f.ssh_pass.required = true;
  document.getElementById('formTitle').textContent = '+ Register Network Node';
  document.getElementById('submitBtn').textContent = 'Add Node';
  document.getElementById('cancelEditBtn').style.display = 'none';
}

async function action(id, type) {
  const out = document.getElementById('out-' + id);
  out.textContent = `Executing ${type}...`;
  const res = await fetch(`/api/devices/${id}/${type}`, { method: 'POST' });
  const data = await res.json();
  out.textContent = data.message || data.stdout || data.error || JSON.stringify(data, null, 2);
  setTimeout(load, 2500);
}

async function delDevice(id) {
  if (!confirm('Remove this node?')) return;
  await fetch('/api/devices/' + id, { method: 'DELETE' });
  load();
}

// ==================== LIVE INTERACTIVE PTY TERMINAL ====================
async function openTerminal(devId) {
  const dev = devicesCache.find(d => d.id === devId);
  if (!dev) return;

  toggleModal('termModal', true);
  document.getElementById('termTitle').textContent = `🖥 ${dev.name} (${dev.ip})`;
  setTermBadge('CONNECTING', false);

  // Build terminal toolbar snippets (partial type-for-me + instant)
  const snippets = dev.os === 'windows'
    ? [
        ['+ ollama pull …', 'ollama pull ', false],
        ['+ ollama run …', 'ollama run ', false],
        ['+ ollama rm …', 'ollama rm ', false],
        ['+ powershell', 'powershell\r', true],
        ['nvidia-smi', 'nvidia-smi\r', true],
        ['ollama ps', 'ollama ps\r', true],
        ['ollama list', 'ollama list\r', true]
      ]
    : [
        ['+ ollama pull …', 'ollama pull ', false],
        ['+ docker logs -f …', 'docker logs -f ', false],
        ['htop', 'htop\r', true],
        ['nvidia-smi', 'nvidia-smi\r', true],
        ['df -h', 'df -h\r', true]
      ];

  document.getElementById('termSnippets').innerHTML =
    '<span style="font-size:0.72rem;color:#64748b;margin-right:4px">QUICK TYPE:</span>' +
    snippets.map(([label, cmd, instant]) =>
      `<button class="chip ${instant ? '' : 'chip-fill'}" onclick="sendTermRaw(${JSON.stringify(cmd)})">${label}</button>`
    ).join('');

  const container = document.getElementById('xtermContainer');
  container.innerHTML = '';

  term = new Terminal({
    cursorBlink: true,
    fontSize: 13.5,
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    theme: {
      background: '#050810',
      foreground: '#e2e8f0',
      cursor: '#38bdf8',
      selectionBackground: 'rgba(56, 189, 248, 0.3)'
    }
  });
  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(container);
  fitAddon.fit();
  term.focus();

  const res = await fetch(`/api/devices/${devId}/term/start`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ cols: term.cols, rows: term.rows })
  });
  const data = await res.json();
  if (!data.ok) {
    term.writeln(`\r\n\x1b[31mConnection failed: ${data.error}\x1b[0m`);
    setTermBadge('FAILED', false);
    return;
  }

  currentSid = data.sid;
  setTermBadge('LIVE PTY', true);

  termEventSource = new EventSource(`/api/term/${currentSid}/stream`);
  termEventSource.onmessage = (e) => {
    const payload = JSON.parse(e.data);
    if (payload.data) term.write(payload.data);
    if (payload.closed) {
      term.writeln('\r\n\x1b[33m[SSH Session Closed]\x1b[0m');
      setTermBadge('CLOSED', false);
      termEventSource.close();
    }
  };
  termEventSource.onerror = () => {
    setTermBadge('DISCONNECTED', false);
  };

  term.onData((input) => sendTermRaw(input));
  window.addEventListener('resize', handleTermResize);
}

function setTermBadge(label, ok) {
  const b = document.getElementById('termStatus');
  b.className = 'badge ' + (ok ? 'on' : 'off');
  b.innerHTML = `<span class="dot"></span>${label}`;
}

async function sendTermRaw(str) {
  if (!currentSid) return;
  if (term) term.focus();
  await fetch(`/api/term/${currentSid}/input`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ data: str })
  });
}

async function handleTermResize() {
  if (!fitAddon || !term || !currentSid) return;
  fitAddon.fit();
  await fetch(`/api/term/${currentSid}/resize`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ cols: term.cols, rows: term.rows })
  });
}

async function closeTerminal() {
  window.removeEventListener('resize', handleTermResize);
  if (termEventSource) { termEventSource.close(); termEventSource = null; }
  if (currentSid) {
    await fetch(`/api/term/${currentSid}/close`, { method: 'POST' });
    currentSid = null;
  }
  if (term) { term.dispose(); term = null; }
  toggleModal('termModal', false);
}

// ==================== SFTP TRANSFER ====================
function openSftp(devId) {
  const dev = devicesCache.find(d => d.id === devId);
  currentSftpId = devId;
  document.getElementById('sftpTitle').textContent = `📁 SFTP Transfer • ${dev.name}`;
  document.getElementById('sftpOut').textContent = 'Ready.';
  toggleModal('sftpModal', true);
}

document.getElementById('uploadForm').onsubmit = async (e) => {
  e.preventDefault();
  const out = document.getElementById('sftpOut');
  const fd = new FormData();
  fd.append('file', document.getElementById('sftpFile').files[0]);
  fd.append('remote_path', document.getElementById('sftpRemotePath').value);
  out.textContent = 'Uploading...';
  const res = await fetch(`/api/devices/${currentSftpId}/sftp/upload`, { method: 'POST', body: fd });
  const data = await res.json();
  out.textContent = data.ok ? `Uploaded to ${data.path}` : `Error: ${data.error}`;
};

function downloadSftp() {
  const p = document.getElementById('sftpDownloadPath').value.trim();
  if (!p) return;
  window.open(`/api/devices/${currentSftpId}/sftp/download?path=${encodeURIComponent(p)}`, '_blank');
}

load();
setInterval(load, 20000);
</script>
</body>
</html>"""


@app.route("/")
def index():
    return render_template_string(HTML, port=PORT)


@app.route("/api/devices", methods=["GET"])
def get_devices():
    devices = load_devices()
    safe_list = []
    for d in devices:
        online, latency_ms = probe_node(d["ip"], int(d.get("ssh_port", 22)))
        safe_list.append({
            "id": d["id"],
            "name": d["name"],
            "ip": d["ip"],
            "mac": d["mac"],
            "os": d.get("os", "windows"),
            "ssh_user": d.get("ssh_user", ""),
            "ai_cmd": d.get("ai_cmd", ""),
            "online": online,
            "latency_ms": latency_ms,
        })
    return jsonify(safe_list)


@app.route("/api/devices", methods=["POST"])
def add_device():
    data = request.get_json()
    devices = load_devices()
    data["id"] = str(uuid.uuid4())[:8]
    devices.append(data)
    save_devices(devices)
    return jsonify({"ok": True, "id": data["id"]})


@app.route("/api/devices/<dev_id>", methods=["PUT"])
def update_device(dev_id):
    data = request.get_json()
    devices = load_devices()
    for d in devices:
        if d["id"] == dev_id:
            for k in ("name", "ip", "mac", "os", "ssh_user", "ai_cmd"):
                if k in data:
                    d[k] = data[k]
            if data.get("ssh_pass"):
                d["ssh_pass"] = data["ssh_pass"]
            save_devices(devices)
            return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Device not found"}), 404


@app.route("/api/devices/<dev_id>", methods=["DELETE"])
def delete_device(dev_id):
    devices = [d for d in load_devices() if d["id"] != dev_id]
    save_devices(devices)
    return jsonify({"ok": True})


@app.route("/api/devices/<dev_id>/wake", methods=["POST"])
def wake_device(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    send_magic_packet(device["mac"])
    return jsonify({"ok": True, "message": f"Magic packet sent to {device['mac']}"})


@app.route("/api/devices/<dev_id>/shutdown", methods=["POST"])
def shutdown_device(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    cmd = "shutdown /s /t 0" if device.get("os") == "windows" else "sudo -n shutdown -h now"
    return jsonify(run_ssh(device, cmd))


@app.route("/api/devices/<dev_id>/exec", methods=["POST"])
def exec_device(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    cmd = request.get_json().get("command", "")
    return jsonify(run_ssh(device, cmd))


@app.route("/api/devices/<dev_id>/exec_stream", methods=["POST"])
def exec_stream(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    cmd = request.get_json().get("command", "")

    def generate():
        client = None
        try:
            client = get_ssh_client(device, timeout=8)
            transport = client.get_transport()
            chan = transport.open_session()
            chan.get_pty(term="xterm", width=120, height=30)
            chan.exec_command(cmd)
            chan.settimeout(0.2)
            while True:
                if chan.recv_ready():
                    data = chan.recv(4096)
                    if not data:
                        break
                    yield data.decode("utf-8", errors="replace")
                elif chan.exit_status_ready():
                    while chan.recv_ready():
                        yield chan.recv(4096).decode("utf-8", errors="replace")
                    break
                else:
                    time.sleep(0.05)
        except Exception as e:
            yield f"\n[SSH Error: {e}]\n"
        finally:
            if client:
                client.close()

    return Response(generate(), mimetype="text/plain")


# ==================== INTERACTIVE PTY TERMINAL ENDPOINTS ====================
@app.route("/api/devices/<dev_id>/term/start", methods=["POST"])
def term_start(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    body = request.get_json() or {}
    cols = int(body.get("cols", 100))
    rows = int(body.get("rows", 30))

    try:
        client = get_ssh_client(device, timeout=8)
        channel = client.invoke_shell(term="xterm-256color", width=cols, height=rows)
        channel.settimeout(0.1)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

    sid = str(uuid.uuid4())[:12]
    q = queue.Queue()
    sess = {"client": client, "channel": channel, "queue": q, "alive": True}
    with TERM_LOCK:
        TERM_SESSIONS[sid] = sess

    def reader():
        try:
            while sess["alive"] and not channel.closed:
                if channel.recv_ready():
                    chunk = channel.recv(4096)
                    if not chunk:
                        break
                    q.put(chunk.decode("utf-8", errors="replace"))
                elif channel.exit_status_ready():
                    break
                else:
                    time.sleep(0.02)
        except Exception:
            pass
        finally:
            q.put(None)
            cleanup_term_session(sid)

    threading.Thread(target=reader, daemon=True).start()
    return jsonify({"ok": True, "sid": sid})


@app.route("/api/term/<sid>/stream")
def term_stream(sid):
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess:
        return jsonify({"ok": False, "error": "Session not found"}), 404

    def event_stream():
        q = sess["queue"]
        while True:
            try:
                chunk = q.get(timeout=15)
                if chunk is None:
                    yield f"data: {json.dumps({'closed': True})}\n\n"
                    break
                yield f"data: {json.dumps({'data': chunk})}\n\n"
            except queue.Empty:
                if not sess["alive"]:
                    yield f"data: {json.dumps({'closed': True})}\n\n"
                    break
                yield ": keepalive\n\n"

    return Response(event_stream(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.route("/api/term/<sid>/input", methods=["POST"])
def term_input(sid):
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess or not sess["alive"]:
        return jsonify({"ok": False, "error": "Session closed"}), 404
    data = (request.get_json() or {}).get("data", "")
    try:
        sess["channel"].send(data)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/term/<sid>/resize", methods=["POST"])
def term_resize(sid):
    with TERM_LOCK:
        sess = TERM_SESSIONS.get(sid)
    if not sess or not sess["alive"]:
        return jsonify({"ok": False}), 404
    body = request.get_json() or {}
    try:
        sess["channel"].resize_pty(width=int(body.get("cols", 100)), height=int(body.get("rows", 30)))
        return jsonify({"ok": True})
    except Exception:
        return jsonify({"ok": False})


@app.route("/api/term/<sid>/close", methods=["POST"])
def term_close(sid):
    cleanup_term_session(sid)
    return jsonify({"ok": True})


# ==================== SFTP ENDPOINTS ====================
@app.route("/api/devices/<dev_id>/sftp/upload", methods=["POST"])
def sftp_upload(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    file_obj = request.files.get("file")
    remote_path = request.form.get("remote_path", "").strip()
    if not file_obj or not remote_path:
        return jsonify({"ok": False, "error": "Missing file or remote path"}), 400

    client = None
    try:
        client = get_ssh_client(device, timeout=8)
        sftp = client.open_sftp()
        sftp.putfo(file_obj.stream, remote_path)
        sftp.close()
        return jsonify({"ok": True, "path": remote_path})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if client:
            client.close()


@app.route("/api/devices/<dev_id>/sftp/download")
def sftp_download(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    remote_path = request.args.get("path", "").strip()
    if not remote_path:
        return jsonify({"ok": False, "error": "Missing path"}), 400

    client = None
    try:
        client = get_ssh_client(device, timeout=8)
        sftp = client.open_sftp()
        buf = io.BytesIO()
        sftp.getfo(remote_path, buf)
        sftp.close()
        buf.seek(0)
        filename = os.path.basename(remote_path.replace("\\", "/")) or "download.bin"
        return send_file(buf, as_attachment=True, download_name=filename)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if client:
            client.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
