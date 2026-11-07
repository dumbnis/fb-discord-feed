import os
import re
import io
import json
import time
import hashlib
import requests
from urllib.parse import unquote, urlparse, parse_qs, quote
from bs4 import BeautifulSoup, NavigableString
from playwright.sync_api import sync_playwright

FB_PAGE_URL = os.environ.get("FB_PAGE_URL", "").strip()
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
DISCORD_THREAD_ID = os.environ.get("DISCORD_THREAD_ID", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()

STATE_FILE = "last_post_id.txt"
MAX_POSTS_TO_CHECK = 10
TARGET_WEBHOOK = f"{DISCORD_WEBHOOK_URL}?thread_id={DISCORD_THREAD_ID}"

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
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(seen_ids[-40:]) + "\n")


def normalize_fb_url(url):
    if not url:
        return ""
    url = unquote(url).split("?")[0].strip()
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
    return url.rstrip("/")


def clean_alphanumeric(text):
    if not text:
        return ""
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def is_login_wall_text(text):
    if not text:
        return True
    low = text.lower().strip()
    if low == "facebook" or low.startswith("facebook\n"):
        return True
    return any(sig in low for sig in LOGIN_WALL_SIGNATURES)


def is_valid_post_image(src, width=None, height=None):
    if not src or "scontent" not in src:
        return False
    blocked = [
        "emoji.php", "p50x50", "s50x50", "p36x36", "p40x40",
        "p60x60", "p100x100", "s100x100", "rsrc.php", "static.xx.fbcdn"
    ]
    if any(b in src for b in blocked):
        return False
    if width and str(width).isdigit() and int(width) < 120:
        return False
    if height and str(height).isdigit() and int(height) < 120:
        return False
    return True


def extract_best_img_url(img_tag):
    """Picks the highest resolution URL from srcset if available, otherwise falls back to src."""
    srcset = img_tag.get("srcset", "").strip()
    if srcset:
        best_url = None
        max_w = -1
        for part in srcset.split(","):
            tokens = part.strip().split()
            if not tokens:
                continue
            url_candidate = tokens[0].replace("&amp;", "&")
            w = 0
            if len(tokens) > 1 and tokens[1].endswith("w") and tokens[1][:-1].isdigit():
                w = int(tokens[1][:-1])
            if w >= max_w:
                max_w = w
                best_url = url_candidate
        if best_url and "scontent" in best_url:
            return best_url
    return img_tag.get("src", "").replace("&amp;", "&")


def get_image_file_id(url):
    """Extracts the unique numeric asset ID from a Facebook CDN URL to prevent duplicate resolutions of the same image."""
    m = re.search(r"/(\d+_\d+_\d+_[a-zA-Z])\.(?:jpg|png|webp)", url)
    if m:
        return m.group(1)
    return url.split("?")[0]


def upgrade_images_to_hd(context, soup, initial_urls):
    """
    Checks if the post contains direct photo links (/photo/?fbid=... or /photos/...)
    and fetches the full-resolution image directly from Facebook's photo viewer.
    """
    photo_links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].replace("&amp;", "&")
        if ("/photo/" in href or "/photo.php" in href or "/photos/" in href) and ("fbid=" in href or "/photos/" in href):
            full_href = f"https://www.facebook.com{href}" if href.startswith("/") else href
            # Strip noisy tracking params but keep fbid and set
            parsed = urlparse(full_href)
            qs = parse_qs(parsed.query)
            if "fbid" in qs:
                clean_photo_url = f"https://www.facebook.com/photo/?fbid={qs['fbid'][0]}"
                if "set" in qs:
                    clean_photo_url += f"&set={qs['set'][0]}"
            else:
                clean_photo_url = full_href.split("?")[0]
            if clean_photo_url not in photo_links:
                photo_links.append(clean_photo_url)

    if not photo_links:
        return initial_urls

    hd_urls = []
    seen_file_ids = set()
    p = context.new_page()
    try:
        for link in photo_links[:10]:
            try:
                p.goto(link, wait_until="domcontentloaded", timeout=20000)
                time.sleep(1.8)
                dismiss_login_popups(p)
                p_soup = BeautifulSoup(p.content(), "html.parser")

                # 1. Check og:image first (often holds the full 1080p/2048p uncropped image on photo pages)
                best_candidate = None
                og_img = p_soup.find("meta", {"property": "og:image"})
                if og_img and og_img.get("content") and is_valid_post_image(og_img["content"]):
                    best_candidate = og_img["content"].replace("&amp;", "&")

                # 2. Check the largest rendered img element in the photo viewer
                for img in p_soup.find_all("img"):
                    candidate = extract_best_img_url(img)
                    if is_valid_post_image(candidate, img.get("width"), img.get("height")):
                        # Prefer images without restrictive 'p' or 's' crop dimensions in URL path
                        if not best_candidate or (
                            not re.search(r"/[ps]\d+x\d+/", candidate) and re.search(r"/[ps]\d+x\d+/", best_candidate)
                        ):
                            best_candidate = candidate

                if best_candidate:
                    fid = get_image_file_id(best_candidate)
                    if fid not in seen_file_ids:
                        seen_file_ids.add(fid)
                        hd_urls.append(best_candidate)
            except Exception:
                continue
    finally:
        p.close()

    # Append any initial images that weren't already covered by the HD photo links
    for u in initial_urls:
        fid = get_image_file_id(u)
        if fid not in seen_file_ids:
            seen_file_ids.add(fid)
            hd_urls.append(u)

    return hd_urls if hd_urls else initial_urls


