#!/usr/bin/env python3
"""Engine-aware fair queueing gateway for the omallama LLM door.

Sits between the nginx door (<external>:6969) and whatever backend serves
127.0.0.1:6969. Local loopback traffic talks directly to 127.0.0.1:6969;
this gateway watches the engine's /slots endpoint to account for direct
local occupancy so external clients never spill into the engine's blind FIFO.

Contract, from the client's chair:
  - A request is ACCEPTED, never rejected for concurrency. When all engine
    lanes are busy, requests wait here in a single cross-client fair queue.
  - Per-client lane numbers in ~/.config/llama-server/llm-limits.json act as
    SOFT CAPS (work-conserving weighted fair queuing):
      * Under contention, clients below their soft cap go strictly before
        clients bursting above their cap. Among peers, the client with the
        lowest (active_lanes / weight, virtual_time) gets the next free lane.
      * When engine lanes are idle, any client may burst into empty lanes
        rather than sitting throttled while GPU lanes go unused.
      * Within a single client IP, requests stay FIFO (preserves turn order
        and KV-cache prefix reuse).
      * 0 = unlimited (never treated as over-cap; high weight).
  - If the backend is down (mode switch, watchdog restart, crash), generation
    requests ride out the reload inside the connection and are dispatched in
    fair order once the engine returns.
  - Status reads (/health, /v1/models, /metrics, /props, /slots) bypass
    queuing and fail fast with 503 if the engine is down.

Only loopback traffic reaches this listener (nginx forwards), so the
X-Forwarded-For header nginx sets is trusted for client identity.
"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
import json
import time
from pathlib import Path

from aiohttp import ClientConnectionError, ClientError, ClientSession, ClientTimeout, TCPConnector, web

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 6962
UPSTREAM = "http://127.0.0.1:6969"
STATE_FILE = Path.home() / ".config/llama-server/llm-limits.json"
MODEL_FILE = Path.home() / ".config/llama-server/model.json"

LANE_WAIT_CAP_S = 900       # max time a request may wait in the fair queue
ENGINE_UP_CAP_S = 900       # max time to hold a generation request while reloading
CONNECT_RETRY_S = 2         # reconnect cadence while the engine is down
DRAIN_DEFAULT_TTL_S = 60.0  # fail-open lease if cardmode dies mid-switch
DRAIN_MAX_TTL_S = 300.0
DEFAULT_ENGINE_LANES = 4    # fallback if neither /slots nor model.json reports lanes
SLOTS_TTL_S = 0.5           # refresh cadence for direct-loopback /slots probe
SLOTS_POLL_S = 0.5          # poll interval while waiting on local-direct lanes

# Paths that bypass queueing entirely (dashboards, model lists, health).
BYPASS_PREFIXES = ("/health", "/metrics", "/v1/models", "/models", "/props", "/v1/props", "/slots")
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authenticate", "proxy-authorization"}

_config = {"mtime": 0.0, "default": 0, "clients": {}}
_model_cfg = {"mtime": 0.0, "lanes": DEFAULT_ENGINE_LANES}
_stats = {"queued": 0, "by_ip": {}}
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
        _scheduler.dispatch()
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
    # Wake waiting requests in fair order (not a thundering herd).
    _scheduler.dispatch()
    return False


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


def load_model_lanes() -> int:
    """Declared engine lane count from model.json (cached by mtime)."""
    try:
        mtime = MODEL_FILE.stat().st_mtime
    except OSError:
        return _model_cfg["lanes"]
    if mtime != _model_cfg["mtime"]:
        try:
            raw = json.loads(MODEL_FILE.read_text())
            for k in ("max_running", "parallel", "n_parallel", "max_running_requests"):
                v = raw.get(k)
                if v is not None and int(v) >= 1:
                    _model_cfg["lanes"] = int(v)
                    break
            _model_cfg["mtime"] = mtime
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return _model_cfg["lanes"]


def lane_for(ip: str) -> int:
    """Soft cap / weight for ip. 0 = unlimited."""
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


def parse_slots_payload(payload) -> tuple[int, int] | None:
    """Parse /slots JSON into (active_count, total_slots), or None if unknown."""
    if isinstance(payload, list):
        total = len(payload)
        if total == 0:
            return None
        active = 0
        for s in payload:
            if not isinstance(s, dict):
                continue
            if s.get("is_processing") is True:
                active += 1
            elif s.get("is_processing") is None and s.get("state") not in (None, "idle", "free"):
                active += 1
        return active, total
    if isinstance(payload, dict):
        if isinstance(payload.get("slots"), list):
            return parse_slots_payload(payload["slots"])
        if "active" in payload:
            try:
                active = int(payload["active"])
                total = int(payload.get("total") or payload.get("max_running") or load_model_lanes())
                return max(0, active), max(1, total)
            except (TypeError, ValueError):
                return None
    return None


@dataclass
class _Waiter:
    ip: str
    enqueued_at: float
    event: asyncio.Event = field(default_factory=asyncio.Event)
    granted: bool = False


class FairScheduler:
    """Work-conserving Weighted Fair Queuing scheduler with soft per-client caps.

    Keeps total engine occupancy <= engine_lanes (accounting for direct loopback
    traffic observed on /slots) so all contention is ordered here by client
    fairness instead of spilling into the engine's blind FIFO.
    """

    def __init__(self) -> None:
        self.queues: dict[str, deque[_Waiter]] = {}
        self.active_by_ip: dict[str, int] = {}
        self.in_flight: int = 0
        self.vtime: dict[str, float] = {}
        self.global_vtime: float = 0.0
        self.engine_lanes: int = DEFAULT_ENGINE_LANES
        self.local_direct: int = 0
        self._last_slots_at: float = 0.0
        self._slots_busy: bool = False

    def reset(self) -> None:
        self.queues.clear()
        self.active_by_ip.clear()
        self.in_flight = 0
        self.vtime.clear()
        self.global_vtime = 0.0
        self.engine_lanes = load_model_lanes()
        self.local_direct = 0
        self._last_slots_at = 0.0

    def _weight(self, ip: str, cap: int) -> float:
        if cap > 0:
            return float(cap)
        return float(max(self.engine_lanes, 4))

    def _client_key(self, ip: str) -> tuple[int, float, float, float]:
        cap = lane_for(ip)
        active = self.active_by_ip.get(ip, 0)
        over_cap = 1 if (cap > 0 and active >= cap) else 0
        weight = self._weight(ip, cap)
        share = active / weight
        vt = self.vtime.get(ip, self.global_vtime)
        head = self.queues[ip][0].enqueued_at
        return (over_cap, share, vt, head)

    def _available_slots(self) -> int:
        # Refresh declared lanes from model.json (cheap mtime check) if /slots
        # hasn't overridden it recently.
        if time.monotonic() - self._last_slots_at > 5.0:
            self.engine_lanes = load_model_lanes()
        return max(0, self.engine_lanes - self.local_direct)

    def _has_waiters(self) -> bool:
        return any(bool(q) for q in self.queues.values())

    def _advance_global_vtime(self) -> None:
        live = [
            self.vtime.get(ip, self.global_vtime)
            for ip in set(self.active_by_ip) | set(self.queues)
            if self.active_by_ip.get(ip, 0) > 0 or bool(self.queues.get(ip))
        ]
        if live:
            self.global_vtime = max(self.global_vtime, min(live))

    def dispatch(self) -> int:
        """Grant free lanes to waiting clients in fair order. Returns count granted."""
        if drain_active():
            return 0
        granted = 0
        cap_slots = self._available_slots()
        while self.in_flight < cap_slots and self._has_waiters():
            candidates = [ip for ip, q in self.queues.items() if q]
            if not candidates:
                break
            best_ip = min(candidates, key=self._client_key)
            q = self.queues[best_ip]
            waiter = q.popleft()
            if not q:
                del self.queues[best_ip]
            waiter.granted = True
            self.in_flight += 1
            self.active_by_ip[best_ip] = self.active_by_ip.get(best_ip, 0) + 1
            stats_leave(best_ip)
            waiter.event.set()
            granted += 1
        return granted

    async def refresh_slots(self, session: ClientSession | None, force: bool = False) -> None:
        """Best-effort /slots read to observe direct loopback traffic on :6969."""
        if session is None or self._slots_busy:
            return
        now = time.monotonic()
        if not force and (now - self._last_slots_at) < SLOTS_TTL_S:
            return
        self._slots_busy = True
        try:
            async with session.get(
                UPSTREAM + "/slots",
                timeout=ClientTimeout(total=1.0, sock_connect=0.5, sock_read=1.0),
            ) as r:
                if r.status == 200:
                    data = await r.json()
                    parsed = parse_slots_payload(data)
                    if parsed is not None:
                        engine_active, total = parsed
                        self.engine_lanes = max(1, total)
                        self.local_direct = max(0, engine_active - self.in_flight)
                        self._last_slots_at = time.monotonic()
                        return
        except Exception:
            # Fail open on /slots unavailability so backends without /slots
            # (or transient startup states) never deadlock the queue.
            self.local_direct = 0
            self.engine_lanes = load_model_lanes()
            self._last_slots_at = time.monotonic()
        finally:
            self._slots_busy = False

    async def acquire(self, ip: str, session: ClientSession | None = None,
                      timeout_s: float = LANE_WAIT_CAP_S) -> float:
        """Wait for a fair lane grant. Returns seconds spent waiting."""
        started = time.monotonic()
        # Refresh /slots before admitting so we respect direct local usage.
        await self.refresh_slots(session)

        # Prevent an idle client from hoarding unbounded virtual-time credit.
        if self.active_by_ip.get(ip, 0) == 0 and not self.queues.get(ip):
            self.vtime[ip] = max(self.vtime.get(ip, 0.0), self.global_vtime)

        waiter = _Waiter(ip=ip, enqueued_at=started)
        self.queues.setdefault(ip, deque()).append(waiter)
        stats_enter(ip)
        self.dispatch()

        if waiter.granted:
            return time.monotonic() - started

        deadline = started + timeout_s
        try:
            while not waiter.granted:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError
                # Poll /slots periodically while waiting in case direct loopback
                # traffic freed a lane or a drain lease expired.
                step = min(rem, SLOTS_POLL_S)
                try:
                    await asyncio.wait_for(waiter.event.wait(), timeout=step)
                except TimeoutError:
                    if not waiter.granted:
                        await self.refresh_slots(session, force=True)
                        self.dispatch()
            return time.monotonic() - started
        except BaseException:
            if waiter.granted:
                # Granted on the exact tick we were cancelled/timed out:
                # return the lane immediately so it never leaks.
                self.release(ip, 0.0)
            else:
                q = self.queues.get(ip)
                if q:
                    try:
                        q.remove(waiter)
                    except ValueError:
                        pass
                    if not q:
                        del self.queues[ip]
                stats_leave(ip)
            raise

    def release(self, ip: str, duration_s: float) -> None:
        """Return a lane, charge weighted virtual time, and dispatch next."""
        self.in_flight = max(0, self.in_flight - 1)
        left = self.active_by_ip.get(ip, 1) - 1
        if left > 0:
            self.active_by_ip[ip] = left
        else:
            self.active_by_ip.pop(ip, None)

        if duration_s > 0.0:
            cap = lane_for(ip)
            weight = self._weight(ip, cap)
            self.vtime[ip] = max(self.vtime.get(ip, 0.0), self.global_vtime) + (duration_s / weight)
        self._advance_global_vtime()
        self.dispatch()


_scheduler = FairScheduler()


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


async def forward(request: web.Request, session: ClientSession, ip: str = "",
                  hold_on_down: bool = True) -> web.StreamResponse:
    body = await request.read()
    path = request.rel_url.path_qs
    if not hold_on_down:
        # Status/health routes fail fast: never hold for 15 minutes or pollute _stats.
        timeout = ClientTimeout(total=30, sock_connect=5, sock_read=30)
        try:
            upstream = await session.request(
                request.method, UPSTREAM + path,
                data=body if body else None,
                headers=client_headers(request),
                timeout=timeout,
            )
        except (OSError, ClientConnectionError, asyncio.TimeoutError):
            return web.json_response(
                {"error": {"message": "engine unavailable"}},
                status=503, headers={"Retry-After": "5"})
    else:
        # total=None: generation may legitimately run for hours. sock_read is a
        # true-silence bound — an hour with not one byte from the engine means it
        # is wedged.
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
                    stats_enter(ip)
                if time.monotonic() >= deadline:
                    print(f"llm-queue: {ip} {path}: engine still down after {ENGINE_UP_CAP_S}s", flush=True)
                    stats_leave(ip)
                    return web.json_response(
                        {"error": {"message": "model reloading — the turn will resume on retry"}},
                        status=503, headers={"Retry-After": "15"})
                if time.monotonic() % 10 < CONNECT_RETRY_S:
                    print(f"llm-queue: holding {ip} {path} (engine down: {type(e).__name__})", flush=True)
                await asyncio.sleep(CONNECT_RETRY_S)
            except BaseException:
                if held:
                    stats_leave(ip)
                raise

    resp = web.StreamResponse(status=upstream.status, headers=upstream_headers(upstream.headers))
    try:
        await resp.prepare(request)
        async for chunk in upstream.content.iter_any():
            await resp.write(chunk)
        await resp.write_eof()
    except (OSError, ClientError) as e:
        print(f"llm-queue: {ip} {path}: stream ended: {type(e).__name__}", flush=True)
        if not resp.prepared:
            return web.json_response({"error": {"message": f"upstream stream failed: {e}"}}, status=502)
    finally:
        upstream.release()
    return resp


async def handle(request: web.Request) -> web.StreamResponse:
    ip = client_ip(request)
    path = request.rel_url.path

    # Local-only stats (reject anything forwarded through the external door).
    if path == "/__queue_stats":
        if request.headers.get("X-Forwarded-For"):
            return web.json_response({"error": {"message": "not found"}}, status=404)
        return web.json_response({
            **_stats,
            "draining": drain_active(),
            "in_flight": _scheduler.in_flight,
            "engine_lanes": _scheduler.engine_lanes,
            "local_direct": _scheduler.local_direct,
            "active_by_ip": dict(_scheduler.active_by_ip),
        })

    # Local-only drain gate driven by cardmode.py during mode switches.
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
        return await forward(request, session, ip, hold_on_down=False)

    # All generation requests pass through the engine-aware fair scheduler
    # (which also respects the drain gate and dispatches in fair order when
    # the gate reopens).
    try:
        waited = await _scheduler.acquire(ip, session=session, timeout_s=LANE_WAIT_CAP_S)
    except TimeoutError:
        print(f"llm-queue: {ip} {path}: queue wait exceeded {LANE_WAIT_CAP_S}s", flush=True)
        return web.json_response(
            {"error": {"message": "queue wait exceeded — retrying is safe"}},
            status=503, headers={"Retry-After": "30"})

    if waited > 0.05:
        print(f"llm-queue: {ip} {path}: queued {waited:.1f}s for a lane", flush=True)

    run_started = time.monotonic()
    try:
        return await forward(request, session, ip, hold_on_down=True)
    finally:
        _scheduler.release(ip, time.monotonic() - run_started)


async def _on_startup(app: web.Application) -> None:
    app["session"] = ClientSession(connector=TCPConnector(limit=0))
    _scheduler.engine_lanes = load_model_lanes()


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
    web.run_app(app, host=LISTEN_HOST, port=LISTEN_PORT, print=None, access_log=None,
                handler_cancellation=True)


if __name__ == "__main__":
    main()
