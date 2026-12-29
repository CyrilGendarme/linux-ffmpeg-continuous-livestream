"""Source switcher: OBS replaces the radio on the outgoing stream whenever it streams.

    OBS   --> MediaMTX /laptop --+-- relay (encodes) --+
                                                       +--> /live --> output (copy) --> Restream
    radio --> MediaMTX /radio  --+-- relay (copy) -----+

The video is encoded once: the radio already encodes the outgoing stream
(destination bitrate, keyframes; livestream.ffmpeg._encoder_args), and the
output copies /live to the destination without re-encoding. OBS, with its
own size, frame rate and settings, is encoded the same way by its relay
while it is on air; the offline clip is encoded the same way when built.
Every source thus carries identical H.264/AAC parameters, and cuts happen on
keyframes (livestream.flv.from_keyframe), so one stream reaches the destination.

MediaMTX keeps /live "always available": its only reader, the output, stays
connected while the relay feeding it is swapped (and gets the offline clip
if nothing is relayed), so the connection to the destination never drops.
Starting or stopping the stream in OBS is all it takes.

With several destinations (`output_url` is a list), the output goes to the
MediaMTX path /out, and one copy per destination sends it on; each copy
restarts on its own, so one destination failing or refusing the stream
never touches the others. A destination listed in `output_off` (the show
page's switches) is not sent to: the config file is watched, so turning one
off or on applies within a second, without touching the encoder or the
other destinations:

    /live --> output --> /out --+-- copy --> destination 1
                                +-- copy --> destination 2

    python3 -m livestream.switcher --config config.json
    python3 -m livestream.switcher --config config.json --prepare-offline-clip

The radio streams to rtmp://127.0.0.1:1935/radio (its `rtmp_url`), the
switcher sends to `output_url`. MediaMTX must be running with mediamtx/mediamtx.yml
(a named instance: its own MediaMTX and ports, see livestream.instance).
"""

import argparse
import json
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

from .config import output_off, output_targets, parse_args
from .ffmpeg import (
    build_forward_command,
    build_live_reader_command,
    build_offline_clip_command,
    build_output_command,
    build_relay_publisher_command,
    build_relay_reader_command,
    output_format_for,
)
from . import health
from .flv import from_keyframe, retime
from .health import warning
from .instance import LIVE_PATH, OBS_PATH, OUT_PATH, RADIO_PATH, Instance
from .runner import FREEZE_WARN_SECONDS, STARTUP_GRACE_SECONDS, ensure_dependencies, exit_hint, prepare_background

POLL_SECONDS = 0.5
HANDOVER_SECONDS = 5.0  # the previous relay keeps publishing until the new one has run this long
RELAY_RETRY_SECONDS = 2.0
OBS_MAX_FAILURES = 3  # quick OBS relay failures before OBS is ignored until it reconnects
FORWARD_MAX_BACKOFF_SECONDS = 60.0  # a destination that keeps failing is retried at most this far apart
FORWARD_STABLE_SECONDS = 60.0  # a copy that ran this long starts its back-off over
SWITCH_SETTLE_SECONDS = 10.0  # timestamp jumps and gaps this soon after a source change are expected
NAMES = {OBS_PATH: "OBS", RADIO_PATH: "radio", None: "offline clip"}
LIVE_READER_EXTRA_SECONDS = 10.0  # see Output.check


def announce(msg: str) -> None:
    print(f"[switcher] {msg}", flush=True)


def prepare_offline_clip(args) -> Path:
    """(Re)build the clip MediaMTX plays on /live when nothing is relayed: the radio background, silent.

    A named instance also gets its MediaMTX config (re)written next to it.
    """
    instance = Instance.of(args)
    instance.write_mediamtx_config()
    clip = instance.offline_clip
    background = prepare_background(args)
    stamp = clip.with_name(clip.name + ".source")
    # Rebuilt when anything that shapes the encoding changes: it must match the radio's stream.
    source = "|".join(str(value) for value in (
        background.name, args.video_size, args.video_fps, args.video_bitrate, args.video_bufsize, args.video_preset,
        args.rc_lookahead, args.keyframe_seconds, args.audio_bitrate, "encoding-v2"))
    if clip.exists() and stamp.exists() and stamp.read_text(encoding="utf-8") == source:
        return clip
    announce(f"Building offline clip {clip}")
    partial = clip.with_suffix(".partial.mp4")
    subprocess.run(build_offline_clip_command(background, partial, args), check=True)
    partial.replace(clip)
    stamp.write_text(source, encoding="utf-8")
    return clip


