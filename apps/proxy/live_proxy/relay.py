"""Relay profile: one upstream connection per viewer, without transcoding.

Dispatcharr opens the provider connection itself, so the bytes leave through
its network (and its VPN), then hands them to the player. There is no
shared buffer and no pacing: the player sees the provider's own burst and does
its own buffering, like in Redirect mode. The request carries the player's
User-Agent, like a Redirect player's own request would.

Dispatcharr still watches the bytes on the way:

- no byte from upstream for ``RELAY_NO_DATA_SECONDS`` (or the account's value in
  ``RELAY_NO_DATA_SECONDS_BY_ACCOUNT``): a stall. The same stream is reopened
  first, since a fresh connection often comes back at once; a second stall on it
  within ``RELAY_STALL_RETRY_WINDOW_SECONDS`` makes it dead. A shorter pause
  followed by data on the same connection is logged with its length.
- a new connection to the same stream starts with a burst from some seconds
  back: the part before the last clock sent is dropped
  (``RELAY_TRIM_REWIND``), for at most ``RELAY_TRIM_MAX_SECONDS``, so the
  picture does not jump back.
- when the source changes clocks, Relay shifts the outgoing PCR, PTS and DTS
  together so the player's timeline continues across the reconnect.
- matching video payloads on either side of a reconnect estimate how much
  content was replayed, including across different clocks. For the same
  stream, the replay is cut if the burst reaches the matching position within
  the same trim budget.
- bytes arrive but the MPEG-TS clock (PCR) stops for ``RELAY_CLOCK_FROZEN_SECONDS``: dead
- media time grows slower than wall time over ``RELAY_SLOW_WINDOW_SECONDS``: logged only

The player's connection stays open through every upstream problem. While no
data is ready (opening, a stall, a reconnect) the player gets MPEG-TS null
packets every ``RELAY_KEEPALIVE_SECONDS``, so it does not time out. When the
provider ends the connection, Dispatcharr reopens the same stream with a fresh
link; a dead stream is marked (tried last for ``RELAY_DEAD_STREAM_TTL``) and the
next stream is opened. A stream that keeps closing after short sessions is
treated as dead. The player's connection only ends when the player leaves, when
it is stopped, or after ``RELAY_GIVE_UP_SECONDS`` without any data.

Data is cut on TS packet boundaries so null packets can go
between two packets without breaking the stream.
"""

import inspect
import time
from collections import deque
from dataclasses import dataclass
from hashlib import blake2s
from typing import Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ReadTimeoutError

from apps.m3u.connection_pool import release_profile_slot, reserve_profile_slot
from apps.m3u.models import M3UAccount

from .config_helper import ConfigHelper
from .utils import get_logger

logger = get_logger()

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
PCR_HZ = 90000
PCR_WRAP = 1 << 33
# A forward PCR jump larger than this is a discontinuity, not playback.
PCR_MAX_STEP_SECONDS = 10

CLIENT_KEY_PREFIX = "relay:client:"
CLIENT_KEY_TTL = 30
HEARTBEAT_SECONDS = 2.0
STOP_KEY_TTL = 60

NULL_PACKET = bytes([TS_SYNC_BYTE, 0x1F, 0xFF, 0x10]) + b"\xff" * (TS_PACKET_SIZE - 4)
KEEPALIVE_CHUNK = NULL_PACKET * 7

DEAD_NO_DATA = "no_data"
DEAD_CLOCK_FROZEN = "clock_frozen"

HLS_CONTENT_TYPES = ("mpegurl",)


def client_key(client_id):
    return f"{CLIENT_KEY_PREFIX}{client_id}"


def stop_key(client_id):
    return f"relay:stop:{client_id}"


def dead_stream_key(stream_id):
    return f"relay:dead_stream:{stream_id}"


def request_stop(redis_client, client_id):
    """Ask a relay connection to end (user stream limits, Stats page)."""
    redis_client.set(stop_key(client_id), "1", ex=STOP_KEY_TTL)


def is_relay_client(redis_client, client_id):
    return bool(client_id) and bool(redis_client.exists(client_key(client_id)))


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


_STATS_FIELDS = (
    "channel_id", "stream_id", "m3u_profile_id", "connected_at",
    "ip_address", "user_agent", "user_id", "bytes", "vpn_profile_id",
)


def _relay_clients(redis_client):
    """(client_id, fields) for every registered relay viewer."""
    for key in redis_client.scan_iter(match=f"{CLIENT_KEY_PREFIX}*", count=1000):
        key = _text(key)
        fields = redis_client.hmget(key, *_STATS_FIELDS)
        yield key[len(CLIENT_KEY_PREFIX):], dict(zip(_STATS_FIELDS, map(_text, fields)))


def stop_channel_clients(redis_client, channel_id):
    """Ask every relay viewer of a channel to end. Returns how many were asked."""
    asked = 0
    for client_id, fields in _relay_clients(redis_client):
        if fields["channel_id"] == str(channel_id):
            request_stop(redis_client, client_id)
            asked += 1
    return asked


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_relay_profile_id = None


def relay_profile_id():
    global _relay_profile_id
    if _relay_profile_id is None:
        from core.models import RELAY_PROFILE_NAME, StreamProfile

        _relay_profile_id = (
            StreamProfile.objects.filter(locked=True, name=RELAY_PROFILE_NAME)
            .values_list("id", flat=True)
            .first()
        )
    return _relay_profile_id


def relay_channel_stats(redis_client, now: Callable[[], float] = time.time):
    """Stats page entries for relay viewers, one per channel, live-proxy shaped."""
    groups = {}
    for client_id, fields in _relay_clients(redis_client):
        channel_id = fields["channel_id"]
        if not channel_id:
            continue
        groups.setdefault(channel_id, []).append((client_id, fields))

    try:
        profile_id = relay_profile_id()
    except Exception as e:
        logger.debug(f"Relay profile lookup failed: {e}")
        profile_id = None

    current = now()
    entries = []
    for channel_id, members in groups.items():
        clients = []
        for client_id, fields in members:
            client = {
                "client_id": client_id,
                "user_agent": fields["user_agent"] or None,
                "output_format": "mpegts",
                "output_profile_id": None,
                "relay": True,
            }
            if fields["ip_address"]:
                client["ip_address"] = fields["ip_address"]
            connected_at = _to_float(fields["connected_at"])
            if connected_at:
                client["connected_at"] = connected_at
            if fields["user_id"]:
                client["user_id"] = fields["user_id"]
            clients.append((client, fields))
        clients.sort(key=lambda item: item[0].get("connected_at") or 0)

        started_at = clients[0][0].get("connected_at")
        newest = clients[-1][1]
        uptime = current - started_at if started_at else 0
        total_bytes = sum(_to_int(fields["bytes"]) or 0 for _, fields in clients)
        entry = {
            "channel_id": channel_id,
            "state": "active",
            "url": "",
            "stream_profile": newest["vpn_profile_id"] or (str(profile_id) if profile_id else ""),
            "owner": None,
            "buffer_index": 0,
            "client_count": len(clients),
            "uptime": uptime,
            "started_at": started_at,
            "total_bytes": total_bytes,
            "clients": [client for client, _ in clients],
            "relay": True,
        }
        for key, value in (
            ("stream_id", newest["stream_id"]),
            ("m3u_profile_id", newest["m3u_profile_id"]),
        ):
            value = _to_int(value)
            if value is not None:
                entry[key] = value
        if uptime > 0:
            kbps = total_bytes * 8 / uptime / 1000
            entry["avg_bitrate_kbps"] = kbps
            entry["avg_bitrate"] = (
                f"{kbps / 1000:.2f} Mbps" if kbps > 1000 else f"{kbps:.2f} Kbps"
            )
        entries.append(entry)
    return entries


