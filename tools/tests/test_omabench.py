# Speed-curve tests for tools/omabench.py.
# The import path is provided by tools/tests/conftest.py.
import argparse
import io
import json
import os
import time
import xml.etree.ElementTree as ET

import omabench
import pytest

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

def test_tool_exposes_a_version():
    assert isinstance(omabench.VERSION, str) and omabench.VERSION

def test_slug_is_case_insensitive_and_collapses_punctuation():
    assert omabench.slug("Flash-Next NVFP4-DQ6_K (Basalt, eGPU)") == \
        "flash-next-nvfp4-dq6-k-basalt-egpu"

def test_profile_name_carries_ctx_and_engine_lane_count():
    sh = {"name": "Qwen4-35B-A3B NVFP4", "max_context": 262144, "parallel": 4}
    assert omabench.profile_name(sh).endswith("ctx262144-slots4.json")
    assert omabench.profile_name(sh, slots=8).endswith("ctx262144-slots8.json")

def test_shape_normalises_the_three_lane_count_spellings():
    a = omabench.shape({"name": "A", "parallel": 6, "max_context": 262144})
    b = omabench.shape({"name": "B", "n_parallel": 2, "max_context": 32768})
    c = omabench.shape({"name": "C", "max_running_requests": 1})
    assert (a["parallel"], b["parallel"], c["parallel"]) == (6, 2, 1)

def test_profile_roundtrip_sorts_curve_and_preserves_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    sh = {"name": "M", "max_context": 8192, "parallel": 4}
    prof = omabench.load_profile(sh, path=omabench.profile_path(sh))
    prof["curve"] = [{"lanes": 3, "kind": "sweep"}, {"lanes": 1, "kind": "sweep"}]
    omabench.save_profile(prof, sh, path=omabench.profile_path(sh))
    again = omabench.load_profile(sh, path=omabench.profile_path(sh))
    assert [c["lanes"] for c in again["curve"]] == [1, 3]
    assert again["identity"]["name"] == "M"

def test_basalt_state_reads_slots_and_vram():
    metrics = json.load(open(os.path.join(FIX, "basalt_metrics.json")))
    props = json.load(open(os.path.join(FIX, "basalt_props.json")))
    st = omabench.parse_state(metrics, props, "basalt")
    assert st["queued"] == 0 and st["total_slots"] == 4
    assert st["vram_total_gib"] > 90            # the engine sees its own card

def test_llamacpp_state_reads_prometheus_counters():
    body = "llamacpp:requests_processing 3\nllamacpp:requests_deferred 1\n"
    st = omabench.parse_state(body, {"total_slots": 8}, "llama")
    assert (st["active"], st["queued"], st["total_slots"]) == (3, 1, 8)

def test_sglang_labelled_lines_are_summed_not_first_matched():
    body = ('sglang:num_running_reqs{is_streaming="true"} 2\n'
            'sglang:num_running_reqs{is_streaming="false"} 1\n'
            'sglang:num_queue_reqs{is_streaming="true"} 4\n')
    st = omabench.parse_state(body, {}, "sglang")
    assert (st["active"], st["queued"]) == (3, 4)

def test_an_unparseable_scrape_is_unknown_not_idle():
    assert omabench.parse_state("<html>502 Bad Gateway</html>", {}, "basalt") is None
    assert omabench.parse_state(None, None, "basalt") is None

def test_lane_rate_excludes_the_prefill_priced_first_token():
    assert omabench.lane_rate(tokens=11, decode_span_s=1.0) == 10.0
    assert omabench.lane_rate(tokens=1, decode_span_s=1.0) is None
    assert omabench.lane_rate(tokens=11, decode_span_s=0.0) is None

def test_a_queued_batch_is_recorded_but_invalid():
    s = omabench.summarize([{"ok": True, "tok_s": 300.0, "ttft_s": 0.4,
                             "tokens": 100, "total_s": 0.5}],
                           lanes=4, tokens=100, runs=1,
                           peak={"active": 1, "queue": 3, "total_slots": 4},
                           vram_used_gib=None)
    assert s["valid"] is False and "queue" in s["note"]
    assert s["lane_med"] == 300.0          # the number survives, marked

def test_an_unsampled_batch_is_not_reported_as_measured():
    s = omabench.summarize([{"ok": True, "tok_s": 300.0, "ttft_s": 0.4,
                             "tokens": 100, "total_s": 0.5}],
                           lanes=1, tokens=100, runs=1, peak={}, vram_used_gib=None)
    assert s["valid"] is False and "unverified" in s["note"]

def test_cumulative_is_the_sum_of_lanes_and_single_lane_equals_it():
    reqs = [{"ok": True, "tok_s": r, "ttft_s": 0.5, "tokens": 50, "total_s": 0.3}
            for r in (400.0, 300.0, 200.0)]
    s = omabench.summarize(reqs, lanes=3, tokens=50, runs=1,
                           peak={"active": 3, "queue": 0, "total_slots": 4},
                           vram_used_gib=None)
    assert s["cumulative"] == 900.0
    solo = omabench.summarize(reqs[:1], lanes=1, tokens=50, runs=1,
                              peak={"active": 1, "queue": 0, "total_slots": 4},
                              vram_used_gib=None)
    assert solo["cumulative"] == solo["lane_med"] == 400.0

def test_bench_lanes_stream_one_is_reachable():
    assert callable(omabench._load_bench_lanes().stream_one)

def test_door_connections_catches_a_mapped_ipv4_peer_and_ignores_loopback():
    body = """
  sl local_address rem_address st
   0: 0100007F:1B39 0FB36664:AABB 01
   1: 0100007F:1B39 0100007F:CCDD 01
   2: 00000000:1B39 0FB36664:EEFF 06
   3: 00000000000000000000000000000000:1B39 0000000000000000FFFF00006466644B:C 01
   4: 0100007F:1F90 00000000000000000000000000000000:D 01
"""
    assert omabench.door_connections(body, port=6969) == 2
    # Row 3 is tcp6's ::ffff: form of a LAN client. It must still be counted:
    # recognising loopback by the bare ::ffff: prefix would swallow exactly
    # this row, which is someone else's live turn on the engine.
    assert omabench.door_connections(body, port=8080) == 1
    # Row 4's peer is all zeros in an ESTABLISHED row, which the kernel does
    # not produce. Counting it is the safe direction: an unrecognised peer is
    # treated as a client, never as "nobody is here".

def test_wait_idle_gives_up_while_the_engine_is_busy(monkeypatch):
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"active": 2, "queued": 0, "total_slots": 4})
    monkeypatch.setattr(omabench, "door_connections", lambda *a, **k: 0)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    # wait=0.0 made this a tautology: the deadline branch fires even for an
    # IDLE engine, so `ok is False` could not fail. Give the gate real room and
    # pair it with the idle case below, which is the assertion that carries
    # information.
    ok, why = omabench.wait_idle("http://127.0.0.1:6969", "basalt",
                                 wait=0.5, settle=0.0)
    assert ok is False, "an engine with 2 active requests must never read idle"
    assert "active=2" in why


def test_wait_idle_opens_for_a_genuinely_idle_engine(monkeypatch):
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"active": 0, "queued": 0,
                                         "total_slots": 4})
    monkeypatch.setattr(omabench, "door_connections", lambda *a, **k: 0)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    ok, why = omabench.wait_idle("http://127.0.0.1:6969", "basalt",
                                 wait=0.5, settle=0.0)
    assert ok is True, "the gate must not wedge on an idle engine: %s" % why

def test_ladder_defaults_to_one_through_engine_slots():
    assert omabench.ladder(None, 4) == [1, 2, 3, 4]
    assert omabench.ladder("1,2,8", 4) == [1, 2, 8]

def test_ladder_warns_past_the_booted_slot_count(capsys):
    omabench.ladder([1, 2, 8], 4)
    out = capsys.readouterr().out
    assert "8" in out and "queue" in out

def test_knee_reports_the_last_lane_at_the_floor():
    curve = [{"kind": "sweep", "lanes": 1, "lane_med": 535.0},
             {"kind": "sweep", "lanes": 2, "lane_med": 349.0},
             {"kind": "sweep", "lanes": 3, "lane_med": 254.0},
             {"kind": "sweep", "lanes": 4, "lane_med": 196.0}]
    assert omabench.knee(curve, min_ratio=0.5) == 2      # 196 is 37% of solo
    assert omabench.knee(curve, min_ratio=0.35) == 3     # lane 4 adds only +2.9% cum (<5% gain)
    assert omabench.knee(curve, min_ratio=0.35, min_gain=0.0) == 4
    assert omabench.knee([], min_ratio=0.5) is None
    assert omabench.knee([{"kind": "passive", "lanes": 2, "lane_med": 900.0}],
                         min_ratio=0.5) is None

def test_knee_ignores_invalid_points():
    curve = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0},
             {"kind": "sweep", "lanes": 2, "lane_med": 450.0, "valid": False}]
    assert omabench.knee(curve, min_ratio=0.5) == 1

def test_watch_seeds_then_records_and_writes_one_file(tmp_path, monkeypatch):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    polls = iter([{"active": 1, "queued": 0, "total_slots": 4,
                   "vram_used_gib": 76.0, "vram_total_gib": 95.6},
                  {"active": 0, "queued": 0, "total_slots": 4,
                   "vram_used_gib": 76.0, "vram_total_gib": 95.6}])
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: next(polls))
    ids = iter([{"id": "r1", "time": 100.0, "duration_s": 2.0, "output_tokens": 50,
                 "decode_tok_s": 210.0, "ttft_s": 0.4, "prompt_tokens": 900,
                 "reused": 0, "slot": 0},
                {"id": "r2", "time": 110.0, "duration_s": 3.0, "output_tokens": 80,
                 "decode_tok_s": 180.0, "ttft_s": 0.6, "prompt_tokens": 1200,
                 "reused": 0, "slot": 1}])
    monkeypatch.setattr(omabench, "scrape_requests",
                        lambda base, backend="basalt": [next(ids)])

    seen, path = set(), str(tmp_path / "passive-target.jsonl")
    w0, _ = omabench.watch_once("http://x", "basalt", {"name": "M"}, seen, path,
                                first_pass=True)     # seeds ids, records nothing
    w1, _ = omabench.watch_once("http://x", "basalt", {"name": "M"}, seen, path)
    assert w0 == 1 and w1 == 2                       # sample / sample + req
    lines = [json.loads(l) for l in open(path).read().splitlines()]
    assert [l["kind"] for l in lines] == ["sample", "sample", "req"]
    assert lines[2]["engine"] == "M" and lines[2]["decode_tok_s"] == 180.0

def test_prune_deletes_captures_past_the_day_window(tmp_path, monkeypatch):
    # Retention is measured in DAYS because that is the unit a capture file is
    # now named for. The retired rule counted FILES while one `watch` run wrote
    # exactly one file of any size, so a single long capture could outrun "keep
    # 30" — the cap never bound the thing it existed to bound.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    now = 1_800_000_000
    ages = {"passive-20260101.jsonl": 40, "passive-20260102.jsonl": 31,
            "passive-20260103.jsonl": 30, "passive-20260104.jsonl": 2}
    for name, days in ages.items():
        p = tmp_path / name
        p.write_text("{}\n")
        os.utime(p, (now - days * 86400,) * 2)
    gone = omabench.prune_captures(days=30, now=now)
    assert sorted(gone) == ["passive-20260101.jsonl", "passive-20260102.jsonl"]
    assert len(list(tmp_path.glob("passive-*.jsonl"))) == 2, \
        "exactly 30 days old is inside the window, not past it"


def test_parked_corrupt_profiles_are_pruned_too(tmp_path, monkeypatch):
    # save_profile parks an unreadable profile rather than overwrite measured
    # history, and the code's own comment admitted "nothing ever prunes parked
    # files" — a permanent tenancy for bytes no one can read. Parking is to
    # preserve them from a bad write, not to keep them forever.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    now = 1_800_000_000
    for name, days in (("m-model-slots4.corrupt-1700000000", 90),
                       ("m-model-slots4.corrupt-1700005000", 3)):
        p = tmp_path / name
        p.write_text("garbage")
        os.utime(p, (now - days * 86400,) * 2)
    gone = omabench.prune_captures(days=30, now=now)
    assert gone == ["m-model-slots4.corrupt-1700000000"]
    assert (tmp_path / "m-model-slots4.corrupt-1700005000").exists()


