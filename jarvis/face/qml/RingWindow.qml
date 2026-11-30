import QtQuick
import QtQuick.Controls

// FACESHELL2: what the window shows in the ring state. A click opens the reader, a drag moves the
// window (a drag is never a click), a right click offers only "JARVIS'i kapat".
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
    Accessible.role: Accessible.Button
    Accessible.name: accessibleName

    StatusRing {
        objectName: "statusRing"
        anchors.fill: parent
        size: ring.t.size_ring
        mood: typeof face.ring === "string" ? face.ring : "idle"
        reducedMotion: ring.t.motion_medium === 0
    }

    MouseArea {
        id: area
        objectName: "ringArea"
        anchors.fill: parent
        acceptedButtons: Qt.LeftButton | Qt.RightButton
        onPressed: (mouse) => { ring.dragging = false; ring.pressX = mouse.x; ring.pressY = mouse.y }
        onPositionChanged: (mouse) => {
            if (!(mouse.buttons & Qt.LeftButton) || ring.win === null)
                return
            var dx = mouse.x - ring.pressX, dy = mouse.y - ring.pressY
            if (!ring.dragging && Math.abs(dx) + Math.abs(dy) < ring.slop)
                return
            ring.dragging = true                  // still a drag, never a click, even while animating
            if (ring.win.animating)               // the state animation owns x/y: no move, no save
                return
            ring.win.x += dx
            ring.win.y += dy
        }
        onReleased: (mouse) => {
            if (ring.dragging && ring.win !== null && !ring.win.animating)
                ring.moved(ring.win.x, ring.win.y)
        }
        onClicked: (mouse) => {
            if (mouse.button === Qt.RightButton)
                menu.popup()
            else if (!ring.dragging)
                ring.opened()
            ring.dragging = false
        }
    }

    Rectangle {                                   // talk is click-toggle only, and only while it exists;
        id: mic                                   // it sits above the ring so it never covers the ring's click area
        objectName: "ringMic"
        property string accessibleName: "Konuş"
        visible: face.talkAvailable === true
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.top
        width: ring.hit
        height: ring.hit
        radius: ring.hit / 2
        color: ring.t.color_surface2
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Text {
            anchors.centerIn: parent
            text: "Mik"
            textFormat: Text.PlainText
            color: ring.t.color_text1
            font.pixelSize: ring.t.type_small_size
        }
        MouseArea {
            anchors.fill: parent
            onClicked: face.talkToggle("ring")
        }
    }

    Menu {
        id: menu
        objectName: "ringMenu"
        popupType: Popup.Window
        MenuItem {
            objectName: "quitItem"
            property string accessibleName: text
            text: "JARVIS'i kapat"
            implicitHeight: ring.hit
            Accessible.name: accessibleName
            onTriggered: ring.quitAsked()
        }
    }
}
