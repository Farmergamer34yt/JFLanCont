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


def is_online(ip, port=22, timeout=1.0):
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
<title>JFLanCont - LAN Node Controller</title>
<style>
  body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
  h1 { margin-top: 0; font-size: 1.5rem; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); gap: 16px; margin-top: 20px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .badge { padding: 3px 10px; border-radius: 999px; font-size: 0.75rem; font-weight: 600; }
  .on { background: #14532d; color: #86efac; }
  .off { background: #7f1d1d; color: #fca5a5; }
  input, select, button { background: #0f172a; color: #e2e8f0; border: 1px solid #475569; border-radius: 6px; padding: 8px; font-size: 0.9rem; }
  button { cursor: pointer; font-weight: 600; }
  button:hover { background: #334155; }
  .btn-wake { background: #15803d; border-color: #16a34a; }
  .btn-off { background: #b91c1c; border-color: #dc2626; }
  .btn-ai { background: #2563eb; border-color: #3b82f6; }
  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 8px; background: #1e293b; padding: 16px; border-radius: 10px; border: 1px solid #334155; }
  pre { background: #020617; padding: 10px; border-radius: 6px; overflow-x: auto; font-size: 0.8rem; max-height: 180px; white-space: pre-wrap; }
  .cmd-bar { display: flex; gap: 6px; margin-top: 10px; }
  .cmd-bar input { flex: 1; }
</style>
</head>
<body>
  <h1>JFLanCont</h1>

  <form id="addForm" class="form-grid">
    <input name="name" placeholder="PC Name (e.g. Gaming PC)" required>
    <input name="ip" placeholder="IP (e.g. 192.168.1.55)" required>
    <input name="mac" placeholder="MAC (AA:BB:CC:DD:EE:FF)" required>
    <select name="os">
      <option value="windows">Windows</option>
      <option value="linux">Linux</option>
    </select>
    <input name="ssh_user" placeholder="SSH Username" required>
    <input name="ssh_pass" type="password" placeholder="SSH Password" required>
    <input name="ai_cmd" placeholder="Quick AI Cmd (e.g. ollama serve)">
    <button type="submit" class="btn-ai">+ Add Computer</button>
  </form>

  <div id="devices" class="grid"></div>

<script>
async function load() {
  const res = await fetch('/api/devices');
  const list = await res.json();
  const container = document.getElementById('devices');
  container.innerHTML = '';
  for (const d of list) {
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <div class="row">
        <strong>${d.name}</strong>
        <span class="badge ${d.online ? 'on' : 'off'}">${d.online ? 'ONLINE' : 'OFFLINE'}</span>
      </div>
      <div style="font-size:0.82rem;color:#94a3b8;margin:6px 0 12px;">
        ${d.ip} &bull; ${d.mac} &bull; ${d.os.toUpperCase()}
      </div>
      <div class="row">
        <button class="btn-wake" onclick="action('${d.id}','wake')">Wake</button>
        <button class="btn-off" onclick="action('${d.id}','shutdown')">Shut Down</button>
        ${d.ai_cmd ? `<button class="btn-ai" onclick="runCmd('${d.id}', ${JSON.stringify(d.ai_cmd)})">Start AI</button>` : ''}
        <button onclick="delDevice('${d.id}')">Remove</button>
      </div>
      <div class="cmd-bar">
        <input id="cmd-${d.id}" placeholder="Send shell command...">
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
  out.textContent = 'Running ' + type + '...';
  const res = await fetch(`/api/devices/${id}/${type}`, { method: 'POST' });
  out.textContent = JSON.stringify(await res.json(), null, 2);
}

async function runCmd(id, preset) {
  const out = document.getElementById('out-' + id);
  const cmd = preset || document.getElementById('cmd-' + id).value;
  if (!cmd) return;
  out.textContent = '> ' + cmd + '\\nRunning...';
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
    return render_template_string(HTML)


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