def test_captures_are_one_file_per_day(tmp_path):
    a = omabench.capture_path(now=1_800_000_000, state_dir=str(tmp_path))
    b = omabench.capture_path(now=1_800_000_000 + 3600, state_dir=str(tmp_path))
    assert a == b, "hours inside one day must not open a second file"
    nxt = omabench.capture_path(now=1_800_000_000 + 86400,
                                state_dir=str(tmp_path))
    assert nxt != a and os.path.basename(nxt).startswith("passive-")


def test_a_day_over_the_ceiling_splits_into_parts(tmp_path, monkeypatch):
    # BOTH roots get redirected. load_passive walks STATE_DIR *and*
    # LEGACY_SESSIONS, so patching one still reads whatever real stores are on the
    # box, and the assertion silently measures the machine instead of the fixture.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "none"))
    monkeypatch.setattr(omabench, "PASSIVE_DAY_BYTES", 10)
    now = 1_800_000_000
    row = json.dumps({"kind": "req", "engine": "M", "time": 1000.0,
                      "duration_s": 5.0, "decode_tok_s": 200.0})
    paths = []
    for _ in range(3):
        p = omabench.capture_path(now=now, state_dir=str(tmp_path))
        paths.append(p)
        with open(p, "w") as fh:                # one row is already over 10 B
            fh.write(row + "\n")
    names = [os.path.basename(p) for p in paths]
    assert names[0].endswith(".jsonl") and names[1].endswith("-p2.jsonl") \
        and names[2].endswith("-p3.jsonl"), names
    # Every part keeps the `passive-` prefix and stays .jsonl, or the loader
    # silently stops reading the tail of a busy day and the curve loses its
    # newest traffic while looking healthy.
    assert all(n.startswith("passive-") for n in names)
    loaded = omabench.load_passive()
    assert {os.path.basename(k) for k in loaded} == set(names), \
        "a split day must load as completely as a whole one"
    assert all(len(v) == 1 for v in loaded.values())


def test_rotation_prunes_a_long_capture_mid_run(tmp_path, monkeypatch):
    # cmd_watch used to prune ONCE, at startup. A 12-hour capture grew straight
    # through the window it started inside, and if `watch` was never run again
    # nothing was ever culled at all. Rotation is now the prune point.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    now = 1_800_000_000
    old = tmp_path / "passive-old-day.jsonl"
    old.write_text("{}\n")
    os.utime(old, (now - 60 * 86400,) * 2)
    yesterday = omabench.capture_path(now=now - 86400, state_dir=str(tmp_path))
    path, gone = omabench.rotate(yesterday, now=now)
    assert path != yesterday, "midnight must move the pen"
    assert gone == ["passive-old-day.jsonl"]


def test_a_steady_run_does_not_prune_on_every_sample(tmp_path, monkeypatch):
    # Pruning at rotation, not per sample: listdir + stat every 15 s for no
    # reason is work, and a 12-hour capture would do it ~2880 times.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    now = 1_800_000_000
    p = omabench.capture_path(now=now, state_dir=str(tmp_path))
    calls = []
    monkeypatch.setattr(omabench, "prune_captures",
                        lambda *a, **k: calls.append(1) or [])
    same, gone = omabench.rotate(p, now=now + 60)
    assert same == p and gone == [] and calls == []

def test_request_concurrency_is_measured_at_its_midpoint():
    reqs = [{"start": 0.0, "duration_s": 10.0},
            {"start": 4.0, "duration_s": 10.0},
            {"start": 20.0, "duration_s": 5.0}]
    assert [omabench.est_concurrency(r, reqs) for r in reqs] == [2, 2, 1]

def test_observed_curve_buckets_and_drops_thin_bins():
    reqs = [{"start": float(i), "duration_s": 1.0, "decode_tok_s": 200.0 - i}
            for i in range(6)]
    pts = omabench.observed_curve(reqs, min_n=5)
    assert len(pts) == 1 and pts[0]["lanes"] == 1 and pts[0]["n"] == 6

def test_observations_are_estimated_per_capture_file_not_pooled():
    # Fed directly, so no capture root is read; if this ever grows a
    # load_passive() call it must patch STATE_DIR *and* LEGACY_SESSIONS.
    # Non-overlapping spans on purpose: four requests sharing one start time
    # genuinely ARE concurrent, so they would correctly yield lanes=4 and the
    # assertion below would be asking for the wrong thing. One bucket of four
    # serial requests per file is what "lanes 1, per file, not pooled" means.
    obs = omabench.observations_by_file(
        {"a.jsonl": [{"start": i * 20.0, "duration_s": 10.0, "decode_tok_s": 200.0}
                     for i in range(4)],
         "b.jsonl": [{"start": 1e6 + i * 20.0, "duration_s": 10.0,
                      "decode_tok_s": 100.0} for i in range(4)]})
    assert [o["lanes"] for o in obs] == [1, 1]
    assert [o["source"] for o in obs] == ["a.jsonl", "b.jsonl"]

def test_merge_keeps_measured_and_observed_side_by_side_at_the_same_lane():
    merged = omabench.merge_curve(
        [{"kind": "sweep", "lanes": 2, "lane_med": 400.0}],
        [{"kind": "passive", "lanes": 2, "lane_med": 190.0, "n": 9},
         {"kind": "passive", "lanes": 2, "lane_med": 200.0, "n": 4}])
    assert [p["kind"] for p in merged] == ["sweep", "passive", "passive"]
    assert min(p["lane_med"] for p in merged) == 190.0

def test_avg_curve_weights_by_sample_count():
    # One measured batch at 300, three observations at 150. Weighted -> 187.5;
    # an unweighted mean of the two numbers would be 225. The gap is the point:
    # a lane with 3 observations must not be outshouted by a single batch.
    # n_samples, not n: avg_curve weights sweep points by n_samples and falls
    # back to 1.0 when it is absent, so a fixture setting only "n" silently
    # tested the fallback instead of the weighting.
    curve = [
        {"kind": "sweep", "lanes": 2, "lane_med": 300.0, "cumulative": 600.0,
         "n_samples": 2},
        {"kind": "passive", "lanes": 2, "lane_med": 150.0, "n": 3},
    ]
    out = omabench.avg_curve(curve)
    assert len(out) == 1
    assert out[0]["lane_med"] == 210.0, (
        "2 sweep lane-samples at 300 against 3 observations at 150 is "
        "(600+450)/5 = 210, not %r" % out[0]["lane_med"])
    assert out[0]["cumulative"] == 420.0        # coherent with blended lane_med * lanes
    assert out[0]["cumulative_derived"] is False
    assert out[0]["n_sweep"] == 2 and out[0]["n_obs"] == 3
    assert out[0]["measured"] is True

def test_avg_curve_never_lets_a_passive_point_invent_cumulative():
    # A lane real traffic reached but no sweep measured has no cumulative
    # measurement. lane_med * lanes is arithmetic, so it is labelled as such.
    out = omabench.avg_curve([{"kind": "passive", "lanes": 3, "lane_med": 250.0, "n": 9}])
    assert out[0]["cumulative"] == 750.0
    assert out[0]["cumulative_derived"] is True
    assert out[0]["measured"] is False

def test_avg_curve_drops_lanes_with_no_rate():
    assert omabench.avg_curve([{"kind": "sweep", "lanes": 2, "lane_med": None}]) == []

def test_avg_curve_averages_repeated_sweeps_of_the_same_lane():
    # Unequal sample counts, so this fails if sweep weighting regresses to the
    # 1.0 fallback (which would give 550 and let the old bug hide).
    curve = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
              "n_samples": 3, "ts": 1},
             {"kind": "sweep", "lanes": 1, "lane_med": 600.0, "cumulative": 600.0,
              "n_samples": 1, "ts": 2}]
    out = omabench.avg_curve(curve)
    assert len(out) == 1 and out[0]["lane_med"] == 525.0, (
        "3 samples at 500 and 1 at 600 is 525; 550 means the weight was ignored")
    assert out[0]["n_sweep"] == 4

def test_avg_curve_propagates_invalid_and_keeps_the_lane_shape():
    # An INVALID (queued) measured batch still contributes its shape but marks
    # the blended lane invalid: a queued run is not a concurrency measurement
    # and blending must not launder that.
    curve = [
        {"kind": "sweep", "lanes": 4, "lane_med": 180.0, "cumulative": 720.0,
         "n": 1, "valid": False},
        {"kind": "passive", "lanes": 4, "lane_med": 220.0, "n": 6},
    ]
    out = omabench.avg_curve(curve)
    assert out[0]["valid"] is False
    assert out[0]["lane_med"] == round((180 * 1 + 220 * 6) / 7, 1)

def test_knee_runs_on_the_blended_curve():
    blended = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0, "n": 1},
        {"kind": "sweep", "lanes": 2, "lane_med": 400.0, "cumulative": 800.0, "n": 1},
        {"kind": "passive", "lanes": 2, "lane_med": 360.0, "n": 4},   # drags lane 2 down
        {"kind": "sweep", "lanes": 3, "lane_med": 200.0, "cumulative": 600.0, "n": 1},
    ])
    # lane 2 blended = (400 + 4*360)/5 = 368 = 73.6% of solo(500): still >= 50%
    assert omabench.knee(blended, 0.5) == 2

def _labels(svg):
    return [(e.text or "").strip() for e in ET.fromstring(svg).iter("text")]

def _plot(svg):
    """The svg root with the legend group removed, so counting plotted marks
    measures the plot rather than the plot plus the legend's glyphs.

    stdlib ElementTree is the right parser here and defusedxml is not wanted:
    every string fed to it is render_svg's own output, never network or user
    input, so there is no entity to expand. stdlib-only is a project rule.
    """
    root = ET.fromstring(svg)
    for g in list(root):
        if g.tag == "g" and g.get("id") == "legend":
            root.remove(g)
    return root

def test_svg_has_both_series_and_a_knee_marker():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0},
           {"kind": "sweep", "lanes": 2, "lane_med": 320.0, "cumulative": 640.0},
           {"kind": "passive", "lanes": 3, "lane_med": 250.0, "n": 9}]
    svg = omabench.render_svg(pts, knee_lane=2, title="Flash-Next")
    root = _plot(svg)
    assert len(list(root.iter("polyline"))) == 2
    assert len(list(root.iter("circle"))) == 5     # 2 + 2 measured, 1 observed
    assert any(e.get("id") == "knee" for e in root.iter("line"))
    assert "observed" in " ".join(_labels(svg))

def test_axis_scale_excludes_invalid_points_but_still_draws_them():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 100.0, "cumulative": 100.0},
           {"kind": "sweep", "lanes": 8, "lane_med": 900.0, "cumulative": 900.0,
            "valid": False}]
    labels = _labels(omabench.render_svg(pts, title="t"))
    assert "110" in labels                 # top gridline = 100 × 1.1, real max only
    assert "900" not in labels
    assert len(list(_plot(omabench.render_svg(pts, title="t")).iter("path"))) == 1

def test_y_axis_top_label_is_the_real_maximum():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 5.0, "cumulative": 5.0},
           {"kind": "sweep", "lanes": 2, "lane_med": 4.0, "cumulative": 900.0}]
    assert "990" in _labels(omabench.render_svg(pts, title="t"))

def test_model_name_is_xml_escaped():
    svg = omabench.render_svg([], title="A & B <x>")
    assert "&amp;" in svg and "&lt;x&gt;" in svg
    ET.fromstring(svg)

def test_empty_curve_renders_a_message():
    assert "no data" in " ".join(_labels(omabench.render_svg([], title="x")))

def test_combined_curve_is_read_only(tmp_path, monkeypatch):
    # BOTH capture roots. load_passive scans STATE_DIR for `passive-*` and
    # LEGACY_SESSIONS for `watch-*`; patching only the first lets a real legacy
    # capture off the developer's disk into the test, where it silently joins
    # the merged curve. That reads as a curve bug and is a fixture bug.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    omabench.save_profile({"identity": sh, "curve": [
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "valid": True},
        {"kind": "sweep", "lanes": 2, "lane_med": 300.0, "cumulative": 600.0,
         "valid": True}]}, sh, path=omabench.profile_path(sh))
    # Three requests that all overlap: each midpoint sits inside all three
    # spans, so est_concurrency is 3 for every one of them and the single
    # bucket has n=3, which is exactly min_n. Spacing them 1.0s apart instead
    # (the previous fixture) produced buckets of two, both dropped, and the
    # assertion below then fails for a reason that looks like a merge bug.
    (tmp_path / "passive-1.jsonl").write_text("\n".join(
        json.dumps({"kind": "req", "engine": "M", "time": float(i),
                    "duration_s": 10.0, "decode_tok_s": 210.0, "id": f"r{i}"})
        for i in range(3)) + "\n")
    merged = omabench.combined_curve(sh)
    assert [p["kind"] for p in merged] == ["sweep", "sweep", "passive"]
    assert merged[-1]["lanes"] == 3 and merged[-1]["n"] == 3
    assert len(omabench.load_profile(sh)["curve"]) == 2     # report does not write

