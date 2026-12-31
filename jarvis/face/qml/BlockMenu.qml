import QtQuick
import QtQuick.Controls
import JarvisFace 1.0

// BLOCKVIEW1: the small menu of one table or chart, in the look of the attach menu. The caller decides whether
// it may open (show) and hands the export to the window's one save dialog (exportAsked, pictureAsked).
Popup {
    id: menu
    objectName: "blockMenu"
    readonly property var t: face.tokens
    property string entryId
    property int blockIndex: -1
    property Item back: null                            // what had the focus before the menu
    property bool copied: false
    property real wantX: 0
    property real wantY: 0
    readonly property bool canExport: block.t === "table" && face.exportAvailable === true
    readonly property bool canPicture: (block.t === "table" || block.t === "chart") && face.exportAvailable === true
    readonly property bool showExport: block.t === "table"   // V2NOTICETEXT1: greyed, with the reason, where it cannot save
    property var block: ({})
    signal exportAsked(string entryId, int blockIndex)
    signal pictureAsked(string entryId, int blockIndex, string kind)

    function show(entry, index, from, x, y, focused) {
        const found = face.shownBlock(entry, index)
        if (visible || found.t === undefined)
            return
        const at = from.mapToItem(parent, x, y)
        block = found
        entryId = entry
        blockIndex = index
        back = focused || null
        copied = false
        wantX = at.x
        wantY = at.y
        open()
        copyEntry.forceActiveFocus()
        rise.play()
    }
    function refresh() {                                // its row left the shown list
        if (visible && face.shownBlock(entryId, blockIndex).t !== block.t)
            close()
    }
    onCanPictureChanged: copyEntry.forceActiveFocus(Qt.TabFocusReason)   // PK5QML1: the other entries go or come together; this one always works
    function pickCopy() {                               // the second press on "Kopyalandı" closes
        if (copied)
            close()
        else
            copied = face.copyTable(entryId, blockIndex)
    }
    function pickExport() {
        close()
        exportAsked(entryId, blockIndex)
    }
    function pickPicture(kind) {
        close()
        pictureAsked(entryId, blockIndex, kind)
    }

    x: Math.max(t.space_6, Math.min(wantX, parent.width - width - t.space_6))
    y: Math.max(t.space_6, Math.min(wantY, parent.height - height - t.space_6))
    width: t.size_attach_menu_w
    height: copyEntry.height * (1 + (showExport ? 1 : 0) + (canPicture ? 2 : 0)) + 2 * t.space_6
    padding: 0
    modal: true                                         // a click outside only closes it
    dim: false
    focus: true
    closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutside
    background: null
    enter: Transition {}
    exit: Transition {}
    onClosed: {
        rise.settle()
        if (back && back.visible)
            back.forceActiveFocus()
        back = null
    }
    contentItem: Rectangle {
        radius: menu.t.radius_control
        color: menu.t.color_surface2
        border.color: menu.t.color_line_menu
        border.width: 1
        Accessible.role: Accessible.PopupMenu
        Accessible.name: menu.block.t === "chart" ? qsTr("Grafik") : qsTr("Tablo")
        Entry {
            id: copyEntry
            objectName: "blockMenuCopy"
            y: menu.t.space_6
            text: menu.copied ? qsTr("Kopyalandı") : qsTr("Kopyala")
            onClicked: menu.pickCopy()
            onHoveredChanged: if (!hovered && menu.copied) menu.close()   // "for a moment": until the pointer goes
            KeyNavigation.down: menu.canExport ? exportEntry : pngEntry
        }
        Entry {
            id: exportEntry
            objectName: "blockMenuExport"
            visible: menu.showExport
            enabled: menu.canExport
            y: copyEntry.y + copyEntry.height
            text: menu.canExport ? qsTr("Excel olarak indir") : qsTr("Excel: yalnız ana PC'de")
            onClicked: menu.pickExport()
            KeyNavigation.up: copyEntry
            KeyNavigation.down: pngEntry
        }
        Entry {
            id: pngEntry
            objectName: "blockMenuPng"
            visible: menu.canPicture
            y: menu.showExport ? exportEntry.y + exportEntry.height : exportEntry.y
            text: qsTr("PNG olarak indir")
            onClicked: menu.pickPicture("png")
            KeyNavigation.up: menu.canExport ? exportEntry : copyEntry
            KeyNavigation.down: jpgEntry
        }
        Entry {
            id: jpgEntry
            objectName: "blockMenuJpg"
            visible: menu.canPicture
            y: pngEntry.y + pngEntry.height
            text: qsTr("JPG olarak indir")
            onClicked: menu.pickPicture("jpg")
            KeyNavigation.up: pngEntry
        }
    }

    readonly property Arrive rise: Arrive {
        target: menu.contentItem
        dy: -menu.t.space_4                             // it falls from the pointer
    }

    component Entry: AbstractButton {
        id: entry
        width: parent.width
        height: menu.t.size_control_min
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Keys.onReturnPressed: click()
        Keys.onEnterPressed: click()
        Accessible.role: Accessible.MenuItem
        Accessible.name: text
        HoverHandler { cursorShape: entry.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
        background: Item {
            Rectangle {
                anchors.fill: parent
                anchors.leftMargin: menu.t.space_6
                anchors.rightMargin: menu.t.space_6
                radius: menu.t.radius_8
                color: "transparent"
                border.width: entry.visualFocus ? menu.t.space_2 : 0
                border.color: menu.t.color_focus
            }
        }
        contentItem: Text {
            leftPadding: menu.t.space_12
            verticalAlignment: Text.AlignVCenter
            text: entry.text
            textFormat: Text.PlainText
            color: !entry.enabled ? menu.t.color_text3
                 : entry.hovered || entry.visualFocus ? menu.t.color_text1 : menu.t.color_text2
            font.pixelSize: menu.t.type_control_size
        }
    }
}
