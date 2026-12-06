import QtQuick

// FACEBAR1 + FACECILA5FIX: reply mode, Yazılı | Sesli, 44 high. A click calls face.modeSet; face.composer.mode
// picks the selected segment. Frame 5 (.seg): surface3 track, line2 border, padding 4, gap 2; 62 px segments,
// 500 13/20 text2, the selected one an inset 36 px radius-8 line2 pill with 600 text1. Hit areas stay 44 high.
// FACESPEAKBIND1B: Composer draws it only while face.speechAvailable (K41); without it the mode reads as Yazılı.
Rectangle {
    id: sw
    readonly property var t: face.tokens
    readonly property string mode: face.speechAvailable !== true ? "yazili"
                                   : (typeof face.composer.mode === "string" ? face.composer.mode : "")
    readonly property real hit: t.type_control_line + 2 * t.space_12       // 44 px hit target
    // FACECILA11: a selection change fades with motion_medium on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_medium
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    implicitWidth: segs.implicitWidth + 2 * segs.x
    implicitHeight: hit
    radius: t.radius_control
    color: t.color_surface3
    border.width: 1
    border.color: t.color_line2

    Row {
        id: segs
        x: sw.t.space_4
        spacing: 2
        Repeater {
            model: [{ key: "yazili", label: "Yazılı", name: "modeYazili" },
                    { key: "sesli", label: "Sesli", name: "modeSesli" }]
            Item {
                id: seg
                required property var modelData
                readonly property bool selected: sw.mode === modelData.key
                objectName: modelData.name
                width: Math.max(sw.t.space_24 * 2 + sw.t.space_14, label.implicitWidth)   // 62 px (FACETOKENS1 EK)
                height: sw.hit
                Accessible.role: Accessible.RadioButton
                Accessible.name: modelData.label
                Accessible.checked: selected
                Accessible.onPressAction: face.modeSet(seg.modelData.key)

                Rectangle {
                    visible: seg.selected
                    anchors.fill: parent
                    anchors.topMargin: sw.t.space_4
                    anchors.bottomMargin: sw.t.space_4
                    radius: sw.t.radius_code
                    color: sw.t.color_line2
                }
                Text {
                    id: label
                    anchors.centerIn: parent
                    text: seg.modelData.label
                    textFormat: Text.PlainText
                    color: seg.selected ? sw.t.color_text1 : sw.t.color_text2
                    Behavior on color { ColorAnimation { objectName: "modeLabelMotion"; duration: sw.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: sw.motionCurve } }
                    font.pixelSize: sw.t.type_small_size
                    font.weight: seg.selected ? Font.DemiBold : Font.Medium
                }
                MouseArea {
                    anchors.fill: parent
                    onClicked: face.modeSet(seg.modelData.key)
                }
            }
        }
    }
}
