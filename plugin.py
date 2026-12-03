"""YouTube (last resort): a DroppedNeedle download source built on yt-dlp.

Search: YouTube video search for single tracks, playlist search for albums.
Official audio and auto-generated "Artist - Topic" uploads rank first;
live, cover, remix, nightcore, sped-up and similar versions rank last
unless the request asks for them.

Download: the best audio stream as YouTube serves it, never re-encoded.
Opus is copied out of its WebM wrapper into an .opus file with basic tags;
AAC stays as the .m4a YouTube sends. Both are lossy, about 130 kbps.

Review: DroppedNeedle's quality list holds only FLAC and MP3, so Opus and
AAC files are held under "To decide" for a person to listen to and import
(review_mode "hold", the default). Album playlists are never taken
automatically; they only show up when someone picks a copy by hand.
"""

import asyncio
import json
import os
import re
import shutil
import signal
from pathlib import Path

from droppedneedle_plugin import (
    DownloadFailure,
    DownloadFileRef,
    DownloadMaterialization,
    DownloadTaskStatus,
    IndexerResult,
    PluginSearchResult,
    ServiceStatus,
    TaskHandle,
)

SOURCE = "plugin:youtube-fallback"
DEFAULT_YTDLP = "/app/plugins/.tools/yt-dlp"
AUDIO_EXTS = (".opus", ".m4a")
MAX_PARALLEL = 2

# Words that mark a different version of a song. Penalised unless the
# request itself contains them.
UNWANTED = [
    "live", "concert", "cover", "remix", "nightcore", "sped up", "speed up",
    "slowed", "reverb", "8d", "karaoke", "instrumental", "acoustic", "mashup",
    "reaction", "tutorial", "lesson", "1 hour", "10 hours", "loop", "extended",
    "bass boosted", "fanmade", "fan made", "edit", "remake", "piano version",
    "utau cover", "full combo", "osu",
    "カラオケ", "ガイドなし", "歌ってみた", "弾いてみた", "演奏してみた", "叩いてみた",
    "踊ってみた", "歌わせてみた", "ライブ", "ライヴ", "一緒に観", "リミックス",
    "カバー", "라이브", "직캠", "커버",
]
SOFT = ["music video", "official video", "mv", "lyrics", "lyric video", "visualizer"]

# Scores DroppedNeedle reads: 0.70 and up downloads by itself, 0.50 to 0.69
# waits for a person, below 0.50 is shown last with a warning.
AUTO, MANUAL_TOP, MANUAL_MIN, REJECT = 0.75, 0.69, 0.50, 0.30


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").casefold())).strip()


def _has(text, phrase):
    if not phrase.isascii():  # Japanese and Korean have no spaces between words
        return phrase in text
    return re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text) is not None


