import os
import re
import io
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
MAX_POSTS_TO_CHECK = 12
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}" if DISCORD_THREAD_ID else DISCORD_WEBHOOK_URL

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
                candidate = qs["next"][0].split("?")[0].rstrip("/")
                if "/share/" not in candidate:
                    return candidate

        soup = BeautifulSoup(r.text, "html.parser")
        og_url = soup.find("meta", {"property": "og:url"})
        if og_url and og_url.get("content"):
            clean = html.unescape(og_url["content"]).split("?")[0].rstrip("/")
            if "/login" not in clean and "/share/" not in clean:
                return clean

        final_url = r.url.split("?")[0].rstrip("/")
        if "/login" not in final_url and "/share/" not in final_url:
            return final_url
    except Exception as e:
        print(f"URL resolution note: {e}")
    return url.split("?")[0].rstrip("/")


def normalize_fb_url(url):
    """Extracts only a true post/video/photo ID; never returns the Page URL as a post ID."""
    if not url:
        return ""
    url = unquote(html.unescape(url)).strip()
    for pat in [
        r"(pfbid[A-Za-z0-9]+)",
        r"/reel/(\d+)",
        r"/videos/(\d+)",
        r"story_fbid=([A-Za-z0-9]+)",
        r"/posts/([A-Za-z0-9]+)",
        r"/photos/[^/]+/(\d+)",
        r"fbid=(\d+)"
    ]:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return ""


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


def parse_relative_time_string(text, now_ts):
    if not text:
        return 0
    if re.search(r"(?:剛剛|剛才|just now)", text, re.IGNORECASE):
        return now_ts - 30

    m_min = re.search(r"(\d+)\s*(?:分鐘前|分鐘|分|mins?\b|m\b)", text, re.IGNORECASE)
    if m_min:
        return now_ts - int(m_min.group(1)) * 60

    m_hr = re.search(r"(\d+)\s*(?:小時前|小時|鐘頭|hr?s?\b|h\b)", text, re.IGNORECASE)
    if m_hr:
        return now_ts - int(m_hr.group(1)) * 3600

    if re.search(r"(?:昨天|yesterday)", text, re.IGNORECASE):
        return now_ts - 86400

    m_day = re.search(r"(\d+)\s*(?:天前|天|日前|日|days?\b|d\b)", text, re.IGNORECASE)
    if m_day:
        return now_ts - int(m_day.group(1)) * 86400

    return 0


def extract_post_timestamp(container, now_ts=None):
    """Extracts Unix epoch timestamp (seconds) from data-utime, JSON creation_time, aria-labels, or relative time text."""
    now_ts = now_ts or int(time.time())

    # 1. Exact Unix timestamp on <abbr data-utime="...">
    abbr = container.find("abbr", attrs={"data-utime": True})
    if abbr and str(abbr["data-utime"]).isdigit():
        return int(abbr["data-utime"])

    # 2. Embedded JSON timestamp inside container HTML
    raw_html = str(container)
    m_json = re.search(r'"(?:creation_time|publish_time)"\s*:\s*(\d{10})', raw_html)
    if m_json:
        return int(m_json.group(1))

    # 3. Dedicated timestamp elements (_5pcq, timestampContent, abbr, aria-label)
    candidates = []
    for el in container.find_all(["a", "abbr", "span"], class_=re.compile(r"_5pcq|timestamp|fsm|_5ptz")):
        candidates.append(el.get_text(" ", strip=True))
    for el in container.find_all(attrs={"aria-label": True}):
        candidates.append(el["aria-label"])
    for a in container.find_all("a", href=True):
        if any(k in a["href"] for k in ["/posts/", "/videos/", "/reel/", "story_fbid=", "fbid="]):
            candidates.append(a.get_text(" ", strip=True))

    # Also check short text strings in the card (ignoring long paragraphs)
    for s in container.stripped_strings:
        if 1 < len(s) <= 25:
            candidates.append(s)

    for text in candidates:
        ts = parse_relative_time_string(text, now_ts)
        if ts > 0:
            return ts

    return 0


