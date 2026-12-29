import os
import shutil
from pathlib import Path
from typing import List, Optional

from .overlay import CANVAS_H, COUNTDOWN_H, COUNTDOWN_W, COUNTDOWN_Y, PANEL_W, PANEL_X, TITLE_H, TITLE_W


# Raw PCM format exchanged between track decoders, the Python mixer and the encoder.
PCM_FORMAT = "f32le"
PCM_SAMPLE_RATE = 48000
PCM_CHANNELS = 2

# Packets FFmpeg may queue per piped input. The Python writers are unpaced and
# the encoder throttles itself with realtime filters, so these queues always fill
# (FFmpeg logs "Thread message queue blocking" once per input; that is expected).
# Larger queues let encoding ride out short stalls on the Python side
# (GC, prerendering, disk) at the cost of overlay latency and memory:
# 2 s of overlay frames is ~200 MB across the three overlay inputs at 30 fps
# (overlay_fps lowers both the memory and the piping);
# 256 PCM packets (1024 samples each) is ~5 s of audio.
OVERLAY_QUEUE_SECONDS = 2.0
AUDIO_QUEUE_SIZE = 256
# How late the realtime filters may run and still catch up afterwards (encoding
# faster than real time until back on the wall clock). FFmpeg's default, 2 s,
# instead takes any longer stall (disk, CPU steal, a Python pause) as the new
# normal ("time discontinuity detected ... resetting"): each one then stayed in
# the stream for good, which put it ever further behind real time, while the CPU was mostly idle.
REALTIME_LIMIT_SECONDS = 60.0
# The background is 3 MB per raw frame: 16 frames is ~0.5 s at 30 fps and ~50 MB.
BACKGROUND_QUEUE_SIZE = 16


def overlay_fps(settings) -> float:
    """Frame rate of the overlay inputs: `overlay_fps`, or the video frame rate when unset.

    FFmpeg's overlay filter repeats the last overlay frame between two new
    ones, so a lower rate only makes the text animations a little less smooth,
    while the piping (~4 MB per overlay frame) drops in proportion.
    """
    rate = getattr(settings, "overlay_fps", None)
    return min(float(rate), float(settings.video_fps)) if rate else float(settings.video_fps)


def overlay_queue_size(fps: float) -> int:
    """Overlay frames FFmpeg may queue per input: OVERLAY_QUEUE_SECONDS at `fps`."""
    return max(4, round(OVERLAY_QUEUE_SECONDS * fps))


def lowest_nice_step() -> int:
    """Increment that brings this process's children to nice 19 (nice is relative to the parent).

    The pipeline itself runs at a raised priority (nice -20, see
    radiofull-headless.sh): "nice -n 19" alone would leave its background
    work at -1, still above every ordinary program.
    """
    return 19 - os.nice(0) if hasattr(os, "nice") else 19


def low_priority(cmd: List[str]) -> List[str]:
    """Run `cmd` at the lowest CPU and disk priority (Linux), so it never competes with the stream."""
    if hasattr(os, "nice") and shutil.which("nice"):
        if shutil.which("ionice"):
            cmd = ["ionice", "-c", "3", *cmd]
        cmd = ["nice", "-n", str(lowest_nice_step()), *cmd]
    return cmd


def build_decoder_command(track: Path, gain_db: float = 0.0, start_seconds: float = 0.0) -> List[str]:
    """Decode a single track to raw PCM on stdout, applying a fixed gain, from `start_seconds` in."""
    gain = ["-af", f"volume={gain_db:.2f}dB"] if gain_db else []
    seek = ["-ss", f"{start_seconds:.3f}"] if start_seconds > 0 else []
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        *seek,
        "-i",
        str(track),
        "-map",
        "0:a:0",
        *gain,
        "-f",
        PCM_FORMAT,
        "-ar",
        str(PCM_SAMPLE_RATE),
        "-ac",
        str(PCM_CHANNELS),
        "pipe:1",
    ]


LAYOUT_SIZE = "1920x1080"  # overlay coordinates below are designed for this canvas


