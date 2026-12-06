import QtQuick
import Quickshell
import Quickshell.Io
import QtQuick.Controls
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Dropdown panel for the llama.cpp (port 6969) monitor. Reads live state off
// the owning BarWidget (hostWidget) and drives start/stop / model switch via
// the same widget's control path.
Panel {
  id: root
  moduleName: "salt.llama-server"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  readonly property var s: hostWidget || root

  function open() {
    root.controller.show()
    root.loadHistory()
    root.loadCurve()
    root.refreshCurveExport()
  }
  function close() { root.controller.hide() }
  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function")
      return root.bar.switchPanelFrom(root.hostWidget || root, direction)
    return false
  }

  // ---- tok/s history (panel graph) ----------------------------------------
  // monitor.sh appends one line per completed run; this is a sparkline source.
  property var tpsHistory: []
  function loadHistory() {
    // Never stack a second tail on top of one still running: a slow disk or a
    // paused compositor would otherwise queue processes behind the 2 s timer.
    if (!historyProc.running) historyProc.running = true
  }

  // ---- speed curve for the resident model ---------------------------------
  // One line per model, exported by omabench sweep to
  // ~/.config/llama-server/curves/<slug>.txt:
  //   name|stamp|knee|"n_sweep n_obs"|"lane rate cum"[ | …]
  // Measured valid points only. The file is named by the model, so this reads
  // the resident model's curve and nothing else; a model nobody has swept
  // simply has no file, and the slot shows a hint line instead of a wrong curve.
  property var speedCurve: ({present: false, name: "", knee: 0,
                              nSweep: 0, nObs: 0, pts: []})
  property string curveSlugNow: ""
  function canonicalModelName(name) {
    return String(name || "").replace(/\s*\(\d+\s+lanes?\)\s*$/i, "").trim()
  }
  function curveSlug(name) {
    return String(name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-")
           .replace(/^-+|-+$/g, "")
  }
  // Value -> the y of a MARK'S CENTRE between `top` and `bottom`, where `bottom`
  // is the baseline, so a faster rate sits higher. It positions a marker's centre
  // rather than a point in a box: centring a 12 px marker on a box-relative value
  // puts the peak measurement half above the plot. Zero/no-data pins to `bottom`,
  // never the top — a false "it's on fire" mark is the one misreading a speed
  // chart cannot survive.
  function curveMarkY(v, top, bottom, peak) {
    var p = (isFinite(peak) && peak > 0) ? peak : 1
    if (!isFinite(v) || v <= 0) return bottom
    return bottom - Math.round((bottom - top) * Math.min(v / p, 1.0))
  }
  function loadCurve() {
    // Same precedence omabench.shape() uses to name the curve FILE
    // (name, else basename of the path), so the chart always matches the file
    // the tool writes. Not necessarily BarWidget's visible label: when a model
    // was selected by path but a preset names that same path, the row's label
    // back-maps through modelOptions while the curve is keyed on the path
    // basename. The curve/file pairing stays correct; only the label differs.
    // Mirror omabench.shape(), which falls back to os.path.basename of the
    // model path. s.currentModel carries monitor.sh's `model=` value, which is
    // a full PATH when a model was selected by path rather than by preset name;
    // slugging the whole path produced a filename Python never writes, which
    // reads as a permanent 'no curve' with nothing obviously wrong.
    var n = s.modelName !== "" ? s.modelName
                               : String(s.currentModel || "").split("/").pop()
    var slug = root.curveSlug(root.canonicalModelName(n))
    if (slug === "") {
      root.speedCurve = ({present: false, name: "", knee: 0,
                          nSweep: 0, nObs: 0, pts: []})
      // Clear the identity as well as the payload. curveSlugNow is what the
      // tail compares startedSlug against, so leaving the previous model's slug
      // here lets a tail started for it pass the guard and paint this model's
      // slot — the exact thing the guard was added to stop. A nameless resident
      // model starts no tail of its own, so an empty slugArg is inert.
      curveSlugNow = ""
      return
    }
    curveSlugNow = slug
    if (!curveProc.running) {
      // Record which file this tail is for. slugArg is a binding, so it tracks
      // curveSlugNow and would always compare equal; only a value captured at
      // start can tell a stale result apart from a current one.
      curveProc.startedSlug = slug
      curveProc.running = true
    }
  }

  // ---- curve refresh on open ----------------------------------------------
  // The curve FILE is only ever rewritten by omabench: `sweep` exports after
  // each completed lane, and `curve --refresh` rebuilds from the sweep
  // profiles plus the passive store. The watcher keeps collecting real
  // traffic around the clock, but nothing regenerates the file until someone
  // asks, so a model that has only ever served traffic shows "none for this
  // model yet" while its observations pile up in the JSONL. Refresh on open
  // instead of on a timer: this panel is the file's only reader, so the
  // moment it is read is the moment freshness matters. A click pays one
  // short python parse; a timer would burn the same parse whether or not
  // anyone is looking at the chart.
  function refreshCurveExport() {
    if (curveRefreshProc.running) return
    curveRefreshProc.running = true
  }

  // Age of the curve being shown, for the caption. A card that reads
  // "avg of 8 measured" with no date asks the reader to assume the number
  // describes this boot; the guards that protect the file from being blanked
  // are exactly what can leave an old one standing.
  function curveAge(stamp) {
    if (!stamp) {
      return ""
    }
    var secs = Date.now() / 1000 - stamp
    if (secs < -120) {
      // Clock skew, or a stamp in milliseconds. Saying "just now" here would
      // assert freshness for a curve that may be years old, which is the one
      // thing worse than no age.
      return " · clock skew?"
    }
    if (secs < 0) secs = 0
    // Minutes, not hours. This used to be Math.round(secs/3600) with `hrs < 1`
    // -> "just now", which meant an export up to ~90 minutes stale announced
    // itself as current — measured: an export stamped 1120 s ago rendered
    // "just now" while its numbers had already drifted a full lane's worth
    // (306 -> 300 tok/s at lane 1). A stale curve is fine as long as the card
    // says so; the caption is the only place that can.
    var mins = Math.round(secs / 60)
    if (mins < 2) {
      return " · just now"
    }
    if (mins < 60) {
      return " · " + mins + "m ago"
    }
    var hrs = Math.round(mins / 60)
    if (hrs < 48) {
      return " · " + hrs + "h ago"
    }
    return " · " + Math.round(hrs / 24) + "d ago"
  }

  // Set when a curve file was read but refused (name mismatch). Surfaced in the
  // caption so a wrong rejection cannot be mistaken for "never swept".
  property string curveRejectedName: ""

  property bool modelHovered: false
  property bool laneHovered: false
  readonly property bool curvePreviewWanted: modelHovered || laneHovered

  // ---- lane selector -------------------------------------------------------
  // Lane counts are BOOT-TIME shapes, not a knob: every entry is a set of full
  // context lanes, and moving between them restarts llama-server exactly like
  // switching a model does. That is why this row ends in a Switch button instead
  // of applying on selection the way the model dropdown does.
  //
  // What it is NOT: a filter on the chart. The card always draws the widest shape
  // ever sampled for this model+runtime, so selecting 2 lanes on Flash-Next still
  // shows the 4-lane collapse that argues for 2. Sizing the axis to the selection
  // would let the control hide the evidence behind its own recommendation.
  //
  // No VRAM arithmetic lives here. `laneBooted` is the engine's own slot count,
  // `laneSampled` is the curve file, `laneCeiling` is omacap's probe (and only
  // while it describes the model on the left of this row), and the knee is
  // omabench's measurement. This file only arranges numbers it did not compute.
  property int lanePick: 0             // the dropdown's pending choice (0 = none)
  readonly property int laneBooted: Number(s.bootLanes) || 0
  readonly property int laneKnee: (root.speedCurve.present && Number(root.speedCurve.knee) > 0)
                                  ? Number(root.speedCurve.knee) : 0
  readonly property int laneSampled: speedCurveChart.sampledLanes
  readonly property int laneCeiling: (String(s.ceilingFor || "") === String(s.dropdownValue || ""))
                                     ? (Number(s.bootCeiling) || 0) : 0
  readonly property int laneOfferMax: Math.max(root.laneBooted, root.laneSampled,
                                               Math.min(64, root.laneCeiling), 1)

  function curvePointAt(n) {
    var pts = root.speedCurve.pts || []
    for (var i = 0; i < pts.length; i++)
      if (Number(pts[i].lane) === n) return pts[i]
    return null
  }

  function shapeExistsAt(n) {
    var sh = s.laneShapes || []
    for (var i = 0; i < sh.length; i++)
      if (Number(sh[i].lanes) === n) return true
    return false
  }

  // One row per lane count. The knee is *marked*, never enforced — it is the
  // measured ceiling, and Salt can still ask for more; the row says what is known
  // about each choice instead of hiding the choices that are not measured.
  //
  // Terse on purpose. The popup is exactly as wide as the trigger, so a
  // description like "measured up to 4 · boot ceiling ~22" arrives truncated, and
  // a truncated provenance note reads as no provenance note. The ceiling and its
  // provenance get their own line under the row, where there is room to wrap.
  readonly property var laneOptions: {
    var out = []
    for (var n = 1; n <= root.laneOfferMax; n++) {
      var bits = []
      if (n === root.laneBooted) bits.push("running")
      if (n === root.laneKnee) bits.push("knee")
      var pt = root.curvePointAt(n)
      if (pt) bits.push(pt.cum + " tok/s")
      else if (n > root.laneSampled) bits.push("unmeasured")
      out.push({ value: String(n),
                 // The number alone. The label above the field already says
                 // "Lanes", and the trigger is narrow: "4 lanes" rendered as
                 // "4 lan…", which makes the control look broken when it is only
                 // narrow. Detail belongs in the second line of each row.
                 label: String(n),
                 description: bits.join(" · ") })
    }
    return out
  }

  readonly property string laneValue: root.laneBooted > 0 ? String(root.laneBooted) : ""

  // The one line that keeps the two ceilings from being read as one number.
  readonly property string laneCeilingCaption: {
    var note = String(s.ceilingNote || "")
    if (note !== "") return note
    if (String(s.ceilingFor || "") !== "" && root.laneCeiling === 0)
      return "capacity probed for " + s.ceilingFor + ", not this model"
    if (root.laneCeiling <= 0) return "boot ceiling unknown"
    var cost = String(s.ceilingText || "").replace(" GiB/lane", "G/lane")
    var t = "fit ~" + root.laneCeiling + (cost !== "" ? " (" + cost + ")" : "")
    t += " · knee " + (root.laneKnee > 0 ? root.laneKnee : "—")
    return t
  }

  // ---- cardmode config (gear icon, bottom-right) ---------------------------
  // Edits ~/.config/llama-server/modes.json, cardmode.service's policy file.
  // The reconciler re-reads it every loop, so a save takes effect with no
  // restart. Only the knobs we surface are written; modesctl.sh deep-merges
  // the patch over the existing file, so unseen keys (urls, ports, tts_*)
  // survive.
  property bool configOpen: false
  property string configTab: "modes"     // "modes" | "clients"
  property var cfg: ({})                 // parsed modes.json, loaded on open
  property string configNote: ""
  property bool configNoteIsError: false
  property bool configBusy: false
  property int _pendingSaves: 0
  property string _configSaveErr: ""
  property string _limitsSaveErr: ""
  property string _limitsSaveWarn: ""
  // flat copies of the knobs we edit, set when cfg loads.
  // Trimmed 2026-10-26 to what Salt uses: idle timer + per-mode presets.
  // The timing/memory knobs (drain cap, dwell, min-free MiBs, ready
  // timeouts) still live in modes.json and are preserved by modesctl.sh's
  // deep merge -- the panel just no longer writes them. Restore from the
  // .bak.cfgtrim backup if they're ever wanted back.
  property int cIdle: 30
  property string cLlmPreset: ""
  property string cGenPreset: ""
  // Per-client lane limits for LLM traffic entering through the door (nginx
  // on the box's :6969 addresses). Fairness is enforced by the queueing
  // gateway (llm-queue.py, :6962), which re-reads the same state file on
  // every request. Rows come from llmlimits.sh list: configured clients plus
  // every IP seen on the door, with hit counts. Save writes the state file
  // through llmlimits.sh and the gateway picks it up on the next request —
  // no reload of anything (and no model touched). 0 = unlimited.
  property var limitRows: []
  // Live count of focused row fields. The 2s refresh REPLACES the whole
  // JS-array model, which destroys and recreates every delegate (Qt6
  // runtime-proven): any in-flight name edit dies with its delegate. So
  // the refresh is frozen while a row field holds focus (Timer condition)
  // instead of trying to merge around a delegate that no longer exists.
  property int editingFields: 0
  property int cDefaultLimit: 0
  // State of the :6969 door (llm-door.sh): on = external :6969 passes the
  // limits, off = external clients bypass them until it is enabled.
  property string doorState: "off"
  // True while the operator has moved the default-lanes stepper but not saved;
  // keeps the resample from resetting the field mid-edit.
  property bool cDefaultEdited: false

  // ---- per-mode lane shapes (cardmode presets) ------------------------------
  // Read from `modelctl.sh mode-lanes`: mode -> {lanes,key,preset,resident}.
  // Lanes are stored directly on modes.<mode>.lanes in modes.json, so Save is
  // one atomic modesctl.sh write with zero preset duplication.
  property var modeLanes: ({})
  property string cLlmLanes: ""
  property string cGenLanes: ""

  function modeLaneVal(mode) {
    return mode === "gen" ? root.cGenLanes : root.cLlmLanes
  }
  function setModeLaneVal(mode, v) {
    if (mode === "gen") root.cGenLanes = String(v)
    else root.cLlmLanes = String(v)
  }
  function modeLaneInfo(mode) {
    var m = root.modeLanes[mode]
    return m ? m : ({ lanes: "", key: "unknown", preset: "", resident: false })
  }
  function loadModeLanes() {
    if (modeLanesProc.running) return
    modeLanesProc.running = true
  }
  // What the dropdown may offer, and WHY it stops where it does. The two keys are
  // different promises: `max_running` (basalt 0.7+) caps slots the elastic KV pool
  // hands out, and the docs promise a card that cannot hold them "gets fewer, never
  // a smaller context", so asking high is safe and 64 is the flag's own maximum.
  // `parallel` (<=0.6) RESERVED a slot count, each holding a whole-context KV, so
  // an over-ask there is an OOM. Offering the same ladder for both would be a
  // different failure per key, which is worse than a smaller list.
  function modeLaneCeiling(mode) {
    var m = root.modeLaneInfo(mode)
    if (m.key === "max_running") return 64
    if (m.key === "parallel" || m.key === "n_parallel") {
      // Only reuse the measured boot ceiling if it was priced for THIS mode's
      // model. It is a headroom measurement of the resident model; reusing it for
      // an asleep preset would credit that model with someone else's capacity.
      var priced = (m.resident === true && String(s.ceilingFor || "") !== ""
                    && String(s.ceilingFor) === String(m.preset))
      var c = Number(s.bootCeiling)
      if (priced && isFinite(c) && c >= 1) return Math.min(32, Math.floor(c))
      return 8   // unpriced: a small honest ladder, labelled as unmeasured below
    }
    return 0
  }
  function modeLaneOptions(mode) {
    var top = root.modeLaneCeiling(mode)
    var out = []
    for (var i = 1; i <= top; i++) out.push(String(i))
    return out
  }
  function intOf(v, d) { var n = Number(v); return (v === null || v === undefined || isNaN(n)) ? d : n }
  function presetOf(mode, d) {
    var modes = cfg.modes || {}
    var m = modes[mode]
    return (m && m.preset) ? String(m.preset) : d
  }
  function loadConfig() {
    if (configShowProc.running) return
    configShowProc.running = true
  }
  function openConfig() {
    modelDropdown.close()
    laneDropdown.close()
    root.configTab = "modes"
    // Safety reset: focus-out events are not delivered to destroyed
    // delegates, so never trust a stale count across a (re)open.
    root.editingFields = 0
    root.limitRows.forEach(function(r) { r.editing = false })
    root.configNote = ""
    root.configNoteIsError = false
    root.loadConfig()
    root.loadLimits()
    root.loadModeLanes()
    root.configOpen = true
  }
  function loadLimits() {
    if (!limitsListProc.running) limitsListProc.running = true
  }
  function toggleDoor() {
    if (doorProc.running) return
    configNote = ""
    configNoteIsError = false
    doorProc.command = ["bash", s.pluginDir + "/llm-door.sh", doorState === "on" ? "disable" : "enable"]
    doorProc.running = true
  }
  function closeConfig() {
    configPresetLlm.close()
    configPresetGen.close()
    configLanesLlm.close()
    configLanesGen.close()
    root.editingFields = 0
    root.limitRows.forEach(function(r) { r.editing = false })
    root.configOpen = false
  }
  function finishSave() {
    root._pendingSaves = Math.max(0, root._pendingSaves - 1)
    if (root._pendingSaves > 0) return
    root.configBusy = false
    var errs = []
    if (root._configSaveErr !== "") errs.push(root._configSaveErr)
    if (root._limitsSaveErr !== "") errs.push(root._limitsSaveErr)
    if (errs.length > 0) {
      root.configNote = errs.join(" · ")
      root.configNoteIsError = true
    } else if (root._limitsSaveWarn !== "") {
      root.configNote = root._limitsSaveWarn
      root.configNoteIsError = false
    } else {
      root.configNote = "saved"
      root.configNoteIsError = false
    }
  }
  function saveConfig() {
    if (configSaveProc.running || limitsSaveProc.running) return
    // modesctl.sh deep-merges, so keys we no longer surface (ready_timeout,
    // drain/dwell/min-free) keep their current file values. Lanes live directly
    // on modes.<mode>.lanes — one atomic write, zero preset duplication.
    var llmObj = { preset: cLlmPreset }
    var genObj = { preset: cGenPreset }
    var llmL = parseInt(cLlmLanes, 10)
    var genL = parseInt(cGenLanes, 10)
    if (isFinite(llmL) && llmL >= 1) llmObj.lanes = llmL
    if (isFinite(genL) && genL >= 1) genObj.lanes = genL
    var patch = {
      gen_idle_minutes: cIdle,
      modes: {
        llm: llmObj,
        gen: genObj
      }
    }
    configBusy = true
    _pendingSaves = 2
    configNote = ""
    configNoteIsError = false
    _configSaveErr = ""
    _limitsSaveErr = ""
    _limitsSaveWarn = ""
    configSaveProc.command = ["bash", s.pluginDir + "/modesctl.sh", "save", JSON.stringify(patch)]
    configSaveProc.running = true
    var limitPatch = {
      default: cDefaultLimit,
      clients: limitRows.reduce(function(acc, r) {
        if (r.configured || r.edited || r.limit > 0) acc[r.ip] = r.limit
        return acc
      }, {}),
      names: limitRows.reduce(function(acc, r) {
        var n = String(r.name || "").trim()
        if (n !== "") acc[r.ip] = n
        return acc
      }, {})
    }
    limitsSaveProc.command = ["bash", s.pluginDir + "/llmlimits.sh", "apply", JSON.stringify(limitPatch)]
    limitsSaveProc.running = true
  }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.hostWidget || root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(320))
    contentHeight: panel.fittedContentHeight(root.configOpen ? configColumn.implicitHeight : content.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      // While the dropdown popup owns the keys (search field + result list),
      // freeze the panel cursor: PanelKeyCatcher runs with Keys.BeforeItem and
      // accepts arrows/Escape/Return, so without this the filter would swallow
      // j/k/h/l/x and Escape would close the panel instead of the popup.
      blocked: modelDropdown.popupOpen || laneDropdown.popupOpen || configPresetLlm.popupOpen || configPresetGen.popupOpen || configLanesLlm.popupOpen || configLanesGen.popupOpen || root.editingFields > 0
      onCloseRequested: { if (root.configOpen) root.closeConfig(); else root.close() }
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: content
        width: parent.width
        spacing: Style.spacing.controlGap
        visible: !root.configOpen

        // ---- header --------------------------------------------------------
        Row {
          id: headerRow
          width: parent.width
          spacing: Style.space(8)
          Rectangle {
            id: statusDot
            width: 8; height: 8; radius: 4
            anchors.verticalCenter: parent.verticalCenter
            color: s.statusColor || root.barForeground
          }
          Text {
            id: titleText
            // The card's job is the headline (Chat / Images / Manual); the
            // RUNTIME it happens to run on is a detail, and it lives on the
            // status line. This used to print the backend name, which is how a
            // backend the local map had never heard of read as "llama.cpp".
            text: s.modeLabel || "—"
            color: root.barForeground
            font.family: Style.font.family
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          Text {
            id: actText
            // activityLabel first: phaseWord is always defined on the host
            // ("idle"), so reading it first pinned this to "idle" even when the
            // dot went urgent for loading/offline/draining.
            text: (s.activityLabel || s.phaseWord || "…")
                  + (!!s.slotsTotal
                     ? " · " + (!!s.slotsUsed ? s.slotsUsed : "0") + "/" + s.slotsTotal
                     : "")
            anchors.verticalCenter: parent.verticalCenter
            color: s.statusColor || root.barForeground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }
          // Config gear, parked right. Row has no fillWidth, so the spacer is
          // computed from the other items' widths (four items, four gaps).
          Item {
            width: Math.max(0, parent.width - statusDot.width
                                  - titleText.implicitWidth
                                  - actText.implicitWidth
                                  - gearBox.width
                                  - parent.spacing * 4)
            height: 1
          }
          Rectangle {
            id: gearBox
            width: Style.space(18)
            height: Style.space(18)
            anchors.verticalCenter: parent.verticalCenter
            radius: Math.min(4, Style.cornerRadius)
            color: gearArea.containsMouse
                   ? Style.hoverFillFor(root.barForeground, Color.accent)
                   : "transparent"

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "⚙"
              color: Qt.darker(root.barForeground, 1.4)
              font.family: root.bar && root.bar.fontFamily ? root.bar.fontFamily : Style.font.family
              font.pixelSize: Style.font.bodySmall
            }

            MouseArea {
              id: gearArea
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.openConfig()
            }
          }
        }

        // ---- card mode ------------------------------------------------------
        // The one choice that matters: what the GPU is set up for. Both
        // buttons ask cardmode, which owns drain/dwell/handoff, so they never
        // race it; progress shows up in the note line below.
        Row {
          width: parent.width
          spacing: Style.spacing.controlGap
          Button {
            text: "Chat"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            selected: s.mode === "llm"
            enabled: !!s.switchMode && !s.modeSwitchRunning
                     && s.cardmodeSwitching !== "true" && !s.controlRunning
            opacity: enabled ? 1.0 : 0.35
            foreground: root.barForeground
            onClicked: s.switchMode("llm")
          }
          Button {
            text: "Images"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            selected: s.mode === "gen"
            enabled: !!s.switchMode && !s.modeSwitchRunning
                     && s.cardmodeSwitching !== "true" && !s.controlRunning
            opacity: enabled ? 1.0 : 0.35
            foreground: root.barForeground
            onClicked: s.switchMode("gen")
          }
        }

        // ---- status --------------------------------------------------------
        // One dense telemetry line plus a second line that only exists when
        // something is true (queue backed up, fresh TTFT). Exceptions, not
        // zeros: the old seven-row table showed four dashes while idle.
        Column {
          width: parent.width
          spacing: Style.space(4)
          // Rates take the width they can; the runtime tag is pinned right so
          // it never gets elided. As the tail of the elided line it read
          // "· Bas…" on any panel narrower than the text.
          Row {
            width: parent.width
            spacing: Style.space(6)
            Text {
              width: Math.max(0, parent.width - backendTag.implicitWidth - parent.spacing)
              elide: Text.ElideRight
              text: (!!s.tpsLast ? "dec " + s.tpsLast : "dec —")
                    + " · " + (!!s.tpsEnc ? "enc " + s.tpsEnc : "enc —")
                    + " t/s · " + (s.vramText || "VRAM —")
              color: root.barForeground
              opacity: 0.7
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
            }
            Text {
              id: backendTag
              // The runtime, named by monitor.sh from probe.sh's label table.
              text: s.backendLabel || ""
              color: root.barForeground
              opacity: 0.45
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
            }
          }
          Text {
            // Deferred requests (queue backed up) and TTFT (only meaningful
            // in the first seconds of a stream) share this line; hidden
            // entirely when both are quiet.
            readonly property string ttft: (s.ttftMs || "") ? "ttft " + s.ttftMs + " ms" : ""
            readonly property string deferred: Number(s.reqDeferred) > 0 ? "queue " + s.reqDeferred : ""
            width: parent.width
            visible: ttft !== "" || deferred !== ""
            elide: Text.ElideRight
            text: [ttft, deferred].filter(function(x) { return x !== "" }).join(" · ")
            color: root.barForeground
            opacity: 0.7
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }
        }

        // ---- tok/s per completed run ---------------------------------------
        // One bar per run, written by monitor.sh at every run boundary. These
        // are the AGGREGATE numbers (all lanes), same as the line above, so the
        // shape answers "what did the card actually do", request by request.
        Item {
          id: histChart
          width: parent.width
          height: histCaption.height + Style.space(5) + histRow.height
          visible: root.tpsHistory.length > 0

          readonly property int capacity: 40
          readonly property real peak: {
            var m = 0
            for (var i = 0; i < root.tpsHistory.length; i++)
              m = Math.max(m, root.tpsHistory[i])
            return Math.max(m, 1)
          }
          // Bar width depends on CAPACITY, never on how many points exist yet.
          // Sizing it off the point count made every bar shrink each time a run
          // finished, so the whole row twitched under the cursor.
          readonly property real barW: Math.max(1, (width - (capacity - 1) * histRow.spacing) / capacity)

          Text {
            id: histCaption
            width: parent.width
            elide: Text.ElideRight
            text: "tok/s per run · peak " + Math.round(histChart.peak)
                  + (root.tpsHistory.length
                     ? " · last " + Math.round(root.tpsHistory[root.tpsHistory.length - 1]) : "")
            color: root.barForeground
            opacity: 0.55
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Row {
            id: histRow
            anchors.top: histCaption.bottom
            anchors.topMargin: Style.space(5)
            // Right-anchored: new runs enter at the right edge and old ones
            // slide left, the way a scrolling sparkline reads. Width follows
            // the point count but the bars themselves never change size.
            anchors.right: parent.right
            width: Math.min(parent.width,
                            root.tpsHistory.length * histChart.barW
                            + Math.max(root.tpsHistory.length - 1, 0) * spacing)
            height: 24
            spacing: 1

            Repeater {
              model: root.tpsHistory
              Item {
                width: histChart.barW
                height: histRow.height
                Rectangle {
                  width: parent.width
                  height: Math.max(1, Math.round(parent.height * (modelData / histChart.peak)))
                  anchors.bottom: parent.bottom
                  radius: Math.min(1, width / 3)
                  color: root.barForeground
                  // The newest run is the one the numbers above describe.
                  opacity: index === root.tpsHistory.length - 1 ? 0.9 : 0.4
                }
              }
            }
          }
        }

        // ---- model selector (its own row) ----------------------------------
        // Width is not a taste question here: a SearchableDropdown popup is
        // exactly as wide as its trigger (Ui/SearchableDropdown.qml:182,
        // `width: trigger.width`), and this panel is ~320 logical px across. With
        // Model, Lanes and Switch on one row the lane field came out ~70 px, so
        // its list was truncated to the width of a two-digit number — Salt's
        // "the dropdowns are crowded and you cant read the entries well". Model
        // keeps the whole row because its preset names are the longest strings in
        // the panel; the lane count and its Switch take the row underneath, which
        // is how close a 320 px panel gets to "model left, lanes right" while
        // still being readable.
        SearchableDropdown {
          id: modelDropdown
          width: parent.width
          label: "Model"
          value: s.dropdownValue || ""
          options: s.modelOptions || []
          triggerLabel: s.modelSwitching ? "Switching model…" : "Select model"
          placeholderText: "Type to filter…"
          onChanged: function(path) { if (s.switchModel) s.switchModel(path) }
          // Emitted by the widget's own trigger hover (the HoverHandler inside
          // `BorderSurface { id: trigger }`, Ui/SearchableDropdown.qml:126-129;
          // the signal itself is declared at :56),
          // so it fires whether or not the popup ever opens. Sample on entry only:
          // the 2 s timer keeps it fresh while the pointer parks there.
          onHovered: function(on) {
            if (on) root.loadCurve()
            root.modelHovered = on
          }
        }

        // ---- lane shape ------------------------------------------------------
        // A lane count is a BOOT-TIME shape, and unlike the model dropdown this
        // row does not apply on selection: a stray click on a number must not be
        // able to drop a running engine, so the choice waits for the button.
        Row {
          id: shapeRow
          width: parent.width
          spacing: Style.spacing.controlGap

          SearchableDropdown {
            id: laneDropdown
            width: parent.width - laneSwitchBtn.width - parent.spacing
            label: "Lanes"
            value: root.laneValue
            triggerLabel: s.lanesSwitching ? "…" : "—"
            placeholderText: "Pick a shape…"
            options: root.laneOptions
            onHovered: function(on) {
              if (on) root.loadCurve()
              root.laneHovered = on
            }
            onChanged: function(v) {
              var n = parseInt(v, 10)
              root.lanePick = (isFinite(n) && n > 0) ? n : 0
            }
            Connections {
              target: root
              function onLaneBootedChanged() {
                root.lanePick = 0
                laneDropdown.value = root.laneValue
              }
            }
            Connections {
              target: root.hostWidget
              function onCurrentModelChanged() { root.lanePick = 0 }
            }
          }

          Button {
            id: laneSwitchBtn
            readonly property bool lanePending: root.lanePick > 0 && root.lanePick !== root.laneBooted
            anchors.bottom: parent.bottom
            width: Math.round(parent.width * 0.34)
            leftAlign: true
            selected: lanePending && !s.lanesSwitching
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            text: s.lanesSwitching ? "Applying…"
                  : (lanePending ? "Apply (" + root.lanePick + ")" : "Apply")
            enabled: !!s.requestLanes && lanePending && !s.lanesSwitching
                     && !s.modelSwitching && !s.controlRunning && !s.modeSwitchRunning
                     && s.cardmodeSwitching !== "true"
            onClicked: s.requestLanes(root.lanePick)
          }
        }

        // Which ceilings are which. Left unstated, "max lanes" reads as one
        // number: omacap's boot ceiling is what would START, the knee is what the
        // traffic says is worth RUNNING, and the dropdown offers the first while
        // the card argues for the second.
        //
        // It WRAPS instead of eliding. The first pass had elide: ElideRight and
        // rendered "boot ceiling ~19 lanes (1.23 GiB/lane, worst …" — which cut
        // off "measured ceiling: knee 2", the half that distinguishes the two
        // numbers. A truncated disclaimer carries the same lie as no disclaimer,
        // and the panel has the vertical room to say the whole thing.
        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: root.laneCeilingCaption
          visible: text !== ""
          wrapMode: Text.WrapAtWordBoundaryOrAnywhere
          horizontalAlignment: Text.AlignLeft
          color: Qt.darker(root.barForeground, 1.6)
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          lineHeight: 1.15
        }

        // ---- speed curve tooltip · tok/s vs concurrent lanes --------------
        // Themed by the same tokens PanelToolTip uses, so [tooltip] in
        // shell.toml restyles this card too. Chrome is copied rather than
        // subclassed because PanelToolTip hardcodes contentItem: Text.
        // Everything is monochrome off root.barForeground, exactly as the rest
        // of this panel is: the file has zero hardcoded hex colours today and
        // this adds none. barForeground is theme-derived and animates on
        // theme change (Ui/Panel.qml:22, plugins/bar/Bar.qml:122,2591).
        ToolTip {
          id: speedCurveTip
          parent: shapeRow
          x: 0
          y: shapeRow.height + Style.space(2)

          // Visible while the pointer is on the Model row, which is the house
          // pattern: Ui/PanelToolTip.qml:6-11 documents binding `visible` to
          // the hover state, and Ui/Button.qml:152 does exactly that. The card
          // cannot hold itself open under the pointer — ToolTip exposes no
          // hover state of its own (QQuickToolTip declares only delay, text and
          // timeout, over a QQuickPopup that declares nothing hover-related in
          // the installed QtQuick/Templates metadata), so the old
          // `|| speedCurveTip.hovered` term was dead and the comment above it
          // promised a behaviour this widget does not have. Holding it open
          // would need a HoverHandler of our own on the chart; deliberately not
          // added, because it cannot be checked without a live hover and a
          // wrong guess fails silently.
          delay: 300
          timeout: 0
          padding: Style.spacing.controlPaddingX
          // Every installed ToolTip style (Basic/Fusion/Material/Imagine/
          // Universal/FluentWinUI3) sets CloseOnEscape |
          // CloseOnPressOutsideParent | CloseOnReleaseOutsideParent, so a press
          // elsewhere in the panel hid this card while the pointer was still on
          // the Model row — and onHovered writes only on the edges, so nothing
          // re-showed it until the pointer left and returned. The hover binding
          // owns this card's lifetime entirely; the auto-close policies only
          // subtract behaviour here. (Escape was already unreachable: the shell's
          // PanelKeyCatcher consumes it at Keys.BeforeItem and closes the panel.)
          // Named form, as the shell itself does in
          // plugins/panels/elsewhen/DaylightStrip.qml under the same imports.
          closePolicy: Popup.NoAutoClose
          // The lane popup and this card want the same rectangle. The popup wins,
          // without exception: a card that floats over the list someone is trying
          // to read turns an affordance into an obstruction, and which control's
          // hover set the flag is not worth arguing about at that moment.
          visible: root.curvePreviewWanted && !modelDropdown.popupOpen && !laneDropdown.popupOpen

          property int chartW: Style.space(230)

          background: BorderSurface {
            color: Commons.Color.tooltip.background
            borderSpec: Border.localOrSurfaceSpec("tooltip", "border",
                        Commons.Color.tooltip.border, Commons.Color.tooltip.border,
                        Style.normalBorderWidth)
            radius: Style.cornerRadius
          }

          contentItem: Item {
            id: speedCurveChart
            // A control derives its own implicit size from the content item's
            // IMPLICIT size, and then assigns the content item's actual
            // width/height to fit. Declaring width/height here therefore gave
            // the popup nothing to size itself from (a bare Item's implicit
            // size is 0, and the BorderSurface background has none either):
            // the card collapsed to its padding, laneStep went negative and
            // every dot piled onto the left edge. Every popup contentItem the
            // shell ships is a Text/Column/ListView/TextInput, all of which
            // carry real implicit metrics; `contentItem: Item` appears nowhere
            // in /usr/share/omarchy/shell.
            implicitWidth: speedCurveTip.chartW
            implicitHeight: curveCaption.height + Style.space(4)
                            + speedCurveChart.plotH
                            + speedCurveChart.axisRowH + speedCurveChart.legendRowH
                            + speedCurveChart.provRowH

            // Slots this engine BOOTED with, published every poll (monitor.sh
            // `slots_total` → BarWidget `.slotsTotal` → `s`). It used to also set
            // the chart's lane axis; it no longer does (see lanesMax). What it is
            // for now is provenance — deciding which curve points came from this
            // boot and which from another shape — and it stays a constant for the
            // life of the boot, which is what both uses need.
            readonly property int bootedSlots: root.laneBooted
            // The lane axis is the model's SAMPLED history, not this boot's slot
            // count. Salt, 2026-12-06: "the charts that pop up that we built
            // should always show the maximum lanes that we have sampled for that
            // exact model/runtime so if you have 2 lanes selected our chart for FN
            // would still show 4." Sizing the axis to the live shape would let the
            // selector hide the very evidence that justifies its own recommendation
            // — boot 2 lanes and the collapse past lane 2 disappears from the card
            // that told you to stop at 2. Floor of 2 because one point cannot draw
            // a line.
            readonly property int sampledLanes: {
              var m = 0
              for (var i = 0; i < root.speedCurve.pts.length; i++) {
                var pl = root.speedCurve.pts[i].lane
                if (isFinite(pl)) m = Math.max(m, pl)
              }
              return m
            }
            readonly property int lanesMax: Math.max(2, sampledLanes)
            // A lane whose evidence is all from some OTHER boot shape. Shape is
            // `ctx`x`slots`, and this engine sizes the KV pool at full context per
            // slot, so a 2-slot boot and a 4-slot boot are different machines for
            // throughput purposes: halving the KV pool frees gigabytes for an MoE
            // model's expert cache. Pooling them onto one axis is the ruling;
            // pretending they are one machine is not. Hence the bracket below.
            function isForeign(pd) {
              if (speedCurveChart.bootedSlots <= 0) return false
              if (!pd || !pd.shapes || pd.shapes.length === 0) return false
              var suffix = "x" + speedCurveChart.bootedSlots
              for (var i = 0; i < pd.shapes.length; i++)
                if (String(pd.shapes[i]).slice(-suffix.length) === suffix)
                  return false
              return true
            }
            readonly property bool anyForeign: {
              for (var i = 0; i < root.speedCurve.pts.length; i++)
                if (speedCurveChart.isForeign(root.speedCurve.pts[i])) return true
              return false
            }
            // Which boots the foreign lanes came from, spelled out rather than
            // implied, because "some of this is from elsewhere" asks the reader to
            // trust the card. Sorted so the label never reshuffles itself between
            // refreshes.
            readonly property string foreignSigs: {
              var out = []
              for (var i = 0; i < root.speedCurve.pts.length; i++) {
                var pd = root.speedCurve.pts[i]
                if (!speedCurveChart.isForeign(pd)) continue
                var sh = pd.shapes || []
                for (var j = 0; j < sh.length; j++)
                  if (out.indexOf(sh[j]) < 0) out.push(sh[j])
              }
              return out.sort().join("/")
            }
            // Vertical room for that label, and only when there is something to
            // say: an empty row under a curve with no pooled boots is a gap that
            // reads as missing data.
            readonly property int provRowH: anyForeign ? Style.space(24) : 0
            // The bracket spans the foreign LANES, not the whole axis, so it
            // points at the lanes it qualifies instead of captioning the chart.
            readonly property int firstForeignLane: {
              var m = 0
              for (var i = 0; i < root.speedCurve.pts.length; i++) {
                var p = root.speedCurve.pts[i]
                if (isForeign(p) && (m === 0 || p.lane < m)) m = p.lane
              }
              return m
            }
            readonly property int lastForeignLane: {
              var m = 0
              for (var i = 0; i < root.speedCurve.pts.length; i++) {
                var p = root.speedCurve.pts[i]
                if (isForeign(p) && p.lane > m) m = p.lane
              }
              return m
            }
            // Height is a popup's cheapest currency. 44 px compressed the whole
            // 0..peak range into ~33 px of travel, so a 306-vs-59 collapse read
            // as a gentle slope. Style.space() so it grows with the theme's font
            // scale like the card's width does.
            readonly property int plotH: Style.space(128)
            // Pixels of clearance between the plot's top edge and the highest a
            // mark's CENTRE may go, so the peak measurement's dot does not sit
            // under the caption it is supposed to sit below.
            readonly property int plotHead: Style.space(12)
            readonly property int plotFloor: plotH - 1   // the baseline
            // The plot's pixel span for the whole value range (baseline minus
            // headroom). Shared by the dot's y and the ring's offset so the two
            // series can never be drawn against different scales.
            readonly property real vSpan: plotFloor - plotHead
            // Half a dot plus a pixel of inset per side, so lane 1's marker sits
            // fully inside. The old inset was 4 against a 12 px dot: lane 1
            // landed at x = -2 and the card's own edge ate half the leftmost
            // measurement.
            readonly property real plotInset: Style.space(7)
            readonly property real laneStep: (width - 2 * plotInset) / (lanesMax - 1)
            // Room reserved under the plot for lane numbers and the legend, so
            // the box keeps one height whether or not there is data to label.
            readonly property int axisRowH: Style.space(14)
            readonly property int legendRowH: Style.space(16)
            // The knee marker's colour is a literal, on purpose. Every colour
            // ROLE in the active theme is achromatic — colors.toml sets
            // accent #8d8d8d, yellow #cecece (which IS Commons.Color.warning,
            // since warning resolves to the theme's yellow/color3) and
            // red #a4a4a4 (urgent) — so any role-based choice here renders
            // grey-on-grey and the marker vanishes. A data marker's identity
            // cannot ride on palette roles on this theme. One line to change if
            // the literal ever clashes with a future theme.
            readonly property color kneeColor: "#ffb86c"
            readonly property real peak: {
              var m = 1
              for (var i = 0; i < root.speedCurve.pts.length; i++) {
                var p = root.speedCurve.pts[i]
                m = Math.max(m, p.rate, p.cum)
              }
              return m
            }

            Text {
              id: curveCaption
              width: parent.width
              // Wrapped, not elided. The card is Style.space(230) wide and the
              // caption is monospace at Style.font.bodySmall: ~33 characters at
              // the live theme's font scale, and a full line ("tok/s per lane ·
              // 24 lane samples + 137 observations · knee at 4 · 3h ago") is 70+.
              // ElideRight cut the right half, which is precisely where the knee
              // and the age live, so the staleness warning this line exists to
              // give was never on screen. Wrapping is safe for the card's height
              // because contentItem's implicitHeight derives from this item's
              // height, so the card grows to fit.
              wrapMode: Text.WordWrap
              // Provenance is printed because the curve is a blend of a gated
              // sweep and inferred real traffic — a reader is entitled to know
              // which of the two is carrying a given lane.
              text: root.speedCurve.present
                    // "lane samples", not "measurements": field 3 counts
                    // lane-runs, so a single 8-lane batch contributes 8 to it.
                    // A reader comparing two models' cards would otherwise be
                    // comparing lane-runs and calling them sweeps.
                    ? "tok/s per lane · " + root.speedCurve.nSweep
                      + " lane samples + " + root.speedCurve.nObs
                      + " observations"
                      + (root.speedCurve.knee > 0
                         ? " · knee at " + root.speedCurve.knee
                           + (root.speedCurve.kneeSrc === "passive" ? " (passive)"
                             : root.speedCurve.kneeSrc === "sweep" ? " (swept)"
                             : "")
                         : "")
                      + root.curveAge(root.speedCurve.stamp)
                    : (root.curveRejectedName !== ""
                       ? "curve file names " + root.curveRejectedName
                         + " — not this model; re-run omabench.py sweep"
                       : "speed curve: none for this model yet — run omabench.py "
                         + "sweep, or let watch-mode collect real traffic")
              color: Commons.Color.tooltip.text
              opacity: root.speedCurve.present ? 0.75 : 0.5
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
            }

            // NOT a Row. A Row repositions its children and overwrites any x
            // you set on them, which would pin dots at 1,2,3… instead of their
            // real lane count. Absolute positioning in a plain Item is the only
            // way a sparse ladder (lanes 1,4,8) plots at its true lanes.
            Item {
              id: curvePlot
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.top: curveCaption.bottom
              anchors.topMargin: Style.space(4)   // matches the +Style.space(4) in height
              height: speedCurveChart.plotH

              // The floor. Without a baseline the marks float and there is no
              // visual zero, so "half as high" carries no meaning. Anchored to
              // nothing and positioned by coordinate, like everything else here.
              Rectangle {
                x: speedCurveChart.plotInset
                y: curvePlot.height - 1
                width: curvePlot.width - 2 * speedCurveChart.plotInset
                height: 1
                color: root.barForeground
                opacity: 0.22
              }

              Text {
                // The scale's zero, so the baseline is a value and not
                // decoration. The top of the range is the peak point's own
                // number, printed beside it by the delegate below.
                text: "0"
                color: root.barForeground
                opacity: 0.45
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                x: 0
                y: curvePlot.height - height
              }

              Repeater {
                model: root.speedCurve.pts.length
                delegate: Item {
                  id: curvePoint
                  required property int index
                  readonly property var pd: index < root.speedCurve.pts.length
                                            ? root.speedCurve.pts[index] : null
                  readonly property bool ok: pd !== null && isFinite(pd.lane)
                                             && pd.lane >= 1 && pd.lane <= speedCurveChart.lanesMax
                                             && isFinite(pd.rate) && pd.rate > 0
                  width: 12; height: 12
                  visible: ok
                  // No anchors on this item: x/y are assigned directly, and an
                  // item with anchors whose x/y bind to something else is a Qt
                  // runtime error, not a warning you can ignore.
                  x: Math.round(speedCurveChart.plotInset
                                + speedCurveChart.laneStep * ((ok ? pd.lane : 1) - 1)
                                - width / 2)
                  y: root.curveMarkY(ok ? pd.rate : 0, speedCurveChart.plotHead,
                                     speedCurveChart.plotFloor,
                                     speedCurveChart.peak) - height / 2

                  // One source for the cumulative series' displacement from this
                  // lane's own per-lane dot. The ring AND its number read this,
                  // so a number can never sit next to the wrong mark.
                  readonly property bool cumShown: ok && pd !== null
                                                   && isFinite(pd.cum)
                                                   && pd.cum > pd.rate * 1.02
                  readonly property int cumOffset: cumShown
                      ? Math.round(speedCurveChart.vSpan
                                   * (pd.rate - pd.cum) / speedCurveChart.peak)
                      : 0
                  // The knee is a LANE COUNT, not a point on either series: it
                  // says "past here, adding lanes stops paying", which is a
                  // statement about aggregate throughput, so the MARK rides the
                  // cumulative ring. On the per-lane dot it asserted a knee on a
                  // series that falls monotonically with lanes and has no knee to
                  // find. Kept for the record: omabench's knee() finds the
                  // largest lane count whose per-lane median is still >= 50% of
                  // the solo lane, so the NUMBER is computed as a latency ratio
                  // while the MARK is an aggregate statement. Same x, two
                  // different quantities — see the note beside kneeColor.
                  readonly property bool isKnee: ok && root.speedCurve.knee > 0
                                                 && pd.lane === root.speedCurve.knee

                  // per-lane tok/s — the number that pays your latency bill.
                  // Dimmed past the knee so the recommended range is visible,
                  // but never marked for it: the knee is not a property of this
                  // series.
                  Rectangle {
                    anchors.centerIn: parent
                    width: 7
                    height: width; radius: width / 2
                    color: root.barForeground
                    opacity: (root.speedCurve.knee > 0 && curvePoint.ok
                              && curvePoint.pd
                              && curvePoint.pd.lane > root.speedCurve.knee) ? 0.4 : 0.95
                  }

                  // cumulative tok/s — the ceiling the card is actually at, and
                  // the series the knee belongs to. The knee ring takes the
                  // literal kneeColor (its definition says why no palette role
                  // here will do) and grows 11 -> 15 with a 2px border, so the
                  // mark survives a monochrome theme.
                  // `|| isKnee` on visibility is load-bearing: cumShown needs
                  // cum > rate*1.02, and at lane 1 cum == rate, so a knee of 1
                  // ("run one lane, that is the whole curve") would otherwise
                  // have had no glyph to carry the mark at all. cumOffset is 0 in
                  // exactly that case, so the ring lands concentric with the dot.
                  // anchors.centerIn + verticalCenterOffset. The offset is a
                  // pure difference of two values through the same linear map, so
                  // the base terms of the dot's own y cancel:
                  //   yCum - yRate = vSpan*(rate-peak)/peak - vSpan*(cum-peak)/peak
                  //                        = vSpan*(rate-cum)/peak
                  // vSpan, not curvePlot.height, because that is the pixel span
                  // curveMarkY actually maps values onto. Never "simplify" this
                  // back to a direct y: the dot above already anchors to centerIn,
                  // and a direct y on an anchored item is the bug class Qt refuses
                  // to render.
                  Rectangle {
                    visible: curvePoint.cumShown || curvePoint.isKnee
                    anchors.centerIn: parent
                    anchors.verticalCenterOffset: curvePoint.cumOffset
                    width: curvePoint.isKnee ? 15 : 11
                    height: width; radius: width / 2
                    color: "transparent"
                    border.width: curvePoint.isKnee ? 2 : 1
                    border.color: curvePoint.isKnee ? speedCurveChart.kneeColor
                                                    : root.barForeground
                    opacity: curvePoint.isKnee ? 0.95 : 0.45
                  }

                  // The cumulative number, same side rule as the per-lane one so
                  // the two series read as columns. Dimmer than the per-lane
                  // value on purpose: the number that pays your latency bill is
                  // the per-lane one, and a card where both numbers shout gives
                  // the eye nothing to rank.
                  Text {
                    readonly property bool fitsRight: curvePoint.ok
                        && (!curvePoint.pd || !isFinite(curvePoint.pd.lane)
                            || curvePoint.pd.lane < speedCurveChart.lanesMax)
                    visible: curvePoint.cumShown && speedCurveChart.laneStep >= 26
                    text: "" + Math.round(curvePoint.pd ? curvePoint.pd.cum : 0)
                    color: root.barForeground
                    opacity: 0.55
                    font.family: Style.font.family
                    font.pixelSize: Style.font.bodySmall
                    x: fitsRight ? (curvePoint.width / 2 + 6)
                                 : (curvePoint.width / 2 - width - 6)
                    y: curvePoint.height / 2 - height / 2 + curvePoint.cumOffset
                  }

                  // The number each mark stands for. "The graph shows nothing"
                  // was the complaint at two honest data points, and the marks
                  // were not the problem — no text on the card ever said 311 or
                  // 147, so there was nothing to read. Placed to the RIGHT of its
                  // dot (the cumulative ring rides above the dot, so the two
                  // never stack), flipped left for the last lane so the card's
                  // edge cannot eat it. The offset runs from the dot's CENTRE to
                  // the label's NEAR EDGE; an earlier version centred the text on
                  // the delegate's right edge, and a 3-digit label then started
                  // inside the 12 px delegate with the dot painted over its
                  // leading digit — "311" read as "11". Pure x/y: this delegate
                  // positions by coordinate, and an item carrying both anchors
                  // and a bound x renders as nothing at all.
                  Text {
                    readonly property bool fitsRight: curvePoint.ok
                        && (!curvePoint.pd || !isFinite(curvePoint.pd.lane)
                            || curvePoint.pd.lane < speedCurveChart.lanesMax)
                    visible: curvePoint.ok && speedCurveChart.laneStep >= 26
                    text: "" + Math.round(curvePoint.pd ? curvePoint.pd.rate : 0)
                    color: root.barForeground
                    opacity: 0.8
                    font.family: Style.font.family
                    font.pixelSize: Style.font.bodySmall
                    x: fitsRight ? (curvePoint.width / 2 + 6)
                                 : (curvePoint.width / 2 - width - 6)
                    y: curvePoint.height / 2 - height / 2
                  }
                }
              }
            }

            // Lane numbers, so the x axis states what its positions mean. Each
            // one is centred on the same expression its dot uses (minus the dot's
            // width instead of the marker's), because putting these in a Row
            // would space them 1,2,3 pixels apart rather than at their lanes.
            Repeater {
              model: speedCurveChart.lanesMax
              delegate: Text {
                required property int index
                readonly property int lane: index + 1
                text: "" + lane
                color: root.barForeground
                opacity: root.speedCurve.present ? 0.55 : 0.35
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                x: Math.round(speedCurveChart.plotInset
                              + speedCurveChart.laneStep * (lane - 1)
                              - implicitWidth / 2)
                y: curvePlot.y + curvePlot.height + 2
              }
            }

            // Which boots the foreign lanes were measured on. A bracket under
            // just those lanes, because the fact worth stating is not "some of
            // this is elsewhere" but "lanes 3 and 4 are from a 262144x2 boot".
            // The first attempt at this was an 8.5 px dagger on the lane number:
            // in a 3x crop of the rendered card the axis digits came back with no
            // mark on them at all. Evidence that cannot be seen asserts nothing,
            // so it got a row of its own and the card pays 24 px for it.
            Item {
              id: curveProv
              visible: speedCurveChart.anyForeign && root.speedCurve.present
              x: 0
              y: curvePlot.y + curvePlot.height + 2 + speedCurveChart.axisRowH
              width: speedCurveChart.width
              height: speedCurveChart.provRowH
              readonly property real half: speedCurveChart.laneStep / 2
              readonly property real x1: Math.max(
                  0, speedCurveChart.plotInset
                  + speedCurveChart.laneStep
                    * (speedCurveChart.firstForeignLane - 1) - half)
              readonly property real x2: Math.min(
                  width, speedCurveChart.plotInset
                  + speedCurveChart.laneStep
                    * (speedCurveChart.lastForeignLane - 1) + half)

              Rectangle {
                x: curveProv.x1; y: 0
                width: Math.max(0, curveProv.x2 - curveProv.x1); height: 1
                color: root.barForeground; opacity: 0.45
              }
              Rectangle {
                x: curveProv.x1; y: 0; width: 1; height: 4
                color: root.barForeground; opacity: 0.45
              }
              Rectangle {
                x: Math.max(0, curveProv.x2 - 1); y: 0; width: 1; height: 4
                color: root.barForeground; opacity: 0.45
              }
              Text {
                x: Math.max(0, Math.round((curveProv.x1 + curveProv.x2) / 2
                                          - implicitWidth / 2))
                y: 6
                text: speedCurveChart.foreignSigs + " boot"
                color: root.barForeground
                opacity: 0.55
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
              }
            }

            // Which mark is which. The filled dot and the hollow ring sit at
            // different heights for the same lane, and nothing on the card used
            // to say that one is per-lane throughput and the other is the
            // aggregate, which is the difference between "147 tok/s each" and
            // "294 tok/s total" — the two numbers most likely to be misread.
            Row {
              id: curveLegend
              x: 0
              y: curvePlot.y + curvePlot.height + 2 + speedCurveChart.axisRowH
                 + speedCurveChart.provRowH
              spacing: Style.space(3)
              visible: root.speedCurve.present

              Rectangle {
                anchors.verticalCenter: parent.verticalCenter
                width: 7; height: 7; radius: 3.5
                color: root.barForeground
                opacity: 0.95
              }
              Text {
                anchors.verticalCenter: parent.verticalCenter
                text: "per lane"
                color: root.barForeground
                opacity: 0.6
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
              }
              Rectangle {
                anchors.verticalCenter: parent.verticalCenter
                width: 9; height: 9; radius: 4.5
                color: "transparent"
                border.width: 1
                border.color: root.barForeground
                opacity: 0.45
              }
              Text {
                anchors.verticalCenter: parent.verticalCenter
                text: "total"
                color: root.barForeground
                opacity: 0.6
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
              }
              // Conditional because a card with no knee has no orange mark to
              // explain, and an entry for a mark that never appears is a lie of
              // its own. It used to be conditional for a different reason
              // entirely ("passive traffic cannot produce one"); Salt ruled
              // otherwise on 2026-12-06 and omabench now derives the knee from
              // lanes backed by enough real traffic, so this entry can appear
              // with no sweep having ever run, and the caption says "(passive)"
              // when it does.
              Rectangle {
                visible: root.speedCurve.knee > 0
                anchors.verticalCenter: parent.verticalCenter
                // Hollow, because that is what a knee looks like on the chart
                // now: a ring on the cumulative series, not a filled dot. The
                // shape carries "which series" and the colour carries "knee",
                // so the label stays one word.
                width: 11; height: 11; radius: 5.5
                color: "transparent"
                border.width: 2
                border.color: speedCurveChart.kneeColor
                opacity: 0.95
              }
              Text {
                visible: root.speedCurve.knee > 0
                anchors.verticalCenter: parent.verticalCenter
                text: "knee"
                color: root.barForeground
                opacity: 0.6
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
              }
            }
          }
        }
        // ---- note line -------------------------------------------------------
        // ONE slot, priority-ordered: dead server > cardmode's live WAIT >
        // control-op note > model switch > generic control op > cardmode's
        // last note. The old layout gave each of these its own conditional
        // text, so the panel height jumped between states and two could
        // compete for attention.
        Text {
          readonly property bool cardmodeTalking: (s.cardmodeSwitching === "true") || s.modeSwitchRunning
                   || String(s.cardmodePhase || "") !== ""
                   || /blocked|aborted|failed|unloaded|timed out/.test(String(s.cardmodeNote || ""))
          readonly property string note: s.serviceFailed === true
              ? "llama-server died (" + (s.serviceExit || "?") + ") — nothing restarts it, press Start"
              // cardmode's live WAIT beats everything historical: "waiting:
              // drain 2 in flight" is what is true right now — a stale
              // control-op statusNote used to mask the reconciler's phase
              // forever. Its own last note is history too.
              : String(s.cardmodePhase || "") !== "" ? s.cardmodePhase
              : !!s.statusNote ? s.statusNote
              : s.lanesSwitching
              ? "Reloading " + (Number(s.laneTarget) > 0 ? s.laneTarget + " lanes…" : "lanes…")
              : s.modelSwitching
              ? "Reloading " + (s.currentModel ? String(s.currentModel).split("/").pop() : "…")
              : s.controlRunning ? "Working…"
              : cardmodeTalking
              ? (s.cardmodeNote || (s.modeSwitchRunning ? "asking cardmode to switch…" : ""))
              : ""
          visible: note !== ""
          width: parent.width
          wrapMode: Text.WordWrap
          text: note
          // Urgent only for the branch that actually rendered: a live phase
          // line on top of a lingering statusNote is a wait, not an error.
          color: (s.serviceFailed === true
                  || (!!s.statusNote && String(s.cardmodePhase || "") === ""))
                 ? (s.urgentColor || root.barForeground)
                 : (s.statusColor || root.barForeground)
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }

        // ---- controls --------------------------------------------------------
        // Start and Stop are mutually exclusive, so one state-aware button sits
        // beside Restart. Keeps engine lifecycle a clean 2-up row distinct from
        // the 3-up service toggles below.
        Row {
          width: parent.width
          spacing: Style.spacing.controlGap

          Button {
            text: s.serviceActive ? "Stop" : "Start"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            enabled: s.cardmodeSwitching !== "true" && !s.controlRunning
                     && !s.modeSwitchRunning && (s.serviceActive || s.status !== "ok")
            onClicked: s.serverControl(s.serviceActive ? "stop" : "start")
          }
          Button {
            text: "Restart"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            enabled: s.serviceActive && s.cardmodeSwitching !== "true"
                     && !s.controlRunning && !s.modeSwitchRunning
            onClicked: s.serverControl("restart")
          }
        }

        // tiny-voca TTS on the CPU (:8880) — its own row because it's
        // a separate service with its own lifecycle, not a llama-server
        // control. 18 MB CPU model: starts instantly, always resident.
        Row {
          width: parent.width
          spacing: Style.spacing.controlGap

          // Smart mode: cardmode's arbiter flag. On = the gate holds comfy
          // prompts until the card is handed over and gen-mode idles back to
          // llm; off = prompts pass straight through and the idle revert
          // stands down. Residency is still llama-server's job (Stop).
          Button {
            text: s.smart === "on" ? "Smart: on" : "Smart: off"
            leftAlign: true
            width: (parent.width - parent.spacing * 2) / 3
            selected: s.smart === "on"
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            enabled: !!s.smartToggle && !s.smartToggleRunning
            onClicked: s.smartToggle()
          }

          Button {
            text: s.comfy === "on" ? "Comfy: on" : "Comfy: off"
            leftAlign: true
            // Third of the row minus the two gaps: `parent.width` here made the
            // row twice the panel wide and painted this pair past the card edge.
            width: (parent.width - parent.spacing * 2) / 3
            selected: s.comfy === "on"
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            enabled: !!s.comfyToggle && !s.comfyToggleRunning
            onClicked: s.comfyToggle()
          }

          Button {
            text: s.tts === "on" ? "TTS: on" : "TTS: off"
            leftAlign: true
            // Same third-of-row width as its siblings: half-the-row made this
            // row wider than the panel and painted this button past the card
            // edge (the same pitfall the Comfy comment above records).
            width: (parent.width - parent.spacing * 2) / 3
            selected: s.tts === "on"
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            enabled: !!s.ttsToggle && !s.ttsToggleRunning
            onClicked: s.ttsToggle()
          }
        }

        // Config entry is the header's ⚙ now; the bottom gear row is gone.
      }

      // cardmode config overlay (the gear's view). A sibling of `content`, so
      // it lands in the same contentHolder; contentHeight binds to its implicit
      // height while open. Declared after `content`, so it paints on top.
      Column {
        id: configColumn
        width: parent.width
        spacing: Style.spacing.controlGap
        visible: root.configOpen

        // ---- header -------------------------------------------------------
        Row {
          width: parent.width
          spacing: Style.space(8)
          Text {
            id: cfgTitleText
            text: "cardmode config"
            color: root.barForeground
            font.family: Style.font.family
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          // Pushes the ✕ to the right edge. A Row has no fillWidth, so the
          // spacer is computed from what the header's other items take.
          Item {
            width: Math.max(0, parent.width - cfgTitleText.implicitWidth
                                  - closeCross.width
                                  - parent.spacing * 2)
            height: 1
          }
          // Close affordance. Discard/Done sit at the foot of a column that is
          // taller than the panel, so the view needs an exit at the top too.
          // Discards, same as Escape / clicking the bar button away.
          Rectangle {
            id: closeCross
            width: Style.space(18)
            height: Style.space(18)
            anchors.verticalCenter: parent.verticalCenter
            radius: Math.min(4, Style.cornerRadius)
            color: configCloseArea.containsMouse
                   ? Style.hoverFillFor(root.barForeground, Color.accent)
                   : "transparent"

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: "✕"
              color: Qt.darker(root.barForeground, 1.4)
              font.family: root.bar && root.bar.fontFamily ? root.bar.fontFamily : Style.font.family
              font.pixelSize: Style.font.bodySmall
            }

            MouseArea {
              id: configCloseArea
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.closeConfig()
            }
          }
        }

        // ---- config tabs: Modes | Clients ---------------------------------
        Row {
          width: parent.width
          spacing: Style.spacing.controlGap
          Button {
            text: "Modes"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            selected: root.configTab === "modes"
            foreground: root.barForeground
            onClicked: root.configTab = "modes"
          }
          Button {
            text: "Clients"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            selected: root.configTab === "clients"
            foreground: root.barForeground
            onClicked: root.configTab = "clients"
          }
        }

        // ---- Modes tab ----------------------------------------------------
        Column {
          width: parent.width
          spacing: Style.spacing.controlGap
          visible: root.configTab === "modes"

          NumberField {
            width: parent.width
            label: "Idle timer (min, gen -> llm)"
            from: 1
            to: 1440
            stepSize: 5
            value: root.cIdle
            onModified: function(v) { root.cIdle = v }
          }

          // ---- LLM mode: Model + Lanes on one row -------------------------
          Text {
            width: parent.width
            text: root.modeLaneInfo("llm").resident ? "LLM mode · active" : "LLM mode"
            color: root.barForeground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }
          Row {
            width: parent.width
            spacing: Style.spacing.controlGap
            SearchableDropdown {
              id: configPresetLlm
              width: parent.width - configLanesLlm.width - parent.spacing
              label: "Model"
              value: root.cLlmPreset
              options: s.modelOptions || []
              triggerLabel: root.cLlmPreset ? "" : "Select LLM model"
              onChanged: function(v) { root.cLlmPreset = v }
              Connections {
                target: root
                function onCLlmPresetChanged() { configPresetLlm.value = root.cLlmPreset }
              }
            }
            SearchableDropdown {
              id: configLanesLlm
              width: Math.round(parent.width * 0.27)
              anchors.bottom: parent.bottom
              label: "Lanes"
              value: root.cLlmLanes
              options: root.modeLaneOptions("llm")
              triggerLabel: root.cLlmLanes === "" ? "—" : ""
              onChanged: function(v) { root.setModeLaneVal("llm", v) }
              Connections {
                target: root
                function onCLlmLanesChanged() { configLanesLlm.value = root.cLlmLanes }
              }
            }
          }

          // ---- Gen mode: Model + Lanes on one row -------------------------
          Item { width: 1; height: Style.space(2) }
          Text {
            width: parent.width
            text: root.modeLaneInfo("gen").resident ? "Gen mode · active" : "Gen mode"
            color: root.barForeground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }
          Row {
            width: parent.width
            spacing: Style.spacing.controlGap
            SearchableDropdown {
              id: configPresetGen
              width: parent.width - configLanesGen.width - parent.spacing
              label: "Model"
              value: root.cGenPreset
              options: s.modelOptions || []
              triggerLabel: root.cGenPreset ? "" : "Select gen model"
              onChanged: function(v) { root.cGenPreset = v }
              Connections {
                target: root
                function onCGenPresetChanged() { configPresetGen.value = root.cGenPreset }
              }
            }
            SearchableDropdown {
              id: configLanesGen
              width: Math.round(parent.width * 0.27)
              anchors.bottom: parent.bottom
              label: "Lanes"
              value: root.cGenLanes
              options: root.modeLaneOptions("gen")
              triggerLabel: root.cGenLanes === "" ? "—" : ""
              onChanged: function(v) { root.setModeLaneVal("gen", v) }
              Connections {
                target: root
                function onCGenLanesChanged() { configLanesGen.value = root.cGenLanes }
              }
            }
          }
        }

        // ---- Clients tab (LLM door + per-client lane limits) --------------
        Column {
          width: parent.width
          spacing: Style.spacing.controlGap
          visible: root.configTab === "clients"

          Row {
            width: parent.width
            spacing: Style.space(6)
            Button {
              id: doorBtn
              text: root.doorState === "on" ? "Door: on" : "Door: off"
              leftAlign: true
              selected: root.doorState === "on"
              foreground: root.barForeground
              enabled: !doorProc.running
              opacity: enabled ? 1.0 : 0.35
              onClicked: root.toggleDoor()
            }
          }
        Text {
          width: parent.width
          visible: root.doorState !== "on"
          wrapMode: Text.WordWrap
          text: "Door off — external clients reach the server past the limits. Enable flips the :6969 door on (refuses while a backend is still published wide; restart it first)."
          color: root.barForeground
          opacity: 0.45
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }
        NumberField {
          width: parent.width
          label: "Default lanes for new clients (0 = unlimited)"
          from: 0
          to: 8
          value: root.cDefaultLimit
          onModified: function(v) {
            root.cDefaultEdited = true
            root.cDefaultLimit = v
          }
        }
        // Scrollable when the client list outgrows the panel: capped height,
        // wheel/drag only when it actually overflows.
        Flickable {
          width: parent.width
          height: Math.min(rowsColumn.height, 280)
          clip: true
          interactive: contentHeight > height
          boundsBehavior: Flickable.StopAtBounds
          contentHeight: rowsColumn.height
          Column {
            id: rowsColumn
            width: parent.width
            spacing: Style.space(4)
            Repeater {
            model: root.limitRows
            // Active client = a request in flight right now (through the door
            // or direct past it). The row carries a hover-style fill so a
            // busy client reads at a glance.
            Rectangle {
              width: parent.width
              height: rowBody.height + Style.space(8)
              radius: Math.min(4, Style.cornerRadius)
              // Active = a request in flight right now (through the door or
              // direct past it): selected-strength fill (hover is only 8%
              // alpha — invisible) + a leading dot, readable at a glance.
              color: (modelData.live > 0 || modelData.direct > 0)
                     ? Style.selectedFillFor(root.barForeground, Color.accent)
                     : "transparent"
              Column {
                id: rowBody
                x: Style.space(6)
                width: parent.width - Style.space(12)
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(2)
                Row {
                  width: parent.width
                  spacing: Style.space(6)
                  TextField {
                    id: nameField
                    // Device name, optional. Focus-loss or Enter commits it to
                    // the row; Save writes it (backend validates 1-24 chars).
                    width: Style.space(130)
                    verticalPadding: Style.space(2)
                    font.pixelSize: Style.font.bodySmall
                    text: modelData.name || ""
                    placeholderText: "name"
                    maximumLength: 24
                    validator: RegularExpressionValidator { regularExpression: /[A-Za-z0-9 _-]{0,24}/ }
                    onEditingFinished: {
                      if (index >= 0 && index < root.limitRows.length) {
                        root.limitRows[index].name = text
                        root.limitRows[index].edited = true
                      }
                    }
                    // Track focus so the refresh timer can freeze while an
                    // edit is in flight (rebuilds kill the delegate and its
                    // uncommitted text). Flag also rides on the ROW OBJECT
                    // (same path onEditingFinished uses) so the merge keeps
                    // committed-but-unsaved edits across resamples.
                    onActiveFocusChanged: {
                      if (activeFocus) root.editingFields += 1
                      else root.editingFields = Math.max(0, root.editingFields - 1)
                      if (index >= 0 && index < root.limitRows.length)
                        root.limitRows[index].editing = activeFocus
                    }
                  }
                  Item {
                    width: Math.max(0, parent.width - nameField.width
                                          - limitField.width - parent.spacing * 2)
                    height: 1
                  }
                  NumberField {
                    id: limitField
                    from: 0
                    to: 8
                    stepSize: 1
                    value: modelData.limit
                    // Edits land on the row object; Save reads them. No binding
                    // notification needed — the list reloads after save anyway.
                    onModified: function(v) {
                      if (index >= 0 && index < root.limitRows.length) {
                        root.limitRows[index].limit = v
                        root.limitRows[index].edited = true
                      }
                    }
                  }
                }
                // Data line gets the FULL row width: ip + activity. The old
                // single-line row elided this to a few characters.
                Text {
                  width: parent.width
                  elide: Text.ElideMiddle
                  textFormat: Text.StyledText
                  text: (modelData.live > 0 || modelData.direct > 0
                         ? "<font color=\"" + Color.accent + "\">●</font>  "
                         : "")
                        + modelData.ip
                        + (modelData.hits > 0 ? "  ·  " + modelData.hits + " req" : "")
                        + (modelData.direct > 0 ? "  ·  direct" + (modelData.direct > 1 ? " ×" + modelData.direct : "") : "")
                        + (modelData.live > 0 ? "  ·  live" + (modelData.live > 1 ? " ×" + modelData.live : "") : "")
                  color: root.barForeground
                  opacity: (modelData.live > 0 || modelData.direct > 0) ? 1.0 : 0.6
                  font.family: Style.font.family
                  font.pixelSize: Style.font.bodySmall
                }
              }
            }
          }
        }
        }
        Text {
          width: parent.width
          visible: root.limitRows.some
                   && root.limitRows.some(function(r) { return (r.direct || 0) > 0 })
          wrapMode: Text.WordWrap
          text: "direct = connected past the door — limits apply once the :6969 door is on."
          color: root.barForeground
          opacity: 0.45
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }
        Text {
          width: parent.width
          visible: root.limitRows.length === 0
          wrapMode: Text.WordWrap
          text: "No clients yet — IPs appear here once a client connects to the LLM."
          color: root.barForeground
          opacity: 0.45
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
        }
        }

        // ---- save feedback ------------------------------------------------
        Text {
          width: parent.width
          visible: root.configBusy || !!root.configNote
          wrapMode: Text.WordWrap
          color: root.configNoteIsError
                 ? (s.urgentColor || root.barForeground)
                 : (s.statusColor || root.barForeground)
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          text: root.configBusy ? "Saving…" : root.configNote
        }

        // ---- footer -------------------------------------------------------
        // Save stays open so the "saved" / error note beneath is actually
        // seen; Close (or ✕ / Escape) leaves the view.
        Row {
          width: parent.width
          spacing: Style.spacing.controlGap
          Button {
            text: "Close"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            foreground: root.barForeground
            opacity: enabled ? 1.0 : 0.35
            onClicked: root.closeConfig()
          }
          Button {
            text: "Save"
            leftAlign: true
            width: (parent.width - parent.spacing) / 2
            foreground: root.barForeground
            enabled: !root.configBusy
            opacity: enabled ? 1.0 : 0.35
            onClicked: root.saveConfig()
          }
        }
      }
    }
  }

  // ---- config processes -----------------------------------------------------
  // Sparkline source: monitor.sh appends "epoch tps tokens" per completed run.
  // Tail is capped at 40 points, matching the chart's fixed capacity.
  Process {
    id: historyProc
    command: ["sh", "-c", "tail -n 40 \"$HOME/.config/llama-server/.tps_history\" 2>/dev/null || true"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var out = []
        var lines = String(text || "").split("\n")
        for (var i = 0; i < lines.length; i++) {
          var f = lines[i].trim().split(/\s+/)
          if (f.length >= 2) {
            var v = parseFloat(f[1])
            if (isFinite(v) && v > 0) out.push(v)
          }
        }
        root.tpsHistory = out.slice(-40)
      }
    }
  }

  Process {
    id: curveProc
    // command is read when running flips to true, and root.curveSlugNow is
    // assigned immediately before that flip in loadCurve().
    property string slugArg: root.curveSlugNow
    // Captured when the process is started, never rebound; see loadCurve().
    property string startedSlug: ""
    command: ["sh", "-c", "tail -n 1 \"$HOME/.config/llama-server/curves/"
              + slugArg + ".txt\" 2>/dev/null || true"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        // A tail started for the previous resident model must not paint this
        // model's slot -- and the payload already on screen belongs to that old
        // tail too. Returning without clearing it left the previous model's
        // tok/s, knee and counts plotted under the NEW model's row for up to one
        // 2s tick: the same wrong attribution this guard exists to prevent, just
        // arriving from the other direction.
        if (curveProc.startedSlug !== root.curveSlugNow) {
          root.speedCurve = ({present: false, name: curveProc.startedSlug,
                              knee: 0, nSweep: 0, nObs: 0, pts: [], stamp: 0})
          return
        }
        var line = String(text || "").trim()
        if (line === "") {
          root.speedCurve = ({present: false, name: root.curveSlugNow,
                              knee: 0, nSweep: 0, nObs: 0, pts: []})
          return
        }
        // fields: name | stamp | knee | "n_sweep n_obs" | "lane rate cum" [ | … ]
        var f = line.split("|")
        // Reject a curve file whose embedded name does not match the file it is
        // stored in: a manual copy or rename, a hand-edit, a non-omabench writer,
        // or a pre-7519659 file whose unsanitised name carried a "|". The
        // exporter derives the filename and field 0 from the same string
        // (omabench.py: export_curve -> slug(model_name) + ".txt" and curve_line
        // (model_name, ...)), so this comparison is true for every file omabench
        // itself writes and cannot fire on one.
        //
        // It therefore does NOT solve the basename-collision case: two models
        // chosen by PATH whose files share a basename carry the IDENTICAL name
        // string, their slugs are equal, and the last writer wins the one shared
        // file. Real cross-model safety needs a discriminator the file name
        // throws away (boot shape, or the full model path) inside the line, and
        // that is a format change on both sides, deliberately not attempted in a
        // pass where nothing can be rendered to check it.
        if (root.curveSlug(root.canonicalModelName(f[0] || "")) !== root.curveSlugNow) {
          // A rejection has to look different from an un-swept model, or a false
          // positive here is indistinguishable from "go run sweep" forever, with
          // no error anywhere. The name is kept for the caption and the console.
          root.curveRejectedName = f[0] || "(unnamed)"
          console.warn("omallama curve: " + root.curveSlugNow + ".txt contains a "
                       + "curve for " + root.curveRejectedName
                       + "; refusing to display it as this model's")
          root.speedCurve = ({present: false, name: f[0] || "",
                              knee: 0, nSweep: 0, nObs: 0, pts: [], stamp: 0})
          return
        }
        root.curveRejectedName = ""
        var pts = []
        for (var i = 4; i < f.length; i++) {
          var t = f[i].trim().split(/\s+/)
          if (t.length < 3) continue
          var ln = parseFloat(t[0]), rt = parseFloat(t[1]), cm = parseFloat(t[2])
          // Field 3 of a point (the fourth token) names the boot shape(s) the
          // evidence came from — "262144x4", or "262144x2+262144x4" when that
          // lane was sampled on both. "-" means the producer did not record it.
          // Appended after the three fields the card has always read, so an
          // older panel draws an identical curve.
          var sh = []
          if (t.length > 3 && t[3] && t[3] !== "-")
            sh = t[3].split("+")
          if (isFinite(ln) && ln > 0 && isFinite(rt) && rt > 0)
            pts.push({lane: ln, rate: rt, cum: isFinite(cm) && cm > 0 ? cm : rt,
                      shapes: sh})
        }
        // field 3 is "n_sweep n_obs" (blended-curve provenance); points
        // begin at field 4.
        var nc = String(f[3] || "0 0").trim().split(/\s+/)
        var kraw = String(f[2] || "").trim()
        root.speedCurve = ({present: pts.length > 0, name: f[0] || "",
                            knee: parseInt(kraw || "0", 10) || 0,
                            // The producers suffix the knee field with the kind of
                            // evidence behind it: "s" = a sweep measured that lane,
                            // "p" = passive observations only (omabench
                            // MIN_OBS_FOR_KNEE is the floor). parseInt above stops
                            // at the letter, so an older card still marks the right
                            // lane; this card can additionally say what the number
                            // rests on. No suffix (an older producer) stays mute
                            // rather than guessing which evidence it was.
                            kneeSrc: (kraw.slice(-1) === "p" ? "passive"
                                       : (kraw.slice(-1) === "s" ? "sweep" : "")),
                            nSweep: parseInt(nc[0] || "0", 10) || 0,
                            nObs: parseInt(nc[1] || "0", 10) || 0, pts: pts,
                            // Field 1 has always carried the export timestamp and
                            // was thrown away. The writers now decline to refresh
                            // this file when they have nothing valid to say, which
                            // means what is on disk can be older than it looks.
                            stamp: parseInt(f[1] || "0", 10) || 0})
      }
    }
  }

  Process {
    id: curveRefreshProc
    // `curve --refresh` is read-only against the engine (GET /metrics +
    // /props) and refuses to blank the file when it has nothing valid to
    // say, so a failed or refused refresh costs the chart nothing: the
    // previous line stands and the 2s tail keeps showing it. Stderr carries
    // the tool's notes (pooled boot shapes, withheld untagged rows); they
    // go to the console rather than the card, which has one field per
    // thing it can draw.
    command: ["python3", s.pluginDir + "/omabench.py", "curve", "--refresh"]
    stdout: StdioCollector { id: curveRefreshOut; waitForEnd: true }
    stderr: StdioCollector { id: curveRefreshErr; waitForEnd: true }
    onExited: function(code) {
      var err = String((curveRefreshErr.text || "")).trim()
      if (err !== "") console.log("omallama curve refresh: " + err)
      if (code !== 0) {
        // Exit 2 = refusal (backend/name/slots), 3 = nothing valid to ship.
        // Neither touched the file; say so and leave the chart as it was.
        console.warn("omallama curve refresh refused (exit " + code + ") — "
                     + "existing curve file untouched")
        return
      }
      // The file just changed under the tail: re-read it now so the first
      // paint shows the refreshed curve instead of waiting for the next
      // 2s tick. loadCurve() re-tails only when no tail is running, which
      // is the case here — the open() tail finished long ago.
      root.loadCurve()
    }
  }

  // Refresh while the panel is open, so a run finishing behind it appears
  // without closing and reopening. 2s: the client rows' live highlight is
  // only honest if it tracks requests as they start and end.
  // root.opened, NOT root.visible: the hosting Loader (BarWidget) is
  // visible:false and propagates that to the loaded item forever, so a
  // visible-based running condition never fired at all.
  Timer {
    interval: 2000
    repeat: true
    // Frozen while any row field holds focus: a tick would replace the row
    // model, destroying the focused delegate and its uncommitted text.
    running: root.opened && root.editingFields === 0
    onTriggered: {
      root.loadHistory()
      root.loadCurve()
      // Limits rows too while the config view is open: the live/direct
      // highlight is only honest if the rows re-sample while you watch.
      if (root.configOpen) root.loadLimits()
    }
  }

  Process {
    id: doorProc
    stderr: StdioCollector { id: doorErr; waitForEnd: true }
    stdout: StdioCollector { id: doorOut; waitForEnd: true }
    onExited: function(code) {
      var err = String((doorErr.text || "")).trim()
      var out = String((doorOut.text || "")).trim()
      // enable can legitimately refuse (port still held by a wide-published
      // backend) — its stderr is the instruction, so it wins the note.
      root.configNoteIsError = (code !== 0)
      root.configNote = code !== 0 ? (err !== "" ? err : "door toggle failed (exit " + code + ")")
                                   : (out !== "" ? out : "door updated")
      root.loadLimits()
    }
  }

  Process {
    id: limitsListProc
    command: ["bash", s.pluginDir + "/llmlimits.sh", "list"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var o = JSON.parse(String(text || "{}"))
          root.doorState = o.door === "on" ? "on" : "off"
          // Merge, don't clobber: a row the operator edited but hasn't
          // saved keeps its limit/name across resamples — the refresh would
          // otherwise silently reset an in-progress edit to the saved state.
          // UNCOMMITTED text is protected elsewhere (the timer freezes while
          // a field is focused); a row whose delegate is being torn down
          // cannot be merged around, so never rebuild mid-focus. The flags
          // live on the row objects (root.limitRows[index]), because that
          // is the array this merge reads — modelData may be a copy.
          var edited = {}
          root.limitRows.forEach(function(r) { if (r.edited || r.editing === true) edited[r.ip] = r })
          root.limitRows = (o.rows || []).map(function(r) {
            var e = edited[r.ip]
            if (e) {
              r.limit = e.limit; r.name = e.name; r.edited = e.edited
              r.editing = e.editing
            }
            return r
          })
          if (!root.cDefaultEdited) root.cDefaultLimit = root.intOf(o.default, 0)
        } catch (e) {
          root.configNoteIsError = true
          root.configNote = "could not read client limits"
        }
      }
    }
  }

  Process {
    id: limitsSaveProc
    stderr: StdioCollector { id: limitsSaveErr; waitForEnd: true }
    stdout: StdioCollector { id: limitsSaveOut; waitForEnd: true }
    onExited: function(code) {
      var err = String((limitsSaveErr.text || "")).trim()
      // A real failure must win the note over the plain "saved" the cardmode
      // save may have written; stderr on success (e.g. "proxy down, limits
      // take effect on start") is still worth showing.
      if (code !== 0) {
        root._limitsSaveErr = err !== "" ? err : "limits save failed (exit " + code + ")"
      } else {
        if (err !== "") root._limitsSaveWarn = err
        // State now matches what was on screen: drop the edit guards so the
        // reload reflects reality (and later out-of-band changes show up).
        root.cDefaultEdited = false
        root.limitRows.forEach(function(r) { r.edited = false; r.editing = false })
        root.editingFields = 0
      }
      root.finishSave()
      root.loadLimits()
    }
  }

  Process {
    id: configShowProc
    command: ["bash", s.pluginDir + "/modesctl.sh", "show"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var o = JSON.parse(String(text || "{}"))
          root.cfg = o
          // Only the surviving knobs; assigning the removed ones would throw
          // here and land in the catch as a bogus read failure.
          root.cIdle = root.intOf(o.gen_idle_minutes, 30)
          root.cLlmPreset = root.presetOf("llm", "")
          root.cGenPreset = root.presetOf("gen", "")
        } catch (e) {
          root.configNoteIsError = true
          root.configNote = "could not read cardmode config"
        }
      }
    }
  }

  Process {
    id: configSaveProc
    stderr: StdioCollector { id: configSaveErr; waitForEnd: true }
    stdout: StdioCollector { id: configSaveOut; waitForEnd: true }
    onExited: function(code) {
      var out = String((configSaveOut.text || "")).trim()
      if (code === 0) {
        root.loadConfig()
        root.loadModeLanes()
      } else {
        var err = String((configSaveErr.text || "")).trim()
        root._configSaveErr = err !== "" ? err : (out !== "" ? out : "save failed (exit " + code + ")")
      }
      root.finishSave()
    }
  }

  // ---- per-mode lane shapes -------------------------------------------------
  Process {
    id: modeLanesProc
    command: ["bash", s.pluginDir + "/modelctl.sh", "mode-lanes"]
    stderr: StdioCollector { id: modeLanesErr; waitForEnd: true }
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        // TSV: mode \t lanes \t key \t preset \t resident
        var out = {}
        var lines = String(text || "").split("\n")
        for (var i = 0; i < lines.length; i++) {
          var f = lines[i].split("\t")
          if (f.length < 3 || f[0].trim() === "") continue
          out[f[0].trim()] = {
            lanes: (f[1] || "").trim(),
            key: (f[2] || "").trim(),
            preset: (f[3] || "").trim(),
            resident: (f[4] || "").trim() === "resident"
          }
        }
        if (Object.keys(out).length === 0) {
          var err = String((modeLanesErr.text || "")).trim()
          root.configNoteIsError = true
          root.configNote = "could not read lane shapes" + (err !== "" ? ": " + err : "")
          return
        }
        root.modeLanes = out
        root.cLlmLanes = out.llm ? String(out.llm.lanes || "") : ""
        root.cGenLanes = out.gen ? String(out.gen.lanes || "") : ""
      }
    }
  }
}
