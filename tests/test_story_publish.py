import base64
import io
import subprocess
import time

import imageio_ffmpeg
import pytest
from instagrapi.exceptions import ChallengeRequired, LoginRequired
from PIL import Image
from pillow_heif import from_pillow

import mcp_server
import rate_limiter


def _image_bytes(fmt, size, color=(200, 30, 30)):
    image = Image.new("RGB", size, color)
    buffer = io.BytesIO()
    if fmt == "HEIF":
        from_pillow(image).save(buffer, quality=90)
    else:
        image.save(buffer, fmt)
    return buffer.getvalue()


def _b64(fmt="JPEG", size=(1080, 1920)):
    return base64.b64encode(_image_bytes(fmt, size)).decode()


def _video(path, size=(90, 160), seconds=2, rotate=None):
    """Write a small H.264 MP4 with audio, using the ffmpeg imageio-ffmpeg ships."""
    args = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=red:s={size[0]}x{size[1]}:r=5:d={seconds}",
        "-f", "lavfi", "-i", f"sine=d={seconds}",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ]
    subprocess.run(args, check=True)
    if rotate is not None:
        rotated = path.with_name(f"rotated-{path.name}")
        subprocess.run([
            imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-display_rotation", str(rotate),
            "-i", str(path), "-c", "copy", str(rotated),
        ], check=True)
        return rotated
    return path


def _capture(mock, seen):
    """Record what instagrapi was handed, before the temporary files go away."""
    def upload(path, thumbnail=None):
        seen["suffix"] = path.suffix
        if path.suffix == ".jpg":
            with Image.open(path) as image:
                seen["format"], seen["size"] = image.format, image.size
                seen["corner"] = image.getpixel((0, 0))
        else:
            frames = imageio_ffmpeg.read_frames(str(path))
            meta = next(frames)
            frames.close()
            seen["size"], seen["duration"] = meta["size"], meta["duration"]
            seen["thumbnail"] = thumbnail.exists() and thumbnail.stat().st_size > 0
        return mock.return_value
    mock.side_effect = upload


class TestSources:
    def test_none_is_refused(self, client):
        result = mcp_server.post_story()
        assert result["success"] is False
        assert result["message"] == (
            "Specify exactly one of photo_path, photo_url, photo_base64, video_path, "
            "video_url or video_base64; got 0."
        )

    @pytest.mark.parametrize("extra", [
        {"photo_url": "https://example.com/a.jpg"},
        {"video_url": "https://example.com/a.mp4"},
        {"video_base64": "AAAA", "photo_path": "/tmp/a.jpg"},
    ])
    def test_more_than_one_is_refused(self, client, extra):
        result = mcp_server.post_story(photo_base64=_b64(), **extra)
        assert result["success"] is False
        assert "exactly one of" in result["message"]
        assert f"got {1 + len(extra)}" in result["message"]
        client.photo_upload_to_story.assert_not_called()
        client.video_upload_to_story.assert_not_called()

    def test_refused_source_does_not_spend_a_publish(self, client):
        mcp_server.post_story()
        mcp_server.post_story(photo_path="/no/such/file.jpg")
        assert mcp_server.post_story(photo_base64=_b64())["success"] is True

    def test_video_must_be_mp4(self, client, tmp_path):
        source = tmp_path / "clip.mov"
        source.write_bytes(_video(tmp_path / "clip.mp4").read_bytes())
        result = mcp_server.post_story(video_path=str(source))
        assert result["success"] is False
        assert "MP4" in result["message"]
        client.video_upload_to_story.assert_not_called()

    def test_photo_bytes_are_not_a_video(self, client):
        result = mcp_server.post_story(video_base64=_b64())
        assert result["success"] is False
        assert "Unsupported video format" in result["message"]


