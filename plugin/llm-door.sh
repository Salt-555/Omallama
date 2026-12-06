#!/usr/bin/env bash
# Enable/disable the :6969 rate-limit door.
#
# The omallama backends now publish/bind 127.0.0.1:6969 ONLY (serve-basalt /
# serve-sglang / serve-gufo use -p 127.0.0.1:..., every llama.cpp launcher
# binds --host 127.0.0.1), which frees the box's EXTERNAL addresses on :6969
# for nginx. When enabled, this door serves the SAME per-IP lane limits as
# :8191 — external clients keep their endpoint and gain the limits. Loopback
# :6969 remains the backends' own port: cardmode's gates, the widget and
# local Hermes talk to it directly and are never limited.
#
# enable    write the server block (listening on every global IPv4 address
#           the box has right now) into llm-door-6969.conf, nginx -t, HUP.
#           Refuses while a backend is still published wide (docker-proxy or
#           a 0.0.0.0 llama-server holds external :6969) — restart the
#           current backend first; it picks up the loopback publish, then run
#           enable again.
# disable   empty the include and HUP — external :6969 goes quiet (clients
#           get connection-refused until enabled again).
# status    report door state and the addresses it would use.
# render    (ExecStartPre, unattended) refresh the listen set from the live
#           interfaces. Grows the set, never shrinks it. An address that is
#           published but not up yet is waited for (LLM_DOOR_RENDER_WAIT_S,
#           default 30s) and then LEFT in the file, so nginx fails the bind
#           loudly and systemd retries, instead of the door quietly losing a
#           listener. Deliberately shrinking the set is an operator act: run
#           enable.
set -euo pipefail

# Overridable for tests only; the defaults are the real paths. The nginx we
# HUP is found through PIDFILE under PREFIX, so a test that points both at a
# temp dir cannot reach the running proxy.
CONF_DIR="${CARDMODE_CONF_DIR:-$HOME/.config/cardmode}"
DOOR="$CONF_DIR/llm-door-6969.conf"
NGINX_CONF="$CONF_DIR/nginx.conf"
PREFIX="${CARDMODE_STATE_DIR:-$HOME/.local/state/cardmode}"
PIDFILE="$PREFIX/run/nginx.pid"

# How long `render` waits for the box's addresses to appear. Both DHCP and
# tailscaled come up after the user manager starts on a cold boot. Bounded on
# purpose: render runs as ExecStartPre, and a hung unit is worse than a slow one.
RENDER_WAIT_S="${LLM_DOOR_RENDER_WAIT_S:-30}"

# How long a published-but-invisible address stays in the door before render
# accepts that it is really gone. A boot race is seconds; an address that has
# genuinely moved (the LAN lease changed) must not hold the whole proxy down
# forever. Measured on the wall clock in a state file, so systemd's restart
# storm is one wait rather than many. Note the cost while waiting: nginx aborts
# on ANY unbindable listen, so the whole door is down during a wait, not just
# the missing address. That is why this is a grace and not infinite.
MISSING_GRACE_S="${LLM_DOOR_MISSING_GRACE_S:-600}"
MISSING_STATE="$PREFIX/llm-door-missing"

# Sanitized: this script's contract is that it never fails the unit, and an
# absurd or non-numeric value from the environment would otherwise reach an
# arithmetic context and abort it.
[[ "$RENDER_WAIT_S" =~ ^[0-9]+$ ]] || RENDER_WAIT_S=30
[[ "$MISSING_GRACE_S" =~ ^[0-9]+$ ]] || MISSING_GRACE_S=600
if (( RENDER_WAIT_S > 600 )); then RENDER_WAIT_S=600; fi
if (( MISSING_GRACE_S > 86400 )); then MISSING_GRACE_S=86400; fi

EMPTY_NOTE="# EMPTY on purpose: the :6969 door is DISABLED. llm-door.sh enable writes the
# server block here (listening on the box's external addresses at :6969) and
# HUPs this nginx; disable empties the file again. Empty until then keeps the
# reload path valid while backends still publish 0.0.0.0:6969."

discover_ips() {
  # Real uplinks only: every global IPv4 address EXCEPT docker bridges
  # (172.16/12) — the bridges are reachability junk and any container on them
  # would otherwise get a door into the LLM.
  ip -4 -o addr show scope global 2>/dev/null \
    | awk '{split($4,a,"/"); if (a[1] !~ /^172\.(1[6-9]|2[0-9]|3[01])\./) print a[1]}' \
    | sort -u
}

bind_test() {
  # Exit 0 only if WE can bind this address at :6969 — i.e. no backend is
  # still published wide (docker-proxy holds 0.0.0.0:6969 as root, which no
  # ss -p as a user can see; a real bind attempt is the only honest check).
  python3 - "$1" <<'EOF'
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
try:
    s.bind((sys.argv[1], 6969))
except OSError:
    sys.exit(1)
finally:
    s.close()
EOF
}

