"""Fault and recovery checks for the managed playlist coordinator."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import plistlib
import struct
import sys
import tempfile
from threading import Event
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
        if action == "cancelStalledDownload":
            return None
        if action == "fill":
            self.buffers[key] = args["ids"]
            return args["ids"]
        if action == "download":
            for i in args["ids"]:
                asset = self.root / (i + ".m4p")
                asset.write_bytes(b"".join(struct.pack(">I4s", 9, t) + b"x" for t in (b"ftyp", b"moov", b"mdat")))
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
            members = args["order"] if args.get("sourceOnly") else self.buffers[key]
            assert ident in members and ident != "local"
            assert str(self.paths[ident]) == args["path"]
            self.paths.pop(ident).unlink()
            self.removed.append(ident)
        elif action == "stop":
            pass
        elif action == "delete":
            assert not args.get("sourceOnly")
            self.buffers.pop(key, None)
        else:
            raise AssertionError(action)
        return True


class CaptureLedger:
    def __init__(self):
        self.done = set()
        self.calls = []
        self.fail = {}
        self.local_errors = {}

    def verify(self, ident, rebuild=False, *, fresh=False):
        return ident in self.done

    def identify(self, ident, store, *, recorded=False):
        return False

    def refresh(self, force=False):
        pass

    def record(self, _, track):
        ident = track["id"]
        self.calls.append(ident)
        if self.fail.get(ident, 0):
            self.fail[ident] -= 1
            raise RuntimeError("simulated recording failure")
        self.done.add(ident)


class StagedTakes:
    """An offline worker that stays busy until the controller explicitly joins it."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.files = set()
        self.worker = None
        self.conversions = []
        self.failures = {}

    def ready(self, ident):
        return ident in self.files

    def queued(self):
        return sorted(self.files)

    def prepare_resume(self, ident):
        return 12, None

    def start(self, ident):
        assert self.worker is None and ident in self.files
        self.worker = ident
        self.conversions.append(ident)
        return self

    def poll(self):
        return None

    def wait(self, proc, pump, deadline):
        assert proc is self
        ident, self.worker = self.worker, None
        if self.failures.get(ident, 0):
            self.failures[ident] -= 1
            return 1
        self.ledger.done.add(ident)
        return 0

    def discard(self, ident):
        self.files.remove(ident)


class PlaylistTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        poll = patch.object(p, "DOWNLOAD_POLL", 0.002)
        poll.start()
        self.addCleanup(poll.stop)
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

    def test_offline_work_overlaps_next_capture_in_order_across_buffers(self):
        ids = ["a", "b", "c", "d", "e"]
        c = self.controller(ids)
        stages = c.pipeline = StagedTakes(self.ledger)
        overlap = []
        def record(active, track):
            ident = track["id"]
            overlap.append((ident, stages.worker))
            self.assertIn(ident, self.music.paths)
            self.assertLessEqual(len(stages.files), 1)
            stages.files.add(ident)
        c.record = record
        c.run()
        self.assertEqual(overlap, list(zip(ids, [None, *ids[:-1]])))
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertLessEqual(self.music.max_owned, 2)
        self.assertFalse(stages.files or self.music.buffers or c.j["owned"] or c.j["pending"])

    def test_pending_retry_does_not_prefetch_an_already_converting_take(self):
        ids = ["retry", "next", "later"]
        c = self.controller(ids, 3)
        stages = c.pipeline = StagedTakes(self.ledger)
        requested = []

        def music(action, **args):
            if action == "download":
                requested.extend(args["ids"])
            return self.music(action, **args)

        def record(active, track):
            if track["id"] == "next":
                self.fill_window(c, list(c.downloads.plan))
            stages.files.add(track["id"])

        c.music, c.record = music, record
        with p.ThreadPoolExecutor(max_workers=1) as pool:
            c.downloads = p.DownloadWindow(c, pool)
            c.run_batch(["retry"], ["next", "later"])
            # A previously deferred ID can also appear in the next batch while
            # its checked take is finishing from the previous one.
            self.assertEqual(stages.worker, "retry")
            with patch.object(stages, "poll", return_value=0):
                c.run_batch(["next", "later", "retry"], [])

        self.assertEqual(requested, ids)
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(c.j["owned"])

    def test_short_tracks_continue_behind_one_long_conversion_within_the_buffer(self):
        ids = ["long", "short1", "short2", "short3", "short4", "last"]
        controller = self.controller(ids, 4)
        stages = controller.pipeline = StagedTakes(self.ledger)
        overlap = []
        def record(active, track):
            ident = track["id"]
            overlap.append((ident, stages.worker))
            self.assertLess(len(stages.files), 4)
            self.assertTrue(set(self.music.removed) <= self.ledger.done)
            if ident == "short3":
                self.assertFalse(self.music.removed)
                journal = json.loads(controller.path.read_bytes())
                self.assertEqual([j["id"] for j in journal["waitingCaptures"]], ["short1", "short2"])
            stages.files.add(ident)
        controller.record = record
        controller.run()
        self.assertEqual(overlap[:4], list(zip(ids[:4], [None, "long", "long", "long"])))
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertLessEqual(self.music.max_owned, 4)
        self.assertFalse(stages.files or controller.j.get("waitingCaptures"))

    def test_old_download_failure_does_not_promote_a_checked_take_to_the_next_batch(self):
        ids = ["old", "second", "third", "retry", "next", "last"]
        c = self.controller(ids, 4)
        stages = c.pipeline = StagedTakes(self.ledger)
        c.j["failures"]["retry"] = {"reason": "earlier download failed", "attemptsThisRun": 1}
        recording = []

        def record(active, track):
            ident = track["id"]
            recording.append(ident)
            if ident == "next":
                self.assertNotIn("retry", active["order"])
                self.assertIn("retry", stages.files)
            stages.files.add(ident)

        c.record = record
        c.run()
        self.assertEqual(recording, ids)
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(c.j["failures"] or c.j["owned"])

    def test_full_download_window_keeps_the_following_capture_in_order(self):
        self.check_full_window_rollover(resume=False)

    def test_resume_extends_short_source_buffer_while_previous_audio_converts(self):
        self.check_full_window_rollover(resume=True)

    def check_full_window_rollover(self, *, resume):
        previous = ["old1", "old2", "old3"]
        following = ["ready", "next", "third", "last"]
        ids = previous + following
        c = self.controller(ids, 4)
        stages = c.pipeline = StagedTakes(self.ledger)
        owned = [*previous, "ready"]
        self.music("download", ids=owned)
        for ident in owned:
            c.j["owned"][ident] = {"path": str(self.music.paths[ident])}
        source = {"sourceOnly": True, "pid": c.j["source"]}
        older = dict(source, token="previous", order=previous)
        c.j.update(retiring=older, pending=following)
        stages.files.update(previous)
        captured = []

        def record(active, track):
            ident = track["id"]
            if ident == "next":
                self.assertIn(stages.worker, previous)
                self.assertIn("old3", stages.files)
                self.assertEqual(json.loads(c.path.read_bytes())["active"]["order"], following)
            self.assertLess(len(stages.files), 4)
            self.assertTrue(set(self.music.removed) <= self.ledger.done)
            stages.files.add(ident)
            captured.append(ident)

        if resume:
            c.j.update(active=dict(source, token="current", order=["ready"]),
                       processing={"id": "old1", "seconds": 12, "catalog": None},
                       waitingCaptures=[{"id": i, "seconds": 12, "catalog": None} for i in previous[1:]])
            c.save()
            c = self.controller(ids, 4)
            c.pipeline, c.record = stages, record
            c.run()
        else:
            c.record = record
            with p.ThreadPoolExecutor(max_workers=1) as pool:
                c.downloads = p.DownloadWindow(c, pool)
                for ident in previous:
                    c.queue_capture(ident, None, 12, older)
                c.process_batches(p.deque(following), [])
        self.assertEqual(captured, following)
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertLessEqual(self.music.max_owned, 4)
        self.assertFalse(c.j["owned"] or c.j["pending"] or c.j.get("retiring"))

    def test_resume_releases_owned_download_of_a_published_checkpoint(self):
        ids = ["done", "local", "old", "next"]
        c = self.controller(ids, 3)
        stages = c.pipeline = StagedTakes(self.ledger)
        self.music("download", ids=ids[:3])
        for ident in ["done", "old"]:
            path = str(self.music.paths[ident])
            c.j["owned"][ident] = {"path": path, "fileIdentity": c.file_identity(path)}
        source = {"sourceOnly": True, "pid": c.j["source"]}
        c.j.update(retiring=dict(source, token="old", order=ids[:3]),
                   active=dict(source, token="active", order=["next"]),
                   processing={"id": "done", "seconds": 12, "catalog": None})
        stages.files.update(ids[:3])
        self.ledger.done.update(["done", "local"])
        c.recover_captures()
        self.assertNotIn("done", c.j["owned"])
        self.assertEqual(self.music.removed, ["done"])
        self.assertTrue(self.music.paths["local"].is_file())
        self.assertEqual(stages.worker, "old")
        self.assertEqual(stages.files, {"old"})

    def test_recovery_keeps_the_checkpoint_when_a_download_was_replaced(self):
        c = self.controller(["done", "next"])
        stages = c.pipeline = StagedTakes(self.ledger)
        self.music("download", ids=["done"])
        path = self.music.paths["done"]
        c.j["owned"]["done"] = {"path": str(path), "fileIdentity": c.file_identity(path)}
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(b"replacement download")
        replacement.replace(path)
        c.j["active"] = dict(sourceOnly=True, pid=c.j["source"], token="current", order=["done", "next"])
        self.ledger.done.add("done")
        stages.files.add("done")
        with self.assertRaisesRegex(p.ControllerRestart, "file was replaced"):
            c.recover_captures()
        self.assertEqual(path.read_bytes(), b"replacement download")
        self.assertEqual(stages.files, {"done"})
        self.assertEqual(c.j["failures"]["done"]["stage"], "removeDownload")
        self.assertFalse(self.music.removed)

    def test_repeated_id_at_head_of_saved_batch_does_not_wait_for_the_previous_batch(self):
        ids = ["old", "retry", "next", "last"]
        c = self.controller(ids, 4)
        stages = c.pipeline = StagedTakes(self.ledger)
        captured = []

        def record(_, track):
            ident = track["id"]
            captured.append(ident)
            if ident == "next":
                self.assertEqual(stages.worker, "old")
                self.assertIn("retry", stages.files)
            stages.files.add(ident)

        c.record = record
        with p.ThreadPoolExecutor(max_workers=1) as pool:
            c.downloads = p.DownloadWindow(c, pool)
            c.run_batch(["old", "retry"], ["next", "last"])
            c.run_batch(["retry", "next", "last"], [])
        self.assertEqual(captured, ids)
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)

    def test_checked_retry_that_fails_conversion_still_gets_a_fresh_take(self):
        ids = ["old", "second", "third", "retry", "next", "last"]
        c = self.controller(ids, 4)
        stages = c.pipeline = StagedTakes(self.ledger)
        c.j["failures"]["retry"] = {"reason": "earlier download failed"}
        stages.failures["retry"] = 2
        captured = []

        def record(_, track):
            captured.append(track["id"])
            stages.files.add(track["id"])

        c.record = record
        c.run()
        self.assertEqual(captured, [*ids, "retry"])
        self.assertEqual(stages.conversions.count("retry"), 3)
        self.assertEqual(set(self.music.removed), set(ids))
        self.assertFalse(c.j["pending"] or c.j["failures"] or stages.files)

    def test_restart_recovers_waiting_captures_and_unjournaled_last_take_in_order(self):
        ids = ["z", "q", "b", "a", "f"]
        controller = self.controller(ids, 4)
        stages = controller.pipeline = StagedTakes(self.ledger)
        recordings = []
        def record(active, track):
            ident = track["id"]
            recordings.append(ident)
            stages.files.add(ident)
            if ident == "a":
                raise KeyboardInterrupt()
        controller.record = record
        with self.assertRaises(KeyboardInterrupt):
            controller.run()
        self.assertEqual(stages.files, set(ids[:4]))
        self.assertFalse(self.music.removed)
        stages.worker = None
        resumed = self.controller(ids, 4)
        resumed.pipeline, resumed.record = stages, record
        resumed.run()
        self.assertEqual(recordings, ids)
        self.assertEqual(stages.conversions, ["z", *ids])
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(stages.files or resumed.j.get("waitingCaptures"))

    def test_restored_long_conversion_runs_while_next_unrecorded_piece_plays(self):
        ids = ["long", "short", "next", "last"]
        controller = self.controller(ids, 4)
        stages = controller.pipeline = StagedTakes(self.ledger)
        for ident in ids[:2]:
            self.music("download", ids=[ident])
            controller.j["owned"][ident] = {"path": str(self.music.paths[ident])}
        stages.files.update(ids[:2])
        controller.j.update(active={"sourceOnly": True, "pid": controller.j["source"], "token": "saved", "order": ids},
                            processing={"id": "long", "catalog": None, "seconds": 1200}, pending=ids)
        controller.save()
        resumed = self.controller(ids, 4)
        resumed.pipeline = stages
        captures = []
        def record(active, track):
            captures.append((track["id"], stages.worker))
            stages.files.add(track["id"])
        resumed.record = record
        resumed.run()
        self.assertEqual(captures, [("next", "long"), ("last", "long")])
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)

    def test_resume_overlapping_local_buffers_keeps_converting_during_capture(self):
        ids = ["old", "saved", "next"]
        c = self.controller(ids, 3)
        stages = c.pipeline = StagedTakes(self.ledger)
        self.music("download", ids=ids[:2])
        stages.files.update(ids[:2])
        for ident in ids[:2]:
            c.j["owned"][ident] = {"path": str(self.music.paths[ident])}
        source = {"sourceOnly": True, "pid": c.j["source"]}
        c.j.update(retiring=dict(source, token="previous", order=["old"]),
                   active=dict(source, token="current", order=["saved", "next"]),
                   processing={"id": "old", "seconds": 12, "catalog": None},
                   waitingCaptures=[{"id": "saved", "seconds": 12, "catalog": None}], pending=ids)
        captures = []

        def record(_, track):
            captures.append((track["id"], stages.worker))
            stages.files.add(track["id"])

        c.record = record
        c.run()
        self.assertEqual(captures, [("next", "old")])
        self.assertEqual(stages.conversions, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(stages.files or c.j["retiring"])

    def test_resumed_conversion_requires_unambiguous_source_and_buffer_ownership(self):
        c = self.controller(["old", "now", "later"], 2)
        source = {"sourceOnly": True, "pid": c.j["source"]}
        c.j["active"] = dict(source, token="current", order=["now"])
        previous = dict(source, token="previous", order=["old"])
        for change in ({"sourceOnly": False}, {"pid": "other"}, {"order": ["old", "now"]}, {"token": "current"}):
            with self.subTest(change=change):
                c.j["retiring"] = dict(previous, **change)
                self.assertFalse(c.recoverable_capture_owners({"old", "now"}))
        c.j["retiring"] = previous
        self.assertFalse(c.recoverable_capture_owners({"later"}))
        self.assertFalse(c.recoverable_capture_owners({"old", "now", "later"}))
        self.assertIs(c.recoverable_capture_owners({"old", "now"})["old"], previous)

    def test_unjournaled_capture_uses_its_manifest_catalog_id_before_recording_an_alias(self):
        ident = "0123456789ABCDEF"
        ids = [ident, "alias", "next"]
        controller = self.controller(ids, 3)
        stages = controller.pipeline = StagedTakes(self.ledger)
        stages.files.add(ident)
        disk = p.CheckedCaptures(self.root, controller.j["source"], "m", "mcat")
        directory = disk.directory / ident
        directory.mkdir(parents=True)
        manifest = {"seconds": 12, "metadata": {"id": ident, "catalogDetails": '{"trackId":"12345"}'}}
        (directory / "capture.json").write_text(json.dumps(manifest))
        stages.prepare_resume = disk.prepare_resume
        controller.j.update(active={"sourceOnly": True, "pid": controller.j["source"], "token": "saved", "order": ids},
                            pending=ids)
        recorded = []
        def record(active, track):
            recorded.append(track["id"])
            stages.files.add(track["id"])
        def identify(track_id, store, *, recorded=False):
            if not recorded and track_id == "alias" and store == "12345" and ident in self.ledger.done:
                self.ledger.done.add(track_id)
                return True
            return False
        controller.record, self.ledger.identify = record, identify
        with patch.object(p, "catalog_song_id", side_effect=lambda t: "12345" if t["id"] == "alias" else None):
            controller.run()
        self.assertEqual(recorded, ["next"])
        self.assertEqual(stages.conversions, [ident, "next"])

    def test_catalog_duplicate_waits_for_the_matching_queued_take(self):
        ids = ["a", "b", "duplicate", "c"]
        controller = self.controller(ids, 4)
        stages = controller.pipeline = StagedTakes(self.ledger)
        recordings = []
        def record(active, track):
            recordings.append(track["id"])
            stages.files.add(track["id"])
        def identify(ident, store, *, recorded=False):
            if not recorded and ident == "duplicate" and store == "same" and "b" in self.ledger.done:
                self.ledger.done.add(ident)
                return True
            return False
        controller.record, self.ledger.identify = record, identify
        with patch.object(p, "catalog_song_id", side_effect=lambda t: "same" if t["id"] in ("b", "duplicate") else t["id"]):
            controller.run()
        self.assertEqual(recordings, ["a", "b", "c"])
        self.assertEqual(self.music.removed, ids)

    def test_interrupted_overlap_resumes_both_checked_takes_without_playback(self):
        ids = ["a", "b", "c"]
        c = self.controller(ids)
        stages = c.pipeline = StagedTakes(self.ledger)
        calls = []
        def record(active, track):
            ident = track["id"]
            calls.append(ident)
            stages.files.add(ident)
            if ident == "b":
                raise KeyboardInterrupt()
        c.record = record
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        self.assertEqual(stages.files, {"a", "b"})
        self.assertEqual(self.music.removed, [])
        stages.worker = None  # The private process session has been retired.
        resumed = self.controller(ids)
        resumed.pipeline, resumed.record = stages, record
        resumed.run()
        self.assertEqual(calls, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertEqual(stages.files, set())

    def test_failed_conversion_reuses_audio_then_requeues_at_tail(self):
        ids = ["a", "b", "c", "d"]
        c = self.controller(ids)
        stages = c.pipeline = StagedTakes(self.ledger)
        stages.failures["b"] = 2
        recorded = []
        def record(active, track):
            ident = track["id"]
            recorded.append(ident)
            stages.files.add(ident)
        c.record = record
        c.run()
        self.assertEqual(sorted(recorded), ["a", "b", "b", "c", "d"])
        self.assertEqual(stages.conversions.count("b"), 3)
        self.assertEqual(set(self.music.removed), set(ids))
        self.assertFalse(stages.files or self.music.buffers or c.j["failures"])

    def test_empty_midi_retries_a_new_take_without_reconverting_the_same_audio(self):
        self.check_bad_take_retried(os.EX_DATAERR)

    def test_clipped_audio_retries_a_new_take_without_reconverting_the_same_audio(self):
        self.check_bad_take_retried(os.EX_IOERR)

    def test_recorder_clipping_gets_one_lower_level_retake_before_the_next_piece(self):
        controller = self.controller(["a", "b"], 2)
        recorded = []
        def record(active, track):
            ident = track["id"]
            ceiling = controller.j["failures"].get(ident, {}).get("retryCaptureLevel")
            recorded.append((ident, ceiling))
            if ident == "a" and len(recorded) <= 2:
                self.assertIn(ident, self.music.paths)
                error = p.ClippedCapture()
                error.playback_level = ceiling or 55
                raise error
            self.ledger.done.add(ident)
        controller.record = record
        controller.run()
        self.assertEqual(recorded, [("a", None), ("a", 41), ("b", None), ("a", 30)])
        self.assertEqual(self.music.removed, ["b", "a"])

    def test_silent_download_retries_after_fresh_recordings_on_resume(self):
        ids = ["a", "b", "c", "d"]
        first = self.controller(ids)
        self.music("download", ids=["a"])
        path = self.music.paths["a"]
        first.j["owned"]["a"] = {"path": str(path), "fileIdentity": first.file_identity(path)}
        first.j["failures"]["a"] = {"reason": p.SILENT_TAKE}
        first.j["pending"] = ids.copy()
        first.j["active"] = {"sourceOnly": True, "pid": first.j["source"], "order": ["a", "b"],
                             "token": "a" * 32, "playbackID": "a"}
        first.save()
        resumed = self.controller(ids)
        resumed.run()
        self.assertEqual(self.ledger.calls, ["b", "c", "d", "a"])
        self.assertFalse(resumed.j["failures"])

    def check_bad_take_retried(self, exit_code):
        ids = ["a", "b", "c"]
        c = self.controller(ids)
        stages = c.pipeline = StagedTakes(self.ledger)
        recorded = []
        def record(_, track):
            recorded.append(track["id"])
            stages.files.add(track["id"])
        wait = stages.wait
        def finish(proc, pump, deadline):
            if stages.worker == "b" and recorded.count("b") == 1:
                stages.worker = None
                return exit_code
            return wait(proc, pump, deadline)
        c.record, stages.wait = record, finish
        c.run()
        self.assertEqual(recorded, ["a", "b", "c", "b"])
        self.assertEqual(stages.conversions.count("b"), 2)
        self.assertEqual(set(self.music.removed), set(ids))
        self.assertFalse(stages.files or c.j["failures"])

    def test_resume_after_crossing_local_buffers_preserves_checked_audio(self):
        ids = ["a", "b", "c", "d"]
        stages = StagedTakes(self.ledger)
        c = self.controller(ids)
        c.pipeline = stages
        calls = []
        def record(active, track):
            ident = track["id"]
            stages.files.add(ident)
            calls.append(ident)
            if ident == "c":
                raise KeyboardInterrupt()
        c.record = record
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        snapshot = json.loads(c.path.read_bytes())
        self.assertEqual(snapshot["retiring"]["order"], ids[:2])
        self.assertEqual(snapshot["active"]["order"], ids[2:])
        self.assertEqual(snapshot["active"]["playbackID"], "c")
        self.assertFalse(self.music.created)
        self.assertEqual(stages.files, {"b", "c"})
        stages.worker = None
        resumed = self.controller(ids)
        resumed.record, resumed.pipeline = record, stages
        resumed.run()
        self.assertEqual(calls, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(stages.files or self.music.buffers)

    def test_resumes_and_removes_an_older_native_buffer_then_uses_local_buffers(self):
        c = self.controller(["a", "b", "c"], 1)
        token = "a" * 32
        self.music.buffers[token] = ["a"]
        self.music.buffers["unrelated"] = ["user-track"]
        c.j.update(active={"token": token, "pid": token[:16], "order": ["a"]}, pending=["a", "b", "c"])
        c.save()
        resumed = self.controller(["a", "b", "c"], 1)
        resumed.run()
        self.assertEqual(self.ledger.calls, ["a", "b", "c"])
        self.assertEqual(self.music.buffers, {"unrelated": ["user-track"]})
        self.assertFalse(self.music.created or resumed.j["active"])

    def test_single_slot_and_duplicate_catalog_recording(self):
        c = self.controller(["a", "b", "c"], 1)
        stages = c.pipeline = StagedTakes(self.ledger)
        calls = []
        def record(active, track):
            self.assertIsNone(stages.worker)
            calls.append(track["id"])
            stages.files.add(track["id"])
        def identify(ident, store, *, recorded=False):
            if not recorded and ident == "b" and "a" in self.ledger.done and store == "same-performance":
                self.ledger.done.add(ident)
                return True
            return False
        self.ledger.identify, c.record = identify, record
        with patch.object(p, "catalog_song_id", return_value="same-performance"):
            c.run()
        self.assertEqual(calls, ["a", "c"])
        self.assertEqual(self.music.max_owned, 1)
        self.assertEqual(self.music.removed, ["a", "b", "c"])

    def test_order_retries_bounds_and_preexisting_downloads(self):
        asset = self.root / "already.wav"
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
        self.assertFalse(self.music.created)

    def test_prefetch_during_playback_across_buffers_and_release_before_next_recording(self):
        starts, during = [], []
        ids = ["a", "b", "c", "d", "e"]
        c = self.controller(ids, 3)

        def record(active, track):
            ident = track["id"]
            starts.append((ident, list(self.music.paths), list(self.music.removed)))
            expected = ids[ids.index(ident):][:3]
            self.fill_window(c, expected)
            during.append(list(self.music.paths))
            self.ledger.record(active, track)

        c.record = record
        c.run()
        self.assertEqual(starts[0], ("a", ["a"], []))
        self.assertEqual([s[2] for s in starts], [ids[:i] for i in range(len(ids))])
        self.assertEqual(during, [ids[i:i+3] for i in range(len(ids))])
        self.assertLessEqual(self.music.max_owned, 3)

    def fill_window(self, controller, expected):
        deadline = p.time.monotonic() + 2
        while not all(i in controller.downloads.ready for i in expected):
            self.assertLess(p.time.monotonic(), deadline)
            controller.downloads.pump()
            if controller.downloads.job:
                p.wait([controller.downloads.job[2]], timeout=0.01)

    def test_ten_slot_buffer_fills_during_first_capture_with_one_held_download(self):
        ids = [f"track-{i}" for i in range(12)] + ["held"]
        c = self.controller(ids, 10)
        self.music("download", ids=["held"])
        c.j["owned"]["held"] = {"path": str(self.music.paths["held"])}
        stages = c.pipeline = StagedTakes(self.ledger)
        status_ids, recordings = [], []

        def music(action, **args):
            if action == "status":
                status_ids.append(args["id"])
            return self.music(action, **args)

        def record(active, track):
            ident = track["id"]
            recordings.append((ident, stages.worker))
            if ident == ids[0]:
                self.assertEqual(set(status_ids), {ident})
                self.assertEqual(set(self.music.paths), {ident, "held"})
                self.fill_window(c, ids[:9])
                self.assertEqual(set(self.music.paths), {*ids[:9], "held"})
            stages.files.add(ident)

        c.music, c.record = music, record
        c.run()
        self.assertEqual([i for i, worker in recordings], ids)
        self.assertEqual(recordings[1][1], ids[0])
        self.assertEqual(self.music.max_owned, 10)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(c.j["owned"] or self.music.created)

    def test_full_download_window_plays_existing_file_in_source_order(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                ids = ["local", "held"]
                c = self.controller(ids, 1)
                self.music("download", ids=ids)
                original = self.music.paths["local"]
                c.j["owned"]["held"] = {"path": str(self.music.paths["held"])}
                if resumed:
                    c.j["active"] = {"pid": c.j["source"], "token": "resume", "sourceOnly": True,
                                     "order": ["local"]}
                c.save()
                self.ledger.calls.clear()
                self.ledger.done.clear()
                self.music.removed.clear()
                c.run()
                self.assertEqual(self.ledger.calls, ids)
                self.assertEqual(self.music.removed, ["held"])
                self.assertTrue(original.is_file())
                self.assertFalse(c.j["owned"])

    def test_saturated_window_only_reads_stable_local_files(self):
        c = self.controller(["local", "held"], 1)
        self.music("download", ids=["held"])
        c.j["owned"]["held"] = {"path": str(self.music.paths["held"])}
        with p.ThreadPoolExecutor(max_workers=1) as pool:
            window = p.DownloadWindow(c, pool)
            window.set_plan(["local"])
            self.assertIsNone(window.take("local"))
            self.assertNotIn("local", self.music.paths)
            self.music("download", ids=["local"])
            original = self.music.paths["local"]
            def replace_before_confirmation(_):
                replacement = original.with_suffix(".replacement")
                replacement.write_bytes(original.read_bytes())
                os.utime(replacement, ns=(original.stat().st_atime_ns, original.stat().st_mtime_ns))
                replacement.replace(original)
                return False
            with patch.object(window.cancel, "wait", side_effect=replace_before_confirmation) as confirm:
                self.assertIsNone(window.take("local"))
                confirm.assert_called_once()
            original.write_bytes(b"partial")
            self.assertIsNone(window.take("local"))
            self.assertEqual(set(c.j["owned"]), {"held"})

    def test_next_local_track_records_while_previous_conversion_holds_the_last_download_slot(self):
        c = self.controller(["a", "local", "held"], 2)
        self.music("download", ids=["local", "held"])
        c.j["owned"]["held"] = {"path": str(self.music.paths["held"])}
        stages = c.pipeline = StagedTakes(self.ledger)
        captures = []

        def record(_, track):
            captures.append((track["id"], stages.worker))
            stages.files.add(track["id"])

        c.record = record
        c.run()
        self.assertEqual(captures[:2], [("a", None), ("local", "a")])
        self.assertEqual(self.music.removed, ["a", "held"])
        self.assertTrue(self.music.paths["local"].exists())
        self.assertEqual(self.music.max_owned, 2)

    def test_invalid_duration_in_lookahead_defers_only_that_track(self):
        c = self.controller(["a", "bad", "b"], 10)

        def music(action, **args):
            result = self.music(action, **args)
            if action == "status" and args["id"] == "bad":
                result["seconds"] = 0
            return result

        c.music = music
        with self.assertRaises(p.PlaylistIncomplete):
            c.run()
        self.assertEqual(self.ledger.calls, ["a", "b"])
        self.assertEqual(self.music.removed, ["a", "b"])
        self.assertEqual(c.j["pending"], ["bad"])
        self.assertIn("no duration", c.j["failures"]["bad"]["reason"])

    def test_interrupt_after_native_removal_resumes_the_same_prefetched_batch(self):
        ids = ["a", "b", "c", "d"]
        c = self.controller(ids, 3)

        def interrupted(action, **args):
            result = self.music(action, **args)
            if action == "evict" and args["id"] == "a":
                raise KeyboardInterrupt()
            return result

        c.music = interrupted
        def capture(active, track):
            self.fill_window(c, ids[:3])
            self.ledger.record(active, track)
        c.record = capture
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        old_active = json.loads(c.path.read_bytes())["active"]
        self.assertEqual(set(self.music.paths), {"b", "c"})
        resumed = self.controller(ids, 3)
        recorded = []

        def record(active, track):
            recorded.append((active["token"], track["id"]))
            self.ledger.record(active, track)

        resumed.record = record
        resumed.run()
        self.assertEqual(recorded[:2], [(old_active["token"], "b"), (old_active["token"], "c")])
        self.assertEqual(self.ledger.calls, ids)
        self.assertEqual(self.music.removed, ids)
        self.assertFalse(self.music.created)
        self.assertEqual(resumed.j["owned"], {})

    def test_batch_audit_requeues_artifact_damaged_after_early_eviction(self):
        c = self.controller(["a", "b", "c"], 2)

        def record(active, track):
            if track["id"] == "b":
                self.assertEqual(self.music.removed, ["a"])
                self.ledger.done.remove("a")
            self.ledger.record(active, track)

        c.record = record
        c.run()
        self.assertEqual(self.ledger.calls, ["a", "b", "c", "a"])
        self.assertEqual(self.music.removed, ["a", "b", "c", "a"])

    def test_unknown_transfer_keeps_an_unnamed_error_ambiguous(self):
        c = self.controller(["a", "b"], 2)
        checks = []

        def music(action, **args):
            if action == "download" and args["ids"] == ["a"] and not c.tries.get("a"):
                raise RuntimeError("Music did not confirm the download command")
            if action == "downloadFailure":
                checks.append((args["ids"], args["allowBlank"]))
                return None
            result = self.music(action, **args)
            return {"watchErrors": True} if action == "download" else result

        c.music = music
        c.run()
        self.assertIn((["b"], False), checks)
        self.assertEqual(self.ledger.calls, ["b", "a"])

    @contextmanager
    def simulated_download_timeout(self):
        # Advance only the download poll clock so a busy test runner cannot time out a ready file.
        elapsed = 0.0

        class DownloadEvent(Event):
            def wait(self, seconds):
                nonlocal elapsed
                elapsed += seconds
                return self.is_set()

        with (
            patch.object(p, "DOWNLOAD_POLL", 1),
            patch.object(p, "Event", DownloadEvent),
            patch.object(p, "time", wraps=p.time) as clock,
        ):
            clock.monotonic.side_effect = lambda: elapsed
            yield

    def test_native_download_finishing_after_timeout_releases_its_buffer_slot(self):
        ids = ["late", "a", "b", "c", "d", "e", "f"]
        c = self.controller(ids, 2)
        submissions = []

        def music(action, **args):
            if action == "download":
                submissions.extend(args["ids"])
                if args["ids"] == ["late"]:
                    return {"watchErrors": False}
            return self.music(action, **args)

        def record(active, track):
            self.ledger.record(active, track)
            if track["id"] == "a":
                # Music can expose an incomplete file before the asset is playable.
                stub = self.root / "late.m4p"
                stub.write_bytes(b"partial")
                self.music.paths["late"] = stub
            if track["id"] == "c":
                self.music("download", ids=["late"])  # The original native request completes.

        c.music, c.record = music, record
        with self.simulated_download_timeout():
            c.run()
        expected = ["a", "b", "c", "late", "d", "e", "f"]
        self.assertEqual(self.ledger.calls, expected)
        self.assertEqual(self.music.removed, expected)
        self.assertEqual(submissions.count("late"), 1)
        self.assertLessEqual(self.music.max_owned, 2)
        self.assertFalse(c.j["owned"])
        self.assertFalse(c.j["failures"])

    def test_stalled_remote_transfer_releases_one_slot_after_native_confirmation(self):
        ids = ["stalled", "next", "last"]
        c = self.controller(ids, 1)
        requests, cancellations = [], []
        def music(action, **args):
            if action == "download":
                ident = args["ids"][0]
                requests.append(ident)
                if ident == "stalled" and not cancellations:
                    return {"watchErrors": False}
            if action == "cancelStalledDownload":
                self.assertEqual(args["id"], "stalled")
                self.assertEqual(requests, ["stalled", "stalled"])
                cancellations.append(args["id"])
                return {"cancelled": args["id"]}
            return self.music(action, **args)
        c.music = music
        with self.simulated_download_timeout():
            c.run()
        self.assertEqual(requests, ["stalled", "stalled", "next", "last", "stalled"])
        self.assertEqual(self.ledger.calls, ["next", "last", "stalled"])
        self.assertEqual(cancellations, ["stalled"])
        self.assertFalse(c.j["owned"])
        self.assertFalse(c.j["failures"])

    def test_uncertain_cancellation_preserves_claim_across_restart(self):
        c = self.controller(["a"], 1)
        c.j["owned"]["a"] = {"path": None}
        err = p.NativeDownloadStalled("download did not finish")
        self.assertIs(p.DownloadWindow(c, None).reconcile_stall("a", err), err)
        c.save()
        resumed = self.controller(["a"], 1)
        self.assertTrue(resumed.j["owned"]["a"]["timedOutRemote"])
        def late(action, **args):
            if action == "cancelStalledDownload":
                self.music("download", ids=["a"])
                return {"cancelled": "a"}
            return self.music(action, **args)
        resumed.music = late
        self.assertIs(p.DownloadWindow(resumed, None).reconcile_stall("a", err), err)
        self.assertIn("a", resumed.j["owned"])
        self.assertFalse(self.music.removed)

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

    def test_resumed_network_failure_uses_a_free_slot_and_keeps_originals(self):
        ids = ["missed", "a", "b", "c", "d"]
        original = self.controller(ids)
        original.j["pending"] = ids[1:] + ["missed"]
        original.j["failures"]["missed"] = {"attemptsThisRun": 1, "reason":
            "Music download failed: 下载“Fugue”时发生了问题。 安全网络连接意外终止。 请检查与网络的连接。"}
        original.save()
        resumed = self.controller(ids)
        resumed.run()
        self.assertEqual(self.ledger.calls, ["a", "missed", "b", "c", "d"])
        self.assertEqual(self.music.removed, self.ledger.calls)
        self.assertLessEqual(self.music.max_owned, 2)
        self.assertEqual(resumed.j["failures"], {})

    def test_network_retry_waits_and_is_spent_once_across_restart(self):
        network = "Music download failed: 网络连接失败。 请检查与网络的连接处于活跃状态，然后重试。"
        general = "Music download failed: 下载“网络连接失败”时发生了问题。 发生未知错误(7518)。 请检查与网络的连接。"
        self.assertFalse(p.transient_network_rejection(general))
        self.assertFalse(p.transient_network_rejection("download did not finish"))
        ids = ["a", "b", "c", "missed"]
        controller = self.controller(ids)
        controller.downloads = p.DownloadWindow(controller, None)
        with patch.object(p.time, "time", return_value=100):
            controller.record_failure("missed", network, stage="download")
            controller.failed("missed", network)
        pending = p.deque(["c", "missed"])
        batch = ["a", "b"]
        with patch.object(p.time, "time", return_value=101):
            controller.include_download_retry(batch, pending)
        self.assertEqual(batch, ["a", "b"])
        with patch.object(p.time, "time", return_value=101 + p.NETWORK_RETRY_DELAY):
            controller.downloads.ready["b"] = {"id": "b"}
            controller.include_download_retry(batch, pending)
            self.assertEqual(batch, ["a", "b"])
            controller.downloads.ready.clear()
            controller.include_download_retry(batch, pending)
        self.assertEqual(batch, ["a", "missed"])
        self.assertEqual(list(pending), ["b", "c"])
        controller.j["pending"] = batch + list(pending)
        controller.save()
        resumed = self.controller(ids)
        resumed.downloads = p.DownloadWindow(resumed, None)
        resumed.record_failure("missed", network, stage="download")
        resumed.failed("missed", network)
        another = ["a", "b"]
        resumed.include_download_retry(another, p.deque(["c", "missed"]))
        self.assertEqual(another, ["a", "b"])

    def test_offline_message_and_7518_after_another_owned_download(self):
        offline = "Music download failed: 下载“Allegro”时发生了问题。 无法接通网络。"
        unknown = "Music download failed: 下载“无法接通网络”时发生了问题。 发生未知错误(7518)。 请检查与网络的连接。"
        other_error = "Music download failed: 下载“发生未知错误(7518)”时发生了问题。 发生未知错误(8363)。"
        self.assertTrue(p.transient_network_rejection(offline))
        self.assertFalse(p.transient_network_rejection(unknown))
        self.assertTrue(p.unknown_download_7518(unknown))
        self.assertFalse(p.unknown_download_7518(other_error))
        ids = ["a", "b", "missed", "other"]
        c = self.controller(ids)
        c.downloads = p.DownloadWindow(c, None)
        c.j["failures"] = {"missed": {"reason": unknown}, "other": {"reason": other_error}}
        pending = p.deque(["missed", "other"])
        batch = ["a", "b"]
        c.include_download_retry(batch, pending)
        self.assertEqual(batch, ["a", "b"])

        self.music("download", ids=["a"])
        track = self.music("status", id="a")
        signature = p.download_signature(track)
        c.remember_download("a", track, signature)  # A pre-existing file provides no recovery evidence.
        self.assertNotIn("networkRetryAt", c.j["failures"]["missed"])
        c.j["owned"]["a"] = {"path": None}
        with patch.object(p.time, "time", return_value=100):
            c.remember_download("a", track, signature)
            c.failed("missed", unknown)
            c.include_download_retry(batch, pending)
        self.assertEqual(batch, ["a", "b"])
        self.assertNotIn("networkRetryAt", c.j["failures"]["other"])
        self.assertEqual(c.j["failures"]["missed"]["networkRetryAt"], 100 + p.NETWORK_RETRY_DELAY)
        c.j["pending"] = batch + list(pending)
        c.save()
        resumed = self.controller(ids)
        resumed.downloads = p.DownloadWindow(resumed, None)
        with patch.object(p.time, "time", return_value=101 + p.NETWORK_RETRY_DELAY):
            resumed.include_download_retry(batch, pending)
        self.assertEqual(batch, ["a", "missed"])
        self.assertEqual(list(pending), ["b", "other"])
        resumed.failed("missed", "download did not finish")
        resumed.failed("missed", offline)
        self.assertIsNone(resumed.j["failures"]["missed"]["networkRetryAt"])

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

    def test_cleanup_waits_without_reissuing_the_command(self):
        controller = self.controller(["a"], 1)
        pending = iter(["waiting", "waiting", "clear"])
        removals = []
        def music(action, **args):
            if action == "cleanupDialog":
                self.assertEqual(controller.j["failures"]["a"]["stage"], "waitingForMusicDialog")
                return next(pending)
            if action == "evict":
                removals.append(args["id"])
                if len(removals) == 1:
                    raise p.MusicCleanupBlocked("Music notice")
            return self.music(action, **args)
        controller.music = music
        controller.run()
        self.assertEqual(removals, ["a", "a"])
        self.assertEqual(self.music.removed, ["a"])
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertFalse(controller.j["owned"])
        self.assertFalse(controller.j["failures"])

    def test_dialog_after_removal_reconciles_without_another_click(self):
        controller = self.controller(["a"], 1)
        def music(action, **args):
            if action == "cleanupDialog":
                return "clear"
            result = self.music(action, **args)
            if action == "evict":
                raise p.MusicCleanupBlocked("another Music dialog")
            return result
        controller.music = music
        controller.run()
        self.assertEqual(self.music.removed, ["a"])
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertFalse(controller.j["owned"])

    def test_focus_loss_before_cleanup_rechecks_the_download(self):
        controller = self.controller(["a"], 1)
        attempts = []
        def music(action, **args):
            if action == "evict":
                attempts.append(args["id"])
                if len(attempts) <= 2:
                    raise p.MusicCleanupFocusChanged("Song menu dismissed")
            return self.music(action, **args)
        controller.music = music
        controller.run()
        self.assertEqual(attempts, ["a"] * 3)
        self.assertEqual(self.music.removed, ["a"])
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertFalse(controller.j["failures"])

    def test_focus_retry_preserves_a_replaced_download(self):
        controller = self.controller(["a"], 1)
        attempts = []
        def music(action, **args):
            if action == "evict":
                attempts.append(args["id"])
                new_file = self.root / "replacement"
                new_file.write_bytes(b"independently replaced")
                new_file.replace(args["path"])
                raise p.MusicCleanupFocusChanged("selection changed")
            return self.music(action, **args)
        controller.music = music
        with self.assertRaisesRegex(RuntimeError, "file was replaced"):
            controller.run()
        self.assertEqual(attempts, ["a"])
        self.assertEqual(self.music.paths["a"].read_bytes(), b"independently replaced")
        self.assertIn("a", controller.j["owned"])

    def test_cleanup_dialog_interruption_and_changed_recording(self):
        controller = self.controller(["a"], 1)
        def music(action, **args):
            if action == "evict":
                raise p.MusicCleanupBlocked("choose a plan")
            if action == "cleanupDialog":
                raise KeyboardInterrupt
            return self.music(action, **args)
        controller.music = music
        with self.assertRaises(KeyboardInterrupt):
            controller.run()
        journal = json.loads(controller.path.read_bytes())
        self.assertEqual(journal["failures"]["a"]["stage"], "waitingForMusicDialog")
        self.assertIn("a", journal["owned"])
        def clear_after_damage(action, **args):
            if action == "cleanupDialog":
                self.ledger.done.remove("a")
                return "clear"
            return music(action, **args)
        controller.music = clear_after_damage
        controller.evict("a", controller.j["active"])
        self.assertEqual(self.music.removed, [])
        self.assertIn("a", controller.j["owned"])
        self.controller(["a"], 1).run()
        self.assertEqual(self.ledger.calls, ["a", "a"])
        self.assertEqual(self.music.removed, ["a"])

    def test_stalled_download_polling_backs_off_then_confirms_promptly(self):
        for available_at in (1, 180, None):
            with self.subTest(available_at=available_at):
                now = 0
                probes = []
                ident = str(available_at)
                controller = self.controller([ident])
                def music(action, **args):
                    if action == "download":
                        return {"watchErrors": True}
                    if action == "downloadFailure":
                        return None
                    if action == "status":
                        probes.append(now)
                        if available_at and now >= available_at and ident not in self.music.paths:
                            self.music("download", ids=[ident])
                    return self.music(action, **args)
                def advance(seconds):
                    nonlocal now
                    now += seconds
                    return False
                controller.music = music
                window = p.DownloadWindow(controller, None)
                remote = self.music("status", id=ident)
                with patch.object(p, "DOWNLOAD_POLL", 1), patch.object(p, "DOWNLOAD_TIMEOUT", 300), \
                        patch.object(p.time, "monotonic", side_effect=lambda: now), \
                        patch.object(window.cancel, "wait", side_effect=advance):
                    if available_at:
                        track, signature, _ = window.fetch(ident, remote, True, False, True)
                        self.assertEqual(track["id"], ident)
                        self.assertTrue(signature)
                        self.assertEqual(probes[-1] - probes[-2], 1)
                        self.assertLessEqual(now, available_at + 17)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "download did not finish"):
                            window.fetch(ident, remote, True, False, True)
                        self.assertEqual(now, 300)
                        self.assertLessEqual(len(probes), 26)

    def test_album_repair_and_same_size_corruption(self):
        album = self.root / "Mcat Library" / "Album"
        folder = album / "midi"
        folder.mkdir(parents=True)
        path = folder / "First.mid"
        data = struct.pack(">4sIHHH4sI", b"MThd", 6, 0, 1, 96, b"MTrk", 12) + bytes.fromhex("00903c4001803c0000ff2f00")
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

    def test_transient_status_errors_and_stalled_aac_finish_without_resubmitting(self):
        native, calls = self.music, []
        polls = 0
        data = b"".join(struct.pack(">I4s", 12, t) + b"data" for t in (b"ftyp", b"moov", b"mdat"))
        def music(action, **args):
            nonlocal polls
            if action == "download":
                calls.extend(args["ids"])
                result = native(action, **args)
                self.music.paths["a"].write_bytes(data[:-3])
                return result
            if action == "status" and calls:
                polls += 1
                if polls in (1, 3):
                    raise RuntimeError("temporary network timeout")
                if polls == 7:
                    self.music.paths["a"].write_bytes(data)
            return native(action, **args)
        c = self.controller(["a"], 1)
        c.music = music
        def record(active, track):
            self.assertEqual(Path(track["path"]).read_bytes(), data)
            self.ledger.record(active, track)
        c.record = record
        c.run()
        self.assertEqual(calls, ["a"])
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertEqual(self.music.removed, ["a"])

    def test_resume_native_transfer_that_finishes_while_controller_is_stopped(self):
        c = self.controller(["a"], 1)
        captured = self.ledger.calls
        def interrupted(action, **args):
            result = self.music(action, **args)
            if action == "download":
                raise KeyboardInterrupt()
            return result
        c.music = interrupted
        with self.assertRaises(KeyboardInterrupt):
            c.run()
        self.assertFalse(captured)
        self.assertIn("a", json.loads(c.path.read_bytes())["owned"])
        resumed = self.controller(["a"], 1)
        def no_request(action, **args):
            self.assertNotEqual(action, "download")
            return self.music(action, **args)
        resumed.music = no_request
        resumed.run()
        self.assertEqual(captured, ["a"])
        self.assertEqual(self.music.removed, ["a"])

    def test_quality_override_restores_on_interrupt_and_recovers_a_previous_run(self):
        before = {"enabled": True, "tier": "hi-res"}
        aac = {"enabled": True, "tier": "aac"}
        state, writes = before, []
        def music(action, **args):
            nonlocal state
            self.assertEqual(action, "downloadQuality")
            if "target" in args:
                if args.get("restore") and state != args["expected"]:
                    return state
                self.assertEqual(state, args["expected"])
                state = args["target"]
                writes.append(state)
            return state
        path = self.root / "download-quality.json"
        with self.assertRaises(KeyboardInterrupt), p.download_quality(music, path, "aac"):
            self.assertEqual(state, aac)
            self.assertTrue(path.is_file())
            raise KeyboardInterrupt()
        self.assertEqual(writes, [aac, before])
        self.assertFalse(path.exists())
        p.atomic_json(path, {"previous": before, "target": aac})
        state = aac
        with p.download_quality(music, path, "system"):
            self.assertEqual(state, before)
        with p.download_quality(music, path, "aac"):
            state = {"enabled": True, "tier": "lossless"}
        self.assertEqual(state["tier"], "lossless")
        self.assertFalse(path.exists())

    def test_download_catalog_reads_only_unambiguous_numeric_store_tags(self):
        def box(tag, data):
            return struct.pack(">I4s", len(data) + 8, tag) + data

        def item(tag, value, width, kind):
            return box(tag, box(b"data", struct.pack(">II", kind, 0) + value.to_bytes(width, "big")))

        asset = self.root / "download.m4p"
        def write_catalog(contents):
            payload = box(b"meta", bytes(4) + box(b"ilst", contents))
            asset.write_bytes(box(b"moov", box(b"udta", payload)))

        song = item(b"cnID", 1234, 4, 21)
        release = item(b"plID", 5678901234, 8, 0)
        write_catalog(song + release + item(b"atID", 42, 4, 21))
        self.assertEqual(p.mp4_catalog(asset), {"trackId": "1234", "collectionId": "5678901234"})
        write_catalog(song + release + item(b"plID", 123, 8, 22))
        self.assertEqual(p.mp4_catalog(asset), {"trackId": "1234"})
        write_catalog(song + item(b"plID", 1234, 4, 1))
        self.assertEqual(p.mp4_catalog(asset), {"trackId": "1234"})
        asset.write_bytes(asset.read_bytes()[:-1])
        self.assertEqual(p.mp4_catalog(asset), {})

    def test_catalog_metadata_and_cross_mode_reuse_with_midi_folder_cover(self):
        def box(tag, data):
            return struct.pack(">I4s", len(data)+8, tag) + data
        cnid = 1452360001
        payload = box(b"data",struct.pack(">III",21,0,cnid))
        for tag in [b"cnID", b"ilst", b"meta", b"udta", b"moov"]:
            payload = box(tag, (b"\x00"*4 if tag==b"meta" else b"")+payload)
        asset = self.root / "song.m4p"
        data = box(b"ftyp",b"M4A ")+box(b"mdat",b"fixture")+payload
        asset.write_bytes(data)
        track = {"path": str(asset), "cloud":"subscription", "kind":"fileTrack"}
        self.assertEqual(p.catalog_song_id(track), str(cnid))
        self.assertIsNotNone(p.download_signature(track))
        asset.write_bytes(data[:-2])
        self.assertIsNone(p.catalog_song_id(track))
        self.assertIsNone(p.download_signature(track))
        package = self.root / "song.movpkg"
        package.mkdir()
        (package / "boot.xml").write_text(f"P123_A{cnid}_audio_alac")
        self.assertEqual(p.catalog_song_id({**track, "path":str(package)}), str(cnid))
        (package / "boot.xml").write_text(f"P123_A{cnid}_audio P123_A987_audio")
        self.assertIsNone(p.catalog_song_id({**track, "path":str(package)}))

        album = self.root / "Mcat Library" / "Album"
        (album / "midi").mkdir(parents=True)
        midi = album / "midi" / "First.mid"
        midi.write_bytes(struct.pack(">4sIHHH4sI",b"MThd",6,0,1,96,b"MTrk",12)+bytes.fromhex("00903c4001803c0000ff2f00"))
        cover = album / "Cover.jpg"
        cover.write_bytes(bytes.fromhex("ffd8ffe0ffd9"))
        files = {k: {"path":str(q.relative_to(album)), "size":q.stat().st_size,"sha256":p.sha256(q)}
                 for k,q in (("midi",midi),("cover",cover))}
        p.atomic_json(album / "album.json", {"schema":1,"tracks":{"original":{
            "metadata":{"name":"First"}, "takes":[{"mode":"r","artworkExpected":True,"files":files}]}}})
        library = p.Library(self.root,"m",{"midi"})
        self.assertTrue(library.verify("original"))
        self.assertEqual((midi.parent / "Cover.jpg").read_bytes(), cover.read_bytes())
        self.assertTrue(library.identify("original", str(cnid), recorded=True))
        self.assertFalse(library.identify("other", "999"))
        self.assertTrue(library.identify("reimported", str(cnid)))
        self.assertTrue(library.verify("reimported"))
        self.assertEqual(len(json.loads((album/"album.json").read_text())["tracks"]["original"]["takes"]),1)
        midi.write_bytes(b"damaged")
        self.assertFalse(library.verify("original"))
        self.assertFalse(library.verify("reimported"))

    def test_failed_local_rebuild_keeps_recording_pending_without_redownloading(self):
        c = self.controller(["a", "b"], 2)
        self.ledger.local_errors["a"] = "local MIDI conversion failed"
        with self.assertRaisesRegex(RuntimeError, "1 tracks still pending"):
            c.run()
        self.assertEqual(self.ledger.calls, ["b"])
        self.assertEqual(self.music.removed, ["b"])
        self.assertEqual(c.j["pending"], ["a"])
        self.assertIn("local MIDI", c.j["failures"]["a"]["reason"])

    def test_replacement_at_the_same_download_path_is_preserved(self):
        c = self.controller(["a"], 1)
        def record(active, track):
            self.ledger.record(active, track)
            path = Path(track["path"])
            path.rename(path.with_suffix(".previous"))
            path.write_bytes(b"a different local file")
        c.record = record
        with self.assertRaisesRegex(RuntimeError, "file was replaced"):
            c.run()
        self.assertEqual(self.music.paths["a"].read_bytes(), b"a different local file")
        self.assertFalse(self.music.removed)

    def test_current_album_and_mirror_preserve_distinct_recordings(self):
        folder = self.root / "Mcat Library" / "Album"
        visible, mirror = folder / "album.json", self.root / ".mcat-index" / "Album.json"
        old = {"metadata": {"name": "old"}, "takes": []}
        updated = {"metadata": {"name": "current"}, "takes": []}
        p.atomic_json(mirror, {"schema": 1, "album": "Album", "catalogAlbumID": "123", "folderAlbumArtist": "Artist",
                               "tracks": {"shared": old, "onlyBackup": old}})
        current = {"schema": 1, "album": "Album", "tracks": {"shared": updated, "onlyAlbum": updated}}
        p.atomic_json(visible, current)
        merged = p.album_index(mirror, visible)
        self.assertEqual((merged["catalogAlbumID"], merged["folderAlbumArtist"]), ("123", "Artist"))
        tracks = merged["tracks"]
        self.assertEqual(set(tracks), {"shared", "onlyBackup", "onlyAlbum"})
        self.assertEqual(tracks["shared"]["metadata"]["name"], "current")
        current["catalogAlbumID"] = "456"
        p.atomic_json(visible, current)
        self.assertEqual(p.album_index(mirror, visible), current)
        self.assertFalse(list(mirror.parent.glob("*.damaged.json")))
        self.assertEqual(p.album_index(mirror, visible, preserve_conflict=True), current)
        displaced, = mirror.parent.glob("*.damaged.json")
        self.assertEqual(p.read_index(displaced), p.read_index(mirror))

    def test_midi_events_and_running_status(self):
        valid = bytes.fromhex("00 90 3c 40 81 00 3c 00 00 ff 2f 00")
        self.assertEqual(p.midi_note_count(valid), 1)
        self.assertEqual(p.midi_note_count(bytes.fromhex("00ff2f00")), 0)
        for broken in ("00 3c 40", "00 90 3c", "00 ff 01 20 41", "00 ff 2f 00 00", "00 f0 01 7f"):
            self.assertIsNone(p.midi_note_count(bytes.fromhex(broken)))
        with self.assertRaises(ValueError):
            p.midi_note_count(bytes.fromhex("ff ff ff ff 01"))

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


class PlaybackStartTests(unittest.TestCase):
    def test_pause_burst_settles_with_downloads_running_before_one_clean_retry(self):
        for error, seconds in ((p.PlaybackPaused("Music paused"), 5), (p.PlaybackInterrupted("Music muted"), 0)):
            events = []
            def take():
                events.append("capture from start")
                raise error
            with patch.object(p.time, "sleep", side_effect=lambda n: events.append(n)):
                with self.assertRaises(type(error)):
                    p.retry_interrupted_take("a", take, lambda: events.append("prefetch"))
            self.assertEqual(events, ["capture from start"] + ["prefetch", 1] * seconds + ["capture from start"])

    def test_interruptions_are_reported_for_the_owned_track(self):
        for signal, message in [("M", "Music muted"), ("I", "Music paused or stopped early")]:
            with self.subTest(signal=signal), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                worker = root / "worker"
                worker.write_text(f"#!{sys.executable}\nimport os, sys\nos.write(int(sys.argv[4]), b'RP{signal}S')\n")
                worker.chmod(0o755)
                stops = []

                def music(action, **args):
                    if action == "stop":
                        stops.append(args)
                    return "stopped"

                track = {"id": "0123456789ABCDEF", "path": "test", "seconds": 30}
                with self.assertRaisesRegex(p.PlaybackInterrupted, message):
                    p.capture(str(worker), root, "device", "m", music, {}, track, lambda: None)
                self.assertEqual([stop["id"] for stop in stops], [track["id"]] * 2)
                self.assertFalse(stops[0]["naturalEnd"])

    def test_wait_for_confirmed_start_then_accept_an_immediate_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker"
            worker.write_text(f"#!{sys.executable}\n" + """\
import os, sys, time
from pathlib import Path
fd = int(sys.argv[4])
root = Path(sys.argv[5])
os.write(fd, b"R")
deadline = time.monotonic() + 8
while not (root / "started").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
if (root / "started").exists():
    os.write(fd, b"PDS")
""")
            worker.chmod(0o755)
            actions, prefetched = [], []
            local_choice = Event()

            def music(action, **args):
                actions.append(action)
                if action == "preparePlayback":
                    return {"watchSharePlay": True}
                if action == "play":
                    self.assertTrue(local_choice.wait(5))
                if action == "playbackPrompt":
                    (root / "started").touch()
                    local_choice.set()
                    return "private"
                return "stopped"

            track = {"id": "0123456789ABCDEF", "path": "test", "seconds": 1}
            p.capture(str(worker), root, "device", "m", music, {}, track, lambda: prefetched.append(True))
            self.assertEqual(actions[:3], ["preparePlayback", "play", "playbackPrompt"])
            self.assertTrue(prefetched)

    def test_worker_exit_before_start_cancels_only_the_requested_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / "worker"
            worker.write_text(f"#!{sys.executable}\n" + """\
import os, sys, time
from pathlib import Path
os.write(int(sys.argv[4]), b"R")
sent = Path(sys.argv[5]) / "play-sent"
deadline = time.monotonic() + 5
while not sent.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
""")
            worker.chmod(0o755)
            track = {"id": "0123456789ABCDEF", "path": "test", "seconds": 1800}
            calls = []

            def music(action, **args):
                calls.append((action, args))
                if action == "play":
                    (root / "play-sent").touch()
                return {"watchSharePlay": True} if action == "preparePlayback" else True

            with self.assertRaisesRegex(RuntimeError, "did not start.*0123456789ABCDEF"):
                p.capture(str(worker), root, "device", "r", music, {}, track, lambda: None)
            self.assertEqual(calls[-2:], [("playbackPrompt", {"id": track["id"], "cancel": True}),
                                         ("stop", {"id": track["id"]})])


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
