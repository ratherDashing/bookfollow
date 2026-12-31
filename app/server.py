"""bookfollow - tells a KOReader device where the audiobook narration is, live.

Kindle plugin  <-- websocket (:8092) -->  this service  --> Audiobookshelf (position)
                                                        --> BookBridge data (alignment, read-only)

Runs inside the BookBridge image so it can reuse that project's EPUB parser and
alignment interpolation. It never writes to BookBridge's data.
"""
import asyncio
import bisect
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.request
import zlib

sys.path.insert(0, "/app")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import websockets  # noqa: E402
from src.services.alignment_service import AlignmentService  # noqa: E402
from src.utils.ebook_utils import EbookParser  # noqa: E402
try:
    from src.utils.ebook_dom_map import block_break_offsets  # noqa: E402
except Exception:               # a BookBridge without it: sentences by punctuation only
    block_break_offsets = None

logging.getLogger().setLevel(logging.WARNING)
log = logging.getLogger("bookfollow")
log.setLevel(logging.INFO)
if not log.handlers:
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(h)
    log.propagate = False

DB = os.getenv("BB_DB", "/data/database.db")
ABS_URL = os.getenv("ABS_URL", "http://localhost:13378").rstrip("/")
ABS_KEY = os.getenv("ABS_KEY", "")
VERSION = "1.0.5"
PORT = int(os.getenv("PORT", "8092"))
ADMIN_PORT = int(os.getenv("ADMIN_PORT", "8093"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "1.0"))
WINDOW_BACK = 20.0      # seconds of narration before "now" sent to the device
WINDOW_AHEAD = 300.0    # seconds after

parser = EbookParser("/books", epub_cache_dir="/data/epub_cache")
# Where sentences start. Two sources, so it does not hang on a list of special cases:
#   * the book's own structure: every paragraph, heading or other block starts one (Book.__init__)
#   * inside a paragraph: a space followed by something that opens a sentence (a capital or digit,
#     after any opening quotes), when what comes before it closes one: . ! ? … with any closing
#     quotes or brackets after them (spaced or not: .’ ”), or a closing double quote after
#     anything but a comma (“Not the Garden—” He stopped.)
# split_sentences() filters out titles, initials and speech tags.
SENT_RX = re.compile(r'(?:([.!?…]+)((?:[”"’\')\]]|\s(?=[”’]))*)|(?<![,;:\s])([”"]))'
                     r'\s+(?=[“"‘\'(\[]*[A-Z0-9])|\n+')
ABBREV = {"mr", "mrs", "ms", "dr", "st", "prof", "capt", "sgt", "lt", "col", "gen", "cpl", "maj",
          "rev", "hon", "jr", "sr", "vs", "mt", "ft", "no", "vol", "ch", "pp", "etc", "messrs", "mme", "mlle"}
SAID_RX = re.compile(r"(?:[A-Z][\w’'-]*\s+){1,3}(?:said|asked|replied|answered|called|cried|shouted|"
                     r"snapped|growled|muttered|whispered|demanded|hissed|laughed|murmured|added|"
                     r"continued|began|exclaimed|yelled|grunted|sighed|roared|screamed|barked|"
                     r"gasped|rumbled|drawled)\b")
WORD_BEFORE_RX = re.compile(r"([A-Za-z]+)$")


def split_sentences(text):
    """Char offsets where sentences start."""
    starts = [0]
    for m in SENT_RX.finditer(text):
        punct, close = m.group(1), m.group(2)
        if m.group(3):
            if SAID_RX.match(text, m.end()):
                continue        # “Not the Garden—” Rallick said.
        elif punct == ".":
            w = WORD_BEFORE_RX.search(text, max(0, m.start() - 12), m.start())
            w = w.group(1) if w else ""
            # "Mr. Smith", "J. R. R. Tolkien"; "No." on its own is a sentence, "No. 4" is not
            if (len(w) == 1 and w.isupper() and w not in "IA") or \
                    (w.lower() in ABBREV and (w.lower() != "no" or text[m.end():m.end() + 1].isdigit())):
                continue
        elif punct and close and punct[-1] in "!?" and SAID_RX.match(text, m.end()):
            continue            # “Stop!” Paran said.
        if m.end() > starts[-1] and m.end() < len(text):
            starts.append(m.end())
    return starts


