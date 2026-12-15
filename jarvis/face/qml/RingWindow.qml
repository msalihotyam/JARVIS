import QtQuick
import QtQuick.Controls
import JarvisFace 1.0

// FACECILA7: the ring state is the frame-7 dock (RingDock). The rect from Python stays the disc; the window grows
// left/up only while the box, the strip or the talk button needs room. Outside the disc and the dock's controls the
// window takes no mouse input.
Item {
    id: ring
    objectName: "ringView"
    property var win: null
    property string accessibleName: "JARVIS halkası"
    signal opened()
    signal moved(int x, int y)
    signal quitAsked()
    readonly property var t: face.tokens
    readonly property int slop: 6
    readonly property int hit: 44
    property bool dragging: false
    property real pressX: 0
    property real pressY: 0
    readonly property int growLeft: dock.composerOpen ? dock.gap + t.size_mini_box
                                    : (dock.answerShown ? dock.gap + Math.ceil(dock.stripWidth) : 0)
    readonly property int growUp: Math.max(face.talkAvailable === true ? t.space_12 + t.size_control_min : 0,
                                           dock.composerOpen ? Math.ceil(dock.boxHeight) - t.size_ring : 0)
    property var seen: null              // entryIds of the replies present when the ring state was entered; null = not taken yet
    property QtObject answerRow: null
    Accessible.role: Accessible.Button
    Accessible.name: accessibleName
    Accessible.onPressAction: ring.opened()
    Component.onCompleted: seen = replyIds()
    onVisibleChanged: {
        seen = replyIds()
        pick()
    }

    function replyIds() {
        var ids = []
        for (var i = 0; i < replies.count; i++) {
            var o = replies.objectAt(i)
            if (o !== null && o.reply)
                ids.push(o.entryId)
        }
        return ids
    }

    property var answerKey: face.answerId  // FACECILA4D K74: the reply bound to this device's last turn
    onAnswerKeyChanged: pick()
    function pick() {                    // the strip is the newest present reply not seen on entry; any row change re-picks it
        var row = null
        if (visible && seen !== null)
            for (var i = 0; i < replies.count; i++) {
                var o = replies.objectAt(i)
                if (o !== null && o.reply && o.entryId !== "" && seen.indexOf(o.entryId) < 0
                            && (typeof answerKey !== "string" || o.entryId === answerKey))
                    row = o
            }
        answerRow = row
    }

    Instantiator {
        id: replies
        model: typeof face.rows === "object" && face.rows !== null ? face.rows : 0
        delegate: QtObject {
            readonly property string entryId: typeof model.entryId === "string" ? model.entryId : ""
            readonly property bool reply: model.who === "jarvis" && model.system !== true && ["transcript", "unsupported", "earlier"].indexOf(model.kind) < 0
            readonly property real minutes: typeof model.readMinutes === "number" && isFinite(model.readMinutes)
                                            ? Math.max(0, model.readMinutes) : 0
            onReplyChanged: ring.pick()
            onEntryIdChanged: ring.pick()
        }
        onObjectAdded: ring.pick()
        onObjectRemoved: ring.pick()
    }

    RingDock {
        id: dock
        frameMargin: 0
        hovered: pointer.containsMouse
        pressed: pointer.pressed
        answerShown: ring.answerRow !== null
        answerMinutes: ring.answerRow !== null ? ring.answerRow.minutes : 0
        answerEntryId: ring.answerRow !== null ? ring.answerRow.entryId : ""   // FACESPEAKBIND1B: the strip's Sesli oku
        onAnswerOpened: {
            ring.seen = ring.replyIds()
            ring.answerRow = null
            ring.opened()
        }
    }

    MouseArea {
        id: pointer
        objectName: "ringArea"
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        width: ring.t.size_ring
        height: width
        hoverEnabled: true
        acceptedButtons: Qt.LeftButton | Qt.RightButton
        cursorShape: Qt.PointingHandCursor
        onPressed: (mouse) => {
            ring.dragging = false
            ring.pressX = mouse.x
            ring.pressY = mouse.y
        }
        onPositionChanged: (mouse) => {
            if (!(mouse.buttons & Qt.LeftButton) || ring.win === null)
                return
            var dx = mouse.x - ring.pressX, dy = mouse.y - ring.pressY
            if (!ring.dragging && Math.abs(dx) + Math.abs(dy) < ring.slop)
                return
            ring.dragging = true
            if (ring.win.animating)
                return
            ring.win.x += dx
            ring.win.y += dy
        }
        onReleased: (mouse) => {
            if (ring.dragging && ring.win !== null && !ring.win.animating)
                ring.moved(ring.win.x + ring.growLeft, ring.win.y + ring.growUp)
        }
        onClicked: (mouse) => {
            if (mouse.button === Qt.RightButton)
                menu.popup()
            else if (!ring.dragging)
                ring.opened()
            ring.dragging = false
        }
    }

    Menu {
        id: menu
        objectName: "ringMenu"
        popupType: Popup.Window
        padding: ring.t.space_4
        background: Rectangle {
            color: Theme.float
            border.width: ring.t.ring_rim_w
            border.color: Theme.border
            radius: ring.t.radius_12
        }
        MenuItem {
            id: quitItem
            objectName: "quitItem"
            property string accessibleName: text
            text: "JARVIS'i kapat"
            implicitHeight: ring.hit
            horizontalPadding: ring.t.space_12
            Accessible.name: accessibleName
            contentItem: Text {
                text: quitItem.text
                textFormat: Text.PlainText
                color: Theme.ink
                font.family: Theme.sans
                font.pixelSize: ring.t.type_button_size
                font.weight: ring.t.type_button_weight
                verticalAlignment: Text.AlignVCenter
            }
            background: Rectangle {
                radius: ring.t.radius_8
                color: quitItem.down ? Theme.pressed : quitItem.highlighted ? Theme.hover : "transparent"
            }
            onTriggered: ring.quitAsked()
        }
    }
}
