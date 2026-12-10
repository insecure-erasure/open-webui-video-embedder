"""Tests for _process_url with mocked yt-dlp — simulates every code path.

All fixtures use real, existing video IDs from supported sites.

Covers:
  - Iframe path  (sites with known embed URLs)
  - Direct MP4   (Vimeo — direct HTTPS MP4 formats)
  - HLS stream   (Dailymotion — only HLS/m3u8 formats)
  - Webm direct  (Dailymotion — webm format available)
  - No embed     (only mhtml format -> no embed HTML)
  - Error        (yt-dlp returns None)
  - HTTP errors  (401/403/404/410 from yt-dlp or stream HEAD)
"""

from unittest.mock import patch

import pytest

from video_embedder import _process_url


@pytest.fixture(autouse=True)
def _mock_stream_check():
    """No network in tests: direct-stream embeds assume the stream is healthy."""
    with patch("video_embedder._verify_stream", return_value=200):
        yield


@pytest.fixture(autouse=True)
def _mock_embed_probe():
    """No network in tests: the embed page probe assumes a healthy player page."""
    with patch(
        "video_embedder._probe_embed",
        return_value={
            "http_status": 200,
            "final_url": "",
            "player_detected": True,
            "warnings": [],
        },
    ):
        yield


# ─── Fixtures: real video data ────────────────────────────────────────────

@pytest.fixture
def iframe_data():
    """Site with a known embed URL and direct MP4 formats."""
    return {
        "id": "reflectingwellinformedgordonsetter",
        "extractor": "RedGifs",
        "title": "Bikini Micro Bikini SFW TikTok",
        "webpage_url": "https://redgifs.com/watch/reflectingwellinformedgordonsetter",
        "webpage_url_domain": "redgifs.com",
        "url": "https://media.redgifs.com/ReflectingWellinformedGordonsetter.mp4",
        "duration": 8, "view_count": 339535,
        "uploader": "marilyn_merlot", "width": 1080, "height": 1920,
        "formats": [
            {"ext": "mp4", "protocol": "https", "height": 480,
             "url": "https://media.redgifs.com/ReflectingWellinformedGordonsetter-mobile.mp4"},
            {"ext": "mp4", "protocol": "https", "height": 1920,
             "url": "https://media.redgifs.com/ReflectingWellinformedGordonsetter.mp4"},
        ],
    }


@pytest.fixture
def direct_mp4_data():
    """Vimeo — Big Buck Bunny (vimeo.com/1084537), Creative Commons licensed."""
    return {
        "id": "1084537", "extractor": "vimeo",
        "title": "Big Buck Bunny",
        "webpage_url": "https://vimeo.com/1084537",
        "webpage_url_domain": "vimeo.com",
        "url": "https://player.vimeo.com/progressive_redirect/1084537/720p.mp4",
        "duration": 634,
        "formats": [
            {"ext": "mp4", "protocol": "https", "height": 720,
             "url": "https://player.vimeo.com/progressive_redirect/1084537/720p.mp4"},
            {"ext": "mp4", "protocol": "https", "height": 1080,
             "url": "https://player.vimeo.com/progressive_redirect/1084537/1080p.mp4"},
        ],
    }


@pytest.fixture
def hls_only_data():
    """Dailymotion — Big Buck Bunny 60fps (dailymotion.com/video/x9yfz8u). All formats are HLS."""
    return {
        "id": "x9yfz8u", "extractor": "dailymotion",
        "title": "Big Buck Bunny | Official Blender Foundation Short Film (HD, 60fps)",
        "webpage_url": "https://www.dailymotion.com/video/x9yfz8u",
        "webpage_url_domain": "dailymotion.com",
        "url": "https://vod3.cf.dmcdn.net/sec2(x9yfz8u)/video.m3u8",
        "duration": 634,
        "formats": [
            {"ext": "mp4", "protocol": "m3u8_native", "height": 720,
             "url": "https://vod3.cf.dmcdn.net/sec2(x9yfz8u_720)/video.m3u8"},
            {"ext": "mp4", "protocol": "m3u8_native", "height": 1080,
             "url": "https://vod3.cf.dmcdn.net/sec2(x9yfz8u_1080)/video.m3u8"},
        ],
    }


