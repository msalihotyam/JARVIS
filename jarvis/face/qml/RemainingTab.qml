import QtQuick

// FACEKALAN1B: canvas frame 4, the Kalanlar tab. A read-only three-column list drawn from face.remaining.
// FACEJOBS1: below it the Sürüyor and Bitti job sections from face.jobs (no Zamanlanmış); an empty one is not drawn.
// Clickable: Durdur (jobStop): face.stopJob(id), only on a running or stop-failed stoppable job.
// REMAININGADD1Q: Kalanlara ekle (proposalAdd) on an Öneriler line: face.addRemaining(id); Çıkar (remainingRemove)
// only on a Kalanlar row the host gave an item id: face.removeRemaining(itemId). Neither is optimistic.
// Colours, type and spacing come from face.tokens.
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
    readonly property var jobSrc: tab.read(face.jobs)       // JOBVIEW1's pane as is; read once like src
    readonly property var running: tab.jobs(jobSrc.running)
    readonly property var done: tab.jobs(jobSrc.done)
    readonly property real stopWidth: tk.size_control_min * 2
    readonly property real jobWidth: Math.max(0, body.width - tk.size_col_status - stopWidth)
    readonly property int longRun: 64           // a run of this many non-spaces breaks anywhere: word wrap of a huge run stalls
    readonly property var longRunRe: new RegExp("\\S{" + longRun + "}")
    readonly property var proposals: tab.props(face.proposals)     // REMAININGADD1Q: the Öneriler strip
    readonly property string notice: tab.text(face.remainingNotice)
    readonly property real addWidth: stopWidth * 2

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
                       tone: tone === "needs_you" || tone === "later" ? tone : "normal",
                       itemId: text(row.itemId) })
        }
        return out
    }
    function jobs(list) {                       // face.jobs running/done, cleaned like rows; a reason only on durdurulamadı
        var out = []
        if (list === null || typeof list !== "object" || typeof list.length !== "number")
            return out
        for (var i = 0; i < Math.min(list.length, maxRows); i++) {
            var job = list[i]
            if (job === null || typeof job !== "object" || typeof job.length === "number")
                continue
            var now = text(job.state)
            out.push({ id: text(job.id), title: text(job.title), state: now, stoppable: job.stoppable === true,
                       reason: now === "durdurulamadı" ? text(job.reason) : "" })
        }
        return out
    }
    function props(list) {                      // REMAININGADD1Q: face.proposals cleaned like rows; an entry needs an id
        var out = []
        if (list === null || typeof list !== "object" || typeof list.length !== "number")
            return out
        for (var i = 0; i < Math.min(list.length, maxRows); i++) {
            var item = list[i]
            if (item === null || typeof item !== "object" || typeof item.length === "number" || text(item.id) === "")
                continue
            out.push({ id: text(item.id), summary: text(item.summary) })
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
            Repeater {                          // REMAININGADD1Q: the Öneriler strip; no proposal draws nothing
                model: tab.proposals.length > 0 ? 1 : 0
                delegate: Column {
                    id: strip
                    objectName: "proposalStrip"
                    width: body.width
                    topPadding: tab.tk.space_12

                    Text {
                        objectName: "proposalTitle"
                        width: strip.width
                        topPadding: tab.tk.space_8
                        bottomPadding: tab.tk.space_8
                        text: qsTr("Öneriler")
                        textFormat: Text.PlainText
                        horizontalAlignment: Text.AlignLeft
                        elide: Text.ElideRight
                        color: tab.tk.color_text3
                        font.pixelSize: tab.tk.type_label_size
                        font.weight: tab.tk.type_label_weight
                        font.letterSpacing: tab.tk.type_label_size * tab.tk.type_label_spacing_em
                        lineHeight: tab.tk.type_label_line
                        lineHeightMode: Text.FixedHeight
                    }
                    Repeater {
                        model: tab.proposals
                        delegate: Item {
                            id: proposal
                            required property var modelData
                            objectName: "proposalRow"
                            width: strip.width
                            height: 1 + Math.max(proposalText.height, tab.tk.size_control_min)

                            Rectangle {
                                objectName: "proposalRule"
                                width: proposal.width
                                height: 1
                                color: tab.tk.color_line1
                            }
                            Text {
                                id: proposalText
                                objectName: "proposalText"
                                y: 1
                                width: Math.max(0, proposal.width - tab.addWidth)
                                topPadding: tab.tk.space_8 + 1
                                bottomPadding: tab.tk.space_8 + 1
                                rightPadding: tab.tk.space_12
                                text: qsTr("Sonraya: ") + proposal.modelData.summary
                                textFormat: Text.PlainText
                                wrapMode: tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap
                                color: tab.tk.color_text_soft
                                font.pixelSize: tab.tk.type_table_size
                                font.weight: tab.tk.type_table_weight
                                lineHeight: tab.tk.type_table_line
                                lineHeightMode: Text.FixedHeight
                            }
                            MouseArea {
                                id: addButton
                                objectName: "proposalAdd"
                                x: Math.max(0, proposal.width - tab.addWidth)
                                y: 1 + Math.max(0, (proposal.height - 1 - height) / 2)
                                width: tab.addWidth
                                height: tab.tk.size_control_min
                                activeFocusOnTab: true
                                Accessible.role: Accessible.Button
                                Accessible.name: qsTr("Kalanlara ekle") + " " + proposal.modelData.summary
                                Accessible.onPressAction: face.addRemaining(proposal.modelData.id)
                                Keys.onSpacePressed: face.addRemaining(proposal.modelData.id)
                                Keys.onReturnPressed: face.addRemaining(proposal.modelData.id)
                                onClicked: face.addRemaining(proposal.modelData.id)

                                Rectangle {
                                    anchors.fill: parent
                                    radius: tab.tk.radius_button
                                    color: "transparent"
                                    border.width: 1
                                    border.color: addButton.activeFocus ? tab.tk.color_accent : tab.tk.color_line2
                                }
                                Text {
                                    objectName: "proposalAddText"
                                    width: addButton.width
                                    height: addButton.height
                                    text: qsTr("Kalanlara ekle")
                                    textFormat: Text.PlainText
                                    elide: Text.ElideRight
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    color: tab.tk.color_text1
                                    font.pixelSize: tab.tk.type_control_size
                                    font.weight: Font.Medium
                                    lineHeight: tab.tk.type_control_line
                                    lineHeightMode: Text.FixedHeight
                                }
                            }
                        }
                    }
                }
            }
            Text {
                objectName: "remainingNotice"
                visible: tab.notice !== ""
                width: body.width
                topPadding: tab.tk.space_8
                text: tab.notice
                textFormat: Text.PlainText
                wrapMode: tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap
                color: tab.tk.color_error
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
                        model: [qsTr("PARÇA"), qsTr("KALAN İŞ"), qsTr("DURUM")]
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
                        height: 1 + Math.max(part.height, work.height, status.height,
                                            removeButton.visible ? tab.tk.size_control_min : 0)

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
                            width: Math.max(0, tab.workWidth - (removeButton.visible ? tab.stopWidth : 0))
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
                        MouseArea {             // REMAININGADD1Q: Çıkar, only on a row the host gave an item id
                            id: removeButton
                            objectName: "remainingRemove"
                            visible: row.modelData.itemId !== ""
                            x: tab.tk.size_col_part + Math.max(0, tab.workWidth - tab.stopWidth)
                            y: 1 + Math.max(0, (row.height - 1 - height) / 2)
                            width: tab.stopWidth
                            height: tab.tk.size_control_min
                            activeFocusOnTab: true
                            Accessible.role: Accessible.Button
                            Accessible.name: qsTr("Çıkar") + " " + row.modelData.part
                            Accessible.onPressAction: face.removeRemaining(row.modelData.itemId)
                            Keys.onSpacePressed: face.removeRemaining(row.modelData.itemId)
                            Keys.onReturnPressed: face.removeRemaining(row.modelData.itemId)
                            onClicked: face.removeRemaining(row.modelData.itemId)

                            Rectangle {
                                anchors.fill: parent
                                radius: tab.tk.radius_button
                                color: "transparent"
                                border.width: 1
                                border.color: removeButton.activeFocus ? tab.tk.color_accent : tab.tk.color_line2
                            }
                            Text {
                                objectName: "remainingRemoveText"
                                width: removeButton.width
                                height: removeButton.height
                                text: qsTr("Çıkar")
                                textFormat: Text.PlainText
                                horizontalAlignment: Text.AlignHCenter
                                verticalAlignment: Text.AlignVCenter
                                color: tab.tk.color_text1
                                font.pixelSize: tab.tk.type_control_size
                                font.weight: Font.Medium
                                lineHeight: tab.tk.type_control_line
                                lineHeightMode: Text.FixedHeight
                            }
                        }
                    }
                }
            }

            Repeater {                          // FACEJOBS1: Sürüyor then Bitti; a section with no job is not drawn
                model: [{ key: "jobRunning", title: qsTr("Sürüyor"), items: tab.running },
                        { key: "jobDone", title: qsTr("Bitti"), items: tab.done }]
                delegate: Column {
                    id: section
                    required property var modelData
                    objectName: modelData.key
                    visible: modelData.items.length > 0
                    width: body.width
                    topPadding: tab.tk.space_12

                    Text {
                        objectName: section.modelData.key + "Title"
                        width: section.width
                        topPadding: tab.tk.space_8
                        bottomPadding: tab.tk.space_8
                        text: section.modelData.title
                        textFormat: Text.PlainText
                        horizontalAlignment: Text.AlignLeft
                        elide: Text.ElideRight
                        color: tab.tk.color_text3
                        font.pixelSize: tab.tk.type_label_size
                        font.weight: tab.tk.type_label_weight
                        font.letterSpacing: tab.tk.type_label_size * tab.tk.type_label_spacing_em
                        lineHeight: tab.tk.type_label_line
                        lineHeightMode: Text.FixedHeight
                    }
                    Repeater {
                        model: section.modelData.items
                        delegate: Item {
                            id: jobRow
                            required property var modelData
                            readonly property bool failed: modelData.state === "durdurulamadı"
                            objectName: "jobRow"
                            width: section.width
                            height: 1 + Math.max(jobTitle.height, jobState.height, tab.tk.size_control_min)

                            Rectangle {
                                objectName: "jobRule"
                                width: jobRow.width
                                height: 1
                                color: tab.tk.color_line1
                            }
                            Text {
                                id: jobTitle
                                objectName: "jobTitle"
                                y: 1
                                width: tab.jobWidth
                                topPadding: tab.tk.space_8 + 1
                                bottomPadding: tab.tk.space_8 + 1
                                rightPadding: tab.tk.space_12
                                text: jobRow.modelData.title
                                textFormat: Text.PlainText
                                elide: Text.ElideRight
                                maximumLineCount: 1
                                color: tab.tk.color_text1
                                font.pixelSize: tab.tk.type_table_size
                                font.weight: tab.tk.type_table_weight
                                lineHeight: tab.tk.type_table_line
                                lineHeightMode: Text.FixedHeight
                            }
                            Text {                  // the honest result: durduruluyor / durduruldu / durdurulamadı · reason
                                id: jobState
                                objectName: "jobState"
                                x: tab.jobWidth
                                y: 1
                                width: tab.tk.size_col_status
                                topPadding: tab.tk.space_8 + 1
                                bottomPadding: tab.tk.space_8 + 1
                                rightPadding: tab.tk.space_12
                                text: jobRow.modelData.state
                                    + (jobRow.modelData.reason !== "" ? " · " + jobRow.modelData.reason : "")
                                textFormat: Text.PlainText
                                wrapMode: tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap
                                color: jobRow.failed ? tab.tk.color_error : tab.tk.color_text_soft
                                font.pixelSize: tab.tk.type_table_size
                                font.weight: tab.tk.type_table_weight
                                lineHeight: tab.tk.type_table_line
                                lineHeightMode: Text.FixedHeight
                            }
                            MouseArea {             // the one Durdur: only a stoppable job that runs or failed to stop
                                id: stop
                                objectName: "jobStop"
                                visible: jobRow.modelData.stoppable === true && jobRow.modelData.id !== ""
                                    && (jobRow.modelData.state === "sürüyor" || jobRow.failed)
                                x: tab.jobWidth + tab.tk.size_col_status
                                y: 1 + Math.max(0, (jobRow.height - 1 - height) / 2)
                                width: tab.stopWidth
                                height: tab.tk.size_control_min
                                activeFocusOnTab: true
                                Accessible.role: Accessible.Button
                                Accessible.name: qsTr("Durdur") + " " + jobRow.modelData.title
                                Accessible.onPressAction: face.stopJob(jobRow.modelData.id)
                                Keys.onSpacePressed: face.stopJob(jobRow.modelData.id)
                                Keys.onReturnPressed: face.stopJob(jobRow.modelData.id)
                                onClicked: face.stopJob(jobRow.modelData.id)

                                Rectangle {
                                    anchors.fill: parent
                                    radius: tab.tk.radius_button
                                    color: "transparent"
                                    border.width: 1
                                    border.color: stop.activeFocus ? tab.tk.color_accent : tab.tk.color_line2
                                }
                                Text {
                                    objectName: "jobStopText"
                                    width: stop.width
                                    height: stop.height
                                    text: qsTr("Durdur")
                                    textFormat: Text.PlainText
                                    horizontalAlignment: Text.AlignHCenter
                                    verticalAlignment: Text.AlignVCenter
                                    color: tab.tk.color_text1
                                    font.pixelSize: tab.tk.type_control_size
                                    font.weight: Font.Medium
                                    lineHeight: tab.tk.type_control_line
                                    lineHeightMode: Text.FixedHeight
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
