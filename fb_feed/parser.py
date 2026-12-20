"""Facebook DOM and Relay JSON post parsing helpers."""

import hashlib
import html
import json
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse
from bs4 import BeautifulSoup, NavigableString

from .config import LOGIN_WALL_SIGNATURES, TRANSIENT_ERROR_SIGNATURES, UI_STOP_PHRASES
from .media import extract_photos_from_story_node
from .state import clean_alphanumeric, compute_text_hash, is_same_post, normalize_fb_url


def is_login_wall_text(text: str) -> bool:
    if not text:
        return True
    low = text.lower().strip()
    return low == "facebook" or low.startswith("facebook\n") or any(sig in low for sig in LOGIN_WALL_SIGNATURES)


def is_transient_error_text(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(sig in low for sig in TRANSIENT_ERROR_SIGNATURES)


def is_nested_comment_article(article_tag: Any) -> bool:
    """Returns True when a div[role=article] is a comment nested inside a parent post article."""
    if article_tag is None:
        return False
    return article_tag.find_parent("div", {"role": "article"}) is not None


def is_card_pinned(card: Any) -> bool:
    top_text = card.get_text(" ", strip=True)[:100]
    if any(pin in top_text for pin in ("Pinned Post", "Pinned post", "置頂貼文", "已置頂")):
        return True
    for el in card.find_all(attrs={"aria-label": True}):
        if any(pin in el["aria-label"] for pin in ("Pinned", "置頂")):
            return True
    return False


def extract_post_timestamp(container: Any, now_ts: Optional[int] = None) -> int:
    """Extracts Unix epoch timestamp (seconds) from data-utime, JSON creation_time, or relative time text."""
    now_ts = now_ts or int(time.time())

    abbr = container.find("abbr", attrs={"data-utime": True})
    if abbr and str(abbr["data-utime"]).isdigit():
        return int(abbr["data-utime"])

    raw_html = str(container)
    m_json = re.search(r'"(?:creation_time|publish_time)"\s*:\s*(\d{10})', raw_html)
    if m_json:
        return int(m_json.group(1))

    header_text = " ".join(container.stripped_strings)[:200]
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


def prepare_dom_for_1to1_text(soup_element: Any) -> None:
    for hide_el in soup_element.find_all(class_="text_exposed_hide"):
        hide_el.decompose()
    for show_el in soup_element.find_all(class_="text_exposed_show"):
        show_el.unwrap()
    for el in soup_element.find_all(["a", "div", "span"]):
        if el.attrs and (el.get("role") == "button" or el.name == "a"):
            if el.get_text(strip=True).lower() in ("查看更多", "see more", "顯示更多", "更多", "... 更多", "…更多"):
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


def clean_extracted_lines(lines: List[str], page_name: str = "") -> str:
    cleaned = []
    escaped_page = re.escape(page_name.strip()) if page_name and page_name.strip() else ""
    for line in lines:
        line = re.sub(
            r"\s*(?:\.{2,}|…+)?\s*(?:See less|顯示較少|See more|查看更多|顯示更多)\d*\s*$",
            "",
            line,
            flags=re.IGNORECASE,
        ).rstrip()
        if escaped_page:
            line = re.sub(
                rf"^{escaped_page}\s*\d+\s*(?:小時|分鐘|天|週|小時前|分鐘前|天前|hrs?|mins?|days?|h|m|d)前?\s*",
                "",
                line,
                flags=re.IGNORECASE,
            ).strip()
        line = re.sub(r"^燕雲十六聲\s*\d+\s*(?:小時|分鐘|天|週|小時前|分鐘前|天前)前?\s*", "", line).strip()
        stripped = line.strip()

        if stripped and is_login_wall_text(stripped):
            continue
        if stripped.lower() in UI_STOP_PHRASES:
            break
        if any(err in stripped for err in (
            "很抱歉，播放此影片時發生問題",
            "Trouble playing this video",
            "所有心情：",
            "在 Facebook 上查看貼文",
        )):
            break
        if re.fullmatch(r"\d+(\.\d+)?[KMW萬]?", stripped):
            continue
        cleaned.append(stripped)

    result = "\n".join(cleaned).strip()
    return re.sub(r"\n{3,}", "\n\n", result)


def extract_1to1_caption(soup: Any, page_name: str = "") -> str:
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

    paragraphs: List[str] = []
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

    text = clean_extracted_lines(paragraphs, page_name=page_name)
    return "" if is_login_wall_text(text) else text


def build_post_obj(
    post_url: str,
    caption: str,
    image_urls: List[Any],
    video_url: Optional[str] = None,
    timestamp: int = 0,
    photo_links: Optional[List[str]] = None,
) -> Dict[str, Any]:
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
        "timestamp": timestamp,
    }


