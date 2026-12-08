"""TGMEDIAPOL1: media worker link refusal, stop before the sink, ack order and resumed audio cleanup.

Temp dirs, a fake Telegram client and a fake transcriber only; no socket (tw.no_socket)."""
import ast
import contextlib
import inspect
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from jarvis import talk_tg_media_queue, talk_tg_media_work as work, telegram_client
from tests import adversarial
from tests import test_talk_tg_wire as tw  # noqa: F401 - Base.setUp blocks sockets through it
from tests.test_talk_tg_media_work import AUDIO, Base, Client, Cursor, Stt, doc, done, photo, voice
from tests.test_tg_media_index import PNG, FakeIx

SECRET = b"outside-secret"


class Pol(Base):
    def outside(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def links(self):
        """F5: a link test skips with the OS error (never passes silently) when this account cannot make a symlink."""
        probe = self.outside()
        try:
            os.symlink(probe / "t", probe / "l")
        except (OSError, NotImplementedError) as e:
            self.skipTest("symlink: %s" % e)

    def swap_after_check(self, w, out):
        """F2: the first _real that passes is followed by a swap of path's folder for a link to out."""
        real_check, swapped = w._real, []

        def checked(path, *a, **kw):
            ok = real_check(path, *a, **kw)
            if ok and not swapped:
                swapped.append(path)
                os.rename(path.parent, path.parent.with_name(path.parent.name + "-moved"))
                os.symlink(out, path.parent, target_is_directory=True)
            return ok
        w._real = checked
        return swapped

    def fresh(self):
        """A new empty root and queue: one per hostile layout."""
        self.q.close()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "talk" / "state").mkdir(parents=True)
        self.q = talk_tg_media_queue.MediaQueue(self.root / "talk" / "state" / "telegram_media.jsonl")
        self.addCleanup(self.q.close)  # before its temp dir goes: the lock file is held open

    def part(self, uid):
        plan = work._plan(self.q.get(uid), telegram_client.plan_download)
        return self.root / "data" / "tg_media" / (work.safe_name(plan.name_hint, uid, plan.extension) + ".part")

    def resumed(self, uid=1):
        """A voice note the last process left in transcribing; returns where its audio lives."""
        self.q.put(uid, voice(uid))
        self.q.move(uid, "fetching")
        self.q.move(uid, "transcribing")
        return self.root / "talk" / "state" / "tg_voice" / ("%d.ogg" % uid)


