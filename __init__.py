from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from statistics import median

from anki import hooks
from anki.collection import Collection
from anki.utils import ids2str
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
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    Qt,
    QTableWidget,
    QTableWidgetItem,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWidget,
)
from aqt.utils import qconnect, showInfo, showWarning, tooltip

from .audio import measure_audio, normalize_audio


ADDON_DIR = Path(__file__).resolve().parent
USER_FILES_DIR = ADDON_DIR / "user_files"
BACKUP_DIR = USER_FILES_DIR / "original_sentence_audio"
STATE_FILE = USER_FILES_DIR / "normalized_state.json"
SOUND_RE = re.compile(r"\[sound:([^\]]+)\]", re.IGNORECASE)

_pending_files: dict[str, set[str]] = {}
_pending_context: tuple[Collection, dict] | None = None
_worker_running = False
_pending_manual_notification = False
_settings_dialog = None


def get_config() -> dict:
    config = mw.addonManager.getConfig(__name__) or {}

    try:
        target_lufs = float(config.get("target_lufs"))
    except (TypeError, ValueError):
        target_lufs = None
    if target_lufs is not None and not -70.0 <= target_lufs <= -5.0:
        target_lufs = None

    raw_rules = config.get("deck_rules")
    if raw_rules is None:
        deck = str(config.get("target_deck") or "").strip()
        field = str(config.get("field_name") or "").strip()
        raw_rules = {}
        if deck or field:
            raw_rules[deck] = {"field_name": field, "include_subdecks": config.get("include_subdecks", True)}
    rules = {}
    if isinstance(raw_rules, dict):
        for deck, rule in raw_rules.items():
            if isinstance(rule, dict):
                rules[deck.strip()] = {
                    "field_name": str(rule.get("field_name") or "").strip(),
                    "reference_field": str(rule.get("reference_field") or "").strip(),
                    "include_subdecks": bool(rule.get("include_subdecks", False)),
                }

    return {
        "deck_rules": rules,
        "target_lufs": target_lufs,
        "true_peak": max(-9.0, min(0.0, float(config.get("true_peak", -1.5)))),
        "target_lra": float(config.get("target_lra", 7.0)),
        "auto_process_new_audio": bool(config.get("auto_process_new_audio", True)),
        "backup_originals": bool(config.get("backup_originals", True)),
        "ffmpeg_path": str(config.get("ffmpeg_path", "ffmpeg")),
        "delay_ms": int(config.get("delay_ms", 1000)),
    }


def processing_config_ready(config: dict) -> bool:
    return config["target_lufs"] is not None and any(
        deck and rule["field_name"] for deck, rule in config["deck_rules"].items()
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
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    ensure_user_dirs()
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, STATE_FILE)


def extract_audio_files(value: str) -> set[str]:
    return {
        name for name in SOUND_RE.findall(value or "")
        if name not in (".", "..") and not any(char in name for char in ("/", "\\", ":", "\0"))
    }


def field_audio_files(note, field_name: str) -> set[str]:
    return extract_audio_files(note[field_name]) if field_name and field_name in note else set()


def rule_for_deck(deck_name: str, rules: dict) -> dict | None:
    name = deck_name
    while name:
        rule = rules.get(name)
        if rule and rule["field_name"] and (name == deck_name or rule["include_subdecks"]):
            return rule
        name = name.rpartition("::")[0]
    return None


def add_note_audio(files: dict[str, set[str]], note, field_name: str, reference_field: str) -> None:
    references = field_audio_files(note, reference_field)
    for name in field_audio_files(note, field_name):
        files[name].update(references)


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
        "algorithm": 2,
        "target_lufs": config["target_lufs"],
        "true_peak": config["true_peak"],
        "target_lra": config["target_lra"],
    }


def reference_stamp(path: Path) -> list[int] | None:
    try:
        stat = path.stat()
        return [stat.st_size, stat.st_mtime_ns]
    except OSError:
        return None


