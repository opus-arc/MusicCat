"""Exercise playlist argument parsing without starting Music or a recorder."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


BINARY = str(Path(sys.argv.pop(1)).resolve())
NAME = "Piano practice"


class PlaylistCLI(unittest.TestCase):
    def check_error(self, args, expected):
        with tempfile.TemporaryDirectory() as home:
            # Stop at the selected mode's first dependency check.
            env = dict(os.environ, HOME=home, PATH=home, MUSICCAT_DISABLE_TRANSKUN="1")
            result = subprocess.run([BINARY, *args], env=env, capture_output=True, text=True,
                                    timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, result.stderr)

    def test_recording_mode(self):
        midi = "MIDI-only mode requires transkun"
        archive = "required tool is not executable: sox"
        for args, expected in [
            (["-p", NAME], midi),
            (["--playlist", NAME], midi),
            (["--buffer-size", "1", "-p", NAME, "--download-quality", "system"], midi),
            (["-p", NAME, "-m"], midi),
            (["-m", NAME], midi),
            (["-p", NAME, "-r"], archive),
            (["-r", "-p", NAME], archive),
            (["-r", NAME], archive),
            (["--midi-input", "auto", "-p", NAME], midi),
            (["-m", "--midi-input", "center"], midi),
        ]:
            with self.subTest(args=args):
                self.check_error(args, expected)

    def test_invalid_combinations(self):
        for args, expected in [
            (["-p"], "incomplete command"),
            (["-p", ""], "nonempty playlist name"),
            (["-p", NAME, "--playlist", NAME], "duplicate --playlist"),
            (["-p", NAME, "-s"], "playlist can only be used for recording"),
            (["-m", "-p", NAME, "-r"], "specify exactly one command"),
            (["-p", NAME, "extra"], "unexpected positional argument"),
            (["-p", NAME, "--midi-input", "wide"], "expects auto, stereo or center"),
            (["-r", "--midi-input", "center", "--midi-input", "stereo"], "duplicate --midi-input"),
            (["--status", "--midi-eq", "piano.json"], "require a recording command"),
        ]:
            with self.subTest(args=args):
                self.check_error(args, expected)

    def test_eq_is_validated_before_recording(self):
        with tempfile.TemporaryDirectory() as directory:
            curve = Path(directory) / "a measured curve.json"
            curve.write_text('{"Hz": [180, 80], "dB": [1, 2]}')
            result = subprocess.run([BINARY, "-p", NAME, "--midi-eq", str(curve)],
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("increasing frequencies", result.stderr)


if __name__ == "__main__":
    unittest.main()
