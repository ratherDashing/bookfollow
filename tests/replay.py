#!/usr/bin/env python3
"""Replays what a real phone sent (Absorb 1.16 on iOS, captured 2026-12-30) through
app/reports.py and app/tracker.py, by each road the reports can arrive on, and checks the
reader would have been in the right state throughout.

  tests/replay.py        # exits non-zero on a failure
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import reports  # noqa: E402
from tracker import Tracker  # noqa: E402

FAILS = []


class Rig:
    """One followed book. roads: which of "tap", "socket", "poll" carry the reports."""

    def __init__(self, roads, addr="192.168.1.20", rate=1.0, start=1000.0):
        self.roads, self.addr = roads, addr
        self.rp = reports.Reports()
        self.tr = Tracker(rate=rate, rate_known=True)
        self.now = 50000.0
        self.tr.seed(start, self.now - 600.0)
        self.stored = None           # (position, time): what a look at the server shows
        self.polled = None

    def _report(self, cur, when=None, road="tap"):
        kind = self.rp.report(cur, self.now, road)
        if kind:
            at = when if (kind == "timed" and when is not None) else self.now
            reports.apply(self.tr, kind, cur, self.now, at, self.rp.every)

    def _poll(self):
        # the server's look at the stored progress (server.py Client.look, socket connected)
        if "poll" in self.roads and self.tr.moving and self.stored and self.stored[1] != self.polled:
            self.polled = self.stored[1]
            self._report(self.stored[0], road="poll")

    def wait(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now = min(end, self.now + 0.5)
            self._poll()
            self.tr.expire(self.now)

    def get(self):                   # the app looks up the book's progress (tap only)
        if "tap" in self.roads:
            self.rp.came_from(self.addr)
            reports.apply(self.tr, self.rp.looked(self.now), None, self.now, self.now, self.rp.every)

    def send(self, cur, socket=True, socket_delay=0.03):
        """The app reports a position. socket=False: the server does not announce it (pauses)."""
        self.stored = (cur, self.now)
        if "tap" in self.roads:
            self.rp.came_from(self.addr)
            self._report(cur)
            self.wait(0.02)
            self._report(cur)        # PATCH and session POST: the same thing twice
        if "socket" in self.roads and socket:
            self.wait(socket_delay)
            self._report(cur, road="socket")

    def check(self, what, playing=None, near=None, tol=1.5):
        if playing is not None and self.tr.playing(self.now) != playing:
            FAILS.append("%s [%s]: playing=%s, wanted %s" % (what, "+".join(self.roads), not playing, playing))
        if near is not None and abs(self.tr.position(self.now) - near) > tol:
            FAILS.append("%s [%s]: at %.1f, wanted %.1f" % (what, "+".join(self.roads),
                                                             self.tr.position(self.now), near))


def play_through(r, pos, n, every, rate=1.0, sample=True):
    """n timed reports `every` seconds apart; the reader must be moving the whole time."""
    for _ in range(n):
        for _ in range(int(every / 5)):
            r.wait(5)
            pos += 5 * rate
            if sample:
                r.check("between timed reports", playing=True, near=pos, tol=2.5)
        r.send(pos)
    return pos


ALL = (("tap",), ("socket", "poll"), ("tap", "socket", "poll"))

for roads in ALL:
    # --- steady play on Wi-Fi, then a pause off the 5 s marks
    r = Rig(roads)
    r.send(1000.0)                               # first timed report
    pos = play_through(r, 1000.0, 6, 20)
    r.wait(8); r.send(pos + 8.0, socket=False)   # pause: not announced on the socket
    r.wait(1.5)
    r.check("pause, 1.5 s on", playing=False, near=pos + 8)
    r.wait(120)
    r.check("still paused two minutes on", playing=False, near=pos + 8)

    # --- pause, then the app's second copy rounded down to 5 s
    r = Rig(roads, start=1060.0)
    r.send(1060.0)
    pos = play_through(r, 1060.0, 2, 20)
    r.wait(3.4); r.send(pos + 3.4, socket=False)
    r.wait(0.6); r.send(pos, socket=True)        # the rounded twin, even if the socket says it
    r.wait(10)
    r.check("rounded twin after a pause", playing=False, near=pos + 3.4)

    # --- the socket's copy of a timed report arriving 5 s late (18:30:46)
    r = Rig(roads, start=2000.0)
    r.send(2000.0)
    pos = play_through(r, 2000.0, 2, 20)
    r.wait(20); pos += 20
    t0 = r.now
    r.send(pos, socket_delay=5.3)
    r.check("late socket copy", playing=True, near=pos + r.now - t0, tol=2.5)
    r.wait(10)
    r.check("after a late socket copy", playing=True, near=pos + r.now - t0, tol=2.5)

    # --- mobile data: a report a minute. One miss is allowed while the interval is learned.
    r = Rig(roads, addr="203.0.113.9", start=3000.0)
    r.send(3000.0)
    pos = play_through(r, 3000.0, 2, 60, sample=False)
    pos = play_through(r, pos, 4, 60)

    # --- back from mobile data to Wi-Fi: the short interval is picked up, not read as a pause
    pos = play_through(r, pos, 1, 20, sample=False)
    pos = play_through(r, pos, 4, 20)

    # --- a skip back while playing: seen at the next timed report
    r = Rig(roads, start=4000.0)
    r.send(4000.0)
    pos = play_through(r, 4000.0, 3, 20)
    r.wait(20); pos = pos + 20 - 30
    r.send(pos)
    r.wait(2)
    r.check("after a skip back", playing=True, near=pos + 2)

    # --- a faster speed: learned from the reports that follow
    r = Rig(roads, start=5000.0)
    r.send(5000.0)
    pos = play_through(r, 5000.0, 3, 20)
    for _ in range(4):
        r.wait(20); pos += 30
        r.send(pos)
    r.wait(10)
    r.check("after a speed change to 1.5x", playing=True, near=pos + 15, tol=2.5)

# --- half of a timed report sent 6 s late, carrying the next 5 s mark (19:56:45): still playing
for roads in ALL:
    r = Rig(roads, start=2500.0, rate=1.25)
    r.send(2500.0)
    pos = 2500.0
    for _ in range(3):
        r.wait(24); pos += 30; r.send(pos)
    r.wait(6.1)
    r.stored = (pos + 5.0, r.now)                # the late half, alone
    if "tap" in roads:
        r.rp.came_from(r.addr); r._report(pos + 5.0)
    r.wait(8)
    r.check("late half of a timed report", playing=True, near=pos + 14.1 * 1.25, tol=2.5)

# --- with the tap: a real pause on a 5 s mark soon after a timed report (both halves arrive)
r = Rig(("tap",), start=2700.0)
r.send(2700.0)
pos = play_through(r, 2700.0, 2, 20)
r.wait(5); r.send(pos + 5.0)
r.wait(3)
r.check("pause on a 5 s mark (tap)", playing=False, near=pos + 5)

# --- with the tap: short pause, play (silent), then the app comes to the front and sends the
# --- timer's report late, right after its look; the next one follows 1.3 s later (20:49:53)
r = Rig(("tap",), start=3050.0, rate=1.25)
r.send(3050.0)
r.wait(13); r.get(); r.wait(0.03); r._report(3053.0)          # pause, with a look
r.wait(1); r.check("pause with a look", playing=False, near=3053)
r.wait(21.3); r.get(); r.wait(0.03); r._report(3075.0)        # play was pressed ~18 s ago
r.wait(0.5); r.check("late timer report after a look", playing=True, near=3076, tol=2.5)
r.wait(0.8); r.send(3080.003)
r.wait(3); r.check("and the next timed report", playing=True, near=3084, tol=2.5)
r.wait(1.9); r._report(3086.001); r.wait(0.01); r._report(3085.003)
r.wait(2); r.check("then a real pause", playing=False, near=3086)

# --- with the tap: play after a long pause is seen at once, and starts from the paused spot
r = Rig(("tap",), start=6000.0)
r.send(6000.0)
pos = play_through(r, 6000.0, 2, 20)
r.wait(7); r.send(pos + 7.0)
r.wait(300)                                      # five minutes
r.get(); r.wait(3)
r.check("play after 5 min (tap)", playing=True, near=pos + 7 - 3.4 + 2.8, tol=2.0)

# --- with the tap: pause sent as look, exact, session, rounded (17:07:28)
r = Rig(("tap",), start=7000.0)
r.send(7000.0)
pos = play_through(r, 7000.0, 2, 20)
r.wait(13.4)
r.get(); r.wait(0.1); r.send(pos + 13.4); r.wait(0.3); r.send(pos + 10.0)
r.wait(5)
r.check("pause sent as a burst", playing=False, near=pos + 13.4)

# --- pause, then a timed report 16 s later (resumed in between, nothing sent on play)
r = Rig(("tap",), start=8000.0)
r.send(8000.0)
pos = play_through(r, 8000.0, 2, 20)
r.wait(6); r.send(pos + 6.0)
r.wait(4)                                        # paused 4 s; resumes (2 s rewind), unseen
r.wait(12); r.send(pos + 15.0)                   # next 5 s mark
r.wait(3)
r.check("timed report soon after a pause", playing=True, near=pos + 18, tol=2.0)

# --- a sync tool's write is never the player's: reports.py only sees what server.py passes on,
#     so here just make sure a look that finds nothing new changes nothing while paused
r = Rig(("socket", "poll"), start=9000.0)
r.send(9000.0)
pos = play_through(r, 9000.0, 2, 20)
r.wait(4); r.send(pos + 4.0, socket=False); r.wait(2)
r.stored = (pos + 400.0, r.now)                  # BookBridge writes its own position
r.wait(60)
r.check("sync tool write while paused", playing=False, near=pos + 4)

if FAILS:
    print("\n".join(FAILS))
    sys.exit("%d replay check(s) failed" % len(FAILS))
print("replay passed")
