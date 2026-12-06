"""Publish complete AAC segments while bBpl exports a performance WAV."""

import shutil
import subprocess
import threading
import time


class LivePreview:
    def __init__(self, work, directory, ffmpeg):
        self.work, self.directory, self.ffmpeg = work, directory, ffmpeg
        self.finished = threading.Event()
        self.cancelled = False
        self.success = False
        self.thread = threading.Thread(target=self.encode, daemon=True, name="bBpl AAC segments")

    def start(self):
        if self.directory.exists():
            shutil.rmtree(self.directory)
        self.directory.mkdir(mode=0o700)
        self.thread.start()

    def finish(self, success):
        self.cancelled = not success
        self.finished.set()
        self.thread.join()
        if not self.success:
            shutil.rmtree(self.directory, ignore_errors=True)
        return self.success

    def open_wave(self):
        # bBpl renames its incomplete export on success. An already-open file
        # descriptor follows the same PCM across that rename.
        while not self.cancelled:
            for name in ("performance.wav.bbpl-part", "performance.wav"):
                try:
                    return (self.work / name).open("rb")
                except FileNotFoundError:
                    pass
            if self.finished.is_set():
                return None
            self.finished.wait(0.12)
        return None

    def encode(self):
        source = self.open_wave()
        if source is None:
            return
        args = ["/usr/bin/nice", "-n", "12", self.ffmpeg, "-nostdin", "-loglevel", "error",
                "-f", "wav", "-ignore_length", "1", "-i", "pipe:0", "-map", "0:a:0",
                "-map_metadata", "-1", "-c:a", "aac", "-threads", "1", "-ar", "44100", "-b:a", "160k",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_playlist_type", "event",
                "-hls_flags", "temp_file", "-hls_segment_filename", "s%06d.ts", "index.m3u8"]
        proc = None
        try:
            with source:
                proc = subprocess.Popen(args, cwd=self.directory, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                while not self.cancelled:
                    block = source.read(128 * 1024)
                    if block:
                        proc.stdin.write(block)
                    elif self.finished.is_set():
                        # finish() is called after the exporter exited. A write may
                        # have landed between this read and the event becoming set.
                        tail = source.read(128 * 1024)
                        if not tail:
                            break
                        proc.stdin.write(tail)
                    else:
                        time.sleep(0.085)
                proc.stdin.close()
                self.success = proc.wait(timeout=45) == 0 and not self.cancelled
        except (OSError, subprocess.SubprocessError):
            self.success = False
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()


def playlist(directory):
    try:
        text = (directory / "index.m3u8").read_text()
    except FileNotFoundError:
        return None
    if "#EXT-X-ENDLIST" not in text and text.count("#EXTINF:") < 2:
        return None
    # EVENT playlists otherwise let players start near the live edge.
    return text.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1).encode()
