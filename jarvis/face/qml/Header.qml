import QtQuick
import QtQuick.Controls
import JarvisFace 1.0

// FACESHELL2: the reader / full header. Ring mark, focus label, status dot + word, then the two
// window buttons. It draws nothing whose function does not exist yet (no search, no topic switcher).
// FACECILA2: the window buttons are the canvas icon buttons; gaps and paddings follow Main/Tam.
Item {
    id: head
    objectName: "header"
    property bool full: false
    property bool sample: false
    property int panelWidth: width
    property bool railButtonVisible: false
    property bool paneButtonVisible: false
    property bool dragEnabled: true
    signal cardDragged(real dx, real dy)
    signal cardDropped()
    signal cardCanceled()
    signal drawerRequested(bool left, Item opener)
    signal fullToggled()
    signal shrink()
    signal closeAsked()
    property bool stowable: false                          // the X only hides the window
    readonly property var t: face.tokens
    readonly property int headHeight: !full ? t.size_pane_header : tight ? 52 : panelWidth <= 889 ? 62 : 68
    readonly property int hit: 44
    readonly property int dotSize: t.space_6
    readonly property string mood: typeof face.ring === "string" ? face.ring : "idle"
    // MOTIONBTN1: a new status word and its dot fade in, but a change into or out of listening is in the same frame.
    // ring and status may come as two signals in either order, so both the mood and the drawn word say "live",
    // and wasLive holds until this turn of the event loop ends: a link word in the same update is not faded either.
    property bool wasLive: false
    function isLive() { return mood === "listening" || wordText.text === "Dinliyor" }
    function turnEnded() { wasLive = isLive() }
    onMoodChanged: statusMoved(false)
    function statusMoved(newWord) {
        if (isLive())
            wasLive = true
        if (wasLive) {
            dotIn.settle()
            wordIn.settle()
            if (!isLive())
                Qt.callLater(turnEnded)
        } else if (newWord) {
            dotIn.play()
            wordIn.play()
        }
    }
    readonly property string word: face.link === "unreachable" ? "Predator'a ulaşılamıyor"
        : mood === "needs_you" ? "Senden bekliyor"
        : (mood === "thinking" || mood === "understanding") ? "Düşünüyor"
        : mood === "listening" ? "Dinliyor"
        : mood === "transcribing" ? "Yazıya çevriliyor" : "Hazır"   // DictBind ring words
    // FACECILA1: room for the focus label from the siblings' sizes only (never the Row's width: no loop)
    readonly property bool tight: full && panelWidth <= 640
    readonly property int gap: tight ? t.space_2 : t.space_8
    readonly property int inset: tight ? gap : full ? t.space_24 : t.space_20
    readonly property real rowRoom: Math.max(0, width - inset
        - (railButtonVisible ? railButton.width + gap : 0)
        - (full ? 0 : t.size_mark + gap) - gap - dotSize - gap
        - gap - buttons.width - gap)
    // E1SHOW1: "" (no chip) unless the service said warm or cold
    readonly property string warmText: !face.warm || typeof face.warm.on !== "boolean" ? ""
        : face.warm.on ? "Sıcak · " + face.warm.minutes + " dk" : "Soğuk"
    // BRAINPICK3B: "" (no chip) unless the service told the saved choice; the rows in this PC's window and the second PC's
    readonly property var brainMenuRows: face.brain && face.brain.menu ? face.brain.menu : []
    readonly property string brainText: !face.brain || typeof face.brain.family !== "string" ? ""
        : brainName(face.brain.family) + (face.brain.effort ? " · " + effortName(face.brain.effort) : "")
    onBrainTextChanged: if (brainText === "") brainMenu.close()
    onBrainMenuRowsChanged: if (brainMenuRows.length === 0) brainMenu.close()  // the re-read left nothing to choose
    function pickBrain(family, effort) {                  // not in the entry: an accepted choice rebuilds the entries
        face.chooseBrain(family, effort)
        if (face.brainNotice === "")
            brainMenu.close()
    }
    function brainName(family) {
        return family === "fable" ? "Fable" : family === "opus" ? "Opus"
            : family === "sonnet" ? "Sonnet" : family === "haiku" ? "Haiku" : ""
    }
    function effortName(effort) {
        return effort === "low" ? "Düşük" : effort === "medium" ? "Orta" : effort === "high" ? "Yüksek"
            : effort === "xhigh" ? "Çok yüksek" : effort === "max" ? "En yüksek" : "Varsayılan"
    }
    readonly property real sampleRoom: Math.max(0, rowRoom - (sample ? gap + tag.width : 0))
    readonly property real warmRoom: Math.max(0, sampleRoom - (warmText !== "" ? gap + warmChip.width : 0))
    readonly property real textRoom: Math.max(0, warmRoom - (brainText !== "" ? gap + brainChip.width : 0))
    readonly property real labelRoom: Math.max(0, textRoom - wordText.implicitWidth)
    implicitHeight: headHeight
    height: headHeight

    component DrawerButton: AbstractButton {
        id: control
        required property bool leftEdge
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        width: head.t.size_control_min
        height: head.t.size_control_min
        text: leftEdge ? "Konuları aç" : "İçerik bölmesini aç"
        Accessible.name: text
        onClicked: head.drawerRequested(leftEdge, control)
        background: Rectangle {
            radius: head.t.radius_8
            color: control.down ? head.t.color_pressed : control.hovered ? head.t.color_hover : "transparent"
            border.width: control.visualFocus ? head.t.space_2 : 0
            border.color: head.t.color_focus
        }
        contentItem: Item {
            Rectangle {
                anchors.centerIn: parent
                width: head.t.space_20
                height: head.t.space_16
                radius: head.t.radius_4
                color: "transparent"
                border.color: head.t.color_secondary
                Rectangle {
                    x: control.leftEdge ? head.t.space_6 : parent.width - width - head.t.space_6
                    width: head.t.space_2
                    height: parent.height
                    color: head.t.color_secondary
                }
            }
        }
    }

    // BRAINPICK3B: the chip and the menu entries
    component ChoiceButton: AbstractButton {
        id: choice
        property bool current: false
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        implicitWidth: choiceLabel.implicitWidth + 2 * head.t.space_8
        implicitHeight: head.t.size_control_min
        Keys.onReturnPressed: click()
        Keys.onEnterPressed: click()
        background: Rectangle {
            radius: head.t.radius_8
            color: choice.down ? head.t.color_pressed : choice.hovered ? head.t.color_hover
                : choice.current ? head.t.color_surface2 : "transparent"
            border.width: choice.visualFocus ? head.t.space_2 : 0
            border.color: head.t.color_focus
        }
        contentItem: Text {
            id: choiceLabel
            text: choice.text
            textFormat: Text.PlainText
            elide: Text.ElideRight
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            color: choice.current ? head.t.color_text1 : head.t.color_text3
            font.family: Theme.sans
            font.pixelSize: head.t.type_small_size
        }
    }

    Popup {
        id: brainMenu
        objectName: "brainMenu"
        parent: brainChip
        y: brainChip.height
        margins: head.t.space_8                              // keeps the menu inside the window
        padding: head.t.space_16
        width: head.t.size_attach_menu_w + 2 * padding
        focus: true
        closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutsideParent
        background: Rectangle {
            color: head.t.color_side
            radius: head.t.radius_12
            border.color: head.t.color_line2
        }
        contentItem: Flickable {
            objectName: "brainScroll"
            implicitHeight: contentHeight
            contentHeight: brainRows.height
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            ScrollBar.vertical: ScrollBar { id: brainBar }
            Column {
                id: brainRows
                width: parent.width - brainBar.implicitWidth   // the bar never covers an entry
                spacing: head.t.space_8
                Text {
                    objectName: "brainNotice"
                    visible: text !== ""
                    width: parent.width
                    text: typeof face.brainNotice === "string" ? face.brainNotice : ""
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: head.t.color_error
                    font.family: Theme.sans
                    font.pixelSize: head.t.type_small_size
                }
                Repeater {
                    model: head.brainMenuRows
                    Column {
                        id: brainFamily
                        required property var modelData
                        width: parent.width
                        Text {
                            text: head.brainName(brainFamily.modelData.family)
                            textFormat: Text.PlainText
                            color: head.t.color_text1
                            font.family: Theme.sans
                            font.pixelSize: head.t.type_control_size
                        }
                        Flow {
                            width: parent.width
                            Repeater {
                                model: brainFamily.modelData.efforts
                                ChoiceButton {
                                    required property string modelData
                                    objectName: "brainEntry"
                                    current: brainFamily.modelData.family === face.brain.family
                                        && modelData === face.brain.effort
                                    text: head.effortName(modelData)
                                    Accessible.name: head.brainName(brainFamily.modelData.family) + " · " + text
                                        + (current ? ", seçili" : "")
                                    onClicked: head.pickBrain(brainFamily.modelData.family, modelData)
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    MouseArea {
        id: cardDrag
        objectName: "cardDrag"
        visible: !head.full
        enabled: head.dragEnabled
        width: Math.max(head.hit, head.width)
        height: head.hit
        anchors.fill: parent
        Accessible.name: "Kartı taşı"
        property real pressX: 0
        property real pressY: 0
        property bool dragging: false
        onPressed: (mouse) => {
            dragging = false
            pressX = mouse.x
            pressY = mouse.y
        }
        onPositionChanged: (mouse) => {
            if (!pressed || !(mouse.buttons & Qt.LeftButton))
                return
            var dx = mouse.x - pressX, dy = mouse.y - pressY
            if (!dragging && Math.abs(dx) + Math.abs(dy) < head.t.space_6)
                return
            dragging = true
            head.cardDragged(dx, dy)
        }
        onReleased: {
            if (dragging) {
                dragging = false
                head.cardDropped()
            }
        }
        onCanceled: {
            if (dragging) {
                dragging = false
                head.cardCanceled()
            }
        }
    }

    Row {
        anchors.left: parent.left
        anchors.leftMargin: head.inset
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.gap
        DrawerButton {
            id: railButton
            visible: head.railButtonVisible
            leftEdge: true
        }
        StatusRing {
            objectName: "headerMark"
            visible: !head.full                            // Tam: the middle header has no mark
            width: head.t.size_mark
            height: head.t.size_mark
            size: head.t.size_mark
            mood: head.mood
            reducedMotion: head.t.motion_medium === 0
            anchors.verticalCenter: parent.verticalCenter
        }
        Text {
            objectName: "focusLabel"
            anchors.verticalCenter: parent.verticalCenter
            width: Math.min(implicitWidth, head.labelRoom)
            text: typeof face.focusLabel === "string" && face.focusLabel !== "" ? face.focusLabel : "Proje · Konu"
            textFormat: Text.PlainText
            wrapMode: Text.NoWrap
            maximumLineCount: 1
            elide: Text.ElideRight
            color: head.t.color_text1
            font.family: Theme.sans
            font.pixelSize: head.t.type_control_size                       // the 14/20 header label
            lineHeight: head.t.type_control_line
            lineHeightMode: Text.FixedHeight
        }
        Rectangle {
            id: dot
            objectName: "statusDot"
            Arrive { id: dotIn; target: dot }
            anchors.verticalCenter: parent.verticalCenter
            width: head.dotSize
            height: head.dotSize
            radius: head.dotSize / 2
            // FACECILA2FIX: the dot follows face.status.tone; green only for exactly "ok", any other tone
            // is busy (accent), as status_word's own unknown. Plain === chain: no prototype lookup.
            color: !face.status ? (face.link === "unreachable" ? head.t.color_error
                    : head.mood === "needs_you" ? head.t.color_needs_you : head.t.color_ok)
                : face.status.tone === "ok" ? head.t.color_ok
                : face.status.tone === "needs_you" ? head.t.color_needs_you
                : face.status.tone === "down" ? head.t.color_error : head.t.color_accent
        }
        Text {
            id: wordText
            objectName: "statusWord"
            onTextChanged: head.statusMoved(true)
            Arrive { id: wordIn; target: wordText }
            anchors.verticalCenter: parent.verticalCenter
            width: Math.min(implicitWidth, head.textRoom)
            elide: Text.ElideRight
            text: face.status && typeof face.status.word === "string" ? face.status.word : head.word
            textFormat: Text.PlainText
            color: head.t.color_text3
            font.family: Theme.sans
            font.pixelSize: head.t.type_small_size
        }
        Text {
            id: tag
            objectName: "sampleTag"
            visible: head.sample
            width: Math.min(implicitWidth, head.rowRoom / 2)
            elide: Text.ElideRight
            anchors.verticalCenter: parent.verticalCenter
            text: "örnek veri"
            textFormat: Text.PlainText
            color: head.t.color_text3
            font.family: Theme.sans
            font.pixelSize: head.t.type_small_size
        }
        Text {
            id: warmChip
            objectName: "warmChip"
            visible: head.warmText !== ""
            width: Math.min(implicitWidth, Math.max(0, head.sampleRoom - head.gap) / 2)
            elide: Text.ElideRight
            anchors.verticalCenter: parent.verticalCenter
            text: head.warmText
            textFormat: Text.PlainText
            color: head.t.color_text3
            font.family: Theme.sans
            font.pixelSize: head.t.type_small_size
        }
        ChoiceButton {
            id: brainChip
            objectName: "brainChip"
            visible: head.brainText !== ""
            enabled: head.brainMenuRows.length > 0             // nothing to choose: the chip only shows
            anchors.verticalCenter: parent.verticalCenter
            width: Math.min(implicitWidth, Math.max(0, head.warmRoom - head.gap) / 2)
            text: head.brainText
            Accessible.name: "Model: " + head.brainText
            onClicked: {
                if (brainMenu.visible) {
                    brainMenu.close()
                } else {
                    face.openBrain()
                    if (head.brainMenuRows.length > 0)
                        brainMenu.open()
                }
            }
        }
    }

    Row {
        id: buttons
        anchors.right: parent.right
        anchors.rightMargin: head.gap
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.gap
        DrawerButton {
            visible: head.paneButtonVisible
            leftEdge: false
        }
        IconButton {
            objectName: "fullButton"
            icon: head.full ? "restore" : "full"
            label: head.full ? "Pencereye dön" : "Tam ekran"
            onActivated: head.fullToggled()
        }
        IconButton {
            objectName: "shrinkButton"
            icon: "ring"
            label: "Halkaya küçült"
            onActivated: head.shrink()
        }
        IconButton {
            objectName: "closeButton"
            icon: "close"
            label: head.stowable ? "Pencereyi gizle" : "JARVIS'i kapat"
            onActivated: head.closeAsked()
        }
    }

    Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: 1
        color: head.t.color_line1
    }
}
