#!/usr/bin/env python3
"""Offline check of app/tracker.py: a simulated player in virtual time, many random runs.

For each scenario it reports how far the tracker's position estimate is from the truth
(in wall-clock seconds of narration), sampled every 100 ms.

  tests/sim_tracker.py            # all scenarios, 200 random runs each
"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from tracker import Tracker  # noqa: E402


class Sim:
    def __init__(self, seed, rate, whole=True, tick=5.0, every=(4, 5), latency=(0.05, 0.4),
                 report_on_play=True, report_on_pause=True, rate_known=False, start_rate=1.0):
        self.rng = random.Random(seed)
        self.now = 1000.0 + self.rng.random() * 10
        self.pos = 5000.0 + self.rng.random() * 100
        self.rate, self.playing = rate, False
        self.whole, self.tick, self.every, self.latency = whole, tick, every, latency
        self.report_on_play, self.report_on_pause = report_on_play, report_on_pause
        self.tr = Tracker(rate=start_rate, rate_known=rate_known)
        self.pending = []           # (arrival time, position)
        self.next_rep = None
        self.err = []               # (phase tag, wall-seconds error)
        self.tag = "play"
        self.since_event = 0.0
        self.tr.seed(float(int(self.pos)) if whole else self.pos, self.now - 600)

    def _send(self):
        cur = float(int(self.pos)) if self.whole else self.pos
        self.pending.append((self.now + self.rng.uniform(*self.latency), cur))

    def _sched(self):
        self.next_rep = self.now + self.tick * self.rng.randint(*self.every)

    def play(self):
        self.playing = True
        self.since_event = 0.0
        if self.report_on_play:
            self._send()
        self._sched()

    def pause(self):
        self.playing = False
        self.since_event = 0.0
        if self.report_on_pause:
            self._send()
        self.next_rep = None

    def seek(self, d):
        self.pos += d
        self.since_event = 0.0
        self._send()

    def run(self, seconds, dt=0.1):
        steps = int(seconds / dt)
        for _ in range(steps):
            self.now += dt
            self.since_event += dt
            if self.playing:
                self.pos += dt * self.rate
                if self.next_rep and self.now >= self.next_rep:
                    self._send()
                    self._sched()
            for p in [p for p in self.pending if p[0] <= self.now]:
                self.pending.remove(p)
                self.tr.feed(p[1], p[0])
            self.tr.expire(self.now)
            est = self.tr.position(self.now)
            self.err.append((self.since_event, (est - self.pos) / (self.rate or 1.0)))


def scenario(name, s):
    j = lambda base: base + s.rng.uniform(-8, 8)      # people do not act on the app's timer
    if name == "steady":
        s.play(); s.run(300)
    elif name == "pause_resume":
        s.play(); s.run(j(90)); s.pause(); s.run(j(40)); s.play(); s.run(j(90)); s.pause(); s.run(30)
    elif name == "skips":
        s.play(); s.run(j(70)); s.seek(-30); s.run(j(60)); s.seek(30); s.run(j(60)); s.seek(-10); s.run(40)
    elif name == "rate_change":
        s.play(); s.run(j(90)); s.rate = s.rate + 0.25; s.since_event = 0; s.run(150)
    elif name == "fidget":
        # quick-fire: pause soon after play, skip before the first timed report, and so on
        f = lambda a, b: s.rng.uniform(a, b)
        s.play(); s.run(f(5, 15)); s.pause(); s.run(f(5, 10)); s.play(); s.run(f(6, 15)); s.seek(-30)
        s.run(f(8, 14)); s.pause(); s.run(f(6, 10)); s.play(); s.run(60)
    elif name == "pause_seek_play":
        s.play(); s.run(j(70)); s.pause(); s.run(j(12)); s.seek(-60); s.run(j(10)); s.play(); s.run(80)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def main():
    runs = 200
    results = {}
    variants = {
        "known speed": dict(rate_known=True),
        "unknown speed": dict(rate_known=False),
        "no report on play": dict(rate_known=True, report_on_play=False),
    }
    print(f"{'scenario':16} {'variant':18} {'within 0.5s':>11} {'within 1s':>9} {'p90':>6} {'p99':>6} {'max':>6}  settle(p90)")
    for name in ("steady", "pause_resume", "skips", "rate_change", "pause_seek_play", "fidget"):
        for vname, kw in variants.items():
            allerr, late = [], []
            for seed in range(runs):
                rate = random.Random(seed).choice([1.0, 1.1, 1.25, 1.5, 1.75, 2.0])
                s = Sim(seed, rate, start_rate=rate if kw.get("rate_known") else 1.0, **kw)
                scenario(name, s)
                a = [abs(e) for _, e in s.err]
                allerr += a
                # how long after an event until the estimate is within 1 s again
                last_bad = 0.0
                worst = 0.0
                for since, e in s.err:
                    if abs(e) > 1.0:
                        worst = max(worst, since)
                late.append(worst)
            n = len(allerr)
            results[(name, vname)] = 100 * sum(e <= 1 for e in allerr) / n
            print(f"{name:16} {vname:18} {100*sum(e<=0.5 for e in allerr)/n:10.1f}% {100*sum(e<=1 for e in allerr)/n:8.1f}% "
                  f"{pct(allerr,.9):6.2f} {pct(allerr,.99):6.2f} {max(allerr):6.1f}  {pct(late,.9):5.1f}s")

    if "--check" in sys.argv:
        # floors a little under today's numbers: a change that breaks the tracker trips them
        floors = {("steady", "known speed"): 99.0, ("skips", "known speed"): 97.0,
                  ("pause_resume", "known speed"): 85.0, ("rate_change", "known speed"): 82.0,
                  ("pause_seek_play", "known speed"): 90.0, ("fidget", "known speed"): 90.0,
                  ("steady", "unknown speed"): 91.0}
        bad = [f"{k[0]} / {k[1]}: {results[k]:.1f}% within 1 s, floor {v}%" for k, v in floors.items() if results[k] < v]
        if bad:
            sys.exit("tracker regression:\n  " + "\n  ".join(bad))
        print("check passed")


if __name__ == "__main__":
    main()
