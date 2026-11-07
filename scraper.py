import os
import re
import io
import json
import time
import hashlib
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()

STATE_FILE = "last_post_id.txt"
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"


def load_last_post_id():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    return "none"


def save_last_post_id(post_id):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write(str(post_id).strip())


def is_valid_post_image(src, width=None, height=None):
    """Filters out emojis, tiny profile avatars, and static UI sprites."""
    if not src or "scontent" not in src:
        return False
    blocked_patterns = ["emoji.php", "p50x50", "s50x50", "p36x36", "p40x40", "p60x60", "p100x100", "rsrc.php"]
    if any(pat in src for pat in blocked_patterns):
        return False
    if width and str(width).isdigit() and int(width) < 120:
        return False
    if height and str(height).isdigit() and int(height) < 120:
        return False
    return True


def dismiss_login_popups(page):
    """Closes Facebook's unauthenticated login modal overlay if it appears."""
    try:
        close_selectors = [
            'div[aria-label="Close"]',
            'div[role="button"][aria-label="Close"]',
            'i[data-visualcompletion="css-img"]'
        ]
        for sel in close_selectors:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1500):
                btn.click()
                time.sleep(1)
                break
    except Exception:
        pass


def scrape_latest_fb_post(page_url):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 1000},
            locale="en-US"
        )

        # Optional: Load cookies if provided
        if FB_COOKIES_JSON:
            try:
                cookies = json.loads(FB_COOKIES_JSON)
                context.add_cookies(cookies)
            except Exception as e:
                print(f"Cookie load warning: {e}")

        page = context.new_page()
        print(f"Navigating to {page_url}...")
        page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(5)

        # Automatically follows /share/ redirects to the canonical page URL
        resolved_page_url = page.url.split("?")[0] if "profile.php" not in page.url else page.url
        print(f"Resolved Page URL: {resolved_page_url}")

        dismiss_login_popups(page)

        # Scroll down to load timeline articles (past any pinned posts)
        for _ in range(3):
            page.evaluate("window.scrollBy(0, 700)")
            time.sleep(1.5)
            dismiss_login_popups(page)

        articles = page.locator('div[role="article"]').all()
        if not articles:
            browser.close()
            raise RuntimeError("No timeline posts found. Check FB_PAGE_URL or add FB_COOKIES_JSON.")

        # Select the first non-pinned post (fallback to first post if all appear pinned)
        target_article = None
        for article in articles:
            try:
                raw_text = article.inner_text(timeout=2000)
                if "Pinned post" in raw_text or "Pinned" in raw_text.splitlines()[:3]:
                    print("Skipping pinned post...")
                    continue
                target_article = article
                break
            except Exception:
                continue

        if target_article is None:
            target_article = articles[0]

        # Expand truncated text ("See more")
        try:
            see_more = target_article.locator('div[role="button"]:has-text("See more")').first
            if see_more.is_visible(timeout=1500):
                see_more.click()
                time.sleep(1)
        except Exception:
            pass

        post_html = target_article.inner_html()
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
                post_id = clean_href
                break

        # 2. Extract Post Text
        text_blocks = []
        for div in soup.find_all("div", {"dir": "auto"}):
            if not div.find("div", {"dir": "auto"}):
                block_text = div.get_text(separator="\n", strip=True)
                if block_text and block_text not in text_blocks and block_text.lower() != "see more":
                    text_blocks.append(block_text)
        post_text = "\n\n".join(text_blocks)

        # 3. Check for Videos / Reels
        video_url = None
        if soup.find("video") or (post_url and ("/videos/" in post_url or "/reel/" in post_url)):
            video_url = post_url or resolved_page_url
            for a in soup.find_all("a", href=True):
                if "/videos/" in a["href"] or "/reel/" in a["href"]:
                    v_href = a["href"].split("?")[0]
                    video_url = f"https://www.facebook.com{v_href}" if v_href.startswith("/") else v_href
                    break

        # 4. Extract Dynamic Number of Images (0, 1, or Multiple)
        image_urls = []
        if not video_url:
            for img in soup.find_all("img", src=True):
                src = img["src"]
                if is_valid_post_image(src, img.get("width"), img.get("height")):
                    if src not in image_urls:
                        image_urls.append(src)

            # Check if post has a "+X" multi-image overlay (5+ images in album)
            has_more_overlay = bool(re.search(r"\+\d+", soup.get_text()))
            if has_more_overlay and len(image_urls) >= 4:
                print("Detected +X multi-image gallery overlay. Clicking to collect remaining images...")
                try:
                    photo_links = target_article.locator('a[href*="/photo"], a[href*="fbid="]').all()
                    if photo_links:
                        photo_links[0].click()
                        time.sleep(2.5)
                        for _ in range(10):  # Collect up to 10 images in viewer
                            viewer_imgs = page.locator('div[role="dialog"] img[src*="scontent"]').all()
                            for v_img in viewer_imgs:
                                v_src = v_img.get_attribute("src")
                                if is_valid_post_image(v_src) and v_src not in image_urls:
                                    image_urls.append(v_src)
                            next_btn = page.locator('div[aria-label="Next photo"], div[aria-label="Next"]').first
                            if next_btn.is_visible(timeout=1000):
                                next_btn.click()
                                time.sleep(1)
                            else:
                                break
                except Exception as e:
                    print(f"Gallery expansion note: {e}")

        browser.close()

    # Fallback deterministic ID if permalink wasn't caught
    if not post_id:
        fingerprint = (post_text[:300] + (image_urls[0] if image_urls else "")).encode("utf-8")
        post_id = hashlib.sha256(fingerprint).hexdigest()[:20]

    print(f"Extracted Post -> Text length: {len(post_text)} | Images count: {len(image_urls)} | Video: {bool(video_url)}")
    return {
        "id": post_id,
        "url": post_url or resolved_page_url,
        "text": post_text,
        "images": image_urls,
        "video_url": video_url
    }


def send_to_discord(post):
    # --- PART 1: Send Text & Links (with SUPPRESS_EMBEDS) ---
    lines = []
    if post["text"]:
        lines.append(post["text"])

    if post["video_url"]:
        lines.append(f"🎥 **Watch Video:** <{post['video_url']}>")
    elif post["url"]:
        lines.append(f"🔗 **Post Link:** <{post['url']}>")

    full_text = "\n\n".join(lines).strip()

    if full_text:
        payload = {
            "content": full_text[:2000],
            "flags": 4  # 4 = SUPPRESS_EMBEDS (links remain clickable, no embed preview)
        }
        r = requests.post(TARGET_WEBHOOK, json=payload, timeout=20)
        r.raise_for_status()
        print("Sent text message to Discord thread.")

    # --- PART 2: Dynamically Send 0, 1, or Multiple Images ---
    images = post.get("images", [])
    if not images:
        print("0 images in this post. Skipping image upload.")
        return

    # Download valid images into memory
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

    # Send in batches of up to 10 images per Discord message (1 image or 10 images = 1 message)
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
    if not FB_PAGE_URL or not DISCORD_WEBHOOK_URL or not DISCORD_THREAD_ID:
        raise ValueError("Missing required environment variables: FB_PAGE_URL, DISCORD_WEBHOOK_URL, or DISCORD_THREAD_ID")

    last_id = load_last_post_id()
    post = scrape_latest_fb_post(FB_PAGE_URL)

    print(f"Latest Post ID: {post['id']} | Previously Saved ID: {last_id}")
    if post["id"] != last_id:
        print("New post detected! Dispatching to Discord thread...")
        send_to_discord(post)
        save_last_post_id(post["id"])
    else:
        print("No new posts since last check.")
