#!/usr/bin/env python3
"""End-to-end sync test for bookfollow.

A simulated audiobook player with a known true position sends the same requests a phone app
sends to Audiobookshelf, straight to the test service's tap port. A real KOReader (Linux build)
follows it. The plugin reports every highlight move; this script scores them against the truth.

  tests/harness.py steady125        # one scenario
  tests/harness.py all              # every scenario

Needs: `docker compose -p bookfollow-test -f docker-compose.test.yml up -d`, and KOReader for
Linux running with the plugin, the test book open, server set to 127.0.0.1:8192 and the
settings/audiofollow_dev marker present.
"""
import http.client
import json
import os
import random
import socket
import statistics
import sys
import time

ADMIN = ("127.0.0.1", 8193)
TAP = ("127.0.0.1", 8194)
DURATION = float(os.getenv("BOOKFOLLOW_TEST_DURATION", "36000"))
ITEM = os.environ.get("BOOKFOLLOW_TEST_ITEM") or sys.exit("set BOOKFOLLOW_TEST_ITEM to a linked library item id")


def admin(cmd):
    with socket.create_connection(ADMIN, 5) as s:
        s.sendall((json.dumps(cmd) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 20)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf)


def tap(method, uri, body):
    c = http.client.HTTPConnection(*TAP, timeout=3)
    c.request(method, "/tap", json.dumps(body), {
        "Content-Type": "application/json", "X-Original-Method": method, "X-Original-URI": uri})
    c.getresponse().read()
    c.close()


