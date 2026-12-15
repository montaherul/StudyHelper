"""
Regression tests for: "could not find chrome cookies database in
/home/sbx_user1051/.config/google-chrome" (HTTP 500 on /api/video/analyze).

The web UI used to always send browser_name='chrome', and the server
passed it straight to yt-dlp as cookiesfrombrowser. On serverless hosts
there is no browser profile, so yt-dlp aborted. Browser cookies must
be skipped (falling back to cookiefile / nothing) when the cookie DB
does not exist on the host running the code.
"""

import os
import unittest
from unittest import mock

import video.downloader as downloader
from video.downloader import (
    apply_cookie_options,
    browser_cookies_available,
    extract_info_with_cookie_fallback,
    extract_info_with_strategies,
    is_missing_browser_cookies_error,
)

CHROME_COOKIES_ERROR = (
    'ERROR: could not find chrome cookies database in '
    '"/home/sbx_user1051/.config/google-chrome"'
)


class TestMissingBrowserCookiesError(unittest.TestCase):
    def test_matches_reported_error(self):
        self.assertTrue(is_missing_browser_cookies_error(Exception(CHROME_COOKIES_ERROR)))

    def test_does_not_match_unrelated_errors(self):
        self.assertFalse(is_missing_browser_cookies_error(Exception("Video unavailable")))
        self.assertFalse(is_missing_browser_cookies_error(Exception("Sign in to confirm")))


class TestApplyCookieOptions(unittest.TestCase):
    def test_serverless_never_uses_browser_cookies(self):
        """With VERCEL set, browser_name='chrome' must not reach yt-dlp."""
        with mock.patch.dict(os.environ, {"VERCEL": "1"}):
            self.assertFalse(browser_cookies_available("chrome"))
            opts = {}
            apply_cookie_options(opts, cookies_browser="chrome")
            self.assertNotIn("cookiesfrombrowser", opts)
            # Falls back to the bundled default cookiefile instead of dying.
            self.assertIn("cookiefile", opts)
            self.assertTrue(os.path.exists(opts["cookiefile"]))

    def test_explicit_cookiefile_wins_over_browser(self):
        with mock.patch.dict(os.environ, {"VERCEL": "1"}):
            opts = {}
            apply_cookie_options(
                opts, cookies_path=downloader.find_default_cookies_file(),
                cookies_browser="chrome",
            )
            self.assertNotIn("cookiesfrombrowser", opts)
            self.assertIn("cookiefile", opts)

    def test_no_cookies_at_all_is_safe(self):
        with mock.patch.dict(os.environ, {"VERCEL": "1"}):
            opts = {"cookiesfrombrowser": ("chrome",)}
            apply_cookie_options(opts)
            self.assertNotIn("cookiesfrombrowser", opts)


class _FakeYDL:
    """Raises the reported error iff cookiesfrombrowser is set, else succeeds."""

    instances = 0

    def __init__(self, opts):
        type(self).instances += 1
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        if "cookiesfrombrowser" in self.opts:
            raise Exception(CHROME_COOKIES_ERROR)
        return {"id": "abc", "title": "Lecture", "formats": []}


class TestExtractInfoFallback(unittest.TestCase):
    def test_retries_without_browser_cookies(self):
        _FakeYDL.instances = 0
        opts = {"cookiesfrombrowser": ("chrome",)}
        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", _FakeYDL):
            info = extract_info_with_cookie_fallback("https://example.com/v", opts)
        self.assertEqual(info["title"], "Lecture")
        self.assertEqual(_FakeYDL.instances, 2)  # failed once, retried once
        self.assertNotIn("cookiesfrombrowser", opts)


class _RotatingFakeYDL:
    """Bot-checks every client except visionos/android_sdkless (2026 reality
    for datacenter IPs: default web clients get LOGIN_REQUIRED, android/ios
    are SABR-only, JS-less visionos/sdkless return real formats)."""

    attempts = []

    def __init__(self, opts):
        type(self).attempts.append(opts.get("extractor_args", {}).get("youtube", {}).get("player_client"))
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        clients = self.opts.get("extractor_args", {}).get("youtube", {}).get("player_client") or []
        if clients == ["visionos", "android_sdkless"]:
            return {"id": "x", "title": "Lecture", "formats": [
                {"url": "https://example.com/v.mp4", "vcodec": "avc1", "acodec": "mp4a", "ext": "mp4", "height": 720},
            ]}
        raise Exception("Sign in to confirm you're not a bot. Use --cookies-from-browser")


