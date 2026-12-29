"""Terminal manager for the streams and their destinations (RTMP URLs and stream keys).

Everything else about a stream (music, videos, overlay, encoding) is edited in
the web editor; this only creates and removes streams, sets where each one
is sent, and starts or stops them.

    ./streams.sh                      # interactive menu
    ./streams.sh list
    ./streams.sh new second           # copy of config.json as a new stream, next free port offset
    ./streams.sh new films --playlist /srv/videos      # videos played one after the other, no overlay
    ./streams.sh new films --playlist bucket:videos/   # same, from the bucket folder videos/
    ./streams.sh dest second          # list its destinations
    ./streams.sh add second youtube   # asks for the stream key (hidden)
    ./streams.sh add second kick      # asks for the stream URL (from the Kick dashboard), then the key
    ./streams.sh add second rumble    # same; Enter keeps rtmp://rtmp.rumble.com/live
    ./streams.sh add second rtmp://host/app/KEY
    ./streams.sh remove second 2
    ./streams.sh start second         # also: stop, restart, status
    ./streams.sh delete second

"main" is the stream in config.json; any other name is config.NAME.json.
"""

import argparse
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .config import _INSTANCE_NAME, _STREAM_URL, parse_list, uses_bucket, validate_config
from .constants import REPO_ROOT
from .instance import RTMP_PORT

MAIN = "main"
LAUNCHER = REPO_ROOT / "radiofull-headless.sh"
OFFSET_STEP = 10

# Ingest URLs of common platforms: the stream key goes at the end.
PLATFORMS: Dict[str, Tuple[str, str]] = {
    "restream": ("Restream", "rtmp://live.restream.io/live/"),
    "youtube": ("YouTube", "rtmp://a.rtmp.youtube.com/live2/"),
    "twitch": ("Twitch", "rtmp://live.twitch.tv/app/"),
    "facebook": ("Facebook", "rtmps://live-api-s.facebook.com:443/rtmp/"),
    "mixcloud": ("Mixcloud", "rtmp://rtmp.mixcloud.com/broadcast/"),  # key: mixcloud.com/live/new
}

# Platforms whose ingest server comes from the creator dashboard and can differ per account:
# the server is asked as well as the key. name -> (label, default server or "" when there is none).
SERVER_PLATFORMS: Dict[str, Tuple[str, str]] = {
    "kick": ("Kick", ""),  # rtmps://<id>.global-contribute.live-video.net, shown under "Stream URL"
    "rumble": ("Rumble", "rtmp://rtmp.rumble.com/live"),  # "Get the Streamer Configuration" on rumble.com/live
}
PLATFORM_NAMES = (*PLATFORMS, *SERVER_PLATFORMS)


class UserError(Exception):
    pass


# ------------------------------------------------------------------ files


def config_path(name: str) -> Path:
    return REPO_ROOT / ("config.json" if name == MAIN else f"config.{name}.json")


def stream_names() -> List[str]:
    names = [MAIN] if config_path(MAIN).exists() else []
    for path in sorted(REPO_ROOT.glob("config.*.json")):
        name = path.name[len("config."):-len(".json")]
        if name != "example" and _INSTANCE_NAME.match(name):
            names.append(name)
    return names


def load(name: str) -> dict:
    path = config_path(name)
    if not path.exists():
        raise UserError(f"No stream {name!r} ({path.name} does not exist). See: list")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise UserError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UserError(f"{path.name} must hold a JSON object")
    return data


def save(name: str, data: dict) -> None:
    """Atomic replace, the previous version kept as .bak, readable by the owner only (stream keys)."""
    path = config_path(name)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        backup.write_bytes(path.read_bytes())
        os.chmod(backup, 0o600)
    partial = path.with_name(path.name + ".tmp")
    partial.write_text(text, encoding="utf-8")
    os.chmod(partial, 0o600)
    partial.replace(path)


# ------------------------------------------------------------------ helpers


