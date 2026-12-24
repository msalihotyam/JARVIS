// MOTIONBASE1: one item comes in. play() draws `target` from (fromOpacity, fromScale, dx, dy) to
// opacity 1, scale 1, shift 0; Leave.qml is the same engine for going out.
// - The caller changes its state first and then calls play(); nothing ever waits for `running`.
// - It writes only opacity, scale and one Translate of the target, so the target must not bind its
//   own opacity or scale.
// - A second helper on the same target takes over from the picture as it is (a reversal has no jump).
// - No motion, and the end state at once: `off`, a zero token, a window with reducedMotion, a hidden or
//   minimised window.
import QtQuick
import JarvisFace 1.0

QtObject {
    id: self

    property Item target: null
    property real dx: 0
    property real dy: 0
    property real fromOpacity: 0
    property real fromScale: 1
    property bool leaving: false                       // set by Leave.qml only
    property bool off: false                           // the caller's input only: it stops motion, never allows it
    property bool quick: false                         // MOTIONMSG1: a small thing that comes and goes (hover): motion_fast, one curve
    readonly property bool running: active

    readonly property var ms: !allowed ? 0 : quick ? Theme.motionFast : leaving ? Theme.motionOut : Theme.motionMedium
    readonly property var win: target ? target.Window.window : null
    // The one guard. A window that does not say reducedMotion: false gets no motion (fail-closed), and
    // there Theme is not read at all, so a view alone in a plain window needs no full token set.
    readonly property bool allowed: !!win && win.reducedMotion === false
    readonly property bool noMotion: off || !(ms > 0)
    readonly property bool still: noMotion || !win || !win.visible || win.visibility === Window.Minimized
    property bool active: false
    property real progress: 0
    property Item item: null                           // the target of this run, also after `target` changed
    property Translate shift: null
    property var start: null                           // [opacity, scale, x, y] at progress 0
    property var end: null                             // the same at progress 1

    // MOTIONCARD1: the arrival of one record. The item plays by itself when it is made or gets another
    // `once`, and only the first time this window shows that key: a rebuilt item stands still. "" = never.
    property string once: ""

    readonly property Component shiftMaker: Component {
        Translate {
            objectName: "motionShift"
            property var owner: null
        }
    }
    readonly property NumberAnimation run: NumberAnimation {
        target: self
        property: "progress"
        from: 0
        to: 1
        duration: self.ms > 0 ? self.ms : 0
        easing.type: Easing.BezierSpline
        easing.bezierCurve: !self.allowed ? [] : self.leaving && !self.quick ? Theme.curveOut : Theme.curveIn
        onFinished: self.settle()
    }

    function shiftOf(it) {
        for (let i = 0; i < it.transform.length; i++)
            if (it.transform[i].objectName === "motionShift")
                return it.transform[i]
        const made = shiftMaker.createObject(it)
        it.transform.push(made)
        return made
    }

    function draw(v) {
        if (!item || !shift)                           // the target was destroyed during the run
            return
        item.opacity = v[0]
        item.scale = v[1]
        shift.x = v[2]
        shift.y = v[3]
    }

    function play() {
        if (active || !target)
            return
        const rest = [1, 1, 0, 0], far = [fromOpacity, fromScale, dx, dy]
        item = target
        shift = shiftOf(item)
        const other = shift.owner
        start = other ? [item.opacity, item.scale, shift.x, shift.y] : leaving ? rest : far
        end = leaving ? far : rest
        shift.owner = self
        active = true
        if (other)
            other.release()
        if (still) {
            settle()
            return
        }
        progress = 0
        draw(start)
        run.start()
    }

    // The key is claimed before the picture moves, also with reduced motion: it is never played later.
    function arriveOnce() {
        if (once === "" || !win || win.reducedMotion === undefined || !Theme.claimArrival(once))
            return
        play()
    }

    // The end state now: the picture is whole again and nothing runs.
    function settle() {
        draw([1, 1, 0, 0])
        if (shift)
            shift.owner = null
        release()
    }

    // Stop without touching the picture: the other helper goes on from it.
    function release() {
        run.stop()
        item = null
        shift = null
        active = false
    }

    onProgressChanged: draw(start.map((a, i) => a + (end[i] - a) * progress))
    onStillChanged: if (still) settle()
    onTargetChanged: settle()
    onOnceChanged: {                                   // while the item is made it has no window: see below
        settle()                                       // another record: the arrival of the old one is over
        arriveOnce()
    }
    Component.onCompleted: arriveOnce()
    Component.onDestruction: settle()
}
