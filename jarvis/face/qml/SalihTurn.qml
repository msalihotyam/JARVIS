import QtQuick

// Salih's turn uses a right-aligned bubble. Its single plain "p" block is never parsed as markdown.
// A notice for the row sits below the panel, outside it.
Item {
    id: turn
    readonly property var tk: face.tokens
    readonly property bool bubble: tk.color_bubble !== undefined
    // Keep a 12% gutter, using the same percentage scale as the board.
    readonly property real gutter: bubble ? Math.ceil(width * tk.space_12 / (tk.space_10 * tk.space_10)) : 0
    property int hitMin
    property string entryId                     // a key into face.notices; never drawn
    readonly property var notice: pick(face.notices, entryId)
    property string sourceLabel
    property string time
    property int voiceSeconds: -1               // -1: not a voice turn
    property var blocks: []
    property var chips: []                      // FACEATTCHIP1: the row's attachment chips

    function clock(seconds) {                   // m:ss, or h:mm:ss past an hour
        var d = new Date(0)
        d.setUTCSeconds(seconds)
        var ss = ("0" + d.getUTCSeconds()).slice(-2)
        if (d.getUTCHours() > 0)
            return d.getUTCHours() + ":" + ("0" + d.getUTCMinutes()).slice(-2) + ":" + ss
        return d.getUTCMinutes() + ":" + ss
    }
    function pick(map, key) {                   // a map that is not an object, or a missing key, reads as none
        return map !== null && typeof map === "object" && typeof key === "string" && key !== ""
            && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined
    }

    implicitHeight: panel.height + (noticeLoader.active ? noticeLoader.y - panel.height + noticeLoader.height : 0)

    Rectangle {                                 // drawn first, so the content above lies on it
        id: panel
        objectName: "salihTurn"
        x: turn.gutter
        width: turn.width - x
        height: content.y + content.height + turn.tk.space_12
        color: turn.tk.color_bubble || turn.tk.color_surface1
        border.color: turn.tk.color_line1
        border.width: turn.bubble ? 0 : 1
        radius: turn.tk.radius_18 || turn.tk.radius_panel
        bottomRightRadius: turn.tk.radius_4 || radius
    }

    Loader {
        id: noticeLoader
        y: panel.height + turn.tk.space_12
        width: turn.width
        active: turn.notice !== undefined       // no notice, no NoticeBar object at all
        sourceComponent: NoticeBar { notice: turn.notice }
    }

    Column {
        id: content
        objectName: "salihContent"
        x: panel.x + turn.tk.space_20
        y: turn.tk.space_14
        width: Math.max(0, panel.width - turn.tk.space_20 * 2)
        spacing: turn.tk.space_8                // the canvas body p margin-top 8

        Row {
            objectName: "salihMeta"
            height: turn.tk.type_meta_line
            spacing: turn.tk.space_10           // the canvas meta gap 10
            Text {
                objectName: "salihWho"
                anchors.verticalCenter: parent.verticalCenter
                text: qsTr("Sen")
                textFormat: Text.PlainText
                color: turn.tk.color_text1
                font.weight: Font.DemiBold
                font.pixelSize: turn.tk.type_caption_size || turn.tk.type_meta_size
            }
            Rectangle {
                objectName: "sourcePill"
                visible: turn.sourceLabel !== ""
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(sourceText.implicitWidth + turn.tk.space_8 * 2, content.width / 2)
                height: turn.tk.type_meta_line
                radius: turn.tk.radius_pill
                color: turn.tk.color_surface2
                Text {
                    id: sourceText
                    anchors.centerIn: parent
                    width: Math.max(0, parent.width - turn.tk.space_8 * 2)
                    elide: Text.ElideRight
                    text: turn.sourceLabel
                    textFormat: Text.PlainText
                    color: turn.tk.color_text2
                    font.pixelSize: turn.tk.font_size_pill || turn.tk.type_meta_size   // FACECILA4B EK4; a pre-K55 token set keeps the meta size
                }
            }
            Text {
                objectName: "salihTime"
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, Math.max(0, content.width - x - (voiceMeta.visible ? voiceMeta.width + parent.spacing : 0)))
                elide: Text.ElideRight
                text: turn.time
                textFormat: Text.PlainText
                color: turn.tk.color_text3
                font.pixelSize: turn.tk.type_message_time_size || turn.tk.type_meta_size
            }
            Row {
                id: voiceMeta
                objectName: "voiceMeta"
                visible: turn.voiceSeconds >= 0
                anchors.verticalCenter: parent.verticalCenter
                spacing: turn.tk.space_4
                Item {                          // the small mic glyph: a capsule on a base line
                    objectName: "micGlyph"
                    anchors.verticalCenter: parent.verticalCenter
                    width: turn.tk.space_8
                    height: turn.tk.space_12
                    Rectangle {
                        x: 1
                        width: turn.tk.space_6
                        height: turn.tk.space_8
                        radius: width / 2
                        color: "transparent"
                        border.color: turn.tk.color_text3
                        border.width: 1
                    }
                    Rectangle { y: turn.tk.space_10; width: turn.tk.space_8; height: 1; color: turn.tk.color_text3 }
                }
                Text {
                    objectName: "voiceText"
                    anchors.verticalCenter: parent.verticalCenter
                    text: qsTr("sesli · %1").arg(turn.clock(turn.voiceSeconds))
                    textFormat: Text.PlainText
                    color: turn.tk.color_text3
                    font.pixelSize: turn.tk.type_meta_size
                }
            }
        }

        Item {                                      // FACECILA4B EK1: the text, clipped at size_salih_clamp_lines lines until expanded
            id: clampBox
            objectName: "salihClamp"
            property bool expanded: false           // view-local: a new delegate starts clamped
            readonly property real lineH: metrics.lineSpacing   // the Run text: the default family at type_turn_size
            readonly property real limit: lineH * (turn.tk.size_salih_clamp_lines || 0)
            readonly property bool truncated: limit > 0 && salihBlocks.height > limit + lineH / 2   // a pre-K55 token set: no clamp
            width: content.width
            height: truncated && !expanded ? limit : salihBlocks.height
            clip: truncated && !expanded
            FontMetrics { id: metrics; font.pixelSize: turn.tk.type_turn_size }
            Blocks {
                id: salihBlocks
                objectName: "salihBlocks"
                width: content.width
                blocks: turn.blocks
                salih: true
                hitMin: turn.hitMin
            }
        }
        Item {                                      // FACECILA4B EK1/EK6: the canvas .gb ghost button, 28 high in a 44 hit
            id: expandButton
            objectName: "salihExpand"
            visible: clampBox.truncated
            readonly property int lead: turn.tk.space_8 + turn.tk.space_16 + turn.tk.space_8
            property string accessibleName: clampBox.expanded ? qsTr("Daralt") : qsTr("Tamamını göster")
            Accessible.role: Accessible.Button
            Accessible.name: accessibleName
            width: Math.min(content.width, Math.max(turn.hitMin, lead + expandCaption.implicitWidth + turn.tk.space_8))
            height: turn.hitMin
            Loader {                                // the hover fill, the visual 28 centred in the hit
                objectName: "salihExpandFace"
                anchors.verticalCenter: parent.verticalCenter
                width: parent.width
                height: turn.tk.size_ghost_h || 0
                active: expandArea.containsMouse
                sourceComponent: Rectangle {
                    radius: turn.tk.radius_8 || turn.tk.radius_button
                    color: (expandArea.pressed ? turn.tk.color_pressed : turn.tk.color_hover) || turn.tk.color_surface2
                }
            }
            FaceIcon {
                objectName: "salihExpandIcon"
                x: turn.tk.space_8
                anchors.verticalCenter: parent.verticalCenter
                width: turn.tk.space_16
                height: turn.tk.space_16
                name: clampBox.expanded ? "collapse" : "expand"   // Daralt: "collapse" is "expand" turned 180° (EK2)
                size: turn.tk.space_20              // the 16 unit canvas glyph at scale 1
                color: expandCaption.color
            }
            Text {
                id: expandCaption
                objectName: "salihExpandText"
                x: expandButton.lead
                anchors.verticalCenter: parent.verticalCenter
                width: Math.max(0, expandButton.width - x)
                elide: Text.ElideRight
                text: expandButton.accessibleName
                textFormat: Text.PlainText
                color: expandArea.containsMouse ? turn.tk.color_text1 : turn.tk.color_muted || turn.tk.color_text2
                font.weight: Font.Medium
                font.pixelSize: turn.tk.type_meta_size
            }
            MouseArea {
                id: expandArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: clampBox.expanded = !clampBox.expanded
            }
        }
        Flow {                                      // FACEATTCHIP1: this turn's attachment chips (row variant)
            id: chipFlow
            objectName: "salihChips"
            width: content.width
            spacing: turn.tk.space_6
            visible: turn.chips !== null && typeof turn.chips === "object" && turn.chips.length > 0
            Repeater {
                model: chipFlow.visible ? turn.chips : []
                AttachChip {
                    required property var modelData
                    item: modelData
                }
            }
        }
    }
}
