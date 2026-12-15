"""Playlist stream (config "mode": "playlist"): video files played one after the other, as they are.

No overlay, no background, no music library: each video, with its own sound,
goes out as it is, shuffled (each file once per pass), from `video_dir` or a
bucket (only the previous, current and next files on disk).

The video is encoded once. A reader per file decodes it and brings it to the
stream's size, frame rate and audio format, then writes raw frames and samples
straight into the pipes of one long-running encoder, which sends the stream
to its destination; Python never copies the frames:

    file 1 --reader--+
    file 2 --reader--+--> raw video + audio pipes --> encoder --> destination
    file 3 --reader--+                                 (or /out --> one copy per destination)

Each reader writes exactly the frames and samples of its file's length (the
picture is held or the sound padded where one ends first), so sound and
picture stay in sync across any number of files. Files of any size, frame
rate or codec FFmpeg can read can be mixed.

    python3 -m livestream.playlist --config config.NAME.json
    python3 -m livestream.playlist --config config.NAME.json --prepare-offline-clip
"""

import argparse
import fcntl
import json
import os
import random
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

from . import health
from .config import output_targets, parse_args, uses_bucket
from .constants import SUPPORTED_VIDEO_EXTENSIONS
from .ffmpeg import _encoder_args, output_format_for
from .health import warning
from .instance import OUT_PATH, Instance
from .runner import STARTUP_GRACE_SECONDS, ProgressWatchdog, ensure_dependencies, exit_hint
from .switcher import Forwarder, describe_target, get_path, is_ready

AUDIO_RATE = 48000
POLL_SECONDS = 0.5
VIDEO_QUEUE_SECONDS = 1.0  # raw frames the encoder may hold ahead (~3 MB each at 1080p): covers a reader's startup
AUDIO_QUEUE_SIZE = 256
PIPE_SIZE = 1 << 20  # Linux default maximum for an unprivileged process
RESUME_SAVE_SECONDS = 5.0
RESUME_MAX_AGE_SECONDS = 15 * 60  # older than this: start a new shuffled pass instead
RESUME_REWIND_SECONDS = 3.0
MAX_QUICK_FAILURES = 5  # files failing in a row before waiting a little (a broken folder must not spin)


def announce(msg: str) -> None:
    print(f"[playlist] {msg}", flush=True)


