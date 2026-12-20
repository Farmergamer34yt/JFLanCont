from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import queue
import re
import socket
import threading
import time
import uuid
from flask import Flask, Response, jsonify, render_template_string, request, send_file
import paramiko
import requests
from wakeonlan import send_magic_packet

app = Flask(__name__)
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DATA_FILE = os.path.join(DATA_DIR, "devices.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
PORT = int(os.environ.get("PORT", 47291))
HA_URL = os.environ.get("HA_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")

DATA_LOCK = threading.Lock()
TERM_SESSIONS = {}
TERM_LOCK = threading.Lock()

DEFAULT_SETTINGS = {
    "refresh_seconds": 15,
    "metrics_seconds": 20,
    "default_ssh_port": 22,
    "term_font_size": 14,
    "custom_snippets": [
        {"id": "snip1", "label": "System Uptime", "cmd": "uptime", "mode": "run", "os": "linux"},
        {"id": "snip2", "label": "Disk Usage", "cmd": "df -h", "mode": "run", "os": "linux"},
        {"id": "snip3", "label": "Docker PS", "cmd": "docker ps --format \"table {{.Names}}\\t{{.Status}}\\t{{.Ports}}\"", "mode": "run", "os": "linux"},
        {"id": "snip4", "label": "Docker Logs …", "cmd": "docker logs -f --tail 50 ", "mode": "fill", "os": "linux"},
        {"id": "snip5", "label": "Top Processes", "cmd": "powershell -Command \"Get-Process | Sort-Object CPU -Desc | Select-Object -First 10 Name,Id,CPU,WorkingSet | Format-Table -AutoSize\"", "mode": "run", "os": "windows"},
        {"id": "snip6", "label": "Taskkill …", "cmd": "taskkill /F /IM ", "mode": "fill", "os": "windows"},
        {"id": "snip7", "label": "Network Ports", "cmd": "netstat -ano", "mode": "run", "os": "windows"},
        {"id": "snip8", "label": "GPU Status", "cmd": "nvidia-smi", "mode": "run", "os": "all"},
        {"id": "snip9", "label": "Ping Host …", "cmd": "ping ", "mode": "fill", "os": "all"},
    ],
}


def load_json(path, default):
    with DATA_LOCK:
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default


def save_json(path, data):
    with DATA_LOCK:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, path)


def load_devices():
    return load_json(DATA_FILE, [])


def save_devices(devices):
    save_json(DATA_FILE, devices)


def load_settings():
    saved = load_json(SETTINGS_FILE, {})
    merged = dict(DEFAULT_SETTINGS)
    if isinstance(saved, dict):
        merged.update(saved)
    if not isinstance(merged.get("custom_snippets"), list):
        merged["custom_snippets"] = list(DEFAULT_SETTINGS["custom_snippets"])
    return merged


def save_settings(settings):
    save_json(SETTINGS_FILE, settings)


def probe_node(ip, port=22, timeout=0.8):
    start = time.perf_counter()
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            ms = round((time.perf_counter() - start) * 1000, 1)
            return True, ms
    except OSError:
        return False, None