def _lane_capture(spec, base, shape, rate):
    """JSONL lines for one capture file. `spec` maps a lane count to how many
    INDEPENDENT measurements of that concurrency to record; each measurement is
    `lane` overlapping requests, because overlap is what est_concurrency reads.
    Measurements are spaced 100s apart and lanes 1000s apart so no two
    measurements ever share a span. Lane count and sample count are separate
    knobs on purpose — a fixture where one cluster is both cannot express the
    difference between 'lane 3' and 'three samples of lane 3', which is exactly
    what the pooled evidence floor turns on."""
    lines = []
    for lanes, measurements in sorted(spec.items()):
        for m in range(measurements):
            t = base + 1000.0 * lanes + 100.0 * m
            for i in range(lanes):
                lines.append(json.dumps({
                    "kind": "req", "engine": "M", "shape": shape,
                    "time": t + 0.5 * i, "duration_s": 10.0,
                    "decode_tok_s": rate, "id": "b%d-l%d-m%d-i%d" % (
                        base, lanes, m, i)}))
    return lines

def test_pooled_curve_shows_every_lane_this_model_has_seen(tmp_path, monkeypatch):
    # Salt's ruling: "if you have 2 lanes selected our chart for FN would still
    # show 4". The card's axis is history, not the booted slot count, because a
    # selector that only shows the current shape hides the evidence for its own
    # recommendation.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    (tmp_path / "passive-a.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3, 3: 3, 4: 3}, 0,
                 {"max_context": 100, "parallel": 4}, 60)) + "\n")
    (tmp_path / "passive-b.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3}, 500000,
                 {"max_context": 100, "parallel": 2}, 70)) + "\n")
    pooled = omabench.combined_curve(sh, slots=2)
    assert sorted({p["lanes"] for p in pooled if p["kind"] == "passive"}) == [1, 2, 3, 4]
    strict = omabench.combined_curve(sh, slots=2, pool_shapes=False)
    assert max(p["lanes"] for p in strict if p["kind"] == "passive") == 2

def test_a_pooled_point_names_the_boots_behind_it(tmp_path, monkeypatch):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    (tmp_path / "passive-a.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3, 3: 3, 4: 3}, 0,
                 {"max_context": 100, "parallel": 4}, 60)) + "\n")
    (tmp_path / "passive-b.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3}, 500000,
                 {"max_context": 100, "parallel": 2}, 70)) + "\n")
    blended = omabench.avg_curve(omabench.combined_curve(sh, slots=2))
    by_lane = {p["lanes"]: p for p in blended}
    assert by_lane[4]["shapes"] == ["100x4"]
    assert by_lane[1]["shapes"] == ["100x2", "100x4"]
    # And it reaches the widget's line, so the panel can label the foreign lanes
    # instead of presenting four boots as one machine.
    assert omabench.curve_line("M", blended, stamp=0).count("100x2+100x4") == 2

def test_pooling_counts_observations_per_boot_for_the_operator(tmp_path, monkeypatch):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    (tmp_path / "passive-a.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3, 3: 3, 4: 3}, 0,
                 {"max_context": 100, "parallel": 4}, 60)) + "\n")
    (tmp_path / "passive-b.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 3}, 500000,
                 {"max_context": 100, "parallel": 2}, 70)) + "\n")
    stats = {}
    omabench.combined_curve(sh, slots=2, stats=stats)
    assert stats["shapes"] == {"100x2": 9, "100x4": 30}
    assert stats["current_shape"] == "100x2" and stats["pooled"] is True

def test_the_shape_tally_counts_only_what_ships(tmp_path, monkeypatch):
    # `curve` prints this tally to stderr as "this curve pools N boot shapes".
    # Counting the untagged rows it is about to drop would name a second shape
    # that never reaches the card, which is the same species of noise as a caveat
    # printed for data that was filtered out three lines earlier.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    (tmp_path / "passive-a.jsonl").write_text("\n".join(_lane_capture(
        {1: 3}, 0, {"max_context": 100, "parallel": 2}, 300)) + "\n")
    # A SEPARATE file, and no engine key anywhere in it: load_passive lets a
    # file's own engine tag back-fill rows that carry none, so tagging rows are
    # and untagging rows cannot be mixed in one capture and still exercise the
    # exclusion. This is what the November watch-*.jsonl actually looks like.
    untagged = [json.loads(l) for l in _lane_capture(
        {1: 3}, 100000, {"max_context": 100, "parallel": 8}, 250)]
    for row in untagged:
        row.pop("engine")
    (tmp_path / "passive-b.jsonl").write_text(
        "\n".join(json.dumps(r) for r in untagged) + "\n")
    stats = {}
    omabench.combined_curve(sh, slots=2, stats=stats)
    assert stats["shapes"] == {"100x2": 3}
    assert stats["untagged_excluded"] == 3

def test_a_lane_needs_min_observations_to_reach_the_card(tmp_path, monkeypatch):
    # Pooling sets the per-FILE floor to 1 (three samples across three boots are
    # three samples), so the floor has to be enforced on the pooled lane instead.
    # Without it one stray request at lane 7 draws a lane 7 nobody can defend.
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    sh = {"name": "M", "max_context": 100, "parallel": 2}
    (tmp_path / "passive-a.jsonl").write_text("\n".join(
        _lane_capture({1: 3, 2: 1}, 0, {"max_context": 100, "parallel": 2}, 300)) + "\n")
    blended = omabench.avg_curve(omabench.combined_curve(sh, slots=2))
    assert {p["lanes"] for p in blended} == {1, 2}      # blend keeps both, flagged
    line = omabench.curve_line("M", blended, stamp=0)
    assert "|1 300 300 100x2" in line                  # 3 observations: ships
    assert "|2 " not in line                           # 2 observations: does not
    # And three measurements of the same lane pooled from separate files still
    # clear the floor, which is the whole reason the per-file floor moved. The
    # rate is checked by lane, not by value: pooling weights each file's median
    # by its own sample count, so asserting a number here would be re-deriving
    # the blend instead of testing the gate.
    (tmp_path / "passive-b.jsonl").write_text("\n".join(
        _lane_capture({2: 2}, 900000, {"max_context": 100, "parallel": 2}, 170)) + "\n")
    line = omabench.curve_line("M", omabench.avg_curve(
        omabench.combined_curve(sh, slots=2)), stamp=0)
    assert [int(t.split(" ")[0]) for t in line.split("|")[4:]] == [1, 2]

def test_curve_line_skips_invalid_and_observed_points():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 535.0, "cumulative": 535.0},
           {"kind": "sweep", "lanes": 2, "lane_med": 349.0, "cumulative": 697.0,
            "valid": False},
           {"kind": "passive", "lanes": 3, "lane_med": 250.0, "n": 40}]
    assert omabench.curve_line("Flash-Next (Basalt)", pts, knee_lane=1,
                               stamp=0) == "Flash-Next (Basalt)|0|1|0 0|1 535 535 -"

def test_curve_line_orders_by_lanes_and_drops_point_without_lane():
    pts = [{"kind": "sweep", "lanes": 3, "lane_med": 254.0, "cumulative": 760.0},
           {"kind": "sweep", "lanes": 1, "lane_med": 535.0, "cumulative": 535.0},
           {"kind": "sweep", "lane_med": 999.0, "cumulative": 999.0}]
    assert omabench.curve_line("M", pts, stamp=0) == "M|0||0 0|1 535 535 -|3 254 760 -"

def test_curve_line_empty_points_have_no_payload():
    # The panel renders this shape as a hint line, not an empty chart.
    assert omabench.curve_line("M", [], stamp=0) == "M|0||0 0|"

def test_curve_line_names_the_boot_each_point_came_from():
    # Provenance is a field on the point, not a guess the panel makes from the
    # shape currently booted.
    pts = [{"kind": "avg", "lanes": 1, "lane_med": 308.0, "cumulative": 308.0,
            "measured": False, "n_obs": 300, "shapes": ["262144x4", "262144x2"]},
           {"kind": "avg", "lanes": 4, "lane_med": 59.0, "cumulative": 235.0,
            "measured": False, "n_obs": 12, "shapes": ["262144x4"]}]
    line = omabench.curve_line("M", pts, knee_lane=2, knee_src="passive", stamp=0)
    assert "|1 308 308 262144x2+262144x4|" in line
    assert line.endswith("|4 59 235 262144x4")

def test_an_unknown_shape_ships_as_a_dash_and_not_as_the_live_one():
    # A profile written before shapes were recorded has no provenance. Rendering
    # that blank or defaulting it to the current boot would credit this machine
    # with measurements it may never have made.
    pts = [{"kind": "sweep", "lanes": 2, "lane_med": 166.0, "cumulative": 333.0}]
    assert omabench.curve_line("M", pts, stamp=0).endswith("|2 166 333 -")

def test_the_fourth_field_is_appended_so_an_old_panel_draws_the_same_curve():
    # salt.llama-server's Panel.qml splits a point on spaces and reads indices
    # 0..2. Whatever else a point carries, those three must mean exactly what
    # they meant before, or the deployed panel silently misplots the chart.
    pts = [{"kind": "avg", "lanes": 3, "lane_med": 108.0, "cumulative": 323.0,
            "measured": False, "n_obs": 700, "shapes": ["262144x4"]}]
    toks = omabench.curve_line("M", pts, stamp=0).split("|")[-1].split(" ")
    assert toks[0] == "3" and toks[1] == "108" and toks[2] == "323"

def test_export_curve_writes_one_file_per_model(tmp_path):
    out = omabench.export_curve("Flash-Next (Basalt, eGPU)",
                                [{"kind": "sweep", "lanes": 1, "lane_med": 535.0,
                                  "cumulative": 535.0}],
                                knee_lane=1, curves_dir=str(tmp_path))
    assert out == str(tmp_path / "flash-next-basalt-egpu.txt")
    assert open(out).read().strip().startswith("Flash-Next (Basalt, eGPU)|")
    assert open(out).read().strip().endswith("0 0|1 535 535 -")


# --- CLI wiring -----------------------------------------------------------
# These two reach main(). Before they existed, the suite never invoked it, so a
# missing `import argparse` passed all 42 tests and died on the first real run,
# and the widget export's wrong blend was invisible for the same reason: neither
# defect lives in a pure function.

def test_cli_help_exits_zero_without_touching_the_engine(capsys):
    with pytest.raises(SystemExit) as info:
        omabench.main(["--help"])
    assert info.value.code == 0
    out = capsys.readouterr().out
    for name in ("sweep", "watch", "report", "curve"):
        assert name in out


def test_every_subcommand_answers_its_own_help_without_running():
    """Each subcommand must parse and reach its own handler. `<name> --help`
    exits before any work, so this cannot generate load on the engine."""
    for name in ("sweep", "watch", "report", "curve"):
        with pytest.raises(SystemExit) as info:
            omabench.main([name, "--help"])
        assert info.value.code == 0, name


def test_curve_export_carries_the_passive_source(tmp_path, monkeypatch, capsys):
    """Regression: cmd_curve used to blend the profile alone, so a model with
    observations but no sweep exported an empty line to the widget while
    `report` printed a populated table. Both sources have to reach the line."""
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "legacy"))
    monkeypatch.setattr(omabench, "shape", lambda: {
        "name": "M", "max_context": 100, "parallel": 2, "backend": "basalt"})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda url, backend: {"total_slots": 2, "active": 0,
                                              "queued": 0})
    (tmp_path / "passive-1.jsonl").write_text("\n".join(
        json.dumps({"kind": "req", "engine": "M", "time": float(i),
                    "duration_s": 10.0, "decode_tok_s": 210.0, "id": "r%d" % i})
        for i in range(3)) + "\n")
    rc = omabench.main(["curve"])
    out = capsys.readouterr().out.strip()
    assert rc == 0
    assert "M|" in out, out
    assert "210" in out, out          # the observation survived to the widget line
    assert "|0 3|" in out, out        # three samples, none of them from a sweep


