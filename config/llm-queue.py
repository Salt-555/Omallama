#!/usr/bin/env python3
"""Per-client queueing gateway for the omallama LLM door.

Sits between the nginx door (:6969 public) and whatever backend serves
127.0.0.1:6969. Contract, from the client's chair:

  - A request is ACCEPTED, never rejected for concurrency. If the client's
    lane cap is reached the request WAITS here until one of that client's
    own in-flight requests finishes, then forwards. Hermes sees one slow
    request, not a 429.
  - If the backend is down (mode switch, watchdog restart, crash) a held
    request keeps waiting and is forwarded the moment it returns — reload
    windows ride out inside the connection.
  - Status reads (/health, /v1/models, /metrics, ...) bypass queueing:
    dashboards must never queue behind generation.

Lanes come from ~/.config/llama-server/llm-limits.json (the same state the
widget edits): {"default": N, "clients": {"ip": N}} — 0 = unlimited, and a
missing client uses `default`. The file is re-read on every request; edits
apply without touching this process.

Only loopback traffic reaches this listener (nginx forwards), so the
X-Forwarded-For header nginx sets is trusted for client identity.
"""
import asyncio
import json
import time
from pathlib import Path

from aiohttp import ClientConnectionError, ClientError, ClientSession, ClientTimeout, TCPConnector, web

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 6962
UPSTREAM = "http://127.0.0.1:6969"
STATE_FILE = Path.home() / ".config/llama-server/llm-limits.json"

LANE_WAIT_CAP_S = 900       # max time a request may wait for one of its client's lanes
ENGINE_UP_CAP_S = 900       # max time to hold a request while draining or reloading
CONNECT_RETRY_S = 2         # reconnect cadence while the engine is down
DRAIN_DEFAULT_TTL_S = 60.0  # fail-open lease if cardmode dies mid-switch
DRAIN_MAX_TTL_S = 300.0

# Paths that bypass queueing entirely (dashboards, model lists, health).
BYPASS_PREFIXES = ("/health", "/metrics", "/v1/models", "/models", "/props", "/v1/props", "/slots")
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}

_config = {"mtime": 0.0, "default": 0, "clients": {}}
_lanes = {}  # ip -> asyncio.Semaphore (value = lane count)
_stats = {"queued": 0, "by_ip": {}}  # requests held at this proxy (lane wait, drain hold, or engine-down hold)
_drain_open: asyncio.Event | None = None
_drain_until: float = 0.0


def _drain_gate() -> asyncio.Event:
    global _drain_open
    if _drain_open is None:
        _drain_open = asyncio.Event()
        _drain_open.set()
    return _drain_open


def drain_active() -> bool:
    global _drain_until
    ev = _drain_gate()
    if ev.is_set():
        return False
    if _drain_until > 0.0 and time.monotonic() >= _drain_until:
        print("llm-queue: drain lease expired — reopening gate", flush=True)
        _drain_until = 0.0
        ev.set()
        return False
    return True


def set_drain(on: bool, ttl: float = DRAIN_DEFAULT_TTL_S) -> bool:
    global _drain_until
    ev = _drain_gate()
    if on:
        ttl = max(5.0, min(DRAIN_MAX_TTL_S, float(ttl)))
        was_open = ev.is_set()
        _drain_until = time.monotonic() + ttl
        ev.clear()
        if was_open:
            print(f"llm-queue: drain gate CLOSED (ttl={ttl:.0f}s)", flush=True)
        return True
    was_closed = not ev.is_set()
    _drain_until = 0.0
    ev.set()
    if was_closed:
        print("llm-queue: drain gate OPEN", flush=True)
    return False


async def wait_drain_open(ip: str, path: str) -> web.StreamResponse | None:
    """Pause new requests while cardmode is draining/switching. Returns None
    once the gate opens, or a 503 response if ENGINE_UP_CAP_S is exceeded."""
    if not drain_active():
        return None
    ev = _drain_gate()
    deadline = time.monotonic() + ENGINE_UP_CAP_S
    stats_enter(ip)
    try:
        while drain_active():
            now = time.monotonic()
            if now >= deadline:
                print(f"llm-queue: {ip} {path}: drain/switch wait exceeded {ENGINE_UP_CAP_S}s", flush=True)
                return web.json_response(
                    {"error": {"message": "model switching — the turn will resume on retry"}},
                    status=503, headers={"Retry-After": "15"})
            rem_lease = max(0.1, _drain_until - now) if _drain_until > 0.0 else 1.0
            wait_s = min(rem_lease, max(0.1, deadline - now))
            try:
                await asyncio.wait_for(ev.wait(), timeout=wait_s)
            except TimeoutError:
                pass
        return None
    finally:
        stats_leave(ip)


