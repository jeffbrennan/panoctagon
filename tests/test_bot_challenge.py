from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import requests

from panoctagon.common import check_write_success, solve_bot_challenge
from panoctagon.models import ScrapingConfig


class _FakeSession:
    def __init__(self, follow_up_text: str = "<html><body>OK</body></html>") -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.gets: list[str] = []
        self._follow_up_text = follow_up_text

    def post(self, url: str, data: dict[str, Any], timeout: int = 30) -> requests.Response:
        self.posts.append((url, data))
        resp = requests.Response()
        resp.status_code = 204
        resp.url = url
        return resp

    def get(self, url: str, timeout: int = 30) -> requests.Response:
        self.gets.append(url)
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = self._follow_up_text.encode()
        return resp


def _make_response(url: str, body: str) -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp.url = url
    resp._content = body.encode()
    return resp


def test_solve_bot_challenge_handles_literal_target_format():
    body = """
    <html><body><p>Checking your browser…</p><script>
    var nonce="5c6b94f5fa7c2b02",
        target="00";
    xhr.open('POST',"/__c",true);
    </script></body></html>
    """
    session = _FakeSession()
    result = solve_bot_challenge(
        _make_response("http://www.ufcstats.com/statistics/events/completed?page=1", body),
        session,  # type: ignore[arg-type]
    )
    assert result.text == "<html><body>OK</body></html>"
    assert len(session.posts) == 1
    post_url, payload = session.posts[0]
    assert post_url == "http://www.ufcstats.com/__c"
    assert payload["nonce"] == "5c6b94f5fa7c2b02"
    digest = hashlib.sha256(f"{payload['nonce']}:{payload['n']}".encode()).hexdigest()
    assert digest.startswith("00")
    assert session.gets == ["http://www.ufcstats.com/statistics/events/completed?page=1"]


def test_solve_bot_challenge_handles_legacy_array_target_format():
    body = """
    <html><body><p>Checking your browser…</p><script>
    var nonce="abcdef1234567890";
    var target=new Array(2+1).join("0");
    xhr.open('POST', '/__challenge', true);
    </script></body></html>
    """
    session = _FakeSession()
    result = solve_bot_challenge(
        _make_response("http://www.ufcstats.com/event-details/abc", body),
        session,  # type: ignore[arg-type]
    )
    assert result.text == "<html><body>OK</body></html>"
    post_url, payload = session.posts[0]
    assert post_url == "http://www.ufcstats.com/__challenge"
    digest = hashlib.sha256(f"{payload['nonce']}:{payload['n']}".encode()).hexdigest()
    assert digest.startswith("00")


def test_solve_bot_challenge_passes_through_normal_pages():
    session = _FakeSession()
    resp = _make_response("http://www.ufcstats.com/statistics/events/completed", "<table></table>")
    assert solve_bot_challenge(resp, session) is resp  # type: ignore[arg-type]
    assert session.posts == []
    assert session.gets == []


def test_check_write_success_rejects_bot_challenge_page(tmp_path: Path):
    html_file = tmp_path / "challenge.html"
    html_file.write_text("<p>Checking your browser…</p>" + ("x" * 2048))
    config = ScrapingConfig(
        uid="test",
        base_url="http://www.ufcstats.com",
        base_dir=tmp_path,
        path=html_file,
        description="test",
    )
    assert check_write_success(config) == (False, "bot_challenge")
