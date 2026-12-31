import QtQuick

// FACEPAIRSCREEN1: "Bu bilgisayarı eşleştir" (QML CONTRACT 17). It draws face.pair and calls
// face.pairEdit / face.pairSubmit; every rule (validation, canSubmit, messages) is the model's.
Item {
    id: screen
    readonly property var t: face.tokens
    readonly property var p: face.pair && typeof face.pair === "object" ? face.pair : ({})
    readonly property bool can: p.canSubmit === true
    readonly property string status: str(p.status)
    readonly property bool sending: status === "sending"
    readonly property bool done: status === "done"
    // SETTINGS1: paired, but the talk could not open here - the saved pairing opens it at the next start
    readonly property string message: !!face.settings && face.settings.stuck === true ? "Eşleşti. Konuşmayı açmak için JARVIS'i yeniden başlat."
        : !!face.settings && face.settings.noShots === true ? "Eşleşti. Ekran görüntüsü için JARVIS'i yeniden başlat."
        : str(p.message)

    function str(v) { return typeof v === "string" ? v : "" }
    function err(key) { var e = p.errors; return e && typeof e === "object" ? str(e[key]) : "" }
    function submit() { if (can && visible && !done) face.pairSubmit() }
    // PK5QML1: hiding an item does not take its keyboard, so the form gives it up when it goes. Each item's own
    // focus is cleared, not the active one: an inactive window names none and gives it back later
    function letGo() {
        for (const item of col.children) {
            if (item.input)
                item.input.focus = false
            item.focus = false
        }
    }
    onDoneChanged: letGo()

    // MOTIONPAGE1: the form slides in when the screen appears; an edit, an error or a status moves nothing
    function appear() {
        arrive.settle()
        if (visible) arrive.play()
    }
    onVisibleChanged: { letGo(); appear() }
    Component.onCompleted: appear()
    Arrive { id: arrive; objectName: "pairArrive"; target: col; dy: screen.t.space_8 }

    component Field: Column {
        id: field
        property string key
        property string caption
        property string placeholder
        property bool mono: false
        property alias input: edit
        readonly property string given: screen.str(screen.p[key])
        readonly property string error: screen.err(key)
        // The model's value is what stays on screen: re-applied after every edit and every model change.
        function sync() { if (edit.text !== given) edit.text = given }
        function enter(event) { event.accepted = true; if (!event.isAutoRepeat) screen.submit() }
        onGivenChanged: sync()
        Component.onCompleted: sync()
        width: parent ? parent.width : 0
        visible: !screen.done
        Text {
            objectName: "pairCaption_" + field.key
            width: parent.width
            text: field.caption
            textFormat: Text.PlainText
            elide: Text.ElideRight
            color: screen.t.color_text3
            font.pixelSize: screen.t.type_label_size
            font.weight: screen.t.type_label_weight
            lineHeight: screen.t.type_label_line
            lineHeightMode: Text.FixedHeight
        }
        Item { width: 1; height: screen.t.space_6 }
        Rectangle {
            objectName: "pairBox_" + field.key
            width: parent.width
            height: screen.t.size_control_min
            color: screen.t.color_surface1
            radius: screen.t.radius_control
            readonly property color edge: field.error !== "" ? screen.t.color_danger_line
                                          : edit.activeFocus ? screen.t.color_accent_line : screen.t.color_line2
            border.width: 1
            border.color: edge
            TextInput {
                id: edit
                x: screen.t.space_14
                width: parent.width - 2 * x
                height: parent.height
                verticalAlignment: TextInput.AlignVCenter
                clip: true
                readOnly: screen.sending
                activeFocusOnTab: true
                selectByMouse: true
                color: screen.t.color_text1
                selectionColor: screen.t.color_line2
                selectedTextColor: screen.t.color_text1
                font.pixelSize: screen.t.type_turn_size
                font.family: field.mono ? screen.t.type_family_mono : screen.t.type_family_sans
                Accessible.role: Accessible.EditableText
                Accessible.name: field.caption
                onTextEdited: { face.pairEdit(field.key, text); field.sync() }
                Keys.onReturnPressed: (event) => field.enter(event)
                Keys.onEnterPressed: (event) => field.enter(event)
            }
            Text {
                visible: edit.length === 0 && field.placeholder !== ""
                x: edit.x
                width: edit.width
                height: parent.height
                verticalAlignment: Text.AlignVCenter
                elide: Text.ElideRight
                text: field.placeholder
                textFormat: Text.PlainText
                color: screen.t.color_text3
                font: edit.font
            }
        }
        Item { visible: field.error !== ""; width: 1; height: screen.t.space_4 }
        Text {
            objectName: "pairError_" + field.key
            visible: field.error !== ""
            width: parent.width
            text: field.error
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: screen.t.color_danger_text
            font.pixelSize: screen.t.type_meta_size
            lineHeight: screen.t.type_meta_line
            lineHeightMode: Text.FixedHeight
            Accessible.role: Accessible.StaticText
            Accessible.name: field.caption + ": " + field.error
        }
    }

    Column {
        id: col
        objectName: "pairColumn"
        anchors.horizontalCenter: parent.horizontalCenter
        y: Math.max(0, (parent.height - height) / 2)                  // centred; a huge message never pushes the top off
        width: screen.t.space_20 * 22                                   // 440 per ÖN specs-30b
        spacing: screen.t.space_16
        Text {
            objectName: "pairTitle"
            width: parent.width
            text: "Bu bilgisayarı eşleştir"
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: screen.t.color_text1
            font.pixelSize: screen.t.type_pane_title_size
            font.weight: screen.t.type_pane_title_weight
            lineHeight: screen.t.type_pane_title_line
            lineHeightMode: Text.FixedHeight
        }
        Text {
            objectName: "pairIntro"
            visible: !screen.done
            width: parent.width
            text: "Predator'da tepsi simgesine sağ tıkla, “Ayarlar”ı aç, “Kod göster”e bas ve çıkan 8 haneli kodu buraya yaz."
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: screen.t.color_text_soft
            font.pixelSize: screen.t.type_cell_size
            lineHeight: screen.t.type_cell_line
            lineHeightMode: Text.FixedHeight
        }
        Field { key: "address"; caption: "Predator adresi"; placeholder: "100.x.y.z"; input.objectName: "pairAddress" }
        Field { key: "port"; caption: "Port"; input.objectName: "pairPort" }
        Field { key: "code"; caption: "Kod"; placeholder: "1234 5678"; mono: true; input.objectName: "pairCode" }
        Field { key: "name"; caption: "Bu bilgisayarın adı"; placeholder: "Nitro"; input.objectName: "pairName" }
        Rectangle {
            objectName: "pairSubmit"
            visible: !screen.done
            width: parent.width
            height: screen.t.size_control_min
            radius: screen.t.radius_button
            color: screen.can ? screen.t.color_accent : screen.t.color_surface2
            border.width: activeFocus ? 1 : 0
            border.color: screen.t.color_accent_line
            activeFocusOnTab: true
            Accessible.role: Accessible.Button
            Accessible.name: "Eşleştir"
            Keys.onReturnPressed: screen.submit()
            Keys.onEnterPressed: screen.submit()
            Keys.onSpacePressed: screen.submit()
            Text {
                objectName: "pairSubmitLabel"
                anchors.centerIn: parent
                text: screen.sending ? "Eşleştiriliyor…" : "Eşleştir"
                textFormat: Text.PlainText
                color: screen.can ? screen.t.color_accent_ink : screen.t.color_disabled_glyph
                font.pixelSize: screen.t.type_control_size
                font.weight: screen.can ? Font.DemiBold : Font.Normal
            }
            MouseArea {
                objectName: "pairSubmitArea"
                anchors.fill: parent
                cursorShape: screen.can ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: screen.submit()
            }
        }
        Text {
            objectName: "pairStatus"
            visible: screen.message !== ""
            width: parent.width
            text: screen.message
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: screen.status === "failed" ? screen.t.color_danger_text
                   : screen.done ? screen.t.color_ok : screen.t.color_text_soft
            font.pixelSize: screen.t.type_cell_size
            lineHeight: screen.t.type_cell_line
            lineHeightMode: Text.FixedHeight
        }
    }
}