def describe_target(url: str) -> str:
    """A destination URL for the logs, without its stream key (the last path segment)."""
    scheme, _sep, rest = url.partition("://")
    host, _slash, path = rest.partition("/")
    host = host.rpartition("@")[2]  # drop credentials
    if "/" in path:
        return f"{scheme}://{host}/{path.rsplit('/', 1)[0]}/…"
    return f"{scheme}://{host}/…" if path else f"{scheme}://{host}"


def get_path(instance: Instance, name: str) -> Optional[dict]:
    """MediaMTX state of one path, or None when it does not exist."""
    request = urllib.request.Request(instance.api_url + name, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def is_ready(info: Optional[dict]) -> bool:
    return bool(info and info.get("ready"))


class ObsMonitor:
    """Decides whether OBS should be on air: publishing, and data actually arriving."""

    def __init__(self, takeover_delay: float, release_timeout: float) -> None:
        self.takeover_delay = takeover_delay
        self.release_timeout = release_timeout
        self.since: Optional[float] = None  # when data started flowing
        self.last_data = 0.0
        self.last_bytes: Optional[int] = None
        self.failures = 0
        self.refused = False

    def update(self, info: Optional[dict], now: float) -> bool:
        if not is_ready(info):
            # Disconnected: forget everything, including a refusal.
            self.since, self.last_bytes, self.failures, self.refused = None, None, 0, False
            return False
        received = info.get("bytesReceived", info.get("inboundBytes", 0))
        if self.last_bytes is None or received > self.last_bytes:
            self.last_data = now
            if self.since is None:
                self.since = now
        self.last_bytes = received
        if now - self.last_data > self.release_timeout:
            self.since = None  # the takeover delay applies again once data flows
            return False
        return not self.refused and now - self.since >= self.takeover_delay

    def relay_failed(self, info: Optional[dict]) -> None:
        self.failures += 1
        if self.failures >= OBS_MAX_FAILURES and not self.refused:
            self.refused = True
            tracks = [track.get("codec") for track in (info or {}).get("tracks2", [])]
            announce(
                f"OBS stream keeps failing to relay (tracks: {', '.join(filter(None, tracks)) or 'unknown'}); "
                "staying on the radio until OBS reconnects. OBS must send H.264 video with AAC audio."
            )


class Relay:
    """Republishes a source path onto /live: reader --from_keyframe--> publisher.

    The publisher only connects to /live, replacing the previous relay, once
    a keyframe has come through, so the cut never shows a frozen picture.
    """

    def __init__(self, source: str, timeout: float, instance: Instance, settings) -> None:
        self.source = source
        self.started = time.monotonic()
        self.reader = subprocess.Popen(
            # The radio is already in the outgoing format; anything else is encoded to it.
            build_relay_reader_command(instance.rtmp_url(source), timeout,
                                       None if source == RADIO_PATH else settings),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )
        self.process = subprocess.Popen(build_relay_publisher_command(instance.rtsp_url(LIVE_PATH)),
                                        stdin=subprocess.PIPE)
        threading.Thread(target=self._pump, name=f"relay-{source}", daemon=True).start()

    def _pump(self) -> None:
        try:
            from_keyframe(self.reader.stdout, self.process.stdin)
        except (EOFError, BrokenPipeError, ValueError, OSError):
            pass
        finally:
            # Either side ending ends the relay.
            for stream in (self.process.stdin, self.reader.stdout):
                try:
                    stream.close()
                except (BrokenPipeError, ValueError, OSError):
                    pass
            for process in (self.process, self.reader):
                if process.poll() is None:
                    process.terminate()

    @property
    def alive(self) -> bool:
        return self.process.poll() is None and self.reader.poll() is None

    @property
    def returncode(self) -> Optional[int]:
        return self.process.poll() if self.process.poll() is not None else self.reader.poll()

    def age(self, now: float) -> float:
        return now - self.started

    def stop(self) -> None:
        for process in (self.process, self.reader):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


class Output:
    """The single, permanent connection to the destination (or to /out, with several).

    /live --reader (FLV remux)--> flv.retime --> copy (no encoding) --> destination
    """

    def __init__(self, args, url: str, instance: Instance) -> None:
        self.args = args
        self.url = url
        self.instance = instance
        self.reader: Optional[subprocess.Popen] = None
        self.process: Optional[subprocess.Popen] = None
        self.watchdog: Optional[CopyWatchdog] = None
        self.retry_at = 0.0
        self.on_air: Optional[str] = None  # kept up to date by run(), for incident reports
        self.switched_at = 0.0

    def incident(self, kind: str, message: str) -> None:
        if kind.startswith("input-") and time.monotonic() - self.switched_at < SWITCH_SETTLE_SECONDS:
            announce(f"{message} (source change)")  # MediaMTX moves timestamps ahead on each new publisher
            return
        if kind == "catch-up":  # routine, and unnoticed: the pause between two tracks lasts a little longer
            announce(f"Output {message}")
            return
        name = kind if kind.startswith("input-") else f"output-{kind}"
        announce(warning(name, f"{message} (on air: {NAMES[self.on_air]})"))

    def check(self, now: float) -> None:
        if self.process is not None:
            if self.process.poll() is not None or self.reader.poll() is not None:
                self.incident("restart", f"output copy/reader exited ({self.process.poll()}/{self.reader.poll()})"
                              f"{exit_hint(self.process.poll(), self.watchdog)}; restarting in "
                              f"{self.args.restart_delay}s, viewers skip ahead by the time this takes")
            else:
                for kind, message in self.watchdog.incidents():
                    self.incident(kind, message)
                limit = self.args.stall_timeout + (0 if self.watchdog.started else STARTUP_GRACE_SECONDS)
                if self.watchdog.seconds_since_progress() <= limit:
                    return
                self.incident("restart", f"nothing sent for {self.watchdog.seconds_since_progress():.0f}s "
                              "(upload to the destination blocked, or nothing on the live path); restarting the "
                              "output, viewers skip ahead by the time this takes")
            self.stop()
            self.process = None
            self.retry_at = now + float(self.args.restart_delay)
        if now >= self.retry_at:
            url = self.url
            announce(f"Starting output (copy, no encoding) -> {describe_target(url)}")
            self.reader = subprocess.Popen(
                # Waits longer than MediaMTX does (readTimeout 10s) before giving up: a source that
                # stalls is dropped by MediaMTX, /live goes on with the offline clip, and the
                # output keeps its connection instead of restarting with it.
                build_live_reader_command(self.instance.rtmp_url(LIVE_PATH),
                                          float(self.args.network_timeout) + LIVE_READER_EXTRA_SECONDS),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            )
            self.process = subprocess.Popen(
                build_output_command(url, output_format_for(url), self.args), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE
            )
            self.watchdog = CopyWatchdog(self.process)
            threading.Thread(
                target=self._pump, args=(self.reader, self.process), name="retime", daemon=True
            ).start()

    def _pump(self, reader: subprocess.Popen, encoder: subprocess.Popen) -> None:
        try:
            # From a keyframe: the destination's first picture must be decodable (nothing is re-encoded).
            retime(reader.stdout, encoder.stdin, self.incident, wait_keyframe=True,
                   catch_up_seconds=getattr(self.args, "drift_resync", None),
                   report_lag=lambda seconds: health.write_output_lag(self.args.cache_dir, seconds))
        except (EOFError, BrokenPipeError, ValueError, OSError):
            pass  # one side went away; check() restarts both
        finally:
            for stream in (encoder.stdin, reader.stdout):
                try:
                    stream.close()
                except (BrokenPipeError, ValueError, OSError):
                    pass

    def stop(self) -> None:
        # The encoder first, so it closes the RTMP connection cleanly.
        for process in (self.process, self.reader):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)