def extract_post_url_from_card(card):
    """Extracts post permalink, video link, or photo link from a post card."""
    time_link = card.find("a", class_="_5pcq", href=True)
    if time_link:
        href = html.unescape(time_link["href"])
        if href and not href.startswith("#"):
            url = f"https://www.facebook.com{href}" if href.startswith("/") else href
            return url.split("?")[0] if "story_fbid=" not in url and "fbid=" not in url else url

    # Priority 1: Direct post / video / reel / story_fbid links
    for a in card.find_all("a", href=True):
        href = html.unescape(a["href"])
        if "/comment" in href or "comment_id=" in href:
            continue
        if any(k in href for k in ["/posts/pfbid", "/posts/", "/videos/", "/reel/", "story_fbid="]):
            url = f"https://www.facebook.com{href}" if href.startswith("/") else href
            return url.split("?")[0] if "story_fbid=" not in url else url

    # Priority 2: Photo links (common on single/multi-photo posts in Comet DOM)
    for a in card.find_all("a", href=True):
        href = html.unescape(a["href"])
        if any(k in href for k in ["/photo/?fbid=", "/photo?fbid=", "photo.php?fbid=", "/photos/"]):
            url = f"https://www.facebook.com{href}" if href.startswith("/") else href
            if "fbid=" in url:
                m = re.search(r"(fbid=\d+)", url)
                if m:
                    return f"https://www.facebook.com/photo/?{m.group(1)}"
            return url.split("?")[0]

    return None


def is_valid_post_image(src):
    if not src or "scontent" not in src:
        return False
    blocked = [
        "emoji.php", "rsrc.php", "static.xx.fbcdn",
        "p36x36", "s36x36", "p40x40", "s40x40", "p50x50", "s50x50",
        "p60x60", "s60x60", "p75x75", "s75x75", "p100x100", "s100x100",
        "cp0_dst-jpg_p40x40", "cp0_dst-jpg_s40x40", "cp0_dst-jpg_p50x50"
    ]
    return not any(b in src for b in blocked)


def get_image_file_id(url):
    m = re.search(r"/(\d+(?:_\d+)+_[a-zA-Z])\.(?:jpg|jpeg|png|webp)", url)
    return m.group(1) if m else url.split("?")[0]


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
    """Fetches official full-resolution signed og:image URLs via Facebook's crawler User-Agent."""
    hd_urls = []
    if not url:
        return hd_urls
    try:
        r = requests.get(url, headers=CRAWLER_HEADERS, timeout=12)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, "html.parser")
            for meta in soup.find_all("meta", {"property": "og:image"}):
                content = html.unescape(meta.get("content", "")).strip()
                if is_valid_post_image(content):
                    hd_urls.append(content)
    except Exception:
        pass
    return hd_urls


def extract_hd_images_from_container(container, post_url=None):
    image_map = {}
    ordered_fids = []

    def add_candidate(url, prefer_override=False):
        if not is_valid_post_image(url):
            return
        fid = get_image_file_id(url)
        if fid not in image_map:
            ordered_fids.append(fid)
            image_map[fid] = url
        elif prefer_override or (re.search(r"[ps]\d+x\d+", image_map[fid]) and not re.search(r"[ps]\d+x\d+", url)):
            image_map[fid] = url

    for img in container.find_all("img"):
        w, h = img.get("width"), img.get("height")
        if (w and str(w).isdigit() and int(w) < 100) or (h and str(h).isdigit() and int(h) < 100):
            continue
        add_candidate(pick_best_img_src(img))

    for el in container.find_all(style=True):
        m = re.search(r'url\("?(https://[^"\']+scontent[^"\')]+)"?\)', el["style"])
        if m:
            add_candidate(html.unescape(m.group(1)).strip())

    photo_links = []
    for a in container.find_all("a", href=True):
        href = html.unescape(a["href"])
        if any(k in href for k in ["/photos/", "photo.php?fbid=", "/photo/?fbid=", "/photo?fbid="]):
            full_link = f"https://www.facebook.com{href}" if href.startswith("/") else href
            if full_link not in photo_links:
                photo_links.append(full_link)

    for link in photo_links[:10]:
        for og_img in fetch_og_hd_images(link):
            add_candidate(og_img, prefer_override=True)

    if post_url and not ordered_fids:
        for og_img in fetch_og_hd_images(post_url):
            add_candidate(og_img, prefer_override=True)

    return [image_map[fid] for fid in ordered_fids]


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


