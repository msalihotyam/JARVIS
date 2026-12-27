"""Pure state transitions for the remote window's pairing form."""

from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address, IPv4Network

from jarvis.face.port import clean


@dataclass(frozen=True, slots=True, repr=False)
class Form:
    address: str = ""
    port: str = "48117"
    code: str = ""
    name: str = ""
    status: str = "idle"
    message: str = ""
    errors: dict[str, str] = field(default_factory=dict)
    can_submit: bool = False

    def __repr__(self):
        return "Form(code=<hidden>)"


@dataclass(frozen=True, slots=True)
class Edit:
    field: str
    text: str


@dataclass(frozen=True, slots=True)
class Submit:
    pass


@dataclass(frozen=True, slots=True)
class Result:
    outcome: str


@dataclass(frozen=True, slots=True)
class Reset:
    pass


@dataclass(frozen=True, slots=True, repr=False)
class Pair:
    address: str
    port: int
    code: str
    name: str

    def __repr__(self):
        return "Pair(code=<hidden>)"


_NETWORKS = (IPv4Network("100.64.0.0/10"), IPv4Network("127.0.0.0/8"))
_RESULT_MESSAGES = {
    "ok": "Eşleşti",
    "unpaired": "Kod yanlış ya da süresi dolmuş. Predator'dan yeni kod al.",
    "unreachable": "Predator'a ulaşılamıyor. Tailscale açık mı?",
    "wire_version": "Sürüm uyuşmuyor. Bu bilgisayardaki paketi güncelle.",
}
_LOCKED, _MAX_MINUTES = "locked:", 24 * 60  # NITROONCE1: "locked:<minutes>", this address has to wait


def _result_message(outcome):
    minutes = outcome[len(_LOCKED):] if outcome.startswith(_LOCKED) else ""
    if minutes.isascii() and minutes.isdigit() and len(minutes) <= 4 and 1 <= int(minutes) <= _MAX_MINUTES:
        return f"Çok fazla deneme oldu. {int(minutes)} dakika bekle, sonra yeniden dene."
    return _RESULT_MESSAGES.get(outcome, "Eşleştirilemedi.")


def _address(text):
    if len(text) <= 15:
        try:
            address = IPv4Address(text)
        except ValueError:
            return None
        if any(address in network for network in _NETWORKS):
            return text
    return None


def _port(text):
    if text.isascii() and text.isdecimal():
        significant = text.lstrip("0")
        if 4 <= len(significant) <= 5:
            number = int(significant)
            if 1024 <= number <= 65535:
                return number
    return None


def _code(text):
    digits = text.replace(" ", "").replace("-", "")
    if len(digits) == 8 and digits.isascii() and digits.isdecimal():
        return digits
    return None


def _name(text):
    name = clean(text).strip()
    return name if 1 <= len(name) <= 40 else None


_FIELDS = {
    "address": (_address, "Predator'ın Tailscale adresini yaz (100. ile başlar)"),
    "port": (_port, "Port 1024 ile 65535 arasında olmalı"),
    "code": (_code, "Kod 8 haneli"),
    "name": (_name, "Bu bilgisayara bir ad ver"),
}


def _validated(form):
    values = {}
    errors = {}
    for key, (parse, message) in _FIELDS.items():
        raw = getattr(form, key)
        if type(raw) is str and raw == "":
            continue
        value = parse(raw) if type(raw) is str else None
        if value is None:
            errors[key] = message
        else:
            values[key] = value
    return values, errors


def start() -> Form:
    return Form()


def step(form: Form, event: object) -> tuple[Form, tuple[Pair, ...]]:
    """Apply one event and return any request the caller should perform."""
    if type(form) is not Form or type(getattr(form, "status", None)) is not str:
        return form, ()
    event_type = type(event)
    if event_type is Reset:
        return start(), ()
    if event_type is Edit and form.status != "sending":
        key = getattr(event, "field", None)
        text = getattr(event, "text", None)
        if type(key) is str and key in _FIELDS and type(text) is str:
            edited = replace(form, **{key: text})
            values, errors = _validated(edited)
            can_submit = form.status in ("idle", "failed") and len(values) == len(_FIELDS)
            return replace(edited, errors=errors, can_submit=can_submit), ()
    if event_type is Submit and form.status in ("idle", "failed") and form.can_submit is True:
        values, _ = _validated(form)
        if len(values) == len(_FIELDS):
            sending = replace(form, status="sending", message="Eşleştiriliyor…", can_submit=False)
            return sending, (Pair(**values),)
    if event_type is Result and form.status == "sending":
        outcome = getattr(event, "outcome", None)
        if type(outcome) is str:
            status = "done" if outcome == "ok" else "failed"
            message = _result_message(outcome)
            return replace(form, status=status, code="", message=message, can_submit=False), ()
    return form, ()
