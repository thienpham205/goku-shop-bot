"""English for what shops and sellers write in Vietnamese (names, descriptions, guides), by Google Translate without a key.

Each text is translated once, in the background, and kept in a file the bots of one server share. Until then, and when
Google does not answer, buyers read the original. Delivered accounts never pass through here.
"""

import json
import logging
import re
import sqlite3
import threading
from queue import Queue
from time import sleep
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# shortcut: an unofficial address Google may limit or close; move to the Cloud Translation API (with a key) if it does.
URL = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=vi&tl=en&dt=t"
LOG = logging.getLogger("shop")
VIETNAMESE = re.compile("[À-ỹ]")
LINK = re.compile(r"https?://[^\s|,;()<>\"']+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+|@\w{4,}")
PIECE = 4000  # characters in one request
# Seller shorthand Google misreads: "6 tháng KBH" (no warranty) came back as "6 months warranty".
SHORTHAND = [(re.compile(pattern, re.IGNORECASE), english) for pattern, english in (
    (r"\bKBH\b", "no warranty"),
    (r"\bBHF\b", "full warranty"),
    (r"\bBH\s*(\d+)\s*(?:D|ngày)\b", r"\1-day warranty"),
    (r"\bBH\s*(\d+)\s*(?:H|giờ)\b", r"\1-hour warranty"),
    (r"\bBH\s*(\d+)\s*(?:M|Th|tháng)\b", r"\1-month warranty"),
    (r"\bBH\b", "bảo hành"),
    (r"\b(\d+)\s*(?-i:TH|Th)\b", r"\1 tháng"),
    (r"\b(?:nâng (?:cấp )?)?chính chủ\b", "(on your own account)"),
    (r"\b(?:acc |tài khoản )?cấp sẵn\b", "(ready-made account)"),
)]


def prepared(text):
    for pattern, english in SHORTHAND:
        text = pattern.sub(english, text)
    return text


def google(text):
    sleep(4)  # about a hundred requests in a row made Google refuse this address for a while
    request = Request(URL, urlencode({"q": text}).encode(), {"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=15) as response:
        return "".join(part[0] for part in json.load(response)[0] if part[0])


def ask_long(text, ask):
    """A text of any length, sent in pieces cut at line ends."""
    english = ""
    for piece in re.findall(rf"(?s).{{1,{PIECE}}}(?:\n|\Z)|.{{1,{PIECE}}}", text):
        body = piece.strip()
        start = piece.index(body)
        english += piece[:start] + (ask(body) if body else "") + piece[start + len(body):]
    return english


def to_english(texts, ask=google):
    """The texts in English, sent together to save requests: each gets back as many lines as it had."""
    sources = [prepared(text) for text in texts]
    foreign = [source for source in sources if VIETNAMESE.search(source)]
    lines = ask_long("\n".join(foreign), ask).split("\n")
    counts = [source.count("\n") + 1 for source in foreign]
    if len(foreign) > 1 and len(lines) != sum(counts):  # whose line is whose is unclear
        answers = [ask_long(source, ask) for source in foreign]
    else:
        answers = ["\n".join(lines[sum(counts[:index]):sum(counts[:index + 1]) if index + 1 < len(counts) else None])
                   for index in range(len(counts))]
    result = []
    for text, source in zip(texts, sources):
        english = answers.pop(0) if VIETNAMESE.search(source) else source
        # A changed link or address would send the buyer to the wrong place: then the original is the safe text.
        kept = all(link.rstrip(".") in english for link in LINK.findall(text))
        result.append(english if english.strip() and kept else text)
    return result


class Translations:
    def __init__(self, path, ask=google):
        self.ask = ask
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)  # after this, only the worker uses it
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS english (text TEXT PRIMARY KEY, english TEXT NOT NULL)")
        self.known = dict(self.db.execute("SELECT text, english FROM english"))
        self.waiting = Queue()
        self.asked = set()
        self.worker = None

    def english(self, text):
        """The text in English, or as it is until its translation is ready."""
        if text in self.known:
            return self.known[text]
        if text and text not in self.asked and (VIETNAMESE.search(text) or prepared(text) != text):
            self.asked.add(text)
            self.waiting.put(text)
            if self.worker is None:
                self.worker = threading.Thread(target=self.work, daemon=True)
                self.worker.start()
        return text

    def work(self):
        pause = 60
        while True:
            batch = [self.waiting.get()]
            while sum(map(len, batch)) < PIECE * 3 // 4 and not self.waiting.empty():
                batch.append(self.waiting.get())
            try:
                self.translate(batch)
                pause = 60
            except Exception as error:  # no network, a refusal, an answer in another shape, a busy file
                LOG.warning("Chưa dịch được sang tiếng Anh (%s), thử lại sau %s giây.", error, pause)
                for text in batch:
                    self.waiting.put(text)
                sleep(pause)
                pause = min(pause * 2, 1800)

    def translate(self, batch):
        for text in batch:
            if row := self.db.execute("SELECT english FROM english WHERE text=?", (text,)).fetchone():
                self.known[text] = row[0]  # by another bot
        new = [text for text in batch if text not in self.known]
        done = dict(zip(new, to_english(new, self.ask))) if new else {}
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO english VALUES (?, ?)", done.items())
        self.known.update(done)
