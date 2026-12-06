#!/usr/bin/env bash
# Poll the llama.cpp server (port 6969) + GPU VRAM for the omarchy widget.
# Emits key=value lines consumed by BarWidget.qml.
#
# --- what /metrics actually gives you (measured on this box, llama-server) ----
# llama-server batches its token counters at REQUEST COMPLETION, not live:
#   prompt_tokens_total, prompt_seconds_total, tokens_predicted_total,
#   tokens_predicted_seconds_total, spec_decode_* all advance in ONE step the
#   moment a request finishes. Measured here: a 41 s prefill of 18196 prompt
#   tokens and a 13.5 s decode of 500 tokens each looked completely idle to
#   those counters until the instant they ended. Classifying "is it generating"
#   off a predicted-token delta therefore reports idle for the entire duration
#   of every request — that was the bug in the previous version of this file.
#
# Only two things move live:
#   requests_processing   >0 while a request is in flight; flips within ~1 s of
#                         the request arriving and stays 1 through prefill.
#                         requests_deferred covers a queued request awaiting a
#                         slot: busy on the encoding side of the line.
#   n_decode_total        +1 per scheduler decode() iteration.
# The RATE of n_decode_total separates the two kinds of work, because decode()
# is called differently in each phase (measured with -ub 2048, MTP on):
#   prefill/encoding  -> one call per ub-sized chunk: 9 iterations for 18196
#                        tokens = ~0.2/s
#   decode/generating -> one call per token/draft: ~5-21/s
# That ~50-80x gap is the classifier. Idle bookkeeping ticks n_decode_total at
# ~0.4/s; it never coincides with requests_processing > 0, and a prefill is
# never mislabeled decoding because the previous phase entering a request is
# idle/encoding, not decoding.
#
# Consequence for the UI: a LIVE tok/s does not exist. tok/s is a per-completed
# run number, measured from the completion-batched predicted counters over the
# run window that begins at the last known-idle anchor.
#
# tok/W is a per-TURN number, and the turn is the whole request: encode + decode.
# It is generated tokens / joules, where joules is the integral of sampled power
# across the busy window -- so the prefill (encoding) cost is charged against the
# tokens it helped produce instead of being ignored. Power is read from the
# NVIDIA card when present, else the iGPU hwmon node. Each interval is a
# trapezoid (mean of its two endpoint samples) and the busy wall-clock span is
# accumulated with it, so AVGW is that integral over the SAME window -- not
# energy over the server's prefill+decode seconds, a different clock that read
# the average high.
#
# --- state (all scoped to ONE server session) ---------------------------------
# The counters reset with the process, so any snapshot older than the current
# process is meaningless arithmetic. A poll with no state seeds from the live
# counters instead of reading a missing baseline as 0 (which would mistake a
# whole session's counters for one enormous generation).
#   .pollstate    last poll: "<pred> <psec> <ndec> <busy> <phase> <epoch>"
#   .runanchor    baseline of the current measurement window:
#                 "<pred> <psec> <prom> <promsec>"; re-anchored whenever a
#                 run is committed or the server is idle, so each tok/s
#                 belongs to one run instead of accumulating drift
#   .turnanchor   counters at the last idle: "<pred> <psec> <prom> <promsec>"
#                 -- the baseline for per-turn tok/W
#   .energy       running power integral:
#                 "<joules> <busy_secs> <last_ts> <last_busy> <last_pwr>"
#   .last_tps     tok/s of the last completed run
#   .last_tps_enc prefill tok/s of the last completed run
#   .tps_history  ring of committed runs, "<epoch> <tps> <tokens>" per line,
#                 culled to HIST_MAX lines; the panel's sparkline reads it
# Polls serialize on .monitor.lock: two bar surfaces (one per monitor) host the
# widget and poll independently; unguarded read-modify-write lets one poller
# consume the other's baseline and reclassify against a stale snapshot.
set -u

BASE="${LLAMA_BASE_URL:-http://127.0.0.1:6969}"
CFG="${LLAMA_CFG_DIR:-$HOME/.config/llama-server}"
# Bounded state: the tok/s history keeps at most this many points (a sparkline
# ring, never a log). The panel reads the last 40 of them.
HIST_MAX=240
STATE="$CFG/.pollstate"
ANCHOR="$CFG/.runanchor"
LASTTPS="$CFG/.last_tps"
LASTENC="$CFG/.last_tps_enc"
LASTTTFT="$CFG/.last_ttft"
TOKW="$CFG/.last_tokw"     # tokens/joule over the last completed turn
AVGW="$CFG/.last_avgw"     # average watts over the last completed turn
ENERGY="$CFG/.energy"      # "<joules> <busy_secs> <last_ts> <last_busy> <last_pwr>"
TANCHOR="$CFG/.turnanchor" # counters at the last idle: "<pred> <psec> <prom> <promsec>"

