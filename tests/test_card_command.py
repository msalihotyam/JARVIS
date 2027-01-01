"""CARDSHELL1: the brain's one command. No card, no run; one approval on the PC runs it once.

The real guard, runner, ledger, card store, tap check and screen over a temp box; only the process start is fake.
"""

import json
import os
import subprocess
import sys
import threading
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from jarvis import card_command, card_grant, card_grant_store, cmd_run, dora_screen, shell_card
from jarvis import talk_card, talk_card_source, talk_card_store
from jarvis.card_command import Answer, Refused
from jarvis.card_flow import CardFlow
from tests import test_shell_card
from tests.test_cmd_run import FakeChild
from tests.test_dora_screen import GH, SYNTH, write_list

HELD = "exit code {}\n[output withheld ({} bytes read): it was cut, is not plain text or did not pass the privacy screen]"
LATE = "Komut çalıştırılmadı: bu onayın süresi geçmiş ya da istek artık yok."


def ref(n=1):
    return f"cmd-{n:032x}"


class Case(test_shell_card.Base):
    def setUp(self):
        super().setUp()
        self.box, self.ledger = self.root / "box", self.root / "grants.jsonl"
        deny = mock.patch.object(dora_screen, "DENY_PATH", write_list(self.root, SYNTH))
        deny.start()
        self.addCleanup(deny.stop)
        self.now, self.rows, self.taps, self.seeds = 1000.0, [], 0, 0
        self.spawn, self.shows = test_shell_card.EnvSpawn(), True
        self.me, self.living = (str(os.getpid()), card_command.born_of(os.getpid())), True
        self.broker = self.make()
        self.flow = self.flow_of(self.broker)
        self.broker.poll(self.flow.create)  # the first round only clears the box

    def bytes_of(self, size):
        self.seeds += 1
        return self.seeds.to_bytes(size, "big")

    def make(self, **kw):
        parts = {"card": shell_card.card, "run": shell_card.run_card, "spawn": self.spawn, "screen": dora_screen.screen,
                 "alive": lambda *asker: self.living and card_command.alive(*asker), "wall": lambda: 1766570000.0 + self.now, "clock": lambda: self.now, "random_bytes": self.bytes_of, **kw}
        return card_command.Broker(str(self.box), str(self.ledger), (), **parts)

    def flow_of(self, broker):
        def write_row(row):
            self.rows.append(row)
            broker.seen(card_command.ref_of(row["text"]), row["card_id"], row["state"])
            return self.shows

        def action(ref_, digest):
            self.outcome = broker.approve(ref_, digest)
            return self.outcome.done
        store = talk_card_store.open_store(self.root / f"cards{len(self.rows)}.jsonl")
        return CardFlow(store=store, card_api=talk_card, check_tap=talk_card_source.check_tap, write_row=write_row,
                        actions={card_command.KIND: action}, clock=lambda: 1766570000.0 + self.now,
                        random_bytes=self.bytes_of, ttl=3600.0)

    def leave(self, command="Write-Output ok", n=1, **changes):
        """An ask as the client leaves it; changes make it an odd one."""
        record = {"v": 1, "id": ref(n), "command": command, "shell": "powershell", "folder": self.wd,
                  "pid": self.me[0], "born": self.me[1], **changes}
        return self.put(card_command._encode(record), n)

    def put(self, data, n=1):
        path = self.box / f"{ref(n)}.ask.json"
        path.write_bytes(data)
        return path

    def poll(self):
        self.broker.poll(self.flow.create)

    def answer(self, n=1):
        path = self.box / f"{ref(n)}.out.json"
        if not path.exists():
            return None
        record = json.loads(path.read_bytes())
        self.assertEqual((record["v"], record["id"]), (1, ref(n)))
        return record["status"], record["text"]

    def carded(self, command="Write-Output ok", n=1):
        self.leave(command, n)
        self.poll()
        self.assertEqual(self.rows[-1]["state"], "PENDING")
        return self.rows[-1]["card_id"]

    def tap(self, card_id, choice="approve", source="pc"):
        self.taps += 1
        return self.flow.tap({"card_id": card_id, "choice": choice, "source": source, "sequence": self.taps})

    def ran(self, child=None, **kw):
        """Card, approve and answer of one run with these broker parts."""
        self.spawn = test_shell_card.EnvSpawn(child)
        self.broker = self.make(**{"spawn": self.spawn, **kw})
        self.flow = self.flow_of(self.broker)
        (self.box / f"{ref()}.out.json").unlink(missing_ok=True)  # the client of the run before has read its answer
        self.poll()
        self.tap(self.carded())
        return self.answer()

    def assert_no_run(self, status, n=1, text=""):
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.answer(n), (status, text))
        self.assertFalse((self.box / f"{ref(n)}.ask.json").exists())


class NegativeTest(Case):
    def test_no_card_no_run(self):
        self.leave()
        got = self.broker.approve(ref(), "0" * 64)  # asked for, but no card was made
        self.assertEqual((got.done, got.line), (False, LATE))
        self.poll()
        self.poll()
        self.assertEqual(len(self.rows), 1)  # the card is up, nobody tapped
        self.assertEqual((self.spawn.calls, self.answer(), self.ledger.exists()), ([], None, False))

    def test_a_card_that_was_never_shown_cannot_run(self):
        self.leave()
        digests = []

        def create(_kind, _text, ref_, digest):  # approved from inside create, before any row
            digests.append(self.broker.approve(ref_, digest))
            return NS(verdict="created", reason="")
        self.broker.poll(create)
        self.assertEqual([got.line for got in digests], [LATE])
        self.assertEqual(self.spawn.calls, [])

    def test_changed_command_is_refused(self):
        card_id = self.carded()
        self.leave("Write-Output other")
        self.assertEqual(self.tap(card_id).verdict, "failed")
        self.assertEqual(self.outcome.line, "Komut çalıştırılmadı: changed.")
        self.assert_no_run("changed")
        self.assertFalse(self.ledger.exists())  # refused before a grant was written

    def test_a_changed_environment_is_refused_by_the_digest(self):
        card_id = self.carded()
        with mock.patch.dict(os.environ, {"TEMP": r"C:\t2"}):
            self.tap(card_id)
        self.assert_no_run("changed")

    def test_a_wrong_digest_or_ref_is_refused_and_the_card_stays_good(self):
        card_id = self.carded()
        digest = self.broker._job.card["digest"]
        for ref_, digest_ in ((ref(2), digest), (ref(), "0" * 64), (None, digest), (ref(), None)):
            with self.subTest(ref=ref_, digest=digest_):
                self.assertEqual(self.broker.approve(ref_, digest_).line, LATE)
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.tap(card_id).verdict, "approved")

    def test_reused_grant_is_refused(self):
        card_id = self.carded()
        digest = self.broker._job.card["digest"]
        self.assertEqual(self.tap(card_id).verdict, "approved")
        self.assertEqual(self.tap(card_id).verdict, "refused")
        self.assertEqual(self.broker.approve(ref(), digest).line, LATE)
        self.assertEqual(len(self.spawn.calls), 1)
        # the same card id on a new ask: the ledger has given it its one grant, after a restart too
        self.broker = self.make()
        self.poll()
        self.leave(n=2)
        self.broker.poll(lambda _k, _t, ref_, _d: self.broker.seen(ref_, card_id, "PENDING") or NS(verdict="created"))
        self.assertFalse(self.broker.approve(ref(2), digest).done)
        self.assertEqual((len(self.spawn.calls), self.answer(2)), (1, ("not_run", "")))

    def test_phone_tap_is_refused(self):
        card_id = self.carded()
        for source in ("telegram", "phone", None):
            with self.subTest(source=source):
                self.assertEqual(self.tap(card_id, source=source).verdict, "refused")
        self.assertEqual((self.spawn.calls, self.answer()), ([], None))
        self.assertEqual(self.tap(card_id).verdict, "approved")  # the PC still decides

    def test_rejected_card_runs_nothing(self):
        self.tap(self.carded(), "reject")
        self.assert_no_run("rejected")

    def test_a_withdrawn_ask_runs_nothing(self):
        card_id = self.carded()
        (self.box / f"{ref()}.ask.json").unlink()
        self.tap(card_id)
        self.assert_no_run("withdrawn")

    def test_an_ask_withdrawn_before_its_round_gets_no_card(self):
        self.leave()
        with mock.patch.object(card_command, "_read", return_value=None):
            self.poll()
        self.assertEqual((self.rows, self.answer()), ([], None))

    def test_a_late_tap_runs_nothing(self):
        card_id = self.carded()
        self.now += card_command.APPROVE_S
        self.assertEqual(self.tap(card_id).verdict, "failed")
        self.assertEqual((self.outcome.line, self.spawn.calls), (LATE, []))
        self.assert_no_run("not_run")

    def test_an_ask_expires_when_nobody_taps(self):
        card_id = self.carded()
        self.now += card_command.APPROVE_S
        self.poll()
        self.assert_no_run("expired")
        self.tap(card_id)
        self.assertEqual((self.outcome.line, self.spawn.calls), (LATE, []))

    def test_a_tap_just_in_time_runs(self):
        card_id = self.carded()
        self.now += card_command.APPROVE_S - 0.01
        self.poll()
        self.assertEqual(self.tap(card_id).verdict, "approved")

    def test_a_ledger_that_does_not_take_the_grant_stops_the_run(self):
        card_id = self.carded()
        with mock.patch.object(card_grant_store, "commit", return_value=card_grant_store.Refused("failed")):
            self.tap(card_id)
        self.assert_no_run("not_run")

    def test_a_corrupt_ledger_stops_the_run(self):
        card_id = self.carded()
        self.ledger.write_bytes(b"not a record\n")
        self.tap(card_id)
        self.assert_no_run("not_run")

    def test_a_runner_that_raises_is_an_unknown_outcome(self):
        self.broker = self.make(run=mock.Mock(side_effect=RuntimeError("C:\\secret")))
        self.flow = self.flow_of(self.broker)
        self.poll()
        self.tap(self.carded())
        self.assert_no_run("unknown_outcome")

    def test_a_withdrawn_ask_does_not_stop_the_round(self):
        self.leave()
        self.leave("Write-Output two", 2)
        real = card_command._read
        with mock.patch.object(card_command, "_read", lambda path, cap: None if ref(1) in str(path) else real(path, cap)):
            self.poll()
        self.assertEqual([card_command.ref_of(row["text"]) for row in self.rows], [ref(2)])
        self.assertIsNone(self.answer(1))


