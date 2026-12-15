"""
Universal Media Downloader using yt-dlp & FFmpeg.
Supports video/audio downloads, clipping, and metadata extraction across:
- YouTube (Videos, Shorts, Playlists, Unlisted & Private via cookies)
- TikTok (Videos, Reels, Audio tracks)
- Instagram (Reels, Posts, Stories, IGTV)
- Facebook (Videos, Watch, Reels, Groups)
- X / Twitter (Videos, Clips, Broadcasts)
- Reddit (Videos with audio muxing)
- Vimeo, LinkedIn, Twitch, Bilibili, Dailymotion
- Direct Video Streams (MP4, WebM, HLS m3u8, DASH mpd)
- Universal Web Pages (HTML5 video scraping, embedded iframes)
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, Any, Optional, Callable, List
import yt_dlp
import yt_dlp.utils

from core.job_manager import CancellationToken
from utils.filesystem import ensure_dir, sanitize_filename
from utils.logger import logger
from utils.time_utils import seconds_to_hms, parse_timestamp_str
from video.ffmpeg_finder import get_ffmpeg_path

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


def find_default_cookies_file() -> Optional[Path]:
    """
    Searches for an existing cookies.txt file or initializes auto-cookies for universal downloads:
    1. Environment variables COOKIES_DATA, COOKIES_TXT, or DEFAULT_COOKIES (written to temp cookies.txt)
    2. Local workspace: Path.cwd() / "cookies.txt"
    3. Project root: Path(__file__).resolve().parent.parent / "cookies.txt"
    4. User home LocalStudy configuration folder (~/.localstudy/cookies.txt)
    5. User Downloads folder (~/Downloads/cookies.txt)
    6. Bundled default cookies: Path(__file__).resolve().parent / "default_cookies.txt" (copied to temp cookies.txt)
    """
    # 1. Environment variables (e.g. on Vercel deployment)
    env_cookies = os.environ.get("COOKIES_DATA") or os.environ.get("COOKIES_TXT") or os.environ.get("DEFAULT_COOKIES")
    if env_cookies and env_cookies.strip():
        tmp_env = Path(tempfile.gettempdir()) / "cookies.txt"
        try:
            tmp_env.write_text(env_cookies.strip(), encoding="utf-8")
            return tmp_env.resolve()
        except Exception:
            pass

    # 2. Local workspace and user directory candidates
    candidates = [
        Path.cwd() / "cookies.txt",
        Path(__file__).resolve().parent.parent / "cookies.txt",
        Path.home() / ".localstudy" / "cookies.txt",
        Path.home() / "Downloads" / "cookies.txt",
        Path(tempfile.gettempdir()) / "cookies.txt",
    ]
    for p in candidates:
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                return p.resolve()
        except Exception:
            continue

    # 3. Bundled default auto-cookies for serverless / cloud deployment
    bundled = Path(__file__).resolve().parent / "default_cookies.txt"
    if bundled.exists() and bundled.is_file() and bundled.stat().st_size > 0:
        tmp_bundled = Path(tempfile.gettempdir()) / "cookies.txt"
        try:
            shutil.copy2(bundled, tmp_bundled)
            return tmp_bundled.resolve()
        except Exception:
            return bundled.resolve()

    return None


# ================= BROWSER-COOKIES SAFETY =================
# `cookiesfrombrowser` makes yt-dlp abort with
#   "ERROR: could not find chrome cookies database in ..."
# when the named browser/profile does not exist on this host -- which is
# ALWAYS the case on serverless hosts (Vercel/sandbox: no user browser
# profile at all, e.g. /home/sbx_user1051/.config/google-chrome) and
# often on headless/CI machines. A missing browser DB must therefore
# never be fatal: skip it and fall back to cookiefile / no cookies.

_SERVERLESS_ENV_VARS = (
    "VERCEL", "VERCEL_ENV", "AWS_EXECUTION_ENV", "AWS_LAMBDA_FUNCTION_NAME",
    "FUNCTIONS_WORKER_RUNTIME", "NETLIFY", "RAILWAY_ENVIRONMENT",
    "FLY_APP_NAME", "K_SERVICE", "SANDBOX",
)


def is_serverless_environment() -> bool:
    """True on Vercel/AWS/etc. where no local browser profile can exist."""
    return any(os.environ.get(k) for k in _SERVERLESS_ENV_VARS)


def _chromium_cookie_candidates(base: Path) -> List[Path]:
    return [
        base / "Default" / "Cookies",
        base / "Default" / "Network" / "Cookies",
        base / "Cookies",
    ]


def _browser_cookie_db_candidates(browser: Any) -> List[Path]:
    """Known cookie-DB locations for `browser` on this OS (best effort)."""
    name = browser[0] if isinstance(browser, (tuple, list)) and browser else browser
    name = str(name or "").strip().lower()
    home = Path.home()
    candidates: List[Path] = []

    if sys.platform.startswith("win"):
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        roaming = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        bases = {
            "chrome": local / "Google" / "Chrome" / "User Data",
            "chromium": local / "Chromium" / "User Data",
            "edge": local / "Microsoft" / "Edge" / "User Data",
            "brave": local / "BraveSoftware" / "Brave-Browser" / "User Data",
            "vivaldi": local / "Vivaldi" / "User Data",
            "opera": roaming / "Opera Software" / "Opera Stable",
        }
        if name in bases:
            candidates += _chromium_cookie_candidates(bases[name])
        elif name == "firefox":
            candidates += list((roaming / "Mozilla" / "Firefox" / "Profiles").glob("*/cookies.sqlite"))
    elif sys.platform == "darwin":
        app_support = home / "Library" / "Application Support"
        bases = {
            "chrome": app_support / "Google" / "Chrome",
            "chromium": app_support / "Chromium",
            "edge": app_support / "Microsoft Edge",
            "brave": app_support / "BraveSoftware" / "Brave-Browser",
            "opera": app_support / "com.operasoftware.Opera",
            "vivaldi": app_support / "Vivaldi",
        }
        if name in bases:
            candidates += _chromium_cookie_candidates(bases[name])
        elif name == "firefox":
            candidates += list((app_support / "Firefox" / "Profiles").glob("*/cookies.sqlite"))
        elif name == "safari":
            candidates.append(home / "Library" / "Containers" / "com.apple.Safari" / "Data" / "Library" / "Cookies" / "Cookies.binarycookies")
    else:  # linux and other *nix
        config = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
        bases = {
            "chrome": config / "google-chrome",
            "chromium": config / "chromium",
            "edge": config / "microsoft-edge",
            "brave": config / "BraveSoftware" / "Brave-Browser",
            "opera": config / "opera",
            "vivaldi": config / "vivaldi",
        }
        if name in bases:
            candidates += _chromium_cookie_candidates(bases[name])
        elif name == "firefox":
            candidates += list((home / ".mozilla" / "firefox").glob("*/cookies.sqlite"))
            candidates += list((home / "snap" / "firefox" / "common" / ".mozilla" / "firefox").glob("*/cookies.sqlite"))
    return candidates


def browser_cookies_available(browser: Any) -> Optional[bool]:
    """
    True/False if we can tell whether `browser`'s cookie DB exists here,
    None if unknown (caller may try, with retry fallback). Always False
    on serverless hosts (no user browser profile can exist there).
    """
    if not browser:
        return False
    if is_serverless_environment():
        return False
    candidates = _browser_cookie_db_candidates(browser)
    if not candidates:
        return None
    return any(p.exists() for p in candidates)


def is_missing_browser_cookies_error(exc: BaseException) -> bool:
    """Matches yt-dlp's fatal 'could not find chrome cookies database' error."""
    msg = str(exc).lower()
    return "cookies database" in msg and "could not find" in msg


