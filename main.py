#!/usr/bin/env python3
"""
cachy-UI - Web-based Server Management Interface
A lightweight alternative to Webmin, designed to work with Tailscale serve.
"""

import asyncio
import fcntl
import glob
import ipaddress
import json
import logging
import mimetypes
import os
import platform
import pty
import pwd
import re
import secrets
import select
import shlex
import shutil
import signal
import ssl
import struct
import subprocess
import sys
import termios
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from functools import cmp_to_key
from pathlib import Path

import psutil
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

IS_ROOT = os.getuid() == 0

app = FastAPI(title="cachy-UI", version="v.7.1.0")


class CrossSiteGuardMiddleware:
    """CSRF対策: ブラウザ経由のクロスサイト操作・接続を拒否する。

    Origin/Sec-Fetch-Site はブラウザが付けるため外部サイトからは偽装できない。
    ヘッダが無い非ブラウザ（curl等）は従来通り許可する。
    変更系HTTPリクエストとWebSocket接続（ターミナル等）が対象。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            method = scope.get("method", "GET")
            if scope["type"] == "websocket" or method not in ("GET", "HEAD", "OPTIONS"):
                headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                           for k, v in scope.get("headers", [])}
                origin = headers.get("origin", "")
                cross = headers.get("sec-fetch-site") == "cross-site"
                if origin:
                    from urllib.parse import urlparse as _urlparse
                    if _urlparse(origin).netloc != headers.get("host", ""):
                        cross = True
                if cross:
                    if scope["type"] == "websocket":
                        await send({"type": "websocket.close", "code": 4403})
                    else:
                        body = '{"error":"クロスサイトからの操作は許可されていません"}'.encode()
                        await send({"type": "http.response.start", "status": 403,
                                    "headers": [[b"content-type", b"application/json; charset=utf-8"],
                                                [b"content-length", str(len(body)).encode()]]})
                        await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


app.add_middleware(CrossSiteGuardMiddleware)


@app.middleware("http")
async def no_cache_html(request: Request, call_next):
    """Prevent browsers from serving cached HTML (which pins stale app.js)."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith(".html"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# Static files and templates
BASE_DIR = Path(__file__).parent
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _sudo(cmd: str) -> str:
    """Prefix command with sudo when not running as root."""
    if IS_ROOT:
        return cmd
    return f"sudo {cmd}"


async def _get_json(req: Request) -> dict:
    """POSTボディをJSONとして取得する。不正JSON・非dictは400にする。"""
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return data


# --- バリデーションヘルパー (Wi-Fi系のshell組み立て用) ---
# ディスク操作系は表示専用化に伴い削除 (操作は Disk Manager で行う)。
_WIFI_DEVICE_RE = re.compile(r"[A-Za-z0-9._-]+")


def _validate_wifi_device(device: str) -> str:
    if not _WIFI_DEVICE_RE.fullmatch(device or ""):
        raise HTTPException(status_code=400, detail="invalid device")
    return device


# --- selfEx: 別ポートを公開せず cachy-UI と同一オリジンで右ペインに埋め込む ---
# ルート定義より前に必要なので、ここで定数を宣言する (get_primary_user はまだ定義前)
try:
    _SELFEX_HOME = pwd.getpwuid(1000).pw_dir
except KeyError:
    _SELFEX_HOME = str(Path.home())
SELFEX_PORT = int(os.environ.get("SELFEX_PORT", "3362"))
SELFEX_DIR = Path(_SELFEX_HOME) / "workspace" / "selfex" / "selfex-main"
SELFEX_LEGACY_DIR = Path("/opt/selfex")
SELFEX_UPSTREAM = f"http://127.0.0.1:{SELFEX_PORT}"
SELFEX_PREFIX = "/selfex"


@app.get("/api/selfex/status")
async def selfex_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc = await run_cmd("systemctl is-enabled selfex 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (SELFEX_DIR, SELFEX_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        state = await run_cmd("systemctl is-active selfex 2>/dev/null", timeout=5)
        active = state["returncode"] == 0
    return {
        "installed": installed,
        "active": active,
        "url": f"{SELFEX_PREFIX}/" if installed else None,
    }


@app.get(SELFEX_PREFIX)
async def selfex_root_redirect():
    return RedirectResponse(url=f"{SELFEX_PREFIX}/")


@app.api_route(
    SELFEX_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def selfex_proxy(request: Request, asset_path: str):
    """selfEx を cachy-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{SELFEX_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_selfex_body(content_type, raw)
        excluded = {
            "content-length", "transfer-encoding", "connection",
            "content-encoding", "etag", "content-type", "location",
        }
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw,
            status_code=exc.code,
            headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"selfEx に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    raw = resp.read()
    resp.close()
    raw = _rewrite_selfex_body(content_type, raw)
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw,
        status_code=resp.status,
        headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(SELFEX_PREFIX + "/ws/{ws_path:path}")
async def selfex_websocket(websocket: WebSocket, ws_path: str):
    """selfEx のターミナル WebSocket を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{SELFEX_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("selfEx WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass



# --- Helper: run shell command ---
async def run_cmd(cmd: str, timeout: int = 30, extra_env: dict | None = None,
                  stdin_data: str | None = None) -> dict:
    """Run a shell command and return stdout, stderr, returncode.

    stdin_data を指定すると標準入力に書き込む (対話コマンドの自動応答用)。
    """
    try:
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        if extra_env:
            env.update(extra_env)

        stdin_arg = asyncio.subprocess.PIPE if stdin_data is not None else None
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdin=stdin_arg,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        feed = stdin_data.encode("utf-8") if stdin_data is not None else None
        stdout, stderr = await asyncio.wait_for(proc.communicate(feed), timeout=timeout)
        return {
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "returncode": proc.returncode,
        }
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {"stdout": "", "stderr": "Command timed out", "returncode": -1}
    except Exception as e:
        return {"stdout": "", "stderr": str(e), "returncode": -1}


def get_primary_user() -> tuple[str, str, str]:
    """
    Find the primary human user on the system, their home directory and login shell.
    Returns (username, home_dir, shell).
    """
    # 1. Try UID 1000 (standard primary user on CachyOS/Arch, UID 1000)
    try:
        pw = pwd.getpwuid(1000)
        if pw and pw.pw_name != "nobody" and pw.pw_shell not in ("/bin/false", "/usr/sbin/nologin"):
            return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"
    except KeyError:
        pass

    # 2. Search for any UID >= 1000 user in /home
    for pw in pwd.getpwall():
        if 1000 <= pw.pw_uid < 65534:
            if pw.pw_shell not in ("/bin/false", "/usr/sbin/nologin", "/bin/sync") and pw.pw_dir.startswith("/home/"):
                return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"

    # 3. Fallback to process owner
    try:
        pw = pwd.getpwuid(os.getuid())
        return pw.pw_name, pw.pw_dir, pw.pw_shell or "/bin/bash"
    except Exception:
        return "root", "/root", "/bin/bash"



def get_cpu_model() -> str | None:
    """/proc/cpuinfo から CPU の種類 (model name) を取得する。取得できない場合は None。"""
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                key, sep, value = line.partition(":")
                if sep and key.strip().lower() in ("model name", "hardware"):
                    model = value.strip()
                    if model:
                        return model
    except OSError:
        pass
    return None


async def get_memory_type() -> str | None:
    """dmidecode からメモリの種類と速度を取得する (例: DDR4 3200 MT/s)。"""
    r = await run_cmd("dmidecode -t memory 2>/dev/null", timeout=5)
    if r["returncode"] != 0:
        return None
    for block in re.split(r"Handle 0x[0-9A-Fa-f]+", r["stdout"] or ""):
        if "Memory Device" not in block:
            continue
        fields = {}
        for line in block.splitlines():
            key, sep, value = line.strip().partition(":")
            if sep:
                fields[key.strip()] = value.strip()
        size = fields.get("Size", "")
        if not size or size in ("No Module Installed", "Unknown"):
            continue
        mem_type = fields.get("Type", "")
        if not mem_type or mem_type == "Unknown":
            continue
        speed = fields.get("Configured Memory Speed") or fields.get("Speed") or ""
        if speed == "Unknown":
            speed = ""
        return f"{mem_type} {speed}".strip() if speed else mem_type
    return None


async def get_disk_type() -> str | None:
    """ルートディスクの種別 (NVMe SSD / SSD / HDD) とモデル名を取得する。"""
    src = await _disk_findmnt_source("/")
    if not src.startswith("/dev/"):
        return None
    r = await run_cmd(f"lsblk -n -o PKNAME {shlex.quote(src)} 2>/dev/null", timeout=5)
    parent = (r["stdout"] or "").strip().split("\n")[0].strip()
    disk_name = parent or os.path.basename(src)
    kind = "NVMe SSD" if disk_name.startswith("nvme") else "SSD"
    if disk_name:
        try:
            with open(f"/sys/block/{disk_name}/queue/rotational") as f:
                if f.read().strip() == "1":
                    kind = "HDD"
        except OSError:
            pass
        try:
            with open(f"/sys/block/{disk_name}/device/model") as f:
                model = f.read().strip()
        except OSError:
            model = ""
        if model:
            return f"{kind}: {model}"
    return kind


def get_cpu_temperature() -> float | None:
    """Get current CPU temperature in Celsius across different hardware platforms."""
    try:
        temp_data = psutil.sensors_temperatures()
        if temp_data:
            priority_keys = ["coretemp", "cpu_thermal", "k10temp", "zenpower", "soc_thermal", "cpu-thermal"]
            for key in priority_keys:
                if key in temp_data and temp_data[key]:
                    entries = temp_data[key]
                    for entry in entries:
                        if entry.label in ("Package id 0", "Tctl", "Tdie", "CPU", "SoC"):
                            return round(entry.current, 1)
                    return round(entries[0].current, 1)

            for name, entries in temp_data.items():
                if ("cpu" in name.lower() or "core" in name.lower() or "temp" in name.lower()) and entries:
                    return round(entries[0].current, 1)

            for name, entries in temp_data.items():
                if entries:
                    return round(entries[0].current, 1)
    except Exception:
        pass

    try:
        thermal_dir = Path("/sys/class/thermal")
        if thermal_dir.exists():
            for p in thermal_dir.glob("thermal_zone*"):
                type_file = p / "type"
                temp_file = p / "temp"
                if temp_file.exists():
                    ztype = type_file.read_text().strip().lower() if type_file.exists() else ""
                    if "cpu" in ztype or "x86_pkg_temp" in ztype or "pkg" in ztype:
                        val = float(temp_file.read_text().strip()) / 1000.0
                        return round(val, 1)

            tz0 = thermal_dir / "thermal_zone0" / "temp"
            if tz0.exists():
                return round(float(tz0.read_text().strip()) / 1000.0, 1)
    except Exception:
        pass

    return None


def _vm_memory_used() -> int:
    """稼働中のVM (qemu-system*) のRSS合計をバイト数で返す。

    libvirt の dommemstat rss とほぼ同じ値になる。ゲストRAMの常駐分に
    QEMUプロセス自体の使用量も含むため、割り当て量ではなく実使用量の目安。
    VMが無いホストでは0を返す。
    """
    total = 0
    for proc in psutil.process_iter(["name", "memory_info"]):
        try:
            name = proc.info.get("name") or ""
            if not name.startswith("qemu-system"):
                continue
            info = proc.info.get("memory_info")
            if info:
                total += info.rss
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return total


# ============================================================
# 1. Dashboard - System Information
# ============================================================
@app.get("/api/system/info")
async def system_info():
    """Get comprehensive system information."""
    cpu_percent = psutil.cpu_percent(interval=1)
    cpu_freq = psutil.cpu_freq()
    cpu_count = psutil.cpu_count()
    cpu_model = get_cpu_model()
    load_avg = os.getloadavg()
    cpu_temp = get_cpu_temperature()

    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    memory_type = await get_memory_type()
    disk_type = await get_disk_type()

    boot_time = datetime.fromtimestamp(psutil.boot_time())
    uptime = datetime.now() - boot_time

    # Network I/O
    net = psutil.net_io_counters()

    # Temperature (if available)
    temps = {}
    try:
        temp_data = psutil.sensors_temperatures()
        if temp_data:
            for name, entries in temp_data.items():
                if entries:
                    temps[name] = entries[0].current
    except (AttributeError, Exception):
        pass

    # Get hostname
    hostname_result = await run_cmd("hostname")
    hostname = hostname_result["stdout"].strip()

    # Get OS info
    os_info = await run_cmd("cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d'\"' -f2")
    os_name = os_info["stdout"].strip() or "Unknown"

    # Get kernel
    kernel_result = await run_cmd("uname -r")
    kernel = kernel_result["stdout"].strip()

    return {
        "hostname": hostname,
        "os": os_name,
        "kernel": kernel,
        "uptime_seconds": int(uptime.total_seconds()),
        "boot_time": boot_time.isoformat(),
        "cpu": {
            "percent": cpu_percent,
            "model": cpu_model,
            "count_physical": cpu_count,
            "freq_current": round(cpu_freq.current, 0) if cpu_freq else None,
            "temp": cpu_temp,
            "load_avg": {
                "1min": round(load_avg[0], 2),
                "5min": round(load_avg[1], 2),
                "15min": round(load_avg[2], 2),
            },
        },
        "memory": {
            "total": mem.total,
            "type": memory_type,
            "available": mem.available,
            # psutil 6.1.1 の used は total-free-cached-buffers で計算され、
            # memfd のゲストRAM(Shmem)が Cached に含まれるためVM分が抜け、
            # percent (=total-available 基準) と不整合になる。percent と同じ
            # 定義 (total-available) で統一する。
            "used": mem.total - mem.available,
            # VM分は used の内数。RSSは共有ページの二重計上があり得るため used で頭打ちにする。
            "vm_used": min(_vm_memory_used(), mem.total - mem.available),
            "percent": mem.percent,
            "swap_total": swap.total,
            "swap_used": swap.used,
            "swap_percent": swap.percent,
        },
        "disk": {
            "total": disk.total,
            "type": disk_type,
            "used": disk.used,
            "free": disk.free,
            "percent": disk.percent,
        },
        "network": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
            "packets_sent": net.packets_sent,
            "packets_recv": net.packets_recv,
        },
        "temperatures": temps,
    }


@app.get("/api/system/processes")
async def system_processes():
    """Get top processes by CPU usage."""
    procs = []
    for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent", "username"]):
        try:
            info = proc.info
            procs.append({
                "pid": info["pid"],
                "name": info["name"],
                "cpu": info["cpu_percent"] or 0,
                "memory": round(info["memory_percent"] or 0, 1),
                "user": info["username"] or "-",
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # Sort by CPU desc
    procs.sort(key=lambda x: x["cpu"], reverse=True)
    return procs[:30]


def _parse_ufw_allow_rules(text: str) -> list[dict]:
    """ufw status verbose の ALLOW IN 行を LAN 判定用にパースする。"""
    rules = []
    for line in text.splitlines():
        if "ALLOW IN" not in line or line.lstrip().startswith("#"):
            continue
        to_field = line.split("ALLOW IN", 1)[0].strip()
        from_field = line.split("ALLOW IN", 1)[1].split("#", 1)[0].strip()
        # "Anywhere on lxdbr0" のようなインターフェース限定は LAN (enp*) 対象外
        if " on " in to_field:
            continue
        if to_field in ("Anywhere", "Anywhere (v6)"):
            ports, proto = [(0, 65535)], "any"
        else:
            m = re.match(r"^([\d:,-]+)(?:/([a-z]+))?(?:\s+\([^)]*\))?$", to_field)
            if not m:
                continue
            ports, proto = [], m.group(2) or "any"
            for chunk in m.group(1).split(","):
                if ":" in chunk:
                    lo, hi = chunk.split(":", 1)
                    if lo.isdigit() and hi.isdigit():
                        ports.append((int(lo), int(hi)))
                        continue
                elif chunk.isdigit():
                    ports.append((int(chunk), int(chunk)))
                    continue
                ports = []
                break
            if not ports:
                continue
        rules.append({"ports": ports, "proto": proto, "from": from_field})
    return rules


def _source_scope(from_field: str, lan_networks: list) -> str:
    """UFW の許可元が any / LAN / Tailnet / その他 のどれかを返す。"""
    if from_field in ("Anywhere", "Anywhere (v6)"):
        return "any"
    try:
        net = ipaddress.ip_network(from_field.split()[0], strict=False)
    except (ValueError, IndexError):
        return "other"
    for lan in lan_networks:
        if net.version == lan.version and net.overlaps(lan):
            return "lan"
    for tailnet in TAILNET_NETWORKS:
        if net.version == tailnet.version and net.overlaps(tailnet):
            return "tailnet"
    return "other"


async def _ts_input_accept_ports() -> set:
    """Tailscale の ts-input チェーンで Any から許可している UDP ポートを返す。"""
    r = await run_cmd(
        "nft list chain ip filter ts-input 2>/dev/null || iptables -S ts-input 2>/dev/null",
        timeout=10,
    )
    ports = set()
    for line in r["stdout"].splitlines():
        if "accept" not in line or "drop" in line or "return" in line:
            continue
        for m in re.finditer(r"dport (\d+)", line):
            ports.add(int(m.group(1)))
    return ports


TAILNET_NETWORKS = [
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
]


def _lan_access(row: dict, ufw_active: bool, rules: list[dict], lan_networks: list,
                ts_ports: set) -> str:
    """待受アドレスとファイアウォールを合わせて LAN 到達性を判定する。"""
    address, scope, port, proto = row["address"], row.get("scope", ""), row["port"], row["proto"]
    if address in ("127.0.0.1", "::1") or address.startswith("127."):
        return "local"
    if scope.startswith("tailscale") or address.startswith("100.64.") \
            or address.startswith("fd7a:115c:a1e0"):
        return "tailnet"
    if scope and not scope.startswith(("enp", "eth", "ens")):
        return "limited"
    if address not in ("0.0.0.0", "::", "*", ""):
        try:
            ip = ipaddress.ip_address(address)
            if not any(ip in net for net in lan_networks):
                return "limited"
        except ValueError:
            return "limited"
    if not ufw_active:
        return "lan"
    # mDNS / SSDP は UFW でマルチキャスト宛のみ許可されている
    if proto == "udp" and port in (5353, 1900):
        return "multicast"
    if proto == "udp" and port in ts_ports:
        return "wan"
    scopes = []
    for rule in rules:
        if rule["proto"] not in ("any", proto):
            continue
        if not any(lo <= port <= hi for lo, hi in rule["ports"]):
            continue
        scopes.append(_source_scope(rule["from"], lan_networks))
    if any(s in ("any", "lan") for s in scopes):
        return "lan"
    if "tailnet" in scopes:
        return "tailnet"
    return "blocked"


@app.get("/api/ports/listen")
async def ports_listen():
    """List listening services (ss -tulnp) and their LAN accessibility."""
    try:
        return await _collect_listening_ports()
    except Exception as e:
        logging.getLogger("uvicorn.error").exception("ports_listen failed")
        return {"ips": [], "ports": [], "error": str(e)}


async def _collect_listening_ports() -> dict:
    # -H (no header) is not supported by older iproute2; parsing skips headers anyway
    result = await run_cmd("ss -tulnp 2>/dev/null", timeout=15)
    error = None
    local_idx = 4
    if result["returncode"] != 0 or not result["stdout"].strip():
        alt = await run_cmd("netstat -tuln 2>/dev/null", timeout=15)
        if alt["returncode"] == 0 and alt["stdout"].strip():
            result = alt
            local_idx = 3
        else:
            error = f"ss rc={result['returncode']}: {result['stderr'].strip()[:200]}"

    def classify(host: str) -> str:
        if host in ("0.0.0.0", "::", "*", ""):
            return "all"
        ip = host.strip("[]")
        if ip == "::1" or ip.startswith("127."):
            return "local"
        return "limited"

    rows = {}
    for line in result["stdout"].splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        proto = parts[0]
        addr_field = parts[local_idx]
        scope = ""
        if addr_field.startswith("["):
            try:
                close = addr_field.index("]")
                host = addr_field[1:close]
                tail = addr_field[close + 1:]
                port = tail.rpartition(":")[2]
                if "%" in tail:
                    scope = tail.split("%", 1)[1].rpartition(":")[0]
            except ValueError:
                continue
        else:
            host_and_scope, _, port = addr_field.rpartition(":")
            if "%" in host_and_scope:
                host, scope = host_and_scope.split("%", 1)
            else:
                host = host_and_scope
        if not port.isdigit():
            continue

        procs = re.findall(r'\(\("([^"]+)",pid=(\d+)', line.rsplit(" ", 1)[-1])
        proc_names = []
        pids = []
        for name, pid in procs:
            if name not in proc_names:
                proc_names.append(name)
            if pid not in pids:
                pids.append(pid)

        key = (proto, host, scope, port)
        if key in rows:
            for name in proc_names:
                if name not in rows[key]["processes"]:
                    rows[key]["processes"].append(name)
            for pid in pids:
                if pid not in rows[key]["pids"]:
                    rows[key]["pids"].append(pid)
        else:
            rows[key] = {
                "proto": "tcp" if proto.startswith("tcp") else "udp",
                "address": host,
                "scope": scope,
                "port": int(port),
                "processes": proc_names,
                "pids": pids,
                "access": classify(host),
            }

    # Host IP addresses per interface (loopback excluded)
    ips = []
    try:
        for iface, addrs in psutil.net_if_addrs().items():
            if iface == "lo":
                continue
            for a in addrs:
                fam = getattr(a.family, "value", a.family)
                if fam in (2, 10) and not str(a.address).startswith("fe80"):
                    addr = str(a.address).split("%")[0]
                    entry = {"iface": iface, "address": addr}
                    if entry not in ips:
                        ips.append(entry)
    except Exception:
        pass

    # LAN (ループバック / Tailscale / コンテナ用ブリッジ以外) のサブネット
    lan_networks = []
    try:
        for iface, addrs in psutil.net_if_addrs().items():
            if iface == "lo" or iface.startswith(("tailscale", "lxdbr", "virbr", "veth", "docker", "br-")):
                continue
            for a in addrs:
                fam = getattr(a.family, "value", a.family)
                if fam in (2, 10) and a.netmask:
                    try:
                        net = ipaddress.ip_network(f"{a.address}/{a.netmask}", strict=False)
                        if net not in lan_networks:
                            lan_networks.append(net)
                    except ValueError:
                        pass
    except Exception:
        pass

    ufw_active, ufw_rules = False, []
    ufw_r = await run_cmd(_sudo("ufw status verbose"), timeout=15)
    if ufw_r["returncode"] == 0:
        ufw_active = "Status: active" in ufw_r["stdout"]
        ufw_rules = _parse_ufw_allow_rules(ufw_r["stdout"])
    ts_ports = await _ts_input_accept_ports()
    for row in rows.values():
        row["lan_access"] = _lan_access(row, ufw_active, ufw_rules, lan_networks, ts_ports)

    return {"ips": ips, "ports": sorted(rows.values(), key=lambda r: r["port"]), "error": error}


# ============================================================
# 2. Service Management
# ============================================================
@app.get("/api/services")
async def list_services():
    """List installed services with their status."""
    result = await run_cmd(
        "systemctl list-units --type=service --all --no-pager --plain --no-legend "
        "| awk '{print $1, $3, $4}'",
        timeout=15,
    )
    services = []
    for line in result["stdout"].strip().split("\n"):
        parts = line.split()
        if len(parts) >= 2:
            name = parts[0]
            active = parts[1] if len(parts) > 1 else "unknown"
            sub = parts[2] if len(parts) > 2 else "-"
            services.append({"name": name, "active": active, "sub": sub})
    return services


@app.get("/api/services/{service_name}/status")
async def service_status(service_name: str):
    """Get detailed status of a specific service."""
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(f"systemctl is-active {service_name}")
    is_active = result["stdout"].strip()
    result2 = await run_cmd(f"systemctl status {service_name}")
    return {
        "name": service_name,
        "is_active": is_active,
        "status_output": result2["stdout"],
    }


@app.post("/api/services/{service_name}/start")
async def service_start(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(_sudo(f"systemctl start {service_name}"))
    return {"success": result["returncode"] == 0, **result}


@app.post("/api/services/{service_name}/stop")
async def service_stop(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(_sudo(f"systemctl stop {service_name}"))
    return {"success": result["returncode"] == 0, **result}


@app.post("/api/services/{service_name}/restart")
async def service_restart(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(_sudo(f"systemctl restart {service_name}"))
    return {"success": result["returncode"] == 0, **result}


@app.post("/api/services/{service_name}/enable")
async def service_enable(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(_sudo(f"systemctl enable {service_name}"))
    return {"success": result["returncode"] == 0, **result}


@app.post("/api/services/{service_name}/disable")
async def service_disable(service_name: str):
    if not all(c.isalnum() or c in "-_." for c in service_name):
        raise HTTPException(status_code=400, detail="Invalid service name")
    result = await run_cmd(_sudo(f"systemctl disable {service_name}"))
    return {"success": result["returncode"] == 0, **result}


# ============================================================
# 3. Package Management
# ============================================================
GUARD_SCRIPT = "/usr/local/lib/cachyui/simdjson-node-guard.sh"


async def _lxd_sqlite_ignore_args() -> tuple[str, str]:
    """LXD が壊れる既知の dqlite/sqlite の組み合わせなら除外引数を返す。

    判定は互換ガード (scripts/simdjson-node-guard.sh --ignore-args) に任せる。
    恒常的な IgnorePkg ではなく、その回の更新だけ sqlite を除外することで
    「上げる -> LXD クラッシュ -> 旧版へ戻す」の繰り返しを止める。
    dqlite か sqlite の版が変わればガード側の条件から外れて再試行され、
    結果が記録される。旧版ガード (--ignore-args 未対応) を誤って通常実行
    しないよう、対応を確認してから呼ぶ。
    """
    try:
        with open(GUARD_SCRIPT, encoding="utf-8", errors="replace") as f:
            if "--ignore-args" not in f.read():
                return "", ""
    except OSError:
        return "", ""
    r = await run_cmd(f"{GUARD_SCRIPT} --ignore-args", timeout=30)
    args = (r["stdout"] or "").strip()
    if args not in ("", "--ignore sqlite"):
        return "", ""
    return args, (r["stderr"] or "").strip()


async def _pacman_sysupgrade(timeout: int = 900) -> dict:
    """システム全体更新。同期後に除外判定をしてから更新する。

    pacman -Syu の一括実行では、同期で初めて見える sqlite 更新を
    除外判定に使えないため、-Sy (同期) -> 判定 -> -Su (更新) に分ける。
    同期に失敗した場合は部分更新を避けるため更新へ進まない。
    """
    sync = await run_cmd(_sudo("pacman -Sy --noconfirm"), timeout=300)
    if sync["returncode"] != 0:
        return {**sync, "ignore_args": "", "ignore_message": ""}
    ignore_args, ignore_message = await _lxd_sqlite_ignore_args()
    cmd = _sudo(f"pacman -Su --noconfirm {ignore_args}".strip())
    up = await run_cmd(cmd, timeout=timeout)
    stdout = "\n".join(
        part for part in [
            (sync["stdout"] or "").strip(),
            ignore_message,
            (up["stdout"] or "").strip(),
        ] if part
    )
    stderr = "\n".join(
        part for part in [
            (sync["stderr"] or "").strip(),
            (up["stderr"] or "").strip(),
        ] if part
    )
    return {
        "stdout": stdout,
        "stderr": stderr,
        "returncode": up["returncode"],
        "ignore_args": ignore_args,
        "ignore_message": ignore_message,
    }


@app.get("/api/packages/updates")
async def check_updates():
    """Check for available package updates (CachyOS / pacman)."""
    # pacman-contrib の checkupdates があればそれを使い、なければ pacman -Qu
    chk = await run_cmd("which checkupdates", timeout=5)
    if chk["returncode"] == 0:
        result = await run_cmd("checkupdates 2>/dev/null", timeout=60)
    else:
        result = await run_cmd("pacman -Qu 2>/dev/null", timeout=60)
    packages = []
    for line in result["stdout"].strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        # 形式: "pkg old -> new" または "pkg new [installed ...]"
        name = line.split()[0]
        packages.append({"name": name, "info": line})
    return {"packages": packages, "count": len(packages)}


@app.post("/api/packages/upgrade")
async def upgrade_packages():
    """Upgrade all packages via pacman (LXD が壊れる sqlite はその回だけ除外)."""
    result = await _pacman_sysupgrade(timeout=900)
    # simdjson の SONAME 変更で nodejs が壊れていれば自動で合わせ直す (7.8参照)
    node_guard = ""
    output = result["stdout"] or ""
    success = result["returncode"] == 0
    if success:
        rep = await _repair_node_simdjson_if_broken()
        node_guard = rep["message"]
        if node_guard:
            output = (output + "\n[nodejs互換ガード] " + node_guard).strip()
        # LXD/sqlite 互換ガード (再試行で壊れた場合の復旧と結果記録まで行う)
        if os.path.exists(GUARD_SCRIPT):
            rg = await run_cmd(_sudo(f"{GUARD_SCRIPT} --lxd-check"), timeout=900)
            gout = (rg["stdout"] or "").strip()
            if gout:
                output = (output + "\n[LXD互換ガード] " + gout[-2000:]).strip()
            if rg["returncode"] != 0:
                success = False
    return {
        "success": success,
        "output": output,
        "errors": result["stderr"],
        "node_guard": node_guard,
    }


@app.post("/api/packages/upgrade/{package_name}")
async def upgrade_single_package(package_name: str):
    """Upgrade (or install) a single package via pacman."""
    if not all(c.isalnum() or c in "-_+." for c in package_name):
        raise HTTPException(status_code=400, detail="Invalid package name")
    # sqlite 単体更新でも、LXD が壊れる既知の組み合わせなら止める
    # (一覧から繰り返し押してクラッシュと切り戻しを繰り返さないため)。
    if package_name == "sqlite":
        ignore_args, ignore_message = await _lxd_sqlite_ignore_args()
        if ignore_args:
            return {
                "success": False,
                "output": ignore_message,
                "errors": ignore_message,
                "node_guard": "",
            }
    result = await run_cmd(_sudo(f"pacman -S --noconfirm --needed {package_name}"), timeout=600)
    node_guard = ""
    output = result["stdout"] or ""
    success = result["returncode"] == 0
    if success and package_name in ("simdjson", "nodejs"):
        rep = await _repair_node_simdjson_if_broken()
        node_guard = rep["message"]
        if node_guard:
            output = (output + "\n[nodejs互換ガード] " + node_guard).strip()
    if success and package_name in ("sqlite", "dqlite", "lxd") \
            and os.path.exists(GUARD_SCRIPT):
        rg = await run_cmd(_sudo(f"{GUARD_SCRIPT} --lxd-check"), timeout=900)
        gout = (rg["stdout"] or "").strip()
        if gout:
            output = (output + "\n[LXD互換ガード] " + gout[-2000:]).strip()
        if rg["returncode"] != 0:
            success = False
    return {
        "success": success,
        "output": output,
        "errors": result["stderr"],
        "node_guard": node_guard,
    }


# db.lck検出・除去再実行用ヘルパー (修復APIの多重起動防止ロック含む)
_fix_packages_lock = asyncio.Lock()


def _is_db_lock_error(text: str) -> bool:
    """pacmanのdb.lck残留エラーを検出する。"""
    if not text:
        return False
    low = text.lower()
    return ("db.lck" in low or "データベースをロック" in text
            or "could not lock database" in low or "failed to synchronize" in low
            or "ファイルが存在します" in text)


@app.post("/api/packages/fix")
async def fix_packages(req: Request):
    """Refresh databases and repair keyrings (pacman)."""
    # db.lck残留時は need_lck_confirm:true を返し、フロントの確認後に
    # {"remove_lock": true} 付きで再呼出しされるとロック除去後に再実行する。
    remove_lock = False
    try:
        body = await req.json()
        if isinstance(body, dict):
            remove_lock = bool(body.get("remove_lock") or body.get("remove_lck"))
    except Exception:
        remove_lock = False

    # 多重起動防止
    if _fix_packages_lock.locked():
        return {"success": False, "output": "", "errors": "修復処理が実行中のため、完了後に再試行してください。",
                "need_lck_confirm": False}
    async with _fix_packages_lock:
        removed_lck = False
        if remove_lock:
            r_rm = await run_cmd(_sudo(f"rm -f {shlex.quote(PACMAN_DB_LOCK)}"), timeout=15)
            removed_lck = r_rm["returncode"] == 0 and not await asyncio.to_thread(_pacman_dblock_exists)
            if not removed_lck:
                err = ((r_rm["stderr"] or r_rm["stdout"]).strip() or "ロックファイルが残っています")[:500]
                return {"success": False, "output": "", "errors": f"db.lckの削除に失敗しました: {err}",
                        "need_lck_confirm": False, "removed_lck": False}
        r1 = await run_cmd(_sudo("pacman -Syy --noconfirm"), timeout=300)
        r2 = await run_cmd(_sudo("pacman -S --noconfirm --needed archlinux-keyring cachyos-keyring"), timeout=300)
        success = (r1["returncode"] == 0) and (r2["returncode"] == 0)
        output = (r1["stdout"] + "\n" + r2["stdout"]).strip()
        errors = (r1["stderr"] + "\n" + r2["stderr"]).strip()
        resp = {
            "success": success,
            "output": output,
            "errors": errors,
        }
        if removed_lck:
            resp["removed_lck"] = True
        if not success and _is_db_lock_error(output + "\n" + errors):
            resp["need_lck_confirm"] = True
            try:
                resp["lck_exists"] = await asyncio.to_thread(_pacman_dblock_exists)
            except Exception:
                pass
        else:
            resp["need_lck_confirm"] = False
        return resp


@app.post("/api/packages/force-upgrade")
async def force_upgrade_packages():
    """Force full refresh + upgrade (pacman -Syyu)."""
    result = await run_cmd(_sudo("pacman -Syyu --noconfirm"), timeout=900)
    node_guard = ""
    output = result["stdout"] or ""
    if result["returncode"] == 0:
        rep = await _repair_node_simdjson_if_broken()
        node_guard = rep["message"]
        if node_guard:
            output = (output + "\n[nodejs互換ガード] " + node_guard).strip()
    return {
        "success": result["returncode"] == 0,
        "output": output,
        "errors": result["stderr"],
        "node_guard": node_guard,
    }


@app.post("/api/packages/autoremove")
async def autoremove_packages():
    """Remove orphaned packages (pacman -Qdtq)."""
    check = await run_cmd("pacman -Qdtq 2>/dev/null", timeout=30)
    orphans = [l.strip() for l in check["stdout"].splitlines() if l.strip()]
    if not orphans:
        return {"success": True, "output": "削除すべき孤立パッケージはありません", "errors": ""}
    result = await run_cmd(_sudo("pacman -Rns --noconfirm $(pacman -Qdtq)"), timeout=600)
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }


# ============================================================
# 3.5 Cachy-Update 互換チェック (公式 + AUR + Flatpak)
# ============================================================
# CachyOS の Cachy-Update (arch-update) と同じ方式:
#   公式: checkupdates / pacman -Qu
#   AUR: AURヘルパー (paru/yay/pikaur) の -Qua
#   Flatpak: flatpak remote-ls --updates
async def _detect_aur_helper() -> str | None:
    """利用可能なAURヘルパーを返す (arch-update と同じ優先順: paru/yay/pikaur)。

    arch-update.conf で NoAUR が指定されている場合は None。
    AURHelper= 指定があればそれを優先する。
    """
    username, home, _shell = get_primary_user()
    conf = os.path.join(home, ".config", "arch-update", "arch-update.conf")
    try:
        with open(conf, encoding="utf-8", errors="replace") as f:
            conf_text = f.read()
    except OSError:
        conf_text = ""
    if re.search(r"^[ \t]*NoAUR[ \t]*$", conf_text, re.M):
        return None
    m = re.search(r"^[ \t]*AURHelper[ \t]*=[ \t]*(paru|yay|pikaur)[ \t]*$", conf_text, re.M)
    if m:
        cand = [m.group(1)]
    else:
        cand = ["paru", "yay", "pikaur"]
    for helper in cand:
        r = await run_cmd(f"which {helper} 2>/dev/null", timeout=5)
        if r["returncode"] == 0:
            return helper
    return None


async def _flatpak_supported() -> bool:
    """Flatpak チェック対象かを返す (arch-update と同じ条件: flatpak有り+アプリ有り)。"""
    username, home, _shell = get_primary_user()
    conf = os.path.join(home, ".config", "arch-update", "arch-update.conf")
    try:
        with open(conf, encoding="utf-8", errors="replace") as f:
            if re.search(r"^[ \t]*NoFlatpak[ \t]*$", f.read(), re.M):
                return False
    except OSError:
        pass
    w = await run_cmd("which flatpak 2>/dev/null", timeout=5)
    if w["returncode"] != 0:
        return False
    # インストール済みアプリが1件もなければ対象外 (arch-update と同じ)
    lst = await run_cmd(_as_user_cmd(username, "flatpak list --columns=application 2>/dev/null"),
                        timeout=30, extra_env={"HOME": home})
    return bool(lst["stdout"].strip())


def _parse_pkg_lines(stdout: str) -> list[dict]:
    """checkupdates / aur-helper -Qua の1行出力を {name, info} にする。"""
    packages = []
    for line in (stdout or "").strip().split("\n"):
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if not line:
            continue
        # "[ignored]" 付きは arch-update と同様に除外
        if line.endswith("[ignored]"):
            continue
        name = line.split()[0]
        packages.append({"name": name, "info": line})
    return packages


def _parse_flatpak_updates(stdout: str) -> list[dict]:
    """flatpak remote-ls --updates の出力を {name, info} にする (name=Application ID)。"""
    packages = []
    for line in (stdout or "").strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        app_id = parts[0]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+(\.[A-Za-z0-9_.-]+)+", app_id):
            continue
        packages.append({"name": app_id, "info": line})
    return packages


@app.get("/api/packages/cachy-update")
async def cachy_update_check():
    """Cachy-Update と同じ確認処理 (公式 + AUR + Flatpak の更新を一覧化)。"""
    username, home, _shell = get_primary_user()

    # 公式リポジトリ
    chk = await run_cmd("which checkupdates", timeout=5)
    if chk["returncode"] == 0:
        r = await run_cmd("checkupdates 2>/dev/null", timeout=120)
    else:
        r = await run_cmd("pacman -Qu 2>/dev/null", timeout=120)
    packages = _parse_pkg_lines(r["stdout"])

    # AUR
    aur_helper = await _detect_aur_helper()
    aur_packages: list[dict] = []
    if aur_helper:
        ra = await run_cmd(
            _as_user_cmd(username, f"{aur_helper} --color never -Qua 2>/dev/null"),
            timeout=180, extra_env={"HOME": home},
        )
        aur_packages = _parse_pkg_lines(ra["stdout"])

    # Flatpak
    flatpak_packages: list[dict] = []
    flatpak_available = await _flatpak_supported()
    if flatpak_available:
        await run_cmd(_as_user_cmd(username, "flatpak update --appstream 2>/dev/null >/dev/null"),
                      timeout=180, extra_env={"HOME": home})
        rf = await run_cmd(
            _as_user_cmd(username, "flatpak remote-ls --updates --columns=application,version 2>/dev/null"),
            timeout=120, extra_env={"HOME": home},
        )
        flatpak_packages = _parse_flatpak_updates(rf["stdout"])

    total = len(packages) + len(aur_packages) + len(flatpak_packages)
    return {
        "packages": packages, "packages_count": len(packages),
        "aur": aur_packages, "aur_count": len(aur_packages), "aur_helper": aur_helper,
        "flatpak": flatpak_packages, "flatpak_count": len(flatpak_packages),
        "flatpak_available": flatpak_available,
        "count": total,
    }


@app.post("/api/packages/cachy-update/upgrade")
async def cachy_update_upgrade():
    """Cachy-Update と同じ一括更新 (公式 -> AUR -> Flatpak -> 孤立PKG除去 -> キャッシュ削除の順に更新)。
    デスクトップ版 cachy-update (arch-update full_upgrade.sh) と同等フロー。
    確認・レビューは --noconfirm/-y でスキップする。"""
    username, home, _shell = get_primary_user()
    logs: list[str] = []
    errors: list[str] = []
    overall = True

    r1 = await _pacman_sysupgrade(timeout=900)
    logs.append("[公式リポジトリ]\n" + (r1["stdout"] or "").strip())
    if r1["returncode"] != 0:
        overall = False
        errors.append("[公式リポジトリ]\n" + ((r1["stderr"] or r1["stdout"]) or "").strip())

    # simdjson の SONAME 変更で nodejs が壊れていれば、AUR手順の前に自動復旧する (7.8参照)
    if r1["returncode"] == 0:
        rep1 = await _repair_node_simdjson_if_broken()
        if rep1["message"]:
            logs.append("[nodejs互換ガード]\n" + rep1["message"])
            if rep1["broken"] and not rep1["repaired"]:
                overall = False
                errors.append("[nodejs互換ガード]\n" + rep1["message"])

    aur_helper = await _detect_aur_helper()
    if aur_helper:
        # AURヘルパーの -Syu でも公式側で除外した sqlite を上げ直さない
        aur_ignore = r1.get("ignore_args", "")
        r2 = await run_cmd(
            _as_user_cmd(username, f"{aur_helper} -Syu --noconfirm {aur_ignore}".strip()),
            timeout=1800, extra_env={"HOME": home})
        logs.append("[AUR]\n" + (r2["stdout"] or "").strip())
        if r2["returncode"] != 0:
            overall = False
            errors.append("[AUR]\n" + ((r2["stderr"] or r2["stdout"]) or "").strip())
    else:
        logs.append("[AUR]\nAURヘルパー (paru/yay/pikaur) がないためスキップしました")

    if await _flatpak_supported():
        r3 = await run_cmd(_sudo("flatpak update -y"), timeout=1800)
        logs.append("[Flatpak]\n" + (r3["stdout"] or "").strip())
        if r3["returncode"] != 0:
            overall = False
            errors.append("[Flatpak]\n" + ((r3["stderr"] or r3["stdout"]) or "").strip())
    else:
        logs.append("[Flatpak]\nFlatpak がない/アプリがないためスキップしました")

    # デスクトップ版と同様に孤立パッケージを除去する (レビュースキップ=自動除去)。
    r4 = await run_cmd("pacman -Qdtq 2>/dev/null", timeout=30)
    orphans = [l.strip() for l in (r4["stdout"] or "").splitlines() if l.strip()]
    if not orphans:
        logs.append("[孤立パッケージ]\n削除すべき孤立パッケージはありません")
    else:
        r5 = await run_cmd(_sudo("pacman -Rns --noconfirm $(pacman -Qdtq)"), timeout=600)
        logs.append("[孤立パッケージ]\n" + (r5["stdout"] or "").strip())
        if r5["returncode"] != 0:
            overall = False
            errors.append("[孤立パッケージ]\n" + ((r5["stderr"] or r5["stdout"]) or "").strip())

    # デスクトップ版と同様にパッケージキャッシュを削除する (paccache既定値: 旧3世代保持・未導入0)。
    chk_cache = await run_cmd("which paccache 2>/dev/null", timeout=5)
    if chk_cache["returncode"] != 0:
        logs.append("[キャッシュ]\npaccache がないためスキップしました")
    else:
        r6 = await run_cmd(_sudo("paccache -rk3"), timeout=600)
        r7 = await run_cmd(_sudo("paccache -ruk0"), timeout=600)
        logs.append("[キャッシュ]\n" + ((r6["stdout"] or "").strip() + "\n" + (r7["stdout"] or "").strip()).strip())
        if r6["returncode"] != 0 or r7["returncode"] != 0:
            overall = False
            errors.append("[キャッシュ]\n" + ((r6["stderr"] or "") + "\n" + (r7["stderr"] or "")).strip())

    # AUR手順でも再び壊れた場合に備えて最後にもう一度確認する (正常時は無言)
    rep_final = await _repair_node_simdjson_if_broken()
    if rep_final["message"]:
        logs.append("[nodejs互換ガード]\n" + rep_final["message"])
        if rep_final["broken"] and not rep_final["repaired"]:
            overall = False
            errors.append("[nodejs互換ガード]\n" + rep_final["message"])

    # LXD/sqlite 互換ガード (導入済みなら LXD の再起動確認と必要時の旧 sqlite 復旧まで行う)
    if os.path.exists("/usr/local/lib/cachyui/simdjson-node-guard.sh"):
        rg = await run_cmd(_sudo("/usr/local/lib/cachyui/simdjson-node-guard.sh --lxd-check"), timeout=900)
        gout = (rg["stdout"] or "").strip()
        if gout:
            logs.append("[LXD互換ガード]\n" + gout[-2000:])
        if rg["returncode"] != 0:
            overall = False
            err = ((rg["stderr"] or gout).strip() or "ガードがエラー終了しました")[:500]
            errors.append("[LXD互換ガード]\n" + err)

    return {
        "success": overall,
        "output": "\n\n".join(l for l in logs if l).strip()[-5000:],
        "errors": "\n\n".join(errors).strip()[-3000:],
    }


@app.post("/api/packages/upgrade-aur/{package_name}")
async def upgrade_aur_package(package_name: str):
    """AURパッケージを1件更新する (AURヘルパー経由・一般ユーザーで実行)。"""
    if not all(c.isalnum() or c in "-_+." for c in package_name):
        raise HTTPException(status_code=400, detail="Invalid package name")
    username, home, _shell = get_primary_user()
    aur_helper = await _detect_aur_helper()
    if not aur_helper:
        raise HTTPException(status_code=500, detail="AURヘルパー (paru/yay/pikaur) が見つかりません")
    result = await run_cmd(_as_user_cmd(username, f"{aur_helper} -S --noconfirm --needed {package_name}"),
                           timeout=1800, extra_env={"HOME": home})
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }


_FLATPAK_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+(\.[A-Za-z0-9_.-]+)+$")


@app.post("/api/packages/upgrade-flatpak")
async def upgrade_flatpak_package(req: Request):
    """Flatpakアプリを1件更新する。"""
    data = await _get_json(req)
    app_id = (data.get("app_id") or data.get("name") or "").strip()
    if not _FLATPAK_ID_RE.fullmatch(app_id or ""):
        raise HTTPException(status_code=400, detail="invalid flatpak app id")
    result = await run_cmd(_sudo(f"flatpak update -y {app_id}"), timeout=1800)
    return {
        "success": result["returncode"] == 0,
        "output": result["stdout"],
        "errors": result["stderr"],
    }



# ============================================================
# 4. Web Terminal (WebSocket + PTY)
# ============================================================
def _get_user_uid(username: str) -> int:
    """Get UID for a username from /etc/passwd."""
    try:
        pw = pwd.getpwnam(username)
        return pw.pw_uid
    except KeyError:
        return 1000


def _build_term_env(target_user: str, target_home: str, target_shell: str) -> dict:
    """Build environment for terminal process, including keyring/D-Bus vars like selfcode."""
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["COLORTERM"] = "truecolor"
    env["SHELL"] = target_shell
    env["USER"] = target_user
    env["LOGNAME"] = target_user
    env["HOME"] = target_home
    env["COLUMNS"] = "120"
    env["LINES"] = "30"

    # Add keyring / D-Bus environment (same as selfcode)
    uid = _get_user_uid(target_user)
    run_user_dir = f"/run/user/{uid}"
    if os.path.isdir(run_user_dir):
        env["XDG_RUNTIME_DIR"] = run_user_dir
        bus_path = os.path.join(run_user_dir, "bus")
        if os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
        keyring_dir = os.path.join(run_user_dir, "keyring")
        if os.path.isdir(keyring_dir):
            env["GNOME_KEYRING_CONTROL"] = keyring_dir

    # CLI ツールのインストール先を PATH に追加（selfcode と同じ扱い）。
    # opencode は ~/.opencode/bin、agy などは ~/.local/bin に入るため、
    # シェルの設定ファイルに依存せずターミナルから直接起動できるようにする。
    for extra_bin in (
        os.path.join(target_home, ".opencode", "bin"),
        os.path.join(target_home, ".local", "bin"),
    ):
        if os.path.isdir(extra_bin):
            env["PATH"] = f"{extra_bin}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"

    return env


def _sanitize_cwd(cwd: str) -> str:
    """Validate a client-supplied terminal working directory (returns '' when invalid)."""
    cwd = (cwd or "").strip()
    if not cwd or not cwd.startswith("/"):
        return ""
    if ".." in cwd.split("/") or any(ch in cwd for ch in ("\n", "\r", "\x00")):
        return ""
    if not os.path.isdir(cwd):
        return ""
    return cwd


_TERM_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_TERM_BUFFER_LIMIT = 512 * 1024  # replay buffer kept per detached session
_TERM_DEFAULT_COLS = 120
_TERM_DEFAULT_ROWS = 30

# session_id -> _TerminalSession. Sessions live independently of WebSockets so
# the shell keeps running after the browser (or tab) disconnects.
_TERM_SESSIONS: dict[str, "_TerminalSession"] = {}


class _TerminalClient:
    """Output queue for one WebSocket viewer attached to a terminal session."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=512)

    def send(self, data: bytes | None) -> None:
        """Queue output (or None = session ended) without blocking the PTY reader."""
        if self.queue.full():
            # Slow client: drop the oldest chunk to keep the session responsive.
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait(data)
        except asyncio.QueueFull:
            pass


class _TerminalSession:
    """A PTY-backed shell that survives WebSocket disconnects."""

    def __init__(self, session_id: str, pid: int, master_fd: int,
                 cols: int = _TERM_DEFAULT_COLS, rows: int = _TERM_DEFAULT_ROWS) -> None:
        self.id = session_id
        self.pid = pid
        self.master_fd = master_fd
        self.cols = cols
        self.rows = rows
        self.buffer = bytearray()
        self.clients: set[_TerminalClient] = set()
        self.lock = asyncio.Lock()
        self.alive = True
        self.reader_task: asyncio.Task | None = None

    async def read_loop(self) -> None:
        """Continuously drain the PTY, buffering output for reconnects."""
        loop = asyncio.get_running_loop()
        readable: asyncio.Future | None = None

        def _on_readable() -> None:
            if readable is not None and not readable.done():
                readable.set_result(None)

        try:
            loop.add_reader(self.master_fd, _on_readable)
            while True:
                readable = loop.create_future()
                await readable
                readable = None
                try:
                    data = os.read(self.master_fd, 4096)
                except (OSError, BlockingIOError):
                    break
                if not data:
                    break
                async with self.lock:
                    if not self.alive:
                        break
                    self.buffer.extend(data)
                    if len(self.buffer) > _TERM_BUFFER_LIMIT:
                        del self.buffer[:-_TERM_BUFFER_LIMIT]
                    for client in list(self.clients):
                        client.send(data)
        finally:
            try:
                loop.remove_reader(self.master_fd)
            except (OSError, ValueError):
                pass
            await self.finish()

    async def finish(self) -> None:
        """Mark the session dead and release resources (idempotent)."""
        async with self.lock:
            if not self.alive:
                return
            self.alive = False
            clients = list(self.clients)
            self.clients.clear()

        if _TERM_SESSIONS.get(self.id) is self:
            _TERM_SESSIONS.pop(self.id, None)

        try:
            os.close(self.master_fd)
        except OSError:
            pass

        for client in clients:
            client.send(None)

        try:
            os.waitpid(self.pid, os.WNOHANG)
        except (OSError, ChildProcessError):
            pass

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(1, min(cols, 1000))
        self.rows = max(1, min(rows, 1000))
        if not self.alive:
            return
        try:
            winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def _descendant_pids(self) -> list[int]:
        """Shell + all of its descendants (foreground jobs are separate groups)."""
        pids: list[int] = []
        try:
            proc = psutil.Process(self.pid)
            pids.extend(child.pid for child in proc.children(recursive=True))
        except (psutil.Error, OSError):
            pass
        pids.append(self.pid)
        return pids

    def terminate(self) -> None:
        """Kill the shell and all commands started in it, then let read_loop clean up."""
        _TERM_SESSIONS.pop(self.id, None)
        if not self.alive:
            return
        targets = self._descendant_pids()
        signalled = False
        for pid in targets:
            try:
                os.kill(pid, signal.SIGHUP)
                signalled = True
            except OSError:
                pass
        if not signalled:
            return
        asyncio.create_task(self._force_kill(targets))

    async def _force_kill(self, targets: list[int]) -> None:
        # Escalate if the shell or a job ignores SIGHUP.
        for sig, delay in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 1.0)):
            await asyncio.sleep(delay)
            if not self.alive:
                return
            for pid in targets:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass


def _create_terminal_session(session_id: str, cwd: str) -> _TerminalSession:
    """Fork a new PTY shell and register it in the session table."""
    target_user, target_home, target_shell = get_primary_user()
    env = _build_term_env(target_user, target_home, target_shell)
    start_dir = _sanitize_cwd(cwd)

    pid, master_fd = pty.fork()
    if pid == 0:
        # Child process: stdin, stdout, and stderr are automatically connected to slave PTY
        try:
            cur_uid = os.getuid()
            cur_user = pwd.getpwuid(cur_uid).pw_name if pwd.getpwuid(cur_uid) else ""

            cd_prefix = f"cd {shlex.quote(start_dir)} && " if start_dir else ""
            inner_cmd = f"{cd_prefix}exec {target_shell} -l"

            if cur_uid == 0 and cur_user != target_user:
                # Running as root: use setpriv for clean user switch (like selfcode)
                # setpriv replaces the process image directly, so job control works correctly
                if start_dir:
                    child_argv = [
                        "/usr/bin/setpriv",
                        f"--reuid={target_user}",
                        f"--regid={target_user}",
                        "--init-groups",
                        "--",
                        "/bin/bash",
                        "-c",
                        inner_cmd,
                    ]
                else:
                    child_argv = [
                        "/usr/bin/setpriv",
                        f"--reuid={target_user}",
                        f"--regid={target_user}",
                        "--init-groups",
                        "--",
                        target_shell,
                        "-l",
                    ]
                os.execvpe("/usr/bin/setpriv", child_argv, env)
            elif cur_user != target_user:
                # Non-root: switch via sudo + su (su is allowed in sudoers)
                if start_dir:
                    child_argv = ["/usr/bin/sudo", "/usr/bin/su", "-", target_user, "-c", inner_cmd]
                else:
                    child_argv = ["/usr/bin/sudo", "/usr/bin/su", "-", target_user]
                os.execvpe("/usr/bin/sudo", child_argv, env)
            else:
                # Already target_user: cd to home directory and launch login shell
                try:
                    os.chdir(start_dir or target_home)
                except Exception:
                    pass
                os.execvpe(target_shell, [target_shell, "-l"], env)
        except Exception:
            try:
                os.chdir(start_dir or target_home)
            except Exception:
                pass
            os.execlp(target_shell, target_shell, "-l")
        sys.exit(1)

    session = _TerminalSession(session_id, pid, master_fd)
    session.resize(_TERM_DEFAULT_COLS, _TERM_DEFAULT_ROWS)
    _TERM_SESSIONS[session_id] = session
    session.reader_task = asyncio.create_task(session.read_loop())
    return session


@app.websocket("/ws/terminal")
async def websocket_terminal(websocket: WebSocket, session: str = "", cwd: str = ""):
    """WebSocket viewer for a persistent PTY terminal session.

    The shell itself is owned by the server, keyed by `session` (normally a
    random id stored in the browser's localStorage). Closing the browser only
    detaches the viewer; output is buffered and the shell keeps running.
    Reconnecting with the same id replays the recent buffer and resumes it.
    Optional `cwd` is used only when a new session is created.
    """
    await websocket.accept()

    sid = (session or "").strip()
    if not _TERM_SESSION_RE.match(sid):
        sid = uuid.uuid4().hex

    # Attach to the existing session, or create one if it is gone/dead.
    for _ in range(2):
        sess = _TERM_SESSIONS.get(sid)
        if sess is not None and not sess.alive:
            _TERM_SESSIONS.pop(sid, None)
            sess = None
        if sess is None:
            sess = _create_terminal_session(sid, cwd)
            resumed = False
        else:
            resumed = True
        async with sess.lock:
            if not sess.alive:
                continue
            client = _TerminalClient()
            sess.clients.add(client)
            replay = bytes(sess.buffer)
            if replay:
                client.send(replay)
            break
    else:
        await websocket.close(code=1011)
        return

    try:
        await websocket.send_text(json.dumps(
            {"type": "session", "id": sid, "resumed": resumed},
            ensure_ascii=False,
        ))
    except Exception:
        async with sess.lock:
            sess.clients.discard(client)
        return

    async def writer() -> None:
        while True:
            data = await client.queue.get()
            if data is None:
                await websocket.send_text(json.dumps({"type": "exit"}))
                return
            await websocket.send_text(json.dumps(
                {"type": "output", "data": data.decode("utf-8", errors="replace")},
                ensure_ascii=False,
            ))

    async def reader() -> None:
        while True:
            msg = await websocket.receive_text()
            try:
                data = json.loads(msg)
                msg_type = data.get("type")
                if msg_type == "input":
                    inp_data = data.get("data", "")
                    if sess.alive:
                        os.write(sess.master_fd, inp_data.encode("utf-8"))
                elif msg_type == "resize":
                    cols = int(data.get("cols", _TERM_DEFAULT_COLS))
                    rows = int(data.get("rows", _TERM_DEFAULT_ROWS))
                    sess.resize(cols, rows)
            except (json.JSONDecodeError, OSError, ValueError):
                pass

    task_writer = asyncio.create_task(writer())
    task_reader = asyncio.create_task(reader())

    try:
        done, _ = await asyncio.wait(
            [task_writer, task_reader],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in done:
            if not task.cancelled():
                task.exception()  # mark retrieved to avoid noisy asyncio warnings
    finally:
        for task in (task_writer, task_reader):
            task.cancel()
        async with sess.lock:
            sess.clients.discard(client)
        try:
            await websocket.close()
        except Exception:
            pass
        # Detach only: never kill the shell here. It keeps running headless.


@app.post("/api/terminal/kill")
async def terminal_kill(req: Request):
    """Terminate a persistent terminal session by id."""
    data = await _get_json(req)
    sid = str(data.get("session") or "").strip()
    if not _TERM_SESSION_RE.match(sid):
        raise HTTPException(status_code=400, detail="invalid session id")

    sess = _TERM_SESSIONS.pop(sid, None)
    if sess is None:
        return {"success": True, "message": "セッションは既に終了しています"}
    sess.terminate()
    return {"success": True, "message": "セッションを終了しました"}


# ============================================================
# 5. Wi-Fi Management
# ============================================================
def parse_nmcli_wifi_list(output: str):
    """Parse nmcli terse output for Wi-Fi networks."""
    results = []
    for line in output.strip().split("\n"):
        if not line.strip():
            continue
        parts = re.split(r"(?<!\\):", line)
        parts = [p.replace(r"\:", ":").replace(r"\\", "\\") for p in parts]
        if len(parts) >= 6:
            in_use = parts[0].strip() == "*"
            ssid = parts[1].strip()
            bssid = parts[2].strip()
            signal_str = parts[3].strip()
            signal_val = int(signal_str) if signal_str.isdigit() else 0
            bars = parts[4].strip()
            security = parts[5].strip()
            chan = parts[6].strip() if len(parts) > 6 else ""
            freq = parts[7].strip() if len(parts) > 7 else ""

            if not ssid and not bssid:
                continue

            results.append({
                "in_use": in_use,
                "ssid": ssid or "(非公開ネットワーク)",
                "bssid": bssid,
                "signal": signal_val,
                "bars": bars,
                "security": security or "Open",
                "chan": chan,
                "freq": freq,
            })

    results.sort(key=lambda x: (not x["in_use"], -x["signal"]))
    return results


@app.get("/api/wifi/status")
async def wifi_status():
    """Get Wi-Fi status and current connection info."""
    which_nmcli = await run_cmd("which nmcli")
    nmcli_available = which_nmcli["returncode"] == 0

    if nmcli_available:
        radio = await run_cmd("nmcli radio wifi")
        wifi_enabled = radio["stdout"].strip().lower() == "enabled"

        dev_res = await run_cmd("nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device")
        wifi_devices = []
        active_conn = None

        for line in dev_res["stdout"].strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split(":")
            if len(parts) >= 3 and parts[1].strip() == "wifi":
                dev_name = parts[0].strip()
                dev_state = parts[2].strip()
                conn_name = parts[3].strip() if len(parts) > 3 else ""
                is_connected = dev_state in ("connected", "接続済み")
                wifi_devices.append({
                    "device": dev_name,
                    "state": dev_state,
                    "connection": conn_name,
                    "connected": is_connected,
                })
                if is_connected and conn_name:
                    active_conn = {
                        "ssid": conn_name,
                        "device": dev_name,
                        "state": dev_state,
                    }

        if active_conn:
            ip_res = await run_cmd(f"ip -4 addr show {shlex.quote(active_conn['device'])} 2>/dev/null | grep -oP '(?<=inet\\s)\\d+(\\.\\d+){{3}}' || true")
            active_conn["ip"] = ip_res["stdout"].strip()

            wifi_info = await run_cmd("nmcli -t -f IN-USE,SSID,BSSID,SIGNAL,BARS,SECURITY device wifi list 2>/dev/null")
            parsed = parse_nmcli_wifi_list(wifi_info["stdout"])
            for net in parsed:
                if net["in_use"] or net["ssid"] == active_conn["ssid"]:
                    active_conn["signal"] = net["signal"]
                    active_conn["security"] = net["security"]
                    active_conn["bssid"] = net["bssid"]
                    break

        return {
            "available": len(wifi_devices) > 0,
            "nmcli": True,
            "enabled": wifi_enabled,
            "connected": active_conn is not None,
            "current": active_conn,
            "devices": wifi_devices,
        }

    # Fallback when nmcli is not present
    wlan_ifaces = []
    try:
        for p in Path("/sys/class/net").iterdir():
            if (p / "wireless").exists() or (p / "phy80211").exists() or p.name.startswith("wl"):
                wlan_ifaces.append(p.name)
    except Exception:
        pass

    return {
        "available": len(wlan_ifaces) > 0,
        "nmcli": False,
        "enabled": len(wlan_ifaces) > 0,
        "connected": False,
        "current": None,
        "devices": [{"device": iface, "state": "unknown", "connected": False} for iface in wlan_ifaces],
        "message": "NetworkManager (nmcli) がインストールされていません。" if not nmcli_available else "",
    }


@app.get("/api/wifi/scan")
async def wifi_scan():
    """Scan for available Wi-Fi networks."""
    which_nmcli = await run_cmd("which nmcli")
    if which_nmcli["returncode"] != 0:
        return {
            "success": False,
            "networks": [],
            "error": "nmcli (NetworkManager) が必要です。sudo pacman -S --needed networkmanager を実行してください。",
        }

    scan_res = await run_cmd(_sudo("nmcli -t -f IN-USE,SSID,BSSID,SIGNAL,BARS,SECURITY,CHAN,FREQ device wifi list --rescan yes"), timeout=25)
    if scan_res["returncode"] != 0:
        scan_res = await run_cmd("nmcli -t -f IN-USE,SSID,BSSID,SIGNAL,BARS,SECURITY,CHAN,FREQ device wifi list", timeout=15)

    networks = parse_nmcli_wifi_list(scan_res["stdout"])
    return {
        "success": True,
        "networks": networks,
        "count": len(networks),
    }


@app.post("/api/wifi/connect")
async def wifi_connect(req: Request):
    """Connect to a Wi-Fi network."""
    data = await _get_json(req)
    ssid = data.get("ssid", "").strip()
    password = data.get("password", "").strip()
    bssid = data.get("bssid", "").strip()

    if not ssid:
        raise HTTPException(status_code=400, detail="SSID is required")

    if password:
        if bssid:
            cmd = _sudo(f'nmcli device wifi connect {shlex.quote(ssid)} password {shlex.quote(password)} bssid {shlex.quote(bssid)}')
        else:
            cmd = _sudo(f'nmcli device wifi connect {shlex.quote(ssid)} password {shlex.quote(password)}')
    else:
        if bssid:
            cmd = _sudo(f'nmcli device wifi connect {shlex.quote(ssid)} bssid {shlex.quote(bssid)}')
        else:
            cmd = _sudo(f'nmcli device wifi connect {shlex.quote(ssid)}')

    res = await run_cmd(cmd, timeout=45)
    success = res["returncode"] == 0
    return {
        "success": success,
        "message": res["stdout"].strip() if success else (res["stderr"].strip() or res["stdout"].strip() or "接続に失敗しました"),
    }


@app.post("/api/wifi/disconnect")
async def wifi_disconnect(req: Request):
    """Disconnect currently connected Wi-Fi."""
    data = await _get_json(req)
    ssid = data.get("ssid", "").strip()
    device = data.get("device", "").strip()

    if ssid:
        res = await run_cmd(_sudo(f'nmcli connection down id {shlex.quote(ssid)}'), timeout=15)
        if res["returncode"] == 0:
            return {"success": True, "message": f"{ssid} から切断しました"}

    if device:
        _validate_wifi_device(device)
        res = await run_cmd(_sudo(f'nmcli device disconnect {shlex.quote(device)}'), timeout=15)
        return {
            "success": res["returncode"] == 0,
            "message": res["stdout"].strip() or res["stderr"].strip(),
        }

    wifi_disconnect_cmd = (
        "nmcli -t -f DEVICE,TYPE device | grep ':wifi' | cut -d: -f1 | xargs -r -I{} nmcli device disconnect {}"
        if IS_ROOT
        else "sudo nmcli -t -f DEVICE,TYPE device | grep ':wifi' | cut -d: -f1 | xargs -r -I{} sudo nmcli device disconnect {}"
    )
    res = await run_cmd(wifi_disconnect_cmd, timeout=15)
    return {
        "success": res["returncode"] == 0,
        "message": "Wi-Fiを切断しました",
    }


@app.post("/api/wifi/forget")
async def wifi_forget(req: Request):
    """Forget / delete a saved Wi-Fi connection profile."""
    data = await _get_json(req)
    ssid = data.get("ssid", "").strip()
    if not ssid:
        raise HTTPException(status_code=400, detail="SSID is required")

    res = await run_cmd(_sudo(f'nmcli connection delete id {shlex.quote(ssid)}'), timeout=15)
    return {
        "success": res["returncode"] == 0,
        "message": res["stdout"].strip() or res["stderr"].strip(),
    }


@app.post("/api/wifi/toggle")
async def wifi_toggle(req: Request):
    """Turn Wi-Fi radio on/off."""
    data = await _get_json(req)
    enable = data.get("enable", True)
    cmd = _sudo("nmcli radio wifi on") if enable else _sudo("nmcli radio wifi off")
    res = await run_cmd(cmd, timeout=15)
    return {
        "success": res["returncode"] == 0,
        "message": res["stdout"].strip() or res["stderr"].strip(),
    }


# ============================================================
# 6. Disk Management (表示専用: パーティション操作は Disk Manager で行う)
# 表示内容は Disk Manager の「パーティション操作」と同じ構成。
# ============================================================
_DISK_WIPE_PATH_RE = re.compile(r"^/dev/(sd[a-z]+|hd[a-z]+|vd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")
_DISK_PART_DEV_RE = re.compile(r"^/dev/(sd[a-z]+\d*|hd[a-z]+\d*|vd[a-z]+\d*|nvme\d+n\d+p?\d*|mmcblk\d+p?\d*)$")
_DISK_MIB = 1024 * 1024


def _disk_fmt_bytes(n):
    try:
        n = int(n)
    except Exception:
        return "-"
    if n >= 1024**3:
        return f"{n / (1024**3):.2f} GB"
    if n >= 1024**2:
        return f"{n / (1024**2):.2f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _disk_preferred_mountpoint(node: dict) -> str:
    """lsblk の MOUNTPOINTS (複数形) から表示用マウント先を選ぶ。ルート (/) を最優先。"""
    points = node.get("mountpoints")
    if isinstance(points, list):
        points = [str(p).strip() for p in points if str(p).strip()]
        if "/" in points:
            return "/"
        if points:
            return points[0]
    return str(node.get("mountpoint") or "").strip()


def _disk_is_system_mountpoint(mp: str) -> bool:
    if not mp or mp.startswith("["):
        return False
    mp = os.path.normpath(mp.strip())
    if mp == "/" or mp == "/boot" or mp == "/boot/efi" or mp.startswith("/boot/"):
        return True
    for deny in ("/boot", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64",
                 "/proc", "/sys", "/dev", "/run", "/var", "/home", "/root",
                 "/opt", "/srv", "/tmp"):
        if mp == deny or mp.startswith(deny + "/"):
            return True
    return False


async def _disk_findmnt_source(mountpoint: str) -> str:
    r = await run_cmd(f"findmnt -n -o SOURCE {shlex.quote(mountpoint)} 2>/dev/null", timeout=5)
    if r["returncode"] != 0:
        return ""
    src = (r["stdout"] or "").strip().split("\n")[0].strip()
    if "[" in src:
        src = src.split("[")[0]
    return src if src.startswith("/dev/") else ""


async def _disk_system_disk() -> str:
    src = await _disk_findmnt_source("/")
    if not src.startswith("/dev/"):
        return ""
    r = await run_cmd(f"lsblk -n -o PKNAME {shlex.quote(src)} 2>/dev/null", timeout=5)
    parent = (r["stdout"] or "").strip().split("\n")[0].strip()
    if parent:
        return f"/dev/{parent}"
    return src


async def _disk_system_partitions() -> set:
    crit = set()
    for mp in ("/", "/boot", "/boot/efi"):
        src = await _disk_findmnt_source(mp)
        if src:
            crit.add(src)
    return crit


async def _disk_parted_parse_free(disk: str):
    table = ""
    bounds: dict[int, tuple[int, int]] = {}
    frees: list[dict] = []
    r = await run_cmd(f"parted -s {shlex.quote(disk)} unit B print free 2>/dev/null", timeout=30)
    out = (r["stdout"] or "") + (r["stderr"] or "")
    if r["returncode"] != 0:
        low = out.lower()
        if ("unknown" in low or "認識できません" in out
                or "unrecognised" in low or "unrecognized" in low):
            return "unknown", bounds, frees
        return table, bounds, frees
    for line in out.split("\n"):
        s = line.strip()
        low = s.lower()
        if "パーティションテーブル" in s or "partition table" in low:
            if "gpt" in low:
                table = "gpt"
            elif "msdos" in low or "mbr" in low:
                table = "msdos"
            else:
                table = s.split(":")[-1].strip()
            continue
        m_free = re.match(r"^(\d+)B\s+(\d+)B\s+(\d+)B\s+.*(?:空き|free)", s, re.I)
        if m_free and not re.match(r"^\d+\s", s):
            try:
                frees.append({"start_bytes": int(m_free.group(1)),
                              "end_bytes": int(m_free.group(2)),
                              "size_bytes": int(m_free.group(3))})
            except Exception:
                pass
            continue
        m_part = re.match(r"^(\d+)\s+(\d+)B\s+(\d+)B\s+(\d+)B", s)
        if m_part:
            try:
                bounds[int(m_part.group(1))] = (int(m_part.group(2)), int(m_part.group(3)))
            except Exception:
                pass
    return table, bounds, frees


async def _disk_part_number(disk: str, part: str):
    disk_base = os.path.basename(disk)
    part_base = os.path.basename(part)
    try:
        with open(f"/sys/block/{disk_base}/{part_base}/partition", "r") as f:
            return int(f.read().strip())
    except Exception:
        pass
    try:
        suffix = part_base[len(disk_base):] if part_base.startswith(disk_base) else part_base
        suffix = suffix.lstrip("p")
        if suffix.isdigit():
            return int(suffix)
    except Exception:
        pass
    return None


@app.get("/api/disks/info")
async def disks_info():
    """ディスク＋パーティション＋空き領域の一覧 (Disk Manager のパーティション操作と同構成・表示専用)。"""
    lsblk_cols = ("NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MOUNTPOINTS,LABEL,UUID,PARTLABEL,PARTTYPE,"
                  "PARTUUID,FSUSED,FSAVAIL,FSUSE%,MODEL,SERIAL,TRAN")
    lsblk_res = await run_cmd(f"lsblk -J -b -o {lsblk_cols} 2>/dev/null", timeout=10)
    try:
        blk_data = json.loads(lsblk_res["stdout"] or "{}")
    except (json.JSONDecodeError, KeyError):
        blk_data = {}
    if lsblk_res["returncode"] != 0 and not blk_data.get("blockdevices"):
        # 古い util-linux は MOUNTPOINTS 列に非対応のため、単数形で再試行する
        lsblk_res = await run_cmd(
            f"lsblk -J -b -o {lsblk_cols.replace('MOUNTPOINTS,', '')} 2>/dev/null", timeout=10)
        try:
            blk_data = json.loads(lsblk_res["stdout"] or "{}")
        except (json.JSONDecodeError, KeyError):
            return {"devices": []}

    sys_disk = await _disk_system_disk()
    sys_parts = await _disk_system_partitions()

    devices = []
    for dev in blk_data.get("blockdevices", []) or []:
        if dev.get("type") != "disk":
            continue
        name = dev.get("name", "")
        disk = f"/dev/{name}"
        if not _DISK_WIPE_PATH_RE.match(disk):
            continue
        try:
            size_bytes = int(dev.get("size", 0) or 0)
        except Exception:
            size_bytes = 0
        model = (dev.get("model") or "").strip()
        serial = (dev.get("serial") or "").strip()
        tran = (dev.get("tran") or "").strip()
        table, bounds, frees = await _disk_parted_parse_free(disk)
        partitions = []
        has_mount = bool(dev.get("mountpoint"))
        for child in dev.get("children") or []:
            if (child.get("type") or "") not in ("part", "raid", "lvm"):
                continue
            cname = child.get("name", "")
            cpath = f"/dev/{cname}"
            if not _DISK_PART_DEV_RE.match(cpath):
                continue
            try:
                csize = int(child.get("size", 0) or 0)
            except Exception:
                csize = 0
            cmount = _disk_preferred_mountpoint(child)
            if cmount:
                has_mount = True
            try:
                used = int(child.get("fsused", 0) or 0)
            except Exception:
                used = 0
            try:
                avail = int(child.get("fsavail", 0) or 0)
            except Exception:
                avail = 0
            use_pct = (child.get("fsuse%") or "").strip()
            num = await _disk_part_number(disk, cpath)
            start_b, end_b = bounds.get(num, (0, 0)) if num else (0, 0)
            partitions.append({
                "name": cname, "path": cpath, "number": num,
                "start_bytes": start_b, "end_bytes": end_b,
                "size_bytes": csize, "size": _disk_fmt_bytes(csize),
                "fstype": (child.get("fstype") or "").strip(),
                "label": (child.get("label") or "").strip(),
                "uuid": (child.get("uuid") or "").strip(),
                "partlabel": (child.get("partlabel") or "").strip(),
                "parttype": (child.get("parttype") or "").strip(),
                "mountpoint": cmount,
                "system_part": (cpath in sys_parts) or _disk_is_system_mountpoint(cmount),
                "used_bytes": used, "used": _disk_fmt_bytes(used) if used else "",
                "avail_bytes": avail, "avail": _disk_fmt_bytes(avail) if avail else "",
                "use_percent": use_pct,
            })
        free_list = []
        for f in frees:
            try:
                fsize = int(f.get("size_bytes", 0) or 0)
            except Exception:
                continue
            if fsize < _DISK_MIB:
                continue
            free_list.append({**f, "size": _disk_fmt_bytes(fsize)})
        needs_init = (table in ("", "unknown")) and not partitions and not free_list
        label = f"/dev/{name} - {_disk_fmt_bytes(size_bytes)}"
        if model:
            label += f" ({model})"
        if serial:
            label += f" [{serial}]"
        if tran:
            label += f" ({tran})"
        devices.append({"path": disk, "name": name,
                        "size": _disk_fmt_bytes(size_bytes), "size_bytes": size_bytes,
                        "model": model, "serial": serial, "tran": tran, "label": label,
                        "table": table or "不明",
                        "needs_init": needs_init,
                        "partitions": partitions, "free_spaces": free_list,
                        "has_mount": has_mount, "is_system": (disk == sys_disk)})
    return {"devices": devices}


# ============================================================
# 7. cachy-UI Management & System Control
# ============================================================
# --- selfcode: 別ポートを公開せず cachy-UI と同一オリジンで右ペインに埋め込む ---
SELFCODE_PORT = int(os.environ.get("SELFCODE_PORT", "3339"))
# インストール先は selfcode 専用の workspace (cachy-UI の git ワークスペース外)
SELFCODE_DIR = Path(get_primary_user()[1]) / "workspace" / "selfcode" / "selfcode-main"
# 旧インストール先もインストール済みとして扱う (既存環境を壊さないため)
SELFCODE_LEGACY_DIR = Path("/opt/lxd-data/selfcode")
SELFCODE_UPSTREAM = f"http://127.0.0.1:{SELFCODE_PORT}"
SELFCODE_PREFIX = "/selfcode"
# インストールはターミナルから同梱スクリプトを実行する (進捗・エラーを確認できるようにするため)

# --- Disk Manager: 別ポートを公開せず cachy-UI と同一オリジンで右ペインに埋め込む ---
DISKMANAGER_PORT = int(os.environ.get("DISKMANAGER_PORT", "3361"))
DISKMANAGER_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "diskmanager" / "diskmanager-main"
)
DISKMANAGER_LEGACY_DIR = Path("/opt/diskmanager")
DISKMANAGER_UPSTREAM = f"http://127.0.0.1:{DISKMANAGER_PORT}"
DISKMANAGER_PREFIX = "/diskmanager"

# --- VM Manager: 別ポートを公開せず cachy-UI と同一オリジンで右ペインに埋め込む ---
VMMANAGER_PORT = int(os.environ.get("VMMANAGER_PORT", "8090"))
VMMANAGER_WEBSOCKIFY_PORT = int(os.environ.get("VMMANAGER_WEBSOCKIFY_PORT", "6080"))
VMMANAGER_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "vmmanager" / "vmmanager-main"
)
VMMANAGER_LEGACY_DIR = Path("/opt/vm-manage")
VMMANAGER_UPSTREAM = f"http://127.0.0.1:{VMMANAGER_PORT}"
VMMANAGER_PREFIX = "/vmmanager"

# --- Easy LXD: 別ポートを公開せず cachy-UI と同一オリジンで右ペインに埋め込む ---
EASYLXD_PORT = int(os.environ.get("EASYLXD_PORT", "3329"))
EASYLXD_DIR = Path(get_primary_user()[1]) / "workspace" / "easylxd" / "easylxd-main"
EASYLXD_LEGACY_DIR = Path("/opt/easy-lxd")
EASYLXD_UPSTREAM = f"http://127.0.0.1:{EASYLXD_PORT}"
EASYLXD_PREFIX = "/easylxd"


class _SelfcodeNoRedirect(urllib.request.HTTPRedirectHandler):
    """アップストリームのリダイレクトはそのままクライアントへ渡す。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SELFCODE_OPENER = urllib.request.build_opener(_SelfcodeNoRedirect)


# selfcode の URL リテラルとして現れるトップレベル.path のみを書き換える。
# `"/"` や `dirPath + "/"`, `"/action"` (URL の末尾に連結する断片) は
# ファイルパス区切り・URL 断片なので書き換えてはいけない。
_SELFCODE_URL_RE = re.compile(
    r'(["\'`])/((?:api/|css/|js/|xterm|monaco|sw\.js|terminal\?)[^"\'`]*)'
)


def _response_header(headers: dict, name: str, default: str = "") -> str:
    """HTTP ヘッダ名の大文字小文字を区別せず取得する。"""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return default


def _hide_app_update_button(text: str, css: str) -> str:
    """アプリ自身の更新ボタンを隠す (cachy-UI 側のアップデートに統一するため)。

    要素そのものを削除すると JS の getElementById が壊れることがあるため CSS で隠す。
    """
    if "</head>" not in text or "data-cachyui-hide-update" in text:
        return text
    style = f'<style data-cachyui-hide-update>{css}</style>'
    return text.replace("</head>", style + "</head>", 1)


def _rewrite_selfcode_body(content_type: str, raw: bytes) -> bytes:
    """selfcode の URL を /selfcode/ 配下に書き換えて同一オリジンで動かす。

    JSON 応答のファイルパスなどを壊さないよう、HTML/JS/CSS のみを対象にする。
    """
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(text, "#btn-update { display:none !important; }")
    # Service Worker はスクリプトのある /selfcode/ 配下で登録する必要がある
    text = text.replace(
        '.register("/sw.js", { scope: "/" })',
        f'.register("{SELFCODE_PREFIX}/sw.js", '
        f'{{ scope: "{SELFCODE_PREFIX}/" }})',
    )
    text = _SELFCODE_URL_RE.sub(
        lambda m: f'{m.group(1)}{SELFCODE_PREFIX}/{m.group(2)}', text
    )
    return text.encode("utf-8") if text != original else raw


# Disk Manager は '/api/...' の他に '/app.js' などの絶対パスを使う。
# ファイルパスを表す文字列 ('/dev/', '/mnt/' など) は書き換えない。
_DISKMANAGER_URL_RE = re.compile(
    r'(["\'`])/((?:api/|app\.css|app\.js|pane\.css|pane\.js|favicon\.svg)[^"\'`]*)'
)


def _rewrite_diskmanager_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, '[data-page="update"] { display:none !important; }'
        )
    text = text.replace(
        "frame.src = '/' + page + '.html'",
        f"frame.src = '{DISKMANAGER_PREFIX}/' + page + '.html'",
    )
    text = text.replace(
        "location.replace('/#' + name)",
        f"location.replace('{DISKMANAGER_PREFIX}/#' + name)",
    )
    text = text.replace(
        "location.href='/'", f"location.href='{DISKMANAGER_PREFIX}/'"
    )
    text = _DISKMANAGER_URL_RE.sub(
        lambda m: f"{m.group(1)}{DISKMANAGER_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


# selfEx は '/api/...' を fetch する。ファイルパス ('/mnt/...' など) は書き換えない。
_SELFEX_URL_RE = re.compile(r'(["\'`])/(api(?:/[^"\'`]*)?)')


def _rewrite_selfex_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(text, "#btn-update { display:none !important; }")
    # ターミナルの WebSocket URL は location.host を使って組み立てられる
    text = text.replace(
        "location.host}/ws/terminal?", f"location.host}}{SELFEX_PREFIX}/ws/terminal?"
    )
    text = text.replace('"/favicon.svg"', f'"{SELFEX_PREFIX}/favicon.svg"')
    text = _SELFEX_URL_RE.sub(
        lambda m: f"{m.group(1)}{SELFEX_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


# VM Manager は Flask の url_for で /static/... を生成するほか、
# /api/, /vm/, /tools/, /novnc/ の絶対パスを使う。ファイルパスは書き換えない。
_VMMANAGER_URL_RE = re.compile(
    r'(["\'`])/(api/|static/|vm/|tools/|novnc/)[^"\'`]*'
)
# トップページ ("/") は _VMMANAGER_URL_RE では拾えず素通りするため、
# href 等の属性と location.href / fetch の "/" だけを対象に書き換える。
# 書き換えないと埋め込み iframe 内で cachy-UI の "/" へ遷移して入れ子になる。
# split('/') や '/' + prefix (IP 表記) のような通常の文字列は対象外にする。
_VMMANAGER_ROOT_ATTR_RE = re.compile(r'\b(href|src|action)(\s*=\s*)(["\'])/\3')
_VMMANAGER_ROOT_JS_RE = re.compile(
    r'((?:window\.)?location(?:\.href)?\s*=\s*'
    r'|(?:window\.)?location\.(?:replace|assign)\s*\(\s*'
    r'|fetch\s*\(\s*)(["\'])/\2'
)
_VMMANAGER_WS_URL_RE = re.compile(
    r'(wss?://[^"\'`/]+)/(websockify)'
)


def _rewrite_vmmanager_location(location: str) -> str:
    """VM Manager からのリダイレクト先を cachy-UI の /vmmanager/ 配下にする。

    絶対パス ("/", "/vm/...") とアップストリーム自身への絶対 URL だけを
    対象にし、外部 URL はそのまま返す。
    """
    if not location:
        return location
    parsed = urllib.parse.urlparse(location)
    upstream_netloc = urllib.parse.urlparse(VMMANAGER_UPSTREAM).netloc
    if parsed.scheme or parsed.netloc:
        if parsed.netloc != upstream_netloc:
            return location
    elif not parsed.path.startswith("/"):
        return location
    path = parsed.path or "/"
    if path == VMMANAGER_PREFIX or path.startswith(VMMANAGER_PREFIX + "/"):
        prefixed = path
    else:
        prefixed = f"{VMMANAGER_PREFIX}{path}"
    suffix = ""
    if parsed.query:
        suffix += "?" + parsed.query
    if parsed.fragment:
        suffix += "#" + parsed.fragment
    return prefixed + suffix


def _rewrite_vmmanager_body(content_type: str, raw: bytes, host: str | None = None) -> bytes:
    if not any(
        t in content_type
        for t in ("text/html", "javascript", "text/css", "application/json")
    ):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, "#btn-server-update { display:none !important; }"
        )
    # WebSocket URL は location.host を使って組み立てられるため個別に対応する
    text = text.replace(
        "location.host}/ws/ssh/", f"location.host}}{VMMANAGER_PREFIX}/ws/ssh/"
    )
    # JSON 応答の ws_url はアップストリームの request.host (127.0.0.1:8090) が入る。
    # ブラウザが接続すべきは cachy-UI のオリジンなので、受け取った Host で差し替える。
    # ここでパスも付与しておかないと、下の共通置換で /vmmanager/ が二重に付く。
    if "application/json" in content_type and host:
        text = re.sub(
            r'("ws_url"\s*:\s*")wss?://[^"\/]+/websockify',
            lambda m: f'{m.group(1)}wss://{host}{VMMANAGER_PREFIX}/websockify',
            text,
        )
    text = _VMMANAGER_WS_URL_RE.sub(
        lambda m: f"{m.group(1)}{VMMANAGER_PREFIX}/{m.group(2)}", text
    )
    # JSON 以外は絶対パスを書き換える (ファイルパスは対象にしない)
    if "application/json" not in content_type:
        text = _VMMANAGER_URL_RE.sub(
            lambda m: f"{m.group(1)}{VMMANAGER_PREFIX}/{m.group(2)}{m.group(0).split('/', 2)[2]}",
            text,
        )
        # トップページ "/" へのリンク・遷移・fetch は対象を絞って書き換える
        text = _VMMANAGER_ROOT_ATTR_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{VMMANAGER_PREFIX}/{m.group(3)}",
            text,
        )
        text = _VMMANAGER_ROOT_JS_RE.sub(
            lambda m: f"{m.group(1)}{m.group(2)}{VMMANAGER_PREFIX}/{m.group(2)}",
            text,
        )
    return text.encode("utf-8") if text != original else raw


_EASYLXD_URL_RE = re.compile(r'(["\'`])/(api/[^"\'`]*|favicon\.svg)')


def _rewrite_easylxd_body(content_type: str, raw: bytes) -> bytes:
    if not any(t in content_type for t in ("text/html", "javascript", "text/css")):
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    original = text
    if "text/html" in content_type:
        text = _hide_app_update_button(
            text, "#serverUpdateBtn { display:none !important; }"
        )
    text = text.replace(
        "location.host}/ws/terminal?", f"location.host}}{EASYLXD_PREFIX}/ws/terminal?"
    )
    text = _EASYLXD_URL_RE.sub(
        lambda m: f"{m.group(1)}{EASYLXD_PREFIX}/{m.group(2)}", text
    )
    return text.encode("utf-8") if text != original else raw


@app.get("/api/selfcode/status")
async def selfcode_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc = await run_cmd("systemctl is-enabled selfcode 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (SELFCODE_DIR, SELFCODE_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        state = await run_cmd("systemctl is-active selfcode 2>/dev/null", timeout=5)
        active = state["returncode"] == 0
    return {
        "installed": installed,
        "active": active,
        "url": f"{SELFCODE_PREFIX}/" if installed else None,
    }


@app.get(SELFCODE_PREFIX)
async def selfcode_root_redirect():
    return RedirectResponse(url=f"{SELFCODE_PREFIX}/")


@app.api_route(
    SELFCODE_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def selfcode_proxy(request: Request, asset_path: str):
    """selfcode の HTTP を cachy-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{SELFCODE_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
        status, raw, resp_headers = resp.status, resp.read(), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        status, raw, resp_headers = exc.code, exc.read(), dict(exc.headers.items())
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"selfcode に接続できません: {exc}")

    content_type = _response_header(resp_headers, "Content-Type")
    raw = _rewrite_selfcode_body(content_type, raw)
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    location = _response_header(resp_headers, "Location")
    if location:
        out_headers["Location"] = (
            SELFCODE_PREFIX + location if location.startswith("/") else location
        )
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw,
        status_code=status,
        headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(SELFCODE_PREFIX + "/{ws_path:path}")
async def selfcode_websocket(websocket: WebSocket, ws_path: str):
    """selfcode の WebSocket (terminal など) を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{SELFCODE_PORT}/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("selfcode WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass



@app.get("/api/easylxd/status")
async def easylxd_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc = await run_cmd("systemctl is-enabled easy-lxd 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (EASYLXD_DIR, EASYLXD_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        state = await run_cmd("systemctl is-active easy-lxd 2>/dev/null", timeout=5)
        active = state["returncode"] == 0
    return {
        "installed": installed,
        "active": active,
        "url": f"{EASYLXD_PREFIX}/" if installed else None,
    }


@app.get(EASYLXD_PREFIX)
async def easylxd_root_redirect():
    return RedirectResponse(url=f"{EASYLXD_PREFIX}/")


@app.api_route(
    EASYLXD_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def easylxd_proxy(request: Request, asset_path: str):
    """Easy LXD を cachy-UI と同一オリジン・同一ポートで中継する。

    /api/.../stream は SSE なのでストリーミングのまま転送する。
    """
    target = f"{EASYLXD_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    # インスタンス作成の SSE は apt 更新や Tailscale 設定で数分かかるため、
    # 既定の 30 秒で切れないよう長めのタイムアウトを使う。
    upstream_timeout = 1800 if asset_path.startswith("api/") and asset_path.endswith("/stream") else 30
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=upstream_timeout)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_easylxd_body(content_type, raw)
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw, status_code=exc.code, headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Easy LXD に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-cache"

    if content_type.startswith("text/event-stream"):

        def _stream():
            try:
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    yield chunk
            finally:
                resp.close()

        return StreamingResponse(
            _stream(), status_code=resp.status, headers=out_headers,
            media_type=content_type or "text/event-stream",
        )

    raw = resp.read()
    resp.close()
    raw = _rewrite_easylxd_body(content_type, raw)
    return Response(
        content=raw, status_code=resp.status, headers=out_headers,
        media_type=content_type or None,
    )


@app.websocket(EASYLXD_PREFIX + "/ws/{ws_path:path}")
async def easylxd_websocket(websocket: WebSocket, ws_path: str):
    """Easy LXD のターミナル WebSocket を同一オリジンで双方向中継する。"""
    await websocket.accept()
    uri = f"ws://127.0.0.1:{EASYLXD_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("Easy LXD WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.get("/api/vmmanager/status")
async def vmmanager_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc = await run_cmd("systemctl is-enabled vm-manage 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (VMMANAGER_DIR, VMMANAGER_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        state = await run_cmd("systemctl is-active vm-manage 2>/dev/null", timeout=5)
        active = state["returncode"] == 0
    return {
        "installed": installed,
        "active": active,
        "url": f"{VMMANAGER_PREFIX}/" if installed else None,
    }


@app.get(VMMANAGER_PREFIX)
async def vmmanager_root_redirect():
    return RedirectResponse(url=f"{VMMANAGER_PREFIX}/")


@app.api_route(
    VMMANAGER_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def vmmanager_proxy(request: Request, asset_path: str):
    """VM Manager を cachy-UI と同一オリジン・同一ポートで中継する。"""
    target = f"{VMMANAGER_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
        status, raw, resp_headers = (
            resp.status, resp.read(), dict(resp.headers.items())
        )
        resp.close()
    except urllib.error.HTTPError as exc:
        status, raw, resp_headers = (
            exc.code, exc.read(), dict(exc.headers.items())
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"VM Manager に接続できません: {exc}")

    content_type = _response_header(resp_headers, "Content-Type")
    raw = _rewrite_vmmanager_body(content_type, raw, request.headers.get("host"))
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    # Flask の redirect (url_for) は "/" や "/vm/..." を返すため、
    # そのままでは cachy-UI 直下への遷移 (入れ子) になる。配下に付け替えて渡す。
    location = _response_header(resp_headers, "Location")
    if location:
        out_headers["Location"] = _rewrite_vmmanager_location(location)
    out_headers["Cache-Control"] = "no-store"
    return Response(
        content=raw, status_code=status, headers=out_headers,
        media_type=content_type or None,
    )


async def _vmmanager_ws_relay(websocket: WebSocket, uri: str, subprotocol: str | None = None):
    await websocket.accept(subprotocol=subprotocol)
    cookie = websocket.headers.get("cookie")
    extra_headers = {"Cookie": cookie} if cookie else None
    try:
        async with websockets.connect(
            uri, max_size=None, open_timeout=10, additional_headers=extra_headers
        ) as upstream:
            async def browser_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await upstream.send(data)
                    elif message.get("text") is not None:
                        await upstream.send(message["text"])

            async def upstream_to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_upstream()),
                asyncio.create_task(upstream_to_browser()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("VM Manager WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.websocket(VMMANAGER_PREFIX + "/ws/{ws_path:path}")
async def vmmanager_ws(websocket: WebSocket, ws_path: str):
    """SSH ターミナルなどの WebSocket を中継する。"""
    uri = f"ws://127.0.0.1:{VMMANAGER_PORT}/ws/{ws_path}"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    await _vmmanager_ws_relay(websocket, uri)


@app.websocket(VMMANAGER_PREFIX + "/websockify")
async def vmmanager_websockify(websocket: WebSocket):
    """noVNC の websockify (127.0.0.1:6080) を同一オリジンで中継する。"""
    uri = f"ws://127.0.0.1:{VMMANAGER_WEBSOCKIFY_PORT}/"
    if websocket.url.query:
        uri += "?" + websocket.url.query
    # noVNC は binary サブプロトコルを要求する。ブラウザは要求した
    # サブプロトコルが応答されないとハンドシェイクを失敗させるため、
    # 中継側でも同じ値を返す (websockify の CompatibleWebSocket と同等)。
    offered = [
        p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",")
    ]
    subprotocol = "binary" if "binary" in offered else None
    await _vmmanager_ws_relay(websocket, uri, subprotocol)


@app.get("/api/diskmanager/status")
async def diskmanager_status():
    """インストール状態と、同一オリジンでの表示 URL を返す。"""
    svc = await run_cmd("systemctl is-enabled diskmanager 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (DISKMANAGER_DIR, DISKMANAGER_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)
    active = False
    if installed:
        state = await run_cmd("systemctl is-active diskmanager 2>/dev/null", timeout=5)
        active = state["returncode"] == 0
    return {
        "installed": installed,
        "active": active,
        "url": f"{DISKMANAGER_PREFIX}/" if installed else None,
    }


@app.get(DISKMANAGER_PREFIX)
async def diskmanager_root_redirect():
    return RedirectResponse(url=f"{DISKMANAGER_PREFIX}/")


@app.api_route(
    DISKMANAGER_PREFIX + "/{asset_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
)
async def diskmanager_proxy(request: Request, asset_path: str):
    """Disk Manager を cachy-UI と同一オリジン・同一ポートで中継する。

    /api/log-stream は SSE なのでストリーミングのまま転送する。
    """
    target = f"{DISKMANAGER_UPSTREAM}/{asset_path}"
    if request.url.query:
        target += "?" + request.url.query
    body = await request.body()
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length", "connection", "accept-encoding")
    }
    headers["Accept-Encoding"] = "identity"
    upstream = urllib.request.Request(
        target, data=body if body else None, headers=headers, method=request.method
    )
    try:
        resp = await asyncio.to_thread(
            lambda: _SELFCODE_OPENER.open(upstream, timeout=30)
        )
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        resp_headers = dict(exc.headers.items())
        content_type = _response_header(resp_headers, "Content-Type")
        raw = _rewrite_diskmanager_body(content_type, raw)
        excluded = {
            "content-length", "transfer-encoding", "connection",
            "content-encoding", "etag", "content-type", "location",
        }
        out_headers = {
            k: v for k, v in resp_headers.items() if k.lower() not in excluded
        }
        out_headers["Cache-Control"] = "no-store"
        return Response(
            content=raw,
            status_code=exc.code,
            headers=out_headers,
            media_type=content_type or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Disk Manager に接続できません: {exc}")

    resp_headers = dict(resp.headers.items())
    content_type = _response_header(resp_headers, "Content-Type")
    excluded = {
        "content-length", "transfer-encoding", "connection",
        "content-encoding", "etag", "content-type", "location",
    }
    out_headers = {
        k: v for k, v in resp_headers.items() if k.lower() not in excluded
    }
    out_headers["Cache-Control"] = "no-cache"

    if content_type.startswith("text/event-stream"):

        def _stream():
            try:
                while True:
                    chunk = resp.read(4096)
                    if not chunk:
                        break
                    yield chunk
            finally:
                resp.close()

        return StreamingResponse(
            _stream(), status_code=resp.status, headers=out_headers,
            media_type=content_type or "text/event-stream",
        )

    raw = resp.read()
    resp.close()
    raw = _rewrite_diskmanager_body(content_type, raw)
    return Response(
        content=raw,
        status_code=resp.status,
        headers=out_headers,
        media_type=content_type or None,
    )


# ============================================================
# 7.x リモートデスクトップ: selfRDP を cachy-UI に内蔵
# ============================================================
# SelfRDP (https://github.com/hirogura/selfrdp.git) の IronRDP WASM クライアントと
# Devolutions Gateway をこの PC 専用 (接続先 127.0.0.1:3389) で動かす。
# ブラウザからは cachy-UI の 3355 番だけを見せ、WASM ファイルの配信と
# Gateway への WebSocket 中継を cachy-UI が行うため、公開ポートは増やさない。
# SelfRDP 本体は 7171 (Gateway) / 7172 (制御 API) のループバックのみで動作する。
SELFRDP_DIR = Path(get_primary_user()[1]) / "workspace" / "selfrdp" / "selfrdp-main"
SELFRDP_LEGACY_DIR = Path("/opt/selfrdp")
SELFRDP_ASSETS = SELFRDP_DIR / "iron-assets"
SELFRDP_LEGACY_ASSETS = SELFRDP_LEGACY_DIR / "iron-assets"
SELFRDP_CONTROL_URL = "http://127.0.0.1:7172"
SELFRDP_GATEWAY_WS = "ws://127.0.0.1:7171/jet/rdp"
SELFRDP_TARGET = "127.0.0.1"  # この PC 専用。UI からは変更できない。
SELFRDP_SERVICES = ("selfrdp-gateway.service", "selfrdp.service")


def _selfrdp_installed() -> bool:
    """SelfRDP のクライアント資産が配置されているか (旧インストール先も許容)。"""
    return (
        (SELFRDP_ASSETS / "pkg/ironrdp_web.js").is_file()
        or (SELFRDP_LEGACY_ASSETS / "pkg/ironrdp_web.js").is_file()
    )


def _selfrdp_control_get(path: str) -> dict:
    """SelfRDP の制御 API (127.0.0.1:7172) へ GET して JSON を返す。"""
    with urllib.request.urlopen(SELFRDP_CONTROL_URL + path, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


@app.get("/api/remotedesktop/status")
async def remotedesktop_status():
    """インストール状態と、この PC のデスクトップユーザー名を返す。"""
    installed = _selfrdp_installed()
    active = False
    if installed:
        states = await asyncio.gather(*[
            run_cmd(f"systemctl is-active {name} 2>/dev/null", timeout=5)
            for name in SELFRDP_SERVICES
        ])
        active = all(r["returncode"] == 0 for r in states)
    username, _home, _shell = get_primary_user()
    return {
        "installed": installed,
        "active": active,
        "user": username,
        "target": SELFRDP_TARGET,
    }


@app.get("/api/remotedesktop/assets/{asset_path:path}")
async def remotedesktop_asset(asset_path: str):
    """IronRDP の WASM / JS を cachy-UI と同一オリジンで配信する。"""
    if not _selfrdp_installed():
        raise HTTPException(status_code=404, detail="selfRDP is not installed")
    assets = (
        SELFRDP_ASSETS
        if (SELFRDP_ASSETS / "pkg/ironrdp_web.js").is_file()
        else SELFRDP_LEGACY_ASSETS
    )
    base = assets.resolve()
    target = (base / asset_path).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=404, detail="invalid asset path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="asset not found")
    suffix = target.suffix.lower()
    media_type = {
        ".js": "text/javascript",
        ".wasm": "application/wasm",
    }.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/remotedesktop/token")
async def remotedesktop_token():
    """この PC 宛の RDP 用 ASSOCIATION トークンを SelfRDP から取得する。"""
    try:
        data = await asyncio.to_thread(
            _selfrdp_control_get,
            "/api/rdp-token?host=" + urllib.parse.quote(SELFRDP_TARGET),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SelfRDP制御APIに接続できません: {exc}")
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("message", "トークン取得に失敗しました"))
    return {"ok": True, "token": data["token"]}


@app.get("/api/remotedesktop/probe")
async def remotedesktop_probe():
    """この PC の RDP 方式を固定判定する (UI では方式を選ばせない)。"""
    try:
        data = await asyncio.to_thread(
            _selfrdp_control_get,
            "/api/probe?host=" + urllib.parse.quote(SELFRDP_TARGET),
        )
        return {"ok": bool(data.get("ok")), "credssp": bool(data.get("credssp", True))}
    except Exception:
        return {"ok": False, "credssp": True}


@app.websocket("/ws/remotedesktop/jet")
async def remotedesktop_jet(websocket: WebSocket):
    """IronRDP の RDCleanPath WebSocket をローカルの Gateway へ双方向中継する。"""
    await websocket.accept()
    try:
        async with websockets.connect(SELFRDP_GATEWAY_WS, max_size=None, open_timeout=10) as gateway:
            async def browser_to_gateway():
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        break
                    data = message.get("bytes")
                    if data is not None:
                        await gateway.send(data)
                    elif message.get("text") is not None:
                        await gateway.send(message["text"])

            async def gateway_to_browser():
                async for message in gateway:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [
                asyncio.create_task(browser_to_gateway()),
                asyncio.create_task(gateway_to_browser()),
            ]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and task.exception():
                    raise task.exception()
    except Exception as exc:
        logging.warning("remotedesktop WebSocket relay: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ============================================================
# 7.x Webアプリ: Ventoy-UI (https://github.com/hirogura/ventoy-ui.git)
# ============================================================
# デスクトップアプリ (pacman等) とは異なり、workspace 配下に配置して
# systemd サービス (ventoy-ui) として常駐させ、Tailscale Serve 経由で使う Webアプリ。
VENTOY_UI_DIR = (
    Path(get_primary_user()[1]) / "workspace" / "ventoyui" / "ventoyui-main"
)
VENTOY_UI_LEGACY_DIR = Path("/opt/ventoy-ui")
VENTOY_UI_SRC = Path(__file__).parent / "ventoyui"
VENTOY_UI_PORT = 3363
VENTOY_UI_SERVICE = "ventoy-ui"


async def _tailscale_https_url(port: int) -> str | None:
    """Tailscale の DNS名から https URL を組み立てる (取得できなければ None)。"""
    ts = await run_cmd("tailscale status --json 2>/dev/null", timeout=5)
    try:
        data = json.loads(ts["stdout"])
        dns = data.get("Self", {}).get("DNSName", "")
        if dns:
            hostname = dns.rstrip(".")
            return f"https://{hostname}:{port}/"
    except (json.JSONDecodeError, KeyError, AttributeError):
        pass
    return None


@app.get("/api/ventoyui/status")
async def ventoyui_status():
    """Ventoy-UI の導入状態と起動用 URL を返す。"""
    svc = await run_cmd(f"systemctl is-enabled {VENTOY_UI_SERVICE} 2>/dev/null", timeout=5)
    checks = await asyncio.gather(*[
        run_cmd(f"test -d {shlex.quote(str(path))}", timeout=5)
        for path in (VENTOY_UI_DIR, VENTOY_UI_LEGACY_DIR)
    ])
    installed = svc["returncode"] == 0 or any(r["returncode"] == 0 for r in checks)

    active = ""
    if installed:
        act = await run_cmd(f"systemctl is-active {VENTOY_UI_SERVICE} 2>/dev/null", timeout=5)
        active = act["stdout"].strip()

    url = await _tailscale_https_url(VENTOY_UI_PORT) if installed else None
    return {"installed": installed, "active": active, "url": url, "port": VENTOY_UI_PORT}


@app.post("/api/ventoyui/install")
async def ventoyui_install():
    """同梱ソースから Ventoy-UI をインストール/更新する (外部リポジトリ不使用)。"""
    logs: list[str] = []
    if not (VENTOY_UI_SRC / "app.py").is_file():
        return {"success": False, "message": "同梱の Ventoy-UI ソースが見つかりません"}
    r = await run_cmd(
        _sudo(
            f"mkdir -p {shlex.quote(str(VENTOY_UI_DIR))} && "
            f"cp -a {shlex.quote(str(VENTOY_UI_SRC))}/. {shlex.quote(str(VENTOY_UI_DIR))}/"
        ),
        timeout=300,
    )
    logs.append((r["stdout"] or r["stderr"]).strip())
    if r["returncode"] != 0:
        return {"success": False,
                "message": f"ソースの配置に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}

    # 同梱ユニットのプレースホルダを実際のインストール先に置き換える
    svc_content = (VENTOY_UI_SRC / "ventoy-ui.service").read_text(encoding="utf-8")
    svc_content = svc_content.replace("__VENTOYUI_DIR__", str(VENTOY_UI_DIR))
    svc_src = os.path.join(VENTOY_UI_DIR, "ventoy-ui.service")
    r = await run_cmd(
        _sudo(f"tee {shlex.quote(svc_src)} >/dev/null"),
        timeout=60,
        stdin_data=svc_content,
    )
    if r["returncode"] != 0:
        return {"success": False, "message": "systemd ユニットの配置に失敗しました"}
    steps = [
        _sudo(f"cp {shlex.quote(svc_src)} /etc/systemd/system/{VENTOY_UI_SERVICE}.service"),
        _sudo("systemctl daemon-reload"),
        _sudo(f"systemctl enable --now {VENTOY_UI_SERVICE}"),
    ]
    for cmd in steps:
        r = await run_cmd(cmd, timeout=120)
        if (r["stdout"] or "").strip():
            logs.append(r["stdout"].strip()[-1000:])
        if r["returncode"] != 0:
            return {"success": False,
                    "message": f"サービス登録に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}

    # Tailscale Serve で https 公開する (既存の Serve 設定は残したまま追加。失敗しても導入自体は成功扱い)
    ts = await run_cmd(
        f"tailscale serve --bg --https={VENTOY_UI_PORT} http://127.0.0.1:{VENTOY_UI_PORT} 2>&1",
        timeout=30,
    )
    tail = (ts["stdout"] or ts["stderr"] or "").strip()[-500:]
    if tail:
        logs.append(tail)

    url = await _tailscale_https_url(VENTOY_UI_PORT)
    msg = "Ventoy-UI をインストールしました。"
    if url:
        msg += f" 「起動」ボタンで開けます ({url})"
    detail = "\n".join(l for l in logs if l).strip()[-2000:]
    return {"success": True, "message": msg, "url": url, "output": detail}


# ============================================================
# 7.x Webアプリ: Ookla Speedtest CLI (回線速度測定)
# ============================================================
# 公式 tarball に同梱されたバイナリを /usr/local/bin に配置する。
# Python 版 speedtest-cli と混同しないよう、--version の出力で公式版を確認する。
SPEEDTEST_BIN = "/usr/local/bin/speedtest"
SPEEDTEST_VERSION = "1.2.0"
SPEEDTEST_DOWNLOAD_BASE = "https://install.speedtest.net/app/cli"
_SPEEDTEST_ARCH_MAP = {
    "x86_64": "x86_64",
    "amd64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "i386": "i386",
    "i686": "i386",
    "armv7l": "armhf",
    "armv6l": "armel",
}


async def _speedtest_binary() -> str | None:
    """公式 Ookla CLI が実行可能な場合にそのパスを返す。"""
    for path in (SPEEDTEST_BIN, "/usr/bin/speedtest"):
        if (await run_cmd(f"test -x {shlex.quote(path)}", timeout=5))["returncode"] != 0:
            continue
        version = await run_cmd(f"{shlex.quote(path)} --version 2>&1", timeout=10)
        if "speedtest by ookla" in version["stdout"].lower():
            return path
    return None


@app.get("/api/speedtest/status")
async def speedtest_status():
    """Ookla Speedtest CLI の導入状態を返す。"""
    path = await _speedtest_binary()
    version = None
    if path:
        version_out = await run_cmd(f"{shlex.quote(path)} --version 2>&1", timeout=10)
        match = re.search(r"\d+\.\d+\.\d+(?:\.\d+)?", version_out["stdout"])
        version = match.group(0) if match else None
    return {"installed": bool(path), "version": version, "path": path}


@app.post("/api/speedtest/install")
async def speedtest_install():
    """Ookla 公式の Linux バイナリをダウンロードして /usr/local/bin に導入する。"""
    arch = _SPEEDTEST_ARCH_MAP.get(platform.machine().lower())
    if not arch:
        return {"success": False,
                "message": f"未対応のアーキテクチャです: {platform.machine()}"}

    archive = f"ookla-speedtest-{SPEEDTEST_VERSION}-linux-{arch}.tgz"
    tmpdir = tempfile.mkdtemp(prefix="cachyui-speedtest-")
    try:
        url = shlex.quote(f"{SPEEDTEST_DOWNLOAD_BASE}/{archive}")
        downloaded = os.path.join(tmpdir, archive)
        dl = await run_cmd(
            f"curl -fsSL --max-time 120 {url} -o {shlex.quote(downloaded)}",
            timeout=150,
        )
        if dl["returncode"] != 0:
            return {"success": False,
                    "message": f"ダウンロードに失敗しました: {(dl['stderr'] or dl['stdout']).strip()[:300]}"}

        extracted = await run_cmd(
            f"tar -xzf {shlex.quote(downloaded)} -C {shlex.quote(tmpdir)}", timeout=60)
        if extracted["returncode"] != 0:
            return {"success": False,
                    "message": f"展開に失敗しました: {(extracted['stderr'] or extracted['stdout']).strip()[:300]}"}

        installed = await run_cmd(
            _sudo(f"install -m 755 {shlex.quote(os.path.join(tmpdir, 'speedtest'))} "
                  f"{SPEEDTEST_BIN}"),
            timeout=60,
        )
        if installed["returncode"] != 0:
            return {"success": False,
                    "message": f"配置に失敗しました: {(installed['stderr'] or installed['stdout']).strip()[:300]}"}

        version = await run_cmd(f"{SPEEDTEST_BIN} --version 2>&1", timeout=10)
        match = re.search(r"\d+\.\d+\.\d+(?:\.\d+)?", version["stdout"])
        if "speedtest by ookla" not in version["stdout"].lower() or not match:
            return {"success": False, "message": "公式バイナリの確認に失敗しました"}
        return {"success": True,
                "message": f"Ookla Speedtest CLI {match.group(0)} をインストールしました。"}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.post("/api/speedtest/run")
async def speedtest_run():
    """日本のサーバーを選んで Ookla Speedtest を実行し、結果を返す。"""
    binary = await _speedtest_binary()
    if not binary:
        raise HTTPException(status_code=400, detail="Speedtest CLI がインストールされていません")

    listing = await run_cmd(
        f"{shlex.quote(binary)} --accept-license --accept-gdpr --servers --format=json",
        timeout=90,
    )
    if listing["returncode"] != 0:
        detail = (listing["stderr"] or listing["stdout"]).strip()[-300:]
        raise HTTPException(status_code=502, detail=f"サーバー一覧の取得に失敗しました: {detail}")
    try:
        servers = json.loads(listing["stdout"]).get("servers", [])
    except (json.JSONDecodeError, AttributeError):
        raise HTTPException(status_code=502, detail="サーバー一覧の解析に失敗しました")

    japanese = [s for s in servers
                if str(s.get("country", "")).lower() in ("japan", "jp")]
    if not japanese:
        raise HTTPException(status_code=502, detail="日本のサーバーが見つかりませんでした")
    server = japanese[0]

    result = await run_cmd(
        f"{shlex.quote(binary)} --accept-license --accept-gdpr "
        f"--server-id={int(server['id'])} --format=json",
        timeout=240,
    )
    if result["returncode"] != 0:
        detail = (result["stderr"] or result["stdout"]).strip()[-300:]
        raise HTTPException(status_code=502, detail=f"計測に失敗しました: {detail}")
    try:
        data = json.loads(result["stdout"])
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="計測結果の解析に失敗しました")

    def to_mbps(value) -> float:
        try:
            return round(float(value) * 8 / 1_000_000, 2)
        except (TypeError, ValueError):
            return 0.0

    def ms(value) -> float:
        try:
            return round(float(value), 2)
        except (TypeError, ValueError):
            return 0.0

    ping = data.get("ping") or {}
    result_url = (data.get("result") or {}).get("url")
    return {
        "success": True,
        "server": {
            "id": server["id"],
            "name": server.get("name", ""),
            "location": server.get("location", ""),
            "country": server.get("country", ""),
        },
        "download_mbps": to_mbps((data.get("download") or {}).get("bandwidth")),
        "upload_mbps": to_mbps((data.get("upload") or {}).get("bandwidth")),
        "ping_ms": ms(ping.get("latency")),
        "jitter_ms": ms(ping.get("jitter")),
        "packet_loss": data.get("packetLoss"),
        "result_url": result_url,
        "timestamp": data.get("timestamp"),
    }


# ============================================================
# 7.x Webアプリ: OpenCode Desktop のペアリングリンク / パスワード
# ============================================================
# どちらもユーザーの設定 (~/.config/opencode) を参照するため、プライマリ
# ユーザーとして実行する。秘密情報なのでログには出さず、UI にだけ返す。
OPENCODE_DESKTOP_SERVE_PORT = 3379
# 既定ポート。49374 が別ユーザーの opencode 等に占有されている環境では、
# ユーザーのサービスを別ポート (49375〜) で起動して競合を避ける (後述の
# _opencode_desktop_pick_port / _ensure_opencode_desktop_healthy_locked)。
OPENCODE_DESKTOP_LOCAL_PORT = 49374
_OPENCODE_DESKTOP_LOCK = asyncio.Lock()


@app.get("/api/opencode-desktop/user")
async def opencode_desktop_user():
    """OpenCode サービスを起動すべきプライマリユーザーを返す。

    root で起動すると 49374 を root が占有し、ユーザーの OpenCode Desktop が
    接続できなくなる (「このサーバーにアクセスできません」) ため、
    インストール側では必ずここで解決したユーザーを使う。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。root で起動しないためインストールを中止します。"}
    runtime = f"/run/user/{uid}"
    return {"success": True, "username": username, "home": home, "uid": uid,
            "runtime_dir": runtime if os.path.isdir(runtime) else ""}


def _opencode_bin() -> str:
    """service / pair に対応する opencode を解決して返す。

    PATH の先頭に古い CLI (service / pair 無し) が残っている環境でも、
    pacman 版 (/usr/bin/opencode) を優先して使う。無ければ PATH の opencode。
    """
    candidates = ["/usr/bin/opencode"]
    found = shutil.which("opencode")
    if found and found not in candidates:
        candidates.append(found)
    for candidate in candidates:
        if not os.access(candidate, os.X_OK):
            continue
        try:
            probe = subprocess.run(
                [candidate, "service", "--help"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if probe.returncode == 0:
            return shlex.quote(candidate)
    return "opencode"


def _opencode_desktop_installed() -> bool:
    """OpenCode サービスが導入済みか (service.json と実行ファイルの有無で判定する)。"""
    _username, home, _shell = get_primary_user()
    if not os.path.isfile(os.path.join(home, ".config", "opencode", "service.json")):
        return False
    return os.access("/usr/bin/opencode", os.X_OK) or shutil.which("opencode") is not None


def _opencode_desktop_service_config() -> dict:
    """プライマリユーザーの service.json を読む dict を返す (読めなければ {})。

    パスワード (password) は含むことがあるため、ログや API レスポンスには
    出さず、port の解決にだけ使う。
    """
    _username, home, _shell = get_primary_user()
    path = os.path.join(home, ".config", "opencode", "service.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _opencode_desktop_configured_port() -> int | None:
    """service.json に明示されたポート (なければ None)。"""
    port = _opencode_desktop_service_config().get("port")
    if isinstance(port, bool) or not isinstance(port, int):
        return None
    return port if 1024 < port < 65536 else None


def _opencode_desktop_local_port() -> int:
    """ユーザーの OpenCode サービスの実ポート (設定があればそれ、既定 49374)。"""
    return _opencode_desktop_configured_port() or OPENCODE_DESKTOP_LOCAL_PORT


def _port_is_listening(port: int) -> bool:
    """ポートが待受中か (同期処理。接続してすぐ閉じる)。"""
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _port_listening_owner(port: int) -> str:
    """待受中プロセスの所有ユーザー名を返す (同期処理。不明なら空文字列)。"""
    try:
        r = subprocess.run(
            ["ss", "-ltnp", f"sport = :{port}"],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = re.search(r"pid=(\d+)", r.stdout or "")
    if not m:
        return ""
    try:
        return pwd.getpwuid(os.stat(f"/proc/{m.group(1)}").st_uid).pw_name
    except (OSError, KeyError):
        return ""


async def _opencode_desktop_pick_port(username: str) -> int:
    """ユーザーのサービスが使うべきポートを決める。

    service.json に port 設定があればそれを優先する。無ければ 49374 が
    空いている (または同じユーザーのプロセスが握っている) 場合は既定を、
    別ユーザーのプロセスに占有されている場合は空いている代替ポートを返す。
    これをしないと、別ユーザーの opencode サービス (例: root で動く
    別の OpenCode) が 49374 を握っている環境で、ユーザーのサービスが
    起動できずペアリング発行などが失敗し続ける。
    """
    configured = _opencode_desktop_configured_port()
    if configured:
        return configured
    candidates = [OPENCODE_DESKTOP_LOCAL_PORT, *range(49375, 49386)]
    listening = await asyncio.gather(*[
        asyncio.to_thread(_port_is_listening, c) for c in candidates])
    for cand, busy in zip(candidates, listening):
        if not busy:
            return cand
    owner0 = await asyncio.to_thread(
        _port_listening_owner, OPENCODE_DESKTOP_LOCAL_PORT)
    if owner0 == username:
        return OPENCODE_DESKTOP_LOCAL_PORT
    return candidates[1]


async def _opencode_desktop_apply_port(port: int) -> None:
    """既定以外のポートを選んだ場合に service set port を適用する。"""
    if port == OPENCODE_DESKTOP_LOCAL_PORT:
        return
    if _opencode_desktop_configured_port() == port:
        return
    username, home, _shell = get_primary_user()
    opencode = _opencode_bin()
    r = await run_cmd(
        _as_user_cmd(username, f"{opencode} service set port {port}"),
        timeout=30, extra_env={"HOME": home}, stdin_data="")
    if r["returncode"] != 0:
        logging.warning(
            "OpenCode service set port %s failed: %s", port,
            (r["stderr"] or r["stdout"] or "").strip()[:200])


def _opencode_desktop_healthy_sync(port: int | None = None,
                                   timeout: float = 2.0) -> bool:
    """127.0.0.1:<port> が HTTP 応答を返すか (401 等のエラー応答も生存扱い)。"""
    port = port or _opencode_desktop_local_port()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/info", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1)
        return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


async def _opencode_desktop_healthy(port: int | None = None) -> bool:
    return await asyncio.to_thread(_opencode_desktop_healthy_sync, port)


async def _opencode_desktop_wait_healthy(seconds: int = 25,
                                         port: int | None = None) -> bool:
    for _ in range(seconds):
        if await _opencode_desktop_healthy(port):
            return True
        await asyncio.sleep(1)
    return await _opencode_desktop_healthy(port)


async def _opencode_desktop_run_service_cli(action: str) -> dict:
    """プライマリユーザーとして opencode service <action> を実行する共通処理。"""
    username, home, _shell = get_primary_user()
    opencode = _opencode_bin()
    r = await run_cmd(_as_user_cmd(username, f"{opencode} service {action}"),
                      timeout=60, extra_env={"HOME": home}, stdin_data="")
    output = (r["stdout"] or r["stderr"] or "").strip()[-500:]
    return {"success": r["returncode"] == 0, "output": output,
            "message": output}


async def _opencode_desktop_restart_service() -> dict:
    """OpenCode サービスを再起動する (プライマリユーザーとして CLI 経由)。"""
    res = await _opencode_desktop_run_service_cli("restart")
    if not res["success"]:
        res["message"] = res["output"] or "OpenCodeサービスの再起動に失敗しました。"
    else:
        res["message"] = "OpenCodeサービスを再起動しました。"
    return res


async def _opencode_desktop_start_service() -> dict:
    """OpenCode サービスを起動する (プライマリユーザーとして CLI 経由)。"""
    res = await _opencode_desktop_run_service_cli("start")
    if not res["success"]:
        res["message"] = res["output"] or "OpenCodeサービスの起動に失敗しました。"
    else:
        res["message"] = "OpenCodeサービスを起動しました。"
    return res


async def _opencode_desktop_kill_wedged_holder(port: int) -> bool:
    """<port> を握っていて HTTP 応答しない、同じユーザーの opencode プロセスを終了する (あったか)。

    別ユーザーのプロセスは対象にしない (そちらはポートを変えて回避する)。
    """
    username, _home, _shell = get_primary_user()
    r = await run_cmd(
        f"ss -ltnp 'sport = :{port}' 2>/dev/null", timeout=10)
    killed = False
    for pid in sorted(set(re.findall(r"pid=(\d+)", r["stdout"] or ""))):
        try:
            owner = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
        except (OSError, KeyError):
            continue
        if owner != username:
            continue
        cmd_r = await run_cmd(f"xargs -0 -a /proc/{pid}/cmdline echo 2>/dev/null", timeout=5)
        cmd = cmd_r["stdout"] or ""
        if "opencode" in cmd and "serve" in cmd:
            await run_cmd(
                f"kill -TERM {pid} 2>/dev/null; sleep 3; "
                f"kill -0 {pid} 2>/dev/null && kill -KILL {pid} 2>/dev/null; true",
                timeout=15)
            killed = True
    return killed


async def _ensure_opencode_desktop_healthy_locked() -> bool:
    """生存確認し、応答しなければ自動で起動/再起動して回復させる (呼び出し側でロック取得済み前提)。

    サービスが未導入 (service.json 無し) でも、opencode バイナリがあれば
    起動を試みる。既定ポート 49374 が別ユーザーに占有されている環境では
    代替ポートを service set してそちらで起動する (pick/apply 参照)。
    """
    username, _home, _shell = get_primary_user()
    port = await _opencode_desktop_pick_port(username)
    if await _opencode_desktop_healthy(port):
        return True
    await _opencode_desktop_apply_port(port)
    if _opencode_desktop_installed():
        res = await _opencode_desktop_restart_service()
    else:
        res = await _opencode_desktop_start_service()
    if res.get("success") and await _opencode_desktop_wait_healthy(25, port):
        return True
    if await _opencode_desktop_kill_wedged_holder(port):
        res = await _opencode_desktop_restart_service()
        if res.get("success") and await _opencode_desktop_wait_healthy(25, port):
            return True
    return await _opencode_desktop_healthy(port)


async def _ensure_opencode_desktop_serve(port: int) -> bool:
    """Tailscale Serve の 3379 番の転送先が実ポート <port> になっているか合わせる。

    ポートを変更した環境 (49374 占有時の代替ポート等) では、旧い転送先の
    まま残っているとブラウザが別ユーザーのサービスへ繋がってしまうため、
    毎回現在の実ポートへ寄せる (設定済みで一致していれば何もしない)。
    """
    expected = f"http://127.0.0.1:{port}"
    current = None
    ts = await run_cmd("tailscale serve status --json 2>/dev/null", timeout=10)
    try:
        cfg = json.loads(ts["stdout"])
        for name, web in (cfg.get("Web") or {}).items():
            if not name.endswith(f":{OPENCODE_DESKTOP_SERVE_PORT}"):
                continue
            proxy = ((web.get("Handlers") or {}).get("/") or {}).get("Proxy")
            if proxy:
                current = proxy
    except (json.JSONDecodeError, AttributeError, TypeError):
        current = None
    if current == expected:
        return True
    r = await run_cmd(
        f"tailscale serve --bg --https={OPENCODE_DESKTOP_SERVE_PORT} {expected}",
        timeout=30, stdin_data="")
    return r["returncode"] == 0


async def _ensure_opencode_desktop_ready() -> bool:
    """健全化を直列に行う (「開く」/ペア発行/ウォッチドッグから呼ぶ)。"""
    async with _OPENCODE_DESKTOP_LOCK:
        return await _ensure_opencode_desktop_healthy_locked()


async def _opencode_desktop_watchdog_once() -> None:
    """導入済みで応答しない場合だけ自動再起動する (起動時・定期確認用)。"""
    if not _opencode_desktop_installed():
        return
    port = _opencode_desktop_local_port()
    if await _opencode_desktop_healthy(port):
        return
    logging.info("OpenCode Desktop (%s) が応答しないため自動再起動します", port)
    await _ensure_opencode_desktop_ready()


async def _opencode_desktop_watchdog_loop() -> None:
    """cachy-UI 起動時と定期的に OpenCode サービスの生存確認を行う。

    opencode serve --service は cachy-UI 経由で起動され cachyui.service の
    cgroup に属するため、cachy-UI の再起動 (KillMode=control-group) で一緒に
    終了してしまう。起動直後と定期的に健全性を確認し、自動で再起動させることで
    「再起動」ボタンを押さずに回復する (antiX-UI の runit ウォッチドッグに相当)。
    """
    await asyncio.sleep(5)
    while True:
        try:
            await _opencode_desktop_watchdog_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logging.warning("OpenCode Desktop watchdog error: %s", e)
        await asyncio.sleep(60)


@app.on_event("startup")
async def _start_opencode_desktop_watchdog():
    asyncio.create_task(_opencode_desktop_watchdog_loop())


@app.post("/api/opencode-desktop/pair")
async def opencode_desktop_pair():
    """Web UI サインイン用のペアリングリンクを発行する (1回限り・5分で失効)。"""
    username, home, _shell = get_primary_user()
    if not (os.access("/usr/bin/opencode", os.X_OK) or shutil.which("opencode")):
        return {"success": False,
                "message": "opencode がインストールされていません。"
                           "「OpenCode Desktopをインストール」を実行してください。"}
    base = await _tailscale_https_url(OPENCODE_DESKTOP_SERVE_PORT)
    if not base:
        return {"success": False,
                "message": "Tailscale のホスト名を取得できませんでした。Tailscale の接続を確認してください。"}
    base = base.rstrip("/")
    # サービスの健全性を確認し、未起動なら起動する。49374 が別ユーザーに
    # 占有されている環境では代替ポートで起動し (ensure 参照)、Serve の
    # 転送先も実ポートへ合わせる。従来は未導入だと確認を飛ばして pair を
    # 実行していたため、別ユーザーのサービスに繋げようとして失敗していた。
    if not await _ensure_opencode_desktop_ready():
        return {"success": False,
                "message": "OpenCodeサービスを起動できませんでした。"
                           "(49374 が別プロセスに使われている場合は別ポートでの起動も試みますが、"
                           "それでも回復しませんでした)。"
                           "「OpenCode Desktopをインストール」を再実行するか、"
                           "ターミナルで opencode service status を確認してください。"}
    if not await _ensure_opencode_desktop_serve(_opencode_desktop_local_port()):
        return {"success": False,
                "message": f"Tailscale Serve の {OPENCODE_DESKTOP_SERVE_PORT} 番の転送設定に失敗しました。"
                           "「OpenCode Desktopをインストール」を再実行してください。"}
    opencode = _opencode_bin()
    r = await run_cmd(
        _as_user_cmd(username, f"{opencode} pair --url {shlex.quote(base)}"),
        timeout=60, extra_env={"HOME": home}, stdin_data="",
    )
    combined = ((r["stdout"] or "") + "\n" + (r["stderr"] or "")).strip()
    all_urls = re.findall(r"https?://[^\s'\"<>]+", combined)
    urls = [u for u in all_urls
            if u.startswith(base) or "/auth" in u or "token" in u or "pair" in u]
    if not urls:
        urls = all_urls
    if r["returncode"] == 0 and urls:
        # トークン付きリンクはベース URL より長いため、最長のものを採用する。
        link = max(urls, key=len).rstrip(".,;)")
        return {"success": True, "link": link}
    # 失敗時はスタックトレースの末尾ではなく Error 行を優先して返す
    err_lines = [ln.strip() for ln in combined.splitlines()
                 if re.search(r"\bError\b", ln)]
    detail = err_lines[-1] if err_lines else combined[-300:]
    return {"success": False,
            "message": "ペアリングリンクを取得できませんでした。"
                       + (f" ({detail})" if detail else "")}


@app.get("/api/opencode-desktop/password")
async def opencode_desktop_password():
    """service.json に保存された自動生成パスワードを返す。"""
    username, home, _shell = get_primary_user()
    path = os.path.join(home, ".config", "opencode", "service.json")
    r = await run_cmd(_as_user_cmd(username, f"cat {shlex.quote(path)}"),
                      timeout=10, extra_env={"HOME": home})
    if r["returncode"] != 0:
        return {"success": False,
                "message": "service.json が見つかりません。OpenCode Desktop をインストールしてサービスを起動してください。"}
    try:
        password = json.loads(r["stdout"])["password"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return {"success": False, "message": "service.json からパスワードを取得できませんでした。"}
    if not isinstance(password, str) or not password:
        return {"success": False, "message": "パスワードが設定されていません。"}
    return {"success": True, "password": password}


@app.get("/api/opencode-desktop/url")
async def opencode_desktop_url():
    """Tailscale Serve 経由の OpenCode Web UI URL を返す。"""
    # サービスが固まっている場合はここで自動再起動してから URL を返す
    # (「開く」を押すだけで接続できるようにする。健全なら即座に戻る)。
    # 49374 が別ユーザーに占有されている環境では代替ポートで起動し、
    # Serve の転送先も実ポートへ合わせる。
    healthy = await _ensure_opencode_desktop_ready()
    if not await _ensure_opencode_desktop_serve(_opencode_desktop_local_port()):
        return {"success": False,
                "message": f"Tailscale Serve の {OPENCODE_DESKTOP_SERVE_PORT} 番の転送設定に失敗しました。"
                           "「OpenCode Desktopをインストール」を再実行してください。"}

    url = await _tailscale_https_url(OPENCODE_DESKTOP_SERVE_PORT)
    if not url:
        return {"success": False,
                "message": "Tailscale のホスト名を取得できませんでした。Tailscale の接続を確認してください。"}
    return {"success": True, "url": url, "healthy": healthy,
            "local_port": _opencode_desktop_local_port()}


@app.post("/api/opencode-desktop/restart")
async def opencode_desktop_restart():
    """OpenCode のバックグラウンドサービスを再起動し、HTTP 応答するまで確認する。"""
    async with _OPENCODE_DESKTOP_LOCK:
        # 未起動/別ポート環境でも実ポートで起動できるよう、まず健全化する
        if not await _ensure_opencode_desktop_healthy_locked():
            return {"success": False,
                    "message": "OpenCodeサービスを起動できませんでした。"
                               "「OpenCode Desktopをインストール」を再実行するか、"
                               "ターミナルで opencode service status を確認してください。",
                    "output": ""}
        port = _opencode_desktop_local_port()
        res = await _opencode_desktop_restart_service()
        if not res.get("success"):
            return {"success": False,
                    "message": res.get("message") or "OpenCodeサービスの再起動に失敗しました。",
                    "output": res.get("output", "")}
        healthy = await _opencode_desktop_wait_healthy(25, port)
        if not healthy and await _opencode_desktop_kill_wedged_holder(port):
            # 応答しない既存プロセスがポートを握っていた場合は終了させて再起動し直す
            res2 = await _opencode_desktop_restart_service()
            if res2.get("success"):
                healthy = await _opencode_desktop_wait_healthy(25, port)
        await _ensure_opencode_desktop_serve(port)
        message = "OpenCodeサービスを再起動しました。"
        if not healthy:
            message += " (まだ応答がありません。しばらく待ってから「開く」を試してください)"
        return {"success": True, "message": message, "output": res.get("output", ""),
                "healthy": healthy, "local_port": port}


# --- OpenCode Desktop: 最小化で起動する (KWin ウィンドウルール) ---
# アプリ側に最小化起動のオプションは無く、現在の kstart にも最小化オプションが無いため、
# KWin のウィンドウルールで OpenCode のウィンドウ (wmclass: ai.opencode.desktop) を
# 起動時に最小化する。minimizerule=3 (Apply) は新規ウィンドウの初回マッピング時だけ
# 適用され、既存ウィンドウには影響せず、起動後はタスクバーから通常どおり復元できる
# (~/.config/kwinrulesrc)。5 (ApplyNow) は適用した時点でルール自体が消費されて
# 消えてしまうため使わない。
OPENCODE_DESKTOP_MINIMIZE_RULE_ID = str(
    uuid.uuid5(uuid.NAMESPACE_URL, "cachyui:opencode-desktop-minimized-start"))
OPENCODE_DESKTOP_WMCLASS = "ai.opencode.desktop"


def _opencode_minimize_rule_lines() -> list[str]:
    return [
        f"[{OPENCODE_DESKTOP_MINIMIZE_RULE_ID}]",
        "Description=cachy-UI: OpenCode Desktop minimized on start",
        "Enabled=true",
        f"wmclass={OPENCODE_DESKTOP_WMCLASS}",
        "wmclassmatch=2",
        "wmclasscomplete=false",
        "minimize=true",
        "minimizerule=3",
    ]


def _opencode_minimize_state(kwinrulesrc_path: str | None = None) -> dict:
    """「最小化で起動する」の現在の設定 (当該ウィンドウルールの有無) を返す。"""
    if kwinrulesrc_path is None:
        _username, home, _shell = get_primary_user()
        kwinrulesrc_path = os.path.join(home, ".config", "kwinrulesrc")
    sections = _parse_kconfig_sections(kwinrulesrc_path)
    rule = sections.get((OPENCODE_DESKTOP_MINIMIZE_RULE_ID,), {})
    order = [x.strip() for x in
             sections.get(("General",), {}).get("order", "").split(",") if x.strip()]
    rule_enabled = rule.get("enabled", "true").strip().lower() not in ("false", "0", "no", "off")
    minimize = rule.get("minimize", "").strip().lower() in ("true", "1", "on", "yes")
    enabled = (bool(rule) and OPENCODE_DESKTOP_MINIMIZE_RULE_ID in order
               and rule_enabled and minimize)
    detail = ("次に起動するウィンドウから最小化して起動します" if enabled
              else "通常どおり前面に表示して起動します")
    return {"enabled": enabled, "detail": detail, "kwinrulesrc": kwinrulesrc_path}


def _split_kconfig_blocks(text: str) -> list[tuple[str | None, list[str]]]:
    """設定テキストをセクション単位のブロックに分ける (ヘッダー前は名前なしブロック)。"""
    blocks: list[tuple[str | None, list[str]]] = [(None, [])]
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            blocks.append((stripped[1:-1], [raw]))
        else:
            blocks[-1][1].append(raw)
    return blocks


def _join_kconfig_blocks(blocks: list[tuple[str | None, list[str]]]) -> str:
    chunks = ["\n".join(lines).strip("\n") for _name, lines in blocks]
    chunks = [c for c in chunks if c.strip()]
    return "\n\n".join(chunks) + "\n" if chunks else ""


def _opencode_minimize_text(text: str, enabled: bool) -> str:
    """kwinrulesrc テキストに当該ルールを追加 (有効化) / 削除 (無効化) する。"""
    rule_id = OPENCODE_DESKTOP_MINIMIZE_RULE_ID
    blocks = _split_kconfig_blocks(text)
    if enabled:
        found = False
        for name, lines in blocks:
            if name == rule_id:
                lines[:] = _opencode_minimize_rule_lines()
                found = True
        if not found:
            blocks.append((rule_id, _opencode_minimize_rule_lines()))
    else:
        blocks = [(name, lines) for name, lines in blocks if name != rule_id]
    # [General] Order への登録/解除
    general = next((lines for name, lines in blocks if name == "General"), None)
    order: list[str] = []
    order_idx = None
    if general is not None:
        for idx, raw in enumerate(general):
            if "=" in raw and raw.partition("=")[0].strip().lower() == "order":
                order_idx = idx
                order = [x.strip() for x in raw.partition("=")[2].split(",") if x.strip()]
                break
    if enabled and rule_id not in order:
        order.append(rule_id)
    if not enabled:
        order = [x for x in order if x != rule_id]
    if general is None and enabled:
        general = ["[General]"]
        blocks.insert(1 if blocks and blocks[0][0] is None else 0, ("General", general))
        order_idx = None
    if general is not None:
        if order:
            line = f"Order={','.join(order)}"
            if order_idx is not None:
                general[order_idx] = line
            else:
                general.append(line)
        elif order_idx is not None:
            del general[order_idx]
    if not enabled:
        # [General] だけが残る場合はファイルを空にする (呼び出し側で削除する)
        named = [(n, l) for n, l in blocks if n is not None and any(
            "=" in x and not x.strip().startswith("[") for x in l)]
        if not named:
            return ""
    return _join_kconfig_blocks(blocks)


def _write_opencode_minimize_rule(username: str, enabled: bool,
                                  kwinrulesrc_path: str | None = None) -> None:
    """kwinrulesrc に当該ルールを書き込む (原子的に置換し、所有者はプライマリユーザーに戻す)。"""
    if kwinrulesrc_path is None:
        _username, home, _shell = get_primary_user()
        kwinrulesrc_path = os.path.join(home, ".config", "kwinrulesrc")
    try:
        with open(kwinrulesrc_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        mode = os.stat(kwinrulesrc_path).st_mode & 0o7777
    except OSError:
        text, mode = "", 0o644
    new_text = _opencode_minimize_text(text, enabled)
    if not new_text.strip():
        try:
            os.unlink(kwinrulesrc_path)
        except FileNotFoundError:
            pass
        return
    directory = os.path.dirname(kwinrulesrc_path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".kwinrulesrc-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.chmod(tmp_path, mode)
        _chown_user(tmp_path, username)
        os.replace(tmp_path, kwinrulesrc_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


@app.get("/api/opencode-desktop/minimize-start")
async def opencode_desktop_minimize_start_status():
    """「最小化で起動する」の現在の設定を返す。"""
    return await asyncio.to_thread(_opencode_minimize_state)


@app.post("/api/opencode-desktop/minimize-start")
async def opencode_desktop_minimize_start_set(req: Request):
    """「最小化で起動する」を有効/無効にする (KWin ウィンドウルールの追加/削除)。"""
    data = await _get_json(req)
    if "enabled" not in data:
        return {"success": False, "message": "enabled を指定してください。",
                **_opencode_minimize_state()}
    enabled = _as_bool(data.get("enabled"))
    username, _home, _shell = get_primary_user()
    try:
        await asyncio.to_thread(_write_opencode_minimize_rule, username, enabled)
    except OSError as e:
        return {"success": False, "message": f"設定の書き込みに失敗しました: {e}",
                **_opencode_minimize_state()}
    reconfig = await _reconfigure_kwin()
    state = _opencode_minimize_state()
    if state["enabled"] != enabled:
        return {"success": False,
                "message": "設定できませんでした (書き込み後の状態が一致していません)。",
                **state}
    message = ("「最小化で起動する」を有効にしました"
               " (次に起動するウィンドウから最小化して起動します)。" if enabled
               else "「最小化で起動する」を無効にしました"
                    " (通常どおり前面に表示して起動します)。")
    if reconfig["returncode"] != 0:
        message += " KWin への即時反映はできませんでした。再ログイン後に反映されます。"
    return {"success": True, "message": message, **state}


@app.post("/api/opencode-desktop/headless-script")
async def opencode_headless_script():
    """ヘッドレスブラウザの設定スクリプトを /tmp/opencode へ配置する。

    バックエンド(root)がリポジトリのファイルを読み、実行ユーザーの所有物として置く。
    """
    username, _home, _shell = get_primary_user()
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "headless_browser.py")
    dest_dir = "/tmp/opencode"
    dest = os.path.join(dest_dir, "headless_browser.py")
    try:
        with open(src, "r", encoding="utf-8") as f:
            content = f.read()
        os.makedirs(dest_dir, exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(content)
        pw = pwd.getpwnam(username)
        os.chown(dest, pw.pw_uid, pw.pw_gid)
        os.chmod(dest, 0o644)
    except (OSError, KeyError) as e:
        return {"success": False, "message": f"設定スクリプトを配置できませんでした: {e}"}
    return {"success": True, "path": dest}


# --- OpenCode Desktop: noVNC同時表示 / リモート操作: VNCで接続 (Wayland対応 VNC サーバー) ---
# 同じ VNC サーバー (cachyui-novnc / 127.0.0.1:5910) を両方から共用する。
# 旧方式の x11vnc は XWayland (rootless) の画面を取得できないため Wayland では
# 使えず、wayvnc も wlroots 専用で KDE/KWin では使えない。代わりに TigerVNC の
# w0vncserver を使う。KWin では xdg-desktop-portal (ScreenCast/RemoteDesktop) +
# PipeWire 経由で実画面を取得し、wlroots 系ではコンポジタのプロトコルを直接使う。
# X11 セッションでは同パッケージの x0vncserver を使う。
# VNC サーバーは 127.0.0.1:5910 のみに待受し、ブラウザへの中継は websockify を
# 起たずに cachy-UI (3355) が同一オリジンで WebSocket<->TCP を中継するため、
# 新しい公開ポートは作らない。初回接続時のみ Portal の共有許可ダイアログが
# このPCの画面に表示される (w0vncserver の RememberDisplayChoice=Always で
# restore token が ~/.local/state/tigervnc/restoretoken に保存される。token の
# 形式不一致対策と PermissionStore への別名キー複製は後述の同期処理で行い、
# 2回目以降は PC 再起動後もダイアログなしで接続できる。分割ページ
# (static/novnc-screen.html) は noVNC の自動再接続 (reconnect=true) で
# 承認待ちの間も接続を試み続け、許可を押せばそのまま繋がる)。
OPENCODE_NOVNC_PREFIX = "/novnc-desktop"
OPENCODE_NOVNC_VNC_PORT = int(os.environ.get("OPENCODE_NOVNC_PORT", "5910"))
OPENCODE_NOVNC_UNIT = "cachyui-novnc.service"


def _opencode_novnc_asset_dir() -> Path:
    """同梱 noVNC 資産のディレクトリを解決する (旧配置先も許容)。"""
    for candidate in (
        BASE_DIR / "vmmanager" / "novnc",
        VMMANAGER_DIR / "novnc",
        Path("/usr/share/novnc"),
    ):
        if (candidate / "vnc.html").is_file():
            return candidate
    return BASE_DIR / "vmmanager" / "novnc"


def _opencode_novnc_config_dir(home: str) -> Path:
    return Path(home) / ".config" / "cachyui-novnc"


# TigerVNC 1.16.2 の w0vncserver は restore token を UUID 形式でしか読めない
# (uuid_parse に失敗すると "Invalid restore token, not a valid UUID string" で
# 捨てる) が、xdg-desktop-portal 1.22 は 22 文字の base64url token を返す。
# その結果、再起動のたびに restore が効かず画面共有の許可ダイアログが毎回出る。
# 対策として、base64url token を UUID 形式に変換した別名キー (同じ restore_data)
# を portal の PermissionStore にも複製し、~/.local/state/tigervnc/restoretoken
# には UUID 形式の方を書く。portal は restore_token の文字列で検索するので、
# UUID 形式でも保存済みの許可 (restore_data) が見つかり、ダイアログが出ない。
# PermissionStore への接続はログインユーザーのセッションバスに対して行う
# (cachy-UI は root で動作するため、そのままでは接続できず複製が失敗する)。
def _opencode_novnc_restore_token_uuid(token: str) -> str:
    """base64url の restore token を TigerVNC が読める UUID 文字列へ変換する。"""
    import base64
    import binascii

    token = token.strip()
    if not token:
        return token
    try:
        uuid.UUID(token)
        return token
    except ValueError:
        pass
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if len(raw) == 16:
            return str(uuid.UUID(bytes=raw))
    except (binascii.Error, ValueError):
        pass
    return token


def _gdbus_session_call_as_user(username: str, uid: int, home: str,
                                args: list[str]) -> "subprocess.CompletedProcess":
    """ログインユーザーのセッションバスへ gdbus で接続する (同期処理)。

    cachy-UI は root で動作するため、そのまま --session を叩いてもユーザーセッションの
    バスには接続できない (PermissionStore へ届かず、restore token の複製が静かに失敗して
    再起動後も毎回画面共有の許可ダイアログが出る)。そのためプライマリユーザーとして
    実行し、DBUS_SESSION_BUS_ADDRESS / XDG_RUNTIME_DIR / HOME をそのセッションのものにする。
    """
    runtime = f"/run/user/{uid}"
    env_args = [
        f"XDG_RUNTIME_DIR={runtime}",
        f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
        f"HOME={home}",
    ]
    cmd = ("env " + " ".join(shlex.quote(a) for a in env_args)
           + " gdbus " + " ".join(shlex.quote(a) for a in args))
    if IS_ROOT or os.getuid() != uid:
        cmd = _as_user_cmd(username, cmd)
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)


def _opencode_novnc_clone_portal_perm(raw_token: str, uuid_token: str) -> bool:
    """portal の PermissionStore に restore_token の別名キーを作る (同期処理)。

    raw_token の権限と restore_data を uuid_token のキーへ複製する。
    uuid_token のキーが既にある場合も raw_token 側の restore_data で上書きする
    (ユーザーが再度許可して restore_data が新しくなったときのため)。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return False

    perm_dest = "org.freedesktop.impl.portal.PermissionStore"
    perm_obj = "/org/freedesktop/impl/portal/PermissionStore"
    perm_iface = "org.freedesktop.impl.portal.PermissionStore"

    def _redact(text: str) -> str:
        return text.replace(raw_token, "<token>").replace(uuid_token, "<token>")

    # gdbus call の引数は各パラメーターを個別に渡す (introspection のシグネチャで
    # 解釈される)。型シグネチャ "(sbsas)" 等を最初の引数として渡すと、それ自体が
    # 第1パラメーターとして解釈されて型不一致で失敗するため、渡さないこと。
    def call(method: str, *args: str) -> bool:
        r = _gdbus_session_call_as_user(username, uid, home, [
            "call", "--session", "--dest", perm_dest,
            "--object-path", perm_obj, "--method", f"{perm_iface}.{method}",
            *args])
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip().splitlines()
            logging.warning(
                "noVNC restore token: PermissionStore %s に失敗しました (rc=%s): %s",
                method, r.returncode,
                _redact(detail[0])[:200] if detail else "(no output)")
            return False
        return True

    try:
        look = _gdbus_session_call_as_user(username, uid, home, [
            "call", "--session", "--dest", perm_dest,
            "--object-path", perm_obj,
            "--method", f"{perm_iface}.Lookup", "remote-desktop", raw_token])
        if look.returncode != 0:
            detail = (look.stderr or look.stdout or "").strip().splitlines()
            logging.warning(
                "noVNC restore token: PermissionStore Lookup に失敗しました (rc=%s): %s",
                look.returncode,
                _redact(detail[0])[:200] if detail else "(no output)")
            return False
        out = look.stdout.strip()
        # 例: ({'': ['yes']}, <('KDE', uint32 1, <[byte 0x00, byte 0x01, ...]>)>)
        sep = out.find(", <(")
        if sep < 0:
            return False
        m = re.search(r"^\('([^']*)', uint32 (\d+), <\[(.*)\]>\)>\)$",
                      out[sep + 3:], re.S)
        if not m:
            return False
        payload = bytes(int(x, 16) for x in re.findall(r"0x([0-9a-fA-F]{2})", m.group(3)))
        # Lookup の permission はアプリ '': ['yes'] のみ (w0vncserver は非サンド
        # ボックスなので app_id は空文字列)。
        if not call("SetPermission", "remote-desktop", "true",
                    uuid_token, "''", "['yes']"):
            return False
        # variant ("v") 型の引数は "<(... )>" 形式で渡す必要があり、内側の
        # ay (byte 配列) は "[byte 0x.., ...]" と [...] で囲む (末尾カンマなし)。
        gv = f"<('{m.group(1)}', uint32 {m.group(2)}, <[" + ", ".join(
            f"byte 0x{b:02x}" for b in payload) + "]>)>"
        return call("SetValue", "remote-desktop", "true", uuid_token, gv)
    except Exception as e:
        logging.warning(
            "noVNC restore token: PermissionStore への複製で例外が発生しました: %s",
            _redact(str(e))[:200])
        return False


def _sync_opencode_novnc_restore_token(home: str) -> str | None:
    """~/.local/state/tigervnc/restoretoken を UUID 形式へ揃える (同期処理)。

    - ファイルが base64url 形式なら、portal の PermissionStore に UUID 形式の
      別名キー (同じ restore_data) を複製し、ファイルを UUID 形式へ書き換える。
    - 既に UUID 形式なら何もしない。
    """
    token_path = Path(home) / ".local" / "state" / "tigervnc" / "restoretoken"
    try:
        raw = token_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    uuid_token = _opencode_novnc_restore_token_uuid(raw)
    if uuid_token == raw:
        return None
    if not _opencode_novnc_clone_portal_perm(raw, uuid_token):
        logging.warning(
            "noVNC restore token: PermissionStore への別名キー複製に失敗したため"
            "変換を中止しました (次回接続時に画面共有の許可ダイアログが表示される場合があります)")
        return None
    try:
        token_path.write_text(uuid_token + "\n", encoding="utf-8")
        os.chmod(token_path, 0o600)
        _chown_user(str(token_path), get_primary_user()[0])
    except OSError:
        return None
    return uuid_token


def _write_private_file(path: Path, data: bytes, username: str) -> None:
    """0600 で書き込み、所有者をプライマリユーザーに戻す。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)
    _chown_user(str(path), username)


def _ensure_vnc_password_files(username: str, config_dir: Path) -> str:
    """VNC パスワード (平文と vncpasswd 形式) を用意して平文を返す (同期処理)。

    平文は同一オリジンのページから noVNC のフラグメント経由で渡すために
    0600 で保持する。vncpasswd 形式は VNC サーバー (w0vncserver / x11vnc) が読む。
    vncpasswd コマンドが無い環境では x11vnc -storepasswd で代替生成する。
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(config_dir, 0o700)
    _chown_user(str(config_dir), username)
    plain_path = config_dir / "vnc-password"
    passwd_path = config_dir / "vncpasswd"
    password = ""
    if plain_path.is_file():
        password = plain_path.read_text(encoding="utf-8", errors="replace").strip()
    regenerated = not password
    if regenerated:
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        password = "".join(secrets.choice(alphabet) for _ in range(16))
        _write_private_file(plain_path, (password + "\n").encode(), username)
    if regenerated or not passwd_path.is_file() or passwd_path.stat().st_size == 0:
        vncpasswd = shutil.which("vncpasswd")
        if vncpasswd is None and Path("/usr/sbin/vncpasswd").is_file():
            vncpasswd = "/usr/sbin/vncpasswd"
        if vncpasswd:
            proc = subprocess.run(
                [vncpasswd, "-f"], input=(password + "\n").encode("utf-8"),
                capture_output=True, timeout=10,
            )
            if proc.returncode != 0 or not proc.stdout:
                detail = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                raise OSError(f"vncpasswd によるパスワードファイル生成に失敗しました: {detail}")
            _write_private_file(passwd_path, proc.stdout, username)
        else:
            x11vnc_bin = shutil.which("x11vnc")
            if not x11vnc_bin:
                raise OSError("vncpasswd / x11vnc のどちらも見つからず、"
                              "VNC パスワードファイルを作成できません")
            proc = subprocess.run(
                [x11vnc_bin, "-storepasswd", password, str(passwd_path)],
                capture_output=True, timeout=10,
            )
            if proc.returncode != 0 or not passwd_path.is_file():
                detail = (proc.stderr or proc.stdout or b"").decode(
                    "utf-8", errors="replace").strip()
                raise OSError(f"x11vnc -storepasswd によるパスワードファイル生成に失敗しました: {detail}")
            _write_private_file(passwd_path, passwd_path.read_bytes(), username)
    logging.info("VNC password file ready at %s", passwd_path)
    return password


def _ensure_opencode_novnc_password(username: str, home: str) -> str:
    """実画面用 noVNC の VNC パスワードを用意する (同期処理)。"""
    return _ensure_vnc_password_files(username, _opencode_novnc_config_dir(home))


def _read_vnc_password_file(config_dir: Path) -> str:
    """保存済み VNC パスワード平文を読む (無ければ空文字列)。"""
    plain_path = config_dir / "vnc-password"
    try:
        return plain_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_opencode_novnc_password(home: str) -> str:
    """保存済み VNC パスワード平文を読む (無ければ空文字列)。"""
    return _read_vnc_password_file(_opencode_novnc_config_dir(home))


def _opencode_novnc_port_listening(port: int) -> bool:
    """VNC ポートが待受しているか (接続してすぐ閉じる。認証は行わない)。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


async def _desktop_novnc_password_payload() -> dict:
    """noVNC へ自動入力するための VNC パスワードを返す共通処理。

    OpenCode パスワード表示と同様に cachy-UI (Tailscale 内 HTTPS) からのみ
    アクセスできる前提。パスワード自体は URL には載せず、ページ側が
    フラグメント (#password=...) 経由で noVNC に渡す。
    """
    _username, home, _shell = get_primary_user()
    password = await asyncio.to_thread(_read_opencode_novnc_password, home)
    if not password:
        return {"success": False, "message": "VNCパスワードがまだありません。「noVNC同時表示」または「VNCで接続」を押して準備してください。"}
    return {"success": True, "password": password}


@app.get("/api/opencode-desktop/novnc-password")
async def opencode_desktop_novnc_password():
    """分割ページ (noVNC同時表示) 用の VNC パスワード取得エンドポイント。"""
    return await _desktop_novnc_password_payload()


@app.get("/api/remotedesktop/novnc-password")
async def remotedesktop_novnc_password():
    """「リモート操作」タブの「VNCで接続」カード用の VNC パスワード取得エンドポイント。

    VNC サーバーとパスワードは OpenCode の noVNC同時表示と共用する。
    """
    return await _desktop_novnc_password_payload()


async def _setup_desktop_novnc() -> dict:
    """Wayland対応 VNC サーバー (w0vncserver) をプライマリユーザーの
    デスクトップセッションで起動し、noVNC の準備を整える共通処理。

    OpenCode の noVNC同時表示と「リモート操作」タブの「VNCで接続」で
    同じ VNC サーバー (cachyui-novnc / 127.0.0.1:5910) を共用する。"""
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。"
                           "root ではデスクトップの VNC サーバーを起動しないため中止します。"}
    session_env = _detect_desktop_session(uid)
    if not session_env:
        return {"success": False,
                "message": "デスクトップセッションが見つかりませんでした。"
                           "このPCにログイン中のデスクトップがないと画面を配信できません。"
                           "デスクトップにログインしてから再度お試しください。"}
    is_wayland = bool(session_env.get("WAYLAND_DISPLAY"))
    if not is_wayland and not session_env.get("DISPLAY"):
        return {"success": False,
                "message": "画面を取得できるセッション (Wayland / X11) が見つかりませんでした。"}

    q = await run_cmd("pacman -Q tigervnc 2>/dev/null", timeout=10)
    if q["returncode"] != 0:
        r = await run_cmd(_sudo("pacman -S --noconfirm --needed tigervnc"),
                          timeout=900, stdin_data="")
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-300:]
            return {"success": False,
                    "message": "TigerVNC (w0vncserver) の導入に失敗しました。"
                               + (f" ({detail})" if detail else "")}
    binary = shutil.which("w0vncserver" if is_wayland else "x0vncserver")
    if not binary:
        binary = "/usr/sbin/w0vncserver" if is_wayland else "/usr/sbin/x0vncserver"
    server_name = "w0vncserver" if is_wayland else "x0vncserver"

    try:
        await asyncio.to_thread(_ensure_opencode_novnc_password, username, home)
    except (OSError, subprocess.SubprocessError) as e:
        return {"success": False, "message": f"VNCパスワードの準備に失敗しました: {e}"}
    passwd_path = str(_opencode_novnc_config_dir(home) / "vncpasswd")

    # TigerVNC 1.16.2 と portal 1.22 の restore token 形式の不一致対策。
    # 既存の base64url token を UUID 形式の別名キーへ複製してから w0vncserver を
    # 起動する (次回の接続で承認ダイアログが出ないようにする)。
    synced_token: str | None = None
    if is_wayland:
        try:
            synced_token = await asyncio.to_thread(
                _sync_opencode_novnc_restore_token, home)
        except Exception:
            logging.exception("noVNC restore token sync failed")

    env_args = [f"HOME={home}"] + [
        f"{key}={value}" for key, value in sorted(session_env.items())
    ]
    env_prefix = " ".join(shlex.quote(arg) for arg in env_args)

    def _user_unit_cmd(action: str) -> str:
        return _as_user_cmd(
            username, f"env {env_prefix} systemctl --user {action}")

    active = await run_cmd(
        _user_unit_cmd(f"is-active {OPENCODE_NOVNC_UNIT} 2>/dev/null"), timeout=15)
    # 稼働中でも restore token を UUID 形式へ変換した場合は再起動する
    # (起動中の w0vncserver は起動時/接続開始時に読み込んだ旧形式の token を
    # 持ち続けるため、再起動しないと変換が効かず許可ダイアログが再び出る)。
    is_active = active["stdout"].strip() == "active"
    if synced_token and is_active:
        logging.info("noVNC restore token を変換したため VNC サーバーを再起動します")
    needs_start = not is_active or bool(synced_token)
    if needs_start:
        # 前回の残骸があれば片付ける (env は各コマンドに必要なので個別に実行する)
        await run_cmd(
            _user_unit_cmd(f"stop {OPENCODE_NOVNC_UNIT} 2>/dev/null; true"),
            timeout=20)
        await run_cmd(
            _user_unit_cmd(f"reset-failed {OPENCODE_NOVNC_UNIT} 2>/dev/null; true"),
            timeout=20)
        args = [
            binary,
            "-localhost", "1",
            "-rfbport", str(OPENCODE_NOVNC_VNC_PORT),
            "-rfbauth", passwd_path,
            "-SecurityTypes", "VncAuth",
            "-desktop", "cachy-ui-desktop",
        ]
        if is_wayland:
            # 共有ダイアログの許可を記憶させ、2回目以降は自動接続にする
            args += ["-RememberDisplayChoice", "Always"]
        setenv_args = " ".join(
            shlex.quote(f"--setenv={arg}") for arg in env_args)
        cmdline = " ".join(shlex.quote(arg) for arg in args)
        # systemd-run 自体がユーザーセッションバスに接続するため env_prefix を付ける
        # (ユニットへ渡す環境は --setenv でも指定する)。
        start_cmd = (
            f"env {env_prefix} systemd-run --user "
            f"--unit={OPENCODE_NOVNC_UNIT} --collect "
            f"--property=Restart=on-failure --property=RestartSec=3 "
            f"{setenv_args} {cmdline}"
        )
        r = await run_cmd(_as_user_cmd(username, start_cmd), timeout=30,
                          extra_env={"HOME": home})
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-300:]
            return {"success": False,
                    "message": f"{server_name} の起動に失敗しました。"
                               + (f" ({detail})" if detail else "")}

    listening = False
    for _ in range(20):
        if await asyncio.to_thread(
                _opencode_novnc_port_listening, OPENCODE_NOVNC_VNC_PORT):
            listening = True
            break
        await asyncio.sleep(0.5)
    if not listening:
        return {"success": False,
                "message": f"{server_name} が起動しませんでした。"
                           f"`journalctl --user -u {OPENCODE_NOVNC_UNIT}` でログを確認してください。"}

    session_type = "wayland" if is_wayland else "x11"
    token_path = Path(home) / ".local" / "state" / "tigervnc" / "restoretoken"
    first_time = bool(is_wayland and not token_path.is_file())
    message = "VNC (noVNC) の準備ができました。"
    if first_time:
        message += (" 初回接続時は、このPCの画面に画面共有の許可ダイアログが"
                    "表示されます。実機または SelfRDP で許可してください"
                    "（一度許可すれば記憶され、次回以降はダイアログなしで接続できます）。")
    return {"success": True, "message": message,
            "session_type": session_type, "first_time": first_time,
            "port": OPENCODE_NOVNC_VNC_PORT}


@app.post("/api/opencode-desktop/novnc-setup")
async def opencode_desktop_novnc_setup():
    """OpenCode の noVNC同時表示用に VNC サーバーの準備を整える。"""
    return await _setup_desktop_novnc()


@app.post("/api/remotedesktop/novnc-setup")
async def remotedesktop_novnc_setup():
    """「リモート操作」タブの「VNCで接続」用に VNC サーバーの準備を整える。

    tigervnc の導入 (初回のみ)・VNC パスワードの自動生成・ユーザーサービス
    起動は OpenCode の noVNC同時表示と同一処理を共用する。KRDP/RDP サーバー
    の設定は不要で、稼働中の VNC サーバーがあればそのまま再利用される。
    """
    return await _setup_desktop_novnc()


@app.get("/api/remotedesktop/novnc/status")
async def remotedesktop_novnc_status():
    """「VNCで接続」カードのバッジ用に TigerVNC / VNC サーバーの状態を返す。"""
    installed = any(
        Path(p).is_file()
        for p in ("/usr/bin/w0vncserver", "/usr/sbin/w0vncserver",
                  "/usr/bin/x0vncserver", "/usr/sbin/x0vncserver")
    ) or bool(shutil.which("w0vncserver") or shutil.which("x0vncserver"))
    active = await asyncio.to_thread(
        _opencode_novnc_port_listening, OPENCODE_NOVNC_VNC_PORT)
    return {"installed": installed, "active": active,
            "port": OPENCODE_NOVNC_VNC_PORT}


async def _relay_websocket_to_tcp(websocket: WebSocket, port: int) -> None:
    """noVNC の WebSocket をローカル VNC の TCP へ中継する共通処理。

    websockify プロセスは立てず、cachy-UI が同一オリジンで中継する
    (VM Manager の websockify 中継と同じ方式。サブプロトコルも揃える)。
    """
    offered = [
        p.strip() for p in websocket.headers.get("sec-websocket-protocol", "").split(",")
    ]
    subprotocol = "binary" if "binary" in offered else None
    await websocket.accept(subprotocol=subprotocol)
    writer = None
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        async def ws_to_tcp():
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data is not None:
                    writer.write(data)
                    await writer.drain()
                elif message.get("text") is not None:
                    writer.write(message["text"].encode("utf-8"))
                    await writer.drain()

        async def tcp_to_ws():
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await websocket.send_bytes(data)

        tasks = [asyncio.create_task(ws_to_tcp()),
                 asyncio.create_task(tcp_to_ws())]
        _done, pending = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    except Exception as exc:
        logging.info("noVNC relay closed (port=%s): %s", port, exc)
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        try:
            await websocket.close()
        except Exception:
            pass


@app.websocket(OPENCODE_NOVNC_PREFIX + "/websockify")
async def opencode_novnc_websockify(websocket: WebSocket):
    """noVNC の WebSocket をローカル VNC (127.0.0.1:5910) の TCP へ中継する。"""
    await _relay_websocket_to_tcp(websocket, OPENCODE_NOVNC_VNC_PORT)


def _novnc_asset_response(prefix: str, asset_path: str):
    """同梱 noVNC 資産を cachy-UI と同一オリジンで配信する共通処理。"""
    if not asset_path:
        return RedirectResponse(url=f"{prefix}/vnc.html")
    base = _opencode_novnc_asset_dir().resolve()
    target = (base / asset_path).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(status_code=404, detail="invalid asset path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="asset not found")
    suffix = target.suffix.lower()
    media_type = {
        ".html": "text/html",
        ".js": "text/javascript",
        ".json": "application/json",
        ".css": "text/css",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".mp3": "audio/mpeg",
        ".ttf": "font/ttf",
    }.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(
        target, media_type=media_type,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get(OPENCODE_NOVNC_PREFIX + "/{asset_path:path}")
async def opencode_novnc_asset(asset_path: str):
    """同梱 noVNC 資産を cachy-UI と同一オリジンで配信する。"""
    return _novnc_asset_response(OPENCODE_NOVNC_PREFIX, asset_path)


# ============================================================
# 7.x デスクトップアプリ: DeepAI Code (AUR: deepai-code-bin)
# ============================================================
# OpenCode Desktop とは異なり Web UI / serve モードを持たない Electron
# デスクトップアプリのため、Tailscale Serve では公開せず、このPCの
# デスクトップセッションで起動する。導入は AUR パッケージ
# deepai-code-bin (paru 経由。公式 AppImage を展開し /opt/deepai-code
# へ配置するプロプライエタリパッケージ) をターミナルで実行する。
DEEPAI_CODE_PACKAGES = ("deepai-code-bin", "deepai-code")
DEEPAI_CODE_LOG = "/tmp/cachyui-deepai-code.log"
_DESKTOP_ENV_KEYS = (
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "XDG_SESSION_TYPE", "XDG_DATA_DIRS",
)


def _deepai_code_binary() -> str | None:
    """DeepAI Code の実行ファイルを解決する (AUR 配置先を優先)。"""
    for candidate in ("/usr/bin/deepai-code", "/opt/deepai-code/deepai-code"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("deepai-code")


def _detect_desktop_session(uid: int) -> dict[str, str] | None:
    """指定 UID のデスクトップセッション環境を /proc から検出する。

    cachy-UI (root) には DISPLAY 等が引き継がれないため、ログイン中の
    ユーザープロセスの environ から引く (selfcode と同じ方式)。
    複数の候補があれば、環境変数の揃ったものを優先する。
    値は返却用ではなく起動コマンド組み立て専用とし、API では返さない。
    """
    best: dict[str, str] | None = None
    best_score = -1
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    for pid in pids:
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                entries = f.read().split(b"\0")
        except OSError:
            continue
        env: dict[str, str] = {}
        for entry in entries:
            key, sep, value = entry.partition(b"=")
            if sep:
                env[key.decode("utf-8", errors="replace")] = \
                    value.decode("utf-8", errors="replace")
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            continue
        if not env.get("XDG_RUNTIME_DIR"):
            continue
        picked = {k: env[k] for k in _DESKTOP_ENV_KEYS
                  if env.get(k) and "\n" not in env[k] and "\r" not in env[k]}
        score = len(picked)
        if score > best_score:
            best, best_score = picked, score
    return best


async def _deepai_code_running() -> bool:
    """DeepAI Code のメインプロセスが動いているか (pgrep -x で自己一致を避ける)。"""
    r = await run_cmd("pgrep -x deepai-code >/dev/null 2>&1", timeout=5)
    return r["returncode"] == 0


@app.get("/api/deepai-code/status")
async def deepai_code_status():
    """DeepAI Code の導入状態・バージョン・起動可否を返す。"""
    binary = _deepai_code_binary()
    installed = binary is not None
    version = ""
    for package in DEEPAI_CODE_PACKAGES:
        r = await run_cmd(f"pacman -Q {package} 2>/dev/null", timeout=10)
        if r["returncode"] == 0:
            installed = True
            fields = r["stdout"].strip().split()
            if len(fields) >= 2:
                version = fields[1]
            break
    running = await _deepai_code_running() if installed else False

    username, _home, _shell = get_primary_user()
    desktop_available = False
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        uid = -1
    if uid >= 1000:
        desktop_available = _detect_desktop_session(uid) is not None
    return {
        "installed": installed,
        "version": version,
        "path": binary or "",
        "running": running,
        "desktop_available": desktop_available,
    }


@app.post("/api/deepai-code/open")
async def deepai_code_open():
    """DeepAI Code をプライマリユーザーのデスクトップセッションで起動する。"""
    binary = _deepai_code_binary()
    if not binary:
        return {"success": False,
                "message": "DeepAI Code はまだインストールされていません。"
                           "「DeepAI Codeをインストール」を押してください。"}
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。"}
    if username == "root" or uid < 1000:
        return {"success": False,
                "message": "ログインユーザーを特定できませんでした。"
                           "root ではデスクトップアプリを起動しないため中止します。"}
    session_env = _detect_desktop_session(uid)
    if not session_env:
        return {"success": False,
                "message": "デスクトップセッションが見つかりませんでした。"
                           "このPCにログイン中のデスクトップがないと起動できません。"
                           "デスクトップにログインしてから再度お試しください。"}

    env_assign = " ".join(
        f"{key}={shlex.quote(value)}" for key, value in sorted(session_env.items())
    )
    inner = (
        f"env HOME={shlex.quote(home)} {env_assign} "
        f"nohup {shlex.quote(binary)} >>{shlex.quote(DEEPAI_CODE_LOG)} 2>&1 </dev/null &"
    )
    r = await run_cmd(_as_user_cmd(username, inner), timeout=10,
                      extra_env={"HOME": home})
    # AppImage 起動時はラッパーがパイプを掴み続け、起動コマンド側が
    # タイムアウトしても本体は正常に立ち上がることがある (実機で再現)。
    # そのため起動コマンドの成否だけで失敗にせず、プロセスの有無で判定する。
    launch_detail = (r["stderr"] or r["stdout"] or "").strip()[-300:] \
        if r["returncode"] != 0 else ""

    # Electron のメインプロセスができるまで少し待つ (既に動いていれば即成功)。
    for _ in range(20):
        if await _deepai_code_running():
            where = ("画面は「AIブラウザ」ページの「画面を開く」(noVNC) で確認できます。"
                     if session_env.get("DISPLAY") == AI_BROWSER_DISPLAY
                     else "画面は実機、または「リモート操作」タブの SelfRDP で確認できます。")
            return {"success": True,
                    "message": "DeepAI Code をこのPCのデスクトップで起動しました。" + where}
        await asyncio.sleep(0.5)
    if launch_detail:
        return {"success": False,
                "message": f"DeepAI Code の起動に失敗しました: {launch_detail}"}

    tail = ""
    log_r = await run_cmd(f"tail -c 500 {shlex.quote(DEEPAI_CODE_LOG)} 2>/dev/null",
                          timeout=5)
    if log_r["returncode"] == 0:
        tail = log_r["stdout"].strip()[-300:]
    msg = "DeepAI Code の起動を確認できませんでした。ログを確認してください。"
    if tail:
        msg += f"\n{tail}"
    return {"success": False, "message": msg}


# ============================================================
# ============================================================
# 7.5 バックアップ / 復元 (Clonezilla Live / Limine 方式)
# ============================================================
# cachyos-clonezilla-auto と同じ方式:
# ISO から vmlinuz/initramfs を /boot/isos/ に取り出し、
# /boot/limine.conf の「/+ISO Boot」に Clonezilla-AutoBackup /
# Clonezilla-AutoRestore サブエントリを追加して無人実行する。
CLONE_ISO_DIR = "/iso"
CLONE_ISO_GLOB = "clonezilla-live-*.iso"
IMAGE_PREFIX_FALLBACK = "cachyos"
AUTO_BACKUP_STUB = "Clonezilla-AutoBackup"
AUTO_RESTORE_STUB = "Clonezilla-AutoRestore"


def _validate_block_device(device: str) -> str:
    if not re.fullmatch(r"/dev/[A-Za-z0-9._-]+", device or ""):
        raise HTTPException(status_code=400, detail="invalid device")
    return device


def _parse_lsblk_partitions(stdout: str) -> list[dict]:
    parts = []
    for line in stdout.splitlines():
        if 'TYPE="part"' not in line or 'FSTYPE="swap"' in line:
            continue
        fields = dict(re.findall(r'([A-Z]+)="((?:[^"\\]|\\.)*)"', line))
        parts.append({
            "device": f"/dev/{fields.get('NAME', '')}",
            "size": fields.get("SIZE", ""),
            "fstype": fields.get("FSTYPE") or None,
            "mountpoint": fields.get("MOUNTPOINT") or None,
        })
    return parts


async def _list_clonezilla_partitions() -> list[dict]:
    r = await run_cmd("lsblk -P -o NAME,SIZE,FSTYPE,MOUNTPOINT,TYPE", timeout=15)
    if r["returncode"] != 0:
        raise HTTPException(status_code=500, detail=r["stderr"] or "lsblk failed")
    return _parse_lsblk_partitions(r["stdout"])


def _clonezilla_image_prefix() -> str:
    return IMAGE_PREFIX_FALLBACK


async def _find_clonezilla_iso() -> str | None:
    matches = sorted(Path(CLONE_ISO_DIR).glob(CLONE_ISO_GLOB))
    return str(matches[-1]) if matches else None


async def _system_target_parts() -> list[str]:
    """バックアップ対象: /boot/efi (vfat)・/boot (分離時)・/ の順。"""
    parts: list[str] = []
    r = await run_cmd("findmnt -n -o SOURCE,FSTYPE /boot/efi", timeout=5)
    if r["returncode"] == 0:
        fields = r["stdout"].split()
        if len(fields) == 2 and fields[1] == "vfat":
            parts.append(fields[0].split("[")[0])
    b = await run_cmd("findmnt -n -o SOURCE /boot", timeout=5)
    if b["returncode"] == 0 and b["stdout"].strip():
        boot = b["stdout"].strip().split("[")[0]
        rr = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
        if boot != rr["stdout"].strip().split("[")[0]:
            parts.append(boot)
    r = await run_cmd("findmnt -n -o SOURCE /", timeout=5)
    if r["returncode"] == 0 and r["stdout"].strip():
        parts.append(r["stdout"].strip().split("[")[0])
    # 重複除去
    uniq: list[str] = []
    for p in parts:
        if p not in uniq:
            uniq.append(p)
    return uniq


async def _list_clonezilla_images(device: str) -> list[str]:
    check = await run_cmd(f"test -b {shlex.quote(device)}", timeout=5)
    if check["returncode"] != 0:
        raise HTTPException(status_code=400, detail=f"{device} is not a block device")
    prefix = _clonezilla_image_prefix()
    mnt_r = await run_cmd(f"findmnt -n -o TARGET --source {shlex.quote(device)} | head -1", timeout=5)
    src_mnt = mnt_r["stdout"].strip()
    tmp_dir = None
    if not src_mnt:
        mk = await run_cmd("mktemp -d", timeout=5)
        tmp_dir = mk["stdout"].strip()
        if not tmp_dir or not tmp_dir.startswith("/tmp/"):
            raise HTTPException(status_code=500, detail="一時ディレクトリの作成に失敗しました")
        m = await run_cmd(f"{_sudo('mount')} -o ro {shlex.quote(device)} {shlex.quote(tmp_dir)}", timeout=30)
        if m["returncode"] != 0:
            await run_cmd(f"rmdir {shlex.quote(tmp_dir)}", timeout=5)
            raise HTTPException(status_code=500, detail=f"{device} をマウントできませんでした: {m['stderr'].strip()}")
        src_mnt = tmp_dir
    try:
        ls = await run_cmd(
            f"find {shlex.quote(src_mnt)} -maxdepth 1 -type d -name {shlex.quote(prefix + '-*')} -printf '%f\\n' | LC_ALL=C sort",
            timeout=15,
        )
        return [line.strip() for line in ls["stdout"].splitlines() if line.strip()]
    finally:
        if tmp_dir:
            await run_cmd(f"{_sudo('umount')} {shlex.quote(tmp_dir)}; rmdir {shlex.quote(tmp_dir)}", timeout=15)


_SF_CLONEZILLA_BASE = "https://sourceforge.net/projects/clonezilla/files/clonezilla_live_stable"


async def _fetch_sf_listing(url: str) -> dict:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "cachyui"})
        resp = await asyncio.to_thread(
            lambda: urllib.request.urlopen(req, timeout=15, context=_SSL_UNVERIFIED)
        )
        html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"SourceForgeへの接続に失敗しました: {e}")
    m = re.search(r"net\.sf\.files\s*=\s*(\{.*?\});", html, re.S)
    if not m:
        raise HTTPException(status_code=502, detail="SourceForgeのページ解析に失敗しました")
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="SourceForgeのデータ解析に失敗しました")


@app.get("/api/backup/clonezilla-versions")
async def clonezilla_versions():
    data = await _fetch_sf_listing(_SF_CLONEZILLA_BASE)
    versions = []
    for name, info in data.items():
        if info.get("type") == "d" and re.match(r"^\d+\.\d+", name):
            versions.append({"name": name})

    def _ver_key(v):
        parts = re.split(r"[.\-]", v["name"])
        return [int(p) for p in parts if p.isdigit()]
    versions.sort(key=_ver_key, reverse=True)
    return {"versions": versions}


@app.get("/api/backup/clonezilla-files")
async def clonezilla_files(version: str):
    if not re.match(r"^[\d.]+-\d+$", version):
        raise HTTPException(status_code=400, detail="不正なバージョン指定です")
    url = f"{_SF_CLONEZILLA_BASE}/{version}/"
    data = await _fetch_sf_listing(url)
    files = []
    for name, info in data.items():
        if info.get("type") == "f" and name.lower().endswith(".iso"):
            dl_url = f"{_SF_CLONEZILLA_BASE}/{version}/{name}/download"
            files.append({"name": name, "download_url": dl_url})
    files.sort(key=lambda f: f["name"])
    return {"files": files}


@app.post("/api/backup/clonezilla-download")
async def clonezilla_download(req: Request):
    data = await _get_json(req)
    url = (data.get("url") or "").strip()
    filename = (data.get("filename") or "").strip()
    if not url or not filename:
        return {"success": False, "message": "URLとファイル名を指定してください"}
    if not re.match(r"^https?://sourceforge\.net/", url):
        return {"success": False, "message": "SourceForgeのURLを指定してください"}
    if not filename.lower().endswith(".iso"):
        return {"success": False, "message": "ISOファイルを指定してください"}
    return await _start_iso_download(url, filename)


@app.get("/api/backup/status")
async def backup_status():
    """Clonezilla ISO・/iso・Limine・SecureBoot の状態を返す。"""
    iso_path = await _find_clonezilla_iso()
    mnt = await run_cmd("findmnt -n -o SOURCE,FSTYPE,SIZE --target /iso", timeout=5)
    fields = mnt["stdout"].split()
    limine = await run_cmd("test -f /boot/limine.conf", timeout=5)
    sb = await run_cmd("mokutil --sb-state 2>/dev/null", timeout=5)
    secure_boot = "secureboot enabled" in sb["stdout"].strip().lower()
    return {
        "iso_found": bool(iso_path),
        "iso_path": iso_path,
        "iso_mounted": mnt["returncode"] == 0,
        "iso_source": fields[0] if len(fields) > 0 else None,
        "iso_fstype": fields[1] if len(fields) > 1 else None,
        "iso_size": fields[2] if len(fields) > 2 else None,
        "limine_present": limine["returncode"] == 0,
        "secure_boot": secure_boot,
    }


@app.get("/api/backup/partitions")
async def backup_partitions():
    partitions = await _list_clonezilla_partitions()
    return {"partitions": partitions}


@app.post("/api/backup/images")
async def backup_images(req: Request):
    data = await _get_json(req)
    device = _validate_block_device(data.get("device", "").strip())
    images = await _list_clonezilla_images(device)
    return {"images": images, "prefix": _clonezilla_image_prefix()}


def _build_ocs_cmdline(base_cmdline: str, repo: str, ocs_run: str, revert_cmd: str = "") -> str:
    """Clonezilla 無人実行用 cmdline を組み立てる (toram 必須)。

    revert_cmd は ocs_prerun と ocs_postrun の両方で実行する。
    prerun (開始直後) で default_entry を通常起動へ戻しておくことで、
    万が一 postrun が実行されなくても次回起動が AutoBackup に留まらない。
    postrun (終了直後・reboot直前) で再度戻すことで、prerun 時のマウント失敗
    (例: /mnt 使用中) に対する二重の安全網にする。
    """
    # 空の locales=/keyboard-layouts= を除去して明示値を付与
    base = re.sub(r"(^|\s)locales=\S*", r"\1", base_cmdline)
    base = re.sub(r"(^|\s)keyboard-layouts=\S*", r"\1", base)
    base = re.sub(r"\s+", " ", base).strip()
    base += " locales=en_US.UTF-8 keyboard-layouts=NONE"
    # 自動化で上書きする ocs_* を除去
    base = re.sub(r'ocs_[A-Za-z_]+="[^"]*"', "", base)
    base = re.sub(r"ocs_[A-Za-z_]+\S*", "", base)
    base = re.sub(r"\s+", " ", base).strip()
    prerun = f"mount {repo} /home/partimag"
    postrun = ""
    if revert_cmd:
        prerun += f" && {revert_cmd}"
        postrun = revert_cmd
    cmd = (
        f"{base} toram ocs_lang=en_US.UTF-8 ocs_live_batch=\"yes\" "
        f"ocs_final_action=reboot ocs_prerun=\"{prerun}\""
    )
    if postrun:
        cmd += f" ocs_postrun=\"{postrun}\""
    cmd += f" ocs_live_run=\"{ocs_run}\""
    return cmd


async def _resolve_limine_conf_device() -> tuple[str | None, str]:
    """ホスト側で limine.conf のあるデバイスと相対パスを求める (本家lib.shと同じ方式)。

    Clonezilla Live 実行中ではなく、エントリ準備時 (CachyOS起動中) に解決する。
    戻り値: (デバイスパス or None, limine.confの相対パス)。
    """
    conf_dir = os.path.dirname(LIMINE_CONF)
    dev_r = await run_cmd(f"findmnt -n -o SOURCE --target {shlex.quote(conf_dir)} 2>/dev/null | head -1", timeout=5)
    mp_r = await run_cmd(f"findmnt -n -o TARGET --target {shlex.quote(conf_dir)} 2>/dev/null | head -1", timeout=5)
    dev = (dev_r["stdout"] or "").strip().splitlines()
    mp = (mp_r["stdout"] or "").strip().splitlines()
    if not dev or not mp:
        return None, ""
    dev = dev[0].strip().split("[")[0].strip()
    mp = mp[0].strip()
    if not dev.startswith("/dev/") or not mp.startswith("/"):
        return None, ""
    if LIMINE_CONF.startswith(mp.rstrip("/") + "/"):
        rel = LIMINE_CONF[len(mp.rstrip("/")) + 1:].lstrip("/")
    else:
        rel = "limine.conf"
    if not rel or ".." in rel.split("/"):
        return None, ""
    return dev, rel


def _build_default_revert_cmd(
    orig_default: str | None,
    had_default: bool,
    bootdev: str,
    rel: str,
    revert_remember: bool = False,
    orig_remember: str | None = None,
    had_remember: bool = False,
) -> str:
    """ocs_prerun / ocs_postrun で default_entry (と必要なら remember_last_entry) を元に戻すシェル片を生成する。"""
    # 本家lib.shと同じく、準備時に解決したデバイスをリテラルで埋め込む。
    # Live実行中に findmnt すると overlay が返りマウントに失敗するため、動的解決はしない。
    _validate_block_device(bootdev)
    rel = (rel or "limine.conf").lstrip("/")
    if not rel or ".." in rel.split("/") or any(ch in rel for ch in ("'", '"', "`", "\\", "\n", "\r", "$", ";", "&", "|", "<", ">")):
        raise HTTPException(status_code=500, detail="limine.conf の相対パスを特定できませんでした")
    target = f"/mnt/{rel}"
    cmds: list[str] = []
    if had_default and orig_default:
        safe = orig_default.replace("'", "'\\''")
        cmds.append(f"sed -i 's|^[[:space:]]*default_entry:.*|default_entry: {safe}|' {target}")
    else:
        cmds.append(f"sed -i '/^[[:space:]]*default_entry:/d' {target}")
    if revert_remember:
        if had_remember and orig_remember:
            safe_r = orig_remember.replace("'", "'\\''")
            cmds.append(f"sed -i 's|^[[:space:]]*remember_last_entry:.*|remember_last_entry: {safe_r}|' {target}")
        else:
            cmds.append(f"sed -i '/^[[:space:]]*remember_last_entry:/d' {target}")
    # /mnt は Live 環境で使用中の場合があるため mkdir してから mount し、
    # sed 失敗時も umount だけは実行する (|| true で ocs 処理本体を止めない)。
    return f"mkdir -p /mnt && mount -o rw {shlex.quote(bootdev)} /mnt && " + " && ".join(cmds) + " ; umount /mnt || true"


def _limine_normal_default_value(lines: list[str], orig_default: str | None,
                                 had_default: bool) -> tuple[str | None, bool]:
    """バックアップ完了後の通常起動先を求める (v2.5.5)。

    要求仕様: バックアップ後は「2 sub linux-cachyos」(linux-cachyos の
    サブエントリ番号) が選択されるようにする。
    そのため数値インデックス (例: "2") を最優先で返す。見つからなければ
    フルパス (例: CachyOS/linux-cachyos)、それも無ければ元の default を
    パス正規化して使う。
    """
    idx = _limine_find_index_by_title(lines, "linux-cachyos")
    if idx is not None:
        return str(idx), True
    normal_path = _limine_find_entry_path_by_title(lines, "linux-cachyos")
    if normal_path is not None:
        return normal_path, True
    resolved = _limine_resolve_default_to_path(lines, orig_default)
    if resolved:
        return resolved, True
    return orig_default, had_default


@app.post("/api/backup/run")
async def backup_run(req: Request):
    """Limine 方式で無人 Clonezilla 実行エントリを準備する。

    次回1回のみ AutoBackup/AutoRestore を既定起動し、ocs_prerun と
    ocs_postrun の両方で default_entry を通常起動 (バックアップ時は
    linux-cachyos の番号) に戻し、remember_last_entry は no に固定する。
    """
    data = await _get_json(req)
    mode = data.get("mode", "").strip()
    device = _validate_block_device(data.get("device", "").strip())
    image = (data.get("image") or "").strip()

    iso_path = await _find_clonezilla_iso()
    if not iso_path:
        raise HTTPException(status_code=400, detail=f"{CLONE_ISO_DIR} に {CLONE_ISO_GLOB} が見つかりません")
    mnt = await run_cmd("findmnt -n -o SOURCE --target /iso", timeout=5)
    if not mnt["stdout"].strip():
        raise HTTPException(status_code=500, detail="/iso がマウントされていません")

    prefix = _clonezilla_image_prefix()
    targets = await _system_target_parts()
    if not targets:
        raise HTTPException(status_code=500, detail="バックアップ対象パーティション (/ 等) を検出できませんでした")
    target_str = " ".join(targets)

    if mode == "backup":
        stub = AUTO_BACKUP_STUB
        images = await _list_clonezilla_images(device)
        img_name = f"{prefix}-{datetime.now().strftime('%Y-%m-%d')}"
        if img_name in images:
            img_name = f"{prefix}-{datetime.now().strftime('%Y-%m-%d-%H%M%S')}"
        ocs_run = f"ocs-sr -q2 -j2 -z1p -sc -p reboot -batch saveparts {img_name} {target_str}"
        summary = f"保存先: {device} / イメージ: {img_name}"
    elif mode == "restore":
        stub = AUTO_RESTORE_STUB
        if not image:
            raise HTTPException(status_code=400, detail="image is required")
        if not re.fullmatch(rf"{re.escape(prefix)}-[A-Za-z0-9._-]+", image):
            raise HTTPException(status_code=400, detail="invalid image name")
        images = await _list_clonezilla_images(device)
        if image not in images:
            raise HTTPException(status_code=404, detail=f"イメージ {image} が {device} 上に見つかりません")
        ocs_run = f"ocs-sr -g auto -k -scr -p reboot -batch restoreparts {image} {target_str}"
        summary = f"復元元: {device} / イメージ: {image}"
    else:
        raise HTTPException(status_code=400, detail="mode must be 'backup' or 'restore'")

    # ISO 解析 + カーネル取り出し
    vmin, ird, btype, base_cmd = await _detect_limine_boot(iso_path)
    if btype != "live":
        raise HTTPException(status_code=500, detail="Clonezilla Live ISO (live 方式) を配置してください")
    iso_stub = os.path.basename(iso_path)
    if iso_stub.lower().endswith(".iso"):
        iso_stub = iso_stub[:-4]
    iso_stub = re.sub(r"[^A-Za-z0-9._-]+", "-", iso_stub).strip("-") or "clonezilla"
    await _limine_extract_kernel(iso_path, iso_stub, vmin, ird)

    lines = await _limine_load_lines()
    if lines is None:
        raise HTTPException(status_code=500, detail="/boot/limine.conf を読み取れませんでした")
    orig_default, had_default = _limine_get_default(lines)
    orig_remember, had_remember = _limine_get_remember(lines)

    revert = ""
    bootdev, rel = await _resolve_limine_conf_device()
    if bootdev:
        if mode == "backup":
            # 完了後の通常起動は linux-cachyos のサブエントリ番号 (例: "2") に戻す (v2.5.5)。
            # 素のタイトルだけだと何にもマッチせず自動起動が無効化され、
            # ディレクトリ CachyOS で選択停止するため (v2.5.2 修正)。
            # パス指定も有効だが、要求仕様どおり番号を最優先にする。
            # 無ければフルパス、さらに無ければ元の default をパス正規化して使う。
            rdef, rhad = _limine_normal_default_value(lines, orig_default, had_default)
            # remember_last_entry=yes は default_entry より優先され、
            # 直前に起動した AutoBackup を再度自動選択して無限ループになるため、
            # revert では元の yes に戻さず no に固定する (Limine CONFIG.md 仕様 + #459 対策)。
            revert = _build_default_revert_cmd(
                rdef, rhad, bootdev, rel,
                revert_remember=True, orig_remember="no", had_remember=True,
            )
        else:
            # 復元時も remember_last_entry が default_entry より優先されるため、
            # revert でも no に固定する (元の yes には戻さない)。
            # 素タイトルの場合はフルパスに正規化する (v2.5.2)。
            resolved = _limine_resolve_default_to_path(lines, orig_default)
            rdef, rhad = (resolved, True) if resolved else (orig_default, had_default)
            revert = _build_default_revert_cmd(
                rdef, rhad, bootdev, rel,
                revert_remember=True, orig_remember="no", had_remember=True,
            )
    # 解決できない場合は revert なし (復元は /boot 上書きで自然に戻る / バックアップは手動選択にフォールバック)

    cmdline = _build_ocs_cmdline(base_cmd, device, ocs_run, revert)
    entry = (
        f"{INDENT}//{stub}\n"
        f"{INDENT}comment: ISO: {os.path.basename(iso_path)}  (live, clonezilla-auto)\n"
        f"{INDENT}protocol: linux\n"
        f"{INDENT}module_path: boot():/{BOOT_ISO_SUBDIR}/{iso_stub}{ird}\n"
        f"{INDENT}path: boot():/{BOOT_ISO_SUBDIR}/{iso_stub}{vmin}\n"
        f"{INDENT}cmdline: {cmdline}\n"
    )
    bak = await _limine_backup()
    if not bak:
        raise HTTPException(status_code=500, detail="バックアップの作成に失敗しました")
    ok, err = await _limine_add_subentry(stub, entry)
    if not ok:
        raise HTTPException(status_code=500, detail=f"limine.confへの書き込みに失敗しました: {err}")

    lim_lines = await _limine_load_lines() or []
    auto_idx = _limine_find_index_by_stub(lim_lines, stub)
    # Limine のサブエントリは数値ではなくパス指定が必須
    # (数値でディレクトリを指すと自動起動が無効化され CachyOS が選択されたままになる)。
    auto_path = _limine_auto_entry_path(stub)
    if mode == "backup":
        if auto_idx is not None and revert:
            # 次回1回のみ AutoBackup を既定にし、Live 内 ocs_prerun/ocs_postrun で通常設定へ戻す
            await _limine_set_default(auto_path)
            await _limine_set_remember("no")
            message = (
                f"{summary}\n準備完了。再起動すると「ISO Boot > {stub}」が自動起動され、Clonezilla Live が "
                f"自動バックアップします (ocs_prerun/ocs_postrun で default_entry を linux-cachyos の番号へ戻し、"
                f"remember_last_entry は no のまま固定してから再起動します)\n"
                f"対象: {target_str}\n(remember_last_entry は no に設定。元の yes には戻しません)"
            )
        else:
            # limine.conf のデバイスを特定できない場合は従来どおり手動選択にフォールバック
            # (通常起動先だけは番号で戻しておく)
            fallback_idx = _limine_find_index_by_title(lim_lines, "linux-cachyos")
            if fallback_idx is not None:
                await _limine_set_default(str(fallback_idx))
            else:
                fallback_path = _limine_find_entry_path_by_title(lim_lines, "linux-cachyos")
                if fallback_path is not None:
                    await _limine_set_default(fallback_path)
            await _limine_set_remember("no")
            message = (
                f"{summary}\n準備完了 (自動1回起動は limine.conf のデバイス特定に失敗したため手動選択)。"
                f"再起動後の Limine メニューで「ISO Boot > {stub}」を手動選択すると "
                f"Clonezilla Live が自動処理します\n対象: {target_str}"
            )
    else:
        if auto_idx is not None:
            await _limine_set_default(auto_path)
            # remember_last_entry が yes だと default_entry より優先されるため無効化する
            await _limine_set_remember("no")
        message = (
            f"{summary}\n準備完了。再起動すると「ISO Boot > {stub}」が自動選択され、Clonezilla Live が "
            f"自動復元します (ocs_prerun/ocs_postrun で default_entry を元に戻し、remember_last_entry は no 固定)\n対象: {target_str}"
        )
    return {"success": True, "message": message, "stub": stub}


@app.post("/api/cachyui/restart")
async def restart_cachyui():
    """Restart cachy-UI service."""
    async def do_restart():
        await asyncio.sleep(0.5)
        await run_cmd(_sudo("systemctl restart cachyui"), timeout=15)
    asyncio.create_task(do_restart())
    return {"success": True, "stdout": "Restarting...", "errors": ""}


# --- cachy-UI self-update ---
if os.getuid() == 0:
    CACHYUI_UPDATE_LOG = "/var/log/cachyui-update.log"
    CACHYUI_UPDATE_PID = "/run/cachyui-update.pid"
else:
    CACHYUI_UPDATE_LOG = f"/tmp/cachyui-update-{os.getuid()}.log"
    CACHYUI_UPDATE_PID = f"/tmp/cachyui-update-{os.getuid()}.pid"

# 本体アップデート後に自動更新 (sync) する同梱アプリ。順序固定。
# (app名, 表示名, syncスクリプト名)
CACHYUI_BUNDLED_SYNC_APPS = (
    ("selfcode", "selfcode", "sync-selfcode.sh"),
    ("easylxd", "EasyLXD", "sync-easylxd.sh"),
    ("selfex", "selfEx", "sync-selfex.sh"),
    ("vmmanager", "VMmanager", "sync-vmmanager.sh"),
)
_SYNC_RESULT_RE = re.compile(
    r"^__CACHYUI_SYNC_RESULT__ app=(\S+) status=(success|skipped|failed)\s*$",
    re.MULTILINE,
)


def _parse_bundled_sync_results(log_text: str) -> list:
    """アップデートログの結果マーカーから同梱アプリの sync 結果を返す。

    同じアプリが複数回出てきた場合は最後の結果を採用し、
    CACHYUI_BUNDLED_SYNC_APPS の順序で返す。
    """
    labels = {app: label for app, label, _ in CACHYUI_BUNDLED_SYNC_APPS}
    latest = {}
    for app, status in _SYNC_RESULT_RE.findall(log_text or ""):
        if app in labels:
            latest[app] = status
    return [
        {"app": app, "label": labels[app], "status": latest[app]}
        for app, _, _ in CACHYUI_BUNDLED_SYNC_APPS
        if app in latest
    ]


def _bundled_sync_script_lines() -> list:
    """本体更新成功後に同梱4アプリを sync する bash 行を返す。

    - インストール済みかどうかは sync スクリプト自身の判定に任せ、
      「インストール先が見つかりません」で終了した場合は skipped とする。
    - cachyui.service は User=root のため通常はそのまま実行できる。
      非 root で起動されている場合のみ sudo -n で実行する
      (パスワード入力待ちで固まらないよう -n 付き)。
    - sync の失敗で本体アップデートを失敗扱いにしない。結果は
      __CACHYUI_SYNC_RESULT__ マーカーとしてログに残す。
    - 完了マーカー (__CACHYUI_UPDATE_DONE__) より前に実行するため、
      フロントエンドによる本体再起動とは競合しない。
    """
    app_dir = Path(__file__).resolve().parent
    lines = [
        # tee 経由でも sync 本体の終了コードを拾えるようにする
        # (これが無いとパイプラインの終了コードは tee のものになる)
        "set -o pipefail",
        "sync_bundled_app() {",
        '  local app="$1" label="$2" script="$3"',
        "  local tmp rc status",
        '  tmp=$(mktemp) || { echo "__CACHYUI_SYNC_RESULT__ app=$app status=failed";'
        ' echo "[cachy-UI update] $label の自動更新に失敗しました (一時ファイルを作成できません)"; return 0; }',
        '  echo "[cachy-UI update] 同梱アプリを自動更新します: $label"',
        "  rc=0",
        '  if [ "$(id -u)" -eq 0 ]; then',
        '    bash "$script" 2>&1 | tee "$tmp" || rc=${PIPESTATUS[0]}',
        "  else",
        '    sudo -n bash "$script" 2>&1 | tee "$tmp" || rc=${PIPESTATUS[0]}',
        "  fi",
        '  if [ "$rc" -eq 0 ]; then',
        "    status=success",
        '    echo "[cachy-UI update] $label の自動更新が完了しました"',
        '  elif grep -q "インストール先が見つかりません" "$tmp"; then',
        "    status=skipped",
        '    echo "[cachy-UI update] $label は未インストールのため自動更新をスキップしました"',
        "  else",
        "    status=failed",
        '    echo "[cachy-UI update] $label の自動更新に失敗しました (exit $rc)。本体アップデートは完了扱いとして続行します"',
        "  fi",
        '  echo "__CACHYUI_SYNC_RESULT__ app=$app status=$status"',
        '  rm -f "$tmp"',
        "  return 0",
        "}",
        'echo "[cachy-UI update] 同梱アプリ (selfcode / EasyLXD / selfEx) を自動更新します"',
    ]
    for app, label, script_name in CACHYUI_BUNDLED_SYNC_APPS:
        lines.append(
            "sync_bundled_app "
            + " ".join(
                shlex.quote(x)
                for x in (app, label, str(app_dir / script_name))
            )
        )
    return lines


@app.post("/api/system/selfupdate")
async def system_selfupdate():
    """Start cachy-UI self-update as a detached process.

    The updater runs independently of this server, so it always finishes
    even though the files being replaced belong to the running service.
    完了後はフロントエンドが自動で再起動→リフレッシュを実行する。
    システム全体更新 (pacman -Syu) は行わず cachy-UIのみ更新する。
    システム更新はパッケージ管理/Cachy-Updateから個別に実行する。
    セットアップ完了後・完了マーカーの前に、同梱4アプリ
    (selfcode / EasyLXD / selfEx) の sync を順に実行する。
    """
    try:
        with open(CACHYUI_UPDATE_PID, encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return {"success": False, "message": "アップデートが既に実行中です"}
    except FileNotFoundError:
        pass
    except (ValueError, ProcessLookupError):
        pass
    except PermissionError:
        return {"success": False, "message": "アップデートが既に実行中です"}

    script = "\n".join([
        "set -e",
        f"echo $$ > {CACHYUI_UPDATE_PID}",
        f"trap 'rm -f {CACHYUI_UPDATE_PID}' EXIT",
        f"exec > {CACHYUI_UPDATE_LOG} 2>&1",
        'echo "[cachy-UI update] start $(date)"',
        # 中断したpacmanの残留ロックがあると setup.sh 内の不足パッケージ導入が
        # 「データベースをロック出来ません」で失敗するため、事前に除去する。
        # pacman実行中は安全のため中断する。
        'if [ -e /var/lib/pacman/db.lck ]; then',
        '  if pgrep -x pacman >/dev/null 2>&1 || pgrep -f "pacman -S" >/dev/null 2>&1; then',
        '    echo "ERROR: pacmanが実行中のためアップデートを中断します (db.lck存在)" >&2',
        '    exit 1',
        '  else',
        '    echo "[cachy-UI update] removing stale pacman lock"',
        '    rm -f /var/lib/pacman/db.lck',
        '  fi',
        'fi',
        "rm -rf /tmp/cachyui-update",
        "git clone --depth 1 https://github.com/hirogura/cachyui.git /tmp/cachyui-update",
        # setup.sh 側の同梱同期と二重実行にならないよう、4アプリは
        # setup.sh では除き、下で結果マーカー付きで順に実行する。
        # 他の同梱アプリは setup.sh 側で従来通り同期される。
        # (旧版から更新する場合は旧 main.py がこの指定を付けないため、
        #  新しい setup.sh 側の同期で4アプリも更新される)
        "bash /tmp/cachyui-update/setup.sh --no-restart --skip-sysupdate"
        " --skip-bundled-sync selfcode,easylxd,selfex,vmmanager",
    ] + _bundled_sync_script_lines() + [
        'echo "[cachy-UI update] done $(date)"',
        "echo __CACHYUI_UPDATE_DONE__",
    ]) + "\n"

    await asyncio.create_subprocess_exec(
        "/bin/bash", "-c", script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"success": True, "message": "アップデートを開始しました"}


@app.get("/api/system/selfupdate/status")
async def system_selfupdate_status():
    """Return current self-update progress (running flag + log tail)."""
    running = False
    try:
        with open(CACHYUI_UPDATE_PID, encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        running = True
    except Exception:
        running = False

    log_tail = ""
    done = False
    bundled_sync = []
    try:
        with open(CACHYUI_UPDATE_LOG, encoding="utf-8", errors="replace") as f:
            content = f.read()
        done = "__CACHYUI_UPDATE_DONE__" in content
        log_tail = content[-3000:]
        bundled_sync = _parse_bundled_sync_results(content)
    except OSError:
        pass

    return {
        "running": running,
        "done": done,
        "log": log_tail,
        "bundled_sync": bundled_sync,
    }


@app.post("/api/system/reboot")
async def reboot_system():
    """Reboot the host system."""
    async def do_reboot():
        await asyncio.sleep(1.0)
        await run_cmd(f"{_sudo('/usr/bin/systemctl reboot')} || {_sudo('/usr/sbin/reboot')} || {_sudo('/sbin/reboot')} || {_sudo('reboot')}", timeout=15)
    asyncio.create_task(do_reboot())
    return {"success": True, "message": "システムを再起動しています..."}


@app.post("/api/system/shutdown")
async def shutdown_system():
    """Shut down the host system."""
    async def do_shutdown():
        await asyncio.sleep(1.0)
        await run_cmd(f"{_sudo('/usr/bin/systemctl poweroff')} || {_sudo('/usr/sbin/poweroff')} || {_sudo('/sbin/poweroff')} || {_sudo('poweroff')}", timeout=15)
    asyncio.create_task(do_shutdown())
    return {"success": True, "message": "システムをシャットダウンしています..."}


# ============================================================
# 7.5 ノートPC 蓋閉じでもスリープしない設定 (systemd-logind)
# ============================================================
# デスクトップ環境なしでサーバー運用するノートPC向け。
# /etc/systemd/logind.conf.d/ に drop-in を置き、蓋閉じ時の動作を ignore にする。
LID_SWITCH_DROPIN = "/etc/systemd/logind.conf.d/99-cachyui-no-suspend-on-lid.conf"
LID_SWITCH_CONTENT = (
    "[Login]\n"
    "HandleLidSwitch=ignore\n"
    "HandleLidSwitchExternalPower=ignore\n"
    "HandleLidSwitchDocked=ignore\n"
)
_LID_KEYS = ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked")


def _parse_lid_value(text: str, key: str) -> str | None:
    """設定ファイル本文から指定キーの有効値(最後の非コメント行)を返す。"""
    val: str | None = None
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";") or s.startswith("["):
            continue
        m = re.match(rf"^{re.escape(key)}\s*=\s*(\S+)", s)
        if m:
            # 行末コメント除去
            val = m.group(1).split("#")[0].split(";")[0].strip() or None
    return val


def _lid_switch_state() -> dict:
    """現在の蓋閉じ設定を返す。enabled は本機能の drop-in が有効な場合 True。"""
    values: dict = {}
    dropin_text = ""
    try:
        with open(LID_SWITCH_DROPIN, encoding="utf-8", errors="replace") as f:
            dropin_text = f.read()
    except OSError:
        pass
    main_text = ""
    try:
        with open("/etc/systemd/logind.conf", encoding="utf-8", errors="replace") as f:
            main_text = f.read()
    except OSError:
        pass
    enabled = all(_parse_lid_value(dropin_text, k) == "ignore" for k in _LID_KEYS)
    for k in _LID_KEYS:
        v = _parse_lid_value(dropin_text, k) or _parse_lid_value(main_text, k)
        values[k] = v or "未設定 (既定: suspend)"
    if enabled:
        detail = "有効 (蓋を閉じてもスリープしません)"
    elif any(_parse_lid_value(dropin_text, k) is not None for k in _LID_KEYS):
        detail = "一部のみ設定されています (再有効化推奨)"
    else:
        detail = "無効 (蓋を閉じるとスリープします)"
    return {"enabled": enabled, "values": values, "detail": detail}


@app.get("/api/system/lid-switch")
async def lid_switch_status():
    """蓋閉じスリープ抑止の状態を返す。"""
    return _lid_switch_state()


@app.post("/api/system/lid-switch")
async def lid_switch_set(req: Request):
    """蓋閉じスリープ抑止の有効/無効を切り替える。"""
    data = await _get_json(req)
    enable = data.get("enable", True)
    # 文字列 "false"/"0" 等も許容する
    if isinstance(enable, str):
        enable = enable.strip().lower() not in ("false", "0", "no", "off", "disable")
    enable = bool(enable)
    if enable:
        cmd = (
            f"mkdir -p {shlex.quote(os.path.dirname(LID_SWITCH_DROPIN))}"
            f" && printf %s {shlex.quote(LID_SWITCH_CONTENT)} > {shlex.quote(LID_SWITCH_DROPIN)}"
            f" && {_sudo('systemctl restart systemd-logind')}"
        )
        r = await run_cmd(cmd, timeout=60)
        if r["returncode"] != 0:
            return {"success": False,
                    "message": f"設定に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}
        return {"success": True,
                "message": "有効にしました。蓋を閉じてもスリープしません (systemd-logind を再起動済み)。",
                **_lid_switch_state()}
    else:
        cmd = f"rm -f {shlex.quote(LID_SWITCH_DROPIN)} && {_sudo('systemctl restart systemd-logind')}"
        r = await run_cmd(cmd, timeout=60)
        if r["returncode"] != 0:
            return {"success": False,
                    "message": f"無効化に失敗しました: {(r['stderr'] or r['stdout']).strip()[:500]}"}
        return {"success": True,
                "message": "無効にしました。蓋を閉じると通常通りスリープします。",
                **_lid_switch_state()}


# ============================================================
# 7.6 セキュリティ設定 (SSH / KDE Connect)
# ============================================================
# SSH の 22 番ポートは Tailscale のアドレス範囲からのみ許可するか、
# サービスごと無効化する。KDE Connect はユーザーセッションの autostart
# サービスと UFW の 1714:1764 許可をまとめて切り替える。
SSH_TAILNET_V4 = "100.64.0.0/10"
SSH_TAILNET_V6 = "fd7a:115c:a1e0::/48"
KDECONNECT_USER_UNIT = "app-org.kde.kdeconnect.daemon@autostart.service"


def _as_bool(value) -> bool:
    """JSON の真偽値を解釈する (文字列の false / 0 も False として扱う)。"""
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "disable", "disabled")
    return bool(value)


# 照会系コマンド (状態確認のみ)。これらはユーザーマネージャーの起動を試みない
_USER_SYSTEMCTL_QUERY_ACTIONS = {"is-active", "is-enabled", "is-failed"}


async def _ensure_user_manager_running(username: str) -> bool:
    """ユーザーマネージャー (systemd --user) のバスが利用可能か確認し、必要なら起動する。

    linger を有効化してもユーザーマネージャーは次回起動時に spawn されるため
    (loginctl man 参照)、ヘッドレス環境では enable-linger 直後でも
    /run/user/<uid>/bus が存在せず systemctl --user が接続に失敗する。
    その場合は system scope で user@<uid>.service を起動し、バスの出現を待つ。
    起動済みなら何もせず True を返す。
    """
    uid = _get_user_uid(username)
    bus_path = f"/run/user/{uid}/bus"
    if os.path.exists(bus_path):
        return True
    r = await run_cmd(_sudo(f"systemctl start user@{uid}.service"), timeout=60)
    if r["returncode"] != 0:
        return os.path.exists(bus_path)
    for _ in range(20):
        if os.path.exists(bus_path):
            return True
        await asyncio.sleep(0.5)
    return os.path.exists(bus_path)


async def _user_systemctl_args(username: str, args: str, timeout: int = 30) -> dict:
    """プライマリユーザーの user systemd を任意の引数で操作する。

    変更系コマンドでは事前にユーザーマネージャーの起動を確認する
    (ヘッドレス環境では未ログインのためバスが無いことがある)。
    照会系 (is-active 等) は起動を試みず、バスが無ければ従来どおり失敗する
    (状態表示のたびにユーザーマネージャーを起こし直すのを避けるため)。
    """
    action = args.strip().split(None, 1)[0] if args.strip() else ""
    if action not in _USER_SYSTEMCTL_QUERY_ACTIONS:
        await _ensure_user_manager_running(username)
    r = await run_cmd(f"id -u {shlex.quote(username)}", timeout=5)
    uid = r["stdout"].strip()
    if not uid.isdigit():
        uid = "1000"
    runtime = f"/run/user/{uid}"
    env_prefix = (
        f"env XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )
    return await run_cmd(
        _as_user_cmd(username, f"{env_prefix}systemctl --user {args}"),
        timeout=timeout,
    )


async def _user_systemctl(username: str, action: str) -> dict:
    """プライマリユーザーの user systemd で KDE Connect を操作する。"""
    return await _user_systemctl_args(
        username, f"{action} {KDECONNECT_USER_UNIT}")


async def _security_status() -> dict:
    """SSH / KDE Connect のサービス状態と UFW 許可状態を返す。"""
    ssh_active = (await run_cmd("systemctl is-active sshd 2>/dev/null", timeout=10))["stdout"].strip() == "active"
    ssh_enabled = (await run_cmd("systemctl is-enabled sshd 2>/dev/null", timeout=10))["stdout"].strip() == "enabled"

    # verbose 表示ではポート番号が "1714:1764/udp (KDE Connect)" のように出るため判定に使う
    ufw_r = await run_cmd(_sudo("ufw status verbose"), timeout=15)
    ufw_ok = ufw_r["returncode"] == 0
    lines = ufw_r["stdout"].splitlines() if ufw_ok else []
    ssh_anywhere = any(re.match(r"^\s*22(?:\s+\(v6\))?\s+ALLOW IN\s+Anywhere", line) for line in lines)
    ssh_tailnet = any(
        "ALLOW IN" in line and "22" in line
        and (SSH_TAILNET_V4 in line or SSH_TAILNET_V6 in line)
        for line in lines
    )
    kd_firewall = any("1714:1764" in line and "ALLOW IN" in line for line in lines)

    username, _, _ = get_primary_user()
    kd_active = (await _user_systemctl(username, "is-active"))["stdout"].strip() == "active"
    kd_unit_state = (await _user_systemctl(username, "is-enabled"))["stdout"].strip()

    return {
        "ufw_ok": ufw_ok,
        "ssh": {
            "active": ssh_active,
            "enabled": ssh_enabled,
            "firewall_anywhere": ssh_anywhere,
            "firewall_tailnet": ssh_tailnet,
            "firewall": "anywhere" if ssh_anywhere else ("tailnet" if ssh_tailnet else "none"),
        },
        "kdeconnect": {
            "active": kd_active,
            "unit_state": kd_unit_state,
            "firewall": kd_firewall,
        },
    }


@app.get("/api/system/security")
async def security_status():
    """セキュリティ関連設定の現在状態を返す。"""
    return await _security_status()


@app.post("/api/system/security/ssh-tailnet")
async def security_ssh_tailnet():
    """SSH (22) の UFW 許可を Tailnet 内限定に変更する。"""
    before = await _security_status()
    if before["ssh"]["firewall"] == "tailnet":
        return {"success": True,
                "message": "SSH は既に Tailnet 内限定です。", **before}

    # ufw delete allow 22 は IPv4 / IPv6 の両方のルールを削除する。
    await run_cmd(_sudo("ufw delete allow 22"), timeout=30)
    added = []
    for network in (SSH_TAILNET_V4, SSH_TAILNET_V6):
        added.append(await run_cmd(
            _sudo(f"ufw allow from {network} to any port 22 proto tcp comment 'cachy-ui SSH tailnet only'"),
            timeout=30,
        ))
    failed = [r for r in added if r["returncode"] != 0]
    if failed:
        err = (failed[0]["stderr"] or failed[0]["stdout"]).strip()[:500]
        return {"success": False, "message": f"UFW ルールの変更に失敗しました: {err}",
                **await _security_status()}

    return {"success": True,
            "message": f"SSH を Tailnet 内 ({SSH_TAILNET_V4} / {SSH_TAILNET_V6}) 限定に変更しました。",
            **await _security_status()}


@app.post("/api/system/security/ssh-disable")
async def security_ssh_disable():
    """sshd を停止・自動起動無効化し、UFW の SSH 許可も削除する。"""
    stopped = await run_cmd(_sudo("systemctl stop sshd"), timeout=30)
    disabled = await run_cmd(_sudo("systemctl disable sshd"), timeout=30)
    if stopped["returncode"] != 0 or disabled["returncode"] != 0:
        err = (stopped["stderr"] or stopped["stdout"] or disabled["stderr"]).strip()[:500]
        return {"success": False, "message": f"sshd の無効化に失敗しました: {err}",
                **await _security_status()}

    await run_cmd(_sudo("ufw delete allow 22"), timeout=30)
    for network in (SSH_TAILNET_V4, SSH_TAILNET_V6):
        await run_cmd(
            _sudo(f"ufw delete allow from {network} to any port 22 proto tcp"),
            timeout=30,
        )
    return {"success": True,
            "message": "SSH を無効化しました (sshd 停止・自動起動無効・UFW 許可削除)。",
            **await _security_status()}


@app.post("/api/system/security/kdeconnect")
async def security_kdeconnect(req: Request):
    """KDE Connect (ユーザーサービス + UFW 1714:1764) を有効/無効にする。"""
    data = await _get_json(req)
    enable = _as_bool(data.get("enable", True))
    username, _, _ = get_primary_user()

    if enable:
        await _user_systemctl(username, "unmask")
        started = await _user_systemctl(username, "start")
        ufw_r = await run_cmd(_sudo("ufw allow 'KDE Connect'"), timeout=30)
        if started["returncode"] != 0 or ufw_r["returncode"] != 0:
            err = (started["stderr"] or started["stdout"] or ufw_r["stderr"]).strip()[:500]
            return {"success": False, "message": f"KDE Connect の有効化に失敗しました: {err}",
                    **await _security_status()}
        return {"success": True, "message": "KDE Connect を有効にしました。",
                **await _security_status()}

    stopped = await _user_systemctl(username, "stop")
    masked = await _user_systemctl(username, "mask")
    if stopped["returncode"] != 0 or masked["returncode"] != 0:
        err = (stopped["stderr"] or stopped["stdout"] or masked["stderr"]).strip()[:500]
        return {"success": False, "message": f"KDE Connect の無効化に失敗しました: {err}",
                **await _security_status()}
    # UFW の KDE Connect アプリルールは udp / tcp の 2 本ずつあるため、
    # 1714:1764 の許可が消えるまで繰り返し削除する。
    for _ in range(4):
        chk = await run_cmd(_sudo("ufw status verbose"), timeout=15)
        if "1714:1764" not in chk["stdout"]:
            break
        await run_cmd(_sudo("ufw delete allow 'KDE Connect'"), timeout=30)
    return {"success": True,
            "message": "KDE Connect を無効にしました (サービス停止・自動起動マスク・UFW 許可削除)。",
            **await _security_status()}


# ============================================================
# 7.6b デスクトップ環境 (AIブラウザ操作用の最小仮想画面)
# ============================================================
# デスクトップ環境のない (CUI) PC に、フルデスクトップを入れずに
# 「AI が操作する headed Chromium + 人間が noVNC で同じ画面を見る」環境を作る。
# 構成は同梱ランチャー scripts/ai-browser-env.sh が担い、順序は
#   Xvfb (:99, 1280x800) → openbox → fcitx5 → chromium → x11vnc
# Chromium はプロファイル (~/.config/chromium-ai) を永続化し、
# CDP を 127.0.0.1:9222 で公開する (Playwright 等の AI エージェントが接続)。
# x11vnc は 127.0.0.1:5999 のみに待受し、パスワード認証する。
# noVNC の配信と WebSocket 中継は実画面用 noVNC (/novnc-desktop) と同じく
# cachy-UI が同一オリジン (/ai-novnc) で行うため、websockify プロセスや
# 新しい公開ポートは作らない (SSH 転送も不要で Tailscale 経由でそのまま開ける)。
# サービスはプライマリユーザーの user systemd ユニット
# (cachyui-ai-browser.service、oneshot + RemainAfterExit) で管理し、
# linger を有効化してログインなしでも起動時に自動起動する。
AI_BROWSER_DISPLAY = ":99"
AI_BROWSER_VNC_PORT = int(os.environ.get("AI_BROWSER_VNC_PORT", "5999"))
AI_BROWSER_CDP_PORT = int(os.environ.get("AI_BROWSER_CDP_PORT", "9222"))
AI_BROWSER_UNIT = "cachyui-ai-browser.service"
AI_BROWSER_SCRIPT_NAME = "cachyui-ai-browser.sh"
AI_BROWSER_PACKAGES = (
    "xorg-server-xvfb", "openbox", "chromium", "x11vnc",
    "noto-fonts-cjk", "fcitx5", "fcitx5-mozc",
)
AI_NOVNC_PREFIX = "/ai-novnc"
AI_BROWSER_SCRIPT_SRC = BASE_DIR / "scripts" / "ai-browser-env.sh"
AI_BROWSER_UNIT_CONTENT = """[Unit]
Description=Cachy-UI AI browser virtual desktop (Xvfb :99 + Chromium + x11vnc)
After=default.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=%h/.local/bin/cachyui-ai-browser.sh start
ExecStop=%h/.local/bin/cachyui-ai-browser.sh stop
TimeoutStartSec=180
TimeoutStopSec=90

[Install]
WantedBy=default.target
"""
_ai_browser_lock = asyncio.Lock()


def _ai_browser_config_dir(home: str) -> Path:
    return Path(home) / ".config" / "cachyui-ai-browser"


def _ai_browser_script_path(home: str) -> Path:
    return Path(home) / ".local" / "bin" / AI_BROWSER_SCRIPT_NAME


def _ai_browser_unit_path(home: str) -> Path:
    return Path(home) / ".config" / "systemd" / "user" / AI_BROWSER_UNIT


def _ai_browser_cdp_ok() -> bool:
    """CDP (127.0.0.1:9222/json/version) が Chromium の応答を返すか (同期処理)。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(
                f"http://127.0.0.1:{AI_BROWSER_CDP_PORT}/json/version",
                timeout=2) as resp:
            return resp.status == 200 and b'"Browser"' in resp.read(4096)
    except Exception:
        return False


async def _ai_browser_status_data() -> dict:
    """AIブラウザ用デスクトップ環境のパッケージ/サービス/稼働状態を返す。"""
    username, home, _shell = get_primary_user()
    checks = await asyncio.gather(*[
        run_cmd(f"pacman -Q {pkg} 2>/dev/null", timeout=10)
        for pkg in AI_BROWSER_PACKAGES
    ])
    packages = {pkg: r["returncode"] == 0
                for pkg, r in zip(AI_BROWSER_PACKAGES, checks)}
    packages_installed = all(packages.values())

    unit_installed = _ai_browser_unit_path(home).is_file()
    script_path = _ai_browser_script_path(home)
    script_installed = script_path.is_file() and os.access(script_path, os.X_OK)
    linger = Path(f"/var/lib/systemd/linger/{username}").is_file()

    unit_state = ""
    unit_enabled = False
    if unit_installed:
        state_r, enabled_r = await asyncio.gather(
            _user_systemctl_args(username, f"is-active {AI_BROWSER_UNIT}"),
            _user_systemctl_args(username, f"is-enabled {AI_BROWSER_UNIT}"),
        )
        unit_state = state_r["stdout"].strip()
        unit_enabled = enabled_r["stdout"].strip() == "enabled"

    cdp_ok, vnc_listening = await asyncio.gather(
        asyncio.to_thread(_ai_browser_cdp_ok),
        asyncio.to_thread(_opencode_novnc_port_listening, AI_BROWSER_VNC_PORT),
    )
    return {
        "installed": packages_installed and unit_installed and script_installed,
        "packages_installed": packages_installed,
        "packages": packages,
        "unit_installed": unit_installed,
        "script_installed": script_installed,
        "unit_state": unit_state,
        "unit_enabled": unit_enabled,
        "linger": linger,
        "running": bool(cdp_ok and vnc_listening),
        "cdp": bool(cdp_ok),
        "vnc_listening": bool(vnc_listening),
        "display": AI_BROWSER_DISPLAY,
        "vnc_port": AI_BROWSER_VNC_PORT,
        "cdp_port": AI_BROWSER_CDP_PORT,
        "cdp_url": f"http://127.0.0.1:{AI_BROWSER_CDP_PORT}",
        "profile_dir": str(Path(home) / ".config" / "chromium-ai"),
        "config_dir": str(_ai_browser_config_dir(home)),
        "script_path": str(script_path),
        "unit": AI_BROWSER_UNIT,
        "user": username,
    }


def _ensure_user_dir(path: Path, home: str, username: str) -> None:
    """ディレクトリを作成し、ホーム配下の親を含めて所有者をユーザーに戻す (同期処理)。"""
    path.mkdir(parents=True, exist_ok=True)
    cur = path
    home_path = Path(home)
    while True:
        _chown_user(str(cur), username)
        if cur == home_path or cur.parent == cur:
            break
        cur = cur.parent


def _install_ai_browser_files(username: str, home: str) -> None:
    """ランチャースクリプト / user ユニット / 運用メモを配置する (同期処理)。"""
    if not AI_BROWSER_SCRIPT_SRC.is_file():
        raise OSError(f"同梱ランチャーが見つかりません: {AI_BROWSER_SCRIPT_SRC}")

    script_path = _ai_browser_script_path(home)
    _ensure_user_dir(script_path.parent, home, username)
    fd = os.open(script_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
    try:
        os.write(fd, AI_BROWSER_SCRIPT_SRC.read_bytes())
    finally:
        os.close(fd)
    os.chmod(script_path, 0o755)
    _chown_user(str(script_path), username)

    unit_path = _ai_browser_unit_path(home)
    _ensure_user_dir(unit_path.parent, home, username)
    fd = os.open(unit_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, AI_BROWSER_UNIT_CONTENT.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(unit_path, 0o644)
    _chown_user(str(unit_path), username)

    readme_path = Path(home) / "AI_BROWSER_README.md"
    readme = f"""# AIブラウザ操作用デスクトップ環境 (cachy-UI)

デスクトップ環境のない PC 上の仮想画面で、Chromium を headed で動かす最小構成です。
AI エージェントと人間が同じブラウザセッションを共有できます。

## 構成

- 仮想ディスプレイ: Xvfb `DISPLAY={AI_BROWSER_DISPLAY}` (1280x800) + openbox
- ブラウザ: Chromium (プロファイル永続化: `~/.config/chromium-ai`)
- CDP: `http://127.0.0.1:{AI_BROWSER_CDP_PORT}` (AI エージェント接続用 /json/version)
- VNC: x11vnc `127.0.0.1:{AI_BROWSER_VNC_PORT}` (localhost のみ / パスワード認証)
- noVNC: cachy-UI が同一オリジンで配信・中継する (`/ai-novnc/`)。
  公開ポートは増えず、Tailscale 経由で cachy-UI を開けばそのまま画面が見られます。
- 日本語入力: fcitx5 + mozc (GTK_IM_MODULE=fcitx 等をランチャーが設定)

## 操作

cachy-UI の「アプリ/設定」>「デスクトップ環境」カードのボタンで行えます。
手動で行う場合:

```
~/.local/bin/cachyui-ai-browser.sh start    # 起動
~/.local/bin/cachyui-ai-browser.sh stop     # 停止
~/.local/bin/cachyui-ai-browser.sh status   # 状態確認
systemctl --user restart {AI_BROWSER_UNIT}  # サービスとして再起動
journalctl --user -u {AI_BROWSER_UNIT}      # ログ
```

サービスは linger 有効化済みのユーザーサービスとして PC 起動時に自動起動します。

## 人間が画面を見る方法

cachy-UI のカードの「画面を開く」ボタン (noVNC) を押すのが基本です
(VNC パスワードは自動で渡されます)。
SSH のポートフォワードで見る場合は次も使えます:

```
ssh -L {AI_BROWSER_VNC_PORT}:127.0.0.1:{AI_BROWSER_VNC_PORT} <user>@<host>
# → VNC クライアントで 127.0.0.1:{AI_BROWSER_VNC_PORT} へ接続
```

## AI エージェントからの接続

```
DISPLAY={AI_BROWSER_DISPLAY}
CDP エンドポイント: http://127.0.0.1:{AI_BROWSER_CDP_PORT}
```

(Playwright 等は既存の Chromium に connect_over_cdp でつないでください)

## VNC パスワード

`~/.config/cachyui-ai-browser/` に自動生成して保存しています (0600):

- `vnc-password`: 平文 (cachy-UI の noVNC 自動ログイン用)
- `vncpasswd`: x11vnc が読む形式

変更は cachy-UI カードの「パスワード再生成」ボタンで行えます
(再生成するとサービスも再起動します)。平文を直接編集した場合は
`vncpasswd` 側も合わせて作り直してください
(`x11vnc -storepasswd <パスワード> ~/.config/cachyui-ai-browser/vncpasswd`)。

## 確認コマンド

```
curl -s http://127.0.0.1:{AI_BROWSER_CDP_PORT}/json/version
ss -tlnp | grep -E ':{AI_BROWSER_VNC_PORT}|:{AI_BROWSER_CDP_PORT}'
```
"""
    fd = os.open(readme_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, readme.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(readme_path, 0o644)
    _chown_user(str(readme_path), username)


def _delete_ai_browser_password_files(home: str) -> None:
    """VNC パスワードファイル2点を削除する (同期処理。再生成用)。"""
    config_dir = _ai_browser_config_dir(home)
    for name in ("vnc-password", "vncpasswd"):
        (config_dir / name).unlink(missing_ok=True)


async def _wait_ai_browser_ready(attempts: int = 30) -> bool:
    """CDP と VNC の両方が応答するまで待つ (最大 attempts 秒)。"""
    for _ in range(attempts):
        cdp_ok = await asyncio.to_thread(_ai_browser_cdp_ok)
        if cdp_ok and await asyncio.to_thread(
                _opencode_novnc_port_listening, AI_BROWSER_VNC_PORT):
            return True
        await asyncio.sleep(1)
    return False


def _ai_browser_user_error(username: str) -> str | None:
    """デスクトップ環境を動かせるユーザーでなければ理由文を返す。"""
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return f"ユーザー {username} が見つかりません。"
    if username == "root" or uid < 1000:
        return ("ログインユーザーを特定できませんでした。"
                "root では仮想デスクトップを起動しないため中止します。")
    return None


def _ai_browser_busy_payload() -> dict:
    return {"success": False,
            "message": "AIブラウザ用デスクトップ環境の処理が実行中のため、完了後に再試行してください。"}


@app.get("/api/ai-browser/status")
async def ai_browser_status():
    """AIブラウザ用デスクトップ環境の状態を返す。"""
    return await _ai_browser_status_data()


@app.post("/api/ai-browser/install")
async def ai_browser_install():
    """パッケージ導入 + ランチャー/ユニット配置 + linger 有効化 + 起動を行う。"""
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, home, _shell = get_primary_user()
        err = _ai_browser_user_error(username)
        if err:
            return {"success": False, "message": err,
                    **await _ai_browser_status_data()}

        r = await run_cmd(
            _sudo("pacman -S --noconfirm --needed " + " ".join(AI_BROWSER_PACKAGES)),
            timeout=1800)
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-500:]
            return {"success": False,
                    "message": f"パッケージの導入に失敗しました: {detail}",
                    **await _ai_browser_status_data()}

        try:
            await asyncio.to_thread(_install_ai_browser_files, username, home)
            await asyncio.to_thread(
                _ensure_vnc_password_files, username, _ai_browser_config_dir(home))
        except (OSError, subprocess.SubprocessError) as e:
            return {"success": False, "message": f"ファイルの配置に失敗しました: {e}",
                    **await _ai_browser_status_data()}

        # ヘッドレスでも起動時に自動起動するよう linger を有効化する。
        # linger の有効化だけではユーザーマネージャーは起動しない (次回起動時) ため、
        # 直後の systemctl --user は _user_systemctl_args 側で user@<uid> を起動してから行う。
        linger_r = await run_cmd(
            _sudo(f"loginctl enable-linger {shlex.quote(username)}"), timeout=60)
        linger_ok = linger_r["returncode"] == 0

        await _user_systemctl_args(username, "daemon-reload", timeout=60)
        started = await _user_systemctl_args(
            username, f"enable --now {AI_BROWSER_UNIT}", timeout=240)
        if started["returncode"] != 0:
            detail = ((started["stderr"] or started["stdout"] or "").strip())[-500:]
            msg = (f"サービス ({AI_BROWSER_UNIT}) の有効化に失敗しました: {detail}。"
                   "ファイルとパッケージは導入済みです。PC へのログイン後 (または再起動後)、"
                   "カードの「開始」を押すか手動で有効化してください。")
            if not linger_ok:
                msg += (f" また linger の有効化にも失敗しています "
                        f"(`loginctl enable-linger {username}` を手動で実行してください)。")
            return {"success": False, "message": msg,
                    **await _ai_browser_status_data()}

        ready = await _wait_ai_browser_ready()
        status = await _ai_browser_status_data()
        msg = "AIブラウザ用デスクトップ環境をインストールし、起動しました。"
        if not linger_ok:
            msg += (f" ただし linger の有効化に失敗したため、自動起動は"
                    f"ログイン時に限られます (`loginctl enable-linger {username}` を手動実行してください)。")
        if ready:
            msg += " 「画面を開く」で noVNC を表示できます。"
        else:
            msg += (f" ただしまだ応答を確認できませんでした。"
                    f"`journalctl --user -u {AI_BROWSER_UNIT}` でログを確認してください。")
        return {"success": True, "message": msg, **status}


@app.post("/api/ai-browser/start")
async def ai_browser_start():
    """AIブラウザ用デスクトップ環境のサービスを開始する (自動起動も有効化する)。"""
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, home, _shell = get_primary_user()
        err = _ai_browser_user_error(username)
        if err:
            return {"success": False, "message": err,
                    **await _ai_browser_status_data()}
        if not _ai_browser_unit_path(home).is_file():
            return {"success": False,
                    "message": "まだインストールされていません。「インストール」を押してください。",
                    **await _ai_browser_status_data()}
        await _user_systemctl_args(username, "daemon-reload", timeout=60)
        # start ではなく enable --now にし、「無効化」で自動起動を切った状態からでも
        # 「開始」を押すだけで自動起動込みで復帰できるようにする。
        r = await _user_systemctl_args(
            username, f"enable --now {AI_BROWSER_UNIT}", timeout=240)
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-500:]
            return {"success": False, "message": f"起動に失敗しました: {detail}",
                    **await _ai_browser_status_data()}
        ready = await _wait_ai_browser_ready()
        status = await _ai_browser_status_data()
        if ready:
            return {"success": True,
                    "message": "AIブラウザ用デスクトップ環境を起動しました (自動起動も有効です)。",
                    **status}
        return {"success": False,
                "message": ("サービスは開始されましたが、CDP/VNC の応答を確認できませんでした。"
                            f"`journalctl --user -u {AI_BROWSER_UNIT}` でログを確認してください。"),
                **status}


@app.post("/api/ai-browser/stop")
async def ai_browser_stop():
    """AIブラウザ用デスクトップ環境のサービスを停止する。"""
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, _home, _shell = get_primary_user()
        r = await _user_systemctl_args(
            username, f"stop {AI_BROWSER_UNIT}", timeout=180)
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-500:]
            return {"success": False, "message": f"停止に失敗しました: {detail}",
                    **await _ai_browser_status_data()}
        return {"success": True,
                "message": "AIブラウザ用デスクトップ環境を停止しました。",
                **await _ai_browser_status_data()}


@app.post("/api/ai-browser/disable")
async def ai_browser_disable():
    """AIブラウザ用デスクトップ環境の自動起動を無効化して停止する。

    「停止」との違いは自動起動 (enable) も解除すること。linger 自体は
    維持する (他のユーザーサービスへの影響を避けるため)。
    再び自動起動させるには「開始」(enable --now) を押す。
    """
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, home, _shell = get_primary_user()
        if not _ai_browser_unit_path(home).is_file():
            return {"success": False,
                    "message": "まだインストールされていません。「インストール」を押してください。",
                    **await _ai_browser_status_data()}
        r = await _user_systemctl_args(
            username, f"disable --now {AI_BROWSER_UNIT}", timeout=180)
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-500:]
            return {"success": False, "message": f"無効化に失敗しました: {detail}",
                    **await _ai_browser_status_data()}
        return {"success": True,
                "message": "AIブラウザ用デスクトップ環境の自動起動を無効化し、停止しました。"
                           "再び自動起動させるには「開始」を押してください。",
                **await _ai_browser_status_data()}


@app.post("/api/ai-browser/restart")
async def ai_browser_restart():
    """AIブラウザ用デスクトップ環境のサービスを再起動する。"""
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, _home, _shell = get_primary_user()
        r = await _user_systemctl_args(
            username, f"restart {AI_BROWSER_UNIT}", timeout=300)
        if r["returncode"] != 0:
            detail = ((r["stderr"] or r["stdout"] or "").strip())[-500:]
            return {"success": False, "message": f"再起動に失敗しました: {detail}",
                    **await _ai_browser_status_data()}
        ready = await _wait_ai_browser_ready()
        status = await _ai_browser_status_data()
        if ready:
            return {"success": True,
                    "message": "AIブラウザ用デスクトップ環境を再起動しました。", **status}
        return {"success": False,
                "message": ("再起動しましたが、CDP/VNC の応答を確認できませんでした。"
                            f"`journalctl --user -u {AI_BROWSER_UNIT}` でログを確認してください。"),
                **status}


@app.post("/api/ai-browser/password-reset")
async def ai_browser_password_reset():
    """VNC パスワードを再生成する (稼働中ならサービスも再起動する)。"""
    if _ai_browser_lock.locked():
        return {**_ai_browser_busy_payload(), **await _ai_browser_status_data()}
    async with _ai_browser_lock:
        username, home, _shell = get_primary_user()
        err = _ai_browser_user_error(username)
        if err:
            return {"success": False, "message": err,
                    **await _ai_browser_status_data()}
        if not _ai_browser_unit_path(home).is_file():
            return {"success": False,
                    "message": "まだインストールされていません。「インストール」を押してください。",
                    **await _ai_browser_status_data()}
        try:
            await asyncio.to_thread(_delete_ai_browser_password_files, home)
            await asyncio.to_thread(
                _ensure_vnc_password_files, username, _ai_browser_config_dir(home))
        except (OSError, subprocess.SubprocessError) as e:
            return {"success": False, "message": f"パスワードの再生成に失敗しました: {e}",
                    **await _ai_browser_status_data()}

        state_r = await _user_systemctl_args(
            username, f"is-active {AI_BROWSER_UNIT}")
        if state_r["stdout"].strip() == "active":
            r = await _user_systemctl_args(
                username, f"restart {AI_BROWSER_UNIT}", timeout=300)
            if r["returncode"] != 0:
                detail = ((r["stderr"] or r["stdout"] or "").strip())[-300:]
                return {"success": False,
                        "message": f"パスワードは再生成しましたが再起動に失敗しました: {detail}",
                        **await _ai_browser_status_data()}
            await _wait_ai_browser_ready()
            msg = "VNC パスワードを再生成し、サービスを再起動しました（旧パスワードは無効です）。"
        else:
            msg = "VNC パスワードを再生成しました（旧パスワードは無効です）。次回の起動時から使われます。"
        return {"success": True, "message": msg,
                **await _ai_browser_status_data()}


@app.get("/api/ai-browser/novnc-password")
async def ai_browser_novnc_password():
    """仮想画面用 noVNC へ自動入力するための VNC パスワードを返す。

    実画面用パスワードとは別に ~/.config/cachyui-ai-browser/ (0600) で
    管理する。パスワード自体は URL には載せず、ページ側がフラグメント
    経由で noVNC に渡す。
    """
    _username, home, _shell = get_primary_user()
    password = await asyncio.to_thread(
        _read_vnc_password_file, _ai_browser_config_dir(home))
    if not password:
        return {"success": False,
                "message": "VNCパスワードがまだありません。「インストール」を押して準備してください。"}
    return {"success": True, "password": password}


@app.websocket(AI_NOVNC_PREFIX + "/websockify")
async def ai_browser_novnc_websockify(websocket: WebSocket):
    """仮想画面用 noVNC の WebSocket を x11vnc (127.0.0.1:5999) へ中継する。"""
    await _relay_websocket_to_tcp(websocket, AI_BROWSER_VNC_PORT)


@app.get(AI_NOVNC_PREFIX + "/{asset_path:path}")
async def ai_browser_novnc_asset(asset_path: str):
    """同梱 noVNC 資産を cachy-UI と同一オリジンで配信する (仮想画面用)。"""
    return _novnc_asset_response(AI_NOVNC_PREFIX, asset_path)


# ============================================================
# 7.7 pacman ロックファイル削除 (CachyOS Hello の Remove db lock と同じ動作)
# ============================================================
# CachyOS Hello (CachyOS-Welcome src/actions.rs remove_dblock) と同じく
# /var/lib/pacman/db.lck が存在すれば削除し、無ければその旨を返す。
PACMAN_DB_LOCK = "/var/lib/pacman/db.lck"


def _pacman_dblock_exists() -> bool:
    try:
        return os.path.exists(PACMAN_DB_LOCK)
    except Exception:
        return False


@app.get("/api/system/pacman-dblock")
async def pacman_dblock_status():
    """pacman ロックファイルの有無を返す。"""
    exists = await asyncio.to_thread(_pacman_dblock_exists)
    return {"exists": exists, "path": PACMAN_DB_LOCK}


@app.post("/api/system/pacman-dblock")
async def pacman_dblock_remove():
    """pacman ロックファイルを削除する (CachyOS Hello の Remove db lock と同じ動作)。"""
    exists = await asyncio.to_thread(_pacman_dblock_exists)
    if not exists:
        return {"success": True, "message": "ロックファイルはありませんでした (削除の必要はありません)。",
                "exists": False, "path": PACMAN_DB_LOCK}
    r = await run_cmd(_sudo(f"rm -f {shlex.quote(PACMAN_DB_LOCK)}"), timeout=15)
    still = await asyncio.to_thread(_pacman_dblock_exists)
    if r["returncode"] != 0 or still:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False,
                "message": f"削除に失敗しました: {err or 'ロックファイルが残っています'}",
                "exists": True, "path": PACMAN_DB_LOCK}
    return {"success": True, "message": "ロックファイルを削除しました。",
            "exists": False, "path": PACMAN_DB_LOCK}


# ============================================================
# 7.8 simdjson / nodejs 互換ガード (自動復旧 + 手動の応急処置)
# ============================================================
# cachyupdate (pacman -Syu) で simdjson が更新されると旧 SONAME の
# libsimdjson.so が消え、旧 SONAME にリンクされた nodejs が起動不可になる。
# pacman の依存はパッケージ名単位なので SONAME 変更を検出できず、リポジトリ側で
# nodejs が再ビルドされるまで壊れたままになる (rebuild-detector は警告のみ)。
# 対策は次の3層:
#   1. ALPM フック (scripts/99-cachyui-simdjson-guard.hook): simdjson / nodejs の
#      全トランザクション後に scripts/simdjson-node-guard.sh を遅延実行し、
#      UIを経由しない更新 (デスクトップ版 Cachy-Update や端末の pacman) でも復旧する。
#   2. ここの自動復旧: UI経由の各更新APIの直後に node の不足ライブラリを確認し、
#      壊れている場合のみ「node が必要とする SONAME を含むキャッシュ版」へ
#      合わせ直して selfcode / easy-lxd を再起動する。正常時は無言 (無条件に
#      旧版へ戻さないため、再ビルド済み環境で逆に壊すこともない)。
#   3. 下記の手動ボタン: 壊れている場合のみ同じ自動復旧を行う (保険)。
# IgnorePkg は設定しない。戻すバージョンは固定せず、キャッシュから選択する。
SIMDJSON_CACHE_DIR = "/var/cache/pacman/pkg"
SIMDJSON_SERVICES = "selfcode.service easy-lxd.service"
NODE_BIN = "/usr/bin/node"
_SIMDJSON_CACHE_RE = re.compile(
    r"^simdjson-(?:(\d+):)?([^-]+)-([^-]+)-([^-]+)\.pkg\.tar(?:\.[^.]+)?$"
)


def _vercmp(a: str, b: str) -> int:
    """pacman の vercmp で比較する (a<b: -1, a==b: 0, a>b: 1)。"""
    try:
        r = subprocess.run(["vercmp", a, b], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            return int((r.stdout or "").strip() or "0")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    # vercmp が使えない場合のフォールバック (文字列比較)
    return (a > b) - (a < b)


def _simdjson_cached_versions() -> list[tuple[str, str, str]]:
    """キャッシュ内の simdjson を [(バージョン, arch, パス), ...] 新しい順で返す。"""
    items = []
    for path in glob.glob(os.path.join(SIMDJSON_CACHE_DIR, "simdjson-*.pkg.tar.*")):
        m = _SIMDJSON_CACHE_RE.match(os.path.basename(path))
        if not m:
            continue
        epoch, pkgver, pkgrel, arch = m.groups()
        version = f"{epoch}:{pkgver}-{pkgrel}" if epoch else f"{pkgver}-{pkgrel}"
        items.append((version, arch, path))

    def _cmp(x, y):
        # バージョン降順。同一バージョンは x86_64_v3 を優先する。
        c = _vercmp(y[0], x[0])
        if c:
            return c
        return (0 if x[1] == "x86_64_v3" else 1) - (0 if y[1] == "x86_64_v3" else 1)

    items.sort(key=cmp_to_key(_cmp))
    return items


def _simdjson_downgrade_candidate(installed: str | None) -> tuple[str, str, str] | None:
    """切り戻し先 (バージョン, arch, パス) を返す。キャッシュが無ければ None。"""
    cached = _simdjson_cached_versions()
    if not cached:
        return None
    # 「更新後のバージョン」= インストール済みとキャッシュ内の最新のうち新しい方。
    # 既に旧版へ戻している状態でも、直近の更新前バージョンを候補にできるようにする。
    reference = cached[0][0]
    if installed and _vercmp(installed, reference) > 0:
        reference = installed
    for item in cached:
        if _vercmp(item[0], reference) < 0:
            return item
    # それより古いキャッシュが無い場合は最新を返す
    return cached[0]


def _node_missing_simdjson_soname() -> str | None:
    """node が必要だが存在しない libsimdjson の SONAME (例: libsimdjson.so.36) を返す。

    node が正常なときは None。壊れた node に対しても ldd は「=> not found」を
    出力するため、起動できない状態でも判定できる。
    """
    if not os.path.exists(NODE_BIN):
        return None
    try:
        r = subprocess.run(["ldd", NODE_BIN], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(libsimdjson\.so[^\s]*)\s+=>\s+not found", r.stdout or "")
    return m.group(1) if m else None


def _simdjson_pkg_contains_soname(path: str, soname: str) -> bool:
    """キャッシュ済み simdjson パッケージが usr/lib/<soname> を含むか。"""
    target = f"usr/lib/{soname}"
    for cmd in (["tar", "--zstd", "-tf", path], ["bsdtar", "-tf", path]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode == 0:
            return target in (r.stdout or "").splitlines()
    return False


def _simdjson_candidate_for_soname(soname: str | None) -> tuple[str, str, str] | None:
    """必要な SONAME を含む最新キャッシュ版 (バージョン, arch, パス) を返す。

    「直前の旧版」ではなく node が実際に必要とする SONAME を基準にするため、
    nodejs が再ビルド済みの環境では新しい側のキャッシュが選ばれ、
    旧版へ無条件に戻して逆に壊すことがない。
    """
    if not soname:
        return None
    for version, arch, path in _simdjson_cached_versions():  # 新しい順
        if _simdjson_pkg_contains_soname(path, soname):
            return (version, arch, path)
    return None


async def _restart_node_services() -> tuple[bool, list[str], str]:
    """有効化済み (または稼働中) の node 依存サービスを再起動する。"""
    restarted: list[str] = []
    errors: list[str] = []
    for svc in SIMDJSON_SERVICES.split():
        en = await run_cmd(f"systemctl is-enabled --quiet {svc} 2>/dev/null", timeout=15)
        ac = await run_cmd(f"systemctl is-active --quiet {svc} 2>/dev/null", timeout=15)
        if en["returncode"] != 0 and ac["returncode"] != 0:
            continue
        r = await run_cmd(_sudo(f"systemctl restart {svc}"), timeout=60)
        if r["returncode"] == 0:
            restarted.append(svc)
        else:
            err = ((r["stderr"] or r["stdout"]).strip() or "理由不明")[:300]
            errors.append(f"{svc}: {err}")
    return (not errors), restarted, "; ".join(errors)


async def _repair_node_simdjson_if_broken() -> dict:
    """node が libsimdjson 不足で壊れていれば、必要 SONAME を含むキャッシュ版へ合わせ直す。

    正常時は broken=False のみで何もしない。壊れている場合は壊れたまま
    (repaired=False) か、node が起動できる状態へ戻したか (repaired=True) を返す。
    ALPM フック経由でも同じ判定を scripts/simdjson-node-guard.sh が行う。
    """
    needed = await asyncio.to_thread(_node_missing_simdjson_soname)
    if not needed:
        return {"broken": False, "repaired": False, "needed_soname": None, "message": ""}
    cand = await asyncio.to_thread(_simdjson_candidate_for_soname, needed)
    if not cand:
        return {"broken": True, "repaired": False, "needed_soname": needed,
                "message": (f"nodejs が {needed} 不足で起動できませんが、該当版の "
                            "simdjson キャッシュがありません (/var/cache/pacman/pkg/ を確認してください)。")}
    r = await run_cmd(_sudo(f"pacman -U --noconfirm {shlex.quote(cand[2])}"), timeout=300)
    if r["returncode"] != 0:
        err = ((r["stderr"] or r["stdout"]).strip() or "理由不明")[:500]
        return {"broken": True, "repaired": False, "needed_soname": needed,
                "package": cand[2], "version": cand[0],
                "message": f"nodejs が {needed} 不足ですが、simdjson {cand[0]} の入れ直しに失敗しました: {err}"}
    still = await asyncio.to_thread(_node_missing_simdjson_soname)
    if still:
        return {"broken": True, "repaired": False, "needed_soname": needed,
                "package": cand[2], "version": cand[0],
                "message": f"simdjson {cand[0]} を入れ直しましたが、まだ {still} が不足しています。"}
    ok, restarted, err = await _restart_node_services()
    message = f"nodejs が必要とする {needed} に合わせて simdjson {cand[0]} を入れ直し、node を復旧しました"
    if restarted:
        message += f" ({', '.join(restarted)} を再起動)"
    if not ok:
        message += f"。ただしサービス再起動に失敗しました: {err}"
    return {"broken": True, "repaired": True, "restart_ok": ok, "needed_soname": needed,
            "package": cand[2], "version": cand[0], "message": message}


async def _simdjson_installed_version() -> str | None:
    """インストール済み simdjson のバージョン (例: 2:5.1.1-1.1) を返す。"""
    r = await run_cmd("pacman -Q simdjson", timeout=15)
    if r["returncode"] != 0:
        return None
    parts = (r["stdout"] or "").strip().split()
    return parts[1] if len(parts) >= 2 else None


async def _simdjson_state() -> dict:
    """画面表示・切り戻しに必要な状態をまとめて返す。"""
    installed = await _simdjson_installed_version()
    needed = await asyncio.to_thread(_node_missing_simdjson_soname)
    downgrade = await asyncio.to_thread(_simdjson_downgrade_candidate, installed)
    # 壊れているときは復旧先を、正常なときは旧版候補 (表示用) を candidate とする
    repair = await asyncio.to_thread(_simdjson_candidate_for_soname, needed) if needed else None
    chosen = repair if needed else downgrade
    return {
        "installed": installed,
        "candidate": chosen[0] if chosen else None,
        "package": chosen[2] if chosen else None,
        "exists": chosen is not None,
        "node_broken": needed is not None,
        "needed_soname": needed,
        "downgrade_candidate": downgrade[0] if downgrade else None,
        "repair_candidate": repair[0] if repair else None,
    }


@app.get("/api/system/simdjson-downgrade")
async def simdjson_downgrade_status():
    """切り戻し先の候補とインストール済みバージョンを返す。"""
    return await _simdjson_state()


@app.post("/api/system/simdjson-downgrade")
async def simdjson_downgrade_run():
    """node が壊れている場合のみ、必要 SONAME を含むキャッシュ版へ合わせ直す。

    正常な node に対して旧版へ戻すと逆に壊れるため、壊れていないときは
    何も行わずその旨を返す (従来の無条件ダウングレードは廃止)。
    """
    rep = await _repair_node_simdjson_if_broken()
    after = await _simdjson_state()
    if not rep["broken"]:
        return {"success": True, "repaired": False, **after,
                "message": ("nodejs は正常なため、simdjson の切り戻しは行いませんでした "
                            "(旧版へ戻すと逆に壊れます)。通常の更新を続けてください。")}
    if not rep["repaired"]:
        return {"success": False, "repaired": False, **after,
                "message": rep["message"]}
    return {"success": bool(rep.get("restart_ok", True)), "repaired": True, **after,
            "message": rep["message"] + " nodejs が再ビルドされたら通常の更新に戻してください。"}


# ============================================================
# ============================================================
# 8. Limine 管理 (cachy-isoboot 方式 / create-isopart 連携)
# ============================================================
# Limine には GRUB の loopback 機能が無いため、/iso の ISO から
# vmlinuz / initramfs を /boot/isos/<名前>/ に取り出して
# /boot/limine.conf の「/+ISO Boot」セクションにサブエントリを追加する。
# 対応ブート方式: archiso / casper / live (Debian/Clonezilla)
LIMINE_CONF = "/boot/limine.conf"
LIMINE_BACKUP_DIR = "/root/limine-boot-backups"
BOOT_ISO_SUBDIR = "isos"
MENU_SECTION = "/+ISO Boot"
INDENT = "  "
ISO_DIR = "/iso"


async def _read_text(path: str) -> str | None:
    """ファイルを読み取る。権限が無ければ sudo cat で代替する。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except PermissionError:
        res = await run_cmd(_sudo(f"cat {shlex.quote(path)}"))
        return res["stdout"] if res["returncode"] == 0 else None
    except OSError:
        return None


async def _write_root_file(path: str, content: str) -> tuple[bool, str]:
    """root 権限が必要なファイルを書き込む。"""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True, ""
    except PermissionError:
        fd, tmp = tempfile.mkstemp(prefix="cachyui_limine_", dir="/tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        try:
            res = await run_cmd(_sudo(f"cp {shlex.quote(tmp)} {shlex.quote(path)}"))
            return res["returncode"] == 0, res["stderr"]
        finally:
            os.unlink(tmp)


async def _efi_entries() -> list[dict]:
    which = await run_cmd("which efibootmgr")
    if which["returncode"] != 0:
        return []
    res = await run_cmd(_sudo("efibootmgr"), timeout=10)
    out = []
    for line in res["stdout"].splitlines():
        line = line.rstrip()
        if not line:
            continue
        out.append({"text": line, "active": line.startswith("*")})
    return out


def _limine_backup_name() -> str:
    return f"{LIMINE_BACKUP_DIR}/limine.conf.bak.{datetime.now().strftime('%Y%m%d_%H%M%S')}"


async def _limine_backup() -> str | None:
    dst = _limine_backup_name()
    await run_cmd(_sudo(f"mkdir -p {shlex.quote(LIMINE_BACKUP_DIR)}"))
    res = await run_cmd(_sudo(f"cp {shlex.quote(LIMINE_CONF)} {shlex.quote(dst)}"))
    return dst if res["returncode"] == 0 else None


def _limine_load_lines() -> list[str] | None:
    try:
        with open(LIMINE_CONF, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except OSError:
        return None


async def _limine_load_lines() -> list[str] | None:
    txt = await _read_text(LIMINE_CONF)
    return txt.splitlines() if txt is not None else None


async def _limine_flush_lines(lines: list[str]) -> tuple[bool, str]:
    out: list[str] = []
    prev_empty = False
    for line in lines:
        if line == "":
            if prev_empty:
                continue
            prev_empty = True
        else:
            prev_empty = False
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    content = "\n".join(out) + "\n"
    return await _write_root_file(LIMINE_CONF, content)


def _limine_find_section(lines: list[str]) -> int:
    for i, line in enumerate(lines):
        if line == MENU_SECTION:
            return i
    return -1


def _limine_content_end(lines: list[str], hdr: int) -> int:
    for i in range(hdr + 1, len(lines)):
        line = lines[i]
        if line != "" and not line[:1].isspace():
            return i
    return len(lines)


def _limine_scan_children(lines: list[str], hdr: int, end: int) -> tuple[list[str], list[int], list[int]]:
    stubs: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for i in range(hdr + 1, end):
        m = re.match(r"^\s*//(.+?)\s*$", lines[i])
        if not m:
            continue
        stubs.append(m.group(1).strip())
        starts.append(i)
        if len(starts) > 1:
            ends.append(i)
    if starts:
        ends.append(end)
    return stubs, starts, ends


async def _limine_add_subentry(stub: str, block_text: str) -> tuple[bool, str]:
    lines = await _limine_load_lines()
    if lines is None:
        return False, f"{LIMINE_CONF} を読み取れませんでした"
    block = block_text.strip("\n").splitlines()
    hdr = _limine_find_section(lines)
    if hdr >= 0:
        end = _limine_content_end(lines, hdr)
        stubs, starts, ends = _limine_scan_children(lines, hdr, end)
        for k, s in enumerate(stubs):
            if s == stub:
                del lines[starts[k]:ends[k]]
                break
        end = _limine_content_end(lines, _limine_find_section(lines))
        lines[end:end] = block
    else:
        if lines:
            lines.append("")
        lines.append(MENU_SECTION)
        lines.extend(block)
    return await _limine_flush_lines(lines)


async def _limine_remove_subentries(stubs: list[str]) -> tuple[int, str]:
    lines = await _limine_load_lines()
    if lines is None:
        return 0, f"{LIMINE_CONF} を読み取れませんでした"
    hdr = _limine_find_section(lines)
    if hdr < 0:
        return 0, ""
    end = _limine_content_end(lines, hdr)
    cur_stubs, starts, ends = _limine_scan_children(lines, hdr, end)
    todel = sorted([k for k, s in enumerate(cur_stubs) if s in stubs], reverse=True)
    for k in todel:
        del lines[starts[k]:ends[k]]
    # 子が残っていなければセクションごと撤去
    hdr2 = _limine_find_section(lines)
    if hdr2 >= 0:
        end2 = _limine_content_end(lines, hdr2)
        s2, _, _ = _limine_scan_children(lines, hdr2, end2)
        if not s2:
            del lines[hdr2:hdr2 + 1]
    ok, err = await _limine_flush_lines(lines)
    return (len(todel) if ok else 0), err


def _limine_parse_entries(lines: list[str]) -> list[dict]:
    """Limine エントリ一覧をパースする (1始まりの番号付き)。"""
    entries: list[dict] = []
    idx = 0
    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith("/"):
            continue
        idx += 1
        name = stripped.lstrip("/").lstrip("+")
        kind = "dir" if stripped.startswith("/+") else ("sub" if stripped.startswith("//") else "entry")
        entries.append({"index": idx, "name": name, "kind": kind, "raw": stripped})
    return entries


def _limine_get_default(lines: list[str]) -> tuple[str | None, bool]:
    for line in lines:
        m = re.match(r"^\s*default_entry\s*:\s*(.+?)\s*(?:#.*)?$", line, re.I)
        if m:
            return m.group(1).strip(), True
    return None, False


def _limine_get_remember(lines: list[str]) -> tuple[str | None, bool]:
    for line in lines:
        m = re.match(r"^\s*remember_last_entry\s*:\s*(.+?)\s*(?:#.*)?$", line, re.I)
        if m:
            return m.group(1).strip(), True
    return None, False


async def _limine_set_default(value: str) -> tuple[bool, str]:
    lines = await _limine_load_lines()
    if lines is None:
        return False, f"{LIMINE_CONF} を読み取れませんでした"
    done = False
    for i, line in enumerate(lines):
        if re.match(r"^\s*default_entry\s*:", line, re.I):
            lines[i] = f"default_entry: {value}"
            done = True
            break
    if not done:
        lines.insert(0, f"default_entry: {value}")
    return await _limine_flush_lines(lines)


async def _limine_set_remember(value: str) -> tuple[bool, str]:
    lines = await _limine_load_lines()
    if lines is None:
        return False, f"{LIMINE_CONF} を読み取れませんでした"
    done = False
    for i, line in enumerate(lines):
        if re.match(r"^\s*remember_last_entry\s*:", line, re.I):
            lines[i] = f"remember_last_entry: {value}"
            done = True
            break
    if not done:
        lines.insert(0, f"remember_last_entry: {value}")
    return await _limine_flush_lines(lines)


def _limine_get_timeout(lines: list[str]) -> str | None:
    """Limine表示時間 (timeout) を取得する。"""
    for line in lines:
        m = re.match(r"^\s*timeout\s*:\s*(.+?)\s*(?:#.*)?$", line, re.I)
        if m:
            return m.group(1).strip()
    return None


async def _limine_set_timeout(value: str) -> tuple[bool, str]:
    """Limine表示時間 (timeout) を設定する。"""
    lines = await _limine_load_lines()
    if lines is None:
        return False, f"{LIMINE_CONF} を読み取れませんでした"
    done = False
    for i, line in enumerate(lines):
        if re.match(r"^\s*timeout\s*:", line, re.I):
            lines[i] = f"timeout: {value}"
            done = True
            break
    if not done:
        lines.insert(0, f"timeout: {value}")
    return await _limine_flush_lines(lines)


def _limine_find_index_by_stub(lines: list[str], stub: str) -> int | None:
    idx = 0
    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith("/"):
            continue
        idx += 1
        if stripped.strip() == f"//{stub}":
            return idx
    return None


def _limine_find_index_by_title(lines: list[str], title: str) -> int | None:
    idx = 0
    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith("/"):
            continue
        idx += 1
        name = stripped.lstrip("/").lstrip("+")
        if name == title:
            return idx
    return None


def _limine_entry_depth(stripped: str) -> int:
    """先頭 '/' の数 (= Limine の階層深度) を返す。"""
    n = 0
    for ch in stripped:
        if ch == "/":
            n += 1
        else:
            break
    return n


def _limine_find_entry_path_by_title(lines: list[str], title: str) -> str | None:
    """タイトルから default_entry 用フルパス (例: CachyOS/linux-cachyos) を求める。

    Limine CONFIG.md では default_entry のパス指定は「ディレクトリ/サブエントリ」
    形式であり、サブエントリを素のタイトル (例: linux-cachyos) だけで指定すると
    何にもマッチせず自動起動が無効化される (ディレクトリ CachyOS で選択停止する)。
    そのため復帰先は必ずフルパスで指定する必要がある。
    """
    stack: list[str] = []
    top_match: str | None = None
    for line in lines:
        stripped = line.lstrip()
        if not stripped.startswith("/"):
            continue
        depth = _limine_entry_depth(stripped)
        if depth < 1:
            continue
        name = stripped[depth:].lstrip("+").strip()
        while len(stack) >= depth:
            stack.pop()
        stack.append(name)
        if name != title:
            continue
        if len(stack) >= 2:
            # サブエントリはフルパスで返す (最優先)
            return "/".join(_limine_escape_path_component(p) for p in stack)
        if top_match is None:
            top_match = _limine_escape_path_component(name)
    return top_match


def _limine_resolve_default_to_path(lines: list[str], value: str | None) -> str | None:
    """既存 default_entry 値を自動起動可能な形式に正規化する。

    数値・スラッシュ付きパスはそのまま維持する (数値は末尾追記方式のためズレない)。
    素のタイトルがサブエントリ名と一致する場合はフルパスに変換する。
    """
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if v.isdigit() or "/" in v:
        return v
    path = _limine_find_entry_path_by_title(lines, v)
    return path or v


def _limine_escape_path_component(name: str) -> str:
    """default_entry パス用にエントリ名をエスケープする (Limine CONFIG.md 準拠)。"""
    return name.replace("\\", "\\\\").replace("/", "\\/").replace("#", "\\#")


def _limine_auto_entry_path(stub: str) -> str:
    """ISO Boot ディレクトリ配下のサブエントリの default_entry 用パスを返す。

    Limine の default_entry は数値インデックスだとディレクトリを指すと
    自動起動が無効化されるため、サブエントリは「ISO Boot/Clonezilla-AutoBackup」
    のようなパス指定が必須 (CONFIG.md の entry path 形式)。
    """
    dir_name = MENU_SECTION.lstrip("/").lstrip("+")
    return f"{_limine_escape_path_component(dir_name)}/{_limine_escape_path_component(stub)}"


def _limine_archiso_to_loop(iso: str, cmdline: str) -> str:
    """archiso パラメータを img_dev/img_loop 方式に変換する。"""
    try:
        dev_r = subprocess.run(["findmnt", "-no", "SOURCE", "--target", iso],
                               capture_output=True, text=True, timeout=5)
        mp_r = subprocess.run(["findmnt", "-no", "TARGET", "--target", iso],
                              capture_output=True, text=True, timeout=5)
        dev, mp = dev_r.stdout.strip(), mp_r.stdout.strip()
    except Exception:
        return cmdline
    if "[" in dev and "]" in dev:
        dev = dev.split("[")[0]
    if not dev or not mp or iso == mp or not iso.startswith(mp + "/"):
        return cmdline
    rel = iso[len(mp) + 1:].lstrip("/")
    try:
        ur = subprocess.run(["blkid", "-p", "-o", "value", "-s", "UUID", dev],
                            capture_output=True, text=True, timeout=5)
        uuid = ur.stdout.strip()
        loop_dev = f"/dev/disk/by-uuid/{uuid}" if uuid else dev
    except Exception:
        loop_dev = dev
    out = re.sub(r"(archisosearchuuid|archisosearchfilename|archisolabel|archisodevice)=[^\\s]+", "", cmdline)
    return f"{out} img_dev={loop_dev} img_loop=/{rel}".strip()


def _limine_live_to_loop(iso: str, cmdline: str) -> str:
    """live (Debian/Clonezilla) パラメータを live-media/findiso 方式に変換する。"""
    out = re.sub(r"(findiso|fromiso|live-media|bootfrom)=[^\\s]+", "", cmdline)
    try:
        dev_r = subprocess.run(["findmnt", "-no", "SOURCE", "--target", iso],
                               capture_output=True, text=True, timeout=5)
        mp_r = subprocess.run(["findmnt", "-no", "TARGET", "--target", iso],
                              capture_output=True, text=True, timeout=5)
        dev, mp = dev_r.stdout.strip(), mp_r.stdout.strip()
    except Exception:
        return out.strip()
    if not dev or not mp or iso == mp or not iso.startswith(mp + "/"):
        return out.strip()
    rel = iso[len(mp) + 1:].lstrip("/")
    if "[" in dev and "]" in dev:
        dev = dev.split("[")[0]
    live_dev = dev if dev.startswith("/dev/") else ""
    if not live_dev:
        return f"{out} findiso={rel}".strip()
    return f"{out} live-media={live_dev} findiso={rel}".strip()


async def _detect_limine_boot(iso_path: str) -> tuple[str, str, str, str]:
    """ISO をループマウントして vmlinuz/initrd/方式/ベースcmdline を検出する。

    戻り値: (vmlinuz, initrd, boot_type, base_cmdline)
    boot_type は archiso / casper / live のいずれか。
    """
    tmp = f"/mnt/_cachyui_isoinspect_{os.getpid()}"
    await run_cmd(_sudo(f"mkdir -p {shlex.quote(tmp)}"))
    mounted = False
    try:
        mres = await run_cmd(_sudo(f"mount -o loop,ro {shlex.quote(iso_path)} {shlex.quote(tmp)}"), timeout=30)
        if mres["returncode"] != 0:
            raise HTTPException(status_code=500, detail=f"ISOをマウントできませんでした: {iso_path}")
        mounted = True

        def _exists(rel: str) -> bool:
            r = subprocess.run(["test", "-f", tmp + rel], timeout=5)
            return r.returncode == 0

        # --- archiso ---
        arch_kernel = ""
        for cand_dir in (f"{tmp}/arch/boot/x86_64", f"{tmp}/arch/boot"):
            try:
                for fn in sorted(os.listdir(cand_dir)):
                    if fn.startswith("vmlinuz"):
                        arch_kernel = f"{cand_dir}/{fn}"
                        break
                if arch_kernel:
                    break
            except OSError:
                continue
        if arch_kernel:
            kdir = os.path.dirname(arch_kernel)
            kbase = os.path.basename(arch_kernel)
            kname = kbase[8:] if kbase.startswith("vmlinuz-") else kbase
            initrd = ""
            for cand in (f"{kdir}/initramfs-{kname}.img",):
                if os.path.isfile(cand):
                    initrd = cand
                    break
            if not initrd:
                try:
                    for fn in sorted(os.listdir(kdir)):
                        if fn.startswith("initramfs") or fn.startswith("initrd"):
                            initrd = f"{kdir}/{fn}"
                            break
                except OSError:
                    pass
            if not initrd:
                raise HTTPException(status_code=500, detail="archiso の initramfs が見つかりません")
            vmlinuz_rel = arch_kernel[len(tmp):]
            initrd_rel = initrd[len(tmp):]
            cmdline = ""
            for cfg in ("boot/grub/grub.cfg", "boot/syslinux/archiso_sys-linux.cfg",
                        "boot/syslinux/archiso_sys.cfg", "arch/boot/syslinux/archiso_sys-linux.cfg"):
                cfg_p = os.path.join(tmp, cfg)
                if not os.path.isfile(cfg_p):
                    continue
                try:
                    with open(cfg_p, encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                    m = re.search(r"^\s*linux\s+/arch/\S+\s+(.+)$", txt, re.M)
                    if m:
                        cmdline = m.group(1)
                        break
                    m = re.search(r"^APPEND\s+(.+archiso.+)$", txt, re.M)
                    if m:
                        cmdline = m.group(1)
                        break
                except OSError:
                    continue
            if not cmdline or "$" in cmdline:
                cmdline = "archisobasedir=arch quiet splash"
            cmdline = _limine_archiso_to_loop(iso_path, cmdline)
            return vmlinuz_rel, initrd_rel, "archiso", cmdline.strip()

        # --- casper (Ubuntu系) ---
        if _exists("/casper/vmlinuz"):
            initrd = "/casper/initrd"
            for cand in ("/casper/initrd", "/casper/initrd.lz", "/casper/initrd.img"):
                if _exists(cand):
                    initrd = cand
                    break
            iso_abs = os.path.realpath(iso_path)
            return "/casper/vmlinuz", initrd, "casper", f"boot=casper iso-scan/filename={iso_abs} quiet splash ---"

        # --- live (Debian/Clonezilla) ---
        if _exists("/live/vmlinuz"):
            initrd = "/live/initrd.img" if _exists("/live/initrd.img") else "/live/initrd"
            live_cmd = ""
            for cfg in ("boot/grub/grub.cfg", "syslinux/isolinux.cfg", "syslinux/syslinux.cfg"):
                cfg_p = os.path.join(tmp, cfg)
                if not os.path.isfile(cfg_p):
                    continue
                try:
                    with open(cfg_p, encoding="utf-8", errors="replace") as f:
                        txt = f.read()
                    m = re.search(r"^\s*(?:\$linux_cmd|linuxefi|linux)\s+/live/vmlinuz\s+(.+)$", txt, re.M)
                    if m:
                        live_cmd = re.sub(r"\s*initrd=\S+", "", m.group(1)).strip()
                        break
                    m = re.search(r"^\s*append\s+(.+boot=live.+)$", txt, re.M | re.I)
                    if m:
                        live_cmd = re.sub(r"\s*initrd=\S+", "", m.group(1)).strip()
                        break
                except OSError:
                    continue
            if not live_cmd or "$" in live_cmd:
                live_cmd = "boot=live config components union=overlay quiet splash"
            live_cmd = _limine_live_to_loop(iso_path, live_cmd)
            return "/live/vmlinuz", initrd, "live", live_cmd.strip()

        raise HTTPException(status_code=500, detail="対応ブート方式を検出できません (archiso/casper/live のみ対応)")
    finally:
        if mounted:
            await run_cmd(_sudo(f"umount {shlex.quote(tmp)}"), timeout=15)
        await run_cmd(_sudo(f"rmdir {shlex.quote(tmp)} 2>/dev/null"))


async def _limine_extract_kernel(iso_path: str, stub: str, vmlinuz_rel: str, initrd_rel: str) -> None:
    """ISO から vmlinuz/initramfs を /boot/isos/<stub>/ に取り出す。"""
    dst = f"/boot/{BOOT_ISO_SUBDIR}/{stub}"
    chk = await run_cmd(f"test -f {shlex.quote(dst + vmlinuz_rel)} -a -f {shlex.quote(dst + initrd_rel)}", timeout=5)
    if chk["returncode"] == 0:
        return
    tmp = f"/mnt/_cachyui_isoextract_{os.getpid()}"
    await run_cmd(_sudo(f"mkdir -p {shlex.quote(tmp)}"))
    mounted = False
    try:
        mres = await run_cmd(_sudo(f"mount -o loop,ro {shlex.quote(iso_path)} {shlex.quote(tmp)}"), timeout=30)
        if mres["returncode"] != 0:
            raise HTTPException(status_code=500, detail="ISOをマウントできませんでした")
        mounted = True
        await run_cmd(_sudo(f"mkdir -p {shlex.quote(dst + '/' + os.path.dirname(vmlinuz_rel.strip('/')))} {shlex.quote(dst + '/' + os.path.dirname(initrd_rel.strip('/')))}"), timeout=10)
        c1 = await run_cmd(_sudo(f"cp {shlex.quote(tmp + vmlinuz_rel)} {shlex.quote(dst + vmlinuz_rel)}"), timeout=120)
        c2 = await run_cmd(_sudo(f"cp {shlex.quote(tmp + initrd_rel)} {shlex.quote(dst + initrd_rel)}"), timeout=120)
        if c1["returncode"] != 0 or c2["returncode"] != 0:
            raise HTTPException(status_code=500, detail="カーネル取り出しに失敗しました")
    finally:
        if mounted:
            await run_cmd(_sudo(f"umount {shlex.quote(tmp)}"), timeout=15)
        await run_cmd(_sudo(f"rmdir {shlex.quote(tmp)} 2>/dev/null"))


def _limine_build_entry(stub: str, iso_rel: str, vmlinuz_rel: str, initrd_rel: str,
                        cmdline: str, boot_type: str) -> str:
    return (
        f"{INDENT}//{stub}\n"
        f"{INDENT}comment: ISO: {iso_rel}  ({boot_type})\n"
        f"{INDENT}protocol: linux\n"
        f"{INDENT}module_path: boot():/{BOOT_ISO_SUBDIR}/{stub}{initrd_rel}\n"
        f"{INDENT}path: boot():/{BOOT_ISO_SUBDIR}/{stub}{vmlinuz_rel}\n"
        f"{INDENT}cmdline: {cmdline}\n"
    )


def _validate_limine_path(p: str) -> bool:
    if not p.startswith("/"):
        return False
    if ".." in p.split("/"):
        return False
    return not any(ch in p for ch in ('"', "'", "`", "\\", "\n", "\r", "$", ";", "&", "|", "<", ">"))


@app.get("/api/limine/info")
async def limine_info():
    """Limine 設定・エントリー一覧・EFI・/iso 状態を返す。"""
    lines = await _limine_load_lines()
    if lines is None:
        return {"exists": False, "conf": LIMINE_CONF, "entries": [],
                "efi": await _efi_entries(), "error": f"{LIMINE_CONF} が見つかりません"}
    entries = _limine_parse_entries(lines)
    default_val, has_default = _limine_get_default(lines)
    remember = None
    for line in lines:
        m = re.match(r"^\s*remember_last_entry\s*:\s*(.+?)\s*(?:#.*)?$", line, re.I)
        if m:
            remember = m.group(1).strip()
            break
    timeout_val = _limine_get_timeout(lines)
    hdr = _limine_find_section(lines)
    iso_entries: list[str] = []
    if hdr >= 0:
        end = _limine_content_end(lines, hdr)
        iso_entries, _, _ = _limine_scan_children(lines, hdr, end)
    mnt = await run_cmd("findmnt -n -o SOURCE,FSTYPE,SIZE --target /iso", timeout=5)
    fields = mnt["stdout"].split()
    return {
        "exists": True,
        "conf": LIMINE_CONF,
        "entries": entries,
        "default_entry": default_val,
        "has_default": has_default,
        "remember_last_entry": remember,
        "timeout": timeout_val,
        "iso_boot_entries": iso_entries,
        "iso_mounted": mnt["returncode"] == 0,
        "iso_source": fields[0] if len(fields) > 0 else None,
        "iso_fstype": fields[1] if len(fields) > 1 else None,
        "iso_size": fields[2] if len(fields) > 2 else None,
        "efi": await _efi_entries(),
    }


@app.get("/api/limine/isos")
async def limine_isos():
    """/iso 直下の ISO を一覧し、ブート方式を自動検出する。"""
    mnt = await run_cmd("findmnt -n --target /iso", timeout=5)
    if mnt["returncode"] != 0:
        return {"success": False, "error": "/iso に保存用パーティションがマウントされていません (create-isopart で作成してください)", "isos": []}
    fres = await run_cmd("find /iso -maxdepth 1 -name '*.iso' 2>/dev/null | LC_ALL=C sort", timeout=15)
    paths = [l.strip() for l in fres["stdout"].splitlines() if l.strip()]
    isos = []
    for full in paths:
        sz = await run_cmd(f"du -sh {shlex.quote(full)} 2>/dev/null | cut -f1", timeout=10)
        try:
            vmin, ird, btype, _ = await _detect_limine_boot(full)
        except HTTPException as e:
            vmin, ird, btype = "UNKNOWN", "UNKNOWN", "unknown"
            _ = e
        isos.append({"path": full, "name": os.path.basename(full),
                     "size": sz["stdout"].strip(), "vmlinuz": vmin, "initrd": ird, "boot_type": btype})
    return {"success": True, "isos": isos}


@app.get("/api/limine/isopart/status")
async def limine_isopart_status():
    """/iso マウント状態と btrfs パーティション構成を返す (create-isopart 用)。"""
    mnt = await run_cmd("findmnt -n -o SOURCE,FSTYPE,SIZE,TARGET --target /iso", timeout=5)
    disks = await run_cmd("lsblk -rno NAME,FSTYPE,SIZE,MOUNTPOINT,TYPE | awk '$2==\"btrfs\"'", timeout=10)
    return {
        "iso_mounted": mnt["returncode"] == 0,
        "iso_info": mnt["stdout"].strip(),
        "btrfs_parts": [l.strip() for l in disks["stdout"].splitlines() if l.strip()],
    }


@app.post("/api/limine/entries/add")
async def limine_entries_add(req: Request):
    """ISO からカーネルを取り出して Limine の ISO Boot エントリを追加する。"""
    data = await _get_json(req)
    isos = data.get("isos") or []
    if not isinstance(isos, list) or not isos:
        raise HTTPException(status_code=400, detail="isos are required")
    added: list[str] = []
    bak = await _limine_backup()
    if not bak:
        return {"success": False, "message": "バックアップの作成に失敗しました"}
    for item in isos:
        full = str(item.get("path", "")).strip()
        if not full.startswith("/iso/"):
            return {"success": False, "message": f"/iso 配下のISOを指定してください: {full}"}
        if not os.path.isfile(full):
            return {"success": False, "message": f"ISOが見つかりません: {full}"}
        stub = os.path.basename(full)
        if stub.lower().endswith(".iso"):
            stub = stub[:-4]
        stub = re.sub(r"[^A-Za-z0-9._-]+", "-", stub).strip("-") or "iso"
        vmin, ird, btype, base_cmd = await _detect_limine_boot(full)
        await _limine_extract_kernel(full, stub, vmin, ird)
        iso_rel = os.path.basename(full)
        entry = _limine_build_entry(stub, iso_rel, vmin, ird, base_cmd, btype)
        ok, err = await _limine_add_subentry(stub, entry)
        if not ok:
            return {"success": False, "message": f"Limineへの書き込みに失敗しました: {err}"}
        added.append(stub)
    msg = f"{len(added)}件のISOブートエントリーを追加しました ({', '.join(added)})\nバックアップ: {bak}\nlimine.conf は即時反映されます。再起動後の Limine メニュー「ISO Boot」から選択してください。"
    return {"success": True, "message": msg, "entries": added}


@app.post("/api/limine/entries/delete")
async def limine_entries_delete(req: Request):
    """ISO Boot サブエントリを削除する (stub 名指定)。"""
    data = await _get_json(req)
    stubs = data.get("stubs") or data.get("entries") or []
    if not isinstance(stubs, list) or not stubs:
        raise HTTPException(status_code=400, detail="stubs are required")
    clean = [re.sub(r"[^A-Za-z0-9._-]+", "-", str(s)) for s in stubs]
    bak = await _limine_backup()
    if not bak:
        return {"success": False, "message": "バックアップの作成に失敗しました"}
    removed, err = await _limine_remove_subentries(clean)
    if err:
        return {"success": False, "message": f"削除に失敗しました: {err}"}
    return {"success": True, "message": f"{removed}件削除しました\nバックアップ: {bak}"}


@app.post("/api/limine/default")
async def limine_set_default(req: Request):
    """次回起動エントリ (default_entry) を設定する。"""
    data = await _get_json(req)
    value = str(data.get("value", "")).strip()
    if not value:
        raise HTTPException(status_code=400, detail="value is required")
    if not re.fullmatch(r"[A-Za-z0-9_+\-/ ]+", value):
        raise HTTPException(status_code=400, detail="invalid value")
    bak = await _limine_backup()
    ok, err = await _limine_set_default(value)
    if not ok:
        return {"success": False, "message": f"default_entry の変更に失敗しました: {err}"}
    return {"success": True, "message": f"default_entry を {value} に設定しました\nバックアップ: {bak}"}


@app.post("/api/limine/timeout")
async def limine_set_timeout(req: Request):
    """Limine表示時間 (timeout) を設定する (1〜10秒)。"""
    data = await _get_json(req)
    value = str(data.get("value", "")).strip()
    if not re.fullmatch(r"[1-9]|10", value):
        raise HTTPException(status_code=400, detail="timeout は 1〜10 の秒数を指定してください")
    bak = await _limine_backup()
    ok, err = await _limine_set_timeout(value)
    if not ok:
        return {"success": False, "message": f"timeout の変更に失敗しました: {err}"}
    return {"success": True, "message": f"表示時間を {value} 秒に設定しました\nバックアップ: {bak}"}


# --- ISO ダウンロード (Limine /iso 用・汎用) ---
_iso_dl_state: dict = {
    "running": False, "success": None, "cancelled": False,
    "log": "", "filename": "", "path": "", "total": None,
}
_iso_dl_lock = asyncio.Lock()
_iso_dl_proc: asyncio.subprocess.Process | None = None


def _reset_iso_dl_state(**kw) -> None:
    _iso_dl_state.clear()
    _iso_dl_state.update({
        "running": False, "success": None, "cancelled": False,
        "log": "", "filename": "", "path": "", "total": None,
    }, **kw)


def _probe_content_length(url: str) -> int | None:
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "cachyui"})
        with urllib.request.urlopen(req, timeout=5, context=_SSL_UNVERIFIED) as resp:
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl else None
    except Exception:
        return None


async def _iso_download_worker(proc: asyncio.subprocess.Process, part: str, dest: str) -> None:
    global _iso_dl_proc
    try:
        _, stderr = await proc.communicate()
        rc = proc.returncode
        async with _iso_dl_lock:
            if rc == 0:
                # ダウンロード完了後に .part を正式なファイル名へ変更する
                mv = await run_cmd(_sudo(f"mv -f {shlex.quote(part)} {shlex.quote(dest)}"))
                if mv["returncode"] == 0:
                    _iso_dl_state["success"] = True
                    _iso_dl_state["log"] = ""
                else:
                    _iso_dl_state["success"] = False
                    _iso_dl_state["log"] = mv["stderr"].strip() or "保存先への移動に失敗しました"
            else:
                _iso_dl_state["success"] = False
                err_lines = [l.strip() for l in stderr.decode("utf-8", errors="replace").splitlines() if l.strip()]
                if _iso_dl_state["cancelled"]:
                    _iso_dl_state["log"] = "キャンセルしました"
                elif rc == 4 and not err_lines:
                    _iso_dl_state["log"] = "ネットワークエラー (wget exit code 4)。接続を確認して再度ダウンロードしてください (途中から再開します)"
                else:
                    _iso_dl_state["log"] = err_lines[-1] if err_lines else f"wget exit code {rc}"
                # 失敗しても .part を残し、再試行時に --continue で再開できるようにする
                if _iso_dl_state["cancelled"] or not os.path.exists(part) or os.path.getsize(part) == 0:
                    await run_cmd(_sudo(f"rm -f {shlex.quote(part)}"))
            _iso_dl_state["running"] = False
    except Exception as e:
        async with _iso_dl_lock:
            _iso_dl_state["success"] = False
            _iso_dl_state["log"] = str(e)
            _iso_dl_state["running"] = False
    finally:
        _iso_dl_proc = None


async def _start_iso_download(url: str, filename: str) -> dict:
    global _iso_dl_proc
    if not re.match(r"^https?://", url):
        return {"success": False, "message": "http:// または https:// で始まるURLを入力してください"}
    if any(ch in filename for ch in ('"', "'", "`", "\\", "$", ";", "&", "|", "<", ">")):
        return {"success": False, "message": "ファイル名に使用できない文字が含まれています"}
    w = await run_cmd("which wget")
    if w["returncode"] != 0:
        return {"success": False, "message": "wget が見つかりません (sudo pacman -S wget)"}
    mnt = await run_cmd("findmnt -n --target /iso", timeout=5)
    if mnt["returncode"] != 0:
        return {"success": False, "message": "/iso に保存用パーティションがマウントされていません"}
    dest = f"/iso/{filename}"
    if os.path.exists(dest):
        return {"success": False, "message": f"同名のファイルが既に存在します: {filename}"}
    total = await asyncio.to_thread(_probe_content_length, url)
    async with _iso_dl_lock:
        if _iso_dl_state["running"]:
            return {"success": False, "message": "ダウンロードが既に実行中です"}
        # 失敗時に残した .part があれば --continue で途中から再開する
        part = dest + ".part"
        cmd = _sudo(
            f"wget --no-verbose --continue --tries=3 --timeout=60 "
            f"-O {shlex.quote(part)} {shlex.quote(url)}"
        )
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        _iso_dl_proc = proc
        _reset_iso_dl_state(running=True, filename=filename, path=part, total=total)
        asyncio.create_task(_iso_download_worker(proc, part, dest))
    return {"success": True, "filename": filename}


@app.post("/api/limine/iso-download")
async def limine_iso_download(req: Request):
    """/iso へ汎用 ISO をダウンロードする。"""
    data = await _get_json(req)
    url = (data.get("url") or "").strip()
    if not url:
        return {"success": False, "message": "ISOイメージのURLを入力してください"}
    if any(ch in url for ch in ('"', "'", "`", "\\", "\n", "\r", "$", ";", "&", "|", "<", ">")):
        return {"success": False, "message": "URLに使用できない文字が含まれています"}
    fname = os.path.basename(urllib.parse.urlparse(url).path)
    if not fname.lower().endswith(".iso"):
        return {"success": False, "message": "URLの末尾が.isoとなっている直接リンクを指定してください"}
    return await _start_iso_download(url, fname)


@app.get("/api/limine/iso-download/status")
async def limine_iso_download_status():
    st = dict(_iso_dl_state)
    size = 0
    try:
        if st["path"] and os.path.isfile(st["path"]):
            size = os.path.getsize(st["path"])
    except OSError:
        size = 0
    st["size"] = size
    st.pop("path", None)
    return st


@app.post("/api/limine/iso-download/cancel")
async def limine_iso_download_cancel():
    async with _iso_dl_lock:
        if not _iso_dl_state["running"]:
            return {"success": False, "message": "実行中のダウンロードはありません"}
        _iso_dl_state["cancelled"] = True
        proc = _iso_dl_proc
    if proc is not None and proc.returncode is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
    return {"success": True, "message": "ダウンロードをキャンセルしています..."}


# --- CachyOS ISO 一覧 (build.cachyos.org ミラー) ---
_CACHYOS_ISO_BASE = "https://build.cachyos.org/ISO"
_CACHYOS_EDITIONS = ["desktop", "kde", "handheld", "cli"]


@app.get("/api/limine/cachyos-editions")
async def cachyos_editions():
    return {"editions": _CACHYOS_EDITIONS}


@app.get("/api/limine/cachyos-files")
async def cachyos_files(edition: str = "desktop"):
    """指定エディションの最新 ISO 一覧をミラーから取得する。"""
    if edition not in _CACHYOS_EDITIONS:
        raise HTTPException(status_code=400, detail="不正なエディション指定です")
    base = f"{_CACHYOS_ISO_BASE}/{edition}/"
    try:
        req = urllib.request.Request(base, headers={"User-Agent": "cachyui"})
        resp = await asyncio.to_thread(
            lambda: urllib.request.urlopen(req, timeout=15, context=_SSL_UNVERIFIED)
        )
        html = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"CachyOSミラーへの接続に失敗しました: {e}")
    dates = sorted(set(re.findall(r'href="(\d{6})/"', html)), reverse=True)
    if not dates:
        return {"files": [], "edition": edition}
    latest = dates[0]
    dir_url = f"{base}{latest}/"
    try:
        req2 = urllib.request.Request(dir_url, headers={"User-Agent": "cachyui"})
        resp2 = await asyncio.to_thread(
            lambda: urllib.request.urlopen(req2, timeout=15, context=_SSL_UNVERIFIED)
        )
        html2 = resp2.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"CachyOSミラーへの接続に失敗しました: {e}")
    files = []
    for name in sorted(set(re.findall(r'href="((?:cachyos-)?[^"]*\.iso)"', html2))):
        if name.endswith((".sha1", ".sha256", ".sig")):
            continue
        files.append({"name": name, "download_url": f"{dir_url}{name}", "date": latest})
    return {"files": files, "edition": edition, "date": latest}


@app.post("/api/limine/cachyos-download")
async def cachyos_download(req: Request):
    data = await _get_json(req)
    url = (data.get("url") or "").strip()
    filename = (data.get("filename") or "").strip()
    if not url or not filename:
        return {"success": False, "message": "URLとファイル名を指定してください"}
    if not url.startswith(_CACHYOS_ISO_BASE):
        return {"success": False, "message": "CachyOSミラーのURLを指定してください"}
    if not filename.lower().endswith(".iso"):
        return {"success": False, "message": "ISOファイルを指定してください"}
    return await _start_iso_download(url, filename)


# ============================================================
# 8.5 Snapper スナップショット管理
# ============================================================
SNAPPER_CONFIG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SNAPPER_CLEANUP_VALUES = {"number", "timeline", "empty"}


def _validate_snapper_config(config: str) -> str:
    """snapper設定名を検証する (既定は root)。"""
    config = (config or "").strip() or "root"
    if not SNAPPER_CONFIG_RE.fullmatch(config):
        raise HTTPException(status_code=400, detail="invalid config name")
    return config


def _validate_snapshot_number(number) -> int:
    try:
        n = int(number)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid snapshot number")
    if n < 0:
        raise HTTPException(status_code=400, detail="invalid snapshot number")
    return n


def _parse_snapper_list_csv(stdout: str) -> list[dict] | None:
    """snapper --csvout list の出力をパースする。失敗時は None。"""
    import csv as _csv
    import io as _io

    lines = [l for l in stdout.splitlines() if l.strip()]
    if not lines:
        return []
    try:
        rows = list(_csv.reader(_io.StringIO("\n".join(lines))))
    except Exception:
        return None
    if not rows:
        return []
    header = [c.strip().lower() for c in rows[0]]
    # ヘッダ行でなければ CSV 形式ではない
    if not any(h in ("#", "number", "no.", "no") for h in header):
        return None

    def _col(*names):
        for i, h in enumerate(header):
            if h in names:
                return i
        return None

    i_num = _col("#", "number", "no.", "no")
    i_type = _col("type")
    i_pre = _col("pre #", "pre number", "pre", "pre#")
    i_date = _col("date")
    i_user = _col("user")
    i_cleanup = _col("cleanup")
    i_desc = _col("description")
    i_userdata = _col("userdata")
    snapshots = []
    for r in rows[1:]:
        if i_num is None or i_num >= len(r):
            continue
        num = r[i_num].strip()
        if not num.isdigit():
            continue
        snapshots.append({
            "number": int(num),
            "type": r[i_type].strip() if i_type is not None and i_type < len(r) else "",
            "pre": r[i_pre].strip() if i_pre is not None and i_pre < len(r) else "",
            "date": r[i_date].strip() if i_date is not None and i_date < len(r) else "",
            "user": r[i_user].strip() if i_user is not None and i_user < len(r) else "",
            "cleanup": r[i_cleanup].strip() if i_cleanup is not None and i_cleanup < len(r) else "",
            "description": r[i_desc].strip() if i_desc is not None and i_desc < len(r) else "",
            "userdata": r[i_userdata].strip() if i_userdata is not None and i_userdata < len(r) else "",
        })
    return snapshots


def _parse_snapper_list_plain(stdout: str) -> list[dict]:
    """snapper list (表形式) の出力をパースするフォールバック。"""
    snapshots = []
    for line in stdout.splitlines():
        if "|" not in line:
            continue
        cols = [c.strip() for c in line.split("|")]
        if not cols or not cols[0].isdigit():
            continue
        # 期待する列: # | Type | Pre # | Date | User | Cleanup | Description | Userdata
        snapshots.append({
            "number": int(cols[0]),
            "type": cols[1] if len(cols) > 1 else "",
            "pre": cols[2] if len(cols) > 2 else "",
            "date": cols[3] if len(cols) > 3 else "",
            "user": cols[4] if len(cols) > 4 else "",
            "cleanup": cols[5] if len(cols) > 5 else "",
            "description": cols[6] if len(cols) > 6 else "",
            "userdata": cols[7] if len(cols) > 7 else "",
        })
    return snapshots


def _snapper_is_btrfs_error(text: str) -> bool:
    """snapper の出力が「/ が btrfs ではない」系の失敗かを判定する。

    Limine メニューからスナップショット起動中は / が overlayfs になるため
    `snapper list` が `query default id failed, subvolume is not a btrfs subvolume`
    で失敗する (snapper の仕様)。この場合は info.xml 直読みにフォールバックする。
    """
    low = (text or "").lower()
    return any(k in low for k in (
        "query default id failed",
        "subvolume is not a btrfs subvolume",
        "not a btrfs filesystem",
        ".snapshots is not a btrfs subvolume",
    ))


async def _snapper_boot_state() -> dict:
    """スナップショット起動中 (overlay) かを判定する。"""
    fstype = ""
    try:
        r = await run_cmd("findmnt -no FSTYPE / 2>/dev/null", timeout=5)
        if r["returncode"] == 0:
            fstype = (r["stdout"] or "").strip().splitlines()[0].strip() if (r["stdout"] or "").strip() else ""
    except Exception:
        pass
    snapshot_boot = bool(fstype and fstype != "btrfs")
    # btrfs 判定が取れない環境では subvolume show の成否で補完する
    if not snapshot_boot:
        try:
            chk = await run_cmd(_sudo("btrfs subvolume show / 2>&1"), timeout=10)
            out = ((chk.get("stdout") or "") + (chk.get("stderr") or ""))
            if chk["returncode"] != 0 and _snapper_is_btrfs_error(out):
                snapshot_boot = True
        except Exception:
            pass
    return {"snapshot_boot": snapshot_boot, "fstype_root": fstype}


def _snapper_boot_snapshot_id() -> int | None:
    """起動中のスナップショット ID を /proc/cmdline から求める (通常起動時は None)。

    Limine のスナップショット起動では `rootflags=subvol=/@/.snapshots/<N>/snapshot`
    のようにカーネルコマンドラインに番号が含まれる (limine-snapper-restore の
    is_snapshot() と同じ判定)。
    """
    try:
        with open("/proc/cmdline", encoding="utf-8", errors="replace") as f:
            cmdline = f.read()
    except OSError:
        return None
    m = re.search(r"rootflags.*subvol=.*?/([0-9]+)/snapshot", cmdline)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


async def _snapper_btrfs_device(extra_targets: list[str] | None = None) -> str:
    """btrfs ファイルシステムのデバイスパスを求める (top-level マウント用)。

    / が overlayfs のスナップショット起動中でも /home 等は btrfs のままなので、
    そちらからデバイスを特定できる。`[...]` サフィックス (subvol 表示) は除去する。
    """
    targets = list(extra_targets or []) + ["/home", "/.snapshots", "/var/log", "/"]
    for target in targets:
        try:
            d = await run_cmd(f"findmnt -no SOURCE -T {shlex.quote(target)} 2>/dev/null", timeout=5)
        except Exception:
            continue
        if d["returncode"] != 0:
            continue
        dev = (d["stdout"] or "").strip().splitlines()
        dev = dev[0].strip() if dev else ""
        dev = re.sub(r"\[.*\]$", "", dev).strip()
        if dev.startswith("/dev/"):
            return dev
    return ""


async def _snapper_mount_top(device: str, readonly: bool = False) -> tuple[str, bool]:
    """btrfs の top-level (subvolid=5) を一時マウントする。戻り値は (マウント点, 自前マウントか)。

    既に subvolid=5 でマウントされている場所があればそれを再利用する
    (既存の _snapper_assistant_restore と同じ方針)。
    """
    if not device:
        return "", False
    uuid = ""
    u = await run_cmd(f"findmnt -no UUID -T {shlex.quote(device)} 2>/dev/null", timeout=5)
    if u["returncode"] != 0:
        # デバイス直指定で UUID が取れない場合は /home 等の既存マウントから UUID を求める
        u = await run_cmd("findmnt -no UUID -T /home 2>/dev/null", timeout=5)
    if u["returncode"] == 0 and (u["stdout"] or "").strip():
        uuid = u["stdout"].strip().splitlines()[0].strip()
    if uuid:
        for opts_cmd in ("findmnt -rn -t btrfs -o UUID,TARGET,OPTIONS 2>/dev/null",
                         "findmnt -rn -O subvolid=5 -o UUID,TARGET 2>/dev/null"):
            fm = await run_cmd(opts_cmd, timeout=5)
            if fm["returncode"] != 0:
                continue
            for line in fm["stdout"].splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) >= 2 and parts[0] == uuid:
                    cand = parts[1].strip()
                    if len(parts) == 2 or "subvolid=5" in parts[2]:
                        return cand, False
    try:
        tmp_dir = tempfile.mkdtemp(prefix="cachyui-btrfs-top-")
    except Exception:
        return "", False
    opts = "subvolid=5,ro" if readonly else "subvolid=5"
    m = await run_cmd(_sudo(f"mount -t btrfs -o {opts} {shlex.quote(device)} {shlex.quote(tmp_dir)}"), timeout=30)
    if m["returncode"] != 0:
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass
        return "", False
    return tmp_dir, True


async def _snapper_umount_top(mountpoint: str, owned: bool) -> None:
    """_snapper_mount_top で自前マウントした場合のみアンマウントする。"""
    if owned and mountpoint:
        await run_cmd(_sudo(f"umount {shlex.quote(mountpoint)}"), timeout=30)
        try:
            os.rmdir(mountpoint)
        except OSError:
            pass


def _snapper_top_target_name(subvolume: str) -> str:
    """snapper の SUBVOLUME (例: /) に対応する top-level 直下の名前 (例: @) を求める。

    /etc/fstab の `subvol=` 指定を優先する (CachyOS 既定: / は subvol=/@)。
    """
    mp = (subvolume or "/").rstrip("/") or "/"
    try:
        with open("/etc/fstab", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                cols = line.split()
                if len(cols) < 4:
                    continue
                if os.path.normpath(cols[1]) != mp:
                    continue
                m = re.search(r"subvol=([^, \t]+)", cols[3])
                if m:
                    return m.group(1).strip().lstrip("/")
    except OSError:
        pass
    return "@" if mp == "/" else mp.lstrip("/")


def _parse_snapshot_info_xml(text: str) -> dict | None:
    """snapper の info.xml 1件を一覧行 dict に変換する。失敗時は None。"""
    import xml.etree.ElementTree as _et
    try:
        root = _et.fromstring(text)
    except Exception:
        return None

    def _child(name: str) -> str:
        for tag in (name, name.replace("_", "-"), name.replace("-", "_")):
            el = root.find(tag)
            if el is not None and el.text:
                return el.text.strip()
        # 大文字小文字を無視して探索
        lname = name.lower().replace("_", "").replace("-", "")
        for el in root.iter():
            tag = (el.tag or "").split("}")[-1].lower().replace("_", "").replace("-", "")
            if tag == lname and el.text:
                return el.text.strip()
        return ""

    num = _child("num") or _child("number")
    if not num.isdigit():
        return None
    return {
        "number": int(num),
        "type": _child("type"),
        "pre": _child("pre_num") or _child("pre"),
        "date": _child("date"),
        "user": "",
        "cleanup": _child("cleanup") or _child("cleanup_algorithm"),
        "description": _child("description"),
        "userdata": _child("userdata"),
    }


async def _snapper_list_from_info_xml(cfg: str, subvolume: str = "") -> list[dict]:
    """`/.snapshots/*/info.xml` を直読みして一覧を組み立てる (snapper CLI 不能時の代替手段)。"""
    candidates: list[str] = []
    for d in ("/.snapshots", "/@/.snapshots"):
        if d not in candidates:
            candidates.append(d)
    if subvolume and subvolume.startswith("/"):
        d = os.path.join(subvolume.rstrip("/") or "/", ".snapshots")
        if d not in candidates:
            candidates.append(d)
    snapshots: list[dict] = []
    for snapdir in candidates:
        try:
            entries = os.listdir(snapdir)
        except OSError:
            # 権限不足時は sudo で代替
            r = await run_cmd(_sudo(f"ls -1 {shlex.quote(snapdir)} 2>/dev/null"), timeout=10)
            if r["returncode"] != 0:
                continue
            entries = [l.strip() for l in (r["stdout"] or "").splitlines() if l.strip()]
        for name in entries:
            if not name.isdigit():
                continue
            info_path = os.path.join(snapdir, name, "info.xml")
            text = ""
            try:
                with open(info_path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                rc = await run_cmd(_sudo(f"cat {shlex.quote(info_path)} 2>/dev/null"), timeout=10)
                if rc["returncode"] == 0 and rc["stdout"].strip():
                    text = rc["stdout"]
                else:
                    continue
            row = _parse_snapshot_info_xml(text)
            if row is not None and all(s["number"] != row["number"] for s in snapshots):
                snapshots.append(row)
        if snapshots:
            break
    if not snapshots:
        # スナップショット起動中は /.snapshots が空スタブの場合があるため、
        # top-level 直下の <target>/.snapshots から直接読む (例: @/.snapshots)。
        snapshots = await _snapper_list_from_top_level(subvolume)
    snapshots.sort(key=lambda s: s["number"], reverse=True)
    return snapshots


async def _snapper_list_from_top_level(subvolume: str = "") -> list[dict]:
    """top-level マウント経由で `TARGET/.snapshots/*/info.xml` を読む (読取専用)。

    Limine スナップショット起動中は / が overlayfs かつ /.snapshots が空のため、
    snapper CLI も直接読みも失敗する。/home 等からデバイスを特定し top-level を
    ro マウントして一覧を組み立てる。
    """
    target = _snapper_top_target_name(subvolume or "/")
    device = await _snapper_btrfs_device()
    if not device:
        return []
    top, owned = await _snapper_mount_top(device, readonly=True)
    if not top:
        return []
    try:
        snapdir = os.path.join(top, target, ".snapshots")
        try:
            entries = os.listdir(snapdir)
        except OSError:
            return []
        snapshots: list[dict] = []
        for name in entries:
            if not name.isdigit():
                continue
            info_path = os.path.join(snapdir, name, "info.xml")
            try:
                with open(info_path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                continue
            row = _parse_snapshot_info_xml(text)
            if row is not None and all(s["number"] != row["number"] for s in snapshots):
                snapshots.append(row)
        snapshots.sort(key=lambda s: s["number"], reverse=True)
        return snapshots
    finally:
        await _snapper_umount_top(top, owned)


async def _snapper_list_configs() -> list[dict]:
    """snapper list-configs をパースして設定一覧を返す。"""
    r = await run_cmd(_sudo("snapper --csvout list-configs 2>/dev/null"), timeout=10)
    configs: list[dict] = []
    if r["returncode"] == 0 and r["stdout"].strip():
        import csv as _csv
        import io as _io
        try:
            rows = list(_csv.reader(_io.StringIO(r["stdout"])))
            if rows:
                header = [c.strip().lower() for c in rows[0]]
                i_cfg = next((i for i, h in enumerate(header) if h == "config"), 0)
                i_sub = next((i for i, h in enumerate(header) if h == "subvolume"), 1)
                for row in rows[1:]:
                    if len(row) > i_cfg and row[i_cfg].strip():
                        configs.append({
                            "config": row[i_cfg].strip(),
                            "subvolume": row[i_sub].strip() if len(row) > i_sub else "",
                        })
                return configs
        except Exception:
            pass
    # フォールバック: 表形式
    r2 = await run_cmd(_sudo("snapper list-configs 2>/dev/null"), timeout=10)
    for line in r2["stdout"].splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        cols = [c.strip() for c in line.split("|")]
        if cols[0].lower() == "config" or set(line) <= set("-+| "):
            continue
        if SNAPPER_CONFIG_RE.fullmatch(cols[0] or ""):
            configs.append({"config": cols[0], "subvolume": cols[1] if len(cols) > 1 else ""})
    return configs


@app.get("/api/snapper/status")
async def snapper_status():
    """snapper の導入状態と設定一覧を返す。"""
    which = await run_cmd("which snapper", timeout=5)
    installed = which["returncode"] == 0
    configs = await _snapper_list_configs() if installed else []
    # cachyos-recovery の導入状態 (Snapper 画面の「導入済み」バッジ表示に使う)
    recovery = await run_cmd("pacman -Qi cachyos-recovery 2>/dev/null", timeout=5)
    recovery_installed = recovery["returncode"] == 0
    return {"installed": installed, "configs": configs, "recovery_installed": recovery_installed}


@app.get("/api/snapper/snapshots")
async def snapper_snapshots(config: str = "root"):
    """指定設定のスナップショット一覧を返す。

    Limine メニューからスナップショット起動中は / が overlayfs になるため
    snapper CLI が `query default id failed` で失敗する。その場合は
    `/.snapshots/*/info.xml` 直読みにフォールバックして一覧は表示する。
    """
    cfg = _validate_snapper_config(config)
    which = await run_cmd("which snapper", timeout=5)
    if which["returncode"] != 0:
        raise HTTPException(status_code=500, detail="snapper がインストールされていません (sudo pacman -S snapper)")
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} --csvout list 2>&1"), timeout=15)
    snapshots = _parse_snapper_list_csv(r["stdout"]) if r["stdout"] else None
    raw_output = r["stdout"] or ""
    if snapshots is None:
        r2 = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} list 2>&1"), timeout=15)
        raw_output = ((r2.get("stdout") or "") + "\n" + (r2.get("stderr") or ""))
        if r2["returncode"] != 0:
            snapshots = None
        else:
            snapshots = _parse_snapper_list_plain(r2["stdout"])
    if snapshots is not None:
        # snapper CLI がエラーメッセージを混ぜて空リストを返した場合も btrfs エラー扱いにする
        if not snapshots and _snapper_is_btrfs_error(raw_output):
            snapshots = None
        else:
            snapshots.sort(key=lambda s: s["number"], reverse=True)
            return {"config": cfg, "snapshots": snapshots, "count": len(snapshots),
                    "snapshot_boot": False, "fallback": False,
                    "boot_snapshot": None}
    # フォールバック: スナップショット起動中 (overlay) の可能性を確認する
    boot = await _snapper_boot_state()
    boot_id = _snapper_boot_snapshot_id()
    subvolume = ""
    try:
        subvolume = await _snapper_get_subvolume(cfg)
    except Exception:
        pass
    fb = await _snapper_list_from_info_xml(cfg, subvolume)
    if fb:
        msg = ("スナップショット起動中 (Limine) のため snapper CLI は利用できませんが、"
               "スナップショット情報を直接読み取って表示しています。")
        if boot.get("fstype_root"):
            msg += f" (/: {boot['fstype_root']})"
        if boot_id is not None:
            msg += f" 現在 #{boot_id} で起動中です。"
        msg += " このまま「復元」で起動中のスナップショットをシステムに反映できます (GUIなしでも可)。"
        return {"config": cfg, "snapshots": fb, "count": len(fb),
                "snapshot_boot": True, "fallback": True, "warning": msg,
                "boot_snapshot": boot_id}
    if _snapper_is_btrfs_error(raw_output) or boot.get("snapshot_boot"):
        fstype = boot.get("fstype_root") or "btrfs 以外"
        raise HTTPException(
            status_code=500,
            detail=(f"スナップショット起動中のため snapper で一覧を取得できません (/: {fstype})。"
                    "Limine メニューからスナップショットを起動している間は / が overlayfs になり "
                    "snapper が動作しません。通常起動に戻るか、復元は limine-snapper-restore / "
                    "Btrfs Assistant で行ってください。"),
        )
    raise HTTPException(status_code=500, detail=(raw_output.strip() or "スナップショット一覧を取得できませんでした")[:500])


@app.post("/api/snapper/create")
async def snapper_create(req: Request):
    """スナップショットを作成する。"""
    data = await _get_json(req)
    cfg = _validate_snapper_config(data.get("config", "root"))
    description = (data.get("description") or "").strip() or f"cachy-UI manual {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    cleanup = (data.get("cleanup") or "").strip()
    if cleanup and cleanup not in SNAPPER_CLEANUP_VALUES:
        raise HTTPException(status_code=400, detail="invalid cleanup value")
    cmd = _sudo(f"snapper -c {shlex.quote(cfg)} create --description {shlex.quote(description)}")
    if cleanup:
        cmd += f" --cleanup {shlex.quote(cleanup)}"
    cmd += " --print-number"
    r = await run_cmd(cmd, timeout=60)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()
        return {"success": False, "message": f"スナップショットの作成に失敗しました: {err}"}
    num = r["stdout"].strip().splitlines()
    num = num[-1].strip() if num else ""
    return {"success": True, "message": f"スナップショット #{num} を作成しました ({description})" if num else "スナップショットを作成しました"}


@app.post("/api/snapper/delete")
async def snapper_delete(req: Request):
    """スナップショットを削除する。"""
    data = await _get_json(req)
    cfg = _validate_snapper_config(data.get("config", "root"))
    number = _validate_snapshot_number(data.get("number"))
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} delete {number}"), timeout=60)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()
        return {"success": False, "message": f"スナップショット #{number} の削除に失敗しました: {err}"}
    return {"success": True, "message": f"スナップショット #{number} を削除しました"}


@app.post("/api/snapper/delete-many")
async def snapper_delete_many(req: Request):
    """チェックされた複数スナップショットを一括削除する。"""
    data = await _get_json(req)
    cfg = _validate_snapper_config(data.get("config", "root"))
    raw = data.get("numbers")
    if not isinstance(raw, list) or not raw:
        raise HTTPException(status_code=400, detail="numbers are required")
    numbers: list[int] = []
    for n in raw:
        numbers.append(_validate_snapshot_number(n))
    # 重複除去・0番 (current) は削除不可のため除外
    numbers = sorted({n for n in numbers if n != 0})
    if not numbers:
        raise HTTPException(status_code=400, detail="no deletable snapshots")
    if len(numbers) > 100:
        raise HTTPException(status_code=400, detail="too many snapshots (max 100)")
    nums_str = " ".join(str(n) for n in numbers)
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} delete {nums_str}"), timeout=180)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()
        return {"success": False, "message": f"一括削除に失敗しました: {err}"}
    return {"success": True, "message": f"{len(numbers)} 件のスナップショットを削除しました (#{', #'.join(str(n) for n in numbers)})"}


def _parse_snapper_get_config(stdout: str) -> dict:
    """`snapper get-config` の出力を dict にパースする (CSV / 表形式の両対応)。"""
    values: dict[str, str] = {}
    lines = [l for l in (stdout or "").splitlines() if l.strip()]
    if not lines:
        return values
    # CSV 形式 (Key,Value ヘッダ) を優先
    try:
        import csv as _csv
        import io as _io
        rows = list(_csv.reader(_io.StringIO("\n".join(lines))))
        if rows:
            header = [c.strip().lower() for c in rows[0]]
            if "key" in header and "value" in header:
                i_k = header.index("key")
                i_v = header.index("value")
                for row in rows[1:]:
                    if len(row) > max(i_k, i_v) and row[i_k].strip():
                        values[row[i_k].strip()] = row[i_v].strip() if len(row) > i_v else ""
                return values
    except Exception:
        pass
    # 表形式フォールバック: Key | Value または Key: Value
    for line in lines:
        if "|" in line:
            cols = [c.strip() for c in line.split("|")]
            if len(cols) >= 2 and re.fullmatch(r"[A-Z_]+", cols[0] or ""):
                if cols[0].lower() == "key":
                    continue
                values[cols[0]] = cols[1]
        elif "," in line:
            cols = [c.strip() for c in line.split(",", 1)]
            if len(cols) == 2 and re.fullmatch(r"[A-Z_]+", cols[0] or ""):
                if cols[0].lower() == "key":
                    continue
                values[cols[0]] = cols[1]
    return values


@app.get("/api/snapper/config/detail")
async def snapper_config_detail(config: str = "root"):
    """指定設定の get-config 値・SUBVOLUME を返す (保持数モーダル用)。"""
    cfg = _validate_snapper_config(config)
    which = await run_cmd("which snapper", timeout=5)
    if which["returncode"] != 0:
        raise HTTPException(status_code=500, detail="snapper がインストールされていません (sudo pacman -S snapper)")
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} --csvout get-config 2>&1"), timeout=10)
    values = _parse_snapper_get_config(r["stdout"]) if r["stdout"] else {}
    if not values:
        r2 = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} get-config 2>&1"), timeout=10)
        if r2["returncode"] != 0 and not r2["stdout"].strip():
            raise HTTPException(status_code=500, detail=(r2["stderr"] or r2["stdout"]).strip() or "設定を取得できませんでした")
        values = _parse_snapper_get_config(r2["stdout"])
    subvolume = values.get("SUBVOLUME") or await _snapper_get_subvolume(cfg)
    return {"config": cfg, "subvolume": subvolume, "values": values}


SNAPPER_SETTABLE_RE = re.compile(r"^[A-Z_]+$")
# set-config で変更を許可するキー (number / timeline 系を中心に一般的なキーを許可)
SNAPPER_SETTABLE_KEYS = {
    "ALLOW_USERS", "ALLOW_GROUPS", "SYNC_ACL",
    "NUMBER_MIN_AGE", "NUMBER_LIMIT", "NUMBER_LIMIT_IMPORTANT",
    "TIMELINE_MIN_AGE", "TIMELINE_LIMIT_HOURLY", "TIMELINE_LIMIT_DAILY",
    "TIMELINE_LIMIT_WEEKLY", "TIMELINE_LIMIT_MONTHLY", "TIMELINE_LIMIT_YEARLY",
    "TIMELINE_CREATE", "TIMELINE_CLEANUP", "NUMBER_CLEANUP",
    "EMPTY_PRE_POST_CLEANUP", "EMPTY_PRE_POST_MIN_AGE",
    "BACKGROUND_COMPARISON",
}


@app.post("/api/snapper/config/set")
async def snapper_config_set(req: Request):
    """保持数 (number/timeline 系) などの設定値を変更する。"""
    data = await _get_json(req)
    cfg = _validate_snapper_config(data.get("config", "root"))
    values = data.get("values")
    if not isinstance(values, dict) or not values:
        raise HTTPException(status_code=400, detail="values are required")
    pairs: list[str] = []
    for k, v in values.items():
        key = (k or "").strip()
        if not SNAPPER_SETTABLE_RE.fullmatch(key) or key not in SNAPPER_SETTABLE_KEYS:
            raise HTTPException(status_code=400, detail=f"invalid key: {key}")
        val = str(v).strip()
        if "\n" in val or "\r" in val or "\x00" in val:
            raise HTTPException(status_code=400, detail=f"invalid value for {key}")
        if len(val) > 500:
            raise HTTPException(status_code=400, detail=f"value too long for {key}")
        pairs.append(f"{key}={val}")
    if not pairs:
        raise HTTPException(status_code=400, detail="no valid values")
    cmd = _sudo(f"snapper -c {shlex.quote(cfg)} set-config {' '.join(shlex.quote(p) for p in pairs)}")
    r = await run_cmd(cmd, timeout=30)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()
        return {"success": False, "message": f"設定の更新に失敗しました: {err}"}
    return {"success": True, "message": f"{cfg} の設定を更新しました ({', '.join(pairs)})"}


@app.get("/api/snapper/subvolumes")
async def snapper_subvolumes(config: str = "root"):
    """設定されているサブボリューム一覧を返す (サブボリュームモーダル用)。"""
    cfg = _validate_snapper_config(config)
    which = await run_cmd("which snapper", timeout=5)
    if which["returncode"] != 0:
        raise HTTPException(status_code=500, detail="snapper がインストールされていません (sudo pacman -S snapper)")
    configs = await _snapper_list_configs()
    subvolume = await _snapper_get_subvolume(cfg)
    # btrfs サブボリューム一覧 (対象サブボリューム配下・最大200件)
    btrfs_list: list[str] = []
    btrfs_error = ""
    target = subvolume if subvolume.startswith("/") else "/"
    # 存在確認してから list する
    chk = await run_cmd(_sudo(f"test -d {shlex.quote(target)}"), timeout=5)
    list_target = target if chk["returncode"] == 0 else "/"
    r = await run_cmd(_sudo(f"btrfs subvolume list {shlex.quote(list_target)} 2>&1"), timeout=30)
    if r["returncode"] == 0:
        for line in (r["stdout"] or "").splitlines():
            line = line.strip()
            if line:
                btrfs_list.append(line)
        btrfs_list = btrfs_list[:200]
    else:
        btrfs_error = (r["stderr"] or r["stdout"]).strip()[:300]
    return {
        "config": cfg,
        "subvolume": subvolume,
        "configs": configs,
        "list_target": list_target,
        "btrfs_subvolumes": btrfs_list,
        "btrfs_count": len(btrfs_list),
        "btrfs_error": btrfs_error,
    }


@app.post("/api/snapper/restore")
async def snapper_restore(req: Request):
    """スナップショットから復元する (Btrfs Assistant 方式が主、失敗時は snapper rollback にフォールバック)。"""
    data = await _get_json(req)
    cfg = _validate_snapper_config(data.get("config", "root"))
    number = _validate_snapshot_number(data.get("number"))
    # スナップショット起動中 (overlay・GUIなし含む) は専用の置換復元で対応する
    try:
        boot = await _snapper_boot_state()
    except Exception:
        boot = {}
    if boot.get("snapshot_boot"):
        return await _snapper_snapshot_boot_restore(cfg, number)
    # Btrfs Assistant と同じ動作: top-level にマウントして rename + btrfs snapshot で置換する。
    # snapper rollback は ambit/既定サブボリューム未設定等で失敗する (`--ambit` エラー) ため先にこちらを試す。
    manual = await _snapper_assistant_restore(cfg, number)
    if manual is not None:
        if not manual.get("success"):
            msg = manual.get("message", "")
            if _snapper_is_btrfs_error(msg):
                return {"success": False,
                        "message": (f"スナップショット #{number} への復元に失敗しました: "
                                    "スナップショット起動中の可能性があります。通常起動に戻るか、"
                                    "limine-snapper-restore / Btrfs Assistant で復元してください。")}
        return manual
    # 手動復元の前提が揃わない場合は従来の snapper rollback を試す
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} rollback {number}"), timeout=180)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()
        if _snapper_is_btrfs_error(err):
            return {"success": False,
                    "message": (f"スナップショット #{number} への復元に失敗しました: "
                                "スナップショット起動中の可能性があります。通常起動に戻るか、"
                                "limine-snapper-restore / Btrfs Assistant で復元してください。")}
        return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: {err}"}
    out = (r["stdout"] or "").strip()
    msg = f"スナップショット #{number} に復元しました。変更を反映するには再起動してください。"
    if out:
        msg += f"\n{out}"
    return {"success": True, "message": msg}


LIMINE_RESTORE_LOCKFILE = "/run/lock/limine-snapper-restore.lock"
LIMINE_SYNC_BIN_CANDIDATES = (
    "/usr/lib/limine/limine-snapper-sync",
    "/usr/sbin/limine-snapper-sync",
    "/usr/bin/limine-snapper-sync",
)


def _snapper_restore_method() -> str:
    """limine-snapper-sync の RESTORE_METHOD を読む (既定は replace)。"""
    method = ""
    for path in ("/etc/default/limine", "/etc/limine-snapper-sync.conf",
                 "/tmp/limine-snapper-sync.conf"):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    m = re.match(r"RESTORE_METHOD\s*=\s*(.+?)\s*$", s)
                    if m:
                        method = m.group(1).strip().strip("\"'").lower()
        except OSError:
            continue
    return method or "replace"


def _snapper_sync_bin() -> str:
    """カーネル復元に使う limine-snapper-sync 実体 (Java バイナリ) を探す。"""
    for p in LIMINE_SYNC_BIN_CANDIDATES:
        try:
            if os.path.isfile(p) and os.access(p, os.X_OK):
                # ラッパースクリプトではなく実体 (ELF) を優先する。
                # ラッパー経由だと最後に再起動プロンプトが出て Web 経由では扱えないため。
                with open(p, "rb") as f:
                    if f.read(4) == b"\x7fELF":
                        return p
        except OSError:
            continue
    for p in LIMINE_SYNC_BIN_CANDIDATES:
        try:
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
        except OSError:
            continue
    return ""


async def _snapper_limine_snapshot_ids() -> set[int] | None:
    """Limine ブートメニューにあるスナップショット ID 一覧。取得不能時は None。"""
    r = await run_cmd(_sudo("limine-snapper-list 2>/dev/null"), timeout=30)
    if r["returncode"] != 0:
        return None
    ids: set[int] = set()
    for line in (r["stdout"] or "").splitlines():
        s = line.strip()
        if not s or set(s) <= set("-+| "):
            continue
        first = re.split(r"[| \t]+", s)[0].strip()
        if first.isdigit():
            # ヘッダ行 ("ID") は isdigit() で除外される
            ids.add(int(first))
    return ids


async def _snapper_snapshot_boot_restore(cfg: str, number: int) -> dict:
    """スナップショット起動中 (overlay) からの復元 (GUIなし・ヘッドレス対応)。

    limine-snapper-restore の replace 方式と同等: top-level にマウントして
    現行 @ を退避し、指定スナップショットから新しい @ を作り、子サブボリューム
    (.snapshots 等) を移行した後、対応カーネルを ESP に戻す。
    自動リブートはしない (呼び出し側が再起動する)。
    """
    if number == 0:
        return {"success": False,
                "message": "スナップショット #0 (現在のシステム) への復元はできません。復元したい番号を指定してください。"}
    boot_id = _snapper_boot_snapshot_id()
    subvol_abs = await _snapper_get_subvolume(cfg) or "/"
    target = _snapper_top_target_name(subvol_abs)

    method = _snapper_restore_method()
    if method not in ("replace",):
        return {"success": False,
                "message": (f"スナップショット #{number} への復元に失敗しました: "
                            f"RESTORE_METHOD={method} には未対応です (cachy-UI は replace 方式のみ対応)。"
                            "端末で limine-snapper-restore を利用してください。")}
    if os.path.exists(LIMINE_RESTORE_LOCKFILE):
        return {"success": False,
                "message": (f"スナップショット #{number} への復元に失敗しました: "
                            "他の復元処理が実行中です。完了を待ってから再試行してください。")}
    sync_bin = _snapper_sync_bin()
    if not sync_bin:
        return {"success": False,
                "message": (f"スナップショット #{number} への復元に失敗しました: "
                            "limine-snapper-sync が見つかりません。端末で limine-snapper-restore を利用してください。")}
    device = await _snapper_btrfs_device([subvol_abs, "/.snapshots"])
    if not device:
        return {"success": False,
                "message": f"スナップショット #{number} への復元に失敗しました: btrfs デバイスを特定できません。"}
    top, owned = await _snapper_mount_top(device, readonly=False)
    if not top:
        return {"success": False,
                "message": f"スナップショット #{number} への復元に失敗しました: btrfs の top-level をマウントできません。"}

    async def _cleanup():
        await _snapper_umount_top(top, owned)

    try:
        tgt_top = os.path.join(top, target)
        t = await run_cmd(_sudo(f"test -d {shlex.quote(tgt_top)}"), timeout=5)
        if t["returncode"] != 0:
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: {target} が見つかりません。"}
        snap_rel = f"{target}/.snapshots/{number}/snapshot"
        snap_src = os.path.join(top, snap_rel)
        sv = await run_cmd(_sudo(f"btrfs subvolume show {shlex.quote(snap_src)} 2>/dev/null"), timeout=10)
        if sv["returncode"] != 0:
            await _cleanup()
            return {"success": False,
                    "message": (f"スナップショット #{number} への復元に失敗しました: "
                                f"{snap_rel} が見つかりません。番号を確認してください。")}
        target_id = await _btrfs_rootid(tgt_top)
        if not target_id:
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: {target} の情報を取得できません。"}
        if target_id == 5:
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: パーティション直下には復元できません。"}

        lst = await run_cmd(_sudo(f"btrfs subvolume list -p {shlex.quote(top)} 2>/dev/null"), timeout=30)
        if lst["returncode"] != 0:
            lst = await run_cmd(_sudo(f"btrfs subvolume list {shlex.quote(top)} 2>/dev/null"), timeout=30)
        if lst["returncode"] != 0:
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: サブボリューム一覧を取得できません。"}
        id_to_path, id_to_parent = _parse_btrfs_subvolume_list(lst["stdout"])
        children = [p for sid, p in id_to_path.items() if id_to_parent.get(sid) == target_id]

        # バックアップ名は衝突しないものにする
        stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        backup_name = f"{target}_backup_{stamp}"
        for _ in range(5):
            ex = await run_cmd(_sudo(f"test -e {shlex.quote(os.path.join(top, backup_name))}"), timeout=5)
            if ex["returncode"] != 0:
                break
            backup_name += "_r"
        src_top = os.path.join(top, target)
        dst_top = os.path.join(top, backup_name)
        parent_dir = os.path.dirname(dst_top)
        await run_cmd(_sudo(f"mkdir -p {shlex.quote(parent_dir)}"), timeout=10)

        mv1 = await run_cmd(_sudo(f"mv -T {shlex.quote(src_top)} {shlex.quote(dst_top)}"), timeout=120)
        if mv1["returncode"] != 0:
            err = ((mv1["stderr"] or "") + (mv1["stdout"] or "")).strip()
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: 現行ボリュームの退避に失敗しました: {err}"}

        source_id_path = id_to_path.get(await _btrfs_rootid(snap_src) or -1, snap_rel)
        if source_id_path == target or source_id_path.startswith(target.rstrip("/") + "/"):
            new_source = backup_name + source_id_path[len(target):]
        else:
            new_source = source_id_path
        snap_src_now = os.path.join(top, new_source)
        snap_dst = os.path.join(top, target)
        sn = await run_cmd(_sudo(f"btrfs subvolume snapshot {shlex.quote(snap_src_now)} {shlex.quote(snap_dst)}"), timeout=180)
        if sn["returncode"] != 0:
            err = ((sn["stderr"] or "") + (sn["stdout"] or "")).strip()
            await run_cmd(_sudo(f"mv -T {shlex.quote(dst_top)} {shlex.quote(src_top)}"), timeout=120)
            await _cleanup()
            return {"success": False,
                    "message": f"スナップショット #{number} への復元に失敗しました: スナップショットのコピーに失敗しました: {err}"}

        # 子サブボリュームを新ボリュームへ移行 (.snapshots 等)
        child_warnings: list[str] = []
        prefix = target.rstrip("/") + "/"
        for child in children:
            if not child.startswith(prefix):
                continue
            rel = child[len(prefix):]
            old_path = os.path.join(top, backup_name, rel)
            new_path = os.path.join(top, child)
            ex = await run_cmd(_sudo(f"test -e {shlex.quote(old_path)}"), timeout=5)
            if ex["returncode"] != 0:
                continue
            is_sub = await run_cmd(_sudo(f"btrfs subvolume show {shlex.quote(new_path)} 2>/dev/null"), timeout=10)
            if is_sub["returncode"] == 0:
                await run_cmd(_sudo(f"btrfs subvolume delete {shlex.quote(new_path)}"), timeout=60)
            else:
                await run_cmd(_sudo(f"rmdir {shlex.quote(new_path)} 2>/dev/null"), timeout=10)
            mv = await run_cmd(_sudo(f"mv -T {shlex.quote(old_path)} {shlex.quote(new_path)}"), timeout=120)
            if mv["returncode"] != 0:
                err = ((mv["stderr"] or "") + (mv["stdout"] or "")).strip()
                child_warnings.append(f"{rel}: {err}")

        fstab_warn = ""
        fb = await run_cmd("grep -E 'subvolid=' /etc/fstab 2>/dev/null", timeout=5)
        if fb["returncode"] == 0 and (fb["stdout"] or "").strip():
            fstab_warn = "\n注意: /etc/fstab で subvolid 指定のマウントが検出されました。subvol=@ 等のパス指定に切替えていないと次回起動時に復元が反映されない場合があります。"

        # カーネル復元: 事前に Limine 一覧にあることを確認してから実体バイナリを呼ぶ。
        # ラッパー (limine-snapper-restore) は最後に再起動プロンプトを出すため、
        # Web 経由では実体バイナリを直接呼び、自動リブートはしない。
        kernel_warn = ""
        lim_ids = await _snapper_limine_snapshot_ids()
        if lim_ids is not None and number not in lim_ids:
            kernel_warn = (f"\n警告: スナップショット #{number} に対応するカーネルが Limine ブートメニューにないため、"
                           "カーネルは復元していません。起動後にカーネル不一致で起動できない場合は Live USB から "
                           "cachy-chroot + limine-update (またはカーネル再インストール) を行ってください。")
        else:
            kr = await run_cmd(
                _sudo(f"{shlex.quote(sync_bin)} --restore-kernels {number}"),
                timeout=300, stdin_data="n\n",
            )
            kr_out = ((kr.get("stdout") or "") + "\n" + (kr.get("stderr") or "")).strip()
            if kr["returncode"] != 0:
                tail = kr_out[-1500:] if kr_out else "詳細不明"
                kernel_warn = (f"\n警告: カーネルの復元に失敗しました。起動後に問題が出る場合は端末で "
                               f"`sudo limine-snapper-restore --kernels {number}` を実行してください。\n{tail}")

        await _cleanup()
        msg = (f"スナップショット #{number} を復元しました (Limine replace 方式・カーネル復元付き)。\n"
               f"元のボリュームは {backup_name} として保存されています。\n"
               f"必ず再起動してください (自動では再起動しません)。{fstab_warn}")
        if boot_id is not None and boot_id != number:
            msg += f"\n注意: 現在は #{boot_id} で起動中ですが、#{number} の内容で復元しました。"
        if child_warnings:
            msg += "\n警告: 一部のネストされたサブボリュームの移行に失敗しました (手動で移行してください):\n" + "\n".join(child_warnings)
        if kernel_warn:
            msg += kernel_warn
        return {"success": True, "message": msg}
    except Exception as e:
        try:
            await _cleanup()
        except Exception:
            pass
        return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: {e}"}


def _parse_btrfs_subvolume_list(stdout: str) -> tuple[dict[int, str], dict[int, int]]:
    """`btrfs subvolume list [-p]` の出力をパースする。戻り値は (id->path, id->parent)。"""
    id_to_path: dict[int, str] = {}
    id_to_parent: dict[int, int] = {}
    for line in (stdout or "").splitlines():
        m = re.match(r"^ID\s+(\d+).*?parent\s+(\d+).*?path\s+(.+?)\s*$", line.strip())
        if not m:
            # -p 無し等の旧形式フォールバック: ID ... path ...
            m2 = re.match(r"^ID\s+(\d+).*?path\s+(.+?)\s*$", line.strip())
            if not m2:
                continue
            try:
                id_to_path[int(m2.group(1))] = m2.group(2).strip()
            except ValueError:
                continue
            continue
        try:
            sid, parent, path = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        except ValueError:
            continue
        id_to_path[sid] = path
        id_to_parent[sid] = parent
    return id_to_path, id_to_parent


def _is_snapper_snapshot_path(path: str) -> bool:
    """Btrfs Assistant の isSnapper と同等: `.../<数字>/snapshot` で終わるか。"""
    return re.search(r"/[0-9]+/snapshot$", path or "") is not None


def _snapper_snapshot_prefix(path: str) -> str | None:
    """`@/.snapshots/45/snapshot` -> `@/.snapshots`。`.snapshots` 直下の場合は `.snapshots`。"""
    m = re.match(r"^(.*)/[0-9]+/snapshot$", path or "")
    if m:
        return m.group(1)
    if path == ".snapshots":
        return ""
    return None


async def _btrfs_rootid(path: str) -> int | None:
    """サブボリュームの ID を返す。`btrfs inspect-internal rootid` が無ければ `subvolume show` で代用。"""
    r = await run_cmd(_sudo(f"btrfs inspect-internal rootid {shlex.quote(path)} 2>/dev/null"), timeout=10)
    if r["returncode"] == 0:
        m = re.search(r"(\d+)", r["stdout"] or "")
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    r2 = await run_cmd(_sudo(f"btrfs subvolume show {shlex.quote(path)} 2>/dev/null"), timeout=10)
    if r2["returncode"] == 0:
        for key in ("Subvolume ID:", "subvol id:", "ID:"):
            m = re.search(rf"{re.escape(key)}\s*(\d+)", r2["stdout"] or "")
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
    return None


async def _snapper_get_subvolume(cfg: str) -> str:
    """snapper 設定の SUBVOLUME を返す (既定は /)。"""
    r = await run_cmd(_sudo(f"snapper -c {shlex.quote(cfg)} get-config 2>/dev/null"), timeout=10)
    for line in (r["stdout"] or "").splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 2 and cols[0] == "SUBVOLUME" and cols[1]:
            return cols[1]
    # list-configs から補完
    for c in await _snapper_list_configs():
        if c.get("config") == cfg and c.get("subvolume"):
            return c["subvolume"]
    return "/"


async def _snapper_assistant_restore(cfg: str, number: int) -> dict | None:
    """Btrfs Assistant の restoreSubvol と同じ手順で復元する。

    成功・失敗確定時は結果 dict を返し、前提が揃わず snapper rollback に
    譲るべき場合のみ None を返す。
    """
    subvol_abs = await _snapper_get_subvolume(cfg) or "/"
    # スナップショット実体の候補 (標準レイアウト: <SUBVOLUME>/.snapshots/<N>/snapshot)
    candidates = [os.path.join(subvol_abs, ".snapshots", str(number), "snapshot")]
    if subvol_abs != "/":
        candidates.append(f"/.snapshots/{number}/snapshot")
    snap_abs = None
    for c in candidates:
        t = await run_cmd(_sudo(f"test -d {shlex.quote(c)}"), timeout=5)
        if t["returncode"] == 0:
            snap_abs = c
            break
    if snap_abs is None:
        return None
    sv = await run_cmd(_sudo(f"btrfs subvolume show {shlex.quote(snap_abs)} 2>/dev/null"), timeout=10)
    if sv["returncode"] != 0:
        return None

    # ファイルシステム UUID とデバイスを特定
    uuid = ""
    for target in (subvol_abs, snap_abs, "/"):
        u = await run_cmd(f"findmnt -no UUID -T {shlex.quote(target)} 2>/dev/null", timeout=5)
        if u["returncode"] == 0 and u["stdout"].strip():
            uuid = u["stdout"].strip().splitlines()[0].strip()
            break
    if not uuid:
        return None
    device = ""
    for target in (subvol_abs, snap_abs, "/"):
        d = await run_cmd(f"findmnt -no SOURCE -T {shlex.quote(target)} 2>/dev/null", timeout=5)
        if d["returncode"] == 0 and d["stdout"].strip():
            device = d["stdout"].strip().splitlines()[0].strip()
            break
    if not device:
        return None
    device = re.sub(r"\[.*\]$", "", device).strip()
    if not device:
        return None

    # top-level (subvolid=5) のマウント点を探す。無ければ一時マウントする。
    # 注意: / 等の通常マウント点 (@) を top-level と誤認するとパス計算が崩れるため、
    # subvolid=5 でマウントされている場合のみ再利用する。
    tmp_root = ""
    mounted_by_us = False
    tmp_dir = ""
    fm = await run_cmd("findmnt -rn -t btrfs -o UUID,TARGET,OPTIONS 2>/dev/null", timeout=5)
    if fm["returncode"] == 0:
        for line in fm["stdout"].splitlines():
            line = line.strip()
            if not line:
                continue
            # UUID に空白は含まれないため先頭2カラムで判定し、残りをオプションとみなす
            parts = line.split(None, 2)
            if len(parts) >= 2 and parts[0] == uuid:
                cand, opts = parts[1], (parts[2] if len(parts) > 2 else "")
                if "subvolid=5" in opts:
                    tmp_root = cand
                    break
    if not tmp_root:
        fm5 = await run_cmd("findmnt -rn -O subvolid=5 -o UUID,TARGET 2>/dev/null", timeout=5)
        if fm5["returncode"] == 0:
            for line in fm5["stdout"].splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[0] == uuid:
                    tmp_root = parts[1].strip()
                    break
    if not tmp_root:
        try:
            tmp_dir = tempfile.mkdtemp(prefix="cachyui-btrfs-root-")
        except Exception as e:
            return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: 一時ディレクトリを作成できません: {e}"}
        m = await run_cmd(_sudo(f"mount -t btrfs -o subvolid=5 {shlex.quote(device)} {shlex.quote(tmp_dir)}"), timeout=30)
        if m["returncode"] != 0:
            err = ((m["stderr"] or "") + (m["stdout"] or "")).strip()
            try:
                os.rmdir(tmp_dir)
            except OSError:
                pass
            # マウントできなければ snapper rollback に譲らずエラーにする (ambit エラーの代替手段がないため)
            return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: btrfs の top-level をマウントできません: {err}"}
        tmp_root = tmp_dir
        mounted_by_us = True

    async def _cleanup():
        if mounted_by_us and tmp_root:
            await run_cmd(_sudo(f"umount {shlex.quote(tmp_root)}"), timeout=30)
            try:
                os.rmdir(tmp_root)
            except OSError:
                pass

    try:
        target_id = await _btrfs_rootid(subvol_abs)
        source_id = await _btrfs_rootid(snap_abs)
        if not target_id or not source_id:
            await _cleanup()
            return None
        if target_id == 5:
            await _cleanup()
            return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: パーティション直下には復元できません"}

        lst = await run_cmd(_sudo(f"btrfs subvolume list -p {shlex.quote(tmp_root)} 2>/dev/null"), timeout=30)
        if lst["returncode"] != 0:
            lst = await run_cmd(_sudo(f"btrfs subvolume list {shlex.quote(tmp_root)} 2>/dev/null"), timeout=30)
        if lst["returncode"] != 0:
            await _cleanup()
            return None
        id_to_path, id_to_parent = _parse_btrfs_subvolume_list(lst["stdout"])
        target_name = id_to_path.get(target_id, "")
        source_name = id_to_path.get(source_id, "")
        if not target_name:
            # findmnt の subvol= オプションから補完 (例: rootflags=subvol=@)
            fo = await run_cmd(f"findmnt -no OPTIONS -T {shlex.quote(subvol_abs)} 2>/dev/null", timeout=5)
            m = re.search(r"subvol=([^, ]+)", fo["stdout"] or "")
            if m:
                target_name = m.group(1).strip().lstrip("/")
        if not target_name or not source_name:
            await _cleanup()
            return None
        if not _is_snapper_snapshot_path(source_name):
            await _cleanup()
            return None

        # 復元対象の子サブボリューム (Btrfs::children と同じく直接の子のみ)
        children = [p for sid, p in id_to_path.items() if id_to_parent.get(sid) == target_id]

        # バックアップ名 (Btrfs Assistant と同じ形式: <target>_backup_<UTC時刻>)
        stamp = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        backup_name = f"{target_name}_backup_{stamp}"
        src_top = os.path.join(tmp_root, target_name)
        dst_top = os.path.join(tmp_root, backup_name)
        # ネスト対策: 親ディレクトリが無ければ作成 (例: @home 等の直下配置)
        parent_dir = os.path.dirname(dst_top)
        await run_cmd(_sudo(f"mkdir -p {shlex.quote(parent_dir)}"), timeout=10)

        mv1 = await run_cmd(_sudo(f"mv -T {shlex.quote(src_top)} {shlex.quote(dst_top)}"), timeout=120)
        if mv1["returncode"] != 0:
            err = ((mv1["stderr"] or "") + (mv1["stdout"] or "")).strip()
            await _cleanup()
            return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: 現行ボリュームの退避に失敗しました: {err}"}

        # source が target 配下の場合は退避後のパスに読み替える
        if source_name == target_name or source_name.startswith(target_name.rstrip("/") + "/"):
            new_source = backup_name + source_name[len(target_name):]
        else:
            new_source = source_name
        snap_src = os.path.join(tmp_root, new_source)
        snap_dst = os.path.join(tmp_root, target_name)
        sn = await run_cmd(_sudo(f"btrfs subvolume snapshot {shlex.quote(snap_src)} {shlex.quote(snap_dst)}"), timeout=180)
        if sn["returncode"] != 0:
            err = ((sn["stderr"] or "") + (sn["stdout"] or "")).strip()
            # 元に戻す
            await run_cmd(_sudo(f"mv -T {shlex.quote(dst_top)} {shlex.quote(src_top)}"), timeout=120)
            await _cleanup()
            return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: スナップショットのコピーに失敗しました: {err}"}

        # 子サブボリュームを新ボリュームへ移行 (.snapshots 等)
        child_warnings: list[str] = []
        prefix = target_name.rstrip("/") + "/"
        for child in children:
            if not child.startswith(prefix):
                continue
            rel = child[len(prefix):]
            old_path = os.path.join(tmp_root, backup_name, rel)
            new_path = os.path.join(tmp_root, child)
            ex = await run_cmd(_sudo(f"test -e {shlex.quote(old_path)}"), timeout=5)
            if ex["returncode"] != 0:
                continue
            # 新側にある空スタブを除去 (サブボリュームなら delete、ただの空ディレクトリなら rmdir)
            is_sub = await run_cmd(_sudo(f"btrfs subvolume show {shlex.quote(new_path)} 2>/dev/null"), timeout=10)
            if is_sub["returncode"] == 0:
                await run_cmd(_sudo(f"btrfs subvolume delete {shlex.quote(new_path)}"), timeout=60)
            else:
                await run_cmd(_sudo(f"rmdir {shlex.quote(new_path)} 2>/dev/null"), timeout=10)
            mv = await run_cmd(_sudo(f"mv -T {shlex.quote(old_path)} {shlex.quote(new_path)}"), timeout=120)
            if mv["returncode"] != 0:
                err = ((mv["stderr"] or "") + (mv["stdout"] or "")).strip()
                child_warnings.append(f"{rel}: {err}")

        fstab_warn = ""
        fb = await run_cmd("grep -E 'subvolid=' /etc/fstab 2>/dev/null", timeout=5)
        if fb["returncode"] == 0 and (fb["stdout"] or "").strip():
            fstab_warn = "\n注意: /etc/fstab で subvolid 指定のマウントが検出されました。subvol=@ 等のパス指定に切替えていないと次回起動時に復元が反映されない場合があります。"

        await _cleanup()
        msg = (f"スナップショット #{number} を復元しました (Btrfs Assistant 方式)。\n"
               f"元のボリュームは {backup_name} として保存されています。\n"
               f"変更を反映するには直ちに再起動してください。{fstab_warn}")
        if child_warnings:
            msg += "\n警告: 一部のネストされたサブボリュームの移行に失敗しました (手動で移行してください):\n" + "\n".join(child_warnings)
        return {"success": True, "message": msg}
    except Exception as e:
        try:
            await _cleanup()
        except Exception:
            pass
        return {"success": False, "message": f"スナップショット #{number} への復元に失敗しました: {e}"}


# ============================================================
# 8.6 アプリ導入 (cachyos-scripts 方式)
# ============================================================
# 参考: https://github.com/hirogura/cachyos-scripts.git
#   3-soft.sh (日本語入力/mozc・Chrome/Edge・Thunderbird・LibreOffice・VLC)
#   4-desktopicon.sh (デスクトップショートカット)
# 日本語入力セットアップスクリプトはリポジトリ内に同梱 (外部取得なし)
MOZC_SETUP_SCRIPT = Path(__file__).parent / "scripts" / "cachyos-mozcjp.sh"

APP_INSTALL_KEYS = ("japanese", "chrome", "edge", "thunderbird", "libreoffice", "vlc", "ssh", "spice_vdagent", "rdp")

APP_LABELS = {
    "japanese": "日本語入力",
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "thunderbird": "Thunderbird",
    "libreoffice": "LibreOffice",
    "vlc": "VLC",
    "ssh": "SSH",
    "spice_vdagent": "spice-vdagent",
    "rdp": "リモートデスクトップ",
}


def _as_user_cmd(username: str, cmd: str) -> str:
    """指定ユーザーとしてコマンドを実行する (paru は root 実行不可のため)。"""
    base = f"sudo -u {shlex.quote(username)} {cmd}"
    if IS_ROOT:
        return base
    return f"sudo {base}"


async def _check_app_status() -> dict:
    """各アプリの導入状態を返す。"""
    status: dict = {}

    q_mozc = await run_cmd("pacman -Q fcitx5-mozc 2>/dev/null", timeout=10)
    status["japanese"] = {"installed": q_mozc["returncode"] == 0,
                          "detail": q_mozc["stdout"].strip().splitlines()[0] if q_mozc["returncode"] == 0 and q_mozc["stdout"].strip() else ""}

    q_chrome = await run_cmd("pacman -Q google-chrome 2>/dev/null", timeout=10)
    w_chrome = await run_cmd("which google-chrome 2>/dev/null", timeout=5)
    status["chrome"] = {"installed": q_chrome["returncode"] == 0 or w_chrome["returncode"] == 0,
                        "detail": q_chrome["stdout"].strip().splitlines()[0] if q_chrome["returncode"] == 0 and q_chrome["stdout"].strip() else ""}

    q_edge = await run_cmd("pacman -Q microsoft-edge-stable-bin 2>/dev/null", timeout=10)
    w_edge = await run_cmd("which microsoft-edge-stable 2>/dev/null || which microsoft-edge 2>/dev/null", timeout=5)
    status["edge"] = {"installed": q_edge["returncode"] == 0 or w_edge["returncode"] == 0,
                      "detail": q_edge["stdout"].strip().splitlines()[0] if q_edge["returncode"] == 0 and q_edge["stdout"].strip() else ""}

    q_tb = await run_cmd("pacman -Q thunderbird 2>/dev/null", timeout=10)
    status["thunderbird"] = {"installed": q_tb["returncode"] == 0,
                             "detail": q_tb["stdout"].strip().splitlines()[0] if q_tb["returncode"] == 0 and q_tb["stdout"].strip() else ""}

    q_lo = await run_cmd("pacman -Q libreoffice-fresh-ja 2>/dev/null", timeout=10)
    status["libreoffice"] = {"installed": q_lo["returncode"] == 0,
                             "detail": q_lo["stdout"].strip().splitlines()[0] if q_lo["returncode"] == 0 and q_lo["stdout"].strip() else ""}

    q_vlc = await run_cmd("pacman -Q vlc 2>/dev/null", timeout=10)
    status["vlc"] = {"installed": q_vlc["returncode"] == 0,
                     "detail": q_vlc["stdout"].strip().splitlines()[0] if q_vlc["returncode"] == 0 and q_vlc["stdout"].strip() else ""}

    en_ssh = await run_cmd("systemctl is-enabled sshd 2>/dev/null", timeout=5)
    ac_ssh = await run_cmd("systemctl is-active sshd 2>/dev/null", timeout=5)
    ssh_on = en_ssh["stdout"].strip() == "enabled" or ac_ssh["stdout"].strip() == "active"
    status["ssh"] = {"installed": ssh_on,
                     "detail": f"{en_ssh['stdout'].strip()}/{ac_ssh['stdout'].strip()}" if (en_ssh["stdout"] or ac_ssh["stdout"]) else ""}

    q_vdagent = await run_cmd("pacman -Q spice-vdagent 2>/dev/null", timeout=10)
    status["spice_vdagent"] = {"installed": q_vdagent["returncode"] == 0,
                     "detail": q_vdagent["stdout"].strip().splitlines()[0] if q_vdagent["returncode"] == 0 and q_vdagent["stdout"].strip() else ""}

    q_krdp = await run_cmd("pacman -Q krdp 2>/dev/null", timeout=10)
    status["rdp"] = {"installed": q_krdp["returncode"] == 0,
                     "detail": q_krdp["stdout"].strip().splitlines()[0] if q_krdp["returncode"] == 0 and q_krdp["stdout"].strip() else ""}
    return status


async def _install_single_app(key: str) -> dict:
    """アプリを1件インストールする。戻り値: {success, output}。"""
    logs: list[str] = []

    async def _step(cmd: str, timeout: int = 900, extra_env: dict | None = None) -> bool:
        r = await run_cmd(cmd, timeout=timeout, extra_env=extra_env)
        if r["stdout"].strip():
            logs.append(r["stdout"].strip()[-2000:])
        if r["returncode"] != 0:
            err = (r["stderr"] or r["stdout"]).strip()[-2000:]
            logs.append(f"エラー: {err}")
            return False
        return True

    if key == "japanese":
        # 3-soft.sh と同じ方式: mozc セットアップスクリプトを実行する。
        # スクリプトは SUDO_USER のホームに fcitx5/mozc 設定を書き込むため、
        # プライマリユーザーを明示して実行する。
        username, home, _shell = get_primary_user()
        ok = await _step(
            _sudo(f"bash {shlex.quote(str(MOZC_SETUP_SCRIPT))}"),
            timeout=600,
            extra_env={"SUDO_USER": username, "HOME": home if IS_ROOT else os.environ.get("HOME", home)},
        )
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "chrome":
        username, home, _shell = get_primary_user()
        if not await _step(_sudo("pacman -S --noconfirm --needed paru"), timeout=600):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        ok = await _step(
            _as_user_cmd(username, "paru -S --noconfirm --needed google-chrome"),
            timeout=1800,
            extra_env={"HOME": home},
        )
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "edge":
        username, home, _shell = get_primary_user()
        if not await _step(_sudo("pacman -S --noconfirm --needed paru"), timeout=600):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        ok = await _step(
            _as_user_cmd(username, "paru -S --noconfirm --needed microsoft-edge-stable-bin"),
            timeout=1800,
            extra_env={"HOME": home},
        )
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "thunderbird":
        ok = await _step(_sudo("pacman -S --noconfirm --needed thunderbird thunderbird-i18n-ja"), timeout=900)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "libreoffice":
        ok = await _step(_sudo("pacman -S --noconfirm --needed libreoffice-fresh-ja"), timeout=900)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "vlc":
        ok = await _step(_sudo("pacman -S --noconfirm --needed vlc"), timeout=900)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "ssh":
        if not await _step(_sudo("systemctl enable --now sshd"), timeout=60):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        # ufw が無い環境ではスキップ扱いにする
        w_ufw = await run_cmd("which ufw", timeout=5)
        if w_ufw["returncode"] != 0:
            logs.append("ufw がインストールされていないためファイアウォール設定をスキップしました (sshd 自体は有効化済み)")
            return {"success": True, "output": "\n".join(logs)[-3000:]}
        ok = await _step(_sudo("ufw allow ssh"), timeout=60)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    elif key == "spice_vdagent":
        if not await _step(_sudo("pacman -S --noconfirm --needed spice-vdagent"), timeout=900):
            return {"success": False, "output": "\n".join(logs)[-3000:]}
        # デーモン有効化はベストエフォート (ユーザーセッション側エージェントは
        # /etc/xdg/autostart 経由でデスクトップログイン時に自動起動する)
        await _step(_sudo("systemctl enable --now spice-vdagentd"), timeout=60)
        return {"success": True, "output": "\n".join(logs)[-3000:]}
    elif key == "rdp":
        ok = await _step(_sudo("pacman -S --noconfirm --needed krdp"), timeout=900)
        return {"success": ok, "output": "\n".join(logs)[-3000:]}
    return {"success": False, "output": "不明なアプリ指定です"}


@app.get("/api/apps/status")
async def apps_status():
    """各アプリの導入状態を返す。"""
    return {"apps": await _check_app_status()}


@app.post("/api/apps/install")
async def apps_install(req: Request):
    """チェックされたアプリをインストールする。"""
    data = await _get_json(req)
    keys = data.get("apps") or []
    if not isinstance(keys, list) or not keys:
        raise HTTPException(status_code=400, detail="apps are required")
    clean = [k for k in keys if k in APP_INSTALL_KEYS]
    if not clean:
        raise HTTPException(status_code=400, detail="invalid apps")
    # 重複除去 (順序維持)
    seen: list[str] = []
    for k in clean:
        if k not in seen:
            seen.append(k)
    results: dict = {}
    for k in seen:
        results[k] = await _install_single_app(k)
    success = all(v["success"] for v in results.values())
    summary = ", ".join(f"{APP_LABELS[k]}: {'OK' if v['success'] else 'NG'}" for k, v in results.items())
    return {"success": success, "results": results, "message": summary}


# --- デスクトップショートカット (4-desktopicon.sh 方式) ---
SHORTCUT_DEFS: dict[str, dict] = {
    "google-chrome": {"label": "Google Chrome", "candidates": ["google-chrome.desktop"]},
    "microsoft-edge": {"label": "Microsoft Edge", "candidates": ["microsoft-edge.desktop", "microsoft-edge-stable.desktop", "com.microsoft.Edge.desktop"]},
    "thunderbird": {"label": "Thunderbird", "candidates": ["thunderbird.desktop", "org.mozilla.Thunderbird.desktop"]},
    "libreoffice-calc": {"label": "LibreOffice Calc", "candidates": ["libreoffice-calc.desktop", "org.libreoffice.calc.desktop"]},
    "libreoffice-writer": {"label": "LibreOffice Writer", "candidates": ["libreoffice-writer.desktop", "org.libreoffice.writer.desktop"]},
    "libreoffice-impress": {"label": "LibreOffice Impress", "candidates": ["libreoffice-impress.desktop", "org.libreoffice.impress.desktop"]},
    "vlc": {"label": "VLC", "candidates": ["vlc.desktop"]},
    "dolphin": {"label": "Dolphin", "candidates": ["org.kde.dolphin.desktop"]},
    "systemsettings": {"label": "KDEシステム設定", "candidates": ["systemsettings.desktop", "kdesystemsettings.desktop", "org.kde.systemsettings.desktop"]},
    "konsole": {"label": "Konsole", "candidates": ["org.kde.konsole.desktop", "konsole.desktop"]},
    "kwrite": {"label": "KWrite", "candidates": ["org.kde.kwrite.desktop", "kwrite.desktop"]},
    "systemmonitor": {"label": "システムモニタ", "candidates": ["org.kde.plasma-systemmonitor.desktop", "plasma-systemmonitor.desktop", "org.kde.ksysguard.desktop"]},
    "update": {"label": "アップデート", "special": "update"},
}

SHORTCUT_APPDIRS = [
    "/usr/local/share/applications",
    "/usr/share/applications",
    ".local/share/applications",  # ホーム相対
    ".local/share/flatpak/exports/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "/var/lib/snapd/desktop/applications",
]

PACMAN_UPDATE_SCRIPT = """#!/bin/bash
# システム全体を更新する (LXD が壊れる既知の sqlite はその回だけ除外)
echo "システム更新を開始します..."
sudo pacman -Sy --noconfirm && I=$(if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ] && grep -q -e --ignore-args /usr/local/lib/cachyui/simdjson-node-guard.sh; then /usr/local/lib/cachyui/simdjson-node-guard.sh --ignore-args; fi || true) && sudo pacman -Su --noconfirm $I
if [ -x /usr/local/lib/cachyui/simdjson-node-guard.sh ]; then
  sudo /usr/local/lib/cachyui/simdjson-node-guard.sh --lxd-check
fi
echo ""
read -r -p "更新が完了しました。Enter キーで閉じます..."
"""


def _get_desktop_dir(username: str, home: str) -> str:
    """プライマリユーザーのデスクトップディレクトリを取得する (4-desktopicon.sh と同じ方式)。"""
    dest = ""
    r = subprocess.run(
        ["sudo", "-u", username, "xdg-user-dir", "DESKTOP"],
        capture_output=True, text=True, timeout=10,
    ) if IS_ROOT else subprocess.run(
        ["xdg-user-dir", "DESKTOP"],
        capture_output=True, text=True, timeout=10,
    )
    if r.returncode == 0 and r.stdout.strip():
        dest = r.stdout.strip()
    if not dest:
        cand_jp = os.path.join(home, "デスクトップ")
        dest = cand_jp if os.path.isdir(cand_jp) else os.path.join(home, "Desktop")
    os.makedirs(dest, exist_ok=True)
    try:
        pw = pwd.getpwnam(username)
        os.chown(dest, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass
    return dest


def _find_desktop_source(candidates: list[str], home: str) -> str | None:
    """XDG 標準ディレクトリから .desktop ファイルを探す。"""
    for d in SHORTCUT_APPDIRS:
        base = os.path.join(home, d) if d.startswith(".") else d
        if not os.path.isdir(base):
            continue
        for f in candidates:
            full = os.path.join(base, f)
            if os.path.isfile(full):
                return full
    return None


def _chown_user(path: str, username: str) -> None:
    try:
        pw = pwd.getpwnam(username)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def _create_update_shortcut(desktop_dir: str, home: str, username: str) -> str:
    """「アップデート」ショートカットを作成する (4-desktopicon.sh 第5節と同等)。"""
    bin_dir = os.path.join(home, ".local", "bin")
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, "pacman-update.sh")
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(PACMAN_UPDATE_SCRIPT)
    os.chmod(script_path, 0o755)
    _chown_user(script_path, username)
    desktop_file = os.path.join(desktop_dir, "update.desktop")
    with open(desktop_file, "w", encoding="utf-8") as f:
        f.write(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Version=1.0\n"
            "Name=アップデート\n"
            "Name[en]=Update\n"
            "GenericName=システム更新\n"
            "Comment=システム全体を更新する (pacman -Syu)\n"
            f"Exec={script_path}\n"
            "Icon=system-software-update\n"
            "Terminal=true\n"
            "Categories=System;Utility;\n"
        )
    os.chmod(desktop_file, 0o755)
    _chown_user(desktop_file, username)
    return desktop_file


@app.get("/api/apps/shortcuts")
async def apps_shortcuts_list():
    """作成可能なショートカット一覧 (ソース有無・作成済み) を返す。"""
    username, home, _shell = get_primary_user()
    try:
        desktop_dir = await asyncio.to_thread(_get_desktop_dir, username, home)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"デスクトップディレクトリを取得できませんでした: {e}")
    items = []
    for key, spec in SHORTCUT_DEFS.items():
        if spec.get("special") == "update":
            src = True
            dest = os.path.join(desktop_dir, "update.desktop")
        else:
            src_path = await asyncio.to_thread(_find_desktop_source, spec["candidates"], home)
            src = bool(src_path)
            dest = os.path.join(desktop_dir, os.path.basename(src_path)) if src_path else ""
        items.append({
            "key": key,
            "label": spec["label"],
            "source_found": src,
            "created": bool(dest) and os.path.isfile(dest),
            "dest": dest,
        })
    return {"desktop_dir": desktop_dir, "shortcuts": items}


@app.post("/api/apps/shortcuts")
async def apps_shortcuts_create(req: Request):
    """チェックされたデスクトップショートカットを作成する。"""
    data = await _get_json(req)
    keys = data.get("shortcuts") or []
    if not isinstance(keys, list) or not keys:
        raise HTTPException(status_code=400, detail="shortcuts are required")
    clean = [k for k in keys if k in SHORTCUT_DEFS]
    if not clean:
        raise HTTPException(status_code=400, detail="invalid shortcuts")
    username, home, _shell = get_primary_user()
    try:
        desktop_dir = await asyncio.to_thread(_get_desktop_dir, username, home)
    except Exception as e:
        return {"success": False, "message": f"デスクトップディレクトリを取得できませんでした: {e}"}
    results: dict = {}
    for key in dict.fromkeys(clean):
        spec = SHORTCUT_DEFS[key]
        try:
            if spec.get("special") == "update":
                dest = await asyncio.to_thread(_create_update_shortcut, desktop_dir, home, username)
                results[key] = {"success": True, "message": dest}
                continue
            src = await asyncio.to_thread(_find_desktop_source, spec["candidates"], home)
            if not src:
                results[key] = {"success": False, "message": ".desktop ファイルが見つかりません (アプリ未インストールの可能性)"}
                continue
            dest = os.path.join(desktop_dir, os.path.basename(src))

            def _copy() -> None:
                import shutil as _shutil
                _shutil.copyfile(src, dest)
                os.chmod(dest, 0o755)
                _chown_user(dest, username)

            await asyncio.to_thread(_copy)
            results[key] = {"success": True, "message": dest}
        except Exception as e:
            results[key] = {"success": False, "message": str(e)}
    success = all(v["success"] for v in results.values())
    summary = ", ".join(f"{SHORTCUT_DEFS[k]['label']}: {'OK' if v['success'] else 'NG'}" for k, v in results.items())
    return {"success": success, "results": results, "message": summary}


# ============================================================
# 8.7 初期設定 (KDE システム設定 > アニメーション)
# ============================================================
# 「デスクトップアニメーション」の設定は ~/.config/kwinrc の [Plugins] に
# "<プラグインID>Enabled" = true/false で保存される (KDEシステム設定の「アニメーション」と同じ)。
# プルダウン項目は排他グループ (グループ内で有効なのは1つだけ) で、「なし」は全て無効を意味する。
# チェックボックス項目は個別のプラグインの有効/無効。
# 各プラグインの既定値 (EnabledByDefault) は kwin の metadata.json / builtin-effects/*.json と同じ値。
KDE_ANIMATION_GROUPS: list[dict] = [
    {"key": "window_open_close", "label": "ウィンドウ開閉", "effects": [
        {"id": "fade", "label": "フェード", "default": False},
        {"id": "scale", "label": "スケール", "default": True},
        {"id": "glide", "label": "グライド", "default": False},
    ]},
    {"key": "window_maximize", "label": "ウィンドウ最大化", "effects": [
        {"id": "maximize", "label": "ストレッチ", "default": True},
    ]},
    {"key": "window_minimize", "label": "ウィンドウ最小化", "effects": [
        {"id": "squash", "label": "縮小", "default": True},
        {"id": "magiclamp", "label": "魔法のランプ", "default": False},
    ]},
    {"key": "fullscreen", "label": "フルスクリーン", "effects": [
        {"id": "fullscreen", "label": "ストレッチ", "default": True},
    ]},
    {"key": "peek_desktop", "label": "デスクトップを覗く", "effects": [
        {"id": "eyeonscreen", "label": "スクリーンの目", "default": False},
        {"id": "windowaperture", "label": "ウィンドウアパーチャー", "default": True},
    ]},
    {"key": "virtual_desktop", "label": "仮想デスクトップの切り替え", "effects": [
        {"id": "fadedesktop", "label": "フェード", "default": False},
        {"id": "slide", "label": "スライド", "default": True},
    ]},
]

KDE_ANIMATION_CHECKBOXES: list[dict] = [
    {"id": "fadingpopups", "label": "ポップアップをフェードする", "default": True},
    {"id": "slidingpopups", "label": "Plasma のポップアップをスライド", "default": True},
    {"id": "slidingnotifications", "label": "Plasma 通知をスライド", "default": True},
    {"id": "login", "label": "ログイン時にデスクトップをフェード", "default": True},
    {"id": "logout", "label": "ログアウト画面にフェード", "default": True},
]

KDE_ANIMATION_DEFAULTS: dict[str, bool] = {
    **{e["id"]: e["default"] for g in KDE_ANIMATION_GROUPS for e in g["effects"]},
    **{c["id"]: c["default"] for c in KDE_ANIMATION_CHECKBOXES},
}


def _parse_kwin_plugin_states(kwinrc_path: str) -> dict[str, bool]:
    """kwinrc [Plugins] の <id>Enabled を読み、未設定キーは既定値で補う。"""
    states = dict(KDE_ANIMATION_DEFAULTS)
    try:
        with open(kwinrc_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return states
    in_plugins = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            in_plugins = line == "[Plugins]"
            continue
        if not in_plugins or "=" not in line:
            continue
        key, _, value = line.partition("=")
        name = key.strip()
        # Plasma 5 形式の kwin4_effect_<id>Enabled にも対応する
        if name.startswith("kwin4_effect_"):
            name = name[len("kwin4_effect_"):]
        if not name.endswith("Enabled"):
            continue
        plugin_id = name[:-len("Enabled")]
        if plugin_id not in states:
            continue
        states[plugin_id] = value.strip().lower() in ("true", "1", "on", "yes")
    return states


def _kde_animation_state(kwinrc_path: str | None = None) -> dict:
    """現在のデスクトップアニメーション設定を返す (プルダウン選択値とチェックボックス値)。"""
    if kwinrc_path is None:
        _username, home, _shell = get_primary_user()
        kwinrc_path = os.path.join(home, ".config", "kwinrc")
    states = _parse_kwin_plugin_states(kwinrc_path)
    groups: dict = {}
    for group in KDE_ANIMATION_GROUPS:
        selected = ""
        for effect in group["effects"]:
            if states.get(effect["id"]):
                selected = effect["id"]
                break
        groups[group["key"]] = {
            "label": group["label"],
            "selected": selected,
            "options": [{"id": e["id"], "label": e["label"]} for e in group["effects"]],
        }
    checkboxes = {c["id"]: bool(states.get(c["id"])) for c in KDE_ANIMATION_CHECKBOXES}
    all_disabled = (
        all(v["selected"] == "" for v in groups.values())
        and not any(checkboxes.values())
    )
    return {
        "groups": groups,
        "checkboxes": checkboxes,
        "all_disabled": all_disabled,
        # バッジ表示用: 他の初期設定項目と揃え、「一括無効化」が適用済みなら「有効」とする
        "enabled": all_disabled,
        "kwinrc_exists": os.path.exists(kwinrc_path),
        "kwinrc": kwinrc_path,
        "detail": (
            "すべてのプルダウンが「なし」で、チェックボックスもすべて外れています"
            if all_disabled
            else "アニメーションの一部またはすべてが有効です"
        ),
    }


def _find_kwriteconfig() -> tuple[str, str] | None:
    """(kwriteconfig のパス, キー接頭辞) を返す。見つからなければ None。"""
    for name, prefix in (("kwriteconfig6", ""), ("kwriteconfig5", "kwin4_effect_")):
        path = shutil.which(name)
        if path:
            return path, prefix
    return None


async def _write_kwin_plugin_states(updates: dict[str, bool]) -> dict:
    """kwriteconfig で kwinrc [Plugins] をプライマリユーザーとして書き換える。"""
    found = _find_kwriteconfig()
    if not found:
        return {"returncode": 1, "stdout": "",
                "stderr": "kwriteconfig6 / kwriteconfig5 が見つかりません (KDE 環境ではありません)"}
    kwrite, prefix = found
    username, home, _shell = get_primary_user()
    kwinrc = os.path.join(home, ".config", "kwinrc")
    for plugin_id, enabled in updates.items():
        key = f"{prefix}{plugin_id}Enabled"
        value = "true" if enabled else "false"
        cmd = (
            f"env HOME={shlex.quote(home)} {shlex.quote(kwrite)}"
            f" --file {shlex.quote(kwinrc)} --group Plugins"
            f" --key {shlex.quote(key)} {value}"
        )
        r = await run_cmd(_as_user_cmd(username, cmd), timeout=15)
        if r["returncode"] != 0:
            return r
    return {"returncode": 0, "stdout": "", "stderr": ""}


async def _reconfigure_kwin() -> dict:
    """プライマリユーザーのセッションに KWin の再設定を通知する (best effort)。"""
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"returncode": -1, "stdout": "", "stderr": f"user not found: {username}"}
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus:
        return {"returncode": -1, "stdout": "", "stderr": "qdbus6 / qdbus が見つかりません"}
    runtime = f"/run/user/{uid}"
    env_prefix = (
        f"env HOME={shlex.quote(home)} XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )
    return await run_cmd(
        _as_user_cmd(username, f"{env_prefix}{shlex.quote(qdbus)} org.kde.KWin /KWin reconfigure"),
        timeout=10,
    )


@app.get("/api/apps/kde-desktop-animation")
async def kde_desktop_animation_status():
    """現在のデスクトップアニメーション設定を返す。"""
    return await asyncio.to_thread(_kde_animation_state)


@app.post("/api/apps/kde-desktop-animation")
async def kde_desktop_animation_set(req: Request):
    """デスクトップアニメーションを適用する。disable_all=true で全て無効化する。"""
    data = await _get_json(req)
    disable_all = _as_bool(data["disable_all"]) if "disable_all" in data else False
    updates: dict[str, bool] = {}
    if disable_all:
        updates = {plugin_id: False for plugin_id in KDE_ANIMATION_DEFAULTS}
    else:
        selections = data.get("groups") or {}
        checkboxes = data.get("checkboxes") or {}
        if not isinstance(selections, dict) or not isinstance(checkboxes, dict):
            raise HTTPException(status_code=400, detail="groups and checkboxes must be objects")
        group_by_key = {g["key"]: g for g in KDE_ANIMATION_GROUPS}
        for key, selected in selections.items():
            group = group_by_key.get(key)
            if group is None:
                raise HTTPException(status_code=400, detail=f"invalid animation group: {key}")
            selected = str(selected or "")
            valid = {e["id"] for e in group["effects"]}
            if selected and selected not in valid:
                raise HTTPException(status_code=400, detail=f"invalid animation selection: {key}={selected}")
            for effect in group["effects"]:
                updates[effect["id"]] = effect["id"] == selected
        checkbox_ids = {c["id"] for c in KDE_ANIMATION_CHECKBOXES}
        for plugin_id, value in checkboxes.items():
            if plugin_id not in checkbox_ids:
                raise HTTPException(status_code=400, detail=f"invalid animation checkbox: {plugin_id}")
            updates[plugin_id] = _as_bool(value)
        if not updates:
            raise HTTPException(status_code=400, detail="no animation settings given")

    r = await _write_kwin_plugin_states(updates)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False, "message": f"設定の書き込みに失敗しました: {err}",
                **_kde_animation_state()}
    reconfig = await _reconfigure_kwin()
    if disable_all:
        message = ("デスクトップアニメーションを一括無効化しました"
                   " (すべてのプルダウンを「なし」にし、すべてのチェックボックスをOffにしました)。")
    else:
        message = "デスクトップアニメーションの設定を適用しました。"
    if reconfig["returncode"] != 0:
        message += " KWin への即時反映はできませんでした。再ログイン後に反映されます。"
    return {"success": True, "message": message, **_kde_animation_state()}


# --- 初期設定: 自動ログイン (KDEシステム設定 > ログイン画面) ---
# ディスプレイマネージャの [Autologin] User=<ユーザー名> / Session=<セッションID> で
# 起動時に自動ログインする。Plasma Login Manager (plasma-login-manager) では
# /etc/plasmalogin.conf、SDDM では /etc/sddm.conf で、形式とキーは同じ。
# KConfig の優先順位は 本体ファイル > conf.d のドロップイン > /usr/lib のシステム既定。
# Session が実在しないセッションを指すとデーモンは自動ログインせずログイン画面を出すため、
# 有効なセッションを満たす場合のみ「有効」とし、書く時も有効な Session を確保する。
# Relogin (ログアウト後の再ログイン) は触らず既定のままにする。
def _autologin_dm_config(config_path: str | None = None) -> tuple[str, str, str, str] | None:
    """(DM名, 本体設定ファイル, conf.d, システム既定conf.d) を返す。未対応環境なら None。"""
    if config_path is not None:
        name = ("Plasma Login Manager" if "plasmalogin" in os.path.basename(config_path)
                else "SDDM")
        return name, config_path, config_path + ".d", ""
    if shutil.which("plasmalogin") or os.path.exists("/usr/lib/systemd/system/plasmalogin.service"):
        return ("Plasma Login Manager", "/etc/plasmalogin.conf",
                "/etc/plasmalogin.conf.d", "/usr/lib/plasmalogin/plasmalogin.conf.d")
    if shutil.which("sddm") or os.path.exists("/usr/lib/systemd/system/sddm.service"):
        return ("SDDM", "/etc/sddm.conf", "/etc/sddm.conf.d", "/usr/lib/sddm/sddm.conf.d")
    return None


def _autologin_session_ids() -> list[str]:
    """カタログにあるセッションID (wayland-sessions / xsessions の .desktop の基名)。"""
    ids: list[str] = []
    for directory in ("/usr/share/wayland-sessions", "/usr/share/xsessions",
                      "/usr/local/share/wayland-sessions", "/usr/local/share/xsessions"):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if name.endswith(".desktop"):
                session_id = name[:-len(".desktop")]
                if session_id and session_id not in ids:
                    ids.append(session_id)
    return ids


def _autologin_default_session(session_ids: list[str]) -> str:
    """自動ログインに使うセッションIDの既定 (plasma を優先し、なければ先頭)。"""
    if "plasma" in session_ids:
        return "plasma"
    return session_ids[0] if session_ids else ""


def _autologin_effective_values(main_path: str, confd_dir: str,
                                system_confd_dir: str) -> dict[str, str]:
    """本体 > conf.d > システム既定 の優先順位で [Autologin] の値を読む。"""
    values: dict[str, str] = {}

    def absorb(path: str) -> None:
        section = _parse_kconfig_sections(path).get(("Autologin",), {})
        for key in ("user", "session", "relogin"):
            if key in section:
                values[key] = section[key].strip()

    def absorb_dir(directory: str) -> None:
        if directory:
            for path in sorted(glob.glob(os.path.join(directory, "*.conf"))):
                absorb(path)

    absorb_dir(system_confd_dir)
    absorb_dir(confd_dir)
    absorb(main_path)
    return values


def _kde_autologin_state(config_path: str | None = None) -> dict:
    """現在の自動ログイン設定 (対象ユーザーとセッション) を返す。"""
    username, _home, _shell = get_primary_user()
    dm = _autologin_dm_config(config_path)
    if dm is None:
        return {
            "enabled": False,
            "dm": "",
            "user": "",
            "session": "",
            "session_valid": False,
            "relogin": False,
            "config_file": "",
            "detail": ("対応するディスプレイマネージャ (Plasma Login Manager / SDDM) が"
                       "見つかりませんでした"),
        }
    dm_name, main_path, confd_dir, system_confd_dir = dm
    values = _autologin_effective_values(main_path, confd_dir, system_confd_dir)
    user = values.get("user", "")
    session = values.get("session", "")
    relogin = values.get("relogin", "").strip().lower() in ("true", "1", "on", "yes")
    session_valid = session in _autologin_session_ids()
    enabled = user == username and session_valid
    if enabled:
        detail = f"起動時に {username} で自動ログインします (セッション: {session})"
    elif user == username:
        detail = (f"{username} が自動ログインの対象ですが、セッション "
                  f"{session or '未設定'} が見つかりません "
                  "(「有効」を押すと有効なセッションに直します)")
    elif user:
        detail = f"自動ログインの対象は {user} です (現在のユーザー {username} ではありません)"
    else:
        detail = "自動ログインは設定されていません"
    return {
        "enabled": enabled,
        "dm": dm_name,
        "user": user,
        "session": session,
        "session_valid": session_valid,
        "relogin": relogin,
        "config_file": main_path,
        "detail": detail,
    }


def _set_autologin_values(text: str, updates: dict[str, str]) -> str:
    """設定テキストの [Autologin] セクションで指定キーを置き換える (他はそのまま残す)。"""
    out: list[str] = []
    seen: set[str] = set()
    in_autologin = False
    autologin_found = False
    section_closed = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_autologin and not section_closed:
                for key in updates:
                    if key not in seen:
                        out.append(f"{key}={updates[key]}")
                        seen.add(key)
                section_closed = True
            in_autologin = stripped[1:-1] == "Autologin"
            autologin_found = autologin_found or in_autologin
            out.append(raw)
            continue
        if in_autologin and "=" in raw:
            key = raw.partition("=")[0].strip().lower()
            match = next((k for k in updates if k.lower() == key), None)
            if match is not None:
                if match in seen:  # 重複キーは落として新しい値を1つにする
                    continue
                seen.add(match)
                out.append(f"{match}={updates[match]}")
                continue
        out.append(raw)
    if not autologin_found:
        if out and out[-1].strip():
            out.append("")
        out.append("[Autologin]")
        for key in updates:
            out.append(f"{key}={updates[key]}")
    elif not section_closed:
        for key in updates:
            if key not in seen:
                out.append(f"{key}={updates[key]}")
    return "\n".join(out) + "\n" if out else ""


def _apply_autologin(username: str, config_path: str, session_id: str) -> None:
    """本体設定ファイルの [Autologin] User/Session を書き換える (同ディレクトリへ原子的に置換)。"""
    try:
        with open(config_path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        mode = os.stat(config_path).st_mode & 0o7777
    except OSError:
        text, mode = "", 0o644
    new_text = _set_autologin_values(text, {"User": username, "Session": session_id})
    directory = os.path.dirname(config_path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".autologin-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, config_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


@app.get("/api/apps/kde-autologin")
async def kde_autologin_status():
    """現在の自動ログイン設定を返す。"""
    return await asyncio.to_thread(_kde_autologin_state)


@app.post("/api/apps/kde-autologin")
async def kde_autologin_enable(req: Request):
    """起動時に現在のユーザーで自動ログインするよう [Autologin] User/Session を設定する。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「自動ログイン」有効化のみ対応しています。"
                           "自動ログインを解除する場合はPC上のKDEシステム設定で変更してください。",
                **_kde_autologin_state()}
    dm = _autologin_dm_config()
    if dm is None:
        return {"success": False,
                "message": "対応するディスプレイマネージャ (Plasma Login Manager / SDDM) が"
                           "見つかりませんでした。",
                **_kde_autologin_state()}
    _dm_name, config_path, _confd_dir, _system_confd_dir = dm
    username, _home, _shell = get_primary_user()
    current = _kde_autologin_state(config_path)
    session_id = (current["session"] if current["session_valid"]
                  else _autologin_default_session(_autologin_session_ids()))
    if not session_id:
        return {"success": False,
                "message": "有効なデスクトップセッションが見つかりませんでした"
                           " (/usr/share/wayland-sessions 等を確認してください)。",
                **current}
    try:
        await asyncio.to_thread(_apply_autologin, username, config_path, session_id)
    except OSError as e:
        return {"success": False, "message": f"設定の書き込みに失敗しました: {e}",
                **_kde_autologin_state(config_path)}
    state = _kde_autologin_state(config_path)
    if not state["enabled"]:
        return {"success": False,
                "message": "自動ログインを設定できませんでした"
                           " (書き込み後も自動ログインが有効になっていません)。"
                           "KDEシステム設定のログイン画面で確認してください。",
                **state}
    return {"success": True,
            "message": f"自動ログインを設定しました (次回の起動時から {username} で"
                       f"自動ログインします)。",
            **state}


# --- 初期設定: 壁紙をBingにする (KDEシステム設定 > 壁紙) ---
# 壁紙のタイプ「今日の写真」はプラグイン org.kde.potd、プロバイダ「Bing」は Provider=bing。
# 設定先は ~/.config/plasma-org.kde.plasma.desktop-appletsrc のデスクトップ用
# コンテインメント (plugin=org.kde.plasma.folder) の wallpaperplugin と
# [Wallpaper][org.kde.potd][General] の Provider。
BING_WALLPAPER_PLUGIN = "org.kde.potd"
BING_WALLPAPER_PROVIDER = "bing"
_KDE_WALLPAPER_PLUGIN_LABELS = {
    "org.kde.image": "画像",
    "org.kde.potd": "今日の写真",
    "org.kde.slideshow": "スライドショー",
    "org.kde.color": "単色",
}
# plasmashell のスクリプトAPI (plasma-apply-wallpaperimage と同じ方式) で全デスクトップに適用する
_KDE_BING_WALLPAPER_SCRIPT = (
    "for (var key in desktops()) {"
    "var d = desktops()[key];"
    "d.wallpaperPlugin = 'org.kde.potd';"
    "d.currentConfigGroup = ['Wallpaper', 'org.kde.potd', 'General'];"
    "d.writeConfig('Provider', 'bing');"
    "}"
)


def _parse_kconfig_sections(config_path: str) -> dict[tuple, dict[str, str]]:
    """KConfigファイル (appletsrc 等) を {セクションのグループ列: {キー(小文字): 値}} として読む。"""
    sections: dict[tuple, dict[str, str]] = {}
    current: tuple | None = None
    try:
        with open(config_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return sections
    for raw in lines:
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = tuple(line[1:-1].split("]["))
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line:
            continue
        key, _, value = line.partition("=")
        sections[current][key.strip().lower()] = value.strip()
    return sections


def _kde_wallpaper_state(appletsrc_path: str | None = None) -> dict:
    """現在のデスクトップ壁紙設定 (タイプとプロバイダ) を返す。"""
    if appletsrc_path is None:
        _username, home, _shell = get_primary_user()
        appletsrc_path = os.path.join(home, ".config", "plasma-org.kde.plasma.desktop-appletsrc")
    sections = _parse_kconfig_sections(appletsrc_path)
    containments: list[dict] = []
    for section, values in sections.items():
        if len(section) != 2 or section[0] != "Containments":
            continue
        if values.get("plugin") != "org.kde.plasma.folder":
            continue
        general = sections.get(
            ("Containments", section[1], "Wallpaper", BING_WALLPAPER_PLUGIN, "General"), {})
        containments.append({
            "id": section[1],
            "wallpaper_plugin": values.get("wallpaperplugin", ""),
            "provider": general.get("provider", ""),
        })
    containments.sort(key=lambda c: c["id"])
    enabled = bool(containments) and all(
        c["wallpaper_plugin"] == BING_WALLPAPER_PLUGIN
        and c["provider"].lower() == BING_WALLPAPER_PROVIDER
        for c in containments
    )
    if not containments:
        detail = "デスクトップの壁紙設定が見つかりませんでした"
    elif enabled:
        detail = "壁紙のタイプは「今日の写真」、プロバイダは「Bing」です"
    else:
        first = containments[0]
        plugin_label = _KDE_WALLPAPER_PLUGIN_LABELS.get(
            first["wallpaper_plugin"], first["wallpaper_plugin"] or "未設定")
        provider = first["provider"] or (
            "未設定 (既定: apod)" if first["wallpaper_plugin"] == BING_WALLPAPER_PLUGIN else "なし")
        detail = f"現在の壁紙タイプ: {plugin_label} / プロバイダ: {provider}"
    return {
        "enabled": enabled,
        "containments": containments,
        "detail": detail,
        "appletsrc": appletsrc_path,
    }


async def _apply_bing_wallpaper_via_dbus(username: str, home: str) -> dict:
    """plasmashell のスクリプトAPI経由で壁紙をBingにする (即時反映・永続化される)。"""
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus:
        return {"returncode": 1, "stdout": "", "stderr": "qdbus6 / qdbus が見つかりません"}
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"returncode": 1, "stdout": "", "stderr": f"user not found: {username}"}
    runtime = f"/run/user/{uid}"
    env_prefix = (
        f"env HOME={shlex.quote(home)} XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )
    cmd = (
        f"{env_prefix}{shlex.quote(qdbus)} org.kde.plasmashell /PlasmaShell"
        f" org.kde.PlasmaShell.evaluateScript {shlex.quote(_KDE_BING_WALLPAPER_SCRIPT)}"
    )
    return await run_cmd(_as_user_cmd(username, cmd), timeout=20)


async def _apply_bing_wallpaper_via_kwriteconfig(username: str, home: str) -> dict:
    """plasmashell に届かない場合のフォールバック: appletsrc を直接書き換える。"""
    found = _find_kwriteconfig()
    if not found:
        return {"returncode": 1, "stdout": "",
                "stderr": "kwriteconfig6 / kwriteconfig5 が見つかりません (KDE 環境ではありません)"}
    kwrite, _prefix = found
    appletsrc = os.path.join(home, ".config", "plasma-org.kde.plasma.desktop-appletsrc")
    ids = [c["id"] for c in _kde_wallpaper_state(appletsrc)["containments"]]
    if not ids:
        return {"returncode": 1, "stdout": "",
                "stderr": "デスクトップ用コンテインメントが見つかりませんでした"}
    for cid in ids:
        arg_sets = [
            ["--group", "Containments", "--group", cid,
             "--key", "wallpaperplugin", BING_WALLPAPER_PLUGIN],
            ["--group", "Containments", "--group", cid,
             "--group", "Wallpaper", "--group", BING_WALLPAPER_PLUGIN, "--group", "General",
             "--key", "Provider", BING_WALLPAPER_PROVIDER],
        ]
        for args in arg_sets:
            cmd = (
                f"env HOME={shlex.quote(home)} {shlex.quote(kwrite)}"
                f" --file {shlex.quote(appletsrc)}"
                f" {' '.join(shlex.quote(a) for a in args)}"
            )
            r = await run_cmd(_as_user_cmd(username, cmd), timeout=15)
            if r["returncode"] != 0:
                return r
    return {"returncode": 0, "stdout": "", "stderr": ""}


@app.get("/api/apps/kde-bing-wallpaper")
async def kde_bing_wallpaper_status():
    """現在のデスクトップ壁紙設定を返す。"""
    return await asyncio.to_thread(_kde_wallpaper_state)


@app.post("/api/apps/kde-bing-wallpaper")
async def kde_bing_wallpaper_enable(req: Request):
    """壁紙のタイプを「今日の写真」、プロバイダを「Bing」にする。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「壁紙をBingにする」有効化のみ対応しています。"
                           "壁紙を戻す場合はPC上のKDEシステム設定で変更してください。",
                **_kde_wallpaper_state()}
    username, home, _shell = get_primary_user()
    fallback_used = False
    r = await _apply_bing_wallpaper_via_dbus(username, home)
    state = _kde_wallpaper_state()
    if r["returncode"] != 0 or not state["enabled"]:
        # plasmashell がいない/応答しない環境では設定ファイルを直接書き換える (次回ログイン時に反映)
        fallback_used = True
        r2 = await _apply_bing_wallpaper_via_kwriteconfig(username, home)
        if r2["returncode"] != 0:
            err = (r2["stderr"] or r2["stdout"] or r["stderr"] or "").strip()[:500]
            return {"success": False, "message": f"壁紙の設定に失敗しました: {err}",
                    **_kde_wallpaper_state()}
        state = _kde_wallpaper_state()
        if not state["enabled"]:
            return {"success": False,
                    "message": "壁紙をBingに設定できませんでした (書き込み後も状態が「今日の写真」/「Bing」になっていません)。"
                               "KDEシステム設定で確認してください。",
                    **state}
    message = "壁紙をBingにしました (壁紙のタイプ: 「今日の写真」、プロバイダ: 「Bing」)。"
    if fallback_used:
        message += " 反映には plasmashell の再起動 (または再ログイン) が必要な場合があります。"
    return {"success": True, "message": message, **state}


# --- 初期設定: スクリーンロックを無効化する (KDEシステム設定 > スクリーンロック) ---
# 「画面を自動的にロックする」= ~/.config/kscreenlockerrc [Daemon] の Autolock と Timeout。
# KDE のスクリーンロック設定 (kcm_screenlocker) は表示する選択肢を Timeout だけで決め
# (0 =「しない」、未設定時は既定の 5 分)、「しない」を選ぶと Autolock=false と Timeout=0
# の両方を書く。そのため Autolock=false だけ書くと自動ロック自体は止まるが、画面上は
# 「5 分」のままになる。KCM で「しない」を選んだ時と同じ組み合わせを書くこと。
# Autolock の既定は true、Timeout の既定は 5 (kscreenlockersettings.kcfg)。
def _kde_screen_lock_state(kscreenlockerrc_path: str | None = None) -> dict:
    """現在のスクリーンロック (自動ロック) 設定を返す。"""
    if kscreenlockerrc_path is None:
        _username, home, _shell = get_primary_user()
        kscreenlockerrc_path = os.path.join(home, ".config", "kscreenlockerrc")
    daemon = _parse_kconfig_sections(kscreenlockerrc_path).get(("Daemon",), {})
    autolock_raw = daemon.get("autolock")
    if autolock_raw is None:
        autolock = True  # 未設定時は既定どおり自動ロック有効
    else:
        autolock = autolock_raw.strip().lower() in ("true", "1", "on", "yes")
    timeout_raw = daemon.get("timeout")
    if timeout_raw is None:
        timeout: float | None = 5.0  # 未設定時は既定の 5 分
    else:
        try:
            timeout = float(timeout_raw)
        except ValueError:
            timeout = None
    timeout_zero = timeout == 0
    disabled = not autolock and timeout_zero
    if disabled:
        detail = "「画面を自動的にロックする」は「しない」です"
    elif not autolock:
        timeout_label = ("未設定 (既定: 5分)" if timeout_raw is None
                         else f"{timeout_raw}分" if timeout is None
                         else f"{int(timeout) if float(timeout).is_integer() else timeout}分")
        detail = ("「画面を自動的にロックする」は無効化されていますが、Timeout が "
                  f"{timeout_label} のため KDEシステム設定では「しない」と表示されません "
                  "(この項目を有効にすると Timeout=0 にして「しない」にします)")
    elif timeout_zero:
        detail = ("Timeout が 0 ですが Autolock が有効です "
                  "(この項目を有効にすると両方を「しない」の状態にします)")
    elif autolock_raw is None and timeout_raw is None:
        detail = "「画面を自動的にロックする」が有効です (未設定のため既定で有効)"
    else:
        detail = "「画面を自動的にロックする」が有効です"
    return {
        "enabled": disabled,
        "autolock": autolock,
        "autolock_set": autolock_raw is not None,
        "timeout": (int(timeout) if timeout is not None and float(timeout).is_integer()
                    else timeout),
        "timeout_set": timeout_raw is not None,
        "detail": detail,
        "kscreenlockerrc": kscreenlockerrc_path,
    }


async def _disable_screen_autolock(username: str, home: str) -> dict:
    """kscreenlockerrc [Daemon] Autolock=false / Timeout=0 をプライマリユーザーとして書き込む。

    KCM で「画面を自動的にロックする」を「しない」に選んだ時と同じ組み合わせにする
    (Timeout が入っていないと画面上は既定の「5 分」と表示され続けるため)。
    """
    found = _find_kwriteconfig()
    if not found:
        return {"returncode": 1, "stdout": "",
                "stderr": "kwriteconfig6 / kwriteconfig5 が見つかりません (KDE 環境ではありません)"}
    kwrite, _prefix = found
    kscreenlockerrc = os.path.join(home, ".config", "kscreenlockerrc")
    for key, value in (("Autolock", "false"), ("Timeout", "0")):
        cmd = (
            f"env HOME={shlex.quote(home)} {shlex.quote(kwrite)}"
            f" --file {shlex.quote(kscreenlockerrc)} --group Daemon --key {key} {value}"
        )
        r = await run_cmd(_as_user_cmd(username, cmd), timeout=15)
        if r["returncode"] != 0:
            return r
    return {"returncode": 0, "stdout": "", "stderr": ""}


async def _reconfigure_screen_locker() -> dict:
    """プライマリユーザーのセッションのスクリーンロックに設定の再読み込みを通知する (best effort)。

    KWin の再設定では読み直されないため、org.kde.screensaver の configure を呼ぶ
    (KCM で設定を保存した時と同じ再読み込み経路)。
    """
    username, home, _shell = get_primary_user()
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"returncode": -1, "stdout": "", "stderr": f"user not found: {username}"}
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus:
        return {"returncode": -1, "stdout": "", "stderr": "qdbus6 / qdbus が見つかりません"}
    runtime = f"/run/user/{uid}"
    env_prefix = (
        f"env HOME={shlex.quote(home)} XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )
    return await run_cmd(
        _as_user_cmd(username, f"{env_prefix}{shlex.quote(qdbus)} org.kde.screensaver /ScreenSaver configure"),
        timeout=10,
    )


@app.get("/api/apps/kde-screen-lock")
async def kde_screen_lock_status():
    """現在のスクリーンロック (自動ロック) 設定を返す。"""
    return await asyncio.to_thread(_kde_screen_lock_state)


@app.post("/api/apps/kde-screen-lock")
async def kde_screen_lock_disable(req: Request):
    """「画面を自動的にロックする」を「しない」(Autolock=false) に設定する。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「スクリーンロックを無効化する」有効化のみ対応しています。"
                           "自動ロックを戻す場合はPC上のKDEシステム設定で変更してください。",
                **_kde_screen_lock_state()}
    username, home, _shell = get_primary_user()
    r = await _disable_screen_autolock(username, home)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False, "message": f"設定の書き込みに失敗しました: {err}",
                **_kde_screen_lock_state()}
    reconfig = await _reconfigure_screen_locker()
    state = _kde_screen_lock_state()
    if not state["enabled"]:
        return {"success": False,
                "message": "スクリーンロックを無効化できませんでした"
                           " (書き込み後も「画面を自動的にロックする」が「しない」になっていません)。"
                           "KDEシステム設定で確認してください。",
                **state}
    message = ("スクリーンロックを無効化しました"
               " (「画面を自動的にロックする」を「しない」に設定しました)。")
    if reconfig["returncode"] != 0:
        message += " スクリーンロックへの即時反映はできませんでした。再ログイン後に反映されます。"
    return {"success": True, "message": message, **state}


# --- 初期設定: 省電力機能を無効化する (KDEシステム設定 > 電源管理) ---
# 対象はいずれも ~/.config/powerdevilrc のプロファイル別設定で、対象プロファイルは
# AC / Battery / LowBattery の全てに適用する:
#   非アクティブ時      : [SuspendAndShutdown] AutoSuspendAction=0 (何もしない)
#   自動的に暗くする    : [Display] DimDisplayWhenIdle=false (しない)
#   スクリーンの電源を切る: [Display] TurnOffDisplayWhenIdle=false (しない)
KDE_POWER_PROFILES = ("AC", "Battery", "LowBattery")


def _power_bool_label(raw: str | None) -> str:
    if raw is None:
        return "未設定"
    return "しない" if raw.strip().lower() in ("false", "0", "off", "no") else "する"


def _kde_power_saving_state(powerdevilrc_path: str | None = None) -> dict:
    """現在の省電力設定 (プロファイル別) を返す。"""
    if powerdevilrc_path is None:
        _username, home, _shell = get_primary_user()
        powerdevilrc_path = os.path.join(home, ".config", "powerdevilrc")
    sections = _parse_kconfig_sections(powerdevilrc_path)
    profiles: dict[str, dict] = {}
    for name in KDE_POWER_PROFILES:
        display = sections.get((name, "Display"), {})
        suspend = sections.get((name, "SuspendAndShutdown"), {})
        profiles[name] = {
            "dim_display": display.get("dimdisplaywhenidle"),
            "turn_off_display": display.get("turnoffdisplaywhenidle"),
            "auto_suspend_action": suspend.get("autosuspendaction"),
        }

    def _off(raw: str | None) -> bool:
        return raw is not None and raw.strip().lower() in ("false", "0", "off", "no")

    def _no_action(raw: str | None) -> bool:
        return raw is not None and raw.strip() == "0"

    enabled = all(
        _off(p["dim_display"]) and _off(p["turn_off_display"]) and _no_action(p["auto_suspend_action"])
        for p in profiles.values()
    )
    if enabled:
        detail = ("すべてのプロファイル (AC/バッテリー/低バッテリー) で「自動的に暗くする」と"
                  "「スクリーンの電源を切る」が「しない」、「非アクティブ時」が「何もしない」です")
    else:
        ac = profiles["AC"]
        suspend_label = {"0": "何もしない", "1": "スリープ"}.get(
            (ac["auto_suspend_action"] or "").strip(),
            "未設定" if ac["auto_suspend_action"] is None else f"値{ac['auto_suspend_action']}")
        detail = (f"現在 (AC): 非アクティブ時={suspend_label} / "
                  f"自動的に暗くする={_power_bool_label(ac['dim_display'])} / "
                  f"スクリーンの電源を切る={_power_bool_label(ac['turn_off_display'])}")
    return {
        "enabled": enabled,
        "profiles": profiles,
        "detail": detail,
        "powerdevilrc": powerdevilrc_path,
    }


async def _disable_power_saving(username: str, home: str) -> dict:
    """全プロファイルの省電力設定を無効化して powerdevil デーモンを再起動する。"""
    found = _find_kwriteconfig()
    if not found:
        return {"returncode": 1, "stdout": "",
                "stderr": "kwriteconfig6 / kwriteconfig5 が見つかりません (KDE 環境ではありません)"}
    kwrite, _prefix = found
    powerdevilrc = os.path.join(home, ".config", "powerdevilrc")
    for profile in KDE_POWER_PROFILES:
        arg_sets = [
            ["--group", profile, "--group", "SuspendAndShutdown",
             "--key", "AutoSuspendAction", "0"],
            ["--group", profile, "--group", "Display",
             "--key", "DimDisplayWhenIdle", "false"],
            ["--group", profile, "--group", "Display",
             "--key", "TurnOffDisplayWhenIdle", "false"],
        ]
        for args in arg_sets:
            cmd = (
                f"env HOME={shlex.quote(home)} {shlex.quote(kwrite)}"
                f" --file {shlex.quote(powerdevilrc)}"
                f" {' '.join(shlex.quote(a) for a in args)}"
            )
            r = await run_cmd(_as_user_cmd(username, cmd), timeout=15)
            if r["returncode"] != 0:
                return r
    return {"returncode": 0, "stdout": "", "stderr": ""}


async def _restart_powerdevil(username: str, home: str) -> dict:
    """設定を即時反映するためプライマリユーザーの powerdevil を再起動する (best effort)。"""
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return {"returncode": -1, "stdout": "", "stderr": f"user not found: {username}"}
    runtime = f"/run/user/{uid}"
    env_prefix = (
        f"env HOME={shlex.quote(home)} XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )
    return await run_cmd(
        _as_user_cmd(username, f"{env_prefix}systemctl --user restart plasma-powerdevil"),
        timeout=20,
    )


@app.get("/api/apps/kde-power-saving")
async def kde_power_saving_status():
    """現在の省電力設定を返す。"""
    return await asyncio.to_thread(_kde_power_saving_state)


@app.post("/api/apps/kde-power-saving")
async def kde_power_saving_disable(req: Request):
    """非アクティブ時/自動的に暗くする/スクリーンの電源を切るを全て無効にする。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「省電力機能を無効化する」有効化のみ対応しています。"
                           "省電力設定を戻す場合はPC上のKDEシステム設定で変更してください。",
                **_kde_power_saving_state()}
    username, home, _shell = get_primary_user()
    r = await _disable_power_saving(username, home)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False, "message": f"設定の書き込みに失敗しました: {err}",
                **_kde_power_saving_state()}
    restarted = await _restart_powerdevil(username, home)
    message = ("省電力機能を無効化しました (「非アクティブ時」を「何もしない」,"
               "「自動的に暗くする」と「スクリーンの電源を切る」を「しない」に設定しました)。")
    if restarted["returncode"] != 0:
        message += " powerdevil デーモンへの即時反映はできませんでした。再ログイン後に反映されます。"
    return {"success": True, "message": message, **_kde_power_saving_state()}


# --- 初期設定: デスクトップセッションを空のセッションで開始 (KDEシステム設定 > デスクトップセッション) ---
# 「確認を求める」= ~/.config/ksmserverrc [General] confirmLogout (外す = false)、
# 「ログイン時」= 同 loginMode (空のセッションで開始 = emptySession)。
KDE_SESSION_LOGIN_MODE_LABELS = {
    "restorePreviousLogout": "前回のセッションを復元",
    "restoreSavedSession": "保存したセッションを復元",
    "emptySession": "空のセッションで開始",
}


def _kde_desktop_session_state(ksmserverrc_path: str | None = None) -> dict:
    """現在のデスクトップセッション設定 (確認ダイアログとログイン時の復元方法) を返す。"""
    if ksmserverrc_path is None:
        _username, home, _shell = get_primary_user()
        ksmserverrc_path = os.path.join(home, ".config", "ksmserverrc")
    general = _parse_kconfig_sections(ksmserverrc_path).get(("General",), {})
    confirm_raw = general.get("confirmlogout")
    confirm = None if confirm_raw is None else confirm_raw.strip().lower() in ("true", "1", "on", "yes")
    login_mode = general.get("loginmode", "")
    enabled = confirm is False and login_mode == "emptySession"
    if enabled:
        detail = "「確認を求める」のチェックは外れ、「ログイン時」は「空のセッションで開始」です"
    else:
        confirm_label = "未設定" if confirm is None else ("付いている" if confirm else "外れている")
        login_label = KDE_SESSION_LOGIN_MODE_LABELS.get(login_mode, login_mode or "未設定")
        detail = f"確認を求める: {confirm_label} / ログイン時: {login_label}"
    return {
        "enabled": enabled,
        "confirm_logout": confirm,
        "login_mode": login_mode,
        "detail": detail,
        "ksmserverrc": ksmserverrc_path,
    }


async def _apply_empty_desktop_session(username: str, home: str) -> dict:
    """ksmserverrc [General] confirmLogout=false / loginMode=emptySession を書き込む。"""
    found = _find_kwriteconfig()
    if not found:
        return {"returncode": 1, "stdout": "",
                "stderr": "kwriteconfig6 / kwriteconfig5 が見つかりません (KDE 環境ではありません)"}
    kwrite, _prefix = found
    ksmserverrc = os.path.join(home, ".config", "ksmserverrc")
    arg_sets = [
        ["--group", "General", "--key", "confirmLogout", "false"],
        ["--group", "General", "--key", "loginMode", "emptySession"],
    ]
    for args in arg_sets:
        cmd = (
            f"env HOME={shlex.quote(home)} {shlex.quote(kwrite)}"
            f" --file {shlex.quote(ksmserverrc)}"
            f" {' '.join(shlex.quote(a) for a in args)}"
        )
        r = await run_cmd(_as_user_cmd(username, cmd), timeout=15)
        if r["returncode"] != 0:
            return r
    return {"returncode": 0, "stdout": "", "stderr": ""}


@app.get("/api/apps/kde-desktop-session")
async def kde_desktop_session_status():
    """現在のデスクトップセッション設定を返す。"""
    return await asyncio.to_thread(_kde_desktop_session_state)


@app.post("/api/apps/kde-desktop-session")
async def kde_desktop_session_empty(req: Request):
    """確認ダイアログを外し、ログイン時を空のセッションで開始にする。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「デスクトップセッションを空のセッションで開始」有効化のみ対応しています。"
                           "設定を戻す場合はPC上のKDEシステム設定で変更してください。",
                **_kde_desktop_session_state()}
    username, home, _shell = get_primary_user()
    r = await _apply_empty_desktop_session(username, home)
    if r["returncode"] != 0:
        err = (r["stderr"] or r["stdout"]).strip()[:500]
        return {"success": False, "message": f"設定の書き込みに失敗しました: {err}",
                **_kde_desktop_session_state()}
    message = ("デスクトップセッションを空のセッションで開始する設定にしました"
               " (「確認を求める」のチェックを外し、「ログイン時」を「空のセッションで開始」に設定しました)。"
               "ログイン時の動作は次回のログインから反映されます。")
    return {"success": True, "message": message, **_kde_desktop_session_state()}


# --- 初期設定: Profile-sync-daemonとBpftuneを有効化 (CachyOS Hello の「チューニング」) ---
# Hello のチェックボックスと同じ状態にする: パッケージを導入しサービスを有効化する。
#   Profile-sync-daemon: パッケージ profile-sync-daemon、ユーザーサービス psd.service
#   Bpftune: パッケージ bpftune (無い場合は bpftune-git)、システムサービス bpftune.service
def _kde_user_session_env(username: str, home: str) -> str | None:
    """プライマリユーザーの user systemd 用の env 接頭辞を返す (取得できない場合は None)。"""
    try:
        uid = pwd.getpwnam(username).pw_uid
    except KeyError:
        return None
    runtime = f"/run/user/{uid}"
    return (
        f"env HOME={shlex.quote(home)} XDG_RUNTIME_DIR={shlex.quote(runtime)} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote('unix:path=' + runtime + '/bus')} "
    )


def _tuning_service_label(installed: bool, enabled: bool) -> str:
    if not installed:
        return "未導入"
    return "有効" if enabled else "無効"


async def _kde_psd_bpftune_state() -> dict:
    """Profile-sync-daemon と Bpftune の導入・有効状態を返す。"""
    username, home, _shell = get_primary_user()
    env_prefix = _kde_user_session_env(username, home) or ""
    psd_pkg, psd_enabled, bpftune_pkg, bpftune_git, bpftune_gaming, bpftune_enabled = await asyncio.gather(
        run_cmd("pacman -Q profile-sync-daemon >/dev/null 2>&1", timeout=10),
        run_cmd(_as_user_cmd(username, f"{env_prefix}systemctl --user is-enabled psd.service"),
                timeout=10, extra_env={"HOME": home}),
        run_cmd("pacman -Q bpftune >/dev/null 2>&1", timeout=10),
        run_cmd("pacman -Q bpftune-git >/dev/null 2>&1", timeout=10),
        run_cmd("pacman -Q bpftune-gaming >/dev/null 2>&1", timeout=10),
        run_cmd("systemctl is-enabled bpftune.service 2>/dev/null", timeout=10),
    )
    psd_installed = psd_pkg["returncode"] == 0
    psd_on = psd_installed and psd_enabled["stdout"].strip() == "enabled"
    bpftune_installed = any(
        r["returncode"] == 0 for r in (bpftune_pkg, bpftune_git, bpftune_gaming))
    bpftune_on = bpftune_installed and bpftune_enabled["stdout"].strip() == "enabled"
    enabled = psd_on and bpftune_on
    detail = (f"Profile-sync-daemon: {_tuning_service_label(psd_installed, psd_on)} / "
              f"Bpftune: {_tuning_service_label(bpftune_installed, bpftune_on)}")
    return {
        "enabled": enabled,
        "psd": {"installed": psd_installed, "enabled": psd_on},
        "bpftune": {"installed": bpftune_installed, "enabled": bpftune_on},
        "detail": detail,
    }


@app.get("/api/apps/kde-psd-bpftune")
async def kde_psd_bpftune_status():
    """Profile-sync-daemon / Bpftune の現在の状態を返す。"""
    return await _kde_psd_bpftune_state()


@app.post("/api/apps/kde-psd-bpftune")
async def kde_psd_bpftune_enable(req: Request):
    """Profile-sync-daemon と Bpftune を導入 (必要時) して有効化する。"""
    data = await _get_json(req)
    if not _as_bool(data.get("enable", True)):
        return {"success": False,
                "message": "この項目は「Profile-sync-daemonとBpftuneを有効化」有効化のみ対応しています。"
                           "無効化する場合はPC上で各サービスを停止してください。",
                **await _kde_psd_bpftune_state()}
    username, home, _shell = get_primary_user()
    state = await _kde_psd_bpftune_state()
    # 未導入のパッケージをインストールする (bpftune は提供パッケージが無い環境向けに -git を使う)
    to_install: list[str] = []
    if not state["psd"]["installed"]:
        to_install.append("profile-sync-daemon")
    if not state["bpftune"]["installed"]:
        to_install.append("bpftune-git")
    if to_install:
        r = await run_cmd(
            _sudo(f"pacman -S --noconfirm --needed {' '.join(to_install)}"), timeout=600)
        if r["returncode"] != 0:
            err = (r["stderr"] or r["stdout"]).strip()[-500:]
            return {"success": False,
                    "message": f"パッケージのインストールに失敗しました ({' '.join(to_install)}): {err}",
                    **await _kde_psd_bpftune_state()}
    start_failed: list[str] = []
    env_prefix = _kde_user_session_env(username, home)
    if env_prefix is None:
        return {"success": False, "message": f"ユーザー {username} が見つかりません。",
                **await _kde_psd_bpftune_state()}
    # Profile-sync-daemon を有効化して開始する (ユーザーサービス)
    r = await run_cmd(
        _as_user_cmd(username, f"{env_prefix}systemctl --user enable --now psd.service"),
        timeout=60, extra_env={"HOME": home})
    if r["returncode"] != 0:
        start_failed.append("Profile-sync-daemon")
    # Bpftune を有効化して開始する (システムサービス。起動失敗でも有効化自体は成立させる)
    r = await run_cmd(_sudo("systemctl enable bpftune.service"), timeout=60)
    if r["returncode"] != 0:
        start_failed.append("Bpftune")
    else:
        r = await run_cmd(_sudo("systemctl start bpftune.service"), timeout=60)
        if r["returncode"] != 0:
            start_failed.append("Bpftune")
    state = await _kde_psd_bpftune_state()
    if not state["enabled"]:
        return {"success": False,
                "message": "サービスの有効化に失敗しました "
                           f"({state['detail']})。systemctl の状態を確認してください。",
                **state}
    message = ("Profile-sync-daemonとBpftuneを有効化しました"
               " (両サービスを有効化し、開始を試みました)。")
    if start_failed:
        message += f" ただし {', '.join(start_failed)} の開始に失敗したため、次回の起動時に有効化されます。"
    return {"success": True, "message": message, **state}


# 9. cachy-UI Fleet Management (Tailnet-wide bulk management)
# ============================================================
# 個人情報などのデータは git ワークスペース外 (~/workspace/cachyui/cachyui-data) に保存する。
DATA_DIR = Path(get_primary_user()[1]) / "workspace" / "cachyui" / "cachyui-data"
FLEET_PINS_FILE = DATA_DIR / "cachyui_fleet_pins.json"
CACHYUI_SERVE_PORT = 3355
_SSL_UNVERIFIED = ssl._create_unverified_context()
_FQDN_RE = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
_TS_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


def _load_fleet_pins() -> list[dict]:
    """Load pinned cachy-UI hosts from cachyui_fleet_pins.json."""
    try:
        with open(FLEET_PINS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [p for p in data if isinstance(p, dict) and p.get("key")]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _save_fleet_pins(pins: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = FLEET_PINS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(pins, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FLEET_PINS_FILE)


def _fleet_pin_key(fqdn: str, ips: list[str]) -> str | None:
    """Stable key for a node: FQDN when available, otherwise Tailscale IP."""
    fqdn = (fqdn or "").strip().rstrip(".").lower()
    if fqdn:
        return fqdn
    for ip in ips or []:
        if _TS_IP_RE.match(str(ip)):
            return str(ip)
    return None


def _fetch_remote_system_info_sync(candidates: list[tuple[str, ssl.SSLContext | None]],
                                   timeout: float = 3.0) -> dict | None:
    """Try candidate URLs in order; return parsed /api/system/info JSON of first success."""
    for url, ctx in candidates:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cachyui-fleet"})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                if resp.status != 200:
                    continue
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            continue
    return None


async def _fetch_remote_system_info(fqdn: str, ips: list[str] | None = None,
                                    port: int = CACHYUI_SERVE_PORT) -> dict | None:
    candidates = []
    if fqdn:
        # LE cert issued for <host>.<tailnet>.ts.net is publicly trusted
        candidates.append((f"https://{fqdn}:{port}/api/system/info", None))
    for ip in (ips or []):
        if not _TS_IP_RE.match(str(ip)):
            continue
        # Fallback: direct Tailscale IP (cert is issued for the FQDN -> skip verify)
        candidates.append((f"https://{ip}:{port}/api/system/info", _SSL_UNVERIFIED))
    if not candidates:
        return None
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _fetch_remote_system_info_sync, candidates)


def _extract_fleet_info(info: dict | None) -> dict | None:
    """Pick the fields shown on the bulk-management page from /api/system/info."""
    if not isinstance(info, dict):
        return None
    cpu = info.get("cpu") or {}
    mem = info.get("memory") or {}
    disk = info.get("disk") or {}
    return {
        "cpu_percent": cpu.get("percent"),
        "cpu_temp": cpu.get("temp"),
        "mem_percent": mem.get("percent"),
        "mem_used": mem.get("used"),
        "mem_total": mem.get("total"),
        "disk_percent": disk.get("percent"),
        "disk_used": disk.get("used"),
        "disk_total": disk.get("total"),
        "os": info.get("os"),
        "uptime_seconds": info.get("uptime_seconds"),
        "reported_hostname": info.get("hostname"),
    }


def _fleet_node_from_ts_entry(entry: dict) -> dict | None:
    """Convert a tailscale status Self/Peer entry into a fleet node dict."""
    if not isinstance(entry, dict):
        return None
    dns = (entry.get("DNSName") or "").strip().rstrip(".")
    ips = [str(i) for i in (entry.get("TailscaleIPs") or [])]
    short = (entry.get("HostName") or "").strip() or (dns.split(".")[0] if dns else "")
    key = _fleet_pin_key(dns, ips)
    if not key:
        return None
    online = entry.get("Online")
    if entry.get("Self") is True:
        online = True
    return {
        "key": key,
        "hostname": short or key,
        "fqdn": dns,
        "ips": ips,
        "online": bool(online),
    }


async def _probe_fleet_node(node: dict, semaphore: asyncio.Semaphore) -> dict:
    """Probe one node's cachy-UI and collect its system info."""
    display_host = node["fqdn"] or (node["ips"][0] if node["ips"] else node["key"])
    out = {
        **node,
        "port": CACHYUI_SERVE_PORT,
        "url": f"https://{display_host}:{CACHYUI_SERVE_PORT}/",
        "reachable": False,
        "info": None,
    }
    raw = None
    async with semaphore:
        try:
            raw = await _fetch_remote_system_info(node.get("fqdn", ""), node.get("ips"))
        except Exception:
            raw = None
    if raw is not None:
        out["reachable"] = True
        out["info"] = _extract_fleet_info(raw)
    return out


async def _probe_pinned_nodes(pins: list[dict]) -> list[dict]:
    sem = asyncio.Semaphore(8)

    async def probe(pin: dict) -> dict:
        node = {
            "key": pin["key"],
            "hostname": pin.get("hostname") or pin["key"].split(".")[0],
            "fqdn": pin.get("fqdn", ""),
            "ips": pin.get("ips") or [],
            "online": True,
            "is_self": False,
        }
        return await _probe_fleet_node(node, sem)

    return list(await asyncio.gather(*[probe(p) for p in pins]))


@app.get("/api/fleet/detect")
async def fleet_detect():
    """Detect cachy-UI instances running in the Tailnet.

    Lists all online peers (plus this host), probes their cachy-UI
    (https://<node>:3355) and collects live stats from reachable ones.
    """
    ts = await run_cmd("tailscale status --json", timeout=10)
    if ts["returncode"] != 0:
        return {"success": False,
                "error": f"tailscale status の取得に失敗しました: {ts['stderr'].strip() or 'Tailscaleが利用できません'}"}
    try:
        data = json.loads(ts["stdout"])
    except json.JSONDecodeError:
        return {"success": False, "error": "tailscale status の解析に失敗しました"}

    nodes = []
    self_node = _fleet_node_from_ts_entry(data.get("Self") or {})
    if self_node:
        self_node["is_self"] = True
        nodes.append(self_node)
    for peer in (data.get("Peer") or {}).values():
        n = _fleet_node_from_ts_entry(peer)
        if n and n["online"]:
            nodes.append(n)

    pinned_keys = {p["key"] for p in _load_fleet_pins()}
    for n in nodes:
        n["pinned"] = n["key"] in pinned_keys

    sem = asyncio.Semaphore(8)
    results = list(await asyncio.gather(*[_probe_fleet_node(n, sem) for n in nodes]))
    results.sort(key=lambda r: (not r["reachable"], r["hostname"].lower()))
    running = sum(1 for r in results if r["reachable"])
    return {"success": True, "nodes": results, "count": running}


@app.get("/api/fleet/pins")
async def fleet_pins_list():
    """Return pinned cachy-UI hosts with live stats."""
    pins = _load_fleet_pins()
    results = await _probe_pinned_nodes(pins)
    order = {p["key"]: i for i, p in enumerate(pins)}
    results.sort(key=lambda r: order.get(r["key"], len(order)))
    return {"pins": results}


@app.post("/api/fleet/pin")
async def fleet_pins_add(req: Request):
    """Pin a detected cachy-UI host (persisted in cachyui_fleet_pins.json)."""
    data = await _get_json(req)
    fqdn = (data.get("fqdn") or "").strip().rstrip(".").lower()
    ips = [str(i) for i in (data.get("ips") or [])]
    key = _fleet_pin_key(fqdn, ips)
    if not key or (not fqdn and not any(_TS_IP_RE.match(i) for i in ips)):
        raise HTTPException(status_code=400, detail="fqdn or tailscale IP is required")

    hostname = (data.get("hostname") or "").strip() or key.split(".")[0]
    pins = _load_fleet_pins()
    if any(p["key"] == key for p in pins):
        return {"success": True, "message": "既にピン留めされています"}
    pins.append({"key": key, "fqdn": fqdn, "hostname": hostname,
                 "ips": [i for i in ips if _TS_IP_RE.match(i)]})
    _save_fleet_pins(pins)
    return {"success": True, "message": f"{hostname} をピン留めしました"}


@app.post("/api/fleet/unpin")
async def fleet_pins_remove(req: Request):
    """Unpin a cachy-UI host."""
    data = await _get_json(req)
    key = (data.get("key") or "").strip().rstrip(".").lower()
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    pins = _load_fleet_pins()
    remaining = [p for p in pins if p["key"] != key]
    if len(remaining) == len(pins):
        return {"success": True, "message": "ピン留めされていません"}
    _save_fleet_pins(remaining)
    return {"success": True, "message": "ピン留めを解除しました"}


# ============================================================
# Main HTML page
# ============================================================
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=3355,
        log_level="info",
    )
