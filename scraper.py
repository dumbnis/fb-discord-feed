import os
import re
import io
import json
import time
import hashlib
import requests
from urllib.parse import unquote, urlparse, parse_qs
from bs4 import BeautifulSoup, NavigableString
from playwright.sync_api import sync_playwright

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()

STATE_FILE = "last_post_id.txt"
MAX_POSTS_TO_CHECK = 6
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"

# Exact Facebook UI strings to strip or stop at
UI_STOP_PHRASES = {
    "顯示較少", "see less", "查看更多", "see more", "顯示更多",
    "很抱歉，播放此影片時發生問題。", "sorry, we're having trouble playing this video.",
    "瞭解詳情", "learn more", "所有心情：", "all reactions:",
    "讚", "like", "留言", "comment", "分享", "share", "發送", "send",
    "最相關", "most relevant", "撰寫公開留言⋯⋯", "write a public comment..."
}


def load_state():
    if not os.path.exists(STATE_FILE):
        return []
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f.read().splitlines() if line.strip()]
    if not lines or lines == ["none"]:
        return []
    return lines


def save_state(seen_ids):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(seen_ids[-30:]) + "\n")


def normalize_fb_url(url):
    if not url:
        return ""
    url = url.strip()
    patterns = [
        r"(pfbid[A-Za-z0-9]+)",
        r"/reel/(\d+)",
        r"/videos/(\d+)",
        r"/posts/([A-Za-z0-9]+)",
        r"story_fbid=([A-Za-z0-9]+)",
        r"fbid=(\d+)"
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return url.split("?")[0].rstrip("/")


def is_valid_post_image(src, width=None, height=None):
    if not src or "scontent" not in src:
        return False
    blocked = ["emoji.php", "p50x50", "s50x50", "p36x36", "p40x40", "p60x60", "p100x100", "rsrc.php"]
    if any(b in src for b in blocked):
        return False
    if width and str(width).isdigit() and int(width) < 120:
        return False
    if height and str(height).isdigit() and int(height) < 120:
        return False
    return True


def dismiss_login_popups(page):
    try:
        page.evaluate("""() => {
            const closeBtns = document.querySelectorAll('div[aria-label="Close"], div[aria-label="關閉"], div[role="button"][aria-label="Close"]');
            for (const btn of closeBtns) {
                if (btn.offsetParent !== null) {
                    btn.click();
                }
            }
        }""")
    except Exception:
        pass


def expand_all_see_more(page, container_element=None):
    try:
        target = container_element if container_element else page
        target.evaluate("""(root) => {
            const doc = root || document;
            const buttons = doc.querySelectorAll('div[role="button"], span[role="button"]');
            const labels = ['see more', '查看更多', '顯示更多', '更多'];
            for (const btn of buttons) {
                const txt = (btn.innerText || '').trim().toLowerCase();
                if (labels.includes(txt)) {
                    btn.click();
                }
            }
        }""")
        time.sleep(1.0)
    except Exception:
        pass


def prepare_dom_for_1to1_text(soup_element):
    """Converts Facebook emoji <img> tags back to real Unicode emojis and unwraps shortened links."""
    # 1. Replace <img alt="🎉"> with the actual emoji text
    for img in soup_element.find_all("img"):
        alt = img.get("alt", "")
        src = img.get("src", "")
        if alt and ("emoji.php" in src or len(alt) <= 4):
            img.replace_with(NavigableString(alt))
        else:
            img.decompose()

    # 2. Replace l.facebook.com redirect links with clean original URLs
    for a in soup_element.find_all("a", href=True):
        href = a["href"]
        if "l.facebook.com/l.php?u=" in href:
            parsed = parse_qs(urlparse(href).query)
            if "u" in parsed:
                a.string = unquote(parsed["u"][0])

    # 3. Convert <br> tags to newline characters
    for br in soup_element.find_all("br"):
        br.replace_with(NavigableString("\n"))


def clean_extracted_lines(lines):
    """Removes UI buttons (Show less, Like, Comment, reaction counts, video error banners) while keeping 1:1 paragraph spacing."""
    cleaned = []
    for line in lines:
        # Remove inline trailing "See less" / "顯示較少" / "See more" / "查看更多" attached to the last hashtag line
        line = re.sub(r"\s*(See less|顯示較少|See more|查看更多|顯示更多)\s*$", "", line, flags=re.IGNORECASE).rstrip()
        stripped = line.strip()

        # Stop immediately if we hit the video error banner or reaction/comment footer
        if stripped.lower() in UI_STOP_PHRASES:
            break
        if any(err in stripped for err in ["很抱歉，播放此影片時發生問題", "Trouble playing this video", "所有心情："]):
            break
        # Skip standalone numeric reaction/share counts at the bottom
        if re.fullmatch(r"\d+(\.\d+)?[KMW萬]?", stripped):
            continue

        cleaned.append(stripped)

    # Collapse 3+ consecutive empty lines down to a single empty line
    result = "\n".join(cleaned).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def extract_1to1_caption(soup):
    """Extracts the 1:1 post caption with exact line spacing, emojis, and zero UI footer noise."""
    # Priority 1: Use Facebook's dedicated message container if present
    msg_container = (
        soup.find("div", {"data-ad-preview": "message"})
        or soup.find("div", {"data-ad-comet-preview": "message"})
        or soup.find("div", {"data-ad-rendering-role": "story_message"})
    )

    target_root = msg_container if msg_container else soup
    prepare_dom_for_1to1_text(target_root)

    # Collect leaf dir="auto" divs (each leaf div in FB represents one visual paragraph/block)
    paragraphs = []
    leaf_divs = []
    for div in target_root.find_all("div", {"dir": "auto"}):
        if not div.find("div", {"dir": "auto"}):
            leaf_divs.append(div)

    if leaf_divs:
        for idx, div in enumerate(leaf_divs):
            # Join inline spans/links on the SAME line with "" instead of "\n" so hashtags & emojis stay inline!
            block_text = "".join(div.strings).strip()
            if not block_text:
                continue

            # Check if this div was preceded by an empty spacer div in Facebook's DOM (indicating an intentional blank line)
            prev_sib = div.find_previous_sibling()
            has_spacer_before = False
            if prev_sib and prev_sib.name == "div" and not prev_sib.get_text(strip=True):
                has_spacer_before = True
            elif idx > 0 and div.parent != leaf_divs[idx - 1].parent:
                # Different parent wrapper in Facebook's message DOM indicates a paragraph break (blank line)
                has_spacer_before = True

            if has_spacer_before and paragraphs:
                paragraphs.append("")
            paragraphs.append(block_text)
    else:
        # Fallback if no dir="auto" divs (e.g., plain text node)
        raw_text = "".join(target_root.strings)
        paragraphs = [line.strip() for line in raw_text.splitlines()]

    return clean_extracted_lines(paragraphs)


def parse_single_article(page, article, resolved_page_url):
    expand_all_see_more(page, article)

    post_html = article.inner_html()
    soup = BeautifulSoup(post_html, "html.parser")

    # 1. Extract Permanent Post Link / ID
    post_url = None
    post_id = None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if any(p in href for p in ["/posts/", "/permalink/", "story_fbid=", "/videos/", "/reel/", "/photos/", "fbid="]):
            clean_href = href.split("?")[0] if ("story_fbid=" not in href and "fbid=" not in href) else href.split("&")[0]
            if clean_href.startswith("/"):
                clean_href = f"https://www.facebook.com{clean_href}"
            post_url = clean_href
            post_id = normalize_fb_url(clean_href)
            break

    # 2. Check for Videos / Reels and Images BEFOREprepare_dom_for_1to1_text strips <img> tags
    video_url = None
    if soup.find("video") or (post_url and ("/videos/" in post_url or "/reel/" in post_url)):
        video_url = post_url or resolved_page_url
        for a in soup.find_all("a", href=True):
            if "/videos/" in a["href"] or "/reel/" in a["href"]:
                v_href = a["href"].split("?")[0]
                video_url = f"https://www.facebook.com{v_href}" if v_href.startswith("/") else v_href
                post_id = normalize_fb_url(video_url) or post_id
                break

    image_urls = []
    if not video_url:
        for img in soup.find_all("img", src=True):
            src = img["src"]
            if is_valid_post_image(src, img.get("width"), img.get("height")):
                if src not in image_urls:
                    image_urls.append(src)

        has_more_overlay = bool(re.search(r"\+\d+", soup.get_text()))
        if has_more_overlay and len(image_urls) >= 4 and post_url:
            try:
                album_page = page.context.new_page()
                album_page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
                time.sleep(3)
                dismiss_login_popups(album_page)
                album_soup = BeautifulSoup(album_page.content(), "html.parser")
                for img in album_soup.find_all("img", src=True):
                    src = img["src"]
                    if is_valid_post_image(src, img.get("width"), img.get("height")) and src not in image_urls:
                        image_urls.append(src)
                album_page.close()
            except Exception as e:
                print(f"Album expansion note: {e}")

    # 3. Extract 1:1 Post Text (with emojis and exact line breaks)
    post_text = extract_1to1_caption(soup)

    # 4. If caption was still truncated on timeline (e.g., "..."), fetch from post permalink or og:description
    if ("..." in post_text[-15:] or len(post_text) < 25) and post_url:
        try:
            detail_page = page.context.new_page()
            detail_page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(3)
            dismiss_login_popups(detail_page)
            expand_all_see_more(detail_page)
            detail_soup = BeautifulSoup(detail_page.content(), "html.parser")

            # og:description on Facebook preserves the exact 1:1 original author line breaks & emojis!
            meta_desc = detail_soup.find("meta", {"property": "og:description"})
            if meta_desc and meta_desc.get("content") and len(meta_desc["content"].strip()) > len(post_text):
                post_text = meta_desc["content"].strip()
            else:
                dom_candidate = extract_1to1_caption(detail_soup)
                if len(dom_candidate) > len(post_text):
                    post_text = dom_candidate
            detail_page.close()
        except Exception as e:
            print(f"Detail page text expansion note: {e}")

    text_fingerprint = hashlib.sha256(post_text[:80].encode("utf-8")).hexdigest()[:12] if post_text else ""
    if not post_id:
        post_id = text_fingerprint or hashlib.sha256((image_urls[0] if image_urls else str(time.time())).encode("utf-8")).hexdigest()[:16]

    return {
        "id": post_id,
        "text_hash": text_fingerprint,
        "url": post_url or resolved_page_url,
        "text": post_text,
        "images": image_urls,
        "video_url": video_url
    }


def resolve_start_from_url(context, share_url):
    print(f"Resolving target start post: {share_url}")
    p = context.new_page()
    target_id = normalize_fb_url(share_url)
    target_text_snippet = ""
    try:
        p.goto(share_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(4)
        dismiss_login_popups(p)
        expand_all_see_more(p)
        final_url = p.url
        target_id = normalize_fb_url(final_url)
        soup = BeautifulSoup(p.content(), "html.parser")
        meta_desc = soup.find("meta", {"property": "og:description"})
        if meta_desc and meta_desc.get("content"):
            target_text_snippet = meta_desc["content"].strip()[:30]
        else:
            target_text_snippet = extract_1to1_caption(soup)[:30]
    except Exception as e:
        print(f"Warning resolving START_FROM URL: {e}")
    finally:
        p.close()
    return target_id, target_text_snippet


def scrape_recent_fb_posts(page_url, start_from_url=None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 1000},
            locale="zh-TW"
        )

        if FB_COOKIES_JSON:
            try:
                context.add_cookies(json.loads(FB_COOKIES_JSON))
            except Exception as e:
                print(f"Cookie load warning: {e}")

        target_start_id, target_start_snippet = (None, None)
        if start_from_url:
            target_start_id, target_start_snippet = resolve_start_from_url(context, start_from_url)

        page = context.new_page()
        print(f"Navigating to {page_url}...")
        page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(5)

        resolved_page_url = page.url.split("?")[0] if "profile.php" not in page.url else page.url
        dismiss_login_popups(page)

        for _ in range(5):
            page.evaluate("window.scrollBy(0, 900)")
            time.sleep(1.5)
            dismiss_login_popups(page)
            expand_all_see_more(page)

        articles = page.locator('div[role="article"]').all()
        if not articles:
            browser.close()
            raise RuntimeError("No timeline posts found.")

        collected_posts = []
        seen_in_run = set()

        for article in articles:
            if len(collected_posts) >= MAX_POSTS_TO_CHECK:
                break
            try:
                raw_text = article.inner_text(timeout=2000)
                first_lines = "\n".join(raw_text.splitlines()[:3])
                if any(pin_word in first_lines for pin_word in ["Pinned post", "置頂貼文", "已置頂"]):
                    continue

                post_data = parse_single_article(page, article, resolved_page_url)
                if not post_data["text"] and not post_data["images"] and not post_data["video_url"]:
                    continue
                if post_data["id"] in seen_in_run:
                    continue

                seen_in_run.add(post_data["id"])
                collected_posts.append(post_data)
            except Exception as e:
                print(f"Skipping article due to parse error: {e}")
                continue

        browser.close()

    return collected_posts, target_start_id, target_start_snippet


def send_to_discord(post):
    lines = []
    if post["text"]:
        lines.append(post["text"])

    if post["video_url"]:
        lines.append(f"🎥 **Watch Video:** <{post['video_url']}>")
    elif post["url"]:
        lines.append(f"🔗 **Post Link:** <{post['url']}>")

    full_text = "\n\n".join(lines).strip()

    if full_text:
        for start_idx in range(0, len(full_text), 1950):
            chunk = full_text[start_idx:start_idx + 1950]
            payload = {
                "content": chunk,
                "flags": 4  # 4 = SUPPRESS_EMBEDS
            }
            r = requests.post(TARGET_WEBHOOK, json=payload, timeout=20)
            r.raise_for_status()
            time.sleep(0.5)
        print(f"Sent text message for post {post['id']} to Discord.")

    images = post.get("images", [])
    if not images:
        return

    downloaded_files = []
    for idx, img_url in enumerate(images):
        try:
            img_resp = requests.get(img_url, timeout=15)
            if img_resp.status_code == 200 and len(img_resp.content) > 1500:
                downloaded_files.append((f"image_{idx + 1}.jpg", img_resp.content))
        except Exception as e:
            print(f"Warning: Failed to download image #{idx + 1}: {e}")

    if not downloaded_files:
        return

    batch_size = 10
    for batch_start in range(0, len(downloaded_files), batch_size):
        batch = downloaded_files[batch_start:batch_start + batch_size]
        files_payload = {
            f"file{i}": (filename, io.BytesIO(raw_bytes), "image/jpeg")
            for i, (filename, raw_bytes) in enumerate(batch)
        }
        r_img = requests.post(TARGET_WEBHOOK, files=files_payload, timeout=60)
        r_img.raise_for_status()
        print(f"Uploaded {len(batch)} image(s) in a single Discord message.")


if __name__ == "__main__":
    state_lines = load_state()
    start_from_url = None
    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    else:
        seen_ids = state_lines

    posts, target_start_id, target_start_snippet = scrape_recent_fb_posts(FB_PAGE_URL, start_from_url)
    print(f"Collected {len(posts)} recent posts from timeline (newest first).")

    posts_to_send = []

    if start_from_url:
        matched_index = None
        for idx, p in enumerate(posts):
            if (target_start_id and target_start_id in (p["id"], p["url"])) or (
                target_start_snippet and target_start_snippet[:15] in p["text"]
            ):
                matched_index = idx
                break

        if matched_index is not None:
            print(f"Matched target start post at position #{matched_index + 1} on timeline!")
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        else:
            posts_to_send = list(reversed(posts[:2]))
    elif not seen_ids:
        posts_to_send = [posts[0]] if posts else []
    else:
        for p in posts:
            if p["id"] in seen_ids or (p["text_hash"] and p["text_hash"] in seen_ids):
                break
            posts_to_send.append(p)
        posts_to_send.reverse()

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} post(s) to Discord in chronological order...")
        for p in posts_to_send:
            send_to_discord(p)
            time.sleep(2)

        for p in reversed(posts):
            if p["id"] not in seen_ids:
                seen_ids.append(p["id"])
            if p["text_hash"] and p["text_hash"] not in seen_ids:
                seen_ids.append(p["text_hash"])
        save_state(seen_ids)
    else:
        print("No new posts since last check.")