def build_background_command(source: Path, output: Path, fps: float, bitrate: str, size: str) -> List[str]:
    """Pre-scale the background loop once: background size, output fps, no audio, moderate bitrate.

    It is decoded and piped at this size and only scaled up to the layout in
    the encoder: a smaller background saves decoding and ~3 MB per frame of piping.
    """
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source),
        "-an",
        "-vf", f"scale={size.replace('x', ':')},fps={fps:g},format=yuv420p",
        "-c:v", "libx264", "-preset", "medium", "-b:v", bitrate,
        "-movflags", "+faststart",
        str(output),
    ]


def build_background_decoder_command(background: Path) -> List[str]:
    """Loop a prepared background (see build_background_command) forever as raw yuv420p frames on stdout.

    The encoder reads them through a pipe, so the background can be switched
    between two frames without restarting it (livestream.runner.BackgroundFeed).
    """
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-stream_loop", "-1", "-i", str(background),
        "-map", "0:v:0",
        "-f", "rawvideo", "-pix_fmt", "yuv420p",
        "pipe:1",
    ]


def build_background_raw_command(background: Path, output: Path) -> List[str]:
    """Decode a prepared background loop once into raw yuv420p frames (see background_raw_cache)."""
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(background),
        "-map", "0:v:0",
        "-f", "rawvideo", "-pix_fmt", "yuv420p",
        str(output),
    ]


