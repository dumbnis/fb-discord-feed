import os
import re
import io
import json
import time
import hashlib
import html
import requests
from urllib.parse import unquote, urlparse, parse_qs, quote
from bs4 import BeautifulSoup, NavigableString
from playwright.sync_api import sync_playwright

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()

STATE_FILE = "last_post_id.txt"
MAX_POSTS_TO_CHECK = 12
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"

CRAWLER_HEADERS = {
    "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8"
}

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8"
}

LOGIN_WALL_SIGNATURES = [
    "探索你喜愛的事物", "建立新帳號", "電子郵件地址或手機號碼",
    "忘記密碼？", "登入或註冊即可查看", "log in or sign up to view",
    "create new account", "亂數產生", "meta pay"
]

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
    unique_ids = list(dict.fromkeys(x for x in seen_ids if x))
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(unique_ids[-60:]) + "\n")


def normalize_fb_url(url):
    if not url:
        return ""
    url = unquote(url).strip()
    patterns = [
        r"(pfbid[A-Za-z0-9]+)",
        r"/reel/(\d+)",
        r"/videos/(\d+)",
        r"story_fbid=([A-Za-z0-9]+)",
        r"/posts/([A-Za-z0-9]+)",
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


def is_same_post(p1, p2):
    if not p1 or not p2:
        return False
    if p1.get("id") and p2.get("id") and p1["id"] == p2["id"]:
        return True
    if p1.get("text_hash") and p2.get("text_hash") and p1["text_hash"] == p2["text_hash"]:
        return True
    n1 = p1.get("norm_text", "")
    n2 = p2.get("norm_text", "")
    if len(n1) >= 20 and len(n2) >= 20 and (n1[:25] in n2 or n2[:25] in n1):
        return True
    return False


def is_login_wall_text(text):
    if not text:
        return True
    low = text.lower().strip()
    if low == "facebook" or low.startswith("facebook\n"):
        return True
    return any(sig in low for sig in LOGIN_WALL_SIGNATURES)


def upscale_fb_image_url(url):
    if not url or "scontent" not in url:
        return ""
    clean = html.unescape(url).split("?")[0]
    clean = re.sub(r'/[ps]\d+x\d+/', '/', clean)
    clean = re.sub(r'/frt/\d+x\d+/', '/', clean)
    clean = re.sub(r'_[a-z]\.(jpg|png|webp)', r'_o.\1', clean)
    return clean


def is_valid_post_image(src):
    if not src or "scontent" not in src:
        return False
    blocked = [
        "emoji.php", "p50x50", "s50x50", "p36x36", "p40x40",
        "p60x60", "p100x100", "s100x100", "rsrc.php", "static.xx.fbcdn"
    ]
    if any(b in src for b in blocked):
        return False
    return True


def get_image_file_id(url):
    m = re.search(r"/(\d+_\d+_\d+_[a-zA-Z])\.(?:jpg|png|webp)", url)
    if m:
        return m.group(1)
    return url.split("?")[0]


def extract_hd_images_from_container(container):
    hd_images = []
    seen_fids = set()

    for img in container.find_all("img"):
        raw_src = img.get("src", "") or img.get("data-src", "")
        upscaled = upscale_fb_image_url(raw_src)
        if is_valid_post_image(upscaled):
            fid = get_image_file_id(upscaled)
            if fid not in seen_fids:
                seen_fids.add(fid)
                hd_images.append(upscaled)

    for el in container.find_all(style=True):
        style = el["style"]
        m = re.search(r'url\("?(https://[^"\']+scontent[^"\']+)"?\)', style)
        if m:
            upscaled = upscale_fb_image_url(m.group(1))
            if is_valid_post_image(upscaled):
                fid = get_image_file_id(upscaled)
                if fid not in seen_fids:
                    seen_fids.add(fid)
                    hd_images.append(upscaled)

    return hd_images


def extract_hd_images_via_tab(context, image_urls):
    """Opens each image link in a new browser tab to let Facebook's viewer resolve master resolution."""
    hd_bytes_list = []
    seen_fids = set()

    for idx, img_url in enumerate(image_urls[:10]):
        page = context.new_page()
        try:
            page.goto(img_url, wait_until="domcontentloaded", timeout=20000)
            time.sleep(1.5)

            best_src = page.evaluate("""() => {
                const imgs = Array.from(document.querySelectorAll('img'));
                let largest = '';
                let maxArea = 0;
                for (const img of imgs) {
                    const src = img.src || '';
                    if (src.includes('scontent')) {
                        const area = (img.naturalWidth || img.width || 0) * (img.naturalHeight || img.height || 0);
                        if (area >= maxArea) {
                            maxArea = area;
                            largest = src;
                        }
                    }
                }
                return largest || (imgs.length > 0 ? imgs[0].src : '');
            }""")

            target_url = best_src if best_src and "scontent" in best_src else img_url
            target_url = upscale_fb_image_url(target_url)

            img_resp = requests.get(target_url, headers=BROWSER_HEADERS, timeout=25)
            if img_resp.status_code == 200 and len(img_resp.content) > 1500:
                fid = get_image_file_id(target_url)
                if fid not in seen_fids:
                    seen_fids.add(fid)
                    content_type = img_resp.headers.get("Content-Type", "image/jpeg")
                    ext = "png" if "png" in content_type else "jpg"
                    hd_bytes_list.append((f"image_{idx + 1}.{ext}", img_resp.content, content_type))
        except Exception as e:
            print(f"Warning: Failed opening image tab #{idx + 1}: {e}")
        finally:
            page.close()

    return hd_bytes_list


def prepare_dom_for_1to1_text(soup_element):
    for hide_el in soup_element.find_all(class_="text_exposed_hide"):
        hide_el.decompose()
    for show_el in soup_element.find_all(class_="text_exposed_show"):
        show_el.unwrap()
    for el in soup_element.find_all(["a", "div", "span"]):
        if el.attrs and (el.get("role") == "button" or el.name == "a"):
            txt = el.get_text(strip=True).lower()
            if txt in ["查看更多", "see more", "顯示更多", "更多", "... 更多", "…更多"]:
                el.decompose()

    for img in soup_element.find_all("img"):
        alt = img.get("alt", "")
        src = img.get("src", "")
        if alt and ("emoji.php" in src or len(alt) <= 4):
            img.replace_with(NavigableString(alt))
        else:
            img.decompose()

    for a in soup_element.find_all("a", href=True):
        href = a["href"]
        if "l.facebook.com/l
