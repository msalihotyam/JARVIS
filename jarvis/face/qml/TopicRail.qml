import QtQuick

// FACERAIL1: the Konular rail of canvas frame 4. It draws what face gives and only calls face's slots.
Rectangle {
    id: rail
    objectName: "topicRail"

    readonly property var tk: typeof face !== "undefined" && face ? face.tokens : ({})
    function t(name) { var v = tk ? tk[name] : undefined; return typeof v === "number" && isFinite(v) ? v : 0 }
    function c(name) { var v = tk ? tk[name] : undefined; return typeof v === "string" && v !== "" ? v : "transparent" }
    function str(v) { return typeof v === "string" ? v : "" }
    function upper(s) { return s.replace(/i/g, "İ").toUpperCase() }

    // -- counts --
    readonly property int maxTopics: 30
    readonly property int maxTitleChars: 240   // ASTRAFIX4: two title lines never show more; a longer one loops the title width
    // -- end --

    readonly property bool hasFace: typeof face !== "undefined" && face !== null
    readonly property var topics: hasFace && face.topics && typeof face.topics === "object" ? face.topics : ({})
    readonly property bool recapOn: hasFace && face.recapAvailable === true
    readonly property bool switchOn: hasFace && face.topicSwitchAvailable === true
    readonly property string ringState: hasFace && typeof face.ring === "string" && face.ring !== "" ? face.ring : "idle"
    readonly property string groupLabel: str(topics.groupLabel)
    readonly property var rows: {
        var src = topics.items
        var n = src && typeof src === "object" && typeof src.length === "number" ? Math.min(src.length, maxTopics) : 0
        var out = []
        for (var i = 0; i < n; i++) {
            var it = src[i] && typeof src[i] === "object" ? src[i] : ({})
            out.push({ topicId: str(it.topicId), title: str(it.title), ageLabel: str(it.ageLabel),
                       summary: str(it.summary), current: it.current === true, needsYou: it.needsYou === true })
        }
        return out
    }

    // More than one current item is drawn as given and reported once per change; the rail never fixes it.
    signal currentConflict(int count)
    property int reportedConflict: 0
    function checkCurrent() {
        var n = 0
        for (var i = 0; i < rows.length; i++) if (rows[i].current) n++
        if (n > 1 && n !== reportedConflict) currentConflict(n)
        reportedConflict = n > 1 ? n : 0
    }
    onRowsChanged: checkCurrent()
    Component.onCompleted: checkCurrent()

    function open(topicId) { if (hasFace && typeof face.topicOpen === "function") face.topicOpen(topicId) }
    function recapNow() { if (hasFace && typeof face.recap === "function") face.recap() }

    property int headerHeight: t("size_pane_header")
    width: t("size_rail")
    height: parent ? parent.height : 0
    color: c("color_surface3")

    Rectangle {
        objectName: "rightLine"
        anchors { top: parent.top; bottom: parent.bottom; right: parent.right }
        width: 1
        color: rail.c("color_line1")
    }

    Item {
        id: pad
        objectName: "railContent"
        anchors { fill: parent; leftMargin: rail.t("space_12"); rightMargin: rail.t("space_12"); bottomMargin: rail.t("space_16") }

        Item {
            id: header
            objectName: "railHeader"
            anchors { top: parent.top; left: parent.left; right: parent.right }
            height: rail.headerHeight

            Row {
                anchors { left: parent.left; leftMargin: rail.t("space_8"); verticalCenter: parent.verticalCenter }
                spacing: rail.t("space_10")
                StatusRing {
                    objectName: "railMark"
                    size: rail.t("size_mark")
                    width: rail.t("size_mark")
                    height: rail.t("size_mark")
                    mood: rail.ringState
                    enabled: false
                }
                Text {
                    objectName: "railTitle"
                    anchors.verticalCenter: parent.verticalCenter
                    width: Math.max(0, header.width - rail.t("space_8") * 2 - rail.t("size_mark") - rail.t("space_10"))
                    text: "Konular"
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: rail.c("color_text1")
                    font.pixelSize: rail.t("type_rail_title_size")
                    font.weight: rail.t("type_rail_title_selected_weight")
                }
            }
        }

        Loader {
            id: recapSlot
            anchors { top: header.bottom; left: parent.left; right: parent.right }
            height: active ? rail.t("size_control_min") : 0
            active: rail.recapOn
            sourceComponent: Rectangle {
                objectName: "recapButton"
                radius: rail.t("space_10")
                border.width: 1
                border.color: rail.c("color_line2")
                color: recapHit.containsMouse ? rail.c("color_surface2") : "transparent"
                Accessible.role: Accessible.Button
                Accessible.name: "Neredeydik?"
                Accessible.onPressAction: rail.recapNow()
                Text {
                    anchors.centerIn: parent
                    text: "Neredeydik?"
                    textFormat: Text.PlainText
                    color: rail.c("color_text1")
                    font.pixelSize: rail.t("type_control_size")
                    font.weight: Font.Medium
                    lineHeight: rail.t("type_control_line")
                    lineHeightMode: Text.FixedHeight
                }
                MouseArea {
                    id: recapHit
                    objectName: "recapHit"
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: rail.recapNow()
                }
            }
        }

        Item {
            id: group
            objectName: "groupBox"
            anchors { top: recapSlot.bottom; left: parent.left; right: parent.right }
            visible: rail.groupLabel !== ""
            height: visible ? rail.t("space_20") + groupText.height + rail.t("space_6") : 0
            Text {
                id: groupText
                objectName: "groupLabel"
                anchors { left: parent.left; right: parent.right; leftMargin: rail.t("space_12"); rightMargin: rail.t("space_12") }
                y: rail.t("space_20")
                text: rail.upper(rail.groupLabel)
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: rail.c("color_text3")
                font.pixelSize: rail.t("type_label_size")
                font.weight: rail.t("type_label_weight")
                font.letterSpacing: rail.t("type_label_size") * rail.t("type_label_spacing_em")
                lineHeight: rail.t("type_label_line")
                lineHeightMode: Text.FixedHeight
            }
        }

        Item {
            objectName: "railScroll"
            property string accessibleName: qsTr("Dikey kaydırma çubuğu")
            anchors { top: list.top; bottom: list.bottom; right: list.right }
            width: rail.t("size_control_min")
            z: 1
            visible: list.visibleArea.heightRatio < 1
            Accessible.role: Accessible.ScrollBar
            Accessible.name: accessibleName

            Rectangle {
                objectName: "railScrollThumb"
                x: parent.width - width - rail.t("space_4")
                y: list.visibleArea.yPosition * parent.height
                width: rail.t("space_6")
                height: list.visibleArea.heightRatio * parent.height
                radius: width / 2
                color: rail.c("color_line2")
            }
        }

        ListView {
            id: list
            objectName: "topicList"
            anchors { top: group.bottom; bottom: footer.top; left: parent.left; right: parent.right }
            clip: true
            flickableDirection: Flickable.VerticalFlick
            boundsBehavior: Flickable.StopAtBounds
            model: rail.rows
            Accessible.role: Accessible.List
            Accessible.name: "Konular"

            delegate: Rectangle {
                id: row
                required property var modelData
                required property int index
                objectName: "topic_" + index
                width: list.width
                height: Math.max(rail.t("size_control_min"), body.height + rail.t("space_10") * 2)
                radius: rail.t("space_10")
                color: modelData.current ? (rail.tk.color_selected || rail.c("color_surface2"))
                    : hit.item && hit.item.pressed ? (rail.tk.color_pressed || rail.c("color_surface2"))
                    : hit.item && hit.item.containsMouse ? (rail.tk.color_hover || rail.c("color_surface2")) : "transparent"
                Accessible.role: rail.switchOn ? Accessible.Button : Accessible.ListItem
                Accessible.name: modelData.title + ", " + (modelData.needsYou ? "senden bekliyor" : modelData.ageLabel) + ". " + modelData.summary
                Accessible.selectable: true
                Accessible.selected: modelData.current
                Accessible.onPressAction: if (rail.switchOn) rail.open(modelData.topicId)

                Column {
                    id: body
                    x: rail.t("space_12")
                    y: rail.t("space_10")
                    width: Math.max(0, row.width - rail.t("space_12") * 2)
                    spacing: 2

                    Row {
                        width: parent.width
                        spacing: rail.t("space_8")
                        Text {
                            id: title
                            objectName: "topicTitle"
                            width: Math.min(implicitWidth, Math.max(0, body.width - (row.modelData.needsYou
                                   ? badge.width + needText.width + rail.t("space_8") * 2 : age.width + rail.t("space_8"))))
                            text: row.modelData.title.slice(0, rail.maxTitleChars)
                            textFormat: Text.PlainText
                            wrapMode: Text.Wrap
                            elide: Text.ElideRight
                            maximumLineCount: 2
                            color: rail.c("color_text1")
                            font.pixelSize: rail.t("type_rail_title_size")
                            font.weight: row.modelData.current ? rail.t("type_rail_title_selected_weight") : rail.t("type_rail_title_weight")
                        }
                        Text {
                            id: age
                            objectName: "topicAge"
                            visible: !row.modelData.needsYou
                            width: Math.min(implicitWidth, body.width / 2)
                            y: (title.height - height) / 2
                            text: row.modelData.ageLabel
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            maximumLineCount: 1
                            color: rail.c("color_text3")
                            font.pixelSize: rail.t("type_pane_small_size")
                            font.weight: rail.t("type_pane_small_weight")
                        }
                        Rectangle {
                            id: badge
                            objectName: "needsBadge"
                            visible: row.modelData.needsYou
                            width: rail.t("size_badge")
                            height: rail.t("size_badge")
                            y: (title.height - height) / 2
                            radius: 2
                            color: rail.c("color_needs_you")
                        }
                        Text {
                            id: needText
                            objectName: "needsText"
                            visible: row.modelData.needsYou
                            y: (title.height - height) / 2
                            text: "senden bekliyor"
                            textFormat: Text.PlainText
                            color: rail.c("color_needs_you")
                            font.pixelSize: rail.t("type_pane_small_size")
                            font.weight: rail.t("type_pane_small_weight")
                        }
                    }
                    Text {
                        objectName: "topicSummary"
                        width: parent.width
                        text: row.modelData.summary
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        maximumLineCount: 2
                        elide: Text.ElideRight
                        color: rail.c("color_text2")
                        font.pixelSize: rail.t("type_meta_size")
                    }
                }

                Loader {
                    id: hit
                    anchors.fill: parent
                    active: rail.switchOn
                    sourceComponent: MouseArea {
                        objectName: "topicHit"
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: rail.open(row.modelData.topicId)
                    }
                }
            }
        }

        Text {
            id: footer
            objectName: "railFooter"
            anchors { bottom: parent.bottom; left: parent.left; right: parent.right; leftMargin: rail.t("space_12"); rightMargin: rail.t("space_12") }
            text: "Konu kendiliğinden açılır. Proje, “projeye başlıyoruz” deyince."
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            color: rail.c("color_text3")
            font.pixelSize: rail.t("type_pane_small_size")
            font.weight: rail.t("type_pane_small_weight")
        }
    }
}