SAMPLE_INVIDIOUS = {
    "videoId": "aqz-KE-bpKQ",
    "title": "Big Buck Bunny",
    "author": "Blender",
    "lengthSeconds": 635,
    "viewCount": 123,
    "description": "desc",
    "videoThumbnails": [{"url": "https://img/max.jpg", "width": 1280, "height": 720}],
    "adaptiveFormats": [
        {"itag": "140", "type": 'audio/mp4; codecs="mp4a.40.2"', "encoding": "aac",
         "container": "m4a", "bitrate": "130992", "url": "https://example.com/a.m4a"},
        {"itag": "140", "type": 'audio/mp4; codecs="mp4a.40.2"', "encoding": "aac",
         "container": "m4a", "bitrate": "130992", "url": "https://example.com/a-dup.m4a"},
        {"itag": "136", "type": 'video/mp4; codecs="avc1.4D401F"', "encoding": "h264",
         "container": "mp4", "resolution": "720p", "qualityLabel": "720p", "fps": 30,
         "bitrate": "2000000", "url": "https://example.com/v720.mp4"},
        {"itag": "135", "type": 'video/mp4; codecs="avc1.4D401E"', "encoding": "h264",
         "container": "mp4", "resolution": "480p", "qualityLabel": "480p", "fps": 30,
         "bitrate": "1000000", "url": "https://example.com/v480.mp4"},
    ],
    "formatStreams": [],
}


class TestAnonymousInstanceFallback(unittest.TestCase):
    def test_invidious_mapping(self):
        info = downloader._info_from_invidious(SAMPLE_INVIDIOUS)
        self.assertEqual(info["title"], "Big Buck Bunny")
        self.assertEqual(info["duration"], 635.0)
        # Duplicate itag entries de-duplicated
        self.assertEqual(len(info["formats"]), 3)
        by_itag = {f["format_id"]: f for f in info["formats"]}
        self.assertEqual(by_itag["140"]["vcodec"], "none")
        self.assertEqual(by_itag["136"]["height"], 720)
        self.assertEqual(by_itag["136"]["vcodec"], "avc1.4D401F")

    def test_pick_formats_respects_preset_height(self):
        info = downloader._info_from_invidious(SAMPLE_INVIDIOUS)
        video, audio = downloader._pick_instance_formats(info, "video", "480p", "mp4")
        self.assertEqual(video["format_id"], "135")
        self.assertEqual(audio["format_id"], "140")
        video, audio = downloader._pick_instance_formats(info, "audio", "mp3_192", "mp4")
        self.assertIsNone(video)
        self.assertEqual(audio["format_id"], "140")

    def test_fallback_when_all_clients_bot_checked(self):
        anon = downloader._info_from_invidious(SAMPLE_INVIDIOUS)

        def bot_ydl(opts):
            raise Exception("Sign in to confirm you're not a bot. Use --cookies-from-browser")

        class BotYDL:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def extract_info(self, url, download=False):
                bot_ydl(self.opts)

        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", BotYDL), \
                mock.patch.object(downloader, "fetch_anonymous_youtube_info", return_value=(anon, "invidious")):
            info, resolved = extract_info_with_strategies(
                "https://www.youtube.com/watch?v=aqz-KE-bpKQ", {}
            )
        self.assertEqual(info["title"], "Big Buck Bunny")
        self.assertEqual(resolved.get("_source"), "invidious")


