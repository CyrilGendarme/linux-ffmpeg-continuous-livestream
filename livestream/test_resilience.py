"""The radio keeps playing through bad tracks, mixer errors and its own restarts; lighter piping.

    python -m unittest livestream.test_resilience
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from livestream import audio_feed
from livestream.audio_feed import AudioFeeder
from livestream.ffmpeg import build_decoder_command, build_ffmpeg_command, overlay_fps, overlay_queue_size
from livestream.runner import BackgroundFeed, ResumeState


def make_track(path: Path, seconds: float) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=d={seconds}",
                    "-ar", "48000", "-ac", "2", str(path)], check=True)


def play(feeder: AudioFeeder) -> list:
    started = []
    feeder.feed(io.BytesIO(), started.append, threading.Event())
    return started


@mock.patch.object(audio_feed, "FAILURE_PAUSE_SECONDS", 0.0)
class PlaylistSurvivesErrorsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.a, self.b = Path(self.folder.name) / "a.mp3", Path(self.folder.name) / "b.mp3"
        make_track(self.a, 2)
        make_track(self.b, 2)

    def tearDown(self):
        self.folder.cleanup()

    def test_track_that_cannot_be_opened_is_skipped(self):
        def prepare(track):
            if track == self.a:
                raise OSError(12, "Cannot allocate memory")
            return True

        log = []
        feeder = AudioFeeder(iter([self.a, self.b]), 0.5, log.append, prepare=prepare)
        self.assertEqual(play(feeder), [self.b])
        skipped = [line for line in log if "track-skipped" in line]
        self.assertEqual(len(skipped), 1, log)
        self.assertIn("a.mp3 could not be opened", skipped[0])

    def test_mixer_error_reopens_the_current_track_where_it_was(self):
        reads = []
        real_read = audio_feed.TrackDecoder.read

        def read(decoder, frames):
            reads.append(decoder.track)
            if decoder.track == self.a and reads.count(self.a) == 6:  # mid-track
                raise RuntimeError("boom")
            return real_read(decoder, frames)

        log = []
        feeder = AudioFeeder(iter([self.a, self.b]), 0.5, log.append)
        with mock.patch.object(audio_feed.TrackDecoder, "read", read):
            self.assertEqual(play(feeder), [self.a, self.b])  # a is not announced twice
        errors = [line for line in log if "audio-error" in line]
        self.assertEqual(len(errors), 1, log)
        self.assertIn("during a.mp3", errors[0])
        self.assertIn("reopening a.mp3 at", errors[0])
        self.assertTrue([line for line in log if line.startswith("Resuming a.mp3 at")], log)
        self.assertAlmostEqual(feeder.frames_written / 48000, 4.0, delta=0.15)  # nothing skipped

    def test_second_error_at_the_same_place_skips_the_track(self):
        real_read = audio_feed.TrackDecoder.read

        def read(decoder, frames):
            if decoder.track == self.a and decoder.start_seconds == 0 and decoder.frames_read >= 48000:
                raise RuntimeError("boom")  # always at 1 s
            if decoder.track == self.a and decoder.start_seconds > 0 and decoder.frames_read >= 9600:
                raise RuntimeError("boom again")  # and again soon after it is reopened
            return real_read(decoder, frames)

        log = []
        feeder = AudioFeeder(iter([self.a, self.b]), 0.0, log.append)
        with mock.patch.object(audio_feed.TrackDecoder, "read", read):
            self.assertEqual(play(feeder), [self.a, self.b])
        errors = [line for line in log if "audio-error" in line]
        self.assertEqual(len(errors), 2, log)
        self.assertIn("reopening a.mp3", errors[0])
        self.assertIn("continuing with the next track", errors[1])


class RealtimeCatchUpTest(unittest.TestCase):
    def test_a_stall_is_caught_up_instead_of_kept(self):
        settings = SimpleNamespace(video_fps=30, overlay_fps=15, video_size="1280x720", background_size="1280x720",
                                   video_bitrate="3000k", video_bufsize=None, rc_lookahead=None, video_preset="ultrafast",
                                   encoder_threads=0, keyframe_seconds=2, audio_bitrate="160k", network_timeout=10)
        graph = build_ffmpeg_command(3, 4, 5, 6, "rtmp://127.0.0.1/radio", "flv", settings)
        graph = graph[graph.index("-filter_complex") + 1]
        self.assertIn(",realtime=limit=60[vout]", graph)  # FFmpeg's 2 s default keeps any longer stall
        self.assertIn("[4:a]arealtime=limit=60[aout]", graph)


class FadeTest(unittest.TestCase):
    def test_tracks_fade_out_then_in_without_overlapping(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.wav", Path(folder) / "b.wav"
            make_track(a, 3)
            make_track(b, 3)
            sink = io.BytesIO()
            feeder = AudioFeeder(iter([a, b]), 0.5, print, fade_out_seconds=1.0)
            self.assertTrue(feeder.feed(sink, lambda _track: None, threading.Event()))
        samples = array("f")
        samples.frombytes(sink.getvalue())
        left = samples[::2]
        self.assertEqual(len(left), 6 * 48000)  # 3 s + 3 s: nothing overlaps, nothing is dropped

        def level(start: float) -> float:  # peak over 50 ms
            first = int(start * 48000)
            return max(abs(value) for value in left[first:first + 2400])

        full = level(1.5)
        self.assertLess(level(0.0), 0.15 * full)  # a fades in
        self.assertAlmostEqual(level(2.0), full, delta=0.05 * full)  # its fade-out starts at 2 s
        self.assertLess(level(2.5), 0.6 * full)
        self.assertLess(level(2.95), 0.1 * full)  # silent at the end of a
        self.assertLess(level(3.0), 0.15 * full)  # b starts silent
        self.assertAlmostEqual(level(3.6), full, delta=0.05 * full)  # and is at full volume after 0.5 s

    def test_silence_between_tracks(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.wav", Path(folder) / "b.wav"
            make_track(a, 2)
            make_track(b, 2)
            sink, started = io.BytesIO(), []
            feeder = AudioFeeder(iter([a, b]), 0.5, print, fade_out_seconds=0.5, gap_seconds=1.5)
            self.assertTrue(feeder.feed(sink, started.append, threading.Event()))
        samples = array("f")
        samples.frombytes(sink.getvalue())
        left = samples[::2]
        self.assertEqual(len(left), int(5.5 * 48000))  # 2 s + 1.5 s of silence + 2 s, none after the last track
        self.assertEqual(max(abs(value) for value in left[2 * 48000:int(3.5 * 48000)]), 0.0)
        full = max(abs(value) for value in left[48000:int(1.4 * 48000)])
        self.assertGreater(full, 0.0)
        self.assertAlmostEqual(max(abs(value) for value in left[int(4.5 * 48000):5 * 48000]), full, delta=0.05 * full)
        self.assertEqual(started, [a, b])

    def test_silence_is_shortened_by_what_the_switcher_catches_up(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.wav", Path(folder) / "b.wav"
            make_track(a, 1)
            make_track(b, 1)
            for behind, silence in ((0.5, 1.0), (5.0, audio_feed.MIN_GAP_SECONDS)):
                sink, log = io.BytesIO(), []
                feeder = AudioFeeder(iter([a, b]), 0.0, log.append, gap_seconds=1.5, catch_up=lambda: behind)
                self.assertTrue(feeder.feed(sink, lambda _track: None, threading.Event()))
                self.assertAlmostEqual(len(sink.getvalue()) / 8 / 48000, 2 + silence, places=3)
                self.assertIn(f"shortened to {silence:.1f}s", "".join(log))


class OutputLagFileTest(unittest.TestCase):
    def test_published_lag_is_read_back_until_it_is_stale(self):
        from livestream import health
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(health.read_output_lag(folder), 0.0)  # no switcher
            health.write_output_lag(folder, 1.75)
            self.assertEqual(health.read_output_lag(folder), 1.75)
            health.write_output_lag(folder, -0.4)
            self.assertEqual(health.read_output_lag(folder), 0.0)  # ahead: nothing to catch up
            health.write_output_lag(folder, 2.0)
            with mock.patch.object(health.time, "time", return_value=time.time() + 60):
                self.assertEqual(health.read_output_lag(folder), 0.0)  # the switcher stopped


@mock.patch.object(audio_feed, "PREPARE_AHEAD_SECONDS", 1.5)
class PrepareAheadTest(unittest.TestCase):
    def test_next_track_is_ready_before_the_current_one_ends(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.wav", Path(folder) / "b.wav"
            make_track(a, 4)
            make_track(b, 1)
            seen = {}

            def prepare(track):
                if track == b:  # where a stood when b's download was waited for
                    seen["current"], seen["written"] = feeder.current_track, feeder.track_frames_written
                return True

            feeder = AudioFeeder(iter([a, b]), 0.0, print, prepare=prepare, fade_out_seconds=0.5)
            self.assertEqual(play(feeder), [a, b])
        self.assertEqual(seen["current"], a)
        self.assertLess(seen["written"], 4 * 48000 - 0.4 * 48000)  # a still had its fade-out to play


class OneFeederAtATimeTest(unittest.TestCase):
    def test_a_new_encoder_waits_for_the_old_feed_instead_of_skipping(self):
        """An encoder restart while the mixer waits for the next track's download skipped tracks."""
        with tempfile.TemporaryDirectory() as folder:
            tracks = [Path(folder) / f"{name}.wav" for name in "abc"]
            for track in tracks:
                make_track(track, 1)
            downloaded = threading.Event()
            log = []
            feeder = AudioFeeder(iter(tracks), 0.0, log.append,
                                 prepare=lambda track: track != tracks[1] or downloaded.wait(10))

            class DeadAfter(io.BytesIO):
                broken = False

                def write(self, data):
                    if self.broken:
                        raise BrokenPipeError
                    return super().write(data)

            old_started, new_started, stop_old, old_sink = [], [], threading.Event(), DeadAfter()
            old = threading.Thread(target=self.feed, args=(feeder, old_sink, old_started, stop_old))
            old.start()
            deadline = time.monotonic() + 5
            while feeder.frames_written < 48000 and time.monotonic() < deadline:
                time.sleep(0.05)  # a played in full; the mixer now waits for b
            stop_old.set()
            old_sink.broken = True  # the encoder died
            old.join(1)
            self.assertTrue(old.is_alive())  # still waiting for b
            new = threading.Thread(target=self.feed, args=(feeder, io.BytesIO(), new_started, threading.Event()))
            new.start()
            time.sleep(0.5)
            downloaded.set()
            new.join(10)
            old.join(10)
        # The old feed sees b start and returns; the new one (re)announces it: nothing is skipped.
        self.assertEqual([track.name for track in old_started], ["a.wav", "b.wav"], log)
        self.assertEqual([track.name for track in new_started], ["b.wav", "c.wav"], log)
        self.assertAlmostEqual(feeder.frames_written / 48000, 3.0, delta=0.15)
        self.assertFalse([line for line in log if "audio-error" in line], log)

    @staticmethod
    def feed(feeder, sink, started, stop) -> None:
        try:
            feeder.feed(sink, started.append, stop)
        except BrokenPipeError:
            pass


