"""One download speed limit shared by everything that downloads at once.

Each download joins the limiter and gets a share of the limit. One that can't
use up its share (a slow server) leaves the rest to the others, so the total
stays near the limit whatever is running. The Python downloads wait inside
Share.used(); aria2 is told its share over RPC (see aria2.py, torrent.py).
"""
import threading
import time
from contextlib import contextmanager

PLAN_EVERY = 1        # seconds between redistributions
SPARE = 32 * 1024     # bytes/s a slow download gets over what it uses, to grow
BURST = 0.25          # seconds of its rate a download may be ahead


class Share:
    def __init__(self, limiter):
        self._limiter = limiter
        self.planned = 0      # bytes/s given by the limiter
        self.speed = None     # bytes/s it was last seen using
        self.seen = time.monotonic()
        self._owed = 0        # bytes received and not yet "paid" with time
        self._last = self._since = self.seen
        self._bytes = 0

    @property
    def rate(self):
        """Bytes/s it may use now, 0 for no limit."""
        return self._limiter.rate(self)

    def report(self, bytes_per_second):
        """For downloads that measure themselves (aria2)."""
        self.speed, self.seen = bytes_per_second, time.monotonic()

    def used(self, count, cancel_event=None):
        """Call after receiving `count` bytes: waits as long as needed for
        the download not to exceed its rate."""
        now = time.monotonic()
        self._bytes += count
        if now - self._since >= 1:
            self.report(self._bytes / (now - self._since))
            self._bytes, self._since = 0, now
        self._owed += count
        while True:
            rate = self.rate
            now = time.monotonic()
            # The time since the last call counts too: receiving takes time.
            self._owed = max(self._owed - rate * (now - self._last), -rate * BURST)
            self._last = now
            if not rate:
                self._owed = 0
                return
            if self._owed <= 0 or (cancel_event is not None and cancel_event.is_set()):
                return
            # In short waits, so a new limit or a cancel is noticed.
            time.sleep(min(self._owed / rate, 0.5))

    def too_slow(self, kb, minimum_kb):
        """Whether that speed is below the minimum for a reason other than
        this limit."""
        fair = self._limiter.fair()
        return kb < (min(minimum_kb, fair / 1024 / 2) if fair else minimum_kb)


class Limiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._shares = []
        self._planned_at = 0
        self.limit = 0  # bytes/s, 0 for none

    def set_limit(self, kb):
        with self._lock:
            self.limit = int(kb * 1024)
            self._planned_at = 0

    def add(self):
        share = Share(self)
        with self._lock:
            self._shares.append(share)
            self._planned_at = 0
        return share

    def remove(self, share):
        with self._lock:
            if share in self._shares:
                self._shares.remove(share)
                self._planned_at = 0

    @contextmanager
    def join(self):
        share = self.add()
        try:
            yield share
        finally:
            self.remove(share)

    def fair(self):
        with self._lock:
            return self.limit / max(1, len(self._shares))

    def rate(self, share):
        with self._lock:
            now = time.monotonic()
            if not self.limit:
                return 0
            if now - self._planned_at >= PLAN_EVERY or not self._planned_at:
                self._planned_at = now
                self._plan(now)
            return share.planned

    def _plan(self, now):
        wants = []
        for s in self._shares:
            speed = 0 if s.speed is not None and now - s.seen > 5 else s.speed
            # One that uses (almost) all it's given would take more.
            hungry = speed is None or speed >= 0.85 * s.planned
            wants.append((float("inf") if hungry else speed * 1.25 + SPARE, s))
        left, waiting = self.limit, len(wants)
        for want, s in sorted(wants, key=lambda w: w[0]):
            s.planned = min(want, left / waiting)
            left -= s.planned
            waiting -= 1
        for _, s in wants:  # nobody wants it all: let any of them grow
            s.planned += left / len(wants)


limiter = Limiter()
