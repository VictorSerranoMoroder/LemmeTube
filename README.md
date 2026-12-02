# LemmeTube

Self-hosted YouTube downloader with a web dashboard. Paste a link, watch the
progress live, **start watching the video in the built-in player while it is
still downloading**, and keep a persistent history of your downloads.

## Overview

**Main features**

- Downloads the best available quality (video + audio merged into MP4) with yt-dlp.
- Web dashboard with live progress (Server-Sent Events), cancel, delete, retry.
- Built-in video player that streams a video *while it downloads* and plays
  finished videos with seeking.
- Persistent job history in SQLite: restarts keep completed downloads and
  history, and interrupted downloads are recovered safely.
- Limits for small hardware: concurrent downloads, queue length, file size.
- Username/password login (scrypt password hashes and sessions stored in the
  SQLite database, so accounts persist with the database volume).
- Hardened for use on a private network (see [Security](#security)).

**Technology stack:** Python 3.11, FastAPI, Uvicorn, yt-dlp, FFmpeg, Node.js
(JavaScript runtime required by yt-dlp for YouTube), SQLite, and a dependency-free
HTML/CSS/vanilla-JS frontend. Packaged as a Docker image with Docker Compose.

## Deployment

### Requirements

- Docker Engine 24+ with the Compose plugin (`docker compose version`).
- About 1 GB for the image, plus disk space for your videos.
- Outbound HTTPS access to YouTube.

### Start

    git clone <this repository> lemmetube && cd lemmetube
    docker compose up --build -d
    docker compose ps          # STATUS should become "healthy" within ~30 s
    docker compose logs -f     # follow the application logs (Ctrl+C to stop following)

Open `http://<server-ip>:8000/`. On the first visit you are asked to **create
your account** (username + password, at least 8 characters). Alternatively,
create it at startup with `ADMIN_USERNAME` / `ADMIN_PASSWORD` in `.env`, or with
the [user management CLI](#user-accounts):

    # .env (next to docker-compose.yml)
    ADMIN_USERNAME=admin
    ADMIN_PASSWORD='my long passphrase'   # single quotes: $ and spaces are kept as-is

Then `docker compose up -d` (recreates the container with the new values). Notes:

- Compose expands `$VAR` inside unquoted or double-quoted `.env` values, so a
  password such as `pa$$w0rd` would silently become `pa$w0rd`. **Wrap the
  password in single quotes.** Check what the container receives with
  `docker compose config | grep ADMIN_`.
- `ADMIN_PASSWORD` is authoritative while it is set: if the account already
  exists (e.g. created first in the web UI) or you change the value, the stored
  password is replaced at the next start and that account's sessions are signed
  out. Remove `ADMIN_PASSWORD` from `.env` to manage the password from the CLI
  instead.
- The password must be at least 8 characters; otherwise the container exits
  with `Invalid ADMIN_USERNAME / ADMIN_PASSWORD` in `docker compose logs`.

### Port configuration

The container listens on `PORT` (default `8000`) and Compose publishes it on
`HOST_PORT` (default `8000`) of `BIND_ADDRESS` (default `0.0.0.0`, all interfaces).
Put overrides in a `.env` file next to `docker-compose.yml`:

    HOST_PORT=8080            # http://<server-ip>:8080/
    BIND_ADDRESS=127.0.0.1    # only reachable from the Docker host itself

### Volume configuration

| Volume      | Mounted at        | Selected by        | Contents                          |
|-------------|-------------------|--------------------|-----------------------------------|
| `downloads` | `/data/downloads` | `DOWNLOADS_VOLUME` | Videos, one folder per download   |
| `database`  | `/data/database`  | `DATABASE_VOLUME`  | `downloads.db` (SQLite, WAL mode): download jobs, **user accounts (password hashes)** and login sessions |

By default both are Docker named volumes, created automatically with the right
ownership; they survive `docker compose down`, rebuilds and upgrades (only
`docker compose down -v` deletes them).

To keep the data in **host directories (bind mounts)** instead, set the paths in
`.env`: no edit of `docker-compose.yml` is needed. The directories must exist
and be writable by the container user (UID/GID `1000` by default, configurable
with the `APP_UID` / `APP_GID` build arguments):

    mkdir -p ./data/downloads ./data/database
    sudo chown -R 1000:1000 ./data
    # .env
    DATABASE_VOLUME=./data/database
    DOWNLOADS_VOLUME=./data/downloads

The database directory is also declared as a `VOLUME` in the image, so with
plain `docker run` mount it the same way:
`docker run -v lemmetube-db:/data/database -v lemmetube-videos:/data/downloads ...`
(or `-v "$PWD/data/database:/data/database"`).

### Updating

YouTube changes frequently; a failing download is most often fixed by a newer
yt-dlp. To update:

    git pull                                   # new application version, if any
    # optionally bump yt-dlp[default]==... in requirements.txt
    docker compose build --pull
    docker compose up -d

Volumes are untouched by rebuilds. Running downloads are interrupted by the
restart (see [Interrupted downloads](#interrupted-downloads)).

## Configuration

All settings are environment variables (set in `docker-compose.yml` or `.env`).

| Variable                   | Default (app)                  | Default (Compose)                       | Description |
|----------------------------|--------------------------------|-----------------------------------------|-------------|
| `DOWNLOAD_DIR`             | `downloads`                    | `/data/downloads`                       | Where videos are stored: `<dir>/<job id>/<title>.mp4`; in-progress files in `<dir>/.tmp/`. |
| `DATABASE_URL`             | `sqlite:///<DOWNLOAD_DIR>/.lemmetube.db` | `sqlite:////data/database/downloads.db` | SQLite database file. `sqlite:///relative.db` or `sqlite:////absolute/path.db`. The directory is created automatically. |
| `MAX_CONCURRENT_DOWNLOADS` | `2`                            | `2`                                     | Downloads running at the same time (1–16). Others wait as *queued*. |
| `MAX_QUEUED_DOWNLOADS`     | `20`                           | `20`                                    | Maximum queued + running downloads; more requests get HTTP 429. |
| `MAX_DOWNLOAD_SIZE`        | `4G`                           | `0`                                     | Per-video size limit in bytes or with a unit (`500M`, `2G`). `0` = unlimited. |
| `LIVE_STREAMING`           | `true`                         | `true`                                  | Download through FFmpeg into a streamable MP4 so videos can be watched while downloading. `false` uses yt-dlp's regular downloader (playable only once complete). |
| `ALLOW_PUBLIC_CLIENTS`     | `false`                        | `false`                                 | Allow requests from public IP addresses. By default only loopback, private (RFC 1918/ULA), link-local and CGNAT/VPN (100.64.0.0/10) clients are served. |
| `TRUSTED_HOSTS`            | *(empty: any)*                 | *(empty)*                               | Comma-separated allowed `Host` names, e.g. `nas.lan,192.168.1.10,*.home.arpa`. Recommended: protects against DNS rebinding. |
| `HOST`                     | `0.0.0.0`                      | `0.0.0.0`                               | Listen address inside the container. |
| `PORT`                     | `8000`                         | `8000`                                  | Listen port inside the container. |
| `LOG_LEVEL`                | `INFO`                         | `INFO`                                  | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `LOG_FORMAT`               | `text`                         | `text`                                  | `text`, or `json` for one JSON object per line (for log collectors). |
| `AUTH_ENABLED`             | `true`                         | `true`                                  | Require a login. `false` turns authentication off entirely (only for trusted single-user setups). |
| `ADMIN_USERNAME`           | *(empty)*                      | *(empty)*                               | Account created at startup if it does not exist yet. |
| `ADMIN_PASSWORD`           | *(empty)*                      | *(empty)*                               | Password for `ADMIN_USERNAME` (min. 8 characters). Applied at every start (an existing account's password is reset to it if different). Only its hash is stored; remove it from `.env` once the account exists to manage the password elsewhere. Single-quote it in `.env` if it contains `$`. |
| `ADMIN_PASSWORD_FILE`      | *(empty)*                      | —                                       | Read the password from a file instead (Docker secrets), e.g. `/run/secrets/lemmetube_admin`. |
| `SESSION_TTL_HOURS`        | `720` (30 days)                | `720`                                   | Lifetime of a login session (1–8760). |
| `COOKIE_SECURE`            | `false`                        | `false`                                 | Mark the session cookie `Secure`. Set to `true` when served through an HTTPS reverse proxy (automatic when the app itself sees `https`). |

Compose-only variables: `HOST_PORT` (published port, `8000`), `BIND_ADDRESS`
(`0.0.0.0`), `APP_UID`/`APP_GID` (build arguments, `1000`), `DATABASE_VOLUME` /
`DOWNLOADS_VOLUME` (volume name or host path, see [Volume configuration](#volume-configuration)).

## Storage

- **Videos:** volume `downloads` → `/data/downloads/<job id>/<title>.mp4`.
  Incomplete downloads live in `/data/downloads/.tmp/` and are removed on
  failure, cancellation and every start.
- **Database:** volume `database` → `/data/database/downloads.db` (plus
  `-wal`/`-shm` files while running). It stores job ids, URLs, titles,
  thumbnails, duration, status, progress, file names, sizes, timestamps and
  errors. File paths are stored relative to `DOWNLOAD_DIR`. The same file holds
  the `users` table (username, scrypt password hash, timestamps) and the
  `sessions` table (SHA-256 digests of session tokens, expiry). The file is
  created with mode `0600`.

### Backup

Stop the service for a consistent copy (a few seconds):

    docker compose stop
    docker run --rm -v lemmetube_downloads:/d -v lemmetube_database:/db -v "$PWD":/backup \
        debian:stable-slim tar czf /backup/lemmetube-backup.tar.gz -C / d db
    docker compose start

With bind mounts (`DATABASE_VOLUME` / `DOWNLOADS_VOLUME`), stop the service and
copy the host directories instead, e.g. `tar czf lemmetube-backup.tar.gz data/`.
The database backup includes the user accounts and sessions.

The volume names are prefixed with the Compose project name (the directory
name by default); check them with `docker volume ls`. Backing up only the
database is enough to keep the history; without the videos, completed entries
report that the file is no longer available.

### Restore

    docker compose down
    docker run --rm -v lemmetube_downloads:/d -v lemmetube_database:/db -v "$PWD":/backup \
        debian:stable-slim sh -c "rm -rf /d/* /d/.tmp /db/* && tar xzf /backup/lemmetube-backup.tar.gz -C / && chown -R 1000:1000 /d /db"
    docker compose up -d

## Usage

A **How to use** guide is built into the app: press **Help** (the `?` button in
the header) or the *How to use* link in the footer, or open
`http://<server-ip>:8000/#how-to-use`. It covers downloading, the player, and
installing the app on phones and computers. The same information follows.

Open `http://<server-ip>:8000/` in a browser on the same network and sign in.
Sessions last `SESSION_TTL_HOURS` (30 days by default) and survive server
restarts; **Sign out** in the header ends the session on the server.

- **Add a download:** paste a YouTube video link (`youtube.com/watch?v=…`,
  `youtu.be/…`, Shorts, embeds) and press *Download*. Playlists and live
  streams are not supported.
- **Active downloads** show progress, speed and remaining time. Press
  **Watch now** to open the built-in player while the video is downloading
  (seeking is available once it finishes). **Cancel** stops it.
- **Completed:** **Play** in the browser (with seeking), **Download** the file
  to your device, or **Delete** it from the server.
- **Failed & cancelled:** shows the reason; **Retry** queues the same video again.
  Entries marked *Interrupted* were running when the server stopped.

### On a phone

The dashboard is built for touch screens: large tap targets, no zoom-on-focus,
safe-area support for notched screens, a **Paste** button next to the link
field, and a bottom-sheet player (full height in landscape).

- **Install it** on the home screen to run it as a full-screen app (see
  [Installing on a phone or computer](#installing-on-a-phone-or-computer)).
  Once installed on Android, LemmeTube appears in the **share sheet**: share a
  video from the YouTube app and the link is filled in, ready for *Download*.
- **Screen off / background playback:** phones normally pause a video when the
  screen turns off. The player hands playback over to an audio-only stream at
  the same position, so the sound keeps going, and switches back to the video
  when you return. Play/pause and ±10 s skip are available from the lock screen
  and notification (Media Session), with the video thumbnail as artwork.
- **Audio only:** the *Audio only* toggle in the player plays just the sound
  (remembered between sessions). It is the most reliable way to listen with the
  screen off. On iPhone the player unlocks the audio element when you start
  playback so Safari allows the hand-over; if Safari still refuses it, press
  play on the lock screen once.
- **Pop out:** picture-in-picture, a floating video window that stays on top
  of other apps. Uses the standard Picture-in-Picture API (Chrome on Android
  and desktop, desktop Safari) or WebKit's presentation mode (Safari on
  iPhone/iPad). Pressing it in *Audio only* switches back to the video and pops
  it out once loaded. Chrome may also pop the video out automatically when you
  leave the page (Media Session `enterpictureinpicture` /
  `autopictureinpicture`). While popped out the video keeps playing in the
  background; pausing or closing the floating window stops playback instead of
  starting the audio hand-over.

Background playback is still subject to the phone's battery-saver settings. While a video is still downloading, the audio hand-over
restarts the stream and catches up to the current position silently.

### Installing on a phone or computer

LemmeTube is a web app (PWA): it is added to the home screen from the browser,
not installed from an app store. Sign in first, then:

**Android (Chrome)**

1. Open `http://<server-ip>:8000/` in Chrome and sign in.
2. Tap the **⋮** menu → **Install app** (or **Add to Home screen**) → **Install**.
3. Start **LemmeTube** from the home screen or app drawer.

Samsung Internet: *≡ → Add page to → Home screen*. Firefox: *⋮ → Install*.

**iPhone / iPad (Safari)**

1. Open the page in Safari and sign in.
2. Tap **Share** (square with an arrow) → **Add to Home Screen** → **Add**.
3. Start **LemmeTube** from the home screen. Home-screen apps on iOS keep their
   own cookies, so you sign in once more the first time.

Since iOS 16.4, Chrome, Edge and Firefox on iOS offer *Add to Home Screen* in
their share menu too. iOS web apps cannot receive shares: in YouTube use
*Share → Copy link*, then the paste button in LemmeTube.

**Desktop (Chrome / Edge)**

Click the install icon at the right end of the address bar, or use the menu:
*Cast, save and share → Install page as app* (Chrome), *Apps → Install this
site as an app* (Edge).

**Share from the YouTube app (Android)**

Once installed: open a video in YouTube → **Share** → **LemmeTube** (under
*More* the first time) → the link is pre-filled → **Download**.

**Plain HTTP vs HTTPS.** Browsers only fully install web apps from a secure
origin (`https://`, or `localhost`). Over `http://<server-ip>` Android Chrome
falls back to a home-screen *shortcut*: it opens full screen and works the
same, but LemmeTube does **not** appear in the share sheet, and desktop
browsers may not offer *Install*. iOS *Add to Home Screen* works either way.
For the full install, serve LemmeTube over HTTPS, e.g. with a reverse proxy
holding a valid certificate or `tailscale serve` (see [Security](#security);
set `COOKIE_SECURE=true` there).

The REST API is documented at `/docs` (after signing in). Every endpoint except
`/api/health` and `/api/auth/*` requires authentication: the browser session
cookie, or HTTP Basic credentials for scripts:

    curl -u alice:'my password' http://<server-ip>:8000/api/downloads
    curl -u alice:'my password' -H 'Content-Type: application/json' \
         -d '{"url": "https://youtu.be/dQw4w9WgXcQ"}' http://<server-ip>:8000/api/downloads

| Method   | Path                          | Description |
|----------|-------------------------------|-------------|
| GET      | `/api/auth/status`            | `{auth_enabled, authenticated, username, setup_required}` |
| POST     | `/api/auth/login`             | `{"username", "password"}` → sets the session cookie; 401 wrong credentials; 429 too many attempts |
| POST     | `/api/auth/logout`            | Revokes the session and clears the cookie |
| POST     | `/api/auth/setup`             | Create the first account (only while none exists; 409 afterwards) |
| POST     | `/api/auth/password`          | `{"current_password", "new_password"}` → 204; signs out the user's other sessions |
| POST     | `/api/downloads`              | `{"url": "..."}` → 201 job; 422 invalid URL; 429 queue full; 503 shutting down / database unavailable |
| GET      | `/api/downloads`              | All jobs, newest first |
| GET      | `/api/downloads/{id}`         | Job: status, progress, speed (B/s), eta (s), error, `streamable`, ... |
| DELETE   | `/api/downloads/{id}`         | Active job → cancelled; finished job → record and file deleted |
| GET      | `/api/downloads/{id}/events`  | Server-Sent Events: `job` snapshots, `deleted`; ends at a terminal state |
| GET/HEAD | `/api/downloads/{id}/file`    | Completed file as attachment (409 if not available) |
| GET      | `/api/downloads/{id}/stream`  | Inline video for the player: the growing file while downloading (when `streamable`), the finished file with range requests afterwards |
| GET      | `/api/health`                 | `ok`/`degraded`, dependencies (FFmpeg, Node.js, yt-dlp, database), limits, job counts |

Job states: `pending` (queued), `downloading`, `completed`, `failed`,
`cancelled`, `interrupted`.

### User accounts

Accounts are managed with `src/manage_users.py` (works while the server runs,
against the same database):

    docker compose exec lemmetube python src/manage_users.py list
    docker compose exec lemmetube python src/manage_users.py add alice        # prompts for the password
    docker compose exec lemmetube python src/manage_users.py passwd alice     # reset; signs alice out everywhere
    docker compose exec lemmetube python src/manage_users.py delete alice
    echo 'a-long-password' | docker compose exec -T lemmetube python src/manage_users.py add bob --password-stdin

Forgot the only password? Run `passwd` as above. All accounts have the same
rights.

### Command line

The image also contains a CLI using the same engine:

    docker compose run --rm lemmetube python src/download_youtube.py \
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --output-dir /data/downloads --resolution 720p

## Troubleshooting

Start with `docker compose ps` (health), `docker compose logs --tail 100 lemmetube`
and `curl http://localhost:8000/api/health`.

- **FFmpeg** — health shows `"ffmpeg": false`: the image was not built from this
  Dockerfile or FFmpeg is missing on a bare-metal install (`apt install ffmpeg`).
  If a video fails with a codec error, set `LIVE_STREAMING=false`; LemmeTube
  already falls back automatically when FFmpeg cannot write the codecs to MP4.
- **Node.js** — health shows `"nodejs": false`, or downloads fail with
  "Sign in to confirm you're not a bot" / signature or n-challenge errors: yt-dlp
  needs Node.js 20+ (`node --version`). Rebuild the image.
- **yt-dlp** — "No downloadable format", "HTTP Error 403", or errors right after
  YouTube changes: update yt-dlp (see [Updating](#updating)). Private, members-only,
  age-restricted and region-locked videos cannot be downloaded.
- **Network connectivity** — "Could not reach YouTube" / "timed out" / "stalled":
  check DNS and outbound HTTPS from the container:
  `docker compose exec lemmetube python -c "import urllib.request;print(urllib.request.urlopen('https://www.youtube.com').status)"`.
  Behind a proxy, set `HTTPS_PROXY` in the environment.
- **Permissions** — health shows `"download_dir_writable": false` or
  `"database": false`, logs show `Permission denied`: bind-mounted directories
  must be owned by UID/GID 1000 (or the `APP_UID`/`APP_GID` you built with):
  `sudo chown -R 1000:1000 ./data`. Named volumes need no action.
- **Interrupted downloads** — <a id="interrupted-downloads"></a>downloads that
  were running when the container stopped or crashed are marked *Interrupted*
  and their partial files are deleted; press **Retry** to start them again.
  Queued downloads that had not started yet resume automatically on start.
  Interrupted downloads are not restarted automatically to avoid crash loops.
- **Insufficient storage** — downloads fail with "File system error: No space
  left on device". Free space (`docker system df`, delete old videos in the UI)
  or set `MAX_DOWNLOAD_SIZE`. Incomplete files in `.tmp` are removed
  automatically. If the disk was full while SQLite was writing, the database
  recovers on the next start (WAL journal).
- **Login** — "Too many failed login attempts" (429): 10 failures per username
  or client address within 15 minutes lock logins for the rest of that window;
  wait, or restart the container to clear the counter. Lost password: see
  [User accounts](#user-accounts). Logged out after every restart: the database
  volume is not persistent (check `DATABASE_VOLUME` / `docker compose config`).
  A 503 "user database is unavailable" means the database could not be opened
  (see *Permissions*); the app then refuses all requests rather than running
  unprotected.
- **"Access is restricted to the local network" (403)** — the request came
  from a public IP address. Use the service from your LAN/VPN, or see below.
- **Player shows "cannot be played"** — the browser does not support the
  video codec (e.g. AV1/VP9 on older Safari). Use **Download** and a local player.

## Security

LemmeTube is designed for **a few trusted users on a private network**. Every
page and API endpoint (except the health probe and the login page/endpoints)
requires a login.

Authentication:

- Passwords are hashed with **scrypt** (N=2^15, r=8, p=1, random 16-byte
  salt, standard library `hashlib`) and only the hash is stored in the
  database; hashes are upgraded transparently if the cost parameters are raised.
  Verification is constant-time, and unknown usernames cost the same time as
  wrong passwords.
- Sessions are random 256-bit tokens in an `HttpOnly`, `SameSite=Lax` cookie
  (`Secure` with `COOKIE_SECURE=true` or HTTPS); the database only stores their
  SHA-256, so a copy of the database cannot be used to log in. Sessions expire
  after `SESSION_TTL_HOURS`, are revoked on logout, and a password change or
  reset signs out the other sessions. A new session is issued at each login.
- Failed logins are throttled per username and per client address.
- Credentials never appear in URLs: the login form is sent with `POST` (also
  when submitted before its script has loaded), and any `username` / `password`
  query parameters reaching the server are stripped with a redirect, so they do
  not end up in browser history, logs or `Referer` headers.
- First-run setup (`/api/auth/setup`) only works while no account exists. On a
  network you do not fully trust, create the account with `ADMIN_USERNAME` /
  `ADMIN_PASSWORD` (or the CLI) before exposing the port.
- If the user database cannot be opened, requests are refused (503): the
  service fails closed.
- `AUTH_ENABLED=false` disables all of this; then anyone who can reach the
  port can download videos to your disk, watch and delete them.

Other protections:

- Only single YouTube video URLs (http/https, known YouTube hosts, valid video
  id, no credentials/ports) are accepted; the URL is normalised before it reaches
  yt-dlp, and no user-supplied yt-dlp options exist.
- Files are named by the server; titles are sanitised; every served or deleted
  path is resolved and checked to stay inside the job's own directory;
  job ids must be 32-hex-character ids known to the database.
- FFmpeg only accepts http(s) inputs (`file:` is excluded from its protocol
  whitelist).
- Requests from public IP addresses are rejected unless `ALLOW_PUBLIC_CLIENTS=true`.
- Cross-site state-changing requests are rejected (Origin / Sec-Fetch-Site
  checks); no CORS headers are sent; `TRUSTED_HOSTS` blocks DNS rebinding.
- Content-Security-Policy, `X-Frame-Options: DENY`, `nosniff`,
  `Referrer-Policy: no-referrer` and related headers.
- Internal errors return a generic message; paths and secrets are never in API
  responses.
- Limits: concurrent downloads, queue length, file size, URL length.
- The container runs as an unprivileged user with a read-only root filesystem,
  all Linux capabilities dropped and `no-new-privileges`.

**Do not expose the service to the public internet** (no port forwarding on
your router) without TLS. The login protects against casual access, but over
plain HTTP passwords and session cookies travel unencrypted. Risks of exposing
it, especially with weak passwords or authentication disabled: strangers can fill your disk and use your
bandwidth and IP address for downloads (possibly getting it rate-limited or
blocked by YouTube), see and delete your videos, and abuse any future
vulnerability in yt-dlp, FFmpeg or the application. The public-client check is a
safety net, not authentication: behind a reverse proxy every request appears to
come from the proxy's private address.

For remote access prefer a VPN (WireGuard, Tailscale: CGNAT addresses are
allowed by default). If you must publish it, put it behind a reverse proxy with
TLS, set `COOKIE_SECURE=true` and `TRUSTED_HOSTS` to your domain, and keep
`ALLOW_PUBLIC_CLIENTS=false` (behind the proxy, clients appear local anyway).

## Development

    python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/uvicorn main:app --app-dir src --env-file .env   # ffmpeg and node on PATH
    ./run_tests.sh             # full suite (pytest + JavaScript tests)
    node --test tests/js/      # frontend unit tests only (Node.js >= 22)

Layout:

    src/
    ├── main.py                 # app factory, lifespan (startup/shutdown), middleware
    ├── healthcheck.py          # Docker health probe
    ├── download_youtube.py     # CLI
    ├── manage_users.py         # user account CLI (add/passwd/delete/list)
    ├── api/auth.py             # login/logout/setup routes + authentication middleware
    ├── api/downloads.py        # HTTP routes (validation + delegation only)
    ├── core/config.py          # environment configuration, logging
    ├── core/passwords.py       # scrypt password hashing
    ├── core/security.py        # client/host/CSRF checks, security headers
    ├── core/validation.py      # URL validation, safe filenames
    ├── models/download.py      # job model + API schemas
    ├── services/
    │   ├── downloader.py       # yt-dlp engine + FFmpeg live muxer (streamable MP4)
    │   ├── download_manager.py # job lifecycle, bounded thread pool, recovery
    │   ├── job_repository.py   # SQLite persistence (no business logic)
    │   ├── auth.py             # authentication rules: sessions, throttling, bootstrap
    │   └── user_repository.py  # SQLite users/sessions tables (same database file)
    └── static/                 # dashboard (no build step)

Tests never access the network or real YouTube: yt-dlp is mocked, FFmpeg tests
use generated media served from `127.0.0.1`, and every test uses temporary
download directories and databases.
