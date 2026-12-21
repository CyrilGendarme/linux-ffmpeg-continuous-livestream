"""Destinations turned off from the show page (output_off): the running switcher follows the config file."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import manage, switcher
from .config import output_off


class FakeProcess:
    def __init__(self):
        self.stdout = None
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0


class FakeWatchdog:
    started = True

    def __init__(self, process):
        pass

    def seconds_since_progress(self):
        return 0.0


class OutputOffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.urls = ["rtmp://a.rtmp.youtube.com/live2/KEY1", "rtmp://live.twitch.tv/app/KEY2"]
        self.write([])

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, off):
        self.path.write_text(json.dumps({"output_url": self.urls, "output_off": off}))
        stamp = getattr(self, "stamp", 1_000_000_000)
        self.stamp = stamp + 1_000_000_000
        os.utime(self.path, ns=(self.stamp, self.stamp))  # a new mtime even within the same clock tick

    def test_watch_follows_the_file(self):
        watch = switcher.OffWatch(SimpleNamespace(config=str(self.path), output_off=None))
        self.assertEqual(watch.current(), set())
        self.write([self.urls[1]])
        self.assertEqual(watch.current(), {self.urls[1]})
        self.path.write_text("{ half written")
        os.utime(self.path, ns=(self.stamp + 5, self.stamp + 5))
        self.assertEqual(watch.current(), {self.urls[1]})  # unreadable: keeps the last list
        self.write([])
        self.assertEqual(watch.current(), set())

    def test_forwarder_stops_when_off_and_restarts_when_on(self):
        logs = []
        args = SimpleNamespace(stall_timeout=10, restart_delay=2, network_timeout=10)
        instance = SimpleNamespace(rtmp_url=lambda path: f"rtmp://127.0.0.1/{path}")
        started = []
        with mock.patch.object(switcher.subprocess, "Popen", side_effect=lambda *a, **k: started.append(FakeProcess()) or started[-1]), \
                mock.patch.object(switcher, "CopyWatchdog", FakeWatchdog):
            forwarder = switcher.Forwarder(2, self.urls[1], args, instance, log=logs.append)
            forwarder.check(0.0, True, True)
            self.assertEqual(len(started), 1)
            forwarder.check(1.0, True, False)
            self.assertTrue(started[0].terminated)
            self.assertIsNone(forwarder.process)
            forwarder.check(2.0, True, False)
            self.assertEqual(len(started), 1)  # stays off, no retry
            forwarder.check(3.0, True, True)
            self.assertEqual(len(started), 2)  # on again at once, no back-off
        self.assertTrue(any("turned off" in line for line in logs))
        self.assertTrue(any("turned on again" in line for line in logs))
        self.assertFalse(any("output-forward-restart" in line for line in logs))  # not counted as a failure

    def test_output_off_reads_dicts_and_settings(self):
        self.assertEqual(output_off({"output_off": "rtmp://a/b/1, rtmp://c/d/2"}), ["rtmp://a/b/1", "rtmp://c/d/2"])
        self.assertEqual(output_off(SimpleNamespace(output_off=None)), [])

    def test_manage_shows_and_cleans_output_off(self):
        data = {"output_url": list(self.urls), "output_off": [self.urls[0]]}
        with mock.patch.object(manage, "load", return_value=data), \
                mock.patch.object(manage, "save") as save, mock.patch.object(manage, "_restart_hint"), \
                mock.patch("builtins.print") as printed:
            manage.cmd_dest("main")
            self.assertTrue(any("(off)" in str(call) for call in printed.call_args_list))
            manage.cmd_remove("main", 1)
        saved = save.call_args[0][1]
        self.assertEqual(saved["output_url"], [self.urls[1]])
        self.assertNotIn("output_off", saved)


if __name__ == "__main__":
    unittest.main()