def prepare_playwright_cookies(raw_json_str):
    cookies = json.loads(raw_json_str)
    valid_cookies = []
    for c in cookies:
        if not isinstance(c, dict) or "name" not in c or "value" not in c:
            continue
        cookie = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": c.get("domain", ".facebook.com"),
            "path": c.get("path", "/"),
            "secure": bool(c.get("secure", True)),
            "httpOnly": bool(c.get("httpOnly", False))
        }
        valid_cookies.append(cookie)
    return valid_cookies


def dismiss_login_popups(page):
    try:
        page.evaluate("""() => {
            const closeBtns = document.querySelectorAll('div[aria-label="Close"], div[aria-label="關閉"], div[role="button"][aria-label="Close"]');
            for (const btn of closeBtns) {
                if (btn.offsetParent !== null) { btn.click(); }
            }
            const dialogs = document.querySelectorAll('div[role="dialog"], div[data-nosnippet]');
            for (const d of dialogs) {
                if (d.innerText && (d.innerText.includes('登入') || d.innerText.includes('Log in') || d.innerText.includes('探索你喜愛的事物'))) {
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
            const buttons = doc.querySelectorAll('div[role="button"], span[role="button"], a');
            const labels = ['see more', '查看更多', '顯示更多', '更多', '... 更多'];
            for (const btn of buttons) {
                const txt = (btn.innerText || '').trim().toLowerCase();
                if (labels.includes(txt) || txt.endsWith('查看更多') || txt.endsWith('see more')) {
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

        if is_login_wall_text(stripped):
            continue
        if stripped.lower() in UI_STOP_PHRASES:
            break
        if any(err in stripped for err in [
            "很抱歉，播放此影片時發生問題",
            "Trouble playing this video",
            "所有心情：",
            "在 Facebook 上查看貼文"
        ]):
            break
        if re.fullmatch(r"\d+(\.\d+)?[KMW萬]?", stripped):
            continue

        cleaned.append(stripped)

    result = "\n".join(cleaned).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def extract_1to1_caption(soup, allow_fallback_root=False):
    msg_container = (
        soup.find("div", {"data-ad-preview": "message"})
        or soup.find("div", {"data-ad-comet-preview": "message"})
        or soup.find("div", {"data-ad-rendering-role": "story_message"})
        or soup.find("div", class_=re.compile(r"userContent"))
    )

    if not msg_container and not allow_fallback_root:
        return ""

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

    text = clean_extracted_lines(paragraphs)
    if is_login_wall_text(text):
        return ""
    return text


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
    seen_fids = set()
    if not video_url:
        for img in soup.find_all("img"):
            src = extract_best_img_url(img)
            if is_valid_post_image(src, img.get("width"), img.get("height")):
                fid = get_image_file_id(src)
                if fid not in seen_fids:
                    seen_fids.add(fid)
                    image_urls.append(src)

        if image_urls:
            image_urls = upgrade_images_to_hd(page.context, soup, image_urls)

    post_text = extract_1to1_caption(soup, allow_fallback_root=True)

    norm_text = clean_alphanumeric(post_text)
    text_fingerprint = hashlib.sha256(norm_text[:80].encode("utf-8")).hexdigest()[:12] if norm_text else ""
    if not post_id:
        post_id = text_fingerprint or hashlib.sha256((image_urls[0] if image_urls else str(time.time())).encode("utf-8")).hexdigest()[:16]

    return {
        "id": post_id,
        "text_hash": text_fingerprint,
        "norm_text": norm_text[:60],
        "url": post_url or resolved_page_url,
        "text": post_text,
        "images": image_urls,
        "video_url": video_url
    }


def scrape_via_embed_plugin(context, target_url):
    """Uses Facebook's official public Post Embed endpoint (/plugins/post.php) at max 750px width + HD photo upgrade."""
    clean_url = target_url.split("?")[0].strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    print(f"Scraping via Embed Plugin endpoint: {embed_url}")
    p = context.new_page()
    try:
        p.goto(embed_url, wait_until="domcontentloaded", timeout=35000)
        time.sleep(3)
        expand_all_see_more(p)

        soup = BeautifulSoup(p.content(), "html.parser")
        image_urls = []
        seen_fids = set()
        for img in soup.find_all("img"):
            src = extract_best_img_url(img)
            if is_valid_post_image(src, img.get("width"), img.get("height")):
                fid = get_image_file_id(src)
                if fid not in seen_fids:
                    seen_fids.add(fid)
                    image_urls.append(src)

        if image_urls:
            image_urls = upgrade_images_to_hd(context, soup, image_urls)

        msg_div = (
            soup.find("div", class_=re.compile(r"userContent|_5pbx"))
            or soup.find("div", {"data-ad-preview": "message"})
        )
        caption = ""
        if msg_div:
            prepare_dom_for_1to1_text(msg_div)
            raw_lines = [line.strip() for line in "".join(msg_div.strings).splitlines()]
            caption = clean_extracted_lines(raw_lines)

        if caption or image_urls:
            norm_t = clean_alphanumeric(caption)
            return {
                "id": normalize_fb_url(clean_url),
                "text_hash": hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12] if norm_t else "",
                "norm_text": norm_t[:60],
                "url": clean_url,
                "text": caption,
                "images": image_urls,
                "video_url": clean_url if ("/reel/" in clean_url or "/videos/" in clean_url) else None
            }
    except Exception as e:
        print(f"Embed plugin scrape warning: {e}")
    finally:
        p.close()
    return None


