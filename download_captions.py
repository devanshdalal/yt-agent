#!/usr/bin/env python3
"""Download native English caption tracks from a YouTube channel, never media."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import html
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse
import xml.etree.ElementTree as ET

from yt_dlp import YoutubeDL
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError


LOG = logging.getLogger("captions")
VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
FORMATS = ("json3", "vtt", "srv3", "ttml")


class CaptionError(Exception):
    """A caption response was missing, unsupported, or invalid."""


class AccessBlocked(Exception):
    """YouTube is blocking requests; stop rather than hammer the service."""


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str


def channel_url(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        return f"https://www.youtube.com/channel/{value}"
    if value.startswith("@"):
        value = f"https://www.youtube.com/{value}"
    if value.startswith(("youtube.com/", "www.youtube.com/")):
        value = "https://" + value
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or parsed.hostname not in (
        "youtube.com", "www.youtube.com", "m.youtube.com",
    ):
        raise ValueError("Use a YouTube channel URL, @handle, or UC channel ID.")
    parts = parsed.path.strip("/").split("/")
    if parts and parts[-1] in ("videos", "shorts", "streams", "featured"):
        parts.pop()
    valid = (
        len(parts) == 1 and re.fullmatch(r"@[^/?#]+", parts[0])
        or len(parts) == 2 and parts[0] in ("channel", "c", "user") and parts[1]
    )
    if not valid:
        raise ValueError("Expected a channel URL, not a video or playlist URL.")
    if parts[0] == "channel" and not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", parts[1]):
        raise ValueError("Channel IDs must start with UC and contain 24 characters.")
    return "https://www.youtube.com/" + "/".join(parts)


def safe_filename(title: str, video_id: str) -> str:
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError(f"Invalid YouTube video ID: {video_id!r}")
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    # Bound UTF-16 length as well as character count for Windows filenames.
    title = title.encode("utf-16-le")[:180].decode("utf-16-le", errors="ignore")
    title = title.rstrip(" .") or "Untitled"
    if title.split(".")[0].upper() in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        title = "_" + title
    return f"{title} [{video_id}].txt"


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def timestamp(value: str) -> float:
    value = value.replace(",", ".").rstrip("s")
    total = 0.0
    for part in value.split(":"):
        total = total * 60 + float(part)
    return total


def parse_captions(payload: bytes, extension: str) -> str:
    raw = payload.decode("utf-8-sig")
    cues: list[Cue] = []
    try:
        if extension == "json3":
            data = json.loads(raw)
            for event in data.get("events", []):
                text = clean_text("".join(seg.get("utf8", "") for seg in event.get("segs", [])))
                if text:
                    start = float(event.get("tStartMs", 0)) / 1000
                    end = start + float(event.get("dDurationMs", 0)) / 1000
                    cues.append(Cue(start, end, text))
        elif extension == "vtt":
            for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
                lines = block.splitlines()
                for index, line in enumerate(lines):
                    if "-->" not in line:
                        continue
                    start, end = line.split("-->", 1)
                    text = re.sub(r"<[^>]*>", "", " ".join(lines[index + 1:]))
                    text = clean_text(text)
                    if text:
                        cues.append(Cue(timestamp(start.strip()), timestamp(end.split()[0]), text))
                    break
        elif extension in ("srv3", "ttml"):
            root = ET.fromstring(raw)
            for node in root.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag not in ("p", "text"):
                    continue
                text = clean_text("".join(node.itertext()))
                if not text:
                    continue
                attrs = node.attrib
                if extension == "srv3" and tag == "p":
                    start = float(attrs.get("t", 0)) / 1000
                    end = start + float(attrs.get("d", 0)) / 1000
                else:
                    start = timestamp(attrs.get("begin", attrs.get("start", "0")))
                    end = timestamp(attrs["end"]) if "end" in attrs else (
                        start + timestamp(attrs.get("dur", "0"))
                    )
                cues.append(Cue(start, end, text))
        else:
            raise CaptionError(f"Unsupported caption format: {extension}")
    except (ValueError, TypeError, AttributeError, KeyError, ET.ParseError) as exc:
        raise CaptionError(f"Invalid {extension} captions: {exc}") from exc

    lines: list[str] = []
    previous: Cue | None = None
    for cue in cues:
        text = cue.text
        # Rolling captions repeat words while their time windows overlap.
        if previous is not None and cue.start < previous.end:
            before, after = previous.text.split(), text.split()
            for count in range(min(len(before), len(after)), 0, -1):
                if before[-count:] == after[:count]:
                    text = " ".join(after[count:])
                    break
        if text:
            lines.append(text)
        previous = cue
    if not lines:
        raise CaptionError("Caption response contained no readable text.")
    return "\n".join(lines) + "\n"


def english_tracks(info: dict[str, Any]) -> list[tuple[str, str, list[dict[str, Any]]]]:
    tracks = []
    for field, kind in (("subtitles", "manual"), ("automatic_captions", "automatic")):
        for language, formats in (info.get(field) or {}).items():
            if not re.fullmatch(r"en(?:[-_].+)?", language, re.IGNORECASE):
                continue
            available = [
                item for item in formats
                if item.get("ext") in FORMATS and item.get("url")
                and "tlang" not in parse_qs(urlparse(item["url"]).query, keep_blank_values=True)
            ]
            if available:
                available.sort(key=lambda item: FORMATS.index(item["ext"]))
                tracks.append((kind, language, available))
            elif any(
                item.get("url")
                and "tlang" not in parse_qs(urlparse(item["url"]).query, keep_blank_values=True)
                for item in formats
            ):
                raise CaptionError(f"English track {kind}/{language} has no supported format.")
    return tracks


def atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def output_lock(directory: Path) -> Iterator[None]:
    path = directory / ".captions.lock"
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise OSError(f"Another downloader is using {directory}") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def load_progress(path: Path, source: str) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "channel": source, "videos": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Cannot read {path}; restore it from backup or use another output directory.") from exc
    if (
        not isinstance(state, dict) or state.get("version") != 1
        or not isinstance(state.get("videos"), dict)
        or any(not isinstance(record, dict) for record in state["videos"].values())
    ):
        raise ValueError(f"Invalid progress file: {path}")
    if state.get("channel") != source:
        raise ValueError("This output directory belongs to another channel URL. Use a separate directory.")
    return state


def completed_file(record: dict[str, Any], directory: Path) -> bool:
    name = record.get("file")
    if record.get("status") != "downloaded" or not isinstance(name, str):
        return False
    if Path(name).name != name or "/" in name or "\\" in name:
        raise ValueError("Invalid filename in progress file.")
    path = directory / name
    return (
        path.is_file()
        and hashlib.sha256(path.read_bytes()).hexdigest() == record.get("sha256")
    )


def blocking_error(exc: Exception | str) -> bool:
    message = str(exc).lower()
    return any(part in message for part in (
        "http error 429", "too many requests", "confirm you're not a bot",
        "confirm you’re not a bot", "sign in to confirm", "ip has been blocked",
    ))


class YtdlpLogger:
    def debug(self, message: str) -> None:
        LOG.debug("%s", message)

    def info(self, message: str) -> None:
        LOG.info("%s", message)

    def warning(self, message: str) -> None:
        LOG.warning("%s", message)
        # ignore_no_formats_error can downgrade YouTube access errors to warnings.
        if blocking_error(message):
            raise AccessBlocked(message)

    def error(self, message: str) -> None:
        LOG.error("%s", message)


def ydl_options(args: argparse.Namespace, *, listing: bool = False) -> dict[str, Any]:
    options: dict[str, Any] = {
        "skip_download": True,
        "ignore_no_formats_error": True,
        "quiet": True,
        "noprogress": True,
        "logger": YtdlpLogger(),
        "socket_timeout": args.timeout,
        "retries": args.retries,
        "extractor_retries": args.retries,
        "noplaylist": not listing,
        "extract_flat": "in_playlist" if listing else False,
        "lazy_playlist": listing,
        "cachedir": False,
        "js_runtimes": {"deno": {}, "node": {}},
    }
    if args.cookies:
        options["cookiefile"] = str(args.cookies.resolve())
    if args.cookies_from_browser:
        options["cookiesfrombrowser"] = (args.cookies_from_browser,)
    return options


def list_videos(ydl: YoutubeDL, source: str) -> list[dict[str, str]]:
    # A channel's root URL makes yt-dlp enumerate videos, Shorts, and live tabs.
    result = ydl.extract_info(source, download=False)
    if not result:
        raise DownloadError("YouTube returned no channel metadata.")
    videos: dict[str, dict[str, str]] = {}

    def collect(item: dict[str, Any]) -> None:
        if not isinstance(item, dict):
            raise DownloadError("Channel listing contains an unavailable entry; enumeration is incomplete.")
        if "entries" in item:
            for entry in item["entries"]:
                collect(entry)
            return
        video_id = item.get("id", "")
        if not VIDEO_ID.fullmatch(video_id):
            raise DownloadError(f"Channel listing returned an invalid video ID: {video_id!r}")
        videos.setdefault(video_id, {"id": video_id, "title": item.get("title") or video_id})
        if len(videos) % 100 == 0:
            LOG.info("Discovered %d unique videos...", len(videos))

    collect(result)
    if not videos:
        raise DownloadError("No accessible videos were found; verify the channel URL and access.")
    return list(videos.values())


def fetch_track(
    ydl: YoutubeDL, formats: list[dict[str, Any]], headers: dict[str, str],
    retries: int, delay: float,
) -> str:
    errors = []
    for item in formats:
        for attempt in range(retries + 1):
            try:
                request_headers = {**headers, **(item.get("http_headers") or {})}
                with ydl.urlopen(Request(item["url"], headers=request_headers)) as response:
                    payload = response.read()
                return parse_captions(payload, item["ext"])
            except (OSError, ValueError, CaptionError, DownloadError, RequestError) as exc:
                if blocking_error(exc):
                    raise AccessBlocked(str(exc)) from exc
                errors.append(f"{item['ext']}: {exc}")
                LOG.warning("Caption request failed (attempt %d): %s", attempt + 1, exc)
                if attempt < retries:
                    time.sleep(max(delay, 1) * (2 ** attempt))
    raise CaptionError("All caption formats failed: " + "; ".join(errors))


def download_video(
    ydl: YoutubeDL, video: dict[str, str], output: Path, args: argparse.Namespace,
) -> dict[str, Any]:
    video_id = video["id"]
    info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    if not info:
        raise DownloadError("YouTube returned no video metadata.")
    title = info.get("title") or video["title"]
    base: dict[str, Any] = {"id": video_id, "title": title}
    if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        return {**base, "status": "not_ready", "reason": "Live/upcoming video; retry on the next run."}
    if info.get("availability") in (
        "private", "premium_only", "subscriber_only", "needs_auth", "needs_subscription",
    ):
        raise CaptionError(f"Video access is restricted: {info['availability']}")
    tracks = english_tracks(info)
    if not tracks:
        if not info.get("formats"):
            raise CaptionError(
                "YouTube returned neither English captions nor playable formats; "
                "caption availability could not be verified."
            )
        return {**base, "status": "no_english", "reason": "No native English captions available."}
    sections = []
    errors = []
    saved_tracks = []
    for kind, language, formats in tracks:
        try:
            text = fetch_track(ydl, formats, info.get("http_headers") or {}, args.retries, args.delay)
        except CaptionError as exc:
            errors.append(f"{kind}/{language}: {exc}")
            LOG.error("%s: %s", video_id, errors[-1])
            continue
        # en and en-orig often alias the very same automatic caption track.
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        saved_tracks.append({"kind": kind, "language": language, "sha256": digest})
        if not any(section[0] == digest for section in sections):
            sections.append((digest, f"=== {kind} English captions ({language}) ===\n\n{text}"))
        time.sleep(args.delay)
    if not sections:
        raise CaptionError("; ".join(errors))
    content = f"{title}\nhttps://www.youtube.com/watch?v={video_id}\n\n"
    content += "\n".join(section[1] for section in sections)
    filename = safe_filename(title, video_id)
    atomic_write(output / filename, content)
    return {
        **base, "status": "partial" if errors else "downloaded", "file": filename,
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "tracks": saved_tracks, "errors": errors,
    }


def run(args: argparse.Namespace) -> int:
    source = channel_url(args.channel)
    directory_name = safe_filename(source.rsplit("/", 1)[-1].lstrip("@"), "channel0000")
    directory_name = directory_name.removesuffix(" [channel0000].txt")
    output = args.output or Path("captions") / directory_name
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with output_lock(output):
        handler = logging.FileHandler(output / "download.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
        try:
            return run_locked(args, source, output)
        finally:
            LOG.removeHandler(handler)
            handler.close()


def run_locked(args: argparse.Namespace, source: str, output: Path) -> int:
    state_path = output / "progress.json"
    state = load_progress(state_path, source)
    summary: dict[str, Any] = {
        "channel": source, "output_directory": str(output), "started_at": utc_now(),
        "enumeration_complete": False, "discovered": 0, "selected": 0,
        "interrupted": False, "error": None, "videos": [],
    }
    exit_code = 0
    try:
        LOG.info("Enumerating channel: %s", source)
        with YoutubeDL(ydl_options(args, listing=True)) as listing:
            videos = list_videos(listing, source)
        summary["enumeration_complete"] = True
        summary["discovered"] = len(videos)
        if args.max_videos:
            videos = videos[:args.max_videos]
        summary["selected"] = len(videos)
        LOG.info("Found %d videos; processing %d. Output: %s", summary["discovered"], len(videos), output)
        with YoutubeDL(ydl_options(args)) as ydl:
            for index, video in enumerate(videos, 1):
                video_id = video["id"]
                previous = state["videos"].get(video_id, {})
                if completed_file(previous, output):
                    record = {**previous, "status": "already_downloaded"}
                elif previous.get("status") == "no_english" and not args.retry_skipped:
                    record = {**previous, "status": "previously_no_english"}
                else:
                    LOG.info("[%d/%d] %s [%s]", index, len(videos), video["title"], video_id)
                    blocked = False
                    try:
                        record = download_video(ydl, video, output, args)
                    except (DownloadError, CaptionError, AccessBlocked) as exc:
                        record = {**previous, **video, "status": "failed", "error": str(exc)}
                        blocked = isinstance(exc, AccessBlocked) or blocking_error(exc)
                        LOG.error("%s: %s", video_id, exc)
                    record["updated_at"] = utc_now()
                    # Preserve the original filename across title changes on a retry.
                    old_file = previous.get("file")
                    if old_file and record.get("file") and old_file != record["file"]:
                        if Path(old_file).name != old_file or "/" in old_file or "\\" in old_file:
                            raise ValueError("Invalid filename in progress file.")
                        (output / old_file).unlink(missing_ok=True)
                    state["videos"][video_id] = record
                    write_json(state_path, state)
                    summary["videos"].append(record)
                    LOG.info("%s: %s", video_id, record["status"])
                    if blocked:
                        raise AccessBlocked("YouTube blocked access. Resolve the logged error, then rerun to resume.")
                    time.sleep(args.delay)
                    continue
                summary["videos"].append(record)
                LOG.info("[%d/%d] %s: %s", index, len(videos), video_id, record["status"])
    except KeyboardInterrupt:
        summary["interrupted"] = True
        summary["error"] = "Interrupted by user. Rerun the same command to resume."
        LOG.warning("%s", summary["error"])
        exit_code = 130
    except (DownloadError, AccessBlocked, OSError, ValueError) as exc:
        summary["error"] = str(exc)
        LOG.error("%s", exc)
        exit_code = 1
    finally:
        counts = Counter(record["status"] for record in summary["videos"])
        summary["finished_at"] = utc_now()
        summary["counts"] = dict(counts)
        summary["processed"] = len(summary["videos"])
        summary["pending"] = summary["selected"] - summary["processed"]
        write_json(output / "summary.json", summary)
        LOG.info(
            "SUMMARY: discovered=%d, processed=%d, downloaded=%d, already_downloaded=%d, "
            "no_english=%d, not_ready=%d, partial=%d, failed=%d, pending=%d",
            summary["discovered"], summary["processed"], counts["downloaded"],
            counts["already_downloaded"], counts["no_english"] + counts["previously_no_english"],
            counts["not_ready"], counts["partial"], counts["failed"], summary["pending"],
        )
        LOG.info("Detailed summary: %s", output / "summary.json")
    if any(record["status"] in ("failed", "partial") for record in summary["videos"]):
        exit_code = exit_code or 1
    return exit_code


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def nonnegative_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite number >= 0")
    return number


def nonnegative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return number


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", help="Channel URL, @handle, or UC channel ID")
    parser.add_argument("--output", "-o", type=Path, help="Dedicated output directory (default: captions/<channel>)")
    parser.add_argument("--delay", type=nonnegative_number, default=2.0, help="Seconds between requests (default: 2)")
    parser.add_argument("--retries", type=nonnegative_int, default=2, help="Retries per caption format (default: 2)")
    parser.add_argument("--timeout", type=positive_int, default=30, help="Network timeout in seconds (default: 30)")
    parser.add_argument("--max-videos", type=positive_int, help="Process only the first N videos; omit for the entire channel")
    parser.add_argument("--retry-skipped", action="store_true", help="Recheck videos previously lacking English captions")
    cookies = parser.add_mutually_exclusive_group()
    cookies.add_argument("--cookies", type=Path, help="Netscape-format cookies file; treat it as a secret")
    cookies.add_argument("--cookies-from-browser", choices=("edge", "chrome", "firefox", "brave", "opera", "vivaldi"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.cookies and not args.cookies.is_file():
            raise ValueError(f"Cookies file does not exist: {args.cookies}")
        return run(args)
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
