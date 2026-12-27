from unittest.mock import patch

import gevent
import requests
from django.test import TestCase

from apps.channels.models import Stream
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.m3u.stalker import (
    DEFAULT_USER_AGENT,
    StalkerClient,
    StalkerError,
    StalkerHandshakeError,
    StalkerMalformedLinkError,
    StalkerRecoverableError,
)
from apps.proxy.live_proxy.url_utils import generate_stream_url, resolve_live_stream_url
from core.models import PROXY_PROFILE_NAME, StreamProfile, UserAgent


class StalkerPhase5PreviewTests(TestCase):
    def setUp(self):
        self.user_agent = UserAgent.objects.create(
            name="Portal UA",
            user_agent="DispatcharrTest/1.0",
        )
        self.proxy_profile = StreamProfile.objects.create(
            name=PROXY_PROFILE_NAME,
            locked=True,
        )
        self.account = M3UAccount.objects.create(
            name="Stalker Preview",
            account_type=M3UAccount.Types.STALKER,
            server_url="http://portal.example.com/c/",
            username="demo",
            password="secret",
            user_agent=self.user_agent,
            custom_properties={
                "mac": "00:1A:79:00:00:40",
                "token": "OLD-TOKEN",
            },
        )
        self.account_profile = M3UAccountProfile.objects.create(
            m3u_account=self.account,
            name="Default",
            is_default=True,
            is_active=True,
            search_pattern=r"world-news",
            replace_pattern="world-news-hd",
        )
        self.stream = Stream.objects.create(
            name="World News",
            url="http://portal.example.com/stalker_portal/server/load.php",
            m3u_account=self.account,
            stream_hash="stalker-stream-hash",
            custom_properties={
                "portal_url": "http://portal.example.com/stalker_portal/server/load.php",
                "cmd": "ffmpeg http://upstream.example.com/live/world-news",
                "provider_type": "stalker",
            },
        )

    def test_resolve_live_stream_url_returns_stored_url_for_non_stalker_accounts(self):
        standard_account = M3UAccount.objects.create(
            name="Standard Preview",
            account_type=M3UAccount.Types.STADNARD,
            server_url="http://playlist.example.com/playlist.m3u",
        )
        stream = Stream.objects.create(
            name="Standard Stream",
            url="http://playlist.example.com/live/standard.ts",
            m3u_account=standard_account,
            stream_hash="standard-stream-hash",
        )

        with patch("apps.proxy.live_proxy.url_utils.StalkerClient.create_link") as mock_create_link:
            self.assertEqual(
                resolve_live_stream_url(stream),
                "http://playlist.example.com/live/standard.ts",
            )

        mock_create_link.assert_not_called()

    def test_generate_stream_url_uses_stalker_create_link_before_profile_transform(self):
        def fake_resolve_playback_url(client, portal_url, channel_metadata, allow_malformed=False):
            # Cold start accepts a malformed link rather than failing with a 503.
            self.assertTrue(allow_malformed)
            self.assertEqual(
                portal_url,
                "http://portal.example.com/stalker_portal/server/load.php",
            )
            self.assertEqual(
                channel_metadata["cmd"],
                "ffmpeg http://upstream.example.com/live/world-news",
            )
            client.token = "NEW-TOKEN"
            return "http://resolved.example.com/live/world-news"

        with patch.object(Stream, "get_stream", return_value=(self.stream.id, self.account_profile.id, None, True)), patch(
            "apps.proxy.live_proxy.url_utils.M3UAccountProfile.objects.get",
            return_value=self.account_profile,
        ), patch.object(
            Stream, "get_stream_profile", return_value=self.proxy_profile
        ), patch(
            "apps.proxy.live_proxy.url_utils.StalkerClient.resolve_playback_url",
            autospec=True,
            side_effect=fake_resolve_playback_url,
        ), patch(
            "apps.proxy.live_proxy.url_utils.close_old_connections"
        ):
            stream_url, user_agent, input_headers, transcode, stream_profile_id, _slot_reserved, error_reason, _stream_id = generate_stream_url(
                self.stream.stream_hash
            )

        self.assertEqual(
            stream_url,
            "http://resolved.example.com/live/world-news-hd",
        )
        self.assertEqual(user_agent, DEFAULT_USER_AGENT)
        self.assertIsNotNone(input_headers)
        self.assertEqual(input_headers["Authorization"], "Bearer NEW-TOKEN")
        self.assertFalse(transcode)
        self.assertEqual(stream_profile_id, self.proxy_profile.id)
        self.assertIsNone(error_reason)

        self.account.refresh_from_db()
        self.assertEqual(self.account.custom_properties["token"], "NEW-TOKEN")

    def test_create_link_uses_go_pathescape_style_cmd_encoding(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(client, "handshake"), patch.object(
            client, "authenticate_with_device_ids", return_value={"id": "1"}
        ), patch.object(
            client, "watchdog_update", return_value={}
        ), patch.object(
            client, "_request", return_value={"js": {"cmd": "ffmpeg http://resolved.example.com/live.ts"}}
        ) as mock_request:
            resolved = client.create_link(
                "http://portal.example.com/stalker_portal/portal.php",
                "ffmpeg http://upstream.example.com/live.php?stream=176913&extension=ts",
            )

        self.assertEqual(resolved, "http://resolved.example.com/live.ts")
        mock_request.assert_called_once_with(
            "GET",
            "http://portal.example.com/stalker_portal/portal.php?action=create_link&type=itv&cmd=ffmpeg%20http:%2F%2Fupstream.example.com%2Flive.php%3Fstream=176913&extension=ts&JsHttpRequest=1-xml",
            with_auth=True,
        )

    def test_resolve_playback_url_skips_device_id_auth_for_mac_only_portals(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(client, "handshake"), patch.object(
            client, "authenticate_with_device_ids", return_value={"id": "1"}
        ) as mock_device_auth, patch.object(
            client, "watchdog_update", return_value={}
        ) as mock_watchdog, patch.object(
            client, "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live.php?stream=176913&extension=ts",
        ) as mock_get_fresh_cmd, patch.object(
            client, "create_link",
            return_value="http://resolved.example.com/live.ts",
        ) as mock_create_link:
            client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/portal.php",
                {"stalker_channel_id": "5001", "cmd": "stale"},
            )

        mock_device_auth.assert_not_called()
        mock_watchdog.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_get_fresh_cmd.assert_not_called()
        mock_create_link.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php",
            "stale",
        )

    def test_resolve_playback_url_uses_device_id_auth_when_ids_are_configured(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
            custom_properties={
                "device_id": "device-1",
                "device_id2": "device-2",
            },
        )

        with patch.object(client, "handshake"), patch.object(
            client, "authenticate_with_device_ids", return_value={"id": "1"}
        ) as mock_device_auth, patch.object(
            client, "watchdog_update", return_value={}
        ), patch.object(
            client, "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live.php?stream=176913&extension=ts",
        ) as mock_get_fresh_cmd, patch.object(
            client, "create_link",
            return_value="http://resolved.example.com/live.ts",
        ) as mock_create_link:
            client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/portal.php",
                {"stalker_channel_id": "5001", "cmd": "stale"},
            )

        mock_device_auth.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_get_fresh_cmd.assert_not_called()
        mock_create_link.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php",
            "stale",
        )

    def test_resolve_playback_url_falls_back_to_device_id_auth_after_credential_failure(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
            username="demo",
            password="secret",
            custom_properties={
                "device_id": "device-1",
                "device_id2": "device-2",
            },
        )

        with patch.object(client, "handshake"), patch.object(
            client,
            "authenticate",
            side_effect=StalkerError("Portal rejected the provided credentials."),
        ) as mock_authenticate, patch.object(
            client,
            "authenticate_with_device_ids",
            return_value={"id": "1"},
        ) as mock_device_auth, patch.object(
            client, "watchdog_update", return_value={}
        ), patch.object(
            client,
            "create_link",
            return_value="http://resolved.example.com/live.ts",
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/portal.php",
                {"stalker_channel_id": "5001", "cmd": "stale"},
            )

        self.assertEqual(resolved, "http://resolved.example.com/live.ts")
        mock_authenticate.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_device_auth.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_create_link.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php",
            "stale",
        )
        self.assertEqual(client.last_auth_mode, "device")

    def test_resolve_playback_url_prefers_persisted_device_auth_mode(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
            username="demo",
            password="secret",
            custom_properties={
                "device_id": "device-1",
                "device_id2": "device-2",
                "stalker_auth_mode": "device",
            },
        )

        with patch.object(client, "handshake"), patch.object(
            client,
            "authenticate",
        ) as mock_authenticate, patch.object(
            client,
            "authenticate_with_device_ids",
            return_value={"id": "1"},
        ) as mock_device_auth, patch.object(
            client, "watchdog_update", return_value={}
        ), patch.object(
            client,
            "create_link",
            return_value="http://resolved.example.com/live.ts",
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/portal.php",
                {"stalker_channel_id": "5001", "cmd": "stale"},
            )

        self.assertEqual(resolved, "http://resolved.example.com/live.ts")
        mock_authenticate.assert_not_called()
        mock_device_auth.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_create_link.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php",
            "stale",
        )

    def test_recovery_handshake_retries_transport_once_then_reuses_the_new_token(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"js":{"token":"refreshed"}}'
        with (
            patch.object(requests.Session, "request", autospec=True,
                         side_effect=[requests.ReadTimeout(), response]) as request,
            patch.object(client, "_authenticate_portal") as auth,
        ):
            client.prepare_authenticated_session(portal, reconnect=True)
            client.prepare_authenticated_session(portal, reconnect=True)
        self.assertEqual(client.token, "refreshed")
        self.assertEqual(client._prepared_portal_url, portal)
        auth.assert_called_once()
        first, second = request.call_args_list
        self.assertIsNot(first.args[0], second.args[0])
        for call in (first, second):
            self.assertEqual(call.kwargs["timeout"], 2.5)
            self.assertEqual(call.args[0].get_adapter(portal).max_retries.total, 0)

    def test_slow_auth_cannot_publish_a_partial_session_or_reset_the_deadline(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        original = client.token
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"js":{"token":"incomplete"}}'
        with (
            patch("apps.m3u.stalker.RECONNECT_AUTH_ATTEMPT_SECONDS", 0.03),
            patch.object(requests.Session, "request", return_value=response) as request,
            patch.object(client, "_authenticate_portal", side_effect=lambda url: gevent.sleep(1)),
        ):
            with self.assertRaises(StalkerHandshakeError):
                client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True)
            self.assertEqual(request.call_count, 2)
            with self.assertRaises(gevent.Timeout), gevent.Timeout(0.005):
                client.prepare_authenticated_session(portal, reconnect=True)
            self.assertEqual(request.call_count, 3)
        self.assertIsNone(client._prepared_portal_url)
        self.assertEqual(client.token, original)

    def test_recovery_preserves_handshake_refusal_without_retry(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        response = requests.Response()
        response.status_code = 403
        with (
            patch.object(requests.Session, "request", return_value=response) as request,
            self.assertRaises(StalkerHandshakeError) as error,
        ):
            client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True)
        request.assert_called_once()
        self.assertEqual(error.exception.status_code, 403)

    def test_expired_startup_session_is_renewed_once_for_subsequent_retries(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        client._prepared_portal_url = portal
        client.token = "expired"
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"js":{"token":"renewed"}}'
        with (
            patch.object(requests.Session, "request", return_value=response) as handshake,
            patch.object(client, "_authenticate_portal"),
            patch.object(client, "watchdog_update"),
            patch.object(client, "create_link", side_effect=[StalkerRecoverableError("401"), "a", "b"]),
        ):
            for link in ("a", "b"):
                self.assertEqual(client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True), link)
                self.assertEqual(client.token, "renewed")
        handshake.assert_called_once()

    def test_reconnect_retries_a_reset_on_a_new_socket_with_the_same_token(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        client.token = "test-token"
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"js":{"cmd":"ffmpeg http://media.example.com/live.ts"}}'
        with patch.object(
            requests.Session, "request", autospec=True,
            side_effect=[requests.ConnectionError("reset"), response],
        ) as request:
            link = client.create_link(portal, "live", reconnect=True)
        self.assertEqual(link, "http://media.example.com/live.ts")
        first, second = request.call_args_list
        self.assertIsNot(first.args[0], second.args[0])
        for call in (first, second):
            self.assertIsNot(call.args[0], client.session)
            self.assertEqual(call.args[0].get_adapter(portal).max_retries.total, 0)
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-token")
            self.assertLessEqual(call.kwargs["timeout"], 2.0)

    def test_slow_link_cannot_trigger_another_handshake_or_override_outer_deadline(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        with (
            patch.object(client, "prepare_playback_session"),
            patch.object(client, "prepare_authenticated_session") as auth,
            patch.object(client, "_request", side_effect=lambda *a, **kw: gevent.sleep(1)) as req,
            patch("apps.m3u.stalker.RECONNECT_LINK_ATTEMPT_SECONDS", 0.03),
        ):
            with self.assertRaisesMessage(StalkerError, "transport budget exhausted"):
                client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True)
            self.assertEqual(req.call_count, 2)
            with self.assertRaises(gevent.Timeout), gevent.Timeout(0.005):
                client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True)
            self.assertEqual(req.call_count, 3)
            auth.assert_not_called()

    def test_reconnect_interrupts_slow_watchdog_before_requesting_link(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        completed = []

        def slow_watchdog(*args, **kwargs):
            gevent.sleep(1)
            completed.append(True)

        with (
            patch("apps.m3u.stalker.RECONNECT_WATCHDOG_SECONDS", 0.02),
            patch.object(client, "prepare_authenticated_session"),
            patch.object(client, "watchdog_update", side_effect=slow_watchdog),
            patch.object(client, "create_link", return_value="link"),
        ):
            self.assertEqual(client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True), "link")
        self.assertFalse(completed)

    def test_repeated_watchdog_timeouts_only_pause_the_optional_check(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="")
        with (
            patch("apps.m3u.stalker.time") as clock,
            patch("apps.m3u.stalker.RECONNECT_WATCHDOG_SECONDS", 0.01),
            patch.object(client, "prepare_authenticated_session") as auth,
            patch.object(client, "watchdog_update", side_effect=lambda *a, **kw: gevent.sleep(1)) as check,
            patch.object(client, "create_link", return_value="link") as link,
        ):
            for now in (0, 30, 31, 149):
                clock.monotonic.return_value = now
                self.assertEqual(client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True), "link")
            self.assertEqual(check.call_count, 2)
            self.assertEqual(auth.call_count, 4)
            self.assertEqual(link.call_count, 4)

            # A successful probe clears the streak. One new failure must
            # not prevent the next attempt from running the check.
            clock.monotonic.return_value = 150
            check.side_effect = [{}, StalkerError("timed out"), {}]
            for _ in range(3):
                client.prepare_playback_session(portal, reconnect=True)
            self.assertEqual(check.call_count, 5)

    def test_watchdog_pause_is_local_to_the_client_portal_and_reconnects(self):
        portal = "http://portal.example.com/portal.php"
        other = "http://backup.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="")
        with (
            patch.object(StalkerClient, "prepare_authenticated_session"),
            patch.object(StalkerClient, "watchdog_update", side_effect=StalkerError("timed out")) as check,
        ):
            for _ in range(3):
                client.prepare_playback_session(portal, reconnect=True)
            self.assertEqual(check.call_count, 2)
            StalkerClient(server_url=portal, mac="").prepare_playback_session(portal, reconnect=True)
            client.prepare_playback_session(portal)
            client.prepare_playback_session(other, reconnect=True)
            self.assertEqual(check.call_count, 5)

    def test_watchdog_auth_failure_still_refreshes_the_session(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="")
        with (
            patch.object(client, "prepare_authenticated_session") as auth,
            patch.object(client, "watchdog_update", side_effect=StalkerRecoverableError("401 get_events")),
            patch.object(client, "create_link", return_value="link"),
        ):
            self.assertEqual(client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True), "link")
            self.assertEqual(auth.call_count, 2)

    def test_reconnect_bounds_watchdog_once_even_when_link_needs_new_auth(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="00:1A:79:00:00:40")
        link = "http://media.example.com/live.ts"
        with (
            patch.object(client, "prepare_authenticated_session") as auth,
            patch.object(client, "_request", side_effect=StalkerError("timed out")) as check,
            patch.object(client, "create_link", side_effect=[StalkerRecoverableError("401"), link]),
        ):
            result = client.resolve_playback_url(portal, {"cmd": "live"}, reconnect=True)

        self.assertEqual(result, link)
        self.assertEqual(auth.call_count, 2)
        check.assert_called_once()
        options = check.call_args.kwargs
        self.assertEqual(options["query"]["action"], "get_events")
        self.assertEqual(options["timeout"], 1.0)
        self.assertIs(options["session"].cookies, client.session.cookies)
        self.assertEqual(options["session"].get_adapter(portal).max_retries.total, 0)
        self.assertEqual(client.session.get_adapter(portal).max_retries.total, 1)

    def test_prepare_playback_session_ignores_non_critical_watchdog_failures(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(
            client,
            "prepare_authenticated_session",
        ) as mock_prepare, patch.object(
            client,
            "watchdog_update",
            side_effect=StalkerError(
                "Request failed: 404 Client Error: Not Found for url: http://portal.example.com/stalker_portal/portal.php?action=get_events"
            ),
        ) as mock_watchdog:
            client.prepare_playback_session(
                "http://portal.example.com/stalker_portal/portal.php"
            )

        mock_prepare.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_watchdog.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )

    def test_prepare_playback_session_still_fails_for_non_watchdog_errors(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(
            client,
            "prepare_authenticated_session",
        ), patch.object(
            client,
            "watchdog_update",
            side_effect=StalkerError("Request failed: 500 Server Error"),
        ):
            with self.assertRaisesMessage(
                StalkerError,
                "Request failed: 500 Server Error",
            ):
                client.prepare_playback_session(
                    "http://portal.example.com/stalker_portal/portal.php"
                )

    def test_prepare_authenticated_session_does_not_fallback_without_device_ids(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
            username="demo",
            password="secret",
        )

        with patch.object(client, "handshake"), patch.object(
            client,
            "authenticate",
            side_effect=StalkerError("Portal rejected the provided credentials."),
        ) as mock_authenticate, patch.object(
            client, "authenticate_with_device_ids"
        ) as mock_device_auth:
            with self.assertRaisesMessage(
                StalkerError,
                "Portal rejected the provided credentials.",
            ):
                client.prepare_authenticated_session(
                    "http://portal.example.com/stalker_portal/portal.php"
                )

        mock_authenticate.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php"
        )
        mock_device_auth.assert_not_called()

    def test_resolve_playback_url_refreshes_channel_cmd_after_cached_link_failure(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(client, "handshake"), patch.object(
            client, "watchdog_update", return_value={}
        ), patch.object(
            client,
            "get_fresh_channel_cmd",
            return_value="ffmpeg http://fresh.example.com/live.php?stream=176913&extension=ts",
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=[
                StalkerRecoverableError("Portal returned an empty playback link."),
                "http://resolved.example.com/live.ts",
            ],
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/portal.php",
                {"stalker_channel_id": "5001", "cmd": "stale"},
            )

        self.assertEqual(resolved, "http://resolved.example.com/live.ts")
        mock_get_fresh_cmd.assert_called_once_with(
            "http://portal.example.com/stalker_portal/portal.php",
            {"stalker_channel_id": "5001", "cmd": "stale"},
        )
        self.assertEqual(mock_create_link.call_count, 2)

    def _create_link_with_responses(
        self,
        resolved_cmds,
        allow_malformed=False,
        portal_url="http://portal.example.com/stalker_portal/portal.php",
    ):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )
        responses = [
            cmd if isinstance(cmd, Exception) else {"js": {"cmd": cmd}}
            for cmd in resolved_cmds
        ]
        with patch.object(
            client, "_request", side_effect=responses
        ) as mock_request, patch("apps.m3u.stalker.logger.warning") as mock_warning:
            try:
                result = client.create_link(
                    portal_url,
                    "ffmpeg http://upstream.example.com/live.php?stream=176913&extension=ts",
                    allow_malformed=allow_malformed,
                )
            except StalkerError as exc:
                result = exc
        return result, mock_request, mock_warning

    def test_create_link_rejects_empty_stream_id_after_retries(self):
        result, mock_request, mock_warning = self._create_link_with_responses(
            ["ffmpeg http://portal.example.com/live.php?stream=&token=abc"] * 3
        )

        self.assertIsInstance(result, StalkerMalformedLinkError)
        self.assertEqual(
            result.resolved_url, "http://portal.example.com/live.php?stream=&token=abc"
        )
        self.assertEqual(mock_request.call_count, 3)
        self.assertEqual(mock_warning.call_count, 3)
        # The warning names the portal host only, never the link or its tokens.
        for call in mock_warning.call_args_list:
            logged = " ".join(str(arg) for arg in call.args)
            self.assertNotIn("token=abc", logged)
            self.assertIn("portal.example.com", logged)

    def test_create_link_rejects_url_fragment_in_stream_id(self):
        # Seen in production: the portal pasted part of the source URL into
        # the stream parameter, and the upstream answered HTTP 405.
        garbled = (
            "ffmpeg http://mag.portal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&stream=tal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&extension=ts&play_token=abc"
        )
        result, mock_request, _ = self._create_link_with_responses([garbled] * 3)

        self.assertIsInstance(result, StalkerMalformedLinkError)
        self.assertEqual(mock_request.call_count, 3)

    def test_create_link_rejects_encoded_newline_in_stream_id(self):
        result, _, _ = self._create_link_with_responses(
            ["ffmpeg http://portal.example.com/live.php?stream=123%0A&token=abc"] * 3
        )

        self.assertIsInstance(result, StalkerMalformedLinkError)

    def test_cold_start_keeps_a_single_call_and_returns_the_malformed_link(self):
        result, mock_request, _ = self._create_link_with_responses(
            ["ffmpeg http://portal.example.com/live.php?stream=&token=abc"] * 3,
            allow_malformed=True,
        )

        self.assertEqual(result, "http://portal.example.com/live.php?stream=&token=abc")
        self.assertEqual(mock_request.call_count, 1)

    def test_failed_retry_after_a_malformed_link_reports_the_malformed_link(self):
        result, mock_request, _ = self._create_link_with_responses(
            [
                "ffmpeg http://portal.example.com/live.php?stream=&token=abc",
                StalkerRecoverableError("Request failed: read timed out"),
            ]
        )

        self.assertIsInstance(result, StalkerMalformedLinkError)
        self.assertEqual(mock_request.call_count, 2)

    def test_retries_stop_when_the_time_budget_is_spent(self):
        with patch("apps.m3u.stalker.time.monotonic", side_effect=[0.0, 10.0]):
            result, mock_request, _ = self._create_link_with_responses(
                ["ffmpeg http://portal.example.com/live.php?stream=&token=abc"] * 3
            )

        self.assertIsInstance(result, StalkerMalformedLinkError)
        self.assertEqual(mock_request.call_count, 1)

    def test_retry_request_only_gets_the_time_left_in_the_budget(self):
        # The first call returns at 1 s: the retry may wait 3 s at most.
        with patch("apps.m3u.stalker.time.monotonic", side_effect=[0.0, 1.0, 5.0]):
            result, mock_request, _ = self._create_link_with_responses(
                [
                    "ffmpeg http://portal.example.com/live.php?stream=&token=abc",
                    StalkerRecoverableError("Request failed: read timed out"),
                ]
            )

        self.assertIsInstance(result, StalkerMalformedLinkError)
        self.assertNotIn("timeout", mock_request.call_args_list[0].kwargs)
        self.assertEqual(mock_request.call_args_list[1].kwargs["timeout"], 3.0)

    def test_warning_never_logs_credentials_from_the_portal_url(self):
        _, _, mock_warning = self._create_link_with_responses(
            ["ffmpeg http://portal.example.com/live.php?stream=&token=abc"] * 3,
            portal_url="http://user:secret@portal.example.com/stalker_portal/portal.php",
        )

        for call in mock_warning.call_args_list:
            logged = " ".join(str(arg) for arg in call.args)
            self.assertNotIn("secret", logged)

    def test_malformed_link_skips_command_refresh_and_session_recovery(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )
        with patch.object(client, "prepare_playback_session"), patch.object(
            client, "get_fresh_channel_cmd"
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=StalkerMalformedLinkError("bad", resolved_url="http://x/?stream="),
        ) as mock_create_link:
            with self.assertRaises(StalkerMalformedLinkError):
                client.resolve_playback_url(
                    "http://portal.example.com/stalker_portal/portal.php",
                    {"stalker_channel_id": "5001", "cmd": "ffmpeg http://x/ch/1"},
                )

        mock_create_link.assert_called_once()
        mock_get_fresh_cmd.assert_not_called()

    def test_reconnect_uses_changed_command_once_with_remaining_link_budget(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="")
        stale = {"js": {"cmd": "ffmpeg http://media.example.com/?stream=&token=private"}}
        catalog = {"js": {"data": [{"id": "7", "cmd": "new-command"}]}}
        good = {"js": {"cmd": "ffmpeg http://media.example.com/?stream=42"}}
        with (
            patch.object(client, "prepare_playback_session") as auth,
            patch.object(client, "_request", side_effect=[stale] * 3 + [catalog, good]) as request,
            self.assertLogs("apps.m3u.stalker", "INFO") as logs,
        ):
            link = client.resolve_playback_url(
                portal, {"stalker_channel_id": "7", "cmd": "old-command"}, reconnect=True
            )
        self.assertEqual(link, "http://media.example.com/?stream=42")
        auth.assert_called_once()
        self.assertEqual(request.call_count, 5)
        self.assertEqual(request.call_args_list[3].kwargs["query"]["action"], "get_all_channels")
        self.assertIn("cmd=new-command", request.call_args.args[1])
        output = " ".join(logs.output)
        self.assertIn("reason=empty", output)
        self.assertIn("recovered", output)
        for private in ("old-command", "new-command", "private", "media.example.com"):
            self.assertNotIn(private, output)

    def test_reconnect_does_not_loop_or_reauthenticate_after_bad_refresh(self):
        portal = "http://portal.example.com/portal.php"
        bad = {"js": {"cmd": "http://media.example.com/?stream=bad:80/x"}}
        for fresh, extra_requests in (("same", 0), ("changed", 1), (StalkerError("failed"), 0)):
            with self.subTest(fresh=fresh):
                client = StalkerClient(server_url=portal, mac="")
                with (
                    patch.object(client, "prepare_playback_session") as auth,
                    patch.object(client, "_request", return_value=bad) as request,
                    patch.object(client, "get_fresh_channel_cmd", side_effect=[fresh]) as refresh,
                    self.assertLogs("apps.m3u.stalker", "INFO") as logs,
                    self.assertRaises(StalkerMalformedLinkError),
                ):
                    client.resolve_playback_url(portal, {"cmd": "same", "id": "7"}, reconnect=True)
                self.assertIn("reason=url_fragment", " ".join(logs.output))
                refresh.assert_called_once()
                auth.assert_called_once()
                self.assertEqual(request.call_count, 3 + extra_requests)

    def test_refresh_shares_link_deadline_and_respects_shorter_outer_timeout(self):
        portal = "http://portal.example.com/portal.php"
        client = StalkerClient(server_url=portal, mac="")
        with (
            patch.object(client, "prepare_playback_session"),
            patch.object(client, "create_link", side_effect=StalkerMalformedLinkError("bad")),
            patch.object(client, "get_fresh_channel_cmd", side_effect=lambda *a: gevent.sleep(1)) as lookup,
            patch("apps.m3u.stalker.CREATE_LINK_RETRY_BUDGET_SECONDS", 0.05),
            patch("apps.m3u.stalker.time.monotonic", side_effect=[0, 0.06]),
            self.assertRaises(StalkerMalformedLinkError),
        ):
            client.resolve_playback_url(portal, {"cmd": "old", "id": "7"}, reconnect=True)
        lookup.assert_not_called()
        with (
            patch.object(client, "prepare_playback_session"),
            patch.object(client, "create_link", side_effect=StalkerMalformedLinkError("bad")),
            patch.object(client, "get_fresh_channel_cmd", side_effect=lambda *a: gevent.sleep(1)),
            patch("apps.m3u.stalker.CREATE_LINK_RETRY_BUDGET_SECONDS", 0.05),
        ):
            with self.assertRaises(StalkerMalformedLinkError):
                client.resolve_playback_url(portal, {"cmd": "old", "id": "7"}, reconnect=True)
            with self.assertRaises(gevent.Timeout), gevent.Timeout(0.005):
                client.resolve_playback_url(portal, {"cmd": "old", "id": "7"}, reconnect=True)

    def test_create_link_retries_until_portal_returns_valid_link(self):
        garbled = (
            "ffmpeg http://mag.portal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&stream=tal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&extension=ts&play_token=abc"
        )
        valid = (
            "ffmpeg http://mag.portal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&stream=902105&extension=ts&play_token=abc"
        )
        result, mock_request, _ = self._create_link_with_responses([garbled, valid])

        self.assertEqual(
            result,
            "http://mag.portal.example:80/play/live.php?mac=00:1A:79:00:00:40"
            "&stream=902105&extension=ts&play_token=abc",
        )
        self.assertEqual(mock_request.call_count, 2)

    def test_create_link_accepts_links_without_stream_parameter(self):
        result, mock_request, mock_warning = self._create_link_with_responses(
            ["ffmpeg http://resolved.example.com/live/world-news.ts?token=abc"]
        )

        self.assertEqual(result, "http://resolved.example.com/live/world-news.ts?token=abc")
        self.assertEqual(mock_request.call_count, 1)
        mock_warning.assert_not_called()

    def test_get_fresh_channel_cmd_prefers_current_session_channel_cmd(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(
            client,
            "get_all_channels",
            return_value=[
                {
                    "id": "5001",
                    "cmd": "ffmpeg http://fresh.example.com/live.php?stream=200001&extension=ts",
                    "cmds": [{"id": "1001", "ch_id": "7001"}],
                }
            ],
        ):
            fresh_cmd = client.get_fresh_channel_cmd(
                "http://portal.example.com/stalker_portal/portal.php",
                {
                    "stalker_channel_id": "5001",
                    "cmd": "ffmpeg http://stale.example.com/live.php?stream=old&extension=ts",
                    "cmd_id": "1001",
                    "cmd_ch_id": "7001",
                },
            )

        self.assertEqual(
            fresh_cmd,
            "ffmpeg http://fresh.example.com/live.php?stream=200001&extension=ts",
        )

    def test_authenticate_with_device_ids_requires_non_empty_profile_id(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(
            client,
            "_request",
            return_value={"js": {"id": None}, "text": "bad device auth"},
        ):
            with self.assertRaisesMessage(StalkerError, "bad device auth"):
                client.authenticate_with_device_ids(
                    "http://portal.example.com/stalker_portal/portal.php"
                )

    def test_authenticate_with_device_ids_omits_placeholder_identity_values(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:00:00:40",
        )

        with patch.object(
            client,
            "_request",
            return_value={"js": {"id": "1"}},
        ) as mock_request:
            client.authenticate_with_device_ids(
                "http://portal.example.com/stalker_portal/portal.php"
            )

        query = mock_request.call_args.kwargs["query"]
        self.assertNotIn("sn", query)
        self.assertNotIn("device_id", query)
        self.assertNotIn("device_id2", query)
        self.assertEqual(query["stb_type"], "MAG254")

    def test_authenticated_headers_match_stalkerhek_cookie_encoding(self):
        client = StalkerClient(
            server_url="http://portal.example.com/stalker_portal/portal.php",
            mac="00:1A:79:36:6A:E9",
            custom_properties={"timezone": "America/Toronto"},
        )
        client.token = "TOKEN-123"

        headers = client._headers(
            "http://portal.example.com/stalker_portal/portal.php",
            with_auth=True,
        )

        self.assertEqual(headers["Authorization"], "Bearer TOKEN-123")
        self.assertEqual(
            headers["Cookie"],
            "PHPSESSID=null; mac=00%3A1A%3A79%3A36%3A6A%3AE9; stb_lang=en; timezone=America%2FToronto;",
        )


from unittest.mock import patch

from django.test import TestCase

from apps.channels.models import Stream
from apps.m3u.models import M3UAccount
from apps.m3u.stalker import StalkerClient, StalkerError, StalkerRecoverableError
from apps.proxy.live_proxy.url_utils import resolve_live_stream_url


class StalkerPhase6ResolverHardeningTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name="Stalker Resolver",
            account_type=M3UAccount.Types.STALKER,
            server_url="http://portal.example.com/c/",
            username="demo",
            password="secret",
            custom_properties={
                "mac": "00:1A:79:00:00:40",
                "token": "OLD-TOKEN",
            },
        )
        self.stream = Stream.objects.create(
            name="World News",
            url="http://portal.example.com/stalker_portal/server/load.php",
            m3u_account=self.account,
            stream_hash="phase6-stream-hash",
            custom_properties={
                "portal_url": "http://portal.example.com/stalker_portal/server/load.php",
                "cmd": "ffmpeg http://upstream.example.com/live/world-news",
                "stalker_channel_id": "5001",
                "provider_type": "stalker",
            },
        )

    def test_resolve_playback_url_retries_once_after_recoverable_create_link_failure(self):
        client = StalkerClient(
            server_url=self.account.server_url,
            mac="00:1A:79:00:00:40",
            username=self.account.username,
            password=self.account.password,
            custom_properties={"token": "OLD-TOKEN"},
        )

        def fake_prepare(portal_url):
            if fake_prepare.calls == 0:
                client.token = "OLD-TOKEN"
            else:
                client.token = "NEW-TOKEN"
            fake_prepare.calls += 1

        fake_prepare.calls = 0

        with patch.object(
            client,
            "prepare_playback_session",
            side_effect=fake_prepare,
        ) as mock_prepare, patch.object(
            client,
            "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live/world-news",
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=[
                StalkerRecoverableError("Portal session expired."),
                "http://resolved.example.com/live/world-news",
            ],
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/server/load.php",
                self.stream.custom_properties,
            )

        self.assertEqual(
            resolved,
            "http://resolved.example.com/live/world-news",
        )
        self.assertEqual(client.token, "NEW-TOKEN")
        self.assertEqual(mock_prepare.call_count, 2)
        mock_get_fresh_cmd.assert_not_called()
        self.assertEqual(mock_create_link.call_count, 2)

    def test_resolve_live_stream_url_persists_refreshed_token_after_session_recovery(self):
        def fake_prepare(client, portal_url):
            fake_prepare.calls += 1
            if fake_prepare.calls == 2:
                client.token = "REFRESHED-TOKEN"

        fake_prepare.calls = 0

        def fake_create_link(client, portal_url, cmd):
            if fake_create_link.calls == 0:
                fake_create_link.calls += 1
                raise StalkerRecoverableError("Portal session expired.")
            fake_create_link.calls += 1
            return "http://resolved.example.com/live/world-news"

        fake_create_link.calls = 0

        with patch.object(
            StalkerClient,
            "prepare_playback_session",
            autospec=True,
            side_effect=fake_prepare,
        ), patch.object(
            StalkerClient,
            "create_link",
            autospec=True,
            side_effect=fake_create_link,
        ):
            resolved = resolve_live_stream_url(self.stream)

        self.assertEqual(
            resolved,
            "http://resolved.example.com/live/world-news",
        )
        self.account.refresh_from_db()
        self.assertEqual(
            self.account.custom_properties["token"],
            "REFRESHED-TOKEN",
        )

    def test_resolve_playback_url_does_not_retry_non_recoverable_errors(self):
        client = StalkerClient(
            server_url=self.account.server_url,
            mac="00:1A:79:00:00:40",
            username=self.account.username,
            password=self.account.password,
            custom_properties={"token": "OLD-TOKEN"},
        )

        with patch.object(client, "prepare_playback_session") as mock_prepare, patch.object(
            client,
            "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live/world-news",
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=StalkerError("Request failed: 500 Server Error"),
        ) as mock_create_link:
            with self.assertRaisesMessage(
                StalkerError,
                "Request failed: 500 Server Error",
            ):
                client.resolve_playback_url(
                    "http://portal.example.com/stalker_portal/server/load.php",
                    self.stream.custom_properties,
                )

        mock_prepare.assert_called_once()
        mock_get_fresh_cmd.assert_not_called()
        mock_create_link.assert_called_once()

    def test_resolve_playback_url_retries_transient_transport_failures_once(self):
        client = StalkerClient(
            server_url=self.account.server_url,
            mac="00:1A:79:00:00:40",
            username=self.account.username,
            password=self.account.password,
            custom_properties={"token": "OLD-TOKEN"},
        )

        with patch.object(client, "prepare_playback_session") as mock_prepare, patch.object(
            client,
            "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live/world-news",
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=[
                StalkerError(
                    "Request failed: HTTPSConnectionPool(host='portal.example.com', port=443): Read timed out."
                ),
                "http://resolved.example.com/live/world-news",
            ],
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/server/load.php",
                self.stream.custom_properties,
            )

        self.assertEqual(
            resolved,
            "http://resolved.example.com/live/world-news",
        )
        self.assertEqual(mock_prepare.call_count, 2)
        mock_get_fresh_cmd.assert_not_called()
        self.assertEqual(mock_create_link.call_count, 2)

    def test_resolve_playback_url_refreshes_cmd_before_retrying_session(self):
        client = StalkerClient(
            server_url=self.account.server_url,
            mac="00:1A:79:00:00:40",
            username=self.account.username,
            password=self.account.password,
            custom_properties={"token": "OLD-TOKEN"},
        )

        with patch.object(
            client,
            "prepare_playback_session",
        ) as mock_prepare, patch.object(
            client,
            "get_fresh_channel_cmd",
            return_value="ffmpeg http://upstream.example.com/live/world-news-fresh",
        ) as mock_get_fresh_cmd, patch.object(
            client,
            "create_link",
            side_effect=[
                StalkerRecoverableError("Portal returned an empty playback link."),
                "http://resolved.example.com/live/world-news",
            ],
        ) as mock_create_link:
            resolved = client.resolve_playback_url(
                "http://portal.example.com/stalker_portal/server/load.php",
                self.stream.custom_properties,
            )

        self.assertEqual(
            resolved,
            "http://resolved.example.com/live/world-news",
        )
        mock_prepare.assert_called_once()
        mock_get_fresh_cmd.assert_called_once_with(
            "http://portal.example.com/stalker_portal/server/load.php",
            self.stream.custom_properties,
        )
        self.assertEqual(mock_create_link.call_count, 2)
