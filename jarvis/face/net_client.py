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
CALL_TIMEOUT = 10
BACKOFF_MAX = 30
_CHUNK = 64 * 1024
MAX_SPEECH_BYTES = 2 * 1024 * 1024  # FACEPLAYQT1's cap (speak_out_qt.MAX_BYTES), enforced by _read while reading
MAX_OUTPUT_BYTES = 2 * 1024 * 1024  # CHATFILEGATE1: one file, outbox.ITEM_CAP; enforced by _read while reading
_SPEECH_REFUSED = {404: "gone", 410: "gone", 409: "not_ready", 429: "busy"}  # FACESPEAKBIND1A: never retried
_AUTH_HEADER = "Authorization"
_AUTH_SCHEME = "Bearer "
_LOOPBACK = "127.0.0.1"  # net_server.LOOPBACK, compared as the exact string: the only peer the server calls local


class ServiceUnavailable(Exception):
    """Unreachable, timed out, 5xx, oversized, malformed or wrongly shaped answer (window shows "unreachable")."""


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


def _why(exc):
    """The str reason a ServiceUnavailable carries, or None for no args or a non-str first arg."""
    why = exc.args[0] if exc.args else None
    return why if type(why) is str and why else None


def _decoded(decode, *args, **kwargs):
    try:
        return decode(*args, **kwargs)
    except Exception:  # WireError, or anything else a hostile body provokes: ServiceUnavailable only
        raise ServiceUnavailable("malformed") from None


class RemoteService:
    """view() / submit(command) / pair(code, name) / upload(kind, name, data) against one paired server."""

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
        self._sleep = clock if clock is not None else self._stop.wait
        self._jitter = jitter if jitter is not None else (lambda delay: delay)
        self._lock = threading.Lock()
        self._thread = None
        self._view = None
        self._boot = None
        self._version = 0
        self._failed = False

    def __repr__(self):
        return f"RemoteService({self._base!r}, paired={self._key is not None})"

    # -- transport ---------------------------------------------------------------------------------

    def _call(self, method, route, body, headers, cap, timeout, key, query="", told=None):
        head = dict(headers)
        if key is not None:  # the key goes only to self._base; pair() passes none
            head[_AUTH_HEADER] = _AUTH_SCHEME + key
        url = self._base + route + ("?" + query if query else "")
        req = urllib.request.Request(url, data=body, headers=head, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                data = _read(resp, cap, time.monotonic() + timeout)
                if told is not None:  # the Content-Length _read accepted, or None: the caller compares it
                    told.append(resp.getheader("Content-Length"))
                return resp.status, data
        except ServiceUnavailable:
            raise
        except Exception:  # OSError, HTTPException, ValueError, OverflowError (negative chunk size), ...
            raise ServiceUnavailable("unreachable") from None

    def _unpair(self, refused):
        with self._lock:
            if self._key == refused:  # a 401 for an older key must not drop a key a concurrent pair() just stored
                self._key = None
                self._failed = False
        return face_port.Refusal("unpaired")

    def _post(self, route, body, content_type, key, extra=()):
        status, data = self._call("POST", route, body, {"Content-Type": content_type, **dict(extra)},
                                  wire.MAX_COMMAND_BYTES, CALL_TIMEOUT, key)
        if status == wire.STATUS_UNAUTHORIZED:
            return None
        if status != wire.STATUS_OK:
            raise ServiceUnavailable("status")
        return data

    # -- window service ----------------------------------------------------------------------------

    def view(self):
        """Latest ViewModel (None before the first answer), Refusal("unpaired"), or ServiceUnavailable."""
        with self._lock:
            if self._key is None:
                return face_port.Refusal("unpaired")
            if self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(target=self._poll, name="face-net-view", daemon=True)
                self._thread.start()
            if self._failed:
                raise ServiceUnavailable("unreachable")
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
        data = self._post("/command", body, "application/json", key)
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
                if told[0] is None or int(told[0]) != len(data):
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
        """(device_id, key) and the service is paired, Refusal("unpaired") on a refused code, or ServiceUnavailable."""
        try:
            body = wire.encode_pair_request(code, name)
        except wire.WireError:
            return face_port.Refusal("malformed")
        data = self._post("/pair", body, "application/json", None)
        if data is None:
            return face_port.Refusal("unpaired")  # every pairing error is 401 with an empty body; pair_form keys on it
        device_id, key = _decoded(wire.decode_pair_response, data)
        if not keystore._valid_key(key):
            raise ServiceUnavailable("malformed")
        with self._lock:
            self._key, self._failed = key, False
        return device_id, key

    def close(self):
        """Stop the long poll; the thread ends after its current request."""
        self._stop.set()

    # -- long poll ---------------------------------------------------------------------------------

    def _fetch(self, key):
        with self._lock:
            query = "since=%d" % self._version + ("&boot=" + self._boot if self._boot is not None else "")
        status, data = self._call("GET", "/view", None, {wire.VIEW_WAITS_HEADER: "1"}, wire.MAX_VIEW_BYTES, VIEW_TIMEOUT, key, query)
        if status == wire.STATUS_NO_CHANGE:
            return False
        if status == wire.STATUS_UNAUTHORIZED:
            return None
        if status != wire.STATUS_OK:
            raise ServiceUnavailable("status")
        boot, version, view = _decoded(wire.decode_view, data)
        with self._lock:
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
        while not self._stop.is_set():
            with self._lock:
                key = self._key
            if key is None:  # 401: no retry until pair() succeeds; view() starts a new poll then
                return
            try:
                if self._fetch(key) is None:
                    self._unpair(key)
                    continue
            except Exception:  # ServiceUnavailable, or anything unexpected: a failure with backoff, never a dead poll
                # a 503 (the registry is held by a writer) lands here too: only a 401 costs the key
                with self._lock:
                    self._failed = True
                self._sleep(self._jitter(min(BACKOFF_MAX, 2 ** min(failures, 5))))
                failures += 1
                continue
            failures = 0
            with self._lock:
                self._failed = False
