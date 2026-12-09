"""FACEREFRESH1: the window shows service changes by itself.

One cached view read per watch tick, a pull only when the read changed. The real watch timer is checked
running at <= 500 ms right after construction, then stopped and its timeout driven by hand (no wall clock).
"""
import contextlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis.face import keystore, net_client, port, view, wire
from tests import adversarial
from tests import test_face_net_client as ncl
from tests import test_face_speak_bind as sb

APP = sb.APP
IDLE_TICKS = 5000 // view.WATCH_TICK_MS  # 5 s of idle ticks

# FACEREFRESH1-PS: the spec negatives as an armed audit hook (records, never raises into the audited thread)
REPO = Path(view.__file__).resolve().parents[2]
MAIN = REPO.parents[2] if REPO.parent.name == "worktrees" else REPO  # a lane worktree is <main>\.claude\worktrees\<id>
_NC = os.path.normcase
DATA = tuple({_NC(str(r / "data")) + os.sep for r in (REPO, MAIN)})
FREE = tuple({_NC(str(r / d)) + os.sep for r in (REPO, MAIN) for d in ("jarvis", "tests")}) + (
    _NC(tempfile.gettempdir()) + os.sep,)  # a talk\ folder here is source or a test fake, not the real one
KEYS = _NC(os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "JARVIS")) + os.sep
LOOPBACK = (None, "127.0.0.1", "::1", "localhost")
SPAWN = ("os.system", "os.startfile", "os.spawn", "os.exec", "os.posix_spawn", "_winapi.CreateProcess")
HOST = {"socket.connect": lambda a: a[1][0] if type(a[1]) is tuple else a[1],
        "socket.sendto": lambda a: a[1][0] if type(a[1]) is tuple else a[1],
        "socket.getaddrinfo": lambda a: a[0], "socket.gethostbyname": lambda a: a[0],
        "socket.gethostbyaddr": lambda a: a[0], "http.client.connect": lambda a: a[1]}
_SEEN, _ARMED, _OLD = [], [False], []
QT_IO = ("QNetwork", "QTcpSocket", "QUdpSocket", "QWebSocket", "QProcess", "QDesktopServices", "QSettings", "QSql")


def _protected(path):
    p = _NC(os.path.abspath(os.fsdecode(path)))
    parts = p.split(os.sep)
    return ("jarvis.db" in p or p.startswith(DATA) or p.startswith(KEYS) or ".jarvis" in parts
            or any(x.startswith(".env") for x in parts) or ("talk" in parts and not p.startswith(FREE)))


def _offence(event, args):
    if event.split(".")[0] in ("subprocess", "sqlite3", "winreg", "webbrowser") or event in SPAWN:
        return event
    if event == "open" or event.startswith(("os.", "shutil.")):  # every path an open / os / shutil event names
        hit = [a for a in args[:1 if event == "open" else 2] if isinstance(a, (str, bytes, os.PathLike)) and _protected(a)]
        return f"{event} {hit[0]!r}" if hit else None
    if event in HOST:
        host = HOST[event](args)
        host = host.decode() if isinstance(host, bytes) else host
        return None if host in LOOPBACK else f"{event} {host}"
    if event == "ctypes.dlsym":
        return f"{event} {args[1]}" if any(s in str(args[1]) for s in ("Cred", "CryptProtect", "CryptUnprotect")) else None
    return None


def _audit(event, args):
    if not _ARMED[0]:
        return
    try:
        if threading.current_thread() in _OLD:  # a thread an earlier test left is not this flow
            return
        why = _offence(event, args)
    except Exception:  # an unreadable watched event counts against the test
        why = "unparsed " + event
    if why:
        _SEEN.append(why)


sys.addaudithook(_audit)


@contextlib.contextmanager
def armed():
    del _SEEN[:]
    _OLD[:] = [t for t in threading.enumerate() if t is not threading.current_thread()]
    _ARMED[0] = True
    try:
        yield _SEEN
    finally:
        _ARMED[0] = False


def vm(*eids):
    return port.ViewModel(tuple(sb.row(e) for e in eids), "idle", "", "sesli", "reader", link="ok")


