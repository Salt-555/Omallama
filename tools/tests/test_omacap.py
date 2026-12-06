# Lane-VRAM-budget tests for tools/omacap.py.
# The import path is provided by tools/tests/conftest.py.
# No test here touches the network: every wire read goes through a
# monkeypatched omabench._get_json_or_text.
import ast
import copy
import json
import os
import sys

import omabench
import omacap
import pytest

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

# Verbatim from /metrics on this box: basalt 0.5.5, RTX PRO 6000 Blackwell 96G,
# model 'Flash-Next NVFP4-DQ6_K (Basalt, eGPU)', ctx 262144, kv int8, 4 booted
# slots. The arithmetic in these tests is only worth having because these
# numbers are measurements, not examples.
REAL = {
    "engine": {
        "model": "ALLMIND",
        "max_context": 262144,
        "context": 262144,
        "kv": "int8",
        "batch_slots": 4,
        "vram_free_mib": 23836,
        "arena_mib": 23353,
        "expert_cache_mib": 64806,
        "elastic_kv_ceiling": 1048576,
        "quant": "NVFP4",
        "ram_experts_mib": 23353,
    },
    "live": {"state": "idle", "slots": {"total": 4, "active": 0,
                                        "queue_depth": 0}},
    "hardware": {"gpus": [{
        "index": 0,
        "mem_used": 84910473216,
        "mem_total": 102641958912,
        "vram_parts": {"experts": 67954016256, "kv": 7532969984,
                       "other": 9423486976},
    }]},
    "hardware_static": {"gpus": [{
        "name": "NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition"}]},
}

# The measured derived facts, spelled out so a wrong constant fails loudly
# instead of agreeing with a wrong formula.
KV_PARTITION = 7532969984
PER_LANE = 1883242496               # 7532969984 // 4
NVIDIA_FREE = 102641958912 - 84910473216      # 17731485696, ~16.51 GiB
ENGINE_FREE = 23836 * 1024 * 1024             # ~23.28 GiB, the optimistic view
BOOTED = 4
FIT = NVIDIA_FREE // PER_LANE + BOOTED        # 9 + 4 = 13


def metrics():
    return copy.deepcopy(REAL)


# ---- the shape these numbers came in ------------------------------------

def test_the_kv_pool_is_sized_full_context_per_lane():
    """The one relationship that makes partition//slots the right price: the
    engine's elastic KV ceiling is slots * max_context, so every booted lane
    already owns a full-context budget."""
    eng = REAL["engine"]
    assert eng["elastic_kv_ceiling"] == eng["batch_slots"] * eng["max_context"]


# ---- kv_per_lane_bytes ---------------------------------------------------

def test_kv_per_lane_bytes_reproduces_the_measured_price():
    assert omacap.kv_per_lane_bytes(metrics()) == PER_LANE
    assert omacap.kv_per_lane_bytes(metrics()) == KV_PARTITION // BOOTED


def test_kv_per_lane_falls_back_from_live_slots_to_batch_slots():
    m = metrics()
    del m["live"]["slots"]["total"]
    assert omacap.kv_per_lane_bytes(m) == PER_LANE      # engine.batch_slots


def test_kv_per_lane_falls_back_to_the_props_total_slots_arg():
    m = metrics()
    del m["live"]["slots"]["total"]
    del m["engine"]["batch_slots"]
    assert omacap.kv_per_lane_bytes(m) is None          # nothing answered
    assert omacap.kv_per_lane_bytes(m, total_slots=8) == KV_PARTITION // 8


def _drop_gpu_parts(m):
    m["hardware"]["gpus"][0].pop("vram_parts")


def _drop_kv_part(m):
    m["hardware"]["gpus"][0]["vram_parts"].pop("kv")


def _zero_kv_part(m):
    m["hardware"]["gpus"][0]["vram_parts"]["kv"] = 0


def _no_gpus(m):
    m["hardware"].pop("gpus")


def _empty_gpus(m):
    m["hardware"]["gpus"] = []


def _stringy_kv(m):
    m["hardware"]["gpus"][0]["vram_parts"]["kv"] = "7532969984"


