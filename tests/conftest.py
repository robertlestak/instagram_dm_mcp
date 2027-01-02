import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import mcp_server  # noqa: E402
import rate_limiter  # noqa: E402


@pytest.fixture(autouse=True)
def rate_limit_state(tmp_path, monkeypatch):
    """Point the counters at a fresh file and skip the jitter sleep."""
    state = tmp_path / "rate-limits.json"
    monkeypatch.setattr(rate_limiter, "_STATE_PATH", state)
    monkeypatch.setattr(rate_limiter, "_LOCK_PATH", state.with_name(state.name + ".lock"))
    monkeypatch.setattr(rate_limiter, "_PERSISTENCE_OK", True)
    monkeypatch.setattr(rate_limiter, "_MEMORY_STATE", {})
    monkeypatch.setattr(rate_limiter.time, "sleep", lambda _seconds: None)
    for var in (
        "IG_RATE_LIMIT_FEED_PUBLISH_PER_10_MINUTES",
        "IG_RATE_LIMIT_FEED_PUBLISH_PER_DAY",
        "IG_RATE_LIMIT_STORY_PUBLISH_PER_5_MINUTES",
        "IG_RATE_LIMIT_STORY_PUBLISH_PER_DAY",
    ):
        monkeypatch.delenv(var, raising=False)
    return state


@pytest.fixture
def client(monkeypatch):
    """Replace the instagrapi client, so no test can reach Instagram."""
    fake = MagicMock()
    media = MagicMock(id="3100000000000000001_42", code="DAbCdEfGhIj")
    fake.photo_upload.return_value = media
    fake.album_upload.return_value = media
    story = MagicMock(id="3200000000000000002_42", code="DStOrYcOdE1")
    fake.photo_upload_to_story.return_value = story
    fake.video_upload_to_story.return_value = story
    fake.clip_upload.return_value = MagicMock(
        id="3400000000000000004_42", pk="3400000000000000004", code="DReElCoDe01"
    )
    monkeypatch.setattr(mcp_server, "client", fake)
    return fake
