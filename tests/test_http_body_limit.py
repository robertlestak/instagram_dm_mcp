"""Large base64 uploads over streamable-http.

The MCP SDK refuses request bodies over 4 MiB unless told otherwise, and fastmcp
has no way to tell it, so `mcp_server` raises the limit itself. These tests send
real requests to the real app, and fail if that limit is back at the default.
"""
import base64
import http.client
import json
import os
import random
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from mcp.server.streamable_http_manager import DEFAULT_MAX_REQUEST_BODY_SIZE

import mcp_server
from test_http_sessions import HEADERS, PROTOCOL, _result, server  # noqa: F401

MB = 1024 * 1024
MP4_HEADER = b"\x00\x00\x00\x18ftypmp42"


@pytest.fixture
def sent(server, monkeypatch):  # noqa: F811
    """The bytes of each video the fake Instagram client is asked to send."""
    videos = []

    class FakeInstagram:
        def direct_send_video(self, path, user_ids=None, thread_ids=None):
            videos.append(Path(path).read_bytes())
            return object()

    monkeypatch.setattr(mcp_server, "client", FakeInstagram())
    return videos


def _video(size: int) -> bytes:
    return MP4_HEADER + random.Random(size).randbytes(size - len(MP4_HEADER))


def _send_video(url: str, video: bytes) -> dict:
    response = httpx.post(url, timeout=60, headers={**HEADERS, "mcp-protocol-version": PROTOCOL}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "send_video_message", "arguments": {
            "thread_id": "1", "video_base64": base64.b64encode(video).decode(),
        }},
    })
    return json.loads(_result(response)["content"][0]["text"])


def _status_for_declared_size(url: str, size: int) -> int:
    """The answer to a POST that declares a size, without waiting for its body.

    The server refuses on the Content-Length alone and closes the connection, so
    a client still writing the body can miss the response.
    """
    target = urlsplit(url)
    connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
    try:
        connection.putrequest("POST", target.path)
        for name, value in {**HEADERS, "Content-Length": str(size)}.items():
            connection.putheader(name, value)
        connection.endheaders()
        return connection.getresponse().status
    finally:
        connection.close()


@pytest.mark.parametrize("size", [12 * MB, mcp_server.MAX_MEDIA_BYTES["video"]], ids=["12MB", "largest"])
def test_base64_video_reaches_instagram_intact(server, sent, size):  # noqa: F811
    video = _video(size)
    result = _send_video(server, video)
    assert result["success"] is True, result
    assert len(sent) == 1
    assert sent[0] == video, "the video changed on the way"


def test_body_over_the_limit_is_refused(server, sent):  # noqa: F811
    assert mcp_server.MAX_REQUEST_BODY_BYTES > DEFAULT_MAX_REQUEST_BODY_SIZE
    assert _status_for_declared_size(server, mcp_server.MAX_REQUEST_BODY_BYTES + 1) == 413
    assert sent == []


def test_limit_applies_to_the_server_main_starts(tmp_path):
    """Run mcp_server.py itself, so the limit is checked through mcp.run()."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Set but empty, so neither the environment nor a developer's .env signs it in.
    blank = ("INSTAGRAM_USERNAME", "INSTAGRAM_PASSWORD", "INSTAGRAM_TOTP_SEED", "INSTAGRAM_SESSIONID", "MCP_AUTH_TOKEN")
    env = {**os.environ, "HOME": str(tmp_path), **dict.fromkeys(blank, "")}
    process = subprocess.Popen(
        [sys.executable, mcp_server.__file__, "--transport", "streamable-http",
         "--host", "127.0.0.1", "--port", str(port), "--path", "/mcp"],
        env=env, cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, "server did not start"
                time.sleep(0.1)

        url = f"http://127.0.0.1:{port}/mcp"
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        response = httpx.post(
            url, content=ping.ljust(12 * MB), timeout=30, headers={**HEADERS, "mcp-protocol-version": PROTOCOL}
        )
        assert _result(response) == {}
        assert _status_for_declared_size(url, mcp_server.MAX_REQUEST_BODY_BYTES + 1) == 413
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.mark.parametrize("size", [100, 101, 102])
def test_media_over_its_own_limit_is_refused(monkeypatch, size):
    video = base64.b64encode(_video(size)).decode()
    monkeypatch.setitem(mcp_server.MAX_MEDIA_BYTES, "video", size)
    with mcp_server._media_file("video", "", "", video) as local:
        assert local.read_bytes() == _video(size)
        assert local.suffix == ".mp4"

    monkeypatch.setitem(mcp_server.MAX_MEDIA_BYTES, "video", size - 1)
    with pytest.raises(ValueError, match="larger than"):
        with mcp_server._media_file("video", "", "", video):
            pass


@pytest.mark.parametrize("tail", ["AA==AAAA", "A", "AA", "AA=", "AA\n=", "A*AA", "é"])
def test_malformed_base64_is_refused_in_any_piece(monkeypatch, tail):
    """Decoding in pieces accepts nothing that decoding the whole would not."""
    monkeypatch.setattr(mcp_server, "BASE64_CHUNK", 4)
    data = base64.b64encode(MP4_HEADER).decode() + tail
    with pytest.raises(ValueError):
        base64.b64decode(data, validate=True)
    with pytest.raises(ValueError, match="video_base64 is not valid base64"):
        with mcp_server._media_file("video", "", "", data):
            pass
