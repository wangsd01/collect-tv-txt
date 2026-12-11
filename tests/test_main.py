import argparse
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import main

# Probe results standing in for ordinary feeds, so a test only has to spell out
# the resolution when that is what it is about.
HD = main.StreamInfo(has_video=True, has_audio=True, width=1920, height=1080, fps=25.0)
SD = main.StreamInfo(has_video=True, has_audio=True, width=640, height=480, fps=25.0)
AUDIO_ONLY = main.StreamInfo(has_video=False, has_audio=True, error="NO_VIDEO_TRACK")


def verdict(result):
    """A StreamResult's decision, without the probe details."""
    return result.url, result.valid, result.speed, result.reason


class MainTests(unittest.TestCase):
    def test_parse_txt_and_m3u_deduplicates_and_filters(self):
        texts = ["cctv1高清,http://one\n湖南卫视,http://no\n",
                 "#EXTM3U\n#EXTINF:-1,CCTV-1\nhttp://one\n#EXTINF:-1,CCTV2财经\nhttp://two$note\n"]
        self.assertEqual(main.parse_cctv_channels(texts), {"CCTV1": ["http://one"], "CCTV2": ["http://two"]})

    def test_parse_selected_satellite_channels_and_groups_them(self):
        texts = ["浙江卫视高清,http://zj\n东方卫视,http://sh\n广东珠江频道,http://no\n"]
        channels = main.parse_channels(texts)
        self.assertEqual(channels, {"浙江卫视": ["http://zj"], "东方卫视": ["http://sh"]})

        txt, m3u = main.render_outputs(channels)
        self.assertIn("卫视频道,#genre#\n东方卫视,http://sh\n浙江卫视,http://zj", txt)
        self.assertIn('group-title="卫视频道",浙江卫视', m3u)

    def test_same_url_under_different_channels_is_quarantined(self):
        texts = [
            "CCTV1,http://shared\nCCTV2,http://shared\n"
            "CCTV1,http://cctv1-good\nCCTV2,http://cctv2-good\n"
        ]
        self.assertEqual(
            main.parse_cctv_channels(texts),
            {"CCTV1": ["http://cctv1-good"], "CCTV2": ["http://cctv2-good"]},
        )

    def test_channel_aliases_do_not_create_false_url_conflict(self):
        texts = ["CCTV-1,http://same\ncctv1高清,http://same\n"]
        self.assertEqual(main.parse_cctv_channels(texts), {"CCTV1": ["http://same"]})

    def test_cctv4_asia_alias_merges_before_conflict_detection(self):
        texts = ["CCTV4,http://same\nCCTV4ASIA,http://same\n"]
        self.assertEqual(main.parse_cctv_channels(texts), {"CCTV4": ["http://same"]})

    def test_parse_shandong_and_jinan_channels_and_groups_them(self):
        texts = [
            "山东综艺频道,http://zy\n山东生活,http://sh\n"
            "济南新闻综合频道,http://jn\n济南都市,http://ds\n"
            "济南影视,http://ys\n临沂新闻综合,http://no\n"
        ]
        channels = main.parse_channels(texts)
        self.assertNotIn("临沂新闻综合", channels)

        txt, m3u = main.render_outputs(channels)
        self.assertIn("山东频道,#genre#", txt)
        self.assertIn("山东综艺,http://zy", txt)
        self.assertIn("济南频道,#genre#", txt)
        self.assertIn("济南新闻综合,http://jn", txt)
        self.assertIn('group-title="济南频道",济南影视', m3u)

    def test_stability_filter_keeps_only_valid(self):
        values = {"good": main.StreamResult("good", True, 2.0, "OK", HD),
                  "bad": main.StreamResult("bad", False, 0.0, "TIMEOUT")}
        with mock.patch.object(main, "validate_stream", side_effect=lambda _channel, url, *_: values[url]):
            self.assertEqual(main.stable_channels({"CCTV1": ["bad", "good"]}, workers=2, overrides={}), {"CCTV1": ["good"]})

    def test_higher_resolution_outranks_a_faster_lower_resolution_stream(self):
        """--sort-by resolution,speed: the 1080p feed wins despite being slower."""
        values = {
            "sd": main.StreamResult("sd", True, 9.0, "OK", SD),
            "hd": main.StreamResult("hd", True, 1.1, "OK", HD),
        }
        with mock.patch.object(main, "validate_stream", side_effect=lambda _channel, url, *_: values[url]):
            self.assertEqual(
                main.stable_channels({"CCTV1": ["sd", "hd"]}, workers=2, overrides={}),
                {"CCTV1": ["hd", "sd"]},
            )

    def test_sort_by_speed_alone_ignores_resolution(self):
        values = {
            "sd": main.StreamResult("sd", True, 9.0, "OK", SD),
            "hd": main.StreamResult("hd", True, 1.1, "OK", HD),
        }
        with mock.patch.object(main, "validate_stream", side_effect=lambda _channel, url, *_: values[url]):
            self.assertEqual(
                main.stable_channels({"CCTV1": ["sd", "hd"]}, workers=2, overrides={},
                                     sort_by=("speed",)),
                {"CCTV1": ["sd", "hd"]},
            )

    def test_streams_in_one_resolution_rung_are_ordered_by_speed(self):
        """1920x1088 and 1920x1080 share a rung, so speed decides between them."""
        odd = main.StreamInfo(has_video=True, width=1920, height=1088, fps=25.0)
        values = {
            "slow": main.StreamResult("slow", True, 1.1, "OK", odd),
            "fast": main.StreamResult("fast", True, 4.0, "OK", HD),
        }
        with mock.patch.object(main, "validate_stream", side_effect=lambda _channel, url, *_: values[url]):
            self.assertEqual(
                main.stable_channels({"CCTV1": ["slow", "fast"]}, workers=2, overrides={}),
                {"CCTV1": ["fast", "slow"]},
            )

    def test_validate_stream_rejects_bad_content(self):
        with mock.patch.object(main, "probe_stream_info", return_value=HD), \
                mock.patch.object(main, "check_stream_quality", return_value=(False, 1.5, "OK")), \
                mock.patch.object(main, "check_stream_content", return_value=(False, "FROZEN_VIDEO")):
            self.assertEqual(
                verdict(main.validate_stream("CCTV1", "http://example", 3, 3, 8)),
                ("http://example", False, 1.5, "FROZEN_VIDEO"),
            )

    def test_zero_content_duration_disables_picture_filter(self):
        with mock.patch.object(main, "probe_stream_info", return_value=HD), \
                mock.patch.object(main, "check_stream_quality", return_value=(False, 1.5, "OK")), \
                mock.patch.object(main, "check_stream_content", return_value=(True, "OK")) as content:
            self.assertEqual(main.validate_stream("CCTV1", "http://example", 3, 3, 0)[1], True)
            content.assert_called_once_with("http://example", sample_seconds=0, connect_grace=3)

    def test_verified_off_air_stream_is_allowed_when_a_frame_decodes(self):
        overrides = {("CCTV10", "http://off-air"): {"decision": "allow_if_frame"}}
        with mock.patch.object(main, "probe_stream_info", return_value=HD), \
                mock.patch.object(main, "check_stream_quality", return_value=(True, 0.0, "DECODE_ERROR")), \
                mock.patch.object(main, "check_stream_frame", return_value=(True, "OK")):
            self.assertEqual(
                verdict(main.validate_stream("CCTV10", "http://off-air", 3, 3, 8, overrides)),
                ("http://off-air", True, 0.0, "MANUAL_ALLOW"),
            )

    def test_manually_rejected_wrong_channel_is_not_probed(self):
        overrides = {("CCTV6", "http://ad"): {"decision": "reject"}}
        with mock.patch.object(main, "check_stream_quality") as quality:
            self.assertEqual(
                main.validate_stream("CCTV6", "http://ad", 3, 3, 8, overrides)[1], False,
            )
            quality.assert_not_called()

    def test_audio_only_stream_is_rejected_before_decode(self):
        with mock.patch.object(main, "probe_stream_info", return_value=AUDIO_ONLY), \
                mock.patch.object(main, "check_stream_quality") as quality:
            self.assertEqual(
                verdict(main.validate_stream("山东生活", "http://audio-only", 3, 3, 8)),
                ("http://audio-only", False, 0.0, "NO_VIDEO_TRACK"),
            )
            quality.assert_not_called()

    def test_stream_below_min_resolution_is_rejected_before_decode(self):
        with mock.patch.object(main, "probe_stream_info", return_value=SD), \
                mock.patch.object(main, "check_stream_quality") as quality:
            result = main.validate_stream("CCTV1", "http://sd", 3, 3, 8,
                                          min_pixels=main.parse_resolution("1280x720"))
            self.assertEqual((result.valid, result.reason), (False, "LOW_RESOLUTION_640x480"))
            quality.assert_not_called()

    def test_four_by_three_hd_passes_a_720p_floor(self):
        """The floor compares frame area, so a 1440x1080 feed is not dropped."""
        hd_4x3 = main.StreamInfo(has_video=True, width=1440, height=1080, fps=25.0)
        with mock.patch.object(main, "probe_stream_info", return_value=hd_4x3), \
                mock.patch.object(main, "check_stream_quality", return_value=(False, 1.5, "OK")), \
                mock.patch.object(main, "check_stream_content", return_value=(True, "OK")):
            self.assertTrue(main.validate_stream(
                "CCTV1", "http://hd43", 3, 3, 8,
                min_pixels=main.parse_resolution("1280x720")).valid)

    def test_stream_above_max_resolution_is_rejected(self):
        uhd = main.StreamInfo(has_video=True, width=3840, height=2160, fps=25.0)
        with mock.patch.object(main, "probe_stream_info", return_value=uhd), \
                mock.patch.object(main, "check_stream_quality") as quality:
            result = main.validate_stream("CCTV1", "http://uhd", 3, 3, 8,
                                          max_pixels=main.parse_resolution("1920x1080"))
            self.assertEqual((result.valid, result.reason), (False, "HIGH_RESOLUTION_3840x2160"))
            quality.assert_not_called()

    def test_unknown_resolution_is_never_dropped_by_the_filter(self):
        """ffprobe sometimes reports a video track with no frame size."""
        sizeless = main.StreamInfo(has_video=True, has_audio=True)
        with mock.patch.object(main, "probe_stream_info", return_value=sizeless), \
                mock.patch.object(main, "check_stream_quality", return_value=(False, 1.5, "OK")), \
                mock.patch.object(main, "check_stream_content", return_value=(True, "OK")):
            self.assertTrue(main.validate_stream(
                "CCTV1", "http://sizeless", 3, 3, 8,
                min_pixels=main.parse_resolution("1280x720")).valid)

    def test_vod_playlist_is_rejected_before_decode(self):
        with mock.patch.object(main, "is_vod_playlist", return_value=True), \
                mock.patch.object(main, "probe_stream_info") as probe:
            self.assertEqual(
                verdict(main.validate_stream("东方卫视", "http://recorded.m3u8", 3, 3, 8)),
                ("http://recorded.m3u8", False, 0.0, "VOD_PLAYLIST"),
            )
            probe.assert_not_called()

    def test_manual_override_bypasses_vod_rejection(self):
        overrides = {("CCTV10", "http://slate.m3u8"): {"decision": "allow_if_frame"}}
        with mock.patch.object(main, "is_vod_playlist", return_value=True) as vod, \
                mock.patch.object(main, "probe_stream_info", return_value=HD), \
                mock.patch.object(main, "check_stream_quality", return_value=(True, 0.0, "DECODE_ERROR")), \
                mock.patch.object(main, "check_stream_frame", return_value=(True, "OK")):
            self.assertEqual(
                main.validate_stream("CCTV10", "http://slate.m3u8", 3, 3, 8, overrides)[1], True,
            )
            vod.assert_not_called()

    def test_total_failure_does_not_overwrite_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            txt, m3u = Path(directory) / "a.txt", Path(directory) / "a.m3u"
            txt.write_text("old", encoding="utf-8"); m3u.write_text("old", encoding="utf-8")
            with mock.patch.object(main, "SOURCE_URLS", ["https://invalid"]), mock.patch.object(main, "fetch_source", side_effect=TimeoutError()):
                self.assertEqual(main.main(["--output-txt", str(txt), "--output-m3u", str(m3u)]), 1)
            self.assertEqual(txt.read_text(encoding="utf-8"), "old"); self.assertEqual(m3u.read_text(encoding="utf-8"), "old")

    def test_render_m3u_pairs(self):
        _, m3u = main.render_outputs({"CCTV2": ["http://two"], "CCTV1": ["http://one"]})
        self.assertEqual(m3u.splitlines()[0], "#EXTM3U")
        self.assertEqual(m3u.splitlines()[1:], ['#EXTINF:-1 group-title="央视频道",CCTV1', "http://one", '#EXTINF:-1 group-title="央视频道",CCTV2', "http://two"])