def merge_relay_stats(live_channels, relay_entries):
    """Add relay entries to the live list; a channel in both gets one card."""
    by_id = {entry.get("channel_id"): entry for entry in live_channels}
    for relay_entry in relay_entries:
        live = by_id.get(relay_entry["channel_id"])
        if live is None:
            live_channels.append(relay_entry)
            continue
        live["clients"] = list(live.get("clients") or []) + relay_entry["clients"]
        live["client_count"] = (live.get("client_count") or 0) + relay_entry["client_count"]
    return live_channels


# --- MPEG-TS clock -----------------------------------------------------------


def read_pcr(packet, offset=0):
    """33-bit PCR base of the TS packet at ``offset``, or None when it has none."""
    if packet[offset] != TS_SYNC_BYTE:
        return None
    if not (packet[offset + 3] & 0x20):  # no adaptation field
        return None
    if packet[offset + 4] < 7:  # adaptation field too short for a PCR
        return None
    if not (packet[offset + 5] & 0x10):  # PCR flag
        return None
    b = packet[offset + 6:offset + 11]
    return (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)


def find_ts_alignment(data):
    """Offset of the first packet whose next two packets also start with 0x47."""
    last = len(data) - 2 * TS_PACKET_SIZE
    for i in range(0, min(TS_PACKET_SIZE, max(0, last))):
        if (
            data[i] == TS_SYNC_BYTE
            and data[i + TS_PACKET_SIZE] == TS_SYNC_BYTE
            and data[i + 2 * TS_PACKET_SIZE] == TS_SYNC_BYTE
        ):
            return i
    return -1


