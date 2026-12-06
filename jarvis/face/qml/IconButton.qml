import QtQuick
import QtQuick.Controls

// FACECILA2: the canvas .ib ghost icon button; `label` is its accessible name and hover tooltip.
Rectangle {
    id: btn
    property string icon
    property string label
    signal activated()
    readonly property var t: face.tokens
    // FACECILA11: hover fades with motion_fast on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_fast
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    width: t.size_control_min
    height: t.size_control_min
    radius: t.radius_button
    color: area.containsMouse ? t.color_surface2 : "transparent"
    Behavior on color { ColorAnimation { objectName: "iconButtonFillMotion"; duration: btn.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: btn.motionCurve } }
    Accessible.role: Accessible.Button
    Accessible.name: label
    Accessible.onPressAction: if (btn.enabled) btn.activated()
    ToolTip.visible: area.containsMouse
    ToolTip.text: label

    FaceIcon {
        anchors.centerIn: parent
        name: btn.icon
        size: btn.t.space_20
        color: !btn.enabled ? btn.t.color_disabled_glyph : area.containsMouse ? btn.t.color_text1 : btn.t.color_text2
        Behavior on color { ColorAnimation { objectName: "iconButtonGlyphMotion"; duration: btn.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: btn.motionCurve } }
    }
    MouseArea {
        id: area
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: btn.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
        onClicked: btn.activated()
    }
}
