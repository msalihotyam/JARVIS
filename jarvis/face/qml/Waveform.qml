import QtQuick

// FACEBAR1 + FACECILA5: the listening waveform (frame 2: accent bars, up to 32 px). Bars come from face.levels (0-1, newest last);
// with no levels yet, frame 5's static wave shape (rest), also when motion is reduced; a flat line only for live levels
// under reduced motion. Bars are accent at 0.8 opacity. Values outside 0-1 or not numbers are drawn clamped, never trusted.
Item {
    id: wave
    readonly property var t: face.tokens
    readonly property bool still: t.motion_medium === 0
    readonly property real bar: t.space_6 / 2                     // 3 px bars with a 3 px gap
    // frame 5's resting bar heights in px out of 32 (.22 .5 .14 .86 .12 .7 .3 .95), tiled across the row
    readonly property var rest: [t.space_8, t.space_16, t.space_4, t.space_14 * 2, t.space_4, t.space_12 + t.space_10,
                                 t.space_10, t.space_16 * 2 - 2]
    readonly property var shown: {
        var src = face.levels, out = []
        var fit = Math.max(0, Math.floor((width + bar) / (bar * 2)))
        if (!src || typeof src !== "object" || !(src.length > 0)) {   // empty first: the rest shape never moves
            for (var r = 0; r < fit; r++)
                out.push(rest[r % rest.length] / tall)
            return out
        }
        if (still)
            return out
        for (var i = Math.max(0, src.length - fit); i < src.length; i++) {
            var v = Number(src[i])
            out.push(isFinite(v) ? Math.max(0, Math.min(1, v)) : 0)
        }
        return out
    }
    readonly property real tall: t.space_16 * 2                   // 32 px tallest bar (FACETOKENS1 EK)
    implicitHeight: t.space_20 * 2                               // 40 px row (FACETOKENS1 EK)

    Rectangle {
        objectName: "waveFlat"
        visible: wave.shown.length === 0
        anchors.verticalCenter: parent.verticalCenter
        width: parent.width
        height: 2
        radius: 1
        color: wave.t.color_line2
    }
    Row {
        objectName: "waveBars"
        anchors.verticalCenter: parent.verticalCenter
        spacing: wave.bar
        Repeater {
            model: wave.shown
            Rectangle {
                required property var modelData
                anchors.verticalCenter: parent.verticalCenter
                width: wave.bar
                height: Math.max(2, modelData * Math.min(wave.height, wave.tall))
                radius: wave.bar / 2
                color: wave.t.color_accent
                opacity: (2 + 2) / (2 + 2 + 1)                   // 0.8 (FACETOKENS1 EK15)
            }
        }
    }
}
