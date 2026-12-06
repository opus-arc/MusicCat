"""Read-only mobile catalogue of a MusicCat library, with bBpl piano playback."""

import argparse
import fcntl
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

import mido
from live_preview import LivePreview, playlist


STATIC = Path(__file__).resolve().parent
ASSETS = {"": ("index.html", "text/html; charset=utf-8"),
          "library.css": ("library.css", "text/css; charset=utf-8"),
          "library.js": ("library.js", "text/javascript; charset=utf-8")}
MIB = 1024 ** 2


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stamp(path):
    if path is not None and not path.is_symlink():
        try:
            st = path.stat()
            if path.is_file():
                return st.st_ino, st.st_size, st.st_mtime_ns
        except OSError:
            pass
    return None


def key(text):
    return digest(unicodedata.normalize("NFC", text).encode())[:32]


def first(value):
    return str(next(iter(value), "")) if isinstance(value, list) else str(value or "")


@dataclass
class Track:
    path: Path
    sha: str
    info: dict


@dataclass
class Album:
    signature: tuple
    info: dict
    tracks: list
    cover: Path
    parsed: dict


class Catalogue:
    def __init__(self, root, cache, interval=5, ffprobe=None):
        self.root, self.cache, self.interval = root, cache, interval
        self.ffprobe = ffprobe
        self.lock = threading.Lock()
        self.next_scan = 0
        self.albums = {}
        self.tracks = {}
        self.covers = {}
        self.body = b""
        self.etag = ""
        self.durations = sqlite3.connect(cache / ".midi-lengths.sqlite3", check_same_thread=False)
        self.durations.execute("CREATE TABLE IF NOT EXISTS durations (sha TEXT PRIMARY KEY, seconds REAL NOT NULL)")

    def parse_midi(self, path):
        data = path.read_bytes()
        sha = digest(data)
        cached = self.durations.execute("SELECT seconds FROM durations WHERE sha = ?", (sha,)).fetchone()
        if cached:
            return sha, cached[0]
        midi = mido.MidiFile(file=io.BytesIO(data))
        seconds = midi.length
        if not math.isfinite(seconds) or seconds <= 0 or not any(
                m.type == "note_on" and m.velocity for part in midi.tracks for m in part):
            raise ValueError("no playable MIDI notes")
        self.durations.execute("INSERT OR REPLACE INTO durations VALUES (?, ?)", (sha, seconds))
        return sha, seconds

    def legacy_tags(self, path):
        if not self.ffprobe or not stamp(path):
            return {}
        try:
            raw = subprocess.check_output([self.ffprobe, "-v", "error", "-show_entries",
                                          "format_tags=title,artist,album_artist,composer,date,track,disc",
                                          "-of", "json", path], stderr=subprocess.DEVNULL, timeout=4)
            tags = json.loads(raw).get("format", {}).get("tags", {})
            def number(field):
                value = str(tags.get(field, "")).split("/")[0]
                return int(value) if value.isdecimal() else 0

            return dict(name=tags.get("title"), artist=tags.get("artist"), albumArtist=tags.get("album_artist"),
                        composer=tags.get("composer"), year=str(tags.get("date", ""))[:4],
                        trackNumber=number("track"), discNumber=number("disc"))
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}

    def cover(self, folder, source, signature):
        if source is None:
            return None
        if source.name != "Icon\r":
            return source
        # Early albums can have only a custom Finder icon. Its resource fork
        # contains the original ICNS family written by Finder.
        target = self.cache / (key(folder.name + repr(signature)) + ".jpg")
        if target.is_file():
            return target
        try:
            with (source / "..namedfork/rsrc").open("rb") as f:
                data = f.read(12 * MIB)
            pos = data.find(b"icns")
            length = int.from_bytes(data[pos + 4:pos + 8], "big")
            if pos < 0 or length < 16 or pos + length > len(data):
                return None
            with tempfile.TemporaryDirectory(dir=self.cache) as tmp:
                icon = Path(tmp) / "cover.icns"
                icon.write_bytes(data[pos:pos + length])
                jpg = Path(tmp) / "art.jpg"
                subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-Z", "640",
                                str(icon), "--out", str(jpg)], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                os.replace(jpg, target)
            return target
        except (OSError, subprocess.SubprocessError):
            return None

    def scan_album(self, folder, now):
        midi_dir = folder / "midi"
        candidates = [folder]
        if midi_dir.is_dir() and not midi_dir.is_symlink():
            candidates.append(midi_dir)
        files = sorted((f, st) for parent in candidates for f in parent.iterdir()
                       if not f.name.startswith(".") and f.suffix.lower() in (".mid", ".midi")
                       and (st := stamp(f)))
        if not files:
            return None
        manifest = folder / "album.json"
        art = next((p for name in ("Cover.jpg", "Cover.jpeg", "Cover.png", "cover.jpg", "Icon\r")
                    for parent in reversed(candidates) if stamp(p := parent / name)), None)
        mstat, astat = stamp(manifest), stamp(art)
        # Files predating manifests or imported independently can be indexed
        # once stable. A committed take always has to match its manifest.
        stable = [(f, st, now - st[2] / 1e9 >= 8) for f, st in files]
        old_audio = tuple(stamp(folder / (f.stem + ".m4a")) for f, _ in files) if not mstat else ()
        signature = (mstat, art, astat, stable, old_audio)
        old = self.albums.get(folder)
        if old and old.signature == signature:
            return old
        try:
            doc = json.loads(manifest.read_bytes()) if mstat else {}
        except (ValueError, OSError):
            return old
        if not isinstance(doc, dict) or not isinstance(doc.get("tracks", {}), dict):
            return old
        by_file = {}
        for track in doc.get("tracks", {}).values():
            if not isinstance(track, dict) or not isinstance(track.get("takes", []), list):
                continue
            for take in track.get("takes", []):
                if not isinstance(take, dict) or not isinstance(take.get("files"), dict):
                    continue
                midi = take["files"].get("midi", {})
                if isinstance(midi, dict) and isinstance(midi.get("path"), str):
                    meta = track.get("metadata")
                    by_file[unicodedata.normalize("NFC", midi["path"])] = (meta if isinstance(meta, dict) else {}, midi)
        album_id = key(folder.name)
        tracks, signatures = [], {}
        legacy_artist = legacy_year = ""
        for path, st, settled in stable:
            relative = unicodedata.normalize("NFC", path.relative_to(folder).as_posix())
            meta, expected = by_file.get(relative, ({}, {}))
            if not expected and not settled:
                continue
            if old and old.parsed.get(path, (None,))[0] == st:
                parsed = old.parsed[path][1]
            else:
                try:
                    parsed = self.parse_midi(path)
                except (ValueError, OSError, EOFError, IndexError, KeyError, OverflowError, struct.error):
                    continue
            sha, seconds = parsed
            if expected and (expected.get("sha256", sha) != sha or expected.get("size", st[1]) != st[1]):
                continue
            if not meta:
                meta = self.legacy_tags(folder / (path.stem + ".m4a"))
                legacy_artist = legacy_artist or meta.get("albumArtist") or ""
                legacy_year = legacy_year or meta.get("year") or ""
            signatures[path] = st, parsed
            track_id = key(folder.name + "/" + relative)
            info = dict(id=track_id, album=album_id, version=sha, title=meta.get("name") or path.stem,
                        artist=first(meta.get("artist")), composer=first(meta.get("composer")),
                        disc=meta.get("discNumber") or 0, number=meta.get("trackNumber") or 0,
                        seconds=round(seconds, 2), added=st[2] // 1_000_000)
            tracks.append(Track(path, sha, info))
        if not tracks:
            return None
        tracks.sort(key=lambda t: (t.info["disc"], t.info["number"], t.info["title"].casefold()))
        cover = self.cover(folder, art, astat)
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        info = dict(id=album_id, title=doc.get("album") or folder.name,
                    artist=first(doc.get("folderAlbumArtist") or meta.get("albumArtist") or meta.get("artist"))
                    or legacy_artist or next((t.info["artist"] for t in tracks if t.info["artist"]), ""),
                    year=first(meta.get("year")) or legacy_year, count=len(tracks),
                    cover=key(repr(astat)) if cover else "", added=max(t.info["added"] for t in tracks))
        return Album(signature, info, tracks, cover, signatures)

    def refresh(self):
        with self.lock:
            if time.monotonic() < self.next_scan:
                return
            albums = {}
            for folder in self.root.iterdir():
                if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
                    continue
                try:
                    album = self.scan_album(folder, time.time())
                except FileNotFoundError:
                    continue
                if album:
                    albums[folder] = album
            if not self.body or albums.keys() != self.albums.keys() or any(
                    value is not self.albums.get(k) for k, value in albums.items()):
                tracks = {t.info["id"]: t for a in albums.values() for t in a.tracks}
                payload = {"albums": sorted((a.info for a in albums.values()), key=lambda a: -a["added"]),
                           "tracks": [t.info for t in tracks.values()]}
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                self.body, self.etag = body, digest(body)
                self.tracks = tracks
                self.covers = {a.info["id"]: (a.info["cover"], a.cover) for a in albums.values() if a.cover}
                self.albums = albums
            self.durations.commit()
            self.next_scan = time.monotonic() + self.interval


class PlaybackError(Exception):
    pass


class Renders:
    def __init__(self, cache, bbpl, ffmpeg, limit=192 * MIB):
        self.cache, self.bbpl, self.ffmpeg, self.limit = cache, bbpl, ffmpeg, limit
        self.engine = digest(bbpl.read_bytes()) + ":aac-lc-160k-44100-v1"
        self.jobs = {}
        self.lock = threading.Lock()
        self.pending = queue.Queue(maxsize=5)
        self.cache_lock = (cache / ".renderer.lock").open("a")
        fcntl.flock(self.cache_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for stale in cache.glob("work-*"):
            if stale.is_dir() and not stale.is_symlink():
                shutil.rmtree(stale)
        for directory in cache.glob("*.hls"):
            if b"#EXT-X-ENDLIST" not in (playlist(directory) or b""):
                shutil.rmtree(directory)
        threading.Thread(target=self.run, daemon=True, name="bBpl").start()

    def path(self, track):
        return self.cache / (digest((self.engine + track.sha).encode()) + ".m4a")

    def get(self, track, start=False, live=False):
        path = self.path(track)
        with self.lock:
            if path.is_file():
                if start:
                    path.touch()
                return "ready", "", None
            job = self.jobs.get(path)
            if job and job["state"] == "error" and start and time.monotonic() - job["ended"] > 3:
                del self.jobs[path]
                job = None
            if not job and start:
                directory = path.with_suffix(".hls")
                if directory.exists() and b"#EXT-X-ENDLIST" not in (playlist(directory) or b""):
                    shutil.rmtree(directory)
                job = dict(state="queued", message="", event=threading.Event(), want_live=live)
                try:
                    self.pending.put_nowait((track, path, job))
                except queue.Full:
                    raise PlaybackError("试听队列已满，请稍后再试。")
                self.jobs[path] = job
            elif job and live:
                job["want_live"] = True
            return (job["state"], job["message"], job["event"]) if job else ("cold", "", None)

    def prune(self, keep):
        entries = sorted((p for p in self.cache.glob("*.m4a") if p != keep),
                         key=lambda p: p.stat().st_mtime)
        size = keep.stat().st_size + sum(p.stat().st_size for p in entries)
        dirs = sorted(self.cache.glob("*.hls"), key=lambda p: p.stat().st_mtime)
        sizes = {d: sum(p.stat().st_size for p in d.iterdir() if p.is_file()) for d in dirs}
        size += sum(sizes.values())
        for directory in dirs:
            if size <= self.limit:
                break
            # A phone may still be listening to the early segments after the
            # full M4A became available. Active readers refresh the directory.
            if directory != keep.with_suffix(".hls") and time.time() - directory.stat().st_mtime > 120:
                shutil.rmtree(directory)
                size -= sizes[directory]
        for p in entries:
            if size <= self.limit:
                break
            size -= p.stat().st_size
            p.unlink()

    def render(self, track, target):
        need = int((track.info["seconds"] + 12) * 450000) + 64 * MIB
        if shutil.disk_usage(self.cache).free < 2 * 1024 * MIB + need:
            raise PlaybackError("磁盘空间暂时不足，请稍后重试。")
        with tempfile.TemporaryDirectory(dir=self.cache, prefix="work-") as work:
            folder = Path(work)
            midi = folder / "performance.mid"
            data = track.path.read_bytes()
            if digest(data) != track.sha:
                raise PlaybackError("馆藏文件刚刚更新，请重新选择曲目。")
            midi.write_bytes(data)
            directory = target.with_suffix(".hls")
            complete_stream = b"#EXT-X-ENDLIST" in (playlist(directory) or b"")
            # A Safari listener can join a render first requested by another
            # browser. Both listeners share exactly one piano performance.
            preview = None if complete_stream else LivePreview(folder, directory, self.ffmpeg)
            if preview:
                preview.start()
            exported = False
            try:
                subprocess.run(["/usr/bin/nice", "-n", "12", self.bbpl, "-e", midi, "-o", folder],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               stdin=subprocess.DEVNULL, cwd=folder, timeout=max(180, track.info["seconds"] * 2))
                exported = True
            finally:
                if preview:
                    preview.finish(exported)
            out = folder / "preview.m4a"
            subprocess.run(["/usr/bin/nice", "-n", "12", self.ffmpeg, "-nostdin", "-loglevel", "error",
                            "-i", folder / "performance.wav", "-map", "0:a:0", "-map_metadata", "-1",
                            "-c:a", "aac", "-aac_coder", "twoloop", "-threads", "1", "-ar", "44100",
                            "-b:a", "160k", "-movflags", "+faststart", out], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=max(120, track.info["seconds"]))
            if out.stat().st_size < 512:
                raise PlaybackError("试听文件不完整，请重试。")
            with self.lock:
                os.replace(out, target)
                if preview and not self.jobs[target]["want_live"]:
                    shutil.rmtree(directory, ignore_errors=True)
                self.prune(target)

    def run(self):
        while True:
            track, path, job = self.pending.get()
            with self.lock:
                job["state"] = "rendering"
            try:
                self.render(track, path)
                with self.lock:
                    self.jobs.pop(path, None)
            except Exception as exc:
                logging.exception("bBpl render failed for %s", track.info["id"])
                with self.lock:
                    job.update(state="error", ended=time.monotonic(),
                               message=str(exc) if isinstance(exc, PlaybackError) else "bBpl 渲染失败，请重试。")
                    for k in list(self.jobs):
                        if self.jobs[k].get("ended", float("inf")) < time.monotonic() - 600:
                            del self.jobs[k]
            finally:
                job["event"].set()
                self.pending.task_done()


def byte_range(header, size):
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not m or not any(m.groups()) or size <= 0:
        raise ValueError()
    left, right = m.groups()
    if not left:
        if int(right) == 0:
            raise ValueError()
        return max(0, size - int(right)), size - 1
    start, end = int(left), min(int(right), size - 1) if right else size - 1
    if start > end:
        raise ValueError()
    return start, end


class Handler(BaseHTTPRequestHandler):
    server_version = "McatLibrary"

    def log_request(self, code="-", size="-"):
        if isinstance(code, int) and code >= 500:
            super().log_request(code, size)

    def headers_for(self, code, mime, size, cache="no-store", **extra):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for name, value in extra.items():
            self.send_header(name, str(value))
        self.end_headers()

    def data(self, body, code=200, mime="application/json", **opts):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.headers_for(code, mime, len(body), **opts)
        if self.command != "HEAD":
            self.wfile.write(body)

    def redirect(self, url):
        self.headers_for(302, "text/plain", 0, Location=url)

    def file(self, path, mime, ranges=False, cache="private, max-age=3600"):
        with path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            start, end = 0, size - 1
            hdr = {"Accept-Ranges": "bytes"} if ranges else {}
            partial = ranges and self.headers.get("Range")
            if partial:
                try:
                    start, end = byte_range(partial, size)
                except ValueError:
                    self.headers_for(416, mime, 0, **{"Content-Range": f"bytes */{size}"})
                    return
                hdr["Content-Range"] = f"bytes {start}-{end}/{size}"
            self.headers_for(206 if partial else 200, mime, end - start + 1, cache, **hdr)
            if self.command != "HEAD":
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    part = f.read(min(128 * 1024, remaining))
                    if not part:
                        break
                    self.wfile.write(part)
                    remaining -= len(part)

    def serve(self):
        url = urlsplit(self.path).path
        site, renders = self.server.catalogue, self.server.renders
        if self.command == "POST" and not url.startswith("/prepare/"):
            return self.data({"error": "未找到"}, 404)
        if url.startswith("/") and url[1:] in ASSETS:
            item, mime = ASSETS[url[1:]]
            return self.file(STATIC / item, mime, cache="no-cache")
        if url == "/api/library":
            site.refresh()
            with site.lock:
                body, tag = site.body, '"' + site.etag + '"'
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "private, no-cache")
                return self.end_headers()
            return self.data(body, cache="private, no-cache", ETag=tag)
        match = re.fullmatch(r"/(cover|listen|start|midi|status|prepare|hls)/([a-f0-9]{32})/"
                             r"([a-f0-9]{32,64})(?:/(index\.m3u8|s[0-9]{6}\.ts))?", url)
        if not match:
            return self.data({"error": "未找到"}, 404)
        kind, ident, version, part = match.groups()
        if (kind == "hls") != bool(part):
            return self.data({"error": "未找到"}, 404)
        site.refresh()
        if kind == "cover":
            entry = site.covers.get(ident)
            if entry and entry[0] == version:
                cover = entry[1]
                return self.file(cover, "image/png" if cover.suffix.lower() == ".png" else "image/jpeg")
        else:
            track = site.tracks.get(ident)
            if track and track.sha == version:
                if kind == "midi":
                    data = track.path.read_bytes()
                    if digest(data) != track.sha:
                        return self.data({"error": "馆藏文件已更新"}, 409)
                    filename = quote(track.path.name, safe="")
                    return self.data(data, mime="audio/midi", **{
                        "Content-Disposition": f"attachment; filename=\"performance.mid\"; filename*=UTF-8''{filename}"})
                if kind == "status":
                    state, message, _ = renders.get(track)
                    return self.data({"state": state, "message": message})
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    return self.data({"error": "请从馆藏页面播放"}, 403)
                if kind == "prepare":
                    if self.command != "POST":
                        return self.data({"error": "需要点播请求"}, 405, Allow="POST")
                    state, message, _ = renders.get(track, start=True)
                    return self.data({"state": state, "message": message}, 200 if state == "ready" else 202)
                directory = renders.path(track).with_suffix(".hls")
                if kind == "hls":
                    if not directory.is_dir():
                        return self.data({"error": "请重新打开试听"}, 404)
                    os.utime(directory)
                    if part == "index.m3u8":
                        body = playlist(directory)
                        if not body:
                            return self.data({"error": "试听尚未就绪"}, 503)
                        return self.data(body, mime="application/vnd.apple.mpegurl")
                    return self.file(directory / part, "video/mp2t", ranges=True)
                state, message, event = renders.get(track, start=True, live=kind == "start")
                if kind == "start":
                    tail = "/" + ident + "/" + version
                    until = time.monotonic() + max(300, track.info["seconds"] * 3 + 180)
                    while state in ("queued", "rendering") and time.monotonic() < until:
                        if playlist(directory):
                            return self.redirect("/hls" + tail + "/index.m3u8")
                        event.wait(0.15)
                        state, message, _ = renders.get(track)
                    if state == "ready":
                        return self.redirect("/listen" + tail)
                    raise PlaybackError(message or "请重新打开试听。")
                if state in ("queued", "rendering"):
                    if not event.wait(timeout=max(300, track.info["seconds"] * 3 + 180)):
                        raise PlaybackError("渲染仍在进行，请稍后重试。")
                    state, message, _ = renders.get(track)
                if state == "ready":
                    return self.file(renders.path(track), "audio/mp4", ranges=True, cache="private, no-cache")
                raise PlaybackError(message or "请重新选择曲目。")
        self.data({"error": "该项目已移出馆藏或已更新"}, 404)

    def do_GET(self):
        try:
            self.serve()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except FileNotFoundError:
            self.data({"error": "文件已更新"}, 404)
        except PlaybackError as exc:
            self.data({"error": str(exc)}, 503)

    do_HEAD = do_GET
    do_POST = do_GET


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--cache", type=Path, default=Path.home() / "Library/Caches/org.opusarc.mcat-library")
    parser.add_argument("--bbpl", type=Path, default=shutil.which("bbpl"))
    parser.add_argument("--ffmpeg", type=Path, default=shutil.which("ffmpeg"))
    args = parser.parse_args()
    if not args.library.is_dir() or not args.bbpl or not args.ffmpeg:
        parser.error("An existing MusicCat library, bBpl and ffmpeg are required")
    for folder in ("covers", "audio"):
        (args.cache / folder).mkdir(mode=0o700, parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    ffprobe = args.ffmpeg.parent / "ffprobe"
    server.catalogue = Catalogue(args.library.resolve(), args.cache / "covers",
                                 ffprobe=ffprobe if ffprobe.is_file() else None)
    server.renders = Renders(args.cache / "audio", args.bbpl.resolve(), args.ffmpeg.resolve())
    server.serve_forever()


if __name__ == "__main__":
    main()
