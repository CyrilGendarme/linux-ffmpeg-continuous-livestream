"""Stream configuration: one schema shared by the runner (CLI + JSON) and the web config editor.

Every option can be set in the config JSON (snake_case), overridden in a
profile under "profiles", or overridden on the CLI (--kebab-case).
"""

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .constants import DEFAULT_CACHE_DIR

X264_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]
_BITRATE = re.compile(r"^\d+(\.\d+)?[kKmM]?$")
_SIZE = re.compile(r"^(\d+)x(\d+)$")
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_INSTANCE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")
_STREAM_URL = re.compile(r"^(rtmps?|udp|tcp|srt)://\S+$")
# Options holding a list, written as a JSON list or a comma-separated string.
LIST_OPTIONS = ("background_videos", "output_url", "output_off")
DEFAULT_MENU_TEXT = "45 to 33 rpm\npopuri music"
MENU_MAX_LINES = 4
MENU_MAX_LENGTH = 200


def menu_lines(text: str) -> List[str]:
    """The non-empty lines of a menu text."""
    return [line.strip() for line in str(text).splitlines() if line.strip()]


@dataclass(frozen=True)
class Option:
    name: str
    kind: type  # str, int, float or bool
    default: Any
    group: str
    label: str
    help: str
    required: bool = False
    nullable: bool = False  # empty means "use the automatic value"
    choices: Sequence[str] = ()
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    pattern: Optional[str] = None  # "bitrate" | "size"
    secret: bool = False  # contains credentials (e.g. a stream key)
    path: str = ""  # "dir" | "file": must exist on the server
    profile_override: bool = True  # may be overridden per profile
    multiline: bool = False  # free text over several lines


MODES = ("radio", "playlist")
MEDIA_SOURCES = ("local", "r2")
BACKGROUND_MODES = ("per_track", "sequence")