class AskTest(Case):
    def refused(self, status, n=1):
        self.poll()
        self.assert_no_run(status, n)
        self.assertEqual(self.rows, [])

    def test_only_the_exact_record_is_an_ask(self):
        good = card_command._encode({"v": 1, "id": ref(), "command": "dir", "shell": "cmd", "folder": self.wd,
                                     "pid": self.me[0], "born": self.me[1]})
        odd = {
            "not json": b"{", "empty": b"", "list": b"[]", "deep": b"[" * 60000,
            "other id": good.replace(ref().encode(), ref(2).encode()),
            "spaces": good.replace(b":", b": "), "second key": good[:-1] + b',"v":1}',
            "bool version": good.replace(b'"v":1', b'"v":true'), "version 2": good.replace(b'"v":1', b'"v":2'),
            "number": good.replace(b'"dir"', b"1"), "extra": good[:-1] + b',"why":"x"}',
            "missing": good.replace(b',"v":1', b""),
            "no asker": good.replace(b'"pid":"%s",' % self.me[0].encode(), b""),
            "pid as a number": good.replace(b'"%s"' % self.me[0].encode(), self.me[0].encode()), "bad bytes": good.replace(b"dir", b"\xff"),
            "too big": good.replace(b"dir", b"d" * card_command.MAX_ASK),
            "one byte over": good.replace(b"dir", b"d" * (card_command.MAX_ASK + 4 - len(good)), 1)}
        self.assertEqual(len(odd["one byte over"]), card_command.MAX_ASK + 1)
        for n, (name, data) in enumerate(odd.items(), 1):
            with self.subTest(name):
                path = self.put(data.replace(ref().encode(), ref(n).encode()) if name != "other id" else data, n)
                self.poll()
                self.assertEqual((self.answer(n), path.exists()), (("bad_request", ""), False))
        self.assertEqual((self.rows, self.spawn.calls), ([], []))

    def test_other_files_in_the_box_are_left_alone(self):
        names = ("notes.txt", "cmd-1.ask.json", ref() + ".ask.json.bak", "x" + ref() + ".ask.json")
        for name in names:
            (self.box / name).write_bytes(b"x")
        self.poll()
        self.assertEqual(sorted(os.listdir(self.box)), sorted(names))

    def test_a_command_the_card_cannot_show_exactly_is_refused(self):
        for n, odd in enumerate(("\n", "\t", "\r", "\0", "\u00a0", "\u00ad", "\u200b", "\u202e", "\u0430", "e\u0301", "\u2028"), 1):
            with self.subTest(odd=ascii(odd)):
                self.leave("Write-Output a" + odd, n)
                self.refused("not_showable", n)

    def test_a_folder_the_card_cannot_show_exactly_is_refused(self):
        folder = self.root / "work\u0430"
        folder.mkdir()
        self.leave(folder=str(folder))
        self.refused("not_showable")

    def test_the_guards_refusals_reach_the_brain_by_code(self):
        for n, (code, changes) in enumerate((("bad_shell", {"shell": "bash"}), ("bad_workdir", {"folder": "work"}),
                                             ("needs_admin", {"command": "runas /user:x notepad"}),
                                             ("forbidden", {"command": "bcdedit /set testsigning on"})), 1):
            with self.subTest(code):
                self.leave(n=n, **changes)
                self.refused(code, n)

    def test_an_unknown_refusal_is_only_not_run(self):
        for n, got in enumerate((NS(refused_reason="C:\\secret"), NS(refused_reason=["forbidden"]), None), 1):
            with self.subTest(got=got):
                self.broker._card = lambda *_a, got=got: got
                self.leave(n=n)
                self.refused("not_run", n)

    def test_a_second_ask_while_one_waits_is_busy(self):
        card_id = self.carded()
        self.leave("Write-Output two", 2)
        self.poll()
        self.assert_no_run("busy", 2)
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(self.tap(card_id).verdict, "approved")
        self.carded(n=3)  # the box is free again

    def test_a_card_too_long_to_show_is_refused(self):
        self.leave("Write-Output " + "a" * 1990)
        self.refused("too_long")

    def test_a_card_nobody_saw_is_refused(self):
        self.shows = False
        self.leave()
        self.poll()
        self.assert_no_run("not_run")
        self.assertIsNone(self.broker._job)

    def test_what_an_earlier_service_left_is_answered_not_run(self):
        self.leave()
        for name in (ref(5) + ".ask.part", ref(5) + ".out.part", ref(5) + ".out.json"):
            (self.box / name).write_bytes(b"x")
        (self.box / "notes.txt").write_bytes(b"x")
        self.broker = self.make()
        self.refused("restarted")
        kept = [f"{ref()}.out.json", f"{ref(5)}.out.json", "notes.txt"]  # its client may not have read that answer yet
        for wait, names in ((0, kept), (card_command.CLIENT_WAIT_S - 1, kept), (1, [kept[0], kept[2]])):
            self.now += wait
            self.poll()
            self.assertEqual(sorted(os.listdir(self.box)), names)

    def test_an_approved_row_does_not_end_the_ask(self):
        card_id = self.carded()
        self.broker.seen(ref(), card_id, "APPROVED")
        self.assertIsNone(self.answer())
        self.assertEqual(self.tap(card_id).verdict, "approved")

    def test_an_answered_ask_that_cannot_be_removed_is_not_asked_again(self):
        with mock.patch.object(card_command, "_drop"):
            card_id = self.carded()
            self.tap(card_id)
            self.poll()
        self.assertTrue((self.box / f"{ref()}.ask.json").exists())
        self.assertEqual((len(self.spawn.calls), [row["state"] for row in self.rows]), (1, ["PENDING", "APPROVED"]))

    def test_rows_of_other_cards_change_nothing(self):
        card_id = self.carded()
        for ref_ in (ref(2), None):
            self.broker.seen(ref_, "card-" + "b" * 32, "REJECTED")
        self.assertEqual(self.broker._job.card_id, card_id)
        self.assertIsNone(self.answer())

    def test_poll_never_raises(self):
        self.leave()
        self.broker.poll(mock.Mock(side_effect=RuntimeError("x")))
        self.assertEqual(self.spawn.calls, [])

    def test_card_that_cannot_be_made_ends_the_job(self):
        def odd(result):
            return lambda *_args: result
        for n, create in enumerate((mock.Mock(side_effect=RuntimeError("x")), odd(None), odd(NS()), odd(NS(verdict="refused"))), 1):
            with self.subTest(n=n):
                self.leave(n=n)
                self.broker.poll(create)
                self.assertIsNone(self.broker._job)
                self.assert_no_run("not_run", n)
        self.carded(n=9)  # the next ask is not told "busy"

    def test_a_card_part_that_raises_answers_the_ask(self):
        self.broker = self.make(card=mock.Mock(side_effect=RuntimeError("x")))
        self.flow = self.flow_of(self.broker)
        self.poll()
        self.leave()
        self.poll()
        self.assertEqual(self.rows, [])
        self.assert_no_run("not_run")

    def test_neg_a_create_that_raises_leaves_no_pending_card(self):
        def shown(result):
            def create(*args):
                self.flow.create(*args)  # its row is out, then it fails
                if result is None:
                    raise RuntimeError("late")
                return result
            return create
        for n, result in enumerate((None, NS(verdict="refused", reason="x")), 1):
            with self.subTest(n=n):
                self.leave(n=n)
                ended = []
                self.broker.poll(shown(result), ended.append)
                self.assertEqual((self.rows[-1]["state"], ended), ("PENDING", [self.rows[-1]["card_id"]]))
                self.assertIsNone(self.broker._job)
                self.tap(ended[0])
                self.assertEqual(self.outcome.line, LATE)
                self.assert_no_run("not_run", n)

    def test_neg_only_a_shown_card_is_closed_when_create_raises(self):
        ended = []
        self.leave()
        self.broker.poll(mock.Mock(side_effect=RuntimeError("x")), ended.append)  # no row went out
        self.leave(n=2)

        def create(_kind, _text, ref_, _digest):
            self.broker.seen(ref_, "card-" + "a" * 32, "PENDING")
            self.broker.seen(ref_, "card-" + "a" * 32, "REJECTED")  # the card has its last row already
            raise RuntimeError("late")
        self.broker.poll(create, ended.append)
        self.assertEqual((ended, self.answer(), self.answer(2)), ([], ("not_run", ""), ("rejected", "")))
        self.leave(n=3)
        self.broker.poll(lambda _kind, _text, ref_, _digest: self.broker.seen(ref_, "card-" + "c" * 32, "PENDING"))
        self.assertEqual(self.answer(3), ("not_run", ""))  # a caller without ended is no error

    def test_a_tap_inside_a_create_that_raises_keeps_its_answer(self):
        self.leave()

        def create(_kind, _text, ref_, digest):
            self.broker.seen(ref_, "card-" + "a" * 32, "PENDING")
            self.outcome = self.broker.approve(ref_, digest)
            raise RuntimeError("late")
        self.broker.poll(create)
        self.assertTrue(self.outcome.done)
        self.assertEqual((len(self.spawn.calls), self.answer()[0]), (1, "done"))

    def test_removed_ask_file_is_noticed(self):
        path = self.box / f"{ref()}.ask.json"
        self.carded()
        ended = []
        self.broker.poll(self.flow.create, ended.append)
        self.assertEqual((ended, self.answer()), ([], None))  # the file is there: the card stays
        path.unlink()
        for _ in range(2):
            self.broker.poll(self.flow.create, ended.append)
        self.assertEqual(ended, [self.rows[0]["card_id"]])
        self.assertIsNone(self.broker._job)
        self.assert_no_run("withdrawn")
        self.tap(ended[0])
        self.assertEqual((self.outcome.line, self.spawn.calls), (LATE, []))
        self.carded(n=2)  # the next ask gets its card

    def test_an_ask_file_that_cannot_be_read_is_not_gone(self):
        card_id = self.carded()
        self.leave(n=2)
        real, ended, held = card_command._read, [], []

        def read(path, cap):
            if ref() in path:
                held.append(os.path.basename(path))
                raise PermissionError("held")
            return real(path, cap)
        with mock.patch.object(card_command, "_read", read):
            self.broker.poll(self.flow.create, ended.append)
        self.assertIn(f"{ref()}.ask.json", held)  # the error was met: the card's ask was looked at
        self.assertEqual((ended, self.answer(), self.answer(2)), ([], None, ("busy", "")))  # the round went on
        self.assertEqual(self.tap(card_id).verdict, "approved")

    def test_the_card_shows_all_that_runs(self):
        self.carded("Write-Output one; Write-Output two")
        text = self.rows[0]["text"]
        self.assertTrue(text.startswith(f"command {ref()}\n{self.broker._job.card['digest']}\n\n"))
        self.assertTrue(text.endswith(f"\nKabuk: powershell\nKlasör: {self.wd}\nKomut (34 karakter):\n"
                                      "Write-Output one; Write-Output two"))

    def test_ref_of_reads_only_a_command_row(self):
        self.assertEqual(card_command.ref_of(f"command {ref()}\nx"), ref())
        for odd in (None, 1, b"command", "", f"start {ref()}\n", f"command {ref()}", f" command {ref()}\n", "command x\n"):
            with self.subTest(odd=odd):
                self.assertIsNone(card_command.ref_of(odd))


