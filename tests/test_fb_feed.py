"""Unit tests for fb_feed modules and scraper CLI selection logic."""

import os
import tempfile
import unittest
from unittest.mock import patch
from bs4 import BeautifulSoup

import scraper
from fb_feed.config import Settings
from fb_feed.discord import batch_files_for_discord, split_text_safely
from fb_feed.media import (
    download_best_hd_image,
    extract_media_id_from_url,
    is_valid_post_image,
    make_image_candidate,
    parse_image_dimensions,
    resolve_post_hd_images,
)
from fb_feed.parser import (
    build_post_obj,
    clean_extracted_lines,
    extract_post_timestamp,
    extract_posts_from_relay_json_strings,
    is_nested_comment_article,
    is_transient_error_text,
)
from fb_feed.state import is_same_post, is_seen_post, load_state, normalize_fb_url, save_state


class TestConfig(unittest.TestCase):
    def test_target_webhook_appends_thread_id_safely(self):
        s = Settings(discord_webhook_url="https://discord.com/api/webhooks/1/abc", discord_thread_id="999")
        self.assertEqual(s.target_webhook, "https://discord.com/api/webhooks/1/abc?thread_id=999")

        s2 = Settings(discord_webhook_url="https://discord.com/api/webhooks/1/abc?wait=true", discord_thread_id="999")
        self.assertIn("wait=true", s2.target_webhook)
        self.assertIn("thread_id=999", s2.target_webhook)


class TestState(unittest.TestCase):
    def test_atomic_save_and_load_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.txt")
            save_state(path, ["a", "b", "a", "", "c"], max_entries=2)
            self.assertEqual(load_state(path), ["b", "c"])

    def test_normalize_fb_url(self):
        self.assertEqual(normalize_fb_url("https://www.facebook.com/Page/posts/pfbid02ABC123?foo=1"), "pfbid02ABC123")
        self.assertEqual(normalize_fb_url("https://www.facebook.com/reel/1723376502489640/"), "1723376502489640")
        self.assertEqual(normalize_fb_url("https://www.facebook.com/Page/videos/123456789/"), "123456789")

    def test_post_matching_and_seen(self):
        p1 = build_post_obj("https://www.facebook.com/Page/posts/pfbid1", "Hello world test caption", [])
        p2 = build_post_obj("https://www.facebook.com/Page/posts/pfbid1", "Different text", [])
        self.assertTrue(is_same_post(p1, p2))
        self.assertTrue(is_seen_post(p1, {"pfbid1"}))
        self.assertTrue(is_seen_post(p1, {p1["text_hash"]}))
        self.assertFalse(is_seen_post(p1, {"other"}))


class TestParser(unittest.TestCase):
    def test_transient_error_detection(self):
        self.assertTrue(is_transient_error_text("此頁面目前無法顯示 這可能是技術錯誤所導致"))
        self.assertTrue(is_transient_error_text("This page isn't available right now"))
        self.assertFalse(is_transient_error_text("Normal Facebook post caption"))

    def test_nested_comment_article_detection(self):
        html_doc = """
        <div role="article" id="post">
          <div>Post content</div>
          <div role="article" id="comment">User comment</div>
        </div>
        """
        soup = BeautifulSoup(html_doc, "html.parser")
        self.assertFalse(is_nested_comment_article(soup.find(id="post")))
        self.assertTrue(is_nested_comment_article(soup.find(id="comment")))

    def test_timestamp_extraction(self):
        now = 1_800_000_000
        soup = BeautifulSoup("<div><span>燕雲十六聲 3小時 · 分享對象：所有人</span></div>", "html.parser")
        self.assertEqual(extract_post_timestamp(soup, now), now - 3 * 3600)

        soup_utime = BeautifulSoup('<div><abbr data-utime="1797681642">now</abbr></div>', "html.parser")
        self.assertEqual(extract_post_timestamp(soup_utime, now), 1797681642)

    def test_clean_extracted_lines_generic_page_name(self):
        lines = ["MyGamePage 2小時前 Hello world... See more", "All reactions:", "123"]
        self.assertEqual(clean_extracted_lines(lines, page_name="MyGamePage"), "Hello world")

    def test_extract_posts_from_relay_json_strings(self):
        blob = """
        {
          "data": {
            "node": {
              "__typename": "Story",
              "wwwURL": "https://www.facebook.com/Page/posts/pfbid02TestStory",
              "creation_time": 1797681642,
              "message": {"text": "Full untruncated caption from Relay JSON"},
              "attachments": [{
                "styles": {
                  "attachment": {
                    "media": {
                      "__typename": "Photo",
                      "id": "122225966534909999",
                      "viewer_image": {
                        "uri": "https://scontent.xx.fbcdn.net/v/t39/1_2_3_n.jpg",
                        "width": 1080,
                        "height": 1350
                      }
                    }
                  }
                }
              }]
            }
          }
        }
        """
        posts = extract_posts_from_relay_json_strings([blob], "https://www.facebook.com/Page")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["id"], "pfbid02TestStory")
        self.assertEqual(posts[0]["timestamp"], 1797681642)
        self.assertEqual(posts[0]["text"], "Full untruncated caption from Relay JSON")
        self.assertEqual(len(posts[0]["images"]), 1)
        self.assertEqual(posts[0]["images"][0]["media_id"], "122225966534909999")


