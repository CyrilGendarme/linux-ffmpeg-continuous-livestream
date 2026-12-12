"""One video encode: the switcher's output copies, every source is encoded like the radio.

    python -m unittest livestream.test_single_encode
"""

import io
import unittest
from pathlib import Path
from types import SimpleNamespace

from livestream.ffmpeg import (
    _encoder_args, build_ffmpeg_command, build_offline_clip_command, build_output_command, build_relay_reader_command,
)
from livestream.flv import AUDIO, FLV_HEADER_SIZE, SCRIPT, VIDEO, retime

SETTINGS = SimpleNamespace(
    video_size="1920x1080", video_fps=30.0, video_bitrate="2000k", video_bufsize=None, video_preset="superfast",
    encoder_threads=2, rc_lookahead=10, keyframe_seconds=2.0, audio_bitrate="320k", network_timeout=10.0,
    background_size="1280x720", overlay_fps=15.0,
)


def video_options(command):
    """The H.264 options of a command (codec, rate control, x264 parameters, frame rate, keyframes)."""
    keys = {"-c:v", "-preset", "-b:v", "-maxrate", "-bufsize", "-x264-params", "-pix_fmt", "-r", "-force_key_frames",
            "-c:a", "-b:a", "-ar", "-ac"}
    return {key: command[index + 1] for index, key in enumerate(command[:-1]) if key in keys}


class SingleEncodeTest(unittest.TestCase):
    def test_output_copies_and_never_encodes(self):
        command = build_output_command("rtmp://live.example/app/key", "flv", SETTINGS)
        self.assertIn("copy", command)
        self.assertNotIn("libx264", command)

    def test_every_source_is_encoded_like_the_radio(self):
        radio = video_options(build_ffmpeg_command(3, 4, 5, 6, "rtmp://127.0.0.1:1935/radio", "flv", SETTINGS))
        obs = video_options(build_relay_reader_command("rtmp://127.0.0.1:1935/laptop", 10, SETTINGS))
        clip = video_options(build_offline_clip_command(Path("bg.mp4"), Path("offline.mp4"), SETTINGS))
        self.assertEqual(radio["-c:v"], "libx264")
        self.assertEqual(obs, radio)
        self.assertEqual(clip, radio)
        self.assertIn("repeat-headers=1", radio["-x264-params"])

    def test_radio_relay_is_a_copy(self):
        command = build_relay_reader_command("rtmp://127.0.0.1:1935/radio", 10)
        self.assertIn("copy", command)
        self.assertNotIn("libx264", command)


def tag(kind: int, timestamp: int, body: bytes) -> bytes:
    size = len(body)
    header = bytes([kind]) + size.to_bytes(3, "big") + (timestamp & 0xFFFFFF).to_bytes(3, "big") + bytes([timestamp >> 24]) + bytes(3)
    return header + body + (11 + size).to_bytes(4, "big")


class RetimeKeyframeTest(unittest.TestCase):
    def test_output_starts_on_a_keyframe_with_codec_headers(self):
        avc_header = bytes([0x17, 0, 0, 0, 0, 1, 2])
        aac_header = bytes([0xAF, 0, 0x12, 0x10, 0, 0])
        inter = bytes([0x27, 1, 0, 0, 0, 9])
        key = bytes([0x17, 1, 0, 0, 0, 8])
        audio = bytes([0xAF, 1, 0, 0, 0, 7])
        stream = (b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4) + tag(SCRIPT, 0, b"meta!!") + tag(VIDEO, 0, avc_header)
                  + tag(AUDIO, 0, aac_header) + tag(VIDEO, 33, inter) + tag(AUDIO, 40, audio)
                  + tag(VIDEO, 66, key) + tag(AUDIO, 80, audio))
        sink = io.BytesIO()
        with self.assertRaises(EOFError):
            retime(io.BytesIO(stream), sink, lambda *_: None, wait_keyframe=True)
        data = sink.getvalue()[FLV_HEADER_SIZE:]
        bodies = []
        while data:
            size = int.from_bytes(data[1:4], "big")
            bodies.append(data[11:11 + size])
            data = data[11 + size + 4:]
        self.assertEqual(bodies, [b"meta!!", avc_header, aac_header, key, audio])


if __name__ == "__main__":
    unittest.main()
