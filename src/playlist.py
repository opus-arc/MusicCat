"""Managed Music playlists. Embedded in mcat so the installed CLI stays a single binary."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".mcat-", delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(value, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_index(path):
    try:
        value = json.loads(path.read_bytes())
        if value["schema"] != 1 or not isinstance(value["tracks"], dict):
            return None
        for track in value["tracks"].values():
            if not isinstance(track, dict) or not isinstance(track.get("metadata"), dict):
                return None
            takes = track.get("takes", [])
            if not isinstance(takes, list) or any(
                not isinstance(take, dict)
                or take.get("mode") not in ("r", "m")
                or not isinstance(take.get("files"), dict)
                for take in takes
            ):
                return None
        return value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def midi_track_ok(data):
    """Validate SMF event boundaries, running status and the final end-of-track event."""
    offset = 0
    running = None

    def variable_length():
        nonlocal offset
        result = 0
        for _ in range(4):
            if offset >= len(data):
                raise ValueError("truncated MIDI value")
            byte = data[offset]
            offset += 1
            result = (result << 7) | (byte & 127)
            if byte < 128:
                return result
        raise ValueError("invalid MIDI value")

    while offset < len(data):
        variable_length()
        if offset >= len(data):
            return False
        status = data[offset]
        if status >= 128:
            offset += 1
            running = status if status < 240 else None
        elif running is None:
            return False
        else:
            status = running
        if status < 240:
            size = 1 if status >> 4 in (12, 13) else 2
            if offset + size > len(data) or any(byte >= 128 for byte in data[offset : offset + size]):
                return False
        elif status in (0xF0, 0xF7):
            size = variable_length()
        elif status == 0xFF and offset < len(data):
            kind = data[offset]
            offset += 1
            size = variable_length()
            if kind == 0x2F:
                return size == 0 and offset == len(data)
        else:
            return False
        offset += size
    return False


def artifact_ok(path, role, spec, track):
    try:
        if (
            not path.is_file()
            or path.stat().st_size != spec["size"]
            or not spec["size"]
            or sha256(path) != spec["sha256"]
        ):
            return False
        if role == "midi":
            with path.open("rb") as f:
                magic, header_size, fmt, tracks, division = struct.unpack(">4sIHHH", f.read(14))
                if magic != b"MThd" or header_size != 6 or fmt > 2 or not tracks or not division:
                    return False
                for _ in range(tracks):
                    kind, size = struct.unpack(">4sI", f.read(8))
                    if kind != b"MTrk" or not size or size > spec["size"] - f.tell():
                        return False
                    if not midi_track_ok(f.read(size)):
                        return False
                return f.tell() == spec["size"]
        if role == "cover":
            with path.open("rb") as f:
                if f.read(2) != b"\xff\xd8" or spec["size"] < 4:
                    return False
                f.seek(-2, 2)
                return f.read(2) == b"\xff\xd9"
        if role == "score":
            return ET.parse(path).getroot().tag.split("}")[-1] in ("score-timewise", "score-partwise")
        info = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:format_tags=title,album:stream=codec_name",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        meta = json.loads(info.stdout)
        tags = {k.lower(): v for k, v in meta["format"].get("tags", {}).items()}
        return (
            any(s.get("codec_name") == {"flac": "flac", "m4a": "aac"}[role] for s in meta["streams"])
            and abs(float(meta["format"]["duration"]) - track["duration"]) <= 1.5
            and tags.get("title") == track["name"]
            and tags.get("album") == track["album"]
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        struct.error,
        ET.ParseError,
        subprocess.SubprocessError,
    ):
        return False


class Library:
    def __init__(self, root, mode, required):
        self.library = root / "Mcat Library"
        self.index = root / ".mcat-index"
        self.mode = mode
        self.required = set(required)

    def restore(self, album, path, role, spec, track):
        # Restore an identified artifact inside its album. Preserve any conflicting bytes.
        for parent, dirs, names in os.walk(self.library, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(parent) / d).is_symlink()]
            for name in names:
                source = Path(parent) / name
                if source == path or source.is_symlink():
                    continue
                if not artifact_ok(source, role, spec, track):
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                for n in range(10000):
                    dest = path if n == 0 else path.with_name(f"{path.stem} (recovered {n}){path.suffix}")
                    try:
                        os.link(source, dest)
                    except FileExistsError:
                        continue
                    except OSError:
                        try:
                            writer = dest.open("xb")
                        except FileExistsError:
                            continue
                        try:
                            with writer, source.open("rb") as src:
                                shutil.copyfileobj(src, writer)
                        except BaseException:
                            dest.unlink(missing_ok=True)
                            raise
                    spec["path"] = str(dest.relative_to(album))
                    print(f"Recovered {role}: {dest}", flush=True)
                    return True
        return False

    def verify(self, track_id):
        if not self.library.is_dir():
            return False
        candidates = set(self.index.glob("*.json")) if self.index.is_dir() else set()
        candidates.update(self.index / (p.parent.name + ".json") for p in self.library.glob("*/album.json"))
        # Prefer the independent index when the entire album directory has been renamed.
        for mirror in sorted(candidates, key=lambda path: (not path.is_file(), path.name)):
            if mirror.name.endswith(".damaged.json"):
                continue
            album = self.library / mirror.stem
            if album.is_symlink() or (album.exists() and not album.is_dir()):
                continue
            visible = album / "album.json"
            doc = read_index(mirror) or read_index(visible)
            if not doc or doc.get("folder", mirror.stem) != mirror.stem or track_id not in doc["tracks"]:
                continue
            album.mkdir(parents=True, exist_ok=True)
            self.index.mkdir(parents=True, exist_ok=True)
            with mirror.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                doc = read_index(mirror) or read_index(visible)
                if (
                    not doc
                    or doc.get("folder", mirror.stem) != mirror.stem
                    or track_id not in doc["tracks"]
                ):
                    continue
                track = doc["tracks"][track_id]
                for take in reversed(track.get("takes", [])):
                    if take["mode"] != self.mode:
                        continue
                    roles = self.required | ({"cover"} if take.get("artworkExpected") else set())
                    if not roles.issubset(take["files"]):
                        continue
                    repaired = False
                    for role in sorted(roles):
                        spec = take["files"][role]
                        if (
                            not isinstance(spec, dict)
                            or not isinstance(spec.get("path"), str)
                            or not spec["path"]
                        ):
                            break
                        relative = Path(spec["path"])
                        path = album / relative
                        if (
                            relative.is_absolute()
                            or ".." in relative.parts
                            or path.resolve() != path.absolute()
                        ):
                            break
                        if not artifact_ok(path, role, spec, track["metadata"]):
                            if not self.restore(album, path, role, spec, track["metadata"]):
                                break
                            repaired = True
                    else:
                        if repaired or read_index(mirror) != doc:
                            atomic_json(mirror, doc)
                        if repaired or read_index(visible) != doc:
                            atomic_json(visible, doc)
                        return True
        return False


def download_signature(t):
    """Music must publish a file track, backed by a nonempty local asset."""
    if t["kind"] != "fileTrack" or not t["path"]:
        return None
    path = Path(t["path"])
    try:
        if path.is_file():
            st = path.stat()
            if not st.st_size or st.st_size < (t.get("size") or 0):
                return None
            return (str(path), st.st_size, st.st_mtime_ns)
        if path.suffix.lower() != ".movpkg" or not path.is_dir():
            return None
        # Music exposes HLS packages as directories. A package stub is not ready.
        for manifest in path.rglob("*.m3u8"):
            if manifest.stat().st_size > 8 * 1024 * 1024:
                continue
            # Music terminates some downloaded HLS manifests with a NUL byte.
            lines = [line.strip() for line in manifest.read_text().rstrip("\x00\r\n").splitlines()]
            times = [float(x.split(":", 1)[1].split(",")[0]) for x in lines if x.startswith("#EXTINF:")]
            if (
                "#EXT-X-ENDLIST" not in lines
                or not times
                or abs(sum(times) - t["seconds"]) > max(2, t["seconds"] * 0.01)
            ):
                continue
            # Published Apple packages also name the exact initialization and media fragments.
            descriptor = manifest.parent / "StreamInfoBoot.xml"
            if descriptor.exists():
                if descriptor.stat().st_size > 8 * 1024 * 1024:
                    continue
                stream = ET.parse(descriptor).getroot()
                if stream.findtext("{*}Complete") != "YES":
                    continue
                segments = stream.findall(".//{*}ISEG") + stream.findall(".//{*}SEG")
                if not segments or any(
                    not part.get("PATH")
                    or Path(part.get("PATH")).name != part.get("PATH")
                    or (manifest.parent / part.get("PATH")).stat().st_size != int(part.get("Len", -1))
                    for part in segments
                ):
                    continue
            segs = [p.stat() for p in manifest.parent.glob("*.frag")]
            if len(segs) < len(times) or any(s.st_size == 0 for s in segs):
                continue
            ranges = [
                int(line.split(":", 1)[1].split("@")[0])
                for line in lines
                if line.startswith("#EXT-X-BYTERANGE:")
            ]
            size = sum(s.st_size for s in segs)
            if not ranges or (
                len(ranges) == len(times) and sorted(ranges) == sorted(s.st_size for s in segs)
            ):
                return (str(path), size, max(s.st_mtime_ns for s in segs))
    except (OSError, UnicodeError, ValueError, ET.ParseError):
        pass
    return None


class Music:
    def __init__(self, script):
        self.script = script
        self.source = None

    def __call__(self, action, **args):
        if self.source:
            args["source"] = self.source
        command = [
            "/usr/bin/osascript", "-l", "JavaScript", "-e", self.script, action, json.dumps(args, ensure_ascii=False)
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired as error:
            target = args.get("id") or args.get("pid") or args.get("name") or ""
            raise RuntimeError(f"Music timed out after {error.timeout}s during {action} {target}".rstrip()) from None
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Music automation failed")
        value = json.loads(result.stdout)
        if action == "source":
            self.source = value["pid"]
        return value


def music_session_locked():
    try:
        registry = subprocess.check_output(
            ["/usr/sbin/ioreg", "-a", "-n", "Root", "-d", "1", "-k", "IOConsoleUsers"],
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        root = plistlib.loads(registry)
        entries = root if isinstance(root, list) else [root]
        return any(
            session.get("kCGSSessionUserIDKey") == os.getuid()
            and session.get("kCGSSessionOnConsoleKey")
            and session.get("CGSSessionScreenIsLocked") is True
            for entry in entries
            for session in entry.get("IOConsoleUsers", [])
        )
    except (OSError, subprocess.SubprocessError, ValueError, plistlib.InvalidFileException):
        # The native action still checks the Music window and selected track.
        return False


def requirements(mode):
    if mode == "m":
        return {"midi"}
    roles = {"m4a", "flac"}
    if shutil.which("transkun") and os.getenv("MUSICCAT_DISABLE_TRANSKUN") != "1":
        roles.add("midi")
        disabled = os.getenv("MUSICCAT_DISABLE_MIDISCRIBE", os.getenv("MUSICCAT_DISABLE_MIDI2SCORE"))
        if disabled != "1" and shutil.which("midiscribe"):
            if subprocess.run(["midiscribe", "--status"], capture_output=True, timeout=20).returncode == 0:
                roles.add("score")
    return roles


def capture(binary, root, device, mode, music, active, t):
    read_fd, write_fd = os.pipe()
    try:
        proc = subprocess.Popen(
            [binary, "--playlist-worker", mode, t["id"], str(write_fd), str(root), device, t["path"]],
            pass_fds=(write_fd,),
            start_new_session=True,
        )
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)

    def wait_message(expected, seconds):
        value = os.read(read_fd, 1) if select.select([read_fd], [], [], seconds)[0] else b""
        if not value or value not in expected:
            raise RuntimeError(
                "capture did not report " + ("ready" if expected == b"R" else "track completion")
            )
        return value

    try:
        wait_message(b"R", 35)
        music("play", **active, id=t["id"])
        boundary = wait_message(b"DF", max(60, t["seconds"] + 65))
        successor = os.read(read_fd, 32).decode("ascii").strip()
        stopped = music("stop", **active, id=t["id"], successor=successor, naturalEnd=boundary == b"D")
        if stopped == "autoplay":
            print(f"Stopped Music AutoPlay after {t['id']}", flush=True)
        if proc.wait(timeout=4 * 3600) != 0:
            raise RuntimeError("recording worker failed")
    finally:
        os.close(read_fd)
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            proc.wait()
        music("stop", **active, id=t["id"])


class Playlist:
    def __init__(self, root, source, mode, batch, music, library, recorder):
        self.music, self.library, self.record = music, library, recorder
        self.batch = batch
        self.path = root / ".mcat-queues" / (source["pid"] + "-" + mode + ".json")
        self.j = (
            json.loads(self.path.read_bytes())
            if self.path.exists()
            else {
                "source": source["pid"],
                "mode": mode,
                "owned": {},
                "active": None,
                "failures": {},
                "pending": [],
            }
        )
        if self.j["source"] != source["pid"] or self.j["mode"] != mode:
            raise ValueError("journal identity mismatch")
        self.ids = list(dict.fromkeys(source["ids"]))
        self.tries = {}
        self.last_error = {}
        self.j["sourceOrder"] = source["ids"]

    def save(self):
        atomic_json(self.path, self.j)

    def failed(self, ident, reason):
        self.tries[ident] = self.tries.get(ident, 0) + 1
        self.last_error[ident] = str(reason)
        self.j["failures"][ident] = {"attemptsThisRun": self.tries[ident], "reason": str(reason)}
        print(f"Retry at end: {ident}: {reason}", file=sys.stderr, flush=True)

    def dispose_list(self):
        active = self.j["active"]
        if active:
            self.music("stop", **active)
            self.music("delete", **active)
            self.j["active"] = None
            self.save()

    def remember_download(self, ident, track, signature):
        owned = self.j["owned"].get(ident)
        if signature and owned is not None and not owned.get("path"):
            owned["path"] = track["path"]
            self.save()

    def evict(self, ident, active):
        owned = self.j["owned"].get(ident)
        if owned is None:
            return
        original = owned.get("path")
        while True:
            status = self.music("status", id=ident, **active)
            if status["kind"] in ("sharedTrack", "URLTrack", "urlTrack") and not status["path"]:
                break
            if not original or not status["path"] or status["path"] != original:
                raise RuntimeError(f"download identity changed for {ident}; cleanup saved for inspection")
            if music_session_locked():
                reason = "Mac locked. Waiting to remove this download after unlock."
                self.j["failures"][ident] = {"stage": "waitingForUnlock", "reason": reason}
                self.save()
                print(f"{ident}: {reason} Ctrl-C saves progress.", flush=True)
                while music_session_locked():
                    time.sleep(3)
                continue  # The download or the user's recordings may have changed while we waited.
            if not self.library.verify(ident):
                self.failed(ident, "recording changed before download removal")
                self.save()
                return
            if self.music("state") == "playing":
                raise RuntimeError("Pause or stop Music before resuming download cleanup")
            try:
                self.music("evict", **active, id=ident, path=original)
            except (RuntimeError, subprocess.SubprocessError):
                if music_session_locked():
                    continue
                raise
            break
        for _ in range(20):
            status = self.music("status", id=ident, **active)
            if (
                status["kind"] in ("sharedTrack", "URLTrack", "urlTrack")
                and not status["path"]
                and (not original or not Path(original).exists())
            ):
                print(f"Removed verified download: {ident}", flush=True)
                del self.j["owned"][ident]
                self.j["failures"].pop(ident, None)
                self.save()
                return
            time.sleep(0.5)
        raise RuntimeError(f"Music has not confirmed removal of {ident}; cleanup remains pending")

    def run_batch(self, ids):
        info, batch_ids = {}, []
        for ident in ids:
            try:
                t = self.music("status", id=ident)
                if t["id"] != ident:
                    raise ValueError("Music returned another track")
                if not isinstance(t["seconds"], (int, float)) or t["seconds"] <= 0:
                    raise ValueError("track has no duration")
                info[ident] = t
                batch_ids.append(ident)
            except (RuntimeError, ValueError, subprocess.SubprocessError) as e:
                self.failed(ident, e)
        if not batch_ids:
            return
        print("Buffer: " + " / ".join(info[i]["title"] for i in batch_ids), flush=True)
        active = {"token": uuid.uuid4().hex, "pid": None}
        self.j["active"] = active
        self.save()
        active["pid"] = self.music("create", **active)
        self.save()
        try:
            if self.music("fill", **active, ids=batch_ids) != batch_ids:
                raise RuntimeError("buffer does not match requested order")
        except (RuntimeError, subprocess.SubprocessError) as e:
            for i in batch_ids:
                self.failed(i, e)
            self.dispose_list()
            return
        todo = []
        missing = []
        for ident in batch_ids:
            track = info[ident]
            downloaded = download_signature(track)
            self.remember_download(ident, track, downloaded)
            if self.library.verify(ident):
                continue
            if not downloaded:
                if (
                    track["kind"] in ("sharedTrack", "URLTrack", "urlTrack")
                    and not track["path"]
                    and track["cloud"] in ("subscription", "purchased", "matched", "uploaded")
                ):
                    self.j["owned"].setdefault(ident, {"path": None})
                    missing.append(ident)
                elif track["kind"] != "fileTrack" or not track["path"] or not Path(track["path"]).exists():
                    self.failed(ident, "Music has no downloadable asset or its local file is missing")
                    continue
            todo.append(ident)
        watch_errors = False
        if missing:
            # Commit ownership before the download Apple event, including on interruption.
            self.save()
            try:
                receipt = self.music("download", **active, ids=missing)
                watch_errors = isinstance(receipt, dict) and receipt.get("watchErrors")
            except (RuntimeError, subprocess.SubprocessError) as error:
                for ident in missing:
                    self.failed(ident, error)
                    todo.remove(ident)
        ready, last = set(), {}
        waiting = set(todo)
        deadline = time.monotonic() + 300
        while waiting and time.monotonic() < deadline:
            if watch_errors and waiting.intersection(missing):
                try:
                    # Keep the submitted set intact: a blank filename cannot identify one of several requests.
                    failure = self.music("downloadFailure", **active, ids=missing)
                except (RuntimeError, subprocess.SubprocessError):
                    watch_errors = False
                else:
                    if failure and failure["id"] in waiting:
                        ident = failure["id"]
                        if self.j["owned"].get(ident) == {"path": None}:
                            del self.j["owned"][ident]
                            self.failed(ident, "Music download failed: " + failure["reason"])
                            waiting.remove(ident)
                            self.save()
            for ident in list(waiting):
                try:
                    track = self.music("status", id=ident, **active)
                    if track["id"] != ident:
                        raise RuntimeError("Music returned another track while checking the download")
                except (RuntimeError, subprocess.SubprocessError) as error:
                    self.failed(ident, error)
                    waiting.remove(ident)
                    continue
                info[ident] = track
                current = download_signature(track)
                if current and current == last.get(ident):
                    ready.add(ident)
                    waiting.remove(ident)
                last[ident] = current
                self.remember_download(ident, track, current)
            if waiting:
                time.sleep(1)
        for i in todo:
            if i not in ready:
                if i not in self.last_error:
                    self.failed(i, "download did not finish")
                continue
            try:
                self.record(active, info[i])
            except (RuntimeError, subprocess.SubprocessError) as e:
                self.failed(i, e)
        # Finish the entire buffer audit before the first download is removed.
        verified = []
        for ident in batch_ids:
            if self.library.verify(ident):
                self.j["failures"].pop(ident, None)
                verified.append(ident)
            elif ident not in self.last_error:
                self.failed(ident, "required recording artifacts missing or damaged")
        self.save()
        self.finish_cleanup(verified, active)
        self.dispose_list()

    def finish_cleanup(self, verified, active):
        for ident in verified:
            try:
                self.evict(ident, active)
            except (RuntimeError, subprocess.SubprocessError) as error:
                self.j["failures"][ident] = {"stage": "removeDownload", "reason": str(error)}
                self.save()
                raise

    def run(self):
        active = self.j["active"]
        if active:
            cleanup = [
                ident for ident, failure in self.j["failures"].items()
                if ident in self.j["owned"] and failure.get("stage") in ("removeDownload", "waitingForUnlock")
            ]
            if cleanup:
                members = self.music("members", **active)
                self.finish_cleanup([i for i in cleanup if i in members and self.library.verify(i)], active)
            self.dispose_list()
        waiting = list(dict.fromkeys(self.j["pending"] + self.ids + list(self.j["owned"])))
        pending = deque(
            i
            for i in waiting
            if (i in self.ids or i in self.j["owned"])
            and (i in self.j["owned"] or not self.library.verify(i))
        )
        if pending and self.music("state") == "playing":
            raise RuntimeError(
                "Pause or stop the current Music playback before starting a managed playlist"
            )
        while pending:
            free = self.batch - len(self.j["owned"])
            if free <= 0:
                # Finish already-held downloads before admitting another batch.
                ids = [i for i in pending if i in self.j["owned"]][: self.batch]
                if not ids:
                    break
                for i in ids:
                    pending.remove(i)
            else:
                ids = [pending.popleft() for _ in range(min(free, len(pending)))]
            self.j["pending"] = ids + list(pending)
            self.save()
            self.last_error.clear()
            self.run_batch(ids)
            for i in ids:
                if i in self.j["failures"] and self.tries.get(i, 0) < 3:
                    pending.append(i)
            self.j["pending"] = list(pending)
            self.save()
        missing = [i for i in self.ids if not self.library.verify(i)]
        self.j["pending"] = list(dict.fromkeys(missing + list(self.j["owned"])))
        self.j["failures"] = {
            i: reason for i, reason in self.j["failures"].items() if i in self.j["pending"]
        }
        self.save()
        if self.j["pending"]:
            raise RuntimeError(
                f"{len(self.j['pending'])} tracks still pending; resume using the same playlist. Journal: {self.path}"
            )
        print(f"Verified {len(self.ids)} tracks. {self.path}", flush=True)


def main(argv):
    binary, output, device, mode, name, batch, script = argv
    root = Path(output).resolve()
    music = Music(script)
    lockdir = Path.home() / "Library/Application Support/MusicCat"
    lockdir.mkdir(parents=True, exist_ok=True)
    with (lockdir / "playlist.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another managed playlist is running")
        source = music("source", name=name)
        library = Library(root, mode, requirements(mode))
        controller = Playlist(
            root,
            source,
            mode,
            int(batch),
            music,
            library,
            lambda active, t: capture(binary, root, device, mode, music, active, t),
        )
        try:
            controller.run()
        finally:
            if controller.j["active"]:
                unwinding = sys.exc_info()[0] is not None
                try:
                    music("stop", **controller.j["active"])
                except (RuntimeError, subprocess.SubprocessError) as error:
                    if not unwinding:
                        raise
                    print(f"Could not stop the active Music buffer: {error}", file=sys.stderr)


if __name__ == "__main__":

    def interrupted(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        print("Playlist interrupted. Run the same command to resume.", file=sys.stderr)
        sys.exit(130)
    except Exception as error:
        print("mcat:", error, file=sys.stderr)
        sys.exit(1)
