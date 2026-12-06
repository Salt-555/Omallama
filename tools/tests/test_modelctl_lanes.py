# Regression tests for `modelctl.sh shapes` and `modelctl.sh lanes <N>` — the
# control plane behind the panel's lane selector.
#
# Why this file exists: `parallel` is a BOOT-TIME knob, so the lane selector is a
# restart button wearing a nicer label, and the risk is not a wrong number on
# screen, it is an engine that comes back with the wrong shape or a handoff that
# silently reverts it. Three facts drive the design, and each is pinned here:
#
#   1. A lane count with no preset is not a shape. Presets are what carry ctx,
#      backend, quant and every tuning key, so a variant is DERIVED from the
#      current preset rather than conjured from a bare path.
#   2. `modes.json` is cardmode's authority. Writing it can make cardmode
#      reconcile toward the new shape by itself, so `lanes` is a DRY RUN unless
#      told --apply, and only a human press gets to tell it.
#   3. This verb must never touch the engine or a unit. Restarting
#      llama-server.service stays the widget's job and Salt's hands.
#
# Everything runs against the real script with LLAMA_CFG_DIR and
# LLAMA_MODELS_DIR pointed at tmp, so the live presets.json, model.json and
# modes.json on this box are never the target of a test write.
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "plugin" / "modelctl.sh"

MODEL_NAME = "Flash-Next"
LANES_PRESET = "Flash-Next (2 lanes)"


