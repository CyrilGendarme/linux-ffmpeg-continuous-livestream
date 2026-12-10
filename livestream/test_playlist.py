"""Playlist streams (mode "playlist"): config rules, reader commands, order and resume."""

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from livestream import manage
from livestream.config import parse_args, validate_config
from livestream.playlist import (
    Player,
    ResumeFile,
    build_encoder_command,
    build_reader_command,
    frame_count,
    videos_forever,
)

SETTINGS = SimpleNamespace(video_size="1280x720", video_fps=30.0, video_bitrate="1500k", video_bufsize=None,
                           rc_lookahead=None, video_preset="veryfast", encoder_threads=0, keyframe_seconds=2.0,
                           audio_bitrate="160k", network_timeout=10.0)


class ConfigTest(unittest.TestCase):
    def test_playlist_needs_videos_and_a_destination_not_music(self):
        _clean, errors = validate_config({"mode": "playlist"}, check_paths=False)
        self.assertIn("video_dir", errors)
        self.assertIn("output_url", errors)
        for radio_only in ("music_dir", "background_videos", "rtmp_url"):
            self.assertNotIn(radio_only, errors)
        _clean, errors = validate_config({"mode": "playlist", "video_dir": "/v", "output_url": "rtmp://h/a/k"},
                                         check_paths=False)
        self.assertEqual(errors, {})

    def test_radio_rules_unchanged(self):
        _clean, errors = validate_config({}, check_paths=False)
        for required in ("music_dir", "background_videos", "rtmp_url"):
            self.assertIn(required, errors)

    def test_parse_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text(json.dumps({"mode": "playlist", "video_dir": tmp, "output_url": "rtmp://h/a/k"}))
            args = parse_args(["--config", str(path)])
        self.assertEqual(args.mode, "playlist")


class CommandTest(unittest.TestCase):
    def test_reader_writes_exact_frames_and_samples(self):
        command = build_reader_command(Path("/v/film.mkv"), 12.5, 300, True, SETTINGS, 7, 8)
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("trim=end_frame=300", graph)
        self.assertIn("atrim=end_sample=480000", graph)  # 300 frames at 30 fps = 10 s at 48 kHz
        self.assertIn("scale=1280:720", graph)
        self.assertEqual(command[command.index("-ss") + 1], "12.500")
        self.assertIn("pipe:7", command)
        self.assertIn("pipe:8", command)

    def test_reader_adds_silence_without_audio(self):
        command = build_reader_command(Path("/v/silent.mp4"), 0, 30, False, SETTINGS, 7, 8)
        self.assertNotIn("-ss", command)
        self.assertIn("anullsrc=r=48000:cl=stereo", command)
        self.assertIn("[1:a]", command[command.index("-filter_complex") + 1])

    def test_encoder_does_not_analyse_raw_inputs(self):
        command = build_encoder_command(5, 6, "rtmp://h/a/k", SETTINGS)
        self.assertEqual(command.count("-analyzeduration"), 2)  # analysing would deadlock with the reader
        self.assertIn("realtime", command)
        self.assertEqual(command[-1], "rtmp://h/a/k")

    def test_frame_count(self):
        self.assertEqual(frame_count(10.0, 30), 300)
        self.assertEqual(frame_count(0.001, 30), 1)


class OrderTest(unittest.TestCase):
    def test_shuffle_plays_each_file_once_per_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a.mp4", "b.mkv", "c.webm", "notes.txt"):
                (Path(tmp) / name).write_text("x")
            (Path(tmp) / "sub").mkdir()
            (Path(tmp) / "sub" / "d.mov").write_text("x")
            with mock.patch("livestream.playlist.announce"):
                videos = videos_forever(Path(tmp))
                first_pass = [next(videos).name for _ in range(4)]
        self.assertEqual(sorted(first_pass), ["a.mp4", "b.mkv", "c.webm", "d.mov"])

    def test_never_the_same_file_twice_in_a_row(self):
        a, b = Path("a.mp4"), Path("b.mp4")
        player = Player(SETTINGS, iter([a, a, b]), lambda path: True, None, "rtmp://h/a/k")
        self.assertEqual([player._draw(), player._draw()], [a, b])
        single = Player(SETTINGS, iter([a, a, a]), lambda path: True, None, "rtmp://h/a/k")
        self.assertEqual([single._draw(), single._draw()], [a, a])  # only one file: it repeats


class ResumeTest(unittest.TestCase):
    def test_resume_rewinds_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "film.mp4"
            video.write_text("x")
            resume = ResumeFile(Path(tmp) / "resume.json")
            resume.save(video, 42.0, force=True)
            self.assertEqual(resume.load(), (video, 39.0))
            state = json.loads(resume.path.read_text())
            state["saved"] = time.time() - 3600
            resume.path.write_text(json.dumps(state))
            self.assertIsNone(resume.load())  # an hour off: a new pass instead
            video.unlink()
            resume.save(video, 42.0, force=True)
            self.assertIsNone(resume.load())  # the file is gone


class ManageTest(unittest.TestCase):
    def test_new_playlist_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "videos").mkdir()
            (root / "config.json").write_text(json.dumps({
                "music_dir": "/music", "background_video": "bg.mp4", "rtmp_url": "rtmp://127.0.0.1:1935/radio",
                "output_url": "rtmp://h/a/SECRET", "menu_text": "hi", "video_bitrate": "3000k"}))
            with mock.patch.object(manage, "REPO_ROOT", root), redirect_stdout(io.StringIO()):
                self.assertEqual(manage.main(["new", "films", "--playlist", str(root / "videos")]), 0)
                self.assertEqual(manage.main(["add", "films", "rtmp://h/a/KEY"]), 0)
                data = json.loads((root / "config.films.json").read_text())
                self.assertEqual(manage.check("films", data), [])
        self.assertEqual(data["mode"], "playlist")
        self.assertEqual(data["video_dir"], str((root / "videos").resolve()))
        self.assertEqual(data["video_bitrate"], "3000k")  # encoding settings are kept
        for radio_only in ("music_dir", "background_video", "rtmp_url", "menu_text"):
            self.assertNotIn(radio_only, data)
        self.assertEqual(data["output_url"], ["rtmp://h/a/KEY"])


if __name__ == "__main__":
    unittest.main()