@pytest.fixture
def direct_webm_data():
    """Dailymotion — Big Buck Bunny (dailymotion.com/video/x24fho2). Lower-res webm + HLS."""
    return {
        "id": "x24fho2", "extractor": "dailymotion",
        "title": "Big Buck Bunny - Blender Foundation",
        "webpage_url": "https://www.dailymotion.com/video/x24fho2",
        "webpage_url_domain": "dailymotion.com",
        "url": "https://vod3.cf.dmcdn.net/sec2(x24fho2)/video.m3u8",
        "duration": 634,
        "formats": [
            {"ext": "webm", "protocol": "https", "height": 360,
             "url": "https://www.dailymotion.com/cdn/x24fho2.webm"},
            {"ext": "mp4", "protocol": "m3u8_native", "height": 720,
             "url": "https://vod3.cf.dmcdn.net/sec2(x24fho2_720)/video.m3u8"},
        ],
    }


@pytest.fixture
def no_usable_formats_data():
    return {
        "id": "weird987", "extractor": "generic",
        "title": "Some obscure stream",
        "webpage_url": "https://example.com/weird987",
        "webpage_url_domain": "example.com",
        "url": None, "duration": None,
        "formats": [{"ext": "mhtml", "protocol": "mhtml", "height": 9999}],
    }


# ─── Helpers ──────────────────────────────────────────────────────────────

def assert_iframe_html(html: str, *, embed_url: str, title: str, ar: str = "9/16"):
    assert "iframe" in html
    assert f'src="{embed_url}"' in html
    assert f'data-ar="{ar}"' in html
    assert "allowfullscreen" in html


def assert_video_html(html: str, *, video_url: str, ar: str = "16/9"):
    assert "video" in html
    assert "controls" in html
    assert f'src="{video_url}"' in html
    assert f'data-ar="{ar}"' in html


# ─── Tests: iframe path ──────────────────────────────────────────────────

class TestIframePath:
    def test_returns_iframe_html(self, iframe_data):
        with patch("video_embedder._run_ytdlp", return_value=(iframe_data, None)):
            result = _process_url("https://redgifs.com/watch/reflectingwellinformedgordonsetter")

        assert "error" not in result
        assert_iframe_html(
            result["embed_html"],
            embed_url="https://www.redgifs.com/ifr/reflectingwellinformedgordonsetter",
            title="Bikini Micro Bikini SFW TikTok",
            ar="9/16",
        )

    def test_metadata_has_title_and_urls(self, iframe_data):
        with patch("video_embedder._run_ytdlp", return_value=(iframe_data, None)):
            result = _process_url("https://redgifs.com/watch/reflectingwellinformedgordonsetter")

        meta = result["metadata"]
        assert meta["title"] == "Bikini Micro Bikini SFW TikTok"
        assert meta["webpage_url"] == "https://redgifs.com/watch/reflectingwellinformedgordonsetter"
        assert meta["stream_url"] == "https://media.redgifs.com/ReflectingWellinformedGordonsetter.mp4"


# ─── Tests: direct MP4 (Vimeo) ──────────────────────────────────────────

class TestDirectMp4Path:
    def test_returns_video_html(self, direct_mp4_data):
        with patch("video_embedder._run_ytdlp", return_value=(direct_mp4_data, None)):
            result = _process_url("https://vimeo.com/1084537")

        assert "error" not in result
        assert_video_html(result["embed_html"], video_url="https://player.vimeo.com/progressive_redirect/1084537/1080p.mp4", ar="16/9")
        assert result["metadata"]["title"] == "Big Buck Bunny"


# ─── Tests: HLS (Dailymotion) ────────────────────────────────────────────

class TestHlsPath:
    def test_returns_hls_video_html(self, hls_only_data):
        with patch("video_embedder._run_ytdlp", return_value=(hls_only_data, None)):
            result = _process_url("https://www.dailymotion.com/video/x9yfz8u")

        assert "error" not in result
        assert_video_html(
            result["embed_html"],
            video_url="https://vod3.cf.dmcdn.net/sec2(x9yfz8u_1080)/video.m3u8",
            ar="16/9",
        )
        assert result["metadata"]["title"] == "Big Buck Bunny | Official Blender Foundation Short Film (HD, 60fps)"


