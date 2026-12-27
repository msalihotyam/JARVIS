import QtQuick
import QtQuick.Layouts
import JarvisFace 1.0

// FACEBAR1: the bottom bar of canvas frame 5 (window 640, full screen 660, ring box 460 = variant "mini").
// It draws face.composer and calls face slots; every decision (canSend, labels, corrections) is the model's.
Item {
    id: bar
    objectName: "composer"                                          // FACECILA11B: tests read motionMs here
    property string variant: "window"                               // window | full | mini
    signal attachRequested()                                        // FILEATT1: "Dosya ekle"; the window opens the file picker
    // FACEWARN1: the view can outlive its face (null then): tokens and draft stay as they were, the rest reads as absent
    readonly property var t: face ? face.tokens : t
    readonly property var c: face ? face.composer : c
    readonly property string phase: typeof c.state === "string" ? c.state : ""
    readonly property bool listening: phase === "listening"
    readonly property bool transcribing: phase === "transcribing"
    readonly property bool reviewing: c.dictStep === "review"
    // KEYHUSH1FIX: the ring's dock holds a second Composer in this window, and two enabled Esc shortcuts fire neither:
    // the shown one takes Esc; in the ring this hidden bar takes it only while the dock has no box (RingDock.composerOpen).
    // "bar.": an element below has the id transcribing, which hides the property of that name
    readonly property bool takesEsc: visible || (variant !== "mini" && given === "" && !bar.listening && !bar.transcribing
                                                 && phase !== "understood")
    readonly property bool still: t.motion_medium === 0
    // FACECILA11: hover fades with motion_fast on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_fast
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    readonly property real hit: t.size_control_min
    readonly property real inset: t.space_10
    // ASTRAFIX2: the draft grows to min(158 px, 21 % of the window), then scrolls inside
    readonly property real draftMax: Math.min(t.space_40 * 2 * 2 - t.space_2,
        Window.height > 0 ? Window.height * (t.space_20 + 1) / (t.space_40 * 2 + t.space_20) : t.space_40 * 2 * 2)
    readonly property bool canSend: c.canSend === true && !!face && face.link !== "unreachable"
    readonly property string given: typeof c.text === "string" ? c.text : ""
    readonly property string fixes: summary(c.corrections)
    readonly property string shotAsk: face && typeof face.shotQuestion === "string" ? face.shotQuestion : ""   // DORASHOT2: "" = nothing is asked
    onShotAskChanged: if (shotAsk === "" && (shotSend.focus || shotCancel.focus)) edit.forceActiveFocus()   // a hidden button never keeps the keyboard
    readonly property var dictNote: {                               // the failed-dictation notice, else null
        var n = face ? face.notices : null
        return n && typeof n === "object" && n["dict"] && typeof n["dict"] === "object" ? n["dict"] : null
    }
    readonly property string linkWhy: {                             // NITROWORD1: why the answer is no use, else ""
        var n = face ? face.notices : null
        return n && typeof n === "object" && n["link"] && typeof n["link"].text === "string" ? n["link"].text : ""
    }
    readonly property string linkRetry: {                           // NITROONCE1: what "Yeniden dene" sends, else ""
        var n = face ? face.notices : null
        return n && typeof n === "object" && n["link"] && typeof n["link"].actionId === "string" ? n["link"].actionId : ""
    }
    // Vazgeç is on screen; the window reads it too (FaceWindow.held).
    readonly property bool cancelShown: bar.listening || bar.transcribing || bar.reviewing || bar.dictNote !== null
    // The attach menu is open; it can lie over the alert strip (FaceWindow, alertSeen.covered).
    readonly property bool attachOpen: attachMenu.visible
    property bool syncing: false                                    // true while the model's text is written in
    property bool ready: false                                      // TextEdit reports its load-time text unguarded
    implicitHeight: col.implicitHeight
    onGivenChanged: sync()
    Component.onCompleted: { ready = true; sync() }

    Shortcut {
        sequence: "Esc"
        context: Qt.WindowShortcut
        autoRepeat: false
        enabled: !!face && bar.takesEsc && (bar.c.dictStep === "recording" || bar.c.dictStep === "transcribing" || bar.reviewing
                                  || face.speaking === true)
        onActivated: face.talkCancel()
    }

    // Qt may normalise the model text (CRLF, CR), so only edits made outside load and sync() reach textEdited
    function sync() {
        if (edit.text === given)
            return
        syncing = true
        edit.text = given
        syncing = false
        if (typeof c.caret === "number" && c.caret >= 0)          // after a dictated insert; caret() reports it back
            edit.cursorPosition = Math.min(c.caret, edit.length)
    }

    // the caret in UTF-16 units as TextEdit counts them; the model's own writes (sync) are not the user's caret
    function caret() {
        if (ready && !syncing && typeof face.composerCursor === "function")
            face.composerCursor(edit.selectionStart, edit.selectionEnd)
    }

    // frame 5: "N düzeltme: “raw” → fixed · ..." from [raw, fixed] pairs; anything else is skipped, never trusted
    function summary(list) {
        var out = []
        if (list && typeof list === "object" && list.length > 0)
            for (var i = 0; i < list.length; i++) {
                var p = list[i]
                if (p && typeof p === "object" && typeof p[0] === "string" && typeof p[1] === "string")
                    out.push("“" + p[0] + "” → " + p[1])
            }
        return out.length > 0 ? out.length + " düzeltme: " + out.join(" · ") : ""
    }

    // frame 5 ghost button (.ib): 500 13/20 text2, a surface2 pill on hover; the hit area stays 44 high
    component TextButton: Item {
        id: tb
        readonly property var t: face ? face.tokens : t             // an inline component cannot see bar.t
        property string label
        property string accessibleName: label
        property real size: t.type_small_size
        property real pad: t.space_12
        property real pill: implicitHeight
        property bool keys: false                                   // DORASHOT2: opt-in, Tab reaches it and Enter presses it
        readonly property int motionMs: t.motion_fast
        readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
        signal activated()
        implicitWidth: Math.max(implicitHeight, glyph.implicitWidth + 2 * pad)
        implicitHeight: t.type_control_line + 2 * t.space_12
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Accessible.onPressAction: tb.activated()
        activeFocusOnTab: keys
        Keys.onPressed: (event) => {
            if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                event.accepted = true
                if (!event.isAutoRepeat)                            // a held Enter answers once
                    tb.activated()
            }
        }
        Rectangle {
            anchors.centerIn: parent
            width: parent.width
            height: tb.pill
            border.width: tb.keys && tb.activeFocus ? tb.t.space_2 : 0
            border.color: Theme.focus
            radius: tb.t.space_10                                   // 10 px (FACETOKENS1 EK)
            color: area.containsMouse ? tb.t.color_surface2 : "transparent"
            Behavior on color {
                ColorAnimation {
                    objectName: "textButtonFillMotion"; duration: tb.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: tb.motionCurve
                }
            }
        }
        Text {
            id: glyph
            anchors.centerIn: parent
            text: tb.label
            textFormat: Text.PlainText
            color: tb.t.color_text2
            font.pixelSize: tb.size
            font.weight: Font.Medium
            font.family: Theme.sans                                 // ASTRA1BRFIX: installed family, else the fallback
        }
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            onClicked: tb.activated()
        }
    }

    Column {
        id: col
        width: parent.width
        spacing: bar.t.space_8
        Text {
            objectName: "linkNotice"
            visible: !!face && face.link === "unreachable"
            x: bar.t.space_14
            width: parent.width - 2 * bar.t.space_14
            wrapMode: Text.Wrap
            // NITROWORD1: the Predator answered but is another version, or refused this window: no network words then
            text: bar.linkWhy !== "" ? bar.linkWhy : "Predator'a ulaşılamıyor"
            textFormat: Text.PlainText
            color: bar.t.color_text2
            font.pixelSize: bar.t.type_small_size
        }
        TextButton {
            objectName: "linkRetry"
            visible: !!face && face.link === "unreachable" && bar.linkRetry !== ""
            x: bar.t.space_2 * 2
            label: "Yeniden dene"
            keys: true
            pad: bar.t.space_10
            pill: bar.t.space_16 * 2
            onActivated: face.noticeAction(bar.linkRetry)
        }
        Loader {                                                    // retry is the bar's action, cancel is cancelTalk
            objectName: "dictNotice"
            active: bar.dictNote !== null
            visible: active
            width: parent.width
            sourceComponent: NoticeBar {
                notice: bar.dictNote
            }
        }
        Rectangle {                                                 // ASTRAFIX2: the #ringTip-style hint box
            id: hintBox
            objectName: "hintBox"
            readonly property real padX: bar.t.space_14
            readonly property real room: Math.min(bar.t.size_attach_name_max, col.width - 2 * x) - 2 * padX
            visible: splitCounter.text !== "" || bar.cancelShown
            x: bar.t.space_14
            width: hintCol.implicitWidth + 2 * padX
            height: hintCol.implicitHeight + 2 * bar.t.space_10
            radius: bar.t.radius_12
            color: bar.t.color_float
            border.width: 1
            border.color: bar.t.color_border
            Column {
                id: hintCol
                x: hintBox.padX
                y: bar.t.space_10
                spacing: bar.t.space_6
                Text {
                    id: splitCounter
                    objectName: "splitCounter"
                    visible: text !== ""
                    width: Math.min(implicitWidth, hintBox.room)
                    wrapMode: Text.Wrap
                    text: typeof c.splitNote === "string" ? c.splitNote : ""
                    textFormat: Text.PlainText
                    color: bar.t.color_text3
                    font.pixelSize: bar.t.type_small_size
                }
                Text {
                    id: dictKeyHint
                    objectName: "dictKeyHint"
                    visible: bar.reviewing
                    width: Math.min(implicitWidth, hintBox.room)
                    wrapMode: Text.Wrap
                    text: "Delete: gönder · Esc: vazgeç"
                    textFormat: Text.PlainText
                    color: bar.t.color_text2
                    font.pixelSize: bar.t.type_small_size
                }
                Item {                                              // a text line; the 44 px hit overhangs the padding
                    visible: bar.cancelShown
                    width: cancelTalk.width
                    height: bar.t.space_20
                    TextButton {                                    // the small Vazgeç text action, never a bar button
                        id: cancelTalk
                        objectName: "cancelTalk"
                        visible: bar.cancelShown
                        anchors.verticalCenter: parent.verticalCenter
                        pad: 0
                        label: "Vazgeç"
                        onActivated: bar.dictNote !== null ? face.noticeAction("cancel:dict") : face.talkCancel()
                    }
                }
            }
        }
        Item {
            id: frame
            width: parent.width
            height: body.height
            Repeater {                                              // stacked layers approximate the input shadow
                id: shade
                objectName: "composerShadow"
                readonly property real blur: bar.t.shadow_input_blur
                readonly property real channelMax: Math.pow(2, 2 * 2 * 2) - 1
                readonly property real alpha: bar.t.shadow_input_ink_a / channelMax
                model: 2 * 2 * 2
                Rectangle {
                    required property int index
                    readonly property real s: shade.blur * (index / (shade.model - 1) - 1 / 2)
                    x: bar.t.shadow_input_x - s
                    y: bar.t.shadow_input_y - s
                    width: Math.max(0, frame.width + 2 * s)
                    height: Math.max(0, frame.height + 2 * s)
                    radius: Math.max(0, bar.t.radius_composer + s)
                    color: Qt.darker(bar.t.color_base, 2 * 2 * 2)
                    opacity: 1 - Math.pow(1 - shade.alpha, 1 / shade.model)
                }
            }
            Rectangle {
                id: body
                objectName: "composerBody"
                width: parent.width
                height: inner.implicitHeight
                radius: bar.t.radius_18
                color: Theme.field
                border.width: edit.activeFocus ? bar.t.space_2 : 1
                border.color: edit.activeFocus ? Theme.focus : Theme.rim
                HoverHandler { id: hover }
                Rectangle {
                    anchors.fill: parent
                    visible: hover.hovered && !edit.activeFocus
                    radius: body.radius
                    color: body.color
                    border.color: Theme.secondary
                    opacity: 2 / (2 + 2 + 1)
                }
                Rectangle {                                         // faint top highlight
                    objectName: "composerHighlight"
                    x: body.radius
                    y: bar.t.shadow_input_inset_y
                    width: parent.width - 2 * x
                    height: 1
                    color: Theme.ink
                    opacity: bar.t.shadow_input_inset_ink_a / shade.channelMax
                }
                Item {                                              // transcribing: a 2 px line1 track, a 30% accent runner
                    id: track
                    objectName: "transcribingLine"
                    readonly property bool moving: run.running
                    visible: bar.transcribing
                    x: body.radius
                    y: 1
                    width: parent.width - 2 * x
                    height: 2
                    clip: true
                    Rectangle {
                        objectName: "transcribingTrack"
                        anchors.fill: parent
                        radius: 1
                        color: bar.t.color_line1
                    }
                    Rectangle {
                        id: runner
                        objectName: "transcribingRunner"
                        width: bar.still ? track.width : track.width * (1 / 2 - 1 / (2 + 2 + 1))   // 30%
                        height: 2
                        radius: 1
                        color: bar.t.color_accent
                        onWidthChanged: if (run.running) run.restart()   // a resize or still flip recaptures from/to
                        NumberAnimation on x {
                            id: run
                            objectName: "transcribingRun"
                            running: track.visible && !bar.still
                            onRunningChanged: if (!running) runner.x = 0      // a stopped run leaves x mid-way
                            loops: Animation.Infinite
                            from: -runner.width
                            to: track.width
                            duration: bar.t.motion_medium * (2 * 2 + 2)       // 1080 ms (FACETOKENS1 EK16)
                            easing.type: Easing.BezierSpline                  // cubic-bezier(.4,0,.2,1) (FACETOKENS1 EK8)
                            easing.bezierCurve: [2 / (2 + 2 + 1), 0, 1 / (2 + 2 + 1), 1, 1, 1]
                        }
                    }
                }
                Column {
                    id: inner
                    width: parent.width
                    Item {
                        objectName: "understoodStrip"
                        visible: bar.phase === "understood"
                        width: parent.width
                        height: bar.hit
                        RowLayout {                                 // frame 5: padding 8 8 8 18, gap 10
                            x: bar.t.space_16 + 2
                            width: parent.width - x - bar.t.space_8
                            height: parent.height
                            spacing: bar.t.space_10
                            Text {
                                text: "Anladığım"
                                textFormat: Text.PlainText
                                color: bar.t.color_text2
                                font.pixelSize: bar.t.type_small_size
                                font.weight: Font.DemiBold
                            }
                            Text {
                                objectName: "correctionSummary"
                                Layout.fillWidth: true
                                text: bar.fixes
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                maximumLineCount: 1             // a newline in a correction stays on the strip's one line
                                color: bar.t.color_text3
                                font.pixelSize: bar.t.type_small_size
                            }
                            TextButton {
                                objectName: "undoCorrections"
                                label: "Düzeltmeleri geri al"
                                pad: bar.t.space_10
                                pill: bar.t.space_16 * 2                // 32 px (FACETOKENS1 EK1)
                                onActivated: face.undoCorrections()
                            }
                        }
                        Rectangle {                                 // full-width divider
                            anchors.bottom: parent.bottom
                            width: parent.width
                            height: 1
                            color: bar.t.color_line1
                        }
                    }
                    Item {                                          // DORASHOT2: the taken picture waits for Salih's answer
                        objectName: "shotQuestion"
                        visible: bar.shotAsk !== ""
                        enabled: visible
                        width: parent.width
                        height: bar.hit
                        Accessible.role: Accessible.AlertMessage
                        Accessible.name: bar.shotAsk
                        RowLayout {
                            x: bar.t.space_16 + 2
                            width: parent.width - x - bar.t.space_8
                            height: parent.height
                            spacing: bar.t.space_10
                            Text {
                                objectName: "shotQuestionText"
                                Layout.fillWidth: true
                                text: bar.shotAsk
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                maximumLineCount: 1
                                color: bar.t.color_text2
                                font.pixelSize: bar.t.type_small_size
                            }
                            TextButton {
                                id: shotSend
                                objectName: "shotSend"
                                label: "Gönder"
                                keys: true
                                pad: bar.t.space_10
                                pill: bar.t.space_16 * 2
                                onActivated: face.shotSend()
                            }
                            TextButton {
                                id: shotCancel
                                objectName: "shotCancel"
                                label: "Vazgeç"
                                keys: true
                                pad: bar.t.space_10
                                pill: bar.t.space_16 * 2
                                onActivated: face.shotCancel()
                            }
                        }
                        Rectangle {                                 // full-width divider
                            anchors.bottom: parent.bottom
                            width: parent.width
                            height: 1
                            color: bar.t.color_line1
                        }
                    }
                    Flow {                                          // FACEATTCHIP1: the draft's chips above the input; full variant only
                        id: draftFlow
                        objectName: "draftChips"
                        readonly property var chips: bar.variant === "full" && face && face.draftChips && typeof face.draftChips === "object" ? face.draftChips : []
                        visible: chips.length > 0
                        width: parent.width
                        spacing: bar.t.space_6
                        Repeater {
                            model: draftFlow.chips
                            AttachChip {
                                required property var modelData
                                item: modelData
                                draft: true
                            }
                        }
                    }
                    Item {
                        id: entry
                        width: parent.width
                        readonly property real gap: bar.t.space_6
            readonly property real toolGap: bar.t.space_10       // field right -> tools
                        readonly property real startX: bar.inset + (mic.visible ? mic.width + gap : 0)
                        readonly property real rowHeight: field.visible ? field.height : bar.hit
                        readonly property real inlineWidth: tools.x - toolGap - startX
                        // 504 px inclusive. Keep extra status controls clear of the draft too.
                        readonly property bool wrapped: width <= bar.t.size_mini_box + bar.hit
                            || inlineWidth < (bar.listening ? listeningRow.implicitWidth
                                            : bar.transcribing ? transcribing.implicitWidth : bar.hit)
                        height: 2 * bar.inset + rowHeight + (wrapped ? bar.t.space_8 + bar.hit : 0)
                        TalkButton {
                            id: mic
                            objectName: "talkButton"
                            visible: bar.variant !== "mini" || !!face && face.talkAvailable === true
                            x: bar.inset
                            y: bar.inset + entry.rowHeight - height
                        }
                        Flickable {                                 // grows to bar.draftMax, then scrolls inside
                            id: field
                            objectName: "composerScroll"
                            readonly property real lineH: edit.contentHeight / Math.max(1, edit.lineCount)
                            visible: !bar.listening && !bar.transcribing
                            enabled: visible                // an invisible item keeps key focus; disabled it gets no input
                            x: entry.startX
                            y: bar.inset
                            width: Math.max(bar.hit, entry.wrapped ? entry.width - bar.inset - x : entry.inlineWidth)
                            height: Math.max(bar.hit, Math.min(Math.max(1, edit.lineCount) * lineH, bar.draftMax))
                            contentWidth: width
                            contentHeight: edit.height
                            clip: true
                            boundsBehavior: Flickable.StopAtBounds
                            function follow(r) {
                                if (contentY >= r.y)
                                    contentY = r.y
                                else if (contentY + height <= r.y + r.height)
                                    contentY = r.y + r.height - height
                            }
                            TextEdit {
                                id: edit
                                objectName: "composerText"
                                width: field.width
                                height: Math.max(field.height, contentHeight)
                                textFormat: TextEdit.PlainText
                                wrapMode: TextEdit.Wrap
                                verticalAlignment: TextEdit.AlignVCenter
                                color: Theme.ink
                                selectionColor: Theme.action
                                selectedTextColor: Theme.actionInk
                                selectByMouse: true
                                font.family: Theme.sans
                                font.pixelSize: bar.t.type_input_size
                                font.weight: bar.t.type_input_weight
                                Accessible.role: Accessible.EditableText
                                Accessible.name: "Mesaj"
                                onCursorRectangleChanged: field.follow(cursorRectangle)
                                onCursorPositionChanged: bar.caret()
                                onSelectionStartChanged: bar.caret()
                                onSelectionEndChanged: bar.caret()
                                onTextChanged: if (bar.ready && !bar.syncing) face.textEdited(text)
                                KeyNavigation.priority: KeyNavigation.BeforeItem   // the field would write the Tab itself
                                KeyNavigation.tab: bar.shotAsk !== "" ? shotSend : null   // otherwise Tab stays the field's own key
                                Keys.onPressed: (event) => {
                                    if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                                            && (event.modifiers & ~Qt.KeypadModifier) === Qt.NoModifier) {
                                        event.accepted = true       // plain Enter never adds a line
                                        if (bar.canSend && !event.isAutoRepeat)   // a held Enter sends once
                                            face.send()
                                    }
                                }
                            }
                        }
                        Text {
                            objectName: "composerPlaceholder"
                            visible: field.visible && edit.length === 0
                            x: field.x
                            y: field.y
                            width: field.width
                            height: bar.hit
                            verticalAlignment: Text.AlignVCenter
                            elide: Text.ElideRight
                            text: "JARVIS'e yaz ya da Konuş'a tıkla"
                            textFormat: Text.PlainText
                            color: Theme.muted
                            font.family: Theme.sans
                            font.pixelSize: bar.t.type_input_size
                        }
                        Row {
                            id: listeningRow
                            objectName: "listeningRow"
                            visible: bar.listening
                            x: entry.startX
                            y: bar.inset
                            height: bar.hit
                            spacing: entry.gap
                            Waveform {
                                objectName: "waveform"
                                anchors.verticalCenter: parent.verticalCenter
                            }
                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                text: "Dinliyorum"
                                textFormat: Text.PlainText
                                color: bar.t.color_text2
                                font.pixelSize: bar.t.type_control_size
                                font.weight: Font.Medium
                                lineHeight: bar.t.type_control_line
                                lineHeightMode: Text.FixedHeight
                            }
                        }
                        Text {
                            id: transcribing
                            objectName: "transcribingLabel"
                            visible: bar.transcribing
                            x: entry.startX
                            y: bar.inset
                            height: bar.hit
                            verticalAlignment: Text.AlignVCenter
                            text: "Yazıya çevriliyor…"
                            textFormat: Text.PlainText
                            color: bar.t.color_text2
                            font.pixelSize: bar.t.type_turn_size
                        }
                        RowLayout {
                            id: tools
                            objectName: "toolRow"
                            x: entry.width - bar.inset - width
                            y: entry.height - bar.inset - height
                            height: bar.hit
                            spacing: entry.gap
                            IconButton {                                    // FACEATTCHIP1: opens the attach menu; the draft cap is face.attachAvailable (K36)
                                id: attachBtn
                                objectName: "attachButton"
                                visible: bar.variant !== "mini"                         // mini unchanged: never shown there
                                enabled: !!face && face.attachAvailable === true && face.shotBusy !== true
                                icon: "plus"
                                label: "Ek ekle"
                                Layout.preferredWidth: bar.hit
                                Layout.preferredHeight: bar.hit
                                Rectangle {                                 // ASTRAFIX2: the drawn 32 px face inside the 44 px hit
                                    objectName: "attachFace"
                                    anchors.centerIn: parent
                                    z: -1
                                    width: bar.t.space_32
                                    height: width
                                    radius: bar.t.radius_10
                                    color: attachBtn.color                  // the IconButton fill: clear at rest, surface2 on hover
                                    border.width: 1
                                    border.color: bar.t.color_border
                                }
                                onActivated: attachMenu.shown = !attachMenu.shown
                                onEnabledChanged: if (!enabled) attachMenu.shown = false
                                Rectangle {                                 // a plain menu, no Popup; "Dosya ekle" is drawn only when the host can read files (K41)
                                    id: attachMenu
                                    objectName: "attachMenu"
                                    property bool shown: false
                                    onShownChanged: shown ? menuIn.play() : menuIn.settle()   // MOTIONBTN1: rises from its button
                                    onVisibleChanged: if (!visible) menuIn.settle()           // also hidden with a parent
                                    Arrive { id: menuIn; target: attachMenu; dy: bar.t.space_4 }
                                    function pick() { if (!visible || !attachShot.enabled) return; shown = false; face.attachScreenshot() }
                                    function pickFile() { if (!visible || !attachFile.visible) return; shown = false; bar.attachRequested() }
                                    visible: shown && attachBtn.enabled
                                    width: bar.t.size_attach_menu_w
                                    height: attachShot.height + (face && face.fileAttachAvailable === true ? attachFile.height : 0) + 2 * bar.t.space_6
                                    parent: bar                                             // out of the clipped field: drawn and clicked over every later item
                                    z: 2
                                    x: shown ? attachBtn.mapToItem(bar, 0, 0).x : 0
                                    y: shown ? attachBtn.mapToItem(bar, 0, 0).y - height - bar.t.space_6 : -height   // closed: rests outside bar, else Qt keeps "all children inside" and sends an open menu no press above the footer
                                    radius: bar.t.radius_control
                                    color: bar.t.color_surface2
                                    border.color: bar.t.color_line_menu
                                    border.width: 1
                                    // under the rows, so no press and no hover goes through the menu, also where a row is off
                                    MouseArea { anchors.fill: parent; acceptedButtons: Qt.AllButtons; hoverEnabled: true }
                                    Item {
                                        id: attachShot
                                        objectName: "attachShot"
                                        y: bar.t.space_6
                                        width: parent.width
                                        height: bar.hit
                                        enabled: bar.shotAsk === ""                         // DORASHOT2: one picture waits at a time
                                        Accessible.role: Accessible.MenuItem
                                        Accessible.name: "Ekran görüntüsü"
                                        Accessible.onPressAction: attachMenu.pick()
                                        Text {
                                            x: bar.t.space_12
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: "Ekran görüntüsü"
                                            textFormat: Text.PlainText
                                            color: !attachShot.enabled ? bar.t.color_text3 : shotArea.containsMouse ? bar.t.color_text1 : bar.t.color_text2
                                            Behavior on color { ColorAnimation { objectName: "attachShotMotion"; duration: bar.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: bar.motionCurve } }
                                            font.pixelSize: bar.t.type_control_size
                                        }
                                        MouseArea {
                                            id: shotArea
                                            anchors.fill: parent
                                            hoverEnabled: true
                                            cursorShape: Qt.PointingHandCursor
                                            onClicked: attachMenu.pick()
                                        }
                                    }
                                    Item {                                                  // FILEATT1: the window opens the file picker
                                        id: attachFile
                                        objectName: "attachFile"
                                        visible: !!face && face.fileAttachAvailable === true
                                        y: attachShot.y + attachShot.height
                                        width: parent.width
                                        height: bar.hit
                                        Accessible.role: Accessible.MenuItem
                                        Accessible.name: "Dosya ekle"
                                        Accessible.onPressAction: attachMenu.pickFile()
                                        Text {
                                            x: bar.t.space_12
                                            anchors.verticalCenter: parent.verticalCenter
                                            text: "Dosya ekle"
                                            textFormat: Text.PlainText
                                            color: fileArea.containsMouse ? bar.t.color_text1 : bar.t.color_text2
                                            Behavior on color { ColorAnimation { objectName: "attachFileMotion"; duration: bar.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: bar.motionCurve } }
                                            font.pixelSize: bar.t.type_control_size
                                        }
                                        MouseArea {
                                            id: fileArea
                                            anchors.fill: parent
                                            hoverEnabled: true
                                            cursorShape: Qt.PointingHandCursor
                                            onClicked: attachMenu.pickFile()
                                        }
                                    }
                                }
                            }
                            TextButton {                                    // FACESPEAKBIND1B: one stop control, only while playing
                                objectName: "susturButton"
                                visible: !!face && face.speechAvailable === true && face.speaking === true
                                label: "Sustur"
                                onActivated: face.stopSpeaking()
                            }
                            ModeSwitch {                                    // K41: no speech engine, no selector
                                objectName: "modeSwitch"
                                visible: !!face && face.speechAvailable === true && !(bar.variant === "mini" && cancelTalk.visible)   // 460 px: the mode hides while dictating
                            }
                            SendButton {
                                objectName: "sendButton"
                            }
                        }
                    }
                }
            }
        }
    }
}
