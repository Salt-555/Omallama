#!/usr/bin/env bash
# Manage the llama.cpp server (port 6969) active model + presets.
# Backs the omarchy salt.llama-server widget. Reads/writes
#   ~/.config/llama-server/presets.json   (overrides for discovered models:
#                                          {name?, spec?, model} to rename or
#                                          pin a spec, {model, exclude: true}
#                                          to hide a file from the picker)
#   ~/.config/llama-server/model.json     (active {model, spec?, name?}; name
#                                          records the chosen preset's name)
#
# The model list is DISCOVERED from disk (~/.lmstudio/models) on every call, so
# the widget's dropdown always matches what is actually present:
#   modelctl.sh presets              -> name<TAB>path<TAB>spec (spec empty if none)
#   modelctl.sh current              -> print active model path
#   modelctl.sh resolve-spec <sel>   -> dflash|mtp|(empty) for a name or path
#   modelctl.sh set <name|path>      -> write active model + spec (+name) to model.json
#   modelctl.sh add <path> [name]    -> record a name/spec override for a path
#
# Discovery skips projector and draft files (mmproj-*, *-draft, mtp-*) and
# keeps only the first shard of a split model. This file is the ONLY place the
# spec rule AND the backend rule live; serve.sh consumes whatever spec/backend
# values land in model.json (it accepts legacy DFlash2/MTP spellings too).
#
# Backend (backend_for/resolve_backend): gufo-compliant artifacts (gufo-org's
# curated targets: unsloth Flash-Next UD-Q4_K_XL, unsloth 27B UD-*, antirez
# deepseek-v4) run on the Gufo runtime via ~/.config/llama-server/serve-gufo.sh;
# everything else runs a llama.cpp build. A preset may pin {"backend":"gufo"} or
# {"backend":"llama"} to override the path rule.
set -u

CFG_DIR="${LLAMA_CFG_DIR:-$HOME/.config/llama-server}"
PRESETS="$CFG_DIR/presets.json"
MODEL="$CFG_DIR/model.json"
# cardmode's authority file. modelctl only reads it (to find which mode names
# this model's preset) and writes it from `lanes --apply`, never from `set`.
MODES="$CFG_DIR/modes.json"
DISCOVER_ROOT="${LLAMA_MODELS_DIR:-$HOME/.lmstudio/models}"

ensure_config() {
  mkdir -p "$CFG_DIR"
  [[ -f "$PRESETS" ]] || echo '[]' > "$PRESETS"
  [[ -f "$MODEL" ]]   || echo '{}'  > "$MODEL"
}

spec_for() {
  # spec_for <model-path> -> dflash|mtp|(empty). Last-resort filename guess,
  # used only when the preset names no spec of its own.
  local p="${1,,}"
  case "$p" in
    *dflash2*)     echo "dflash" ;;
    *gsq-rco*)     echo "mtp" ;;
    *qwen3.8-27b*) echo "dflash" ;;
    *rocmfp4*)     echo "mtp" ;;
    *)             echo "" ;;
  esac
}

resolve_spec() {
  # resolve_spec <name|path> -> the preset's own spec wins; else filename guess.
  local sel="$1" spec=""
  spec=$(jq -r --arg n "$sel" \
    '.[] | select(.exclude != true and (.name == $n or .model == $n)) | (.spec // "")' "$PRESETS" 2>/dev/null \
    | head -1 | tr '[:upper:]' '[:lower:]')
  case "$spec" in
    dflash|*dflash2*) echo dflash; return ;;
    mtp)                      echo mtp;    return ;;
  esac
  spec_for "$sel"
}

