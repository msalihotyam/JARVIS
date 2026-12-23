import QtQuick
import JarvisFace 1.0

// ASTRAFIX2: the track is 36 px high (pad 3, gap 2, r10); each button draws 30 px (r8, 13 px text) and keeps its
// own centred, 44 px high pointer target.
// FACESPEAKBIND1B: Composer draws it only while face.speechAvailable (K41); without it the mode reads as Yazılı.
Rectangle {
    id: sw
    readonly property var t: face.tokens
    readonly property string mode: face.speechAvailable !== true ? "yazili"
                                   : (typeof face.composer.mode === "string" ? face.composer.mode : "")
    readonly property real hit: t.size_control_min
    readonly property real pad: t.space_6 / 2                           // 3 px
    readonly property real buttonH: t.space_28 + t.space_2              // 30 px
    // FACECILA11: a selection change fades with motion_medium on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_medium
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    implicitWidth: segs.implicitWidth + 2 * segs.x
    implicitHeight: buttonH + 2 * pad
    radius: t.radius_10
    color: Theme.inset

    Row {
        id: segs
        anchors.verticalCenter: parent.verticalCenter
        x: sw.pad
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
                // MOTIONBTN1: the chosen pill slides in from the side of the old one; the choice itself is already made
                onSelectedChanged: selected ? pillIn.play() : pillIn.settle()
                Accessible.role: Accessible.RadioButton
                Accessible.name: modelData.label
                Accessible.checked: selected
                Accessible.onPressAction: face.modeSet(seg.modelData.key)

                Arrive {
                    id: pillIn
                    target: pill
                    dx: seg.modelData.key === "yazili" ? sw.t.space_4 : -sw.t.space_4
                    fromOpacity: 1
                }
                Rectangle {
                    id: pill
                    visible: seg.selected || pointer.containsMouse || pointer.pressed
                    anchors.centerIn: parent
                    width: parent.width
                    height: sw.buttonH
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
                    font.pixelSize: sw.t.type_small_size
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
