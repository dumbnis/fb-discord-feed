"""Discord webhook dispatching with safe chunking, HD image batching, retries, and dry-run support."""

import io
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import requests

from .config import Settings
from .logging_utils import mask_secret_url
from .media import download_best_hd_image, resolve_post_hd_images
from .parser import is_login_wall_text

log = logging.getLogger("fb_feed.discord")

# Safely under Discord's 10 MB standard webhook attachment limit
MAX_BATCH_BYTES = 8 * 1024 * 1024
MAX_BATCH_FILES = 10


def split_text_safely(text: str, max_len: int = 1900) -> List[str]:
    if len(text) <= max_len:
        return [text]
    chunks: List[str] = []
    current: List[str] = []
    current_len = 0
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


def batch_files_for_discord(
    downloaded_files: List[Tuple[str, bytes, str]],
    max_batch_bytes: int = MAX_BATCH_BYTES,
    max_batch_files: int = MAX_BATCH_FILES,
) -> List[List[Tuple[str, bytes, str]]]:
    batches: List[List[Tuple[str, bytes, str]]] = []
    current_batch: List[Tuple[str, bytes, str]] = []
    current_bytes = 0

    for item in downloaded_files:
        item_size = len(item[1])
        if current_batch and (len(current_batch) >= max_batch_files or current_bytes + item_size > max_batch_bytes):
            batches.append(current_batch)
            current_batch, current_bytes = [item], item_size
        else:
            current_batch.append(item)
            current_bytes += item_size
    if current_batch:
        batches.append(current_batch)
    return batches


def post_to_discord_with_retry(
    url: str,
    json_payload: Optional[Dict[str, Any]] = None,
    files_payload: Optional[Dict[str, Tuple[str, io.BytesIO, str]]] = None,
    timeout: int = 30,
) -> requests.Response:
    if not url:
        raise ValueError("DISCORD_WEBHOOK_URL is not configured.")

    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            if files_payload is not None:
                for _, file_tuple in files_payload.items():
                    file_tuple[1].seek(0)
                r = requests.post(url, files=files_payload, timeout=timeout)
            else:
                r = requests.post(url, json=json_payload, timeout=timeout)

            if r.status_code == 429:
                try:
                    retry_after = float(r.json().get("retry_after", 2.5)) + 0.5
                except Exception:
                    retry_after = 3.0
                log.warning("Discord rate limited (429); sleeping %.1fs", retry_after)
                time.sleep(retry_after)
                continue

            if r.status_code >= 500 and attempt < 3:
                wait_s = 1.5 * (attempt + 1)
                log.warning("Discord HTTP %d; retrying in %.1fs", r.status_code, wait_s)
                time.sleep(wait_s)
                continue

            if r.status_code >= 400:
                log.error(
                    "Discord webhook rejected request (%d) to %s: %s",
                    r.status_code,
                    mask_secret_url(url),
                    r.text[:300],
                )
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last_err = e
            if attempt < 3 and not (isinstance(e, requests.HTTPError) and e.response is not None and 400 <= e.response.status_code < 500):
                wait_s = 1.5 * (attempt + 1)
                log.warning("Discord network error (%s); retrying in %.1fs", e, wait_s)
                time.sleep(wait_s)
                continue
            raise

    raise RuntimeError(f"Failed to send message to Discord after retries: {last_err}")


def build_video_embed_url(video_url: str, embed_domain: str = "facebed.com") -> str:
    """Rewrites a Facebook video/Reel URL to an inline Discord-playable embed proxy URL (no downloading)."""
    if not video_url:
        return ""
    domain = (embed_domain or "").strip().strip("/")
    if not domain:
        return ""
    domain = domain.removeprefix("https://").removeprefix("http://")
    cleaned = video_url.strip()
    rewritten = re.sub(
        r"^https?://(?:www\.|m\.|mbasic\.|web\.)?facebook\.com/",
        f"https://{domain}/",
        cleaned,
        count=1,
        flags=re.IGNORECASE,
    )
    return rewritten if rewritten != cleaned else ""


