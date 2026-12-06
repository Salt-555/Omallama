#!/usr/bin/env python3
"""omabench — decode-speed curves for the model resident on :6969.

Four subcommands, stdlib only:

  sweep   walk a lane ladder on an idle engine and record per-lane and
          cumulative tokens/s per lane count
  watch   passively capture the engine's own per-request telemetry during real
          work, so real traffic refines the curve without generating load
  report  merge both sources into one blended curve, print the table with the
          measured knee, and render the SVG
  curve   print or refresh the one-line export the omallama widget tails

The lane timer is imported from tools/bench-lanes.py rather than reimplemented,
so there is one measurement in this repo. The engine is never restarted, never
benchmarked while busy, and never sent load by `watch`, `report` or `curve`.
"""

import argparse
import importlib.util
import os
import sys
import json
import re
import statistics
import threading
import time
import urllib.request
import xml.sax.saxutils

VERSION = "1.0.0"

STATE_DIR = os.path.expanduser("~/.local/state/omallama/profiles")

LEGACY_SESSIONS = os.path.expanduser("~/.config/llama-server/sessions")

MODEL_JSON = os.path.expanduser("~/.config/llama-server/model.json")

# "gufo" is a llama.cpp fork, and modelctl.sh writes it into model.json for at
# least one shipped preset while config/probe.sh treats llama and gufo as one
# family (Prometheus text under llamacpp: names, which is exactly what
# parse_state's DEFAULT_FAMILY already reads). Leaving it out meant booting that
# preset killed the whole curve feature with a message denying gufo was
# llama-family, while the bar and panel kept working.
SUPPORTED = ("basalt", "llama", "gufo")

# Retention is what keeps a passive store from growing forever, and the old rule
# counted FILES while `cmd_watch` chose its filename ONCE, before its loop. So
# `watch --minutes 10080` appends to one file of any size, "keep 30" never bound
# anything, and the cap was decorative for exactly the long captures it exists
# for. These are the two real bounds: one file per local day, so "keep 30" means
# "keep 30 days" and no --minutes value can outrun it, and a byte ceiling that
# splits an unusually busy day into parts.
#
# Both are deliberately generous, and that is the point. Since Salt's ruling that
# the knee may come from passive traffic, this store IS the evidence behind the
# number on his bar; culling it can un-pin a knee and send the advice back to "1
# lane" with nothing on screen to say why. A retention policy that can delete the
# support for its own recommendation is worse than one that uses a few hundred
# megabytes. Measured cost on this box: ~6.3 KB per minute of traffic, ~9 MB per
# day, so 30 days is ~270 MB on a volume with 705 G free.
PASSIVE_KEEP_DAYS = 30
PASSIVE_DAY_BYTES = 64 * 1024 * 1024
# Not a limit, a warning: past this the loader says out loud that the store is
# heavy enough to be worth shortening, instead of quietly parsing all of it.
PASSIVE_WARN_BYTES = 250 * 1024 * 1024
# Retired, not silently: the old count-based rule. Kept as a name so a stale
# caller or an old note fails loudly at the attribute rather than meaning
# "keep 30 files" again.
PASSIVE_KEEP = PASSIVE_KEEP_DAYS

def canonical_model_name(name):
    """Strip a derived lane-width suffix like ' (3 lanes)' from a preset name.

    A lane-width variant ('Flash-Next (3 lanes)') is the same model+runtime as
    its base preset ('Flash-Next') booted at a different slot count. Speed
    curves belong to the MODEL, not to each lane-width preset, so passive rows,
    sweep profiles, and exported curve files share one canonical model identity
    while per-point shape tags ('262144x3', '262144x4') keep boot provenance.
    """
    return re.sub(r"\s*\(\d+\s+lanes?\)\s*$", "", str(name or "")).strip()


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", (name or "unknown").lower()).strip("-")

def shape(model_json=None):
    """The serving shape from model.json. `parallel` (basalt <=0.5.5),
    `max_running` (basalt >=0.6.x KV-pool), `n_parallel` (llama.cpp presets)
    and `max_running_requests` (sglang) are one idea under four keys; normalise
    to `parallel`."""
    if model_json is None:
        # model.json is written concurrently by modelctl.sh during a model
        # switch, so a truncated read is a routine race, not a bug. Every other
        # input this tool reads gets a named refusal; this one raised a raw
        # traceback with exit 1, indistinguishable from a tool failure.
        try:
            with open(MODEL_JSON) as fh:
                model_json = json.load(fh)
        except (OSError, ValueError) as exc:
            raise ConfigUnreadable(
                "%s cannot be read (%s). It is written by modelctl.sh during a "
                "model switch; if a switch was interrupted, restore it before "
                "measuring. Nothing was written and the server was not touched."
                % (MODEL_JSON, exc))
    par = None
    for k in ("parallel", "max_running", "n_parallel", "max_running_requests"):
        if model_json.get(k) is not None:
            par = model_json.get(k)
            break
    return {
        "name": model_json.get("name") or os.path.basename(model_json.get("model", "")),
        # Case-normalised once here: monitor.sh lowercases this field, cardmode
        # lowercases it, and three separate gates in this file disagreed about
        # whether to. Comparing raw meant the same boot was measurable to one
        # subcommand and refused by another.
        "backend": (model_json.get("backend") or "llama").lower(),
        "max_context": model_json.get("max_context"),
        "kv": model_json.get("kv"),
        "spec_window": model_json.get("spec_window"),
        "parallel": par,
    }

def profile_name(shape_, slots=None):
    return "{}-ctx{}-slots{}.json".format(
        slug(canonical_model_name(shape_.get("name"))), shape_.get("max_context"),
        slots if slots else shape_.get("parallel"))

def profile_path(shape_, slots=None):
    return os.path.join(STATE_DIR, profile_name(shape_, slots))

class ProfileUnreadable(RuntimeError):
    """A profile that exists but cannot be parsed is not the same as none."""


class ConfigUnreadable(RuntimeError):
    """model.json exists but cannot be read: refuse, do not traceback."""


def load_profile(shape_, slots=None, path=None):
    path = path or profile_path(shape_, slots)
    prof = {}
    if os.path.exists(path):
        try:
            with open(path) as fh:
                prof = json.load(fh)
        except json.JSONDecodeError as exc:
            # Reading a half-written profile as "no measurements" and then
            # letting the next save_profile atomically replace it would destroy
            # measured history without a sound. Park the unreadable file and
            # start from empty, loudly.
            parked = "%s.corrupt-%d" % (path, int(time.time()))
            bump = 0
            while os.path.exists(parked):
                # Parking exists to preserve bytes we cannot read. Replacing a
                # same-second second-generation park discarded the first copy
                # silently, and nothing ever prunes parked files, so the
                # timestamp was the only uniqueness mechanism there was.
                bump += 1
                parked = "%s.corrupt-%d-%d" % (path, int(time.time()), bump)
            try:
                os.replace(path, parked)
                where = "moved aside to %s" % parked
            except FileNotFoundError:
                where = ("already moved by a concurrent run; the file is gone "
                         "and nothing of ours was overwritten")
            except OSError as move_exc:
                where = "LEFT IN PLACE, move failed: %s" % move_exc
            print("profile %s is not readable JSON (%s); %s. Continuing with an "
                  "empty curve so nothing is credited to a file we cannot read."
                  % (path, exc, where), file=sys.stderr)
            prof = {}
        except FileNotFoundError:
            prof = {}          # genuinely absent: no measurements yet
        except OSError as exc:
            # Present but unreadable: permissions, an ACL, a symlink loop, a
            # stale mount. Collapsing these into "no data yet" made `report`
            # announce "run sweep first" about history the owner still holds,
            # and let `sweep` build a fresh ladder against an empty baseline and
            # then save over it. Absent and unreadable are different facts.
            raise ProfileUnreadable(
                "profile %s exists but cannot be read (%s). Refusing to treat "
                "it as empty: a save would then replace history we could not "
                "read. Fix the permissions or move the file aside." % (path, exc))
    prof.setdefault("identity", {})
    prof["identity"].update(shape_)
    prof.setdefault("curve", [])
    return prof

def save_profile(prof, shape_, slots=None, path=None):
    path = path or profile_path(shape_, slots)
    prof["curve"] = sorted(prof.get("curve", []), key=lambda c: (c.get("lanes") or 0))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(prof, fh, indent=2)
    os.replace(tmp, path)     # atomic: a crash mid-write must not eat a profile
    return path

FAMILIES = {
    "sglang": ("sglang:num_running_reqs", "sglang:num_queue_reqs"),
}

DEFAULT_FAMILY = ("llamacpp:requests_processing", "llamacpp:requests_deferred")

def parse_state(metrics, props, backend):
    """Concurrency truth in one shape; None when the scrape is unusable. A proxy
    error page that answers 200 must never read as active=0 — this value gates
    benchmarks. Field mapping mirrors config/probe.sh, which owns these runtime
    shapes in bash; keep the two in step when a runtime changes."""
    backend = (backend or "").lower()
    st = {"active": None, "queued": None, "total_slots": None,
          "vram_used_gib": None, "vram_total_gib": None}
    if backend == "basalt":
        if not isinstance(metrics, dict):
            return None
        slots = ((metrics.get("live") or {}).get("slots")) or {}
        if not slots:
            return None
        gpu = ((metrics.get("hardware") or {}).get("gpus") or [{}])[0]
        if "active" not in slots:
            return None    # a renamed key must never be read as active=0
        queue = slots.get("queue_depth",
                          (metrics.get("live") or {}).get("queued"))
        if queue is None:
            return None    # same for the queue depth: unknown is not empty
        st.update(
            active=slots["active"],
            queued=queue,
            total_slots=(props or {}).get("total_slots", slots.get("total")),
            vram_used_gib=(gpu.get("mem_used") or 0) / 2**30 or None,
            vram_total_gib=(gpu.get("mem_total") or 0) / 2**30 or None,
        )
        return st
    if not isinstance(metrics, str):
        return None
    names = FAMILIES.get(backend, DEFAULT_FAMILY)
    acc = {"active": 0.0, "queued": 0.0}
    seen = {"active": False, "queued": False}
    for line in metrics.splitlines():
        for name, field in ((names[0], "active"), (names[1], "queued")):
            if line.startswith(name + " ") or line.startswith(name + "{"):
                try:
                    acc[field] += float(line.rsplit(None, 1)[1])
                    seen[field] = True
                except (IndexError, ValueError):
                    continue
    # Both counters must actually be present. One flag for two gauges lets a
    # truncated scrape that carries the running gauge but not the queue gauge
    # read as "queue empty", which opens the gate on an engine that is queueing.
    if not (seen["active"] and seen["queued"]):
        return None
    st["active"], st["queued"] = int(acc["active"]), int(acc["queued"])
    st["total_slots"] = (props or {}).get("total_slots")
    return st

