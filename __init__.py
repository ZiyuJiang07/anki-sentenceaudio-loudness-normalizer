from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Iterable

from anki import hooks
from anki.collection import Collection
from aqt import mw
from aqt.operations import QueryOp
from aqt.qt import (
    QAction,
    QCheckBox,
    QComboBox,
    QDesktopServices,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWidget,
)
from aqt.utils import qconnect, showInfo, showWarning, tooltip


ADDON_DIR = Path(__file__).resolve().parent
USER_FILES_DIR = ADDON_DIR / "user_files"
BACKUP_DIR = USER_FILES_DIR / "original_sentence_audio"
STATE_FILE = USER_FILES_DIR / "normalized_state.json"
SOUND_RE = re.compile(r"\[sound:([^\]]+)\]", re.IGNORECASE)

_pending_files: set[str] = set()
_worker_running = False
_pending_manual_notification = False
_settings_dialog = None


def get_config() -> dict:
    config = mw.addonManager.getConfig(__name__) or {}

    raw_lufs = config.get("target_lufs")
    if raw_lufs is None or str(raw_lufs).strip() == "":
        target_lufs = None
    else:
        try:
            target_lufs = float(raw_lufs)
        except (TypeError, ValueError):
            target_lufs = None

    return {
        "target_deck": str(config.get("target_deck") or ""),
        "include_subdecks": bool(config.get("include_subdecks", True)),
        "field_name": str(config.get("field_name") or ""),
        "target_lufs": target_lufs,
        "true_peak": float(config.get("true_peak", -1.5)),
        "target_lra": float(config.get("target_lra", 7.0)),
        "auto_process_new_audio": bool(config.get("auto_process_new_audio", True)),
        "backup_originals": bool(config.get("backup_originals", True)),
        "ffmpeg_path": str(config.get("ffmpeg_path", "ffmpeg")),
        "delay_ms": int(config.get("delay_ms", 1000)),
    }


def processing_config_ready(config: dict) -> bool:
    return bool(
        config["target_deck"].strip()
        and config["field_name"].strip()
        and config["target_lufs"] is not None
    )


def write_config(config: dict) -> None:
    mw.addonManager.writeConfig(__name__, config)


def ensure_user_dirs() -> None:
    USER_FILES_DIR.mkdir(parents=True, exist_ok=True)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    ensure_user_dirs()
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    ensure_user_dirs()
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, STATE_FILE)


def extract_audio_files(value: str) -> set[str]:
    return {m.group(1) for m in SOUND_RE.finditer(value or "")}


def field_audio_files(note, field_name: str) -> set[str]:
    try:
        if field_name not in note.keys():
            return set()
        return extract_audio_files(note[field_name])
    except Exception:
        return set()


def deck_matches(deck_name: str, config: dict) -> bool:
    target = config["target_deck"].strip()
    if not target:
        return False
    if deck_name == target:
        return True
    return bool(config["include_subdecks"] and deck_name.startswith(target + "::"))


def note_is_in_target_deck(col: Collection, note_id: int, config: dict) -> bool:
    if not note_id:
        return False
    try:
        for cid in col.card_ids_of_note(note_id):
            card = col.get_card(cid)
            if deck_matches(col.decks.name(card.did), config):
                return True
    except Exception:
        return False
    return False


def resolve_ffmpeg(ffmpeg_path: str) -> str | None:
    expanded = os.path.expandvars(os.path.expanduser(ffmpeg_path.strip()))
    if not expanded:
        return None
    candidate = Path(expanded)
    if candidate.is_file():
        return str(candidate)
    return shutil.which(expanded)


def current_settings(config: dict) -> dict:
    return {
        "target_lufs": config["target_lufs"],
        "true_peak": config["true_peak"],
        "target_lra": config["target_lra"],
    }


def already_processed(filename: str, state: dict, config: dict) -> bool:
    record = state.get(filename)
    if not isinstance(record, dict):
        return False
    wanted = current_settings(config)
    return all(record.get(k) == v for k, v in wanted.items())


def analyze_loudness(ffmpeg: str, input_path: Path, config: dict) -> dict:
    audio_filter = (
        f'loudnorm=I={config["target_lufs"]}:'
        f'TP={config["true_peak"]}:'
        f'LRA={config["target_lra"]}:'
        f'print_format=json'
    )
    command = [ffmpeg, "-hide_banner", "-nostats", "-i", str(input_path), "-vn", "-af", audio_filter, "-f", "null", "-"]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "FFmpeg loudness analysis failed.")
    matches = re.findall(r'\{\s*"input_i".*?\}', result.stderr, flags=re.DOTALL)
    if not matches:
        raise RuntimeError("无法从 FFmpeg 输出中读取 loudnorm 分析数据。")
    return json.loads(matches[-1])


