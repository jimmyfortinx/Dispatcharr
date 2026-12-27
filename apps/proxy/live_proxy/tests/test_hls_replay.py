"""HLS reconnection tests with distinct video payloads and independent PTS."""

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.proxy.live_proxy.output.hls.manager import HLSOutputManager
from apps.proxy.live_proxy.output.hls.replay import HLSReplayGuard
from apps.proxy.live_proxy.output.hls.segmenter import (
    Segment,
    TSSegmenter,
    render_media_playlist,
)
from apps.proxy.live_proxy.tests.test_hls_segmenter import (
    VIDEO_PID,
    make_h264_pes,
    make_pat,
    make_pes_header,
    make_pmt,
)
from apps.proxy.live_proxy.tests.test_relay import payload_packet
from apps.proxy.live_proxy.ts_clock import PTS_WRAP_SECONDS, extract_pts


def group(start, labels, spacing=0.25):
    """One IDR and three other pictures, each PES split across two TS packets."""
    data = bytearray()
    for i, label in enumerate(labels):
        pes = make_pes_header((start + i * spacing) % PTS_WRAP_SECONDS)
        pes += b"\x00\x00\x00\x01" + (b"\x65" if i == 0 else b"\x41")
        pes += bytes([label]) * 270
        data.extend(payload_packet(pes[:170], VIDEO_PID, counter=2 * i))
        data.extend(
            payload_packet(pes[170:], VIDEO_PID, start=False, counter=2 * i + 1)
        )
    return bytes(data)


def video_labels(data):
    return [
        data[i + 187]
        for i in range(0, len(data), 188)
        if extract_pts(data[i : i + 188]) is not None
    ]


A, B, C, D = range(1, 5), range(5, 9), range(9, 13), range(13, 17)
TABLES = make_pat() + make_pmt()