def offset_of(data: dict) -> int:
    try:
        return int(data.get("mediamtx_port_offset") or 0) if data.get("instance") else 0
    except (TypeError, ValueError):
        return 0


def destinations(data: dict) -> List[str]:
    return parse_list(data.get("output_url"))


def mask(url: str) -> str:
    """The URL with its stream key hidden (the first 4 characters kept when the key is long enough)."""
    head, _slash, key = url.rpartition("/")
    if not head or "://" not in head or not key:
        return url
    shown = key[:4] if len(key) >= 12 else ""
    return f"{head}/{shown}{'*' * 8}"


def platform_of(url: str) -> str:
    for label, base in PLATFORMS.values():
        if url.startswith(base):
            return label
    host = urlsplit(url).hostname or ""
    if host.endswith(".global-contribute.live-video.net") and not host.startswith("ingest."):
        return "Kick"  # Twitch's own ingest on that network is ingest.global-contribute...
    if host == "rumble.com" or host.endswith(".rumble.com"):
        return "Rumble"
    return "Custom"


def is_running(name: str) -> bool:
    """From the launcher's PID files (or systemd); /proc works whichever user owns the process."""
    rundir = REPO_ROOT / ".radiofull" / ("" if name == MAIN else name)
    pidfile = rundir / "radio.pid"
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        pid = None
    if pid and Path(f"/proc/{pid}").exists():
        return True
    unit = "radio.target" if name == MAIN else f"radio-{name}.target"
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode == 0
    except OSError:
        return False


def check(name: str, data: dict) -> List[str]:
    """Problems with the stream's settings, as readable lines (paths are not checked here)."""
    _clean, errors = validate_config(data, check_paths=False, base_dir=REPO_ROOT)
    return [f"{key}: {message}" for key, message in sorted(errors.items())]


def server_base(platform: str, server: str) -> str:
    """The ingest URL the stream key is appended to, from the server copied from the platform's dashboard."""
    label, default = SERVER_PLATFORMS[platform]
    server = server.strip() or default
    if not server:
        raise UserError(f"Paste the {label} stream URL from its dashboard")
    if "://" not in server:
        server = ("rtmps://" if platform == "kick" else "rtmp://") + server
    parts = urlsplit(server)
    if parts.scheme not in {"rtmp", "rtmps"} or not parts.hostname or " " in server:
        raise UserError(f"Not a {label} stream URL: {server}")
    path = parts.path.strip("/")
    if platform == "kick":
        # Kick only takes RTMPS, on port 443, application "app" (the dashboard sometimes shows the host alone).
        if path not in {"", "app"}:
            raise UserError(f"Not a Kick stream URL (expected rtmps://….live-video.net/app): {server}")
        return f"rtmps://{parts.hostname}:443/app/"
    if not path:
        raise UserError(f"The {label} stream URL has no path (e.g. {default}): {server}")
    return f"{parts.scheme}://{parts.netloc}/{path}/"


def build_url(platform_or_url: str, key: Optional[str] = None, server: Optional[str] = None) -> str:
    """A destination from a platform name and its key (and server, for Kick and Rumble), or a full URL as it is."""
    choice = platform_or_url.strip()
    if choice.lower() in PLATFORMS or choice.lower() in SERVER_PLATFORMS:
        platform = choice.lower()
        if platform in SERVER_PLATFORMS:
            label, default = SERVER_PLATFORMS[platform]
            if server is None:
                hint = f" [Enter: {default}]" if default else ""
                server = input(f"{label} stream URL, from its dashboard{hint}: ")
            base = server_base(platform, server)
        else:
            if server is not None:
                raise UserError(f"--server is only for {' and '.join(SERVER_PLATFORMS)}")
            label, base = PLATFORMS[platform]
        if key is None:
            key = getpass.getpass(f"{label} stream key (hidden): ")
        key = key.strip()
        if not key or "/" in key or " " in key:
            raise UserError("The stream key is empty or contains / or spaces")
        return base + key
    if not _STREAM_URL.match(choice):
        raise UserError(f"Not a platform ({', '.join(PLATFORM_NAMES)}) nor a URL starting with rtmp://, rtmps://, "
                        "udp://, tcp:// or srt://")
    return choice