class CopyWatchdog:
    """Reads a stream copy's -progress output (FFmpeg reports no frame count there, only the output time)."""

    def __init__(self, process: subprocess.Popen) -> None:
        self.out_us: Optional[int] = None
        self.last_change = time.monotonic()
        self._frozen_since: Optional[float] = None
        self.drift = health.DriftMonitor()  # what the destination receives, against real time
        threading.Thread(target=self._read, args=(process,), name="forward-progress", daemon=True).start()

    def _read(self, process: subprocess.Popen) -> None:
        for line in process.stdout:
            if line.startswith(b"out_time_us="):
                try:
                    value = int(line[12:])
                except ValueError:
                    continue  # N/A before the first packet
                if value > 0 and (self.out_us is None or value > self.out_us):
                    self.out_us = value
                    self.last_change = time.monotonic()

    @property
    def started(self) -> bool:
        return self.out_us is not None

    def seconds_since_progress(self) -> float:
        return time.monotonic() - self.last_change

    def incidents(self) -> List[Tuple[str, str]]:
        """("freeze", ...) when nothing has been sent for FREEZE_WARN_SECONDS, ("freeze-end", ...) once it flows again.

        Also ("drift", ...) / ("drift-end", ...) from a DriftMonitor on the output time.
        """
        if not self.started:
            return []
        found = []
        stalled = self.seconds_since_progress()
        if self._frozen_since is None and stalled > FREEZE_WARN_SECONDS:
            self._frozen_since = self.last_change
            found.append(("freeze", f"nothing sent for {stalled:.1f}s"))
        elif self._frozen_since is not None and stalled <= FREEZE_WARN_SECONDS:
            frozen, self._frozen_since = self.last_change - self._frozen_since, None
            found.append(("freeze-end", f"sending again after a {frozen:.1f}s freeze"))
        return found + self.drift.update(self.out_us / 1_000_000)