# ─── Tests: webm (Dailymotion) ───────────────────────────────────────────

class TestWebmPath:
    def test_returns_video_html(self, direct_webm_data):
        with patch("video_embedder._run_ytdlp", return_value=(direct_webm_data, None)):
            result = _process_url("https://www.dailymotion.com/video/x24fho2")

        assert "error" not in result
        # Picks HLS (720p) over webm (360p) — higher resolution wins
        assert_video_html(
            result["embed_html"],
            video_url="https://vod3.cf.dmcdn.net/sec2(x24fho2_720)/video.m3u8",
            ar="16/9",
        )
        assert result["metadata"]["title"] == "Big Buck Bunny - Blender Foundation"


# ─── Tests: no usable formats ────────────────────────────────────────────

class TestNoUsableFormats:
    def test_returns_empty_embed_html(self, no_usable_formats_data):
        with patch("video_embedder._run_ytdlp", return_value=(no_usable_formats_data, None)):
            result = _process_url("https://example.com/weird987")

        assert "error" not in result
        assert result["embed_html"] == ""


# ─── Tests: YouTube fast-path (no yt-dlp) ─────────────────────────────────

class TestYouTubeFastPath:
    def test_watch_url(self):
        result = _process_url("https://www.youtube.com/watch?v=hb5fsQyvFF4")
        assert "error" not in result
        assert 'src="https://www.youtube.com/embed/hb5fsQyvFF4?rel=0"' in result["embed_html"]
        assert 'data-ar="16/9"' in result["embed_html"]
        assert "autoplay=1" not in result["embed_html"], "no autoplay parameter"

    def test_youtu_be(self):
        result = _process_url("https://youtu.be/hb5fsQyvFF4")
        assert 'src="https://www.youtube.com/embed/hb5fsQyvFF4?rel=0"' in result["embed_html"]
        assert result["metadata"]["stream_url"] == "https://www.youtube.com/watch?v=hb5fsQyvFF4"

    def test_shorts(self):
        result = _process_url("https://www.youtube.com/shorts/hb5fsQyvFF4")
        assert "youtube.com/embed/hb5fsQyvFF4" in result["embed_html"]

    def test_does_not_call_ytdlp(self):
        with patch("video_embedder._run_ytdlp", side_effect=AssertionError("yt-dlp must not be called for YouTube")) as m:
            result = _process_url("https://www.youtube.com/watch?v=hb5fsQyvFF4")
        assert "error" not in result
        m.assert_not_called()

    def test_unrecognizable_youtube_url_falls_back_to_ytdlp(self):
        # No ID pattern matched -> falls through to yt-dlp (mocked here)
        with patch("video_embedder._run_ytdlp", return_value=(None, "HTTP Error 410: Gone")) as m:
            result = _process_url("https://www.youtube.com/@channel")
        assert "error" in result
        m.assert_called_once()


# ─── Tests: HTTP error handling (401/403/404/410) ─────────────────────────

class TestHttpErrors:
    @pytest.mark.parametrize("code,phrase", [
        (401, "Unauthorized"),
        (403, "Forbidden"),
        (404, "Not Found"),
        (410, "Gone"),
    ])
    def test_ytdlp_error_with_status(self, code, phrase):
        from video_embedder import _YtDlpError

        with patch("video_embedder._run_ytdlp",
                   return_value=(None, _YtDlpError(f"HTTP Error {code}", http_status=code))):
            result = _process_url("https://example.com/video")
        assert "error" in result
        assert f"HTTP {code} {phrase}" in result["error"]

    def test_ytdlp_error_without_status_keeps_raw_message(self):
        # Backwards-compatible: plain string errors (as older mocks do)
        with patch("video_embedder._run_ytdlp", return_value=(None, "HTTP Error 410: Gone")):
            result = _process_url("https://example.com/broken")
        assert "410" in result["error"]

    @pytest.mark.parametrize("code", [401, 403, 404, 410])
    def test_stream_check_rejects_dead_stream(self, code, direct_mp4_data):
        # Override the autouse 200 mock: the stream HEAD returns a 4xx
        with patch("video_embedder._run_ytdlp", return_value=(direct_mp4_data, None)), \
             patch("video_embedder._verify_stream", return_value=code):
            result = _process_url("https://vimeo.com/1084537")
        assert "error" in result
        assert str(code) in result["error"]

    def test_stream_check_unreachable_embeds_anyway(self, direct_mp4_data):
        # Check failure (None) is NOT a confirmed 4xx -> embed proceeds
        with patch("video_embedder._run_ytdlp", return_value=(direct_mp4_data, None)), \
             patch("video_embedder._verify_stream", return_value=None):
            result = _process_url("https://vimeo.com/1084537")
        assert "error" not in result
        assert "video" in result["embed_html"]

    def test_iframe_path_skips_stream_check(self, iframe_data):
        # Platform iframes do not HEAD-check the stream
        with patch("video_embedder._verify_stream", side_effect=AssertionError("must not be called")) as m:
            result = _process_url("https://redgifs.com/watch/reflectingwellinformedgordonsetter")
        assert "error" not in result
        m.assert_not_called()

    def test_youtube_fastpath_skips_stream_check(self):
        with patch("video_embedder._verify_stream", side_effect=AssertionError("must not be called")) as m:
            result = _process_url("https://www.youtube.com/watch?v=hb5fsQyvFF4")
        assert "error" not in result
        m.assert_not_called()


