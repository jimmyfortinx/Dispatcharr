"""Relay profile: pass-through upstream with dead-stream detection."""

import fnmatch
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import requests
from django.test import RequestFactory, SimpleTestCase
from urllib3.exceptions import ReadTimeoutError

from apps.channels.models import Channel
from apps.proxy.live_proxy import relay
from apps.proxy.live_proxy.relay import (
    DEAD_CLOCK_FROZEN,
    PCR_HZ,
    RelayFallbackToProxy,
    RelayHealthMonitor,
    RelayUnavailable,
    find_first_pcr,
    open_relay_upstream,
    ordered_candidates,
    read_pcr,
    relay_generator,
)


class FakeRedis:
    """Just enough of redis-py for the relay code."""

    def __init__(self):
        self.data = {}
        self.ttl = {}

    def set(self, key, value, ex=None):
        self.data[key] = value
        if ex:
            self.ttl[key] = ex

    def get(self, key):
        return self.data.get(key)

    def exists(self, key):
        return 1 if key in self.data else 0

    def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    def expire(self, key, ttl):
        if key in self.data:
            self.ttl[key] = ttl

    def hset(self, key, mapping):
        self.data.setdefault(key, {}).update(mapping)

    def hmget(self, key, *fields):
        value = self.data.get(key, {})
        return [value.get(f) for f in fields]

    def scan_iter(self, match, count=None):
        return [k for k in list(self.data) if fnmatch.fnmatch(k, match)]

    def pipeline(self):
        redis = self
        calls = []

        class Pipe:
            def __getattr__(self, name):
                def call(*args, **kwargs):
                    calls.append((name, args, kwargs))
                return call

            def execute(self):
                for name, args, kwargs in calls:
                    getattr(redis, name)(*args, **kwargs)

        return Pipe()


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def ts_packet(pcr=None, pid=0x100):
    """One 188-byte TS packet, with a PCR when given."""
    header = bytes([0x47, (pid >> 8) & 0x1F, pid & 0xFF])
    if pcr is None:
        return header + bytes([0x10]) + b"\xff" * 184
    base = pcr
    pcr_bytes = bytes([
        (base >> 25) & 0xFF,
        (base >> 17) & 0xFF,
        (base >> 9) & 0xFF,
        (base >> 1) & 0xFF,
        ((base & 1) << 7) | 0x7E,
        0x00,
    ])
    adaptation = bytes([7, 0x10]) + pcr_bytes
    return header + bytes([0x30]) + adaptation + b"\xff" * (184 - len(adaptation))


def chunk(pcr=None, packets=10):
    first = ts_packet(pcr)
    return first + ts_packet() * (packets - 1)


def with_counter(data, counter):
    packets = bytearray(data)
    for index in range(3, len(packets), relay.TS_PACKET_SIZE):
        packets[index] = (packets[index] & 0xF0) | counter
    return bytes(packets)


def pes_timestamp(value, prefix):
    upper, rest = divmod(value, 1 << 30)
    middle, lower = divmod(rest, 1 << 15)
    return bytes([prefix << 4 | upper << 1 | 1]) + b"".join(
        ((part << 1) | 1).to_bytes(2, "big") for part in (middle, lower)
    )


def pes_header(pts, dts=None):
    if dts is None:
        return b"\x00\x00\x01\xc0\x00\x00\x80\x80\x05" + pes_timestamp(pts, 2)
    return (b"\x00\x00\x01\xe0\x00\x00\x80\xc0\x0a"
            + pes_timestamp(pts, 3) + pes_timestamp(dts, 1))


def payload_packet(payload, pid, *, start=True, counter=0):
    adaptation_size = 184 - len(payload)
    return bytes([
        0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF,
        0x30 | counter, adaptation_size - 1, 0,
    ]) + b"\xff" * (adaptation_size - 2) + payload


def video_sample(pcr, content, pid=0x101):
    pes = pes_header(pcr + 100, pcr + 50) + bytes([content]) * 256
    return (
        ts_packet(pcr)
        + payload_packet(pes[:170], pid, counter=15)
        + payload_packet(pes[170:], pid, start=False)
    )


class VideoReplayProbeTests(SimpleTestCase):
    def test_matches_payloads_with_different_timestamps_and_pid(self):
        probe = relay.VideoReplayProbe()
        for second in range(10):
            self.assertIsNone(probe.feed(video_sample(second * PCR_HZ, second)))

        probe.reconnect()
        for second in range(2):
            self.assertIsNone(probe.feed(video_sample((910 + second) * PCR_HZ, second + 4, 0x102)))
        self.assertEqual(
            probe.feed(video_sample(912 * PCR_HZ, 6, 0x102)),
            "matched 3 video payloads, estimated 5.0s of replay",
        )
        self.assertIsNone(probe.finish())

    def test_repeated_sequence_is_inconclusive(self):
        probe = relay.VideoReplayProbe()
        for second in range(6):
            probe.feed(video_sample(second * PCR_HZ, second % 3))
        probe.reconnect()
        for second in range(3):
            self.assertIsNone(probe.feed(video_sample((20 + second) * PCR_HZ, second)))
        self.assertEqual(probe.finish(), "no matching sequence in the reconnect sample")

    def test_probe_ends_at_the_byte_limit_without_a_clock(self):
        probe = relay.VideoReplayProbe()
        probe.PROBE_BYTES = relay.TS_PACKET_SIZE * 2
        probe.reconnect()
        self.assertIsNone(probe.feed(relay.NULL_PACKET))
        self.assertEqual(
            probe.feed(relay.NULL_PACKET), "insufficient video samples before reconnect"
        )