def _dec(v):
    if v is None:
        return None
    if isinstance(v, (bytes, memoryview)):
        try:
            return zlib.decompress(bytes(v)).decode("utf-8")
        except zlib.error:
            return bytes(v).decode("utf-8")
    return v


def db():
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)


class Book:
    """Alignment + sentence index for one mapped book."""

    def __init__(self, abs_id):
        c = db()
        row = c.execute(
            "select b.ebook_filename, b.abs_title, a.alignment_map_json, a.segments_json "
            "from books b join book_alignments a on a.abs_id=b.abs_id where b.abs_id=?",
            (abs_id,)).fetchone()
        c.close()
        if not row:
            raise LookupError("no alignment for this book yet")
        self.abs_id = abs_id
        self.filename, self.title = row[0], row[1]
        self.map = sorted(json.loads(_dec(row[2])), key=lambda p: p["ts"])
        self.segments = json.loads(_dec(row[3])) if row[3] else None
        self.map_ts = [p["ts"] for p in self.map]
        self.map_ch = [p["char"] for p in self.map]
        path = parser.resolve_book_path(self.filename)
        self.text, spine = parser.extract_text_and_map(path)
        # sentence starts (char offsets), then the narration time of each
        starts = set(split_sentences(self.text))
        blocks = 0
        if block_break_offsets:
            for entry in spine or []:
                try:
                    a, b = entry["start"], entry["end"]
                    brk = block_break_offsets(entry["content"], self.text[a:b]) if b > a else None
                except Exception:       # a chapter it cannot read: punctuation only for that one
                    brk = None
                for off in [0] + (brk or []):
                    if 0 <= a + off < len(self.text):
                        starts.add(a + off)
                        blocks += 1
        starts = sorted(starts)
        self.s_char = starts
        self.s_ts = [self.time_for_char(ch) for ch in starts]
        # keep times non-decreasing so bisect works
        for i in range(1, len(self.s_ts)):
            if self.s_ts[i] < self.s_ts[i - 1]:
                self.s_ts[i] = self.s_ts[i - 1]
        self.xp = {}
        log.info("loaded %s: %d map points, %d sentences (%d paragraph starts)", self.title, len(self.map), len(starts), blocks)

    def time_for_char(self, ch):
        i = bisect.bisect_right(self.map_ch, ch) - 1
        if i < 0:
            return self.map_ts[0]
        if i >= len(self.map) - 1:
            return self.map_ts[-1]
        c0, c1 = self.map_ch[i], self.map_ch[i + 1]
        t0, t1 = self.map_ts[i], self.map_ts[i + 1]
        return t0 if c1 <= c0 else t0 + (t1 - t0) * (ch - c0) / (c1 - c0)

    def find_text(self, snippet, frac):
        """Char offset of a run of words read off the reader's page, nearest to frac (0-1) of the book."""
        words = snippet.split()
        if not words:
            return None
        n = len(self.text)
        hint = int(max(0.0, min(1.0, frac)) * n)
        for take, span in ((len(words), 0.10), (min(len(words), 6), 0.10), (min(len(words), 4), 0.05),
                           (len(words), 1.0), (min(len(words), 6), 1.0)):
            # words as typed, any whitespace (or none: soft hyphens, tags) between them
            rx = re.compile(r"\s*".join(re.escape(w) for w in words[:take]))
            lo, hi = max(0, hint - int(span * n)), min(n, hint + int(span * n))
            hits = [m.start() for m in rx.finditer(self.text, lo, hi)]
            if hits:
                return min(hits, key=lambda h: abs(h - hint))
        return None

    def sentence_at(self, ch):
        i = max(0, bisect.bisect_right(self.s_char, ch) - 1)
        return i, self.s_ts[i]

    def xpath(self, i):
        if i not in self.xp:
            # word_level points at the sentence inside its paragraph, not the paragraph start
            self.xp[i] = parser.get_perfect_ko_xpath(self.filename, self.s_char[i], word_level=True)
        return self.xp[i]

    def window(self, t):
        lo = max(0, bisect.bisect_right(self.s_ts, t - WINDOW_BACK) - 1)
        hi = min(len(self.s_ts), bisect.bisect_right(self.s_ts, t + WINDOW_AHEAD) + 1)
        pts = []
        prev = None
        for i in range(lo, hi):
            x = self.xpath(i)
            if not x:
                continue
            # A sentence that starts inside an inline element (italics, say) comes back as the
            # start of its paragraph. Going there would shade text already read, so leave that
            # sentence out: the one before it stays shaded until the next good position.
            block, _sep, off = x.rpartition(".")
            off = int(off) if off.isdigit() else 0
            block = block.split("/text()")[0]      # "p[171]/text().158" and "p[171].0": same block
            if prev and prev[0] == block and off < prev[1]:
                continue
            prev = (block, off)
            pts.append([round(self.s_ts[i], 2), x])
        return pts


