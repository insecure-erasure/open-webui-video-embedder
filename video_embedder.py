"""
title: Video Embedder
author: Insecure Erasure
description: Uses yt-dlp (and a page-URL → embed-URL resolver) to extract video metadata from supported sites and returns a Rich UI embed that Open WebUI renders inline.
required_open_webui_version: 0.5.0
requirements: yt-dlp, httpx
version: 0.6.1
licence: MIT
"""

import asyncio
import datetime
import html
import json
import logging
import math
import re
from functools import partial
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from pydantic import BaseModel
from yt_dlp import YoutubeDL
from yt_dlp.networking.exceptions import HTTPError

from fastapi.responses import HTMLResponse

logger = logging.getLogger(__name__)




# ──────────────────────────────────────────────
#  HTTP error classification
# ──────────────────────────────────────────────

# HTTP status codes the tool surfaces, with their standard HTTP reason
# phrase (Apache style: "403 Forbidden", "410 Gone"). The agent knows what
# each code means, so no further explanation is needed.
_HTTP_STATUS_MESSAGES = {
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    410: "Gone",
}

# How long a stream HEAD check may take before we give up and embed anyway.
_STREAM_CHECK_TIMEOUT = 5.0

# How long the embed page probe (a GET, not a HEAD) may take.
_PROBE_TIMEOUT = 8.0


class _YtDlpError:
    """Error returned by `_run_ytdlp`: human message + optional HTTP status."""

    def __init__(self, message: str, http_status: int | None = None):
        self.message = message
        self.http_status = http_status

    def __str__(self) -> str:
        return self.message


def _classify_http_error(err: Exception) -> int | None:
    """Return the HTTP status code if `err` is (or wraps) a yt-dlp HTTPError.

    yt-dlp's `extract_info` wraps the raw HTTPError inside a DownloadError;
    the real status is in the cause chain (`__cause__`/`__context__`).
    """
    seen = set()
    cur = err
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, HTTPError) and getattr(cur, "status", None):
            return cur.status
        cur = cur.__cause__ or cur.__context__
    return None


def _http_error_message(status: int | None, fallback: str) -> str:
    """HTTP error label in Apache style: "HTTP 410 Gone", "HTTP 403 Forbidden"."""
    if status is None:
        return fallback
    reason = _HTTP_STATUS_MESSAGES.get(status)
    if reason:
        return f"HTTP {status} {reason}"
    return f"HTTP {status}"





# ──────────────────────────────────────────────
#  Generic embed URL construction
# ──────────────────────────────────────────────

# Known embed URL patterns for sites whose CDNs lack CORS
_EMBED_URLS = {
    "youtube.com": lambda id: f"https://www.youtube.com/embed/{id}",
    "youtu.be": lambda id: f"https://www.youtube.com/embed/{id}",
    "redgifs.com": lambda id: f"https://www.redgifs.com/ifr/{id}",
    "xvideos.com": lambda id: f"https://www.xvideos.com/embedframe/{id}",
}


def _get_embed_url(extractor: str, video_id: str, webpage_url_domain: str | None) -> str | None:
    """Return known embed URL for a site, or None."""
    builder = _EMBED_URLS.get(webpage_url_domain or "")
    return builder(video_id) if builder else None


# ──────────────────────────────────────────────
#  Page URL → embed URL (no yt-dlp)
# ──────────────────────────────────────────────

# Some hosts put everything the embed URL needs inside the page URL, so the
# iframe can be built without yt-dlp — same idea as the YouTube fast-path.
# This matters most for hosts whose extractor is unreliable or blocked: the
# page still embeds correctly even when yt-dlp cannot read it.
#
# The id captured is the one the *embed* route expects, which is not always
# the numeric id in the page URL (see the xvideos note).
#
# Verified against real pages (2026-12): xvideos, eporner.
# Unverified, kept because a wrong id fails loudly (the probe below catches
# the "200 + deleted video" body instead of shipping a dead frame):
# xnxx, porntrex, ok.ru.
_EMBED_RESOLVERS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    # xvideos page URLs carry a token and, on newer pages, a numeric id too:
    #   /video.<token>/<numeric>/<slug>   →  embedframe/<token>
    # The numeric id is NOT the embed id: /embedframe/<numeric> serves a
    # "video deleted" page, so the token must win here.
    (
        "xvideos.com",
        re.compile(r"/(?:video\.|video(?=[0-9])|embedframe/)(?P<id>[A-Za-z0-9]+)"),
        "https://www.xvideos.com/embedframe/{id}",
    ),
    (
        "eporner.com",
        re.compile(r"/(?:video-|embed/)(?P<id>[A-Za-z0-9]+)"),
        "https://www.eporner.com/embed/{id}/",
    ),
    (
        "xnxx.com",
        re.compile(r"/(?:video-|embedframe/)(?P<id>[A-Za-z0-9]+)"),
        "https://www.xnxx.com/embedframe/{id}",
    ),
    (
        "porntrex.com",
        re.compile(r"/(?:video/|embed/)(?P<id>[0-9]+)"),
        "https://www.porntrex.com/embed/{id}",
    ),
    (
        "ok.ru",
        re.compile(r"/(?:video/|videoembed/)(?P<id>[0-9]+)"),
        "https://ok.ru/videoembed/{id}",
    ),
)


