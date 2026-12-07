"""Independent streams on one machine: what each instance owns.

The main stream (no `instance` in its config) uses mediamtx/mediamtx.yml as
it is, on the standard ports. A named instance gets:

  * its own MediaMTX, configured from mediamtx/mediamtx.yml with every port it
    needs shifted by `mediamtx_port_offset` and the servers the pipeline does
    not use (HLS, WebRTC, SRT, MoQ, RTSP over UDP) turned off, in
    mediamtx/instances/NAME/ along with its offline clip and log;
  * its own cache folder, instances/NAME inside cache_dir (see config.parse_args), hence its own resume point,
    loudness cache and bucket download cache.

The launcher (radiofull-headless.sh) gives each instance its own logs, PID
files and systemd units. To get the values it needs:

    python3 -m livestream.instance --config config.NAME.json shell
"""

import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from .constants import REPO_ROOT

MEDIAMTX_DIR = REPO_ROOT / "mediamtx"
MEDIAMTX_TEMPLATE = MEDIAMTX_DIR / "mediamtx.yml"
RTMP_PORT, RTSP_PORT, API_PORT = 1935, 8554, 9997

OBS_PATH = "laptop"
RADIO_PATH = "radio"
LIVE_PATH = "live"
OUT_PATH = "out"  # the switcher's single encode, copied to each destination when there are several


@dataclass(frozen=True)
class Instance:
    name: Optional[str]  # None: the main stream
    port_offset: int = 0

    @classmethod
    def of(cls, settings) -> "Instance":
        name = getattr(settings, "instance", None) or None
        return cls(name, int(getattr(settings, "mediamtx_port_offset", 0) or 0) if name else 0)

    @property
    def label(self) -> str:
        return self.name or "main"

    # -- MediaMTX ports and URLs ---------------------------------------------
    @property
    def rtmp_port(self) -> int:
        return RTMP_PORT + self.port_offset

    @property
    def rtsp_port(self) -> int:
        return RTSP_PORT + self.port_offset

    @property
    def api_port(self) -> int:
        return API_PORT + self.port_offset

    def rtmp_url(self, path: str) -> str:
        return f"rtmp://127.0.0.1:{self.rtmp_port}/{path}"

    def rtsp_url(self, path: str) -> str:
        return f"rtsp://127.0.0.1:{self.rtsp_port}/{path}"

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.api_port}/v3/paths/get/"

    # -- files ---------------------------------------------------------------
    @property
    def mediamtx_dir(self) -> Path:
        """Working directory of this instance's MediaMTX (paths in its config are relative to it)."""
        return MEDIAMTX_DIR if self.name is None else MEDIAMTX_DIR / "instances" / self.name

    @property
    def mediamtx_config(self) -> Path:
        return MEDIAMTX_TEMPLATE if self.name is None else self.mediamtx_dir / "mediamtx.yml"

    @property
    def offline_clip(self) -> Path:
        """alwaysAvailableFile of the live path."""
        return self.mediamtx_dir / "offline.mp4"

    def write_mediamtx_config(self) -> Path:
        """(Re)write this instance's MediaMTX config; the main stream's is used as it is."""
        if self.name is None:
            return self.mediamtx_config
        self.mediamtx_dir.mkdir(parents=True, exist_ok=True)
        text = render_mediamtx_config(MEDIAMTX_TEMPLATE.read_text(encoding="utf-8"), self.port_offset)
        target = self.mediamtx_config
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            partial = target.with_suffix(".tmp")
            partial.write_text(text, encoding="utf-8")
            partial.replace(target)
        return target


def render_mediamtx_config(template: str, offset: int) -> str:
    """mediamtx.yml for a named instance: shifted ports, unused servers off.

    Only top-level keys are replaced (a scalar, or a block list for
    rtspTransports); everything else, the users and paths included, is kept.
    """
    overrides: Dict[str, object] = {
        "rtmpAddress": f":{RTMP_PORT + offset}",
        "rtspAddress": f":{RTSP_PORT + offset}",
        "apiAddress": f"127.0.0.1:{API_PORT + offset}",
        # The relays publish over RTSP/TCP: no UDP ports to share.
        "rtspTransports": ["tcp"],
        "rtmpEncryption": "'no'",
        "rtspEncryption": "'no'",
        "hls": "false",
        "webrtc": "false",
        "srt": "false",
        "moq": "false",
        "metrics": "false",
        "pprof": "false",
        "playback": "false",
    }
    lines = template.splitlines()
    out: List[str] = []
    seen = set()
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.match(r"^([A-Za-z0-9]+):", line)
        key = match.group(1) if match else None
        if key in overrides:
            seen.add(key)
            # Drop the old value's block list, if any.
            index += 1
            while index < len(lines) and re.match(r"^\s*- ", lines[index]):
                index += 1
            out.extend(_yaml_lines(key, overrides[key]))
            continue
        out.append(line)
        index += 1
    for key, value in overrides.items():
        if key not in seen:
            out.extend(_yaml_lines(key, value))
    return "# Generated from mediamtx/mediamtx.yml by livestream.instance: do not edit.\n" + "\n".join(out) + "\n"


def _yaml_lines(key: str, value: object) -> List[str]:
    if isinstance(value, list):
        return [f"{key}:"] + [f"- {item}" for item in value]
    return [f"{key}: {value}"]


def main(argv=None) -> int:
    rest = list(sys.argv[1:] if argv is None else argv)
    if "shell" not in rest:
        print("Usage: python3 -m livestream.instance --config CONFIG shell", file=sys.stderr)
        return 2
    rest.remove("shell")  # the only command: print the instance's values as shell variables

    from .config import parse_args

    args = parse_args(rest)
    instance = Instance.of(args)
    if instance.name and not instance.port_offset:
        print(f"WARNING: instance {instance.name} has mediamtx_port_offset 0: its MediaMTX would take the main "
              "stream's ports", file=sys.stderr)
    values = {
        "INSTANCE": instance.label,
        "MODE": args.mode,
        "MEDIAMTX_DIR": str(instance.mediamtx_dir),
        "MEDIAMTX_CONFIG": str(instance.write_mediamtx_config()),
        "RTMP_PORT": str(instance.rtmp_port),
        "RADIO_URL": instance.rtmp_url(RADIO_PATH),
        "CACHE_DIR": str(Path(args.cache_dir).expanduser()),
    }
    for key, value in values.items():
        print(f"{key}={shlex.quote(value)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