BOOKS = {}


def get_book(abs_id):
    if abs_id not in BOOKS:
        BOOKS[abs_id] = Book(abs_id)
    return BOOKS[abs_id]


def abs_for_doc(doc_hash):
    c = db()
    row = c.execute("select linked_abs_id from kosync_documents where document_hash=? "
                    "and linked_abs_id is not null", (doc_hash,)).fetchone()
    c.close()
    return row[0] if row else None


CHAPTERS = {}


def hms(t):
    t = int(round(t))
    return "%d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60)


def audio_place(book, t, rate=1.0):
    """Where audio second t is, in words a listener can scrub to: chapter and time into it,
    then the time from the start of the book. Player apps show times divided by the playback
    speed (Absorb does), so with a speed other than 1 the times are given that way."""
    chs = CHAPTERS.get(book.abs_id)
    if chs is None and ABS_KEY:
        try:
            req = urllib.request.Request(f"{ABS_URL}/api/items/{book.abs_id}",
                                         headers={"Authorization": f"Bearer {ABS_KEY}"})
            with urllib.request.urlopen(req, timeout=5) as r:
                chs = (json.loads(r.read()).get("media") or {}).get("chapters") or []
            CHAPTERS[book.abs_id] = chs
        except Exception as e:
            log.warning("chapters: %r", e)
    if not 0.4 <= rate <= 3.6:
        rate = 1.0
    lines = []
    for c in chs or []:
        start, end = float(c.get("start", 0)), float(c.get("end", 0))
        # a sentence the alignment puts in a chapter's last moments opens the next one
        if start - 3.0 <= t < end - 3.0 or (c is chs[-1] and t >= start - 3.0):
            lines.append("%s\n%s into the chapter" % (c.get("title") or "Chapter", hms(max(0.0, t - start) / rate)))
            break
    lines.append("%s from the start of the book" % hms(t / rate))
    if abs(rate - 1.0) > 0.01:
        lines.append("(as the player shows it at %sx)" % ("%.2f" % rate).rstrip("0").rstrip("."))
    return "\n\n".join(lines)


