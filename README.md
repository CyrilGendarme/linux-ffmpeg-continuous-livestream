# Radio livestream

Streams the tracks of a music folder (all subfolders are scanned) over looping background videos, with cover art and track titles.

## Quick start

1. Install: `pip install -r requirements.txt` (plus `ffmpeg`, and MediaMTX at `mediamtx/mediamtx`).
2. Copy `config.example.json` to `config.json`, then fill in your music folder, background videos and stream key
   (see [Configure](#configure)).
3. Start: `./radiofull-headless.sh start`
4. Check: `./radiofull-headless.sh status` and `./radiofull-headless.sh logs radio`
5. Stop: `./radiofull-headless.sh stop`

Always start and stop it as the same user (not once as `rdpuser` and once with `sudo`).

## Requirements

- Linux, `python3`, `ffmpeg` + `ffprobe`
- `pip install -r requirements.txt`
- The MediaMTX binary at `mediamtx/mediamtx`

## Configure

Copy `config.example.json` to `config.json` and set at least:

```json
{
  "media_source": "local",
  "music_dir": "/home/user/radio_music/",
  "background_videos": "videos/loop 1.mp4, videos/loop 2.mp4",
  "rtmp_url": "rtmp://127.0.0.1:1935/radio",
  "output_url": "rtmp://live.restream.io/live/YOUR_KEY"
}
```

`media_source` says where the tracks come from: `"local"` (the `music_dir` folder) or `"r2"` (a bucket, see
[Tracks in a bucket](#tracks-in-a-bucket-cloudflare-r2-or-s3)). Switching is a one-word change and a radio restart;
the other side's settings can stay in the file. Left out, the bucket is used when `r2_bucket` is set.

`background_videos` is a comma-separated list (or a JSON list), played in the listed order and looped. The videos are prepared once at startup. A single `background_video` also works.

`background_mode` says when the next video starts (both fade through black):

- `"per_track"` (default): on each track change; each video loops while its track plays.
- `"sequence"`: when the current video ends, whatever the music does; each video plays once, then the next one.

Both settings apply while the radio is running: edit the config file and it switches without a restart.

## Tracks in a bucket (Cloudflare R2 or S3)

With `"media_source": "r2"`, the tracks come from a bucket instead of `music_dir`. The radio lists it at startup (and saves the list, so it
can restart without network), downloads each next track in full while the current one plays, and keeps only the
previous, current and next tracks on disk. Install the dependency first: `pip install -r requirements.txt` (boto3).

1. Create the bucket and two keys: **read-only** for the server, **read & write** for uploading from your computer.
2. Fill in the bucket settings in `config.json` (empty `r2_endpoint` = Cloudflare R2):

   ```json
   {
     "media_source": "r2",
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
4. Restart the radio: its log shows `Bucket: N track(s) in bucket …`. `music_dir` stays in the config (`r2_push.py`
   uploads from it) but is not played; set `"media_source": "local"` to play it again.

Cost guard: every request is counted per month in the cache folder, and the radio stops calling the bucket at 90%
of R2's free tier (900k list and 9M download requests); one download per track, none when it is still on disk.
With R2, the push also stops before the bucket would exceed 9 GB (free storage: 10 GB). A failed download skips
that track (`WARNING bucket-download` then `track-skipped`).

## Run

```bash
./radiofull-headless.sh          # start (add: stop | restart | status | logs radio)
```

Logs are in `logs/`. With passwordless sudo, `start` also raises the pipeline's priority (nice -20, the highest) and shields it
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

## Send one stream to several platforms

Easiest: `./streams.sh add main youtube` (see [the terminal manager](#manage-streams-and-destinations-from-the-terminal)).
By hand: in `config.json`, put all the stream URLs in `output_url`, as a list:

```json
"output_url": [
  "rtmp://live.restream.io/live/KEY_1",
  "rtmp://a.rtmp.youtube.com/live2/KEY_2"
]
```

Then restart: `./radiofull-headless.sh restart`. That's all.

If one platform fails, only that one is retried; the others keep streaming. In the logs it shows as
`WARNING output-forward-restart`.

> How it works: the video is encoded once, then copied to each URL (no extra CPU, a bit more upload).
> With a single URL nothing changes.

### Turn a destination off and on (show page)

The show page (`/show/`) lists the destinations, with their keys hidden, and a switch for each. Off: that platform
is no longer sent to; the encoder and the other destinations keep running. It applies within a second, with no
restart (the switcher watches `output_off` in the config file). It needs two or more destinations: with only one,
the stream goes to it directly. Adding or removing a destination still means `./streams.sh` and a restart.
`./streams.sh dest NAME` marks the ones turned off with `(off)`.

### Title, description and thumbnail without Restream

The show page's "Stream channels (direct)" card sets them on each platform through its own API:

| Platform | Title | Description | Thumbnail |
|---|---|---|---|
| YouTube | yes (max 100 characters, no `<` `>`) | yes | yes (JPEG/PNG, max 2 MB; the channel must be verified) |
| Twitch | yes (max 140) | no such thing | no: Twitch makes its own |
| Kick | yes | no | no |
| Facebook, Rumble, Mixcloud | no API for this: set them on their sites | | |

On YouTube it changes the live broadcast (the one on air, else the next scheduled one), so the stream has to reach
YouTube first. Set up each platform once:

1. Create an OAuth app with the redirect URI `https://<this server>/channels/<platform>/callback/`
   (`youtube`, `twitch` or `kick`):
   - **YouTube**: [Google Cloud console](https://console.cloud.google.com/apis/credentials): enable the YouTube
     Data API v3, then create an OAuth client ID of type "Web application". On the OAuth consent screen, set the
     publishing status to **In production**: while it is "Testing", Google ends the connection after 7 days.
     Google then shows an "unverified app" warning when you connect; that is expected for your own app.
   - **Twitch**: [dev.twitch.tv/console/apps](https://dev.twitch.tv/console/apps), category "Broadcaster Suite",
     client type "Confidential".
   - **Kick**: [kick.com/settings/developer](https://kick.com/settings/developer).
2. Enter its client ID and secret in the web editor (`/config/`, "Channels" section).
3. On the show page, enter the admin secret, Load, then "Connect" on that platform.

Behind a proxy, or if the page is opened by another address than the public one, set `CHANNELS_REDIRECT_BASE`
(e.g. `https://radio.example.com`) for the control API. The tokens are kept in `.certs/channels.json` (mode 0600,
`CHANNELS_STATE_PATH`). YouTube API quota: each page load costs ~2 units, each title or thumbnail change ~50, out of
10,000 a day.

## Run several streams at the same time

Each stream is fully independent (its own music, videos, stream key, logs). The first stream is `config.json`, as
usual. For each extra stream:

1. Create it: `./streams.sh new second` (any short lowercase name)
2. Add where it goes: `./streams.sh add second youtube` (or another platform, see below)
3. Start it: `./streams.sh start second`

`new` copies the main stream's settings, so it plays the same music and videos until you change them in
`config.second.json`. By hand instead: copy `config.json` to `config.second.json` and add `"instance": "second"`
and `"mediamtx_port_offset": 10` (a different number for each extra stream: 10, 20, 30...).

Everyday commands:

```bash
./radiofull-headless.sh --instance second status     # or stop, restart, logs radio
./radiofull-headless.sh --all start                  # start every stream (also: stop, status, restart)
./radiofull-headless.sh instances                    # list the streams
```

To start a stream at boot: `./radiofull-headless.sh --instance second install-systemd`.

Good to know:

- Each stream does its own video encoding: check with `top` that the machine copes with all of them.
- OBS for that stream: use port 1935 + the offset, e.g. `rtmp://SERVER:1945/laptop` for offset 10.
- The extra configs (`config.*.json`) are not committed to git: they contain stream keys.

> Details: each extra stream gets its own MediaMTX (`mediamtx/instances/NAME/`, ports 1935/8554/9997 + offset),
> cache folder (`instances/NAME` inside `cache_dir`), logs (`logs/NAME/`) and
> systemd units (`radio-NAME.target`). Two streams on the same bucket each count their own requests, so together
> they can use up to twice the configured share of the free tier. `radiofull-windows.sh` and
> `python3 -m livestream.service` only run the main stream.

## A stream of videos, one after the other (no overlay)

A stream can also play video files as they are, with their own sound: no overlay, no background, no music. Handy
for a second channel next to the radio.

1. Create it from a folder of videos (subfolders included):

   ```bash
   ./streams.sh new films --playlist /home/radio/videos
   ```

   or from a folder of the bucket: `./streams.sh new films --playlist bucket:videos/` (the bucket settings are
   copied from the main stream).
2. Add where it goes: `./streams.sh add films youtube`
3. Start it: `./streams.sh start films`

The videos are shuffled and each one plays once per round. After a restart it carries on with the video that was
playing. Any size, frame rate or format FFmpeg can read works; everything goes out at the stream's `video_size` and
`video_fps` (black bars where the shape differs). A file that cannot be played is skipped (`WARNING playlist-skip`).

> CPU: the video is encoded once, with no overlay to draw, so a playlist costs less than the radio. The file being read is decoded and resized too: smaller files, or a smaller `video_size`, cost less.
> In the config this is `"mode": "playlist"` with `"media_source": "local"` and `"video_dir"` (or `"r2"`, the bucket
> settings and `r2_prefix`).

## Manage streams and destinations from the terminal

`./streams.sh` sets up the streams and where they are sent (platform + stream key). Everything else (music,
videos, overlay) stays in the web editor.

Run it without anything for a simple menu:

```bash
./streams.sh
```

Or use one command at a time:

```bash
./streams.sh list                      # all streams: port, running or not, destinations
./streams.sh new second                # new stream, copied from the main one (without its stream keys)
./streams.sh add second youtube        # asks for the YouTube stream key (typed hidden)
./streams.sh add second rtmp://host/app/KEY   # any other platform: the full URL
./streams.sh dest second               # its destinations (keys hidden)
./streams.sh remove second 1           # remove destination number 1
./streams.sh start second              # also: stop, restart, status
./streams.sh delete second             # stop it and remove its config
```

Platforms known by name: `restream`, `youtube`, `twitch`, `facebook`, `mixcloud`, `kick`, `rumble`. The stream called `main` is
`config.json`.

Kick and Rumble also ask for the stream URL shown in their dashboard, then the key:

- **Kick**: creator dashboard, Settings > Stream URL & Key. Paste the stream URL as shown; it is sent over RTMPS on
  port 443 (`:443/app` is added when missing). The host differs between accounts, so there is no default.
- **Rumble**: rumble.com/live > Get the Streamer Configuration. Enter keeps `rtmp://rtmp.rumble.com/live`. Use the
  static stream key if your account has one: a per-event key stops working after that event.

Without the menu: `./streams.sh add main kick --server rtmps://….live-video.net` (the key is then asked, hidden).
After changing the destinations of a running stream, restart it. Each save keeps the previous file as `.bak`.

## Lighter on CPU

- The video is encoded once. The radio encodes the outgoing stream itself (`video_bitrate`, `video_preset`,
  keyframes), and the switcher copies it to Restream without re-encoding. OBS, while it is on air, is encoded by the
  switcher to the same format (size, frame rate, codec settings); so is the offline clip. Changing a video setting
  needs a restart of the whole pipeline (`./radiofull-headless.sh restart`), so the offline clip is rebuilt to match.
- `overlay_fps` (e.g. 15): the text overlays are piped at this rate (~4 MB per frame) and FFmpeg repeats each frame
  until the next one; the typing animations look the same.
- Background frames go from their decoder to the encoder inside the kernel (`os.splice`), not through Python.
- `"background_raw_cache": true` trades RAM for CPU: each background loop is decoded once into a raw file (cache
  folder) that the system keeps in RAM, and played from there with no decoder: about 15% of a CPU core less. Size:
  ~1.4 MB per frame at the default `background_size` 1280x720, so ~0.75 GB for an 18 s loop at 30 fps (2.25x at
  1920x1080). Raw files of loops no longer in the playlist are deleted.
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
| `radio-drift` / `output-drift` (and `-drift-end`) | The stream's time is 3 s or more behind (or ahead of) real time since that encoder or output started, reported again every further 10 s. A slight slowness (99%) never triggers `radio-slow` but adds up to 36 s per hour; a platform then places viewers who join on a stale point: a second of picture, a spinner, then a jump to a later track. Viewers already watching notice nothing. Once the stream is `drift_resync` seconds behind (10 by default, 0 = never), it is put back on real time: through the switcher, its output moves its timestamps forward at the next keyframe (`output-resync`; MediaMTX keeps `/live` continuous, so restarting the radio would not help). That fallback is rare: the radio leaves `track_gap_seconds` of silence between tracks (3 by default), and the switcher catches up there as soon as it is 0.3 s behind (an `Output ... caught up during a silence` line, no warning). The switcher publishes its lag in `cache_dir/output-lag.json`, and the radio shortens that silence by as much (`Silence before ... shortened to`, down to 0.8 s): the pause heard stays the same length. FFmpeg's realtime filters also catch up after a stall themselves (`limit=60`; their default, 2 s, kept every longer stall in the stream for good). A radio publishing directly restarts its encoder instead (`radio-restart`, the queued audio is replayed: nothing is skipped). |
| `output-freeze` / `-freeze-end` | The switcher sent nothing towards Restream for over 2 s (upload blocked, or the source stalled). |
| `output-restart` | The switcher's output to Restream was restarted: viewers skip ahead by the time this took. |
| `input-gap` | No data reached the switcher's encoder for over 2 s: the relayed source stalled. |
| `input-jump` | Part of the source never reached the switcher's encoder (dropped upstream): viewers skip ahead by that much. |
| `relay-exit` | The relay of the radio or OBS to the live path exited and is restarted. |

How to read them: a high `steal` means the VPS host is short of CPU (a plan with dedicated vCPUs fixes it); high
`cpu` with low steal means the settings are too heavy for the machine (lower `video_fps`, `video_size` or
`background_size`); `swap` in use means more RAM would help. A `radio-…` incident points at the radio; `output-…`
or `input-…` incidents without one point at the switcher or the upload to Restream. MediaMTX logs its own packet
drops in `logs/mediamtx.log`.
