"""Bounded same-source recovery for Stalker MPEG-TS inputs."""

import time
from collections import OrderedDict

from apps.proxy.ts_psi import TS_PACKET_SIZE

from ..relay import VideoReplayProbe, pcr_gap_seconds


class StalkerRecovery:
    """Track new video across connections without retaining the video itself."""

    MAX_RETRIES = 2
    RECOVERY_SECONDS = 20.0
    HISTORY_SIZE = 8192

    def __init__(self):
        self._recent = OrderedDict()
        self.clear_budget()
        self.opened()

    def clear_budget(self):
        self.deadline = None
        self._playable_until = 0.0

    def opened(self):
        # Preserve fingerprints and the deadline across same-stream retries.
        self._probe = VideoReplayProbe()
        self._edge = None
        self.seconds = 0.0

    @property
    def established(self):
        return bool(self._recent)

    def failed(self):
        if not self.established:
            return
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + self.RECOVERY_SECONDS
        else:
            # Spend only the pause that actually elapsed. An early EOF must
            # not turn unplayed media into extra time for the portal call.
            self.deadline -= max(0.0, self._playable_until - now)
        self._playable_until = 0.0

    def remaining(self):
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - max(time.monotonic(), self._playable_until))

    def feed(self, packets):
        """Consume packet-aligned reads. A PES may span several socket reads."""
        before = self.seconds
        probe = self._probe
        for pos in range(0, len(packets) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
            sample = probe.timed_video_sample(packets, pos)
            if sample is not None:
                self._picture(*sample)

        fresh = self.seconds - before
        if self.deadline is not None and fresh > 0:
            now = time.monotonic()
            if now < self.deadline:
                # A burst can cover a later quiet period. Advance both clocks
                # equally so the remaining retry budget can never increase.
                self._playable_until = max(self._playable_until, now) + fresh
                self.deadline += fresh

    def _picture(self, fingerprint, pts):
        # Do not credit repeated footage, even if its timestamps were rewritten.
        if fingerprint in self._recent:
            self._recent.move_to_end(fingerprint)
            self._edge = None
            return
        self._recent[fingerprint] = None
        if len(self._recent) > self.HISTORY_SIZE:
            self._recent.popitem(last=False)
        if self._edge is not None:
            delta = pcr_gap_seconds(pts, self._edge)
            if -1.0 < delta <= 0:
                return  # Reordered pictures do not pull the clock backwards.
            if 0 < delta <= 0.5:
                self.seconds += delta
        self._edge = pts