def _extract_story_message_text(story: Dict[str, Any]) -> str:
    candidates = [story]
    cs = story.get("comet_sections")
    if isinstance(cs, dict):
        content = cs.get("content")
        if isinstance(content, dict) and isinstance(content.get("story"), dict):
            candidates.append(content["story"])
            inner_cs = content["story"].get("comet_sections")
            if isinstance(inner_cs, dict):
                msg_sec = inner_cs.get("message") or inner_cs.get("message_container")
                if isinstance(msg_sec, dict) and isinstance(msg_sec.get("story"), dict):
                    candidates.append(msg_sec["story"])

    for st in candidates:
        msg = st.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("text"), str) and msg["text"].strip():
            return msg["text"].strip()
    return ""


def _extract_story_timestamp(story: Dict[str, Any]) -> int:
    for key in ("creation_time", "publish_time"):
        val = story.get(key)
        if isinstance(val, int) and val > 1_000_000_000:
            return val
    cs = story.get("comet_sections")
    if isinstance(cs, dict):
        ctx = cs.get("context_layout")
        if isinstance(ctx, dict):
            st = ctx.get("story")
            if isinstance(st, dict):
                st_cs = st.get("comet_sections")
                if isinstance(st_cs, dict):
                    for m in st_cs.get("metadata") or []:
                        if isinstance(m, dict):
                            ms = m.get("story")
                            if isinstance(ms, dict) and isinstance(ms.get("creation_time"), int):
                                return ms["creation_time"]
    return 0


def _extract_story_url(story: Dict[str, Any]) -> str:
    for key in ("wwwURL", "permalink_url", "url"):
        val = story.get(key)
        if isinstance(val, str) and any(k in val for k in ("/posts/", "/videos/", "/reel/", "story_fbid=")):
            return val.split("?")[0] if "story_fbid=" not in val else val
    cs = story.get("comet_sections")
    if isinstance(cs, dict):
        content = cs.get("content")
        if isinstance(content, dict) and isinstance(content.get("story"), dict):
            nested = content["story"].get("wwwURL") or content["story"].get("url")
            if isinstance(nested, str) and any(k in nested for k in ("/posts/", "/videos/", "/reel/", "story_fbid=")):
                return nested.split("?")[0] if "story_fbid=" not in nested else nested
    return ""


def _is_story_video(story: Dict[str, Any], post_url: str) -> Optional[str]:
    if post_url and ("/videos/" in post_url or "/reel/" in post_url):
        return post_url
    for att in story.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        styles = att.get("styles") or {}
        inner = styles.get("attachment") if isinstance(styles, dict) else None
        for src in (inner, att):
            if not isinstance(src, dict):
                continue
            media = src.get("media")
            if isinstance(media, dict) and media.get("__typename") in ("Video", "ShortFormVideo"):
                v_url = media.get("permalink_url") or media.get("url") or post_url
                if isinstance(v_url, str) and v_url:
                    return v_url.split("?")[0] if "story_fbid=" not in v_url else v_url
                return post_url or "video"
    return None


