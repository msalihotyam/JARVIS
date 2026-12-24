import QtQuick

// FACEATTCHIP1: one attachment chip, a draft chip (trailing ×) or a row chip (trailing phone button).
// It draws the model's {attachmentId, name, size, kind, origin, phone} and only calls face slots;
// the size text, the cap and every phone rule are the model's.
Rectangle {
    id: chip
    objectName: "attachChip"
    property var item: ({})
    property bool draft: false
    readonly property bool live: typeof face !== "undefined" && face !== null
    readonly property var t: live && face.tokens ? face.tokens : ({})
    readonly property string itemId: str("attachmentId")
    readonly property string phone: str("phone")
    readonly property bool canPhone: !draft && live && face.phoneReady === true && str("origin") === "pc"
        && (phone === "" || phone === "sending" || phone === "sent" || phone === "failed")
    readonly property bool phoneClick: canPhone && (phone === "" || phone === "failed")
    readonly property real hit: t.size_control_min || 0
    readonly property real pad: t.space_10 || 0                 // the canvas .chip padding 0 10px
    readonly property real gap: t.space_6 || 0                  // the canvas .chip gap 6px
    readonly property real tail: draft ? (t.space_12 || 0) : canPhone ? phoneText.implicitWidth : 0

    function str(key) {
        var v = item !== null && typeof item === "object" ? item[key] : undefined
        return typeof v === "string" ? v : ""
    }
    function sendPhone() { if (phoneClick) face.sendToPhone(itemId) }
    function remove() { if (draft && live) face.detach(itemId) }

    width: sizeText.x + sizeText.width + (tail > 0 ? gap + tail : 0) + pad
    height: t.size_chip || 0
    radius: t.radius_button || 0
    color: t.color_surface2 || "transparent"
    border.color: t.color_line1 || "transparent"
    border.width: 1
    Accessible.role: Accessible.StaticText
    Accessible.name: nameText.text + " " + sizeText.text

    // MOTIONCARD1: a draft chip comes in once; the chips of a sent message are part of that message.
    Arrive {
        objectName: "chipArrive"
        target: chip
        dy: chip.t.space_4 || 0
        once: chip.draft && chip.itemId !== "" ? "chip:" + chip.itemId : ""
    }

    Text {
        id: nameText
        objectName: "chipName"
        x: chip.pad
        anchors.verticalCenter: parent.verticalCenter
        width: Math.min(implicitWidth, chip.t.size_attach_name_max || 0)
        elide: Text.ElideMiddle
        text: chip.str("name")
        textFormat: Text.PlainText
        color: chip.t.color_text1 || "transparent"
        font.pixelSize: chip.t.type_cell_size || 1
    }
    Text {
        id: sizeText
        objectName: "chipSize"
        x: nameText.x + nameText.width + chip.gap
        anchors.verticalCenter: parent.verticalCenter
        text: chip.str("size")
        textFormat: Text.PlainText
        color: chip.t.color_text3 || "transparent"
        font.pixelSize: chip.t.type_meta_size || 1
    }
    Item {                                      // the × glyph sits in the chip; its hit area is control_min square
        id: removeBox
        visible: chip.draft
        x: sizeText.x + sizeText.width + chip.gap
        width: chip.tail
        height: chip.height
        FaceIcon {
            objectName: "chipRemoveGlyph"
            anchors.centerIn: parent
            name: "close"
            size: chip.tail
            color: removeArea.containsMouse ? chip.t.color_text1 || "transparent" : chip.t.color_text3 || "transparent"
        }
        Item {
            objectName: "chipRemove"
            anchors.centerIn: parent
            width: chip.hit
            height: chip.hit
            Accessible.role: Accessible.Button
            Accessible.name: "Eki kaldır"
            Accessible.onPressAction: chip.remove()
            MouseArea {
                id: removeArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: chip.remove()
            }
        }
    }
    Text {
        id: phoneText
        objectName: "chipPhoneText"
        visible: chip.canPhone
        x: sizeText.x + sizeText.width + chip.gap
        anchors.verticalCenter: parent.verticalCenter
        text: chip.phone === "sending" ? "Gönderiliyor…" : chip.phone === "sent" ? "Telefonda"
            : chip.phone === "failed" ? "Tekrar gönder" : "Telefona gönder"
        textFormat: Text.PlainText
        color: (chip.phone === "sending" ? chip.t.color_text3 : chip.phone === "sent" ? chip.t.color_ok
            : chip.phone === "failed" ? chip.t.color_danger_text : chip.t.color_accent) || "transparent"
        font.pixelSize: chip.t.type_label_size || 1
        font.weight: chip.t.type_label_weight || Font.Normal
    }
    Item {
        objectName: "chipPhone"
        visible: chip.canPhone
        anchors.verticalCenter: parent.verticalCenter
        x: phoneText.x + (phoneText.width - width) / 2
        width: Math.max(chip.hit, phoneText.implicitWidth)
        height: chip.hit
        Accessible.role: Accessible.Button
        Accessible.name: phoneText.text
        Accessible.onPressAction: chip.sendPhone()
        MouseArea {
            anchors.fill: parent
            enabled: chip.phoneClick
            cursorShape: chip.phoneClick ? Qt.PointingHandCursor : Qt.ArrowCursor
            onClicked: chip.sendPhone()
        }
    }
}