def start(case, face):
    """The watch timer runs from construction at <= 500 ms, apart from dictation's; ticks are then manual."""
    timer = face._watch_timer
    case.assertTrue(timer.isActive())
    case.assertLessEqual(timer.interval(), 500)
    case.assertIsNot(timer, face._dict_timer)
    timer.stop()


def tick(face, n=1):
    for _ in range(n):
        face._watch_timer.timeout.emit()


def ids(face):
    return [r.get("entryId") for r in face._rows.rows]


def count_pulls(face):
    pulls, real = [], face._pull

    def pull():
        pulls.append(1)
        return real()
    face._pull = pull
    return pulls


class Server:
    """A loopback long poll (the GİRDİ: the existing /view answer): answers only once the version passes since."""

    def __init__(self, case, first):
        self.fake = ncl._Fake(case)
        self.cond, self.version, self.vm, self.closed, self.calls = threading.Condition(), 1, first, False, 0
        case.addCleanup(self.close)  # runs before the fake's shutdown

    def route(self, seen):
        since = wire.parse_view_query(seen["query"])[0] or 0
        with self.cond:
            self.calls += 1
            self.cond.notify_all()
            self.cond.wait_for(lambda: self.closed or self.version > since, timeout=10)
            if self.version <= since:
                return 204, {}, b""
            return 200, {}, wire.encode_view("b1", self.version, self.vm)

    def wait(self, calls):
        with self.cond:
            return self.cond.wait_for(lambda: self.calls >= calls, timeout=10)

    def put(self, vm):
        with self.cond:
            self.version, self.vm = self.version + 1, vm
            self.cond.notify_all()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()


class Junk:
    """A remote-mode fake: a fixed value, or make() (which may raise) per read; reads counted."""

    def __init__(self, value=None):
        self.value, self.make, self.reads = value, None, 0

    def view(self):
        self.reads += 1
        return self.make() if self.make else self.value


class Flip:
    """Returns `first` until read number flip_at, which still returns `first` and then switches to `then`."""

    def __init__(self, first, then):
        self.cur, self.then, self.flip_at, self.reads = first, then, None, 0

    def view(self):
        self.reads += 1
        got = self.cur
        if self.reads == self.flip_at:
            self.cur = self.then
        return got


class Local:
    """An in-process service: a new, value-equal ViewModel per read; rows change on another thread."""

    def __init__(self, *eids):
        self.eids, self.devices, self.lock = list(eids), [], threading.Lock()

    def view(self, device=None):
        self.devices.append(device)
        with self.lock:
            return vm(*self.eids)

    def add(self, eid):
        with self.lock:
            self.eids.append(eid)


def remote_window(case, fake):
    face, _factory, _posted = sb.window(fake)
    face.setConnection("remote", "127.0.0.1")
    start(case, face)
    return face