# Which runtime is configured, read once here because the health probe below
# differs per backend. The probe ITSELF lives in probe.sh: one implementation
# of health/counts/ready/label shared with cardmode.py's gates.
cfg_backend=$(jq -r '.backend // empty' "$CFG/model.json" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
PROBE="$CFG/probe.sh"
[[ -f "$PROBE" ]] || PROBE="$HOME/.config/llama-server/probe.sh"
# shellcheck source=/dev/null
[[ -f "$PROBE" ]] && source "$PROBE"

# --- GPU power (watts) --------------------------------------------------------
# Prefer a discrete NVIDIA card when present (nvidia-smi), else the Strix Halo
# iGPU via its hwmon node. Prints watts, or nothing when unknown.
read_power() {
  local p="" f
  if command -v nvidia-smi >/dev/null 2>&1; then
    p=$(nvidia-smi --query-gpu=power.draw --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d ' ')
    # power.draw comes back as [N/A] when the card is idle, in MIG, or blocked
    # by permissions; accept only a real number, else fall back to the iGPU.
    [[ "$p" =~ ^[0-9]+([.][0-9]+)?$ ]] || p=""
  fi
  if [[ -z "$p" ]]; then
    for f in /sys/class/drm/card*/device/hwmon/hwmon*/power1_average; do
      [[ -r "$f" ]] || continue
      p=$(awk '{printf "%.1f", $1/1000000}' "$f" 2>/dev/null)
      [[ -n "$p" ]] && break
    done
  fi
  printf '%s' "${p:-}"
}

mkdir -p "$CFG" 2>/dev/null || true
# A contended poll SKIPS its tick (exit 0): a poller that could not take the
# lock must not touch the state files under the holder's feet.
exec 9>"$CFG/.monitor.lock" && flock -w 5 9 || exit 0

# fcmp A B OP -> float comparison. $(( )) cannot parse these values: they are
# floats and print in scientific notation once large (e.g. 1.61136e+06), which
# under set -u aborts the whole poll.
fcmp() { awk -v a="$1" -v b="$2" -v op="$3" \
  'BEGIN{ if(op=="<") exit !(a<b); if(op=="<=") exit !(a<=b); if(op==">") exit !(a>b); if(op==">=") exit !(a>=b); exit 1 }'; }

# --- server up/down: health (can it serve) vs unit state (is it running) ------
# During a model load the unit is active while /health is not ok yet; the
# widget needs both to show "loading" and to keep Stop/Restart reachable.
st="down"
_probe_health=$(probe_health "$cfg_backend" "$BASE" 2>/dev/null || echo down)
# "loading" is deliberately not ok: a basalt pack that has bound its HTTP
# server but not loaded reads exactly like a llama.cpp boot before /health
# answers, and the unit-active branch below renders both as loading.
[[ "$_probe_health" == "ok" ]] && st="ok"
# Verbatim unit state, NOT a bool. Collapsing everything that is not "active"
# into "inactive" erased the one distinction the operator needs: `inactive`
# means someone pressed Stop (leave it alone), `failed` means something died
# and nothing will restart it (Restart=no, deliberately). The bar and panel
# render those two differently, so the raw word travels through.
unit_state=$(systemctl --user is-active llama-server.service 2>/dev/null || true)
unit_state=${unit_state%%$'\n'*}
[[ -n "$unit_state" ]] || unit_state="unknown"

# --- resident: is the configured runtime's container actually alive? ---------
# /health and unit state cannot see it: during a graceful drain sglang answers
# /health 503 while still serving at full speed and holding ~94 GiB, and after
# a stop-timeout SIGKILL of the docker CLI the container survives ORPHANED in
# dockerd's cgroup, still bound to :6969 (2026-10-16). Only docker's own view
# settles residency; empty means no such container exists. All three
# containerized backends have a container that can go orphan this way, so the
# name is picked from the configured backend (matches the CONTAINER= line in
# serve-sglang.sh / serve-basalt.sh / serve-gufo.sh); the llama.cpp backends
# are systemd units, not containers, and get no docker probe.
resident=""
case "$cfg_backend" in
  sglang) _cn=sglang-llm ;;
  basalt) _cn=basalt-llm ;;
  gufo)   _cn=gufo-llm ;;
  *)      _cn="" ;;
esac
if [[ -n "$_cn" ]]; then
  resident=$(docker inspect -f '{{.State.Running}}' "$_cn" 2>/dev/null || true)
fi
unset _cn

# Instantaneous GPU power for this poll (also the raw sample fed to the peak
# tracker below).
pwr="$(read_power)"