def _get_json_or_text(base, path, want_json):
    try:
        with urllib.request.urlopen(base.rstrip("/") + path, timeout=3) as resp:
            body = resp.read()
    except Exception:
        return None
    if want_json:
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None
    return body.decode("utf-8", "replace")

def engine_state(base, backend):
    """GET /metrics + /props and parse. None on any transport or parse failure."""
    metrics = _get_json_or_text(base, "/metrics",
                                (backend or "").lower() == "basalt")
    if metrics is None:
        return None
    props = _get_json_or_text(base, "/props", True) or {}
    return parse_state(metrics, props, backend)

def _load_bench_lanes():
    """bench-lanes.py owns the streaming lane timer. Its filename has a dash, so
    it cannot be imported by name — load it from its own directory. If it is
    missing, say which file to restore; do not silently carry a second copy of
    the measurement, because then the two tools stop agreeing."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "bench-lanes.py")
    if not os.path.exists(path):
        raise SystemExit(f"need {path} for the lane timer (repo copy of "
                         f"bench-lanes.py) — restore it and re-run")
    spec = importlib.util.spec_from_file_location("bench_lanes", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    import inspect
    n = len(inspect.signature(mod.stream_one).parameters)
    if n < 7:
        raise SystemExit(f"{path} stream_one takes {n} args, omabench needs at "
                         f"least 7 (url, model, session, max_tokens, temperature, "
                         f"timeout, out[, prompt]) — the live and repo copies have "
                         f"drifted; reconcile them before measuring")
    return mod

_stream_one = None

def _lane_timer():
    """Resolve the lane timer on first use, never at import. `sweep` is the only
    subcommand that needs bench-lanes.py; loading it at module scope would make
    `watch`, `report`, `curve` and the entire pure-function test surface die on a
    missing sibling file, and would make `import omabench` a side effect."""
    global _stream_one
    if _stream_one is None:
        _stream_one = _load_bench_lanes().stream_one
    return _stream_one

def lane_rate(tokens, decode_span_s):
    """(tokens-1)/span: the first token is priced by prefill, not decode.
    bench-lanes.py inlines this; it is a rule, so it is named here."""
    if not tokens or tokens < 2 or not decode_span_s:
        return None
    return (tokens - 1) / decode_span_s

def _sampler(base, backend, out, stop):
    """Peak concurrency + peak VRAM during a batch. Best effort by design."""
    while not stop.is_set():
        st = engine_state(base, backend)
        if st:
            out.setdefault("queue_while_full", 0)
            act = st["active"] or 0
            q = st["queued"] or 0
            tot = st["total_slots"] or out.get("total_slots")
            out["active"] = max(out.get("active") or 0, act)
            out["queue"] = max(out.get("queue") or 0, q)
            out["total_slots"] = tot
            # Real slot-exhaustion queueing only happens when slots are full
            # (active >= total_slots) and requests are still queued behind them.
            # Seeing queued > 0 while active < total_slots on a multi-lane burst
            # is normal prefill-admission staging in continuous batching.
            if q > 0 and tot and act >= tot:
                out["queue_while_full"] = max(out.get("queue_while_full") or 0, q)
            if st.get("vram_used_gib"):
                out["vram_used_gib"] = max(out.get("vram_used_gib") or 0.0,
                                           st["vram_used_gib"])
        stop.wait(0.2)

def summarize(requests, lanes, tokens, runs, peak, vram_used_gib):
    """An empty `peak` means the batch was never sampled, which is NOT the same
    as 'nothing queued'. Unsampled and genuinely queued batches are both
    recorded and marked invalid. Prefill-admission staging (queued > 0 briefly
    while active < total_slots before all `lanes` decode together) is NOT real
    slot-exhaustion queueing as long as peak_active reached `lanes` within
    total_slots and queue_while_full stayed 0."""
    rates = [r["tok_s"] for r in requests if r.get("ok") and r.get("tok_s")]
    ttfts = [r["ttft_s"] for r in requests
             if r.get("ok") and r.get("ttft_s") is not None]
    ok = sum(1 for r in requests if r.get("ok"))
    invalid = []
    if not peak:
        invalid.append("no /metrics sampling — concurrency unverified")
    else:
        act = peak.get("active")
        q_peak = peak.get("queue") or 0
        tot_slots = peak.get("total_slots")
        oversub = bool(tot_slots and lanes and lanes > tot_slots)
        under_active = bool(lanes and act is not None and act < lanes)
        # If the sampler recorded `queue_while_full` (or if `queue_while_full`
        # is absent on legacy fixtures), treat queue_while_full > 0, oversub,
        # or under_active with queue > 0 as real queueing.
        if "queue_while_full" in peak:
            real_queue = bool(peak["queue_while_full"]) or (q_peak > 0 and (oversub or under_active))
        elif "queue_streak" in peak:
            real_queue = q_peak > 0 and (peak["queue_streak"] >= 2 or oversub or under_active)
        else:
            real_queue = q_peak > 0
        if real_queue:
            invalid.append(f"queue peaked at {q_peak} — the engine served "
                           f"fewer lanes at once than were asked for")
        if under_active:
            invalid.append(f"peak active {act} < lanes {lanes}")
    if not rates:
        invalid.append("no lane produced a rate — there is nothing to average")
    return {
        "ts": int(time.time()), "kind": "sweep", "lanes": lanes,
        "tokens_per_lane": tokens, "runs": runs,
        "lane_med": statistics.median(rates) if rates else None,
        "lane_min": min(rates) if rates else None,
        "lane_max": max(rates) if rates else None,
        "cumulative": sum(rates) if rates else None,
        "ttft_med": statistics.median(ttfts) if ttfts else None,
        "wall_s": max((r.get("total_s") or 0) for r in requests) if requests else None,
        "tokens": sum(r.get("tokens") or 0 for r in requests),
        "ok": ok, "failed": len(requests) - ok,
        "peak_active": (peak or {}).get("active"),
        "peak_queue": (peak or {}).get("queue"),
        "engine_slots": (peak or {}).get("total_slots"),
        "vram_used_gib": vram_used_gib,
        "valid": not invalid,
        "note": "; ".join(invalid) or None,
        "requests": requests,
    }

def run_batch(base, model, backend, lanes, tokens, temperature, timeout,
              with_metrics=True, prompt_tokens=2048):
    """Fire `lanes` streaming requests at once with distinct per-lane prompts
    and time steady-state concurrent decode on every lane."""
    results = [dict(lane=i + 1) for i in range(lanes)]
    stamp = int(time.time() * 1000)
    stop = threading.Event()
    peak = {}
    sampler = None
    if with_metrics:
        sampler = threading.Thread(target=_sampler, args=(base, backend, peak, stop),
                                   daemon=True)
        sampler.start()
    mod = _load_bench_lanes()
    timer = _lane_timer()
    builder = getattr(mod, "build_prompt", None)
    overlap_fn = getattr(mod, "apply_overlap_rates", None)
    wall0 = time.perf_counter()
    threads = []
    for i in range(lanes):
        prompt = (builder(i, prompt_tokens=prompt_tokens, salt=str(stamp))
                  if builder else None)
        args = (base, model, f"prof-{stamp}-{i}", tokens, temperature, timeout,
                results[i]) + ((prompt,) if prompt is not None else ())
        threads.append(threading.Thread(target=timer, args=args, daemon=True))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - wall0
    stop.set()
    if sampler:
        sampler.join(timeout=3)
    if overlap_fn:
        overlap_fn(results)
    for r in results:
        r.pop("chunk_times", None)
    s = summarize(results, lanes, tokens, 1, peak, peak.get("vram_used_gib"))
    s["wall_s"] = wall
    return s

# /proc/net/tcp* print a peer as four little-endian hex words, which is not how
# a person writes an address: ::1 is 00000000000000000000000001000000 and
# ::ffff:127.0.0.1 is 0000000000000000FFFF00000100007F. These are verified
# against live sockets in the test suite, because a hand-written hex string
# proves nothing. Matching is startswith(), so each entry must be a FULL
# address: the bare ::ffff: prefix would cover every IPv4-mapped peer, which
# includes a real LAN client, and the gate would open on a live turn.
_LOOPBACK = ("0100007F",                            # v4 127.0.0.1
             "00000000000000000000000001000000",    # v6 ::1
             "0000000000000000FFFF00000100007F")    # v6 ::ffff:127.0.0.1

def door_connections(proc_net_tcp_body=None, port=6969):
    """Established connections to the LLM door that are not loopback. The queue
    gateway keeps a pooled loopback keep-alive to the engine even at idle, so
    loopback peers are ignored; a non-loopback peer means someone's turn is live."""
    if proc_net_tcp_body is None:
        body = ""
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(path) as fh:
                    body += fh.read()
            except OSError:
                pass
        proc_net_tcp_body = body
    want = f":{port:04X}"
    n = 0
    for line in proc_net_tcp_body.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[3] != "01":              # ESTABLISHED only
            continue
        local, peer = parts[1].upper(), parts[2].upper()
        if not local.endswith(want):
            continue
        if peer.startswith(_LOOPBACK):
            continue
        n += 1
    return n

def wait_idle(base, backend, wait=60.0, settle=2.0, port=None):
    """Gate every measurement. Returns (ok, reason)."""
    if port is None:
        # `http://localhost` has no port to split, and int("http://localhost")
        # raised ValueError out of the gate. A gate that cannot tell which door
        # to watch must say so and stay shut, not crash and not assume.
        try:
            port = int(base.rsplit(":", 1)[-1].split("/")[0])
        except ValueError:
            return False, (f"cannot read a port from {base!r}; pass --url with a "
                           f"port so the queue door can be checked")
    deadline = time.time() + wait
    clear_since = None
    while True:
        st = engine_state(base, backend)
        conns = door_connections(port=port)
        if st is None:
            return False, "engine not answering /metrics"
        if st["active"] == 0 and st["queued"] == 0 and conns == 0:
            if clear_since is None:
                clear_since = time.time()
            if time.time() - clear_since >= settle:
                return True, "idle"
        else:
            clear_since = None
        if time.time() >= deadline:
            return False, (f"still busy after {wait:.0f}s (active={st['active']} "
                           f"queued={st['queued']} door_conns={conns})")
        time.sleep(0.5)

def ladder(spec, slots):
    """Lane counts to measure. Default 1..booted slots: past the slot count you
    are measuring the queue, not concurrency — which is still worth plotting,
    so an explicit --lanes beyond it is allowed and the result is marked."""
    if spec is None:
        return list(range(1, max(int(slots or 1), 1) + 1))
    # argparse hands us a string; callers and tests hand us a list. Coercing a
    # list with str() produced "[1, 2, 8]" and int("[1") raised ValueError.
    items = spec if isinstance(spec, (list, tuple)) else str(spec).split(",")
    vals = [int(x) for x in items if str(x).strip()]
    if slots and vals and max(vals) > int(slots):
        print(f"  note: {[v for v in vals if v > int(slots)]} exceed the booted "
              f"slots={slots}; those points measure the queue and are marked invalid")
    return vals