def apply_cookie_options(
    ydl_opts: Dict[str, Any],
    cookies_path: Optional[Path | str] = None,
    cookies_browser: Any = None,
) -> None:
    """
    Resolve yt-dlp cookie options without ever requiring a browser DB:
    explicit cookiefile > browser (only if its DB exists) > bundled default.
    Strips `cookiesfrombrowser` (with a warning) instead of letting
    yt-dlp abort when the browser/profile is absent (e.g. on Vercel).
    """
    ydl_opts.pop("cookiesfrombrowser", None)
    if cookies_path and Path(cookies_path).exists():
        ydl_opts["cookiefile"] = str(Path(cookies_path).resolve())
        return
    ydl_opts.pop("cookiefile", None)
    if cookies_browser:
        if browser_cookies_available(cookies_browser) is not False:
            ydl_opts["cookiesfrombrowser"] = (
                (cookies_browser,) if isinstance(cookies_browser, str) else tuple(cookies_browser)
            )
            return
        logger.warning(
            f"Skipping cookiesfrombrowser={cookies_browser!r}: no browser cookie "
            "database on this host (serverless/headless); falling back to default cookies.txt."
        )
    default_cookies = find_default_cookies_file()
    if default_cookies and Path(default_cookies).exists():
        ydl_opts["cookiefile"] = str(Path(default_cookies).resolve())


# YouTube player-client strategies, tried in order until one returns
# downloadable formats. Hard-coding ["android", "ios", "web", "mweb"]
# (the old behaviour) broke in 2026: android/ios are now SABR-only
# (storyboards, no media URLs) and web/mweb hit the datacenter-IP
# "Sign in to confirm you're not a bot" check, so most public videos
# failed with "Authentication required" despite needing no login.
# yt-dlp's defaults include the JS-less `visionos` client, and
# `android_sdkless` also returns real https/HLS formats -- both work
# without cookies, a JS runtime, or a PO-token provider.
YOUTUBE_CLIENT_STRATEGIES: List[Optional[Dict[str, Any]]] = [
    None,  # yt-dlp defaults (unauthed: visionos,web / authed: web_embedded,...)
    {"player_client": ["visionos", "android_sdkless"]},
    {"player_client": ["android_sdkless"]},
    {"player_client": ["android", "ios"], "player_skip": ["configs", "webpage"]},
]

_YOUTUBE_RETRYABLE_ERRORS = (
    "sign in to confirm", "login_required", "requested format is not available",
    "po token", "sabr", "the page needs to be reloaded", "use --cookies",
    "no video formats", "http error 429", "http error 403",
)


def _is_youtube_url(url: str) -> bool:
    u = (url or "").lower()
    return "youtube.com" in u or "youtu.be" in u


def _has_downloadable_formats(info: Dict[str, Any]) -> bool:
    for f in info.get("formats") or []:
        if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("ext") != "mhtml":
            return True
    return False


def _is_retryable_youtube_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(s in msg for s in _YOUTUBE_RETRYABLE_ERRORS)


def _detect_js_runtime_opts() -> Dict[str, Any]:
    """Enable yt-dlp's EJS challenge solver when a JS runtime is on PATH.

    Visionos/android_sdkless are JS-less, so serverless hosts without a
    runtime still work; desktops with deno/node get full format sets.
    """
    runtimes = {name: {} for name in ("deno", "node", "quickjs", "bun") if shutil.which(name)}
    if not runtimes:
        return {}
    return {"remote_components": ["ejs:github"], "js_runtimes": runtimes}


def _strip_browser_cookies(opts: Dict[str, Any], also_mirror_into: Optional[Dict[str, Any]] = None) -> None:
    for target in (opts, also_mirror_into):
        if target is None:
            continue
        target.pop("cookiesfrombrowser", None)
        default_cookies = find_default_cookies_file()
        if default_cookies and Path(default_cookies).exists():
            target["cookiefile"] = str(Path(default_cookies).resolve())


# ================= ANONYMOUS INSTANCE FALLBACK (YouTube) =================
# From datacenter/serverless egress IPs (e.g. Vercel/AWS Lambda) YouTube
# login-gates *every* player client ("Sign in to confirm you're not a
# bot") for most videos -- no client rotation, PO token, or impersonation
# fixes IP reputation, and the user should not have to supply login
# cookies just to paste a public link. Public Invidious/Piped instances
# resolve the same googlevideo stream URLs from their own egress;
# verified 2026-12: those URLs also download fine from other IPs
# (HTTP 206 on range requests). Chain: Invidious -> Piped -> oEmbed
# (metadata-only last resort so analyze still shows the preview).

def _http_get_json(url: str, timeout: float = 12.0) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def youtube_video_id(url: str) -> Optional[str]:
    m = re.search(
        r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/|live/|v/)|youtu\.be/)([0-9A-Za-z_-]{11})",
        url or "",
    )
    return m.group(1) if m else None


_invidious_hosts_cache: tuple[float, List[str]] = (0.0, [])


def _invidious_api_hosts() -> List[str]:
    """Known-good API-open instance first, then api.invidious.io discovery."""
    env_hosts = [h.strip() for h in os.environ.get("INVIDIOUS_INSTANCES", "").split(",") if h.strip()]
    hosts: List[str] = list(dict.fromkeys(env_hosts + ["yt.chocolatemoo53.com"]))
    global _invidious_hosts_cache
    ts, cached = _invidious_hosts_cache
    if cached and time.time() - ts < 600:
        discovered = cached
    else:
        discovered = []
        try:
            data = _http_get_json("https://api.invidious.io/instances.json", timeout=5.0)
            for entry in data if isinstance(data, list) else []:
                try:
                    name, info = entry[0], entry[1] or {}
                    if info.get("type") == "https" and info.get("api"):
                        discovered.append(name)
                except Exception:
                    continue
        except Exception:
            pass
        _invidious_hosts_cache = (time.time(), discovered)
    return list(dict.fromkeys(hosts + discovered))