OPTIONS: List[Option] = [
    # -- Stream ---------------------------------------------------------------
    Option("mode", str, "radio", "Stream", "Stream type",
           "radio: music tracks over looping background videos, with the overlay. playlist: video files played "
           "one after the other, as they are (no overlay), from video_dir or the bucket.",
           choices=MODES, profile_override=False),
    Option("media_source", str, None, "Stream", "Tracks from",
           "local: the tracks (or a playlist's videos) come from music_dir (video_dir). r2: from the bucket "
           "(Bucket storage settings below). Empty: the bucket when r2_bucket is set, else the local folder.",
           nullable=True, choices=MEDIA_SOURCES, profile_override=False),
    Option("video_dir", str, None, "Stream", "Video folder",
           "playlist mode: folder scanned (recursively) for video files, played shuffled, each once per pass. "
           "Used when media_source is local.", path="dir", profile_override=False),
    Option("music_dir", str, None, "Stream", "Music folder",
           "Folder scanned (recursively) for audio tracks. Used when media_source is local.",
           path="dir", profile_override=False),
    Option("background_videos", str, None, "Stream", "Background videos",
           "Looping MP4/WEBM videos shown behind the overlay, as a comma-separated list (or a JSON list). All are "
           "prepared at startup; each track change fades the current video to black, then the next one in."),
    Option("background_mode", str, BACKGROUND_MODES[0], "Stream", "Background order",
           "per_track: each track change moves on to the next background video, which loops while the track "
           "plays. sequence: each video plays once to its end, then the next one, in the listed order, whatever "
           "the music does. Both fade through black between videos and loop the list.",
           choices=BACKGROUND_MODES),
    Option("background_video", str, None, "Stream", "Background video",
           "A single looping MP4/WEBM shown behind the overlay; used when background_videos is empty.",
           path="file"),
    Option("rtmp_url", str, None, "Stream", "Destination URL", "RTMP(S) ingest URL including the stream key, "
           "e.g. rtmp://live.restream.io/live/KEY (or udp://... for local preview).", required=True, secret=True),
    Option("output_format", str, "flv", "Stream", "Container format", "flv for RTMP, mpegts for UDP/local preview.",
           choices=("flv", "mpegts")),
    Option("track_fade_out_seconds", float, 5.0, "Stream", "Fade-out (s)",
           "Each track fades out over its last seconds; tracks never overlap.", minimum=0, maximum=30),
    Option("track_gap_seconds", float, 3.0, "Stream", "Silence between tracks (s)",
           "Silence after a track has faded out, before the next one fades in. Through the switcher, the stream "
           "catches up with real time there when the machine was too slow to keep up (see drift_resync), and the "
           "silence is shortened by as much (down to 0.8 s): the pause heard stays this long, with no hiccup "
           "in the middle of a track. 0 = none (catching up then happens mid-track).",
           minimum=0, maximum=10),
    Option("track_fade_seconds", float, 3.0, "Stream", "Fade-in (s)",
           "Each track starts silent and fades in over its first seconds, once the previous one has faded out.",
           minimum=0, maximum=30),
    Option("restart_delay", float, 2.0, "Stream", "Restart delay (s)", "Wait before restarting the encoder after a failure.",
           minimum=0, maximum=300),
    # -- Video ----------------------------------------------------------------
    Option("video_bitrate", str, "4500k", "Video", "Video bitrate", "Constant video bitrate, e.g. 4500k.", pattern="bitrate"),
    Option("video_bufsize", str, None, "Video", "Rate buffer", "Rate-control buffer; empty = same as the bitrate (1 second).",
           nullable=True, pattern="bitrate"),
    Option("video_fps", float, 30.0, "Video", "Frame rate", "Output frames per second.", minimum=1, maximum=60),
    Option("overlay_fps", float, None, "Video", "Overlay frame rate",
           "Frames per second of the text overlays (panel, title, countdown); empty = the video frame rate. "
           "15 halves the overlay work at 30 fps (each frame is ~4 MB to pipe) with barely visible "
           "difference in the typing animations.", nullable=True, minimum=1, maximum=60),
    Option("video_size", str, "1920x1080", "Video", "Resolution", "Output WxH; the layout is drawn at 1920x1080 then scaled.",
           pattern="size"),
    Option("video_preset", str, "veryfast", "Video", "x264 preset", "Faster presets use less CPU (lower quality per bit).",
           choices=X264_PRESETS),
    Option("encoder_threads", int, 0, "Video", "Encoder threads", "0 = automatic.", minimum=0, maximum=64),
    Option("rc_lookahead", int, None, "Video", "Lookahead frames", "Lower uses less memory; empty = x264 default.",
           nullable=True, minimum=0, maximum=250),
    Option("keyframe_seconds", float, 2.0, "Video", "Keyframe interval (s)", "Most platforms want 2 seconds.",
           minimum=0.5, maximum=10),
    Option("background_bitrate", str, "4M", "Video", "Background cache bitrate", "Bitrate of the pre-scaled background loop.",
           pattern="bitrate"),
    Option("background_size", str, "1280x720", "Video", "Background resolution",
           "The background loop is decoded at this size, then scaled up under the overlay; smaller uses less CPU.",
           pattern="size"),
    Option("background_raw_cache", bool, False, "Video", "Background as raw frames",
           "Decode each background loop once into raw frames (a cache file the system keeps in RAM) instead of "
           "decoding it continuously: ~10-20% of a CPU core less, for ~1.4 MB per frame at 1280x720 "
           "(~0.75 GB per 18 s loop at 30 fps; 2.25x that at 1920x1080)."),
    # -- Audio ----------------------------------------------------------------
    Option("audio_bitrate", str, "160k", "Audio", "Audio bitrate", "AAC bitrate, e.g. 160k (Mixcloud: 320k).", pattern="bitrate"),
    Option("loudness_normalize", bool, True, "Audio", "Normalize loudness", "Measure each track once and even out volume."),
    Option("loudness_target", float, -14.0, "Audio", "Target loudness (LUFS)", "Streaming platforms use about -14.",
           minimum=-40, maximum=-5),
    Option("loudness_max_gain", float, 9.0, "Audio", "Max boost (dB)", "Never boost a quiet track more than this.",
           minimum=0, maximum=30),
    # -- Switcher -------------------------------------------------------------
    Option("output_url", str, None, "Switcher", "Final destination URLs", "Where the source switcher sends the selected "
           "source (OBS when it streams, otherwise the radio), e.g. rtmp://live.restream.io/live/KEY. Several "
           "destinations: a JSON list or comma-separated; the stream is encoded once and copied to each, and one "
           "failing destination never affects the others. With the switcher, the radio's destination URL is the "
           "local MediaMTX radio path: rtmp://127.0.0.1:1935/radio (plus the instance's port offset).",
           nullable=True, secret=True),
    Option("output_off", str, None, "Switcher", "Destinations turned off",
           "Destinations of output_url that are not sent to for now (the show page's switches set this). Applied by "
           "the running stream within a second, with two or more destinations; the others are not affected.",
           nullable=True, secret=True, profile_override=False),
    Option("takeover_delay", float, 1.0, "Switcher", "OBS takeover delay (s)",
           "OBS must stream steadily this long before it replaces the radio.", minimum=0, maximum=30),
    Option("release_timeout", float, 3.0, "Switcher", "OBS loss timeout (s)",
           "Go back to the radio when OBS sends nothing for this long.", minimum=1, maximum=60),
    # -- Instance -------------------------------------------------------------
    Option("instance", str, None, "Instance", "Instance name",
           "Empty for the main stream. A name (lowercase letters, digits, - and _) makes this config an independent "
           "stream on the same machine: its own MediaMTX (ports shifted by the offset below), cache folder "
           "(instances/NAME inside cache_dir), logs and "
           "processes. Start it with: ./radiofull-headless.sh --instance NAME start (reads config.NAME.json).",
           nullable=True, profile_override=False),
    Option("mediamtx_port_offset", int, 0, "Instance", "MediaMTX port offset",
           "Added to the MediaMTX ports of this instance (RTMP 1935, RTSP 8554, API 9997); each instance on a machine "
           "needs its own, e.g. 10, 20, 30. OBS then streams to rtmp://SERVER:(1935 + offset)/laptop.",
           minimum=0, maximum=5000, profile_override=False),
    # -- Stability ------------------------------------------------------------
    Option("stall_timeout", float, 15.0, "Stability", "Stall timeout (s)", "Restart the encoder if no frame goes out for this long.",
           minimum=3, maximum=300),
    Option("drift_resync", float, 10.0, "Stability", "Resync after drift (s)",
           "Once the outgoing stream is this far behind real time (the machine was too slow to keep up), put it "
           "back on real time: viewers who join would otherwise start on a stale point, then jump to a later "
           "track. Through the switcher, its output moves its timestamps forward (current viewers may see a "
           "short hiccup); a radio publishing directly restarts its encoder instead, replaying the audio still "
           "in it. 0 = never.",
           minimum=0, maximum=600),
    Option("network_timeout", float, 10.0, "Stability", "Network timeout (s)", "RTMP read/write timeout.", minimum=1, maximum=300),
    Option("cache_dir", str, str(DEFAULT_CACHE_DIR), "Stability", "Cache folder", "Loudness cache and pre-rendered assets.",
           profile_override=False),
    # -- Bucket storage: Cloudflare R2, or any S3 service (tracks stored in a bucket instead of music_dir)
    Option("r2_bucket", str, None, "Bucket storage", "Bucket",
           "The bucket the tracks come from when media_source is r2 (Cloudflare R2, or any S3 service with an "
           "endpoint below). It is listed at startup and each next track is fully downloaded while the current "
           "one plays.",
           nullable=True, profile_override=False),
    Option("r2_prefix", str, None, "Bucket storage", "Folder (prefix)", "Only use objects under this folder, e.g. music/ (or videos/ for a playlist).",
           nullable=True, profile_override=False),
    Option("r2_account_id", str, None, "Bucket storage", "Cloudflare account ID",
           "For R2: from the R2 page of the Cloudflare dashboard (endpoint "
           "https://<account id>.r2.cloudflarestorage.com). Not needed with an S3 endpoint.",
           nullable=True, profile_override=False),
    Option("r2_endpoint", str, None, "Bucket storage", "S3 endpoint URL",
           "Empty = Cloudflare R2. Otherwise the S3 service's endpoint, e.g. https://s3.eu-west-3.amazonaws.com "
           "(AWS), https://s3.eu-central-003.backblazeb2.com (Backblaze B2) or your MinIO server.",
           nullable=True, profile_override=False),
    Option("r2_region", str, None, "Bucket storage", "S3 region",
           "Region of the bucket, e.g. eu-west-3. Empty = taken from an AWS endpoint, otherwise auto (R2) "
           "or us-east-1.", nullable=True, profile_override=False),
    Option("r2_access_key_id", str, None, "Bucket storage", "Access key ID",
           "From an API token / access key; read-only access to the bucket is enough for the radio.",
           nullable=True, profile_override=False),
    Option("r2_secret_access_key", str, None, "Bucket storage", "Secret access key",
           "Secret of the same token / key.", nullable=True, secret=True, profile_override=False),
    # -- Restream (stream title; used by the web app only) --------------------
    Option("restream_client_id", str, None, "Restream", "Restream app client ID",
           "From your app at developers.restream.io/apps, to change the stream title from the show page.",
           nullable=True, profile_override=False),
    Option("restream_client_secret", str, None, "Restream", "Restream app client secret",
           "Client secret of the same app. Its redirect URI must be https://<this server>/restream/callback/.",
           nullable=True, secret=True, profile_override=False),
    # -- Channels (title, description, thumbnail on each platform; web app only) --
    *[option for name, label, console in (
        ("youtube", "YouTube", "an OAuth client (Web application) at console.cloud.google.com, with the YouTube "
                               "Data API v3 enabled"),
        ("twitch", "Twitch", "an application at dev.twitch.tv/console/apps"),
        ("kick", "Kick", "an app at kick.com/settings/developer"),
    ) for option in (
        Option(f"{name}_client_id", str, None, "Channels", f"{label} app client ID",
               f"From {console}, to set the stream title from the show page without Restream.",
               nullable=True, profile_override=False),
        Option(f"{name}_client_secret", str, None, "Channels", f"{label} app client secret",
               f"Client secret of the same app. Its redirect URI must be https://<this server>/channels/{name}/callback/.",
               nullable=True, secret=True, profile_override=False),
    )],
    # -- Overlay (applied by the running stream without a restart) -------------
    Option("menu_text", str, DEFAULT_MENU_TEXT, "Overlay", "Today's menu",
           f"Lines under \"Today's menu\" (at most {MENU_MAX_LINES} lines).", profile_override=False, multiline=True),
    Option("countdown_enabled", bool, False, "Overlay", "Show countdown",
           "\"Live DJ Set / Starting Soon\" countdown in the bottom-left corner.", profile_override=False),
    Option("countdown_hour", int, 19, "Overlay", "Countdown hour", "Start time of the show (server time), 0-23.",
           minimum=0, maximum=23, profile_override=False),
    Option("countdown_minute", int, 45, "Overlay", "Countdown minute", "Start time of the show, 0-59.",
           minimum=0, maximum=59, profile_override=False),
]
OPTIONS_BY_NAME: Dict[str, Option] = {option.name: option for option in OPTIONS}
# Options the runner picks up from the config file while streaming.
LIVE_OPTIONS = ("background_videos", "background_video", "background_mode", "menu_text", "countdown_enabled", "countdown_hour", "countdown_minute")