# Salt's ruling, 2026-12-06: "the knee should be able to come from passive
# sweeps too. the passive is more accurate than our scan anyways."  He is right
# about the y-axis: a passive observation is a real generation's measured decode
# rate, while a sweep's rate comes from synthetic prompts. What the sweep used to
# own exclusively was the x-axis. `lanes` on an observation is INFERRED, by
# est_concurrency from overlapping request spans, and the knee IS a lane count,
# so accepted lanes need more than a sighting or two. MIN_OBS_FOR_KNEE is that
# floor: one coincidental pair of requests must not become the number this tool
# recommends with. Attribution rules are untouched -- rows naming no model are
# dropped upstream by load_passive/_row_attribution and boot-shape mismatches by
# _shape_compatible, so admitting passive never means admitting unattributed
# traffic.
MIN_OBS_FOR_KNEE = 3


def _knee_candidates(curve):
    """[(lanes, per-lane rate, source)] for every lane carrying enough evidence
    to pin a recommendation, `source` being "sweep" or "passive". Raw sweep
    points have no `measured` key and default to True; blended `avg` points say
    which evidence they rest on, and an observation-only lane must clear
    MIN_OBS_FOR_KNEE observations before it participates at all."""
    out = []
    for c in curve:
        if c.get("kind") not in ("sweep", "avg"):
            continue
        if not c.get("valid", True) or not c.get("lane_med") or not c.get("lanes"):
            continue
        if c.get("measured", True):
            out.append((int(c["lanes"]), c["lane_med"], "sweep"))
            continue
        # Only observations whose model attribution is real count toward the
        # floor. avg_curve carries n_obs_legacy, the observational weight resting
        # on a capture that named no model and was attributed to whatever was
        # resident when someone read it. Admitting passive was Salt's call; a
        # guess about WHICH MODEL the traffic belongs to was never on the table,
        # so a lane attested purely by untagged rows stays out.
        attested = int(c.get("n_obs") or 0) - int(c.get("n_obs_legacy") or 0)
        if attested >= MIN_OBS_FOR_KNEE:
            out.append((int(c["lanes"]), c["lane_med"], "passive"))
    return out


def knee(curve, min_ratio=0.5, with_source=False):
    """Largest lane count whose per-lane speed is at or above `min_ratio` of the
    solo lane — where adding a lane stops paying for itself in per-token
    latency. Accepts a raw curve or an avg_curve blend; filtering on
    kind == "sweep" alone would return None for every blended input. Both
    evidence sources participate, see MIN_OBS_FOR_KNEE: a sweep-quality lane, or
    a passive lane backed by enough independent observations. Advisory only, and
    derived only from lanes with a solo reference — with no eligible lane 1 there
    is nothing to measure a ratio against and this returns None rather than
    guessing. `with_source=True` returns (lane, "sweep"|"passive") so a caller can
    say what kind of evidence the advice rests on; the bare number stays the
    default because most call sites want only that."""
    cand = _knee_candidates(curve)
    solo = next((r for lanes, r, _ in cand if lanes == 1), None)
    if not solo:
        return (None, None) if with_source else None
    best, src = None, None
    for lanes, rate, source in cand:
        if rate >= solo * min_ratio and (best is None or lanes > best):
            best, src = lanes, source
    return (best, src) if with_source else best

def _refuse_unsupported(sh, what):
    """One gate for all four subcommands. report and curve read the engine too,
    and a refusal that lives only on the two load paths still lets someone
    print a table and an SVG for a runtime this tool says it cannot measure."""
    be = sh.get("backend")
    if (be or "").lower() not in SUPPORTED:
        # Tested and printed from the same value: reading .get() for the test
        # and sh[...] for the message raised KeyError instead of refusing.
        print(f"{what} supports basalt and llama.cpp-family only; backend is "
              f"{be!r}. The server was not touched.")
        return 2
    return None


def cmd_sweep(args):
    sh = shape()
    stop = _refuse_unsupported(sh, "sweep")
    if stop:
        # Was an inline, case-SENSITIVE comparison, so a model.json carrying
        # "Basalt" refused the one command that produces data while report and
        # watch accepted the same runtime.
        return stop
    if not (sh.get("name") or "").strip() or not slug(sh.get("name") or ""):
        print("refusing: model.json reports no model name that can be turned "
              "into a curve filename, so no measurement made here could ever be "
              "attributed to a model. The server was not touched.")
        return 2
    st = engine_state(args.url, sh["backend"])
    if st is None:
        print(f"engine at {args.url} is not answering — nothing measured")
        return 1
    slots = st.get("total_slots") or sh.get("parallel")
    if slots is None:
        # Before any load is generated. Measuring a slotless boot wrote a
        # *-slotsNone.json that `curve` then refused to export: GPU minutes
        # spent, widget still empty, and the lane ladder had no upper bound.
        print("refusing: neither /props nor model.json reports a booted slot "
              "count, so no measurement here could be attributed to a boot "
              "shape. The server was not touched.")
        return 2
    prompt_tokens = getattr(args, "prompt_tokens", 2048)
    print(f"target {args.url}  model {sh['name']}  backend {sh['backend']}  "
          f"booted slots {slots}  prompt ~{prompt_tokens}t  decode {args.tokens}t")
    prof = load_profile(sh, slots=slots)
    print(f"profile {profile_path(sh, slots)}")

    if getattr(args, "warmup", False):
        ok, _ = wait_idle(args.url, sh["backend"], wait=min(args.wait, 15))
        if ok:
            try:
                run_batch(args.url, args.model, sh["backend"], 1, 16,
                          args.temperature, min(args.timeout, 60),
                          with_metrics=False, prompt_tokens=0)
            except Exception:
                pass

    measured_any, skips = 0, []
    for lanes in ladder(args.lanes, slots):
        runs = []
        for run_i in range(args.runs):
            ok, why = wait_idle(args.url, sh["backend"], wait=args.wait)
            if not ok:
                print(f"  lanes {lanes} run {run_i + 1}: SKIPPED — {why}")
                skips.append(why)
                continue
            runs.append(run_batch(args.url, args.model, sh["backend"], lanes,
                                  args.tokens, args.temperature, args.timeout,
                                  with_metrics=not args.no_metrics,
                                  prompt_tokens=prompt_tokens))
        if not runs:
            continue
        point = dict(runs[0])
        # The loop variable is the authority on how many lanes were asked for.
        # Inheriting it from runs[0] meant a summary without the key produced a
        # lane-less point, which sorts as lane 0 and lands nowhere on the axis.
        point["lanes"] = lanes
        for key in ("lane_med", "lane_min", "lane_max", "cumulative", "ttft_med"):
            vals = [r[key] for r in runs if r.get(key) is not None]
            point[key] = statistics.median(vals) if vals else None
        # Validity is a claim about EVERY batch in this point. Taking it from
        # runs[0] lets a clean first run vouch for a later one that queued, and
        # the queued batch's depressed rate is already folded into the median
        # above — which is precisely the laundered point the invalid flag
        # exists to keep off the axis and out of the knee.
        point["valid"] = all(r.get("valid", False) for r in runs)
        notes = sorted({str(r.get("note")) for r in runs if r.get("note")})
        point["note"] = "; ".join(notes) if notes else None
        for key in ("peak_active", "peak_queue"):
            vals = [r.get(key) for r in runs if r.get(key) is not None]
            point[key] = max(vals) if vals else None
        point["runs"] = len(runs)
        # How many successful lanes backs this point. avg_curve weights by it,
        # so four runs of evidence are not outvoted by three passive requests.
        ok_counts = [r.get("ok") for r in runs if isinstance(r.get("ok"), int)]
        point["n_samples"] = sum(ok_counts) if ok_counts else len(runs)
        # Peaks are peaks: same max rule as the queue peak. vram_used_gib comes
        # from the same sampler and was still inheriting run 1.
        for key in ("peak_active", "peak_queue", "vram_used_gib"):
            vals = [r.get(key) for r in runs if r.get(key) is not None]
            point[key] = max(vals) if vals else None
        # Scalars describing one batch keep the median rule the rates use;
        # counters describing the whole point sum. Leaving them on runs[0] gave a
        # point that reported `ok: 2, failed: 0` beside `runs: 2, n_samples: 4`,
        # one JSON object contradicting itself.
        vals = [r.get("wall_s") for r in runs if r.get("wall_s") is not None]
        point["wall_s"] = statistics.median(vals) if vals else None
        for key in ("tokens", "ok", "failed"):
            vals = [r.get(key) for r in runs if isinstance(r.get(key), int)]
            point[key] = sum(vals) if vals else 0
        point["requests"] = None            # keep the profile small
        measured_any += 1
        prof["curve"].append(point)
        flag = "" if point["valid"] else "   ← INVALID: " + (point["note"] or "")
        print(f"  lanes {lanes:>2}  per-lane {point['lane_med'] or 0:6.1f} tok/s  "
              f"cumulative {point['cumulative'] or 0:7.1f}  "
              f"ttft {point['ttft_med'] or 0:.2f}s"
              f"{flag}")
        # Design revision decision 1: no VRAM column. The value is still stored
        # on the point (free from /metrics, useful in the JSON months later);
        # printing GiB per lane invites a per-slot derivation this tool refuses
        # to make, and the recommendation no longer uses memory at all.
        save_profile(prof, sh, slots=slots)
        # Export after EVERY completed lane, not only at the end, so the Panel
        # chart grows lane by lane while you watch a sweep run. Cheap (one
        # tmp+rename) and the widget's 2s poll picks it up mid-sweep.
        try:
            blended = avg_curve(prof["curve"])
            kn_lane, kn_src = knee(blended, args.min_ratio, with_source=True)
            export_curve(sh.get("name"), blended, kn_lane, kn_src)
        except EmptyCurve:
            # The usual cause is the first lane of a fresh boot shape: nothing
            # valid has been measured yet, so there is no payload. The panel
            # keeps the previous curve rather than blanking mid-sweep.
            print("    note: nothing displayable yet — the widget's curve file "
                  "is left as it was; it updates once a valid lane exists")
        except OSError as exc:
            print(f"    note: curve export failed ({exc}) — sweep continues; "
                  f"run `omabench.py curve --refresh` later")

    blended = avg_curve(prof["curve"])
    kn, kn_src = knee(blended, args.min_ratio, with_source=True)
    if kn:
        evid = ("backed by sweep evidence" if kn_src == "sweep"
                else f"backed by passive observations only "
                     f"(≥{MIN_OBS_FOR_KNEE} per lane)")
        print(f"\nknee: lanes ≤{kn} keep per-lane speed ≥{args.min_ratio:.0%} of "
              f"solo — {evid}. Advisory; boot shape is yours to choose")
    else:
        # Silence here is a dead end: the reader has a table and no advice, and
        # cannot tell "too few points" from "knee is at lane 1".
        print("\nno knee yet — too few valid points to advise; rerun with "
              f"--lanes 1,{slots} on an idle engine")
    if not measured_any:
        # Every other "the server was not touched" outcome got its own exit code
        # this round; this one — zero batches fired, nothing written — still said
        # "next: report" and exited 0, so `sweep && curve --refresh` would
        # happily publish last month's numbers.
        #
        # The skip reasons are carried through rather than asserted away. Blaming
        # household load for every skip sent readers chasing a busy flat when the
        # actual cause was a mistyped --url or an engine that would not answer
        # /metrics; the per-run lines already said so, and the headline did not.
        if len(set(skips)) == 1:
            cause = f" — all skipped for the same reason: {skips[0]}"
        elif skips:
            cause = " — for varied reasons, see the per-run lines above"
        else:
            cause = " — the lane ladder was empty"
        print(f"\nmeasured nothing — {len(skips)} run(s) skipped{cause}. "
              f"Nothing was written.", file=sys.stderr)
        return 3
    print("next: omabench.py report")
    return 0

