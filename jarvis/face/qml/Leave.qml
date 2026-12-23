// MOTIONBASE1: one item goes out, with the shorter time and the out curve. The inputs are those of
// Arrive.qml; here (fromOpacity, fromScale, dx, dy) is the far end the item goes to.
// The caller keeps the item on screen with `visible: open || leave.running`. When the run ends the item
// is whole again (1, 1, 0) in the same turn in which `running` turns false, so nothing half visible stays.
import QtQuick

Arrive {
    leaving: true
}
