# Radio livestream

Streams the tracks of a music folder (all subfolders are scanned) over looping background videos, with cover art and track titles.

## Requirements

- Linux, `python3`, `ffmpeg` + `ffprobe`
- `pip install -r requirements.txt`
- The MediaMTX binary at `mediamtx/mediamtx`

## Configure

Copy `config.example.json` to `config.json` and set at least:

```json
{
  "music_dir": "/home/user/radio_music/",
  "background_videos": "videos/loop 1.mp4, videos/loop 2.mp4",
  "rtmp_url": "rtmp://127.0.0.1:1935/radio",
  "output_url": "rtmp://live.restream.io/live/YOUR_KEY"
}
```

`background_videos` is a comma-separated list (or a JSON list). The videos are prepared once at startup; on each track change the picture fades to black and the next video fades in. A single `background_video` also works.

## Tracks in a bucket (Cloudflare R2 or S3)

Instead of `music_dir`, the tracks can live in a bucket. The radio lists it at startup (and saves the list, so it
can restart without network), downloads each next track in full while the current one plays, and keeps only the
previous, current and next tracks on disk. Install the dependency first: `pip install -r requirements.txt` (boto3).

1. Create the bucket and two keys: **read-only** for the server, **read & write** for uploading from your computer.
2. Fill in the bucket settings in `config.json` (empty `r2_endpoint` = Cloudflare R2):

   ```json
   {
     "r2_bucket": "radio",
     "r2_prefix": "music/",
     "r2_account_id": "your Cloudflare account ID (R2 only)",
     "r2_endpoint": "",
     "r2_access_key_id": "...",
     "r2_secret_access_key": "..."
   }
   ```

   For another S3 service, set `r2_endpoint` instead of the account ID, e.g. `https://s3.eu-west-3.amazonaws.com`
   (AWS; the region is read from it, or set `r2_region`), `https://s3.eu-central-003.backblazeb2.com` (Backblaze B2)
   or your MinIO server.
   An R2 bucket in the EU jurisdiction also needs `r2_endpoint`: `https://<account ID>.eu.r2.cloudflarestorage.com`
   (it is still treated as R2: region `auto`, free-tier guard on).
3. Upload the tracks of your music folder (subfolders are kept). It only uploads missing files and never overwrites
   or deletes anything:

   ```bash
   python3 r2_push.py --dry-run     # lists the bucket and what would be uploaded: also checks the keys
   python3 r2_push.py
   ```
4. Restart the radio: its log shows `Bucket: N track(s) in bucket …`. Once `r2_bucket` is set, `music_dir` is not
   used for playback.

Cost guard: every request is counted per month in the cache folder, and the radio stops calling the bucket at 90%
of R2's free tier (900k list and 9M download requests); one download per track, none when it is still on disk.
With R2, the push also stops before the bucket would exceed 9 GB (free storage: 10 GB). A failed download skips
that track (`WARNING bucket-download` then `track-skipped`).

## Run

```bash
./radiofull-headless.sh          # start (add: stop | restart | status | logs radio)
```

Logs are in `logs/`. With passwordless sudo, `start` also raises the pipeline's priority (nice -10) and shields it
from the out-of-memory killer.

On a server, prefer systemd: same logs, starts at boot, and the priority and out-of-memory protection need no
passwordless sudo:

```bash
./radiofull-headless.sh install-systemd    # replaces the nohup pipeline; uninstall-systemd goes back
sudo systemctl restart radio.target         # or stop / status
```

The logs in `logs/` are rotated by an hourly systemd timer: daily, or as soon as one is over 20 MB, 14
compressed rotations kept, without restarting anything. `install-systemd` sets it up; with the nohup pipeline run
`./radiofull-headless.sh install-logrotate` once (`uninstall-logrotate` removes it; `status` shows it).

If the radio process itself restarts (crash, out-of-memory kill, deploy, restart), it carries on with the track
that was playing, 8 s before where it stopped, instead of starting a new random one (`cache_dir/resume.json`;
not after 15 minutes off, nor more than 3 times at the same place).

## Several destinations

`output_url` takes a list: the stream is encoded once, then copied to each destination.

```json
"output_url": ["rtmp://live.restream.io/live/KEY", "rtmp://a.rtmp.youtube.com/live2/KEY2"]
```

With one destination nothing changes. With several, the switcher's output encoder publishes to the MediaMTX path
`out` and one copy per destination sends it on (no extra encoding, a little extra upload per destination). Each copy
restarts on its own: a destination that refuses the stream or drops is retried (1 s, 2 s, 4 s... up to 60 s apart,
`WARNING output-forward-restart` in the switcher log) while the others keep streaming.

## Several independent streams on one machine

Each extra stream has its own config file, `config.NAME.json` (git-ignored: it holds stream keys), with at least:

```json
"instance": "second",
"mediamtx_port_offset": 10,
"rtmp_url": "rtmp://127.0.0.1:1945/radio",
"output_url": "rtmp://live.restream.io/live/OTHER_KEY"
```

