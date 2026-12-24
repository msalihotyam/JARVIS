"""UIGC1: Python's cyclic collector runs on the UI thread only.

A dropped FaceView is a reference cycle that owns QTimers. Automatic collection runs on whichever thread allocates; on
a pool worker Qt cannot stop those timers, and the next WM_TIMER reaches freed memory (0xC0000005).
"""
from __future__ import annotations

import functools
import gc

from PySide6.QtCore import QCoreApplication, QTimer

TICK_MS = 500   # a look costs two counter reads; garbage waits at most this long
_installed = None   # (timer, automatic collection was on) while installed


def due():
    """The generation automatic collection would take now, or None. The same rule as CPython, less one refinement:
    shortcut: a full collection is not put off while few objects are new, add that if a pause is ever measured."""
    counts, limits = gc.get_count(), gc.get_threshold()
    if not limits[0] or counts[0] <= limits[0]:   # threshold 0 means: never collect
        return None
    return max(generation for generation in range(3) if counts[generation] > limits[generation])


def tick() -> None:
    generation = due()
    if generation is not None:
        gc.collect(generation)


def _on_qt_side(timer) -> bool:
    """What shiboken6.isValid() says, without that import: a call on a wrapper whose C++ half is gone raises."""
    try:
        QTimer.isActive(timer)
    except RuntimeError:
        return False
    return True


def _timers():
    """Every QTimer Qt still has; the wrapper of a deleted one has nothing left that a worker could destroy.
    By type(): isinstance() asks the object, and an expired weakref.proxy raises then."""
    return [found for found in gc.get_objects() if issubclass(type(found), QTimer) and _on_qt_side(found)]


def install(app) -> None:
    """Call on the UI thread. A second call changes nothing, so uninstall() still knows the first state."""
    global _installed
    if _installed is not None or not isinstance(app, QCoreApplication):   # a stub has no event loop to collect in
        return
    timer = QTimer()
    timer.timeout.connect(tick)
    timer.start(TICK_MS)
    for found in _timers():   # a mark on the object, not its id(): a later timer can get the id of a dead one
        found.before_ui_gc = True
    _installed = timer, gc.isenabled()
    gc.disable()


def uninstall() -> None:
    """Call on the UI thread. Frees what is dropped here first: automatic collection may then run on any thread.
    A view made since install() that something still holds (a pool task) outlives that; collection then stays off, or a
    worker could destroy it later. Timers from before install() do not count: they already lived with collection on.
    shortcut: nobody turns it on again, the process is ending; add that if one ever lives on."""
    global _installed
    if _installed is None:
        return
    (timer, was_on), _installed = _installed, None
    timer.stop()
    gc.collect()
    if was_on and all(hasattr(found, "before_ui_gc") for found in _timers()):
        gc.enable()


def uninstalled_after(run):
    """run() installs; uninstall() follows on every way out, an exception included."""
    @functools.wraps(run)
    def wrapper(*args, **kwargs):
        try:
            return run(*args, **kwargs)
        finally:
            uninstall()
    return wrapper
