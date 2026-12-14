import QtQuick
import JarvisFace 1.0

// The track is 30 px high. Each radio keeps its own centred, 44 px high pointer target.
// FACESPEAKBIND1B: Composer draws it only while face.speechAvailable (K41); without it the mode reads as Yazılı.
Rectangle {
    id: sw
    readonly property var t: face.tokens
    readonly property string mode: face.speechAvailable !== true ? "yazili"
                                   : (typeof face.composer.mode === "string" ? face.composer.mode : "")
    readonly property real hit: t.size_control_min
    // FACECILA11: a selection change fades with motion_medium on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_medium
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    implicitWidth: segs.implicitWidth + 2 * segs.x
    implicitHeight: t.space_28 + t.space_2
    radius: t.radius_10
    color: Theme.inset

    Row {
        id: segs
        anchors.verticalCenter: parent.verticalCenter
        x: sw.t.space_2
        spacing: sw.t.space_2
        Repeater {
            model: [{ key: "yazili", label: "Yazılı", name: "modeYazili" },
                    { key: "sesli", label: "Sesli", name: "modeSesli" }]
            Item {
                id: seg
                required property var modelData
                readonly property bool selected: sw.mode === modelData.key
                objectName: modelData.name
                width: Math.max(sw.t.space_48, label.implicitWidth + sw.t.space_12)
                height: sw.hit
                Accessible.role: Accessible.RadioButton
                Accessible.name: modelData.label
                Accessible.checked: selected
                Accessible.onPressAction: face.modeSet(seg.modelData.key)

                Rectangle {
                    visible: seg.selected || pointer.containsMouse || pointer.pressed
                    anchors.centerIn: parent
                    width: parent.width
                    height: sw.height
                    radius: sw.t.radius_8
                    color: pointer.pressed ? Theme.pressed : pointer.containsMouse ? Theme.hover : Theme.dimSurface
                    border.width: seg.selected ? 1 : 0
                    border.color: Theme.rim
                }
                Text {
                    id: label
                    anchors.centerIn: parent
                    text: seg.modelData.label
                    textFormat: Text.PlainText
                    color: seg.selected || pointer.containsMouse ? Theme.ink : Theme.muted
                    Behavior on color { ColorAnimation { objectName: "modeLabelMotion"; duration: sw.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: sw.motionCurve } }
                    font.family: Theme.sans
                    font.pixelSize: sw.t.type_caption_size
                    font.weight: sw.t.type_caption_weight_max
                }
                MouseArea {
                    id: pointer
                    hoverEnabled: true
                    anchors.fill: parent
                    onClicked: face.modeSet(seg.modelData.key)
                }
            }
        }
    }
}