def process_files_worker(filenames: dict[str, set[str]], media_dir: Path, config: dict) -> dict:
    ensure_user_dirs()

    if not processing_config_ready(config):
        raise RuntimeError("插件尚未完成配置：请设置目标牌组、音频字段和目标 LUFS。")

    ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
    if not ffmpeg:
        raise RuntimeError("找不到 FFmpeg。请在插件设置中选择 ffmpeg.exe。")

    state = load_state()
    done = skipped = missing = matched = protected = 0
    errors: list[str] = []
    deviations: list[str] = []
    reference_names = {os.path.normcase(ref) for refs in filenames.values() for ref in refs}
    reference_levels: dict[str, float | None] = {}

    for filename, references in sorted(filenames.items()):
        media_path = media_dir / filename
        if os.path.normcase(filename) in reference_names:
            protected += 1
            continue
        if not media_path.is_file():
            missing += 1
            continue
        stamps = {name: reference_stamp(media_dir / name) for name in sorted(references)}
        settings = dict(current_settings(config), references=stamps)
        record = state.get(filename)
        if isinstance(record, dict) and all(record.get(key) == value for key, value in settings.items()):
            skipped += 1
            continue

        try:
            levels = []
            for name, stamp in stamps.items():
                if stamp is None:
                    continue
                if name not in reference_levels:
                    try:
                        stats, _ = measure_audio(ffmpeg, media_dir / name, config, dual_mono=True)
                        loudness = float(stats["input_i"])
                        reference_levels[name] = loudness if math.isfinite(loudness) else None
                    except (OSError, RuntimeError, ValueError):
                        reference_levels[name] = None
                if reference_levels[name] is not None:
                    levels.append(reference_levels[name])

            target = min(-5.0, max(-70.0, median(levels))) if levels else config["target_lufs"]
            source_path = media_path
            if config["backup_originals"]:
                backup_path = BACKUP_DIR / filename
                if not backup_path.exists():
                    with tempfile.NamedTemporaryFile(dir=BACKUP_DIR, delete=False) as staging:
                        staging_path = Path(staging.name)
                    try:
                        shutil.copy2(media_path, staging_path)
                        os.replace(staging_path, backup_path)
                    finally:
                        staging_path.unlink(missing_ok=True)
                source_path = backup_path

            with tempfile.NamedTemporaryFile(dir=media_dir, prefix=".__sentenceaudio_", suffix=media_path.suffix, delete=False) as output:
                temp_path = Path(output.name)
            try:
                actual = normalize_audio(
                    ffmpeg, source_path, temp_path, dict(config, target_lufs=target), dual_mono=bool(levels)
                )
                os.replace(temp_path, media_path)
            finally:
                temp_path.unlink(missing_ok=True)

            state[filename] = dict(settings, actual_lufs=actual, effective_target_lufs=target)
            save_state(state)
            done += 1
            matched += bool(levels)
            if abs(actual - target) > 1.0:
                deviations.append(f"{filename}：实测 {actual:.1f} / 目标 {target:.1f} LUFS")
        except Exception as exc:
            errors.append(f"{filename}: {exc}")

    return {
        "done": done, "matched": matched, "skipped": skipped, "missing": missing,
        "protected": protected, "errors": errors, "deviations": deviations,
    }


def _start_pending_worker() -> None:
    global _worker_running, _pending_context, _pending_manual_notification
    if _worker_running or _pending_context is None:
        return

    col, config = _pending_context
    _pending_context = None
    filenames = dict(_pending_files)
    _pending_files.clear()
    manual_notification = _pending_manual_notification
    _pending_manual_notification = False
    if col is not mw.col or config != get_config():
        if manual_notification and col is mw.col:
            showInfo("设置已更改，请重新发起批量处理。")
        return
    media_dir = Path(col.media.dir())
    _worker_running = True

    def task():
        return process_files_worker(filenames, media_dir, config)

    def done(future):
        global _worker_running
        _worker_running = False
        try:
            result = future.result()
            if mw.col is not col:
                return
            if manual_notification:
                message = (
                    f'已处理：{result["done"]}\n'
                    f'按单词参考处理：{result["matched"]}\n'
                    f'按固定响度处理：{result["done"] - result["matched"]}\n'
                    f'已有相同处理记录，跳过：{result["skipped"]}\n'
                    f'找不到文件：{result["missing"]}'
                )
                if result["protected"]:
                    message += f'\n同时被用作单词参考，跳过：{result["protected"]}'
                if result["deviations"]:
                    message += (
                        f'\n\n与目标相差超过 1 LU（{len(result["deviations"])} 个）：\n'
                        + "\n".join(result["deviations"][:8])
                    )
                if result["errors"]:
                    message += "\n\n失败：\n" + "\n".join(result["errors"][:8])
                showInfo(message)
            elif result["errors"]:
                showWarning("SentenceAudio 响度处理出现错误：\n\n" + "\n".join(result["errors"][:5]))
        except Exception as exc:
            if mw.col is col:
                showWarning(f"SentenceAudio 响度处理失败：\n\n{exc}")
        finally:
            if _pending_context is not None:
                QTimer.singleShot(0, _start_pending_worker)

    mw.taskman.run_in_background(task, done)


