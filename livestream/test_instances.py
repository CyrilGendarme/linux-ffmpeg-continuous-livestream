"""Several destinations per stream, and several independent streams per machine."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from livestream.config import output_targets, parse_args, validate_config
from livestream.constants import DEFAULT_CACHE_DIR
from livestream.ffmpeg import build_forward_command, output_format_for
from livestream.instance import MEDIAMTX_TEMPLATE, Instance, render_mediamtx_config
from livestream.switcher import describe_target

BASE = {"music_dir": ".", "rtmp_url": "rtmp://127.0.0.1:1935/radio", "background_video": __file__}


class OutputTargetsTest(unittest.TestCase):
    def test_single_list_and_comma_separated(self):
        self.assertEqual(output_targets(SimpleNamespace(output_url="rtmp://a/live/k")), ["rtmp://a/live/k"])
        self.assertEqual(output_targets(SimpleNamespace(output_url="rtmp://a/x/1, rtmp://b/y/2 ,")),
                         ["rtmp://a/x/1", "rtmp://b/y/2"])
        self.assertEqual(output_targets(SimpleNamespace(output_url=None)), [])

    def test_duplicates_are_dropped(self):
        self.assertEqual(output_targets(SimpleNamespace(output_url="rtmp://a/x/1, rtmp://a/x/1")), ["rtmp://a/x/1"])

    def test_json_list_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({**BASE, "output_url": ["rtmp://a/x/1", "srt://b:9000"]}), encoding="utf-8")
            args = parse_args(["--config", str(path)])
        self.assertEqual(output_targets(args), ["rtmp://a/x/1", "srt://b:9000"])

    def test_validation_checks_each_url(self):
        _clean, errors = validate_config({**BASE, "output_url": ["rtmp://a/x/1", "http://nope"]}, check_paths=False)
        self.assertIn("output_url", errors)
        clean, errors = validate_config({**BASE, "output_url": ["rtmp://a/x/1", "rtmps://b/y/2"]}, check_paths=False)
        self.assertNotIn("output_url", errors)
        self.assertEqual(output_targets(SimpleNamespace(**clean)), ["rtmp://a/x/1", "rtmps://b/y/2"])

    def test_logs_never_show_the_stream_key(self):
        self.assertEqual(describe_target("rtmp://live.restream.io/live/re_123_secret"), "rtmp://live.restream.io/live/…")
        self.assertEqual(describe_target("rtmp://user:pw@host/app/key"), "rtmp://host/app/…")
        self.assertEqual(describe_target("srt://host:9000"), "srt://host:9000")

    def test_forward_command_copies(self):
        command = build_forward_command("rtmp://127.0.0.1:1935/out", "rtmp://host/app/key", 10)
        self.assertIn("copy", command)
        self.assertNotIn("libx264", command)
        self.assertEqual(command[-3:], ["-f", "flv", "rtmp://host/app/key"])
        self.assertEqual(output_format_for("udp://127.0.0.1:1234"), "mpegts")
        self.assertEqual(output_format_for("rtmps://host/app/key"), "flv")


class InstanceTest(unittest.TestCase):
    def test_main_stream_is_unchanged(self):
        main = Instance.of(SimpleNamespace(instance=None, mediamtx_port_offset=0))
        self.assertEqual(main.rtmp_url("radio"), "rtmp://127.0.0.1:1935/radio")
        self.assertEqual(main.rtsp_url("live"), "rtsp://127.0.0.1:8554/live")
        self.assertEqual(main.api_url, "http://127.0.0.1:9997/v3/paths/get/")
        self.assertEqual(main.mediamtx_config, MEDIAMTX_TEMPLATE)
        self.assertEqual(main.write_mediamtx_config(), MEDIAMTX_TEMPLATE)

    def test_named_instance_shifts_ports(self):
        second = Instance.of(SimpleNamespace(instance="second", mediamtx_port_offset=10))
        self.assertEqual(second.rtmp_url("radio"), "rtmp://127.0.0.1:1945/radio")
        self.assertEqual(second.rtsp_url("live"), "rtsp://127.0.0.1:8564/live")
        self.assertEqual(second.api_url, "http://127.0.0.1:10007/v3/paths/get/")
        self.assertEqual(second.offline_clip.parent.name, "second")

    def test_generated_mediamtx_config(self):
        import yaml

        template = MEDIAMTX_TEMPLATE.read_text(encoding="utf-8")
        original = yaml.safe_load(template)
        generated = yaml.safe_load(render_mediamtx_config(template, 20))
        self.assertEqual(generated["rtmpAddress"], ":1955")
        self.assertEqual(generated["rtspAddress"], ":8574")
        self.assertEqual(generated["apiAddress"], "127.0.0.1:10017")
        self.assertEqual(generated["rtspTransports"], ["tcp"])
        for server in ("hls", "webrtc", "srt", "moq"):
            self.assertIs(generated[server], False)
        # Users, permissions and paths (offline clip, out) are kept as they are.
        self.assertEqual(generated["authInternalUsers"], original["authInternalUsers"])
        self.assertEqual(generated["paths"], original["paths"])
        self.assertIn("out", generated["paths"])

    def test_named_instance_gets_its_own_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.second.json"
            path.write_text(json.dumps({**BASE, "instance": "second", "mediamtx_port_offset": 10}), encoding="utf-8")
            args = parse_args(["--config", str(path)])
            self.assertEqual(Path(args.cache_dir), DEFAULT_CACHE_DIR / "instances" / "second")
            # Even with the main stream's cache folder (a config copied from config.json).
            path.write_text(json.dumps({**BASE, "instance": "second", "cache_dir": tmp}), encoding="utf-8")
            self.assertEqual(Path(parse_args(["--config", str(path)]).cache_dir), Path(tmp) / "instances" / "second")
        main = parse_args([f"--music-dir=.", "--rtmp-url=rtmp://x/y", f"--background-video={__file__}"])
        self.assertEqual(Path(main.cache_dir), DEFAULT_CACHE_DIR)

    def test_instance_validation(self):
        _clean, errors = validate_config({**BASE, "instance": "Bad Name"}, check_paths=False)
        self.assertIn("instance", errors)
        _clean, errors = validate_config({**BASE, "mediamtx_port_offset": 10}, check_paths=False)
        self.assertIn("mediamtx_port_offset", errors)
        _clean, errors = validate_config({**BASE, "instance": "second", "mediamtx_port_offset": 10}, check_paths=False)
        self.assertFalse({"instance", "mediamtx_port_offset"} & set(errors))


if __name__ == "__main__":
    unittest.main()
