"""Playwright-based Facebook Page scraper with stealth launch, retries, and diagnostics."""

import html
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from .config import BROWSER_HEADERS, BROWSER_NAV_HEADERS, CRAWLER_HEADERS, Settings
from .logging_utils import save_page_diagnostics
from .media import extract_hd_images_from_container, extract_photo_links_from_container
from .parser import (
    build_post_obj,
    extract_1to1_caption,
    extract_post_timestamp,
    extract_posts_from_relay_json_strings,
    extract_videos_from_videos_tab_html,
    is_nested_comment_article,
    is_transient_error_text,
)
from .state import is_same_post

log = logging.getLogger("fb_feed.facebook")


def resolve_canonical_page_url(url: str) -> str:
    """Resolves /share/ or short links to the canonical Facebook Page URL without triggering a login wall."""
    if not url:
        return ""
    clean_input = url.split("?")[0].rstrip("/")
    if "/share/" not in url and "fb.me" not in url and "/login" not in url:
        return clean_input
    try:
        r = requests.get(url, headers=CRAWLER_HEADERS, allow_redirects=True, timeout=12)
        if "/login" in r.url:
            qs = parse_qs(urlparse(r.url).query)
            if "next" in qs:
                return qs["next"][0].split("?")[0].rstrip("/")

        soup = BeautifulSoup(r.text, "html.parser")
        og_url = soup.find("meta", {"property": "og:url"})
        if og_url and og_url.get("content"):
            clean = html.unescape(og_url["content"]).split("?")[0].rstrip("/")
            if "/login" not in clean:
                return clean

        final_url = r.url.split("?")[0].rstrip("/")
        if "/login" not in final_url and "/share/" not in final_url:
            return final_url
    except Exception as e:
        log.warning("Canonical URL resolution note: %s", e)
    return clean_input


def launch_browser(playwright_instance: Any, preferred_channel: str = "chrome") -> Any:
    """Launches headless Chrome (preinstalled on GitHub runners) with stealth args, falling back to Chromium."""
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
    ]
    channel = (preferred_channel or "").strip()
    if channel and channel.lower() != "chromium":
        try:
            browser = playwright_instance.chromium.launch(
                channel=channel,
                headless=True,
                args=launch_args,
            )
            log.info("Launched browser via channel=%s", channel)
            return browser
        except Exception as e:
            log.debug("Browser channel '%s' unavailable (%s); falling back to bundled Chromium.", channel, e)

    browser = playwright_instance.chromium.launch(headless=True, args=launch_args)
    log.info("Launched bundled Playwright Chromium")
    return browser


def _merge_post_into(target: Dict[str, Any], source: Dict[str, Any]) -> None:
    if not target.get("timestamp") and source.get("timestamp"):
        target["timestamp"] = source["timestamp"]
    if len(source.get("text", "")) > len(target.get("text", "")):
        target["text"] = source["text"]
        target["text_hash"] = source.get("text_hash") or target.get("text_hash", "")
        target["norm_text"] = source.get("norm_text") or target.get("norm_text", "")
    if len(source.get("images", [])) > len(target.get("images", [])):
        target["images"] = source["images"]
    for pl in source.get("photo_links", []):
        if pl not in target.setdefault("photo_links", []):
            target["photo_links"].append(pl)
    if source.get("video_url") and not target.get("video_url"):
        target["video_url"] = source["video_url"]


def _extract_page_name(soup: BeautifulSoup) -> str:
    h1 = soup.find("h1")
    if h1:
        txt = h1.get_text(" ", strip=True)
        if txt and txt.lower() != "facebook":
            return txt
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    if title and "|" in title:
        return title.split("|")[0].strip()
    return ""


