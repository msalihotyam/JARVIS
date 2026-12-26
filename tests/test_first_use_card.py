"""FUCARD1: the card modules together for the first time, from the proposed command to the answer.

Real: card_flow, the durable card store, card_grant_store, card_grant, shell_card, cmd_guard, cmd_run, dora_screen.
Fake: the screen (a list of rows), both clocks and the spawned child. ``Desk`` does the steps of the command broker
that CARDSHELL1RL wires, in its order and with its values; it is a stand-in, so a fault shown here is one between
the modules.
"""

import itertools
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from jarvis import (
    card_flow,
    card_grant,
    card_grant_store,
    dora_screen,
    shell_card,
    talk_card,
    talk_card_source,
    talk_card_store,
)
from tests import test_shell_card as shell_fixtures
from tests.test_cmd_run import FakeChild

KIND, APPROVE_S, RUN_S, GRANT_S, OUT_CAP, CARD_TTL = "command", 240, 120, 60, 12 * 1024, 86400
COMMAND = "Write-Output ok"


class Killed(BaseException):
    """The process dies here: no except Exception on the way may tidy up after it."""


class Desk:
    """One process: a flow, its open asks and the screen. A second Desk over the same folder is a restart."""

    def __init__(self, folder, roots, spawn, now):
        self.ledger, self.roots, self.spawn, self.now = folder / "command_grants.jsonl", roots, spawn, now
        self.store = talk_card_store.open_store(folder / "plan_cards.jsonl")
        self.rows, self.jobs, self.seq = [], {}, itertools.count(1)
        self.random = lambda n: next(now.random).to_bytes(n, "big")
        self.flow = card_flow.CardFlow(
            store=self.store, card_api=talk_card, check_tap=talk_card_source.check_tap, write_row=self.show,
            actions={KIND: self.approve}, clock=now, random_bytes=self.random, ttl=CARD_TTL)

    def show(self, row):
        self.rows.append(row)
        job = self.jobs[row["text"].split("\n", 1)[0].split(" ", 1)[1]]
        if row["state"] == "PENDING":
            job["card_id"] = row["card_id"]
        elif row["state"] != "APPROVED" and job["state"] == "asked":
            job["state"] = {"REJECTED": "rejected", "EXPIRED": "expired"}.get(row["state"], "not_run")
        return True

    def ask(self, text=COMMAND, shell="powershell", folder=None):
        card = shell_card.card(text, shell, folder, self.roots)
        ref = "cmd-" + self.random(16).hex()
        self.jobs[ref] = job = {"card": card, "state": "asked", "card_id": None, "until": self.now() + APPROVE_S,
                                "answer": ""}
        shown = (f"JARVIS bu komutu bilgisayarda bir kez çalıştırmak istiyor.\nKabuk: {card['shell']}\n"
                 f"Klasör: {card['folder']}\nKomut ({len(text)} karakter):\n{text}")
        return job, self.flow.create(KIND, shown, ref, card["digest"])

    def tap(self, card_id, choice="approve", source="pc"):
        return self.flow.tap({"card_id": card_id, "choice": choice, "source": source, "sequence": next(self.seq)})

    def approve(self, ref, digest):
        job = self.jobs.get(ref)
        if job is None or job["card"]["digest"] != digest or job["state"] != "asked" or self.now() >= job["until"]:
            return False
        job["state"] = "running"
        job["state"], job["answer"] = self.start(job, digest)
        return job["state"] == "done"

    def commit(self, record):
        return card_grant_store.commit(self.ledger, record)

    def start(self, job, digest):
        book, now = card_grant_store.load(self.ledger), self.now()
        made = card_grant.issue(job["card_id"], digest, "APPROVED", now + GRANT_S, now, self.random(32), book=book)
        if type(made) is not card_grant.Issued or self.commit(made.record) is not True:
            return "not_run", ""
        job["grant"] = made.grant.grant_id
        out = self.run(job, made.book)
        if out.status in (shell_card.REFUSED, shell_card.CARD_REQUIRED):
            return "not_run", ""
        if out.status != shell_card.DONE:
            return "unknown_outcome", ""
        self.commit(out.records[1])
        text = f"exit code {out.result.exit_code}\n[stdout]\n{out.result.stdout}\n[stderr]\n{out.result.stderr}"
        return "done", text if dora_screen.screen(text)[0] else ""

    def run(self, job, book):
        card = job["card"]
        return shell_card.run_card(card["text"], card["shell"], card["folder"], self.roots, job["grant"], book,
                                   self.now, commit=self.commit, timeout_s=RUN_S, out_cap=OUT_CAP, spawn=self.spawn,
                                   clock=lambda: 0.0)


