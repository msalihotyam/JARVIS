"""FLAKE12: ask a QML object for a property or its class without leaving a QMetaObject wrapper behind.

`o.metaObject()` on a QML object makes a Python wrapper that outlives the object. A window made later at that address
comes back from QML as that wrapper, a QMetaObject without setProperty, and a test is red by chance.
"""
import sys
from collections.abc import Iterator
from contextlib import contextmanager

from PySide6.QtCore import QMetaMethod, QMetaObject, QObject
from PySide6.QtQml import QQmlProperty
from shiboken6 import getAllValidWrappers, getCppPointer, invalidate


def _owned() -> set[int]:
    """The ids of the staticMetaObject wrappers of all Python types: they live as long as the process."""
    types, todo = set(), [object]
    while todo:
        kind = todo.pop()
        if kind not in types:
            types.add(kind)
            todo.extend(type.__subclasses__(kind))
    return {id(vars(kind).get("staticMetaObject")) for kind in types}


def loose_metaobjects() -> list[str]:
    """Addresses of the live QMetaObject wrappers that no Python type owns.

    FLAKE10FIX: a type's own staticMetaObject lives as long as the process; any other one can outlive the QML type
    it describes, and then a new window at that address may come back as a QMetaObject. Its class name is not read
    here: of a freed QML type it is freed memory (className() raised UnicodeDecodeError)."""
    owned = _owned()
    return [hex(getCppPointer(w)[0]) for w in getAllValidWrappers()
            if isinstance(w, QMetaObject) and id(w) not in owned]


def has_property(obj: QObject, name: str) -> bool:
    """True when the object has this property, also one that is null or undefined; it takes no metaObject()."""
    return QQmlProperty(obj, name).isProperty()


def _kept(obj: QObject, meta: QMetaObject, name: str) -> bool:
    """True for the staticMetaObject of a Python type, which the whole process uses.

    FLAKE13: _owned() asks every type of the process, 0.8 ms; a walk over a window asks for every item. The owner can
    only be a type of the object itself or, when its wrapper is older than the import, a PySide6 type of that name."""
    kinds = [*type(obj).__mro__, *(vars(module).get(name) for key, module in list(sys.modules.items())
                                   if key.startswith("PySide6.") and module is not None)]
    return any(vars(kind).get("staticMetaObject") is meta for kind in kinds if isinstance(kind, type))


@contextmanager
def _meta(obj: QObject) -> Iterator[QMetaObject]:
    """The QMetaObject of the object; its wrapper is invalid after the block, unless a Python type owns it."""
    meta = obj.metaObject()
    name = meta.className()
    try:
        yield meta
    finally:
        if not _kept(obj, meta, name):
            invalidate(meta)


def class_name(obj: QObject) -> str:
    """The class name Qt gives the object (Name_QMLTYPE_3 for a QML file)."""
    with _meta(obj) as meta:  # inherits() only answers for a name one already knows
        return meta.className()


def has_method(obj: QObject, signature: str) -> bool:
    """True when the object has this method, written as Qt does: "selectAll()"."""
    with _meta(obj) as meta:
        return meta.indexOfMethod(signature) >= 0


def properties(obj: QObject) -> list[tuple[str, str]]:
    """Name and type name of every property, in Qt's order."""
    with _meta(obj) as meta:
        return [(meta.property(i).name(), meta.property(i).typeName()) for i in range(meta.propertyCount())]


def notify_signal(obj: QObject, name: str) -> QMetaMethod:
    """The signal that tells a change of this property, for QObject.connect."""
    with _meta(obj) as meta:
        return meta.property(meta.indexOfProperty(name)).notifySignal()


def invoke(obj: QObject, name: str) -> bool:
    """Call a QML function or slot that takes nothing; invokeMethod is static and needs no metaObject()."""
    return QMetaObject.invokeMethod(obj, name)