class TestPhoto:
    @pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "HEIF"])
    def test_publishes_as_jpeg(self, client, fmt):
        seen = {}
        _capture(client.photo_upload_to_story, seen)
        result = mcp_server.post_story(photo_base64=_b64(fmt, (1080, 1920)))
        assert result == {
            "success": True,
            "message": "Published to your story.",
            "media_id": "3200000000000000002_42",
            "code": "DStOrYcOdE1",
            "padded": False,
        }
        assert (seen["suffix"], seen["format"], seen["size"]) == (".jpg", "JPEG", (1080, 1920))

    def test_nine_sixteen_jpeg_is_uploaded_as_is(self, client, tmp_path):
        source = tmp_path / "story.jpg"
        source.write_bytes(_image_bytes("JPEG", (720, 1280)))
        assert mcp_server.post_story(photo_path=str(source))["padded"] is False
        client.photo_upload_to_story.assert_called_once_with(source)

    def test_heic_path(self, client, tmp_path):
        source = tmp_path / "IMG_0001.HEIC"
        source.write_bytes(_image_bytes("HEIF", (1080, 1920)))
        seen = {}
        _capture(client.photo_upload_to_story, seen)
        assert mcp_server.post_story(photo_path=str(source))["success"] is True
        assert seen["format"] == "JPEG"

    def test_caption_is_ignored_and_said_so(self, client):
        result = mcp_server.post_story(photo_base64=_b64(), caption="out climbing")
        assert result["success"] is True
        assert "caption was not shown" in result["message"]
        client.photo_upload_to_story.assert_called_once()
        assert "out climbing" not in str(client.photo_upload_to_story.call_args)


class TestPadding:
    @pytest.mark.parametrize("size", [(1600, 1200), (1200, 1600), (1000, 1000), (1170, 2532)])
    def test_photo_is_padded_onto_story_canvas(self, client, size):
        seen = {}
        _capture(client.photo_upload_to_story, seen)
        result = mcp_server.post_story(photo_base64=_b64("PNG", size))
        assert result["success"] is True
        assert result["padded"] is True
        assert f"{size[0]}x{size[1]} source is not 9:16" in result["message"]
        assert "1080x1920 black canvas" in result["message"]
        assert seen["size"] == (1080, 1920)
        assert seen["corner"] == (0, 0, 0)

    def test_near_nine_sixteen_is_not_padded(self, client):
        assert mcp_server.post_story(photo_base64=_b64("JPEG", (1080, 1921)))["padded"] is False

    def test_exif_rotation_is_applied_before_measuring(self, client, tmp_path):
        # Stored 1920x1080, shown 1080x1920 after orientation 6: already 9:16.
        image = Image.new("RGB", (1920, 1080))
        exif = image.getexif()
        exif[mcp_server.ORIENTATION_TAG] = 6
        source = tmp_path / "rotated.jpg"
        image.save(source, "JPEG", exif=exif)
        seen = {}
        _capture(client.photo_upload_to_story, seen)
        assert mcp_server.post_story(photo_path=str(source))["padded"] is False
        assert seen["size"] == (1080, 1920)

    def test_video_is_padded_onto_story_canvas(self, client, tmp_path):
        source = _video(tmp_path / "clip.mp4", size=(160, 120))
        seen = {}
        _capture(client.video_upload_to_story, seen)
        result = mcp_server.post_story(video_path=str(source))
        assert result["success"] is True
        assert result["padded"] is True
        assert "160x120 source is not 9:16" in result["message"]
        assert seen["size"] == (1080, 1920)
        assert seen["thumbnail"] is True

    def test_nine_sixteen_video_is_uploaded_as_is(self, client, tmp_path):
        source = _video(tmp_path / "clip.mp4", size=(90, 160))
        seen = {}
        _capture(client.video_upload_to_story, seen)
        result = mcp_server.post_story(video_base64=base64.b64encode(source.read_bytes()).decode())
        assert result["padded"] is False
        assert seen["size"] == (90, 160)
        assert seen["thumbnail"] is True

    def test_rotated_nine_sixteen_video_is_rendered_upright(self, client, tmp_path):
        source = _video(tmp_path / "clip.mp4", size=(160, 90), rotate=90)
        seen = {}
        _capture(client.video_upload_to_story, seen)
        result = mcp_server.post_story(video_path=str(source))
        assert result["padded"] is False
        assert seen["size"] == (1080, 1920)


