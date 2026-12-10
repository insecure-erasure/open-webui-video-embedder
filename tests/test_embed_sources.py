"""Tests for the two pieces that decide *whether* an embed is worth shipping:

  - `_resolve_embed_url`   page URL -> embed URL, without yt-dlp
  - `_probe_embed` / `_classify_embed_page`   what the server actually served

No network: `_fetch_embed_page` is faked or monkeypatched.
"""

from unittest.mock import patch

import pytest

from video_embedder import (
    _classify_embed_page,
    _fetch_embed_page,
    _process_url,
    _probe_embed,
    _resolve_embed_url,
)


# ─── Resolver: page URL -> embed URL ──────────────────────────────────────

class TestResolveEmbedUrl:
    def test_xvideos_token(self):
        assert _resolve_embed_url(
            "https://www.xvideos.com/video.olieode3ac4/some-slug-here"
        ) == "https://www.xvideos.com/embedframe/olieode3ac4"

    def test_xvideos_token_beats_numeric_id(self):
        # Newer pages carry both: /video.<token>/<numeric>/. The embed route
        # wants the token — the numeric id serves a "video deleted" page.
        assert _resolve_embed_url(
            "https://www.xvideos.com/video.olieode3ac4/60495532/some-slug"
        ) == "https://www.xvideos.com/embedframe/olieode3ac4"

    def test_xvideos_legacy_numeric(self):
        assert _resolve_embed_url(
            "https://www.xvideos.com/video12345678/some-slug"
        ) == "https://www.xvideos.com/embedframe/12345678"

    def test_xvideos_already_embed(self):
        assert _resolve_embed_url(
            "https://www.xvideos.com/embedframe/olieode3ac4"
        ) == "https://www.xvideos.com/embedframe/olieode3ac4"

    def test_eporner(self):
        assert _resolve_embed_url(
            "https://www.eporner.com/video-9e5hw5gmbQe/some-title/"
        ) == "https://www.eporner.com/embed/9e5hw5gmbQe/"

    def test_eporner_already_embed(self):
        assert _resolve_embed_url(
            "https://www.eporner.com/embed/9e5hw5gmbQe/"
        ) == "https://www.eporner.com/embed/9e5hw5gmbQe/"

    def test_xnxx(self):
        assert _resolve_embed_url(
            "https://www.xnxx.com/video-h5b8d0f/some-slug"
        ) == "https://www.xnxx.com/embedframe/h5b8d0f"

    def test_porntrex(self):
        assert _resolve_embed_url(
            "https://www.porntrex.com/video/3440060/some-slug/"
        ) == "https://www.porntrex.com/embed/3440060"

    def test_okru_with_and_without_www(self):
        assert _resolve_embed_url("https://ok.ru/video/1234567890123") == (
            "https://ok.ru/videoembed/1234567890123"
        )
        assert _resolve_embed_url("https://www.ok.ru/video/1234567890123") == (
            "https://ok.ru/videoembed/1234567890123"
        )

    def test_okru_already_embed(self):
        assert _resolve_embed_url("https://ok.ru/videoembed/1234567890123") == (
            "https://ok.ru/videoembed/1234567890123"
        )

    @pytest.mark.parametrize("url", [
        "https://vimeo.com/1084537",
        "https://www.dailymotion.com/video/x9yfz8u",
        "https://example.com/video.olieode3ac4/slug",
        "https://notxvideos.com/video.olieode3ac4/slug",
        "https://www.xvideos.com.evil.example/video.olieode3ac4/slug",
        "not a url",
        "",
    ])
    def test_unknown_or_lookalike_hosts(self, url):
        assert _resolve_embed_url(url) is None


# ─── Probe: what did the server serve? ────────────────────────────────────

class TestClassifyEmbedPage:
    def test_player_marker_detected(self):
        probe = _classify_embed_page(200, "<video id='EPvideo' class='video-js'></video>")
        assert probe["player_detected"] is True
        assert probe["warnings"] == []

    def test_kt_player_marker_detected(self):
        # JS-built players leave no <video> tag in the static HTML
        probe = _classify_embed_page(200, "var kt_player = {}; flashvars: {}")
        assert probe["player_detected"] is True

    def test_deleted_video_page(self):
        probe = _classify_embed_page(200, "<body><h3>This video has been deleted</h3></body>")
        assert probe["player_detected"] is False
        assert any("unavailable" in w for w in probe["warnings"])

    def test_redirect_to_error_page(self):
        probe = _classify_embed_page(200, "<html>embed404</html>")
        assert probe["player_detected"] is False

    def test_no_marker_is_unknown_not_broken(self):
        probe = _classify_embed_page(200, "<html><body>nothing here</body></html>")
        assert probe["player_detected"] is None
        assert any("JS" in w for w in probe["warnings"])

    def test_non_2xx_is_not_a_player(self):
        assert _classify_embed_page(403, "")["player_detected"] is False
        assert _classify_embed_page(404, "whatever")["player_detected"] is False

    def test_bare_player_word_is_not_a_marker(self):
        # An invalid ok.ru embed answers 200 with 33 KB that mentions "player"
        # once: matching that word would report a dead page as a live player.
        probe = _classify_embed_page(200, "<html>var player = 1; error;</html>")
        assert probe["player_detected"] is None

    def test_4xx_carries_no_js_hint_noise(self):
        probe = _classify_embed_page(403, "")
        assert probe["player_detected"] is False
        assert probe["warnings"] == []

    def test_unreachable_page(self):
        probe = _classify_embed_page(None, "")
        assert probe["http_status"] is None
        assert probe["player_detected"] is None
        assert any("failed" in w for w in probe["warnings"])


