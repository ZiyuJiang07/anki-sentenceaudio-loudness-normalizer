from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from statistics import median
from threading import Event


class AudioCancelled(Exception):
    """A request stopped processing before the result was committed."""


def check_cancelled(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise AudioCancelled


def run_filter(
    ffmpeg: str, source: Path, audio_filter: str, output: Path | None = None, *, cancel: Event | None = None
) -> str:
    check_cancelled(cancel)
    command = [
        ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-filter_threads", "1",
        "-threads", "1", "-i", str(source), "-map", "0:a:0", "-af", audio_filter,
    ]
    command += ["-f", "null", "-"] if output is None else ["-y", "-threads", "1", "-ar", "48000", str(output)]
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW
        if cancel is not None:
            flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    options = dict(
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    if cancel is None:
        result = subprocess.run(command, **options)
        returncode, stderr = result.returncode, result.stderr
    else:
        with subprocess.Popen(command, **options) as process:
            try:
                while True:
                    check_cancelled(cancel)
                    try:
                        _, stderr = process.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except AudioCancelled:
                process.kill()
                process.communicate()
                raise
            returncode = process.returncode
    check_cancelled(cancel)
    if returncode != 0:
        raise RuntimeError("\n".join(stderr.strip().splitlines()[-6:]) or "FFmpeg audio processing failed.")
    return stderr


def loudnorm_filter(config: dict) -> str:
    return (
        f'loudnorm=I={config["target_lufs"]}:TP={config["true_peak"]}:'
        f'LRA={config["target_lra"]}:dual_mono={str(config["dual_mono"]).lower()}'
    )


def measure_audio(ffmpeg: str, source: Path, config: dict, *, cancel: Event | None = None) -> tuple[dict, bool]:
    audio_filter = loudnorm_filter(config) + ":print_format=json"

    def read_stats(prefix: str = "") -> dict:
        stderr = run_filter(ffmpeg, source, prefix + audio_filter, cancel=cancel)
        match = re.search(r'\{\s*"input_i".*?\}', stderr, flags=re.DOTALL)
        if not match:
            raise RuntimeError("Could not parse loudness statistics from FFmpeg output.")
        return json.loads(match[0])

    measured = read_stats()
    if math.isfinite(float(measured["input_i"])) or not math.isfinite(float(measured["input_tp"])):
        return measured, False

    # A short non-silent clip may not fill the LUFS measurement window.
    repeated = read_stats("aresample=48000,aloop=loop=-1:size=24000,atrim=duration=1.2,")
    repeated["input_tp"] = measured["input_tp"]
    return repeated, True


def probe_loudness(ffmpeg: str, source: Path, config: dict, *, cancel: Event | None = None) -> float | None:
    try:
        stats, _ = measure_audio(ffmpeg, source, config, cancel=cancel)
        level = float(stats["input_i"])
        return level if math.isfinite(level) else None
    except (OSError, RuntimeError, ValueError):
        return None


def reference_loudness(measured: Iterable[float | None]) -> float | None:
    levels = [level for level in measured if level is not None]
    return min(-5.0, max(-70.0, median(levels))) if levels else None


def normalize_audio(ffmpeg: str, source: Path, output: Path, config: dict, *, cancel: Event | None = None) -> float:
    target = config["target_lufs"]
    peak_ceiling = config["true_peak"]
    # The final codec can raise peaks, so leave room during filtering.
    filter_config = dict(config, true_peak=max(-9.0, peak_ceiling - 0.5))
    measured, repeated = measure_audio(ffmpeg, source, filter_config, cancel=cancel)
    input_lufs = float(measured["input_i"])
    if not math.isfinite(input_lufs):
        raise RuntimeError("Source audio is too quiet or has no measurable loudness.")

    gain = target - input_lufs

    def levels(path: Path) -> tuple[float, float]:
        stats, _ = measure_audio(ffmpeg, path, filter_config, cancel=cancel)
        return float(stats["input_i"]), float(stats["input_tp"])

    def limit(path: Path, gain_db: float, headroom: float = 0.5) -> tuple[float, float]:
        ceiling = 10 ** ((peak_ceiling - headroom) / 20)
        audio_filter = (
            f"aresample=192000,volume={gain_db:.3f}dB,"
            f"alimiter=limit={ceiling:.8f}:attack=2:release=20:level=0:latency=1"
        )
        run_filter(ffmpeg, source, audio_filter, path, cancel=cancel)
        return levels(path)

    if repeated:
        actual, actual_peak = limit(output, gain)
    else:
        audio_filter = (
            loudnorm_filter(filter_config)
            + f':measured_I={measured["input_i"]}:measured_TP={measured["input_tp"]}'
            + f':measured_LRA={measured["input_lra"]}:measured_thresh={measured["input_thresh"]}'
            + f':offset={measured["target_offset"]}:linear=true'
        )
        run_filter(ffmpeg, source, audio_filter, output, cancel=cancel)
        actual, actual_peak = levels(output)

    if actual < target - 1.0 or actual_peak > peak_ceiling:
        candidate = output.with_name(output.stem + ".limited" + output.suffix)
        try:
            limited, limited_peak = (actual, actual_peak) if repeated else limit(candidate, gain)
            if limited < target - 1.0 or limited_peak > peak_ceiling:
                correction = min(6.0, max(0.0, target - limited))
                headroom = 0.5 + max(0.0, limited_peak - peak_ceiling)
                corrected = output.with_name(output.stem + ".corrected" + output.suffix)
                try:
                    corrected_lufs, corrected_peak = limit(corrected, gain + correction, headroom)
                    if corrected_peak <= peak_ceiling and (
                        limited_peak > peak_ceiling or abs(corrected_lufs - target) < abs(limited - target)
                    ):
                        os.replace(corrected, candidate)
                        limited, limited_peak = corrected_lufs, corrected_peak
                finally:
                    corrected.unlink(missing_ok=True)

            if limited_peak <= peak_ceiling and (
                actual_peak > peak_ceiling or abs(limited - target) < abs(actual - target)
            ):
                os.replace(candidate, output)
                actual, actual_peak = limited, limited_peak
        finally:
            candidate.unlink(missing_ok=True)

    if actual_peak > peak_ceiling or not math.isfinite(actual):
        raise RuntimeError("Normalized audio exceeded True Peak ceiling or could not be measured; original kept.")
    return actual
