"""Incident reports: track cuts, freezes, slow stretches, live path jumps and gaps, audio lost on a restart.

    python -m unittest livestream.test_incidents
"""

import io
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from livestream import flv
from livestream.audio_feed import AudioFeeder
from livestream.health import DriftMonitor, clock, snapshot, warning
from livestream.runner import ProgressWatchdog, describe_audio_loss, drift_resync_reason, publishes_locally


def make_track(path: Path, seconds: float) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=d={seconds}",
                    "-ar", "48000", "-ac", "2", str(path)], check=True)


class TrackCutTest(unittest.TestCase):
    def test_truncated_track_is_reported_and_a_complete_one_is_not(self):
        with tempfile.TemporaryDirectory() as folder:
            # MP3: its header keeps the full length (ffprobe estimates a WAV's from the file size).
            cut, whole = Path(folder) / "cut.mp3", Path(folder) / "whole.mp3"
            make_track(cut, 10)
            make_track(whole, 4)
            with cut.open("r+b") as handle:  # its header still says 10 s
                handle.truncate(cut.stat().st_size // 2)
            log = []
            feeder = AudioFeeder(iter([cut, whole]), 0.5, log.append)
            sink = io.BytesIO()
            self.assertTrue(feeder.feed(sink, lambda _track: None, threading.Event()))

        cuts = [line for line in log if "track-cut" in line]
        self.assertEqual(len(cuts), 1, log)
        self.assertRegex(cuts[0], r"cut.mp3 ended early: decoded 0:0[45] of 0:10: the file is truncated")
        self.assertEqual(feeder.frames_written * 8, len(sink.getvalue()))
        self.assertEqual(feeder.previous_track.name, "cut.mp3")


class WatchdogTest(unittest.TestCase):
    def watchdog(self) -> ProgressWatchdog:
        return ProgressWatchdog(SimpleNamespace(stdout=[]), fps=30)

    def test_freeze_is_reported_with_its_length(self):
        watchdog, now = self.watchdog(), time.monotonic()
        watchdog.last_frame, watchdog.last_change = 100, now - 3
        self.assertEqual([kind for kind, _ in watchdog.incidents()], ["freeze"])
        self.assertEqual(watchdog.incidents(), [])  # once per freeze
        watchdog.last_change = now + 1.5  # frames again, 4.5 s after the last one
        (kind, message), = watchdog.incidents()
        self.assertEqual(kind, "freeze-end")
        self.assertIn("4.5s freeze", message)

    def test_slow_stretch_is_reported_then_its_end(self):
        watchdog, now = self.watchdog(), time.monotonic()
        watchdog.last_frame, watchdog.last_change = 1, now
        watchdog._first_frame_at = now - 10
        watchdog._history.extend((now - 10 + second, second * 20) for second in range(11))
        self.assertEqual(watchdog.incidents(), [])  # still warming up
        watchdog._history.clear()
        watchdog._first_frame_at = now - 60
        watchdog._history.extend((now - 10 + second, second * 20) for second in range(11))  # 20 of 30 fps
        (kind, message), = watchdog.incidents()
        self.assertEqual(kind, "slow")
        self.assertIn("20.0 fps", message)
        watchdog._history.clear()
        watchdog._history.extend((now - 10 + second, second * 30) for second in range(11))
        (kind, message), = watchdog.incidents()
        self.assertEqual(kind, "slow-end")
        self.assertIn("lowest 20.0 of 30 fps", message)


def flv_tag(kind: int, timestamp: int, data: bytes = b"\x17\x01xxxx") -> bytes:
    header = bytes([kind]) + len(data).to_bytes(3, "big") + (timestamp & 0xFFFFFF).to_bytes(3, "big")
    header += bytes([timestamp >> 24]) + b"\0\0\0"
    return header + data + (len(header) + len(data)).to_bytes(4, "big")


MUSIC = b"\xaf\x01" + bytes(400)  # AAC frames: music is hundreds of bytes,
SILENT = b"\xaf\x01" + bytes(6)  # silence 6


class SlowSource(io.BytesIO):
    """Pauses once, before the byte at `pause_at`."""

    def __init__(self, data: bytes, pause_at: int, seconds: float) -> None:
        super().__init__(data)
        self.pause_at, self.seconds = pause_at, seconds

    def read(self, size=-1):
        if self.tell() == self.pause_at:
            time.sleep(self.seconds)
        return super().read(size)


class RetimeTest(unittest.TestCase):
    def test_gap_and_skipped_content_are_reported(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        before = b"".join(flv_tag(flv.VIDEO, ms) for ms in (0, 33, 66))
        after = b"".join(flv_tag(flv.VIDEO, ms) for ms in (5066, 5100))
        source = SlowSource(head + before + after, len(head + before), 0.2)
        log = []
        with mock.patch.object(flv, "INPUT_GAP_SECONDS", 0.1), self.assertRaises(EOFError):
            flv.retime(source, io.BytesIO(), lambda kind, message: log.append((kind, message)))
        self.assertEqual([kind for kind, _ in log], ["input-gap", "input-jump"])
        self.assertIn("jumped +5000 ms (source content missing, dropped upstream)", log[1][1])

    @staticmethod
    def timestamps(data: bytes) -> list:
        data, found = data[flv.FLV_HEADER_SIZE:], []
        while data:
            found.append((data[0], int.from_bytes(data[4:7], "big") | data[7] << 24))
            data = data[11 + int.from_bytes(data[1:4], "big") + 4:]
        return found

    def test_output_behind_real_time_catches_up_at_a_keyframe(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        inter = b"\x27\x01xxxx"
        before = flv_tag(flv.VIDEO, 0) + flv_tag(flv.AUDIO, 10, MUSIC) + flv_tag(flv.VIDEO, 40, inter)
        # The source went on continuously (as MediaMTX keeps /live), but 1.5 s of real time went by.
        after = flv_tag(flv.VIDEO, 80, inter) + flv_tag(flv.VIDEO, 120) + flv_tag(flv.AUDIO, 130, MUSIC)
        source = SlowSource(head + before + after, len(head + before), 1.5)
        sink, log = io.BytesIO(), []
        with self.assertRaises(EOFError):
            flv.retime(source, sink, lambda kind, message: log.append((kind, message)), catch_up_seconds=1.0)
        self.assertEqual([kind for kind, _ in log], ["resync"])
        out = self.timestamps(sink.getvalue())
        self.assertEqual([ms for _, ms in out[:4]], [0, 10, 40, 80])  # not before a keyframe
        jump = out[4][1] - 120
        self.assertGreater(jump, 1300)
        self.assertEqual(out[5][1], 130 + jump)  # audio moved with the video

    def test_catches_up_during_a_silence_long_before_the_fallback(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        inter = b"\x27\x01xxxx"
        before = flv_tag(flv.VIDEO, 0) + flv_tag(flv.AUDIO, 0, MUSIC)
        # 1.8 s of real time pass; then the source reaches the silence between two tracks (21 ms AAC frames).
        silence = b"".join(flv_tag(flv.AUDIO, 20 + 21 * n, SILENT) + flv_tag(flv.VIDEO, 20 + 21 * n, inter)
                           for n in range(40))
        after = flv_tag(flv.AUDIO, 900, MUSIC) + flv_tag(flv.AUDIO, 921, SILENT) + flv_tag(flv.AUDIO, 942, SILENT)
        source = SlowSource(head + before + silence + after, len(head + before), 1.8)
        sink, log = io.BytesIO(), []
        with self.assertRaises(EOFError):
            flv.retime(source, sink, lambda kind, message: log.append((kind, message)), catch_up_seconds=10.0)
        self.assertEqual([kind for kind, _ in log], ["catch-up"])  # once per silence, and not for a short one
        out = self.timestamps(sink.getvalue())
        audio = [ms for kind, ms in out if kind == flv.AUDIO]
        steps = [b - a for a, b in zip(audio, audio[1:])]
        jump = max(steps)
        self.assertGreater(jump, 1000)
        self.assertEqual(steps.index(jump), 24)  # after 0.5 s of silence (frames 1..24), not before
        video = [ms for kind, ms in out if kind == flv.VIDEO]
        self.assertGreater(max(b - a for a, b in zip(video, video[1:])), 1000)  # the picture moves with it

    def test_lag_is_reported_at_each_keyframe(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        data = flv_tag(flv.VIDEO, 0) + flv_tag(flv.VIDEO, 40, b"\x27\x01xxxx") + flv_tag(flv.VIDEO, 80)
        lags = []
        with self.assertRaises(EOFError):
            flv.retime(SlowSource(head + data, len(head) + len(data) * 2 // 3, 0.5), io.BytesIO(),
                       lambda *_: None, report_lag=lags.append)
        self.assertEqual(len(lags), 2)
        self.assertAlmostEqual(lags[0], 0.0, delta=0.1)
        self.assertAlmostEqual(lags[1], 0.42, delta=0.1)  # 0.5 s of real time for 80 ms of stream

    def test_no_catch_up_for_a_small_lag(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        data = flv_tag(flv.AUDIO, 0, MUSIC) + b"".join(flv_tag(flv.AUDIO, 21 * n, SILENT) for n in range(1, 40))
        log = []
        with self.assertRaises(EOFError):
            flv.retime(SlowSource(head + data, len(head) + len(flv_tag(flv.AUDIO, 0, MUSIC)), 0.2), io.BytesIO(),
                       lambda kind, message: log.append((kind, message)), catch_up_seconds=10.0)
        self.assertEqual(log, [])

    def test_no_catch_up_when_disabled(self):
        head = b"FLV\x01\x05\0\0\0\x09" + b"\0\0\0\0"
        data = flv_tag(flv.VIDEO, 0) + flv_tag(flv.VIDEO, 40)
        sink, log = io.BytesIO(), []
        with self.assertRaises(EOFError):
            flv.retime(SlowSource(head + data, len(head) + len(data) // 2, 1.2), sink,
                       lambda kind, message: log.append((kind, message)))
        self.assertEqual([ms for _, ms in self.timestamps(sink.getvalue())], [0, 40])
        self.assertEqual(log, [])


class AudioLossTest(unittest.TestCase):
    def feeder(self, position: float) -> SimpleNamespace:
        return SimpleNamespace(current_track=Path("b.mp3"), track_frames_written=int(position * 48000))

    def test_queued_audio_is_replayed(self):
        self.assertEqual(describe_audio_loss(self.feeder(60), 5.0, 5.2),
                         "5.0s of audio still in the encoder is played again: nothing skipped, b.mp3 resumes at 1:00.")

    def test_more_queued_than_can_be_replayed(self):
        self.assertEqual(describe_audio_loss(self.feeder(60), 20.0, 15.0),
                         "~5.0s of audio lost (15.0s of the 20.0s in the encoder could be replayed): b.mp3 resumes at 1:00.")

    def test_nothing_queued(self):
        self.assertEqual(describe_audio_loss(self.feeder(30), 0.1, 0.0), "No audio was waiting in the encoder.")


class ReplayTest(unittest.TestCase):
    """rewind() sends the last audio again, in order, before new audio."""

    def chunks(self, count: int):
        return [bytes([index]) * 8 * 4800 for index in range(count)]  # 0.1 s each, tagged by their byte value

    def feeder(self, chunks) -> AudioFeeder:
        feeder = AudioFeeder(iter([]), 0.0, lambda _message: None)
        feeder._chunks = iter([Path("a.mp3"), *chunks])
        return feeder

    def test_rewound_audio_comes_first_then_the_rest(self):
        chunks = self.chunks(10)
        feeder = self.feeder(chunks)

        class Breaks(io.BytesIO):
            def write(self, data):
                if self.tell() >= 6 * len(data):
                    raise BrokenPipeError
                return super().write(data)

        with self.assertRaises(BrokenPipeError):
            feeder.feed(Breaks(), lambda _track: None, threading.Event())
        self.assertAlmostEqual(feeder.track_frames_written / 48000, 0.6)
        self.assertAlmostEqual(feeder.rewind(0.25), 0.3)  # whole chunks
        self.assertAlmostEqual(feeder.track_frames_written / 48000, 0.3)

        sink = io.BytesIO()
        self.assertTrue(feeder.feed(sink, lambda _track: None, threading.Event()))
        played = [sink.getvalue()[offset] for offset in range(0, len(sink.getvalue()), 8 * 4800)]
        self.assertEqual(played, [3, 4, 5, 6, 7, 8, 9])  # 6 was pending when the sink broke
        self.assertAlmostEqual(feeder.track_frames_written / 48000, 1.0)

    def test_only_the_last_replay_seconds_are_kept(self):
        feeder = self.feeder(self.chunks(200))  # 20 s
        feeder.feed(io.BytesIO(), lambda _track: None, threading.Event())
        self.assertAlmostEqual(feeder.rewind(60), 15.0)


class HealthTest(unittest.TestCase):
    def test_warning_line(self):
        line = warning("radio-freeze", "no frame")
        self.assertRegex(line, r"^WARNING \d{4}-\d\d-\d\d \d\d:\d\d:\d\d radio-freeze: no frame \| ")
        self.assertIn("mem ", snapshot())
        self.assertEqual(clock(125.9), "2:05")


class DriftTest(unittest.TestCase):
    """Media time against real time: what places a joining viewer on a stale point."""

    def run_at(self, rate: float, seconds: int, monitor=None):
        """Feed one sample per second of a stream running at `rate` x real time; returns the reports."""
        monitor = monitor or DriftMonitor()
        reports = []
        for second in range(seconds + 1):
            reports += monitor.update(second * rate, now=1000.0 + second)
        return monitor, reports

    def test_real_time_is_quiet(self):
        _monitor, reports = self.run_at(1.0, 3600)
        self.assertEqual(reports, [])

    def test_too_slow_for_a_slow_incident_still_adds_up(self):
        monitor, reports = self.run_at(0.99, 3600)  # 99%: 36 s behind after an hour
        self.assertAlmostEqual(monitor.drift, -35.9, places=1)
        self.assertEqual([kind for kind, _ in reports], ["drift"] * 4)  # at 3, 13, 23 and 33 s
        self.assertIn("3.0s behind real time after 5:10", reports[0][1])

    def test_start_up_burst_is_not_drift_and_recovery_is_reported(self):
        monitor = DriftMonitor()
        self.assertEqual(monitor.update(2.0, now=0.0), [])  # the last keyframe interval, sent at once
        self.assertEqual(monitor.update(2.5, now=0.5), [])
        for second in range(1, 15):
            self.assertEqual(monitor.update(2.0 + second, now=float(second)), [])
        (kind, message), = monitor.update(30.0, now=20.0)  # 14 s of media too many in 6 s
        self.assertEqual(kind, "drift")
        self.assertIn("ahead of real time", message)
        (kind, _message), = monitor.update(22.5, now=21.0)  # the source clock went back
        self.assertEqual(kind, "drift-end")


class DriftResyncTest(unittest.TestCase):
    def watchdog(self, drift: float) -> ProgressWatchdog:
        watchdog = ProgressWatchdog(SimpleNamespace(stdout=[]), fps=30)
        watchdog.drift.drift = drift
        return watchdog

    def test_restarts_once_too_far_behind(self):
        reason = drift_resync_reason(self.watchdog(-12.4), 10.0)
        self.assertIn("12s behind real time", reason)
        self.assertIn("restarting the encoder to resync", reason)

    def test_within_the_limit_ahead_or_disabled(self):
        self.assertIsNone(drift_resync_reason(self.watchdog(-9.0), 10.0))
        self.assertIsNone(drift_resync_reason(self.watchdog(30.0), 10.0))  # ahead: a restart would not help
        self.assertIsNone(drift_resync_reason(self.watchdog(-60.0), 0.0))
        self.assertIsNone(drift_resync_reason(self.watchdog(-60.0), None))

    def test_only_a_direct_publish_restarts(self):
        self.assertTrue(publishes_locally("rtmp://127.0.0.1:1935/radio"))
        self.assertTrue(publishes_locally("rtmp://localhost:1945/radio"))
        self.assertFalse(publishes_locally("rtmp://a.rtmp.youtube.com/live2/key"))


if __name__ == "__main__":
    unittest.main()