def avg_curve(curve):
    """ONE curve per lane, blending measured points with passive observations in
    proportion to how many samples each carries. Both sources feed the average
    curve, and the average curve is the only thing the SVG, the Panel and the
    knee are drawn from.

    Blending does NOT launder weak data. A lane whose only measured batch hit
    the queue stays invalid. A lane no sweep ever reached is marked
    measured=False, and its cumulative is labelled derived, because
    lane_med * lanes is arithmetic and not a measurement."""
    by_lane = {}
    for p in curve or []:
        lanes = p.get("lanes")
        if not lanes:
            continue
        try:
            lane_med = float(p.get("lane_med") or 0)
        except (TypeError, ValueError):
            lane_med = 0.0
        if lane_med <= 0:
            continue
        is_passive = p.get("kind") == "passive"
        # Sample count, not point count. The old term read `requests`, which
        # cmd_sweep deliberately nulls (so every sweep point weighed 1.0) and
        # which would have raised float(list) if it had ever held the list it
        # claimed to accept.
        raw_w = p.get("n_samples") if not is_passive else p.get("n")
        try:
            w = float(raw_w or 1)
        except (TypeError, ValueError):
            w = 1.0
        by_lane.setdefault(int(lanes), []).append({
            "w": max(w, 1.0), "rate": lane_med, "passive": is_passive,
            "legacy": bool(p.get("legacy")),
            "valid": bool(p.get("valid", True)),
            # Carried through so the aggregation below can tell newest from
            # oldest. Without it every entry compares as ts 0 and "newest"
            # silently means "first stored", which is the opposite of the rule.
            "ts": p.get("ts") or 0,
            # Which boot this point's evidence came from, so the blended point
            # can still name its own provenance after lanes are pooled.
            "shapes": list(p.get("shapes") or []),
            "cum": p.get("cumulative"), "lanes": int(lanes)})
    out = []
    for lanes, pts in sorted(by_lane.items()):
        sweep_pts = [x for x in pts if not x["passive"]]
        obs_pts = [x for x in pts if x["passive"]]
        clean = [x for x in sweep_pts if x["valid"]]
        # Validity follows the NEWEST sweep point, not every point ever stored.
        # A lane whose only evidence queued is invalid and must stay off the
        # axis. But `all(...)` over the whole history meant one collided batch
        # disqualified that lane forever: re-sweeping it cleanly appended a good
        # point, the lane still read invalid, curve_line dropped it, and the knee
        # stayed pinned one lane lower than the machine demonstrably achieves,
        # with hand-editing profile JSON as the only cure.
        newest = max(sweep_pts, key=lambda x: x.get("ts") or 0) if sweep_pts else None
        valid = bool(newest["valid"]) if newest else True
        # And the number a clean lane shows is built from its clean evidence. A
        # depressed queue-collision rate is not allowed to pull a later clean
        # measurement down; it stays in the profile, and report still prints it
        # as an invalid point. When contamination is ALL a lane has, it is used
        # as-is and the lane is invalid, which is the honest pairing.
        basis = clean if clean else sweep_pts
        use = basis + obs_pts
        tw = sum(x["w"] for x in use)
        rate = sum(x["w"] * x["rate"] for x in use) / tw
        n_sweep = int(sum(x["w"] for x in basis))
        n_obs = int(sum(x["w"] for x in obs_pts))
        # Reported through --json: how much of this lane's observational weight
        # rests on a capture with no model tag.
        n_obs_legacy = int(sum(x["w"] for x in obs_pts if x.get("legacy")))
        measured = bool(sweep_pts)
        # Same evidence as the rate. Round 4 routed the contaminated points out
        # of lane_med and left them here, so a recovered lane exported
        # "4 lanes at 260 tok/s" beside a cumulative still dragged by every
        # queued batch (760 where the clean evidence says 1040), and the two
        # numbers on one row stopped making arithmetic sense together.
        cums = [(x["w"], x["cum"]) for x in use if x.get("cum")]
        derived = not cums
        # Weight cumulative over the exact same `use` set as `lane_med` (using
        # rate * lanes for passive points that lack a measured cumulative), so
        # blended lane_med and cumulative never contradict each other (e.g.
        # 1 lane reporting 391 per-lane beside 351 cumulative).
        cum = (sum(x["w"] * (x["cum"] if x.get("cum") else x["rate"] * lanes)
                   for x in use) / tw) if cums else rate * lanes
        out.append({"kind": "avg", "lanes": lanes, "lane_med": round(rate, 1),
                    "cumulative": round(cum, 1), "cumulative_derived": derived,
                    "n": n_sweep + n_obs, "n_sweep": n_sweep, "n_obs": n_obs,
                    "measured": measured, "valid": valid,
                    # The boots the USED evidence came from, unioned and sorted.
                    # Derived from `use` rather than every point ever stored on
                    # this lane, so a lane whose contaminated points were routed
                    # out of the rate does not still claim their provenance.
                    "shapes": sorted({s for x in use for s in x["shapes"]}),
                    "n_obs_legacy": n_obs_legacy})
    return out

class EmptyCurve(RuntimeError):
    """Raised instead of writing a widget line that carries no points."""


def _enough_evidence(p):
    """A lane the card draws is a lane with evidence behind it.

    A measured (sweep) point qualifies on its own — a batch run for the purpose
    is a measurement. A lane whose only evidence is passive traffic needs
    MIN_OBS_FOR_KNEE ATTESTED observations, the same floor the knee uses, and
    observations whose model attribution was guessed do not count toward it.

    This used to be guaranteed incidentally: `observations_by_file` set min_n=3
    per capture file, so no thinner point ever existed. Pooling boots for display
    (combined_curve, pool_shapes) sets that per-file floor to 1 so three samples
    spread across three boots are no longer thrown away, which means the floor
    has to live here, applied to the pooled lane, or one stray request at lane 7
    draws a lane 7 nobody can defend.
    """
    if p.get("measured", True):
        return True
    attested = int(p.get("n_obs") or 0) - int(p.get("n_obs_legacy") or 0)
    return attested >= MIN_OBS_FOR_KNEE


def _emittable(points):
    """The ONE predicate for "this point belongs on the widget's line".

    curve_line filters invalid points out; avg_curve keeps them and merely flags
    them. With two predicates, a curve whose every lane queued produced a
    non-empty `blended` (so every emptiness guard I wrote passed) and an empty
    exported payload: the panel's card flipped to "none for this model yet" over
    measurements that were still intact in the profile. Both the guard and the
    renderer ask this function now.
    """
    return sorted((p for p in points
                   if p.get("kind") in ("sweep", "avg") and p.get("valid", True)
                   and p.get("lanes") and p.get("lane_med")
                   and _enough_evidence(p)),
                  key=lambda p: p["lanes"])


def export_curve(model_name, points, knee_lane=None, knee_src=None,
                 curves_dir=None):
    """Slug-named so the panel can `tail` it without knowing about profiles.

    A blank name is refused rather than quietly slugged to 'unknown': the
    widget derives its filename from the live model.json and guards an empty
    slug out (salt.llama-server Panel.qml, loadCurve), so an unknown.txt curve
    is unreadable by anything. Orphaning real measurements in silence is worse
    than failing here.
    """
    model_name = canonical_model_name(model_name)
    if not (model_name or "").strip():
        raise ValueError("export_curve: blank model name; refusing to write "
                         "a curve that no panel could ever display")
    if not slug(model_name):
        # The failure condition was never "empty string", it was "empty SLUG". A
        # name of pure punctuation or non-Latin script ("!!!" or "模型") passes a
        # strip() check, slugs to "", and writes a hidden ".txt" the panel can
        # never read: GPU minutes spent, measurements orphaned, widget says
        # "none for this model yet" forever. Note slug() invents "unknown" for a
        # falsy name, so slug() alone cannot catch the blank case above.
        raise ValueError("export_curve: %r slugs to an empty filename; refusing "
                         "to write a curve file no panel can derive"
                         % (model_name,))
    if not _emittable(points):
        # The rule lives here, next to the write, rather than in each caller:
        # every caller that forgot it blanked the file the panel renders.
        raise EmptyCurve("export_curve: no displayable points for %r "
                         "(every point is invalid or rateless); the existing "
                         "curve file is left exactly as it was" % (model_name,))
    curves_dir = CURVES_DIR if curves_dir is None else curves_dir
    os.makedirs(curves_dir, exist_ok=True)
    path = os.path.join(curves_dir, slug(model_name) + ".txt")
    line = curve_line(model_name, points, knee_lane, knee_src)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(line + "\n")
    os.replace(tmp, path)
    return path

REQ_FIELDS = ("id", "slot", "time", "duration_s", "finish", "prompt_tokens",
              "reused", "output_tokens", "prompt_ms", "decode_tok_s", "ttft_s")

def scrape_requests(base, backend="basalt"):
    """The per-request ring exists only on basalt's JSON /metrics. A
    llama-family /metrics is Prometheus text with no request list, and parsing
    it into [] looks exactly like an idle engine: a capture that can never
    record anything, reporting a healthy zero forever. Refuse instead."""
    if (backend or "").lower() != "basalt":
        raise RuntimeError("passive capture needs the basalt request ring; "
                           "backend %r serves Prometheus text on /metrics"
                           % (backend,))
    with urllib.request.urlopen(base.rstrip("/") + "/metrics", timeout=3) as resp:
        body = json.loads(resp.read())
    return (body or {}).get("requests") or []

