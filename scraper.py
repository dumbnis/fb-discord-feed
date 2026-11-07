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
            "",
            line,
            flags=re.IGNORECASE
        ).rstrip()
        line = re.sub(r"^燕雲十六聲\s*\d+\s*(?:小時|分鐘|天|週|小時前|分鐘前|天前)前?\s*", "", line).strip()
        stripped = line.strip()

        if stripped and is_login_wall_text(stripped):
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
    leaf_divs = []
    for div in container_copy.find_all("div", {"dir": "auto"}):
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
        raw_text = "".join(container_copy.strings)
        paragraphs = [line.strip() for line in raw_text.splitlines()]

    text = clean_extracted_lines(paragraphs)
    if is_login_wall_text(text):
        return ""
    return text


def scrape_via_embed_plugin(context, target_url):
    clean_url = target_url.split("?")[0].strip()
    embed_url = f"https://www.facebook.com/plugins/post.php?href={quote(clean_url, safe='')}&show_text=true&width=750"
    print(f"Scraping post via Embed Plugin: {clean_url}")
    p = context.new_page()
    try:
        p.goto(embed_url, wait_until="domcontentloaded", timeout=35000)
        time.sleep(2.5)

        soup = BeautifulSoup(p.content(), "html.parser")
        is_video = bool(
            "/reel/" in clean_url
            or "/videos/" in clean_url
            or soup.find("video")
            or soup.find("a", href=re.compile(r"/videos/|/reel/"))
        )
        video_url = clean_url if is_video else None
        image_urls = [] if is_video else extract_hd_images_from_container(soup)
        caption = extract_1to1_caption(soup)

        if not caption:
            try:
                r = requests.get(clean_url, headers=CRAWLER_HEADERS, timeout=15)
                if r.status_code == 200:
                    csoup = BeautifulSoup(r.text, "html.parser")
                    meta_desc = csoup.find("meta", {"property": "og:description"})
                    if meta_desc and meta_desc.get("content"):
                        caption = html.unescape(meta_desc["content"]).strip()
            except Exception:
                pass

        if caption or image_urls or video_url:
            norm_t = clean_alphanumeric(caption)
            return {
                "id": normalize_fb_url(clean_url),
                "text_hash": hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12] if norm_t else "",
                "norm_text": norm_t[:60],
                "url": clean_url,
                "text": caption,
                "images": image_urls,
                "video_url": video_url
            }
    except Exception as e:
        print(f"Embed plugin warning: {e}")
    finally:
        p.close()
    return None


def scrape_page_timeline_plugin(context, page_url):
    clean_page = page_url.split("?")[0].strip()
    plugin_url = (
        f"https://www.facebook.com/plugins/page.php?"
        f"href={quote(clean_page, safe='')}&tabs=timeline&width=500&height=1800&small_header=true&adapt_container_width=true"
    )
    print("Loading full chronological feed via Page Timeline Plugin...")
    p = context.new_page()
    collected = []
    seen_ids = set()

    try:
        p.goto(plugin_url, wait_until="domcontentloaded", timeout=45000)
        time.sleep(3.5)

        for _ in range(5):
            p.evaluate("""() => {
                const scrollables = document.querySelectorAll('div.uiScrollableAreaWrap, div._2p3a, body');
                for (const el of scrollables) {
                    el.scrollTop += 1200;
                }
                window.scrollBy(0, 1200);
            }""")
            time.sleep(1.5)

        soup = BeautifulSoup(p.content(), "html.parser")
        post_cards = soup.find_all("div", class_=re.compile(r"\buserContentWrapper\b|\b_1dwg\b"))
        print(f"Page Timeline Plugin returned {len(post_cards)} post card(s).")

        for card in post_cards:
            if len(collected) >= MAX_POSTS_TO_CHECK:
                break

            card_top_text = card.get_text(" ", strip=True)[:80]
            if any(pin in card_top_text for pin in ["Pinned Post", "置頂貼文", "已置頂"]):
                continue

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

            post_id = normalize_fb_url(post_url) if post_url else None
            if post_id and post_id in seen_ids:
                continue

            is_video = bool(
                (post_url and ("/videos/" in post_url or "/reel/" in post_url))
                or card.find("video")
                or card.find("a", href=re.compile(r"/videos/|/reel/"))
            )
            video_url = None
            if is_video:
                video_url = post_url
                for a in card.find_all("a", href=True):
                    if "/videos/" in a["href"] or "/reel/" in a["href"]:
                        vh = html.unescape(a["href"]).split("?")[0]
                        video_url = f"https://www.facebook.com{vh}" if vh.startswith("/") else vh
                        post_id = normalize_fb_url(video_url) or post_id
                        break

            image_urls = [] if is_video else extract_hd_images_from_container(card)
            caption = extract_1to1_caption(card)

            if not caption and not image_urls and not video_url:
                continue

            norm_t = clean_alphanumeric(caption)
            text_hash = hashlib.sha256(norm_t[:80].encode("utf-8")).hexdigest()[:12] if norm_t else ""
            if not post_id:
                post_id = text_hash or hashlib.sha256(str(time.time()).encode("utf-8")).hexdigest()[:16]

            if post_id in seen_ids or (text_hash and text_hash in seen_ids):
                continue

            seen_ids.add(post_id)
            if text_hash:
                seen_ids.add(text_hash)

            collected.append({
                "id": post_id,
                "text_hash": text_hash,
                "norm_text": norm_t[:60],
                "url": post_url or clean_page,
                "text": caption,
                "images": image_urls,
                "video_url": video_url
            })
            print(f"  [Timeline #{len(collected)}] ID: {post_id} | HD Images: {len(image_urls)} | Video: {bool(video_url)} | Text: {caption[:30]}...")

    except Exception as e:
        print(f"Page Timeline Plugin note: {e}")
    finally:
        p.close()

    return collected