class TestVideoLength:
    def test_over_sixty_seconds_is_refused_before_upload(self, client, tmp_path):
        source = _video(tmp_path / "long.mp4", size=(32, 64), seconds=61)
        result = mcp_server.post_story(video_path=str(source))
        assert result["success"] is False
        assert "61.0 seconds" in result["message"]
        assert "at most 60 seconds" in result["message"]
        client.video_upload_to_story.assert_not_called()
        assert rate_limiter._load_state().get("story_publish", []) == []

    def test_sixty_seconds_is_allowed(self, client, tmp_path):
        source = _video(tmp_path / "minute.mp4", size=(36, 64), seconds=60)
        assert mcp_server.post_story(video_path=str(source))["success"] is True
        client.video_upload_to_story.assert_called_once()

    def test_unreadable_video(self, client, tmp_path):
        source = tmp_path / "broken.mp4"
        source.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
        result = mcp_server.post_story(video_path=str(source))
        assert result["success"] is False
        assert "Could not read the video" in result["message"]


class TestRateLimit:
    def test_defaults(self):
        limits = rate_limiter._get_limits("story_publish")
        assert {k: v for k, v in limits.items() if k != "jitter"} == {"per_5_minutes": 1, "per_day": 10}

    def test_env_overrides(self, monkeypatch):
        monkeypatch.setenv("IG_RATE_LIMIT_STORY_PUBLISH_PER_5_MINUTES", "2")
        monkeypatch.setenv("IG_RATE_LIMIT_STORY_PUBLISH_PER_DAY", "20")
        limits = rate_limiter._get_limits("story_publish")
        assert (limits["per_5_minutes"], limits["per_day"]) == (2, 20)

    def test_one_per_five_minutes(self, client):
        assert mcp_server.post_story(photo_base64=_b64())["success"] is True
        before = time.time()
        result = mcp_server.post_story(photo_base64=_b64())
        assert result["success"] is False
        assert result["rate_limited"] is True
        assert result["category"] == "story_publish"
        assert "1/5 minutes" in result["message"]
        assert 290 <= result["retry_after_seconds"] <= 301
        retry_at = mcp_server.datetime.fromisoformat(result["retry_at"]).timestamp()
        assert before + 290 <= retry_at <= time.time() + 302
        assert result["retry_at"] in result["message"]
        assert client.photo_upload_to_story.call_count == 1

    def test_ten_per_day(self, client, monkeypatch):
        monkeypatch.setenv("IG_RATE_LIMIT_STORY_PUBLISH_PER_5_MINUTES", "100")
        for _ in range(10):
            assert mcp_server.post_story(photo_base64=_b64())["success"] is True
        result = mcp_server.post_story(photo_base64=_b64())
        assert result["success"] is False
        assert "10/day" in result["message"]

    def test_independent_of_feed_and_dms(self, client):
        assert mcp_server.post_photo("x", photo_base64=_b64("JPEG", (1080, 1080)))["success"] is True
        assert mcp_server.send_message("hi", thread_id="123")["success"] is True
        assert mcp_server.post_story(photo_base64=_b64())["success"] is True
        state = rate_limiter._load_state()
        assert [len(state[c]) for c in ("story_publish", "feed_publish", "dm_send")] == [1, 1, 1]


class TestErrorMapping:
    @pytest.fixture(autouse=True)
    def signed_in(self, monkeypatch):
        monkeypatch.setattr(mcp_server, "AUTH", mcp_server.AuthState())
        mcp_server.AUTH.set("authenticated", "test")

    def test_login_expired(self, client):
        client.photo_upload_to_story.side_effect = LoginRequired("login_required")
        result = mcp_server.post_story(photo_base64=_b64())
        assert result["success"] is False
        assert "session has expired" in result["message"]
        assert mcp_server.AUTH.state == "needs_login"

    def test_checkpoint(self, client, tmp_path):
        client.video_upload_to_story.side_effect = ChallengeRequired("challenge_required")
        result = mcp_server.post_story(video_path=str(_video(tmp_path / "clip.mp4")))
        assert result["success"] is False
        assert "checkpoint" in result["message"]
