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

STATE_FILE = "last_post_id.txt"
LOOKBACK_HOURS = 10
LOOKBACK_SECONDS = LOOKBACK_HOURS * 3600
MAX_POSTS_TO_CHECK = 10
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}" if DISCORD_THREAD_ID else DISCORD_WEBHOOK_URL

CRAWLER_HEADERS = {
    "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8"
}

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8"
}

BROWSER_NAV_HEADERS = {
    **BROWSER_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
}

LOGIN_WALL_SIGNATURES = [
    "探索你喜愛的事物", "建立新帳號", "電子郵件地址或手機號碼",
    "忘記密碼？", "登入或註冊即可查看", "log in or sign up to view",
    "create new account", "meta pay"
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
    return [] if lines == ["none"] else lines


def save_state(seen_ids):
    unique_ids = list(dict.fromkeys(x for x in seen_ids if x))
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(unique_ids[-80:]) + "\n")


def resolve_canonical_page_url(url):
    """Resolves /share/ links to the canonical Facebook Page URL without triggering a login wall."""
    if not url:
        return ""
    try:
        r = requests.get(url, headers=CRAWLER_HEADERS, allow_redirects=True, timeout=15)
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
        print(f"URL resolution note: {e}")
    return url.split("?")[0].rstrip("/")


def normalize_fb_url(url):
    if not url:
        return ""
    url = unquote(html.unescape(url)).strip()
    for pat in [
        r"(pfbid[A-Za-z0-9]+)",
        r"/reel/(\d+)",
        r"/videos/(\d+)",
        r"story_fbid=([A-Za-z0-9]+)",
        r"/posts/([A-Za-z0-9]+)",
        r"fbid=(\d+)"
    ]:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return url.split("?")[0].rstrip("/")


def clean_alphanumeric(text):
    return re.sub(r"[\W_]+", "", text or "", flags=re.UNICODE)


def compute_text_hash(text):
    norm = clean_alphanumeric(text)
    return hashlib.sha256(norm[:80].encode("utf-8")).hexdigest()[:12] if norm else ""


def is_same_post(p1, p2):
    if not p1 or not p2:
        return False
    if p1.get("id") and p2.get("id") and p1["id"] == p2["id"]:
        return True
    if p1.get("text_hash") and p2.get("text_hash") and p1["text_hash"] == p2["text_hash"]:
        return True
    n1, n2 = p1.get("norm_text", ""), p2.get("norm_text", "")
    return len(n1) >= 20 and len(n2) >= 20 and (n1[:25] in n2 or n2[:25] in n1)


def is_seen_post(post, seen_set):
    return bool(
        (post.get("id") and post["id"] in seen_set)
        or (post.get("text_hash") and post["text_hash"] in seen_set)
    )


def is_login_wall_text(text):
    if not text:
        return True
    low = text.lower().strip()
    return low == "facebook" or low.startswith("facebook\n") or any(sig in low for sig in LOGIN_WALL_SIGNATURES)


def extract_post_timestamp(container, now_ts=None):
    """Extracts Unix epoch timestamp (seconds) from data-utime, JSON creation_time, or relative time text."""
    now_ts = now_ts or int(time.time())

    abbr = container.find("abbr", attrs={"data-utime": True})
    if abbr and str(abbr["data-utime"]).isdigit():
        return int(abbr["data-utime"])

    raw_html = str(container)
    m_json = re.search(r'"(?:creation_time|publish_time)"\s*:\s*(\d{10})', raw_html)
    if m_json:
        return int(m_json.group(1))

    header_text = " ".join(container.stripped_strings)[:160]
    if re.search(r"(?:剛剛|剛才|just now)", header_text, re.IGNORECASE):
        return now_ts - 30

    m_min = re.search(r"(\d+)\s*(?:分鐘|分|mins?|m)\b", header_text, re.IGNORECASE)
    if m_min:
        return now_ts - int(m_min.group(1)) * 60

    m_hr = re.search(r"(\d+)\s*(?:小時|hr?s?|h)\b", header_text, re.IGNORECASE)
    if m_hr:
        return now_ts - int(m_hr.group(1)) * 3600

    if re.search(r"(?:昨天|yesterday)", header_text, re.IGNORECASE):
        return now_ts - 86400

    m_day = re.search(r"(\d+)\s*(?:天|日|days?|d)\b", header_text, re.IGNORECASE)
    if m_day:
        return now_ts - int(m_day.group(1)) * 86400

    return 0


LOOKASIDE_MEDIA_PREFIX = "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id="


def is_lookaside_media_url(url):
    return bool(url and "lookaside.fbsbx.com/lookaside/crawler/media" in url)


def build_lookaside_url(media_id):
    media_id = str(media_id or "").strip()
    return f"{LOOKASIDE_MEDIA_PREFIX}{media_id}" if media_id.isdigit() else ""


