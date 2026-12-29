"""FLV tag-level stages of the source switcher (livestream.switcher).

from_keyframe: a relay forwards nothing before the first keyframe, so it
only replaces the previous relay once it can show a picture: no frozen
frame at the cut.

retime: MediaMTX's always-available path moves its timestamps ahead (0.5 to
3 s) each time the publisher changes. Fed straight to the encoder, every
jump becomes a frozen frame plus silence, and the stream runs ever further
ahead of real time. Such a jump is closed up: the stream continues right
after the last tag sent, or at the wall clock if real time has passed.
Audio and video share one offset, so lip sync is kept.

retime also reports, through `log(kind, message)`, each discontinuity it
closes ("input-jump": how much source time is missing, how long the output
pauses) and each wait for input longer than INPUT_GAP_SECONDS ("input-gap").
"""

import time
from typing import BinaryIO, Callable, Dict, Optional, Tuple

JUMP_MS = 300  # larger steps within one track are discontinuities (frames are 20-40 ms apart)
INPUT_GAP_SECONDS = 2.0
FLV_HEADER_SIZE = 9 + 4  # file header + the first PreviousTagSize
TAG_HEADER_SIZE = 11
AUDIO, VIDEO, SCRIPT = 8, 9, 18


def read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError("FLV stream ended")
        data += chunk
    return data


def read_tag(source: BinaryIO) -> Tuple[bytearray, bytes]:
    """One tag: (11-byte header, data + PreviousTagSize)."""
    header = bytearray(read_exact(source, TAG_HEADER_SIZE))
    return header, read_exact(source, int.from_bytes(header[1:4], "big") + 4)


def from_keyframe(source: BinaryIO, sink: BinaryIO) -> None:
    """Copy an FLV stream from its first video keyframe on (codec headers and metadata kept)."""
    sink.write(read_exact(source, FLV_HEADER_SIZE))
    started = False
    while True:
        header, body = read_tag(source)
        kind = header[0] & 0x1F
        if not started:
            # Video data: frame type in the high nibble (1 = key), then AVC packet type (0 = header).
            # Audio data: AAC (10) in the high nibble, then AAC packet type (0 = header).
            codec_header = len(body) > 5 and body[1] == 0 and (kind == VIDEO or (kind == AUDIO and body[0] >> 4 == 10))
            if kind == VIDEO and (body[0] >> 4) & 0x7 == 1 and not codec_header:
                started = True
            elif kind != SCRIPT and not codec_header:
                continue
        sink.write(header)
        sink.write(body)
        sink.flush()


def _is_codec_header(kind: int, body: bytes) -> bool:
    """AVC sequence header or AAC AudioSpecificConfig (needed before any frame)."""
    return len(body) > 5 and body[1] == 0 and (kind == VIDEO or (kind == AUDIO and body[0] >> 4 == 10))


def _is_keyframe(kind: int, body: bytes) -> bool:
    return kind == VIDEO and len(body) > 1 and (body[0] >> 4) & 0x7 == 1 and not _is_codec_header(kind, body)


def retime(source: BinaryIO, sink: BinaryIO, log: Callable[[str, str], None], wait_keyframe: bool = False,
           catch_up_seconds: Optional[float] = None) -> None:
    """Copy FLV tags from `source` to `sink` with corrected timestamps, until either side closes.

    `wait_keyframe`: drop audio and video frames before the first video keyframe (codec headers and metadata kept).
    `catch_up_seconds`: once the output is this far behind the wall clock (the source ran slower than real time),
    move its timestamps forward to real time at the next video keyframe, logged as "resync". Without it, the
    lag only grows: MediaMTX keeps /live continuous across radio restarts. A viewer who joins a stream that is
    far behind starts on a stale point, then the player jumps to a later track. None or 0: never.
    """
    sink.write(read_exact(source, FLV_HEADER_SIZE))
    start = time.monotonic()
    offset = None
    last_out: Dict[int, int] = {}  # per tag type
    started = not wait_keyframe
    catch_up_ms = int(catch_up_seconds * 1000) if catch_up_seconds else 0
    while True:
        waiting = time.monotonic()
        header, body = read_tag(source)
        waited = time.monotonic() - waiting
        if waited > INPUT_GAP_SECONDS:
            log("input-gap", f"no data from the live path for {waited:.1f}s (the relayed source stalled)")
        kind = header[0] & 0x1F
        if not started:
            if _is_keyframe(kind, body):
                started = True
            elif kind != SCRIPT and not _is_codec_header(kind, body):
                continue
        timestamp = int.from_bytes(header[4:7], "big") | header[7] << 24

        if catch_up_ms and offset is not None and last_out and _is_keyframe(kind, body):
            behind = int((time.monotonic() - start) * 1000) - max(last_out.values())
            if behind > catch_up_ms:
                # Audio and video move together (lip sync kept), and the jump check below sees no discontinuity.
                offset += behind
                for key in last_out:
                    last_out[key] += behind
                log("resync", f"output {behind / 1000:.1f}s behind real time (the source ran slower than real "
                    "time); timestamps moved forward to real time, so viewers who join start at the live edge")

        previous = last_out.get(kind)
        if offset is None or (previous is not None and abs(timestamp + offset - previous) > JUMP_MS):
            wall = int((time.monotonic() - start) * 1000)
            anchor = max([wall, *last_out.values()])
            if offset is not None:
                skipped = timestamp + offset - previous
                meaning = ("source content missing, dropped upstream" if skipped > 0
                           else "the source clock went back, nothing lost")
                log("input-jump", f"live path timestamps jumped {skipped:+d} ms ({meaning}); "
                    f"output resumes {anchor - max(last_out.values()):d} ms after its last packet")
            offset = anchor - timestamp
        out = timestamp + offset
        last_out[kind] = out

        header[4:7] = (out & 0xFFFFFF).to_bytes(3, "big")
        header[7] = (out >> 24) & 0xFF
        sink.write(header)
        sink.write(body)
        sink.flush()
