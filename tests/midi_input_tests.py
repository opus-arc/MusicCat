"""Exercise the actual FFmpeg input used by Transkun, with sample-aligned fixtures."""

from array import array
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import midi_input as midi


class MidiInputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "stereo.wav"
        self.wav = self.root / "model.wav"
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MCAT_MIDI_INPUT", None)
        os.environ.pop("MCAT_MIDI_EQ_CURVE", None)

    def write(self, samples):
        with wave.open(str(self.source), "wb") as file:
            file.setparams((2, 2, 44100, 0, "NONE", ""))
            file.writeframes(samples.tobytes())

    def read(self, path):
        with wave.open(str(path), "rb") as file:
            self.assertEqual((file.getframerate(), file.getsampwidth()), (44100, 2))
            return file.getnchannels(), array("h", file.readframes(file.getnframes()))

    def test_mid_cancel_after_quiet_intro_and_trim(self):
        quiet = array("h", [0, 0]) * 44100
        tone = [int(6000 * math.sin(i * .031)) for i in range(44100)]
        normal = array("h", (v for t in tone for v in (t, 0)))
        inverted = array("h", (v for t in tone for v in (t, -t)))
        self.write(quiet + normal + inverted)
        self.assertIn("phase cancellation", midi.prepare_midi_audio(self.source, self.wav)[0])
        self.assertEqual(self.read(self.wav), self.read(self.source))
        self.assertEqual(midi.prepare_midi_audio(self.source, self.wav, 1.0, 1.0)[1], {"channels": "center"})
        channels, samples = self.read(self.wav)
        self.assertEqual((channels, len(samples)), (1, 44100))
        self.assertLessEqual(max(abs(v - .5 * t) for t, v in zip(tone, samples)), 1)
        self.assertIn("quiet", midi.prepare_midi_audio(self.source, self.wav, 0, 1)[0])

    def test_explicit_stereo_matches_legacy_conversion(self):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "aevalsrc='0.4*sin(2*PI*880*t)|0.3*sin(2*PI*330*t)':s=48000:d=2",
                        "-c:a", "pcm_s24le", str(self.source)], check=True)
        old = self.root / "legacy.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-ss", "0.28", "-i", str(self.source),
                        "-t", "1.15", "-map", "0:a:0", "-ar", "44100", "-ac", "2",
                        "-c:a", "pcm_s16le", str(old)], check=True)
        os.environ["MCAT_MIDI_INPUT"] = "stereo"
        midi.prepare_midi_audio(self.source, self.wav, .28, 1.15)
        self.assertEqual(self.read(self.wav), self.read(old))

    def test_measured_eq_preserves_sample_positions_and_length(self):
        source = array("h", [0, 0]) * 90555
        for t in [500, 11000, 90200]:
            source[2*t] = source[2*t+1] = 20000
        self.write(source)
        curve = self.root / "curve.json"
        curve.write_text('{"Hz":[50,160,900,6000],"dB":[0,3,-2,0]}')
        os.environ.update(MCAT_MIDI_INPUT="center", MCAT_MIDI_EQ_CURVE=midi.read_midi_eq(curve))
        message, settings = midi.prepare_midi_audio(self.source, self.wav)
        self.assertIn("EQ ", message)
        channels, out = self.read(self.wav)
        self.assertEqual((channels, len(out)), (1, len(source)//2))
        for t in [500, 11000, 90200]:
            self.assertEqual(max(range(t-200, t+201), key=lambda i: abs(out[i])), t)
            self.assertGreater(abs(out[t-1]), 0)
        self.assertEqual(self.read(self.source)[1], source)
        os.environ.pop("MCAT_MIDI_EQ_CURVE")
        os.environ["MCAT_MIDI_INPUT"] = "stereo"
        self.assertEqual(midi.prepare_midi_audio(self.source, self.wav, saved=settings)[1], settings)
        self.assertEqual(self.read(self.wav)[1], out)

    def test_reject_invalid_curves(self):
        path = self.root / "curve.json"
        for hz, db in [([440, 100], [0, 1]), ([100, 1000], [0]), ([100, 1000], [5, 0]),
                       ([100, 22050], [0, 0]), ([100, "1000"], [0, 0]), ([100, 200], [0, float("nan")])]:
            with self.subTest(hz=hz, db=db):
                path.write_text(json.dumps({"Hz": hz, "dB": db}))
                with self.assertRaises(ValueError):
                    midi.read_midi_eq(path)


if __name__ == "__main__":
    unittest.main()
