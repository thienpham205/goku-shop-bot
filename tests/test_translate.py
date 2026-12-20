"""What shops write in Vietnamese reaches buyers who chose English in English; a failure leaves the original."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from app.services.translate import Translations, to_english


class ToEnglishTests(TestCase):
    def test_warranty_shorthand_is_spelled_out_before_google_sees_it(self):
        sent = []
        to_english(["Gemini 6 tháng KBH", "Canva 1Th BHF"], lambda text: sent.append(text) or "x\ny")
        self.assertEqual(sent, ["Gemini 6 tháng no warranty\nCanva 1 tháng full warranty"])
        self.assertEqual(to_english(["Codex 30D BH 24H"], self.fail), ["Codex 30D 24-hour warranty"])  # no request needed

    def test_texts_sent_together_come_back_apart(self):
        answers = {"Tên\nDòng một\n\nDòng hai\nGiá": "Name\nLine one\n\nLine two\nPrice"}
        self.assertEqual(to_english(["Tên", "Plus", "Dòng một\n\nDòng hai", "Giá"], answers.get),
                         ["Name", "Plus", "Line one\n\nLine two", "Price"])
        merged = {"Tên\nGiá": "Name Price", "Tên": "Name", "Giá": "Price"}  # a lost line: each goes alone
        self.assertEqual(to_english(["Tên", "Giá"], merged.get), ["Name", "Price"])
        self.assertEqual(to_english(["Mô\ntả"], lambda _: "Description"), ["Description"])

    def test_a_changed_link_keeps_the_original(self):
        text = "Đăng nhập tại https://example.com/a, hỏi @GokuShop."
        english = "Sign in at https://example.com/a, ask @GokuShop."
        self.assertEqual(to_english([text], lambda _: english), [english])
        self.assertEqual(to_english([text], lambda _: english.replace(".com", ".org")), [text])
        self.assertEqual(to_english(["Mô tả"], lambda _: ""), ["Mô tả"])

    def test_a_long_text_goes_in_pieces_that_keep_every_line(self):
        text = "\n".join(f"Dòng số {number} của bài hướng dẫn" for number in range(400)) + "\n" + "ă" * 9000
        pieces = []
        self.assertEqual(to_english([text], lambda piece: pieces.append(piece) or piece), [text])
        self.assertGreater(len(pieces), 4)
        self.assertLessEqual(max(map(len, pieces)), 4000)


class TranslationsTests(TestCase):
    def open(self, path, ask):
        translations = Translations(path, ask)
        self.addCleanup(translations.db.close)
        return translations

    def wait(self, ready):
        end = monotonic() + 5
        while not ready() and monotonic() < end:
            sleep(0.01)
        self.assertTrue(ready())

    def test_each_text_is_asked_once_and_shared_through_the_file(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path, asked = Path(directory.name) / "translations.sqlite3", []

        def ask(text):
            asked.append(text)
            if len(asked) == 1:
                raise OSError("offline")
            return "Description"
        with patch("app.services.translate.sleep"), self.assertLogs("shop", "WARNING"):
            first = self.open(path, ask)
            self.assertEqual([first.english("Mô tả"), first.english("Mô tả")], ["Mô tả", "Mô tả"])  # the original until ready
            self.wait(lambda: first.english("Mô tả") == "Description")
        self.assertEqual(asked, ["Mô tả"] * 2)  # tried again after the failure, then never again
        self.assertEqual(self.open(path, self.fail).english("Mô tả"), "Description")
        self.assertEqual(first.english("ChatGPT Plus"), "ChatGPT Plus")
        self.assertEqual(asked, ["Mô tả"] * 2)
