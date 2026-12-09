"""Check unattended recovery with real child processes and isolated playlist state."""

import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from playlist_tests import CaptureLedger, FakeMusic, p
import playlist_supervisor as supervisor


class LongRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.lock = (self.root / "lock").open("a")
        self.addCleanup(self.lock.close)
        self.ledger = CaptureLedger()
        self.music = FakeMusic(self.root)

    def controller(self, ids):
        return p.Playlist(self.root, {"pid": "0000000000000001", "ids": ids}, "m", 2,
                          self.music, self.ledger, self.ledger.record)

    def test_hard_restart_reads_compact_checkpoint_even_after_source_edit(self):
        ids = [f"{i:016X}" for i in range(6415)]
        first = self.controller(ids + [ids[0]])
        pending = ids[3010:] + ["old-held", ids[3], ids[8]]
        first.j.update(pending=pending, owned={"old-held": {"path": None}})
        first.save()
        self.assertLess(first.path.stat().st_size, 420)
        previous_order = first.order_path(first.order_digest)
        saved = previous_order.stat().st_mtime_ns
        first.save()
        self.assertEqual(previous_order.stat().st_mtime_ns, saved)
        resumed = self.controller(ids[1:])
        self.assertEqual(resumed.j["pending"], pending)
        self.assertIn("old-held", resumed.j["owned"])
        resumed.save()
        resumed.finish_checkpoint()
        self.assertEqual(json.loads(first.path.read_bytes())["sourceOrder"], ids[1:])
        self.assertFalse(list(first.path.parent.glob("*.order")))

    def test_read_timeouts_retry_and_mutations_await_reconciliation(self):
        music = p.Music("script")
        timeout = subprocess.TimeoutExpired("osascript", 30)
        disconnected = subprocess.CompletedProcess([], 1, "", "Connection is invalid. (-609)")
        ok = subprocess.CompletedProcess([], 0, '"stopped"', "")
        with patch.object(p.time, "sleep"), patch.object(p.subprocess, "run",
                side_effect=[timeout, disconnected, ok]) as run:
            self.assertEqual(music("state"), "stopped")
            self.assertEqual(run.call_count, 3)
        with patch.object(p.subprocess, "run", side_effect=timeout) as run:
            with self.assertRaises(p.MusicTimeout):
                music("evict", id="track")
            self.assertEqual(run.call_count, 1)

    def test_session_loss_waits_for_login_and_preserves_track_retries(self):
        music = p.Music("script")
        missing = subprocess.CompletedProcess([], 1, "", "execution error: Error: Application can't be found. (-2700)")
        with patch.object(p.time, "sleep"), patch.object(p.subprocess, "run", return_value=missing) as run:
            with self.assertRaises(p.MusicSessionUnavailable):
                music("source", name="test")
            self.assertEqual(run.call_count, 3)
            run.reset_mock()
            with self.assertRaises(p.MusicSessionUnavailable):
                music("evict", id="a")
            self.assertEqual(run.call_count, 1)
        self.assertTrue(p.music_session_unavailable("MCAT_APP_UNAVAILABLE: Music (-2700)"))
        self.assertFalse(p.music_session_unavailable("buffer identity changed (-2700)"))
        self.assertFalse(p.music_session_unavailable("Not authorized to send Apple events (-1743)"))
        with patch.object(p, "has_music_console", return_value=False), patch.object(p.Music, "__call__") as event:
            with self.assertRaises(p.MusicSessionUnavailable):
                p.main(["mcat", str(self.root), "device", "m", "test", "2", "system", "script"])
            event.assert_not_called()

    def test_capture_volume_recovers_zero_and_mute_and_respects_external_changes(self):
        state = {"level": 61, "muted": False}
        receipt = self.root / "capture-volume.json"
        def music(action, **args):
            self.assertEqual(action, "captureVolume")
            if args.get("expected") == state:
                state.update(args["target"])
            return state.copy()
        volume = p.CaptureVolume(music, receipt)
        volume.prepare()
        self.assertFalse(receipt.exists())
        state.update(level=0)
        volume.prepare()
        self.assertEqual(state, {"level": 61, "muted": False})
        p.CaptureVolume(music, receipt).restore()
        self.assertEqual(state, {"level": 0, "muted": False})
        state.update(level=53, muted=True)
        volume.prepare()
        self.assertEqual(state, {"level": 53, "muted": False})
        state.update(level=37)
        volume.restore()
        self.assertEqual(state, {"level": 37, "muted": False})
        self.assertFalse(receipt.exists())

    def test_initial_zero_volume_uses_recording_headroom_and_restores_the_previous_setting(self):
        state = {"level": 0, "muted": False}
        def music(action, **args):
            self.assertEqual(action, "captureVolume")
            if args.get("expected") == state:
                state.update(args["target"])
            return state.copy()
        volume = p.CaptureVolume(music, self.root / "capture-volume.json")
        volume.prepare()
        self.assertEqual(state, {"level": 55, "muted": False})
        volume.restore()
        self.assertEqual(state, {"level": 0, "muted": False})

    def test_clipped_retry_lowers_input_once_and_restores_the_original_volume(self):
        state = {"level": 0, "muted": False}
        writes = []
        def music(action, **args):
            if args.get("expected") == state:
                writes.append(dict(args["target"]))
                state.update(args["target"])
            return state.copy()
        receipt = self.root / "capture-volume.json"
        volume = p.CaptureVolume(music, receipt)
        volume.prepare()
        controller = self.controller(["a"])
        error = p.ClippedCapture()
        error.playback_level = volume.last_audible
        controller.failed("a", error)
        controller.record_failure("a", "download did not finish")
        level = controller.j["failures"]["a"]["retryCaptureLevel"]
        self.assertEqual(level, 41)
        quieter = p.ClippedCapture()
        quieter.playback_level = 25
        controller.failed("a", quieter)
        self.assertEqual(controller.j["failures"]["a"]["retryCaptureLevel"], 18)
        controller.save()
        saved_level = self.controller(["a"]).j["captureFallbackLevel"]
        self.assertEqual(saved_level, 18)
        recovered = p.CaptureVolume(music, receipt, saved_level)
        volume.prepare(maximum=level)
        volume.prepare(maximum=level)
        volume.restore()
        self.assertEqual([s["level"] for s in writes], [55, 41, 0])
        recovered.prepare()
        self.assertEqual(state["level"], 18)
        recovered.restore()
        state.update(level=34)
        volume.prepare(maximum=level)
        self.assertEqual(state["level"], 34)
        self.assertFalse(receipt.exists())

    def test_idle_input_distinguishes_sustained_clipping_from_an_isolated_peak(self):
        quiet = struct.pack("<h", 80) * 1024
        clipped = struct.pack("<hh", 32767, -32768) * 512
        for audio, expected in ((quiet * 2, False), (clipped + quiet, False), (clipped * 2, True)):
            with self.subTest(expected=expected, first_sample=audio[:2]), patch.object(
                p.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=audio)
            ) as run:
                self.assertEqual(p.input_is_saturated("test device"), expected)
                self.assertIn("test device", run.call_args.args[0])
        with patch.object(p.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=b"")):
            with self.assertRaises(p.ControllerRestart):
                p.input_is_saturated("test device")

    def test_idle_input_rechecks_before_playback_and_keeps_prefetch_alive(self):
        polls = []
        with patch.object(p, "input_is_saturated", side_effect=[True, True, False]) as meter, \
                patch.object(p.time, "sleep"):
            p.wait_for_idle_input("test device", lambda _: "stopped", lambda: polls.append(True))
        self.assertEqual(meter.call_count, 3)
        self.assertEqual(len(polls), 12)
        with patch.object(p, "input_is_saturated") as meter:
            p.wait_for_idle_input("test device", lambda _: "playing", self.fail)
            meter.assert_not_called()

    def test_lost_order_snapshot_keeps_owned_downloads_and_verified_files(self):
        first = self.controller(["a", "b", "c"])
        first.j.update(pending=["c", "b"], owned={"c": {"path": None}})
        first.save()
        first.order_path(first.order_digest).unlink()
        self.assertEqual(self.controller(["a", "b", "c"]).j["pending"], ["c", "b"])
        edited = self.controller(["b", "a", "d"])
        self.ledger.done.update(["a", "b"])
        self.assertEqual(edited.j["owned"], {"c": {"path": None}})
        with patch.object(p, "DOWNLOAD_POLL", 0.002), patch.object(p, "music_session_locked", return_value=False):
            edited.run()
        self.assertEqual(self.ledger.calls, ["c", "d"])
        self.assertFalse(edited.j["owned"])

    def test_busy_settings_wait_across_restarts_without_replaying_a_write(self):
        music = p.Music("script")
        blocked = subprocess.CompletedProcess([], 1, "", "Error: MCAT_SETTINGS_BUSY: Music is busy (-2700)")
        with patch.object(p.subprocess, "run", return_value=blocked) as run:
            with self.assertRaises(p.MusicSettingsBusy):
                music("downloadQuality", expected={"tier": "aac"}, target={"tier": "hi-res"})
            self.assertEqual(run.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, "MCAT_SETTINGS_BUSY") as other:
                music("evict", id="a")
            self.assertNotIsInstance(other.exception, p.MusicSettingsBusy)
        dialog = subprocess.CompletedProcess([], 1, "", "Error: MCAT_CLEANUP_DIALOG: Music notice (-2700)")
        with patch.object(p.subprocess, "run", return_value=dialog) as run:
            with self.assertRaisesRegex(p.MusicCleanupBlocked, "Music notice"):
                music("evict", id="a")
            self.assertEqual(run.call_count, 1)
            with self.assertRaises(RuntimeError) as other:
                music("status", id="a")
            self.assertNotIsInstance(other.exception, p.MusicCleanupBlocked)
        child = """
import os, sys
from pathlib import Path
marker = Path(sys.argv[1])
attempt = int(marker.read_text()) + 1 if marker.exists() else 1
marker.write_text(str(attempt))
sys.exit(os.EX_UNAVAILABLE if attempt <= 3 else 0)
"""
        marker = self.root / "settings-attempts"
        code = supervisor.supervise([sys.executable, "-c", child, str(marker)], self.lock.fileno(), delays=(0,))
        self.assertEqual((code, marker.read_text()), (0, "4"))

    def test_download_quality_belongs_to_the_whole_supervised_run(self):
        before = {"enabled": True, "tier": "hi-res"}
        aac = {"enabled": True, "tier": "aac"}
        state, reads, changes = before, [], []
        path = self.root / "download-quality.json"
        def music(action, **args):
            nonlocal state
            self.assertEqual(action, "downloadQuality")
            if "target" not in args:
                reads.append(state)
            elif state == args["expected"]:
                state = args["target"]
                changes.append(state)
            else:
                self.assertTrue(args.get("restore"))
            return state

        with p.download_quality(music, path, "system", "one"):
            pass
        self.assertFalse(reads)
        for _ in range(4):
            with self.assertRaises(p.ControllerRestart), p.download_quality(music, path, "aac", "one"):
                self.assertEqual(state, aac)
                raise p.ControllerRestart()
        self.assertEqual((reads, changes), ([before], [aac]))
        # A new owner also adopts an already-applied override saved by an older release.
        p.atomic_json(path, {"previous": before, "target": aac})
        with p.download_quality(music, path, "aac", "two"):
            pass
        self.assertEqual((reads, changes), ([before, aac], [aac]))
        p.restore_download_quality(music, path)
        self.assertEqual(changes, [aac, before])
        self.assertFalse(path.exists())
        state = aac
        for _ in range(3):
            with p.download_quality(music, path, "aac", "three"):
                pass
        p.restore_download_quality(music, path)
        self.assertEqual((len(reads), len(changes)), (3, 2))

    def test_failed_quality_write_is_reconciled_and_manual_change_survives_finish(self):
        original = {"enabled": True, "tier": "hi-res"}
        aac = {"enabled": True, "tier": "aac"}
        external = {"enabled": True, "tier": "lossless"}
        path = self.root / "quality.json"
        for observed in (original, aac):
            with self.subTest(observed=observed):
                p.atomic_json(path, {"previous": original, "target": aac, "session": "s",
                                     "requested": "aac", "applied": False})
                writes = []
                def music(action, **args):
                    if "target" in args:
                        writes.append(args["target"])
                        return args["target"]
                    return observed
                with p.download_quality(music, path, "aac", "s"):
                    pass
                self.assertEqual(writes, [aac] if observed == original else [])
                self.assertTrue(json.loads(path.read_bytes())["applied"])
                p.restore_download_quality(lambda action, **args: external, path)
                self.assertFalse(path.exists())

    def test_explicit_handoff_passes_its_settings_session_to_the_new_owner(self):
        seen = []
        def inspect(command, fd, **kwargs):
            seen.append(os.environ["MCAT_SETTINGS_SESSION"])
            self.assertNotIn("MCAT_CONTINUE_SETTINGS_SESSION", os.environ)
            return 0

        args = ["supervisor", "controller", "mcat", str(self.root), "device", "m", "test", "10", "aac", "fixture"]
        with patch.dict(os.environ, HOME=str(self.root), MCAT_CONTINUE_SETTINGS_SESSION="known-session"), \
                patch.object(supervisor, "supervise", side_effect=inspect), patch.object(sys, "argv", args):
            self.assertEqual(supervisor.main(), 0)
        self.assertEqual(seen, ["known-session"])

    def test_foreground_owner_restores_settings_once_after_controller_retries(self):
        child = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ["TEST_MCAT_SRC"])