def _flatten_list(value: Any) -> Any:
    """A JSON list becomes the comma-separated string the options use."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return value


def parse_list(value: Any) -> List[str]:
    """The items of a list option (JSON list or comma-separated string)."""
    if not value:
        return []
    return [item.strip() for item in str(_flatten_list(value)).split(",") if item.strip()]


def parse_background_videos(value: Optional[str]) -> List[str]:
    """The paths of a comma-separated background_videos value."""
    return parse_list(value)


def output_targets(settings: Any) -> List[str]:
    """The switcher's destinations (output_url), in order, without duplicates."""
    targets: List[str] = []
    for url in parse_list(getattr(settings, "output_url", None)):
        if url not in targets:
            targets.append(url)
    return targets


def output_off(settings: Any) -> List[str]:
    """Destinations turned off for now (output_off): the switcher does not send to them."""
    return parse_list(getattr(settings, "output_off", None) if not isinstance(settings, dict)
                      else settings.get("output_off"))


def uses_bucket(settings: Any) -> bool:
    """Whether tracks (a playlist's videos) come from the bucket: media_source, else whether r2_bucket is set.

    `settings` is parsed arguments or a config dict.
    """
    get = settings.get if isinstance(settings, dict) else (lambda name: getattr(settings, name, None))
    source = (get("media_source") or "").strip().lower()
    if source:
        return source == "r2"
    return bool(get("r2_bucket"))