class ReplayTests(SimpleTestCase):
    def setUp(self):
        self.guard = HLSReplayGuard("test")

    def remember(self, data):
        self.guard.published(Segment(data, 4, video_pid=VIDEO_PID))
        self.guard.boundary(reconnect=True)

    def test_reconnect_on_either_clock_trims_only_matching_groups(self):
        for start in (101, 0, PTS_WRAP_SECONDS - 1):
            with self.subTest(start=start):
                seg = TSSegmenter(target_duration=4, replay=self.guard)
                for segment in seg.feed(
                    TABLES + group(100, A) + group(101, B) + group(102, C)
                ):
                    self.guard.published(segment)
                self.guard.published(seg.flag_discontinuity())
                self.guard.boundary(reconnect=True)
                # Split input even in the middle of a TS packet.
                new = (
                    TABLES
                    + group(start, B)
                    + group(start + 1, C)
                    + group(start + 2, D)
                    + group(start + 3, A)
                )
                published = []
                for i in range(0, len(new), 333):
                    published.extend(seg.feed(new[i : i + 333]))
                self.assertEqual(len(published), 1)
                post = published[0]
                self.assertEqual(video_labels(post.data), list(D))
                self.assertTrue(post.data.startswith(TABLES))
                self.assertAlmostEqual(post.duration, 1.0)
                self.assertTrue(post.discontinuity)
                self.assertFalse(seg.flag_discontinuity().discontinuity)

    def test_injected_parameter_sets_are_not_missing_video_samples(self):
        seg = TSSegmenter(target_duration=4, replay=self.guard)
        # Cached parameter sets add a synthetic untimed PES before IDR-only
        # segments. The source pictures are the same on either side.
        source = make_h264_pes(0, [7, 8, 5]) + group(1, A) + group(2, B)
        for segment in seg.feed(TABLES + source):
            self.guard.published(segment)
        self.guard.published(seg.flag_discontinuity())
        self.guard.boundary(reconnect=True)
        resumed = seg.feed(
            TABLES + group(1, A) + group(2, B) + group(3, C) + group(4, D)
        )
        self.assertEqual([video_labels(s.data) for s in resumed], [list(C)])
        self.assertTrue(resumed[0].discontinuity)

    def test_ambiguous_missing_or_changed_pictures_never_trim(self):
        for history, new in [
            (group(0, A) + group(1, A), group(10, A)),
            (group(0, A), group(10, [1, 2, 3, 99])),
            (group(0, A), group(10, A)[:-188]),
            (group(0, A), group(10, A, spacing=0.5)),
            (group(0, A), group(10, [1, 2])),
            (group(0, [1, 1, 1, 1]), group(10, [1, 1, 1, 1])),
        ]:
            self.remember(history)
            self.assertFalse(self.guard.drop_group(new, VIDEO_PID, 1))
            self.assertFalse(self.guard.drop_group(group(11, A), VIDEO_PID, 1))

    def test_disconnected_mid_picture_can_only_trim_earlier_complete_groups(self):
        self.remember(group(0, A) + group(1, B)[:-188])
        self.assertTrue(self.guard.drop_group(group(20, A), VIDEO_PID, 1))
        self.assertFalse(self.guard.drop_group(group(21, B), VIDEO_PID, 1))

    def test_unpublished_overlap_replaced_from_keyframe_with_audio(self):
        seg = TSSegmenter(target_duration=4, startup_keyframe_cuts=0, replay=self.guard)
        audio = payload_packet(b"audio" * 30, 0x101)
        old = TABLES + group(100, A) + audio
        self.assertEqual(seg.feed(old + group(101, [5, 6, 7]) + audio), [])
        self.guard.boundary(True, seg.flag_discontinuity())
        self.assertIsNone(self.guard.take_tail())
        resumed = TABLES + group(0, A) + audio + group(1, B) + audio
        resumed += group(2, C) + group(3, D) + group(4, A) + group(5, B)
        new = seg.feed(resumed)
        tail = self.guard.take_tail()
        self.assertEqual(tail.data, old)
        self.assertEqual(tail.duration, 1)
        self.assertTrue(new[0].discontinuity)
        self.assertTrue(new[0].data.startswith(TABLES + group(1, B) + audio))
        self.assertEqual(video_labels(tail.data + new[0].data), [*A, *B, *C, *D, *A])

    def test_overlap_can_replace_whole_unpublished_tail(self):
        seg = TSSegmenter(replay=self.guard)
        seg.feed(TABLES + group(100, A)[:-188])
        self.guard.boundary(True, seg.flag_discontinuity())
        new = seg.feed(TABLES + group(0, A) + group(1, B))
        self.assertIsNone(self.guard.take_tail(force=True))
        self.assertTrue(new[0].discontinuity)
        self.assertEqual(video_labels(new[0].data), list(A))

    def test_burst_can_reach_before_previous_partial_join_after_clock_reset(self):
        seg = TSSegmenter(replay=self.guard)
        for segment in seg.feed(TABLES + group(200, A) + group(201, [5, 6, 7])):
            self.guard.published(segment)
        self.guard.boundary(True, seg.flag_discontinuity())
        resumed = seg.feed(TABLES + group(0, B) + group(1, C))
        self.assertIsNone(self.guard.take_tail(force=True))
        self.guard.published(resumed[0])
        self.guard.boundary(True, seg.flag_discontinuity())
        self.assertTrue(self.guard.drop_group(group(10, A), VIDEO_PID, 1))
        self.assertTrue(self.guard.drop_group(group(11, B), VIDEO_PID, 1))
        self.assertTrue(self.guard.drop_group(group(12, C), VIDEO_PID, 1))
        self.assertFalse(self.guard.drop_group(group(13, D), VIDEO_PID, 1))

    def test_complete_join_preserves_history_only_until_a_switch(self):
        self.remember(group(200, A) + group(201, B))
        self.assertTrue(self.guard.drop_group(group(0, B), VIDEO_PID, 1))
        self.guard.published(Segment(group(1, C), 1, discontinuity=True, video_pid=VIDEO_PID))
        self.guard.boundary(True)
        self.assertTrue(self.guard.drop_group(group(300, A), VIDEO_PID, 1))
        self.assertTrue(self.guard.drop_group(group(301, B), VIDEO_PID, 1))
        self.assertTrue(self.guard.drop_group(group(302, C), VIDEO_PID, 1))
        self.guard.boundary(False)
        self.guard.published(Segment(group(303, D), 1, discontinuity=True, video_pid=VIDEO_PID))
        self.guard.boundary(True)
        self.assertFalse(self.guard.drop_group(group(304, A), VIDEO_PID, 1))

    def test_partial_overlap_requires_every_known_picture_and_an_unpublished_tail(self):
        for labels in ([1, 2, 99], [1, 2], [1, 2, 3]):
            with self.subTest(labels=labels):
                seg = TSSegmenter(replay=self.guard)
                old = TABLES + group(100, labels)
                seg.feed(old)
                self.guard.boundary(True, seg.flag_discontinuity())
                if labels == [1, 2, 3]:
                    with patch("apps.proxy.live_proxy.output.hls.replay.time.monotonic",
                               return_value=self.guard._started + 2.01):
                        self.assertEqual(self.guard.take_tail().data, old)
                new = seg.feed(TABLES + group(0, A) + group(1, B))
                self.assertEqual(video_labels(new[0].data), list(A))
                if labels != [1, 2, 3]:
                    self.assertEqual(self.guard.take_tail().data, old)

    def test_never_jump_to_a_second_match_elsewhere(self):
        self.remember(group(0, A) + group(1, B) + group(2, C))
        self.assertTrue(self.guard.drop_group(group(20, A), VIDEO_PID, 1))
        self.assertFalse(self.guard.drop_group(group(21, C), VIDEO_PID, 1))

    def test_only_fast_confirmed_bursts_extend_the_budget(self):
        history = group(0, A) + group(4, B) + group(8, C) + group(12, D)
        with patch(
            "apps.proxy.live_proxy.output.hls.replay.time.monotonic",
            side_effect=[0, 1, 2, 3.5, 8],
        ):
            self.remember(history)
            self.assertTrue(self.guard.drop_group(group(0, A), VIDEO_PID, 4))
            self.assertTrue(self.guard.drop_group(group(4, B), VIDEO_PID, 4))
            self.assertTrue(self.guard.drop_group(group(8, C), VIDEO_PID, 4))
            self.assertFalse(self.guard.drop_group(group(12, D), VIDEO_PID, 4))
        with patch(
            "apps.proxy.live_proxy.output.hls.replay.time.monotonic",
            side_effect=[0, 2, 3.5],
        ):
            self.remember(history)
            self.assertTrue(self.guard.drop_group(group(0, A), VIDEO_PID, 4))
            self.assertFalse(self.guard.drop_group(group(4, B), VIDEO_PID, 4))

    def test_no_trim_on_slow_reconnect_switch_or_audio(self):
        with patch(
            "apps.proxy.live_proxy.output.hls.replay.time.monotonic", side_effect=[0, 3]
        ):
            self.remember(group(0, A))
            self.assertFalse(self.guard.drop_group(group(20, A), VIDEO_PID, 1))
        self.guard.published(Segment(group(0, A), 1, video_pid=VIDEO_PID))
        self.guard.boundary(reconnect=False)
        self.assertFalse(self.guard.drop_group(group(20, A), VIDEO_PID, 1))
        self.guard.published(Segment(group(0, A), 1))
        self.guard.boundary(reconnect=True)
        self.assertFalse(self.guard.drop_group(group(20, A), VIDEO_PID, 1))

    def test_provider_switch_rejects_ambiguous_changed_or_old_groups(self):
        for history, new in [
            (group(0, A) + group(1, A), group(10, A)),
            (group(0, A), group(10, [1, 2, 3, 99])),
            (group(0, A), group(10, A)[:-188]),
            (group(0, A), group(10, A, spacing=0.3)),
            (group(0, A) + group(60, B), group(10, A)),
        ]:
            guard = HLSReplayGuard("test")
            guard.published(Segment(history, 4, video_pid=VIDEO_PID))
            guard.boundary(False, provider_switch=True)
            self.assertFalse(guard.drop_group(new, VIDEO_PID, 1))
            self.assertFalse(guard.drop_group(group(11, A), VIDEO_PID, 1))

    def test_switch_requires_a_consistent_clock_offset_and_isolates_future_reconnects(self):
        for second_start in (1, 2):
            guard = HLSReplayGuard("test")
            guard.published(Segment(group(100, A) + group(101, B), 2, video_pid=VIDEO_PID))
            guard.boundary(False, provider_switch=True)
            self.assertTrue(guard.drop_group(group(0, A), VIDEO_PID, 1))
            self.assertEqual(guard.drop_group(group(second_start, B), VIDEO_PID, 1), second_start == 1)
            guard.published(Segment(group(3, C), 1, discontinuity=True, video_pid=VIDEO_PID))
            guard.boundary(True)
            self.assertFalse(guard.drop_group(group(4, A), VIDEO_PID, 1))

    def test_manager_publishes_single_tag_no_repeated_video_and_contiguous_sequence(self):
        for switched, restarted in ((False, True), (True, False), (True, True)):
            with self.subTest(switched=switched, restarted=restarted):
                self._assert_manager_join(switched, restarted)

    def _assert_manager_join(self, switched, restarted):
        buf = MagicMock()
        buf.index = 2
        buf.resolve_join_position.return_value = (0, None)
        buf.discontinuities_in_range.return_value = [2] if switched else []
        buf.reconnects_in_range.return_value = [2] if restarted else []
        manager = HLSOutputManager.__new__(HLSOutputManager)
        manager.channel_id = "test"
        manager.fmt = "hls"
        manager.ts_buffer = buf
        manager.running = True
        manager.segment_duration = 4
        manager.adv_target = 6
        manager.start_behind = 5
        manager._window = []
        manager._set_state = MagicMock()
        manager._prune_playlist_window = MagicMock()
        manager._maybe_write_playlist_state = MagicMock()
        manager.segment_buffer = MagicMock(index=0)
        stored = []

        def store(data):
            manager.segment_buffer.index += 1
            stored.append(data)
            return True

        def read(index):
            if index:
                manager.running = False
                return [], index
            return [
                (1, TABLES + group(100, A) + group(101, B)),
                (2, TABLES + group(0, B) + group(1, C) + group(2, D)),
            ], 2

        manager.segment_buffer.put_chunk.side_effect = store
        buf.get_optimized_client_data_indexed.side_effect = read
        manager._segmenter_loop()
        self.assertEqual(
            [video_labels(data) for data in stored], [list(A), list(B), list(C)]
        )
        playlist = render_media_playlist(manager._window, 4, adv_target=6)
        self.assertEqual([e["seq"] for e in manager._window], [1, 2, 3])
        self.assertEqual(playlist.count("#EXT-X-DISCONTINUITY"), 1)
        self.assertIn("2.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:1.000,\n3.ts", playlist)
