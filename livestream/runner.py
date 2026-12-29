import errno
import gc
import hashlib
import itertools
import json
import os
import queue
import random
import shutil
import signal
import subprocess
import threading
import time
import sys
from collections import deque
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from .audio_feed import AudioFeeder
from . import health
from .config import BACKGROUND_MODES, LIVE_OPTIONS, OPTIONS_BY_NAME, background_sources, load_config_file, menu_lines, option_value, parse_args, uses_bucket
from .ffmpeg import (
    PCM_SAMPLE_RATE,
    build_background_command,
    build_background_decoder_command,
    build_background_raw_command,
    build_ffmpeg_command,
    low_priority,
    overlay_fps,
)
from .flv import CATCH_UP_MIN_SECONDS
from .health import clock, warning
from .loudness import LoudnessNormalizer
from .media import display_stem, extract_cover, extract_track_fields, ffprobe_json, find_audio_files, probe_duration_seconds
from .overlay import OverlayRenderer
from .prerender import Prerenderer
from .r2 import preloader_from_args

BACKGROUND_FADE_SECONDS = 1.0  # fade to black (and the same again back up) on each video switch


def announce(msg: str) -> None:
    print(f"[music-livestream] {msg}")


def ensure_dependencies() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"Missing required tool: {tool}. Install FFmpeg first: sudo apt install ffmpeg")


RESCAN_RETRY_SECONDS = 30.0


def shuffled_forever(music_dir: Path, on_scan: Callable[[list], None] = lambda _tracks: None) -> Iterator[Path]:
    """Yield tracks in random order, rescanning and reshuffling after each pass.

    A folder that is missing or empty for a while (unmounted disk, sync in
    progress) is retried: ending the playlist would stop the radio.
    """
    while True:
        try:
            tracks = find_audio_files(music_dir)
        except FileNotFoundError as exc:
            announce(warning("music-folder", f"{exc}; retrying in {RESCAN_RETRY_SECONDS:g}s"))
            time.sleep(RESCAN_RETRY_SECONDS)
            continue
        on_scan(tracks)
        random.shuffle(tracks)
        announce(f"Shuffled {len(tracks)} tracks")
        yield from tracks


def prepare_background(argv, source: Optional[str] = None) -> Path:
    """Pre-scaled, audio-less background loop at the output frame rate (cached)."""
    cache_dir = Path(argv.cache_dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)

    source = source or (background_sources(argv) or [None])[0]
    if not source:
        raise ValueError("No background video configured (background_videos)")
    source = Path(source).expanduser()
    if not source.exists():
        raise FileNotFoundError(f"Background video not found: {source}")
    stat = source.stat()
    key = hashlib.sha1(
        f"{source.resolve()}|{stat.st_size}|{stat.st_mtime}|{argv.video_fps}|{argv.background_bitrate}|{argv.background_size}".encode()
    ).hexdigest()[:12]
    background = cache_dir / f"background-{key}.mp4"
    if not background.exists():
        announce(f"Preparing background loop once (cached in {cache_dir})...")
        partial = background.with_suffix(".partial.mp4")
        subprocess.run(
            low_priority(build_background_command(source, partial, argv.video_fps, argv.background_bitrate,
                                                  argv.background_size)),
            check=True,
        )
        partial.replace(background)
    return background


def prepare_raw_background(background: Path, size: str) -> Path:
    """The prepared loop decoded once into raw frames (cached next to it): played without a decoder."""
    raw = background.with_suffix(RAW_BACKGROUND_SUFFIX)
    width, height = (int(value) for value in size.split("x"))
    frame_size = width * height * 3 // 2
    if raw.exists() and raw.stat().st_size and raw.stat().st_size % frame_size == 0:
        return raw
    announce(f"Decoding background loop once into raw frames ({raw.name})...")
    partial = raw.with_suffix(".partial" + RAW_BACKGROUND_SUFFIX)
    subprocess.run(low_priority(build_background_raw_command(background, partial)), check=True)
    if not partial.stat().st_size or partial.stat().st_size % frame_size:
        partial.unlink()
        raise ValueError(f"Decoding {background.name} gave a partial frame: is background_size right?")
    partial.replace(raw)
    return raw


def prepare_backgrounds(argv, sources: Optional[Sequence[str]] = None) -> List[Path]:
    """Prepare every background video up front (cached), so a switch never waits for a conversion.

    With background_raw_cache, the loops come as raw frame files (for BackgroundFeed only).
    """
    prepared = [prepare_background(argv, source) for source in (sources or background_sources(argv))]
    if getattr(argv, "background_raw_cache", False):
        prepared = [prepare_raw_background(background, argv.background_size) for background in prepared]
    # Raw loops are big (~0.75 GB each): drop the ones no longer in the playlist.
    # One still playing is only unlinked; it stays readable until closed.
    keep = {path.name for path in prepared}
    for stale in Path(argv.cache_dir).expanduser().glob(f"background-*{RAW_BACKGROUND_SUFFIX}"):
        if stale.name not in keep:
            stale.unlink(missing_ok=True)
    return prepared


RAW_BACKGROUND_SUFFIX = ".yuv"


