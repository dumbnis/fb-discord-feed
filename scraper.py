import os
import re
import io
import json
import time
import hashlib
import requests
from urllib.parse import unquote, urlparse, parse_qs
from bs4 import BeautifulSoup

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()

STATE_FILE = "last_post_id.txt"
MAX_POSTS_TO_CHECK = 10
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"

MOBILE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7"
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


def to_mbasic_url(url):
    if not url:
        return ""
    return url.replace("www.facebook.com", "mbasic.facebook.com").replace("m.facebook.com", "mbasic.facebook.com")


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


def fetch_mbasic_post_details(post_url):
    m_url = to_mbasic_url(post_url)
    try:
        r = requests.get(m_url, headers=MOBILE_HEADERS, timeout=15)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")

        full_story_link = None
        for a in soup.find_all("a", href=True):
            if any(lbl in a.get_text() for lbl in ["查看全文", "Full Story", "完整動態", "更多"]):
                full_story_link = a["href"]
                if not full_story_link.startswith("http"):
                    full_story_link = f"https://mbasic.facebook.com{full_story_link}"
                break

        if full_story_link:
            r_full = requests.get(full_story_link, headers=MOBILE_HEADERS, timeout=15)
            if r_full.status_code == 200:
                soup = BeautifulSoup(r_full.text, "html.parser")

        text_div = soup.find("div", {"data-ft": True}) or soup.find("div", id=re.compile(r"u_0_"))
        caption = ""
        if text_div:
            caption = text_div.get_text(separator="\n", strip=True)
        else:
            p_tags = soup.find_all("p")
            if p_tags:
                caption = "\n".join([p.get_text(strip=True) for p in p_tags if p.get_text(strip=True)])

        caption = re.sub(r"(讚|留言|分享|Full Story|See More|查看更多|載入中\.\.\.).*$", "", caption).strip()
        if caption == "载入中......" or caption == "載入中......" or not caption:
            caption = ""

        image_urls = []
        for a in soup.find_all("a", href=True):
            if "/photo.php?" in a["href"] or "pictoken" in a["href"] or "/photos/" in a["href"]:
                img_tag = a.find("img")
                if img_tag and img_tag.get("src"):
                    src = img_tag["src"]
                    if "scontent" in src and "p50x50" not in src:
                        high_res = src.replace("p50x50", "s720x720").replace("p100x100", "s720x720")
                        if high_res not in image_urls:
                            image_urls.append(high_res)

        video_url = post_url if ("/reel/" in post_url or "/videos/" in post_url or soup.find("video")) else None
        norm_text = clean_alphanumeric(caption)
        post_id = normalize_fb_url(post_url) or hashlib.sha256(norm_text[:80].encode("utf-8")).hexdigest()[:16]

        return {
            "id": post_id,
            "text_hash": hashlib.sha256(norm_text[:80].encode("utf-8")).hexdigest()[:12] if norm_text else "",
            "norm_text": norm_text[:80],
            "url": post_url.split("?")[0],
            "text": caption,
            "images": image_urls,
            "video_url": video_url
        }
    except Exception as e:
        print(f"Error fetching mbasic post {post_url}: {e}")
        return None


def scrape_mbasic_timeline(page_url):
    m_url = to_mbasic_url(page_url)
    print(f"Fetching mbasic timeline: {m_url}")
    try:
        r = requests.get(m_url, headers=MOBILE_HEADERS, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP status {r.status_code}")

        soup = BeautifulSoup(r.text, "html.parser")
        collected_posts = []
        seen_ids = set()

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if any(p in href for p in ["/story.php?", "/posts/", "/photos/", "/videos/", "/reel/"]):
                if "fbid=" in href or "story_fbid=" in href or "/posts/" in href or "/reel/" in href:
                    clean_href = href if href.startswith("http") else f"https://mbasic.facebook.com{href}"
                    clean_href = clean_href.split("&amp;")[0]

                    post_id = normalize_fb_url(clean_href)
                    if post_id and post_id not in seen_ids and len(collected_posts) < MAX_POSTS_TO_CHECK:
                        seen_ids.add(post_id)
                        post_obj = fetch_mbasic_post_details(clean_href)
                        if post_obj and (post_obj["text"] or post_obj["images"] or post_obj["video_url"]):
                            collected_posts.append(post_obj)
                            time.sleep(0.3)

        return collected_posts
    except Exception as e:
        print(f"Timeline scrape error: {e}")
        return []


def send_to_discord(post, is_first=True):
    lines = []
    if not is_first:
        lines.append("---")

    if post["text"]:
        lines.append(post["text"])

    if post["video_url"]:
        lines.append(f"🎥 **Watch Video:** <{post['video_url']}>")
    elif post["url"]:
        clean_web_url = post["url"].replace("mbasic.facebook.com", "www.facebook.com")
        lines.append(f"🔗 **Post Link:** <{clean_web_url}>")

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
            time.sleep(0.4)

    images = post.get("images", [])
    if not images:
        return

    downloaded_files = []
    for idx, img_url in enumerate(images):
        try:
            img_resp = requests.get(img_url, headers=MOBILE_HEADERS, timeout=15)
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

    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    else:
        seen_ids = state_lines

    posts = scrape_mbasic_timeline(FB_PAGE_URL)
    posts_to_send = []

    start_post_obj = None
    if start_from_url:
        start_post_obj = fetch_mbasic_post_details(start_from_url)

    if start_from_url and start_post_obj:
        matched_index = None
        for idx, p in enumerate(posts):
            if p["id"] == start_post_obj["id"] or (start_post_obj["text_hash"] and p["text_hash"] == start_post_obj["text_hash"]):
                matched_index = idx
                break

        if matched_index is not None:
            # Send from the matched start post up to the newest post in chronological order
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        else:
            # Send start post followed by all timeline posts
            remaining = [p for p in reversed(posts) if p["id"] != start_post_obj["id"]]
            posts_to_send = [start_post_obj] + remaining
    elif not seen_ids:
        # First ever run: send all collected timeline posts so nothing is missed
        posts_to_send = list(reversed(posts)) if posts else []
    else:
        for p in posts:
            if p["id"] in seen_ids or (p["text_hash"] and p["text_hash"] in seen_ids):
                break
            posts_to_send.append(p)
        posts_to_send.reverse()

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} post(s) to Discord...")
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            time.sleep(1.5)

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
    else:
        print("No new posts since last check.")
