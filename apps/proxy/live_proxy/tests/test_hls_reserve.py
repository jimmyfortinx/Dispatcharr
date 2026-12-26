"""Run the viewer accounting Lua against the same isolated Redis as HLS sessions."""

import json
import unittest
import uuid
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.output.hls import reserve, session
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.tests.test_hls_cold_start_lua import _connect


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

    def test_remint_and_late_response_do_not_restore_old_estimate(self):
        self.assertEqual(self.serve(6, 7, 8), 10.5)
        with patch.object(session.ConfigHelper, "get", return_value=60):
            token = session.mint_hls_session(self.redis, self.channel, "one")
        self.addCleanup(self.redis.delete, RedisKeys.hls_session(token))
        self.assertIsNone(self.serve(9, 10))
        key = RedisKeys.client_metadata(self.channel, "one")
        self.redis.delete(key)
        self.assertIsNone(self.serve(9, 10))
        self.assertFalse(self.redis.exists(key))
