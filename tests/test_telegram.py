import json
from http.client import RemoteDisconnected
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.bot.handlers import ANIMATED_EMOJI, Telegram, TelegramError, animated, button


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

    def test_emoji_become_animated_in_texts_and_button_icons(self):
        fire, keycap = ANIMATED_EMOJI["🔥"], ANIMATED_EMOJI["1️⃣"]
        tag = lambda key, shown: f'<tg-emoji emoji-id="{ANIMATED_EMOJI[key]}">{shown}</tg-emoji>'
        plain = animated({"text": "⚠️ a < b & 1️⃣"})
        self.assertEqual((plain["text"], plain["parse_mode"]), (f"{tag('⚠', '⚠️')} a &lt; b &amp; {tag('1️⃣', '1️⃣')}", "HTML"))
        kept = f'<code>🔥</code><pre>🔥</pre>{tag("🔥", "🔥")}👍🏽'  # code, emoji already animated, a skin tone
        self.assertEqual(animated({"text": kept, "parse_mode": "HTML"})["text"], kept)
        self.assertEqual(animated({"caption": "<b>🔥</b>", "parse_mode": "HTML"})["caption"], f"<b>{tag('🔥', '🔥')}</b>")
        self.assertNotIn("parse_mode", animated({"text": "không có gì"}))
        rows = [[button("🔥 Mua", "a"), button("🔥 Canva", "b", icon="7"), button("Mua 🔥", "c"), button("🔥", "d"), button("1", "e")]]
        result = animated({"text": "x", "reply_markup": {"inline_keyboard": rows}})["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([(entry["text"], entry.get("icon_custom_emoji_id")) for entry in result],
                         [("Mua", fire), ("🔥 Canva", "7"), ("Mua 🔥", None), ("🔥", None), ("1", None)])
        self.assertEqual(rows[0][0]["text"], "🔥 Mua")  # the caller's rows are not changed
        self.assertTrue(keycap.isdigit())


if __name__ == "__main__":
    unittest.main()
