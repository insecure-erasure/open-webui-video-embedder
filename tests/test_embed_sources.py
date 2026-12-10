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


# ─── VK: iframe only (progressive URLs are IP-bound) ──────────────────────

class TestVk:
    """yt-dlp's VK URLs carry `srcIp=`, so only the embed page can work."""

    @pytest.mark.parametrize("url,expected", [
        ("https://vk.com/video-178157222_456239081",
         "https://vk.com/video_ext.php?oid=-178157222&id=456239081"),
        ("https://m.vk.com/video-178157222_456239081",
         "https://vk.com/video_ext.php?oid=-178157222&id=456239081"),
        ("https://vk.com/video_ext.php?oid=-200318378&id=456239388",
         "https://vk.com/video_ext.php?oid=-200318378&id=456239388"),
        ("https://vk.com/video_ext.php?oid=-1&id=2&hash=abc",
         "https://vk.com/video_ext.php?oid=-1&id=2"),
        # a second domain, and the z= links the site's own buttons produce
        ("https://vkvideo.ru/video-178157222_456239081",
         "https://vkvideo.ru/video_ext.php?oid=-178157222&id=456239081"),
        ("https://vk.com/video?z=video-178157222_456239081",
         "https://vk.com/video_ext.php?oid=-178157222&id=456239081"),
        ("https://vk.com/videos-178157222?z=video-178157222_456239081",
         "https://vk.com/video_ext.php?oid=-178157222&id=456239081"),
        # clips have their own embed route
        ("https://vk.com/clip-178157222_456239081",
         "https://vk.com/clip_ext.php?oid=-178157222&clip=456239081"),
        # user-owned video: positive oid, no dash to lose
        ("https://vk.com/video1234567_456239017",
         "https://vk.com/video_ext.php?oid=1234567&id=456239017"),
    ])
    def test_resolves_to_the_embed_page(self, url, expected):
        from video_embedder import _resolve_vk_iframe
        assert _resolve_vk_iframe(url) == expected

    def test_the_sign_of_oid_is_never_eaten(self):
        # `-` in video-<oid>_<vid> is the sign of oid, not a separator.
        # Losing it addresses a different owner's video.
        from video_embedder import _resolve_vk_iframe
        assert "oid=-178157222" in _resolve_vk_iframe("https://vk.com/video-178157222_456239081")

    def test_does_not_use_ytdlp(self):
        # A <video> with yt-dlp's IP-bound URL 403s in the viewer's browser.
        with patch("video_embedder._run_ytdlp",
                   side_effect=AssertionError("VK must not go through yt-dlp")), \
             patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": None,
                                 "warnings": ["no player marker in the static HTML"]}):
            result = _process_url("https://vk.com/video-178157222_456239081")
        assert "error" not in result
        assert result["embed_url"] == "https://vk.com/video_ext.php?oid=-178157222&id=456239081"
        assert result["strategy"] == "iframe-resolved"

    def test_non_vk_lookalike_is_not_captured(self):
        from video_embedder import _resolve_vk_iframe
        assert _resolve_vk_iframe("https://notvk.com/video-1_2") is None
        assert _resolve_vk_iframe("https://vk.com.evil.example/video-1_2") is None

    @pytest.mark.parametrize("url", [
        "https://vk.com/durov",
        "https://vkvideo.ru/",
        "https://vk.com/video_ext.php?oid=-1",
    ])
    def test_vk_without_ids_errors_instead_of_using_ytdlp(self, url):
        # The one outcome that must never happen again: yt-dlp's VK mp4 with
        # `srcIp=` shipped as a <video>, which 403s in the viewer's browser.
        with patch("video_embedder._run_ytdlp",
                   side_effect=AssertionError("VK must never reach yt-dlp")):
            result = _process_url(url)
        assert "error" in result
        assert result["strategy"] == "unembeddable-host"
        assert "video ids" in result["error"]


# ─── ukdevilz: its own CDN, referrer-locked the other way ─────────────────

UKDEVILZ_PAGE = '''<script>
player.setup({"playlist":[{"file": "https://cdn.pvvstream.pro/videos/-178157222/456239081/vid_720p.mp4?rs=720000\\u0026rb=5592405\\u0026secure=t0VK%3D%3D%2C1796948381"},
                          {"file": "https://cdn.pvvstream.pro/videos/-178157222/456239081/vid_240p.mp4?rs=240000\\u0026rb=1864135\\u0026secure=x%3D%3D%2C1796948381"}]});
"file": "https://tr.pvvstream.pro/videos/-197424995/456239151/tr_240p.mp4?secure=y%2C1796964741"
</script>'''


