import QtQuick

// FACESHELL2: the reader / full header. Ring mark, focus label, status dot + word, then the two
// window buttons. It draws nothing whose function does not exist yet (no search, no topic switcher).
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
    readonly property int dotSize: 8
    readonly property string mood: typeof face.ring === "string" ? face.ring : "idle"
    readonly property string word: face.link === "unreachable" ? "Predator'a ulaşılamıyor"
        : mood === "needs_you" ? "Senden bekliyor"
        : (mood === "thinking" || mood === "understanding") ? "Düşünüyor"
        : mood === "listening" ? "Dinliyor"
        : mood === "transcribing" ? "Yazıya çevriliyor" : "Hazır"   // DictBind ring words
    implicitHeight: headHeight
    height: headHeight

    component HeadButton: Rectangle {
        id: btn
        property string label
        property string accessibleName: label
        signal activated()
        width: Math.max(head.hit, caption.implicitWidth + 2 * head.t.space_12)
        height: head.hit
        radius: head.t.radius_button
        color: area.containsMouse ? head.t.color_surface2 : "transparent"
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Text {
            id: caption
            anchors.centerIn: parent
            text: btn.label
            textFormat: Text.PlainText
            color: head.t.color_text2
            font.pixelSize: head.t.type_small_size
        }
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            onClicked: btn.activated()
        }
    }

    Row {
        anchors.left: parent.left
        anchors.leftMargin: head.t.space_16
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.t.space_12
        StatusRing {
            objectName: "headerMark"
            width: head.t.size_mark
            height: head.t.size_mark
            size: head.t.size_mark
            mood: head.mood
            reducedMotion: true
            anchors.verticalCenter: parent.verticalCenter
        }
        Text {
            objectName: "focusLabel"
            anchors.verticalCenter: parent.verticalCenter
            text: typeof face.focusLabel === "string" && face.focusLabel !== "" ? face.focusLabel : "Proje · Konu"
            textFormat: Text.PlainText
            color: head.t.color_text1
            font.pixelSize: head.t.type_body_size
        }
        Rectangle {
            objectName: "statusDot"
            anchors.verticalCenter: parent.verticalCenter
            width: head.dotSize
            height: head.dotSize
            radius: head.dotSize / 2
            color: face.link === "unreachable" ? head.t.color_error
                : head.mood === "needs_you" ? head.t.color_needs_you : head.t.color_ok
        }
        Text {
            objectName: "statusWord"
            anchors.verticalCenter: parent.verticalCenter
            text: face.status !== undefined ? face.status.word : head.word
            textFormat: Text.PlainText
            color: head.t.color_text2
            font.pixelSize: head.t.type_small_size
        }
        Text {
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
        anchors.right: parent.right
        anchors.rightMargin: head.t.space_8
        anchors.verticalCenter: parent.verticalCenter
        spacing: head.t.space_4
        HeadButton {
            objectName: "fullButton"
            label: head.full ? "Pencereye dön" : "Tam ekran"
            onActivated: head.fullToggled()
        }
        HeadButton {
            objectName: "shrinkButton"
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