def abs_progress(abs_id):
    req = urllib.request.Request(f"{ABS_URL}/api/me/progress/{abs_id}",
                                 headers={"Authorization": f"Bearer {ABS_KEY}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read())
            return float(d.get("currentTime") or 0), float(d.get("lastUpdate") or 0) / 1000.0
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 0.0, 0.0
        raise


import reports  # noqa: E402  (app/reports.py: sorting the player's requests, testable offline)
from tracker import RATE_MAX, RATE_MIN, Tracker  # noqa: E402  (app/tracker.py: the inference)

STATE_DIR = os.getenv("STATE_DIR", "/state")     # optional writable dir: remembered speeds, tap log
RATES_FILE = os.path.join(STATE_DIR, "rates.json")
RATES = {}   # abs_id -> last speed seen, so the next session starts at the right one
try:
    RATES.update(json.load(open(RATES_FILE)))
except Exception:
    pass


def save_json(path, obj):
    try:
        with open(path + ".tmp", "w") as f:
            json.dump(obj, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass                                     # no state dir mounted: memory only


def remember_rate(abs_id, rate):
    RATES["*"] = rate                            # "*" = last speed used for any book
    if RATES.get(abs_id) == rate:
        return
    if not RATE_MIN <= rate <= RATE_MAX:
        return                                   # not a speed a player offers: do not keep it
    RATES[abs_id] = rate
    save_json(RATES_FILE, RATES)


TAP_FILE = None
if os.getenv("TAP_LOG", "0") == "1":
    try:
        from logging.handlers import RotatingFileHandler
        TAP_FILE = logging.getLogger("bookfollow.tap")
        TAP_FILE.propagate = False
        _h = RotatingFileHandler(os.path.join(STATE_DIR, "tap.log"), maxBytes=2_000_000, backupCount=2)
        _h.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(message)s", "%Y-%m-%d %H:%M:%S"))
        TAP_FILE.addHandler(_h)
        TAP_FILE.setLevel(logging.INFO)
    except OSError:
        TAP_FILE = None


# The stored progress is not always the player's: a sync tool (BookBridge) writes there too.
# So keep what the player itself last said, and what the sync tool last wrote, across restarts.
HEARD_FILE = os.path.join(STATE_DIR, "heard.json")
LAST_HEARD = {}   # abs_id -> (time, position) of the player's own last report
SYNC_WROTE = {}   # abs_id -> (time, position) of the sync tool's last write
try:
    _d = json.load(open(HEARD_FILE))
    if "heard" not in _d:
        _d = {"heard": _d}                       # file from before 1.0
    LAST_HEARD.update({k: tuple(v) for k, v in _d.get("heard", {}).items()})
    SYNC_WROTE.update({k: tuple(v) for k, v in _d.get("sync", {}).items()})
except Exception:
    pass


def remember_heard():
    save_json(HEARD_FILE, {"heard": LAST_HEARD, "sync": SYNC_WROTE})


def new_tracker(abs_id):
    return Tracker(rate=RATES.get(abs_id, RATES.get("*", 1.0)), rate_known=abs_id in RATES,
                   log=lambda msg: log.info("%s", msg))


CLIENTS = set()
ABS_POLL = os.getenv("ABS_POLL", "1") == "1"
ABS_SOCKET = os.getenv("ABS_SOCKET", "1") == "1"
SOCKET = {"up": False}     # Audiobookshelf's live socket is connected and signed in
SIM = {}   # abs_id -> {"t":..., "rate":..., "at":...}  (admin test mode)


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.book = None
        self.tracker = Tracker()
        self.was_playing = None
        self.sent_until = -1.0
        self.sent_from = 0.0
        self.status = {}
        self.name = "?"
        self.tap_at = 0.0       # last time the proxy tap gave us a report for this book
        self.polled = None      # "last updated" of the stored progress when last looked at
        self.dirty = False

    async def send(self, obj):
        await self.ws.send(json.dumps(obj, separators=(",", ":")))

    async def push(self, now, force=False):
        tr = self.tracker
        if tr.t is None:
            return
        playing = tr.playing(now)
        est = tr.position(now)
        msg = {"type": "pos", "t": round(tr.t, 2), "age": round(now - tr.at, 2) if playing else 0,
               "rate": tr.rate, "playing": playing}
        if force or est + 90 > self.sent_until or est < self.sent_from:
            loop = asyncio.get_running_loop()
            pts = await loop.run_in_executor(None, self.book.window, est)
            msg["points"] = pts
            if pts:
                self.sent_from, self.sent_until = pts[0][0], pts[-1][0]
        await self.send(msg)
        self.was_playing = playing

    async def seek(self, m):
        """Long-press on the reader: say where that sentence is in the audiobook.

        It only tells. Moving the audio from here was tried and dropped: the phone app does
        not reliably take a position from outside."""
        loop = asyncio.get_running_loop()
        if not self.book:
            return await self.send({"type": "seek", "ok": False, "msg": "This book is not being followed."})
        ch = await loop.run_in_executor(None, self.book.find_text, str(m.get("text") or "")[:400],
                                        float(m.get("frac") or 0))
        if ch is None:
            return await self.send({"type": "seek", "ok": False, "msg": "Could not find that spot in the audiobook."})
        i, t = self.book.sentence_at(ch)
        rate = self.tracker.rate if self.tracker.rate_known else 1.0
        where = await loop.run_in_executor(None, audio_place, self.book, t, rate)
        log.info("%s asked for the audiobook time of sentence %d: %.1f", self.name, i, t)
        await self.send({"type": "seek", "ok": True, "t": round(t, 1), "timeout": 30,
                         "msg": "This sentence is at\n\n" + where})

    async def look(self, now):
        """One look at the stored progress. Returns (position, time) for the tracker's own
        inference, or (None, None) when there is nothing for it."""
        item, tr = self.book.abs_id, self.tracker
        if SOCKET["up"] and not tr.moving:
            # The socket brings the player's next report. A stored value that changes while
            # nothing plays is a sync tool writing, not the player.
            return None, None
        cur, upd = await asyncio.get_running_loop().run_in_executor(None, abs_progress, item)
        sync = SYNC_WROTE.get(item)
        if sync and abs(cur - sync[1]) < 0.01:
            return None, None
        if SOCKET["up"]:
            # Playing, as far as we know: the stored value is the player's latest report. The
            # socket does not announce pauses, so this look is how a pause is noticed.
            if upd != self.polled:
                self.polled = upd
                player_report(item, cur, now, when=upd, road="poll")
            return None, None
        if not tr.moving and tr.paused_pos is not None and 0 <= tr.paused_pos - cur < 5.0:
            return None, None    # the app's rounded-down copy of a pause we know exactly
        return cur, upd

    async def poll_loop(self):
        self.sent_from = 0.0
        last_poll = 0.0
        while True:
            try:
                if self.book:
                    now = time.time()
                    cur = None
                    sim = SIM.get(self.book.abs_id)
                    if sim:
                        # imitate a player that reports every few seconds
                        step = sim.get("every", 20)
                        upd = sim["at"] + int((now - sim["at"]) / step) * step
                        cur = sim["t"] + (upd - sim["at"]) * sim["rate"]
                        if sim.get("paused"):
                            cur, upd = sim["t"], sim["at"]
                    elif ABS_POLL and now - self.tap_at > 90 and now - last_poll >= POLL_SECONDS:
                        last_poll = now
                        cur, upd = await self.look(now)
                    changed = self.tracker.feed(cur, upd) if cur is not None else False
                    if self.dirty:
                        changed, self.dirty = True, False
                    if self.tracker.expire(now):
                        changed = True
                    if self.tracker.rate_known:
                        remember_rate(self.book.abs_id, self.tracker.rate)
                    playing = self.tracker.playing(now)
                    if changed or playing != self.was_playing:
                        await self.push(now, force=changed and not playing)
                    elif playing:
                        est = self.tracker.position(now)
                        if est + 90 > self.sent_until:
                            await self.push(now)
            except websockets.ConnectionClosed:
                return
            except Exception as e:  # keep the loop alive; report once per failure
                log.warning("poll error for %s: %r", self.name, e)
                await asyncio.sleep(5)
            await asyncio.sleep(0.2)


async def start_position(abs_id):
    """Where the audio is when following starts: the stored progress, unless that is a sync
    tool's later write, in which case what the player itself last said."""
    cur, upd = await asyncio.get_running_loop().run_in_executor(None, abs_progress, abs_id)
    heard, sync = LAST_HEARD.get(abs_id), SYNC_WROTE.get(abs_id)
    if heard and sync and sync[0] > heard[0] and abs(sync[1] - cur) < 0.01:
        log.info("starting from the player's last report %.1f, not the synced %.1f", heard[1], cur)
        return heard[1], heard[0]
    return cur, upd


async def handle(ws):
    cl = Client(ws)
    CLIENTS.add(cl)
    poller = asyncio.create_task(cl.poll_loop())
    try:
        async for raw in ws:
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            kind = m.get("type")
            if kind == "seek":        # long-press on the reader: where is this sentence in the audio
                try:
                    await cl.seek(m)
                except (TypeError, ValueError) as e:
                    log.warning("seek: bad request: %r", e)
            elif kind == "hello":
                cl.name = str(m.get("device", "?"))[:60]
                doc = m.get("doc")
                cl.book, cl.tracker, cl.sent_until = None, Tracker(), -1.0
                if not doc:
                    continue          # connected, not following anything
                abs_id = abs_for_doc(str(doc))
                if not abs_id:
                    await cl.send({"type": "book", "ok": False,
                                   "error": "This book is not linked to an audiobook."})
                    continue
                try:
                    book = await asyncio.get_running_loop().run_in_executor(None, get_book, abs_id)
                except Exception as e:
                    log.warning("load failed %s: %r", abs_id, e)
                    await cl.send({"type": "book", "ok": False, "error": str(e)})
                    continue
                cl.tracker = new_tracker(abs_id)
                if ABS_POLL:
                    try:
                        cl.tracker.seed(*await start_position(abs_id))
                    except Exception as e:
                        log.warning("could not read the starting position: %r", e)
                cl.book = book
                cl.dirty = True
                log.info("%s following %s", cl.name, book.title)
                await cl.send({"type": "book", "ok": True, "title": book.title, "server": VERSION})
            elif kind == "status":    # sent by a reader with the maintenance link
                if len(raw) < 2000:
                    cl.status = m
                    cl.status["seen"] = time.time()
    except websockets.ConnectionClosed:
        pass
    finally:
        poller.cancel()
        CLIENTS.discard(cl)


async def admin(reader, writer):
    """Local-only control line: one JSON command in, one JSON reply out."""
    try:
        line = await asyncio.wait_for(reader.readline(), 10)
        cmd = json.loads(line or b"{}")
        op = cmd.get("op")
        out = {"ok": True}
        if op == "status":
            now = time.time()
            out["version"], out["socket"] = VERSION, SOCKET["up"]
            out["clients"] = [{"device": c.name, "book": c.book.title if c.book else None,
                               "t": c.tracker.t, "rate": c.tracker.rate,
                               "playing": c.tracker.playing(now),
                               "every": c.tracker.report_every, "status": c.status} for c in CLIENTS]
        elif op == "sim":      # {"op":"sim","abs_id":..,"t":..,"rate":1.0} / {"op":"sim","abs_id":..,"off":true}
            if cmd.get("off"):
                SIM.pop(cmd["abs_id"], None)
            else:
                SIM[cmd["abs_id"]] = {"t": float(cmd["t"]), "rate": float(cmd.get("rate", 1.0)),
                                      "at": time.time(), "every": float(cmd.get("every", 20)),
                                      "paused": bool(cmd.get("paused"))}
        elif op == "send":     # a message to every connected reader (maintenance link)
            for c in list(CLIENTS):
                await c.send(cmd["msg"])
            out["sent"] = len(CLIENTS)
        else:
            out = {"ok": False, "error": "unknown op"}
        writer.write((json.dumps(out) + "\n").encode())
        await writer.drain()
    except Exception as e:
        writer.write((json.dumps({"ok": False, "error": repr(e)}) + "\n").encode())
    finally:
        writer.close()


# ---------------------------------------------------------------- the player's own reports

REPORTS = {}      # item -> reports.Reports
REWIND = (float(os.getenv("REWIND_MIN", "1")),     # the player's auto-rewind on resume, in
          float(os.getenv("REWIND_MAX", "30")))    # listening seconds (Absorb's defaults); 0 0 = off


def deliver(item, kind, cur, now, when, from_tap=False):
    every = REPORTS[item].every
    for c in list(CLIENTS):
        if c.book and c.book.abs_id == item:
            if from_tap:
                c.tap_at = now
            if reports.apply(c.tracker, kind, cur, now, when, every, REWIND):
                c.dirty = True


def player_report(item, cur, now, when=None, from_tap=False, road=None):
    """A position the player sent, by whichever road it reached us (tap, live socket, a look
    at the stored progress). The same report often comes by two of them."""
    kind = REPORTS.setdefault(item, reports.Reports()).report(cur, now, "tap" if from_tap else road)
    if kind is None:
        return
    LAST_HEARD[item] = (now, cur)
    remember_heard()
    # the phone's own clock for a timed position, if it agrees with ours to within a few seconds
    at = when if (kind == "timed" and when and -0.2 <= now - when <= 3.0) else now
    deliver(item, kind, cur, now, at, from_tap)


TAP_TOKEN = os.getenv("TAP_TOKEN", "")
TAP_PORT = int(os.getenv("TAP_PORT", "8094"))
ITEM_RX = re.compile(r"/api/me/progress/([0-9a-f-]{36})")


def tap_report(method, uri, data, now, hdr=None):
    """A request the player made to Audiobookshelf, copied to us by the reverse proxy."""
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get("sessions"), list) and data["sessions"]:
        return                                   # local-all: old sessions uploaded on app start
    m = ITEM_RX.search(uri)
    item = m.group(1) if m else data.get("libraryItemId")
    if not item:
        return
    rp = REPORTS.setdefault(item, reports.Reports())
    rp.came_from((hdr or {}).get("x-tap-client"))
    if method == "GET" and m:
        deliver(item, rp.looked(now), None, now, now, from_tap=True)
    elif method in ("POST", "PATCH") and "currentTime" in data:
        when = float(data["updatedAt"]) / 1000.0 if data.get("updatedAt") else None
        player_report(item, float(data["currentTime"]), now, when, from_tap=True)


async def tap(reader, writer):
    """Receives copies of the player's own requests to Audiobookshelf, mirrored by the reverse proxy."""
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        now = time.time()
        lines = head.decode("latin-1").split("\r\n")
        hdr = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        n = int(hdr.get("content-length") or 0)
        body = await asyncio.wait_for(reader.readexactly(n), 5) if 0 < n < 2_000_000 else b""
        writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        if hdr.get("x-tap-token") != TAP_TOKEN:
            return
        method, uri = hdr.get("x-original-method", "?"), hdr.get("x-original-uri", "?")
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            data = {}
        if TAP_FILE:
            TAP_FILE.info("%s %s %s", method, uri, body[:3000].decode("utf-8", "replace"))
        try:
            tap_report(method, uri, data, now, hdr)
        except Exception as e:
            log.warning("tap: %r", e)
    except Exception:
        pass
    finally:
        writer.close()


def socket_event(d, now):
    """A progress update announced on Audiobookshelf's live socket (runs on the main loop)."""
    try:
        dev = str(d.get("deviceDescription") or "")
        mp = d.get("data") or {}
        item, cur = str(mp["libraryItemId"]), float(mp["currentTime"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return
    if TAP_FILE:
        TAP_FILE.info("SOCKET %s %s", dev, json.dumps({"libraryItemId": item, "currentTime": cur}))
    if "bookbridge" in dev.lower():
        SYNC_WROTE[item] = (now, cur)            # a sync tool writing a position, not a player
        remember_heard()
        return
    player_report(item, cur, now, road="socket")


def abs_socket_thread(loop):
    """Listen on Audiobookshelf's own live socket for the player's progress reports.

    The server announces a player's timed reports to that user's other connections
    (user_item_progress_updated), so this hears them as they land, for this account only, with
    no reverse-proxy set-up. It does not announce pauses (the stored progress is looked at for
    those while something plays), and nothing at all is sent when play is pressed.
    """
    import socketio
    sio = socketio.Client(reconnection=True, reconnection_delay=2, reconnection_delay_max=30)

    @sio.event
    def connect():
        sio.emit("auth", ABS_KEY)

    @sio.event
    def disconnect():
        SOCKET["up"] = False

    @sio.on("init")
    def init(d):
        SOCKET["up"] = True
        log.info("listening to Audiobookshelf as %s", (d or {}).get("username", "?"))

    @sio.on("auth_failed")
    def auth_failed(*a):
        log.warning("Audiobookshelf refused the API key on its live socket; falling back to polling")

    @sio.on("user_item_progress_updated")
    def progress(d):
        loop.call_soon_threadsafe(socket_event, d, time.time())

    while True:
        try:
            sio.connect(ABS_URL, transports=["websocket"])
            sio.wait()
        except Exception as e:
            log.warning("Audiobookshelf live socket: %r", e)
        SOCKET["up"] = False
        time.sleep(15)


async def main():
    if ABS_KEY and ABS_POLL and ABS_SOCKET:
        import threading
        threading.Thread(target=abs_socket_thread, args=(asyncio.get_running_loop(),), daemon=True).start()
    if TAP_TOKEN:
        main.tap_srv = await asyncio.start_server(tap, "0.0.0.0", TAP_PORT)
        log.info("tap listening on :%d", TAP_PORT)
    async with websockets.serve(handle, "0.0.0.0", PORT, ping_interval=20, ping_timeout=40):
        srv = await asyncio.start_server(admin, "0.0.0.0", ADMIN_PORT)
        log.info("bookfollow %s listening on :%d (admin :%d)", VERSION, PORT, ADMIN_PORT)
        async with srv:
            await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
