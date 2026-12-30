"""PUSHRING2: the switch "pushover_live" of service.json - lenient, only JSON true turns the ring on."""
import unittest

from jarvis.face import service_config


class PushoverSwitchTest(unittest.TestCase):
    def parsed(self, raw):
        got = service_config.parse(raw)
        self.assertIsInstance(got, service_config.ServiceConfig)
        return got.pushover_live, got.pushover_live_ignored

    def test_neg_off_without_the_switch(self):
        self.assertEqual(self.parsed(b"{}"), (False, False))
        self.assertEqual((service_config.ServiceConfig().pushover_live,
                          service_config.ServiceConfig().pushover_live_ignored), (False, False))

    def test_neg_only_json_true_turns_it_on(self):
        for raw in (b"false", b'"true"', b'"True"', b"1", b"1.0", b"0", b"null", b"[true]", b'{"on": true}', b'""'):
            with self.subTest(raw=raw):
                self.assertEqual(self.parsed(b'{"pushover_live": ' + raw + b"}"), (False, raw != b"false"))

    def test_neg_a_bad_value_keeps_the_rest_of_the_file(self):
        got = service_config.parse(b'{"pushover_live": "yes", "net": {"port": 47001}, "telegram_live": true}')
        self.assertEqual((got.port, got.telegram_live, got.pushover_live, got.pushover_live_ignored),
                         (47001, True, False, True))

    def test_neg_the_other_switches_do_not_turn_it_on(self):
        self.assertEqual(self.parsed(b'{"telegram_live": true, "brain_live": true}'), (False, False))

    def test_json_true_turns_it_on(self):
        self.assertEqual(self.parsed(b'{"pushover_live": true}'), (True, False))
        self.assertEqual(self.parsed(b'{"pushover_live": true, "telegram_live": false}'), (True, False))


if __name__ == "__main__":
    unittest.main()