def extract_posts_from_relay_json_strings(
    json_blobs: List[str],
    canonical_page_url: str,
    max_posts: int = 10,
) -> List[Dict[str, Any]]:
    """Extracts structured Facebook posts from Relay <script> or GraphQL JSON payloads."""
    posts: List[Dict[str, Any]] = []

    def walk(obj: Any) -> None:
        if len(posts) >= max_posts:
            return
        if isinstance(obj, dict):
            if obj.get("__typename") == "Story" and ("comet_sections" in obj or "attachments" in obj):
                post_url = _extract_story_url(obj)
                if post_url:
                    caption = _extract_story_message_text(obj)
                    if is_login_wall_text(caption):
                        caption = ""
                    ts = _extract_story_timestamp(obj)
                    video_url = _is_story_video(obj, post_url)
                    images = [] if video_url else extract_photos_from_story_node(obj)
                    if caption or images or video_url:
                        post_obj = build_post_obj(post_url, caption, images, video_url, ts)
                        if not any(is_same_post(post_obj, ex) for ex in posts):
                            posts.append(post_obj)
                            return
            for k, v in obj.items():
                if k in ("feedback", "comments", "comment_rendering_instance", "ufi_renderer"):
                    continue
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    for raw in json_blobs:
        if not raw or ('"Story"' not in raw and "wwwURL" not in raw):
            continue
        parsed_docs = []
        try:
            parsed_docs.append(json.loads(raw))
        except Exception:
            # GraphQL responses can contain newline-delimited JSON objects
            for line in raw.splitlines():
                line = line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    parsed_docs.append(json.loads(line))
                except Exception:
                    continue
        for data in parsed_docs:
            walk(data)
            if len(posts) >= max_posts:
                break

    return posts


def extract_videos_from_videos_tab_html(
    html_text: str,
    canonical_page_url: str,
    max_posts: int = 10,
) -> List[Dict[str, Any]]:
    """Extracts chronological videos/Reels from a Facebook Page's /videos/ Relay JSON (latest_videos/all_videos)."""
    if not html_text:
        return []
    soup = BeautifulSoup(html_text, "html.parser")
    by_vid: Dict[str, Dict[str, Any]] = {}
    base_page = canonical_page_url.rstrip("/")

    def consider_video_node(node: Any) -> None:
        if not isinstance(node, dict):
            return
        vid = str(node.get("id") or "").strip()
        if not vid.isdigit():
            return
        ts = int(node.get("publish_time") or node.get("creation_time") or 0)

        caption = ""
        cs = node.get("creation_story")
        if isinstance(cs, dict) and isinstance(cs.get("message"), dict):
            caption = str(cs["message"].get("text") or "").strip()
        if not caption:
            st = node.get("savable_title")
            if isinstance(st, dict):
                caption = str(st.get("text") or "").strip()
        if not caption:
            ttl = node.get("title")
            if isinstance(ttl, dict):
                caption = str(ttl.get("text") or "").strip()
        if is_login_wall_text(caption):
            caption = ""

        raw_uri = str(node.get("canonical_uri_with_fallback") or node.get("permalink_url") or "")
        if "/reel/" in raw_uri or not base_page:
            video_url = f"https://www.facebook.com/reel/{vid}/"
        else:
            video_url = f"{base_page}/videos/{vid}/"

        existing = by_vid.get(vid)
        if existing is None:
            by_vid[vid] = build_post_obj(video_url, caption, [], video_url=video_url, timestamp=ts)
        else:
            if ts and not existing.get("timestamp"):
                existing["timestamp"] = ts
            if len(caption) > len(existing.get("text", "")):
                updated = build_post_obj(video_url, caption, [], video_url=video_url, timestamp=existing.get("timestamp") or ts)
                by_vid[vid] = updated

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            lv = obj.get("latest_videos")
            if isinstance(lv, dict):
                for edge in lv.get("edges") or []:
                    if isinstance(edge, dict):
                        consider_video_node(edge.get("node"))
            av = obj.get("all_videos")
            if isinstance(av, dict):
                for edge in av.get("edges") or []:
                    if isinstance(edge, dict) and isinstance(edge.get("node"), dict):
                        renderer = edge["node"].get("channel_tab_thumbnail_renderer")
                        if isinstance(renderer, dict) and isinstance(renderer.get("video"), dict):
                            consider_video_node(renderer["video"])
                        else:
                            consider_video_node(edge["node"])
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    for sc in soup.find_all("script", {"type": "application/json"}):
        raw = sc.string
        if not raw or ("latest_videos" not in raw and "all_videos" not in raw):
            continue
        try:
            walk(json.loads(raw))
        except Exception:
            continue

    videos = list(by_vid.values())
    videos.sort(key=lambda x: x.get("timestamp") or 0, reverse=True)
    return videos[:max_posts]
