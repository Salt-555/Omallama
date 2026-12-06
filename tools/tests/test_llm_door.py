# Regression tests for `llm-door.sh render` (plugin/llm-door.sh).
#
# Why this file exists: on 2026-12-05 the box rebooted after a system update at
# 22:18:39. systemd started cardmode-proxy, whose ExecStartPre ran `render` at
# 22:19:25; NetworkManager's DHCP lease landed at 22:19:28. Three seconds too
# early, render decided the LAN address was gone and rewrote the door to listen
# on the Tailscale IP alone. Nothing re-renders until the next unit start, so
# 192.168.1.11:6969 had no listener for 10h38m. Every LAN client (DoomSlayer,
# Katherines-iMac, hermes-pi_TMO) was refused at the TCP level, which means not
# one line of them reached the door's access log — the outage was invisible
# from our side.
#
# The rule under test: automatic render may GROW the listen set or leave it
# alone, never shrink it. Shrinking is an operator act (`enable`).
#
# These drive the real script. CARDMODE_CONF_DIR / CARDMODE_STATE_DIR point the
# door file and the nginx pidfile path at tmp, and a stub `ip` on PATH decides
# what the box appears to have. hup() then finds no pidfile under the sandbox
# PREFIX and refuses to signal anything, so the running proxy is untouchable
# from here.
import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "plugin" / "llm-door.sh"
DOOR_NAME = "llm-door-6969.conf"

TS = "100.102.255.84"     # Tailscale, the address that survived the boot race
LAN = "192.168.1.11"      # the LAN address render took away
NEW = "100.89.76.5"       # an address appearing later (grow path)

EMPTY_SET = "NONE"  # the stub's marker for "box has no global IPv4 yet"


def door_text(*ips):
    """A door file in write_door's shape; render only reads the listen lines."""
    lines = ["upstream llmgw {", "    server 127.0.0.1:6962 max_fails=2 fail_timeout=5s;",
             "    server 127.0.0.1:6969 backup;", "}", "server {"]
    lines += ["    listen %s:6969;" % ip for ip in ips]
    lines += ["    server_name _;", "    location / { proxy_pass http://llmgw; }", "}"]
    return "\n".join(lines) + "\n"


@pytest.fixture
def sandbox(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    state = tmp_path / "state"
    (state / "run").mkdir(parents=True)
    # Cheap tripwire: if these ever point at the real tree, stop before damage.
    assert str(tmp_path) in str(conf) and str(tmp_path) in str(state)
    return tmp_path, conf, state


IP_STUB = """#!/usr/bin/env bash
# prints the address set for this invocation number; field 4 of
# `ip -4 -o addr show scope global` is ADDR/LEN, all discover_ips reads.
n=$(cat "{counter}" 2>/dev/null || echo 0)
echo $((n+1)) > "{counter}"
line=$(sed -n "$((n+1))p" "{sets}")
if [ -z "$line" ]; then line=$(tail -n 1 "{sets}"); fi
if [ "$line" = "{empty}" ]; then exit 0; fi
IFS="," read -ra a <<< "$line"
i=2
for addr in "${{a[@]}}"; do
  printf "%d: enp191s0    inet %s/24 brd 0.0.0.0 scope global enp191s0       valid_lft forever preferred_lft forever\\n" "$i" "$addr"
  i=$((i+1))
done
exit 0
"""


def _install_ip_stub(bin_dir, address_sets):
    """Put an `ip` stub on PATH that replays one address set per invocation.

    Each entry is a list of addresses; [] means the box has none yet. Once the
    list runs out the last entry repeats, because an interface that has come up
    stays up.
    """
    bin_dir.mkdir(exist_ok=True)
    counter = bin_dir / "callno"
    if counter.exists():
        counter.unlink()   # each install replays from line 1
    sets = bin_dir / "sets"
    sets.write_text(
        "\n".join(EMPTY_SET if not s else ",".join(s) for s in address_sets) + "\n"
    )
    stub = bin_dir / "ip"
    stub.write_text(IP_STUB.format(
        counter=counter, sets=sets, empty=EMPTY_SET,
    ))
    stub.chmod(0o755)
    return bin_dir


def _run(sandbox, subcommand, address_sets, wait_s=1, grace_s=None,
         timeout=120):
    tmp_path, conf, state = sandbox
    bin_dir = _install_ip_stub(tmp_path / "bin", address_sets)
    env = dict(
        os.environ,
        PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
        CARDMODE_CONF_DIR=str(conf),
        CARDMODE_STATE_DIR=str(state),
        LLM_DOOR_RENDER_WAIT_S=str(wait_s),
    )
    if grace_s is not None:
        env["LLM_DOOR_MISSING_GRACE_S"] = str(grace_s)
    started = time.monotonic()
    proc = subprocess.run(
        [str(SCRIPT), subcommand], env=env, capture_output=True, text=True,
        timeout=timeout,
    )
    return proc, (conf / DOOR_NAME), time.monotonic() - started


# --- the outage -------------------------------------------------------------

def test_the_ip_stub_reports_what_we_configure(sandbox):
    """Every other test in this file trusts this harness. A stub that silently
    emits nothing makes the refusal tests fail for the wrong reason and the
    no-address test pass for the wrong reason, so pin it directly."""
    tmp_path, conf, _ = sandbox
    bin_dir = _install_ip_stub(tmp_path / "bin", [[TS, LAN]])
    out = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "scope", "global"],
        env=dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"])),
        capture_output=True, text=True, check=True,
    ).stdout
    fields = [line.split() for line in out.splitlines()]
    addrs = sorted(f[3].split("/")[0] for f in fields if len(f) >= 4)
    assert addrs == sorted([TS, LAN]), out