class RemoteWatchTests(unittest.TestCase):
    def remote(self, server, **kw):
        svc = net_client.RemoteService("127.0.0.1", server.fake.port, ncl.KEY, **kw)
        self.addCleanup(svc.close)
        face, _factory, _posted = sb.window(svc)
        face.setConnection("remote", "127.0.0.1")
        start(self, face)
        return face

    def test_a_service_reply_shows_on_the_next_tick_with_no_slot_call(self):  # ACC1, F1
        server = Server(self, vm("e1"))
        server.fake.routes["/view"] = server.route
        face = self.remote(server)
        pulls = count_pulls(face)
        tick(face)  # the first read starts the long poll if the constructor has not
        self.assertTrue(server.wait(2))  # answer 1 stored, GET 2 held
        tick(face)
        self.assertEqual(ids(face), ["e1"])
        server.put(vm("e1", "e2"))
        self.assertTrue(server.wait(3))
        self.assertEqual(ids(face), ["e1"])  # negative control: only the tick shows it
        tick(face)
        self.assertEqual(ids(face), ["e1", "e2"])
        self.assertEqual(face.status["word"], "Hazır")
        self.assertLessEqual(len(pulls), 3)

    def test_the_link_recovers_by_itself_after_the_backoff(self):  # ACC2, F2
        server = Server(self, vm("e1"))
        server.fake.routes["/view"] = (500, {}, b"")
        slept, release, delays = threading.Event(), threading.Event(), []

        def sleep(seconds):
            delays.append(seconds)
            slept.set()
            release.wait(10)
        face = self.remote(server, clock=sleep)
        self.addCleanup(release.set)  # runs first
        tick(face)
        self.assertTrue(slept.wait(10))
        tick(face)
        self.assertEqual((face.link, face.status["word"]), ("unreachable", "Servis çalışmıyor"))
        server.fake.routes["/view"] = server.route  # the service starts
        release.set()  # the backoff ends
        self.assertTrue(server.wait(2))
        tick(face)
        self.assertEqual((face.link, face.status["word"]), ("ok", "Hazır"))
        self.assertEqual(ids(face), ["e1"])
        self.assertEqual(len(delays), 1)
        self.assertLessEqual(delays[0], 30)

    def test_idle_ticks_send_no_request_and_pull_nothing(self):  # ACC4
        server = Server(self, vm("e1"))
        server.fake.routes["/view"] = server.route
        face = self.remote(server)
        tick(face)
        self.assertTrue(server.wait(2))
        tick(face)
        pulls, calls = count_pulls(face), server.calls
        tick(face, IDLE_TICKS)
        self.assertEqual((len(pulls), server.calls), (0, calls))  # GET /view == the long-poll count
        server.put(vm("e1", "e2"))
        self.assertTrue(server.wait(calls + 1))
        tick(face, IDLE_TICKS)
        self.assertEqual((len(pulls), server.calls), (1, calls + 1))
        self.assertEqual(ids(face), ["e1", "e2"])


class SpeechWatchTests(unittest.TestCase):
    def test_read_aloud_starts_playing_with_no_further_call(self):  # ACC3, F3
        shared = sb.Shared([sb.row("e1", "Salih"), sb.row("e2")])
        face, factory, posted = sb.window(sb.Device(shared))
        face.setConnection("remote", "127.0.0.1")
        start(self, face)
        tick(face)
        sb.drain(posted)
        face.speakEntry("e2")
        self.assertTrue(shared.sent)
        shared.speech["nitro"] = sb.speech(ready=1)  # the service marks the first chunk ready
        self.assertEqual(shared.fetched, [])  # nothing plays before a tick
        tick(face)
        sb.drain(posted)
        self.assertEqual([f[-2:] for f in shared.fetched], [(sb.JOB_A, 0)])
        self.assertTrue(face.speaking)
        self.assertTrue(factory.sinks)


class LocalWatchTests(unittest.TestCase):
    def test_local_mode_updates_by_itself(self):  # ACC6
        svc = Local("e1")
        face, _factory, _posted = sb.window(svc)
        face.setConnection("local", "127.0.0.1")
        start(self, face)
        n0 = len(svc.devices)
        tick(face)
        self.assertEqual(ids(face), ["e1"])
        pulls = count_pulls(face)
        tick(face, IDLE_TICKS)
        self.assertEqual(len(pulls), 0)  # a new but equal ViewModel per read is no change
        worker = threading.Thread(target=svc.add, args=("e2",))
        worker.start()
        worker.join(10)
        tick(face)
        self.assertEqual((ids(face), len(pulls)), (["e1", "e2"], 1))
        self.assertEqual(set(svc.devices[n0:]), {port.LOCAL_DEVICE})


