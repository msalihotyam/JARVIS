"""FACECONNECT1: connect.choose / UnpairedService.pair with fake stores and factories; no network, no disk."""
import ast
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jarvis.face.connect as connect
import jarvis.face.keystore as keystore
import jarvis.face.net_client as net_client
import jarvis.face.port as port
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT

KEY = "k" * 32
SOURCE = Path(connect.__file__).read_text(encoding="utf-8")


def boom(*_args, **_kwargs):
    raise RuntimeError("boom")


class Store:
    """A fake KeyStore; any method given as an Exception raises it, a value is returned as is."""

    def __init__(self, key=None, address=None, save=None, save_address=None, clear=None):
        self.key = keystore.Refusal("no key") if key is None else key
        self.address = address
        self.results = {"save": save, "save_address": save_address, "clear": clear}
        self.saved = {}
        self.calls = []

    def _answer(self, name):
        self.calls.append(name)
        result = self.results[name]
        if isinstance(result, Exception):
            raise result
        return result

    def load(self):
        self.calls.append("load")
        if isinstance(self.key, Exception):
            raise self.key
        return self.key

    def load_address(self):
        self.calls.append("load_address")
        if isinstance(self.address, Exception):
            raise self.address
        return self.address

    def save(self, key):
        result = self._answer("save")
        if result is None:
            self.saved["key"] = key
        return result

    def save_address(self, ip, port_number):
        result = self._answer("save_address")
        if result is None:
            self.saved["address"] = (ip, port_number)
        return result

    def clear(self):
        result = self._answer("clear")
        self.saved.clear()
        return result


class Pairer:
    def __init__(self, answer):
        self.answer = answer
        self.built = []

    def __call__(self, ip, port_number):
        self.built.append((ip, port_number))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self

    def pair(self, code, name):
        return self.answer


def remote_ok(address, port_number, key):
    return port.FakeService([])


def local_ok():
    return port.FakeService([])


def paired():
    return Store(keystore.DeviceKey(KEY), ("127.0.0.1", 8765))


class ChooseTests(unittest.TestCase):
    def test_acc1_acc2_sample_flag_first_without_touching_the_store(self):
        store = paired()
        choice = connect.choose(store, boom, boom, sample=True)
        self.assertEqual(("sample", ""), (choice.mode, choice.address))
        self.assertIs(port.ViewModel, type(choice.service.view()))
        self.assertEqual([], store.calls)

    def test_acc2_stored_key_and_address_build_remote(self):
        seen = []
        choice = connect.choose(paired(), lambda *a: seen.append(a) or port.FakeService([]), boom)
        self.assertEqual(("remote", "127.0.0.1"), (choice.mode, choice.address))
        self.assertEqual([("127.0.0.1", 8765, KEY)], seen)

    def test_acc2_no_key_and_a_local_service_is_local(self):
        local = port.FakeService([])
        choice = connect.choose(Store(), boom, lambda: local)
        self.assertEqual(("local", ""), (choice.mode, choice.address))
        self.assertIs(local, choice.service)

    def test_acc2_otherwise_unpaired_with_an_empty_view_refusing_everything(self):
        choice = connect.choose(Store(), boom, lambda: None)
        self.assertEqual(("unpaired", ""), (choice.mode, choice.address))
        model = choice.service.view()
        self.assertIs(port.ViewModel, type(model))
        self.assertEqual(model, port.present([], {"ring": "idle"}, None, "yazili", "reader"))
        for command in (None, "send", object(), *HOSTILE_TEXT[:5]):
            with self.subTest(command=command):
                self.assertEqual(port.Refusal("unpaired"), choice.service.submit(command))
                self.assertEqual(port.Refusal("unpaired"), choice.service.send(command))

    def test_acc3_neg1_store_outcomes_times_factories_never_raise_and_never_sample(self):
        stores = {
            "default refused": keystore.Refusal("DPAPI unavailable"),
            "none": None,
            "load refused": Store(keystore.Refusal("unreadable")),
            "load raises": Store(RuntimeError("x")),
            "load junk": Store(object()),
            "address refused": Store(keystore.DeviceKey(KEY), keystore.Refusal("no address")),
            "address raises": Store(keystore.DeviceKey(KEY), RuntimeError("x")),
            "key without address": Store(keystore.DeviceKey(KEY), None),
            "bad key": Store(keystore.DeviceKey("short"), ("127.0.0.1", 8765)),
            "no key": Store(),
        }
        factories = {"refuse": lambda *a: port.Refusal("down"), "none": lambda *a: None, "raise": boom}
        for store_name, store in stores.items():
            for remote_name, remote in factories.items():
                for local_name, local in factories.items():
                    with self.subTest(store=store_name, remote=remote_name, local=local_name):
                        choice = connect.choose(store, remote, local)
                        self.assertEqual("unpaired", choice.mode)
                        self.assertIs(connect.UnpairedService, type(choice.service))
                        self.assertIs(str, type(choice.service.reason))
                        self.assertEqual("", choice.address)

    def test_acc3_a_keystore_refusal_is_never_local(self):
        for store in (keystore.Refusal("x"), Store(keystore.Refusal("unreadable")), Store(RuntimeError("x"))):
            with self.subTest(store=store):
                choice = connect.choose(store, remote_ok, local_ok)
                self.assertEqual("unpaired", choice.mode)
        self.assertEqual("DPAPI unavailable", connect.choose(keystore.Refusal("DPAPI unavailable"),
                                                             remote_ok, local_ok).service.reason)

    def test_a_local_busy_keeps_its_reason(self):
        choice = connect.choose(Store(), boom, lambda: port.Refusal("busy"))
        self.assertEqual(("unpaired", "busy"), (choice.mode, choice.service.reason))

    def test_neg2_a_stored_address_breaking_the_rule_is_unpaired(self):
        bad = [("8.8.8.8", 8765), ("localhost", 8765), ("::1", 8765), ("127.0.0.1", 80), ("127.0.0.1", True),
               ("127.0.0.1", 8765.0), ("127.0.0.1",), ["127.0.0.1", 8765], ("127.0.0.01", 8765)]
        bad += [(text, 8765) for text in HOSTILE_TEXT] + [("127.0.0.1", n) for n in HOSTILE_NUMBERS]
        for address in bad:
            with self.subTest(address=address):
                choice = connect.choose(Store(keystore.DeviceKey(KEY), address), boom, local_ok)
                self.assertEqual("unpaired", choice.mode)


