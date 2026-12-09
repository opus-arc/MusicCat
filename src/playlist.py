"""Managed Music playlists. Embedded in mcat so the installed CLI stays a single binary."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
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
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from itertools import islice
from threading import Event
from midi_input import prepare_midi_audio


class ControllerStatus:
    """Activity from the controller thread and verified progress are distinct signals."""

    def __init__(self):
        self.fd = None
        self.next_heartbeat = 0
        self.verified = False

    def send(self, value=b"H", *, force=False):
        if self.fd is None or (value == b"." and self.verified):
            return
        now = time.monotonic()
        if value == b"H" and now < self.next_heartbeat and not force:
            return
        try:
            os.write(self.fd, value)
        except BlockingIOError:
            return
        except BrokenPipeError:
            self.fd = None
            return
        self.next_heartbeat = now + 15
        if value == b".":
            self.verified = True

    @contextmanager
    def repairing(self):
        self.send(b"L")
        try:
            yield
        finally:
            self.send(force=True)


controller_status = ControllerStatus()


def json_line(value, compact=False):
    if compact:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def atomic_json(path, value, *, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".mcat-", delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(json_line(value, compact))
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
            controller_status.send()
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
            aliases = track.get("alternatePersistentIDs", [])
            if not isinstance(aliases, list) or not all(isinstance(i, str) for i in aliases):
                return None
            if "catalog" in track and not isinstance(track["catalog"], dict):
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


def album_index(mirror, visible, *, preserve_conflict=False):
    current, backup = read_index(visible), read_index(mirror)
    if not current:
        return backup
    if not backup or current == backup:
        return current
    different_store = (current.get("catalogAlbumID") and backup.get("catalogAlbumID") and
                       current["catalogAlbumID"] != backup["catalogAlbumID"])
    if different_store or current.get("album") != backup.get("album"):
        if preserve_conflict:
            displaced = mirror.with_name(sha256(mirror) + ".damaged.json")
            if not displaced.exists():
                atomic_json(displaced, backup)
        return current
    for field in ("catalogAlbumID", "folderAlbumArtist"):
        if backup.get(field) and not current.get(field):
            current[field] = backup[field]
    # A copied library and a surviving mirror can each contain a valid, unique take.
    for ident, saved in backup["tracks"].items():
        if ident not in current["tracks"]:
            current["tracks"][ident] = saved
            continue
        track = current["tracks"][ident]
        if saved.get("catalogID") and not track.get("catalogID"):
            track["catalogID"] = saved["catalogID"]
        if saved.get("alternatePersistentIDs"):
            track["alternatePersistentIDs"] = list(dict.fromkeys(
                track.get("alternatePersistentIDs", []) + saved["alternatePersistentIDs"]))
        if saved.get("takes"):
            takes = track.get("takes", [])
            def content(take):
                return (take["mode"], tuple(sorted((r, f.get("sha256")) for r, f in take["files"].items()
                                                   if isinstance(f, dict))))
            published = {content(take) for take in takes}
            track["takes"] = [take for take in saved["takes"] if content(take) not in published] + takes
    return current


def midi_note_count(data):
    """Return the number of note-on events, or None for a malformed chunk."""
    notes = 0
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
            return None
        status = data[offset]
        if status >= 128:
            offset += 1
            running = status if status < 240 else None
        elif running is None:
            return None
        else:
            status = running
        if status < 240:
            size = 1 if status >> 4 in (12, 13) else 2
            if offset + size > len(data) or any(byte >= 128 for byte in data[offset : offset + size]):
                return None
            if status >> 4 == 9 and data[offset + 1] > 0:
                notes += 1
        elif status in (0xF0, 0xF7):
            size = variable_length()
        elif status == 0xFF and offset < len(data):
            kind = data[offset]
            offset += 1
            size = variable_length()
            if kind == 0x2F:
                return notes if size == 0 and offset == len(data) else None
        else:
            return None
        offset += size
    return None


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
                notes = 0
                for _ in range(tracks):
                    kind, size = struct.unpack(">4sI", f.read(8))
                    if kind != b"MTrk" or not size or size > spec["size"] - f.tell():
                        return False
                    count = midi_note_count(f.read(size))
                    if count is None:
                        return False
                    notes += count
                return notes > 0 and f.tell() == spec["size"]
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

        self.local_errors = {}
        self.inventory = {}
        self.verified_files = {}
        self.by_id, self.by_catalog = {}, {}
        self.next_scan = 0

    def refresh(self, force=False):
        if not force and time.monotonic() < self.next_scan:
            return
        self.next_scan = time.monotonic() + 2
        names = {p.parent.name for p in self.library.glob("*/album.json")}
        names.update(p.stem for p in self.index.glob("*.json") if not p.name.endswith(".damaged.json"))
        modified = set(self.inventory) != names
        for name in self.inventory.keys() - names:
            del self.inventory[name]
        for name in names:
            controller_status.send()
            mirror = self.index / (name + ".json")
            visible = self.library / name / "album.json"
            stamps = []
            for path in (mirror, visible):
                try:
                    st = path.stat()
                    stamps.append((st.st_ino, st.st_mtime_ns, st.st_size))
                except FileNotFoundError:
                    stamps.append(None)
            if name in self.inventory and self.inventory[name][0] == stamps:
                continue
            identities, catalog = set(), []
            doc = album_index(mirror, visible)
            if doc and doc.get("folder", name) == name:
                for key, t in doc["tracks"].items():
                    if t.get("takes"):
                        identities.add(key)
                        identities.update(t.get("alternatePersistentIDs", []))
                        store = t.get("catalogID") or (t.get("catalog") or {}).get("trackId")
                        if store:
                            catalog.append((str(store), key))
            self.inventory[name] = (stamps, identities, catalog)
            modified = True
        if modified:
            self.by_id.clear()
            self.by_catalog.clear()
            for name, (_, identities, catalog) in self.inventory.items():
                for ident in identities:
                    self.by_id.setdefault(ident, []).append(name)
                for store, key in catalog:
                    self.by_catalog.setdefault(store, []).append((name, key))

    def identify(self, ident, store, *, recorded=False):
        """Associate only an exact native catalog song ID with validated files."""
        if not store:
            return False
        self.refresh(force=recorded)
        candidates = ([(name, ident) for name in self.by_id.get(ident, [])] if recorded
                      else self.by_catalog.get(store, []))
        for name, key in candidates:
            if not self.verify(key, rebuild=True):
                continue
            mirror = self.index / (name + ".json")
            visible = self.library / name / "album.json"
            with mirror.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                doc = album_index(mirror, visible, preserve_conflict=True)
                if not doc or key not in doc["tracks"]:
                    continue
                t = doc["tracks"][key]
                known = t.get("catalogID") or (t.get("catalog") or {}).get("trackId")
                if (known and str(known) != store) or (not recorded and not known):
                    continue
                t["catalogID"] = store
                if key != ident:
                    aliases = t.setdefault("alternatePersistentIDs", [])
                    if ident not in aliases:
                        aliases.append(ident)
                atomic_json(mirror, doc)
                atomic_json(visible, doc)
            self.refresh(force=True)
            return self.verify(ident)
        return False

    def restore(self, album, path, role, spec, track):
        # Restore an identified artifact inside its album. Preserve any conflicting bytes.
        for parent, dirs, names in os.walk(self.library, followlinks=False):
            controller_status.send()
            dirs[:] = [d for d in dirs if not d.startswith(".") and not (Path(parent) / d).is_symlink()]
            for name in names:
                source = Path(parent) / name
                if source == path or source.is_symlink():
                    continue
                if not artifact_ok(source, role, spec, track):
                    continue
                return self.publish_recovered(album, source, path, role, spec, track)
        return False

    @staticmethod
    def publish_recovered(album, source, path, role, spec, track):
        path.parent.mkdir(parents=True, exist_ok=True)
        for n in range(10000):
            dest = path if n == 0 else path.with_name(f"{path.stem} (recovered {n}){path.suffix}")
            try:
                os.link(source, dest)
            except FileExistsError:
                if dest.resolve() == dest.absolute() and artifact_ok(dest, role, spec, track):
                    spec["path"] = str(dest.relative_to(album))
                    return True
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

    def regenerate(self, album, take, role, metadata):
        files = take["files"]
        if role not in ("midi", "score", "m4a"):
            return False
        source_role = "midi" if role == "score" else "flac"
        source = files.get(source_role, {})
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            return False
        relative = Path(source["path"])
        audio = album / relative
        if (relative.is_absolute() or ".." in relative.parts or audio.resolve() != audio.absolute()
            or not artifact_ok(audio, source_role, source, metadata)):
            return False
        folder, extension = {"midi": ("midi", ".mid"), "score": ("score", ".musicxml"), "m4a": ("", ".m4a")}[role]
        dest = album / folder / (audio.stem + extension)
        if dest.resolve() != dest.absolute():
            return False
        # The indexed, validated source already contains the original performance.
        # Keep a failed local conversion pending instead of starting another Music recording.
        work_parent = os.environ.get("MCAT_PLAYLIST_WORK") or album
        with controller_status.repairing(), tempfile.TemporaryDirectory(prefix=".mcat-repair-", dir=work_parent) as tmp:
            stage = Path(tmp) / ("result" + extension)
            if role == "midi":
                wav = Path(tmp) / "input.wav"
                previous = files.get("midi")
                saved = previous.get("input") if isinstance(previous, dict) else None
                message, settings = prepare_midi_audio(audio, wav, saved=saved)
                print(message, flush=True)
                subprocess.run(["transkun", str(wav), str(stage)], check=True, timeout=3600,
                               stdout=subprocess.DEVNULL)
            elif role == "m4a":
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(audio), "-map", "0:a:0",
                                "-map", "0:v?", "-map_metadata", "0", "-c:a", "aac", "-b:a", "256k",
                                "-c:v", "copy", "-disposition:v:0", "attached_pic", str(stage)],
                               check=True, timeout=3600)
            else:
                subprocess.run(["midiscribe", str(audio), str(stage), "--title", metadata["name"],
                                "--composer", metadata.get("composer", ""), "--artist", metadata.get("artist", "")],
                               check=True, timeout=7200, stdout=subprocess.DEVNULL)
            spec = {"size": stage.stat().st_size, "sha256": sha256(stage), "sourceSHA256": source["sha256"]}
            if role == "midi":
                spec["input"] = settings
            if not artifact_ok(stage, role, spec, metadata):
                raise ValueError("local conversion produced an invalid " + role)
            if not self.publish_recovered(album, stage, dest, role, spec, metadata):
                raise RuntimeError("could not publish the regenerated " + role)
            files[role] = spec
            return True

    def artifact_matches(self, path, role, spec, track, fresh):
        def revision():
            st = path.stat()
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

        try:
            before = revision()
            tags = (track.get("name"), track.get("album"), track.get("duration")) if role in ("flac", "m4a") else ()
            signature = (before, role, spec.get("size"), spec.get("sha256"), tags)
            if not fresh and self.verified_files.get(path) == signature:
                return True
            if artifact_ok(path, role, spec, track) and revision() == before:
                if path not in self.verified_files and len(self.verified_files) >= 1024:
                    del self.verified_files[next(iter(self.verified_files))]
                self.verified_files[path] = signature
                return True
        except OSError:
            pass
        self.verified_files.pop(path, None)
        return False

    def verify(self, track_id, rebuild=False, *, fresh=False):
        controller_status.send()
        if rebuild:
            self.local_errors.pop(track_id, None)
            if self.verify(track_id, fresh=fresh):
                return True
        if not self.library.is_dir():
            return False
        self.refresh()
        for name in sorted(self.by_id.get(track_id, [])):
            mirror = self.index / (name + ".json")
            album = self.library / name
            if album.is_symlink() or (album.exists() and not album.is_dir()):
                continue
            visible = album / "album.json"
            album.mkdir(parents=True, exist_ok=True)
            self.index.mkdir(parents=True, exist_ok=True)
            with mirror.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                doc = album_index(mirror, visible, preserve_conflict=True)
                if not doc or doc.get("folder", name) != name:
                    continue
                track = doc["tracks"].get(track_id)
                if not track or not track.get("takes"):
                    track = next((t for t in doc["tracks"].values()
                                  if track_id in t.get("alternatePersistentIDs", [])), None)
                if not track:
                    continue
                for take in reversed(track.get("takes", [])):
                    if self.mode == "r" and take["mode"] != "r":
                        continue
                    roles = self.required | ({"cover"} if take.get("artworkExpected") else set())
                    if not rebuild and not roles.issubset(take["files"]):
                        continue
                    repaired = False
                    for role in sorted(roles):
                        spec = take["files"].get(role)
                        if isinstance(spec, dict) and isinstance(spec.get("path"), str) and spec["path"]:
                            relative = Path(spec["path"])
                            path = album / relative
                            if relative.is_absolute() or ".." in relative.parts or path.resolve() != path.absolute():
                                break
                            if self.artifact_matches(path, role, spec, track["metadata"], fresh):
                                continue
                            if self.restore(album, path, role, spec, track["metadata"]):
                                repaired = True
                                continue
                        try:
                            if not rebuild or not self.regenerate(album, take, role, track["metadata"]):
                                break
                        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                            self.local_errors[track_id] = f"local {role} conversion: {error}"
                            break
                        atomic_json(mirror, doc)
                        atomic_json(visible, doc)
                    else:
                        if self.mode == "m" and take["mode"] == "r" and "cover" in roles:
                            midi_dir = (album / take["files"]["midi"]["path"]).parent
                            cover = dict(take["files"]["cover"])
                            destination = midi_dir / "Cover.jpg"
                            if destination.resolve() != destination.absolute():
                                continue
                            if not self.artifact_matches(destination, "cover", cover, track["metadata"], fresh):
                                if not self.restore(album, destination, "cover", cover, track["metadata"]):
                                    continue
                        if repaired or read_index(mirror) != doc:
                            atomic_json(mirror, doc)
                        if repaired or read_index(visible) != doc:
                            atomic_json(visible, doc)
                        self.local_errors.pop(track_id, None)
                        return True
        return False


def mp4_boxes(file, end):
    while file.tell() < end:
        start = file.tell()
        size, tag = struct.unpack(">I4s", file.read(8))
        if size == 1:
            size = struct.unpack(">Q", file.read(8))[0]
        if size == 0:
            size = end - start
        if size < file.tell() - start or start + size > end:
            raise ValueError("incomplete MP4 box")
        yield tag, start + size
        file.seek(start + size)


def mp4_catalog(path):
    """Read only the store's numeric song and album tags from the metadata atom."""
    fields = {b"cnID": "trackId", b"plID": "collectionId"}
    found = {}
    try:
        with path.open("rb") as f:
            end = os.fstat(f.fileno()).st_size
            for wanted in (b"moov", b"udta", b"meta", b"ilst"):
                for tag, child_end in mp4_boxes(f, end):
                    if tag == wanted:
                        end = child_end
                        if tag == b"meta":
                            f.seek(4, 1)
                        break
                else:
                    return {}
            for tag, field_end in mp4_boxes(f, end):
                if tag not in fields:
                    continue
                for kind, value_end in mp4_boxes(f, field_end):
                    length = value_end - f.tell()
                    if kind == b"data" and length in (12, 16):
                        data_type, _ = struct.unpack(">II", f.read(8))
                        payload = f.read(length - 8)
                        if len(payload) != length - 8:
                            return {}
                        value = int.from_bytes(payload, "big")
                        if data_type in (0, 21, 22) and value:
                            found.setdefault(fields[tag], set()).add(str(value))
        return {key: values.pop() for key, values in found.items() if len(values) == 1}
    except (OSError, ValueError, struct.error):
        return {}


