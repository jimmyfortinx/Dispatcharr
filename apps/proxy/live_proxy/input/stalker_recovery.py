"""Bounded same-source recovery for Stalker MPEG-TS inputs."""

import time
from collections import OrderedDict, deque

from apps.proxy.ts_psi import TS_PACKET_SIZE, TS_SYNC_BYTE, find_ts_sync

from ..relay import VideoReplayProbe, pcr_gap_seconds

_TWO_SYNC_BYTES = bytes((TS_SYNC_BYTE, TS_SYNC_BYTE))


class StalkerRecovery:
    """Track new video across connections without retaining the video itself."""

    MAX_RETRIES = 3
    RECOVERY_SECONDS = 20.0
    MAX_RECOVERY_SECONDS = 45.0
    SWITCH_MARGIN = 10.0
    HISTORY_SIZE = 8192
    SILENCE_SECONDS = 5.0
    GAP_MARGIN_SECONDS = 1.5

    def __init__(self):
        self._recent = OrderedDict()
        self._burst_gaps = deque(maxlen=8)
        self.silence_seconds = self.SILENCE_SECONDS
        self.clear_budget()
        self.opened()

    def clear_budget(self):
        self.deadline = None
        self._hard_stop = None
        self._reserve_until = None
        self._extra_attempt = False
        self._playable_until = 0.0

    def opened(self):
        # Preserve fingerprints and the deadline across same-stream retries.
        self._probe = VideoReplayProbe()
        self._edge = None
        self._last_packet_at = None
        self._tail = b""
        self._synced = False
        self.seconds = 0.0

    @property
    def established(self):
        return bool(self._recent)

    def failed(self):
        if not self._synced and self._tail[::TS_PACKET_SIZE] == _TWO_SYNC_BYTES:
            # The connection ended after two aligned packets. A third sync byte
            # will not come, so there is no other boundary to wait for.
            self._synced = True
            self._read_packets(b"")
        if not self.established:
            return
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + self.RECOVERY_SECONDS
            self._hard_stop = now + self.MAX_RECOVERY_SECONDS
        else:
            # Spend only the pause that actually elapsed. An early EOF must
            # not turn unplayed media into extra time for the portal call.
            self.deadline -= max(0.0, self._playable_until - now)
        self._playable_until = 0.0

    def set_reserve(self, seconds, attempt):
        """An estimate may extend normal recovery, never shorten its first three tries."""
        self._extra_attempt = attempt > self.MAX_RETRIES
        self._reserve_until = None
        if seconds is not None and seconds > self.SWITCH_MARGIN:
            self._reserve_until = time.monotonic() + seconds - self.SWITCH_MARGIN

    @property
    def retry_limit(self):
        return self.MAX_RETRIES + int(self._reserve_until is not None)

    @property
    def read_deadline(self):
        if self.deadline is None:
            return None
        # Do not add input video time to a reserve already measured at output.
        base = 0.0 if self._extra_attempt else self.deadline
        return min(self._hard_stop, max(base, self._reserve_until or 0.0))

    def remaining(self):
        if self.deadline is None:
            return None
        return max(0.0, self.read_deadline - max(time.monotonic(), self._playable_until))

    def feed(self, data):
        """Consume one socket read. Packets and PES may span several reads."""
        now = time.monotonic()
        # Only learn pauses that ended with data on the very same socket.
        # Keep the cadence across opens, but exclude time spent reconnecting.
        if self._last_packet_at is not None:
            gap = now - self._last_packet_at
            if gap >= 1.0:
                self._burst_gaps.append(gap)
                self.silence_seconds = max(
                    self.SILENCE_SECONDS, max(self._burst_gaps) + self.GAP_MARGIN_SECONDS
                )
        self._last_packet_at = now
        before = self.seconds
        self._read_packets(data)

        fresh = self.seconds - before
        if self.deadline is not None and fresh > 0 and now < self.read_deadline:
            # A burst can cover a later quiet period. Advance both clocks
            # equally so the remaining retry budget can never increase.
            self._playable_until = max(self._playable_until, now) + fresh
            self.deadline += fresh

    def _read_packets(self, data):
        """Sample every whole packet and keep the incomplete one for the next read.

        The buffer cuts 188-byte blocks from the first byte received. After a
        text preamble or a partial first packet, every block of the connection
        is off the real packet boundary.
        """
        if self._tail:
            data = self._tail + data
        probe = self._probe
        pos = 0
        while pos + TS_PACKET_SIZE <= len(data):
            if not self._synced:
                skip = find_ts_sync(data[pos:])
                if skip < 0:
                    # A boundary needs three sync bytes, so it can still start
                    # in the last two packet lengths.
                    pos = max(pos, len(data) - 2 * TS_PACKET_SIZE)
                    break
                pos += skip
                self._synced = True
            # Off the boundary, this drops the unfinished PES sample.
            sample = probe.timed_video_sample(data, pos)
            if data[pos] != TS_SYNC_BYTE:
                self._synced = False
                continue
            if sample is not None:
                self._picture(*sample)
            pos += TS_PACKET_SIZE
        self._tail = data[pos:]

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