def scrape_direct_post_url(context, target_url):
    clean_target = target_url.split("?")[0].strip()
    print(f"Directly scraping START_FROM post URL: {clean_target}")

    embed_result = scrape_via_embed_plugin(context, clean_target)
    if embed_result and embed_result["text"] and "..." not in embed_result["text"][-8:] and embed_result["images"]:
        print(f"Extracted full HD post via Embed Plugin! ID: {embed_result['id']} | Images: {len(embed_result['images'])}")
        return embed_result

    p = context.new_page()
    scraped_post = None
    try:
        p.goto(clean_target, wait_until="domcontentloaded", timeout=45000)
        time.sleep(4)
        dismiss_login_popups(p)
        expand_all_see_more(p)

        current_url = p.url.split("?")[0]
        if "login" not in current_url:
            articles = p.locator('div[role="article"]').all()
            if articles:
                candidate = parse_single_article(p, articles[0], current_url)
                if candidate["text"] and not is_login_wall_text(candidate["text"]):
                    scraped_post = candidate

        if embed_result:
            if not scraped_post:
                scraped_post = embed_result
            else:
                if len(embed_result["text"]) > len(scraped_post["text"]):
                    scraped_post["text"] = embed_result["text"]
                if len(embed_result["images"]) >= len(scraped_post["images"]):
                    scraped_post["images"] = embed_result["images"]

        if scraped_post and (scraped_post["text"] or scraped_post["images"]):
            print(f"Successfully extracted START_FROM post! ID: {scraped_post['id']} | Images: {len(scraped_post['images'])} | Text preview: {scraped_post['text'][:35]}...")
            return scraped_post
    except Exception as e:
        print(f"Warning scraping START_FROM post directly: {e}")
    finally:
        p.close()

    return embed_result