def clock(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}" if seconds >= 3600 \
        else f"{seconds // 60}:{seconds % 60:02d}"


# ------------------------------------------------------------------ files


def find_videos(video_dir: Path) -> List[Path]:
    videos = sorted(path for path in video_dir.expanduser().rglob("*")
                    if path.is_file() and path.suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS)
    if not videos:
        raise FileNotFoundError(f"No video files in {video_dir} ({', '.join(sorted(SUPPORTED_VIDEO_EXTENSIONS))})")
    return videos


def videos_forever(video_dir: Path) -> Iterator[Path]:
    """Shuffled, each file once per pass; the folder is scanned again before each pass."""
    while True:
        videos = find_videos(video_dir)
        random.shuffle(videos)
        announce(f"Shuffled {len(videos)} video(s) from {video_dir}")
        yield from videos


@dataclass
class Probe:
    duration: float
    has_audio: bool


def probe(path: Path) -> Optional[Probe]:
    """Length and audio presence of a file, or None when FFmpeg cannot play it."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        info = json.loads(result.stdout or "{}")
        duration = float(info.get("format", {}).get("duration") or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    kinds = {stream.get("codec_type") for stream in info.get("streams", [])}
    if "video" not in kinds or duration <= 0:
        return None
    return Probe(duration, "audio" in kinds)


# ------------------------------------------------------------------ commands


def frame_count(seconds: float, fps: float) -> int:
    return max(1, round(seconds * fps))


def build_reader_command(path: Path, start: float, frames: int, has_audio: bool, settings,
                         video_fd: int, audio_fd: int) -> List[str]:
    """Decode one file from `start` into exactly `frames` raw frames and the matching samples."""
    width, height = settings.video_size.split("x")
    fps = float(settings.video_fps)
    samples = round(frames * AUDIO_RATE / fps)
    video = (
        f"[0:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g},format=yuv420p,"
        # Exactly `frames`: the last picture is held if the video ends before the sound.
        f"tpad=stop=-1:stop_mode=clone,trim=end_frame={frames}[v]"
    )
    audio_in = "[0:a:0]" if has_audio else "[1:a]"
    audio = (
        f"{audio_in}aresample={AUDIO_RATE},aformat=sample_fmts=flt:channel_layouts=stereo,"
        # Exactly the samples of `frames`: silence is added if the sound ends first.
        f"apad,atrim=end_sample={samples}[a]"
    )
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        *(["-ss", f"{start:.3f}"] if start > 0 else []),
        "-i", str(path),
        *([] if has_audio else ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]),
        "-filter_complex", f"{video};{audio}",
        "-map", "[v]", "-f", "rawvideo", "-pix_fmt", "yuv420p", f"pipe:{video_fd}",
        "-map", "[a]", "-f", "f32le", "-ar", str(AUDIO_RATE), "-ac", "2", f"pipe:{audio_fd}",
    ]


def build_encoder_command(video_fd: int, audio_fd: int, url: str, settings) -> List[str]:
    fps = f"{settings.video_fps:g}"
    output_format = output_format_for(url)
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        # Machine-readable progress on stdout, read by the stall watchdog and the play position.
        "-progress", "pipe:1", "-stats_period", "1",
        # Raw inputs are fully described here: no stream analysis. Analysing the video
        # pipe (up to 5 s of frames) before reading the audio one would deadlock with
        # a reader blocked on the full audio pipe.
        "-analyzeduration", "0", "-probesize", "32",
        "-thread_queue_size", str(max(8, round(VIDEO_QUEUE_SECONDS * settings.video_fps))),
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", settings.video_size, "-framerate", fps,
        "-i", f"pipe:{video_fd}",
        "-analyzeduration", "0", "-probesize", "32",
        "-thread_queue_size", str(AUDIO_QUEUE_SIZE),
        "-f", "f32le", "-ar", str(AUDIO_RATE), "-ac", "2",
        "-i", f"pipe:{audio_fd}",
        "-map", "0:v", "-map", "1:a",
        # The readers run ahead, held back by the pipes: send at wall-clock speed.
        "-vf", "realtime", "-af", "arealtime",
        *_encoder_args(url, output_format, settings),
        "-f", output_format, url,
    ]


def build_offline_clip_command(output: Path, fps: float, size: str, seconds: float = 10.0) -> List[str]:
    """Black, silent clip for MediaMTX's always-available path (a playlist has no background to show)."""
    from .ffmpeg import SWITCH_AUDIO_CHANNELS, SWITCH_AUDIO_RATE

    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s={size}:r={fps:g}:d={seconds:g}",
        "-f", "lavfi", "-i", f"anullsrc=r={SWITCH_AUDIO_RATE}:cl=stereo",
        "-t", f"{seconds:g}", "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p", "-g", f"{2 * fps:g}",
        "-c:a", "aac", "-ar", str(SWITCH_AUDIO_RATE), "-ac", str(SWITCH_AUDIO_CHANNELS),
        "-movflags", "+faststart", str(output),
    ]


def prepare_offline_clip(args) -> Path:
    instance = Instance.of(args)
    instance.write_mediamtx_config()
    clip = instance.offline_clip
    stamp = clip.with_name(clip.name + ".source")
    source = f"black|{args.video_size}|{args.video_fps:g}"
    if clip.exists() and stamp.exists() and stamp.read_text(encoding="utf-8") == source:
        return clip
    clip.parent.mkdir(parents=True, exist_ok=True)
    announce(f"Building offline clip {clip}")
    partial = clip.with_suffix(".partial.mp4")
    subprocess.run(build_offline_clip_command(partial, args.video_fps, args.video_size), check=True)
    partial.replace(clip)
    stamp.write_text(source, encoding="utf-8")
    return clip