def ha_switch(entity_id, action):
    """Calls Home Assistant to turn_on or turn_off a smart plug."""
    if not HA_URL or not HA_TOKEN:
        raise ValueError("HA_URL and HA_TOKEN environment variables are not set.")
    url = f"{HA_URL}/api/services/switch/{action}"
    headers = {
        "Authorization": f"Bearer {HA_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, json={"entity_id": entity_id}, timeout=10)
    resp.raise_for_status()


def wait_for_offline_then_cut_plug(device):
    """Polls until the node stops responding on SSH, waits a safety buffer, then cuts the smart plug."""
    entity_id = (device.get("ha_entity_id") or "").strip()
    if not entity_id:
        return
    ip = device["ip"]
    port = int(device.get("ssh_port", 22))
    extra_delay = int(device.get("plug_cutoff_delay") or 15)
    max_wait = 120  # seconds max to wait for OS shutdown

    # Give the OS a moment to start shutting down
    time.sleep(5)
    deadline = time.time() + max_wait
    while time.time() < deadline:
        online, _ = probe_node(ip, port, timeout=1.0)
        if not online:
            break
        time.sleep(3)

    # Extra buffer after SSH drops so PSU/SD card finishes power-off cleanly
    time.sleep(extra_delay)
    try:
        ha_switch(entity_id, "turn_off")
    except Exception as e:
        print(f"[JFLanCont] Failed to turn off {entity_id}: {e}")


def get_ssh_client(device, timeout=8):
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(
        hostname=device["ip"],
        port=int(device.get("ssh_port", 22)),
        username=device["ssh_user"],
        password=device.get("ssh_pass", ""),
        timeout=timeout,
        allow_agent=False,
        look_for_keys=False,
    )
    return client


def run_ssh(device, command, timeout=30):
    client = None
    try:
        client = get_ssh_client(device, timeout=6)
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode("utf-8", errors="replace").strip()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        return {"ok": True, "stdout": out, "stderr": err}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if client:
            client.close()


def fetch_node_metrics(device):
    """Collect lightweight live telemetry (CPU, RAM, Disk, Uptime) over SSH."""
    os_type = (device.get("os") or "linux").lower()
    if os_type == "windows":
        ps_cmd = (
            "powershell -NoProfile -Command \""
            "$cpu=(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average; "
            "$os=Get-CimInstance Win32_OperatingSystem; "
            "$ramPct=[math]::Round((($os.TotalVisibleMemorySize-$os.FreePhysicalMemory)/$os.TotalVisibleMemorySize)*100,1); "
            "$ramUsed=[math]::Round(($os.TotalVisibleMemorySize-$os.FreePhysicalMemory)/1048576,1); "
            "$ramTot=[math]::Round($os.TotalVisibleMemorySize/1048576,1); "
            "$d=Get-CimInstance Win32_LogicalDisk -Filter 'DeviceID=\\\"C:\\\"'; "
            "$diskPct=if($d){[math]::Round((($d.Size-$d.FreeSpace)/$d.Size)*100,1)}else{0}; "
            "$up=(Get-Date)-$os.LastBootUpTime; "
            "$upStr='{0}d {1}h {2}m' -f $up.Days,$up.Hours,$up.Minutes; "
            "@{cpu=$cpu;ram_pct=$ramPct;ram_used=$ramUsed;ram_total=$ramTot;disk_pct=$diskPct;uptime=$upStr} | ConvertTo-Json -Compress\""
        )
        res = run_ssh(device, ps_cmd, timeout=8)
        if not res["ok"]:
            return {"ok": False, "error": res.get("error", "SSH error")}
        try:
            data = json.loads(res["stdout"].splitlines()[-1])
            return {
                "ok": True,
                "cpu": round(float(data.get("cpu") or 0), 1),
                "ram_pct": round(float(data.get("ram_pct") or 0), 1),
                "ram_text": f"{data.get('ram_used', 0)} / {data.get('ram_total', 0)} GB",
                "disk_pct": round(float(data.get("disk_pct") or 0), 1),
                "uptime": data.get("uptime", "—"),
            }
        except Exception as e:
            return {"ok": False, "error": f"Parse error: {e}"}
    else:
        sh_cmd = (
            "sh -c '"
            "CPU=$(top -bn1 | awk \"/Cpu\\(s\\)/{print 100-\\$8; exit}\"); "
            "MEM=$(free -m | awk \"/Mem:/{printf \\\"%.1f|%.1f|%.1f\\\", (\\$3/\\$2)*100, \\$3/1024, \\$2/1024}\"); "
            "DISK=$(df -P / | awk \"NR==2{gsub(/%/,\\\"\\\",\\$5); print \\$5}\"); "
            "UP=$(uptime -p 2>/dev/null | sed \"s/^up //\" || uptime | awk -F\"up \" \"{print \\$2}\" | cut -d\",\" -f1); "
            "echo \"${CPU:-0}|${MEM:-0|0|0}|${DISK:-0}|${UP:--}\"'"
        )
        res = run_ssh(device, sh_cmd, timeout=8)
        if not res["ok"]:
            return {"ok": False, "error": res.get("error", "SSH error")}
        try:
            parts = res["stdout"].splitlines()[-1].split("|")
            return {
                "ok": True,
                "cpu": round(float(parts[0] or 0), 1),
                "ram_pct": round(float(parts[1] or 0), 1),
                "ram_text": f"{parts[2]} / {parts[3]} GB",
                "disk_pct": round(float(parts[4] or 0), 1),
                "uptime": parts[5].strip() if len(parts) > 5 else "—",
            }
        except Exception as e:
            return {"ok": False, "error": f"Parse error: {e}"}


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
    --bg: #050811;
    --surface: rgba(15, 23, 42, 0.78);
    --surface-solid: #0f172a;
    --surface-2: #1e293b;
    --surface-3: #090e1a;
    --border: rgba(148, 163, 184, 0.14);
    --border-strong: rgba(148, 163, 184, 0.26);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --dim: #64748b;
    --accent: #38bdf8;
    --accent-2: #818cf8;
    --green: #22c55e;
    --red: #ef4444;
    --amber: #f59e0b;
    --purple: #c084fc;
    --radius: 14px;
  }
  * { box-sizing: border-box; }
  body {
    font-family: 'Inter', system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
    background:
      radial-gradient(900px 500px at 88% -10%, rgba(56, 189, 248, 0.14), transparent 60%),
      radial-gradient(700px 450px at 10% 10%, rgba(129, 140, 248, 0.10), transparent 55%),
      var(--bg);
    color: var(--text);
    margin: 0;
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    -webkit-font-smoothing: antialiased;
    x-overflow: none;
  }

  /* Header */
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    padding: 12px 26px; border-bottom: 1px solid var(--border);
    background: rgba(7, 11, 20, 0.82); backdrop-filter: blur(16px);
    position: sticky; top: 0; z-index: 30; gap: 14px;
  }
  .brand { display: flex; align-items: center; gap: 12px; }
  .logo {
    width: 36px; height: 36px; border-radius: 10px;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    display: grid; place-items: center; font-weight: 800; color: #050811; font-size: 0.95rem;
    box-shadow: 0 0 24px rgba(56, 189, 248, 0.35);
  }
  .brand h1 { margin: 0; font-size: 1.08rem; letter-spacing: -0.02em; font-weight: 700; }
  .brand span { font-size: 0.74rem; color: var(--muted); }
  .tabs {
    display: flex; gap: 4px; background: var(--surface-3); padding: 4px;
    border-radius: 10px; border: 1px solid var(--border);
  }
  .tab-btn {
    background: transparent; border: 1px solid transparent; color: var(--muted);
    padding: 6px 14px; border-radius: 7px; font-size: 0.82rem; font-weight: 600; cursor: pointer;
  }
  .tab-btn:hover { color: var(--text); background: rgba(255,255,255,0.04); }
  .tab-btn.active {
    background: rgba(56, 189, 248, 0.14); color: #e0f2fe;
    border-color: rgba(56, 189, 248, 0.32);
  }
  .nav-actions { display: flex; gap: 8px; align-items: center; }

  main { max-width: 1440px; width: 100%; margin: 0 auto; padding: 20px 24px 36px; flex: 1; }
  .view { display: none; animation: fadeIn 0.16s ease; }
  .view.active { display: block; }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(3px); } to { opacity: 1; transform: translateY(0); } }

  /* Controls */
  input, select, button, textarea {
    background: var(--surface-3); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px 12px; font-size: 0.83rem; transition: 0.15s ease;
    font-family: inherit;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.15); }
  button { cursor: pointer; font-weight: 600; display: inline-flex; align-items: center; justify-content: center; gap: 6px; }
  button:hover { border-color: var(--border-strong); background: var(--surface-2); }
  .btn-primary { background: linear-gradient(135deg, #0284c7, #4f46e5); border: none; color: #fff; }
  .btn-primary:hover { filter: brightness(1.12); background: linear-gradient(135deg, #0284c7, #4f46e5); }
  .btn-wake { background: rgba(34, 197, 94, 0.12); border-color: rgba(34, 197, 94, 0.34); color: #86efac; }
  .btn-wake:hover { background: rgba(34, 197, 94, 0.22); }
  .btn-warn { background: rgba(245, 158, 11, 0.12); border-color: rgba(245, 158, 11, 0.34); color: #fcd34d; }
  .btn-warn:hover { background: rgba(245, 158, 11, 0.22); }
  .btn-off { background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.34); color: #fca5a5; }
  .btn-off:hover { background: rgba(239, 68, 68, 0.22); }
  .btn-accent { background: rgba(56, 189, 248, 0.12); border-color: rgba(56, 189, 248, 0.34); color: #7dd3fc; }
  .btn-accent:hover { background: rgba(56, 189, 248, 0.22); }
  .btn-term { background: rgba(192, 132, 252, 0.12); border-color: rgba(192, 132, 252, 0.34); color: #e9d5ff; }
  .btn-term:hover { background: rgba(192, 132, 252, 0.22); }
  .btn-icon { padding: 7px 9px; }

  /* Live Data Windows: Top Telemetry Strip */
  .telemetry-strip {
    display: grid; grid-template-columns: repeat(4, minmax(180px, 1fr)); gap: 14px; margin-bottom: 18px;
  }
  @media (max-width: 960px) { .telemetry-strip { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 560px) { .telemetry-strip { grid-template-columns: 1fr; } }
  .kpi-card {
    background: var(--surface); backdrop-filter: blur(12px);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 14px 16px; display: flex; flex-direction: column; gap: 6px;
    position: relative; overflow: hidden;
  }
  .kpi-label { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); font-weight: 600; display: flex; justify-content: space-between; align-items: center; }
  .kpi-value { font-size: 1.55rem; font-weight: 700; letter-spacing: -0.03em; display: flex; align-items: baseline; gap: 8px; }
  .kpi-sub { font-size: 0.75rem; color: var(--dim); }
  .sparkline { width: 100%; height: 28px; display: block; margin-top: 2px; }

  /* Toolbar */
  .toolbar { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 16px; }
  .toolbar-left, .toolbar-right { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }

  /* Node Grid & Cards */
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(430px, 1fr)); gap: 18px; }
  @media (max-width: 520px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: var(--surface); backdrop-filter: blur(12px);
    border: 1px solid var(--border); border-radius: var(--radius);
    padding: 18px; display: flex; flex-direction: column; gap: 12px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
    transition: border-color 0.18s ease, transform 0.18s ease;
  }
  .card:hover { border-color: rgba(56, 189, 248, 0.32); }
  .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.71rem; font-weight: 700; letter-spacing: 0.02em;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; }
  .on { background: rgba(34, 197, 94, 0.14); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.3); }
  .on .dot { background: var(--green); box-shadow: 0 0 8px var(--green); }
  .off { background: rgba(239, 68, 68, 0.12); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.28); }
  .off .dot { background: var(--red); }
  .meta { font-size: 0.76rem; color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }

  /* Per-Node Live Metrics Window */
  .metrics-box {
    background: rgba(5, 8, 17, 0.65); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px;
  }
  .metric-item { display: flex; flex-direction: column; gap: 4px; }
  .metric-head { display: flex; justify-content: space-between; font-size: 0.71rem; color: var(--muted); }
  .metric-head strong { color: var(--text); font-family: ui-monospace, monospace; }
  .bar-track { height: 5px; background: rgba(148, 163, 184, 0.14); border-radius: 999px; overflow: hidden; }
  .bar-fill { height: 100%; border-radius: 999px; transition: width 0.4s ease; }
  .bar-cpu { background: linear-gradient(90deg, #38bdf8, #818cf8); }
  .bar-ram { background: linear-gradient(90deg, #a855f7, #ec4899); }
  .bar-disk { background: linear-gradient(90deg, #22c55e, #10b981); }
  .bar-high { background: linear-gradient(90deg, #f59e0b, #ef4444); }
  .metrics-footer {
    grid-column: 1 / -1; display: flex; justify-content: space-between; align-items: center;
    font-size: 0.71rem; color: var(--dim); border-top: 1px solid rgba(148,163,184,0.08); padding-top: 6px; margin-top: 2px;
  }

  /* Snippets & Command Bar */
  .chip-label { font-size: 0.66rem; text-transform: uppercase; letter-spacing: 0.07em; color: var(--dim); margin-bottom: -6px; font-weight: 700; }
  .chips { display: flex; gap: 5px; flex-wrap: wrap; }
  .chip {
    font-size: 0.72rem; padding: 4px 8px; border-radius: 6px;
    background: var(--surface-3); border: 1px solid var(--border); color: var(--muted);
  }
  .chip:hover { color: var(--text); border-color: var(--accent); }
  .chip-fill { border-style: dashed; border-color: rgba(56, 189, 248, 0.38); color: #7dd3fc; }
  .chip-fill:hover { background: rgba(56, 189, 248, 0.14); border-style: solid; }
  .cmd-bar { display: flex; gap: 6px; }
  .cmd-bar input { flex: 1; font-family: ui-monospace, monospace; font-size: 0.8rem; }
  pre {
    background: #04070e; border: 1px solid var(--border); padding: 10px 12px;
    border-radius: 9px; overflow: auto; font-size: 0.76rem; max-height: 185px; min-height: 48px;
    white-space: pre-wrap; margin: 0; color: #cbd5e1; font-family: ui-monospace, monospace; line-height: 1.45;
  }

  /* Live Activity Feed Window */
  .activity-panel {
    margin-top: 20px; background: var(--surface); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 14px 16px;
  }
  .activity-log {
    max-height: 150px; overflow-y: auto; font-family: ui-monospace, monospace; font-size: 0.75rem;
    display: flex; flex-direction: column; gap: 4px; margin-top: 8px;
  }
  .log-entry { display: flex; gap: 10px; color: var(--muted); padding: 3px 6px; border-radius: 5px; background: rgba(5,8,17,0.5); }
  .log-time { color: var(--dim); flex-shrink: 0; }
  .log-ok { color: #86efac; }
  .log-err { color: #fca5a5; }
  .log-info { color: #7dd3fc; }

  /* Live Terminal Workspace */
  .term-shell {
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 16px; display: flex; flex-direction: column; gap: 10px; height: calc(100vh - 125px);
  }
  .term-toolbar { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; padding-bottom: 8px; border-bottom: 1px solid var(--border); }
  #xtermContainer { flex: 1; background: #04070e; border: 1px solid var(--border); border-radius: 10px; padding: 8px; overflow: hidden; }

  /* Docs & Settings Panels */
  .panel {
    background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 20px 22px; margin-bottom: 18px;
  }
  .panel h2 { margin: 0 0 10px; font-size: 1.05rem; color: var(--accent); display: flex; align-items: center; gap: 8px; }
  .panel h3 { margin: 16px 0 8px; font-size: 0.9rem; color: #e2e8f0; }
  .panel p, .panel li { font-size: 0.85rem; color: var(--muted); line-height: 1.65; }
  .panel code { background: rgba(56,189,248,0.1); color: #7dd3fc; padding: 1px 5px; border-radius: 4px; font-size: 0.8rem; }
  .docs-table { width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 0.82rem; }
  .docs-table th, .docs-table td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  .docs-table th { color: var(--text); font-weight: 600; background: rgba(5,8,17,0.4); }
  .docs-table td { color: var(--muted); }
  .code-wrap { position: relative; margin: 8px 0; }
  .code-box {
    background: #04070e; border: 1px solid var(--border); border-radius: 9px;
    padding: 12px 14px; font-family: ui-monospace, monospace; font-size: 0.78rem;
    color: #7dd3fc; overflow-x: auto; white-space: pre; line-height: 1.5;
  }
  .copy-btn { position: absolute; top: 8px; right: 8px; font-size: 0.71rem; padding: 4px 8px; }
  .settings-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; }
  .field { display: flex; flex-direction: column; gap: 5px; }
  .field label { font-size: 0.77rem; color: var(--muted); font-weight: 600; }
  .snip-row {
    display: flex; justify-content: space-between; align-items: center;
    padding: 8px 12px; background: var(--surface-3); border: 1px solid var(--border);
    border-radius: 8px; margin-bottom: 6px; gap: 10px; flex-wrap: wrap;
  }

  /* Modals */
  .modal-backdrop {
    display: none; position: fixed; inset: 0; background: rgba(2, 6, 23, 0.8);
    backdrop-filter: blur(6px); z-index: 50; place-items: center; padding: 18px;
  }
  .modal-backdrop.open { display: grid; }
  .modal {
    background: var(--surface-solid); border: 1px solid var(--border-strong); border-radius: 16px;
    max-width: 600px; width: 100%; max-height: 88vh; overflow-y: auto; padding: 22px;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
  }
  .modal-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 12px; }
  .modal-grid .full { grid-column: 1 / -1; }

  /* Toast */
  #toast {
    position: fixed; bottom: 22px; right: 22px; z-index: 80;
    background: var(--surface-solid); border: 1px solid var(--accent); color: #fff;
    padding: 10px 16px; border-radius: 10px; font-size: 0.83rem; font-weight: 600;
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
        <span>LAN Node, Telemetry &amp; Live SSH Controller</span>
      </div>
    </div>
    <div class="tabs">
      <button class="tab-btn active" onclick="switchTab('nodes', this)">Dashboard</button>
      <button class="tab-btn" onclick="switchTab('terminal', this)">Live Terminal</button>
      <button class="tab-btn" onclick="switchTab('docs', this)">Setup &amp; Docs</button>
      <button class="tab-btn" onclick="switchTab('settings', this)">Settings</button>
    </div>
    <div class="nav-actions">
      <button onclick="refreshAll(true)" title="Refresh status & telemetry">↻ Refresh</button>
      <button class="btn-primary" onclick="openNodeModal()">+ Add Node</button>
    </div>
  </header>

  <main>
    <!-- ==================== VIEW 1: NODES DASHBOARD ==================== -->
    <section id="view-nodes" class="view active">
      <div class="telemetry-strip">
        <div class="kpi-card">
          <div class="kpi-label"><span>Fleet Availability</span><span class="badge on" id="kpiHealthBadge"><span class="dot"></span>LIVE</span></div>
          <div class="kpi-value"><span id="kpiOnline">0</span><span style="font-size:0.9rem;color:var(--muted)">/ <span id="kpiTotal">0</span> online</span></div>
          <div class="kpi-sub" id="kpiOfflineText">0 nodes offline</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label"><span>Avg LAN Latency</span><span id="kpiLatencyRange" style="font-family:monospace"></span></div>
          <div class="kpi-value"><span id="kpiAvgLatency">—</span><span style="font-size:0.85rem;color:var(--muted)">ms</span></div>
          <svg class="sparkline" id="latencySpark" viewBox="0 0 160 28" preserveAspectRatio="none"></svg>
        </div>
        <div class="kpi-card">
          <div class="kpi-label"><span>Active SSH / Streams</span></div>
          <div class="kpi-value"><span id="kpiSessions">0</span><span style="font-size:0.85rem;color:var(--muted)">open</span></div>
          <div class="kpi-sub" id="kpiLastPoll">Last poll: —</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label"><span>Auto-Refresh</span><span id="kpiRefreshInterval" style="font-family:monospace">15s</span></div>
          <div class="kpi-value" style="font-size:1.15rem;margin-top:4px">
            <button class="btn-wake" style="width:100%" onclick="wakeAll()">⚡ Wake All Nodes</button>
          </div>
          <div class="kpi-sub">Sends WoL / Smart Plug wake to all nodes</div>
        </div>
      </div>

      <div class="toolbar">
        <div class="toolbar-left">
          <input id="nodeSearch" placeholder="Filter by name, IP, or OS..." oninput="renderDevices()" style="min-width:250px">
          <select id="statusFilter" onchange="renderDevices()">
            <option value="all">All Status</option>
            <option value="online">Online Only</option>
            <option value="offline">Offline Only</option>
          </select>
        </div>
        <div class="toolbar-right">
          <button class="btn-accent" onclick="pollAllMetrics()">📊 Poll Telemetry Now</button>
        </div>
      </div>

      <div id="devices" class="grid"></div>

      <div class="activity-panel">
        <div class="row">
          <strong style="font-size:0.84rem;color:var(--accent)">📡 Live Activity Feed</strong>
          <button class="chip" onclick="clearActivityLog()">Clear</button>
        </div>
        <div id="activityLog" class="activity-log"></div>
      </div>
    </section>

    <!-- ==================== VIEW 2: LIVE PTY TERMINAL ==================== -->
    <section id="view-terminal" class="view">
      <div class="term-shell">
        <div class="row">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <select id="termNodeSelect" style="min-width:230px"></select>
            <button class="btn-primary" onclick="connectSelectedTerminal()">Connect SSH</button>
            <button class="btn-off" onclick="disconnectTerminal()">Disconnect</button>
            <span id="termStatus" class="badge off"><span class="dot"></span>IDLE</span>
          </div>
          <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
            <button class="btn-accent" onclick="pasteToTerminal()" title="Paste from clipboard">📋 Paste</button>
            <button class="chip" onclick="sendTermRaw('\x03')">Ctrl+C</button>
            <button class="chip" onclick="sendTermRaw('\x0c')">Clear</button>
            <button class="chip" onclick="adjustFont(-1)">A-</button>
            <button class="chip" onclick="adjustFont(1)">A+</button>
          </div>
        </div>
        <div class="term-toolbar" id="termSnippets"></div>
        <div id="xtermContainer" title="Tip: Highlight to copy. Ctrl+V, Right-Click, or Paste button to paste."></div>
      </div>
    </section>

    <!-- ==================== VIEW 3: SETUP GUIDE & DOCS ==================== -->
    <section id="view-docs" class="view">
      <div class="panel">
        <h2>1. Windows Target Setup (OpenSSH Server)</h2>
        <p>Run the following commands once in <strong>PowerShell (Administrator)</strong> on any Windows 10/11 node to enable SSH access, live telemetry, and remote power control:</p>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22</div>
        </div>
        <h3>Optional: Set PowerShell as Default SSH Shell</h3>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">New-ItemProperty -Path "HKLM:\SOFTWARE\OpenSSH" -Name DefaultShell -Value "C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" -PropertyType String -Force</div>
        </div>
      </div>

      <div class="panel">
        <h2>2. Linux Target Setup (OpenSSH + Passwordless Shutdown)</h2>
        <p>Install and enable OpenSSH on Debian/Ubuntu-based hosts:</p>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">sudo apt update &amp;&amp; sudo apt install -y openssh-server ethtool
sudo systemctl enable --now ssh</div>
        </div>
        <h3>Allow Remote Shutdown &amp; Reboot Without Password Prompt</h3>
        <p>JFLanCont runs <code>sudo -n shutdown -h now</code> and <code>sudo -n reboot</code>. Grant your SSH user permission via <code>sudo visudo</code>:</p>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">your_username ALL=(ALL) NOPASSWD: /sbin/shutdown, /sbin/reboot</div>
        </div>
      </div>

      <div class="panel">
        <h2>3. Wake-on-LAN (WoL) Configuration</h2>
        <ul>
          <li><strong>BIOS / UEFI:</strong> Enable <em>Wake on LAN</em> / <em>Power on by PCI-E</em> and disable <em>ErP Ready</em> (ErP cuts standby NIC power).</li>
          <li><strong>Windows:</strong> Open <em>Device Manager</em> → Network Adapters → your NIC → <em>Power Management</em> → check <strong>Allow this device to wake the computer</strong> and <strong>Only allow a magic packet</strong>. Also disable <em>Fast Startup</em> in Control Panel → Power Options.</li>
          <li><strong>Linux:</strong> Enable WoL on your interface (e.g., <code>eth0</code>) with <code>sudo ethtool -s eth0 wol g</code>.</li>
          <li><strong>Docker Note:</strong> If running JFLanCont inside Docker, use <code>network_mode: host</code> so UDP broadcast magic packets reach your LAN subnet.</li>
        </ul>
      </div>

      <div class="panel">
        <h2>4. SFTP Path Examples &amp; Terminal Tips</h2>
        <table class="docs-table">
          <thead><tr><th>OS</th><th>Example SFTP Path</th><th>Notes</th></tr></thead>
          <tbody>
            <tr><td>Windows</td><td><code>C:/Users/alice/Desktop/file.txt</code></td><td>Use forward slashes <code>/</code> for reliable SFTP transfers.</td></tr>
            <tr><td>Linux</td><td><code>/home/alice/docker-compose.yml</code></td><td>Ensure the SSH user has read/write permissions on the target directory.</td></tr>
          </tbody>
        </table>
        <p><strong>Terminal Copy/Paste:</strong> Highlighting text inside the live terminal copies it automatically. Use <code>Ctrl+V</code>, right-click, or the <strong>Paste</strong> button to paste commands.</p>
      </div>

      <div class="panel">
        <h2>5. REST API Reference</h2>
        <p>Automate any registered node from scripts, Home Assistant, or cron using its 8-character <strong>Node ID</strong>:</p>
        <table class="docs-table">
          <thead><tr><th>Method</th><th>Endpoint</th><th>Description</th></tr></thead>
          <tbody>
            <tr><td><code>GET</code></td><td><code>/api/devices</code></td><td>List all nodes with live online status and TCP latency (ms).</td></tr>
            <tr><td><code>GET</code></td><td><code>/api/devices/&lt;ID&gt;/metrics</code></td><td>Fetch live CPU %, RAM, Disk %, and uptime via SSH.</td></tr>
            <tr><td><code>POST</code></td><td><code>/api/devices/&lt;ID&gt;/wake</code></td><td>Power on the node via WoL and/or Home Assistant Smart Plug.</td></tr>
            <tr><td><code>POST</code></td><td><code>/api/devices/&lt;ID&gt;/reboot</code></td><td>Reboot the target node over SSH.</td></tr>
            <tr><td><code>POST</code></td><td><code>/api/devices/&lt;ID&gt;/shutdown</code></td><td>Power off the target node over SSH (and cut Smart Plug once offline).</td></tr>
            <tr><td><code>POST</code></td><td><code>/api/devices/&lt;ID&gt;/exec</code></td><td>Run a command: <code>{"command": "uptime"}</code></td></tr>
          </tbody>
        </table>
        <div class="code-wrap">
          <button class="copy-btn" onclick="copyCode(this)">Copy</button>
          <div class="code-box">curl -X POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/wake
curl -X POST http://127.0.0.1:{{ port }}/api/devices/&lt;NODE_ID&gt;/exec \
  -H "Content-Type: application/json" \
  -d '{"command": "hostname"}'</div>
        </div>
      </div>
    </section>

    <!-- ==================== VIEW 4: SETTINGS ==================== -->
    <section id="view-settings" class="view">
      <div class="panel">
        <h2>General &amp; Polling Preferences</h2>
        <div class="settings-grid">
          <div class="field">
            <label>Status Auto-Refresh (seconds)</label>
            <input type="number" id="setRefresh" min="5" max="300">
          </div>
          <div class="field">
            <label>Telemetry Poll Interval (seconds)</label>
            <input type="number" id="setMetrics" min="10" max="600">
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
        <p><strong>Fill-In</strong> snippets insert a command prefix into the input bar or terminal without pressing Enter. <strong>Instant Run</strong> snippets execute immediately.</p>
        <div class="settings-grid" style="margin-bottom:12px">
          <input id="snipLabel" placeholder="Label (e.g. Restart Docker)">
          <input id="snipCmd" placeholder="Command (e.g. sudo systemctl restart docker)">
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
        <button class="btn-accent" onclick="addSnippet()" style="margin-bottom:14px">+ Add Snippet</button>
        <div id="snippetsList"></div>
      </div>

      <div class="panel">
        <h2>Backup &amp; Restore Nodes</h2>
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
          <button class="btn-accent" onclick="window.open('/api/backup/export','_blank')">⬇ Export devices.json</button>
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
        <div class="field"><label>Node Name</label><input name="name" placeholder="Workstation-01" required></div>
        <div class="field"><label>OS</label>
          <select name="os"><option value="windows">Windows</option><option value="linux">Linux</option></select>
        </div>
        <div class="field"><label>IP Address</label><input name="ip" placeholder="192.168.1.50" required></div>
        <div class="field"><label>MAC Address (for WoL)</label><input name="mac" placeholder="AA:BB:CC:DD:EE:FF"></div>
        <div class="field"><label>SSH Username</label><input name="ssh_user" placeholder="admin" required></div>
        <div class="field"><label>SSH Port</label><input name="ssh_port" type="number" value="22" required></div>
        <div class="field full"><label>SSH Password</label><input name="ssh_pass" type="password" id="nodePass" placeholder="Password (leave blank when editing to keep)"></div>
        <div class="field"><label>Power-On Method</label>
          <select name="power_method">
            <option value="wol">Wake-on-LAN (WoL)</option>
            <option value="smart_plug">Smart Plug (Home Assistant)</option>
            <option value="both">Smart Plug + WoL</option>
          </select>
        </div>
        <div class="field"><label>HA Smart Plug Entity ID (Optional)</label><input name="ha_entity_id" placeholder="switch.pc_plug"></div>
        <div class="field"><label>Plug Cutoff Delay After Offline (sec)</label><input name="plug_cutoff_delay" type="number" value="15" min="5" max="120"></div>
        <div class="field"><label>Custom Action Label (Optional)</label><input name="custom_cmd_label" placeholder="e.g. Start Service"></div>
        <div class="field full"><label>Custom Action Command (Optional)</label><input name="custom_cmd" placeholder="e.g. docker compose up -d"></div>
        <div class="full" style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px">
          <button type="button" onclick="toggleModal('nodeModal',false)">Cancel</button>
          <button type="submit" class="btn-primary">Save Node</button>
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
        <input id="sftpRemotePath" placeholder="Remote path (e.g. /home/user/file.txt or C:/Users/user/file.txt)" required>
        <button type="submit" class="btn-primary">⬆ Upload via SFTP</button>
      </form>
      <label style="font-size:0.8rem;color:var(--muted)">Download File from Remote Node</label>
      <div style="display:flex;gap:8px;margin-top:6px">
        <input id="sftpDownloadPath" style="flex:1" placeholder="Remote file path">
        <button class="btn-accent" onclick="downloadSftp()">⬇ Download</button>
      </div>
      <pre id="sftpOut" style="margin-top:12px">Ready.</pre>
    </div>
  </div>

  <!-- Manual Paste Fallback Modal -->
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
let metricsCache = {};
let latencyHistory = [];
let settingsCache = { refresh_seconds: 15, metrics_seconds: 20, default_ssh_port: 22, term_font_size: 14, custom_snippets: [] };
let refreshTimer = null;
let metricsTimer = null;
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
  if (name === 'terminal' && fitAddon) setTimeout(() => handleTermResize(), 60);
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
  logEvent('JFLanCont initialized', 'ok');
  await loadSettings();
  await loadDevices(true);
  pollAllMetrics();
  resetTimers();
}

function resetTimers() {
  if (refreshTimer) clearInterval(refreshTimer);
  if (metricsTimer) clearInterval(metricsTimer);
  const secs = Math.max(5, parseInt(settingsCache.refresh_seconds || 15, 10));
  const msecs = Math.max(10, parseInt(settingsCache.metrics_seconds || 20, 10));
  document.getElementById('kpiRefreshInterval').textContent = secs + 's';
  refreshTimer = setInterval(() => loadDevices(false), secs * 1000);
  metricsTimer = setInterval(() => pollAllMetrics(), msecs * 1000);
}

async function refreshAll(force = true) {
  await loadDevices(force);
  await pollAllMetrics();
}

async function loadSettings() {
  const res = await fetch('/api/settings');
  settingsCache = await res.json();
  document.getElementById('setRefresh').value = settingsCache.refresh_seconds || 15;
  document.getElementById('setMetrics').value = settingsCache.metrics_seconds || 20;
  document.getElementById('setSshPort').value = settingsCache.default_ssh_port || 22;
  document.getElementById('setFontSize').value = settingsCache.term_font_size || 14;
  renderSnippetsSettings();
  renderTermSnippets();
}

async function loadDevices(forceRender = false) {
  try {
    const res = await fetch('/api/devices');
    devicesCache = await res.json();
    updateTermNodeSelect();
    updateKpiStrip();

    const devicesEl = document.getElementById('devices');
    const isTypingInCard = document.activeElement && devicesEl.contains(document.activeElement) && document.activeElement.tagName === 'INPUT';
    const isStreaming = Object.keys(activeStreams).length > 0;
    if (forceRender || (!isTypingInCard && !isStreaming)) {
      renderDevices();
    }
  } catch (e) {
    logEvent('Failed to poll devices: ' + e.message, 'err');
  }
}

function updateKpiStrip() {
  const total = devicesCache.length;
  const onlineList = devicesCache.filter(d => d.online);
  const onlineCount = onlineList.length;
  document.getElementById('kpiOnline').textContent = onlineCount;
  document.getElementById('kpiTotal').textContent = total;
  document.getElementById('kpiOfflineText').textContent = `${total - onlineCount} node${total - onlineCount === 1 ? '' : 's'} offline`;
  document.getElementById('kpiLastPoll').textContent = 'Last poll: ' + new Date().toLocaleTimeString();
  document.getElementById('kpiSessions').textContent = Object.keys(activeStreams).length + (currentSid ? 1 : 0);

  const lats = onlineList.map(d => d.latency_ms).filter(v => typeof v === 'number');
  if (lats.length) {
    const avg = +(lats.reduce((a, b) => a + b, 0) / lats.length).toFixed(1);
    document.getElementById('kpiAvgLatency').textContent = avg;
    document.getElementById('kpiLatencyRange').textContent = `${Math.min(...lats)}–${Math.max(...lats)}ms`;
    latencyHistory.push(avg);
    if (latencyHistory.length > 24) latencyHistory.shift();
    drawSparkline('latencySpark', latencyHistory);
  } else {
    document.getElementById('kpiAvgLatency').textContent = '—';
    document.getElementById('kpiLatencyRange').textContent = '';
  }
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

async function pollAllMetrics() {
  const online = devicesCache.filter(d => d.online);
  await Promise.all(online.map(async (d) => {
    try {
      const res = await fetch(`/api/devices/${d.id}/metrics`);
      const data = await res.json();
      if (data.ok) {
        metricsCache[d.id] = data;
        updateCardMetricsDOM(d.id, data);
      }
    } catch (_) {}
  }));
}

function barClass(base, pct) {
  return pct >= 85 ? 'bar-fill bar-high' : `bar-fill ${base}`;
}

function updateCardMetricsDOM(devId, m) {
  const box = document.getElementById('metrics-' + devId);
  if (!box || !m) return;
  box.innerHTML = `
    <div class="metric-item">
      <div class="metric-head"><span>CPU</span><strong>${m.cpu}%</strong></div>
      <div class="bar-track"><div class="${barClass('bar-cpu', m.cpu)}" style="width:${Math.min(100, m.cpu)}%"></div></div>
    </div>
    <div class="metric-item">
      <div class="metric-head"><span>RAM</span><strong>${m.ram_pct}%</strong></div>
      <div class="bar-track"><div class="${barClass('bar-ram', m.ram_pct)}" style="width:${Math.min(100, m.ram_pct)}%"></div></div>
    </div>
    <div class="metric-item">
      <div class="metric-head"><span>DISK</span><strong>${m.disk_pct}%</strong></div>
      <div class="bar-track"><div class="${barClass('bar-disk', m.disk_pct)}" style="width:${Math.min(100, m.disk_pct)}%"></div></div>
    </div>
    <div class="metrics-footer">
      <span>RAM: ${esc(m.ram_text)}</span>
      <span>Up: ${esc(m.uptime)}</span>
    </div>
  `;
}

function renderDevices() {
  const q = (document.getElementById('nodeSearch').value || '').toLowerCase();
  const statusF = document.getElementById('statusFilter').value;
  const filtered = devicesCache.filter(d => {
    const matchText = d.name.toLowerCase().includes(q) || d.ip.includes(q) || (d.os || '').toLowerCase().includes(q);
    if (!matchText) return false;
    if (statusF === 'online') return d.online;
    if (statusF === 'offline') return !d.online;
    return true;
  });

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
    container.innerHTML = `<div class="panel" style="grid-column:1/-1;text-align:center;color:var(--muted)">No matching nodes. Click <strong>+ Add Node</strong> to register a host.</div>`;
    return;
  }

  for (const d of filtered) {
    const snips = (settingsCache.custom_snippets || []).filter(s => s.os === 'all' || s.os === d.os);
    const runSnips = snips.filter(s => s.mode === 'run');
    const fillSnips = snips.filter(s => s.mode === 'fill');
    const customCmd = d.custom_cmd || d.ai_cmd || '';
    const customLabel = d.custom_cmd_label || 'Run Action';

    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `
      <div class="row">
        <div>
          <strong style="font-size:1.02rem">${esc(d.name)}</strong>
          <span style="font-size:0.71rem;color:var(--dim);margin-left:6px">#${esc(d.id)}</span>
        </div>
        <span class="badge ${d.online ? 'on' : 'off'}">
          <span class="dot"></span>${d.online ? `ONLINE • ${d.latency_ms}ms` : 'OFFLINE'}
        </span>
      </div>
      <div class="meta">${esc(d.ip)}:${d.ssh_port || 22}${d.mac ? ' • ' + esc(d.mac) : ''} • ${esc((d.os || 'linux').toUpperCase())}${d.ha_entity_id ? ' • 🔌 ' + esc(d.ha_entity_id) : ''}</div>
      <div class="metrics-box" id="metrics-${esc(d.id)}">
        <div class="metrics-footer" style="border:none;padding:0;margin:0">
          <span>${d.online ? 'Waiting for telemetry…' : 'Node offline — telemetry paused'}</span>
          <span></span>
        </div>
      </div>
      <div class="row">
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <button class="btn-wake" onclick="action('${esc(d.id)}','wake')">⚡ Wake</button>
          <button class="btn-term" onclick="launchTerminalFor('${esc(d.id)}')">🖥 SSH</button>
          <button class="btn-warn" onclick="confirmAction('${esc(d.id)}','reboot','${esc(d.name)}')">↻ Reboot</button>
          <button class="btn-off" onclick="confirmAction('${esc(d.id)}','shutdown','${esc(d.name)}')">⏻ Off</button>
          ${customCmd ? `<button class="btn-accent" onclick="runCustomCmd('${esc(d.id)}')">▶ ${esc(customLabel)}</button>` : ''}
        </div>
        <div style="display:flex;gap:5px">
          <button class="btn-icon" onclick="openSftp('${esc(d.id)}')" title="SFTP File Transfer">📁</button>
          <button class="btn-icon" onclick="openNodeModal('${esc(d.id)}')" title="Edit Node">✏️</button>
          <button class="btn-icon" onclick="delDevice('${esc(d.id)}')" title="Delete Node">🗑</button>
        </div>
      </div>
      ${runSnips.length ? `<div class="chip-label">Instant Run</div><div class="chips">${runSnips.map(s => `<button class="chip" onclick="triggerNodeSnippet('${esc(d.id)}', '${esc(s.id)}')">${esc(s.label)}</button>`).join('')}</div>` : ''}
      ${fillSnips.length ? `<div class="chip-label">Type-For-Me Snippets</div><div class="chips">${fillSnips.map(s => `<button class="chip chip-fill" onclick="triggerNodeSnippet('${esc(d.id)}', '${esc(s.id)}')">${esc(s.label)}</button>`).join('')}</div>` : ''}
      <div class="cmd-bar">
        <input id="cmd-${esc(d.id)}" placeholder="Run SSH command (↑/↓ history)..." onkeydown="cmdKey(event, '${esc(d.id)}')">
        <button onclick="streamCmd('${esc(d.id)}')">Run</button>
        <button id="stop-${esc(d.id)}" class="btn-off" style="display:none" onclick="stopStream('${esc(d.id)}')">⏹</button>
      </div>
      <pre id="out-${esc(d.id)}">${esc(prevOut[d.id] || 'Ready.')}</pre>
    `;
    container.appendChild(card);
    if (prevCmd[d.id]) document.getElementById('cmd-' + d.id).value = prevCmd[d.id];
    if (d.online && metricsCache[d.id]) updateCardMetricsDOM(d.id, metricsCache[d.id]);
  }
}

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
  updateKpiStrip();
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
    delete activeStreams[id];
    stopBtn.style.display = 'none';
    updateKpiStrip();
  }
}

function stopStream(id) {
  if (activeStreams[id]) { activeStreams[id].abort(); delete activeStreams[id]; updateKpiStrip(); }
}

function confirmAction(id, type, name) {
  if (!confirm(`Are you sure you want to ${type.toUpperCase()} "${name}"?`)) return;
  action(id, type);
}

async function action(id, type) {
  const out = document.getElementById('out-' + id);
  if (out) out.textContent = `Executing ${type}...`;
  const res = await fetch(`/api/devices/${id}/${type}`, { method: 'POST' });
  const data = await res.json();
  if (out) out.textContent = data.message || data.stdout || data.error || 'Done.';
  toast(data.ok ? `${type.toUpperCase()} sent` : `Error: ${data.error}`);
  logEvent(`${type.toUpperCase()} #${id}: ${data.ok ? 'OK' : data.error}`, data.ok ? 'ok' : 'err');
  setTimeout(() => loadDevices(true), 2500);
}

async function wakeAll() {
  for (const d of devicesCache) {
    await fetch(`/api/devices/${d.id}/wake`, { method: 'POST' });
  }
  toast(`Wake signals sent to ${devicesCache.length} nodes`);
  logEvent(`Wake broadcast sent to ${devicesCache.length} nodes`, 'ok');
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
    document.getElementById('nodeModalTitle').textContent = '+ Register Network Node';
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
  const res = await fetch(id ? `/api/devices/${id}` : '/api/devices', {
    method: id ? 'PUT' : 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(data)
  });
  const out = await res.json();
  if (out.ok) {
    toggleModal('nodeModal', false);
    toast(id ? 'Node updated' : 'Node registered');
    logEvent(id ? `Updated node #${id}` : `Registered node ${data.name}`, 'ok');
    refreshAll(true);
  }
};

async function delDevice(id) {
  if (!confirm('Remove this node?')) return;
  await fetch('/api/devices/' + id, { method: 'DELETE' });
  toast('Node removed');
  logEvent(`Removed node #${id}`, 'info');
  loadDevices(true);
}

// ==================== LIVE INTERACTIVE PTY TERMINAL ====================
function updateTermNodeSelect() {
  const sel = document.getElementById('termNodeSelect');
  const prev = sel.value;
  sel.innerHTML = devicesCache.map(d => `<option value="${esc(d.id)}">${esc(d.name)} (${esc(d.ip)}) ${d.online ? '●' : '○'}</option>`).join('');
  if (prev && devicesCache.some(d => d.id === prev)) sel.value = prev;
}

function renderTermSnippets() {
  const snips = settingsCache.custom_snippets || [];
  document.getElementById('termSnippets').innerHTML =
    '<span style="font-size:0.71rem;color:var(--dim);margin-right:4px;font-weight:700">SNIPPETS:</span>' +
    snips.map((s, idx) =>
      `<button class="chip ${s.mode === 'fill' ? 'chip-fill' : ''}" onclick="triggerTermSnippet(${idx})">${esc(s.label)}</button>`
    ).join('');
}

function triggerTermSnippet(idx) {
  const s = (settingsCache.custom_snippets || [])[idx];
  if (!s) return;
  sendTermRaw(s.mode === 'run' ? s.cmd + '\r' : s.cmd);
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
    theme: { background: '#04070e', foreground: '#e2e8f0', cursor: '#38bdf8' }
  });
  fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(container);
  fitAddon.fit();
  term.focus();
  setTermBadge('CONNECTING', false);

  term.onSelectionChange(() => {
    const sel = term.getSelection();
    if (sel && navigator.clipboard) navigator.clipboard.writeText(sel).catch(() => {});
  });

  term.attachCustomKeyEventHandler((ev) => {
    if (ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'v') return false;
    if (ev.type === 'keydown' && (ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'c' && term.hasSelection()) {
      ev.preventDefault();
      if (navigator.clipboard) navigator.clipboard.writeText(term.getSelection()).catch(() => {});
      term.clearSelection();
      toast('Copied selection');
      return false;
    }
    return true;
  });

  container.oncontextmenu = (e) => { e.preventDefault(); pasteToTerminal(); };

  const res = await fetch(`/api/devices/${devId}/term/start`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ cols: term.cols, rows: term.rows })
  });
  const data = await res.json();
  if (!data.ok) {
    term.writeln(`\r\n\x1b[31mConnection failed: ${data.error}\x1b[0m`);
    setTermBadge('FAILED', false);
    logEvent(`SSH terminal failed on #${devId}: ${data.error}`, 'err');
    return;
  }

  currentSid = data.sid;
  updateKpiStrip();
  setTermBadge('LIVE PTY', true);
  logEvent(`Opened live SSH terminal on #${devId}`, 'ok');
  termEventSource = new EventSource(`/api/term/${currentSid}/stream`);
  termEventSource.onmessage = (e) => {
    const payload = JSON.parse(e.data);
    if (payload.data) term.write(payload.data);
    if (payload.closed) {
      term.writeln('\r\n\x1b[33m[Session Closed]\x1b[0m');
      setTermBadge('CLOSED', false);
      termEventSource.close();
      currentSid = null;
      updateKpiStrip();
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
      if (text) { sendTermRaw(text.replace(/\r?\n/g, '\r')); return; }
    } catch (_) {}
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
  b.innerHTML = `<span class="dot"></span>${esc(label)}`;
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
  term.options.fontSize = Math.min(24, Math.max(10, term.options.fontSize + delta));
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
    updateKpiStrip();
  }
  setTermBadge('IDLE', false);
}

window.addEventListener('beforeunload', () => {
  if (currentSid) navigator.sendBeacon(`/api/term/${currentSid}/close`);
});

// ==================== SETTINGS & SNIPPETS ====================
async function saveGeneralSettings() {
  settingsCache.refresh_seconds = parseInt(document.getElementById('setRefresh').value, 10) || 15;
  settingsCache.metrics_seconds = parseInt(document.getElementById('setMetrics').value, 10) || 20;
  settingsCache.default_ssh_port = parseInt(document.getElementById('setSshPort').value, 10) || 22;
  settingsCache.term_font_size = parseInt(document.getElementById('setFontSize').value, 10) || 14;
  await fetch('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(settingsCache) });
  resetTimers();
  toast('Settings saved');
}

function renderSnippetsSettings() {
  const el = document.getElementById('snippetsList');
  el.innerHTML = (settingsCache.custom_snippets || []).map(s => `
    <div class="snip-row">
      <div><strong>${esc(s.label)}</strong> <code style="color:#7dd3fc;margin-left:8px">${esc(s.cmd)}</code> <span class="meta">(${esc(s.mode)} • ${esc(s.os)})</span></div>
      <button class="btn-off" style="padding:4px 8px;font-size:0.74rem" onclick="removeSnippet('${esc(s.id)}')">Remove</button>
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
  refreshAll(true);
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
  logEvent(`SFTP upload to #${currentSftpId}: ${data.ok ? data.path : data.error}`, data.ok ? 'ok' : 'err');
};

function downloadSftp() {
  const p = document.getElementById('sftpDownloadPath').value.trim();
  if (p) {
    logEvent(`SFTP download requested from #${currentSftpId}: ${p}`, 'info');
    window.open(`/api/devices/${currentSftpId}/sftp/download?path=${encodeURIComponent(p)}`, '_blank');
  }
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

    def build_entry(d):
        port = int(d.get("ssh_port", 22))
        online, latency_ms = probe_node(d["ip"], port)
        return {
            "id": d["id"],
            "name": d["name"],
            "ip": d["ip"],
            "mac": d.get("mac", ""),
            "os": d.get("os", "linux"),
            "ssh_user": d.get("ssh_user", ""),
            "ssh_port": port,
            "power_method": d.get("power_method", "wol"),
            "ha_entity_id": d.get("ha_entity_id", ""),
            "plug_cutoff_delay": int(d.get("plug_cutoff_delay") or 15),
            "custom_cmd_label": d.get("custom_cmd_label", ""),
            "custom_cmd": d.get("custom_cmd") or d.get("ai_cmd", ""),
            "online": online,
            "latency_ms": latency_ms,
        }

    if not devices:
        return jsonify([])
    with ThreadPoolExecutor(max_workers=min(16, len(devices))) as pool:
        safe_list = list(pool.map(build_entry, devices))
    return jsonify(safe_list)


@app.route("/api/devices/<dev_id>/metrics", methods=["GET"])
def device_metrics(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    return jsonify(fetch_node_metrics(device))


@app.route("/api/devices", methods=["POST"])
def add_device():
    data = request.get_json() or {}
    devices = load_devices()
    data["id"] = str(uuid.uuid4())[:8]
    data["ssh_port"] = int(data.get("ssh_port") or 22)
    data["plug_cutoff_delay"] = int(data.get("plug_cutoff_delay") or 15)
    devices.append(data)
    save_devices(devices)
    return jsonify({"ok": True, "id": data["id"]})


@app.route("/api/devices/<dev_id>", methods=["PUT"])
def update_device(dev_id):
    data = request.get_json() or {}
    devices = load_devices()
    for d in devices:
        if d["id"] == dev_id:
            for k in ("name", "ip", "mac", "os", "ssh_user", "power_method", "ha_entity_id", "custom_cmd", "custom_cmd_label"):
                if k in data:
                    d[k] = data[k]
            if data.get("ssh_port"):
                d["ssh_port"] = int(data["ssh_port"])
            if data.get("plug_cutoff_delay"):
                d["plug_cutoff_delay"] = int(data["plug_cutoff_delay"])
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

    method = device.get("power_method", "wol")
    messages = []

    if method in ("smart_plug", "both"):
        entity_id = (device.get("ha_entity_id") or "").strip()
        if not entity_id:
            return jsonify({"ok": False, "error": "Missing HA Smart Plug Entity ID"}), 400
        try:
            ha_switch(entity_id, "turn_on")
            messages.append(f"Smart plug {entity_id} turned ON")
        except Exception as e:
            return jsonify({"ok": False, "error": f"Home Assistant error: {e}"}), 500

    if method in ("wol", "both"):
        mac = (device.get("mac") or "").strip()
        if not re.match(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$", mac):
            return jsonify({"ok": False, "error": f"Invalid MAC address: {mac}"}), 400
        try:
            if method == "both":
                time.sleep(3)
            send_magic_packet(mac)
            messages.append(f"WoL magic packet sent to {mac}")
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({"ok": True, "message": " • ".join(messages)})


@app.route("/api/devices/<dev_id>/reboot", methods=["POST"])
def reboot_device(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404
    cmd = "shutdown /r /t 0" if device.get("os") == "windows" else "sudo -n reboot"
    return jsonify(run_ssh(device, cmd))


@app.route("/api/devices/<dev_id>/shutdown", methods=["POST"])
def shutdown_device(dev_id):
    device = next((d for d in load_devices() if d["id"] == dev_id), None)
    if not device:
        return jsonify({"ok": False, "error": "Device not found"}), 404

    cmd = "shutdown /s /t 0" if device.get("os") == "windows" else "sudo -n shutdown -h now"
    res = run_ssh(device, cmd)
    if not res["ok"]:
        return jsonify(res), 500

    entity_id = (device.get("ha_entity_id") or "").strip()
    if entity_id:
        threading.Thread(target=wait_for_offline_then_cut_plug, args=(device,), daemon=True).start()
        delay = int(device.get("plug_cutoff_delay") or 15)
        return jsonify({
            "ok": True,
            "message": f"Shutdown sent. Waiting for node to go offline (+{delay}s buffer) before turning off {entity_id}."
        })

    return jsonify({"ok": True, "message": "Shutdown command sent via SSH."})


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