def background_sources(settings: Any) -> List[str]:
    """The background videos to play, in order: background_videos, else the single background_video."""
    sources = parse_background_videos(getattr(settings, "background_videos", None))
    single = getattr(settings, "background_video", None)
    return sources or ([single] if single else [])


def _to_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


# ------------------------------------------------------------------ validation


def _validate_value(option: Option, value: Any, check_paths: bool) -> Tuple[Any, Optional[str]]:
    """Return (normalized value, error message or None)."""
    if option.name in LIST_OPTIONS:
        value = _flatten_list(value)
    if value is None or (isinstance(value, str) and value.strip() == ""):
        if option.required:
            return None, "is required"
        return None, None  # unset: the default applies
    try:
        if option.kind is bool:
            if not isinstance(value, bool) and str(value).lower() not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
                return None, "must be true or false"
            value = _to_bool(value)
        elif option.kind is int:
            if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
                return None, "must be a whole number"
            value = int(value)
        elif option.kind is float:
            if isinstance(value, bool):
                return None, "must be a number"
            value = float(value)
        else:
            value = str(value).strip()
    except (TypeError, ValueError):
        return None, "must be a number" if option.kind in (int, float) else "is invalid"

    if option.choices and value not in option.choices:
        return None, f"must be one of: {', '.join(option.choices)}"
    if option.minimum is not None and value < option.minimum:
        return None, f"must be at least {option.minimum:g}"
    if option.maximum is not None and value > option.maximum:
        return None, f"must be at most {option.maximum:g}"
    if option.pattern == "bitrate" and not _BITRATE.match(value):
        return None, "must look like 4500k, 4M or 320000"
    if option.pattern == "size":
        match = _SIZE.match(value)
        if not match or int(match.group(1)) % 2 or int(match.group(2)) % 2 or not 16 <= int(match.group(1)) <= 7680:
            return None, "must look like 1920x1080 (even numbers)"
    if option.name == "menu_text":
        lines = menu_lines(value)
        if len(lines) > MENU_MAX_LINES:
            return None, f"must have at most {MENU_MAX_LINES} lines"
        value = "\n".join(lines)
        if len(value) > MENU_MAX_LENGTH:
            return None, f"must be at most {MENU_MAX_LENGTH} characters"
    if option.name == "rtmp_url" and not _STREAM_URL.match(value):
        return None, "must start with rtmp://, rtmps://, udp://, tcp:// or srt://"
    if option.name in ("output_url", "output_off"):
        for url in parse_list(value):
            if not _STREAM_URL.match(url):
                return None, "each URL must start with rtmp://, rtmps://, udp://, tcp:// or srt://"
    if option.name == "instance" and not _INSTANCE_NAME.match(value):
        return None, "must be lowercase letters, digits, - and _ (at most 31, starting with a letter or digit)"
    if check_paths and option.path:
        path = Path(value).expanduser()
        if option.path == "dir" and not path.is_dir():
            return None, "folder does not exist on the server"
        if option.path == "file" and not path.is_file():
            return None, "file does not exist on the server"
    return value, None


