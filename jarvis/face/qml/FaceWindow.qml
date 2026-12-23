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
    // Astra 03: use the destination panel, even while the native window is animating.
    readonly property bool full: shellState === "full"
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
    property string pending: ""
    property bool animating: false
    property bool snappingCard: false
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
    onRecordingChanged: if (recording) showNormal()         // nothing to do for a window on screen
    property bool reducedMotion: t.motion_medium === 0
    property int windowMs: typeof t.motion_window === "number" ? t.motion_window : t.motion_slow
    property bool ctlReady: false                          // WINCTL1: set once by Python; the tray asks only then
    property string ctlAsk: ""                             // the tray's way to ask: "stop" or "restart"
    onCtlAskChanged: if (ctlAsk !== "") { const cmd = ctlAsk; ctlAsk = ""; askCtl(cmd) }
    signal ctlConfirmed(string cmd)                        // Evet, once per question
    onActiveChanged: if (!active) ctlPopup.close()         // focus loss is Vazgeç
    // WINCTL3: Vazgeç puts the window back. The tray shows a hidden window and asks in one go, so what the window
    // was before that show (shownFrom) is still known here; it is forgotten right after.
    property int lastSeen: Window.Hidden
    property int shownFrom: Window.Windowed                // Windowed: it was on screen
    property var ctlFrom: null                             // {seen, ring} while a question is open
    function forgetShow() { shownFrom = Window.Windowed }
    function askCtl(cmd) {
        if (ctlFrom === null)                              // a second question keeps what the first one found
            ctlFrom = {seen: shownFrom, ring: (pending || shellState) === "ring"}
        pending = ""                                       // a Vazgeç during the animation queued the ring: not under a question
        if (shellState === "ring") go(lastPanel)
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

    title: "JARVIS"
    color: "transparent"
    width: t.size_reader_width
    height: t.size_reader_width
    flags: Qt.Window | Qt.FramelessWindowHint | (shellState === "ring" ? Qt.WindowStaysOnTopHint : 0)
    minimumWidth: animating || target === null ? 0 : target.width
    maximumWidth: animating || target === null ? qtMax : target.width
    minimumHeight: animating || target === null ? 0 : target.height
    maximumHeight: animating || target === null ? qtMax : target.height

    function go(name) {                                    // false: refused; a change while animating is queued
        if (typeof name !== "string" || names.indexOf(name) < 0 || rects[name] === undefined)
            return false
        if (animating) {
            pending = name
            return true
        }
        notice = ""
        if (shellState !== "ring")
            lastPanel = shellState
        var r = name === "ring" ? ringRect : rects[name]
        if (name === shellState || reducedMotion || windowMs <= 0) {
            shellState = name
            snap()
            if (name !== "ring")
                panelSettled(name)
            return true
        }
        animateTo(name, r)
        return true
    }
    function snapCard() {
        if (reducedMotion || windowMs <= 0) {
            snap()
            return
        }
        snappingCard = true
        animateTo(shellState, target)
    }
    function animateTo(name, r) {
        ax.from = x; ay.from = y; aw.from = width; ah.from = height
        ax.to = r.x; ay.to = r.y; aw.to = r.width; ah.to = r.height
        animating = true
        shellState = name
        anim.start()
    }
    function snap() {
        if (target === null)
            return
        x = target.x; y = target.y; width = target.width; height = target.height
    }
    function settle() {
        animating = false
        snap()
        if (!snappingCard && shellState !== "ring")
            panelSettled(shellState)
        snappingCard = false
        if (pending !== "") {
            var next = pending
            pending = ""
            go(next)
        }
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
        if (!animating && target !== null && (width !== target.width || height !== target.height))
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
        lastSeen = shown
        if (shown === Window.Maximized || shown === Window.FullScreen)
            Qt.callLater(showNormal)
        if (shown === Window.Windowed && !animating && shellState !== "ring")
            snap()
        if (!quitting && unseen() && !quietMic())          // WINTRAY2D: the taskbar and every other way to hide
            Qt.callLater(showNormal)
    }
    onClosing: (close) => {                                // closing reader or full returns to the ring
        if (quitting)
            return
        close.accepted = false
        var n = face.notices                               // DICTHIDE1FIX F5: a close clears a failure with no retry like Vazgeç;
        if (n && typeof n === "object" && n["dict"] && n["dict"].actionId === "cancel:dict")   // held audio keeps its retry
            face.noticeAction("cancel:dict")
        if (stowable) {                                    // WINTRAY2: close hides; the tray or a second start reopens
            if (quietMic())
                hide()
        } else if (shellState !== "ring")
            go("ring")
    }

    ParallelAnimation {
        id: anim
        NumberAnimation { id: ax; target: win; property: "x"; duration: win.windowMs; easing.type: Easing.BezierSpline; easing.bezierCurve: win.curve }
        NumberAnimation { id: ay; target: win; property: "y"; duration: win.windowMs; easing.type: Easing.BezierSpline; easing.bezierCurve: win.curve }
        NumberAnimation { id: aw; target: win; property: "width"; duration: win.windowMs; easing.type: Easing.BezierSpline; easing.bezierCurve: win.curve }
        NumberAnimation { id: ah; target: win; property: "height"; duration: win.windowMs; easing.type: Easing.BezierSpline; easing.bezierCurve: win.curve }
        onFinished: win.settle()
    }

    RingWindow {
        id: ringItem
        anchors.fill: parent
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
            visible: win.shellState === "reader"
            anchors.fill: panel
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
        visible: win.shellState !== "ring"
        x: win.full ? 0 : win.t.space_8
        y: x
        width: (win.panelRect === null ? win.width : win.panelRect.width) - 2 * x
        height: (win.panelRect === null ? win.height : win.panelRect.height) - 2 * y
        color: win.t.color_canvas
        radius: win.shellState === "full" ? 0 : win.corner
        border.width: win.shellState === "full" ? 0 : 1
        border.color: win.t.color_line2
        clip: true

        Header {                                           // full: the middle cell of the one top row (F36)
            id: header
            x: win.shellState === "full" ? middle.x : 1
            y: win.shellState === "full" ? 0 : 1
            width: win.shellState === "full" ? middle.width : parent.width - 2
            full: win.shellState === "full"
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
                drawer.leftEdge = left
                drawer.opener = opener
                drawer.open()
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
            anchors.centerIn: parent
            width: Math.min(panel.width - 2 * win.t.space_16, win.t.size_control_min * 8)
            padding: win.t.space_16
            modal: true
            focus: true
            closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
            background: Rectangle { color: win.t.color_side; radius: win.t.radius_12; border.width: 1; border.color: win.t.color_line2 }
            Overlay.modal: Rectangle { color: Qt.rgba(6 / 255, 9 / 255, 24 / 255, 128 / 255) }
            enter: Transition {}
            exit: Transition {}
            onOpened: ctlNo.forceActiveFocus()             // Enter on a fresh question keeps JARVIS running
            onClosed: win.putBack()                        // Vazgeç, Esc, a click outside, focus loss
            contentItem: Column {
                spacing: win.t.space_12
                Text {
                    objectName: "ctlQuestion"
                    width: parent.width
                    text: ctlPopup.cmd === "restart" ? "Yeniden başlatılsın mı?"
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
                if (opener && opener.visible)
                    opener.forceActiveFocus()
                opener = null
            }
        }
        Loader {
            id: rail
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
        ReadingView {
            id: reading
            visible: face.serviceOff !== true
            anchors.top: header.bottom
            anchors.bottom: footer.top
            anchors.horizontalCenter: middle.horizontalCenter
            width: Math.min(middle.width - 2, win.t.size_reader_width - 2)
            axisWidth: win.bar
            topGap: win.shellState === "full" ? win.t.space_20 : win.t.space_16
        }

        ServiceOff {
            visible: face.serviceOff === true  // LOCALOFF1: in place of the reader while no service answers
            anchors.fill: reading
        }
        Text {
            objectName: "copyNotice"
            visible: win.notice !== ""
            anchors.bottom: footer.top
            anchors.horizontalCenter: middle.horizontalCenter
            text: win.notice
            textFormat: Text.PlainText
            color: win.t.color_text2
            font.pixelSize: win.t.type_small_size
        }
        Item {
            id: footer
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
                variant: win.shellState === "full" ? "full" : "window"
                width: win.bar
                onAttachRequested: attachFileDialog.open()
            }
        }
    }

    // FACEEXPORT1: a JARVIS turn asks for the one save dialog; it is created at load and opened only here
    function openExport(entryId, blockIndex) {
        if (face.exportAvailable !== true)
            return
        exportDialog.entryId = entryId
        exportDialog.blockIndex = blockIndex
        exportDialog.nameFilters = blockIndex < 0 ? ["Markdown (*.md)"] : ["Excel (*.xlsx)", "CSV (*.csv)"]
        exportDialog.selectedNameFilter.index = 0   // TABLEXLSX2: Excel first again after an earlier CSV choice
        exportDialog.defaultSuffix = blockIndex < 0 ? "md" : "xlsx"
        exportDialog.open()
    }
    FileDialog {                                    // overwriting is confirmed by the dialog itself
        id: exportDialog
        objectName: "exportDialog"
        property string entryId
        property int blockIndex: -1
        fileMode: FileDialog.SaveFile
        options: FileDialog.DontResolveSymlinks
        nameFilters: ["Markdown (*.md)"]
        defaultSuffix: "md"
        selectedNameFilter.onIndexChanged: if (blockIndex >= 0) defaultSuffix = selectedNameFilter.index === 1 ? "csv" : "xlsx"
        onAccepted: win.notice = face.exportSave(entryId, blockIndex, selectedFile.toString())
    }
    FileDialog {                                    // FILEATT1: Python reads and checks the picked file
        id: attachFileDialog
        objectName: "attachFileDialog"
        fileMode: FileDialog.OpenFile
        options: FileDialog.DontResolveSymlinks
        nameFilters: ["Dosyalar (*.txt *.md *.csv *.json *.xlsx *.docx *.png *.jpg *.pdf *.webp)"]
        onAccepted: win.notice = face.attachFile(selectedFile.toString())
    }

    component AskButton: AbstractButton {
        id: ask
        implicitWidth: label.implicitWidth + 2 * win.t.space_16
        implicitHeight: win.t.size_control_min
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Keys.onReturnPressed: click()
        Keys.onEnterPressed: click()
        background: Rectangle {
            radius: win.t.radius_8
            color: ask.down ? win.t.color_pressed : ask.hovered ? win.t.color_hover : win.t.color_surface2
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
