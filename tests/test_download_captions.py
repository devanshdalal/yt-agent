import argparse
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import download_captions as app
from yt_dlp.utils import DownloadError


FIRST = "abcdefghijk"
SECOND = "lmnopqrstuv"
THIRD = "12345678901"


def json_captions(text="Hello world"):
    return json.dumps({
        "events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": text}]}],
    }).encode()


def caption_format(url="https://example.test/captions", ext="json3"):
    return {"url": url, "ext": ext}


def options(output):
    return argparse.Namespace(
        channel="@psychacks", output=output, delay=0, retries=0, timeout=5,
        max_videos=None, retry_skipped=False, cookies=None, cookies_from_browser=None,
    )


class FakeYoutubeDL:
    def __init__(self, videos, metadata, responses=None):
        self.videos = videos
        self.metadata = metadata
        self.responses = responses or {}
        self.extract_calls = []
        self.request_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, *, download):
        if download is not False:
            raise AssertionError("Media downloads must never be enabled")
        self.extract_calls.append(url)
        if "watch?v=" not in url:
            if isinstance(self.videos, Exception):
                raise self.videos
            return {"entries": self.videos}
        video_id = url.split("watch?v=")[1]
        result = self.metadata[video_id]
        if isinstance(result, BaseException):
            raise result
        return {"formats": [{"format_id": "test"}], **result}

    def urlopen(self, request):
        self.request_calls.append(request)
        result = self.responses.get(request.url, json_captions())
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(result)