def validate_config(data: Any, check_paths: bool = True, base_dir: Optional[Path] = None) -> Tuple[dict, Dict[str, str]]:
    """Validate a whole config document. Returns (clean config, {field path: error}).

    Relative paths are checked against `base_dir` (the runner's working directory).
    """
    errors: Dict[str, str] = {}
    if not isinstance(data, dict):
        return {}, {"": "config must be a JSON object"}

    def check(option: Option, value: Any) -> Tuple[Any, Optional[str]]:
        value, error = _validate_value(option, value, False)
        if error is None and check_paths and option.path and value:
            resolved = Path(value).expanduser()
            if base_dir is not None and not resolved.is_absolute():
                resolved = base_dir / resolved
            _ignored, error = _validate_value(option, str(resolved), True)
        if error is None and check_paths and option.name == "background_videos" and value:
            for entry in parse_background_videos(value):
                resolved = Path(entry).expanduser()
                if base_dir is not None and not resolved.is_absolute():
                    resolved = base_dir / resolved
                if not resolved.is_file():
                    return value, f"file does not exist on the server: {entry}"
        return value, error

    clean: Dict[str, Any] = {}
    for option in OPTIONS:
        value, error = check(option, data.get(option.name))
        if error:
            errors[option.name] = error
        elif value is not None:
            clean[option.name] = value

    playlist = clean.get("mode") == "playlist"
    bucket = uses_bucket(clean)
    folder = "video_dir" if playlist else "music_dir"
    if not bucket and folder not in errors and not clean.get(folder):
        errors[folder] = ("is required in playlist mode" if playlist else "is required") + \
            (" (media_source is local)" if clean.get("media_source") else " (or set media_source to r2)")
    if playlist:
        if not clean.get("output_url") and "output_url" not in errors:
            errors["output_url"] = "is required in playlist mode (where the videos are sent)"
        errors.pop("rtmp_url", None)  # the radio's local hop: not used by a playlist
    if bucket:
        for name in ("r2_bucket", "r2_access_key_id", "r2_secret_access_key"):
            if not clean.get(name) and name not in errors:
                errors[name] = "is required when media_source is r2"
        if not clean.get("r2_endpoint") and not clean.get("r2_account_id"):
            errors["r2_account_id"] = "is required for Cloudflare R2 (or set an S3 endpoint)"

    if clean.get("mediamtx_port_offset") and not clean.get("instance"):
        errors["mediamtx_port_offset"] = "only applies to a named instance (set instance)"

    if not playlist and not errors.get("background_videos") and not errors.get("background_video") and not (
        clean.get("background_videos") or clean.get("background_video")
    ):
        errors["background_videos"] = "is required (or background_video for a single video)"

    for key in sorted(set(data) - set(OPTIONS_BY_NAME) - {"profile", "profiles"}):
        errors[key] = "unknown setting"

    profiles = data.get("profiles") or {}
    if not isinstance(profiles, dict):
        errors["profiles"] = "must be an object of profile name -> overrides"
        profiles = {}
    clean_profiles: Dict[str, dict] = {}
    for name, overrides in profiles.items():
        prefix = f"profiles.{name}"
        if not _PROFILE_NAME.match(str(name)):
            errors[prefix] = "profile names may only use letters, digits, - and _"
            continue
        if not isinstance(overrides, dict):
            errors[prefix] = "must be an object of overrides"
            continue
        clean_overrides = {}
        for key, value in overrides.items():
            option = OPTIONS_BY_NAME.get(key)
            if option is None or not option.profile_override:
                errors[f"{prefix}.{key}"] = "cannot be overridden in a profile"
                continue
            value, error = check(Option(**{**option.__dict__, "required": False}), value)
            if error:
                errors[f"{prefix}.{key}"] = error
            elif value is not None:
                clean_overrides[key] = value
        clean_profiles[name] = clean_overrides
    if clean_profiles:
        clean["profiles"] = clean_profiles

    active = data.get("profile")
    if active not in (None, ""):
        if active not in clean_profiles:
            errors["profile"] = "must be the name of an existing profile"
        else:
            clean["profile"] = active
    return clean, errors


