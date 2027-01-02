import base64
import io
import json
import struct
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import imageio_ffmpeg
import pytest
import requests
from instagrapi.exceptions import (
    ClientBadRequestError,
    ClientConnectionError,
    ClipConfigureError,
    ClipNotUpload,
    LoginRequired,
    PhotoNotUpload,
    PleaseWaitFewMinutes,
)
from instagrapi.types import Location
from instagrapi.utils.video import read_video_metadata
from PIL import Image
from requests.exceptions import ConnectionError as RequestsConnectionError

import mcp_server
import rate_limiter
from test_http_sessions import HEADERS, PROTOCOL, _result, server  # noqa: F401

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _make_video(path, size=(90, 160), seconds=4):
    """Write a small H.264 MP4 with audio, using the ffmpeg imageio-ffmpeg ships."""
    subprocess.run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=red:s={size[0]}x{size[1]}:r=5:d={seconds}",
        "-f", "lavfi", "-i", f"sine=d={seconds}",
        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], check=True)
    return path


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    return _make_video(tmp_path_factory.mktemp("reel") / "clip.mp4")


def _remux(source, target, *flags):
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(source), "-c", "copy", *flags, str(target)], check=True)
    return target


def _image(fmt="JPEG", size=(90, 160), color=(0, 0, 255)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, fmt)
    return buffer.getvalue()


def _b64(data):
    return base64.b64encode(data).decode()


@pytest.fixture
def uploaded(client):
    """What clip_upload was handed, read before the temporary files go away."""
    seen = {}

    def upload(path, caption, thumbnail=None, location=None, show_preview_in_feed=None):
        frames = imageio_ffmpeg.read_frames(str(path))
        meta = next(frames)
        frames.close()
        with Image.open(thumbnail) as image:
            seen["cover"] = (thumbnail.suffix, image.format, image.size)
            seen["cover_pixel"] = image.convert("RGB").getpixel((5, 5))
        seen.update(
            path=path, bytes=path.read_bytes(), caption=caption, location=location,
            share_to_feed=show_preview_in_feed, size=meta["size"], stored_size=meta["source_size"],
            # What the real clip_upload tells Instagram.
            length=read_video_metadata(path).duration,
        )
        return client.clip_upload.return_value

    client.clip_upload.side_effect = upload
    return seen


def _recent(caption="trail run", media_type=2, taken_at=None):
    return MagicMock(
        id="3500000000000000005_42", pk="3500000000000000005", code="DLiVeReEl01",
        media_type=media_type, caption_text=caption, taken_at=taken_at or datetime.now(timezone.utc),
    )


def _response(url, status):
    return MagicMock(url=url, status_code=status)


CONFIGURE_URL = "https://i.instagram.com/api/v1/media/configure_to_clips/?video=1"
EXPOSE_URL = "https://i.instagram.com/api/v1/qe/expose/"
PARSE_ERROR = ValueError("1 validation error for Media: clips_metadata")
ACCOUNT_PROBLEMS = pytest.mark.parametrize("message, status, expected", [
    ("login_required", 403, "session has expired"),
    ("challenge_required", 400, "checkpoint"),
    ("feedback_required", 400, "rate-limiting this account"),
    ("", 429, "rate-limiting this account"),
])


