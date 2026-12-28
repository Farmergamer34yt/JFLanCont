"""JFLanCont server: wakes, monitors and controls PCs on the local network over SSH."""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
import asyncssh
from aiohttp import WSMsgType, web

logging.basicConfig(level=logging.INFO, format="[JFLanCont] %(message)s")
logging.getLogger("asyncssh").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
log = logging.getLogger("jflancont")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PORT = int(os.environ.get("PORT", 47291))
HA_URL = os.environ.get("HA_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("HA_TOKEN", "")
AUTH_OFF = os.environ.get("AUTH", "on").lower() in ("off", "0", "false", "no")
STATIC = Path(__file__).parent / "static"

COOKIE = "jflancont_session"
SESSION_DAYS = 30
TERM_KEEP_SECONDS = 600
TERM_BUFFER_BYTES = 256 * 1024

DEFAULT_SETTINGS = {
    "refresh_seconds": 5,
    "metrics_seconds": 10,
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


# ---------- storage: kept in memory, written to disk on change ----------
class Store:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.devices = self._read("devices.json", [])
        saved = self._read("settings.json", {})
        self.settings = {**DEFAULT_SETTINGS, **(saved if isinstance(saved, dict) else {})}
        self.auth = self._read("auth.json", {})
        self.auth.setdefault("secret", secrets.token_hex(32))

    def _read(self, name, default):
        path = DATA_DIR / name
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            backup = path.with_suffix(f".damaged-{int(time.time())}")
            path.rename(backup)
            log.error("%s could not be read. It was kept as %s.", name, backup.name)
            return default

    def _write(self, name, data):
        tmp = DATA_DIR / f"{name}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, DATA_DIR / name)

    def save_devices(self):
        self._write("devices.json", self.devices)

    def save_settings(self):
        self._write("settings.json", self.settings)

    def save_auth(self):
        self._write("auth.json", self.auth)

    def device(self, dev_id):
        found = next((d for d in self.devices if d["id"] == dev_id), None)
        if not found:
            raise web.HTTPNotFound(text=json.dumps({"ok": False, "error": "Device not found"}), content_type="application/json")
        return found


store = Store()


def error(message, status=400):
    return web.json_response({"ok": False, "error": message}, status=status)


async def body_json(request):
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text=json.dumps({"ok": False, "error": "Expected JSON"}), content_type="application/json")
    return data


# ---------- sign-in ----------
attempts: dict = {}


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024).hex()


