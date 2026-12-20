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

---

## Reliable 15-Minute Scheduling (Fixing GitHub Actions Cron Delays)

GitHub Actions treats `on: schedule` crons as best-effort and frequently delays or silently drops `*/15` runs by **3–15 hours** under platform load. The workflow keeps an off-peak backup `schedule` (`7,22,37,52`), **and** exposes `workflow_dispatch` (which GitHub executes immediately with zero cron queue delay).

To guarantee exact 15-minute updates, trigger `workflow_dispatch` from a free external scheduler:

### Option A: cron-job.org (No Code, ~1 Minute)
1. Create a GitHub **Fine-grained Personal Access Token** (`Settings → Developer settings → Personal access tokens → Fine-grained tokens`) scoped **only** to this repository with **Actions: Read and write**.
2. On [cron-job.org](https://cron-job.org) (free), create a cron job:
   - **URL:** `https://api.github.com/repos/dumbnis/fb-discord-feed/actions/workflows/fb_to_discord.yml/dispatches`
   - **Schedule:** Every 15 minutes (or your preferred hours)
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

> **Private Repo Actions Minutes Note:** GitHub Free gives 2,000 Actions minutes/month for private repositories (rounded up per job). Using preinstalled Google Chrome keeps runs ~15–25s (**1 billed minute** instead of 2). Running every 15 minutes from 10:00–22:59 UTC+8 + hourly overnight is ~63 runs/day (~1,890 min/month — right within the 2,000-minute free tier).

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
