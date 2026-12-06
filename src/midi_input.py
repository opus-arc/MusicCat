"""Prepare a temporary 44.1 kHz Transkun input from a local capture."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess


def read_midi_eq(path):
    if not Path(path).is_file():
        raise ValueError(f"MIDI EQ file not found: {path}")
    with Path(path).open("rb") as stream:
        data = stream.read(32769)
    if len(data) > 32768:
        raise ValueError("MIDI EQ file exceeds 32 KiB")
    return encode_midi_eq(json.loads(data))


def encode_midi_eq(curve):
    if not isinstance(curve, dict):
        raise ValueError("MIDI EQ expects an object with Hz and dB arrays")
    hz, db = curve.get("Hz"), curve.get("dB")
    if not isinstance(hz, list) or not isinstance(db, list) or not 2 <= len(hz) == len(db) <= 128:
        raise ValueError("MIDI EQ expects 2 to 128 paired Hz and dB values")
    if (any(type(v) not in (float, int) or (type(v) is float and not math.isfinite(v)) for v in hz + db)
            or not 0 < hz[0] < hz[-1] < 22050 or any(a >= b for a, b in zip(hz, hz[1:]))
            or any(abs(gain) > 4.5 for gain in db)):
        raise ValueError("MIDI EQ needs increasing frequencies below 22050 Hz and gains within +/-4.5 dB")
    return json.dumps({"Hz": [float(v) for v in hz], "dB": [float(v) if v else 0.0 for v in db]},
                      separators=(",", ":"))


def midi_channel_check(input_args, crop):
    # Sum and difference power reveal whether averaging would erase the piano.
    # Check the complete trimmed take, including passages after a quiet opening.
    filters = crop + [
        "aformat=sample_fmts=fltp:sample_rates=22050:channel_layouts=stereo",
        "pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0-0.5*c1",
        "asetnsamples=n=11025:p=0",
        "astats=metadata=1:reset=1:measure_perchannel=RMS_level:measure_overall=none",
        "ametadata=mode=print:file=-",
    ]
    probe = subprocess.run(input_args + ["-af", ",".join(filters), "-f", "null", "-"],
                           capture_output=True, text=True, timeout=600, check=True)
    levels = re.findall(r"lavfi\.astats\.1\.RMS_level=([^\n]+)\n"
                        r"lavfi\.astats\.2\.RMS_level=([^\n]+)", probe.stdout)
    active = 0
    weak_center = 0
    previous_weak = False
    mid_power = side_power = 0.0
    for mid, side in levels:
        mid, side = float(mid), float(side)
        if math.isnan(mid) or math.isnan(side) or max(mid, side) == math.inf:
            return "channel measurement unavailable"
        if max(mid, side) < -72:
            previous_weak = False
            continue
        weak = side > mid + 6
        # Keep stereo for a deep null, a sustained one, or frequent losses.
        # One moderately wide half-second in a long take is common.
        if side > mid + 12 or (weak and previous_weak):
            return "phase cancellation"
        active += 1
        weak_center += int(weak)
        previous_weak = weak
        mid_power += 10 ** (mid / 10)
        side_power += 10 ** (side / 10)
    if not active:
        return "quiet or unmeasurable"
    if weak_center * 20 >= active:
        return "phase cancellation"
    # Keep the original input when the center already dominates. For wide
    # recordings a stable center can reduce diffuse stereo energy around attacks.
    return "center-dominant recording" if 2 * side_power < mid_power else ""


def midi_eq_filter(curve):
    # A quiet copy provides the exact sample count. Drop the linear-phase FIR's
    # 1024-sample delay and its trailing padding, even on an untrimmed FLAC.
    eq = json.loads(curve)
    entries = [(0, 0), *zip(eq["Hz"], eq["dB"]), (22050, 0)]
    gains = ";".join(f"entry({hz:.12g},{db:.12g})" for hz, db in entries)
    headroom = max(0, max(eq["dB"])) + 1
    return (f"asplit[clock][music];[music]volume=-{headroom:.6f}dB,"
            f"firequalizer=gain_entry='{gains}':delay={1024 / 44100:.12f}:wfunc=hamming,"
            "atrim=start_sample=1024,asetpts=N/SR/TB[filtered];"
            "[clock][filtered]amix=inputs=2:duration=first:weights='0 1':normalize=0")


def prepare_midi_audio(source, wav, start=0.0, duration=None, *, saved=None):
    mode = os.environ.get("MCAT_MIDI_INPUT", "auto")
    curve = os.environ.get("MCAT_MIDI_EQ_CURVE")
    if saved is not None:
        if not isinstance(saved, dict) or saved.get("channels") not in ("stereo", "center"):
            raise ValueError("invalid saved MIDI input settings")
        mode = saved["channels"]
        curve = encode_midi_eq(saved["eq"]) if "eq" in saved else None
    if mode not in ("auto", "center", "stereo"):
        raise ValueError("unknown MIDI input mode")
    input_args = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
    if start:
        input_args += ["-ss", str(start)]
    input_args += ["-i", str(source), "-map", "0:a:0"]
    crop = [f"atrim=duration={duration}"] if duration is not None else []
    selected = "stereo" if mode == "stereo" else "center"
    reason = ""
    if mode == "auto":
        try:
            reason = midi_channel_check(input_args, crop)
        except (ValueError, subprocess.SubprocessError):
            reason = "channel measurement unavailable"
        if reason:
            selected = "stereo"
    # Quantize at the same sample rate as the original Transkun input before
    # mixing channels. The stereo path keeps the original FFmpeg conversion.
    filters = []
    if selected != "stereo" or curve:
        filters = crop + ["aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=stereo",
                          "aformat=sample_fmts=fltp"]
    if selected == "center":
        filters.append("pan=mono|c0=0.5*c0+0.5*c1")
    eq_filter = midi_eq_filter(curve) if curve else None
    if eq_filter:
        filters.append(eq_filter)
    args = input_args.copy()
    if duration is not None:
        args += ["-t", str(duration)]
    if filters:
        args += ["-af", ",".join(filters)]
    args += ["-ar", "44100", "-ac", "1" if selected == "center" else "2",
             "-c:a", "pcm_s16le", str(wav)]
    subprocess.run(args, check=True, timeout=3600)
    settings = {"channels": selected}
    details = [selected]
    if reason:
        details.append(reason)
    if eq_filter:
        details.append("EQ " + hashlib.sha256(eq_filter.encode()).hexdigest()[:12])
        settings["eq"] = json.loads(curve)
    return "MIDI input: " + ", ".join(details), settings
