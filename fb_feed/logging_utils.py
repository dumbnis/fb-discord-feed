"""Structured UTC logging and debug artifact capture utilities."""

import json
import logging
import os
import re
import time
from typing import Any, Dict, Optional


class _UTCFormatter(logging.Formatter):
    converter = time.gmtime


def setup_logging(debug: bool = False) -> logging.Logger:
    level = logging.DEBUG if debug else logging.INFO
    root = logging.getLogger("fb_feed")
    root.setLevel(level)
    root.propagate = False

    if not root.handlers:
        handler = logging.StreamHandler()
        formatter = _UTCFormatter(
            fmt="%(asctime)sZ [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)
    else:
        for h in root.handlers:
            h.setLevel(level)

    return root


def mask_secret_url(url: str) -> str:
    """Masks Discord webhook tokens and sensitive query values before logging."""
    if not url:
        return ""
    masked = re.sub(r"(/api/webhooks/\d+/)[^/?]+", r"\1***", url)
    return masked


def save_debug_json(debug_dir: str, filename: str, payload: Dict[str, Any]) -> Optional[str]:
    try:
        os.makedirs(debug_dir, exist_ok=True)
        path = os.path.join(debug_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return path
    except Exception:
        return None


def save_page_diagnostics(
    page: Any,
    debug_dir: str,
    label: str,
    extra: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Saves a diagnostic JSON report and screenshot for a Playwright page."""
    log = logging.getLogger("fb_feed.diagnostics")
    try:
        os.makedirs(debug_dir, exist_ok=True)
        safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "page"
        ts = int(time.time())

        body_preview = ""
        title = ""
        url = ""
        try:
            url = page.url
            title = page.title()
            body_preview = (page.inner_text("body") or "")[:1500]
        except Exception:
            pass

        screenshot_path = os.path.join(debug_dir, f"{safe_label}_{ts}.png")
        try:
            page.screenshot(path=screenshot_path, full_page=False, timeout=8000)
        except Exception:
            screenshot_path = ""

        report = {
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "label": label,
            "url": url,
            "title": title,
            "body_preview": body_preview,
            "screenshot": os.path.basename(screenshot_path) if screenshot_path else None,
            **(extra or {}),
        }
        json_path = save_debug_json(debug_dir, f"{safe_label}_{ts}.json", report)
        log.info("Saved debug diagnostics to %s", json_path)
        return json_path
    except Exception as e:
        log.debug("Failed to save page diagnostics: %s", e)
        return None
