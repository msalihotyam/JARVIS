// FACERINGDOCK1B: the ring-state dock of canvas frame 7. StatusRing bottom-right, the talk button above it,
// the mini Composer to its left while a talk turn or a draft is open. The dock itself sends nothing; the root
// item takes no mouse input, so the window outside its children stays click-through.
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
            objectName: "ringMic"
            width: dock.t.size_control_min
            height: width
            Accessible.role: Accessible.Button
            Accessible.name: dock.listening ? "Bitir" : "Konuş"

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
                color: dock.listening ? dock.t.color_accent_surface : dock.t.color_surface1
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
                    strokeColor: dock.t.color_accent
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
        sourceComponent: Composer {
            objectName: "dockComposer"
            variant: "mini"
        }
    }
}
