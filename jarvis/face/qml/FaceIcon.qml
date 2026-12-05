import QtQuick
import QtQuick.Shapes

// FACECILA2: a canvas line glyph (20 unit viewBox, stroke 1.5, round caps). An unknown name draws nothing.
Item {
    id: icon
    property string name
    property int size
    property color color
    readonly property var t: face.tokens
    readonly property var paths: ({
        "full": "M7 3H3v4M13 3h4v4M7 17H3v-4M13 17h4v-4",
        "restore": "M3 7h4V3M17 7h-4V3M3 13h4v4M17 13h-4v4",
        "ring": "M3.5 10a6.5 6.5 0 1 0 13 0a6.5 6.5 0 1 0 -13 0M8 10a2 2 0 1 0 4 0a2 2 0 1 0 -4 0"
    })
    readonly property string path: Object.prototype.hasOwnProperty.call(paths, name) ? paths[name] : ""
    width: size
    height: size

    Shape {
        visible: icon.path !== ""
        width: icon.t.space_20                  // the canvas viewBox is 20 units wide
        height: icon.t.space_20
        transformOrigin: Item.TopLeft
        scale: icon.size / icon.t.space_20
        ShapePath {
            strokeColor: icon.color
            fillColor: "transparent"
            strokeWidth: icon.t.ring_outer_w    // = the canvas stroke-width 1.5
            capStyle: ShapePath.RoundCap
            joinStyle: ShapePath.RoundJoin
            PathSvg { path: icon.path }
        }
    }
}