def _piped_api_hosts() -> List[str]:
    env_hosts = [h.strip().rstrip("/") for h in os.environ.get("PIPED_INSTANCES", "").split(",") if h.strip()]
    defaults = ["https://pipedapi.kavin.rocks", "https://api.piped.private.coffee", "https://pipedapi.ducks.party"]
    return list(dict.fromkeys(env_hosts + defaults))


def _codec_from_type(type_str: str) -> str:
    m = re.search(r'codecs="([^"]+)"', type_str or "")
    return m.group(1).split(",")[0].strip() if m else ""


def _height_from_resolution(resolution: Optional[str], quality_label: Optional[str] = None) -> int:
    for txt in (resolution or "", quality_label or ""):
        m = re.match(r"(\d+)", txt.strip())
        if m:
            return int(m.group(1))
    return 0


def _info_from_invidious(data: Dict[str, Any]) -> Dict[str, Any]:
    formats: List[Dict[str, Any]] = []
    seen = set()

    def add(fmt_data, progressive=False):
        url = fmt_data.get("url")
        type_str = fmt_data.get("type") or ""
        if not url:
            return
        itag = str(fmt_data.get("itag") or "")
        height = _height_from_resolution(fmt_data.get("resolution"), fmt_data.get("qualityLabel"))
        key = (itag, height, type_str.split(";")[0])
        if key in seen:
            return
        seen.add(key)
        is_audio = type_str.startswith("audio/")
        codec = _codec_from_type(type_str) or fmt_data.get("encoding") or ""
        ext = (fmt_data.get("container") or type_str.split("/")[ -1].split(";")[0] or "mp4").strip()
        bitrate = float(fmt_data.get("bitrate") or 0)
        formats.append({
            "format_id": itag,
            "url": url,
            "ext": ext,
            "vcodec": "none" if is_audio else (codec or "avc1"),
            "acodec": "none" if not is_audio and not progressive else (
                codec if is_audio else (fmt_data.get("audioEncoding") or "mp4a")
            ),
            "height": height or None,
            "width": None,
            "fps": fmt_data.get("fps"),
            "abr": round(bitrate / 1000, 1) if is_audio and bitrate else None,
            "filesize": int(fmt_data["size"]) if str(fmt_data.get("size") or "").isdigit() else None,
            "format_note": fmt_data.get("qualityLabel") or fmt_data.get("resolution") or ext,
            "protocol": "https",
        })

    for f in data.get("formatStreams") or []:
        add(f, progressive=True)
    for f in data.get("adaptiveFormats") or []:
        add(f)

    thumbs = data.get("videoThumbnails") or []
    thumbnail = ""
    if thumbs:
        best = max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
        thumbnail = best.get("url") or ""

    return {
        "id": data.get("videoId") or "",
        "title": data.get("title") or "Untitled Media",
        "duration": float(data.get("lengthSeconds") or 0),
        "uploader": data.get("author") or "Unknown Creator",
        "channel": data.get("author") or "",
        "description": (data.get("description") or "")[:500],
        "thumbnail": thumbnail,
        "view_count": data.get("viewCount") or 0,
        "formats": formats,
        "url": f"https://www.youtube.com/watch?v={data.get('videoId') or ''}",
    }


def _fetch_invidious_info(video_id: str) -> Optional[Dict[str, Any]]:
    for host in _invidious_api_hosts()[:4]:
        try:
            host = host if "://" in host else f"https://{host}"
            data = _http_get_json(f"{host.rstrip('/')}/api/v1/videos/{video_id}", timeout=12.0)
            info = _info_from_invidious(data)
            if _has_downloadable_formats(info):
                logger.info(f"YouTube fallback via Invidious {host}: {video_id}")
                return info
        except Exception as e:
            logger.debug(f"Invidious {host} failed for {video_id}: {e}")
            continue
    return None


def _info_from_piped(data: Dict[str, Any], video_id: str) -> Dict[str, Any]:
    formats: List[Dict[str, Any]] = []
    for f in data.get("videoStreams") or []:
        mime = f.get("mimeType") or "video/mp4"
        formats.append({
            "format_id": f.get("quality") or "",
            "url": f.get("url"),
            "ext": mime.split("/")[-1].split(";")[0],
            "vcodec": f.get("codec") or "avc1",
            "acodec": "none" if f.get("videoOnly") else "mp4a",
            "height": f.get("height") or _height_from_resolution(f.get("quality")),
            "fps": f.get("fps"),
            "abr": None,
            "filesize": None,
            "format_note": f.get("quality") or "",
            "protocol": "https",
        })
    for f in data.get("audioStreams") or []:
        mime = f.get("mimeType") or "audio/mp4"
        formats.append({
            "format_id": f.get("quality") or "",
            "url": f.get("url"),
            "ext": mime.split("/")[-1].split(";")[0],
            "vcodec": "none",
            "acodec": f.get("codec") or "mp4a",
            "height": None,
            "fps": None,
            "abr": None,
            "filesize": None,
            "format_note": f.get("quality") or "",
            "protocol": "https",
        })
    return {
        "id": video_id,
        "title": data.get("title") or "Untitled Media",
        "duration": float(data.get("duration") or 0),
        "uploader": data.get("uploader") or "Unknown Creator",
        "channel": data.get("uploader") or "",
        "description": (data.get("description") or "")[:500],
        "thumbnail": data.get("thumbnailUrl") or "",
        "view_count": data.get("views") or 0,
        "formats": [f for f in formats if f.get("url")],
        "url": f"https://www.youtube.com/watch?v={video_id}",
    }


def _fetch_piped_info(video_id: str) -> Optional[Dict[str, Any]]:
    for host in _piped_api_hosts()[:3]:
        try:
            data = _http_get_json(f"{host}/streams/{video_id}", timeout=10.0)
            info = _info_from_piped(data, video_id)
            if _has_downloadable_formats(info):
                logger.info(f"YouTube fallback via Piped {host}: {video_id}")
                return info
        except Exception as e:
            logger.debug(f"Piped {host} failed for {video_id}: {e}")
            continue
    return None