def send_post_to_discord(post: Dict[str, Any], settings: Settings, is_first: bool = True) -> None:
    target = settings.target_webhook

    if not is_first:
        if settings.dry_run:
            log.info("[DRY RUN] Would send separator '---'")
        else:
            post_to_discord_with_retry(target, json_payload={"content": "---", "flags": 4}, timeout=15)
            time.sleep(0.5)

    lines: List[str] = []
    if post.get("text") and not is_login_wall_text(post["text"]):
        lines.append(post["text"])

    if post.get("video_url"):
        lines.append(f"🎥 **Watch Video:** <{post['video_url']}>")
    elif post.get("url"):
        lines.append(f"🔗 **Post Link:** <{post['url']}>")

    full_text = "\n\n".join(lines).strip()
    if full_text:
        chunks = split_text_safely(full_text, max_len=1900)
        if settings.dry_run:
            log.info("[DRY RUN] Would send %d text chunk(s) for post %s (%d chars)", len(chunks), post["id"], len(full_text))
        else:
            for chunk in chunks:
                post_to_discord_with_retry(target, json_payload={"content": chunk, "flags": 4}, timeout=20)
                time.sleep(0.5)
            log.info("Sent text message for post %s to Discord.", post["id"])

    if post.get("video_url"):
        embed_url = build_video_embed_url(post["video_url"], settings.video_embed_domain)
        if embed_url:
            if settings.dry_run:
                log.info("[DRY RUN] Would send inline Discord video embed: %s", embed_url)
            else:
                # Omit flags=4 and angle brackets so Discord renders the inline playable video player
                post_to_discord_with_retry(target, json_payload={"content": embed_url}, timeout=20)
                log.info("Sent inline Discord video embed for post %s (%s).", post["id"], settings.video_embed_domain)
                time.sleep(0.5)
        return

    images = resolve_post_hd_images(post)
    if not images:
        return

    downloaded_files: List[Tuple[str, bytes, str]] = []
    for idx, img_candidate in enumerate(images):
        try:
            result = download_best_hd_image(img_candidate)
            if result:
                raw_bytes, content_type, w, h, source = result
                ext = "png" if "png" in content_type else ("webp" if "webp" in content_type else "jpg")
                dims = f"{w}x{h}" if (w and h) else "unknown"
                downloaded_files.append((f"image_{idx + 1}.{ext}", raw_bytes, content_type))
                log.info(
                    "  Downloaded HD image #%d: %s %s (%d KB) [%s]",
                    idx + 1,
                    dims,
                    ext.upper(),
                    len(raw_bytes) // 1024,
                    source,
                )
            else:
                log.warning("  Skipped image #%d: could not fetch valid image", idx + 1)
        except Exception as e:
            log.warning("  Failed to download image #%d: %s", idx + 1, e)

    if not downloaded_files:
        return

    batches = batch_files_for_discord(downloaded_files)
    if settings.dry_run:
        log.info(
            "[DRY RUN] Would upload %d HD image(s) across %d Discord batch(es) for post %s",
            len(downloaded_files),
            len(batches),
            post["id"],
        )
        return

    for batch in batches:
        files_payload = {
            f"file{i}": (filename, io.BytesIO(raw_bytes), mime)
            for i, (filename, raw_bytes, mime) in enumerate(batch)
        }
        post_to_discord_with_retry(target, files_payload=files_payload, timeout=60)
        log.info("Uploaded %d HD image(s) in a single Discord message.", len(batch))
        time.sleep(0.8)


def send_error_alert(settings: Settings, message: str) -> None:
    """Optionally notifies an error webhook if ERROR_WEBHOOK_URL is configured."""
    if not settings.error_webhook_url or settings.dry_run:
        return
    try:
        post_to_discord_with_retry(
            settings.error_webhook_url,
            json_payload={"content": f"⚠️ **fb-discord-feed alert:** {message[:1800]}", "flags": 4},
            timeout=15,
        )
    except Exception as e:
        log.warning("Failed to send error alert webhook: %s", e)


def ping_heartbeat(settings: Settings) -> None:
    """Optionally pings an external dead-man's-switch / uptime URL on successful run completion."""
    if not settings.heartbeat_url or settings.dry_run:
        return
    try:
        r = requests.get(settings.heartbeat_url, timeout=10)
        log.info("Pinged heartbeat monitor (HTTP %d)", r.status_code)
    except Exception as e:
        log.warning("Heartbeat ping failed: %s", e)