def schema() -> List[dict]:
    """JSON-friendly description of every option, for the web editor."""
    return [
        {
            "name": option.name,
            "type": option.kind.__name__,
            "default": option.default,
            "group": option.group,
            "label": option.label,
            "help": option.help,
            "required": option.required,
            "nullable": option.nullable,
            "choices": list(option.choices),
            "minimum": option.minimum,
            "maximum": option.maximum,
            "secret": option.secret,
            "path": option.path,
            "profile_override": option.profile_override,
            "multiline": option.multiline,
        }
        for option in OPTIONS
    ]


# ------------------------------------------------------------------ runner CLI


def load_config_file(path: Path, profile: Optional[str] = None) -> Tuple[dict, Optional[str]]:
    """Read a config file and apply a profile (`profile` or the file's own).

    Returns (settings with the profile applied, profile name). Raises ValueError.
    """
    try:
        with Path(path).open("r", encoding="utf-8-sig") as handle:
            config = json.load(handle)
    except OSError as exc:
        raise ValueError(f"Config file not readable: {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Config file is not valid JSON: {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Config file must contain a JSON object: {path}")
    profile = profile or config.get("profile")
    if profile:
        profiles = config.get("profiles") or {}
        if profile not in profiles:
            raise ValueError(f"Unknown profile {profile!r}. Available: {', '.join(profiles) or 'none'}")
        config = {**config, **profiles[profile]}
    return config, profile