def _fetch_oembed_info(video_id: str) -> Optional[Dict[str, Any]]:
    """Metadata-only last resort (no streams): analyze still succeeds."""
    try:
        data = _http_get_json(
            f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json",
            timeout=8.0,
        )
        return {
            "id": video_id,
            "title": data.get("title") or "Untitled Media",
            "duration": 0,
            "uploader": data.get("author_name") or "Unknown Creator",
            "channel": data.get("author_name") or "",
            "description": "",
            "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "view_count": 0,
            "formats": [],
            "url": f"https://www.youtube.com/watch?v={video_id}",
        }
    except Exception:
        return None


def fetch_anonymous_youtube_info(url: str) -> Optional[tuple[Dict[str, Any], str]]:
    """(info, source) from Invidious/Piped, or metadata-only oEmbed info."""
    video_id = youtube_video_id(url)
    if not video_id:
        return None
    info = _fetch_invidious_info(video_id)
    if info:
        return info, "invidious"
    info = _fetch_piped_info(video_id)
    if info:
        return info, "piped"
    info = _fetch_oembed_info(video_id)
    if info:
        return info, "oembed"
    return None


def extract_info_with_strategies(url: str, ydl_opts: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """
    extract_info() with cookie-DB fallback and, for YouTube, player-client
    rotation (see YOUTUBE_CLIENT_STRATEGIES). Returns (info, opts_used) so
    downloaders can reuse the client set that actually worked. A result
    with metadata but no downloadable formats is kept as a last resort
    instead of failing outright.
    """
    is_yt = _is_youtube_url(url)
    strategies: List[Any] = [(s, True) for s in YOUTUBE_CLIENT_STRATEGIES] if is_yt else [(None, False)]
    last_exc: Optional[Exception] = None
    fallback_info: Optional[Dict[str, Any]] = None
    fallback_opts: Optional[Dict[str, Any]] = None

    for strategy, use_strategy in strategies:
        opts = dict(ydl_opts)
        if use_strategy:
            ea = dict(opts.get("extractor_args") or {})
            if strategy is None:
                ea.pop("youtube", None)
            else:
                ea["youtube"] = dict(strategy)
            if ea:
                opts["extractor_args"] = ea
            else:
                opts.pop("extractor_args", None)
            opts.update(_detect_js_runtime_opts())

        try:
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False) or {}
            except Exception as e:
                if "cookiesfrombrowser" in opts and is_missing_browser_cookies_error(e):
                    logger.warning(f"Browser cookies unavailable ({e}); retrying without them: {url}")
                    _strip_browser_cookies(opts, also_mirror_into=ydl_opts)
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=False) or {}
                else:
                    raise
        except Exception as e:
            last_exc = e
            if not is_yt or not _is_retryable_youtube_error(e):
                raise
            logger.warning(f"YouTube client strategy {strategy!r} failed for {url}: {e}; trying next strategy")
            continue

        if is_yt and not _has_downloadable_formats(info):
            if fallback_info is None:
                fallback_info, fallback_opts = info, opts
            logger.warning(f"YouTube client strategy {strategy!r} returned no downloadable formats for {url}; trying next strategy")
            continue
        return info, opts

    if is_yt:
        # Every player client was login-gated from this egress IP (typical
        # on Vercel/AWS). Fall back to anonymous instances -- paste-and-go,
        # no login cookies needed -- before giving up.
        anonymous = fetch_anonymous_youtube_info(url)
        if anonymous is not None:
            anon_info, source = anonymous
            anon_opts = dict(ydl_opts)
            anon_opts["_source"] = source
            if _has_downloadable_formats(anon_info):
                return anon_info, anon_opts
            if fallback_info is None:
                fallback_info, fallback_opts = anon_info, anon_opts

    if fallback_info is not None:
        return fallback_info, fallback_opts or dict(ydl_opts)
    if last_exc is not None:
        raise last_exc
    return {}, dict(ydl_opts)


def extract_info_with_cookie_fallback(url: str, ydl_opts: Dict[str, Any]) -> Dict[str, Any]:
    """
    extract_info() that retries once without `cookiesfrombrowser` (falling
    back to the bundled default cookiefile) if yt-dlp aborts because the
    browser cookie DB is missing -- belt-and-braces for paths our
    pre-check could not predict. For YouTube URLs it also rotates player
    clients (see extract_info_with_strategies) so public videos work
    without any login cookies.
    """
    info, _ = extract_info_with_strategies(url, ydl_opts)
    return info


