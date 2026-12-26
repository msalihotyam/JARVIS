import QtQuick
import QtQuick.Controls
import JarvisFace 1.0

// BLOCKVIEW1: one table or chart of a reply, large over the reading area (its parent). The same live block
// (Blocks.qml, large), never a picture. It keeps its own copy of the block, so a new reply does not touch it.
Popup {
    id: view
    objectName: "blockView"
    readonly property var t: face.tokens
    readonly property real gap: t.space_16
    property string entryId
    property int blockIndex: -1
    property var block: ({})
    property Item back: null                            // where the focus was
    property real centre: 0                             // over the pressed block; read once, so nothing moves it later
    property bool copied: false
    readonly property bool canExport: block.t === "table" && face.exportAvailable === true
    readonly property bool canPicture: (block.t === "table" || block.t === "chart") && face.exportAvailable === true
    readonly property real roomWidth: width - 2 * gap    // what a block has here; its picture is drawn at this width
    readonly property real roomHeight: parent.height - 3 * gap - body.y
    // the same under one line of buttons, for a picture: a closed view has not laid its buttons out
    readonly property real pictureHeight: parent.height - 3 * gap - 2 * t.space_6 - t.size_control_min
    signal exportAsked(string entryId, int blockIndex)
    signal pictureAsked(string entryId, int blockIndex, string kind)
    signal menuAsked(string entryId, int blockIndex, Item from, real x, real y)

    function show(entry, index, from, focused) {
        const found = face.shownBlock(entry, index)
        if (visible || found.t === undefined)
            return
        entryId = entry
        blockIndex = index
        block = found
        back = focused || null
        copied = false
        centre = from.mapToItem(parent, 0, from.height / 2).y
        open()
        body.forceLayout()                              // full height now: the second press of a double click falls on the card
        body.forceActiveFocus()                         // the arrows scroll at once
        rise.play()
    }
    function refresh() {
        if (!visible)
            return
        const now = face.shownBlock(entryId, blockIndex)
        if (now.t === undefined)                        // its row left the shown list
            close()
        else                                            // Blocks keeps its items when nothing changed
            block = now
    }

    x: gap
    y: Math.max(gap, Math.min(centre - height / 2, parent.height - gap - height))
    width: parent.width - 2 * gap
    height: Math.min(parent.height - 2 * gap, body.y + body.implicitHeight + gap)
    padding: 0
    modal: true
    focus: true
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    background: null
    Overlay.modal: Rectangle { color: Qt.rgba(6 / 255, 9 / 255, 24 / 255, 128 / 255) }   // the drawer's
    enter: Transition {}
    exit: Transition {}
    onClosed: {
        rise.settle()
        block = ({})
        if (back && back.visible)
            back.forceActiveFocus()
        back = null
    }
    contentItem: Rectangle {
        radius: view.t.radius_panel
        color: view.t.color_surface1
        border.color: view.t.color_line_menu
        border.width: 1
        clip: true
        Accessible.role: Accessible.Dialog
        Accessible.name: title.text
        Text {
            id: title
            x: view.gap
            height: closeButton.height
            y: bar.y
            verticalAlignment: Text.AlignVCenter
            text: view.block.t === "chart" ? qsTr("Grafik") : qsTr("Tablo")
            textFormat: Text.PlainText
            color: view.t.color_text2
            font.pixelSize: view.t.type_pane_title_size
        }
        Flow {                                          // a second line when the words do not fit beside the title
            id: bar
            y: view.t.space_6
            anchors.right: closeButton.left
            width: Math.min(copyButton.width + (view.canExport ? exportButton.width : 0) + (view.canPicture ? pngButton.width + jpgButton.width : 0),
                            closeButton.x - title.x - title.implicitWidth - view.t.space_12)
            ViewButton {
                id: copyButton
                objectName: "blockViewCopy"
                text: view.copied ? qsTr("Kopyalandı") : qsTr("Kopyala")
                onClicked: view.copied = face.copyTable(view.entryId, view.blockIndex)
                onHoveredChanged: if (!hovered) view.copied = false
                onActiveFocusChanged: if (!activeFocus) view.copied = false
            }
            ViewButton {
                id: exportButton
                objectName: "blockViewExport"
                visible: view.canExport
                text: qsTr("Excel olarak indir")
                onClicked: view.exportAsked(view.entryId, view.blockIndex)
            }
            ViewButton {
                id: pngButton
                objectName: "blockViewPng"
                visible: view.canPicture
                text: qsTr("PNG olarak indir")
                onClicked: view.pictureAsked(view.entryId, view.blockIndex, "png")
            }
            ViewButton {
                id: jpgButton
                objectName: "blockViewJpg"
                visible: view.canPicture
                text: qsTr("JPG olarak indir")
                onClicked: view.pictureAsked(view.entryId, view.blockIndex, "jpg")
            }
        }
        ViewButton {
            id: closeButton
            objectName: "blockViewClose"
            y: bar.y
            anchors.right: parent.right
            anchors.rightMargin: view.t.space_6
            icon.name: "close"
            text: qsTr("Kapat")
            onClicked: view.close()
        }
        Blocks {
            id: body
            objectName: "blockViewBody"
            x: view.gap
            y: bar.y + bar.height + view.t.space_6
            width: view.roomWidth
            large: true
            largeHeight: view.roomHeight
            hitMin: view.t.size_control_min
            entryId: view.entryId
            blocks: view.block.t === undefined ? [] : [view.block]
            onMenuAsked: (index, from, x, y) => view.menuAsked(view.entryId, view.blockIndex, from, x, y)
        }
    }

    readonly property Arrive rise: Arrive {
        target: view.contentItem
        dy: view.t.space_12
    }

    component ViewButton: AbstractButton {              // words, or the glyph named by icon.name
        id: button
        implicitWidth: icon.name === "" ? words.implicitWidth + 2 * view.t.space_12 : view.t.size_control_min
        implicitHeight: view.t.size_control_min
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Keys.onReturnPressed: click()
        Keys.onEnterPressed: click()
        Accessible.name: text
        onDoubleClicked: down = undefined               // heard so that Qt gives no click: the second press of the one that opened the view
        HoverHandler { cursorShape: Qt.PointingHandCursor }
        background: Rectangle {
            radius: view.t.radius_8
            color: button.pressed ? view.t.color_pressed : button.hovered ? view.t.color_hover : "transparent"
            border.width: button.visualFocus ? view.t.space_2 : 0
            border.color: view.t.color_focus
        }
        contentItem: Item {
            Text {
                id: words
                anchors.centerIn: parent
                visible: button.icon.name === ""
                text: button.text
                textFormat: Text.PlainText
                color: button.hovered ? view.t.color_text1 : view.t.color_text2
                font.pixelSize: view.t.type_control_size
            }
            FaceIcon {
                anchors.centerIn: parent
                name: button.icon.name
                size: view.t.size_glyph
                color: button.hovered ? view.t.color_text1 : view.t.color_text2
            }
        }
    }
}
