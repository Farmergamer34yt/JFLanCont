import json
import os
import socket
import uuid
from flask import Flask, jsonify, render_template_string, request
import paramiko
from wakeonlan import send_magic_packet

app = Flask(__name__)
DATA_FILE = "/data/devices.json"
PORT = int(os.environ.get("PORT", 47291))


def load_devices():
    if not os.path.exists(DATA_FILE):
        return []
    with open(DATA_FILE, "r") as f:
        return json.load(f)


def save_devices(devices):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w") as f:
        json.dump(devices, f, indent=2)


def is_online(ip, port=22, timeout=0.8):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def run_ssh(device, command):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=device["ip"],
            port=int(device.get("ssh_port", 22)),
            username=device["ssh_user"],
            password=device["ssh_pass"],
            timeout=6,
        )
        _, stdout, stderr = client.exec_command(command, timeout=30)
        out = stdout.read().decode("utf-8", errors="replace").strip()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        return {"ok": True, "stdout": out, "stderr": err}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        client.close()


HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>JFLanCont • LAN Node Controller</title>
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
    padding: 18px 28px; border-bottom: 1px solid var(--border);
    background: rgba(17, 24, 39, 0.85); backdrop-filter: blur(10px);
    position: sticky; top: 0; z-index: 20;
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
  .nav-actions { display: flex; gap: 10px; align-items: center; }
  main { max-width: 1280px; margin: 0 auto; padding: 24px; }
  .stats { display: flex; gap: 14px; margin-bottom: 20px; flex-wrap: wrap; }
  .stat-pill {
    background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 16px; font-size: 0.85rem; color: var(--muted);
  }
  .stat-pill strong { color: var(--text); font-size: 1rem; margin-right: 4px; }
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 18px; margin-bottom: 22px; box-shadow: 0 10px 30px rgba(0,0,0,0.25);
  }
  .panel-title { font-size: 0.92rem; font-weight: 600; color: var(--accent); margin: 0 0 12px; text-transform: uppercase; letter-spacing: 0.05em; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px; }
  input, select, button {
    background: #0b1120; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 9px 12px; font-size: 0.88rem; transition: 0.15s ease;
  }
  input:focus, select:focus { outline: none; border-color: var(--accent); }
  button { cursor: pointer; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; gap: 6px; }
  button:hover { border-color: #475569; background: var(--surface-2); }
  .btn-primary { background: linear-gradient(135deg, #0284c7, #2563eb); border: none; color: #fff; }
  .btn-primary:hover { filter: brightness(1.1); }
  .btn-wake { background: rgba(34, 197, 94, 0.15); border-color: rgba(34, 197, 94, 0.4); color: #86efac; }
  .btn-wake:hover { background: rgba(34, 197, 94, 0.25); }
  .btn-off { background: rgba(239, 68, 68, 0.15); border-color: rgba(239, 68, 68, 0.4); color: #fca5a5; }
  .btn-off:hover { background: rgba(239, 68, 68, 0.25); }
  .btn-ai { background: rgba(56, 189, 248, 0.15); border-color: rgba(56, 189, 248, 0.4); color: #7dd3fc; }
  .btn-ai:hover { background: rgba(56, 189, 248, 0.25); }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(365px, 1fr)); gap: 18px; }
  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 18px; display: flex; flex-direction: column; gap: 12px;
    transition: transform 0.15s ease, border-color 0.15s ease;
  }
  .card:hover { border-color: #3b4f6b; transform: translateY(-2px); }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.74rem; font-weight: 700;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; }
  .on { background: rgba(34, 197, 94, 0.15); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.3); }
  .on .dot { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .off { background: rgba(239, 68, 68, 0.12); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.28); }
  .off .dot { background: var(--red); }
  .meta { font-size: 0.8rem; color: var(--muted); font-family: ui-monospace, monospace; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; }
  .chip {
    font-size: 0.74rem; padding: 4px 9px; border-radius: 6px;
    background: #0b1120; border: 1px solid var(--border); color: var(--muted);
  }
  .chip:hover { color: var(--text); border-color: var(--accent); }
  .cmd-bar { display: flex; gap: 6px; }
  .cmd-bar input { flex: 1; font-family: ui-monospace, monospace; font-size: 0.82rem; }
  pre {
    background: #050810; border: 1px solid #1e293b; padding: 10px 12px;
    border-radius: 8px; overflow-x: auto; font-size: 0.78rem; max-height: 160px;
    white-space: pre-wrap; margin: 0; color: #cbd5e1; font-family: ui-monospace, monospace;
  }
  /* Modal */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; background: rgba(2, 6, 23, 0.8);
    backdrop-filter: blur(4px); z-index: 50; place-items: center; padding: 20px;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    background: var(--surface); border: 1px solid var(--border); border-radius: 16px;
    max-width: 760px; width: 100%; max-height: 85vh; overflow-y: auto; padding: 24px;
  }
  .modal h2 { margin-top: 0; color: var(--accent); }
  .modal h3 { margin: 18px 0 6px; font-size: 1rem; color: #e2e8f0; }
  .modal p, .modal li { font-size: 0.88rem; color: var(--muted); line-height: 1.55; }
  .code-box {
    background: #050810; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; font-family: ui-monospace, monospace; font-size: 0.8rem;
    color: #7dd3fc; overflow-x: auto; margin: 6px 0;
  }
</style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="logo">JF</div>
      <div>
        <h1>JFLanCont</h1>
        <span>LAN Node &amp; AI Compute Controller</span>
      </div>
    </div>
    <div class="nav-actions">
      <button onclick="load()">↻ Refresh</button>
      <button class="btn-ai" onclick="toggleDocs(true)">📘 Docs &amp; Setup Guide</button>
    </div>
  </header>

  <main>
    <div class="stats" id="statsBar"></div>

    <div class="panel">
      <div class="panel-title">+ Register Network Node</div>
      <form id="addForm" class="form-grid">
        <input name="name" placeholder="Name (e.g. Desktop-RTX)" required>
        <input name="ip" placeholder="IP (e.g. 192.168.1.55)" required>
        <input name="mac" placeholder="MAC (AA:BB:CC:DD:EE:FF)" required>
        <select name="os">
          <option value="windows">Windows</option>
          <option value="linux">Linux</option>
        </select>
        <input name="ssh_user" placeholder="SSH Username" required>
        <input name="ssh_pass" type="password" placeholder="SSH Password" required>
        <input name="ai_cmd" placeholder="Start AI Cmd (optional)">
        <button type="submit" class="btn-primary">Add Node</button>
      </form>
    </div>

    <div id="devices" class="grid"></div>
  </main>

  <!-- Built-in Documentation Modal -->
  <div id="docsModal" class="modal-backdrop" onclick="if(event.target===this)toggleDocs(false)">
    <div class="modal">
      <div class="row">
        <h2>📘 JFLanCont Setup &amp; API Docs</h2>
        <button onclick="toggleDocs(false)">✕ Close</button>
      </div>
      <p><strong>Can Serverdog turn my PC on and off at will?</strong> Yes. Wake-on-LAN sends a Layer-2 magic packet over Ethernet to cold-boot your PC from S5 power-off, and SSH executes remote shutdown or AI startup commands.</p>

      <h3>1. Prepare a Windows Target PC (PowerShell as Admin)</h3>
      <div class="code-box">Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic</div>
      <p>Also enable <strong>Wake on LAN / Power on by PCI-E</strong> in your motherboard BIOS, and enable <em>Allow this device to wake the computer</em> under your Ethernet adapter's Power Management tab in Device Manager.</p>

      <h3>2. Recommended "Start AI" Command for Windows (Ollama)</h3>
      <p>Set <code>OLLAMA_HOST=0.0.0.0</code> in Windows Environment Variables, then use this detached command so SSH returns immediately:</p>
      <div class="code-box">powershell -Command "Start-Process ollama -ArgumentList 'serve' -WindowStyle Hidden"</div>

      <h3>3. Control Nodes From Your Server AI (Open WebUI / Scripts)</h3>
      <p>Any AI tool or script on your ZimaOS server can control registered nodes via HTTP POST using the <strong>Node ID</strong> shown on each card:</p>
      <div class="code-box">POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/wake
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/shutdown
POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/exec  {"command": "nvidia-smi"}</div>
    </div>
  </div>

<script>
function toggleDocs(open) {
  document.getElementById('docsModal').classList.toggle('open', open);
}

async function load() {
  const res = await fetch('/api/devices');
  const list = await res.json();
  const onlineCount = list.filter(d => d.online).length;
  document.getElementById('statsBar').innerHTML = `
    <div class="stat-pill"><strong>${list.length}</strong> Registered Nodes</div>
    <div class="stat-pill"><strong style="color:#86efac">${onlineCount}</strong> Online</div>
    <div class="stat-pill"><strong style="color:#fca5a5">${list.length - onlineCount}</strong> Offline</div>
  `;

  const container = document.getElementById('devices');
  container.innerHTML = '';
  for (const d of list) {
    const presets = d.os === 'windows'
      ? [
          ['GPU Status', 'nvidia-smi'],
          ['Host Info', 'hostname && systeminfo | findstr /B /C:"OS Name"'],
          ['Sleep PC', 'rundll32.exe powrprof.dll,SetSuspendState 0,1,0']
        ]
      : [
          ['GPU Status', 'nvidia-smi'],
          ['Uptime', 'uptime'],
          ['Reboot', 'sudo -n reboot']
        ];

    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <div class="row">
        <div>
          <strong style="font-size:1.05rem">${d.name}</strong>
          <span style="font-size:0.72rem;color:#64748b;margin-left:6px">#${d.id}</span>
        </div>
        <span class="badge ${d.online ? 'on' : 'off'}"><span class="dot"></span>${d.online ? 'ONLINE' : 'OFFLINE'}</span>
      </div>
      <div class="meta">${d.ip} • ${d.mac} • ${d.os.toUpperCase()}</div>
      <div class="row">
        <button class="btn-wake" onclick="action('${d.id}','wake')">⚡ Wake</button>
        <button class="btn-off" onclick="action('${d.id}','shutdown')">⏻ Shut Down</button>
        ${d.ai_cmd ? `<button class="btn-ai" onclick="runCmd('${d.id}',${JSON.stringify(d.ai_cmd)})">🤖 Start AI</button>` : ''}
        <button onclick="delDevice('${d.id}')" title="Remove node">🗑</button>
      </div>
      <div class="chips">
        ${presets.map(([label, cmd]) => `<button class="chip" onclick="runCmd('${d.id}', ${JSON.stringify(cmd)})">${label}</button>`).join('')}
      </div>
      <div class="cmd-bar">
        <input id="cmd-${d.id}" placeholder="Run command on ${d.name}..." onkeydown="if(event.key==='Enter')runCmd('${d.id}')">
        <button onclick="runCmd('${d.id}')">Run</button>
      </div>
      <pre id="out-${d.id}">Ready.</pre>
    `;
    container.appendChild(card);
  }
}

document.getElementById('addForm').onsubmit = async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  await fetch('/api/devices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
  e.target.reset();
  load();
};

async function action(id, type) {
  const out = document.getElementById('out-' + id);
  out.textContent = 'Executing ' + type + '...';
  const res = await fetch(`/api/devices/${id}/${type}`, { method: 'POST' });
  const data = await res.json();
  out.textContent = data.message || data.stdout || data.error || JSON.stringify(data, null, 2);
  setTimeout(load, 2500);
}

async function runCmd(id, preset) {
  const out = document.getElementById('out-' + id);
  const input = document.getElementById('cmd-' + id);
  const cmd = preset || input.value;
  if (!cmd) return;
  out.textContent = '$ ' + cmd + '\\nRunning...';
  const res = await fetch(`/api/devices/${id}/exec`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ command: cmd })
  });
  const data = await res.json();
  out.textContent = data.ok ? (data.stdout || data.stderr || 'Done (no output).') : ('Error: ' + data.error);
}

async function delDevice(id) {
  await fetch('/api/devices/' + id, { method: 'DELETE' });
  load();
}

load();
setInterval(load, 15000);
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
        safe_list.append({
            "id": d["id"],
            "name": d["name"],
            "ip": d["ip"],
            "mac": d["mac"],
            "os": d.get("os", "windows"),
            "ai_cmd": d.get("ai_cmd", ""),
            "online": is_online(d["ip"], int(d.get("ssh_port", 22))),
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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
