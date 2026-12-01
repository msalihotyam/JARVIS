"""FACECONNECT1: connect.choose / UnpairedService.pair with fake stores and factories; no network, no disk."""
import ast
import unittest
from pathlib import Path

import jarvis.face.connect as connect
import jarvis.face.keystore as keystore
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
