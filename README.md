# Scrub Manager

A web app for quickly reviewing a video library. Every video gets a short, fast-forward "scrub" preview so you can see what's in it at a glance, then tag or delete it.

## Features

- **Background scanning**: the video directory is rescanned on a timer; new and changed videos are queued automatically
- **Uses Jellyfin trickplay when it exists**: if Jellyfin has saved trickplay tiles next to a video, the preview is built from those in under a second instead of decoding the video
- **Fast ffmpeg fallback**: otherwise, only keyframes are decoded and sampled (about 4 seconds for a 30 minute 1080p video)
- **Previews stored separately**: scrubs go in `SCRUB_DIR`, never in your media folders
- **Retries**: failed previews are retried with increasing delays, and can be retried by hand
- **Tagging, filtering (by name, tag, folder), sorting, deletion**
- **Swipe to sort** (`/swipe`): random videos one at a time; swipe left to delete, right to keep (tags it `keep` so it isn't shown again), with a few seconds to undo a delete
- **Login**: one username and password protects every page and API call
- **Low system impact**: ffmpeg runs at the lowest CPU and IO priority

## Quick start

```bash
./run.sh
```

The first run creates `.env` from `.env.example` and exits so you can edit it. To open the app directly over `http://`, set `BEHIND_HTTPS_PROXY=false`. Then choose a login and start it:

```bash
./run.sh                   # installs dependencies, then stops because there's no login yet
venv/bin/python auth.py    # asks for a username and password, creates secrets.yaml
./run.sh
```

Open http://localhost:5003.

Requires Python 3.9+ and ffmpeg/ffprobe (with libvpx-vp9).

## Configuration

Set in `.env` (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `VIDEO_DIR` | `/var/videos` | Directory scanned recursively for `.mp4 .mkv .avi .mov .m4v` |
| `SCRUB_DIR` | `~/.local/share/trickplay/scrubs` | Where previews are written, mirroring `VIDEO_DIR`'s layout |
| `DATA_DIR` | `./data` | SQLite database (videos, preview status, tags) |
| `MAX_WORKERS` | `1` | Concurrent preview generators |
| `SCAN_INTERVAL` | `900` | Seconds between background scans |
| `MAX_ATTEMPTS` | `5` | Give up on a preview after this many failures |
| `JELLYFIN_TRICKPLAY_INTERVAL` | `10` | Jellyfin's trickplay interval setting, in seconds |
| `PORT` | `5003` | HTTP port |
| `DEBUG` | `false` | Flask debug mode |
| `TRICKPLAY_SECRETS_FILE` | `./secrets.yaml` | Login credentials file |
| `BEHIND_HTTPS_PROXY` | `true` | Only accept connections from an HTTPS reverse proxy. Set to `false` to open the app directly |
| `TRUSTED_PROXIES` | | Addresses the proxy connects from (comma-separated, CIDR allowed). Required when `BEHIND_HTTPS_PROXY` is `true` |

## Login

`venv/bin/python auth.py` creates `secrets.yaml`, which holds the username, a password hash and the key that signs session cookies (see `secrets.example.yaml`). The app won't start without it. To change the password, delete `secrets.yaml`, run the command again and restart; this signs everyone out.

- Everything needs a login except `/login`, `/health` and `/static`. New routes are protected automatically.
- Sessions last 30 days. Logging out clears the cookie in that browser only.
- After 5 failed logins in 5 minutes, that address has to wait.
- POST requests from other sites are refused.

### Behind a reverse proxy

With `BEHIND_HTTPS_PROXY=true`, connections from any address not in `TRUSTED_PROXIES` get `403`, except to `/health`. Check this after deploying, from a machine that isn't the proxy:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://<app host>:<port>/login    # 403: direct access refused
curl -s -o /dev/null -w '%{http_code}\n' https://<public name>/login       # 200: through the proxy
```

If the second one returns `403`, the log shows the address the app saw. In Docker, don't trust the bridge gateway's address without checking the first command still returns `403`: direct connections can arrive from it too.

With `BEHIND_HTTPS_PROXY=false`, the password and cookie cross the network unencrypted.

Run the tests with `venv/bin/python -m unittest discover -s tests -t .`

## Jellyfin trickplay

Jellyfin (10.9+) stores trickplay as JPEG tile sheets. They are only visible to this app when Jellyfin is set to **save trickplay images next to media** (Library settings → "Save trickplay images next to media"), which produces:

```
Film.mkv
Film.trickplay/320 - 10x10/0.jpg, 1.jpg, ...
```

With that setting off, Jellyfin keeps them in its own metadata folder keyed by internal item IDs, and this app falls back to ffmpeg.

If Jellyfin generates trickplay for a video after an ffmpeg preview was made, the next scan swaps the preview for one built from Jellyfin's tiles.

## Previews

- Each second of preview covers 60 seconds of video (a 2 hour film becomes a 2 minute preview)
- 320px wide, VP9 WebM, no audio
- Stored at `SCRUB_DIR/<path relative to VIDEO_DIR>.webm`, e.g. `Films/Film.mkv.webm`
- Written to a `.part` file first, so an interrupted run never leaves a broken preview behind

## Upgrading from the old version

Tags from `data/video_tags.json` are imported into the database on first start. `video_cache.json` and `queue_state.json` are no longer used.

Old previews were written next to the videos as `*_scrub.webm`. They are ignored now; to remove them:

```bash
find "$VIDEO_DIR" -name '*_scrub.webm' -print     # check first
find "$VIDEO_DIR" -name '*_scrub.webm' -delete
```

## API

All need a login (`401` without one), except `GET /health`.

- `GET /api/files` - paginated video list (`page`, `per_page`, `sort`, `name`, `tag`, `folder`)
- `GET /api/folders` - folders containing videos, relative to `VIDEO_DIR`
- `GET /api/random` - random videos not tagged `keep` (`count`, `folder`), for the swipe page
- `GET /api/scrub?path=` - preview video, or `202` with its status if it isn't ready
- `GET /api/original?path=` - original video file
- `GET /api/status` - preview counts, last scan, configuration
- `POST /api/scan` - scan now
- `POST /api/retry` - requeue failed previews
- `GET /api/tags`, `POST /api/tag` - list tags; add/remove a tag (`filepath`, `tag`, `action`)
- `POST /api/delete` - delete a video and its preview (`filepath`)

Paths must be videos the scanner found inside `VIDEO_DIR`.
