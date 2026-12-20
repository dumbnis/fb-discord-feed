# fb-discord-feed

Automated Facebook Page → Discord thread forwarder with always-HD image downloading, transient-error retries, and built-in debugging diagnostics.

## Architecture

```
├── .github/workflows/fb_to_discord.yml  # Fast CI workflow (preinstalled Chrome, concurrency lock, debug artifacts)
├── fb_feed/
│   ├── config.py                        # Env-driven Settings and shared constants
│   ├── logging_utils.py                 # Structured UTC logging + screenshot/JSON diagnostics
│   ├── state.py                         # Atomic last_post_id.txt persistence & deduplication
│   ├── media.py                         # Always-HD image pipeline (Relay JSON + lookaside + header dimension check)
│   ├── parser.py                        # 1:1 caption parsing, Relay Story parser, comment/pinned filters
│   ├── facebook.py                      # Stealth Playwright scraper with retry on transient Facebook errors
│   └── discord.py                       # Safe text chunking, 8 MB HD image batching, 429/5xx retries, dry-run
├── scheduler/                           # Optional free-tier Cloudflare Worker for exact 15-minute triggering
├── tests/test_fb_feed.py                # Unit test suite
└── scraper.py                           # CLI entry point
```

## Required GitHub Secrets

Configure these under **Settings → Secrets and variables → Actions**:

| Secret | Required | Description |
|---|---|---|
| `FB_PAGE_URL` | Yes | Public Facebook Page URL (canonical or `/share/` link) |
| `DISCORD_WEBHOOK_URL` | Yes | Discord Webhook URL |
| `DISCORD_THREAD_ID` | No | Target Discord thread ID (appended as `?thread_id=...`) |
| `HEARTBEAT_URL` | No | Optional URL pinged on every successful run (e.g. Healthchecks.io) |
| `ERROR_WEBHOOK_URL` | No | Optional Discord webhook for fatal crash alerts |

Optional repository variable (**Settings → Secrets and variables → Actions → Variables**):
- `VIDEO_EMBED_DOMAIN` (default: `facebed.com`) — rewrites Facebook video/Reel URLs so videos play directly inside Discord without downloading or uploading video files. Set to empty string to disable.

---

## Fast 2-Minute Scheduling (Unlimited Free Minutes on Public Repo)

Because this repository is **Public**, standard GitHub Actions runners (`ubuntu-24.04`) are **100% free and unmetered**.

- The workflow includes GitHub's tightest native backup cron (`*/5 * * * *`), which is best-effort and may still be delayed/dropped by GitHub's queue.
- For **guaranteed every-2-minute updates** (each scan finishes in ~18–35s, giving a safe 3–6× margin inside the 2-minute window with `concurrency` protection against overlaps), trigger `workflow_dispatch` from a free external scheduler:

### Option A: cron-job.org (No Code, ~1 Minute)
1. Create a GitHub **Fine-grained Personal Access Token** (`Settings → Developer settings → Personal access tokens → Fine-grained tokens`) scoped **only** to this repository with **Actions: Read and write**.
2. On [cron-job.org](https://cron-job.org) (free), create a cron job:
   - **URL:** `https://api.github.com/repos/dumbnis/fb-discord-feed/actions/workflows/fb_to_discord.yml/dispatches`
   - **Schedule:** Every **2 minutes** (`*/2 * * * *`)
   - **Method:** `POST`
   - **Headers:**
     - `Authorization: Bearer <YOUR_FINE_GRAINED_PAT>`
     - `Accept: application/vnd.github+json`
     - `Content-Type: application/json`
     - `X-GitHub-Api-Version: 2022-11-28`
   - **Body:** `{"ref":"main"}`

### Option B: Cloudflare Workers (Free Tier, Included in `scheduler/`)
```bash
cd scheduler
npx wrangler secret put GITHUB_TOKEN   # Paste the Fine-grained PAT (Actions: Read and write)
npx wrangler deploy
```

---

## Local Usage & Debugging

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

# Dry-run with full debug logs & diagnostic screenshots (no Discord posts, no state changes)
FB_PAGE_URL="https://www.facebook.com/<page>" python scraper.py --dry-run --debug
```

In GitHub Actions, click **Run workflow** on **Facebook Page to Discord Thread** and toggle:
- `dry_run: true` — tests scraping and HD image downloads without posting to Discord or modifying `last_post_id.txt`.
- `debug: true` — saves page screenshots and `run_summary.json` into the downloadable `debug-diagnostics-<run_id>` artifact (also saved automatically whenever 0 posts are found or an error occurs).

## Running Tests

```bash
python -m unittest discover -s tests -v
```