class RunTest(Case):
    """What the one run gives back, and what ends it early."""

    def test_approved_command_runs_once(self):
        steps = []

        def sleep(_seconds):  # the client waits; the service moves on: a round, a tap, a round, a second tap
            if not steps:
                self.poll()
                self.assertEqual(self.spawn.calls, [])
            elif len(steps) == 1:
                self.assertEqual(self.tap(self.rows[0]["card_id"]).verdict, "approved")
            steps.append(len(self.spawn.calls))
        ask = card_command.make_client(str(self.box), clock=lambda: self.now, sleep=sleep, random_bytes=self.bytes_of)
        got = ask("Write-Output ok", "powershell", self.wd)
        self.assertEqual(got, Answer("exit code 0\n[stdout]\nok\n[stderr]\n"))
        self.assertEqual(steps, [0, 1])
        self.assertEqual((self.outcome.done, self.outcome.line), (True, "Komut çalıştı ve bitti."))
        self.tap(self.rows[0]["card_id"])
        self.poll()
        self.assertEqual((len(self.spawn.calls), len(self.rows)), (1, 2))
        self.assertEqual(self.spawn.calls[0][1], self.wd)
        self.assertEqual(os.listdir(self.box), [])
        book = card_grant_store.load(str(self.ledger))
        self.assertIsInstance(book, card_grant.Book)
        self.assertEqual(self.ledger.read_bytes().count(b"\n"), 3)  # issued, started, ended

    def test_output_passes_dora_screen(self):
        for out, err in ((GH.encode(), b""), (b"ok", GH.encode())):
            with self.subTest(out=len(out)):
                self.assertEqual(self.ran(FakeChild(out, err, 0)), ("done", HELD.format(0, len(out + err))))

    def test_only_a_clear_yes_of_the_screen_lets_output_through(self):
        held = ("done", HELD.format(0, 2))
        for odd in ((1, ""), (True, "x"), (True, None), (False, ""), None, ()):
            with self.subTest(odd=odd):
                self.assertEqual(self.ran(screen=lambda _text, odd=odd: odd), held)
        self.assertEqual(self.ran(screen=mock.Mock(side_effect=RuntimeError)), held)

    def test_exit_code_and_a_cut_are_told(self):
        self.assertEqual(self.ran(FakeChild(b"", b"bad", 3)), ("done", "exit code 3\n[stdout]\n\n[stderr]\nbad"))
        status, text = self.ran(FakeChild(b"a" * (card_command.OUT_CAP + 1), b"", 3))
        self.assertEqual((status, text), ("done", HELD.format(3, card_command.OUT_CAP)))

    def test_a_lost_run_is_never_called_done(self):
        lost = FakeChild(b"half", b"", 0, wait_error=OSError("lost"))
        self.assertEqual(self.ran(lost), ("unknown_outcome", ""))
        self.assertEqual((self.outcome.done, len(self.spawn.calls)), (False, 1))
        self.assertEqual(self.outcome.line, "Komut başlamış olabilir; sonucu bilinmiyor, yeniden çalıştırılmadı.")
        self.assertEqual(self.ran(spawn=test_shell_card.EnvSpawn(error=OSError("no"))), ("unknown_outcome", ""))

    def test_nothing_starts_after_close(self):
        card_id = self.carded()
        self.broker.close()
        self.tap(card_id)
        self.assertEqual((self.outcome.line, self.spawn.calls), (LATE, []))
        self.leave(n=2)
        self.poll()
        self.assertIsNone(self.answer(2))
        self.assertFalse(any(ref(2) in row["text"] for row in self.rows))

    def test_a_second_approval_during_the_run_is_late(self):
        again = []

        def run(*args, **kw):
            job = self.broker._job
            again.append(self.broker.approve(job.ref, job.card["digest"]).line)
            return shell_card.run_card(*args, **kw)
        self.assertEqual((self.ran(run=run)[0], again, len(self.spawn.calls)), ("done", [LATE], 1))

    def test_nothing_ends_an_ask_that_runs(self):
        def run(*args, **kw):
            out = shell_card.run_card(*args, **kw)
            self.broker.seen(ref(), self.rows[-1]["card_id"], "REJECTED")
            self.now += card_command.APPROVE_S
            self.poll()
            self.assertIsNone(self.answer())
            return out
        self.assertEqual(self.ran(run=run)[0], "done")

    def test_a_used_card_gets_no_second_grant(self):
        card_id = self.carded()
        job = self.broker._job
        self.tap(card_id)
        self.assertIsNone(self.broker._grant(job))

    def test_a_close_just_before_the_start_wins(self):
        def run(*args, **kw):
            self.broker.close()
            return shell_card.run_card(*args, **kw)
        self.assertEqual(self.ran(run=run), ("unknown_outcome", ""))
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.outcome.line, "Komut başlamış olabilir; sonucu bilinmiyor, yeniden çalıştırılmadı.")

    def test_close_ends_the_running_command(self):
        case, at_close = self, []

        class Child(FakeChild):
            def wait(self, *args, **kw):
                case.broker.close()
                at_close.append(self.kills)
                return super().wait(*args, **kw)
        child = Child(b"half", b"", 0)
        self.assertEqual(self.ran(child), ("unknown_outcome", ""))
        self.assertGreaterEqual(child.kills, 1)
        self.assertEqual(at_close, [1])  # by close itself, before the runner's own clean-up

    def test_close_after_the_run_ends_no_process(self):
        child = FakeChild(b"ok", b"", 0)
        self.assertEqual(self.ran(child)[0], "done")
        before = child.kills
        self.broker.close()
        self.assertEqual(child.kills, before)

    def test_kill_tree_runs_one_at_a_time(self):
        inside, most = [], []

        def kill_tree():
            inside.append(1)
            most.append(len(inside))
            gate.wait(0.05)
            inside.pop()
        gate = threading.Event()
        child = card_command._Child(NS(stdout=None, stderr=None, wait=None, kill_tree=kill_tree))
        threads = [threading.Thread(target=child.kill_tree) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(most, [1, 1, 1, 1])

    def test_two_approvals_at_once_run_once(self):
        self.carded()
        job, barrier, got = self.broker._job, threading.Barrier(4), []

        def press():
            barrier.wait(10)
            got.append(self.broker.approve(job.ref, job.card["digest"]).done)
        threads = [threading.Thread(target=press) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual((sorted(got), len(self.spawn.calls)), ([False, False, False, True], 1))


class ClientTest(Case):
    """The tool process's side over the same box; the service's answers are written by hand."""

    def ask(self, command="Write-Output ok", reply=None, shell="powershell"):
        """One ask whose first wait lets reply(ref) act; each wait takes a minute."""
        self.waits = []

        def sleep(_seconds):
            self.now += 60
            if len(self.waits) > 20:
                raise RuntimeError("waits for ever")
            name, = (name for name in os.listdir(self.box) if name.endswith(".ask.json"))
            if not self.waits and reply:
                reply(name[:36])
            self.waits.append(name)
        return card_command.make_client(str(self.box), clock=lambda: self.now, sleep=sleep,
                                        random_bytes=self.bytes_of)(command, shell, self.wd)

    def reply(self, status="done", text="x", **changes):
        def act(ref_):
            data = card_command._encode({"v": 1, "id": ref_, "status": status, "text": text, **changes})
            self.assertTrue(card_command._publish(str(self.box), ref_ + ".out", data))
        return act

    def test_no_box_is_command_off(self):
        self.box.rmdir()
        self.assertEqual(self.ask(), Refused("command_off"))
        self.assertFalse(self.box.exists())

    def test_nothing_is_left_when_nobody_answers(self):
        self.assertEqual(self.ask(), Refused("no_answer"))
        self.assertEqual(len(self.waits), 7)  # 390 seconds of a minute each
        self.assertEqual(os.listdir(self.box), [])

    def held_ask(self):
        """os.unlink fails for every ask file, as while another process holds it; the names it was asked for."""
        real, tried = os.unlink, []

        def unlink(path, *args, **kw):
            if str(path).endswith(".ask.json"):
                tried.append(os.path.basename(path))
                raise PermissionError("held")
            return real(path, *args, **kw)
        return mock.patch.object(card_command.os, "unlink", unlink), tried

    def given_up(self, reply=None):
        """The id of an ask whose client gave up and could not remove the file."""
        held, tried = self.held_ask()
        with held:
            self.assertEqual(self.ask(reply=reply), Refused("no_answer"))
        self.assertEqual(tried, [self.waits[0]])  # the error was met
        self.assertTrue((self.box / self.waits[0]).exists())
        return self.waits[0][:36]

    def test_neg_a_tap_after_a_failed_unlink_runs_nothing(self):
        taken = self.given_up(reply=lambda _ref: self.poll())
        self.now -= 360  # back to the minute the card was made in: it is still good
        self.tap(self.rows[0]["card_id"])
        self.assertEqual(self.outcome.line, "Komut çalıştırılmadı: withdrawn.")
        self.assertEqual((self.spawn.calls, [row["state"] for row in self.rows][0]), ([], "PENDING"))
        self.assertEqual(os.listdir(self.box), [f"{taken}.out.json"])  # the ask and the word that it is off are gone

    def test_neg_a_failed_unlink_ends_the_card_and_makes_no_new_one(self):
        self.given_up(reply=lambda _ref: self.poll())
        self.now -= 360
        ended = []
        self.broker.poll(self.flow.create, ended.append)
        self.assertEqual((ended, self.broker._job), ([self.rows[0]["card_id"]], None))
        self.given_up()  # one the service had not seen yet
        self.poll()
        self.assertEqual((len(self.rows), self.broker._job, self.spawn.calls), (1, None, []))

    def test_neg_an_ask_taken_back_between_tap_and_start_does_not_run(self):
        card_id = self.carded()
        real = self.broker._claim

        def claim(ref_):
            (self.box / f"{ref_}.gone").write_bytes(b"")
            return real(ref_)
        with mock.patch.object(self.broker, "_claim", claim):
            self.tap(card_id)
        self.assert_no_run("withdrawn")

    def test_neg_a_take_back_that_cannot_be_read_runs_nothing(self):
        card_id, real, held = self.carded(), card_command._read, []

        def read(path, cap):
            if path.endswith(".gone"):
                held.append(path)
                raise PermissionError("held")
            return real(path, cap)
        with mock.patch.object(card_command, "_read", read):
            self.tap(card_id)
        self.assertEqual(len(held), 1)
        self.assert_no_run("not_run")

    def test_neg_a_take_back_that_cannot_be_written_does_not_raise(self):
        real = open

        def broken(path, mode="r", *args, **kw):
            if str(path).endswith(".gone"):
                raise PermissionError("full")
            return real(path, mode, *args, **kw)
        with mock.patch.object(card_command, "open", broken, create=True):
            taken = self.given_up()
        self.assertEqual(os.listdir(self.box), [f"{taken}.ask.json"])

    def test_the_next_service_clears_a_take_back(self):
        taken = self.given_up()
        self.assertEqual(sorted(os.listdir(self.box)), [f"{taken}.ask.json", f"{taken}.gone"])
        self.broker = self.make()
        self.poll()
        self.assertEqual((os.listdir(self.box), self.rows), ([f"{taken}.out.json"], []))

    def test_the_next_service_clears_a_take_back_without_its_ask(self):
        self.box.mkdir(exist_ok=True)
        (self.box / f"{ref(5)}.gone").touch()
        self.broker = self.make()
        self.poll()
        self.assertEqual((os.listdir(self.box), self.rows), ([], []))

    def test_every_code_of_the_service_passes_and_no_other(self):
        for code in sorted(card_command.CODES):
            with self.subTest(code):
                self.assertEqual(self.ask(reply=self.reply(code, "")), Refused(code))
        self.assertEqual(self.ask(reply=self.reply("C:\\secret")), Refused("no_answer"))
        self.assertEqual(self.ask(reply=self.reply()), Answer("x"))
        self.assertEqual(os.listdir(self.box), [])

    def test_only_the_exact_record_is_an_answer(self):
        for changes in ({"v": 2}, {"v": True}, {"id": ref(99)}, {"text": 1}, {"more": "x"}, {"status": None}):
            with self.subTest(changes=changes):
                self.assertEqual(self.ask(reply=self.reply(**changes)), Refused("no_answer"))
        for data in (b"", b"{", b"[]", b"[" * 100_000, b" " * (card_command.MAX_ANSWER + 1), b"\xff"):
            with self.subTest(data=data[:10], size=len(data)):
                got = self.ask(reply=lambda ref_, data=data: (self.box / f"{ref_}.out.json").write_bytes(data))
                self.assertEqual(got, Refused("no_answer"))
        room = card_command.MAX_ANSWER - len(card_command._encode({"v": 1, "id": ref(), "status": "done", "text": ""}))
        self.assertEqual(self.ask(reply=self.reply(text="x" * (room + 1))), Refused("no_answer"))
        self.assertEqual(self.ask(reply=self.reply(text="x" * room)), Answer("x" * room))
        self.assertEqual(os.listdir(self.box), [])

    def test_neg_an_answer_with_half_a_letter_is_no_answer(self):
        for text in ("\ud800", "a\udfffb", "\udc80", "\ude00\ud83d"):
            with self.subTest(text=ascii(text)):
                self.assertEqual(self.ask(reply=self.reply(text=text)), Refused("no_answer"))
        self.assertEqual(self.ask(reply=self.reply(text="\U0001f600 ş")), Answer("\U0001f600 ş"))  # a whole pair is one letter
        self.assertEqual(os.listdir(self.box), [])

    def test_a_too_long_ask_is_not_left(self):
        self.assertEqual(self.ask("a" * card_command.MAX_ASK), Refused("too_long"))
        self.assertEqual((self.waits, os.listdir(self.box)), ([], []))

    def test_the_client_never_raises(self):
        for odd in (b"x", object(), {1, 2}):
            with self.subTest(odd=type(odd).__name__):
                self.assertEqual(self.ask(odd), Refused("failed"))
        self.assertEqual(self.ask(reply=mock.Mock(side_effect=RuntimeError)), Refused("no_answer"))
        self.assertEqual(os.listdir(self.box), [])  # withdrawn, so nothing can start for it

    def test_neg_an_answer_that_cannot_be_read_may_have_run(self):
        for odd in (OSError(5, "I/O"), MemoryError(), ValueError("odd")):
            with self.subTest(odd=odd), mock.patch.object(card_command, "_read", side_effect=odd):
                self.assertEqual(self.ask(reply=self.reply()), Refused("no_answer"))
        with mock.patch.object(card_command, "_parse", side_effect=MemoryError):
            self.assertEqual(self.ask(reply=self.reply()), Refused("no_answer"))

    def test_an_ask_that_cannot_be_left_is_failed(self):
        with mock.patch.object(card_command.os, "link", side_effect=OSError("full")):
            self.assertEqual(self.ask(), Refused("failed"))
            sleep = mock.Mock(side_effect=lambda _seconds: setattr(self, "now", self.now + 60))
            ask = card_command.make_client(str(self.box), clock=lambda: self.now, sleep=sleep, random_bytes=self.bytes_of)
            self.assertEqual(ask("Write-Output ok", "powershell", self.wd), Refused("failed"))
        sleep.assert_not_called()  # told at once, not after the whole wait
        self.assertEqual((self.waits, os.listdir(self.box)), ([], []))

    def test_an_answer_held_for_a_moment_is_read_later(self):
        real, held = card_command._read, []

        def read(path, cap):
            if os.path.exists(path) and not held:
                held.append(path)
                raise PermissionError("in use")
            return real(path, cap)
        with mock.patch.object(card_command, "_read", read):
            self.assertEqual(self.ask(reply=self.reply()), Answer("x"))
        self.assertEqual((len(held), len(self.waits)), (1, 2))

    def test_a_file_that_is_there_is_never_replaced(self):
        path = self.put(b"first")
        self.assertFalse(card_command._publish(str(self.box), ref() + ".ask", b"second"))
        self.assertEqual((path.read_bytes(), os.listdir(self.box)), (b"first", [path.name]))


class OutputTest(Case):
    """Only output that is whole, plain text and clean in every reading reaches the brain."""

    def held(self, out=b"", err=b"", size=None, **kw):
        """Each stream alone, so neither can lean on the other."""
        for name, child in (("out", FakeChild(out, err)), ("err", FakeChild(err, out))):
            with self.subTest(stream=name, data=(out or err)[:40]):
                got = self.ran(child, **kw)
                size_ = len(out + err) if size is None else size
                self.assertEqual(got, ("done", HELD.format(0, size_)))

    def test_neg_cut_output_is_withheld(self):
        cap = card_command.OUT_CAP
        for tail in (GH.encode(), b"api_key=" + b"a1" * 20, b"plain words"):  # the cap cuts each of them
            self.held(b"." * (cap - 12) + b"\n" + tail + b" " * 40, size=cap)

    def test_a_stream_of_exactly_the_cap_is_whole(self):
        data = b"a" * card_command.OUT_CAP
        self.assertEqual(self.ran(FakeChild(data)), ("done", f"exit code 0\n[stdout]\n{data.decode()}\n[stderr]\n"))

    def test_neg_utf16_or_nul_output_is_withheld(self):
        for size, data in ((80, GH.encode("utf-16-le")), (80, GH.encode("utf-16-be")), (41, b"gh\0" + GH[2:].encode())):
            self.held(data, size=size)
        for data in (GH.encode("utf-16"), "plain".encode("utf-16"), b"\xfe\xff" + "plain".encode("utf-16-be")):
            for child in (FakeChild(data), FakeChild(b"", data)):
                with self.subTest(data=data[:12]):
                    status, text = self.ran(child)
                    self.assertEqual((status, text.partition(" (")[0]), ("done", "exit code 0\n[output withheld"))

    def test_neg_a_control_character_is_withheld(self):
        for odd in (*range(1, 9), 11, 12, *range(14, 32), 127, 0x85, 0x9b):
            data = f"a{chr(odd)}b".encode()
            self.held(data)
        self.assertEqual(self.ran(FakeChild(b"a\tb\r\nc")), ("done", "exit code 0\n[stdout]\na\tb\r\nc\n[stderr]\n"))

    def test_neg_bytes_of_no_known_text_are_withheld(self):
        for data in (b"\xc4\x9f \xff\xfe\xfd x", b"\x89PNG\r\n\x1a\n\0\0"):
            for child in (FakeChild(data), FakeChild(b"", data)):
                with self.subTest(data=data[:12]):
                    self.assertIn("\n[output withheld (", self.ran(child)[1])

    def test_neg_a_split_token_is_withheld(self):
        for broken in ("\x1b[31m", "\x1b[0m", "\n", "\r\n", "\n    ", "\r", "\t\n"):
            for text in (GH[:9] + broken + GH[9:], "api_key=" + "a1" * 8 + broken + "b2" * 12):
                self.held(text.encode())

    def test_neg_zero_width_letters_do_not_hide_a_key(self):
        for hidden in "\u200b\u200c\u200d\u2060\ufeff\u00ad\u034f\ufe0f\u202e\u2066\u3164\u115f\u0301\u20dd":
            for text in (GH[:9] + hidden + GH[9:], "api" + hidden + "_key=" + "a1" * 20):
                self.held(text.encode())

    def test_neg_other_spellings_of_a_key_are_withheld(self):
        wide = "".join(chr(ord(c) + 0xFEE0) for c in GH)
        bold = "".join(chr(0x1D41A + ord(c) - 97) if "a" <= c <= "z" else c for c in GH)
        for text in (wide, bold, wide[:9] + "\u200b\n" + wide[9:], "api_key\uff1d" + "a1" * 20):
            self.held(text.encode())

    def test_neg_the_other_reading_of_each_stream_is_screened(self):
        def screen(text):
            return ("\ufffd" not in text), ("secret" if "\ufffd" in text else "")
        for page in ("ş".encode("cp857") + b" ok",):
            with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):
                self.held(page, size=len(" ok") + 2, screen=screen)
                self.held("ş".encode("cp857") + GH.encode(), size=42)
                shown = self.ran(FakeChild(page, page))  # harmless Turkish text of the console passes
        self.assertEqual(shown, ("done", "exit code 0\n[stdout]\nş ok\n[stderr]\nş ok"))

    def test_neg_a_key_over_both_streams_is_withheld(self):
        for out, err in ((GH[:14], GH[14:]), ("Key ", "Content : x"), (GH[:14] + "\n", GH[14:])):
            with self.subTest(out=out):
                self.assertEqual(self.ran(FakeChild(out.encode(), err.encode())), ("done", HELD.format(0, len(out + err))))

    def test_neg_a_console_letter_in_a_key_over_both_streams_is_withheld(self):
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):
            self.held(GH[:14].encode() + b"\x87" + GH[14:].encode(), size=42)
            got = self.ran(FakeChild(GH[:14].encode() + b"\x87", GH[14:].encode()))
            label = "Anahtar \u0130\u00e7er", "i\u011fi : x"  # here only the reading with the letters shows it
            split = self.ran(FakeChild(*(part.encode("cp857") for part in label)))
        self.assertEqual(got, ("done", HELD.format(0, 42)))
        self.assertEqual(split, ("done", HELD.format(0, len("".join(label).encode()))))

    def test_neg_a_key_that_starts_in_stderr_is_withheld(self):
        for cut in (3, 14, len(GH) - 3):
            for end in ("", "\n", "  \r\n"):
                with self.subTest(cut=cut, end=end):
                    parts = GH[cut:] + end, GH[:cut] + end
                    self.assertEqual(self.ran(FakeChild(*(part.encode() for part in parts))),
                                     ("done", HELD.format(0, len("".join(parts)))))

    def test_the_readings_are_each_stream_and_both_orders_whole_and_joined(self):
        whole = ["a \n b", "c\r\nd", "a \n b\nc\r\nd", "c\r\nd\na \n b", "a \n bc\r\nd", "c\r\nda \n b"]
        joined = ["ab", "cd", "abcd", "cdab"]
        self.assertEqual(set(card_command._readings(("a \n b", "c\r\nd"), ("a \n b", "c\r\nd"))), {*whole, *joined})
        got = card_command._readings(("aş", "b"), ("a\ufffd", "b"))  # and what the console's other reading makes of them
        self.assertLessEqual({"aş", "aş\nb", "b\naş", "a\ufffd", "a\ufffd\nb", "b\na\ufffd", "a", "a\nb", "b\na", "ab", "ba"}, set(got))
        got = card_command._readings(("ş\n1", "b\n2"), ("\ufffd\n1", "b\n2"))  # no line end of ours where they meet
        self.assertLessEqual({"ş\n1b\n2", "b\n2ş\n1", "\ufffd\n1b\n2", "b\n2\ufffd\n1", "\n1b\n2", "b\n2\n1"}, set(got))

    def test_neg_a_label_split_over_both_streams_is_withheld(self):
        for head, tail in (("PI", "N\r\n4826"), ("Pa", "ssword\nhunter2"), ("Pass", "word\thunter2"), ("ok\r\nPI", "N  4826\r\n")):
            for parts in ((head, tail), (tail, head)):
                with self.subTest(parts=parts):
                    self.assertEqual(self.ran(FakeChild(*(part.encode() for part in parts))),
                                     ("done", HELD.format(0, len(head + tail))))
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):  # the letter goes, the line end stays
            for parts in ((b"PI\x87", b"N\n4826"), (b"N\n4826", b"PI\x87")):
                with self.subTest(parts=parts):
                    self.assertIn("\n[output withheld (", self.ran(FakeChild(*parts))[1])

    def test_neg_every_screen_runs_over_every_reading(self):
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):
            for child in (lambda: FakeChild(b"a \n b", b"c\r\nd"), lambda: FakeChild(b"a\x9f\nb", b"c\x87")):
                made, dora, labels, secrets = [], [], [], []
                readings, plain, secret = card_command._readings, card_command._plain, card_command._SECRET
                with mock.patch.object(card_command, "_readings", lambda *a: made.extend(readings(*a)) or list(made)), \
                        mock.patch.object(card_command, "_plain", lambda text: labels.append(text) or plain(text)), \
                        mock.patch.object(card_command, "_SECRET", NS(search=lambda t: secrets.append(t) or secret.search(t))):
                    status, text = self.ran(child(), screen=lambda said: (dora.append(said) or True, ""))
                self.assertIn("[stdout]", text)
                self.assertGreaterEqual(len(made), 8)
                self.assertEqual(set(made) - set(dora), set())
                self.assertEqual(labels, made)
                self.assertEqual(secrets, [plain(text) for text in made])
                for bad in made:  # and one refusal in any reading is enough
                    with self.subTest(bad=bad):
                        got = self.ran(child(), screen=lambda said, bad=bad: (said != bad, "secret" if said == bad else ""))
                        self.assertIn("\n[output withheld (", got[1])

    def test_what_is_released_was_screened_as_it_is(self):
        said = []
        got = self.ran(FakeChild(b"hello"), screen=lambda text: (said.append(text) or True, ""))
        self.assertIn(got[1], said)

    def test_neg_a_character_that_is_no_text_is_withheld(self):
        for odd in "\ue000\u0378\U000f0000":
            self.held(f"a{odd}b".encode())

    def test_every_character_of_the_closed_list_passes(self):
        for text in ("\t\r\n" + "".join(map(chr, range(32, 127))), "çğıöşüÇĞİÖŞÜâîûÂÎÛ", "".join(map(chr, range(0x2500, 0x2580))),
                     "€₺£§°±×÷·•…–—‘’“”«»"):
            with self.subTest(text[:9]):
                self.assertEqual(self.ran(FakeChild(text.encode())), ("done", f"exit code 0\n[stdout]\n{text}\n[stderr]\n"))

    def test_neg_a_value_of_spacing_accents_is_withheld(self):
        for sign in "\u00b4\u00a8\u00af\u00b8\u02d8\u02d9\u02da\u02db\u02dd\u2017\u203e\u037a\u1fbd":
            self.held(f"PIN: {sign * 4}".encode())
            self.held(f"ok {sign}".encode())  # with no label too: it is the character that is not known

    def test_neg_any_character_outside_the_closed_list_is_withheld(self):
        for odd in ("\u0430\u0440\u03bf\u0455\u0501\u13a0"  # letters of other alphabets that look like ours
                    "\u00e9\u00f1\u00df\u00aa\u00b5\u017f\u0131\u0307\u212a\u01c3"
                    "\u00a0\u2003\u2028\u2029\u3000\u00ad\u200e\u202e\u2069\ufeff\u180e\U000e0041"  # blanks and signs that are not seen
                    "\uff30\uff1a\u2236\ua789\u24d0\u00b9\ufe55\U0001d41a"
                    "\u24ff\u2580\u2588\u2192\u2713\ue000\ufffc\ufffd\U0001f600\U0010ffff").replace("\u0131", ""):
            with self.subTest(odd=ascii(odd)):
                self.held(f"a{odd}b".encode())

    def test_neg_each_form_has_to_pass(self):
        for text, sign in (("a\nb", "a\nb"), ("a\nb", "ab"), ("a\r\n\t b", "ab"), ("a \rb", "ab"), ("aşb", "aşb")):
            def screen(said, sign=sign):
                return sign not in said, "secret" if sign in said else ""
            self.held(text.encode(), screen=screen)

    def test_neg_key_content_label_is_withheld(self):
        for text in ("    Key Content            : x", "KEY CONTENT:x", "key\u00a0content : x", "Key\u200b Content : x"):
            self.held(text.encode())

    def test_neg_anahtar_icerigi_label_is_withheld(self):
        for text in ("    Anahtar İçeriği        : x", "ANAHTAR İÇERİĞİ : x", "anahtar içeriği : x", "ANAHTAR ICERIGI : x",
                     "Anahtar I\u0307c\u0327erig\u0306i : x", "Anahtar \u0131\u00e7er\u0131\u011f\u0131 : x"):
            self.held(text.encode())
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):
            data = "Anahtar İçeriği : x".encode("cp857")
            self.held(data, size=len("Anahtar İçeriği : x".encode()))

    def test_neg_parola_label_is_withheld(self):
        for text in ("Parola x", "PAROLA x", "parola : x", "Parolanız x", "\uff30arola x"):
            self.held(text.encode())

    def test_words_near_a_label_pass(self):
        for text in ("Key : x", "Content : x", "Parol x", "Pinging 10.0.0.1:  x", "Shipping: x", "the password", "pwd"):
            with self.subTest(text):
                self.assertEqual(self.ran(FakeChild(text.encode()))[1], f"exit code 0\n[stdout]\n{text}\n[stderr]\n")

    def withheld(self, *texts):
        for text in texts:
            with self.subTest(text):
                self.assertEqual(self.ran(FakeChild(text.encode())), ("done", HELD.format(0, len(text.encode()))))

    def test_neg_a_short_value_behind_each_label_is_withheld(self):
        self.withheld(*(f"a: b\n  {label}: x1\nc" for label in (
            "password", "PASSWD", "Pwd", "Pass phrase", "passphrase", "Parola", "\u015eifre", "\u015e\u0130FRE", "sifre", "S\u0327ifre",
            "\u015fifreniz", "PIN", "P\u0130N", "PIN code", "Secret", "Token", "API key", "api_key", "ApiKey", "Access Key",
            "client secret", "client_secret", "Key-Content", "Anahtar", "Kimlik bilgisi", "K\u0130ML\u0130K B\u0130LG\u0130LER\u0130",
            "Connection string", "ConnectionString", "DB_PASSWORD", "AccessToken", "\uff30assword", "Pass\u200bword", "Pass\nword",
            "token-value", "my.secret.value", "password[0]", "PIN no", "pin-number", "pinNumber", "PIN 2", "Pinim")))
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):
            for page in ("cp857", "cp1254"):  # the letter is another one, or none, in the wrong code page
                self.assertIn("\n[output withheld (", self.ran(FakeChild("\u015eifre : x1".encode(page)))[1])

    def test_neg_a_short_value_behind_each_separator_is_withheld(self):
        self.withheld(*(f"Password{sign}x1" for sign in (
            ":", "=", " : ", " = ", "  ", " " * 10, "\t", " \t", "\n", "\r\n", "\n\n    ", ":\n", "\uff1a", "\u00a0\u00a0", " . . . . : ",
            " (admin): ", "\": \"", "' => '", "  | ", ">", "\n--------\n", "  User\n--------  ----\n")))
        self.assertEqual(self.ran(FakeChild(b"Password", b"\n: x1")), ("done", HELD.format(0, 13)))  # over both streams
        self.assertEqual(self.ran(FakeChild(b"x1", b"Password:")), ("done", HELD.format(0, 11)))  # and the other way round

    def test_neg_every_character_that_is_no_letter_and_no_digit_separates(self):
        known = ("\t\r\n" + "".join(map(chr, range(33, 127))) + "".join(map(chr, range(0x2500, 0x2580))) + "€₺£§°±×÷·•…–—‘’“”«»")
        signs = [sign for sign in known if not sign.isalnum()]
        self.assertEqual(len(signs), 3 + 32 + 128 + 19)
        for sign in signs:
            for text in (f"PIN{sign}4826", f"PIN {sign} 4826", f"Password{sign * 3}hunter2", f"Parola {sign}x"):
                with self.subTest(text=ascii(text)):
                    self.assertTrue(card_command._labelled(text))

    def test_neg_a_table_or_a_list_of_signs_does_not_hide_a_label(self):
        self.withheld("│ Password │ hunter2 │", "│ PIN      │ 4826    │", "║ Password ║ hunter2 ║", "PIN • 4826", "PIN · 4826",
                      "Password – hunter2", "Password — “hunter2”", "Password ... hunter2", "• Password\r\n• hunter2", "PIN │\t• 4826",
                      "┌──────────┬─────────┐\n│ Password │ User    │\n├──────────┼─────────┤\n│ hunter2  │ admin   │\n└──────────┴─────────┘")

    def test_neg_a_label_in_the_head_of_any_table_is_withheld(self):
        self.withheld(*(text.replace("\n", end) for end in ("\r\n", "\n") for text in (
            "\nId Password User\n-- -------- ----\n 1 hunter2  bob \n\n",  # a row as PowerShell prints it, ConvertFrom-Csv too
            "\nN Password User\n- -------- ----\n1 hunter2  bob \n\n", "\nNo Password User\n-- -------- ----\n1  hunter2  bob \n\n",
            "\nId Name Password\n-- ---- --------\n1  bob  hunter2 \n\n", "\nPassword N\n-------- -\nhunter2  1\n\n",
            "\nId Pin User\n-- --- ----\n1  481 bob \n\n", "\nA T UserPIN B\n- - ------- -\n1 2 4826    3\n\n",
            "\nId AccessToken User\n-- ----------- ----\n1  hunter2     bob \n\n", "\nN \u015eifre Ad\n- ----- --\n1 abcde al\n\n",
            "\nId PinValue User\n-- -------- ----\n1  4826     bob \n\n", "Id Password User\n\n  --   --------   ----  \n1 hunter2 bob",
            "Id Password " + "Column " * 60 + "\n-- -------- " + "------ " * 60 + "\n1  hunter2",  # a wide one
            "Id Password User\n-- -------- ----", "Id Password User\n---+--------+----\n1 hunter2 bob",
            "\nPINValue User\n-------- ----\n4826     bob \n\n",
            "\nId SIMPin User\n-- ------ ----\n1  4826   bob \n\n", "\nPinleri Ad\n------- --\n4826    al \n\n",
            "\nId Password User\n    (son)       \n-- -------- ----\n 1 hunter2  bob \n\n")))  # a head that wraps
        head, row = b"\r\nId Password User\r\n-- -------- ----\r\n", b" 1 hunter2  bob \r\n\r\n"
        for parts in ((row, head), (head, row)):  # the head and its line in one stream, the row in the other
            with self.subTest(parts=parts):
                self.assertEqual(self.ran(FakeChild(*parts)), ("done", HELD.format(0, len(head + row))))

    def passes(self, *texts):
        for text in texts:
            with self.subTest(text):
                self.assertEqual(self.ran(FakeChild(text.encode()))[1], f"exit code 0\n[stdout]\n{text}\n[stderr]\n")

    def test_a_table_without_a_label_and_a_list_pass(self):
        self.passes("\r\nId Name User\r\n-- ---- ----\r\n 1 hunter2  bob\r\n", "the password was changed\n- by bob\n- today",
                    "Id Name\n-- ----\n1  the password was changed", "Id Mapping User\n-- ------- ----\n1  a       bob",
                    "N Pinned User\n- ------ ----\n1 True   bob", "Host Ping\n---- ----\npc1  12",
                    "the password was changed\r\n\r\nId Name\r\n-- ----\r\n1  bob")

    def test_neg_a_label_above_an_end_of_output_line_is_withheld(self):
        """The line starts with --- like any table rule, so what stands above it counts as a head."""
        end = "--- end of output ---"
        self.withheld(*(f"{line}\n{end}" for line in (
            "Password for alice: hunter2", "The password is hunter2", "The password is swordfish", "password swordfish",
            "Password for alice swordfish", "token abcdefgh", "the API key is abcdefghijkl",
            "apple river stone cloud\nis the secret phrase", "the password was changed")))
        self.withheld(*(text.replace("\n", stop) for stop in ("\n", "\r\n") for text in (
            f"Id Password User\n{end}\n1 hunter2 bob", f"Id Password User\n{end}\n1 hunter2 bob\n{end}\n{end}\n",
            f"Id Password User\n{end}\n{end}\n1 hunter2 bob")))
        self.withheld(*(f"Password for alice: hunter2\n{line}" for line in ("--- end of o\u00fctput ---", "--- end.log of output ---")))

    def test_a_word_that_only_holds_pin_and_a_file_name_pass(self):
        self.passes("C:\\work\\spin.exe", "token.py", "pinned", "C:\\work\\spin.exe\r\nC:\\work\\token.py\r\n", "SPIN.EXE",
                    "mapping: x", "spin-lock", "giri\u015f yap\u0131n. Sonra", "Pinned: 3", "client_secret.json", "Tokens.JSON", "Spin  4")

    def test_neg_a_label_at_the_start_of_a_word_or_a_capital_is_withheld(self):
        self.withheld("UserPIN \u2022 4826", "userPin: 4826", "user_pin=4826", "(PIN) 4826", "SIM2PIN: 4826", "kartP\u0130N: 4826", "SIMPin   : 4826",
                      "PGPASSWORD=hunter2", "dbpassword: hunter2", "authtoken=x1")  # a long label counts inside a word too

    def test_neg_a_file_ending_does_not_hide_a_value(self):
        self.withheld("password.txt: hunter2", "C:\\a\\password.txt:1:hunter2", "password.txt\nhunter2", "password.txt\r\n\r\n\r\nhunter2",
                      "token.py=x1", "password.hunter2", "password.txt.x1", "password.txt  hunter2", "PIN.4826", "Password: a.txt",
                      "password .txt", "password.python3", "Password\nhunter2.txt")

    def test_one_plain_blank_is_no_separator(self):
        for text in ("Password hunter2", "the password is set", "PIN code changed", "│ the password was changed │", "• Password"):
            with self.subTest(text):
                self.assertEqual(self.ran(FakeChild(text.encode()))[1], f"exit code 0\n[stdout]\n{text}\n[stderr]\n")

    def test_ordinary_output_passes(self):
        for text in (
                "Windows IP Configuration\n\n   Host Name . . . . . . . : PC1\n   Primary Dns Suffix  . . . :\n"
                "   IPv4 Address. . . . . . : 192.168.1.20(Preferred)\n   Default Gateway . . . . : 192.168.1.1",
                " Volume in drive C is Windows\n Directory of C:\\dev\n\n24.12.2026  10:00    <DIR>          .\n"
                "24.12.2026  10:01             1.204 README.md\n               1 File(s)          1.204 bytes",
                "Host Name:                 PC1\nOS Name:                   Microsoft Windows 11 Home\nHotfix(s):  2 Hotfix(s)\n"
                "                           [01]: KB5000001\nDomain:                    WORKGROUP",
                "Ana Bilgisayar Ad\u0131:  PC1\n\u0130\u015fletim Sistemi:  Windows 11\n24.12.2026  10:01    1.204 \u015eirket.txt"):
            with self.subTest(text[:20]):
                self.assertEqual(self.ran(FakeChild(text.encode()))[1], f"exit code 0\n[stdout]\n{text}\n[stderr]\n")

    FORMS = ("Detokenize: True", "Detokenize: False", "token.pyd", "token.psd1")  # the only ones the owner let through

    def test_real_key_value_is_still_withheld(self):
        for form in self.FORMS:
            self.withheld(*(f"{line}\n{form}" for line in (
                GH, f"api_key={SYNTH}", "Password: hunter2", "token: abc", "AccessToken=x1", "PIN: 4826", "PIN\u0130: 4826",
                "Key Content : x", "Parola x1", "Par ola hunter2", "Pass\nword hunter2", "to\nken abc", "client_secret.json: x1",
                "The password is swordfish", "password swordfish", "\u015eifre swordfish", "Id Password User\n-- -------- ----\n1  hunter2  bob")))
            for parts in ((f"Password hunter2\n{form}", ""), ("", f"Password hunter2\n{form}"), ("Password hunter2", form),
                          (form, "Password hunter2"), (form, "hunter2"), ("hunter2", form)):
                with self.subTest(parts=parts):
                    data = [part.encode() for part in parts]
                    self.assertEqual(self.ran(FakeChild(*data)), ("done", HELD.format(0, len(b"".join(data)))))
        with mock.patch.object(cmd_run, "_oem_code_page", return_value=857):  # a label only in the runner's other reading
            for page in ("cp857", "cp1254"):
                self.assertIn("\n[output withheld (", self.ran(FakeChild("\u015eifre x1\ntoken.pyd".encode(page)))[1])
            for text in (b"Pass\x87word x1\ntoken.pyd", b"PI\x87N 4826\nDetokenize: True", b"to\x87ken abc\ntoken.psd1"):
                self.assertIn("\n[output withheld (", self.ran(FakeChild(text))[1])

    def test_neg_a_value_beside_a_harmless_form_is_withheld(self):
        self.withheld("Detokenize: hunter2", "token.pyd=abc123", "token.pyd: s3cret", "Detokenize: True token: abc")
        for form in self.FORMS:
            self.withheld(*(form + tail for tail in (
                " hunter2", "  hunter2", "\thunter2", "\nhunter2", "\r\nhunter2", "\n\n \r\n\thunter2", "\rhunter2", "=hunter2", ": hunter2",
                ":1:hunter2", ",hunter2", "|hunter2", "\"hunter2", "hunter2", "1", "\n: hunter2", "\nDetokenize: hunter2",
                "\n--- end of output ---", f"\n{form}\nhunter2", " Detokenize: True", "\nDetokenize:\nTrue")))
            self.withheld(*(head + form for head in (
                "hunter2 ", "hunter2  ", "hunter2\t", "hunter2\r", "hunter2=", "hunter2: ", "hunter2/", "C:\\hunter2\\", "Password: ",
                "password=", "\"", "- ")))

    def test_neg_look_alikes_of_the_three_forms_are_withheld(self):
        self.withheld(
            "Detoken\u0131ze: True", "DETOKEN\u0130ZE: True", "Detoken\u00eeze: True", "token.p\u015fd1",  # folded to ASCII by _plain
            "t\u00f6ken.pyd", "D\u0435tokenize: True", "Detokenize: \u0422rue", "to\u212aen.pyd", "deto\u212aenize: True", "t\u043eken.pyd",
            "token\uff0epyd", "Detokenize\uff1a True", "token.p\u0443d", "token.p\u017fd1", "tok\u0435n.psd1",
            "Detokenize\u200b: True", "to\u200bken.pyd", "token.pyd\u200b", "\ufefftoken.pyd", "token\u00ad.psd1", "Detokenize:\u00a0True",
            "token.pyd\u202e", "token.pyd\x1b[0m", "\x1b[1mDetokenize: True", "token.pyd\0", "token.pyd\x0b", "token.pyd\u2028",
            "\\u0020token.pyd", "token\\u002epyd", "token%2Epyd", "token\\.pyd", "Detokenize&#58; True", "Detokenize\\u003a True", "token.pyd\\n",
            "token.pyd\\nhunter2", "Detokenize: Tr\\u0075e", "`token.pyd`", "'token.psd1'", "token\u2026pyd", "token\u00b7pyd")

    def test_neg_any_other_token_word_is_withheld(self):
        self.withheld(
            "token: True", "Tokenize: True", "Detokenizer: True", "Detokenized: True", "MyDetokenize: True", "Detokenize2: True",
            "Detokenize_: True", "Detoken: True", "Detokenize.x: True", "Auto Detokenize: True", "UseToken: False", "AccessToken: True",
            "Detokenize: 1", "Detokenize: true", "Detokenize: FALSE", "Detokenize: Yes", "Detokenize: $True", "Detokenize: True.", "Detokenize: Truex",
            "Detokenize: None", "Detokenize = True", "Detokenize=True", "Detokenize:\tTrue", "Detokenize:: True", "Detokenize\nTrue",
            "mytoken.pyd", "my_token.pyd", "tokens.pyd", "token2.pyd", "token .pyd", "token. pyd", "token..pyd", "Token.pyd", "token.PYD", "TOKEN.PSD1",
            "token.pyd.x1", "token.pydx", "token.pyd1", "token.psd", "token.psd2", "token.psd12", "token.psd1x", "token.pdb", "token.abc123",
            "secret.pyd", "password.psd1", "apikey.pyd", "secret.pyd\ntoken.pyd", "mytoken.pyd\ntoken.pyd", "token.pdb\ntoken.psd1")

    def test_the_three_harmless_forms_are_shown(self):
        for form in (*self.FORMS, "detokenize: True", "DETOKENIZE: False", "Detokenize : True", "Detokenize   :   False", "Detokenize:True"):
            self.passes(form, f"{form}\n", f"  {form} \t\r\n\r\n", f"\r\n \t\n{form}\r\n\r\n", f"{form}\n{form}")
            self.assertEqual(self.ran(FakeChild(b"", form.encode())), ("done", f"exit code 0\n[stdout]\n\n[stderr]\n{form}"))
            self.assertEqual(self.ran(FakeChild(form.encode(), b"\r\n")), ("done", f"exit code 0\n[stdout]\n{form}\n[stderr]\n\r\n"))
        self.passes("\r\n".join(self.FORMS), "token.psd1\n\ntoken.pyd\n")

    def test_neg_a_harmless_form_with_any_other_line_is_withheld(self):
        self.withheld("hunter2 API.md Key\ntoken.psd1", "hunter2\nAPI.txt Key:\ntoken.pyd", "a.txt\ntoken.psd1\n\ntoken.pyd\n")
        for form in self.FORMS:
            for line in ("Passcode: 1234", "hunter2", "Kod: 1234", "G\u00fcvenlik kodu: 1234", "PUK 12345678", "Recovery phrase: a b c",
                         "Pass.txt word: hunter2", "Name\n----", "types.pyd", "Enabled: True", "x", ".", "\u2022", "---", "0"):
                self.withheld(f"{line}\n{form}", f"{line}\r\n\r\n\r\n{form}\r\n", f"{form}\n{line}", f"{form}\n{line}\n{form}")
                for parts in ((line, form), (form, line), (f"{line}\n{form}", ""), ("", f"{line}\n{form}")):
                    with self.subTest(parts=parts):
                        data = [part.encode() for part in parts]
                        self.assertEqual(self.ran(FakeChild(*data)), ("done", HELD.format(0, len(b"".join(data)))))
            self.withheld(*(f"hunter2{mark}{form}" for mark in "\v\f\x85\u2028"), *(f"{form}{mark}hunter2" for mark in "\v\f\x85\u2028"))
            with self.subTest(both=form):  # a form in each stream
                self.assertEqual(self.ran(FakeChild(form.encode(), form.encode())), ("done", HELD.format(0, 2 * len(form))))
            for said, marked in ((form, f"x\n{form}"), (form, f"{form}\ufffd"), (f"x\n{form}", form)):  # each reading has to be clean
                with self.subTest(said=said, marked=marked):
                    self.assertTrue(card_command._harmless((form, ""), (form, "")))
                    self.assertFalse(card_command._harmless((said, ""), (marked, "")))
                    self.assertFalse(card_command._harmless(("", said), ("", marked)))

    def test_neg_the_screen_still_sees_a_harmless_form(self):
        seen = []

        def screen(text):
            seen.append(text)
            return ("token.pyd" not in text or text.startswith("exit code")), ""
        self.assertEqual(self.ran(FakeChild(b"token.pyd"), screen=screen), ("done", HELD.format(0, 9)))
        self.assertIn("token.pyd", seen)