def scrape_recent_fb_posts(page_url, start_from_url=None):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )

        start_post_obj = None
        if start_from_url:
            start_post_obj = scrape_via_embed_plugin(context, start_from_url)

        collected_posts = scrape_page_timeline_plugin(context, page_url)
        
        # Keep context alive for tab image extraction during dispatch
        browser_ctx = context
        
    return collected_posts, start_post_obj


def post_to_discord_with_retry(url, json_payload=None, files_payload=None, timeout=30):
    for attempt in range(4):
        if files_payload is not None:
            for _, file_tuple in files_payload.items():
                file_tuple[1].seek(0)
            r = requests.post(url, files=files_payload, timeout=timeout)
        else:
            r = requests.post(url, json=json_payload, timeout=timeout)

        if r.status_code == 429:
            retry_after = 2.5
            try:
                retry_after = float(r.json().get("retry_after", 2.5)) + 0.5
            except Exception:
                pass
            time.sleep(retry_after)
            continue

        r.raise_for_status()
        return r
    raise RuntimeError("Failed to send message to Discord after multiple retries.")


def split_text_safely(text, max_len=1900):
    if len(text) <= max_len:
        return [text]
    chunks = []
    current = []
    current_len = 0
    for line in text.splitlines():
        if len(line) > max_len:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i:i + max_len])
        elif current_len + len(line) + 1 > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def send_to_discord(context, post, is_first=True):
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
            post_to_discord_with_retry(
                TARGET_WEBHOOK,
                json_payload={"content": chunk, "flags": 4},
                timeout=20
            )
            time.sleep(0.5)
        print(f"Sent text message for post {post['id']} to Discord.")

    images = post.get("images", [])
    if not images:
        return

    # Use the new tab-opening method to resolve master resolution in browser tabs
    downloaded_files = extract_hd_images_via_tab(context, images)

    if not downloaded_files:
        return

    MAX_BATCH_BYTES = int(7.5 * 1024 * 1024)
    batches = []
    current_batch = []
    current_bytes = 0

    for item in downloaded_files:
        item_size = len(item[1])
        if current_batch and (len(current_batch) >= 10 or current_bytes + item_size > MAX_BATCH_BYTES):
            batches.append(current_batch)
            current_batch = [item]
            current_bytes = item_size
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
        print(f"Uploaded {len(batch)} HD tab-resolved image(s) in a single Discord message.")
        time.sleep(0.8)


if __name__ == "__main__":
    state_lines = load_state()
    start_from_url = None
    if len(state_lines) == 1 and state_lines[0].startswith("START_FROM:"):
        start_from_url = state_lines[0].replace("START_FROM:", "", 1).strip()
        seen_ids = []
    else:
        seen_ids = state_lines

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 1080},
            device_scale_factor=2,
            locale="zh-TW"
        )

        start_post_obj = None
        if start_from_url:
            start_post_obj = scrape_via_embed_plugin(context, start_from_url)

        posts = scrape_page_timeline_plugin(context, FB_PAGE_URL)
        print(f"Collected {len(posts)} unique non-pinned posts from timeline.")

        posts_to_send = []

        if start_from_url:
            matched_index = None
            if start_post_obj:
                for idx, p_item in enumerate(posts):
                    if is_same_post(p_item, start_post_obj):
                        matched_index = idx
                        break

            if matched_index is not None:
                print(f"Matched START_FROM post on timeline at position #{matched_index + 1}! Sending all {matched_index + 1} posts in chronological order.")
                posts_to_send = list(reversed(posts[:matched_index + 1]))
                if start_post_obj and len(start_post_obj["images"]) >= len(posts_to_send[0]["images"]):
                    posts_to_send[0] = start_post_obj
            elif start_post_obj and (start_post_obj["text"] or start_post_obj["images"]):
                print("Combining directly-scraped START_FROM post with timeline posts...")
                remaining = [p_item for p_item in reversed(posts) if not is_same_post(p_item, start_post_obj)]
                posts_to_send = [start_post_obj] + remaining
            else:
                posts_to_send = list(reversed(posts))
        elif not seen_ids:
            posts_to_send = [posts[0]] if posts else []
        else:
            for p_item in posts:
                if p_item["id"] in seen_ids or (p_item["text_hash"] and p_item["text_hash"] in seen_ids):
                    break
                posts_to_send.append(p_item)
            posts_to_send.reverse()

        if posts_to_send:
            print(f"Dispatching {len(posts_to_send)} post(s) to Discord in chronological order...")
            for idx, p_item in enumerate(posts_to_send):
                send_to_discord(context, p_item, is_first=(idx == 0))
                time.sleep(2)

            if start_post_obj:
                seen_ids.append(start_post_obj["id"])
                if start_post_obj["text_hash"]:
                    seen_ids.append(start_post_obj["text_hash"])
            for p_item in reversed(posts):
                seen_ids.append(p_item["id"])
                if p_item["text_hash"]:
                    seen_ids.append(p_item["text_hash"])
            save_state(seen_ids)
        else:
            print("No new posts since last check.")

        browser.close()