# ─── Tests: embed_videos responses (informative, no emojis) ───────────────

import asyncio

from fastapi.responses import HTMLResponse

from video_embedder import Tools, _YtDlpError


class TestEmbedVideosResponses:
    def _run(self, tool, urls, *, mock_results):
        with patch("video_embedder._process_url", side_effect=mock_results):
            return asyncio.run(tool.embed_videos(urls))

    def test_no_urls(self):
        tool = Tools()
        result = self._run(tool, [], mock_results=[])
        assert result == "embed_videos: no URLs provided"
        assert not any(ch in result for ch in "❌⚠️✅")

    def test_all_fail_returns_informative_summary(self):
        tool = Tools()
        results = [
            {"error": "HTTP 410 Gone"},
            {"error": "HTTP 403 Forbidden"},
        ]
        urls = ["https://a.example/v1", "https://b.example/v2"]
        result = self._run(tool, urls, mock_results=results)
        assert result.startswith("None of the 2 videos could be embedded:")
        assert "[1] https://a.example/v1: HTTP 410 Gone" in result
        assert "[2] https://b.example/v2: HTTP 403 Forbidden" in result
        assert not any(ch in result for ch in "❌⚠️✅")

    def test_all_fail_no_playable_format(self):
        tool = Tools()
        results = [{"embed_html": "", "metadata": {}}]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        assert "None of the 1 videos could be embedded:" in result
        assert "no playable format" in result

    def test_partial_success_returns_html_response(self):
        tool = Tools()
        results = [
            {"embed_html": "<div class=\"player\"></div>", "metadata": {}},
            {"error": "HTTP 404 Not Found"},
        ]
        result = self._run(tool, ["https://a.example/v1", "https://b.example/v2"], mock_results=results)
        response, report = result
        assert isinstance(response, HTMLResponse)
        assert report["status"] == "partial"
        assert [row["status"] for row in report["results"]] == ["ok", "failed"]
        assert report["results"][1]["error"] == "HTTP 404 Not Found"

    def test_all_succeed_returns_html_response(self):
        tool = Tools()
        results = [{"embed_html": "<div class=\"player\"></div>", "metadata": {}}]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        response, report = result
        assert isinstance(response, HTMLResponse)
        assert report["status"] == "ok"
        assert response.headers["Content-Disposition"] == "inline"

    def test_diagnostics_off_returns_bare_html_response(self):
        tool = Tools()
        tool.valves = tool.Valves(diagnostics=False)
        results = [{"embed_html": "<div class=\"player\"></div>", "metadata": {}}]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        assert isinstance(result, HTMLResponse)

    def test_report_exposes_the_stream_url_for_video_embeds(self):
        # <video> embeds have no iframe URL: the report must still give the
        # source so it can be opened on its own (CDN vs render).
        tool = Tools()
        results = [{
            "embed_html": "<div class=\"player\"></div>",
            "embed_url": None,
            "strategy": "video-resolved",
            "metadata": {"stream_url": "https://cdn.example/v.mp4?secure=abc"},
        }]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        _, report = result
        assert report["results"][0]["stream_url"] == "https://cdn.example/v.mp4?secure=abc"

    def test_report_flags_html_document_as_referrerless(self):
        tool = Tools()
        results = [{"embed_url": "https://a.example/embed/1", "embed_html": "<div></div>"}]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        _, report = result
        row = report["results"][0]
        assert row["render"] == "html-document"
        assert any("no Referer" in w for w in row["warnings"])

    def test_ytdlp_error_object_used_in_summary(self):
        # _process_url returns the _YtDlpError message in the error string
        tool = Tools()
        err = _YtDlpError("HTTP Error 410", http_status=410)
        results = [{"error": err.message}]
        result = self._run(tool, ["https://a.example/v1"], mock_results=results)
        assert "HTTP Error 410" in result