class TestMedia(unittest.TestCase):
    def test_media_id_and_validation(self):
        self.assertEqual(
            extract_media_id_from_url("https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=122225966534909999"),
            "122225966534909999",
        )
        self.assertEqual(
            extract_media_id_from_url("https://www.facebook.com/photo/?set=pcb.999&fbid=123456789"),
            "123456789",
        )
        self.assertEqual(
            extract_media_id_from_url("https://www.facebook.com/Page/photos/pcb.111/987654321/"),
            "987654321",
        )
        self.assertTrue(is_valid_post_image("https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=123"))
        self.assertFalse(is_valid_post_image("https://lookaside.fbsbx.com/lookaside/crawler/media/"))
        self.assertFalse(is_valid_post_image("https://scontent.xx.fbcdn.net/v/t39/x.jpg?stp=cp0_dst-jpg_p40x40"))

    def test_parse_image_dimensions_png(self):
        png_hdr = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + (2048).to_bytes(4, "big") + (1152).to_bytes(4, "big") + b"\x00" * 10
        self.assertEqual(parse_image_dimensions(png_hdr), (2048, 1152))

    def test_download_best_hd_image_selection(self):
        cand = {
            "media_id": "12345",
            "lookaside_url": "https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=12345",
            "cdn_url": "https://scontent.xx.fbcdn.net/v/t39/x.png?stp=dst-png",
            "cdn_width": 1200,
            "cdn_height": 462,
        }
        # PNG CDN beats same-pixel JPEG lookaside
        with patch("fb_feed.media.fetch_image_bytes", side_effect=[
            (b"a" * 200000, "image/jpeg", 1200, 462),
            (b"b" * 800000, "image/png", 1200, 462),
        ]):
            res = download_best_hd_image(cand)
            self.assertIsNotNone(res)
            self.assertEqual(res[4], "cdn")
            self.assertEqual(res[1], "image/png")

        # Fallback to CDN when lookaside fails
        with patch("fb_feed.media.fetch_image_bytes", side_effect=[
            None,
            (b"c" * 150000, "image/jpeg", 1080, 1350),
        ]):
            res2 = download_best_hd_image(cand)
            self.assertIsNotNone(res2)
            self.assertEqual(res2[4], "cdn")

    def test_resolve_single_image_no_duplicate(self):
        post = build_post_obj(
            "https://www.facebook.com/Page/posts/pfbid123",
            "hello",
            [make_image_candidate("https://scontent.xx.fbcdn.net/v/t39/1_2_3_n.jpg")],
        )
        with patch("fb_feed.media.fetch_post_relay_hd_images", return_value=[]), \
             patch("fb_feed.media.fetch_og_hd_images", return_value=["https://lookaside.fbsbx.com/lookaside/crawler/media/?media_id=777"]):
            resolved = resolve_post_hd_images(post)
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0]["media_id"], "777")
            self.assertEqual(resolved[0]["cdn_url"], "https://scontent.xx.fbcdn.net/v/t39/1_2_3_n.jpg")


