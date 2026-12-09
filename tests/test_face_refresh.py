"""FACEREFRESH1: the window shows service changes by itself.

One cached view read per watch tick, a pull only when the read changed. The real watch timer is checked
running at <= 500 ms right after construction, then stopped and its timeout driven by hand (no wall clock).
"""
import threading
import unittest

from jarvis.face import net_client, port, view, wire
from tests import adversarial
from tests import test_face_net_client as ncl
from tests import test_face_speak_bind as sb

APP = sb.APP
IDLE_TICKS = 5000 // view.WATCH_TICK_MS  # 5 s of idle ticks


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


if __name__ == "__main__":
    unittest.main()