class RawLoop:
    """A raw background file read in a loop, with the bits of subprocess.Popen that BackgroundFeed uses.

    Frames are moved from the file (in the page cache, i.e. RAM, once read)
    to the encoder's pipe by os.splice: no decoder, no copy through Python.
    """

    def __init__(self, path: Path) -> None:
        self.stdout = open(path, "rb", buffering=0)

    def rewind(self) -> None:
        self.stdout.seek(0)

    def poll(self) -> None:
        return None

    def kill(self) -> None:
        pass

    def wait(self, timeout: Optional[float] = None) -> int:
        return 0

class OverlayFeed:
    """Owns the overlay renderer (it survives encoder restarts) and streams its frames.

    It also prefetches the next track's metadata and cover, and has the next
    track change pre-rendered in the background (see livestream.prerender).
    """

    def __init__(self, fps: float, log: Callable[[str], None]) -> None:
        self.fps = fps
        self.log = log
        self.renderer = OverlayRenderer(fps)
        self.prerenderer = Prerenderer(fps, self.renderer.cache, log)
        self._events: "queue.Queue[tuple]" = queue.Queue()
        self._lock = threading.Lock()
        self._prefetched: Dict[Path, tuple] = {}
        self._seeds: Dict[Path, int] = {}
        self._next: Optional[Tuple[Path, int]] = None  # (track, events applied when it was announced)
        self._events_applied = 0
        self._current_end_frame: Optional[float] = None
        self._reported = True
        self._show: Optional[tuple] = None  # pending (menu lines, countdown enabled, hour, minute)

    def set_show(self, menu: Tuple[str, ...], countdown_enabled: bool, hour: int, minute: int) -> None:
        """New menu text and countdown settings, applied on the next frame."""
        with self._lock:
            self._show = (tuple(menu), countdown_enabled, hour, minute)

    @staticmethod
    def _load(track: Path) -> tuple:
        try:
            info = ffprobe_json(track)
            fields = extract_track_fields(track, info)
            duration = probe_duration_seconds(info, track)
        except (subprocess.CalledProcessError, ValueError):
            fields, duration = {"center": display_stem(track), "title": display_stem(track)}, 0.0
        return fields, extract_cover(track), duration

    def upcoming(self, track: Path) -> None:
        """The feeder knows the next track: prefetch it now, pre-render its transition later."""
        announced_at = self._events_applied

        def prefetch() -> None:
            loaded = self._load(track)
            with self._lock:
                self._prefetched[track] = loaded
                self._next = (track, announced_at)

        threading.Thread(target=prefetch, name="overlay-prefetch", daemon=True).start()

    def track_started(self, track: Path) -> Dict[str, str]:
        with self._lock:
            loaded = self._prefetched.pop(track, None)
            seed = self._seeds.pop(track, None)
        fields, cover, duration = loaded or self._load(track)
        self._events.put((track, fields, cover, duration, seed))
        return fields

    def _apply_events(self) -> None:
        with self._lock:
            show, self._show = self._show, None
        if show is not None:
            menu, countdown_enabled, hour, minute = show
            self.renderer.panel.menu = menu
            countdown = self.renderer.countdown
            countdown.enabled, countdown.hour, countdown.minute = countdown_enabled, hour, minute
        while not self._events.empty():
            track, fields, cover, duration, seed = self._events.get_nowait()
            self.renderer.cache_hits = self.renderer.live_renders = 0
            self.renderer.on_track(fields, cover, str(track), seed)
            self._events_applied += 1
            self._reported = False
            self._current_end_frame = self.renderer.frame + max(0.0, duration) * self.fps

    def _maybe_prerender(self) -> None:
        """Once the current transition has finished, pre-render the next one."""
        if not self._reported and self.renderer.settled():
            self._reported = True
            self.log(
                f"Overlay: transition used {self.renderer.cache_hits} pre-rendered frame(s), "
                f"{self.renderer.live_renders} rendered live"
            )
        with self._lock:
            pending = self._next
            if pending is None or self._events_applied <= pending[1] or not self.renderer.settled():
                return
            track = pending[0]
            fields, cover, _duration = self._prefetched[track]
            self._next = None
            seed = int.from_bytes(os.urandom(4), "big")
            self._seeds[track] = seed
        remaining = (self._current_end_frame - self.renderer.frame) / self.fps if self._current_end_frame else 0.0
        if remaining < 2.0:
            return  # too late to help; it will be rendered live
        event = {"fields": fields, "cover": cover, "cover_token": str(track), "seed": seed}
        self.prerenderer.submit(self.renderer.snapshot(), event, remaining)

    def stream(self, panel_fd: int, title_fd: int, countdown_fd: int, stop: threading.Event) -> None:
        """Write one frame of each overlay per video frame until stopped or the pipes break."""
        with open(panel_fd, "wb", closefd=True) as panel, open(title_fd, "wb", closefd=True) as title, \
                open(countdown_fd, "wb", closefd=True) as countdown:
            while not stop.is_set():
                self._apply_events()
                self._maybe_prerender()
                panel_bytes, title_bytes, countdown_bytes = self.renderer.next_frames()
                panel.write(panel_bytes)
                title.write(title_bytes)
                countdown.write(countdown_bytes)

    def close(self) -> None:
        self.prerenderer.close()


