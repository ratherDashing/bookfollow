"""Sorts a player app's requests into "play", "pause" and "timed" (still playing).

Written against Absorb 1.16 on iOS, from captures of its traffic:

  * while playing: a report when the position crosses a multiple of 5 s and the interval has
    passed since the last one: 20 s on Wi-Fi, 60 s on mobile data. It arrives as a session POST
    and a progress PATCH, in either order, and once more on Audiobookshelf's live socket.
  * pause: a report at once, wherever the audio is (whole seconds). Sometimes followed by a
    second copy rounded down to 5 s.
  * play: nothing, unless the pause lasted more than about two minutes; then a GET of that
    book's progress just before the sound starts.
  * skips and speed changes send nothing; they show in the next timed report.

So a report that is not on a 5 s mark, or comes sooner than the timer allows, is the pause.
No I/O and no clock of its own: every call is given the time, so it can be tested offline.
"""
import ipaddress

WIFI, MOBILE = 20.0, 60.0


def on_tick(cur):
    return abs(cur / 5.0 - round(cur / 5.0)) < 0.004


class Reports:
    """What one book's player has sent lately."""

    def __init__(self):
        self.last = None          # (time, position, kind) of the last report passed on
        self.play_at = -1e9       # last time the app looked up this book's progress
        self.every = WIFI         # the app's report interval
        self.maybe = None         # (time, position) of a report that may be a pause; see report()
        self.net = None           # "lan" / "wan": where the last request came from, when known

    def came_from(self, addr):
        """The address a request came from (the tap knows it): a first guess at the interval.
        Only a guess: a phone on someone else's Wi-Fi also has a public address."""
        try:
            ip = ipaddress.ip_address(addr or "")
        except ValueError:
            return
        net = "lan" if (ip.is_private or ip.is_loopback) else "wan"
        if net != self.net:
            self.net = net
            self.every = WIFI if net == "lan" else MOBILE

    def looked(self, now):
        """The app fetched this book's progress: play is about to start."""
        self.play_at = now
        return "play"

    def paused(self, cur, now):
        """A pause learned some other way; the next timed report is judged from here."""
        self.last = (now, cur, "pause")

    def report(self, cur, now, road=None):
        """A position report. Returns "timed", "pause", or None for a copy of one already seen.
        road: how it reached us ("tap", "socket", "poll"), when that is known."""
        last = self.last
        tick = on_tick(cur)
        early = False
        if last:
            dt = now - last[0]
            same = abs(cur - last[1]) < 0.5
            if same and dt < 2.0 and not (last[2] == "pause" and self.play_at > last[0]):
                return None       # the other half of the same report
            # (pause, a look at the progress, the same position again: the app going to the
            # background, not play being pressed, so that one is let through as a pause)
            if same and tick and last[2] == "timed" and dt < 30.0:
                return None       # a late copy: the audio cannot still be where it was
            if last[2] == "pause" and dt < 3.0 and tick and last[1] - 5.0 <= cur < last[1] - 0.01:
                return None       # the pause again, rounded down: keep the exact one
            if last[2] == "timed":
                if tick and self.every > WIFI and 19.0 <= dt <= 31.0:
                    self.every = WIFI                      # back on Wi-Fi
                elif tick and 50.0 <= dt <= 75.0 and 0.4 <= (cur - last[1]) / dt <= 3.6:
                    self.every = MOBILE                    # played straight through a full minute
                # too soon after the last timed report to be the timer again. A pause in between
                # does not count: the timer fires at the next 5 s mark once play resumes.
                early = dt < self.every - 1.0
        if tick and early and last[2] == "timed" and 0.0 < cur - last[1] <= 3.6 * dt + 5.0:
            # On a 5 s mark, moved on as if still playing, but too soon for the timer. Either a
            # pause that happens to sit on a mark, or half of the timed report sent late with
            # the mark the audio has reached since (seen 6 s late). A pause comes as two
            # requests with the same position within a second; the late half comes alone. So
            # believe it only when its twin arrives by the same road (only the tap sees both).
            if self.maybe and self.maybe[2] == road and abs(cur - self.maybe[1]) < 0.5 \
                    and now - self.maybe[0] < 2.0:
                self.maybe = None
            else:
                if not (self.maybe and abs(cur - self.maybe[1]) < 0.5 and now - self.maybe[0] < 2.0):
                    self.maybe = (now, cur, road)
                return None
        kind = "timed" if (tick and not early) else "pause"
        if now - self.play_at < 1.5:
            # Straight after the app looked at the progress: its pause as sent in some cases
            # (look, exact position, session, then the position rounded down). The next play
            # starts from the exact position, so: paused, exactly here.
            kind = "pause"
            if tick and last and last[2] in ("pause", "seen") and 1.5 < cur - last[1] <= 3.6 * dt + 5.0:
                # Except: on a 5 s mark and further on than where it was paused. Play was
                # pressed after a short pause (which sends nothing) and this is the timer's
                # report, held back until the app came to the front (20:49:53). It is playing.
                # Kept as "seen", not "timed": it says nothing about when the timer fires next.
                self.last = (now, cur, "seen")
                return "timed"
        self.last = (now, cur, kind)
        return kind


def apply(tr, kind, cur, now, when, every, rewind=(1.0, 30.0)):
    """Hand a sorted report to a Tracker. True when its estimate changed."""
    tr.rewind_min, tr.rewind_max = rewind
    if tr.report_every != every:
        tr.report_every, tr.gaps = every, []
    if kind == "play":
        return tr.play(now)
    if kind == "pause":
        return tr.pause(cur, now)
    tr.whole = False              # these positions are exact, not cut to the second
    return tr.feed(cur, when, timed=True)
