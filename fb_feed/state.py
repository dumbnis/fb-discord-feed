"""Persistent seen-post state and post deduplication helpers."""

import hashlib
import html
import os
import re
import tempfile
from typing import Dict, Iterable, List, Optional, Set
from urllib.parse import unquote


def load_state(state_file: str) -> List[str]:
    if not os.path.exists(state_file):
        return []
    with open(state_file, "r", encoding="utf-8") as f:
        lines = [line.strip() for line in f.read().splitlines() if line.strip()]
    return [] if lines == ["none"] else lines


def save_state(state_file: str, seen_ids: Iterable[str], max_entries: int = 120) -> List[str]:
    """Atomically writes deduplicated seen post IDs/hashes to disk."""
    unique_ids = list(dict.fromkeys(x.strip() for x in seen_ids if x and x.strip()))
    trimmed = unique_ids[-max_entries:]

    parent = os.path.dirname(os.path.abspath(state_file))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".state_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(trimmed) + "\n")
        os.replace(tmp_path, state_file)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    return trimmed


def normalize_fb_url(url: str) -> str:
    if not url:
        return ""
    url = unquote(html.unescape(url)).strip()
    for pat in (
        r"(pfbid[A-Za-z0-9]+)",
        r"/reel/(\d+)",
        r"/videos/(\d+)",
        r"[?&]v=(\d+)",
        r"story_fbid=([A-Za-z0-9]+)",
        r"/posts/([A-Za-z0-9]+)",
        r"fbid=(\d+)",
    ):
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return url.split("?")[0].rstrip("/")


def clean_alphanumeric(text: str) -> str:
    return re.sub(r"[\W_]+", "", text or "", flags=re.UNICODE)


def compute_text_hash(text: str) -> str:
    norm = clean_alphanumeric(text)
    return hashlib.sha256(norm[:80].encode("utf-8")).hexdigest()[:12] if norm else ""


def is_same_post(p1: Optional[Dict], p2: Optional[Dict]) -> bool:
    if not p1 or not p2:
        return False
    if p1.get("id") and p2.get("id") and p1["id"] == p2["id"]:
        return True
    if p1.get("text_hash") and p2.get("text_hash") and p1["text_hash"] == p2["text_hash"]:
        return True
    n1, n2 = p1.get("norm_text", ""), p2.get("norm_text", "")
    return len(n1) >= 20 and len(n2) >= 20 and (n1[:25] in n2 or n2[:25] in n1)


def is_seen_post(post: Dict, seen_set: Set[str]) -> bool:
    return bool(
        (post.get("id") and post["id"] in seen_set)
        or (post.get("text_hash") and post["text_hash"] in seen_set)
    )