def capture_path(now=None, state_dir=None):
    """The capture file for NOW: one per local day, splitting a day that has
    outgrown PASSIVE_DAY_BYTES into passive-YYYYMMDD-p2.jsonl, -p3, ...
    Every part keeps the `passive-` prefix so the loader and the pruner still see
    it. Day granularity is deliberate: retention is expressed in days, so a file
    has to be a day for the window to mean what it says."""
    day = time.strftime("%Y%m%d", time.localtime(now))
    root = STATE_DIR if state_dir is None else state_dir

    def fits(p):
        try:
            return os.path.getsize(p) < PASSIVE_DAY_BYTES
        except OSError:
            return True                    # absent is the file we want

    base = os.path.join(root, f"passive-{day}.jsonl")
    if fits(base):
        return base
    for n in range(2, 1000):
        p = os.path.join(root, f"passive-{day}-p{n}.jsonl")
        if fits(p):
            return p
    # 64 GB in one day is not a capture, it is a bug somewhere else. Keep writing
    # to the last part rather than inventing a failure mode of our own.
    return os.path.join(root, f"passive-{day}-p999.jsonl")


def rotate(path, now=None):
    """(path_to_write_now, names_deleted). Midnight or a full day-part means a
    new file, and rotation is also when a long capture gets pruned: pruning once
    at startup let a 12-hour run grow straight through the window it began
    inside."""
    nxt = capture_path(now)
    if nxt == path:
        return path, []
    return nxt, prune_captures(now=now)


def prune_captures(days=None, now=None):
    """Delete capture files past the retention window, and parked `.corrupt-*`
    profiles with them — the code used to admit in its own comment that "nothing
    ever prunes parked files", so a corrupt sweep profile was a permanent tenant.
    Parking exists to preserve bytes we could not read; preserving them forever
    protects nobody and is not what parking was for.
    Keys on mtime: captures are append-only, so mtime is the last moment a day saw
    traffic, which IS the thing a traffic window measures. A name-derived date
    would mis-date the legacy timestamped files this must still clean up."""
    days = PASSIVE_KEEP_DAYS if days is None else days
    if not os.path.isdir(STATE_DIR):
        return []
    cutoff = (time.time() if now is None else now) - days * 86400
    gone = []
    for fn in os.listdir(STATE_DIR):
        parked = ".corrupt-" in fn
        if not ((fn.startswith("passive-") and fn.endswith(".jsonl")) or parked):
            continue
        p = os.path.join(STATE_DIR, fn)
        try:
            if os.path.getmtime(p) >= cutoff:
                continue
            os.remove(p)
            gone.append(fn)
        except OSError:
            pass
    return gone

def watch_once(base, backend, sh, seen, path, first_pass=False,
               identity_stale=False):
    """One passive sample. Seeding the id set is the CALLER's business: the
    first pass records nothing but ids, or a capture opens by crediting work that
    finished before it started.

    `identity_stale` marks a sample whose model identity could not be re-read
    (model.json mid-write during a swap, say). Those rows are written as
    `legacy`, which is the existing "attribution is not attested" flag: they stay
    on disk as history and are excluded from every curve that ships. Attributing
    traffic to the last model we were SURE about is how a Qwen4 boot ends up
    raising Flash-Next's knee."""
    st = engine_state(base, backend)
    tag = {"engine": canonical_model_name(sh.get("name")) or sh.get("name"), "shape": sh}
    if identity_stale:
        tag["identity_stale"] = True
        tag["legacy"] = True
    with open(path, "a") as fh:
        if st is None:
            fh.write(json.dumps({"kind": "miss", "t": time.time(),
                                 "err": "engine_state", **tag}) + "\n")
            return 0, 1
        fh.write(json.dumps({"kind": "sample", "t": time.time(), **tag,
                             "active": st["active"], "queue": st["queued"],
                             "total_slots": st["total_slots"],
                             "vram_used_gib": st.get("vram_used_gib"),
                             "vram_total_gib": st.get("vram_total_gib")}) + "\n")
        wrote = 1
        for r in scrape_requests(base, backend):
            rid = r.get("id")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            if first_pass:
                continue
            entry = {k: r.get(k) for k in REQ_FIELDS}
            entry.update(kind="req", t=time.time(),
                         active_at_scrape=st["active"], **tag)
            fh.write(json.dumps(entry) + "\n")
            wrote += 1
        return wrote, 0

def cmd_watch(args):
    sh = shape()
    if (sh["backend"] or "").lower() != "basalt":
        # Narrower than sweep on purpose: sweep only needs /metrics for the
        # concurrency gate, which llama.cpp serves in text; capture needs the
        # per-request ring, which it does not.
        print(f"passive capture reads the per-request ring from basalt's JSON "
              f"/metrics, and backend {sh['backend']!r} exposes none. Nothing "
              f"recorded.")
        return 2
    os.makedirs(STATE_DIR, exist_ok=True)
    prune_captures()
    path = capture_path()
    written = {path}
    seen, lines, misses = set(), 0, 0
    t_start = time.time()
    print(f"passive capture {args.minutes:.0f} min from {args.url} → {path}  "
          f"(model {sh['name']}) — no load generated")
    while time.time() < t_start + args.minutes * 60:
        try:
            path, gone = rotate(path)
            if gone:
                print(f"  pruned {len(gone)} file(s) past "
                      f"{PASSIVE_KEEP_DAYS}d", flush=True)
            if path not in written:
                # Midnight, or a day that filled its ceiling. This is the only
                # prune a long capture ever sees, which is exactly why it lives
                # here and not only at startup.
                written.add(path)
                print(f"  rotating capture file → {os.path.basename(path)}",
                      flush=True)
            # Re-read the model identity on EVERY sample. cmd_watch used to read
            # model.json once at startup and stamp that on every row for the
            # whole window, so a capture that spanned a model swap labelled the
            # new model's traffic with the old model's name — attribution by
            # stale guess, and worse, an attested one, so it sailed past every
            # untagged filter and into the shipped curve.
            try:
                sh_now = shape()
            except (ConfigUnreadable, OSError, ValueError) as exc:
                # A swap mid-write: the file is half-there. Sample anyway, but
                # as unattributed, so the rows are kept and excluded.
                sh_now = None
                print(f"  {int(time.time() - t_start)}s: model.json unreadable "
                      f"({exc}) — this sample is recorded unattributed",
                      flush=True)
            if sh_now is not None and (sh_now.get("backend") or "") != \
                    (sh.get("backend") or ""):
                # The per-request ring we read is a basalt feature. A swap to a
                # different runtime is not a rename; keep sampling and every
                # remaining minute is a miss.
                print(f"  backend changed "
                      f"{sh.get('backend')!r} → {sh_now.get('backend')!r}: this "
                      f"capture reads {sh.get('backend')}’s request ring and "
                      f"stops here. Start a new watch after the swap.",
                      flush=True)
                break
            if sh_now is not None and sh_now != sh:
                print(f"  identity → {sh_now.get('name')} "
                      f"({sh_now.get('max_context')} ctx, "
                      f"{sh_now.get('parallel')} slots)", flush=True)
                sh = sh_now
            w, m = watch_once(args.url, sh["backend"], sh, seen, path,
                              first_pass=(len(seen) == 0),
                              identity_stale=sh_now is None)
        except Exception as exc:
            # One slow or truncated /metrics read must cost one sample, not the
            # remaining minutes. Removing the old blanket `except Exception` from
            # scrape_requests was right (a ringless backend must not report a
            # healthy zero) but the loop needed a transport-level catch, or a
            # 120-minute capture died at minute 4 with a traceback and never
            # printed the summary that tells you the file exists.
            misses += 1
            # Named by exception class: a permissions error on the capture file
            # is not the engine being slow, and "scrape failed" sent readers to
            # the engine for a local disk problem.
            print(f"  {int(time.time() - t_start)}s: sample failed "
                  f"({type(exc).__name__}: {exc}) — continuing", flush=True)
            time.sleep(args.interval)
            continue
        lines += w
        misses += m
        if not args.quiet:
            print(f"  {int(time.time() - t_start)}s: lines={lines} "
                  f"ids={len(seen)} misses={misses}", flush=True)
        time.sleep(args.interval)
    if lines or misses or os.path.exists(path):
        # Rotation means the lines an operator was told about can span several
        # files. Saying "→ the last one" would strand the earlier parts.
        names = sorted(os.path.basename(p) for p in written)
        span = f" across {len(names)} files" if len(names) > 1 else ""
        print(f"captured {lines} lines, {misses} misses{span} → "
              f"{', '.join(names)}")
    else:
        # A zero-length window used to print a path to a file that was never
        # created, sending the reader to look for a capture that does not exist.
        print(f"captured nothing: the window (--minutes {args.minutes:g}) "
              f"elapsed before the first sample. No file written.")
    return 0

def est_concurrency(req, reqs):
    """1 + how many other requests cover this one's midpoint. Derived from one
    capture's own request spans; undercounts traffic outside the file, which is
    why these points are labelled observed and never drive a recommendation."""
    if req.get("start") is None:
        return None          # no usable timestamp is not evidence of concurrency
    mid = req["start"] + (req.get("duration_s") or 0) / 2
    return sum(1 for r in reqs
               if r.get("start") is not None
               and r["start"] <= mid <= r["start"] + (r.get("duration_s") or 0))

def observed_curve(reqs, min_n=3):
    buckets = {}
    for r in reqs:
        rate = r.get("decode_tok_s")
        if not rate or not r.get("duration_s"):
            continue
        lanes = est_concurrency(r, reqs)
        if lanes is None:
            continue     # no usable timestamp is not evidence of a lane count
        buckets.setdefault(lanes, []).append(r)
    out = []
    # Which boot(s) these rows were captured on, taken from the rows rather than
    # assumed. One observed_curve call is one capture file, which in practice is
    # one boot, but a capture that spans a restart must say so instead of
    # claiming the shape it happened to start on.
    group_shapes = sorted({s for s in (_shape_sig(r.get("shape")) for r in reqs) if s})
    for c, rows in sorted(buckets.items()):
        if len(rows) < min_n:
            continue
        rates = [r["decode_tok_s"] for r in rows]
        # Carried through so a legacy-attributed observation is still recognisable
        # after bucketing. load_passive marks these, and dropping the mark here is
        # what let a November capture of an unknown model look like today's real
        # traffic all the way into a blended point.
        out.append({"kind": "passive", "lanes": c,
                    "lane_med": statistics.median(rates), "n": len(rows),
                    # Provenance travels WITH the point. The card pools boots for
                    # display now (Salt's ruling: show every lane ever sampled for
                    # this model, whatever is booted), so a curve has to be able to
                    # answer which machine a lane was measured on. Lane 2 on a
                    # 2-slot boot is not the same physical situation as lane 2 on a
                    # 4-slot one -- halving the KV pool frees gigabytes for the
                    # expert cache, which on an MoE model can make the same
                    # concurrency genuinely faster -- so pooled evidence has to stay
                    # traceable without being fragmented into per-shape charts.
                    "shapes": group_shapes,
                    "legacy": any(r.get("legacy") for r in rows)})
    return out

