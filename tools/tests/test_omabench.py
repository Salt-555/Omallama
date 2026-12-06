# Speed-curve tests for tools/omabench.py.
# The import path is provided by tools/tests/conftest.py.
import json
import math
import os
import statistics
import time
import xml.etree.ElementTree as ET

import omabench
import pytest
import json
import os
import time
import omabench
import xml.etree.ElementTree as ET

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
    # row 3 is tcp6's ::ffff: form of a LAN client — the old startswith("00000000")
    # loopback skip swallowed exactly that. Row 4 proves the port is matched as a
    # field (suffix), not as a substring that can land inside an address.
    assert omabench.door_connections(body, port=8080) == 0

def test_wait_idle_gives_up_while_the_engine_is_busy(monkeypatch):
    monkeypatch.setattr(omabench, "engine_state",
                        lambda *a, **k: {"active": 2, "queued": 0, "total_slots": 4})
    monkeypatch.setattr(omabench, "door_connections", lambda *a, **k: 0)
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    ok, why = omabench.wait_idle("http://127.0.0.1:6969", "basalt", wait=0.0)
    assert ok is False and "active=2" in why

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
    assert omabench.knee(curve, min_ratio=0.35) == 4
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
    monkeypatch.setattr(omabench, "scrape_requests", lambda base: [next(ids)])

    seen, path = set(), str(tmp_path / "passive-target.jsonl")
    w0, _ = omabench.watch_once("http://x", "basalt", {"name": "M"}, seen, path,
                                first_pass=True)     # seeds ids, records nothing
    w1, _ = omabench.watch_once("http://x", "basalt", {"name": "M"}, seen, path)
    assert w0 == 1 and w1 == 2                       # sample / sample + req
    lines = [json.loads(l) for l in open(path).read().splitlines()]
    assert [l["kind"] for l in lines] == ["sample", "sample", "req"]
    assert lines[2]["engine"] == "M" and lines[2]["decode_tok_s"] == 180.0

def test_prune_keeps_the_newest_captures(tmp_path, monkeypatch):
    monkeypatch.setattr(omabench, "STATE_DIR", str(tmp_path))
    for i in range(5):
        (tmp_path / f"passive-2026010{i}.jsonl").write_text("")
        os.utime(tmp_path / f"passive-2026010{i}.jsonl", (1000 + i, 1000 + i))
    omabench.prune_captures(keep=2)
    assert len(list(tmp_path.glob("passive-*.jsonl"))) == 2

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
    curve = [
        {"kind": "sweep", "lanes": 2, "lane_med": 300.0, "cumulative": 600.0, "n": 1},
        {"kind": "passive", "lanes": 2, "lane_med": 150.0, "n": 3},
    ]
    out = omabench.avg_curve(curve)
    assert len(out) == 1
    assert out[0]["lane_med"] == 187.5
    assert out[0]["cumulative"] == 600.0        # only the measured point has one
    assert out[0]["cumulative_derived"] is False
    assert out[0]["n_sweep"] == 1 and out[0]["n_obs"] == 3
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
    curve = [{"kind": "sweep", "lanes": 1, "lane_med": 500.0, "cumulative": 500.0, "n": 1},
             {"kind": "sweep", "lanes": 1, "lane_med": 600.0, "cumulative": 600.0, "n": 1}]
    out = omabench.avg_curve(curve)
    assert len(out) == 1 and out[0]["lane_med"] == 550.0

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

def test_curve_line_skips_invalid_and_observed_points():
    pts = [{"kind": "sweep", "lanes": 1, "lane_med": 535.0, "cumulative": 535.0},
           {"kind": "sweep", "lanes": 2, "lane_med": 349.0, "cumulative": 697.0,
            "valid": False},
           {"kind": "passive", "lanes": 3, "lane_med": 250.0, "n": 40}]
    assert omabench.curve_line("Flash-Next (Basalt)", pts, knee_lane=1,
                               stamp=0) == "Flash-Next (Basalt)|0|1|0 0|1 535 535"

def test_curve_line_orders_by_lanes_and_drops_point_without_lane():
    pts = [{"kind": "sweep", "lanes": 3, "lane_med": 254.0, "cumulative": 760.0},
           {"kind": "sweep", "lanes": 1, "lane_med": 535.0, "cumulative": 535.0},
           {"kind": "sweep", "lane_med": 999.0, "cumulative": 999.0}]
    assert omabench.curve_line("M", pts, stamp=0) == "M|0||0 0|1 535 535|3 254 760"

def test_curve_line_empty_points_have_no_payload():
    # The panel renders this shape as a hint line, not an empty chart.
    assert omabench.curve_line("M", [], stamp=0) == "M|0||0 0|"

def test_export_curve_writes_one_file_per_model(tmp_path):
    out = omabench.export_curve("Flash-Next (Basalt, eGPU)",
                                [{"kind": "sweep", "lanes": 1, "lane_med": 535.0,
                                  "cumulative": 535.0}],
                                knee_lane=1, curves_dir=str(tmp_path))
    assert out == str(tmp_path / "flash-next-basalt-egpu.txt")
    assert open(out).read().strip().startswith("Flash-Next (Basalt, eGPU)|")
    assert open(out).read().strip().endswith("0 0|1 535 535")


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
