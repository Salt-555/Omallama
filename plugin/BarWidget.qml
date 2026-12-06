import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui

// llama.cpp server monitor (port 6969) bar widget.
// Polls monitor.sh (health + /metrics activity + VRAM), exposes start/stop and
// model switch via modelctl.sh + systemctl, and hosts Panel.qml via a Loader.
BarWidget {
  id: root
  moduleName: "salt.llama-server"

  // Plugin ships its own scripts; ~/.config/llama-server is runtime state only
  // (model.json, presets.json, serve.sh, and monitor.sh's per-session files
  // .pollstate / .runanchor / .last_tps).
  readonly property string pluginDir: Quickshell.env("HOME") + "/.config/omarchy/plugins/salt.llama-server"

  // ---- live state ----------------------------------------------------------
  property string status: "down"        // ok | down
  // idle | encoding | decoding — monitor.sh classifies the in-flight request
  // from requests_processing + the n_decode_total rate (llama-server's token
  // counters only advance at request completion, so phase cannot come from
  // them). See monitor.sh's header for the measured numbers behind this.
  property string activity: "idle"
  property string backend: "llama"          // runtime serving: llama | gufo | sglang | basalt
  // Display name for whichever runtime the monitor reports. Fed by
  // monitor.sh (probe.sh's label table), NOT mapped here: a second copy of the
  // table in QML is what printed "llama.cpp" over a serving Basalt, and a
  // loaded widget never hot-reloads the fix.
  property string backendLabel: "llama.cpp"
  property string tpsEnc: ""               // last run: encode (prefill) t/s
  property string ttftMs: ""               // last run: time to first token, ms
  property string reqActive: "0"           // requests on a session right now
  property string reqDeferred: "0"         // requests waiting in the queue
  property string model: ""             // active model path
  property string modelName: ""         // active preset name (empty if set by path)
  property real vramUsed: 0             // bytes
  property real vramTotal: 0            // bytes
  property string tpsLast: ""           // tok/s of the last completed run
  property string tpsNow: ""            // instantaneous tok/s, when the runtime reports one
  property string powerW: ""            // instantaneous GPU power, watts
  property string avgW: ""              // avg watts over the last completed turn
  property string tokW: ""              // tokens/joule over the last completed turn
  property bool controlRunning: false
  // Service state is separate from health: during a model load the unit is
  // active but /health 503s. Buttons gate on this so a loading server can
  // still be stopped/restarted from the panel.
  // The RAW systemd state as monitor.sh reads it: active | activating |
  // deactivating | failed | inactive. It travels verbatim because the two dead
  // states mean opposite things to whoever is looking: `inactive` is a Stop
  // somebody pressed, `failed` is a server that died with Restart=no and no
  // path back except Start. Collapsing them into one bool is what made a
  // watchdog kill look like a manual stop.
  property string serviceState: ""
  readonly property bool serviceActive: serviceState === "active" || serviceState === "activating"
  readonly property bool serviceFailed: serviceState === "failed"
  // monitor key "exit": "<ExecMainStatus> <Result>" space-joined while
  // failed (monitor.sh builds it as "${_code:-?} ${_res:-?}", so e.g.
  // "137 exit-code"); empty otherwise.
  property string serviceExit: ""

  // cardmode smart-switch flag (monitor key "smart"): on = comfy prompts are
  // gate-held and the card auto-hands-off between llm/gen modes; off = the
  // gate passes prompts through and the idle revert stands down. Toggling
  // never unloads anything — residency stays llama-server's job (Stop).
  property string smart: "off"
  readonly property bool smartToggleRunning: smartProc.running
  // tiny-voca TTS on the CPU (monitor key "tts"): a separate user
  // unit on :8880 with its own lifecycle, independent of llm/gen cardmode.
  property string tts: "off"
  readonly property bool ttsToggleRunning: ttsProc.running
  // ComfyUI server on the Blackwell (:8189 behind the :8188 gate): a plain
  // user unit with its own lifecycle, exactly like TTS. Off = the whole
  // setup closed; cardmode never resurrects it.
  property string comfy: "off"
  readonly property bool comfyToggleRunning: comfyProc.running

  // cardmode reconciler voice (monitor keys "state"/"resident"/"switching"/
  // "note"): draining = /health not ok but the sglang container still runs
  // (graceful exit, orphan, or a load in progress); note = cardmode's last
  // action or refusal, shown in the panel only when it is news.
  property string state: "down"            // ok | draining | down
  property string resident: ""             // sglang container running: "true"/"false"
  property string cardmodeSwitching: "false"
  property string cardmodeNote: ""
  // What cardmode is waiting on right now (see monitor.sh phase=). A wait is
  // a state, not a deadline: the panel shows "waiting: drain 2 in flight",
  // "waiting: card handoff (71000/90000 needed)" or "loading llm" while the
  // reconciler holds, and nothing anywhere times out of it.
  property string cardmodePhase: ""
  // Which resident shape owns the card right now: llm | gen | "" (no mode
  // preset loaded = a hand-picked model). Derived in monitor.sh from
  // model.json + modes.json, exactly like cardmode derives it.
  property string mode: ""
  // Display vocabulary. The mode is the card's job, not a model name: "Chat"
  // is the Flash-Next cell, "Images" is the 27B + ComfyUI shape. "Smart" is
  // the arbiter flag that lets cardmode move between them by itself.
  // mode is the SELECTION in model.json, so on its own it keeps claiming
  // "Chat" long after the server died and gave the card back. With nothing
  // resident there is no shape to name; show the dash until it is back.
  readonly property string modeLabel: (state === "down" && !serviceActive) ? "—"
    : mode === "llm" ? "Chat"
    : mode === "gen" ? "Images"
    : (status === "ok" ? "Manual" : "—")
  property string modeTarget: ""           // mode a switch is heading to
  readonly property bool modeSwitchRunning: modeSwitchProc.running

  // ---- model selector ------------------------------------------------------
  property var modelOptions: []          // [{value,label,description}]
  // Written by the poll (model.json's path) and optimistically by switchModel
  // (a preset name), so it carries either. dropdownValue below reconciles the
  // two: recorded name first, then a back-map through modelOptions' paths.
  property string currentModel: ""
  property bool modelSwitching: false
  // Set when a control op fails or a switch never reaches "ok", so the panel
  // can say why instead of pinning "Switching model…" forever.
  property string statusNote: ""
  property string controlAction: ""
  property string slotsUsed: ""         // slots busy / slots the engine has
  property string slotsTotal: ""
  readonly property int switchTimeoutMs: 180000

  // ---- lane shapes (the panel's lane selector) -----------------------------
  // A lane count is a BOOT-TIME shape: changing it restarts the engine, so this
  // state deliberately mirrors the model selector's (a polled list of what
  // actually exists, an optimistic latch while the restart runs, the same
  // freezes) instead of pretending to be a slider. No number below is computed
  // from free VRAM inside the widget — `laneShapes` is presets, `bootLanes` is
  // the engine's own slot count, and `bootCeiling` is omacap's measurement of
  // what would fit. Every one of them has a source, and none is arithmetic.
  property var laneShapes: []          // [{lanes:int, name:string, current:bool}]
  property bool lanesSwitching: false
  property int laneTarget: 0           // target lane count while a lane switch is in flight
  // omacap's BOOT ceiling — the largest lane count that plausibly fits at full
  // context right now. Advisory: it says what would start, not what would be
  // fast. The measured ceiling is the curve's knee, and the panel labels the
  // gap rather than blending the two numbers into one confident digit.
  property int bootCeiling: 0
  property string ceilingText: ""      // "1.29 GiB/lane" from the probe
  // The dropdown value the ceiling was priced for. A ceiling is a measurement of
  // the resident model's headroom, so the panel may only reuse it while that is
  // still the selected model; otherwise it is shown as stale, not as headroom.
  property string ceilingFor: ""
  property string ceilingNote: ""      // why the probe is unknown, if it is
  // What the engine is actually running, straight from its slot count. Empty
  // while the engine is down: an unbooted engine has no lane count to show, and
  // guessing one from the preset would display a number nothing confirms.
  readonly property int bootLanes: {
    var n = parseInt(String(slotsTotal).split("/").pop(), 10)
    return isFinite(n) && n > 0 ? n : 0
  }

  // Theme-driven state colors, matching the first-party pattern
  // (bar.urgent / Color.urgent): urgent for failures, accent while tokens are
  // being produced, foreground while the server is chewing on input, muted for
  // ready-but-idle. Follows the active theme's palette.
  readonly property color urgentColor: bar && bar.urgent ? bar.urgent : Color.urgent
  readonly property color statusColor: status !== "ok" ? urgentColor
    : activity === "decoding" ? Color.accent
    : activity === "encoding" ? Color.foreground
    : Color.muted

  // status down overlays the phase: unit active but /health not ok yet means
  // the server is loading, not offline.
  // Phase glyphs: the bar shows ENC/DEC (the phase colors carry the state);
  // idle keeps its word. phaseWord is the panel's spelled-out variant.
  readonly property string phaseGlyph: activity === "decoding" ? "DEC"
    : activity === "encoding" ? "ENC"
    : activity
  readonly property string phaseWord: activity === "decoding" ? "decoding"
    : activity === "encoding" ? "encoding"
    : activity

  readonly property string activityLabel: state === "draining"
    ? "draining"
    : status === "down"
      ? (serviceFailed ? "crashed" : serviceActive ? "loading" : "offline")
      : phaseWord

  readonly property string vramText: (vramTotal > 0)
    ? (vramUsed / 1073741824).toFixed(0) + "G/" + (vramTotal / 1073741824).toFixed(0) + "G"
    : "—"

  readonly property string powerText: (powerW !== "") ? Number(powerW).toFixed(0) + "W" : ""
  readonly property string avgWText: (avgW !== "") ? Number(avgW).toFixed(0) + "W" : ""
  // tokens per joule over the last whole turn (prefill energy included)
  readonly property string tokWText: (tokW !== "") ? Number(tokW).toFixed(3) + " tok/W" : ""

  function shortModel(id) {
    if (!id) return ""
    var name = String(id).split("/").pop()
    return name.replace(/-\d+-of-\d+\.gguf$/, ".gguf").replace(".gguf", "")
  }

  // Bar label: live phase glyph while the server is working (token counters
  // only update at request completion, so no live t/s exists), else the last
  // completed run's speed, else the offline marker.
  readonly property string barText: {
    if (state === "draining") return "llm ⟳"
    // Three distinct faces, because they lead to different actions: a
    // deliberate stop (✕) is fine to ignore, a crash (⚠) needs a Start, and a
    // load in flight (…) needs patience.
    if (status === "down") return serviceFailed ? "llm ⚠" : serviceActive ? "llm …" : "llm ✕"
    // Busy: the phase word alone. A live rate does not fit this bar column --
    // "DEC 330" rendered clipped to its first digit -- so the number lives in
    // the tooltip and the panel, where there is room for it.
    if (activity !== "idle") return phaseGlyph
    if (tpsLast !== "") return tpsLast + " t/s"
    return "llm"
  }

  // Returns false when a control op is already running (the click was
  // dropped) and true when the action was dispatched — modelSetProc needs the
  // difference; a dropped restart silently swallows a model switch.
  function serverControl(action) {
    if (controlProc.running) return false
    controlRunning = true
    controlAction = action
    statusNote = ""
    controlProc.command = ["systemctl", "--user", action, "llama-server.service"]
    controlProc.running = true
    return true
  }

  // Flip the cardmode smart-switcher (gate hold + auto handoff). Local HTTP,
  // not systemctl: the reconciler owns its own flag and persists it.
  function smartToggle() {
    if (smartProc.running) return
    statusNote = ""
    smartProc.command = ["curl", "-sf", "--max-time", "5", "-X", "POST",
      "http://127.0.0.1:8190/enable?on=" + (root.smart === "on" ? "0" : "1")]
    smartProc.running = true
  }

  // Ask the reconciler to move the card. cardmode owns dwell/drain/handoff,
  // so this call BLOCKS until the switch lands or refuses (up to its cap);
  // the process is async and the poll surfaces switching/note meanwhile.
  function switchMode(target) {
    if (modeSwitchProc.running || controlProc.running || modelSetProc.running) return
    if (target === root.mode) return
    root.modeTarget = target
    root.statusNote = ""
    modeSwitchProc.command = ["curl", "-sS",
      "http://127.0.0.1:8190/switch?mode=" + target]
    modeSwitchProc.running = true
  }

  // TTS is a plain systemd toggle, not an HTTP flag: it's a separate user
  // unit (tiny-voca.service), CPU-resident, cardmode never touches it.
  // No debounce — systemctl's exit is the result; ttsProc re-polls on exit.
  // ComfyUI is a plain systemd toggle like TTS. No debounce -- systemctl's
  // exit is the result; comfyProc re-polls on exit.
  function comfyToggle() {
    if (comfyProc.running) return
    statusNote = ""
    comfyProc.command = ["systemctl", "--user",
      root.comfy === "on" ? "stop" : "start", "comfyui.service"]
    comfyProc.running = true
  }

  function ttsToggle() {
    if (ttsProc.running) return
    statusNote = ""
    ttsProc.command = ["systemctl", "--user",
      root.tts === "on" ? "stop" : "start", "tiny-voca.service"]
    ttsProc.running = true
  }

  // sel is a preset name or path; modelctl.sh resolves either.
  function switchModel(sel) {
    // Freeze during a cardmode handoff too: a model switch restarts
    // llama-server, and a restart mid-handoff can start a second owner of
    // the card (same freeze switchMode's guards enforce from the other side).
    if (modelSetProc.running || controlProc.running || modeSwitchProc.running || root.cardmodeSwitching === "true") return
    currentModel = sel
    // Clear the polled preset name so the dropdown reflects the optimistic
    // selection during the switch instead of the previous model.
    modelName = ""
    statusNote = ""
    modelSwitching = true
    modelSetProc.command = ["bash", root.pluginDir + "/modelctl.sh", "set", sel]
    modelSetProc.running = true
  }

  // ---- lane shapes ---------------------------------------------------------
  // Two facts the panel's lane selector needs, both from a program rather than
  // from arithmetic here: which lane shapes EXIST for the selected model
  // (modelctl.sh shapes — presets are what carry ctx/quant/backend), and what
  // would FIT if asked for (omacap capacity, worst-of-3 reads).
  function refreshLanes() {
    if (!laneShapesProc.running) laneShapesProc.running = true
  }

  function refreshCeiling() {
    if (!ceilingProc.running) ceilingProc.running = true
  }

  // n is a lane count from the dropdown. This is a RESTART, so it reuses the
  // model switch's freezes verbatim: never during a cardmode handoff (a restart
  // mid-handoff can leave two owners of the card), never on top of another
  // control op. modelctl.sh derives the preset, selects it and repoints
  // modes.json; the restart after it is the same act switchModel performs, so
  // cardmode's dwell/drain rules and the panel's status line apply unchanged.
  function requestLanes(n) {
    if (lanesApplyProc.running || modelSetProc.running || controlProc.running
        || modeSwitchProc.running || root.cardmodeSwitching === "true") return
    n = parseInt(n, 10)
    if (!isFinite(n) || n < 1) return
    laneTarget = n
    lanesSwitching = true
    statusNote = ""
    lanesApplyProc.command = ["bash", root.pluginDir + "/modelctl.sh",
                              "lanes", String(n), "--apply"]
    lanesApplyProc.running = true
  }

  // Dropdown selection key: the preset name straight from model.json when the
  // active model was picked from a preset; the path-back-map only covers
  // presets never selected through the dropdown and path-set models.
  readonly property string dropdownValue: {
    if (modelName !== "") return modelName
    for (var i = 0; i < modelOptions.length; i++)
      if (modelOptions[i].path === currentModel) return modelOptions[i].value
    return currentModel
  }

  function loadModels() {
    if (!modelListProc.running) modelListProc.running = true
    if (!modelCurrentProc.running) modelCurrentProc.running = true
    // Lane shapes are a function of which model is selected, so anywhere the
    // model list is re-read, the shape list is stale too.
    if (!laneShapesProc.running) laneShapesProc.running = true
  }

  // ---- panel lifecycle -----------------------------------------------------
  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false
  readonly property bool popoutSwitchClosing: panelLoader.item ? panelLoader.item.popoutSwitchClosing === true : false
  function open() {
    root.loadModels()
    // The ceiling is a live probe (three reads, the least generous one wins),
    // so it is taken when someone opens the panel, not on the 2.5 s bar poll.
    root.refreshCeiling()
    if (panelLoader.item) panelLoader.item.open()
  }
  function close() { if (panelLoader.item) panelLoader.item.close() }
  function togglePanel() {
    root.loadModels()
    root.refreshCeiling()
    if (panelLoader.item) panelLoader.item.toggle()
  }
  function closeForPopoutSwitch() { if (panelLoader.item) panelLoader.item.closeForPopoutSwitch() }

  function injectPanel() {
    var target = panelLoader.item
    if (!target) return
    if ("bar" in target) target.bar = root.bar
    if ("settings" in target) target.settings = root.settings
    if ("anchorItem" in target) target.anchorItem = button
    if ("hostWidget" in target) target.hostWidget = root
  }

  function refresh() {
    if (!monitorProc.running) monitorProc.running = true
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  onBarChanged: injectPanel()
  onSettingsChanged: injectPanel()
  Component.onCompleted: root.loadModels()

  IpcHandler {
    target: "salt.llama-server"
    function refresh() { root.broadcast("refresh") }
    function open() { root.open() }
    function close() { root.close() }
    function toggle() { root.togglePanel() }
  }

  // ---- polling -------------------------------------------------------------
  Timer {
    id: pollTimer
    interval: root.setting("pollIntervalMs", 2500)
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh()
  }

  Process {
    id: monitorProc
    command: ["bash", root.pluginDir + "/monitor.sh"]
    stdout: SplitParser {
      onRead: function(line) {
        var s = String(line).trim()
        var eq = s.indexOf("=")
        if (eq < 0) return
        var k = s.substring(0, eq)
        var v = s.substring(eq + 1)
        if (k === "status") {
          root.status = v
          // model.json is written before the restart, so the first "ok" once
          // the control op has settled means the new model is serving. Both
          // guards matter: while `modelctl set` runs one of them is always
          // true, so a poll landing mid-switch cannot clear the flag early.
          if (v === "ok" && (root.modelSwitching || root.lanesSwitching)
              && !modelSetProc.running && !lanesApplyProc.running
              && !root.controlRunning) {
            root.modelSwitching = false
            root.lanesSwitching = false
            root.laneTarget = 0
            root.statusNote = ""
            // The engine came back in a different shape, so model list, lane
            // shapes, and capacity all need refreshing.
            Qt.callLater(root.loadModels)
            Qt.callLater(root.refreshCeiling)
          }
        }
        else if (k === "activity") root.activity = v
        else if (k === "backend") root.backend = v
        else if (k === "backend_label") root.backendLabel = v
        else if (k === "tps_now") root.tpsNow = v
        else if (k === "tps_last") root.tpsLast = v
        else if (k === "tps_enc") root.tpsEnc = v
        else if (k === "ttft") root.ttftMs = v
        else if (k === "power_w") root.powerW = v
        else if (k === "avg_w") root.avgW = v
        else if (k === "tok_w") root.tokW = v
        else if (k === "req_active") root.reqActive = v
        else if (k === "slots_used") root.slotsUsed = v
        else if (k === "slots_total") root.slotsTotal = v
        else if (k === "req_deferred") root.reqDeferred = v
        else if (k === "model") { root.model = v; if (!modelSetProc.running) root.currentModel = v }
        else if (k === "name") { if (!modelSetProc.running) root.modelName = v }
        else if (k === "vram") root.vramUsed = parseFloat(v) || 0
        else if (k === "vram_total") root.vramTotal = parseFloat(v) || 0
        else if (k === "service") root.serviceState = v
        else if (k === "exit") root.serviceExit = v
        else if (k === "smart") root.smart = v
        else if (k === "tts") root.tts = v
        else if (k === "comfy") root.comfy = v
        else if (k === "state") root.state = v
        else if (k === "mode") root.mode = v
        else if (k === "resident") root.resident = v
        else if (k === "switching") root.cardmodeSwitching = v
        else if (k === "note") root.cardmodeNote = v
        else if (k === "phase") root.cardmodePhase = v
      }
    }
  }

  Process {
    id: modelListProc
    command: ["bash", root.pluginDir + "/modelctl.sh", "presets"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var out = []
        var lines = String(text || "").split("\n")
        for (var i = 0; i < lines.length; i++) {
          var parts = lines[i].split("\t")
          if (parts.length >= 2 && parts[0] !== "") {
            out.push({ value: parts[0], label: parts[0], path: parts[1], description: parts.length >= 3 && parts[2] ? "spec: " + parts[2] : "" })
          }
        }
        root.modelOptions = out
      }
    }
  }

  Process {
    id: modelCurrentProc
    command: ["bash", root.pluginDir + "/modelctl.sh", "current"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var m = String(text || "").trim()
        if (m) root.currentModel = m
      }
    }
  }

  Process {
    id: modelSetProc
    // modelctl.sh reports why a switch failed on stderr; capture it so the
    // panel can show the reason instead of just silently unsticking.
    stderr: StdioCollector { id: modelSetErr; waitForEnd: true }
    onExited: function(code) {
      if (code === 0) {
        // This restart IS the switch (model.json is already written): if a
        // control op is busy, serverControl drops the call and the panel
        // would show the new model while the old process still serves it.
        // Surface it and unstick the switching latch instead.
        if (!root.serverControl("restart")) {
          root.modelSwitching = false
          root.statusNote = "restart skipped — control op busy; press Restart when idle"
        }
      } else {
        root.modelSwitching = false
        var msg = String((modelSetErr.text || "")).trim()
        root.statusNote = msg !== "" ? msg : "model switch failed (exit " + code + ")"
        Qt.callLater(root.loadModels)
      }
    }
  }

  Process {
    id: controlProc
    onExited: function(code) {
      root.controlRunning = false
      // systemctl's exit is the failure signal: without this the switch latch
      // would survive a failed restart and pin the UI on "Switching model…".
      if (code !== 0) {
        root.modelSwitching = false
        root.statusNote = "systemctl " + root.controlAction + " failed (exit " + code + ")"
      } else if (root.modelSwitching) {
        root.statusNote = ""
      }
      Qt.callLater(root.refresh)
    }
  }

  Process {
    id: comfyProc
    onExited: function(code) {
      // systemctl's exit is the failure signal: a start that fails to bind
      // or load must say so instead of silently reverting the toggle.
      if (code !== 0) root.statusNote = "comfy " + (root.comfy === "on" ? "stop" : "start") + " failed (exit " + code + ")"
      Qt.callLater(root.refresh)
    }
  }

  // ---- lane shape + capacity probes ----------------------------------------
  Process {
    id: laneShapesProc
    command: ["bash", root.pluginDir + "/modelctl.sh", "shapes"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var out = []
        var lines = String(text || "").split("\n")
        for (var i = 0; i < lines.length; i++) {
          var t = lines[i].split("\t")
          if (t.length < 2) continue
          var n = parseInt(t[0], 10)
          if (!isFinite(n) || n < 1) continue
          out.push({ lanes: n, name: t[1], current: t[2] === "current" })
        }
        // Empty is a real answer (a model selected by path with no presets), and
        // blanking the list is correct for it; keeping the previous model's
        // shapes after a switch would offer another model's lane counts.
        root.laneShapes = out
      }
    }
  }

  Process {
    id: ceilingProc
    // omacap reads /metrics + /props (and the driver's free memory) three times
    // and keeps the least generous reading, because the KV partition moves
    // between reads. Read-only: it starts nothing and loads nothing.
    command: ["python3", root.pluginDir + "/omacap.py", "capacity", "--json"]
    stdout: StdioCollector { id: ceilingOut; waitForEnd: true }
    stderr: StdioCollector { id: ceilingErr; waitForEnd: true }
    onExited: function(code) {
      // Remember which selection this was priced for. A ceiling taken while FN
      // was resident says nothing about Qwen4, and after a switch the panel must
      // not keep offering the old model's headroom.
      root.ceilingFor = root.dropdownValue
      var obj = null
      if (code === 0) {
        try { obj = JSON.parse(String(ceilingOut.text || "").trim()) } catch (e) { obj = null }
      }
      if (!obj || !isFinite(Number(obj.fit_lanes))) {
        root.bootCeiling = 0
        root.ceilingText = ""
        var err = String((ceilingErr.text || "")).trim()
        root.ceilingNote = err !== "" ? err : "capacity unknown (engine not reachable)"
        return
      }
      root.bootCeiling = Math.max(0, Math.floor(Number(obj.fit_lanes)))
      var perLane = Number(obj.per_lane_bytes)
      root.ceilingText = (isFinite(perLane) && perLane > 0)
        ? (perLane / 1073741824).toFixed(2) + " GiB/lane" : ""
      root.ceilingNote = ""
    }
  }

  Process {
    id: lanesApplyProc
    // modelctl.sh lanes --apply: derive the preset, select it, repoint modes.json.
    // Exit 0 means the files moved, not that the engine did — the restart below is
    // the same act a model switch performs, and its failure paths are shared.
    stderr: StdioCollector { id: lanesApplyErr; waitForEnd: true }
    onExited: function(code) {
      if (code === 0) {
        if (!root.serverControl("restart")) {
          root.lanesSwitching = false
          root.laneTarget = 0
          root.statusNote = "restart skipped — control op busy; press Restart when idle"
        }
      } else {
        root.lanesSwitching = false
        root.laneTarget = 0
        var msg = String((lanesApplyErr.text || "")).trim()
        root.statusNote = msg !== "" ? msg : "lane switch failed (exit " + code + ")"
        Qt.callLater(root.refreshLanes)
      }
    }
  }

  // A lane switch is a restart with extra steps, so it gets the same watchdog a
  // model switch has: a shape that never comes up must not pin the panel.
  Timer {
    id: lanesWatchdog
    interval: root.switchTimeoutMs
    running: root.lanesSwitching
    onTriggered: {
      root.lanesSwitching = false
      root.laneTarget = 0
      if (root.status !== "ok") root.statusNote = "engine did not come up in the new shape"
    }
  }

  // While the panel is open the ceiling follows reality: another client can load
  // a second model and take the headroom the dropdown just offered.
  Timer {
    id: ceilingTimer
    interval: 60000
    running: root.opened && !ceilingProc.running
    repeat: true
    triggeredOnStart: false
    onTriggered: root.refreshCeiling()
  }

  Process {
    id: modeSwitchProc
    // No --max-time: cardmode's waits (drain, card handoff, load) have no
    // deadline, so the caller must not invent one. The live wait arrives via
    // the poll as phase= and the panel renders it while this call is still
    // outstanding; the reply text ("ok: ..." / "failed: ...") is the result.
    stdout: StdioCollector { id: modeOut; waitForEnd: true }
    stderr: StdioCollector { id: modeErr; waitForEnd: true }
    onExited: function(code) {
      var out = String((modeOut.text || "")).trim()
      var err = String((modeErr.text || "")).trim()
      root.modeTarget = ""
      if (out.indexOf("ok:") !== 0) {
        root.statusNote = out !== "" ? out.replace(/^failed:\s*/, "")
          : (err !== "" ? err : "mode switch failed (exit " + code + ")")
      }
      Qt.callLater(root.refresh)
    }
  }

  Process {
    id: smartProc
    onExited: function(code) {
      if (code !== 0) root.statusNote = "cardmode unreachable (exit " + code + ")"
      Qt.callLater(root.refresh)
    }
  }

  Process {
    id: ttsProc
    onExited: function(code) {
      // systemctl's exit is the failure signal: a start that fails to bind or
      // load must say so instead of silently reverting the optimistic toggle.
      if (code !== 0) root.statusNote = "tts " + (root.tts === "on" ? "stop" : "start") + " failed (exit " + code + ")"
      Qt.callLater(root.refresh)
    }
  }

  // A switch that never reaches "ok" (serve.sh dies, port busy, OOM) must not
  // keep the panel saying "Switching model…" forever.
  Timer {
    id: switchWatchdog
    interval: root.switchTimeoutMs
    running: root.modelSwitching
    onTriggered: {
      root.modelSwitching = false
      // Only blame the load when the server isn't actually serving: a model
      // that takes longer than the timeout to load is slow, not broken.
      if (root.status !== "ok") root.statusNote = "model did not come up"
    }
  }

  // ---- bar button ----------------------------------------------------------
  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barText
    dimmed: root.status !== "ok"
    tooltipText: root.modeLabel + " · " + root.backendLabel + " · " + root.activityLabel
      + (root.activity !== "idle" && root.tpsNow !== ""
         ? " · " + Math.round(Number(root.tpsNow)) + " tok/s live"
         : "")
      + (root.slotsTotal !== ""
         ? " · " + (root.slotsUsed !== "" ? root.slotsUsed : "0") + "/" + root.slotsTotal + " slots"
         : "")
      + (root.model ? " · " + root.shortModel(root.model) : "")
      + (root.powerText ? " · " + root.powerText : "")
      + (root.tokWText ? " · " + root.tokWText : "")
      + " · click for controls"
    onPressed: function(b) {
      if (b === Qt.RightButton) { root.refresh(); root.loadModels() }
      else root.togglePanel()
    }
  }

  Loader {
    id: panelLoader
    active: true
    source: Qt.resolvedUrl("Panel.qml")
    visible: false
    onLoaded: {
      root.injectPanel()
      Qt.callLater(root.injectPanel)
    }
  }
}