def catalog_song_id(track):
    """Read the native download's catalog identifier without opening any audio samples."""
    if not track.get("path") or track.get("cloud") not in ("subscription", "purchased", "matched"):
        return None
    path = Path(track["path"])
    if path.suffix.lower() == ".m4p":
        return mp4_catalog(path).get("trackId")
    try:
        if path.suffix.lower() == ".movpkg":
            boot = path / "boot.xml"
            if boot.stat().st_size <= 2 * 1024 * 1024:
                ids = set(re.findall(rb"P[0-9]+_A([1-9][0-9]*)_", boot.read_bytes()))
                if len(ids) == 1:
                    return ids.pop().decode("ascii")
    except (OSError, ValueError, struct.error):
        pass
    return None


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
            if path.suffix.lower() == ".m4p":
                with path.open("rb") as f:
                    boxes = {tag for tag, end in mp4_boxes(f, st.st_size)}
                if not {b"ftyp", b"moov", b"mdat"}.issubset(boxes):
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
    except (OSError, UnicodeError, ValueError, struct.error, ET.ParseError):
        pass
    return None


class MusicTimeout(RuntimeError):
    """Music did not acknowledge the Apple event before its deadline."""


class MusicSessionUnavailable(Exception):
    """A missing desktop session or disconnected Music process affects the whole queue."""


def music_session_unavailable(message):
    return bool("MCAT_APP_UNAVAILABLE:" in message or
                re.search(r"\(-(600|609|10814)\)|Application can['’]t be found\.?\s*\(-2700\)", message, re.I))


def has_music_console():
    # A locked screen retains its console owner. Logout and Fast User Switching change it.
    return sys.platform != "darwin" or os.stat("/dev/console").st_uid == os.getuid()


class MusicSettingsBusy(RuntimeError):
    """Music cannot safely complete the current preferences interaction yet."""


class MusicCleanupBlocked(RuntimeError):
    """An open Music dialog must clear before download removal can continue."""


class MusicCleanupFocusChanged(RuntimeError):
    """The selection or Song menu changed before the removal command was sent."""


class ControllerRestart(Exception):
    """A recording process needs its entire private session retired before retry."""


class PlaylistIncomplete(RuntimeError):
    """The current pass exhausted its retries with recordings still missing."""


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
        attempts = 3 if action in ("source", "state", "status", "members") else 1
        timeout = 120 if action == "source" else 30
        failure = "timed out"
        for attempt in range(attempts):
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
                if result.returncode == 0:
                    break
                if action == "downloadQuality" and "MCAT_SETTINGS_BUSY: " in result.stderr:
                    raise MusicSettingsBusy(result.stderr.split("MCAT_SETTINGS_BUSY: ", 1)[1].strip())
                if action == "evict" and "MCAT_CLEANUP_DIALOG: " in result.stderr:
                    raise MusicCleanupBlocked(result.stderr.split("MCAT_CLEANUP_DIALOG: ", 1)[1].strip())
                if action == "evict" and "MCAT_CLEANUP_FOCUS: " in result.stderr:
                    raise MusicCleanupFocusChanged(result.stderr.split("MCAT_CLEANUP_FOCUS: ", 1)[1].strip())
                if not music_session_unavailable(result.stderr) and not re.search(r"(?<!\d)-1712(?!\d)", result.stderr):
                    raise RuntimeError(result.stderr.strip() or "Music automation failed")
                failure = result.stderr.strip()
            except subprocess.TimeoutExpired:
                failure = "timed out"
            target = args.get("id") or args.get("pid") or args.get("name") or ""
            if attempt + 1 == attempts:
                if music_session_unavailable(failure):
                    raise MusicSessionUnavailable(f"Music {action} {target}: {failure}")
                raise MusicTimeout(f"Music {action} {target}: {failure}")
            time.sleep(2 ** attempt)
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


