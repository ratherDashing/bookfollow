"""Turns a player's occasional position reports into a continuous estimate.

A phone app tells Audiobookshelf where it is every 20-25 s while playing, in whole seconds,
and once more the moment it is paused. Nothing says "playing" or "paused" outright, so this
infers it:

  * a report on schedule, at the expected position      -> still playing; refine speed/position
  * a report early (off schedule), at the expected spot -> the user paused right now
  * a report at an unexpected position while playing    -> a skip; carry on from there
  * while paused: position moved on                     -> playing again (started a moment ago)
  * while paused: same position again                   -> probably "play" pressed; start
                                                           tentatively, stop if no report follows
  * no report for longer than the schedule allows       -> paused (fallback)

No I/O and no clock of its own: every call is given the time, so it can be tested offline.
"""

RATE_MIN, RATE_MAX = 0.4, 3.6


def snap(rate):
    """Players offer speeds in steps of 0.05; settle on the step when the estimate is close."""
    near = round(rate * 20) / 20.0
    return near if abs(near - rate) < 0.03 else round(rate, 3)


class Tracker:
    def __init__(self, rate=1.0, rate_known=False, log=None):
        self.rate = rate
        self.rate_known = rate_known     # learned from real reports (now or in an earlier session)
        self.moving = False
        self.tentative_until = None      # set while a "play" guess is unconfirmed
        self.t = None                    # best audio position at time `at`
        self.at = 0.0
        self.raw = None                  # (time, position) of the last report as received
        self.run = []                    # reports of the current uninterrupted stretch
        self.gaps = []                   # recent gaps between on-schedule reports
        self.whole = True                # reports so far were all whole seconds
        self.cand = None                 # speed suggested by the last "unexpected" report
        self.paused_pos = None
        self.after_skip = False
        self.sched_alt = None
        self.play_at = None
        self.sched_at = 0.0              # time of the last report that was on the timer
        self.report_every = 20.0         # the player's report interval (Absorb: 20 s, 60 s on mobile data)
        self.paused_at = None            # when the player's own pause report came (None: not seen)
        self.explicit = False            # the player's play/pause signals are being used
        self.rewind_min, self.rewind_max = 0.0, 0.0   # player's auto-rewind on resume (listening seconds)
        self.rewind_fresh_after = 1800.0             # pause longer than this: assume a fresh session, no rewind
        self.start_delay = 0.2           # play signal to first sound
        self.log = log or (lambda *a: None)

    # ---- schedule knowledge
    # The app reports on a timer, so gaps between scheduled reports repeat (20 s, 25 s, ...).
    # A report that lines up with the position but not with the timer is the pause report.
    def min_gap(self):
        return min(self.gaps) if len(self.gaps) >= 2 else 18.0

    def max_gap(self):
        return max(self.gaps + [self.report_every + 10.0])

    def on_schedule(self, gap):
        # Only "earlier than the timer ever fires" is safe to call a pause: taking a late
        # scheduled report for a pause would freeze the page while the audio plays on.
        # The timer's gaps vary (20 s, 25 s, ...), so "early" means well under the shortest seen.
        return gap >= 0.7 * min(self.gaps + [20.0])

    # ---- estimate
    def playing(self, now):
        if not self.moving:
            return False
        if self.tentative_until is not None:
            return now < self.tentative_until
        return (now - self.sched_at) < self.max_gap() + 2.5

    def position(self, now):
        if self.t is None:
            return None
        return self.t + (now - self.at) * self.rate if self.playing(now) else self.t

    def expire(self, now):
        """Call regularly: settles the state once a guess has run out. True if something changed."""
        if self.moving and not self.playing(now):
            self.moving = False
            if self.raw:
                self.t, self.at = self._floor_fix(self.raw[1], False), self.raw[0]
            self.tentative_until = None
            self.run = []
            self.log("no report in time -> paused at %.1f" % (self.t or 0))
            return True
        return False

    # ---- internals
    def _floor_fix(self, cur, moving):
        # whole-second reports are cut off, not rounded: on average the truth is half a second on
        return cur + 0.5 if (self.whole and moving) else cur

    def _fit(self):
        n = len(self.run)
        if n < 3:
            return None
        mx = sum(x for x, _ in self.run) / n
        my = sum(y for _, y in self.run) / n
        sxx = sum((x - mx) ** 2 for x, _ in self.run)
        if sxx <= 0:
            return None
        slope = sum((x - mx) * (y - my) for x, y in self.run) / sxx
        return slope, my - slope * mx

    def _anchor(self, cur, when):
        """Set the estimate from the current run (line fit when there is enough of it)."""
        self.at = when
        self.t = self._floor_fix(cur, self.moving)
        fit = self._fit()
        if fit and RATE_MIN <= fit[0] <= RATE_MAX:
            self.rate = snap(fit[0])
            self.rate_known = True
            fitted = fit[0] * when + fit[1]
            if abs(fitted - cur) < 1.5:
                self.t = self._floor_fix(fitted, self.moving)

    # ---- input
    def seed(self, cur, when):
        """Position known from the server before any live report (not evidence of playing)."""
        self.raw = (when, cur)
        self.t, self.at = cur, when
        self.paused_pos = cur
        self.paused_at = when            # the server's "last updated" is when it was paused
        if cur != int(cur):
            self.whole = False

    # ---- explicit signals (players that make their state recognisable, e.g. Absorb)
    def play(self, when):
        """Play was pressed just now, at the position already known."""
        if self.t is None or self.playing(when):
            return False
        self.moving = True
        self.explicit = True
        self.tentative_until = when + self.report_every + 7.0   # the first periodic report is due by then
        self.play_at = self.sched_at = when
        self.at = when + self.start_delay
        paused_for = when - self.paused_at if self.paused_at is not None else None
        if paused_for is not None and self.rewind_max > 0 and paused_for < self.rewind_fresh_after:
            # Absorb steps back on resume: min..max seconds of listening, growing over an hour of pause.
            # After a long pause the app has usually been closed in the meantime and starts a new
            # session, which plays from the saved spot with no step back (seen after a 65 min pause).
            frac = min(max(paused_for, 0.0), 3600.0) / 3600.0
            back = self.rewind_min + (self.rewind_max - self.rewind_min) * frac
            if back > 0.5:
                self.t = max(0.0, self.t - back * self.rate)
        self.run = []
        self.raw = (when, self.raw[1]) if self.raw else None
        self.log("play pressed, starting from %.1f" % self.t)
        return True

    def pause(self, cur, when):
        """The player's own "stopped here" report."""
        if cur != int(cur):
            self.whole = False
        was = self.moving
        self.moving, self.run, self.tentative_until = False, [], None
        self.raw = (when, cur)
        self.t, self.at = self._floor_fix(cur, was), when
        self.paused_pos = cur
        self.paused_at = when
        self.log("pause report at %.1f" % cur)
        return True

    def playing_at(self, cur, when):
        """An exact position from the player while it is known to be playing, outside its timer
        (the app syncs when it goes to the background). Carry on from there at the same speed."""
        if cur != int(cur):
            self.whole = False
        self.moving = True
        self.raw = (when, cur)
        self.t, self.at = cur, when
        self.run = [(when, cur)]
        self.paused_pos, self.paused_at = cur, None
        self.play_at = None
        self.tentative_until = when + self.max_gap() + 2.5
        # the app's report timer keeps its own beat, so the next report is due within one interval
        self.log("playing at %.1f (sync outside the timer)" % cur)
        return True

    def jump(self, cur, when):
        """The position was moved from our side while paused (the reader asked for it)."""
        self.moving, self.run, self.tentative_until = False, [], None
        self.raw = (when, cur)
        self.t, self.at = cur, when
        self.paused_pos = cur
        if self.paused_at is None:
            self.paused_at = when
        self.log("jumped to %.1f" % cur)
        return True

    def session_rate(self, audio, wall):
        """Speed over a whole listening session (audio seconds played / wall seconds)."""
        if wall < 12 or audio <= 0:
            return False
        lo, hi = audio / wall, (audio + 1.0) / wall      # whole-second positions: a range
        r = snap((lo + hi) / 2)
        if not (RATE_MIN <= r <= RATE_MAX):
            return False
        self.log("speed from session: %.3f (was %.3f)" % (r, self.rate))
        self.rate, self.rate_known = r, True
        return True

    def feed(self, cur, when, timed=False):
        """A live report. timed=True: known to be the player's periodic report (still playing).
        Returns True when the estimate changed."""
        if cur != int(cur):
            self.whole = False
        if self.raw is None:
            self.seed(cur, when)
            self.log("first report %.1f" % cur)
            return True
        dw, da = when - self.raw[0], cur - self.raw[1]
        if dw < 3.0 and abs(da) < 1.5 * max(1.0, self.rate):
            self.raw = (self.raw[0], max(cur, self.raw[1])) if self.moving else (self.raw[0], cur)
            return False                                   # same event reported twice
        was_tentative = self.tentative_until is not None
        self.tentative_until = None

        if self.moving:
            expected = self.rate * dw
            tol = max(2.0, 0.07 * expected)
            if was_tentative:
                # the "play" guess: any forward movement confirms it and tells us the speed
                early = (not timed) and self.play_at is not None and not self.on_schedule(when - self.play_at)
                if abs(da) < 1.5 and dw >= 3:
                    self.moving, self.run = False, []
                    note = "play guess wrong -> paused"
                elif early and da > 0 and (abs(da - expected) <= tol or
                                           (not self.rate_known and RATE_MIN <= da / dw <= RATE_MAX)):
                    # moved on as it should, but reported before the timer could fire: paused again
                    if not self.rate_known and dw >= 8:
                        self.rate, self.rate_known = snap(da / dw), True
                    self.moving, self.run = False, []
                    note = "off the timer -> paused"
                elif da <= 0 or not (RATE_MIN <= da / dw <= RATE_MAX) or (early and self.rate_known):
                    # somewhere unexpected: a skip, still playing as far as we know
                    self.tentative_until = when + self.max_gap() + 2.5
                    self.run = [(when, cur)]
                    self.after_skip = True
                    note = "skip"
                elif da > 0 and RATE_MIN <= da / dw <= RATE_MAX:
                    if self.explicit and self.rate_known:
                        # where it started from is the uncertain part (rewind, start-up), not the
                        # speed; a real speed change shows in the next report
                        self.after_skip = abs(da - expected) > tol
                    elif not self.rate_known or abs(da - expected) > tol:
                        self.rate, self.rate_known = snap(da / dw), True
                    self.run = [(when, cur)]
                    if self.play_at is not None and when - self.play_at >= 13:
                        self.gaps = (self.gaps + [when - self.play_at])[-8:]
                    self.sched_at = when
                    note = "play confirmed"
                else:
                    self.moving, self.run = False, []
                    note = "play guess wrong -> paused"
            elif abs(da - expected) <= tol:
                gap = when - self.sched_at
                alt = when - self.sched_alt if self.sched_alt is not None else None
                if alt is not None and self.on_schedule(alt) and alt <= self.max_gap() + 2.5:
                    gap = alt
                if timed or self.on_schedule(gap):
                    self.run = (self.run + [(when, cur)])[-10:]
                    self.gaps = (self.gaps + [gap])[-8:]
                    self.sched_at, self.sched_alt = when, None
                    self.after_skip = False
                    note = "on schedule"
                else:
                    self.moving, self.run = False, []
                    note = "off the timer -> paused"
            else:
                # Not where expected. Usually a skip (the app reports it at once): carry on from
                # the new place at the same speed. If the very next report is off again, the
                # speed itself was changed: take the speed that report implies.
                implied = da / dw if dw > 0 else 0
                if self.after_skip and dw >= 10 and RATE_MIN <= implied <= RATE_MAX:
                    self.rate, self.rate_known = snap(implied), True
                    self.after_skip = False
                    note = "new speed"
                elif not self.rate_known and dw >= 10 and RATE_MIN <= implied <= RATE_MAX:
                    self.rate, self.rate_known = snap(implied), True
                    note = "speed learned"
                else:
                    self.after_skip = True
                    note = "skip"
                self.run = [(when, cur)]
                if self.on_schedule(when - self.sched_at):
                    # could have been the timer's own report (speed change) or the user's skip:
                    # keep both possibilities for judging the next report
                    self.sched_alt, self.sched_at = self.sched_at, when
        else:
            if abs(da) < 1.5:
                # same place as when it stopped: most likely "play" was just pressed
                self.moving = True
                self.tentative_until = when + self.max_gap() + 2.5
                self.play_at = when                         # the app's timer starts with playback
                self.sched_at = when
                self.run = [(when, cur)]
                note = "same position -> assuming play"
            elif da > 0 and (da / max(dw, 0.001)) <= RATE_MAX:
                # it moved on while we thought it paused: playing, since da/rate seconds ago
                self.moving = True
                self.tentative_until = when + self.max_gap() + 2.5
                self.play_at = None
                self.sched_at = when
                self.run = [(when, cur)]
                note = "moved on -> assuming playing"
                # Play may have been pressed at any moment since the last report, so the movement
                # is only a lower bound on the speed: it can show the speed went up, never down.
                implied = da / dw
                if dw >= 10 and RATE_MIN <= implied <= RATE_MAX and \
                        da - self.rate * dw > max(2.0, 0.07 * self.rate * dw):
                    self.rate, self.rate_known = snap(implied), True
                    note += " at a new speed"
            else:
                self.run = []
                note = "moved while paused"                # scrubbed without playing
        self.raw = (when, cur)
        self._anchor(cur, when)
        if not self.moving:
            self.paused_pos = cur
        self.log("report cur=%.1f dw=%.1f da=%.1f rate=%.3f %s" % (cur, dw, da, self.rate, note))
        return True
