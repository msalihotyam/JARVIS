import QtQuick
import QtQuick.Shapes

// FACECARD1: the approval card of canvas frame 2. It draws the `card` record and calls
// face.cardTap / face.cardBasis; every rule (who may decide, the time left, the result) is the model's.
Rectangle {
    id: root
    objectName: "approvalCard"
    property var card
    readonly property var t: face.tokens
    readonly property var c: card && typeof card === "object" ? card : ({})
    readonly property string cardId: str(c.cardId)
    readonly property string title: str(c.title)
    readonly property string body: str(c.body)
    readonly property string classLabel: str(c.classLabel)
    readonly property bool waiting: c.waiting === true
    readonly property string leftLabel: str(c.leftLabel)
    readonly property bool canDecide: c.canDecide === true
    readonly property string lockNote: str(c.lockNote)
    readonly property bool basisAvailable: c.basisAvailable === true
    readonly property string resultLabel: str(c.resultLabel)
    readonly property bool decides: waiting && canDecide && lockNote === ""
    readonly property color edge: waiting && canDecide ? t.color_needs_you_line : t.color_line2
    readonly property real inner: Math.max(0, width - t.space_20 - t.space_20)

    function str(v) { return typeof v === "string" ? v : "" }

    color: t.color_surface1
    radius: t.radius_panel
    border.width: 1
    border.color: edge
    implicitHeight: col.height + t.space_16 + t.space_16 + 2      // 16 top, 18 bottom
    Accessible.role: Accessible.Grouping
    Accessible.name: "Onay: " + title

    component Chip: Rectangle {
        id: chip
        property alias label: chipText.text
        property color ink
        property bool dot: false
        property real room: root.inner
        readonly property real pad: root.t.space_10 + root.t.space_10 + (dot ? root.t.space_6 + root.t.space_6 : 0)
        height: root.t.size_chip
        width: chipRow.width + root.t.space_10 + root.t.space_10
        radius: root.t.radius_pill
        Row {
            id: chipRow
            x: root.t.space_10
            anchors.verticalCenter: parent.verticalCenter
            spacing: root.t.space_6
            Rectangle {
                visible: chip.dot
                width: root.t.space_6
                height: root.t.space_6
                radius: 2
                color: chip.ink
                anchors.verticalCenter: parent.verticalCenter
            }
            Text {
                id: chipText
                width: Math.max(0, Math.min(implicitWidth, chip.room - chip.pad))
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: chip.ink
                font.pixelSize: root.t.type_label_size      // canvas .chip 500 12.5/16 (pixelSize is an int: 13)
                font.weight: Font.Medium
                lineHeight: root.t.type_label_line
                lineHeightMode: Text.FixedHeight
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }

    component CardButton: Rectangle {
        id: button
        property alias label: caption.text
        property color ink
        property real side: 0
        property int weight: Font.Normal
        readonly property bool hovered: area.containsMouse
        signal tapped()
        height: root.t.size_control_min
        width: Math.max(root.t.size_control_min, caption.implicitWidth + 2 * side)
        radius: root.t.radius_button
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Keys.onReturnPressed: tapped()
        Keys.onEnterPressed: tapped()
        Keys.onSpacePressed: tapped()
        Text {
            id: caption
            anchors.centerIn: parent
            textFormat: Text.PlainText
            color: button.ink
            font.pixelSize: root.t.type_control_size
            font.weight: button.weight
            lineHeight: root.t.type_control_line
            lineHeightMode: Text.FixedHeight
        }
        MouseArea {
            id: area
            objectName: button.objectName + "Area"
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: button.tapped()
        }
    }

    Column {
        id: col
        objectName: "cardColumn"
        x: root.t.space_20
        y: root.t.space_16
        width: root.inner
        Item {
            id: top
            objectName: "cardTop"
            width: parent.width
            height: root.t.size_chip
            Row {
                id: left
                readonly property real room: Math.max(0, top.width - (leftText.visible ? leftText.width + root.t.space_8 : 0))
                anchors.verticalCenter: parent.verticalCenter
                spacing: root.t.space_8
                Chip {
                    id: waitChip
                    objectName: "cardWaiting"
                    visible: root.waiting
                    label: "Senden onay bekliyor"
                    dot: true
                    ink: root.t.color_needs_you
                    color: root.t.color_needs_you_surface
                    room: left.room
                }
                Chip {
                    id: classChip
                    objectName: "cardClass"
                    visible: root.classLabel !== ""
                    label: root.classLabel
                    ink: root.t.color_text2
                    color: root.t.color_surface2
                    room: Math.max(0, left.room - (waitChip.visible ? waitChip.width + root.t.space_8 : 0))
                }
                Text {
                    objectName: "cardResult"
                    visible: !root.waiting && root.resultLabel !== ""
                    width: Math.max(0, Math.min(implicitWidth, left.room - (classChip.visible ? classChip.width + root.t.space_8 : 0)))
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.resultLabel
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: root.t.color_text3
                    font.pixelSize: root.t.type_meta_size
                    lineHeight: root.t.type_meta_line
                    lineHeightMode: Text.FixedHeight
                }
            }
            Text {
                id: leftText
                objectName: "cardLeft"
                visible: root.leftLabel !== ""
                width: Math.min(implicitWidth, parent.width / 2)
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                text: root.leftLabel
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: root.t.color_text2
                font.family: root.t.type_family_mono
                font.pixelSize: root.t.type_mono_size
                font.weight: root.t.type_mono_weight
                lineHeight: root.t.type_mono_line
                lineHeightMode: Text.FixedHeight
            }
        }
        Item { visible: titleText.visible; width: 1; height: root.t.space_12 }
        Text {
            id: titleText
            objectName: "cardTitle"
            visible: root.title !== ""
            width: parent.width
            text: root.title
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: root.t.color_text1
            font.pixelSize: root.t.type_pane_title_size
            font.weight: root.t.type_pane_title_weight
            lineHeight: root.t.type_pane_title_line
            lineHeightMode: Text.FixedHeight
        }
        Item { visible: bodyText.visible; width: 1; height: root.t.space_6 }
        Text {
            id: bodyText
            objectName: "cardBody"
            visible: root.body !== ""
            width: parent.width
            text: root.body
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: root.t.color_text_soft
            font.pixelSize: root.t.type_cell_size
            lineHeight: root.t.type_cell_line
            lineHeightMode: Text.FixedHeight
        }
        Item { visible: lock.active; width: 1; height: root.t.space_10 }
        Loader {
            id: lock
            objectName: "cardLock"
            active: root.lockNote !== ""
            visible: active
            width: parent.width
            sourceComponent: Row {
                spacing: root.t.space_8
                Shape {
                    objectName: "cardLockGlyph"
                    width: root.t.size_glyph
                    height: root.t.size_glyph
                    ShapePath {
                        strokeColor: root.t.color_needs_you
                        strokeWidth: root.t.ring_outer_w
                        fillColor: "transparent"
                        PathSvg { path: "M5 8h8a1.5 1.5 0 0 1 1.5 1.5v4.5a1.5 1.5 0 0 1 -1.5 1.5h-8a1.5 1.5 0 0 1 -1.5 -1.5v-4.5a1.5 1.5 0 0 1 1.5 -1.5z" }
                        PathSvg { path: "M6 8V5.5a3 3 0 0 1 6 0V8" }
                    }
                }
                Text {
                    objectName: "cardLockNote"
                    width: Math.max(0, lock.width - root.t.size_glyph - root.t.space_8)
                    text: root.lockNote
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: root.t.color_needs_you
                    font.pixelSize: root.t.type_cell_size
                    lineHeight: root.t.type_cell_line
                    lineHeightMode: Text.FixedHeight
                }
            }
        }
        Item { visible: buttons.active; width: 1; height: root.t.space_14 }
        Loader {
            id: buttons
            objectName: "cardButtons"
            active: root.decides
            visible: active
            width: parent.width
            sourceComponent: Item {
                height: root.t.size_control_min
                Row {
                    spacing: root.t.space_10
                    CardButton {
                        objectName: "cardApprove"
                        label: "Onayla"
                        side: root.t.space_16 + 2
                        weight: Font.DemiBold
                        ink: root.t.color_accent_ink
                        color: root.t.color_accent
                        Accessible.name: "Onayla: " + root.title
                        onTapped: face.cardTap(root.cardId, "approve")
                    }
                    CardButton {
                        objectName: "cardReject"
                        label: "Reddet"
                        side: root.t.space_14
                        weight: Font.Medium
                        ink: root.t.color_text1
                        color: hovered ? root.t.color_surface2 : "transparent"
                        border.width: 1
                        border.color: root.t.color_line2
                        Accessible.name: "Reddet: " + root.title
                        onTapped: face.cardTap(root.cardId, "reject")
                    }
                }
                CardButton {
                    objectName: "cardBasis"
                    visible: root.basisAvailable
                    anchors.right: parent.right
                    label: "Dayanağı göster"
                    side: root.t.space_14                   // canvas ghost .gb: 500, pad 0 14, hover surface2
                    weight: Font.Medium
                    ink: root.t.color_text2
                    color: hovered ? root.t.color_surface2 : "transparent"
                    Accessible.name: "Dayanağı göster: " + root.title
                    onTapped: face.cardBasis(root.cardId)
                }
            }
        }
    }
}
