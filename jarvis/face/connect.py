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
RESTORE_TRIES = 3  # NITROWORD1FIX2: the old address is or key is put back up to this often after a refused write
TIE_FILE = "pair.old"  # NITROWORD1FIX2: the replaced key and the address it belongs to, protected like the key
MARK_FILE = "pair.refused"  # PK5NET1: how often the server refused the stored key, without the key; protected too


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


def _tie(store):
    """NITROWORD1FIX2: (key, address) of the last pairing over a stored key, None without one, else a Refusal."""
    path = _try(lambda: store._place(TIE_FILE, False))
    if type(path) is keystore.Refusal:
        return path
    if type(path) is not str:
        return None  # a store without files
    try:
        with open(path, "rb") as file:
            blob = file.read(keystore.KEY_BLOB_CAP + 1)
        if not blob:
            return None
        key, ip, port = store._unprotect(blob).decode("ascii").split(" ")
        server = keystore._check_server(ip, int(port))
    except FileNotFoundError:
        return None
    except Exception:  # there is one, but it cannot be read: never guess whose address is stored
        return keystore.Refusal("address unreadable")
    return (key, server) if keystore._valid_key(key) and server else keystore.Refusal("address unreadable")


def _tie_down(store, key, server):
    """None once the tie of key and server is on the disk; the key is never in the file as plain text."""
    plain = key.encode("ascii")
    blob = store._protect(b"%s %s %d" % (plain, server[0].encode("ascii"), server[1]))
    if type(blob) is not bytes or not blob or len(blob) > keystore.KEY_BLOB_CAP or plain in blob:
        return keystore.Refusal("protect failed")
    return store._write(TIE_FILE, blob)


def _mark_of(store):
    """PK5NET1: the kept mark of a refused key, "" without one, None when there may be one that cannot be read."""
    try:
        with open(store._place(MARK_FILE, False), "rb") as file:
            blob = file.read(keystore.KEY_BLOB_CAP + 1)
        return store._unprotect(blob).decode("ascii") if blob else ""
    except FileNotFoundError:
        return ""
    except Exception:  # the service counts from the start, and empties it once the key is accepted
        return None


def _keep_mark(store, mark):
    """None once the mark is on the disk; "" empties the file."""
    blob = store._protect(mark.encode("ascii")) if mark else b""
    if type(blob) is not bytes or bool(blob) != bool(mark) or len(blob) > keystore.KEY_BLOB_CAP:
        return keystore.Refusal("protect failed")
    return store._write(MARK_FILE, blob)


def _put_back(store, write, old, address):
    """PK5NET1: the pair stored before, else none; write puts the key back, last and never without its address."""
    for _ in range(RESTORE_TRIES):
        if _try(store.clear) is not None:
            continue  # the new key may still be there: the old address never goes beside it
        if type(address) is tuple and _try(store.save_address, *address) is None \
                and _try(lambda: write(old.reveal())) is None:
            return
    _try(store.clear)


def _address_of(store, key):
    """The address key belongs to, else a Refusal. The tie is read last: it is written before the address changes."""
    address = _try(lambda: store.load_address())
    tie = _tie(store)
    if _refused(tie):
        return tie
    if tie is not None and tie[0] == key:
        return tie[1]  # a pairing with another address was cut before its key was saved
    server = keystore._check_server(*address) if type(address) is tuple and len(address) == 2 else None
    return keystore.Refusal(_reason(address, "address refused")) if server is None else server


def _empty_view():
    return face_port.present([], {"ring": "idle"}, None, "yazili", "reader")


class UnpairedService:
    """The window's service before pairing: an empty view; every command is refused with "unpaired"."""

    def __init__(self, store=None, pair_factory=None, reason="unpaired", on_paired=None, over=None):
        self.store = store
        self.reason = reason
        self._pair_factory = pair_factory  # (ip, port) -> object with pair(code, name); never the code
        self._on_paired = on_paired
        self._over = over  # (key, server) once saved; set only where a stored key is being replaced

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
        over = self._over is not None
        old = _try(store.load) if over else None
        secret = _try(old.reveal) if type(old) is keystore.DeviceKey else None
        here = _address_of(store, secret) if keystore._valid_key(secret) else None
        if over and type(here) is not tuple:
            return face_port.Refusal("save_failed")  # nothing is sent: a pair that cannot be read cannot be kept
        answer = _try(lambda: factory(*server).pair(code, name))  # a raise or junk factory: "failed", as unreachable
        if _refused(answer):
            reason = _reason(answer, "unpaired")
            return face_port.Refusal("unpaired" if type(code) is str and code and code in reason else reason)
        if type(answer) is not tuple or len(answer) != 2 or not keystore._valid_key(answer[1]):
            return face_port.Refusal("malformed")
        write = store.save
        if over:
            # NITROWORD1FIX2: tie, address, key. A cut before the key leaves the old key, which the tie keeps at its
            # own address; the tie stays afterwards, so a start that read the old key just before still finds it
            if _try(_tie_down, store, secret, here) is not None:
                return face_port.Refusal("save_failed")
            if _try(store.save_address, *server) is not None and _try(store.load_address) != server:
                return face_port.Refusal("save_failed")
            if _try(write, answer[1]) is not None:
                any(_try(store.save_address, *here) is None for _ in range(RESTORE_TRIES))
                return face_port.Refusal("save_failed")
        else:
            old, kept = _try(store.load), _try(store.load_address)
            if _try(write, answer[1]) is not None:
                return face_port.Refusal("save_failed")
            if _try(store.save_address, *server) is not None:
                # NITROWORD1FIX: a readable old key goes back
                if type(old) is not keystore.DeviceKey or all(
                        _try(lambda: write(old.reveal())) is not None for _ in range(RESTORE_TRIES)):
                    if _try(store.clear) is not None:  # never leave a key without its address: one that cannot be
                        _try(_tie_down, store, answer[1], server)  # deleted is tied to its own, not to a leftover one
                return face_port.Refusal("save_failed")
            if _refused(_tie(store)) and _try(lambda: store._write(TIE_FILE, b"")) is not None:
                _put_back(store, write, old, kept)  # the tie stays unreadable, so the next start is unpaired as before
                return face_port.Refusal("save_failed")
        if self._on_paired is not None:
            _try(self._on_paired)
        if over:
            _try(self._over, answer[1], server)
        return answer[0]


def _pairing_over(store, service, server, pair_factory, on_paired):
    """NITROWORD1FIX: pair(address, port, code, name) of a remote window whose key the server refuses."""
    def saved(key, now):
        if now == server:  # the open window keeps asking its own server: another one's key counts from the next start
            service.take_key(key)

    return UnpairedService(store, pair_factory=pair_factory, on_paired=on_paired, over=saved).pair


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
        server = _address_of(store, secret)
        if _refused(server):
            return unpaired(server.reason)
        service = _try(remote_factory, server[0], server[1], secret)  # builds only; no network here
        if service is None or _refused(service):
            return unpaired(_reason(service, "unavailable"))
        _try(setattr, service, "pairing", _pairing_over(store, service, server, pair_factory, on_paired))
        _try(setattr, service, "keep", lambda mark: _try(_keep_mark, store, mark))
        _try(lambda: service.recall(_mark_of(store)))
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