def extract_media_id_from_url(url):
    """Extracts a numeric Facebook photo/media ID from photo links or lookaside URLs."""
    if not url:
        return ""
    url = html.unescape(url).strip()
    for pat in [
        r"[?&]media_id=(\d+)",
        r"[?&]fbid=(\d+)",
        r"/photos/(?:[^/?]+/)*(\d+)(?:/|\?|$)",
    ]:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return ""


def is_valid_post_image(src):
    if not src:
        return False
    if is_lookaside_media_url(src):
        return bool(extract_media_id_from_url(src))
    if "scontent" not in src:
        return False
    blocked = [
        "emoji.php", "rsrc.php", "static.xx.fbcdn",
        "p36x36", "s36x36", "p40x40", "s40x40", "p50x50", "s50x50",
        "p60x60", "s60x60", "p75x75", "s75x75", "p100x100", "s100x100",
        "cp0_dst-jpg_p40x40", "cp0_dst-jpg_s40x40", "cp0_dst-jpg_p50x50"
    ]
    return not any(b in src for b in blocked)


def get_image_file_id(url):
    if is_lookaside_media_url(url):
        mid = extract_media_id_from_url(url)
        if mid:
            return f"media:{mid}"
    m = re.search(r"/(\d+(?:_\d+)+_[a-zA-Z])\.(?:jpg|jpeg|png|webp|avif)", url)
    return m.group(1) if m else url.split("?")[0]


def parse_image_dimensions(data):
    """Parses (width, height) from JPEG, PNG, WebP, or GIF binary headers."""
    if not data or len(data) < 24:
        return 0, 0

    # PNG: signature + IHDR chunk
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h

    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w = int.from_bytes(data[6:8], "little")
        h = int.from_bytes(data[8:10], "little")
        return w, h

    # WebP: VP8, VP8L, VP8X
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = int.from_bytes(data[26:28], "little") & 0x3FFF
            h = int.from_bytes(data[28:30], "little") & 0x3FFF
            return w, h
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
            return w, h

    # JPEG: scan SOF markers
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 < n:
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = int.from_bytes(data[i:i + 2], "big")
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h = int.from_bytes(data[i + 3:i + 5], "big")
                    w = int.from_bytes(data[i + 5:i + 7], "big")
                    return w, h
                break
            i += seg_len

    return 0, 0


def pick_best_img_src(img_tag):
    """Picks highest-resolution signed URL from srcset or src while keeping query signatures intact."""
    srcset = img_tag.get("srcset", "").strip()
    if srcset:
        best_url, best_w = "", -1
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            candidate = html.unescape(tokens[0]).strip()
            w = int(tokens[1][:-1]) if len(tokens) > 1 and tokens[1].endswith("w") and tokens[1][:-1].isdigit() else 0
            if is_valid_post_image(candidate) and w >= best_w:
                best_w, best_url = w, candidate
        if best_url:
            return best_url

    raw = img_tag.get("src", "") or img_tag.get("data-src", "")
    return html.unescape(raw).strip()


def fetch_og_hd_images(url):
    """Fetches official full-resolution og:image URLs (including lookaside HD media) via Facebook's crawler UA."""
    hd_urls = []
    if not url:
        return hd_urls
    try:
        r = requests.get(url, headers=CRAWLER_HEADERS, timeout=15)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            for meta in soup.find_all("meta", {"property": "og:image"}):
                content = html.unescape(meta.get("content", "")).strip()
                if is_valid_post_image(content) and content not in hd_urls:
                    hd_urls.append(content)
    except Exception:
        pass
    return hd_urls


def _extract_primary_story_nodes(data):
    """Finds primary post story objects (result.data.node_v2 / result.data.node) in Relay JSON."""
    stories = []

    def walk(obj):
        if isinstance(obj, dict):
            res = obj.get("result")
            if isinstance(res, dict):
                d = res.get("data")
                if isinstance(d, dict):
                    for key in ("node_v2", "node"):
                        node = d.get(key)
                        if isinstance(node, dict) and ("attachments" in node or "comet_sections" in node):
                            stories.append(node)
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    walk(data)
    return stories


