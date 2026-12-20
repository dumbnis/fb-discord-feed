#!/usr/bin/env python3
"""CLI entry point for scraping a public Facebook Page and posting updates to Discord."""

import argparse
import sys
import time
from typing import Dict, List, Optional, Sequence

from fb_feed.config import Settings
from fb_feed.discord import ping_heartbeat, send_error_alert, send_post_to_discord
from fb_feed.facebook import scrape_recent_fb_posts
from fb_feed.logging_utils import save_debug_json, setup_logging
from fb_feed.state import is_seen_post, load_state, save_state


def select_posts_to_send(
    posts: List[Dict],
    seen_ids: Sequence[str],
    now_ts: int,
    lookback_seconds: int,
) -> List[Dict]:
    """Filters unseen posts within the lookback window and sorts them chronologically (oldest first)."""
    seen_set = set(seen_ids)
    cutoff_ts = now_ts - lookback_seconds

    selected: List[Dict] = []
    for idx, post in enumerate(posts):
        if is_seen_post(post, seen_set):
            continue
        ts = post.get("timestamp", 0)
        if ts >= cutoff_ts:
            selected.append(post)
        elif ts == 0 and idx == 0 and seen_set and any(is_seen_post(later, seen_set) for later in posts[1:4]):
            selected.append(post)

    selected.reverse()
    if any(p.get("timestamp") for p in selected):
        selected.sort(key=lambda x: x.get("timestamp") or now_ts)
    return selected


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape a public Facebook Page and forward new posts to Discord.")
    parser.add_argument("--page-url", help="Override FB_PAGE_URL")
    parser.add_argument("--state-file", help="Override STATE_FILE (default: last_post_id.txt)")
    parser.add_argument("--lookback-hours", type=int, help="Override LOOKBACK_HOURS (default: 24)")
    parser.add_argument("--max-posts", type=int, help="Override MAX_POSTS_TO_CHECK (default: 10)")
    parser.add_argument("--dry-run", action="store_true", help="Scrape and resolve HD images without posting or writing state")
    parser.add_argument("--debug", action="store_true", help="Enable verbose debug logging and save page artifacts")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    settings = Settings.from_env()
    if args.page_url:
        settings.fb_page_url = args.page_url.strip()
    if args.state_file:
        settings.state_file = args.state_file.strip()
    if args.lookback_hours is not None:
        settings.lookback_hours = max(1, args.lookback_hours)
    if args.max_posts is not None:
        settings.max_posts = max(1, args.max_posts)
    if args.dry_run:
        settings.dry_run = True
    if args.debug:
        settings.debug = True

    log = setup_logging(debug=settings.debug)
    t0 = time.time()

    if not settings.fb_page_url:
        log.error("FB_PAGE_URL is not set. Provide it via environment variable or --page-url.")
        return 2
    if not settings.dry_run and not settings.discord_webhook_url:
        log.error("DISCORD_WEBHOOK_URL is not set (use --dry-run to test without Discord).")
        return 2

    log.info(
        "Starting scrape (lookback=%dh, max_posts=%d, dry_run=%s, debug=%s)",
        settings.lookback_hours,
        settings.max_posts,
        settings.dry_run,
        settings.debug,
    )

    try:
        seen_ids = load_state(settings.state_file)
        posts, now_ts, diagnostics = scrape_recent_fb_posts(settings)
        log.info(
            "Collected %d post(s). Filtering unseen posts within the last %d hours...",
            len(posts),
            settings.lookback_hours,
        )

        posts_to_send = select_posts_to_send(posts, seen_ids, now_ts, settings.lookback_seconds)

        if settings.debug:
            save_debug_json(
                settings.debug_dir,
                "run_summary.json",
                {
                    "elapsed_s": round(time.time() - t0, 2),
                    "collected_count": len(posts),
                    "selected_count": len(posts_to_send),
                    "diagnostics": diagnostics,
                    "collected_ids": [p.get("id") for p in posts],
                    "selected_ids": [p.get("id") for p in posts_to_send],
                },
            )

        if posts_to_send:
            log.info(
                "Dispatching %d new post(s) from the last %d hours%s...",
                len(posts_to_send),
                settings.lookback_hours,
                " [DRY RUN]" if settings.dry_run else " to Discord",
            )
            for idx, post in enumerate(posts_to_send):
                send_post_to_discord(post, settings, is_first=(idx == 0))
                if not settings.dry_run:
                    seen_ids.extend([post["id"], post["text_hash"]])
                    # Persist after each post so a later failure never causes duplicates
                    save_state(settings.state_file, seen_ids, max_entries=settings.state_max_entries)
                time.sleep(1.0)
        else:
            log.info("No new unseen posts within the last %d hours.", settings.lookback_hours)

        ping_heartbeat(settings)
        log.info("Run completed successfully in %.1fs.", time.time() - t0)
        return 0
    except Exception as e:
        log.exception("Fatal error during scraper run: %s", e)
        send_error_alert(settings, f"Scraper crashed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
