# Video Embedder

An [Open WebUI](https://openwebui.com/) tool that uses `yt-dlp` to extract video metadata and generates **ready-to-embed HTML**. Supports direct MP4, HLS streams, and iframe embeds.

## How it works

1. You give it one or more video page URLs (e.g., from YouTube, Vimeo, Dailymotion, etc.)
2. **YouTube URLs are handled without yt-dlp**: the video ID is extracted directly from the URL and the official `youtube.com/embed/<id>` iframe is built (yt-dlp's `extract_info` is unreliable for YouTube — bot checks / rate limiting can fail even for embeddable videos).
3. For every other site it runs `yt-dlp` under the hood to extract metadata and available formats
4. It selects the **best quality format** automatically and builds a self-contained player
5. The tool returns a **Rich UI embed** (`HTMLResponse`) that Open WebUI renders inline in the chat as a sandboxed iframe — the LLM never sees the HTML

## Supported embed modes

The tool picks the best strategy depending on the source site:

### 🖼️ Iframe embed
For sites with known embed URLs, the tool generates an `<iframe>` pointing to the platform's official embed page. No CORS issues.

Currently mapped: **YouTube** (`youtube.com` / `youtu.be`, handled by URL parsing without yt-dlp).

The YouTube iframe uses `?rel=0` (hides related videos). It does **not** autoplay and keeps sound on — the user starts playback manually.

### ▶️ Direct video embed
For sites that offer **direct HTTPS MP4** URLs (e.g., Vimeo), the tool generates a `<video>` tag using the highest-resolution MP4 available.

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

## Usage (Open WebUI)

Once installed as an Open WebUI tool, the function `embed_videos` becomes available to the LLM:

```
embed_videos(urls=["https://www.youtube.com/watch?v=...", "https://vimeo.com/..."])
```

**Parameters:**
- `urls` — list of video page URLs to process

**Returns:** a **Rich UI embed** (`HTMLResponse`) — the player(s) render inline in the chat via a sandboxed iframe. This is a terminal result: the LLM receives only the middleware's generic message and does not need to reproduce any HTML.

## Embed HTML

The embed is fully self-contained — the player markup and sizing script are built into the tool (no external files required).

The returned document contains one `.player` per video:

| Player | Used for |
|---|---|
| `<iframe>` | Sites with known embed URLs (autoplay + fullscreen allowed) |
| `<video>` | Direct MP4 and HLS stream embeds (`autoplay muted loop playsinline controls`) |

Each player is sized by a single script that:

- fits the chat container width, with the height **capped at 65% of the available screen height** (`screen.availHeight` — `vh` units are useless inside the sandboxed iframe)
- uses the video's **real aspect ratio** from the `loadedmetadata` event (`videoWidth`/`videoHeight`), never a made-up ratio; yt-dlp's metadata dimensions serve as a provisional `data-ar` (16/9 fallback)
- reports its height to the parent via `reportHeight()` (`postMessage` `iframe:height`) so the iframe hugs the content
- re-fits on `loadedmetadata`/`loadeddata`/`canplay`, `resize`, and a `ResizeObserver`

When multiple videos are requested, all players are stacked in a single document.

## How it renders (Rich UI)

Open WebUI's middleware detects the `HTMLResponse` (with `Content-Disposition: inline`), emits the `embeds` event via Socket.IO, and the frontend renders it as a **sandboxed iframe**. The HTML never enters the LLM's context — rendering is deterministic, unlike the previous approach that asked the model to reproduce an HTML code block.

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

The tool exposes two configurable valves in Open WebUI:

| Valve | Type | Default | Description |
|---|---|---|---|
| `proxy_url` | `str` | `""` | Proxy for yt-dlp extraction and stream HEAD checks. Schemes: `http://`, `https://`, `socks5://`. Credentials embeddable: `http://user:pass@host:port`. Empty = direct connection. |
| `proxy_verify` | `bool` | `true` | Verify the proxy's TLS certificate. Set to `false` to disable verification entirely (self-signed / MITM proxy certificates). |
| `proxy_ca_cert` | `str` | `""` | Proxy CA certificate to trust, instead of disabling verification. Paste the ASCII-armored PEM (one or more `-----BEGIN CERTIFICATE-----` blocks) or a path to an existing CA bundle file on the host. Ignored when `proxy_verify` is `false`. Empty = system trust store. |

Certificate resolution: when `proxy_ca_cert` is pasted as PEM it is written to a temporary file and handed to yt-dlp (`cafile`) and httpx (`verify=<path>`), so verification still happens — but against the proxy's own CA. If the value is an existing filesystem path it is used directly. A value that is neither valid PEM nor an existing file makes the URL fail with an informative error instead of silently skipping verification.

The proxy is used for **both** yt-dlp extraction (non-YouTube sites) and the httpx HEAD checks against direct MP4/HLS stream URLs. YouTube fast-path embeds make no network calls and are unaffected.

## License

MIT
