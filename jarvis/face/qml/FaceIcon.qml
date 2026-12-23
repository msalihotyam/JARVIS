import QtQuick
import QtQuick.Shapes

// FACECILA2: a canvas line glyph (20 unit viewBox, stroke 1.5, round caps). An unknown name draws nothing.
Item {
    id: icon
    property string name
    property int size
    property color color
    readonly property var t: typeof face !== "undefined" && face && face.tokens ? face.tokens : ({})
    readonly property var paths: ({
        // FACECILA4: the Main frame's 16 unit reply glyphs; a caller draws them at size space_20 (scale 1) in a 16 px box
        "copy": "M7 5.5h5a1.5 1.5 0 0 1 1.5 1.5v5a1.5 1.5 0 0 1 -1.5 1.5h-5a1.5 1.5 0 0 1 -1.5 -1.5v-5a1.5 1.5 0 0 1 1.5 -1.5zM10.5 5.5v-2a1 1 0 0 0 -1 -1h-6a1 1 0 0 0 -1 1v6a1 1 0 0 0 1 1h2",
        "collapse": "M4 10l4-4 4 4",
        "expand": "M4 6l4 4 4-4",                       // FACECILA4B EK2: the down chevron; Daralt turns it 180°
        "readAloud": "M2.5 6v4h2.5l3.5 3V3L5 6H2.5zM11 6a3 3 0 0 1 0 4M12.8 4a6 6 0 0 1 0 8",
        "full": "M7 3H3v4M13 3h4v4M7 17H3v-4M13 17h4v-4",
        "restore": "M3 7h4V3M17 7h-4V3M3 13h4v4M17 13h-4v4",
        "ring": "M3.5 10a6.5 6.5 0 1 0 13 0a6.5 6.5 0 1 0 -13 0M8 10a2 2 0 1 0 4 0a2 2 0 1 0 -4 0",
        "plus": "M10 4.5v11M4.5 10h11",
        "restart": "M15.5 10a5.5 5.5 0 1 1-1.7-4M14.5 2.8v3.4h-3.4",
        "power": "M10 3.5v6M6.5 5.5a6.5 6.5 0 1 0 7 0",
        "close": "M5.5 5.5l9 9M14.5 5.5l-9 9"
    })
    readonly property string path: Object.prototype.hasOwnProperty.call(paths, name) ? paths[name] : ""
    width: size
    height: size

    Shape {
        visible: icon.path !== ""
        width: icon.t.space_20 || 0             // the canvas viewBox is 20 units wide
        height: icon.t.space_20 || 0
        transformOrigin: Item.TopLeft
        scale: icon.t.space_20 ? icon.size / icon.t.space_20 : 0
        ShapePath {
            strokeColor: icon.color
            fillColor: "transparent"
            strokeWidth: icon.t.ring_outer_w || 0 // = the canvas stroke-width 1.5
            capStyle: ShapePath.RoundCap
            joinStyle: ShapePath.RoundJoin
            PathSvg { path: icon.path }
        }
    }
}