# ------------------------------------------------------------------ actions


def cmd_list() -> None:
    names = stream_names()
    if not names:
        print("No stream yet: copy config.example.json to config.json (or: new main).")
        return
    print(f"{'STREAM':<12} {'TYPE':<9} {'SOURCE':<7} {'FILE':<22} {'RTMP PORT':<10} {'STATE':<9} DESTINATIONS")
    for name in names:
        try:
            data = load(name)
        except UserError as exc:
            print(f"{name:<12} {'?':<9} {'?':<7} {config_path(name).name:<22} {'?':<10} {'?':<9} {exc}")
            continue
        targets = destinations(data)
        summary = ", ".join(platform_of(url) for url in targets) or "none"
        state = "running" if is_running(name) else "stopped"
        source = "r2" if uses_bucket(data) else "local"
        print(f"{name:<12} {data.get('mode') or 'radio':<9} {source:<7} {config_path(name).name:<22} "
              f"{RTMP_PORT + offset_of(data):<10} {state:<9} "
              f"{len(targets)}: {summary}")


def cmd_dest(name: str) -> None:
    data = load(name)
    targets = destinations(data)
    print(f"Stream {name} ({config_path(name).name}): {len(targets)} destination(s)")
    for number, url in enumerate(targets, 1):
        state = "  (off)" if url in parse_list(data.get("output_off")) else ""
        print(f"  {number}) {platform_of(url):<9} {mask(url)}{state}")
    if not targets:
        print("  (none: add one with: add NAME PLATFORM|URL)")


def cmd_add(name: str, platform_or_url: str, key: Optional[str] = None, server: Optional[str] = None) -> None:
    data = load(name)
    url = build_url(platform_or_url, key, server)
    targets = destinations(data)
    if url in targets:
        raise UserError("This destination is already there")
    data["output_url"] = targets + [url]
    save(name, data)
    print(f"Added to {name}: {platform_of(url)} {mask(url)} ({len(targets) + 1} destination(s))")
    _restart_hint(name)


def cmd_remove(name: str, number: int) -> None:
    data = load(name)
    targets = destinations(data)
    if not 1 <= number <= len(targets):
        raise UserError(f"{name} has {len(targets)} destination(s): pick 1 to {len(targets)}")
    removed = targets.pop(number - 1)
    data["output_url"] = targets
    off = [url for url in parse_list(data.get("output_off")) if url in targets]
    if off:
        data["output_off"] = off
    else:
        data.pop("output_off", None)
    save(name, data)
    print(f"Removed from {name}: {platform_of(removed)} {mask(removed)}")
    if not targets:
        print("WARNING: no destination left: the stream has nowhere to go until you add one.")
    _restart_hint(name)


def next_offset() -> int:
    used = set()
    for name in stream_names():
        try:
            used.add(offset_of(load(name)))
        except UserError:
            pass
    offset = OFFSET_STEP
    while offset in used:
        offset += OFFSET_STEP
    return offset


# Settings only the radio uses: not copied into a playlist stream.
RADIO_ONLY = ("music_dir", "background_videos", "background_video", "background_mode", "rtmp_url", "menu_text", "countdown_enabled",
              "countdown_hour", "countdown_minute", "track_fade_out_seconds", "track_fade_seconds",
              "track_gap_seconds", "loudness_normalize", "loudness_target", "loudness_max_gain", "overlay_fps", "background_size", "background_raw_cache",
              "background_bitrate", "profiles", "output_format")