def _extract_photos_from_story_node(story_obj):
    """Extracts ordered HD photo candidates from a single Facebook Story JSON node (excluding comments)."""
    photos = {}
    order = []

    def consider_media(m):
        if not isinstance(m, dict):
            return
        typename = m.get("__typename")
        if typename and typename not in ("Photo", "GenericAttachmentMedia"):
            return
        mid = str(m.get("id") or "").strip()
        best_uri, best_w, best_h = "", 0, 0
        for key in ("viewer_image", "full_image", "photo_image", "image", "large_share_image"):
            img = m.get(key)
            if isinstance(img, dict) and img.get("uri"):
                uri = html.unescape(img["uri"]).strip()
                if not is_valid_post_image(uri):
                    continue
                w = int(img.get("width") or 0)
                h = int(img.get("height") or 0)
                better_px = (w * h) > (best_w * best_h)
                same_px_better_fmt = (w * h == best_w * best_h) and ("dst-png" in uri and "dst-png" not in best_uri)
                if not best_uri or better_px or same_px_better_fmt:
                    best_uri, best_w, best_h = uri, w, h

        lookaside_url = build_lookaside_url(mid) if mid.isdigit() and typename in ("Photo", None) else ""
        if not lookaside_url and not best_uri:
            return

        key_id = f"media:{mid}" if mid.isdigit() else get_image_file_id(best_uri)
        if key_id not in photos:
            order.append(key_id)
            photos[key_id] = {
                "media_id": mid if mid.isdigit() else "",
                "lookaside_url": lookaside_url,
                "cdn_url": best_uri,
                "cdn_width": best_w,
                "cdn_height": best_h,
            }
        else:
            ex = photos[key_id]
            if lookaside_url and not ex["lookaside_url"]:
                ex["lookaside_url"] = lookaside_url
                ex["media_id"] = mid
            if best_uri and ((best_w * best_h) > (ex["cdn_width"] * ex["cdn_height"]) or not ex["cdn_url"]):
                ex["cdn_url"], ex["cdn_width"], ex["cdn_height"] = best_uri, best_w, best_h

    def inspect_attachment(att):
        if not isinstance(att, dict):
            return
        sources = []
        styles = att.get("styles")
        if isinstance(styles, dict) and isinstance(styles.get("attachment"), dict):
            sources.append(styles["attachment"])
        sources.append(att)

        found_sub = False
        for src in sources:
            for sub_key in ("all_subattachments", "subattachments"):
                sub = src.get(sub_key)
                if isinstance(sub, dict) and sub.get("nodes"):
                    found_sub = True
                    for n in sub["nodes"]:
                        if isinstance(n, dict) and isinstance(n.get("media"), dict):
                            consider_media(n["media"])
        if not found_sub:
            for src in sources:
                if isinstance(src.get("media"), dict):
                    consider_media(src["media"])

    candidate_stories = [story_obj]
    cs = story_obj.get("comet_sections")
    if isinstance(cs, dict):
        content = cs.get("content")
        if isinstance(content, dict) and isinstance(content.get("story"), dict):
            candidate_stories.append(content["story"])

    for st in list(candidate_stories):
        if isinstance(st.get("attached_story"), dict):
            candidate_stories.append(st["attached_story"])

    for st in candidate_stories:
        atts = st.get("attachments")
        if isinstance(atts, list):
            for att in atts:
                inspect_attachment(att)

    return [photos[k] for k in order]


def fetch_post_relay_hd_images(post_url):
    """Fetches a Facebook post permalink and extracts full-resolution photo IDs and viewer_image URLs from Relay JSON."""
    if not post_url:
        return []
    for attempt in range(2):
        try:
            r = requests.get(post_url, headers=BROWSER_NAV_HEADERS, timeout=20)
            if r.status_code != 200 or len(r.text) < 5000:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            merged = {}
            order = []
            for sc in soup.find_all("script", {"type": "application/json"}):
                raw = sc.string
                if not raw or ("node_v2" not in raw and '"attachments"' not in raw):
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                for st in _extract_primary_story_nodes(data):
                    for item in _extract_photos_from_story_node(st):
                        k = f"media:{item['media_id']}" if item["media_id"] else get_image_file_id(item["cdn_url"])
                        if k not in merged:
                            order.append(k)
                            merged[k] = item
                        else:
                            ex = merged[k]
                            if item["lookaside_url"] and not ex["lookaside_url"]:
                                ex["lookaside_url"] = item["lookaside_url"]
                                ex["media_id"] = item["media_id"]
                            if item["cdn_url"] and (
                                item["cdn_width"] * item["cdn_height"] > ex["cdn_width"] * ex["cdn_height"]
                                or not ex["cdn_url"]
                            ):
                                ex["cdn_url"] = item["cdn_url"]
                                ex["cdn_width"] = item["cdn_width"]
                                ex["cdn_height"] = item["cdn_height"]
            if order:
                return [merged[k] for k in order]
        except Exception as e:
            if attempt == 1:
                print(f"Relay HD image fetch note for {post_url}: {e}")
            time.sleep(0.6)
    return []


def make_image_candidate(url_or_dict):
    """Normalizes either a URL string or a candidate dict into a structured HD image candidate."""
    if isinstance(url_or_dict, dict):
        mid = str(url_or_dict.get("media_id") or "").strip()
        lookaside = url_or_dict.get("lookaside_url", "").strip()
        cdn = url_or_dict.get("cdn_url", "").strip()
        if not mid and lookaside:
            mid = extract_media_id_from_url(lookaside)
        if mid.isdigit() and not lookaside:
            lookaside = build_lookaside_url(mid)
        return {
            "media_id": mid if mid.isdigit() else "",
            "lookaside_url": lookaside,
            "cdn_url": cdn,
            "cdn_width": int(url_or_dict.get("cdn_width") or 0),
            "cdn_height": int(url_or_dict.get("cdn_height") or 0),
        }
    url = html.unescape(str(url_or_dict or "")).strip()
    if is_lookaside_media_url(url):
        mid = extract_media_id_from_url(url)
        return {
            "media_id": mid,
            "lookaside_url": build_lookaside_url(mid) or url,
            "cdn_url": "",
            "cdn_width": 0,
            "cdn_height": 0,
        }
    return {
        "media_id": "",
        "lookaside_url": "",
        "cdn_url": url,
        "cdn_width": 0,
        "cdn_height": 0,
    }


