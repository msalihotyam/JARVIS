import QtQuick
import QtQuick.Shapes

// FACEBAR1 + FACECILA5FIX + ASTRAFIX2: Send. The 44 x 44 hit is invisible; it draws a 40 px r12 face (sendFace).
// Accent fill, accent border and accent_ink arrow only when face.composer.canSend (and the link is not unreachable);
// otherwise surface2, a line2 border, a dim (disabled_glyph) arrow and a click calls nothing. The arrow is frame 5's
// 20 px vector, stroke 1.75.
Item {
    id: send
    readonly property var t: face.tokens
    readonly property real hit: t.type_control_line + 2 * t.space_12       // 44 px hit target
    readonly property bool live: face.composer.canSend === true && face.link !== "unreachable"
    readonly property color color: sendFace.color                          // the drawn fill, read by the audits
    // FACECILA11: send-enable fades with motion_fast on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_fast
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    implicitWidth: hit
    implicitHeight: hit
    Accessible.role: Accessible.Button
    Accessible.name: "Gönder"

    Rectangle {
        id: sendFace
        objectName: "sendFace"
        anchors.centerIn: parent
        width: send.t.space_40
        height: width
        radius: send.t.radius_12
        color: send.live ? send.t.color_accent : send.t.color_surface2
        Behavior on color { ColorAnimation { objectName: "sendFillMotion"; duration: send.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: send.motionCurve } }
        border.width: 1
        border.color: send.live ? send.t.color_accent : send.t.color_line2
        Behavior on border.color { ColorAnimation { objectName: "sendBorderMotion"; duration: send.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: send.motionCurve } }
    }
    Shape {
        id: arrow
        objectName: "sendGlyph"
        property color color: send.live ? send.t.color_accent_ink : send.t.color_disabled_glyph
        Behavior on color { ColorAnimation { objectName: "sendGlyphMotion"; duration: send.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: send.motionCurve } }
        anchors.centerIn: parent
        width: send.t.space_20
        height: width
        ShapePath {
            strokeColor: arrow.color
            strokeWidth: send.t.ring_outer_w + 1 / 2 / 2                // 1.75 px (FACETOKENS1 EK)
            fillColor: "transparent"
            capStyle: ShapePath.RoundCap
            joinStyle: ShapePath.RoundJoin
            PathSvg { path: "M10 15.5V4.5M5.5 9L10 4.5 14.5 9" }
        }
    }
    MouseArea {
        anchors.fill: parent
        onClicked: if (send.live) face.send()
        onDoubleClicked: {}         // connected, so the second click of a double click is not a second send
    }
}
