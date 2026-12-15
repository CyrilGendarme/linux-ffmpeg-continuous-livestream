"""media_source in config.json: tracks (a playlist's videos) from the local folder or from the bucket.

    python -m unittest livestream.test_media_source
"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from livestream import manage
from livestream.config import uses_bucket, validate_config

BUCKET = {"r2_bucket": "radio", "r2_account_id": "acc", "r2_access_key_id": "id", "r2_secret_access_key": "secret"}
RADIO = {"background_video": "bg.mp4", "rtmp_url": "rtmp://127.0.0.1:1935/radio",
         "output_url": "rtmp://live.restream.io/live/key"}


def errors_of(config):
    return validate_config(config, check_paths=False)[1]


class UsesBucketTest(unittest.TestCase):
    def test_explicit_choice_wins_over_the_bucket_settings(self):
        self.assertFalse(uses_bucket({"media_source": "local", **BUCKET}))
        self.assertTrue(uses_bucket({"media_source": "r2"}))
        self.assertTrue(uses_bucket(SimpleNamespace(media_source="r2", r2_bucket=None)))

    def test_unset_follows_r2_bucket_as_before(self):
        self.assertTrue(uses_bucket(BUCKET))
        self.assertFalse(uses_bucket({"music_dir": "/music"}))
        self.assertFalse(uses_bucket(SimpleNamespace(media_source=None, r2_bucket="")))


class ValidationTest(unittest.TestCase):
    def test_local_needs_the_folder_even_with_bucket_settings(self):
        errors = errors_of({"media_source": "local", **BUCKET, **RADIO})
        self.assertIn("music_dir", errors)
        self.assertEqual(errors_of({"media_source": "local", "music_dir": "/music", **BUCKET, **RADIO}), {})

    def test_r2_needs_the_bucket_settings_not_the_folder(self):
        errors = errors_of({"media_source": "r2", "music_dir": "/music", **RADIO})
        for name in ("r2_bucket", "r2_access_key_id", "r2_secret_access_key", "r2_account_id"):
            self.assertIn(name, errors)
        self.assertEqual(errors_of({"media_source": "r2", **BUCKET, **RADIO}), {})

    def test_playlist_uses_video_dir(self):
        playlist = {"mode": "playlist", "media_source": "local", "output_url": "rtmp://a/b/c"}
        self.assertIn("video_dir", errors_of(playlist))
        self.assertEqual(errors_of({**playlist, "media_source": "r2", **BUCKET}), {})

    def test_unknown_value_is_refused(self):
        self.assertIn("media_source", errors_of({"media_source": "s3", "music_dir": "/music", **RADIO}))


class ManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.json").write_text(json.dumps({"music_dir": "/music", **BUCKET, **RADIO}))
        (self.root / "videos").mkdir()
        self.patches = [mock.patch.object(manage, "REPO_ROOT", self.root),
                        mock.patch.object(manage, "launcher", return_value=0),
                        mock.patch.object(manage, "is_running", return_value=False)]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def run_cli(self, *args) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(manage.main(list(args)), 0, out.getvalue())
        return out.getvalue()

    def test_new_playlist_sets_the_source(self):
        self.run_cli("new", "films", "--playlist", str(self.root / "videos"))
        self.run_cli("new", "clips", "--playlist", "bucket:videos/")
        films = json.loads(manage.config_path("films").read_text())
        clips = json.loads(manage.config_path("clips").read_text())
        self.assertEqual((films["media_source"], films["video_dir"]), ("local", str((self.root / "videos").resolve())))
        self.assertEqual(films["r2_bucket"], "radio")  # kept: switching is a one-word change
        self.assertEqual((clips["media_source"], clips["r2_prefix"]), ("r2", "videos/"))
        listing = self.run_cli("list")
        self.assertRegex(listing, r"films\s+playlist\s+local")
        self.assertRegex(listing, r"clips\s+playlist\s+r2")
        self.assertRegex(listing, r"main\s+radio\s+r2")  # no media_source: the bucket, as before


if __name__ == "__main__":
    unittest.main()
