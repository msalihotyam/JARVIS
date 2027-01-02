"""FACENET1: the network end of the face port, for remote windows; off unless a bind address is given.

One small HTTP/1.1 endpoint, one request per connection, exactly four routes (POST /pair, GET /view,
POST /command, POST /blob) plus the SPEAKBLOB0 outbox prefix GET /blob/out/<kind>/<id>/<i> (the
injected outbox, own items only); everything else is 404 with an empty body. It listens only on 127.0.0.1
or on a Tailscale address (100.64.0.0/10) that the injected interface list shows: never 0.0.0.0, ::,
a LAN or public address, or a host name. Every route but /pair needs "Authorization: Bearer <key>",
checked by the device registry. The service is only asked view() and send(); blobs go to the sink.
The log gets one line per request (route, device, status, bytes, ms): never headers, bodies, keys,
codes or text. Bodies are parsed only by the wire module.
"""
import hashlib
import ipaddress
import socket
import threading
import time

from jarvis.face import devices, port, wire

PORT = 48117
LOOPBACK = "127.0.0.1"
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
MAX_HEADER_BYTES = 8 * 1024
MAX_CONNECTIONS = 4
MAX_VIEW_WAITERS = 2  # per device; a third releases the oldest
READ_TIMEOUT = 10.0
AUTH_DELAY = 0.25  # every 401 waits the same
MAX_FAILURES = 5  # per peer address, then LOCK_SECONDS of 401 without a registry check
LOCK_SECONDS = 300.0
MAX_PEERS = 256  # failure entries kept; a new peer at the cap drops expired lockouts first, then the oldest entry
MAX_PEERS_CEILING, MAX_FAILURES_CEILING = 65536, 1000  # AUD3R-S1-FIX3: a larger option turns the cap / lockout off
BLOB_LIMIT = 8 * 1024 * 1024
RETRY_FIRST, RETRY_MAX = 1.0, 60.0
POLL = 0.1
REMOTE_COMMANDS = frozenset({"send_text", "stop_job", "set_mode", "talk_start", "talk_stop", "talk_cancel", "transcript_clear",
                             "attach_blob", "detach", "attachment_to_phone", "speak_request", "speak_stop", "conveyor_control",
                             "show_older", "show_newest", "remaining_add", "remaining_remove",  # FACECILA4C: paging, the requesting device only
                             "output_get",  # CHATFILEGATE1: a reply's file into the requesting device's own outbox
                             "topic_open",  # TOPICWIRE1RL: an id of the shown list only, as from the local window
                             "brain_choice",  # HOSTPACK2: Salih, 30 December 13:36: the Nitro's window chooses the model too
                             "alert_seen"})  # E3SEEN2: "Gördüm" for the alert shown now; it closes that alert, nothing else
_OWN_COMMANDS = frozenset({"remaining_start", "card_tap", "work_go"})  # AC2WIRE2, VXMARK1: this PC's window only, never in REMOTE_COMMANDS
ROUTES = frozenset({("POST", "/pair"), ("GET", "/view"), ("POST", "/command"), ("POST", "/blob")})
JSON_TYPES = frozenset({"application/json", "application/json; charset=utf-8", "application/json;charset=utf-8"})
BLOB_TYPE = "application/octet-stream"
_BEARER = "Bearer "
_CLEAN = (0, float("-inf"))  # no failures, never locked
_TCHAR = frozenset("abcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+-.^_`|~")
_REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
            405: "Method Not Allowed", 409: "Conflict", 414: "URI Too Long", 429: "Too Many Requests",
            500: "Internal Server Error", 503: "Service Unavailable"}
_STATUS_RETRY = 503  # another writer holds the registry: the key may be good, ask again
_OUT_HEADERS = "Content-Type: audio/wav\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
_KIND_HEADERS = {"speech": _OUT_HEADERS, "output": _OUT_HEADERS.replace("audio/wav", BLOB_TYPE)}