hup() {
  if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    # errexit is suppressed inside a function called from `if hup; then`, so a
    # failing -t must be checked explicitly or we HUP a rejected door file and
    # enable's rollback branch never runs. Same gate llmlimits.sh uses.
    if ! /usr/sbin/nginx -t -p "$PREFIX" -c "$NGINX_CONF" >/dev/null; then
      return 1
    fi
    kill -HUP "$(cat "$PIDFILE")"
  else
    echo "cardmode nginx not running; door file written, takes effect on start" >&2
  fi
}

write_door() {
  local tmp="$DOOR.tmp.$$"
  {
    echo "# generated by llm-door.sh enable $(date +%F' '%T) — regenerate by running enable again."
    echo "# Primary: the per-client queueing gateway. Backup: the engine direct —"
    echo "# if the gateway dies the door degrades to unqueued rather than offline."
    echo "upstream llmgw {"
    echo "    server 127.0.0.1:6962 max_fails=2 fail_timeout=5s;"
    echo "    server 127.0.0.1:6969 backup;"
    echo "}"
    echo "server {"
    while read -r ip; do
      echo "    listen $ip:6969;"
    done <<< "$1"
    echo "    server_name _;"
    echo "    client_body_temp_path client_body;"
    echo "    access_log logs/llm-access.log;"
    echo "    # Prompts and base64 images are multi-MB; nginx's 1 MB default 413s them."
    echo "    client_max_body_size 0;"
    echo "    # Status reads bypass the gateway's lanes: dashboards must never"
    echo "    # queue behind generation."
    for p in "= /health" "= /v1/models" "= /models" "= /metrics" "= /props" "= /v1/props"; do
      echo "    location $p {"
      echo "        proxy_pass http://llmgw;"
      echo "        proxy_http_version 1.1;"
      echo "        # Basalt's DNS-rebinding check 403s hostname Hosts (e.g. 'llmgw'"
      echo "        # on the engine-direct fallback); pin a numeric Host everywhere."
      echo "        proxy_set_header Host \$host;"
      echo "    }"
    done
    echo "    location / {"
    echo "        # If gateway AND engine are both unreachable, the turn still gets"
    echo "        # a named wait instead of a bare 502."
    echo "        error_page 502 504 = @llm_unavailable;"
    echo "        proxy_pass http://llmgw;"
    echo "        proxy_http_version 1.1;"
    echo "        proxy_set_header Host \$host;"
    echo "        # Client identity for the queue: overwritten, never appended,"
    echo "        # so a client cannot forge another client's lanes."
    echo "        proxy_set_header X-Forwarded-For \$remote_addr;"
    echo "        proxy_read_timeout 86400s;"
    echo "        proxy_send_timeout 86400s;"
    echo "        proxy_buffering off;"
    echo "    }"
    echo "    location @llm_unavailable {"
    echo "        add_header Retry-After 30 always;"
    echo "        default_type text/plain;"
    echo "        return 503 \"model reloading — the turn will resume on retry\\n\";"
    echo "    }"
    echo "}"
  } > "$tmp"
  mv "$tmp" "$DOOR"
}