class Forwarder:
    """One destination of several: copies /out to it, restarting on its own (with back-off) when it fails."""

    def __init__(self, number: int, url: str, args, instance: Instance, log=None) -> None:
        self.name = f"destination {number} ({describe_target(url)})"
        self.log = log or announce
        self.url = url
        self.args = args
        self.source_url = instance.rtmp_url(OUT_PATH)
        self.process: Optional[subprocess.Popen] = None
        self.watchdog: Optional[CopyWatchdog] = None
        self.started_at = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.enabled = True

    def check(self, now: float, source_ready: bool, enabled: bool = True) -> None:
        if not enabled:
            if self.enabled:
                self.log(f"{self.name}: turned off (output_off); the other destinations are not affected")
                self.enabled = False
            if self.process is not None:
                self.stop()
                self.process = None
            return
        if not self.enabled:
            self.log(f"{self.name}: turned on again")
            self.enabled, self.failures, self.retry_at = True, 0, now
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                # What this destination receives (output-drift is measured before the copies, on /out).
                for kind, message in self.watchdog.incidents():
                    self.log(warning(f"output-forward-{kind}", f"{self.name}: {message}"))
                limit = self.args.stall_timeout + (0 if self.watchdog.started else STARTUP_GRACE_SECONDS)
                if self.watchdog.seconds_since_progress() <= limit:
                    return
                reason = f"nothing sent for {self.watchdog.seconds_since_progress():.0f}s"
            else:
                reason = f"exited with code {code}{exit_hint(code, self.watchdog)}"
            self.stop()
            self.process = None
            if not source_ready:
                # The output stopped (restart): not this destination's fault.
                self.log(f"{self.name}: {reason}; resumes with the output")
                self.retry_at = now
            else:
                if now - self.started_at >= FORWARD_STABLE_SECONDS:
                    self.failures = 0
                self.failures += 1
                delay = min(FORWARD_MAX_BACKOFF_SECONDS, max(1.0, float(self.args.restart_delay)) * 2 ** (self.failures - 1))
                self.log(warning("output-forward-restart", f"{self.name}: {reason}; retrying in {delay:.0f}s "
                                 "(the other destinations are not affected)"))
                self.retry_at = now + delay
        if source_ready and now >= self.retry_at:
            self.log(f"Sending to {self.name}")
            self.process = subprocess.Popen(
                build_forward_command(self.source_url, self.url, self.args.network_timeout),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            )
            self.watchdog = CopyWatchdog(self.process)
            self.started_at = now

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)