def enqueue_files(
    col: Collection, filenames: dict[str, set[str]], config: dict, *, manual_notification: bool = False
) -> None:
    global _pending_context, _pending_manual_notification
    if col is not mw.col or config != get_config():
        if manual_notification and col is mw.col:
            showInfo("设置已更改，请重新发起批量处理。")
        return
    context = (col, config)
    if _pending_context != context:
        _pending_files.clear()
        _pending_manual_notification = False
        _pending_context = context
    if _pending_manual_notification and not manual_notification:
        for name, references in filenames.items():
            _pending_files.setdefault(name, references)
    else:
        _pending_files.update(filenames)
    _pending_manual_notification |= manual_notification
    delay = 0 if manual_notification else max(0, config["delay_ms"])
    QTimer.singleShot(delay, _start_pending_worker)


def schedule_files_from_hook(col: Collection, filenames: dict[str, set[str]], config: dict) -> None:
    active_col = mw.col
    if filenames and active_col is not None and col == active_col:
        mw.taskman.run_on_main(lambda: enqueue_files(active_col, filenames, config))


def on_note_will_be_added(col: Collection, note, _deck_id) -> None:
    config = get_config()
    if col is not mw.col or not config["auto_process_new_audio"] or not processing_config_ready(config):
        return

    def collect():
        return audio_from_note(note, config) if mw.col is col and note.id else {}

    def done(future):
        if mw.col is not col:
            return
        try:
            files = future.result()
        except Exception as exc:
            showWarning(f"SentenceAudio 无法读取新笔记的牌组：\n\n{exc}")
            return
        if files:
            enqueue_files(col, files, config)

    def submit():
        if mw.col is col and config == get_config():
            mw.taskman.run_in_background(collect, done)

    # Read the actual card decks after the add, including template overrides.
    mw.taskman.run_on_main(lambda: QTimer.singleShot(0, submit))


def on_note_will_flush(note) -> None:
    if not getattr(note, "id", 0):
        return
    config = get_config()
    if not config["auto_process_new_audio"] or not processing_config_ready(config):
        return
    schedule_files_from_hook(note.col, audio_from_note(note, config), config)


def audio_from_note(note, config: dict) -> dict[str, set[str]]:
    col = note.col
    files = defaultdict(set)
    rules = config["deck_rules"]
    for card in note.cards():
        rule = rule_for_deck(col.decks.name(card.did), rules)
        if rule is None and card.odid:
            rule = rule_for_deck(col.decks.name(card.odid), rules)
        if rule:
            add_note_audio(files, note, rule["field_name"], rule["reference_field"])
    return files


def collect_existing_audio(col: Collection, config: dict) -> dict:
    rules_by_id = {}
    for deck in col.decks.all_names_and_ids():
        rule = rule_for_deck(deck.name, config["deck_rules"])
        if rule:
            rules_by_id[deck.id] = rule
    if not rules_by_id:
        return {"cards": 0, "notes": 0, "files": {}}

    # Anki stores a filtered card's home deck in odid.
    deck_ids = ids2str(list(rules_by_id))
    cards = col.db.all(f"select nid, did, odid from cards where did in {deck_ids} or odid in {deck_ids}")
    fields_by_note = defaultdict(set)
    for nid, did, odid in cards:
        rule = rules_by_id.get(did) or rules_by_id[odid]
        fields_by_note[nid].add((rule["field_name"], rule["reference_field"]))

    files = defaultdict(set)
    for nid, fields in fields_by_note.items():
        note = col.get_note(nid)
        for field_name, reference_field in fields:
            add_note_audio(files, note, field_name, reference_field)

    return {"cards": len(cards), "notes": len(fields_by_note), "files": files}


