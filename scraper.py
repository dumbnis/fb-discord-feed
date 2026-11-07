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
MAX_POSTS_TO_CHECK = 10
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"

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
        f.write("\n".join(seen_ids[-40:]) + "\n")


def resolve_share_url_via_http(url):
    if "/share/" not in url:
        return url
    try:
        headers = {
            "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8"
        }
        r = requests.get(url, headers=headers, allow_redirects=True, timeout=15)
        final_url = r.url
        if "login" in final_url and "next=" in final_url:
            parsed_q = parse_qs(urlparse(final_url).query)
            if "next" in parsed_q:
                final_url = unquote(parsed_q["next"][0])
        m = re.search(r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']', r.text)
        if m:
            final_url = unquote(m.group(1)).replace("&amp;", "&")
        return final_url
    except Exception:
        return url


def normalize_fb_url(url):
    if not url:
        return ""
    url = unquote(url).strip()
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


def clean_alphanumeric(text):
    if not text:
        return ""
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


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


def unlock_and_dismiss_popups(page):
    try:
        page.evaluate("""() => {
            const closeBtns = document.querySelectorAll('div[aria-label="Close"], div[aria-label="關閉"], div[role="button"][aria-label="Close"]');
            for (const btn of closeBtns) {
                if (btn.offsetParent !== null) {
                    btn.click();
                }
            }
            const dialogs = document.querySelectorAll('div[role="dialog"], div[data-nosnippet]');
            for (const d of dialogs) {
                if (d.innerText && (d.innerText.includes('登入') || d.innerText.includes('Log in') || d.innerText.includes('建立新帳號'))) {
                    d.remove();
                }
            }
            document.documentElement.style.overflow = 'auto';
            document.body.style.overflow = 'auto';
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
        time.sleep(0.8)
    except Exception:
        pass


def prepare_dom_for_1to1_text(soup_element):
    for img in soup_element.find_all("img"):
        alt = img.get("alt", "")
        src = img.get("src", "")
        if alt and ("emoji.php" in src or len(alt) <= 4):
            img.replace_with(NavigableString(alt))
        else:
            img.decompose()

    for a in soup_element.find_all("a", href=True):
        href = a["href"]
        if "l.facebook.com/l.php?u=" in href:
            parsed = parse_qs(urlparse(href).query)
            if "u" in parsed:
                a.string = unquote(parsed["u"][0])

    for br in soup_element.find_all("br"):
        br.replace_with(NavigableString("\n"))


def clean_extracted_lines(lines):
    cleaned = []
    for line in lines:
        line = re.sub(r"\s*(See less|顯示較少|See more|查看更多|顯示更多)\s*$", "", line, flags=re.IGNORECASE).rstrip()
        stripped = line.strip()

        if stripped.lower() in UI_STOP_PHRASES:
            break
        if any(err in stripped for err in [
            "很抱歉，播放此影片時發生問題",
            "Trouble playing this video",
            "所有心情：",
            "登入或註冊即可查看",
            "在 Facebook 上查看貼文"
        ]):
            break
        if re.fullmatch(r"\d+(\.\d+)?[KMW萬]?", stripped):
            continue

        cleaned.append(stripped)

    result = "\n".join(cleaned).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def extract_1to1_caption(soup):
    msg_container = (
        soup.find("div", {"data-ad-preview": "message"})
        or soup.find("div", {"data-ad-comet-preview": "message"})
        or soup.find("div", {"data-ad-rendering-role": "story_message"})
    )

    target_root = msg_container if msg_container else soup
    prepare_dom_for_1to1_text(target_root)

    paragraphs = []
    leaf_divs = []
    for div in target_root.find_all("div", {"dir": "auto"}):
        if not div.find("div", {"dir": "auto"}):
            leaf_divs.append(div)

    if leaf_divs:
        for idx, div in enumerate(leaf_divs):
            block_text = "".join(div.strings).strip()
            if not block_text:
                continue

            prev_sib = div.find_previous_sibling()
            has_spacer_before = False
            if prev_sib and prev_sib.name == "div" and not prev_sib.get_text(strip=True):
                has_spacer_before = True
            elif idx > 0 and div.parent != leaf_divs[idx - 1].parent:
                has_spacer_before = True

            if has_spacer_before and paragraphs:
                paragraphs.append("")
            paragraphs.append(block_text)
    else:
        raw_text = "".join(target_root.strings)
        paragraphs = [line.strip() for line in raw_text.splitlines()]

    return clean_extracted_lines(paragraphs)


def parse_single_article(page, article, resolved_page_url):
    expand_all_see_more(page, article)

    post_html = article.inner_html()
    soup = BeautifulSoup(post_html, "html.parser")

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
                unlock_and_dismiss_popups(album_page)
                album_soup = BeautifulSoup(album_page.content(), "html.parser")
                for img in album_soup.find_all("img", src=True):
                    src = img["src"]
                    if is_valid_post_image(src, img.get("width"), img.get("height")) and src not in image_urls:
                        image_urls.append(src)
                album_page.close()
            except Exception:
                pass

    post_text = extract_1to1_caption(soup)

    if ("..." in post_text[-15:] or len(post_text) < 25) and post_url:
        try:
            detail_page = page.context.new_page()
            detail_page.goto(post_url, wait_until="domcontentloaded", timeout=30000)
            time.sleep(3)
            unlock_and_dismiss_popups(detail_page)
            expand_all_see_more(detail_page)
            detail_soup = BeautifulSoup(detail_page.content(), "html.parser")
            dom_candidate = extract_1to1_caption(detail_soup)
            if len(dom_candidate) > len(post_text):
                post_text = dom_candidate
            detail_page.close()
        except Exception:
            pass

    norm_text = clean_alphanumeric(post_text)
    text_fingerprint = hashlib.sha256(norm_text[:80].encode("utf-8")).hexdigest()[:12] if norm_text else ""
    if not post_id:
        post_id = text_fingerprint or hashlib.sha256((image_urls[0] if image_urls else str(time.time())).encode("utf-8")).hexdigest()[:16]

    return {
        "id": post_id,
        "text_hash": text_fingerprint,
        "norm_text": norm_text[:80],
        "url": post_url or resolved_page_url,
        "text": post_text,
        "images": image_urls,
        "video_url": video_url
    }


def scrape_direct_post_url(context, target_url):
    resolved_target = resolve_share_url_via_http(target_url)
    p = context.new_page()
    scraped_post = None
    try:
        p.goto(resolved_target, wait_until="domcontentloaded", timeout=45000)
        time.sleep(4)
        unlock_and_dismiss_popups(p)
        expand_all_see_more(p)

        current_url = p.url
        articles = p.locator('div[role="article"]').all()
        if articles:
            scraped_post = parse_single_article(p, articles[0], current_url)
            scraped_post["id"] = normalize_fb_url(current_url) or scraped_post["id"]
            scraped_post["url"] = current_url.split("?")[0]
        else:
            soup = BeautifulSoup(p.content(), "html.parser")
            imgs = [img["src"] for img in soup.find_all("img", src=True) if is_valid_post_image(img["src"], img.get("width"), img.get("height"))]
            txt = extract_1to1_caption(soup)
            if not txt:
                meta_desc = soup.find("meta", {"property": "og:description"})
                if meta_desc and meta_desc.get("content"):
                    txt = meta_desc["content"].strip()
            norm_t = clean_alphanumeric(txt)
            if txt or imgs:
                scraped_post = {
                    "id": normalize_fb_url(current_url) or hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12],
                    "text_hash": hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12] if norm_t else "",
                    "norm_text": norm_t[:80],
                    "url": current_url.split("?")[0],
                    "text": txt,
                    "images": list(dict.fromkeys(imgs)),
                    "video_url": current_url.split("?")[0] if ("/reel/" in current_url or "/videos/" in current_url) else None
                }
    except Exception:
        pass
    finally:
        p.close()
    return scraped_post


def prepare_playwright_cookies(raw_json_str):
    cookies = json.loads(raw_json_str)
    valid_cookies = []
    for c in cookies:
        cookie = {
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", ".facebook.com"),
            "path": c.get("path", "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False))
        }
        valid_cookies.append(cookie)
    return valid_cookies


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
                context.add_cookies(prepare_playwright_cookies(FB_COOKIES_JSON))
            except Exception:
                pass

        start_post_obj = None
        if start_from_url:
            start_post_obj = scrape_direct_post_url(context, start_from_url)

        page = context.new_page()
        page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(5)

        resolved_page_url = page.url.split("?")[0] if "profile.php" not in page.url else page.url
        unlock_and_dismiss_popups(page)

        collected_posts = []
        seen_keys = set()

        for scroll_step in range(8):
            unlock_and_dismiss_popups(page)
            expand_all_see_more(page)

            articles = page.locator('div[role="article"]').all()
            for article in articles:
                if len(collected_posts) >= MAX_POSTS_TO_CHECK:
                    break
                try:
                    raw_text = article.inner_text(timeout=1500)
                    first_lines = "\n".join(raw_text.splitlines()[:3])
                    if any(pin_word in first_lines for pin_word in ["Pinned post", "置頂貼文", "已置頂"]):
                        continue

                    post_data = parse_single_article(page, article, resolved_page_url)
                    if not post_data["text"] and not post_data["images"] and not post_data["video_url"]:
                        continue

                    dedup_key = post_data["text_hash"] or post_data["id"]
                    if dedup_key in seen_keys or post_data["id"] in seen_keys:
                        continue

                    seen_keys.add(dedup_key)
                    seen_keys.add(post_data["id"])
                    collected_posts.append(post_data)
                except Exception:
                    continue

            if len(collected_posts) >= MAX_POSTS_TO_CHECK:
                break
            page.mouse.wheel(0, 1200)
            page.evaluate("window.scrollBy(0, 1200)")
            time.sleep(2.0)

        browser.close()

    return collected_posts, start_post_obj


def send_to_discord(post, is_first=True):
    lines = []
    
    # Insert a horizontal divider between multiple posts sent in the same batch
    if not is_first:
        lines.append("---")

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
                "flags": 4
            }
            r = requests.post(TARGET_WEBHOOK, json=payload, timeout=20)
            r.raise_for_status()
            time.sleep(0.5)

    images = post.get("images", [])
    if not images:
        return

    downloaded_files = []
    for idx, img_url in enumerate(images):
        try:
            img_resp = requests.get(img_url, timeout=15)
            if img_resp.status_code == 200 and len(img_resp.content) > 1500:
                downloaded_files.append((f"image_{idx + 1}.jpg", img_resp.content))
        except Exception:
            pass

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


if __name__ == "__main__":
    state_lines = load_state()
    start_from_url = None
    start_from_text = None

    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    elif len(state_lines) == 1 and state_lines[0].startswith("START_TEXT:"):
        start_from_text = clean_alphanumeric(state_lines[0].replace("START_TEXT:", "", 1).strip())
        seen_ids = []
    else:
        seen_ids = state_lines

    posts, start_post_obj = scrape_recent_fb_posts(FB_PAGE_URL, start_from_url)
    posts_to_send = []

    if start_from_text:
        matched_index = None
        for idx, p in enumerate(posts):
            if start_from_text in p["norm_text"] or start_from_text in clean_alphanumeric(p["text"]):
                matched_index = idx
                break
        if matched_index is not None:
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        else:
            posts_to_send = list(reversed(posts))
    elif start_from_url:
        matched_index = None
        if start_post_obj:
            for idx, p in enumerate(posts):
                if (
                    p["id"] == start_post_obj["id"]
                    or (p["text_hash"] and p["text_hash"] == start_post_obj["text_hash"])
                    or (start_post_obj["norm_text"] and start_post_obj["norm_text"][:20] in p["norm_text"])
                ):
                    matched_index = idx
                    break

        if matched_index is not None:
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        elif start_post_obj and (start_post_obj["text"] or start_post_obj["images"]):
            remaining = [p for p in reversed(posts) if p["id"] != start_post_obj["id"]]
            posts_to_send = [start_post_obj] + remaining
        else:
            posts_to_send = list(reversed(posts))
    elif not seen_ids:
        posts_to_send = [posts[0]] if posts else []
    else:
        for p in posts:
            if p["id"] in seen_ids or (p["text_hash"] and p["text_hash"] in seen_ids):
                break
            posts_to_send.append(p)
        posts_to_send.reverse()

    if posts_to_send:
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            time.sleep(2)

        if start_post_obj:
            seen_ids.append(start_post_obj["id"])
            if start_post_obj["text_hash"]:
                seen_ids.append(start_post_obj["text_hash"])
        for p in reversed(posts):
            if p["id"] not in seen_ids:
                seen_ids.append(p["id"])
            if p["text_hash"] and p["text_hash"] not in seen_ids:
                seen_ids.append(p["text_hash"])
        save_state(seen_ids)
