"""Remove confirmed repeats at keyframe boundaries on reconnect or failover."""

import time
from collections import deque

from ...relay import VideoReplayProbe, pcr_gap_seconds
from ...utils import get_logger

logger = get_logger()


class HLSReplayGuard:
    """Compare published fingerprints and at most one unpublished reconnect tail."""

    # Allow extra time only while verified repeats are catching up fast.
    # Never block the segmenter while waiting for a match.
    INITIAL_TRIM_SECONDS = 3.0
    MAX_TRIM_SECONDS = 8.0
    MIN_CATCHUP_RATE = 2.0
    TAIL_WAIT_SECONDS = 2.0
    # A different feed can be offset by seconds. Avoid matching older clips
    # (e.g. repeated ads) and require one clock offset across all groups.
    SWITCH_HISTORY_SECONDS = 15.0
    SWITCH_DRIFT_SECONDS = 0.05

    def __init__(self, channel_id):
        self.channel_id = channel_id
        self._history = deque(maxlen=4096)
        self._confirmed_join = False
        self._previous = ()
        self._provider_switch = False
        self._switch_offset = None
        self._next = None
        self._started = 0.0
        self._trimmed = 0.0

        self._tail = None
        self._tail_start = None

    def published(self, segment):
        if segment.discontinuity or self._confirmed_join:
            if not (segment.discontinuity and self._confirmed_join):
                self._history.clear()
            self._confirmed_join = False
            self._previous = ()
        if segment.video_pid is not None:
            self._history.extend(
                VideoReplayProbe.video_samples(
                    memoryview(segment.data)[segment.media_offset :], segment.video_pid
                )
            )

    def boundary(self, reconnect, tail=None, *, provider_switch=False):
        self._provider_switch = provider_switch
        self._switch_offset = None
        self._tail = tail
        self._tail_start = None
        if tail is not None:
            self.published(tail)
            offset, _ = tail.last_group
            group = VideoReplayProbe.video_samples(memoryview(tail.data)[offset:], tail.video_pid)
            if 3 <= len(group) <= len(self._history):
                self._tail_start = len(self._history) - len(group)
        # Ownership changes and skips must never authorize trimming.
        self._previous = tuple(self._history) if reconnect or provider_switch else ()
        self._history.clear()
        self._confirmed_join = False
        self._next = None
        self._started = time.monotonic()
        self._trimmed = 0.0

    def take_tail(self, force=False):
        """Release the old segment once the comparison ends or input stalls."""
        if self._tail is None:
            return None
        if (not force and self._previous and self._tail_start is not None
                and time.monotonic() - self._started < self.TAIL_WAIT_SECONDS):
            return None
        tail, self._tail = self._tail, None
        self._tail_start = None
        return tail

    def _carry_history(self, end, offset):
        # A second burst can reach past the preceding reconnect. Only carry
        # an unbroken, verified join. Translate old PTS into the new clock so
        # the age and timing checks still work after a provider clock reset.
        self._history.extend(
            (sample[0], sample[1] + offset) if sample is not None else None
            for sample in self._previous[:end]
        )
        self._confirmed_join = True

    def _replace_partial_group(self, samples, elapsed):
        # The first new pictures still depend on their keyframe. Keep the
        # entire resumed group and remove only its unpublished old copy.
        if self._tail is None or self._tail_start is None or elapsed >= self.TAIL_WAIT_SECONDS:
            return False
        overlap = len(self._previous) - self._tail_start
        if self._previous[-1] is None:
            overlap -= 1  # The disconnect interrupted the last PES.
        if not 3 <= overlap < len(samples) or self._match(samples[:overlap]) != self._tail_start:
            return False
        self._carry_history(self._tail_start, samples[0][1] - self._previous[self._tail_start][1])
        offset, duration = self._tail.last_group
        if duration == 0:
            self._tail = None
        else:
            self._tail.data = self._tail.data[:offset]
            self._tail.duration = duration
        logger.info(
            "[HLS:%s] Replaced unpublished partial group after reconnect (%d matched pictures)",
            self.channel_id, overlap,
        )
        return True

    def drop_group(self, data, pid, duration):
        """Reject only a complete group ending immediately before a new keyframe."""
        if not self._previous:
            return False
        transition = "provider switch" if self._provider_switch else "reconnect"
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
                "[HLS:%s] Replay check after %s stopped (timing limit, %.3fs trimmed in %.3fs)",
                self.channel_id, transition,
                self._trimmed,
                elapsed,
            )
            self._previous = ()
            return False
        samples = VideoReplayProbe.video_samples(data, pid)
        start = self._match(samples)
        if start is None:
            if self._provider_switch or not self._replace_partial_group(samples, elapsed):
                logger.info(
                    "[HLS:%s] Keeping video after %s (no conclusive match, %d samples)",
                    self.channel_id, transition,
                    len(samples),
                )
            # Never resume trimming later in a programme after new material.
            self._previous = ()
            return False
        self._next = start + len(samples)
        offset = samples[0][1] - self._previous[start][1]
        if self._provider_switch and self._switch_offset is None:
            self._switch_offset = offset
        if self._next == len(self._previous):
            if not self._provider_switch:
                self._carry_history(self._next, offset)
            self._previous = ()
        self._trimmed += duration
        logger.info(
            "[HLS:%s] Dropped %.3fs of matched video after %s (%d samples)",
            self.channel_id,
            duration,
            transition,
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
        max_age = self.SWITCH_HISTORY_SECONDS if self._provider_switch else VideoReplayProbe.HISTORY_SECONDS
        if not 0 < age <= max_age:
            return None
        offset = self._switch_offset if self._switch_offset is not None else samples[0][1] - old_start
        tolerance = self.SWITCH_DRIFT_SECONDS if self._provider_switch else 0.5
        for old, new in zip(previous[found : found + len(samples)], samples):
            if old is None or old[0] != new[0]:
                return None
            if abs(pcr_gap_seconds(new[1], old[1] + offset)) > tolerance:
                return None
        return found