# Raw video goes through pipes of 64 KB by default: each 1-4 MB frame then takes
# dozens of wake-ups of the writer and of FFmpeg. 1 MB is the largest size an
# unprivileged process may ask for (/proc/sys/fs/pipe-max-size).
VIDEO_PIPE_BYTES = 1024 * 1024


def enlarge_pipe(fd: int, size: int = VIDEO_PIPE_BYTES) -> None:
    """Grow a pipe's kernel buffer (Linux; silently does nothing elsewhere or when refused)."""
    try:
        import fcntl

        fcntl.fcntl(fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), size)
    except (ImportError, OSError):
        pass


def write_all(fd: int, data) -> None:
    """os.write() until every byte of `data` is written."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class BackgroundFeed:
    """Streams the looping backgrounds as raw frames, one video at a time.

    Moving on to the next video of the playlist fades the current one to
    black and then the next one in (BACKGROUND_FADE_SECONDS each way). When it
    moves on depends on the mode (background_mode): "per_track" on every track
    change (each video loops while its track plays), "sequence" at the end of
    each video, whatever the music does (the fade-out ends on its last frame).
    The prepared
    loops are cached files, and a decoder for the next video is kept running
    ahead of time, so the cut happens on a ready frame; the encoder and the
    music never stop. The fade works on the raw frames (no re-encode).

    Outside fades (nearly all the time) each frame is moved from the decoder's
    pipe to the encoder's inside the kernel with os.splice (Linux): ~40 MB/s
    at 720p30 that no longer goes through Python, nor holds its GIL.
    """

    def __init__(self, playlist: Sequence[Path], size: str, fps: float, fade_seconds: float = BACKGROUND_FADE_SECONDS,
                 mode: str = BACKGROUND_MODES[0]) -> None:
        width, height = (int(value) for value in size.split("x"))
        self.fps = fps
        self.luma_size = width * height
        self.frame_size = self.luma_size * 3 // 2  # yuv420p
        self.fade_frames = max(1, round(fade_seconds * fps))
        # Fade tables indexed by brightness step 0..fade_frames: luma fades to 16 (black), chroma to 128 (neutral).
        steps = range(self.fade_frames + 1)
        self._luma = [bytes(self._level(i, 16, k / self.fade_frames) for i in range(256)) for k in steps]
        self._chroma = [bytes(self._level(i, 128, k / self.fade_frames) for i in range(256)) for k in steps]
        self.mode = mode
        self._lengths: Dict[Path, int] = {}  # frames of each video (sequence mode)
        self._measure(playlist)
        self._playlist = list(playlist)
        self._index = 0
        self._requested = False
        self._new_playlist: Optional[List[Path]] = None
        self._last_track: Optional[Path] = None
        self._lock = threading.Lock()
        self._splice = hasattr(os, "splice")

    @staticmethod
    def _level(value: int, black: int, level: float) -> int:
        return max(0, min(255, round(black + (value - black) * level)))

    @property
    def background(self) -> Path:
        return self._playlist[self._index]

    def track_changed(self, track: Path) -> None:
        """A new track started: move on to the next video (not for the first track, nor a resumed one)."""
        with self._lock:
            previous, self._last_track = self._last_track, track
            if previous is not None and previous != track and len(self._playlist) > 1:
                self._requested = True

    def set_playlist(self, playlist: Sequence[Path]) -> None:
        """Replace the playlist: fades to black, then plays its first video."""
        self._measure(playlist)
        with self._lock:
            self._new_playlist = list(playlist)

    def set_mode(self, mode: str) -> None:
        """per_track or sequence; applies from the next frame."""
        self.mode = mode

    def _measure(self, playlist: Sequence[Path]) -> None:
        for background in playlist:
            if background not in self._lengths:
                self._lengths[background] = self._frame_count(background)

    def _frame_count(self, background: Path) -> int:
        """Frames in one pass of a prepared video; 0 when unknown (it then loops until a track change)."""
        try:
            if background.suffix == RAW_BACKGROUND_SUFFIX:
                return background.stat().st_size // self.frame_size
            # Prepared at the output frame rate (build_background_command).
            return int(probe_duration_seconds(ffprobe_json(background), background) * self.fps)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            announce(f"Background {background.name}: length unknown ({exc}); it loops until the next track change")
            return 0

    def _video_ending(self, played: int) -> bool:
        """Sequence mode: the current video's fade-out must start now to end on its last frame."""
        length = self._lengths.get(self.background, 0)
        return self.mode == "sequence" and length > 0 and played >= length - self.fade_frames

    def _start(self, background: Path):
        if background.suffix == RAW_BACKGROUND_SUFFIX:
            return RawLoop(background)
        process = subprocess.Popen(
            build_background_decoder_command(background), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, bufsize=0
        )
        enlarge_pipe(process.stdout.fileno())
        return process

    def _splice_frame(self, process: subprocess.Popen, output: int) -> Optional[bool]:
        """Move one frame from the decoder to `output` without copying it through Python.

        Returns False when the decoder stopped, None when splice is not
        supported here (nothing was moved: copy the frame instead).
        """
        remaining = self.frame_size
        while remaining:
            try:
                moved = os.splice(process.stdout.fileno(), output, remaining)
            except OSError as exc:
                if remaining == self.frame_size and exc.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                    self._splice = False
                    return None
                raise
            if not moved:
                if isinstance(process, RawLoop) and remaining == self.frame_size:
                    process.rewind()  # end of the loop: start it again
                    continue
                return False
            remaining -= moved
        return True

    def _read_frame(self, process: subprocess.Popen, frame: memoryview) -> bool:
        filled = 0
        while filled < self.frame_size:
            count = process.stdout.readinto(frame[filled:])
            if not count:
                if isinstance(process, RawLoop) and filled == 0:
                    process.rewind()
                    continue
                return False
            filled += count
        return True

    @staticmethod
    def _stop(process: Optional[subprocess.Popen]) -> None:
        if process is None:
            return
        if process.poll() is None:
            process.kill()
            process.wait()
        if process.stdout is not None:
            process.stdout.close()  # its pipe, at once rather than whenever the object is collected

    def _dim(self, frame: memoryview, step: int) -> None:
        """Scale the frame's brightness to step / fade_frames."""
        frame[: self.luma_size] = bytes(frame[: self.luma_size]).translate(self._luma[step])
        frame[self.luma_size :] = bytes(frame[self.luma_size :]).translate(self._chroma[step])

    def stream(self, fd: int, stop: threading.Event) -> None:
        """Write background frames until stopped or the pipe breaks."""
        frame = memoryview(bytearray(self.frame_size))
        current = self._start(self.background)
        warm: Optional[Tuple[int, subprocess.Popen]] = None  # decoder of the next video, ready before the switch
        phase: Optional[str] = None  # "out" (fading to black), "in" (fading up) or None
        step = 0
        target = 0
        played = 0  # frames of the current video sent so far
        replacement: Optional[List[Path]] = None  # new playlist, installed once the old video is black
        enlarge_pipe(fd)
        try:
            with open(fd, "wb", buffering=0, closefd=True) as output_file:
                output = output_file.fileno()
                while not stop.is_set():
                    if phase is None:
                        with self._lock:
                            new, self._new_playlist = self._new_playlist, None
                            requested, self._requested = self._requested, False
                        if self.mode == "sequence":
                            requested = self._video_ending(played)
                        if new is not None:
                            replacement, target, phase, step = new, 0, "out", 0
                        elif requested and len(self._playlist) > 1:
                            target, phase, step = (self._index + 1) % len(self._playlist), "out", 0
                    following = (self._index + 1) % len(self._playlist)
                    if warm is None and len(self._playlist) > 1:
                        warm = (following, self._start(self._playlist[following]))

                    spliced = self._splice_frame(current, output) if phase is None and self._splice else None
                    if spliced is None:
                        spliced = self._read_frame(current, frame)
                        if spliced:
                            if phase == "out":
                                self._dim(frame, self.fade_frames - 1 - step)
                            elif phase == "in":
                                self._dim(frame, step + 1)
                            write_all(output, frame)
                    if not spliced:
                        raise OSError(f"Background decoder stopped ({self.background})")
                    played += 1

                    if phase is not None:
                        step += 1
                        if step < self.fade_frames:
                            continue
                        if phase == "out":
                            self._stop(current)
                            if replacement is not None:
                                self._playlist, replacement = replacement, None
                                self._stop(warm[1] if warm else None)  # it was for the old playlist
                                warm = None
                            if warm is not None and warm[0] == target:
                                current, warm = warm[1], None
                            else:
                                self._stop(warm[1] if warm else None)
                                current, warm = self._start(self._playlist[target]), None
                            self._index = target
                            played = 0
                            announce(f"Background switched: {self.background.name}")
                            phase = "in"
                        else:
                            phase = None
                        step = 0
        finally:
            self._stop(current)
            self._stop(warm[1] if warm else None)


