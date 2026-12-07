import QtQuick
import QtQuick.Controls as T

// FACEBOARDTAB1: canvas frame 6, the Konveyör tab. A read-only summary drawn from face.board; only the conveyor controls are clickable.
// Spec colour names map to main's names: tile=surface1, muted=text3, faint=disabled_glyph,
// chip_now_fill=accent_surface, chip_now_line=accent_line.
Flickable {
    id: tab
    objectName: "boardTab"
    readonly property var tk: face.tokens
    readonly property int idWidth: tk.size_col_status
    readonly property real staleOpacity: (1 + 2) / (1 + 2 + 2)   // design: stale content is drawn at 60%
    readonly property int full: tk.space_10 * tk.space_10        // the percentage scale (100); bare numbers stop at 2

    readonly property var board: (face.board && typeof face.board === "object") ? face.board : ({})

    readonly property var ctl: (face && face.conveyor && typeof face.conveyor === "object") ? face.conveyor : ({})

    component Ctl: T.AbstractButton {
        id: ctlButton
        property var tk: null
        implicitWidth: ctlLabel.implicitWidth + (ctlButton.tk ? ctlButton.tk.space_8 : 0) * 2
        implicitHeight: ctlLabel.implicitHeight + (ctlButton.tk ? ctlButton.tk.space_8 : 0)
        Accessible.role: Accessible.Button
        Accessible.name: text
        contentItem: Line { id: ctlLabel; role: "meta"; text: ctlButton.text }
    }
    readonly property string state_: board.state === "ok" || board.state === "stale" ? board.state : "unknown"
    // entries with nothing to draw are dropped here, so no blank row, stray arrow or bare heading appears
    readonly property var lanes: tab.list(board.lanes).filter(function (e) {
        return ["id", "title", "model", "doing", "age"].some(function (k) { return tab.has(tab.field(e, k)) }) })
    readonly property var queue: tab.list(board.queue).filter(function (e) {
        return ["title", "state", "wait"].some(function (k) { return tab.has(tab.field(e, k)) }) })
    readonly property var plan: tab.list(board.plan).filter(function (e) { return tab.has(tab.field(e, "label")) })
    readonly property real usage: tab.pct(board.usagePct)
    readonly property real planAt: tab.pct(board.planPct)
    readonly property real limitAt: tab.pct(board.limitPct)

    function str(v) { return typeof v === "string" ? v : "" }
    function has(v) { return typeof v === "string" && v.trim() !== "" }
    // contract 12 sends counts as text; a finite number is accepted too
    function count(v) { return typeof v === "number" && isFinite(v) ? String(v) : tab.has(v) ? v : "" }
    function pct(v) { return typeof v === "number" && isFinite(v) && v >= 0 && v <= full ? v : -1 }
    function field(o, k) { return o && typeof o === "object" ? o[k] : undefined }
    // a Python list arrives as a sequence, not a JS Array; the producer caps lanes at 8 and plan at 6
    function list(v) { return v && typeof v === "object" && typeof v.length === "number" ? Array.prototype.slice.call(v) : [] }
    function joined(a, b) { return [a, b].filter(function (s) { return s.trim() !== "" }).join(" · ") }

    contentWidth: width
    contentHeight: tab.state_ === "unknown" ? unknownText.height + tk.space_20 * 2 : content.height + tk.space_20 * 2
    flickableDirection: Flickable.VerticalFlick
    boundsBehavior: Flickable.StopAtBounds
    clip: true

    component Line: Text {
        property string role: "cell"            // a type token name: type_<role>_size / _line
        textFormat: Text.PlainText
        font.family: tab.tk.type_family_sans
        font.pixelSize: tab.tk["type_" + role + "_size"]
        lineHeight: tab.tk["type_" + role + "_line"]
        lineHeightMode: Text.FixedHeight
        color: tab.tk.color_text1
        elide: Text.ElideRight
        visible: text.trim() !== ""
    }
    component Caption: Line {
        role: "label"
        color: tab.tk.color_text3
        font.weight: tab.tk.type_label_weight
        font.letterSpacing: tab.tk.type_label_spacing_em * tab.tk.type_label_size
    }
    component Mono: Line {
        role: "mono"
        font.family: tab.tk.type_family_mono
        font.weight: tab.tk.type_mono_weight
    }
    component Rule: Rectangle {
        width: parent ? parent.width : 0
        height: 1
        color: tab.tk.color_line1
    }
    component Tile: Rectangle {
        id: tile
        property string caption
        property string side
        property string sub
        default property alias body: slot.data
        color: tab.tk.color_surface1
        border.color: tab.tk.color_line1
        border.width: 1
        radius: tab.tk.radius_panel
        height: inner.height + tab.tk.space_14 * 2
        Column {
            id: inner
            x: tab.tk.space_16
            y: tab.tk.space_14
            width: tile.width - tab.tk.space_16 * 2
            Item {
                width: inner.width
                height: cap.height
                Caption {
                    id: cap
                    visible: true
                    text: tile.caption
                    width: parent.width - (sideText.visible ? sideText.width + tab.tk.space_10 : 0)
                }
                Line {
                    id: sideText
                    role: "meta"
                    text: tile.side
                    color: tab.tk.color_text2
                    anchors.right: parent.right
                    anchors.baseline: cap.baseline
                    width: Math.min(implicitWidth, parent.width / 2)
                    horizontalAlignment: Text.AlignRight
                }
            }
            Item {
                width: inner.width
                height: slot.height > 0 ? slot.height + tab.tk.space_6 : 0   // the big number sits 6 under the caption
                Item {
                    id: slot
                    objectName: "tileBody"
                    y: tab.tk.space_6
                    width: inner.width
                    height: childrenRect.height
                }
            }
            Line {
                objectName: "tileSub"
                role: "meta"
                topPadding: 2
                text: tile.sub
                color: tab.tk.color_text2
                width: inner.width
                elide: Text.ElideNone
                wrapMode: Text.Wrap
            }
        }
    }
    component Value: Item {
        property string value
        property string unit
        property string unitRole: "num_unit"
        property color unitColor: tab.tk.color_text3
        property int unitWeight: tab.tk.type_num_unit_weight
        width: parent ? parent.width : 0
        // bound to the data, not num.visible: that stays false once an ancestor hid this item
        height: value !== "" ? num.height : 0
        visible: value !== ""
        Line {
            id: num
            objectName: "bigNumber"
            role: "num"
            text: parent.value
            font.weight: tab.tk.type_num_weight
            width: Math.min(implicitWidth, parent.width)
        }
        Line {
            objectName: "bigUnit"
            role: parent.unitRole
            text: parent.value !== "" ? parent.unit : ""
            color: parent.unitColor
            font.weight: parent.unitWeight
            anchors.left: num.right
            anchors.baseline: num.baseline
            width: Math.max(0, parent.width - num.width)
        }
    }
    component Tick: Rectangle {
        property real at: -1
        visible: at >= 0
        width: tab.tk.size_tick_w
        height: tab.tk.size_tick_h
        x: Math.max(0, Math.min(parent.width - width, parent.width * at / tab.full - width / 2))
        anchors.verticalCenter: parent.verticalCenter
    }

    Line {
        id: unknownText
        objectName: "boardUnknown"
        visible: tab.state_ === "unknown"
        text: "Konveyör verisi okunamadı"
        color: tab.tk.color_text2
        x: tab.tk.space_24
        y: tab.tk.space_20
        width: tab.width - tab.tk.space_24 * 2
    }

    Column {
        id: content
        objectName: "boardContent"
        visible: tab.state_ !== "unknown"
        opacity: tab.state_ === "stale" ? tab.staleOpacity : 1
        x: tab.tk.space_24
        y: tab.tk.space_20
        width: tab.width - tab.tk.space_24 * 2
        spacing: tab.tk.space_20

        Column {
            objectName: "boardStatus"
            width: content.width
            visible: tab.has(tab.board.readError) || tab.has(tab.board.staleMark) || tab.has(tab.board.conveyorLabel)
            spacing: tab.tk.space_4
            Line {
                objectName: "boardReadError"
                role: "meta"
                text: tab.str(tab.board.readError)
                color: tab.tk.color_needs_you
                width: parent.width
            }
            Line {
                objectName: "boardStaleMark"
                role: "meta"
                text: tab.str(tab.board.staleMark)
                color: tab.tk.color_needs_you
                width: parent.width
            }
            Line {
                objectName: "conveyorState"
                role: "meta"
                text: tab.str(tab.board.conveyorLabel)
                color: tab.tk.color_text2
                width: parent.width
            }
        }

        Column {
            id: grid
            width: content.width
            spacing: tab.tk.space_12
            // K41: the board has no Salih-facing count, so no tile reads one
            Tile {
                objectName: "tileHat"
                width: grid.width
                caption: "HAT"
                sub: tab.str(tab.board.readyLabel)
                Value { value: tab.count(tab.board.lanesRunning); unit: tab.count(tab.board.lanesMax) === "" ? "" : " / " + tab.count(tab.board.lanesMax) }
            }
            Tile {
                objectName: "tileQuota"
                width: grid.width
                caption: "HAFTALIK KOTA"
                side: tab.str(tab.board.resetLabel)
                Column {
                    width: parent.width
                    Value {
                        objectName: "quotaValue"
                        value: tab.str(tab.board.usageLabel)
                        unit: tab.str(tab.board.usageDetail) !== "" ? " · " + tab.str(tab.board.usageDetail) : ""
                        unitRole: "cell"
                        unitColor: tab.tk.color_text2
                        unitWeight: Font.Normal
                    }
                    Line {
                        objectName: "quotaDetailOnly"   // usage unknown: the plan line alone, no big number
                        role: "cell"
                        color: tab.tk.color_text2
                        width: parent.width
                        text: tab.str(tab.board.usageLabel) === "" ? tab.str(tab.board.usageDetail) : ""
                    }
                    Item {
                        width: parent.width
                        height: tab.tk.space_10 + tab.tk.size_bar + tab.tk.space_8   // bar 10 under the number, legend 8 under the bar
                    Item {
                        objectName: "quotaBar"
                        y: tab.tk.space_10 + (tab.tk.size_bar - tab.tk.size_tick_h) / 2
                        width: parent.width
                        height: tab.tk.size_tick_h
                        Rectangle {
                            id: track
                            objectName: "quotaTrack"
                            width: parent.width
                            height: tab.tk.size_bar
                            radius: tab.tk.radius_pill
                            color: tab.tk.color_line1
                            anchors.verticalCenter: parent.verticalCenter
                            Rectangle {
                                objectName: "quotaFill"
                                visible: tab.usage >= 0
                                width: parent.width * Math.max(0, tab.usage) / tab.full
                                height: parent.height
                                radius: tab.tk.radius_pill
                                color: tab.tk.color_accent
                            }
                        }
                        Tick { objectName: "tickPlan"; at: tab.planAt; color: tab.tk.color_text1 }
                        Tick { objectName: "tickLimit"; at: tab.limitAt; color: tab.tk.color_needs_you }
                    }
                    }
                    Line {
                        role: "meta"
                        color: tab.tk.color_text2
                        width: parent.width
                        text: "Beyaz çizgi: plan · kehribar çizgi: %95 sınırı"
                    }
                }
            }
            Tile {
                objectName: "tileToday"
                width: grid.width
                caption: "BUGÜN MAİN'E GİREN"
                side: tab.str(tab.board.todayDetail)
                Value { value: tab.count(tab.board.todayCount); unit: " yeni dilim"; unitRole: "cell"; unitColor: tab.tk.color_text2; unitWeight: Font.Normal }
            }
        }

        Column {
            id: now
            objectName: "sectionNow"
            width: content.width
            visible: tab.lanes.length > 0 || tab.has(tab.board.idleLabel)   // not idle.visible: that is false while this is hidden
            spacing: tab.tk.space_8
            Caption { text: "ŞU AN" }
            Column {
                width: now.width
                Repeater {
                    model: tab.lanes
                    delegate: Item {
                        required property var modelData
                        objectName: "laneRow"
                        id: lane
                        width: now.width
                        height: Math.max(tab.tk.size_control_min, laneText.height + tab.tk.space_8)
                        Rule {}
                        Mono {
                            id: laneId
                            text: tab.str(tab.field(lane.modelData, "id"))
                            width: tab.idWidth
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Mono {
                            id: laneAge
                            text: tab.str(tab.field(lane.modelData, "age"))
                            color: tab.tk.color_text3
                            width: Math.min(implicitWidth, tab.idWidth)
                            anchors.right: parent.right
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Column {
                            id: laneText
                            x: tab.idWidth + tab.tk.space_12
                            width: Math.max(0, lane.width - x - laneAge.width - tab.tk.space_12)
                            anchors.verticalCenter: parent.verticalCenter
                            Line {
                                role: "table"
                                text: tab.joined(tab.str(tab.field(lane.modelData, "title")),
                                                 tab.str(tab.field(lane.modelData, "model")))
                                width: parent.width
                            }
                            Line {
                                role: "table"
                                text: tab.str(tab.field(lane.modelData, "doing"))
                                color: tab.tk.color_text_soft
                                width: parent.width
                            }
                        }
                    }
                }
                Item {
                    id: idle
                    objectName: "idleRow"
                    width: now.width
                    height: tab.tk.size_control_min
                    visible: tab.has(tab.board.idleLabel)
                    Rule {}
                    Line {
                        id: idleText
                        role: "table"
                        text: tab.str(tab.board.idleLabel)
                        color: tab.tk.color_text3
                        width: parent.width
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    Rule { anchors.bottom: parent.bottom }
                }
            }
        }

        Column {
            id: ctlStrip
            objectName: "controlStrip"
            width: parent.width
            spacing: tab.tk.space_8
            visible: tab.ctl.controls === true

            Line { role: "meta"; text: "KONTROL" }

            Row {
                spacing: tab.tk.space_8

                Ctl {
                    id: ctlPause
                    tk: tab.tk
                    text: tab.ctl.paused === true ? "Devam" : "Duraklat"
                    onClicked: face.conveyorControl(tab.ctl.paused === true ? "resume" : "pause", "", 0)
                }
                Ctl {
                    id: ctlLanesDown
                    tk: tab.tk
                    text: "\u2212"
                    Accessible.name: "Lane azalt"
                    enabled: tab.ctl.lanesDown >= 0
                    onClicked: face.conveyorControl("set_lanes", "", tab.ctl.lanesDown)
                }
                Ctl {
                    id: ctlLanesUp
                    tk: tab.tk
                    text: "+"
                    Accessible.name: "Lane art\u0131r"
                    enabled: tab.ctl.lanesUp >= 0
                    onClicked: face.conveyorControl("set_lanes", "", tab.ctl.lanesUp)
                }
                Line {
                    id: ctlStatus
                    objectName: "controlStatus"
                    role: "meta"
                    text: String(tab.ctl.controlStatus || "")
                }
            }
        }

        Column {
            id: queue
            objectName: "sectionQueue"
            width: content.width
            visible: tab.queue.length > 0
            spacing: tab.tk.space_8
            Caption { text: "HAZIR KUYRUK" }
            Column {
                width: queue.width
                Repeater {
                    model: tab.queue
                    delegate: Item {
                        id: queued
                        required property var modelData
                        objectName: "queueRow"
                        width: queue.width
                        height: tab.tk.size_control_min
                        Rule {}
                        Mono {
                            text: tab.str(tab.field(queued.modelData, "state"))
                            color: tab.tk.color_text3
                            width: tab.idWidth
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Row {
                            id: ctlRow
                            objectName: "queueControls"
                            readonly property string sliceId: String((queued.modelData || {}).id || "")
                            anchors.right: parent.right
                            anchors.verticalCenter: parent.verticalCenter
                            spacing: tab.tk.space_8
                            visible: sliceId !== "" && tab.ctl.controls === true

                            Ctl { id: ctlHold; tk: tab.tk; text: "Beklet"; onClicked: face.conveyorControl("hold_slice", ctlRow.sliceId, 0) }
                            Ctl { id: ctlRelease; tk: tab.tk; text: "B\u0131rak"; onClicked: face.conveyorControl("release_slice", ctlRow.sliceId, 0) }
                            Ctl { id: ctlUp; tk: tab.tk; text: "\u2191"; Accessible.name: "\u00d6ne al"; onClicked: face.conveyorControl("prio_up", ctlRow.sliceId, 0) }
                            Ctl { id: ctlDown; tk: tab.tk; text: "\u2193"; Accessible.name: "Geri al"; onClicked: face.conveyorControl("prio_down", ctlRow.sliceId, 0) }
                            Line { id: ctlRowStatus; objectName: "queueControlStatus"; role: "meta"; width: Math.min(implicitWidth, tab.idWidth); text: String((tab.ctl.rowStatus || {})[ctlRow.sliceId] || "") }
                        }
                        Line {
                            id: wait
                            role: "meta"
                            text: tab.str(tab.field(queued.modelData, "wait"))
                            color: tab.tk.color_text3
                            width: Math.min(implicitWidth, (queued.width - tab.idWidth) / 2)
                            horizontalAlignment: Text.AlignRight
                            anchors.right: ctlRow.visible ? ctlRow.left : parent.right
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Line {
                            text: tab.str(tab.field(queued.modelData, "title"))
                            x: tab.idWidth + tab.tk.space_12
                            width: Math.max(0, queued.width - x - wait.width - tab.tk.space_12 - (ctlRow.visible ? ctlRow.width + tab.tk.space_12 : 0))
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }
                }
            }
        }

        Column {
            objectName: "sectionPlan"
            width: content.width
            visible: tab.plan.length > 0
            spacing: tab.tk.space_10
            Caption { text: "PLAN" }
            Flow {
                id: flow
                width: content.width
                spacing: tab.tk.space_8
                Repeater {
                    model: tab.plan
                    delegate: Row {
                        id: step
                        required property var modelData
                        required property int index
                        readonly property string label: tab.str(tab.field(modelData, "label"))
                        spacing: tab.tk.space_8
                        Mono {
                            id: arrow
                            color: tab.tk.color_disabled_glyph
                            text: step.index > 0 ? "→" : ""
                            anchors.verticalCenter: parent.verticalCenter
                        }
                        Rectangle {
                            objectName: "planChip"
                            readonly property bool current: tab.field(step.modelData, "current") === true
                            width: Math.min(chipText.implicitWidth + tab.tk.space_10 * 2,
                                            flow.width - (arrow.visible ? arrow.width + step.spacing : 0))
                            height: chipText.height + tab.tk.space_4 * 2
                            radius: tab.tk.radius_code
                            color: current ? tab.tk.color_accent_surface : tab.tk.color_surface1
                            border.color: current ? tab.tk.color_accent_line : tab.tk.color_line2
                            border.width: 1
                            Mono {
                                id: chipText
                                text: step.label
                                x: tab.tk.space_10
                                y: tab.tk.space_4
                                width: parent.width - tab.tk.space_10 * 2
                            }
                        }
                    }
                }
            }
        }

        Column {
            objectName: "sectionSummary"
            width: content.width
            visible: tab.has(tab.board.summary)   // not summaryText.visible: that is false while this is hidden
            spacing: tab.tk.space_6
            Caption { text: "ÖZET" }
            Line {
                id: summaryText
                role: "cell"
                text: tab.str(tab.board.summary)
                color: tab.tk.color_text_soft
                width: content.width
                elide: Text.ElideNone
                wrapMode: Text.Wrap
            }
        }
    }
}
