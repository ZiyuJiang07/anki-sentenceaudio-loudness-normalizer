from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unicodedata
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from stat import S_ISREG
from threading import Event, Lock
from time import monotonic

from .audio import AudioCancelled, check_cancelled, normalize_audio, probe_loudness, reference_loudness
from .backups import MEDIA_WRITE_LOCK, BackupStore


MAC_FFMPEG_PATHS = ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/local/bin/ffmpeg")
MAX_WORKERS = 10
STATE_BATCH_SIZE = 100
STATE_FLUSH_INTERVAL = 10.0


@dataclass(frozen=True)
class ProcessingProgress:
    total: int
    completed: int = 0
    done: int = 0
    skipped: int = 0
    failed: int = 0
    last_file: str = ""


class BatchControl:
    def __init__(self, total: int):
        self.cancel = Event()
        self._lock = Lock()
        self._progress = ProcessingProgress(total)

    def update(self, progress: ProcessingProgress) -> None:
        with self._lock:
            self._progress = progress

    def progress(self) -> ProcessingProgress:
        with self._lock:
            return self._progress


@dataclass(frozen=True)
class FileResult:
    status: str
    record: dict | None = None
    matched: bool = False
    deviation: str = ""


def worker_count(config: dict) -> int:
    requested = config.get("processing_workers", 0)
    if requested:
        return max(1, min(MAX_WORKERS, requested))
    cpu_count = getattr(os, "process_cpu_count", os.cpu_count)() or 2
    return max(1, min(4, cpu_count // 2))


def processing_config_ready(config: dict) -> bool:
    return config["target_lufs"] is not None and any(
        deck and rule["field_names"] for deck, rule in config["deck_rules"].items()
    )


def resolve_ffmpeg(ffmpeg_path: str) -> str | None:
    command = os.path.expandvars(os.path.expanduser(ffmpeg_path.strip())) or "ffmpeg"
    found = shutil.which(command)
    if found or command != "ffmpeg" or sys.platform != "darwin":
        return found
    for path in MAC_FFMPEG_PATHS:
        found = shutil.which(path)
        if found:
            return found
    return None


def current_settings(config: dict) -> dict:
    return {
        "algorithm": 2,
        "target_lufs": config["target_lufs"],
        "true_peak": config["true_peak"],
        "target_lra": config["target_lra"],
        "dual_mono": config["dual_mono"],
    }


def reference_stamp(path: Path) -> list[int] | None:
    try:
        stat = path.stat()
        return [stat.st_size, stat.st_mtime_ns]
    except OSError:
        return None


def _possible_alias(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _same_media_name(media_dir: Path, one: str, other: str) -> bool:
    if os.path.normcase(one) == os.path.normcase(other):
        return True
    try:
        return (media_dir / one).samefile(media_dir / other)
    except OSError:
        return False


def _unique_files(media_dir: Path, filenames: dict[str, set[str]], manual_files: set[str]):
    alternatives = defaultdict(list)
    unique = {}
    manual_names = set()
    for name, refs in filenames.items():
        candidates = alternatives[_possible_alias(name)]
        filename = next((other for other in candidates if _same_media_name(media_dir, name, other)), None)
        if filename is None:
            filename = name
            candidates.append(name)
            unique[name] = set()
        unique[filename].update(refs)
        if name in manual_files:
            manual_names.add(filename)
    return unique, manual_names


def _empty_result(total: int) -> dict:
    return dict(total=total, completed=0, done=0, skipped=0, missing=0, matched=0, protected=0, locked=0,
                errors=[], deviations=[], cancelled=False, state_error=None)


def process_files_worker(
    filenames: dict[str, set[str]], store: BackupStore, config: dict, manual_files: set[str], *, control: BatchControl | None = None
) -> dict:
    if not processing_config_ready(config):
        raise RuntimeError("请设置目标牌组、音频字段和目标 LUFS。")
    ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
    if not ffmpeg:
        raise RuntimeError("找不到 FFmpeg。请在高级设置中选择 FFmpeg 可执行文件。")

    if control is None:
        control = BatchControl(len(filenames))
    while not control.cancel.is_set():
        if MEDIA_WRITE_LOCK.acquire(timeout=0.2):
            try:
                return _run_batch(filenames, store, config, manual_files, control, ffmpeg)
            finally:
                MEDIA_WRITE_LOCK.release()
    return dict(_empty_result(len(filenames)), cancelled=True)


def _run_batch(filenames, store, config, manual_files, control, ffmpeg) -> dict:
    media_dir = store.media_dir
    filenames, manual_files = _unique_files(media_dir, filenames, manual_files)
    total = len(filenames)
    result = _empty_result(total)
    control.update(ProcessingProgress(total))
    state = store.load_state()
    settings = current_settings(config)
    cancel = control.cancel
    reference_names = defaultdict(set)
    for refs in filenames.values():
        for ref in refs:
            reference_names[_possible_alias(ref)].add(ref)

    @cache
    def stamp(name: str):
        return reference_stamp(media_dir / name)

    @cache
    def measure_reference(name: str):
        return probe_loudness(ffmpeg, media_dir / name, config, cancel=cancel)

    def process_one(filename: str, references: set[str], record) -> FileResult:
        check_cancelled(cancel)
        if any(_same_media_name(media_dir, filename, ref) for ref in reference_names.get(_possible_alias(filename), ())):
            return FileResult("protected")
        locked = store.is_locked(filename)
        if locked and filename not in manual_files:
            return FileResult("locked")
        media_path = media_dir / filename
        try:
            original_stat = media_path.stat()
        except FileNotFoundError:
            return FileResult("missing")
        if not S_ISREG(original_stat.st_mode):
            return FileResult("missing")
        stamps = {name: stamp(name) for name in sorted(references)}
        if (
            not locked and isinstance(record, dict)
            and record.get("references", {}) == stamps
            and (not stamps or "dual_mono" in record)
            # Earlier fixed-target versions measured mono without dual-mono compensation.
            and all(record.get(key, False if key == "dual_mono" else None) == value for key, value in settings.items())
        ):
            return FileResult("skipped")

        reference = reference_loudness(measure_reference(name) for name, value in stamps.items() if value is not None)
        target = config["target_lufs"] if reference is None else reference
        check_cancelled(cancel)
        source = store.original(filename) if config["backup_originals"] or locked else None
        if source is None:
            source = store.back_up(media_path) if config["backup_originals"] else media_path

        with tempfile.NamedTemporaryFile(dir=media_dir, prefix=".__sentenceaudio_", suffix=media_path.suffix, delete=False) as output:
            temp_path = Path(output.name)
        try:
            actual = normalize_audio(ffmpeg, source, temp_path, dict(config, target_lufs=target), cancel=cancel)
            current_stat = media_path.stat()
            if (current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns) != (
                original_stat.st_ino, original_stat.st_size, original_stat.st_mtime_ns
            ):
                raise RuntimeError("音频在处理期间已更改，请重新处理。")
            check_cancelled(cancel)
            os.replace(temp_path, media_path)
        finally:
            temp_path.unlink(missing_ok=True)
        record = dict(settings, references=stamps, actual_lufs=actual, effective_target_lufs=target)
        deviation = f"{filename} · 实测 {actual:.1f} / 目标 {target:.1f} LUFS" if abs(actual - target) > 1.0 else ""
        return FileResult("done", record, reference is not None, deviation)

    dirty = 0
    last_saved = monotonic()

    def checkpoint(*, final: bool = False) -> None:
        nonlocal dirty, last_saved
        if not dirty:
            return
        if not final and (result["state_error"] or (
            dirty < STATE_BATCH_SIZE and monotonic() - last_saved < STATE_FLUSH_INTERVAL
        )):
            return
        try:
            store.save_state(state)
        except (OSError, ValueError) as exc:
            result["state_error"] = str(exc)
            cancel.set()
        else:
            dirty = 0
            last_saved = monotonic()

    max_workers = min(worker_count(config), max(1, total))
    pending = iter(sorted(filenames.items()))
    last_file = ""
    try:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="SentenceAudio") as pool:
            running = {}

            def fill_slots() -> None:
                while len(running) < max_workers and not cancel.is_set():
                    item = next(pending, None)
                    if item is None:
                        break
                    filename, references = item
                    future = pool.submit(process_one, filename, references, state.get(filename))
                    running[future] = filename

            fill_slots()
            while running:
                completed, _ = wait(running, timeout=1.0 if dirty else None, return_when=FIRST_COMPLETED)
                for future in completed:
                    filename = running.pop(future)
                    try:
                        outcome = future.result()
                    except AudioCancelled:
                        continue
                    except Exception as exc:
                        result["errors"].append(f"{filename} · {exc}")
                    else:
                        result[outcome.status] += 1
                        if outcome.record is not None:
                            state[filename] = outcome.record
                            dirty += 1
                            result["matched"] += outcome.matched
                        if outcome.deviation:
                            result["deviations"].append(outcome.deviation)
                    result["completed"] += 1
                    last_file = filename
                control.update(ProcessingProgress(
                    total, result["completed"], result["done"],
                    sum(result[key] for key in ("skipped", "missing", "protected", "locked")),
                    len(result["errors"]), last_file,
                ))
                checkpoint()
                fill_slots()
    finally:
        checkpoint(final=True)

    result["cancelled"] = cancel.is_set() and result["completed"] < total
    return result
