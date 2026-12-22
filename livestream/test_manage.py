"""The terminal stream manager, on a temporary folder (never the real configs)."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from livestream import manage

MAIN_CONFIG = {
    "music_dir": "/music",
    "background_video": "bg.mp4",
    "rtmp_url": "rtmp://127.0.0.1:1935/radio",
    "output_url": "rtmp://live.restream.io/live/re_main_SECRET",
    "menu_text": "hello",
}


class ManageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.json").write_text(json.dumps(MAIN_CONFIG))
        (self.root / "config.example.json").write_text(json.dumps(MAIN_CONFIG))
        self.patches = [
            mock.patch.object(manage, "REPO_ROOT", self.root),
            mock.patch.object(manage, "launcher", return_value=0),
            mock.patch.object(manage, "is_running", return_value=False),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def run_cli(self, *args) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            code = manage.main(list(args))
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def config(self, name):
        return json.loads(manage.config_path(name).read_text())

    def test_new_stream_copies_settings_without_keys(self):
        self.run_cli("new", "second")
        second = self.config("second")
        self.assertEqual(second["instance"], "second")
        self.assertEqual(second["mediamtx_port_offset"], 10)
        self.assertEqual(second["output_url"], [])
        self.assertEqual(second["menu_text"], "hello")
        self.assertEqual(os.stat(manage.config_path("second")).st_mode & 0o777, 0o600)
        self.run_cli("new", "third")
        self.assertEqual(self.config("third")["mediamtx_port_offset"], 20)
        self.assertEqual(manage.stream_names(), ["main", "second", "third"])  # example is not a stream

    def test_add_and_remove_destinations(self):
        self.run_cli("new", "second")
        self.run_cli("add", "second", "youtube", "--key", "abcd-1234-efgh")
        self.run_cli("add", "second", "rtmp://example.com/app/OTHERKEY")
        self.assertEqual(self.config("second")["output_url"],
                         ["rtmp://a.rtmp.youtube.com/live2/abcd-1234-efgh", "rtmp://example.com/app/OTHERKEY"])
        listing = self.run_cli("dest", "second")
        self.assertNotIn("abcd-1234-efgh", listing)
        self.assertNotIn("OTHERKEY", listing)
        self.assertIn("YouTube", listing)
        self.run_cli("remove", "second", "1")
        self.assertEqual(self.config("second")["output_url"], ["rtmp://example.com/app/OTHERKEY"])
        # The previous version is kept.
        self.assertTrue(manage.config_path("second").with_name("config.second.json.bak").exists())

    def test_main_stream_string_destination_becomes_a_list(self):
        self.run_cli("add", "main", "twitch", "--key", "live_123")
        self.assertEqual(self.config("main")["output_url"],
                         ["rtmp://live.restream.io/live/re_main_SECRET", "rtmp://live.twitch.tv/app/live_123"])
        self.assertNotIn("re_main_SECRET", self.run_cli("list"))

    def test_mixcloud(self):
        self.assertEqual(manage.build_url("mixcloud", "mc-key-123"), "rtmp://rtmp.mixcloud.com/broadcast/mc-key-123")
        self.assertEqual(manage.platform_of("rtmp://rtmp.mixcloud.com/broadcast/k"), "Mixcloud")

    def test_kick_and_rumble_take_the_dashboard_server(self):
        kick = "rtmps://fa723fc1b171.global-contribute.live-video.net:443/app/sk_us-west-2_ABCDEFGH"
        for server in ("rtmps://fa723fc1b171.global-contribute.live-video.net",
                       "fa723fc1b171.global-contribute.live-video.net/app/",
                       "rtmps://fa723fc1b171.global-contribute.live-video.net:443/app"):
            self.assertEqual(manage.build_url("kick", "sk_us-west-2_ABCDEFGH", server), kick, server)
        self.assertEqual(manage.build_url("rumble", "r-1234", ""), "rtmp://rtmp.rumble.com/live/r-1234")
        self.assertEqual(manage.build_url("Rumble", "r-1234", "rtmp://rtmp2.rumble.com/live/"),
                         "rtmp://rtmp2.rumble.com/live/r-1234")
        with mock.patch("builtins.input", return_value=""):  # Enter keeps Rumble's usual server
            self.assertEqual(manage.build_url("rumble", "r-1234"), "rtmp://rtmp.rumble.com/live/r-1234")
        self.run_cli("add", "main", "kick", "--key", "sk_us-west-2_ABCDEFGH",
                     "--server", "rtmps://fa723fc1b171.global-contribute.live-video.net")
        self.assertEqual(self.config("main")["output_url"][-1], kick)
        listing = self.run_cli("dest", "main")
        self.assertIn("Kick", listing)
        self.assertNotIn("ABCDEFGH", listing)
        self.assertEqual(manage.platform_of("rtmp://rtmp.rumble.com/live/k"), "Rumble")
        self.assertEqual(manage.platform_of("rtmps://ingest.global-contribute.live-video.net/app/k"), "Custom")
        for platform, server in (("kick", ""), ("kick", "http://x.live-video.net/app"), ("kick", "rtmps://h/live"),
                                 ("rumble", "rtmp://rtmp.rumble.com")):
            with self.assertRaises(manage.UserError, msg=(platform, server)):
                manage.build_url(platform, "key", server)
        with self.assertRaises(manage.UserError):
            manage.build_url("youtube", "key", "rtmp://elsewhere/live")

    def test_bad_input_is_refused(self):
        for args in (("add", "main", "http://nope"), ("add", "main", "youtube", "--key", "a b"),
                     ("new", "Bad Name"), ("remove", "main", "5"), ("dest", "missing"), ("new", "main")):
            with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(manage.main(list(args)), 1, args)

    def test_delete(self):
        self.run_cli("new", "second")
        self.run_cli("delete", "second", "--yes")
        self.assertFalse(manage.config_path("second").exists())
        manage.launcher.assert_called_with("second", "stop")

    def test_mask(self):
        self.assertEqual(manage.mask("rtmp://a.rtmp.youtube.com/live2/abcd-1234-efgh"),
                         "rtmp://a.rtmp.youtube.com/live2/abcd********")
        self.assertEqual(manage.mask("rtmp://example.com/app/KEY2"), "rtmp://example.com/app/********")
        self.assertEqual(manage.mask("srt://host:9000"), "srt://host:9000")


if __name__ == "__main__":
    unittest.main()