def _encoder_args(stream_url: str, output_format: str, settings) -> List[str]:
    """The one encoding of the outgoing stream: the radio, the OBS relay and the offline clip all use it.

    The switcher copies whichever of them is on air to the destination
    without re-encoding, so they must produce the very same H.264 parameters
    (same settings give the same SPS/PPS): one stream for the destination
    across every switch. SPS/PPS are also repeated on each keyframe (the
    stream is cut between sources on keyframes; MPEG-TS has no global header).
    """
    fps = f"{settings.video_fps:g}"
    bitrate = settings.video_bitrate
    # Buffer = 1s of bitrate (OBS's CBR default) keeps the rate steady second to second.
    bufsize = settings.video_bufsize or bitrate
    # Display tags set explicitly: otherwise each source signals what its input carried
    # (the offline clip BT.709 from its video file, OBS square pixels from scaling).
    # BT.709 is what players assume for HD anyway.
    x264_params = ["repeat-headers=1", "sar=1/1", "colorprim=bt709", "transfer=bt709", "colormatrix=bt709"]
    if settings.rc_lookahead is not None:
        x264_params.append(f"rc-lookahead={settings.rc_lookahead}")
    # Constant bitrate: ingest servers expect a steady rate.
    x264_params.append("nal-hrd=cbr")
    rate = ["-preset", settings.video_preset, "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize]

    is_network = stream_url.split(":", 1)[0].lower() in {"rtmp", "rtmps", "rtmpt", "rtmpe"}
    network = ["-rw_timeout", str(int(settings.network_timeout * 1_000_000))] if is_network else []

    return [
        "-c:v", "libx264",
        *rate,
        *(["-x264-params", ":".join(x264_params)] if x264_params else []),
        "-threads", str(settings.encoder_threads),
        "-pix_fmt", "yuv420p",
        "-r", fps,
        "-force_key_frames", f"expr:gte(t,n_forced*{settings.keyframe_seconds:g})",
        "-c:a", "aac",
        "-b:a", settings.audio_bitrate,
        "-ar", "48000",
        "-ac", "2",
        *network,
    ]


def build_ffmpeg_command(
    background_fd: int,
    panel_fd: int,
    title_fd: int,
    countdown_fd: int,
    stream_url: str,
    output_format: str,
    settings,
    realtime: bool = True,
    duration: Optional[float] = None,
) -> List[str]:
    """Long-running encoder.

    Inputs: the background as raw yuv420p frames at `background_size` (pipe
    `background_fd`, from livestream.runner.BackgroundFeed), the now-playing panel, the centre title
    and the countdown as raw yuva420p frames (pipes `panel_fd`, `title_fd` and
    `countdown_fd`, from livestream.overlay), and raw PCM audio on stdin.

    `settings` provides video_bitrate, video_bufsize, video_fps, video_size,
    video_preset, encoder_threads, rc_lookahead, audio_bitrate,
    keyframe_seconds, network_timeout, background_size and overlay_fps (see config.OPTIONS).
    """
    fps = f"{settings.video_fps:g}"
    # The overlays may come at a lower rate (overlay_fps): FFmpeg repeats their last frame.
    ofps = overlay_fps(settings)
    overlay_rate, overlay_queue = f"{ofps:g}", str(overlay_queue_size(ofps))
    scale_out = "" if settings.video_size == LAYOUT_SIZE else f",scale={settings.video_size.replace('x', ':')}"
    # Bilinear is plenty for a moving background under the overlay, and cheap.
    scale_bg = "null" if settings.background_size == LAYOUT_SIZE else f"scale={LAYOUT_SIZE.replace('x', ':')}:flags=bilinear"
    video = (
        f"[0:v]{scale_bg}[bg];"
        f"[bg][2:v]overlay=0:0:format=yuv420[withtitle];"
        f"[withtitle][1:v]overlay={PANEL_X}:0:format=yuv420[withpanel];"
        f"[withpanel][3:v]overlay=0:{COUNTDOWN_Y}:format=yuv420"
        + scale_out
        # Throttle output to wall-clock speed so live destinations stay fed
        # steadily and the overlay animation stays in sync with what is heard.
        + (f",realtime=limit={REALTIME_LIMIT_SECONDS:g}" if realtime else "")
        + "[vout]"
    )
    audio = f"[4:a]arealtime=limit={REALTIME_LIMIT_SECONDS:g}[aout]" if realtime else "[4:a]anull[aout]"

    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        # Machine-readable progress on stdout, read by the stall watchdog.
        "-progress",
        "pipe:1",
        "-stats_period",
        "1",
        "-thread_queue_size",
        str(BACKGROUND_QUEUE_SIZE),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-video_size",
        settings.background_size,
        "-framerate",
        fps,
        "-i",
        f"pipe:{background_fd}",
        "-thread_queue_size",
        overlay_queue,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuva420p",
        "-video_size",
        f"{PANEL_W}x{CANVAS_H}",
        "-framerate",
        overlay_rate,
        "-i",
        f"pipe:{panel_fd}",
        "-thread_queue_size",
        overlay_queue,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuva420p",
        "-video_size",
        f"{TITLE_W}x{TITLE_H}",
        "-framerate",
        overlay_rate,
        "-i",
        f"pipe:{title_fd}",
        "-thread_queue_size",
        overlay_queue,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuva420p",
        "-video_size",
        f"{COUNTDOWN_W}x{COUNTDOWN_H}",
        "-framerate",
        overlay_rate,
        "-i",
        f"pipe:{countdown_fd}",
        "-thread_queue_size",
        str(AUDIO_QUEUE_SIZE),
        "-f",
        PCM_FORMAT,
        "-ar",
        str(PCM_SAMPLE_RATE),
        "-ac",
        str(PCM_CHANNELS),
        "-i",
        "pipe:0",
        "-filter_complex",
        f"{video};{audio}",
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-shortest",
        *_encoder_args(stream_url, output_format, settings),
        *(["-t", f"{duration:g}"] if duration else []),
        "-f",
        output_format,
        stream_url,
    ]


# -- Source switcher (livestream.switcher) -----------------------------------
# The switcher's MediaMTX "live" path only accepts what its offline clip
# carries: H.264 video and AAC at this rate/layout.
SWITCH_AUDIO_RATE = 48000
SWITCH_AUDIO_CHANNELS = 2


def normalize_video_filter(settings) -> str:
    """Any picture to the outgoing stream's size (letterboxed), frame rate and pixel format."""
    width, height = settings.video_size.split("x")
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"fps={settings.video_fps:g},format=yuv420p"
    )


# Any sound to the outgoing stream's rate and layout; fills holes a stalled source leaves.
NORMALIZE_AUDIO_FILTER = f"aresample={SWITCH_AUDIO_RATE}:async=1000,aformat=channel_layouts=stereo"


