"""Incident logging: one greppable WARNING line per thing that went wrong, with system context.

    [music-livestream] WARNING 2026-11-26 21:04:13 radio-restart: ... | cpu 96% steal 14% load 3.8 mem 412MB free swap 0MB used

Every warning ends with a snapshot of the machine over the last few seconds
(CPU busy and steal time, load, available memory, swap in use), so a freeze can
be traced to CPU starvation, a noisy VPS neighbour (steal) or memory pressure.
The local time is in the line, so the radio's and the switcher's logs can be
lined up even where the log file has no timestamps.

    grep -h WARNING logs/radio.log logs/switcher.log | sort -k3,4
"""

import threading
import time
from collections import deque
from typing import Deque, Optional, Tuple

SAMPLE_SECONDS = 1.0
WINDOW_SECONDS = 10  # CPU figures are averaged over this many seconds

_samples: Deque[Tuple[int, int, int]] = deque(maxlen=WINDOW_SECONDS + 1)  # (total, idle, steal) jiffies
_started = False
_lock = threading.Lock()


def _read_cpu() -> Optional[Tuple[int, int, int]]:
    try:
        with open("/proc/stat", encoding="ascii") as stat:
            fields = [int(value) for value in stat.readline().split()[1:]]
    except (OSError, ValueError):
        return None
    # user nice system idle iowait irq softirq steal ...
    idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
    steal = fields[7] if len(fields) > 7 else 0
    return sum(fields[:8]), idle, steal


def _sample_forever() -> None:
    while True:
        sample = _read_cpu()
        if sample is not None:
            _samples.append(sample)
        time.sleep(SAMPLE_SECONDS)


def start() -> None:
    """Start the background sampler (once per process); snapshots work without it, minus CPU figures."""
    global _started
    with _lock:
        if not _started:
            _started = True
            threading.Thread(target=_sample_forever, name="health-sampler", daemon=True).start()


def _meminfo() -> dict:
    values = {}
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                name, _, rest = line.partition(":")
                values[name] = int(rest.split()[0])  # kB
    except (OSError, ValueError, IndexError):
        pass
    return values


def snapshot() -> str:
    """CPU busy/steal over the last WINDOW_SECONDS, load average, available memory and swap in use."""
    parts = []
    if len(_samples) >= 2:
        (total0, idle0, steal0), (total1, idle1, steal1) = _samples[0], _samples[-1]
        elapsed = max(1, total1 - total0)
        parts.append(f"cpu {100 * (elapsed - (idle1 - idle0)) / elapsed:.0f}%")
        parts.append(f"steal {100 * (steal1 - steal0) / elapsed:.0f}%")
    try:
        with open("/proc/loadavg", encoding="ascii") as loadavg:
            parts.append(f"load {loadavg.read().split()[0]}")
    except (OSError, IndexError):
        pass
    memory = _meminfo()
    if "MemAvailable" in memory:
        parts.append(f"mem {memory['MemAvailable'] // 1024}MB free")
    if "SwapTotal" in memory and "SwapFree" in memory:
        parts.append(f"swap {(memory['SwapTotal'] - memory['SwapFree']) // 1024}MB used")
    return " ".join(parts)


def warning(kind: str, message: str) -> str:
    """The text of an incident line: `WARNING <local time> <kind>: <message> | <system snapshot>`."""
    return f"WARNING {time.strftime('%Y-%m-%d %H:%M:%S')} {kind}: {message} | {snapshot()}"


def clock(seconds: float) -> str:
    """M:SS for positions in a track."""
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class DriftMonitor:
    """How far a stream's media time has drifted from real time since it started.

    A live platform places a viewer who joins by the stream's timeline. Media
    time minutes behind (or ahead of) the wall clock puts new viewers on a
    stale point: a second of picture, a spinner, then a jump to what is live.
    Viewers already watching notice nothing. Running at 99% of real time is
    too little for a "slow" incident but adds up to 36 s per hour.

    update() returns ("drift", message) once the gap reaches WARN_SECONDS and
    again each further STEP_SECONDS, and ("drift-end", message) once it is back
    under RECOVERED_SECONDS. The origin is taken over the first
    SETTLE_SECONDS, while the start-up burst (the last keyframe interval sent
    at once) settles.
    """

    WARN_SECONDS = 3.0
    STEP_SECONDS = 10.0
    RECOVERED_SECONDS = 1.0
    SETTLE_SECONDS = 10.0

    def __init__(self) -> None:
        self._first: Optional[float] = None  # wall time of the first sample
        self._origin: Optional[float] = None  # wall time at which media time was 0
        self._reported = 0.0  # gap size of the last report, 0 when none is open
        self.drift = 0.0  # > 0: media time ahead of real time, < 0: behind

    def update(self, media_seconds: float, now: Optional[float] = None) -> list:
        now = time.monotonic() if now is None else now
        if self._first is None:
            self._first = now
        if now - self._first < self.SETTLE_SECONDS or self._origin is None:
            self._origin = now - media_seconds
            return []
        self.drift = media_seconds - (now - self._origin)
        gap = abs(self.drift)
        side = "ahead of" if self.drift > 0 else "behind"
        elapsed = clock(now - self._first)
        if gap >= max(self.WARN_SECONDS, self._reported + self.STEP_SECONDS if self._reported else 0.0):
            self._reported = gap
            return [("drift", f"stream time is {gap:.1f}s {side} real time after {elapsed} "
                              "(viewers who join now may start on a stale point, then jump)")]
        if self._reported and gap < self.RECOVERED_SECONDS:
            self._reported = 0.0
            return [("drift-end", f"stream time back in step with real time after {elapsed}")]
        return []


# -- the switcher's lag, shared with the radio --------------------------------
# The switcher catches up with real time in the silence between two tracks
# (livestream.flv.retime); the radio shortens that silence by the same amount,
# so the pause stays as long as track_gap_seconds and the audio is smooth.
OUTPUT_LAG_FILE = "output-lag.json"  # in the instance's cache_dir, which both read
OUTPUT_LAG_MAX_AGE = 15.0  # older: the switcher is not running, nothing will be caught up


def write_output_lag(cache_dir, seconds: float) -> None:
    """Publish how far the switcher's output is behind real time (best effort)."""
    import json
    from pathlib import Path

    target = Path(cache_dir).expanduser() / OUTPUT_LAG_FILE
    partial = target.with_suffix(".tmp")
    try:
        partial.write_text(json.dumps({"lag": round(seconds, 3), "at": time.time()}), encoding="utf-8")
        partial.replace(target)
    except OSError:
        pass


def read_output_lag(cache_dir) -> float:
    """The switcher's last published lag behind real time, in seconds (0 when unknown, stale or ahead)."""
    import json
    from pathlib import Path

    try:
        data = json.loads((Path(cache_dir).expanduser() / OUTPUT_LAG_FILE).read_text(encoding="utf-8"))
        if time.time() - float(data["at"]) > OUTPUT_LAG_MAX_AGE:
            return 0.0
        return max(0.0, float(data["lag"]))
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0