def start_encoder(stream_url: str, output_format: str, settings, realtime: bool = True, duration: Optional[float] = None):
    """Launch the encoder; returns (process, background write fd, (panel, title, countdown) write fds)."""
    pipes = [os.pipe() for _ in range(4)]
    read_fds = tuple(read for read, _write in pipes)
    cmd = build_ffmpeg_command(*read_fds, stream_url, output_format, settings, realtime, duration)
    for fd in read_fds:
        enlarge_pipe(fd)  # raw video frames of 0.2 to 3.3 MB
    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=read_fds)
    # PCM audio: 64 KB is only 0.17 s; 1 MB is ~2.7 s more slack for the audio
    # thread, which shares the interpreter with the overlay rendering.
    enlarge_pipe(process.stdin.fileno())
    for fd in read_fds:
        os.close(fd)
    background_fd, *overlay_fds = (write for _read, write in pipes)
    return process, background_fd, tuple(overlay_fds)


class LiveConfig:
    """Applies edits of the config file while streaming (see config.LIVE_OPTIONS).

    The menu and countdown go to the overlay on the next frame. A new
    background video is prepared (once, cached) in a thread, then swapped in
    between two frames: the stream and the music never stop.
    Options set on the command line are never overridden.
    """

    POLL_SECONDS = 1.0

    def __init__(self, argv, overlay: OverlayFeed) -> None:
        self.argv = argv
        self.overlay = overlay
        self.path = Path(argv.config) if argv.config else None
        self.background = BackgroundFeed(prepare_backgrounds(argv), argv.background_size, argv.video_fps,
                                         mode=argv.background_mode)
        self._sources = tuple(background_sources(argv))
        self._preparing: Optional[tuple] = None
        self._stamp = self._file_stamp()
        self._next_poll = 0.0
        self._apply_overlay()

    def _file_stamp(self) -> Optional[tuple]:
        try:
            stat = self.path.stat()
        except (AttributeError, OSError):
            return None
        return stat.st_mtime_ns, stat.st_size

    def _apply_overlay(self) -> None:
        argv = self.argv
        self.overlay.set_show(
            tuple(menu_lines(argv.menu_text)), argv.countdown_enabled, argv.countdown_hour, argv.countdown_minute
        )

    def poll(self) -> None:
        """Reload the config file if it changed (checked at most once per POLL_SECONDS)."""
        if self.path is None or time.monotonic() < self._next_poll:
            return
        self._next_poll = time.monotonic() + self.POLL_SECONDS
        stamp = self._file_stamp()
        if stamp is None or stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            config, _profile = load_config_file(self.path, self.argv.profile)
            values = {
                name: option_value(OPTIONS_BY_NAME[name], config)
                for name in LIVE_OPTIONS
                if name not in self.argv.cli_options
            }
        except (ValueError, TypeError) as exc:
            announce(f"Config changed but could not be applied: {exc}")
            return
        changed = [name for name, value in values.items() if getattr(self.argv, name) != value]
        if not changed:
            return
        for name in changed:
            setattr(self.argv, name, values[name])
        announce(f"Config changed: applying {', '.join(changed)}")
        self._apply_overlay()
        if "background_mode" in changed:
            self.background.set_mode(self.argv.background_mode)
        if "background_videos" in changed or "background_video" in changed:
            self._switch_background()

    def _switch_background(self) -> None:
        sources = tuple(background_sources(self.argv))
        if not sources or sources == self._sources or sources == self._preparing:
            return
        self._preparing = sources

        def prepare() -> None:
            try:
                playlist = prepare_backgrounds(self.argv, sources)
            except (OSError, ValueError, subprocess.CalledProcessError) as exc:
                announce(f"Background videos {', '.join(sources)} not usable: {exc}")
                return
            finally:
                if self._preparing == sources:
                    self._preparing = None
            if tuple(background_sources(self.argv)) != sources:
                return  # changed again meanwhile
            self._sources = sources
            announce(f"Background videos ready: {', '.join(sources)}")
            self.background.set_playlist(playlist)

        threading.Thread(target=prepare, name="background-prepare", daemon=True).start()


