"""Regression tests for bursty Stalker inputs and bounded provider failover."""

import time
from unittest.mock import Mock, patch

import gevent
from django.test import SimpleTestCase

from apps.proxy.live_proxy.input.stalker_recovery import StalkerRecovery
from apps.proxy.live_proxy.tests.test_health_reconnect import _make_manager
from apps.proxy.live_proxy.tests.test_hls_replay import TABLES, group
from apps.proxy.live_proxy.ts_clock import PTS_WRAP_SECONDS
from apps.proxy.ts_psi import TS_PACKET_SIZE


def burst(start, count=30, offset=0):
    return TABLES + b"".join(
        group(start + i, range(offset + i * 4, offset + i * 4 + 4))
        for i in range(count)
    )


def manager():
    return _make_manager(
        _stalker_recovery=StalkerRecovery(),
        _stable_connection_threshold=10,
        max_retries=5,
        connection_start_time=100,
        last_data_time=109.602,
        last_transport_failure={"reason": "chunk_read_timeout"},
        consecutive_read_timeouts=2,
        fast_reconnect_timeout_threshold=2,
        _connection_awaiting_data=False,
        _last_upstream_status=None,
        advanced_stream_analysis=False,
        input_headers={},
        user_agent="test-agent",
    )


class StalkerRecoveryTests(SimpleTestCase):
    def _timeout(self, sm, configured=5):
        sm.socket = Mock(spec=["fileno", "closed"], closed=False)
        sm.socket.fileno.return_value = 123
        with (
            patch("select.select", return_value=([], [], [])) as select,
            patch(
                "apps.proxy.live_proxy.input.manager.ConfigHelper.chunk_timeout",
                return_value=configured,
            ),
        ):
            self.assertFalse(sm.fetch_chunk())
        return select.call_args.args[3]

    def test_stable_stream_needs_two_short_reads_before_reconnecting(self):
        sm = manager()
        sm.consecutive_read_timeouts = 0
        sm._on_packets_received(burst(0))
        self.assertEqual(self._timeout(sm), 2.5)
        self.assertFalse(sm._should_trigger_fast_reconnect())
        self.assertEqual(self._timeout(sm), 2.5)
        self.assertTrue(sm._should_trigger_fast_reconnect())
        self.assertEqual(self._timeout(sm, configured=1), 1)

    def test_keep_normal_wait_for_short_recovery_replay_and_non_stalker(self):
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._stalker_recovery.opened()
        sm._on_packets_received(burst(100))
        self.assertEqual(self._timeout(sm), 5)
        sm._on_packets_received(burst(130, count=6, offset=125))
        self.assertEqual(self._timeout(sm), 5)
        sm._stalker_recovery = None
        self.assertEqual(self._timeout(sm), 5)

    @patch("apps.proxy.live_proxy.input.stalker_recovery.time")
    def test_recent_burst_gaps_get_margin_but_offline_time_does_not_count(self, clock):
        sm = manager()
        clock.monotonic.return_value = 100
        sm._on_packets_received(burst(0))
        clock.monotonic.return_value = 104.5
        sm._on_packets_received(burst(30, count=1, offset=120))
        self.assertEqual(self._timeout(sm), 3)
        sm._stalker_recovery.opened()
        clock.monotonic.return_value = 124.5
        sm._on_packets_received(burst(31, count=15, offset=130))
        self.assertEqual(self._timeout(sm), 3)
        for i in range(8):
            clock.monotonic.return_value += 1.5
            sm._on_packets_received(burst(46 + i, count=1, offset=190 + i * 4))
        self.assertEqual(self._timeout(sm), 2.5)

    @patch("apps.proxy.live_proxy.input.stalker_recovery.time")
    def test_short_resumption_preserves_time_for_second_retry(self, clock):
        clock.monotonic.return_value = 100
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        state = sm._stalker_recovery
        state.opened()
        clock.monotonic.return_value = 103
        sm._on_packets_received(burst(30, count=7, offset=130))
        self.assertAlmostEqual(state.seconds, 6.75)
        clock.monotonic.return_value = 107
        self.assertEqual(state.remaining(), 17)
        clock.monotonic.return_value = 118.6
        sm._last_failure_time = time.time() - sm._retry_window_seconds - 1
        self.assertEqual(sm._record_connection_failure(), 2)
        self.assertAlmostEqual(state.remaining(), 8.15)
        state.opened()
        sm._on_packets_received(burst(90, count=7, offset=130))
        clock.monotonic.return_value = 126.75
        self.assertTrue(sm._recovery_exhausted())

    @patch("apps.proxy.live_proxy.input.stalker_recovery.time")
    def test_early_close_does_not_bank_unplayed_video(self, clock):
        clock.monotonic.return_value = 100
        state = StalkerRecovery()
        state.feed(burst(0))
        state.failed()
        state.opened()
        clock.monotonic.return_value = 103
        state.feed(burst(30, count=7, offset=130))
        clock.monotonic.return_value = 104
        state.failed()
        self.assertEqual(state.remaining(), 17)
        clock.monotonic.return_value = 105
        self.assertEqual(state.remaining(), 16)

    def _feed_as_buffer(self, state, data, packets_per_read=43):
        """Feed whole 188-byte blocks counted from the first byte, as StreamBuffer does."""
        size = packets_per_read * TS_PACKET_SIZE
        usable = len(data) - len(data) % TS_PACKET_SIZE
        for pos in range(0, usable, size):
            state.feed(data[pos:min(pos + size, usable)])

    def test_unaligned_start_counts_the_same_video(self):
        video = burst(0)
        aligned = StalkerRecovery()
        self._feed_as_buffer(aligned, video)
        self.assertGreater(aligned.seconds, 29)
        # A cut-off last packet cannot be read, so end on one without video.
        video += TABLES
        cases = {
            "text preamble": b"PHP\n" + video,
            "stray sync byte first": b"\x47abc" + video,
            "long preamble": b"<html>" * 500 + video,
            "starts mid-packet": video[100:],
        }
        for name, data in cases.items():
            for packets_per_read in (1, 2, 43):
                with self.subTest(name, packets_per_read=packets_per_read):
                    state = StalkerRecovery()
                    self._feed_as_buffer(state, data, packets_per_read)
                    self.assertTrue(state.established)
                    self.assertAlmostEqual(state.seconds, aligned.seconds)

    def test_unaligned_stream_that_ends_abruptly_misses_one_picture_at_most(self):
        # The buffer never completes the block that holds the last packet.
        state = StalkerRecovery()
        self._feed_as_buffer(state, b"PHP\n" + burst(0))
        self.assertGreaterEqual(state.seconds, 29.5)

    def test_connection_of_two_aligned_packets_opens_the_retry_budget(self):
        picture = group(0, [1])
        self.assertEqual(len(picture), 2 * TS_PACKET_SIZE)
        for packets_per_read in (1, 2):
            with self.subTest(packets_per_read=packets_per_read):
                state = StalkerRecovery()
                self._feed_as_buffer(state, picture, packets_per_read)
                state.failed()
                self.assertTrue(state.established)
                self.assertIsNotNone(state.deadline)

    def test_two_stray_sync_bytes_do_not_hide_the_first_picture(self):
        # 0x47 in the preamble, and again 188 bytes later inside a payload.
        first = bytearray(group(0, [1]))
        first[184] = 0x47
        data = b"Gabc" + bytes(first) + TABLES * 2
        for packets_per_read in (1, 2, 43):
            with self.subTest(packets_per_read=packets_per_read):
                state = StalkerRecovery()
                self._feed_as_buffer(state, data, packets_per_read)
                self.assertTrue(state.established)

    def test_each_connection_finds_its_own_packet_boundary(self):
        state = StalkerRecovery()
        self._feed_as_buffer(state, b"PHP\n" + burst(0) + TABLES)
        state.opened()
        self._feed_as_buffer(state, b"longer preamble" + burst(30, offset=130) + TABLES)
        self.assertAlmostEqual(state.seconds, 29.75)

    def test_recovers_when_the_packet_boundary_moves(self):
        state = StalkerRecovery()
        self._feed_as_buffer(
            state, burst(0) + b"junk" + burst(30, offset=130) + TABLES
        )
        self.assertGreater(state.seconds, 59)

    def test_data_without_packets_is_not_retained(self):
        state = StalkerRecovery()
        for _ in range(50):
            state.feed(b"x" * TS_PACKET_SIZE * 43)
        self.assertFalse(state.established)
        self.assertLessEqual(len(state._tail), 2 * TS_PACKET_SIZE)

    def test_retry_requests_short_watchdog(self):
        sm = manager()
        with patch(
            "apps.proxy.live_proxy.input.manager.get_stream_info_for_switch",
            return_value={"error": "portal unavailable"},
        ) as resolve:
            sm._refresh_runtime_stream_url()
        self.assertTrue(resolve.call_args.kwargs["reconnect"])

    def test_selects_only_stalker_and_resets_when_switching_inputs(self):
        sm = manager()
        with patch(
            "apps.proxy.live_proxy.input.manager.Stream.objects.filter"
        ) as streams:
            streams.return_value.exists.side_effect = [True, False]
            sm._configure_stalker_recovery()
            streams.assert_called_once_with(pk=100, m3u_account__account_type="STALKER")
            sm.buffer.on_packets_received(burst(0))
            sm._configure_stalker_recovery()
            self.assertTrue(sm._prefer_same_stream())
            sm.current_stream_id = 200
            sm._configure_stalker_recovery()
            self.assertFalse(sm._prefer_same_stream())
            self.assertIsNone(sm.buffer.on_packets_received)

    def test_recovery_fails_over_when_budget_runs_out_during_backoff(self):
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        sm._stalker_recovery.deadline = time.monotonic() - 1
        with patch.object(sm, "_refresh_runtime_stream_url") as refresh:
            self.assertFalse(sm._refresh_retry_url())
            refresh.assert_not_called()

    def test_fast_dump_counts_video_instead_of_wall_time(self):
        sm = manager()
        data = burst(PTS_WRAP_SECONDS - 4)
        for i in range(0, len(data), 188 * 3):
            sm._on_packets_received(data[i : i + 188 * 3])
        self.assertAlmostEqual(sm._stable_connection_time(), 29.75)
        self.assertTrue(sm._should_trigger_fast_reconnect())

    def test_repeated_payload_with_reset_clock_is_not_stable(self):
        sm = manager()
        sm._on_packets_received(burst(12))
        sm._stalker_recovery.opened()
        sm._on_packets_received(burst(0))
        sm.last_data_time = 150
        self.assertEqual(sm._stable_connection_time(), 0)
        sm._on_packets_received(burst(1000, count=2, offset=121))
        self.assertAlmostEqual(sm._stable_connection_time(), 1.75)

    def test_no_video_or_non_stalker_keeps_normal_rules(self):
        sm = manager()
        sm._on_packets_received(TABLES)
        self.assertFalse(sm._prefer_same_stream())
        self.assertFalse(sm._should_trigger_fast_reconnect())
        sm._stalker_recovery = None
        self.assertAlmostEqual(sm._stable_connection_time(), 9.602)

    def test_initial_startup_silence_switches_but_a_reopen_retries(self):
        sm = manager()
        sm.healthy = True
        sm._request_startup_stream_switch(now=120)
        self.assertTrue(sm.needs_stream_switch)
        sm.needs_stream_switch = False
        sm._on_packets_received(burst(0))
        sm._stalker_recovery.opened()
        sm._request_startup_stream_switch(now=120)
        self.assertTrue(sm.needs_reconnect)
        self.assertFalse(sm.needs_stream_switch)

    def test_portal_refresh_and_socket_share_a_deadline(self):
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        state = sm._stalker_recovery
        state.deadline = time.monotonic() + 0.02
        with patch.object(
            sm, "_refresh_runtime_stream_url", side_effect=lambda **kw: gevent.sleep(1)
        ):
            self.assertFalse(sm._refresh_retry_url())
        self.assertEqual(state.remaining(), 0)
        state.opened()
        sm.socket = object()
        self.assertFalse(sm.fetch_chunk())
        self.assertTrue(sm.needs_reconnect)
        sm._clear_connection_failure_history()
        self.assertIsNone(state.remaining())

    def _run_retries(self, sm, resolutions):
        opens = []

        def establish():
            sm._stalker_recovery.opened()
            sm.connected = True
            opens.append((sm.current_stream_id, sm.url, sm.input_headers))
            return True

        def process():
            sm._on_packets_received(burst(10 * len(opens)))
            sm.needs_reconnect = True
            sm.connected = False

        with (
            patch.object(sm, "_monitor_health"),
            patch.object(sm, "_ensure_owner_or_stop", return_value=True),
            patch.object(sm, "_close_all_connections"),
            patch.object(sm, "_close_socket"),
            patch.object(sm, "_establish_http_connection", side_effect=establish),
            patch(
                "apps.proxy.live_proxy.input.manager.get_stream_info_for_switch",
                side_effect=resolutions,
            ) as refresh,
            patch.object(sm, "_process_stream_data", side_effect=process),
            patch.object(
                sm, "_try_next_stream_with_cooldown", return_value=False
            ) as switch,
            patch("apps.proxy.live_proxy.input.manager.gevent.sleep"),
            patch("apps.proxy.live_proxy.input.manager.log_system_event"),
            patch("apps.proxy.live_proxy.input.manager.close_old_connections"),
        ):
            sm.run()
        self.assertEqual(refresh.call_count, len(resolutions))
        switch.assert_called_once()
        return opens

    def test_real_retry_loop_replay_cannot_reset_budget(self):
        sm = manager()
        headers = {"X-Session": "renewed"}
        opens = self._run_retries(sm, [{"url": sm.url, "input_headers": headers}] * 3)
        self.assertEqual(opens, [(100, sm.url, {})] + [(100, sm.url, headers)] * 3)

    def test_failed_link_refresh_skips_stale_socket_and_retries_portal(self):
        sm = manager()
        original = sm.url
        new = "http://example.com/new.ts"
        opens = self._run_retries(sm, [{"error": "timeout"}] * 2 + [{"url": new}])
        self.assertEqual(opens, [(100, original, {}), (100, new, {})])

    def test_three_failed_refreshes_switch_without_reopening_old_link(self):
        sm = manager()
        opens = self._run_retries(sm, [{"error": "timeout"}, {"url": ""}, {}])
        self.assertEqual(opens, [(100, sm.url, {})])

    def test_lower_configured_attempt_limit_still_applies(self):
        sm = manager()
        sm.max_retries = 3
        opens = self._run_retries(sm, [{"error": "timeout"}, {"url": ""}])
        self.assertEqual(opens, [(100, sm.url, {})])

    @patch("apps.proxy.live_proxy.input.stalker_recovery.time")
    def test_third_refresh_only_gets_the_remaining_time(self, clock):
        sm = manager()
        clock.monotonic.return_value = 100
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        with patch("apps.proxy.live_proxy.input.manager.gevent.sleep"):
            clock.monotonic.return_value = 105.25
            self.assertTrue(sm._retry_failed_link_refresh())
            clock.monotonic.return_value = 110.75
            self.assertTrue(sm._retry_failed_link_refresh())
        clock.monotonic.return_value = 111.5
        with (
            patch("apps.proxy.live_proxy.input.manager.gevent.Timeout") as timeout,
            patch.object(sm, "_refresh_runtime_stream_url", return_value=True),
        ):
            self.assertTrue(sm._refresh_retry_url())
            timeout.assert_called_once_with(8.5, False)
        self.assertEqual(sm._stalker_recovery.deadline, 120)

    def test_skip_third_refresh_if_backoff_would_exhaust_budget(self):
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        sm._record_connection_failure()
        sm._stalker_recovery.deadline = time.monotonic() + 0.5
        with patch("apps.proxy.live_proxy.input.manager.gevent.sleep") as sleep:
            self.assertFalse(sm._retry_failed_link_refresh())
            sleep.assert_not_called()

    def test_non_stalker_refresh_remains_best_effort(self):
        sm = manager()
        sm._stalker_recovery = None
        with patch.object(sm, "_refresh_runtime_stream_url", return_value=False):
            self.assertTrue(sm._refresh_retry_url())

    def test_failed_refresh_cannot_extend_deadline_with_backoff(self):
        sm = manager()
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        sm._stalker_recovery.deadline = time.monotonic() + 0.2
        with patch("apps.proxy.live_proxy.input.manager.gevent.sleep") as sleep:
            self.assertFalse(sm._retry_failed_link_refresh())
            sleep.assert_not_called()

    def test_health_reconnect_does_not_open_unconfirmed_url(self):
        sm = manager()
        with (
            patch.object(sm, "_log_reconnect_diagnostics"),
            patch.object(
                sm, "_refresh_runtime_stream_url", return_value=False
            ) as refresh,
            patch.object(sm, "_establish_http_connection") as connect,
            patch.object(sm, "_close_connection") as close,
        ):
            self.assertFalse(sm._attempt_reconnect())
        refresh.assert_called_once_with(reason="health_reconnect")
        close.assert_not_called()
        connect.assert_not_called()

    @patch("apps.proxy.live_proxy.input.manager.minimum_reserve", return_value=28)
    def test_reserve_permits_only_one_extra_link_request(self, _estimate):
        sm = manager()
        original = sm.url
        new = "http://example.com/new.ts"
        opens = self._run_retries(sm, [{"error": "timeout"}] * 3 + [{"url": new}])
        self.assertEqual(opens, [(100, original, {}), (100, new, {})])

    @patch("apps.proxy.live_proxy.input.manager.minimum_reserve", return_value=10)
    def test_switch_margin_never_grants_extra_attempt(self, _estimate):
        sm = manager()
        self._run_retries(sm, [{"error": "timeout"}] * 3)

    @patch("apps.proxy.live_proxy.input.manager.minimum_reserve", return_value=38)
    def test_seek_during_backoff_revokes_extension(self, estimate):
        sm = manager()
        sm._on_packets_received(burst(0))
        for _ in range(4):
            sm._record_connection_failure()
        self.assertFalse(sm._recovery_exhausted())
        estimate.return_value = None
        with patch.object(sm, "_refresh_runtime_stream_url") as resolve:
            self.assertFalse(sm._refresh_retry_url())
            resolve.assert_not_called()

    @patch("apps.proxy.live_proxy.input.stalker_recovery.time")
    def test_estimate_has_margin_and_fixed_ceiling(self, clock):
        clock.monotonic.return_value = 100
        state = StalkerRecovery()
        state.feed(burst(0))
        state.failed()
        state.set_reserve(40, 1)
        self.assertEqual(state.remaining(), 30)
        clock.monotonic.return_value = 117
        state.set_reserve(14, 4)
        self.assertEqual(state.remaining(), 4)
        state.set_reserve(45, 4)
        self.assertEqual(state.remaining(), 28)
        clock.monotonic.return_value = 145
        self.assertEqual(state.remaining(), 0)