class TestRefusals:
    @pytest.fixture(autouse=True)
    def nothing_reaches_instagram(self, client):
        """Every refusal here leaves the instagrapi client untouched and spends no slot."""
        yield
        assert client.mock_calls == []
        assert rate_limiter._load_state().get("feed_publish", []) == []

    @pytest.mark.parametrize("sources", [
        {},
        {"video_path": "/a.mp4", "video_url": "https://example.com/a.mp4"},
        {"video_url": "https://example.com/a.mp4", "video_base64": "AAAA"},
        {"video_path": "/a.mp4", "video_url": "https://example.com/a.mp4", "video_base64": "AAAA"},
    ])
    def test_needs_exactly_one_video(self, sources):
        result = mcp_server.post_reel("x", **sources, location={"name": "Sespe"})
        assert result == {
            "success": False,
            "message": "Specify exactly one of video_path, video_url or video_base64.",
        }

    def test_missing_file(self):
        result = mcp_server.post_reel(video_path="/no/such/clip.mp4")
        assert result["success"] is False
        assert "not found on the server" in result["message"]

    def test_other_extension_is_not_an_mp4(self, clip, tmp_path):
        source = tmp_path / "clip.mov"
        source.write_bytes(clip.read_bytes())
        result = mcp_server.post_reel(video_path=str(source))
        assert result == {"success": False, "message": "clip.mov is not an MP4; Reels take MP4 video only."}

    def test_other_content_named_mp4_is_refused(self, clip, tmp_path):
        # ffmpeg reads Matroska whatever it is called, so the name alone proves nothing.
        mkv, source = tmp_path / "clip.mkv", tmp_path / "clip.mp4"
        _remux(clip, mkv).rename(source)
        result = mcp_server.post_reel(video_path=str(source))
        assert result["success"] is False
        assert "not an MP4" in result["message"]

    @pytest.mark.parametrize("source", ["video_base64", "video_url", "video_path", "renamed"])
    def test_quicktime_is_refused(self, clip, tmp_path, monkeypatch, source):
        mov = _remux(clip, tmp_path / "clip.mov")
        data = mov.read_bytes()
        assert data[4:12] == b"ftypqt  "
        monkeypatch.setattr(mcp_server, "_fetch_media_url", MagicMock(return_value=data))
        given = {
            "video_base64": lambda: {"video_base64": _b64(data)},
            "video_url": lambda: {"video_url": "https://example.com/v"},
            "video_path": lambda: {"video_path": str(mov)},
            "renamed": lambda: {"video_path": str(mov.rename(tmp_path / "clip.mp4"))},
        }[source]()
        result = mcp_server.post_reel(**given, location={"name": "Sespe"})
        assert result == {
            "success": False,
            "message": "The video is a QuickTime file (MOV), not an MP4; Reels take MP4 video only.",
        }

    def test_base64_that_is_not_video(self):
        result = mcp_server.post_reel(video_base64=_b64(_image()))
        assert result["success"] is False
        assert "Unsupported video format" in result["message"]

    def test_unreadable_video(self):
        broken = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
        result = mcp_server.post_reel(video_base64=_b64(broken), location={"name": "Sespe"})
        assert result["success"] is False
        assert "Could not read the video" in result["message"]

    def test_video_instagrapi_cannot_measure(self, clip, monkeypatch):
        monkeypatch.setattr(mcp_server, "read_video_metadata", MagicMock(side_effect=ValueError("no moov")))
        result = mcp_server.post_reel(video_path=str(clip))
        assert result["success"] is False
        assert "standard MP4" in result["message"]

    def test_length_that_cannot_be_corrected(self, clip, monkeypatch):
        monkeypatch.setattr(mcp_server, "read_video_metadata", MagicMock(return_value=MagicMock(duration=0.0)))
        result = mcp_server.post_reel(video_path=str(clip))
        assert result["success"] is False
        assert "0.0 seconds long" in result["message"]

    def test_too_short(self, tmp_path):
        source = _make_video(tmp_path / "short.mp4", seconds=2)
        result = mcp_server.post_reel(video_path=str(source), location={"name": "Sespe"})
        assert result["success"] is False
        assert "2.0 seconds long" in result["message"]
        assert "between 3 and 900 seconds" in result["message"]

    def test_too_long(self, tmp_path):
        source = _make_video(tmp_path / "long.mp4", size=(16, 32), seconds=901)
        result = mcp_server.post_reel(video_path=str(source))
        assert result["success"] is False
        assert "901.0 seconds long" in result["message"]

    def test_more_than_one_cover(self, clip):
        result = mcp_server.post_reel(
            video_path=str(clip), thumbnail_path="/a.jpg", thumbnail_url="https://example.com/a.jpg"
        )
        assert result["success"] is False
        assert "at most one of thumbnail_path" in result["message"]

    @pytest.mark.parametrize("cover, message", [
        ({"thumbnail_path": "/no/such/cover.jpg"}, "Thumbnail file not found"),
        ({"thumbnail_base64": "*"}, "thumbnail_base64 is not valid base64"),
        ({"thumbnail_base64": _b64(b"not an image")}, "Unsupported thumbnail format"),
        ({"thumbnail_base64": _b64(_image(size=(900, 1600))[:5000])}, "Could not read the cover image"),
    ])
    def test_bad_cover(self, clip, cover, message):
        result = mcp_server.post_reel(video_path=str(clip), **cover, location={"name": "Sespe"})
        assert result["success"] is False
        assert message in result["message"]