def _host(url: str) -> str:
    """Lowercased hostname, or '' when the URL cannot be parsed."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _host_matches(host: str, suffixes: tuple[str, ...]) -> str | None:
    """Return the matching host suffix, or None. Exact host or a subdomain."""
    for suffix in suffixes:
        if host == suffix or host.endswith("." + suffix):
            return suffix
    return None


def _resolve_embed_url(url: str) -> str | None:
    """Build the embed URL from the page URL alone, or None if unknown."""
    host = _host(url)
    if not host:
        return None
    path = urlsplit(url).path
    for suffix, pattern, template in _EMBED_RESOLVERS:
        if not _host_matches(host, (suffix,)):
            continue
        match = pattern.search(path)
        if match:
            return template.format(id=match.group("id"))
    return None


# ──────────────────────────────────────────────
#  VK and ukdevilz: the two hosts that need opposite treatment
# ──────────────────────────────────────────────

# Both were reported as "impossible to embed". They fail for *different*
# reasons, and only one of them is about the iframe at all:
#
# VK   — yt-dlp resolves the video fine, but the progressive URLs it returns
#        are bound to the extracting IP (`srcIp=<ip>` in the query), so the
#        user's browser (a different IP) gets 403. Shipping a `<video>` with
#        that URL is a black frame with a 200 in the logs. The only route that
#        works is VK's own embed page, which the *browser* fetches, so the
#        request carries the viewer's IP: `video_ext.php?oid=&id=`.
#        No `hash` is needed for public videos, and no yt-dlp either.
#
# ukdevilz — not VK-hosted from the viewer's side: the watch page ships a
#        jwplayer config whose `file` points at its own CDN
#        (`cdn.pvvstream.pro/videos/<oid>/<vid>/vid_<res>p.mp4?secure=…`).
#        That CDN is *referrer*-sensitive in the opposite direction to
#        everything else: it answers 206 with **no** Referer and 403 with a
#        foreign one. So it needs the html-document render (the srcdoc path
#        sends no Referer) and must never be rendered as a bare URL.
#        The token expires (~2h), so the URL is minted at request time.

# VK serves video from two domains (vk.com and vkvideo.ru) and has a separate
# embed route for clips. A URL from any of them that we fail to parse must NOT
# fall through to yt-dlp: its progressive URLs are bound to the extracting IP
# (`srcIp=`), so the viewer's browser gets 403. Better an explicit error than a
# confident black frame.
_VK_HOSTS = ("vk.com", "vkvideo.ru")

# The `-` in `video-<oid>_<vid>` is the sign of oid (negative for communities),
# not a separator: `video-178157222_456239081` means oid=-178157222. Swallowing
# that sign silently addresses a different owner's video, so the pattern keeps
# the sign inside the oid group.
_VK_PATH_IDS_RE = re.compile(r"/(?P<kind>video|clip)(?P<oid>-?\d+)_(?P<vid>\d+)")
_VK_Z_PARAM_RE = re.compile(r"(?:^|&)z=(?P<kind>video|clip)(?P<oid>-?\d+)_(?P<vid>\d+)")


def _is_vk(url: str) -> bool:
    """True for any URL on a VK video host (the direct-MP4 route is unusable)."""
    return bool(_host_matches(_host(url), _VK_HOSTS))


def _vk_ids(url: str) -> tuple[str, str, str] | None:
    """(kind, oid, vid) from a VK URL, where kind is 'video' or 'clip'."""
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    # Explicit embed links: video_ext.php?oid=&id= / clip_ext.php?oid=&clip=
    if query.get("oid") and query.get("clip"):
        return "clip", query["oid"][0], query["clip"][0]
    if query.get("oid") and query.get("id"):
        return "video", query["oid"][0], query["id"][0]
    # z=video<oid>_<vid> links, as produced by the "copy link" buttons
    for pattern, haystack in ((_VK_Z_PARAM_RE, parts.query), (_VK_PATH_IDS_RE, parts.path)):
        match = pattern.search(haystack)
        if match:
            return match.group("kind"), match.group("oid"), match.group("vid")
    return None


def _resolve_vk_iframe(url: str) -> str | None:
    """VK page URL -> the official embed page (no yt-dlp, no hash yet)."""
    if not _is_vk(url):
        return None
    ids = _vk_ids(url)
    if not ids:
        return None
    kind, oid, vid = ids
    base = "https://vkvideo.ru" if _host(url).endswith("vkvideo.ru") else "https://vk.com"
    if kind == "clip":
        return f"{base}/clip_ext.php?oid={oid}&clip={vid}"
    return f"{base}/video_ext.php?oid={oid}&id={vid}"

_VK_HASH_METHOD = "video.getHashes"

_UKDEVILZ_STREAM_RE = re.compile(
    r"https://[\w.-]*pvvstream\.pro/videos/(?P<oid>-?\d+)/(?P<vid>\d+)/v(?:id|tr)_(?P<res>\d+)p\.mp4[^\"]*"
)
_UKDEVILZ_WATCH_RE = re.compile(r"/watch/(?P<oid>-?\d+)_(?P<vid>\d+)")


def _vk_video_hash(body: str) -> str | None:
    """Per-video access hash from VK's embed bootstrap (`apiPrefetchCache`).

    VK's own embed page mints this for the requested video and the classic
    embed URL accepts it as `&hash=`. It is **not** a validity signal (VK hands
    out one for an id that does not exist), but it is the token VK's player is
    built around, so sending it removes one reason for playback to be refused.
    """
    idx = body.find("apiPrefetchCache")
    if idx < 0:
        return None
    start = body.find("[", idx)
    if start < 0:
        return None
    try:
        entries, _ = json.JSONDecoder().raw_decode(body[start:])
    except ValueError:
        return None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("method") != _VK_HASH_METHOD:
            continue
        value = (entry.get("response") or {}).get("video")
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
            return value
    return None


def _resolve_ukdevilz_stream(url: str) -> dict | None:
    """ukdevilz watch page -> its own mp4, highest resolution.

    Returns {stream_url, quality, expires_at, warnings} or None. One GET: the
    player config is embedded in the page, no JS needed.
    """
    if not _host_matches(_host(url), ("ukdevilz.com",)):
        return None
    want = _UKDEVILZ_WATCH_RE.search(urlsplit(url).path)
    if not want:
        return None

    status, _, body = _fetch_embed_page(url)
    if status is None or not 200 <= status < 300:
        return None

    oid, vid = want.group("oid"), want.group("vid")
    best: tuple[int, str] | None = None
    for match in _UKDEVILZ_STREAM_RE.finditer(body):
        # The page also lists other videos; only this one's files are wanted.
        if match.group("oid") != oid or match.group("vid") != vid:
            continue
        quality = int(match.group("res"))
        if best is None or quality > best[0]:
            best = (quality, match.group(0))
    if best is None:
        return None

    stream_url = best[1].replace("\\u0026", "&").replace("\\/", "/")
    warnings = [
        "referrer-locked CDN: serves 206 with no Referer and 403 with a foreign one — "
        "this embed only works from the html-document render"
    ]
    expiry = _signed_url_expiry(stream_url)
    if expiry:
        warnings.append(f"signed stream URL expires at {expiry} (re-run the tool to mint a new one)")
    return {
        "stream_url": stream_url,
        "quality": best[0],
        "expires_at": expiry,
        "warnings": warnings,
    }


def _signed_url_expiry(stream_url: str) -> str | None:
    """Human-readable expiry from a `secure=…,<epoch>` token, if present."""
    token = parse_qs(urlsplit(stream_url).query).get("secure")
    if not token or "," not in token[0]:
        return None
    try:
        stamp = int(unquote(token[0]).rsplit(",", 1)[1])
    except (ValueError, IndexError):
        return None
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC"
    )


# ──────────────────────────────────────────────
#  Embed page probe (server-side reality check)
# ──────────────────────────────────────────────

# These hosts answer 200 for a video that no longer exists, so the status code
# alone cannot tell a working embed from a dead one. The body can: a deleted
# video is a small “deleted” page, while a real embed ships a player.
#
# Markers are matched lowercase against the first _PROBE_BODY_LIMIT chars.
# `player_detected` is deliberately tri-state (True / False / None) because
# some players are built by JS and leave no static marker at all — for those
# hosts the honest answer is "cannot tell from here", not "broken".
#
# Only markers that actually distinguish a player page from an error page are
# kept here. Bare `player` is NOT one of them: an invalid ok.ru embed serves
# 33 KB containing the word once, so matching it would turn a dead page into
# a confident "player detected".
_PROBE_PLAYER_MARKERS = (
    "<video",
    ".mp4",
    "video-js",
    "videojs",
    "kt_player",
    "flashvars",
    "jwplayer",
    "flowplayer",
)

_PROBE_DEAD_MARKERS = (
    "has been deleted",
    "embed404",
    "video not found",
    "video is unavailable",
    "video is not available",
)

# Enough to cover any embed page, small enough that a hostile response cannot
# exhaust memory.
_PROBE_BODY_LIMIT = 512_000

# A browser UA is required: several hosts serve 403 to a bare httpx/curl UA
# while serving the same page normally to a browser-shaped client.
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
)


def _fetch_embed_page(url: str) -> tuple[int | None, str, str]:
    """GET the embed page. Returns (status, final_url, body); status None on failure."""
    try:
        with httpx.Client(
            timeout=_PROBE_TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": _BROWSER_UA},
        ) as client:
            response = client.get(url)
            return response.status_code, str(response.url), response.text[:_PROBE_BODY_LIMIT]
    except Exception as e:
        logger.debug(f"embed probe failed for {url}: {e}")
        return None, url, ""


def _classify_embed_page(status: int | None, body: str) -> dict:
    """Pure: decide what the fetched embed page proves. No network.

    Returns http_status, player_detected (True/False/None) and warnings.
    """
    warnings: list[str] = []
    if status is None:
        return {
            "http_status": None,
            "player_detected": None,
            "warnings": ["embed page check failed (network, DNS or timeout)"],
        }

    lowered = body.lower()
    player: bool | None
    if any(marker in lowered for marker in _PROBE_DEAD_MARKERS):
        player = False
        warnings.append("embed page reports the video is unavailable")
    elif not 200 <= status < 300:
        player = False
    elif any(marker in lowered for marker in _PROBE_PLAYER_MARKERS):
        player = True
    else:
        player = None
        warnings.append("no player marker in the static HTML (player may be built by JS)")

    return {"http_status": status, "player_detected": player, "warnings": warnings}


def _probe_embed(embed_url: str) -> dict:
    """Fetch the embed page and report what the server actually served.

    Server-side only: this proves the embed URL responds with a player, NOT
    that playback works in the browser (sandbox flags, DRM, signed URLs and
    geo-blocking all happen later, on the client).
    """
    status, final_url, body = _fetch_embed_page(embed_url)
    probe = _classify_embed_page(status, body)
    probe["final_url"] = final_url
    if final_url and final_url != embed_url:
        probe["warnings"].append(f"embed page redirected to {final_url}")

    # VK ships a bootstrap instead of a player: the page always answers 200 and
    # its config API replies the same for a missing video, so "no marker" here
    # is the ceiling, not a verdict. Grab the access hash while we have the page.
    if _is_vk(embed_url):
        probe["video_hash"] = _vk_video_hash(body)
        if probe["player_detected"] is None:
            probe["warnings"].append(
                "VK builds the player in JS: the page returns 200 and its config API "
                "answers identically for a video that does not exist, so validity "
                "cannot be judged from here"
            )
        # Confirmed against a real 18+ video: VK's player needs a session to
        # confirm age, and a sandboxed embed has an opaque origin — no cookies,
        # no storage. The player renders its own "Видео недоступно" (video
        # unavailable) inside the frame. VK exposes no anonymous signal for the
        # age flag (not in the page, not in yt-dlp's age_limit), so this cannot
        # be detected in advance; it can only be stated.
        probe["warnings"].append(
            "if this video is age-restricted VK will show 'Видео недоступно' inside the "
            "frame: its player needs a session, and a sandboxed embed has no cookies. "
            "VK exposes no signal to detect that in advance"
        )
    return probe


# ──────────────────────────────────────────────
#  YouTube fast-path (no yt-dlp)
# ──────────────────────────────────────────────

# YouTube's extract_info is unreliable (bot checks / rate limiting can fail
# even for perfectly embeddable videos), so we build the embed directly from
# the video ID in the URL — no yt-dlp call needed. yt-dlp stays as a fallback
# for every other site (and for unrecognizable YouTube URLs).

_YOUTUBE_ID_RE = re.compile(r"(?:youtube\.com|youtu\.be)/(?:watch\?v=|shorts/|embed/|live/|v/)?([A-Za-z0-9_-]{11})")


def _get_youtube_id(url: str) -> str | None:
    """Extract a YouTube video ID directly from the URL (watch, youtu.be, shorts, embed, live)."""
    m = _YOUTUBE_ID_RE.search(url)
    return m.group(1) if m else None


# ──────────────────────────────────────────────
#  Utilities
# ──────────────────────────────────────────────

def _run_ytdlp(args: list[str]) -> tuple[dict | None, _YtDlpError | None]:
    """Run yt-dlp and return (data, error).
    Returns (dict, None) on success, (None, error) on failure.

    The error carries the HTTP status (401/403/404/410/...) when the
    provider rejected the request, extracted from the yt-dlp HTTPError
    nested inside the DownloadError it wraps.
    """
    url = args[0] if args else ""
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            data = ydl.extract_info(url, download=False)
            return data, None
    except Exception as e:
        msg = str(e).strip()
        status = _classify_http_error(e)
        logger.warning(f"yt-dlp error ({status}): {msg}")
        return None, _YtDlpError(msg, http_status=status)


def _verify_stream(url: str) -> int | None:
    """HEAD the stream URL and return the HTTP status code, or None.

    Uses httpx (standard HTTP client) instead of hand-rolling requests.
    Returns None when the check itself fails (DNS, timeout, network) — the
    embed proceeds anyway, because a failed check is not a confirmed 4xx.
    """
    if not url:
        return None
    try:
        with httpx.Client(timeout=_STREAM_CHECK_TIMEOUT, follow_redirects=True) as client:
            return client.head(url).status_code
    except Exception as e:
        logger.debug(f"stream check failed for {url}: {e}")
        return None


def _format_duration(seconds: int) -> str:
    """Format duration to mm:ss or h:mm:ss."""
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _get_best_format(data: dict) -> dict | None:
    """Return the best format (highest resolution, non-mhtml)."""
    formats = data.get("formats", [])
    if not formats:
        return None

    best = None
    for f in formats:
        ext = f.get("ext", "")
        proto = f.get("protocol", "")
        if ext == "mhtml" or proto == "mhtml":
            continue
        height = f.get("height") or 0
        if best is None or height > (best.get("height") or 0):
            if best and height == (best.get("height") or 0):
                if ext == "mp4" and proto == "https":
                    best = f
            else:
                best = f
    return best


def _get_best_direct_mp4(data: dict) -> str | None:
    """Find the best direct MP4 (https, mp4) among formats."""
    formats = data.get("formats", [])
    best = None
    for f in formats:
        if f.get("ext") == "mp4" and f.get("protocol") == "https":
            height = f.get("height") or 0
            if best is None or height > (best.get("height") or 0):
                best = f
    return best["url"] if best else None


# ──────────────────────────────────────────────
#  Rich UI embed (HTMLResponse)
# ──────────────────────────────────────────────

# The tool returns a bare HTMLResponse (no tuple). Open WebUI's middleware
# detects it, emits the `embeds` event via Socket.IO, and the frontend
# renders it inline as a sandboxed iframe. The LLM never sees the HTML and
# receives only the middleware's generic message.
#
# Sizing (see DESIGN.md §6/§10 in open-webui-comfy-tools):
#  - `vh`/`vw` inside the sandboxed iframe refer to the iframe box (~150px
#    initial), NOT the browser viewport. Any viewport cap is expressed via
#    `screen.availHeight` (readable in the sandbox): 65% cap.
#  - The video's real aspect ratio comes from `loadedmetadata`
#    (`videoWidth`/`videoHeight`) — never a made-up ratio. yt-dlp's
#    metadata dimensions are used as a provisional `data-ar` until the real
#    one arrives.
#  - `reportHeight()` keeps the iframe at the content's real height.

def _aspect_ratio(width: int | None, height: int | None) -> str:
    """Return a 'w/h' aspect-ratio string from media dimensions, 16/9 fallback."""
    if width and height:
        g = math.gcd(width, height)
        return f"{width // g}/{height // g}"
    return "16/9"


def _build_iframe_html(embed_url: str, title: str = "", width: int | None = None, height: int | None = None) -> str:
    """Build a `.player` fragment containing a site iframe embed.

    No `loading="lazy"`: inside the chat's sandboxed iframe the player sits in
    a box that starts at zero height (and stacked players sit below the fold),
    so a lazy iframe can be deferred indefinitely — which renders as a black
    rectangle with no network request. Eager is correct here.

    The `.hint` underneath the frame exists so an empty box can be told apart
    from a black one: it stays visible when the iframe never loads.

    The load mark is set by the iframe's own `onload`, not by a listener in the
    document script: the frame can finish loading before that script runs, and
    a listener attached too late never fires — which would report a false
    "did not load" on exactly the fast responses we care about.
    """
    src = html.escape(embed_url, quote=True)
    safe_title = html.escape(title, quote=True)
    ar = _aspect_ratio(width, height)
    return (
        f'<div class="player" data-ar="{ar}">'
        f'<iframe src="{src}" title="{safe_title}" allow="autoplay;fullscreen" '
        f'allowfullscreen onload="this.parentNode.dataset.loaded=1"></iframe>'
        f'<div class="hint">loading embed…</div>'
        f"</div>"
    )


def _build_video_html(video_url: str, width: int | None = None, height: int | None = None) -> str:
    """Build a `.player` fragment containing a native `<video>` element (MP4 or HLS).

    Ships the same `.hint` as the iframe player: a `<video>` whose source is
    unreachable (expired signed URL, CDN blocked, 403) renders as a black box
    with dead controls, which says nothing about why. The script below turns
    the element's own `error` event into text.
    """
    src = html.escape(video_url, quote=True)
    ar = _aspect_ratio(width, height)
    return (
        f'<div class="player" data-ar="{ar}">'
        f'<video src="{src}" autoplay muted loop playsinline controls preload="metadata"></video>'
        f'<div class="hint front">loading video…</div>'
        f"</div>"
    )


def _build_player_document(players: list[str]) -> str:
    """Combine `.player` fragments into a self-contained HTML document.

    Sizing follows generate_video (DESIGN.md §6/§10): fit the chat container
    width, height capped at 65% of the available screen height
    (screen.availHeight), and reportHeight() posts the STACK's own height
    (stack.offsetHeight) — never document.scrollHeight, which with
    html,body{height:100%;overflow:hidden} reflects the iframe's initial
    ~150px box instead of the content, leaving a narrow embed.

    Videos are re-fit on `loadedmetadata`/`loadeddata`/`canplay` (real
    aspect ratio), iframes use their `data-ar` (from yt-dlp metadata, 16/9
    fallback).
    """
    joined = "\n".join(players)
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{{
  color-scheme:light dark;
}}
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{height:100%;overflow:hidden;margin:0;padding:0}}
body{{display:flex;align-items:center;justify-content:center;padding:16px;background:transparent}}
#stack{{display:flex;flex-direction:column;align-items:center;gap:16px}}
.player{{position:relative;max-width:100%;overflow:hidden;border-radius:12px;background:#111}}
.player video,.player iframe{{position:relative;z-index:1;display:block;width:100%;height:100%;border:0;object-fit:contain;border-radius:12px;background:#000}}
.player .hint{{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#8b8b8b;font:12px/1.4 system-ui,sans-serif;pointer-events:none}}
.player .hint.front{{z-index:2;background:rgba(0,0,0,.55)}}
.player[data-loaded] .hint{{display:none}}
</style>
</head>
<body>
<div id="stack">
{joined}
</div>
<script>
const players=[...document.querySelectorAll('.player')],stack=document.getElementById('stack');
function reportHeight(){{parent.postMessage({{type:'iframe:height',height:stack.offsetHeight||document.documentElement.scrollHeight}},'*')}}
function ratioOf(p){{
  const v=p.querySelector('video');
  if(v&&v.videoWidth>0&&v.videoHeight>0)return v.videoWidth/v.videoHeight;
  const a=(p.dataset.ar||'16/9').split('/').map(Number);
  return a[0]>0&&a[1]>0?a[0]/a[1]:16/9;
}}
function fit(){{
  // Height cap: 65% of the available screen height (screen.availHeight is
  // readable inside the sandbox; vh/vw units refer to the iframe box and
  // are useless here). The width derives from the container width and the
  // aspect ratio; the height never overflows the available screen space.
  const maxH=(screen.availHeight||screen.height||0)*0.65;
  const cw=document.documentElement.clientWidth;
  for(const p of players){{
    const r=ratioOf(p);
    let w=cw;
    if(maxH>0){{const wByH=maxH*r;if(wByH>0&&wByH<w)w=wByH;}}
    p.style.width=w+'px';
    p.style.height=(w/r)+'px';
  }}
  reportHeight();
}}
for(const v of document.querySelectorAll('video')){{
  v.addEventListener('loadedmetadata',fit);
  v.addEventListener('loadeddata',fit);
  v.addEventListener('canplay',fit);
  // A video element can load, paint nothing and say nothing: report the
  // element's own state instead. readyState 0-1 = no data, 2-3 = buffering,
  // 4 = playable; networkState 3 = no source at all; 0x0 = no metadata yet.
  const vp=v.parentNode;
  let failed=false;
  const hintOf=function(){{return vp&&vp.querySelector?vp.querySelector('.hint'):null;}};
  v.addEventListener('timeupdate',function(){{
    // Only a moving playhead proves something is actually being drawn.
    if(v.currentTime>0.3&&vp&&vp.dataset)vp.dataset.loaded=1;
  }});
  v.addEventListener('error',function(){{
    failed=true;
    const hint=hintOf();
    if(!hint)return;
    const code=v.error&&v.error.code;
    hint.textContent=code===2?'video blocked: network error (source unreachable or link expired)'
      :code===3?'video could not be decoded'
      :code===4?'video source rejected (403/404, expired link or unsupported format)'
      :'video failed to load';
  }});
  v.addEventListener('loadeddata',function(){{
    const hint=hintOf();
    if(hint)hint.textContent='video loaded, not playing yet…';
  }});
  if(typeof setTimeout==='function')setTimeout(function(){{
    if(failed||(vp&&vp.dataset&&vp.dataset.loaded))return;
    const hint=hintOf();
    if(!hint)return;
    hint.textContent='video: rs='+v.readyState+' ns='+v.networkState+' '
      +v.videoWidth+'x'+v.videoHeight+' t='+(v.currentTime||0).toFixed(1)+'s';
  }},8000);
}}
// An iframe that never fires `load` was blocked, and "blocked" has layers:
// the browser's `frame-src` refuses to frame the host, or the document cannot
// reach it at all (adblocker, DNS filter, CSP `connect-src`, offline box).
// When the frame does not load, ask the network directly: a `no-cors` fetch is
// governed by connect-src while the frame is governed by frame-src, so the two
// answers separate "refused" from "unreachable" without opening DevTools.
// The loaded mark comes from the iframe's own onload, so a frame that finished
// loading before this script ran is never reported as a failure.
for(const p of players){{
  const hint=p.querySelector('.hint'),f=p.querySelector('iframe');
  if(!hint||!f)continue;
  if(typeof setTimeout!=='function')continue;
  setTimeout(function(){{
    if(p.dataset&&p.dataset.loaded)return;
    const say=function(t){{hint.textContent=t;}};
    if(typeof fetch!=='function'){{say('embed did not load (blocked or deferred)');return;}}
    try{{
      fetch(f.getAttribute('src'),{{mode:'no-cors'}}).then(function(){{
        say('embed did not load: host reachable, frame refused (check frame-src)');
      }}).catch(function(){{
        // The fetch can fail because the network cannot reach the host, or
        // because connect-src forbids it while other loads are allowed.
        // An image goes through img-src instead, so it separates the two.
        probeByImage(f.getAttribute('src'),say);
      }});
    }}catch(e){{say('embed did not load (blocked or deferred)');}}
  }},8000);
}}
function probeByImage(src,say){{
  let origin;
  try{{origin=new URL(src,location.href).origin;}}catch(e){{origin=null;}}
  if(!origin){{say('embed did not load: host unreachable from the browser');return;}}
  let img;
  try{{
    img=document.createElement('img');
    img.style.width='1px';
    img.style.height='1px';
  }}catch(e){{say('embed did not load: host unreachable from the browser');return;}}
  img.onload=function(){{say('embed did not load: images load, request blocked (connect-src or an extension)');}};
  img.onerror=function(){{say('embed did not load: the browser cannot reach the host (adblock / DNS / network)');}};
  try{{img.src=origin+'/favicon.ico?t='+Date.now();}}catch(e){{say('embed did not load: host unreachable from the browser');}}
}}
window.addEventListener('load',fit);
addEventListener('resize',fit);
new ResizeObserver(fit).observe(document.body);
fit();
</script>
</body>
</html>
"""


