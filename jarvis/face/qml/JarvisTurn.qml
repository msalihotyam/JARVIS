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
    property bool collapsed: false              // set by the view: the answer shows its first block
    signal collapseToggled()                    // the view keeps the state per entryId; the delegate may be destroyed
    property string cardId                      // a key into face.cards; never drawn
    readonly property var card: pick(face.cards, cardId)
    readonly property var notice: pick(face.notices, entryId)
    implicitHeight: content.height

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
            height: turn.tk.type_meta_line
            spacing: turn.tk.space_10
            Text {
                objectName: "jarvisWho"
                anchors.verticalCenter: parent.verticalCenter
                text: "JARVIS"
                textFormat: Text.PlainText
                color: turn.tk.color_accent
                font.weight: Font.DemiBold
                font.pixelSize: turn.tk.type_meta_size
            }
            Text {
                objectName: "jarvisTime"
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, Math.max(0, content.width - x - (readTime.visible ? readTime.width + parent.spacing : 0)))
                elide: Text.ElideRight
                text: turn.time
                textFormat: Text.PlainText
                color: turn.tk.color_text3
                font.pixelSize: turn.tk.type_meta_size
            }
            Text {
                id: readTime
                objectName: "readTime"
                visible: turn.readMinutes > 0
                anchors.verticalCenter: parent.verticalCenter
                text: qsTr("yaklaşık %1 dk okuma").arg(turn.readMinutes)
                textFormat: Text.PlainText
                color: turn.tk.color_text3
                font.pixelSize: turn.tk.type_meta_size
            }
        }

        Blocks {
            objectName: "answerBlocks"
            width: content.width
            blocks: turn.blocks
            collapsed: turn.collapsed
            hitMin: turn.hitMin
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
                sourceComponent: NoticeBar { notice: turn.notice }
            }
        }

        Row {
            objectName: "answerActions"
            TextButton {
                objectName: "copyButton"
                hitMin: turn.hitMin
                label: qsTr("Kopyala")
                onActivated: face.copyText(turn.entryId)
            }
            TextButton {
                objectName: "collapseButton"
                hitMin: turn.hitMin
                label: turn.collapsed ? qsTr("Genişlet") : qsTr("Daralt")
                onActivated: turn.collapseToggled()
            }
            TextButton {
                objectName: "readAloudButton"
                visible: face.readAloudAvailable === true   // its own flag: talkAvailable is dictation
                hitMin: turn.hitMin
                label: qsTr("Sesli oku")
                onActivated: face.talkToggle(turn.entryId)
            }
        }
    }

    component TextButton: Item {
        id: button
        property int hitMin
        property string label
        property string accessibleName: label
        signal activated()
        implicitWidth: Math.max(hitMin, caption.implicitWidth + face.tokens.space_10 * 2)
        implicitHeight: hitMin
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Text {
            id: caption
            anchors.centerIn: parent
            text: button.label
            textFormat: Text.PlainText
            color: area.containsMouse ? face.tokens.color_text1 : face.tokens.color_text2
            font.pixelSize: face.tokens.type_control_size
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
