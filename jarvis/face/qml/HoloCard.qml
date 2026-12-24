import QtQuick

// E2QML1: the instant view card, plain and still. It only draws face.holoView and calls face.holoClose();
// E2WIRE1 fills and wires both. holoView = {kind, title, text | rows | imageUrl}:
//   kind "text"  -> text: string
//   kind "table" -> rows: list of lists of strings, the first row is the header. Only a real list counts, an object with
//     number keys does not; a row wider than maxColumns is cut and its last drawn cell says "…"
//   kind "image" -> imageUrl: file:///X:/... .svg on a local drive, no other address is loaded.
//     Only the address is checked: Qt also draws a local file that the SVG itself names in <image href>, so the
//     producer (E2CORE1) must refuse an SVG that refers outside itself.
// Anything missing, empty or of another type draws nothing. The card never hides itself.
// shortcut: text is laid out in full, E2WIRE1 must cap the size of what it reads.
Item {
    id: root
    objectName: "holoRoot"
    readonly property var t: face.tokens
    readonly property var v: face.holoView instanceof Object ? face.holoView : ({})
    readonly property string title: str(v.title)
    readonly property string text: v.kind === "text" && filled(v.text) ? v.text : ""
    readonly property var rows: v.kind === "table" ? arr(v.rows).filter(r => arr(r).some(filled)).map(cut) : []
    readonly property int maxColumns: t.space_48           // every cell of a row in sight is an item: a count, not a width
    readonly property string imageUrl: v.kind === "image" && localSvg(v.imageUrl) ? v.imageUrl : ""
    readonly property bool shown: text !== "" || rows.length > 0 || imageUrl !== ""
    property real maxWidth: t.size_reading_col_max          // the host may bind less when its window is small
    property real maxBodyHeight: t.size_mini_box

    function str(x) { return typeof x === "string" ? x : "" }
    function arr(x) { return x instanceof Array ? Array.from(x) : [] }
    function cut(row) { return row.length > maxColumns ? arr(row).slice(0, maxColumns - 1).concat("…") : row }
    function filled(x) { return str(x).trim() !== "" }
    function localSvg(x) { return /^file:\/\/\/[a-z]:\/[^?#\r\n]+\.svg$/i.test(str(x)) }
    function closeCard() { face.holoClose() }

    width: shown ? loader.width : 0
    height: shown ? loader.height : 0
    implicitWidth: width
    implicitHeight: height

    Loader {
        id: loader
        active: root.shown                                  // nothing to show: no card and no Text object at all
        sourceComponent: Rectangle {
            id: card
            objectName: "holoCard"
            width: root.maxWidth
            height: column.implicitHeight + 2 * root.t.space_20
            color: root.t.color_surface1
            radius: root.t.radius_panel
            border.width: 1
            border.color: root.t.color_accent_line
            Accessible.role: Accessible.Grouping
            Accessible.name: root.title !== "" ? "Anlık görünüm, " + root.title : "Anlık görünüm"
            Component.onCompleted: {
                forceActiveFocus()                          // Escape reaches only what has the focus
                arrive.play()                               // MOTIONCARD1: a view is made anew each time it opens
            }
            Arrive {
                id: arrive
                objectName: "holoArrive"
                target: card
                dy: root.t.space_8
            }
            Keys.onEscapePressed: root.closeCard()
            Keys.onUpPressed: scroll(-root.t.size_control_min)
            Keys.onDownPressed: scroll(root.t.size_control_min)

            function scroll(step) {
                var f = body.item
                if (f && f.contentY !== undefined)          // a picture does not scroll
                    f.contentY = Math.max(f.originY, Math.min(f.originY + f.contentHeight - f.height, f.contentY + step))
            }

            Column {
                id: column
                objectName: "holoColumn"
                x: root.t.space_20
                y: root.t.space_20
                width: card.width - 2 * root.t.space_20
                spacing: root.t.space_10

                Text {
                    objectName: "holoTitle"
                    visible: root.title !== ""
                    width: parent.width
                    text: root.title
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    maximumLineCount: 2
                    elide: Text.ElideRight
                    color: root.t.color_text1
                    font.pixelSize: root.t.type_pane_title_size
                    font.weight: root.t.type_pane_title_weight
                    lineHeight: root.t.type_pane_title_line
                    lineHeightMode: Text.FixedHeight
                }
                Loader {
                    id: body
                    readonly property var view: root.v      // every new view gets a new body: picture read again, scroll at the start
                    onViewChanged: { active = false; active = true }
                    width: parent.width
                    sourceComponent: root.text !== "" ? textBody : root.imageUrl !== "" ? imageBody : tableBody
                }
                Rectangle {
                    objectName: "holoClose"
                    width: Math.max(root.t.size_control_min, closeLabel.implicitWidth + 2 * root.t.space_14)
                    height: root.t.size_control_min
                    radius: root.t.radius_button
                    color: closeArea.containsMouse ? root.t.color_surface2 : "transparent"
                    border.width: activeFocus ? 2 : 1
                    border.color: activeFocus ? root.t.color_focus : root.t.color_line2
                    activeFocusOnTab: true
                    Accessible.role: Accessible.Button
                    Accessible.name: "Kapat"
                    Accessible.onPressAction: root.closeCard()
                    Keys.onReturnPressed: root.closeCard()
                    Keys.onEnterPressed: root.closeCard()
                    Keys.onSpacePressed: root.closeCard()
                    Text {
                        id: closeLabel
                        anchors.centerIn: parent
                        text: "Kapat"
                        textFormat: Text.PlainText
                        color: root.t.color_text1
                        font.pixelSize: root.t.type_control_size
                        lineHeight: root.t.type_control_line
                        lineHeightMode: Text.FixedHeight
                    }
                    MouseArea {
                        id: closeArea
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.closeCard()
                    }
                }
            }
        }
    }

    Component {
        id: textBody
        Flickable {
            objectName: "holoText"
            height: Math.min(contentHeight, root.maxBodyHeight)
            contentHeight: words.height
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            Text {
                id: words
                objectName: "holoWords"
                width: parent.width
                text: root.text
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: root.t.color_text2
                font.pixelSize: root.t.type_body_size
                lineHeight: root.t.type_body_line
                lineHeightMode: Text.FixedHeight
            }
        }
    }

    Component {
        id: tableBody
        ListView {                                          // only the rows in sight exist
            id: table
            objectName: "holoTable"
            readonly property int columns: root.rows.reduce((most, r) => Math.max(most, r.length), 1)
            readonly property real cell: Math.max(width / columns, 2 * root.t.space_48)
            height: Math.min(contentHeight, root.maxBodyHeight)
            contentWidth: cell * columns
            flickableDirection: Flickable.AutoFlickIfNeeded
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            model: root.rows
            delegate: Row {
                id: line
                objectName: "holoRow"
                required property int index
                required property var modelData
                Repeater {
                    model: line.modelData
                    delegate: Text {
                        objectName: "holoCell"
                        required property var modelData
                        width: table.cell
                        rightPadding: root.t.space_12
                        bottomPadding: root.t.space_6
                        text: root.str(modelData)
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        color: line.index === 0 ? root.t.color_text1 : root.t.color_text2
                        font.pixelSize: root.t.type_table_size
                        font.weight: line.index === 0 ? root.t.type_label_weight : root.t.type_table_weight
                        lineHeight: root.t.type_table_line
                        lineHeightMode: Text.FixedHeight
                    }
                }
            }
        }
    }

    Component {
        id: imageBody
        Item {
            height: picture.status === Image.Error ? failed.height : picture.paintedHeight
            Image {
                id: picture
                objectName: "holoImage"
                width: parent.width
                height: root.maxBodyHeight                  // the item above takes the painted height, not this
                verticalAlignment: Image.AlignTop
                source: root.imageUrl
                sourceSize: Qt.size(width, height)          // sharp at this size, Qt refuses a bitmap over its own memory limit
                fillMode: Image.PreserveAspectFit
                cache: false                                // the same file name may hold a new picture next time
                Accessible.role: Accessible.Graphic
                Accessible.name: root.title
            }
            Text {
                id: failed
                objectName: "holoImageFailed"
                visible: picture.status === Image.Error
                width: parent.width
                text: "Görsel açılamadı."
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: root.t.color_text2
                font.pixelSize: root.t.type_body_size
                lineHeight: root.t.type_body_line
                lineHeightMode: Text.FixedHeight
            }
        }
    }
}
