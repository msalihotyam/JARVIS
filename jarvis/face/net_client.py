"""FACENETC1C client end of the face port: the window's remote service (Nitro side).

Same shape as the window's in-process service (view() / submit(command)) over the
server's four routes: POST /pair, GET /view, POST /command, POST /blob. Every byte
is built and read by jarvis.face.wire; every answer is rebuilt into port records.
Plain HTTP to one checked address only: no proxy handler, no redirect handler (a
Location header is never followed), capped bodies, typed refusals. Nothing here
logs, and the key never appears in a repr or an exception message.
"""

import http.client
import threading
import time
import urllib.request

import jarvis.face.keystore as keystore
import jarvis.face.port as face_port
import jarvis.face.wire as wire

CONNECT_TIMEOUT = 3
VIEW_TIMEOUT = 30  # long poll: the server holds GET /view for wire.VIEW_WAIT_SECONDS
PICK_WAIT = VIEW_TIMEOUT + 3 * CONNECT_TIMEOUT  # one round of the poll, then connect, head and body of its pick read
CALL_TIMEOUT = 10
BACKOFF_MAX = 30
# NITROWORD1FIX: the wait after a refused key. The server's lockout lasts net_server.LOCK_SECONDS (300 s) and five more
# requests inside it prolong it, so the first wait is longer than a lockout and each further refusal doubles it.
# NITROWORD1FIX2: that server counts each refusal of this address and forgets none before an accepted key, so a refused
# key is sent REFUSED_ASKS times by itself and, on request, up to REFUSED_MOST times: below net_server.MAX_FAILURES (5).
REFUSED_WAIT = 330
REFUSED_ASKS = 3
REFUSED_MOST = 4
_CHUNK = 64 * 1024
MAX_SPEECH_BYTES = 2 * 1024 * 1024  # FACEPLAYQT1's cap (speak_out_qt.MAX_BYTES), enforced by _read while reading
MAX_OUTPUT_BYTES = 2 * 1024 * 1024  # CHATFILEGATE1: one file, outbox.ITEM_CAP; enforced by _read while reading
_SPEECH_REFUSED = {404: "gone", 410: "gone", 409: "not_ready", 429: "busy"}  # FACESPEAKBIND1A: never retried
_AUTH_HEADER = "Authorization"
_AUTH_SCHEME = "Bearer "
_LOOPBACK = "127.0.0.1"  # net_server.LOOPBACK, compared as the exact string: the only peer the server calls local


class ServiceUnavailable(Exception):
    """Unreachable, timed out, 5xx, oversized, malformed or wrongly shaped answer (window shows "unreachable")."""


class _Unanswered(ServiceUnavailable):
    """PK5NET1: the request left, but no whole answer came back: the server may have refused its key and counted it."""


def _mark(key, refusals):
    """PK5NET1: which key was refused how often, as text that outlives the window.

    Of the key only 32 bits are in it, a remainder: enough to tell a newly paired key, far too few to find the key."""
    return "%d %d" % (int.from_bytes(key.encode("ascii"), "big") % 4294967291, min(refusals, REFUSED_MOST))


class RemoteRefused(ValueError):
    """Construction refused; .refusal is the typed port.Refusal."""

    def __init__(self, refusal):
        super().__init__(refusal.reason)
        self.refusal = refusal


class _Conn(http.client.HTTPConnection):
    def connect(self):
        read, self.timeout = self.timeout, CONNECT_TIMEOUT  # connect within 3 s, then the per-route read timeout
        try:
            super().connect()
        finally:
            self.timeout = read
        self.sock.settimeout(read)


class _Handler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_Conn, req)


def build_opener():
    """The only opener: plain HTTP, no ProxyHandler (environment proxies ignored), no redirect or error handler."""
    director = urllib.request.OpenerDirector()
    director.add_handler(_Handler())
    return director


def _read(resp, cap, deadline):
    length = resp.getheader("Content-Length")
    # a value longer than the cap's digits is over the cap: int() is never asked to parse it (4300-digit limit)
    if length is not None and (not length.isascii() or not length.isdigit() or len(length) > len(str(cap))
                               or int(length) > cap):
        raise ServiceUnavailable("too_large")
    parts, size = [], 0
    while True:
        if time.monotonic() > deadline:
            raise ServiceUnavailable("slow")  # a trickling body cannot hold the window past its timeout
        chunk = resp.read1(_CHUNK)
        if not chunk:
            return b"".join(parts)
        size += len(chunk)
        if size > cap:
            raise ServiceUnavailable("too_large")
        parts.append(chunk)