def find_first_pcr(data):
    """First PCR in ``data``. Returns (is_ts, pcr); pcr is None when none is found."""
    start = find_ts_alignment(data)
    if start < 0:
        return False, None
    for offset in range(start, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if data[offset] != TS_SYNC_BYTE:
            # Lost alignment inside the read: try again from here.
            rest = find_ts_alignment(data[offset:])
            if rest < 0:
                return True, None
            return True, find_first_pcr(data[offset + rest:])[1]
        pcr = read_pcr(data, offset)
        if pcr is not None:
            return True, pcr
    return True, None


class TsAligner:
    """Hand out whole TS packets only, so null packets can be put between them.

    Bytes are not changed; a partial packet waits for the rest. Bytes before
    the first sync of a connection are dropped. A stream that does not look
    like TS is passed through as is, and then no null packet is ever added.
    """

    PROBE_BYTES = 64 * 1024

    def __init__(self):
        self.is_ts = None
        self._rest = b""

    @property
    def keepalive_allowed(self):
        return self.is_ts is not False

    def new_upstream(self):
        self._rest = b""
        self.is_ts = None

    def feed(self, data):
        if self.is_ts is False:
            return data
        buf = self._rest + data if self._rest else data
        if self.is_ts is None or buf[:1] != bytes([TS_SYNC_BYTE]):
            start = find_ts_alignment(buf)
            if start < 0:
                if len(buf) >= self.PROBE_BYTES:
                    # Not TS (or sync lost for good): plain pass-through from now on.
                    self.is_ts = False
                    self._rest = b""
                    return buf
                self._rest = buf
                return b""
            self.is_ts = True
            buf = buf[start:]
        cut = len(buf) - len(buf) % TS_PACKET_SIZE
        self._rest = buf[cut:]
        return buf[:cut]


def pcr_gap_seconds(pcr, reference):
    """Signed seconds from ``reference`` to ``pcr``, across a 33-bit wrap."""
    half = PCR_WRAP // 2
    return (((pcr - reference + half) % PCR_WRAP) - half) / PCR_HZ


class VideoReplayProbe:
    """Compare video payloads sent before and after a reconnect."""

    HISTORY_SECONDS = 90
    PROBE_SECONDS = 8
    PROBE_BYTES = 8 * 1024 * 1024
    SAMPLE_BYTES = 256

    def __init__(self):
        self._old_sequences = None
        self._old_edge = None
        self._reset_source()

    def _reset_source(self):
        self._history = deque(maxlen=4096)
        self._sequence = deque(maxlen=3)
        self._first_pcr = self._pcr = None
        self._video_pid = self._sample_pcr = self._counter = None
        self._sample = bytearray()
        self._bytes = 0
        self.replay_target = None

    def take_comparison(self):
        """Move the previous history to a separate probe for held packets."""
        if not self._old_sequences:
            return None
        probe = VideoReplayProbe()
        probe._old_sequences, self._old_sequences = self._old_sequences, None
        probe._old_edge = self._old_edge
        return probe

    def reconnect(self):
        # Repeated sequences in the old video give an ambiguous match.
        self._old_sequences = {}
        self._old_edge = self._pcr
        recent = deque(maxlen=3)
        for fingerprint, pcr in self._history:
            if not 0 <= pcr_gap_seconds(self._old_edge, pcr) <= self.HISTORY_SECONDS:
                continue
            recent.append((fingerprint, pcr))
            if len(recent) == recent.maxlen:
                key = tuple(sample for sample, _ in recent)
                if len(set(key)) == len(key):
                    self._old_sequences[key] = (
                        None if key in self._old_sequences else (recent[0][1], pcr)
                    )
        self._reset_source()

    def finish(self):
        """Return the outstanding probe result when the source ends."""
        if self._old_sequences is None:
            return None
        message = (
            "no matching sequence in the reconnect sample"
            if self._old_sequences else "insufficient video samples before reconnect"
        )
        self._old_sequences = None
        return message

    def feed(self, data):
        """Sample complete TS packets without holding or changing outgoing data."""
        result = None
        self._bytes += len(data)
        for start in range(0, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
            if data[start] != TS_SYNC_BYTE:
                self._sample_pcr = None
                continue
            pcr = read_pcr(data, start)
            if pcr is not None:
                self._pcr = pcr
                if self._first_pcr is None:
                    self._first_pcr = pcr
                if self._old_sequences is not None and (
                    pcr_gap_seconds(pcr, self._first_pcr) >= self.PROBE_SECONDS
                ):
                    result = self.finish()
            fingerprint = self._sample_video(data, start)
            if fingerprint is not None:
                self._history.append(fingerprint)
                if self._old_sequences:
                    self._sequence.append(fingerprint)
                    result = self._match_sequence() or result
        if self._bytes >= self.PROBE_BYTES:
            result = self.finish() or result
        return result

    @classmethod
    def video_samples(cls, data, video_pid):
        """HLS already knows the video PID. Use its PES timestamps as the
        clock because the segment's first PCR can precede its first keyframe.
        Keep a gap for any incomplete sample so a partial match cannot trim it.
        """
        probe = cls()
        samples = []
        for start in range(0, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
            if ((data[start + 1] & 0x1F) << 8 | data[start + 2]) != video_pid:
                continue
            if data[start + 1] & 0x40:
                samples.append(None)
            sample = probe.timed_video_sample(data, start)
            if sample is not None:
                samples[-1] = sample
        return samples

    def timed_video_sample(self, data, start):
        """Follow a video PES across packet batches, using PTS instead of PCR."""
        if data[start] != TS_SYNC_BYTE:
            self._pcr = None
            return None
        if data[start + 1] & 0x40:
            from .ts_clock import extract_pts

            pid = ((data[start + 1] & 0x1F) << 8) | data[start + 2]
            if self._video_pid is not None and pid != self._video_pid:
                return None
            pts = extract_pts(data[start:start + TS_PACKET_SIZE])
            self._pcr = round(pts * PCR_HZ) if pts is not None else None
        if self._pcr is None:
            return None
        sample = self._sample_video(data, start)
        if sample is not None:
            self._pcr = None
        return sample

    def _sample_video(self, data, start):
        flags = data[start + 3]
        if flags & 0xD0 != 0x10 or data[start + 1] & 0x80:
            return None
        pid = ((data[start + 1] & 0x1F) << 8) | data[start + 2]
        if self._video_pid is not None and pid != self._video_pid:
            return None
        offset = start + 4
        end = start + TS_PACKET_SIZE
        if flags & 0x20:
            offset += 1 + data[offset]
        if offset >= end:
            return None
        counter = flags & 0x0F
        if data[start + 1] & 0x40:
            self._sample_pcr = None
            if (
                self._pcr is None or end - offset < 4
                or data[offset:offset + 3] != b"\x00\x00\x01"
                or not 0xE0 <= data[offset + 3] <= 0xEF
            ):
                return None
            self._video_pid = pid
            self._sample_pcr = self._pcr
            self._sample.clear()
        elif self._sample_pcr is None or counter != (self._counter + 1) % 16:
            self._sample_pcr = None
            return None
        self._counter = counter
        self._sample.extend(data[offset:end])
        if len(self._sample) < 9:
            return None
        payload = 9 + self._sample[8]
        if len(self._sample) < payload + self.SAMPLE_BYTES:
            return None
        sample = self._sample[payload:payload + self.SAMPLE_BYTES]
        pcr, self._sample_pcr = self._sample_pcr, None
        return blake2s(sample, digest_size=16).digest(), pcr

    def _match_sequence(self):
        if len(self._sequence) < self._sequence.maxlen:
            return None
        key = tuple(sample for sample, _ in self._sequence)
        match = self._old_sequences.get(key)
        if match is None:
            return None
        old_first, old_last = match
        new_first, new_last = self._sequence[0][1], self._sequence[-1][1]
        old_span = pcr_gap_seconds(old_last, old_first)
        new_span = pcr_gap_seconds(new_last, new_first)
        if abs(old_span - new_span) > 0.5:
            return None
        rewind = (
            pcr_gap_seconds(self._old_edge, old_first)
            + pcr_gap_seconds(new_first, self._first_pcr)
        )
        if 0 < rewind <= self.HISTORY_SECONDS:
            self.replay_target = (self._first_pcr + round(rewind * PCR_HZ)) % PCR_WRAP
        self._old_sequences = None
        return f"matched 3 video payloads, estimated {max(0, rewind):.1f}s of replay"


class ContentRewindTrimmer:
    """Hold an initial burst until its video matches and it catches up."""

    MAX_PENDING = 32 * 1024 * 1024

    def __init__(self, now):
        self._now = now
        self.deadline = None
        self.result = None
        self.dropped = None
        self._probe = None
        self._pending = bytearray()
        self._scanned = 0
        self._first_pcr = self._last_pcr = None

    def start(self, probe, deadline):
        self._probe = probe
        self.deadline = deadline
        self._scanned = 0
        self._first_pcr = self._last_pcr = None

    def stop(self):
        if self._probe is not None:
            if self._probe.replay_target is not None and self.dropped is None:
                self.result = "replay matched but no safe cut found; forwarding the held burst"
            else:
                self.result = self._probe.finish() or self.result
        data = bytes(self._pending)
        self._pending.clear()
        self.deadline = None
        self._probe = None
        return data

    def feed(self, data):
        if self.deadline is None:
            return data
        if self._now() >= self.deadline or len(self._pending) + len(data) > self.MAX_PENDING:
            return self.stop() + data
        self._pending.extend(data)
        if self._probe.replay_target is None:
            self.result = self._probe.feed(data)
            if self._probe.replay_target is None:
                return self.stop() if self.result else b""

        target = self._probe.replay_target
        for offset in range(self._scanned, len(self._pending), TS_PACKET_SIZE):
            pcr = read_pcr(self._pending, offset)
            if pcr is None:
                continue
            if self._first_pcr is None:
                self._first_pcr = pcr
            if self._last_pcr is not None and not (
                -0.25 <= pcr_gap_seconds(pcr, self._last_pcr) <= PCR_MAX_STEP_SECONDS
            ):
                return self.stop()
            self._last_pcr = pcr
            if pcr_gap_seconds(pcr, target) >= 0:
                if self._now() >= self.deadline:
                    return self.stop()
                self.dropped = (pcr_gap_seconds(pcr, self._first_pcr), offset)
                out = bytes(self._pending[offset:])
                self._pending.clear()
                self.stop()
                return out
        self._scanned = len(self._pending)
        return b""


def _shift_pes_timestamps(header, offset):
    """Shift timestamps in place. Return (header complete, shifted PTS)."""
    if not b"\x00\x00\x01".startswith(header[:3]):
        return True, None
    if len(header) < 9:
        return False, None
    if header[3] in (
        0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF,
    ) or header[6] & 0xC0 != 0x80:
        return True, None
    flags = header[7] >> 6
    fields = {2: ((9, 2),), 3: ((9, 3), (14, 1))}.get(flags)
    if not fields or header[8] < 5 * len(fields):
        return True, None
    if len(header) < 9 + 5 * len(fields):
        return False, None
    for start, prefix in fields:
        a, b, c, d, e = header[start:start + 5]
        if a >> 4 != prefix or not (a & c & e & 1):
            return True, None
    pts = None
    for start, prefix in fields:
        a, b, c, d, e = header[start:start + 5]
        timestamp = ((a & 0x0E) << 29) | (b << 22) | ((c & 0xFE) << 14) | (d << 7) | (e >> 1)
        shifted = (timestamp + offset) % PCR_WRAP
        if pts is None:
            pts = shifted
        header[start:start + 5] = bytes((
            (prefix << 4) | ((shifted >> 29) & 0x0E) | 1,
            (shifted >> 22) & 0xFF,
            ((shifted >> 14) & 0xFE) | 1,
            (shifted >> 7) & 0xFF,
            ((shifted << 1) & 0xFE) | 1,
        ))
    return True, pts


class RelayOutputClock:
    """Keep the player's clock continuous across sources, after rewind trimming.

    The raw PCR stays available for comparison on the next reconnect. The
    output offset is shared by all audio and video timestamps of this source.
    """

    MAX_CLOCK_PROBE = 1024 * 1024
    MAX_SPLIT_HEADER_BUFFER = 64 * 1024
    PES_HEADER_BYTES = 19

    def __init__(self, max_rewind_seconds):
        self.max_rewind_seconds = max_rewind_seconds
        self.last_raw_pcr = None
        self._last_output_pcr = None
        self._latest_pts = None
        self._needs_anchor = False
        self._reference = None
        self._same_stream = False
        self.offset = 0
        self._probe = bytearray()
        self._packets = bytearray()
        self._split_headers = {}
        self._counters = {}
        self._counter_offsets = {}
        self._join_counters = False

    def new_upstream(self, same_stream):
        self._reference, self.last_raw_pcr = self.last_raw_pcr, None
        self._same_stream = same_stream
        self._needs_anchor = self._last_output_pcr is not None
        self._counter_offsets.clear()

    def finish(self):
        """Release bytes still held if the source ends before a header completes."""
        output = bytes(self._probe or self._packets)
        self._probe.clear()
        self._packets.clear()
        self._split_headers.clear()
        return output

    def feed(self, data):
        if self._needs_anchor:
            pcr = next((pcr for start in range(0, len(data), TS_PACKET_SIZE)
                        if (pcr := read_pcr(data, start)) is not None), None)
            if pcr is None:
                self._probe.extend(data)
                if len(self._probe) < self.MAX_CLOCK_PROBE:
                    return b""
                self._needs_anchor = False
                self.offset = 0
                self._latest_pts = None
                self._join_counters = False
                self._counters.clear()
                return self.finish()
            self._needs_anchor = False
            if not (
                self._same_stream and self._reference is not None
                and abs(pcr_gap_seconds(pcr, self._reference)) <= self.max_rewind_seconds
            ):
                anchor = self._last_output_pcr
                if self._latest_pts is not None:
                    lead = pcr_gap_seconds(self._latest_pts, anchor)
                    if 0 < lead <= PCR_MAX_STEP_SECONDS:
                        # The previous source can still have frames queued after its last PCR.
                        anchor = self._latest_pts
                self.offset = (anchor + 1 - pcr) % PCR_WRAP
                self._latest_pts = None
                self._join_counters = True
            if self._probe:
                data = bytes(self._probe) + data
                self._probe.clear()

        return self._shift_packets(data)

    def _shift_packets(self, data):
        packets = self._packets
        start = len(packets)
        packets.extend(data)
        for packet in range(start, len(packets), TS_PACKET_SIZE):
            if packets[packet] != TS_SYNC_BYTE:
                self._split_headers.clear()
                continue
            pcr = read_pcr(packets, packet)
            if pcr is not None:
                shifted = (pcr + self.offset) % PCR_WRAP
                self.last_raw_pcr, self._last_output_pcr = pcr, shifted
                if self.offset:
                    packets[packet + 6:packet + 10] = (shifted >> 1).to_bytes(4, "big")
                    packets[packet + 10] = ((shifted & 1) << 7) | (packets[packet + 10] & 0x7F)
            pid = ((packets[packet + 1] & 0x1F) << 8) | packets[packet + 2]
            if pid == 0x1FFF:
                continue
            flags = packets[packet + 3]
            if flags & 0x10:
                self._shift_payload(packet, pid)
            self._join_packet_counter(packet, pid, flags)
        if self._split_headers:
            first = min(positions[0] for _, positions in self._split_headers.values())
            keep_from = first - first % TS_PACKET_SIZE
            if len(packets) - keep_from < self.MAX_SPLIT_HEADER_BUFFER:
                output = bytes(packets[:keep_from])
                del packets[:keep_from]
                for _, positions in self._split_headers.values():
                    positions[:] = [position - keep_from for position in positions]
                return output
        return self.finish()

    def _join_packet_counter(self, packet, pid, flags):
        """Offset each PID's counter once per source, keeping gaps in that source visible."""
        incoming = flags & 0x0F
        if self._join_counters:
            if pid not in self._counter_offsets:
                last = self._counters.get(pid)
                self._counter_offsets[pid] = 0 if last is None else (
                    last + bool(flags & 0x10) - incoming
                ) % 16
            incoming = (incoming + self._counter_offsets[pid]) % 16
            self._packets[packet + 3] = (flags & 0xF0) | incoming
        self._counters[pid] = incoming

    def _shift_payload(self, packet, pid):
        packets = self._packets
        starts_payload = packets[packet + 1] & 0x40
        flags = packets[packet + 3]
        pending = self._split_headers.pop(pid, None)
        if packets[packet + 1] & 0x80 or flags & 0xC0:
            return
        start = packet + 4
        end = packet + TS_PACKET_SIZE
        if flags & 0x20:
            start += 1 + packets[start]
        if start >= end:
            return
        counter = flags & 0x0F
        if starts_payload:
            if not b"\x00\x00\x01".startswith(packets[start:min(start + 3, end)]):
                return
            if end - start >= self.PES_HEADER_BYTES:
                header = packets[start:start + self.PES_HEADER_BYTES]
                _, pts = _shift_pes_timestamps(header, self.offset)
                self._record_pts(pts)
                if pts is not None and self.offset:
                    packets[start:start + self.PES_HEADER_BYTES] = header
                return
            positions = []
        elif pending is not None and counter == (pending[0] + 1) % 16:
            positions = pending[1]
        else:
            return
        positions.extend(range(start, min(end, start + self.PES_HEADER_BYTES - len(positions))))
        header = bytearray(packets[position] for position in positions)
        complete, pts = _shift_pes_timestamps(header, self.offset)
        if not complete:
            self._split_headers[pid] = counter, positions
            return
        self._record_pts(pts)
        if pts is not None and self.offset:
            for position, value in zip(positions, header):
                packets[position] = value

    def _record_pts(self, pts):
        if pts is not None and (
            self._latest_pts is None or pcr_gap_seconds(pts, self._latest_pts) > 0
        ):
            self._latest_pts = pts


class RewindTrimmer:
    """Drop what the player already got when the same stream comes back.

    A new provider connection starts with a burst from some seconds back. When
    it is the same stream on the same clock, the packets before the last clock
    sent are dropped, so the picture does not jump back. A gap larger than
    ``max_rewind_seconds`` (either way) means another clock: nothing is dropped.
    Feed whole TS packets only.
    """

    # Bytes held while waiting for the first clock of the new connection.
    MAX_PENDING = 1024 * 1024

    def __init__(self, max_rewind_seconds=60, max_trim_seconds=3,
                 now: Callable[[], float] = time.monotonic):
        self.max_rewind_seconds = max_rewind_seconds
        self.max_trim_seconds = max_trim_seconds
        self._now = now
        self._target = None
        self._started = None
        self._pending = b""
        self._seen_clock = False
        self.result = None  # set once per trim: (kind, seconds, dropped bytes)
        self._dropped = 0
        self._rewind = 0.0
        self._last_gap = 0.0

    @property
    def active(self):
        return self._target is not None

    @property
    def deadline(self):
        return self._started + self.max_trim_seconds

    def start(self, target_pcr):
        self._target = target_pcr
        self._started = self._now()
        self._pending = b""
        self._seen_clock = False
        self._dropped = 0
        self._rewind = 0.0
        self._last_gap = 0.0
        self.result = None

    def stop(self):
        """Forget the trim and hand back what was held."""
        held, self._pending = self._pending, b""
        self._target = None
        return held

    def _finish(self, kind, seconds):
        self.result = (kind, seconds, self._dropped)
        self._target = None

    def feed(self, data):
        if self._target is None:
            return data
        if self._now() - self._started > self.max_trim_seconds:
            # The burst is not catching up fast enough: keep the picture moving.
            held = self.stop()
            dropped = self._rewind + self._last_gap if self._seen_clock else 0.0
            self.result = ("timeout", dropped, self._dropped)
            return held + data
        for offset in range(0, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
            pcr = read_pcr(data, offset)
            if pcr is None:
                continue
            gap = pcr_gap_seconds(pcr, self._target)
            first = not self._seen_clock
            self._seen_clock = True
            if first and (gap >= 0 or gap < -self.max_rewind_seconds):
                # Not behind (or another clock): nothing to drop.
                held, self._pending = self._pending, b""
                self._finish("ahead" if 0 <= gap <= self.max_rewind_seconds else "other_clock",
                             gap)
                return held + data
            self._last_gap = gap
            if first:
                self._rewind = -gap
                self._dropped += len(self._pending)
                self._pending = b""
            if gap >= 0:
                self._dropped += offset
                self._finish("trimmed", self._rewind)
                return data[offset:]
        if not self._seen_clock:
            self._pending += data
            if len(self._pending) > self.MAX_PENDING:
                held = self.stop()
                self.result = ("no_clock", 0.0, 0)
                return held
            return b""
        self._dropped += len(data)
        return b""


class RelayHealthMonitor:
    """Watch a pass-through TS stream. Never changes the bytes.

    ``feed`` returns a dead reason, or None. It samples the clock at most every
    ``sample_interval`` seconds, so the cost stays a few packet reads a second.
    A slow stream is reported through ``slow_event`` (logged, not fatal).
    """

    def __init__(
        self,
        clock_frozen_seconds,
        slow_window_seconds,
        slow_ratio,
        sample_interval=0.5,
        now: Callable[[], float] = time.monotonic,
    ):
        self.clock_frozen_seconds = clock_frozen_seconds
        self.slow_window_seconds = slow_window_seconds
        self.slow_ratio = slow_ratio
        self.sample_interval = sample_interval
        self._now = now

        self.bytes = 0
        self.upstream_wait = 0.0
        self.client_wait = 0.0
        self.is_ts = None
        self.media_seconds = 0.0
        self.discontinuities = 0
        self.slow_event = None
        # Seconds the new connection of the same stream started from the last
        # clock seen (negative: it replays time already sent). Set once per reconnect.
        self.restart_offset = None
        self._previous_pcr = None

        self._last_sample = None
        self._last_pcr = None
        self._last_advance = None
        self._samples_since_advance = 0
        self._window = deque()
        self._last_slow_report = None

    def feed(self, data, upstream_wait=0.0, client_wait=0.0):
        self.bytes += len(data)
        self.upstream_wait += upstream_wait
        self.client_wait += client_wait
        now = self._now()
        if self._last_sample is not None and now - self._last_sample < self.sample_interval:
            return None
        self._last_sample = now

        is_ts, pcr = find_first_pcr(data)
        if self.is_ts is None and len(data) >= 3 * TS_PACKET_SIZE:
            self.is_ts = is_ts
        if not self.is_ts:
            return None

        if pcr is None:
            # TS bytes without any clock (for example only null packets).
            return self._check_frozen(now)

        if self._last_pcr is None:
            if self._previous_pcr is not None:
                self.restart_offset = pcr_gap_seconds(pcr, self._previous_pcr)
                self._previous_pcr = None
            self._reset_clock(pcr, now)
            return None

        step = (pcr - self._last_pcr) % PCR_WRAP
        if step == 0:
            return self._check_frozen(now)
        if step > PCR_MAX_STEP_SECONDS * PCR_HZ:
            # Backward (wrapped) or very large jump: a new timeline.
            self.discontinuities += 1
            self._reset_clock(pcr, now)
            return None

        self.media_seconds += step / PCR_HZ
        self._last_pcr = pcr
        self._last_advance = now
        self._samples_since_advance = 0
        self._track_speed(now)
        return None

    @property
    def last_pcr(self):
        """Last clock seen (sampled), or None."""
        return self._last_pcr

    def new_upstream(self, same_stream=False):
        """Forget the clock: the next bytes come from a new provider connection.

        With ``same_stream`` the provider's clock carries on, so the first clock
        of the new connection shows how far back (or ahead) it starts.
        """
        self._previous_pcr = self._last_pcr if same_stream else None
        self.restart_offset = None
        self._last_sample = None
        self._last_pcr = None
        self._last_advance = None
        self._samples_since_advance = 0
        self._window.clear()

    def _reset_clock(self, pcr, now):
        self._last_pcr = pcr
        self._last_advance = now
        self._samples_since_advance = 0
        self._window.clear()
        self._window.append((now, self.media_seconds, self.upstream_wait, self.client_wait))

    def _check_frozen(self, now):
        if self._last_advance is None:
            # Never saw a clock: start counting from the first TS bytes.
            self._last_advance = now
            return None
        self._samples_since_advance += 1
        # A player that pauses reading makes few samples: need several.
        if (
            now - self._last_advance >= self.clock_frozen_seconds
            and self._samples_since_advance >= 3
        ):
            return DEAD_CLOCK_FROZEN
        return None

    def _track_speed(self, now):
        self._window.append((now, self.media_seconds, self.upstream_wait, self.client_wait))
        while len(self._window) > 2 and now - self._window[1][0] >= self.slow_window_seconds:
            self._window.popleft()
        start, media, upstream, client = self._window[0]
        wall = now - start
        if wall < self.slow_window_seconds:
            return
        ratio = (self.media_seconds - media) / wall
        if ratio >= self.slow_ratio:
            return
        if (
            self._last_slow_report is not None
            and now - self._last_slow_report < self.slow_window_seconds
        ):
            return
        self._last_slow_report = now
        self.slow_event = {
            "ratio": ratio,
            "window": wall,
            "upstream_wait": self.upstream_wait - upstream,
            "client_wait": self.client_wait - client,
        }


# --- stream selection ----------------------------------------------------------


@dataclass
class RelayUpstream:
    stream_id: int
    profile_id: int
    url: str
    response: requests.Response
    session: requests.Session
    content_type: str
    no_data_seconds: float = 5


class RelayFallbackToProxy(Exception):
    """The upstream is not a plain byte stream (HLS): use the regular proxy."""


class RelayUnavailable(Exception):
    def __init__(self, message, capacity=False):
        super().__init__(message)
        self.capacity = capacity


def _active_profiles(m3u_account, allowed_m3u_profiles):
    if allowed_m3u_profiles is not None:
        return list(allowed_m3u_profiles.get(m3u_account.id, []))
    profiles = list(m3u_account.profiles.filter(is_active=True))
    default = [p for p in profiles if p.is_default]
    if not default:
        return []
    return default + [p for p in profiles if not p.is_default]


def ordered_candidates(channel, redis_client, allowed_m3u_profiles=None,
                       prefer_stream_id=None):
    """Channel streams in order, the ones marked dead moved to the end.

    ``prefer_stream_id`` goes first when it is not marked dead.
    """
    alive, dead = [], []
    streams = channel.streams.select_related("m3u_account").order_by("channelstream__order")
    for stream in streams:
        account = stream.m3u_account
        if not account or not account.is_active:
            continue
        profiles = _active_profiles(account, allowed_m3u_profiles)
        if not profiles:
            continue
        target = dead if redis_client.exists(dead_stream_key(stream.id)) else alive
        target.append((stream, profiles))
    if prefer_stream_id is not None:
        alive.sort(key=lambda item: item[0].id != prefer_stream_id)
    return alive + dead


def _resolve_url(stream, profile, player_user_agent=None, stalker_client_cache=None):
    """(url, headers) for one stream through one M3U profile.

    ``stalker_client_cache`` keeps the authenticated Stalker client between
    calls, so a reconnect only asks for a new link (no new handshake).
    """
    from .url_utils import (
        _resolve_live_stream_context,
        _resolve_live_stream_url,
        transform_url,
    )

    context = _resolve_live_stream_context(
        stream, stalker_client_cache=stalker_client_cache, allow_malformed_link=True
    )
    account = profile.m3u_account
    if account.account_type == M3UAccount.Types.STALKER:
        url = transform_url(context["url"], profile.search_pattern, profile.replace_pattern)
    else:
        url = _resolve_live_stream_url(stream, account, profile)
    if not url:
        raise ValueError("credential transform did not match")

    headers = dict(context.get("input_headers") or {})
    user_agent = context.get("user_agent") or account.get_user_agent_string()
    if player_user_agent and ConfigHelper.get("RELAY_FORWARD_PLAYER_USER_AGENT", True):
        user_agent = player_user_agent
    if user_agent:
        headers["User-Agent"] = user_agent
    return url, headers


def _is_hls(url, content_type):
    path = urlsplit(url).path.lower()
    return path.endswith(".m3u8") or any(t in content_type for t in HLS_CONTENT_TYPES)


def no_data_seconds_for(account_id):
    """Seconds without a byte before an upstream of this M3U account counts as dead."""
    by_account = ConfigHelper.get("RELAY_NO_DATA_SECONDS_BY_ACCOUNT", {}) or {}
    if account_id in by_account:
        return by_account[account_id]
    return ConfigHelper.get("RELAY_NO_DATA_SECONDS", 5)


def _open_upstream(url, headers, no_data_seconds):
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=0, pool_connections=1, pool_maxsize=1)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    try:
        response = session.get(
            url,
            headers=headers,
            stream=True,
            timeout=(ConfigHelper.get("RELAY_CONNECT_TIMEOUT", 5), no_data_seconds),
        )
    except Exception:
        session.close()
        raise
    return session, response


def mark_dead(redis_client, stream_id, reason, client_id):
    ttl = ConfigHelper.get("RELAY_DEAD_STREAM_TTL", 120)
    try:
        redis_client.set(dead_stream_key(stream_id), reason, ex=ttl)
    except Exception as e:
        logger.debug(f"[{client_id}] Could not mark stream {stream_id} dead: {e}")


def open_relay_upstream(channel, client_id, redis_client, allowed_m3u_profiles=None,
                        now: Callable[[], float] = time.monotonic,
                        prefer_stream_id=None, reconnect=False, player_user_agent=None,
                        stalker_client_cache=None):
    """Reserve a provider slot and open the first stream that answers 200.

    Raises RelayUnavailable when nothing opens, RelayFallbackToProxy when the
    first working stream is HLS. The returned upstream owns one profile slot.

    ``reconnect`` is for a player that is already receiving bytes: it uses the
    reconnect budget and skips HLS streams, which cannot be passed through.
    """
    if reconnect:
        budget = ConfigHelper.get("RELAY_RECONNECT_BUDGET_SECONDS", 15)
    else:
        budget = ConfigHelper.get("RELAY_START_BUDGET_SECONDS", 20)
    started = now()
    capacity_full = False
    last_error = None

    candidates = ordered_candidates(
        channel, redis_client, allowed_m3u_profiles, prefer_stream_id=prefer_stream_id
    )
    for stream, profiles in candidates:
        if now() - started >= budget:
            logger.warning(f"[{client_id}] Relay start budget spent for channel {channel.uuid}")
            break
        profile = None
        for candidate in profiles:
            reserved, _count, _reason = reserve_profile_slot(candidate, redis_client)
            if reserved:
                profile = candidate
                break
            capacity_full = True
        if profile is None:
            continue

        session = None
        attempt_started = now()
        link_seconds = 0.0
        no_data_seconds = no_data_seconds_for(profile.m3u_account_id)
        try:
            url, headers = _resolve_url(
                stream, profile, player_user_agent, stalker_client_cache
            )
            link_seconds = now() - attempt_started
            session, response = _open_upstream(url, headers, no_data_seconds)
            if response.status_code != 200:
                status = response.status_code
                response.close()
                session.close()
                raise RuntimeError(f"HTTP {status}")
            content_type = (response.headers.get("Content-Type") or "").lower()
            if _is_hls(response.url or url, content_type):
                response.close()
                session.close()
                release_profile_slot(profile.id, redis_client)
                if reconnect:
                    logger.info(f"[{client_id}] Relay: stream {stream.id} is HLS, skipped")
                    continue
                logger.info(
                    f"[{client_id}] Relay: stream {stream.id} is HLS, using the regular proxy"
                )
                raise RelayFallbackToProxy()
        except RelayFallbackToProxy:
            raise
        except Exception as e:
            release_profile_slot(profile.id, redis_client)
            last_error = f"stream {stream.id}: {type(e).__name__}"
            logger.warning(
                f"[{client_id}] Relay could not open stream {stream.id} "
                f"(profile {profile.id}) after {now() - attempt_started:.1f}s "
                f"(link {link_seconds:.1f}s): {e}; trying the next stream"
            )
            mark_dead(redis_client, stream.id, "open_failed", client_id)
            continue

        total = now() - attempt_started
        logger.info(
            f"[{client_id}] Relay opened stream {stream.id} (profile {profile.id}) "
            f"for channel {channel.uuid} in {total:.1f}s "
            f"(link {link_seconds:.1f}s, connect {total - link_seconds:.1f}s, "
            f"no-data limit {no_data_seconds:g}s)"
        )
        return RelayUpstream(
            stream_id=stream.id,
            profile_id=profile.id,
            url=url,
            response=response,
            session=session,
            content_type=content_type,
            no_data_seconds=no_data_seconds,
        )

    if capacity_full and last_error is None:
        raise RelayUnavailable(
            "All active M3U profiles have reached maximum connection limits", capacity=True
        )
    raise RelayUnavailable("No stream could be opened for this channel")


# --- pass-through -------------------------------------------------------------


def is_read_timeout(error):
    """True when ``iter_content`` gave up waiting for bytes (not a reset)."""
    if isinstance(error, requests.exceptions.Timeout):
        return True
    return any(isinstance(arg, ReadTimeoutError) for arg in getattr(error, "args", ()))


def _register(redis_client, client_id, channel_id, upstream, user, client_ip, user_agent):
    key = client_key(client_id)
    mapping = {
        "channel_id": str(channel_id),
        "stream_id": str(upstream.stream_id) if upstream else "",
        "m3u_profile_id": str(upstream.profile_id) if upstream else "",
        "connected_at": str(time.time()),
        "ip_address": client_ip or "",
        "user_agent": user_agent or "",
        "user_id": str(user.id) if user is not None and getattr(user, "id", None) else "",
    }
    pipe = redis_client.pipeline()
    pipe.hset(key, mapping=mapping)
    pipe.expire(key, CLIENT_KEY_TTL)
    pipe.execute()


def _update_registration(redis_client, client_id, upstream):
    try:
        redis_client.hset(
            client_key(client_id),
            mapping={
                "stream_id": str(upstream.stream_id),
                "m3u_profile_id": str(upstream.profile_id),
            },
        )
    except Exception as e:
        logger.debug(f"[{client_id}] Relay could not update registration: {e}")


def _chunks(upstream):
    return upstream.response.iter_content(
        chunk_size=ConfigHelper.get("RELAY_READ_SIZE", 64 * 1024)
    )


_END = object()


def _next_chunk(chunks):
    # StopIteration cannot cross a generator boundary (PEP 479): use a marker.
    try:
        return next(chunks)
    except StopIteration:
        return _END


def _monkey_patched():
    try:
        from gevent import monkey

        return monkey.is_module_patched("threading")
    except Exception:
        return False


def _run_with_own_db(fn, *args, **kwargs):
    """Run fn on a spawned greenlet and close the database connection it opened."""
    try:
        return fn(*args, **kwargs)
    finally:
        if _monkey_patched():
            # Patched: each greenlet has its own connection and nobody else closes it.
            from django.db import connections

            connections.close_all()


def _captured(fn, *args, **kwargs):
    """Run fn and return (ok, value or exception).

    A greenlet that raises gets its traceback printed by gevent; Relay's
    expected failures (read timeouts, no stream) would flood the logs.
    """
    try:
        return True, fn(*args, **kwargs)
    except Exception as e:
        return False, e


def spawn(fn, *args, **kwargs):
    import gevent

    return gevent.spawn(_captured, fn, *args, **kwargs)


def outcome(greenlet):
    """Value of a finished ``spawn`` greenlet; its exception is raised here."""
    ok, value = greenlet.get()
    if not ok:
        raise value
    return value


def close_when_opened(greenlet, client_id, redis_client, forget_client=True):
    """Close the upstream an open greenlet returns, now or once it is done."""

    def done(g):
        if not g.successful():
            return
        ok, value = g.value
        if ok and value is not None:
            close_upstream(value, client_id, redis_client, forget_client=forget_client)

    if greenlet.ready():
        done(greenlet)
    else:
        greenlet.link(done)


def spawn_open(*args, **kwargs):
    """Start ``open_relay_upstream`` on its own greenlet (see ``outcome``)."""
    return spawn(_run_with_own_db, open_relay_upstream, *args, **kwargs)


class _GiveUp(Exception):
    pass


class _Stopped(Exception):
    pass


def relay_generator(upstream, client_id, channel_id, redis_client, user=None,
                    client_ip=None, user_agent=None, reopen=None, pending_open=None,
                    now: Callable[[], float] = time.monotonic):
    """Yield upstream bytes until the player leaves, is stopped, or nothing comes.

    ``pending_open`` is a greenlet still opening the first upstream (then
    ``upstream`` is None). ``reopen(prefer_stream_id)`` opens a new upstream after
    the provider ended the connection or the stream died; without it, either one
    ends the player's connection.
    """
    import gevent

    monitor = RelayHealthMonitor(
        clock_frozen_seconds=ConfigHelper.get("RELAY_CLOCK_FROZEN_SECONDS", 15),
        slow_window_seconds=ConfigHelper.get("RELAY_SLOW_WINDOW_SECONDS", 30),
        slow_ratio=ConfigHelper.get("RELAY_SLOW_RATIO", 0.9),
        now=now,
    )
    aligner = TsAligner()
    max_rewind = ConfigHelper.get("RELAY_MAX_REWIND_SECONDS", 60)
    output_clock = RelayOutputClock(max_rewind)
    replay_probe = VideoReplayProbe()
    content_trimmer = ContentRewindTrimmer(now)
    trimmer = RewindTrimmer(
        max_rewind_seconds=max_rewind,
        max_trim_seconds=ConfigHelper.get("RELAY_TRIM_MAX_SECONDS", 3),
        now=now,
    )
    trim_rewind = ConfigHelper.get("RELAY_TRIM_REWIND", True)
    keepalive_every = ConfigHelper.get("RELAY_KEEPALIVE_SECONDS", 1)
    give_up_seconds = ConfigHelper.get("RELAY_GIVE_UP_SECONDS", 60)
    retry_delay = ConfigHelper.get("RELAY_RETRY_DELAY_SECONDS", 2)
    short_session_seconds = ConfigHelper.get("RELAY_SHORT_SESSION_SECONDS", 10)
    max_short_sessions = ConfigHelper.get("RELAY_MAX_SHORT_SESSIONS", 3)
    dead_ttl = ConfigHelper.get("RELAY_DEAD_STREAM_TTL", 120)
    pause_log_seconds = ConfigHelper.get("RELAY_PAUSE_LOG_SECONDS", 3)
    stall_window = ConfigHelper.get("RELAY_STALL_RETRY_WINDOW_SECONDS", 30)

    started = now()
    state = {
        "last_data": started, "last_heartbeat": started, "keepalives": 0,
        "pauses": 0, "longest_pause": 0.0,
        # (stream id, time) of the last stall that reopened the same stream
        "last_stall": None,
        "rewinds": 0, "rewind_seconds": 0.0, "longest_rewind": 0.0, "trimmed_seconds": 0.0,
    }
    end_reason = "client_closed"
    reconnects = 0
    short_sessions = 0
    pending = pending_open
    pending_opens = pending_open is not None

    def log_replay(result):
        if result is not None:
            logger.info(
                "[%s] Relay content probe after reconnect %s on stream %s "
                "for channel %s: %s",
                client_id, reconnects, upstream.stream_id, channel_id, result,
            )

    def deliver(data):
        if data and aligner.is_ts:
            previous_offset = output_clock.offset
            data = output_clock.feed(data)
            if output_clock.offset and output_clock.offset != previous_offset:
                logger.info(
                    f"[{client_id}] Relay rebased MPEG-TS timestamps on "
                    f"stream {upstream.stream_id} by "
                    f"{pcr_gap_seconds(output_clock.offset, 0):+.3f}s"
                )
        if data:
            if aligner.is_ts:
                log_replay(replay_probe.feed(data))
            t_yield = now()
            yield data
            monitor.client_wait += now() - t_yield

    def log_content_trim():
        log_replay(content_trimmer.result)
        content_trimmer.result = None
        if content_trimmer.dropped is not None:
            seconds, dropped = content_trimmer.dropped
            content_trimmer.dropped = None
            # The first clock after trimming may look close to the old raw
            # clock even though the burst started on a different timeline.
            output_clock.new_upstream(same_stream=False)
            state["trimmed_seconds"] += seconds
            logger.info(
                "[%s] Relay dropped %.1fs of matched video after reconnect %s "
                "on stream %s (%.1f MB)",
                client_id, seconds, reconnects, upstream.stream_id, dropped / 1_000_000,
            )

    def heartbeat():
        t = now()
        if t - state["last_heartbeat"] < HEARTBEAT_SECONDS:
            return
        state["last_heartbeat"] = t
        try:
            if redis_client.exists(stop_key(client_id)):
                redis_client.delete(stop_key(client_id))
                raise _Stopped()
            pipe = redis_client.pipeline()
            pipe.hset(client_key(client_id), mapping={"bytes": str(monitor.bytes)})
            pipe.expire(client_key(client_id), CLIENT_KEY_TTL)
            pipe.execute()
        except _Stopped:
            raise
        except Exception as e:
            logger.debug(f"[{client_id}] Relay heartbeat failed: {e}")

    def wait_for(greenlet):
        """Wait for a greenlet; null packets keep the player connected meanwhile."""
        while True:
            deadline = content_trimmer.deadline
            timeout = keepalive_every if deadline is None else min(
                keepalive_every, max(0, deadline - now())
            )
            greenlet.join(timeout=timeout)
            if greenlet.ready():
                return outcome(greenlet)
            if deadline is not None and now() >= deadline:
                held = content_trimmer.stop()
                log_content_trim()
                yield from deliver(held)
                continue
            if now() - state["last_data"] >= give_up_seconds:
                raise _GiveUp()
            if aligner.keepalive_allowed:
                state["keepalives"] += 1
                yield KEEPALIVE_CHUNK
            heartbeat()

    try:
        _register(redis_client, client_id, channel_id, upstream, user, client_ip, user_agent)
        if upstream is None:
            try:
                upstream = yield from wait_for(pending)
            except (RelayFallbackToProxy, RelayUnavailable) as e:
                end_reason = f"open failed ({type(e).__name__}: {e})"
                pending = None
                return
            pending = None
            pending_opens = False
            _update_registration(redis_client, client_id, upstream)

        session_started = now()
        chunks = _chunks(upstream)
        while True:
            t0 = now()
            upstream_end = None
            dead_reason = None
            pending = spawn(_next_chunk, chunks)
            try:
                chunk = yield from wait_for(pending)
            except requests.exceptions.RequestException as e:
                if is_read_timeout(e):
                    # The read timeout is the upstream's no_data_seconds.
                    dead_reason = DEAD_NO_DATA
                else:
                    upstream_end = f"upstream_error ({type(e).__name__})"
                chunk = None
            pending = None
            if chunk is _END:
                upstream_end = "upstream_closed"
            elif chunk:
                t1 = now()
                pause = t1 - t0
                if pause >= pause_log_seconds:
                    # Data came back on the same connection: measure the pause.
                    state["pauses"] += 1
                    state["longest_pause"] = max(state["longest_pause"], pause)
                    logger.info(
                        f"[{client_id}] Relay stream {upstream.stream_id} resumed on the "
                        f"same connection after {pause:.1f}s without data "
                        f"(limit {upstream.no_data_seconds:g}s)"
                    )
                dead_reason = monitor.feed(chunk, upstream_wait=pause)
                if monitor.restart_offset is not None:
                    offset, monitor.restart_offset = monitor.restart_offset, None
                    if abs(offset) > max_rewind:
                        logger.info(
                            f"[{client_id}] Relay stream {upstream.stream_id} came back on "
                            f"another clock ({offset:+.0f}s apart): no rewind to measure"
                        )
                    else:
                        if offset < 0:
                            state["rewinds"] += 1
                            state["rewind_seconds"] += -offset
                            state["longest_rewind"] = max(state["longest_rewind"], -offset)
                        logger.info(
                            f"[{client_id}] Relay stream {upstream.stream_id} restarted "
                            + (f"{-offset:.1f}s behind the last clock sent"
                               if offset < 0 else
                               f"{offset:.1f}s ahead of the last clock sent (that time is "
                               f"skipped)")
                        )
                if monitor.slow_event:
                    event, monitor.slow_event = monitor.slow_event, None
                    logger.warning(
                        f"[{client_id}] Relay stream {upstream.stream_id} slower than real "
                        f"time: {event['ratio']:.2f} media s per s over "
                        f"{event['window']:.0f}s (waiting on upstream "
                        f"{event['upstream_wait']:.1f}s, on player {event['client_wait']:.1f}s)"
                    )
                if not dead_reason:
                    state["last_data"] = t1
                    out = aligner.feed(chunk)
                    if trimmer.active:
                        out = trimmer.feed(out) if aligner.is_ts else trimmer.stop() + out
                        if trimmer.result:
                            kind, seconds, dropped = trimmer.result
                            trimmer.result = None
                            if kind == "trimmed":
                                state["trimmed_seconds"] += seconds
                                logger.info(
                                    f"[{client_id}] Relay dropped {seconds:.1f}s the player "
                                    f"already had ({dropped / 1_000_000:.1f} MB) from stream "
                                    f"{upstream.stream_id}"
                                )
                            elif kind == "timeout":
                                state["trimmed_seconds"] += seconds
                                logger.info(
                                    f"[{client_id}] Relay dropped only {seconds:.1f}s the "
                                    f"player already had from stream {upstream.stream_id}: "
                                    f"the burst came too slowly, passing the rest through"
                                )
                            elif kind == "no_clock":
                                logger.info(
                                    f"[{client_id}] Relay found no clock in the new burst of "
                                    f"stream {upstream.stream_id}; nothing dropped"
                                )
                            elif kind == "other_clock":
                                probe = replay_probe.take_comparison()
                                if probe is not None:
                                    content_trimmer.start(probe, trimmer.deadline)
                    if aligner.is_ts:
                        out = content_trimmer.feed(out)
                    else:
                        out = content_trimmer.stop() + out
                    log_content_trim()
                    yield from deliver(out)
                    heartbeat()
                    continue
            elif upstream_end is None and dead_reason is None:
                # Empty read.
                continue

            # This upstream is over: find the next one and keep the player.
            held = content_trimmer.stop()
            log_content_trim()
            yield from deliver(held)
            held = output_clock.finish()
            if held:
                log_replay(replay_probe.feed(held))
                yield held
            log_replay(replay_probe.finish())
            previous = upstream
            session_length = t0 - session_started
            prefer = previous.stream_id
            stall_at = now()
            last_stall = state["last_stall"]
            retry_same = (
                dead_reason == DEAD_NO_DATA
                and reopen is not None
                and not (
                    last_stall is not None
                    and last_stall[0] == previous.stream_id
                    and stall_at - last_stall[1] < stall_window
                )
            )
            if retry_same:
                state["last_stall"] = (previous.stream_id, stall_at)
                logger.warning(
                    f"[{client_id}] Relay stream {previous.stream_id} stalled (no data for "
                    f"{previous.no_data_seconds:g}s) after {session_length:.0f}s on channel "
                    f"{channel_id}; reopening the same stream first, player kept"
                )
                reason = dead_reason
                short_sessions = 0
            elif dead_reason:
                state["last_stall"] = None
                mark_dead(redis_client, previous.stream_id, dead_reason, client_id)
                logger.warning(
                    f"[{client_id}] Relay stream {previous.stream_id} looks dead "
                    f"({dead_reason}) after {session_length:.0f}s on channel {channel_id} "
                    f"(no-data limit {previous.no_data_seconds:g}s); "
                    f"reconnecting, player kept (stream tried last for {dead_ttl}s)"
                )
                reason = dead_reason
                prefer = None
                short_sessions = 0
            else:
                reason = upstream_end
                if session_length < short_session_seconds:
                    short_sessions += 1
                else:
                    short_sessions = 0
                if short_sessions >= max_short_sessions:
                    logger.warning(
                        f"[{client_id}] Relay stream {previous.stream_id} closed "
                        f"{short_sessions} times in under {short_session_seconds}s; "
                        f"moving to the next stream"
                    )
                    mark_dead(redis_client, previous.stream_id, "keeps_closing", client_id)
                    short_sessions = 0
                    prefer = None
            end_reason = reason
            upstream = None
            close_upstream(previous, client_id, redis_client, forget_client=False)
            if reopen is None:
                return

            while upstream is None:
                pending = spawn(_run_with_own_db, reopen, prefer)
                pending_opens = True
                try:
                    upstream = yield from wait_for(pending)
                except (RelayUnavailable, RelayFallbackToProxy) as e:
                    logger.warning(
                        f"[{client_id}] Relay could not reconnect on channel {channel_id} "
                        f"after {reason}: {e}; retrying in {retry_delay}s"
                    )
                    if now() - state["last_data"] >= give_up_seconds:
                        raise _GiveUp()
                    pending = spawn(gevent.sleep, retry_delay)
                    pending_opens = False
                    yield from wait_for(pending)
                    prefer = None
                pending = None
                pending_opens = False

            reconnects += 1
            logger.info(
                f"[{client_id}] Relay reconnected on channel {channel_id} after {reason} "
                f"({session_length:.0f}s): stream {previous.stream_id} -> "
                f"{upstream.stream_id} (reconnect {reconnects})"
            )
            _update_registration(redis_client, client_id, upstream)
            same_stream = upstream.stream_id == previous.stream_id
            last_clock = output_clock.last_raw_pcr
            monitor.new_upstream(same_stream=same_stream)
            output_clock.new_upstream(same_stream)
            replay_probe.reconnect()
            trimmer.stop()
            if trim_rewind and same_stream and last_clock is not None:
                trimmer.start(last_clock)
            aligner.new_upstream()
            session_started = now()
            chunks = _chunks(upstream)
    except _GiveUp:
        end_reason = f"gave up after {give_up_seconds}s without data ({end_reason})"
    except _Stopped:
        end_reason = "stopped"
    except GeneratorExit:
        end_reason = "client_closed"
        raise
    finally:
        content_trimmer.stop()
        log_content_trim()
        log_replay(replay_probe.finish())
        if pending is not None and not pending.ready():
            if pending_opens:
                # Still opening: close what it opens once it is done.
                close_when_opened(pending, client_id, redis_client, forget_client=False)
            else:
                pending.kill(block=False)
        duration = now() - started
        logger.info(
            f"[{client_id}] Relay ended on channel {channel_id}: {end_reason}, "
            f"{duration:.0f}s, {monitor.bytes / 1_000_000:.1f} MB, "
            f"media {monitor.media_seconds:.0f}s, discontinuities {monitor.discontinuities}, "
            f"reconnects {reconnects}, keepalives {state['keepalives']}, "
            f"pauses {state['pauses']} (longest {state['longest_pause']:.1f}s), "
            f"rewinds {state['rewinds']} ({state['rewind_seconds']:.1f}s in all, "
            f"longest {state['longest_rewind']:.1f}s, dropped {state['trimmed_seconds']:.1f}s), "
            f"waiting on upstream {monitor.upstream_wait:.1f}s, "
            f"on player {monitor.client_wait:.1f}s"
        )
        if upstream is not None:
            close_upstream(upstream, client_id, redis_client)
        else:
            try:
                redis_client.delete(client_key(client_id))
            except Exception:
                pass


def close_upstream(upstream, client_id, redis_client, forget_client=True):
    """Close the provider connection and give its slot back.

    ``forget_client=False`` keeps the viewer registered (reconnect in progress).
    """
    for closer in (upstream.response.close, upstream.session.close):
        try:
            closer()
        except Exception:
            pass
    try:
        release_profile_slot(upstream.profile_id, redis_client)
    except Exception as e:
        logger.warning(f"[{client_id}] Relay could not release profile slot: {e}")
    if not forget_client:
        return
    try:
        redis_client.delete(client_key(client_id))
    except Exception:
        pass


class RelayStream:
    """Streaming body for the response.

    The server calls ``close`` when the response ends. A generator that never
    started does not run its ``finally``, so the upstream (or the open still in
    progress) is cleaned up here instead.
    """

    def __init__(self, upstream, client_id, channel_id, redis_client, pending_open=None,
                 **kwargs):
        self._upstream = upstream
        self._pending_open = pending_open
        self._client_id = client_id
        self._redis = redis_client
        self._gen = relay_generator(
            upstream, client_id, channel_id, redis_client, pending_open=pending_open, **kwargs
        )

    def __iter__(self):
        return self._gen

    def close(self):
        never_started = inspect.getgeneratorstate(self._gen) == inspect.GEN_CREATED
        self._gen.close()
        if not never_started:
            return
        logger.info(f"[{self._client_id}] Relay closed before the first byte")
        client_id, redis_client = self._client_id, self._redis
        if self._upstream is not None:
            close_upstream(self._upstream, client_id, redis_client)
        elif self._pending_open is not None:
            close_when_opened(self._pending_open, client_id, redis_client)


def relay_content_type(upstream):
    if upstream is None:
        return "video/mp2t"
    content_type = upstream.content_type
    if content_type.startswith("video/"):
        return content_type.split(";")[0].strip()
    return "video/mp2t"