class PairTests(unittest.TestCase):
    def test_acc4_success_saves_key_and_address_and_calls_on_paired_once(self):
        store, calls, pairer = Store(), [], Pairer(("dev-1", KEY))
        service = connect.choose(store, boom, lambda: None, on_paired=lambda: calls.append(1),
                                 pair_factory=pairer).service
        self.assertEqual("dev-1", service.pair("100.64.0.2", 8765, "123456", "laptop"))
        self.assertEqual({"key": KEY, "address": ("100.64.0.2", 8765)}, store.saved)
        self.assertEqual([("100.64.0.2", 8765)], pairer.built)
        self.assertEqual([1], calls)

    def test_neg3_bad_servers_are_refused_before_the_factory_is_called(self):
        class Port(int):
            pass

        class Text(str):
            pass
        bad = [("8.8.8.8", 8765), ("example.com", 8765), ("::1", 8765), ("127.0.0.1", 80), ("127.0.0.1", 70000),
               ("127.0.0.1", True), ("127.0.0.1", "8765"), ("127.0.0.1", Port(8765)), (Text("127.0.0.1"), 8765)]
        bad += [(text, 8765) for text in HOSTILE_TEXT] + [("127.0.0.1", n) for n in HOSTILE_NUMBERS]
        for address, number in bad:
            with self.subTest(address=address, port=number):
                store, pairer = Store(), Pairer(("dev-1", KEY))
                answer = connect.UnpairedService(store, pairer).pair(address, number, "1", "n")
                self.assertEqual(port.Refusal("bad_server"), answer)
                self.assertEqual([], pairer.built)
                self.assertEqual({}, store.saved)

    def test_neg4_a_failed_pair_leaves_the_store_unchanged(self):
        cases = {
            "factory refuses": (Pairer(port.Refusal("wrong code")), {}),
            "factory raises": (Pairer(RuntimeError("x")), {}),
            "malformed": (Pairer(("dev-1", "short")), {}),
            "save refuses": (Pairer(("dev-1", KEY)), {"save": keystore.Refusal("disk")}),
            "save raises": (Pairer(("dev-1", KEY)), {"save": RuntimeError("x")}),
            "address refused": (Pairer(("dev-1", KEY)), {"save_address": keystore.Refusal("disk")}),
            "address raises": (Pairer(("dev-1", KEY)), {"save_address": RuntimeError("x")}),
        }
        for name, (pairer, results) in cases.items():
            with self.subTest(case=name):
                store, calls = Store(**results), []
                service = connect.UnpairedService(store, pairer, on_paired=lambda: calls.append(1))
                answer = service.pair("127.0.0.1", 8765, "1", "n")
                self.assertIs(port.Refusal, type(answer))
                self.assertEqual({}, store.saved)
                self.assertEqual([], calls)

    def test_pair_without_a_store_refuses(self):
        pairer = Pairer(("dev-1", KEY))
        self.assertEqual(port.Refusal("unpaired"),
                         connect.UnpairedService(None, pairer).pair("127.0.0.1", 8765, "1", "n"))
        self.assertEqual([], pairer.built)

    def test_factory_neg1_a_none_factory_is_unavailable_and_sends_nothing(self):
        for service in (connect.UnpairedService(Store()), connect.UnpairedService(Store(), None),
                        connect.choose(Store(), boom, lambda: None).service):
            with self.subTest(service=service):
                store = service.store
                self.assertEqual(port.Refusal("unavailable"), service.pair("127.0.0.1", 8765, "1", "n"))
                self.assertEqual({}, store.saved)

    def test_factory_acc2_choose_hands_its_pair_factory_to_every_unpaired_service(self):
        for store in (Store(), keystore.Refusal("x"), Store(RuntimeError("x"))):
            with self.subTest(store=store):
                pairer = Pairer(("dev-1", KEY))
                service = connect.choose(store, boom, lambda: None, pair_factory=pairer).service
                self.assertIs(pairer, service._pair_factory)

    def test_factory_neg2_public_host_name_and_ipv6_never_reach_the_factory(self):
        for address in ("8.8.8.8", "example.com", "localhost", "::1", "fe80::1", "[::1]", "2001:db8::1"):
            with self.subTest(address=address):
                store, pairer = Store(), Pairer(("dev-1", KEY))
                answer = connect.UnpairedService(store, pairer).pair(address, 8765, "1", "n")
                self.assertEqual(port.Refusal("bad_server"), answer)
                self.assertEqual([], pairer.built)
                self.assertEqual({}, store.saved)

    def test_factory_acc3_neg3_raise_or_junk_is_the_unreachable_failure_and_the_store_is_unchanged(self):
        class Unreachable(Pairer):
            def pair(self, code, name):  # net_client.RemoteService.pair raises ServiceUnavailable("unreachable")
                raise ConnectionError("unreachable")

        def junk(value):
            return lambda ip, port_number: value
        factories = {"unreachable": Unreachable(None), "factory raises": Pairer(RuntimeError("x")), "boom": boom,
                     "returns None": junk(None), "returns object": junk(object()), "returns 42": junk(42),
                     "returns text": junk("x"), "returns refusal": junk(port.Refusal("x")),
                     "not callable": object(), "a string": "x"}
        for name, factory in factories.items():
            with self.subTest(factory=name):
                store, calls = Store(), []
                service = connect.UnpairedService(store, factory, on_paired=lambda: calls.append(1))
                self.assertEqual(port.Refusal("failed"), service.pair("127.0.0.1", 8765, "1", "n"))
                self.assertEqual({}, store.saved)
                self.assertEqual([], store.calls)
                self.assertEqual([], calls)

    def test_factory_neg4_the_code_never_shows_in_a_log_repr_or_failure_text(self):
        code = "947361"
        pairers = [Pairer(("dev-1", KEY)), Pairer(RuntimeError(code)), Pairer(port.Refusal(code)),
                   Pairer(port.Refusal("wrong " + code)), Pairer(keystore.Refusal(code)), Pairer(code),
                   Pairer((code, "short")), Pairer(ValueError("bad code " + code))]
        for pairer in pairers:
            with self.subTest(answer=type(pairer.answer).__name__):
                store = Store()
                choice = connect.choose(store, boom, lambda: None, pair_factory=pairer)
                service = choice.service
                with self.assertNoLogs(level="DEBUG"):
                    answer = service.pair("127.0.0.1", 8765, code, "n")
                texts = [repr(service), repr(choice), repr(answer), str(answer), str(service.reason),
                         *map(repr, vars(service).values()), repr(store.calls)]
                if type(answer) is port.Refusal:
                    texts.append(answer.reason)
                for text in texts:
                    self.assertNotIn(code, text)


