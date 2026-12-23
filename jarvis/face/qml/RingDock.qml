// FACERINGDOCK1B: StatusRing bottom-right, the mini Composer to its left while a talk turn or a draft is open.
// The dock itself sends nothing; the root item takes no mouse input, so the window outside its children stays
// click-through.
// FACECILA7: the strip Cevap hazır (AnswerStrip) sits left of the ring when a reply came while the window was the
// ring; an open box keeps that place first.
// ASTRAFIX6: the dock is one disc; dictation shows on it (no separate talk button).
import QtQuick
import QtQuick.Shapes

Item {
    id: dock
    anchors.fill: parent

    readonly property var t: face.tokens
    // The standalone canvas measures its edge from the painted disc. In the
    // shell the host already positions the ring and owns the pointer target.
    property real frameMargin: t.space_20 - (t.size_ring - t.ring_box) / 2
    property bool hovered: false
    property bool pressed: false
    readonly property real gap: t.space_14 - (t.size_ring - t.ring_box) / 2
    readonly property var c: face.composer && typeof face.composer === "object" ? face.composer : ({})
    readonly property string phase: typeof c.state === "string" ? c.state : ""
    readonly property bool listening: phase === "listening"
    readonly property bool dictating: listening || phase === "transcribing" || phase === "understood"
    readonly property bool composerOpen: phase === "listening" || phase === "transcribing" || phase === "understood"
                                         || (typeof c.text === "string" && c.text !== "")
    readonly property bool still: t.motion_medium === 0
    readonly property real level: {
        var l = face.levels
        var v = l && typeof l === "object" && l.length > 0 ? Number(l[l.length - 1]) : 0
        return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0
    }
    property bool answerShown: false
    property real answerMinutes: 0
    property string answerEntryId: ""           // FACESPEAKBIND1B: the strip's Sesli oku reads this entry
    property real boxHeight: 0
    property real stripWidth: 0
    signal answerOpened()

    // Approximate the two soft shadows with radial falloff. Neither layer
    // grows the native window or participates in hit testing.
    Repeater {
        model: ["shadow_ring_", "shadow_ring_2_"]
        Shape {
            required property string modelData
            objectName: "dockShadow"
            readonly property real blur: dock.t[modelData + "blur"]
            readonly property real extent: dock.t.ring_box / 2 + blur
            readonly property color ink: Qt.rgba(dock.t[modelData + "ink_r"] / 255,
                                                  dock.t[modelData + "ink_g"] / 255,
                                                  dock.t[modelData + "ink_b"] / 255,
                                                  dock.t[modelData + "ink_a"] / 255)
            anchors.centerIn: ring
            anchors.horizontalCenterOffset: dock.t[modelData + "x"]
            anchors.verticalCenterOffset: dock.t[modelData + "y"]
            width: 2 * extent
            height: width
            ShapePath {
                strokeColor: "transparent"
                fillGradient: RadialGradient {
                    centerX: extent; centerY: extent; centerRadius: extent
                    focalX: extent; focalY: extent
                    GradientStop { position: 1 - 2 * blur / extent; color: ink }
                    GradientStop { position: 1; color: "transparent" }
                }
                PathAngleArc {
                    centerX: extent; centerY: extent
                    radiusX: extent; radiusY: extent
                    startAngle: 0; sweepAngle: ring.turn
                }
            }
        }
    }

    StatusRing {
        id: ring
        objectName: "dockRing"
        size: dock.t.size_ring
        mood: dock.listening ? "listening" : dock.phase === "transcribing" ? "understanding"
              : typeof face.ring === "string" ? face.ring : "idle"
        reducedMotion: dock.still
        level: dock.still ? (dock.t.ring_bar_still - dock.t.ring_bar_min)
                            / (dock.t.ring_bar_max - dock.t.ring_bar_min) : dock.level
        count: {
            if (!listening || !face.cards)
                return 0
            var cards = face.cards
            return Object.keys(cards).filter(key => cards[key].waiting === true).length
        }
        // Only the desktop instance changes its disc palette under the pointer.
        property color surface: dock.pressed ? dock.t.color_hover
                                : dock.hovered ? dock.t.color_field : dock.t.color_canvas
        property color rim: dock.hovered || dock.pressed ? stroke : dock.t.color_rim
        readonly property int fade: dock.still ? 0 : dock.pressed ? dock.t.ring_press_ms : dock.t.motion_fast
        Behavior on surface { enabled: !dock.still; ColorAnimation { duration: ring.fade } }
        Behavior on rim { enabled: !dock.still; ColorAnimation { duration: ring.fade } }
        function c(name) {
            if (name === "color_base")
                return surface
            if (name === "color_line2")
                return rim
            return dock.t[name]
        }
        anchors.right: parent.right
        anchors.rightMargin: dock.frameMargin
        anchors.bottom: parent.bottom
        anchors.bottomMargin: dock.frameMargin
    }

    // MOTIONBTN1: the box and the strip slide out from the ring once their size is set (onLoaded). The box is never
    // faded: it shows the microphone state and its stop button.
    Arrive { id: boxIn; target: boxLoader; dx: dock.t.space_4; fromOpacity: 1 }
    Arrive { id: stripIn; target: stripLoader; dx: dock.t.space_4 }

    Loader {
        id: boxLoader
        objectName: "dockComposerLoader"
        active: dock.composerOpen
        width: dock.t.size_mini_box
        anchors.right: ring.left
        anchors.rightMargin: dock.gap
        anchors.bottom: ring.bottom
        onHeightChanged: dock.boxHeight = height
        onLoaded: boxIn.play()
        onActiveChanged: if (!active) boxIn.settle()
        sourceComponent: Composer {
            objectName: "dockComposer"
            variant: "mini"
        }
    }

    Loader {
        id: stripLoader
        objectName: "answerStripLoader"
        active: dock.answerShown && !dock.composerOpen
        anchors.right: ring.left
        anchors.rightMargin: dock.gap
        anchors.verticalCenter: ring.verticalCenter
        onWidthChanged: dock.stripWidth = width
        onLoaded: stripIn.play()
        onActiveChanged: if (!active) stripIn.settle()
        sourceComponent: AnswerStrip {
            minutes: dock.answerMinutes
            entryId: dock.answerEntryId
            onOpenAsked: dock.answerOpened()
        }
    }
}