case "${1:-}" in
  # Best-effort re-render of the door at proxy start (cardmode-proxy
  # ExecStartPre). NEVER fails the unit: a missing/unreachable IP renders a
  # door without that address, a disabled door renders nothing — the proxy
  # must come up either way. This is what keeps a DHCP address change from
  # turning into a proxy outage: the listen lines are re-derived from the
  # live interfaces at every start, not frozen from the day enable ran.
  render)
    if ! grep -qE '^[[:space:]]*listen ' "$DOOR" 2>/dev/null; then
      exit 0  # door disabled; nothing to render
    fi
    # What the door is published on right now. Automatic render may GROW this
    # set or leave it alone. It must never amputate a listener: on 2026-12-05
    # this ran 3s before DHCP handed out the LAN address, shrank the set to the
    # Tailscale IP alone, and every LAN client was locked out for 10h with
    # nothing on our side logging a byte (no listener meant no request to log).
    published=$(grep -oE '^[[:space:]]*listen [0-9.]+' "$DOOR" 2>/dev/null \
                  | awk '{print $2}' | sort -u || true)
    ips=$(discover_ips 2>/dev/null || true)
    # Late interfaces are the normal case at boot, so wait for the published
    # set to come back rather than deciding off the first partial view.
    for (( _w = 0; _w < RENDER_WAIT_S; _w++ )); do
      if [[ -n "$ips" ]] \
         && [[ -z "$(comm -23 <(printf '%s\n' "$published") <(printf '%s\n' "$ips" | sort -u))" ]]; then
        break
      fi
      sleep 1
      ips=$(discover_ips 2>/dev/null || true)
    done
    [[ -n "$ips" ]] || { echo "llm-door render: no addresses found; leaving door file untouched" >&2; exit 0; }
    missing=$(comm -23 <(printf '%s\n' "$published") <(printf '%s\n' "$ips" | sort -u) || true)
    if [[ -n "$missing" ]]; then
      # Each missing address carries the time we FIRST failed to see it, so a
      # Restart=always storm (render every couple of seconds) is one wait on the
      # wall clock rather than a hundred. An address that reappears drops out of
      # this list, so its next absence starts a fresh grace.
      now=$(date +%s)
      prev=""
      if [[ -f "$MISSING_STATE" ]]; then
        prev=$(cat "$MISSING_STATE" 2>/dev/null || true)
      fi
      strikes=""
      waiting=""
      retiring=""
      for _ip in $missing; do
        _seen=$(printf '%s\n' "$prev" | awk -v ip="$_ip" '$1 == ip { print $2; exit }')
        [[ -n "$_seen" ]] || _seen=$now
        strikes+="$_ip $_seen"$'\n'
        if (( now - _seen >= MISSING_GRACE_S )); then
          retiring+=" $_ip"
        else
          waiting+=" $_ip"
        fi
      done
      mkdir -p "$(dirname "$MISSING_STATE")" 2>/dev/null || true
      printf '%s' "$strikes" > "$MISSING_STATE.tmp.$$" 2>/dev/null \
        && mv "$MISSING_STATE.tmp.$$" "$MISSING_STATE" 2>/dev/null || true
      if [[ -n "$waiting" ]]; then
        # Keeping the address means nginx emerg-fails ("Cannot assign requested
        # address") and Restart=always retries until the interface arrives: loud,
        # and it self-heals. Shrinking here is the silent, permanent failure that
        # cost the LAN 10h on 2026-12-05.
        echo "llm-door render: keeping listen set; still missing after ${RENDER_WAIT_S}s:$(echo $waiting) (retire past ${MISSING_GRACE_S}s absent)" >&2
        exit 0
      fi
      # Absent past the grace. Refusing forever would be its own outage: if the
      # address really has moved (a DHCP lease change), nginx could never bind
      # and BOTH doors would stay down. Retire it, loudly, and serve what the box
      # actually has.
      echo "llm-door render:$(echo $retiring) absent past ${MISSING_GRACE_S}s; retiring from the listen set" >&2
    elif [[ -s "$MISSING_STATE" ]]; then
      : > "$MISSING_STATE" 2>/dev/null || true  # everything visible again
    fi
    if [[ "$(printf '%s\n' "$published" | tr '\n' ' ')" \
          == "$(printf '%s\n' "$ips" | sort -u | tr '\n' ' ')" ]]; then
      exit 0  # unchanged; don't touch the file (no pointless HUP bait)
    fi
    write_door "$ips" 2>/dev/null || true
    echo "llm-door render: listen set now $(echo "$ips" | tr '\n' ' ')" >&2
    exit 0
    ;;
  enable)
    ips=$(discover_ips)
    [[ -n "$ips" ]] || { echo "no global IPv4 addresses found" >&2; exit 1; }
    # Idempotent: once enabled, THIS nginx holds the addresses, so a bind test
    # would refuse our own regenerate. If the listen set already matches, just
    # re-render and reload.
    if grep -qE '^[[:space:]]*listen ' "$DOOR" 2>/dev/null; then
      cp -a "$DOOR" "$DOOR.prev" 2>/dev/null || true
      write_door "$ips"
      if hup; then
        echo "door re-rendered on: $(echo "$ips" | tr '\n' ' ')"
      else
        [[ -f "$DOOR.prev" ]] && mv "$DOOR.prev" "$DOOR"
        echo "nginx -t rejected the door config; previous state kept" >&2
        exit 1
      fi
      exit 0
    fi
    for ip in $ips; do
      if ! bind_test "$ip"; then
        echo "refusing: $ip:6969 is held by something else — the current backend is still" >&2
        echo "published wide (docker-proxy) or a llama.cpp server binds 0.0.0.0." >&2
        echo "Restart the serving backend; the edited launchers now publish loopback-only." >&2
        echo "Then run enable again." >&2
        exit 1
      fi
    done
    cp -a "$DOOR" "$DOOR.prev" 2>/dev/null || true
    write_door "$ips"
    if hup; then
      echo "door enabled on: $ips"
    else
      # Restore the previous door, or empty it on a first enable — a broken
      # door file must never wait for the next proxy start.
      if [[ -f "$DOOR.prev" ]]; then mv "$DOOR.prev" "$DOOR"; else echo "$EMPTY_NOTE" > "$DOOR"; fi
      echo "nginx -t rejected the door config; previous state kept" >&2
      exit 1
    fi
    ;;
  disable)
    cp -a "$DOOR" "$DOOR.prev" 2>/dev/null || true
    printf '%s\n' "$EMPTY_NOTE" > "$DOOR.tmp.$$" && mv "$DOOR.tmp.$$" "$DOOR"
    if hup; then
      echo "door disabled — external :6969 no longer listens"
    else
      [[ -f "$DOOR.prev" ]] && mv "$DOOR.prev" "$DOOR"
      echo "nginx -t rejected the door config; previous state kept" >&2
      exit 1
    fi
    ;;
  status)
    if grep -qE '^[[:space:]]*listen ' "$DOOR" 2>/dev/null; then
      echo "enabled: $(grep -oE 'listen [^;]+' "$DOOR" | sed 's/listen //')"
    else
      echo "disabled (would use: $(discover_ips | tr '\n' ' '))"
    fi
    ;;
  *)
    echo "usage: llm-door.sh {enable|disable|status|render}" >&2
    exit 1
    ;;
esac
