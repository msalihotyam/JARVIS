import QtQuick

// JARVIS's answer: no panel, open article text, then a row of text buttons. The buttons only call face slots.
Item {
    id: turn
    objectName: "jarvisTurn"
    readonly property var tk: face.tokens
    property int hitMin
    property string entryId
    property string time
    property int readMinutes                    // 0: hide the reading time
    property var blocks: []
    property var chips: []                      // CHATFILEUI1: the reply's files
    property bool collapsed: false              // set by the view: a long answer is clipped to size_salih_clamp_lines lines
    signal collapseToggled()                    // the view keeps the state per entryId; the delegate may be destroyed
    property string cardId                      // a key into face.cards; never drawn
    readonly property var card: pick(face.cards, cardId)
    readonly property var notice: pick(face.notices, entryId)
    implicitHeight: content.height
    HoverHandler { id: hover }                  // MSGACTIONS1: the action row shows while the pointer is over the turn
    readonly property var tables: {             // FACEEXPORT1: the shown table blocks' indexes, one save button each
        const out = []
        const list = turn.blocks
        if (list !== null && typeof list === "object" && typeof list.length === "number")
            for (let i = 0; i < list.length; i++)
                if (list[i] !== null && typeof list[i] === "object" && list[i].t === "table")
                    out.push(i)
        return out
    }

    function exportAsk(blockIndex) {            // the save dialog lives in the window; this file opens no file
        const w = turn.Window.window
        if (w !== null && w !== undefined && typeof w.openExport === "function")
            w.openExport(turn.entryId, blockIndex)
    }
    function openAsk(blockIndex, from, back) {      // BLOCKVIEW1: the large view and the menu live in the window too
        const w = turn.Window.window
        if (w !== null && w !== undefined && typeof w.openBlock === "function")
            w.openBlock(turn.entryId, blockIndex, from, back)
    }
    function menuAsk(blockIndex, from, x, y) {
        const w = turn.Window.window
        if (w !== null && w !== undefined && typeof w.openBlockMenu === "function")
            w.openBlockMenu(turn.entryId, blockIndex, from, x, y)
    }

    function pick(map, key) {                   // a map that is not an object, or a missing key, reads as none
        return map !== null && typeof map === "object" && typeof key === "string" && key !== ""
            && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined
    }

    Column {
        id: content
        width: turn.width
        spacing: turn.tk.space_8

        Row {
            objectName: "jarvisMeta"
            height: turn.tk.type_caption_line || turn.tk.type_meta_line
            spacing: turn.tk.space_10
            Text {
                objectName: "jarvisWho"
                anchors.verticalCenter: parent.verticalCenter
                text: "JARVIS"
                textFormat: Text.PlainText
                color: turn.tk.color_accent
                font.weight: Font.DemiBold
                font.pixelSize: turn.tk.type_caption_size || turn.tk.type_meta_size
            }
            Text {
                objectName: "jarvisTime"
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, Math.max(0, content.width - x - (readTime.visible ? readTime.width + parent.spacing : 0)))
                elide: Text.ElideRight
                text: turn.time
                textFormat: Text.PlainText
                color: turn.tk.color_text3
                font.pixelSize: turn.tk.type_message_time_size || turn.tk.type_meta_size
            }
            Text {
                id: readTime
                objectName: "readTime"
                visible: turn.readMinutes > 0
                anchors.verticalCenter: parent.verticalCenter
                text: qsTr("yaklaşık %1 dk okuma").arg(turn.readMinutes)
                textFormat: Text.PlainText
                color: turn.tk.color_text3
                font.pixelSize: turn.tk.type_message_time_size || turn.tk.type_meta_size
            }
        }

        // Blocks owns the chart slot. Only a chart with labels and series has a delegate.
        Item {                                  // MSGACTIONS1: Daralt clips a long answer like the salihClamp; all blocks stay drawn
            id: answerClamp
            objectName: "answerClamp"
            readonly property real lineH: metrics.lineSpacing
            readonly property real limit: lineH * (turn.tk.size_salih_clamp_lines || 0)
            readonly property bool truncated: limit > 0 && answerBlocks.height > limit + lineH / 2   // a pre-K55 token set: no clamp
            width: content.width
            height: truncated && turn.collapsed ? limit : answerBlocks.height
            clip: truncated && turn.collapsed
            FontMetrics { id: metrics; font.pixelSize: turn.tk.type_turn_size }
            Blocks {
                id: answerBlocks
                objectName: "answerBlocks"
                width: content.width
                blocks: turn.blocks
                hitMin: turn.hitMin
                entryId: turn.entryId
                onOpenAsked: (index, from, back) => turn.openAsk(index, from, back)
                onMenuAsked: (index, from, x, y) => turn.menuAsk(index, from, x, y)
            }
        }

        Flow {                                  // CHATFILEUI1: always shown, unlike the hover row below
            id: outputs
            objectName: "outputChips"
            visible: files.count > 0
            width: content.width
            spacing: turn.tk.space_8
            Repeater {
                id: files
                model: turn.chips
                OutputChip {
                    required property int index
                    required property var modelData
                    entryId: turn.entryId
                    place: index
                    item: modelData
                }
            }
        }
        Text {                                  // one line for the last Aç / İndir on this row
            objectName: "outputNotice"
            readonly property var note: face.outputNotice
            readonly property bool mine: note !== null && typeof note === "object"
                && note.entryId === turn.entryId && typeof note.text === "string"
            visible: outputs.visible && mine
            width: content.width
            text: mine ? note.text : ""
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: turn.tk.color_text3
            font.pixelSize: turn.tk.type_meta_size
            Accessible.role: Accessible.StaticText
            Accessible.name: text
        }

        Item {                                  // the Column's spacing plus the offset makes the design gap
            objectName: "cardSlot"
            visible: cardLoader.active
            width: content.width
            height: cardLoader.y + cardLoader.height
            Loader {
                id: cardLoader
                y: turn.tk.space_16 - content.spacing
                width: parent.width
                active: turn.card !== undefined     // no card, no ApprovalCard object at all
                sourceComponent: ApprovalCard { card: turn.card }
            }
        }

        Item {
            objectName: "noticeSlot"
            visible: noticeLoader.active
            width: content.width
            height: noticeLoader.y + noticeLoader.height
            Loader {
                id: noticeLoader
                y: turn.tk.space_12 - content.spacing
                width: parent.width
                active: turn.notice !== undefined
                sourceComponent: NoticeBar {
                    notice: turn.notice
                    entryId: turn.entryId
                    color: isError ? t.color_danger_bg || t.color_danger_surface : t.color_surface1
                    radius: isError && t.radius_16 ? t.radius_16 : t.radius_button
                    border.color: isError ? t.color_danger || t.color_danger_line : t.color_line2
                }
            }
        }

        Item {                                  // MOTIONMSG1: the helpers fade this wrapper, the row below keeps its bindings
            id: actionsFade
            objectName: "answerActionsFade"
            width: content.width
            height: actions.height
            Arrive { id: actionsIn; objectName: "actionsIn"; target: actionsFade; quick: true }
            Leave { id: actionsOut; objectName: "actionsOut"; target: actionsFade; quick: true }
            Flow {  // FACEEXPORT1FIX3 CDX F4: one save button per table wraps inside the reading column
                id: actions
                objectName: "answerActions"
                // MSGACTIONS1: hover or a focused button shows the row; hidden it keeps its height and takes no input
                readonly property bool focusInside: {
                    for (let i = turn.Window.activeFocusItem; i !== null && i !== undefined; i = i.parent)
                        if (i === actions)
                            return true
                    return false
                }
                readonly property bool shown: hover.hovered || focusInside
                width: content.width
                spacing: turn.tk.space_4
                opacity: shown || actionsOut.running ? 1 : 0    // the fade itself is drawn on the wrapper
                onShownChanged: shown ? actionsIn.play() : actionsOut.play()
                enabled: shown
                TextButton {
                    objectName: "copyButton"
                    hitMin: turn.hitMin
                    icon: "copy"
                    label: qsTr("Kopyala")
                    onActivated: face.copyText(turn.entryId)
                }
                TextButton {
                    objectName: "exportButton"
                    visible: face.exportAvailable === true  // FACEEXPORT1: the local or a loopback window only
                    hitMin: turn.hitMin
                    label: qsTr("Dışa aktar")
                    onActivated: turn.exportAsk(-1)
                }
                Repeater {
                    objectName: "exportTables"
                    model: face.exportAvailable === true ? turn.tables : []
                    TextButton {
                        required property int index
                        required property int modelData
                        objectName: "exportTableButton"
                        hitMin: turn.hitMin
                        label: qsTr("Tablo %1 kaydet").arg(index + 1)
                        onActivated: turn.exportAsk(modelData)
                    }
                }
                TextButton {
                    objectName: "collapseButton"
                    visible: answerClamp.truncated          // MSGACTIONS1: only a long answer can be clipped
                    hitMin: turn.hitMin
                    icon: turn.collapsed ? "" : "collapse"  // the canvas has no Genişlet glyph
                    label: turn.collapsed ? qsTr("Genişlet") : qsTr("Daralt")
                    onActivated: turn.collapseToggled()
                }
                TextButton {
                    objectName: "readAloudButton"
                    // FACESPEAKBIND1B: Yazılı only; in Sesli mode the answer is read by itself
                    visible: face.readAloudAvailable === true && !(face.composer !== null && typeof face.composer === "object"
                                                                   && face.composer.mode === "sesli")
                    hitMin: turn.hitMin
                    icon: "readAloud"
                    label: qsTr("Sesli oku")
                    onActivated: face.speakEntry(turn.entryId)
                }
            }
        }
    }

    // Keep the full hit target around the smaller neutral face.
    component TextButton: Item {
        id: button
        property int hitMin
        property string icon                    // a FaceIcon name; empty: the caption alone
        property string label
        property string accessibleName: label
        signal activated()
        readonly property var t: face.tokens
        readonly property int lead: icon !== "" ? t.space_12 + t.space_16 + t.space_8 : t.space_12
        implicitWidth: Math.max(hitMin, lead + caption.implicitWidth + t.space_12)
        implicitHeight: hitMin
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Accessible.onPressAction: button.activated()
        Text {
            id: caption
            x: button.lead
            anchors.verticalCenter: parent.verticalCenter
            text: button.label
            textFormat: Text.PlainText
            color: !button.enabled ? button.t.color_disabled || button.t.color_disabled_glyph
                 : area.containsMouse ? button.t.color_text1 : button.t.color_muted || button.t.color_text2
            font.weight: Font.Medium
            font.pixelSize: button.t.type_button_size || button.t.type_control_size
        }
        FaceIcon {
            objectName: "actionIcon"
            x: button.t.space_12
            anchors.verticalCenter: parent.verticalCenter
            width: button.t.space_16
            height: button.t.space_16
            visible: button.icon !== ""
            name: button.icon
            size: button.t.space_20             // the 16 unit canvas glyph at scale 1
            color: caption.color
        }
        Loader {                                // the hover fill; a Loader, so an idle answer holds no Rectangle
            anchors.centerIn: parent
            width: parent.width
            height: button.t.space_32 || button.hitMin
            z: -1
            active: button.enabled && (area.containsMouse || button.activeFocus)
            sourceComponent: Rectangle {
                radius: button.t.radius_8 || button.t.radius_button
                color: area.pressed ? button.t.color_pressed || button.t.color_surface2
                     : area.containsMouse ? button.t.color_hover || button.t.color_surface2 : "transparent"
                border.width: button.activeFocus ? button.t.space_2 || button.t.space_4 / 2 : 0
                border.color: button.t.color_focus || button.t.color_accent
            }
        }
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: button.activated()
        }
    }
}