class YouTubeFallback:
    def __init__(self, context):
        self.ctx = context
        self.root = Path(context.data_dir) / "downloads"
        self.state_file = Path(context.data_dir) / "jobs.json"
        self.jobs = self._load_jobs()
        self.procs = {}
        self.gate = asyncio.Semaphore(MAX_PARALLEL)

    # ---------- settings and health ----------

    def _ytdlp(self):
        return (self.ctx.settings.get("ytdlp_path") or "").strip() or DEFAULT_YTDLP

    def _mode(self):
        mode = (self.ctx.settings.get("review_mode") or "").strip().lower()
        return "pick" if mode == "pick" else "hold"

    def is_configured(self):
        return os.access(self._ytdlp(), os.X_OK)

    async def health_check(self):
        if not os.access(self._ytdlp(), os.X_OK):
            return ServiceStatus(status="error", message=f"yt-dlp not found at {self._ytdlp()}")
        if not shutil.which("ffmpeg"):
            return ServiceStatus(status="error", message="ffmpeg not found on PATH")
        try:
            out = await self._run([self._ytdlp(), "--version"], 10)
        except Exception as exc:  # noqa: BLE001
            return ServiceStatus(status="error", message=f"yt-dlp does not run: {exc}")
        return ServiceStatus(status="ok", message=f"yt-dlp {out.strip()}, review mode {self._mode()}")

    # ---------- small helpers ----------

    async def _run(self, args, timeout):
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            os.killpg(proc.pid, signal.SIGKILL)
            raise RuntimeError("yt-dlp timed out")
        if proc.returncode != 0:
            lines = err.decode(errors="replace").strip().splitlines()
            raise RuntimeError(lines[-1] if lines else f"exit {proc.returncode}")
        return out.decode(errors="replace")

    async def _search(self, url, timeout):
        out = await self._run(
            [self._ytdlp(), "--flat-playlist", "--no-warnings", "-J", url],
            max(5.0, min(timeout - 3, 30.0)),
        )
        return [e for e in (json.loads(out).get("entries") or []) if isinstance(e, dict)]

    def _version_penalty(self, title, wanted):
        t, w = _norm(title), _norm(wanted)
        hard = sum(1 for p in UNWANTED if _has(t, p) and not _has(w, p))
        soft = sum(1 for p in SOFT if _has(t, p) and not _has(w, p))
        return 0.3 * hard + 0.05 * soft

    def _result(self, title, score, payload, ext_hint):
        files = []
        tier = ""
        if self._mode() == "pick":
            # Honest format up front: Opus is not in the quality list, so
            # DroppedNeedle never takes it by itself and asks before a pick.
            files = [DownloadFileRef(username="youtube", filename=f"{title}{ext_hint}", size=0)]
            tier = "low"
            score = min(score, MANUAL_TOP)
        return IndexerResult(
            source=SOURCE,
            plugin=PluginSearchResult(
                title=title, size_bytes=0, score=round(score, 3),
                quality_tier=tier, files=files, payload=json.dumps(payload, ensure_ascii=False),
            ),
        )

    # ---------- indexer ----------

    async def search_track(self, artist_name, track_title, album_title=None, duration_seconds=None, *, timeout=30.0):
        return await self._search_videos(artist_name, track_title, album_title, duration_seconds, timeout)

    async def _search_videos(self, artist_name, track_title, album_title, duration_seconds, timeout):
        """Single-song search. Also used for one-track albums (singles)."""
        query = f"{artist_name} {track_title}".strip()
        try:
            entries = await self._search(f"ytsearch12:{query}", timeout)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("track search failed for %r: %s", query, exc)
            return []
        artist_n = _norm(artist_name)
        ranked = []
        for e in entries:
            vid, title = e.get("id"), e.get("title") or ""
            if not vid or e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            channel = e.get("channel") or e.get("uploader") or ""
            raw = self.ctx.scoring.track_match(artist_name, track_title, f"{title} {channel}")
            if channel.endswith(" - Topic"):
                raw += 0.25
            if _has(_norm(title), "official audio"):
                raw += 0.15
            if artist_n and artist_n.replace(" ", "") in _norm(channel).replace(" ", ""):
                raw += 0.1
            if e.get("channel_is_verified"):
                raw += 0.05
            raw -= self._version_penalty(title, track_title)
            dur = e.get("duration")
            if duration_seconds and dur:
                gap = abs(float(dur) - float(duration_seconds))
                raw += 0.1 if gap <= 5 else -0.2 if gap <= 60 else -0.5
            elif dur and dur > 480:  # no length hint: a song is rarely over 8 minutes
                raw -= 0.5
            ranked.append((raw, vid, title, channel, dur))
        ranked.sort(key=lambda r: r[0], reverse=True)
        results = []
        for i, (raw, vid, title, channel, dur) in enumerate(ranked[:8]):
            if i == 0 and raw >= 0.9:
                score = AUTO  # only the single best match may be fetched by itself
            elif raw >= 0.3:
                score = min(MANUAL_TOP, MANUAL_MIN + 0.15 * raw)
            else:
                score = REJECT
            mins = f"{int(dur) // 60}:{int(dur) % 60:02d}" if dur else "?"
            label = f"{title} [{channel}, {mins}] (YouTube, lossy Opus/AAC ~130 kbps) https://www.youtube.com/watch?v={vid}"
            payload = {"kind": "video", "id": vid, "artist": artist_name, "title": track_title,
                       "album": album_title or ""}
            results.append(self._result(label, score, payload, ".opus"))
        return results

    async def search_album(self, artist_name, album_title, year=None, track_count=None, *, timeout=30.0):
        # DroppedNeedle asks for a single (a one-track release) as an album,
        # and only calls search_track for tasks that are tracks. So for a
        # one-track release also look for the song itself: a single's title
        # is the song's title.
        if track_count == 1:
            return await self._search_videos(artist_name, album_title, album_title, None, timeout)
        return await self._search_playlists(artist_name, album_title, timeout)

    async def _search_playlists(self, artist_name, album_title, timeout):
        query = f"{artist_name} {album_title} album".strip()
        url = "https://www.youtube.com/results?sp=EgIQAw%253D%253D&search_query=" + re.sub(r"\s+", "+", query)
        try:
            entries = await self._search(url, timeout)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("album search failed for %r: %s", query, exc)
            return []
        artist_n = _norm(artist_name)
        results = []
        for e in entries[:8]:
            pid, title = e.get("id"), e.get("title") or ""
            if not pid:
                continue
            channel = e.get("channel") or e.get("uploader") or ""
            raw = self.ctx.scoring.album_match(artist_name, album_title, f"{title} {channel}")
            squash = artist_n.replace(" ", "")
            if squash and (squash in _norm(channel).replace(" ", "") or channel.endswith(" - Topic")):
                raw += 0.15
            raw -= self._version_penalty(title, album_title)
            # Albums are never fetched by themselves: a person picks them.
            score = min(MANUAL_TOP, MANUAL_MIN + 0.15 * raw) if raw >= 0.3 else REJECT
            label = f"{title} [{channel}] (YouTube playlist, lossy Opus/AAC ~130 kbps) https://www.youtube.com/playlist?list={pid}"
            payload = {"kind": "playlist", "id": pid, "artist": artist_name, "title": "",
                       "album": album_title}
            results.append(self._result(label, score, payload, ".opus"))
        return results

    # ---------- job bookkeeping ----------

    def _load_jobs(self):
        try:
            jobs = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}
        for job in jobs.values():  # a download cut short by a restart cannot resume
            if job.get("state") == "downloading":
                job["state"], job["error"] = "failed", "interrupted by a restart"
        return jobs

    def _save_jobs(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.jobs))
        tmp.replace(self.state_file)

    def _job(self, handle):
        return self.jobs.get(handle.job_name or "")

    def _audio(self, job):
        folder = Path(job["dir"])
        if not folder.is_dir():
            return []
        return sorted(str(p) for p in folder.iterdir() if p.is_file() and p.suffix in AUDIO_EXTS)

    # ---------- download client ----------

    async def enqueue(self, request):
        try:
            payload = json.loads(request.payload or "{}")
        except ValueError:
            raise DownloadFailure("unreadable payload", fault="source")
        if payload.get("kind") not in ("video", "playlist") or not payload.get("id"):
            raise DownloadFailure("no YouTube id in payload", fault="source")
        name = request.job_name or f"droppedneedle-{request.task_id}"
        folder = self.root / re.sub(r"[^\w.-]", "_", name)
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DownloadFailure(f"cannot create {folder}: {exc}", fault="local") from exc
        self.jobs[name] = {"dir": str(folder), "state": "downloading", "error": "",
                           "percent": 0.0, "payload": payload, "task_id": request.task_id}
        self._save_jobs()
        asyncio.ensure_future(self._download(name))
        return TaskHandle(source=SOURCE, username="youtube", filenames=[], job_name=name,
                          plugin_token=request.payload)

    async def _download(self, name):
        job = self.jobs[name]
        payload, folder = job["payload"], Path(job["dir"])
        if payload["kind"] == "video":
            url = f"https://www.youtube.com/watch?v={payload['id']}"
            template = "%(id)s.%(ext)s"
        else:
            url = f"https://www.youtube.com/playlist?list={payload['id']}"
            template = "%(playlist_index)03d-%(id)s.%(ext)s"
        args = [
            self._ytdlp(), "--no-warnings", "--newline", "--progress",
            "-f", "251/bestaudio[acodec=opus]/140/bestaudio[ext=m4a]",
            "--no-overwrites", "--no-part", "--write-info-json",
            "--max-filesize", "200M", "--match-filter", "duration < 1800",
            "-P", str(folder), "-o", template, "-o", "infojson:meta/" + template, url,
        ]
        async with self.gate:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
                self.procs[name] = proc
                tail = []
                async for raw in proc.stdout:
                    line = raw.decode(errors="replace").strip()
                    m = re.search(r"\[download\]\s+([\d.]+)%", line)
                    if m:
                        job["percent"] = float(m.group(1))
                    tail = (tail + [line])[-3:]
                code = await proc.wait()
                self.procs.pop(name, None)
                if job["state"] == "aborted":
                    return
                if code != 0 and not list(folder.glob("*.webm")) + list(folder.glob("*.m4a")):
                    raise RuntimeError(" | ".join(tail) or f"yt-dlp exit {code}")
                await self._finish(folder, payload)
                if not self._audio(job):
                    raise RuntimeError("no audio file was produced")
                job["state"], job["percent"] = "completed", 100.0
            except Exception as exc:  # noqa: BLE001
                self.ctx.logger.warning("download %s failed: %s", name, exc)
                job["state"], job["error"] = "failed", str(exc)[:300]
            finally:
                self._save_jobs()

    async def _finish(self, folder, payload):
        """Copy Opus out of WebM into .opus with basic tags. No re-encode."""
        for webm in sorted(folder.glob("*.webm")):
            meta = {}
            info = folder / "meta" / (webm.stem + ".info.json")
            try:
                meta = json.loads(info.read_text())
            except (OSError, ValueError):
                pass
            artist = meta.get("artist") or payload.get("artist") or ""
            title = meta.get("track") or (payload.get("title") if payload["kind"] == "video" else "") or meta.get("title") or ""
            album = meta.get("album") or payload.get("album") or ""
            tags = ["-metadata", f"artist={artist}", "-metadata", f"title={title}",
                    "-metadata", f"comment=YouTube {meta.get('id', '')} (lossy Opus, not re-encoded)"]
            if album:
                tags += ["-metadata", f"album={album}"]
            if payload["kind"] == "playlist" and meta.get("playlist_index"):
                tags += ["-metadata", f"track={meta['playlist_index']}"]
            out = webm.with_suffix(".opus")
            await self._run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(webm),
                             "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1", *tags, str(out)], 120)
            webm.unlink()

    async def get_status(self, handle):
        job = self._job(handle)
        if job is None:
            raise DownloadFailure("unknown download (plugin restarted?)", fault="local")
        files = self._audio(job)
        size = sum(Path(f).stat().st_size for f in files)
        state = job["state"]
        if state == "failed":
            return DownloadTaskStatus(task_id=job["task_id"], status="failed", error=job["error"])
        if state == "aborted":
            return DownloadTaskStatus(task_id=job["task_id"], status="failed", error="aborted")
        done = state == "completed"
        return DownloadTaskStatus(
            task_id=job["task_id"], status="completed" if done else "downloading",
            files_total=max(len(files), 1), files_completed=len(files) if done else 0,
            bytes_total=size, bytes_downloaded=size, progress_percent=job.get("percent", 0.0),
            succeeded_filenames=[Path(f).name for f in files] if done else [],
            has_active_transfer=not done,
        )

    async def inspect_materialization(self, handle):
        job = self._job(handle)
        if job is None:
            return DownloadMaterialization(state="missing")
        state = {"completed": "completed", "downloading": "active"}.get(job["state"], "failed")
        return DownloadMaterialization(state=state, workspace_path=job["dir"], file_paths=self._audio(job))

    async def abort(self, handle):
        job = self._job(handle)
        if job is None:
            return False
        job["state"] = "aborted"
        proc = self.procs.pop(handle.job_name, None)
        if proc and proc.returncode is None:
            os.killpg(proc.pid, signal.SIGTERM)
        self._save_jobs()
        return True

    async def discard_client_artifacts(self, handle):
        """DroppedNeedle is done with this download: remove our own staging
        folder (only ever a folder under this plugin's downloads dir)."""
        job = self.jobs.pop(handle.job_name or "", None)
        if job is None:
            return False
        folder = Path(job["dir"]).resolve()
        if folder.parent == self.root.resolve() and folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
        self._save_jobs()
        return True