def observations_by_file(reqs_by_file, min_n=3):
    return [dict(o, source=src)
            for src, reqs in sorted(reqs_by_file.items())
            for o in observed_curve(reqs, min_n=min_n)]

def merge_curve(sweep_points, observed_points):
    """Measured points and observations coexist permanently. An observation never
    replaces a measured point and is never dropped for landing on a lane the
    sweep already touched — real traffic at a measured lane is the comparison
    worth seeing."""
    out = [dict(p, kind=p.get("kind", "sweep")) for p in sweep_points]
    out += [dict(o, kind="passive") for o in observed_points]
    return sorted(out, key=lambda p: (p.get("lanes") or 0))

def _row_attribution(rec, file_engine):
    """The model a capture SAYS served this request, or None if it doesn't say.

    Row-level tag wins; the file's own tag backs it up (a `sample` line names
    the engine even when a `req` line omits it).
    """
    return rec.get("engine") or file_engine


def load_passive(model_name=None, include_untagged=False, shape=None):
    """{source: [request, …]} from the new and the legacy capture dirs.

    Attribution is this function's whole job. A row joins a model's curve only
    when the capture states which model served it:

      - row or file carries an `engine`, and `model_name` is asked for: the
        names must match;
      - nothing carries an `engine`: the row belongs to NO model. It used to be
        handed to whatever name was asked, which let one untagged November
        capture fill the curve of every model on this box, including names that
        were never served here. Pass `include_untagged=True` (what `report
        --include-untagged` does) to see them, marked `legacy` so a caller can
        print the caveat beside every row it touches.

    `shape` refuses a further class: rows tagged to the SAME model but a
    different boot (different ctx or booted slot count) are different
    measurements and must not average together.
    """
    out = {}
    total_bytes = 0
    for root, legacy in ((STATE_DIR, False), (LEGACY_SESSIONS, True)):
        if not os.path.isdir(root):
            continue
        for fn in sorted(os.listdir(root)):
            if not fn.endswith(".jsonl"):
                continue
            if not (fn.startswith("passive-")
                    or (legacy and fn.startswith("watch-"))):
                continue
            path = os.path.join(root, fn)
            try:
                total_bytes += os.path.getsize(path)
            except OSError:
                pass
            rows, file_engine = [], None
            with open(path) as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("engine"):
                        file_engine = rec["engine"]
                    if rec.get("kind") == "req":
                        rows.append(rec)
            want_canon = canonical_model_name(model_name) if model_name else None
            reqs = []
            for rec in rows:
                who = _row_attribution(rec, file_engine)
                who_canon = canonical_model_name(who) if who is not None else None
                if who is None:
                    if model_name and not include_untagged:
                        continue
                    rec = dict(rec, legacy=True)
                elif legacy:
                    rec = dict(rec, legacy=True)
                    if want_canon and who_canon != want_canon:
                        continue
                elif want_canon and who_canon != want_canon:
                    continue
                if shape is not None and not _shape_compatible(rec, shape):
                    continue
                # Explicit None test, not `or`: a capture whose clock
                # reads 0.0 (relative-time fixtures, a log started at t=0)
                # is legitimate, and `rec.get("time") or rec.get("t")`
                # silently turns that 0.0 into None.
                t = rec.get("time")
                if t is None:
                    t = rec.get("t")
                reqs.append({**rec, "start": t})
            if reqs:
                out[fn] = reqs
    if total_bytes > PASSIVE_WARN_BYTES:
        # Every report, curve and sweep parses all of this in one pass, so bytes
        # here are parse time and peak RSS, not just disk. Not an error and not
        # silently truncated: the store is bounded by PASSIVE_KEEP_DAYS, and if it
        # has outgrown what you want to parse, that number is the knob.
        print(f"note: parsed {total_bytes / 1e6:.0f} MB of passive captures; "
              f"PASSIVE_KEEP_DAYS={PASSIVE_KEEP_DAYS} bounds that store",
              file=sys.stderr)
    return out


def count_untagged(reqs_by_file):
    """Rows whose model attribution had to be guessed — the number worth
    telling an operator about when a curve comes back smaller than expected."""
    return sum(1 for reqs in reqs_by_file.values() for r in reqs
               if r.get("legacy"))


def _shape_sig(shape):
    """`ctx`x`slots` — a short, stable name for one boot shape, for labelling
    which boot a curve point was measured on. None/{} -> None, and any field
    missing renders as `?` rather than 0, because a point from a record that
    did not say its context length must not read as `0x2`."""
    if not shape:
        return None
    ctx = shape.get("max_context")
    par = shape.get("parallel")
    if ctx is None and par is None:
        return None
    return "%sx%s" % ("?" if ctx is None else ctx, "?" if par is None else par)


def _shape_compatible(rec, shape):
    """False only when the row states a boot that CONTRADICTS the live one.

    Absence is not a contradiction: captures from before the shape tag existed
    stay usable, because a name match is still evidence. A differing ctx or
    booted-slot count is not a name match, it is a different run of the same
    weights, and its tok/s is a different quantity.
    """
    rec_shape = rec.get("shape") or {}
    if not rec_shape:
        return True
    for key in ("max_context", "parallel"):
        want, got = shape.get(key), rec_shape.get(key)
        if want is not None and got is not None and int(want) != int(got):
            return False
    return True

SVG_W, SVG_H = 900, 420

PAD_L, PAD_R, PAD_T, PAD_B = 62, 18, 60, 52

TEAL, AMBER, GREY, RED = "#2a9d8f", "#e9930c", "#8b93a1", "#c94f4f"

def _t(s):
    return xml.sax.saxutils.escape(str(s))