def build_post_obj(post_url, fallback_page_url, caption, image_urls, video_url=None, timestamp=0):
    norm_t = clean_alphanumeric(caption)
    post_id = normalize_fb_url(video_url or post_url)
    text_hash = compute_text_hash(caption)
    if not post_id:
        if text_hash:
            post_id = text_hash
        elif image_urls:
            post_id = get_image_file_id(image_urls[0])
        else:
            post_id = hashlib.sha256(str(time.time()).encode("utf-8")).hexdigest()[:16]

    return {
        "id": post_id,
        "text_hash": text_hash,
        "norm_text": norm_t[:60],
        "url": post_url or fallback_page_url,
        "has_permalink": bool(post_url),
        "text": caption,
        "images": image_urls,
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


def scrape_via_embed_plugin(context, target_url, now_ts=None):
    if not target_url or "/photo" in target_url:
        return None
    now_ts = now_ts or int(time.time())
    clean_url = target_url.split("?")[0].strip() if "story_fbid=" not in target_url else target_url.strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    p = context.new_page()
    try:
        p.goto(embed_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2.0)

        soup = BeautifulSoup(p.content(), "html.parser")
        ts = extract_post_timestamp(soup, now_ts)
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
            return build_post_obj(clean_url, clean_url, caption, image_urls, video_url, ts)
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

        for _ in range(4):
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
            post_url = extract_post_url_from_card(card)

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

            image_urls = [] if is_video else extract_hd_images_from_container(card, post_url)
            caption = extract_1to1_caption(card)
            if not caption and not image_urls and not video_url:
                continue

            post_obj = build_post_obj(post_url, canonical_page_url, caption, image_urls, video_url, ts)
            if not any(is_same_post(post_obj, ex) for ex in posts):
                posts.append(post_obj)
                print(f"  [Plugin #{len(posts)}] ID: {post_obj['id']} | TS: {ts} | Images: {len(image_urls)} | Text: {caption[:25]}...")
                if len(posts) >= MAX_POSTS_TO_CHECK:
                    break
    except Exception as e:
        print(f"Page Timeline Plugin note: {e}")
    finally:
        p.close()

    return posts


def scrape_direct_page_feed(context, page_url, now_ts):
    print(f"Scraping public page feed: {page_url}")
    p = context.new_page()
    collected = []
    resolved_url = page_url

    try:
        p.goto(page_url, wait_until="domcontentloaded", timeout=40000)
        time.sleep(3.5)

        if "/login" not in p.url and "/share/" not in p.url:
            resolved_url = p.url.split("?")[0].rstrip("/")

        for _ in range(4):
            p.evaluate("""() => {
                for (const btn of document.querySelectorAll('[aria-label="Close"], [aria-label="關閉"]')) {
                    try { btn.click(); } catch (e) {}
                }
                for (const dlg of document.querySelectorAll('div[role="dialog"]')) {
                    dlg.remove();
                }
                document.documentElement.style.setProperty('overflow', ' visible', 'important');
                document.body.style.setProperty('overflow', 'visible', 'important');
                for (const el of document.querySelectorAll('div[role="button"]')) {
                    const t = (el.innerText || '').trim();
                    if (t === '查看更多' || t === 'See more' || t === '顯示更多') {
                        try { el.click(); } catch (e) {}
                    }
                }
                window.scrollBy(0, 1200);
            }""")
            time.sleep(1.5)

        soup = BeautifulSoup(p.content(), "html.parser")
        articles = soup.find_all("div", {"role": "article"})
        print(f"Direct page DOM found {len(articles)} article element(s).")

        for art in articles:
            if is_card_pinned(art):
                continue

            ts = extract_post_timestamp(art, now_ts)
            post_url = extract_post_url_from_card(art)
            caption = extract_1to1_caption(art)

            is_video = bool(
                (post_url and ("/videos/" in post_url or "/reel/" in post_url))
                or art.find("video")
                or art.find("a", href=re.compile(r"/videos/|/reel/"))
            )
            video_url = post_url if is_video else None
            image_urls = [] if is_video else extract_hd_images_from_container(art, post_url)

            if not post_url and not caption and not image_urls:
                continue

            post_obj = build_post_obj(post_url, resolved_url, caption, image_urls, video_url, ts)
            if not any(is_same_post(post_obj, ex) for ex in collected):
                collected.append(post_obj)
                print(f"  [Direct #{len(collected)}] ID: {post_obj['id']} | TS: {ts} | Images: {len(image_urls)} | Text: {caption[:25]}...")
                if len(collected) >= MAX_POSTS_TO_CHECK:
                    break
    except Exception as e:
        print(f"Direct page scrape note: {e}")
    finally:
        p.close()

    return collected, resolved_url


def scrape_recent_fb_posts(page_url):
    now_ts = int(time.time())
    canonical_url = resolve_canonical_page_url(page_url)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )

        # Scrape direct page first (also guarantees browser-resolved URL if input was a /share/ link)
        direct_posts, browser_resolved_url = scrape_direct_page_feed(context, canonical_url, now_ts)
        if "/share/" in canonical_url and "/share/" not in browser_resolved_url:
            canonical_url = browser_resolved_url

        # Scrape Page Timeline Plugin (provides exact data-utime timestamps & chronological feed)
        plugin_posts = scrape_page_timeline_plugin(context, canonical_url, now_ts)

        combined = list(plugin_posts) if plugin_posts else []
        for dp in direct_posts:
            matched = False
            for existing in combined:
                if is_same_post(dp, existing):
                    matched = True
                    if not existing.get("timestamp") and dp.get("timestamp"):
                        existing["timestamp"] = dp["timestamp"]
                    if len(dp.get("images", [])) > len(existing.get("images", [])):
                        existing["images"] = dp["images"]
                    if len(dp.get("text", "")) > len(existing.get("text", "")):
                        existing["text"] = dp["text"]
                        existing["text_hash"] = dp["text_hash"] or existing["text_hash"]
                    break
            if not matched:
                combined.append(dp)

        # Enrich candidate posts missing timestamps or images
        for post in combined:
            if post.get("has_permalink") and (not post.get("timestamp") or (not post.get("images") and not post.get("video_url"))):
                enriched = scrape_via_embed_plugin(context, post["url"], now_ts)
                if enriched:
                    if not post.get("timestamp") and enriched.get("timestamp"):
                        post["timestamp"] = enriched["timestamp"]
                    if len(enriched.get("text", "")) > len(post.get("text", "")):
                        post["text"] = enriched["text"]
                        post["text_hash"] = enriched["text_hash"] or post["text_hash"]
                    if len(enriched.get("images", [])) > len(post.get("images", [])):
                        post["images"] = enriched["images"]
                    if enriched.get("video_url") and not post.get("video_url"):
                        post["video_url"] = enriched["video_url"]

        browser.close()

    return combined, now_ts


