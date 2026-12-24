import QtQuick
import QtQuick.Shapes
import JarvisFace 1.0

// FACEBAR1 + FACECILA5: the talk toggle. A click (never a hold) calls face.talkToggle("button"). Idle it shows the
// mic outline (frame 5); listening it shows the accent stop square and the m:ss counter (frame 2), with an accent
// border, accent_surface fill and a halo that widens with the newest face.levels value. ASTRAFIX2: icon-only (the
// label is only the Accessible.name); the 44 px hit draws a 40 px r12 face and a 22 px mic.
// The one 1 s Timer (K42) runs only while listening with a usable face.composer.elapsed; it only moves the shown
// counter between model updates and never calls face.
Item {
    id: talk
    readonly property var t: face.tokens
    readonly property real hit: t.size_control_min
    readonly property bool still: t.motion_medium === 0
    readonly property int motionMs: t.motion_fast
    readonly property var motionCurve: [t.motion_curve_x1, t.motion_curve_y1, t.motion_curve_x2, t.motion_curve_y2, 1, 1]
    readonly property var win: Window.window                      // the gate of Arrive.qml: no motion that nobody sees
    readonly property bool moves: !!win && win.reducedMotion === false && win.visible && win.visibility !== Window.Minimized
    readonly property string phase: typeof face.composer.state === "string" ? face.composer.state : ""
    readonly property bool listening: phase === "listening"
    readonly property real level: {
        var l = face.levels
        var v = l && typeof l === "object" && l.length > 0 ? Number(l[l.length - 1]) : 0
        return isFinite(v) ? Math.max(0, Math.min(1, v)) : 0
    }
    readonly property string label: typeof face.composer.talkLabel === "string" && face.composer.talkLabel !== ""
                                    ? face.composer.talkLabel : "Konuş"   // a broken model never leaves it nameless
    readonly property var given: face.composer.elapsed
    readonly property bool counting: clockText(given) !== ""
    property int ticks: 0                                          // seconds shown since the last model value
    readonly property string clock: counting ? clockText(given + ticks) : ""

    onGivenChanged: ticks = 0
    onListeningChanged: ticks = 0

    // m:ss (h:mm:ss past an hour) from whole seconds; "" for anything that is not a usable count
    function clockText(e) {
        if (typeof e !== "number" || !isFinite(e) || e < 0)
            return ""
        var d = new Date(0)
        d.setUTCSeconds(Math.floor(e))
        if (isNaN(d.getTime()))
            return ""
        var ss = ("0" + d.getUTCSeconds()).slice(-2)
        var h = d.getUTCHours()                                    // wraps after a day; not a real listen
        return h > 0 ? h + ":" + ("0" + d.getUTCMinutes()).slice(-2) + ":" + ss : d.getUTCMinutes() + ":" + ss
    }

    // DICTAVAIL1: false only when the service has no STT engine; undefined (an older face) keeps today's button
    readonly property bool ready: face.talkReady !== false
    readonly property string hint: ready || typeof face.talkHint !== "string" ? "" : face.talkHint

    visible: face.talkAvailable === true
    enabled: face.talkAvailable === true && ready && phase !== "transcribing"
    readonly property real faceWidth: Math.max(t.space_40, row.implicitWidth + 2 * t.space_8)
    implicitWidth: Math.max(hit, faceWidth)
    implicitHeight: hit
    Accessible.role: Accessible.Button
    Accessible.name: label
    Accessible.description: hint

    Timer {
        objectName: "talkTimer"
        interval: new Date(0).setUTCSeconds(1)                     // 1000 ms; no token for a 1 s tick
        repeat: true
        running: talk.listening && talk.counting
        onTriggered: talk.ticks += 1
    }
    Rectangle {
        objectName: "talkHalo"
        readonly property real spread: talk.t.space_4 + (talk.still ? 0 : talk.level * talk.t.space_4)
        visible: talk.listening
        x: talkFace.x - spread
        y: talkFace.y - spread
        width: talkFace.width + 2 * spread
        height: talkFace.height + 2 * spread
        radius: talk.t.radius_control + spread
        color: talk.t.color_accent_line
    }
    Rectangle {
        id: talkFace
        objectName: "talkFace"
        anchors.centerIn: parent
        width: talk.faceWidth
        height: talk.t.space_40
        radius: talk.t.radius_12
        color: talk.listening ? talk.t.color_accent_surface : "transparent"   // the microphone state: never animated
        border.width: talk.listening ? 1 : 0
        border.color: talk.t.color_accent
        Rectangle {                                                // MOTIONBTN1: hover and press, inside the border;
            // never over the listening colour. fade.enabled is read first: when it goes off, the end colour is written at once
            anchors.fill: parent
            anchors.margins: parent.border.width
            radius: parent.radius - parent.border.width
            visible: !talk.listening
            color: fade.enabled, pointer.pressed ? Theme.pressed : pointer.containsMouse ? Theme.hover : "transparent"
            Behavior on color { id: fade; enabled: talk.moves && !talk.listening; ColorAnimation { objectName: "talkTintMotion"; duration: talk.motionMs; easing.type: Easing.BezierSpline; easing.bezierCurve: talk.motionCurve } }
        }
    }
    Row {
        id: row
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.verticalCenter: parent.verticalCenter
        spacing: talk.t.space_6
        Shape {                                                    // the mic outline (frame 5): a vector, no image
            objectName: "talkMic"
            visible: !talk.listening
            anchors.verticalCenter: parent.verticalCenter
            width: talk.t.size_glyph
            height: width
            scale: talk.t.space_22 / talk.t.size_glyph                 // the 18 px path drawn at 22 px
            ShapePath {
                strokeColor: !talk.enabled ? talk.t.color_disabled_glyph
                             : pointer.containsMouse ? Theme.ink : Theme.secondary
                strokeWidth: talk.t.ring_outer_w
                fillColor: "transparent"
                capStyle: ShapePath.RoundCap
                joinStyle: ShapePath.RoundJoin
                PathSvg { path: "M9 2.5a2.5 2.5 0 0 1 2.5 2.5v3.5a2.5 2.5 0 0 1-5 0V5A2.5 2.5 0 0 1 9 2.5zM4 9a5 5 0 0 0 10 0M9 14v2.5" }
            }
        }
        Rectangle {                                                // the stop square while listening (frame 2)
            objectName: "talkGlyph"
            visible: talk.listening
            anchors.verticalCenter: parent.verticalCenter
            width: talk.t.space_12
            height: width
            radius: talk.t.space_6 / 2                             // 3 px (FACETOKENS1 EK)
            color: talk.t.color_accent
        }
        Text {
            objectName: "talkClock"
            anchors.verticalCenter: parent.verticalCenter
            visible: talk.listening && text !== ""
            text: talk.clock
            textFormat: Text.PlainText
            color: talk.t.color_text2
            font.family: talk.t.type_family_mono
            font.pixelSize: talk.t.type_small_size
            font.weight: Font.Medium
        }
    }
    MouseArea {
        id: pointer
        hoverEnabled: true
        anchors.fill: parent
        onClicked: face.talkToggle("button")
    }
}
