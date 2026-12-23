"""The player owns retries. Only the server knows the resolved provider URL."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gevent
from django.test import RequestFactory, SimpleTestCase

from apps.channels.models import Channel
from apps.proxy.live_proxy import views
from apps.proxy.live_proxy import vpn_redirect as vpn
from apps.proxy.live_proxy.tests.test_relay import FakeRedis
from core.models import StreamProfile, is_vpn_redirect_profile


class VPNRedirectTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.redis = FakeRedis()
        self.redis.lock = MagicMock()
        self.lease = self.redis.lock.return_value
        self.lease.acquire.return_value = True
        self.channel = MagicMock(spec=Channel, uuid="abc")
        self.channel.get_stream_profile.return_value = StreamProfile(
            pk=9, name="VPN Redirect", locked=True
        )
        self.profile = SimpleNamespace(id=63)
        self.stream = SimpleNamespace(id=123)
        self.mock(
            vpn.ProxyServer, "get_instance", SimpleNamespace(redis_client=self.redis)
        )
        self.mock(views, "network_access_allowed", True)
        self.mock(views, "get_stream_object", self.channel)
        self.mock(views.CoreSettings, "get_default_output_format", "mpegts")
        self.mock(
            vpn.Channel.objects, "select_related"
        ).return_value.filter.return_value.first.return_value = self.channel
        self.candidates = self.mock(
            vpn.relay, "ordered_candidates", [(self.stream, [self.profile])]
        )
        self.resolve = self.mock(
            vpn.relay, "_resolve_url", ("http://media/private", {"Cookie": "mac"})
        )
        self.reserve = self.mock(vpn, "reserve_profile_slot", (True, 1, None))
        self.release = self.mock(vpn, "release_profile_slot")
        self.launch = self.mock(vpn, "_launch")
        self.watch = self.mock(vpn, "_watch")

    def mock(self, obj, name, *args):
        p = patch.object(obj, name)
        result = p.start()
        self.addCleanup(p.stop)
        if args:
            result.return_value = args[0]
        return result

    def mint(self, force=False):
        request = self.factory.get("/proxy/ts/stream/abc", HTTP_USER_AGENT="Player")
        view = views.stream_ts_redirect if force else views.stream_ts
        response = view(request, "abc")
        self.assertEqual(response.status_code, 302)
        self.assertRegex(response.url, r"^/proxy/ts/vpn/[a-zA-Z0-9_-]{32}\.ts$")
        self.assertNotIn("media/private", str(response.headers))
        self.reserve.assert_not_called()
        self.launch.assert_not_called()
        return response.url.split("/")[-1].split(".")[0]

    def play(self, token, ip="127.0.0.1", head=False):
        method = self.factory.head if head else self.factory.get
        response = vpn.playback(method("/", REMOTE_ADDR=ip), token)
        gevent.sleep(0)
        return response

    def test_locked_only(self):
        self.assertFalse(is_vpn_redirect_profile(StreamProfile(name="VPN Redirect")))
        self.assertEqual(
            self.channel.get_stream_profile().build_command("url", "ua"), []
        )

    def test_forced_redirect_stays_local(self):
        self.mint(force=True)

    def test_reuse_only_when_player_requests_again(self):
        token = self.mint()
        for attempt in [1, 2]:
            response = self.play(token)
            self.assertRegex(response["X-Accel-Redirect"], r"^/_vpn/[a-f0-9]{32}$")
            self.assertEqual(self.launch.call_count, attempt)
            self.assertEqual(self.release.call_count, attempt)
            self.assertEqual(self.lease.release.call_count, attempt)
            self.assertFalse(list(self.redis.scan_iter("relay:client:*")))
        self.resolve.assert_called_once_with(self.stream, self.profile, "Player")
        self.assertEqual(
            json.loads(self.redis.get(f"vpn:session:{token}"))["attempt"], 2
        )

    def test_head_expired_ip_changed_and_overlap_never_open(self):
        token = self.mint()
        self.assertEqual(self.play(token, head=True).status_code, 200)
        self.assertEqual(self.play("gone").status_code, 410)
        self.assertEqual(self.play(token, ip="10.1.2.3").status_code, 403)
        self.lease.acquire.return_value = False
        self.assertEqual(self.play(token).status_code, 409)
        self.reserve.assert_not_called()

    def test_revoked_profile_and_channel_change(self):
        token = self.mint()
        self.candidates.return_value = []
        self.assertEqual(self.play(token).status_code, 403)
        self.channel.get_stream_profile.return_value = StreamProfile(
            name="Relay", locked=True
        )
        self.assertEqual(self.play(token).status_code, 410)
        self.reserve.assert_not_called()

    def test_capacity_failure_does_not_switch_source(self):
        token = self.mint()
        self.reserve.return_value = (False, 1, "profile_full")
        self.assertEqual(self.play(token).status_code, 503)
        self.launch.assert_not_called()
        self.release.assert_not_called()

    def test_launch_failure_releases_and_redacts(self):
        token = self.mint()
        self.launch.side_effect = OSError("http://provider/private")
        with self.assertLogs(vpn.logger, "WARNING") as logs:
            self.assertEqual(self.play(token).status_code, 503)
        self.assertNotIn("private", str(logs.output))
        self.release.assert_called_once_with(63, self.redis)
        self.lease.release.assert_called_once()
        self.assertFalse(list(self.redis.scan_iter("relay:client:*")))