class ResumeState:
    """The current track and position, saved every few seconds, so a restarted radio carries on with it.

    When the whole radio process restarts (crash, out-of-memory kill, deploy,
    `radiofull-headless.sh restart`), it would otherwise start a new random
    track: listeners hear the track cut in the middle. Instead it resumes the
    same track RESUME_BACKOFF_SECONDS before the last position sent (the audio
    still inside the dead encoder, and downstream, never reached listeners).

    Not used when the state is older than RESUME_MAX_AGE_SECONDS (the radio was
    off), nor after RESUME_MAX_ATTEMPTS restarts at the same place (a track
    that crashes the radio must not crash it forever).
    """

    SAVE_SECONDS = 5.0
    RESUME_MAX_AGE_SECONDS = 15 * 60
    RESUME_BACKOFF_SECONDS = 8.0
    RESUME_MAX_ATTEMPTS = 3
    PROGRESS_RESET_SECONDS = 60.0  # played this far past the resume point: it worked, reset the attempts

    def __init__(self, path: Path, log: Callable[[str], None]) -> None:
        self.path = path
        self.log = log
        self._next_save = 0.0
        self._resumed: Optional[Tuple[Path, float]] = None  # what load() resumed
        self._attempts = 0

    def load(self) -> Optional[Tuple[Path, float]]:
        """(track, seconds into it) to resume with, or None."""
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            track, position = Path(state["track"]), float(state["position"])
            saved, attempts = float(state["saved"]), int(state.get("attempts", 0))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        age = time.time() - saved
        if not 0 <= age <= self.RESUME_MAX_AGE_SECONDS or not track.is_file():
            return None
        if attempts >= self.RESUME_MAX_ATTEMPTS:
            self.log(warning("resume-skipped", f"{track.name} was resumed {attempts} times without playing on: "
                             "starting a new track instead"))
            return None
        start = max(0.0, position - self.RESUME_BACKOFF_SECONDS)
        self._resumed, self._attempts = (track, start), attempts + 1
        self._write(track, start, self._attempts)
        return track, start

    def maybe_save(self, feeder: AudioFeeder, force: bool = False) -> None:
        """Save where `feeder` is (at most once per SAVE_SECONDS unless `force`)."""
        now = time.monotonic()
        track = feeder.current_track
        if track is None or (not force and now < self._next_save):
            return
        self._next_save = now + self.SAVE_SECONDS
        position = feeder.track_frames_written / PCM_SAMPLE_RATE
        if self._resumed is not None and (track != self._resumed[0]
                                          or position > self._resumed[1] + self.PROGRESS_RESET_SECONDS):
            self._resumed, self._attempts = None, 0
        self._write(track, position, self._attempts)

    def _write(self, track: Path, position: float, attempts: int) -> None:
        state = {"track": str(track), "position": round(position, 2), "saved": time.time(), "attempts": attempts}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(state), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            self.log(f"Could not save the resume state: {exc}")