class RelayOutputClockTests(SimpleTestCase):
    def test_same_stream_on_a_new_clock_shifts_pcr_pts_and_dts_by_the_same_offset(self):
        clock = relay.RelayOutputClock(60)
        self.assertEqual(clock.feed(ts_packet(900)), ts_packet(900))
        clock.new_upstream(same_stream=True)
        new_pcr = 600 * PCR_HZ
        video = payload_packet(pes_header(new_pcr + 200, new_pcr + 100), 0x101)
        audio = payload_packet(pes_header(new_pcr + 300), 0x102)

        self.assertEqual(clock.feed(video), b"")
        # Preserve the fractional part of the source PCR.
        pcr_packet = ts_packet(new_pcr)
        pcr_packet = pcr_packet[:11] + b"\x63" + pcr_packet[12:]
        expected_pcr = ts_packet(901)
        expected_pcr = expected_pcr[:11] + b"\x63" + expected_pcr[12:]
        self.assertEqual(
            clock.feed(pcr_packet + audio),
            payload_packet(pes_header(1101, 1001), 0x101)
            + with_counter(expected_pcr, 1) + payload_packet(pes_header(1201), 0x102),
        )

        clock.new_upstream(same_stream=True)
        self.assertEqual(clock.feed(ts_packet(new_pcr + 10)), with_counter(ts_packet(911), 2))

    def test_split_pes_across_reads_with_an_interleaved_pid_and_wrapping_timestamps(self):
        clock = relay.RelayOutputClock(60)
        clock.feed(ts_packet(relay.PCR_WRAP - 3))
        clock.new_upstream(same_stream=False)
        source = pes_header(115, 101)
        expected = pes_header(13, relay.PCR_WRAP - 1)
        prefix = payload_packet(source[:12], 0x101, counter=15)
        suffix = payload_packet(source[12:], 0x101, start=False)

        self.assertEqual(
            clock.feed(ts_packet(100) + prefix), with_counter(ts_packet(relay.PCR_WRAP - 2), 1)
        )
        self.assertEqual(clock.feed(relay.NULL_PACKET), b"")
        self.assertEqual(
            clock.feed(suffix),
            payload_packet(expected[:12], 0x101, counter=15) + relay.NULL_PACKET
            + payload_packet(expected[12:], 0x101, start=False),
        )
        self.assertEqual(clock.feed(ts_packet(105)), with_counter(ts_packet(3), 1))

    def test_rebase_waits_for_previously_queued_frames(self):
        clock = relay.RelayOutputClock(60)
        clock.feed(ts_packet(90_000) + payload_packet(pes_header(135_000), 0x101))
        clock.new_upstream(same_stream=False)
        self.assertEqual(clock.feed(ts_packet(90)), with_counter(ts_packet(135_001), 1))

    def test_source_without_pcr_is_passed_through_after_the_bounded_probe(self):
        clock = relay.RelayOutputClock(60)
        clock.MAX_CLOCK_PROBE = relay.TS_PACKET_SIZE * 2
        clock.feed(ts_packet(900))
        clock.new_upstream(same_stream=False)
        self.assertEqual(clock.feed(ts_packet()), b"")
        self.assertEqual(clock.feed(ts_packet()), ts_packet() * 2)
        self.assertEqual(clock.feed(ts_packet(100)), ts_packet(100))


def fast_config(**overrides):
    """Override some ConfigHelper values (relay and views read the same class)."""
    real = relay.ConfigHelper.get
    return patch.object(
        relay.ConfigHelper, "get",
        side_effect=lambda name, default=None: overrides.get(name, real(name, default)),
    )


class TsAlignerTests(SimpleTestCase):
    def test_hands_out_whole_packets_only(self):
        aligner = relay.TsAligner()
        data = chunk(0, packets=5)
        out = aligner.feed(data[:500]) + aligner.feed(data[500:])
        self.assertEqual(out, data)
        self.assertEqual(len(aligner.feed(data[:500])) % 188, 0)

    def test_drops_bytes_before_the_first_sync(self):
        aligner = relay.TsAligner()
        data = chunk(0, packets=5)
        self.assertEqual(aligner.feed(b"junk" + data), data)

    def test_new_upstream_drops_partial_packet(self):
        aligner = relay.TsAligner()
        data = chunk(0, packets=5)
        aligner.feed(data[:400])
        aligner.new_upstream()
        self.assertEqual(aligner.feed(data), data)

    def test_non_ts_passes_through_without_keepalives(self):
        aligner = relay.TsAligner()
        blob = b"\x00" * relay.TsAligner.PROBE_BYTES
        self.assertEqual(aligner.feed(blob), blob)
        self.assertFalse(aligner.keepalive_allowed)


class PcrParsingTests(SimpleTestCase):
    def test_reads_pcr_base(self):
        self.assertEqual(read_pcr(ts_packet(123456789)), 123456789)

    def test_packet_without_adaptation_field_has_no_pcr(self):
        self.assertIsNone(read_pcr(ts_packet()))

    def test_finds_pcr_after_a_preamble(self):
        data = b"junk" + ts_packet() + ts_packet(5000) + ts_packet()
        self.assertEqual(find_first_pcr(data), (True, 5000))

    def test_non_ts_data(self):
        self.assertEqual(find_first_pcr(b"<html>" + b"x" * 1000), (False, None))


def pcr_packets(*seconds):
    """One TS packet per value, each with that PCR (in seconds)."""
    return b"".join(ts_packet(int(sec * PCR_HZ)) for sec in seconds)


class RewindTrimmerTests(SimpleTestCase):
    def setUp(self):
        self.clock = Clock()
        self.trimmer = relay.RewindTrimmer(max_rewind_seconds=60, max_trim_seconds=3,
                                           now=self.clock)

    def test_drops_packets_before_the_last_clock_sent(self):
        self.trimmer.start(100 * PCR_HZ)
        data = pcr_packets(95, 98, 100, 101)
        self.assertEqual(self.trimmer.feed(data), pcr_packets(100, 101))
        kind, seconds, dropped = self.trimmer.result
        self.assertEqual((kind, seconds, dropped), ("trimmed", 5.0, 2 * 188))
        self.assertFalse(self.trimmer.active)
        self.assertEqual(self.trimmer.feed(b"x"), b"x")

    def test_bytes_before_the_first_clock_wait_for_it(self):
        self.trimmer.start(100 * PCR_HZ)
        no_clock = ts_packet() * 2
        self.assertEqual(self.trimmer.feed(no_clock), b"")
        self.assertEqual(self.trimmer.feed(pcr_packets(97)), b"")
        self.assertEqual(self.trimmer.feed(pcr_packets(100)), pcr_packets(100))
        self.assertEqual(self.trimmer.result, ("trimmed", 3.0, 3 * 188))

    def test_a_burst_ahead_is_passed_through(self):
        self.trimmer.start(100 * PCR_HZ)
        held = ts_packet()
        self.assertEqual(self.trimmer.feed(held), b"")
        self.assertEqual(self.trimmer.feed(pcr_packets(101)), held + pcr_packets(101))
        self.assertEqual(self.trimmer.result[0], "ahead")

    def test_another_clock_is_passed_through(self):
        self.trimmer.start(100 * PCR_HZ)
        data = pcr_packets(5000, 5001)
        self.assertEqual(self.trimmer.feed(data), data)
        self.assertEqual(self.trimmer.result[0], "other_clock")

    def test_a_slow_burst_is_passed_through_after_the_limit(self):
        self.trimmer.start(100 * PCR_HZ)
        self.assertEqual(self.trimmer.feed(pcr_packets(90)), b"")
        self.clock.t += 4
        data = pcr_packets(91)
        self.assertEqual(self.trimmer.feed(data), data)
        kind, seconds, _ = self.trimmer.result
        self.assertEqual((kind, seconds), ("timeout", 0.0))
        self.assertFalse(self.trimmer.active)

    def test_no_clock_at_all_hands_the_bytes_back(self):
        self.trimmer.start(100 * PCR_HZ)
        block = ts_packet() * 1000
        out = b""
        for _ in range(7):
            out += self.trimmer.feed(block)
        self.assertEqual(out, block * 7)
        self.assertEqual(self.trimmer.result[0], "no_clock")


