import QtQuick

// FACEPAIRCODE1B: the one-time pairing code card of the Predator window (QML CONTRACT 18). It only draws
// face.pairCode and calls face.pairCodeHide(); a missing key reads as empty / false. No copy button and no
// selection: the code is typed on the other PC.
Item {
    id: root
    objectName: "pairCodeRoot"
    readonly property var t: face.tokens
    readonly property var p: face.pairCode && typeof face.pairCode === "object" ? face.pairCode : ({})
    readonly property bool shown: p.visible === true
    readonly property string code: str(p.codeText)
    readonly property string leftLabel: str(p.leftLabel)
    readonly property string note: str(p.note)

    function str(v) { return typeof v === "string" ? v : "" }
    function closeCard() { face.pairCodeHide() }
    readonly property bool held: loader.activeFocus   // stays true after the card went
    function takeFocus() { if (loader.item) loader.item.forceActiveFocus(Qt.TabFocusReason) }   // the card itself acts on no key

    width: shown ? loader.width : 0
    height: shown ? loader.height : 0
    implicitWidth: width
    implicitHeight: height

    // MOTIONPAGE1: a slide only, no fade: the code can be read from the first frame
    Arrive { id: arrive; objectName: "pairCodeArrive"; target: loader; dy: root.t.space_8; fromOpacity: 1 }

    Loader {
        id: loader
        objectName: "pairCodeLoader"
        active: root.shown                                  // hidden: no card and no Text object at all
        onLoaded: arrive.play()                             // once per card; the time left loads nothing
        onActiveChanged: if (!active) arrive.settle()
        sourceComponent: Rectangle {
            id: card
            objectName: "pairCodeCard"
            width: root.t.space_24 * 15                     // 360 per ÖN specs-30c
            height: column.implicitHeight + 2 * root.t.space_20
            color: root.t.color_surface1
            radius: root.t.radius_panel
            border.width: 1
            border.color: root.t.color_accent_line
            activeFocusOnTab: true
            Accessible.role: Accessible.Grouping
            Accessible.name: "Eşleştirme kodu, " + root.leftLabel + " kaldı"

            Column {
                id: column
                objectName: "pairCodeColumn"
                x: root.t.space_20
                y: root.t.space_20
                width: card.width - 2 * root.t.space_20
                spacing: root.t.space_10

                Text {
                    objectName: "pairCodeCaption"
                    width: parent.width
                    text: "Eşleştirme kodu"
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: root.t.color_text3
                    font.pixelSize: root.t.type_label_size
                    font.weight: root.t.type_label_weight
                    font.capitalization: root.t.type_label_caps
                    font.letterSpacing: root.t.type_label_spacing_em * root.t.type_label_size
                    lineHeight: root.t.type_label_line
                    lineHeightMode: Text.FixedHeight
                }
                Text {
                    objectName: "pairCodeText"
                    visible: root.code !== ""
                    width: parent.width
                    text: root.code
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    color: root.t.color_text1
                    font.family: root.t.type_family_mono
                    font.pixelSize: root.t.type_num_size
                    font.weight: root.t.type_num_weight
                    lineHeight: root.t.type_num_line
                    lineHeightMode: Text.FixedHeight
                    Accessible.name: root.code              // the digits live only here
                }
                Row {
                    objectName: "pairCodeLeftRow"
                    visible: root.leftLabel !== ""
                    width: parent.width
                    Text {
                        objectName: "pairCodeLeft"
                        width: parent.width
                        text: root.leftLabel + " kaldı"
                        textFormat: Text.PlainText
                        wrapMode: Text.WrapAnywhere
                        color: root.t.color_text2
                        font.family: root.t.type_family_mono
                        font.pixelSize: root.t.type_mono_size
                        font.weight: root.t.type_mono_weight
                        lineHeight: root.t.type_mono_line
                        lineHeightMode: Text.FixedHeight
                    }
                }
                Text {
                    objectName: "pairCodeNote"
                    visible: root.note !== ""
                    width: parent.width
                    text: root.note
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: root.t.color_text_soft
                    font.pixelSize: root.t.type_meta_size
                    lineHeight: root.t.type_meta_line
                    lineHeightMode: Text.FixedHeight
                }
                Rectangle {
                    objectName: "pairCodeClose"
                    width: Math.max(root.t.size_control_min, closeLabel.implicitWidth + 2 * root.t.space_14)
                    height: root.t.size_control_min
                    radius: root.t.radius_button
                    color: closeArea.containsMouse ? root.t.color_surface2 : "transparent"
                    border.width: 1
                    border.color: root.t.color_line2
                    activeFocusOnTab: true
                    Accessible.role: Accessible.Button
                    Accessible.name: "Kapat"
                    Keys.onReturnPressed: root.closeCard()
                    Keys.onEnterPressed: root.closeCard()
                    Keys.onSpacePressed: root.closeCard()
                    Text {
                        id: closeLabel
                        objectName: "pairCodeCloseLabel"
                        anchors.centerIn: parent
                        text: "Kapat"
                        textFormat: Text.PlainText
                        color: root.t.color_text1
                        font.pixelSize: root.t.type_control_size
                        lineHeight: root.t.type_control_line
                        lineHeightMode: Text.FixedHeight
                    }
                    MouseArea {
                        id: closeArea
                        objectName: "pairCodeCloseArea"
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.closeCard()
                    }
                }
            }
        }
    }
}