def load_config() -> tuple[int, dict]:
    try:
        mtime = STATE_FILE.stat().st_mtime
    except FileNotFoundError:
        if _config["mtime"] != 0.0:
            _config["default"] = 0
            _config["clients"] = {}
            _config["mtime"] = 0.0
        return _config["default"], _config["clients"]
    except OSError:
        mtime = 0.0
    if mtime != _config["mtime"]:
        try:
            raw = json.loads(STATE_FILE.read_text())
            _config["default"] = int(raw.get("default") or 0)
            _config["clients"] = {k: int(v) for k, v in (raw.get("clients") or {}).items()}
            _config["mtime"] = mtime
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"llm-queue: bad state file, keeping previous lanes: {e}", flush=True)
    return _config["default"], _config["clients"]


def lane_for(ip: str) -> int:
    """0 = unlimited. Loopback is the box itself (local Hermes, probes)."""
    if ip in ("127.0.0.1", "::1"):
        return 0
    default, clients = load_config()
    return clients.get(ip, default)


def client_ip(request: web.Request) -> str:
    xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if xff:
        return xff
    peer = request.transport.get_extra_info("peername") if request.transport else None
    return peer[0] if peer and peer[0] else "unknown"


def stats_enter(ip: str) -> None:
    _stats["queued"] += 1
    _stats["by_ip"][ip] = _stats["by_ip"].get(ip, 0) + 1


def stats_leave(ip: str) -> None:
    _stats["queued"] = max(0, _stats["queued"] - 1)
    left = _stats["by_ip"].get(ip, 1) - 1
    if left > 0:
        _stats["by_ip"][ip] = left
    else:
        _stats["by_ip"].pop(ip, None)


async def get_lane_sem(ip: str, lanes: int) -> asyncio.Semaphore:
    sem = _lanes.get(ip)
    if sem is None or getattr(sem, "lanes", None) != lanes:
        sem = asyncio.Semaphore(lanes)
        sem.lanes = lanes
        _lanes[ip] = sem
    return sem


def client_headers(request: web.Request) -> dict:
    out = {}
    for k, v in request.headers.items():
        if k.lower() in HOP_BY_HOP or k.lower() in ("x-forwarded-for", "host"):
            continue
        out[k] = v
    return out


def upstream_headers(resp_status_headers) -> dict:
    out = {}
    for k, v in resp_status_headers.items():
        if k.lower() in HOP_BY_HOP:
            continue
        out[k] = v
    return out


async def forward(request: web.Request, session: ClientSession, ip: str = "") -> web.StreamResponse:
    body = await request.read()
    path = request.rel_url.path_qs
    # total=None: generation may legitimately run for hours. sock_read is a
    # true-silence bound — an hour with not one byte from the engine means it
    # is wedged (real inter-chunk gaps on this box are seconds), and that
    # should fail loudly instead of holding a lane forever.
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=3600)

    deadline = time.monotonic() + ENGINE_UP_CAP_S
    held = False
    while True:
        try:
            upstream = await session.request(
                request.method, UPSTREAM + path,
                data=body if body else None,
                headers=client_headers(request),
                timeout=timeout,
            )
            if held:
                stats_leave(ip)
                held = False
            break
        except (OSError, ClientConnectionError, asyncio.TimeoutError) as e:
            if not held:
                held = True
                stats_enter(ip)  # held at the proxy while the engine is down
            if time.monotonic() >= deadline:
                print(f"llm-queue: {ip} {path}: engine still down after {ENGINE_UP_CAP_S}s", flush=True)
                stats_leave(ip)
                return web.json_response(
                    {"error": {"message": "model reloading — the turn will resume on retry"}},
                    status=503, headers={"Retry-After": "15"})
            if time.monotonic() % 10 < CONNECT_RETRY_S:  # log ~every 5th retry
                print(f"llm-queue: holding {ip} {path} (engine down: {type(e).__name__})", flush=True)
            await asyncio.sleep(CONNECT_RETRY_S)
        except BaseException:
            # CancelledError (handler_cancellation: the client walked away)
            # or anything else leaving this loop must not strand the hold's
            # stats_enter — /__queue_stats would drift +1 forever per abort.
            if held:
                stats_leave(ip)
            raise

    resp = web.StreamResponse(status=upstream.status, headers=upstream_headers(upstream.headers))
    try:
        # prepare INSIDE the try: a client that died before headers raises here,
        # and the upstream connection must still be released in the finally.
        await resp.prepare(request)
        async for chunk in upstream.content.iter_any():
            await resp.write(chunk)
        await resp.write_eof()
    except (OSError, ClientError) as e:  # ClientError covers ClientPayloadError
        print(f"llm-queue: {ip} {path}: stream ended: {type(e).__name__}", flush=True)
        if not resp.prepared:  # nothing sent yet — a short error is better than silence
            return web.json_response({"error": {"message": f"upstream stream failed: {e}"}}, status=502)
    finally:
        upstream.release()
    return resp