@pytest.mark.parametrize("mutate", [
    _drop_gpu_parts, _drop_kv_part, _zero_kv_part,
    _no_gpus, _empty_gpus, _stringy_kv,
])
def test_kv_per_lane_is_none_when_the_partition_is_absent_or_unusable(mutate):
    m = metrics()
    mutate(m)
    assert omacap.kv_per_lane_bytes(m) is None


def test_kv_per_lane_is_none_when_no_slot_source_answers_or_says_zero():
    m = metrics()
    m["live"]["slots"]["total"] = 0
    del m["engine"]["batch_slots"]
    assert omacap.kv_per_lane_bytes(m) is None
    assert omacap.kv_per_lane_bytes(m, total_slots=0) is None


# ---- kv_per_token_bytes --------------------------------------------------

def test_kv_per_token_from_the_engines_own_ceiling():
    # 7532969984 // 1048576 is exactly 7184 B/token on this box.
    assert omacap.kv_per_token_bytes(metrics()) == 7184


def test_both_kv_per_token_routes_agree_because_the_pool_is_per_lane():
    m = metrics()
    del m["engine"]["elastic_kv_ceiling"]
    assert omacap.kv_per_token_bytes(m) == 7184      # per_lane // max_context


def test_kv_per_token_is_none_when_neither_route_has_both_terms():
    m = metrics()
    m["hardware"]["gpus"][0].pop("vram_parts")       # no partition at all
    assert omacap.kv_per_token_bytes(m) is None
    m = metrics()
    m["engine"]["elastic_kv_ceiling"] = 0            # implausible ceiling
    del m["engine"]["max_context"], m["engine"]["context"]
    assert omacap.kv_per_token_bytes(m) is None


# ---- free_bytes ----------------------------------------------------------

def test_free_bytes_takes_the_nvidia_view_when_it_is_the_smaller():
    # This box: engine claims 23836 MiB free, the driver arithmetic says less.
    assert NVIDIA_FREE < ENGINE_FREE
    assert omacap.free_bytes(metrics()) == NVIDIA_FREE


def test_free_bytes_takes_the_engine_view_when_it_is_the_smaller():
    m = metrics()                                   # reverse the disagreement
    m["hardware"]["gpus"][0]["mem_used"] = 70 * 1024 ** 3
    assert omacap.free_bytes(m) == ENGINE_FREE


def _no_mem_total(m):
    m["hardware"]["gpus"][0].pop("mem_total")


def _no_mem_used(m):
    m["hardware"]["gpus"][0].pop("mem_used")


def _no_engine_free(m):
    m["engine"].pop("vram_free_mib")


def _no_hardware(m):
    m.pop("hardware")


def test_free_bytes_is_none_if_either_view_is_missing():
    for mutate in (_no_mem_total, _no_mem_used, _no_engine_free, _no_hardware):
        m = metrics()
        mutate(m)
        assert omacap.free_bytes(m) is None


def test_a_missing_view_is_unknown_not_infinite():
    # The optimistic view alone must not produce a number at all: that is the
    # failure mode where a fit decision is made against reserved memory.
    m = metrics()
    m["hardware"]["gpus"][0].pop("mem_total")
    m["hardware"]["gpus"][0].pop("mem_used")
    assert omacap.free_bytes(m) is None


# ---- feasible_lanes ------------------------------------------------------

def test_feasible_lanes_arithmetic_is_exact_on_the_measured_box():
    f = omacap.feasible_lanes(metrics())
    assert f["per_lane_bytes"] == PER_LANE
    assert f["free_bytes"] == NVIDIA_FREE
    assert f["booted_lanes"] == BOOTED
    assert f["ctx"] == 262144
    assert f["kv"] == "int8"
    # free buys ADDITIONAL lanes on top of the booted ones: 9 + 4.
    assert f["fit_lanes"] == NVIDIA_FREE // PER_LANE + BOOTED == FIT == 13
    assert "Blackwell" in f["model_note"]


