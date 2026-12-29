import QtQuick

// Smoothed RMS history from face.levels, newest on the right. Missing samples are silence.
Item {
    id: wave
    readonly property var t: face.tokens
    readonly property bool still: t.motion_medium === 0
    readonly property int count: t.space_24
    readonly property var levels: still ? null : face.levels   // one read for all bars: no Python call inside a bar's height
    readonly property real bar: t.space_10 / (2 * 2)
    readonly property real gap: t.space_2
    readonly property real floorHeight: t.space_6 / 2
    readonly property real tall: t.space_28 + t.space_2
    implicitHeight: tall
    implicitWidth: count * bar + (count - 1) * gap

    function barHeight(index) {
        if (still)
            return t.space_12
        var src = levels
        var offset = src && typeof src === "object" ? src.length - count + index : -1
        var rms = offset >= 0 ? Number(src[offset]) : 0
        // Astra 06: gain 6, noise floor 0.002 and exponent 0.66.
        var gain = 2 + 2 + 2
        var ten = 2 * (2 + 2 + 1)
        var noise = 2 / (ten * ten * ten)
        var exponent = (gain * ten + gain) / (ten * ten)
        var level = isFinite(rms) ? Math.max(0, rms - noise) : 0
        return Math.max(floorHeight, tall * Math.min(1, Math.pow(gain * level, exponent)))
    }

    Rectangle {
        objectName: "waveFlat"
        visible: bars.count === 0
        anchors.verticalCenter: parent.verticalCenter
        width: parent.width
        height: wave.t.space_2
        radius: 1
        color: wave.t.color_line2
    }
    Row {
        objectName: "waveBars"
        anchors.verticalCenter: parent.verticalCenter
        spacing: wave.gap
        Repeater {
            id: bars
            model: wave.count
            Rectangle {
                required property int index
                anchors.verticalCenter: parent.verticalCenter
                width: wave.bar
                height: wave.barHeight(index)
                radius: wave.bar / 2
                color: wave.t.color_accent
                opacity: (2 + 2) / (2 + 2 + 1)
            }
        }
    }
}