import playlist as p
directory = Path.home() / "Library/Application Support/MusicCat"
state_file = directory / "test-native.json"
native = json.loads(state_file.read_bytes()) if state_file.exists() else {
    "downloadQuality": {"enabled": True, "tier": "hi-res"}, "autoplay": True,
    "captureVolume": {"level": 0, "muted": True}, "changes": [], "attempt": 0}
def music(action, **args):
    current = native[action]
    if "target" in args and current == args["expected"] and current != args["target"]:
        native["changes"].append(action)
        native[action] = args["target"]
    state_file.write_text(json.dumps(native))
    return native[action]
p.has_music_console = lambda: True
if sys.argv[1] == "--restore-playback-settings":
    p.restore_managed_settings(music, directory)
    sys.exit(0)
session = os.environ["MCAT_SETTINGS_SESSION"]
with p.download_quality(music, directory / "download-quality.json", "aac", session), p.manage_autoplay(music, directory / "autoplay.json", True, session):
    p.CaptureVolume(music, directory / "capture-volume.json").prepare(native["captureVolume"])
    native["attempt"] += 1
    state_file.write_text(json.dumps(native))
    sys.exit(os.EX_TEMPFAIL if native["attempt"] < 3 else 130)
"""
        original = supervisor.supervise
        def fast(command, fd, **kwargs):
            return original(command, fd, delays=(0, 0, 0), **kwargs)
        args = ["supervisor", child, "mcat", str(self.root), "device", "m", "test", "2", "aac", "fixture"]
        with patch.dict(os.environ, HOME=str(self.root), TEST_MCAT_SRC=str(Path(p.__file__).parent)), \
                patch.object(supervisor, "supervise", side_effect=fast), patch.object(sys, "argv", args):
            self.assertEqual(supervisor.main(), 130)
        directory = self.root / "Library/Application Support/MusicCat"
        native = json.loads((directory / "test-native.json").read_bytes())
        self.assertEqual(native["attempt"], 3)
        self.assertEqual(native["changes"], ["downloadQuality", "autoplay", "captureVolume",
                                             "captureVolume", "autoplay", "downloadQuality"])
        self.assertEqual(native["downloadQuality"], {"enabled": True, "tier": "hi-res"})
        self.assertTrue(native["autoplay"])
        self.assertEqual(native["captureVolume"], {"level": 0, "muted": True})
        self.assertEqual([f.name for f in directory.glob("*.json")], ["test-native.json"])

    def test_artifact_cache_checks_file_and_manifest_revisions(self):
        db = p.Library(self.root, "m", {"midi"})
        path = self.root / "Cover.jpg"
        path.write_bytes(b"\xff\xd8x\xff\xd9")
        spec = {"size": 5, "sha256": p.sha256(path)}
        with patch.object(p, "artifact_ok", wraps=p.artifact_ok) as check:
            for _ in range(3):
                self.assertTrue(db.artifact_matches(path, "cover", spec, {}, False))
            self.assertEqual(check.call_count, 1)
            self.assertTrue(db.artifact_matches(path, "cover", spec, {}, True))
            self.assertEqual(check.call_count, 2)
            self.assertFalse(db.artifact_matches(path, "cover", dict(spec, sha256="wrong"), {}, False))
            self.assertTrue(db.artifact_matches(path, "cover", spec, {}, False))
            st = path.stat()
            replacement = self.root / "replacement"
            replacement.write_bytes(b"\xff\xd8y\xff\xd9")
            os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(replacement, path)
            self.assertFalse(db.artifact_matches(path, "cover", spec, {}, False))

    def test_removal_timeout_after_native_success_does_not_repeat_the_action(self):
        controller = self.controller(["a", "b"])
        def music(action, **args):
            result = self.music(action, **args)
            if action == "evict":
                raise p.MusicTimeout("reply lost")
            return result
        controller.music = music
        with patch.object(p, "DOWNLOAD_POLL", 0.002), patch.object(p, "music_session_locked", return_value=False):
            controller.run()
        self.assertEqual(self.music.removed, ["a", "b"])
        self.assertEqual(self.ledger.calls, ["a", "b"])

    def test_disk_pressure_waits_then_continues_the_same_recording(self):
        controller = self.controller(["a"])
        usage = p.shutil.disk_usage(self.root)
        def inspect_wait(seconds):
            self.assertFalse(self.ledger.calls)
            self.assertEqual(json.loads(controller.path.read_bytes())["failures"]["a"]["stage"], "waitingForSpace")
        with patch.object(p, "DOWNLOAD_POLL", 0.002), patch.object(p, "music_session_locked", return_value=False), \
                patch.object(p.shutil, "disk_usage", side_effect=[usage._replace(free=1), usage]), \
                patch.object(p.time, "sleep", side_effect=inspect_wait):
            controller.run()
        self.assertEqual(self.ledger.calls, ["a"])
        self.assertEqual(self.music.removed, ["a"])

    def test_autoplay_restores_after_interrupt_and_abrupt_exit(self):
        state = True
        path = self.root / "autoplay.json"
        def music(action, **args):
            nonlocal state
            self.assertEqual(action, "autoplay")
            if args.get("expected") is state:
                state = args["target"]
            return state
        with self.assertRaises(KeyboardInterrupt):
            with p.manage_autoplay(music, path, True):
                self.assertIs(state, False)
                self.assertTrue(path.exists())
                raise KeyboardInterrupt
        self.assertTrue(state)
        self.assertFalse(path.exists())
        state = False
        p.atomic_json(path, {"previous": True})
        with p.manage_autoplay(music, path, False):
            self.assertTrue(state)
        self.assertFalse(path.exists())

    def test_worker_ignoring_interrupt_has_a_bounded_shutdown(self):
        prog = 'import signal,time; signal.signal(signal.SIGINT, signal.SIG_IGN); print("ready",flush=True); time.sleep(60)'
        with subprocess.Popen([sys.executable, "-c", prog], stdout=subprocess.PIPE, text=True) as worker:
            try:
                self.assertEqual(worker.stdout.readline().strip(), "ready")
                start = time.monotonic()
                with patch.object(p, "WORKER_STOP_GRACE", 0.1), self.assertRaises(p.ControllerRestart):
                    p.stop_worker(worker)
                self.assertLess(time.monotonic() - start, 3)
                self.assertEqual(worker.poll(), -signal.SIGKILL)
            finally:
                if worker.poll() is None:
                    worker.kill()

    def test_crash_reaps_orphan_converter_and_resumes_without_old_scratch(self):
        child = """