class TestUrlEmbedMode:
    """embed_mode=url hands the site's own embed URL to the frontend."""

    def _run(self, urls, results, *, emitter=None):
        tool = Tools()
        tool.valves = tool.Valves(embed_mode="url")
        with patch("video_embedder._process_url", side_effect=results):
            return tool, asyncio.run(tool.embed_videos(urls, __event_emitter__=emitter))

    def test_emits_bare_url_embed(self):
        events = []

        async def emitter(event):
            events.append(event)

        _, out = self._run(
            ["https://a.example/v1"],
            [{"embed_url": "https://a.example/embed/1", "embed_html": "<div></div>"}],
            emitter=emitter,
        )
        embeds = [e for e in events if e["type"] == "embeds"]
        assert embeds[0]["data"]["embeds"] == ["https://a.example/embed/1"]
        assert out["mode"] == "url"
        assert out["results"][0]["render"] == "bare-url"
        assert not any("no Referer" in w for w in out["results"][0]["warnings"])

    def test_mixes_bare_urls_with_video_document(self):
        events = []

        async def emitter(event):
            events.append(event)

        _, out = self._run(
            ["https://a.example/v1", "https://b.example/v2"],
            [
                {"embed_url": "https://a.example/embed/1", "embed_html": "<div></div>"},
                {"embed_html": "<div class=\"player\"></div>", "metadata": {}},
            ],
            emitter=emitter,
        )
        embeds = [e for e in events if e["type"] == "embeds"][0]["data"]["embeds"]
        assert embeds[0] == "https://a.example/embed/1"
        assert embeds[1].startswith("<!DOCTYPE html>"), "video players stay in an HTML document"
        assert [row["render"] for row in out["results"]] == ["bare-url", "html-document"]

    def test_video_only_falls_back_to_html_response(self):
        _, out = self._run(
            ["https://b.example/v2"],
            [{"embed_html": "<div class=\"player\"></div>", "metadata": {}}],
        )
        assert isinstance(out, tuple)
        assert isinstance(out[0], HTMLResponse)

    def test_all_failed_returns_summary_text(self):
        _, out = self._run(["https://a.example/v1"], [{"error": "HTTP 403 Forbidden"}])
        assert out.startswith("None of the 1 videos could be embedded:")

    def test_youtube_fastpath_exposes_embed_url(self):
        # A public, referrer-sensitive host: the safest canary for the A/B
        # between srcdoc and bare-URL rendering. No yt-dlp, no network.
        tool = Tools()
        tool.valves = tool.Valves(embed_mode="url")
        events = []

        async def emitter(event):
            events.append(event)

        out = asyncio.run(
            tool.embed_videos(
                ["https://www.youtube.com/watch?v=hb5fsQyvFF4"], __event_emitter__=emitter
            )
        )
        embeds = [e for e in events if e["type"] == "embeds"][0]["data"]["embeds"]
        assert embeds == ["https://www.youtube.com/embed/hb5fsQyvFF4?rel=0"]
        assert out["results"][0]["strategy"] == "iframe-fastpath"
        assert out["results"][0]["render"] == "bare-url"


# ─── Tests: yt-dlp error ────────────────────────────────────────────────

class TestErrorPath:
    def test_returns_error(self):
        with patch("video_embedder._run_ytdlp", return_value=(None, "HTTP Error 410: Gone")):
            result = _process_url("https://example.com/broken")

        assert "error" in result
        assert "410" in result["error"]