class StartOffsetTest(unittest.TestCase):
    def test_first_track_starts_part_way_in(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = Path(folder) / "a.mp3", Path(folder) / "b.mp3"
            make_track(a, 10)
            make_track(b, 2)
            log = []
            feeder = AudioFeeder(iter([a, b]), 0.0, log.append, start_seconds=6.0)
            positions = []
            sink = io.BytesIO()

            def started(track):
                positions.append((track.name, feeder.track_frames_written / 48000))

            self.assertTrue(feeder.feed(sink, started, threading.Event()))
            self.assertEqual(positions, [("a.mp3", 6.0), ("b.mp3", 0.0)])  # the offset applies once
            played = feeder.frames_written / 48000
            self.assertAlmostEqual(played, 4.0 + 2.0, delta=0.2)
            self.assertFalse([line for line in log if "track-cut" in line], log)  # 4 of 10 s is not a cut
            self.assertIn("Resuming a.mp3 at 0:06", log)

    def test_decoder_seeks_before_its_input(self):
        command = build_decoder_command(Path("t.mp3"), 0.0, 12.5)
        self.assertEqual(command[command.index("-ss") + 1], "12.500")
        self.assertLess(command.index("-ss"), command.index("-i"))
        self.assertNotIn("-ss", build_decoder_command(Path("t.mp3")))


class ResumeStateTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.track = Path(self.folder.name) / "song.mp3"
        self.track.write_bytes(b"x")
        self.path = Path(self.folder.name) / "resume.json"

    def tearDown(self):
        self.folder.cleanup()

    def feeder(self, seconds: float) -> SimpleNamespace:
        return SimpleNamespace(current_track=self.track, track_frames_written=int(seconds * 48000))

    def test_resumes_a_little_before_the_last_position(self):
        ResumeState(self.path, print).maybe_save(self.feeder(100.0))
        self.assertEqual(ResumeState(self.path, print).load(), (self.track, 92.0))

    def test_old_state_or_missing_track_is_ignored(self):
        ResumeState(self.path, print).maybe_save(self.feeder(100.0))
        state = json.loads(self.path.read_text())
        self.path.write_text(json.dumps({**state, "saved": time.time() - 3600}))
        self.assertIsNone(ResumeState(self.path, print).load())
        self.path.write_text(json.dumps({**state, "track": str(self.track) + ".gone"}))
        self.assertIsNone(ResumeState(self.path, print).load())
        self.path.write_text("not json")
        self.assertIsNone(ResumeState(self.path, print).load())

    def test_a_track_that_keeps_crashing_the_radio_is_given_up(self):
        ResumeState(self.path, print).maybe_save(self.feeder(100.0))
        log = []
        for _restart in range(ResumeState.RESUME_MAX_ATTEMPTS):
            state = ResumeState(self.path, log.append)
            self.assertIsNotNone(state.load())
            state.maybe_save(self.feeder(95.0), force=True)  # crashes again soon after
        self.assertIsNone(ResumeState(self.path, log.append).load())
        self.assertIn("resume-skipped", log[-1])

    def test_attempts_reset_once_it_plays_on(self):
        ResumeState(self.path, print).maybe_save(self.feeder(100.0))
        state = ResumeState(self.path, print)
        state.load()
        state.maybe_save(self.feeder(92.0 + ResumeState.PROGRESS_RESET_SECONDS + 1), force=True)
        self.assertEqual(json.loads(self.path.read_text())["attempts"], 0)


class OverlayRateTest(unittest.TestCase):
    def settings(self, **values) -> SimpleNamespace:
        base = dict(video_fps=30.0, overlay_fps=None, video_size="1920x1080", background_size="1280x720",
                    video_bitrate="2000k", video_bufsize=None, video_preset="superfast", encoder_threads=2,
                    rc_lookahead=None, audio_bitrate="160k", keyframe_seconds=2.0, network_timeout=10.0)
        return SimpleNamespace(**{**base, **values})

    def inputs(self, settings) -> list:
        command = build_ffmpeg_command(3, 4, 5, 6, "rtmp://127.0.0.1/radio", "flv", settings)
        found = []
        for index, arg in enumerate(command):
            if arg == "-i" and command[index + 1].startswith("pipe:") and command[index + 1] != "pipe:0":
                block = command[:index]
                found.append((block[len(block) - 1 - block[::-1].index("-framerate") + 1],
                              block[len(block) - 1 - block[::-1].index("-thread_queue_size") + 1]))
        return found

    def test_overlays_at_their_own_rate_with_two_seconds_of_queue(self):
        background, *overlays = self.inputs(self.settings(overlay_fps=15.0))
        self.assertEqual(background[0], "30")
        self.assertEqual(overlays, [("15", "30")] * 3)

    def test_default_and_bounds(self):
        self.assertEqual(overlay_fps(self.settings()), 30.0)
        self.assertEqual(overlay_fps(self.settings(overlay_fps=60.0)), 30.0)  # never above the video
        self.assertEqual(overlay_queue_size(30.0), 60)
        self.assertEqual(overlay_queue_size(1.0), 4)


class FakeDecoder:
    """Stands in for the background decoder: writes `frames` numbered frames, then ends."""

    def __init__(self, frame_size: int, frames: int, first: int) -> None:
        code = (f"import sys\nfor n in range({first}, {first + frames}):\n"
                f"    sys.stdout.buffer.write(bytes([n % 200 + 20]) * {frame_size})\n")
        self.process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, bufsize=0)


