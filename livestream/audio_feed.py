"""Stream tracks one after another into the encoder as raw PCM.

Only the current track (and, during a crossfade, the next one) has a decoder
running. The mixer keeps just the last `fade` seconds of the current track in
memory so it can crossfade it with the head of the next track.

The feeder outlives the encoder: if the encoder is restarted (network drop,
stall), feeding resumes from the exact position in the current track. The
last REPLAY_SECONDS of audio sent are kept, so the audio a dead encoder still
held (queued, never streamed) can be sent again with rewind(): nothing is skipped.

A track that cannot be opened is skipped, and an unexpected error in the
mixer restarts it on the next track: the playlist never ends because of one
bad file (an ended playlist would stop the radio, which restarts on a new
random track). `start_seconds` starts the first track part-way in, to resume
it after the whole radio process restarted (see livestream.runner.ResumeState).
"""

import subprocess
import threading
import time
from array import array
from collections import deque
from pathlib import Path
from typing import BinaryIO, Callable, Deque, Iterator, Optional, Tuple, Union

from .ffmpeg import PCM_CHANNELS, PCM_SAMPLE_RATE, build_decoder_command
from .health import clock, warning
from .media import ffprobe_json, probe_duration_seconds

SAMPLE_BYTES = 4  # f32le
CHUNK_FRAMES = 4800  # 100 ms
# A track that decodes this much shorter than its probed duration was cut short
# (both conditions: VBR files without a header often have a slightly wrong duration).
EARLY_END_SECONDS = 3.0
EARLY_END_RATIO = 0.97
# The encoder holds a few seconds of audio (ffmpeg.AUDIO_QUEUE_SIZE); opening the
# next track slower than this eats into it, and past it the stream freezes.
SLOW_OPEN_SECONDS = 2.0
# Audio kept after it is sent, to replay what a dead encoder still held
# (ffmpeg.AUDIO_QUEUE_SIZE is ~5 s, plus what sits in the filters). ~6 MB.
REPLAY_SECONDS = 15.0
# Pause after a track fails to open, or after a mixer error, so a lasting
# failure (e.g. no memory left to start a decoder) does not spin through the playlist.
FAILURE_PAUSE_SECONDS = 1.0


class TrackDecoder:
    def __init__(self, track: Path, gain_db: float, start_seconds: float = 0.0) -> None:
        self.track = track
        self.start_seconds = start_seconds
        self.process = subprocess.Popen(
            build_decoder_command(track, gain_db, start_seconds),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )
        self.frames_read = 0
        self.expected_seconds: Optional[float] = None  # probed in the background, for the early-end check
        self._probing = threading.Thread(target=self._probe, name="track-probe", daemon=True)
        self._probing.start()

    def _probe(self) -> None:
        try:
            self.expected_seconds = probe_duration_seconds(ffprobe_json(self.track), self.track)
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass

    def read(self, frames: int) -> array:
        """Read up to `frames` stereo frames; returns fewer only at end of track."""
        wanted = frames * PCM_CHANNELS * SAMPLE_BYTES
        data = bytearray()
        while len(data) < wanted:
            block = self.process.stdout.read(wanted - len(data))
            if not block:
                break
            data.extend(block)
        usable = len(data) - len(data) % (PCM_CHANNELS * SAMPLE_BYTES)
        samples = array("f")
        samples.frombytes(bytes(data[:usable]))
        self.frames_read += len(samples) // PCM_CHANNELS
        return samples

    def ended_early(self) -> Optional[str]:
        """After the last read: why the track stopped before its end, or None if it played in full."""
        try:
            code = self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            code = None
        self._probing.join(timeout=5)
        decoded = self.start_seconds + self.frames_read / PCM_SAMPLE_RATE
        expected = self.expected_seconds
        length = f"decoded {clock(decoded)}" + (f" of {clock(expected)}" if expected else "")
        if code:
            return f"decoder exited with code {code} ({length}; its error is in the log just above)"
        if expected and expected - decoded > EARLY_END_SECONDS and decoded < expected * EARLY_END_RATIO:
            return f"{length}: the file is truncated or damaged (or its duration tag is wrong)"
        return None

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.stdout.close()
        self.process.wait()


def _frames(chunk: bytes) -> int:
    return len(chunk) // (PCM_CHANNELS * SAMPLE_BYTES)