def extract_photo_links_from_container(container):
    photo_links = []
    for a in container.find_all("a", href=True):
        href = html.unescape(a["href"])
        if any(k in href for k in ["/photos/", "photo.php", "/photo/", "/photo?", "fbid="]):
            if "/comment" in href or "comment_id=" in href:
                continue
            full_link = f"https://www.facebook.com{href}" if href.startswith("/") else href
            if full_link not in photo_links:
                photo_links.append(full_link)
    return photo_links


def extract_hd_images_from_container(container, post_url=None):
    """Lightweight DOM extraction of photo IDs (for lookaside HD) and fallback CDN image URLs."""
    dom_cdn_map = {}
    dom_cdn_order = []

    def add_cdn(url):
        if not is_valid_post_image(url) or is_lookaside_media_url(url):
            return
        fid = get_image_file_id(url)
        if fid not in dom_cdn_map:
            dom_cdn_order.append(fid)
            dom_cdn_map[fid] = url
        elif re.search(r"[ps]\d+x\d+", dom_cdn_map[fid]) and not re.search(r"[ps]\d+x\d+", url):
            dom_cdn_map[fid] = url

    for img in container.find_all("img"):
        w, h = img.get("width"), img.get("height")
        if (w and str(w).isdigit() and int(w) < 100) or (h and str(h).isdigit() and int(h) < 100):
            continue
        add_cdn(pick_best_img_src(img))

    for el in container.find_all(style=True):
        m = re.search(r'url\("?(https://[^"\']+scontent[^"\')]+)"?\)', el["style"])
        if m:
            add_cdn(html.unescape(m.group(1)).strip())

    dom_cdn_urls = [dom_cdn_map[fid] for fid in dom_cdn_order]
    photo_links = extract_photo_links_from_container(container)

    dom_media_ids = []
    for link in photo_links:
        mid = extract_media_id_from_url(link)
        if mid and mid not in dom_media_ids:
            dom_media_ids.append(mid)

    if post_url:
        post_mid = extract_media_id_from_url(post_url)
        if post_mid and post_mid not in dom_media_ids:
            dom_media_ids.append(post_mid)

    if dom_media_ids:
        candidates = []
        for idx, mid in enumerate(dom_media_ids):
            fallback_cdn = dom_cdn_urls[idx] if idx < len(dom_cdn_urls) else ""
            candidates.append({
                "media_id": mid,
                "lookaside_url": build_lookaside_url(mid),
                "cdn_url": fallback_cdn,
                "cdn_width": 0,
                "cdn_height": 0,
            })
        return candidates

    return [make_image_candidate(u) for u in dom_cdn_urls]


def resolve_post_hd_images(post):
    """Upgrades a post's images to the highest resolution available from Facebook (Relay JSON + lookaside + og:image)."""
    if post.get("video_url"):
        return []

    existing = [make_image_candidate(img) for img in post.get("images", [])]
    dom_fallbacks = [c["cdn_url"] for c in existing if c.get("cdn_url")]
    dom_media_ids = [c["media_id"] for c in existing if c.get("media_id")]
    photo_links = list(post.get("photo_links") or [])
    post_url = post.get("url") or ""

    # 1. Fetch full Relay JSON from the post permalink (gets all photo IDs + viewer_image URLs up to 2048px)
    relay_candidates = fetch_post_relay_hd_images(post_url)
    if relay_candidates:
        seen_mids = {c["media_id"] for c in relay_candidates if c.get("media_id")}
        for mid in dom_media_ids:
            if mid not in seen_mids:
                seen_mids.add(mid)
                relay_candidates.append(make_image_candidate({"media_id": mid}))
        # Attach DOM fallbacks to any candidate missing cdn_url
        if len(relay_candidates) == len(dom_fallbacks):
            for c, fb in zip(relay_candidates, dom_fallbacks):
                if not c.get("cdn_url"):
                    c["cdn_url"] = fb
        return relay_candidates

    # 2. Fall back to DOM-extracted media IDs + photo link og:image lookups
    by_mid = {}
    ordered_mids = []

    for c in existing:
        if c.get("media_id") and c["media_id"] not in by_mid:
            ordered_mids.append(c["media_id"])
            by_mid[c["media_id"]] = c

    for link in photo_links[:10]:
        mid = extract_media_id_from_url(link)
        if mid:
            if mid not in by_mid:
                ordered_mids.append(mid)
                by_mid[mid] = make_image_candidate({"media_id": mid})
            continue
        for og_img in fetch_og_hd_images(link):
            og_cand = make_image_candidate(og_img)
            og_mid = og_cand.get("media_id")
            if og_mid and og_mid not in by_mid:
                ordered_mids.append(og_mid)
                by_mid[og_mid] = og_cand

    if ordered_mids:
        resolved = [by_mid[mid] for mid in ordered_mids]
        if len(resolved) == len(dom_fallbacks):
            for c, fb in zip(resolved, dom_fallbacks):
                if not c.get("cdn_url"):
                    c["cdn_url"] = fb
        return resolved

    # 3. Single-image / no-photo-link fallback: fetch post_url og:image (often returns full-res lookaside URL)
    if post_url and len(dom_fallbacks) <= 1:
        og_imgs = fetch_og_hd_images(post_url)
        if og_imgs:
            resolved = []
            for idx, og_img in enumerate(og_imgs):
                cand = make_image_candidate(og_img)
                if idx == 0 and dom_fallbacks and not cand.get("cdn_url"):
                    cand["cdn_url"] = dom_fallbacks[0]
                resolved.append(cand)
            return resolved

    # 4. Last resort: return whatever DOM candidates we already have
    return existing