FREEZE_WARN_SECONDS = 2.0  # no new frame for this long is reported as a freeze
SLOW_WINDOW_SECONDS = 10.0
SLOW_RATIO = 0.95  # below this share of the frame rate over SLOW_WINDOW_SECONDS, the stream falls behind
SLOW_GRACE_SECONDS = 30.0  # an encoder warms up below real time for a few seconds after it starts


class ProgressWatchdog:
    """Reads FFmpeg's -progress output: time since the last new frame, output time, and incidents.

    incidents() reports freezes (no new frame for FREEZE_WARN_SECONDS, then
    their total length once frames flow again) and, given the expected `fps`,
    stretches where the encoder runs slower than real time.
    """

    def __init__(self, process: subprocess.Popen, fps: Optional[float] = None) -> None:
        self.last_frame = -1
        self.last_change = time.monotonic()
        self.out_seconds = 0.0  # media time written so far
        self.fps = fps
        self.drift = health.DriftMonitor()
        self._history: "deque[Tuple[float, int]]" = deque()  # (monotonic, frame) per progress report
        self._first_frame_at: Optional[float] = None
        self._frozen_since: Optional[float] = None
        self._slow_since: Optional[float] = None
        self._slowest = 0.0
        threading.Thread(target=self._read, args=(process,), name="progress", daemon=True).start()

    def _read(self, process: subprocess.Popen) -> None:
        for line in process.stdout:
            if line.startswith(b"frame="):
                try:
                    frame = int(line[6:])
                except ValueError:
                    continue
                now = time.monotonic()
                if frame > self.last_frame:
                    self.last_frame = frame
                    self.last_change = now
                    if self._first_frame_at is None and frame > 0:
                        self._first_frame_at = now
                self._history.append((now, frame))
                while self._history and self._history[0][0] < now - SLOW_WINDOW_SECONDS:
                    self._history.popleft()
            elif line.startswith(b"out_time_us="):
                try:
                    self.out_seconds = int(line[12:]) / 1_000_000
                except ValueError:
                    pass  # N/A before the first packet

    @property
    def started(self) -> bool:
        return self.last_frame > 0

    def seconds_since_progress(self) -> float:
        return time.monotonic() - self.last_change

    def incidents(self) -> List[Tuple[str, str]]:
        """(kind, message) for each freeze, slow stretch or drift from real time that began or ended since the last call."""
        found = []
        if not self.started:
            return found
        stalled = self.seconds_since_progress()
        if self._frozen_since is None and stalled > FREEZE_WARN_SECONDS:
            self._frozen_since = self.last_change
            found.append(("freeze", f"no new video frame for {stalled:.1f}s (frame {self.last_frame})"))
        elif self._frozen_since is not None and stalled <= FREEZE_WARN_SECONDS:
            found.append(("freeze-end", f"frames flow again after a {self.last_change - self._frozen_since:.1f}s freeze"))
            self._frozen_since = None
            self._history.clear()  # the freeze must not also count as a slow stretch
        warmed_up = self._first_frame_at is not None and time.monotonic() - self._first_frame_at > SLOW_GRACE_SECONDS
        if self.fps and warmed_up and self._frozen_since is None and len(self._history) >= 2:
            (first_time, first_frame), (last_time, last_frame) = self._history[0], self._history[-1]
            if last_time - first_time >= SLOW_WINDOW_SECONDS * 0.8:
                rate = (last_frame - first_frame) / (last_time - first_time)
                if rate < self.fps * SLOW_RATIO:
                    if self._slow_since is None:
                        self._slow_since, self._slowest = first_time, rate
                        found.append(("slow", f"{rate:.1f} fps over the last {last_time - first_time:.0f}s "
                                      f"({100 * rate / self.fps:.0f}% of real time): falling behind"))
                    self._slowest = min(self._slowest, rate)
                elif self._slow_since is not None:
                    found.append(("slow-end", f"back to real time after {last_time - self._slow_since:.0f}s "
                                  f"(lowest {self._slowest:.1f} of {self.fps:g} fps)"))
                    self._slow_since = None
        if self.out_seconds > 0:
            found += self.drift.update(self.out_seconds)
        return found


STARTUP_GRACE_SECONDS = 30.0


def publishes_locally(url: str) -> bool:
    """True for the local MediaMTX (the switcher setup), whose /live the switcher re-times."""
    host = urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