class LinkTest(Pol):
    """P1: no sink and no resumed read ever goes through a link at the file or at a parent folder."""

    def test_planted_part_is_never_written_through(self):
        self.links()
        out = self.outside()
        w = self.worker(Client(b"12345"))
        uids = iter(range(1, 100))

        def check(kind):
            uid, target = next(uids), out / ("t%s" % kind)
            target.write_bytes(SECRET)
            self.q.put(uid, doc(uid))
            part = self.part(uid)
            part.parent.mkdir(parents=True, exist_ok=True)
            if kind == "dir":
                os.symlink(out, part, target_is_directory=True)
            else:
                (os.link if kind == "hard" else os.symlink)(target, part)
            self.assertTrue(w.step())
            e = self.q.get(uid)
            self.assertEqual(target.read_bytes(), SECRET)  # never truncated or written through
            if kind == "hard":  # a hard link is a plain file: unlinked, then a fresh file is made
                self.assertEqual(e.state, "done")
                self.assertEqual(part.with_suffix("").read_bytes(), b"12345")
            else:
                self.assertEqual((e.state, e.reason), ("failed", "store"))
        adversarial.each(self, ("file", "dir", "hard"), check)

    def test_linked_media_folder_is_never_written_into(self):
        self.links()
        def check(parts):
            self.fresh()
            out = self.outside()
            w = self.worker(Client(b"12345"))
            self.root.joinpath(*parts[:-1]).mkdir(parents=True, exist_ok=True)
            os.symlink(out, self.root.joinpath(*parts), target_is_directory=True)
            self.q.put(1, doc(1))
            self.assertTrue(w.step())
            self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "store"))
            self.assertEqual([f for _, _, fs in os.walk(out) for f in fs], [])  # no byte lands outside
            self.assertEqual(os.listdir(out), [])  # F4: no folder is made at the link target either
        adversarial.each(self, (("data",), ("data", "tg_media")), check)

    def test_resumed_audio_behind_a_link_is_never_read(self):
        self.links()
        def check(layout):
            self.fresh()
            out = self.outside()
            (out / "1.ogg").write_bytes(SECRET)
            path = self.resumed()
            if layout == "file":
                path.parent.mkdir()
                os.symlink(out / "1.ogg", path)
            else:
                os.symlink(out, path.parent, target_is_directory=True)
            stt = Stt([done("x")])
            w = self.worker(Client(AUDIO), stt)
            self.assertTrue(w.step())
            self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "lost"))
            self.assertEqual(stt.audio, [])
            self.assertEqual((out / "1.ogg").read_bytes(), SECRET)  # the link target is neither read nor removed
        adversarial.each(self, ("file", "dir"), check)

    def test_without_symlink_rights_every_link_test_skips(self):
        """F5: with os.symlink refused every test that plants a link is skipped with the OS error."""
        src = {(c, n): inspect.getsource(getattr(c, n)) for c in (LinkTest, RaceTest, StopTest, EngineTest)
               for n in dir(c) if n.startswith("test_") and n != self._testMethodName}
        names = [k for k, v in src.items() if "os.symlink(" in v or "swap_after_check(" in v]
        self.assertEqual([k for k in names if "self.links()" not in src[k]], [])  # every link test probes first
        self.assertGreaterEqual(len(names), 8)
        result = unittest.TestResult()
        with mock.patch("os.symlink", side_effect=OSError("no privilege")):
            unittest.TestSuite(c(n) for c, n in names).run(result)
        self.assertEqual((result.failures, result.errors, result.testsRun), ([], [], len(names)))
        self.assertEqual([r for _, r in result.skipped], ["symlink: no privilege"] * len(names))


class RaceTest(Pol):
    """CK10: a link planted between the lstat and the open is never written through."""

    def test_link_planted_at_the_open_is_refused(self):
        self.links()
        out, real_open = self.outside(), os.open

        def check(when):
            target, path = out / ("t-" + when), out / ("s-" + when + ".part")
            target.write_bytes(SECRET)

            def planting(p, flags, mode=0o777):
                if Path(p) != path:
                    return real_open(p, flags, mode)
                if when == "before":  # the link appears right before the open
                    os.symlink(target, path)
                    return real_open(p, flags, mode)
                return real_open(target, os.O_WRONLY | getattr(os, "O_BINARY", 0))  # the open went through a link

            with mock.patch.object(work.os, "open", planting):
                sink = work._Sink(path, 100)
            try:
                sink.write(b"x")
            except OSError:
                pass
            sink.close()
            self.assertTrue(sink.bad)
            self.assertEqual(target.read_bytes(), SECRET)
        adversarial.each(self, ("before", "after"), check)

    def test_folder_swapped_for_a_link_after_the_check_is_never_written(self):
        """F2: a media folder swapped for a link after _real passes: the sink is refused, no byte lands outside."""
        self.links()
        out = self.outside()
        (out / "keep").write_bytes(SECRET)
        w = self.worker(Client(b"12345"))
        swapped = self.swap_after_check(w, out)
        self.q.put(1, doc(1))
        self.assertTrue(w.step())
        self.assertEqual(len(swapped), 1)
        self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "store"))
        self.assertEqual((out / "keep").read_bytes(), SECRET)
        self.assertEqual([f for f in os.listdir(out) if f != "keep" and os.path.getsize(out / f)], [])

    def test_voice_folder_swapped_for_a_link_after_the_check_is_never_read(self):
        """F2: the resumed-audio read refuses a voice folder swapped for a link after _real passes."""
        self.links()
        out = self.outside()
        (out / "1.ogg").write_bytes(SECRET)
        path = self.resumed()
        path.parent.mkdir()
        path.write_bytes(AUDIO)
        stt = Stt([done("x")])
        w = self.worker(Client(AUDIO), stt)
        swapped = self.swap_after_check(w, out)
        self.assertTrue(w.step())
        self.assertEqual(len(swapped), 1)
        self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "lost"))
        self.assertEqual(stt.audio, [])
        self.assertEqual((out / "1.ogg").read_bytes(), SECRET)  # neither read nor removed

    def test_part_swapped_for_a_link_before_the_rename_is_not_indexed(self):
        """F3: a .part swapped for a link between the sink close and os.replace is never read for the index."""
        self.links()
        out, real_replace = self.outside(), os.replace
        (out / "x.png").write_bytes(PNG)
        seen = []

        def swapping(src, dst, *a, **kw):
            if str(src).endswith(".part"):
                seen.append(src)
                os.rename(src, str(src) + "-moved")
                os.symlink(out / "x.png", src)
            return real_replace(src, dst, *a, **kw)
        fake = FakeIx()
        w = self.worker(Client(PNG), None, attach=fake)
        self.q.put(1, photo(1, size=len(PNG)))
        with mock.patch.object(work.os, "replace", swapping):
            self.assertTrue(w.step())
        self.assertEqual(len(seen), 1)
        self.assertEqual([c for c in fake.calls if c[0] == "add"], [])
        self.assertEqual((out / "x.png").read_bytes(), PNG)