def normalize_audio(ffmpeg: str, original_path: Path, output_path: Path, config: dict) -> None:
    measured = analyze_loudness(ffmpeg, original_path, config)
    audio_filter = (
        f'loudnorm=I={config["target_lufs"]}:'
        f'TP={config["true_peak"]}:'
        f'LRA={config["target_lra"]}:'
        f'measured_I={measured["input_i"]}:'
        f'measured_TP={measured["input_tp"]}:'
        f'measured_LRA={measured["input_lra"]}:'
        f'measured_thresh={measured["input_thresh"]}:'
        f'offset={measured["target_offset"]}:'
        f'linear=true:print_format=summary'
    )
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(original_path), "-vn", "-af", audio_filter, str(output_path)]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "FFmpeg normalization failed.")


def process_files_worker(filenames: Iterable[str], media_dir: Path, config: dict) -> dict:
    ensure_user_dirs()

    if not processing_config_ready(config):
        raise RuntimeError("插件尚未完成配置：请设置目标牌组、音频字段和目标 LUFS。")

    ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
    if not ffmpeg:
        raise RuntimeError("找不到 FFmpeg。请在插件设置中选择 ffmpeg.exe。")

    state = load_state()
    done = skipped = missing = 0
    errors: list[str] = []

    for filename in sorted(set(filenames)):
        media_path = media_dir / filename
        if not media_path.exists():
            missing += 1
            continue
        if already_processed(filename, state, config):
            skipped += 1
            continue

        backup_path = BACKUP_DIR / Path(filename).name
        try:
            if config["backup_originals"]:
                if not backup_path.exists():
                    shutil.copy2(media_path, backup_path)
                source_path = backup_path
            else:
                source_path = media_path

            temp_path = media_path.with_name(media_path.stem + ".__sentenceaudio_loudnorm__" + media_path.suffix)
            try:
                normalize_audio(ffmpeg, source_path, temp_path, config)
                os.replace(temp_path, media_path)
            finally:
                if temp_path.exists():
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass

            state[filename] = current_settings(config)
            save_state(state)
            done += 1
        except Exception as exc:
            errors.append(f"{filename}: {exc}")

    return {"done": done, "skipped": skipped, "missing": missing, "errors": errors, "target_lufs": config["target_lufs"]}


def _start_pending_worker() -> None:
    global _worker_running, _pending_manual_notification
    if _worker_running or not _pending_files or mw.col is None:
        return

    config = get_config()
    filenames = set(_pending_files)
    _pending_files.clear()
    manual_notification = _pending_manual_notification
    _pending_manual_notification = False
    media_dir = Path(mw.col.media.dir())
    _worker_running = True

    def task():
        return process_files_worker(filenames, media_dir, config)

    def done(future):
        global _worker_running
        _worker_running = False
        try:
            result = future.result()
            if manual_notification:
                message = (
                    f'目标响度：{result["target_lufs"]:.1f} LUFS\n\n'
                    f'已处理：{result["done"]}\n'
                    f'已符合当前参数，跳过：{result["skipped"]}\n'
                    f'找不到文件：{result["missing"]}'
                )
                if result["errors"]:
                    message += "\n\n失败：\n" + "\n".join(result["errors"][:8])
                showInfo(message)
            elif result["errors"]:
                showWarning("SentenceAudio 响度处理出现错误：\n\n" + "\n".join(result["errors"][:5]))
        except Exception as exc:
            showWarning(f"SentenceAudio 响度处理失败：\n\n{exc}")
        if _pending_files:
            QTimer.singleShot(0, _start_pending_worker)

    mw.taskman.run_in_background(task, done)


def enqueue_files(filenames: Iterable[str], *, manual_notification: bool = False, delay_ms: int | None = None) -> None:
    global _pending_manual_notification
    names = {name for name in filenames if name}
    if not names:
        if manual_notification:
            showInfo("目标牌组中没有找到 SentenceAudio。")
        return
    _pending_files.update(names)
    if manual_notification:
        _pending_manual_notification = True
    config = get_config()
    delay = config["delay_ms"] if delay_ms is None else delay_ms
    QTimer.singleShot(max(0, delay), _start_pending_worker)