class QuietTests(unittest.TestCase):
    def test_a_lasting_failure_or_junk_pulls_once_not_per_tick(self):  # ACC4, no storm
        svc = Junk(vm("e1"))
        face = remote_window(self, svc)
        pulls = count_pulls(face)

        def down():
            raise net_client.ServiceUnavailable("unreachable")

        def broken():
            raise RuntimeError("x")
        values = (*adversarial.HOSTILE_TEXT, *adversarial.HOSTILE_NUMBERS, None)
        makers = [down, broken] + [(lambda v: lambda: v)(v) for v in values]

        def check(make):
            svc.make, before, reads = make, len(pulls), svc.reads
            tick(face, IDLE_TICKS)
            self.assertLessEqual(len(pulls) - before, 1)
            self.assertLessEqual(svc.reads - reads, IDLE_TICKS + 1)
        adversarial.each(self, makers, check)

    def test_other_modes_tick_without_reading(self):
        svc = Junk(vm("e1"))
        face = remote_window(self, svc)

        def check(mode):
            face.setConnection(mode, "")
            reads = svc.reads
            tick(face, 4)
            self.assertEqual(svc.reads, reads)
        adversarial.each(self, ["sample", "unpaired", "", None, 7, "Remote", "remote ", "LOCAL"], check)

    def test_a_change_landing_after_the_pull_read_shows_on_the_next_tick(self):  # race (CK10)
        svc = Flip(vm("e1"), vm("e1", "e2"))
        face = remote_window(self, svc)
        svc.flip_at = svc.reads + 2  # the watch read, then the pull's own read: the change lands right after it
        tick(face)
        self.assertEqual(ids(face), ["e1"])
        tick(face)
        self.assertEqual(ids(face), ["e1", "e2"])

    def test_the_dictation_timer_is_left_alone(self):  # ACC5
        face = remote_window(self, Junk(vm("e1")))
        active = face._dict_timer.isActive()
        tick(face, 3)
        self.assertEqual(face._dict_timer.isActive(), active)


class Calls:
    """A service proxy recording every attribute the window reaches on it."""

    def __init__(self, inner):
        self.inner, self.names = inner, []

    def __getattr__(self, name):
        self.names.append(name)
        return getattr(self.inner, name)


def flows(case):
    """Both watch flows from construction: the remote loopback long poll and the local window, a change each, idle ticks."""
    server = Server(case, vm("e1"))
    server.fake.routes["/view"] = server.route
    face = RemoteWatchTests.remote(case, server)
    tick(face)
    case.assertTrue(server.wait(2))
    server.put(vm("e1", "e2"))
    case.assertTrue(server.wait(3))
    tick(face, 4)
    case.assertEqual(ids(face), ["e1", "e2"])
    local = Calls(Local("e1"))
    lface, _factory, _posted = sb.window(local)
    lface.setConnection("local", "127.0.0.1")
    start(case, lface)
    del local.names[:]  # from the first watch tick on
    tick(lface)
    local.inner.add("e2")
    tick(lface, 4)
    case.assertEqual(ids(lface), ["e1", "e2"])
    return server, local


def guarded(case, bad, good):
    """Run the watch flows armed; each probe is recorded only if bad (none is done) and the store patch is live."""
    reached = []
    with mock.patch.object(keystore, "default", lambda *a, **k: reached.append(a)), armed() as seen:
        for event, args in (*bad, *good):
            n = len(seen)
            sys.audit(event, *args)
            case.assertEqual(len(seen) - n, int((event, args) in bad), (event, args))
        keystore.default()
        case.assertEqual(reached, [()])
        del seen[:], reached[:]
        flows(case)
        RemoteWatchTests.test_the_link_recovers_by_itself_after_the_backoff(case)  # unreachable and backoff path
        QuietTests.test_a_lasting_failure_or_junk_pulls_once_not_per_tick(case)  # the watch's own failure branch
        found = list(seen)
    return found, reached


HOME = Path.home()
PATHS = [("open", (str(p), "r", 0)) for p in (MAIN / "data" / "jarvis.db", REPO / "data" / "x", HOME / ".jarvis" / "x",
                                              REPO / ".env", REPO / ".env.local", REPO / ".envrc", HOME / "talk" / "x.md")]
PATHS += [("os.remove", (str(MAIN / "data" / "x"), -1)), ("os.listdir", (str(HOME / ".jarvis"),))]
PATHS_OK = [("open", (3, "r", 0)), ("os.listdir", (str(REPO / "jarvis"),))] + [("open", (str(p), "r", 0)) for p in (
    REPO / "jarvis" / "talk" / "x.py", Path(tempfile.gettempdir()) / "t" / "talk" / "x", REPO / ".venv" / "x")]
