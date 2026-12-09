"""Foreground owner of a managed Music recording and its private POSIX session."""

import fcntl
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid


def session_members(session):
    rows = subprocess.check_output(["/bin/ps", "-axo", "pid=,stat="], text=True, timeout=5)
    members = []
    for row in rows.splitlines():
        pid, state = row.split()
        if not state.startswith("Z"):
            try:
                if os.getsid(int(pid)) == session:
                    members.append(int(pid))
            except ProcessLookupError:
                pass
    return members


def retire_session(process):
    # SoX and converters create process groups of their own within this session.
    for sig, grace in ((signal.SIGTERM, 4), (signal.SIGKILL, 4)):
        deadline = time.monotonic() + grace
        signalled = set()
        while True:
            process.poll()
            members = session_members(process.pid)
            if not members:
                process.wait(timeout=2)
                return
            for pid in set(members) - signalled:
                try:
                    if os.getsid(pid) == process.pid:
                        os.kill(pid, sig)
                        signalled.add(pid)
                except ProcessLookupError:
                    pass
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
    raise RuntimeError("previous recording processes are still running; progress is saved")


def monitor(process, fd, stop_requested, idle_timeout):
    deadline = time.monotonic() + idle_timeout
    stop_deadline = None
    progressed = False
    os.set_blocking(fd, False)
    while True:
        exited = process.poll() is not None
        if select.select([fd], [], [], 0 if exited else min(0.5, idle_timeout))[0]:
            data = os.read(fd, 4096)
            progressed |= b"." in data
            if data:
                # A local repair can involve two sequential one-hour conversions.
                repairing = data.rfind(b"L") > data.rfind(b"H")
                deadline = time.monotonic() + idle_timeout + (7200 if repairing else 0)
            elif not exited:
                time.sleep(0.05)
        if exited:
            return process.returncode, progressed
        if stop_requested():
            if stop_deadline is None:
                process.send_signal(signal.SIGINT)
                stop_deadline = time.monotonic() + 30
            if time.monotonic() >= stop_deadline:
                return 130, progressed
        elif time.monotonic() >= deadline:
            print("Playlist controller stopped reporting activity; recovering the recording session.",
                  file=sys.stderr, flush=True)
            return os.EX_TEMPFAIL, progressed


def supervise(command, lock_fd, delays=(5, 20, 60), work_parent=None, idle_timeout=600):
    interrupted = False

    def stop(*_):
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    failures = 0
    settings_waits = 0
    try:
        while not interrupted:
            work = tempfile.mkdtemp(prefix="playlist-", dir=work_parent) if work_parent else None
            read_fd, write_fd = os.pipe()
            try:
                env = dict(os.environ, MCAT_PROGRESS_FD=str(write_fd))
                if work:
                    env["MCAT_PLAYLIST_WORK"] = work
                process = subprocess.Popen(command, start_new_session=True, pass_fds=(write_fd, lock_fd),
                                           env=env)
            except BaseException:
                os.close(read_fd)
                if work:
                    os.rmdir(work)
                raise
            finally:
                os.close(write_fd)
            try:
                code, progressed = monitor(process, read_fd, lambda: interrupted, idle_timeout)
            finally:
                try:
                    retire_session(process)
                    if work:
                        shutil.rmtree(work)
                finally:
                    os.close(read_fd)
            if interrupted or code in (130, -signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP):
                return 130
            if code >= 0 and code not in (os.EX_TEMPFAIL, os.EX_UNAVAILABLE):
                return code
            if progressed:
                failures = 0
                settings_waits = 0
            if code == os.EX_UNAVAILABLE:
                # Another app can hold focus or Music can have a user-owned dialog open.
                delay = delays[min(settings_waits, len(delays) - 1)]
                settings_waits += 1
            else:
                settings_waits = 0
                if failures == len(delays):
                    print("Repeated controller failures without verified progress. Run the same playlist to resume.",
                          file=sys.stderr, flush=True)
                    return 1
                delay = delays[failures]
                failures += 1
            print(f"Restarting playlist from verified files in {delay}s (controller exit {code}).",
                  file=sys.stderr, flush=True)
            until = time.monotonic() + delay
            while not interrupted and time.monotonic() < until:
                time.sleep(min(0.2, max(0, until - time.monotonic())))
        return 130
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    directory = Path.home() / "Library/Application Support/MusicCat"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "playlist.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another managed playlist is running") from None
        # Bind the assertion to the foreground command even if that command is killed.
        awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], start_new_session=True)
        try:
            work_parent = Path(sys.argv[3]) / ".mcat-work"  # controller source, executable, output
            work_parent.mkdir(parents=True, exist_ok=True)
            # The playback settings span every controller retry under this Music lock.
            # An explicitly continued settings session keeps checked handoffs from reopening Music preferences.
            previous_session = os.environ.pop("MCAT_CONTINUE_SETTINGS_SESSION", "")
            os.environ["MCAT_SETTINGS_SESSION"] = previous_session or uuid.uuid4().hex
            code = supervise([sys.executable, "-c", *sys.argv[1:]], lock.fileno(), work_parent=work_parent)
        finally:
            cleanup = 0
            try:
                if any((directory / name).is_file() for name in ("download-quality.json", "autoplay.json", "capture-volume.json")):
                    cleanup = subprocess.run([sys.executable, "-c", sys.argv[1], "--restore-playback-settings",
                                              sys.argv[-1]], timeout=40).returncode
            except (OSError, subprocess.TimeoutExpired) as error:
                print(f"Music playback settings restoration remains pending: {error}", file=sys.stderr, flush=True)
                cleanup = os.EX_TEMPFAIL
            finally:
                awake.terminate()
                awake.wait(timeout=5)
        return code or cleanup


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print("mcat:", error, file=sys.stderr)
        sys.exit(1)