class StopTest(Pol):
    """P2: a stop during get_file opens no sink; a refused done move after a stop keeps the audio.
    F1: without a stop the audio goes only once the queue accepted done or failed."""

    def test_stop_during_get_file_opens_no_sink(self):
        def check(which):
            self.fresh()
            w = self.worker(Client(b"12345"))
            calls, real_get = [], self.client.get_file
            self.client.download = lambda value, sink: calls.append(value)

            def get_file(plan):
                (w._stop if which == "worker" else w._event(1)).set()
                return real_get(plan)
            self.client.get_file = get_file
            self.q.put(1, doc(1))
            w.step()
            self.assertEqual(calls, [])  # no download ran
            self.assertEqual([n for n in self.left("data", "tg_media")], [])  # no .part opened
        adversarial.each(self, ("worker", "item"), check)

    def test_refused_done_move_after_a_stop_keeps_the_audio(self):
        state = self.root / "talk" / "state" / "telegram_media.jsonl"
        stt = Stt([done("x")])
        w = self.worker(Client(AUDIO), stt)

        def result(job):
            w.stop()
            self.q.close()  # shut closes the queue next: the done move is refused
            return done("x")
        stt.result = result
        self.q.put(1, voice(1))
        w.step()
        self.assertEqual(self.left("talk", "state", "tg_voice"), ["1.ogg"])
        self.q = talk_tg_media_queue.MediaQueue(state)
        self.assertEqual(self.q.get(1).state, "transcribing")  # the restart resumes it with its audio

    def refusing(self, *states):
        real = self.q

        class Refusing:
            def __getattr__(self, name):
                return getattr(real, name)

            def move(self, uid, state, **kw):
                return None if state in states else real.move(uid, state, **kw)
        return real, Refusing()

    def restart(self, q):
        """A new worker over q transcribes the kept audio to done."""
        self.q = q
        stt = Stt([done("y")])
        self.assertTrue(self.worker(Client(AUDIO), stt).step())
        self.assertEqual((q.get(1).state, stt.audio), ("done", [AUDIO]))
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])

    def test_refused_terminal_moves_keep_the_audio_without_a_stop(self):
        real, self.q = self.refusing("done", "failed")
        w = self.worker(Client(AUDIO), Stt([done("x")]))
        real.put(1, voice(1))
        w.step()
        self.assertFalse(w._stop.is_set())
        self.assertEqual(self.left("talk", "state", "tg_voice"), ["1.ogg"])
        self.assertEqual((real.get(1).state, self.lines), ("transcribing", []))
        self.restart(real)

    def test_refused_done_then_accepted_failed_removes_the_audio(self):
        real, self.q = self.refusing("done")
        w = self.worker(Client(AUDIO), Stt([done("x")]))
        real.put(1, voice(1))
        w.step()
        self.assertEqual((real.get(1).state, real.get(1).reason), ("failed", "text"))
        self.assertEqual(self.left("talk", "state", "tg_voice"), [])

    def test_queue_closed_under_the_worker_keeps_the_audio(self):
        state = self.root / "talk" / "state" / "telegram_media.jsonl"
        stt = Stt([done("x")])
        w = self.worker(Client(AUDIO), stt)

        def result(job):
            self.q.close()  # every later move is refused: no stop is set
            return done("x")
        stt.result = result
        self.q.put(1, voice(1))
        w.step()
        self.assertFalse(w._stop.is_set())
        self.assertEqual(self.left("talk", "state", "tg_voice"), ["1.ogg"])
        q = talk_tg_media_queue.MediaQueue(state)
        self.addCleanup(q.close)
        self.assertEqual(q.get(1).state, "transcribing")
        self.restart(q)

    def test_raising_transcriber_fails_error_and_removes_the_audio(self):
        stt = Stt([done("x")])
        w = self.worker(Client(AUDIO), stt)

        def result(job):
            raise RuntimeError("engine")
        stt.result = result
        self.q.put(1, voice(1))
        self.assertTrue(w.step())
        self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "error"))
        self.assertEqual((self.left("talk", "state", "tg_voice"), self.lines), ([], [work.VOICE_LINE]))
        self.assertEqual(w.counts["errors"], 1)


