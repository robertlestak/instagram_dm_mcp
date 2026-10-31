import base64
import io
import time
from pathlib import Path

import pytest
from instagrapi.exceptions import ChallengeRequired, LoginRequired, PleaseWaitFewMinutes
from PIL import Image
from pillow_heif import from_pillow

import mcp_server
import rate_limiter


def _image_bytes(fmt, size=(800, 800), color=(200, 30, 30)):
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    if fmt == "HEIF":
        from_pillow(image).save(buffer, quality=90)
    else:
        image.save(buffer, fmt)
    return buffer.getvalue()


def _b64(fmt, size=(800, 800)):
    return base64.b64encode(_image_bytes(fmt, size)).decode()


def _uploaded(path):
    """What instagrapi was handed: its format and size."""
    with Image.open(path) as image:
        return Path(path).suffix, image.format, image.size


class TestCarouselItemCount:
    @pytest.mark.parametrize("count", [0, 1, 11])
    def test_out_of_range_is_refused_before_upload(self, client, count):
        result = mcp_server.post_carousel("caption", [{"photo_base64": _b64("JPEG")}] * count)
        assert result["success"] is False
        assert "2 to 10 items" in result["message"]
        assert f"got {count}" in result["message"]
        client.album_upload.assert_not_called()

    def test_missing_items_is_refused(self, client):
        result = mcp_server.post_carousel("caption")
        assert result["success"] is False
        assert "2 to 10 items" in result["message"]

    def test_refused_count_does_not_spend_a_publish(self, client):
        mcp_server.post_carousel("caption", [{"photo_base64": _b64("JPEG")}])
        assert mcp_server.post_photo("caption", photo_base64=_b64("JPEG"))["success"] is True

    def test_publishes_in_order_with_caption(self, client):
        sizes = [(800, 800), (1000, 800), (800, 1000)]
        items = [{"photo_base64": _b64("JPEG", size)} for size in sizes]

        def check(paths, caption):
            assert caption == "weekly set"
            assert [_uploaded(p)[2] for p in paths] == sizes
            return client.album_upload.return_value

        client.album_upload.side_effect = check
        result = mcp_server.post_carousel("weekly set", items)
        assert result == {
            "success": True,
            "message": "Published to the feed.",
            "media_id": "3100000000000000001_42",
            "code": "DAbCdEfGhIj",
            "url": "https://www.instagram.com/p/DAbCdEfGhIj/",
        }
        client.album_upload.assert_called_once()

    def test_item_needs_exactly_one_source(self, client):
        items = [{"photo_base64": _b64("JPEG")}, {"photo_base64": _b64("JPEG"), "photo_url": "https://x/y.jpg"}]
        result = mcp_server.post_carousel("caption", items)
        assert result["success"] is False
        assert result["message"] == (
            "Item 2: Specify exactly one of photo_path, photo_url or photo_base64."
        )
        client.album_upload.assert_not_called()

    def test_video_slides_are_refused(self, client):
        items = [{"photo_base64": _b64("JPEG")}, {"video_url": "https://x/y.mp4"}]
        result = mcp_server.post_carousel("caption", items)
        assert result["success"] is False
        assert "video_url" in result["message"]
        client.album_upload.assert_not_called()


class TestPostPhoto:
    def test_publishes_jpeg_as_is(self, client, tmp_path):
        source = tmp_path / "a.jpg"
        source.write_bytes(_image_bytes("JPEG"))
        result = mcp_server.post_photo("hello", photo_path=str(source))
        assert result["success"] is True
        assert result["url"] == "https://www.instagram.com/p/DAbCdEfGhIj/"
        client.photo_upload.assert_called_once_with(source, "hello")

    def test_needs_exactly_one_source(self, client):
        result = mcp_server.post_photo("hello")
        assert result == {
            "success": False,
            "message": "Specify exactly one of photo_path, photo_url or photo_base64.",
        }
        client.photo_upload.assert_not_called()

    def test_same_size_limit_as_dm_tools(self, client, monkeypatch):
        monkeypatch.setitem(mcp_server.MAX_MEDIA_BYTES, "photo", 10)
        result = mcp_server.post_photo("hello", photo_base64=_b64("JPEG"))
        assert result["success"] is False
        assert result["message"] == "Photo is larger than 0 MB."
        client.photo_upload.assert_not_called()


class TestConversion:
    @pytest.mark.parametrize("fmt", ["HEIF", "PNG", "WEBP"])
    def test_converted_to_jpeg_before_upload(self, client, fmt):
        seen = {}
        client.photo_upload.side_effect = lambda path, caption: (
            seen.update(upload=_uploaded(path)) or client.photo_upload.return_value
        )
        result = mcp_server.post_photo("hello", photo_base64=_b64(fmt, (900, 1000)))
        assert result["success"] is True
        assert seen["upload"] == (".jpg", "JPEG", (900, 1000))

    def test_heic_path_is_converted(self, client, tmp_path):
        source = tmp_path / "IMG_0001.HEIC"
        source.write_bytes(_image_bytes("HEIF"))
        seen = {}
        client.photo_upload.side_effect = lambda path, caption: (
            seen.update(upload=_uploaded(path)) or client.photo_upload.return_value
        )
        assert mcp_server.post_photo("hello", photo_path=str(source))["success"] is True
        assert seen["upload"] == (".jpg", "JPEG", (800, 800))

    def test_heic_is_sniffed_apart_from_mp4(self):
        assert mcp_server._sniff_extension(_image_bytes("HEIF")) == ".heic"
        assert mcp_server._sniff_extension(b"\x00\x00\x00\x18ftypisom") == ".mp4"

    def test_dm_photo_gets_heic_conversion(self, client):
        seen = {}
        client.direct_send_photo.side_effect = lambda path, thread_ids: seen.update(upload=_uploaded(path))
        mcp_server._send_media("photo", "", "123", "", "", _b64("HEIF"))
        assert seen["upload"] == (".jpg", "JPEG", (800, 800))

    def test_exif_rotated_jpeg_is_measured_upright(self, client, tmp_path):
        # Stored 1000x700 (fine), but orientation 6 shows it as 700x1000 (too tall).
        image = Image.new("RGB", (1000, 700))
        exif = image.getexif()
        exif[mcp_server.ORIENTATION_TAG] = 6
        source = tmp_path / "rotated.jpg"
        image.save(source, "JPEG", exif=exif)
        result = mcp_server.post_photo("hello", photo_path=str(source))
        assert result["success"] is False
        assert "700x1000" in result["message"]