@unittest.skipUnless(hasattr(os, "splice"), "os.splice (Linux)")
class BackgroundSpliceTest(unittest.TestCase):
    def test_frames_arrive_whole_and_in_order_around_a_fade(self):
        feed = BackgroundFeed([Path("one"), Path("two")], "64x36", 10, fade_seconds=0.3)  # 3-frame fades
        # The first video, the second, then the first again (warmed up ahead of the next switch).
        decoders = iter([FakeDecoder(feed.frame_size, 20, 0), FakeDecoder(feed.frame_size, 200, 100),
                         FakeDecoder(feed.frame_size, 20, 0)])
        feed._start = lambda _background: next(decoders).process
        feed.track_changed(Path("a"))
        feed.track_changed(Path("b"))  # a switch is pending from the first frame
        read_fd, write_fd = os.pipe()
        thread = threading.Thread(target=self.stream, args=(feed, write_fd), daemon=True)
        with mock.patch.object(os, "splice", wraps=os.splice) as splice:
            thread.start()
            with open(read_fd, "rb") as reader:
                frames = [reader.read(feed.frame_size) for _frame in range(15)]
            thread.join(timeout=5)

        self.assertTrue(all(len(frame) == feed.frame_size for frame in frames))
        for frame in frames:  # never torn: one value over the whole luma plane
            self.assertEqual(frame[: feed.luma_size], bytes([frame[0]]) * feed.luma_size)
        luma = [frame[0] for frame in frames]
        self.assertEqual(luma[:3], [19, 18, 16])  # first video (20, 21, 22) fading to black (16)
        self.assertEqual(luma[3:6], [51, 86, 122])  # second video (120, 121, 122) fading in
        self.assertEqual(luma[6:], list(range(123, 132)))  # then spliced untouched
        self.assertTrue(feed._splice)
        self.assertGreaterEqual(splice.call_count, 9)  # the untouched frames went through the kernel

    @staticmethod
    def stream(feed, fd) -> None:
        try:
            feed.stream(fd, threading.Event())
        except OSError:
            pass  # the reader closed its end


if __name__ == "__main__":
    unittest.main()