def scrape_recent_fb_posts(page_url, start_from_url=None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # device_scale_factor=2 (Retina HiDPI) forces Facebook to serve 2x/4x HD images in the DOM
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )

        if FB_COOKIES_JSON:
            try:
                context.add_cookies(prepare_playwright_cookies(FB_COOKIES_JSON))
                print("Loaded FB_COOKIES_JSON into browser context.")
            except Exception as e:
                print(f"Cookie load warning: {e}")

        start_post_obj = None
        if start_from_url:
            start_post_obj = scrape_direct_post_url(context, start_from_url)

        page = context.new_page()
        print(f"Navigating to timeline: {page_url}...")
        page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(5)

        resolved_page_url = page.url.split("?")[0]
        dismiss_login_popups(page)

        collected_posts = []
        seen_keys = set()

        for scroll_step in range(7):
            dismiss_login_popups(page)
            expand_all_see_more(page)

            articles = page.locator('div[role="article"]').all()
            print(f"Scroll step {scroll_step + 1}: {len(articles)} article(s) in DOM.")
            for article in articles:
                if len(collected_posts) >= MAX_POSTS_TO_CHECK:
                    break
                try:
                    raw_text = article.inner_text(timeout=1500)
                    first_lines = "\n".join(raw_text.splitlines()[:3])
                    if any(pin_word in first_lines for pin_word in ["Pinned post", "置頂貼文", "已置頂"]):
                        continue

                    post_data = parse_single_article(page, article, resolved_page_url)
                    if is_login_wall_text(post_data["text"]) and not post_data["images"] and not post_data["video_url"]:
                        continue
                    if not post_data["text"] and not post_data["images"] and not post_data["video_url"]:
                        continue

                    dedup_key = post_data["text_hash"] or post_data["id"]
                    if dedup_key in seen_keys or post_data["id"] in seen_keys:
                        continue

                    seen_keys.add(dedup_key)
                    seen_keys.add(post_data["id"])
                    collected_posts.append(post_data)
                    print(f"  [Timeline #{len(collected_posts)}] ID: {post_data['id']} | Images: {len(post_data['images'])} | Text: {post_data['text'][:30]}...")
                except Exception:
                    continue

            if len(collected_posts) >= MAX_POSTS_TO_CHECK:
                break
            page.mouse.wheel(0, 1100)
            page.evaluate("window.scrollBy(0, 1100)")
            time.sleep(2.0)

        browser.close()

    return collected_posts, start_post_obj


def send_to_discord(post, is_first=True):
    if not is_first:
        requests.post(TARGET_WEBHOOK, json={"content": "---", "flags": 4}, timeout=15)
        time.sleep(0.4)

    lines = []
    if post["text"] and not is_login_wall_text(post["text"]):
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
                "flags": 4  # 4 = SUPPRESS_EMBEDS
            }
            r = requests.post(TARGET_WEBHOOK, json=payload, timeout=20)
            r.raise_for_status()
            time.sleep(0.5)
        print(f"Sent text message for post {post['id']} to Discord.")

    images = post.get("images", [])
    if not images:
        return

    downloaded_files = []
    for idx, img_url in enumerate(images):
        try:
            img_resp = requests.get(img_url, timeout=20)
            if img_resp.status_code == 200 and len(img_resp.content) > 1500:
                content_type = img_resp.headers.get("Content-Type", "image/jpeg")
                ext = "png" if "png" in content_type else "jpg"
                downloaded_files.append((f"image_{idx + 1}.{ext}", img_resp.content, content_type))
                print(f"  Downloaded HD image #{idx + 1} ({len(img_resp.content) // 1024} KB)")
        except Exception as e:
            print(f"Warning: Failed to download image #{idx + 1}: {e}")

    if not downloaded_files:
        return

    batch_size = 10
    for batch_start in range(0, len(downloaded_files), batch_size):
        batch = downloaded_files[batch_start:batch_start + batch_size]
        files_payload = {
            f"file{i}": (filename, io.BytesIO(raw_bytes), mime)
            for i, (filename, raw_bytes, mime) in enumerate(batch)
        }
        r_img = requests.post(TARGET_WEBHOOK, files=files_payload, timeout=60)
        r_img.raise_for_status()
        print(f"Uploaded {len(batch)} HD image(s) in a single Discord message.")


if __name__ == "__main__":
    state_lines = load_state()
    start_from_url = None
    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    else:
        seen_ids = state_lines

    posts, start_post_obj = scrape_recent_fb_posts(FB_PAGE_URL, start_from_url)
    print(f"Collected {len(posts)} unique non-pinned posts from timeline.")

    posts_to_send = []

    if start_from_url:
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
            print(f"Matched START_FROM post on timeline at position #{matched_index + 1}!")
            posts_to_send = list(reversed(posts[:matched_index + 1]))
        elif start_post_obj and (start_post_obj["text"] or start_post_obj["images"]):
            print("Combining directly-scraped START_FROM post with timeline posts...")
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
        print(f"Dispatching {len(posts_to_send)} post(s) to Discord in chronological order...")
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
    else:
        print("No new posts since last check.")