# backend_for <model-path> -> gufo|llama|basalt. SGLang is never reached here:
# it is always chosen by an explicit preset "backend", since its target is a
# repo id rather than a path. Gufo runs gufo-org's curated
# artifacts on their own Strix Halo runtime; a .basalt pack runs the Basalt
# engine; every other quant/fork stays on a llama.cpp build. Keep this list in
# sync with gufo's docs/models table.
backend_for() {
  local p="${1,,}"
  case "$p" in
    *.basalt)                                      echo "basalt" ;;
    *unsloth/qwen3.8-flash-next-gguf/ud-q4_k_xl/*) echo "gufo" ;;
    *unsloth/qwen3.8-27b-gguf/ud-*)                echo "gufo" ;;
    */antirez/deepseek-v4-gguf/*)                  echo "gufo" ;;
    *)                                             echo "llama" ;;
  esac
}

# resolve_backend <name|path> [<resolved-path>] -> gufo|llama|sglang|basalt.
# The preset's explicit "backend" wins; else the path rule from backend_for.
resolve_backend() {
  local sel="${1:-}" path="${2:-${1:-}}" ov=""
  ov=$(jq -r --arg n "$sel" --arg p "$path" \
    '.[] | select(.exclude != true and (.name == $n or .model == $n or .model == $p)) | (.backend // "")' \
    "$PRESETS" 2>/dev/null | head -1 | tr '[:upper:]' '[:lower:]')
  case "$ov" in
    gufo|llama|sglang|basalt) echo "$ov"; return ;;
  esac
  backend_for "$path"
}

# is_excluded <path> -> 0 when presets.json marks the path exclude:true
is_excluded() {
  jq -e --arg p "$1" 'any(.[]; .exclude == true and .model == $p)' "$PRESETS" >/dev/null 2>&1
}

# discover_models -> name<TAB>path<TAB>spec per servable model on disk
# (.basalt packs are discovered too: a Basalt preset must be selectable from
# the widget, and backend_for routes a bare pack to the Basalt engine by
# extension, never to a llama.cpp build).
discover_models() {
  find "$DISCOVER_ROOT" -type f \( -name '*.gguf' -o -name '*.basalt' \) 2>/dev/null | sort | while read -r f; do
    base="${f##*/}"
    case "$base" in
      mmproj-*|*-draft.gguf|mtp-*) continue ;;
      *-00001-of-*) : ;;          # first shard of a split model: keep
      *-of-*.gguf) continue ;;    # later shards: llama.cpp finds them
    esac
    is_excluded "$f" && continue
    name="${base%.gguf}"
    name="${name%.basalt}"
    name=$(printf '%s' "$name" | sed -E 's/-00001-of-[0-9]+$//')
    # One row per preset that names this file, not one row per file: two
    # presets can share one GGUF with different shapes (the 27B serves a 2-slot
    # gen shape and an 8-slot llm shape from the same file), and keeping only
    # the first label made the second unselectable from the widget. Safe
    # because the dropdown's selector is parts[0] -- the preset NAME -- so
    # duplicated paths never collide, and model.json records .name for the
    # round-trip. A file no preset claims still gets a bare-filename row.
    claims=$(jq -r --arg p "$f" \
      '.[] | select(.model == $p and (.exclude != true))
       | [(.name // ""), (.spec // "")] | @tsv' "$PRESETS" 2>/dev/null)
    if [[ -n "$claims" ]]; then
      _bare=0
      while IFS=$'\t' read -r oname ospec; do
        if [[ -z "$oname$ospec" ]]; then
          # A claim that provides neither a name nor a spec carries no label
          # of its own, but the file is still servable -- emit the bare
          # filename row ONCE (same shape as the unclaimed branch) instead
          # of dropping the file from the picker entirely.
          [[ "$_bare" == 1 ]] && continue
          _bare=1
          printf '%s\t%s\t%s\n' "$name" "$f" "$(spec_for "$f")"
          continue
        fi
        printf '%s\t%s\t%s\n' "${oname:-$name}" "$f" "${ospec:-$(spec_for "$f")}"
      done <<< "$claims"
    else
      printf '%s\t%s\t%s\n' "$name" "$f" "$(spec_for "$f")"
    fi
  done
  # Presets whose target is not a file here never match the find above, so
  # they would be invisible in the widget's dropdown -- which is the case
  # for the SGLang preset (its "model" is a HuggingFace repo id the
  # container pulls itself) just as much as for a named llama preset
  # pointing outside the root. Emit ALL non-excluded presets from the
  # preset list, pinned-backend or not; the under-root skip below is the
  # only gate that decides "the find already covered this target".
  jq -r '.[] | select(.exclude != true)
         | [ (.name // ""), .model, (.spec // "") ] | @tsv' "$PRESETS" 2>/dev/null \
  | while IFS=$'\t' read -r l m sp; do
      [[ -n "$l" && -n "$m" ]] || continue
      # A real file UNDER THE DISCOVERY ROOT was already emitted by the find
      # above. Anything else is reachable only from its preset: SGLang's repo
      # id, and a .gguf/.basalt target outside the root (ours lives in
      # ~/egpu-nvidia-setup/basalt/models, which the find never walks).
      [[ -f "$m" && "$m" == "$DISCOVER_ROOT"/* ]] && continue
      printf '%s\t%s\t%s\n' "$l" "$m" "${sp:-}"
    done
}

case "${1:-}" in
  presets)
    ensure_config
    discover_models
    ;;
  current)
    ensure_config
    m=$(jq -r '.model // empty' "$MODEL" 2>/dev/null || true)
    b=$(jq -r '.backend // empty' "$MODEL" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)
    if [[ -z "$m" || ( "$b" != "sglang" && ! -f "$m" ) ]]; then
      # fall back to the first discovered model on disk
      m=$(discover_models | head -1 | cut -f2)
    fi
    echo "$m"
    ;;
  set)
    ensure_config
    sel="${2:-}"
    [[ -n "$sel" ]] || { echo "usage: modelctl.sh set <name|path> [--lanes N]" >&2; exit 1; }
    override_lanes=""
    shift 2
    while (( $# > 0 )); do
      case "$1" in
        --lanes)
          shift
          override_lanes="${1:-}"
          [[ "$override_lanes" =~ ^[1-9][0-9]*$ ]] \
            || { echo "set: --lanes needs a positive integer (got '${override_lanes:-<none>}')" >&2; exit 1; }
          ;;
        *) echo "set: unknown argument '$1'" >&2; exit 1 ;;
      esac
      shift
    done
    # Serialize the whole read-modify-write of model.json: cardmode AND the
    # widget both call `set`, and two concurrent sets interleaving through
    # this block write over each other.
    exec 8>"$MODEL.lock" && flock -w 30 8 \
      || { echo "modelctl: another set in progress" >&2; exit 1; }
    # An excluded preset is invisible in the picker (discover_models) and in
    # resolve_backend; it must not be selectable through this verb either.
    if jq -e --arg n "$sel" 'any(.[]; .name == $n and .exclude == true)' "$PRESETS" >/dev/null 2>&1; then
      echo "model excluded: $sel" >&2; exit 1
    fi
    # The preset's declared backend decides whether the target must exist as a
    # file here. The SGLang preset's "model" is a HuggingFace repo id that the
    # container pulls for itself, so BOTH the file test and the on-disk
    # discovery fallback are skipped for it -- checking after the fact is too
    # late, because the discovery fallback has already overwritten the id with
    # an empty hit. Every GGUF backend keeps the strict path check.
    sel_backend=$(jq -r --arg n "$sel" '.[] | select(.exclude != true and .name == $n) | (.backend // "")' "$PRESETS" 2>/dev/null | head -1)
    resolved=""
    if [[ -f "$sel" ]]; then
      resolved="$sel"
    else
      # override name first, then a generated discovery name
      resolved=$(jq -r --arg n "$sel" '.[] | select(.exclude != true and .name == $n) | .model' "$PRESETS" 2>/dev/null | head -1)
      if [[ "$sel_backend" != "sglang" ]]; then
        [[ -n "$resolved" && -f "$resolved" ]] || \
          resolved=$(discover_models | awk -F'\t' -v n="$sel" '$1 == n {print $2; exit}')
      fi
    fi
    if [[ "$sel_backend" == "sglang" ]]; then
      [[ -n "$resolved" ]] || { echo "sglang preset has no model id: $sel" >&2; exit 1; }
    elif [[ -z "$resolved" || ! -f "$resolved" ]]; then
      echo "model not found: $sel" >&2; exit 1
    fi
    # The selection (preset name when given) carries the intent; the path alone
    # cannot tell a dflash preset from an mtp one of the same model.
    spec=$(resolve_spec "$sel")
    backend=$(resolve_backend "$sel" "$resolved")
    # Record the preset name too so the UI can round-trip the selection even
    # when two presets share one path with different specs.
    name=$(jq -r --arg n "$sel" '.[] | select(.exclude != true and .name == $n) | .name' "$PRESETS" 2>/dev/null | head -1)
    # Preset tuning keys (SGLang: context_length, max_total_tokens,
    # max_running_requests, max_mamba_cache_size, mem_fraction_static,
    # kv_cache_dtype, speculative, rope_parameters; llama.cpp: n_parallel,
    # kv_unified_per_slot) must survive into model.json: the launchers read
    # them from THERE, not from presets. A preset without them keeps the
    # launcher's own defaults. cardmode.ready_for compares the running
    # server's /props total_slots against the preset's n_parallel, so these
    # two keys have to propagate like the SGLang ones do.
    # Every preset key rides along EXCEPT the control keys (name, model,
    # backend, exclude) and the llama.cpp drafter kind, which resolve_spec
    # derives. This used to be a whitelist of 19 names, and a knob nobody
    # remembered to add was dropped SILENTLY: the launcher reads model.json,
    # so the only symptom was a flag that never took effect.
    # Key the merge on name OR resolved path: `modelctl.sh set <path>`
    # matches no preset by name, and a name-only merge silently dropped every
    # tuning key for path selections -- exactly the flag-never-took-effect
    # bug this generic merge replaced the old whitelist to kill.
    # ONE atomic write: compute the preset object, build the complete
    # document, land it in one tmp+mv. The old two-pass write (base file,
    # then preset merge) exposed a model.json stripped of every tuning key
    # to every consumer (serve.sh, cardmode.ready_for, the widget) for the
    # whole window between the passes, and the shared fixed tmp name let
    # concurrent sets race on the same scratch file.
    preset_obj=$(jq -c --arg n "$sel" --arg mpath "$resolved" \
      '(map(select(.exclude != true and .name == $n)) + map(select(.exclude != true and .name != $n and .model == $mpath)))[0] // {}' "$PRESETS" 2>/dev/null) \
      || preset_obj='{}'
    [[ -n "$preset_obj" ]] || preset_obj='{}'
    if [[ -n "$override_lanes" ]]; then
      lane_key=$(jq -r '
        if (.max_running != null and .max_running != "") then "max_running"
        elif (.parallel  != null and .parallel  != "") then "parallel"
        elif (.n_parallel != null and .n_parallel != "") then "n_parallel"
        else "" end' <<<"$preset_obj")
      if [[ -z "$lane_key" ]]; then
        echo "set: preset '$sel' declares no lane key (max_running / parallel / n_parallel); refusing --lanes $override_lanes" >&2
        exit 1
      fi
      preset_obj=$(jq -c --arg k "$lane_key" --argjson v "$override_lanes" '.[$k] = $v' <<<"$preset_obj")
    fi
    jq -n --arg m "$resolved" --arg s "$spec" --arg n "$name" --arg b "$backend" \
      --argjson p "$preset_obj" '
      ({model: $m, spec: $s, backend: $b}
       + (if $n != "" then {name: $n} else {} end)) as $model
      | reduce ($p | keys_unsorted[]) as $k
          ($model;
           if ($k == "name" or $k == "model" or $k == "backend"
               or $k == "exclude" or $k == "spec")
           then . else .[$k] = $p[$k] end)
    ' > "$MODEL.tmp.$$" && mv "$MODEL.tmp.$$" "$MODEL"
    echo "$resolved"
    ;;
  resolve-backend)
    ensure_config
    resolve_backend "${2:-}" "${3:-${2:-}}"
    ;;
  resolve-spec)
    ensure_config
    resolve_spec "${2:-}"
    ;;
  add)
    ensure_config
    path="${2:-}"
    name="${3:-}"
    [[ -f "$path" ]] || { echo "model file not found: $path" >&2; exit 1; }
    [[ -n "$name" ]] || name="$(basename "$path" .gguf)"
    spec=$(spec_for "$path")
    # dedupe by model path
    if jq -e --arg p "$path" 'any(.[]; .model == $p)' "$PRESETS" >/dev/null 2>&1; then
      jq --arg n "$name" --arg p "$path" --arg s "$spec" \
        'map(if .model == $p then .name = $n | .spec = $s else . end)' "$PRESETS" > "$PRESETS.tmp.$$" && mv "$PRESETS.tmp.$$" "$PRESETS"
    else
      jq --arg n "$name" --arg p "$path" --arg s "$spec" \
        '. + [{name: $n, model: $p, spec: $s}]' "$PRESETS" > "$PRESETS.tmp.$$" && mv "$PRESETS.tmp.$$" "$PRESETS"
    fi
    echo "added: $name -> $path (spec: ${spec:-none})"
    ;;
  shapes)
    # Lane shapes this model can be booted in: every preset that points at the
    # same model FILE, with the lane count each one declares. Two presets may
    # share one file and differ only in the lane count -- that is already how the
    # 27B serves a 2-slot gen shape and an 8-slot llm shape -- and this is the
    # list the panel's lane selector is drawn from. A lane count with no preset
    # is a shape nobody has paid for yet, so it is not offered as if it were.
    # Output: <lanes>\t<preset name>\t<current?>   sorted by lane count
    ensure_config
    sel="${2:-}"
    if [[ -z "$sel" ]]; then
      sel=$(jq -r '.model // .name // empty' "$MODEL" 2>/dev/null)
    fi
    [[ -n "$sel" ]] || { echo "usage: modelctl.sh shapes [name|path]" >&2; exit 1; }
    mpath="$sel"
    if [[ ! -f "$mpath" ]]; then
      mpath=$(jq -r --arg n "$sel" \
        '.[] | select(.exclude != true and .name == $n) | .model' "$PRESETS" 2>/dev/null | head -1)
    fi
    [[ -n "$mpath" ]] || { echo "shapes: no preset or file for '$sel'" >&2; exit 1; }
    active=$(jq -r '.name // empty' "$MODEL" 2>/dev/null)
    # The lane key is NOT universal: basalt <=0.5.5 takes `parallel`, and basalt
    # >=0.6.x KV-pool models (qwen4exp) take `max-running` and REFUSE `parallel`
    # (serve-basalt.sh:81-83, quoting serve/config.py). A preset that declares no
    # lane key at all reports lanes as "?", not as 1: "1" is a guess, and the
    # panel would render a guess as a measurement of the running shape.
    jq -r --arg m "$mpath" --arg a "$active" '
      def lanes_of: (.max_running // .parallel // .n_parallel);
      map(select(.exclude != true and .model == $m))
      | map({name: .name, lanes: (lanes_of | tostring)})
      | map(if .lanes == "null" then .lanes = "?" else . end)
      | sort_by(if .lanes == "?" then -1 else (.lanes | tonumber) end)[]
      | [ .lanes, .name, (if .name == $a then "current" else "" end) ]
      | @tsv' "$PRESETS"
    ;;
  mode-lanes)
    # What the cog menu draws: one row per cardmode mode, and for each the lane
    # count its preset actually declares plus WHICH key declares it. A mode whose
    # preset declares nothing is a real hole, not a zero: cardmode's readiness
    # check (cardmode.py:281-283) only looks at n_parallel then parallel, so a
    # KV-pool preset on `max_running` is invisible to it and that mode's shape is
    # never verified. key=none is how that reaches the screen.
    # Output: mode<TAB>lanes<TAB>key<TAB>preset<TAB>resident
    ensure_config
    active=$(jq -r '.name // empty' "$MODEL" 2>/dev/null)
    active_path=$(jq -r '.model // empty' "$MODEL" 2>/dev/null)
    for m in $(jq -r '(.modes // {}) | keys[]' "$MODES" 2>/dev/null); do
      preset=$(jq -r --arg m "$m" '.modes[$m].preset // empty' "$MODES" 2>/dev/null)
      mode_lanes=$(jq -r --arg m "$m" '.modes[$m].lanes // empty' "$MODES" 2>/dev/null)
      if [[ -z "$preset" ]]; then
        printf '%s\t\t%s\t\t\n' "$m" "no-preset"
        continue
      fi
      row=$(jq -r --arg n "$preset" '
        (map(select(.name == $n)) | .[0]) as $p
        | if   $p == null              then ["", "missing-preset"]
          elif $p.max_running != null  then [($p.max_running|tostring), "max_running"]
          elif $p.parallel    != null  then [($p.parallel |tostring), "parallel"]
          elif $p.n_parallel  != null  then [($p.n_parallel|tostring), "n_parallel"]
          else ["", "none"] end
        | @tsv' "$PRESETS" 2>/dev/null)
      lanes=${row%%$'\t'*}
      key=${row##*$'\t'}
      # modes.<m>.lanes overrides the preset's default lane count without
      # cloning a duplicate preset into presets.json.
      if [[ -n "$mode_lanes" && "$key" != "none" && "$key" != "missing-preset" ]]; then
        lanes="$mode_lanes"
      fi
      resident=""
      pmodel=$(jq -r --arg n "$preset" '(map(select(.name == $n)) | .[0].model) // empty' \
                 "$PRESETS" 2>/dev/null)
      if [[ "$preset" == "$active" || ( -n "$pmodel" && "$pmodel" == "$active_path" ) ]]; then
        resident="resident"
      fi
      printf '%s\t%s\t%s\t%s\t%s\n' "$m" "$lanes" "$key" "$preset" "$resident"
    done
    ;;
  lanes)
    # Prepare (and with --apply, make) the shape where this model runs N
    # FULL-CONTEXT lanes. Context is never a knob: every lane is a full context
    # lane, so the only thing that changes is the lane count, and the new preset
    # is derived from the current one so ctx, backend, quant and every other
    # tuning key ride along instead of being retyped.
    #
    # Default is a DRY RUN, and that split is the whole safety design. Inserting
    # a preset is inert. Repointing modes.json is NOT: cardmode treats
    # .modes.<mode>.preset as what it should reconcile toward, so writing it can
    # make the engine restart on the next poll by itself. Nothing is written
    # until the caller passes --apply, and the widget only passes it when a human
    # presses the switch. This verb never touches the engine or a unit either --
    # restarting llama-server.service stays the widget's job, and Salt's hands.
    ensure_config
    n="${2:-}"
    [[ "$n" =~ ^[1-9][0-9]*$ ]] \
      || { echo "lanes: need a positive integer lane count (got '${n:-<none>}')" >&2; exit 1; }
    apply=0
    no_select=0
    want_preset=""; want_mode=""
    args=("$@"); i=2
    while (( i < ${#args[@]} )); do
      case "${args[$i]}" in
        --apply) apply=1 ;;
        --no-select) no_select=1 ;;
        --preset) i=$((i+1)); want_preset="${args[$i]:-}" ;;
        --mode) i=$((i+1)); want_mode="${args[$i]:-}" ;;
        *) echo "lanes: unknown argument '${args[$i]}'" >&2; exit 1 ;;
      esac
      i=$((i+1))
    done
    active_name=$(jq -r '.name // empty' "$MODEL" 2>/dev/null)
    active_path=$(jq -r '.model // empty' "$MODEL" 2>/dev/null)
    if [[ -n "$want_preset" ]]; then
      # The cog menu's path: retarget a MODE's preset, which is very often not the
      # model that is loaded. Deriving and repointing is fine; SELECTING it would
      # boot that model now, so a non-resident target never reaches `set` below.
      preset=$(jq -c --arg n "$want_preset" \
        'map(select(.exclude != true)) | (map(select(.name == $n)) | .[0]) // empty' \
        "$PRESETS" 2>/dev/null)
      if [[ -z "$preset" || "$preset" == "null" ]]; then
        echo "lanes: no preset named '$want_preset'" >&2
        exit 1
      fi
      base="$want_preset"
      mpath=$(jq -r '.model // empty' <<<"$preset")
    else
      base="$active_name"
      mpath="$active_path"
      [[ -n "$base" || -n "$mpath" ]] \
        || { echo "lanes: model.json names no model, so there is no shape to derive one from" >&2; exit 1; }
      preset=$(jq -c --arg n "$base" --arg m "$mpath" '
        map(select(.exclude != true))
        | (map(select(.name == $n)) + map(select(.name != $n and .model == $m)))[0] // empty
        ' "$PRESETS" 2>/dev/null)
    fi
    if [[ -z "$preset" || "$preset" == "null" ]]; then
      # Deriving a shape from a bare path would boot the model with the
      # launcher's defaults and call the result a lane count.
      echo "lanes: no preset found for '${base:-$mpath}'; add one first" >&2
      exit 1
    fi
    # Is the base preset what the engine is actually running? Same name, or a
    # preset over the same file (a model picked by path). Everything that would
    # restart the engine is gated on this.
    resident=0
    preset_path=$(jq -r '.model // empty' <<<"$preset")
    if [[ "$base" == "$active_name" \
        || ( -n "$preset_path" && "$preset_path" == "$active_path" ) ]]; then
      resident=1
    fi
    # Which key this runtime reads for "lanes", and therefore which key we may
    # write. There is no universal name, and the wrong one is not cosmetic:
    # basalt <=0.5.5 takes `parallel`; basalt >=0.6.x KV-pool models (qwen4exp)
    # take `max_running` and serve/config.py REFUSES `parallel` outright, so
    # writing the wrong key into that preset stops the engine from starting at
    # all. The rule is therefore to MIRROR the key the base preset already
    # declares and refuse when it declares none — inventing a key for a model we
    # have not read the launcher for is exactly the guess that bricks a boot.
    lane_key=$(jq -r '
      if (.max_running != null and .max_running != "") then "max_running"
      elif (.parallel  != null and .parallel  != "") then "parallel"
      elif (.n_parallel != null and .n_parallel != "") then "n_parallel"
      else "" end' <<<"$preset")
    if [[ -z "$lane_key" ]]; then
      echo "lanes: preset '${base:-$mpath}' declares no lane key (max_running / parallel / n_parallel)," >&2
      echo "       so there is nothing to mirror and no way to know which generation it boots." >&2
      echo "       Declare the lane count on the preset first; refusing to guess the key." >&2
      exit 1
    fi
    base_lanes=$(jq -r --arg k "$lane_key" '.[$k] // empty' <<<"$preset")
    # Strip any legacy " (N lanes)" suffix if an older preset name is still in
    # use; lanes is now a property on modes.json / model.json, never a cloned
    # preset in presets.json, so the model dropdown never grows duplicates.
    stem=$(sed -E 's/ \([0-9]+ lanes\)$//' <<<"$base")
    # Prefer the clean base preset if it exists in presets.json; otherwise keep $base.
    tname="$base"
    if [[ "$stem" != "$base" ]] && jq -e --arg n "$stem" 'any(.[]; .exclude != true and .name == $n)' "$PRESETS" >/dev/null 2>&1; then
      tname="$stem"
    fi
    # A preset NAME that asserts a lane count ("..., 4 lanes, 262K pool") is prose,
    # not config, and it can disagree with the key. Check against $stem so an
    # existing trailing " (5 lanes)" suffix does not mask the prose inside $stem.
    name_lanes=$(sed -nE 's/.*[^0-9]([0-9]+) lane.*/\1/p' <<<"$stem")
    mention_note=""
    if [[ -n "$name_lanes" && "$name_lanes" != "$n" ]]; then
      mention_note="preset name says $name_lanes lanes; $lane_key will be set to $n"
    fi
    mode="$want_mode"
    if [[ -z "$mode" ]]; then
      mode=$(jq -r --arg n "$base" --arg t "$tname" --arg s "$stem" '
        (.modes // {}) | to_entries[]
        | select(((.value.preset // "") == $n) or ((.value.preset // "") == $t) or ((.value.preset // "") == $s))
        | .key' "$MODES" 2>/dev/null | head -1)
    fi
    resident_bool=$([[ $resident -eq 1 ]] && echo true || echo false)
    if [[ $apply -eq 0 ]]; then
      jq -n --arg model "$mpath" --arg base "$base" --arg t "$tname" \
        --argjson n "$n" --arg have "${base_lanes:-unknown}" --arg key "$lane_key" \
        --arg mode "${mode:-}" --arg mention "$mention_note" \
        --argjson res "$resident_bool" '
        {dry_run: true, apply: false, model: $model, base_preset: $base,
         target_preset: $t, lanes: $n, lane_key: $key,
         current_lanes: $have, preset_exists: true,
         resident: $res,
         mode: (if $mode == "" then null else $mode end), wrote: [],
         name_warning: (if $mention == "" then null else $mention end),
         note: (if $mode == "" then
                  "no mode in modes.json names this preset (manual selection); the shape would not survive a cardmode handoff"
                elif ($res | not) then
                  "this model is not loaded, so nothing restarts now: cardmode boots the new shape at its next handoff"
                else
                  "setting modes." + $mode + ".lanes=" + ($n|tostring) + " may make cardmode restart the engine by itself"
                end)}'
      echo "dry run: nothing was written. Re-run with --apply to make it so." >&2
      exit 0
    fi
    stamp=$(date +%Y%m%d%H%M%S)
    written=()
    # Select the clean preset with --lanes $n in model.json (never cloning into
    # presets.json). Only for the resident model, and never with --no-select.
    did_select=0
    if [[ $resident -eq 1 && $no_select -eq 0 ]]; then
      "$0" set "$tname" --lanes "$n" >/dev/null \
        || { echo "lanes: selecting '$tname' with $n lanes failed" >&2; exit 1; }
      written+=("$MODEL")
      did_select=1
    fi
    if [[ -n "$mode" ]]; then
      exec 9>"$MODES.lock" && flock -w 30 9 \
        || { echo "lanes: another modes.json write in progress" >&2; exit 1; }
      cp -p "$MODES" "$MODES.bak.lanes-$stamp"
      jq --arg mo "$mode" --arg t "$tname" --argjson n "$n" \
        '.modes[$mo].preset = $t | .modes[$mo].lanes = $n' \
        "$MODES" > "$MODES.tmp.$$" && mv "$MODES.tmp.$$" "$MODES"
      exec 9>&-
      written+=("$MODES")
    fi
    selected_bool=$([[ $did_select -eq 1 ]] && echo true || echo false)
    jq -n --arg t "$tname" --argjson n "$n" --arg mode "${mode:-}" \
      --arg model "$mpath" --arg key "$lane_key" --arg mention "$mention_note" \
      --argjson res "$resident_bool" \
      --argjson sel "$selected_bool" \
      --argjson w "$(if ((${#written[@]})); then printf '%s\n' "${written[@]}" | jq -R . | jq -s .; else echo "[]"; fi)" '
      {dry_run: false, apply: true, model: $model, target_preset: $t, lanes: $n,
       lane_key: $key, mode: (if $mode == "" then null else $mode end),
       preset_existed: true, inserted: false,
       name_warning: (if $mention == "" then null else $mention end),
       resident: $res, selected: $sel,
       wrote: $w, restart_required: $sel,
       note: (if $mode == "" then
                "no mode names this preset, so nothing was repointed: cardmode will revert this shape at its next handoff"
              elif ($sel | not) then
                "files only: cardmode boots the new shape at its next handoff"
              else
                "the engine still runs the old shape until llama-server.service is restarted"
              end)}'
    ;;
  *)
    echo "usage: modelctl.sh {presets|current|set <name|path>|add <path> [name]|shapes [name|path]|lanes <N> [--apply]|resolve-backend <name|path> [path]}" >&2
    exit 1
    ;;
esac
