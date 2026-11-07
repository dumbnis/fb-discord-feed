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
        f.write("\n".join(seen_ids[-50:]) + "\n")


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


def is_valid_post_image(src):
    if not src or "scontent" not in src:
        return False
    blocked = ["emoji.php", "p50x50", "s50x50", "p36x36", "p40x40", "p60x60", "p100x100", "rsrc.php"]
    if any(b in src for b in blocked):
        return False
    return True


def unlock_and_dismiss_popups(page):
    try:
        page.evaluate("""() => {
            const closeBtns = document.querySelectorAll('div[aria-label="Close"], div[aria-label="關閉"], div[role="button"][aria-label="Close"]');
            for (const btn of closeBtns) {
                if (btn.offsetParent !== null) { btn.click(); }
            }
            const dialogs = document.querySelectorAll('div[role="dialog"], div[data-nosnippet]');
            for (const d of dialogs) {
                if (d.innerText && (d.innerText.includes('登入') || d.innerText.includes('Log in'))) {
                    d.remove();
                }
            }
            document.documentElement.style.overflow = 'auto';
            document.body.style.overflow = 'auto';
        }""")
    except Exception:
        pass


def expand_all_see_more(page, container=None):
    try:
        target = container if container else page
        target.evaluate("""(root) => {
            const doc = root || document;
            const buttons = doc.querySelectorAll('div[role="button"], span[role="button"]');
            for (const btn of buttons) {
                const txt = (btn.innerText || '').trim().toLowerCase();
                if (['see more', '查看更多', '顯示更多', '更多'].includes(txt)) {
                    btn.click();
                }
            }
        }""")
        time.sleep(1.0)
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
        if any(err in stripped for err in ["很抱歉，播放此影片時發生問題", "Trouble playing this video", "所有心情：", "登入或註冊即可查看", "探索你喜愛的事物"]):
            break
        if re.fullmatch(r"\d+(\.\d+)?[KMW萬]?", stripped):
            continue
        cleaned.append(stripped)
    result = "\n".join(cleaned).strip()
    return re.sub(r"\n{3,}", "\n\n", result)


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
            has_spacer = (prev_sib and prev_sib.name == "div" and not prev_sib.get_text(strip=True)) or (idx > 0 and div.parent != leaf_divs[idx - 1].parent)
            if has_spacer and paragraphs:
                paragraphs.append("")
            paragraphs.append(block_text)
    else:
        paragraphs = [line.strip() for line in "".join(target_root.strings).splitlines()]

    return clean_extracted_lines(paragraphs)


def parse_article_element(page, article, resolved_page_url):
    expand_all_see_more(page, article)
    soup = BeautifulSoup(article.inner_html(), "html.parser")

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

    video_url = post_url if (post_url and ("/videos/" in post_url or "/reel/" in post_url)) or soup.find("video") else None

    image_urls = []
    if not video_url:
        for img in soup.find_all("img", src=True):
            src = img["src"]
            if is_valid_post_image(src):
                if src not in image_urls:
                    image_urls.append(src)

    post_text = extract_1to1_caption(soup)

    norm_text = clean_alphanumeric(post_text)
    text_hash = hashlib.sha256(norm_text[:80].encode("utf-8")).hexdigest()[:12] if norm_text else ""
    if not post_id:
        post_id = text_hash or hashlib.sha256(str(time.time()).encode("utf-8")).hexdigest()[:16]

    return {
        "id": post_id,
        "text_hash": text_hash,
        "norm_text": norm_text[:80],
        "url": post_url or resolved_page_url,
        "text": post_text,
        "images": image_urls,
        "video_url": video_url
    }


