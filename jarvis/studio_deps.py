"""Probe for the optional document libraries (pyproject extra "studio") and Qt PDF.

Only importlib.util.find_spec is used: the studio libraries are not imported and nothing is
installed or run; find_spec of a PySide6 submodule does import the PySide6 parent package.
A producer asks require(kind) and refuses with a typed reason when the library is missing.
"""

import importlib.util
from dataclasses import dataclass

# kind -> module that must be findable
MODULES = {
    "docx": "docx",
    "xlsx": "openpyxl",
    "pptx": "pptx",
    "pdf_write": "PySide6.QtGui",
    "pdf_view": "PySide6.QtPdf",
}

# these libraries are packages: a single docx.py / openpyxl.py / pptx.py file is not them
PACKAGES = frozenset({"docx", "openpyxl", "pptx"})

STUDIO_MISSING = "studio kurulu değil"
PDF_VIEW_MISSING = "pdf görüntüleyici yok"
PDF_WRITE_MISSING = "pdf yazıcı yok"
BAD_KIND = "bad_kind"

_MISSING = {
    "docx": STUDIO_MISSING,
    "xlsx": STUDIO_MISSING,
    "pptx": STUDIO_MISSING,
    "pdf_write": PDF_WRITE_MISSING,
    "pdf_view": PDF_VIEW_MISSING,
}


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class Probe:
    docx: bool
    xlsx: bool
    pptx: bool
    pdf_write: bool
    pdf_view: bool


def _present(module):
    try:
        spec = importlib.util.find_spec(module)
        # no origin or no loader = namespace package (e.g. an empty "docx" folder on sys.path), not the library
        if spec is None or not spec.origin or spec.loader is None:
            return False
        return module not in PACKAGES or bool(spec.submodule_search_locations)
    except Exception:  # ImportError/ValueError, a broken parent package or an odd spec: counts as missing
        return False


def probe():
    """Which of docx/xlsx/pptx/pdf_write/pdf_view are available right now."""
    return Probe(**{kind: _present(module) for kind, module in MODULES.items()})


def require(kind):
    """None when kind is available, else Refused(reason). Never raises."""
    if not isinstance(kind, str) or kind not in MODULES:
        return Refused(BAD_KIND)
    return None if _present(MODULES[kind]) else Refused(_MISSING[kind])
