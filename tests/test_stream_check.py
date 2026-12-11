import subprocess
import unittest
from unittest import mock

from my_tv_collect import stream_check


class StreamContentTests(unittest.TestCase):
    def run_check(self, stderr):
        completed = subprocess.CompletedProcess([], 0, stderr=stderr.encode())
        with mock.patch.object(stream_check.subprocess, "run", return_value=completed):
            return stream_check.check_stream_content("http://example", sample_seconds=8)

    def test_rejects_long_black_picture(self):
        self.assertEqual(
            self.run_check("black_start:0 black_end:7 black_duration:7"),
            (False, stream_check.BLACK_SCREEN),
        )

    def test_allows_short_black_transition(self):
        self.assertEqual(
            self.run_check("black_start:1 black_end:2 black_duration:1"),
            (True, stream_check.OK),
        )

    def test_rejects_freeze_marker(self):
        self.assertEqual(
            self.run_check("[freezedetect] freeze_start: 0"),
            (False, stream_check.FROZEN_VIDEO),
        )

    def test_timeout_is_quarantined(self):
        with mock.patch.object(
                stream_check.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 12)):
            self.assertEqual(
                stream_check.check_stream_content("http://example", sample_seconds=8),
                (False, stream_check.TIMEOUT),
            )


class StreamProbeTests(unittest.TestCase):
    """probe_stream_info() parses `ffprobe -of csv=p=0:nk=0` output.

    The fixtures are real ffprobe output: it emits the fields in its own order
    regardless of the order requested, and omits the ones a stream lacks, so an
    audio track prints two fields where a video track prints four.
    """

    def probe(self, stdout, returncode=0, stderr=b""):
        completed = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
        with mock.patch.object(stream_check.subprocess, "run", return_value=completed):
            return stream_check.probe_stream_info("http://example")

    def test_reads_frame_size_and_frame_rate(self):
        info = self.probe(b"codec_type=video,width=1920,height=1080,r_frame_rate=25/1\n"
                          b"codec_type=audio,r_frame_rate=0/0\n")
        self.assertEqual(
            (info.has_video, info.has_audio, info.width, info.height, info.error),
            (True, True, 1920, 1080, stream_check.OK),
        )
        self.assertEqual(info.fps, 25.0)
        self.assertEqual(info.resolution, "1920x1080")

    def test_rational_frame_rate_is_converted(self):
        info = self.probe(b"codec_type=video,width=640,height=480,r_frame_rate=30000/1001\n")
        self.assertAlmostEqual(info.fps, 29.97, places=2)

    def test_audio_only_stream_is_rejected(self):
        info = self.probe(b"codec_type=audio,r_frame_rate=0/0\n")
        self.assertEqual(
            (info.has_video, info.has_audio, info.error),
            (False, True, stream_check.NO_VIDEO_TRACK),
        )
        self.assertEqual(info.resolution, "")

    def test_audio_frame_rate_is_not_mistaken_for_a_video_size(self):
        """Positional parsing would read the audio row's "0/0" as a width."""
        info = self.probe(b"codec_type=audio,r_frame_rate=0/0\n"
                          b"codec_type=video,width=1280,height=720,r_frame_rate=50/1\n")
        self.assertEqual((info.width, info.height, info.fps), (1280, 720, 50.0))

    def test_largest_video_track_wins(self):
        info = self.probe(b"codec_type=video,width=160,height=90,r_frame_rate=1/1\n"
                          b"codec_type=video,width=1280,height=720,r_frame_rate=25/1\n")
        self.assertEqual((info.width, info.height, info.fps), (1280, 720, 25.0))

    def test_video_track_without_a_frame_size_is_still_video(self):
        info = self.probe(b"codec_type=video,r_frame_rate=25/1\n")
        self.assertEqual(
            (info.has_video, info.pixels, info.tier, info.error),
            (True, 0, 0, stream_check.OK),
        )

    def test_probe_failure_is_classified(self):
        info = self.probe(b"", returncode=1, stderr=b"Server returned 403 Forbidden")
        self.assertEqual((info.has_video, info.error), (False, stream_check.FORBIDDEN))

    def test_probe_timeout_is_reported(self):
        with mock.patch.object(
                stream_check.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 10)):
            info = stream_check.probe_stream_info("http://example")
        self.assertEqual((info.has_video, info.error), (False, stream_check.TIMEOUT))

    def test_resolution_tiers_round_down_to_a_rung(self):
        rungs = {2160: 2160, 1088: 1080, 1080: 1080, 720: 720, 576: 576, 200: 0}
        for height, expected in rungs.items():
            with self.subTest(height=height):
                info = stream_check.StreamInfo(has_video=True, width=16, height=height)
                self.assertEqual(info.tier, expected)

    def test_track_wrapper_still_answers_the_video_question(self):
        completed = subprocess.CompletedProcess(
            [], 0, stdout=b"codec_type=video,width=1920,height=1080,r_frame_rate=25/1\n", stderr=b"")
        with mock.patch.object(stream_check.subprocess, "run", return_value=completed):
            self.assertEqual(
                stream_check.check_stream_tracks("http://example"),
                (True, False, stream_check.OK),
            )


if __name__ == "__main__":
    unittest.main()
