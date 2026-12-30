"""bookfollow - tells a KOReader device where the audiobook narration is, live.

Kindle plugin  <-- websocket (:8092) -->  this service  --> Audiobookshelf (position)
                                                        --> BookBridge data (alignment, read-only)

Runs inside the BookBridge image so it can reuse that project's EPUB parser and
alignment interpolation. It never writes to BookBridge's data.
"""
import asyncio
import bisect
import ipaddress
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
PORT = int(os.getenv("PORT", "8092"))
ADMIN_PORT = int(os.getenv("ADMIN_PORT", "8093"))
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "1.0"))
WINDOW_BACK = 20.0      # seconds of narration before "now" sent to the device
WINDOW_AHEAD = 300.0    # seconds after
STALE_FLOOR = 25.0      # no position report for this long => treat as paused

parser = EbookParser("/books", epub_cache_dir="/data/epub_cache")
SENT_RX = re.compile(r'(?<=[.!?…”"’\'])\s+(?=[“"‘\'A-Z0-9])|\n+')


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
        self.text, _ = parser.extract_text_and_map(path)
        # sentence starts (char offsets), then the narration time of each
        starts = [0]
        for m in SENT_RX.finditer(self.text):
            if m.end() - starts[-1] >= 25:
                starts.append(m.end())
        self.s_char = starts
        self.s_ts = [self.time_for_char(ch) for ch in starts]
        # keep times non-decreasing so bisect works
        for i in range(1, len(self.s_ts)):
            if self.s_ts[i] < self.s_ts[i - 1]:
                self.s_ts[i] = self.s_ts[i - 1]
        self.xp = {}
        log.info("loaded %s: %d map points, %d sentences", self.title, len(self.map), len(starts))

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