class LeftTest(Case):
    """What an earlier service left, and the mark that says a command may have started."""

    def mark(self, n=1):
        return self.box / f"{ref(n)}.run"

    def restart(self, **kw):
        self.broker = self.make(**kw)
        self.flow = self.flow_of(self.broker)
        self.poll()

    def test_neg_restart_after_the_start_answers_unknown_outcome(self):
        class Died(BaseException):
            """The service is killed: no line of it runs after this."""

        def spawn(*_args, **_kw):
            self.assertTrue(self.mark().exists())  # on disk before the process starts
            raise Died
        self.broker = self.make(spawn=spawn)
        self.flow = self.flow_of(self.broker)
        self.poll()
        card_id = self.carded()
        with self.assertRaises(Died):
            self.tap(card_id)
        self.assertTrue(self.mark().exists())
        self.restart()
        self.assert_no_run("unknown_outcome")
        self.assertFalse(self.mark().exists())
        self.assertEqual(len(self.rows), 1)  # and no card asks for it again

    def test_restart_before_the_start_answers_restarted(self):
        self.carded()
        self.restart()
        self.assert_no_run("restarted")

    def test_a_mark_without_its_ask_is_cleared(self):
        self.mark(3).write_bytes(b"")
        self.restart()
        self.assertEqual(os.listdir(self.box), [])

    def test_neg_a_mark_that_is_there_forbids_the_start(self):
        card_id = self.carded()
        self.mark().write_bytes(b"")  # a second service came between the check and the start
        self.assertEqual(self.tap(card_id).verdict, "failed")
        self.assert_no_run("unknown_outcome")

    def test_neg_no_mark_no_start(self):
        card_id = self.carded()
        real = open

        def refuse(path, mode="r", *args, **kw):
            if str(path).endswith(".run"):
                raise PermissionError("held")
            return real(path, mode, *args, **kw)
        with mock.patch("builtins.open", refuse):
            self.assertEqual(self.tap(card_id).verdict, "failed")
        self.assert_no_run("not_run")

    def test_a_store_that_raises_after_the_start_keeps_the_ask_spent(self):
        real, lines = card_grant_store.commit, []

        def commit(ledger, record):
            got = real(ledger, record)
            lines.append(record)
            if len(lines) == 3:  # the closing line, after the run
                raise OSError("disk")
            return got
        with mock.patch.object(card_grant_store, "commit", commit):
            self.assertEqual(self.ran(), ("unknown_outcome", ""))
        self.poll()
        self.assertEqual((len(self.spawn.calls), len(lines)), (1, 3))

    def test_a_mark_stays_as_long_as_its_ask(self):
        real = card_command._drop

        def drop(path):
            return False if path.endswith(".ask.json") else real(path)
        with mock.patch.object(card_command, "_drop", drop):
            self.assertEqual(self.ran()[0], "done")
            self.assertTrue(self.mark().exists())
        said = self.answer()
        self.restart()
        self.assertEqual((self.answer(), os.listdir(self.box)), (said, [f"{ref()}.out.json"]))  # the unread answer stands
        self.assertEqual(self.spawn.calls[1:], [])

    def test_neg_an_answer_that_cannot_be_left_keeps_the_mark(self):
        real = os.link

        def link(src, dst):
            if dst.endswith(".out.json"):
                raise OSError(28, "full")
            return real(src, dst)
        with mock.patch.object(card_command.os, "link", link):
            self.assertIsNone(self.ran())
            self.poll()
        self.assertEqual(sorted(os.listdir(self.box)), [f"{ref()}.ask.json", f"{ref()}.run"])
        self.restart()
        self.assertEqual((self.answer(), os.listdir(self.box)), (("unknown_outcome", ""), [f"{ref()}.out.json"]))
        self.assertEqual((len(self.spawn.calls), [row["state"] for row in self.rows]), (1, ["PENDING", "APPROVED"]))

    def test_neg_a_folder_in_the_answers_place_is_no_answer(self):
        card_id = self.carded()
        (self.box / f"{ref()}.out.json").mkdir()
        self.tap(card_id)
        self.assertTrue(self.mark().exists())

    def test_an_unread_answer_that_is_held_is_dropped_later(self):
        self.ran()
        self.restart()
        self.now += card_command.CLIENT_WAIT_S
        with mock.patch.object(card_command, "_drop", return_value=False):
            self.poll()
        self.assertEqual(self.answer()[0], "done")
        self.poll()
        self.assertEqual(os.listdir(self.box), [])

    def test_neg_an_unreadable_ask_does_not_stop_the_round(self):
        (self.box / f"{ref(1)}.ask.json").mkdir()  # cannot be opened as a file
        self.carded(n=2)
        self.tap(self.rows[-1]["card_id"])
        self.assertEqual((self.answer(2)[0], self.answer(1)), ("done", None))

    def test_an_ask_whose_card_cannot_be_made_does_not_stop_the_round(self):
        self.leave("Write-Output one", 1)
        self.leave("Write-Output two", 2)

        def card(command, *args):
            if command.endswith("one"):
                raise RuntimeError("odd")
            return shell_card.card(command, *args)
        self.restart(card=card)  # clears both
        self.leave("Write-Output one", 3)
        self.leave("Write-Output two", 4)
        self.poll()
        self.assertEqual([card_command.ref_of(row["text"]) for row in self.rows], [ref(4)])


