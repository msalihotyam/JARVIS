import QtQuick

// SETTINGS1: the settings page, in the place of the talk (the tray's "Ayarlar" opens it). One entry in `sections` is one
// setting. The window only hides the reader meanwhile; closing the page also takes the pairing code away.
Item {
    id: page
    objectName: "settingsPage"

    readonly property var t: face.tokens
    readonly property var s: face.settings
    readonly property string where: page.s.where
    property bool escTaken: false       // the bar below has its own Esc just now
    signal closeAsked()

    readonly property var sections: [
        { title: "İkinci bilgisayar", body: secondPc }
    ]

    onVisibleChanged: { arrive.settle(); if (visible) arrive.play() }

    Shortcut {
        sequence: "Esc"
        autoRepeat: false               // one hold closes one layer: the bar's, then a new press this page
        enabled: page.visible && !page.escTaken
        onActivated: page.closeAsked()
    }

    Arrive {
        id: arrive
        objectName: "settingsArrive"
        target: col
        dy: page.t.space_8
    }

    Flickable {
        objectName: "settingsFlick"
        anchors.fill: parent
        contentHeight: col.height + 2 * page.t.space_24
        boundsBehavior: Flickable.StopAtBounds
        clip: true

        Column {
            id: col
            x: page.t.space_24
            y: page.t.space_24
            width: parent.width - 2 * page.t.space_24
            spacing: page.t.space_24

            Item {
                width: parent.width
                height: page.t.size_control_min

                Text {
                    objectName: "settingsTitle"
                    anchors.verticalCenter: parent.verticalCenter
                    text: "Ayarlar"
                    textFormat: Text.PlainText
                    color: page.t.color_text1
                    font.pixelSize: page.t.type_pane_title_size
                    font.weight: page.t.type_pane_title_weight
                    Accessible.role: Accessible.Heading
                    Accessible.name: text
                }
                Action {
                    objectName: "settingsClose"
                    anchors.right: parent.right
                    label: "Kapat"
                    onAsked: page.closeAsked()
                }
            }

            Repeater {
                model: page.sections

                Column {
                    id: section
                    required property var modelData
                    objectName: "settingsSection"
                    width: col.width
                    spacing: page.t.space_10

                    Text {
                        objectName: "settingsSectionTitle"
                        width: parent.width
                        text: section.modelData.title
                        textFormat: Text.PlainText
                        color: page.t.color_text1
                        font.pixelSize: page.t.type_control_size
                        font.weight: page.t.type_pane_title_weight
                    }
                    Loader {
                        width: parent.width
                        sourceComponent: section.modelData.body
                    }
                }
            }
        }
    }

    Component {
        id: secondPc

        Column {
            id: second
            readonly property bool open: page.where === "here" && page.s.door === "open"
            spacing: page.t.space_10

            Text {
                objectName: "settingsSentence"
                width: parent.width
                text: page.where === "remote" ? "Eşleştirme kodunu, JARVIS'in çalıştığı bilgisayardaki Ayarlar gösterir."
                                                + (page.s.noShots === true ? " Ekran görüntüsü için JARVIS'i yeniden başlat." : "")
                    : page.where === "off" ? "JARVIS servisi çalışmıyor. Eşleştirmek için önce servisi başlat."
                    : page.where !== "here" ? "Bu pencereden bilgisayar eşleştirilemez."
                    : second.open ? "Diğer bilgisayarda JARVIS'i aç, çıkan ekrana bu adresi ve “Kod göster”deki kodu yaz."
                    : page.s.door === "none" ? "Bu bilgisayarın ağ kapısı kapalı; diğer bilgisayar şu an bağlanamaz."
                    : "Bu bilgisayarın ağ adresi okunamadı; diğer bilgisayara hangi adresin yazılacağı bilinmiyor."
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: page.t.color_text2
                font.pixelSize: page.t.type_control_size
                lineHeight: page.t.type_control_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "settingsAddress"
                visible: second.open
                width: parent.width
                text: "Adres: " + page.s.address + (page.s.port !== "" ? "   Port: " + page.s.port : "")
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: page.t.color_text1
                font.family: page.t.type_family_mono
                font.pixelSize: page.t.type_control_size
            }
            Action {
                id: codeButton
                objectName: "settingsShowCode"
                visible: page.s.canShowCode === true && face.pairCode.visible !== true
                label: "Kod göster"
                onAsked: face.pairCodeRequest()
            }
            PairCodeCard {
                id: codeCard
                property bool byHim: false      // PK5QML1: his Kapat, not a code that ran out
                function closeCard() { byHim = true; face.pairCodeHide() }
                function letGo() {              // a used-up card keeps no focus for the moment the window comes back
                    for (const item of children)
                        item.focus = false
                }
                onShownChanged: if (shown) { byHim = false; codeButton.handed = false }
            }
        }
    }

    component Action: Rectangle {
        id: action
        property string label: ""
        signal asked()
        property bool handed: false   // it had the keyboard when it hid
        // one rule for click, key and screen reader: a closed page, a hidden or disabled action and a held key do nothing
        function ask(event) { if (page.visible && visible && enabled && !(event && event.isAutoRepeat)) asked() }
        function handFocus() {   // the keyboard goes on to the shown code and comes back; it is never taken from another item
            if (typeof codeCard === "undefined" || !codeCard)   // the call came late: the window is already gone
                return
            const at = action.Window.activeFocusItem
            const free = !at || at === action.Window.contentItem || !at.visible || codeCard.held && !codeCard.shown
            if (!page.visible) {
                handed = false
            } else if (visible) {
                if (codeCard.held && !codeCard.byHim)   // it ran out under his hand: Return must not ask a new one
                    page.forceActiveFocus(Qt.OtherFocusReason)
                else if (codeCard.held || handed && page.focus)   // his Kapat, or the link came back
                    forceActiveFocus(Qt.TabFocusReason)
                codeCard.letGo()
                handed = false
            } else if (activeFocus || focus && second.parent.focus && free) {   // the Loader is its focus scope: false once he went on to write
                handed = !codeCard.shown
                if (codeCard.shown)
                    codeCard.takeFocus()
                else
                    page.forceActiveFocus(Qt.OtherFocusReason)
            }
        }
        onVisibleChanged: Qt.callLater(handFocus)   // the card is made by the same change
        width: Math.max(page.t.size_control_min, actionLabel.implicitWidth + 2 * page.t.space_14)
        height: page.t.size_control_min
        radius: page.t.radius_button
        color: actionArea.containsMouse ? page.t.color_surface2 : "transparent"
        border.width: 1
        border.color: action.activeFocus ? page.t.color_accent_line : page.t.color_line2
        activeFocusOnTab: true
        Accessible.role: Accessible.Button
        Accessible.name: action.label
        Accessible.onPressAction: action.ask()
        Keys.onReturnPressed: (event) => action.ask(event)
        Keys.onEnterPressed: (event) => action.ask(event)
        Keys.onSpacePressed: (event) => action.ask(event)

        Text {
            id: actionLabel
            anchors.centerIn: parent
            text: action.label
            textFormat: Text.PlainText
            color: page.t.color_text1
            font.pixelSize: page.t.type_control_size
        }
        MouseArea {
            id: actionArea
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: action.ask()
        }
    }
}