def abs_set_progress(abs_id, t, title=""):
    """Move the listening position in Audiobookshelf, as a listening session of zero length.

    It has to go in through the session route: only that makes the server broadcast
    user_item_progress_updated, the event a paused player app (Absorb) moves itself on. A plain
    PATCH of the progress is stored but not announced that way.
    """
    import uuid
    hdr = {"Authorization": f"Bearer {ABS_KEY}", "Content-Type": "application/json"}
    req = urllib.request.Request(f"{ABS_URL}/api/me/progress/{abs_id}", headers=hdr)
    with urllib.request.urlopen(req, timeout=5) as r:
        dur = float(json.loads(r.read()).get("duration") or 0)
    now = int(time.time() * 1000)
    day = time.strftime("%Y-%m-%d")
    body = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"bookfollow:{abs_id}:{day}")),   # one per book per day
        "libraryItemId": abs_id, "episodeId": None, "mediaType": "book",
        "displayTitle": title, "displayAuthor": "", "duration": dur,
        "startTime": round(t, 2), "currentTime": round(t, 2), "timeListening": 0,
        "startedAt": now, "updatedAt": now, "date": day, "dayOfWeek": time.strftime("%A"),
        "mediaPlayer": "bookfollow", "playMethod": 3,
        "deviceInfo": {"clientName": "bookfollow", "clientVersion": "0.3", "deviceId": "bookfollow",
                       "deviceName": "e-reader"},
    }
    req = urllib.request.Request(f"{ABS_URL}/api/session/local", data=json.dumps(body).encode(),
                                 headers=hdr, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        r.read()


SEEK_WRITE = os.environ.get("SEEK_WRITE", "0") == "1"   # 1: long-press moves the audiobook itself
CHAPTERS = {}


def hms(t):
    t = int(round(t))
    return "%d:%02d:%02d" % (t // 3600, t % 3600 // 60, t % 60)


def audio_place(book, t):
    """Where audio second t is, in words a listener can scrub to: chapter and time into it,
    then the time from the start of the book."""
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
    lines = []
    for c in chs or []:
        if float(c.get("start", 0)) <= t < float(c.get("end", 0)):
            lines.append("%s\n%s into the chapter" % (c.get("title") or "Chapter", hms(t - float(c["start"]))))
            break
    lines.append("%s from the start of the book" % hms(t))
    return "\n\n".join(lines)


PENDING_JUMP = {}     # item -> (position, title, expires): repeated when the player app wakes up


async def repeat_jump(item):
    """The player app only hears a jump while its link to the server is up. When it shows signs
    of life after a jump, say it again a couple of times so it lands on the fresh connection."""
    loop = asyncio.get_running_loop()
    for delay in (1.5, 3.0):
        await asyncio.sleep(delay)
        pend = PENDING_JUMP.get(item)
        if not pend or time.time() > pend[2]:
            return
        try:
            await loop.run_in_executor(None, abs_set_progress, item, pend[0], pend[1])
            log.info("jump to %.1f repeated for the player app", pend[0])
        except Exception as e:
            log.warning("repeating the jump failed: %r", e)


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


from tracker import Tracker  # noqa: E402  (app/tracker.py: the inference, testable offline)

STATE_DIR = os.getenv("STATE_DIR", "/state")     # optional writable dir: remembered speeds, tap log
RATES_FILE = os.path.join(STATE_DIR, "rates.json")
RATES = {}   # abs_id -> last speed seen, so the next session starts at the right one
try:
    RATES.update(json.load(open(RATES_FILE)))
except Exception:
    pass


def remember_rate(abs_id, rate):
    RATES["*"] = rate                            # "*" = last speed used for any book
    if RATES.get(abs_id) == rate:
        return
    if not 0.4 <= rate <= 3.5:
        return                                   # not a speed a player offers: do not keep it
    RATES[abs_id] = rate
    try:
        with open(RATES_FILE + ".tmp", "w") as f:
            json.dump(RATES, f)
        os.replace(RATES_FILE + ".tmp", RATES_FILE)
    except OSError:
        pass                                     # no state dir mounted: memory only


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


HEARD_FILE = os.path.join(STATE_DIR, "heard.json")
LAST_HEARD = {}   # abs_id -> (time, position) of the player's own last report; survives restarts
try:
    LAST_HEARD.update({k: tuple(v) for k, v in json.load(open(HEARD_FILE)).items()})
except Exception:
    pass


def remember_heard():
    try:
        with open(HEARD_FILE + ".tmp", "w") as f:
            json.dump(LAST_HEARD, f)
        os.replace(HEARD_FILE + ".tmp", HEARD_FILE)
    except OSError:
        pass


def new_tracker(abs_id):
    tr = Tracker(rate=RATES.get(abs_id, RATES.get("*", 1.0)), rate_known=abs_id in RATES,
                 log=lambda msg: log.info("%s", msg))
    return tr


CLIENTS = set()
MARKS = []
PROBED = {}
ABS_POLL = os.getenv("ABS_POLL", "1") == "1"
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
        loop = asyncio.get_running_loop()
        now = time.time()
        if not self.book:
            return await self.send({"type": "seek", "ok": False, "msg": "This book is not being followed."})
        if SEEK_WRITE and self.tracker.playing(now):
            return await self.send({"type": "seek", "ok": False,
                                    "msg": "Pause the audiobook first, then long-press again."})
        ch = await loop.run_in_executor(None, self.book.find_text, str(m.get("text") or "")[:400],
                                        float(m.get("frac") or 0))
        if ch is None:
            return await self.send({"type": "seek", "ok": False, "msg": "Could not find that spot in the audiobook."})
        i, t = self.book.sentence_at(ch)
        if not SEEK_WRITE:
            # The phone app does not reliably take a position from outside, so say where the
            # sentence is and let the listener scrub to it.
            where = await loop.run_in_executor(None, audio_place, self.book, t)
            log.info("%s asked for the audiobook time of sentence %d: %.1f", self.name, i, t)
            return await self.send({"type": "seek", "ok": True, "t": round(t, 1), "timeout": 30,
                                    "msg": "This sentence is at\n\n" + where})
        try:
            if ABS_KEY and ABS_POLL:
                await loop.run_in_executor(None, abs_set_progress, self.book.abs_id, t, self.book.title)
                PENDING_JUMP[self.book.abs_id] = (t, self.book.title, now + 600)
            else:
                log.info("seek (dry run, no Audiobookshelf write)")
        except Exception as e:
            log.warning("seek: could not set the position: %r", e)
            return await self.send({"type": "seek", "ok": False, "msg": "Audiobookshelf did not accept the new position."})
        log.info("%s moved the audiobook to %.1f (sentence %d)", self.name, t, i)
        self.tracker.jump(t, now)
        await self.send({"type": "seek", "ok": True, "t": round(t, 1),
                         "msg": "Audiobook moved here. Open the player on the phone; "
                                "it should show the new spot before you press play."})
        await self.push(now, force=True)

    async def poll_loop(self):
        loop = asyncio.get_running_loop()
        self.sent_from = 0.0
        last_poll = 0.0
        while True:
            try:
                if self.book:
                    now = time.time()
                    sim = SIM.get(self.book.abs_id)
                    if sim:
                        cur = sim["t"] + (now - sim["at"]) * sim["rate"]
                        # imitate a player that reports every few seconds
                        step = sim.get("every", 20)
                        rep = sim["at"] + int((now - sim["at"]) / step) * step
                        cur, upd = sim["t"] + (rep - sim["at"]) * sim["rate"], rep
                        if sim.get("paused"):
                            cur, upd = sim["t"], sim["at"]
                    elif ABS_POLL and now - self.tap_at > 90 and now - last_poll >= POLL_SECONDS:
                        last_poll = now
                        cur, upd = await loop.run_in_executor(None, abs_progress, self.book.abs_id)
                    else:
                        cur = None
                    tr = self.tracker
                    if cur is not None and not tr.moving and tr.paused_pos is not None \
                            and 0 <= tr.paused_pos - cur < 5.0:
                        cur = None       # the app's rounded-down copy of a pause we know exactly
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
                continue
            if kind == "hello":
                cl.name = m.get("device", "?")
                doc = m.get("doc")
                cl.book, cl.tracker, cl.sent_until = None, Tracker(), -1.0
                if not doc:
                    await cl.send({"type": "idle"})
                    continue
                abs_id = abs_for_doc(doc)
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
                        cur, upd = await asyncio.get_running_loop().run_in_executor(None, abs_progress, abs_id)
                        heard = LAST_HEARD.get(abs_id)
                        if heard and abs(heard[1] - cur) > 0.5:
                            # the stored progress may have been written since by a sync tool
                            # (BookBridge); what the player itself last said is the audio's place
                            log.info("starting from the player's last report %.1f, not the stored %.1f",
                                     heard[1], cur)
                            cur, upd = heard[1], heard[0]
                        cl.tracker.seed(cur, upd)
                    except Exception as e:
                        log.warning("could not read the starting position: %r", e)
                cl.book = book
                cl.dirty = True
                log.info("%s following %s", cl.name, book.title)
                await cl.send({"type": "book", "ok": True, "title": book.title})
            elif kind == "mark":      # the reader just moved its highlight / turned a page
                if len(raw) < 2000:
                    m["at"] = time.time()
                    MARKS.append(m)
                    del MARKS[:-5000]
            elif kind == "probed":    # answer to an admin probe (testing)
                if len(raw) < 400000:
                    PROBED[str(m.get("id"))] = m.get("texts")
                    while len(PROBED) > 20:
                        PROBED.pop(next(iter(PROBED)))
            elif kind == "status":
                cl.status = m
                cl.status["seen"] = time.time()
            elif kind == "bye":
                cl.book = None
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
            out["clients"] = [{"device": c.name, "book": c.book.title if c.book else None,
                               "t": c.tracker.t, "rate": c.tracker.rate,
                               "playing": c.tracker.playing(now), "gaps": [round(g, 1) for g in c.tracker.gaps],
                               "status": c.status} for c in CLIENTS]
        elif op == "sim":      # {"op":"sim","abs_id":..,"t":..,"rate":1.0} / {"op":"sim","abs_id":..,"off":true}
            if cmd.get("off"):
                SIM.pop(cmd["abs_id"], None)
            else:
                SIM[cmd["abs_id"]] = {"t": float(cmd["t"]), "rate": float(cmd.get("rate", 1.0)),
                                      "at": time.time(), "every": float(cmd.get("every", 20)),
                                      "paused": bool(cmd.get("paused"))}
        elif op == "probed":   # {"op":"probed","id":..}: texts a reader found for an earlier probe
            out = {"ok": True, "texts": PROBED.get(str(cmd.get("id")))}
        elif op == "marks":
            out["marks"] = list(MARKS)
            if cmd.get("clear"):
                MARKS.clear()
        elif op == "send":     # raw message to every connected device (restart, etc.)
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


TAP_TOKEN = os.getenv("TAP_TOKEN", "")
if not TAP_TOKEN:
    log.warning("TAP_TOKEN is empty: the tap on :8094 accepts requests from anyone who can reach it")
TAP_PORT = int(os.getenv("TAP_PORT", "8094"))
TAP_HOOKS = []   # callables(method, uri, body_dict, received_at)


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
        if TAP_TOKEN and hdr.get("x-tap-token") != TAP_TOKEN:
            return
        method, uri = hdr.get("x-original-method", "?"), hdr.get("x-original-uri", "?")
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            data = {}
        if TAP_FILE:
            TAP_FILE.info("%s %s %s", method, uri, body[:3000].decode("utf-8", "replace"))
        for hook in TAP_HOOKS:
            try:
                hook(method, uri, data, now, hdr)
            except Exception as e:
                log.warning("tap hook error: %r", e)
    except Exception:
        pass
    finally:
        writer.close()


ITEM_RX = re.compile(r"/api/me/progress/([0-9a-f-]{36})")


TAP_SEEN = {}     # item -> times of the player's recent requests
REWIND_MIN = float(os.getenv("REWIND_MIN", "1"))     # the player's auto-rewind on resume, in
REWIND_MAX = float(os.getenv("REWIND_MAX", "30"))    # listening seconds (Absorb's defaults); 0 = off


def tap_report(method, uri, data, now, hdr=None):
    """A player request seen by the proxy: feed it to whoever follows that book.

    What Absorb does (from its source and from captures of v1.16):
      * play/resume: GET progress/<item>, then sound about 0.2 s later, from the paused position
        stepped back by its auto-rewind. No other request.
      * while playing: a report when the book position crosses a multiple of 5 s and at least
        20 s have passed since the last one (POST session/local + PATCH progress, either order).
      * pause: the same pair at once, wherever it is.
      * skips and speed changes send nothing; they show up in the next periodic report.
    So a report sooner than 20 s after the last, or not on a multiple of 5 s, is the pause.
    """
    if not isinstance(data, dict):
        data = {}
    if isinstance(data.get("sessions"), list) and data["sessions"]:
        return                                   # local-all: old sessions uploaded on app start
    m = ITEM_RX.search(uri)
    item = m.group(1) if m else data.get("libraryItemId")
    if not item:
        if method == "GET" and uri.split("?")[0].rstrip("/") == "/api/me/progress":
            # the app refreshing its lists: it has just come to the foreground
            for it, pend in list(PENDING_JUMP.items()):
                if now < pend[2] and now - TAP_SEEN.setdefault(it, {}).get("woke", 0) > 10:
                    TAP_SEEN[it]["woke"] = now
                    asyncio.get_running_loop().create_task(repeat_jump(it))
        return
    if not any(c.book and c.book.abs_id == item for c in CLIENTS):
        return                                   # nobody is following that book
    seen = TAP_SEEN.setdefault(item, {})
    # Absorb reports every 20 s on Wi-Fi but only every 60 s on mobile data
    every = 20.0
    try:
        ip = ipaddress.ip_address((hdr or {}).get("x-tap-client", ""))
        if not (ip.is_private or ip.is_loopback):
            every = 60.0
    except ValueError:
        pass
    if seen.get("every") != every and seen.get("every") is not None:
        seen.pop("report", None)
    seen["every"] = every
    if method != "GET" or m:
        PENDING_JUMP.pop(item, None)             # the player has spoken: the jump has had its chance
    if method == "GET" and m:
        kind, cur = "play", None
        seen["play"] = now
    elif method in ("POST", "PATCH") and "currentTime" in data:
        cur = float(data["currentTime"])
        last = seen.get("report")                # (time, position, kind) of the last report
        if last and now - last[0] < 2.0 and abs(cur - last[1]) < 0.5:
            if not (last[2] == "pause" and seen.get("play", 0) > last[0]):
                return                           # the other half of the same report
            # pause, a look at the progress, then the same position again: the app going to the
            # background, not play being pressed
        if last and last[2] == "sync" and now - last[0] < 2.0 and last[1] - 5.0 <= cur <= last[1]:
            return                               # the rounded-down twin: keep the exact position
        on_tick = abs(cur / 5.0 - round(cur / 5.0)) < 0.004
        # too soon after the last *timed* report to be the timer again; a pause in between does
        # not count, the timer fires at the next 5 s mark once play resumes
        early = last is not None and last[2] == "timed" and now - last[0] < every - 1.0
        kind = "timed" if (on_tick and not early) else "pause"
        burst = now - seen.get("play", 0) < 1.5
        if burst:
            # Straight after the app looked at the progress: its pause as sent in some cases
            # (check, exact position, session, then the position rounded down to 5 s). Seen twice
            # with the next play starting from the exact position, so: paused, exactly here.
            kind = "pause"
        seen["report"] = (now, cur, "sync" if burst else kind)
        LAST_HEARD[item] = (now, cur)
        remember_heard()
    else:
        return
    when = now
    if kind == "timed" and data.get("updatedAt"):
        # the phone's own clock for that position, if it agrees with ours to within a few seconds
        phone = float(data["updatedAt"]) / 1000.0
        if -0.2 <= now - phone <= 3.0:
            when = phone
    for c in list(CLIENTS):
        if not (c.book and c.book.abs_id == item):
            continue
        c.tap_at = now
        tr = c.tracker
        tr.rewind_min, tr.rewind_max = REWIND_MIN, REWIND_MAX
        if tr.report_every != every:
            tr.report_every, tr.gaps = every, []
        if kind == "play":
            changed = tr.play(now)
        elif kind == "pause":
            changed = tr.pause(cur, now)
        else:
            tr.whole = False                     # these positions are exact, not cut to the second
            if not tr.rate_known and not tr.explicit:
                try:   # first time on this book: the session says how far it got in how long
                    wall = (float(data["updatedAt"]) - float(data["startedAt"])) / 1000.0
                    tr.session_rate(cur - float(data["startTime"]), wall)
                except (KeyError, TypeError, ValueError):
                    pass
            changed = tr.feed(cur, when, timed=True)
        if changed:
            c.dirty = True


TAP_HOOKS.append(tap_report)


ABS_SOCKET = os.getenv("ABS_SOCKET", "1") == "1"


def abs_socket_thread(loop):
    """Listen on Audiobookshelf's own live socket for the player's progress reports.

    The server announces every report a player makes to that user's other connections
    (user_item_progress_updated), so this sees each report the moment it lands, for this
    account only, with no reverse-proxy set-up. What it cannot see is the request a player
    makes when play is pressed; the optional tap adds that.
    """
    import socketio
    sio = socketio.Client(reconnection=True, reconnection_delay=2, reconnection_delay_max=30)

    @sio.event
    def connect():
        sio.emit("auth", ABS_KEY)

    @sio.on("init")
    def init(d):
        log.info("listening to Audiobookshelf as %s", (d or {}).get("username", "?"))

    @sio.on("auth_failed")
    def auth_failed(*a):
        log.warning("Audiobookshelf refused the API key on its live socket; falling back to polling")

    @sio.on("user_item_progress_updated")
    def progress(d):
        try:
            dev = str(d.get("deviceDescription") or "").lower()
            if "bookfollow" in dev or "bookbridge" in dev:
                return                           # a sync tool writing a position, not a player
            mp = d.get("data") or {}
            body = {"libraryItemId": mp["libraryItemId"], "currentTime": float(mp["currentTime"])}
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        now = time.time()
        if TAP_FILE:
            TAP_FILE.info("SOCKET %s %s", d.get("deviceDescription"), json.dumps(body))
        loop.call_soon_threadsafe(tap_report, "POST", "/socket", body, now)

    while True:
        try:
            sio.connect(ABS_URL, transports=["websocket"])
            sio.wait()
        except Exception as e:
            log.warning("Audiobookshelf live socket: %r", e)
        time.sleep(15)


async def main():
    if ABS_KEY and ABS_POLL and ABS_SOCKET:
        import threading
        threading.Thread(target=abs_socket_thread, args=(asyncio.get_running_loop(),), daemon=True).start()
    tap_srv = await asyncio.start_server(tap, "0.0.0.0", TAP_PORT)
    async with websockets.serve(handle, "0.0.0.0", PORT, ping_interval=20, ping_timeout=40):
        srv = await asyncio.start_server(admin, "0.0.0.0", ADMIN_PORT)
        log.info("bookfollow listening on :%d (admin :%d)", PORT, ADMIN_PORT)
        async with srv:
            await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