WORKER_STOP_GRACE = 15


def stop_worker(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=WORKER_STOP_GRACE)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass  # The foreground supervisor will reap the private session.
            raise ControllerRestart("recording worker did not stop; recovering its audio and converter processes") from None
    if proc.returncode is not None and proc.returncode < 0 and proc.returncode != -signal.SIGINT:
        raise ControllerRestart(f"recording worker exited on signal {-proc.returncode}")


class PlaybackInterrupted(RuntimeError):
    """Music cut off the audio of the current managed track."""


class PlaybackPaused(PlaybackInterrupted):
    """The player paused or stopped before the end of the take."""


def retry_interrupted_take(ident, record_take, prefetch):
    try:
        return record_take()
    except PlaybackInterrupted as error:
        print(f"{error} during {ident}. Discarded the take. Restarting from the beginning.", flush=True)
        if isinstance(error, PlaybackPaused):
            # Smart Routing can send several pause commands while switching an accessory.
            # Let that burst pass with Music stopped and the download worker still running.
            for _ in range(5):
                prefetch()
                time.sleep(1)
    return record_take()


CLIPPED_TAKE = "digital clipping in the recording input; a new take is required"
SILENT_TAKE = "captured audio is silent or below -70 dBFS"


class ClippedCapture(RuntimeError):
    def __init__(self):
        super().__init__(CLIPPED_TAKE)
        self.playback_level = None


class CaptureVolume:
    def __init__(self, music, receipt, fallback=55):
        self.music = music
        self.receipt = receipt
        # Leave headroom before the virtual input is converted to integer PCM.
        self.last_audible = fallback if type(fallback) is int and 1 <= fallback <= 100 else 55

    def prepare(self, previous=None, *, maximum=None):
        if previous is None:
            previous = self.music("captureVolume")
        level = previous["level"] or self.last_audible
        if maximum is not None:
            level = min(level, maximum)
        target = {"level": level, "muted": False}
        if previous == target:
            self.last_audible = level
            return
        baseline = previous
        if self.receipt.exists():
            saved = json.loads(self.receipt.read_bytes())
            if saved["target"] == previous:
                baseline = saved["previous"]
        atomic_json(self.receipt, {"previous": baseline, "target": target})
        if self.music("captureVolume", expected=previous, target=target) != target:
            raise MusicTimeout("Music capture volume changed before playback")
        self.last_audible = target["level"]
        print(f"Set Music capture volume to {self.last_audible} before playback.", flush=True)

    def restore(self):
        if self.receipt.exists():
            change = json.loads(self.receipt.read_bytes())
            current = self.music("captureVolume", expected=change["target"], target=change["previous"])
            if current == change["target"]:
                raise MusicTimeout("Music capture volume restoration is pending")
            self.receipt.unlink()


