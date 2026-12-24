// ASTRA1AR: the Astra dark palette as one singleton. Every value is read from face.tokens
// (jarvis/face/tokens.py); this file holds no colour of its own.
// ASTRA1B: sans and mono pick the first installed family of the token fallback order
// (tokens.FAMILY_ORDER, mirrored by tokens.pick_family); no font file is bundled.
pragma Singleton
import QtQuick

QtObject {
    // MOTIONCARD1: the keys of what has already arrived in this window. True only for the first caller of a key.
    readonly property var arrivals: ({})
    function claimArrival(key) {
        if (arrivals[key] === true)
            return false
        arrivals[key] = true
        return true
    }

    readonly property color canvas: face.tokens.color_canvas
    readonly property color side: face.tokens.color_side
    readonly property color panel: face.tokens.color_panel
    readonly property color field: face.tokens.color_field
    readonly property color float: face.tokens.color_float
    readonly property color inset: face.tokens.color_inset
    readonly property color bubble: face.tokens.color_bubble
    readonly property color selected: face.tokens.color_selected
    readonly property color hover: face.tokens.color_hover
    readonly property color pressed: face.tokens.color_pressed
    readonly property color line: face.tokens.color_line
    readonly property color border: face.tokens.color_border
    readonly property color rim: face.tokens.color_rim
    readonly property color ink: face.tokens.color_ink
    readonly property color body: face.tokens.color_body
    readonly property color secondary: face.tokens.color_secondary
    readonly property color muted: face.tokens.color_muted
    readonly property color accent: face.tokens.color_accent
    readonly property color focus: face.tokens.color_focus
    readonly property color violet: face.tokens.color_violet
    readonly property color ice: face.tokens.color_ice
    readonly property color spark: face.tokens.color_spark
    readonly property color action: face.tokens.color_action
    readonly property color overAction: face.tokens.color_over_action
    readonly property color downAction: face.tokens.color_down_action
    readonly property color actionInk: face.tokens.color_on_action
    readonly property color success: face.tokens.color_success
    readonly property color warning: face.tokens.color_warning
    readonly property color danger: face.tokens.color_danger
    readonly property color warnBg: face.tokens.color_warn_bg
    readonly property color dangerBg: face.tokens.color_danger_bg
    readonly property color grid: face.tokens.color_grid
    readonly property color data: face.tokens.color_data
    readonly property color point: face.tokens.color_point
    readonly property color chartFill: face.tokens.color_chart_fill
    readonly property color disabled: face.tokens.color_disabled
    readonly property color dimSurface: face.tokens.color_dim_surface
    readonly property color scroll: face.tokens.color_scroll
    readonly property color doneNode: face.tokens.color_done_node
    readonly property color diffPlus: face.tokens.color_diff_plus
    readonly property color approved: face.tokens.color_approved
    // MOTIONBASE1: the names Arrive and Leave read. var, not int: a missing token stays undefined = no motion.
    readonly property var motionFast: face.tokens.motion_fast        // MOTIONMSG1: the `quick` time of the helpers
    readonly property var motionMedium: face.tokens.motion_medium
    readonly property var motionOut: face.tokens.motion_out
    readonly property var curveIn: [face.tokens.motion_curve_x1, face.tokens.motion_curve_y1,
        face.tokens.motion_curve_x2, face.tokens.motion_curve_y2, 1, 1]
    readonly property var curveOut: [face.tokens.motion_out_x1, face.tokens.motion_out_y1,
        face.tokens.motion_out_x2, face.tokens.motion_out_y2, 1, 1]
    readonly property var families: Qt.fontFamilies()
    readonly property string sans: families.includes(face.tokens.type_family_sans)
        ? face.tokens.type_family_sans : face.tokens.type_family_sans_fallback
    readonly property string mono: families.includes(face.tokens.type_family_mono)
        ? face.tokens.type_family_mono
        : families.includes(face.tokens.type_family_mono_fallback)
            ? face.tokens.type_family_mono_fallback : face.tokens.type_family_mono_fallback_2
}
