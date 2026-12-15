import QtQuick
import QtQuick.Templates as T

// FACEREAD1: the blocks of one turn. Typed refusal: an unknown "t" or a malformed field draws nothing and throws nothing.
// Salih's blocks always take the plain path, so his text stays literal: no markup, no styling, no links.
// Body text is TextEdit so the mouse can select it; TextEdit has no lineHeight, so lines keep the font's own spacing.
// FACECILA3: block rhythm, table, code block and note follow canvas frames 1 and 4 (FACEDESIGNQA1 F6 F7 F8 F11 F15).
Column {
    id: root
    objectName: "blocks"
    readonly property var tk: face.tokens
    property var blocks: []
    property bool salih: false
    property bool collapsed: false                      // only the first block is drawn
    property int hitMin
    property string entryId                             // the turn's row; only the code header's button sends it back
    readonly property real bodySize: salih ? tk.type_turn_size : tk.type_body_size

    function arr(x) { return x !== null && typeof x === "object" && typeof x.length === "number" ? x : [] }
    function str(x) { return typeof x === "string" ? x : typeof x === "number" && isFinite(x) ? String(x) : "" }
    function spansOf(x) {                               // a block, list item or cell: a string, a span list, {spans} or {text}
        if (typeof x === "string" || typeof x === "number")
            return [{ s: str(x) }]
        if (x === null || typeof x !== "object")
            return []
        if (typeof x.length === "number")
            return x
        if (x.spans !== undefined)
            return arr(x.spans)
        if (x.s !== undefined)
            return [x]
        return typeof x.text === "string" ? [{ s: x.text }] : []
    }
    function span(x) { return x !== null && typeof x === "object" ? x : { s: x } }
    function href(x) { return typeof span(x).href === "string" ? span(x).href : "" }
    function joined(x) {
        var sp = spansOf(x), out = ""
        for (var i = 0; i < sp.length; i++)
            out += str(span(sp[i]).s)
        return out
    }
    function parts(x) {                                 // word pieces when a span is styled, else none (one plain TextEdit)
        var sp = spansOf(x), out = [], rich = false
        if (salih)
            return out
        for (var i = 0; i < sp.length; i++) {
            var s = span(sp[i])
            rich = rich || s.b === true || s.i === true || s.c === true || href(s) !== ""
        }
        for (var j = 0; rich && j < sp.length; j++) {
            var p = span(sp[j])
            var words = str(p.s).match(/\S+\s*|\s+/g) || []
            for (var k = 0; k < words.length; k++)
                out.push({ s: words[k], b: p.b === true, i: p.i === true, c: p.c === true, href: href(p) })
        }
        return out
    }
    function code(b) { return b !== null && typeof b === "object" && typeof b.text === "string" ? b.text : joined(b) }
    function alignOf(a) { return a === "right" ? TextEdit.AlignRight : a === "center" ? TextEdit.AlignHCenter : TextEdit.AlignLeft }
    function columns(head, rows) {
        var n = head.length
        for (var r = 0; r < rows.length; r++)
            n = Math.max(n, arr(rows[r]).length)
        return n
    }
    function widths(count, full) {                      // canvas frame 1: 160 / flex / 190; a flex column keeps col_status, so a wide table scrolls
        var first = tk.size_col_status + tk.space_10, last = tk.size_col_part + tk.space_20
        var fixed = count > 2 ? first + last : count > 1 ? first : 0
        var flex = Math.max(1, count - (count > 2 ? 2 : count > 1 ? 1 : 0))
        var share = Math.max(tk.size_col_status, (full - fixed - tk.space_12 * Math.max(0, count - 1)) / flex)
        var w = []
        for (var c = 0; c < count; c++)
            w.push(c === 0 && count > 1 ? first : c === count - 1 && count > 2 ? last : share)
        return w
    }
    function gapOf(b) {                                 // canvas frame 1: the space above a block
        switch (b !== null && typeof b === "object" ? b.t : "") {
        case "h": return typeof b.level === "number" && b.level <= 2 ? tk.space_10 : tk.space_20
        case "p": return tk.space_10
        case "table": return tk.space_6
        case "code": case "note": case "chart": return tk.space_16
        }
        return tk.space_12
    }
    function pick(b) {
        if (b === null || typeof b !== "object")
            return null
        switch (b.t) {
        case "h": return headingBlock
        case "p": return paraBlock
        case "ul": case "ol": return listBlock
        case "table": return tableBlock
        case "code": return codeBlock
        case "note": return noteBlock
        case "rule": return ruleBlock
        case "chart": return arr(b.labels).length > 0 && arr(b.series).length > 0 ? chartBlock : null   // K41: no data, not drawn
        }
        return null
    }

    Repeater {
        model: root.collapsed ? Array.prototype.slice.call(root.arr(root.blocks), 0, 1) : root.arr(root.blocks)   // model lists are array-likes, not Arrays
        delegate: Loader {                              // a drawn block stays one direct Loader child
            id: slot
            required property var modelData
            required property int index
            readonly property real gap: index === 0 ? 0 : root.gapOf(modelData)
            width: root.width
            visible: item !== null
            sourceComponent: root.pick(modelData) === null ? null : gapped
        }
    }
    Component {
        id: gapped                                      // the canvas gap above a block, then the block
        Item {
            id: well
            readonly property real gap: parent ? parent.gap : 0
            readonly property var block: parent ? parent.modelData : null
            readonly property int blockIndex: parent ? parent.index : -1
            implicitHeight: gap + load.height
            Loader {
                id: load
                readonly property var modelData: well.block   // each block reads parent.modelData
                readonly property int blockIndex: well.blockIndex
                y: well.gap
                width: well.width
                sourceComponent: root.pick(well.block)
            }
        }
    }

    component Run: Item {                               // one selectable TextEdit, or word pieces when the spans are styled
        id: run
        readonly property var tk: face.tokens
        property string text
        property var parts: []
        property real size: tk.type_body_size
        property int weight: Font.Normal
        property color tone: tk.color_text1
        property color strongTone: tone                 // a bold span; the note draws its "Not." in text1
        property bool caps: false
        property int align: TextEdit.AlignLeft
        property int hitMin
        readonly property bool rich: parts.length > 0
        implicitHeight: rich ? flow.implicitHeight : edit.implicitHeight
        TextEdit {
            id: edit
            objectName: "runText"
            visible: !run.rich
            width: run.width
            text: run.rich ? "" : run.text
            textFormat: TextEdit.PlainText
            readOnly: true
            selectByMouse: true
            wrapMode: TextEdit.WrapAtWordBoundaryOrAnywhere
            horizontalAlignment: run.align
            color: run.tone
            selectionColor: run.tk.color_accent_line
            selectedTextColor: run.tk.color_text1
            font.pixelSize: run.size
            font.weight: run.weight
            font.capitalization: run.caps ? Font.AllUppercase : Font.MixedCase
        }
        Flow {
            id: flow
            objectName: "runFlow"
            visible: run.rich
            width: run.width
            Repeater {
                model: run.parts
                delegate: TextEdit {
                    id: piece
                    required property var modelData
                    readonly property bool link: modelData.href !== ""
                    width: Math.min(implicitWidth, flow.width)  // a word longer than the column wraps inside it
                    text: modelData.s
                    textFormat: TextEdit.PlainText
                    readOnly: true
                    selectByMouse: !link
                    wrapMode: TextEdit.WrapAnywhere
                    color: link ? (area.containsMouse ? run.tk.color_link_hover : run.tk.color_link) : modelData.b ? run.strongTone : run.tone
                    selectionColor: run.tk.color_accent_line
                    selectedTextColor: run.tk.color_text1
                    font.pixelSize: modelData.c ? run.tk.type_code_size : run.size
                    font.weight: modelData.b ? Font.DemiBold : run.weight
                    font.italic: modelData.i
                    font.underline: false               // canvas links are colour only (FACEDESIGNQA1 F15)
                    font.family: modelData.c ? run.tk.type_family_mono : Qt.application.font.family
                    font.capitalization: run.caps ? Font.AllUppercase : Font.MixedCase
                    Rectangle {
                        visible: piece.modelData.c
                        z: -1
                        anchors.fill: parent
                        radius: run.tk.radius_code / 2
                        color: run.tk.color_surface3
                    }
                    MouseArea {                     // a link only reports its address; the face decides what to open
                        id: area
                        objectName: "linkArea"
                        property string accessibleName: qsTr("Bağlantı: %1").arg(piece.modelData.href)
                        Accessible.role: Accessible.Link
                        Accessible.name: accessibleName
                        visible: piece.link
                        enabled: piece.link
                        anchors.centerIn: parent
                        width: Math.max(run.hitMin, parent.width)
                        height: Math.max(run.hitMin, parent.height)
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: face.linkActivated(piece.modelData.href)
                    }
                }
            }
        }
    }

    component Bullet: Item {                            // a hanging marker in a fixed column, the text beside it
        id: bullet
        property string mark
        property int indent
        property string text
        property var parts: []
        property real size
        property int hitMin
        implicitHeight: body.implicitHeight
        Text {
            objectName: "listMarker"
            text: bullet.mark
            textFormat: Text.PlainText
            color: face.tokens.color_text2
            font.pixelSize: bullet.size
        }
        Run {
            id: body
            x: bullet.indent
            width: bullet.width - bullet.indent
            text: bullet.text
            parts: bullet.parts
            size: bullet.size
            hitMin: bullet.hitMin
        }
    }

    component SideBar: T.ScrollBar {                    // a wide table or code line scrolls sideways inside its own box
        objectName: "sideScroll"
        property int hitMin
        property string accessibleName: qsTr("Yatay kaydırma çubuğu")
        Accessible.name: accessibleName
        policy: T.ScrollBar.AsNeeded
        background: null
        visible: size < 1
        height: hitMin
        topPadding: hitMin - face.tokens.space_6 - face.tokens.space_4
        bottomPadding: face.tokens.space_4
        contentItem: Rectangle { implicitHeight: face.tokens.space_6; radius: height / 2; color: face.tokens.color_scroll || face.tokens.color_line2 }
    }

    // each block reads its data from the Loader that holds it; a missing one reads as an empty object
    Component {
        id: headingBlock
        Run {
            objectName: "headingBlock"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            text: root.joined(block)
            parts: root.parts(block)
            size: typeof block.level === "number" && block.level <= 2 ? root.tk.type_h2_size : root.tk.type_h3_size
            weight: Font.DemiBold
            hitMin: root.hitMin
        }
    }
    Component {
        id: paraBlock
        Run {
            objectName: "paraBlock"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            text: root.joined(block)
            parts: root.parts(block)
            size: root.bodySize
            hitMin: root.hitMin
        }
    }
    Component {
        id: listBlock
        Column {
            id: items
            objectName: "listBlock"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            readonly property bool ordered: block.t === "ol"
            readonly property int indent: ordered ? root.tk.space_24 + root.tk.space_8 : root.tk.space_24
            spacing: root.tk.space_6
            Repeater {
                model: root.arr(items.block.items)
                delegate: Column {
                    id: outer
                    required property var modelData
                    required property int index
                    readonly property bool nested: modelData !== null && typeof modelData === "object" && typeof modelData.length !== "number"
                    width: items.width
                    spacing: root.tk.space_6
                    Bullet {
                        width: outer.width
                        indent: items.indent
                        mark: items.ordered ? (outer.index + 1) + "." : "•"
                        text: root.joined(outer.modelData)
                        parts: root.parts(outer.modelData)
                        size: root.bodySize
                        hitMin: root.hitMin
                    }
                    Repeater {                          // the second and last level
                        model: outer.nested ? root.arr(outer.modelData.items) : []
                        delegate: Bullet {
                            required property var modelData
                            required property int index
                            x: items.indent
                            width: outer.width - items.indent
                            indent: items.indent
                            mark: items.ordered ? (index + 1) + "." : "◦"
                            text: root.joined(modelData)
                            parts: root.parts(modelData)
                            size: root.bodySize
                            hitMin: root.hitMin
                        }
                    }
                }
            }
        }
    }
    Component {
        id: tableBlock
        Flickable {
            id: box
            objectName: "tableBox"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            readonly property var head: root.arr(block.head)
            readonly property var rows: root.arr(block.rows)
            readonly property var aligns: root.arr(block.align)
            readonly property int count: root.columns(head, rows)
            readonly property var cols: root.widths(count, width)
            readonly property real full: {
                var sum = 0
                for (var i = 0; i < cols.length; i++)
                    sum += cols[i]
                return sum + root.tk.space_12 * Math.max(0, count - 1)
            }
            interactive: false
            clip: true
            contentWidth: full
            contentHeight: grid.height
            height: grid.height + (contentWidth > width ? root.hitMin : 0)
            T.ScrollBar.horizontal: SideBar { hitMin: root.hitMin }
            Column {
                id: grid
                Row {
                    objectName: "tableHead"
                    spacing: root.tk.space_12
                    topPadding: root.tk.space_8
                    bottomPadding: root.tk.space_8
                    Repeater {
                        model: box.count
                        delegate: Run {
                            required property int index
                            width: box.cols[index]
                            text: root.joined(box.head[index])
                            size: root.tk.type_label_size
                            weight: Font.DemiBold
                            tone: root.tk.color_text3
                            caps: true
                            align: root.alignOf(box.aligns[index])
                            hitMin: root.hitMin
                        }
                    }
                }
                Repeater {
                    model: box.rows
                    delegate: Column {
                        id: line
                        required property var modelData
                        readonly property var cells: root.arr(modelData)
                        Rectangle { objectName: "tableRule"; width: box.full; height: 1; color: root.tk.color_line1 }
                        Row {
                            spacing: root.tk.space_12
                            topPadding: root.tk.space_10
                            bottomPadding: root.tk.space_10
                            Repeater {
                                model: box.count
                                delegate: Run {
                                    required property int index
                                    width: box.cols[index]
                                    text: root.joined(line.cells[index])
                                    parts: root.parts(line.cells[index])
                                    size: root.tk.type_cell_size
                                    weight: index === 0 && box.count > 1 ? Font.Medium : Font.Normal
                                    tone: index === 0 && box.count > 1 ? root.tk.color_text1 : root.tk.color_text_soft
                                    align: root.alignOf(box.aligns[index])
                                    hitMin: root.hitMin
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    Component {
        id: codeBlock
        Rectangle {
            id: frame
            objectName: "codeBlock"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            readonly property string lang: typeof block.lang === "string" ? block.lang : ""
            color: root.tk.color_surface1
            border.width: 1
            border.color: root.tk.color_line1
            radius: root.tk.radius_button
            implicitHeight: head.height + root.tk.space_12 + scroll.height + root.tk.space_14
            readonly property int blockIndex: parent ? parent.blockIndex : -1
            Item {
                id: head
                objectName: "codeHeader"
                width: frame.width
                height: root.tk.space_20 * 2
                Text {
                    objectName: "codeLang"
                    x: root.tk.space_16
                    anchors.verticalCenter: parent.verticalCenter
                    visible: text !== ""
                    text: frame.lang
                    width: Math.max(0, Math.min(implicitWidth, codeCopy.x - x))
                    elide: Text.ElideRight
                    textFormat: Text.PlainText
                    color: root.tk.color_text3
                    font.family: root.tk.type_family_mono
                    font.pixelSize: root.tk.type_label_size
                    font.weight: Font.Medium
                    lineHeight: root.tk.type_label_line
                    lineHeightMode: Text.FixedHeight
                }
                Rectangle { objectName: "codeRule"; y: parent.height - 1; x: 1; width: parent.width - 2; height: 1; color: root.tk.color_line1 }
                Item {
                    id: codeCopy
                    objectName: "codeCopy"
                    property bool copied: false         // set by a True result, cleared when the pointer leaves
                    property string accessibleName: qsTr("Kod bloğunu kopyala")
                    visible: !root.salih
                    enabled: visible
                    anchors.right: parent.right
                    anchors.rightMargin: root.tk.space_16 - root.tk.space_10   // the label ends where codeLang starts
                    anchors.verticalCenter: parent.verticalCenter
                    width: Math.max(root.hitMin, root.tk.size_control_min, copyLabel.implicitWidth + root.tk.space_10 * 2)
                    height: Math.max(root.hitMin, root.tk.size_control_min)
                    Accessible.role: Accessible.Button
                    Accessible.name: accessibleName
                    Text {
                        id: copyLabel
                        anchors.centerIn: parent
                        text: codeCopy.copied ? qsTr("Kopyalandı") : qsTr("Kopyala")
                        textFormat: Text.PlainText
                        color: copyArea.containsMouse ? root.tk.color_text1 : root.tk.color_text2
                        font.pixelSize: root.tk.type_control_size
                    }
                    MouseArea {
                        id: copyArea
                        anchors.fill: parent
                        hoverEnabled: true              // without it "exited" fires on release
                        cursorShape: Qt.PointingHandCursor
                        onClicked: codeCopy.copied = face.copyBlock(root.entryId, frame.blockIndex) === true
                        onExited: codeCopy.copied = false
                    }
                }
            }
            Flickable {
                id: scroll
                objectName: "codeBox"
                x: root.tk.space_16
                y: head.height + root.tk.space_12
                width: frame.width - root.tk.space_16 * 2
                height: codeText.height + (contentWidth > width ? root.hitMin : 0)
                interactive: false
                clip: true
                contentWidth: codeText.width
                contentHeight: codeText.height
                T.ScrollBar.horizontal: SideBar { hitMin: root.hitMin }
                TextEdit {
                    id: codeText
                    objectName: "codeText"
                    text: root.code(frame.block)
                    textFormat: TextEdit.PlainText
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextEdit.NoWrap
                    color: root.tk.color_text1
                    selectionColor: root.tk.color_accent_line
                    selectedTextColor: root.tk.color_text1
                    font.family: root.tk.type_family_mono
                    font.pixelSize: root.tk.type_code_size
                }
            }
        }
    }
    Component {
        id: noteBlock
        Rectangle {
            id: panel
            objectName: "notePanel"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            color: root.tk.color_accent_surface
            border.width: 1
            border.color: root.tk.color_accent_line
            radius: root.tk.radius_button
            implicitHeight: note.implicitHeight + root.tk.space_12 * 2
            Run {
                id: note
                x: root.tk.space_16
                y: root.tk.space_12
                width: panel.width - root.tk.space_16 * 2
                text: root.joined(panel.block)
                parts: root.parts(panel.block)
                size: root.tk.type_cell_size
                tone: root.tk.color_text_soft           // canvas #C9E9F8 has no token: FACETOKENS1 EK1
                strongTone: root.tk.color_text1
                hitMin: root.hitMin
            }
        }
    }
    Component {
        id: chartBlock                                  // CHARTFENCE1: bar or line, drawn on a Canvas; a malformed field draws less, never throws
        Rectangle {
            id: chart
            objectName: "chartBlock"
            readonly property var block: parent && parent.modelData ? parent.modelData : ({})
            readonly property var labels: root.arr(block.labels)
            readonly property var series: root.arr(block.series)
            readonly property var tones: [root.tk.color_accent, root.tk.color_ok, root.tk.color_needs_you, root.tk.color_link]
            readonly property real slot: plot.width / Math.max(1, labels.length)
            property string accessibleName: chartTitle.text
            Accessible.role: Accessible.Chart
            Accessible.name: accessibleName
            color: root.tk.color_surface1
            border.width: 1
            border.color: root.tk.color_line1
            radius: root.tk.radius_button
            implicitHeight: axis.y + axis.height + root.tk.space_14
            function values(s) { return root.arr(s !== null && typeof s === "object" ? s.values : null) }
            function name(s) { return root.str(s !== null && typeof s === "object" ? s.name : null) }
            Text {
                id: chartTitle
                objectName: "chartTitle"
                x: root.tk.space_16
                y: root.tk.space_12
                width: chart.width - root.tk.space_16 * 2
                text: root.str(chart.block.title)
                elide: Text.ElideRight
                textFormat: Text.PlainText
                color: root.tk.color_text1
                font.pixelSize: root.tk.type_cell_size
                font.weight: Font.Medium
            }
            Flow {
                id: legend
                objectName: "chartLegend"
                x: root.tk.space_16
                y: chartTitle.y + chartTitle.height + root.tk.space_6
                width: chartTitle.width
                spacing: root.tk.space_12
                Repeater {
                    model: chart.series
                    delegate: Row {
                        required property var modelData
                        required property int index
                        spacing: root.tk.space_6
                        Rectangle {
                            anchors.verticalCenter: parent.verticalCenter
                            width: root.tk.space_8
                            height: root.tk.space_8
                            radius: width / 2
                            color: chart.tones[index % chart.tones.length]
                        }
                        Text {
                            text: chart.name(modelData)
                            width: Math.min(implicitWidth, legend.width - root.tk.space_8 - root.tk.space_6)
                            elide: Text.ElideRight
                            textFormat: Text.PlainText
                            color: root.tk.color_text2
                            font.pixelSize: root.tk.type_label_size
                        }
                    }
                }
            }
            Canvas {
                id: plot
                objectName: "chartPlot"
                x: root.tk.space_16
                y: legend.y + legend.height + root.tk.space_12
                width: chartTitle.width
                height: root.tk.size_col_part
                onWidthChanged: requestPaint()
                onPaint: {
                    var ctx = getContext("2d"), lo = 0, hi = 0, count = chart.series.length
                    ctx.reset()
                    for (var s = 0; s < count; s++) {
                        var vs = chart.values(chart.series[s])
                        for (var i = 0; i < vs.length; i++)
                            if (typeof vs[i] === "number" && isFinite(vs[i])) { lo = Math.min(lo, vs[i]); hi = Math.max(hi, vs[i]) }
                    }
                    if (chart.labels.length < 1)
                        return
                    // scale first: hi - lo overflows near 1e308; all zero puts the baseline in the middle
                    var scale = Math.max(-lo, hi), mark = root.tk.space_6
                    if (scale === 0) { lo = -1; hi = 1; scale = 1 }
                    var top = hi / scale, range = top - lo / scale, base = Math.min(height * top / range, height - 1), bar = chart.slot / (count + 1)
                    ctx.fillStyle = root.tk.color_line2
                    ctx.fillRect(0, base, width, 1)
                    for (var t = 0; t < count; t++) {
                        var v = chart.values(chart.series[t]), tone = chart.tones[t % chart.tones.length], open = false
                        ctx.fillStyle = tone
                        ctx.strokeStyle = tone
                        ctx.lineWidth = 2
                        ctx.beginPath()
                        for (var k = 0; k < v.length && k < chart.labels.length; k++) {
                            if (typeof v[k] !== "number" || !isFinite(v[k]))
                                continue
                            var y = height * (top - v[k] / scale) / range, px = chart.slot * k + chart.slot / 2
                            if (chart.block.type === "line") {
                                if (open)
                                    ctx.lineTo(px, y)
                                else
                                    ctx.moveTo(px, y)
                                open = true
                                ctx.fillRect(px - mark / 2, y - mark / 2, mark, mark)
                            } else {
                                ctx.fillRect(chart.slot * k + bar / 2 + bar * t, Math.min(y, base), bar, Math.max(1, Math.abs(y - base)))
                            }
                        }
                        if (chart.block.type === "line")
                            ctx.stroke()
                    }
                }
            }
            Item {
                id: axis
                objectName: "chartAxis"
                x: plot.x
                y: plot.y + plot.height + root.tk.space_6
                width: plot.width
                height: childrenRect.height
                Repeater {
                    model: chart.labels
                    delegate: Text {
                        required property var modelData
                        required property int index
                        x: chart.slot * index
                        width: chart.slot
                        text: root.str(modelData)
                        horizontalAlignment: Text.AlignHCenter
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        color: root.tk.color_text3
                        font.pixelSize: root.tk.type_label_size
                    }
                }
            }
        }
    }
    Component {
        id: ruleBlock
        Rectangle { objectName: "ruleLine"; height: 1; color: root.tk.color_line1 }
    }
}