# ------------------------------------------------------------------ resume


class ResumeFile:
    """Where the playlist was: after a restart it carries on with that file, a few seconds back."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.saved_at = 0.0

    def load(self) -> Optional[Tuple[Path, float]]:
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
            video, position, saved = Path(state["video"]), float(state["position"]), float(state["saved"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if time.time() - saved > RESUME_MAX_AGE_SECONDS or not video.is_file():
            return None
        return video, max(0.0, position - RESUME_REWIND_SECONDS)

    def save(self, video: Path, position: float, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.saved_at < RESUME_SAVE_SECONDS:
            return
        self.saved_at = now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.path.with_suffix(".tmp")
            partial.write_text(json.dumps({"video": str(video), "position": position, "saved": time.time()}),
                               encoding="utf-8")
            partial.replace(self.path)
        except OSError as exc:
            announce(f"Could not save the resume point: {exc}")


# ------------------------------------------------------------------ player


@dataclass
class Segment:
    """One file as seen by the encoder: it starts at encoder frame `start_frame`, `offset` seconds into the file."""
    path: Path
    offset: float
    start_frame: int
    frames: int


@dataclass
class Run:
    """One encoder and the readers feeding it; replaced as a whole when the encoder stops."""
    encoder: subprocess.Popen
    watchdog: ProgressWatchdog
    video_w: int
    audio_w: int
    segments: List[Segment] = field(default_factory=list)
    reader: Optional[subprocess.Popen] = None
    stop: threading.Event = field(default_factory=threading.Event)
    broken: Optional[str] = None  # why the readers stopped feeding (a reader failed)
    thread: Optional[threading.Thread] = None


class Player:
    def __init__(self, args, videos: Iterator[Path], wait_ready, resume: ResumeFile, url: str) -> None:
        self.args = args
        self.fps = float(args.video_fps)
        self.videos = videos
        self.wait_ready = wait_ready  # bucket: blocks until the file is on disk; False if its download failed
        self.resume = resume
        self.url = url
        self.next_item: Optional[Tuple[Path, float]] = None  # what the next run starts with
        self.upcoming: Optional[Path] = None  # pulled ahead, so a bucket download starts early
        self.run: Optional[Run] = None
        self.retry_at = 0.0
        self.failures = 0
        self.last_drawn: Optional[Path] = None

    # -- the file order -------------------------------------------------------
    def _draw(self) -> Path:
        """The next file of the shuffle, never the one just drawn (unless it is the only one)."""
        path = next(self.videos)
        if path == self.last_drawn:
            path = next(self.videos)  # a new pass can begin with the file the previous one ended with
        self.last_drawn = path
        return path

    def _next(self) -> Tuple[Path, float]:
        if self.next_item is not None:
            item, self.next_item = self.next_item, None
            return item
        if self.upcoming is not None:
            path, self.upcoming = self.upcoming, None
            return path, 0.0
        return self._draw(), 0.0

    def _pull_upcoming(self) -> None:
        if self.upcoming is None and self.next_item is None:
            self.upcoming = self._draw()

    # -- one run ----------------------------------------------------------------
    def start(self) -> None:
        video_r, video_w = os.pipe()
        audio_r, audio_w = os.pipe()
        for fd in (video_r, audio_r):
            try:
                fcntl.fcntl(fd, 1031, PIPE_SIZE)  # F_SETPIPE_SZ: fewer wake-ups per raw frame
            except OSError:
                pass
        announce(f"Starting encoder -> {describe_target(self.url)}")
        encoder = subprocess.Popen(
            build_encoder_command(video_r, audio_r, self.url, self.args),
            pass_fds=(video_r, audio_r), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )
        os.close(video_r)
        os.close(audio_r)
        run = Run(encoder, ProgressWatchdog(encoder, self.fps), video_w, audio_w)
        run.thread = threading.Thread(target=self._feed, args=(run,), name="playlist-feed", daemon=True)
        self.run = run
        run.thread.start()

    def _feed(self, run: Run) -> None:
        """Play files into the run's pipes, one reader at a time, until the run stops."""
        written = 0  # frames written to the encoder so far
        quick_failures = 0
        while not run.stop.is_set():
            path, start = self._next()
            if not self.wait_ready(path):
                announce(warning("playlist-skip", f"{path.name}: download failed; skipping it"))
                continue
            info = probe(path)
            if info is None or info.duration - start < 1.0:
                if info is None:
                    announce(warning("playlist-skip", f"{path.name}: not a playable video; skipping it"))
                    quick_failures += 1
                    if quick_failures >= MAX_QUICK_FAILURES:
                        run.stop.wait(10.0)
                        quick_failures = 0
                continue
            if run.stop.is_set():
                # Stopped while waiting (download, probe): this file opens the next run.
                if self.next_item is None:
                    self.next_item = (path, start)
                return
            frames = frame_count(info.duration - start, self.fps)
            segment = Segment(path, start, written, frames)
            run.segments.append(segment)
            announce(f"Playing {path.name} ({clock(info.duration)}"
                     f"{f', from {clock(start)}' if start else ''})")
            try:
                reader = subprocess.Popen(
                    build_reader_command(path, start, frames, info.has_audio, self.args, run.video_w, run.audio_w),
                    pass_fds=(run.video_w, run.audio_w), stdin=subprocess.DEVNULL,
                )
            except OSError as exc:  # the run was stopped meanwhile (pipes closed)
                if self.next_item is None:
                    self.next_item = (path, start)
                if not run.stop.is_set():
                    run.broken = f"could not start the reader for {path.name}: {exc}"
                return
            run.reader = reader
            try:
                self._pull_upcoming()  # the bucket starts downloading the next file now
            except Exception as exc:  # an empty folder now: reported when the next file is needed
                announce(f"Next video not available yet: {exc}")
            code = reader.wait()
            run.reader = None
            if run.stop.is_set():
                return
            if code != 0:
                # A half-written raw frame would shift every following one: start a clean encoder.
                run.broken = f"{path.name} could not be played to the end (reader exit code {code}); skipping it"
                return
            written += frames
            quick_failures = 0

    def position(self) -> Optional[Tuple[Path, float]]:
        """The file on screen and how far into it, from the encoder's frame count."""
        run = self.run
        if run is None or not run.segments:
            return None
        frame = max(0, run.watchdog.last_frame)
        current = run.segments[0]
        for segment in run.segments:
            if segment.start_frame <= frame:
                current = segment
        played = min(frame - current.start_frame, current.frames)
        return current.path, current.offset + played / self.fps

    def stop_run(self) -> None:
        run, self.run = self.run, None
        if run is None:
            return
        run.stop.set()
        # The reader first, killed outright: blocked writing one pipe while the
        # exiting encoder waits on the other, neither would ever finish. What it
        # had not written yet is not needed any more.
        reader = run.reader
        if reader is not None and reader.poll() is None:
            reader.kill()
            reader.wait(timeout=10)
        # Then the encoder sees the end of its input and closes its connection cleanly.
        for fd in (run.video_w, run.audio_w):
            try:
                os.close(fd)
            except OSError:
                pass
        if run.encoder.poll() is None:
            run.encoder.terminate()
            try:
                run.encoder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                run.encoder.kill()
                run.encoder.wait(timeout=10)
        if run.thread is not None:
            run.thread.join(timeout=10)

    def check(self, now: float) -> None:
        run = self.run
        if run is None:
            if now >= self.retry_at:
                self.start()
            return
        reason = None
        skip_current = False
        if run.broken:
            reason, skip_current = run.broken, True
        elif run.encoder.poll() is not None:
            reason = f"encoder exited with code {run.encoder.poll()}{exit_hint(run.encoder.poll(), run.watchdog)}"
        else:
            limit = self.args.stall_timeout + (0 if run.watchdog.started else STARTUP_GRACE_SECONDS)
            if run.watchdog.seconds_since_progress() > limit:
                reason = (f"no output frame for {run.watchdog.seconds_since_progress():.0f}s "
                          "(destination blocked, a slow download or CPU starved)")
        if reason is None:
            for kind, message in run.watchdog.incidents():
                announce(warning(f"playlist-{kind}", message))
            spot = self.position()
            if spot:
                self.resume.save(*spot)
            if run.watchdog.started:
                self.failures = 0
            return

        spot = self.position()
        self.stop_run()
        if spot and not skip_current:
            self.next_item = (spot[0], max(0.0, spot[1] - 1.0))  # carry on where the viewers were
        self.failures += 1
        delay = min(60.0, float(self.args.restart_delay) * 2 ** min(self.failures - 1, 5))
        announce(warning("playlist-restart", f"{reason}; restarting in {delay:.0f}s"))
        self.retry_at = now + delay

    def save_position(self) -> None:
        spot = self.position()
        if spot:
            self.resume.save(*spot, force=True)


