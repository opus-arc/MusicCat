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
        ]:
            with self.subTest(args=args):
                self.check_error(args, expected)


if __name__ == "__main__":
    unittest.main()