def make_session():
    expires = str(int(time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(bytes.fromhex(store.auth["secret"]), expires.encode(), "sha256").hexdigest()
    return f"{expires}.{sig}"


def valid_session(value):
    expires, _, sig = (value or "").partition(".")
    if not expires.isdigit() or int(expires) < time.time():
        return False
    good = hmac.new(bytes.fromhex(store.auth["secret"]), expires.encode(), "sha256").hexdigest()
    return hmac.compare_digest(sig, good)


def same_origin(request):
    origin = request.headers.get("Origin")
    return not origin or urlsplit(origin).netloc.lower() == request.host.lower()


def signed_in(request):
    if AUTH_OFF:
        return same_origin(request)
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer ") and store.auth.get("api_token"):
        return hmac.compare_digest(hashlib.sha256(header[7:].strip().encode()).hexdigest(), store.auth["api_token"])
    return valid_session(request.cookies.get(COOKIE)) and same_origin(request)


PUBLIC = {"/", "/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/setup", "/manifest.json"}


@web.middleware
async def guard(request, handler):
    path = request.path
    if path not in PUBLIC and not path.startswith("/static/") and not signed_in(request):
        return error("Sign in first", 401)
    response = await handler(request)
    if not response.prepared:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        else:
            response.headers["Cache-Control"] = "no-cache"
    return response


async def auth_status(request):
    return web.json_response({
        "signed_in": signed_in(request),
        "needs_setup": not AUTH_OFF and "password" not in store.auth,
        "auth": not AUTH_OFF,
        "has_token": bool(store.auth.get("api_token")),
    })


def with_session(response, request):
    response.set_cookie(COOKIE, make_session(), max_age=SESSION_DAYS * 86400, httponly=True, samesite="Strict", secure=request.scheme == "https")
    return response


async def set_password(password):
    if not isinstance(password, str) or len(password) < 8:
        return False
    salt = secrets.token_hex(16)
    digest = await asyncio.to_thread(hash_password, password, salt)
    store.auth.update(salt=salt, password=digest, secret=secrets.token_hex(32))
    store.save_auth()
    return True


async def auth_setup(request):
    if AUTH_OFF or "password" in store.auth:
        return error("A password is already set", 409)
    if not same_origin(request):
        return error("Open JFLanCont directly to set a password", 403)
    if not await set_password((await body_json(request)).get("password")):
        return error("Use at least 8 characters")
    return with_session(web.json_response({"ok": True}), request)


async def check_password(request, password):
    now = time.time()
    count, until = attempts.get(request.remote, (0, now + 900))
    if until < now:
        count, until = 0, now + 900
    if count >= 10:
        return error("Too many attempts. Try again in 15 minutes.", 429)
    attempts[request.remote] = (count + 1, until)
    digest = await asyncio.to_thread(hash_password, str(password or ""), store.auth["salt"])
    if not hmac.compare_digest(digest, store.auth["password"]):
        return error("That password is not right", 403)
    attempts.pop(request.remote, None)
    return None


async def auth_login(request):
    if "password" not in store.auth:
        return error("Set a password first", 409)
    problem = await check_password(request, (await body_json(request)).get("password"))
    return problem or with_session(web.json_response({"ok": True}), request)


async def auth_logout(request):
    response = web.json_response({"ok": True})
    response.del_cookie(COOKIE)
    return response


async def auth_password(request):
    data = await body_json(request)
    problem = await check_password(request, data.get("current"))
    if problem:
        return problem
    if not await set_password(data.get("password")):
        return error("Use at least 8 characters")
    return with_session(web.json_response({"ok": True}), request)


async def auth_token(request):
    if request.method == "DELETE":
        store.auth.pop("api_token", None)
        store.save_auth()
        return web.json_response({"ok": True})
    token = "jfl_" + secrets.token_urlsafe(32)
    store.auth["api_token"] = hashlib.sha256(token.encode()).hexdigest()
    store.save_auth()
    return web.json_response({"ok": True, "token": token})


# ---------- SSH: one connection per PC stays open and is shared ----------
class Client(asyncssh.SSHClient):
    """Remembers a PC's SSH identity on first use, and refuses a different one later."""

    def __init__(self, device):
        self.device = device
        self.changed = False

    def validate_host_public_key(self, host, addr, port, key):
        fingerprint = key.get_fingerprint()
        known = self.device.get("host_key")
        if known == fingerprint:
            return True
        if known:
            self.changed = True
            return False
        self.device["host_key"] = fingerprint
        store.save_devices()
        return True


def explain(exc):
    if isinstance(exc, asyncssh.PermissionDenied):
        return "The PC refused the username or password."
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "The PC did not answer in time."
    if isinstance(exc, ConnectionRefusedError):
        return "The PC is on, but its SSH server is not running."
    if isinstance(exc, OSError) and not isinstance(exc, asyncssh.Error):
        return "The PC could not be reached. It may be asleep or off."
    return str(exc) or exc.__class__.__name__


class Pool:
    """Lane 'main' carries terminals and commands. File transfers use 'bulk' so they cannot slow typing down."""

    def __init__(self):
        self.conns = {}
        self.locks = {}

    @staticmethod
    def signature(device):
        return (device["ip"], int(device.get("ssh_port") or 22), device.get("ssh_user"), device.get("ssh_pass"))

    async def get(self, device, lane="main", timeout=8):
        key = (device["id"], lane)
        async with self.locks.setdefault(key, asyncio.Lock()):
            conn, sig = self.conns.get(key, (None, None))
            if conn and sig == self.signature(device) and not conn.is_closed():
                return conn
            if conn:
                conn.abort()
            client = Client(device)
            try:
                conn = await asyncio.wait_for(asyncssh.connect(
                    device["ip"], int(device.get("ssh_port") or 22), client_factory=lambda: client,
                    username=device.get("ssh_user") or "", password=device.get("ssh_pass") or "",
                    known_hosts=([], [], []), client_keys=None, agent_path=None, config=None, gss_host=None,
                    compression_algs=None, keepalive_interval=10, keepalive_count_max=3,
                ), timeout)
            except asyncssh.HostKeyNotVerifiable:
                raise RuntimeError(
                    "This PC's SSH identity has changed. If you reinstalled it, edit the PC and tick \"Trust its new identity\"."
                    if client.changed else "This PC's SSH identity could not be checked.")
            self.conns[key] = (conn, self.signature(device))
            return conn

    def drop(self, dev_id):
        for key in [k for k in self.conns if k[0] == dev_id]:
            self.conns.pop(key)[0].abort()

    async def close(self):
        for conn, _ in self.conns.values():
            conn.abort()
        self.conns.clear()


pool = Pool()


async def run_ssh(device, command, timeout=30):
    try:
        conn = await pool.get(device, timeout=6)
        res = await asyncio.wait_for(conn.run(command, encoding="utf-8", errors="replace"), timeout)
        return {"ok": True, "stdout": (res.stdout or "").strip(), "stderr": (res.stderr or "").strip(), "exit_status": res.exit_status}
    except Exception as exc:
        return {"ok": False, "error": explain(exc)}


# ---------- status and metrics ----------
async def probe(device):
    start = time.perf_counter()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(device["ip"], int(device.get("ssh_port") or 22)), 0.8)
    except (OSError, asyncio.TimeoutError):
        return False, None
    ms = round((time.perf_counter() - start) * 1000, 1)
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True, ms


GPU_QUERY = "nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits"
LINUX_METRICS = (
    "head -n1 /proc/stat; grep -E '^(MemTotal|MemAvailable):' /proc/meminfo; cat /proc/uptime; "
    f"df -Pk / | tail -n1; echo GPU; {GPU_QUERY} 2>/dev/null"
)
WINDOWS_SCRIPT = """
$ProgressPreference = 'SilentlyContinue'
$cpu = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
$os = Get-CimInstance Win32_OperatingSystem
$d = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='C:'"
$up = ((Get-Date) - $os.LastBootUpTime).TotalSeconds
$gpu = ''
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
  $gpu = "$(nvidia-smi '--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu' '--format=csv,noheader,nounits' | Select-Object -First 1)"
}
@{cpu=$cpu; total=$os.TotalVisibleMemorySize; free=$os.FreePhysicalMemory; dsize=$d.Size; dfree=$d.FreeSpace; up=$up; gpu=$gpu} | ConvertTo-Json -Compress
"""
# Encoded so it runs the same whether the PC's SSH shell is cmd or PowerShell.
WINDOWS_METRICS = "powershell -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(WINDOWS_SCRIPT.encode("utf-16-le")).decode()
cpu_history: dict = {}


def uptime_text(seconds):
    minutes = int(seconds // 60)
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    return f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"


def parse_gpu(line):
    try:
        load, used, total, temp = [float(x) for x in line.split(",")]
        return {"load": load, "mem_pct": round(used / total * 100, 1), "mem_text": f"{used / 1024:.1f} / {total / 1024:.1f} GB", "temp": temp}
    except (ValueError, ZeroDivisionError):
        return None


def build_metrics(cpu, total_kb, free_kb, disk_pct, uptime, gpu_line):
    used = total_kb - free_kb
    return {
        "ok": True, "cpu": round(cpu, 1), "ram_pct": round(used / total_kb * 100, 1),
        "ram_text": f"{used / 1048576:.1f} / {total_kb / 1048576:.1f} GB",
        "disk_pct": round(disk_pct, 1), "uptime": uptime_text(uptime), "gpu": parse_gpu(gpu_line) if gpu_line else None,
    }


def parse_linux(dev_id, text):
    head, _, gpu = text.partition("GPU")
    lines = head.strip().splitlines()
    ticks = [int(x) for x in lines[0].split()[1:9]]
    busy, total = sum(ticks) - ticks[3] - ticks[4], sum(ticks)
    before = cpu_history.get(dev_id)
    cpu_history[dev_id] = (busy, total)
    if before and total > before[1]:
        cpu = (busy - before[0]) / (total - before[1]) * 100
    else:
        cpu = busy / total * 100
    memory = {line.split(":")[0]: int(line.split()[1]) for line in lines if line.startswith("Mem")}
    uptime = float(lines[3].split()[0])
    disk = float(lines[4].split()[4].rstrip("%"))
    gpu_lines = gpu.strip().splitlines()
    return build_metrics(max(0, min(100, cpu)), memory["MemTotal"], memory["MemAvailable"], disk, uptime, gpu_lines[0] if gpu_lines else "")


async def fetch_metrics(device):
    windows = (device.get("os") or "linux").lower() == "windows"
    res = await run_ssh(device, WINDOWS_METRICS if windows else LINUX_METRICS, timeout=12)
    if not res["ok"]:
        return res
    try:
        if not windows:
            return parse_linux(device["id"], res["stdout"])
        d = json.loads(res["stdout"].splitlines()[-1])
        disk = (d["dsize"] - d["dfree"]) / d["dsize"] * 100 if d.get("dsize") else 0
        return build_metrics(float(d.get("cpu") or 0), d["total"], d["free"], disk, float(d["up"]), d.get("gpu") or "")
    except Exception:
        return {"ok": False, "error": res["stderr"][:200] or "The PC sent back something unexpected."}


def public_device(d, state=None):
    state = state or monitor.state.get(d["id"], {})
    return {
        "id": d["id"], "name": d["name"], "ip": d["ip"], "mac": d.get("mac", ""), "os": d.get("os", "linux"),
        "ssh_user": d.get("ssh_user", ""), "ssh_port": int(d.get("ssh_port") or 22),
        "power_method": d.get("power_method", "wol"), "ha_entity_id": d.get("ha_entity_id", ""),
        "plug_cutoff_delay": int(d.get("plug_cutoff_delay") or 15),
        "custom_cmd_label": d.get("custom_cmd_label", ""), "custom_cmd": d.get("custom_cmd") or d.get("ai_cmd", ""),
        "online": state.get("online", False), "latency_ms": state.get("latency_ms"), "waking": state.get("waking", False),
    }


class Monitor:
    """Watches PCs only while a browser is open, and pushes changes to it straight away."""

    def __init__(self):
        self.state = {}
        self.metrics = {}
        self.clients = set()
        self.wake_up = asyncio.Event()
        self.tasks = set()

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def send(self, message):
        text = json.dumps(message)
        for ws in list(self.clients):
            if not ws.closed:
                self.spawn(self._send(ws, text))

    async def _send(self, ws, text):
        try:
            await asyncio.wait_for(ws.send_str(text), 5)
        except Exception:
            self.clients.discard(ws)
            with contextlib.suppress(Exception):
                await ws.close()

    def event(self, text, level="info"):
        self.send({"type": "event", "text": text, "level": level})

    async def check(self, device):
        online, ms = await probe(device)
        state = self.state.setdefault(device["id"], {})
        if state.get("online") and not online:
            self.metrics.pop(device["id"], None)
            pool.drop(device["id"])
        state.update(online=online, latency_ms=ms)
        if online:
            state["waking"] = False
        return state

    async def check_all(self):
        await asyncio.gather(*(self.check(d) for d in list(store.devices)))

    def push_devices(self):
        self.send({"type": "devices", "devices": [public_device(d) for d in store.devices]})

    async def refresh_metrics(self, device):
        data = await fetch_metrics(device)
        if data["ok"]:
            self.metrics[device["id"]] = data
        self.send({"type": "metrics", "id": device["id"], "data": data})

    async def run(self):
        next_metrics = 0.0
        busy = {}
        while True:
            if not self.clients:
                self.wake_up.clear()
                await self.wake_up.wait()
                next_metrics = 0.0
            try:
                await self.check_all()
                self.push_devices()
                if time.monotonic() >= next_metrics:
                    next_metrics = time.monotonic() + max(3, int(store.settings.get("metrics_seconds") or 10)) - 0.5
                    for d in store.devices:
                        running = busy.get(d["id"])
                        if self.state.get(d["id"], {}).get("online") and (not running or running.done()):
                            busy[d["id"]] = self.spawn(self.refresh_metrics(d))
            except Exception:
                log.exception("Status check failed")
            self.wake_up.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake_up.wait(), max(2, int(store.settings.get("refresh_seconds") or 5)))

    async def follow_wake(self, device):
        """After a wake signal, check every second and report how long the PC took."""
        state = self.state.setdefault(device["id"], {})
        if state.get("waking") or state.get("online"):
            return
        state["waking"] = True
        start = time.monotonic()
        self.push_devices()
        while time.monotonic() - start < 180 and any(d["id"] == device["id"] for d in store.devices):
            online, _ = await probe(device)
            if online:
                state["waking"] = False
                self.event(f"{device['name']} is online after {int(time.monotonic() - start)} seconds", "ok")
                self.wake_up.set()
                return
            await asyncio.sleep(1)
        state["waking"] = False
        self.event(f"{device['name']} did not come online within 3 minutes", "err")
        self.push_devices()


monitor: Monitor


async def events(request):
    ws = web.WebSocketResponse(heartbeat=20, compress=False)
    await ws.prepare(request)
    monitor.clients.add(ws)
    await ws.send_json({"type": "devices", "devices": [public_device(d) for d in store.devices]})
    for dev_id, data in monitor.metrics.items():
        await ws.send_json({"type": "metrics", "id": dev_id, "data": data})
    monitor.wake_up.set()
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT and msg.data == "refresh":
                monitor.wake_up.set()
    finally:
        monitor.clients.discard(ws)
    return ws


# ---------- devices and settings ----------
FIELDS = ("name", "ip", "mac", "os", "ssh_user", "power_method", "ha_entity_id", "custom_cmd", "custom_cmd_label")


def apply_fields(device, data):
    for key in FIELDS:
        if key in data:
            device[key] = str(data[key]).strip()
    if not device.get("name") or not re.fullmatch(r"[A-Za-z0-9.:_-]{1,253}", device.get("ip", "")):
        raise ValueError("Enter a name and a valid IP address")
    for key, low, high in (("ssh_port", 1, 65535), ("plug_cutoff_delay", 5, 600)):
        if data.get(key):
            device[key] = max(low, min(high, int(data[key])))
    device.setdefault("ssh_port", 22)
    device.setdefault("plug_cutoff_delay", 15)
    if data.get("ssh_pass"):
        device["ssh_pass"] = str(data["ssh_pass"])


async def list_devices(request):
    if not monitor.clients:
        await monitor.check_all()
    return web.json_response([public_device(d) for d in store.devices])


async def add_device(request):
    device = {"id": uuid.uuid4().hex[:8]}
    try:
        apply_fields(device, await body_json(request))
    except (ValueError, TypeError) as exc:
        return error(str(exc))
    store.devices.append(device)
    store.save_devices()
    monitor.wake_up.set()
    return web.json_response({"ok": True, "id": device["id"]})


async def update_device(request):
    device = store.device(request.match_info["id"])
    data = await body_json(request)
    updated = dict(device)
    try:
        apply_fields(updated, data)
    except (ValueError, TypeError) as exc:
        return error(str(exc))
    if data.get("forget_identity") or updated["ip"] != device["ip"]:
        updated.pop("host_key", None)
        device.pop("host_key", None)
    device.update(updated)
    store.save_devices()
    pool.drop(device["id"])
    monitor.wake_up.set()
    return web.json_response({"ok": True})


async def delete_device(request):
    device = store.device(request.match_info["id"])
    store.devices.remove(device)
    store.save_devices()
    pool.drop(device["id"])
    monitor.state.pop(device["id"], None)
    monitor.metrics.pop(device["id"], None)
    monitor.push_devices()
    return web.json_response({"ok": True})


async def device_metrics(request):
    return web.json_response(await fetch_metrics(store.device(request.match_info["id"])))


async def get_settings(request):
    return web.json_response(store.settings)


async def save_settings(request):
    data = await body_json(request)
    if not isinstance(data, dict):
        return error("Expected settings")
    for key in DEFAULT_SETTINGS:
        if key in data and isinstance(data[key], type(DEFAULT_SETTINGS[key])):
            store.settings[key] = data[key]
    store.save_settings()
    monitor.wake_up.set()
    return web.json_response({"ok": True})


async def export_backup(request):
    return web.Response(
        text=json.dumps(store.devices, indent=2), content_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="jflancont_devices_backup.json"'})


async def import_backup(request):
    data = await body_json(request)
    if not isinstance(data, list) or not all(isinstance(d, dict) and d.get("name") and d.get("ip") for d in data):
        return error("That is not a JFLanCont backup file")
    for d in data:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(d.get("id", ""))):
            d["id"] = uuid.uuid4().hex[:8]
    store.devices[:] = data
    store.save_devices()
    await pool.close()
    monitor.wake_up.set()
    return web.json_response({"ok": True, "count": len(data)})


# ---------- power ----------
async def ha_switch(entity_id, action):
    if not HA_URL or not HA_TOKEN:
        raise ValueError("Set HA_URL and HA_TOKEN in the container settings to use a smart plug.")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        async with session.post(f"{HA_URL}/api/services/switch/{action}", headers={"Authorization": f"Bearer {HA_TOKEN}"}, json={"entity_id": entity_id}) as resp:
            resp.raise_for_status()


def send_magic(mac, ip):
    packet = b"\xff" * 6 + bytes.fromhex(re.sub(r"[:-]", "", mac)) * 16
    targets = ["255.255.255.255"]
    with contextlib.suppress(ValueError):
        targets.append(str(ipaddress.ip_network(f"{ip}/24", strict=False).broadcast_address))
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for target in targets:
            for port in (9, 7):
                try:
                    sock.sendto(packet, (target, port))
                    sent += 1
                except OSError as exc:
                    problem = exc
    if not sent:
        raise problem


async def wake_device(request):
    device = store.device(request.match_info["id"])
    method = device.get("power_method", "wol")
    messages = []
    if method in ("smart_plug", "both"):
        entity = (device.get("ha_entity_id") or "").strip()
        if not entity:
            return error("Add the smart plug's Home Assistant entity ID to this PC first")
        try:
            await ha_switch(entity, "turn_on")
        except Exception as exc:
            return error(f"Home Assistant error: {exc}", 502)
        messages.append(f"Smart plug {entity} turned on")
    if method in ("wol", "both"):
        mac = (device.get("mac") or "").strip()
        if not re.fullmatch(r"([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}", mac):
            return error("Add this PC's MAC address first, for example AA:BB:CC:DD:EE:FF")
        if method == "both":
            await asyncio.sleep(3)
        try:
            send_magic(mac, device["ip"])
        except OSError as exc:
            return error(f"The wake signal could not be sent: {exc}", 500)
        messages.append(f"Wake signal sent to {mac}")
    monitor.spawn(monitor.follow_wake(device))
    return web.json_response({"ok": True, "message": ". ".join(messages)})


async def cut_plug_when_off(device, entity):
    await asyncio.sleep(5)
    deadline = time.monotonic() + 120
    while (await probe(device))[0]:
        if time.monotonic() > deadline:
            monitor.event(f"{device['name']} is still on after 2 minutes, so its smart plug was left on", "err")
            return
        await asyncio.sleep(3)
    await asyncio.sleep(int(device.get("plug_cutoff_delay") or 15))
    try:
        await ha_switch(entity, "turn_off")
        monitor.event(f"Smart plug {entity} turned off", "ok")
    except Exception as exc:
        log.error("Failed to turn off %s: %s", entity, exc)
        monitor.event(f"Smart plug {entity} could not be turned off: {exc}", "err")


async def power_command(device, command):
    """A PC that is going down often drops the connection before it answers. That is not a failure."""
    try:
        conn = await pool.get(device, timeout=6)
    except Exception as exc:
        return {"ok": False, "error": explain(exc)}
    try:
        res = await asyncio.wait_for(conn.run(command, encoding="utf-8", errors="replace"), 15)
    except (asyncssh.Error, OSError, asyncio.TimeoutError):
        return {"ok": True}
    if res.exit_status:
        return {"ok": False, "error": ((res.stderr or res.stdout or "").strip() or "The PC refused the command")[:300]}
    return {"ok": True}


async def reboot_device(request):
    device = store.device(request.match_info["id"])
    res = await power_command(device, "shutdown /r /t 0" if device.get("os") == "windows" else "sudo -n reboot")
    if not res["ok"]:
        return web.json_response(res, status=502)
    return web.json_response({"ok": True, "message": "Reboot command sent"})


async def shutdown_device(request):
    device = store.device(request.match_info["id"])
    res = await power_command(device, "shutdown /s /t 0" if device.get("os") == "windows" else "sudo -n shutdown -h now")
    if not res["ok"]:
        return web.json_response(res, status=502)
    entity = (device.get("ha_entity_id") or "").strip()
    if entity:
        monitor.spawn(cut_plug_when_off(device, entity))
        return web.json_response({"ok": True, "message": f"Shutdown sent. {entity} turns off once the PC is down."})
    return web.json_response({"ok": True, "message": "Shutdown command sent"})


# ---------- commands ----------
async def exec_device(request):
    device = store.device(request.match_info["id"])
    return web.json_response(await run_ssh(device, str((await body_json(request)).get("command", ""))))


async def exec_stream(request):
    device = store.device(request.match_info["id"])
    command = str((await body_json(request)).get("command", ""))
    response = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store", "X-Accel-Buffering": "no"})
    await response.prepare(request)
    process = None
    try:
        conn = await pool.get(device)
        process = await conn.create_process(command, term_type="xterm", term_size=(120, 30), encoding=None, stderr=asyncssh.STDOUT)
        while data := await process.stdout.read(65536):
            await response.write(data)
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except Exception as exc:
        with contextlib.suppress(ConnectionResetError):
            await response.write(f"\n[{explain(exc)}]\n".encode())
    finally:
        if process:
            process.close()
    return response


# ---------- terminal ----------
class Terminal:
    """A shell that survives a page reload or a dropped connection for ten minutes."""

    def __init__(self, device, process):
        self.id = uuid.uuid4().hex
        self.device_id = device["id"]
        self.name = device["name"]
        self.process = process
        self.ws = None
        self.buffer = deque()
        self.size = 0
        self.closed = False
        self.idle = None
        self.task = asyncio.create_task(self.pump())

    async def pump(self):
        try:
            while data := await self.process.stdout.read(65536):
                self.buffer.append(data)
                self.size += len(data)
                while self.size > TERM_BUFFER_BYTES and len(self.buffer) > 1:
                    self.size -= len(self.buffer.popleft())
                ws = self.ws
                if ws and not ws.closed:
                    try:
                        await ws.send_bytes(data)
                    except (ConnectionError, RuntimeError):
                        pass
        except (asyncssh.Error, OSError):
            pass
        finally:
            self.end()

    async def attach(self, ws):
        if self.idle:
            self.idle.cancel()
            self.idle = None
        old, self.ws = self.ws, None
        if old and not old.closed:
            await old.close(code=4001, message=b"Opened in another window")
        if self.buffer:
            await ws.send_bytes(b"".join(self.buffer))
        self.ws = ws

    def detach(self, ws):
        if self.ws is ws:
            self.ws = None
            if not self.closed:
                self.idle = asyncio.get_running_loop().call_later(TERM_KEEP_SECONDS, self.end)

    def end(self):
        if self.closed:
            return
        self.closed = True
        terminals.pop(self.id, None)
        if self.idle:
            self.idle.cancel()
        self.process.close()
        if self.ws and not self.ws.closed:
            monitor.spawn(self.ws.close(code=4000, message=b"Session closed"))


terminals: dict = {}


def term_size(source):
    return max(10, min(500, int(source.get("cols", 100)))), max(4, min(300, int(source.get("rows", 30))))


async def terminal_ws(request):
    ws = web.WebSocketResponse(heartbeat=15, compress=False, max_msg_size=4 * 1024 * 1024)
    await ws.prepare(request)
    session = terminals.get(request.query.get("sid", ""))
    resumed = session is not None
    cols, rows = term_size(request.query)
    if not session:
        try:
            device = store.device(request.query.get("node", ""))
            conn = await pool.get(device)
            process = await conn.create_process(term_type="xterm-256color", term_size=(cols, rows), encoding=None, stderr=asyncssh.STDOUT)
        except web.HTTPNotFound:
            await ws.send_json({"type": "error", "error": "That PC is no longer in the list."})
            await ws.close()
            return ws
        except Exception as exc:
            await ws.send_json({"type": "error", "error": explain(exc)})
            await ws.close()
            return ws
        session = Terminal(device, process)
        terminals[session.id] = session
    await ws.send_json({"type": "ready", "sid": session.id, "resumed": resumed})
    await session.attach(ws)
    if resumed:
        session.process.change_terminal_size(cols, rows)
    try:
        async for msg in ws:
            if session.closed:
                break
            if msg.type == WSMsgType.BINARY:
                session.process.stdin.write(msg.data)
            elif msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("type") == "resize":
                    session.process.change_terminal_size(*term_size(data))
                elif data.get("type") == "ping":
                    await ws.send_json({"type": "pong", "t": data.get("t")})
                elif data.get("type") == "close":
                    session.end()
    except (ConnectionError, asyncssh.Error, OSError, ValueError):
        pass
    finally:
        session.detach(ws)
    return ws


# ---------- files ----------
@contextlib.asynccontextmanager
async def sftp_client(device):
    conn = await pool.get(device, "bulk")
    async with conn.start_sftp_client() as sftp:
        yield sftp


async def sftp_list(request):
    device = store.device(request.match_info["id"])
    try:
        async with sftp_client(device) as sftp:
            path = await sftp.realpath(request.query.get("path") or ".")
            entries = []
            async for item in sftp.scandir(path):
                if item.filename in (".", ".."):
                    continue
                kind = item.attrs.type
                if kind == asyncssh.FILEXFER_TYPE_SYMLINK:
                    with contextlib.suppress(asyncssh.Error):
                        kind = (await sftp.stat(f"{path.rstrip('/')}/{item.filename}")).type
                entries.append({"name": item.filename, "dir": kind == asyncssh.FILEXFER_TYPE_DIRECTORY, "size": item.attrs.size or 0, "modified": item.attrs.mtime or 0})
            entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
            return web.json_response({"ok": True, "path": path, "entries": entries})
    except Exception as exc:
        return error(explain(exc), 502)


async def sftp_upload(request):
    device = store.device(request.match_info["id"])
    if not request.content_type.startswith("multipart/"):
        return error("Missing file or remote path")
    remote, spool = "", None
    try:
        async for part in await request.multipart():
            if part.name == "remote_path":
                remote = (await part.text()).strip()
            elif part.name == "file" and remote:
                async with sftp_client(device) as sftp:
                    async with sftp.open(remote, "wb") as out:
                        while chunk := await part.read_chunk(1024 * 1024):
                            await out.write(chunk)
                return web.json_response({"ok": True, "path": remote})
            elif part.name == "file":
                spool = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
                while chunk := await part.read_chunk(1024 * 1024):
                    spool.write(chunk)
        if not spool or not remote:
            return error("Missing file or remote path")
        spool.seek(0)
        async with sftp_client(device) as sftp:
            async with sftp.open(remote, "wb") as out:
                while chunk := spool.read(1024 * 1024):
                    await out.write(chunk)
        return web.json_response({"ok": True, "path": remote})
    except Exception as exc:
        return error(explain(exc), 502)
    finally:
        if spool:
            spool.close()


async def sftp_download(request):
    device = store.device(request.match_info["id"])
    remote = request.query.get("path", "").strip()
    if not remote:
        return error("Missing path")
    response = None
    try:
        async with sftp_client(device) as sftp:
            size = (await sftp.stat(remote)).size
            async with sftp.open(remote, "rb") as source:
                name = os.path.basename(remote.replace("\\", "/")) or "download.bin"
                response = web.StreamResponse(headers={
                    "Content-Type": "application/octet-stream", "Content-Length": str(size),
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})
                await response.prepare(request)
                while chunk := await source.read(1024 * 1024):
                    await response.write(chunk)
        return response
    except Exception as exc:
        if response is not None and response.prepared:
            raise
        return error(explain(exc), 502)


# ---------- pages ----------
async def index(request):
    return web.FileResponse(STATIC / "index.html")


async def manifest(request):
    return web.FileResponse(STATIC / "manifest.json")


async def health(request):
    return web.json_response({"status": "ok"})


async def lifecycle(app):
    global monitor
    monitor = Monitor()
    task = asyncio.create_task(monitor.run())
    yield
    task.cancel()
    for session in list(terminals.values()):
        session.end()
    await pool.close()


def make_app():
    app = web.Application(middlewares=[guard], client_max_size=16 * 1024 * 1024)
    app.cleanup_ctx.append(lifecycle)
    add = app.router.add_route
    for method, path, handler in (
        ("GET", "/", index), ("GET", "/manifest.json", manifest), ("GET", "/api/health", health),
        ("GET", "/api/auth/status", auth_status), ("POST", "/api/auth/setup", auth_setup), ("POST", "/api/auth/login", auth_login),
        ("POST", "/api/auth/logout", auth_logout), ("POST", "/api/auth/password", auth_password),
        ("POST", "/api/auth/token", auth_token), ("DELETE", "/api/auth/token", auth_token),
        ("GET", "/api/events", events), ("GET", "/api/term", terminal_ws),
        ("GET", "/api/settings", get_settings), ("POST", "/api/settings", save_settings),
        ("GET", "/api/backup/export", export_backup), ("POST", "/api/backup/import", import_backup),
        ("GET", "/api/devices", list_devices), ("POST", "/api/devices", add_device),
        ("PUT", "/api/devices/{id}", update_device), ("DELETE", "/api/devices/{id}", delete_device),
        ("GET", "/api/devices/{id}/metrics", device_metrics), ("POST", "/api/devices/{id}/wake", wake_device),
        ("POST", "/api/devices/{id}/reboot", reboot_device), ("POST", "/api/devices/{id}/shutdown", shutdown_device),
        ("POST", "/api/devices/{id}/exec", exec_device), ("POST", "/api/devices/{id}/exec_stream", exec_stream),
        ("GET", "/api/devices/{id}/sftp/list", sftp_list), ("POST", "/api/devices/{id}/sftp/upload", sftp_upload),
        ("GET", "/api/devices/{id}/sftp/download", sftp_download),
    ):
        add(method, path, handler)
    app.router.add_static("/static/", STATIC)
    return app


if __name__ == "__main__":
    log.info("Open http://<this server>:%s", PORT)
    web.run_app(make_app(), host="0.0.0.0", port=PORT, print=None, access_log=None)
