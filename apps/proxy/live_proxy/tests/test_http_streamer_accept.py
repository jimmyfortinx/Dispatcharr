"""The raw HTTP streamer asks providers for MPEG-TS, not playlists."""
import os
import socket
import threading
import time
from unittest.mock import Mock, patch

import gevent
import requests
from urllib3.response import HTTPResponse

from django.test import SimpleTestCase

from apps.proxy.live_proxy.input.http_streamer import HTTPStreamReader
from core.utils import ACCEPT_MPEGTS


class HTTPStreamReaderAcceptTests(SimpleTestCase):
    @patch("apps.proxy.live_proxy.input.http_streamer.requests.Session")
    def test_requests_mpegts_with_configured_user_agent(self, session_cls):
        # A non-200 response ends the read loop right after the request is made.
        session_cls.return_value.get.return_value.status_code = 404
        reader = HTTPStreamReader("http://provider.example/live/1", user_agent="Player/1.0")
        reader.running = True

        reader._read_stream()

        headers = session_cls.return_value.get.call_args.kwargs["headers"]
        self.assertEqual(headers["Accept"], ACCEPT_MPEGTS)
        self.assertEqual(headers["User-Agent"], "Player/1.0")

    @patch("apps.proxy.live_proxy.input.http_streamer.requests.Session")
    def test_sends_accept_without_user_agent(self, session_cls):
        session_cls.return_value.get.return_value.status_code = 404
        reader = HTTPStreamReader("http://provider.example/live/1")
        reader.running = True

        reader._read_stream()

        headers = session_cls.return_value.get.call_args.kwargs["headers"]
        self.assertEqual(headers, {"Accept": ACCEPT_MPEGTS})


class HTTPStreamReaderStopTests(SimpleTestCase):
    def setUp(self):
        session_cls = self.enterContext(patch("apps.proxy.live_proxy.input.http_streamer.requests.Session"))
        self.session = session_cls.return_value
        self.reader = HTTPStreamReader("http://provider.example/live")

    def assert_pipe_eof(self, fd):
        # gevent defers the actual close until the next event loop turn.
        gevent.idle()
        self.assertEqual(os.read(fd, 1), b"")

    def test_stop_interrupts_a_silent_body_and_releases_the_writer(self):
        local, peer = socket.socketpair()
        self.addCleanup(peer.close)
        self.addCleanup(local.close)
        local.settimeout(1.5)
        reading = threading.Event()
        response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(
            body=local.makefile("rb"), preload_content=False,
            connection=Mock(), sock_shutdown=local.shutdown,
        )
        read = response.raw.read

        def blocked_read(*args, **kwargs):
            reading.set()
            return read(*args, **kwargs)

        response.raw.read = blocked_read
        self.session.get.return_value = response
        fd = self.reader.start()
        self.addCleanup(os.close, fd)
        self.assertTrue(reading.wait(1))
        started = time.monotonic()
        self.reader.stop()
        self.reader.thread.join(timeout=0.3)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(self.reader.thread.is_alive())
        self.assertIsNone(self.reader.pipe_write)
        self.assert_pipe_eof(fd)
        self.reader.stop()
        self.session.close.assert_called_once()

    def test_stop_during_headers_does_not_consume_a_late_response(self):
        waiting = threading.Event()
        release = threading.Event()
        response = Mock(status_code=200)

        def wait_for_headers(*args, **kwargs):
            waiting.set()
            release.wait(3)
            return response

        self.session.get.side_effect = wait_for_headers
        fd = self.reader.start()
        self.addCleanup(os.close, fd)
        try:
            self.assertTrue(waiting.wait(1))
            started = time.monotonic()
            self.reader.stop()
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()
            self.reader.thread.join(timeout=1)
        response.iter_content.assert_not_called()
        response.close.assert_called_once()
        self.session.close.assert_called_once()
        self.assert_pipe_eof(fd)