def process_existing_now() -> None:
    col = mw.col
    if col is None:
        showWarning("当前没有打开 Anki 集合。")
        return

    config = get_config()
    if not processing_config_ready(config):
        showWarning("请先在插件设置中选择牌组和音频字段，并填写固定响度。")
        return
    if not resolve_ffmpeg(config["ffmpeg_path"]):
        showWarning("找不到 FFmpeg。请在插件设置中选择 ffmpeg.exe。")
        return

    def success(result: dict) -> None:
        files = result["files"]
        if not files:
            showInfo(
                f'已扫描 {result["cards"]} 张卡、{result["notes"]} 条笔记。\n'
                "没有在所选音频字段中找到文件。"
            )
            return
        tooltip(f"找到 {len(files)} 个句子音频，正在后台处理。", period=4000)
        enqueue_files(col, files, config, manual_notification=True)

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
        self.setMinimumWidth(720)
        self.resize(860, 610)
        self._config = get_config()
        self._deck_names = all_deck_names()
        self._field_names = all_field_names()
        self._build_ui()
        self._load_values()
        self._update_ffmpeg_status()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        intro = QLabel("每行设置一个牌组。选填单词参考字段，让句子对齐同一条笔记的单词音频。参考缺失时使用固定响度。")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        self.rules_table = QTableWidget(0, 5)
        self.rules_table.setHorizontalHeaderLabels(["目标牌组", "句子音频字段", "单词参考字段（选填）", "包含子牌组", ""])
        self.rules_table.verticalHeader().hide()
        self.rules_table.verticalHeader().setDefaultSectionSize(34)
        self.rules_table.setMinimumHeight(170)
        header = self.rules_table.horizontalHeader()
        for column in range(3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        for column in (3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        outer.addWidget(self.rules_table, 1)

        add_deck = QPushButton("添加牌组")
        qconnect(add_deck.clicked, lambda: self._add_deck_row())
        outer.addWidget(add_deck, alignment=Qt.AlignmentFlag.AlignLeft)

        form = QFormLayout()
        outer.addLayout(form)

        self.lufs_edit = QLineEdit()
        self.lufs_edit.setPlaceholderText("请输入固定响度")
        form.addRow("固定响度（LUFS）：", self.lufs_edit)

        self.true_peak_spin = QDoubleSpinBox()
        self.true_peak_spin.setRange(-9.0, 0.0)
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
            "开启备份后，重新处理会使用原始音频。处理结果写回 Anki 媒体目录中的原文件名。"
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

    def _add_deck_row(self, deck: str = "", rule: dict | None = None) -> None:
        rule = rule or {}
        row = self.rules_table.rowCount()
        self.rules_table.insertRow(row)
        combo_values = (
            (self._deck_names, deck, "选择牌组"),
            (self._field_names, rule.get("field_name", ""), "选择句子字段"),
            (self._field_names, rule.get("reference_field", ""), "无（固定响度）"),
        )
        for column, (choices, value, placeholder) in enumerate(combo_values):
            combo = QComboBox()
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.addItem("")
            combo.addItems(choices)
            combo.setCurrentText(value)
            combo.lineEdit().setPlaceholderText(placeholder)
            combo.setAccessibleName(self.rules_table.horizontalHeaderItem(column).text())
            self.rules_table.setCellWidget(row, column, combo)

        subdecks = QTableWidgetItem()
        subdecks.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
        subdecks.setCheckState(Qt.CheckState.Checked if rule.get("include_subdecks") else Qt.CheckState.Unchecked)
        self.rules_table.setItem(row, 3, subdecks)

        remove = QPushButton("移除")
        qconnect(remove.clicked, lambda: self.rules_table.removeRow(self.rules_table.row(subdecks)))
        self.rules_table.setCellWidget(row, 4, remove)

    def _load_values(self) -> None:
        for deck, rule in self._config["deck_rules"].items():
            self._add_deck_row(deck, rule)
        if not self.rules_table.rowCount():
            self._add_deck_row()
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
        raw_lufs = self.lufs_edit.text().strip()
        deck_names = {deck.casefold(): deck for deck in self._deck_names}
        rules = {}
        for row in range(self.rules_table.rowCount()):
            deck_text, field_name, reference_field = (
                self.rules_table.cellWidget(row, column).currentText().strip() for column in range(3)
            )
            if not (deck_text or field_name or reference_field):
                continue
            deck = deck_names.get(deck_text.casefold())
            if not deck or not field_name:
                showWarning(f"第 {row + 1} 行请选择有效牌组并填写句子音频字段。", parent=self)
                return False
            if deck in rules:
                showWarning(f"牌组已重复添加：{deck}", parent=self)
                return False
            if field_name == reference_field:
                showWarning(f"{deck} 的句子音频字段和单词参考字段需要分别设置。", parent=self)
                return False
            rules[deck] = {
                "field_name": field_name,
                "reference_field": reference_field,
                "include_subdecks": self.rules_table.item(row, 3).checkState() == Qt.CheckState.Checked,
            }
        if not rules:
            showWarning("请至少设置一个牌组和它的句子音频字段。", parent=self)
            return False

        if not raw_lufs:
            showWarning("请输入固定响度。", parent=self)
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
            "deck_rules": rules,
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
            tooltip(f'已保存 {len(self._config["deck_rules"])} 个牌组的设置。', period=2500)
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

    deck_rows = []
    for deck, rule in config["deck_rules"].items():
        name = deck or "未选择牌组"
        if rule["include_subdecks"]:
            name += "（含子牌组）"
        fields = rule["field_name"] or "未选择句子字段"
        if rule["reference_field"]:
            fields += f' ← {rule["reference_field"]}'
        deck_rows.append(f"{name}：{fields}")
    lufs_text = (
        f'{config["target_lufs"]:.1f} LUFS'
        if config["target_lufs"] is not None
        else "未设置"
    )

    showInfo(
        "SentenceAudio Loudness Normalizer\n\n"
        + ("\n".join(deck_rows) or "未设置目标牌组")
        + f'\n\n固定响度：{lufs_text}\n'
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

    process_action = QAction("重新处理所选牌组现有音频", mw)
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
