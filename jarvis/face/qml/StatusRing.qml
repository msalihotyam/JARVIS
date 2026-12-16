import QtQuick
import QtQuick.Shapes

// Astra 09. The host owns the mood and audio level. Only the listening bars move.
Item {
    id: ring

    // -- ratios, angles and counts --
    readonly property real turn: 360
    readonly property real busyStart: 80
    readonly property real outerStrength: 0.26
    readonly property real innerStrength: 0.52
    readonly property real trackStrength: 0.15
    readonly property real readyStrength: 0.75
    readonly property real listenStrength: 0.6
    readonly property real shadowStrength: 0.6
    readonly property int badgeCap: 9
    // -- end --

    state: "idle"                                     // FACEPORT1 name; the component never sets it
    property alias mood: ring.state                   // FACESHELL1 name, still used by FaceWindow
    property real level: 0                            // voice level 0-1 (listening)
    property real count: 0                            // open asks (needs_you badge)
    property real size: 0                             // px; 0 = fit the item
    property string elapsed: ""                       // optional label beside the ring while thinking
    property bool reducedMotion: false
    signal clicked()
    signal unknownState(string name)

    readonly property var moods: ["idle", "listening", "understanding", "thinking", "speaking", "needs_you"]
    readonly property var labels: ({
        idle: qsTr("Boşta"), listening: qsTr("Dinliyor"), understanding: qsTr("Anlıyor"),
        thinking: qsTr("Düşünüyor"), speaking: qsTr("Konuşuyor"), needs_you: qsTr("Senden bir şey istiyor")
    })
    readonly property string shown: moods.indexOf(state) >= 0 ? state : "idle"
    readonly property string label: labels[shown]
    readonly property real lv: isNaN(level) ? 0 : Math.max(0, Math.min(1, level))
    readonly property int asks: isNaN(count) ? 0 : Math.max(0, Math.floor(Math.min(count, badgeCap + 1)))
    readonly property string badgeText: asks > badgeCap ? badgeCap + "+" : String(asks)
    readonly property string accessibleName: shown === "needs_you"
                                             ? qsTr("%1 (%2)").arg(label).arg(badgeText) : label
    onStateChanged: if (moods.indexOf(state) < 0) unknownState(state)

    // The one way in: face.tokens (flat keys, as FACETOKENS1 as_qml_dict). Missing -> 0 / transparent.
    readonly property var tk: typeof face !== "undefined" && face ? face.tokens : ({})
    function t(name) { var v = tk ? tk[name] : undefined; return typeof v === "number" && isFinite(v) ? v : 0 }
    function c(name) { var v = tk ? tk[name] : undefined; return typeof v === "string" && v !== "" ? v : "transparent" }

    readonly property real box: t("ring_box")
    readonly property real side: size > 0 ? size : Math.min(width, height)
    readonly property bool compact: side * 2 < box
    readonly property bool desk: !compact && box > 0 && side <= t("size_ring") + 2 * t("space_4")   // up to the ring hit
    readonly property real drawn: desk ? Math.min(t("size_ring"), side) : side
    readonly property real center: box / 2
    readonly property bool elapsedOn: shown === "thinking" && !compact && elapsed !== ""
    readonly property bool listening: shown === "listening"
    readonly property bool pending: shown === "needs_you"
    readonly property bool busy: !listening && !pending && shown !== "idle"
    readonly property color stroke: c(listening ? "color_ice" : pending ? "color_warning"
                                           : busy ? "color_accent" : "color_success")
    readonly property int arcCount: listening ? 0 : pending ? t("ring_ask_count") : busy ? t("ring_busy_count") : 1
    readonly property real sweep: pending ? t("ring_ask_sweep") : busy ? t("ring_busy_sweep") : turn
    readonly property real gap: pending ? t("ring_ask_gap") : busy ? t("ring_busy_gap") : 0
    // Give the three work moods distinct fixed positions even with motion disabled.
    readonly property real phase: pending ? -sweep / 2 : !busy ? 0 : -busyStart
                                  + (shown === "understanding" ? -gap : shown === "speaking" ? gap : 0)
    function arcStart(index) { return phase + index * (sweep + gap) }

    readonly property bool moving: listening && visible && !reducedMotion && t("motion_swell") > 0
    readonly property real barLength: t("ring_bar_min") + lv * (t("ring_bar_max") - t("ring_bar_min"))

    implicitWidth: size + (size > 0 && elapsedOn ? t("space_8") + elapsedLabel.implicitWidth : 0)
    implicitHeight: size

    Item {
        id: canvas
        width: ring.side; height: ring.side
        x: ring.elapsedOn ? 0 : (ring.width - width) / 2
        y: (ring.height - height) / 2

        // Desk ring: the canvas disc (base fill, 1 px line2 frame) inset 2 px so its shadow, two
        // base-coloured layers 1 and 2 px lower, ends at the canvas edge (the 72 px ring window).
        Rectangle {  // canvas drop shadow, approximated in two layers (see report)
            objectName: "discShadow"
            visible: ring.desk
            x: disc.x; y: disc.y + ring.t("space_2")
            width: disc.width; height: width; radius: width / 2
            color: ring.c("color_base"); opacity: ring.shadowStrength / 2
        }
        Rectangle {
            objectName: "discShadow"
            visible: ring.desk
            x: disc.x; y: disc.y + ring.t("shadow_ring_2_y")
            width: disc.width; height: width; radius: width / 2
            color: ring.c("color_base"); opacity: ring.shadowStrength
        }
        Rectangle {
            id: disc
            objectName: "disc"
            visible: ring.desk
            anchors.centerIn: parent
            width: ring.drawn; height: width; radius: width / 2
            color: ring.c("color_base"); border.width: ring.t("ring_orbit_inner_w"); border.color: ring.c("color_line2")
        }
        Item {
            id: drawing
            anchors.centerIn: parent
            width: ring.box; height: width
            scale: ring.box > 0 ? ring.drawn / ring.box : 0

            Shape {
                objectName: "outerRing"
                anchors.fill: parent
                visible: !ring.listening
                opacity: ring.outerStrength
                ShapePath {
                    strokeColor: ring.stroke; fillColor: "transparent"
                    strokeWidth: ring.t("ring_orbit_outer_w")
                    PathAngleArc {
                        centerX: ring.center; centerY: ring.center
                        radiusX: ring.t("ring_outer_r"); radiusY: radiusX
                        startAngle: 0; sweepAngle: ring.turn
                    }
                }
            }
            Shape {
                objectName: "innerOrbit"
                anchors.fill: parent
                visible: !ring.listening
                opacity: ring.innerStrength
                ShapePath {
                    strokeColor: ring.stroke; fillColor: "transparent"
                    strokeWidth: ring.t("ring_orbit_inner_w")
                    PathAngleArc {
                        centerX: ring.center; centerY: ring.center
                        radiusX: ring.t("ring_inner_r"); radiusY: radiusX
                        startAngle: 0; sweepAngle: ring.turn
                    }
                }
            }
            Item {
                objectName: "mainRing"
                anchors.fill: parent
                visible: !ring.listening
                Shape {
                    anchors.fill: parent
                    opacity: ring.trackStrength
                    ShapePath {
                        strokeColor: ring.stroke; fillColor: "transparent"
                        strokeWidth: ring.t("ring_main_w")
                        PathAngleArc {
                            centerX: ring.center; centerY: ring.center
                            radiusX: ring.t("ring_main_r"); radiusY: radiusX
                            startAngle: 0; sweepAngle: ring.turn
                        }
                    }
                }
                Repeater {
                    model: ring.t("ring_busy_count")
                    Shape {
                        objectName: "statusArc"
                        anchors.fill: parent
                        visible: index < ring.arcCount
                        ShapePath {
                            strokeColor: ring.stroke; fillColor: "transparent"
                            strokeWidth: ring.t("ring_main_w"); capStyle: ShapePath.RoundCap
                            PathAngleArc {
                                centerX: ring.center; centerY: ring.center
                                radiusX: ring.t("ring_main_r"); radiusY: radiusX
                                startAngle: ring.arcStart(index); sweepAngle: ring.sweep
                            }
                        }
                    }
                }
            }

            Shape {
                objectName: "innerRing"
                visible: ring.shown === "idle" || ring.listening
                anchors.fill: parent
                opacity: ring.listening ? ring.listenStrength : ring.readyStrength
                ShapePath {
                    strokeColor: ring.stroke; fillColor: "transparent"
                    strokeWidth: ring.t(ring.listening ? "ring_listen_w" : "ring_ready_w")
                    PathAngleArc {
                        centerX: ring.center; centerY: ring.center
                        radiusX: ring.t(ring.listening ? "ring_listen_r" : "ring_ready_r"); radiusY: radiusX
                        startAngle: 0; sweepAngle: ring.turn
                    }
                }
            }
            Rectangle {
                objectName: "core"
                visible: ring.shown === "idle"
                anchors.centerIn: parent
                width: 2 * ring.t("ring_core_r"); height: width; radius: width / 2
                color: ring.stroke
            }
            Item {
                objectName: "dots"
                visible: ring.busy
                anchors.fill: parent
                Repeater {
                    model: ring.t("ring_busy_count")
                    Rectangle {
                        objectName: "busyDot"
                        anchors.centerIn: parent
                        anchors.horizontalCenterOffset: (index - 1) * ring.t("ring_dot_step")
                        width: 2 * ring.t("ring_dot_r"); height: width; radius: width / 2
                        color: ring.stroke
                    }
                }
            }
            Shape {
                objectName: "shield"
                visible: ring.pending
                anchors.fill: parent
                ShapePath {
                    strokeColor: ring.stroke; fillColor: "transparent"
                    strokeWidth: ring.t("ring_shield_w")
                    capStyle: ShapePath.RoundCap; joinStyle: ShapePath.RoundJoin
                    PathSvg {
                        path: "M34 21.5c3.5 2.2 7 3.7 10.2 4.2V33c0 6-4 10.4-10.2 13.5C27.8 43.4 23.8 39 23.8 33v-7.3c3.2-.5 6.7-2 10.2-4.2ZM34 28.5v6M34 38.8v0.1"
                    }
                }
            }
            Shape {
                objectName: "microphone"
                visible: ring.listening
                anchors.fill: parent
                ShapePath {
                    strokeColor: ring.stroke; fillColor: "transparent"
                    strokeWidth: ring.t("ring_bar_w"); capStyle: ShapePath.RoundCap
                    PathSvg {
                        path: "M30.25 27.25a3.75 3.75 0 0 1 7.5 0v5.5a3.75 3.75 0 0 1-7.5 0ZM26.5 32.75a7.5 7.5 0 0 0 15 0M34 40.5V44M31 44h6"
                    }
                }
            }
            Item {
                id: bars
                objectName: "bars"
                visible: ring.listening
                anchors.fill: parent

                // One explicit animation owns the displayed length. A stop always
                // snaps to the current sample, including when the ring is hidden.
                property real length: ring.t("ring_bar_min")
                readonly property real sample: ring.barLength
                readonly property bool moving: ring.moving
                onMovingChanged: {
                    swell.stop()
                    length = sample
                }
                onSampleChanged: {
                    swell.stop()
                    if (moving) {
                        swell.from = length
                        swell.to = sample
                        swell.start()
                    } else {
                        length = sample
                    }
                }
                NumberAnimation {
                    id: swell
                    objectName: "swellAnim"
                    target: bars; property: "length"
                    duration: ring.t("motion_swell")
                    easing.type: Easing.Bezier
                    easing.bezierCurve: [ring.t("motion_curve_x1"), ring.t("motion_curve_y1"),
                                         ring.t("motion_curve_x2"), ring.t("motion_curve_y2"), 1, 1]
                    onFinished: bars.length = bars.sample
                }
                Repeater {
                    model: ring.t("ring_bar_count")
                    Item {
                        objectName: "spoke"
                        anchors.fill: parent
                        rotation: index * ring.t("ring_bar_step")
                        Rectangle {
                            objectName: "bar"
                            anchors.horizontalCenter: parent.horizontalCenter
                            width: ring.t("ring_bar_w"); height: bars.length + width
                            radius: width / 2
                            y: ring.center - ring.t("ring_bar_r") - bars.length - width / 2
                            color: ring.stroke
                        }
                    }
                }
            }
        }

        Rectangle {
            objectName: "pendingShield"
            visible: ring.listening && ring.asks > 0 && !ring.compact
            anchors.right: disc.right; anchors.bottom: disc.bottom
            width: ring.t("ring_badge_size"); height: width; radius: width / 2
            color: ring.c("color_canvas")
            border.pixelAligned: false
            border.width: ring.t("ring_badge_w"); border.color: ring.c("color_warning")
            Shape {
                anchors.centerIn: parent
                width: ring.t("space_20"); height: width
                ShapePath {
                    strokeColor: ring.c("color_warning"); fillColor: "transparent"
                    strokeWidth: ring.t("ring_badge_w"); capStyle: ShapePath.RoundCap
                    PathSvg { path: "m10 2.5 6 2.7v4.2q0 5.1-6 8.1-6-3-6-8.1V5.2ZM10 7v3m0 2.8v.1" }
                }
            }
        }
        Rectangle {
            objectName: "badge"
            readonly property real line: ring.t("ring_count_w")
            visible: ring.pending && ring.asks > 0 && !ring.compact
            height: ring.t("ring_count_size")
            width: Math.max(height, digits.implicitWidth + 2 * ring.t("space_4"))  // one digit stays the r13 circle
            x: parent.width - width; y: 0
            radius: ring.t("radius_pill")
            color: ring.c("color_needs_you")
            border.width: line; border.color: ring.c("color_surface1")
            Text {
                id: digits
                objectName: "badgeText"
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: ring.badgeText
                color: ring.c("color_needs_you_ink")
                font.pixelSize: Math.max(1, ring.t("type_control_size"))
            }
        }
    }

    Text {
        id: elapsedLabel
        objectName: "elapsedLabel"
        visible: ring.elapsedOn
        textFormat: Text.PlainText
        text: ring.elapsed
        color: ring.c("color_text2")
        font.pixelSize: Math.max(1, ring.t("type_meta_size"))
        x: canvas.x + canvas.width + ring.t("space_8")
        anchors.verticalCenter: canvas.verticalCenter
    }

    MouseArea {
        objectName: "ringHit"
        readonly property real minHit: ring.t("space_24") + ring.t("space_20")   // 44 px touch target
        anchors.centerIn: canvas
        width: Math.max(canvas.width, minHit); height: Math.max(canvas.height, minHit)
        cursorShape: Qt.PointingHandCursor
        Accessible.role: Accessible.Button
        Accessible.name: ring.accessibleName
        Accessible.onPressAction: ring.clicked()
        onClicked: ring.clicked()
    }

}
