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

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip() or "https://www.facebook.com/WhereWindsMeetHMT"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()

STATE_FILE = "last_post_id.txt"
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


def normalize_fb_url(url):
    if not url:
        return ""
    url = unquote(html.unescape(url)).strip()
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
    if low == "facebook" or low.startswith("facebook\n"):
        return True
    return any(sig in low for sig in LOGIN_WALL_SIGNATURES)


def load_cookies_into_context(context, raw_cookies):
    if not raw_cookies:
        return
    try:
        data = json.loads(raw_cookies)
        if isinstance(data, dict) and "cookies" in data:
            data = data["cookies"]
        cookies = []
        for c in data:
            if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
                continue
            cookie = {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": c.get("domain", ".facebook.com"),
                "path": c.get("path", "/"),
                "secure": bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False))
            }
            same_site = str(c.get("sameSite", "")).capitalize()
            if same_site in ("Strict", "Lax", "None"):
                cookie["sameSite"] = same_site
            cookies.append(cookie)
        if cookies:
            context.add_cookies(cookies)
            print(f"Loaded {len(cookies)} Facebook cookies into browser context.")
    except Exception as e:
        print(f"Cookie load note (continuing without cookies): {e}")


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
    if m:
        return m.group(1)
    return url.split("?")[0]


def pick_best_img_src(img_tag):
    """Picks the highest-resolution signed URL from srcset or src without breaking query signatures."""
    srcset = img_tag.get("srcset", "").strip()
    if srcset:
        best_url = ""
        best_w = -1
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            candidate = html.unescape(tokens[0]).strip()
            w = 0
            if len(tokens) > 1 and tokens[1].endswith("w"):
                try:
                    w = int(tokens[1][:-1])
                except ValueError:
                    w = 0
            if is_valid_post_image(candidate) and w >= best_w:
                best_w = w
                best_url = candidate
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
        elif prefer_override or re.search(r"[ps]\d+x\d+", image_map[fid]) and not re.search(r"[ps]\d+x\d+", url):
            image_map[fid] = url

    # 1. Extract from <img> tags (skipping tiny header avatars)
    for img in container.find_all("img"):
        w = img.get("width")
        h = img.get("height")
        if (w and str(w).isdigit() and int(w) < 100) or (h and str(h).isdigit() and int(h) < 100):
            continue
        add_candidate(pick_best_img_src(img))

    # 2. Extract from inline background-image styles
    for el in container.find_all(style=True):
        m = re.search(r'url\("?(https://[^"\']+scontent[^"\')]+)"?\)', el["style"])
        if m:
            add_candidate(html.unescape(m.group(1)).strip())

    # 3. Upgrade/discover full-res images via individual photo links & post og:image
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


def build_post_obj(post_url, caption, image_urls, video_url=None, timestamp=0):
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
        "video_url": video_url,
        "timestamp": timestamp
    }