import os, signal, subprocess, sys, time
from pathlib import Path
root = Path(sys.argv[1])
work = Path(os.environ["MCAT_PLAYLIST_WORK"])
marker = root / "converter"
if not marker.exists():
    (work / "partial.wav").touch()
    (root / "first-work").write_text(str(work))
    code = '''import os, signal, sys, time
from pathlib import Path
os.setpgrp()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(60)'''
    subprocess.Popen([sys.executable, "-c", code, str(marker)])
    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline: time.sleep(0.01)
    os.kill(os.getpid(), signal.SIGKILL)
assert not Path((root / "first-work").read_text()).exists()
assert not work.joinpath("partial.wav").exists()
"""
        code = supervisor.supervise([sys.executable, "-c", child, str(self.root)], self.lock.fileno(),
                                    delays=(0,), work_parent=self.root)
        self.assertEqual(code, 0)
        status = subprocess.run(["/bin/ps", "-p", (self.root / "converter").read_text(), "-o", "stat="],
                                capture_output=True, text=True)
        self.assertTrue(status.returncode != 0 or status.stdout.strip().startswith("Z"))
        self.assertFalse(list(self.root.glob("playlist-*")))

    def test_restart_budget_resets_only_after_progress(self):
        child = """
import os, sys
from pathlib import Path
marker = Path(sys.argv[1])
attempt = int(marker.read_text()) + 1 if marker.exists() else 1
marker.write_text(str(attempt))
if attempt == 2: os.write(int(os.environ["MCAT_PROGRESS_FD"]), b".")
sys.exit(os.EX_TEMPFAIL)
"""
        marker = self.root / "attempts"
        code = supervisor.supervise([sys.executable, "-c", child, str(marker)], self.lock.fileno(), delays=(0,))
        self.assertEqual((code, marker.read_text()), (1, "3"))

    def test_controller_heartbeat_preserves_live_work_and_recovers_a_stall(self):
        child = """
