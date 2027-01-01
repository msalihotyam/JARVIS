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
    property bool still: false                          // ASIMAGE2: the block stands in the chat as a picture
    readonly property bool canExport: showExport && face.exportAvailable === true
    readonly property bool canPicture: (block.t === "table" || block.t === "chart") && face.exportAvailable === true
    readonly property bool showExport: !still && block.t === "table"   // V2NOTICETEXT1: greyed, with the reason, where it cannot save
    property var block: ({})
    signal exportAsked(string entryId, int blockIndex)
    signal pictureAsked(string entryId, int blockIndex, string kind)
    signal stillCopyAsked(string entryId, int blockIndex)   // ASIMGCOPY1: the shell sets copied when the picture is there

    function show(entry, index, from, x, y, focused) {
        const found = face.shownBlock(entry, index)
        if (visible || found.t === undefined)
            return
        const at = from.mapToItem(parent, x, y)
        block = found
        still = face.stillOf(entry, index).url !== ""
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
    function refresh() {                                // its row left the shown list, or its picture went with a new text
        if (visible && (face.shownBlock(entryId, blockIndex).t !== block.t
                        || (face.stillOf(entryId, blockIndex).url !== "") !== still))
            close()
    }
    onCanPictureChanged: copyEntry.forceActiveFocus(Qt.TabFocusReason)   // PK5QML1: the other entries go or come together; this one always works
    function pickCopy() {                               // the second press on "Kopyalandı" closes
        if (copied)
            close()
        else if (still)
            stillCopyAsked(entryId, blockIndex)
        else
            copied = face.copyTable(entryId, blockIndex)
    }
    function pickLive() {
        close()
        face.showLive(entryId, blockIndex)
    }
    readonly property Connections made: Connections {
        target: face
        enabled: menu.visible
        function onStillMade(entry, index) {            // the block changed its kind under the open menu
            if (entry === menu.entryId && index === menu.blockIndex && (face.stillOf(entry, index).url !== "") !== menu.still)
                menu.close()
        }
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
    height: copyEntry.height * (1 + (showExport ? 1 : 0) + (canPicture ? 2 : 0) + (still ? 1 : 0)) + 2 * t.space_6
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
            KeyNavigation.down: menu.canExport ? exportEntry : menu.canPicture ? pngEntry : liveEntry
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
            KeyNavigation.down: liveEntry
        }
        Entry {
            id: liveEntry
            objectName: "blockMenuLive"
            visible: menu.still
            y: menu.canPicture ? jpgEntry.y + jpgEntry.height : pngEntry.y
            text: qsTr("Canlı göster")
            onClicked: menu.pickLive()
            KeyNavigation.up: menu.canPicture ? jpgEntry : copyEntry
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

    // ASIMAGE2: one block as a still picture in the chat. FaceView.stillOf says whether it is wanted and holds the picture,
    // which was made here, in memory. ready is false until it is there, and for good when it cannot be drawn.
    component Still: Item {
        id: shown
        property string entryId
        property int blockIndex: -1
        property var block: null
        property int hitMin
        readonly property var tk: face.tokens
        readonly property int lastFrame: 300            // a copy that is not drawn by then stays live
        property int news: 0
        readonly property var made: news >= 0 ? face.stillOf(entryId, blockIndex) : ({})
        readonly property bool ready: made.wanted === true && picture.status === Image.Ready
        implicitHeight: picture.height
        Connections {
            target: face
            function onStillMade(entry, index) {
                if (entry === shown.entryId && index === shown.blockIndex)
                    shown.news += 1
            }
        }
        Image {
            id: picture
            objectName: "stillPicture"
            visible: shown.ready
            width: shown.width
            height: implicitWidth > 0 ? width * implicitHeight / implicitWidth : 0
            source: shown.made.url || ""
            cache: false
            mipmap: true
            onStatusChanged: if (status === Image.Error) Qt.callLater(lost, String(source))   // later: made is being read
            function lost(url) {                        // its own function: callLater runs one function once
                if (face.stillOf(shown.entryId, shown.blockIndex).url === url)      // not another table by now
                    face.showLive(shown.entryId, shown.blockIndex)
            }
            Accessible.role: Accessible.Graphic
            Accessible.name: shown.block?.t === "chart" ? qsTr("Grafik") : qsTr("Tablo")
        }
        Item {                                          // the same easel as a download's, at the width of the reading column
            clip: true
            enabled: false
            Loader {
                active: shown.made.wanted === true && shown.width > 0 && shown.made.wide !== shown.width
                asynchronous: true
                sourceComponent: stillSheet
            }
        }
        Component {
            id: stillSheet
            Rectangle {
                id: sheet
                readonly property real column: shown.width
                readonly property Item copy: drawn.item
                width: drawn.width + 2 * shown.tk.space_16
                height: drawn.height + 2 * shown.tk.space_16
                color: shown.tk.color_canvas
                function fit() {
                    if (copy === null)
                        return
                    copy.width = column - 2 * shown.tk.space_16
                    frames.still = frames.seen = 0
                    frames.start()
                }
                onColumnChanged: fit()
                Loader {
                    id: drawn
                    x: shown.tk.space_16
                    y: shown.tk.space_16
                    onLoaded: sheet.fit()
                    // by url: Blocks shows this component, so it cannot be named here as a type
                    Component.onCompleted: setSource("Blocks.qml", {still: true, grain: shown.made.grain, hitMin: shown.hitMin, blocks: [shown.block]})
                }
                FrameAnimation {
                    id: frames
                    property int still: 0
                    property int seen: 0
                    onTriggered: {
                        const copy = sheet.copy
                        if (copy.scroller !== null && copy.scroller.contentWidth > copy.width) {
                            copy.width = Math.ceil(copy.scroller.contentWidth)   // a wide table is shown whole
                            still = 0
                        } else if (copy.scroller !== null || copy.painted)
                            still += 1
                        seen += 1
                        if (still === 2 || seen > shown.lastFrame) {
                            stop()
                            face.stillGrab(shown.entryId, shown.blockIndex, still === 2 ? sheet : null, sheet.Screen.devicePixelRatio, sheet.column)
                        }
                    }
                }
            }
        }
    }
}