def schedule_files_from_hook(filenames: set[str]) -> None:
    if filenames:
        mw.taskman.run_on_main(lambda: enqueue_files(filenames))


def on_note_will_be_added(col: Collection, note, deck_id) -> None:
    config = get_config()
    if not config["auto_process_new_audio"] or not processing_config_ready(config):
        return
    try:
        deck_name = col.decks.name(deck_id)
    except Exception:
        return
    if deck_matches(deck_name, config):
        schedule_files_from_hook(field_audio_files(note, config["field_name"]))


def on_note_will_flush(note) -> None:
    if not getattr(note, "id", 0):
        return
    config = get_config()
    if not config["auto_process_new_audio"] or not processing_config_ready(config):
        return
    col = getattr(note, "col", None)
    if col is None:
        return
    if note_is_in_target_deck(col, int(note.id), config):
        schedule_files_from_hook(field_audio_files(note, config["field_name"]))


def collect_existing_audio(col: Collection, config: dict) -> dict:
    target = config["target_deck"].strip()
    if not target:
        return {"cards": 0, "notes": 0, "files": set()}

    card_ids = col.find_cards(f'deck:"{target}"')
    note_ids: set[int] = set()
    for cid in card_ids:
        card = col.get_card(cid)
        if deck_matches(col.decks.name(card.did), config):
            note_ids.add(int(card.nid))

    filenames: set[str] = set()
    for nid in note_ids:
        filenames.update(field_audio_files(col.get_note(nid), config["field_name"]))

    return {"cards": len(card_ids), "notes": len(note_ids), "files": filenames}


def process_existing_now() -> None:
    if mw.col is None:
        showWarning("当前没有打开 Anki 集合。")
        return

    config = get_config()
    if not config["target_deck"].strip():
        showWarning("请先在插件设置中选择目标牌组。")
        return
    if not config["field_name"].strip():
        showWarning("请先在插件设置中选择音频字段。")
        return
    if config["target_lufs"] is None:
        showWarning("请先在插件设置中填写目标 LUFS。")
        return
    if not resolve_ffmpeg(config["ffmpeg_path"]):
        showWarning("找不到 FFmpeg。请在插件设置中选择 ffmpeg.exe。")
        return

    def success(result: dict) -> None:
        files = result["files"]
        if not files:
            showInfo(
                f'牌组：{config["target_deck"]}\nCards：{result["cards"]}\nNotes：{result["notes"]}\n\n'
                f'没有找到字段 {config["field_name"]} 中的音频。'
            )
            return
        tooltip(f'扫描完成：{len(files)} 个音频，将按 {config["target_lufs"]:.1f} LUFS 后台处理。', period=4000)
        enqueue_files(files, manual_notification=True, delay_ms=0)

    QueryOp(parent=mw, op=lambda col: collect_existing_audio(col, config), success=success).with_progress("正在扫描目标牌组…").run_in_background()


def all_deck_names() -> list[str]:
    if mw.col is None:
        return []
    try:
        items = list(mw.col.decks.all_names_and_ids())
        return sorted((item.name for item in items), key=str.casefold)
    except Exception:
        try:
            return sorted(mw.col.decks.all_names(), key=str.casefold)
        except Exception:
            return []