def prepare_dom_for_1to1_text(soup_element):
    for hide_el in soup_element.find_all(class_="text_exposed_hide"):
        hide_el.decompose()
    for show_el in soup_element.find_all(class_="text_exposed_show"):
        show_el.unwrap()
    for el in soup_element.find_all(["a", "div", "span"]):
        if el.attrs and (el.get("role") == "button" or el.name == "a"):
            if el.get_text(strip=True).lower() in ["查看更多", "see more", "顯示更多", "更多", "... 更多", "…更多"]:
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
        if "l.facebook.com/l.php?u=" in href:
            parsed = parse_qs(urlparse(href).query)
            if "u" in parsed:
                a.string = unquote(parsed["u"][0])

    for br in soup_element.find_all("br"):
        br.replace_with(NavigableString("\n"))
    for p_tag in soup_element.find_all("p"):
        p_tag.append(NavigableString("\n\n"))


def clean_extracted_lines(lines):
    cleaned = []
    for line in lines:
        line = re.sub(
            r"\s*(?:\.{2,}|…+)?\s*(?:See less|顯示較少|See more|查看更多|顯示更多)\d*\s*$",
            "", line, flags=re.IGNORECASE
        ).rstrip()
        line = re.sub(r"^燕雲十六聲\s*\d+\s*(?:小時|分鐘|天|週|小時前|分鐘前|天前)前?\s*", "", line).strip()
        stripped = line.strip()

        if stripped and is_login_wall_text(stripped):
            continue
        if stripped.lower() in UI_STOP_PHRASES:
            break
        if any(err in stripped for err in [
            "很抱歉，播放此影片時發生問題", "Trouble playing this video",
            "所有心情：", "在 Facebook 上查看貼文"
        ]):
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
        or soup.find("div", class_=re.compile(r"\buserContent\b"))
        or soup.find("div", class_="_5pbx")
    )
    if not msg_container:
        return ""

    container_copy = BeautifulSoup(str(msg_container), "html.parser")
    prepare_dom_for_1to1_text(container_copy)

    paragraphs = []
    leaf_divs = [d for d in container_copy.find_all("div", {"dir": "auto"}) if not d.find("div", {"dir": "auto"})]

    if leaf_divs:
        for idx, div in enumerate(leaf_divs):
            block_text = "".join(div.strings).strip()
            if not block_text:
                continue
            prev_sib = div.find_previous_sibling()
            has_spacer = (
                (prev_sib and prev_sib.name == "div" and not prev_sib.get_text(strip=True))
                or (idx > 0 and div.parent != leaf_divs[idx - 1].parent)
            )
            if has_spacer and paragraphs:
                paragraphs.append("")
            paragraphs.append(block_text)
    else:
        raw_text = "".join(container_copy.strings)
        paragraphs = [line.strip() for line in raw_text.splitlines()]

    text = clean_extracted_lines(paragraphs)
    return "" if is_login_wall_text(text) else text


def build_post_obj(post_url, caption, image_urls, video_url=None, timestamp=0, photo_links=None):
    norm_t = clean_alphanumeric(caption)
    post_id = normalize_fb_url(video_url or post_url)
    text_hash = compute_text_hash(caption)
    if not post_id:
        post_id = text_hash or hashlib.sha256(str(time.time()).encode("utf-8")).hexdigest()[:16]
    return {
        "id": post_id,
        "text_hash": text_hash,
        "norm_text": norm_t[:60],
        "url": post_url,
        "text": caption,
        "images": image_urls,
        "photo_links": photo_links or [],
        "video_url": video_url,
        "timestamp": timestamp
    }


