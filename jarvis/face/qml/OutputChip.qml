import QtQuick

// CHATFILEUI1: one file under a reply: its name, then "Aç" and "İndir". It draws the model's chip map and only calls
// face slots with the row's id and the chip's place. Without a shell that can open and save, the name stands alone.
// CHATFILEWIRE1: an .svg also asks for its picture and shows it below, from the shell's picture store only.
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
    // V2OUTPLACE1: the shell says whether this window is on the machine that made the file; the folder stays there
    readonly property bool placeHere: typeof outputPlaceHere !== "undefined" && outputPlaceHere === true
    readonly property bool canOpen: canSave && openable(str("name").toLowerCase(), face.outputOpenKinds)
    readonly property real hit: t.size_control_min || 0
    readonly property real pad: t.space_10 || 0
    readonly property bool drawn: canSave && str("name").toLowerCase().endsWith(".svg")
    readonly property string key: drawn ? entryId + "#" + place : ""
    property var shown: ({})                                   // the answer, kept: an old picture never goes blank
    readonly property bool pictured: drawn && picture.status === Image.Ready
    readonly property string said: !drawn || pictured ? ""
        : picture.status === Image.Error ? "Resim gösterilemiyor, indirebilirsin" : shown.text || ""

    function given(key) { return item !== null && typeof item === "object" && typeof item[key] === "string" }
    function str(key) { return given(key) ? item[key] : "" }
    function openable(name, kinds) {
        for (let i = 0; i < kinds.length; i++)
            if (name.endsWith(kinds[i]))
                return true
        return false
    }

    function take() {
        const all = live ? face.outputPictures : undefined
        const got = drawn && all ? all[key] : undefined
        if (!got || shown.source)
            return
        if (typeof got.source === "string" && got.source.startsWith("image://ciktilar/"))
            shown = { source: got.source }
        else if (typeof got.text === "string" && got.text !== "")
            shown = { text: got.text }
    }
    function ask() {
        if (drawn && linked && typeof face.outputPictureAsk === "function")
            face.outputPictureAsk(entryId, place)
    }
    function look() {
        take()
        if (!shown.source && !shown.text)
            ask()
    }
    onKeyChanged: {
        shown = ({})                                            // another chip, never the picture of the one before
        look()
    }
    onLinkedChanged: {
        if (linked && shown.text === "Bağlantı yok") {
            shown = ({})
            ask()
        } else {
            look()
        }
    }
    Connections {
        target: chip.live ? face : null
        ignoreUnknownSignals: true
        function onOutputPicturesChanged() { chip.look() }
    }

    width: Math.max(head.width, pictured ? picture.width : 0, said !== "" ? note.width + 2 * pad : 0)
    height: head.height + (pictured ? picture.height + gap : said !== "" ? note.height + gap : 0)
    readonly property real gap: t.space_8 || 0

    Item {
        id: head
        width: buttons.x + buttons.width + (chip.canSave ? 0 : chip.pad)
        height: Math.max(chip.t.size_chip || 0, chip.canSave ? chip.hit : 0)   // the full hit target: chips never overlap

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
            ChipButton {
                objectName: "outputPlace"
                visible: chip.canSave && chip.placeHere
                label: "Klasörde göster"
                onActivated: face.outputPlace(chip.entryId, chip.place)
            }
        }
    }
    Image {
        id: picture
        objectName: "outputPicture"
        y: head.height + chip.gap
        width: Math.min(implicitWidth, chip.parent ? chip.parent.width : implicitWidth, chip.t.size_reader_width || 0)
        height: implicitWidth > 0 ? width * implicitHeight / implicitWidth : 0
        visible: chip.pictured                                  // a broken picture is a line of text, never a sign
        source: chip.drawn && chip.shown.source ? chip.shown.source : ""
        fillMode: Image.PreserveAspectFit
        mipmap: true
        Accessible.role: Accessible.Graphic
        Accessible.name: nameText.text
    }
    Text {
        id: note
        objectName: "outputPictureText"
        x: chip.pad
        y: head.height + chip.gap
        visible: chip.said !== ""
        text: chip.said
        textFormat: Text.PlainText
        color: chip.t.color_text3 || "transparent"
        font.pixelSize: chip.t.type_meta_size || 1
        Accessible.role: Accessible.StaticText
        Accessible.name: text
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