class Clock:
    def __init__(self):
        self.at, self.random = 1_000_000.0, itertools.count(1)

    def __call__(self):
        return self.at


class FirstUseTests(shell_fixtures.Base):
    def setUp(self):
        super().setUp()
        seen = mock.patch.dict(card_grant_store._SEEN, clear=True)
        seen.start()
        self.addCleanup(seen.stop)
        self.disk = Path(self.root) / "face"
        self.disk.mkdir()
        self.now, self.spawn = Clock(), shell_fixtures.EnvSpawn()
        self.desk = self.open_desk()

    def open_desk(self):
        card_grant_store._SEEN.clear()  # a new process remembers nothing
        return Desk(self.disk, [str(self.disk)], self.spawn, self.now)

    def ask(self, desk=None):
        job, made = (desk or self.desk).ask(folder=self.wd)
        self.assertEqual((made.verdict, made.reason), (card_flow.CREATED, ""))
        return job, made.card_id

    def states(self, desk=None):
        return [row["state"] for row in (desk or self.desk).rows]

    def grants(self):
        return [grant.state for grant in card_grant_store.load(self.desk.ledger).grants.values()]

    def test_yes_runs_the_shown_command_once_and_its_output_comes_back(self):
        job, card_id = self.ask()
        self.assertTrue(self.desk.rows[0]["text"].endswith("Komut (15 karakter):\n" + COMMAND))
        self.assertIn(self.wd, self.desk.rows[0]["text"])
        self.assertEqual(self.spawn.calls, [])
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual((job["state"], job["answer"]), ("done", "exit code 0\n[stdout]\nok\n[stderr]\n"))
        self.assertEqual([(argv[-1], cwd) for argv, cwd, _ in self.spawn.calls], [(COMMAND, self.wd)])
        self.assertEqual((self.states(), self.grants()), (["PENDING", "APPROVED"], ["done"]))
        job, card_id = self.ask()  # the same command again needs its own card
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual((len(self.spawn.calls), self.grants()), (2, ["done", "done"]))

    def test_no_runs_nothing_and_a_later_yes_does_not_change_that(self):
        job, card_id = self.ask()
        self.assertEqual(self.desk.tap(card_id, "reject").verdict, card_flow.REJECTED)
        late = self.desk.tap(card_id)
        self.assertEqual((late.verdict, late.reason), (card_flow.REFUSED, "already resolved"))
        self.assertEqual((job["state"], self.states()), ("rejected", ["PENDING", "REJECTED"]))
        self.assertEqual((self.spawn.calls, self.desk.ledger.exists()), ([], False))

    def test_a_tap_on_the_phone_says_use_the_pc_and_the_card_stays_open(self):
        job, card_id = self.ask()
        got = self.desk.tap(card_id, source="telegram")
        self.assertEqual((got.verdict, got.note), (card_flow.REFUSED, "Bu onay yalnız bilgisayardan verilir."))
        self.assertEqual((job["state"], self.states(), self.spawn.calls), ("asked", ["PENDING"], []))
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual(job["state"], "done")

    def test_a_yes_after_the_ask_ran_out_runs_nothing_and_closes_the_card(self):
        for wait, state, verdict in ((APPROVE_S, "FAILED", card_flow.FAILED),
                                     (CARD_TTL, "EXPIRED", card_flow.REFUSED)):
            with self.subTest(wait=wait):
                job, card_id = self.ask()
                self.now.at += wait
                self.assertEqual(self.desk.tap(card_id).verdict, verdict)
                self.assertEqual(self.states()[-1], state)
                self.assertNotEqual(job["state"], "asked")
                self.assertEqual(self.desk.tap(card_id).reason, "already resolved")
        self.assertEqual((self.spawn.calls, self.desk.ledger.exists()), ([], False))

    def test_a_command_that_never_ends_is_unknown_and_is_not_started_again(self):
        child = self.spawn.child = FakeChild(b"half", wait_error=subprocess.TimeoutExpired("x", RUN_S))
        job, card_id = self.ask()
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.FAILED)
        self.assertEqual((job["state"], self.states()), ("unknown_outcome", ["PENDING", "FAILED"]))
        self.assertEqual((child.waits, child.kills), ([RUN_S], 1))
        self.assertEqual(self.desk.tap(card_id).reason, "already resolved")
        self.assertEqual((len(self.spawn.calls), self.grants()), (1, ["consumed"]))

    def test_a_second_tap_while_the_command_runs_starts_nothing(self):
        job, card_id = self.ask()
        child, second = self.spawn.child, []
        real = child.wait
        child.wait = lambda timeout: second.append(self.desk.tap(card_id)) or real(timeout)
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        second.append(self.desk.tap(card_id))
        self.assertEqual([(got.verdict, got.reason) for got in second], [(card_flow.REFUSED, "already resolved")] * 2)
        self.assertEqual((len(self.spawn.calls), job["state"], self.grants()), (1, "done", ["done"]))

    def test_a_command_that_was_denied_access_shows_its_exit_code_and_error(self):
        for code, err in ((1, "Access is denied."), (5, "no such right"), (1, "Erişim engellendi.")):
            with self.subTest(code=code, err=err):
                self.spawn.child = FakeChild(b"first line", err.encode(), code)
                job, card_id = self.ask()
                self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
                self.assertEqual((job["state"], job["answer"]),
                                 ("done", f"exit code {code}\n[stdout]\nfirst line\n[stderr]\n{err}"))
        self.assertEqual((self.grants(), len(self.spawn.calls)), (["done"] * 3, 3))

    def test_after_a_restart_an_old_card_runs_nothing_and_a_new_ask_works(self):
        _, old = self.ask()
        self.desk = self.open_desk()
        got = self.desk.tap(old)
        self.assertEqual((got.verdict, got.reason), (card_flow.REFUSED, "unknown card"))
        self.assertEqual((self.spawn.calls, self.desk.ledger.exists()), ([], False))
        job, card_id = self.ask()
        self.assertNotEqual(card_id, old)
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual((job["state"], len(self.spawn.calls)), ("done", 1))

    def test_a_crash_while_the_command_runs_never_runs_it_again(self):
        self.spawn.child = FakeChild(wait_error=Killed())
        job, card_id = self.ask()
        with self.assertRaises(Killed):
            self.desk.tap(card_id)
        self.desk, self.spawn.child = self.open_desk(), FakeChild(b"ok")
        self.assertEqual(self.grants(), ["consumed"])
        self.assertEqual(self.desk.store.cards[card_id].status, talk_card.APPROVED)
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.REFUSED)
        out = self.desk.run(job, card_grant_store.load(self.desk.ledger))
        self.assertEqual((out.status, out.reason), (shell_card.REFUSED, "grant:already_consumed"))
        self.assertEqual(len(self.spawn.calls), 1)
        job, card_id = self.ask()  # the ledger with the lost run still takes the next one
        self.assertEqual(self.desk.tap(card_id).verdict, card_flow.APPROVED)
        self.assertEqual(self.grants(), ["consumed", "done"])


if __name__ == "__main__":
    unittest.main()