class AckTest(Pol):
    """P3: the cursor is saved before memory changes; a failed save leaves the handle usable."""

    def test_failed_save_keeps_the_handle_for_a_retry(self):
        w = self.worker(Client(b"12345"))
        self.q.put(1, doc(1))
        self.assertTrue(w.step())

        def check(answer):
            cursor = Cursor()
            src = work.MediaSource(self.q, cursor)
            self.assertEqual([i["id"] for i in src.take(5)], ["tg.1"])
            before = (src._after, set(src._acked))
            with mock.patch.object(cursor, "save", answer):
                self.assertFalse(src.ack("tg.1"))
            self.assertEqual((cursor.text, src._after, src._acked), (None, *before))  # nothing committed
            self.assertTrue(src.ack("tg.1"))
            self.assertEqual(cursor.text, "1")
            self.assertFalse(src.ack("tg.1"))  # used once
        adversarial.each(self, (lambda t: False, lambda t: None, lambda t: 1 / 0), check)


class EngineTest(Pol):
    """P4: a resumed note with no engine fails no_engine and its audio goes, by the same link rule."""

    def test_resumed_note_without_engine_removes_its_audio(self):
        self.links()
        def check(layout):
            self.fresh()
            out = self.outside()
            (out / "1.ogg").write_bytes(SECRET)
            path = self.resumed()
            if layout == "plain":
                path.parent.mkdir()
                path.write_bytes(AUDIO)
            else:
                os.symlink(out, path.parent, target_is_directory=True)
            w = self.worker(Client(AUDIO), None)
            self.assertTrue(w.step())
            self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", "no_engine"))
            self.assertFalse(os.path.lexists(path) and layout == "plain")
            self.assertEqual((out / "1.ogg").read_bytes(), SECRET)  # nothing removed through a link
        adversarial.each(self, ("plain", "linked"), check)


class ResumeSizeTest(Pol):
    """P5: resumed audio of 0 bytes or over VOICE_MAX never reaches the transcriber."""

    def test_resumed_audio_out_of_bounds_is_refused(self):
        def check(case):
            size, reason, line = case
            self.fresh()
            self.lines.clear()
            path = self.resumed()
            path.parent.mkdir()
            path.write_bytes(b"")
            os.truncate(path, size)  # sparse: no real 20 MB written
            stt = Stt([done("x")])
            w = self.worker(Client(AUDIO), stt)
            self.assertTrue(w.step())
            self.assertEqual((self.q.get(1).state, self.q.get(1).reason), ("failed", reason))
            self.assertEqual((stt.audio, self.lines), ([], [line]))
            self.assertEqual(self.left("talk", "state", "tg_voice"), [])
        adversarial.each(self, ((0, "empty", work.VOICE_LINE),
                                (work.VOICE_MAX + 1, "size_over_cap", work.SIZE_LINE)), check)