class TestLocationRefusal:
    def test_location_without_match_uploads_nothing(self, client, clip):
        client.fbsearch_places.return_value = []
        result = mcp_server.post_reel("x", video_path=str(clip), location={"name": "Nowhere"})
        assert result["success"] is False
        assert "Nowhere" in result["message"]
        assert result["candidates"] == []
        client.clip_upload.assert_not_called()
        assert rate_limiter._load_state().get("feed_publish", []) == []

    def test_malformed_location_uploads_nothing(self, client, clip):
        result = mcp_server.post_reel("x", video_path=str(clip), location={"name": "Sespe", "lat": 34.5})
        assert result["success"] is False
        client.clip_upload.assert_not_called()


class TestPublish:
    def test_all_arguments(self, client, uploaded, clip):
        place = Location(pk=77, name="Grace Bay", lat=21.79, lng=-72.18, external_id=770)
        client.location_info.return_value = place
        client.location_complete.side_effect = lambda location: location
        result = mcp_server.post_reel(
            "trail run", video_base64=_b64(clip.read_bytes()), location={"pk": "77"},
            thumbnail_base64=_b64(_image("PNG", (180, 320))), share_to_feed=False,
        )
        assert result == {
            "success": True,
            "message": "Published as a Reel.",
            "media_id": "3400000000000000004_42",
            "pk": "3400000000000000004",
            "code": "DReElCoDe01",
            "url": "https://www.instagram.com/reel/DReElCoDe01/",
            "location": {"pk": "77", "name": "Grace Bay", "lat": 21.79, "lng": -72.18},
        }
        client.clip_upload.assert_called_once()
        assert uploaded["bytes"] == clip.read_bytes()
        assert uploaded["caption"] == "trail run"
        assert uploaded["location"] is place
        assert uploaded["share_to_feed"] is False
        assert uploaded["cover"] == (".jpg", "JPEG", (180, 320))
        assert uploaded["cover_pixel"][2] > 200, "the cover is not the image that was given"

    def test_defaults(self, client, uploaded, clip):
        result = mcp_server.post_reel(video_path=str(clip))
        assert result["success"] is True
        assert "location" not in result
        assert uploaded["path"] == clip
        assert uploaded["caption"] == ""
        assert uploaded["location"] is None
        assert uploaded["share_to_feed"] is True
        assert uploaded["cover"] == (".jpg", "JPEG", (90, 160))
        assert uploaded["cover_pixel"][0] > 200, "the cover is not a frame of the video"
        client.fbsearch_places.assert_not_called()

    def test_video_url(self, client, uploaded, clip, monkeypatch):
        fetch = MagicMock(return_value=clip.read_bytes())
        monkeypatch.setattr(mcp_server, "_fetch_media_url", fetch)
        assert mcp_server.post_reel(video_url="https://example.com/v")["success"] is True
        fetch.assert_called_once_with("https://example.com/v", mcp_server.MAX_MEDIA_BYTES["video"])
        assert uploaded["bytes"] == clip.read_bytes()

    def test_sideways_phone_clip_is_uploaded_upright(self, uploaded, tmp_path):
        stored = _make_video(tmp_path / "stored.mp4", size=(160, 90))
        source = tmp_path / "phone.mp4"
        subprocess.run([
            FFMPEG, "-v", "error", "-display_rotation", "90", "-i", str(stored), "-c", "copy", str(source),
        ], check=True)
        assert mcp_server.post_reel(video_path=str(source))["success"] is True
        assert uploaded["size"] == uploaded["stored_size"] == (90, 160)
        assert uploaded["cover"][2] == (90, 160)

    @pytest.mark.parametrize("flags, header_length", [
        ("frag_keyframe+empty_moov", 0),
        # Without empty_moov the header gives the first fragment's length, 5 seconds.
        ("frag_keyframe", 5),
    ])
    def test_fragmented_mp4_is_uploaded_with_its_real_length(self, uploaded, tmp_path, flags, header_length):
        regular = tmp_path / "regular.mp4"
        subprocess.run([
            FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=90x160:r=5:d=10",
            "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", str(regular),
        ], check=True)
        source = _remux(regular, tmp_path / "fragmented.mp4", "-movflags", flags)
        assert read_video_metadata(source).duration == pytest.approx(header_length, abs=0.5)
        assert mcp_server.post_reel(video_path=str(source))["success"] is True
        assert uploaded["length"] == pytest.approx(10, abs=0.5)
        assert uploaded["size"] == (90, 160)

    def test_length_limits_are_inclusive(self, uploaded, tmp_path):
        source = _make_video(tmp_path / "three.mp4", seconds=3)
        assert mcp_server.post_reel(video_path=str(source))["success"] is True

    def test_base64_over_3_mb_on_streamable_http(self, server, monkeypatch, clip):  # noqa: F811
        # A trailing "free" box is padding to every MP4 reader.
        padding = 12 * 1024 * 1024
        video = clip.read_bytes() + struct.pack(">I4s", padding + 8, b"free") + bytes(padding)
        sent = []

        class FakeInstagram:
            def clip_upload(self, path, caption, **_kwargs):
                sent.append(Path(path).read_bytes())
                return MagicMock(id="1_42", pk="1", code="DBiG")

        monkeypatch.setattr(mcp_server, "client", FakeInstagram())
        response = httpx.post(server, timeout=60, headers={**HEADERS, "mcp-protocol-version": PROTOCOL}, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "post_reel", "arguments": {"caption": "x", "video_base64": _b64(video)}},
        })
        result = json.loads(_result(response)["content"][0]["text"])
        assert result["success"] is True, result
        assert sent == [video]