def _apply_gain_ramp(samples: array, start: float, end: float) -> None:
    frames = len(samples) // PCM_CHANNELS
    if frames == 0:
        return
    step = (end - start) / frames
    for frame in range(frames):
        gain = start + step * frame
        base = frame * PCM_CHANNELS
        for channel in range(PCM_CHANNELS):
            samples[base + channel] *= gain


def _crossfade(tail: array, head: array) -> array:
    frames = min(len(tail), len(head)) // PCM_CHANNELS
    count = frames * PCM_CHANNELS
    mixed = array("f", bytes(count * SAMPLE_BYTES))
    for frame in range(frames):
        fade_in = frame / frames
        base = frame * PCM_CHANNELS
        for channel in range(PCM_CHANNELS):
            index = base + channel
            mixed[index] = tail[index] * (1.0 - fade_in) + head[index] * fade_in
    return mixed


class AudioFeeder:
    def __init__(
        self,
        tracks: Iterator[Path],
        fade_seconds: float,
        log: Callable[[str], None],
        gain_for: Callable[[Path, bool], float] = lambda _track, _may_block: 0.0,
        on_upcoming: Callable[[Path], None] = lambda _track: None,
        prepare: Callable[[Path], bool] = lambda _track: True,
        start_seconds: float = 0.0,
    ) -> None:
        self._tracks = tracks
        self._start_seconds = max(0.0, start_seconds)  # into the first track only (resume)
        self._start_frames = 0  # where the track about to be announced starts
        self._prepare = prepare  # e.g. wait until a remote track is fully downloaded
        self._lookahead: Optional[Path] = None
        self._fade_frames = max(0, int(fade_seconds * PCM_SAMPLE_RATE))
        self._log = log
        self._gain_for = gain_for
        self._on_upcoming = on_upcoming
        self._chunks = self._generate()
        self._pending: Optional[Tuple[bytes, Optional[Path]]] = None  # (chunk, track it belongs to), not sent yet
        self._sent: Deque[Tuple[bytes, Optional[Path]]] = deque()  # the last REPLAY_SECONDS sent
        self._sent_frames = 0
        self._replay: Deque[Tuple[bytes, Optional[Path]]] = deque()  # rewound, sent again before new audio
        self.current_track: Optional[Path] = None
        self.previous_track: Optional[Path] = None
        self.frames_written = 0  # every audio frame written to an encoder, for incident reports
        self.track_frames_written = 0  # of current_track: where it resumes after an encoder restart

    def _next_track(self) -> Optional[Path]:
        track = self._lookahead if self._lookahead is not None else next(self._tracks, None)
        self._lookahead = next(self._tracks, None) if track is not None else None
        if self._lookahead is not None:
            self._on_upcoming(self._lookahead)  # e.g. measure loudness while `track` plays
        return track

    def _open_next(self) -> Optional[tuple[TrackDecoder, array]]:
        """Open the next playable track and return it with its first fade_frames of audio."""
        while True:
            track = self._next_track()
            if track is None:
                return None
            start, self._start_seconds = self._start_seconds, 0.0
            decoder: Optional[TrackDecoder] = None
            try:
                if not self._prepare(track):
                    self._log(warning("track-skipped", f"{track.name} is unavailable (see the download error above)"))
                    continue
                # Blocking is only acceptable before any audio has been sent.
                gain = self._gain_for(track, self.current_track is None)
                if gain:
                    self._log(f"Loudness gain {gain:+.1f} dB for {track.name}")
                decoder = TrackDecoder(track, gain, start)
                head = decoder.read(max(self._fade_frames, CHUNK_FRAMES))
            except Exception as exc:  # e.g. no memory left to start the decoder
                if decoder is not None:
                    decoder.close()
                self._log(warning("track-skipped", f"{track.name} could not be opened: {exc!r}"))
                time.sleep(FAILURE_PAUSE_SECONDS)
                continue
            if head:
                if start:
                    self._log(f"Resuming {track.name} at {clock(start)}")
                self._start_frames = int(start * PCM_SAMPLE_RATE)
                return decoder, head
            decoder.close()
            self._log(warning("track-skipped", f"{track.name} is unreadable (no audio decoded)"))

    def _generate(self) -> Iterator[Union[bytes, Path]]:
        """Yield PCM byte chunks, and a Path at the moment each track becomes audible."""
        fade_samples = self._fade_frames * PCM_CHANNELS
        opened = self._open_next()
        if opened is None:
            return
        current, held = opened
        _apply_gain_ramp(held, 0.0, 1.0)  # fade in the very first track
        yield current.track
        try:
            while True:
                chunk = current.read(CHUNK_FRAMES)
                if chunk:
                    held.extend(chunk)
                    # Keep only the tail needed for the crossfade; the rest can play.
                    if len(held) > fade_samples:
                        cut = len(held) - fade_samples
                        yield held[:cut].tobytes()
                        del held[:cut]
                    continue

                # Current track finished: `held` is its last fade_seconds.
                reason = current.ended_early()
                if reason:
                    self._log(warning("track-cut", f"{current.track.name} ended early: {reason}"))
                current.close()
                opening = time.monotonic()
                opened = self._open_next()
                waited = time.monotonic() - opening
                if waited > SLOW_OPEN_SECONDS:
                    self._log(warning("slow-next-track", f"the next track took {waited:.1f}s to open "
                                      "(download or disk); the radio may have frozen meanwhile"))
                if opened is None:
                    _apply_gain_ramp(held, 1.0, 0.0)
                    yield held.tobytes()
                    return
                current, head = opened
                overlap = min(len(held), len(head))
                yield held[: len(held) - overlap].tobytes()
                yield current.track
                yield _crossfade(held[len(held) - overlap :], head[:overlap]).tobytes()
                held = head[overlap:]
        finally:
            current.close()

    def feed(
        self,
        sink: BinaryIO,
        on_track_start: Callable[[Path], None],
        stop: threading.Event,
    ) -> bool:
        """Write audio to `sink` until `stop` is set or the sink breaks.

        Returns True when all tracks have been played. A chunk that could not be
        written is kept and re-sent first on the next call, after any rewound audio.
        """
        if self.current_track is not None:
            on_track_start(self.current_track)  # resumed: show the track again
        while not stop.is_set():
            if self._pending is None:
                if self._replay:
                    self._pending = self._replay.popleft()
                else:
                    try:
                        item = next(self._chunks, None)
                    except Exception as exc:
                        # The mixer is dead (its decoder was closed): start it again on the next track.
                        during = self.current_track.name if self.current_track else "startup"
                        self._log(warning("audio-error", f"the audio mixer failed during {during} "
                                          f"({exc!r}); continuing with the next track"))
                        self._chunks = self._generate()
                        stop.wait(FAILURE_PAUSE_SECONDS)
                        continue
                    if item is None:
                        sink.flush()
                        return True
                    if isinstance(item, Path):
                        self.previous_track, self.current_track = self.current_track, item
                        self.track_frames_written, self._start_frames = self._start_frames, 0
                        on_track_start(item)
                        continue
                    self._pending = (item, self.current_track)
            chunk, track = self._pending
            sink.write(chunk)
            self._pending = None
            frames = _frames(chunk)
            self.frames_written += frames
            if track == self.current_track:
                self.track_frames_written += frames
            self._sent.append((chunk, track))
            self._sent_frames += frames
            while self._sent and self._sent_frames - _frames(self._sent[0][0]) >= REPLAY_SECONDS * PCM_SAMPLE_RATE:
                self._sent_frames -= _frames(self._sent.popleft()[0])
        return False

    def rewind(self, seconds: float) -> float:
        """Send (up to REPLAY_SECONDS of) the last `seconds` of audio again on the next feed().

        Whole chunks (~0.1 s) are rewound, so slightly more than asked may be
        repeated. Call it only while feed() is not running. Returns the seconds rewound.
        """
        if self._pending is not None:  # not sent yet: it follows the rewound audio
            self._replay.appendleft(self._pending)
            self._pending = None
        wanted, rewound = seconds * PCM_SAMPLE_RATE, 0
        while self._sent and rewound < wanted:
            chunk, track = self._sent.pop()
            frames = _frames(chunk)
            self._sent_frames -= frames
            rewound += frames
            if track == self.current_track:
                self.track_frames_written -= frames
            self._replay.appendleft((chunk, track))
        return rewound / PCM_SAMPLE_RATE

    def close(self) -> None:
        self._chunks.close()
