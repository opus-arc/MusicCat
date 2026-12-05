"""Fault and recovery checks for the managed playlist coordinator."""

import json
import os
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import playlist as p


class FakeMusic:
    def __init__(self, root):
        self.root = root
        self.paths = {}
        self.buffers = {}
        self.created = []
        self.removed = []
        self.max_owned = 0
        self.block_cleanup = False
        self.player_state = "stopped"

    def __call__(self, action, **args):
        ident = args.get("id")
        key = args.get("token")
        if action == "state":
            return self.player_state
        if action == "create":
            self.buffers[key] = []
            self.created.append(key)
            return key[:16]
        if action == "members":
            return self.buffers.get(key, [])
        if action == "fill":
            self.buffers[key] = args["ids"]
            return args["ids"]
        if action == "download":
            for i in args["ids"]:
                asset = self.root / (i + ".m4p")
                asset.write_bytes(b"test fixture")
                self.paths[i] = asset
            self.max_owned = max(self.max_owned, len(self.paths) - int("local" in self.paths))
        elif action == "status":
            path = self.paths.get(ident)
            return {
                "id": ident,
                "kind": "fileTrack" if path else "sharedTrack",
                "cloud": "subscription",
                "path": str(path) if path else None,
                "seconds": 12,
                "title": ident,
            }
        elif action == "evict":
            if self.block_cleanup:
                raise RuntimeError("cleanup unavailable")
            assert ident in self.buffers[key] and ident != "local"
            assert str(self.paths[ident]) == args["path"]
            self.paths.pop(ident).unlink()
            self.removed.append(ident)
        elif action == "stop":
            pass
        elif action == "delete":
            self.buffers.pop(key, None)
        else:
            raise AssertionError(action)
        return True


class CaptureLedger:
    def __init__(self):
        self.done = set()
        self.calls = []
        self.fail = {}

    def verify(self, ident):
        return ident in self.done

    def record(self, _, track):
        ident = track["id"]
        self.calls.append(ident)
        if self.fail.get(ident, 0):
            self.fail[ident] -= 1
            raise RuntimeError("simulated recording failure")
        self.done.add(ident)


class PlaylistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.music = FakeMusic(self.root)
        self.ledger = CaptureLedger()
        self.no_sleep = patch.object(p.time, "sleep")
        self.sleep = self.no_sleep.start()
        self.addCleanup(self.no_sleep.stop)
        lock_probe = patch.object(p, "music_session_locked", return_value=False)
        self.screen_locked = lock_probe.start()
        self.addCleanup(lock_probe.stop)

    def controller(self, ids, size=2):
        return p.Playlist(
            self.root,
            {"pid": "1212121212121212", "ids": ids},
            "m",
            size,
            self.music,
            self.ledger,
            self.ledger.record,
        )

    def test_order_retries_bounds_and_preexisting_downloads(self):
        asset = self.root / "already.m4p"
        asset.write_bytes(b"old")
        self.music.paths["local"] = asset
        self.ledger.fail["a"] = 1
        c = self.controller(["a", "b", "local", "c", "b"])
        c.run()
        self.assertEqual(self.ledger.calls, ["a", "b", "local", "c", "a"])
        self.assertEqual(self.music.removed, ["b", "c", "a"])
        self.assertLessEqual(self.music.max_owned, 2)
        self.assertEqual(asset.read_bytes(), b"old")
        self.assertFalse(self.music.buffers)
        self.assertEqual(json.loads(c.path.read_bytes())["pending"], [])
        self.controller(["a", "b", "local", "c", "b"]).run()
        self.assertEqual(len(self.ledger.calls), 5)

    def test_resume_cleanup_without_replaying_or_new_downloads(self):
        self.music.block_cleanup = True
        with self.assertRaisesRegex(RuntimeError, "cleanup unavailable"):
            self.controller(["a", "b"], 1).run()
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertIn("a", self.music.paths)
        self.assertNotIn("b", self.music.paths)
        self.music.block_cleanup = False
        self.controller(["a", "b"], 1).run()
        self.assertEqual(self.ledger.calls, ["a", "b"])
        self.assertEqual(self.music.removed, ["a", "b"])
        self.assertEqual(len(self.music.created), 2)

    def test_confirmed_remote_download_failure_retries_after_other_tracks(self):
        native = self.music
        submissions = []

        def music(action, **args):
            if action == "download":
                submissions.extend(args["ids"])
                if args["ids"] == ["unavailable"]:
                    return {"watchErrors": True}
            if action == "downloadFailure":
                return {"id": "unavailable", "reason": "Music error 8363"}
            return native(action, **args)

        controller = self.controller(["unavailable", "ok"], 1)
        controller.music = music
        with self.assertRaisesRegex(RuntimeError, "1 tracks still pending"):
            controller.run()
        self.assertEqual(submissions, ["unavailable", "ok", "unavailable", "unavailable"])
        self.assertEqual(controller.j["pending"], ["unavailable"])
        self.assertEqual(controller.j["owned"], {})
        self.assertIn("8363", controller.j["failures"]["unavailable"]["reason"])
        self.assertEqual(native.removed, ["ok"])

    def test_permanent_failure_stays_pending_and_keeps_its_download(self):
        self.ledger.fail["a"] = 3
        c = self.controller(["a", "b"], 1)
        with self.assertRaisesRegex(RuntimeError, "still pending"):
            c.run()
        self.assertIn("a", json.loads(c.path.read_bytes())["pending"])
        self.assertTrue(self.music.paths["a"].is_file())
        self.assertNotIn("a", self.music.removed)
        self.controller(["a", "b"], 1).run()
        self.assertEqual(self.music.removed, ["a", "b"])

    def test_broken_import_does_not_block_healthy_tracks(self):
        self.music.paths["old"] = self.root / "missing-original.wav"
        c = self.controller(["old", "b"], 2)
        with self.assertRaisesRegex(RuntimeError, "still pending"):
            c.run()
        self.assertEqual(self.ledger.calls, ["b"])
        self.assertEqual(self.music.removed, ["b"])
        self.assertEqual(c.j["pending"], ["old"])
        self.assertFalse(c.j["owned"])
        self.assertIn("local file is missing", c.j["failures"]["old"]["reason"])

    def test_unrelated_player_is_checked_before_download(self):
        self.music.player_state = "playing"
        with self.assertRaisesRegex(RuntimeError, "Pause or stop"):
            self.controller(["a"]).run()
        self.assertFalse(self.music.buffers)
        self.assertFalse(self.music.paths)

    def test_interrupt_locked_cleanup_then_resume(self):
        controller = self.controller(["a", "b"], 1)
        self.screen_locked.return_value = True

        def interrupt_wait(seconds):
            if seconds == 3:
                raise KeyboardInterrupt()

        self.sleep.side_effect = interrupt_wait
        with self.assertRaises(KeyboardInterrupt):
            controller.run()
        journal = json.loads(controller.path.read_bytes())
        self.assertEqual(journal["failures"]["a"]["stage"], "waitingForUnlock")
        self.assertEqual(journal["pending"], ["a", "b"])
        self.assertEqual(set(self.music.paths), {"a"})
        self.assertFalse(self.music.removed)
        self.assertEqual(self.ledger.calls, ["a"])

        self.screen_locked.return_value = False
        self.sleep.side_effect = None
        self.controller(["a", "b"], 1).run()
        self.assertEqual(self.ledger.calls, ["a", "b"])
        self.assertEqual(self.music.removed, ["a", "b"])

    def test_unlock_rechecks_recordings_before_cleanup(self):
        controller = self.controller(["a", "b"], 1)
        self.screen_locked.return_value = True

        def unlock(seconds):
            if seconds == 3:
                self.assertEqual(set(self.music.paths), {"a"})
                self.assertFalse(self.music.removed)
                self.ledger.done.remove("a")
                self.screen_locked.return_value = False

        self.sleep.side_effect = unlock
        controller.run()
        self.assertEqual(self.ledger.calls, ["a", "a", "b"])
        self.assertEqual(self.music.removed, ["a", "b"])
        self.assertEqual(controller.j["failures"], {})

    def test_album_repair_and_same_size_corruption(self):
        album = self.root / "Mcat Library" / "Album"
        folder = album / "midi"
        folder.mkdir(parents=True)
        path = folder / "First.mid"
        data = struct.pack(">4sIHHH4sI", b"MThd", 6, 0, 1, 96, b"MTrk", 4) + bytes.fromhex("00ff2f00")
        path.write_bytes(data)
        files = {"midi": {"path": "midi/First.mid", "size": len(data), "sha256": p.sha256(path)}}
        doc = {
            "schema": 1,
            "album": "Album",
            "tracks": {
                "abc": {
                    "metadata": {"name": "First"},
                    "takes": [{"mode": "m", "files": files, "artworkExpected": False}],
                }
            },
        }
        mirror = self.root / ".mcat-index" / "Album.json"
        p.atomic_json(mirror, doc)
        library = p.Library(self.root, "m", {"midi"})
        self.assertTrue(library.verify("abc"))
        self.assertTrue((album / "album.json").is_file())
        moved = album / "misfiled.bin"
        path.rename(moved)
        (album / "album.json").write_text("{")
        self.assertTrue(library.verify("abc"))
        self.assertEqual(path.read_bytes(), data)
        moved.unlink()
        path.write_bytes(b"x" * len(data))
        self.assertFalse(library.verify("abc"))
        moved.write_bytes(data)
        self.assertTrue(library.verify("abc"))
        self.assertEqual(path.read_bytes(), b"x" * len(data))
        self.assertEqual((folder / "First (recovered 1).mid").read_bytes(), data)
        self.assertEqual(json.loads(mirror.read_bytes()), json.loads((album / "album.json").read_bytes()))
        self.assertFalse(library.verify("other"))
        self.assertFalse(p.Library(self.root, "r", {"m4a", "flac"}).verify("abc"))

    def test_midi_events_and_running_status(self):
        valid = bytes.fromhex("00 90 3c 40 81 00 3c 00 00 ff 2f 00")
        self.assertTrue(p.midi_track_ok(valid))
        for broken in ("00 3c 40", "00 90 3c", "00 ff 01 20 41", "00 ff 2f 00 00", "00 f0 01 7f"):
            self.assertFalse(p.midi_track_ok(bytes.fromhex(broken)))
        with self.assertRaises(ValueError):
            p.midi_track_ok(bytes.fromhex("ff ff ff ff 01"))

    def test_download_package_must_have_a_finished_media_stream(self):
        pkg = self.root / "Song.movpkg"
        pkg.mkdir()
        t = {"kind": "fileTrack", "seconds": 10, "path": str(pkg)}
        self.assertIsNone(p.download_signature(t))
        manifest = pkg / "media.m3u8"
        manifest.write_text("#EXTM3U\n#EXTINF:10.0,\n#EXT-X-BYTERANGE:8@0\nx.mp4\n#EXT-X-ENDLIST\x00")
        (pkg / "part.frag").write_bytes(b"x")
        self.assertIsNone(p.download_signature(t))
        (pkg / "part.frag").write_bytes(b"12345678")
        self.assertIsNotNone(p.download_signature(t))
        descriptor = pkg / "StreamInfoBoot.xml"
        descriptor.write_text(
            '<Info><Complete>YES</Complete><ISEG PATH="header" Len="2"/><SEG PATH="part.frag" Len="8"/></Info>'
        )
        self.assertIsNone(p.download_signature(t))
        (pkg / "header").write_bytes(b"ok")
        self.assertIsNotNone(p.download_signature(t))
        descriptor.write_text(descriptor.read_text().replace("YES", "NO"))
        self.assertIsNone(p.download_signature(t))
        descriptor.unlink()
        t["seconds"] = 30
        self.assertIsNone(p.download_signature(t))


class SessionTests(unittest.TestCase):
    def test_detects_lock_only_for_own_active_session(self):
        session = {
            "kCGSSessionUserIDKey": os.getuid(),
            "kCGSSessionOnConsoleKey": True,
            "CGSSessionScreenIsLocked": True,
        }
        for change, expected in (
            ({}, True),
            ({"kCGSSessionUserIDKey": os.getuid() + 1}, False),
            ({"kCGSSessionOnConsoleKey": False}, False),
            ({"CGSSessionScreenIsLocked": False}, False),
        ):
            with self.subTest(change=change):
                record = {"IOConsoleUsers": [dict(session, **change)]}
                with patch.object(p.subprocess, "check_output", return_value=plistlib.dumps(record)):
                    self.assertEqual(p.music_session_locked(), expected)


if __name__ == "__main__":
    unittest.main()
