# Video Embedder

An [Open WebUI](https://openwebui.com/) tool that uses `yt-dlp` to extract video metadata and generates **ready-to-embed HTML**. Supports direct MP4, HLS streams, and iframe embeds.

## How it works

1. You give it one or more video page URLs (e.g., from YouTube, Vimeo, Dailymotion, etc.)
2. **YouTube URLs are handled without yt-dlp**: the video ID is extracted directly from the URL and the official `youtube.com/embed/<id>` iframe is built (yt-dlp's `extract_info` is unreliable for YouTube — bot checks / rate limiting can fail even for embeddable videos).
3. For every other site it runs `yt-dlp` under the hood to extract metadata and available formats
4. It selects the **best quality format** automatically and builds a self-contained player
5. The tool returns a **Rich UI embed** that Open WebUI renders inline in the chat as a sandboxed iframe. With `diagnostics` on (default) it returns `(HTMLResponse, report)`, so the LLM gets the real per-URL outcome — the middleware's own message is only a generic "success" and cannot be trusted on its own

## Supported embed modes

The tool picks the best strategy depending on the source site:

> Resolution order: YouTube fast-path → `_EMBED_RESOLVERS` (page URL → embed URL, still without yt-dlp) → yt-dlp. The first two never call the extractor, so they keep working when it is blocked.


### 🖼️ Iframe embed
For sites with known embed URLs, the tool generates an `<iframe>` pointing to the platform's official embed page. No CORS issues.

Currently mapped: **YouTube** (`youtube.com` / `youtu.be`, handled by URL parsing without yt-dlp).

The YouTube iframe uses `?rel=0` (hides related videos). It does **not** autoplay and keeps sound on — the user starts playback manually.

### ▶️ Direct video embed
For sites that offer **direct HTTPS MP4** URLs (e.g., Vimeo), the tool generates a `<video>` tag using the highest-resolution MP4 available.

### 🔗 Site page embed (resolved from the page URL)
For hosts whose page URL already contains the id their embed route needs, the iframe is built **without yt-dlp** — the same idea as the YouTube fast-path. This is the only path that still embeds when the extractor is blocked, rate-limited or simply broken for that host.

Those hosts are mapped in `_EMBED_RESOLVERS` (host, path pattern, embed URL template). Note that the id the embed route wants is not always the numeric id in the page URL, so each mapping is written against a real page, not guessed.

Because yt-dlp is skipped, these embeds have **no title and no dimensions**: they use the 16/9 default aspect ratio.

### 📡 HLS stream embed
For sites that only provide HLS streams (`.m3u8`), the tool falls back to a `<video>` tag pointing to the HLS URL (e.g., Dailymotion).

## Format selection logic

- **Direct HTTPS MP4** is preferred whenever available (progressive download, browser-playable)
- **Highest resolution** wins
- **MP4 over HLS** at the same resolution (prefers progressive download over streaming)
- **Skips `mhtml`** containers (not playable in browsers)
- Falls back to whatever format is available

## Error handling

Provider errors are classified using standard HTTP libraries — nothing is hand-rolled:

- **`yt_dlp.networking.exceptions.HTTPError`** (already a yt-dlp dependency) is unwrapped from the `DownloadError` that `extract_info` wraps it in, to recover the real status code (`_classify_http_error` walks the exception cause chain).
- **`httpx`** performs a `HEAD` request against direct MP4/HLS stream URLs before embedding them (`_verify_stream`).

The tool surfaces these statuses in Apache style (`<code> <reason phrase>`) — the agent knows what each code means, so no explanation is added:

| Status | Label |
|---|---|
| `401` | `HTTP 401 Unauthorized` |
| `403` | `HTTP 403 Forbidden` |
| `404` | `HTTP 404 Not Found` |
| `410` | `HTTP 410 Gone` |

Behavior:
- A 401/403/404/410 **from yt-dlp** (extracting a page) → the video is skipped with its `HTTP 4xx Phrase` label.
- A 401/403/404/410 **from a direct stream HEAD** → the embed is not shipped (a dead `<video>` is useless) and the `HTTP 4xx Phrase` label is returned instead.
- A **failed HEAD check** (DNS, timeout, network) is NOT treated as a 4xx — the embed proceeds anyway, since an unverifiable stream may still play.
- **Platform iframes** (e.g. YouTube) and the **YouTube fast-path** skip the stream HEAD entirely: the embed page handles its own errors.

### Embed page probe (resolved path)

Before shipping an iframe built from `_EMBED_RESOLVERS`, the embed page is fetched once (`_probe_embed`, browser `User-Agent`, redirects followed) and classified by `_classify_embed_page`:

| What the page looks like | `player_detected` | Outcome |
|---|---|---|
| 4xx/5xx | `false` | skipped, labelled `HTTP 4xx Phrase` |
| 2xx with a dead marker (`has been deleted`, `embed404`, …) | `false` | skipped: `embed page reports no playable video` |
| 2xx with a player marker (`<video`, `.mp4`, `video-js`, `kt_player`, `flashvars`, `jwplayer`, `flowplayer`) | `true` | embedded |
| 2xx with no marker at all | `null` | embedded **with a warning** — a JS-built player leaves nothing in the static HTML, so "unknown" is not "broken" |

This exists because status codes lie: some hosts answer `200` with a small "this video has been deleted" page instead of a 404. Bare `player` is deliberately **not** a marker — an invalid embed page can mention the word once while containing nothing playable.

## Usage (Open WebUI)

Once installed as an Open WebUI tool, the function `embed_videos` becomes available to the LLM:

```
embed_videos(urls=["https://www.youtube.com/watch?v=...", "https://vimeo.com/..."])
```

**Parameters:**
- `urls` — list of video page URLs to process

**Returns:** a **Rich UI embed** — the player(s) render inline in the chat via a sandboxed iframe. By default the tool returns `(HTMLResponse, report)`, so the LLM receives a per-URL outcome (`status`, `strategy`, `render`, `http_status`, `player_detected`, `warnings`) instead of a blind success message.

```json
{
  "status": "ok | partial | failed",
  "mode": "srcdoc | url",
  "results": [
    {
      "url": "https://…/video/…",
      "status": "ok",
      "strategy": "iframe-resolved | iframe-yt-dlp | video | yt-dlp",
      "render": "bare-url | html-document",
      "embed_url": "https://…/embed/…",
      "http_status": 200,
      "player_detected": true,
      "warnings": []
    }
  ],
  "note": "http_status and player_detected describe the embed page as served to the server, not the player rendered in the browser: playback is not verified here."
}
```

`player_detected` is tri-state: `true` (player markup found), `false` (page says the video is gone / rejects the request), `null` (cannot tell from the static HTML).

## Embed HTML

The embed is fully self-contained — the player markup and sizing script are built into the tool (no external files required).

The returned document contains one `.player` per video:

| Player | Used for |
|---|---|
| `<iframe>` | Sites with known embed URLs (eager — never `loading="lazy"`) |
| `<video>` | Direct MP4 and HLS stream embeds (`autoplay muted loop playsinline controls`) |

Each iframe ships a `.hint` label underneath it (`loading embed…`). If the frame never fires `load` — CSP `frame-src`, a deferred lazy frame, a blocked request — the label stays and, after 8s, says which layer failed:

| Hint after 8s | Meaning |
|---|---|
| `host reachable, frame refused (check frame-src)` | the network can reach the host, the browser refuses to frame it |
| `images load, request blocked (connect-src or an extension)` | the host is reachable for images but requests are blocked |
| `the browser cannot reach the host (adblock / DNS / network)` | nothing gets there: adblocker, DNS filter or the network itself |
| `embed did not load (blocked or deferred)` | no `fetch` available to ask |

The probe is a `no-cors` fetch of the frame `src`, then — when that fails — a 1px image from the same origin. `connect-src` gates the fetch, `frame-src` gates the frame and `img-src` gates the image, so the three answers name the layer without DevTools. A frame that loads but paints black covers the label, so those two cases are distinguishable by eye instead of by guesswork.

`<video>` players ship the same hint and use the element's own `error` event, because a source that cannot be fetched renders as a black box with dead controls:

| Hint | Media error |
|---|---|
| `video blocked: network error (source unreachable or link expired)` | `MEDIA_ERR_NETWORK` — CDN unreachable, or the signed URL expired |
| `video source rejected (403/404, expired link or unsupported format)` | `MEDIA_ERR_SRC_NOT_SUPPORTED` |
| `video could not be decoded` | `MEDIA_ERR_DECODE` |
| `video failed to load` | anything else |
| `video loaded, not playing yet…` | data arrived, no frame drawn yet |
| `video: rs=1 ns=2 0x0 t=0.0s` | nothing happened after 8s: `readyState`, `networkState`, decoded size, playhead |

A video is only marked as working when its playhead moves (`timeupdate` with `currentTime > 0.3`), not when data arrives: a black frame can be loaded and still black. Its hint sits **above** the frame, so a black-but-loaded video still shows the state line; iframe hints sit behind, because a loaded frame paints over them anyway.

The load mark is set by the iframe's own `onload` (`data-loaded` on the wrapper) and the hint is hidden by CSS: a listener registered by the document script can be attached **after** a fast frame has already loaded, which would report a false "did not load" on exactly the frames that worked.

Each player is sized by a single script that:

- fits the chat container width, with the height **capped at 65% of the available screen height** (`screen.availHeight` — `vh` units are useless inside the sandboxed iframe)
- uses the video's **real aspect ratio** from the `loadedmetadata` event (`videoWidth`/`videoHeight`), never a made-up ratio; yt-dlp's metadata dimensions serve as a provisional `data-ar` (16/9 fallback)
- reports its height to the parent via `reportHeight()` (`postMessage` `iframe:height`) so the iframe hugs the content
- re-fits on `loadedmetadata`/`loadeddata`/`canplay`, `resize`, and a `ResizeObserver`

When multiple videos are requested, all players are stacked in a single document.

## How it renders (Rich UI)

Open WebUI's middleware detects the `HTMLResponse` (with `Content-Disposition: inline`), emits the `embeds` event via Socket.IO, and the frontend renders it as a **sandboxed iframe**. The HTML never enters the LLM's context — rendering is deterministic, unlike the previous approach that asked the model to reproduce an HTML code block.

## VK and ukdevilz: same symptom, opposite fixes

Both were reported as "impossible to embed". They fail for unrelated reasons, and the fixes point in **opposite directions** — which is exactly why a single `referrerpolicy` change could never have rescued them:

| | VK | ukdevilz |
|---|---|---|
| What yt-dlp/server sees | resolves fine, progressive `url720` etc. | resolves nothing useful (`[generic] … 404`) |
| Real blocker | progressive URLs carry `srcIp=<extractor ip>`: valid only from the machine that minted them, so the viewer's browser gets `403` | watch page ships a jwplayer config with its own CDN stream (`cdn.pvvstream.pro/videos/<oid>/<vid>/vid_<res>p.mp4?secure=…`) |
| Referer | not the issue | **required to be absent**: `206` with no `Referer`, `403` with a foreign one |
| Route taken | `vk.com`/`vkvideo.ru` `video_ext.php?oid=&id=` (or `clip_ext.php?oid=&clip=`) — the *browser* fetches it, so the request carries the viewer's IP. No `hash` needed for public videos, no yt-dlp | extract the `file` URL server-side, embed as `<video>` in the HTML document |
| Lifetime | signed per request, minted by the browser | token expires (~2h); the report says when, re-run the tool to renew |

Consequences encoded in the code:

- `_resolve_vk_iframe` handles both VK domains (`vk.com`, `vkvideo.ru`), the `video_ext.php?oid=&id=` form, `/video<oid>_<vid>`, `/clip<oid>_<vid>` and the `?z=video<oid>_<vid>` links the site's own buttons produce. **Any** URL on those hosts is diverted away from yt-dlp, and a VK URL without parseable ids returns an explicit error instead: yt-dlp's VK mp4s carry `srcIp=<server ip>`, so rendering one as `<video>` is precisely the black frame this branch exists to stop shipping. Note the `-` in `video-<oid>_<vid>` is the sign of `oid` (negative for communities), not a separator — dropping it silently addresses a different owner's video. The probe also pulls the per-video access `hash` out of VK's embed bootstrap (`video.getHashes`) and appends it as `&hash=`: it is not a validity signal (VK hands one out for an id that does not exist), but it is the token the player is built around, so sending it removes one reason for playback to be refused.
- What the probe can never tell you about VK: the page is a JS bootstrap that answers `200` for any id, and its config API replies identically for a missing video. `player_detected: null` is the ceiling here — **playback must be confirmed in the browser**, and a black frame on VK is a sandbox/JS question, not an extraction one.
- **Age restriction (confirmed against a real 18+ video):** VK's player needs a session to confirm age, and a sandboxed embed has an opaque origin — no cookies, no storage. The player therefore renders its own **`Видео недоступно`** ("video unavailable") *inside* the frame, which looks like a tool failure and is not one. VK exposes no anonymous signal for the age flag (absent from the page HTML, and yt-dlp reports `age_limit: None`), so the tool cannot detect it in advance — it only states the possibility in the report. For that catalogue the working path is a source that proxies the stream itself (ukdevilz), because it applies no age gate; the alternative is a deployment that lets the embed hold a VK session (`iframeSandboxAllowSameOrigin`).
- `_resolve_ukdevilz_stream` fetches the watch page once and picks the highest `vid_<res>p.mp4` **belonging to that video** (the page also lists other videos' files). It sets `render_required: html-document`, and `embed_mode=url` honours it: a bare-URL render would send Open WebUI's Referer and get `403`.

What this does *not* claim: that VK plays in every sandbox configuration. The embed page is fetched by the browser, so sandbox flags still apply — that is the part no server-side check can settle.

## Requirements

- **Python 3.10+**
- **[yt-dlp](https://github.com/yt-dlp/yt-dlp)** — must be installed and available in `PATH`. Required for non-YouTube sites; YouTube embeds do **not** use yt-dlp (URL parsing only)
- **[httpx](https://www.python-httpx.org/)** — for stream URL health checks
- Open WebUI (when deploying as a tool)

### Python dependencies (for development)

- `pydantic` — for the Valves model
- `httpx` — stream health checks
- `pytest` — for running tests

## Development

### Running tests

```bash
# All tests (Python + JS)
make test

# Or individually
pip install pytest
pytest tests/           # Python tests
node tests/player_js.test.js /tmp/player.html   # JS tests (needs the HTML dump first)
```

The **Python suite** covers:
- **Iframe path** — sites with known embed URLs
- **Site page embed** — page URL → embed URL resolution, including ids that must not be mistaken for the numeric one in the page URL (`tests/test_embed_sources.py`)
- **Embed page probe** — 4xx, "video deleted" pages served with `200`, JS-built players (unknown, not broken) and the browser `User-Agent` requirement
- **Diagnostics** — `(HTMLResponse, report)` shape, `embed_mode=url` (bare URL embeds, mixing with `<video>` documents), and the no-tuple fallback
- **Direct MP4 path** — sites like Vimeo offering direct HTTPS MP4 files
- **HLS path** — sites like Dailymotion with only HLS/m3u8 streams
- **Webm fallback** — when webm is the best available format
- **No usable formats** — when only mhtml containers exist
- **Error handling** — when yt-dlp fails

The **JS suite** (`tests/player_js.test.js`) runs the sizing script that ships
inside the player document against a minimal DOM mock in **node** (no
jsdom). It covers: aspect ratio from real video dimensions vs `data-ar`
fallback, the 65% `screen.availHeight` height cap, degenerate screen values
(webview 0×0), multiple players sized independently, `reportHeight()`
postMessage, and re-fit on `loadedmetadata`/`resize`/`ResizeObserver`. The
document under test is generated by the real tool code
(`tests/dump_player_html.py`), so the JS tested is exactly what ships in
production.

### Configuration

The tool exposes three valves:

| Valve | Default | Meaning |
|---|---|---|
| `embed_mode` | `srcdoc` | `srcdoc` inlines the player document as HTML; `url` hands the site's own embed URL to the frontend so the iframe is a real navigation (see below) |
| `diagnostics` | `true` | return `(HTMLResponse, report)`; set to `false` if the deployed Open WebUI build predates tuple support (without it the embed disappears) |
| `probe_embeds` | `true` | fetch the embed page before embedding it (resolver path only); one extra request per URL |

## Experiment: `embed_mode=url` (prospective)

Open WebUI renders an embed item two ways, decided per item in `FullHeightIframe.svelte`: a string starting with `http(s)://` becomes `<iframe src=…>`, anything else becomes `<iframe srcdoc=…>`.

The `srcdoc` path (the default) has a consequence that is easy to miss: the player document's URL is `about:srcdoc`, so when it navigates the inner iframe the browser has **no referrer to send**, and the whole tree runs with an opaque origin (the sandbox has no `allow-same-origin` by default, and sandbox flags are inherited by nested iframes). Adding `referrerpolicy` to the generated iframe cannot fix that — a policy can only withhold a referrer, never create one.

The `url` path avoids it: the iframe is a real navigation to the site's embed page, so the browser sends the site's own `Referer` and the page keeps its normal origin.

Trade-off, so it is not a free win: Open WebUI gives a `src` iframe no height (a tool cannot size it), so URL embeds are ~150px tall, and `<video>` players (direct MP4/HLS) cannot be rendered this way — they stay in the HTML document. In `url` mode the tool therefore emits a mixed `embeds` event: bare URLs for site pages, one HTML document for the rest.

Cookie/storage access for the embedded site still requires the Open WebUI setting `iframeSandboxAllowSameOrigin`. Note that enabling it globally also makes `HTMLResponse` embeds same-origin with Open WebUI, which is a security decision for the administrator, not something this tool should assume.

### How to compare the two modes

Start with YouTube: it is known to be referrer-sensitive (missing-referrer embeds fail with a player error instead of playing), it has no age gate, and the fast-path needs no yt-dlp, so it isolates the render path from the extractor.

1. Run the same URL twice, once per `embed_mode`, in the same deployment.
2. In DevTools → Network, compare the request to the embed URL: is a `Referer` sent?
3. Compare playback. If `url` plays and `srcdoc` does not, the sandbox/referrer caused it. If both fail, test the site's URL directly in a tab — and try `iframeSandboxAllowSameOrigin` before touching more code.
4. `player_detected: true` proves the server got a player page; it does **not** prove the browser renders it.

## License

MIT