def post_to_discord_with_retry(url, json_payload=None, files_payload=None, timeout=30):
    for _ in range(4):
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

        r.raise_for_status()
        return r
    raise RuntimeError("Failed to send message to Discord after multiple retries.")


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

    images = post.get("images", [])
    if not images:
        return

    downloaded_files = []
    for idx, img_url in enumerate(images):
        try:
            img_resp = requests.get(img_url, headers=BROWSER_HEADERS, timeout=25)
            if img_resp.status_code == 200 and len(img_resp.content) > 5000:
                content_type = img_resp.headers.get("Content-Type", "image/jpeg")
                ext = "png" if "png" in content_type else ("webp" if "webp" in content_type else "jpg")
                downloaded_files.append((f"image_{idx + 1}.{ext}", img_resp.content, content_type))
                print(f"  Downloaded HD image #{idx + 1} ({len(img_resp.content) // 1024} KB)")
            else:
                print(f"  Skipped image #{idx + 1}: HTTP {img_resp.status_code}")
        except Exception as e:
            print(f"Warning: Failed to download image #{idx + 1}: {e}")

    if not downloaded_files:
        return

    MAX_BATCH_BYTES = 20 * 1024 * 1024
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
        elif ts == 0:
            # If Facebook hid the timestamp on a new card, include it if any older card below it is within the window or already seen
            older_posts = posts[idx + 1:]
            if any(is_seen_post(op, seen_set) or op.get("timestamp", 0) >= cutoff_ts for op in older_posts):
                posts_to_send.append(p)

    # Reverse from feed order (newest->oldest) to chronological order (oldest->newest)
    posts_to_send.reverse()
    if all(p.get("timestamp", 0) > 0 for p in posts_to_send):
        posts_to_send.sort(key=lambda x: x["timestamp"])

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} new post(s) from the last {LOOKBACK_HOURS} hours to Discord...")
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            seen_ids.extend([p["id"], p["text_hash"]])
            time.sleep(1.5)
        save_state(seen_ids)
    else:
        print(f"No new unseen posts within the last {LOOKBACK_HOURS} hours.")
