import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

try:
    import mido
except ImportError:
    if __name__ == "__main__":
        print("The optional mobile library tests require mido.")
        sys.exit(77)
    raise

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "web"))
import library_server as web


def performance(note=60):
    midi = mido.MidiFile()
    part = midi.add_track()
    part.append(mido.Message("note_on", note=note, velocity=83))
    part.append(mido.Message("note_off", note=note, time=960))
    output = io.BytesIO()
    midi.save(file=output)
    return output.getvalue()


class MobileLibraryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Library"
        self.folder = self.root / "Sonatas" / "midi"
        self.folder.mkdir(parents=True)
        self.cache = Path(temp.name) / "cache"
        self.cache.mkdir()
        self.library = web.Catalogue(self.root, self.cache, interval=0)
        self.addCleanup(self.library.durations.close)

    def add_midi(self, name, data):
        path = self.folder / name
        path.write_bytes(data)
        then = time.time() - 20
        os.utime(path, (then, then))
        return path

    def test_live_index_follows_completed_files_and_manifest_checksums(self):
        p = self.add_midi("movement.mid", performance())
        cover = self.folder / "Cover.jpg"
        cover.write_bytes(b"art")
        self.add_midi("incomplete.mid", b"MThd\x00")
        (self.folder / "alias.mid").symlink_to(p)
        rejected = self.root / ".Rejected"
        rejected.mkdir()
        (rejected / "discarded.mid").write_bytes(p.read_bytes())
        self.library.refresh()
        self.assertEqual(len(self.library.tracks), 1)
        t = next(iter(self.library.tracks.values()))
        self.assertEqual((t.info["title"], t.info["seconds"]), ("movement", 1))
        self.assertEqual([c[1] for c in self.library.covers.values()], [cover])
        initial = self.library.etag
        manifest = self.folder.parent / "album.json"
        manifest.write_text(json.dumps({"album": "Sonatas", "tracks": {"session": {
            "metadata": {"name": "Allegro", "artist": "Pianist", "purchaserAccount": "private@example.invalid"},
            "takes": [{"files": {"midi": {"path": "midi/movement.mid", "sha256": t.sha,
                                         "size": p.stat().st_size}}}]}}}))
        self.library.refresh()
        self.assertNotEqual(initial, self.library.etag)
        self.assertEqual(self.library.tracks[t.info["id"]].info["title"], "Allegro")
        self.assertNotIn(b"private@example", self.library.body)
        self.assertNotIn(str(self.root).encode(), self.library.body)
        p.write_bytes(performance(72))
        self.library.refresh()
        self.assertFalse(self.library.tracks)
        p.unlink()
        self.add_midi("second.midi", performance(65))
        self.library.refresh()
        self.assertEqual([t.info["title"] for t in self.library.tracks.values()], ["second"])

    def test_warm_index_reuses_verified_midi_durations_after_restart(self):
        p = self.add_midi("first.mid", performance())
        self.library.refresh()
        reopened = web.Catalogue(self.root, self.cache, interval=0)
        self.addCleanup(reopened.durations.close)
        with patch.object(mido, "MidiFile", side_effect=AssertionError("unexpected full decode")):
            reopened.refresh()
        self.assertEqual(next(iter(reopened.tracks.values())).sha, hashlib.sha256(p.read_bytes()).hexdigest())

    def test_browser_range_download_and_private_fields(self):
        midi = self.add_midi("作品 2.mid", performance())
        self.library.refresh()
        t = next(iter(self.library.tracks.values()))
        cache = self.cache / "audio"
        cache.mkdir()
        renders = web.Renders(cache, Path(sys.executable), Path(sys.executable))
        self.addCleanup(renders.cache_lock.close)
        preview = b"0123456789abcdef"
        renders.path(t).write_bytes(preview)
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        server.catalogue, server.renders = self.library, renders
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host = f"http://127.0.0.1:{server.server_port}"
        tail = f'/{t.info["id"]}/{t.sha}'
        with urlopen(host + "/api/library") as result:
            tag = result.headers["ETag"]
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(host + "/api/library", headers={"If-None-Match": tag}))
        self.assertEqual(exc.exception.code, 304)
        with urlopen(host + "/midi" + tail) as result:
            self.assertEqual(result.read(), midi.read_bytes())
            self.assertIn("filename*=UTF-8''", result.headers["Content-Disposition"])
        for spec, expected in [("0-1", preview[:2]), ("4-", preview[4:]), ("-3", preview[-3:])]:
            with urlopen(Request(host + "/listen" + tail, headers={"Range": "bytes=" + spec})) as result:
                self.assertEqual((result.status, result.read()), (206, expected))
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(host + "/listen" + tail, headers={"Range": "bytes=99-"}))
        self.assertEqual(exc.exception.code, 416)
        with self.assertRaises(HTTPError) as exc:
            urlopen(host + "/album.json")
        self.assertEqual(exc.exception.code, 404)

    def test_duplicate_listeners_share_one_render_and_cache_evicts_old_audio(self):
        self.add_midi("performance.mid", performance())
        self.library.refresh()
        track = next(iter(self.library.tracks.values()))
        audio = self.cache / "audio"
        audio.mkdir()
        render = web.Renders(audio, Path(sys.executable), Path(sys.executable), limit=8)
        self.addCleanup(render.cache_lock.close)
        old = audio / "old.m4a"
        old.write_bytes(b"123456")
        entered, finish = threading.Event(), threading.Event()
        calls = []

        def write_preview(t, path):
            calls.append(t.sha)
            entered.set()
            self.assertTrue(finish.wait(3))
            path.write_bytes(b"abcdef")
            render.prune(path)

        with patch.object(render, "render", side_effect=write_preview):
            _, _, event = render.get(track, start=True)
            self.assertTrue(entered.wait(2))
            state, _, second = render.get(track, start=True)
            self.assertEqual(state, "rendering")
            self.assertIs(event, second)
            finish.set()
            self.assertTrue(event.wait(3))
        self.assertEqual(calls, [track.sha])
        self.assertEqual(render.get(track)[0], "ready")
        self.assertFalse(old.exists())


if __name__ == "__main__":
    unittest.main()
