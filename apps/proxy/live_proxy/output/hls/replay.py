"""Remove confirmed repeats at keyframe boundaries on a same-source reconnect."""

import time
from collections import deque

from ...relay import VideoReplayProbe, pcr_gap_seconds
from ...utils import get_logger

logger = get_logger()


class HLSReplayGuard:
    """Keep only payload fingerprints for published video, never another TS buffer."""

    # Allow extra time only while verified repeats are catching up fast.
    # Never sleep or buffer additional video to wait for a match.
    INITIAL_TRIM_SECONDS = 3.0
    MAX_TRIM_SECONDS = 8.0
    MIN_CATCHUP_RATE = 2.0

    def __init__(self, channel_id):
        self.channel_id = channel_id
        self._history = deque(maxlen=4096)
        self._previous = ()
        self._next = None
        self._started = 0.0
        self._trimmed = 0.0

    def published(self, segment):
        if segment.discontinuity:
            self._history.clear()
            self._previous = ()
        if segment.video_pid is not None:
            self._history.extend(
                VideoReplayProbe.video_samples(
                    memoryview(segment.data)[segment.media_offset :], segment.video_pid
                )
            )

    def boundary(self, reconnect):
        # No comparison across provider changes, ownership changes or skips.
        self._previous = tuple(self._history) if reconnect else ()
        self._history.clear()
        self._next = None
        self._started = time.monotonic()
        self._trimmed = 0.0

    def drop_group(self, data, pid, duration):
        """Reject only a complete group ending immediately before a new keyframe."""
        if not self._previous:
            return False
        elapsed = time.monotonic() - self._started
        if (
            not 0 < duration <= VideoReplayProbe.HISTORY_SECONDS
            or elapsed >= self.MAX_TRIM_SECONDS
            or (
                elapsed >= self.INITIAL_TRIM_SECONDS
                and self._trimmed < self.MIN_CATCHUP_RATE * elapsed
            )
        ):
            logger.info(
                "[HLS:%s] Reconnect replay check stopped (timing limit, %.3fs trimmed in %.3fs)",
                self.channel_id,
                self._trimmed,
                elapsed,
            )
            self._previous = ()
            return False
        samples = VideoReplayProbe.video_samples(data, pid)
        start = self._match(samples)
        if start is None:
            logger.info(
                "[HLS:%s] Keeping video after reconnect (no conclusive match, %d samples)",
                self.channel_id,
                len(samples),
            )
            # Never resume trimming later in a programme after new material.
            self._previous = ()
            return False
        self._next = start + len(samples)
        self._trimmed += duration
        logger.info(
            "[HLS:%s] Dropped %.3fs of matched video after reconnect (%d samples)",
            self.channel_id,
            duration,
            len(samples),
        )
        return True

    def _match(self, samples):
        # Relay's three distinct, unambiguous samples identify a position.
        # For HLS also verify every sampled picture up to the next keyframe.
        previous = self._previous
        if len(samples) < 3 or None in samples:
            return None
        first = tuple(item[0] for item in samples[:3])
        if len(set(first)) < 3:
            return None
        found = None
        for i, item in enumerate(previous):
            if item is None or item[0] != first[0]:
                continue
            group = previous[i : i + 3]
            if tuple(s[0] for s in group if s) == first:
                if found is not None:
                    return None
                found = i
        if found is None or (self._next is not None and found != self._next):
            return None
        if found + len(samples) > len(previous):
            return None
        old_start = previous[found][1]
        # A disconnect may have interrupted the very last PES. A hole
        # inside the matched group is still disqualifying.
        last = next(item for item in reversed(previous) if item is not None)
        age = pcr_gap_seconds(last[1], old_start)
        if not 0 < age <= VideoReplayProbe.HISTORY_SECONDS:
            return None
        for old, new in zip(previous[found : found + len(samples)], samples):
            if old is None or old[0] != new[0]:
                return None
            drift = pcr_gap_seconds(old[1], old_start) - pcr_gap_seconds(
                new[1], samples[0][1]
            )
            if abs(drift) > 0.5:
                return None
        return found