import os, sys, time
from pathlib import Path
marker = Path(sys.argv[1])
fd = int(os.environ["MCAT_PROGRESS_FD"])
if not marker.exists():
    for _ in range(6):
        os.write(fd, b"H")
        time.sleep(0.10)
    os.write(fd, b"L")
    time.sleep(0.60)
    os.write(fd, b"H")
    marker.write_text("stalled")
    time.sleep(60)
assert marker.read_text() == "stalled"
marker.write_text("resumed")
"""
        marker = self.root / "activity"
        result = supervisor.supervise([sys.executable, "-c", child, str(marker)], self.lock.fileno(),
                                      delays=(0,), idle_timeout=0.45)
        self.assertEqual((result, marker.read_text()), (0, "resumed"))

    def test_operator_interrupt_stops_cleanly_without_restart(self):
        child = """
import sys, time
from pathlib import Path
marker = Path(sys.argv[1])
with marker.open("a") as mark: mark.write("started\\n")
try: time.sleep(60)
except KeyboardInterrupt:
    with marker.open("a") as mark: mark.write("stopped\\n")
    sys.exit(130)
"""
        driver = """
import os, sys
sys.path.insert(0, sys.argv[1])
from playlist_supervisor import supervise
with open(os.devnull, "r") as lock:
    sys.exit(supervise([sys.executable, "-c", sys.argv[2], sys.argv[3]], lock.fileno(), delays=(0,)))
"""
        marker = self.root / "operator"
        with subprocess.Popen([sys.executable, "-B", "-c", driver, str(Path(p.__file__).parent), child,
                               str(marker)], start_new_session=True) as process:
            try:
                deadline = time.monotonic() + 6
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(marker.exists())
                process.send_signal(signal.SIGINT)
                self.assertEqual(process.wait(timeout=8), 130)
                self.assertEqual(marker.read_text().splitlines(), ["started", "stopped"])
            finally:
                if process.poll() is None:
                    process.terminate()


if __name__ == "__main__":
    unittest.main()