plus its own music (or bucket), backgrounds, menu text and so on. Then:

```bash
./radiofull-headless.sh --instance second start   # or stop | restart | status | logs radio | install-systemd
./radiofull-headless.sh --all status              # the main stream and every config.*.json
./radiofull-headless.sh instances                 # list them
```

A named instance shares nothing with the others at run time:

- its own MediaMTX, configured from `mediamtx/mediamtx.yml` with the ports shifted by `mediamtx_port_offset`
  (RTMP 1935, RTSP 8554, API 9997) and HLS, WebRTC, SRT and MoQ turned off (`mediamtx/instances/NAME/`). Give each
  instance its own offset (10, 20, 30...). OBS streams to `rtmp://SERVER:(1935 + offset)/laptop` for that instance;
- its own cache folder, `~/.cache/music-livestream/instances/NAME` unless `cache_dir` is set: resume point, loudness
  cache and bucket downloads. The bucket cost guard counts per cache folder, so two instances on one bucket can
  together use up to twice the configured share of the free tier;
- its own logs (`logs/NAME/`), PID files (`.radiofull/NAME/`) and systemd units (`radio-NAME.target`).

The main stream (`config.json`, no `instance`) runs exactly as before. Each stream encodes its own video: check that
the machine has the CPU for all of them (`./radiofull-headless.sh --all status`, and the `cpu` figures in the
`WARNING` lines). `radiofull-windows.sh` and `python3 -m livestream.service` only know the main stream.

## Lighter on CPU

- `overlay_fps` (e.g. 15): the text overlays are piped at this rate (~4 MB per frame) and FFmpeg repeats each frame
  until the next one; the typing animations look the same.
- Background frames go from their decoder to the encoder inside the kernel (`os.splice`), not through Python.
- Loudness measurement, overlay pre-rendering and background preparation run at the lowest priority.

## Incidents

Anything that disturbs the stream is logged as one `WARNING` line with its time, its kind, the reason, what
listeners missed, and the machine's state (CPU busy and steal over the last 10 s, load, free memory, swap):

```bash
grep -h WARNING logs/radio.log logs/switcher.log | sort -k3,4     # both logs, in time order
```

```
[music-livestream] WARNING 2026-11-26 21:04:13 radio-restart: FFmpeg exited with code -9. 5.8s of audio still in the encoder is played again: nothing skipped, track1.mp3 resumes at 0:19. | cpu 97% steal 14% load 3.80 mem 412MB free swap 0MB used
```

| Kind | Meaning |
| --- | --- |
| `track-cut` | A track stopped before its end: decoder error, or a truncated/damaged file (decoded vs. expected length). |
| `track-skipped` | A track was not played at all: its download failed, it could not be opened (e.g. no memory to start its decoder) or no audio could be decoded. |
| `audio-error` | The audio mixer failed unexpectedly: it reopens the current track where it was (the next track if it fails twice at the same place) instead of stopping the radio. |
| `music-folder` | The music folder is missing or empty: retried every 30 s. |
| `resume-skipped` | The radio restarted at the same place 3 times: it starts a new track instead of resuming that one. |
| `bucket-download` | Downloading a track from the bucket failed (network, keys, missing object): the track is skipped. |
| `bucket-storage` | The R2 bucket is close to the 10 GB free storage. |
| `slow-next-track` | The next track (opened 20 s before the current one ends) was still not ready over 2 s after it ended (download or disk); the radio may have frozen meanwhile. |
| `radio-restart` | The radio encoder died or stalled and was restarted. The audio still inside it (a few seconds) is played again, so nothing is skipped; the line says where the track resumes, and how much was lost if it was more than the 15 s kept for this. |
| `radio-freeze` / `radio-freeze-end` | The radio produced no frame for 2 s; the second line gives the freeze's total length. |
| `radio-slow` / `radio-slow-end` | The radio ran below 95% of real time over 10 s (CPU too slow): the stream falls behind and will stutter. |
| `radio-lost` | The switcher went to the offline clip because the radio stopped publishing: see the radio log at that time. |
| `output-freeze` / `-freeze-end`, `output-slow` / `-slow-end` | The same for the switcher's encoder towards Restream. |
| `output-restart` | The switcher's encoder was restarted: viewers skip ahead by the time this took. |
| `input-gap` | No data reached the switcher's encoder for over 2 s: the relayed source stalled. |
| `input-jump` | Part of the source never reached the switcher's encoder (dropped upstream): viewers skip ahead by that much. |
| `relay-exit` | The relay of the radio or OBS to the live path exited and is restarted. |

How to read them: a high `steal` means the VPS host is short of CPU (a plan with dedicated vCPUs fixes it); high
`cpu` with low steal means the settings are too heavy for the machine (lower `video_fps`, `video_size` or
`background_size`); `swap` in use means more RAM would help. A `radio-…` incident points at the radio; `output-…`
or `input-…` incidents without one point at the switcher or the upload to Restream. MediaMTX logs its own packet
drops in `logs/mediamtx.log`.