class AskerTest(Case):
    """An ask counts only while the process that made it certainly runs."""

    def test_neg_a_dead_asker_withdraws_the_card(self):
        self.carded()
        ended = []
        self.broker.poll(self.flow.create, ended.append)
        self.assertEqual((ended, self.answer()), ([], None))  # it lives: the card stays
        self.living = False
        for _ in range(2):
            self.broker.poll(self.flow.create, ended.append)
        self.assertEqual(ended, [self.rows[0]["card_id"]])
        self.assert_no_run("withdrawn")
        self.living = True
        self.tap(ended[0])
        self.assertEqual((self.outcome.line, self.spawn.calls), (LATE, []))

    def test_neg_a_dead_asker_gets_no_card(self):
        self.living = False
        self.leave()
        self.poll()
        self.assertEqual(self.rows, [])
        self.assert_no_run("withdrawn")

    def test_neg_an_asker_that_dies_just_before_the_tap_runs_nothing(self):
        card_id = self.carded()
        self.living = False
        self.assertEqual(self.tap(card_id).verdict, "failed")
        self.assertEqual(self.outcome.line, "Komut çalıştırılmadı: withdrawn.")
        self.assert_no_run("withdrawn")
        self.assertFalse(self.ledger.exists())

    def test_neg_an_asker_that_dies_while_the_grant_is_written_runs_nothing(self):
        real = card_grant_store.commit

        def commit(ledger, record):
            self.living = False
            return real(ledger, record)
        with mock.patch.object(card_grant_store, "commit", commit):
            self.tap(self.carded())
        self.assertTrue(self.ledger.exists())  # the grant is spent
        self.assert_no_run("withdrawn")

    def test_neg_an_ask_withdrawn_while_the_grant_is_written_runs_nothing(self):
        real = card_grant_store.commit

        def commit(ledger, record):
            (self.box / f"{ref()}.ask.json").unlink(missing_ok=True)
            return real(ledger, record)
        with mock.patch.object(card_grant_store, "commit", commit):
            self.tap(self.carded())
        self.assert_no_run("withdrawn")

    def test_neg_an_asker_that_cannot_be_told_is_gone(self):
        for n, odd in enumerate((None, 1, "yes", RuntimeError("odd")), 1):
            with self.subTest(odd=odd):
                kind = "side_effect" if isinstance(odd, Exception) else "return_value"
                self.broker = self.make(alive=mock.Mock(**{kind: odd}))
                self.poll()
                self.leave(n=n)
                self.poll()
                self.assertEqual(self.rows, [])
                self.assert_no_run("withdrawn", n)

    def test_an_expired_card_is_closed_once(self):
        card_id, ended = self.carded(), []
        self.now += card_command.APPROVE_S
        for _ in range(2):
            self.broker.poll(self.flow.create, ended.append)
        self.assertEqual(ended, [card_id])
        self.assert_no_run("expired")

    def test_a_process_is_known_by_its_number_and_its_start(self):
        pid, born = self.me
        self.assertRegex(born, r"\A[0-9]+\Z")
        self.assertTrue(card_command.alive(pid, born))
        for odd in ((pid, str(int(born) + 1)), (pid, ""), ("", born), ("-1", born), (pid + "x", born), ("9" * 11, born),
                    ("\u0661", born), ("0", ""), ("4294967295", ""), (str(int(pid) + 2**32), born), (str(int(pid) + 2**33), born)):
            with self.subTest(odd=odd):
                self.assertFalse(card_command.alive(*odd))

    def test_neg_only_a_number_of_32_bits_names_a_process(self):
        with mock.patch.object(card_command, "born_of", return_value="7") as asked:
            for pid in ("0", "0000000000", "4294967296", "9999999999", "4294967295\n", "+1", "1_0", " 1",
                        None, 2**100, 1, True, 1.0, b"1", ["1"]):  # and what is no text at all
                with self.subTest(pid=pid):
                    self.assertFalse(card_command.alive(pid, "7"))
            asked.assert_not_called()
            for pid in ("1", "4294967295"):
                self.assertTrue(card_command.alive(pid, "7"))

    def test_a_process_that_ended_is_gone(self):
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, cwd=self.wd)
        try:
            born = card_command.born_of(child.pid)
            self.assertTrue(card_command.alive(str(child.pid), born))
        finally:
            child.communicate(b"\n", timeout=60)
        # child still holds the handle, so the number is not given away: only the end itself is seen
        self.assertFalse(card_command.alive(str(child.pid), born))

    def test_the_client_names_its_own_process(self):
        asks = []

        def sleep(_seconds):
            path, = self.box.iterdir()
            asks.append(json.loads(path.read_bytes()))
            self.now += 1000
        card_command.make_client(str(self.box), clock=lambda: self.now, sleep=sleep,
                                 random_bytes=self.bytes_of)("Write-Output ok", "powershell", self.wd)
        self.assertEqual((asks[0]["pid"], asks[0]["born"]), self.me)


if __name__ == "__main__":
    unittest.main()
