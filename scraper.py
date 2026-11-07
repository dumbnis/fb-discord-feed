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
