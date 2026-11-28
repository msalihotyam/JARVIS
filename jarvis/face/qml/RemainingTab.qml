import QtQuick

// FACEKALAN1B: canvas frame 4, the Kalanlar tab. A read-only three-column list drawn from face.remaining.
// Nothing here is clickable; colours, type and spacing come from face.tokens.
Item {
    id: tab
    objectName: "remainingTab"
    readonly property var tk: face.tokens
    readonly property int maxRows: 20           // design: face.remaining.rows holds at most 20 entries
    readonly property var src: tab.read(face.remaining)     // read once: every read converts the whole map
    readonly property string title: tab.text(src.title) !== "" ? tab.text(src.title) : qsTr("Kalanlar")
    readonly property string updated: tab.text(src.updatedLabel)
    readonly property var rows: tab.clean(src.rows)
    readonly property real workWidth: Math.max(0, body.width - tk.size_col_part - tk.size_col_status)
    readonly property int longRun: 64           // a run of this many non-spaces breaks anywhere: word wrap of a huge run stalls
    readonly property var longRunRe: new RegExp("\\S{" + longRun + "}")

    function read(value) {
        return value !== null && typeof value === "object" ? value : ({})
    }
    function text(value) {
        return typeof value === "string" ? value : ""
    }
    function clean(list) {                      // first maxRows entries; a null, list or non-object entry is skipped
        var out = []
        if (list === null || typeof list !== "object" || typeof list.length !== "number")
            return out
        for (var i = 0; i < Math.min(list.length, maxRows); i++) {
            var row = list[i]
            if (row === null || typeof row !== "object" || typeof row.length === "number")   // a list from Python is not an Array
                continue
            var tone = text(row.tone)
            out.push({ part: text(row.part), work: text(row.work), status: text(row.status),
                       tone: tone === "needs_you" || tone === "later" ? tone : "normal" })
        }
        return out
    }

    Rectangle { anchors.fill: parent; color: tab.tk.color_surface3 }

    Flickable {
        id: flick
        objectName: "remainingScroll"
        anchors.fill: parent
        clip: true
        flickableDirection: Flickable.VerticalFlick
        boundsBehavior: Flickable.StopAtBounds
        contentWidth: width
        contentHeight: body.height + 2 * tab.tk.space_20

        Column {
            id: body
            objectName: "remainingBody"
            x: tab.tk.space_24
            y: tab.tk.space_20
            width: Math.max(0, flick.width - 2 * tab.tk.space_24)

            Text {
                objectName: "remainingTitle"
                width: body.width
                text: tab.title
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: tab.tk.color_text1
                font.pixelSize: tab.tk.type_pane_title_size
                font.weight: tab.tk.type_pane_title_weight
                lineHeight: tab.tk.type_pane_title_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "remainingUpdated"
                width: body.width
                topPadding: 2
                text: tab.updated !== "" ? qsTr("JARVIS günceller · ") + tab.updated : qsTr("JARVIS günceller")
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: tab.tk.color_text3
                font.pixelSize: tab.tk.type_meta_size
                lineHeight: tab.tk.type_meta_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "remainingEmpty"
                visible: tab.rows.length === 0
                width: body.width
                topPadding: tab.tk.space_12
                text: qsTr("Henüz liste yok")
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: tab.tk.color_text3
                font.pixelSize: tab.tk.type_meta_size
                lineHeight: tab.tk.type_meta_line
                lineHeightMode: Text.FixedHeight
            }

            Column {
                id: table
                objectName: "remainingTable"
                visible: tab.rows.length > 0
                width: body.width
                topPadding: tab.tk.space_12

                Row {
                    objectName: "remainingHeader"
                    Repeater {
                        model: [qsTr("Parça"), qsTr("Kalan iş"), qsTr("Durum")]
                        delegate: Text {
                            required property string modelData
                            required property int index
                            objectName: "remainingHead"
                            width: index === 0 ? tab.tk.size_col_part : index === 1 ? tab.workWidth : tab.tk.size_col_status
                            topPadding: tab.tk.space_8
                            bottomPadding: tab.tk.space_8
                            rightPadding: tab.tk.space_12
                            text: modelData
                            textFormat: Text.PlainText
                            horizontalAlignment: Text.AlignLeft
                            elide: Text.ElideRight
                            color: tab.tk.color_text3
                            font.pixelSize: tab.tk.type_label_size
                            font.weight: tab.tk.type_label_weight
                            font.capitalization: tab.tk.type_label_caps
                            font.letterSpacing: tab.tk.type_label_size * tab.tk.type_label_spacing_em
                            lineHeight: tab.tk.type_label_line
                            lineHeightMode: Text.FixedHeight
                        }
                    }
                }

                Repeater {
                    model: tab.rows
                    delegate: Item {
                        id: row
                        required property var modelData
                        readonly property bool needsYou: modelData.tone === "needs_you"
                        readonly property string accessibleName: modelData.part + ": " + modelData.work + ", "
                            + modelData.status + (needsYou ? qsTr(", senden bekliyor") : "")
                        objectName: "remainingRow"
                        Accessible.role: Accessible.ListItem
                        Accessible.name: accessibleName
                        width: table.width
                        height: 1 + Math.max(part.height, work.height, status.height)

                        Rectangle {
                            objectName: "remainingRule"
                            width: row.width
                            height: 1
                            color: tab.tk.color_line1
                        }
                        Text {
                            id: part
                            objectName: "remainingPart"
                            Accessible.ignored: true
                            y: 1
                            width: tab.tk.size_col_part
                            topPadding: tab.tk.space_8 + 1
                            bottomPadding: tab.tk.space_8 + 1
                            rightPadding: tab.tk.space_12
                            text: row.modelData.part
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            maximumLineCount: 1
                            color: tab.tk.color_text1
                            font.pixelSize: tab.tk.type_table_size
                            font.weight: Font.Medium
                            lineHeight: tab.tk.type_table_line
                            lineHeightMode: Text.FixedHeight
                        }
                        Text {
                            id: work
                            objectName: "remainingWork"
                            Accessible.ignored: true
                            x: tab.tk.size_col_part
                            y: 1
                            width: tab.workWidth
                            topPadding: tab.tk.space_8 + 1
                            bottomPadding: tab.tk.space_8 + 1
                            rightPadding: tab.tk.space_12
                            text: row.modelData.work
                            textFormat: Text.PlainText
                            wrapMode: tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap
                            color: tab.tk.color_text_soft
                            font.pixelSize: tab.tk.type_table_size
                            font.weight: tab.tk.type_table_weight
                            lineHeight: tab.tk.type_table_line
                            lineHeightMode: Text.FixedHeight
                        }
                        Text {
                            id: status
                            objectName: "remainingStatus"
                            Accessible.ignored: true
                            x: tab.tk.size_col_part + tab.workWidth
                            y: 1
                            width: tab.tk.size_col_status
                            topPadding: tab.tk.space_8 + 1
                            bottomPadding: tab.tk.space_8 + 1
                            rightPadding: tab.tk.space_12
                            text: row.modelData.status
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            maximumLineCount: 1
                            color: row.needsYou ? tab.tk.color_needs_you
                                : row.modelData.tone === "later" ? tab.tk.color_text3 : tab.tk.color_text_soft
                            font.pixelSize: tab.tk.type_table_size
                            font.weight: tab.tk.type_table_weight
                            lineHeight: tab.tk.type_table_line
                            lineHeightMode: Text.FixedHeight
                        }
                    }
                }
            }
        }
    }
}