class HealthMonitorTests(SimpleTestCase):
    def setUp(self):
        self.clock = Clock()
        self.monitor = RelayHealthMonitor(
            clock_frozen_seconds=15, slow_window_seconds=30, slow_ratio=0.9, now=self.clock
        )

    def _play(self, seconds, media_speed=1.0, start_pcr=0, step=1.0):
        pcr = start_pcr
        result = None
        elapsed = 0.0
        while elapsed < seconds:
            self.clock.t += step
            elapsed += step
            pcr += int(step * media_speed * PCR_HZ)
            result = self.monitor.feed(chunk(pcr)) or result
        return result, pcr

    def test_reconnect_to_the_same_stream_measures_the_rewind(self):
        _, pcr = self._play(10)
        self.monitor.new_upstream(same_stream=True)
        self.clock.t += 1
        self.monitor.feed(chunk(pcr - 6 * PCR_HZ))
        self.assertAlmostEqual(self.monitor.restart_offset, -6.0)

    def test_reconnect_ahead_of_the_last_clock_is_positive(self):
        _, pcr = self._play(10)
        self.monitor.new_upstream(same_stream=True)
        self.clock.t += 1
        self.monitor.feed(chunk(pcr + 3 * PCR_HZ))
        self.assertAlmostEqual(self.monitor.restart_offset, 3.0)

    def test_rewind_survives_a_clock_wrap(self):
        self.clock.t += 1
        self.monitor.feed(chunk(2 * PCR_HZ))
        self.monitor.new_upstream(same_stream=True)
        self.clock.t += 1
        self.monitor.feed(chunk(relay.PCR_WRAP - 2 * PCR_HZ))
        self.assertAlmostEqual(self.monitor.restart_offset, -4.0)

    def test_another_stream_has_no_rewind(self):
        _, pcr = self._play(10)
        self.monitor.new_upstream(same_stream=False)
        self.clock.t += 1
        self.monitor.feed(chunk(pcr - 6 * PCR_HZ))
        self.assertIsNone(self.monitor.restart_offset)

    def test_healthy_stream_is_not_dead_nor_slow(self):
        result, _ = self._play(60)
        self.assertIsNone(result)
        self.assertIsNone(self.monitor.slow_event)
        self.assertAlmostEqual(self.monitor.media_seconds, 59, delta=1)

    def test_frozen_clock_is_dead(self):
        _, pcr = self._play(5)
        result = None
        for _ in range(20):
            self.clock.t += 1
            result = self.monitor.feed(chunk(pcr))
            if result:
                break
        self.assertEqual(result, DEAD_CLOCK_FROZEN)

    def test_only_null_packets_is_dead(self):
        self._play(5)
        result = None
        for _ in range(20):
            self.clock.t += 1
            result = self.monitor.feed(chunk(None))
            if result:
                break
        self.assertEqual(result, DEAD_CLOCK_FROZEN)

    def test_player_pause_with_few_samples_is_not_dead(self):
        _, pcr = self._play(5)
        # The player stopped reading for 40 s: one read when it comes back.
        self.clock.t += 40
        self.assertIsNone(self.monitor.feed(chunk(pcr)))

    def test_backward_jump_is_a_discontinuity_not_a_death(self):
        _, pcr = self._play(10, start_pcr=50 * PCR_HZ)
        result, _ = self._play(10, start_pcr=0)
        self.assertIsNone(result)
        self.assertEqual(self.monitor.discontinuities, 1)

    def test_slow_stream_is_reported_not_dead(self):
        result, _ = self._play(40, media_speed=0.5)
        self.assertIsNone(result)
        self.assertIsNotNone(self.monitor.slow_event)
        self.assertLess(self.monitor.slow_event["ratio"], 0.9)

    def test_non_ts_stream_is_never_dead(self):
        for _ in range(60):
            self.clock.t += 1
            self.assertIsNone(self.monitor.feed(b"\x00" * 4096))


def make_profile(pid, account_id=1, is_default=True):
    return SimpleNamespace(
        id=pid,
        is_default=is_default,
        m3u_account=SimpleNamespace(id=account_id),
        m3u_account_id=account_id,
        search_pattern="",
        replace_pattern="",
    )


def make_stream(sid, profiles, account_id=1):
    account = MagicMock()
    account.id = account_id
    account.is_active = True
    account.profiles.filter.return_value = profiles
    return SimpleNamespace(id=sid, m3u_account=account)


def make_channel(streams):
    channel = MagicMock()
    channel.uuid = "chan-uuid"
    channel.streams.select_related.return_value.order_by.return_value = streams
    return channel


def ok_response(content_type="video/mp2t", url="http://provider/live/1.ts", status=200):
    response = MagicMock()
    response.status_code = status
    response.headers = {"Content-Type": content_type}
    response.url = url
    return response