def test_fit_never_drops_below_the_booted_count_even_with_no_or_negative_free():
    for mem_used in (REAL["hardware"]["gpus"][0]["mem_total"],
                     REAL["hardware"]["gpus"][0]["mem_total"] + 10 ** 12):
        m = metrics()
        m["hardware"]["gpus"][0]["mem_used"] = mem_used
        f = omacap.feasible_lanes(m)
        assert f["free_bytes"] <= 0
        assert f["fit_lanes"] == f["booted_lanes"] == BOOTED


def test_the_floor_is_one_lane_and_nothing_more():
    # min_lanes is the bottom of the range offered to a human, not a policy and
    # not an expert-cache reservation.
    m = metrics()
    m["live"]["slots"]["total"] = m["engine"]["batch_slots"] = 1
    m["hardware"]["gpus"][0]["mem_used"] = m["hardware"]["gpus"][0]["mem_total"]
    assert omacap.feasible_lanes(m)["fit_lanes"] == 1
    assert omacap.feasible_lanes(m, min_lanes=3)["fit_lanes"] == 3


def _no_slots_at_all(m):
    m["live"]["slots"]["total"] = 0
    m["engine"].pop("batch_slots")


def _no_ctx(m):
    m["engine"].pop("max_context")
    m["engine"].pop("context")


def _no_live_block(m):
    m.pop("live")
    m["engine"].pop("batch_slots")


@pytest.mark.parametrize("mutate", [
    _drop_gpu_parts,        # no KV partition to price
    _no_slots_at_all,       # no booted lane count
    _no_engine_free,        # only the nvidia free view left
    _no_mem_total,          # only the engine's optimistic free view left
    _no_ctx,                # "full context" undefined
    _no_live_block,         # no lane count from any source
])
def test_feasible_lanes_fails_closed_on_any_missing_input(mutate):
    m = metrics()
    mutate(m)
    assert omacap.feasible_lanes(m) is None


def test_feasible_lanes_survives_the_other_real_capture():
    """The repo's own captured basalt /metrics (different slot, different day):
    the readers must not be tuned to one snapshot's key layout."""
    m = json.load(open(os.path.join(FIX, "basalt_metrics.json")))
    f = omacap.feasible_lanes(m)
    kv = m["hardware"]["gpus"][0]["vram_parts"]["kv"]
    assert f["per_lane_bytes"] == kv // m["engine"]["batch_slots"]
    assert f["fit_lanes"] >= f["booted_lanes"] >= 1


# ---- capacity() ----------------------------------------------------------

def _serve(metrics_body, props=None):
    """Stand in for omabench's fetcher so no test can reach the wire."""
    def fake(base, path, want_json):
        if path == "/metrics":
            return copy.deepcopy(metrics_body)
        if path == "/props":
            return copy.deepcopy(props if props is not None
                                 else {"total_slots": 4})
        raise AssertionError("omacap fetched unexpected path %s" % path)
    return fake


