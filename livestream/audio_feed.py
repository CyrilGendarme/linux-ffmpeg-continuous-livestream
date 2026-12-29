"""Stream tracks one after another into the encoder as raw PCM.

Tracks never overlap: each one fades out over its last `fade_out` seconds,
then `gap` seconds of silence follow, then the next one starts at volume 0 and
fades in over `fade_in` seconds. The switcher catches up with real time in
that silence (livestream.flv.retime) when the radio fell behind; `catch_up()`
tells by how much, and the silence is shortened by as much, so the pause
heard stays `gap` seconds long. The
mixer keeps just the last `fade_out` seconds of the current track in memory,
to fade them out once the track's end is known.

The next track is opened in the background PREPARE_AHEAD_SECONDS before the
current one ends (download waited for, decoder started, first seconds
decoded), so a slow download or disk never leaves the encoder without audio
at a track change.

The feeder outlives the encoder: if the encoder is restarted (network drop,
stall), feeding resumes from the exact position in the current track. The
last REPLAY_SECONDS of audio sent are kept, so the audio a dead encoder still
held (queued, never streamed) can be sent again with rewind(): nothing is skipped.
Only one feed() runs at a time: a feed() started for a new encoder waits
until the one feeding the dead encoder has returned.

A track that cannot be opened is skipped. An unexpected error in the mixer
reopens the current track where it was; only a second error at the same place
skips to the next track: the playlist never ends because of one bad file (an
ended playlist would stop the radio, which restarts on a new random track).
`start_seconds` starts the first track part-way in, to resume it after the
whole radio process restarted (see livestream.runner.ResumeState).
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
# The next track is opened this long before the current one is decoded to its end.
PREPARE_AHEAD_SECONDS = 20.0
# The encoder holds a few seconds of audio (ffmpeg.AUDIO_QUEUE_SIZE); waiting
# longer than this for the next track at a track change eats into it.
SLOW_OPEN_SECONDS = 2.0
# Audio kept after it is sent, to replay what a dead encoder still held
# (its 1 MB input pipe is ~2.7 s, ffmpeg.AUDIO_QUEUE_SIZE ~5 s, plus what sits in the filters). ~6 MB.
REPLAY_SECONDS = 15.0
# Pause after a track fails to open, or after a mixer error, so a lasting
# failure (e.g. no memory left to start a decoder) does not spin through the playlist.
FAILURE_PAUSE_SECONDS = 1.0
# The silence between two tracks is never shortened below this: the switcher must
# see flv.SILENCE_SECONDS of it to recognise it.
MIN_GAP_SECONDS = 0.8
# A second mixer error within this distance of the first, in the same track, skips the track.
SAME_PLACE_SECONDS = 2.0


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
        self.head = array("f")  # its first seconds, decoded when it is opened
        self.expected_seconds: Optional[float] = None  # probed in the background: early-end check, prepare-ahead
        self._probing = threading.Thread(target=self._probe, name="track-probe", daemon=True)
        self._probing.start()

    def _probe(self) -> None:
        try:
            self.expected_seconds = probe_duration_seconds(ffprobe_json(self.track), self.track)
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass

    def position(self) -> float:
        """Seconds into the track decoded so far."""
        return self.start_seconds + self.frames_read / PCM_SAMPLE_RATE

    def near_end(self, seconds: float) -> bool:
        """Decoded to within `seconds` of its probed end (False while the length is unknown)."""
        expected = self.expected_seconds
        return expected is not None and expected - self.position() <= seconds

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
        decoded = self.position()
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


class _NextTrack:
    """Opens a track in a background thread while the current one is still playing."""

    def __init__(self, open_track: Callable[[], Optional[TrackDecoder]]) -> None:
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._decoder: Optional[TrackDecoder] = None
        self._error: Optional[BaseException] = None
        self._discarded = False
        threading.Thread(target=self._run, args=(open_track,), name="next-track", daemon=True).start()

    def _run(self, open_track: Callable[[], Optional[TrackDecoder]]) -> None:
        decoder, error = None, None
        try:
            decoder = open_track()
        except BaseException as exc:
            error = exc
        with self._lock:
            if self._discarded:
                if decoder is not None:
                    decoder.close()
                return
            self._decoder, self._error = decoder, error
        self._done.set()

    def result(self) -> Optional[TrackDecoder]:
        """The opened track (None when the playlist has ended); waits for it."""
        self._done.wait()
        if self._error is not None:
            raise self._error
        return self._decoder

    def discard(self) -> None:
        with self._lock:
            self._discarded = True
            decoder, self._decoder = self._decoder, None
        if decoder is not None:
            decoder.close()


def _frames(chunk: bytes) -> int:
    return len(chunk) // (PCM_CHANNELS * SAMPLE_BYTES)


def _apply_gain_ramp(samples: array, start: float, end: float, frames: Optional[int] = None) -> None:
    """Ramp the gain from `start` to `end` over the first `frames` frames (all of them by default)."""
    total = len(samples) // PCM_CHANNELS
    frames = total if frames is None else min(frames, total)
    if frames <= 0:
        return
    step = (end - start) / frames
    for frame in range(frames):
        gain = start + step * frame
        base = frame * PCM_CHANNELS
        for channel in range(PCM_CHANNELS):
            samples[base + channel] *= gain


class AudioFeeder:
    def __init__(
        self,
        tracks: Iterator[Path],
        fade_in_seconds: float,
        log: Callable[[str], None],
        gain_for: Callable[[Path, bool], float] = lambda _track, _may_block: 0.0,
        on_upcoming: Callable[[Path], None] = lambda _track: None,
        prepare: Callable[[Path], bool] = lambda _track: True,
        start_seconds: float = 0.0,
        fade_out_seconds: float = 0.0,
        gap_seconds: float = 0.0,
        catch_up: Callable[[], float] = lambda: 0.0,
    ) -> None:
        self._gap_frames = max(0, int(gap_seconds * PCM_SAMPLE_RATE))
        self._catch_up = catch_up  # seconds the switcher will skip in the next silence
        self._tracks = tracks
        self._start_seconds = max(0.0, start_seconds)  # into the first track only (resume)
        self._start_frames = 0  # where the track about to be announced starts
        self._prepare = prepare  # e.g. wait until a remote track is fully downloaded
        self._lookahead: Optional[Path] = None
        self._fade_in_frames = max(0, int(fade_in_seconds * PCM_SAMPLE_RATE))
        self._fade_out_frames = max(0, int(fade_out_seconds * PCM_SAMPLE_RATE))
        self._log = log
        self._gain_for = gain_for
        self._on_upcoming = on_upcoming
        self._upcoming: Optional[_NextTrack] = None  # the next track, being opened; survives a mixer restart
        self._retry: Optional[Tuple[Path, float]] = None  # reopen this track here after a mixer error
        self._retrying = False  # the next track announced is the retried one: not a new track
        self._failed_at: Optional[Tuple[Path, float]] = None  # where the last mixer error happened
        self._feeding = threading.Lock()  # one feed() at a time
        self._chunks = self._generate()
        self._pending: Optional[Tuple[bytes, Optional[Path]]] = None  # (chunk, track it belongs to), not sent yet
        self._sent: Deque[Tuple[bytes, Optional[Path]]] = deque()  # the last REPLAY_SECONDS sent
        self._sent_frames = 0
        self._replay: Deque[Tuple[bytes, Optional[Path]]] = deque()  # rewound, sent again before new audio
        self.current_track: Optional[Path] = None
        self.previous_track: Optional[Path] = None
        self.frames_written = 0  # every audio frame written to an encoder, for incident reports
        self.track_frames_written = 0  # of current_track: where it resumes after an encoder restart

    # -- opening tracks (in a _NextTrack thread) -------------------------------

    def _next_track(self) -> Optional[Path]:
        track = self._lookahead if self._lookahead is not None else next(self._tracks, None)
        self._lookahead = next(self._tracks, None) if track is not None else None
        return track

    def _open(self, track: Path, start: float, may_block: bool, quiet: bool = False) -> Optional[TrackDecoder]:
        """Open `track` at `start` seconds with its first seconds decoded; None (logged) if it cannot play."""
        decoder: Optional[TrackDecoder] = None
        try:
            if not self._prepare(track):
                self._log(warning("track-skipped", f"{track.name} is unavailable (see the download error above)"))
                return None
            gain = self._gain_for(track, may_block)
            if gain:
                self._log(f"Loudness gain {gain:+.1f} dB for {track.name}")
            decoder = TrackDecoder(track, gain, start)
            decoder.head = decoder.read(max(self._fade_in_frames, CHUNK_FRAMES))
        except Exception as exc:  # e.g. no memory left to start the decoder
            if decoder is not None:
                decoder.close()
            self._log(warning("track-skipped", f"{track.name} could not be opened: {exc!r}"))
            time.sleep(FAILURE_PAUSE_SECONDS)
            return None
        if decoder.head:
            if start:
                self._log(f"Resuming {track.name} at {clock(start)}")
            return decoder
        decoder.close()
        if not quiet:
            self._log(warning("track-skipped", f"{track.name} is unreadable (no audio decoded)"))
        return None

    def _open_retry(self) -> Optional[TrackDecoder]:
        """The track a mixer error interrupted, reopened where it was (None if there is none)."""
        retry, self._retry = self._retry, None
        if retry is None:
            return None
        # Nothing decoded means the error happened at its very end: go on with the playlist.
        decoder = self._open(*retry, may_block=False, quiet=True)
        if decoder is None:
            self._retrying = False
        return decoder

    def _open_next(self, may_block: bool) -> Optional[TrackDecoder]:
        """The next playable track in the playlist, opened (None when the playlist has ended)."""
        while True:
            track = self._next_track()
            if track is None:
                return None
            start, self._start_seconds = self._start_seconds, 0.0
            decoder = self._open(track, start, may_block)
            if decoder is not None:
                return decoder

    def _take_next(self, may_block: bool) -> Optional[TrackDecoder]:
        """Wait for the track being opened in the background (opening it now if that has not started)."""
        if self._upcoming is None:
            self._upcoming = _NextTrack(lambda: self._open_next(may_block))
        try:
            return self._upcoming.result()
        finally:
            self._upcoming = None

    # -- the mixer ------------------------------------------------------------

    def _announce(self, decoder: TrackDecoder) -> Iterator[Path]:
        """Yield the track as it becomes audible, and tell what follows it."""
        self._start_frames = int(decoder.start_seconds * PCM_SAMPLE_RATE)
        if not self._retrying and self._lookahead is not None:
            try:
                self._on_upcoming(self._lookahead)  # e.g. measure loudness while this track plays
            except Exception as exc:
                self._log(f"Preparing {self._lookahead.name} failed: {exc!r}")
        yield decoder.track

    def _generate(self) -> Iterator[Union[bytes, Path]]:
        """Yield PCM byte chunks, and a Path at the moment each track becomes audible."""
        fade_out_samples = self._fade_out_frames * PCM_CHANNELS
        # A next track already being opened (before a mixer error) is kept for after the retried one.
        current = self._open_retry() or self._take_next(may_block=self.current_track is None)  # blocking only before any audio
        if current is None:
            return
        try:
            while True:
                held = current.head
                _apply_gain_ramp(held, 0.0, 1.0, self._fade_in_frames)
                yield from self._announce(current)
                while True:
                    chunk = current.read(CHUNK_FRAMES)
                    if not chunk:
                        break
                    held.extend(chunk)
                    # Keep only the tail needed for the fade-out; the rest can play.
                    if len(held) > fade_out_samples:
                        cut = len(held) - fade_out_samples
                        yield held[:cut].tobytes()
                        del held[:cut]
                    if self._upcoming is None and current.near_end(PREPARE_AHEAD_SECONDS):
                        self._upcoming = _NextTrack(lambda: self._open_next(False))

                # Current track finished: `held` is its last fade_out seconds.
                reason = current.ended_early()
                if reason:
                    self._log(warning("track-cut", f"{current.track.name} ended early: {reason}"))
                current.close()
                _apply_gain_ramp(held, 1.0, 0.0)
                yield held.tobytes()

                waiting = time.monotonic()
                current = self._take_next(may_block=False)
                waited = time.monotonic() - waiting
                if waited > SLOW_OPEN_SECONDS:
                    self._log(warning("slow-next-track", f"the next track took {waited:.1f}s more to be ready "
                                      "(download or disk); the radio may have frozen meanwhile"))
                if current is None:
                    return
                # Silence before the next track: the switcher catches up with real time there (flv.retime),
                # and it is that much shorter, so the pause stays the same length and nothing is heard of it.
                silence = self._gap_frames
                if silence:
                    skipped = self._catch_up()
                    if skipped > 0:
                        silence = max(int(MIN_GAP_SECONDS * PCM_SAMPLE_RATE), silence - int(skipped * PCM_SAMPLE_RATE))
                        self._log(f"Silence before {current.track.name} shortened to "
                                  f"{silence / PCM_SAMPLE_RATE:.1f}s: the stream catches up {skipped:.1f}s there")
                while silence > 0:
                    frames = min(CHUNK_FRAMES, silence)
                    yield bytes(frames * PCM_CHANNELS * SAMPLE_BYTES)
                    silence -= frames
        finally:
            if current is not None:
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
        A call waits until the previous one (still feeding a dead encoder) has returned.
        """
        while not self._feeding.acquire(timeout=0.5):
            if stop.is_set():
                return False
        try:
            return self._feed(sink, on_track_start, stop)
        finally:
            self._feeding.release()

    def _feed(self, sink: BinaryIO, on_track_start: Callable[[Path], None], stop: threading.Event) -> bool:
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
                        self._restart_mixer(exc)
                        stop.wait(FAILURE_PAUSE_SECONDS)
                        continue
                    if item is None:
                        sink.flush()
                        return True
                    if isinstance(item, Path):
                        if self._retrying:
                            self._retrying = False  # the same track again: already announced
                            self.track_frames_written, self._start_frames = self._start_frames, 0
                            continue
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

    def _restart_mixer(self, exc: Exception) -> None:
        """The mixer died: start it again on the current track where it was, or on the next one."""
        track = self.current_track
        position = self.track_frames_written / PCM_SAMPLE_RATE
        failed_before = self._failed_at
        self._failed_at = (track, position) if track is not None else None
        same_place = (failed_before is not None and track == failed_before[0]
                      and abs(position - failed_before[1]) < SAME_PLACE_SECONDS)
        if track is None:
            outcome = "starting again"
        elif same_place:
            outcome = "it failed at this place before: continuing with the next track"
        else:
            self._retry, self._retrying = (track, position), True
            outcome = f"reopening {track.name} at {clock(position)}"
        during = track.name if track else "startup"
        self._log(warning("audio-error", f"the audio mixer failed during {during} ({exc!r}); {outcome}"))
        self._chunks = self._generate()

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
        if self._upcoming is not None:
            self._upcoming.discard()
            self._upcoming = None
