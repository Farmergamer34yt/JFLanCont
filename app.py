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
DATA_DIR = "/data"
DATA_FILE = os.path.join(DATA_DIR, "devices.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
PORT = int(os.environ.get("PORT", 47291))

DEFAULT_SETTINGS = {
    "refresh_seconds": 15,
    "default_ssh_port": 22,
    "term_font_size": 14,
    "custom_snippets": [
        {"id": "snip1", "label": "Ollama Pull …", "cmd": "ollama pull ", "mode": "fill", "os": "all"},
        {"id": "snip2", "label": "Ollama Run …", "cmd": "ollama run ", "mode": "fill", "os": "all"},
        {"id": "snip3", "label": "Ollama RM …", "cmd": "ollama rm ", "mode": "fill", "os": "all"},
        {"id": "snip4", "label": "Taskkill …", "cmd": "taskkill /F /IM ", "mode": "fill", "os": "windows"},
        {"id": "snip5", "label": "Docker Logs …", "cmd": "docker logs -f --tail 50 ", "mode": "fill", "os": "linux"},
        {"id": "snip6", "label": "GPU Status", "cmd": "nvidia-smi", "mode": "run", "os": "all"},
        {"id": "snip7", "label": "Ollama PS", "cmd": "ollama ps", "mode": "run", "os": "all"},
        {"id": "snip8", "label": "Ollama List", "cmd": "ollama list", "mode": "run", "os": "all"},
    ],
}

TERM_SESSIONS = {}
TERM_LOCK = threading.Lock()


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def load_devices():
    return load_json(DATA_FILE, [])


def save_devices(devices):
    save_json(DATA_FILE, devices)


def load_settings():
    saved = load_json(SETTINGS_FILE, {})
    merged = dict(DEFAULT_SETTINGS)
    merged.update(saved)
    return merged


def save_settings(settings):
    save_json(SETTINGS_FILE, settings)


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
        for obj in (sess.get("channel"), sess.get("client")):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass


HTML = r"""<!DOCTYPE html>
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
    --bg: #070b14;
    --surface: #0f172a;
    --surface-2: #1e293b;
    --surface-3: #0b1120;
    --border: #233044;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --accent-2: #6366f1;
    --green: #22c55e;
    --red: #ef4444;
    --amber: #f59e0b;
    --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body {
    font-family: 'Inter', system-ui, -apple-system, sans-serif;
    background: radial-gradient(circle at top right, #162442 0%, var(--bg) 52%);
    color: var(--text);
    margin: 0;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
  }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    padding: 14px 26px; border-bottom: 1px solid var(--border);
    background: rgba(15, 23, 42, 0.9); backdrop-filter: blur(12px);
    position: sticky; top: 0; z-index: 30; gap: 14px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 38px; height: 38px; border-radius: 10px;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    display: grid; place-items: center; font-weight: 800; color: #fff; font-size: 1.05rem;
    box-shadow: 0 4px 18px rgba(56, 189, 248, 0.3);
  }
  .brand h1 { margin: 0; font-size: 1.15rem; letter-spacing: -0.02em; }
  .brand span { font-size: 0.76rem; color: var(--muted); }
  .tabs { display: flex; gap: 6px; background: var(--surface-3); padding: 4px; border-radius: 10px; border: 1px solid var(--border); }
  .tab-btn {
    background: transparent; border: none; color: var(--muted); padding: 7px 14px;
    border-radius: 7px; font-size: 0.84rem; font-weight: 600; cursor: pointer;
  }
  .tab-btn:hover { color: var(--text); background: rgba(255,255,255,0.04); }
  .tab-btn.active { background: linear-gradient(135deg, rgba(56,189,248,0.22), rgba(99,102,241,0.22)); color: #fff; border: 1px solid rgba(56,189,248,0.35); }
  .nav-actions { display: flex; gap: 8px; align-items: center; }

  main { max-width: 1380px; width: 100%; margin: 0 auto; padding: 22px; flex: 1; }
  .view { display: none; }
  .view.active { display: block; }

  .toolbar { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }
  .stats { display: flex; gap: 10px; flex-wrap: wrap; }
  .stat-pill {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 8px 14px; font-size: 0.83rem; color: var(--muted);
  }
  .stat-pill strong { color: var(--text); margin-right: 4px; }

  input, select, button, textarea {
    background: var(--surface-3); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 12px; font-size: 0.85rem; transition: 0.15s ease;
    font-family: inherit;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; gap: 6px; }
  button:hover { border-color: #475569; background: var(--surface-2); }
  .btn-primary { background: linear-gradient(135deg, #0284c7, #4f46e5); border: none; color: #fff; }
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
    box-shadow: 0 10px 30px rgba(0,0,0,0.25);
  }
  .card:hover { border-color: #364966; }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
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
  .chip-label { font-size: 0.67rem; text-transform: uppercase; letter-spacing: 0.06em; color: #64748b; margin-bottom: -5px; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .chip {
    font-size: 0.73rem; padding: 4px 8px; border-radius: 6px;
    background: var(--surface-3); border: 1px solid var(--border); color: var(--muted);
  }
  .chip:hover { color: var(--text); border-color: var(--accent); }
  .chip-fill { border-style: dashed; border-color: rgba(56, 189, 248, 0.42); color: #7dd3fc; }
  .chip-fill:hover { background: rgba(56, 189, 248, 0.15); border-style: solid; }
  .cmd-bar { display: flex; gap: 6px; }
  .cmd-bar input { flex: 1; font-family: ui-monospace, monospace; font-size: 0.81rem; }
  pre {
    background: #050810; border: 1px solid #1e293b; padding: 10px 12px;
    border-radius: 8px; overflow: auto; font-size: 0.77rem; max-height: 195px; min-height: 54px;
    white-space: pre-wrap; margin: 0; color: #cbd5e1; font-family: ui-monospace, monospace; line-height: 1.42;
  }

  /* Live Terminal Workspace */
  .term-shell {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 16px; display: flex; flex-direction: column; gap: 10px; height: calc(100vh - 135px);
  }
  .term-toolbar { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
  #xtermContainer { flex: 1; background: #050810; border: 1px solid var(--border); border-radius: 10px; padding: 8px; overflow: hidden; }

  /* Docs & Settings Panels */
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 20px; margin-bottom: 18px;
  }
  .panel h2 { margin: 0 0 12px; font-size: 1.05rem; color: var(--accent); }
  .panel h3 { margin: 16px 0 8px; font-size: 0.92rem; color: #e2e8f0; }
  .panel p, .panel li { font-size: 0.87rem; color: var(--muted); line-height: 1.6; }
  .code-wrap { position: relative; margin: 8px 0; }
  .code-box {
    background: #050810; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px 14px; font-family: ui-monospace, monospace; font-size: 0.8rem;
    color: #7dd3fc; overflow-x: auto; white-space: pre;
  }
  .copy-btn { position: absolute; top: 8px; right: 8px; font-size: 0.72rem; padding: 4px 8px; }
  .settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
  .field { display: flex; flex-direction: column; gap: 5px; }
  .field label { font-size: 0.78rem; color: var(--muted); font-weight: 600; }
  .snip-row { display: flex; justify-content: space-between; align-items: center; padding: 8px 12px; background: var(--surface-3); border: 1px solid var(--border); border-radius: 8px; margin-bottom: 6px; gap: 10px; flex-wrap: wrap; }

  /* Modals */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; background: rgba(2, 6, 23, 0.82);
    backdrop-filter: blur(4px); z-index: 50; place-items: center; padding: 18px;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
    max-width: 600px; width: 100%; max-height: 88vh; overflow-y: auto; padding: 22px;
  }
  .modal-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 12px; }
  .modal-grid .full { grid-column: 1 / -1; }

  /* Toast */
  #toast {
    position: fixed; bottom: 22px; right: 22px; z-index: 80;
    background: var(--surface-2); border: 1px solid var(--accent); color: #fff;
    padding: 10px 16px; border-radius: 10px; font-size: 0.84rem; font-weight: 600;
    box-shadow: 0 12px 30px rgba(0,0,0,0.45); opacity: 0; pointer-events: none; transition: 0.2s ease;
  }
  #toast.show { opacity: 1; transform: translateY(-4px); }
</style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="logo">JF</div>
      <div>
        <h1>JFLanCont</h1>
        <span>LAN Node, Live SSH &amp; AI Controller</span>
      </div>
    </div>
    <div class="tabs">
      <button class="tab-btn active" onclick="switchTab('nodes', this)">Nodes</button>
      <button class="tab-btn" onclick="switchTab('terminal', this)">Live Terminal</button>
      <button class="tab-btn" onclick="switchTab('docs', this)">Setup &amp; Docs</button>
      <button class="tab-btn" onclick="switchTab('settings', this)">Settings</button>
    </div>
    <div class="nav-actions">
      <button onclick="loadDevices(true)">↻ Refresh</button>
      <button class="btn-primary" onclick="openNodeModal()">+ Add Node</button>
    </div>
  </header>

  <main>
    <!-- ==================== VIEW 1: NODES DASHBOARD ==================== -->
    <section id="view-nodes" class="view active">
      <div class="toolbar">
        <div class="stats" id="statsBar"></div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input id="nodeSearch" placeholder="Filter nodes by name or IP..." oninput="renderDevices()" style="min-width:220px">
          <button class="btn-wake" onclick="wakeAll()">⚡ Wake All</button>
        </div>
      </div>
      <div id="devices" class="grid"></div>
    </section>

    <!-- ==================== VIEW 2: LIVE PTY TERMINAL ==================== -->
    <section id="view-terminal" class="view">
      <div class="term-shell">
        <div class="row">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <select id="termNodeSelect" style="min-width:220px"></select>
            <button class="btn-primary" onclick="connectSelectedTerminal()">Connect SSH</button>
            <button class="btn-off" onclick="disconnectTerminal()">Disconnect</button>
            <span id="termStatus" class="badge off"><span class="dot"></span>IDLE</span>
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
            <button class="btn-ai" onclick="pasteToTerminal()" title="Paste from clipboard (Ctrl+V / Right-Click)">📋 Paste</button>
            <button class="chip" onclick="sendTermRaw('\x03')">Ctrl+C</button>
            <button class="chip" onclick="sendTermRaw('\x0c')">Clear</button>
            <button class="chip" onclick="adjustFont(-1)">A-</button>
            <button class="chip" onclick="adjustFont(1)">A+</button>
          </div>
        </div>
        <div class="term-toolbar" id="termSnippets"></div>
        <div id="xtermContainer" title="Tip: Ctrl+V, Right-Click, or 📋 Paste to paste commands"></div>
      </div>
    </section>

    <!-- ==================== VIEW 3: SETUP GUIDE & DOCS ==================== -->
    <section id="view-docs" class="view">
      <div class="panel">
        <h2>1. Prepare a Windows Target PC (OpenSSH + Ollama LAN)</h2>
        <p>Run these commands once in <strong>PowerShell (Administrator)</strong> on your Windows PC so <code>Serverdog</code> can wake it, open live SSH terminals, and route Open WebUI requests to its GPU:</p>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
[System.Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0:11434", "Machine")
[System.Environment]::SetEnvironmentVariable("OLLAMA_FLASH_ATTENTION", "1", "Machine")
[System.Environment]::SetEnvironmentVariable("OLLAMA_KV_CACHE_TYPE", "q8_0", "Machine")
New-NetFirewallRule -Name "Ollama-LAN-In" -DisplayName "Ollama LAN API (11434)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 11434</div>
        </div>
        <h3>Wake-on-LAN &amp; Terminal Copy/Paste Tips</h3>
        <ul>
          <li><strong>BIOS:</strong> Enable <em>Wake on LAN / Power on by PCI-E</em> and disable <em>ErP Ready</em>.</li>
          <li><strong>Device Manager:</strong> Open your Ethernet or Wi-Fi adapter properties → <em>Power Management</em> → check <strong>Allow this device to wake the computer</strong> and <strong>Only allow a magic packet</strong>.</li>
          <li><strong>Recommended Start AI Command:</strong> <code>powershell -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden"</code></li>
          <li><strong>Terminal Copy &amp; Paste:</strong> Highlighting text inside the terminal copies it automatically. Press <code>Ctrl+V</code>, right-click inside the terminal, or click <strong>📋 Paste</strong> to paste copied commands.</li>
        </ul>
      </div>

      <div class="panel">
        <h2>2. REST API Reference (For Scripts, n8n &amp; Open WebUI Agents)</h2>
        <p>Automate any registered node using its 8-character <strong>Node ID</strong> shown on each card:</p>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">GET  http://127.0.0.1:{{ port }}/api/devices
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/wake
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/shutdown
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/exec   {"command": "nvidia-smi"}</div>
        </div>
      </div>
    </section>

    <!-- ==================== VIEW 4: SETTINGS ==================== -->
    <section id="view-settings" class="view">
      <div class="panel">
        <h2>General &amp; Terminal Preferences</h2>
        <div class="settings-grid">
          <div class="field">
            <label>Auto-Refresh Interval (seconds)</label>
            <input type="number" id="setRefresh" min="5" max="300">
          </div>
          <div class="field">
            <label>Default SSH Port</label>
            <input type="number" id="setSshPort" min="1" max="65535">
          </div>
          <div class="field">
            <label>Terminal Font Size (px)</label>
            <input type="number" id="setFontSize" min="10" max="24">
          </div>
        </div>
        <div style="margin-top:14px">
          <button class="btn-primary" onclick="saveGeneralSettings()">Save Preferences</button>
        </div>
      </div>

      <div class="panel">
        <h2>Custom Quick-Command Snippets</h2>
        <p><strong>Fill-In</strong> snippets type the prefix into your command bar or live terminal without pressing Enter. <strong>Instant Run</strong> snippets execute immediately.</p>
        <div class="settings-grid" style="margin-bottom:12px">
          <input id="snipLabel" placeholder="Label (e.g. Pull Qwen)">
          <input id="snipCmd" placeholder="Command (e.g. ollama pull )">
          <select id="snipMode">
            <option value="fill">Fill-In (Type for me)</option>
            <option value="run">Instant Run</option>
          </select>
          <select id="snipOs">
            <option value="all">All OS</option>
            <option value="windows">Windows Only</option>
            <option value="linux">Linux Only</option>
          </select>
        </div>
        <button class="btn-ai" onclick="addSnippet()" style="margin-bottom:14px">+ Add Snippet</button>
        <div id="snippetsList"></div>
      </div>

      <div class="panel">
        <h2>Backup &amp; Restore Nodes</h2>
        <div style="display:flex;gap:10px;flex-wrap:wrap">
          <button class="btn-ai" onclick="window.open('/api/backup/export','_blank')">⬇ Export devices.json</button>
          <input type="file" id="importFile" accept=".json">
          <button onclick="importBackup()">⬆ Import Backup</button>
        </div>
      </div>
    </section>
  </main>

  <!-- Add / Edit Node Modal -->
  <div id="nodeModal" class="modal-backdrop" onclick="if(event.target===this)toggleModal('nodeModal',false)">
    <div class="modal">
      <div class="row">
        <h2 id="nodeModalTitle" style="margin:0;color:var(--accent)">+ Register Network Node</h2>
        <button onclick="toggleModal('nodeModal',false)">✕</button>
      </div>
      <form id="nodeForm" class="modal-grid">
        <input type="hidden" name="id" id="nodeId">
        <div class="field"><label>Node Name</label><input name="name" placeholder="Desktop-RTX5070" required></div>
        <div class="field"><label>OS</label>
          <select name="os"><option value="windows">Windows</option><option value="linux">Linux</option></select>
        </div>
        <div class="field"><label>IP Address</label><input name="ip" placeholder="192.168.1.50" required></div>
        <div class="field"><label>MAC Address</label><input name="mac" placeholder="AA:BB:CC:DD:EE:FF" required></div>
        <div class="field"><label>SSH Username</label><input name="ssh_user" placeholder="disco" required></div>
        <div class="field"><label>SSH Port</label><input name="ssh_port" type="number" value="22" required></div>
        <div class="field full"><label>SSH Password</label><input name="ssh_pass" type="password" id="nodePass" placeholder="Password (leave blank when editing to keep)"></div>
        <div class="field full"><label>Start AI Command (Optional)</label><input name="ai_cmd" placeholder="powershell -Command &quot;Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden&quot;"></div>
        <div class="full" style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px">
          <button type="button" onclick="toggleModal('nodeModal',false)">Cancel</button>
          <button type="submit" class="btn-primary" id="nodeSubmitBtn">Save Node</button>
        </div>
      </form>
    </div>
  </div>

  <!-- SFTP Modal -->
  <div id="sftpModal" class="modal-backdrop" onclick="if(event.target===this)toggleModal('sftpModal',false)">
    <div class="modal">
      <div class="row" style="margin-bottom:12px">
        <h2 id="sftpTitle" style="margin:0;color:var(--accent)">📁 SFTP Transfer</h2>
        <button onclick="toggleModal('sftpModal',false)">✕</button>
      </div>
      <form id="uploadForm" style="display:flex;flex-direction:column;gap:9px;margin-bottom:16px">
        <label style="font-size:0.8rem;color:var(--muted)">Upload File to Remote Node</label>
        <input type="file" id="sftpFile" required>
        <input id="sftpRemotePath" placeholder="Remote path (e.g. C:/Users/disco/Desktop/test.py)" required>
        <button type="submit" class="btn-primary">⬆ Upload via SFTP</button>
      </form>
      <label style="font-size:0.8rem;color:var(--muted)">Download File from Remote Node</label>
      <div style="display:flex;gap:8px;margin-top:6px">
        <input id="sftpDownloadPath" style="flex:1" placeholder="Remote file path">
        <button class="btn-ai" onclick="downloadSftp()">⬇ Download</button>
      </div>
      <pre id="sftpOut" style="margin-top:12px">Ready.</pre>
    </div>
  </div>

  <!-- Manual Paste Fallback Modal (when HTTP blocks navigator.clipboard.readText) -->
  <div id="pasteModal" class="modal-backdrop" onclick="if(event.target===this)toggleModal('pasteModal',false)">
    <div class="modal">
      <div class="row" style="margin-bottom:10px">
        <h2 style="margin:0;color:var(--accent)">📋 Paste Command Into Terminal</h2>
        <button onclick="toggleModal('pasteModal',false)">✕</button>
      </div>
      <p style="margin-top:0;font-size:0.84rem;color:var(--muted)">Press <code>Ctrl+V</code> inside the box below, then click <strong>Send to Terminal</strong>:</p>
      <textarea id="manualPasteBox" rows="4" style="width:100%;font-family:ui-monospace,monospace" placeholder="Paste your command here..."></textarea>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px">
        <button onclick="toggleModal('pasteModal',false)">Cancel</button>
        <button class="btn-primary" onclick="submitManualPaste()">Send to Terminal</button>
      </div>
    </div>
  </div>

  <div id="toast"></div>

<script>
let devicesCache = [];
let settingsCache = { refresh_seconds: 15, default_ssh_port: 22, term_font_size: 14, custom_snippets: [] };
let refreshTimer = null;
const cmdHistory = {};
const histIndex = {};
const activeStreams = {};
let currentSftpId = null;

// Live Terminal State
let term = null;
let fitAddon = null;
let currentSid = null;
let termEventSource = null;
let inputQueue = Promise.resolve();

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2600);
}

function toggleModal(id, open) {
  document.getElementById(id).classList.toggle('open', open);
}

function switchTab(name, btn) {
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  document.getElementById('view-' + name).classList.add('active');
  if (btn) btn.classList.add('active');
  if (name === 'terminal' && fitAddon) setTimeout(() => handleTermResize(), 60);
}

function copyCode(btn) {
  const text = btn.nextElementSibling.textContent;
  navigator.clipboard.writeText(text);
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
  await loadSettings();
  await loadDevices(true);
  resetRefreshTimer();
}

function resetRefreshTimer() {
  if (refreshTimer) clearInterval(refreshTimer);
  const secs = Math.max(5, parseInt(settingsCache.refresh_seconds || 15, 10));
  refreshTimer = setInterval(() => loadDevices(false), secs * 1000);
}

async function loadSettings() {
  const res = await fetch('/api/settings');
  settingsCache = await res.json();
  document.getElementById('setRefresh').value = settingsCache.refresh_seconds;
  document.getElementById('setSshPort').value = settingsCache.default_ssh_port;
  document.getElementById('setFontSize').value = settingsCache.term_font_size;
  renderSnippetsSettings();
  renderTermSnippets();
}

async function loadDevices(forceRender = false) {
  const res = await fetch('/api/devices');
  devicesCache = await res.json();
  updateTermNodeSelect();

  const devicesEl = document.getElementById('devices');
  const isTypingInCard = document.activeElement && devicesEl.contains(document.activeElement) && document.activeElement.tagName === 'INPUT';
  const isStreaming = Object.keys(activeStreams).length > 0;
  if (forceRender || (!isTypingInCard && !isStreaming)) {
    renderDevices();
  }
}

function renderDevices() {
  const q = (document.getElementById('nodeSearch').value || '').toLowerCase();
  const filtered = devicesCache.filter(d => d.name.toLowerCase().includes(q) || d.ip.includes(q));
  const onlineCount = devicesCache.filter(d => d.online).length;

  document.getElementById('statsBar').innerHTML = `
    <div class="stat-pill"><strong>${devicesCache.length}</strong> Nodes</div>
    <div class="stat-pill"><strong style="color:#86efac">${onlineCount}</strong> Online</div>
    <div class="stat-pill"><strong style="color:#fca5a5">${devicesCache.length - onlineCount}</strong> Offline</div>
  `;

  const container = document.getElementById('devices');
  const prevOut = {};
  const prevCmd = {};
  devicesCache.forEach(d => {
    const o = document.getElementById('out-' + d.id);
    const c = document.getElementById('cmd-' + d.id);
    if (o) prevOut[d.id] = o.textContent;
    if (c) prevCmd[d.id] = c.value;
  });

  container.innerHTML = '';
  if (!filtered.length) {
    container.innerHTML = `<div class="panel" style="grid-column:1/-1;text-align:center;color:var(--muted)">No nodes registered yet. Click <strong>+ Add Node</strong> in the top right to get started.</div>`;
    return;
  }

  for (const d of filtered) {
    const snips = (settingsCache.custom_snippets || []).filter(s => s.os === 'all' || s.os === d.os);
    const runSnips = snips.filter(s => s.mode === 'run');
    const fillSnips = snips.filter(s => s.mode === 'fill');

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
      <div class="meta">${d.ip}:${d.ssh_port || 22} • ${d.mac} • ${d.os.toUpperCase()}</div>
      <div class="row">
        <button class="btn-wake" onclick="action('${d.id}','wake')">⚡ Wake</button>
        <button class="btn-term" onclick="launchTerminalFor('${d.id}')">🖥 Terminal</button>
        <button class="btn-off" onclick="action('${d.id}','shutdown')">⏻ Off</button>
        ${d.ai_cmd ? `<button class="btn-ai" onclick="runAiCmd('${d.id}')">🤖 AI</button>` : ''}
        <button onclick="openSftp('${d.id}')" title="SFTP Files">📁</button>
        <button onclick="openNodeModal('${d.id}')" title="Edit Node">✏️</button>
        <button onclick="delDevice('${d.id}')" title="Delete Node">🗑</button>
      </div>
      ${runSnips.length ? `<div class="chip-label">Instant Run</div><div class="chips">${runSnips.map(s => `<button class="chip" onclick="triggerNodeSnippet('${d.id}', '${s.id}')">${s.label}</button>`).join('')}</div>` : ''}
      ${fillSnips.length ? `<div class="chip-label">Type-For-Me Snippets</div><div class="chips">${fillSnips.map(s => `<button class="chip chip-fill" onclick="triggerNodeSnippet('${d.id}', '${s.id}')">${s.label}</button>`).join('')}</div>` : ''}
      <div class="cmd-bar">
        <input id="cmd-${d.id}" placeholder="Run SSH command (↑/↓ history)..." onkeydown="cmdKey(event, '${d.id}')">
        <button onclick="streamCmd('${d.id}')">Run</button>
        <button id="stop-${d.id}" class="btn-off" style="display:none" onclick="stopStream('${d.id}')">⏹</button>
      </div>
      <pre id="out-${d.id}">${prevOut[d.id] || 'Ready.'}</pre>
    `;
    container.appendChild(card);
    if (prevCmd[d.id]) document.getElementById('cmd-' + d.id).value = prevCmd[d.id];
  }
}

function runAiCmd(devId) {
  const d = devicesCache.find(x => x.id === devId);
  if (d && d.ai_cmd) streamCmd(devId, d.ai_cmd);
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
    delete activeStreams[id];
    stopBtn.style.display = 'none';
  }
}

function stopStream(id) {
  if (activeStreams[id]) { activeStreams[id].abort(); delete activeStreams[id]; }
}

async function action(id, type) {
  const out = document.getElementById('out-' + id);
  out.textContent = `Executing ${type}...`;
  const res = await fetch(`/api/devices/${id}/${type}`, { method: 'POST' });
  const data = await res.json();
  out.textContent = data.message || data.stdout || data.error || 'Done.';
  toast(data.ok ? `${type.toUpperCase()} sent` : `Error: ${data.error}`);
  setTimeout(() => loadDevices(true), 2500);
}

async function wakeAll() {
  for (const d of devicesCache) {
    await fetch(`/api/devices/${d.id}/wake`, { method: 'POST' });
  }
  toast(`Magic packets sent to ${devicesCache.length} nodes`);
  setTimeout(() => loadDevices(true), 3000);
}

// ==================== ADD / EDIT NODE MODAL ====================
function openNodeModal(editId) {
  const f = document.getElementById('nodeForm');
  f.reset();
  if (editId) {
    const d = devicesCache.find(x => x.id === editId);
    document.getElementById('nodeModalTitle').textContent = `Edit Node: ${d.name}`;
    f.id.value = d.id;
    f.name.value = d.name;
    f.ip.value = d.ip;
    f.mac.value = d.mac;
    f.os.value = d.os;
    f.ssh_user.value = d.ssh_user || '';
    f.ssh_port.value = d.ssh_port || 22;
    f.ai_cmd.value = d.ai_cmd || '';
    f.ssh_pass.required = false;
  } else {
    document.getElementById('nodeModalTitle').textContent = '+ Register Network Node';
    f.id.value = '';
    f.ssh_port.value = settingsCache.default_ssh_port || 22;
    f.ssh_pass.required = true;
  }
  toggleModal('nodeModal', true);
}

document.getElementById('nodeForm').onsubmit = async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  const id = data.id;
  delete data.id;
  const res = await fetch(id ? `/api/devices/${id}` : '/api/devices', {
    method: id ? 'PUT' : 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(data)
  });
  const out = await res.json();
  if (out.ok) {
    toggleModal('nodeModal', false);
    toast(id ? 'Node updated' : 'Node registered');
    loadDevices(true);
  }
};

async function delDevice(id) {
  if (!confirm('Remove this node?')) return;
  await fetch('/api/devices/' + id, { method: 'DELETE' });
  toast('Node removed');
  loadDevices(true);
}

// ==================== LIVE INTERACTIVE PTY TERMINAL ====================
function updateTermNodeSelect() {
  const sel = document.getElementById('termNodeSelect');
  const prev = sel.value;
  sel.innerHTML = devicesCache.map(d => `<option value="${d.id}">${d.name} (${d.ip}) ${d.online ? '●' : '○'}</option>`).join('');
  if (prev && devicesCache.some(d => d.id === prev)) sel.value = prev;
}

function renderTermSnippets() {
  const snips = settingsCache.custom_snippets || [];
  document.getElementById('termSnippets').innerHTML =
    '<span style="font-size:0.72rem;color:#64748b;margin-right:4px">QUICK TYPE:</span>' +
    snips.map((s, idx) =>
      `<button class="chip ${s.mode === 'fill' ? 'chip-fill' : ''}" onclick="triggerTermSnippet(${idx})">${s.label}</button>`
    ).join('');
}

function triggerTermSnippet(idx) {
  const s = (settingsCache.custom_snippets || [])[idx];
  if (!s) return;
  const payload = s.mode === 'run' ? s.cmd + '\r' : s.cmd;
  sendTermRaw(payload);
}

function launchTerminalFor(devId) {
  document.getElementById('termNodeSelect').value = devId;
  switchTab('terminal', document.querySelectorAll('.tab-btn')[1]);
  connectSelectedTerminal();
}

async function connectSelectedTerminal() {
  const devId = document.getElementById('termNodeSelect').value;
  if (!devId) return toast('No node selected');
  await disconnectTerminal();

  const container = document.getElementById('xtermContainer');
  container.innerHTML = '';
  term = new Terminal({
    cursorBlink: true,
    rightClickSelectsWord: false,
    fontSize: parseInt(settingsCache.term_font_size || 14, 10),
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    theme: { background: '#050810', foreground: '#e2e8f0', cursor: '#38bdf8' }
  });
  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(container);
  fitAddon.fit();
  term.focus();
  setTermBadge('CONNECTING', false);

  // Copy on selection
  term.onSelectionChange(() => {
    const sel = term.getSelection();
    if (sel && navigator.clipboard) {
      navigator.clipboard.writeText(sel).catch(() => {});
    }
  });

  // Let browser native Ctrl+V / Cmd+V paste directly into xterm (works over HTTP without double-paste)
  term.attachCustomKeyEventHandler((ev) => {
    if (ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'v') {
      return false;
    }
    if (ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'c' && term.hasSelection()) {
      ev.preventDefault();
      navigator.clipboard.writeText(term.getSelection()).catch(() => {});
      term.clearSelection();
      toast('Copied selection');
      return false;
    }
    return true;
  });

  // Right-click inside terminal pastes clipboard
  container.oncontextmenu = (e) => {
    e.preventDefault();
    pasteToTerminal();
  };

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
      term.writeln('\r\n\x1b[33m[Session Closed]\x1b[0m');
      setTermBadge('CLOSED', false);
      termEventSource.close();
    }
  };
  term.onData((input) => sendTermRaw(input.replace(/\r?\n/g, '\r')));
  window.addEventListener('resize', handleTermResize);
}

async function pasteToTerminal() {
  if (!currentSid) return toast('Connect to an SSH session first');
  if (navigator.clipboard && navigator.clipboard.readText) {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        sendTermRaw(text.replace(/\r?\n/g, '\r'));
        return;
      }
    } catch (err) {
      // Browser blocked clipboard read over HTTP -> open manual paste dialog
    }
  }
  document.getElementById('manualPasteBox').value = '';
  toggleModal('pasteModal', true);
  setTimeout(() => document.getElementById('manualPasteBox').focus(), 50);
}

function submitManualPaste() {
  const text = document.getElementById('manualPasteBox').value;
  toggleModal('pasteModal', false);
  if (text) sendTermRaw(text.replace(/\r?\n/g, '\r'));
}

function setTermBadge(label, ok) {
  const b = document.getElementById('termStatus');
  b.className = 'badge ' + (ok ? 'on' : 'off');
  b.innerHTML = `<span class="dot"></span>${label}`;
}

function sendTermRaw(str) {
  if (!currentSid) return;
  if (term) term.focus();
  const sid = currentSid;
  inputQueue = inputQueue.then(() =>
    fetch(`/api/term/${sid}/input`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ data: str })
    })
  ).catch(() => {});
}

function adjustFont(delta) {
  if (!term) return;
  const next = Math.min(24, Math.max(10, term.options.fontSize + delta));
  term.options.fontSize = next;
  handleTermResize();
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

async function disconnectTerminal() {
  window.removeEventListener('resize', handleTermResize);
  if (termEventSource) { termEventSource.close(); termEventSource = null; }
  if (currentSid) {
    await fetch(`/api/term/${currentSid}/close`, { method: 'POST' });
    currentSid = null;
  }
  setTermBadge('IDLE', false);
}

// ==================== SETTINGS & SNIPPETS ====================
async function saveGeneralSettings() {
  settingsCache.refresh_seconds = parseInt(document.getElementById('setRefresh').value, 10) || 15;
  settingsCache.default_ssh_port = parseInt(document.getElementById('setSshPort').value, 10) || 22;
  settingsCache.term_font_size = parseInt(document.getElementById('setFontSize').value, 10) || 14;
  await fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(settingsCache) });
  resetRefreshTimer();
  toast('Settings saved');
}

function renderSnippetsSettings() {
  const el = document.getElementById('snippetsList');
  el.innerHTML = (settingsCache.custom_snippets || []).map(s => `
    <div class="snip-row">
      <div><strong>${s.label}</strong> <code style="color:#7dd3fc;margin-left:8px">${s.cmd}</code> <span class="meta">(${s.mode} • ${s.os})</span></div>
      <button class="btn-off" style="padding:4px 8px;font-size:0.74rem" onclick="removeSnippet('${s.id}')">Remove</button>
    </div>
  `).join('');
}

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
  await fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(settingsCache) });
  document.getElementById('snipLabel').value = '';
  document.getElementById('snipCmd').value = '';
  renderSnippetsSettings();
  renderTermSnippets();
  renderDevices();
  toast('Snippet added');
}

async function removeSnippet(id) {
  settingsCache.custom_snippets = settingsCache.custom_snippets.filter(s => s.id !== id);
  await fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(settingsCache) });
  renderSnippetsSettings();
  renderTermSnippets();
  renderDevices();
  toast('Snippet removed');
}

async function importBackup() {
  const file = document.getElementById('importFile').files[0];
  if (!file) return toast('Select a JSON file first');
  const text = await file.text();
  const res = await fetch('/api/backup/import', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: text });
  const data = await res.json();
  toast(data.ok ? `Imported ${data.count} nodes` : `Import failed: ${data.error}`);
  loadDevices(true);
}

// ==================== SFTP ====================
function openSftp(devId) {
  const dev = devicesCache.find(d => d.id === devId);
  currentSftpId = devId;
  document.getElementById('sftpTitle').textContent = `📁 SFTP • ${dev.name}`;
  document.getElementById('sftpOut').textContent = 'Ready.';
  toggleModal('sftpModal', true);
}

document.getElementById('uploadForm').onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData();
  fd.append('file', document.getElementById('sftpFile').files[0]);
  fd.append('remote_path', document.getElementById('sftpRemotePath').value);
  document.getElementById('sftpOut').textContent = 'Uploading...';
  const res = await fetch(`/api/devices/${currentSftpId}/sftp/upload`, { method: 'POST', body: fd });
  const data = await res.json();
  document.getElementById('sftpOut').textContent = data.ok ? `Uploaded to ${data.path}` : `Error: ${data.error}`;
};

function downloadSftp() {
  const p = document.getElementById('sftpDownloadPath').value.trim();
  if (p) window.open(`/api/devices/${currentSftpId}/sftp/download?path=${encodeURIComponent(p)}`, '_blank');
}

init();
</script>
</body>
</html>"""


@app.route("/")
def index():
    return render_template_string(HTML, port=PORT)


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "POST":
        save_settings(request.get_json() or {})
        return jsonify({"ok": True})
    return jsonify(load_settings())


@app.route("/api/backup/export")
def export_backup():
    buf = io.BytesIO(json.dumps(load_devices(), indent=2).encode("utf-8"))
    return send_file(buf, as_attachment=True, download_name="jflancont_devices_backup.json", mimetype="application/json")


@app.route("/api/backup/import", methods=["POST"])
def import_backup():
    try:
        data = request.get_json()
        if not isinstance(data, list):
            return jsonify({"ok": False, "error": "Expected a JSON list of devices"}), 400
        save_devices(data)
        return jsonify({"ok": True, "count": len(data)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route("/api/devices", methods=["GET"])
def get_devices():
    devices = load_devices()
    safe_list = []
    for d in devices:
        port = int(d.get("ssh_port", 22))
        online, latency_ms = probe_node(d["ip"], port)
        safe_list.append({
            "id": d["id"],
            "name": d["name"],
            "ip": d["ip"],
            "mac": d["mac"],
            "os": d.get("os", "windows"),
            "ssh_user": d.get("ssh_user", ""),
            "ssh_port": port,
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
    data["ssh_port"] = int(data.get("ssh_port") or 22)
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
            if data.get("ssh_port"):
                d["ssh_port"] = int(data["ssh_port"])
            if data.get("ssh_pass"):
                d["ssh_pass"] = data["ssh_pass"]
            save_devices(devices)
            return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "Device not found"}), 404


@app.route("/api/devices/<dev_id>", methods=["DELETE"])
def delete_device(dev_id):
    save_devices([d for d in load_devices() if d["id"] != dev_id])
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
    return jsonify(run_ssh(device, (request.get_json() or {}).get("command", "")))


@app.route("/api/devices/<dev_id>/exec_stream", methods=["POST"])
def exec_stream(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    cmd = (request.get_json() or {}).get("command", "")

    def generate():
        client = None
        try:
            client = get_ssh_client(device, timeout=8)
            chan = client.get_transport().open_session()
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


@app.route("/api/devices/<dev_id>/term/start", methods=["POST"])
def term_start(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    body = request.get_json() or {}
    try:
        client = get_ssh_client(device, timeout=8)
        channel = client.invoke_shell(
            term="xterm-256color",
            width=int(body.get("cols", 100)),
            height=int(body.get("rows", 30)),
        )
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
    try:
        sess["channel"].send((request.get_json() or {}).get("data", ""))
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