def build_offline_clip_command(background: Path, output: Path, settings, seconds: float = 10.0) -> List[str]:
    """Clip MediaMTX loops on the live path while no source is relayed: the radio background, silent.

    Encoded exactly like the radio (_encoder_args), so the switcher copies it like any source.
    """
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-stream_loop", "-1", "-i", str(background),
        "-f", "lavfi", "-i", f"anullsrc=r={SWITCH_AUDIO_RATE}:cl=stereo",
        "-t", f"{seconds:g}",
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", normalize_video_filter(settings),
        *_encoder_args(str(output), "mp4", settings),
        "-movflags", "+faststart",
        str(output),
    ]


def build_relay_reader_command(source_url: str, timeout: float, settings=None) -> List[str]:
    """First half of a relay: a source path as FLV on stdout, in the outgoing stream's format.

    The radio already encodes the outgoing stream (`settings` None): copied.
    Any other source (OBS: its own size, frame rate, codec settings, 44.1 kHz
    or mono sound) is encoded like the radio, so the switcher can copy it too.
    """
    if settings is None:
        codecs = ["-c", "copy"]
    else:
        codecs = ["-vf", normalize_video_filter(settings), "-af", NORMALIZE_AUDIO_FILTER,
                  *_encoder_args("pipe:1", "flv", settings)]
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        "-rw_timeout", str(int(timeout * 1_000_000)),
        "-i", source_url,
        "-map", "0:v:0", "-map", "0:a:0",
        *codecs,
        "-flush_packets", "1",
        "-flvflags", "no_duration_filesize",  # a pipe cannot be rewound to fix up the header
        "-f", "flv", "pipe:1",
    ]


def build_relay_publisher_command(target_url: str) -> List[str]:
    """Second half of a relay: FLV on stdin (from its first keyframe) published to the live path."""
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        "-f", "flv", "-i", "pipe:0",
        "-c", "copy",
        "-f", "rtsp", "-rtsp_transport", "tcp",
        target_url,
    ]


def build_live_reader_command(source_url: str, timeout: float) -> List[str]:
    """Remux the switcher's live path to FLV on stdout, for livestream.flv_retime."""
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        # Read over RTMP: MediaMTX keeps its timestamps continuous across a
        # publisher change, while ffmpeg's RTSP client makes them jump back.
        "-rw_timeout", str(int(timeout * 1_000_000)),
        "-i", source_url,
        "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy",
        "-flush_packets", "1",
        "-flvflags", "no_duration_filesize",  # a pipe cannot be rewound to fix up the header
        "-f", "flv", "pipe:1",
    ]


def output_format_for(url: str) -> str:
    """Container for a destination: MPEG-TS for udp/tcp/srt, FLV (RTMP) otherwise."""
    return "mpegts" if url.split(":", 1)[0].lower() in {"udp", "tcp", "srt"} else "flv"


def build_forward_command(source_url: str, target_url: str, timeout: float) -> List[str]:
    """Copy the switcher's single encode (MediaMTX out path) to one destination, unchanged."""
    network = ["-rw_timeout", str(int(timeout * 1_000_000))]
    is_rtmp = target_url.split(":", 1)[0].lower() in {"rtmp", "rtmps", "rtmpt", "rtmpe"}
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        # Machine-readable progress on stdout, read by the stall watchdog.
        "-progress", "pipe:1", "-stats_period", "1",
        *network,
        "-i", source_url,
        "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy",
        *(network if is_rtmp else []),
        "-f", output_format_for(target_url),
        target_url,
    ]


def build_output_command(stream_url: str, output_format: str, settings) -> List[str]:
    """Copy of the switcher's live path (re-timed FLV on stdin) to the final destination: no encoding.

    Every source reaching the live path is already in the outgoing format
    (see _encoder_args), and livestream.flv.retime keeps the timestamps
    continuous across switches.
    """
    is_rtmp = stream_url.split(":", 1)[0].lower() in {"rtmp", "rtmps", "rtmpt", "rtmpe"}
    network = ["-rw_timeout", str(int(settings.network_timeout * 1_000_000))] if is_rtmp else []
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        # Machine-readable progress on stdout, read by the stall watchdog.
        "-progress", "pipe:1", "-stats_period", "1",
        "-f", "flv", "-i", "pipe:0",
        "-map", "0:v:0", "-map", "0:a:0",
        "-c", "copy",
        *(["-flvflags", "no_duration_filesize"] if output_format == "flv" else []),
        *network,
        "-f", output_format,
        stream_url,
    ]