class TestAspectRatio:
    @pytest.mark.parametrize("size, ratio", [((799, 1000), "0.80:1"), ((1000, 2000), "0.50:1"), ((1920, 1000), "1.92:1")])
    def test_outside_feed_range_is_refused(self, client, size, ratio):
        result = mcp_server.post_photo("hello", photo_base64=_b64("JPEG", size))
        assert result["success"] is False
        assert f"{size[0]}x{size[1]}" in result["message"]
        assert ratio in result["message"]
        assert "between 4:5 (0.80:1) and 1.91:1" in result["message"]
        client.photo_upload.assert_not_called()

    @pytest.mark.parametrize("size", [(800, 1000), (1910, 1000), (1080, 1080)])
    def test_range_edges_are_allowed(self, client, size):
        assert mcp_server.post_photo("hello", photo_base64=_b64("JPEG", size))["success"] is True

    def test_one_bad_carousel_item_uploads_nothing(self, client):
        items = [{"photo_base64": _b64("JPEG")}, {"photo_base64": _b64("PNG", (400, 1000))}]
        result = mcp_server.post_carousel("caption", items)
        assert result["success"] is False
        assert result["message"].startswith("Item 2 is 400x1000")
        client.album_upload.assert_not_called()


class TestRateLimit:
    def test_defaults(self):
        limits = rate_limiter._get_limits("feed_publish")
        assert {k: v for k, v in limits.items() if k != "jitter"} == {"per_10_minutes": 1, "per_day": 4}

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("IG_RATE_LIMIT_FEED_PUBLISH_PER_10_MINUTES", "3")
        monkeypatch.setenv("IG_RATE_LIMIT_FEED_PUBLISH_PER_DAY", "9")
        limits = rate_limiter._get_limits("feed_publish")
        assert (limits["per_10_minutes"], limits["per_day"]) == (3, 9)

    def test_one_per_ten_minutes_across_both_tools(self, client):
        assert mcp_server.post_photo("one", photo_base64=_b64("JPEG"))["success"] is True
        before = time.time()
        result = mcp_server.post_carousel("two", [{"photo_base64": _b64("JPEG")}] * 2)
        assert result["success"] is False
        assert result["rate_limited"] is True
        assert result["category"] == "feed_publish"
        assert "1/10 minutes" in result["message"]
        assert 590 <= result["retry_after_seconds"] <= 601
        retry_at = mcp_server.datetime.fromisoformat(result["retry_at"]).timestamp()
        assert before + 590 <= retry_at <= time.time() + 602
        assert result["retry_at"] in result["message"]
        client.album_upload.assert_not_called()

    def test_four_per_day(self, client, rate_limit_state, monkeypatch):
        monkeypatch.setenv("IG_RATE_LIMIT_FEED_PUBLISH_PER_10_MINUTES", "100")
        for _ in range(4):
            assert mcp_server.post_photo("x", photo_base64=_b64("JPEG"))["success"] is True
        result = mcp_server.post_photo("x", photo_base64=_b64("JPEG"))
        assert result["success"] is False
        assert "4/day" in result["message"]
        assert client.photo_upload.call_count == 4

    def test_independent_of_dm_send(self, client):
        assert mcp_server.post_photo("x", photo_base64=_b64("JPEG"))["success"] is True
        assert mcp_server.send_message("hi", thread_id="123")["success"] is True
        state = rate_limiter._load_state()
        assert len(state["feed_publish"]) == 1
        assert len(state["dm_send"]) == 1

    def test_other_categories_keep_their_windows(self):
        assert set(rate_limiter._get_limits("dm_send")) == {"per_minute", "per_hour", "per_day", "jitter"}


class TestErrorMapping:
    @pytest.fixture(autouse=True)
    def signed_in(self, monkeypatch):
        monkeypatch.setattr(mcp_server, "AUTH", mcp_server.AuthState())
        mcp_server.AUTH.set("authenticated", "test")

    def test_login_expired(self, client):
        client.photo_upload.side_effect = LoginRequired("login_required")
        result = mcp_server.post_photo("x", photo_base64=_b64("JPEG"))
        assert result["success"] is False
        assert "session has expired" in result["message"]
        assert mcp_server.AUTH.state == "needs_login"

    def test_checkpoint(self, client):
        client.album_upload.side_effect = ChallengeRequired("challenge_required")
        result = mcp_server.post_carousel("x", [{"photo_base64": _b64("JPEG")}] * 2)
        assert result["success"] is False
        assert "checkpoint" in result["message"]

    def test_instagram_rate_limit(self, client):
        client.photo_upload.side_effect = PleaseWaitFewMinutes("Please wait a few minutes")
        result = mcp_server.post_photo("x", photo_base64=_b64("JPEG"))
        assert result["success"] is False
        assert result["rate_limited"] is True
        assert "rate-limiting this account" in result["message"]