def test_legend_never_advertises_a_series_that_was_not_drawn():
    """An observations-only curve has no measured points. The legend must not
    claim "per lane" or "cumulative" lines that the plot does not contain.
    Found by looking at a rendered SVG, not by a test that only ever renders
    curves with measurements in them."""
    pts = [{"kind": "passive", "lanes": 1, "lane_med": 300.0, "n": 9},
           {"kind": "passive", "lanes": 2, "lane_med": 180.0, "n": 5},
           {"kind": "passive", "lanes": 3, "lane_med": 90.0, "n": 4}]
    svg = omabench.render_svg(pts, title="t")
    labels = _labels(svg)
    assert not any("per lane" in l for l in labels), labels
    assert not any("cumulative" in l for l in labels), labels
    assert any("observed" in l for l in labels), labels
    # nothing was drawn that the legend does not name
    assert len(list(_plot(svg).iter("circle"))) == 3


def test_legend_names_both_series_when_measurements_exist():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0},
           {"kind": "sweep", "lanes": 2, "lane_med": 320.0, "cumulative": 640.0}]
    labels = _labels(omabench.render_svg(pts, title="t"))
    assert any("per lane" in l for l in labels), labels
    assert any("cumulative" in l for l in labels), labels
    assert not any("observed" in l for l in labels), labels


# ---- blank model identity must not orphan measurements ----------------------
# slug() falls back to 'unknown', which is fine inside STATE_DIR but fatal for
# the widget's filename: Panel.qml's loadCurve returns early on an empty slug,
# so unknown.txt is data nothing will ever read.


def test_export_curve_refuses_blank_name(tmp_path):
    import pytest
    with pytest.raises(ValueError, match="blank model name"):
        omabench.export_curve("", [], curves_dir=str(tmp_path))
    with pytest.raises(ValueError, match="blank model name"):
        omabench.export_curve("   ", [{"kind": "sweep", "lanes": 1,
                                       "lane_med": 100.0,
                                       "cumulative": 100.0}],
                              curves_dir=str(tmp_path))
    with pytest.raises(ValueError, match="blank model name"):
        omabench.export_curve(None, [], curves_dir=str(tmp_path))
    assert list(tmp_path.iterdir()) == [], "refusal must not leave a file behind"


def test_sweep_refuses_nameless_identity_without_generating_load(monkeypatch):
    called = []
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"backend": "basalt", "name": "  ",
                                         "parallel": 4})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: called.append("engine") or {})
    rc = omabench.cmd_sweep(_sweep_args())
    assert rc == 2, "a nameless model must be refused, not measured"
    assert called == [], "refusal must happen before any engine request"


def test_curve_refuses_nameless_identity_without_querying_engine(monkeypatch):
    called = []
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"backend": "basalt", "name": "",
                                         "parallel": 4})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: called.append("engine") or {})
    rc = omabench.cmd_curve(_curve_args())
    assert rc == 1
    assert called == [], "must not query the engine for a file it will not write"


def _sweep_args():
    import argparse
    return argparse.Namespace(url="http://127.0.0.1:1", lanes="1", runs=1,
                              tokens=8, temperature=0.0, timeout=5, wait=1,
                              no_metrics=True, model="m")


def _curve_args():
    import argparse
    return argparse.Namespace(url="http://127.0.0.1:1", min_ratio=0.7,
                              refresh=False)


# ================= round 1: findings reproduced, then fixed =================
# Each test here maps to a defect reproduced in scratch/repro_findings.py. The
# engine is never contacted: everything that could reach the network is stubbed
# before the code under test can use it.


def _no_network(monkeypatch):
    def trip(*a, **k):
        raise AssertionError("a measurement path tried to reach the network")
    monkeypatch.setattr(omabench, "urlopen", trip, raising=False)
    monkeypatch.setattr(omabench.urllib.request, "urlopen", trip)


def _sandbox(monkeypatch, tmp_path):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(omabench, "CURVES_DIR", str(tmp_path / "curves"))
    monkeypatch.setattr(omabench, "LEGACY_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.setattr(omabench, "MODEL_JSON", str(tmp_path / "model.json"))
    return tmp_path


# ---- F3: the idle gate fails closed -------------------------------------

def test_partial_prometheus_scrape_is_not_idle():
    st = omabench.parse_state("llamacpp:requests_processing 0\n", {}, "llama")
    assert st is None, ("a scrape carrying the running gauge but not the queue "
                        "gauge must be unusable, not 'queue empty': %r" % (st,))


def test_basalt_payload_with_a_missing_active_key_is_not_idle():
    st = omabench.parse_state({"live": {"slots": {"total": 4, "running": 3}}},
                              {}, "basalt")
    assert st is None, ("a renamed or absent active key must never read as "
                        "active=0 on an engine with 3 running: %r" % (st,))


def test_complete_scrapes_still_parse():
    st = omabench.parse_state("llamacpp:requests_processing 0\n"
                              "llamacpp:requests_deferred 0\n", {}, "llama")
    assert st is not None and st["active"] == 0 and st["queued"] == 0
    st = omabench.parse_state({"live": {"slots": {"total": 4, "active": 0,
                                                  "queue_depth": 0}}},
                              {"total_slots": 4}, "basalt")
    assert st is not None and st["active"] == 0 and st["queued"] == 0


# ---- F9: loopback recognition, against real sockets ---------------------

def test_real_loopback_sockets_are_not_clients():
    import socket
    srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    srv.bind(("::1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    cli = socket.create_connection(("::1", port), timeout=2)
    conn = srv.accept()[0]
    try:
        assert omabench.door_connections(port=port) == 0, (
            "a live ::1 connection was counted as a non-loopback client, which "
            "would wedge every sweep behind a gate that can never open")
    finally:
        cli.close()
        conn.close()
        srv.close()


# ---- F1: validity is a claim about every batch in the point -------------

def test_a_queued_later_run_invalidates_the_whole_point(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    saved = {}
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"name": "M", "backend": "basalt",
                                         "model": "m", "parallel": 4,
                                         "max_context": 100, "ctx": 100})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"total_slots": 4})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: (True, "idle"))
    runs = [
        # Faithful to summarize()'s output, which carries lanes/tokens_per_lane.
        {"lanes": 2, "tokens_per_lane": 8, "kind": "sweep",
         "lane_med": 400.0, "lane_min": 400.0, "lane_max": 400.0,
         "cumulative": 400.0, "ttft_med": 0.3, "valid": True, "note": None,
         "peak_active": 2, "peak_queue": 0, "ok": 2, "failed": 0, "ts": 1},
        {"lanes": 2, "tokens_per_lane": 8, "kind": "sweep",
         "lane_med": 120.0, "lane_min": 120.0, "lane_max": 120.0,
         "cumulative": 120.0, "ttft_med": 0.9, "valid": False,
         "note": "queue peaked at 3", "peak_active": 2, "peak_queue": 3,
         "ok": 2, "failed": 0, "ts": 2},
    ]
    it = iter(runs)
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: next(it))
    monkeypatch.setattr(omabench, "save_profile",
                        lambda prof, *a, **k: saved.update(prof) or "p")
    monkeypatch.setattr(omabench, "export_curve", lambda *a, **k: "x")
    rc = omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="2", runs=2, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    pts = [p for p in saved["curve"] if p.get("lanes") == 2]
    assert len(pts) == 1
    assert pts[0]["valid"] is False, (
        "a clean first run must not vouch for a run that queued")
    assert "queue peaked at 3" in (pts[0]["note"] or "")
    assert pts[0]["peak_queue"] == 3, "peaks must aggregate, not inherit run 1"
    assert pts[0]["n_samples"] == 4
    assert pts[0]["lanes"] == 2, "the point must carry the lane count it measured"
    assert rc == 0


def test_a_point_always_carries_its_lane_count(monkeypatch, tmp_path):
    # A run summary that lacks `lanes` used to produce a lane-less point, which
    # save_profile sorts as lane 0 and the axis cannot place.
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"name": "M", "backend": "basalt",
                                         "model": "m", "parallel": 4,
                                         "max_context": 100, "ctx": 100})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"total_slots": 4})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: (True, "idle"))
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(omabench, "CURVES_DIR", str(tmp_path / "curves"))
    monkeypatch.setattr(omabench, "run_batch",
                        lambda *a, **k: {"lane_med": 100.0, "lane_min": 100.0,
                                         "lane_max": 100.0, "cumulative": 100.0,
                                         "ttft_med": 0.2, "valid": True,
                                         "note": None, "peak_active": 1,
                                         "peak_queue": 0, "ok": 1, "failed": 0,
                                         "ts": 1})
    monkeypatch.setattr(omabench, "export_curve", lambda *a, **k: "x")
    omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="3", runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    prof = omabench.load_profile(omabench.shape(), slots=4)
    assert [p["lanes"] for p in prof["curve"]] == [3], (
        "sweep wrote a point whose lane count is %r; it would sort as lane 0"
        % [p.get("lanes") for p in prof["curve"]])


def test_knee_and_export_ignore_a_laundered_point():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0,
            "cumulative": 500.0, "valid": True, "n_samples": 1},
           {"kind": "sweep", "lanes": 2, "lane_med": 120.0,
            "cumulative": 240.0, "valid": False, "n_samples": 1}]
    assert omabench.knee(pts, 0.7) == 1
    assert "|2 " not in omabench.curve_line("M", omabench.avg_curve(pts), 1,
                                            stamp=0), (
        "an invalid lane must not reach the widget's line")


# ---- F2: the blend weights by sample count ------------------------------

def test_four_sweep_runs_outrank_three_observations():
    pts = [{"kind": "sweep", "lanes": 2, "lane_med": 400.0, "cumulative": 800.0,
            "valid": True, "n_samples": 4},
           {"kind": "passive", "lanes": 2, "lane_med": 200.0, "n": 3}]
    out = omabench.avg_curve(pts)
    assert len(out) == 1
    expect_weighted = round((400.0 * 4 + 200.0 * 3) / 7, 1)
    assert abs(out[0]["lane_med"] - expect_weighted) < 0.01, (
        "sweep evidence must carry its sample count, not a flat 1.0")
    assert out[0]["n_sweep"] == 4 and out[0]["n_obs"] == 3
    assert out[0]["measured"] is True


def test_a_list_valued_weight_cannot_crash_the_blend():
    # The old weight term read `requests`, which cmd_sweep nulls deliberately
    # and which would have raised float(list) had it ever held the list.
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 300.0, "cumulative": 300.0,
            "valid": True, "requests": [{"ok": True}]}]
    out = omabench.avg_curve(pts)
    assert out and out[0]["lane_med"] == 300.0


# ---- F4: report knees on the blend, and never goes silent ---------------

def _report_env(monkeypatch, tmp_path, merged):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"name": "M", "backend": "basalt",
                                         "model": "m", "parallel": 4,
                                         "max_context": 100, "ctx": 100})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"total_slots": 4})
    monkeypatch.setattr(omabench, "combined_curve", lambda *a, **k: merged)
    return merged


MERGED = [
    {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
     "valid": True},
    {"kind": "sweep", "lanes": 2, "lane_med": 400.0, "cumulative": 800.0,
     "valid": True},
    {"kind": "passive", "lanes": 2, "lane_med": 100.0, "n": 4},
]


def test_report_knee_matches_the_blended_knee(monkeypatch, tmp_path, capsys):
    _report_env(monkeypatch, tmp_path, [dict(p) for p in MERGED])
    rc = omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False,
        svg=str(tmp_path / "g.svg")))
    out = capsys.readouterr().out
    assert rc == 0
    assert "knee: lanes ≤1" in out, (
        "report published a knee that is not the blended knee; the table, the "
        "graph marker and the widget must agree")
    # Comparing the printed knee with the drawn one. Recomputing knee(avg_curve(
    # MERGED)) and comparing it with itself, as this assertion used to, cannot
    # fail: it restates the implementation instead of checking the artefact.
    svg = io.open(str(tmp_path / "g.svg")).read()
    assert 'knee at 1<' in svg, (
        "the table says lane 1 and the graph marker is somewhere else: %r"
        % [seg for seg in svg.split(">") if "knee at" in seg])
    assert "knee at 2" not in svg


def test_report_says_so_when_there_is_no_knee(monkeypatch, tmp_path, capsys):
    _report_env(monkeypatch, tmp_path,
                [{"kind": "sweep", "lanes": 3, "lane_med": 100.0,
                  "cumulative": 300.0, "valid": True}])
    rc = omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False,
        svg=str(tmp_path / "g.svg")))
    out = capsys.readouterr().out
    assert rc == 0
    assert "no knee yet" in out, ("silence reads exactly like 'the knee is at "
                                  "lane 1' to whoever is reading this")


# ---- F5: no request ring means no capture, said out loud ----------------