def option_value(option: Option, config: dict) -> Any:
    """The value of `option` in a (profile-applied) config, or its default."""
    value = config.get(option.name)
    if option.name in LIST_OPTIONS:
        value = _flatten_list(value)
    if value is None or value == "":
        return option.default
    if option.kind is bool:
        return _to_bool(value)
    return option.kind(value)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Continuously stream a looping background video with music files and dynamic track text."
    )
    parser.add_argument("--config", help="Optional JSON config file. Values can be overridden by CLI arguments.")
    parser.add_argument("--profile", default=None, help="Name of a profile in the config's \"profiles\" section")
    for option in OPTIONS:
        flag = "--" + option.name.replace("_", "-")
        if option.kind is bool:
            parser.add_argument(flag, default=None, type=_to_bool, metavar="{true,false}", help=option.help)
        else:
            parser.add_argument(flag, default=None, type=option.kind, help=option.help)
    args = parser.parse_args(argv)

    config: Dict[str, Any] = {}
    profile_name = args.profile
    if args.config:
        config_path = Path(args.config)
        if not config_path.exists():
            parser.error(f"Config file not found: {config_path}")
        try:
            config, profile_name = load_config_file(config_path, args.profile)
        except ValueError as exc:
            parser.error(str(exc))
    args.profile = profile_name

    # Set on the command line: the config file never overrides these, not even while streaming.
    args.cli_options = {option.name for option in OPTIONS if getattr(args, option.name) is not None}
    for option in OPTIONS:
        if option.name not in args.cli_options:
            setattr(args, option.name, option_value(option, config))

    playlist = args.mode == "playlist"
    missing = [
        "--" + option.name.replace("_", "-")
        for option in OPTIONS
        if option.required and getattr(args, option.name) in (None, "")
        and not (playlist and option.name == "rtmp_url")
    ]
    bucket = uses_bucket(args)
    if bucket and not args.r2_bucket:
        missing.insert(0, "--r2-bucket (media_source is r2)")
    if playlist:
        if not bucket and not args.video_dir:
            missing.insert(0, "--video-dir (or --media-source r2)")
        if not output_targets(args):
            missing.append("--output-url")
    else:
        if not bucket and not args.music_dir:
            missing.insert(0, "--music-dir (or --media-source r2)")
        if not background_sources(args):
            missing.append("--background-videos (or --background-video)")
    if missing:
        parser.error("Missing required values. Provide them via CLI or config JSON: " + ", ".join(missing))
    if args.instance is not None and not _INSTANCE_NAME.match(args.instance):
        parser.error(f"--instance {args.instance!r}: use lowercase letters, digits, - and _")

    # A named instance never shares its cache with another stream (resume point,
    # bucket track eviction), even when its config was copied from the main one.
    if args.instance:
        args.cache_dir = str(Path(args.cache_dir).expanduser() / "instances" / args.instance)

    return args