def cmd_new(name: str, source: str = MAIN, offset: Optional[int] = None, playlist: Optional[str] = None) -> None:
    if name == MAIN:
        if config_path(MAIN).exists():
            raise UserError("config.json already exists")
        data = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8-sig"))
        data["output_url"] = []
        save(MAIN, data)
        print("Created config.json from config.example.json: set the music and videos in the web editor, "
              "then add destinations.")
        return
    if not _INSTANCE_NAME.match(name) or name == "example":
        raise UserError("Stream names use lowercase letters, digits, - and _ (not 'main' nor 'example')")
    if config_path(name).exists():
        raise UserError(f"Stream {name} already exists")
    data = dict(load(source))
    data.pop("profile", None)  # a profile picked for the source stream is not this one's choice
    data["instance"] = name
    data["mediamtx_port_offset"] = next_offset() if offset is None else offset
    data["output_url"] = []  # never the source's stream keys
    if playlist:
        for key in RADIO_ONLY:
            data.pop(key, None)
        data.pop("video_dir", None)
        data["mode"] = "playlist"
        if playlist.startswith("bucket:"):
            if not data.get("r2_bucket"):
                raise UserError(f"{source} has no bucket settings to copy: use a folder, or copy from a stream "
                                "that uses the bucket (--from NAME)")
            data["r2_prefix"] = playlist[len("bucket:"):]
            data["media_source"] = "r2"
        else:
            folder = Path(playlist).expanduser()
            if not folder.is_dir():
                raise UserError(f"Folder not found: {folder}")
            data.pop("r2_prefix", None)  # the source's music folder in the bucket
            data["media_source"] = "local"
            data["video_dir"] = str(folder.resolve())
    save(name, data)
    kind = "playlist stream" if playlist else "stream"
    print(f"Created {kind} {name} ({config_path(name).name}) from {source}'s settings: "
          f"RTMP port {RTMP_PORT + data['mediamtx_port_offset']}, no destination yet.")
    if playlist:
        where = data["video_dir"] if data["media_source"] == "local" else f"bucket folder {data.get('r2_prefix') or '/'}"
        print(f"It plays the videos of {where}, shuffled, one after the other.")
    else:
        print("It plays the same music and videos as the stream it was copied from until you change them.")


def cmd_delete(name: str, assume_yes: bool = False) -> None:
    if name == MAIN:
        raise UserError("The main stream (config.json) is not deleted from here")
    load(name)
    if not assume_yes and not ask_yes(f"Delete stream {name}: stop it and remove {config_path(name).name}?"):
        print("Nothing deleted.")
        return
    launcher(name, "stop")
    if Path(f"/etc/systemd/system/radio-{name}.target").exists():
        launcher(name, "uninstall-systemd")
    config_path(name).unlink()
    print(f"Deleted {name}. Its logs (logs/{name}/) and cache are kept; remove them by hand if unwanted.")


def launcher(name: str, action: str) -> int:
    args = [str(LAUNCHER)] + ([] if name == MAIN else ["--instance", name]) + [action]
    return subprocess.run(args, cwd=REPO_ROOT, check=False).returncode


def _restart_hint(name: str) -> None:
    if is_running(name):
        print(f"The stream is running: restart it to apply ({'restart ' + name}).")