class TestProbeEmbed:
    def test_reports_final_url_on_redirect(self, monkeypatch):
        monkeypatch.setattr(
            "video_embedder._fetch_embed_page",
            lambda url: (200, "https://example.com/embed404/1/", "<video>"),
        )
        probe = _probe_embed("https://example.com/embed/1/")
        assert probe["final_url"] == "https://example.com/embed404/1/"
        assert any("redirected" in w for w in probe["warnings"])

    def test_no_redirect_warning_when_url_is_stable(self, monkeypatch):
        monkeypatch.setattr(
            "video_embedder._fetch_embed_page", lambda url: (200, url, "<video>")
        )
        assert _probe_embed("https://example.com/embed/1")["warnings"] == []


class TestFetchEmbedPage:
    def test_sends_a_browser_user_agent(self):
        captured = {}

        class _FakeResponse:
            status_code = 200
            url = "https://example.com/embed/1"
            text = "<video>"

        class _FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, url):
                return _FakeResponse()

        with patch("video_embedder.httpx.Client", _FakeClient):
            status, final_url, body = _fetch_embed_page("https://example.com/embed/1")

        assert status == 200
        assert final_url == "https://example.com/embed/1"
        assert body == "<video>"
        user_agent = captured["headers"]["User-Agent"]
        assert "Mozilla/5.0" in user_agent
        assert captured["follow_redirects"] is True

    def test_network_failure_is_reported_not_raised(self):
        with patch("video_embedder.httpx.Client", side_effect=RuntimeError("boom")):
            status, final_url, body = _fetch_embed_page("https://example.com/embed/1")
        assert status is None
        assert body == ""
        assert final_url == "https://example.com/embed/1"


# ─── Resolver path inside _process_url ────────────────────────────────────

class TestResolvedIframePath:
    URL = "https://www.eporner.com/video-9e5hw5gmbQe/some-title/"

    def test_builds_embed_without_ytdlp(self):
        with patch("video_embedder._run_ytdlp",
                   side_effect=AssertionError("yt-dlp must not be called")), \
             patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": True, "warnings": []}):
            result = _process_url(self.URL)

        assert "error" not in result
        assert result["embed_url"] == "https://www.eporner.com/embed/9e5hw5gmbQe/"
        assert result["strategy"] == "iframe-resolved"
        assert 'src="https://www.eporner.com/embed/9e5hw5gmbQe/"' in result["embed_html"]
        assert 'data-ar="16/9"' in result["embed_html"]

    @pytest.mark.parametrize("code,phrase", [
        (403, "Forbidden"),
        (404, "Not Found"),
    ])
    def test_probe_4xx_is_an_error(self, code, phrase):
        with patch("video_embedder._probe_embed",
                   return_value={"http_status": code, "final_url": "", "player_detected": False, "warnings": []}):
            result = _process_url(self.URL)
        assert "error" in result
        assert f"HTTP {code} {phrase}" in result["error"]
        assert result["probe"]["http_status"] == code

    def test_deleted_video_is_an_error_not_a_black_frame(self):
        with patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": False, "warnings": []}):
            result = _process_url(self.URL)
        assert "error" in result
        assert "no playable video" in result["error"]

    def test_undetectable_player_is_still_embedded(self):
        # Unknown != broken: a JS-built player leaves no static marker.
        with patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": None,
                                 "warnings": ["no player marker in the static HTML"]}):
            result = _process_url(self.URL)
        assert "error" not in result
        assert result["embed_url"].endswith("/embed/9e5hw5gmbQe/")

    def test_probe_can_be_disabled(self):
        with patch("video_embedder._probe_embed", side_effect=AssertionError("must not probe")):
            result = _process_url(self.URL, probe=False)
        assert "error" not in result
        assert result["probe"] is None

    def test_unresolvable_host_falls_through_to_ytdlp(self):
        with patch("video_embedder._run_ytdlp", return_value=(None, "HTTP Error 410: Gone")) as m:
            result = _process_url("https://vimeo.com/1084537")
        assert "error" in result
        m.assert_called_once()