def test_scrape_requests_refuses_a_backend_without_a_ring():
    import pytest
    with pytest.raises(RuntimeError):
        omabench.scrape_requests("http://127.0.0.1:9", "llama")


def test_watch_refuses_a_backend_without_a_ring(monkeypatch, tmp_path, capsys):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"name": "M", "backend": "llama",
                                         "model": "m", "parallel": 2})
    rc = omabench.cmd_watch(argparse.Namespace(
        url="http://127.0.0.1:9", minutes=0.01, interval=0.01, quiet=True))
    capsys.readouterr()
    assert rc == 2
    assert not os.path.isdir(omabench.STATE_DIR) or not os.listdir(
        omabench.STATE_DIR), "a refused capture must not leave a file behind"


# ---- F6: a corrupt profile is parked, never silently emptied ------------

def test_corrupt_profile_is_parked_and_history_survives(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    sh = {"name": "M", "backend": "basalt", "ctx": 100, "max_context": 100}
    omabench.save_profile({"curve": [{"kind": "sweep", "lanes": 1,
                                      "lane_med": 535.0,
                                      "cumulative": 535.0,
                                      "valid": True}]}, sh, slots=4)
    path = omabench.profile_path(sh, slots=4)
    raw = open(path).read()
    # A stray byte makes the file unreadable while keeping the bytes worth
    # recovering; truncating it would destroy them on its own and prove
    # nothing about the parking behaviour.
    open(path, "w").write(raw + "\n}\n")
    prof = omabench.load_profile(sh, slots=4)
    parked = [f for f in os.listdir(os.path.dirname(path))
              if ".corrupt-" in f]
    assert parked, ("a corrupt profile was read as 'no data' in place; the next "
                    "save would have replaced it and lost 535.0 forever")
    prof["curve"].append({"kind": "sweep", "lanes": 2, "lane_med": 300.0,
                          "cumulative": 600.0, "valid": True})
    omabench.save_profile(prof, sh, slots=4)
    saved = open(path).read()
    parked_content = open(os.path.join(os.path.dirname(path),
                                       parked[0])).read()
    assert "535" in parked_content, "the parked copy must keep the lost point"
    assert "535" not in saved


# ---- F7/F8: no crash classes left in report -----------------------------

def test_rateless_batch_is_invalid_and_the_svg_still_renders():
    summ = omabench.summarize([{"ok": False, "tok_s": None, "ttft_s": None}],
                              lanes=1, tokens=8, runs=1,
                              peak={"active": 1, "queue": 0,
                                    "total_slots": 4}, vram_used_gib=None)
    assert summ["valid"] is False and summ["lane_med"] is None
    svg = omabench.render_svg([{"kind": "sweep", "lanes": 1, "lane_med": None,
                                "cumulative": None, "valid": True}], title="t")
    assert "<svg" in svg


def test_requests_without_timestamps_are_dropped_not_bucketed():
    obs = omabench.observed_curve([{"start": None, "duration_s": 4.0,
                                    "decode_tok_s": 100.0}
                                   for _ in range(3)], min_n=1)
    assert obs == [], "no usable timestamp is not evidence of a lane count"
    mixed = ([{"start": None, "duration_s": 4.0, "decode_tok_s": 100.0}]
             + [{"start": 1000.0 + i, "duration_s": 4.0, "decode_tok_s": 100.0}
                for i in range(3)])
    out = omabench.observed_curve(mixed, min_n=1)
    assert all(o["lanes"] is not None for o in out)


# ---- F10: curve must never clobber a good widget line -------------------

def test_curve_refuses_to_overwrite_a_good_export(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    os.makedirs(omabench.CURVES_DIR, exist_ok=True)
    good = "M|1700000000|2|4 0|1 535 535|2 349 697"
    cfile = os.path.join(omabench.CURVES_DIR, "m.txt")
    io.open(cfile, "w").write(good + "\n")
    monkeypatch.setattr(omabench, "shape",
                        lambda *a, **k: {"name": "M", "backend": "basalt",
                                         "model": "m", "parallel": None,
                                         "max_context": 100, "ctx": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: None)
    monkeypatch.setattr(omabench, "combined_curve", lambda *a, **k: [])
    rc = omabench.cmd_curve(argparse.Namespace(url="http://127.0.0.1:9",
                                               min_ratio=0.7, refresh=True))
    assert io.open(cfile).read().strip() == good, (
        "an unreadable engine must not be able to blank the widget's curve")
    assert rc == 3, "3 is the documented 'refused, existing file intact' code"


def test_a_pipe_in_a_model_name_cannot_shift_the_fields():
    line = omabench.curve_line("Bad|Name", [], stamp=7)
    f = line.split("|")
    assert len(f) == 5, ("field 0 must not be able to add fields: %r" % line)
    assert "|" not in f[0] and " " in f[0], f[0]
    assert f[0] == "Bad Name", f[0]
    assert f[1] == "7", "the stamp must stay in field 1, not drift into the knee"
    line = omabench.curve_line("two\nlines", [], stamp=7)
    assert len(line.split("|")) == 5 and "\n" not in line


# ===== round 3: holes left by my own round-1 fixes =========================
# The third review wave showed seven of the round-1 fixes were partial. Each
# test below failed against the round-2 module (0125c37) and passes now; the
# two-predicate blanking bug in particular survived round 1 because the guard
# asked "is the blend empty" while the renderer asked "is this point valid".

def _queued(lanes, rate=120.0):
    """A measured point whose batch hit the queue.

    It carries a (depressed) rate, because that is what a queued batch actually
    produces. A rateless point is dropped by avg_curve entirely, which is the
    different case the old guard already happened to catch."""
    return {"ts": 1, "kind": "sweep", "lanes": lanes, "lane_med": rate,
            "cumulative": None, "runs": 1, "n_samples": 1,
            "peak_active": lanes, "peak_queue": 2, "valid": False,
            "note": "queue peaked at 2"}


def _good(lanes, rate):
    return {"ts": 1, "kind": "sweep", "lanes": lanes, "lane_med": rate,
            "cumulative": rate * lanes, "runs": 1, "n_samples": 1,
            "peak_active": lanes, "peak_queue": 0, "valid": True,
            "note": None, "vram_used_gib": 10.0}


def test_only_invalid_points_cannot_blank_the_widget_line(monkeypatch, tmp_path):
    # avg_curve KEEPS invalid points and flags them; curve_line FILTERS them out.
    # So `if not blended` was never the emptiness test the comment claimed: a
    # curve whose every lane queued passed every guard and wrote a payload with
    # zero points, flipping the panel to "none for this model yet".
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    os.makedirs(omabench.CURVES_DIR, exist_ok=True)
    good = "M|1700000000|2|8 0|1 535 535|2 349 697"
    cfile = os.path.join(omabench.CURVES_DIR, "m.txt")
    io.open(cfile, "w").write(good + "\n")
    blended = omabench.avg_curve([_queued(1, 120.0), _queued(2, 90.0)])
    assert blended, "if the blend were empty this test would prove nothing"
    assert not omabench._emittable(blended), "nothing here should be displayable"
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "combined_curve",
                        lambda *a, **k: [_queued(1, 120.0),
                                         _queued(2, 90.0)])
    rc = omabench.cmd_curve(argparse.Namespace(url="http://127.0.0.1:9",
                                               min_ratio=0.7, refresh=True))
    assert io.open(cfile).read().strip() == good, (
        "a curve of only queued points blanked the file the panel renders")
    assert rc == 3, "3 is the documented 'refused, existing file intact' code"


def test_export_curve_refuses_an_empty_payload_rather_than_writing_it(tmp_path):
    # The rule lives next to the write, so no caller can forget it the way both
    # round-1 callers did.
    curves = str(tmp_path / "curves")
    with pytest.raises(omabench.EmptyCurve):
        omabench.export_curve("M", [_queued(1)], curves_dir=curves)
    assert not os.path.exists(os.path.join(curves, "m.txt"))


def test_sweep_leaves_a_good_curve_alone_when_every_batch_queues(monkeypatch,
                                                                  tmp_path):
    # The per-lane export runs unattended mid-sweep and had NO guard at all.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    os.makedirs(omabench.CURVES_DIR, exist_ok=True)
    good = "M|1700000000|2|4 0|1 535 535|2 349 697"
    cfile = os.path.join(omabench.CURVES_DIR, "m.txt")
    io.open(cfile, "w").write(good + "\n")
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: (True, ""))
    monkeypatch.setattr(omabench, "door_connections", lambda *a: 0)
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: _queued(1))
    omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="1", runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert io.open(cfile).read().strip() == good, (
        "one queued batch erased the curve the widget is showing")


def test_watch_survives_one_failed_scrape(monkeypatch, tmp_path, capsys):
    # Removing the blanket `except Exception` from scrape_requests was right for
    # a ringless backend, but the loop needs a transport catch or a 120-minute
    # capture dies at minute 4 with a traceback and never prints its summary.
    _sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError("timed out")
        return (1, 0)

    monkeypatch.setattr(omabench, "watch_once", flaky)
    rc = omabench.cmd_watch(argparse.Namespace(
        url="http://127.0.0.1:9", minutes=0.005, interval=0.0, quiet=True))
    assert calls["n"] >= 3, "the loop stopped at the first failure"
    assert rc == 0
    assert "sample failed" in capsys.readouterr().out

def _watch_identity_fixture(monkeypatch, tmp_path, shapes):
    """cmd_watch with `shapes` as the successive model.json contents and a stub
    watch_once that records which identity each sample was tagged with."""
    _sandbox(monkeypatch, tmp_path)
    seen_shapes = []

    def fake_shape(*a, **k):
        sh = shapes[min(len(seen_shapes), len(shapes) - 1)]
        if isinstance(sh, Exception):
            raise sh
        return dict(sh)

    tagged = []

    def spy(base, backend, sh, seen, path, first_pass=False,
            identity_stale=False):
        seen_shapes.append(sh)
        tagged.append((sh.get("name"), identity_stale))
        return (1, 0)

    monkeypatch.setattr(omabench, "shape", fake_shape)
    monkeypatch.setattr(omabench, "watch_once", spy)
    omabench.cmd_watch(argparse.Namespace(
        url="http://127.0.0.1:9", minutes=0.005, interval=0.0, quiet=True))
    return tagged

FN = {"name": "Flash-Next", "backend": "basalt", "parallel": 4, "max_context": 100}
QW = {"name": "Qwen4", "backend": "basalt", "parallel": 4, "max_context": 100}

def test_a_capture_spanning_a_model_swap_adopts_the_new_model(monkeypatch,
                                                             tmp_path,
                                                             capsys):
    # cmd_watch used to read model.json ONCE and stamp that name on every row for
    # hours. A swap inside a long window labelled the new model's traffic with
    # the old model's name — and as an ATTESTED name, so it cleared every untagged
    # filter and moved Qwen4's numbers into Flash-Next's curve.
    tagged = _watch_identity_fixture(monkeypatch, tmp_path, [FN, QW])
    names = [n for n, _ in tagged]
    assert names[0] == "Flash-Next"
    assert "Qwen4" in names, "the capture kept crediting the swapped-out model"
    assert all(n for n in names)
    assert "identity →" in capsys.readouterr().out

def test_a_half_written_model_json_samples_as_unattributed(monkeypatch, tmp_path):
    # A swap leaves model.json briefly unreadable. Refusing to sample loses the
    # traffic; sampling under the last-known name lies about it. So sample, and
    # mark the rows as unattested so they are kept and excluded.
    tagged = _watch_identity_fixture(
        monkeypatch, tmp_path,
        [FN, omabench.ConfigUnreadable("model.json:Expecting property name")])
    flags = [s for _, s in tagged]
    assert flags[0] is False and flags[-1] is True
    assert all(n == "Flash-Next" for n, _ in tagged)   # last-known name, flagged

def test_a_stale_sample_is_written_as_legacy(tmp_path, monkeypatch):
    # The flag has to survive into the file, because `legacy` is the one marker
    # every downstream curve already excludes.
    monkeypatch.setattr(omabench, "engine_state", lambda base, backend: {
        "active": 0, "queued": 0, "total_slots": 4})
    monkeypatch.setattr(omabench, "scrape_requests", lambda base, backend: [])
    path = str(tmp_path / "passive-x.jsonl")
    omabench.watch_once("http://x", "basalt", FN, set(), path,
                        identity_stale=True)
    row = json.loads(open(path).read().strip())
    assert row["legacy"] is True and row["identity_stale"] is True
    assert row["engine"] == "Flash-Next"