def output_catch_up(args) -> Callable[[], float]:
    """Seconds the switcher will skip in the next silence between two tracks (see AudioFeeder `catch_up`)."""
    if not publishes_locally(args.rtmp_url) or not getattr(args, "drift_resync", None):
        return lambda: 0.0  # no switcher, or catching up is off

    def catch_up() -> float:
        lag = health.read_output_lag(args.cache_dir)
        return lag if lag >= CATCH_UP_MIN_SECONDS else 0.0  # what flv.retime catches up

    return catch_up


def drift_resync_reason(watchdog: ProgressWatchdog, limit: Optional[float]) -> Optional[str]:
    """Why the encoder must restart to get back in step with real time, or None.

    A new encoder starts its timestamps afresh, and the switcher's retime then
    puts the outgoing stream back on the wall clock. The audio still queued in
    the old encoder is replayed (see run_cycle), so listeners lose nothing.
    """
    behind = -watchdog.drift.drift
    if not limit or behind <= limit:
        return None
    return (f"stream time {behind:.0f}s behind real time (the machine could not keep up); restarting the "
            "encoder to resync, as viewers joining now would start on a stale point")


def exit_hint(returncode: Optional[int], watchdog: ProgressWatchdog) -> str:
    """Likely cause of an encoder exit, for the log ('' when there is nothing useful to add)."""
    if returncode == -signal.SIGSEGV and not watchdog.started:
        # FFmpeg 6.1 segfaults when an RTMP server closes the connection after
        # the publish command, which is how Restream & co refuse a stream key.
        return (" (crashed before the first frame: the destination most likely refused the connection; "
                "check the stream key and that nothing else is publishing with it)")
    return ""


def run_cycle(feeder: AudioFeeder, overlay: OverlayFeed, live: LiveConfig, argv,
              resume: Optional[ResumeState] = None) -> bool:
    """Run one encoder process. Returns True when every track has been played."""
    announce("Starting FFmpeg stream")
    process, background_fd, overlay_fds = start_encoder(argv.rtmp_url, argv.output_format, argv)
    watchdog = ProgressWatchdog(process, argv.video_fps)
    written_at_start = feeder.frames_written
    failure: Optional[BaseException] = None

    started: "queue.Queue[Path]" = queue.Queue()
    stop = threading.Event()
    finished = [False]

    def feed_audio() -> None:
        try:
            finished[0] = feeder.feed(process.stdin, started.put, stop)
        except (BrokenPipeError, ValueError, OSError):
            pass  # encoder went away; the main loop reports it
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, ValueError, OSError):
                pass

    def feed_overlay() -> None:
        try:
            overlay.stream(*overlay_fds, stop)
        except (BrokenPipeError, ValueError, OSError):
            pass

    def feed_background() -> None:
        try:
            live.background.stream(background_fd, stop)
        except (BrokenPipeError, ValueError, OSError) as exc:
            if not stop.is_set() and not isinstance(exc, BrokenPipeError):
                announce(str(exc))

    threads = [
        threading.Thread(target=feed_audio, name="audio-feed", daemon=True),
        threading.Thread(target=feed_overlay, name="overlay-feed", daemon=True),
        threading.Thread(target=feed_background, name="background-feed", daemon=True),
    ]
    for thread in threads:
        thread.start()
    audio_thread = threads[0]

    through_switcher = publishes_locally(argv.rtmp_url)

    def check_health() -> None:
        limit = argv.stall_timeout if watchdog.started else argv.stall_timeout + STARTUP_GRACE_SECONDS
        if watchdog.seconds_since_progress() > limit:
            raise RuntimeError(f"No video frame output for {watchdog.seconds_since_progress():.0f}s (connection stalled?)")
        # Through the switcher (local MediaMTX), a restart would not help: /live stays continuous, and the
        # switcher's output catches up with real time itself (flv.retime). Only a direct publish restarts.
        resync = None if through_switcher else getattr(argv, "drift_resync", None)
        reason = drift_resync_reason(watchdog, resync)
        if reason:
            raise RuntimeError(reason)

    try:
        while process.poll() is None:
            for kind, message in watchdog.incidents():
                if kind.startswith("drift") and through_switcher:
                    continue  # the switcher catches up with real time, and reports what viewers get (output-drift)
                announce(warning(f"radio-{kind}", message))
            check_health()
            live.poll()
            if resume is not None:
                resume.maybe_save(feeder)
            try:
                track = started.get(timeout=0.5)
            except queue.Empty:
                if not audio_thread.is_alive() and finished[0]:
                    # Audio is over; the looping video would keep the encoder going.
                    time.sleep(1.0)
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=10)
                    return True
                continue
            fields = overlay.track_started(track)  # metadata/cover usually prefetched already
            live.background.track_changed(track)
            # The time lets a viewer's experience be matched against the log (it runs a few seconds
            # ahead of what is broadcast: the encoder's queues).
            announce(f"Now playing: {fields['center']} ({time.strftime('%Y-%m-%d %H:%M:%S')})")
        raise RuntimeError(f"FFmpeg exited with code {process.returncode}{exit_hint(process.returncode, watchdog)}")
    except Exception as exc:
        failure = exc
        raise
    finally:
        stop.set()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        for thread in threads:
            thread.join(timeout=5)
        if failure is not None:
            # Audio sent to the dead encoder but never streamed out: send it again to the next one.
            sent = (feeder.frames_written - written_at_start) / PCM_SAMPLE_RATE
            queued = max(0.0, sent - watchdog.out_seconds)
            replayed = 0.0 if audio_thread.is_alive() else feeder.rewind(queued + REPLAY_MARGIN_SECONDS)
            announce(warning("radio-restart", f"{failure}. {describe_audio_loss(feeder, queued, replayed)}"))
            failure.reported = True