class SelectionTests(SimpleTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.p1, self.p2 = make_profile(11), make_profile(22, account_id=2)
        self.s1 = make_stream(1, [self.p1])
        self.s2 = make_stream(2, [self.p2], account_id=2)
        self.channel = make_channel([self.s1, self.s2])

    def test_dead_streams_go_last(self):
        self.redis.set(relay.dead_stream_key(1), "no_data")
        order = [s.id for s, _ in ordered_candidates(self.channel, self.redis)]
        self.assertEqual(order, [2, 1])

    def test_preferred_stream_goes_first_unless_dead(self):
        order = [s.id for s, _ in ordered_candidates(self.channel, self.redis, prefer_stream_id=2)]
        self.assertEqual(order, [2, 1])
        self.redis.set(relay.dead_stream_key(2), "no_data")
        order = [s.id for s, _ in ordered_candidates(self.channel, self.redis, prefer_stream_id=2)]
        self.assertEqual(order, [1, 2])

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_resolve_url", return_value=("http://provider/live/1.ts", {}))
    @patch.object(relay, "_open_upstream")
    def test_reconnect_skips_hls_streams(self, mock_open, _resolve, _reserve, mock_release):
        mock_open.side_effect = [
            (MagicMock(), ok_response("application/vnd.apple.mpegurl")),
            (MagicMock(), ok_response()),
        ]
        upstream = open_relay_upstream(self.channel, "c1", self.redis, reconnect=True)
        self.assertEqual(upstream.stream_id, 2)
        mock_release.assert_called_once_with(11, self.redis)

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_resolve_url", return_value=("http://provider/live/1.ts", {}))
    @patch.object(relay, "_open_upstream")
    def test_player_user_agent_reaches_url_resolution(self, mock_open, mock_resolve, *_):
        mock_open.return_value = (MagicMock(), ok_response())
        open_relay_upstream(self.channel, "c1", self.redis, player_user_agent="PlayerUA")
        mock_resolve.assert_called_once_with(self.s1, self.p1, "PlayerUA", None)

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_open_upstream")
    def test_stalker_client_cache_reaches_link_resolution(self, mock_open, *_):
        mock_open.return_value = (MagicMock(), ok_response())
        cache = {}
        context = {"url": "http://p/1.ts", "user_agent": "UA", "input_headers": {}}
        with patch(
            "apps.proxy.live_proxy.url_utils._resolve_live_stream_context", return_value=context
        ) as mock_context, patch(
            "apps.proxy.live_proxy.url_utils._resolve_live_stream_url", return_value="http://p/1.ts"
        ):
            self.p1.m3u_account = MagicMock(account_type="XC")
            open_relay_upstream(self.channel, "c1", self.redis, stalker_client_cache=cache)
        self.assertIs(mock_context.call_args.kwargs["stalker_client_cache"], cache)

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_resolve_url", return_value=("http://provider/live/1.ts", {}))
    @patch.object(relay, "_open_upstream")
    def test_account_no_data_limit_sets_the_read_timeout(self, mock_open, *_):
        mock_open.return_value = (MagicMock(), ok_response())
        with fast_config(RELAY_NO_DATA_SECONDS=5, RELAY_NO_DATA_SECONDS_BY_ACCOUNT={1: 15.0}):
            upstream = open_relay_upstream(self.channel, "c1", self.redis)
        self.assertEqual(mock_open.call_args.args[2], 15.0)
        self.assertEqual(upstream.no_data_seconds, 15.0)

    def test_no_data_limit_defaults_for_other_accounts(self):
        with fast_config(RELAY_NO_DATA_SECONDS=5, RELAY_NO_DATA_SECONDS_BY_ACCOUNT={1: 15.0}):
            self.assertEqual(relay.no_data_seconds_for(2), 5)
            self.assertEqual(relay.no_data_seconds_for(1), 15.0)

    def test_no_data_limit_env_parsing(self):
        from apps.proxy.config import _seconds_by_id

        self.assertEqual(_seconds_by_id("63:15, 71:5"), {63: 15.0, 71: 5.0})
        self.assertEqual(_seconds_by_id("bad,63:x,:4,7:2.5"), {7: 2.5})
        self.assertEqual(_seconds_by_id(None), {})

    def test_greenlet_failures_are_handed_to_the_waiter(self):
        def fail():
            raise RelayUnavailable("nothing opens")

        greenlet = relay.spawn(fail)
        greenlet.join()
        self.assertTrue(greenlet.successful())
        with self.assertRaises(RelayUnavailable):
            relay.outcome(greenlet)

    def _resolve_headers(self, player_user_agent, **config):
        context = {"url": "http://p/1.ts", "user_agent": "AccountUA", "input_headers": {}}
        with patch(
            "apps.proxy.live_proxy.url_utils._resolve_live_stream_context", return_value=context
        ), patch(
            "apps.proxy.live_proxy.url_utils._resolve_live_stream_url", return_value="http://p/1.ts"
        ), fast_config(**config):
            profile = SimpleNamespace(
                id=11, m3u_account=MagicMock(account_type="XC"),
                search_pattern="", replace_pattern="",
            )
            return relay._resolve_url(self.s1, profile, player_user_agent)[1]

    def test_player_user_agent_replaces_account_user_agent(self):
        self.assertEqual(self._resolve_headers("PlayerUA")["User-Agent"], "PlayerUA")
        self.assertEqual(self._resolve_headers(None)["User-Agent"], "AccountUA")
        self.assertEqual(
            self._resolve_headers("PlayerUA", RELAY_FORWARD_PLAYER_USER_AGENT=False)["User-Agent"],
            "AccountUA",
        )

    def test_allowed_profiles_restrict_candidates(self):
        allowed = {2: [self.p2]}
        order = [s.id for s, _ in ordered_candidates(self.channel, self.redis, allowed)]
        self.assertEqual(order, [2])

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_resolve_url", return_value=("http://provider/live/1.ts", {}))
    @patch.object(relay, "_open_upstream")
    def test_refused_stream_moves_to_next(self, mock_open, _resolve, _reserve, mock_release):
        session = MagicMock()
        mock_open.side_effect = [(session, ok_response(status=403)), (session, ok_response())]

        upstream = open_relay_upstream(self.channel, "c1", self.redis)

        self.assertEqual(upstream.stream_id, 2)
        self.assertEqual(upstream.profile_id, 22)
        mock_release.assert_called_once_with(11, self.redis)
        self.assertTrue(self.redis.exists(relay.dead_stream_key(1)))

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(False, 1, "profile_full"))
    def test_all_profiles_full(self, _reserve, _release):
        with self.assertRaises(RelayUnavailable) as ctx:
            open_relay_upstream(self.channel, "c1", self.redis)
        self.assertTrue(ctx.exception.capacity)

    @patch.object(relay, "release_profile_slot")
    @patch.object(relay, "reserve_profile_slot", return_value=(True, 1, None))
    @patch.object(relay, "_resolve_url", return_value=("http://provider/live/1.m3u8", {}))
    @patch.object(relay, "_open_upstream")
    def test_hls_upstream_falls_back_to_proxy(self, mock_open, _resolve, _reserve, mock_release):
        mock_open.return_value = (
            MagicMock(),
            ok_response("application/vnd.apple.mpegurl", url="http://provider/live/1.m3u8"),
        )
        with self.assertRaises(RelayFallbackToProxy):
            open_relay_upstream(self.channel, "c1", self.redis)
        mock_release.assert_called_once_with(11, self.redis)