def test_a_backend_change_stops_the_capture_instead_of_draining_it(monkeypatch,
                                                                   tmp_path,
                                                                   capsys):
    # The per-request ring is a basalt feature. Swapping to another runtime is
    # not a rename: every remaining minute of a 12-hour window would be a miss.
    llama = {"name": "Other", "backend": "llama.cpp", "parallel": 4,
             "max_context": 100}
    tagged = _watch_identity_fixture(monkeypatch, tmp_path, [FN, llama])
    assert [n for n, _ in tagged] == ["Flash-Next"]      # stopped, did not drain
    assert "backend changed" in capsys.readouterr().out


def test_a_profile_that_cannot_be_read_is_not_no_measurements(monkeypatch,
                                                               tmp_path):
    # Absent is a fact about history; EACCES is a fact about permissions. Reading
    # the second as the first made `report` say "run sweep first" about data the
    # owner still holds, and let `sweep` overwrite it.
    _sandbox(monkeypatch, tmp_path)
    sh = {"name": "M", "max_context": 100, "parallel": 4}
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions, so this fixture proves "
                    "nothing under a root run")
    path = tmp_path / "profiles" / "m-ctx100-slots4.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ctx": 100, "slots": 4,
                                "curve": [_good(1, 535.0)]}))
    os.chmod(path, 0)
    try:
        with pytest.raises(omabench.ProfileUnreadable):
            omabench.load_profile(sh, slots=4)
    finally:
        os.chmod(path, 0o644)


def test_main_refuses_an_unreadable_profile_instead_of_printing_no_data(
        monkeypatch, tmp_path, capsys):
    _sandbox(monkeypatch, tmp_path)
    io.open(omabench.MODEL_JSON, "w").write(json.dumps(
        {"name": "M", "backend": "basalt", "parallel": 4, "max_context": 100}))

    def boom(*a, **k):
        raise omabench.ProfileUnreadable("profile is not readable")

    # engine_state is stubbed too: this test must not be able to reach :6969.
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "load_profile", boom)
    rc = omabench.main(["report"])
    assert rc == 2, "a read failure must not look like an empty history"
    assert "not readable" in capsys.readouterr().err


def test_every_subcommand_applies_the_same_backend_gate(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "sglang", "parallel": 4, "max_context": 100})

    def boom(*a, **k):
        raise AssertionError("the engine must not be queried after a refusal")

    monkeypatch.setattr(omabench, "engine_state", boom)
    for argv in (["sweep"], ["report"], ["curve"], ["watch"]):
        assert omabench.main(argv) == 2, f"{argv[0]} measured an unsupported backend"
    # and curve --refresh, the one that writes the widget's file, especially
    assert omabench.main(["curve", "--refresh"]) == 2


def test_a_capitalised_backend_is_the_same_runtime(monkeypatch, tmp_path):
    # Three gates disagreed about case: sweep compared raw and refused the only
    # command that produces data, while report and watch accepted the boot.
    sh = omabench.shape({"name": "M", "backend": "Basalt", "parallel": 4})
    assert sh["backend"] == "basalt"
    assert omabench._refuse_unsupported(sh, "sweep") is None


def test_refusal_message_survives_a_shape_without_a_backend():
    # The guard tested .get() and printed sh[...]: a KeyError instead of a
    # refusal, for exactly the malformed input the guard exists to reject.
    assert omabench._refuse_unsupported({"name": "x"}, "curve") == 2


def test_a_sweep_that_measured_nothing_does_not_report_success(monkeypatch,
                                                               tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    io.open(omabench.MODEL_JSON, "w").write(json.dumps(
        {"name": "M", "backend": "basalt", "parallel": 4, "max_context": 100}))
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "wait_idle",
                        lambda *a, **k: (False, "engine busy"))
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: pytest.fail(
        "run_batch fired while the gate was shut"))
    rc = omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="1,2", runs=2, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert rc != 0, "nothing was measured, nothing was written, exit said success"


def test_sweep_refuses_a_slotless_boot_before_generating_load(monkeypatch,
                                                              tmp_path):
    # sweep accepted a slotless boot, spent GPU minutes, wrote *-slotsNone.json,
    # and then `curve` refused to export it.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": None, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": None, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: pytest.fail(
        "load was generated for a boot that cannot be attributed"))
    rc = omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes=None, runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert rc == 2


def test_a_point_aggregates_counters_and_peaks_not_run_one(monkeypatch, tmp_path):
    # dict(runs[0]) left wall_s / tokens / ok / failed / vram_used_gib inheriting
    # the first batch: one JSON object reporting ok=2 beside n_samples=4.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    n = {"i": 0}

    def two(url, model, backend, lanes, tokens, temperature, timeout, **k):
        n["i"] += 1
        p = _good(1, 100.0 * n["i"])
        p.update({"wall_s": 2.1 * n["i"], "tokens": 16 * n["i"], "ok": 2,
                  "failed": n["i"], "vram_used_gib": 60.0 * n["i"],
                  "peak_active": lanes, "peak_queue": n["i"],
                  "lane_min": 100.0, "lane_max": 100.0, "ttft_med": 1.0,
                  "engine_slots": 4, "requests": 2})
        return p

    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: (True, ""))
    monkeypatch.setattr(omabench, "door_connections", lambda *a: 0)
    monkeypatch.setattr(omabench, "run_batch", two)
    omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="1", runs=2, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    pt = omabench.load_profile(omabench.shape(), slots=4)["curve"][0]
    assert pt["ok"] == 4, "ok counted one batch while n_samples counted two"
    assert pt["failed"] == 3, "a point claimed zero failures while noting a queue"
    assert pt["tokens"] == 48
    assert pt["vram_used_gib"] == 120.0, "a peak inherited run 1 instead of the max"
    assert pt["wall_s"] == pytest.approx(3.15), \
        "one-batch scalars should follow the median rule"


def test_two_corrupt_reads_in_one_second_park_two_copies(monkeypatch, tmp_path):
    # Parking exists to preserve bytes we cannot read; os.replace onto a name
    # built from second-resolution time silently discarded the first copy.
    _sandbox(monkeypatch, tmp_path)
    sh = {"name": "M", "max_context": 100, "parallel": 4}
    path = tmp_path / "profiles" / "m-ctx100-slots4.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(omabench.time, "time", lambda: 1700000000.0)
    for gen in (b"GENERATION-ONE{{{", b"GENERATION-TWO{{{"):
        path.write_bytes(gen)
        omabench.load_profile(sh, slots=4)
    parked = sorted(f.name for f in path.parent.iterdir() if ".corrupt-" in f.name)
    assert len(parked) == 2, f"one generation was silently overwritten: {parked}"
    bodies = [io.open(path.parent / n, "rb").read() for n in parked]
    assert b"GENERATION-ONE{{{" in b"".join(bodies)


def test_svg_legend_advertises_only_marks_it_actually_drew():
    svg = omabench.render_svg([_good(1, 500.0), _queued(2, None)], 0, "legend")
    assert "queued" not in svg, (
        "the legend promises a red-diamond series the plot contains none of")
    assert omabench.RED not in svg


def test_a_curve_with_no_rates_says_so_instead_of_faking_an_axis():
    # The old fallback invented a 1.0 scale: gridlines labelled 0 and 1 tok/s
    # around an empty plot, indistinguishable from a very slow model.
    svg = omabench.render_svg([_queued(1, None)], 0, "empty")
    assert "no data" in svg, "a chart with nothing in it should say so"
    svg = omabench.render_svg([{"ts": 1, "kind": "sweep", "lanes": 1,
                                "lane_med": None, "cumulative": None,
                                "valid": True, "n_samples": 1}], 0, "rateless")
    assert "no data" in svg


# ===== round 4: the last two findings from the third wave =================

def test_a_lane_poisoned_by_one_queued_batch_recovers_on_a_clean_resweep(
        tmp_path, monkeypatch):
    # avg_curve used to take `all(valid)` over every point ever stored for a
    # lane, so one collided batch kept that lane off the axis permanently: the
    # clean re-sweep appended a good point, the lane still read invalid,
    # curve_line dropped it, and the knee stayed pinned one lane low with
    # hand-editing profile JSON as the only cure.
    old = _good(4, 120.0)
    old.update({"ts": 1000, "valid": False, "note": "queue peaked at 2",
                "peak_queue": 2})
    fresh = _good(4, 260.0)
    fresh["ts"] = 2000
    solo = _good(1, 500.0)
    solo["ts"] = 2000
    blended = omabench.avg_curve([solo, old, fresh])
    lane4 = [p for p in blended if p["lanes"] == 4][0]
    assert lane4["valid"] is True, (
        "a clean re-sweep must be able to clear a lane's old contamination")
    assert lane4["lane_med"] == 260.0, (
        "a clean lane must show its clean measurement, not a blend with the "
        "contaminated one (got %r)" % lane4["lane_med"])
    assert omabench.knee(blended, 0.5) == 4, (
        "the knee is still pinned by a lane the machine can actually serve")


def test_a_lane_with_only_contaminated_evidence_stays_invalid():
    # The other half of the rule: recency must not become laundering.
    bad = _good(2, 110.0)
    bad.update({"valid": False, "note": "queue peaked at 3", "peak_queue": 3})
    blended = omabench.avg_curve([_good(1, 500.0), bad])
    lane2 = [p for p in blended if p["lanes"] == 2][0]
    assert lane2["valid"] is False
    assert not omabench._emittable(blended) or len(
        [p for p in omabench._emittable(blended) if p["lanes"] == 2]) == 0, \
        "an invalid lane must not reach the widget's line"


def test_a_url_without_a_port_refuses_rather_than_crashing(monkeypatch):
    # int("http://localhost".rsplit(":")[-1]) raised straight out of the gate.
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"active": 0, "queued": 0})
    monkeypatch.setattr(omabench, "door_connections", lambda *a, **k: 0)
    ok, why = omabench.wait_idle("http://localhost", "basalt", wait=0.1)
    assert ok is False
    assert "port" in why, why


def test_report_accepts_a_bare_svg_filename(monkeypatch, tmp_path):
    # os.makedirs(os.path.dirname("out.svg")) == os.makedirs("") -> FileNotFoundError
    _sandbox(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    io.open(omabench.MODEL_JSON, "w").write(json.dumps(
        {"name": "M", "backend": "basalt", "parallel": 4, "max_context": 100}))
    sh = omabench.shape()
    prof = {"identity": {}, "ctx": 100, "slots": 4, "curve": [_good(1, 500.0)]}
    omabench.save_profile(prof, sh, slots=4)
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    rc = omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False, svg="bare.svg"))
    assert rc == 0
    assert (tmp_path / "bare.svg").exists()


def test_a_failed_curve_export_does_not_abort_the_ladder(monkeypatch, tmp_path):
    # Round 1 claimed this behaviour in a print() and never tested it: the
    # widget's file is a convenience, and losing it must not discard the GPU
    # minutes already spent measuring the remaining lanes.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    fired = []

    def boom(*a, **k):
        raise OSError("disk full")

    def batch(url, model, backend, lanes, tokens, temperature, timeout, **k):
        fired.append(lanes)
        return _good(lanes, 400.0 - 50.0 * lanes)

    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: (True, ""))
    monkeypatch.setattr(omabench, "door_connections", lambda *a: 0)
    monkeypatch.setattr(omabench, "run_batch", batch)
    monkeypatch.setattr(omabench, "export_curve", boom)
    omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="1,2,3", runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert fired == [1, 2, 3], "an export failure aborted the remaining lanes"
    prof = omabench.load_profile(omabench.shape(), slots=4)
    assert [p["lanes"] for p in prof["curve"]] == [1, 2, 3], \
        "the measurements themselves were lost with the export"


def test_the_idle_gate_is_re_checked_before_every_batch(monkeypatch, tmp_path):
    # Round 1 also only asserted the gate exists. If it were sampled once per
    # lane, a household request between batches would be measured as capacity.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    gate = iter([(True, ""), (False, "someone started a turn"), (True, "")])
    fired = []

    def batch(url, model, backend, lanes, tokens, temperature, timeout, **k):
        fired.append(lanes)
        return _good(lanes, 400.0)

    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "wait_idle", lambda *a, **k: next(gate))
    monkeypatch.setattr(omabench, "door_connections", lambda *a: 0)
    monkeypatch.setattr(omabench, "run_batch", batch)
    omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="2", runs=3, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert len(fired) == 2, (
        "three runs asked for three gate checks; a busy engine between batches "
        "must cost that batch, not become a measurement")


