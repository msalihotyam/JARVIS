// FACECILA7: the "Cevap hazır" strip of canvas frame 7: a reply arrived while the window was the ring. "Aç" opens the
// reading state. FACESPEAKBIND1B: "Sesli oku" asks face.speakEntry for the strip's entryId; drawn only with a speech
// engine, an entry id and the Yazılı mode (K41; Sesli mode reads the answer by itself).
import QtQuick

Rectangle {
    id: strip
    objectName: "answerStrip"
    readonly property var t: face.tokens
    readonly property int motionMs: t.motion_fast
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    readonly property var win: Window.window                      // the gate of Arrive.qml: no motion that nobody sees
    readonly property bool moves: !!win && win.reducedMotion === false && win.visible && win.visibility !== Window.Minimized
    property real minutes: 0
    property string entryId: ""
    signal openAsked()
    function read() { if (answerRead.visible) face.speakEntry(strip.entryId) }
    implicitWidth: row.implicitWidth + t.space_16 + t.space_8
    implicitHeight: t.size_control_min + 2 * t.space_8
    radius: t.space_14
    color: t.color_surface1
    border.width: 1
    border.color: t.color_line2

    Row {
        id: row
        x: strip.t.space_16
        anchors.verticalCenter: parent.verticalCenter
        spacing: strip.t.space_10
        Text {
            objectName: "answerTitle"
            anchors.verticalCenter: parent.verticalCenter
            text: "Cevap hazır"
            textFormat: Text.PlainText
            color: strip.t.color_text1
            font.pixelSize: strip.t.type_control_size
            font.weight: Font.DemiBold
        }
        Text {
            objectName: "answerMinutes"
            visible: strip.minutes > 0
            anchors.verticalCenter: parent.verticalCenter
            text: "yaklaşık " + Math.round(strip.minutes) + " dk okuma"
            textFormat: Text.PlainText
            color: strip.t.color_text2
            font.pixelSize: strip.t.type_small_size
        }
        Rectangle {
            id: answerRead
            objectName: "answerRead"
            visible: face.readAloudAvailable === true && strip.entryId !== ""
                     && !(face.composer !== null && typeof face.composer === "object" && face.composer.mode === "sesli")
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(strip.t.size_control_min, readLabel.implicitWidth + 2 * strip.t.space_14)
            height: strip.t.size_control_min
            radius: strip.t.radius_button
            color: readFade.enabled, readHover.containsMouse ? strip.t.color_surface2 : "transparent"
            Behavior on color { id: readFade; enabled: strip.moves; ColorAnimation { objectName: "answerReadMotion"; duration: strip.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: strip.motionCurve } }
            border.width: 1
            border.color: strip.t.color_line2
            Accessible.role: Accessible.Button
            Accessible.name: "Sesli oku"
            Accessible.onPressAction: strip.read()
            Text {
                id: readLabel
                anchors.centerIn: parent
                text: "Sesli oku"
                textFormat: Text.PlainText
                color: strip.t.color_text1
                font.pixelSize: strip.t.type_small_size
                font.weight: Font.Medium
            }
            MouseArea {
                id: readHover
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: strip.read()
            }
        }
        Rectangle {
            objectName: "answerOpen"
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(strip.t.size_control_min, label.implicitWidth + 2 * strip.t.space_14)
            height: strip.t.size_control_min
            radius: strip.t.radius_button
            color: openFade.enabled, hover.containsMouse ? strip.t.color_surface2 : "transparent"
            Behavior on color { id: openFade; enabled: strip.moves; ColorAnimation { objectName: "answerOpenMotion"; duration: strip.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: strip.motionCurve } }
            border.width: 1
            border.color: strip.t.color_line2
            Accessible.role: Accessible.Button
            Accessible.name: "Aç"
            Accessible.onPressAction: strip.openAsked()
            Text {
                id: label
                anchors.centerIn: parent
                text: "Aç"
                textFormat: Text.PlainText
                color: strip.t.color_text1
                font.pixelSize: strip.t.type_small_size
                font.weight: Font.Medium
            }
            MouseArea {
                id: hover
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: strip.openAsked()
            }
        }
    }
}
