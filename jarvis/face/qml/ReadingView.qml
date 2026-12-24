import QtQuick
import QtQuick.Templates as T

// FACEREAD1: canvas frame 1, the reading view. It draws face.rows only and calls face slots; it opens nothing.
// The original reading column remains the fallback for hosts with an older token set.
Item {
    id: view
    objectName: "readingView"
    readonly property var tk: face.tokens
    readonly property int columnWidth: 736      // standalone fallback
    property int axisWidth: tk.size_reading_col_min || columnWidth
    property int topGap: tk.space_16            // Tam: 20 above the first turn
    readonly property int hitMin: tk.size_control_min
    readonly property int column: Math.min(axisWidth, width)
    property bool following: true               // the view sticks to the bottom while the user is there
    property bool unseen: false                 // something arrived while the user was scrolled up
    property bool settling: false               // true while the view itself moves to the bottom
    property int freshFrom: -1                  // MOTIONMSG1: the index of the first row just sent, until the list has made it
    property bool wasEmpty: false               // PK3READ1: the view has stood without a row, so a row at 0 is a first message
    property var collapsedIds: ({})             // Daralt state per entryId: off-screen delegates die, this map does not
    // FACESTRIP1: face.newer / face.answerId are view.py's bounded int / str; a face without them is never paged
    readonly property bool paged: typeof face.newer === "number" && face.newer > 0
    readonly property string answerKey: typeof face.answerId === "string" ? face.answerId : ""
    property bool answerReady: false            // paged, an answer bound, and that row not on this page
    onPagedChanged: pickAnswer()
    onAnswerKeyChanged: pickAnswer()

    readonly property int quoteMax: 4000        // composer.MAX_SEND_CHARS
    readonly property Item quoteSource: {
        var edit = view.Window.activeFocusItem
        for (var p = edit; p; p = p.parent) {
            if (p === list.contentItem)
                return edit.readOnly === true && typeof edit.selectedText === "string"
                    && edit.selectedText.length > 0 ? edit : null
        }
        return null
    }
    property Item previousSource: null
    onQuoteSourceChanged: {
        if (previousSource && previousSource.selectedText)
            previousSource.deselect()
        previousSource = quoteSource
    }
    readonly property bool quoteOpen: {
        var c = face && face.composer
        return !!c && typeof c.text === "string" && typeof face.textEdited === "function"
            && c.state !== "listening" && c.state !== "transcribing"
            && c.dictStep !== "recording" && c.dictStep !== "transcribing"
    }

    function quote() {
        var edit = quoteSource
        if (!edit || !quoteOpen)
            return
        var draft = face.composer.text
        var room = quoteMax - draft.length - 2  // reserve the blank line before the draft
        var lines = edit.selectedText.split(/\r\n|[\r\n\u2028\u2029]/), out = []
        for (var i = 0; i < lines.length && room >= 2; i++) {
            var line = "> " + lines[i]
            if (!out.length && !lines[i].trim())
                continue                        // a quote never starts with a blank line (nothing real fits -> draft unchanged)
            if (line.length > room) {           // keep whole lines, including both halves of any surrogate pair
                if (out.length)
                    break                       // never skip a middle line: the quote stays one contiguous run
                continue                        // spec D1: only leading lines that never fit are dropped
            }
            out.push(line)
            room -= line.length + 1
        }
        while (out.length && !out[out.length - 1].slice(2).trim())
            out.pop()                           // nor ends with one
        if (out.length) {
            face.textEdited(out.join("\n") + "\n\n" + draft)
            if (edit)
                edit.deselect()
        }
    }

    function pickAnswer() {
        var shown = false
        for (var i = 0; i < shownIds.count; i++) {
            var o = shownIds.objectAt(i)
            if (o !== null && o.entryId === answerKey)
                shown = true
        }
        answerReady = paged && answerKey !== "" && !shown
    }

    function toggleCollapsed(id) {              // reassigned, never mutated, so the delegates' bindings see it
        if (typeof id !== "string" || id === "")
            return                              // no entryId, nothing to keep the state under
        var next = Object.assign({}, collapsedIds), key = "id:" + id   // prefix: "__proto__" stays a plain key
        if (next[key] === true)
            delete next[key]
        else
            next[key] = true
        collapsedIds = next
    }
    function endY() {                           // the true end, bottom margin included
        return Math.max(list.originY - list.topMargin, list.originY + list.contentHeight + list.bottomMargin - list.height)
    }
    function toEnd() {
        settling = true
        list.positionViewAtEnd()                // creates the last rows; it leaves the bottom margin out
        list.contentY = endY()
        settling = false
        following = true
        unseen = false
    }
    function followEnd() {                      // deferred: a wheel-up between the queue and the run wins
        if (following)
            toEnd()
        freshFrom = -1                          // the new rows exist now: one made again later never plays
    }
    // MOTIONMSG1: a turn just sent: at most it and its reply, at the very end, right after a real turn. A first load,
    // another topic or page starts at the top or after the fold line; view.py updates `newer` after the rows.
    // PK3READ1: the first message of all has no turn before it: one row alone, into a view that stood empty. A topic
    // change takes the old rows out and puts the new ones in within one turn, so noteEmpty never sees it empty.
    function sent(first, last) {
        if (!following || paged || last !== face.rows.rowCount() - 1)
            return false
        if (first === 0)
            return wasEmpty && last === 0
        var before = list.itemAtIndex(first - 1)
        return last - first < 2 && before !== null && before.kind !== "earlier"
    }
    function noteEmpty() { wasEmpty = face.rows.rowCount() === 0 }
    function arrived() {
        if (following)
            Qt.callLater(view.followEnd)
        else
            unseen = true
    }
    function scrollBy(dy) {
        endGlide.settle()                       // PK3READ1: the user's own scroll wins over the glide
        list.contentY = Math.max(list.originY - list.topMargin, Math.min(endY(), list.contentY + dy))
    }
    // BLOCKVIEW1: the keyboard can stand on a table or a chart; one that Tab reaches outside the shown part is brought into it
    readonly property Item keyItem: view.Window.activeFocusItem
    onKeyItemChanged: Qt.callLater(view.showKeyItem)
    function showKeyItem() {
        var it = view.keyItem
        if (!it || it.objectName !== "liveBlock") return
        var top = it.mapToItem(list, 0, 0).y
        if (top >= list.height) view.scrollBy(top + Math.min(it.height, list.height) - list.height)
        else if (top + it.height <= 0) view.scrollBy(top)
    }
    Component.onCompleted: { Qt.callLater(view.toEnd); Qt.callLater(view.noteEmpty) }

    Connections {
        target: face.rows
        function onRowsInserted(parent, first, last) {
            view.freshFrom = view.sent(first, last) ? first : -1
            view.wasEmpty = false
            view.arrived()
        }
        function onRowsRemoved() { Qt.callLater(view.noteEmpty) }
        function onDataChanged() { view.arrived() }
        function onModelReset() { view.wasEmpty = false; Qt.callLater(view.noteEmpty); view.arrived() }
    }

    ListView {
        id: list
        objectName: "readingList"
        anchors.fill: parent
        interactive: false                      // wheel and scrollbar only: a drag selects text, it never scrolls
        clip: true
        topMargin: view.topGap
        bottomMargin: view.tk.space_24
        model: face.rows
        onContentYChanged: {
            if (view.settling)
                return
            view.following = atYEnd
            if (atYEnd)
                view.unseen = false
        }
        onContentHeightChanged: if (view.following && !view.settling) Qt.callLater(view.followEnd)
        // DICTHIDE1: a notice above the composer shrinks this view; contentY stays, so re-follow or the newest rows hide
        onHeightChanged: if (view.following && !view.settling) Qt.callLater(view.followEnd)

        T.ScrollBar.vertical: T.ScrollBar {
            objectName: "readingScroll"
            property string accessibleName: qsTr("Dikey kaydırma çubuğu")
            Accessible.name: accessibleName
            onPressedChanged: if (pressed) endGlide.settle()
            policy: T.ScrollBar.AsNeeded
            background: null
            visible: size < 1
            width: view.hitMin
            leftPadding: view.hitMin - view.tk.space_6 - view.tk.space_4
            rightPadding: view.tk.space_4
            contentItem: Rectangle { implicitWidth: view.tk.space_6; radius: width / 2; color: view.tk.color_scroll || view.tk.color_line2 }
        }

        delegate: Item {
            id: row
            objectName: "readingRow"
            required property int index
            required property string entryId
            required property string kind
            required property string who
            required property string sourceLabel
            required property string time
            required property int voiceSeconds
            required property int readMinutes
            required property var blocks
            required property var chips
            required property string cardId
            readonly property int gap: index === 0 ? 0 : view.tk.space_24 + view.tk.space_6
            width: ListView.view.width
            height: gap + body.height

            Loader {
                id: body
                objectName: "turnBody"
                x: (row.width - view.column) / 2
                y: row.gap
                width: view.column
                sourceComponent: row.kind === "earlier" ? earlier
                    : row.who === "salih" ? salih : row.who === "jarvis" ? jarvis : null
                onLoaded: if (row.who === "salih" && view.freshFrom >= 0 && row.index >= view.freshFrom) item.arrive()
            }
            Component {
                id: salih
                SalihTurn {
                    hitMin: view.hitMin
                    entryId: row.entryId
                    sourceLabel: row.sourceLabel
                    time: row.time
                    voiceSeconds: row.voiceSeconds
                    blocks: row.blocks
                    chips: row.chips
                }
            }
            Component {
                id: jarvis
                JarvisTurn {
                    hitMin: view.hitMin
                    entryId: row.entryId
                    cardId: row.cardId
                    time: row.time
                    readMinutes: row.readMinutes
                    blocks: row.blocks
                    chips: row.chips
                    collapsed: view.collapsedIds["id:" + row.entryId] === true
                    onCollapseToggled: view.toggleCollapsed(row.entryId)
                }
            }
            Component {
                id: earlier
                Item {                          // FACESTRIP1: the fold line is a button for this device's older page
                    objectName: "earlierShow"
                    property string accessibleName: qsTr("Önceki turları göster")
                    Accessible.role: Accessible.Button
                    Accessible.name: accessibleName
                    height: Math.max(view.hitMin, earlierText.implicitHeight)
                    Text {
                        id: earlierText
                        objectName: "earlierLine"
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter
                        textFormat: Text.PlainText
                        horizontalAlignment: Text.AlignHCenter
                        wrapMode: Text.Wrap
                        text: qsTr("Önceki %1 tur · %2 · Göster").arg(row.readMinutes).arg(row.time)
                        color: view.tk.color_text3
                        font.pixelSize: view.tk.type_meta_size
                        lineHeight: view.tk.type_meta_line
                        lineHeightMode: Text.FixedHeight
                    }
                    MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: if (typeof face.showOlder === "function") face.showOlder() }
                }
            }
        }
    }

    // MOTIONMSG1: the list is at its end already; only the picture of its content glides the last bit.
    Arrive { id: endGlide; objectName: "endGlide"; target: list.contentItem; dy: view.tk.space_12; fromOpacity: 1 }

    // Outside the message delegates so the selectable text cannot take the button's press.
    Item {
        id: quoteLayer
        anchors.fill: parent
        readonly property rect line: {
            var edit = view.quoteSource
            if (!edit)
                return Qt.rect(0, 0, 0, 0)
            // mapToItem and positionToRectangle don't expose their scroll and layout dependencies.
            var scroll = list.contentY, shift = endGlide.shift ? endGlide.shift.y : 0, viewportWidth = view.width, textWidth = edit.width
            return edit.mapToItem(quoteLayer, edit.positionToRectangle(edit.selectionEnd))
        }
        Rectangle {
            id: quoteButton
            objectName: "quoteButton"
            property string accessibleName: qsTr("Alıntıla")
            Accessible.role: Accessible.Button
            Accessible.name: accessibleName
            visible: view.quoteOpen && view.quoteSource !== null
                && quoteLayer.line.y >= 0 && quoteLayer.line.y < list.height
            width: Math.max(view.hitMin, quoteLabel.implicitWidth + view.tk.space_10 * 2)
            height: view.hitMin
            x: Math.max(0, Math.min(quoteLayer.line.x, view.width - width))
            y: {
                var below = quoteLayer.line.y + quoteLayer.line.height
                return below + height <= list.height ? below : Math.max(0, quoteLayer.line.y - height)
            }
            radius: view.tk.radius_button
            color: view.tk.color_surface2
            border.color: quoteArea.containsMouse ? view.tk.color_accent_line : view.tk.color_line2
            Text {
                id: quoteLabel
                anchors.centerIn: parent
                text: quoteButton.accessibleName
                textFormat: Text.PlainText
                color: view.tk.color_text1
                font.pixelSize: view.tk.type_control_size
            }
            MouseArea {
                id: quoteArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: view.quote()
            }
        }
    }

    WheelHandler {
        objectName: "readingWheel"
        target: null                            // it only scrolls; it never scales or moves the view
        onWheel: (event) => view.scrollBy(-(event.pixelDelta.y !== 0 ? event.pixelDelta.y : event.angleDelta.y / 2))
    }

    Item {                                      // FACECILA4B EK5: the hit is size.control_min; the pill drawn in it is 40
        objectName: "newAnswerPill"
        property string accessibleName: qsTr("En sona git")
        Accessible.role: Accessible.Button
        Accessible.name: accessibleName
        visible: view.unseen && !view.following && !view.paged   // FACESTRIP1: the paged strip takes this place
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: view.tk.space_14
        height: view.hitMin
        width: Math.max(view.hitMin, pillText.implicitWidth + view.tk.space_16 * 2)
        Text {                                  // stays the first child, drawn over the face
            id: pillText
            z: 1
            anchors.centerIn: parent
            text: qsTr("En sona git")           // the canvas count "· 1 yeni cevap" has no view field (K41)
            textFormat: Text.PlainText
            color: view.tk.color_text1
            font.weight: Font.Medium
            font.pixelSize: view.tk.type_meta_size
        }
        Item {
            id: pillFace
            objectName: "newAnswerPillFace"
            width: parent.width
            height: view.tk.space_40 || view.tk.space_20 * 2
            anchors.verticalCenter: parent.verticalCenter
            Rectangle {
                objectName: "newAnswerPillBody"
                anchors.fill: parent
                radius: view.tk.radius_pill
                color: view.tk.color_float || view.tk.color_surface2
                border.color: view.tk.color_rim || view.tk.color_line2
                border.width: 1
            }
        }
        MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: { view.toEnd(); endGlide.play() } }
    }

    Instantiator {                              // FACESTRIP1: the shown rows' ids, kept only while paged
        id: shownIds
        model: view.paged ? face.rows : 0
        delegate: QtObject {
            readonly property string entryId: typeof model.entryId === "string" ? model.entryId : ""
            onEntryIdChanged: Qt.callLater(view.pickAnswer)
        }
        onObjectAdded: Qt.callLater(view.pickAnswer)
        onObjectRemoved: Qt.callLater(view.pickAnswer)
    }

    Item {                                      // FACESTRIP1 K72: pinned to the bottom while this device is paged
        id: strip
        objectName: "pagedStrip"
        visible: view.paged
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: view.tk.space_14
        height: view.hitMin
        width: Math.min(view.width, stripRow.implicitWidth + view.tk.space_16 * 2)   // PSFIX: the sink never leaves the view
        Rectangle {                             // drawn like the pill it replaces
            objectName: "pagedStripBody"
            width: parent.width
            height: view.tk.space_40 || view.tk.space_20 * 2
            anchors.verticalCenter: parent.verticalCenter
            radius: view.tk.radius_pill
            color: view.tk.color_float || view.tk.color_surface2
            border.color: view.tk.color_rim || view.tk.color_line2
            border.width: 1
        }
        MouseArea {                             // PSFIX: eats every press, hover and cursor on the body, so no control under it fires; wheel still scrolls
            anchors.fill: parent
            acceptedButtons: Qt.AllButtons
            hoverEnabled: true
            cursorShape: Qt.ArrowCursor
        }
        Row {
            id: stripRow
            anchors.centerIn: parent
            spacing: view.tk.space_12
            Text {
                objectName: "pagedAnswer"
                visible: view.answerReady
                anchors.verticalCenter: parent.verticalCenter
                text: qsTr("Cevap hazır")       // K74: the reply to this device's turn is below the page
                textFormat: Text.PlainText
                color: view.tk.color_text1
                font.weight: Font.Medium
                font.pixelSize: view.tk.type_meta_size
            }
            Item {
                objectName: "pagedHide"
                property string accessibleName: qsTr("Eski turları gizle")
                Accessible.role: Accessible.Button
                Accessible.name: accessibleName
                height: view.hitMin
                width: Math.max(view.hitMin, hideText.implicitWidth)
                Text {
                    id: hideText
                    anchors.centerIn: parent
                    text: qsTr("Gizle")
                    textFormat: Text.PlainText
                    color: view.tk.color_accent
                    font.weight: Font.Medium
                    font.pixelSize: view.tk.type_meta_size
                }
                MouseArea { anchors.fill: parent; cursorShape: Qt.PointingHandCursor; onClicked: if (typeof face.showNewest === "function") face.showNewest() }
            }
        }
    }
}