def ask_yes(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() in {"y", "yes", "o", "oui"}


# ------------------------------------------------------------------ menu


def menu() -> None:
    while True:
        print()
        cmd_list()
        names = stream_names()
        print()
        print("Open a stream: its name or number.   n) new stream   q) quit")
        choice = input("> ").strip()
        if choice in {"q", ""}:
            return
        try:
            if choice == "n":
                name = input("Name of the new stream (lowercase, e.g. second): ").strip()
                if names:
                    source = input(f"Copy settings from [{names[0]}]: ").strip() or names[0]
                    kind = input("Type: 1) radio (music + overlay)  2) playlist (videos one after the other) [1]: ")
                    playlist = None
                    if kind.strip() == "2":
                        playlist = input("Video folder, or bucket:PREFIX for a bucket folder: ").strip()
                        if not playlist:
                            raise UserError("A playlist needs a folder or bucket:PREFIX")
                    cmd_new(name, source, playlist=playlist)
                else:
                    cmd_new(MAIN)
                continue
            name = names[int(choice) - 1] if choice.isdigit() and 0 < int(choice) <= len(names) else choice
            stream_menu(name)
        except UserError as exc:
            print(f"! {exc}")


def stream_menu(name: str) -> None:
    load(name)
    while True:
        print()
        cmd_dest(name)
        print(f"State: {'running' if is_running(name) else 'stopped'}")
        problems = check(name, load(name))
        for problem in problems:
            print(f"  ! {problem}")
        print()
        print("a) add destination   r) remove destination   s) start   x) stop   R) restart   "
              "t) status   D) delete stream   b) back")
        choice = input(f"{name}> ").strip()
        try:
            if choice in {"b", ""}:
                return
            if choice == "a":
                options = "/".join(PLATFORM_NAMES)
                value = input(f"Platform ({options}) or full URL: ").strip()
                cmd_add(name, value)
            elif choice == "r":
                cmd_remove(name, int(input("Number to remove: ").strip() or "0"))
            elif choice in {"s", "x", "R", "t"}:
                launcher(name, {"s": "start", "x": "stop", "R": "restart", "t": "status"}[choice])
            elif choice == "D":
                cmd_delete(name)
                if not config_path(name).exists():
                    return
        except UserError as exc:
            print(f"! {exc}")
        except ValueError:
            print("! Type a number")


# ------------------------------------------------------------------ CLI


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="streams.sh", description="Manage the streams and their destinations. "
                                     "Without a command: interactive menu.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("list", help="All streams, their port, state and destinations")
    p = sub.add_parser("dest", help="A stream's destinations (keys hidden)")
    p.add_argument("name")
    p = sub.add_parser("add", help="Add a destination: a platform (asks for the key) or a full URL")
    p.add_argument("name")
    p.add_argument("target", help=f"{', '.join(PLATFORM_NAMES)} or a full rtmp(s)://... URL")
    p.add_argument("--key", help="Stream key (otherwise asked, hidden). Avoid: it stays in the shell history.")
    p.add_argument("--server", help=f"{' and '.join(SERVER_PLATFORMS)}: the stream URL from the platform's "
                   "dashboard (otherwise asked)")
    p = sub.add_parser("remove", help="Remove destination NUMBER (see: dest NAME)")
    p.add_argument("name")
    p.add_argument("number", type=int)
    p = sub.add_parser("new", help="New stream: a copy of another one's settings, without its destinations")
    p.add_argument("name")
    p.add_argument("--from", dest="source", default=MAIN, help="Stream to copy (default: main)")
    p.add_argument("--offset", type=int, help="MediaMTX port offset (default: the next free multiple of 10)")
    p.add_argument("--playlist", metavar="FOLDER|bucket:PREFIX",
                   help="A playlist stream: the videos of FOLDER (or of the bucket folder PREFIX) played one after "
                        "the other, without overlay")
    p = sub.add_parser("delete", help="Stop a stream and remove its config")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    p = sub.add_parser("check", help="Check a stream's settings")
    p.add_argument("name")
    for action in ("start", "stop", "restart", "status"):
        p = sub.add_parser(action, help=f"{action.capitalize()} a stream")
        p.add_argument("name")
    args = parser.parse_args(argv)

    try:
        if args.command is None:
            menu()
        elif args.command == "list":
            cmd_list()
        elif args.command == "dest":
            cmd_dest(args.name)
        elif args.command == "add":
            cmd_add(args.name, args.target, args.key, args.server)
        elif args.command == "remove":
            cmd_remove(args.name, args.number)
        elif args.command == "new":
            cmd_new(args.name, args.source, args.offset, args.playlist)
        elif args.command == "delete":
            cmd_delete(args.name, args.yes)
        elif args.command == "check":
            problems = check(args.name, load(args.name))
            print("\n".join(problems) if problems else f"{args.name}: OK")
            return 1 if problems else 0
        else:
            load(args.name)
            return launcher(args.name, args.command)
    except UserError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
