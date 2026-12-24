import QtQuick
import QtQuick.Shapes

// FACENOTICE1: the one-line notices of canvas frame 2 (QML CONTRACT 16) - the connection note (info), a failed
// answer with "Yeniden dene" (error) and the hidden phone copy (secret). It only draws `notice` and calls
// face.noticeAction(actionId); a missing key reads as empty and an unknown kind draws as info.
Rectangle {
    id: bar
    objectName: "noticeBar"
    property var notice
    property string entryId: ""                 // the turn that shows it, "" outside a turn; never drawn
    readonly property var t: face.tokens
    readonly property var n: notice && typeof notice === "object" ? notice : ({})
    readonly property string kind: n.kind === "error" || n.kind === "secret" ? n.kind : "info"
    readonly property bool isError: kind === "error"
    readonly property string strong: str(n.strong)
    readonly property string body: str(n.text)
    readonly property string mono: kind === "secret" ? str(n.mono) : ""
    readonly property string tail: kind === "secret" ? str(n.tail) : ""
    readonly property string actionLabel: isError ? str(n.actionLabel) : ""     // info and secret never get a button
    readonly property real padTop: isError ? t.space_6 : t.space_10
    readonly property real padRight: isError ? t.space_6 : t.space_14
    readonly property real padLeft: t.space_14
    readonly property real minHeight: t.size_control_min + (isError ? t.space_12 : t.space_4)

    function str(v) { return typeof v === "string" ? v : "" }
    function act() { face.noticeAction(str(n.actionId)) }

    implicitHeight: Math.max(minHeight, content.height + 2 * padTop)
    color: isError ? t.color_danger_surface : t.color_surface1
    radius: t.radius_button
    border.width: 1
    border.color: isError ? t.color_danger_line : t.color_line2
    Accessible.role: isError ? Accessible.AlertMessage : Accessible.StaticText
    Accessible.name: [strong, body, mono, tail].filter(function (s) { return s !== "" }).join(" ")

    // MOTIONCARD1: a notice has no id, so its words are the key, after the id of its turn: the same words in another
    // turn are another arrival. `mono` can be a secret: it is never kept.
    // Read from the record alone: a key put together from the properties above is half old when a notice is replaced.
    function arrivalKey(m) {
        var words = [str(m.strong), str(m.text), m.kind === "secret" ? str(m.tail) : "", str(m.actionId)].join("|")
        return words !== "|||" ? "notice:" + (entryId !== "" ? JSON.stringify(entryId) : "") + str(m.kind) + "|" + words : ""
    }
    Arrive {
        objectName: "noticeArrive"
        target: bar
        fromOpacity: 2 / (2 + 1)                       // R7: 0.6 or more, it can be pressed and read at once
        dy: bar.t.space_8
        once: bar.arrivalKey(bar.n)
    }

    Row {
        id: content
        objectName: "noticeRow"
        x: bar.padLeft
        y: (bar.height - height) / 2
        width: Math.max(0, bar.width - bar.padLeft - bar.padRight)
        spacing: bar.t.space_10

        Item {
            id: lead
            objectName: "noticeLead"
            anchors.verticalCenter: parent.verticalCenter
            width: bar.kind === "info" ? bar.t.space_8 : bar.t.size_glyph
            height: width
            Shape {
                objectName: "noticeMark"
                visible: bar.kind === "info"
                anchors.fill: parent
                ShapePath {
                    id: ring
                    objectName: "noticeMarkPath"
                    strokeColor: bar.t.color_text3
                    strokeWidth: 1.5
                    fillColor: bar.color                     // no fill: the bar's own colour
                    startX: lead.width / 2
                    startY: ring.strokeWidth / 2
                    PathArc {                                // two half arcs make the 8 px ring
                        x: lead.width / 2
                        y: lead.height - ring.strokeWidth / 2
                        radiusX: (lead.width - ring.strokeWidth) / 2
                        radiusY: radiusX
                    }
                    PathArc {
                        x: lead.width / 2
                        y: ring.strokeWidth / 2
                        radiusX: (lead.width - ring.strokeWidth) / 2
                        radiusY: radiusX
                    }
                }
            }
            Shape {
                objectName: "noticeGlyph"
                visible: bar.kind !== "info"
                anchors.fill: parent
                ShapePath {
                    objectName: "noticeGlyphPath"
                    strokeColor: bar.isError ? bar.t.color_error : bar.t.color_text2
                    strokeWidth: 1.5
                    fillColor: bar.color
                    capStyle: ShapePath.RoundCap
                    joinStyle: ShapePath.RoundJoin
                    PathSvg { path: bar.isError ? "M9 2.5l7 12.5H2z" : "M2 9s2.6-4.5 7-4.5S16 9 16 9s-2.6 4.5-7 4.5S2 9 2 9z" }
                    PathSvg { path: bar.isError ? "M9 7.5v3.5M9 13.2v.1" : "M3 15L15 3" }
                }
            }
        }

        Flow {
            id: words
            objectName: "noticeWords"
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(0, content.width - lead.width - content.spacing
                            - (action.visible ? action.width + content.spacing : 0))
            spacing: bar.t.space_4
            Text {
                objectName: "noticeStrong"
                visible: bar.strong !== ""
                width: Math.min(implicitWidth, words.width)
                text: bar.strong
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: bar.isError ? bar.t.color_danger_strong : bar.t.color_text1
                font.pixelSize: bar.t.type_table_size
                font.weight: Font.DemiBold
                lineHeight: bar.t.type_table_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "noticeText"
                visible: bar.body !== ""
                width: Math.min(implicitWidth, words.width)
                text: bar.body
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: bar.isError ? bar.t.color_danger_text : bar.t.color_text_soft
                font.pixelSize: bar.t.type_table_size
                font.weight: bar.t.type_table_weight
                lineHeight: bar.t.type_table_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "noticeMono"
                visible: bar.mono !== ""
                width: Math.min(implicitWidth, words.width)
                text: bar.mono
                textFormat: Text.PlainText
                wrapMode: Text.WrapAnywhere
                color: bar.t.color_text1
                font.family: bar.t.type_family_mono
                font.pixelSize: bar.t.type_mono_size
                font.weight: bar.t.type_mono_weight
                lineHeight: bar.t.type_mono_line
                lineHeightMode: Text.FixedHeight
            }
            Text {
                objectName: "noticeTail"
                visible: bar.tail !== ""
                width: Math.min(implicitWidth, words.width)
                text: bar.tail
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: bar.t.color_text_soft
                font.pixelSize: bar.t.type_table_size
                font.weight: bar.t.type_table_weight
                lineHeight: bar.t.type_table_line
                lineHeightMode: Text.FixedHeight
            }
        }

        Loader {
            id: action
            anchors.verticalCenter: parent.verticalCenter
            active: bar.actionLabel !== ""                  // no label, no button object at all
            visible: active
            sourceComponent: Rectangle {
                objectName: "noticeAction"
                width: Math.max(bar.t.size_control_min,
                                Math.min(label.implicitWidth + 2 * bar.t.space_14, content.width / 2))
                height: bar.t.size_control_min
                radius: bar.t.radius_button
                color: area.containsMouse ? bar.t.color_surface2 : "transparent"   // canvas .gb: ghost, hover surface2
                border.width: 1
                border.color: bar.t.color_danger_line
                activeFocusOnTab: true
                Accessible.role: Accessible.Button
                Accessible.name: bar.actionLabel
                Keys.onReturnPressed: bar.act()
                Keys.onEnterPressed: bar.act()
                Keys.onSpacePressed: bar.act()
                Text {
                    id: label
                    objectName: "noticeActionLabel"
                    anchors.centerIn: parent
                    width: Math.min(implicitWidth, parent.width - 2 * bar.t.space_14)
                    text: bar.actionLabel
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: bar.t.color_danger_strong
                    font.pixelSize: bar.t.type_control_size
                    font.weight: Font.Medium
                    lineHeight: bar.t.type_control_line
                    lineHeightMode: Text.FixedHeight
                }
                MouseArea {
                    id: area
                    objectName: "noticeActionArea"
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: bar.act()
                }
            }
        }
    }
}
