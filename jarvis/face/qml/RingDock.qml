// FACERINGDOCK1B: the ring-state dock of canvas frame 7. StatusRing bottom-right, the talk button above it,
// the mini Composer to its left while a talk turn or a draft is open. The dock itself sends nothing; the root
// item takes no mouse input, so the window outside its children stays click-through.
// FACECILA7: the strip Cevap hazır (AnswerStrip) sits left of the ring when a reply came while the window was the
// ring; an open box keeps that place first; the talk button gets a hover face.
import QtQuick
import QtQuick.Shapes

Item {
    id: dock
    anchors.fill: parent

    readonly property var t: face.tokens
    readonly property var c: face.composer && typeof face.composer === "object" ? face.composer : ({})
    readonly property string phase: typeof c.state === "string" ? c.state : ""
    readonly property bool listening: phase === "listening"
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

    StatusRing {
        id: ring
        objectName: "dockRing"
        size: dock.t.size_ring
        mood: typeof face.ring === "string" ? face.ring : "idle"
        reducedMotion: dock.still
        anchors.right: parent.right
        anchors.rightMargin: dock.t.space_24
        anchors.bottom: parent.bottom
        anchors.bottomMargin: dock.t.space_24 + 2
    }

    Loader {
        objectName: "ringMicLoader"
        active: face.talkAvailable === true
        x: ring.x + (dock.t.size_ring - width) / 2
        anchors.bottom: ring.top
        anchors.bottomMargin: dock.t.space_12
        sourceComponent: Item {
            id: mic
            objectName: "ringMic"
            property bool hovered: false
            // DICTAVAIL1: false only when the service has no STT engine; undefined (an older face) keeps it live
            readonly property bool ready: face.talkReady !== false
            enabled: ready
            width: dock.t.size_control_min
            height: width
            Accessible.role: Accessible.Button
            Accessible.name: dock.listening ? "Bitir" : "Konuş"
            Accessible.description: ready || typeof face.talkHint !== "string" ? "" : face.talkHint

            Rectangle {
                objectName: "ringMicHalo"
                readonly property real spread: dock.t.space_4 + (dock.still ? 0 : dock.level * dock.t.space_4)
                visible: dock.listening
                x: -spread
                y: -spread
                width: parent.width + 2 * spread
                height: parent.height + 2 * spread
                radius: width / 2
                color: dock.t.color_accent_line
            }
            Rectangle {
                objectName: "ringMicFace"
                anchors.fill: parent
                radius: width / 2
                color: dock.listening ? dock.t.color_accent_surface
                                      : (parent.hovered ? dock.t.color_surface2 : dock.t.color_surface1)
                border.width: 1
                border.color: dock.listening ? dock.t.color_accent : dock.t.color_line2
            }
            Shape {
                objectName: "ringMicGlyph"
                visible: !dock.listening
                anchors.centerIn: parent
                width: dock.t.size_glyph
                height: width
                ShapePath {
                    strokeColor: mic.ready ? dock.t.color_accent : dock.t.color_disabled_glyph
                    strokeWidth: 1.5
                    fillColor: "transparent"
                    capStyle: ShapePath.RoundCap
                    PathSvg { path: "M9 2.5a2.5 2.5 0 012.5 2.5v4a2.5 2.5 0 01-5 0V5A2.5 2.5 0 019 2.5z" }
                    PathSvg { path: "M4.5 9a4.5 4.5 0 009 0M9 13.5V16" }
                }
            }
            Rectangle {
                objectName: "ringMicStop"
                visible: dock.listening
                anchors.centerIn: parent
                width: dock.t.space_12
                height: width
                radius: 2
                color: dock.t.color_accent
            }
            MouseArea {
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onContainsMouseChanged: parent.hovered = containsMouse
                onClicked: face.talkToggle("ring")
            }
        }
    }

    Loader {
        objectName: "dockComposerLoader"
        active: dock.composerOpen
        width: dock.t.size_mini_box
        anchors.right: ring.left
        anchors.rightMargin: dock.t.space_16
        anchors.bottom: ring.bottom
        onHeightChanged: dock.boxHeight = height
        sourceComponent: Composer {
            objectName: "dockComposer"
            variant: "mini"
        }
    }

    Loader {
        objectName: "answerStripLoader"
        active: dock.answerShown && !dock.composerOpen
        anchors.right: ring.left
        anchors.rightMargin: dock.t.space_16
        anchors.verticalCenter: ring.verticalCenter
        onWidthChanged: dock.stripWidth = width
        sourceComponent: AnswerStrip {
            minutes: dock.answerMinutes
            entryId: dock.answerEntryId
            onOpenAsked: dock.answerOpened()
        }
    }
}