def is_card_pinned(card):
    top_text = card.get_text(" ", strip=True)[:100]
    if any(pin in top_text for pin in ["Pinned Post", "Pinned post", "置頂貼文", "已置頂"]):
        return True
    for el in card.find_all(attrs={"aria-label": True}):
        if any(pin in el["aria-label"] for pin in ["Pinned", "置頂"]):
            return True
    return False


def scrape_via_embed_plugin(context, target_url):
    if not target_url:
        return None
    clean_url = target_url.split("?")[0].strip() if "story_fbid=" not in target_url else target_url.strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    p = context.new_page()
    try:
        p.goto(embed_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2.0)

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
            except Exception:
                pass

        if caption or image_urls or video_url:
            return build_post_obj(clean_url, caption, image_urls, video_url, ts, photo_links)
    except Exception as e:
        print(f"Embed plugin note: {e}")
    finally:
        p.close()
    return None


def scrape_page_timeline_plugin(context, canonical_page_url, now_ts):
    plugin_url = (
        f"https://www.facebook.com/plugins/page.php?"
        f"href={quote(canonical_page_url, safe='')}&tabs=timeline&width=500&height=1500&small_header=true&adapt_container_width=true"
    )
    print(f"Loading Page Timeline Plugin for: {canonical_page_url}")
    p = context.new_page()
    posts = []

    try:
        p.goto(plugin_url, wait_until="domcontentloaded", timeout=35000)
        time.sleep(3.0)

        for _ in range(3):
            p.evaluate("""() => {
                for (const el of document.querySelectorAll('div.uiScrollableAreaWrap, div._2p3a, body')) {
                    el.scrollTop += 1200;
                }
                window.scrollBy(0, 1200);
            }""")
            time.sleep(1.2)

        soup = BeautifulSoup(p.content(), "html.parser")
        post_cards = soup.find_all("div", class_=re.compile(r"\buserContentWrapper\b|\b_1dwg\b"))
        print(f"Page Timeline Plugin returned {len(post_cards)} post card(s).")

        for card in post_cards:
            if is_card_pinned(card):
                continue

            ts = extract_post_timestamp(card, now_ts)
            post_url = None
            time_link = card.find("a", class_="_5pcq", href=True)
            if time_link:
                href = html.unescape(time_link["href"])
                post_url = f"https://www.facebook.com{href}" if href.startswith("/") else href
            else:
                for a in card.find_all("a", href=True):
                    href = html.unescape(a["href"])
                    if any(k in href for k in ["/posts/", "/videos/", "/reel/", "story_fbid="]):
                        post_url = f"https://www.facebook.com{href}" if href.startswith("/") else href
                        break

            if post_url and "story_fbid=" not in post_url:
                post_url = post_url.split("?")[0]

            is_video = bool(
                (post_url and ("/videos/" in post_url or "/reel/" in post_url))
                or card.find("video")
                or card.find("a", href=re.compile(r"/videos/|/reel/"))
            )
            video_url = post_url if is_video else None
            if is_video:
                for a in card.find_all("a", href=True):
                    if "/videos/" in a["href"] or "/reel/" in a["href"]:
                        vh = html.unescape(a["href"]).split("?")[0]
                        video_url = f"https://www.facebook.com{vh}" if vh.startswith("/") else vh
                        break

            photo_links = [] if is_video else extract_photo_links_from_container(card)
            image_urls = [] if is_video else extract_hd_images_from_container(card, post_url)
            caption = extract_1to1_caption(card)
            if not caption and not image_urls and not video_url:
                continue

            post_obj = build_post_obj(post_url or canonical_page_url, caption, image_urls, video_url, ts, photo_links)
            if not any(is_same_post(post_obj, ex) for ex in posts):
                posts.append(post_obj)
                if len(posts) >= MAX_POSTS_TO_CHECK:
                    break
    except Exception as e:
        print(f"Page Timeline Plugin note: {e}")
    finally:
        p.close()

    return posts


def scrape_direct_page_feed(context, canonical_page_url, now_ts):
    print(f"Scraping public page feed: {canonical_page_url}")
    p = context.new_page()
    collected = []

    try:
        p.goto(canonical_page_url, wait_until="domcontentloaded", timeout=40000)
        time.sleep(3.5)

        for _ in range(3):
            p.evaluate("""() => {
                for (const btn of document.querySelectorAll('[aria-label="Close"], [aria-label="關閉"]')) {
                    btn.click();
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
                window.scrollBy(0, 1100);
            }""")
            time.sleep(1.5)

        soup = BeautifulSoup(p.content(), "html.parser")
        articles = soup.find_all("div", {"role": "article"})
        print(f"Direct page DOM found {len(articles)} article element(s).")

        for art in articles:
            if is_card_pinned(art):
                continue

            ts = extract_post_timestamp(art, now_ts)
            post_url = None
            for a in art.find_all("a", href=True):
                href = html.unescape(a["href"])
                if any(k in href for k in ["/posts/pfbid", "/posts/", "/videos/", "/reel/", "story_fbid="]):
                    if "/comment" in href or "comment_id=" in href:
                        continue
                    post_url = f"https://www.facebook.com{href}" if href.startswith("/") else href
                    if "story_fbid=" not in post_url:
                        post_url = post_url.split("?")[0]
                    break

            caption = extract_1to1_caption(art)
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
                if len(collected) >= MAX_POSTS_TO_CHECK:
                    break
    except Exception as e:
        print(f"Direct page scrape note: {e}")
    finally:
        p.close()

    return collected