class ChannelAndFilenameTests(unittest.TestCase):
    def test_channel_input_normalization(self):
        expected = "https://www.youtube.com/@psychacks"
        for value in ("@psychacks", expected, expected + "/shorts?view=0", "youtube.com/@psychacks/videos"):
            with self.subTest(value=value):
                self.assertEqual(app.channel_url(value), expected)
        channel_id = "UC" + "x" * 22
        self.assertEqual(app.channel_url(channel_id), f"https://www.youtube.com/channel/{channel_id}")
        self.assertEqual(
            app.channel_url("https://m.youtube.com/user/example/streams"),
            "https://www.youtube.com/user/example",
        )

    def test_reject_non_channel_inputs(self):
        for value in ("bad", "https://example.com/@x", "https://youtube.com/watch?v=x",
                      "https://youtube.com/playlist?list=x", "https://youtube.com/channel/UCbad"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.channel_url(value)

    def test_windows_safe_unique_filenames(self):
        name = app.safe_filename('CON: title?* /\\ <> "|', FIRST)
        self.assertNotRegex(name, r'[<>:"/\\|?*\x00-\x1f]')
        self.assertTrue(name.endswith(f"[{FIRST}].txt"))
        self.assertTrue(app.safe_filename("CON", FIRST).startswith("_CON"))
        self.assertNotEqual(app.safe_filename("same", FIRST), app.safe_filename("same", SECOND))
        self.assertLess(len(app.safe_filename("\U0001f600" * 200, FIRST).encode("utf-16-le")), 255 * 2)

    def test_listing_nested_tabs_and_deduplication(self):
        fake = FakeYoutubeDL([
            {"entries": [{"id": FIRST, "title": "First"}, {"id": SECOND}]},
            {"entries": [{"id": FIRST, "title": "Duplicate"}]},
        ], {})
        self.assertEqual([v["id"] for v in app.list_videos(fake, "@x")], [FIRST, SECOND])

    def test_listing_error_is_not_an_empty_success(self):
        for entries in ([], [None], [{"id": "invalid"}]):
            with self.subTest(entries=entries), self.assertRaises(DownloadError):
                app.list_videos(FakeYoutubeDL(entries, {}), "@x")

    def test_listing_and_video_options_never_enable_media(self):
        for listing in (True, False):
            config = app.ydl_options(options(Path(".")), listing=listing)
            self.assertTrue(config["skip_download"])
            self.assertNotIn("writesubtitles", config)
            self.assertFalse(config.get("writeautomaticsub", False))
            self.assertEqual(config["extract_flat"], "in_playlist" if listing else False)


class CaptionTests(unittest.TestCase):
    def test_json3_unicode_entities_and_segments(self):
        payload = json.dumps({"events": [
            {"segs": [{"utf8": "Hello "}, {"utf8": "&amp; caf\u00e9"}]},
            {"segs": [{"utf8": "\n"}]}, {},
        ]}).encode()
        self.assertEqual(app.parse_captions(payload, "json3"), "Hello & caf\u00e9\n")

    def test_vtt_rolling_overlap_and_legitimate_repetition(self):
        payload = b"""WEBVTT

00:00:00.000 --> 00:00:02.000
<c>Hello &amp; welcome</c>

00:00:01.000 --> 00:00:03.000 align:start
Hello &amp; welcome back

00:00:04.000 --> 00:00:05.000
Hello &amp; welcome
"""
        self.assertEqual(
            app.parse_captions(payload, "vtt"),
            "Hello & welcome\nback\nHello & welcome\n",
        )

    def test_srv3_and_ttml(self):
        srv3 = b'<timedtext><body><p t="0" d="1000"><s>Hello </s><s>world</s></p></body></timedtext>'
        ttml = b'<tt xmlns="http://www.w3.org/ns/ttml"><body><p begin="00:00:00.000" end="00:00:01.000">Hello <span>world</span></p></body></tt>'
        self.assertEqual(app.parse_captions(srv3, "srv3"), "Hello world\n")
        self.assertEqual(app.parse_captions(ttml, "ttml"), "Hello world\n")

    def test_invalid_or_empty_responses_fail_explicitly(self):
        for extension, payload in (
            ("json3", b"{}"), ("json3", b"<html>blocked</html>"),
            ("vtt", b"WEBVTT\n"), ("srv3", b"invalid"), ("json3", b"[]"),
        ):
            with self.subTest(extension=extension, payload=payload), self.assertRaises(app.CaptionError):
                app.parse_captions(payload, extension)

    def test_select_manual_auto_regional_but_not_translations(self):
        info = {
            "subtitles": {
                "en": [caption_format(ext="vtt"), caption_format()],
                "en-US": [caption_format()], "fr": [caption_format()],
            },
            "automatic_captions": {
                "en-orig": [caption_format()],
                "en": [caption_format("https://example.test/captions?tlang=en")],
                "en-GB": [caption_format("https://example.test/captions?tlang=")],
                "de": [caption_format()],
            },
        }
        tracks = app.english_tracks(info)
        self.assertEqual([(t[0], t[1]) for t in tracks], [
            ("manual", "en"), ("manual", "en-US"), ("automatic", "en-orig"),
        ])
        self.assertEqual(tracks[0][2][0]["ext"], "json3")

    def test_unknown_english_format_is_failure_not_no_english(self):
        with self.assertRaises(app.CaptionError):
            app.english_tracks({"subtitles": {"en": [caption_format(ext="unknown")]}})

    def test_format_fallback_and_headers(self):
        fake = FakeYoutubeDL([], {}, {"https://example.test/bad": b"{}"})
        formats = [
            caption_format("https://example.test/bad"),
            {**caption_format(), "http_headers": {"Referer": "track"}},
        ]
        result = app.fetch_track(fake, formats, {"User-Agent": "test", "Referer": "video"}, 0, 0)
        self.assertEqual(result, "Hello world\n")
        self.assertEqual(fake.request_calls[-1].headers["Referer"], "track")
        self.assertEqual(fake.request_calls[-1].headers["User-Agent"], "test")

    def test_retry_is_bounded(self):
        fake = FakeYoutubeDL([], {}, {"https://example.test/captions": OSError("network down")})
        with patch.object(app.time, "sleep") as sleep, self.assertRaises(app.CaptionError):
            app.fetch_track(fake, [caption_format()], {}, 2, 0)
        self.assertEqual(len(fake.request_calls), 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    def test_rate_limit_stops_without_retrying(self):
        fake = FakeYoutubeDL([], {}, {"https://example.test/captions": OSError("HTTP Error 429")})
        with self.assertRaises(app.AccessBlocked):
            app.fetch_track(fake, [caption_format()], {}, 2, 0)
        self.assertEqual(len(fake.request_calls), 1)

    def test_warning_only_bot_block_is_not_silently_ignored(self):
        for warning in (
            "[youtube] Sign in to confirm you\u2019re not a bot.",
            "[youtube] HTTP Error 429: Too Many Requests",
        ):
            with self.subTest(warning=warning), self.assertRaises(app.AccessBlocked):
                app.YtdlpLogger().warning(warning)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name)
        self.args = options(self.output)
        self.sleep = patch.object(app.time, "sleep")
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def run_fake(self, fake):
        with patch.object(app, "YoutubeDL", return_value=fake):
            return app.run(self.args)

    def summary(self):
        return json.loads((self.output / "summary.json").read_text(encoding="utf-8"))

    def test_download_skip_fail_and_resume(self):
        fake = FakeYoutubeDL(
            [{"id": FIRST, "title": "One"}, {"id": SECOND, "title": "Two"}, {"id": THIRD, "title": "Three"}],
            {
                FIRST: {"title": "One", "subtitles": {"en": [caption_format()]}},
                SECOND: {"title": "Two", "subtitles": {"fr": [caption_format()]}},
                THIRD: DownloadError("Private video"),
            },
        )
        self.assertEqual(self.run_fake(fake), 1)
        summary = self.summary()
        self.assertEqual(summary["counts"], {"downloaded": 1, "no_english": 1, "failed": 1})
        self.assertEqual(summary["discovered"], 3)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(len(list(self.output.glob("*.txt"))), 1)
        fake.metadata[THIRD] = {"title": "Three", "automatic_captions": {"en-orig": [caption_format()]}}
        fake.extract_calls.clear()
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["counts"], {
            "already_downloaded": 1, "previously_no_english": 1, "downloaded": 1,
        })
        self.assertFalse(any(FIRST in url or SECOND in url for url in fake.extract_calls))
        self.assertEqual(len(list(self.output.glob("*.txt"))), 2)
        self.assertFalse(list(self.output.glob("*.tmp")))
        self.assertFalse(list(self.output.glob("*.mp4")))
        self.assertFalse(list(self.output.glob("*.mp3")))

    def test_all_distinct_tracks_one_file_deduplicating_aliases(self):
        fake = FakeYoutubeDL([{"id": FIRST}], {
            FIRST: {
                "title": "A / title",
                "subtitles": {"en": [caption_format("https://example.test/manual")]},
                "automatic_captions": {
                    "en": [caption_format()], "en-orig": [caption_format()],
                },
            },
        }, {"https://example.test/manual": json_captions("Edited manual text")})
        self.assertEqual(self.run_fake(fake), 0)
        files = list(self.output.glob("*.txt"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text(encoding="utf-8")
        self.assertIn("manual English captions", text)
        self.assertIn("automatic English captions", text)
        self.assertEqual(text.count("Hello world"), 1)
        self.assertEqual(len(self.summary()["videos"][0]["tracks"]), 3)

    def test_modified_and_missing_files_are_redownloaded(self):
        fake = FakeYoutubeDL([{"id": FIRST}], {
            FIRST: {"title": "One", "subtitles": {"en": [caption_format()]}},
        })
        self.assertEqual(self.run_fake(fake), 0)
        file = next(self.output.glob("*.txt"))
        file.write_text("changed", encoding="utf-8")
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["counts"], {"downloaded": 1})
        self.assertIn("Hello world", file.read_text(encoding="utf-8"))
        file.unlink()
        self.assertEqual(self.run_fake(fake), 0)
        self.assertTrue(file.exists())

    def test_partial_track_failure_retries_without_duplicate_files(self):
        fake = FakeYoutubeDL([{"id": FIRST}], {
            FIRST: {
                "title": "Old title", "subtitles": {"en": [caption_format()]},
                "automatic_captions": {"en-orig": [caption_format("https://example.test/bad")]},
            },
        }, {"https://example.test/bad": b"{}"})
        self.assertEqual(self.run_fake(fake), 1)
        self.assertEqual(self.summary()["counts"], {"partial": 1})
        metadata = fake.metadata[FIRST]
        fake.metadata[FIRST] = DownloadError("Temporary extraction error")
        self.assertEqual(self.run_fake(fake), 1)
        self.assertEqual(self.summary()["counts"], {"failed": 1})
        fake.metadata[FIRST] = {**metadata, "title": "New title"}
        fake.responses["https://example.test/bad"] = json_captions("Automatic text")
        self.assertEqual(self.run_fake(fake), 0)
        files = list(self.output.glob("*.txt"))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.startswith("New title"))
        self.assertIn("Automatic text", files[0].read_text(encoding="utf-8"))

    def test_retry_skipped_and_not_ready(self):
        fake = FakeYoutubeDL([{"id": FIRST}, {"id": SECOND}], {
            FIRST: {"subtitles": {}},
            SECOND: {"live_status": "is_live"},
        })
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["counts"], {"no_english": 1, "not_ready": 1})
        fake.metadata[FIRST] = {"subtitles": {"en": [caption_format()]}}
        fake.metadata[SECOND] = {"subtitles": {"en": [caption_format()]}}
        self.args.retry_skipped = True
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["counts"], {"downloaded": 2})

    def test_bot_block_records_failure_and_pending(self):
        fake = FakeYoutubeDL([{"id": FIRST}, {"id": SECOND}], {
            FIRST: DownloadError("Sign in to confirm you're not a bot"),
        })
        self.assertEqual(self.run_fake(fake), 1)
        summary = self.summary()
        self.assertEqual(summary["counts"], {"failed": 1})
        self.assertEqual(summary["pending"], 1)
        self.assertIn("blocked", summary["error"])
        self.assertTrue(summary["enumeration_complete"])

    def test_channel_enumeration_failure_summary(self):
        self.assertEqual(self.run_fake(FakeYoutubeDL(DownloadError("Channel is unavailable"), {})), 1)
        summary = self.summary()
        self.assertFalse(summary["enumeration_complete"])
        self.assertEqual(summary["processed"], 0)
        self.assertIn("unavailable", summary["error"])

    def test_unavailable_metadata_is_not_no_english(self):
        for metadata in (
            {"formats": []},
            {"availability": "subscriber_only"},
        ):
            fake = FakeYoutubeDL([{"id": FIRST}], {FIRST: metadata})
            with self.subTest(metadata=metadata):
                self.assertEqual(self.run_fake(fake), 1)
                self.assertEqual(self.summary()["counts"], {"failed": 1})

    def test_interrupt_preserves_completed_progress(self):
        fake = FakeYoutubeDL([{"id": FIRST}, {"id": SECOND}], {
            FIRST: {"subtitles": {"en": [caption_format()]}}, SECOND: KeyboardInterrupt(),
        })
        self.assertEqual(self.run_fake(fake), 130)
        self.assertTrue(self.summary()["interrupted"])
        self.assertEqual(self.summary()["pending"], 1)
        fake.metadata[SECOND] = {"subtitles": {"en": [caption_format()]}}
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["counts"], {"already_downloaded": 1, "downloaded": 1})

    def test_limited_run_reports_full_discovered_count(self):
        self.args.max_videos = 1
        fake = FakeYoutubeDL([{"id": FIRST}, {"id": SECOND}], {FIRST: {"subtitles": {}}})
        self.assertEqual(self.run_fake(fake), 0)
        self.assertEqual(self.summary()["discovered"], 2)
        self.assertEqual(self.summary()["selected"], 1)

    def test_wrong_channel_and_corrupt_state_fail_without_overwrite(self):
        path = self.output / "progress.json"
        for content in ('{"version": 1, "channel": "other", "videos": {}}', "{broken"):
            path.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.run_fake(FakeYoutubeDL([], {}))
            self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_output_lock_rejects_concurrent_run_and_releases(self):
        with app.output_lock(self.output):
            with self.assertRaises(OSError):
                with app.output_lock(self.output):
                    self.fail("Concurrent lock should not succeed")
        with app.output_lock(self.output):
            pass

    def test_default_directory_is_readable(self):
        self.args.output = None
        with patch.object(app, "run_locked", return_value=0):
            with patch.object(app.Path, "resolve", autospec=True, return_value=self.output) as resolve:
                self.assertEqual(app.run(self.args), 0)
                self.assertEqual(resolve.call_args.args[0], Path("captions") / "psychacks")


if __name__ == "__main__":
    unittest.main()