# ──────────────────────────────────────────────
#  Main embedding logic
# ──────────────────────────────────────────────

def _process_url(url: str, probe: bool = True) -> dict:
    """
    Process a video URL and return:
      - embed_html: ready-to-use `.player` HTML fragment
      - embed_url: the iframe target, when the embed is a site page (lets the
        caller render it as a bare URL instead of HTML — see embed_videos)
      - strategy: how the embed was built, for diagnostics
      - probe: what the server served for the embed page (when probed)
      - metadata: dict with video info
      - error: message if failed
    """
    # YouTube fast-path: yt-dlp's extract_info is unreliable for YouTube
    # (bot checks / rate limiting), but the video ID in the URL is enough to
    # build the official embed iframe. Skipping yt-dlp here makes YouTube
    # embeds work even when yt-dlp would fail.
    yt_id = _get_youtube_id(url)
    if yt_id:
        # No autoplay and sound on: the user starts playback manually. rel=0
        # hides the "related videos" sidebar.
        embed_url = f"https://www.youtube.com/embed/{yt_id}?rel=0"
        return {
            "embed_html": _build_iframe_html(embed_url, title="YouTube video", width=1920, height=1080),
            # Exposed so `embed_mode=url` can render it as a bare URL too: a
            # public host is the safest A/B for the referrer question.
            "embed_url": embed_url,
            "strategy": "iframe-fastpath",
            "metadata": {
                "title": f"YouTube video {yt_id}",
                "webpage_url": url,
                "stream_url": f"https://www.youtube.com/watch?v={yt_id}",
            },
        }

    # VK (vk.com and vkvideo.ru): never yt-dlp, always its own embed page.
    # yt-dlp's VK URLs carry the extracting IP (`srcIp=`), so a <video> built
    # from them 403s in the viewer's browser — the exact black frame this
    # branch exists to stop shipping.
    if _is_vk(url):
        vk_embed = _resolve_vk_iframe(url)
        if not vk_embed:
            return {
                "error": (
                    "VK link without video ids: send the video/clip page URL "
                    "(vk.com/video-<oid>_<vid>, vkvideo.ru/video-<oid>_<vid> or a clip link)"
                ),
                "strategy": "unembeddable-host",
            }
        return _process_resolved_embed(url, vk_embed, probe)

    if _host_matches(_host(url), ("ukdevilz.com",)):
        return _process_ukdevilz(url)

    # Hosts whose page URL already contains the embed id: build the iframe
    # without yt-dlp. This is the only path that can still embed when the
    # extractor is blocked or rate-limited.
    resolved = _resolve_embed_url(url)
    if resolved:
        return _process_resolved_embed(url, resolved, probe)

    data, err = _run_ytdlp([url])
    if data is None:
        status = getattr(err, "http_status", None)
        fallback = getattr(err, "message", err) or "Could not extract info from URL"
        return {"error": _http_error_message(status, fallback), "strategy": "yt-dlp"}

    extractor = data.get("extractor", "")
    video_id = data.get("id", "")
    title = data.get("title", "Video")
    webpage_url = data.get("webpage_url", url)

    embed_html = ""
    stream_url = None

    w = data.get("width")
    h = data.get("height")

    iframe_url = _get_embed_url(extractor, video_id, data.get("webpage_url_domain"))
    if iframe_url:
        # Platform iframe (YouTube, ...): the embed page handles its own
        # errors, and the stream URL is not what we render — no HEAD check.
        embed_html = _build_iframe_html(iframe_url, title, width=w, height=h)
        stream_url = _get_best_direct_mp4(data) or data.get("url")
        embed_url, strategy = iframe_url, "iframe-yt-dlp"
    else:
        embed_url, strategy = None, "video"
        direct_mp4 = _get_best_direct_mp4(data)
        if direct_mp4:
            embed_html = _build_video_html(direct_mp4, width=w, height=h)
            stream_url = direct_mp4
        else:
            best = _get_best_format(data)
            if best:
                url_best = best.get("url", "")
                embed_html = _build_video_html(url_best, width=w, height=h)
                stream_url = url_best
            else:
                embed_html = ""

        # The embed is a direct <video> pointing at the stream URL: if the
        # provider returns a 401/403/404/410 (gone/forbidden/removed), the
        # video will not play — fail with a specific message instead of
        # shipping a dead embed.
        if embed_html and stream_url:
            stream_status = _verify_stream(stream_url)
            if stream_status in _HTTP_STATUS_MESSAGES:
                return {
                    "error": _http_error_message(stream_status, "video stream unavailable"),
                    "strategy": "video",
                }

    metadata = {
        "title": data.get("title", "?"),
        "webpage_url": webpage_url,
        "stream_url": stream_url,
    }

    return {"embed_html": embed_html, "embed_url": embed_url, "strategy": strategy, "metadata": metadata}