def test_capacity_reports_from_the_measured_metrics(monkeypatch, capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text", _serve(REAL))
    cap = omacap.capacity()
    assert cap["fit_lanes"] == 13 and cap["booted_lanes"] == 4
    assert cap["per_lane_bytes"] == PER_LANE and cap["free_bytes"] == NVIDIA_FREE
    assert cap["kv"] == "int8" and cap["ctx"] == 262144
    assert cap["kv_per_token_bytes"] == 7184
    assert "Blackwell" in cap["model_note"]


def test_capacity_falls_back_to_props_total_slots(monkeypatch):
    m = metrics()
    del m["live"]["slots"]["total"]
    del m["engine"]["batch_slots"]
    monkeypatch.setattr(omabench, "_get_json_or_text",
                        _serve(m, {"total_slots": 8}))
    cap = omacap.capacity()
    assert cap["booted_lanes"] == 8
    # 8 booted lanes share the same partition, so the per-lane price halves and
    # the same free bytes buy more lanes on top: 8 + free//(kv//8).
    assert cap["per_lane_bytes"] == KV_PARTITION // 8
    assert cap["fit_lanes"] == 8 + NVIDIA_FREE // (KV_PARTITION // 8) == 26


def test_capacity_returns_none_when_the_fetch_raises(monkeypatch, capsys):
    def boom(base, path, want_json):
        raise ConnectionRefusedError("connection refused")
    monkeypatch.setattr(omabench, "_get_json_or_text", boom)
    assert omacap.capacity() is None
    out = capsys.readouterr()
    assert "ConnectionRefusedError" in out.err and not out.out


def test_capacity_returns_none_when_the_engine_will_not_answer(monkeypatch,
                                                               capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text", lambda *a, **k: None)
    assert omacap.capacity() is None
    assert "/metrics" in capsys.readouterr().err


def test_capacity_refuses_a_prometheus_scrape_instead_of_dividing_it(monkeypatch,
                                                                     capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text",
                        _serve("llamacpp:requests_processing 3\n"))
    assert omacap.capacity(backend="llama") is None
    assert "not basalt JSON" in capsys.readouterr().err


def test_capacity_names_the_input_it_could_not_find(monkeypatch, capsys):
    m = metrics()
    m["hardware"]["gpus"][0].pop("vram_parts")
    monkeypatch.setattr(omabench, "_get_json_or_text", _serve(m))
    assert omacap.capacity() is None
    assert "vram_parts.kv" in capsys.readouterr().err


def test_capacity_does_not_mutate_the_metrics_it_was_handed(monkeypatch):
    """/props' slot count is installed as a copy: a caller that fetched the
    metrics once and reads them again must see the engine's own numbers."""
    m = metrics()
    del m["live"]["slots"]["total"]
    del m["engine"]["batch_slots"]
    before = json.dumps(m, sort_keys=True)
    monkeypatch.setattr(omabench, "_get_json_or_text",
                        lambda base, path, want_json:
                        m if path == "/metrics" else {"total_slots": 8})
    assert omacap.capacity()["booted_lanes"] == 8
    assert json.dumps(m, sort_keys=True) == before


# ---- main() --------------------------------------------------------------

def test_main_capacity_json_is_parseable_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text", _serve(REAL))
    assert omacap.main(["capacity", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    for key in ("per_lane_bytes", "free_bytes", "fit_lanes", "booted_lanes",
                "ctx", "kv", "model_note"):
        assert key in doc
    assert doc["fit_lanes"] == 13


def test_main_human_output_states_each_fact_and_the_inference_label(monkeypatch,
                                                                    capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text", _serve(REAL))
    assert omacap.main(["capacity"]) == 0
    out = capsys.readouterr().out
    assert "kv per lane: 1.75 GiB (%d B)" % PER_LANE in out
    assert "free (conservative): 16.5" in out
    assert "booted lanes: 4" in out
    assert "up to %d lanes" % FIT in out
    note = [line for line in out.splitlines() if line.startswith("note:")]
    assert note and "inference" in note[0] and "expert" in note[0]


def test_main_exits_two_and_prints_no_budget_when_undecidable(monkeypatch,
                                                              capsys):
    monkeypatch.setattr(omabench, "_get_json_or_text", lambda *a, **k: None)
    assert omacap.main(["capacity", "--json"]) == 2
    captured = capsys.readouterr()
    assert not captured.out.strip()
    assert "could not decide" in captured.err


# ---- the constraints this tool ships under -------------------------------

def test_stdlib_only_and_no_direct_network_stack():
    """HARD constraint: stdlib only, and the wire is omabench's job alone."""
    src = open(os.path.join(os.path.dirname(omacap.__file__),
                            "omacap.py")).read()
    roots = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    assert roots <= (sys.stdlib_module_names | {"omabench"}), sorted(roots)
    assert "urllib" not in roots and "requests" not in roots


# ---- the elastic-pool ceiling (added after measuring the drift) ----------
# Three read-only samples of ONE unchanged boot (Flash-Next, ctx 262144, 4
# slots) priced a lane at 2.47 / 2.49 / 1.90 GiB and a ceiling of 10 / 10 / 13.
# The engine does not hold this number constant, so the tool must not either —
# it must quote the least generous reading and say the range out loud.

def _read(fit, per_lane=2_000_000_000, free=16_000_000_000):
    return {"per_lane_bytes": per_lane, "free_bytes": free, "fit_lanes": fit,
            "booted_lanes": 4, "ctx": 262144, "kv": "int8",
            "kv_per_token_bytes": 7000, "model_note": "M"}


def _fake_reads(monkeypatch, results):
    calls = {"n": 0}

    def fake(url=None, backend=None):
        i = min(calls["n"], len(results) - 1)
        calls["n"] += 1
        out = results[i]
        return dict(out) if isinstance(out, dict) else out

    monkeypatch.setattr(omacap, "capacity", fake)
    return calls


def test_the_ceiling_quotes_the_least_generous_read(monkeypatch, capsys):
    _fake_reads(monkeypatch, [_read(13), _read(10), _read(12)])
    assert omacap.main(["capacity", "--json", "--samples", "3",
                        "--delay", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["fit_lanes"] == 10, "the headline must be the conservative one"
    assert out["samples"] == 3
    assert [r["fit_lanes"] for r in out["reads"]] == [13, 10, 12]


def test_the_spread_is_said_out_loud(capsys, monkeypatch):
    _fake_reads(monkeypatch, [_read(13), _read(10)])
    omacap.main(["capacity", "--samples", "2", "--delay", "0"])
    text = capsys.readouterr().out
    assert "up to 10 lanes" in text
    assert "10/13" in text and "elastic" in text
    assert "worst of 2 reads" in text


def test_a_single_read_is_not_reported_as_a_range(capsys, monkeypatch):
    _fake_reads(monkeypatch, [_read(11)])
    omacap.main(["capacity", "--samples", "1"])
    text = capsys.readouterr().out
    assert "up to 11 lanes" in text
    assert "reads" not in text and "worst of" not in text


def test_a_read_that_fails_midway_is_dropped_not_guessed(capsys, monkeypatch):
    _fake_reads(monkeypatch, [_read(12), None, _read(9)])
    assert omacap.main(["capacity", "--json", "--samples", "3",
                        "--delay", "0"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["samples"] == 2 and out["fit_lanes"] == 9


def test_no_usable_read_is_still_exit_2_and_prints_nothing(capsys, monkeypatch):
    _fake_reads(monkeypatch, [None])
    assert omacap.main(["capacity", "--json", "--samples", "3",
                        "--delay", "0"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "could not decide" in captured.err


def test_mode_vram_reserve_applies_only_to_declaring_mode(tmp_path):
    modes = tmp_path / "modes.json"
    modes.write_text(json.dumps({
        "modes": {
            "llm": {"preset": "Flash-Next"},
            "gen": {"preset": "Qwen4", "lanes": 6, "vram_reserve_gib": 66},
        }
    }))
    m_gen = tmp_path / "model_gen.json"
    m_gen.write_text(json.dumps({"name": "Qwen4"}))
    m_llm = tmp_path / "model_llm.json"
    m_llm.write_text(json.dumps({"name": "Flash-Next"}))

    res_gen, mode_gen = omacap.active_mode_reserve_bytes(str(m_gen), str(modes))
    assert mode_gen == "gen" and res_gen == 66 * (2 ** 30)

    res_llm, mode_llm = omacap.active_mode_reserve_bytes(str(m_llm), str(modes))
    assert mode_llm is None and res_llm == 0

    # With 70 GiB free, 6 booted lanes, 1 GiB/lane: full card = 76 lanes,
    # gen mode with 66 GiB reserve = 10 lanes.
    gib = 2 ** 30
    metrics = {
        "engine": {"kv": "int8", "max_context": 262144, "vram_free_mib": 70 * 1024},
        "live": {"slots": {"total": 6}},
        "hardware": {"gpus": [{
            "mem_total": 96 * gib,
            "mem_used": 26 * gib,
            "vram_parts": {"kv": 6 * gib},
        }]},
    }
    assert omacap.feasible_lanes(metrics, reserve_bytes=0)["fit_lanes"] == 76
    assert omacap.feasible_lanes(metrics, reserve_bytes=res_gen)["fit_lanes"] == 10

