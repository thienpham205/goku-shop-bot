import json
from http.client import RemoteDisconnected
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.bot.handlers import Telegram, TelegramError


class FakeConnection:
    script = []
    made = []

    def __init__(self, host, timeout):
        self.host, self.timeout, self.sock, self.sent = host, timeout, None, []
        FakeConnection.made.append(self)

    def request(self, verb, path, body, headers):
        self.sent.append(path)
        step = FakeConnection.script.pop(0)
        if isinstance(step, Exception):
            raise step
        self.reply = step

    def getresponse(self):
        status, body = self.reply
        return SimpleNamespace(status=status, read=lambda: json.dumps(body).encode())

    def close(self):
        pass


class TelegramConnectionTests(unittest.TestCase):
    def test_calls_reuse_one_connection_and_resend_only_when_it_went_stale(self):
        FakeConnection.made.clear()
        FakeConnection.script[:] = [
            (200, {"ok": True, "result": 1}),
            (200, {"ok": True, "result": 2}),
            RemoteDisconnected("idle"),
            (200, {"ok": True, "result": 3}),
            TimeoutError(),
            (400, {"ok": False, "error_code": 400, "description": "bad"}),
        ]
        api = Telegram(SimpleNamespace(token="1:abc", test=False))
        with patch("app.bot.handlers.HTTPSConnection", FakeConnection):
            self.assertEqual(api.call("getMe"), 1)
            self.assertEqual(api.call("getMe"), 2)
            self.assertEqual(len(FakeConnection.made), 1)
            self.assertEqual(FakeConnection.made[0].sent, ["/bot1:abc/getMe"] * 2)
            self.assertEqual(api.call("sendMessage"), 3)  # the closed idle connection is replaced once
            self.assertEqual(len(FakeConnection.made), 2)
            with self.assertRaises(TelegramError) as lost:
                api.call("sendMessage")  # a timeout may have been delivered, so it is not resent
            self.assertEqual(lost.exception.code, 0)
            with self.assertRaises(TelegramError) as rejected:
                api.call("sendMessage")
            self.assertEqual(rejected.exception.code, 400)
        self.assertEqual(FakeConnection.script, [])
        self.assertEqual(len(FakeConnection.made), 3)


if __name__ == "__main__":
    unittest.main()