def test_the_newest_point_decides_validity_in_both_directions():
    # Without a test in this second direction, "validity follows the newest
    # point" could be implemented as "any clean point wins" and still pass.
    clean_then_dirty = [_good(3, 300.0),
                        dict(_good(3, 120.0), ts=2000, valid=False,
                             note="queue peaked at 2", peak_queue=2)]
    clean_then_dirty[0]["ts"] = 1000
    lane = [p for p in omabench.avg_curve(clean_then_dirty) if p["lanes"] == 3][0]
    assert lane["valid"] is False, (
        "the most recent evidence queued; an older clean point must not vouch "
        "for the current boot")
    dirty_then_clean = [dict(_good(3, 120.0), ts=1000, valid=False,
                             note="queue peaked at 2", peak_queue=2),
                        dict(_good(3, 300.0), ts=2000)]
    lane = [p for p in omabench.avg_curve(dirty_then_clean) if p["lanes"] == 3][0]
    assert lane["valid"] is True


# ===== round 5: findings from the final verification wave =================

def test_the_cumulative_blend_uses_the_same_clean_evidence_as_the_rate():
    # Round 4 routed contaminated points out of lane_med and left them in the
    # cumulative blend, so a recovered lane printed a clean rate beside a
    # ceiling still dragged by the queued batch, and the row stopped making
    # arithmetic sense.
    dirty = dict(_good(4, 120.0), ts=1000, valid=False, peak_queue=2,
                 cumulative=480.0, note="queue peaked at 2")
    clean = dict(_good(4, 260.0), ts=2000, cumulative=1040.0)
    lane = [p for p in omabench.avg_curve([dirty, clean]) if p["lanes"] == 4][0]
    assert lane["lane_med"] == 260.0
    assert lane["cumulative"] == 1040.0, (
        "the cumulative still averaged the queued batch: %r" % lane["cumulative"])
    assert lane["cumulative"] == lane["lane_med"] * 4, (
        "one row cannot report 260 per lane and a ceiling that is not 4x it")


def test_a_lane_backed_by_enough_observations_can_set_the_knee():
    # Salt's ruling, 2026-12-06: "the knee should be able to come from passive
    # sweeps too. the passive is more accurate than our scan anyways."  This
    # replaces the old policy test, which demanded knee()==1 here: that rule
    # made the knee unobtainable on the machine it ships for, because the live
    # store held 649 passive observations and `0 lane samples`, so the widget
    # could never mark a knee at all while its chart showed four lanes.
    blended = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "n_samples": 1, "valid": True, "ts": 1},
        {"kind": "passive", "lanes": 4, "lane_med": 480.0, "n": 50},
        {"kind": "passive", "lanes": 8, "lane_med": 470.0, "n": 50},
    ])
    assert [p for p in blended if p["lanes"] == 8][0]["measured"] is False
    assert omabench.knee(blended, 0.5) == 8, (
        "passive observations still cannot set the knee")
    assert omabench.knee(blended, 0.5, with_source=True) == (8, "passive"), (
        "the caller cannot tell a swept recommendation from an inferred one")


def test_the_knee_survives_a_machine_that_has_never_been_swept():
    # The whole point of the ruling: four lanes of real traffic and no sweep on
    # record is a normal state for this box, and it must produce advice.
    blended = omabench.avg_curve([
        {"kind": "passive", "lanes": 1, "lane_med": 500.0, "n": 40},
        {"kind": "passive", "lanes": 3, "lane_med": 460.0, "n": 40},
        {"kind": "passive", "lanes": 7, "lane_med": 200.0, "n": 40},
    ])
    assert omabench.knee(blended, 0.5) == 3
    assert omabench.knee(blended, 0.5, with_source=True) == (3, "passive")


def test_a_thin_passive_lane_cannot_pin_the_knee():
    # Passive is admitted; one coincidental pair of requests is not a
    # measurement of a lane. `lanes` on an observation is INFERRED by
    # est_concurrency, and the knee is a lane count, so the floor is the only
    # thing between an accident of timing and the recommendation.
    thin = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "n_samples": 1, "valid": True, "ts": 1},
        {"kind": "passive", "lanes": 6, "lane_med": 490.0,
         "n": omabench.MIN_OBS_FOR_KNEE - 1},
    ])
    assert omabench.knee(thin, 0.5) == 1, (
        "a lane with fewer than MIN_OBS_FOR_KNEE observations set the knee")
    thick = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "n_samples": 1, "valid": True, "ts": 1},
        {"kind": "passive", "lanes": 6, "lane_med": 490.0,
         "n": omabench.MIN_OBS_FOR_KNEE},
    ])
    assert omabench.knee(thick, 0.5) == 6, (
        "the floor is not metatable: a lane that clears it is still ignored")


def test_untagged_observations_do_not_count_toward_the_knee_floor():
    # Admitting passive was Salt's call. A guess about WHICH MODEL the traffic
    # belongs to was never part of it, so observations resting on an untagged
    # legacy capture do not count toward MIN_OBS_FOR_KNEE.
    blended = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "n_samples": 1, "valid": True, "ts": 1},
        {"kind": "passive", "lanes": 5, "lane_med": 480.0, "n": 40,
         "legacy": True},
    ])
    lane = [p for p in blended if p["lanes"] == 5][0]
    assert lane["n_obs"] == lane["n_obs_legacy"] == 40, (
        "the untagged weight is not separable, so the floor could not exclude it")
    assert omabench.knee(blended, 0.5) == 1, (
        "traffic attributed by guesswork helped set the recommendation")


def test_the_exported_knee_carries_its_evidence_suffix():
    # The panel reads the knee with parseInt, which stops at the letter, so the
    # suffix is free to an old card and the new one can say what the number
    # rests on. A line without a suffix must stay blank when there is no knee.
    swept = omabench.avg_curve([
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "n_samples": 1, "valid": True, "ts": 1},
        {"kind": "sweep", "lanes": 2, "lane_med": 400.0, "cumulative": 800.0,
         "n_samples": 1, "valid": True, "ts": 2},
    ])
    kn, src = omabench.knee(swept, 0.5, with_source=True)
    assert omabench.curve_line("M", swept, kn, src).split("|")[2] == "2s"
    inferred = omabench.avg_curve([
        {"kind": "passive", "lanes": 1, "lane_med": 500.0, "n": 40},
        {"kind": "passive", "lanes": 2, "lane_med": 400.0, "n": 40},
    ])
    kn, src = omabench.knee(inferred, 0.5, with_source=True)
    assert omabench.curve_line("M", inferred, kn, src).split("|")[2] == "2p"
    assert omabench.curve_line("M", swept, None, None).split("|")[2] == ""


def test_curve_prints_and_writes_the_same_knee_field(monkeypatch, tmp_path,
                                                    capsys):
    # cmd_curve formats the widget's line TWICE, once for stdout (what the
    # operator reads) and once for the file (what the panel draws). A change that
    # reaches one and not the other ships a card that disagrees with the
    # terminal, and it did exactly that: the printed line carried the knee's
    # evidence suffix "2p" while the file got a bare "2", so the card printed
    # "knee at 2" with no provenance and the suffix looked like a QML bug.
    monkeypatch.setattr(omabench, "shape", lambda: {
        "name": "M", "max_context": 100, "parallel": 4, "backend": "basalt"})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda url, backend: {"total_slots": 4, "active": 0,
                                              "queued": 0})
    raw = [{"kind": "passive", "lanes": 1, "lane_med": 300.0, "n": 9},
           {"kind": "passive", "lanes": 2, "lane_med": 210.0, "n": 9}]
    monkeypatch.setattr(omabench, "combined_curve",
                        lambda sh, slots, stats=None, **kw: list(raw))
    monkeypatch.setattr(omabench, "CURVES_DIR", str(tmp_path / "curves"))
    rc = omabench.main(["curve", "--refresh"])
    printed = capsys.readouterr().out.strip().splitlines()[0]
    assert rc == 0, printed
    written = (tmp_path / "curves" / "m.txt").read_text().strip()
    a, b = printed.split("|"), written.split("|")
    assert a[2] == "2p", "the terminal lost the evidence suffix: %r" % a[2]
    assert b[2] == "2p", "the widget's file lost it: %r" % b[2]
    # Same name, same knee, same points. The stamp is allowed to differ by the
    # second between the two calls, and only that.
    assert a[0] == b[0] and a[3:] == b[3:], (printed, written)


def test_the_legacy_mark_survives_bucketing_and_reaches_the_blend():
    reqs = [{"start": 1000.0, "duration_s": 4.0, "decode_tok_s": 200.0 + i,
             "legacy": True} for i in range(4)]
    pts = omabench.observed_curve(reqs, min_n=3)
    assert pts and all(p["legacy"] is True for p in pts), (
        "load_passive's legacy mark was dropped at bucketing, so a November "
        "capture of an unknown model became indistinguishable from live traffic")
    lane = omabench.avg_curve(pts)[0]
    assert lane["n_obs_legacy"] == lane["n_obs"] == 4


def test_report_labels_rows_from_untagged_legacy_captures(monkeypatch, tmp_path,
                                                          capsys):
    _report_env(monkeypatch, tmp_path, [
        {"kind": "passive", "lanes": 2, "lane_med": 300.0, "n": 6,
         "source": "watch-20261114-161222.jsonl"},
    ])
    rc = omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False,
        svg=str(tmp_path / "g.svg")))
    out = capsys.readouterr().out
    assert rc == 0
    assert "untagged legacy capture" in out, (
        "attributed traffic was presented as this model's own real traffic")
    assert "Excluded from the knee" in out


def test_report_marks_a_cumulative_it_had_to_derive(monkeypatch, tmp_path,
                                                    capsys):
    # A passive point has no cumulative. Printing its per-lane rate under the
    # "cumulative" header made 300 tok/s at 2 lanes read as a 3x collapse.
    _report_env(monkeypatch, tmp_path, [
        {"kind": "passive", "lanes": 3, "lane_med": 210.0, "n": 5},
    ])
    omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False,
        svg=str(tmp_path / "g.svg")))
    out = capsys.readouterr().out
    assert "630" in out, "210 tok/s at 3 lanes must not print 210 as cumulative"
    assert "per-lane x lanes" in out


def test_a_name_that_slugs_to_nothing_is_refused_everywhere(monkeypatch, tmp_path):
    # The guard was `.strip()`, and the failure condition is an empty SLUG: a
    # name of pure punctuation or non-Latin script passes strip(), slugs to "",
    # and writes a hidden ".txt" the panel can never derive.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    name = "模型"
    assert omabench.slug(name) == ""
    with pytest.raises(ValueError):
        omabench.export_curve(name, [_good(1, 500.0)],
                              curves_dir=str(tmp_path / "c"))
    fired = []
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": name, "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: fired.append(1))
    rc = omabench.cmd_sweep(argparse.Namespace(
        url="http://127.0.0.1:9", model="m", lanes="1", runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=1, no_metrics=True, min_ratio=0.7))
    assert rc == 2 and not fired, "GPU minutes spent on an unattributable name"
    assert omabench.cmd_curve(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, refresh=True)) == 1


def test_a_gufo_boot_is_measurable(monkeypatch, tmp_path):
    # modelctl.sh writes backend "gufo" into model.json for a shipped preset and
    # config/probe.sh treats llama and gufo as one family; the tool refused it
    # while denying gufo was llama-family, killing the feature the bar kept
    # showing.
    st = omabench.shape({"name": "M", "backend": "gufo", "parallel": 4})
    assert omabench._refuse_unsupported(st, "sweep") is None


def test_an_unreadable_model_json_is_a_refusal_not_a_traceback(monkeypatch,
                                                               tmp_path, capsys):
    # modelctl.sh rewrites model.json during a model switch, so a truncated read
    # is a routine race. Exit 1 with a traceback looked like a tool bug.
    _sandbox(monkeypatch, tmp_path)
    io.open(omabench.MODEL_JSON, "w").write('{"name": "trunc')
    rc = omabench.main(["curve"])
    assert rc == 2, "a bad config file must not surface as an unhandled exception"
    assert "model.json" in capsys.readouterr().err