def render_svg(curve, knee_lane=None, title=""):
    """Per-lane vs cumulative decode speed as concurrency rises. Callers pass
    avg_curve(...) output, so the solid series IS the blend of measured and
    observed data; a raw curve is also accepted, in which case hollow grey marks
    observations separately. Hollow red diamond = a point that queued, kept
    visible but outside the axis scale. No xmlns: it renders identically and it
    keeps tag-name assertions meaningful."""
    pts = [p for p in curve if p.get("lanes")]
    # Accept a raw two-kind curve OR a blended avg_curve list. Hardcoding
    # kind == "sweep" here is the trap: a blended curve would render as
    # 'no data — run sweep' over a curve that plainly has data.
    SOLID = ("sweep", "avg")
    measured = [p for p in pts if p.get("kind") in SOLID and p.get("valid", True)]
    invalid = [p for p in pts if p.get("kind") in SOLID and not p.get("valid", True)]
    observed = [p for p in pts if p.get("kind") == "passive"]
    parts = [f'<svg width="{SVG_W}" height="{SVG_H}" viewBox="0 0 {SVG_W} {SVG_H}">']
    parts.append(f'<rect width="{SVG_W}" height="{SVG_H}" fill="#10141a"/>')
    parts.append(f'<text x="{PAD_L}" y="22" fill="#e8ecf3" font-size="15" '
                 f'font-weight="600">{_t(title)} — decode speed vs concurrency'
                 f'</text>')
    xs = [p["lanes"] for p in pts]
    ys = [v for p in measured for v in (p.get("lane_med"), p.get("cumulative")) if v]
    ys += [p["lane_med"] for p in observed if p.get("lane_med")]
    if not ys:
        # Nothing carries a rate: no series at all, or a measured curve whose
        # every point was rateless. The previous fallback invented a 1.0 scale
        # and drew gridlines labelled 0 and 1 tok/s with no marks — a chart that
        # looks alive and makes the reader guess whether the model is dead or the
        # measurement is missing. Say the true thing instead of drawing it.
        parts.append(f'<text x="{SVG_W//2 - 60}" y="{SVG_H//2}" fill="{GREY}" '
                     f'font-size="14">no data — run sweep</text>')
        parts.append("</svg>")
        return "".join(parts)
    x_min, x_max = 1, max(xs)
    y_max = max(ys) * 1.1

    def sx(lanes):
        return PAD_L + (lanes - x_min) / max(x_max - x_min, 1) * (SVG_W - PAD_L - PAD_R)

    def sy(val):
        return SVG_H - PAD_B - val / max(y_max, 1e-9) * (SVG_H - PAD_T - PAD_B)

    for v in (y_max * i / 4 for i in range(5)):
        y = sy(v)
        parts.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{SVG_W-PAD_R}" y2="{y:.1f}" '
                     f'stroke="#242c38"/>')
        parts.append(f'<text x="{PAD_L-8}" y="{y+4:.1f}" fill="{GREY}" font-size="11" '
                     f'text-anchor="end">{v:.0f}</text>')
    for lanes in sorted(set(xs)):
        parts.append(f'<text x="{sx(lanes):.1f}" y="{SVG_H-PAD_B+18}" fill="{GREY}" '
                     f'font-size="11" text-anchor="middle">{lanes}</text>')
    parts.append(f'<text x="{SVG_W//2}" y="{SVG_H-8}" fill="{GREY}" font-size="11" '
                 f'text-anchor="middle">concurrent lanes</text>')

    if knee_lane:
        kx = sx(min(max(knee_lane, x_min), x_max))
        parts.append(f'<line id="knee" x1="{kx:.1f}" y1="{PAD_T}" x2="{kx:.1f}" '
                     f'y2="{SVG_H-PAD_B}" stroke="{RED}" stroke-dasharray="5 4"/>')
        parts.append(f'<text x="{kx+5:.1f}" y="{PAD_T+12}" fill="{RED}" font-size="11">'
                     f'knee at {knee_lane}</text>')

    for key, color in (("lane_med", TEAL), ("cumulative", AMBER)):
        vals = [(p["lanes"], p[key]) for p in measured if p.get(key)]
        if vals:
            pts_s = " ".join(f"{sx(l):.1f},{sy(v):.1f}" for l, v in sorted(vals))
            parts.append(f'<polyline points="{pts_s}" fill="none" stroke="{color}" '
                         f'stroke-width="2"/>')
        for l, v in vals:
            parts.append(f'<circle cx="{sx(l):.1f}" cy="{sy(v):.1f}" r="3.5" '
                         f'fill="{color}"/>')
    for p in observed:
        if p.get("lane_med"):
            parts.append(f'<circle cx="{sx(p["lanes"]):.1f}" '
                         f'cy="{sy(p["lane_med"]):.1f}" r="5" fill="none" '
                         f'stroke="{GREY}" stroke-width="1.6"/>')
    for p in invalid:
        if p.get("lane_med"):
            x, y = sx(p["lanes"]), sy(min(p["lane_med"], y_max))
            parts.append(f'<path d="M{x:.1f} {y-6:.1f} L{x+6:.1f} {y:.1f} '
                         f'L{x:.1f} {y+6:.1f} L{x-6:.1f} {y:.1f} Z" fill="none" '
                         f'stroke="{RED}" stroke-width="1.4"/>')
    # Every legend entry is conditional on its series actually being drawn.
    # A legend that advertises a series is a claim about the page; when the
    # curve is an avg_curve blend there are no separate observed points at
    # all, so an unconditional "real traffic (observed)" entry would be a
    # permanent lie rather than an occasional one.
    solid_kind = "avg" if any(p.get("kind") == "avg" for p in measured) else "measured"
    # Each glyph is the MARK that series actually uses. A line glyph next to a
    # hollow-diamond series is a small lie the reader has no way to check.
    # The solid entries are conditional too. An observations-only curve has no
    # measured points at all, and an unconditional "per lane (measured)" beside
    # an empty plot is a claim about data that was never rendered.
    entries = []
    if measured:
        entries += [("line", TEAL, "per lane (" + solid_kind + ")"),
                    ("line", AMBER, "cumulative (" + solid_kind + ")")]
    if observed:
        entries.append(("ring", GREY, "real traffic (observed)"))
    drawn_invalid = [p for p in invalid if p.get("lane_med")]
    if drawn_invalid:
        # Same predicate as the marks loop above. A legend entry is a claim
        # about the page, and "queued — not concurrency" beside zero diamonds is
        # a claim about data that was never plotted.
        entries.append(("diamond", RED, "queued — not concurrency"))
    # Spacing follows the entry count so 2 entries are not crammed into a
    # 4-entry grid and 4 entries cannot run off a 900px canvas.
    step = max(150, min(190, (SVG_W - PAD_L - PAD_R - 40) // max(len(entries), 1)))
    # Wrapped so a test can count plotted marks without also counting the
    # legend's own glyphs: without this group, a 5-circle plot reports 6 and a
    # 1-diamond plot reports 2, which reads like a rendering bug and is not.
    parts.append('<g id="legend">')
    for i, (glyph, color, text) in enumerate(entries):
        x = PAD_L + i * step
        ly = PAD_T - 16            # second header row, clear of the title row
        if glyph == "line":
            parts.append(f'<line x1="{x}" y1="{ly}" x2="{x+22}" y2="{ly}" '
                         f'stroke="{color}" stroke-width="2"/>')
        elif glyph == "ring":
            parts.append(f'<circle cx="{x+11}" cy="{ly}" r="5" fill="none" '
                         f'stroke="{color}" stroke-width="1.6"/>')
        else:
            parts.append(f'<path d="M{x+11:.1f} {ly-6:.1f} L{x+17:.1f} {ly:.1f} '
                         f'L{x+11:.1f} {ly+6:.1f} L{x+5:.1f} {ly:.1f} Z" fill="none" '
                         f'stroke="{color}" stroke-width="1.4"/>')
        parts.append(f'<text x="{x+28}" y="{ly+4}" fill="#c8d0dc" font-size="11">'
                     f'{_t(text)}</text>')
    parts.append("</g>")
    parts.append("</svg>")
    return "".join(parts)

def combined_curve(sh, slots=None, include_untagged=False, stats=None,
                   pool_shapes=True):
    """Sweep points from the model's profile, plus passive observations.

    Observations reach here only if they name this model (load_passive). Rows
    whose model was guessed are dropped unless `include_untagged` is set, which
    is `report`'s opt-in and never the widget's: `stats["untagged_excluded"]`
    carries how many were dropped so a caller can say so out loud rather than
    just printing a smaller table.

    `pool_shapes` decides the harder question, and it is Salt's ruling rather
    than an inference of mine: the card shows every lane this model has ever been
    sampled at, whatever is booted right now. So observations are filtered by
    MODEL, not by boot shape, and lanes 3 and 4 stay on the axis when the engine
    is running two slots. What makes that honest instead of a merger of two
    machines is provenance: each point carries the shape(s) behind it (see
    observed_curve, avg_curve, curve_line), and `stats["shapes"]` tallies the
    rows per boot so a caller can say which lanes are foreign to the live one.
    With pool_shapes=False this keeps the old strict behaviour, one boot's curve,
    which `--current-shape` still asks for.

    Pooling also drops the PER-FILE thin-bin floor (min_n=1) and lets the pooled
    floor in _emittable decide: three observations spread across three boots are
    three independent samples of that lane, and the old rule threw two of them
    away for being alone in their file.
    """
    cur_sig = _shape_sig({"max_context": sh.get("max_context"),
                          "parallel": slots or sh.get("parallel")})
    sweep_pts = []
    if pool_shapes:
        # Pool sweep profiles across ALL boot shapes of this canonical model
        # (e.g. slots3 + slots4) so switching lane width never drops swept points.
        prefix = slug(canonical_model_name(sh.get("name"))) + "-ctx"
        seen_paths = set()
        if os.path.isdir(STATE_DIR):
            for fn in sorted(os.listdir(STATE_DIR)):
                if not (fn.startswith(prefix) and fn.endswith(".json")):
                    continue
                p_path = os.path.join(STATE_DIR, fn)
                seen_paths.add(p_path)
                try:
                    with open(p_path) as fh:
                        p_obj = json.load(fh)
                except (OSError, ValueError):
                    continue
                p_id = p_obj.get("identity") or {}
                # Extract slots from filename as fallback if identity.parallel is missing
                m_slots = re.search(r"-slots(\d+)\.json$", fn)
                p_par = p_id.get("parallel")
                if p_par is None and m_slots:
                    p_par = int(m_slots.group(1))
                p_sig = _shape_sig({"max_context": p_id.get("max_context") or sh.get("max_context"),
                                    "parallel": p_par}) or cur_sig
                for pt in p_obj.get("curve") or []:
                    sweep_pts.append(dict(pt, shapes=[p_sig] if p_sig else []))
        cur_path = profile_path(sh, slots=slots)
        if cur_path not in seen_paths:
            prof = load_profile(sh, slots=slots)
            sweep_pts.extend(dict(p, shapes=[cur_sig] if cur_sig else [])
                             for p in prof["curve"])
    else:
        prof = load_profile(sh, slots=slots)
        sweep_pts = [dict(p, shapes=[cur_sig] if cur_sig else [])
                     for p in prof["curve"]]
    raw = load_passive(sh.get("name"), include_untagged=True,
                       shape=None if pool_shapes else sh)
    if stats is not None:
        stats["untagged_excluded"] = (0 if include_untagged
                                      else count_untagged(raw))
    if not include_untagged:
        raw = {name: [r for r in reqs if not r.get("legacy")]
               for name, reqs in raw.items()}
        raw = {name: reqs for name, reqs in raw.items() if reqs}
    if stats is not None:
        # Tallied AFTER the untagged exclusion on purpose. Counting rows that are
        # about to be dropped told the operator this curve "pools 2 boot shapes"
        # when one of the two was a November capture that never reaches the card.
        tally = {}
        for reqs in raw.values():
            for r in reqs:
                sig = _shape_sig(r.get("shape")) or "unknown"
                tally[sig] = tally.get(sig, 0) + 1
        stats["shapes"] = tally
        stats["pooled"] = bool(pool_shapes)
        stats["current_shape"] = cur_sig
    return merge_curve(sweep_pts,
                       observations_by_file(raw, min_n=1 if pool_shapes else 3))

def cmd_report(args):
    sh = shape()
    stop = _refuse_unsupported(sh, "report")
    if stop:
        return stop
    st = engine_state(args.url, sh["backend"])
    slots = (st or {}).get("total_slots") or sh.get("parallel")
    stats = {}
    merged = combined_curve(sh, slots,
                            include_untagged=getattr(args, "include_untagged",
                                                     False),
                            pool_shapes=not getattr(args, "current_shape", False),
                            stats=stats)
    if not merged:
        hint = ""
        if stats.get("untagged_excluded"):
            # Printing "no data" while rows sat in a file two directories away
            # would send the reader to the engine. Say what was withheld and
            # how to see it.
            hint = (f" ({stats['untagged_excluded']} observation(s) from captures "
                    f"that name no model are excluded; add --include-untagged to "
                    f"see them, attributed to whoever asks)")
        print(f"no data for {profile_name(sh, slots)}{hint} — run "
              f"`omabench.py sweep` first, or `watch` to collect real traffic")
        return 1
    print(f"{sh['name']}  ·  ctx {sh['max_context']}  ·  booted slots {slots}")
    print(f"{'lanes':>6} {'per-lane':>10} {'cumulative':>11} {'ttft':>7}  kind")
    print("-" * 52)
    derived_rows = 0
    legacy_rows = 0
    for p in merged:
        has_cum = p.get("cumulative")
        # A passive point has no cumulative, and printing its PER-LANE rate under
        # a header that says "cumulative" made a 210 tok/s observation at 3 lanes
        # read as a 3x collapse in aggregate throughput. It is now the arithmetic
        # upper bound it stands in for, marked, with the rule stated below the
        # table.
        cum = has_cum if has_cum else (p.get("lane_med") or 0) * (p.get("lanes") or 0)
        derived_rows += 0 if has_cum else 1
        note = "" if p.get("valid", True) else " (invalid: " + (p.get("note") or "") + ")"
        if p.get("kind") == "passive" and str(p.get("source", "")).startswith("watch-"):
            # load_passive attributes untagged legacy captures to whatever model
            # is resident now. That assumption is the operator's to make, so it
            # gets printed rather than silently blended into the table.
            legacy_rows += 1
            note += " (untagged legacy capture, attributed to this model)"
        print(f"{p['lanes']:>6} {p.get('lane_med') or 0:>10.1f} "
              f"{cum:>10.1f}{'*' if not has_cum else ' '}"
              f"{p.get('ttft_med') or 0:>7.2f}  {p['kind']}{note}")
    if derived_rows:
        print(f"  * cumulative not recorded for {derived_rows} row(s) (observations "
              f"carry a per-lane rate only); shown as per-lane x lanes.")
    if legacy_rows:
        print(f"  {legacy_rows} row(s) come from legacy captures that carry no model "
              f"tag and were attributed to the resident model. Excluded from the "
              f"knee: passive lanes may set it now, but a guess about which model "
              f"the traffic belongs to may not.")
    if args.json:
        print(json.dumps(merged, indent=2))
        return 0
    # The knee comes from the blend, the same curve `curve` exports and the
    # widget draws, so the table, the graph marker and the widget can never
    # disagree. The GRAPH still takes the merged curve, because that is what
    # carries the separate hollow observation marks; blending first would
    # flatten real traffic into the measured series and lose the distinction.
    kn, kn_src = knee(avg_curve(merged), args.min_ratio, with_source=True)
    if kn:
        evid = ("sweep evidence" if kn_src == "sweep"
                else f"passive observations only, ≥{MIN_OBS_FOR_KNEE} per lane")
        print(f"knee: lanes ≤{kn} at ≥{args.min_ratio:.0%} of solo "
              f"({evid})")
    else:
        print("no knee yet — a knee needs a valid lane-1 point and at least one "
              "higher lane to compare against. The graph is drawn without one.")
    svg = render_svg(merged, knee_lane=kn, title=sh["name"])
    out = args.svg or os.path.join(STATE_DIR,
                                   profile_name(sh, slots).replace(".json", ".svg"))
    dest_dir = os.path.dirname(out)
    if dest_dir:                       # a bare filename has no directory to make
        os.makedirs(dest_dir, exist_ok=True)
    # Same discipline as every other artifact this tool writes: the profiles and
    # the widget's curve line already go out tmp+rename, and an interrupted report
    # was leaving a half-written SVG at the canonical path to be mistaken for a
    # render bug later.
    tmp = out + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(svg)
    os.replace(tmp, out)
    print(f"\ngraph: {out}")
    print('display: desktop_preview(action="open", url="<absolute path above>") '
          '— then LOOK at it; a well-formed XML file is not evidence the '
          'geometry is right.')
    return 0

def main(argv=None):
    ap = argparse.ArgumentParser(prog="omabench",
                                 description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:6969")
    ap.add_argument("--model", default="ALLMIND")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sweep", help="incremental concurrency sweep (generates load)")
    s.add_argument("--lanes", help="default 1..booted slots")
    s.add_argument("--tokens", type=int, default=512)
    s.add_argument("--prompt-tokens", type=int, default=2048,
                   help="approx distinct prompt tokens per lane (0 = short prompt)")
    s.add_argument("--no-warmup", dest="warmup", action="store_false", default=True,
                   help="skip the 16-token warmup before lane 1")
    s.add_argument("--runs", type=int, default=2)
    s.add_argument("--temperature", type=float, default=0.7)
    s.add_argument("--timeout", type=float, default=900)
    s.add_argument("--wait", type=float, default=120, help="seconds to wait for idle")
    s.add_argument("--min-ratio", type=float, default=0.5)
    s.add_argument("--no-metrics", action="store_true")
    s.set_defaults(fn=cmd_sweep)

    w = sub.add_parser("watch", help="passive capture of real traffic (no load)")
    w.add_argument("--minutes", type=float, default=60)
    w.add_argument("--interval", type=float, default=15)
    w.add_argument("--quiet", action="store_true")
    w.set_defaults(fn=cmd_watch)

    r = sub.add_parser("report", help="merged curve table + SVG")
    r.add_argument("--svg", help="output path (default alongside the profile)")
    r.add_argument("--json", action="store_true", help="dump merged points as JSON")
    r.add_argument("--min-ratio", type=float, default=0.5)
    r.add_argument("--current-shape", action="store_true",
                   help="restrict observations to the boot shape now running, "
                        "instead of pooling every boot this model has been "
                        "sampled on. Pooling is the default because the curve "
                        "answers 'how does this model scale', which is a "
                        "question about the model; use this when comparing two "
                        "shapes against each other.")
    r.add_argument("--include-untagged", action="store_true",
                   help="also use observations from captures that name no model. "
                        "Those rows are attributed to the model being reported on, "
                        "which is a guess: they are off by default and labelled "
                        "'untagged legacy capture' when shown.")
    r.set_defaults(fn=cmd_report)

    c = sub.add_parser("curve", help="print/refresh the widget's one-line curve")
    c.add_argument("--refresh", action="store_true",
                   help="also rewrite the widget's export file")
    c.add_argument("--min-ratio", type=float, default=0.5)
    c.add_argument("--current-shape", action="store_true",
                   help="export only the current boot's curve. Off by default: "
                        "the card's axis is supposed to show every lane this "
                        "model has been sampled at, whatever is booted (each "
                        "point still names the boot it came from).")
    # No --include-untagged here on purpose: the panel's card has no field for
    # "possibly another model's measurements", so this export only ever carries
    # rows whose model the capture actually states.
    c.set_defaults(fn=cmd_curve)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (ProfileUnreadable, ConfigUnreadable) as exc:
        # One handler for every subcommand and both config inputs: the point is
        # that no read path may quietly proceed as if the user's data did not
        # exist, and none may answer a bad file with a Python traceback.
        print(str(exc), file=sys.stderr)
        return 2

CURVES_DIR = os.path.expanduser("~/.config/llama-server/curves")

def curve_line(model_name, points, knee_lane=None, knee_src=None, stamp=None):
    """One-line export the widget tails, so QML parses it without python or
    JSON (it is not the same shape as .tps_history, which monitor.sh writes one
    "<epoch> <tps> <tokens>" per line):  name|stamp|knee[s|p]|"n_sweep n_obs"|
    "lane rate cum"[ …]
    The knee field carries a one-letter provenance suffix, "s" for a lane backed
    by sweep evidence and "p" for one that only passive observations support
    (see MIN_OBS_FOR_KNEE). It is a SUFFIX on purpose: the panel reads the knee
    with parseInt, which stops at the first non-digit, so an old panel keeps
    drawing the right lane and only the new one can say what the number rests
    on. No suffix means the caller did not say, and the card stays mute.
    Consumes the BLENDED curve from avg_curve (Design revision decision 3), so
    one point per lane carrying both sources. Invalid lanes — a measured batch
    that hit the queue — are excluded; the blend is a view, the profile JSON
    keeps every raw point."""
    pts = _emittable(points)
    stamp = int(time.time()) if stamp is None else stamp
    # Each point is "lane rate cum shapes". The fourth field names the boot
    # shape(s) the evidence came from ("262144x4", or "262144x2+262144x4" when a
    # lane really was sampled on both), and "-" when nothing recorded a shape —
    # e.g. a profile written before shapes were captured, which is honestly
    # "unknown" and not "the current one". Appended rather than inserted because
    # the panel splits each point on spaces and reads indices 0..2: an old panel
    # ignores the extra field and draws the same curve, while a new one can
    # answer "where did lane 4 come from?" without asking the engine.
    toks = "|".join("{:d} {:.0f} {:.0f} {}".format(
        p["lanes"], p["lane_med"], p.get("cumulative") or p["lane_med"],
        "+".join(sorted(p.get("shapes") or [])) or "-") for p in pts)
    n_sweep = sum(int(p.get("n_sweep") or 0) for p in pts)
    n_obs = sum(int(p.get("n_obs") or 0) for p in pts)
    # Field 0 is the display name and it is not quoted, while "|" is the
    # field separator the panel splits on. A name carrying a pipe shifts
    # every later field: the stamp lands in the knee slot and the provenance
    # counts land in the wrong place. The slug sanitises the filename; this
    # sanitises the line.
    safe = str(model_name or "").replace("|", " ").replace("\n", " ").strip()
    kn = "" if not knee_lane else "%d%s" % (
        int(knee_lane), {"sweep": "s", "passive": "p"}.get(knee_src or "", ""))
    return "{}|{}|{}|{} {}|{}".format(safe, stamp, kn, n_sweep, n_obs, toks)

def cmd_curve(args):
    sh = shape()
    stop = _refuse_unsupported(sh, "curve")
    if stop:
        # The docstring of _refuse_unsupported promised a gate on all four
        # subcommands and this, the one that rewrites the widget's file, had
        # none: an sglang boot could export a curve for a runtime report refuses
        # to print a table for.
        return stop
    if not (sh.get("name") or "").strip() or not slug(sh.get("name") or ""):
        # Before engine_state: a nameless identity has nothing to export, and
        # this path must not query the engine for a file it will not write.
        print("refusing: model.json reports no model name that can be turned "
              "into a curve filename — nothing to name the curve file with",
              file=sys.stderr)
        return 1
    st = engine_state(args.url, sh["backend"])
    slots = (st or {}).get("total_slots") or sh.get("parallel")
    # combined_curve, not load_profile: the widget's line has to carry the
    # passive source too, or a model that has only ever served real traffic shows
    # an empty chart while `report` prints a populated one.
    stats = {}
    blended = avg_curve(combined_curve(sh, slots, stats=stats,
                                       pool_shapes=not getattr(args,
                                                               "current_shape",
                                                               False)))
    kn, kn_src = knee(blended, args.min_ratio, with_source=True)
    print(curve_line(canonical_model_name(sh.get("name")), blended, kn, kn_src))
    shapes = stats.get("shapes") or {}
    if stats.get("pooled") and len(shapes) > 1:
        # The card shows pooled lanes and labels them; the terminal reader gets
        # the same fact in the same breath, because "lane 4 is from another boot"
        # is exactly the kind of thing a curve silently hides.
        print("note: curve pools %d boot shapes of this model (%s); live boot is "
              "%s. The card marks the lanes that came from elsewhere; "
              "--current-shape restricts it to one boot." % (
                  len(shapes),
                  ", ".join("%s: %d obs" % (k, v)
                            for k, v in sorted(shapes.items())),
                  stats.get("current_shape") or "unknown"), file=sys.stderr)
    if stats.get("untagged_excluded"):
        # stdout is the widget's line, one field per thing the panel can draw;
        # the panel has no field for "this may be another model's numbers", so
        # guessed-attribution rows are dropped upstream and named here instead.
        print(f"note: {stats['untagged_excluded']} observation(s) from captures "
              f"that name no model were excluded from this curve. The panel's "
              f"card cannot print that caveat, so they never ship; "
              f"`report --include-untagged` shows them.", file=sys.stderr)
    if args.refresh:
        # Two ways to end up with nothing to say, and both used to write an
        # empty line over the widget's existing curve: an engine that will not
        # answer, and a slot count that resolves to None (which also points the
        # profile lookup at a *-slotsNone.json that never existed). The curve
        # file is a cache the panel reads; blanking it is a visible regression
        # caused by a read failure.
        if not blended:
            print("refusing to touch the widget's curve: this run carries no "
                  "points (engine unreadable, or nothing measured yet). The "
                  "existing file is left exactly as it was.", file=sys.stderr)
            return 3
        if slots is None:
            print("refusing to touch the widget's curve: the booted slot count "
                  "is unknown, so this curve cannot be attributed to a profile.",
                  file=sys.stderr)
            return 3
        try:
            path = export_curve(sh.get("name"), blended, kn, kn_src)
        except EmptyCurve as exc:
            # The payload has to be non-empty, not merely the blend: a curve
            # whose every lane queued blends to points that all get filtered out
            # on the way to the file. Exit 3 rather than 1 so a caller chaining
            # `curve --refresh || alert` can tell "refused, existing file intact"
            # from "the engine would not answer".
            print(f"refusing to touch the widget's curve: {exc}",
                  file=sys.stderr)
            return 3
        print(f"wrote {path}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
