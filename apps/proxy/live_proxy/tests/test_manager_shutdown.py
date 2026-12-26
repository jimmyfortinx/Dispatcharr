"""Intentional shutdown must not publish a stream failure during cleanup."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from apps.proxy.live_proxy.constants import ChannelMetadataField, ChannelState
from apps.proxy.live_proxy.input.manager import StreamManager
from apps.proxy.live_proxy.redis_keys import RedisKeys
from apps.proxy.live_proxy.server import ProxyServer
from apps.proxy.live_proxy.services.channel_service import ChannelService
from apps.proxy.live_proxy.tests.test_ghost_session_cleanup import make_proxy_server
from apps.proxy.live_proxy.tests.test_hls_cold_start_lua import _connect
from apps.proxy.live_proxy.views import _channel_setup_needed, _wait_for_remote_channel_ready


class StreamManagerShutdownTests(TestCase):
    def setUp(self):
        # The stand-in buffer has no media index. Pin the setting rather than
        # reading proxy settings, which another test may have left cached.
        self.enterContext(patch(
            'apps.proxy.live_proxy.input.manager.ConfigHelper.advanced_stream_analysis',
            return_value=False,
        ))
        self.redis = Mock()
        self.redis.get.return_value = b'test-worker'
        self.redis.hget.return_value = ChannelState.CONNECTING.encode()
        self.buffer = SimpleNamespace(
            channel_id='test-shutdown', redis_client=self.redis, stopping=False,
        )
        self.manager = StreamManager(
            self.buffer.channel_id, 'http://example.com/stream.ts', self.buffer,
            stream_id=1, worker_id='test-worker', channel_name='Shutdown test',
        )
        self.manager.max_retries = 1
        self.server = SimpleNamespace(
            stream_managers={self.manager.channel_id: self.manager},
            _live_stream_managers={self.manager.channel_id: self.manager},
            stream_buffers={self.manager.channel_id: self.buffer},
        )
        self.enterContext(patch.object(ProxyServer, 'get_instance', return_value=self.server))
        self.enterContext(patch.object(self.manager, '_monitor_health'))
        self.enterContext(patch.object(self.manager, '_ensure_owner_or_stop', return_value=True))
        self.enterContext(patch.object(self.manager, '_close_socket'))
        self.cleanup = self.enterContext(patch.object(self.manager, '_close_all_connections'))
        self.enterContext(patch.object(self.manager, '_try_next_stream_with_cooldown', return_value=False))
        self.enterContext(patch('apps.proxy.live_proxy.input.manager.close_old_connections'))
        self.db_connection = self.enterContext(patch('apps.proxy.live_proxy.input.manager.connection'))
        self.enterContext(patch('apps.proxy.live_proxy.input.manager.log_system_event'))
        self.establish = self.enterContext(
            patch.object(self.manager, '_establish_http_connection', return_value=False)
        )
        self.redis.reset_mock()

    def assert_no_failure_published(self):
        self.redis.hset.assert_not_called()
        self.redis.setex.assert_not_called()
        self.cleanup.assert_called_once_with()
        self.db_connection.close.assert_called_once_with()
        self.assertNotIn(self.manager.channel_id, self.server._live_stream_managers)

    def assert_failure_published(self):
        self.assertFalse(self.manager.stop_requested)
        self.assertEqual(self.manager.retry_count, 1)
        self.assertEqual(
            self.redis.hset.call_args.kwargs['mapping'][ChannelMetadataField.STATE],
            ChannelState.ERROR,
        )
        self.redis.setex.assert_called_once_with(
            RedisKeys.channel_stopping(self.manager.channel_id), 60, 'true',
        )

    def test_stop_cleans_up_without_writing_error_or_stopping_key(self):
        timer = Mock()
        self.manager._buffer_check_timers.append(timer)
        self.establish.return_value = True
        with patch.object(self.manager, '_process_stream_data', side_effect=self.manager.stop):
            self.manager.run()

        self.assertTrue(self.manager.stop_requested)
        timer.cancel.assert_called_once_with()
        self.assertEqual(self.manager._buffer_check_timers, [])
        self.assert_no_failure_published()

    def test_stop_clears_depth_error_silence_for_the_channel(self):
        """A restarted channel must be able to warn about a depth failure again."""
        from apps.proxy.live_proxy import init_buffer

        channel_id = self.manager.channel_id
        init_buffer._depth_error_logged.update({channel_id, 'other-channel'})
        self.addCleanup(init_buffer.clear_depth_error_log)

        self.manager.stop()

        self.assertNotIn(channel_id, init_buffer._depth_error_logged)
        self.assertIn('other-channel', init_buffer._depth_error_logged)

    def test_server_shutdown_signal_does_not_publish_failure(self):
        # stop_channel signals before scanning Redis, then joins/stops locally.
        # The manager can exit before the later call to manager.stop().
        def signal_shutdown():
            ProxyServer._signal_upstream_shutdown(self.server, self.manager.channel_id)

        self.establish.return_value = True
        with patch.object(self.manager, '_process_stream_data', side_effect=signal_shutdown):
            self.manager.run()

        self.assertTrue(self.buffer.stopping)
        self.assertTrue(self.manager.stop_requested)
        self.assert_no_failure_published()

    def test_exhausted_retries_still_publish_failure_for_owner(self):
        self.manager.run()
        self.assert_failure_published()

    def test_exhausted_retries_still_publish_failure_after_ownership_expires(self):
        self.redis.get.return_value = None
        self.manager.run()
        self.assert_failure_published()

    def test_failure_does_not_overwrite_a_new_owner(self):
        self.redis.get.return_value = b'new-worker'
        self.manager.run()
        self.assert_no_failure_published()

    def test_failure_does_not_overwrite_ownerless_active_stream(self):
        self.redis.get.return_value = None
        self.redis.hget.return_value = ChannelState.ACTIVE.encode()
        self.manager.run()
        self.assert_no_failure_published()


class FailedChannelCleanupTests(SimpleTestCase):
    """Exercise the owner monitor's failure claim against isolated Redis keys."""

    def setUp(self):
        self.redis = _connect()
        if self.redis is None:
            self.skipTest("Redis is not reachable")
        self.addCleanup(self.redis.close)
        self.channel = uuid.uuid4().hex
        self.server = make_proxy_server(self.redis)
        self.server.stream_managers[self.channel] = Mock()
        self.server.client_managers[self.channel] = Mock()
        self.enterContext(patch.object(ProxyServer, "get_instance", return_value=self.server))
        self.release = self.enterContext(patch.object(self.server, "_release_stream_resources"))
        self.enterContext(patch.object(self.server, "_log_channel_stop_event"))
        self.owner = RedisKeys.channel_owner(self.channel)
        self.metadata = RedisKeys.channel_metadata(self.channel)
        self.stopping = RedisKeys.channel_stopping(self.channel)
        self.failure = RedisKeys.recent_input_failure(self.channel)
        self.addCleanup(self.redis.delete, self.failure)
        self.clients = RedisKeys.clients(self.channel)
        self.addCleanup(self.redis.delete, self.owner, self.metadata, self.stopping, self.clients)
        self.redis.set(self.owner, self.server.worker_id)
        self.redis.sadd(self.clients, "viewer")
        self.snapshot = {"state": ChannelState.ERROR, "error_time": "1000.5"}
        self.redis.hset(self.metadata, mapping=self.snapshot)
        self.redis.setex(self.stopping, 60, "true")

    def test_error_releases_channel_while_viewer_is_still_registered(self):
        gated = []
        output = Mock()
        output.stop.side_effect = lambda: gated.append(
            ChannelService.is_channel_unavailable_for_new_clients(self.channel)
        )
        self.server.output_managers[self.channel] = {"hls": output}
        self.assertTrue(self.server._finish_failed_channel(self.channel, self.snapshot))
        self.assertEqual(gated, [True])
        self.release.assert_called_once_with(self.channel)
        self.assertFalse(self.redis.exists(self.owner, self.metadata, self.stopping, self.clients))
        self.assertTrue(0 < self.redis.ttl(self.failure) <= 60)
        self.assertFalse(ChannelService.is_channel_unavailable_for_new_clients(self.channel))
        self.assertTrue(_channel_setup_needed(self.server, self.channel)[0])
        follower = make_proxy_server(self.redis)
        follower.worker_id = "other-worker"
        ready = Barrier(2, timeout=5)

        def reconnect(server):
            ready.wait()
            return server.try_acquire_ownership(self.channel)

        workers = [self.server, follower]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reconnect, workers))
        self.assertEqual(results.count(True), 1)
        self.assertFalse(self.server._finish_failed_channel(self.channel, self.snapshot))
        self.assertEqual(self.redis.get(self.owner), workers[results.index(True)].worker_id)

    def test_stale_failure_cannot_stop_a_replacement_or_manual_shutdown(self):
        for state, timestamp, worker in (
            (ChannelState.ACTIVE, "1000.5", self.server.worker_id),
            (ChannelState.STOPPING, "1000.5", self.server.worker_id),
            (ChannelState.ERROR, "1000.6", self.server.worker_id),
            (ChannelState.ERROR, "1000.5", "other-worker"),
        ):
            with self.subTest(state=state, timestamp=timestamp, worker=worker):
                self.redis.hset(self.metadata, mapping={"state": state, "error_time": timestamp})
                self.redis.set(self.owner, worker)
                self.assertFalse(self.server._finish_failed_channel(self.channel, self.snapshot))
                self.assertEqual(self.redis.hget(self.metadata, "state"), state)
                self.assertTrue(self.redis.exists(self.stopping))
                self.assertFalse(self.redis.exists(self.failure))
        self.release.assert_not_called()

    def test_remote_wait_checks_live_lease_and_stop_marker_with_metadata(self):
        follower = make_proxy_server(self.redis)
        follower.worker_id = "other-worker"
        self.redis.delete(self.stopping, self.metadata)

        def publish(_delay):
            self.redis.hset(self.metadata, mapping={
                "state": ChannelState.CONNECTING, "owner": self.server.worker_id,
            })

        with patch("apps.proxy.live_proxy.views.gevent.sleep", side_effect=publish):
            self.assertTrue(_wait_for_remote_channel_ready(follower, self.channel))
        self.redis.setex(self.stopping, 60, "true")
        self.assertFalse(_wait_for_remote_channel_ready(follower, self.channel))
        self.redis.delete(self.stopping, self.metadata)
        with patch("apps.proxy.live_proxy.views.gevent.sleep", side_effect=lambda _: self.redis.delete(self.owner)):
            self.assertFalse(_wait_for_remote_channel_ready(follower, self.channel))

    def test_new_requests_stay_blocked_through_the_last_cleanup_page(self):
        self.server._stopping_channels.add(self.channel)
        blocked = []

        def scan(cursor, match, count):
            if match == RedisKeys.events_channel(self.channel):
                return 0, []
            if cursor == 0:
                return 1, [self.stopping, self.owner]
            blocked.append(bool(self.redis.exists(self.stopping)))
            return 0, [self.metadata, self.clients]

        with patch.object(self.redis, "scan", side_effect=scan):
            self.assertEqual(self.server._clean_redis_keys(self.channel), 4)
        self.assertEqual(blocked, [True])
        self.assertFalse(self.redis.exists(self.stopping))

    def test_waits_for_failure_signal_and_claims_each_failure_only_once(self):
        self.redis.delete(self.stopping)
        self.assertFalse(self.server._finish_failed_channel(self.channel, self.snapshot))
        self.redis.setex(self.stopping, 60, "true")
        with patch.object(self.server, "_coordinated_stop_channel") as stop:
            self.assertTrue(self.server._finish_failed_channel(self.channel, self.snapshot))
            self.assertFalse(self.server._finish_failed_channel(self.channel, self.snapshot))
        stop.assert_called_once_with(self.channel)