# ------------------------------------------------------------------ main


def video_source(args) -> Tuple[Iterator[Path], object, Optional[Path]]:
    """(video iterator, wait_ready, folder that a resumed file must be in, or None for a bucket)."""
    if uses_bucket(args):
        from .r2 import preloader_from_args

        preloader = preloader_from_args(args, announce)
        preloader.initial_listing()
        return preloader.tracks_forever(), preloader, None
    video_dir = Path(args.video_dir).expanduser()
    find_videos(video_dir)  # fail now, clearly, on an empty folder
    return videos_forever(video_dir), None, video_dir.resolve()


def run(args) -> None:
    instance = Instance.of(args)
    targets = output_targets(args)
    forwarders: List[Forwarder] = []
    if len(targets) == 1:
        url = targets[0]
    else:
        url = instance.rtmp_url(OUT_PATH)  # encode once onto /out; one copy per destination
        forwarders = [Forwarder(number, target, args, instance, announce) for number, target in enumerate(targets, 1)]

    videos, preloader, video_dir = video_source(args)
    resume = ResumeFile(Path(args.cache_dir).expanduser() / "playlist-resume.json")
    player = Player(args, videos, preloader.wait_ready if preloader else (lambda path: path.is_file()), resume, url)
    resumed = resume.load()
    if resumed and preloader is not None and not preloader.adopt(resumed[0]):
        resumed = None
    if resumed and video_dir is not None and video_dir not in resumed[0].resolve().parents:
        resumed = None  # the folder changed meanwhile
    if resumed:
        announce(f"Resuming {resumed[0].name} at {clock(resumed[1])} (the stream was restarted)")
        player.next_item = resumed
        player.last_drawn = resumed[0]

    announce(f"Started (instance {instance.label}); {len(targets)} destination(s): "
             f"{', '.join(describe_target(target) for target in targets)}.")
    out_ready = False
    try:
        while True:
            now = time.monotonic()
            player.check(now)
            if forwarders:
                try:
                    out_ready = is_ready(get_path(instance, OUT_PATH))
                except (OSError, ValueError):
                    out_ready = False  # MediaMTX unreachable: the copies wait
                for forwarder in forwarders:
                    forwarder.check(now, out_ready)
            time.sleep(POLL_SECONDS)
    finally:
        player.save_position()
        for forwarder in forwarders:
            forwarder.stop()
        player.stop_run()
        if preloader is not None:
            preloader.close()


def handle_shutdown(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    extra = argparse.ArgumentParser(add_help=False)
    extra.add_argument("--prepare-offline-clip", action="store_true",
                       help="Only build the black offline clip MediaMTX needs (and its config), then exit")
    options, rest = extra.parse_known_args()
    args = parse_args(rest)
    if args.mode != "playlist":
        print('ERROR: this config is not a playlist (set "mode": "playlist")', file=sys.stderr)
        return 1
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)
    try:
        ensure_dependencies()
        prepare_offline_clip(args)
        if options.prepare_offline_clip:
            return 0
        health.start()
        run(args)
    except KeyboardInterrupt:
        announce("Shutting down cleanly.")
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