def detect_platform(url: str) -> Dict[str, Any]:
    """
    Analyzes any URL and auto-detects the host platform, icon, styling tag, and operational tip.
    Supports YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, Vimeo, LinkedIn, Twitch,
    Bilibili, direct streams (.mp4, .m3u8, .mpd, etc.), and universal web portals.
    """
    url_lower = url.lower().strip()
    if not url_lower or not url_lower.startswith(("http://", "https://")):
        return {
            "platform": "unknown",
            "name": "Auto-Detecting",
            "icon": "🌐",
            "color": "#64748B",
            "tag": "All Media Platforms Supported",
            "tip": "Paste any video link: YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, or web stream."
        }

    # 1. YouTube
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return {
            "platform": "youtube",
            "name": "YouTube",
            "icon": "🔴",
            "color": "#EF4444",
            "tag": "YouTube Video / Short",
            "tip": "Supports up to 4K 60fps merging, unlisted & private video access via universal auto-cookies."
        }

    # 2. TikTok
    if "tiktok.com" in url_lower:
        return {
            "platform": "tiktok",
            "name": "TikTok",
            "icon": "🎵",
            "color": "#06B6D4",
            "tag": "TikTok Video / Reel",
            "tip": "Direct HD video and original audio extraction without watermark via universal auto-cookies."
        }

    # 3. Instagram
    if "instagram.com" in url_lower or "instagr.am" in url_lower:
        return {
            "platform": "instagram",
            "name": "Instagram",
            "icon": "📸",
            "color": "#E1306C",
            "tag": "Instagram Reel / Post",
            "tip": "Public & private reels, posts, and stories unlocked via universal auto-cookies."
        }

    # 4. Facebook
    if "facebook.com" in url_lower or "fb.watch" in url_lower or "fb.com" in url_lower:
        return {
            "platform": "facebook",
            "name": "Facebook",
            "icon": "🔵",
            "color": "#1877F2",
            "tag": "Facebook Video / Watch",
            "tip": "High definition video & watch reel downloads with universal auto-cookies."
        }

    # 5. Twitter / X
    if "twitter.com" in url_lower or "x.com" in url_lower or "//t.co/" in url_lower or url_lower.startswith("https://t.co/"):
        return {
            "platform": "twitter",
            "name": "X (Twitter)",
            "icon": "🔲",
            "color": "#94A3B8",
            "tag": "X / Twitter Media",
            "tip": "Extracts highest available bitrate MP4 video stream from tweet or Spaces via universal auto-cookies."
        }

    # 6. Reddit
    if "reddit.com" in url_lower or "redd.it" in url_lower:
        return {
            "platform": "reddit",
            "name": "Reddit",
            "icon": "🟠",
            "color": "#FF4500",
            "tag": "Reddit Video Post",
            "tip": "Automatically merges separate Reddit video and audio streams into single MP4 via auto-cookies."
        }

    # 7. Threads
    if "threads.net" in url_lower:
        return {
            "platform": "threads",
            "name": "Threads",
            "icon": "🧵",
            "color": "#1E293B",
            "tag": "Threads Video Post",
            "tip": "Direct HD video and post extraction via universal auto-cookies."
        }

    # 8. Pinterest
    if "pinterest.com" in url_lower or "pin.it" in url_lower:
        return {
            "platform": "pinterest",
            "name": "Pinterest",
            "icon": "📌",
            "color": "#E60023",
            "tag": "Pinterest Video Pin",
            "tip": "High quality video and animation pin downloads via auto-cookies."
        }

    # 9. Vimeo
    if "vimeo.com" in url_lower:
        return {
            "platform": "vimeo",
            "name": "Vimeo",
            "icon": "🔷",
            "color": "#1AB7EA",
            "tag": "Vimeo Educational Stream",
            "tip": "Downloads master high-definition educational video stream via auto-cookies."
        }

    # 10. LinkedIn
    if "linkedin.com" in url_lower:
        return {
            "platform": "linkedin",
            "name": "LinkedIn",
            "icon": "👔",
            "color": "#0A66C2",
            "tag": "LinkedIn Learning / Feed",
            "tip": "Course videos and educational feed streams via auto-cookies."
        }

    # 11. Twitch
    if "twitch.tv" in url_lower:
        return {
            "platform": "twitch",
            "name": "Twitch",
            "icon": "🟣",
            "color": "#9146FF",
            "tag": "Twitch Broadcast / Clip",
            "tip": "Stream recordings, highlights, and clip downloads."
        }

    # 12. Bilibili
    if "bilibili.com" in url_lower or "b23.tv" in url_lower:
        return {
            "platform": "bilibili",
            "name": "Bilibili",
            "icon": "📺",
            "color": "#00A1D6",
            "tag": "Bilibili Tutorial",
            "tip": "High quality video and audio tutorials via auto-cookies."
        }

    # 13. Direct Media Stream (MP4, HLS, DASH, etc.)
    direct_exts = [".mp4", ".m3u8", ".mpd", ".webm", ".mov", ".flv", ".m4v", ".avi"]
    if any(ext in url_lower for ext in direct_exts):
        return {
            "platform": "direct",
            "name": "Direct Stream",
            "icon": "⚡",
            "color": "#10B981",
            "tag": "Direct HLS / DASH / MP4 Link",
            "tip": "Direct video stream. FFmpeg merges segments automatically into MP4."
        }

    # 14. Universal Web Video Portal
    return {
        "platform": "generic",
        "name": "Web Media",
        "icon": "🌐",
        "color": "#38BDF8",
        "tag": "Universal Web Video",
        "tip": "Universal web video stream. Compatible with cookies authentication across all websites."
    }


def _pick_instance_formats(info: Dict[str, Any], mode: str, format_preset: str, container: str):
    """(video_fmt, audio_fmt) best pair from instance/piped-style formats."""
    formats = [f for f in (info.get("formats") or []) if f.get("url")]
    videos = [f for f in formats if (f.get("vcodec") or "none") != "none" and f.get("ext") != "mhtml"]
    audios = [f for f in formats if (f.get("vcodec") or "none") == "none" and (f.get("acodec") or "none") != "none"]
    progressive = [f for f in videos if (f.get("acodec") or "none") != "none"]

    target_height = None
    m = re.match(r"(\d+)p", format_preset or "")
    if m:
        target_height = int(m.group(1))

    def height_ok(f):
        return target_height is None or (f.get("height") or 0) <= target_height

    if mode == "audio":
        pool = audios or progressive
        pool.sort(key=lambda f: (f.get("abr") or 0), reverse=True)
        return (None, pool[0] if pool else None)

    # Video: prefer container-native pair, highest (<= target) resolution.
    want_video_ext = "webm" if (container or "").lower() == "webm" else "mp4"
    want_audio_ext = "webm" if want_video_ext == "webm" else "m4a"
    vpool = [f for f in videos if height_ok(f)] or videos
    vpool.sort(key=lambda f: (
        0 if (f.get("ext") or "") == want_video_ext else 1,
        -(f.get("height") or 0),
        -(f.get("abr") or 0),
    ))
    apool = sorted(audios, key=lambda f: (0 if (f.get("ext") or "") == want_audio_ext else 1, -(f.get("abr") or 0)))
    video_fmt = vpool[0] if vpool else None
    audio_fmt = apool[0] if apool else None
    if video_fmt is not None and (video_fmt.get("acodec") or "none") != "none":
        audio_fmt = None  # progressive single-file format
    if video_fmt is None and progressive:
        video_fmt = progressive[0]
        audio_fmt = None
    return video_fmt, audio_fmt


def _download_url_to_file(url: str, dest: Path, progress_callback=None, label: str = "media") -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    done = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress_callback and total:
                progress_callback(10.0 + 70.0 * done / total, f"Downloading {label}: {done // (1024 * 1024)}/{total // (1024 * 1024)} MB")
    return dest