# Extra audio replayed after a restart: what the encoder had encoded but not yet
# sent is not in its output time. A fraction of a second heard twice beats a skip.
REPLAY_MARGIN_SECONDS = 0.2


def describe_audio_loss(feeder: AudioFeeder, queued: float, replayed: float) -> str:
    """What listeners get after an encoder died with `queued` seconds of audio inside it, `replayed` of which is sent again."""
    track = feeder.current_track
    if track is None or queued < 0.2:
        return "No audio was waiting in the encoder."
    resume = clock(feeder.track_frames_written / PCM_SAMPLE_RATE)
    lost = queued - replayed
    if lost < 0.2:
        return f"{queued:.1f}s of audio still in the encoder is played again: nothing skipped, {track.name} resumes at {resume}."
    return (f"~{lost:.1f}s of audio lost ({replayed:.1f}s of the {queued:.1f}s in the encoder could be replayed): "
            f"{track.name} resumes at {resume}.")


def handle_shutdown(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    args = parse_args()
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    feeder: Optional[AudioFeeder] = None
    overlay: Optional[OverlayFeed] = None
    resume_state: Optional[ResumeState] = None
    try:
        ensure_dependencies()
        health.start()
        if args.profile:
            announce(f"Using profile: {args.profile}")
        overlay = OverlayFeed(overlay_fps(args), announce)
        live = LiveConfig(args, overlay)

        resume_state = ResumeState(Path(args.cache_dir).expanduser() / "resume.json", announce)
        normalizer = None
        if args.loudness_normalize:
            normalizer = LoudnessNormalizer(
                Path(args.cache_dir).expanduser() / "loudness.json",
                args.loudness_target,
                args.loudness_max_gain,
                announce,
            )
        def prepare_upcoming(track: Path) -> None:
            if normalizer:
                normalizer.prioritize(track)
            overlay.upcoming(track)

        if uses_bucket(args):
            # Remote library: only the previous/current/next files are on disk, so
            # there is no whole-library loudness scan; each track is measured
            # (and its metadata read) once its download has completed.
            preloader = preloader_from_args(args, announce)
            preloader.initial_listing()
            tracks = preloader.tracks_forever()
            prepare = preloader.wait_ready
            resume_from = resume_state.load()
            if resume_from and not preloader.adopt(resume_from[0]):
                resume_from = None

            def on_upcoming(track: Path) -> None:
                preloader.when_ready(track, lambda: prepare_upcoming(track))
        else:
            tracks = shuffled_forever(Path(args.music_dir), normalizer.scan_library if normalizer else lambda _tracks: None)
            prepare = lambda _track: True  # noqa: E731
            on_upcoming = prepare_upcoming
            resume_from = resume_state.load()
            music_dir = Path(args.music_dir).expanduser().resolve()
            if resume_from and music_dir not in resume_from[0].resolve().parents:
                resume_from = None  # the music folder changed meanwhile

        if resume_from:
            announce(f"Resuming {resume_from[0].name} at {clock(resume_from[1])} (the radio was restarted)")
            tracks = itertools.chain([resume_from[0]], tracks)

        feeder = AudioFeeder(
            tracks,
            float(args.track_fade_seconds),
            announce,
            gain_for=normalizer.gain_db if normalizer else (lambda _track, _may_block: 0.0),
            on_upcoming=on_upcoming,
            prepare=prepare,
            start_seconds=resume_from[1] if resume_from else 0.0,
            fade_out_seconds=float(args.track_fade_out_seconds),
            gap_seconds=float(args.track_gap_seconds),
            catch_up=output_catch_up(args),
        )

        # Everything allocated so far lives as long as the process: keep it out of
        # the garbage collector's scans, and collect less often, so that the
        # collector does not pause the feeder threads while streaming.
        gc.collect()
        gc.freeze()
        gc.set_threshold(10_000, 20, 20)

        while True:
            try:
                # The feeder keeps its place, so a restarted encoder resumes the same track.
                if run_cycle(feeder, overlay, live, args, resume_state):
                    break
            except KeyboardInterrupt:
                announce("Shutting down cleanly.")
                break
            except Exception as exc:
                if not getattr(exc, "reported", False):
                    announce(warning("radio-restart", str(exc)))
                announce(f"Restarting the radio encoder in {args.restart_delay}s")
                time.sleep(float(args.restart_delay))
    except KeyboardInterrupt:
        announce("Shutting down cleanly.")
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if feeder is not None:
            if resume_state is not None:
                resume_state.maybe_save(feeder, force=True)  # a deliberate restart carries on too
            feeder.close()
        if overlay is not None:
            overlay.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
