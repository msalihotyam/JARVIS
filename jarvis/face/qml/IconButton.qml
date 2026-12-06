import QtQuick
import QtQuick.Controls

// FACECILA2: the canvas .ib ghost icon button; `label` is its accessible name and hover tooltip.
Rectangle {
    id: btn
    property string icon
    property string label
    signal activated()
    readonly property var t: face.tokens
    width: t.size_control_min
    height: t.size_control_min
    radius: t.radius_button
    color: area.containsMouse ? t.color_surface2 : "transparent"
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
    }
    MouseArea {
        id: area
        anchors.fill: parent
        hoverEnabled: true
        cursorShape: btn.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
        onClicked: btn.activated()
    }
}