class OffWatch:
    """The destinations turned off (output_off), re-read from the config file whenever it changes."""

    def __init__(self, args) -> None:
        self.path = Path(args.config) if getattr(args, "config", None) else None
        self.urls = set(output_off(args))
        self.stamp = self._stamp()

    def _stamp(self):
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except (AttributeError, OSError):
            return None

    def current(self) -> set:
        stamp = self._stamp()
        if stamp is not None and stamp != self.stamp:
            self.stamp = stamp
            try:
                self.urls = set(output_off(json.loads(self.path.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                pass  # unreadable for now: keep the last list
        return self.urls


def run(args) -> None:
    instance = Instance.of(args)
    targets = output_targets(args)
    off = OffWatch(args)
    obs = ObsMonitor(args.takeover_delay, args.release_timeout)
    forwarders: List[Forwarder] = []
    if len(targets) == 1:
        output = Output(args, targets[0], instance)
    else:
        # One output onto /out; one copy per destination.
        output = Output(args, instance.rtmp_url(OUT_PATH), instance)
        forwarders = [Forwarder(number, url, args, instance) for number, url in enumerate(targets, 1)]
    if len(targets) == 1 and targets[0] in off.urls:
        announce(warning("output-off-ignored", "the only destination is in output_off: sending to it anyway "
                         "(turning destinations off needs two or more)"))
    relay: Optional[Relay] = None
    retiring: List[Relay] = []
    on_air: Optional[str] = None
    api_down = False
    out_ready = False
    announce(f"Started (instance {instance.label}, MediaMTX RTMP port {instance.rtmp_port}); priority is OBS > radio; "
             f"{len(targets)} destination(s): {', '.join(describe_target(url) for url in targets)}.")
    try:
        while True:
            now = time.monotonic()
            output.check(now)
            turned_off = off.current() if forwarders else set()
            for forwarder in forwarders:
                forwarder.check(now, out_ready, forwarder.url not in turned_off)

            try:
                obs_info, radio_info = get_path(instance, OBS_PATH), get_path(instance, RADIO_PATH)
                if forwarders:
                    out_ready = is_ready(get_path(instance, OUT_PATH))
                if api_down:
                    announce("MediaMTX API reachable again")
                api_down = False
            except (OSError, ValueError) as exc:
                # Keep whatever is relayed now rather than guessing.
                if not api_down:
                    announce(f"MediaMTX API check failed: {exc}")
                api_down = True
                time.sleep(POLL_SECONDS)
                continue

            if relay is not None and not relay.alive and relay.age(now) >= RELAY_RETRY_SECONDS:
                announce(warning("relay-exit", f"relay from /{relay.source} exited with code {relay.returncode} "
                                 f"after {relay.age(now):.0f}s; restarting it"))
                if relay.source == OBS_PATH and relay.age(now) < 10:
                    obs.relay_failed(obs_info)
                relay = None  # restarted below if its source is still wanted

            if obs.update(obs_info, now):
                wanted = OBS_PATH
            else:
                wanted = RADIO_PATH if is_ready(radio_info) else None

            if wanted != on_air or (wanted and relay is None):
                if wanted != on_air:
                    message = f"On air: {NAMES[wanted]} (was {NAMES[on_air]})"
                    if wanted is None and on_air is not None:
                        # Not a choice: the source that was on air stopped publishing.
                        message = warning("radio-lost", f"{message}: the radio is no longer publishing to "
                                          f"/{RADIO_PATH} (see the radio log for why)")
                    announce(message)
                if relay is not None:
                    retiring.append(relay)  # the new relay replaces it on /live as soon as it publishes
                relay = Relay(wanted, args.network_timeout, instance, args) if wanted else None
                on_air = wanted
                output.on_air, output.switched_at = wanted, now

            for old in list(retiring):
                if not old.alive or relay is None or (relay.alive and relay.age(now) > HANDOVER_SECONDS):
                    old.stop()
                    retiring.remove(old)

            time.sleep(POLL_SECONDS)
    finally:
        for process in [relay, *retiring]:
            if process is not None:
                process.stop()
        for forwarder in forwarders:
            forwarder.stop()  # the destinations first: each closes its connection cleanly
        output.stop()


def handle_shutdown(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    extra = argparse.ArgumentParser(add_help=False)
    extra.add_argument("--prepare-offline-clip", action="store_true",
                       help="Only build mediamtx/offline.mp4 (needed before MediaMTX starts), then exit")
    options, rest = extra.parse_known_args()
    args = parse_args(rest)
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)
    try:
        ensure_dependencies()
        health.start()
        prepare_offline_clip(args)
        if options.prepare_offline_clip:
            return 0
        if not output_targets(args):
            print("ERROR: set output_url (the final destination, e.g. Restream) in the config", file=sys.stderr)
            return 1
        run(args)
    except KeyboardInterrupt:
        announce("Shutting down cleanly.")
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