def test_render_refuses_to_drop_a_published_lan_listener(sandbox):
    """2026-12-05 exactly: the door is published on LAN+TS, discovery sees only
    TS (DHCP not done yet). The file must come out byte-identical."""
    tmp_path, conf, _ = sandbox
    door = conf / DOOR_NAME
    before = door_text(TS, LAN)
    door.write_text(before)

    proc, door, _ = _run(sandbox, "render", [[TS]], wait_s=1)

    assert proc.returncode == 0, proc.stderr
    assert door.read_text() == before, "render amputated a listener"
    assert "keeping listen set" in proc.stderr
    assert LAN in proc.stderr, "the refusal must name what it could not see"


def test_render_waits_for_an_interface_that_arrives_late(sandbox):
    """The same boot, one second kinder: TS first, LAN a moment later. Waiting
    means the refusal path never fires and the file stays whole."""
    tmp_path, conf, _ = sandbox
    door = conf / DOOR_NAME
    before = door_text(TS, LAN)
    door.write_text(before)

    proc, door, _ = _run(sandbox, "render", [[TS], [TS, LAN]], wait_s=8)

    assert proc.returncode == 0, proc.stderr
    assert door.read_text() == before
    assert "keeping listen set" not in proc.stderr
    assert "listen set now" not in proc.stderr


def test_refusal_is_loud_enough_to_find_in_a_journal(sandbox):
    """A silent keep would be as bad as a silent amputation: the failure has to
    surface as something an operator greps for."""
    tmp_path, conf, _ = sandbox
    (conf / DOOR_NAME).write_text(door_text(TS, LAN))

    proc, _, _ = _run(sandbox, "render", [[TS]], wait_s=1)

    assert proc.stdout == ""  # ExecStartPre chatter belongs on stderr
    assert "llm-door render:" in proc.stderr


# --- the paths that must keep working --------------------------------------

def test_render_still_grows_the_listen_set(sandbox):
    tmp_path, conf, _ = sandbox
    (conf / DOOR_NAME).write_text(door_text(TS, LAN))

    proc, door, _ = _run(sandbox, "render", [[TS, LAN, NEW]], wait_s=1)

    assert proc.returncode == 0, proc.stderr
    assert "    listen %s:6969;" % NEW in door.read_text()
    assert "listen set now" in proc.stderr


def test_render_is_a_noop_when_nothing_changed(sandbox):
    tmp_path, conf, _ = sandbox
    door = conf / DOOR_NAME
    before = door_text(TS, LAN)
    door.write_text(before)
    before_mtime = door.stat().st_mtime_ns

    # discovery reports in a different order than the file lists them
    proc, door, _ = _run(sandbox, "render", [[LAN, TS]], wait_s=1)

    assert proc.returncode == 0, proc.stderr
    assert door.read_text() == before
    assert door.stat().st_mtime_ns == before_mtime, "rewrote an identical file (HUP bait)"
    assert proc.stderr == ""


