# Soundtrack Telegram Bot — Epidemic Sound

Send the bot a video → get it back soundtracked with Epidemic Sound. There are
**two independent backends** in this repo; pick one.

| Backend | Entry point | What it does | Needs |
|---------|-------------|--------------|-------|
| **A. Browser automation** | `bot_studio.py` | Drives the logged-in **Studio** web app in a headless browser, uploads your video, downloads the finished soundtracked video. | A normal Epidemic Sound subscription + Playwright |
| **B. Partner API** | `bot.py` | Uses the official API's Soundmatch to pick a track, muxes it locally with ffmpeg. | A Partner API key (not self-serve) |

If you don't have (and can't get) a Partner API key, you want **Backend A**.

---

## ⚠️ Read this before using Backend A (browser automation)

- **Terms of Service.** Automating the Studio web UI with a browser bot almost
  certainly breaches Epidemic Sound's ToS / Acceptable Use Policy. They built a
  gated Partner API precisely so the end-user app isn't scripted. They can
  detect automation (Cloudflare, login CAPTCHA, 2FA) and **ban the account**.
- **Licensing is the real catch.** Epidemic's license is tied to *your* account
  and *your* connected channels. A video soundtracked through your account is
  **not cleared** for some *other* person to publish on *their* channel. So as a
  multi-user service the output isn't legally usable. For **your own** content
  it's a ToS-but-personal gray area.
- This is provided as a technical scaffold. Use it on your own account, at your
  own risk, ideally for personal/PoC use only.

---

## Backend A — Browser automation (`bot_studio.py`)

### How it works
```
TG bot → job queue → ONE browser worker (your logged-in Studio session)
       → upload video to Studio → wait for the draft → click Download
       → send the soundtracked video back to Telegram
```
One account = one session, so jobs run one at a time through an asyncio queue.

Studio limits (from epidemicsound.com): MP4 / MOV / WebM, **≤ 4 min, ≤ 600 MB**.
The downloaded file is the fully soundtracked video (music + SFX synced).

### Setup
```bash
pip install -r requirements.txt
playwright install chromium          # one-time: download the browser

cp .env.example .env                 # set TELEGRAM_BOT_TOKEN
export $(grep -v '^#' .env | xargs)

python login.py                      # opens a real browser; sign in once (2FA/CAPTCHA ok)
python bot_studio.py                 # start the bot (headless worker reuses the session)
```
Set `ES_HEADLESS=0` to watch the worker drive the browser while you debug.

### The one thing you must finish: selectors
Studio's internal app markup is private and changes over time, so the
upload / download selectors in `studio_worker.py` (`SELECTORS = {...}`) are
**best-guess placeholders**. Capture the real ones in ~5 minutes:

```bash
playwright codegen https://www.epidemicsound.com/studio/
```
Click through *upload a video → wait for draft → Download → choose "video"*,
copy the selectors Playwright records, and paste them into the `SELECTORS` dict.
Everything else (queue, session persistence, Telegram round-trip) already works.

### Files
| File | Role |
|------|------|
| `bot_studio.py` | Telegram front-end: receives video, enqueues, returns result |
| `studio_worker.py` | Playwright `StudioSession` + `StudioWorker` queue |
| `login.py` | One-time manual sign-in that persists the browser profile |

### Hardening notes
- **Anti-bot:** consider `playwright-stealth`; keep the session warm; avoid
  hammering. Expect occasional CAPTCHAs that require a fresh `login.py`.
- **Reliability:** wrap `soundtrack()` with retries; if the page layout shifts,
  re-capture selectors. Add a heartbeat that re-runs `ensure_logged_in()`.
- **Scale:** to go beyond one-at-a-time you'd need multiple accounts/profiles
  and a worker per profile — but that compounds the ToS/licensing problems.

---

## Backend B — Partner API (`bot.py`)

The legitimate route. Uses the documented API (base
`https://partner-content-api.epidemicsound.com`):

| Purpose | Endpoint |
|---------|----------|
| Upload frame | `POST /v0/uploads/images` → `imageId` |
| Match music (Soundmatch) | `GET /v0/tracks/matching-image/{imageId}` |
| Search SFX | `GET /v0/sound-effects/search` |
| Download track / SFX | `GET /v0/tracks/{id}/download`, `/v0/sound-effects/{id}/download` |

Here Epidemic only returns a track + licensed download URL; the muxing is plain
ffmpeg in `media.py`. With no `EPIDEMIC_API_KEY` set, `bot.py` runs in **stub
mode** (synthesized audio) so you can test the pipeline. Getting a real key
requires a partnership agreement via "Contact Sales" at
<https://developers.epidemicsound.com>.

| File | Role |
|------|------|
| `bot.py` | Telegram handlers (track suggestions → mux → return) |
| `epidemic.py` | API client + stub fallback behind an `AudioSource` interface |
| `media.py` | ffmpeg: frame extraction, mux music, overlay SFX |

---

## Requirements
- Python 3.10+
- `ffmpeg` + `ffprobe` on PATH (Backend B): `brew install ffmpeg` / `apt install ffmpeg`
- A Telegram bot token from **@BotFather**
