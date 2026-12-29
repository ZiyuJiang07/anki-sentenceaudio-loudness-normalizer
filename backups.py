from __future__ import annotations

import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from threading import Lock


MEDIA_WRITE_LOCK = Lock()


def is_media_filename(name: str) -> bool:
    return bool(name) and name not in (".", "..") and not any(char in name for char in ("/", "\\", ":", "\0"))


@contextmanager
def staged_copy(source: Path, directory: Path):
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".__sentenceaudio_", delete=False) as output:
        temporary = Path(output.name)
    try:
        shutil.copyfile(source, temporary)
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


class BackupStore:
    def __init__(self, user_files: Path, media_dir: Path):
        self.media_dir = media_dir.resolve()
        self.profile_key = sha256(os.path.normcase(str(self.media_dir)).encode("utf-8")).hexdigest()[:24]
        self.profiles_root = user_files / "profiles"
        self.profile_dir = self.profiles_root / self.profile_key
        self.profile_backup_dir = self.profile_dir / "original_sentence_audio"
        self.state_file = self.profile_dir / "normalized_state.json"
        self.meta_file = self.profile_dir / "profile_meta.json"
        self.lock_dir = self.profile_dir / "restore_locks"
        self.legacy_dir = user_files / "original_sentence_audio"
        self.legacy_state = user_files / "normalized_state.json"
        self.legacy_owner = user_files / "legacy_backup_profile.txt"

    @staticmethod
    def _has_profile_data(directory: Path) -> bool:
        if not directory.is_dir():
            return False
        if (directory / "normalized_state.json").is_file():
            return True
        for sub in ("original_sentence_audio", "restore_locks"):
            sub_dir = directory / sub
            if sub_dir.is_dir():
                try:
                    if any(p.is_file() and not p.name.startswith(".") for p in sub_dir.iterdir()):
                        return True
                except OSError:
                    continue
        return False

    @staticmethod
    def _read_profile_name(directory: Path) -> str | None:
        meta_path = directory / "profile_meta.json"
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        name = data.get("profile_name") if isinstance(data, dict) else None
        return name.strip() if isinstance(name, str) and name.strip() else None

    def record_profile_name(self, profile_name: str) -> None:
        clean = profile_name.strip()
        if not clean or not self.profile_dir.is_dir():
            return
        if self._read_profile_name(self.profile_dir) == clean:
            return
        try:
            with tempfile.NamedTemporaryFile(dir=self.profile_dir, delete=False) as output:
                temporary = Path(output.name)
            try:
                temporary.write_text(
                    json.dumps({"profile_name": clean}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(temporary, self.meta_file)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            pass

    def auto_migrate_profile(self, *, profile_name: str | None = None, single_profile: bool = False) -> bool:
        """Relocate existing profile state/backups when the media folder path changes (e.g. new computer/OS)."""
        if self._has_profile_data(self.profile_dir) or not self.profiles_root.is_dir():
            return False
        if not MEDIA_WRITE_LOCK.acquire(blocking=False):
            return False
        try:
            if self._has_profile_data(self.profile_dir):
                return False
            candidates = [
                entry for entry in self.profiles_root.iterdir()
                if entry != self.profile_dir and self._has_profile_data(entry)
            ]
            if not candidates:
                return False

            target_candidate: Path | None = None
            clean_name = profile_name.strip() if isinstance(profile_name, str) and profile_name.strip() else None
            if clean_name:
                name_matches = [entry for entry in candidates if self._read_profile_name(entry) == clean_name]
                if len(name_matches) == 1:
                    target_candidate = name_matches[0]
            if target_candidate is None and single_profile and len(candidates) == 1:
                target_candidate = candidates[0]
            if target_candidate is None:
                return False

            if self.profile_dir.exists():
                shutil.rmtree(self.profile_dir)
            target_candidate.rename(self.profile_dir)
            return True
        except OSError:
            return False
        finally:
            MEDIA_WRITE_LOCK.release()

    def _legacy_owner_key(self) -> str | None:
        try:
            return self.legacy_owner.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None

    def owns_legacy(self) -> bool:
        return self._legacy_owner_key() == self.profile_key

    def legacy_unassigned(self) -> bool:
        return self._legacy_owner_key() is None

    def has_unassigned_legacy(self) -> bool:
        if not self.legacy_unassigned():
            return False
        return self.legacy_state.is_file() or (
            self.legacy_dir.is_dir() and any(path.is_file() for path in self.legacy_dir.iterdir())
        )

    def associate_legacy(self) -> bool:
        self.legacy_owner.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.legacy_owner.open("x", encoding="utf-8") as owner:
                owner.write(self.profile_key)
        except FileExistsError:
            pass
        return self.owns_legacy()

    def _backup_directories(self) -> tuple[Path, ...]:
        if self.owns_legacy():
            # Prefer the original shared folder to any copies made by earlier test builds.
            return self.legacy_dir, self.profile_backup_dir
        return (self.profile_backup_dir,)

    @property
    def backup_dir(self) -> Path:
        return self._backup_directories()[0]

    def inventory(self) -> dict[str, Path]:
        files = {}
        for directory in self._backup_directories():
            if directory.is_dir():
                for path in directory.iterdir():
                    if is_media_filename(path.name) and path.is_file():
                        files.setdefault(os.path.normcase(path.name), path)
        return {path.name: path for path in files.values()}

    def original(self, name: str) -> Path | None:
        if not is_media_filename(name):
            return None
        for directory in self._backup_directories():
            path = directory / name
            if path.is_file():
                return path
        return None

    def back_up(self, source: Path) -> Path:
        existing = self.original(source.name)
        if existing is not None:
            return existing
        directory = self.backup_dir
        directory.mkdir(parents=True, exist_ok=True)
        backup = directory / source.name
        with staged_copy(source, directory) as temporary:
            os.replace(temporary, backup)
        return backup

    @staticmethod
    def _read_state(path: Path) -> dict:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(state, dict):
            raise ValueError(f"Could not read processing state: {path.name}")
        return state

    def load_state(self) -> dict:
        if self.owns_legacy() and not self.state_file.exists():
            try:
                return self._read_state(self.legacy_state)
            except (OSError, ValueError):
                return {}
        return self._read_state(self.state_file)

    def save_state(self, state: dict) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.profile_dir, delete=False) as output:
            temporary = Path(output.name)
        try:
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self.state_file)
        finally:
            temporary.unlink(missing_ok=True)

    def is_locked(self, name: str) -> bool:
        return (self.lock_dir / name).is_file()

    def restore(self, filenames: set[str]) -> tuple[int, list[str]]:
        with MEDIA_WRITE_LOCK:
            return self._restore_files(filenames)

    def _restore_files(self, filenames: set[str]) -> tuple[int, list[str]]:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        restored = 0
        errors = []
        for name in sorted(filenames):
            try:
                source = self.original(name)
                if source is None:
                    raise FileNotFoundError("Original audio backup not found")
                with staged_copy(source, self.media_dir) as temporary:
                    lock = self.lock_dir / name
                    # Persist the lock before the restored media becomes visible to automatic processing.
                    try:
                        lock.touch(exist_ok=False)
                        new_lock = True
                    except FileExistsError:
                        new_lock = False
                    try:
                        os.replace(temporary, self.media_dir / name)
                    except OSError:
                        if new_lock:
                            lock.unlink(missing_ok=True)
                        raise
                restored += 1
            except OSError as exc:
                errors.append(f"{name} · {exc}")
        return restored, errors