def test_render_leaves_a_disabled_door_alone(sandbox):
    """While the door is off the file has no listen lines; render must not
    invent a server block nobody enabled."""
    tmp_path, conf, _ = sandbox
    door = conf / DOOR_NAME
    disabled = "# EMPTY on purpose: the :6969 door is DISABLED.\n"
    door.write_text(disabled)

    proc, door, _ = _run(sandbox, "render", [[TS, LAN]], wait_s=1)

    assert proc.returncode == 0, proc.stderr
    assert door.read_text() == disabled
    assert proc.stderr == ""


# --- the grace, so a truly departed address cannot hold both doors down -----

def _listen_ips(path):
    import re
    return re.findall(r"listen ([0-9.]+):", path.read_text())


def test_a_missing_address_keeps_its_grace_across_restarts(sandbox):
    """systemd's Restart=always calls render every couple of seconds. Each call
    must not start a fresh 600s clock, or the grace never expires and the door
    stays down forever after a LAN renumber."""
    tmp_path, conf, state = sandbox
    (conf / DOOR_NAME).write_text(door_text(TS, LAN))

    _run(sandbox, "render", [[TS]], wait_s=1)
    strike = state / "llm-door-missing"
    assert strike.exists(), "the wait has to be recorded somewhere durable"
    assert LAN in strike.read_text(), strike.read_text()


def test_absent_past_the_grace_is_retired_loudly(sandbox):
    """Second half of the trade: refusing forever is its own outage (nginx aborts
    on ANY unbindable listen, so both doors are down), so an address absent past
    the grace leaves the set, with a message that says so."""
    tmp_path, conf, _ = sandbox
    door = conf / DOOR_NAME
    door.write_text(door_text(TS, LAN))

    first = _run(sandbox, "render", [[TS]], wait_s=1, grace_s=1)
    assert first[0].returncode == 0, first[0].stderr
    assert LAN in _listen_ips(door), "grace 1s must still keep it on call one"

    time.sleep(1.2)
    second, door, _ = _run(sandbox, "render", [[TS]], wait_s=1, grace_s=1)
    assert second.returncode == 0, second.stderr
    assert "retiring from the listen set" in second.stderr, second.stderr
    assert _listen_ips(door) == [TS], door.read_text()


def test_an_address_that_comes_back_gets_a_full_grace_next_time(sandbox):
    """A strike must not survive the thing it was struck for. Otherwise a
    five-second DHCP hiccup in March spends the grace and a real renumber in
    December gets retired instantly."""
    tmp_path, conf, state = sandbox
    door = conf / DOOR_NAME
    door.write_text(door_text(TS, LAN))

    _run(sandbox, "render", [[TS]], wait_s=1, grace_s=600)
    assert LAN in (state / "llm-door-missing").read_text()

    _run(sandbox, "render", [[TS, LAN]], wait_s=1, grace_s=600)
    assert (state / "llm-door-missing").read_text().strip() == "", \
        "everything visible again must clear the strike file"

    third, _, _ = _run(sandbox, "render", [[TS]], wait_s=1, grace_s=600)
    assert "keeping listen set" in third.stderr, third.stderr
    assert LAN in _listen_ips(door), "must be back to waiting, not retiring"


def test_operator_enable_may_still_shrink_the_set(sandbox):
    """The guard is confined to the unattended path. If an address is genuinely
    gone for good, `enable` is how an operator says so. (hup() finds no pidfile
    in the sandbox, so nothing is reloaded and no real nginx is touched.)"""
    tmp_path, conf, _ = sandbox
    (conf / DOOR_NAME).write_text(door_text(TS, LAN))

    proc, door, _ = _run(sandbox, "enable", [[TS]], wait_s=1)

    assert proc.returncode == 0, proc.stderr
    after = door.read_text()
    assert "    listen %s:6969;" % TS in after
    assert LAN not in after


# --- the wait is a budget, not a hole --------------------------------------

def test_render_bounded_wait_gives_up_rather_than_hanging(sandbox):
    """render is an ExecStartPre. A unit stuck in ExecStartPre is worse than a
    proxy that takes a few restarts to come up."""
    tmp_path, conf, _ = sandbox
    (conf / DOOR_NAME).write_text(door_text(TS, LAN))

    proc, door, elapsed = _run(sandbox, "render", [[]], wait_s=2)

    assert proc.returncode == 0, proc.stderr
    assert "no addresses found" in proc.stderr
    assert door.read_text() == door_text(TS, LAN)
    assert elapsed >= 1.5, "never waited at all: the budget is not wired up"
    assert elapsed < 30, "the wait ran away from its budget"