def download_from_instance_info(
    info: Dict[str, Any],
    output_dir: Path | str,
    mode: str = "video",
    format_preset: str = "best_mp4",
    container: str = "mp4",
    start_time: Optional[float | str] = None,
    end_time: Optional[float | str] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
) -> Path:
    """
    Download/mux/convert formats resolved via Invidious/Piped (direct
    googlevideo URLs) with plain HTTP + FFmpeg -- used when yt-dlp itself
    is login-gated from this host's IP. Mirrors download_media modes.
    """
    import subprocess

    out_dir = ensure_dir(output_dir)
    ffmpeg_bin = get_ffmpeg_path()
    title = sanitize_filename(info.get("title") or "video")
    start_sec = parse_timestamp_str(str(start_time)) if isinstance(start_time, str) else start_time
    end_sec = parse_timestamp_str(str(end_time)) if isinstance(end_time, str) else end_time
    is_clip = mode == "clip" or (start_sec and float(start_sec) > 0) or (end_sec and float(end_sec) > 0)
    base = f"{title}_clip" if is_clip else title

    video_fmt, audio_fmt = _pick_instance_formats(info, "audio" if mode == "audio" else "video", format_preset, container)
    if not video_fmt and not audio_fmt:
        raise RuntimeError("No downloadable formats in anonymous-instance response.")

    if progress_callback:
        progress_callback(15.0, "Downloading anonymous-instance stream...")
    tmp_video = tmp_audio = None
    if video_fmt:
        tmp_video = _download_url_to_file(video_fmt["url"], out_dir / f".{base}.video{'.' + (video_fmt.get('ext') or 'mp4')}", progress_callback, "video")
    if audio_fmt:
        tmp_audio = _download_url_to_file(audio_fmt["url"], out_dir / f".{base}.audio{'.' + (audio_fmt.get('ext') or 'm4a')}", progress_callback, "audio")

    try:
        if mode == "audio":
            target = audio_fmt or video_fmt
            codec_map = {
                "mp3_320": (".mp3", ["-codec:a", "libmp3lame", "-b:a", "320k"]),
                "mp3_192": (".mp3", ["-codec:a", "libmp3lame", "-b:a", "192k"]),
                "m4a": (".m4a", ["-codec:a", "aac", "-b:a", "192k"]),
                "aac": (".m4a", ["-codec:a", "aac", "-b:a", "192k"]),
                "wav": (".wav", ["-codec:a", "pcm_s16le"]),
                "flac": (".flac", ["-codec:a", "flac"]),
            }
            ext, codec_args = codec_map.get(format_preset, (".mp3", ["-codec:a", "libmp3lame", "-b:a", "192k"]))
            final = out_dir / f"{base}{ext}"
            src = tmp_audio or tmp_video
            subprocess.run([ffmpeg_bin, "-y", "-i", str(src), *codec_args, str(final)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            return final

        target_container = (container or "mp4").lower()
        ext = ".mkv" if target_container == "mkv" else ".webm" if target_container == "webm" else ".mp4"
        merged = out_dir / f"{base}{ext}"
        if tmp_video and tmp_audio:
            subprocess.run([ffmpeg_bin, "-y", "-i", str(tmp_video), "-i", str(tmp_audio),
                            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", str(merged)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        elif tmp_video:
            if tmp_video.suffix.lower() == ext:
                shutil.copy2(tmp_video, merged)
            else:
                subprocess.run([ffmpeg_bin, "-y", "-i", str(tmp_video), "-c", "copy", str(merged)], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        elif tmp_audio:
            shutil.copy2(tmp_audio, merged)
        else:
            raise RuntimeError("Anonymous-instance download produced no media file.")

        if is_clip:
            clipped = out_dir / f"{base}_trimmed{ext}"
            cmd = [ffmpeg_bin, "-y"]
            if start_sec:
                cmd += ["-ss", str(float(start_sec))]
            cmd += ["-i", str(merged)]
            if end_sec and start_sec and float(end_sec) > float(start_sec):
                cmd += ["-t", str(float(end_sec) - float(start_sec))]
            elif end_sec and not start_sec:
                cmd += ["-to", str(float(end_sec))]
            cmd += ["-c", "copy", str(clipped)]
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            if r.returncode != 0 or not clipped.exists() or clipped.stat().st_size == 0:
                cmd[-3:] = ["-c:v", "libx264", "-c:a", "aac", str(clipped)]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            merged.unlink(missing_ok=True)
            merged = clipped

        if progress_callback:
            progress_callback(100.0, f"Downloaded: {merged.name}")
        return merged
    finally:
        for tmp in (tmp_video, tmp_audio):
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass


class VideoDownloader:
    """Extracts metadata and downloads videos/audio/clips from any video platform or web stream."""

    @staticmethod
    def get_info(
        url: str,
        cookies_path: Optional[Path | str] = None,
        cookies_browser: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Fetches detailed video metadata, platform info, and available streams without downloading.
        Works across YouTube, TikTok, Instagram, Facebook, X, Reddit, Vimeo, direct streams, etc.
        """
        ffmpeg_bin = get_ffmpeg_path()
        ffmpeg_dir = str(Path(ffmpeg_bin).parent) if Path(ffmpeg_bin).exists() else None

        ydl_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
            "user_agent": DEFAULT_USER_AGENT,
            "nocheckcertificate": True,
            "socket_timeout": 30,
            "geo_bypass": True,
            # No hard-coded youtube player_client: extraction rotates
            # clients (defaults/visionos/android_sdkless before android/ios).
            "http_headers": {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Mode": "navigate",
            },
        }

        if ffmpeg_bin and Path(ffmpeg_bin).exists():
            ydl_opts["ffmpeg_location"] = str(Path(ffmpeg_bin).resolve())
        elif ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = str(Path(ffmpeg_dir).resolve())

        # Resolve cookies (browser DB only if it actually exists on this host)
        apply_cookie_options(ydl_opts, cookies_path=cookies_path, cookies_browser=cookies_browser)

        try:
            info = extract_info_with_cookie_fallback(url, ydl_opts)
        except Exception as e:
            err_str = str(e)
            if "Private" in err_str or "Sign in" in err_str or "login" in err_str.lower() or "checkpoint" in err_str.lower():
                raise RuntimeError(
                    f"Authentication required: This content is private, restricted, or requires login.\n"
                    f"Please provide your cookies.txt or select your browser above.\nDetails: {err_str}"
                )
            raise RuntimeError(f"Could not retrieve video stream: {err_str}")

        if not info:
            raise ValueError("Could not extract video information from the provided URL.")

        duration = float(info.get("duration") or 0.0)
        formats_raw = info.get("formats", [])

        # Extract distinct resolution options
        available_resolutions = set()
        for f in formats_raw:
            h = f.get("height")
            if h and isinstance(h, int):
                available_resolutions.add(h)
        sorted_res = sorted(list(available_resolutions), reverse=True)

        # Determine privacy badge
        availability = info.get("availability") or "public"
        if info.get("is_private"):
            availability = "private"
        elif info.get("is_unlisted") or info.get("view_count") is None:
            availability = "unlisted"

        title_val = info.get("title") or info.get("description") or "Untitled Media"
        if len(title_val) > 100:
            title_val = title_val[:100]

        uploader_val = (
            info.get("uploader")
            or info.get("channel")
            or info.get("creator")
            or info.get("uploader_id")
            or "Unknown Creator"
        )

        platform_meta = detect_platform(url)

        return {
            "id": info.get("id", ""),
            "title": title_val,
            "duration": duration,
            "duration_hms": seconds_to_hms(duration) if duration > 0 else "Live / Unknown",
            "uploader": uploader_val,
            "description": (info.get("description") or "")[:500],
            "thumbnail": info.get("thumbnail") or "",
            "view_count": info.get("view_count", 0),
            "url": url,
            "upload_date": info.get("upload_date", ""),
            "availability": availability,
            "available_resolutions": sorted_res,
            "cookies_used": bool(ydl_opts.get("cookiefile") or ydl_opts.get("cookiesfrombrowser")),
            "platform": platform_meta,
        }

    @staticmethod
    def download_media(
        url: str,
        output_dir: Path | str,
        filename_prefix: Optional[str] = None,
        mode: str = "video",                    # 'video', 'audio', 'clip'
        format_preset: str = "best_mp4",        # 'best_mp4', '1080p', '720p', '480p', '360p', 'best_mkv', 'mp3_320', 'mp3_192', 'm4a', 'wav', 'flac'
        container: str = "mp4",                 # 'mp4', 'mkv', 'webm', 'mp3', 'wav', 'm4a'
        start_time: Optional[float | str] = None,
        end_time: Optional[float | str] = None,
        cookies_path: Optional[Path | str] = None,
        cookies_browser: Optional[str] = None,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_token: Optional[CancellationToken] = None
    ) -> Path:
        """
        Downloads media across any platform (YouTube, TikTok, Instagram, Facebook, Web URLs).
        Supports format sorting, progressive MP4 fallback, audio extraction, and time range clipping.
        """
        out_dir = ensure_dir(output_dir)
        ffmpeg_bin = get_ffmpeg_path()
        ffmpeg_dir = str(Path(ffmpeg_bin).parent) if Path(ffmpeg_bin).exists() else None

        if cancel_token and cancel_token.is_cancelled():
            raise RuntimeError("Download cancelled before starting.")

        # Clean up any stale partial or temporary files in the directory
        try:
            for stale in out_dir.glob("*.temp.*"):
                if stale.is_file():
                    stale.unlink(missing_ok=True)
            for stale in out_dir.glob("*.part"):
                if stale.is_file() and (stale.stat().st_size == 0):
                    stale.unlink(missing_ok=True)
        except Exception:
            pass

        downloaded_file_path = [None]

        def progress_hook(d):
            if cancel_token and cancel_token.is_cancelled():
                raise RuntimeError("Download cancelled by user.")

            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                speed = d.get("speed") or 0
                pct = (downloaded / total * 100.0) if total > 0 else 0.0
                speed_mb = (speed / (1024 * 1024)) if speed else 0.0
                eta_str = d.get("_eta_str", "")

                downloaded_mb = downloaded / (1024 * 1024)
                total_mb = total / (1024 * 1024) if total > 0 else 0.0

                msg = f"Downloading: {pct:.1f}% ({speed_mb:.1f} MB/s) — {downloaded_mb:.1f}/{total_mb:.1f} MB"
                if eta_str:
                    msg += f" • ETA: {eta_str}"

                if progress_callback:
                    progress_callback(min(95.0, pct), msg)

            elif status == "finished":
                filename_res = d.get("filename")
                if filename_res and not (".temp" in filename_res or filename_res.endswith(".part")):
                    downloaded_file_path[0] = filename_res
                if progress_callback:
                    progress_callback(97.0, "Stream downloaded. Processing & merging with FFmpeg...")

        # Base output naming template
        is_clip = (mode == "clip")
        if filename_prefix:
            safe_prefix = sanitize_filename(filename_prefix)
            suffix = "_clip" if is_clip else ""
            out_tmpl = str(out_dir / f"{safe_prefix}{suffix}_%(title).60s.%(ext)s")
        else:
            suffix = "_clip" if is_clip else ""
            out_tmpl = str(out_dir / f"%(title).80s{suffix}.%(ext)s")

        ydl_opts: Dict[str, Any] = {
            "outtmpl": out_tmpl,
            "progress_hooks": [progress_hook],
            "quiet": True,
            "no_warnings": True,
            "windowsfilenames": True,
            "overwrites": True,
            "user_agent": DEFAULT_USER_AGENT,
            "nocheckcertificate": True,
            "socket_timeout": 30,
            "geo_bypass": True,
            # No hard-coded youtube player_client: extraction rotates
            # clients (defaults/visionos/android_sdkless before android/ios).
            "http_headers": {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Mode": "navigate",
            },
        }

        if ffmpeg_bin and Path(ffmpeg_bin).exists():
            ydl_opts["ffmpeg_location"] = str(Path(ffmpeg_bin).resolve())
        elif ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = str(Path(ffmpeg_dir).resolve())

        # Cookies configuration (Crucial for Instagram, Facebook, TikTok, private YouTube).
        # NOTE: an explicit cookies_path now wins over the browser (previously
        # a bundled default cookiefile shadowed an explicitly chosen browser).
        apply_cookie_options(ydl_opts, cookies_path=cookies_path, cookies_browser=cookies_browser)
        if ydl_opts.get("cookiefile"):
            logger.info(f"Using cookies file: {ydl_opts['cookiefile']}")
        elif ydl_opts.get("cookiesfrombrowser"):
            logger.info(f"Using cookies from browser: {ydl_opts['cookiesfrombrowser']}")

        # Configure Mode & Formats with universal multi-platform fallback
        target_container = container.lower() if container else "mp4"

        if mode == "audio":
            # Universal audio extraction (works on YouTube, TikTok, Instagram, FB, etc.)
            ydl_opts["format"] = "bestaudio/best"
            target_codec = "mp3"
            quality = "192"

            if format_preset == "mp3_320":
                target_codec = "mp3"
                quality = "320"
            elif format_preset == "mp3_192":
                target_codec = "mp3"
                quality = "192"
            elif format_preset in ("m4a", "aac"):
                target_codec = "m4a"
                quality = "0"
            elif format_preset == "wav":
                target_codec = "wav"
                quality = "0"
            elif format_preset == "flac":
                target_codec = "flac"
                quality = "0"

            ydl_opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": target_codec,
                "preferredquality": quality,
            }]

        elif target_container == "webm":
            # WebM container with universal fallbacks
            ydl_opts["merge_output_format"] = "webm"
            ydl_opts["format_sort"] = ["ext:webm:webm", "res", "fps"]
            ydl_opts["format"] = "bv*[ext=webm]+ba[ext=webm]/bv*+ba[acodec^=opus]/best[ext=webm]/best/b"

        elif target_container == "mkv":
            # Matroska accepts any audio/video combination without transcoding
            ydl_opts["merge_output_format"] = "mkv"
            ydl_opts["format"] = "bv*+ba/best/b"

        else:
            # MP4 Mode (Default)
            # Universal format specification: handles separate DASH streams (YouTube)
            # as well as unified progressive MP4 streams (TikTok, Instagram, Facebook, Reddit, Direct links)
            ydl_opts["merge_output_format"] = "mp4"
            ydl_opts["format_sort"] = ["ext:mp4:m4a", "res", "fps"]

            if format_preset == "best_mp4":
                ydl_opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*[ext=mp4]+ba/bv*+ba/best[ext=mp4]/best/b"
            elif format_preset in ("2160p", "4k"):
                ydl_opts["format"] = "bv*[height<=2160][ext=mp4]+ba[ext=m4a]/bv*[height<=2160]+ba/best[height<=2160][ext=mp4]/best[height<=2160]/best/b"
            elif format_preset in ("1440p", "2k"):
                ydl_opts["format"] = "bv*[height<=1440][ext=mp4]+ba[ext=m4a]/bv*[height<=1440]+ba/best[height<=1440][ext=mp4]/best[height<=1440]/best/b"
            elif format_preset == "1080p":
                ydl_opts["format"] = "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/best[height<=1080][ext=mp4]/best[height<=1080]/best/b"
            elif format_preset == "720p":
                ydl_opts["format"] = "bv*[height<=720][ext=mp4]+ba[ext=m4a]/bv*[height<=720]+ba/best[height<=720][ext=mp4]/best[height<=720]/best/b"
            elif format_preset == "480p":
                ydl_opts["format"] = "bv*[height<=480][ext=mp4]+ba[ext=m4a]/bv*[height<=480]+ba/best[height<=480][ext=mp4]/best[height<=480]/best/b"
            elif format_preset == "360p":
                ydl_opts["format"] = "bv*[height<=360][ext=mp4]+ba[ext=m4a]/bv*[height<=360]+ba/best[height<=360][ext=mp4]/best[height<=360]/best/b"
            else:
                ydl_opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/best[ext=mp4]/best/b"

        # Clip / Short-term section slicing support
        start_sec = None
        end_sec = None
        if start_time is not None:
            start_sec = parse_timestamp_str(str(start_time)) if isinstance(start_time, str) else float(start_time)
        if end_time is not None:
            end_sec = parse_timestamp_str(str(end_time)) if isinstance(end_time, str) else float(end_time)

        if (start_sec is not None and start_sec > 0) or (end_sec is not None and end_sec > 0):
            s = start_sec if start_sec is not None else 0.0
            e = end_sec if end_sec is not None else float("inf")
            logger.info(f"Configuring download section range: {s}s -> {e}s")
            ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [(s, e)])
            ydl_opts["force_keyframes_at_cuts"] = True

        if progress_callback:
            progress_callback(5.0, "Resolving video stream metadata across platform...")

        platform_info = detect_platform(url)
        logger.info(f"Starting download: Platform={platform_info['name']} URL={url} Mode={mode} Preset={format_preset}")

        if _is_youtube_url(url):
            # Resolve a working player-client strategy up-front (download()
            # only returns an exit code, too late to rotate clients).
            probe_opts = {
                k: v for k, v in ydl_opts.items()
                if k not in ("outtmpl", "progress_hooks", "postprocessors",
                             "download_ranges", "force_keyframes_at_cuts",
                             "format", "merge_output_format", "format_sort")
            }
            probe_opts.update({"quiet": True, "skip_download": True})
            probe_info, resolved_opts = extract_info_with_strategies(url, probe_opts)
            if resolved_opts.get("_source") in ("invidious", "piped"):
                # yt-dlp is login-gated from this IP; download the resolved
                # anonymous-instance stream URLs directly instead.
                return download_from_instance_info(
                    probe_info, out_dir, mode=mode, format_preset=format_preset,
                    container=container, start_time=start_time, end_time=end_time,
                    progress_callback=progress_callback,
                )
            if resolved_opts.get("_source") == "oembed":
                raise RuntimeError(
                    "Could not resolve a downloadable stream for this YouTube video "
                    "from this server (YouTube bot check) and no anonymous instance "
                    "was reachable. Please retry later."
                )
            for key in ("extractor_args", "remote_components", "js_runtimes", "cookiefile", "cookiesfrombrowser"):
                if key in resolved_opts:
                    ydl_opts[key] = resolved_opts[key]
                else:
                    ydl_opts.pop(key, None)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                res_code = ydl.download([url])
                if res_code != 0:
                    raise RuntimeError(f"Download failed with exit code {res_code}")
        except Exception as e:
            if not ("cookiesfrombrowser" in ydl_opts and is_missing_browser_cookies_error(e)):
                raise
            logger.warning(f"Browser cookies unavailable ({e}); retrying download without them.")
            ydl_opts.pop("cookiesfrombrowser", None)
            default_cookies = find_default_cookies_file()
            if default_cookies and Path(default_cookies).exists():
                ydl_opts["cookiefile"] = str(Path(default_cookies).resolve())
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                res_code = ydl.download([url])
                if res_code != 0:
                    raise RuntimeError(f"Download failed with exit code {res_code}")

        # Locate the downloaded file (Strictly ignoring temporary files)
        downloaded = downloaded_file_path[0]
        if downloaded and Path(downloaded).exists() and not (".temp" in Path(downloaded).name or Path(downloaded).name.endswith(".part")):
            final_path = Path(downloaded)
        else:
            # Check potential extensions based on mode, excluding .temp and .part
            ext_candidates = ["*.mp4", "*.mkv", "*.webm", "*.mp3", "*.m4a", "*.wav", "*.flac"]
            found = []
            for ext in ext_candidates:
                for f in out_dir.glob(ext):
                    if not (f.name.endswith(".temp") or ".temp." in f.name or f.name.endswith(".part") or f.name.endswith(".ytdl")):
                        found.append(f)
            candidates = sorted(found, key=lambda f: f.stat().st_mtime, reverse=True)
            if candidates:
                final_path = candidates[0]
            else:
                raise FileNotFoundError(f"Could not locate completed downloaded file in {out_dir}")

        if progress_callback:
            progress_callback(100.0, f"Downloaded: {final_path.name}")

        try:
            logger.info(f"Media successfully downloaded: {final_path} ({final_path.stat().st_size} bytes)")
        except Exception:
            pass

        return final_path

    @staticmethod
    def download_video(
        url: str,
        output_dir: Path | str,
        filename_prefix: Optional[str] = None,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel_token: Optional[CancellationToken] = None,
        cookies_path: Optional[Path | str] = None
    ) -> Path:
        """
        Backwards-compatible video download interface.
        Applies optimal MP4 sorting (-S ext:mp4:m4a -f "bv*+ba/b") and automatic cookie resolution.
        """
        return VideoDownloader.download_media(
            url=url,
            output_dir=output_dir,
            filename_prefix=filename_prefix,
            mode="video",
            format_preset="best_mp4",
            container="mp4",
            cookies_path=cookies_path,
            progress_callback=progress_callback,
            cancel_token=cancel_token
        )


video_downloader = VideoDownloader()