class TestErrorAfterUpload:
    @pytest.fixture(autouse=True)
    def signed_in(self, client, monkeypatch):
        monkeypatch.setattr(mcp_server, "AUTH", mcp_server.AuthState())
        mcp_server.AUTH.set("authenticated", "test")
        client.user_clips.return_value = []
        client.user_medias.return_value = []

    def _post(self, client, clip, error):
        client.clip_upload.side_effect = error
        result = mcp_server.post_reel("trail run", video_path=str(clip))
        client.clip_upload.assert_called_once()
        assert len(rate_limiter._load_state()["feed_publish"]) == 1
        return result

    @pytest.mark.parametrize("listing", ["user_clips", "user_medias"])
    def test_found_on_the_account_is_success_with_warning(self, client, clip, listing):
        getattr(client, listing).return_value = [_recent("pinned"), _recent()]
        result = self._post(client, clip, PARSE_ERROR)
        assert result["success"] is True
        assert result["pk"] == "3500000000000000005"
        assert result["url"] == "https://www.instagram.com/reel/DLiVeReEl01/"
        assert "clips_metadata" in result["warning"]

    def test_found_although_one_listing_fails(self, client, clip):
        client.user_clips.side_effect = PARSE_ERROR
        client.user_medias.return_value = [_recent()]
        assert self._post(client, clip, PARSE_ERROR)["success"] is True

    @pytest.mark.parametrize("recent", [
        [],
        [_recent("another caption")],
        [_recent(media_type=1)],
        [_recent(taken_at=datetime.now(timezone.utc) - timedelta(hours=1))],
    ])
    def test_not_found_is_unconfirmed(self, client, clip, recent):
        client.user_clips.return_value = recent
        client.user_medias.return_value = recent
        result = self._post(client, clip, PARSE_ERROR)
        assert result["success"] is False
        assert result["unconfirmed"] is True
        assert "Could not confirm whether the Reel was published" in result["message"]
        assert "do not post it again" in result["message"]
        assert "clips_metadata" in result["message"]

    @pytest.mark.parametrize("error", [
        ClipConfigureError("Clip upload configure succeeded without media payload"),
        ClientConnectionError("ConnectionError: read timed out"),
        ClientBadRequestError("404 Not Found", response=_response(EXPOSE_URL, 404)),
        ClientBadRequestError("500 Server Error", response=_response(CONFIGURE_URL, 500)),
    ])
    def test_error_that_leaves_it_open_is_unconfirmed(self, client, clip, error):
        client.user_clips.side_effect = client.user_medias.side_effect = RuntimeError("unavailable")
        assert self._post(client, clip, error)["unconfirmed"] is True

    def test_session_lost_after_upload_does_not_claim_nothing_was_published(self, client, clip):
        result = self._post(client, clip, LoginRequired("login_required"))
        assert result["unconfirmed"] is True
        assert "nothing was published" not in result["message"]
        assert mcp_server.AUTH.state == "needs_login"

    def test_instagram_rate_limit_is_kept_when_unconfirmed(self, client, clip):
        result = self._post(client, clip, PleaseWaitFewMinutes("Please wait a few minutes"))
        assert result["unconfirmed"] is True
        assert result["rate_limited"] is True

    @pytest.mark.parametrize("error", [
        ClipNotUpload("Clip upload failed during rupload_upload: HTTP 500", status_code=500, error_response={}),
        RequestsConnectionError("reset", request=MagicMock(url="https://i.instagram.com/rupload_igvideo/a-0-1")),
    ])
    def test_failed_video_upload_is_plain_failure(self, client, clip, error):
        assert self._post(client, clip, error) == {"success": False, "message": str(error)}
        client.user_clips.assert_not_called()

    def test_configure_refused_by_instagram_is_plain_failure(self, client, clip):
        error = ClientBadRequestError("400 Bad Request", response=_response(CONFIGURE_URL, 400))
        assert self._post(client, clip, error) == {"success": False, "message": "400 Bad Request"}

    def _cover_refused(self, status, body):
        response = requests.Response()
        response.status_code, response._content = status, body.encode()
        response.url = "https://i.instagram.com/rupload_igphoto/1_0_2"
        return PhotoNotUpload(response.text, response=response)

    @pytest.mark.parametrize("body", ["<html>Server Error</html>", '["unexpected"]', '{"message": "no"}'])
    def test_failed_cover_upload_is_plain_failure(self, client, clip, body):
        assert self._post(client, clip, self._cover_refused(500, body)) == {"success": False, "message": body}
        client.user_clips.assert_not_called()

    @ACCOUNT_PROBLEMS
    def test_account_problem_during_cover_upload_names_the_fix(self, client, clip, message, status, expected):
        # A 429 can come without a JSON body.
        body = json.dumps({"message": message}) if message else ""
        result = self._post(client, clip, self._cover_refused(status, body))
        assert result["success"] is False
        assert expected in result["message"]
        assert "unconfirmed" not in result
        assert mcp_server.AUTH.state == ("needs_login" if message == "login_required" else "authenticated")
        client.user_clips.assert_not_called()

    @ACCOUNT_PROBLEMS
    def test_account_problem_during_upload_names_the_fix(self, client, clip, message, status, expected):
        error = ClipNotUpload(
            f"Clip upload failed during upload_settings: HTTP {status}",
            status_code=status, error_response={"message": message},
        )
        result = self._post(client, clip, error)
        assert result["success"] is False
        assert expected in result["message"]
        assert "unconfirmed" not in result