def fetch_direct_post(context, url):
    print(f"Scraping direct URL: {url}")
    p = context.new_page()
    try:
        p.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)
        unlock_and_dismiss_popups(p)
        expand_all_see_more(p)
        p.evaluate("window.scrollBy(0, 800)")
        time.sleep(2)

        soup = BeautifulSoup(p.content(), "html.parser")
        
        # Dedicated check for single post permalinks
        txt = ""
        msg_divs = soup.find_all("div", {"data-ad-preview": "message"}) + soup.find_all("div", {"data-ad-comet-preview": "message"})
        if msg_divs:
            prepare_dom_for_1to1_text(msg_divs[0])
            txt = clean_extracted_lines([msg_divs[0].get_text(separator="\n", strip=True)])

        if not txt or len(txt) < 10:
            txt = extract_1to1_caption(soup)

        if not txt or "探索你喜愛的事物" in txt:
            meta = soup.find("meta", {"property": "og:description"})
            if meta and meta.get("content"):
                val = meta["content"].strip()
                if "探索你喜愛的事物" not in val:
                    txt = val

        imgs = []
        for img in soup.find_all("img", src=True):
            src = img["src"]
            if is_valid_post_image(src) and src not in imgs:
                imgs.append(src)

        norm_t = clean_alphanumeric(txt)

        return {
            "id": normalize_fb_url(url) or "direct",
            "text_hash": hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12] if norm_t else "",
            "norm_text": norm_t[:80],
            "url": url.split("?")[0],
            "text": txt if "探索你喜愛的事物" not in txt else "",
            "images": list(dict.fromkeys(imgs)),
            "video_url": url if "/reel/" in url or "/videos/" in url else None
        }
    except Exception as e:
        print(f"Direct scrape error: {e}")
        return None
    finally:
        p.close()


def send_to_discord(post, is_first=True):
    lines = []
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
        for i in range(0, len(full_text), 1950):
            requests.post(TARGET_WEBHOOK, json={"content": full_text[i:i+1950], "flags": 4}, timeout=20)
            time.sleep(0.4)

    images = post.get("images", [])
    if images:
        files = {}
        for idx, img_url in enumerate(images[:10]):
            try:
                res = requests.get(img_url, timeout=10)
                if res.status_code == 200 and len(res.content) > 1500:
                    files[f"file{idx}"] = (f"img_{idx}.jpg", io.BytesIO(res.content), "image/jpeg")
            except Exception:
                pass
        if files:
            requests.post(TARGET_WEBHOOK, files=files, timeout=60)


if __name__ == "__main__":
    state_lines = load_state()
    start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip() if (len(state_lines) == 1 and state_lines[0].startswith("START_FROM:")) else None
    seen_ids = state_lines if not start_from_url else []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 1000},
            locale="zh-TW"
        )

        start_post = fetch_direct_post(context, start_from_url) if start_from_url else None

        page = context.new_page()
        page.goto(FB_PAGE_URL, wait_until="domcontentloaded", timeout=45000)
        time.sleep(4)
        unlock_and_dismiss_popups(page)

        posts = []
        for _ in range(4):
            unlock_and_dismiss_popups(page)
            expand_all_see_more(page)
            for article in page.locator('div[role="article"]').all():
                try:
                    data = parse_article_element(page, article, FB_PAGE_URL)
                    if (data["text"] or data["images"] or data["video_url"]) and data["id"] not in [x["id"] for x in posts]:
                        posts.append(data)
                except Exception:
                    pass
            page.evaluate("window.scrollBy(0, 1200)")
            time.sleep(2.0)

        browser.close()

    posts_to_send = []
    if start_post:
        matched_index = None
        for idx, p in enumerate(posts):
            if p["id"] == start_post["id"] or (start_post["text_hash"] and p["text_hash"] == start_post["text_hash"]):
                matched_index = idx
                break
        if matched_index is not None:
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        else:
            remaining = [x for x in reversed(posts) if x["id"] != start_post["id"]]
            posts_to_send = [start_post] + remaining
    elif not seen_ids:
        posts_to_send = list(reversed(posts)) if posts else []
    else:
        for p in posts:
            if p["id"] in seen_ids or p["text_hash"] in seen_ids:
                break
            posts_to_send.append(p)
        posts_to_send.reverse()

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} post(s) to Discord...")
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            time.sleep(1.5)

        all_seen = set(seen_ids)
        if start_post:
            all_seen.add(start_post["id"])
        for p in posts:
            all_seen.add(p["id"])
        save_state(list(all_seen))
