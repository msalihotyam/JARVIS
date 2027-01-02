import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Effects

// FACESHELL2: the window shell. Three fixed states (ring, reader, full) whose rects come from
// Python (geometry.rect); no manual resizing; it hosts components and holds no conversation logic.
Window {
    id: win
    objectName: "faceWindow"
    readonly property var t: face.tokens
    readonly property var names: ["ring", "reader", "full"]
    readonly property int qtMax: 16777215
    readonly property int corner: t.radius_20
    readonly property int readerBar: t.size_reading_col_min
    // Astra 03: use the destination panel from the first frame; the panel that shrinks to the ring keeps its layout.
    readonly property bool full: (surface && shellState === "ring" ? lastPanel : shellState) === "full"
    readonly property bool wide: panel.width >= 1217
    readonly property bool compact: paneFits && panel.width < 1056
    readonly property bool railFits: panel.width > 800
    readonly property bool paneFits: panel.width >= 960
    readonly property int railWidth: !railFits ? Math.max(0, Math.min(272, panel.width - t.space_48))
        : wide ? Math.max(220, Math.min(300, Math.round(panel.width * 0.176))) : compact ? 180 : 204
    readonly property int paneWidth: !paneFits ? Math.max(0, Math.min(336, panel.width - t.space_48))
        : wide ? Math.max(300, Math.min(384, Math.round(panel.width * 0.23))) : compact ? 252 : 284
    readonly property int fullBar: 736
    readonly property int gutter: !full ? t.space_16 : wide
        ? Math.max(t.space_24, Math.min(76, Math.round(panel.width * 0.037)))
        : compact ? t.space_24 : t.space_28
    readonly property int bar: Math.max(0, Math.min(middle.width - 2 * gutter, full ? fullBar : readerBar))
    readonly property int barTop: t.space_8
    readonly property int barBottom: full ? t.space_22 : t.space_20
    property var rects: ({})
    property string shellState: "reader"
    property string lastPanel: "reader"
    // MOTIONWIN1: the state changes at once, the picture follows. The native window takes one rect that holds both
    // ends, p draws the panel inside it, and the native window takes its last rect: two native rects per change.
    property string morphWay: "surface"                    // "native": the native window itself moves (the fallback)
    property var morph: null                               // the running change: {from, to, a, b, union, native, card, ink, ring}
    property real p: 0                                     // its one progress: 0 is `from`, 1 is `to`
    readonly property bool animating: morph !== null
    readonly property bool surface: animating && !morph.native
    readonly property var picture: surface ? mix(morph.a, morph.b, p) : null   // the panel's outline on the screen
    readonly property real sx: picture === null ? 1 : picture.width / panel.width
    readonly property real sy: picture === null ? 1 : picture.height / panel.height
    readonly property real tx: picture === null ? 0 : picture.x - rect.x - panel.x
    readonly property real ty: picture === null ? 0 : picture.y - rect.y - panel.y
    readonly property var rect: surface ? morph.union : target                 // the one size the window accepts
    property bool freed: false                             // a rect is being set: the size lock is open
    property bool stowing: false                           // the fade before hide()
    property var displays: Qt.application.screens
    readonly property real popScale: 0.98                  // a popup is never smaller while it comes or goes
    readonly property real dim: 0.6                        // the content is never fainter: stop and approval stay readable
    readonly property real ink: !animating || morph.card ? 1
        : p < 0.5 ? morph.ink + (dim - morph.ink) * 2 * p
        : dim + ((morph.to === "ring" ? dim : 1) - dim) * (2 * p - 1)
    readonly property real ringInk: !animating || morph.card ? 1
        : morph.ring + ((morph.to === "ring" ? 1 : 0) - morph.ring) * p
    property bool sample: false
    property bool quitting: false
    property bool stowable: false                         // WINTRAY2: set by the shell once its tray is up
    property bool quitNow: false                          // WINTRAY2: the tray's and the ring menu's one quit path
    onQuitNowChanged: if (quitNow) {                       // reset: a refused quit can be asked again
        quitNow = false
        if (quietMic())
            ringItem.quitAsked()
    }
    // WINTRAY2D: the microphone never runs unseen. The dictation key works from every program, so a recording that
    // starts while the window is hidden brings it up.
    readonly property bool recording: listening()
    onRecordingChanged: if (recording) { stay(); showNormal() }   // nothing to do for a window on screen
    property bool reducedMotion: t.motion_medium === 0
    property int windowMs: t.motion_window
    // A stop or cancel button (dictation, speech, a job's Durdur) or a card that waits for a decision is at its final
    // place in the first frame: while one is there the window changes at once.
    readonly property bool held: composer.cancelShown || face.speaking === true || waits(face.cards) || stoppable(face.jobs)
    readonly property bool moves: !reducedMotion && windowMs > 0 && !held
    onMovesChanged: if (!moves && animating) settle()
    property bool ctlReady: false                          // WINCTL1: set once by Python; the tray asks only then
    property string ctlAsk: ""                             // the tray's way to ask: "stop", "restart" or "geri"
    property string ctlVersion: ""                         // VXBACK1: the version the "geri" question names, set before ctlAsk
    onCtlAskChanged: if (ctlAsk !== "") { const cmd = ctlAsk; ctlAsk = ""; askCtl(cmd) }
    // SETTINGS1: the tray's "Ayarlar" puts the settings page in the place of the talk, a second one takes it away.
    // The reader is only hidden meanwhile and the bar below stays: the talk comes back where it was, with the draft.
    property bool settingsAsk: false
    onSettingsAskChanged: if (settingsAsk) { settingsAsk = false; askSettings() }
    property bool settingsOpen: false
    // no code and no key focus outlive the page: a closed page gets no Enter, the bar's field takes the keyboard
    onSettingsOpenChanged: { face.settingsShown(settingsOpen); if (!settingsOpen) toField(composer) }
    function toField(item) {
        if (item.objectName === "composerText") { item.forceActiveFocus(); return true }
        for (var i = 0; i < item.children.length; i++) if (toField(item.children[i])) return true
        return false
    }
    readonly property bool unpaired: face.settings.unpaired === true
    onUnpairedChanged: if (unpaired) settingsOpen = false
    function askSettings() {
        stay()
        if (shellState === "ring") go(lastPanel)
        if (animating) settle()
        blockMenu.close()
        blockView.close()
        drawer.close()
        settingsOpen = !unpaired && !settingsOpen            // not paired: the pairing screen stands there already
    }
    signal ctlConfirmed(string cmd)                        // Evet, once per question
    onActiveChanged: active ? stay() : ctlPopup.close()    // focus loss is Vazgeç
    // WINCTL3: Vazgeç puts the window back. The tray shows a hidden window and asks in one go, so what the window
    // was before that show (shownFrom) is still known here; it is forgotten right after.
    property int lastSeen: Window.Hidden
    property int shownFrom: Window.Windowed                // Windowed: it was on screen
    property var ctlFrom: null                             // {seen, ring} while a question is open
    function forgetShow() { shownFrom = Window.Windowed }
    function askCtl(cmd) {
        if (ctlFrom === null)                              // a second question keeps what the first one found
            ctlFrom = {seen: shownFrom, ring: shellState === "ring"}
        stay()
        if (shellState === "ring") go(lastPanel)
        if (animating) settle()                            // the question opens in a panel at rest
        ctlPopup.cmd = cmd
        ctlPopup.open()
    }
    function putBack() {
        const from = ctlFrom
        ctlFrom = null
        if (from === null)                                 // Evet: the window stays for its notice
            return
        if (from.ring)
            go("ring")
        if (from.seen !== Window.Windowed && !listening()) // a recording never runs unseen
            visibility = from.seen
    }
    readonly property string ctlBusy: {                    // what a close would cut: the answer, then the running jobs
        const names = []
        if (face.ring === "thinking" || face.ring === "understanding" || face.speaking === true) names.push("yanıt")
        const running = face.jobs.running        // a map, always (FaceView.jobs)
        const count = running && typeof running.length === "number" ? running.length : 0
        if (count > 0) {
            const title = running[0] && typeof running[0].title === "string" ? running[0].title.trim().slice(0, 60) : ""
            names.push(title !== "" ? title : "bir iş")
        }
        if (count > 1) names.push((count - 1) + " iş daha")
        return names.length > 0 ? "Süren: " + names.join(" · ") : ""
    }
    property string notice: ""
    onNoticeChanged: {
        noticeIn.settle()
        if (notice !== "")
            noticeIn.play()
    }
    // MOTIONFW2: the reading area moves when another topic is open. The id says so, not the model: a refresh of the
    // same topic is still. FaceView gives the rows before the topics, so the new rows are in when this runs.
    readonly property string topicNow: {
        const open = face.topics.items.find(it => it.current === true)
        return open === undefined ? "" : open.topicId
    }
    property string topicSeen: ""
    onTopicNowChanged: {
        const was = topicSeen
        if (topicNow === "")                               // no answer for a moment: the last one is still known
            return
        topicSeen = topicNow
        if (was === "" || was === topicNow)
            return
        const ids = face.topics.items.map(it => it.topicId), old = ids.indexOf(was)
        topicIn.settle()
        // from below when it is lower in the list; one that left the list was older, so the new one is above it
        topicIn.dy = old >= 0 && ids.indexOf(topicNow) > old ? t.space_8 : -t.space_8
        topicIn.play()
    }
    signal ringMoved(int x, int y)
    signal cardDropped(int x)
    signal panelSettled(string panel)
    // FACECILA7: in the ring state the window is the disc rect grown left/up by what the dock shows (frame 7)
    // shortcut: growth near the left or top screen edge is not clamped, clamp it when a disc can sit there.
    readonly property var ringRect: rects.ring === undefined ? null
        : ({x: rects.ring.x - ringItem.growLeft, y: rects.ring.y - ringItem.growUp,
            width: rects.ring.width + ringItem.growLeft, height: rects.ring.height + ringItem.growUp})
    readonly property var target: shellState === "ring" ? ringRect : (rects[shellState] !== undefined ? rects[shellState] : null)
    readonly property var panelRect: rects[shellState === "ring" ? lastPanel : shellState] !== undefined
        ? rects[shellState === "ring" ? lastPanel : shellState] : null
    readonly property var curve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    readonly property var curveOut: [t.motion_out_x1, t.motion_out_y1, t.motion_out_x2, t.motion_out_y2, 1, 1]
    readonly property bool popMoves: !reducedMotion && visible && visibility !== Window.Minimized

    title: "JARVIS"
    color: "transparent"
    width: t.size_reader_width
    height: t.size_reader_width
    flags: Qt.Window | Qt.FramelessWindowHint | (shellState === "ring" ? Qt.WindowStaysOnTopHint : 0)
    readonly property bool unlocked: freed || rect === null || (animating && morph.native)
    minimumWidth: unlocked ? 0 : rect.width
    maximumWidth: unlocked ? qtMax : rect.width
    minimumHeight: unlocked ? 0 : rect.height
    maximumHeight: unlocked ? qtMax : rect.height

    function go(name) {                                    // false: refused
        if (typeof name !== "string" || names.indexOf(name) < 0 || rects[name] === undefined)
            return false
        stay()
        notice = ""
        if (shellState !== "ring")
            lastPanel = shellState
        const moving = moves && !unseen() && ringRect !== null
        if (moving && animating && (name === morph.from || name === morph.to)) {   // a second click turns p round
            shellState = name
            slideTo(name === morph.to ? 1 : 0)
        } else if (!moving || name === shellState || mixed(here(), name === "ring" ? ringRect : rects[name],
                                                                    morphWay === "native")) {
            shellState = name
            settle()
        } else {
            begin(name)
        }
        if (name !== "ring")
            panelSettled(name)                             // saved at the start: a quit half way keeps it
        return true
    }
    function begin(name) {
        const now = here(), goal = name === "ring" ? ringRect : rects[name]
        const native = morphWay === "native", ringed = shellState === "ring"
        start({
            from: animating ? "" : shellState, to: name, native: native, card: false,
            ink: !animating && ringed ? dim : ink, ring: ringed ? ringInk : 0,
            a: native ? now : picture !== null ? picture : ringed ? disc() : inset(now, shellState),
            b: native ? goal : name === "ring" ? disc() : inset(goal, name),
            union: join(now, goal)
        }, name)
    }
    function snapCard() {                                  // a dropped card slides to its place with the native window
        if (!moves || unseen() || target === null || mixed(here(), target, true))
            settle()
        else
            start({from: "", to: shellState, native: true, card: true, ink: 1, ring: 1, a: here(), b: target, union: null},
                  shellState)
    }
    function start(m, name) {
        slide.stop()
        freed = true
        p = 0
        if (name !== "ring")                               // the panel that comes is laid out once, for its end size
            shellState = name
        morph = m
        shellState = name
        if (m.native)
            freed = false
        else
            put(m.union)
        slideTo(1)
    }
    function slideTo(end) {
        if (slide.running && slide.to === end)
            return
        slide.stop()
        slide.from = p
        slide.to = end
        slide.start()
    }
    function settle() {                                    // the end picture now; only the picture is cleaned here
        slide.stop()
        freed = true
        morph = null
        p = 0
        snap()
        freed = false
    }
    function snap() {
        if (rect !== null && !(animating && morph.native))
            put(rect)
    }
    function put(r) {
        freed = true
        setGeometry(r.x, r.y, r.width, r.height)
        freed = false
    }
    onPChanged: if (animating && morph.native && !freed) {
        const r = whole(mix(morph.a, morph.b, p))
        setGeometry(r.x, r.y, r.width, r.height)
    }
    function whole(r) {                                    // in whole pixels, edge by edge: never wider than its way
        const left = Math.round(r.x), top = Math.round(r.y)
        return {x: left, y: top, width: Math.round(r.x + r.width) - left, height: Math.round(r.y + r.height) - top}
    }
    function here() { return {x: x, y: y, width: width, height: height} }
    function mix(a, b, k) {
        return {x: a.x + (b.x - a.x) * k, y: a.y + (b.y - a.y) * k,
                width: a.width + (b.width - a.width) * k, height: a.height + (b.height - a.height) * k}
    }
    function join(a, b) {
        const left = Math.min(a.x, b.x), top = Math.min(a.y, b.y)
        return {x: left, y: top, width: Math.max(a.x + a.width, b.x + b.width) - left,
                height: Math.max(a.y + a.height, b.y + b.height) - top}
    }
    function inset(r, name) {                              // the panel's outline in its window rect
        const by = name === "full" ? 0 : t.space_8
        return {x: r.x + by, y: r.y + by, width: r.width - 2 * by, height: r.height - 2 * by}
    }
    function disc() {
        const r = rects.ring, by = t.space_4
        return {x: r.x + by, y: r.y + by, width: r.width - 2 * by, height: r.height - 2 * by}
    }
    function mixed(a, b, slides) {                         // screens of different scale: no one picture fits both
        const from = slides ? a : join(a, b)               // the way between counts too: a screen may lie there
        const to = slides ? b : from                       // a window that slides touches less than the box of its way
        let seen = 0
        for (let i = 0; i < displays.length; i++) {
            const d = displays[i]
            const hit = crosses(from, to, d)
            if (hit && seen !== 0 && seen !== d.devicePixelRatio)
                return true
            if (hit)
                seen = d.devicePixelRatio
        }
        return false
    }
    function crosses(a, b, d) {                            // is the window over screen d at some moment from a to b
        a = whole(a)                                       // the pixels the window is given
        b = whole(b)
        const right = d.virtualX + d.width, bottom = d.virtualY + d.height
        const over = [[right - a.x, right - b.x], [a.x + a.width - d.virtualX, b.x + b.width - d.virtualX],
                      [bottom - a.y, bottom - b.y], [a.y + a.height - d.virtualY, b.y + b.height - d.virtualY]]
        let first = 0, last = 1                            // the part of the way where all four are above 0
        for (const [start, end] of over) {
            if (start <= 0 && end <= 0)
                return false
            if (start <= 0)
                first = Math.max(first, start / (start - end))
            else if (end <= 0)
                last = Math.min(last, start / (start - end))
        }
        return first < last
    }
    function stay() {                                      // wanted again during the fade: the window does not hide
        if (!stowing)
            return
        stowing = false
        arrive.play()
    }
    function waits(cards) {
        return !!cards && typeof cards === "object" && Object.keys(cards).some(id => !!cards[id] && cards[id].canDecide === true)
    }
    function stoppable(jobs) {                             // a job that shows Durdur: the rule of RemainingTab's jobStop
        for (const key of ["running", "queued", "done"]) {
            const list = jobs ? jobs[key] : null           // a list from Python is no JS array: length and index
            for (let i = 0; list && i < list.length; i++) {
                const job = list[i]
                if (job && job.stoppable === true && job.id !== ""
                        && (job.state === "sürüyor" || job.state === "sırada" || job.state === "durdurulamadı"))
                    return true
            }
        }
        return false
    }
    function unseen() { return visibility === Window.Hidden || visibility === Window.Minimized }
    function listening() {
        var c = face ? face.composer : null
        return !!c && typeof c === "object" && c.state === "listening"
    }
    function quietMic() {                                  // the stop button's step; false: the window has to stay on screen
        if (!listening())
            return true
        face.talkToggle("button")                          // one that raises leaves it listening
        var n = face.notices                               // only Vazgeç left: nothing of the recording was kept, so say it
        var lost = !!n && typeof n === "object" && !!n["dict"] && n["dict"].actionId === "cancel:dict"
        return !listening() && !lost
    }
    function guard() {                                     // an outside size change is put back to the rect
        if (!unlocked && (width !== rect.width || height !== rect.height))
            Qt.callLater(snap)
    }
    onWidthChanged: guard()
    onHeightChanged: guard()
    onTargetChanged: if (shellState === "ring" && !animating) Qt.callLater(snap)
    onVisibilityChanged: (shown) => {                     // no maximise: put it back
        if (lastSeen === Window.Hidden || lastSeen === Window.Minimized) {
            shownFrom = lastSeen
            Qt.callLater(forgetShow)
        }
        const back = !unseen() && (lastSeen === Window.Hidden || lastSeen === Window.Minimized)
        lastSeen = shown
        if (shown === Window.Maximized || shown === Window.FullScreen)
            Qt.callLater(showNormal)
        if (shown === Window.Windowed && !animating && (back || shellState !== "ring"))
            snap()
        if (!quitting && unseen() && !quietMic())          // WINTRAY2D: the taskbar and every other way to hide
            Qt.callLater(showNormal)
        if (unseen()) { settingsOpen = false; exportDialog.close(); face.pictureDrop() }   // no save dialog and no picture in the making outlives its window
        if (unseen() && animating)                         // nothing runs unseen
            settle()
        if (back) {
            arrive.play()
            Qt.callLater(arrive.play)                      // from minimised: its binding on visibility is a step behind
        }
    }
    onClosing: (close) => {                                // closing reader or full returns to the ring
        if (quitting)
            return
        close.accepted = false
        var n = face.notices                               // DICTHIDE1FIX F5: a close clears a failure with no retry like Vazgeç;
        if (n && typeof n === "object" && n["dict"] && n["dict"].actionId === "cancel:dict")   // held audio keeps its retry
            face.noticeAction("cancel:dict")
        if (stowable) {                                    // WINTRAY2: close hides; the tray or a second start reopens
            if (quietMic()) {                              // the microphone first, then the picture, then hide()
                stowing = true
                leave.play()
            }
        } else if (shellState !== "ring")
            go("ring")
    }

    NumberAnimation {
        id: slide
        target: win
        property: "p"
        duration: win.windowMs
        easing.type: Easing.BezierSpline
        easing.bezierCurve: win.curve
        onFinished: win.settle()
    }
    Arrive {
        id: arrive
        target: win.contentItem
        fromOpacity: win.dim
        off: win.recording                                 // the microphone's state is never faint
    }
    Leave {
        id: leave
        target: win.contentItem
        onRunningChanged: if (!running && win.stowing) {
            win.stowing = false
            win.hide()
        }
    }

    Arrive {
        id: topicIn
        target: reading
        fromOpacity: win.dim
        off: win.held                                      // a stop button or an open card stands still
    }
    Arrive {
        id: drawerIn
        target: drawer.contentItem
        dx: drawer.leftEdge ? -win.t.space_12 : win.t.space_12
        fromOpacity: win.dim
        off: win.held
    }
    Arrive {
        id: noticeIn
        target: copyNotice
        dy: win.t.space_4                                  // it sits on the footer: from below
        fromOpacity: win.dim
    }

    RingWindow {
        id: ringItem
        x: win.surface ? win.ringRect.x - win.rect.x : 0
        y: win.surface ? win.ringRect.y - win.rect.y : 0
        z: 1                                               // over the panel that shrinks into it
        width: win.surface ? win.ringRect.width : parent.width
        height: win.surface ? win.ringRect.height : parent.height
        opacity: win.ringInk
        visible: win.shellState === "ring"
        win: win
        onOpened: win.go("reader")
        onMoved: (px, py) => win.ringMoved(px, py)
        onQuitAsked: {
            win.quitting = true
            Qt.quit()
        }
        onCloseAsked: {                                    // RINGCLOSE1: the tray's Kapat (shell.stow), word for word
            if (win.ctlReady) {
                win.show()
                win.raise()
                win.requestActivate()
                win.ctlAsk = "stop"
            } else {
                win.quitNow = true
            }
        }
    }

    // Keep the shadow inside the fixed native window, without changing its snap rect.
    Repeater {
        model: ["shadow_card_", "shadow_card_2_"]
        RectangularShadow {
            id: shadow
            required property string modelData
            visible: panel.visible && !win.full
            anchors.fill: panel
            transform: [Scale { xScale: win.sx; yScale: win.sy }, Translate { x: win.tx; y: win.ty }]
            radius: panel.radius
            offset: Qt.vector2d(win.t[modelData + "x"], win.t[modelData + "y"])
            blur: win.t[modelData + "blur"]
            color: Qt.rgba(win.t[modelData + "ink_r"] / 255, win.t[modelData + "ink_g"] / 255,
                           win.t[modelData + "ink_b"] / 255, win.t[modelData + "ink_a"] / 255)

            // The software scene graph skips shaders. Approximate the same falloff
            // with concentric rectangles whose combined opacity reaches the token alpha.
            Repeater {
                id: bands
                model: GraphicsInfo.api === GraphicsInfo.Software ? Math.min(shadow.blur, win.t.space_12) : 0
                Rectangle {
                    required property int index
                    readonly property real spread: shadow.blur * ((index + 1 / 2) / bands.model - 1 / 2)
                    x: shadow.offset.x - spread
                    y: shadow.offset.y - spread
                    width: shadow.width + 2 * spread
                    height: shadow.height + 2 * spread
                    radius: Math.max(0, shadow.radius + spread)
                    color: Qt.rgba(shadow.color.r, shadow.color.g, shadow.color.b,
                                   1 - Math.pow(1 - shadow.color.a, 1 / bands.model))
                }
            }
        }
    }

    Rectangle {
        id: panel
        objectName: "panel"
        visible: win.shellState !== "ring" || win.surface
        enabled: win.shellState !== "ring"
        transform: [Scale { xScale: win.sx; yScale: win.sy }, Translate { x: win.tx; y: win.ty }]
        x: win.full ? 0 : win.t.space_8
        y: x
        width: (win.panelRect === null ? win.width : win.panelRect.width) - 2 * x
        height: (win.panelRect === null ? win.height : win.panelRect.height) - 2 * y
        color: win.t.color_canvas
        radius: win.full ? 0 : win.corner
        border.width: win.full ? 0 : 1
        border.color: win.t.color_line2
        clip: true

        Header {                                           // full: the middle cell of the one top row (F36)
            id: header
            opacity: win.ink                               // the content fades, not the panel with its shadow
            x: win.full ? middle.x : 1
            y: win.full ? 0 : 1
            width: win.full ? middle.width : parent.width - 2
            full: win.full
            panelWidth: panel.width
            railButtonVisible: win.full && !win.railFits
            paneButtonVisible: win.full && !win.paneFits
            sample: win.sample
            dragEnabled: win.shellState === "reader" && !win.animating
            onCardDragged: (dx, dy) => {
                win.x += dx
                win.y += dy
            }
            onCardDropped: win.cardDropped(win.x)
            onCardCanceled: if (dragEnabled) win.snap()
            onDrawerRequested: (left, opener) => {
                if (win.animating)
                    win.settle()                           // the drawer opens in a panel at rest
                drawer.leftEdge = left
                drawer.opener = opener
                drawer.open()
                drawerIn.settle()
                drawerIn.play()                            // its place and focus are final already
            }
            onFullToggled: win.go(win.shellState === "full" ? "reader" : "full")
            onShrink: win.go("ring")
            stowable: win.stowable
            onCloseAsked: win.stowable ? win.close() : ringItem.quitAsked()   // WINTRAY2: hide; no tray: WINCLOSE1 quit
        }
        Popup {
            id: ctlPopup
            objectName: "ctlPopup"
            property string cmd: ""
            x: Math.round((parent.width - width) / 2)      // no centerIn: it places the scaled size and stays off by it
            y: Math.round((parent.height - height) / 2)
            width: Math.min(panel.width - 2 * win.t.space_16, win.t.size_control_min * 8)
            padding: win.t.space_16
            modal: true
            focus: true
            closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
            background: Rectangle { color: win.t.color_side; radius: win.t.radius_12; border.width: 1; border.color: win.t.color_line2 }
            Overlay.modal: Rectangle { color: Qt.rgba(6 / 255, 9 / 255, 24 / 255, 128 / 255) }
            // MOTIONFW2: no fade when Vazgeç takes the window back to the ring or to hidden: that happens at once
            readonly property bool takesBack: win.ctlFrom !== null
                && (win.ctlFrom.ring || win.ctlFrom.seen !== Window.Windowed)
            enter: win.popMoves ? popIn : null             // null and not `enabled`: a popup plays a disabled one
            exit: win.popMoves && !takesBack ? popOut : null
            Transition {
                id: popIn
                PopMotion { property: "opacity"; to: 1 }
                PopMotion { property: "scale"; to: 1 }
            }
            Transition {
                id: popOut
                PopMotion { property: "opacity"; to: 0; out: true }
                PopMotion { property: "scale"; to: win.popScale; out: true }
            }
            property bool leaving: false
            onAboutToShow: {
                if (!leaving || !win.popMoves) {           // one that comes back half way goes on from its picture
                    opacity = win.popMoves ? 0 : 1
                    scale = win.popMoves ? win.popScale : 1
                }
                leaving = false
                ctlNo.forceActiveFocus()                   // Enter on a fresh question keeps JARVIS running
            }
            onAboutToHide: {
                leaving = true                             // answered: the picture that fades takes no second click
                if (!takesBack)
                    win.ctlFrom = null
            }
            onClosed: {
                leaving = false
                win.putBack()                              // Vazgeç, Esc, a click outside, focus loss
            }
            contentItem: Column {
                enabled: !ctlPopup.leaving
                spacing: win.t.space_12
                Text {
                    objectName: "ctlQuestion"
                    width: parent.width
                    text: ctlPopup.cmd === "restart" ? "Yeniden başlatılsın mı?"
                        : ctlPopup.cmd === "geri" ? "Önceki sürüme dönülsün mü? Gelecek sürüm: " + win.ctlVersion
                                                    + ". Konuşma olduğu gibi kalır."
                        : "JARVIS kapansın mı? Servis ve pencere birlikte kapanır."
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: win.t.color_text1
                    font.pixelSize: win.t.type_control_size
                }
                Text {
                    objectName: "ctlBusy"
                    visible: win.ctlBusy !== ""
                    width: parent.width
                    text: win.ctlBusy
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    maximumLineCount: 2
                    elide: Text.ElideRight
                    color: win.t.color_text2
                    font.pixelSize: win.t.type_small_size
                }
                Row {
                    anchors.right: parent.right
                    spacing: win.t.space_8
                    AskButton {
                        objectName: "ctlYes"
                        text: "Evet"
                        enabled: ctlPopup.opened           // not while the question still comes in
                        onClicked: { win.ctlFrom = null; ctlPopup.close(); win.ctlConfirmed(ctlPopup.cmd) }
                    }
                    AskButton {
                        id: ctlNo
                        objectName: "ctlNo"
                        text: "Vazgeç"
                        onClicked: ctlPopup.close()
                    }
                }
            }
        }
        Popup {
            id: drawer
            property bool leftEdge: false
            property Item opener
            readonly property bool available: leftEdge ? header.railButtonVisible : header.paneButtonVisible
            onAvailableChanged: if (!available) close()
            x: leftEdge ? 0 : panel.width - width
            width: leftEdge ? win.railWidth : win.paneWidth
            height: panel.height
            padding: 0
            modal: true
            focus: true
            closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
            background: Rectangle { color: win.t.color_side }
            Overlay.modal: Rectangle { color: Qt.rgba(6 / 255, 9 / 255, 24 / 255, 128 / 255) }
            enter: Transition {}
            exit: Transition {}
            onClosed: {
                drawerIn.settle()
                if (opener && opener.visible)
                    opener.forceActiveFocus()
                opener = null
            }
        }
        Loader {
            id: rail
            opacity: win.ink
            objectName: "railSlot"
            parent: win.railFits ? panel : drawer.contentItem
            active: win.full && (win.railFits || (drawer.visible && drawer.leftEdge))
            visible: active
            width: win.railWidth
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            anchors.left: parent.left
            sourceComponent: Component {
                TopicRail {
                    headerHeight: header.height
                    color: win.t.color_side
                }
            }
        }
        Loader {                                           // right pane (full only); RightPane picks the tab body
            id: pane
            opacity: win.ink
            objectName: "paneSlot"
            parent: win.paneFits ? panel : drawer.contentItem
            active: win.full && (win.paneFits || (drawer.visible && !drawer.leftEdge))
            visible: active
            width: win.paneWidth
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            anchors.right: parent.right
            sourceComponent: Component {
                RightPane {
                    headerHeight: header.height
                    color: win.t.color_side
                    kalanlarItem: Component {
                        ScrollView {
                            id: paneScroll
                            clip: true
                            contentWidth: availableWidth
                            contentHeight: Math.max(availableHeight, remaining.implicitHeight)
                            // The tab already has a 24 px gutter. Keep the hit clear of its actions.
                            rightPadding: win.t.size_control_min - win.t.space_24
                            background: Rectangle { color: win.t.color_inset }
                            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
                            ScrollBar.vertical: ScrollBar {
                                parent: paneScroll
                                x: parent.width - width
                                height: paneScroll.availableHeight
                                width: win.t.size_control_min
                                Accessible.name: qsTr("Dikey kaydırma çubuğu")
                                policy: ScrollBar.AsNeeded
                                visible: size < 1
                                leftPadding: width - win.t.space_6 - win.t.space_4
                                rightPadding: win.t.space_4
                                background: null
                                contentItem: Rectangle {
                                    implicitWidth: win.t.space_6
                                    radius: width / 2
                                    color: win.t.color_scroll
                                }
                            }
                            RemainingTab {
                                id: remaining
                                width: paneScroll.availableWidth
                                height: paneScroll.contentHeight
                            }
                        }
                    }
                    konveyorItem: Component { BoardTab {} }
                }
            }
        }
        Item {                                             // middle column: what the rail and the pane leave
            id: middle
            x: win.full && win.railFits ? rail.width : 0
            width: parent.width - x - (win.full && win.paneFits ? pane.width : 0)
            anchors.top: parent.top
            anchors.bottom: parent.bottom
        }
        Item {                                             // the morph's ink is here, the topic's motion on the reader
            id: readingSlot
            opacity: win.ink
            anchors.top: header.bottom
            anchors.bottom: restartStrip.top
            anchors.horizontalCenter: middle.horizontalCenter
            width: Math.min(middle.width - 2, win.t.size_reader_width - 2)
            ReadingView {
                id: reading
                visible: face.serviceOff !== true && !win.settingsOpen && !win.unpaired
                anchors.fill: parent
                axisWidth: win.bar
                topGap: win.full ? win.t.space_20 : win.t.space_16
            }
        }

        ServiceOff {
            visible: face.serviceOff === true && !win.settingsOpen  // LOCALOFF1: in place of the reader while no service answers
            anchors.fill: readingSlot
            opacity: win.ink
        }
        PairScreen {
            visible: win.unpaired                           // SETTINGS1: until this PC is paired
            anchors.fill: readingSlot
            opacity: win.ink
        }
        SettingsPage {
            id: settingsPage
            visible: win.settingsOpen
            anchors.fill: readingSlot
            opacity: win.ink
            // the bar's own Esc goes first: two enabled Esc shortcuts fire neither
            escTaken: composer.takesEsc && (composer.listening || composer.transcribing || composer.reviewing
                                            || face.speaking === true)
            onCloseAsked: win.settingsOpen = false
        }
        Text {
            id: copyNotice
            objectName: "copyNotice"
            visible: win.notice !== ""
            anchors.bottom: restartStrip.top
            anchors.horizontalCenter: middle.horizontalCenter
            text: win.notice
            textFormat: Text.PlainText
            color: win.t.color_text2
            font.pixelSize: win.t.type_small_size
        }
        Item {                                             // SETTINGS1FIX2: a pairing without pictures says so over the talk until he closes it
            id: restartStrip
            readonly property var note: face.notices && face.notices.restart ? face.notices.restart : null
            visible: note !== null && !win.unpaired
            opacity: win.ink
            anchors.bottom: alertStrip.top
            anchors.horizontalCenter: middle.horizontalCenter
            width: win.bar
            height: visible ? Math.max(restartBar.implicitHeight, restartClose.implicitHeight) : 0
            NoticeBar {
                id: restartBar
                notice: restartStrip.note
                anchors.left: parent.left
                anchors.right: restartClose.left
                anchors.rightMargin: win.t.space_6
                anchors.verticalCenter: parent.verticalCenter
                height: implicitHeight
            }
            AskButton {
                id: restartClose
                focusPolicy: Qt.TabFocus   // a click leaves the keyboard where he types
                text: "Kapat"
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                onClicked: {
                    var at = win.activeFocusItem
                    face.noticeAction("close:restart")
                    if (at && at !== restartClose && at !== win.contentItem)
                        return   // someone else has the keyboard: it stays there
                    if (win.settingsOpen)   // the hidden button keeps no key
                        settingsPage.forceActiveFocus(Qt.OtherFocusReason)
                    else
                        win.toField(composer)
                }
            }
        }
        Item {                                             // E3VIEW1: the open alert, above the composer; no alert = no height
            id: alertStrip
            objectName: "alertStrip"
            readonly property var alert: face.alert
            visible: typeof alert.text === "string" && alert.text !== ""
            opacity: win.ink
            anchors.bottom: footer.top
            anchors.horizontalCenter: middle.horizontalCenter
            width: win.bar
            height: visible ? alertBar.height : 0
            Rectangle {
                id: alertBar
                width: parent.width
                height: Math.max(alertText.implicitHeight, win.t.size_control_min) + 2 * win.t.space_6
                color: win.t.color_danger_surface
                radius: win.t.radius_button
                border.width: 1
                border.color: win.t.color_danger_line
                Accessible.role: Accessible.AlertMessage
                Accessible.name: alertText.text
                Text {
                    id: alertText
                    objectName: "alertText"
                    anchors.left: parent.left
                    anchors.leftMargin: win.t.space_14
                    anchors.right: alertSeen.visible ? alertSeen.left : parent.right
                    anchors.rightMargin: win.t.space_10
                    anchors.verticalCenter: parent.verticalCenter
                    text: alertStrip.visible ? alertStrip.alert.text : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: win.t.color_text1
                    font.pixelSize: win.t.type_control_size
                }
                AskButton {
                    id: alertSeen
                    objectName: "alertSeen"
                    visible: alertStrip.alert.canSee === true   // this PC's own window, or a paired second PC's
                    anchors.right: parent.right
                    anchors.rightMargin: win.t.space_6
                    anchors.verticalCenter: parent.verticalCenter
                    text: "Gördüm"
                    // One rule for every input: armed only while ONE alert has stood on the screen for standMs, the button
                    // at one place of the window and nothing over it; any change starts the time again. What is sent is the
                    // armed alert. Off = a press that has begun is dropped (Qt lets go of it).
                    property int standMs: 700
                    readonly property Item over: Overlay.overlay   // holds every open popup until its last frame
                    readonly property bool covered: drawer.visible || blockMenu.visible || composer.attachOpen || win.settingsOpen
                        || (over !== null && over.visibleChildren.length > 0) || attachFileDialog.visible || exportDialog.visible
                    // Read from the items one by one: mapToItem() would not tell when one of them moves.
                    readonly property string place: {
                        let x = 0, y = 0
                        for (let item = alertSeen; item !== null; item = item.parent) {
                            x += item.x
                            y += item.y
                        }
                        return [x, y, win.sx, win.sy, win.tx, win.ty].join(" ")
                    }
                    readonly property string standing: visible && panel.enabled && !covered && !win.unseen() ? alertStrip.alert.id : ""
                    property string armedId: ""
                    property real stoodMs: 0
                    property int undrawn: 0   // frames to wait for: the first may have been under way before the change
                    enabled: armedId !== ""
                    opacity: enabled ? 1 : win.dim
                    onStandingChanged: again()
                    onPlaceChanged: again()
                    function again() {
                        armedId = ""
                        stand.stop()
                        undrawn = standing === "" ? 0 : 2
                        if (undrawn > 0)
                            win.update()
                    }
                    onClicked: {
                        if (armedId !== "")
                            face.alertSeen(armedId)
                    }
                    Connections {
                        target: win
                        enabled: alertSeen.undrawn > 0
                        function onFrameSwapped() {
                            alertSeen.undrawn -= 1
                            if (alertSeen.undrawn > 0)
                                win.update()
                            else {
                                alertSeen.stoodMs = 0
                                stand.start()
                            }
                        }
                    }
                    FrameAnimation {
                        id: stand
                        onTriggered: {
                            // One frame counts for 50 ms at most: a click made while the window was frozen comes after it.
                            alertSeen.stoodMs += Math.min(frameTime * 1000, 50)
                            if (alertSeen.stoodMs >= alertSeen.standMs) {
                                stop()
                                alertSeen.armedId = alertSeen.standing
                            }
                        }
                    }
                    Keys.onSpacePressed: (event) => event.accepted = event.isAutoRepeat   // a held key is one press
                }
            }
        }
        Item {
            id: footer
            opacity: win.ink
            enabled: face.serviceOff !== true  // LOCALOFF1: no composing while no service answers
            objectName: "footer"
            anchors.left: middle.left
            anchors.right: middle.right
            anchors.bottom: parent.bottom
            height: composer.implicitHeight + win.barTop + win.barBottom
            Composer {
                id: composer
                y: win.barTop
                anchors.horizontalCenter: parent.horizontalCenter
                variant: win.full ? "full" : "window"
                width: win.bar
                onAttachRequested: attachFileDialog.open()
            }
        }
        BlockView {
            id: blockView
            parent: readingSlot
            onExportAsked: (entryId, blockIndex) => win.openExport(entryId, blockIndex)
            onPictureAsked: (entryId, blockIndex, kind) => win.openPicture(entryId, blockIndex, kind)
            onMenuAsked: (entryId, blockIndex, from, x, y) => win.openBlockMenu(entryId, blockIndex, from, x, y)
        }
        BlockMenu {
            id: blockMenu
            parent: panel
            onExportAsked: (entryId, blockIndex) => win.openExport(entryId, blockIndex)
            onPictureAsked: (entryId, blockIndex, kind) => win.openPicture(entryId, blockIndex, kind)
        }
        HoloCard {                                         // E2WIRE1: inside the reading room, so the alert strip and the bar stay free
            id: holo
            parent: readingSlot
            visible: !win.settingsOpen                     // like the reader: hidden meanwhile, back after the page
            enabled: visible                               // a card nobody sees neither takes nor keeps the keyboard
            anchors.centerIn: parent
            maxWidth: Math.min(win.t.size_reading_col_max, readingSlot.width)
            maxBodyHeight: Math.max(0, Math.min(win.t.size_mini_box, readingSlot.height - win.t.size_control_min
                - 2 * (win.t.space_20 + win.t.space_10 + win.t.type_pane_title_line)))
            MouseArea {                                    // behind the card's own content: a click or a wheel turn stops here, the buttons stay free
                z: -1
                anchors.fill: parent
                visible: holo.shown
                acceptedButtons: Qt.AllButtons
                onWheel: wheel => wheel.accepted = true
            }
            property Item back: null                       // had the keyboard before the card took it
            function holds(item) { for (; item; item = item.parent) if (item === holo) return true; return false }
            onShownChanged: {
                const now = win.activeFocusItem
                if (shown || now !== null && now !== win.contentItem && !holds(now)) return
                if (back !== null && back.visible && back.enabled && back.Window.window === win) back.forceActiveFocus()
                else win.toField(composer)                 // gone, hidden or switched off meanwhile
            }
            Connections {
                target: win
                function onActiveFocusItemChanged() {
                    const now = win.activeFocusItem
                    if (!holo.shown && now !== null && now !== win.contentItem && !holo.holds(now)) holo.back = now
                    if (holo.shown && !holo.enabled && now === win.contentItem) win.toField(composer)   // behind the page
                }
            }
        }
    }

    // BLOCKVIEW1: a JARVIS turn asks for the large view or the menu of one table or chart
    function openBlock(entryId, blockIndex, from, back) {
        if (win.shellState !== "ring")
            blockView.show(entryId, blockIndex, from, back)
    }
    function openBlockMenu(entryId, blockIndex, from, x, y) {
        if (win.shellState !== "ring")
            blockMenu.show(entryId, blockIndex, from, x, y, win.activeFocusItem)
    }
    function refreshBlock() {
        blockMenu.refresh()
        blockView.refresh()
    }
    onShellStateChanged: if (shellState === "ring") {
        blockMenu.close()
        blockView.close()
        settingsOpen = false
        exportDialog.close()
        face.pictureDrop()                          // a hidden window draws nothing, so its picture would never come
    }
    Connections {                                   // later: a moved row leaves the list and comes back at once
        target: face.rows
        function onRowsInserted() { Qt.callLater(win.refreshBlock) }
        function onRowsRemoved() { Qt.callLater(win.refreshBlock) }
        function onDataChanged() { Qt.callLater(win.refreshBlock) }
        function onModelReset() { Qt.callLater(win.refreshBlock) }
    }

    // FACEEXPORT1: a JARVIS turn asks for the one save dialog; it is created at load and opened only here
    function openExport(entryId, blockIndex) {
        if (face.exportAvailable !== true || face.pictureBusy === true)
            return
        if (exportDialog.picture !== "")
            exportDialog.selectedFile = ""          // not the picture's name again
        exportDialog.picture = ""
        exportDialog.entryId = entryId
        exportDialog.blockIndex = blockIndex
        exportDialog.nameFilters = blockIndex < 0 ? ["Markdown (*.md)"] : ["Excel (*.xlsx)", "CSV (*.csv)"]
        exportDialog.selectedNameFilter.index = 0   // TABLEXLSX2: Excel first again after an earlier CSV choice
        exportDialog.defaultSuffix = blockIndex < 0 ? "md" : "xlsx"
        exportDialog.open()
    }
    // BLOCKPNG1: the block is drawn once more out of sight, Python turns it into bytes, then the same dialog asks where
    property var drawing: ({})                      // what pictureStart gave: the block and the canvas grain
    readonly property int pictureFrames: 300
    function openPicture(entryId, blockIndex, kind) {
        if (exportDialog.visible)
            return
        const found = face.pictureStart(entryId, blockIndex, kind)   // {} while another picture is made
        if (found.block !== undefined)
            drawing = found
    }
    Connections {
        target: face
        function onPictureChanged() { if (face.pictureBusy !== true) win.drawing = ({}) }
        function onPictureFailed(sentence) { win.notice = sentence }
        function onPictureReady(name, kind) {
            win.drawing = ({})
            if (win.unseen() || win.shellState === "ring") { face.pictureDrop(); return }   // nobody sees the window: nothing opens
            exportDialog.picture = kind
            exportDialog.blockIndex = -1
            exportDialog.nameFilters = kind === "png" ? ["PNG (*.png)"] : ["JPEG (*.jpg *.jpeg)"]
            exportDialog.selectedNameFilter.index = 0
            exportDialog.defaultSuffix = kind
            exportDialog.selectedFile = exportDialog.currentFolder + "/" + encodeURIComponent(name)
            exportDialog.open()
        }
    }
    Item {                                          // no size and no input: nothing of it is seen, hovered or focused
        clip: true
        enabled: false
        Loader {
            id: easel
            asynchronous: true                      // a long table is built between frames
            active: win.drawing.block !== undefined
            onStatusChanged: if (status === Loader.Error) face.pictureGrab(null, 1)
            sourceComponent: Rectangle {
                id: sheet
                width: copy.width + 2 * win.t.space_16
                height: copy.height + 2 * win.t.space_16
                color: win.t.color_canvas
                Blocks {
                    id: copy
                    x: win.t.space_16
                    y: win.t.space_16
                    large: true
                    hitMin: win.t.size_control_min
                    grain: win.drawing.grain || 1
                    blocks: win.drawing.block === undefined ? [] : [win.drawing.block]
                    Component.onCompleted: {        // read once: a resized window does not change a picture being made
                        width = blockView.roomWidth
                        largeHeight = blocks[0].t === "table" ? Number.MAX_VALUE : blockView.pictureHeight
                    }
                }
                FrameAnimation {                    // two frames at the final size: the rows and the canvas are drawn
                    property int still: 0
                    property int seen: 0
                    running: easel.status === Loader.Ready
                    onTriggered: {
                        if (copy.scroller !== null && copy.scroller.contentWidth > copy.width) {
                            copy.width = copy.scroller.contentWidth
                            still = 0
                        } else if (copy.scroller !== null || copy.painted) {
                            still += 1
                        }
                        seen += 1
                        if (still === 2 || seen > win.pictureFrames) {      // a chart that never paints ends the job
                            stop()
                            face.pictureGrab(still === 2 ? sheet : null, sheet.Screen.devicePixelRatio)
                        }
                    }
                }
            }
        }
    }
    FileDialog {                                    // overwriting is confirmed by the dialog itself
        id: exportDialog
        objectName: "exportDialog"
        property string entryId
        property int blockIndex: -1
        property string picture: ""                 // "png" or "jpg" while it asks for a picture
        fileMode: FileDialog.SaveFile
        options: FileDialog.DontResolveSymlinks
        nameFilters: ["Markdown (*.md)"]
        defaultSuffix: "md"
        selectedNameFilter.onIndexChanged: if (blockIndex >= 0) defaultSuffix = selectedNameFilter.index === 1 ? "csv" : "xlsx"
        onAccepted: win.notice = face.noticeText(picture !== "" ? face.pictureSave(selectedFile.toString())
                                                                : face.exportSave(entryId, blockIndex, selectedFile.toString()))
        onRejected: face.pictureDrop()
    }
    FileDialog {                                    // FILEATT1: Python reads and checks the picked file
        id: attachFileDialog
        objectName: "attachFileDialog"
        fileMode: FileDialog.OpenFile
        options: FileDialog.DontResolveSymlinks
        nameFilters: ["Dosyalar (*.txt *.md *.csv *.json *.xlsx *.docx *.png *.jpg *.pdf *.webp)"]
        onAccepted: win.notice = face.noticeText(face.attachFile(selectedFile.toString()))
    }

    component PopMotion: NumberAnimation {
        property bool out: false
        duration: out ? win.t.motion_out : win.t.motion_medium
        easing.type: Easing.BezierSpline
        easing.bezierCurve: out ? win.curveOut : win.curve
    }
    component AskButton: AbstractButton {
        id: ask
        implicitWidth: label.implicitWidth + 2 * win.t.space_16
        implicitHeight: win.t.size_control_min
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Keys.onReturnPressed: (event) => press(event)
        Keys.onEnterPressed: (event) => press(event)
        function press(event) {   // a held key is one press
            if (!event.isAutoRepeat)
                click()
        }
        background: Rectangle {
            radius: win.t.radius_8
            color: ask.down ? win.t.color_pressed : ask.hovered ? win.t.color_hover : win.t.color_surface2
            Behavior on color {
                enabled: win.popMoves
                ColorAnimation {
                    duration: win.t.motion_fast
                    easing.type: Easing.BezierSpline
                    easing.bezierCurve: win.curve
                }
            }
            border.width: ask.visualFocus ? win.t.space_2 : 0
            border.color: win.t.color_focus
        }
        contentItem: Text {
            id: label
            text: ask.text
            textFormat: Text.PlainText
            color: win.t.color_text1
            font.pixelSize: win.t.type_control_size
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }
}
