import QtQuick

// FACEKALAN1B: canvas frame 4, the Kalanlar tab. A read-only three-column list drawn from face.remaining.
// FACEJOBS1: below it the Sürüyor and Bitti job sections from face.jobs (no Zamanlanmış); an empty one is not drawn.
// Clickable: Durdur (jobStop): face.stopJob(id), only on a running, waiting or stop-failed stoppable job.
// AC2VIEW1: between them Sırada (waiting jobs); Başlat (remainingStart) on a Kalanlar row with an item id, only while
// face.startAvailable: face.startRemaining(itemId). Not optimistic.
// AC3UI1: under a job's row its step, next step, blocker and preview from face.jobDetail; no detail, no change.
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
    // Leave at least one action's width for the work, with a shared header for mixed rows.
    readonly property real columns: tk.size_col_part + tk.size_col_status
    readonly property bool stacked: body.width < columns + stopWidth
        + (rows.some(row => row.itemId !== "") ? (canStart ? 2 * stopWidth : stopWidth) : 0)
    readonly property bool canStart: face.startAvailable === true
    readonly property real workWidth: stacked ? body.width : body.width - columns
    readonly property var jobSrc: tab.read(face.jobs)       // JOBVIEW1's pane as is; read once like src
    readonly property var details: tab.read(face.jobDetail)     // AC3UI1: by job id, apart from jobSrc so a new preview keeps the rows
    readonly property var running: tab.jobs(jobSrc.running)
    readonly property var queued: tab.jobs(jobSrc.queued)
    readonly property var done: tab.jobs(jobSrc.done)
    readonly property real stopWidth: tk.size_control_min * 2
    readonly property bool stackJobs: body.width < tk.size_col_status + 2 * stopWidth
    readonly property int longRun: 64           // a run of this many non-spaces breaks anywhere: word wrap of a huge run stalls
    readonly property var longRunRe: new RegExp("\\S{" + longRun + "}")
    readonly property var proposals: tab.props(face.proposals)     // REMAININGADD1Q: the Öneriler strip
    readonly property string notice: tab.text(face.remainingNotice)
    property string asking: ""                  // VXMARK1: the waiting job whose question is open; a refresh rebuilds the rows
    readonly property real addWidth: stopWidth * 2
    onQueuedChanged: if (!tab.queued.some(job => job.id === tab.asking)) tab.asking = ""   // its job left the line: the question goes too
    implicitHeight: flick.contentHeight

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
                       reason: now === "durdurulamadı" ? text(job.reason) : "",
                       go: now === "sırada" ? text(job.go) : "" })   // VXMARK1: the question, only while the click may stand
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

    component ActionFace: Rectangle {
        anchors.fill: parent
        radius: tab.tk.radius_9
        color: parent.pressed ? tab.tk.color_pressed : "transparent"
        border.width: 1
        border.color: tab.tk.color_rim
        Rectangle {
            anchors.fill: parent
            anchors.margins: -tab.tk.space_4
            visible: parent.parent.activeFocus
            radius: tab.tk.radius_12
            color: "transparent"
            border.width: tab.tk.space_2
            border.color: tab.tk.color_focus
        }
    }

    Rectangle { anchors.fill: parent; color: tab.tk.color_inset }

    Flickable {
        id: flick
        objectName: "remainingScroll"
        anchors.fill: parent
        clip: true
        interactive: contentHeight > height    // the containing ScrollView scrolls when it sizes us to content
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
                topPadding: tab.tk.space_2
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
                            readonly property bool stacked: width < tab.addWidth + tab.stopWidth
                            height: 1 + (stacked ? proposalText.height + addButton.height
                                                 : Math.max(proposalText.height, addButton.height))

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
                                width: proposal.stacked ? proposal.width : proposal.width - tab.addWidth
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
                                y: proposal.stacked ? 1 + proposalText.height : 1 + (proposal.height - 1 - height) / 2
                                width: Math.min(tab.addWidth, proposal.width)
                                height: tab.tk.size_control_min
                                activeFocusOnTab: true
                                Accessible.role: Accessible.Button
                                Accessible.name: qsTr("Kalanlara ekle") + " " + proposal.modelData.summary
                                Accessible.onPressAction: face.addRemaining(proposal.modelData.id)
                                Keys.onSpacePressed: face.addRemaining(proposal.modelData.id)
                                Keys.onReturnPressed: face.addRemaining(proposal.modelData.id)
                                onClicked: face.addRemaining(proposal.modelData.id)

                                ActionFace {}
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
                        model: tab.stacked ? [qsTr("KALAN İŞ")] : [qsTr("PARÇA"), qsTr("KALAN İŞ"), qsTr("DURUM")]
                        delegate: Text {
                            required property string modelData
                            required property int index
                            objectName: "remainingHead"
                            width: tab.stacked || index === 1 ? tab.workWidth
                                : index === 0 ? tab.tk.size_col_part : tab.tk.size_col_status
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
                        readonly property real workHeight: Math.max(work.height, removeButton.visible ? removeButton.height : 0)
                        height: 1 + (tab.stacked ? workHeight + Math.max(part.height, status.height)
                                                 : Math.max(workHeight, part.height, status.height))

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
                            y: tab.stacked ? 1 + row.workHeight : 1
                            width: tab.stacked ? row.width / 2 : tab.tk.size_col_part
                            topPadding: tab.tk.space_8 + 1
                            bottomPadding: tab.tk.space_8 + 1
                            rightPadding: tab.tk.space_12
                            text: row.modelData.part
                            textFormat: Text.PlainText
                            maximumLineCount: tab.stacked ? text.length + 1 : 1
                            wrapMode: tab.stacked ? (tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap) : Text.NoWrap
                            elide: tab.stacked ? Text.ElideNone : Text.ElideRight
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
                            x: tab.stacked ? 0 : tab.tk.size_col_part
                            y: 1
                            width: Math.max(0, tab.workWidth - (removeButton.visible ? tab.stopWidth : 0)
                                            - (startButton.visible ? tab.stopWidth : 0))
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
                            x: tab.stacked ? part.width : row.width - width
                            y: part.y
                            width: tab.stacked ? row.width - part.width : tab.tk.size_col_status
                            topPadding: tab.tk.space_8 + 1
                            bottomPadding: tab.tk.space_8 + 1
                            rightPadding: tab.tk.space_12
                            text: row.modelData.status
                            textFormat: Text.PlainText
                            maximumLineCount: tab.stacked ? text.length + 1 : 1
                            wrapMode: tab.stacked ? (tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap) : Text.NoWrap
                            elide: tab.stacked ? Text.ElideNone : Text.ElideRight
                            color: row.needsYou ? tab.tk.color_needs_you
                                : row.modelData.tone === "later" ? tab.tk.color_text3 : tab.tk.color_text_soft
                            font.pixelSize: tab.tk.type_table_size
                            font.weight: tab.tk.type_table_weight
                            lineHeight: tab.tk.type_table_line
                            lineHeightMode: Text.FixedHeight
                        }
                        MouseArea {             // AC2VIEW1: Başlat, left of Çıkar, only while the service can start work
                            id: startButton
                            objectName: "remainingStart"
                            visible: tab.canStart && row.modelData.itemId !== ""
                            x: removeButton.x - width
                            y: removeButton.y
                            width: tab.stopWidth
                            height: tab.tk.size_control_min
                            activeFocusOnTab: true
                            Accessible.role: Accessible.Button
                            Accessible.name: qsTr("Başlat") + " " + row.modelData.part
                            Accessible.onPressAction: face.startRemaining(row.modelData.itemId)
                            Keys.onSpacePressed: face.startRemaining(row.modelData.itemId)
                            Keys.onReturnPressed: face.startRemaining(row.modelData.itemId)
                            onClicked: face.startRemaining(row.modelData.itemId)

                            ActionFace {}
                            Text {
                                objectName: "remainingStartText"
                                width: startButton.width
                                height: startButton.height
                                text: qsTr("Başlat")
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
                        MouseArea {             // REMAININGADD1Q: Çıkar, only on a row the host gave an item id
                            id: removeButton
                            objectName: "remainingRemove"
                            visible: row.modelData.itemId !== ""
                            x: work.x + tab.workWidth - width
                            y: 1 + Math.max(0, (row.workHeight - height) / 2)
                            width: tab.stopWidth
                            height: tab.tk.size_control_min
                            activeFocusOnTab: true
                            Accessible.role: Accessible.Button
                            Accessible.name: qsTr("Çıkar") + " " + row.modelData.part
                            Accessible.onPressAction: face.removeRemaining(row.modelData.itemId)
                            Keys.onSpacePressed: face.removeRemaining(row.modelData.itemId)
                            Keys.onReturnPressed: face.removeRemaining(row.modelData.itemId)
                            onClicked: face.removeRemaining(row.modelData.itemId)

                            ActionFace {}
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

            Repeater {                          // FACEJOBS1: Sürüyor, Sırada, Bitti; a section with no job is not drawn
                model: [{ key: "jobRunning", title: qsTr("Sürüyor"), items: tab.running },
                        { key: "jobQueued", title: qsTr("Sırada"), items: tab.queued },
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
                            readonly property real titleHeight: Math.max(jobTitle.height, tab.tk.size_control_min)
                            readonly property real baseHeight: 1 + (tab.stackJobs ? titleHeight + jobState.height : Math.max(titleHeight, jobState.height))
                            readonly property var detail: tab.read(tab.details[modelData.id])
                            readonly property var detailLines: [
                                { key: "jobStep", label: qsTr("Adım"), value: tab.text(detail.step) },
                                { key: "jobNext", label: qsTr("Sonraki adım"), value: tab.text(detail.next) },
                                { key: "jobBlocked", label: qsTr("Engel"), value: tab.text(detail.blocked) },
                                { key: "jobPreview", label: qsTr("Önizleme"), value: tab.text(detail.preview) }
                            ].filter(line => line.value !== "")
                            readonly property bool offered: tab.canStart && modelData.id !== "" && modelData.go !== ""
                            // the row carries one question only; the service words it for a run that goes on (_CUT_ASK)
                            readonly property string goLabel: modelData.go.endsWith("Devam etsin mi?") ? qsTr("Devam et") : qsTr("Gerçekten çalıştır")
                            height: baseHeight + detailBlock.height + goBlock.height
                            function startReal() {
                                tab.asking = ""
                                face.goJob(modelData.id)
                            }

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
                                width: Math.max(0, jobRow.width - (tab.stackJobs ? 0 : tab.tk.size_col_status)
                                                - (stop.visible ? stop.width : 0))
                                topPadding: tab.tk.space_8 + 1
                                bottomPadding: tab.tk.space_8 + 1
                                rightPadding: tab.tk.space_12
                                text: jobRow.modelData.title
                                textFormat: Text.PlainText
                                wrapMode: tab.longRunRe.test(text) ? Text.WrapAnywhere : Text.Wrap
                                color: tab.tk.color_text1
                                font.pixelSize: tab.tk.type_table_size
                                font.weight: tab.tk.type_table_weight
                                lineHeight: tab.tk.type_table_line
                                lineHeightMode: Text.FixedHeight
                            }
                            Text {                  // the honest result: durduruluyor / durduruldu / durdurulamadı · reason
                                id: jobState
                                objectName: "jobState"
                                x: tab.stackJobs ? 0 : jobTitle.width
                                y: tab.stackJobs ? 1 + jobRow.titleHeight : 1
                                width: tab.stackJobs ? jobRow.width : tab.tk.size_col_status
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
                            MouseArea {             // the one Durdur: only a stoppable job that runs, waits or failed to stop
                                id: stop
                                objectName: "jobStop"
                                visible: jobRow.modelData.stoppable === true && jobRow.modelData.id !== ""
                                    && (jobRow.modelData.state === "sürüyor" || jobRow.modelData.state === "sırada" || jobRow.failed)
                                x: jobRow.width - width
                                y: 1 + (jobRow.titleHeight - height) / 2
                                width: tab.stopWidth
                                height: tab.tk.size_control_min
                                activeFocusOnTab: true
                                Accessible.role: Accessible.Button
                                Accessible.name: qsTr("Durdur") + " " + jobRow.modelData.title
                                Accessible.onPressAction: face.stopJob(jobRow.modelData.id)
                                Keys.onSpacePressed: face.stopJob(jobRow.modelData.id)
                                Keys.onReturnPressed: face.stopJob(jobRow.modelData.id)
                                onClicked: face.stopJob(jobRow.modelData.id)

                                ActionFace {}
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
                            Column {                // AC3UI1: below title, state and Durdur, so its length moves none of them
                                id: detailBlock
                                objectName: "jobDetail"
                                y: jobRow.baseHeight
                                width: jobRow.width
                                Repeater {
                                    model: jobRow.detailLines
                                    delegate: Text {
                                        required property var modelData
                                        objectName: modelData.key
                                        width: jobRow.width
                                        bottomPadding: tab.tk.space_4
                                        rightPadding: tab.tk.space_12
                                        text: modelData.label + ": " + modelData.value
                                        textFormat: Text.PlainText
                                        wrapMode: Text.Wrap
                                        color: tab.tk.color_text_soft
                                        font.pixelSize: tab.tk.type_meta_size
                                        lineHeight: tab.tk.type_meta_line
                                        lineHeightMode: Text.FixedHeight
                                    }
                                }
                            }
                            Item {                  // VXMARK1: the one click that opens the real run; the question stands before it
                                id: goBlock
                                objectName: "jobGoBlock"
                                readonly property bool asked: tab.asking === jobRow.modelData.id
                                visible: jobRow.offered
                                y: jobRow.baseHeight + detailBlock.height
                                width: jobRow.width
                                height: !jobRow.offered ? 0 : (asked ? jobGoAsk.height : 0) + tab.tk.size_control_min + tab.tk.space_4
                                Text {
                                    id: jobGoAsk
                                    objectName: "jobGoAsk"
                                    visible: goBlock.asked
                                    width: goBlock.width
                                    bottomPadding: tab.tk.space_4
                                    rightPadding: tab.tk.space_12
                                    text: jobRow.modelData.go
                                    textFormat: Text.PlainText
                                    wrapMode: Text.Wrap
                                    color: tab.tk.color_text1
                                    font.pixelSize: tab.tk.type_meta_size
                                    lineHeight: tab.tk.type_meta_line
                                    lineHeightMode: Text.FixedHeight
                                }
                                MouseArea {
                                    id: jobGo
                                    objectName: "jobGo"
                                    visible: !goBlock.asked
                                    x: 0
                                    y: 0
                                    width: tab.addWidth
                                    height: tab.tk.size_control_min
                                    activeFocusOnTab: true
                                    Accessible.role: Accessible.Button
                                    Accessible.name: jobRow.goLabel + " " + jobRow.modelData.title
                                    Accessible.onPressAction: tab.asking = jobRow.modelData.id
                                    Keys.onSpacePressed: tab.asking = jobRow.modelData.id
                                    Keys.onReturnPressed: tab.asking = jobRow.modelData.id
                                    onClicked: tab.asking = jobRow.modelData.id

                                    ActionFace {}
                                    Text {
                                        objectName: "jobGoText"
                                        width: jobGo.width
                                        height: jobGo.height
                                        text: jobRow.goLabel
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
                                MouseArea {
                                    id: jobGoStart
                                    objectName: "jobGoStart"
                                    visible: goBlock.asked
                                    x: 0
                                    y: jobGoAsk.height
                                    width: tab.stopWidth
                                    height: tab.tk.size_control_min
                                    activeFocusOnTab: true
                                    Accessible.role: Accessible.Button
                                    Accessible.name: qsTr("Başlat") + " " + jobRow.modelData.title
                                    Accessible.onPressAction: jobRow.startReal()
                                    Keys.onSpacePressed: jobRow.startReal()
                                    Keys.onReturnPressed: jobRow.startReal()
                                    onClicked: jobRow.startReal()

                                    ActionFace {}
                                    Text {
                                        objectName: "jobGoStartText"
                                        width: jobGoStart.width
                                        height: jobGoStart.height
                                        text: qsTr("Başlat")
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
                                MouseArea {
                                    id: jobGoCancel
                                    objectName: "jobGoCancel"
                                    visible: goBlock.asked
                                    x: tab.stopWidth + tab.tk.space_12
                                    y: jobGoAsk.height
                                    width: tab.stopWidth
                                    height: tab.tk.size_control_min
                                    activeFocusOnTab: true
                                    Accessible.role: Accessible.Button
                                    Accessible.name: qsTr("Vazgeç") + " " + jobRow.modelData.title
                                    Accessible.onPressAction: tab.asking = ""
                                    Keys.onSpacePressed: tab.asking = ""
                                    Keys.onReturnPressed: tab.asking = ""
                                    onClicked: tab.asking = ""

                                    ActionFace {}
                                    Text {
                                        objectName: "jobGoCancelText"
                                        width: jobGoCancel.width
                                        height: jobGoCancel.height
                                        text: qsTr("Vazgeç")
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
    Rectangle {
        anchors.fill: parent
        anchors.margins: tab.tk.space_2 + 1
        visible: flick.activeFocus
        radius: tab.tk.radius_8
        color: "transparent"
        border.width: tab.tk.space_2
        border.color: tab.tk.color_focus
    }
}