def input_is_saturated(device):
    # Sample the same named input that the recorder will open. Keep native channels and rate.
    try:
        probe = subprocess.run(
            ["sox", "-q", "-D", "-t", "coreaudio", device, "-t", "raw", "-b", "16", "-L",
             "-e", "signed-integer", "-", "trim", "0.2", "0.6"],
            capture_output=True, timeout=8, check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ControllerRestart(f"Could not check capture input {device!r}: {error}") from error
    pcm = probe.stdout
    if len(pcm) < 2048 or len(pcm) % 2:
        raise ControllerRestart(f"Capture input {device!r} returned an incomplete level sample")
    middle = (len(pcm) // 4) * 2
    # Require sustained full-scale samples in both halves. An isolated transient can pass.
    for part in (pcm[:middle], pcm[middle:]):
        clipped = sum(abs(value) >= 32760 for value, in struct.iter_unpack("<h", part))
        if clipped * 5 < len(part) // 2:
            return False
    return True


def wait_for_idle_input(device, music, pump):
    waiting = False
    while music("state") in ("paused", "stopped"):
        if not input_is_saturated(device):
            if waiting:
                print("Capture input recovered. Resuming playlist playback.", flush=True)
            return
        if music("state") not in ("paused", "stopped"):
            return
        if not waiting:
            print(f"Waiting for capture input {device!r}: sustained clipping while Music is idle. "
                  "The current track stays pending.", flush=True)
        delay = 10 if waiting else 2
        waiting = True
        for _ in range(delay):
            controller_status.send()
            pump()
            time.sleep(1)


def capture(binary, root, device, mode, music, active, t, prefetch, prepare_volume=None, source=None):
    read_fd, write_fd = os.pipe()
    try:
        args = [binary, "--playlist-worker", mode, t["id"], str(write_fd), str(root), device, t["path"]]
        if source is not None:
            args.append(source)
        proc = subprocess.Popen(args, pass_fds=(write_fd,))
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)

    def wait_message(expected, seconds, pump=None):
        deadline = time.monotonic() + seconds
        value = b""
        while time.monotonic() < deadline:
            controller_status.send()
            if select.select([read_fd], [], [], min(0.25, max(0, deadline - time.monotonic())))[0]:
                value = os.read(read_fd, 1)
                break
            if pump:
                pump()
        if not value or value not in expected:
            if expected == b"P":
                raise RuntimeError(f"Music did not start the requested recording {t['id']}")
            raise RuntimeError(
                "capture did not report " + ("ready" if expected == b"R" else "track completion")
            )
        return value

    start_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcat-play")
    play_request = None
    watch_prompt = False
    try:
        wait_message(b"R", 35)
        receipt = music("preparePlayback", **active, id=t["id"])
        watch_prompt = isinstance(receipt, dict) and receipt.get("watchSharePlay")
        if prepare_volume:
            if isinstance(receipt, dict) and "volume" in receipt:
                prepare_volume(receipt["volume"])
            else:
                prepare_volume()
        # Music can hold its play Apple event open until its own SharePlay dialog is answered.
        play_request = start_pool.submit(music, "play", **active, id=t["id"])
        next_prompt_check = time.monotonic() + 0.75

        def starting():
            nonlocal watch_prompt, next_prompt_check
            if play_request.done():
                play_request.result()
            prefetch()
            if watch_prompt and time.monotonic() >= next_prompt_check:
                result = music("playbackPrompt", **active, id=t["id"])
                watch_prompt = result == "waiting"
                next_prompt_check = time.monotonic() + 1
                if result == "private":
                    print("Starting Music playback for this Mac only.", flush=True)

        wait_message(b"P", 45, starting)
        watch_prompt = False
        boundary = wait_message(b"DFMI", max(60, t["seconds"] + 65), prefetch)
        if not select.select([read_fd], [], [], 2)[0]:
            raise RuntimeError("recording worker did not finish reporting the track boundary")
        transition = os.read(read_fd, 32).decode("ascii").strip()
        successor = transition if re.fullmatch(r"[0-9a-fA-F]{16}", transition) else ""
        stopped = music("stop", **active, id=t["id"], successor=successor,
                        observedStop=transition == "S", observedRestart=transition == "R", naturalEnd=boundary == b"D")
        if boundary == b"D" and stopped != "autoplay" and music("state") == "playing":
            print(f"Music is still playing after {t['id']}; observed successor {successor or '(unresolved)'}", flush=True)
        if stopped == "autoplay":
            print(f"Stopped Music AutoPlay after {t['id']}", flush=True)
        deadline = time.monotonic() + 4 * 3600
        while proc.poll() is None and time.monotonic() < deadline:
            prefetch()
            try:
                proc.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            raise RuntimeError("recording worker exceeded its four-hour processing deadline")
        if proc.returncode == os.EX_IOERR:
            raise ClippedCapture()
        if proc.returncode == os.EX_TEMPFAIL:
            raise RuntimeError("CoreAudio input samples were dropped or capture diagnostics were unavailable")
        if proc.returncode not in (0, os.EX_NOINPUT):
            raise RuntimeError("recording worker failed")
        if boundary == b"M":
            raise PlaybackInterrupted("Music muted")
        if boundary == b"I":
            raise PlaybackPaused("Music paused or stopped early")
        if proc.returncode == os.EX_NOINPUT:
            raise RuntimeError(SILENT_TAKE)
    finally:
        os.close(read_fd)
        try:
            stop_worker(proc)
            if watch_prompt and play_request is not None and not play_request.cancel():
                try:
                    deadline = time.monotonic() + 3
                    while music("playbackPrompt", **active, id=t["id"], cancel=True) == "waiting" and time.monotonic() < deadline:
                        time.sleep(0.2)
                except (RuntimeError, subprocess.SubprocessError) as error:
                    print(f"Could not dismiss the pending Music playback prompt: {error}", file=sys.stderr)
        finally:
            try:
                start_pool.shutdown(wait=True, cancel_futures=True)
            finally:
                music("stop", **active, id=t["id"])


DOWNLOAD_POLL = 1.0
DOWNLOAD_TIMEOUT = 300
NETWORK_RETRY_DELAY = 10 * 60


class DownloadRejected(RuntimeError):
    """Music identified a failed request and confirmed that the track is remote."""


class NativeDownloadStalled(RuntimeError):
    """A submitted transfer stayed remote through its entire observation window."""


def download_error_detail(reason):
    prefix = "Music download failed: "
    if not reason.startswith(prefix):
        return ""
    # Ignore the track label and the generic advice to check the network in every Music dialog.
    return re.split(r'”时发生了问题。|」時發生問題。|”のダウンロード中に問題が起きました。|”\.',
                    reason[len(prefix):])[-1].strip().casefold()


def transient_network_rejection(reason):
    detail = download_error_detail(reason)
    return any(message in detail for message in (
        "安全网络连接意外终止", "网络连接失败", "无法接通网络", "網路連線失敗", "安全網路連線意外終止", "無法接通網路",
        "network connection was lost", "network connection failed", "network connection terminated unexpectedly",
        "not connected to the internet", "request timed out", "ネットワーク接続が切れ",
        "ネットワーク接続に失敗", "ネットワーク接続が予期せず終了",
    ))


def unknown_download_7518(reason):
    return re.match(r"(?:发生了?未知的?错误|發生了?未知的?錯誤|an unknown error occurred|不明なエラーが発生しました)"
                    r"\s*[(（]\s*7518\s*[)）]", download_error_detail(reason)) is not None


class CheckedCaptures:
    """Only the playlist controller admits a capture or starts its offline worker."""

    def __init__(self, root, source, mode, binary):
        if not re.fullmatch(r"[0-9a-fA-F]{16}", source) or mode not in ("r", "m"):
            raise ValueError("invalid checked capture queue")
        self.root, self.source, self.mode, self.binary = root, source, mode, binary
        self.directory = root / ".mcat-queues" / (source + "-" + mode + ".captures")

    def queued(self):
        if self.directory.resolve() != self.directory:
            raise ValueError("unexpected checked capture directory")
        if not self.directory.is_dir():
            return []
        return sorted(p.name for p in self.directory.iterdir()
                      if re.fullmatch(r"[0-9a-fA-F]{16}", p.name) and self.ready(p.name))

    def ready(self, ident):
        if not re.fullmatch(r"[0-9a-fA-F]{16}", ident):
            raise ValueError("invalid checked capture ID")
        path = self.directory / ident / "capture.json"
        if path.resolve() != path:
            raise ValueError("unexpected checked capture path")
        return path.is_file()

    def start(self, ident):
        try:
            return subprocess.Popen([self.binary, "--finish-capture", self.mode, ident, str(self.root), self.source])
        except OSError as error:
            raise ControllerRestart(f"could not start offline processing for {ident}: {error}") from error

    def prepare_resume(self, ident):
        # The supervisor has retired the previous process session. Release its disposable
        # converter outputs before checking free space for a new attempt.
        directory = self.directory / ident
        for name in ("1.transkun.wav", "1.transkun.mid", "1.metadata.flac", "1.metadata.m4a", "1.midiscribe.musicxml"):
            (directory / name).unlink(missing_ok=True)
        try:
            manifest = json.loads((directory / "capture.json").read_bytes())
            seconds = manifest["seconds"]
        except (ValueError, KeyError, TypeError):
            return 0, None  # The worker checks the manifest and checksum before it can publish.
        seconds = seconds if isinstance(seconds, (int, float)) and 0 < seconds < float("inf") else 0
        tags = manifest.get("metadata")
        if isinstance(tags, dict) and tags.get("id") == ident:
            try:
                details = json.loads(tags["catalogDetails"])
                store = str(details["trackId"])
                if re.fullmatch(r"[1-9][0-9]*", store):
                    return seconds, store
            except (ValueError, KeyError, TypeError):
                pass  # Older and user-imported recordings may have no catalog metadata.
        return seconds, None

    def discard(self, ident):
        if self.ready(ident):
            shutil.rmtree(self.directory / ident)

    @staticmethod
    def wait(proc, pump, deadline):
        while proc.poll() is None:
            pump()
            if time.monotonic() >= deadline:
                raise ControllerRestart("offline processing timed out; recovering the checked capture")
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass
        return proc.returncode


class DownloadWindow:
    """One native transfer at a time. Only the controller thread owns slots and writes the journal."""

    def __init__(self, controller, pool):
        self.controller = controller
        self.music = controller.music
        self.owned = controller.j["owned"]
        self.pool, self.cancel = pool, Event()
        self.plan, self.ready = [], {}
        self.job = None

    def status(self, ident):
        track = self.music("status", id=ident)
        if track["id"] != ident:
            raise RuntimeError("Music returned a different track while checking the download")
        seconds = track.get("seconds")
        if not isinstance(seconds, (int, float)) or not 0 < seconds < float("inf"):
            raise RuntimeError("track has no duration")
        return track

    def fetch(self, ident, track, request, resumed, allow_blank):
        signature = download_signature(track)
        watch_errors = already_local = False
        # A previously submitted native transfer can finish even while mcat is stopped.
        if request and resumed:
            for _ in range(4):
                if self.cancel.wait(DOWNLOAD_POLL):
                    raise RuntimeError("prefetch interrupted")
                track = self.status(ident)
                if track["path"]:
                    request = False
                    break
        if request and not self.cancel.is_set():
            receipt = self.music("download", ids=[ident])
            if isinstance(receipt, dict):
                watch_errors = receipt.get("watchErrors")
                already_local = receipt.get("alreadyLocal")
            if not already_local:
                print(f"Requested download: {ident}", flush=True)
        deadline = time.monotonic() + DOWNLOAD_TIMEOUT
        last_error = ""
        delay = DOWNLOAD_POLL
        idle_polls = 0
        stayed_remote = request and not already_local
        while (remaining := deadline - time.monotonic()) > 0:
            if self.cancel.wait(min(delay, remaining)):
                raise RuntimeError("prefetch interrupted")
            if watch_errors:
                try:
                    failure = self.music("downloadFailure", ids=[ident], allowBlank=allow_blank)
                except (RuntimeError, subprocess.SubprocessError):
                    failure = None
                if failure and failure["id"] == ident:
                    raise DownloadRejected("Music download failed: " + failure["reason"])
            try:
                track = self.status(ident)
            except (RuntimeError, subprocess.SubprocessError) as error:
                last_error = str(error)
                current = None
                stayed_remote = False
            else:
                stayed_remote = stayed_remote and not track["path"] and track["kind"] in ("sharedTrack", "URLTrack", "urlTrack")
                current = download_signature(track)
                if current and current == signature:
                    return track, current, already_local
            signature = current
            if current:
                idle_polls = 0
                delay = DOWNLOAD_POLL
            else:
                idle_polls += 1
                if idle_polls >= 3:
                    delay = min(2 * delay, 16 * DOWNLOAD_POLL)
        if stayed_remote:
            raise NativeDownloadStalled("download did not finish")
        raise RuntimeError("download did not finish" + (": " + last_error if last_error else ""))

    def reconcile_stall(self, ident, error):
        claim = self.owned.get(ident)
        if claim is None or claim.get("path"):
            return error
        previous = claim.get("timedOutRemote", False)
        claim["timedOutRemote"] = True
        if previous and not music_session_locked():
            try:
                receipt = self.music("cancelStalledDownload", id=ident)
                if receipt == {"cancelled": ident}:
                    track = self.status(ident)
                    if not track["path"] and track["kind"] in ("sharedTrack", "URLTrack", "urlTrack"):
                        return DownloadRejected("Cancelled stalled Music transfer; retry at end")
            except (RuntimeError, subprocess.SubprocessError):
                pass  # An uncertain native outcome retains the reservation.
        return error

    def pump(self):
        controller_status.send()
        if self.job:
            ident, stage, future, fresh = self.job
            if not future.done():
                return
            self.job = None
            try:
                result = future.result()
                if stage == "probe":
                    track = result
                    request = not track["path"] and track["kind"] in ("sharedTrack", "URLTrack", "urlTrack")
                    if request and track["cloud"] not in ("subscription", "purchased", "matched", "uploaded"):
                        raise RuntimeError("Music has no downloadable cloud asset")
                    if not request and (not track["path"] or not Path(track["path"]).exists()):
                        raise RuntimeError("Music has no downloadable asset or its local file is missing")
                    fresh = request and ident not in self.owned
                    if fresh:
                        self.owned[ident] = {"path": None}
                        self.controller.save()  # Persist ownership before sending the native download command.
                    allow_blank = not any(i != ident and not v.get("path") for i, v in self.owned.items())
                    future = self.pool.submit(self.fetch, ident, track, request, request and not fresh, allow_blank)
                    self.job = (ident, "fetch", future, fresh)
                else:
                    track, signature, already_local = result
                    if already_local and fresh:
                        del self.owned[ident]
                        self.controller.save()
                    self.controller.remember_download(ident, track, signature)
                    self.ready[ident] = track
            except (RuntimeError, subprocess.SubprocessError) as error:
                if isinstance(error, NativeDownloadStalled):
                    error = self.reconcile_stall(ident, error)
                if isinstance(error, DownloadRejected) and ident in self.owned and not self.owned[ident].get("path"):
                    del self.owned[ident]
                self.controller.record_failure(ident, error, stage="download")
                self.controller.save()
                self.ready[ident] = error
            return

        occupied = set(self.owned) | {i for i, result in self.ready.items() if isinstance(result, dict)}
        for ident in self.plan:
            if ident not in self.ready and (ident in occupied or len(occupied) < self.controller.batch):
                self.job = (ident, "probe", self.pool.submit(self.status, ident), False)
                return

    def set_plan(self, ids):
        self.plan = ids
        self.ready = {i: result for i, result in self.ready.items() if i in ids}

    def use_existing_local(self, ident):
        """Check only the requested track when every managed download slot is occupied."""
        if ident in self.ready:
            return isinstance(self.ready[ident], dict)
        if ident in self.owned or (self.job and self.job[0] == ident):
            return False
        try:
            track = self.status(ident)
            signature = download_signature(track)
            if not signature:
                return False
            identity = self.controller.file_identity(track["path"])
            if self.cancel.wait(DOWNLOAD_POLL):
                return False
            track = self.status(ident)
            if download_signature(track) != signature or self.controller.file_identity(track["path"]) != identity:
                return False
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False
        self.ready[ident] = track
        print(f"Using an existing local Music file at the download limit: {ident}", flush=True)
        return True

    def take(self, ident):
        if ident not in self.plan:
            self.plan.insert(0, ident)
        started = time.monotonic()
        while ident not in self.ready:
            self.pump()
            if self.job:
                wait([self.job[2]], timeout=0.25)
            elif ident not in self.ready:
                # pump may just have delivered an earlier transfer. Try scheduling once more.
                self.pump()
                if not self.job and ident not in self.ready and not self.use_existing_local(ident):
                    return None
        result = self.ready[ident]
        if isinstance(result, Exception):
            raise result
        waited = time.monotonic() - started
        if waited >= 3:
            print(f"Waited {waited:.1f} s for a verified local download: {ident}", flush=True)
        return result

    def retire(self, ident):
        self.plan = [i for i in self.plan if i != ident]
        self.ready.pop(ident, None)

    def late_downloads(self, pending):
        completed = set()
        for ident, claim in self.owned.items():
            if claim.get("path") or ident not in self.controller.j["failures"] or ident not in pending:
                continue
            try:
                track = self.status(ident)
            except (RuntimeError, subprocess.SubprocessError):
                continue
            if download_signature(track):
                # Pump will check the file's stability again before playback.
                if isinstance(self.ready.get(ident), Exception):
                    self.ready.pop(ident)
                completed.add(ident)
                print(f"Late download available: {ident}", flush=True)
        return [i for i in pending if i in completed] if completed else []


class Playlist:
    def __init__(self, root, source, mode, batch, music, library, recorder, pipeline=None):
        self.music, self.library, self.record = music, library, recorder
        self.batch = batch
        self.pipeline = pipeline
        self.processing = None
        self.waiting_captures = deque()
        self.late_retries = []
        self.root = root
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
        self.old_order = None
        if "orderDigest" in self.j:
            digest = self.j.pop("orderDigest")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("invalid playlist order digest")
            self.old_order = self.order_path(digest)
            try:
                data = self.old_order.read_bytes()
            except FileNotFoundError:
                data = b""
            if hashlib.sha256(data).hexdigest() != digest:
                data = json_line(source["ids"], True).encode()
            ranges = self.j.pop("pendingRanges")
            self.j.pop("pendingCount", None)
            if hashlib.sha256(data).hexdigest() == digest:
                order = list(dict.fromkeys(json.loads(data)))
            else:
                # The old positions are unusable. Keep ownership and recheck today's source by ID.
                print("Saved playlist order unavailable; rebuilding the queue from Music and verified files.",
                      file=sys.stderr, flush=True)
                order = []
                ranges = list(self.j["owned"]) + source["ids"]
            pending = []
            for item in ranges:
                if isinstance(item, str):  # A held download may no longer be in the source.
                    pending.append(item)
                elif len(item) == 2 and 0 <= item[0] < item[1] <= len(order):
                    pending.extend(order[item[0]:item[1]])
                else:
                    raise ValueError("invalid pending playlist range")
            self.j["pending"] = pending
        self.ids = list(dict.fromkeys(source["ids"]))
        self.positions = {ident: i for i, ident in enumerate(self.ids)}
        self.tries = {}
        self.last_error = {}
        self.j["sourceOrder"] = source["ids"]
        self.order_digest = None
        self.cached_pending = None

    def order_path(self, digest):
        return self.path.with_suffix("." + digest + ".order")

    def save(self):
        controller_status.send()
        if self.order_digest is None:
            order = self.j["sourceOrder"]
            digest = hashlib.sha256(json_line(order, True).encode()).hexdigest()
            # Publish the immutable order before a checkpoint can refer to it.
            atomic_json(self.order_path(digest), order, compact=True)
            self.order_digest = digest
        pending = self.j["pending"]
        if pending is not self.cached_pending:
            # Most of a long queue is a contiguous suffix of the source order.
            ranges = []
            for ident in pending:
                i = self.positions.get(ident)
                if i is None:
                    ranges.append(ident)
                elif ranges and isinstance(ranges[-1], list) and ranges[-1][1] == i:
                    ranges[-1][1] = i + 1
                else:
                    ranges.append([i, i + 1])
            self.cached_pending, self.ranges = pending, ranges
        state = {k: v for k, v in self.j.items() if k not in ("sourceOrder", "pending")}
        atomic_json(self.path, dict(state, orderDigest=self.order_digest, pendingRanges=self.ranges,
                                    pendingCount=len(pending)), compact=True)

    def finish_checkpoint(self):
        atomic_json(self.path, self.j)
        for path in {self.old_order, self.order_path(self.order_digest) if self.order_digest else None}:
            if path is not None:
                path.unlink(missing_ok=True)

    def record_failure(self, ident, reason, **details):
        message = str(reason)
        previous = self.j["failures"].get(ident, {})
        if isinstance(reason, ClippedCapture) and reason.playback_level:
            level = reason.playback_level
            details["retryCaptureLevel"] = max(1, level * 3 // 4)
            self.j["captureFallbackLevel"] = details["retryCaptureLevel"]
        elif "retryCaptureLevel" in previous:
            details["retryCaptureLevel"] = previous["retryCaptureLevel"]
        elif CLIPPED_TAKE in (message, previous.get("reason")):
            details["retryCaptureLevel"] = 40
        if transient_network_rejection(message):
            details["networkRetryAt"] = previous.get("networkRetryAt", time.time() + NETWORK_RETRY_DELAY)
        elif "networkRetryAt" in previous and (previous["networkRetryAt"] is None or previous.get("reason") == message):
            # Keep an earned deadline through the second report of the same rejection,
            # and a spent reservation through any subsequent error for this unresolved item.
            details["networkRetryAt"] = previous["networkRetryAt"]
        self.j["failures"][ident] = dict(details, reason=message)

    def failed(self, ident, reason):
        self.tries[ident] = self.tries.get(ident, 0) + 1
        self.last_error[ident] = str(reason)
        self.record_failure(ident, reason, attemptsThisRun=self.tries[ident])
        print(f"Retry at end: {ident}: {reason}", file=sys.stderr, flush=True)

    def silent_retry(self, ident):
        return self.j["failures"].get(ident, {}).get("reason") == SILENT_TAKE

    def wait_for_space(self, track, *, drain=True):
        # Budget for simultaneous capture, the stereo transcription WAV and archive encodes.
        mib = 1024 * 1024
        rate = 512 * 1024 if self.j["mode"] == "m" else 896 * 1024
        needed = 256 * mib + int((track["seconds"] + 30) * rate)
        while drain and self.processing:
            largest = max(job["seconds"] for job in self.conversion_jobs())
            if shutil.disk_usage(self.root).free >= needed + int((largest + 30) * rate):
                break
            self.finish_processing()
        waiting = False
        while shutil.disk_usage(self.root).free < needed:
            controller_status.send()
            if not waiting:
                reason = f"Waiting for {needed / mib:.0f} MiB free on {self.root} before recording."
                self.j["failures"][track["id"]] = {"stage": "waitingForSpace", "reason": reason}
                self.save()
                print(reason, flush=True)
                waiting = True
            time.sleep(30)
        if waiting:
            print(f"Disk space restored; continuing {track['id']}.", flush=True)
        return waiting

    def dispose_list(self, key="active"):
        active = self.j.get(key)
        if active:
            if not active.get("sourceOnly"):
                self.music("stop", **active)
                self.music("delete", **active)
            elif active.get("playbackID"):
                self.music("stop", **active)
            self.j[key] = None
            self.save()

    def settle_track(self, ident, active, new_work):
        if self.library.verify(ident):
            self.j["failures"].pop(ident, None)
            try:
                self.evict(ident, active)
            except (RuntimeError, subprocess.SubprocessError) as error:
                self.j["failures"][ident] = {"stage": "removeDownload", "reason": str(error)}
                self.save()
                raise
            if new_work and ident not in self.j["owned"]:
                controller_status.send(b".")
        elif ident not in self.last_error:
            self.failed(ident, "required recording artifacts missing or damaged")
        self.save()

    def conversion_jobs(self):
        if self.processing:
            yield self.processing
        yield from self.waiting_captures

    def wait_for_conversion(self, key, value):
        while any(job[key] == value for job in self.conversion_jobs()):
            self.finish_processing()

    def save_waiting_captures(self):
        if self.waiting_captures:
            self.j["waitingCaptures"] = [{k: job[k] for k in ("id", "catalog", "seconds")}
                                         for job in self.waiting_captures]
        else:
            self.j.pop("waitingCaptures", None)

    def queue_capture(self, ident, store, seconds, active):
        if self.processing is None:
            self.start_processing(ident, store, seconds, active)
            return
        self.waiting_captures.append(dict(id=ident, catalog=store, seconds=seconds, active=active))
        self.save_waiting_captures()
        self.save()
        print(f"Checked capture waiting for offline processing: {ident} ({len(self.waiting_captures)} queued)", flush=True)

    def start_processing(self, ident, store, seconds, active):
        self.j["processing"] = {"id": ident, "catalog": store, "seconds": seconds}
        self.save()
        self.wait_for_space({"id": ident, "seconds": seconds}, drain=False)
        self.processing = dict(self.j["processing"], active=active, proc=self.pipeline.start(ident),
                               deadline=time.monotonic() + 4 * 3600)

    def record_with_headroom_retry(self, active, track):
        try:
            return self.record(active, track)
        except ClippedCapture as error:
            if error.playback_level is None:
                raise
            ident = track["id"]
            self.record_failure(ident, error)
            self.save()
            level = self.j["failures"][ident]["retryCaptureLevel"]
            if level >= error.playback_level:
                raise
            print(f"Rejected clipped audio for {ident}. Retaking from the beginning at Music volume {level}.",
                  flush=True)
        return self.record(active, track)

    def finish_processing(self):
        job = self.processing
        if job is None:
            return
        ident = job["id"]
        for attempt in range(2):
            if job["proc"].poll() is None:
                print(f"Offline conversion in progress: {ident} ({len(self.waiting_captures)} checked takes queued)",
                      flush=True)
            status = self.pipeline.wait(job["proc"], self.downloads.pump, job["deadline"])
            self.library.refresh(force=True)
            if self.library.verify(ident, rebuild=status not in (os.EX_DATAERR, os.EX_IOERR)):
                self.library.identify(ident, job["catalog"], recorded=True)
                break
            if status == os.EX_IOERR:
                self.failed(ident, ClippedCapture())
                break
            if status == os.EX_DATAERR:
                self.failed(ident, "Transkun found no played notes in this recording")
                break
            if self.wait_for_space(job, drain=False):
                raise ControllerRestart(f"space restored; resuming checked audio for {ident}")
            if attempt == 0:
                print(f"Retrying offline processing from checked audio: {ident} (exit {status})", flush=True)
                job.update(proc=self.pipeline.start(ident), deadline=time.monotonic() + 4 * 3600)
            else:
                self.failed(ident, f"checked audio did not produce verified files after two conversions (exit {status})")
        # The immutable source remains available across controller exits and during both attempts.
        # A persistently bad take goes through the ordinary fresh-recording retry queue.
        if job["active"] is not None:
            try:
                self.settle_track(ident, job["active"], True)
            except (RuntimeError, subprocess.SubprocessError) as error:
                raise ControllerRestart(f"checked capture cleanup for {ident}: {error}") from error
        self.pipeline.discard(ident)
        self.processing = None
        self.j.pop("processing", None)
        if self.waiting_captures:
            following = self.waiting_captures.popleft()
            self.save_waiting_captures()
            self.start_processing(following["id"], following["catalog"], following["seconds"], following["active"])
        else:
            self.save()
        old = self.j.get("retiring")
        if (job["active"] is not None and old
                and not any(v["active"]["token"] == old["token"] for v in self.conversion_jobs())):
            try:
                self.finish_retiring()
            except (RuntimeError, subprocess.SubprocessError) as error:
                raise ControllerRestart(f"could not finish the previous buffer: {error}") from error

    def audit_batch(self, ids):
        for ident in ids:
            if ident not in self.j["failures"] and not self.library.verify(ident, fresh=True):
                self.failed(ident, "recording changed before the final buffer check")

    def finish_retiring(self):
        old = self.j["retiring"]
        self.audit_batch([i for i in old["order"] if i not in old.get("deferred", [])])
        for ident in old["order"]:
            if ident in self.j["owned"] and self.library.verify(ident):
                self.settle_track(ident, old, True)
            if ident in self.j["failures"] and self.tries.get(ident, 0) < 3:
                self.late_retries.append(ident)
        self.dispose_list("retiring")

    def recoverable_capture_owners(self, checked):
        active, retiring = self.j.get("active"), self.j.get("retiring")
        if not active or len(checked) > self.batch or (retiring and retiring.get("token") == active.get("token")):
            return {}
        owners = {}
        for buffer in (active, retiring):
            if not buffer:
                continue
            members = buffer.get("order", [])
            if (not buffer.get("sourceOnly") or buffer.get("pid") != self.j["source"] or not buffer.get("token")
                    or not 0 < len(members) <= self.batch or len(set(members)) != len(members)
                    or any(i in owners or (i not in self.positions and i not in self.j["owned"]) for i in members)):
                return {}
            owners.update(dict.fromkeys(members, buffer))
        return owners if checked.issubset(owners) else {}

    def recover_captures(self):
        if not self.pipeline:
            return
        saved = self.j.get("processing") or {}
        checked = set(self.pipeline.queued())
        hints = {job["id"]: job for job in self.j.get("waitingCaptures", [])}
        if saved.get("id"):
            hints[saved["id"]] = saved
        owners = self.recoverable_capture_owners(checked)
        recovered = []
        # A worker can checkpoint audio just before the controller journals the handoff.
        order = dict.fromkeys([saved.get("id"), *hints, *(self.j.get("retiring") or {}).get("order", []),
                               *(self.j.get("active") or {}).get("order", []), *sorted(checked)])
        for ident in order:
            if ident not in checked:
                continue
            self.library.refresh(force=True)
            published = self.library.verify(ident, rebuild=True)
            if published and owners and ident in self.j["owned"]:
                try:
                    self.settle_track(ident, owners[ident], True)
                except (RuntimeError, subprocess.SubprocessError) as error:
                    raise ControllerRestart(f"checked capture cleanup for {ident}: {error}") from error
                # A file that failed fresh validation stays owned and can be rebuilt from the take.
                published = ident not in self.j["owned"]
            if published:
                self.pipeline.discard(ident)
                continue
            print(f"Resuming verified audio without playback: {ident}", flush=True)
            hint = hints.get(ident, {})
            seconds, captured_store = self.pipeline.prepare_resume(ident)
            store = hint.get("catalog") or captured_store
            if owners:
                recovered.append(dict(id=ident, catalog=store, seconds=seconds, active=owners[ident]))
            else:
                self.start_processing(ident, store, seconds, None)
                self.finish_processing()
        if recovered:
            first, *rest = recovered
            self.waiting_captures.extend(rest)
            self.save_waiting_captures()
            self.start_processing(first["id"], first["catalog"], first["seconds"], first["active"])
            return
        self.j.pop("processing", None)
        self.j.pop("waitingCaptures", None)
        old = self.j.get("retiring")
        if old:
            if old.get("sourceOnly") or self.music("members", **old) == old["order"]:
                self.finish_retiring()
            else:
                # Recreate a buffer through the usual resume path for any remaining owned downloads.
                self.dispose_list("retiring")

    @staticmethod
    def file_identity(path):
        try:
            st = Path(path).stat()
        except OSError as error:
            raise RuntimeError(f"could not identify downloaded file {path}: {error}") from error
        return [st.st_dev, st.st_ino, getattr(st, "st_birthtime", None)]

    def remember_download(self, ident, track, signature):
        owned = self.j["owned"].get(ident)
        if signature and owned is not None and not owned.get("path"):
            owned["fileIdentity"] = self.file_identity(track["path"])
            owned["path"] = track["path"]
            # A different requested asset has now reached disk. This also recovers
            # 7518 entries saved by releases that didn't record a retry deadline.
            for other, failure in self.j["failures"].items():
                if other != ident and "networkRetryAt" not in failure and unknown_download_7518(failure.get("reason", "")):
                    failure["networkRetryAt"] = time.time() + NETWORK_RETRY_DELAY
            self.save()

    def evict(self, ident, active):
        owned = self.j["owned"].get(ident)
        if owned is None:
            return
        original = owned.get("path")
        focus_delay = 1
        while True:
            status = self.music("status", id=ident, **active)
            if status["kind"] in ("sharedTrack", "URLTrack", "urlTrack") and not status["path"]:
                break
            if not original or not status["path"] or status["path"] != original:
                raise RuntimeError(f"download identity changed for {ident}; cleanup saved for inspection")
            if owned.get("fileIdentity") and self.file_identity(original) != owned["fileIdentity"]:
                raise RuntimeError(f"download file was replaced for {ident}; cleanup saved for inspection")
            if music_session_locked():
                reason = "Mac locked. Waiting to remove this download after unlock."
                self.j["failures"][ident] = {"stage": "waitingForUnlock", "reason": reason}
                self.save()
                print(f"{ident}: {reason} Ctrl-C saves progress.", flush=True)
                while music_session_locked():
                    controller_status.send()
                    time.sleep(3)
                continue  # The download or the user's recordings may have changed while we waited.
            if not self.library.verify(ident, fresh=True):
                self.failed(ident, "recording changed before download removal")
                self.save()
                return
            if self.music("state") == "playing":
                raise RuntimeError("Pause or stop Music before resuming download cleanup")
            try:
                self.music("evict", **active, id=ident, path=original)
            except MusicCleanupFocusChanged as error:
                if focus_delay == 1:
                    self.j["failures"][ident] = {"stage": "waitingForSelection", "reason": str(error)}
                    self.save()
                    print(f"{ident}: Music selection changed before cleanup; rechecking the download.", flush=True)
                controller_status.send()
                time.sleep(focus_delay)
                focus_delay = min(60, focus_delay * 2)
                continue
            except MusicCleanupBlocked as error:
                reason = str(error)
                self.j["failures"][ident] = {"stage": "waitingForMusicDialog", "reason": reason}
                self.save()
                print(f"{ident}: waiting for the Music dialog to close: {reason}", flush=True)
                delay = 5
                while True:
                    controller_status.send()
                    try:
                        if self.music("cleanupDialog") == "clear":
                            break
                    except MusicTimeout:
                        pass
                    time.sleep(delay)
                    delay = min(60, delay * 2)
                continue  # Recheck the download identity, recording and player after the wait.
            except MusicTimeout:
                # The native command may already have removed the file. Observe its effect first.
                if music_session_locked():
                    continue
                break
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
        raise MusicTimeout(f"Music has not confirmed removal of {ident}; cleanup remains pending")

    def run_batch(self, batch_ids, ahead, active=None):
        # The download worker checks each track as its slot opens. The first recording
        # can start without asking Music for every later track's status.
        print(f"Buffer: {len(batch_ids)} tracks, download limit {self.batch}", flush=True)
        if active is None:
            # The buffer belongs to this journal. Play exact tracks from the user's existing playlist.
            active = {"token": uuid.uuid4().hex, "pid": self.j["source"], "order": batch_ids, "sourceOnly": True}
            self.j["active"] = active
            self.save()

        window = self.downloads
        def unresolved(ident):
            return (ident in self.j["owned"] and not self.j["owned"][ident].get("path")
                    or window.job is not None and window.job[0] == ident)
        # A deferred ID may recur while its checked audio is still converting.
        # take() can request it on demand if that conversion fails.
        converting = {job["id"] for job in self.conversion_jobs()}
        window.set_plan([i for i in batch_ids + ahead if i not in self.library.local_errors
                         and (unresolved(i) or (i not in converting and not self.library.verify(i)))])
        deferred = []
        for ident in batch_ids:
            while self.processing and self.processing["proc"].poll() is not None:
                self.finish_processing()
            # An active or retiring buffer will settle its own checked take, including failures.
            if any(job["id"] == ident and job["active"] is not None for job in self.conversion_jobs()):
                window.retire(ident)
                continue
            self.wait_for_conversion("id", ident)
            valid = self.library.verify(ident, rebuild=True)
            cleanup_pending = ident in self.j["owned"]
            if not valid and ident in self.library.local_errors:
                self.failed(ident, self.library.local_errors[ident])
                window.retire(ident)
                continue
            if not valid or unresolved(ident):
                try:
                    track = window.take(ident)
                    while track is None and self.processing:
                        self.finish_processing()
                        track = window.take(ident)
                    if track is None:  # A failed or unconfirmed transfer still occupies the last slot.
                        deferred.append(ident)
                        window.retire(ident)
                        continue
                    store = catalog_song_id(track)
                    if store:
                        self.wait_for_conversion("catalog", store)
                    if not self.library.verify(ident):
                        if self.library.identify(ident, store):
                            print(f"Reused catalog recording {store}: {ident}", flush=True)
                        else:
                            if not self.pipeline or not self.pipeline.ready(ident):
                                if self.processing and 1 + len(self.waiting_captures) >= self.batch:
                                    self.finish_processing()
                                self.wait_for_space(track)
                                if active.get("sourceOnly"):
                                    active["playbackID"] = ident
                                    self.save()
                                self.record_with_headroom_retry(active, track)
                                if active.pop("playbackID", None):
                                    self.save()
                            if self.pipeline and self.pipeline.ready(ident):
                                window.retire(ident)
                                self.queue_capture(ident, store, track["seconds"], active)
                                continue
                            self.library.refresh(force=True)
                            self.library.identify(ident, store, recorded=True)
                except (RuntimeError, subprocess.SubprocessError) as error:
                    self.failed(ident, error)
                    if unresolved(ident):
                        window.retire(ident)
                        self.save()
                        continue
            self.settle_track(ident, active, not valid or cleanup_pending)
            window.retire(ident)

        # Keep the preceding buffer available for cleanup until its last MIDI verifies.
        while self.processing and self.j.get("retiring"):
            self.finish_processing()
        if self.processing and ahead:
            self.j["retiring"] = dict(active, deferred=deferred)
            self.j["active"] = None
            self.save()
        else:
            while self.processing:
                self.finish_processing()
            self.audit_batch([i for i in batch_ids if i not in deferred])
            self.dispose_list()
        return deferred

    def run(self, quality_scope=lambda needed: nullcontext()):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcat-download") as pool:
            self.downloads = DownloadWindow(self, pool)
            try:
                self.process_queue(quality_scope)
            finally:
                self.downloads.cancel.set()
                # Keep the ordinary on-disk format when exiting cleanly or by Ctrl-C.
                if self.order_digest or self.old_order:
                    self.finish_checkpoint()

    def process_queue(self, quality_scope):
        active = self.j["active"]
        resume_batch = []
        if active:
            self.music("stop", **active)
        self.recover_captures()
        if active:
            members = active["order"] if active.get("sourceOnly") else self.music("members", **active)
            # Older journals only have the pending order. A partially filled or changed list is rebuilt.
            expected = active.get("order", self.j["pending"][:len(members)])
            if (active["pid"] and members and len(members) <= self.batch and members == expected
                and all(i in self.positions or i in self.j["owned"] for i in members)):
                resume_batch = members
            else:
                self.dispose_list()
        waiting = list(dict.fromkeys(self.j["pending"] + self.ids + list(self.j["owned"])))
        pending = deque(
            i
            for i in waiting
            if (i in self.positions or i in self.j["owned"])
            and (i in self.j["owned"] or not self.library.verify(i, rebuild=True))
        )
        if (pending or resume_batch) and self.music("state") == "playing":
            raise RuntimeError(
                "Pause or stop the current Music playback before starting a managed playlist"
            )
        # A held download is normally a good early retry. A measured silent take
        # should keep its place at the end across controller and supervisor restarts.
        silent = {i for i in pending if self.silent_retry(i) and not self.library.verify(i)}
        silent.difference_update(job["id"] for job in self.conversion_jobs())
        if silent and len(silent) < len(pending):
            pending = deque(sorted(pending, key=silent.__contains__))
            if resume_batch and active.get("sourceOnly") and silent.intersection(resume_batch):
                resume_batch = [i for i in resume_batch if i not in silent]
                active["order"] = resume_batch
                if active.get("playbackID") in silent:
                    active.pop("playbackID")
                if not resume_batch:
                    self.j["active"] = None
                self.j["pending"] = list(pending)
                self.save()
        with quality_scope(bool(pending)):
            self.process_batches(pending, resume_batch)
        missing = [i for i in self.ids if not self.library.verify(i)]
        self.j["pending"] = list(dict.fromkeys(missing + list(self.j["owned"])))
        missing_ids = set(self.j["pending"])
        self.j["failures"] = {
            i: reason for i, reason in self.j["failures"].items() if i in missing_ids
        }
        self.save()
        if self.j["pending"]:
            raise PlaylistIncomplete(
                f"{len(self.j['pending'])} tracks still pending; resume using the same playlist. Journal: {self.path}"
            )
        print(f"Verified {len(self.ids)} tracks. {self.path}", flush=True)


    def include_download_retry(self, ids, pending):
        # Replace only an ordinary, unclaimed slot. Keep active transfers and held files in order.
        last = ids[-1]
        in_flight = self.downloads.job[0] if self.downloads.job else None
        if last in self.j["owned"] or last in self.j["failures"] or last in self.downloads.ready or last == in_flight:
            return
        now = time.time()
        for ident, failure in self.j["failures"].items():
            reason = failure.get("reason", "")
            if transient_network_rejection(reason):
                due = failure.get("networkRetryAt", 0)  # Legacy explicit network errors.
            elif unknown_download_7518(reason):
                due = failure.get("networkRetryAt")  # Requires a later successful native download.
            else:
                continue
            if (not isinstance(due, (int, float)) or due > now or ident in self.j["owned"] or ident in self.downloads.ready
                    or ident == in_flight or ident not in pending
                    or self.tries.get(ident, 0) >= 3):
                continue
            pending.remove(ident)
            pending.appendleft(last)
            ids[-1] = ident
            # The next checkpoint saves the reservation and the reordered queue atomically.
            failure["networkRetryAt"] = None
            print(f"Retrying a previously rejected Music download: {ident}", flush=True)
            return

    def extend_local_batch(self, members, pending):
        # Plan future tracks in source order. DownloadWindow checks capacity before every transfer.
        retiring = (self.j.get("retiring") or {}).get("order", [])
        while len(members) < self.batch and pending:
            if pending[0] in retiring or self.silent_retry(pending[0]):
                break
            members.append(pending.popleft())

    def process_batches(self, pending, resume_batch):
        promoted = set()
        while pending or resume_batch:
            free = self.batch - len(self.j["owned"])
            while (not resume_batch and free <= 0 and pending
                   and pending[0] not in self.j["owned"]):
                if self.downloads.use_existing_local(pending[0]) or not self.processing:
                    break
                self.finish_processing()
                free = self.batch - len(self.j["owned"])
            reuse = None
            if resume_batch:
                ids, resume_batch = resume_batch, []
                pending = deque(i for i in pending if i not in ids)
                reuse = self.j["active"]
                if self.processing and reuse.get("sourceOnly") and len(ids) < self.batch:
                    self.extend_local_batch(ids, pending)
                    reuse["order"] = ids
            elif free <= 0:
                held = [i for i in pending if i in self.j["owned"] or isinstance(self.downloads.ready.get(i), dict)]
                ids = ([i for i in held if not self.silent_retry(i)] or held)[: self.batch]
                if not ids:
                    break
                if self.processing and ids[0] == pending[0] and not self.silent_retry(ids[0]):
                    # A short buffer here would drain the preceding batch before starting the next track.
                    ids = [pending.popleft()]
                    self.extend_local_batch(ids, pending)
                else:
                    for i in ids:
                        pending.remove(i)
            else:
                # A native transfer can finish after its timeout and occupy a slot for days.
                ids = self.downloads.late_downloads(pending)
                if self.pipeline and self.batch > 1 and free <= 1:
                    # A failed take can otherwise monopolize the lookahead slot for an entire playlist.
                    for i, claim in self.j["owned"].items():
                        if (i in pending and i not in ids and i not in promoted and claim.get("path")
                                and i in self.j["failures"] and not self.silent_retry(i)
                                and self.tries.get(i, 0) < 2):
                            ids.append(i)
                            promoted.add(i)
                            break
                for ident in ids:
                    pending.remove(ident)
                ids.extend(pending.popleft() for _ in range(min(self.batch - len(ids), len(pending))))
                if ids:
                    self.include_download_retry(ids, pending)
            self.j["pending"] = ids + list(pending)
            self.save()
            self.last_error.clear()
            deferred = self.run_batch(ids, list(islice(pending, self.batch)), reuse) or []
            pending.extendleft(reversed(deferred))
            # A successful capture can still carry the earlier download error until its MIDI verifies.
            settling = {job["id"] for job in self.conversion_jobs() if job["active"] is not None}
            for i in dict.fromkeys(ids + self.late_retries):
                if (i not in deferred and i not in settling and i in self.j["failures"]
                        and self.tries.get(i, 0) < 3 and i not in pending):
                    pending.append(i)
            self.late_retries.clear()
            self.j["pending"] = list(pending)
            self.save()
        while self.processing:
            self.finish_processing()


def restore_autoplay(music, path):
    if path.exists():
        previous = json.loads(path.read_bytes())["previous"]
        if previous and music("autoplay", expected=False, target=True) is not True:
            raise MusicTimeout("Music AutoPlay restoration is pending")
        path.unlink()


@contextmanager
def manage_autoplay(music, path, needed, session=None):
    saved = json.loads(path.read_bytes()) if path.exists() else {}
    if not needed:
        restore_autoplay(music, path)
    elif not (session and saved.get("session") == session and saved.get("applied")):
        try:
            current = music("autoplay")
        except (RuntimeError, subprocess.SubprocessError) as error:
            print(f"Could not read Music AutoPlay: {error}", file=sys.stderr, flush=True)
            current = None
        if current is None:
            print("Music AutoPlay control unavailable. Watching each track boundary.", flush=True)
        elif current:
            saved = {"previous": True, "session": session}
            atomic_json(path, saved)
            if music("autoplay", expected=True, target=False) is not False:
                raise MusicTimeout("Music did not confirm disabling AutoPlay")
            print("Music AutoPlay disabled for this playlist run.", flush=True)
        if session and current is not None:
            atomic_json(path, dict(saved, previous=saved.get("previous", current), session=session, applied=True))
    try:
        yield
    finally:
        if not session:
            restore_autoplay(music, path)


def restore_download_quality(music, path):
    if not path.exists():
        return
    saved = json.loads(path.read_bytes())
    previous, target = saved["previous"], saved["target"]
    if previous != target:
        # Music compares and verifies the values in the same settings window.
        current = music("downloadQuality", expected=target, target=previous, restore=True)
        if current == target or not isinstance(current, dict):
            raise MusicTimeout("Music download quality restoration is pending")
        if current != previous:
            print("Music download quality was changed separately. Keeping the current setting.", flush=True)
    path.unlink()


def apply_download_quality(music, path, quality, session):
    if quality == "system":
        restore_download_quality(music, path)
        return

    saved = json.loads(path.read_bytes()) if path.exists() else None
    previous = None
    if saved:
        requested = saved.get("requested", saved["target"]["tier"])
        if requested != quality:
            restore_download_quality(music, path)
        elif session and saved.get("session") == session and saved.get("applied"):
            return
        else:
            current = music("downloadQuality")
            if current == saved["target"]:
                saved.update(session=session, applied=True, requested=quality)
                atomic_json(path, saved)
                return
            # A crashed write may not have taken effect. Use the actual setting
            # as the baseline, including an independent change made by the user.
            previous = current
    if previous is None:
        previous = music("downloadQuality")
    target = {"enabled": True, "tier": quality} if quality != "aac" or previous["enabled"] else previous
    if previous == target and not session:
        path.unlink(missing_ok=True)
        return
    receipt = {"previous": previous, "target": target, "requested": quality, "session": session,
               "applied": previous == target}
    atomic_json(path, receipt)
    if previous != target:
        if music("downloadQuality", expected=previous, target=target) != target:
            raise MusicTimeout("Music did not confirm the requested download quality")
        if session:
            atomic_json(path, dict(receipt, applied=True))


@contextmanager
def download_quality(music, path, quality, session=None):
    apply_download_quality(music, path, quality, session)
    try:
        yield
    finally:
        if not session:
            restore_download_quality(music, path)


def restore_managed_settings(music, directory):
    if not has_music_console():
        raise MusicSessionUnavailable("playback settings restoration is pending until login")
    errors = []
    for restore in (CaptureVolume(music, directory / "capture-volume.json").restore,
                    lambda: restore_autoplay(music, directory / "autoplay.json"),
                    lambda: restore_download_quality(music, directory / "download-quality.json")):
        try:
            restore()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
    if errors:
        raise MusicTimeout("playback settings restoration pending: " + ", ".join(errors))


def main(argv):
    binary, output, device, mode, name, batch, quality, script = argv
    root = Path(output).resolve()
    if "MCAT_PROGRESS_FD" in os.environ:
        controller_status.fd = int(os.environ.pop("MCAT_PROGRESS_FD"))
        os.set_inheritable(controller_status.fd, False)
        os.set_blocking(controller_status.fd, False)
        controller_status.send()
    music = Music(script)
    lockdir = Path.home() / "Library/Application Support/MusicCat"
    if not has_music_console():
        raise MusicSessionUnavailable("waiting for this user's macOS desktop session")
    source = music("source", name=name)
    library = Library(root, mode, requirements(mode))

    def record(active, track):
        prior = controller.j["failures"].get(track["id"], {})
        ceiling = prior.get("retryCaptureLevel", 40 if prior.get("reason") == CLIPPED_TAKE else None)
        def prepare_volume(previous=None):
            volume.prepare(previous, maximum=ceiling)
        def take():
            wait_for_idle_input(device, music, controller.downloads.pump)
            return capture(binary, root, device, mode, music, active, track,
                           controller.downloads.pump, prepare_volume, source["pid"])
        try:
            return retry_interrupted_take(track["id"], take, controller.downloads.pump)
        except ClippedCapture as error:
            error.playback_level = volume.last_audible
            raise

    controller = Playlist(
        root, source, mode, int(batch), music, library, record, CheckedCaptures(root, source["pid"], mode, binary),
    )
    volume = CaptureVolume(music, lockdir / "capture-volume.json", controller.j.get("captureFallbackLevel", 55))

    @contextmanager
    def playback_settings(needed):
        session = os.environ.get("MCAT_SETTINGS_SESSION")
        if needed:
            try:
                if music("dismissVolumeNotice"):
                    print("Dismissed Music's minimum-volume startup notice.", flush=True)
            except (RuntimeError, subprocess.SubprocessError) as error:
                print(f"Could not check Music's startup notice: {error}", file=sys.stderr, flush=True)
        with download_quality(music, lockdir / "download-quality.json", quality if needed else "system",
                              session), \
                manage_autoplay(music, lockdir / "autoplay.json", needed, session):
            try:
                yield
            finally:
                if not session:
                    volume.restore()

    try:
        controller.run(playback_settings)
    finally:
        if controller.j["active"]:
            unwinding = sys.exc_info()[0] is not None
            try:
                music("stop", **controller.j["active"])
            except (RuntimeError, MusicSessionUnavailable, subprocess.SubprocessError) as error:
                if not unwinding:
                    raise
                print(f"Could not stop the active Music buffer: {error}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--download-catalog":
        print(json.dumps(mp4_catalog(Path(sys.argv[2]))))
        sys.exit(0)

    def interrupted(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--restore-playback-settings":
            restore_managed_settings(Music(sys.argv[2]), Path.home() / "Library/Application Support/MusicCat")
        else:
            main(sys.argv[1:])
    except KeyboardInterrupt:
        print("Playlist interrupted. Run the same command to resume.", file=sys.stderr)
        sys.exit(130)
    except MusicSettingsBusy as error:
        print("mcat: Music settings busy:", error, file=sys.stderr, flush=True)
        sys.exit(os.EX_UNAVAILABLE)
    except MusicSessionUnavailable as error:
        print("mcat: Music session unavailable:", error, file=sys.stderr, flush=True)
        sys.exit(os.EX_UNAVAILABLE)
    except (ControllerRestart, MusicTimeout, PlaylistIncomplete) as error:
        print("mcat:", error, file=sys.stderr, flush=True)
        sys.exit(os.EX_TEMPFAIL)
    except Exception as error:
        print("mcat:", error, file=sys.stderr)
        sys.exit(1)
