#!/usr/bin/env python3
"""omacap — what one lane costs in VRAM, and how many full-context lanes fit.

One question, read-only. For the model currently resident on :6969, the
engine's own /metrics says how big its KV partition is, how many slots it
booted, and how much VRAM it calls free. Divide, floor, report. The only
network traffic is a GET of /metrics and /props (via omabench's own fetcher);
nothing here starts, stops, reloads or unloads a server, and nothing here
sends a completion. `sweep`/`watch` stay in omabench, where the load is.

Why `free_bytes` is the SMALLER of two views
--------------------------------------------
This box reports its own free memory twice and the two answers disagree:
`engine.vram_free_mib` said 23836 MiB (~23.3 GiB) while
`hardware.gpus[0].mem_total - mem_used` said ~16.5 GiB. The engine's figure is
the larger because it counts memory the engine itself is holding in its arena
(`engine.arena_mib` 23353) as space it could still use. For "can this lane
FIT" the only safe reading is the pessimistic one, so we take the minimum and
treat a missing view as unknown, never as unlimited.

The caveat this box taught us (measured: basalt 0.5.5, RTX PRO 6000 Blackwell
96G, 'Flash-Next NVFP4-DQ6_K (Basalt, eGPU)', ctx 262144, kv int8, 4 booted
slots)
-----------------------------------------------------------------------------
The "free" VRAM is not empty space. `hardware.gpus[0].vram_parts.experts` =
67954016256 B (~63.3 GiB) of the card is the MoE expert cache, and nearly all
of the rest that the engine holds back is its arena (23353 MiB). So the bytes
that `fit_lanes` arithmetic happily spends on extra lanes are, in practice,
bytes taken away from expert residency or from the arena. On a dense model
that shows up as a clean OOM; on an MoE model it shows up as experts spilling
to PCIe and SSD, which means the extra lane BOOTS AND ANSWERS while making
every lane slower. A ceiling on what boots is therefore not evidence that it
performs: the measured performance ceiling is the knee computed elsewhere
(`omabench.knee`, from the sweep/passive curve), and this file never measures
speed. Anything this tool says about how N lanes will *feel* is INFERENCE, and
is labelled as such where it is printed.

Stdlib only. Pure functions take the metrics dict and are unit-testable with
no network; `capacity()` is the only thing that touches the wire.
"""

import argparse
import json
import os
import sys
import time

import omabench

VERSION = "1.0.0"

DEFAULT_URL = "http://127.0.0.1:6969"

MIB = 1024 * 1024


