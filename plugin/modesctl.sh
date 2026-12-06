#!/usr/bin/env bash
# Manage cardmode policy knobs in ~/.config/llama-server/modes.json.
# Backs the salt.llama-server omarchy widget's config panel (the gear icon).
#
# cardmode.service re-reads modes.json every loop (load_cfg in cardmode.py),
# so a written file takes effect on the next iteration -- no restart needed.
# The reconciler only ever WRITES its own state file (.cardmode.json); modes.json
# is the operator's policy file, so writing it here is safe.
#
# Commands:
#   modesctl.sh show                 -> print current modes.json verbatim
#   modesctl.sh save '<json>'        -> deep-merge <json> into modes.json
#   modesctl.sh set <key> <jsonval>  -> set one top-level key (json value)
#
# Every write is atomic and drops a timestamped backup next to the file.
set -euo pipefail

CFG_DIR="${LLAMA_CFG_DIR:-$HOME/.config/llama-server}"
MODES="$CFG_DIR/modes.json"
PRESETS="$CFG_DIR/presets.json"

ensure_config() {
  mkdir -p "$CFG_DIR"
  [[ -f "$MODES" ]] || echo '{}' > "$MODES"
}

backup() { cp -a "$MODES" "$MODES.bak.$(date +%Y%m%d%H%M%S)"; }

atomic_write() {
  # atomic_write <src-json-file>  (moves src onto MODES after backup)
  backup
  mv "$1" "$MODES"
}

case "${1:-}" in
  show)
    ensure_config
    cat "$MODES"
    ;;
  save)
    ensure_config
    blob="${2:-}"
    [[ -n "$blob" ]] || { echo "usage: modesctl.sh save '<json>'" >&2; exit 1; }
    # Validate the incoming blob before it touches disk.
    echo "$blob" | jq empty 2>/dev/null || { echo "invalid json" >&2; exit 1; }
    exec 9>"$MODES.lock" && flock -w 30 9 \
      || { echo "modesctl: another modes.json write in progress" >&2; exit 1; }
    tmp="$MODES.tmp.$$"
    # Deep merge: existing first, incoming overrides (modes.{llm,gen} nest through).
    jq -s '.[0] * .[1]' "$MODES" <(echo "$blob") > "$tmp"
    # A modes.<x>.preset that names no preset in presets.json would silently
    # degrade the mode to manual: preset_for_mode then falls back to the WRONG
    # runtime family and modelctl set exits 1. Validate only the preset names
    # THIS save introduces or changes — a reference that already dangled in
    # modes.json (preset deleted later) must not wedge unrelated knob saves;
    # it gets fixed by hand or by re-adding the preset. Unreadable/missing
    # presets.json means "cannot verify": warn, don't block.
    if ! jq -e . "$PRESETS" >/dev/null 2>&1; then
      if [[ -f "$PRESETS" ]]; then
        echo "modesctl: WARNING presets.json unreadable — preset names not validated" >&2
      else
        echo "modesctl: WARNING no presets.json — preset names not validated" >&2
      fi
    else
      old_refs=$(jq -r '(.modes // {}) | to_entries[] | .value | objects | .preset // empty' "$MODES" 2>/dev/null | sort -u || true)
      while IFS= read -r p; do
        [[ -n "$p" ]] || continue
        grep -Fxq -- "$p" <<<"$old_refs" && continue
        if ! jq -e --arg n "$p" '[ .[] | .name? // empty ] | any(. == $n)' "$PRESETS" >/dev/null 2>&1; then
          rm -f "$tmp"
          echo "no such preset: $p" >&2
          exit 1
        fi
      done < <(jq -r '(.modes // {}) | to_entries[] | .value | objects | .preset // empty' "$tmp" | sort -u)
    fi
    atomic_write "$tmp"
    echo "saved"
    ;;
  set)
    ensure_config
    key="${2:-}"; val="${3:-}"
    [[ -n "$key" ]] || { echo "usage: modesctl.sh set <key> <json-value>" >&2; exit 1; }
    echo "$val" | jq empty 2>/dev/null || { echo "invalid json value" >&2; exit 1; }
    tmp="$MODES.tmp.$$"
    jq --arg key "$key" --argjson v "$val" '.[$key] = $v' "$MODES" > "$tmp"
    atomic_write "$tmp"
    echo "set $key"
    ;;
  *)
    echo "usage: modesctl.sh {show|save '<json>'|set <key> <json-value>}" >&2
    exit 1
    ;;
esac