class GeneratorTests(SimpleTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.clock = Clock()

    def _upstream(self, chunks, stream_id=7, profile_id=70):
        response = MagicMock()

        def iter_content(chunk_size):
            for item in chunks:
                if isinstance(item, Exception):
                    raise item
                self.clock.t += 1
                yield item

        response.iter_content.side_effect = iter_content
        return relay.RelayUpstream(
            stream_id=stream_id, profile_id=profile_id, url="http://provider/x.ts",
            response=response, session=MagicMock(), content_type="video/mp2t",
        )

    def _reopen(self, *items):
        """reopen() stand-in: upstreams in order; an exception also jumps past give-up."""
        queue = list(items)

        def reopen(prefer):
            reopen.calls.append(prefer)
            item = queue.pop(0) if queue else RelayUnavailable("nothing left")
            if isinstance(item, Exception):
                self.clock.t += 61
                raise item
            return item

        reopen.calls = []
        return reopen

    def _slow_upstream(self, delay, data):
        import gevent

        response = MagicMock()

        def iter_content(chunk_size):
            gevent.sleep(delay)
            yield data

        response.iter_content.side_effect = iter_content
        return relay.RelayUpstream(
            stream_id=7, profile_id=70, url="http://provider/x.ts",
            response=response, session=MagicMock(), content_type="video/mp2t",
        )

    @patch.object(relay, "release_profile_slot")
    def test_pause_that_ends_on_the_same_connection_is_logged(self, _release):
        response = MagicMock()

        def iter_content(chunk_size):
            self.clock.t += 1
            yield chunk(0)
            self.clock.t += 12  # the provider pauses, then sends again
            yield chunk(1)

        response.iter_content.side_effect = iter_content
        upstream = relay.RelayUpstream(
            stream_id=7, profile_id=70, url="http://provider/x.ts", response=response,
            session=MagicMock(), content_type="video/mp2t", no_data_seconds=15,
        )
        with self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertEqual(b"".join(out), chunk(0) + chunk(1))
        text = "\n".join(logs.output)
        self.assertIn("resumed on the same connection after 12.0s without data (limit 15s)", text)
        self.assertIn("pauses 1 (longest 12.0s)", text)

    @patch.object(relay, "release_profile_slot")
    def test_null_packets_keep_player_while_upstream_is_slow(self, _release):
        upstream = self._slow_upstream(0.3, chunk(0))
        with fast_config(RELAY_KEEPALIVE_SECONDS=0.05):
            out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertIn(relay.KEEPALIVE_CHUNK, out)
        self.assertEqual(out[-1], chunk(0))
        self.assertEqual(len(b"".join(out)) % 188, 0)

    @patch.object(relay, "release_profile_slot")
    def test_open_in_progress_sends_null_packets_then_data(self, _release):
        import gevent

        upstream = self._upstream([chunk(0)])
        pending = relay.spawn(lambda: (gevent.sleep(0.3), upstream)[1])
        with fast_config(RELAY_KEEPALIVE_SECONDS=0.05):
            out = list(relay_generator(
                None, "c1", "chan", self.redis, pending_open=pending, now=self.clock
            ))
        self.assertEqual(out[0], relay.KEEPALIVE_CHUNK)
        self.assertEqual(out[-1], chunk(0))
        self.assertFalse(self.redis.exists(relay.client_key("c1")))

    @patch.object(relay, "release_profile_slot")
    def test_failed_open_in_progress_ends_player_connection(self, mock_release):

        def fail():
            raise RelayUnavailable("nothing opens")

        out = list(relay_generator(
            None, "c1", "chan", self.redis, pending_open=relay.spawn(fail), now=self.clock
        ))
        self.assertEqual(out, [])
        mock_release.assert_not_called()
        self.assertFalse(self.redis.exists(relay.client_key("c1")))

    @patch.object(relay, "release_profile_slot")
    def test_close_before_start_closes_what_the_open_returns(self, mock_release):
        import gevent

        upstream = self._upstream([chunk(0)])
        pending = relay.spawn(lambda: (gevent.sleep(0.1), upstream)[1])
        body = relay.RelayStream(None, "c1", "chan", self.redis, pending_open=pending)
        iter(body)
        body.close()
        mock_release.assert_not_called()
        pending.join()
        gevent.sleep(0)
        mock_release.assert_called_once_with(70, self.redis)

    @patch.object(relay, "release_profile_slot")
    def test_first_stall_reopens_the_same_stream(self, _release):
        timeout = requests.exceptions.ConnectionError(ReadTimeoutError(None, None, "timed out"))
        reopened = self._upstream([chunk(50 * PCR_HZ)])
        reopen = self._reopen(reopened)

        out = list(relay_generator(
            self._upstream([chunk(0), timeout]), "c1", "chan", self.redis,
            reopen=reopen, now=self.clock,
        ))

        self.assertEqual(out, [chunk(0), chunk(50 * PCR_HZ)])
        self.assertEqual(reopen.calls[0], 7)
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))

    @patch.object(relay, "release_profile_slot")
    def test_second_stall_soon_after_moves_to_the_next_stream(self, _release):
        timeout = requests.exceptions.ConnectionError(ReadTimeoutError(None, None, "timed out"))
        again = self._upstream([chunk(10 * PCR_HZ), timeout])
        other = self._upstream([chunk(50 * PCR_HZ)], stream_id=8, profile_id=80)
        reopen = self._reopen(again, other)

        out = list(relay_generator(
            self._upstream([chunk(0), timeout]), "c1", "chan", self.redis,
            reopen=reopen, now=self.clock,
        ))

        self.assertEqual(out, [chunk(0), chunk(10 * PCR_HZ), with_counter(chunk(10 * PCR_HZ + 1), 1)])
        self.assertEqual(reopen.calls[:2], [7, None])
        self.assertEqual(self.redis.get(relay.dead_stream_key(7)), relay.DEAD_NO_DATA)

    @patch.object(relay, "release_profile_slot")
    def test_stall_long_after_the_last_one_reopens_the_same_stream_again(self, _release):
        timeout = requests.exceptions.ConnectionError(ReadTimeoutError(None, None, "timed out"))
        long_run = [chunk(i * PCR_HZ) for i in range(1, 40)] + [timeout]
        again = self._upstream(long_run)
        last = self._upstream([chunk(50 * PCR_HZ)])
        reopen = self._reopen(again, last)

        with fast_config(RELAY_STALL_RETRY_WINDOW_SECONDS=30):
            list(relay_generator(
                self._upstream([chunk(0), timeout]), "c1", "chan", self.redis,
                reopen=reopen, now=self.clock,
            ))

        self.assertEqual(reopen.calls[:2], [7, 7])
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))

    @patch.object(relay, "release_profile_slot")
    def test_rewind_after_reconnecting_the_same_stream_is_logged(self, _release):
        first = [chunk(i * PCR_HZ) for i in range(20, 31)]
        second = [chunk(i * PCR_HZ) for i in range(26, 29)]
        reopen = self._reopen(self._upstream(second))

        with self.assertLogs(relay.logger, level="INFO") as logs:
            list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        text = "\n".join(logs.output)
        self.assertIn("Relay stream 7 restarted 4.0s behind the last clock sent", text)
        self.assertIn("rewinds 1 (4.0s in all, longest 4.0s", text)

    @patch.object(relay, "release_profile_slot")
    def test_same_stream_reconnect_drops_what_the_player_already_got(self, _release):
        first = [chunk(i * PCR_HZ) for i in range(20, 31)]
        second = [chunk(i * PCR_HZ) for i in range(26, 35)]
        reopen = self._reopen(self._upstream(second))

        with fast_config(RELAY_TRIM_MAX_SECONDS=100), \
                self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(out, first + second[4:])
        text = "\n".join(logs.output)
        self.assertIn("Relay dropped 4.0s the player already had", text)
        self.assertIn("dropped 4.0s)", text)

    @patch.object(relay, "release_profile_slot")
    def test_other_stream_reconnect_rebases_clocks_without_dropping_packets(self, _release):
        first = [chunk(i * PCR_HZ) for i in range(20, 31)]
        second = [chunk(i * PCR_HZ) for i in range(26, 29)]
        reopen = self._reopen(self._upstream(second, stream_id=8, profile_id=80))

        with fast_config(RELAY_TRIM_MAX_SECONDS=100):
            out = list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(out, first + [with_counter(chunk(i * PCR_HZ + 1), 1) for i in range(30, 33)])

    @patch.object(relay, "release_profile_slot")
    def test_same_stream_reconnect_on_another_clock_rebases_the_entire_burst(self, _release):
        first = chunk(600 * PCR_HZ)
        second = chunk(9 * PCR_HZ)
        reopen = self._reopen(self._upstream([second]))

        with self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(
                self._upstream([first]), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(out, [first, with_counter(chunk(600 * PCR_HZ + 1), 1)])
        self.assertIn("Relay rebased MPEG-TS timestamps on stream 7 by +591.000s",
                      "\n".join(logs.output))

    @patch.object(relay, "release_profile_slot")
    def test_reconnect_logs_video_replay_after_rebasing(self, _release):
        first = [video_sample((600 + i) * PCR_HZ, i) for i in range(10)]
        second = [video_sample((9 + i) * PCR_HZ, i + 4) for i in range(3)]
        reopen = self._reopen(self._upstream(second))

        with fast_config(RELAY_TRIM_MAX_SECONDS=10), self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(out[:len(first)], first)
        self.assertEqual(sum(map(len, out)), sum(map(len, first + second)))
        self.assertIn(
            "Relay content probe after reconnect 1 on stream 7 for channel chan: "
            "matched 3 video payloads, estimated 5.0s of replay",
            "\n".join(logs.output),
        )

    @patch.object(relay, "release_profile_slot")
    def test_same_stream_content_trim_before_rebase(self, _release):
        first = [video_sample((100 + i) * PCR_HZ, i) for i in range(10)]
        # Starts 64s behind the old clock. After trimming, the retained PCR is
        # only 59s behind, so the rebase must still use the new timeline.
        second = [video_sample((45 + i) * PCR_HZ, i + 4) for i in range(8)]
        reopen = self._reopen(self._upstream([b"".join(second[:3]), b"".join(second[3:])]))

        with self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(out[:len(first)], first)
        self.assertEqual(len(out[-1]), sum(map(len, second[5:])))
        self.assertGreater(read_pcr(out[-1]), 109 * PCR_HZ)
        self.assertIn("Relay dropped 5.0s of matched video", "\n".join(logs.output))

    @patch.object(relay, "release_profile_slot")
    def test_content_trim_falls_back_when_burst_does_not_catch_up(self, _release):
        first = [video_sample((600 + i) * PCR_HZ, i) for i in range(10)]
        second = [video_sample((9 + i) * PCR_HZ, i + 4) for i in range(7)]
        reopen = self._reopen(self._upstream(
            [b"".join(second[:3]), second[3], b"".join(second[4:])],
        ))

        with self.assertLogs(relay.logger, level="INFO") as logs:
            out = list(relay_generator(
                self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock,
            ))

        self.assertEqual(sum(map(len, out)), sum(map(len, first + second)))
        self.assertIn("estimated 5.0s of replay", "\n".join(logs.output))
        self.assertNotIn("dropped 5.0s of matched video", "\n".join(logs.output))

    @patch.object(relay, "release_profile_slot")
    def test_provider_close_reconnects_without_ending_player(self, mock_release):
        first = [chunk(i * PCR_HZ) for i in range(3)]
        second = [chunk(i * PCR_HZ) for i in range(100, 103)]
        reopened = self._upstream(second, stream_id=8, profile_id=80)
        reopen = MagicMock(return_value=reopened)

        gen = relay_generator(
            self._upstream(first), "c1", "chan", self.redis, reopen=reopen, now=self.clock
        )
        out = [next(gen) for _ in range(4)]

        self.assertEqual(out, first + [with_counter(chunk(2 * PCR_HZ + 1), 1)])
        reopen.assert_called_once_with(7)
        mock_release.assert_called_once_with(70, self.redis)
        registration = self.redis.data[relay.client_key("c1")]
        self.assertEqual(registration["stream_id"], "8")
        self.assertEqual(registration["m3u_profile_id"], "80")
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))
        gen.close()
        self.assertEqual(mock_release.call_count, 2)
        self.assertFalse(self.redis.exists(relay.client_key("c1")))

    @patch.object(relay, "release_profile_slot")
    def test_connection_reset_reconnects(self, mock_release):
        reset = requests.exceptions.ChunkedEncodingError("connection reset")
        reopened = self._upstream([chunk(5 * PCR_HZ)], stream_id=7, profile_id=70)
        reopen = self._reopen(reopened)

        out = list(relay_generator(
            self._upstream([chunk(0), reset]), "c1", "chan", self.redis,
            reopen=reopen, now=self.clock,
        ))

        self.assertEqual(len(out), 2)
        self.assertEqual(reopen.calls[0], 7)
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))

    @patch.object(relay, "release_profile_slot")
    def test_reconnect_gives_up_after_the_give_up_time(self, mock_release):
        reopen = self._reopen(RelayUnavailable("nothing opens"))

        out = list(relay_generator(
            self._upstream([chunk(0)]), "c1", "chan", self.redis,
            reopen=reopen, now=self.clock,
        ))

        self.assertEqual(len(out), 1)
        mock_release.assert_called_once_with(70, self.redis)
        self.assertFalse(self.redis.exists(relay.client_key("c1")))

    @patch.object(relay, "release_profile_slot")
    def test_stream_that_keeps_closing_moves_to_next(self, _release):
        sessions = [self._upstream([chunk(0)]) for _ in range(3)]
        last = self._upstream([chunk(0)], stream_id=8, profile_id=80)
        reopen = self._reopen(*sessions[1:], last)

        list(relay_generator(
            sessions[0], "c1", "chan", self.redis, reopen=reopen, now=self.clock
        ))

        self.assertEqual(reopen.calls[:4], [7, 7, None, 8])
        self.assertEqual(self.redis.get(relay.dead_stream_key(7)), "keeps_closing")

    @patch.object(relay, "release_profile_slot")
    def test_bytes_pass_through_unchanged(self, mock_release):
        data = [chunk(i * PCR_HZ) for i in range(5)]
        upstream = self._upstream(data)
        out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertEqual(out, data)
        mock_release.assert_called_once_with(70, self.redis)
        self.assertFalse(self.redis.exists(relay.client_key("c1")))
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))

    @patch.object(relay, "release_profile_slot")
    def test_no_data_marks_stream_dead(self, mock_release):
        from urllib3.exceptions import ReadTimeoutError

        timeout = requests.exceptions.ConnectionError(ReadTimeoutError(None, None, "timed out"))
        upstream = self._upstream([chunk(0), timeout])
        out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertEqual(len(out), 1)
        self.assertEqual(self.redis.get(relay.dead_stream_key(7)), relay.DEAD_NO_DATA)
        mock_release.assert_called_once_with(70, self.redis)

    @patch.object(relay, "release_profile_slot")
    def test_connection_reset_ends_without_marking_dead(self, mock_release):
        reset = requests.exceptions.ChunkedEncodingError("connection reset")
        upstream = self._upstream([chunk(0), reset])
        out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertEqual(len(out), 1)
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))
        mock_release.assert_called_once_with(70, self.redis)

    @patch.object(relay, "release_profile_slot")
    def test_player_disconnect_releases_slot(self, mock_release):
        upstream = self._upstream([chunk(i * PCR_HZ) for i in range(10)])
        gen = relay_generator(upstream, "c1", "chan", self.redis, now=self.clock)
        next(gen)
        self.assertTrue(self.redis.exists(relay.client_key("c1")))
        gen.close()
        mock_release.assert_called_once_with(70, self.redis)
        upstream.response.close.assert_called()
        self.assertFalse(self.redis.exists(relay.client_key("c1")))
        self.assertFalse(self.redis.exists(relay.dead_stream_key(7)))

    @patch.object(relay, "release_profile_slot")
    def test_close_before_first_byte_releases_slot(self, mock_release):
        upstream = self._upstream([chunk(0)])
        body = relay.RelayStream(upstream, "c1", "chan", self.redis, now=self.clock)
        iter(body)
        body.close()
        mock_release.assert_called_once_with(70, self.redis)
        upstream.response.close.assert_called()

    @patch.object(relay, "release_profile_slot")
    def test_close_after_start_releases_slot_once(self, mock_release):
        upstream = self._upstream([chunk(i * PCR_HZ) for i in range(5)])
        body = relay.RelayStream(upstream, "c1", "chan", self.redis, now=self.clock)
        next(iter(body))
        body.close()
        mock_release.assert_called_once_with(70, self.redis)

    @patch.object(relay, "release_profile_slot")
    def test_stop_request_ends_stream(self, _release):
        upstream = self._upstream([chunk(i * PCR_HZ) for i in range(10)])
        relay.request_stop(self.redis, "c1")
        out = list(relay_generator(upstream, "c1", "chan", self.redis, now=self.clock))
        self.assertLess(len(out), 10)


class RelayViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _channel(self):
        channel = MagicMock(spec=Channel)
        channel.get_effective_name.return_value = "Chan"
        return channel

    def _request(self, query=""):
        request = self.factory.get(f"/proxy/ts/stream/chan-uuid{query}")
        request.user = MagicMock(is_authenticated=False)
        return request

    @patch("apps.proxy.live_proxy.views.close_old_connections")
    @patch("apps.proxy.live_proxy.views.network_access_allowed", return_value=True)
    @patch("apps.proxy.live_proxy.views.ProxyServer")
    @patch("apps.proxy.live_proxy.views.is_relay_profile", return_value=True)
    @patch("apps.proxy.live_proxy.views._handle_relay_stream")
    @patch("apps.proxy.live_proxy.views.get_stream_object")
    def test_relay_channel_uses_relay(self, mock_get, mock_handle, *_):
        from django.http import HttpResponse
        from apps.proxy.live_proxy.views import stream_ts

        mock_get.return_value = self._channel()
        mock_handle.return_value = HttpResponse("relayed")
        with patch(
            "apps.proxy.live_proxy.views.CoreSettings.get_default_output_format",
            return_value="mpegts",
        ):
            response = stream_ts(self._request(), "chan-uuid")
        self.assertEqual(response.content, b"relayed")
        mock_handle.assert_called_once()

    @patch("apps.proxy.live_proxy.views.close_old_connections")
    @patch("apps.proxy.live_proxy.views.network_access_allowed", return_value=True)
    @patch("apps.proxy.live_proxy.views.ProxyServer")
    @patch("apps.proxy.live_proxy.views.is_relay_profile", return_value=True)
    @patch("apps.proxy.live_proxy.views._handle_relay_stream")
    @patch("apps.proxy.live_proxy.views.ChannelService")
    @patch("apps.proxy.live_proxy.views.get_stream_object")
    def test_hls_request_skips_relay(self, mock_get, mock_service, mock_handle, *_):
        from apps.proxy.live_proxy.views import stream_ts

        mock_get.return_value = self._channel()
        mock_service.is_channel_unavailable_for_new_clients.return_value = True
        stream_ts(self._request("?output_format=hls"), "chan-uuid")
        mock_handle.assert_not_called()