class Player:
    """The truth: audio position as a function of wall time, plus how it reports."""

    def __init__(self, pos, rate=1.0, cadence=(18, 26), whole_seconds=True, report_on_pause=True,
                 report_on_play=True, seed=1):
        self.rng = random.Random(seed)
        self.segments = []            # (wall_start, audio_start, rate) ; rate 0 = paused
        self.pos, self.rate, self.playing = pos, rate, False
        self.cadence, self.whole = cadence, whole_seconds
        self.report_on_pause, self.report_on_play = report_on_pause, report_on_play
        self.next_report = None

    def _mark(self):
        self.segments.append((time.time(), self.pos, self.rate if self.playing else 0.0))

    def now_pos(self, at=None):
        at = at or time.time()
        w0, a0, r = self.segments[-1]
        return a0 + (at - w0) * r

    def truth(self, at):
        seg = self.segments[0]
        for s in self.segments:
            if s[0] <= at:
                seg = s
            else:
                break
        return seg[1] + (at - seg[0]) * seg[2], seg[2]

    def report(self, kind="timed"):
        """Requests in the order Absorb 1.16 sends them (captured from a real phone)."""
        cur = self.now_pos()
        if self.whole:
            cur = float(int(cur))
        prog = ("PATCH", f"/api/me/progress/{ITEM}", {"currentTime": cur, "duration": DURATION,
                                                     "progress": cur / DURATION})
        sess = ("POST", "/api/session/local", {
            "libraryItemId": ITEM, "currentTime": cur, "startTime": self.sess_pos,
            "startedAt": int(self.sess_at * 1000), "updatedAt": int(time.time() * 1000)})
        if kind == "play":
            tap("GET", f"/api/me/progress/{ITEM}", {})
        elif kind == "timed":
            tap(*sess); tap(*prog)
        elif kind == "pause":
            tap(*prog); tap(*sess)
        else:                                    # seek: how the app reports it is not known yet
            tap(*prog)

    def _schedule(self):
        self.next_report = time.time() + self.rng.choice((20.0, 25.0))   # the real app: every 4-5 five-second ticks

    def play(self):
        self.pos = self.now_pos() if self.segments else self.pos
        self.playing = True
        self._mark()
        self.sess_at, self.sess_pos = time.time(), float(int(self.pos))
        if self.report_on_play:
            self.report("play")
        self._schedule()

    def pause(self):
        self.pos = self.now_pos()
        self.playing = False
        self._mark()
        if self.report_on_pause:
            self.report("pause")
        self.next_report = None

    def seek(self, delta):
        self.pos = self.now_pos() + delta
        self._mark()
        self.report("seek")

    def set_rate(self, rate):
        self.pos = self.now_pos()
        self.rate = rate
        self._mark()

    def run(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            if self.playing and self.next_report and time.time() >= self.next_report:
                self.report()
                self._schedule()
            time.sleep(0.05)


def scenario(name, p):
    if name.startswith("steady"):
        p.rate = {"steady100": 1.0, "steady125": 1.25, "steady150": 1.5, "steady200": 2.0}[name]
        p.play(); p.run(150)
    elif name == "quick":
        # the 75-second check: start, pause, resume, skip back
        p.rate = 1.25
        p.play(); p.run(24); p.pause(); p.run(8); p.play(); p.run(22); p.seek(-30); p.run(21)
    elif name == "pause":
        p.rate = 1.25
        p.play(); p.run(70); p.pause(); p.run(25); p.play(); p.run(60); p.pause(); p.run(10)
    elif name == "skips":
        p.rate = 1.25
        p.play(); p.run(60); p.seek(-30); p.run(40); p.seek(+30); p.run(40); p.seek(-10); p.run(30)
    elif name == "ratechange":
        p.rate = 1.0
        p.play(); p.run(70); p.set_rate(1.5); p.run(90)
    else:
        raise SystemExit(f"unknown scenario {name}")


def score(p, marks, t0, t1):
    hl = sorted((m for m in marks if m.get("ts") is not None and t0 <= m["at"] <= t1), key=lambda m: m["at"])
    if not hl:
        return None
    # 1. time on the right sentence, sampled every 100 ms
    good = total = 0
    lag = []                      # wall seconds the highlight is behind (+) or ahead (-) of the narration
    i = 0
    t = hl[0]["at"]
    while t < t1:
        while i + 1 < len(hl) and hl[i + 1]["at"] <= t:
            i += 1
        m = hl[i]
        true_pos, rate = p.truth(t)
        total += 1
        lo, hi = m["ts"], m.get("ts1") or m["ts"] + 5
        if lo <= true_pos < hi:
            good += 1
            lag.append(0.0)
        else:
            off = (true_pos - hi) if true_pos >= hi else (true_pos - lo)   # audio seconds outside
            lag.append(off / (rate or 1.0))
        t += 0.1
    # 2. how late/early each sentence switch happened
    sw = []
    for m in hl:
        if not m.get("sentence"):
            continue
        true_pos, rate = p.truth(m["at"])
        if rate:
            sw.append((true_pos - m["ts"]) / rate)
    a = sorted(abs(x) for x in lag)
    return {
        "on_sentence_pct": round(100.0 * good / total, 1),
        "abs_err_p50": round(a[len(a) // 2], 2),
        "abs_err_p90": round(a[int(len(a) * 0.9)], 2),
        "abs_err_max": round(a[-1], 2),
        "switch_median": round(statistics.median(sw), 2) if sw else None,
        "switch_p90_abs": round(sorted(abs(x) for x in sw)[int(len(sw) * 0.9)], 2) if sw else None,
        "switches": len(sw), "page_turns": sum(1 for m in hl if m.get("turned")),
    }


def run(name, start=3600.0, **model):
    admin({"op": "send", "msg": {"type": "unfollow"}})
    time.sleep(1.5)
    admin({"op": "marks", "clear": True})
    p = Player(start, **model)
    # where the book was left: the service normally learns this from Audiobookshelf when the reader connects
    admin({"op": "send", "msg": {"type": "follow"}})
    time.sleep(2.5)
    p.segments.append((time.time(), p.pos, 0.0))
    p.sess_at, p.sess_pos = time.time(), p.pos
    p.report("pause")
    time.sleep(4)
    t0 = time.time()
    scenario(name, p)
    t1 = time.time()
    time.sleep(1)
    marks = admin({"op": "marks"})["marks"]
    res = score(p, marks, t0, t1)
    print(json.dumps({"scenario": name, **(res or {"error": "no marks"})}), flush=True)
    for a, b, worst in bad_stretches(p, marks, t0, t1):
        print(f"    off by >1s from {a - t0:6.1f}s to {b - t0:6.1f}s (worst {worst:+.1f}s)", flush=True)
    os.makedirs("/tmp/bookfollow-harness", exist_ok=True)
    json.dump({"t0": t0, "t1": t1, "segments": p.segments, "marks": marks},
              open(f"/tmp/bookfollow-harness/{name}.json", "w"))
    return res


def bad_stretches(p, marks, t0, t1, limit=1.0):
    """Stretches where the highlighted sentence is more than `limit` wall seconds from the narration."""
    hl = sorted((m for m in marks if m.get("ts") is not None), key=lambda m: m["at"])
    out, cur, i, t = [], None, 0, t0
    while t < t1:
        while i + 1 < len(hl) and hl[i + 1]["at"] <= t:
            i += 1
        off = None
        if hl and hl[i]["at"] <= t:
            m = hl[i]
            pos, rate = p.truth(t)
            lo, hi = m["ts"], m.get("ts1") or m["ts"] + 5
            off = 0.0 if lo <= pos < hi else ((pos - hi) if pos >= hi else (pos - lo)) / (rate or 1.0)
        else:
            off = 99.0
        if abs(off) > limit:
            cur = [cur[0], t, max(cur[2], off, key=abs)] if cur else [t, t, off]
        elif cur:
            out.append(cur); cur = None
        t += 0.1
    if cur:
        out.append(cur)
    return out


if __name__ == "__main__":
    names = sys.argv[1:] or ["steady125"]
    if names == ["all"]:
        names = ["steady100", "steady125", "steady150", "steady200", "pause", "skips", "ratechange"]
    st = admin({"op": "status"})
    if not st.get("clients"):
        raise SystemExit("no reader connected to the test service")
    base = 3600.0
    for n in names:
        run(n, start=base)
        base += 900