pred=0; psec=0; ndec=0; proc=0; defer=0; prom=0; promsec=0
basalt_now=""
# A poll where /health is ok but the /metrics scrape came back EMPTY is
# poisoned: every counter below defaults to 0, and persisting those zeros
# as baselines makes the next real poll measure the whole session as one
# run (demonstrated: 820x-inflated tok_w, a garbage .tps_history point).
# The split is display fail-open / state fail-closed (the same contract
# probe.sh's counts uses): display keys still emit, but every
# STATE/ANCHOR/TANCHOR/ENERGY write and the commit/.tps_history path is
# skipped when METRICS_OK=0. No math changes -- just no poisoned writes.
METRICS_OK=0
if [[ "$st" == "ok" ]]; then
  metrics=$(curl -sf --max-time 2 "$BASE/metrics" 2>/dev/null)
  [[ -n "${metrics:-}" ]] && METRICS_OK=1
  # The request split comes from probe.sh (the same numbers cardmode's drain
  # check reads); the token counters below stay here because they exist only
  # for the widget's rate math.
  _counts=$(probe_counts "$cfg_backend" "$BASE" "${metrics:-}" 2>/dev/null || true)
  [[ -n "$_counts" ]] && read -r proc defer <<<"$_counts"
  if [[ "$cfg_backend" == "sglang" ]]; then
    # SGLang exposes sglang:* with verbose labels, so match on the family name
    # and take the last field. Values are floats (122.0, 15.198226951000834);
    # never feed them to $(( )) -- see the fcmp note above.
    # NB: counters SPLIT by the is_streaming label (measured 2026-10-15):
    # streaming clients (Hermes) land on a different series than plain curls.
    # A first-match 'print $NF; exit' read silently sees only one series --
    # the tok/s math then divides a near-empty counter. SUM all matching lines.
    pred=$(awk '/^sglang:generation_tokens_total\{/{s+=$NF} END{printf "%.1f", s+0}' <<<"$metrics")
    # SGLang publishes no decode-seconds counter (forward_execution_seconds_total
    # is absent from the exposition), so the rate pair is total request latency.
    # pred/psec is therefore tokens per second of REQUEST time, prefill
    # included -- a different quantity from llama.cpp's
    # tokens_predicted_seconds_total. Do not read the two as equivalent.
    psec=$(awk '/^sglang:e2e_request_latency_seconds_sum\{/{s+=$NF} END{printf "%.6f", s+0}' <<<"$metrics")
    # Prefill pair. prompt_tokens is NOT the prefill work: radix-cache hits
    # land in the same counter (measured: 5.1M device_hit vs ~350k actually
    # computed). For an honest encode rate use the prefill-COMPUTE counter
    # over prefill seconds ~= TTFT minus queue time. The anchor layout stays
    # "pred psec prom promsec" for all backends; only the sglang branch
    # redefines what prom/promsec hold.
    promsec=$(awk '/^sglang:time_to_first_token_seconds_sum\{/{s+=$NF} END{printf "%.6f", s+0}' <<<"$metrics")
    peff=$(awk '/^sglang:prefill_effective_tokens_total\{.*mode="input"/{s+=$NF} END{printf "%.1f", s+0}' <<<"$metrics")
    tq=$(awk '/^sglang:queue_time_seconds_sum\{/{s+=$NF} END{printf "%.6f", s+0}' <<<"$metrics")
    prom="${peff:-0}"
    promsec=$(awk -v t="${promsec:-0}" -v q="${tq:-0}" 'BEGIN{d=t-q; if(d<0)d=0; printf "%.6f", d}')
    # Phase discriminator. There is no per-iteration decode counter, so reuse
    # the generated-token counter: its rate is tokens/s, which straddles the
    # same 2.0/s line below (generating ~150/s, chunked prefill ~0/s).
    ndec="$pred"
  elif [[ "$cfg_backend" == "basalt" ]]; then
    # Basalt publishes ONE JSON document instead of Prometheus text. Its
    # `totals` object is monotonic across the process (written, decode_ms,
    # prompt, reused, prompt_ms, since load), so the identical window math
    # the GGUF backends use applies unchanged -- delta(tokens)/delta(seconds)
    # on a run boundary. `live.slots` gives the request split, and each entry
    # in `requests` carries the engine's own measured rate for that request
    # (the last-run TTFT cell reads the newest one).
    #
    # `reused` is the prefix a conversation checkpoint restored: counting it
    # as prefill work would inflate the encode rate exactly the way sglang's
    # radix-cache hits did on 2026-10-15 (5.1M device_hit vs ~350k computed),
    # so prom is prompt MINUS reused. Prompt_ms is the engine's own prompt
    # time, which is why warm resumes add almost nothing to it.
    # One field per LINE plus mapfile, never `read` on a TSV line: `read`
    # collapses empty fields, so a null live.tok_s or an empty requests[]
    # slid every later value left (tps_now showed the lane count, phase
    # landed on the word "generating"). jq prints '' for the // "" defaults
    # and mapfile preserves each empty line as an empty element.
    mapfile -t _brow < <(jq -r '
      [ (.totals.written // 0), (.totals.decode_ms // 0), (.totals.prompt // 0),
        (.totals.reused // 0), (.totals.prompt_ms // 0),
        ([.requests[]?] | sort_by(.time) | last | .ttft_s // ""),
        (.live.state // ""), (.live.tok_s // ""),
        (.live.slots.total // "") ] | .[]' \
      <<<"$metrics" 2>/dev/null || true)
    _bw="${_brow[0]:-}"; _bdms="${_brow[1]:-}"; _bp="${_brow[2]:-}"
    _br="${_brow[3]:-}"; _bpms="${_brow[4]:-}"; _bttft="${_brow[5]:-}"
    _bstate="${_brow[6]:-}"; _bnow="${_brow[7]:-}"; _bslots="${_brow[8]:-}"
    pred="${_bw:-0}"
    psec=$(awk -v n="${_bdms:-0}" 'BEGIN{ printf "%.3f", n/1000 }')
    prom=$(awk -v a="${_bp:-0}" -v b="${_br:-0}" 'BEGIN{ printf "%.1f", (a>b ? a-b : 0) }')
    promsec=$(awk -v n="${_bpms:-0}" 'BEGIN{ printf "%.3f", n/1000 }')
    # Same phase trick as sglang: there is no per-iteration decode counter, so
    # reuse the output-token counter -- its rate is tokens/s and straddles the
    # 2.0/s line below (generating ~150-400/s, chunked prefill ~0/s).
    ndec="$pred"
    basalt_ttft="${_bttft:-}"
    basalt_state="${_bstate:-}"
    basalt_now="${_bnow:-}"
    basalt_slots_total="${_bslots:-}"
  else
    pred=$(awk '/^llamacpp:tokens_predicted_total /{print $2; exit}' <<<"$metrics")
    psec=$(awk '/^llamacpp:tokens_predicted_seconds_total /{print $2; exit}' <<<"$metrics")
    ndec=$(awk '/^llamacpp:n_decode_total /{print $2; exit}' <<<"$metrics")
    prom=$(awk '/^llamacpp:prompt_tokens_total /{print $2; exit}' <<<"$metrics")
    promsec=$(awk '/^llamacpp:prompt_seconds_total /{print $2; exit}' <<<"$metrics")
  fi
  pred=${pred:-0}; psec=${psec:-0}; ndec=${ndec:-0}; proc=${proc:-0}; defer=${defer:-0}
  prom=${prom:-0}; promsec=${promsec:-0}
fi

# Gufo (serve-gufo.sh) serves /metrics under llamacpp: names but only exposes
# completion-batched token counters plus the latest speed gauges: no
# n_decode_total and no live request counters. Detect the shape and use its
# own signals (journal request events) in the branch below.
GUFO=0; SGLANG=0
if [[ "$cfg_backend" == "sglang" ]]; then
  SGLANG=1
elif [[ "$cfg_backend" == "basalt" ]]; then
  :   # Basalt's /metrics is JSON, not Prometheus text: it carries no
      # llamacpp:/sglang: families to classify, and it must not fall into the
      # Gufo probe below (which would relabel the backend and read journal
      # events that will never exist for it).
elif [[ "$st" == "ok" ]] && ! grep -q '^llamacpp:n_decode_total ' <<<"${metrics:-}"; then
  GUFO=1
fi

busy=0
if fcmp "$proc" 0 ">" || fcmp "$defer" 0 ">"; then busy=1; fi

now=$(date +%s)
activity="idle"
commit=0

if [[ "$GUFO" == 1 ]]; then
  # Gufo profile: its counters only move at request completion, but its journal
  # logs one received/completed event per request and a measured decode_tps on
  # completion. Scope counts to this service invocation so a restart cannot
  # leak a half-open request into the next session.
  invid=$(systemctl --user show -p InvocationID --value llama-server.service 2>/dev/null || true)
  jl=""
  if [[ -n "$invid" ]]; then
    # Full invocation journal, not a tail window: --log-progress floods the
    # journal (hundreds of lines per request), and a capped tail scrolls out a
    # request's received event while keeping its completed pair — inflight goes
    # negative, clamps to zero, and the phase display dies. Filtered at capture
    # to the two tags this profile actually reads.
    jl=$(journalctl --user -u llama-server.service "_SYSTEMD_INVOCATION_ID=$invid" --no-pager -o cat 2>/dev/null | grep -E '\[http\]|\[progress\]' || true)
  fi
  nrecv=$(grep -c 'event=received .*path=/v1/chat/completions' <<<"$jl" || true)
  ncomp=$(grep -c 'event=completed .*path=/v1/chat/completions' <<<"$jl" || true)
  proc=$(( ${nrecv:-0} - ${ncomp:-0} ))
  [[ "$proc" -lt 0 ]] && proc=0
  busy=0
  if [[ "$proc" -gt 0 ]]; then busy=1; fi
  # Queue accounting: gufo exports no requests_deferred, but its admission
  # model is exact for this split — at most <sessions> requests run (bounded
  # executor pool, SERVER.md), the rest wait in kQueued. Split the
  # journal-derived inflight count accordingly. llama.cpp reports both
  # natively through the metrics path above.
  sess=$(awk -F= '/^sessions=/{print $2; exit}' "$CFG/.gufo_runtime" 2>/dev/null || true)
  sess=${sess:-1}
  defer=0
  if [[ "$proc" -gt "$sess" ]]; then
    defer=$((proc - sess))
    proc=$sess
  fi
  # Live phase from gufo's --log-progress events: the latest phase= field names
  # prefill or decode per in-flight request. No progress line yet means the
  # request just landed — prefill always comes first, so "encoding" is the
  # honest default until the first chunk logs.
  activity="idle"
  if [[ "$busy" == 1 ]]; then
    # Phase lines after the latest received event describe the in-flight
    # request; earlier ones are a finished run's leftovers and would mislabel
    # the gap before the first prefill chunk logs.
    start=$(grep -n 'event=received .*path=/v1/chat/completions' <<<"$jl" | tail -1 | cut -d: -f1)
    ph=""
    if [[ -n "$start" ]]; then
      ph=$(tail -n "+$start" <<<"$jl" | grep -o 'phase=[a-z]*' | tail -1 | cut -d= -f2 || true)
    fi
    case "$ph" in
      decode) activity="decoding" ;;
      *)      activity="encoding" ;;
    esac
  fi
  lastc=$(grep 'event=completed .*path=/v1/chat/completions' <<<"$jl" | tail -1 || true)
  dt=$(grep -o 'decode_tps=[0-9.]*' <<<"$lastc" | head -1 | cut -d= -f2 || true)
  et=$(grep -o 'prefill_tps=[0-9.]*' <<<"$lastc" | head -1 | cut -d= -f2 || true)
  tt=$(grep -o 'ttft_ms=[0-9.]*' <<<"$lastc" | head -1 | cut -d= -f2 || true)
  # Decode stays the headline number (the bar shows only it); encode and TTFT
  # feed the panel's last-run rows. Gufo logs all three measured per request.
  if [[ -n "$dt" ]]; then printf '%s\n' "$dt" > "$LASTTPS"; else rm -f "$LASTTPS"; fi
  if [[ -n "$et" ]]; then printf '%s\n' "$et" > "$LASTENC"; else rm -f "$LASTENC"; fi
  if [[ -n "$tt" ]]; then printf '%s\n' "$tt" > "$LASTTTFT"; else rm -f "$LASTTTFT"; fi
  # The llama.cpp run-window state is meaningless here; keep it cleared so a
  # later switch back to a llama.cpp backend starts from a clean baseline.
  # (Skipped on a poisoned poll: STATE/ANCHOR deletion is a state write too.)
  if [[ "$METRICS_OK" == 1 ]]; then
    rm -f "$STATE" "$ANCHOR" 2>/dev/null || true
  fi
elif [[ "$st" != "ok" ]]; then
  # A stopped server has no valid baseline and no last run worth showing: drop
  # the state so a restart cannot compare across process boundaries or display
  # a dead session's speed. (.last_tps is still emitted, empty, so the widget
  # clears its readout instead of keeping the stale number. .turnanchor and
  # .energy belong to the dead session too -- leaving them behind lets the
  # first poll of the new process diff its counters against the old one's.)
  rm -f "$STATE" "$ANCHOR" "$LASTTPS" "$LASTENC" "$LASTTTFT" "$TOKW" "$AVGW" "$TANCHOR" "$ENERGY"
else
  if [[ ! -f "$STATE" ]]; then
    # First poll of a server session: the counters belong to the process that
    # just started, so they are a baseline, not evidence of an in-flight run.
    # If the server is already busy we cannot classify the phase yet —
    # encoding is the honest label until the n_decode rate is observable on
    # the next poll.
    if [[ "$busy" == 1 ]]; then activity="encoding"; fi
    # Seeding baselines from a poisoned (all-zero) scrape would start the
    # window on fake counters; skip and let the next good poll seed.
    if [[ "$METRICS_OK" == 1 ]]; then
      printf '%s %s %s %s %s %s\n' "$pred" "$psec" "$ndec" "$busy" "$activity" "$now" > "$STATE"
      printf '%s %s %s %s\n' "$pred" "$psec" "$prom" "$promsec" > "$ANCHOR"
    fi
  else
    read -r p_pred p_psec p_ndec p_busy p_phase p_ts <<< "$(cat "$STATE" 2>/dev/null || echo '0 0 0 0 idle 0')"
    read -r a_pred a_psec a_prom a_promsec <<< "$(cat "$ANCHOR" 2>/dev/null || echo "$pred $psec $prom $promsec")"
    a_pred=${a_pred:-$pred}; a_psec=${a_psec:-$psec}
    a_prom=${a_prom:-$prom}; a_promsec=${a_promsec:-$promsec}

    # Poll spacing varies (two pollers share the state, timers drift), so the
    # classifier is a rate over the real gap, floored so a near-zero gap
    # cannot fabricate a huge rate.
    dt=$(awk -v a="$now" -v b="$p_ts" 'BEGIN{ d=a-b; if(d<0.25) d=0.25; printf "%.3f", d }')
    drate=$(awk -v a="$ndec" -v b="$p_ndec" -v t="$dt" 'BEGIN{ printf "%.3f", (a-b)/t }')

    if [[ "$busy" == 1 ]]; then
      if [[ "$cfg_backend" == "basalt" ]]; then
        # Basalt names its own phase, and its token totals only advance at
        # request COMPLETION -- the rate heuristic below would read a
        # five-minute generation as flat zeros and label it "encoding", so
        # basalt NEVER consults it. Trust live.state: generating/thinking/
        # answering are decode phases; reading/prompt/loading are prefill.
        # When live.state is empty (field missing mid-load), carry the
        # previous poll's phase; with no previous phase either, encoding is
        # the honest default.
        if [[ -n "${basalt_state:-}" ]]; then
          case "$basalt_state" in
            generating|thinking|answering) activity="decoding" ;;
            *)                             activity="encoding" ;;
          esac
        else
          activity="${p_phase:-}"
          [[ -n "$activity" ]] || activity="encoding"
        fi
      elif fcmp "$drate" 2.0 ">=" || \
         { [[ "$p_phase" == "decoding" ]] && fcmp "$drate" 1.0 ">="; }; then
        activity="decoding"
      else
        activity="encoding"
      fi
    fi

    # Run boundary: an in-flight request ended (busy fell 1->0), or the
    # completion-batched predicted counter moved since the window anchor (a
    # run began and finished entirely between two polls).
    pred_moved=0
    fcmp "$pred" "$a_pred" ">" && pred_moved=1
    if { [[ "$p_busy" == 1 ]] && [[ "$busy" == 0 ]]; } || [[ "$pred_moved" == 1 ]]; then
      commit=1
    fi

    # A poisoned (all-zero) scrape must not commit a phantom run into the
    # last-run files or the history ring, nor re-anchor on zeros, nor
    # overwrite .pollstate with zero counters -- the next good poll keeps
    # the last real baselines.
    if [[ "$commit" == 1 && "$METRICS_OK" == 1 ]]; then
      awk -v a="$pred" -v b="$a_pred" -v x="$psec" -v y="$a_psec" \
        'BEGIN{ dt=a-b; ds=x-y; if (dt>0 && ds>0.001) printf "%.1f\n", dt/ds }' > "$LASTTPS.tmp"
      if [[ -s "$LASTTPS.tmp" ]]; then
        mv "$LASTTPS.tmp" "$LASTTPS"
        # One history point per run boundary that actually produced tokens, for
        # the panel's graph. The value is the same AGGREGATE tok/s the panel
        # shows (all lanes), plus the tokens it covered; trimmed to a
        # sparkline-sized ring so it never grows into a log file.
        _hist="$CFG/.tps_history"
        _dtok=$(awk -v a="$pred" -v b="$a_pred" 'BEGIN{ printf "%.0f", a-b }')
        printf '%s %s %s\n' "$(date +%s)" "$(cat "$LASTTPS")" "${_dtok:-0}" >> "$_hist"
        # Cull on every append, not periodically: the file can never exceed
        # HIST_MAX lines, so a burst of runs (or a year of use) cannot grow it.
        # tmp+mv keeps a reader from ever seeing a half-written file.
        tail -n "$HIST_MAX" "$_hist" > "$_hist.tmp" 2>/dev/null && mv "$_hist.tmp" "$_hist"
      else
        rm -f "$LASTTPS.tmp"
      fi
      # Encode (prefill) rate over the same window: prompt tokens / prompt
      # seconds, both completion-batched like the decode counters.
      awk -v a="$prom" -v b="$a_prom" -v x="$promsec" -v y="$a_promsec" \
        'BEGIN{ dt=a-b; ds=x-y; if (dt>0 && ds>0.001) printf "%.1f\n", dt/ds }' > "$LASTENC.tmp"
      if [[ -s "$LASTENC.tmp" ]]; then mv "$LASTENC.tmp" "$LASTENC"; else rm -f "$LASTENC.tmp"; fi
      if [[ "$SGLANG" == 1 ]]; then
        # SGLang is the one backend whose /metrics carries TTFT directly:
        # sum/count is the mean over all requests served this session.
        # Sum across is_streaming series like the counter block above.
        _ts=$(awk '/^sglang:time_to_first_token_seconds_sum\{/{s+=$NF} END{print s+0}' <<<"${metrics:-}")
        _tc=$(awk '/^sglang:time_to_first_token_seconds_count\{/{s+=$NF} END{print s+0}' <<<"${metrics:-}")
        awk -v s="${_ts:-0}" -v c="${_tc:-0}" 'BEGIN{ if (c>0) printf "%.0f\n", 1000*s/c }' > "$LASTTTFT.tmp"
        if [[ -s "$LASTTTFT.tmp" ]]; then mv "$LASTTTFT.tmp" "$LASTTTFT"; else rm -f "$LASTTTFT.tmp"; fi
      elif [[ "$cfg_backend" == "basalt" ]]; then
        # Basalt measures TTFT per request; the newest completed one in
        # `requests` carries it. Empty until something has completed.
        if [[ -n "${basalt_ttft:-}" ]]; then
          awk -v t="$basalt_ttft" 'BEGIN{ printf "%.0f\n", t*1000 }' > "$LASTTTFT.tmp"
          if [[ -s "$LASTTTFT.tmp" ]]; then mv "$LASTTTFT.tmp" "$LASTTTFT"; else rm -f "$LASTTTFT.tmp"; fi
        else
          rm -f "$LASTTTFT"
        fi
      else
        # llama-server /metrics carries no time-to-first-token; leave the panel
        # cell empty rather than inventing one from prefill time.
        rm -f "$LASTTTFT"
      fi
    fi
    # Re-anchor whenever a run was measured or the server is idle, so the next
    # window starts from known-idle counters instead of inheriting a finished
    # run's tokens. (Poisoned polls never anchor; see METRICS_OK above.)
    if [[ ( "$commit" == 1 || "$busy" == 0 ) && "$METRICS_OK" == 1 ]]; then
      printf '%s %s %s %s\n' "$pred" "$psec" "$prom" "$promsec" > "$ANCHOR"
    fi

    if [[ "$METRICS_OK" == 1 ]]; then
      printf '%s %s %s %s %s %s\n' "$pred" "$psec" "$ndec" "$busy" "$activity" "$now" > "$STATE"
    fi
  fi
fi

# --- turn efficiency: tokens/joule over the whole turn (encode + decode) -----
# A turn runs idle -> idle: one request, or a back-to-back burst with no idle
# gap. Energy is the integral of sampled power across the busy window, so the
# prefill (encoding) cost is inside the denominator, not ignored; averaging the
# integral, not a peak sample, is what makes it a turn figure.
nowf=$(date +%s.%N)
read -r e_j e_t e_ts e_busy e_pwr < <(cat "$ENERGY" 2>/dev/null || echo "0 0 0 0 ")
e_j=${e_j:-0}; e_t=${e_t:-0}; e_ts=${e_ts:-0}; e_busy=${e_busy:-0}; e_pwr=${e_pwr:-}
if [[ "$st" == "ok" ]] && awk -v b="$e_ts" 'BEGIN{exit !(b>0)}' && [[ -n "${pwr:-}" ]]; then
  # Only integrate across a sane gap; a sleep/hiccup must not inject energy.
  dte=$(awk -v a="$nowf" -v b="$e_ts" 'BEGIN{ printf "%.3f", a-b }')
  if awk -v d="$dte" 'BEGIN{ exit !(d>0 && d<=10) }'; then
    if [[ "$busy" == 1 || "$e_busy" == 1 ]]; then
      # Trapezoid: half the previous sample's power plus half this one's. This
      # is what stops the idle tail at each turn boundary being charged at the
      # full busy power.
      if [[ -n "$e_pwr" ]]; then
        e_j=$(awk -v a="$e_j" -v p="$e_pwr" -v q="$pwr" -v s="$dte" 'BEGIN{ printf "%.4f", a + (p+q)/2*s }')
      else
        e_j=$(awk -v a="$e_j" -v q="$pwr" -v s="$dte" 'BEGIN{ printf "%.4f", a + q*s }')
      fi
      e_t=$(awk -v a="$e_t" -v s="$dte" 'BEGIN{ printf "%.3f", a+s }')
    fi
  fi
fi

if [[ "$st" == "ok" && "$METRICS_OK" == 1 ]]; then
  # Anchor = counters at the last idle. Both backends advance
  # tokens_predicted_total at request completion, so one rule covers llama + gufo.
  # (METRICS_OK: a poisoned poll's zeroed pred would drag the turn anchor and
  # the energy integral down to fake values -- see the split at the fetch.)
  read -r t_pred t_psec t_prom t_promsec < <(cat "$TANCHOR" 2>/dev/null || echo "$pred $psec $prom $promsec")
  t_pred=${t_pred:-$pred}
  if fcmp "$pred" "$t_pred" ">"; then
    outtok=$(awk -v a="$pred" -v b="$t_pred" 'BEGIN{ printf "%.0f", a-b }')
    if fcmp "$outtok" 0 ">" && fcmp "$e_j" 0 ">"; then
      awk -v n="$outtok" -v e="$e_j" 'BEGIN{ printf "%.4f\n", n/e }' > "$TOKW.tmp"
      if [[ -s "$TOKW.tmp" ]]; then mv "$TOKW.tmp" "$TOKW"; else rm -f "$TOKW.tmp"; fi
      awk -v e="$e_j" -v t="$e_t" 'BEGIN{ if (t>0) printf "%.1f\n", e/t }' > "$AVGW.tmp"
      if [[ -s "$AVGW.tmp" ]]; then mv "$AVGW.tmp" "$AVGW"; else rm -f "$AVGW.tmp"; fi
    fi
    printf '%s %s %s %s\n' "$pred" "$psec" "$prom" "$promsec" > "$TANCHOR"
    e_j=0; e_t=0
  fi
  if [[ "$busy" == 0 ]]; then
    printf '%s %s %s %s\n' "$pred" "$psec" "$prom" "$promsec" > "$TANCHOR"
    e_j=0; e_t=0
  fi
else
  e_j=0; e_t=0
fi
if [[ "$METRICS_OK" == 1 ]]; then
  printf '%s %s %s %s %s\n' "$e_j" "$e_t" "$nowf" "$busy" "${pwr:-}" > "$ENERGY"
fi

last=$(cat "$LASTTPS" 2>/dev/null || true)

# --- active model from config --------------------------------------------------
model=$(jq -r '.model // empty' "$CFG/model.json" 2>/dev/null || true)
# Preset name, when the active model was set via a preset (see modelctl set).
name=$(jq -r '.name // empty' "$CFG/model.json" 2>/dev/null || true)

# --- backend actually serving --------------------------------------------------
# Truth from the running runtime when up (gufo's llamacpp: metric set lacks
# n_decode_total, see the GUFO probe above), else the configured backend from
# model.json so a loading or offline server still names the right runtime.
cfg_backend=$(jq -r '.backend // empty' "$CFG/model.json" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
backend="${cfg_backend:-llama}"
if [[ "$st" == "ok" ]]; then
  if [[ "$SGLANG" == 1 ]]; then backend="sglang"
  elif [[ "$GUFO" == 1 ]]; then backend="gufo"
  elif [[ "$cfg_backend" == "basalt" ]]; then backend="basalt"
  else backend="llama"; fi
fi

# --- GPU VRAM ------------------------------------------------------------------
# Which GPU's memory is meaningful depends on the backend. The GGUF backends
# serve on the Strix Halo iGPU, so the Radeon's carve is the right number there
# (take the first DRM card that reports VRAM rather than assuming card1). The
# SGLang backend runs on the discrete card behind the USB4 tunnel, so read the
# NVIDIA card for it -- the power sample already comes from that card, and
# pairing it with the idle iGPU's 32 GB carve made the panel incoherent.
vram=""; vtotal=""
# Which card MATTERS: the one hosting the model on :6969. SGLang is known to
# sit on the discrete card; the gen-mode 27B is a CUDA build of llama-server
# on the same card (it holds ~41 GiB there), and gating this on "sglang" made
# the panel report the idle iGPU's carve instead -- exactly in the mode where
# the number is needed, because Comfy loads onto that card next.
nvidia_hosts_llm=""
if command -v nvidia-smi >/dev/null 2>&1; then
  if [[ "$cfg_backend" == "sglang" || "$cfg_backend" == "basalt" ]]; then
    nvidia_hosts_llm=1
  else
    _llm_pid=$(systemctl --user show -p MainPID --value llama-server.service 2>/dev/null || true)
    if [[ -n "${_llm_pid:-}" && "$_llm_pid" != "0" ]] \
      && ls -l "/proc/$_llm_pid/fd" 2>/dev/null | grep -q nvidia0; then
      nvidia_hosts_llm=1
    fi
    unset _llm_pid
  fi
fi
if [[ -n "$nvidia_hosts_llm" ]]; then
  # nvidia-smi reports MiB; the widget renders bytes / 1073741824.
  read -r _used _total < <(nvidia-smi --query-gpu=memory.used,memory.total \
    --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d ' ' | tr ',' ' ')
  if [[ "$_used" =~ ^[0-9]+$ && "$_total" =~ ^[0-9]+$ ]]; then
    vram=$(( _used * 1048576 )); vtotal=$(( _total * 1048576 ))
  fi
fi
if [[ -z "$vram" ]]; then
  for f in /sys/class/drm/card*/device/mem_info_vram_used; do
    if [[ -r "$f" ]]; then vram=$(cat "$f"); break; fi
  done
  for f in /sys/class/drm/card*/device/mem_info_vram_total; do
    if [[ -r "$f" ]]; then vtotal=$(cat "$f"); break; fi
  done
fi

printf 'status=%s\n' "$st"
# Three states: ok (serving), draining (/health not ok but the sglang
# container still runs: graceful exit, orphan, or a load in progress), down
# (nothing resident). status= is kept for the two-value contract of any
# loaded widget predating this key.
state="down"
[[ "$st" == "ok" ]] && state="ok"
if [[ "$st" != "ok" && "$resident" == "true" ]]; then state="draining"; fi
printf 'state=%s\n' "$state"
printf 'resident=%s\n' "$resident"
printf 'service=%s\n' "$unit_state"
# How it died, for the panel's failure line. Empty unless the unit is failed:
# ExecMainStatus is the exit code, or the signal number when Result=signal.
# Only meaningful together, so they travel as one value (space-joined
# "<ExecMainStatus> <Result>", e.g. "137 exit-code").
unit_exit=""
if [[ "$unit_state" == "failed" ]]; then
  _res=$(systemctl --user show -p Result --value llama-server.service 2>/dev/null || true)
  _code=$(systemctl --user show -p ExecMainStatus --value llama-server.service 2>/dev/null || true)
  [[ -n "$_res" || -n "$_code" ]] && unit_exit="${_code:-?} ${_res:-?}"
fi
printf 'exit=%s\n' "$unit_exit"
# Smart mode: the cardmode reconciler's auto-switch flag. Missing state file
# = no reconciler here, so "off" is the honest display; .enabled==false is
# the widget's manual toggle position.
smart="off"
if [[ -f "$CFG/.cardmode.json" ]]; then
  smart=$(jq -r 'if .enabled == false then "off" else "on" end' "$CFG/.cardmode.json" 2>/dev/null || echo on)
fi
printf 'smart=%s\n' "$smart"
printf 'switching=%s\n' "$(jq -r 'if .switching == true then "true" else "false" end' "$CFG/.cardmode.json" 2>/dev/null || echo false)"
# GPU mode: which resident shape owns the Blackwell, derived the same way
# cardmode derives it -- model.json's NAME matched against modes.json's
# preset map. Empty = no mode preset is loaded (a hand-picked model) or no
# modes.json on this machine; the widget renders those as "manual".
mode=""
if [[ -f "$CFG/modes.json" && -f "$CFG/model.json" ]]; then
  mode=$(jq -r --slurpfile mj "$CFG/model.json" \
    '(.modes // {}) | to_entries[] | select(.value.preset == ($mj[0].name // "")) | .key' \
    "$CFG/modes.json" 2>/dev/null | head -1 || true)
fi
printf 'mode=%s\n' "$mode"
# The reconciler's own note: what cardmode did last / is doing (transition,
# block or abort reason). Cardmode's voice, verbatim EXCEPT that newlines and
# tabs are flattened: one multi-line value must never inject fake key=value
# lines into the widget's line-oriented stream.
printf 'note=%s\n' "$(jq -r '.note // empty' "$CFG/.cardmode.json" 2>/dev/null | tr '\n\t' '  ' || true)"
# What cardmode is WAITING ON, as a state: "waiting: drain 2 in flight before
# llm -> gen", "waiting: card handoff (71000/90000 needed)", "loading llm",
# "waiting: dwell 43s ...". Empty = nothing pending. Waits have no deadline --
# this key is how the panel shows one instead of it looking like a hang.
# (Same newline flattening as note= above.)
printf 'phase=%s\n' "$(jq -r '.phase // empty' "$CFG/.cardmode.json" 2>/dev/null | tr '\n\t' '  ' || true)"
# TTS: the tiny-voca user unit (CPU-only, :8880). Its own lifecycle, never a
# cardmode mode; it holds no card, so cardmode never bounces it. The old
# chatterbox.service shares the port; its Conflicts= makes the seat exclusive.
tts="off"
[[ "$(systemctl --user is-active tiny-voca.service 2>/dev/null || true)" == "active" ]] && tts="on"
printf 'tts=%s\n' "$tts"
# ComfyUI: the Blackwell CUDA user unit (:8189 behind the :8188 gate). Its
# own lifecycle like TTS -- cardmode never starts or stops it. Stopping it
# in gen mode means the gate passes but nginx has nothing to proxy to.
comfy="off"
[[ "$(systemctl --user is-active comfyui.service 2>/dev/null || true)" == "active" ]] && comfy="on"
printf 'comfy=%s\n' "$comfy"
printf 'activity=%s\n' "$activity"
printf 'req_active=%s\n' "$proc"
printf 'req_deferred=%s\n' "$defer"
# Slots: used / total, the concurrency the engine was booted for. Total comes
# from the runtime when it reports one (basalt /metrics live.slots.total, which
# is what the engine actually built); otherwise from the config it booted with
# (model.json parallel / n_parallel, or a sglang preset's max_running_requests
# -- that is how the sglang presets spell the knob, and serve-sglang.sh boots
# from .max_running_requests // 2). Used is the same count req_active carries,
# so the two can never disagree.
slots_total="${basalt_slots_total:-}"
if [[ -z "$slots_total" ]]; then
  slots_total=$(jq -r '.parallel // .max_running // .n_parallel // .max_running_requests // empty' "$CFG/model.json" 2>/dev/null || true)
fi
printf 'slots_used=%s\n' "$proc"
printf 'slots_total=%s\n' "$slots_total"
# Always emitted, empty when there is no completed run to report, so the widget
# has a single rule for "no value": absent means clear it.
printf 'tps_last=%s\n' "$last"
printf 'tps_enc=%s\n' "$(cat "$LASTENC" 2>/dev/null || true)"
printf 'ttft=%s\n' "$(cat "$LASTTTFT" 2>/dev/null || true)"
# Instantaneous rate, when the runtime reports one (basalt's live.tok_s).
# Runtimes whose counters only advance at completion leave this empty, and the
# bar face falls back to the phase word -- the display decides, the probe does
# not invent a number.
printf 'tps_now=%s\n' "${basalt_now:-}"
printf 'model=%s\n' "$model"
printf 'name=%s\n' "$name"
printf 'backend=%s\n' "$backend"
# Display name for the runtime, named ONCE here: the QML must not carry a
# second copy of the backend->label map (it drifted, and the panel header
# showed "llama.cpp" over a serving Basalt).
printf 'backend_label=%s\n' "$(probe_label "$backend" 2>/dev/null || echo "llama.cpp")"
printf 'vram=%s\n' "${vram:-0}"
printf 'vram_total=%s\n' "${vtotal:-0}"
printf 'power_w=%s\n' "${pwr:-}"
printf 'avg_w=%s\n' "$(cat "$AVGW" 2>/dev/null || true)"
printf 'tok_w=%s\n' "$(cat "$TOKW" 2>/dev/null || true)"