def _parse_dom_articles(
    soup: BeautifulSoup,
    canonical_page_url: str,
    now_ts: int,
    max_posts: int,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Parses top-level post articles from the rendered DOM, ignoring nested comments and empty skeletons."""
    page_name = _extract_page_name(soup)
    all_articles = soup.find_all("div", {"role": "article"})
    collected: List[Dict[str, Any]] = []
    skipped_comments = 0

    for art in all_articles:
        if is_nested_comment_article(art):
            skipped_comments += 1
            continue

        # Skip empty skeleton placeholders
        if not art.get_text(strip=True) and not art.find("img"):
            continue

        ts = extract_post_timestamp(art, now_ts)
        post_url = None
        for a in art.find_all("a", href=True):
            href = html.unescape(a["href"])
            if any(k in href for k in ("/posts/pfbid", "/posts/", "/videos/", "/reel/", "story_fbid=")):
                if "/comment" in href or "comment_id=" in href:
                    continue
                post_url = f"https://www.facebook.com{href}" if href.startswith("/") else href
                if "story_fbid=" not in post_url:
                    post_url = post_url.split("?")[0]
                break

        caption = extract_1to1_caption(art, page_name=page_name)
        is_video = bool(
            (post_url and ("/videos/" in post_url or "/reel/" in post_url))
            or art.find("video")
            or art.find("a", href=re.compile(r"/videos/|/reel/"))
        )
        video_url = post_url if is_video else None
        photo_links = [] if is_video else extract_photo_links_from_container(art)
        image_urls = [] if is_video else extract_hd_images_from_container(art, post_url)

        if not post_url and not caption:
            continue

        post_obj = build_post_obj(post_url or canonical_page_url, caption, image_urls, video_url, ts, photo_links)
        if not any(is_same_post(post_obj, ex) for ex in collected):
            collected.append(post_obj)
            if len(collected) >= max_posts:
                break

    return collected, len(all_articles), skipped_comments


def scrape_via_embed_plugin(context: Any, target_url: str) -> Optional[Dict[str, Any]]:
    """Fallback enrichment via Facebook's post embed plugin when timestamp or media is missing."""
    if not target_url:
        return None
    clean_url = target_url.split("?")[0].strip() if "story_fbid=" not in target_url else target_url.strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    p = context.new_page()
    try:
        p.route("**/*", lambda route: route.abort() if route.request.resource_type in ("media", "font") else route.continue_())
        p.goto(embed_url, wait_until="domcontentloaded", timeout=25000)
        time.sleep(1.5)

        soup = BeautifulSoup(p.content(), "html.parser")
        ts = extract_post_timestamp(soup)
        is_video = bool(
            "/reel/" in clean_url
            or "/videos/" in clean_url
            or soup.find("video")
            or soup.find("a", href=re.compile(r"/videos/|/reel/"))
        )
        video_url = clean_url if is_video else None
        if is_video:
            for a in soup.find_all("a", href=True):
                if "/videos/" in a["href"] or "/reel/" in a["href"]:
                    vh = html.unescape(a["href"]).split("?")[0]
                    video_url = f"https://www.facebook.com{vh}" if vh.startswith("/") else vh
                    break

        photo_links = [] if is_video else extract_photo_links_from_container(soup)
        image_urls = [] if is_video else extract_hd_images_from_container(soup, clean_url)
        caption = extract_1to1_caption(soup)

        if not caption:
            try:
                r = requests.get(clean_url, headers=CRAWLER_HEADERS, timeout=12)
                if r.status_code == 200:
                    csoup = BeautifulSoup(r.text, "html.parser")
                    meta_desc = csoup.find("meta", {"property": "og:description"})
                    if meta_desc and meta_desc.get("content"):
                        caption = html.unescape(meta_desc["content"]).strip()
            except Exception as e:
                log.debug("Crawler og:description fallback failed for %s: %s", clean_url, e)

        if caption or image_urls or video_url:
            return build_post_obj(clean_url, caption, image_urls, video_url, ts, photo_links)
    except Exception as e:
        log.warning("Embed plugin enrichment note for %s: %s", clean_url, e)
    finally:
        p.close()
    return None


def _matching_user_agent(browser: Any) -> str:
    """Builds a non-headless Chrome UA matching the launched browser's major version."""
    ver = str(getattr(browser, "version", "") or "").strip()
    m = re.match(r"(\d+)", ver)
    major = m.group(1) if m else "131"
    return (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )


def _new_stealth_context(browser: Any) -> Any:
    context = browser.new_context(
        user_agent=_matching_user_agent(browser),
        viewport={"width": 1440, "height": 1080},
        device_scale_factor=2,
        locale="zh-TW",
    )
    context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
    return context


def scrape_direct_page_feed(
    browser: Any,
    canonical_page_url: str,
    now_ts: int,
    settings: Settings,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Scrapes a public Facebook Page with fresh-context retries, login-wall detection, and dual DOM + Relay extraction."""
    diagnostics: Dict[str, Any] = {
        "canonical_url": canonical_page_url,
        "attempts": [],
        "dom_posts": 0,
        "relay_posts": 0,
    }

    for attempt in range(1, settings.scrape_retries + 1):
        t_start = time.time()
        graphql_blobs: List[str] = []
        context = _new_stealth_context(browser)
        p = context.new_page()
        try:
            def on_response(resp: Any) -> None:
                if "/api/graphql" in resp.url:
                    try:
                        txt = resp.text()
                        if txt and ('"Story"' in txt or "wwwURL" in txt):
                            graphql_blobs.append(txt)
                    except Exception:
                        pass

            p.on("response", on_response)

            log.info("Scraping public page feed (attempt %d/%d)", attempt, settings.scrape_retries)
            resp = p.goto(canonical_page_url, wait_until="domcontentloaded", timeout=35000)
            http_status = resp.status if resp else None

            # Fail fast if Facebook immediately redirected to /login (common datacenter IP rate-limit)
            if "/login" in (p.url or "").lower():
                elapsed = round(time.time() - t_start, 2)
                log.warning(
                    "Attempt %d/%d redirected to Facebook login wall (%.1fs); retrying with fresh context...",
                    attempt,
                    settings.scrape_retries,
                    elapsed,
                )
                diagnostics["attempts"].append({
                    "attempt": attempt,
                    "http_status": http_status,
                    "login_wall_redirect": True,
                    "elapsed_s": elapsed,
                })
                if settings.debug or attempt == settings.scrape_retries:
                    save_page_diagnostics(p, settings.debug_dir, f"login_wall_attempt_{attempt}", diagnostics)
                if attempt < settings.scrape_retries:
                    time.sleep(1.5 * attempt)
                continue

            # Wait briefly for either post articles or modal dialog to render
            try:
                p.wait_for_selector('div[role="article"], div[role="dialog"]', timeout=5000)
            except Exception:
                pass
            time.sleep(1.5)

            # Dismiss login modal cleanly so scrolling works
            close_btn = p.locator('[aria-label="Close"], [aria-label="關閉"]').first
            if close_btn.count() > 0:
                try:
                    close_btn.click(timeout=2000)
                    time.sleep(0.5)
                except Exception:
                    pass

            # Check for Facebook's transient "This page isn't available right now" error
            body_text = ""
            try:
                body_text = (p.inner_text("body") or "")[:1000]
            except Exception:
                pass

            if is_transient_error_text(body_text):
                err_soup = BeautifulSoup(p.content(), "html.parser")
                err_scripts = [sc.string for sc in err_soup.find_all("script", {"type": "application/json"}) if sc.string]
                recovered = extract_posts_from_relay_json_strings(
                    err_scripts + graphql_blobs,
                    canonical_page_url,
                    max_posts=settings.max_posts,
                )
                elapsed = round(time.time() - t_start, 2)
                if recovered:
                    log.info(
                        "Attempt %d/%d hit transient timeline error but recovered %d post(s) from Relay JSON (%.1fs).",
                        attempt,
                        settings.scrape_retries,
                        len(recovered),
                        elapsed,
                    )
                    diagnostics["attempts"].append({
                        "attempt": attempt,
                        "http_status": http_status,
                        "transient_error": True,
                        "recovered_relay_posts": len(recovered),
                        "elapsed_s": elapsed,
                    })
                    diagnostics["relay_posts"] = len(recovered)
                    return recovered, diagnostics

                log.warning(
                    "Attempt %d/%d hit Facebook transient error page (%.1fs); retrying with fresh context...",
                    attempt,
                    settings.scrape_retries,
                    elapsed,
                )
                diagnostics["attempts"].append({
                    "attempt": attempt,
                    "http_status": http_status,
                    "transient_error": True,
                    "elapsed_s": elapsed,
                })
                if settings.debug or attempt == settings.scrape_retries:
                    save_page_diagnostics(p, settings.debug_dir, f"transient_error_attempt_{attempt}", diagnostics)
                if attempt < settings.scrape_retries:
                    time.sleep(1.5)
                continue

            # Expand captions and scroll to load additional posts
            for _ in range(3):
                p.evaluate("""() => {
                    for (const btn of document.querySelectorAll('[aria-label="Close"], [aria-label="關閉"]')) {
                        try { btn.click(); } catch (e) {}
                    }
                    for (const dlg of document.querySelectorAll('div[role="dialog"]')) {
                        dlg.remove();
                    }
                    for (const el of document.querySelectorAll('div[role="button"]')) {
                        const t = (el.innerText || '').trim();
                        if (t === '查看更多' || t === 'See more' || t === '顯示更多') {
                            try { el.click(); } catch (e) {}
                        }
                    }
                    window.scrollBy(0, 1400);
                }""")
                time.sleep(1.3)

            page_html = p.content()
            soup = BeautifulSoup(page_html, "html.parser")
            dom_posts, raw_articles, skipped_comments = _parse_dom_articles(
                soup, canonical_page_url, now_ts, settings.max_posts
            )

            # Secondary extraction: embedded Relay <script> JSON + captured GraphQL responses
            script_blobs = [sc.string for sc in soup.find_all("script", {"type": "application/json"}) if sc.string]
            relay_posts = extract_posts_from_relay_json_strings(
                script_blobs + graphql_blobs,
                canonical_page_url,
                max_posts=settings.max_posts,
            )

            combined = list(dom_posts)
            for rp in relay_posts:
                existing = next((ex for ex in combined if is_same_post(rp, ex)), None)
                if existing is not None:
                    _merge_post_into(existing, rp)
                elif len(combined) < settings.max_posts:
                    combined.append(rp)

            elapsed = round(time.time() - t_start, 2)
            attempt_info = {
                "attempt": attempt,
                "http_status": http_status,
                "raw_articles": raw_articles,
                "skipped_comment_articles": skipped_comments,
                "dom_posts": len(dom_posts),
                "relay_posts": len(relay_posts),
                "combined_posts": len(combined),
                "graphql_responses": len(graphql_blobs),
                "elapsed_s": elapsed,
            }
            diagnostics["attempts"].append(attempt_info)
            diagnostics["dom_posts"] = len(dom_posts)
            diagnostics["relay_posts"] = len(relay_posts)

            log.info(
                "Attempt %d/%d finished in %.1fs: %d raw article(s) (%d comment(s) skipped), "
                "%d DOM post(s), %d Relay post(s) -> %d combined post(s).",
                attempt,
                settings.scrape_retries,
                elapsed,
                raw_articles,
                skipped_comments,
                len(dom_posts),
                len(relay_posts),
                len(combined),
            )

            if settings.debug:
                save_page_diagnostics(p, settings.debug_dir, f"feed_attempt_{attempt}", attempt_info)

            if combined:
                return combined, diagnostics

            if attempt == settings.scrape_retries:
                log.warning("Collected 0 posts after %d attempt(s); saving debug diagnostics.", attempt)
                save_page_diagnostics(p, settings.debug_dir, "zero_posts_final", diagnostics)
            else:
                time.sleep(2.0 * attempt)

        except Exception as e:
            elapsed = round(time.time() - t_start, 2)
            log.warning("Attempt %d/%d raised error after %.1fs: %s", attempt, settings.scrape_retries, elapsed, e)
            diagnostics["attempts"].append({
                "attempt": attempt,
                "error": str(e),
                "elapsed_s": elapsed,
            })
            if settings.debug or attempt == settings.scrape_retries:
                save_page_diagnostics(p, settings.debug_dir, f"error_attempt_{attempt}", diagnostics)
            if attempt < settings.scrape_retries:
                time.sleep(2.0 * attempt)
        finally:
            p.close()
            context.close()

    return [], diagnostics


def fetch_page_videos_tab(canonical_page_url: str, max_posts: int = 10) -> List[Dict[str, Any]]:
    """Fetches <page>/videos/ via fast HTTP GET and extracts chronological Videos/Reels from Relay JSON."""
    if not canonical_page_url:
        return []
    videos_url = f"{canonical_page_url.rstrip('/')}/videos/"
    t0 = time.time()
    try:
        r = requests.get(videos_url, headers=BROWSER_NAV_HEADERS, timeout=15)
        if r.status_code != 200 or "/login" in (r.url or "").lower():
            log.debug("Videos tab HTTP %s -> %s", r.status_code, (r.url or "")[:80])
            return []
        videos = extract_videos_from_videos_tab_html(r.text, canonical_page_url, max_posts=max_posts)
        log.info("Videos tab HTTP fetch returned %d video/Reel post(s) in %.1fs.", len(videos), time.time() - t0)
        return videos
    except Exception as e:
        log.warning("Videos tab HTTP fetch note: %s", e)
        return []


def scrape_recent_fb_posts(settings: Settings) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    """Scrapes recent posts from the configured Facebook Page (main feed + /videos/ Relay JSON)."""
    now_ts = int(time.time())
    canonical_url = resolve_canonical_page_url(settings.fb_page_url)
    log.info("Resolved canonical Facebook Page URL (len=%d)", len(canonical_url))

    # Fast HTTP scrape of /videos/ catches all chronological Reels/Videos even if main feed is limited or login-walled
    video_tab_posts = fetch_page_videos_tab(canonical_url, max_posts=settings.max_posts)

    with sync_playwright() as p:
        browser = launch_browser(p, preferred_channel=settings.playwright_channel)
        posts, diagnostics = scrape_direct_page_feed(browser, canonical_url, now_ts, settings)

        # Merge /videos/ tab posts into main feed results (deduped by video ID / caption hash)
        for vp in video_tab_posts:
            existing = next((ex for ex in posts if is_same_post(vp, ex)), None)
            if existing is not None:
                _merge_post_into(existing, vp)
            else:
                posts.append(vp)
        diagnostics["videos_tab_posts"] = len(video_tab_posts)

        # Only enrich posts that are missing timestamp or media
        needs_enrichment = [
            post for post in posts
            if post.get("url") and (
                not post.get("timestamp") or (not post.get("images") and not post.get("video_url"))
            )
        ]
        if needs_enrichment:
            enrich_ctx = _new_stealth_context(browser)
            try:
                for post in needs_enrichment:
                    enriched = scrape_via_embed_plugin(enrich_ctx, post["url"])
                    if enriched:
                        _merge_post_into(post, enriched)
            finally:
                enrich_ctx.close()

        browser.close()

    return posts, now_ts, diagnostics