class PairOverTests(unittest.TestCase):  # NITROWORD1FIX: the stored key stays until a pairing over it is complete
    NEW, HERE, THERE = "n" * 32, ("100.64.0.5", 47113), ("100.64.0.6", 47113)

    class Kept(Store):
        """What was saved is what loads, as on the disk; `fail` names the calls that refuse, in order."""

        def __init__(self, key, address, fail=()):
            super().__init__(key, address)
            self.fail = list(fail)

        def _answer(self, name):
            self.calls.append(name)
            if self.fail and self.fail[0] == name:
                self.fail.pop(0)
                return keystore.Refusal("disk")
            return None

        def save(self, key):
            if (result := super().save(key)) is None:
                self.key = keystore.DeviceKey(key)
            return result

        def save_address(self, ip, port_number):
            if (result := super().save_address(ip, port_number)) is None:
                self.address = (ip, port_number)
            return result

        def clear(self):
            result = super().clear()
            self.key = keystore.Refusal("no key")
            return result

        def _place(self, name, create):  # NITROWORD1FIX2: a tie is written, never read back here (Disk has real files)
            return None

        def _protect(self, plain):
            return bytes(byte ^ 0x5A for byte in plain)

        def _write(self, name, data):
            return self._answer("tie")

    class Disk(keystore.KeyStore):
        """The real store in a temp folder; the process dies before write number `cut` (from 0)."""
        __slots__ = ("cut", "before")

        def __init__(self, root):
            def turned(data):
                return bytes(byte ^ 0x5A for byte in data)
            super().__init__(root, turned, turned)
            self.cut, self.before = None, None

        def _write(self, name, data):
            if self.before is not None:
                self.before()
            if self.cut is not None:
                if self.cut == 0:
                    raise SystemExit("the process dies here")
                self.cut -= 1
            return super()._write(name, data)

    class Remote:
        def __init__(self):
            self.taken, self.pairing = [], None

        def take_key(self, key):
            self.taken.append(key)

    def opened(self, fail=(), answer=None, on_paired=None):
        store, remote = self.Kept(keystore.DeviceKey(KEY), self.HERE, fail), self.Remote()
        said = ("pc-1", self.NEW) if answer is None else answer
        choice = connect.choose(store, lambda *a: remote, boom, pair_factory=lambda *a: Pairer(said), on_paired=on_paired)
        self.assertEqual("remote", choice.mode)
        return store, remote

    def test_a_pairing_over_the_stored_key_replaces_it_and_the_open_window_uses_it(self):
        told = []
        store, remote = self.opened(on_paired=lambda: told.append(1))
        self.assertEqual("pc-1", remote.pairing(*self.HERE, "123456", "Nitro"))
        self.assertEqual((self.NEW, self.HERE), (store.key.reveal(), store.address))
        self.assertEqual(([self.NEW], [1]), (remote.taken, told))
        self.assertNotIn("clear", store.calls)

    def test_neg_a_key_of_another_address_never_reaches_the_open_window(self):
        store, remote = self.opened()
        self.assertEqual("pc-1", remote.pairing(*self.THERE, "123456", "Nitro"))
        self.assertEqual((self.NEW, self.THERE), (store.key.reveal(), store.address))
        self.assertEqual([], remote.taken)

    def test_neg_a_pairing_that_fails_keeps_the_stored_key(self):
        for answer in (port.Refusal("unpaired"), port.Refusal("unreachable"), ("pc-1", "short"), 7):
            with self.subTest(answer=repr(answer)[:60]):
                store, remote = self.opened(answer=answer)
                self.assertIs(port.Refusal, type(remote.pairing(*self.HERE, "123456", "Nitro")))
                self.assertEqual((KEY, self.HERE, []), (store.key.reveal(), store.address, remote.taken))
                self.assertEqual({}, store.saved)

    def test_neg_a_new_key_that_cannot_be_saved_keeps_the_stored_key(self):
        for fail in (("tie",), ("save_address",), ("save",)):
            with self.subTest(fail=fail):
                store, remote = self.opened(fail)
                self.assertEqual("save_failed", remote.pairing(*self.THERE, "123456", "Nitro").reason)
                self.assertEqual((KEY, self.HERE, []), (store.key.reveal(), store.address, remote.taken))
                self.assertNotIn("clear", store.calls)

    def test_neg_a_stored_key_that_cannot_be_read_now_is_not_paired_over(self):
        for name, load in (("refused", lambda: keystore.Refusal("no key")), ("raises", boom), ("junk", lambda: KEY)):
            with self.subTest(load=name):
                store, remote = self.opened()
                pairer = Pairer(("pc-1", self.NEW))
                store.load = load
                over = connect._pairing_over(store, remote, self.HERE, pairer, None)
                self.assertEqual("save_failed", over(*self.HERE, "123456", "Nitro").reason)
                self.assertEqual([], pairer.built)  # the code is not spent
                self.assertEqual((KEY, self.HERE, []), (store.key.reveal(), store.address, remote.taken))

    def test_the_same_address_that_cannot_be_written_again_ends_the_pairing_well(self):
        store, remote = self.opened(("save_address",))
        self.assertEqual("pc-1", remote.pairing(*self.HERE, "123456", "Nitro"))
        self.assertEqual((self.NEW, self.HERE, [self.NEW]), (store.key.reveal(), store.address, remote.taken))
        self.assertNotIn("clear", store.calls)

    def test_neg_the_old_address_is_put_back_on_a_later_try(self):
        store, remote = self.opened(("save",))
        turns = iter((None, "disk", "disk", None))  # THERE is written, HERE only on the third try
        write = store.save_address
        store.save_address = lambda *server: write(*server) if next(turns) is None else keystore.Refusal("disk")
        self.assertEqual("save_failed", remote.pairing(*self.THERE, "123456", "Nitro").reason)
        self.assertEqual((KEY, self.HERE, []), (store.key.reveal(), store.address, remote.taken))
        self.assertNotIn("clear", store.calls)

    def test_the_open_window_takes_the_new_key_without_reading_the_store_again(self):
        store, remote = self.opened(on_paired=lambda: setattr(store, "load", boom))
        self.assertEqual("pc-1", remote.pairing(*self.HERE, "123456", "Nitro"))
        self.assertEqual([self.NEW], remote.taken)

    def disk(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = self.Disk(os.path.realpath(folder.name))
        self.assertIsNone(store.save(KEY))
        self.assertIsNone(store.save_address(*self.HERE))
        return store

    def start(self, store, answer=None):
        """(mode, what the next start would send and where, its service)"""
        built, remote = [], self.Remote()

        def factory(ip, port_number, key):
            built.append((key, (ip, port_number)))
            return remote
        choice = connect.choose(store, factory, boom, pair_factory=lambda *a: Pairer(answer or ("pc-1", self.NEW)))
        return choice.mode, built, choice.service

    OLD_PAIR, NEW_PAIR = (KEY, HERE), (NEW, THERE)

    def test_neg_a_cut_at_any_write_never_sends_a_key_to_the_other_address(self):  # CLREV-NITROWORD1FIX F1
        ends = []
        for cut in range(4):
            with self.subTest(cut=cut):
                store = self.disk()
                _, _, remote = self.start(store)
                store.cut = cut
                try:
                    done = remote.pairing(*self.THERE, "123456", "Nitro")
                except SystemExit:
                    done = None
                store.cut = None
                mode, built, again = self.start(store)
                self.assertEqual("remote", mode)
                self.assertIn(built, ([self.OLD_PAIR], [self.NEW_PAIR]))
                ends.append((done, built[0][0]))
                self.assertEqual("pc-1", again.pairing(*self.THERE, "123456", "Nitro"))  # and it is repaired
                self.assertEqual([self.NEW_PAIR], self.start(store)[1])
        self.assertEqual([(None, KEY)] * 3 + [("pc-1", self.NEW)], ends)

    def test_race_a_start_during_a_pairing_never_reads_a_mixed_pair(self):  # two windows, one store
        store, seen = self.disk(), []
        _, _, remote = self.start(store)
        store.before = lambda: seen.append(self.start(store)[1])
        self.assertEqual("pc-1", remote.pairing(*self.THERE, "123456", "Nitro"))
        self.assertEqual([[self.OLD_PAIR]] * 3, seen)
        for reads, sent in enumerate((self.NEW_PAIR, self.OLD_PAIR, self.OLD_PAIR)):
            with self.subTest(reads=reads):  # the other way round: the whole pairing inside a start, after `reads` reads
                store = self.disk()
                _, _, remote = self.start(store)
                place, left = store._place, [reads]

                class Slow:
                    def __getattr__(_, name):
                        return getattr(store, name)

                    def step(_):
                        left[0] -= 1
                        if left[0] == -1:
                            self.assertEqual("pc-1", remote.pairing(*self.THERE, "123456", "Nitro"))

                    def load(slow):
                        slow.step()
                        return store.load()

                    def load_address(slow):
                        slow.step()
                        return store.load_address()

                    def _place(slow, *args):
                        slow.step()
                        return place(*args)
                self.assertEqual([sent], self.start(Slow())[1])
                self.assertEqual([self.NEW_PAIR], self.start(store)[1])

    def test_neg_a_new_key_that_is_not_saved_never_stays_with_an_address_that_cannot_go_back(self):
        store = self.disk()
        _, _, remote = self.start(store)
        tries, write = [], store.save_address

        class Stuck:
            def __getattr__(_, name):
                return getattr(store, name)

            def save(_, key):
                return keystore.Refusal("disk")

            def save_address(_, *server):
                tries.append(server)
                return write(*server) if len(tries) == 1 else keystore.Refusal("disk")
        over = connect._pairing_over(Stuck(), remote, self.HERE, Pairer(("pc-1", self.NEW)), None)
        self.assertEqual("save_failed", over(*self.THERE, "123456", "Nitro").reason)
        self.assertEqual([self.THERE] + [self.HERE] * 3, tries)
        self.assertEqual(self.THERE, store.load_address())
        self.assertEqual([self.OLD_PAIR], self.start(store)[1])

    def test_a_tie_of_a_replaced_key_does_not_move_a_later_pair(self):
        store = self.disk()
        self.assertEqual("pc-1", self.start(store)[2].pairing(*self.THERE, "123456", "Nitro"))
        self.assertEqual([self.NEW_PAIR], self.start(store)[1])
        third = "t" * 32
        self.assertEqual("pc-1", self.start(store, ("pc-1", third))[2].pairing(*self.HERE, "123456", "Nitro"))
        self.assertEqual([(third, self.HERE)], self.start(store)[1])

    def test_neg_a_tie_that_cannot_be_read_sends_nothing_and_a_new_pairing_ends_that(self):
        turned = self.Disk(None)._protect
        for name, blob in (("noise", b"\xff" * 40), ("cut", turned(KEY.encode())), ("host", turned(f"{KEY} 8.8.8.8 47113".encode())),
                           ("port", turned(f"{KEY} 100.64.0.5 x".encode())), ("key", turned(b"k 100.64.0.5 47113")),
                           ("large", b"x" * (keystore.KEY_BLOB_CAP + 1))):
            with self.subTest(tie=name):
                store = self.disk()
                self.assertIsNone(store._write("pair.old", blob))
                mode, built, service = self.start(store)
                self.assertEqual(("unpaired", [], "address unreadable"), (mode, built, service.reason))
                self.assertEqual(KEY, store.load().reveal())  # refused, not deleted
                self.assertEqual("pc-1", service.pair(*self.THERE, "123456", "Nitro"))
                self.assertEqual([self.NEW_PAIR], self.start(store)[1])

    def test_neg_a_tie_that_cannot_be_opened_or_emptied_sends_nothing(self):
        store = self.disk()
        os.mkdir(store._place("pair.old", False))  # neither open nor replace works on a folder
        mode, built, service = self.start(store)
        self.assertEqual(("unpaired", []), (mode, built))
        self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
        self.assertEqual((KEY, "unpaired", []), (store.load().reveal(), *self.start(store)[:2]))
        os.rmdir(store._place("pair.old", False))  # it was held only for a while: the stored key meets its own address
        self.assertEqual([self.OLD_PAIR], self.start(store)[1])

    def held_tie(self, store):
        """The unpaired service of a store whose tie can be neither read nor emptied."""
        os.mkdir(store._place("pair.old", False))
        return self.start(store)[2]

    def pair_state(self, store):
        """What is stored: the key and the address, None for one that is not there."""
        key, address = store.load(), store.load_address()
        return (key.reveal() if type(key) is keystore.DeviceKey else None, address if type(address) is tuple else None)

    def test_save_failed_leaves_no_new_pair_stored(self):
        store = self.disk()
        self.assertEqual("save_failed", self.held_tie(store).pair(*self.THERE, "123456", "Nitro").reason)
        self.assertEqual((KEY, self.HERE), self.pair_state(store))
        for name, lost in (("no key", "device.key"), ("no address", "server.json")):
            with self.subTest(before=name):
                store = self.disk()
                service = self.held_tie(store)
                os.unlink(store._place(lost, False))
                self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
                self.assertEqual((None, None), self.pair_state(store))

    def test_neg_an_old_pair_that_cannot_be_written_back_leaves_none(self):
        for bad, left in ((2, (KEY, self.HERE)), (9, (None, None))):  # refused writes after key, address and tie
            with self.subTest(refused=bad):
                store = self.disk()
                service, turns, write = self.held_tie(store), [], store._write

                def flaky(name, data):
                    turns.append(name)
                    return keystore.Refusal("disk") if 3 < len(turns) <= 3 + bad else write(name, data)
                with mock.patch.object(self.Disk, "_write", lambda _, name, data: flaky(name, data)):
                    self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
                self.assertEqual(left, self.pair_state(store))

    def test_neg_the_new_key_is_gone_before_the_old_address_is_back(self):
        store = self.disk()
        service, seen, write = self.held_tie(store), [], store._write

        def watch(name, data):
            seen.append((name, os.path.exists(store._place("device.key", False))))
            return write(name, data)
        with mock.patch.object(self.Disk, "_write", lambda _, name, data: watch(name, data)):
            self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
        self.assertEqual([("server.json", False), ("device.key", False)], seen[-2:])  # a cut leaves no mixed pair

    def stuck_key(self, times):
        """While device.key cannot be deleted, `times` times; the rest of the disk works."""
        unlink, left = os.unlink, [times]

        def held(path, *args, **kwargs):
            if os.path.basename(path) == "device.key" and left[0]:
                left[0] -= 1
                raise PermissionError(13, "in use")
            return unlink(path, *args, **kwargs)
        return mock.patch.object(os, "unlink", held)

    def test_neg_a_new_key_that_cannot_be_deleted_never_gets_the_old_address(self):  # CLREV-PK5NET1 F1
        for times, sent in ((1, self.OLD_PAIR), (2, self.OLD_PAIR), (99, self.NEW_PAIR)):
            with self.subTest(refused=times):
                store = self.disk()
                service, seen, write = self.held_tie(store), [], store._write

                def watch(name, data):
                    result = write(name, data)
                    seen.append(self.pair_state(store))
                    return result
                with self.stuck_key(times), mock.patch.object(self.Disk, "_write", lambda _, name, data: watch(name, data)):
                    self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
                self.assertNotIn((self.NEW, self.HERE), seen[1:])  # [0]: the new key, before its own address follows
                self.assertEqual(sent, self.pair_state(store))
                os.rmdir(store._place("pair.old", False))  # the tie was held only for a while
                self.assertEqual([sent], self.start(store)[1])

    def test_neg_a_new_key_without_its_address_that_cannot_be_deleted_is_tied_to_its_own_server(self):
        for old in ("unreadable", "missing"):  # and its address is still there
            with self.subTest(old=old):
                store = self.disk()
                if old == "unreadable":
                    self.assertIsNone(store._write("device.key", b"\xff" * 40))
                else:
                    os.unlink(store._place("device.key", False))
                service, write = self.start(store)[2], store._write

                def flaky(name, data):
                    return keystore.Refusal("disk") if name == "server.json" else write(name, data)
                with self.stuck_key(99), mock.patch.object(self.Disk, "_write", lambda _, name, data: flaky(name, data)):
                    self.assertEqual("save_failed", service.pair(*self.THERE, "123456", "Nitro").reason)
                self.assertEqual((self.NEW, self.HERE), self.pair_state(store))
                self.assertEqual([self.NEW_PAIR], self.start(store)[1])

    def test_an_accepted_answer_empties_a_mark_that_could_not_be_read_at_the_start(self):  # CLREV-PK5NET1 F2
        store = self.disk()
        mark, unprotect = net_client._mark(KEY, 3), store._unprotect
        self.assertIsNone(connect._keep_mark(store, mark))

        def not_now(blob):
            if (plain := unprotect(blob)) == mark.encode():
                raise OSError("not now")
            return plain
        for status, asks_after in ((503, 0), (204, 3)):  # only an accepted key ends the count
            with self.subTest(status=status):
                store._unprotect = not_now
                service, _ = self.real(store, status, once=True)
                store._unprotect = unprotect
                service._poll()
                service, asks = self.real(store)
                service._poll()
                self.assertEqual(asks_after, len(asks))

    def real(self, store, status=401, once=False):
        """(service, asks) of a start with the real client; asks: the keys sent, each answered `status`."""
        asks = []

        def refuse(req, timeout):
            asks.append(req.get_header("Authorization"))
            if once:
                choice.service.close()
            return mock.MagicMock(__enter__=lambda resp: mock.Mock(
                status=status, getheader=lambda name: "0", read=lambda *a: b"", read1=lambda *a: b""))
        choice = connect.choose(store, lambda *a: net_client.RemoteService(
            *a, opener=mock.Mock(open=refuse), clock=lambda delay: None), boom)
        self.assertEqual("remote", choice.mode)
        return choice.service, asks

    def test_the_refusals_of_the_stored_key_outlive_the_window_and_the_key_stays_secret(self):
        store = self.disk()
        service, asks = self.real(store)
        service._poll()
        self.assertEqual(["Bearer " + KEY] * 3, asks)
        service, asks = self.real(store)
        service._poll()
        self.assertEqual(([], True), (asks, service.can_ask_again()))
        with open(store._place(connect.MARK_FILE, False), "rb") as file:
            blob = file.read()
        for data in (blob, store._unprotect(blob)):
            self.assertNotIn(KEY.encode(), data)
        self.assertNotIn(net_client._mark(KEY, 3).encode(), blob)
        self.assertIsNone(store.save(self.NEW))  # another key is asked with from the start
        service, asks = self.real(store)
        service._poll()
        self.assertEqual(3, len(asks))

    def test_neg_a_mark_that_cannot_be_read_or_protected_is_none(self):
        store = self.disk()
        self.assertEqual("", connect._mark_of(store))
        for data in (b"", b"\xff", b"x" * (keystore.KEY_BLOB_CAP + 1)):
            with self.subTest(size=len(data)):
                self.assertIsNone(store._write(connect.MARK_FILE, data))
                service, asks = self.real(store)
                service._poll()
                self.assertEqual(3, len(asks))
        self.assertIsNone(connect._keep_mark(store, "a 1"))
        for bad in (None, b"", "text", b"x" * (keystore.KEY_BLOB_CAP + 1)):
            with self.subTest(protected=repr(bad)[:20]), mock.patch.object(self.Disk, "_protect", lambda *a: bad):
                self.assertIs(keystore.Refusal, type(connect._keep_mark(store, "a 2")))
                self.assertEqual("a 1", connect._mark_of(store))
        self.assertIsNone(connect._keep_mark(store, ""))
        self.assertEqual("", connect._mark_of(store))
        os.unlink(store._place(connect.MARK_FILE, False))
        os.mkdir(store._place(connect.MARK_FILE, False))
        self.assertIsNone(connect._mark_of(store))  # there may be one
        service, asks = self.real(store)
        service._poll()  # the mark cannot be written either: this window still counts
        self.assertEqual(3, len(asks))

    def test_neg_the_old_key_is_never_on_the_disk_as_plain_text(self):
        store = self.disk()
        _, _, remote = self.start(store)
        store._protect = lambda plain: b"v1" + plain  # a protection that does not protect
        self.assertEqual("save_failed", remote.pairing(*self.THERE, "123456", "Nitro").reason)
        store._protect = store._unprotect
        self.assertEqual("pc-1", remote.pairing(*self.THERE, "123456", "Nitro"))
        folder = Path(store._place("pair.old", False)).parent
        self.assertEqual({"device.key", "server.json", "pair.old"}, {file.name for file in folder.iterdir()})
        self.assertFalse([file.name for file in folder.iterdir() if KEY.encode() in file.read_bytes()])

    def test_neg_a_service_that_takes_no_pairing_still_opens(self):
        class Slotted:
            __slots__ = ()
        self.assertEqual("remote", connect.choose(paired(), lambda *a: Slotted(), boom).mode)

    def test_neg_no_store_call_clears_a_key_on_open(self):
        store, _ = self.opened()
        self.assertEqual(["load", "load_address"], store.calls)


class SourceTests(unittest.TestCase):
    def test_neg5_connect_imports_only_port_and_keystore(self):
        modules = set()
        for node in ast.walk(ast.parse(SOURCE)):
            if isinstance(node, ast.Import):
                modules |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
        self.assertEqual({"jarvis.face.keystore", "jarvis.face.port"}, modules)
        for banned in ("talk_", "brain_", "socket", "http", "urllib", "local_service"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, SOURCE)

    def test_neg5_the_static_check_catches_a_banned_import(self):
        tree = ast.parse("import socket\nfrom jarvis.face import local_service\n")
        found = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertIn("socket", found)
        self.assertNotEqual({"jarvis.face.keystore", "jarvis.face.port"}, found)


if __name__ == "__main__":
    unittest.main()