class TestYouTubeClientRotation(unittest.TestCase):
    def test_rotation_finds_jsless_client_without_login(self):
        _RotatingFakeYDL.attempts = []
        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", _RotatingFakeYDL):
            info, resolved = extract_info_with_strategies(
                "https://www.youtube.com/watch?v=aqz-KE-bpKQ", {}
            )
        self.assertEqual(info["title"], "Lecture")
        self.assertGreaterEqual(len(_RotatingFakeYDL.attempts), 2)
        self.assertEqual(
            resolved["extractor_args"]["youtube"]["player_client"],
            ["visionos", "android_sdkless"],
        )

    def test_non_youtube_url_not_rotated(self):
        _RotatingFakeYDL.attempts = []
        with mock.patch.object(downloader.yt_dlp, "YoutubeDL", _FakeYDL):
            info = extract_info_with_cookie_fallback("https://example.com/video", {})
        self.assertEqual(info["title"], "Lecture")


class TestResolvedFormatsValidation(unittest.TestCase):
    """Browser-resolved formats must not become an SSRF vector."""

    def test_only_https_googlevideo_allowed(self):
        from api.index import _validated_resolved_formats

        ok = _validated_resolved_formats([
            {"url": "https://rr2---sn-x.googlevideo.com/videoplayback?a=1", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "height": 720},
        ])
        self.assertIsNotNone(ok)
        self.assertEqual(len(ok), 1)

        for bad_url in (
            "http://rr2---sn-x.googlevideo.com/videoplayback",      # not https
            "https://evil.example.com/steal",                        # wrong host
            "https://googlevideo.com.evil.example.com/x",            # suffix trick
            "https://169.254.169.254/latest/meta-data/",             # cloud metadata
            "file:///etc/passwd",
        ):
            self.assertIsNone(_validated_resolved_formats([{"url": bad_url}]), bad_url)

    def test_empty_and_garbage_rejected(self):
        from api.index import _validated_resolved_formats

        self.assertIsNone(_validated_resolved_formats(None))
        self.assertIsNone(_validated_resolved_formats([]))
        self.assertIsNone(_validated_resolved_formats("https://rr.googlevideo.com/x"))
        self.assertIsNone(_validated_resolved_formats([{"no_url": 1}, "junk"]))


class _FakeUpstreamHeaders:
    def get(self, name, default=None):
        return {"Content-Length": "11", "Content-Type": "video/mp4"}.get(name, default)

    def get_content_type(self):
        return "video/mp4"


class _FakeUpstream:
    status = 206
    headers = _FakeUpstreamHeaders()

    def __init__(self):
        self._chunks = [b"hello ", b"world"]

    def read(self, n=-1):
        return self._chunks.pop(0) if self._chunks else b""

    def close(self):
        pass


class TestProxyDownloadEndpoint(unittest.TestCase):
    """googlevideo links must download as attachments, not navigate/play."""

    def _client(self):
        from fastapi.testclient import TestClient
        from api.index import app
        return TestClient(app, raise_server_exceptions=False)

    def test_rejects_non_googlevideo_hosts(self):
        client = self._client()
        for url in ("https://evil.example.com/x.mp4", "http://rr1---sn-x.googlevideo.com/x", "https://169.254.169.254/"):
            r = client.get("/api/video/proxy-download", params={"url": url, "filename": "x.mp4"})
            self.assertEqual(r.status_code, 400, url)

    def test_streams_attachment_for_googlevideo(self):
        client = self._client()
        gv_url = "https://rr1---sn-cvh76nl6.googlevideo.com/videoplayback?id=abc"
        with mock.patch("urllib.request.urlopen", return_value=_FakeUpstream()):
            r = client.get("/api/video/proxy-download", params={"url": gv_url, "filename": "My Video.mp4"}, headers={"Range": "bytes=0-10"})
        self.assertEqual(r.status_code, 206)
        self.assertEqual(r.content, b"hello world")
        self.assertIn("attachment", r.headers.get("content-disposition", ""))
        self.assertIn("My Video.mp4", r.headers.get("content-disposition", ""))

    def test_upstream_failure_redirects_to_original(self):
        client = self._client()
        gv_url = "https://rr1---sn-cvh76nl6.googlevideo.com/videoplayback?id=abc"
        with mock.patch("urllib.request.urlopen", side_effect=Exception("403 Forbidden")):
            r = client.get("/api/video/proxy-download", params={"url": gv_url, "filename": "x.mp4"}, follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r.headers.get("location"), gv_url)


if __name__ == "__main__":
    unittest.main()