async def handle(request: web.Request) -> web.StreamResponse:
    ip = client_ip(request)
    path = request.rel_url.path

    # Local-only stats for the widget's queue line (this listener is
    # loopback-only, so anything reaching it from the box itself is the box).
    # But the door's location / forwards EVERY path with X-Forwarded-For set,
    # so a request here WITH that header arrived through the door — a remote
    # peer must not read per-IP queue depth. Only answer header-free locals.
    if path == "/__queue_stats":
        if request.headers.get("X-Forwarded-For"):
            return web.json_response({"error": {"message": "not found"}}, status=404)
        return web.json_response({**_stats, "draining": drain_active()})

    # Local-only drain gate driven by cardmode.py during mode switches: holds
    # new generation requests until the switch finishes while letting in-flight
    # requests drain and status routes bypass.
    if path == "/__drain":
        if request.headers.get("X-Forwarded-For"):
            return web.json_response({"error": {"message": "not found"}}, status=404)
        on_raw = request.query.get("on", "")
        if on_raw not in ("0", "1", "true", "false"):
            return web.json_response({"draining": drain_active()})
        on = on_raw in ("1", "true")
        try:
            ttl = float(request.query.get("ttl", DRAIN_DEFAULT_TTL_S))
        except ValueError:
            ttl = DRAIN_DEFAULT_TTL_S
        draining = set_drain(on, ttl)
        return web.json_response({"draining": draining})

    session = request.app["session"]
    if any(path == p or path.startswith(p + "/") for p in BYPASS_PREFIXES):
        return await forward(request, session, ip)

    # Pause before taking a lane if cardmode is already draining/switching.
    denied = await wait_drain_open(ip, path)
    if denied is not None:
        return denied

    lanes = lane_for(ip)
    started = time.monotonic()
    if lanes > 0:
        sem = await get_lane_sem(ip, lanes)
        waited = None
        try:
            async with asyncio.timeout(LANE_WAIT_CAP_S):
                stats_enter(ip)
                await sem.acquire()
        except TimeoutError:
            stats_leave(ip)
            print(f"llm-queue: {ip} {path}: lane wait exceeded {LANE_WAIT_CAP_S}s", flush=True)
            return web.json_response(
                {"error": {"message": "queue wait exceeded — retrying is safe"}},
                status=503, headers={"Retry-After": "30"})
        except BaseException:
            # handler_cancellation=True: a dead client's queued request is
            # cancelled at acquire and never starts a ghost generation.
            stats_leave(ip)
            raise
        stats_leave(ip)  # no longer queued: it is forwarding now
        waited = time.monotonic() - started
        if waited > 0.05:
            print(f"llm-queue: {ip} {path}: queued {waited:.1f}s for a lane", flush=True)
        try:
            # Re-check after acquiring a lane in case drain engaged while queued.
            denied = await wait_drain_open(ip, path)
            if denied is not None:
                return denied
            return await forward(request, session, ip)
        finally:
            sem.release()
    else:
        return await forward(request, session, ip)


async def _on_startup(app: web.Application) -> None:
    app["session"] = ClientSession(connector=TCPConnector(limit=0))


async def _on_cleanup(app: web.Application) -> None:
    session = app.get("session")
    if session is not None:
        await session.close()


def main() -> None:
    app = web.Application(client_max_size=1024 ** 3)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_route("*", "/{tail:.*}", handle)
    print(f"llm-queue: listening on {LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM}", flush=True)
    # handler_cancellation lives on the runner (run_app kwarg), NOT on
    # web.Application, on the aiohttp 3.14.x this box runs.
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT, print=None, access_log=None,
                handler_cancellation=True)


if __name__ == "__main__":
    main()