def scrape_recent_fb_posts(page_url):
    now_ts = int(time.time())
    canonical_url = resolve_canonical_page_url(page_url)
    print(f"Resolved canonical Facebook Page URL: {canonical_url}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )

        plugin_posts = scrape_page_timeline_plugin(context, canonical_url, now_ts)
        direct_posts = scrape_direct_page_feed(context, canonical_url, now_ts)

        combined = list(plugin_posts)
        for dp in direct_posts:
            if not any(is_same_post(dp, existing) for existing in combined):
                combined.append(dp)
            else:
                for existing in combined:
                    if is_same_post(dp, existing):
                        if not existing.get("timestamp") and dp.get("timestamp"):
                            existing["timestamp"] = dp["timestamp"]
                        if len(dp.get("images", [])) > len(existing.get("images", [])):
                            existing["images"] = dp["images"]
                        for pl in dp.get("photo_links", []):
                            if pl not in existing.setdefault("photo_links", []):
                                existing["photo_links"].append(pl)

        for post in combined:
            if post.get("url") and (not post.get("timestamp") or (not post.get("images") and not post.get("video_url"))):
                enriched = scrape_via_embed_plugin(context, post["url"])
                if enriched:
                    if not post.get("timestamp") and enriched.get("timestamp"):
                        post["timestamp"] = enriched["timestamp"]
                    if len(enriched.get("text", "")) > len(post.get("text", "")):
                        post["text"] = enriched["text"]
                        post["text_hash"] = enriched["text_hash"] or post["text_hash"]
                    if len(enriched.get("images", [])) > len(post.get("images", [])):
                        post["images"] = enriched["images"]
                    for pl in enriched.get("photo_links", []):
                        if pl not in post.setdefault("photo_links", []):
                            post["photo_links"].append(pl)
                    if enriched.get("video_url") and not post.get("video_url"):
                        post["video_url"] = enriched["video_url"]

        browser.close()

    return combined, now_ts


def post_to_discord_with_retry(url, json_payload=None, files_payload=None, timeout=30):
    for attempt in range(4):
        if files_payload is not None:
            for _, file_tuple in files_payload.items():
                file_tuple[1].seek(0)
            r = requests.post(url, files=files_payload, timeout=timeout)
        else:
            r = requests.post(url, json=json_payload, timeout=timeout)

        if r.status_code == 429:
            retry_after = float(r.json().get("retry_after", 2.5)) + 0.5
            time.sleep(retry_after)
            continue

        if r.status_code >= 500 and attempt < 3:
            time.sleep(1.5 * (attempt + 1))
            continue

        r.raise_for_status()
        return r
    raise RuntimeError("Failed to send message to Discord after multiple retries.")


def fetch_image_bytes(url, timeout=25):
    """Downloads an image URL with the appropriate headers, retries, and strict image/* verification."""
    if not url:
        return None
    headers = CRAWLER_HEADERS if is_lookaside_media_url(url) else BROWSER_HEADERS
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=timeout)
            if r.status_code == 200:
                ct = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ct.startswith("image/") and len(r.content) > 5000:
                    w, h = parse_image_dimensions(r.content)
                    return r.content, ct, w, h
                return None
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(0.8 * (attempt + 1))
                continue
            return None
        except requests.RequestException:
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
                continue
            return None
    return None


def download_best_hd_image(candidate):
    """Downloads the highest-resolution version available for a candidate (comparing lookaside vs CDN when needed)."""
    cand = make_image_candidate(candidate)
    lookaside_url = cand.get("lookaside_url", "")
    cdn_url = cand.get("cdn_url", "")
    cdn_expected_px = cand.get("cdn_width", 0) * cand.get("cdn_height", 0)

    best = None  # tuple: (bytes, content_type, w, h, source_label)

    if lookaside_url:
        res = fetch_image_bytes(lookaside_url)
        if res:
            best = (*res, "lookaside")

    # Also check CDN URL if lookaside failed, or if CDN might be higher resolution or lossless PNG
    need_cdn = bool(cdn_url) and (
        best is None
        or best[2] * best[3] == 0
        or cdn_expected_px > best[2] * best[3]
        or ("dst-png" in cdn_url and "png" not in best[1])
    )
    if need_cdn:
        cdn_res = fetch_image_bytes(cdn_url)
        if cdn_res:
            cdn_item = (*cdn_res, "cdn")
            if best is None:
                best = cdn_item
            else:
                best_px = best[2] * best[3]
                cdn_px = cdn_item[2] * cdn_item[3]
                if cdn_px > best_px:
                    best = cdn_item
                elif cdn_px == best_px:
                    best_is_png = "png" in best[1]
                    cdn_is_png = "png" in cdn_item[1]
                    if (cdn_is_png and not best_is_png) or (cdn_is_png == best_is_png and len(cdn_item[0]) > len(best[0])):
                        best = cdn_item

    return best