def _num(value):
    """An int/float we can do arithmetic on, else None.

    Deliberately strict: a JSON field that arrived as a string, a dict, or a
    bool is not a quantity, and coercing it with int(str) would let a changed
    wire format read as a plausible number instead of as unknown.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)      # a float byte count is still a byte count
    return None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _engine(metrics):
    return _dict(_dict(metrics).get("engine"))


def _gpu(metrics):
    """The first GPU record. Single-GPU box; a missing list is 'unknown', not
    'no GPU', which is why callers treat None-partition as fail-closed."""
    gpus = _dict(metrics).get("hardware")
    gpus = _dict(gpus).get("gpus")
    if not isinstance(gpus, list) or not gpus:
        return {}
    return _dict(gpus[0])


def _parts(metrics):
    return _dict(_gpu(metrics).get("vram_parts"))


def _kv_partition(metrics):
    """Bytes the engine has set aside for KV, or None.

    Absent partition and a zero-byte partition are both 'cannot price a lane',
    not 'a free lane'.
    """
    kv = _num(_parts(metrics).get("kv"))
    return kv if kv and kv > 0 else None


def _slots(metrics, total_slots=None):
    """Booted lane count, from the most live source to the least.

    live.slots.total (what the engine says it booted right now) ->
    engine.batch_slots (what it was configured to boot) ->
    /props total_slots (what the OpenAI-compat surface advertises). The first
    one that is a positive number wins; a zero anywhere is that source
    declining to answer, not an engine with no lanes.
    """
    live = _dict(_dict(metrics).get("live"))
    for cand in (_dict(live.get("slots")).get("total"),
                 _engine(metrics).get("batch_slots"),
                 total_slots):
        n = _num(cand)
        if n is not None and n > 0:
            return n
    return None


def _ctx(metrics):
    """Full context length per lane (max_context, falling back to context)."""
    eng = _engine(metrics)
    for cand in (eng.get("max_context"), eng.get("context")):
        n = _num(cand)
        if n is not None and n > 0:
            return n
    return None


def _with_slots(metrics, total_slots):
    """A copy of `metrics` with /props' total_slots installed as the booted
    count. /props advertises the slot count but is not one of the three live
    sources `feasible_lanes` reads, so it is fed in as data (never by mutating
    the caller's dict) rather than by widening that function's inputs."""
    m = dict(metrics)
    live = dict(_dict(m.get("live")))
    slots = dict(_dict(live.get("slots")))
    slots["total"] = int(total_slots)
    live["slots"] = slots
    m["live"] = live
    return m


def kv_per_lane_bytes(metrics, total_slots=None):
    """VRAM one additional full-context lane costs: KV partition // lanes.

    The KV pool is one partition shared by the booted lanes, and on this box
    `engine.elastic_kv_ceiling` == `engine.batch_slots` * `engine.max_context`,
    i.e. the pool is sized at FULL context per lane. Dividing the partition by
    the booted slot count therefore gives the per-lane price at the same shape
    a new lane would be created with — which is the only price worth quoting.

    It is a snapshot, not a constant: basalt's KV partition is elastic, and two
    live reads of /metrics on this box (same model, same ctx, same 4 booted
    slots) reported partitions of 7532969984 B and 4462739456 B, i.e. a per-lane
    price of 1.75 GiB and 1.04 GiB. Re-read it next to whatever decision uses it;
    never quote one run's price at a later engine state.

    None when the partition or a usable slot count is missing or zero.
    """
    kv = _kv_partition(metrics)
    slots = _slots(metrics, total_slots)
    if kv is None or slots is None:
        return None
    return kv // slots


def kv_per_token_bytes(metrics, total_slots=None):
    """Bytes of KV per token, the per-token price behind the per-lane price.

    Preferred route: partition // elastic_kv_ceiling — the engine's own
    "this many tokens of KV fit in this many bytes", which is the only source
    that already knows the KV dtype (int8 here) and page layout. Fallback
    route: per-lane bytes // ctx, which is the same quotient when the pool is
    sized full-context-per-lane (it is on this box: both routes give 7184).

    None if neither route has both its terms.
    """
    kv = _kv_partition(metrics)
    ceiling = _num(_engine(metrics).get("elastic_kv_ceiling"))
    if kv is not None and ceiling is not None and ceiling > 0:
        return kv // ceiling
    per_lane = kv_per_lane_bytes(metrics, total_slots)
    ctx = _ctx(metrics)
    if per_lane is None or ctx is None:
        return None
    return per_lane // ctx


def free_bytes(metrics):
    """Free VRAM, CONSERVATIVELY: the smaller of the two views this box gives.

    (a) hardware.gpus[0].mem_total - mem_used  — what the driver says is left
    (b) engine.vram_free_mib * 1 MiB          — what the engine claims

    They disagree because (b) includes memory the engine holds reserved as its
    arena. A fit decision may never be made against the bigger number, so we
    take the min. BOTH views must be present: a missing view is unknown, and
    unknown is not infinite — min() over whichever views happen to arrive would
    silently upgrade "we only have the optimistic number" into a fit decision.
    """
    gpu = _gpu(metrics)
    total, used = _num(gpu.get("mem_total")), _num(gpu.get("mem_used"))
    mib = _num(_engine(metrics).get("vram_free_mib"))
    if total is None or used is None or mib is None:
        return None
    return min(total - used, mib * MIB)


def model_note(metrics):
    """Identity string for the header: what is resident, in what shape.

    Names the resident model and its quant/KV/ctx only. It carries no
    performance claim, because nothing measured here supports one.
    """
    eng = _engine(metrics)
    static = _dict(_dict(metrics).get("hardware_static"))
    gpus = static.get("gpus")
    gpu_name = None
    if isinstance(gpus, list) and gpus:
        gpu_name = _dict(gpus[0]).get("name")
    bits = []
    if eng.get("model"):
        bits.append(str(eng["model"]))
    if eng.get("quant"):
        bits.append("quant %s" % eng["quant"])
    if eng.get("kv"):
        bits.append("kv %s" % eng["kv"])
    ctx = _ctx(metrics)
    if ctx:
        bits.append("ctx %d" % ctx)
    ceiling = _num(eng.get("elastic_kv_ceiling"))
    if ceiling:
        bits.append("kv pool %d tok" % ceiling)
    if gpu_name:
        bits.append("on %s" % gpu_name)
    return "; ".join(bits) or "unknown model"


MODES_JSON = os.path.expanduser("~/.config/llama-server/modes.json")


def active_mode_reserve_bytes(model_json=None, modes_json=None):
    """If the currently loaded model belongs to a mode in modes.json that
    declares `vram_reserve_gib` (e.g. `modes.gen` reserving VRAM for ComfyUI/H3),
    return (reserve_bytes, mode_name). Otherwise (0, None)."""
    mpath = model_json or omabench.MODEL_JSON
    jpath = modes_json or MODES_JSON
    try:
        with open(mpath) as fh:
            cur_name = omabench.canonical_model_name((json.load(fh) or {}).get("name") or "")
        if not cur_name:
            return 0, None
        with open(jpath) as fh:
            modes = (json.load(fh) or {}).get("modes") or {}
    except Exception:
        return 0, None
    for mname, mcfg in modes.items():
        if not isinstance(mcfg, dict):
            continue
        pname = omabench.canonical_model_name(mcfg.get("preset") or "")
        if pname and pname == cur_name:
            rg = _num(mcfg.get("vram_reserve_gib"))
            if rg is not None and rg > 0:
                return int(rg * (2 ** 30)), mname
    return 0, None


def feasible_lanes(metrics, min_lanes=1, reserve_bytes=0):
    """How many FULL-CONTEXT lanes this card could host, or None (fail closed).

    fit_lanes = floor((free_bytes - reserve_bytes) / kv_per_lane_bytes) + booted_lanes.
    When `reserve_bytes` is 0, the result is clamped so it never falls below
    `booted_lanes`. When a mode reserves VRAM for a co-resident workload (e.g.
    ComfyUI H3 in `gen` mode), `fit_lanes` can drop below `booted_lanes` to
    flag that the current boot is eating into the reserve.
    """
    per_lane = kv_per_lane_bytes(metrics)
    free = free_bytes(metrics)
    booted = _slots(metrics)
    ctx = _ctx(metrics)
    if per_lane is None or per_lane <= 0 or free is None \
            or booted is None or ctx is None:
        return None
    reserve = max(0, int(reserve_bytes or 0))
    if reserve > 0:
        avail = free - reserve
        fit = max(min_lanes, int(booted + (avail // per_lane)))
    else:
        extra = free // per_lane if free > 0 else 0
        fit = max(booted + extra, booted, min_lanes)
    out = {
        "per_lane_bytes": per_lane,
        "free_bytes": free,
        "fit_lanes": int(fit),
        "booted_lanes": int(booted),
        "ctx": int(ctx),
        "kv": _engine(metrics).get("kv"),
        "model_note": model_note(metrics),
    }
    if reserve > 0:
        out["reserve_bytes"] = reserve
    return out


def capacity(url=DEFAULT_URL, backend="basalt", reserve_bytes=None):
    """Thin I/O wrapper: GET /metrics + /props, then the pure functions.

    Never raises. Any transport or shape problem prints the reason to stderr
    and returns None — a server that will not answer is a fact to report, not
    a traceback.
    """
    try:
        want_json = (backend or "").lower() == "basalt"
        metrics = omabench._get_json_or_text(url, "/metrics", want_json)
        if metrics is None:
            print("capacity: %s/metrics did not answer with %s"
                  % (url.rstrip("/") + "/",
                     "JSON" if want_json else "a body"), file=sys.stderr)
            return None
        if not isinstance(metrics, dict):
            # A llama-family Prometheus scrape answers 200 and carries none of
            # the fields this arithmetic needs. Say so instead of dividing.
            print("capacity: %s/metrics is not basalt JSON (backend=%s); this "
                  "arithmetic needs engine/live/hardware fields"
                  % (url.rstrip("/") + "/", backend), file=sys.stderr)
            return None
        props = omabench._get_json_or_text(url, "/props", True) or {}
        if not isinstance(props, dict):
            props = {}
        total_slots = _num(props.get("total_slots"))
        # /props is the last-resort slot source (see _slots): only when neither
        # live.slots.total nor engine.batch_slots answered.
        if _slots(metrics) is None and total_slots:
            metrics = _with_slots(metrics, total_slots)
        if reserve_bytes is None:
            res_b, res_mode = active_mode_reserve_bytes()
        else:
            res_b, res_mode = int(reserve_bytes), None
        result = feasible_lanes(metrics, reserve_bytes=res_b)
        if result is None:
            # Re-run the parts so the refusal can name WHICH input is missing,
            # rather than shrugging at a live server that is mostly answering.
            missing = [name for name, val in (
                ("vram_parts.kv", _kv_partition(metrics)),
                ("booted slot count (live.slots.total / engine.batch_slots / "
                 "/props total_slots)", _slots(metrics)),
                ("conservative free bytes (hardware mem_total-mem_used and "
                 "engine.vram_free_mib)", free_bytes(metrics)),
                ("engine.max_context", _ctx(metrics)),
            ) if val is None]
            print("capacity: cannot decide — %s missing or zero in %s/metrics"
                  % (" and ".join(missing) or "inputs", url), file=sys.stderr)
            return None
        result["kv_per_token_bytes"] = kv_per_token_bytes(metrics, total_slots)
        if res_mode:
            result["reserve_mode"] = res_mode
        result["url"] = url
        return result
    except Exception as exc:                    # never let the wire be a crash
        print("capacity: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return None


def _gib(n):
    return "%.2f GiB" % (n / 2.0 ** 30) if n is not None else "unknown"


def _poll(url, backend, samples, delay):
    """Up to `samples` capacity reads, oldest first, `delay` seconds apart.

    The KV partition is ELASTIC on this engine. Measured on one unchanged boot
    (Flash-Next, ctx 262144, 4 slots): three consecutive read-only samples priced
    a lane at 2.47 / 2.49 / 1.90 GiB and a ceiling of 10 / 10 / 13 lanes, and an
    earlier session gave 1.04-1.75 GiB for the same shape. One GET therefore does
    not price a lane, it photographs a moment — and a ceiling read off one
    photograph can be 30% wrong in either direction. Multiple reads and a
    conservative pick is the honest version of a number the engine genuinely does
    not hold constant.
    """
    out = []
    for i in range(max(1, int(samples))):
        if i and delay:
            time.sleep(delay)
        cap = capacity(url, backend)
        if cap is not None:
            out.append(cap)
    return out


def _worst(reads):
    """The most conservative ceiling across reads, with the spread attached.

    Conservative means the SMALLEST lane budget, which is not the same as picking
    a number: it is the largest per-lane price and the smallest free pool, i.e.
    whichever read was least generous. Taking the latest or the median would let a
    lucky instant decide how many lanes somebody boots, and a boot that does not
    fit costs a GPU reset rather than a wrong number on a screen.
    """
    best = dict(min(reads, key=lambda c: c["fit_lanes"]))
    best["reads"] = [{k: c.get(k) for k in ("fit_lanes", "per_lane_bytes",
                                            "free_bytes", "kv_per_token_bytes")}
                     for c in reads]
    best["samples"] = len(reads)
    return best


def cmd_capacity(args):
    reads = _poll(args.url, args.backend, args.samples, args.delay)
    if not reads:
        # capacity() already named the reason on stderr; this is the exit code
        # a script can branch on, and the human line that says it out loud.
        print("capacity: could not decide a lane budget from %s "
              "(nothing was written to the engine)" % args.url, file=sys.stderr)
        return 2
    cap = _worst(reads) if len(reads) > 1 else reads[0]
    if args.json:
        print(json.dumps(cap, indent=2, sort_keys=True))
        return 0
    multi = cap.get("samples", 1) > 1
    print("model: %s" % cap["model_note"])
    print("kv per lane: %s (%d B)%s"
          % (_gib(cap["per_lane_bytes"]), cap["per_lane_bytes"],
             "   [worst of %d reads]" % cap["samples"] if multi else ""))
    if cap.get("kv_per_token_bytes") is not None:
        print("kv per token: %d B" % cap["kv_per_token_bytes"])
    print("free (conservative): %s (%d B)" % (_gib(cap["free_bytes"]),
                                              cap["free_bytes"]))
    print("booted lanes: %d" % cap["booted_lanes"])
    spread = ""
    if multi:
        fits = sorted({c["fit_lanes"] for c in cap["reads"]})
        spread = "  (%d reads: %s — the KV pool is elastic, so this is a range, " \
                 "not a measurement)" % (cap["samples"],
                                         "/".join(str(f) for f in fits))
    print("fit at full context (ctx %d): up to %d lanes%s"
          % (cap["ctx"], cap["fit_lanes"], spread))
    if cap["fit_lanes"] > cap["booted_lanes"]:
        print("note: %d extra lane(s) is a BOOT ceiling, not a performance "
              "claim — on an MoE model those bytes usually come out of the "
              "expert cache or the engine's arena, which buys PCIe/SSD spill "
              "and latency rather than an OOM. Any claim that they run well "
              "is inference; the measured ceiling is omabench's knee."
              % (cap["fit_lanes"] - cap["booted_lanes"]))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="omacap",
                                 description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("capacity", help="lane VRAM price and lane ceiling "
                                        "(read-only: GET /metrics + /props)")
    c.add_argument("--url", default=DEFAULT_URL)
    c.add_argument("--backend", default="basalt")
    c.add_argument("--json", action="store_true", help="dump the dict as JSON")
    c.add_argument("--samples", type=int, default=3,
                   help="read /metrics this many times and quote the most "
                        "conservative ceiling. The KV partition is elastic, so "
                        "one read is a photograph and not a price. 1 disables it.")
    c.add_argument("--delay", type=float, default=0.5,
                   help="seconds between samples")
    c.set_defaults(fn=cmd_capacity)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