def _process_ukdevilz(url: str) -> dict:
    """ukdevilz: embed its own mp4 (referrer-locked, so html-document only)."""
    stream = _resolve_ukdevilz_stream(url)
    if stream is None:
        return {
            "error": "no playable stream found in the page (layout change or the video was removed)",
            "strategy": "video-resolved",
        }
    return {
        "embed_html": _build_video_html(stream["stream_url"]),
        "embed_url": None,
        # A bare-URL render would send Open WebUI's Referer and the CDN
        # answers 403: this embed must travel in the HTML document.
        "render_required": "html-document",
        "strategy": "video-resolved",
        "probe": {
            "http_status": 200,
            "final_url": url,
            "player_detected": True,
            "warnings": stream["warnings"],
        },
        "metadata": {
            "title": "",
            "webpage_url": url,
            "stream_url": stream["stream_url"],
            "quality": f"{stream['quality']}p",
        },
    }


def _process_resolved_embed(url: str, embed_url: str, probe: bool) -> dict:
    """Embed path for hosts resolved from the page URL (no yt-dlp metadata).

    No title and no dimensions are available on this path, so the player gets
    the 16/9 default; the point is that it works when the extractor does not.

    There is deliberately no fall-through to yt-dlp: the value of this path is
    working when yt-dlp is blocked, and falling back would silently restore
    that dependency for the hosts that need it least.
    """
    probe_info: dict | None = None
    if probe:
        probe_info = _probe_embed(embed_url)
        status = probe_info["http_status"]
        if status in _HTTP_STATUS_MESSAGES:
            return {
                "error": _http_error_message(status, "embed page rejected the request"),
                "embed_url": embed_url,
                "strategy": "iframe-resolved",
                "probe": probe_info,
            }
        if probe_info["player_detected"] is False:
            return {
                "error": "embed page reports no playable video",
                "embed_url": embed_url,
                "strategy": "iframe-resolved",
                "probe": probe_info,
            }
        # VK: the embed's own bootstrap carries the per-video access hash; the
        # classic embed URL takes it as `&hash=`. Best effort, not a guarantee.
        video_hash = probe_info.get("video_hash")
        if video_hash and _is_vk(embed_url):
            embed_url = f"{embed_url}&hash={video_hash}"

    return {
        "embed_html": _build_iframe_html(embed_url),
        "embed_url": embed_url,
        "strategy": "iframe-resolved",
        "probe": probe_info,
        "metadata": {"title": "", "webpage_url": url, "stream_url": None},
    }


