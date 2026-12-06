"""Tests for config/llm-queue.py's FairScheduler (soft caps + WFQ + loopback awareness)."""
import asyncio
import importlib.util
import json
from pathlib import Path
import time

import pytest


def _load_queue_module():
    path = Path(__file__).resolve().parents[2] / "config" / "llm-queue.py"
    spec = importlib.util.spec_from_file_location("llm_queue_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_mod(tmp_path, limits: dict, model_lanes: int = 3):
    mod = _load_queue_module()
    state = tmp_path / "llm-limits.json"
    state.write_text(json.dumps(limits))
    model = tmp_path / "model.json"
    model.write_text(json.dumps({"name": "TestModel", "parallel": model_lanes}))
    mod.STATE_FILE = state
    mod.MODEL_FILE = model
    mod._config["mtime"] = 0.0
    mod._model_cfg["mtime"] = 0.0
    mod._stats["queued"] = 0
    mod._stats["by_ip"].clear()
    mod._drain_open = None
    mod._drain_until = 0.0
    mod._scheduler.reset()
    mod._scheduler.engine_lanes = model_lanes
    mod._scheduler._last_slots_at = time.monotonic()
    return mod


def test_soft_cap_allows_work_conserving_burst_when_idle(tmp_path):
    """A client with soft cap 1 can burst into all 3 idle lanes when alone."""
    mod = _setup_mod(tmp_path, {"default": 1, "clients": {"10.0.0.1": 1}}, model_lanes=3)

    async def scenario():
        for _ in range(3):
            w = await mod._scheduler.acquire("10.0.0.1", session=None, timeout_s=1.0)
            assert w < 0.05
        assert mod._scheduler.in_flight == 3
        assert mod._scheduler.active_by_ip["10.0.0.1"] == 3
        # 4th request must wait (global engine capacity = 3)
        t4 = asyncio.create_task(mod._scheduler.acquire("10.0.0.1", session=None, timeout_s=1.0))
        await asyncio.sleep(0.02)
        assert not t4.done()
        assert mod._stats["queued"] == 1
        mod._scheduler.release("10.0.0.1", 1.0)
        await t4
        assert mod._scheduler.in_flight == 3
        for _ in range(3):
            mod._scheduler.release("10.0.0.1", 1.0)
        assert mod._scheduler.in_flight == 0
        assert mod._stats["queued"] == 0

    asyncio.run(scenario())


def test_quiet_client_jumps_ahead_of_bursting_client_on_next_free_lane(tmp_path):
    """Client A (cap=1) bursts to 3/3 lanes and queues 2 more. Client B (cap=1)
    arrives later with 0 active. When a lane frees, B MUST get it before A's backlog."""
    mod = _setup_mod(
        tmp_path,
        {"default": 1, "clients": {"10.0.0.1": 1, "10.0.0.2": 1}},
        model_lanes=3,
    )

    async def scenario():
        for _ in range(3):
            await mod._scheduler.acquire("10.0.0.1", session=None, timeout_s=1.0)
        order = []

        async def run_req(ip, tag):
            await mod._scheduler.acquire(ip, session=None, timeout_s=2.0)
            order.append(tag)

        ta1 = asyncio.create_task(run_req("10.0.0.1", "A4"))
        ta2 = asyncio.create_task(run_req("10.0.0.1", "A5"))
        await asyncio.sleep(0.01)
        tb1 = asyncio.create_task(run_req("10.0.0.2", "B1"))
        await asyncio.sleep(0.01)
        assert mod._stats["queued"] == 3

        # Free one lane -> B1 must win over A4 and A5
        mod._scheduler.release("10.0.0.1", 5.0)
        await asyncio.sleep(0.02)
        assert order == ["B1"]

        # Free remaining lanes -> A4 then A5 (FIFO within A)
        mod._scheduler.release("10.0.0.1", 5.0)
        mod._scheduler.release("10.0.0.1", 5.0)
        await asyncio.gather(ta1, ta2, tb1)
        assert order == ["B1", "A4", "A5"]

    asyncio.run(scenario())


def test_virtual_time_breaks_ties_in_favor_of_less_used_client(tmp_path):
    """If both clients have 0 active lanes, the one with fewer recent lane-seconds
    gets the freed lane first."""
    mod = _setup_mod(
        tmp_path,
        {"default": 1, "clients": {"10.0.0.1": 1, "10.0.0.2": 1, "10.0.0.3": 1}},
        model_lanes=1,
    )

    async def scenario():
        # Client A uses 20s of GPU time; Client B uses 1s
        await mod._scheduler.acquire("10.0.0.1", session=None)
        mod._scheduler.release("10.0.0.1", 20.0)
        await mod._scheduler.acquire("10.0.0.2", session=None)
        mod._scheduler.release("10.0.0.2", 1.0)

        # Client C holds the single lane while A (queued first) and B wait
        await mod._scheduler.acquire("10.0.0.3", session=None)
        order = []

        async def run_req(ip, tag):
            await mod._scheduler.acquire(ip, session=None, timeout_s=2.0)
            order.append(tag)
            mod._scheduler.release(ip, 0.5)

        ta = asyncio.create_task(run_req("10.0.0.1", "A"))
        await asyncio.sleep(0.01)
        tb = asyncio.create_task(run_req("10.0.0.2", "B"))
        await asyncio.sleep(0.01)

        mod._scheduler.release("10.0.0.3", 1.0)
        await asyncio.gather(ta, tb)
        assert order == ["B", "A"]

    asyncio.run(scenario())


def test_local_direct_occupancy_reduces_available_proxy_slots(tmp_path):
    """If local loopback occupies 2 of 3 lanes directly on :6969, the proxy only
    admits 1 external request until local_direct drops."""
    mod = _setup_mod(tmp_path, {"default": 1, "clients": {}}, model_lanes=3)
    mod._scheduler.local_direct = 2

    async def scenario():
        await mod._scheduler.acquire("10.0.0.1", session=None, timeout_s=1.0)
        assert mod._scheduler.in_flight == 1
        t2 = asyncio.create_task(mod._scheduler.acquire("10.0.0.2", session=None, timeout_s=1.0))
        await asyncio.sleep(0.02)
        assert not t2.done()
        # Local finishes 1 turn -> dispatch wakes t2
        mod._scheduler.local_direct = 1
        mod._scheduler.dispatch()
        await t2
        assert mod._scheduler.in_flight == 2

    asyncio.run(scenario())


def test_cancelled_waiter_cleans_up_stats_and_never_leaks_lanes(tmp_path):
    mod = _setup_mod(tmp_path, {"default": 1, "clients": {}}, model_lanes=1)

    async def scenario():
        await mod._scheduler.acquire("10.0.0.1", session=None)
        t2 = asyncio.create_task(mod._scheduler.acquire("10.0.0.2", session=None, timeout_s=5.0))
        await asyncio.sleep(0.02)
        assert mod._stats["queued"] == 1
        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        assert mod._stats["queued"] == 0
        assert "10.0.0.2" not in mod._stats["by_ip"]
        mod._scheduler.release("10.0.0.1", 1.0)
        assert mod._scheduler.in_flight == 0

    asyncio.run(scenario())


def test_drain_gate_holds_and_dispatches_in_fair_order_on_reopen(tmp_path):
    mod = _setup_mod(
        tmp_path,
        {"default": 1, "clients": {"10.0.0.1": 1, "10.0.0.2": 1}},
        model_lanes=1,
    )

    async def scenario():
        mod.set_drain(True, ttl=30.0)
        order = []

        async def run_req(ip, tag):
            await mod._scheduler.acquire(ip, session=None, timeout_s=2.0)
            order.append(tag)
            mod._scheduler.release(ip, 1.0)

        # A queues 2 requests, then B queues 1
        t1 = asyncio.create_task(run_req("10.0.0.1", "A1"))
        t2 = asyncio.create_task(run_req("10.0.0.1", "A2"))
        await asyncio.sleep(0.01)
        t3 = asyncio.create_task(run_req("10.0.0.2", "B1"))
        await asyncio.sleep(0.02)
        assert order == []
        assert mod._stats["queued"] == 3

        # Reopen drain -> A1 (earliest), then B1 (fairness before A2!), then A2
        mod.set_drain(False)
        await asyncio.gather(t1, t2, t3)
        assert order == ["A1", "B1", "A2"]
        assert mod._stats["queued"] == 0

    asyncio.run(scenario())


def test_parse_slots_payload_handles_basalt_and_llamacpp_shapes(tmp_path):
    mod = _load_queue_module()
    assert mod.parse_slots_payload([
        {"id": 0, "is_processing": True},
        {"id": 1, "is_processing": False},
        {"id": 2, "is_processing": False},
    ]) == (1, 3)
    assert mod.parse_slots_payload({"active": 2, "total": 4}) == (2, 4)
    assert mod.parse_slots_payload([]) is None
    assert mod.parse_slots_payload("garbage") is None