def split_text_safely(text, max_len=1900):
    if len(text) <= max_len:
        return [text]
    chunks, current, current_len = [], [], 0
    for line in text.splitlines():
        if len(line) > max_len:
            if current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i:i + max_len])
        elif current_len + len(line) + 1 > max_len:
            chunks.append("\n".join(current))
            current, current_len = [line], len(line)
        else:
            current.append(line)
            current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def send_to_discord(post, is_first=True):
    if not is_first:
        post_to_discord_with_retry(TARGET_WEBHOOK, json_payload={"content": "---", "flags": 4}, timeout=15)
        time.sleep(0.5)

    lines = []
    if post["text"] and not is_login_wall_text(post["text"]):
        lines.append(post["text"])

    if post["video_url"]:
        lines.append(f"🎥 **Watch Video:** <{post['video_url']}>")
    elif post["url"]:
        lines.append(f"🔗 **Post Link:** <{post['url']}>")

    full_text = "\n\n".join(lines).strip()
    if full_text:
        for chunk in split_text_safely(full_text, max_len=1900):
            post_to_discord_with_retry(TARGET_WEBHOOK, json_payload={"content": chunk, "flags": 4}, timeout=20)
            time.sleep(0.5)
        print(f"Sent text message for post {post['id']} to Discord.")

    if post.get("video_url"):
        return

    images = resolve_post_hd_images(post)
    if not images:
        return

    downloaded_files = []
    for idx, img_candidate in enumerate(images):
        try:
            result = download_best_hd_image(img_candidate)
            if result:
                raw_bytes, content_type, w, h, source = result
                ext = "png" if "png" in content_type else ("webp" if "webp" in content_type else "jpg")
                dims = f"{w}x{h}" if (w and h) else "unknown"
                downloaded_files.append((f"image_{idx + 1}.{ext}", raw_bytes, content_type))
                print(f"  Downloaded HD image #{idx + 1}: {dims} {ext.upper()} ({len(raw_bytes) // 1024} KB) [{source}]")
            else:
                print(f"  Skipped image #{idx + 1}: could not fetch valid image")
        except Exception as e:
            print(f"Warning: Failed to download image #{idx + 1}: {e}")

    if not downloaded_files:
        return

    # Keep each Discord webhook upload batch safely under the 10 MB standard attachment limit
    MAX_BATCH_BYTES = 8 * 1024 * 1024
    batches, current_batch, current_bytes = [], [], 0

    for item in downloaded_files:
        item_size = len(item[1])
        if current_batch and (len(current_batch) >= 10 or current_bytes + item_size > MAX_BATCH_BYTES):
            batches.append(current_batch)
            current_batch, current_bytes = [item], item_size
        else:
            current_batch.append(item)
            current_bytes += item_size
    if current_batch:
        batches.append(current_batch)

    for batch in batches:
        files_payload = {
            f"file{i}": (filename, io.BytesIO(raw_bytes), mime)
            for i, (filename, raw_bytes, mime) in enumerate(batch)
        }
        post_to_discord_with_retry(TARGET_WEBHOOK, files_payload=files_payload, timeout=60)
        print(f"Uploaded {len(batch)} HD image(s) in a single Discord message.")
        time.sleep(0.8)


if __name__ == "__main__":
    seen_ids = load_state()
    seen_set = set(seen_ids)

    posts, now_ts = scrape_recent_fb_posts(FB_PAGE_URL)
    cutoff_ts = now_ts - LOOKBACK_SECONDS
    print(f"Collected {len(posts)} post(s). Filtering for unseen posts within the last {LOOKBACK_HOURS} hours...")

    posts_to_send = []
    for idx, p in enumerate(posts):
        if is_seen_post(p, seen_set):
            continue
        ts = p.get("timestamp", 0)
        if ts >= cutoff_ts:
            posts_to_send.append(p)
        elif ts == 0 and idx == 0 and seen_set and any(is_seen_post(later, seen_set) for later in posts[1:4]):
            posts_to_send.append(p)

    posts_to_send.reverse()
    if any(p.get("timestamp") for p in posts_to_send):
        posts_to_send.sort(key=lambda x: x.get("timestamp") or now_ts)

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} new post(s) from the last {LOOKBACK_HOURS} hours to Discord...")
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            seen_ids.extend([p["id"], p["text_hash"]])
            time.sleep(1.5)
        save_state(seen_ids)
    else:
        print(f"No new unseen posts within the last {LOOKBACK_HOURS} hours.")