def _sandbox(tmp_path, lanes_key="parallel", base_lanes=4):
    """A throwaway config dir with one model file, its preset, and a modes.json
    that names it under `llm`. Returns (cfg_dir, model_path, env).

    lanes_key picks the generation: `parallel` is basalt <=0.5.5's reservation,
    `max_running` is >=0.7.0's cap on pool-derived slots, and the pool model also
    carries the knobs that only exist there so "the rest of the config rides
    along" is a claim with something to ride.
    """
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    models = tmp_path / "models"
    models.mkdir()
    mfile = models / "flash-next.basalt"
    mfile.write_text("not really a model\n")
    preset = {"name": MODEL_NAME, "model": str(mfile), "backend": "basalt",
              "max_context": 262144, lanes_key: base_lanes}
    if lanes_key == "max_running":
        preset.update({"resident_budget_gib": 2, "conversation_cache_mib": 16384,
                       "conversation_cache_slots": 8,
                       "basalt_image": "basalt:main-3cc002b4"})
    (cfg / "presets.json").write_text(json.dumps([
        preset,
        {"name": "Other", "model": str(models / "other.basalt"),
         "backend": "basalt", "max_context": 262144, "parallel": 8},
    ]))
    (cfg / "model.json").write_text(json.dumps({
        "model": str(mfile), "name": MODEL_NAME, "backend": "basalt",
        "max_context": 262144, lanes_key: base_lanes}))
    (cfg / "modes.json").write_text(json.dumps(
        {"modes": {"llm": {"preset": MODEL_NAME},
                   "gen": {"preset": "Other"}}}))
    env = {"LLAMA_CFG_DIR": str(cfg), "LLAMA_MODELS_DIR": str(models),
           "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return cfg, mfile, env


def run(cfg_env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=cfg_env,
                          capture_output=True, text=True)


def _fp(cfg, name):
    p = cfg / name
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def _j(path):
    return json.loads(Path(path).read_text())


def _fingerprints(cfg):
    return {n: _fp(cfg, n) for n in
            ("presets.json", "model.json", "modes.json")}


# ---- shapes: what the dropdown is drawn from -----------------------------

def test_shapes_lists_every_preset_for_the_same_model_file(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    presets = _j(cfg / "presets.json")
    presets.append({"name": "Flash-Next (2 lanes)", "model": str(mfile),
                    "backend": "basalt", "max_context": 262144, "parallel": 2})
    (cfg / "presets.json").write_text(json.dumps(presets))
    rows = [l.split("\t") for l in run(env, "shapes").stdout.strip().splitlines()]
    # Sorted by lane count, and the OTHER model's 8-slot preset must not appear:
    # offering it would boot a different model from a lane control.
    assert [(r[0], r[1]) for r in rows] == [("2", "Flash-Next (2 lanes)"),
                                            ("4", "Flash-Next")]
    assert rows[1][2] == "current" and rows[0][2] == ""


def test_shapes_marks_the_lane_count_from_either_key(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="n_parallel")
    rows = [l.split("\t") for l in run(env, "shapes").stdout.strip().splitlines()]
    assert rows[0][0] == "4", "a llama.cpp preset's lanes come from n_parallel"


def test_shapes_refuses_a_selection_it_cannot_resolve(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    r = run(env, "shapes", "no-such-model")
    assert r.returncode == 1 and "no preset or file" in r.stderr


# ---- lanes: the dry run must be provably inert ---------------------------

def test_lanes_dry_run_changes_nothing_on_disk(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    before = _fingerprints(cfg)
    r = run(env, "lanes", "2")
    assert r.returncode == 0, r.stderr
    assert _fingerprints(cfg) == before, "the dry run wrote something"
    out = json.loads(r.stdout)
    assert out["dry_run"] is True and out["wrote"] == []
    assert out["target_preset"] == MODEL_NAME
    assert out["mode"] == "llm"
    assert out["current_lanes"] == "4" and out["lane_key"] == "parallel"
    assert "dry run" in r.stderr.lower()


def test_lanes_apply_updates_model_and_mode_without_duplicating_presets(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    presets_before = _fp(cfg, "presets.json")
    r = run(env, "lanes", "2", "--apply")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["dry_run"] is False and out["restart_required"] is True
    assert out["inserted"] is False
    # presets.json is NEVER duplicated with "(2 lanes)" variants.
    assert _fp(cfg, "presets.json") == presets_before
    # Selected with the clean base name + overridden lane key, and every tuning
    # key rides along untouched.
    sel = _j(cfg / "model.json")
    assert sel["name"] == MODEL_NAME and sel["parallel"] == 2
    assert sel["max_context"] == 262144 and sel["backend"] == "basalt"
    assert sel["model"] == str(mfile)
    # cardmode's authority stores modes.llm.lanes=2 alongside the clean preset.
    modes = _j(cfg / "modes.json")
    assert modes["modes"]["llm"]["preset"] == MODEL_NAME
    assert modes["modes"]["llm"]["lanes"] == 2
    assert modes["modes"]["gen"]["preset"] == "Other", "another mode was touched"
    assert any(p.name.startswith("modes.json.bak.lanes-") for p in cfg.iterdir())


def test_applying_the_same_lane_count_twice_does_not_duplicate(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    presets_before = _fp(cfg, "presets.json")
    first = json.loads(run(env, "lanes", "2", "--apply").stdout)
    assert first["inserted"] is False
    second = json.loads(run(env, "lanes", "2", "--apply").stdout)
    assert second["inserted"] is False
    assert _fp(cfg, "presets.json") == presets_before


def test_switching_lanes_back_and_forth_never_grows_presets(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    presets_before = _fp(cfg, "presets.json")
    run(env, "lanes", "2", "--apply")
    out = json.loads(run(env, "lanes", "4", "--apply").stdout)
    assert out["target_preset"] == MODEL_NAME
    assert _fp(cfg, "presets.json") == presets_before
    assert _j(cfg / "model.json")["parallel"] == 4
    assert _j(cfg / "modes.json")["modes"]["llm"]["lanes"] == 4


def test_llama_preset_keeps_using_n_parallel(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="n_parallel")
    run(env, "lanes", "2", "--apply")
    got = _j(cfg / "model.json")
    assert got["n_parallel"] == 2
    assert "parallel" not in got, "writing the wrong key reads as a flag that never took effect"


def test_a_preset_less_model_is_refused(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    (cfg / "model.json").write_text(json.dumps(
        {"model": str(mfile.parent / "stranger.basalt"), "backend": "basalt"}))
    r = run(env, "lanes", "2", "--apply")
    assert r.returncode == 1 and "no preset found" in r.stderr
    # Nothing inserted, nothing selected.
    assert [p["name"] for p in _j(cfg / "presets.json")] == [MODEL_NAME, "Other"]


def test_a_manual_selection_is_reported_as_such_and_modes_left_alone(tmp_path):
    # No mode names this preset: repointing nothing is correct, and saying so is
    # the difference between a shape that holds and one that silently reverts.
    cfg, mfile, env = _sandbox(tmp_path)
    modes = _j(cfg / "modes.json")
    modes["modes"]["llm"]["preset"] = "Other"
    (cfg / "modes.json").write_text(json.dumps(modes))
    before = _fp(cfg, "modes.json")
    out = json.loads(run(env, "lanes", "2", "--apply").stdout)
    assert out["mode"] is None
    assert "revert" in out["note"].lower(), "a shape cardmode will undo must say so"
    assert _fp(cfg, "modes.json") == before


@pytest.mark.parametrize("bad", ["0", "-2", "two", "", "1.5"])
def test_a_lane_count_is_a_positive_integer(tmp_path, bad):
    cfg, mfile, env = _sandbox(tmp_path)
    before = _fingerprints(cfg)
    r = run(env, "lanes", *([bad] if bad else []))
    assert r.returncode == 1 and "positive integer" in r.stderr
    assert _fingerprints(cfg) == before


def test_the_verb_never_touches_the_engine_or_a_unit():
    """HARD constraint, checked against the source.

    `lanes` decides what the NEXT boot looks like. The restart is a separate,
    human-pressed act, and if this script ever grew a systemctl or a kill, the
    panel's dropdown would become able to drop a live engine on its own.
    Comments are stripped first: this verb's own prose explains that restarting
    is NOT its job, and a grep that cannot tell prose from a command line would
    fail the moment someone wrote that down.
    """
    import re
    src = SCRIPT.read_text().split('  lanes)')[1].split("  *)")[0]
    code = "\n".join(re.sub(r"(?<!\\)#.*", "", ln) for ln in src.splitlines())
    for forbidden in ("systemctl", "kill", "curl", "system-run", "pkill",
                      "omabench.py sweep", "basalt.py"):
        assert forbidden not in code, "%s appeared in the lanes verb" % forbidden


# ---- shipping: the panel shells out to files that must actually be there ----

def test_omacap_ships_as_a_byte_copy_of_its_source_of_truth():
    # The lane dropdown gets its ceiling by running plugin/omacap.py, while every
    # test and every CLI call runs tools/omacap.py. Two files, one truth: a quiet
    # fork would mean the widget and the tool disagree about what fits, and only
    # the widget's number is ever shown to anyone.
    root = SCRIPT.parents[1]
    for f in ("omacap.py", "omabench.py"):
        assert (root / "tools" / f).read_bytes() \
            == (root / "plugin" / f).read_bytes(), f


def test_the_shipped_ceiling_probe_imports_without_the_repo_on_path(tmp_path):
    # The regression this exists for: plugin/omacap.py imports omabench for its
    # fetch helper, and Python resolves that from the SCRIPT'S directory only.
    # Shipping omacap.py by itself made the widget render a ModuleNotFoundError
    # where the boot ceiling belongs, and every test still passed because they all
    # import omacap from inside tools/, where its dependency happens to be present.
    # So: run the SHIPPED file, from a directory that is not its own, with
    # PYTHONPATH cleared. argparse only runs after module-level imports, so a
    # clean --help is proof the pair is installed together.
    shipped = SCRIPT.parents[0] / "omacap.py"
    r = subprocess.run([sys.executable, "-B", str(shipped), "--help"],
                       cwd=str(tmp_path), capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert "No module named" not in r.stderr
    assert "capacity" in r.stdout


def test_install_ships_every_file_the_widget_shells_out_to():
    # BarWidget invokes these by path inside the installed plugin dir. If one is
    # missing from install.sh's list the widget fails on someone else's machine
    # with a note like "capacity unknown" and no clue that nothing was installed.
    lst = (SCRIPT.parents[1] / "install.sh").read_text()
    for f in ("modelctl.sh", "omacap.py", "omabench.py", "monitor.sh"):
        assert f in lst, "%s is called by the widget but never installed" % f


# ---- the two lane-key generations ------------------------------------------
# basalt <=0.5.5 (Flash-Next) declares `parallel`. basalt >=0.6.x KV-pool models
# (Qwen4) declare `max_running`, and serve/config.py REFUSES `parallel` for them:
# wrong key, no boot. serve-basalt.sh:81-83 is the citation, and this is the
# reason `lanes` mirrors the base preset's key instead of picking a default.

def test_shapes_reads_lanes_from_max_running(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="max_running")
    rows = [l.split("\t") for l in run(env, "shapes").stdout.strip().splitlines()]
    assert rows[0][0] == "4" and rows[0][2] == "current"


def test_a_pool_model_shape_never_gains_a_parallel_key(tmp_path):
    # The brick this prevents: writing `parallel` into a KV-pool preset stops
    # basalt 0.7.0 from starting at all, so the failure would land on the next
    # handoff as a dead engine rather than as a wrong number on screen.
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="max_running")
    out = json.loads(run(env, "lanes", "2", "--apply").stdout)
    assert out["lane_key"] == "max_running"
    got = _j(cfg / "model.json")
    assert got["max_running"] == 2
    assert "parallel" not in got and "n_parallel" not in got
    # The rest of the pool-model config rides along untouched.
    assert got["conversation_cache_mib"] == 16384
    assert got["resident_budget_gib"] == 2


def test_a_preset_with_no_lane_key_is_refused(tmp_path):
    # Nothing to mirror means we do not know which generation boots, so the only
    # honest answer is to stop. Guessing `parallel` here is the bug that bricked
    # the pool model in the test above.
    cfg, mfile, env = _sandbox(tmp_path)
    presets = _j(cfg / "presets.json")
    for p in presets:
        p.pop("parallel", None)
        p.pop("n_parallel", None)
        p.pop("max_running", None)
    (cfg / "presets.json").write_text(json.dumps(presets))
    before = _fingerprints(cfg)
    r = run(env, "lanes", "2", "--apply")
    assert r.returncode == 1 and "no lane key" in r.stderr
    assert _fingerprints(cfg) == before, "a refused shape still wrote something"


def test_unknown_lanes_report_as_a_question_not_as_one(tmp_path):
    # A missing lane count is not 1 lane. Reporting 1 would put a guess in the
    # same column as the engine's measured slot count and let it pass for one.
    cfg, mfile, env = _sandbox(tmp_path)
    presets = _j(cfg / "presets.json")
    presets[0].pop("parallel")
    (cfg / "presets.json").write_text(json.dumps(presets))
    rows = [l.split("\t") for l in run(env, "shapes").stdout.strip().splitlines()]
    assert rows[0][0] == "?"


def test_a_name_that_asserts_lanes_warns_when_it_disagrees(tmp_path):
    # "…(Basalt 0.7.0, eGPU, 4 lanes, 262K pool)" is prose. When the key and the
    # name disagree, the panel operator deserves to hear about it, not just a
    # new preset appended to a list nobody reads closely.
    cfg, mfile, env = _sandbox(tmp_path)
    named = "Qwen4 cal (Basalt 0.7.0, eGPU, 4 lanes, 262K pool)"
    presets = _j(cfg / "presets.json")
    for p in presets:
        if p["name"] == MODEL_NAME:
            p["name"] = named
            p.pop("parallel", None)
            p["max_running"] = 4
    (cfg / "presets.json").write_text(json.dumps(presets))
    (cfg / "model.json").write_text(json.dumps(
        {"model": str(mfile), "name": named, "backend": "basalt",
         "max_context": 262144, "max_running": 4}))
    modes = _j(cfg / "modes.json")
    modes["modes"]["llm"]["preset"] = named
    (cfg / "modes.json").write_text(json.dumps(modes))

    two = json.loads(run(env, "lanes", "2").stdout)
    assert two["name_warning"], "name says 4 lanes while the shape asks for 2"
    four = json.loads(run(env, "lanes", "4").stdout)
    assert four["name_warning"] is None


# ---- cog menu: retargeting a mode whose model is asleep ---------------------
# The cardmode config edits BOTH modes, and only one of them is loaded. A lane
# change for the sleeping mode is a files-only edit: cardmode boots that shape at
# its next handoff, on its own dwell/drain rules. If `lanes` selected it, pressing
# a control in a config menu would boot a different model into the live card.

def _rows(out):
    return [l.split("\t") for l in out.stdout.strip().splitlines()]


def test_mode_lanes_reports_key_and_residency_per_mode(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    rows = {r[0]: r for r in _rows(run(env, "mode-lanes"))}
    assert set(rows) == {"llm", "gen"}
    assert rows["llm"][1] == "4" and rows["llm"][2] == "parallel"
    assert rows["llm"][4] == "resident"
    assert rows["gen"][1] == "8" and rows["gen"][4] == ""


def test_mode_lanes_names_the_key_rather_than_one_number(tmp_path):
    # `max_running` and `parallel` are different promises (a cap on pool-derived
    # slots vs a reserved slot count). A row that just said "4" would hide which
    # generation a mode is on, which is the thing that decides whether a handoff
    # starts at all.
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="max_running")
    rows = {r[0]: r for r in _rows(run(env, "mode-lanes"))}
    assert rows["llm"][1] == "4" and rows["llm"][2] == "max_running"


def test_mode_lanes_calls_out_a_preset_declaring_nothing(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    presets = _j(cfg / "presets.json")
    presets[0].pop("parallel")
    (cfg / "presets.json").write_text(json.dumps(presets))
    rows = {r[0]: r for r in _rows(run(env, "mode-lanes"))}
    assert rows["llm"][1] == "" and rows["llm"][2] == "none"


def test_retargeting_an_asleep_mode_never_selects_it(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    model_before = _fp(cfg, "model.json")
    presets_before = _fp(cfg, "presets.json")
    out = json.loads(run(env, "lanes", "2", "--preset", "Other",
                         "--mode", "gen", "--apply").stdout)
    assert out["resident"] is False and out["selected"] is False
    assert out["restart_required"] is False
    # The loaded model and presets.json are untouched.
    assert _fp(cfg, "model.json") == model_before
    assert _fp(cfg, "presets.json") == presets_before
    assert str(cfg / "model.json") not in out["wrote"]
    assert _j(cfg / "modes.json")["modes"]["gen"]["preset"] == "Other"
    assert _j(cfg / "modes.json")["modes"]["gen"]["lanes"] == 2
    # ...and the mode still serving the loaded model was left alone.
    assert _j(cfg / "modes.json")["modes"]["llm"]["preset"] == MODEL_NAME
    # mode-lanes reads back the overridden lane count from modes.json.
    rows = {r[0]: r for r in _rows(run(env, "mode-lanes"))}
    assert rows["gen"][1] == "2" and rows["gen"][2] == "parallel"


def test_a_mode_preset_that_does_not_exist_is_refused(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path)
    before = _fingerprints(cfg)
    r = run(env, "lanes", "2", "--preset", "no-such-preset", "--mode", "gen", "--apply")
    assert r.returncode == 1 and "no preset named" in r.stderr
    assert _fingerprints(cfg) == before


def test_an_unknown_flag_is_an_error_not_a_silently_ignored_switch(tmp_path):
    # A typo like --presets must not quietly fall back to "the resident model" and
    # then restart the live engine with a shape meant for another mode.
    cfg, mfile, env = _sandbox(tmp_path)
    before = _fingerprints(cfg)
    r = run(env, "lanes", "2", "--presets", "Other", "--apply")
    assert r.returncode == 1 and "unknown argument" in r.stderr
    assert _fingerprints(cfg) == before


def test_no_select_leaves_model_json_untouched_even_for_resident_mode(tmp_path):
    # Config popover Save is files-only: even when editing the resident mode's
    # lane count, --no-select updates presets.json + modes.json and leaves
    # model.json untouched so the live engine is not mutated underneath itself.
    cfg, mfile, env = _sandbox(tmp_path)
    model_before = _fp(cfg, "model.json")
    r = run(env, "lanes", "2", "--preset", MODEL_NAME, "--mode", "llm",
            "--apply", "--no-select")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["resident"] is True
    assert out["selected"] is False
    assert out["restart_required"] is False
    assert _fp(cfg, "model.json") == model_before
    assert str(cfg / "model.json") not in out["wrote"]
    assert _j(cfg / "modes.json")["modes"]["llm"]["preset"] == MODEL_NAME
    assert _j(cfg / "modes.json")["modes"]["llm"]["lanes"] == 2


def test_name_lanes_warning_checks_stem_not_trailing_variant_suffix(tmp_path):
    cfg, mfile, env = _sandbox(tmp_path, lanes_key="max_running", base_lanes=5)
    named = "Qwen4 cal (Basalt 0.7.0, eGPU, 4 lanes, 262K pool) (5 lanes)"
    presets = _j(cfg / "presets.json")
    presets[0]["name"] = named
    (cfg / "presets.json").write_text(json.dumps(presets))
    (cfg / "model.json").write_text(json.dumps(
        {"model": str(mfile), "name": named, "backend": "basalt",
         "max_context": 262144, "max_running": 5}))
    out = json.loads(run(env, "lanes", "3").stdout)
    assert out["name_warning"] and "says 4 lanes" in out["name_warning"]