class TestRateLimit:
    def _photo(self):
        return mcp_server.post_photo("x", photo_base64=_b64(_image(size=(800, 800))))

    def _carousel(self):
        return mcp_server.post_carousel("x", [{"photo_base64": _b64(_image(size=(800, 800)))}] * 2)

    @pytest.mark.parametrize("first", ["_photo", "_carousel"])
    def test_blocked_after_a_feed_post(self, client, clip, first):
        assert getattr(self, first)()["success"] is True
        before = time.time()
        result = mcp_server.post_reel("x", video_path=str(clip))
        assert result["success"] is False
        assert result["rate_limited"] is True
        assert result["category"] == "feed_publish"
        retry_at = datetime.fromisoformat(result["retry_at"]).timestamp()
        assert before + 590 <= retry_at <= time.time() + 602
        client.clip_upload.assert_not_called()

    def test_reel_blocks_feed_posts(self, client, clip):
        assert mcp_server.post_reel("x", video_path=str(clip))["success"] is True
        for blocked in (self._photo(), self._carousel(), mcp_server.post_reel("y", video_path=str(clip))):
            assert blocked["success"] is False
            assert "retry_at" in blocked
        assert client.clip_upload.call_count == 1

    def test_four_per_day_across_all_three(self, client, clip, monkeypatch):
        monkeypatch.setenv("IG_RATE_LIMIT_FEED_PUBLISH_PER_10_MINUTES", "100")
        for post in (self._photo, self._carousel):
            assert post()["success"] is True
        for _ in range(2):
            assert mcp_server.post_reel("x", video_path=str(clip))["success"] is True
        result = mcp_server.post_reel("x", video_path=str(clip))
        assert result["success"] is False
        assert "4/day" in result["message"]
        assert client.clip_upload.call_count == 2