class _Out:
    """An outbox 200 body: the bytes, the device whose read slot is released after the send, the kind."""

    def __init__(self, data, device, kind):
        self.data, self.device, self.kind = data, device, kind


def _log_route(path):
    """The log route; an outbox path shows kind, an 8-hex short id and the index only."""
    parsed = wire.parse_outbox_path(path)
    if parsed is not None:
        return f"blob/out/{parsed[0]}/{parsed[1][:8]}/{parsed[2]}"
    return "blob/out" if path.startswith(wire.OUTBOX_PREFIX) else path[1:]


def _auth_like(name):
    """A header that looks like a credential other than Authorization: refused as 401 on the outbox."""
    return name != "authorization" and ("auth" in name or "key" in name or "token" in name or name == "cookie")


class _Bad(Exception):
    """Ends one request with an empty-body status."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


class _Closed(Exception):
    """The peer went away or the server is stopping: no answer is sent."""


def _bearer(headers):
    """The key after "Bearer ", or None; the registry checks its shape."""
    value = headers.get("authorization")
    if type(value) is not str or not value.startswith(_BEARER):
        return None
    key = value[len(_BEARER):]
    return key if key and key.isascii() and key.isalnum() else None


def _present(interfaces):
    try:
        found = interfaces() if callable(interfaces) else interfaces
        return {a for a in found if type(a) is str}
    except Exception:
        return set()


def bind_check(bind, interfaces, allowed=(TAILSCALE,)):
    """None when bind may listen now, else "disabled", "bind" (never) or "absent" (retry later)."""
    if bind == "":
        return "disabled"
    if type(bind) is not str:
        return "bind"
    try:
        address = ipaddress.ip_address(bind)  # a name never resolves: it is not an address
    except ValueError:
        return "bind"
    if address.version != 4 or str(address) != bind:
        return "bind"
    if bind == LOOPBACK:
        return None
    nets = tuple(allowed) if type(allowed) in (tuple, list) else ()
    if not nets or not all(type(n) is ipaddress.IPv4Network and n.subnet_of(TAILSCALE) for n in nets):
        return "bind"  # an injected prefix can narrow the tailnet range, never widen it
    if not any(address in n for n in nets):
        return "bind"
    return None if bind in _present(interfaces) else "absent"


def serve(service, devices, bind, port, interfaces, blob_sink, local_device=None, **options):
    """A started Server, or port.Refusal ("disabled", "bind", "port", "options"); never raises."""
    return _start(service, devices, bind, port, interfaces, blob_sink, local_device, options)


def _start(service, registry, bind, port_number, interfaces, blob_sink, local_device, options):
    try:
        why = bind_check(bind, interfaces, options.get("allowed", (TAILSCALE,)))
        if why in ("disabled", "bind"):
            return port.Refusal(why)
        if type(port_number) is not int or not 0 <= port_number <= 65535:
            return port.Refusal("port")
        if local_device is not None and type(local_device) is not str:
            return port.Refusal("local_device")
        server = Server(service, registry, bind, port_number, interfaces, blob_sink, local_device, **options)
    except TypeError:
        return port.Refusal("options")
    except Exception:
        return port.Refusal("start")
    server.start()
    return server


def _tcp():
    return socket.socket(socket.AF_INET, socket.SOCK_STREAM)


def _quiet(_line):
    pass


def _finite(value):
    """A plain int or float below 1e9 seconds, not NaN (bool and other subclasses refused): 10**400 overflows now+lock and sleep."""
    return type(value) in (int, float) and abs(value) < 1e9


def _head(head):
    """(method, target, headers) from the request head; header names lowercased, duplicates refused."""
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        raise _Bad(400) from None
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or parts[2] not in ("HTTP/1.1", "HTTP/1.0") or not parts[1].startswith("/"):
        raise _Bad(400)
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        name = name.lower()
        value = value.strip(" \t")
        if not sep or not name or not set(name) <= _TCHAR or name in headers \
                or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise _Bad(400)
        headers[name] = value
    return parts[0], parts[1], headers


class Server:
    """A running endpoint. stop(timeout) -> "stopped" or "still_running". counts holds plain tallies."""

    def __init__(self, service, registry, bind, port_number, interfaces, blob_sink, local_device, *,
                 allowed=(TAILSCALE,), view_wait=wire.VIEW_WAIT_SECONDS, auth_delay=AUTH_DELAY,
                 max_failures=MAX_FAILURES, lock_seconds=LOCK_SECONDS, max_peers=MAX_PEERS, read_timeout=READ_TIMEOUT,
                 blob_limit=BLOB_LIMIT, max_connections=MAX_CONNECTIONS, clock=time.time,
                 monotonic=time.monotonic, sleep=time.sleep, socket_factory=_tcp, log=_quiet, poll=POLL,
                 outbox=None):
        # AUD3R-S1-PSFIX: a bad guard number would turn 401+delay+tally into a 500 or switch the cap/lockout off
        if type(max_peers) is not int or not 1 <= max_peers <= MAX_PEERS_CEILING \
                or type(max_failures) is not int or not 1 <= max_failures <= MAX_FAILURES_CEILING \
                or not _finite(lock_seconds) or lock_seconds < 1 or not _finite(auth_delay) or auth_delay < 0:
            raise TypeError("max_peers, max_failures, lock_seconds or auth_delay")  # serve() -> Refusal("options")
        self._service, self._registry, self._sink, self._local = service, registry, blob_sink, local_device
        self._outbox = outbox  # SPEAKBLOB0: None answers every outbox path 404
        self.address, self.port, self._interfaces, self._allowed = bind, port_number, interfaces, allowed
        self._view_wait, self._auth_delay, self._read_timeout = view_wait, auth_delay, read_timeout
        self._max_failures, self._lock_seconds, self._blob_limit = max_failures, lock_seconds, blob_limit
        self._max_connections, self._poll, self._max_peers = max_connections, poll, max_peers
        self._clock, self._monotonic, self._sleep, self._factory, self._log = clock, monotonic, sleep, socket_factory, log
        self._lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._stop = threading.Event()
        self.listening = threading.Event()
        self._threads, self._active, self._peers, self._waiters = [], 0, {}, {}  # peer -> [tally, locked until]
        self._version, self._views = 0, {}  # VIEWDEV1: device -> (version, view); _version is the shared tick
        self._boot = hashlib.sha256(f"{time.time_ns()}-{id(self)}".encode("ascii")).hexdigest()[:16]
        self.counts = {"requests": 0, "crashes": 0, "busy": 0, "unauthorized": 0, "bind_retries": 0}
        self._sock = None
        self._main = threading.Thread(target=self._run, name="face-net", daemon=True)
        try:  # VIEWDEV1C: an in-process revoke forgets at once, on every Server sharing this registry
            hook = getattr(registry, "on_revoke", None)
            if callable(hook):
                hook(self._forget)
        except Exception:
            pass  # a registry without the hook still has the per-request prune

    def start(self):
        self._main.start()

    def stop(self, timeout=5.0):
        self._stop.set()
        deadline = time.monotonic() + timeout
        if self._main.ident is not None:  # a thread never started cannot be joined
            self._main.join(max(0.0, deadline - time.monotonic()))
        for thread in list(self._threads):  # read only now: the accept loop may let one more in until it ends
            if thread.ident is not None:
                thread.join(max(0.0, deadline - time.monotonic()))
        alive = self._main.is_alive() or any(t.is_alive() for t in list(self._threads))
        return "still_running" if alive else "stopped"

    def _run(self):
        wait = RETRY_FIRST
        while not self._stop.is_set():
            if bind_check(self.address, self._interfaces, self._allowed) is None and self._listen():
                break
            self.counts["bind_retries"] += 1  # the address is not up yet: same address later, never a wider one
            self._stop.wait(wait)
            wait = min(wait * 2, RETRY_MAX)
        if self._sock is None:
            return
        try:
            self._accept_loop()
        finally:
            try:
                self._sock.close()
            except OSError:
                pass

    def _listen(self):
        sock = None
        try:
            sock = self._factory()
            sock.bind((self.address, self.port))
            sock.listen(8)
            sock.settimeout(0.5)
            self.port = sock.getsockname()[1]
        except (OSError, TypeError, ValueError):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            return False
        self._sock = sock
        self.listening.set()
        return True

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, peer = self._sock.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                if self._stop.wait(0.05):
                    break
                continue
            with self._lock:
                busy = self._active >= self._max_connections
                if not busy:
                    self._active += 1
                self._threads = [t for t in self._threads if t.is_alive()]
            if busy:
                self.counts["busy"] += 1
                self._close(conn)  # a fifth connection is closed at once, unanswered
                continue
            thread = threading.Thread(target=self._served, args=(conn, peer), daemon=True)
            with self._lock:
                self._threads.append(thread)
            thread.start()

    def _served(self, conn, peer):
        try:
            self.handle_connection(conn, peer[0] if type(peer) is tuple and peer else "")
        finally:
            with self._lock:
                self._active -= 1

    @staticmethod
    def _close(conn):
        try:
            conn.close()
        except Exception:
            pass

    def _count(self, name):
        with self._lock:
            self.counts[name] += 1

    def handle_connection(self, conn, peer):
        """Read one request, answer it, close; never raises. Exposed so tests drive fake connections."""
        started = self._monotonic()
        route, device, status, sent, body = "-", "-", 0, 0, None
        try:
            self._count("requests")
            try:
                deadline = self._monotonic() + self._read_timeout
                method, path, query, headers, rest = self._request(conn, deadline)
                route = _log_route(path)
                status, body, device = self._route(conn, deadline, method, path, query, headers, rest, peer)
            except _Bad as bad:
                status, body = bad.status, b""
            except _Closed:
                status, body = 0, None
            except Exception:  # a crash answers 500 and is counted; the server keeps serving
                self._count("crashes")
                status, body = wire.STATUS_SERVER_ERROR, b""
            if status == wire.STATUS_UNAUTHORIZED:
                device = "-"
            if body is not None:
                sent = self._send(conn, status, body)
        except Exception:
            self._count("crashes")
        finally:
            if isinstance(body, _Out):
                self._outbox.release(body.device, body.kind)  # the read slot is held until the bytes are sent
            self._close(conn)
            ms = int(max(0.0, self._monotonic() - started) * 1000)
            try:
                self._log(f"face_net route={route} device={device} status={status} bytes={sent} ms={ms}")
            except Exception:
                pass

    def _recv(self, conn, deadline, size):
        while True:
            if self._stop.is_set():
                raise _Closed()
            left = deadline - self._monotonic()
            if left <= 0:
                raise _Bad(wire.STATUS_MALFORMED)  # a slow sender gets 10 s in all, then 400
            conn.settimeout(min(left, 0.5))
            try:
                chunk = conn.recv(size)
            except (socket.timeout, TimeoutError):
                continue
            if not chunk:
                raise _Closed()
            return chunk

    def _request(self, conn, deadline):
        data = b""
        while b"\r\n\r\n" not in data:
            if len(data) > MAX_HEADER_BYTES:
                raise _Bad(wire.STATUS_MALFORMED)
            data += self._recv(conn, deadline, 4096)
        head, _, rest = data.partition(b"\r\n\r\n")
        if len(head) > MAX_HEADER_BYTES:
            raise _Bad(wire.STATUS_MALFORMED)
        method, target, headers = _head(head)
        path, has_query, query = target.partition("?")
        if target.startswith(wire.OUTBOX_PREFIX):  # SPEAKBLOB0: the one prefix route, checked before any lookup
            if len(target.encode("utf-8", "surrogatepass")) > wire.MAX_OUTBOX_PATH:
                raise _Bad(wire.STATUS_TOO_LONG)
            if has_query or "%" in target or ".." in target:
                raise _Bad(wire.STATUS_MALFORMED)
            if method != "GET":
                raise _Bad(wire.STATUS_METHOD)
        elif (method, path) not in ROUTES:
            raise _Bad(wire.STATUS_NOT_FOUND)  # exact routes only: no prefixes, no dot segments, no decoding
        if method == "POST" and has_query:
            raise _Bad(wire.STATUS_MALFORMED)
        if "transfer-encoding" in headers or "content-encoding" in headers:
            raise _Bad(wire.STATUS_MALFORMED)  # no chunked bodies, no compression
        return method, path, query, headers, rest

    def _body(self, conn, deadline, path, headers, rest):
        kind, length = headers.get("content-type", ""), headers.get("content-length")
        if path == "/blob":
            ok_type, limit = kind.lower() == BLOB_TYPE, self._blob_limit
        else:
            ok_type, limit = kind.lower() in JSON_TYPES, wire.MAX_COMMAND_BYTES
        if not ok_type or length is None or not length.isascii() or not length.isdigit() or len(length) > 12:
            raise _Bad(wire.STATUS_MALFORMED)
        size = int(length)
        if size > limit or len(rest) > size:
            raise _Bad(wire.STATUS_MALFORMED)  # over the cap, or more bytes than Content-Length said
        body = rest
        while len(body) < size:
            body += self._recv(conn, deadline, min(65536, size - len(body)))
        return body

    def _send(self, conn, status, body):
        kind = "Content-Type: application/json\r\n"
        if isinstance(body, _Out):
            body, kind = body.data, _KIND_HEADERS[body.kind]
        if status in wire.EMPTY_BODY:
            body = b""
        head = (f"HTTP/1.1 {status} {_REASONS.get(status, 'Error')}\r\nContent-Length: {len(body)}\r\n"
                + (kind if body else "") + "Connection: close\r\n\r\n")
        try:
            conn.settimeout(max(0.1, min(self._read_timeout, 10.0)))
            conn.sendall(head.encode("ascii") + body)
        except Exception:
            return 0
        return len(body)

    def _route(self, conn, deadline, method, path, query, headers, rest, peer):
        """(status, body, device id) for one request already matched to a route."""
        if path == "/pair":
            return self._pair(conn, deadline, headers, rest, peer)
        outbox = path.startswith(wire.OUTBOX_PREFIX)
        if outbox and any(_auth_like(name) for name in headers):
            self._fail(peer)  # an unknown credential header is a 401, not a fallback
        found = self._auth(headers, peer)  # before any body byte is read
        if outbox:
            if headers.get("content-length", "0") != "0" or rest:
                raise _Bad(wire.STATUS_MALFORMED)
            return (*self._out(path, found), found)
        local = self._local is not None and peer == LOOPBACK and found == self._local
        if method == "GET":
            if headers.get("content-length", "0") != "0" or rest:
                raise _Bad(wire.STATUS_MALFORMED)
            if headers.get(wire.VIEW_BRAIN_HEADER.lower()) == "1":
                return (*self._brain(query), found)
            return (*self._view(query, found, _bearer(headers), headers.get("x-face-waits") == "1",
                                headers.get("x-face-sends") == "1",
                                local and headers.get("x-face-starts") == "1",
                                headers.get("x-face-pictures") == "1"), found)
        body = self._body(conn, deadline, path, headers, rest)
        if path == "/command":
            return wire.STATUS_OK, self._command(body, "local" if local else "remote", found), found
        return wire.STATUS_OK, self._blob(headers, body, found), found

    def _out(self, path, found):
        """(status, body) for found's own outbox item: 404 for missing / other device / expired."""
        parsed = wire.parse_outbox_path(path)
        if parsed is None or self._outbox is None:
            raise _Bad(wire.STATUS_NOT_FOUND)
        if self._outbox.acquire(found, parsed[0]) is not True:
            return wire.STATUS_BUSY, b""
        data = self._outbox.get(found, *parsed)
        if type(data) is bytes:
            return wire.STATUS_OK, _Out(data, found, parsed[0])  # the slot is released after the send
        self._outbox.release(found, parsed[0])
        if getattr(data, "reason", None) == "not_ready":
            return wire.STATUS_NOT_READY, wire.OUTBOX_NOT_READY
        raise _Bad(wire.STATUS_NOT_FOUND)

    def _is_locked(self, peer):
        with self._lock:
            return self._peers.get(peer, _CLEAN)[1] > self._monotonic()

    def _fail(self, peer, counted=True):
        """One 401 after the fixed delay; counted=False (a removed key) leaves the lock of peer as it was."""
        if counted:
            self._tally(peer)
        with self._lock:
            self.counts["unauthorized"] += 1
        self._sleep(self._auth_delay)
        raise _Bad(wire.STATUS_UNAUTHORIZED)

    def _tally(self, peer):
        """Count one failure for peer and lock it out past max_failures."""
        with self._lock:
            now = self._monotonic()
            if peer not in self._peers and len(self._peers) >= self._max_peers:
                for old in [p for p, (tally, until) in self._peers.items() if not tally and until <= now]:
                    del self._peers[old]  # expired lockouts go first; one that failed again since is kept
                if self._peers and len(self._peers) >= self._max_peers:
                    del self._peers[next(iter(self._peers))]  # then the oldest entry (first seen)
            entry = self._peers.setdefault(peer, list(_CLEAN))
            if entry[1] <= now:
                entry[1] = _CLEAN[1]  # PPNET1: the old lock is over; a running one keeps its end
            entry[0] += 1
            if entry[0] >= self._max_failures:
                entry[:] = [0, now + self._lock_seconds]

    def _pair_locked(self, peer):
        """NITROONCE1: the answer to a code from a locked address: the minutes left. The code is never looked at,
        and the try counts as before, so guessing costs what it cost."""
        self._tally(peer)
        with self._lock:
            left = self._peers.get(peer, _CLEAN)[1] - self._monotonic()
            self.counts["unauthorized"] += 1
        self._sleep(self._auth_delay)
        minutes = min(max(int(-(-left // 60)), 1), wire.MAX_LOCK_MINUTES)
        return wire.STATUS_BUSY, wire.encode_pair_locked(minutes), "-"

    def _auth(self, headers, peer):
        """The device id behind a valid bearer key, a 401 after the fixed delay, or a 503 while the registry is held."""
        locked = self._is_locked(peer)
        key, found = _bearer(headers), None
        if key is not None:
            try:
                found = self._registry.check(key, self._clock())
            except Exception:
                found = None
        if locked:  # refused even with the right key, and the answer says nothing about the key; NITROONCE1FIX: a
            # removed key is no guess here either, so its polls neither lengthen the lock nor start the next one
            self._fail(peer, counted=not (type(found) is devices.Refusal and found.reason == "revoked"))
        if type(found) is devices.Refusal and found.reason == "registry_busy":
            raise _Bad(_STATUS_RETRY)  # not judged: no failed login, and earlier failures stay counted
        if type(found) is devices.Refusal and found.reason == "revoked":
            self._prune()  # VIEWDEV1C: a revoke from another process; its device's own request forgets it
            self._fail(peer, counted=False)  # NITROONCE1: a removed key is no guess; it must not lock the new code out
        if type(found) is not str or (self._local is not None and found == self._local and peer != LOOPBACK):
            self._fail(peer)  # the local window's key is only good from 127.0.0.1
        with self._lock:
            if self._peers.get(peer, _CLEAN)[1] <= self._monotonic():
                self._peers.pop(peer, None)  # a lock a racing request set meanwhile stays
        return found

    def _pair(self, conn, deadline, headers, rest, peer):
        body = self._body(conn, deadline, "/pair", headers, rest)  # read first: unread bytes could cost the answer
        if self._is_locked(peer):
            return self._pair_locked(peer)
        try:
            code, name = wire.decode_pair_request(body)
            paired = self._registry.pair(code, name, self._clock())
        except devices.RegistryBusy:
            raise _Bad(_STATUS_RETRY) from None  # the code was not compared and is still good
        except Exception:
            paired = None
        if not isinstance(paired, devices.Paired):
            self._fail(peer)  # every pairing error is one 401; the registry burns the code after its attempt cap
        return wire.STATUS_OK, wire.encode_pair_response(paired.device.id, paired.key), paired.device.id

    def _current(self, device):
        """(version, view) for one device. VIEWDEV1: the cache is per device; one monotonic tick
        numbers every change, so another device's change never moves this device's version and an
        evicted device never restarts below a version its window already holds."""
        with self._view_lock:
            view = self._service.view(device)
            if type(view) is not port.ViewModel:
                raise TypeError("view")
            held = self._views.get(device)
            if held is None or view != held[1]:
                self._version += 1
                held = self._views[device] = (self._version, view)
            return held

    def _forget(self, device):
        """VIEWDEV1C: drop this Server's cache entry and the shared service's private layer of device."""
        with self._view_lock:
            self._views.pop(device, None)
        try:
            forget = getattr(self._service, "forget", None)
            if callable(forget):
                forget(device)
        except Exception:
            pass  # the cache entry is gone; a service that cannot forget keeps nothing it shows

    def _prune(self, device=None):
        """VIEWDEV1: forget devices no longer paired (bound: paired + local). VIEWDEV1C: the candidates
        are this Server's cache keys and the service's own layer keys, so a device another Server (or
        only /command) saw is found too; registry.gone tells every Server sharing the registry."""
        # the candidates are read before the registry: a device in them was paired before list() ran
        with self._view_lock:
            seen = list(self._views)
        try:
            held = getattr(self._service, "devices", None)
            seen += list(held()) if callable(held) else []
        except Exception:
            pass  # a service that cannot list its layers still has its cache keys pruned
        try:
            listed = self._registry.list()
            live = {d.id for d in listed if type(d) is devices.Device and not d.revoked} if type(listed) is tuple else None
        except Exception:
            live = None  # unreadable registry: auth refuses every key anyway, so no entry can be added
        if live is None:
            return
        # a revoked record goes too: another Server may cache it although nothing here holds it
        seen += [d.id for d in listed if type(d) is devices.Device and d.revoked]
        live |= {device, self._local, port.LOCAL_DEVICE}
        gone = {d for d in seen if port.is_device(d) and d not in live}  # is_device checks the type first
        fan_out = getattr(self._registry, "gone", None)
        for d in gone:
            if callable(fan_out):
                try:
                    fan_out(d)
                except Exception:
                    pass
            self._forget(d)  # also when this Server's hook is missing; forgetting twice is harmless

    def _revoked(self, key):
        """VIEWDEV1C: True only when the registry definitely refuses key now; an unreadable registry is not a revoke."""
        try:
            found = self._registry.check(key, self._clock())
        except Exception:
            return False
        return type(found) is devices.Refusal and found.reason in ("revoked", "unknown_key")

    def _brain(self, query):
        """BRAINPICK4: the service's brain pick at once, or 404; nothing of a failed read leaves this method."""
        try:
            wire.parse_view_query(query)
        except wire.WireError:
            raise _Bad(wire.STATUS_MALFORMED) from None
        try:
            return wire.STATUS_OK, wire.encode_brain(self._service.brain_pick())
        except Exception:  # noqa: BLE001 - no such source, no pick, or one the window would not read
            raise _Bad(wire.STATUS_NOT_FOUND) from None

    def _view(self, query, device, key=None, waits=False, sends=False, starts=False, pictures=False):
        try:
            since, boot = wire.parse_view_query(query)
        except wire.WireError:
            raise _Bad(wire.STATUS_MALFORMED) from None
        self._prune(device)  # once per request, not per poll: an unpaired device's entry goes here
        if boot is not None and boot != self._boot:
            since = -1  # versions from another server run mean nothing here: send the view now
        waiter = {"released": False}
        with self._lock:
            queue = self._waiters.setdefault(device, [])
            queue.append(waiter)
            while len(queue) > MAX_VIEW_WAITERS:
                queue.pop(0)["released"] = True  # the older wait of this device answers 204 now
        try:
            end = self._monotonic() + self._view_wait
            while True:
                version, view = self._current(device)
                if key is not None and self._revoked(key):
                    # VIEWDEV1C: revoked while waiting: drop what _current just re-added and answer 401
                    self._forget(device)
                    raise _Bad(wire.STATUS_UNAUTHORIZED)
                if version > since:
                    if not pictures:
                        view = wire.without_pictures(view)  # ASIMAGE2: only a window that asks gets the field
                    return wire.STATUS_OK, wire.encode_view(self._boot, version, view, waits, sends, starts)
                if waiter["released"] or self._stop.is_set() or self._monotonic() >= end:
                    return wire.STATUS_NO_CHANGE, b""
                self._stop.wait(self._poll)
        finally:
            with self._lock:
                queue[:] = [w for w in queue if w is not waiter]

    def _command(self, body, origin, device):
        """device is _auth's answer only; nothing in the request names it."""
        try:
            command = wire.decode_command(body)
        except wire.WireError:
            raise _Bad(wire.STATUS_MALFORMED) from None
        self._prune(device)
        name, result = command.name, None
        mapping = {"name": name, **port.command_fields(command)}
        if origin != "local" and name not in REMOTE_COMMANDS:
            outcome = port.Refusal("local_only")  # no service call for a name a remote window may not send
        else:
            outcome = port.validate(mapping, self._service.view(device), origin, device=device)
            if type(outcome) is port.Command and name == "pair_code":
                # the window service refuses pair_code; only this process's registry can issue a code
                result = {"code": self._registry.issue_code(self._clock()), "expires_in": devices.CODE_TTL}
            elif type(outcome) is port.Command:
                # AC2WIRE2: "local" was proven at the door (loopback peer AND the id the service paired for this PC): its own window.
                # Only its start and card tap go in as the PC itself; every other command keeps the window's own id.
                own = origin == "local" and name in _OWN_COMMANDS
                outcome = self._service.send(mapping, device=port.LOCAL_DEVICE if own else device)
                if (name == "send_text" and type(outcome) is port.Command and type(outcome.entry_id) is str
                        and wire._TURN_RE.fullmatch(outcome.entry_id)):
                    result = {"turn": outcome.entry_id}  # FACECILA4D K74: the window waits for this turn's answer
        if type(outcome) not in (port.Command, port.Refusal):
            raise TypeError("outcome")
        return wire.encode_command_response(outcome, origin, name, result)

    def _blob(self, headers, body, device):
        try:
            kind, name = wire.decode_blob_headers(headers, "")
        except wire.WireError:
            raise _Bad(wire.STATUS_MALFORMED) from None
        outcome = self._sink(kind, name, body, device=device)
        if type(outcome) is not port.Refusal and (type(outcome) is not str or not wire.WIRE_ID_RE.fullmatch(outcome)):
            raise TypeError("blob id")
        return wire.encode_blob_response(outcome)
