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
    property bool large: false                          // BLOCKVIEW1: the same live table or chart with larger type, in the large view
    property real largeHeight: 0                        // the most a large block may take; a longer table scrolls inside it
    property Item scroller: null                        // the large table, moved by wheel and keys
    property real grain: 1                              // BLOCKPNG1: canvas pixels per unit, so a picture of a chart stays sharp
    property bool painted: false                        // its canvas has drawn once
    property bool still: false                          // ASIMAGE2: this copy is only drawn to become a picture in the chat
    signal openAsked(int blockIndex, Item from, Item back)
    signal menuAsked(int blockIndex, Item from, real x, real y)
    activeFocusOnTab: large
    Keys.onPressed: (event) => {
        if (!large || scroller === null)
            return
        const step = hitMin, leaf = scroller.height - hitMin
        const by = event.key === Qt.Key_Up ? [0, -step] : event.key === Qt.Key_Down ? [0, step]
            : event.key === Qt.Key_Left ? [-step, 0] : event.key === Qt.Key_Right ? [step, 0]
            : event.key === Qt.Key_PageUp ? [0, -leaf] : event.key === Qt.Key_PageDown ? [0, leaf]
            : event.key === Qt.Key_Home ? [0, -scroller.contentHeight] : event.key === Qt.Key_End ? [0, scroller.contentHeight] : null
        if (by === null)
            return
        scrollLarge(by[0], by[1])
        event.accepted = true
    }

    function scrollLarge(dx, dy) {
        if (scroller === null)
            return
        scroller.contentX = Math.max(0, Math.min(scroller.contentX + dx, scroller.contentWidth - scroller.width))
        scroller.contentY = Math.max(0, Math.min(scroller.contentY + dy, scroller.contentHeight - scroller.height))
    }
    function live(b) {                                  // the blocks with a large view and a menu
        return b !== null && typeof b === "object" && (b.t === "table" || b.t === "chart") && pick(b) !== null
    }
    function taken(item, x, y, linksOnly) {             // a click here already has a meaning: a link, a scroll bar, words, a selection
        if (!item.visible || !item.enabled)
            return false
        const inside = item.contains(Qt.point(x, y))
        if (item.objectName === "linkArea" || item.objectName === "sideScroll" || item.objectName === "downScroll")
            return inside && (item.objectName === "linkArea" || !linksOnly)
        if (!linksOnly && inside && item.selectedText !== undefined && (item.selectedText !== "" || (item.text !== ""
                && Math.abs(x - item.positionToRectangle(item.positionAt(x, y)).x) <= item.font.pixelSize / 2)))
            return true
        for (var i = 0; i < item.children.length; i++) {
            const p = item.mapToItem(item.children[i], x, y)
            if (taken(item.children[i], p.x, p.y, linksOnly))
                return true
        }
        return false
    }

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
        const grow = large ? tk.type_topics_title_size / tk.type_cell_size : 1   // the fixed columns grow with the type
        var first = (tk.size_col_status + tk.space_10) * grow, last = (tk.size_col_part + tk.space_20) * grow
        var fixed = count > 2 ? first + last : count > 1 ? first : 0
        var flex = Math.max(1, count - (count > 2 ? 2 : count > 1 ? 1 : 0))
        var share = Math.max(tk.size_col_status * grow, (full - fixed - tk.space_12 * Math.max(0, count - 1)) / flex)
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
            // ASIMAGE2: he asked for a picture. The live block stays until the picture is there, and when there can be none.
            readonly property bool pictured: picture.item?.ready === true
            implicitHeight: gap + (pictured ? picture.height : load.height)
            Loader {
                id: picture
                active: well.block?.asPicture === true   // stillOf decides; this only spares the work
                y: well.gap
                width: well.width
                sourceComponent: BlockMenu.Still {
                    entryId: root.entryId
                    blockIndex: well.blockIndex
                    block: well.block
                    hitMin: root.hitMin
                }
            }
            Loader {
                id: load
                readonly property var modelData: well.block   // each block reads parent.modelData
                readonly property int blockIndex: well.blockIndex
                y: well.gap
                width: well.width
                visible: !well.pictured
                sourceComponent: root.pick(well.block)
            }
            Keys.onPressed: (event) => {                // also reached from a cell that holds the focus
                const enter = event.key === Qt.Key_Return || event.key === Qt.Key_Enter || event.key === Qt.Key_Space
                if (event.key === Qt.Key_Menu || (event.key === Qt.Key_F10 && (event.modifiers & Qt.ShiftModifier)))
                    root.menuAsked(well.blockIndex, well, root.tk.space_12, well.gap + root.tk.space_12)
                else if (enter && !root.large && tools.item !== null && tools.item.activeFocus)
                    root.openAsked(well.blockIndex, well, tools.item)
                else
                    return
                event.accepted = true
            }
            Loader {
                id: tools
                active: root.live(well.block)
                width: well.width
                height: well.height
                sourceComponent: liveTools
            }
            Component {
                id: liveTools
                Item {                                  // over the block; only passive handlers, so cells and links keep their clicks
                    id: live
                    objectName: "liveBlock"
                    property Item before: null          // what had the focus before the press
                    property point pressed              // where the left button went down
                    property bool armed: false          // on a free spot, and not moved since
                    property string accessibleName: well.block !== null && well.block.t === "chart" ? qsTr("Grafik") : qsTr("Tablo")
                    activeFocusOnTab: !root.large
                    Accessible.role: Accessible.Grouping
                    Accessible.name: accessibleName
                    function used(at, linksOnly) {
                        const p = live.mapToItem(load.item, at.x, at.y)
                        return root.taken(load.item, p.x, p.y, linksOnly)
                    }
                    function free(at) {
                        const onGrow = grow.visible && grow.contains(live.mapToItem(grow, at.x, at.y))
                        return onGrow ? !used(at, true) : at.y >= well.gap && !used(at, false)
                    }
                    HoverHandler { id: over }
                    PointHandler {                      // it only watches; a TapHandler here would keep the press from the cells
                        enabled: !root.large
                        acceptedButtons: Qt.LeftButton
                        onActiveChanged: {
                            if (active) {
                                live.before = live.Window.activeFocusItem
                                live.pressed = point.position
                                live.armed = live.free(live.pressed)
                            } else if (live.armed) {
                                live.armed = false
                                if (live.free(point.position))      // a short drag can still end on words
                                    root.openAsked(well.blockIndex, well, live.before)
                            }
                        }
                        onPointChanged: if (active && Math.hypot(point.position.x - live.pressed.x, point.position.y - live.pressed.y)
                                            >= Application.styleHints.startDragDistance) live.armed = false
                    }
                    TapHandler {
                        acceptedButtons: Qt.RightButton
                        onTapped: (point) => {
                            if (point.position.y >= well.gap)
                                root.menuAsked(well.blockIndex, well, point.position.x, point.position.y)
                        }
                    }
                    WheelHandler {
                        enabled: root.large
                        target: null
                        onWheel: (event) => {
                            const by = -(event.pixelDelta.y !== 0 ? event.pixelDelta.y : event.angleDelta.y / 2)
                            const side = (event.modifiers & Qt.ShiftModifier) !== 0
                            root.scrollLarge(side ? by : 0, side ? 0 : by)
                        }
                    }
                    WheelHandler {
                        enabled: root.large
                        target: null
                        orientation: Qt.Horizontal
                        onWheel: (event) => root.scrollLarge(-(event.pixelDelta.x !== 0 ? event.pixelDelta.x : event.angleDelta.x / 2), 0)
                    }
                    Rectangle {
                        objectName: "liveFocus"
                        visible: live.activeFocus
                        y: well.gap
                        width: live.width
                        height: live.height - well.gap
                        radius: root.tk.radius_button
                        color: "transparent"
                        border.width: 2
                        border.color: root.tk.color_focus || root.tk.color_accent_line
                    }
                    Item {
                        id: grow
                        objectName: "blockGrow"
                        property string accessibleName: qsTr("Büyüt")
                        visible: !root.large && (over.hovered || live.activeFocus)
                        x: live.width - width
                        y: Math.max(0, well.gap - height / 2)
                        width: root.hitMin
                        height: root.hitMin
                        Accessible.role: Accessible.Button
                        Accessible.name: accessibleName
                        Accessible.onPressAction: root.openAsked(well.blockIndex, well, live)
                        HoverHandler { id: overGrow; cursorShape: Qt.PointingHandCursor }
                        Rectangle {
                            x: parent.width - width - root.tk.space_4
                            y: Math.max(0, well.gap - height / 2) - parent.y
                            width: root.tk.size_chip
                            height: root.tk.size_chip
                            radius: root.tk.radius_code
                            color: root.tk.color_surface2
                            border.width: 1
                            border.color: root.tk.color_line2
                            FaceIcon {
                                anchors.centerIn: parent
                                name: "full"
                                size: root.tk.space_14
                                color: overGrow.hovered ? root.tk.color_text1 : root.tk.color_text2
                            }
                        }
                    }
                }
            }
        }
    }

    component Run: Item {                               // one selectable TextEdit, or word pieces when the spans are styled
        id: run
        readonly property var tk: face.tokens
        property string text
        property var parts: []
        property real size: tk.type_body_size
        property real codeSize: tk.type_code_size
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
            persistentSelection: true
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
                    persistentSelection: true
                    wrapMode: TextEdit.WrapAnywhere
                    color: link ? (area.containsMouse ? run.tk.color_link_hover : run.tk.color_link) : modelData.b ? run.strongTone : run.tone
                    selectionColor: run.tk.color_accent_line
                    selectedTextColor: run.tk.color_text1
                    font.pixelSize: modelData.c ? run.codeSize : run.size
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
    component DownBar: T.ScrollBar {                    // the same bar on its side, for a long table in the large view
        id: downBar
        objectName: "downScroll"
        property int hitMin
        property string accessibleName: qsTr("Dikey kaydırma çubuğu")
        Accessible.name: accessibleName
        policy: T.ScrollBar.AsNeeded
        background: null
        width: hitMin
        leftPadding: hitMin - face.tokens.space_6 - face.tokens.space_4
        rightPadding: face.tokens.space_4
        contentItem: Rectangle {
            implicitWidth: face.tokens.space_6
            radius: width / 2
            color: face.tokens.color_scroll || face.tokens.color_line2
        }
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
            readonly property real side: root.large ? root.hitMin : 0   // the room of the bar on the right
            readonly property real natural: grid.height + (contentWidth > width ? root.hitMin : 0)
            readonly property var cols: root.widths(count, width - side)
            readonly property real full: {
                var sum = 0
                for (var i = 0; i < cols.length; i++)
                    sum += cols[i]
                return sum + root.tk.space_12 * Math.max(0, count - 1)
            }
            interactive: false
            clip: true
            contentWidth: root.large ? Math.floor(full + side) : full
            contentHeight: root.large ? natural : grid.height
            height: root.large ? Math.min(natural, root.largeHeight) : natural
            Component.onCompleted: if (root.large || root.still) root.scroller = box
            T.ScrollBar.horizontal: SideBar { hitMin: root.hitMin }
            T.ScrollBar.vertical: DownBar { hitMin: root.hitMin; visible: root.large && size < 1; bottomPadding: root.hitMin }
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
                            size: root.large ? root.tk.type_body_size : root.tk.type_label_size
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
                                    size: root.large ? root.tk.type_topics_title_size : root.tk.type_cell_size
                                    codeSize: root.large ? root.tk.type_pane_title_size : root.tk.type_code_size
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
            // CHARTPOL1 named constants: nice steps, tick counts, alphas and curve tension
            readonly property var niceSteps: [1, 2, 5]
            readonly property int decade: 10
            readonly property int maxIntervals: 5
            readonly property int minIntervals: 3
            readonly property var groupDigits: new RegExp("\\B(?=(\\d{3})+(?!\\d))", "g")
            readonly property real areaAlpha: 0.28
            readonly property real badgeAlpha: 0.1
            readonly property real tension: 0.35
            readonly property real strokeWidth: 2.5
            readonly property var dash: [3, 4]
            readonly property real safeUnits: 1e15      // CHARTPOL1FFIX: grid ends stay where a + 1 is exact (below 2^53)
            readonly property string unit: root.str(block.unit)
            readonly property var grid: domain()        // [a, b, step]: ticks a..b times step
            readonly property int places: grid[2] >= 1 ? 0 : Math.min(decade, Math.ceil(-Math.log10(grid[2])) + 1)
            readonly property var tickTexts: { var out = []; for (var k = 0; k <= steps(grid); k++) out.push(fmt((grid[0] + k) * grid[2], unit, places)); return out }
            readonly property string headlineText: typeof block.headline === "number" ? fmt(block.headline, unit) : ""
            readonly property real delta: typeof block.delta === "number" && isFinite(block.delta) ? block.delta : 0
            readonly property string deltaText: typeof block.delta === "number" && isFinite(block.delta)
                                                ? (delta > 0 ? "+" : delta < 0 ? "-" : "") + fmt(Math.abs(delta), unit) : ""
            readonly property color deltaTone: delta > 0 ? root.tk.color_ok : delta < 0 ? root.tk.color_needs_you : root.tk.color_text2
            readonly property real xWidest: { var w = 0; for (var i = 0; i < labels.length; i++) w = Math.max(w, metrics.advanceWidth(root.str(labels[i]))); return Math.ceil(Math.min(w, (root.tk.space_24 * 2) * 2)) + 1 }
            // a label wider than its slot may be clamped at an edge by half its width, so thinning then keeps two widths apart
            readonly property int stride: xWidest + root.tk.space_8 <= slot ? 1 : Math.ceil((xWidest * 2 + root.tk.space_8) / Math.max(1, slot))
            property string accessibleName: [chartTitle.text, headlineText, deltaText].filter(function (t) { return t !== "" }).join(", ")
            Accessible.role: Accessible.Chart
            Accessible.name: accessibleName
            color: root.tk.color_surface1
            border.width: 1
            border.color: root.tk.color_line1
            radius: root.tk.radius_button
            implicitHeight: axis.y + axis.height + root.tk.space_14
            function values(s) { return root.arr(s !== null && typeof s === "object" ? s.values : null) }
            function name(s) { return root.str(s !== null && typeof s === "object" ? s.name : null) }
            function fmt(v, unit, places) {             // tr-TR: "." groups thousands, "," marks decimals
                if (typeof v !== "number" || !isFinite(v))
                    return ""
                var fixed = unit === "TL" || unit === "USD" ? 2 : unit === "%" || unit === "x" ? 1 : -1
                var s = Math.abs(v).toFixed(fixed >= 0 ? fixed : places === undefined ? 2 : places)
                if (s.indexOf("e") < 0) {               // toFixed keeps exponent form from 1e21 up
                    var part = s.split("."), frac = part.length > 1 ? part[1] : ""
                    frac = fixed >= 0 ? frac : frac.replace(/0+$/, "")
                    s = part[0].replace(groupDigits, ".") + (frac !== "" ? "," + frac : "")
                }
                var sign = v < 0 && s.replace(/[0.,]/g, "") !== "" ? "-" : ""
                if (unit === "TL" || unit === "USD")
                    return sign + (unit === "TL" ? "₺" : "$") + s
                return sign + s + (unit === "%" || unit === "x" ? unit : unit === "s" || unit === "ms" ? " " + unit : "")
            }
            function ticks(lo, hi, least) {             // nice 1/2/5 x 10^n step, 3..5 intervals; in step units so 1e308 never overflows
                if (lo === hi) {
                    if (lo > 0) lo = 0
                    else if (lo < 0) hi = 0
                    else hi = 1
                }
                var mag = Math.pow(decade, Math.floor(Math.log10(hi / maxIntervals - lo / maxIntervals)))
                for (var i = 0; i < maxIntervals && isFinite(mag) && mag > 0; i++, mag *= decade)
                    for (var j = 0; j < niceSteps.length; j++) {
                        var step = Math.max(niceSteps[j] * mag, least), a = Math.floor(lo / step), b = Math.ceil(hi / step)
                        var top = Math.max(b, a + minIntervals)
                        if (isFinite(step) && b - a <= maxIntervals && Math.abs(a) <= safeUnits && Math.abs(top) <= safeUnits)
                            return [a, top, step]
                    }
                return [lo < 0 ? -1 : 0, 1, Math.max(Math.abs(lo), Math.abs(hi), 1)]
            }
            function steps(g) {                         // tick intervals a..b as a small whole count, else -1: no ticks, never a float loop
                var n = g[1] - g[0]
                return isFinite(n) && n === Math.floor(n) && n >= 0 && n <= maxIntervals + 1 ? n : -1
            }
            function domain() {                         // bars stand on 0; a line keeps a tight range, below 0 only if its data is
                var lo = Infinity, hi = -Infinity
                for (var s = 0; s < series.length; s++) {
                    var vs = values(series[s])
                    for (var i = 0; i < vs.length && i < labels.length; i++)
                        if (typeof vs[i] === "number" && isFinite(vs[i])) { lo = Math.min(lo, vs[i]); hi = Math.max(hi, vs[i]) }
                }
                if (lo > hi)
                    return [0, minIntervals, 1]
                if (block.type !== "line") { lo = Math.min(lo, 0); hi = Math.max(hi, 0) }
                return ticks(lo, hi, unit === "count" ? 1 : 0)
            }
            function yAt(units) {                       // a value in step units to a plot y, inset so edge dots stay whole
                return root.tk.space_6 + (grid[1] - units) / (grid[1] - grid[0]) * (plot.height - root.tk.space_6 * 2)
            }
            function controls(pts) {                    // monotone cubic: harmonic-mean slopes, 0 at a turn, so a curve stays between its ends
                var n = pts.length, d = [], m = [], out = []
                for (var i = 0; i + 1 < n; i++)
                    d.push((pts[i + 1][1] - pts[i][1]) / (pts[i + 1][0] - pts[i][0]))
                for (i = 0; i < n; i++) {
                    var a = i > 0 ? d[i - 1] : 0, b = i < d.length ? d[i] : 0
                    m.push(i === 0 ? b : i === n - 1 ? a : a * b <= 0 ? 0 : 2 * a * b / (a + b))
                }
                for (i = 0; i + 1 < n; i++) {
                    var dx = (pts[i + 1][0] - pts[i][0]) * tension
                    out.push({ax: pts[i][0] + dx, ay: pts[i][1] + dx * m[i], bx: pts[i + 1][0] - dx, by: pts[i + 1][1] - dx * m[i + 1]})
                }
                return out
            }
            function dotRadius(i, n) { return i === n - 1 ? root.tk.space_10 / 2 : root.tk.space_6 / 2 }
            FontMetrics { id: metrics; font.pixelSize: root.large ? root.tk.type_cell_size : root.tk.type_label_size }
            Text {
                id: chartTitle
                objectName: "chartTitle"
                x: root.tk.space_16
                y: root.tk.space_12
                width: chart.width - root.tk.space_16 * 2 - (range.visible ? range.width + root.tk.space_12 : 0)
                text: root.str(chart.block.title)
                elide: Text.ElideRight
                textFormat: Text.PlainText
                color: (root.tk.color_secondary || root.tk.color_text2)
                font.pixelSize: root.large ? root.tk.type_h3_size : (root.tk.type_button_size || root.tk.type_label_size)
                font.weight: Font.Medium
            }
            Text {
                id: range
                objectName: "chartRange"
                visible: text !== ""
                x: chart.width - root.tk.space_16 - width
                y: chartTitle.y + (chartTitle.height - height) / 2
                width: Math.min(implicitWidth, chart.width / 2 - root.tk.space_16)
                text: root.str(chart.block.range_label)
                elide: Text.ElideRight
                textFormat: Text.PlainText
                color: (root.tk.color_muted || root.tk.color_text3)
                font.pixelSize: root.large ? root.tk.type_cell_size : (root.tk.type_caption_size || root.tk.type_label_size)
            }
            Row {
                id: metric
                visible: chart.headlineText !== "" || chart.deltaText !== ""
                x: root.tk.space_16
                y: chartTitle.y + chartTitle.height + root.tk.space_6
                spacing: root.tk.space_12
                Text {
                    id: headline
                    objectName: "chartHeadline"
                    visible: text !== ""
                    anchors.verticalCenter: parent.verticalCenter
                    width: Math.min(implicitWidth, chart.width - root.tk.space_16 * 2 - (badge.visible ? badge.width + root.tk.space_12 : 0))
                    text: chart.headlineText
                    elide: Text.ElideRight
                    textFormat: Text.PlainText
                    color: root.tk.color_text1
                    font.pixelSize: root.large ? root.tk.type_num_size : (root.tk.type_featured_time_size || root.tk.type_label_size * 2)
                    font.weight: (root.tk.type_featured_time_weight || Font.DemiBold)
                }
                Item {
                    id: badge
                    objectName: "chartDelta"
                    readonly property string text: chart.deltaText
                    readonly property color tone: chart.deltaTone
                    visible: text !== ""
                    anchors.verticalCenter: parent.verticalCenter
                    width: deltaLabel.implicitWidth + root.tk.space_8 * 2
                    height: deltaLabel.implicitHeight + (root.tk.space_4 / 2) * 2
                    Rectangle { anchors.fill: parent; radius: (root.tk.radius_7 || root.tk.radius_code); color: badge.tone; opacity: chart.badgeAlpha }
                    Text {
                        id: deltaLabel
                        anchors.centerIn: parent
                        text: badge.text
                        textFormat: Text.PlainText
                        color: badge.tone
                        font.pixelSize: root.large ? root.tk.type_cell_size : (root.tk.type_caption_size || root.tk.type_label_size)
                    }
                }
            }
            Flow {
                id: legend
                objectName: "chartLegend"
                visible: chart.series.length > 1
                x: root.tk.space_16
                y: metric.visible ? metric.y + metric.height + root.tk.space_8 : chartTitle.y + chartTitle.height + root.tk.space_6
                width: chart.width - root.tk.space_16 * 2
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
                            font.pixelSize: root.large ? root.tk.type_cell_size : root.tk.type_label_size
                        }
                    }
                }
            }
            Item {                                      // the plot's place; the paper below draws it
                id: plot
                objectName: "chartPlot"
                x: yAxis.x + yAxis.width + root.tk.space_8
                y: legend.visible ? legend.y + legend.height + root.tk.space_12
                                  : metric.visible ? metric.y + metric.height + root.tk.space_12 : chartTitle.y + chartTitle.height + root.tk.space_12
                width: Math.max(1, chart.width - x - root.tk.space_16)
                height: root.large ? Math.max(root.tk.size_control_min, root.largeHeight - y - root.tk.space_6 - axis.height - root.tk.space_14)
                    : root.tk.size_col_part
            }
            Canvas {
                id: paper
                x: plot.x
                y: plot.y
                width: plot.width * root.grain
                height: plot.height * root.grain
                scale: 1 / root.grain
                transformOrigin: Item.TopLeft
                onPainted: root.painted = true
                onWidthChanged: requestPaint()
                onHeightChanged: requestPaint()
                function yOf(v) { return chart.yAt(v / chart.grid[2]) }
                function trace(ctx, pts, c) {
                    ctx.beginPath()
                    ctx.moveTo(pts[0][0], pts[0][1])
                    for (var i = 0; i < c.length; i++)
                        ctx.bezierCurveTo(c[i].ax, c[i].ay, c[i].bx, c[i].by, pts[i + 1][0], pts[i + 1][1])
                }
                function dot(ctx, p, r, tone) { ctx.fillStyle = tone; ctx.beginPath(); ctx.arc(p[0], p[1], r, 0, Math.PI * 2); ctx.fill() }
                function bar(ctx, x, w, base, y) {      // the rounded end faces away from the baseline
                    var h = y - base, r = Math.min(root.tk.space_4, w / 2, Math.abs(h)), dir = h < 0 ? 1 : -1
                    if (Math.abs(h) < 1) { ctx.fillRect(x, Math.min(y, base), w, 1); return }
                    ctx.beginPath()
                    ctx.moveTo(x, base)
                    ctx.lineTo(x, y + dir * r)
                    ctx.quadraticCurveTo(x, y, x + r, y)
                    ctx.lineTo(x + w - r, y)
                    ctx.quadraticCurveTo(x + w, y, x + w, y + dir * r)
                    ctx.lineTo(x + w, base)
                    ctx.closePath()
                    ctx.fill()
                }
                onPaint: {
                    var ctx = getContext("2d"), count = chart.series.length, line = chart.block.type === "line"
                    ctx.reset()
                    ctx.scale(root.grain, root.grain)
                    if (chart.labels.length < 1)
                        return
                    ctx.fillStyle = (root.tk.color_grid || root.tk.color_text3)
                    for (var g = 0; g <= chart.steps(chart.grid); g++)
                        for (var gx = 0; gx < plot.width; gx += chart.dash[0] + chart.dash[1])
                            ctx.fillRect(gx, Math.round(chart.yAt(chart.grid[0] + g)), chart.dash[0], 1)
                    var bw = chart.slot / (count + 1), base = yOf(0)
                    for (var s = 0; s < count; s++) {
                        var v = chart.values(chart.series[s]), tone = chart.tones[s % chart.tones.length], pieces = [], open = false
                        for (var k = 0; k < v.length && k < chart.labels.length; k++) {
                            if (typeof v[k] !== "number" || !isFinite(v[k])) {
                                open = false                    // a null ends the piece; a bar's place stays empty
                                continue
                            }
                            ctx.fillStyle = tone
                            if (line) {
                                if (!open)
                                    pieces.push([])
                                open = true
                                pieces[pieces.length - 1].push([chart.slot * k + chart.slot / 2, yOf(v[k])])
                            } else
                                bar(ctx, chart.slot * k + bw / 2 + bw * s, bw, base, yOf(v[k]))
                        }
                        for (var p = 0; p < pieces.length; p++) {
                            var pts = pieces[p]
                            var c = chart.controls(pts)
                            if (s === 0 && pts.length > 1) {        // area under the first series: tone fading into the surface
                                ctx.save()
                                ctx.globalAlpha = chart.areaAlpha
                                var fade = ctx.createLinearGradient(0, 0, 0, plot.height)
                                fade.addColorStop(0, tone)
                                fade.addColorStop(1, root.tk.color_surface1)
                                ctx.fillStyle = fade
                                trace(ctx, pts, c)
                                ctx.lineTo(pts[pts.length - 1][0], plot.height)
                                ctx.lineTo(pts[0][0], plot.height)
                                ctx.closePath()
                                ctx.fill()
                                ctx.restore()
                            }
                            ctx.strokeStyle = tone
                            ctx.lineWidth = chart.strokeWidth
                            ctx.lineJoin = "round"
                            ctx.lineCap = "round"
                            trace(ctx, pts, c)
                            ctx.stroke()
                            for (k = 0; k < pts.length; k++) {
                                var end = p === pieces.length - 1 && k === pts.length - 1   // of the series, not of a piece
                                var r = chart.dotRadius(k, end ? pts.length : pts.length + 1)
                                if (end) {                      // the last point: halo, a surface-coloured ring, then the dot
                                    ctx.globalAlpha = chart.areaAlpha
                                    dot(ctx, pts[k], r + root.tk.space_4, tone)
                                    ctx.globalAlpha = 1
                                    dot(ctx, pts[k], r + 2, root.tk.color_surface1)
                                }
                                dot(ctx, pts[k], r, tone)
                            }
                        }
                    }
                }
            }
            Item {
                id: yAxis
                objectName: "chartYAxis"
                x: root.tk.space_16
                y: plot.y
                width: { var w = 0; for (var i = 0; i < chart.tickTexts.length; i++) w = Math.max(w, metrics.advanceWidth(chart.tickTexts[i])); return Math.ceil(Math.min(w, root.tk.size_col_part, chart.width / 2)) + 1 }
                height: plot.height
                Repeater {
                    model: chart.tickTexts
                    delegate: Text {
                        required property var modelData
                        required property int index
                        y: chart.yAt(chart.grid[0] + index) - height / 2
                        width: yAxis.width
                        text: modelData
                        horizontalAlignment: Text.AlignRight
                        elide: Text.ElideLeft
                        textFormat: Text.PlainText
                        color: root.tk.color_text3
                        font.pixelSize: root.large ? root.tk.type_cell_size : root.tk.type_label_size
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
                        visible: index % chart.stride === 0
                        width: Math.min(chart.xWidest, axis.width)
                        x: Math.max(0, Math.min(axis.width - width, chart.slot * index + chart.slot / 2 - width / 2))
                        text: root.str(modelData)
                        horizontalAlignment: Text.AlignHCenter
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        color: root.tk.color_text3
                        font.pixelSize: root.large ? root.tk.type_cell_size : root.tk.type_label_size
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