def scrape_via_embed_plugin(context, target_url):
    if not target_url:
        return None
    clean_url = target_url.split("?")[0].strip() if "story_fbid=" not in target_url else target_url.strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    print(f"Enriching post via Embed Plugin: {clean_url}")
    p = context.new_page()
    try:
        p.goto(embed_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(2.0)

        soup = BeautifulSoup(p.content(), "html.parser")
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
            return build_post_obj(clean_url, caption, image_urls, video_url)
    except Exception as e:
        print(f"Embed plugin warning: {e}")
    finally:
        p.close()
    return None


def is_card_pinned(card):
    top_text = card.get_text(" ", strip=True)[:100]
    if any(pin in top_text for pin in ["Pinned Post", "Pinned post", "置頂貼文", "已置頂"]):
        return True
    for el in card.find_all(attrs={"aria-label": True}):
        if any(pin in el["aria-label"] for pin in ["Pinned", "置頂"]):
            return True
    for el in card.find_all(attrs={"data-tooltip-content": True}):
        if any(pin in el["data-tooltip-content"] for pin in ["Pinned", "置頂"]):
            return True
    if card.find("i", class_=re.compile(r"\b_42ef\b|\bsp_")):
        header = card.find("div", class_=re.compile(r"\b_5pcp\b|\bclearfix\b"))
        if header and header.find("i", class_=re.compile(r"\b_42ef\b")):
            return True
    return False


def scrape_page_timeline_plugin(context, page_url):
    clean_page = page_url.split("?")[0].strip()
    plugin_url = (
        f"https://www.facebook.com/plugins/page.php?"
        f"href={quote(clean_page, safe='')}&tabs=timeline&width=500&height=1500&small_header=true&adapt_container_width=true"
    )
    print(f"Checking Page Timeline Plugin for: {clean_page}")
    p = context.new_page()
    raw_cards_data = []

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

            utime = 0
            abbr = card.find("abbr", attrs={"data-utime": True})
            if abbr and str(abbr["data-utime"]).isdigit():
                utime = int(abbr["data-utime"])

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

            image_urls = [] if is_video else extract_hd_images_from_container(card, post_url)
            caption = extract_1to1_caption(card)
            if not caption and not image_urls and not video_url:
                continue

            raw_cards_data.append(build_post_obj(post_url or clean_page, caption, image_urls, video_url, utime))

    except Exception as e:
        print(f"Page Timeline Plugin note: {e}")
    finally:
        p.close()

    # Filter out unlabeled pinned posts at the top whose timestamp is older than the post below them
    if len(raw_cards_data) >= 2 and raw_cards_data[0]["timestamp"] and raw_cards_data[1]["timestamp"]:
        max_newer_ts = max(x["timestamp"] for x in raw_cards_data[1:4] if x["timestamp"])
        raw_cards_data = [
            item for idx, item in enumerate(raw_cards_data)
            if not (idx < 2 and item["timestamp"] and item["timestamp"] < max_newer_ts)
        ]

    # Sort descending by timestamp if timestamps exist, and deduplicate
    if any(x["timestamp"] for x in raw_cards_data):
        raw_cards_data.sort(key=lambda x: x["timestamp"], reverse=True)

    deduped = []
    for item in raw_cards_data:
        if not any(is_same_post(item, existing) for existing in deduped):
            deduped.append(item)
            if len(deduped) >= MAX_POSTS_TO_CHECK:
                break
    return deduped


def scrape_direct_page_feed(context, page_url):
    """Scrapes the live Facebook Page directly (DOM + embedded JSON) and resolves /share/ redirects."""
    print(f"Scraping live Facebook page directly: {page_url}")
    p = context.new_page()
    collected = []
    resolved_url = page_url

    try:
        p.goto(page_url, wait_until="domcontentloaded", timeout=40000)
        time.sleep(3.5)
        resolved_url = p.url.split("?")[0].rstrip("/")
        if "/login" in resolved_url:
            resolved_url = "https://www.facebook.com/WhereWindsMeetHMT"

        for _ in range(4):
            p.evaluate("""() => {
                // Close or remove login modal blocking the feed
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

        html_content = p.content()
        soup = BeautifulSoup(html_content, "html.parser")

        # 1. Extract from rendered article cards
        articles = soup.find_all("div", {"role": "article"})
        print(f"Direct page DOM found {len(articles)} article element(s).")
        for art in articles:
            if is_card_pinned(art):
                continue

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
            image_urls = [] if is_video else extract_hd_images_from_container(art, post_url)

            if not post_url and not caption:
                continue

            post_obj = build_post_obj(post_url or resolved_url, caption, image_urls, video_url)
            if not any(is_same_post(post_obj, ex) for ex in collected):
                collected.append(post_obj)
                if len(collected) >= MAX_POSTS_TO_CHECK:
                    break

        # 2. Discover post URLs inside embedded Relay JSON scripts if DOM articles were hidden
        if len(collected) < 3:
            raw_urls = re.findall(
                r'https:(?:\\/|/){2}www\.facebook\.com(?:\\/|/)[^"\'\s<>]+?(?:\\/|/)(?:posts|videos|reel)(?:\\/|/)[A-Za-z0-9_]+',
                html_content
            )
            seen_u = {c["url"] for c in collected}
            for ru in raw_urls:
                clean_u = ru.replace("\\/", "/").split("?")[0]
                if clean_u not in seen_u and len(collected) < MAX_POSTS_TO_CHECK:
                    seen_u.add(clean_u)
                    enriched = scrape_via_embed_plugin(context, clean_u)
                    if enriched and not any(is_same_post(enriched, ex) for ex in collected):
                        collected.append(enriched)

    except Exception as e:
        print(f"Direct page scrape note: {e}")
    finally:
        p.close()

    return collected, resolved_url


def scrape_recent_fb_posts(page_url, start_from_url=None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"],
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )
        load_cookies_into_context(context, FB_COOKIES_JSON)

        start_post_obj = scrape_via_embed_plugin(context, start_from_url) if start_from_url else None

        # Scrape direct page first (resolves /share/ URLs and works with Comet DOM)
        direct_posts, canonical_url = scrape_direct_page_feed(context, page_url)

        # Scrape Page Timeline Plugin using the resolved canonical URL
        plugin_posts = scrape_page_timeline_plugin(context, canonical_url)

        # Merge results (preferring whichever feed returned chronological timeline posts)
        combined = list(plugin_posts) if plugin_posts else []
        for dp in direct_posts:
            if not any(is_same_post(dp, existing) for existing in combined):
                combined.append(dp)

        browser.close()

    return combined[:MAX_POSTS_TO_CHECK], start_post_obj


def enrich_post_for_discord(post):
    """Ensures every post to be sent has full un-truncated text and highest-res signed images."""
    if not post.get("url") or post.get("video_url"):
        return post
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=BROWSER_HEADERS["User-Agent"], locale="zh-TW")
        load_cookies_into_context(context, FB_COOKIES_JSON)
        enriched = scrape_via_embed_plugin(context, post["url"])
        browser.close()

    if enriched:
        if len(enriched.get("text", "")) >= len(post.get("text", "")):
            post["text"] = enriched["text"]
            post["text_hash"] = enriched["text_hash"] or post["text_hash"]
        if len(enriched.get("images", [])) >= len(post.get("images", [])):
            post["images"] = enriched["images"]
        if enriched.get("video_url") and not post.get("video_url"):
            post["video_url"] = enriched["video_url"]
    return post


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
    post = enrich_post_for_discord(post)

    if not is_first:
        post_to_discord_with_retry(TARGET_WEBHOOK, json_payload={"content": "***", "flags": 4}, timeout=15)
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
                print(f"  Skipped image #{idx + 1}: HTTP {img_resp.status_code} ({len(img_resp.content)} bytes)")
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
    state_lines = load_state()
    start_from_url = None
    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    else:
        seen_ids = state_lines

    seen_set = set(seen_ids)
    posts, start_post_obj = scrape_recent_fb_posts(FB_PAGE_URL, start_from_url)
    print(f"Collected {len(posts)} unique non-pinned posts from timeline.")

    posts_to_send = []

    if start_from_url:
        matched_index = next((i for i, p in enumerate(posts) if is_same_post(p, start_post_obj)), None)
        if matched_index is not None:
            posts_to_send = list(reversed(posts[:matched_index + 1]))
            if start_post_obj and len(start_post_obj["images"]) >= len(posts_to_send[0]["images"]):
                posts_to_send[0] = start_post_obj
        elif start_post_obj and (start_post_obj["text"] or start_post_obj["images"]):
            remaining = [p for p in reversed(posts) if not is_same_post(p, start_post_obj)]
            posts_to_send = [start_post_obj] + remaining
        else:
            posts_to_send = list(reversed(posts))
    elif not seen_ids:
        posts_to_send = [posts[0]] if posts else []
    else:
        # Find the newest post that matches our previously seen state
        cutoff_idx = next((i for i, p in enumerate(posts) if is_seen_post(p, seen_set)), None)
        if cutoff_idx is not None:
            posts_to_send = [p for p in reversed(posts[:cutoff_idx]) if not is_seen_post(p, seen_set)]
        elif posts:
            # If the last seen ID rolled off the top window, send only unseen posts from the top
            posts_to_send = [p for p in reversed(posts[:3]) if not is_seen_post(p, seen_set)]

    if posts_to_send:
        print(f"Dispatching {len(posts_to_send)} post(s) to Discord in chronological order...")
        for idx, p in enumerate(posts_to_send):
            send_to_discord(p, is_first=(idx == 0))
            time.sleep(1.5)

    # Always record all currently visible timeline posts into state so future runs have full anchor history
    if start_post_obj or posts_to_send or (posts and len(seen_ids) <= 2):
        if start_post_obj:
            seen_ids.extend([start_post_obj["id"], start_post_obj["text_hash"]])
        for p in reversed(posts):
            seen_ids.extend([p["id"], p["text_hash"]])
        for p in posts_to_send:
            seen_ids.extend([p["id"], p["text_hash"]])
        save_state(seen_ids)
    else:
        print("No new posts since last check.")