def test_watch_with_a_zero_window_does_not_advertise_a_file_that_is_not_there(
        monkeypatch, tmp_path, capsys):
    _sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "watch_once", lambda *a, **k: pytest.fail(
        "a zero-length window must not sample at all"))
    rc = omabench.cmd_watch(argparse.Namespace(
        url="http://127.0.0.1:9", minutes=0, interval=1, quiet=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "No file written" in out, out.strip().splitlines()[-1:]


def test_report_writes_its_svg_atomically(monkeypatch, tmp_path):
    # Profiles and the widget's line already go out tmp+rename; an interrupted
    # report left a half SVG at the canonical path to be read as a render bug.
    _report_env(monkeypatch, tmp_path, [
        {"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0,
         "valid": True}])
    target = tmp_path / "g.svg"
    seen = []
    real_replace = os.replace

    def spy(src, dst, *a, **k):
        seen.append(str(dst))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(omabench.os, "replace", spy)
    omabench.cmd_report(argparse.Namespace(
        url="http://127.0.0.1:9", min_ratio=0.7, json=False, svg=str(target)))
    assert target.exists()
    assert not (tmp_path / "g.svg.tmp").exists(), "left a staging file behind"
    assert str(target) in seen, (
        "report opened the canonical path directly; an interrupted run leaves a "
        "half-written SVG that reads later like a render bug")


def test_a_sweep_that_skipped_blames_the_actual_reason(monkeypatch, tmp_path,
                                                       capsys):
    # The headline used to assert "because the engine never went idle" for every
    # skip. With a mistyped --url the per-run line said "cannot read a port from
    # 'http://localhost'" while the summary sent the reader off chasing household
    # load, and the follow-up advice ("rerun with --lanes 1,4 on an idle engine")
    # reinforced the wrong diagnosis.
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": "M", "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state", lambda *a, **k: {
        "total_slots": 4, "vram_used_gib": 1.0, "vram_total_gib": 2.0})
    monkeypatch.setattr(omabench, "run_batch", lambda *a, **k: pytest.fail(
        "no load may be generated when the gate cannot be checked"))
    rc = omabench.cmd_sweep(argparse.Namespace(
        url="http://localhost", model="m", lanes="1,2", runs=1, tokens=8,
        temperature=0.0, timeout=5, wait=0.1, no_metrics=True, min_ratio=0.7))
    err = capsys.readouterr().err
    assert rc == 3
    assert "cannot read a port" in err, err
    assert "never went idle" not in err, (
        "the summary invented a cause the gate never reported")


# ---- model isolation -------------------------------------------------------
# One capture on this box (watch-20261114-161222.jsonl, 114 request rows)
# carries no model tag at all. Before the attribution rule, load_passive handed
# those rows to EVERY name asked: `load_passive("Some Other Model 70B")` and
# `load_passive("A Model That Does Not Exist")` both returned all 114. A hover
# card for model B could therefore be built entirely out of model A's traffic,
# which is the one thing a per-model table must never do.


def _capture(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _rows(engine, n=5, rate=210.0, shape=None):
    out = []
    for i in range(n):
        r = {"kind": "req", "time": float(i), "duration_s": 10.0,
             "decode_tok_s": rate, "id": "r%d" % i}
        if engine is not None:
            r["engine"] = engine
        if shape is not None:
            r["shape"] = shape
        out.append(r)
    return out


def _row_count(src):
    return sum(len(v) for v in src.values())


def test_untagged_rows_do_not_join_every_model_asked(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _capture(tmp_path / "sessions" / "watch-nov.jsonl", _rows(None))
    assert omabench.load_passive("Model A") == {}
    assert omabench.load_passive("Model B") == {}, (
        "one untagged capture must not populate every model's curve")
    for name in ("Model A", "Model B"):
        src = omabench.load_passive(name, include_untagged=True)
        assert _row_count(src) == 5, "the opt-in must still be able to see them"
        assert all(r.get("legacy") for reqs in src.values() for r in reqs), (
            "opted-in rows have to stay marked as guessed")


def test_rows_join_only_the_model_the_capture_names(monkeypatch, tmp_path):
    _sandbox(monkeypatch, tmp_path)
    _capture(tmp_path / "profiles" / "passive-a.jsonl", _rows("Model A"))
    assert _row_count(omabench.load_passive("Model A")) == 5
    assert omabench.load_passive("Model B") == {}
    assert omabench.load_passive("Model C") == {}


def test_file_level_engine_tag_covers_rows_missing_their_own(monkeypatch, tmp_path):
    # A `req` line that omits the engine must inherit the file's, not fall into
    # the untagged bucket and become available to every other model.
    _sandbox(monkeypatch, tmp_path)
    _capture(tmp_path / "profiles" / "passive-a.jsonl",
             [{"kind": "sample", "engine": "Model A", "t": 0.0, "active": 0,
               "queue": 0, "total_slots": 4}] + _rows(None))
    assert _row_count(omabench.load_passive("Model A")) == 5
    assert omabench.load_passive("Model B") == {}


def test_a_different_boot_of_the_same_model_does_not_merge(monkeypatch, tmp_path):
    # Same weights booted at 8 slots instead of 4 is a different measurement of
    # throughput per lane, so the two must not average into one curve point.
    _sandbox(monkeypatch, tmp_path)
    _capture(tmp_path / "profiles" / "passive-a.jsonl",
             _rows("M", shape={"name": "M", "max_context": 100, "parallel": 8}))
    live = {"name": "M", "backend": "basalt", "parallel": 4, "max_context": 100}
    assert omabench.load_passive("M", shape=live) == {}
    assert _row_count(omabench.load_passive("M", shape=dict(live, parallel=8))) == 5
    # no boot asked: the name match is still evidence, keep the rows
    assert _row_count(omabench.load_passive("M")) == 5


def _curve_env(monkeypatch, tmp_path, name="M"):
    _sandbox(monkeypatch, tmp_path)
    _no_network(monkeypatch)
    monkeypatch.setattr(omabench, "shape", lambda *a, **k: {
        "name": name, "backend": "basalt", "parallel": 4, "max_context": 100})
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"total_slots": 4})


def test_curve_line_carries_only_rows_that_name_this_model(monkeypatch, tmp_path,
                                                           capsys):
    _curve_env(monkeypatch, tmp_path)
    _capture(tmp_path / "sessions" / "watch-nov.jsonl", _rows(None, rate=999.0))
    _capture(tmp_path / "profiles" / "passive-m.jsonl", _rows("M", rate=210.0))
    rc = omabench.main(["curve"])
    got = capsys.readouterr()
    assert rc == 0, got.err
    assert "210" in got.out, got.out
    assert "999" not in got.out, (
        "a row whose model was guessed reached the widget's line")
    assert "|0 5|" in got.out, "five tagged samples, not five plus five: %s" % got.out
    assert "excluded from this curve" in got.err, got.err


def test_curve_refresh_refuses_rather_than_shipping_untagged_rows(monkeypatch,
                                                                  tmp_path):
    _curve_env(monkeypatch, tmp_path)
    curves = tmp_path / "curves"
    curves.mkdir(parents=True, exist_ok=True)
    existing = curves / "m.txt"
    before = "M|1700000000|2|3 0|1 500 500|2 400 800|3 300 900\n"
    existing.write_text(before)
    _capture(tmp_path / "sessions" / "watch-nov.jsonl", _rows(None))
    rc = omabench.main(["curve", "--refresh"])
    assert rc == 3, "refuse with the old file intact; never blank or overwrite it"
    assert existing.read_text() == before


def test_report_shows_untagged_rows_only_when_asked(monkeypatch, tmp_path,
                                                    capsys):
    _curve_env(monkeypatch, tmp_path)
    _capture(tmp_path / "sessions" / "watch-nov.jsonl", _rows(None))
    base = dict(url="http://127.0.0.1:9", min_ratio=0.7, json=False,
                svg=str(tmp_path / "g.svg"))
    rc = omabench.cmd_report(argparse.Namespace(include_untagged=False, **base))
    out = capsys.readouterr().out
    assert rc == 1
    assert "--include-untagged" in out, (
        "'no data' has to say rows were withheld and how to see them: %s" % out)
    rc = omabench.cmd_report(argparse.Namespace(include_untagged=True, **base))
    out = capsys.readouterr().out
    assert rc == 0
    assert "untagged legacy capture" in out, out


def test_canonical_model_name_strips_only_lane_variant_suffix():
    assert omabench.canonical_model_name("Flash-Next (Basalt, eGPU) (3 lanes)") == "Flash-Next (Basalt, eGPU)"
    assert omabench.canonical_model_name("Flash-Next (Basalt, eGPU) (1 lane)") == "Flash-Next (Basalt, eGPU)"
    assert omabench.canonical_model_name("Flash-Next (Basalt, eGPU)") == "Flash-Next (Basalt, eGPU)"
    assert omabench.canonical_model_name(
        "Qwen4 cal (Basalt 0.7.0, eGPU, 4 lanes, 262K pool) (5 lanes)"
    ) == "Qwen4 cal (Basalt 0.7.0, eGPU, 4 lanes, 262K pool)"


def test_shape_reads_max_running_as_parallel():
    sh = omabench.shape({"name": "Qwen4", "backend": "basalt",
                         "max_context": 262144, "max_running": 5})
    assert sh["parallel"] == 5


def test_speed_curve_is_per_model_across_lane_width_presets(monkeypatch, tmp_path):
    # Passive rows recorded under the base preset AND sweep profiles from 4-lane
    # boot must still appear when model.json selects the "(3 lanes)" variant,
    # and export_curve must write ONE canonical file rather than a -3-lanes file.
    _curve_env(monkeypatch, tmp_path)
    sh_4 = {"name": "M", "backend": "basalt", "max_context": 262144, "parallel": 4}
    omabench.save_profile(
        {"identity": sh_4,
         "curve": [{"lanes": 1, "lane_med": 300.0, "cumulative": 300.0, "n": 3, "valid": True},
                   {"lanes": 4, "lane_med": 60.0, "cumulative": 240.0, "n": 3, "valid": True}]},
        sh_4, slots=4)
    _capture(tmp_path / "profiles" / "passive-20261206.jsonl", _rows("M"))
    sh_3 = {"name": "M (3 lanes)", "backend": "basalt", "max_context": 262144, "parallel": 3}
    merged = omabench.combined_curve(sh_3, slots=3, pool_shapes=True)
    lanes = {p["lanes"] for p in merged}
    assert {1, 4}.issubset(lanes), f"4-lane sweep points dropped on 3-lane boot: {lanes}"
    blended = omabench.avg_curve(merged)
    path = omabench.export_curve(sh_3["name"], blended, curves_dir=str(tmp_path / "curves"))
    assert os.path.basename(path) == "m.txt"
    assert open(path).read().startswith("M|")


def test_transient_intake_queue_blip_does_not_invalidate_concurrent_batch():
    reqs = [{"ok": True, "tok_s": 310.0, "ttft_s": 0.2, "tokens": 512, "total_s": 1.6},
            {"ok": True, "tok_s": 312.0, "ttft_s": 0.2, "tokens": 512, "total_s": 1.6}]
    # Single 1-poll intake blip while peak_active == lanes <= total_slots -> VALID
    s_ok = omabench.summarize(
        reqs, lanes=2, tokens=512, runs=1,
        peak={"active": 2, "queue": 1, "queue_streak": 1, "total_slots": 5},
        vram_used_gib=None,
    )
    assert s_ok["valid"] is True
    # Sustained queueing (>=2 consecutive polls) -> INVALID
    s_bad = omabench.summarize(
        reqs, lanes=2, tokens=512, runs=1,
        peak={"active": 2, "queue": 1, "queue_streak": 2, "total_slots": 5},
        vram_used_gib=None,
    )
    assert s_bad["valid"] is False and "queue" in s_bad["note"]


def test_bench_lanes_distinct_prompts_and_overlap_window():
    bl = omabench._load_bench_lanes()
    p0 = bl.build_prompt(0, prompt_tokens=2048, salt="s1")
    p1 = bl.build_prompt(1, prompt_tokens=2048, salt="s1")
    assert p0 != p1
    assert len(p0) > 6000 and len(p1) > 6000
    # Overlap window: lane 1 runs t=0..2s at 100 tok/s, lane 2 runs t=0..1s at 100 tok/s
    # then lane 1 accelerates to 300 tok/s during t=1..2s. Overlap [0, 1] must see ~100 tok/s.
    ct1 = [i * 0.01 for i in range(100)] + [1.0 + i * (1.0 / 300.0) for i in range(300)]
    ct2 = [i * 0.01 for i in range(100)]
    res = [
        {"ok": True, "t_first": 0.0, "t_end": 2.0, "chunk_times": ct1, "tokens": 400, "chunks": 400, "tok_s": 200.0},
        {"ok": True, "t_first": 0.0, "t_end": 1.0, "chunk_times": ct2, "tokens": 100, "chunks": 100, "tok_s": 100.0},
    ]
    bl.apply_overlap_rates(res)
    assert 95.0 <= res[0]["tok_s"] <= 105.0
    assert 95.0 <= res[1]["tok_s"] <= 105.0

