import QtQuick

// FACEPANE1B: the right pane's frame. It only shows face.pane / face.board; a tab click asks face.paneTab.
Rectangle {
    id: pane
    objectName: "rightPane"                                         // FACECILA11B: tests read motionMs here

    readonly property var t: face.tokens
    readonly property var board: face.board || ({})
    readonly property string tab: face.pane && face.pane.tab !== undefined ? String(face.pane.tab) : ""
    // FACECILA11: a tab change fades with motion_medium on the token curve; reduced motion makes it 0
    readonly property int motionMs: t.motion_medium
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    readonly property bool known: isKnown(tab)
    readonly property string active: known ? tab : "kalanlar"
    readonly property string updatedLabel: board.updatedLabel !== undefined && board.updatedLabel !== null
                                           ? String(board.updatedLabel) : ""
    property Component kalanlarItem: null
    property Component konveyorItem: null

    signal unknownTab(string value)

    // Read `tab` itself here: the `known` binding may not have caught up when this handler runs.
    function isKnown(value) { return value === "kalanlar" || value === "konveyor" }
    onTabChanged: if (!isKnown(tab)) unknownTab(tab)
    Component.onCompleted: {
        if (!isKnown(tab)) unknownTab(tab)
        loaded = true
    }

    // MOTIONPAGE1: a new page slides in from the right and fades; one that can hold a stop button (holdsStop)
    // stays in place and is seen at once, so the button is hit where it rests from the first frame. Only a
    // change of the page plays it, never a new board; a second change starts the new page's own arrival.
    readonly property real stopOpacity: 0.6                         // the least a stop button may start at
    property bool loaded: false                                     // the first page is there, it does not arrive
    onActiveChanged: {
        if (!loaded) return
        arrive.settle()
        const next = active === "konveyor" ? konveyorBody : kalanlarBody
        arrive.dx = next.holdsStop ? 0 : t.space_8
        arrive.fromOpacity = next.holdsStop ? stopOpacity : 0
        arrive.play()
    }
    Arrive { id: arrive; objectName: "paneArrive"; target: page }

    property int headerHeight: t.size_pane_header
    readonly property bool compact: width < t.size_pane
    width: t.size_pane
    height: parent ? parent.height : 0
    color: t.color_surface3
    border.width: 1
    border.color: t.color_line1
    clip: true

    Item {
        id: header
        objectName: "paneHeader"
        x: 1
        y: pane.compact ? 0 : 1
        width: parent.width - 2
        height: pane.headerHeight

        Row {
            id: tabs
            objectName: "paneTabs"
            anchors.left: parent.left
            anchors.leftMargin: pane.compact ? t.space_8 : t.space_16
            anchors.verticalCenter: parent.verticalCenter
            spacing: t.space_4                              // Tam: tab gap 4 (F38)
            Accessible.role: Accessible.PageTabList
            Accessible.name: "Sağ bölme sekmeleri"

            Repeater {
                model: [{ key: "kalanlar", label: "Kalanlar", name: "paneTabKalanlar" },
                        { key: "konveyor", label: "Konveyör", name: "paneTabKonveyor" }]

                Item {
                    id: tabItem
                    required property var modelData
                    readonly property bool on: pane.active === modelData.key
                    objectName: modelData.name
                    width: Math.max(t.size_control_min, label.implicitWidth + 2 * (pane.compact ? t.space_4 : t.space_14))
                    height: t.size_control_min
                    activeFocusOnTab: true
                    Accessible.role: Accessible.PageTab
                    Accessible.name: modelData.label
                    Accessible.selectable: true
                    Accessible.selected: on
                    Accessible.checkable: true
                    Accessible.checked: on
                    Accessible.focusable: true
                    Accessible.onPressAction: face.paneTab(modelData.key)
                    Keys.onSpacePressed: face.paneTab(modelData.key)
                    Keys.onReturnPressed: face.paneTab(modelData.key)

                    Rectangle {
                        objectName: tabItem.modelData.name + "Fill"
                        anchors.verticalCenter: parent.verticalCenter
                        width: parent.width
                        height: t.size_tab
                        radius: t.space_10   // radius 10 per locked design
                        color: !pane.compact ? t.color_surface2 : hit.pressed ? t.color_pressed : t.color_hover
                        visible: (!pane.compact && tabItem.on) || (tabItem.enabled && hit.containsMouse)
                    }
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: -t.space_2
                        visible: tabItem.activeFocus
                        color: "transparent"
                        radius: t.radius_10
                        border.width: t.space_2
                        border.color: t.color_focus
                    }
                    Rectangle {
                        objectName: tabItem.modelData.name + "Underline"
                        anchors.bottom: parent.bottom
                        width: parent.width
                        height: t.space_2
                        visible: tabItem.on
                        color: t.color_accent
                    }
                    Text {
                        id: label
                        objectName: tabItem.modelData.name + "Label"
                        anchors.centerIn: parent
                        text: tabItem.modelData.label
                        textFormat: Text.PlainText
                        font.pixelSize: t.type_button_size
                        font.weight: tabItem.on ? Font.DemiBold : Font.Medium   // Tam: unselected 500
                        color: !tabItem.enabled ? t.color_disabled
                             : !pane.compact ? (tabItem.on ? t.color_text1 : t.color_text2)
                             : hit.containsMouse ? t.color_ink : tabItem.on ? t.color_accent : t.color_muted
                        Behavior on color { ColorAnimation { objectName: "paneTabLabelMotion"; duration: pane.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: pane.motionCurve } }
                    }
                    MouseArea {
                        id: hit
                        anchors.fill: parent
                        hoverEnabled: true
                        onClicked: face.paneTab(tabItem.modelData.key)
                    }
                }
            }
        }

        Item {
            id: side
            anchors.left: tabs.right
            anchors.leftMargin: pane.compact ? t.space_8 : t.space_12
            anchors.right: parent.right
            anchors.rightMargin: pane.compact ? t.space_8 : t.space_12
            anchors.top: parent.top
            anchors.bottom: parent.bottom

            Text {
                id: status
                objectName: "paneStatusLabel"
                // A blank label hides the dot too: the dot is never the only cue (implicitWidth catches zero-width text).
                visible: pane.active === "konveyor" && pane.updatedLabel.trim() !== "" && implicitWidth > 0
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                width: Math.min(implicitWidth, Math.max(0, parent.width - dot.width - t.space_8))
                text: pane.updatedLabel
                textFormat: Text.PlainText
                wrapMode: Text.NoWrap
                maximumLineCount: 1
                elide: Text.ElideRight
                font.pixelSize: t.type_meta_size
                color: t.color_text2
            }
            Rectangle {
                id: dot
                objectName: "paneStatusDot"
                visible: status.visible
                anchors.right: status.left
                anchors.rightMargin: t.space_8
                anchors.verticalCenter: parent.verticalCenter
                width: t.size_badge
                height: t.size_badge
                radius: width / 2
                color: pane.board.state === "ok" ? t.color_ok
                     : pane.board.state === "stale" ? t.color_needs_you : t.color_disabled_glyph
            }
            Text {
                objectName: "paneHint"
                visible: pane.active === "kalanlar"
                anchors.fill: parent
                verticalAlignment: Text.AlignVCenter
                horizontalAlignment: Text.AlignRight
                text: "JARVIS bir tablo, dosya ya da kod açınca burada yeni sekme olur"
                textFormat: Text.PlainText
                wrapMode: Text.WordWrap                     // F40: two lines of 13/20 instead of an ellipsis
                maximumLineCount: 2
                elide: Text.ElideRight
                lineHeight: t.type_meta_line
                lineHeightMode: Text.FixedHeight
                font.pixelSize: t.type_meta_size
                color: t.color_text3
            }
        }

        Rectangle {
            objectName: "paneHeaderRule"
            anchors.bottom: parent.bottom
            width: parent.width
            height: 1
            color: t.color_line1
        }
    }

    Item {
        id: body
        objectName: "paneBody"
        x: 1
        anchors.top: header.bottom
        anchors.bottom: footer.visible ? footer.top : parent.bottom
        anchors.bottomMargin: footer.visible ? 0 : 1
        width: parent.width - 2
        clip: true

        // MOTIONPAGE1: the page moves inside the clip; the frame, the tabs and the edge stay
        Item {
            id: page
            objectName: "panePage"
            anchors.fill: parent

            Loader {
                id: kalanlarBody
                objectName: "paneBodyKalanlar"
                readonly property bool holdsStop: true              // Durdur of a job
                anchors.fill: parent
                active: pane.active === "kalanlar" && pane.kalanlarItem !== null
                visible: active
                sourceComponent: pane.kalanlarItem
            }
            Loader {
                id: konveyorBody
                objectName: "paneBodyKonveyor"
                readonly property bool holdsStop: false
                anchors.fill: parent
                active: pane.active === "konveyor" && pane.konveyorItem !== null
                visible: active
                sourceComponent: pane.konveyorItem
            }
        }
    }

    Column {
        id: footer
        objectName: "paneFooter"
        visible: pane.active === "konveyor"
        x: 1
        anchors.bottom: parent.bottom
        anchors.bottomMargin: 1
        width: parent.width - 2

        Rectangle {
            objectName: "paneFooterRule"
            width: parent.width
            height: 1
            color: t.color_line1
        }
        Text {
            objectName: "paneFooterText"
            width: parent.width
            topPadding: t.space_14
            leftPadding: t.space_24
            rightPadding: t.space_24
            bottomPadding: t.space_16 + 2
            text: "Yalnız gösterir; konveyör beş dakikada bir günceller, kota harcamaz. Yeniden başlatma ve acil durdurma telefondaki menüde."
            textFormat: Text.PlainText
            wrapMode: Text.WordWrap
            font.pixelSize: t.type_meta_size
            color: t.color_text3
        }
    }
}
