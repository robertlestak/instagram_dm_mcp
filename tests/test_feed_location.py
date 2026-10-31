import base64
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from instagrapi.types import Location
from PIL import Image
from requests.exceptions import HTTPError

import mcp_server
import rate_limiter


def _b64():
    buffer = io.BytesIO()
    Image.new("RGB", (800, 800)).save(buffer, "JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


def _place(pk, name, lat=34.6, lng=-118.9, **extra):
    return Location(pk=pk, name=name, lat=lat, lng=lng, external_id=pk * 10, **extra)


EXPOSE_404 = HTTPError("404 Client Error: Not Found for url: https://i.instagram.com/api/v1/qe/expose/")


@pytest.fixture
def places(client):
    """Instagram's place search, and a location_complete that hands back what it was given."""
    client.fbsearch_places.return_value = [
        _place(1, "Sespe Wilderness Trailhead"),
        _place(2, "sespe wilderness"),
    ]
    client.location_info.return_value = _place(77, "Grace Bay", 21.79, -72.18)
    client.location_complete.side_effect = lambda location: location
    return client


def _recent(media_type, caption, taken_at=None, code="De5Y_Irj2FP"):
    return MagicMock(
        id="3300000000000000003_42",
        code=code,
        media_type=media_type,
        caption_text=caption,
        taken_at=taken_at or datetime.now(timezone.utc),
    )


class TestLocationTag:
    def test_pk_is_used_as_is(self, places):
        result = mcp_server.post_photo("hello", photo_base64=_b64(), location={"pk": "77"})
        assert result["success"] is True
        places.location_info.assert_called_once_with(77)
        places.fbsearch_places.assert_not_called()
        location = places.photo_upload.call_args.kwargs["location"]
        assert isinstance(location, Location)
        assert location.pk == 77
        assert result["location"] == {"pk": "77", "name": "Grace Bay", "lat": 21.79, "lng": -72.18}

    def test_name_prefers_exact_case_insensitive_match(self, places):
        items = [{"photo_base64": _b64()}] * 2
        result = mcp_server.post_carousel("set", items, location={"name": "Sespe Wilderness"})
        assert result["success"] is True
        places.fbsearch_places.assert_called_once_with("Sespe Wilderness")
        location = places.album_upload.call_args.kwargs["location"]
        assert isinstance(location, Location)
        assert location.pk == 2
        assert result["location"]["name"] == "sespe wilderness"

    def test_name_falls_back_to_top_result_and_passes_coordinates(self, places):
        result = mcp_server.post_photo(
            "hello", photo_base64=_b64(), location={"name": "Sespe", "lat": 34.5, "lng": -119}
        )
        assert result["success"] is True
        places.fbsearch_places.assert_called_once_with("Sespe", 34.5, -119.0)
        assert places.photo_upload.call_args.kwargs["location"].pk == 1
        assert result["location"]["pk"] == "1"

    @pytest.mark.parametrize("tool", ["photo", "carousel"])
    def test_name_without_match_refuses_before_upload(self, places, tool):
        places.fbsearch_places.return_value = []
        if tool == "photo":
            result = mcp_server.post_photo("x", photo_base64=_b64(), location={"name": "Nowhere"})
        else:
            result = mcp_server.post_carousel("x", [{"photo_base64": _b64()}] * 2, location={"name": "Nowhere"})
        assert result["success"] is False
        assert result["candidates"] == []
        assert "Nowhere" in result["message"]
        places.photo_upload.assert_not_called()
        places.album_upload.assert_not_called()
        assert rate_limiter._load_state().get("feed_publish", []) == []

    @pytest.mark.parametrize("location", [
        {"pk": "1", "name": "Both"},
        {},
        {"name": "Grace Bay", "lat": 21.7},
        {"pk": "1", "lat": 1, "lng": 2},
        {"name": "Grace Bay", "zoom": 3},
    ])
    def test_malformed_location_is_refused_before_upload(self, places, location):
        result = mcp_server.post_photo("x", photo_base64=_b64(), location=location)
        assert result["success"] is False
        places.photo_upload.assert_not_called()

    def test_without_location_nothing_is_looked_up(self, client):
        result = mcp_server.post_photo("hello", photo_base64=_b64())
        assert "location" not in result
        assert client.photo_upload.call_args.kwargs == {}
        client.fbsearch_places.assert_not_called()
        client.location_info.assert_not_called()


class TestSearchLocations:
    def test_output_shape(self, places):
        places.fbsearch_places.return_value = [
            _place(5, "Carrizo Plain National Monument", 35.19, -119.79, address="", city="California Valley"),
            _place(6, "Carrizo Plain"),
        ]
        result = mcp_server.search_locations("Carrizo Plain", count=1)
        assert result == {
            "success": True,
            "count": 1,
            "locations": [{
                "pk": "5",
                "name": "Carrizo Plain National Monument",
                "address": "",
                "city": "California Valley",
                "lat": 35.19,
                "lng": -119.79,
            }],
        }

    def test_coordinates_narrow_the_search(self, places):
        mcp_server.search_locations("Grace Bay", lat=21.79, lng=-72.18)
        places.fbsearch_places.assert_called_once_with("Grace Bay", 21.79, -72.18)

    def test_does_not_touch_the_publish_limit(self, places):
        assert mcp_server.post_photo("one", photo_base64=_b64())["success"] is True
        assert mcp_server.search_locations("Grace Bay")["success"] is True
        state = rate_limiter._load_state()
        assert len(state["feed_publish"]) == 1
        assert len(state["search"]) == 1


class TestErrorAfterUpload:
    def test_carousel_found_on_the_account_is_success_with_warning(self, client):
        client.album_upload.side_effect = EXPOSE_404
        client.user_medias.return_value = [_recent(8, "weekly set")]
        result = mcp_server.post_carousel("weekly set", [{"photo_base64": _b64()}] * 2)
        assert result["success"] is True
        assert result["media_id"] == "3300000000000000003_42"
        assert result["url"] == "https://www.instagram.com/p/De5Y_Irj2FP/"
        assert "qe/expose" in result["warning"]
        client.album_upload.assert_called_once()
        assert client.user_medias.call_args.args[1] == 3
        assert len(rate_limiter._load_state()["feed_publish"]) == 1

    def test_photo_found_keeps_the_location(self, places):
        places.photo_upload.side_effect = EXPOSE_404
        places.user_medias.return_value = [_recent(1, "hello")]
        result = mcp_server.post_photo("hello", photo_base64=_b64(), location={"pk": "77"})
        assert result["success"] is True
        assert result["location"]["name"] == "Grace Bay"
        assert "warning" in result

    @pytest.mark.parametrize("recent", [
        [],
        [_recent(1, "weekly set")],
        [_recent(8, "another caption")],
        [_recent(8, "weekly set", datetime.now(timezone.utc) - timedelta(hours=1))],
    ])
    def test_no_matching_media_is_failure(self, client, recent):
        client.album_upload.side_effect = EXPOSE_404
        client.user_medias.return_value = recent
        result = mcp_server.post_carousel("weekly set", [{"photo_base64": _b64()}] * 2)
        assert result == {"success": False, "message": str(EXPOSE_404)}
        client.album_upload.assert_called_once()

    def test_failed_check_returns_the_upload_error(self, client):
        client.photo_upload.side_effect = EXPOSE_404
        client.user_medias.side_effect = RuntimeError("feed unavailable")
        result = mcp_server.post_photo("hello", photo_base64=_b64())
        assert result == {"success": False, "message": str(EXPOSE_404)}
        client.photo_upload.assert_called_once()