def all_field_names() -> list[str]:
    if mw.col is None:
        return []
    names: set[str] = set()
    try:
        for model in mw.col.models.all():
            for field in model.get("flds", []):
                name = field.get("name")
                if name:
                    names.add(str(name))
    except Exception:
        pass
    return sorted(names, key=str.casefold)


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent or mw)
        self.setWindowTitle("SentenceAudio Loudness Normalizer")
        self.setMinimumWidth(570)
        self._config = get_config()
        self._build_ui()
        self._load_values()
        self._update_ffmpeg_status()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        intro = QLabel("修改 LUFS 后，可直接点击“保存并重新处理现有音频”；插件会从原始备份重新生成，不会反复转码。")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        form = QFormLayout()
        outer.addLayout(form)

        self.deck_combo = QComboBox()
        self.deck_combo.setEditable(True)
        self.deck_combo.addItems(all_deck_names())
        form.addRow("目标牌组：", self.deck_combo)

        self.include_subdecks = QCheckBox("包含子牌组")
        form.addRow("", self.include_subdecks)

        self.field_combo = QComboBox()
        self.field_combo.setEditable(True)
        self.field_combo.addItems(all_field_names())
        form.addRow("音频字段：", self.field_combo)

        self.lufs_edit = QLineEdit()
        self.lufs_edit.setPlaceholderText("请输入目标 LUFS")
        form.addRow("目标响度（LUFS）：", self.lufs_edit)

        self.true_peak_spin = QDoubleSpinBox()
        self.true_peak_spin.setRange(-20.0, 0.0)
        self.true_peak_spin.setDecimals(1)
        self.true_peak_spin.setSingleStep(0.5)
        self.true_peak_spin.setSuffix(" dBTP")
        form.addRow("True Peak：", self.true_peak_spin)

        self.lra_spin = QDoubleSpinBox()
        self.lra_spin.setRange(1.0, 50.0)
        self.lra_spin.setDecimals(1)
        self.lra_spin.setSingleStep(0.5)
        self.lra_spin.setSuffix(" LU")
        form.addRow("目标 LRA：", self.lra_spin)

        self.auto_process = QCheckBox("asbplayer / AnkiConnect 新增或更新音频后自动处理")
        form.addRow("", self.auto_process)

        self.backup_originals = QCheckBox("保留原始音频备份（推荐）")
        form.addRow("", self.backup_originals)

        ffmpeg_host = QWidget()
        ffmpeg_row = QHBoxLayout(ffmpeg_host)
        ffmpeg_row.setContentsMargins(0, 0, 0, 0)
        self.ffmpeg_edit = QLineEdit()
        self.ffmpeg_browse = QPushButton("浏览…")
        qconnect(self.ffmpeg_browse.clicked, self._browse_ffmpeg)
        ffmpeg_row.addWidget(self.ffmpeg_edit, 1)
        ffmpeg_row.addWidget(self.ffmpeg_browse)
        form.addRow("FFmpeg：", ffmpeg_host)

        self.ffmpeg_status = QLabel()
        self.ffmpeg_status.setWordWrap(True)
        form.addRow("检测结果：", self.ffmpeg_status)

        note = QLabel(
            "原始备份：插件目录 / user_files / original_sentence_audio\n"
            "处理后的音频：仍在 Anki 的 collection.media 中，文件名不变。"
        )
        note.setWordWrap(True)
        outer.addWidget(note)

        buttons = QHBoxLayout()
        outer.addLayout(buttons)
        self.backup_button = QPushButton("打开原始备份")
        self.save_button = QPushButton("保存")
        self.save_reprocess_button = QPushButton("保存并重新处理现有音频")
        self.cancel_button = QPushButton("取消")
        qconnect(self.backup_button.clicked, open_backup_folder)
        qconnect(self.save_button.clicked, self._save_only)
        qconnect(self.save_reprocess_button.clicked, self._save_and_reprocess)
        qconnect(self.cancel_button.clicked, self.reject)
        buttons.addWidget(self.backup_button)
        buttons.addStretch(1)
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.save_reprocess_button)
        buttons.addWidget(self.cancel_button)

    def _load_values(self) -> None:
        self.deck_combo.setCurrentText(self._config["target_deck"])
        self.include_subdecks.setChecked(self._config["include_subdecks"])
        self.field_combo.setCurrentText(self._config["field_name"])
        if self._config["target_lufs"] is None:
            self.lufs_edit.setText("")
        else:
            self.lufs_edit.setText(str(self._config["target_lufs"]))
        self.true_peak_spin.setValue(self._config["true_peak"])
        self.lra_spin.setValue(self._config["target_lra"])
        self.auto_process.setChecked(self._config["auto_process_new_audio"])
        self.backup_originals.setChecked(self._config["backup_originals"])
        self.ffmpeg_edit.setText(self._config["ffmpeg_path"])

    def _browse_ffmpeg(self) -> None:
        current = self.ffmpeg_edit.text().strip()
        start_dir = ""
        if current:
            path = Path(os.path.expandvars(os.path.expanduser(current)))
            if path.exists():
                start_dir = str(path.parent)
        filename, _ = QFileDialog.getOpenFileName(
            self,
            "选择 ffmpeg 可执行文件",
            start_dir,
            "Executable (*.exe);;All files (*)" if os.name == "nt" else "All files (*)",
        )
        if filename:
            self.ffmpeg_edit.setText(filename)
            self._update_ffmpeg_status()

    def _update_ffmpeg_status(self) -> None:
        resolved = resolve_ffmpeg(self.ffmpeg_edit.text() or self._config["ffmpeg_path"])
        self.ffmpeg_status.setText(f"已找到：{resolved}" if resolved else "未找到 FFmpeg。可点击“浏览…”手动选择 ffmpeg.exe。")

    def _save_config(self) -> bool:
        target_deck = self.deck_combo.currentText().strip()
        field_name = self.field_combo.currentText().strip()
        raw_lufs = self.lufs_edit.text().strip()

        if not target_deck:
            showWarning("请选择或输入目标牌组。", parent=self)
            return False

        if not field_name:
            showWarning("请选择或输入音频字段。", parent=self)
            return False

        if not raw_lufs:
            showWarning("请输入目标 LUFS。", parent=self)
            return False

        try:
            target_lufs = float(raw_lufs)
        except ValueError:
            showWarning("目标 LUFS 必须是数字。", parent=self)
            return False

        if not -70.0 <= target_lufs <= -5.0:
            showWarning("目标 LUFS 必须在 -70.0 到 -5.0 之间。", parent=self)
            return False

        config = dict(self._config)
        config.update({
            "target_deck": target_deck,
            "include_subdecks": self.include_subdecks.isChecked(),
            "field_name": field_name,
            "target_lufs": target_lufs,
            "true_peak": float(self.true_peak_spin.value()),
            "target_lra": float(self.lra_spin.value()),
            "auto_process_new_audio": self.auto_process.isChecked(),
            "backup_originals": self.backup_originals.isChecked(),
            "ffmpeg_path": self.ffmpeg_edit.text().strip() or "ffmpeg",
        })

        if not resolve_ffmpeg(config["ffmpeg_path"]):
            showWarning(
                "当前找不到 FFmpeg。可以先保存，但在路径有效前插件无法处理音频。",
                parent=self,
            )

        write_config(config)
        self._config = config
        return True

    def _save_only(self) -> None:
        if self._save_config():
            tooltip(f'已保存。目标响度：{self._config["target_lufs"]:.1f} LUFS', period=2500)
            self.accept()

    def _save_and_reprocess(self) -> None:
        if self._save_config():
            self.accept()
            QTimer.singleShot(0, process_existing_now)


