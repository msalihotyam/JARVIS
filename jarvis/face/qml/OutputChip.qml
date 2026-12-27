import QtQuick

// CHATFILEUI1: one file under a reply: its name, then "Aç" and "İndir". It draws the model's chip map and only calls
// face slots with the row's id and the chip's place. Without a shell that can open and save, the name stands alone.
Item {
    id: chip
    objectName: "outputChip"
    property var item: ({})
    property string entryId
    property int place
    readonly property bool live: typeof face !== "undefined" && face !== null
    readonly property var t: live && face.tokens ? face.tokens : ({})
    readonly property bool linked: live && face.link === "ok"
    // a file JARVIS made: an attachment carries an id or an origin, or sits on another kind of row
    // a chip without a name, an origin field or a full row id is no file that could be asked for
    readonly property bool canSave: live && face.outputAvailable === true && entryId.startsWith("reply:")
        && entryId.trim() !== "reply:" && str("name").trim() !== "" && given("origin") && given("attachmentId")
        && str("kind") === "file" && str("origin") === "" && str("attachmentId") === ""
    readonly property bool canOpen: canSave && openable(str("name").toLowerCase(), face.outputOpenKinds)
    readonly property real hit: t.size_control_min || 0
    readonly property real pad: t.space_10 || 0

    function given(key) { return item !== null && typeof item === "object" && typeof item[key] === "string" }
    function str(key) { return given(key) ? item[key] : "" }
    function openable(name, kinds) {
        for (let i = 0; i < kinds.length; i++)
            if (name.endsWith(kinds[i]))
                return true
        return false
    }

    width: buttons.x + buttons.width + (canSave ? 0 : pad)
    height: Math.max(t.size_chip || 0, canSave ? hit : 0)       // the full hit target, so wrapped chips never overlap

    Rectangle {
        objectName: "outputChipFace"
        anchors.verticalCenter: parent.verticalCenter
        width: parent.width
        height: chip.t.size_chip || 0
        radius: chip.t.radius_button || 0
        color: chip.t.color_surface2 || "transparent"
        border.color: chip.t.color_line1 || "transparent"
        border.width: 1
    }
    Text {
        id: nameText
        objectName: "outputName"
        x: chip.pad
        anchors.verticalCenter: parent.verticalCenter
        width: Math.min(implicitWidth, chip.t.size_attach_name_max || 0)
        elide: Text.ElideMiddle
        text: chip.str("name")
        textFormat: Text.PlainText
        color: chip.t.color_text1 || "transparent"
        font.pixelSize: chip.t.type_cell_size || 1
        Accessible.role: Accessible.StaticText
        Accessible.name: text
    }
    Text {                      // XLSXLABEL1: a made workbook's read-back state; the model gives no label to other files
        id: stateText
        objectName: "outputState"
        visible: text !== ""
        x: nameText.x + nameText.width + (visible ? chip.pad : 0)
        anchors.verticalCenter: parent.verticalCenter
        text: chip.str("stateLabel")
        textFormat: Text.PlainText
        color: chip.t.color_text2 || "transparent"
        font.pixelSize: chip.t.type_meta_size || 1
        Accessible.role: Accessible.StaticText
        Accessible.name: text
    }
    Row {
        id: buttons
        x: stateText.x + stateText.width
        height: parent.height
        ChipButton {
            objectName: "outputOpen"
            visible: chip.canOpen
            label: "Aç"
            onActivated: face.outputOpen(chip.entryId, chip.place)
        }
        ChipButton {
            objectName: "outputSave"
            visible: chip.canSave
            label: "İndir"
            onActivated: face.outputSave(chip.entryId, chip.place)
        }
    }

    component ChipButton: Item {
        id: button
        property string label
        property string accessibleName: label + " " + nameText.text
        signal activated()
        function press(event) { if (!event.isAutoRepeat) button.activated() }      // a held key asks once
        width: Math.max(chip.hit, caption.implicitWidth + 2 * chip.pad)
        height: chip.hit
        enabled: chip.linked && visible                        // hidden: no key and no focus either
        activeFocusOnTab: true
        Keys.onReturnPressed: event => button.press(event)
        Keys.onEnterPressed: event => button.press(event)
        Keys.onSpacePressed: event => button.press(event)
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        Accessible.onPressAction: if (button.enabled) button.activated()
        Rectangle {
            anchors.centerIn: parent
            width: parent.width
            height: chip.t.size_chip || 0
            radius: chip.t.radius_button || 0
            color: "transparent"
            border.width: button.activeFocus ? chip.t.space_2 || 0 : 0
            border.color: chip.t.color_focus || "transparent"
        }
        Text {
            id: caption
            objectName: "outputCaption"
            anchors.centerIn: parent
            text: button.label
            textFormat: Text.PlainText
            color: (button.enabled ? chip.t.color_accent : chip.t.color_disabled) || "transparent"
            font.pixelSize: chip.t.type_label_size || 1
            font.weight: chip.t.type_label_weight || Font.Normal
        }
        MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: button.activated()
        }
    }
}