# ──────────────────────────────────────────────
#  Open WebUI Tool class
# ──────────────────────────────────────────────

class Tools:
    class Valves(BaseModel):
        embed_mode: Literal["srcdoc", "url"] = "srcdoc"
        """How the embed reaches the browser.

        srcdoc — the player document is inlined as HTML (current behaviour):
                 full control over sizing/stacking, but Open WebUI renders it
                 via `srcdoc`, so the embed page is fetched with no Referer and
                 an opaque origin.
        url    — the iframe src is the site's own embed URL (a real
                 navigation): the embed page sends the site's own Referer and
                 keeps its normal origin, at the cost of Open WebUI's default
                 ~150px frame height (a tool cannot size a URL embed).
        """

        diagnostics: bool = True
        """Return `(HTMLResponse, report)` so the LLM gets the real per-URL
        outcome instead of the middleware's generic 'success' message.

        Requires Open WebUI support for `(HTMLResponse, context)` tuples. On
        an older build the embed disappears — set this to false to fall back
        to the bare `HTMLResponse` (and the generic success message).
        """

        probe_embeds: bool = True
        """GET the embed page before embedding it (resolver path only).

        Catches the case that matters: hosts that answer `200` with a
        "video deleted" page. Costs one request per URL.
        """

    class UserValves(BaseModel):
        pass

    def __init__(self):
        self.valves = self.Valves()

    async def _emit_status(self, __event_emitter__, description: str, done: bool = False):
        if __event_emitter__:
            await __event_emitter__(
                {"type": "status", "data": {"description": description, "done": done}}
            )

    async def _emit_embeds(self, __event_emitter__, embeds: list[str]):
        """Hand bare-URL embeds to the frontend.

        `message.embeds` is replaced wholesale by this event, so it must carry
        every embed for the message in one go (and must not be combined with
        returning an HTMLResponse, whose own embed event would replace it).
        """
        if __event_emitter__:
            await __event_emitter__({"type": "embeds", "data": {"embeds": embeds}})

    async def embed_videos(
        self,
        urls: list[str],
        __event_emitter__=None,
    ):
        """
        Generate a Rich UI embed (HTMLResponse) with the video player(s) for one or more video page URLs.
        Pass the URL of the video page itself (e.g. the page you watch the video on),
        not the direct CDN/MP4 link. This tool uses yt-dlp to extract metadata.

        Terminal result: the player is rendered inline in the chat via a
        sandboxed iframe (self-contained, autoplay muted loop, native
        controls). The LLM never sees the HTML and receives only the
        middleware's generic message — acknowledge that the video(s) were
        embedded and do not fabricate URLs.

        If no video could be embedded, an informative summary of each
        failure (per-video reason) is returned instead.

        :param urls: One or more video page URLs
        """
        if not urls:
            return "embed_videos: no URLs provided"

        mode = self.valves.embed_mode
        loop = asyncio.get_event_loop()
        results = []

        for i, url in enumerate(urls, 1):
            await self._emit_status(
                __event_emitter__,
                f"[{i}/{len(urls)}] Extracting: {url[:80]}..."
            )
            result = await loop.run_in_executor(
                None, partial(_process_url, url, self.valves.probe_embeds)
            )
            results.append(result)

        # Bare URLs are only possible when the embed is a site page; `<video>`
        # players (direct MP4/HLS) must stay in the HTML document either way.
        url_embeds: list[str] = []
        html_players: list[str] = []
        failures: list[tuple[int, str, str]] = []
        for i, (url, r) in enumerate(zip(urls, results), 1):
            if "error" in r:
                reason = r["error"]
                failures.append((i, url, reason))
                await self._emit_status(__event_emitter__, f"Skipped video {i} ({url[:60]}): {reason}")
                continue
            if mode == "url" and r.get("embed_url") and r.get("render_required") != "html-document":
                url_embeds.append(r["embed_url"])
                continue
            embed_html = r.get("embed_html", "")
            if not embed_html:
                reason = "no playable format"
                failures.append((i, url, reason))
                await self._emit_status(__event_emitter__, f"Skipped video {i} ({url[:60]}): {reason}")
                continue
            html_players.append(embed_html)

        report = self._build_report(urls, results, mode)

        if not url_embeds and not html_players:
            summary = self._build_failure_summary(urls, failures)
            await self._emit_status(__event_emitter__, "None of the videos could be embedded", done=True)
            return summary

        skipped = f"; skipped {len(failures)}: " + "; ".join(
            f"video {i}: {reason}" for i, _, reason in failures
        ) if failures else ""

        if url_embeds:
            embeds = list(url_embeds)
            if html_players:
                embeds.append(_build_player_document(html_players))
            await self._emit_embeds(__event_emitter__, embeds)
            await self._emit_status(
                __event_emitter__,
                f"Embedded {len(embeds)} of {len(urls)} videos as site players" + skipped,
                done=True,
            )
            return report

        document = _build_player_document(html_players)
        await self._emit_status(
            __event_emitter__,
            f"Embedded {len(html_players)} of {len(urls)} videos" + skipped,
            done=True,
        )
        response = HTMLResponse(content=document, headers={"Content-Disposition": "inline"})
        if self.valves.diagnostics:
            return response, report
        return response

    @staticmethod
    def _build_report(urls: list[str], results: list[dict], mode: str) -> dict:
        """Per-URL outcome the LLM can act on, instead of a blind 'success'."""
        rows = []
        for url, r in zip(urls, results):
            probe = r.get("probe") or {}
            bare_url = (
                mode == "url"
                and bool(r.get("embed_url"))
                and r.get("render_required") != "html-document"
            )
            row = {
                "url": url,
                "strategy": r.get("strategy", "unknown"),
                "render": "bare-url" if bare_url else "html-document",
            }
            if r.get("render_required"):
                row["render_required"] = r["render_required"]
            if r.get("embed_url"):
                row["embed_url"] = r["embed_url"]
            # For <video> embeds the iframe URL is null, so without this the
            # report gives no way to test the source on its own: paste it in a
            # tab and the CDN is separated from the render in one step.
            stream_url = (r.get("metadata") or {}).get("stream_url")
            if stream_url and not r.get("embed_url"):
                row["stream_url"] = stream_url
            if probe:
                row["http_status"] = probe.get("http_status")
                row["player_detected"] = probe.get("player_detected")
                if probe.get("video_hash"):
                    row["video_hash"] = probe["video_hash"]
                if probe.get("final_url") and probe.get("final_url") != r.get("embed_url"):
                    row["final_url"] = probe["final_url"]
            if "error" in r:
                row["status"] = "failed"
                row["error"] = r["error"]
            elif r.get("embed_url") or r.get("embed_html"):
                row["status"] = "ok"
            else:
                row["status"] = "failed"
                row["error"] = "no playable format"

            warnings = list(probe.get("warnings") or [])
            if r.get("render_required") == "html-document":
                warnings.append(
                    "rendered as HTML document on purpose: this source's CDN rejects a "
                    "foreign Referer, so a bare-URL render would fail"
                )
            elif not bare_url:
                warnings.append(
                    "html-document render: the browser sends no Referer when the embed page is loaded"
                )
            row["warnings"] = warnings
            rows.append(row)

        statuses = [row["status"] for row in rows]
        if all(s == "ok" for s in statuses):
            status = "ok"
        elif all(s == "failed" for s in statuses):
            status = "failed"
        else:
            status = "partial"

        return {
            "status": status,
            "mode": mode,
            "results": rows,
            "note": (
                "http_status and player_detected describe the embed page as served to the "
                "server, not the player rendered in the browser: playback is not verified here."
            ),
        }

    @staticmethod
    def _build_failure_summary(urls: list[str], failures: list[tuple[int, str, str]]) -> str:
        """Condensed per-video failure report for the agent (no emojis)."""
        lines = [f"None of the {len(urls)} videos could be embedded:"]
        for i, url, reason in failures:
            lines.append(f"- [{i}] {url}: {reason}")
        return "\n".join(lines)