class RelayOpenWaitTests(SimpleTestCase):
    def _handle(self, target):

        from apps.proxy.live_proxy import views

        pending = relay.spawn(target)
        with patch.object(views.relay, "spawn_open", return_value=pending), patch.object(
            views, "ProxyServer"
        ) as mock_server, fast_config(RELAY_START_WAIT_SECONDS=0.05):
            mock_server.get_instance.return_value.redis_client = FakeRedis()
            return views._handle_relay_stream(
                MagicMock(), "chan-uuid", "c1", None, "10.0.0.2", "PlayerUA"
            ), pending

    def test_slow_open_answers_right_away(self):
        import gevent

        upstream = MagicMock(stream_id=7, profile_id=70, content_type="video/mp2t")
        response, pending = self._handle(lambda: (gevent.sleep(0.3), upstream)[1])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "video/mp2t")
        with patch.object(relay, "release_profile_slot") as mock_release:
            response.close()
            pending.join()
            gevent.sleep(0)
            mock_release.assert_called_once_with(70, ANY)

    def test_fast_hls_open_uses_regular_proxy(self):
        def hls():
            raise RelayFallbackToProxy()

        response, _ = self._handle(hls)
        self.assertIsNone(response)

    def test_fast_failed_open_answers_503(self):
        def fail():
            raise RelayUnavailable("nothing opens")

        response, _ = self._handle(fail)
        self.assertEqual(response.status_code, 503)


