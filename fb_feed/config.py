"""Configuration and shared constants for fb-discord-feed."""

from dataclasses import dataclass
import os
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse


CRAWLER_HEADERS = {
    "User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/134.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8",
}

BROWSER_NAV_HEADERS = {
    **BROWSER_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
}

LOGIN_WALL_SIGNATURES = (
    "探索你喜愛的事物",
    "建立新帳號",
    "電子郵件地址或手機號碼",
    "忘記密碼？",
    "登入或註冊即可查看",
    "log in or sign up to view",
    "create new account",
    "meta pay",
)

TRANSIENT_ERROR_SIGNATURES = (
    "此頁面目前無法顯示",
    "這可能是技術錯誤所導致",
    "this page isn't available right now",
    "this may be because of a technical error",
    "something went wrong",
    "發生錯誤",
)

UI_STOP_PHRASES = {
    "顯示較少", "see less", "查看更多", "see more", "顯示更多",
    "很抱歉，播放此影片時發生問題。", "sorry, we're having trouble playing this video.",
    "瞭解詳情", "learn more", "所有心情：", "all reactions:",
    "讚", "like", "留言", "comment", "分享", "share", "發送", "send",
    "最相關", "most relevant", "撰寫公開留言⋯⋯", "write a public comment...",
}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    fb_page_url: str = ""
    discord_webhook_url: str = ""
    discord_thread_id: str = ""
    state_file: str = "last_post_id.txt"
    state_max_entries: int = 120
    lookback_hours: int = 24
    max_posts: int = 10
    scrape_retries: int = 2
    video_embed_domain: str = "facebed.com"
    debug: bool = False
    dry_run: bool = False
    debug_dir: str = "debug_artifacts"
    playwright_channel: str = "chromium"
    heartbeat_url: str = ""
    error_webhook_url: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            fb_page_url=os.environ.get("FB_PAGE_URL", "").strip(),
            discord_webhook_url=os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
            discord_thread_id=os.environ.get("DISCORD_THREAD_ID", "").strip(),
            state_file=os.environ.get("STATE_FILE", "last_post_id.txt").strip() or "last_post_id.txt",
            state_max_entries=max(40, _env_int("STATE_MAX_ENTRIES", 120)),
            lookback_hours=max(1, _env_int("LOOKBACK_HOURS", 24)),
            max_posts=max(1, _env_int("MAX_POSTS_TO_CHECK", 10)),
            scrape_retries=max(1, _env_int("SCRAPE_RETRIES", 2)),
            video_embed_domain=os.environ.get("VIDEO_EMBED_DOMAIN", "facebed.com").strip(),
            debug=_env_bool("DEBUG", False),
            dry_run=_env_bool("DRY_RUN", False),
            debug_dir=os.environ.get("DEBUG_DIR", "debug_artifacts").strip() or "debug_artifacts",
            playwright_channel=os.environ.get("PLAYWRIGHT_CHANNEL", "chromium").strip(),
            heartbeat_url=os.environ.get("HEARTBEAT_URL", "").strip(),
            error_webhook_url=os.environ.get("ERROR_WEBHOOK_URL", "").strip(),
        )

    @property
    def lookback_seconds(self) -> int:
        return self.lookback_hours * 3600

    @property
    def target_webhook(self) -> str:
        if not self.discord_webhook_url:
            return ""
        if not self.discord_thread_id:
            return self.discord_webhook_url
        parsed = urlparse(self.discord_webhook_url)
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        query["thread_id"] = self.discord_thread_id
        return urlunparse(parsed._replace(query=urlencode(query)))
