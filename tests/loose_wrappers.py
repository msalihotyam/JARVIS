"""FLAKE12: ask a QML object for a property or its class without leaving a QMetaObject wrapper behind.

`o.metaObject()` on a QML object makes a Python wrapper that outlives the object. A window made later at that address
comes back from QML as that wrapper, a QMetaObject without setProperty, and a test is red by chance.
"""
from PySide6.QtCore import QMetaObject, QObject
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


def class_name(obj: QObject) -> str:
    """The class name Qt gives the object (Name_QMLTYPE_3 for a QML file)."""
    meta = obj.metaObject()  # inherits() only answers for a name one already knows
    name = meta.className()
    if id(meta) not in _owned():  # a type's own one is used by the whole process
        invalidate(meta)
    return name
