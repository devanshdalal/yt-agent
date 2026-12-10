# YouTube channel English captions downloader

Downloads accessible **native English** subtitles, including manually uploaded and
automatically generated tracks. Never downloads video/audio and does not need
FFmpeg. Requires Python 3.10+ and an internet connection.

## Windows installation (PowerShell)

```powershell
Set-Location C:\src\yt-agent
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Activation is unnecessary, so PowerShell execution policies do not need changing.
For full YouTube extraction support, yt-dlp recommends a JavaScript runtime.
Install Deno if needed, then open a new PowerShell window:

```powershell
winget install --id DenoLand.Deno --exact
```

The script also enables Node.js when already installed. The `yt-dlp[default]`
dependency includes yt-dlp's JavaScript challenge-solving package. YouTube changes
frequently; update dependencies when extraction stops working:

```powershell
.\.venv\Scripts\python.exe -m pip install --upgrade -r requirements.txt
```

## Download an entire channel

```powershell
Set-Location C:\src\yt-agent
.\.venv\Scripts\python.exe .\download_captions.py "https://www.youtube.com/@psychacks" --output ".\captions\psychacks"
```

You can also pass `@psychacks`, a full `UC...` channel ID, or a channel URL such
as `https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx`.
Videos/Shorts/streams tab URLs are normalized to the channel root: yt-dlp lists
all accessible uploads across these tabs, not just the supplied tab. Duplicate
video IDs are processed once. Private, deleted, member-only, region-restricted,
and otherwise inaccessible videos cannot be guaranteed to appear in the public
channel listing. Live/upcoming/processing streams are logged and retried on the
next run.

A smaller trial run:

```powershell
.\.venv\Scripts\python.exe .\download_captions.py "@psychacks" -o ".\captions\psychacks" --max-videos 3
```

Remove `--max-videos` for the whole channel. There is no video limit by default.
Enumeration always finishes before caption downloading starts.

## Output and resuming

All caption text files are in the single specified directory:

```text
captions\psychacks\
  Video title [abcdefghijk].txt
  progress.json
  summary.json
  download.log
  .captions.lock
```

Titles are sanitized and shortened for Windows; the video ID prevents collisions.
Each UTF-8 text file includes the title, source link, and all distinct English
tracks for that video, labeled manual/automatic and by language code. Identical
tracks (for example `en` and `en-orig` aliases) are included only once.
English regional variants are included. Machine translations from other languages
are excluded; the script never generates or translates captions. Line breaks
follow caption cues; timestamps/markup and overlapping rolling-caption text are
removed.

Run the **same command** to resume. Completed files are verified using SHA-256
and skipped; missing or changed files are downloaded again. Failed/partial videos
are retried, including all their tracks; any partial text file is replaced, not
appended to. Progress and text files are written atomically after each video.
An interrupted in-flight video is retried. A lock prevents concurrent runs writing
to the same directory and is automatically released even after a process crash;
the small lock file can remain on disk.

Videos without English captions are logged and remembered. To recheck them after
new subtitles become available, add `--retry-skipped`:

```powershell
.\.venv\Scripts\python.exe .\download_captions.py "@psychacks" -o ".\captions\psychacks" --retry-skipped
```

Use the same channel URL/handle spelling for the same output directory; switching
between a handle and its channel ID requires a different output directory.
Keep output paths reasonably short to avoid Windows path-length restrictions.
Do not delete `progress.json` if you want to avoid downloading existing files again.

## Summary and errors

Every run prints a summary and writes `summary.json` with:

- Total discovered, selected, processed, and pending video counts.
- Counts for downloaded, already downloaded, no English captions, not ready,
  partial downloads, and failures.
- Per-video IDs, titles, output filenames, track metadata, and errors.
- Whether enumeration completed, whether the run was interrupted, and any
  channel-level error. If enumeration fails, the discovered total is unknown
  (reported as zero with `enumeration_complete: false`), not an empty-channel success.

`download.log` accumulates diagnostics. `summary.json` describes the latest run;
`progress.json` preserves per-video progress across runs. Exit code `0` means
all selected videos finished or were intentionally skipped; `1` means a failure
or partial download, and `130` means Ctrl+C. A limited trial does not claim
that the whole channel was processed: compare `selected` with `discovered`.

Requests are sequential, with a default two-second delay and bounded retries.
Use `--delay 5`, `--retries 3`, or `--timeout 60` to tune these.
HTTP 429 and bot/sign-in blocks stop the run, preserving pending work rather
than repeatedly hitting YouTube. Access restrictions are not bypassed.
Downloading a large channel can take hours; do not lower delays aggressively.

For content you are authorized to access, yt-dlp can use a local browser session:

```powershell
.\.venv\Scripts\python.exe .\download_captions.py "https://www.youtube.com/@psychacks" -o ".\captions\psychacks" --cookies-from-browser firefox
```

Alternatively use `--cookies "C:\private\youtube-cookies.txt"` for a Netscape-format
file. Cookies are credentials: never commit/share them or the browser profile.
Browser cookie extraction can fail (particularly Chrome/Edge encryption on
Windows); see the [yt-dlp FAQ](https://github.com/yt-dlp/yt-dlp/wiki/FAQ).
Cookies do not guarantee access or remove server-side rate limits. If blocked,
wait and resolve the access issue before resuming.

Only download captions you have permission to use and comply with applicable
copyright rules and YouTube's terms. No tool can guarantee captions for
inaccessible videos or an exact snapshot of a channel changing during enumeration.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The tests use local fixtures and mocked YouTube responses; no network or media
downloads are involved.

## Example-channel verification

A live run for `https://www.youtube.com/@psychacks` on November 6, 2026
enumerated **2,432 videos**. YouTube then required sign-in/bot verification on
the first video, so the downloader stopped with **0 downloaded, 1 failed, and
2,431 pending** rather than incorrectly reporting missing English captions.
A subsequent run using the local Firefox session with
`--cookies-from-browser firefox --max-videos 1` successfully downloaded and
verified the first video's English captions (8,817 bytes), with no failures
and no media files. The full-channel command above resumes with that same
Firefox session; no cookie export is necessary. A successful single-video
check does not guarantee that later requests will avoid rate limits.
The latest results are in `captions\psychacks\summary.json` and `download.log`;
the summary is updated when the run finishes or is interrupted.