STORE = [("open", (KEYS + "face" + os.sep + "key", "rb", 0)), ("ctypes.dlsym", (0, "CredReadW")),
         ("ctypes.dlsym", (0, "CryptUnprotectData"))]
STORE_OK = [("ctypes.dlsym", (0, "GetTickCount"))]
NET = [("socket.connect", (None, ("10.0.0.1", 80))), ("socket.getaddrinfo", ("api.example.com", 443, 0, 0, 0)),
       ("socket.gethostbyname", ("100.64.0.1",)), ("http.client.connect", (None, b"example.com", 80)),
       ("subprocess.Popen", ("x", [], None, None)), ("os.system", (b"x",)), ("sqlite3.connect", ("x.db",)),
       ("winreg.OpenKey", (0, "k", 0)), ("socket.sendto", (None, ("8.8.8.8", 53))),
       ("_winapi.CreateProcess", ("x", "x", None, None, 0, None, None))]
NET_OK = [("socket.connect", (None, ("127.0.0.1", 80))), ("socket.getaddrinfo", ("localhost", 80, 0, 0, 0)),
          ("socket.gethostbyaddr", ("127.0.0.1",)),
          ("socket.connect", (None, ("::1", 80, 0, 0)))]


class NegativeTests(unittest.TestCase):
    """FACEREFRESH1-PS: each spec negative as a named test over both watch flows."""

    remote = RemoteWatchTests.remote  # the reused backoff test builds its service through self.remote

    def test_no_protected_path_is_opened(self):  # NEG data\jarvis.db, data\, ~\.jarvis, .env*, the real talk\ (CK11)
        self.assertEqual(guarded(self, PATHS, PATHS_OK), ([], []))

    def test_the_real_key_store_is_never_reached(self):  # NEG the real keystore (fake store), Credential Manager
        self.assertEqual(guarded(self, STORE, STORE_OK), ([], []))

    def test_no_network_beyond_loopback_and_no_process(self):  # NEG no model / auth / network beyond loopback
        self.assertEqual(guarded(self, NET, NET_OK), ([], []))
        for mod in (view, net_client):  # Qt-native I/O raises no audit event: keep it out of the watch modules
            self.assertEqual([t for t in QT_IO if t in Path(mod.__file__).read_text(encoding="utf-8")], [], mod.__name__)

    def test_the_watch_keeps_the_wire_and_commands(self):  # NEG no change to wire format, commands
        server, local = flows(self)
        requests = list(server.fake.requests)
        self.assertTrue(requests)
        for seen in requests:  # only the existing long poll, in the existing query form (WireError otherwise)
            self.assertEqual((seen["method"], seen["path"]), ("GET", "/view"))
            self.assertFalse(seen.get("body"))  # a long poll carries no body
            wire.parse_view_query(seen["query"])
        self.assertEqual(len(requests), server.calls)
        self.assertEqual(set(local.names), {"view"})  # local ticks read the view and send no command

    def test_the_watch_adds_nothing_to_the_qml_surface(self):  # NEG no change to QML
        face = remote_window(self, Junk(vm("e1")))
        mo = face.metaObject()

        def text(x):
            return x if isinstance(x, str) else bytes(x).decode()
        names = {text(mo.method(i).name()) for i in range(mo.methodCount())}
        names |= {text(mo.property(i).name()) for i in range(mo.propertyCount())}
        self.assertLessEqual({"refresh", "showOlder", "_tick_code"}, names)  # control: the surface is read
        watch = {n for n in names if "watch" in n.lower() or n in ("_read", "_seen", "_marker", "_pull")}
        # PySide lists a connected private method as a dynamic slot (as _tick_code); no QML file names it (below)
        self.assertLessEqual(watch, {"_watch"})
        qml = sorted(Path(view.__file__).parent.rglob("*.qml"))
        self.assertTrue(qml)
        for path in qml:
            text_ = path.read_text(encoding="utf-8")
            self.assertEqual([t for t in ("_watch", "WATCH_TICK", "_marker", "_seen", "_pull") if t in text_], [], path.name)


if __name__ == "__main__":
    unittest.main()