def _last_row(view):
    return view.rows[-1].entry_id if view.rows else None


def _why(exc):
    """The str reason a ServiceUnavailable carries, or None for no args or a non-str first arg."""
    why = exc.args[0] if exc.args else None
    return why if type(why) is str and why else None


def _decoded(decode, *args, **kwargs):
    try:
        return decode(*args, **kwargs)
    except Exception:  # WireError, or anything else a hostile body provokes: ServiceUnavailable only
        raise ServiceUnavailable("malformed") from None


def _other_version(data):
    """NITROWORD1: args of a ServiceUnavailable for a whole view answer that wire.decode_view refused.

    ("wire_version", older) when the body is a view envelope (wire, boot, version, view); older is one of three fixed
    words: "here" (this PC has the older build), "there" (the Predator has it) or "" (the answer does not tell).
    ("malformed",) for anything else. No byte of the answer ever stands in the result."""
    try:
        told = wire._load(data, wire.MAX_VIEW_BYTES)
    except Exception:  # cut, not JSON, not text: nothing that a JARVIS service wrote to the end
        return ("malformed",)
    if type(told) is not dict or type(told.get("wire")) is not int or told["wire"] < 1:
        return ("malformed",)
    view, version = told.get("view"), told.get("version")
    if type(view) is not dict or type(version) is not int or version < 0 or not wire._id(told.get("boot")):
        return ("malformed",)  # a wire number alone is not an answer of the service
    if told["wire"] != wire.WIRE:
        return ("wire_version", "here" if told["wire"] > wire.WIRE else "there")
    slots = set(face_port.ViewModel.__slots__)
    more, less = set(view) - slots, slots - wire._OPTIONAL - set(view)
    if bool(more) == bool(less):  # both, or neither (a value this window does not know): no direction
        return ("wire_version", "")
    return ("wire_version", "here" if more else "there")


def _unknown_command(data):
    """True only for the service's own refusal of a command name it does not know (port.validate's words)."""
    try:
        refusal, _ = wire.decode_command_response(data)
    except Exception:  # empty, cut or not the service's: a 400 without a told cause
        return False
    return type(refusal) is face_port.Refusal and refusal.reason == "unknown command"


