"""Always-HD Facebook image extraction, resolution verification, and downloading."""

import html
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import requests
from bs4 import BeautifulSoup

from .config import BROWSER_HEADERS, BROWSER_NAV_HEADERS, CRAWLER_HEADERS

log = logging.getLogger("fb_feed.media")

LOOKASIDE_MEDIA_PREFIX = "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id="

_HTTP_SESSION: Optional[requests.Session] = None


def _get_session() -> requests.Session:
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        _HTTP_SESSION = requests.Session()
    return _HTTP_SESSION


def is_lookaside_media_url(url: str) -> bool:
    return bool(url and "lookaside.fbsbx.com/lookaside/crawler/media" in url)


def build_lookaside_url(media_id: Any) -> str:
    media_id_str = str(media_id or "").strip()
    return f"{LOOKASIDE_MEDIA_PREFIX}{media_id_str}" if media_id_str.isdigit() else ""


def extract_media_id_from_url(url: str) -> str:
    """Extracts a numeric Facebook photo/media ID from photo links or lookaside URLs."""
    if not url:
        return ""
    url = html.unescape(url).strip()
    for pat in (
        r"[?&]media_id=(\d+)",
        r"[?&]fbid=(\d+)",
        r"/photos/(?:[^/?]+/)*(\d+)(?:/|\?|$)",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return ""


def is_valid_post_image(src: str) -> bool:
    if not src:
        return False
    if is_lookaside_media_url(src):
        return bool(extract_media_id_from_url(src))
    if "scontent" not in src:
        return False
    blocked = (
        "emoji.php", "rsrc.php", "static.xx.fbcdn",
        "p36x36", "s36x36", "p40x40", "s40x40", "p50x50", "s50x50",
        "p60x60", "s60x60", "p75x75", "s75x75", "p100x100", "s100x100",
        "cp0_dst-jpg_p40x40", "cp0_dst-jpg_s40x40", "cp0_dst-jpg_p50x50",
    )
    return not any(b in src for b in blocked)


def get_image_file_id(url: str) -> str:
    if is_lookaside_media_url(url):
        mid = extract_media_id_from_url(url)
        if mid:
            return f"media:{mid}"
    m = re.search(r"/(\d+(?:_\d+)+_[a-zA-Z])\.(?:jpg|jpeg|png|webp|avif)", url)
    return m.group(1) if m else url.split("?")[0]


def parse_image_dimensions(data: bytes) -> Tuple[int, int]:
    """Parses (width, height) from JPEG, PNG, WebP, or GIF binary headers."""
    if not data or len(data) < 24:
        return 0, 0

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")

    if data[:6] in (b"GIF87a", b"GIF89a"):
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")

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
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1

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


def pick_best_img_src(img_tag: Any) -> str:
    """Picks highest-resolution signed URL from srcset or src while keeping query signatures intact."""
    srcset = (img_tag.get("srcset") or "").strip()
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


def fetch_og_hd_images(url: str) -> List[str]:
    """Fetches official full-resolution og:image URLs (including lookaside HD media) via Facebook's crawler UA."""
    hd_urls: List[str] = []
    if not url:
        return hd_urls
    try:
        r = _get_session().get(url, headers=CRAWLER_HEADERS, timeout=15)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            for meta in soup.find_all("meta", {"property": "og:image"}):
                content = html.unescape(meta.get("content", "")).strip()
                if is_valid_post_image(content) and content not in hd_urls:
                    hd_urls.append(content)
    except Exception as e:
        log.debug("og:image fetch failed for %s: %s", url, e)
    return hd_urls


def extract_primary_story_nodes(data: Any) -> List[Dict[str, Any]]:
    """Finds primary post story objects (result.data.node_v2 / result.data.node) in Relay JSON."""
    stories: List[Dict[str, Any]] = []

    def walk(obj: Any) -> None:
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


def extract_photos_from_story_node(story_obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extracts ordered HD photo candidates from a single Facebook Story JSON node (excluding comments)."""
    photos: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    def consider_media(m: Any) -> None:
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

    def inspect_attachment(att: Any) -> None:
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


def fetch_post_relay_hd_images(post_url: str) -> List[Dict[str, Any]]:
    """Fetches a Facebook post permalink and extracts full-resolution photo IDs and viewer_image URLs from Relay JSON."""
    if not post_url:
        return []
    session = _get_session()
    for attempt in range(2):
        try:
            r = session.get(post_url, headers=BROWSER_NAV_HEADERS, timeout=20)
            if r.status_code != 200 or len(r.text) < 5000:
                log.debug("Permalink Relay fetch status=%s len=%s for %s", r.status_code, len(r.text), post_url)
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            merged: Dict[str, Dict[str, Any]] = {}
            order: List[str] = []
            for sc in soup.find_all("script", {"type": "application/json"}):
                raw = sc.string
                if not raw or ("node_v2" not in raw and '"attachments"' not in raw):
                    continue
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                for st in extract_primary_story_nodes(data):
                    for item in extract_photos_from_story_node(st):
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
                log.warning("Relay HD image fetch failed for %s: %s", post_url, e)
            time.sleep(0.6)
    return []


def make_image_candidate(url_or_dict: Any) -> Dict[str, Any]:
    """Normalizes either a URL string or a candidate dict into a structured HD image candidate."""
    if isinstance(url_or_dict, dict):
        mid = str(url_or_dict.get("media_id") or "").strip()
        lookaside = str(url_or_dict.get("lookaside_url") or "").strip()
        cdn = str(url_or_dict.get("cdn_url") or "").strip()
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


def extract_photo_links_from_container(container: Any) -> List[str]:
    photo_links: List[str] = []
    for a in container.find_all("a", href=True):
        href = html.unescape(a["href"])
        if any(k in href for k in ("/photos/", "photo.php", "/photo/", "/photo?", "fbid=")):
            if "/comment" in href or "comment_id=" in href:
                continue
            full_link = f"https://www.facebook.com{href}" if href.startswith("/") else href
            if full_link not in photo_links:
                photo_links.append(full_link)
    return photo_links


def extract_hd_images_from_container(container: Any, post_url: Optional[str] = None) -> List[Dict[str, Any]]:
    """Lightweight DOM extraction of photo IDs (for lookaside HD) and fallback CDN image URLs."""
    dom_cdn_map: Dict[str, str] = {}
    dom_cdn_order: List[str] = []

    def add_cdn(url: str) -> None:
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

    dom_media_ids: List[str] = []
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


def resolve_post_hd_images(post: Dict[str, Any]) -> List[Dict[str, Any]]:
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
        if len(relay_candidates) == len(dom_fallbacks):
            for c, fb in zip(relay_candidates, dom_fallbacks):
                if not c.get("cdn_url"):
                    c["cdn_url"] = fb
        return relay_candidates

    # 2. Fall back to DOM-extracted media IDs + photo link og:image lookups
    by_mid: Dict[str, Dict[str, Any]] = {}
    ordered_mids: List[str] = []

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

    # 3. Single-image / no-photo-link fallback: fetch post_url og:image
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

    # 4. Last resort: return existing DOM candidates
    return existing


def fetch_image_bytes(url: str, timeout: int = 25) -> Optional[Tuple[bytes, str, int, int]]:
    """Downloads an image URL with appropriate headers, retries, and strict image/* verification."""
    if not url:
        return None
    headers = CRAWLER_HEADERS if is_lookaside_media_url(url) else BROWSER_HEADERS
    session = _get_session()
    for attempt in range(3):
        try:
            r = session.get(url, headers=headers, timeout=timeout)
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
        except requests.RequestException as e:
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
                continue
            log.debug("Image download error for %s: %s", url[:80], e)
            return None
    return None


def download_best_hd_image(candidate: Any) -> Optional[Tuple[bytes, str, int, int, str]]:
    """Downloads the highest-resolution version available for a candidate (comparing lookaside vs CDN when needed)."""
    cand = make_image_candidate(candidate)
    lookaside_url = cand.get("lookaside_url", "")
    cdn_url = cand.get("cdn_url", "")
    cdn_expected_px = cand.get("cdn_width", 0) * cand.get("cdn_height", 0)

    best: Optional[Tuple[bytes, str, int, int, str]] = None

    if lookaside_url:
        res = fetch_image_bytes(lookaside_url)
        if res:
            best = (*res, "lookaside")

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
                    if (cdn_is_png and not best_is_png) or (
                        cdn_is_png == best_is_png and len(cdn_item[0]) > len(best[0])
                    ):
                        best = cdn_item

    return best
