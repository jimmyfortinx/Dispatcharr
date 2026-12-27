"""Run the viewer accounting Lua against the same isolated Redis as HLS sessions."""

import json
import unittest
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.output.hls import reserve, session
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.tests.test_hls_cold_start_lua import _connect
from apps.proxy.live_proxy.tests.test_stalker_recovery import burst, manager


class ViewerReserveTests(SimpleTestCase):
    def setUp(self):
        self.redis = _connect()
        if self.redis is None:
            raise unittest.SkipTest("Redis is not reachable")
        self.channel = uuid.uuid4().hex
        self.clients = RedisKeys.clients(self.channel)
        self.playlist = RedisKeys.output_playlist(self.channel, "hls")
        self.addCleanup(self.redis.delete, self.clients, self.playlist)
        self.clock = self.enterContext(patch.object(reserve, "time"))
        self.clock.time.return_value = 1000
        self.viewer("one")
        self.publish(10)

    def viewer(self, name, fmt="hls"):
        key = RedisKeys.client_metadata(self.channel, name)
        self.addCleanup(self.redis.delete, key)
        self.redis.sadd(self.clients, name)
        self.redis.hset(
            key,
            mapping={
                "output_format": fmt,
                "last_active": "1000",
                "hls_token": name,
            },
        )
        return key

    def publish(self, end):
        self.redis.set(
            self.playlist,
            json.dumps(
                {
                    "ts": self.clock.time(),
                    "window": [{"seq": i, "dur": 3.5} for i in range(1, end + 1)],
                }
            ),
        )

    def serve(self, *seqs, name="one"):
        for seq in seqs:
            reserve.record_segment(self.redis, self.channel, name, "hls", name, seq)
        return reserve.minimum_reserve(self.redis, self.channel)

    def diagnostics(self, reason, redis=None):
        details = {}
        result = reserve.minimum_reserve(redis or self.redis, self.channel, diagnostics=details)
        self.assertEqual(result, reserve.minimum_reserve(self.redis, self.channel))
        self.assertEqual(details["reason"], reason)
        return details

    def test_lag_and_activity_are_measured_at_different_times(self):
        self.serve(1, 2, 3, 4, 5)
        self.clock.time.return_value += 2
        self.serve(6, 6)
        self.publish(15)
        self.clock.time.return_value += 3
        key = RedisKeys.client_metadata(self.channel, "one")
        self.redis.hset(key, "last_active", self.clock.time())
        details = self.diagnostics("behind_live")
        self.assertEqual(details["requested"], 6)
        self.assertEqual(details["published_at_request"], 10)
        self.assertEqual(details["behind_at_request"], 4)
        self.assertEqual(details["raw_s"], 16)
        self.assertEqual(details["run"], 6)
        self.assertEqual(details["duplicates"], 1)
        self.assertEqual(details["active_age_s"], 0)
        self.assertEqual(details["segment_age_s"], 3)
        self.assertEqual(details["interval_s"], 2)
        self.assertEqual(details["duration_s"], 3.5)
        self.serve(7, 8, 9, 10, 11, 12, 13)
        self.diagnostics("ok")
        self.clock.time.return_value += 13
        self.diagnostics("stale_activity")

    def test_restart_reason_distinguishes_expiry_gap_and_replay(self):
        self.serve(5, 6, 7)
        self.clock.time.return_value += 11
        self.serve(8)
        self.assertEqual(self.diagnostics("short_run")["restart"], "expired")
        self.serve(10)
        self.assertEqual(self.diagnostics("short_run")["restart"], "gap")
        self.serve(9)
        details = self.diagnostics("short_run")
        self.assertEqual((details["requested"], details["high"]), (9, 10))
        self.assertEqual(details["restart"], "backward")
        reserve.record_segment(
            self.redis, self.channel, "one", "hls", "one", 10, available=False
        )
        self.assertEqual(self.diagnostics("short_run")["restart"], "missing")
        self.serve(11)
        self.assertEqual(self.diagnostics("short_run")["restart"], "invalid_playlist")

    def test_depleted_reserve_is_zero_until_a_new_segment_restarts_the_run(self):
        self.serve(6, 7, 8)
        self.clock.time.return_value += 11
        self.assertEqual(self.serve(8), 0)
        self.assertEqual(self.diagnostics("ok")["raw_s"], -0.5)
        self.serve(9)
        self.assertEqual(self.diagnostics("short_run")["restart"], "expired")

    def test_diagnostics_choose_the_limiting_viewer_and_ignore_bad_extra_fields(self):
        self.serve(4, 5, 6, 7, 8, 9, 10)
        key = self.viewer("private-viewer")
        self.serve(8, 9, 10, name="private-viewer")
        self.redis.hset(key, mapping={"hls_new_at": "bad", "hls_restart": "private-token"})
        details = self.diagnostics("ok")
        self.assertEqual(details["viewers"], 2)
        self.assertEqual(details["raw_s"], 10.5)
        self.assertEqual(details["segment_age_s"], "-")
        self.assertNotIn("private", str(details))
        self.viewer("three", "mpegts")
        self.assertEqual(self.diagnostics("non_hls")["viewers"], 3)

    def test_diagnostics_only_appear_on_reported_recovery_decisions(self):
        sm = manager()
        sm.channel_id = self.channel
        sm.buffer.redis_client = self.redis
        sm._on_packets_received(burst(0))
        self.serve(1, 2, 3, 4, 5)
        with self.assertLogs("live_proxy.manager", level="INFO") as logs:
            sm._record_connection_failure()
            sm._update_hls_reserve()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("estimate=unknown", logs.output[0])
        self.assertIn("reason=behind_live", logs.output[0])
        self.assertIn("behind_at_request=5", logs.output[0])
        self.assertEqual(sm._stalker_recovery.retry_limit, 3)
        self.serve(6, 7, 8)
        with self.assertLogs("live_proxy.manager", level="INFO") as logs:
            sm._update_hls_reserve(report=True)
        self.assertIn("estimate=28.00s", logs.output[0])
        self.assertIn("reason=ok", logs.output[0])
        self.assertEqual(sm._stalker_recovery.retry_limit, 4)

    def test_duplicate_and_rewind_never_credit_history(self):
        self.assertEqual(self.serve(5, 6, 7, 8, 9, 10), 21)
        self.clock.time.return_value += 2
        self.assertEqual(self.serve(10), 19)
        self.assertIsNone(self.serve(5, 6, 7, 8, 9, 10))
        self.publish(13)
        self.assertIsNone(self.serve(11, 12))
        self.assertEqual(self.serve(13), 10.5)

    def test_jump_to_live_and_pause_discard_old_estimate(self):
        self.assertEqual(self.serve(6, 7, 8), 10.5)
        self.assertIsNone(self.serve(10))
        self.publish(13)
        self.assertEqual(self.serve(11, 12), 10.5)
        self.clock.time.return_value += 11
        self.assertIsNone(self.serve(13))

    def test_expired_request_invalidates_reserve_without_moving_high_water_mark(self):
        self.assertEqual(self.serve(6, 7, 8), 10.5)
        reserve.record_segment(
            self.redis, self.channel, "one", "hls", "one", 1, available=False
        )
        self.assertIsNone(self.serve(6, 7, 8))

    def test_binary_redis_connection_reads_same_estimate_as_session_client(self):
        self.assertEqual(self.serve(6, 7, 8), 10.5)
        config = self.redis.connection_pool.connection_kwargs
        binary = type(self.redis)(**{k: config[k] for k in ("host", "port", "db")})
        self.addCleanup(binary.close)
        self.assertEqual(reserve.minimum_reserve(binary, self.channel), 10.5)
        self.assertEqual(self.diagnostics("ok", binary)["restart"], "initial")

    def test_slowest_viewer_controls_extension_and_mixed_formats_disable_it(self):
        self.assertEqual(self.serve(4, 5, 6, 7, 8, 9, 10), 24.5)
        self.viewer("two")
        self.assertIsNone(self.serve(8, 9, name="two"))
        self.assertEqual(self.serve(10, name="two"), 10.5)
        self.viewer("three", "mpegts")
        self.assertIsNone(self.serve())

    def test_stale_session_or_lagging_viewer_cannot_extend(self):
        self.assertIsNone(self.serve(1, 2, 3, 4, 5))
        self.assertEqual(self.serve(6, 7, 8), 28)
        self.clock.time.return_value += 13
        self.assertIsNone(self.serve())

    def advance(self, seconds):
        self.clock.time.return_value += seconds
        self.redis.hset(RedisKeys.client_metadata(self.channel, "one"), "last_active", self.clock.time())

    def test_live_viewer_keeps_only_served_credit_during_a_publication_burst(self):
        # Replay the observed lag progression: 2, 7, 6, 4, 3 segments.
        self.assertEqual(self.serve(1, 2, 3, 4, 5, 6, 7, 8), 28)
        self.advance(12)
        self.publish(16)
        self.assertEqual(self.serve(9), 19.5)
        details = self.diagnostics("catchup")
        self.assertEqual(details["lag_s"], 24.5)
        self.assertEqual(details["near_age_s"], 12)
        self.advance(4)
        self.assertEqual(self.serve(10), 19)
        self.advance(5)
        self.assertEqual(self.serve(11, 12), 21)
        self.advance(5)
        self.assertEqual(self.serve(13), 19)
        self.advance(2)
        self.assertEqual(self.serve(13), 17)
        self.assertEqual(self.diagnostics("catchup")["near_age_s"], 28)
        self.assertEqual(self.serve(14), 21)
        self.diagnostics("ok")

    def test_catchup_needs_fresh_new_segments_and_expires_even_with_playlist_activity(self):
        self.serve(1, 2, 3, 4, 5, 6, 7, 8)
        self.publish(16)
        self.serve(9)
        self.advance(13)
        self.assertIsNone(self.serve(9))
        self.diagnostics("stale_segment")
        for seq in range(10, 21):
            self.advance(3)
            self.publish(seq + 4)
            self.serve(seq)
        self.assertIsNone(self.serve())
        self.diagnostics("behind_live")

    def test_catchup_requires_a_recent_near_live_run_and_bounded_media_lag(self):
        self.serve(6, 7, 8)
        self.publish(19)
        self.assertIsNone(self.serve(9))  # 35 seconds behind
        self.assertIsNone(self.serve(11, 12, 13))  # gap
        self.serve(14, 15, 16, 17)
        self.publish(25)
        self.assertIsNone(self.serve(13, 14, 15, 16, 17, 18, 19, 20))  # rewind
        self.assertIsNone(self.serve(21, 22))
        self.assertIsNotNone(self.serve(23))

    def test_catchup_does_not_override_another_viewer_or_the_switch_margin(self):
        self.serve(6, 7, 8)
        self.advance(5)
        self.publish(16)
        self.assertEqual(self.serve(9), 9)
        sm = manager()
        sm.channel_id = self.channel
        sm.buffer.redis_client = self.redis
        sm._on_packets_received(burst(0))
        sm._record_connection_failure()
        self.assertEqual(sm._stalker_recovery.retry_limit, 3)
        self.serve(10)
        sm._update_hls_reserve()
        self.assertEqual(sm._stalker_recovery.retry_limit, 4)
        self.viewer("two")
        self.assertIsNone(self.serve(7, 8, 9, name="two"))
        sm._update_hls_reserve()
        self.assertEqual(sm._stalker_recovery.retry_limit, 3)

    def test_invalid_duration_between_request_and_live_invalidates_catchup(self):
        self.serve(6, 7, 8)
        self.publish(16)
        state = json.loads(self.redis.get(self.playlist))
        state["window"][-2]["dur"] = 0
        self.redis.set(self.playlist, json.dumps(state))
        self.assertIsNone(self.serve(9))
        self.assertEqual(self.diagnostics("short_run")["restart"], "invalid_playlist")
        self.publish(16)
        self.assertIsNone(self.serve(10, 11, 12))
        self.diagnostics("behind_live")

    def test_remint_and_late_response_do_not_restore_old_estimate(self):
        self.assertEqual(self.serve(6, 7, 8, 8), 10.5)
        with patch.object(session.ConfigHelper, "get", return_value=60):
            token = session.mint_hls_session(self.redis, self.channel, "one")
        self.addCleanup(self.redis.delete, RedisKeys.hls_session(token))
        self.assertIsNone(self.serve(9, 10))
        key = RedisKeys.client_metadata(self.channel, "one")
        self.assertFalse(any(self.redis.hmget(key, *reserve._DIAGNOSTIC_FIELDS)))
        self.assertFalse(any(self.redis.hmget(key, "hls_near_at", "hls_lag_s", "hls_new_at")))
        self.redis.delete(key)
        self.assertIsNone(self.serve(9, 10))
        self.assertFalse(self.redis.exists(key))