MODULE = Path(work.__file__)
REPO = MODULE.parent.parent


def _inside(path, root):
    """True when path is root or below it (real paths, case-folded; another drive is never inside)."""
    p, r = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _imports(path):
    """Every dotted part and imported name a source file imports (ast, no execution)."""
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for a in node.names:
                names.update(a.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            names.update((node.module or "").split("."))
            names.update(a.name for a in node.names)
    return names


_TRACE = {}  # thread id -> [(event, args)] while trace() is open on that thread
PROCESS = ("subprocess.", "os.system", "os.spawn", "os.exec", "os.posix_spawn", "os.startfile", "_winapi.CreateProcess")
NETWORK = ("socket.", "urllib.", "http.client.")


def _audit(event, args):
    log = _TRACE.get(threading.get_ident())
    if log is not None:
        log.append((event, args))


sys.addaudithook(_audit)  # one process-wide hook (cannot be removed); it only records on a traced thread


@contextlib.contextmanager
def trace():
    """Audit events (open, os.remove, os.rename, os.mkdir, processes, sockets, sqlite3) raised on this thread."""
    me = threading.get_ident()
    _TRACE[me] = log = []
    try:
        yield log
    finally:
        _TRACE.pop(me, None)


def _hits(log, prefixes):
    return [e for e, _ in log if e.startswith(prefixes)]


class GuardTest(Pol):
    """DOKUNULAN KORUMALAR: K33 single writer, K46 ffmpeg boundary and VOICE_MAX (K31) stay as they were."""

    def test_voice_max_is_still_the_k31_cap(self):
        self.assertEqual(work.VOICE_MAX, 20 * 1024 * 1024)
        plans = []
        w = self.worker(Client(AUDIO), Stt([done("x")]),
                        plan=lambda desc, **kw: plans.append(kw) or telegram_client.plan_download(desc, **kw))
        self.q.put(1, voice(1))
        self.assertTrue(w.step())
        self.assertEqual(plans[0]["max_bytes"], 20 * 1024 * 1024)

    def test_k33_the_worker_never_builds_a_queue(self):
        trip = mock.Mock(side_effect=AssertionError("queue built"))
        self.q.put(1, voice(1))
        self.q.put(2, doc(2))
        real = talk_tg_media_queue.MediaQueue
        with mock.patch.object(real, "__init__", trip), \
                mock.patch.object(talk_tg_media_queue, "MediaQueue", trip):  # __init__ catches aliases and type(q)(...)
            w = self.worker(Client(AUDIO), Stt([done("x")]))
            self.assertTrue(w.step())
            self.assertTrue(w.step())
        trip.assert_not_called()
        self.assertNotIn("MediaQueue(", MODULE.read_text(encoding="utf-8"))
        builders = sorted(p.name for p in (REPO / "jarvis").glob("*.py")
                          if p.name != "talk_tg_media_queue.py" and "MediaQueue(" in p.read_text(encoding="utf-8"))
        self.assertEqual(builders, ["talk_tg_wire.py"])  # the one queue of the process

    def test_k46_the_worker_never_runs_ffmpeg(self):
        self.assertTrue({"subprocess", "voice_decode", "shutil", "importlib", "multiprocessing", "asyncio"}
                        .isdisjoint(_imports(MODULE)))
        source = MODULE.read_text(encoding="utf-8")
        self.assertNotIn("ffmpeg", source.lower())
        self.assertNotIn("__import__", source)
        w = self.worker(Client(AUDIO), Stt([done("x")]))
        self.q.put(1, voice(1))
        with trace() as log:  # the audit hook sees every process start, whatever API made it
            self.assertTrue(w.step())
        self.assertEqual(_hits(log, PROCESS), [])
        self.assertEqual(self.q.get(1).state, "done")


class IsolationTest(Pol):
    """negative_tests: no network, no Telegram call (fakes only), temp dirs only, never data/jarvis.db or the real talk/."""

    def run_all(self):
        """One document and one voice note through the worker (on this thread).

        Sets self.log (audit events) and returns (call, path) for every path a file call named: audit open,
        os.remove, os.rename (os.replace too), os.mkdir, os.rmdir, plus spied os.lstat / os.stat, which raise none."""
        me, seen, real = threading.get_ident(), [], {n: getattr(os, n) for n in ("lstat", "stat")}

        def spy(name):
            def call(p, *a, **kw):
                if threading.get_ident() == me and isinstance(p, (str, bytes, os.PathLike)):
                    seen.append((name, Path(os.fsdecode(p))))
                return real[name](p, *a, **kw)
            return call
        stt = Stt([done("x")])
        w = self.worker(Client(AUDIO), stt)
        self.q.put(1, voice(1))
        self.q.put(2, doc(2, size=len(AUDIO)))  # the fake serves the same bytes to both
        with mock.patch.object(os, "lstat", spy("lstat")), mock.patch.object(os, "stat", spy("stat")), \
                trace() as self.log:
            self.assertTrue(w.step())
            self.assertTrue(w.step())
        self.assertEqual((self.q.get(1).state, self.q.get(2).state), ("done", "done"))
        self.assertEqual(stt.audio, [AUDIO])
        for event, args in self.log:
            n = 2 if event == "os.rename" else 1 if event in ("open", "os.remove", "os.mkdir", "os.rmdir") else 0
            seen += [(event, Path(os.fsdecode(a))) for a in args[:n] if isinstance(a, (str, bytes, os.PathLike))]
        return seen

    def test_no_network(self):
        trip = mock.Mock(side_effect=AssertionError("network"))
        with mock.patch("urllib.request.urlopen", trip), mock.patch("http.client.HTTPConnection.connect", trip), \
                mock.patch("socket.socket.connect", trip), mock.patch("socket.create_connection", trip):
            self.run_all()
        trip.assert_not_called()
        self.assertEqual(_hits(self.log, NETWORK), [])  # raw socket / getaddrinfo / urlopen audit events too

    def test_no_telegram_call_only_the_fake_client(self):
        trip = mock.Mock(side_effect=AssertionError("telegram"))
        with mock.patch.object(telegram_client, "_default_transport", trip), \
                mock.patch.object(telegram_client, "default_opener", trip), \
                mock.patch.object(telegram_client.TelegramClient, "__init__", trip):
            self.run_all()
        trip.assert_not_called()
        self.assertEqual(sorted(self.client.seen), ["doc-2", "voice-1"])  # the fake answered every get_file

    def test_temp_dirs_only(self):
        seen = self.run_all()
        self.assertIn("open", {op for op, _ in seen})
        for op, p in seen:  # every call stays under the test root; path resolution may lstat the root's own parents
            ok = _inside(p, self.root) or (op in ("lstat", "stat") and _inside(self.root, p))
            self.assertTrue(ok, f"{op} {str(p)[:80]}")
        self.assertTrue(_inside(self.root, tempfile.gettempdir()))  # the root itself is a temp dir

    def test_never_opens_the_live_db_or_the_real_talk_folder(self):
        trip = mock.Mock(side_effect=AssertionError("sqlite"))
        with mock.patch("sqlite3.connect", trip):
            seen = self.run_all()
        trip.assert_not_called()
        self.assertEqual(_hits(self.log, ("sqlite3.",)), [])  # any sqlite3 import path, not only the patched name
        for _, p in seen:
            self.assertNotIn("jarvis.db", p.name)
            self.assertFalse(_inside(p, REPO / "data") or _inside(p, REPO / "talk"), str(p)[:80])


if __name__ == "__main__":
    import unittest
    unittest.main()