def open_settings_dialog() -> None:
    global _settings_dialog
    dialog = SettingsDialog(mw)
    _settings_dialog = dialog
    dialog.exec()
    _settings_dialog = None


def show_status() -> None:
    config = get_config()
    ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
    media_dir = mw.col.media.dir() if mw.col is not None else "（未打开集合）"

    deck_text = config["target_deck"] or "未设置"
    field_text = config["field_name"] or "未设置"
    lufs_text = (
        f'{config["target_lufs"]:.1f} LUFS'
        if config["target_lufs"] is not None
        else "未设置"
    )

    showInfo(
        "SentenceAudio Loudness Normalizer\n\n"
        f'目标牌组：{deck_text}\n'
        f'包含子牌组：{"是" if config["include_subdecks"] else "否"}\n'
        f'字段：{field_text}\n'
        f'目标响度：{lufs_text}\n'
        f'True Peak：{config["true_peak"]:.1f} dBTP\n'
        f'自动处理新音频：{"开启" if config["auto_process_new_audio"] else "关闭"}\n'
        f'FFmpeg：{ffmpeg or "未找到"}\n\n'
        f'媒体目录：{media_dir}\n'
        f'原始音频备份：{BACKUP_DIR}'
    )


def open_backup_folder() -> None:
    ensure_user_dirs()
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(BACKUP_DIR)))


def setup_menu() -> None:
    menu = QMenu("SentenceAudio 响度", mw)
    mw.form.menuTools.addMenu(menu)

    settings_action = QAction("设置…", mw)
    qconnect(settings_action.triggered, open_settings_dialog)
    menu.addAction(settings_action)

    process_action = QAction("重新处理目标牌组现有音频", mw)
    qconnect(process_action.triggered, process_existing_now)
    menu.addAction(process_action)

    menu.addSeparator()

    status_action = QAction("查看当前状态", mw)
    qconnect(status_action.triggered, show_status)
    menu.addAction(status_action)

    backup_action = QAction("打开原始音频备份文件夹", mw)
    qconnect(backup_action.triggered, open_backup_folder)
    menu.addAction(backup_action)


hooks.note_will_be_added.append(on_note_will_be_added)
hooks.note_will_flush.append(on_note_will_flush)
mw.addonManager.setConfigAction(__name__, open_settings_dialog)
setup_menu()
