# Insta Vault

Save Instagram videos to your device, and keep a private library of what you saved, laid out
like a photographer's contact sheet. No ads, no trackers, and the server never keeps the videos.

## What it does

- **Sign in with Google, Facebook or X.** No passwords to manage. You can link several
  providers to one account (Settings → Sign-in methods).
- **Download queue.** Paste one link or many (one per line), or press ⌘V anywhere on the page.
  Each download shows live progress. When it finishes, the file goes to your browser and the server's copy is deleted.
- **Library as film strips.** Each category is a strip of thumbnails. Switch to **Sheet** for a grid,
  filter by category, search titles, creators and `#tags`, sort, and show favorites only.
  Newly saved thumbnails "develop" in.
- **Per video:** category (auto-suggested from the caption and hashtags, or your own), favorite, a personal note,
  download again, open on Instagram, remove.
- **Bulk edit:** select several videos to move, favorite or remove them.
- **Save straight from Instagram:** use the bookmarklet on desktop. On Android, install the site as an app and
  it shows up in Instagram's **Share** menu.
- **Your data:** export to CSV/JSON, delete your account (removes everything right away). The privacy page is at `/privacy`.
- **Admin analytics** at `/admin`: users, daily/weekly/monthly active users, sign-ups, downloads, success rate,
  download times, failure reasons, providers, categories, top creators, live queue, and a users table.
  Everything is first-party: events live in the same SQLite file and nothing is sent anywhere.

**Privacy by design:** a strict Content-Security-Policy (`default-src 'self'`) means the page can't load
third-party code. Provider profile pictures are copied to the server at sign-in, so even avatars don't reach
Google, Facebook or X from your browser.

## Run it locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env          # then fill in at least one provider, or set DEV_LOGIN=1
.venv/bin/uvicorn app.main:app --port 8000
# open http://localhost:8000
```

`ffmpeg` must be on your PATH. Run a single process: the download queue lives in memory.
Temporary video files live in `data/tmp/` and are wiped on every start.

**Upgrading from the password version:** on first start, the database is migrated automatically
(a backup is saved as `data/vault.db.bak-v1`). Sign in with a provider, then go to
**Settings → Bring over your old library** and enter your old username and password once.

## Setting up sign-in

Register an app with each provider you want. The redirect URI is always `{BASE_URL}/auth/<provider>/callback`.

| Provider | Where | Notes |
|---|---|---|
| Google | Google Cloud Console → APIs & Services → Credentials → OAuth client ID (Web) | Scopes: `openid email profile`. Only verified emails are stored. |
| Facebook | developers.facebook.com → Create app → Facebook Login | Requires a Privacy Policy URL (`{BASE_URL}/privacy`) to go Live. Permissions: `public_profile`, `email`. |
| X | developer.x.com → App → User authentication settings | OAuth 2.0, Web App (confidential). Scopes: `users.read tweet.read`. X does not share email. Check that your X API plan includes `GET /2/users/me`. |

**Admins:** sign in, open `/admin`, and copy the `ADMIN_ACCOUNTS=…` line it shows into `.env`, then restart.
That line uses your permanent provider IDs. A verified Google email (`google:you@gmail.com`) also works.
X and Facebook handles or emails are not accepted, because they can be renamed and re-registered by someone else.
With `DEV_LOGIN=1` (only honoured when `BASE_URL` is localhost), the dev user is also an admin.

## Deploy

```bash
docker compose up -d --build     # uses .env, stores data in the "vault-data" volume
```

- The container runs as a non-root user and has a health check on `/healthz`.
- Compose publishes port 8000 on **localhost only**. Put a reverse proxy with HTTPS in front
  (Caddy, nginx, Cloudflare Tunnel…) and set `BASE_URL=https://your.domain`. Cookies then become `Secure` and HSTS turns on.
  `X-Forwarded-*` headers are only trusted from `FORWARDED_ALLOW_IPS` (set in compose to Docker's bridge network).
- **Keep yt-dlp fresh.** Instagram changes often and old yt-dlp versions stop working. Bump the pin in
  `requirements.txt` and rebuild (`docker compose build --pull && docker compose up -d`) every couple of weeks,
  or as soon as the admin dashboard shows a jump in failures.
- Logs go to stdout (`docker compose logs -f`). Set `LOG_LEVEL=DEBUG` for more detail.

## Configuration

See `.env.example`, which documents every setting. The important ones:
- `BASE_URL`, provider IDs and secrets, and `ADMIN_ACCOUNTS`.
- Abuse limits: `RATE_LIMIT_PER_HOUR` (60 attempts per user), `MAX_QUEUED_PER_USER` (10 in flight), `MAX_QUEUE` (200 waiting overall).
  Downloads take turns between users, so one big batch can't hold everyone else up.
- Size limits: `MAX_VIDEO_MB` (500), `MAX_VIDEO_HEIGHT` (1080), and `MIN_FREE_MB` (2048; below this free disk, new downloads are refused).
- `IG_COOKIES_FILE`: every download then uses that one Instagram account, which Instagram may ban. Use a throwaway account.

**Importing old password accounts** is open for 180 days after the migration, and is limited to
5 wrong attempts per user per 15 minutes and 10 per username per day.

## Tests

```bash
.venv/bin/python -m pytest -q
```

The sign-in providers and Instagram are faked in tests, so they run offline.

## Layout

```
app/main.py        app setup, security headers, CSRF origin check, page routes
app/oauth.py       Google / Facebook / X sign-in (authorization code + PKCE), account linking, avatars
app/auth.py        sessions (hashed tokens), current-user dependency
app/jobs.py        background download queue, progress, rate limit, one-time file hand-off
app/downloader.py  Instagram URL validation + yt-dlp + thumbnail
app/library.py     library, categories, bulk actions, export, account and data deletion
app/admin.py       admin analytics API
app/analytics.py   first-party event log and daily-active tracking
app/db.py          SQLite schema and v1 → v2 migration
app/static/        UI (vanilla HTML/CSS/JS), admin dashboard, privacy page, PWA manifest and service worker
```

## Please note

Downloading may conflict with Instagram's Terms of Use and with creators' copyright. Only save content you
have the right to keep, such as your own posts or ones the creator has allowed you to save.