class TestUkdevilz:
    def _process(self, monkeypatch, body=UKDEVILZ_PAGE):
        monkeypatch.setattr(
            "video_embedder._fetch_embed_page",
            lambda url: (200, url, body),
        )
        return _process_url("https://ukdevilz.com/watch/-178157222_456239081")

    def test_embeds_highest_quality_mp4(self, monkeypatch):
        result = self._process(monkeypatch)
        assert "error" not in result
        html_ = result["embed_html"]
        assert "vid_720p.mp4" in html_
        assert "vid_240p.mp4" not in html_
        assert "&amp;rb=" in html_, "escaped \\u0026 must become a real query separator"

    def test_never_rendered_as_a_bare_url(self, monkeypatch):
        result = self._process(monkeypatch)
        assert result["render_required"] == "html-document"
        assert result["embed_url"] is None

    def test_reports_the_token_expiry(self, monkeypatch):
        result = self._process(monkeypatch)
        assert result["metadata"]["quality"] == "720p"
        assert any("expires at 2026-12-11" in w for w in result["probe"]["warnings"])

    def test_ignores_files_belonging_to_other_videos(self, monkeypatch):
        # The page lists many other videos' files; only this one is wanted.
        other_only = '"file": "https://tr.pvvstream.pro/videos/-197424995/456239151/tr_240p.mp4?secure=y%2C1796964741"'
        result = self._process(monkeypatch, body=other_only)
        assert "error" in result
        assert "no playable stream" in result["error"]

    def test_missing_stream_is_an_error_not_a_black_frame(self, monkeypatch):
        result = self._process(monkeypatch, body="<html>layout changed</html>")
        assert "error" in result
        assert result["strategy"] == "video-resolved"


# ─── VK: the access hash from the embed bootstrap ─────────────────────────

VK_BOOTSTRAP = '''<script> window.cur.apiPrefetchCache = [
 {"method":"video.getPlayerConfig","request":{"module":"embed"},"version":"5.291","response":{"config":{"core":{}}}},
 {"method":"video.getHashes","request":{"video":"-178157222_456239081"},"version":"5.291","response":{"csrf":"765f60c9e9c39b0d4f","video":"a36d6392179a05bfec783028a11f4e4b"}}
];
window.apiPrefetchReadyResolve();
</script>'''


class TestVkHash:
    def test_extracts_the_hash(self):
        from video_embedder import _vk_video_hash
        assert _vk_video_hash(VK_BOOTSTRAP) == "a36d6392179a05bfec783028a11f4e4b"

    @pytest.mark.parametrize("body", [
        "<html>no bootstrap</html>",
        "apiPrefetchCache = [",
        'apiPrefetchCache = [{"method":"video.getHashes","response":{"video":"not-hex"}}]',
        'apiPrefetchCache = [{"method":"video.getPlayerConfig","response":{"video":"a36d6392179a05bfec783028a11f4e4b"}}]',
    ])
    def test_missing_or_odd_bootstrap(self, body):
        from video_embedder import _vk_video_hash
        assert _vk_video_hash(body) is None

    def test_embed_url_gets_the_hash_appended(self):
        with patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": None,
                                 "video_hash": "a36d6392179a05bfec783028a11f4e4b",
                                 "warnings": []}), \
             patch("video_embedder._run_ytdlp", side_effect=AssertionError("no yt-dlp")):
            result = _process_url("https://vk.com/video-178157222_456239081")
        assert result["embed_url"] == (
            "https://vk.com/video_ext.php?oid=-178157222&id=456239081"
            "&hash=a36d6392179a05bfec783028a11f4e4b"
        )
        assert "hash=a36d6392179a05bfec783028a11f4e4b" in result["embed_html"]

    def test_hash_is_not_appended_to_other_hosts(self):
        with patch("video_embedder._probe_embed",
                   return_value={"http_status": 200, "final_url": "", "player_detected": True,
                                 "video_hash": "a36d6392179a05bfec783028a11f4e4b",
                                 "warnings": []}):
            result = _process_url("https://www.eporner.com/video-9e5hw5gmbQe/x/")
        assert "hash=" not in result["embed_url"]

    def test_probe_flags_vk_as_server_side_unverifiable(self, monkeypatch):
        monkeypatch.setattr("video_embedder._fetch_embed_page",
                            lambda url: (200, url, VK_BOOTSTRAP))
        probe = _probe_embed("https://vk.com/video_ext.php?oid=-1&id=2")
        assert probe["player_detected"] is None
        assert probe["video_hash"] == "a36d6392179a05bfec783028a11f4e4b"
        assert any("cannot be judged from here" in w for w in probe["warnings"])
        assert any("Видео недоступно" in w for w in probe["warnings"]), (
            "the age-gate limitation must be stated for every VK embed"
        )

    def test_probe_does_not_add_the_note_for_other_hosts(self, monkeypatch):
        monkeypatch.setattr("video_embedder._fetch_embed_page",
                            lambda url: (200, url, VK_BOOTSTRAP))
        probe = _probe_embed("https://www.eporner.com/embed/9e5hw5gmbQe/")
        assert "video_hash" not in probe
