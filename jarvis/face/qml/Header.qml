import QtQuick

// FACESHELL2: the reader / full header. Ring mark, focus label, status dot + word, then the two
// window buttons. It draws nothing whose function does not exist yet (no search, no topic switcher).
// FACECILA2: the window buttons are the canvas icon buttons; gaps and paddings follow Main/Tam.
Item {
    id: head
    objectName: "header"
    property bool full: false
    property bool sample: false
    signal fullToggled()
    signal shrink()
    readonly property var t: face.tokens
    readonly property int headHeight: 56
    readonly property int hit: 44
    readonly property int dotSize: t.space_6
    readonly property string mood: typeof face.ring === "string" ? face.ring : "idle"
    readonly property string word: face.link === "unreachable" ? "Predator'a ulaşılamıyor"
        : mood === "needs_you" ? "Senden bekliyor"
        : (mood === "thinking" || mood === "understanding") ? "Düşünüyor"
        : mood === "listening" ? "Dinliyor"
        : mood === "transcribing" ? "Yazıya çevriliyor" : "Hazır"   // DictBind ring words
    // FACECILA1: room for the focus label from the siblings' sizes only (never the Row's width: no loop)
    readonly property real labelRoom: Math.max(0, width - (full ? t.space_24 : t.space_20)
        - (full ? 0 : t.size_mark + t.space_8) - t.space_8 - dotSize - t.space_8 - wordText.implicitWidth
        - (sample ? t.space_8 + tag.implicitWidth : 0) - t.space_8 - buttons.width - t.space_8)
    implicitHeight: headHeight
    height: headHeight

    Row {
        anchors.left: parent.left
        anchors.leftMargin: head.full ? head.t.space_24 : head.t.space_20   // padding 0 8 0 20 (Tam: 24)
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.t.space_8                                             // the canvas header gap
        StatusRing {
            objectName: "headerMark"
            visible: !head.full                            // Tam: the middle header has no mark
            width: head.t.size_mark
            height: head.t.size_mark
            size: head.t.size_mark
            mood: head.mood
            reducedMotion: head.t.motion_medium === 0
            anchors.verticalCenter: parent.verticalCenter
        }
        Text {
            objectName: "focusLabel"
            anchors.verticalCenter: parent.verticalCenter
            width: Math.min(implicitWidth, head.labelRoom)
            text: typeof face.focusLabel === "string" && face.focusLabel !== "" ? face.focusLabel : "Proje · Konu"
            textFormat: Text.PlainText
            wrapMode: Text.NoWrap
            maximumLineCount: 1
            elide: Text.ElideRight
            color: head.t.color_text1
            font.pixelSize: head.t.type_control_size                       // the 14/20 header label
            lineHeight: head.t.type_control_line
            lineHeightMode: Text.FixedHeight
        }
        Rectangle {
            objectName: "statusDot"
            anchors.verticalCenter: parent.verticalCenter
            width: head.dotSize
            height: head.dotSize
            radius: head.dotSize / 2
            // FACECILA2FIX: the dot follows face.status.tone; green only for exactly "ok", any other tone
            // is busy (accent), as status_word's own unknown. Plain === chain: no prototype lookup.
            color: !face.status ? (face.link === "unreachable" ? head.t.color_error
                    : head.mood === "needs_you" ? head.t.color_needs_you : head.t.color_ok)
                : face.status.tone === "ok" ? head.t.color_ok
                : face.status.tone === "needs_you" ? head.t.color_needs_you
                : face.status.tone === "down" ? head.t.color_error : head.t.color_accent
        }
        Text {
            id: wordText
            objectName: "statusWord"
            anchors.verticalCenter: parent.verticalCenter
            text: face.status && typeof face.status.word === "string" ? face.status.word : head.word
            textFormat: Text.PlainText
            color: head.t.color_text3
            font.pixelSize: head.t.type_small_size
        }
        Text {
            id: tag
            objectName: "sampleTag"
            visible: head.sample
            anchors.verticalCenter: parent.verticalCenter
            text: "örnek veri"
            textFormat: Text.PlainText
            color: head.t.color_text3
            font.pixelSize: head.t.type_small_size
        }
    }

    Row {
        id: buttons
        anchors.right: parent.right
        anchors.rightMargin: head.t.space_8
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.t.space_8
        IconButton {
            objectName: "fullButton"
            icon: head.full ? "restore" : "full"
            label: head.full ? "Pencereye dön" : "Tam ekran"
            onActivated: head.fullToggled()
        }
        IconButton {
            objectName: "shrinkButton"
            icon: "ring"
            label: "Halkaya küçült"
            onActivated: head.shrink()
        }
    }

    Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: 1
        color: head.t.color_line1
    }
}