class RemoteService:
    """view() / submit(command) / pair(code, name) / upload(kind, name, data) against one paired server."""

    takes_send_id = True  # NITROONCE1: the window may give a send_text its id; an older server never sees it twice

    def __init__(self, address, port, key=None, opener=None, clock=None, jitter=None):
        server = keystore._check_server(address, port)  # FACEKEY1 rule: canonical IPv4 loopback or Tailscale only
        if server is None:
            raise RemoteRefused(face_port.Refusal("bad_server"))
        if key is not None and not keystore._valid_key(key):
            raise RemoteRefused(face_port.Refusal("bad_key"))
        self._base = "http://%s:%d" % server
        self._origin = "local" if server[0] == _LOOPBACK else "remote"  # client-side validate only; the server decides
        self._key = key
        self._opener = opener if opener is not None else build_opener()
        self._stop = threading.Event()
        self._wake = threading.Event()  # set by a new key and by close(): both end a wait of the poll
        self._sleep = clock if clock is not None else self._wake.wait
        self._jitter = jitter if jitter is not None else (lambda delay: delay)
        self._lock = threading.Lock()
        self._thread = None
        self._view = None
        self._boot = None
        self._version = 0
        self._failed = False
        self._failure = ("unreachable",)  # NITROWORD1: what view() raises while _failed
        self._refused_key = None  # the key the server answered 401 to, taken out of _key: only the poll still sends it
        self._refusals = 0  # the 401s to that key since the server last took it; they outlive a poll thread
        self._again = False  # ask_again(): one more ask, not taken by the poll yet
        self.pairing = None  # connect.choose: (address, port, code, name) -> a pairing that replaces the stored key
        self.keep = None  # PK5NET1, connect.choose: (mark) -> None once it is stored; recall() takes it at the next start
        self._marked = ""  # the mark in the store
        self._unread = False  # recall(None): the store may hold a mark that could not be read
        self._mark_lock = threading.Lock()  # around the write: the newest mark is written last
        self._held = False  # recall(): the first ask of a window opened anew waits as after the refusal itself
        self._follows = None  # follow_brain(): None: no window follows the brain pick; True: on new rows too
        self._pick, self._pick_at, self._pick_asks = None, 0, 0  # the newest pick, the number of its ask, the asks begun
        self._pick_due = False  # the poll reads the pick before its next wait
        self._pick_read = False  # the poll has asked since the window began to follow
        self._pick_from = 0  # the asks up to this number belong to an earlier window or key
        self._pick_ready = threading.Event()  # clear while such a read is due or runs
        self._pick_ready.set()

    def __repr__(self):
        return f"RemoteService({self._base!r}, paired={self._key is not None})"

    def _accepted(self, key, refusals):
        """Under the lock: the server took this key, so a refusal of it (a lockout) is over.

        refusals: _refusals when the request began. A 401 since then may be the newer answer, so it stays counted."""
        if self._refused_key == key:
            self._key, self._refused_key = key, None
        if self._key == key and self._refusals == refusals:
            self._refusals = 0
            if self._unread:  # what the store holds is over too: _remember() empties it
                self._marked, self._unread = None, False

    def recall(self, mark):
        """The refusals of this key before the window was opened anew; any other text counts nothing.

        None: there may be a mark that cannot be read; the first accepted answer empties it."""
        with self._lock:
            self._unread = mark is None
            for refusals in range(1, REFUSED_MOST + 1) if self._key is not None else ():
                if mark == _mark(self._key, refusals):
                    self._key, self._refused_key, self._refusals = None, self._key, refusals
                    self._marked, self._held = mark, True
                    return

    def _remember(self):
        """Not under the lock: the count goes to the store when it changed; one that was not stored is tried again."""
        with self._mark_lock:
            with self._lock:
                key = self._refused_key if self._refused_key is not None else self._key
                mark = _mark(key, self._refusals) if key is not None and self._refusals else ""
            if mark == self._marked:
                return
            try:
                if self.keep(mark) is None:
                    self._marked = mark
            except Exception:  # no store, or a hostile one: this window still counts, only the next one asks anew
                return

    def _asks_with(self):
        """Under the lock: the key the poll may send now, or None when the asks with a refused one are used up."""
        if self._key is not None:
            return self._key
        most = REFUSED_MOST if self._again else REFUSED_ASKS
        return self._refused_key if self._refusals < most else None

    # -- transport ---------------------------------------------------------------------------------

    def _call(self, method, route, body, headers, cap, timeout, key, query="", told=None):
        """(status, body) of one whole answer: a body that is not its declared length raises before the status counts."""
        head = dict(headers)
        if key is not None:  # the key goes only to self._base; pair() passes none
            head[_AUTH_HEADER] = _AUTH_SCHEME + key
        url = self._base + route + ("?" + query if query else "")
        req = urllib.request.Request(url, data=body, headers=head, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                data = _read(resp, cap, time.monotonic() + timeout)
                length = resp.getheader("Content-Length")
                if length is not None and int(length) != len(data):
                    raise ServiceUnavailable("unreachable")  # cut on the way, whatever its status line said
                if told is not None:  # the Content-Length, or None: the caller may ask for a declared one
                    told.append(length)
                return resp.status, data
        except urllib.request.URLError:  # no connection: the server saw no key
            raise ServiceUnavailable("unreachable") from None
        except ServiceUnavailable as exc:
            raise _Unanswered(*exc.args) from None
        except Exception:  # OSError, HTTPException, ValueError, OverflowError (negative chunk size), ...
            raise _Unanswered("unreachable") from None

    def _unpair(self, refused):
        """A 401 never costs the key: a lockout answers 401 to the right key too, and so does another machine here."""
        with self._lock:
            if refused in (self._key, self._refused_key):  # an older key's 401 says nothing about a newly paired one
                self._key, self._refused_key, self._failed = None, refused, False
                self._refusals += 1
        self._remember()
        return face_port.Refusal("unpaired")

    def _post(self, route, body, content_type, key, extra=()):
        status, data = self._call("POST", route, body, {"Content-Type": content_type, **dict(extra)},
                                  wire.MAX_COMMAND_BYTES, CALL_TIMEOUT, key)
        if status == wire.STATUS_UNAUTHORIZED:
            return None
        if status == wire.STATUS_MALFORMED and route == "/command" and _unknown_command(data):
            raise ServiceUnavailable("wire_version", "")
        if status != wire.STATUS_OK:
            raise ServiceUnavailable("status")
        return data

    def _post_once(self, command, key):
        """_post of a send_text with its id, one post per press.

        NITROONCE1FIX: no answer to a post ever takes the id off (a 400 may come from the transport). Only the view
        tells: a service that knows ids carries sent_ids in every view asked with VIEW_SENDS_HEADER, an older one
        never does, and to that one the id is left out from the first send on. No view yet: the id is sent."""
        with self._lock:
            older = self._view is not None and self._view.sent_ids is None
        if older:
            bare = {s: getattr(command, s) for s in face_port.Command.__slots__ if s != "send_id"}
            command = face_port.Command(**bare)
        return self._post("/command", wire.encode_command(command), "application/json", key)

    # -- window service ----------------------------------------------------------------------------

    def view(self):
        """Latest ViewModel (None before the first answer), Refusal("unpaired"), or ServiceUnavailable."""
        with self._lock:
            if self._key is None and self._refused_key is None:
                return face_port.Refusal("unpaired")
            if self._thread is None and not self._stop.is_set() and self._asks_with() is not None:
                self._thread = threading.Thread(target=self._poll, name="face-net-view", daemon=True)
                self._thread.start()
            if self._key is None:
                return face_port.Refusal("unpaired")
            if self._failed:
                raise ServiceUnavailable(*self._failure)
            return self._view

    def submit(self, command):
        """Command (or the pair_code result) the server accepted, a Refusal, or ServiceUnavailable."""
        with self._lock:
            key, current = self._key, self._view
        if key is None:
            return face_port.Refusal("unpaired")
        checked = face_port.validate(command, current, self._origin)
        if type(checked) is face_port.Refusal:
            return checked
        try:
            body = wire.encode_command(checked)
        except wire.WireError:
            return face_port.Refusal("malformed")
        if checked.name == "pair_code":
            return self._pair_code(body, key)
        once = type(checked) is face_port.Command and checked.send_id != ""
        data = self._post_once(checked, key) if once else self._post("/command", body, "application/json", key)
        if data is None:
            return self._unpair(key)
        refusal, result = _decoded(wire.decode_command_response, data,
                                   send_text=getattr(checked, "name", None) == "send_text")
        if (refusal is None and type(checked) is face_port.Command and type(result) is dict
                and type(result.get("turn")) is str):  # FACECILA4D K74: the turn receipt names this device's turn
            slots = {s: getattr(checked, s) for s in face_port.Command.__slots__}
            return face_port.Command(**{**slots, "entry_id": result["turn"]})
        return refusal or result or checked

    send = submit

    def _pair_code(self, body, key):
        """{code, expires_in} as wire decodes it, the server's Refusal, or Refusal("malformed") for a hostile answer."""
        try:
            data = self._post("/command", body, "application/json", key)
            if data is None:
                return self._unpair(key)
            refusal, result = _decoded(wire.decode_command_response, data, pair_code=True)
        except ServiceUnavailable as exc:
            why = _why(exc)
            if why in ("malformed", "too_large"):
                return face_port.Refusal("malformed")
            if why is None:
                return face_port.Refusal("unreachable")
            raise
        return refusal or result or face_port.Refusal("malformed")  # ok without a code is not a code

    def upload(self, kind, name, data):
        """Stored blob id, a Refusal, or ServiceUnavailable; data is the raw bytes."""
        with self._lock:
            key = self._key
        if key is None:
            return face_port.Refusal("unpaired")
        if type(data) is not bytes:
            return face_port.Refusal("malformed")
        try:
            headers = wire.encode_blob_headers(kind, name)
        except wire.WireError:
            return face_port.Refusal("malformed")
        answer = self._post("/blob", data, "application/octet-stream", key, headers)
        if answer is None:
            return self._unpair(key)
        refusal, blob_id = _decoded(wire.decode_blob_response, answer)
        return refusal or blob_id

    def fetch_speech(self, job, index):
        """FACESPEAKBIND1A: one speech chunk of this device's job as bytes, or a Refusal; never raises.
        One GET, no retry, no cache: the bytes are only returned, never kept, written or logged."""
        try:
            if type(job) is not str or type(index) is not int or not 0 <= index <= 255:
                return face_port.Refusal("malformed")
            route = "/blob/out/speech/%s/%d" % (job, index)
            if wire.parse_outbox_path(route) != ("speech", job, index):  # 32 lowercase hex, before any request
                return face_port.Refusal("malformed")
            with self._lock:
                key = self._key
            if key is None:
                return face_port.Refusal("unpaired")
            status, data = self._call("GET", route, None, {}, MAX_SPEECH_BYTES, CALL_TIMEOUT, key)
            if status == wire.STATUS_OK:
                return data
            if status == wire.STATUS_UNAUTHORIZED:
                return self._unpair(key)
            return face_port.Refusal(_SPEECH_REFUSED.get(status, "status"))
        except ServiceUnavailable as exc:
            return face_port.Refusal(_why(exc) or "unreachable")
        except Exception:  # noqa: BLE001 - a hostile answer or transport is a refusal, never an exception
            return face_port.Refusal("unreachable")

    def brain_pick(self):
        """BRAINPICK4: the brain pick of the service, or ServiceUnavailable; the caller keeps its last good one.

        One GET, no retry, no cache, a short wait (a pool thread asks). It keeps the view's query form.
        As in _post_once only the view tells: a service with no view yet, or an older one, is not asked."""
        with self._lock:
            key, older = self._key, self._view is None or self._view.sent_ids is None
        if key is None:
            raise ServiceUnavailable("unpaired")
        if older:
            raise ServiceUnavailable("no brain pick")
        return self._read_pick(key)

    def follow_brain(self, rows):
        """HOSTPACK2RL: a window follows the pick: the poll reads it at each link-up and, with rows, on each new row.

        The service takes few connections and closes the next one unanswered, a command too. Read between two waits
        of the poll, the pick never costs a second connection beside the poll's."""
        with self._lock:
            self._follows = rows is True
            self._forget_pick()  # a window that begins again reads anew
            if self._thread is not None and self._view is not None and self._view.sent_ids is not None:
                self._want_pick()  # the running poll reads it when its wait ends

    def brain_ahead(self):
        """The pick the poll read for the view now shown; for a read no person asked for (a pool thread asks).

        Beside a running poll nothing is asked: this waits for the poll's own read, however late it ends, and what
        the poll was refused is not asked again. Only with no poll running and nothing read is this brain_pick().
        A slow or failed round does not end the wait: nobody else tells the window that a later read landed. A link
        still down at the bound does: the window asks anew when it is back, and its other reads queue behind this."""
        with self._lock:
            idle = self._key is None or self._view is None or self._view.sent_ids is None  # brain_pick() says why
            most = CONNECT_TIMEOUT if self._thread is None else PICK_WAIT
        while not idle and not self._pick_ready.wait(most):
            with self._lock:  # a paired poll that still runs reads it yet
                if self._thread is None or self._key is None or self._failed:
                    raise ServiceUnavailable("no brain pick")
        with self._lock:
            pick, asks = self._pick, self._pick_read or self._thread is not None
        if idle or not asks:
            return self.brain_pick()
        if pick is None:
            raise ServiceUnavailable("no brain pick")
        return pick

    def _forget_pick(self):
        """Under the lock: no pick is known, and the answer of an ask now on its way is not kept."""
        self._pick, self._pick_read = None, False
        self._pick_at = self._pick_from = self._pick_asks

    def _want_pick(self):
        """Under the lock: the poll reads the pick after its next answer; a closed service asks nothing more."""
        if not self._stop.is_set():
            self._pick_due = True
            self._pick_ready.clear()

    def _drop_pick(self):
        """Under the lock: a read that is due is not made, and whoever waits for it ends."""
        self._pick_due = False
        self._pick_ready.set()

    def _plan_pick(self, view):
        """Under the lock, before the view is shown: whether the poll reads the pick for it. view None: no change."""
        old, now = self._view, view if view is not None else self._view
        if self._follows is None or now is None:
            return
        if now.sent_ids is None:  # an older service has no pick
            return self._drop_pick()
        up = old is None or self._failed or self._key is None  # the first view, or the link is back
        if up or self._follows and _last_row(now) != _last_row(old):
            self._want_pick()

    def _read_ahead(self, key):
        with self._lock:
            if key != self._key:  # replaced or refused since the poll's answer: the read stays due for the key in use
                return
            due, self._pick_due = self._pick_due, False
            begun = self._pick_asks
        if not due:
            return
        try:
            self._read_pick(key)
        except Exception:  # noqa: BLE001 - the last good pick stays, and the poll goes on
            pass
        finally:
            with self._lock:  # an ask that began for an earlier window or key is not this one's
                self._pick_read = self._pick_read or begun >= self._pick_from
                if not self._pick_due:  # a window that began again meanwhile waits for the next read
                    self._pick_ready.set()

    def _read_pick(self, key):
        with self._lock:
            self._pick_asks += 1
            ask = self._pick_asks
        status, data = self._call("GET", "/view", None, {wire.VIEW_BRAIN_HEADER: "1"}, wire.MAX_BRAIN_BYTES,
                                  CONNECT_TIMEOUT, key, "since=0")
        if status == wire.STATUS_UNAUTHORIZED:
            self._unpair(key)
        if status != wire.STATUS_OK:
            raise ServiceUnavailable("no brain pick")
        try:
            pick = wire.decode_brain(data)
        except wire.WireError:
            raise ServiceUnavailable("no brain pick") from None
        with self._lock:
            if key != self._key:  # the answer of an older pairing is nobody's pick now
                raise ServiceUnavailable("no brain pick")
            if ask > self._pick_at:  # an ask begun before a save never replaces the newer answer
                self._pick, self._pick_at = pick, ask
        return pick

    def fetch_output(self, job):
        """CHATFILEGATE1: the file of this device's own output job as bytes, or a Refusal; never raises.
        One GET, no retry, no cache: the bytes are only returned, never kept, written or logged.
        A body that is not exactly its declared Content-Length, or declares none, may be cut off: refused."""
        try:
            if type(job) is not str:
                return face_port.Refusal("malformed")
            route = "/blob/out/output/%s/0" % job
            if wire.parse_outbox_path(route) != ("output", job, 0):  # 32 lowercase hex, before any request
                return face_port.Refusal("malformed")
            with self._lock:
                key = self._key
            if key is None:
                return face_port.Refusal("unpaired")
            told = []
            status, data = self._call("GET", route, None, {}, MAX_OUTPUT_BYTES, CALL_TIMEOUT, key, told=told)
            if status == wire.STATUS_OK:
                if told[0] is None:  # _call compared a declared length
                    return face_port.Refusal("unreachable")  # what a chunked body cut early answers too
                return data
            if status == wire.STATUS_UNAUTHORIZED:
                return self._unpair(key)
            return face_port.Refusal(_SPEECH_REFUSED.get(status, "status"))
        except ServiceUnavailable as exc:
            return face_port.Refusal(_why(exc) or "unreachable")
        except Exception:  # noqa: BLE001 - a hostile answer or transport is a refusal, never an exception
            return face_port.Refusal("unreachable")

    def pair(self, code, name):
        """(device_id, key) and the service is paired, Refusal("unpaired") on a refused code, Refusal("locked:<minutes>")
        while the server takes no code from this address, or ServiceUnavailable."""
        try:
            body = wire.encode_pair_request(code, name)
        except wire.WireError:
            return face_port.Refusal("malformed")
        status, data = self._call("POST", "/pair", body, {"Content-Type": "application/json"},
                                  wire.MAX_COMMAND_BYTES, CALL_TIMEOUT, None)
        if status == wire.STATUS_BUSY:  # NITROONCE1: this address is locked, the code was not looked at
            return face_port.Refusal("locked:%d" % _decoded(wire.decode_pair_locked, data))
        if status not in (wire.STATUS_OK, wire.STATUS_UNAUTHORIZED):
            raise ServiceUnavailable("status")
        if status == wire.STATUS_UNAUTHORIZED:
            return face_port.Refusal("unpaired")  # every pairing error is 401 with an empty body; pair_form keys on it
        device_id, key = _decoded(wire.decode_pair_response, data)
        if not keystore._valid_key(key):
            raise ServiceUnavailable("malformed")
        self.take_key(key)
        return device_id, key

    def take_key(self, key):
        """A new pairing's key in place of the old one; a waiting poll asks with it at once."""
        if not keystore._valid_key(key):
            return
        with self._lock:
            self._key, self._refused_key, self._failed = key, None, False
            self._refusals, self._again, self._held = 0, False, False
            self._view, self._boot, self._version = None, None, 0  # PK5NET1: nothing of the old pairing is shown
            self._forget_pick()
            self._pick_due = False  # it was due for the old pairing; the new one's first view asks for its own
            self._wake.set()

    def ask_again(self):
        """For "Yeniden dene": one more ask with a refused key at once, as long as REFUSED_MOST allows one.

        A poll that has stopped starts with the next view()."""
        with self._lock:
            if self._refused_key is not None and self._refusals < REFUSED_MOST:
                self._again = True
                self._wake.set()

    def can_ask_again(self):
        """NITROONCE1FIX: True while ask_again() would give one more ask; the window offers its button only then."""
        with self._lock:
            return self._refused_key is not None and self._refusals < REFUSED_MOST

    def pair_over(self, address, port, code, name):
        """The form's pairing over a refused key (connect.choose's pairing); a key in use is not replaced from here."""
        with self._lock:
            pairing = self.pairing if self._refused_key is not None else None
        return pairing(address, port, code, name) if callable(pairing) else face_port.Refusal("unavailable")

    def close(self):
        """Stop the long poll; the thread ends after its current request."""
        with self._lock:
            self._stop.set()
            self._wake.set()  # after _stop: the poll clears _wake before it reads _stop
            self._drop_pick()

    # -- long poll ---------------------------------------------------------------------------------

    def _fetch(self, key):
        with self._lock:
            query = "since=%d" % self._version + ("&boot=" + self._boot if self._boot is not None else "")
        status, data = self._call("GET", "/view", None, {wire.VIEW_WAITS_HEADER: "1", wire.VIEW_SENDS_HEADER: "1",
                                                         wire.VIEW_STARTS_HEADER: "1", wire.VIEW_PICTURES_HEADER: "1"},
                                  wire.MAX_VIEW_BYTES, VIEW_TIMEOUT, key, query)
        if status == wire.STATUS_NO_CHANGE:
            with self._lock:
                self._plan_pick(None)
            return False
        if status == wire.STATUS_UNAUTHORIZED:
            return None
        if status != wire.STATUS_OK:
            raise ServiceUnavailable("status")
        try:
            boot, version, view = wire.decode_view(data)
        except Exception:  # WireError, or anything else a hostile body provokes
            raise ServiceUnavailable(*_other_version(data)) from None
        with self._lock:
            if key in (self._key, self._refused_key):  # an answer to an older key changes nothing after a new pairing
                self._plan_pick(view)
                self._boot, self._version, self._view = boot, version, view
        return True

    def _poll(self):
        try:
            self._poll_loop()
        finally:  # any exit, even an unexpected one, lets the next view() start a fresh poll
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None

    def _poll_loop(self):
        failures = 0
        while True:
            with self._lock:
                self._wake.clear()
                held, self._held = self._held and not self._again, False  # the button's ask does not wait
                key, refusals, self._again = self._asks_with(), self._refusals, False
            if self._stop.is_set() or key is None:
                return
            if held:
                self._sleep(REFUSED_WAIT * 2 ** (refusals - 1))
                continue
            try:
                if self._fetch(key) is None:
                    self._unpair(key)
                    with self._lock:
                        asks, refusals = self._asks_with() is not None, self._refusals
                    # the end of a lockout ends the refusal by itself, so the poll asks again; a new key ends the wait
                    if asks:
                        self._sleep(REFUSED_WAIT * 2 ** max(0, refusals - 1))
                    continue
            except Exception as exc:  # ServiceUnavailable, or anything unexpected: a failure with backoff, never a dead poll
                # a 503 (the registry is held by a writer) lands here too: only a 401 is a refusal
                with self._lock:
                    if _why(exc) == "wire_version":  # a whole view of another version: the key was taken
                        self._accepted(key, refusals)
                    if key in (self._key, self._refused_key):  # an older key's failure says nothing about the new one
                        self._failed = True
                        self._failure = exc.args if _why(exc) == "wire_version" else ("unreachable",)
                    else:
                        failures = 0
                        continue
                    counted = type(exc) is _Unanswered and self._key is None
                    if counted:  # PK5NET1: an ask with a refused key that the server may have counted
                        self._refusals += 1
                    asks, refusals = self._asks_with() is not None, self._refusals
                self._remember()
                if counted:
                    if asks:
                        self._sleep(REFUSED_WAIT * 2 ** (refusals - 1))
                    continue
                self._sleep(self._jitter(min(BACKOFF_MAX, 2 ** min(failures, 5))))
                failures += 1
                continue
            failures = 0
            with self._lock:
                self._accepted(key, refusals)
                if self._key == key:  # an answer to an older key says nothing about the new one
                    self._failed = False
            self._remember()
            self._read_ahead(key)
