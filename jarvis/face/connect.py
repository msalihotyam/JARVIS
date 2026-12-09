"""FACECONNECT1: which service the window opens on - remote, local, unpaired or sample data.

choose() only decides; it opens no connection itself. Every factory is injected: the shell passes
net_client.RemoteService for remote and for pairing (PAIRFACTORY1: UnpairedService keeps it from
construction) and its lazy in-process service for local. A keystore refusal or
failure always means "unpaired", never local and never sample; sample data only on the explicit flag.
Nothing here raises.
"""

import jarvis.face.keystore as keystore
import jarvis.face.port as face_port  # alias: pair() keeps the spec's parameter name "port"

MODES = ("remote", "local", "unpaired", "sample", "service_off")


class Choice:
    """service is always a service object (never a Refusal); address is the stored ip for remote, else ""."""

    __slots__ = ("service", "mode", "address")

    def __init__(self, service, mode, address=""):
        self.service, self.mode, self.address = service, mode, address

    def __repr__(self):
        return f"Choice(mode={self.mode!r}, address={self.address!r})"


def _refused(value):
    return type(value) in (keystore.Refusal, face_port.Refusal)


def _reason(value, fallback):
    reason = getattr(value, "reason", None) if _refused(value) else None
    return reason if type(reason) is str else fallback


def _try(call, *args):
    try:
        return call(*args)
    except Exception:  # a hostile store or factory: a refusal, never a raise
        return face_port.Refusal("failed")


def _empty_view():
    return face_port.present([], {"ring": "idle"}, None, "yazili", "reader")


class UnpairedService:
    """The window's service before pairing: an empty view; every command is refused with "unpaired"."""

    def __init__(self, store=None, pair_factory=None, reason="unpaired", on_paired=None):
        self.store = store
        self.reason = reason
        self._pair_factory = pair_factory  # (ip, port) -> object with pair(code, name); never the code
        self._on_paired = on_paired

    def view(self):
        return _empty_view()

    def submit(self, command):
        return face_port.Refusal("unpaired")

    send = submit

    def pair(self, address, port, code, name):
        """device_id once the key and address are saved, else a Refusal; the store is unchanged on failure."""
        server = keystore._check_server(address, port)  # FACEKEY1 rule, before anything is sent
        if server is None:
            return face_port.Refusal("bad_server")
        store = self.store
        if store is None or _refused(store):
            return face_port.Refusal("unpaired")
        factory = self._pair_factory
        if factory is None:
            return face_port.Refusal("unavailable")  # nothing is sent
        answer = _try(lambda: factory(*server).pair(code, name))  # a raise or junk factory: "failed", as unreachable
        if _refused(answer):
            reason = _reason(answer, "unpaired")
            return face_port.Refusal("unpaired" if type(code) is str and code and code in reason else reason)
        if type(answer) is not tuple or len(answer) != 2 or not keystore._valid_key(answer[1]):
            return face_port.Refusal("malformed")
        if _try(store.save, answer[1]) is not None:
            return face_port.Refusal("save_failed")
        if _try(store.save_address, *server) is not None:
            _try(store.clear)  # never leave a key without its address
            return face_port.Refusal("save_failed")
        if self._on_paired is not None:
            _try(self._on_paired)
        return answer[0]


def choose(store, remote_factory, local_factory, sample=False, sample_source=None, on_paired=None,
           pair_factory=None):
    """Choice(service, mode, address); order: sample flag, stored key + address, local, unpaired."""
    if sample is True:  # first, before the store is touched
        service = _try(sample_source) if sample_source is not None else None
        if service is None or _refused(service):
            service = face_port.FakeService([_empty_view()])
        return Choice(service, "sample", "")

    def unpaired(reason):
        service = UnpairedService(None if _refused(store) else store, pair_factory=pair_factory, reason=reason,
                                  on_paired=on_paired)
        return Choice(service, "unpaired", "")

    if store is None or _refused(store):
        return unpaired(_reason(store, "unpaired"))
    key = _try(lambda: store.load())
    if type(key) is keystore.DeviceKey:
        secret = _try(key.reveal)
        if not keystore._valid_key(secret):
            return unpaired("key unreadable")
        address = _try(lambda: store.load_address())
        server = keystore._check_server(*address) if type(address) is tuple and len(address) == 2 else None
        if server is None:
            return unpaired(_reason(address, "address refused"))
        service = _try(remote_factory, server[0], server[1], secret)  # builds only; no network here
        if service is None or _refused(service):
            return unpaired(_reason(service, "unavailable"))
        return Choice(service, "remote", server[0])
    if _reason(key, "key unreadable") != "no key":
        return unpaired(_reason(key, "key unreadable"))
    service = _try(local_factory)
    if service is None or _refused(service):
        return unpaired(_reason(service, "unavailable"))  # a local "busy" keeps its reason for the shell
    if type(service) is ServiceOffService:  # LOCALOFF1: no key and no running service
        return Choice(service, "service_off", "127.0.0.1")
    return Choice(service, "local", "")


class ServiceOffService:
    """LOCALOFF1: the window's service while no key exists and no service runs. Every call reads
    exactly like a loopback service that does not answer, so the link stays unreachable."""

    def view(self, *_):
        return face_port.Refusal("unreachable")

    def send(self, *_):
        return face_port.Refusal("unreachable")