class TestDiscordAndSelection(unittest.TestCase):
    def test_split_text_safely(self):
        text = "\n".join([f"line {i} " + ("x" * 100) for i in range(30)])
        chunks = split_text_safely(text, max_len=500)
        self.assertTrue(len(chunks) > 1)
        self.assertTrue(all(len(c) <= 500 for c in chunks))

    def test_batch_files_respects_8mb_and_10_files(self):
        files = [(f"img_{i}.jpg", b"x" * (3 * 1024 * 1024), "image/jpeg") for i in range(4)]
        batches = batch_files_for_discord(files, max_batch_bytes=8 * 1024 * 1024, max_batch_files=10)
        self.assertEqual([len(b) for b in batches], [2, 2])

    def test_select_posts_to_send_chronological(self):
        now = 1_800_000_000
        posts = [
            build_post_obj("https://www.facebook.com/Page/posts/pfbidNew", "new", [], timestamp=now - 100),
            build_post_obj("https://www.facebook.com/Page/posts/pfbidMid", "mid", [], timestamp=now - 500),
            build_post_obj("https://www.facebook.com/Page/posts/pfbidOld", "old", [], timestamp=now - 200000),
        ]
        selected = scraper.select_posts_to_send(posts, seen_ids=[], now_ts=now, lookback_seconds=86400)
        self.assertEqual([p["id"] for p in selected], ["pfbidMid", "pfbidNew"])

    def test_build_video_embed_url(self):
        from fb_feed.discord import build_video_embed_url

        self.assertEqual(
            build_video_embed_url("https://www.facebook.com/reel/1723376502489640/"),
            "https://facebed.com/reel/1723376502489640/",
        )
        self.assertEqual(
            build_video_embed_url("https://m.facebook.com/Page/videos/1583474983615090/"),
            "https://facebed.com/Page/videos/1583474983615090/",
        )
        self.assertEqual(build_video_embed_url("https://www.facebook.com/reel/123/", embed_domain=""), "")
        self.assertEqual(build_video_embed_url("https://example.com/video.mp4"), "")

    def test_send_video_post_embeds_inline_without_downloading(self):
        from fb_feed.discord import send_post_to_discord

        post = build_post_obj(
            "https://www.facebook.com/reel/1723376502489640/",
            "New mount trailer",
            [],
            video_url="https://www.facebook.com/reel/1723376502489640/",
        )
        settings = Settings(discord_webhook_url="https://discord.com/api/webhooks/1/abc", video_embed_domain="facebed.com")
        sent_payloads = []

        def fake_post(url, json_payload=None, files_payload=None, timeout=30):
            sent_payloads.append((json_payload, files_payload))

        with patch("fb_feed.discord.post_to_discord_with_retry", side_effect=fake_post), \
             patch("fb_feed.discord.time.sleep"):
            send_post_to_discord(post, settings, is_first=True)

        self.assertEqual(len(sent_payloads), 2)
        # First message: caption + masked original link with flags=4 (suppress random text link previews)
        self.assertEqual(sent_payloads[0][0]["flags"], 4)
        self.assertIn("<https://www.facebook.com/reel/1723376502489640/>", sent_payloads[0][0]["content"])
        self.assertIsNone(sent_payloads[0][1])
        # Second message: facebed.com URL with NO flags=4 and NO files uploaded -> inline Discord player
        self.assertEqual(sent_payloads[1][0], {"content": "https://facebed.com/reel/1723376502489640/"})
        self.assertIsNone(sent_payloads[1][1])

    def test_canonical_url_short_circuits_without_http(self):
        from fb_feed.facebook import resolve_canonical_page_url

        with patch("fb_feed.facebook.requests.get") as mock_get:
            res = resolve_canonical_page_url("https://www.facebook.com/WhereWindsMeetHMT/?ref=1")
            self.assertEqual(res, "https://www.facebook.com/WhereWindsMeetHMT")
            mock_get.assert_not_called()

    def test_extract_videos_from_videos_tab_html(self):
        from fb_feed.parser import extract_videos_from_videos_tab_html

        html_doc = """
        <html><body>
        <script type="application/json">
        {"latest_videos": {"edges": [
          {"node": {
            "id": "2288614098369645",
            "publish_time": 1797688832,
            "canonical_uri_with_fallback": "https://www.facebook.com/reel/2288614098369645/",
            "creation_story": {"message": {"text": "New expansion trailer"}}
          }},
          {"node": {
            "id": "1723376502489640",
            "publish_time": 1797681636,
            "canonical_uri_with_fallback": "https://www.facebook.com/Page/videos/slug/1723376502489640/",
            "savable_title": {"text": "Earlier mount video"}
          }}
        ]}}
        </script>
        </body></html>
        """
        vids = extract_videos_from_videos_tab_html(html_doc, "https://www.facebook.com/Page")
        self.assertEqual(len(vids), 2)
        self.assertEqual(vids[0]["id"], "2288614098369645")
        self.assertEqual(vids[0]["timestamp"], 1797688832)
        self.assertEqual(vids[0]["text"], "New expansion trailer")
        self.assertEqual(vids[0]["video_url"], "https://www.facebook.com/reel/2288614098369645/")
        self.assertEqual(vids[1]["id"], "1723376502489640")
        self.assertEqual(vids[1]["video_url"], "https://www.facebook.com/Page/videos/1723376502489640/")
        self.assertEqual(normalize_fb_url("https://www.facebook.com/watch/?v=2288614098369645"), "2288614098369645")


if __name__ == "__main__":
    unittest.main()
