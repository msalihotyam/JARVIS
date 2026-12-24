import QtQuick
import QtQuick.Shapes

// FACECARD1: the approval card of canvas frame 2. It draws the `card` record and calls
// face.cardTap / face.cardBasis; every rule (who may decide, the time left, the result) is the model's.
// ASTRAFIX3R: drawn as Astra's .decision: a dark card in every state, only the 36 px shield box is amber.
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
    readonly property color edge: t.color_border || t.color_line2
    readonly property real pad: t.space_18 || t.space_16
    readonly property real inner: Math.max(0, width - pad - pad)

    function str(v) { return typeof v === "string" ? v : "" }

    color: t.color_panel || t.color_surface1
    radius: t.radius_16 || t.radius_panel
    border.width: 1
    border.color: edge
    implicitHeight: col.height + t.space_16 + (buttons.active ? t.space_12 : t.space_16)   // 16 under the 36 px face
    Accessible.role: Accessible.Grouping
    Accessible.name: "Onay: " + title

    // MOTIONCARD1: a card that waits comes in once. The card only fades and the request text slides, so every
    // button is at its place from the first frame; a decided card (history) stands still.
    // Read from the record alone (not cardId): two properties change one after the other when a card is replaced.
    readonly property string arrival: c.waiting === true ? str(c.cardId) : ""
    Arrive {
        objectName: "cardArrive"
        target: root
        fromOpacity: 2 / (2 + 1)                       // R7: 0.6 or more, it can be pressed and read at once
        once: root.arrival !== "" ? "card:" + root.arrival : ""
    }
    Arrive {
        objectName: "cardSlide"
        target: request
        fromOpacity: 1
        dy: root.t.space_8
        once: root.arrival !== "" ? "request:" + root.arrival : ""
    }

    component Chip: Rectangle {
        id: chip
        property alias label: chipText.text
        property color ink
        property real room: root.inner
        readonly property real pad: root.t.space_10 * 2
        height: root.t.size_chip
        width: chipText.width + root.t.space_10 + root.t.space_10
        radius: root.t.radius_pill
        Text {
            id: chipText
            x: root.t.space_10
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

    component CardButton: Item {                        // the 44 px hit; the 36 px face is drawn inside it
        id: button
        property alias label: caption.text
        property alias border: face.border
        property color color: "transparent"
        property real radius: root.t.radius_9 || root.t.radius_button
        property real textSize: root.t.type_button_size || root.t.type_control_size
        property real textLine: root.t.type_button_line || root.t.type_control_line
        property color ink
        property real side: 0
        property int weight: Font.Normal
        readonly property bool hovered: area.containsMouse
        readonly property bool pressed: area.pressed
        signal tapped()
        height: root.t.size_control_min
        width: Math.max(root.t.size_control_min, caption.implicitWidth + 2 * side)
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Keys.onReturnPressed: tapped()
        Keys.onEnterPressed: tapped()
        Keys.onSpacePressed: tapped()
        Rectangle {
            id: face
            width: parent.width
            height: root.t.size_tab || root.t.size_control_min
            anchors.verticalCenter: parent.verticalCenter
            radius: button.radius
            color: button.color
        }
        Rectangle {
            visible: button.activeFocus
            anchors.fill: face
            anchors.margins: -root.t.space_4
            radius: button.radius + root.t.space_4
            color: "transparent"
            border.width: root.t.space_2 || root.t.space_4 / 2
            border.color: root.t.color_focus || root.t.color_accent
        }
        Text {
            id: caption
            anchors.centerIn: parent
            textFormat: Text.PlainText
            color: button.ink
            font.pixelSize: button.textSize
            font.weight: button.weight
            lineHeight: button.textLine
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
        x: root.pad
        y: root.t.space_16
        width: root.inner
        Item {
            id: top
            objectName: "cardTop"
            width: parent.width
            height: root.t.size_chip
            Row {
                id: left
                readonly property real room: top.width
                anchors.verticalCenter: parent.verticalCenter
                spacing: root.t.space_8
                Chip {
                    id: waitChip
                    objectName: "cardWaiting"
                    visible: root.waiting
                    label: "Senden onay bekliyor"
                    ink: root.t.color_warning || root.t.color_needs_you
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
        }
        Item { visible: request.visible; width: 1; height: root.t.space_12 }
        Row {                                           // Astra .request: the icon box, then title and body
            id: request
            visible: root.title !== "" || root.body !== "" || root.leftLabel !== ""
            width: parent.width
            spacing: root.t.space_12                    // canvas gap 13
            Rectangle {
                id: shield
                objectName: "cardShield"
                visible: root.waiting
                width: root.t.size_tab || root.t.size_control_min
                height: width
                radius: root.t.radius_11 || root.t.radius_control
                color: root.t.color_warn_bg || root.t.color_needs_you_surface
                Shape {
                    width: root.t.size_glyph
                    height: width
                    anchors.centerIn: parent
                    scale: root.t.space_20 / root.t.size_glyph     // the 18-unit path drawn at the 20 px icon size
                    ShapePath {
                        strokeWidth: root.t.ring_outer_w
                        strokeColor: root.t.color_warning || root.t.color_needs_you
                        fillColor: "transparent"
                        joinStyle: ShapePath.RoundJoin
                        PathSvg { path: "M9 1L16 4V8Q16 13 9 17Q2 13 2 8V4Z" }
                    }
                }
                Rectangle {
                    anchors.centerIn: parent
                    width: root.t.space_4
                    height: width
                    radius: 2
                    color: root.t.color_warning || root.t.color_needs_you
                }
            }
            Column {
                id: info
                width: Math.max(0, request.width - (shield.visible ? request.spacing + shield.width : 0))
                Item {
                    width: parent.width
                    height: Math.max(titleText.visible ? titleText.height : 0, leftText.visible ? leftText.height : 0)
                    Text {
                        id: titleText
                        objectName: "cardTitle"
                        visible: root.title !== ""
                        width: Math.max(0, parent.width - (leftText.visible ? leftText.width + root.t.space_8 : 0))
                        text: root.title
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        color: root.t.color_text1
                        font.pixelSize: root.t.type_topic_name_size || root.t.type_pane_title_size
                        font.weight: root.t.type_topic_name_weight_max || root.t.type_pane_title_weight
                        lineHeight: root.t.type_topic_name_line || root.t.type_pane_title_line
                        lineHeightMode: Text.FixedHeight
                    }
                    Text {                              // the time, right-aligned on the title's first line
                        id: leftText
                        objectName: "cardLeft"
                        visible: root.leftLabel !== ""
                        width: Math.min(implicitWidth, parent.width / 2)
                        anchors.right: parent.right
                        text: root.leftLabel
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: root.t.color_secondary || root.t.color_text2
                        font.pixelSize: root.t.type_meta_size || root.t.type_mono_size
                        lineHeight: titleText.lineHeight
                        lineHeightMode: Text.FixedHeight
                    }
                }
                Item { visible: titleText.visible && bodyText.visible; width: 1; height: root.t.space_4 }   // canvas 3
                Text {
                    id: bodyText
                    objectName: "cardBody"
                    visible: root.body !== ""
                    width: parent.width
                    text: root.body
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: root.t.color_secondary || root.t.color_text2
                    font.pixelSize: root.t.type_command_size || root.t.type_table_size
                    lineHeight: root.t.type_command_line || root.t.type_table_line
                    lineHeightMode: Text.FixedHeight
                }
            }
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
        Item { visible: buttons.active; width: 1; height: root.t.space_12 }   // 16 above the 36 px face
        Loader {
            id: buttons
            objectName: "cardButtons"
            active: root.decides
            visible: active
            width: parent.width
            sourceComponent: Item {
                readonly property bool wrapBasis: basis.visible && choices.width + basis.width + root.t.space_8 > width
                height: choices.height + (wrapBasis ? root.t.space_8 + basis.height : 0)
                Row {
                    id: choices
                    anchors.right: parent.right
                    spacing: root.t.space_8
                    CardButton {
                        objectName: "cardApprove"
                        label: "Onayla"
                        side: root.t.space_14                       // canvas pad 0 15
                        weight: Font.DemiBold
                        ink: root.t.color_on_action || root.t.color_accent_ink
                        color: !enabled ? root.t.color_dim_surface : pressed ? root.t.color_down_action || root.t.color_accent
                             : hovered ? root.t.color_over_action || root.t.color_accent : root.t.color_action || root.t.color_accent
                        Accessible.name: "Onayla: " + root.title
                        onTapped: face.cardTap(root.cardId, "approve")
                    }
                    CardButton {
                        objectName: "cardReject"
                        label: "Reddet"
                        side: root.t.space_14
                        weight: Font.Medium
                        ink: hovered ? root.t.color_text1 : root.t.color_text2
                        color: pressed ? root.t.color_pressed || root.t.color_surface2
                             : hovered ? root.t.color_hover || root.t.color_surface2 : "transparent"
                        border.width: 1
                        border.color: root.t.color_rim || root.t.color_line2
                        Accessible.name: "Reddet: " + root.title
                        onTapped: face.cardTap(root.cardId, "reject")
                    }
                }
                CardButton {                            // declared last so the tab order stays approve, reject, basis
                    id: basis
                    objectName: "cardBasis"
                    visible: root.basisAvailable
                    y: parent.wrapBasis ? choices.height + root.t.space_8 : 0
                    label: "Dayanağı göster"
                    side: root.t.space_8                    // canvas .details: left, 13 px, pad 0 8, hover surface2
                    textSize: root.t.type_caption_size || root.t.type_button_size || root.t.type_control_size
                    textLine: root.t.type_caption_line || root.t.type_button_line || root.t.type_control_line
                    weight: Font.Medium
                    ink: root.t.color_secondary || root.t.color_text2
                    color: pressed ? root.t.color_pressed || root.t.color_surface2 : hovered ? root.t.color_surface2 : "transparent"
                    Accessible.name: "Dayanağı göster: " + root.title
                    onTapped: face.cardBasis(root.cardId)
                }
            }
        }
    }
}