class RelayConnectionTrackingTests(SimpleTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.redis.hset(
            relay.client_key("c9"),
            mapping={"user_id": "5", "connected_at": "100.0", "channel_id": "chan-uuid"},
        )

    def test_relay_viewer_counts_as_a_connection(self):
        from apps.proxy import utils

        with patch.object(utils.RedisClient, "get_client", return_value=self.redis):
            connections = utils.get_user_active_connections(5)
        self.assertEqual(
            connections,
            [{"media_id": "chan-uuid", "client_id": "c9", "connected_at": 100.0, "type": "relay"}],
        )

    def test_limit_termination_asks_relay_to_stop(self):
        from apps.proxy import utils

        connections = [
            {"media_id": "chan-uuid", "client_id": "c9", "connected_at": 100.0, "type": "relay"}
        ]
        with patch.object(utils.RedisClient, "get_client", return_value=self.redis), patch.object(
            utils.CoreSettings, "get_user_limits_settings", return_value={}
        ):
            self.assertTrue(utils.attempt_stream_termination(5, "new", connections))
        self.assertTrue(self.redis.exists(relay.stop_key("c9")))

    def test_vpn_guard_sees_relay_viewers(self):
        from apps.m3u import vpn_guard

        self.assertIn("relay:client:*", vpn_guard.ACTIVE_CONNECTION_PATTERNS)


class RelayStatsTests(SimpleTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        for client_id, connected_at, stream_id, sent in (
            ("c1", "100.0", "7", "1000000"),
            ("c2", "160.0", "8", "500000"),
        ):
            self.redis.hset(relay.client_key(client_id), mapping={
                "channel_id": "chan-uuid", "stream_id": stream_id,
                "m3u_profile_id": "70", "connected_at": connected_at,
                "ip_address": "10.0.0.2", "user_agent": "Player", "user_id": "5",
                "bytes": sent,
            })

    def _stats(self):
        with patch.object(relay, "relay_profile_id", return_value=3):
            return relay.relay_channel_stats(self.redis, now=lambda: 200.0)

    def test_one_entry_per_channel_shaped_like_live_stats(self):
        [entry] = self._stats()
        self.assertEqual(entry["channel_id"], "chan-uuid")
        self.assertTrue(entry["relay"])
        self.assertEqual(entry["stream_profile"], "3")
        self.assertEqual(entry["client_count"], 2)
        self.assertEqual(entry["started_at"], 100.0)
        self.assertEqual(entry["uptime"], 100.0)
        self.assertEqual(entry["total_bytes"], 1500000)
        self.assertEqual(entry["avg_bitrate"], "120.00 Kbps")
        # The newest viewer's stream is shown.
        self.assertEqual(entry["stream_id"], 8)
        self.assertEqual(entry["m3u_profile_id"], 70)
        self.assertEqual([c["client_id"] for c in entry["clients"]], ["c1", "c2"])
        self.assertEqual(entry["clients"][0]["ip_address"], "10.0.0.2")
        self.assertEqual(entry["clients"][0]["output_format"], "mpegts")

    def test_relay_viewers_join_a_live_card_of_the_same_channel(self):
        live = [{"channel_id": "chan-uuid", "client_count": 1, "clients": [{"client_id": "l1"}]}]
        merged = relay.merge_relay_stats(live, self._stats())
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["client_count"], 3)
        self.assertEqual([c["client_id"] for c in merged[0]["clients"]], ["l1", "c1", "c2"])

    def test_relay_only_channel_gets_its_own_card(self):
        merged = relay.merge_relay_stats([{"channel_id": "other"}], self._stats())
        self.assertEqual([e["channel_id"] for e in merged], ["other", "chan-uuid"])

    def test_stop_channel_asks_every_viewer(self):
        self.assertEqual(relay.stop_channel_clients(self.redis, "chan-uuid"), 2)
        self.assertTrue(self.redis.exists(relay.stop_key("c1")))
        self.assertTrue(self.redis.exists(relay.stop_key("c2")))
        self.assertEqual(relay.stop_channel_clients(self.redis, "other"), 0)

    def _post(self, view, channel_id, body=None):
        import json
        from rest_framework.test import APIRequestFactory, force_authenticate

        request = APIRequestFactory().post(
            f"/proxy/ts/x/{channel_id}", data=json.dumps(body or {}),
            content_type="application/json",
        )
        force_authenticate(request, user=MagicMock(is_authenticated=True, user_level=10))
        with patch("apps.accounts.permissions.network_access_allowed", return_value=True):
            return view(request, channel_id)

    @patch("apps.proxy.live_proxy.views.ChannelService")
    @patch("apps.proxy.live_proxy.views.ProxyServer")
    def test_stop_client_view_stops_a_relay_viewer(self, mock_server, mock_service):
        from apps.proxy.live_proxy.views import stop_client

        mock_server.get_instance.return_value.redis_client = self.redis
        response = self._post(stop_client, "chan-uuid", {"client_id": "c1"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.redis.exists(relay.stop_key("c1")))
        mock_service.stop_client.assert_not_called()

    @patch("apps.proxy.live_proxy.views.ChannelService")
    @patch("apps.proxy.live_proxy.views.ProxyServer")
    def test_stop_channel_view_stops_relay_viewers(self, mock_server, mock_service):
        from apps.proxy.live_proxy.views import stop_channel

        mock_server.get_instance.return_value.redis_client = self.redis
        mock_service.stop_channel.return_value = {"status": "error", "message": "not running"}
        response = self._post(stop_channel, "chan-uuid")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.redis.exists(relay.stop_key("c2")))