class PreviousPlaylistTests(unittest.TestCase):
    """The previous playlist is re-probed as a candidate source, never trusted."""

    PREVIOUS = ("更新时间,#genre#\n20260101-00-00-00,url\n\n"
                "央视频道,#genre#\nCCTV1,http://still-works\nCCTV1,http://now-dead\n")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.txt = Path(directory.name) / "out.txt"
        self.txt.write_text(self.PREVIOUS, encoding="utf-8")

    def collect(self, source_text, alive, *, ignore_previous=False, max_candidates=30):
        args = argparse.Namespace(
            source_timeout=1, source_workers=1, stream_workers=2, decode_seconds=1,
            connect_grace=1, max_candidates=max_candidates, content_check_seconds=0,
            max_streams=10, output_txt=self.txt, ignore_previous=ignore_previous,
            min_pixels=0, max_pixels=0, sort_by=main.DEFAULT_SORT_BY,
        )
        fetch = (mock.Mock(side_effect=TimeoutError()) if source_text is None
                 else mock.Mock(return_value=source_text))
        with mock.patch.object(main, "SOURCE_URLS", ["https://source"]), \
                mock.patch.object(main, "fetch_source", fetch), \
                mock.patch.object(main, "load_stream_overrides", return_value={}), \
                mock.patch.object(main, "validate_stream",
                                  side_effect=lambda _channel, url, *_: main.StreamResult(
                                      url, url in alive, 1.0, "OK", HD)):
            return main.collect(args)

    def test_previously_working_stream_survives_being_dropped_upstream(self):
        result = self.collect("CCTV2,http://fresh\n", {"http://still-works", "http://fresh"})
        self.assertEqual(result, {"CCTV1": ["http://still-works"], "CCTV2": ["http://fresh"]})

    def test_previously_published_stream_that_died_is_dropped(self):
        result = self.collect("CCTV2,http://fresh\n", {"http://fresh"})
        self.assertEqual(result, {"CCTV2": ["http://fresh"]})

    def test_all_sources_failing_still_publishes_what_the_previous_run_found(self):
        self.assertEqual(self.collect(None, {"http://still-works"}),
                         {"CCTV1": ["http://still-works"]})

    def test_all_sources_failing_with_no_usable_previous_playlist_fails(self):
        self.txt.write_text("old", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.collect(None, {"http://still-works"})

    def test_ignore_previous_builds_from_upstream_only(self):
        result = self.collect("CCTV2,http://fresh\n", {"http://still-works", "http://fresh"},
                              ignore_previous=True)
        self.assertEqual(result, {"CCTV2": ["http://fresh"]})

    def test_previous_urls_are_not_truncated_by_max_candidates(self):
        result = self.collect("CCTV1,http://fresh\n", {"http://still-works"}, max_candidates=1)
        self.assertEqual(result, {"CCTV1": ["http://still-works"]})

    def test_missing_previous_playlist_is_not_an_error(self):
        self.txt.unlink()
        self.assertEqual(self.collect("CCTV2,http://fresh\n", {"http://fresh"}),
                         {"CCTV2": ["http://fresh"]})


class CctvChannelPredicateTest(unittest.TestCase):
    def test_accepts_real_numbered_and_named_channels(self):
        for name in ("CCTV1", "CCTV17", "CCTV5+", "CCTV4K", "CCTV8K", "CCTV+",
                     "CCTV第1剧场", "CCTV台球", "CCTV俄语"):
            self.assertTrue(main.is_cctv_channel(name), name)

    def test_rejects_out_of_range_numbers(self):
        # Upstream typos in the kimwang1978 sources; real CCTV numbering ends at 17.
        for name in ("CCTV18", "CCTV22", "CCTV32", "CCTV42", "CCTV52",
                     "CCTV62", "CCTV72", "CCTV82", "CCTV92", "CCTV99"):
            self.assertFalse(main.is_cctv_channel(name), name)

    def test_rejects_non_channel_chinese_names(self):
        # 中央电视塔 webcams become CCTV电视塔* via the 中央 -> CCTV rewrite.
        for name in ("CCTV电视塔东", "CCTV电视塔南", "CCTVCCTN国际",
                     "CCTV★移动传媒", "CCTVKUNNAMKULAM", "CCTV", "北京卫视"):
            self.assertFalse(main.is_cctv_channel(name), name)

    def test_variant_spellings_merge_into_one_channel(self):
        texts = ["央视文化,http://a\nCCTV-文化精品,http://b\nCCTV兵器,http://c\n"
                 "CCTV-兵器科技,http://d\nCCTV国防军事,http://e\nCCTV-7,http://f\n"]
        self.assertEqual(
            main.parse_cctv_channels(texts),
            {"CCTV文化精品": ["http://a", "http://b"],
             "CCTV兵器科技": ["http://c", "http://d"],
             "CCTV7": ["http://e", "http://f"]},
        )

    def test_junk_channel_names_are_dropped_from_output(self):
        texts = ["CCTV22,http://junk\nCCTV电视塔东,http://cam\nCCTV1,http://good\n"]
        self.assertEqual(main.parse_cctv_channels(texts), {"CCTV1": ["http://good"]})
