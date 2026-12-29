from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from random import shuffle

from anki import hooks
from anki.collection import Collection
from anki.utils import ids2str
from aqt import gui_hooks, mw
from aqt.operations import QueryOp
from aqt.qt import (
    QAction,
    QCheckBox,
    QComboBox,
    QDesktopServices,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QRadioButton,
    QSignalBlocker,
    QSizePolicy,
    QSpinBox,
    Qt,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTimer,
    QUrl,
    QVBoxLayout,
    QWidget,
)
from aqt.sound import av_player
from aqt.utils import askUser, qconnect, showInfo, showWarning, tooltip

from .audio import normalize_audio, probe_loudness
from .backups import BackupStore, is_media_filename
from .batch_dialog import BatchProgressDialog
from .processing import (
    MAX_WORKERS, BatchControl, process_files_worker, processing_config_ready, resolve_ffmpeg, worker_count,
)


ADDON_DIR = Path(__file__).resolve().parent
USER_FILES_DIR = ADDON_DIR / "user_files"
SOUND_RE = re.compile(r"\[sound:([^\]]+)\]", re.IGNORECASE)

OPTIMAL_TRUE_PEAK = -1.5
OPTIMAL_TARGET_LRA = 7.0
OPTIMAL_DUAL_MONO = True

_pending_files: set[str] = set()
_pending_manual_files: set[str] = set()
_pending_context: tuple[Collection, dict] | None = None
_active_batch: tuple[Collection, BatchControl] | None = None
_processing_window: BatchProgressDialog | None = None
_settings_dialog = None


@dataclass(frozen=True)
class DeckFieldInfo:
    name: str
    audio_notes: int
    note_types: tuple[str, ...]


def get_config() -> dict:
    config = mw.addonManager.getConfig(__name__) or {}

    try:
        target_lufs = float(config.get("target_lufs"))
    except (TypeError, ValueError):
        target_lufs = None
    if target_lufs is not None and not -70.0 <= target_lufs <= -5.0:
        target_lufs = None

    try:
        processing_workers = max(0, min(MAX_WORKERS, int(config.get("processing_workers", 0))))
    except (TypeError, ValueError, OverflowError):
        processing_workers = 0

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
                names = rule.get("field_names", [str(rule.get("field_name") or "").strip()])
                if not isinstance(names, list):
                    names = []
                field_names = list(dict.fromkeys(
                    name.strip() for name in names if isinstance(name, str) and name.strip()
                ))
                rules[deck.strip()] = {
                    "field_names": field_names,
                    "include_subdecks": bool(rule.get("include_subdecks", False)),
                }

    return {
        "deck_rules": rules,
        "target_lufs": target_lufs,
        "true_peak": max(-9.0, min(0.0, float(config.get("true_peak", OPTIMAL_TRUE_PEAK)))),
        "target_lra": float(config.get("target_lra", OPTIMAL_TARGET_LRA)),
        "dual_mono": bool(config.get("dual_mono", OPTIMAL_DUAL_MONO)),
        "auto_process_new_audio": bool(config.get("auto_process_new_audio", True)),
        "backup_originals": bool(config.get("backup_originals", True)),
        "ffmpeg_path": str(config.get("ffmpeg_path", "ffmpeg")),
        "processing_workers": processing_workers,
        "delay_ms": int(config.get("delay_ms", 1000)),
    }


def write_config(config: dict) -> None:
    mw.addonManager.writeConfig(__name__, config)


def backup_store_for(col: Collection) -> BackupStore:
    store = BackupStore(USER_FILES_DIR, Path(col.media.dir()))
    try:
        single_profile = len(mw.pm.profiles()) == 1
    except Exception:
        single_profile = False
    profile_name = getattr(mw.pm, "name", None)
    store.auto_migrate_profile(profile_name=profile_name, single_profile=single_profile)
    if store.legacy_unassigned() and single_profile:
        store.associate_legacy()
    if isinstance(profile_name, str) and profile_name.strip():
        store.record_profile_name(profile_name)
    return store


def extract_audio_files(value: str) -> set[str]:
    return {name for name in SOUND_RE.findall(value or "") if is_media_filename(name)}


def audio_from_fields(note, field_names: Iterable[str]) -> set[str]:
    files = set()
    for name in field_names:
        if name in note:
            files.update(extract_audio_files(note[name]))
    return files


def rule_for_deck(deck_name: str, rules: dict) -> dict | None:
    name = deck_name
    while name:
        rule = rules.get(name)
        if rule and rule["field_names"] and (name == deck_name or rule["include_subdecks"]):
            return rule
        name = name.rpartition("::")[0]
    return None


def _matching_deck_ids(col: Collection, deck_name: str, include_subdecks: bool) -> list[int]:
    prefix = f"{deck_name}::"
    ids = []
    try:
        items = col.decks.all_names_and_ids()
    except Exception:
        return []
    for deck in items:
        if deck.name == deck_name or (include_subdecks and deck.name.startswith(prefix)):
            ids.append(deck.id)
    return ids


def discover_deck_fields(col: Collection | None, deck_name: str, include_subdecks: bool = False) -> list[DeckFieldInfo]:
    """Inspect notes actually inside `deck_name` and rank fields that contain audio first."""
    if col is None or not deck_name:
        return []
    deck_ids = _matching_deck_ids(col, deck_name, include_subdecks)
    if not deck_ids:
        return []

    models_by_id: dict[int, tuple[str, list[str]]] = {}
    try:
        for model in col.models.all():
            mid = model.get("id")
            if mid is not None:
                field_names = [str(f["name"]) for f in model.get("flds", []) if f.get("name")]
                models_by_id[int(mid)] = (str(model.get("name") or ""), field_names)
    except Exception:
        return []

    id_list = ids2str(deck_ids)
    try:
        rows = col.db.all(
            f"select distinct n.id, n.mid, n.flds from cards c "
            f"join notes n on c.nid = n.id "
            f"where c.did in {id_list} or c.odid in {id_list}"
        )
    except Exception:
        return []

    audio_counts: dict[str, int] = defaultdict(int)
    note_types_by_field: dict[str, set[str]] = defaultdict(set)
    seen_models: set[int] = set()

    for _nid, mid, flds in rows:
        info = models_by_id.get(int(mid))
        if info is None:
            continue
        model_name, field_names = info
        if int(mid) not in seen_models:
            seen_models.add(int(mid))
            for fname in field_names:
                note_types_by_field[fname].add(model_name)
                audio_counts.setdefault(fname, 0)
        values = (flds or "").split("\x1f")
        for fname, val in zip(field_names, values):
            if val and SOUND_RE.search(val):
                audio_counts[fname] += 1

    results = [
        DeckFieldInfo(
            name=fname,
            audio_notes=count,
            note_types=tuple(sorted(n for n in note_types_by_field[fname] if n)),
        )
        for fname, count in audio_counts.items()
    ]
    results.sort(key=lambda item: (-item.audio_notes, item.name.casefold()))
    return results


def _start_pending_worker() -> None:
    global _active_batch, _pending_context, _processing_window
    if _active_batch is not None or _pending_context is None:
        return

    col, config = _pending_context
    _pending_context = None
    filenames = _pending_files.copy()
    _pending_files.clear()
    manual_files = _pending_manual_files.copy()
    _pending_manual_files.clear()
    if col is not mw.col or config != get_config():
        if manual_files and col is mw.col:
            showInfo("Settings changed. Please start batch processing again.")
        return
    try:
        store = backup_store_for(col)
    except OSError as exc:
        showWarning(f"Could not read audio backup state:\n{exc}")
        return
    control = BatchControl(len(filenames))
    _active_batch = (col, control)
    progress = None
    if manual_files:
        if _processing_window is not None:
            _processing_window.close()
            _processing_window.deleteLater()
        progress = BatchProgressDialog(mw, control, min(worker_count(config), max(1, len(filenames))))
        _processing_window = progress
        progress.show()

    def task():
        return process_files_worker(filenames, store, config, manual_files, control=control)

    def done(future):
        global _active_batch
        _active_batch = None
        try:
            if mw.col is not col or (progress is not None and progress is not _processing_window):
                if progress is not None:
                    progress.deleteLater()
                return
            result = future.result()
            if progress is not None:
                progress.finish_processing(result)
            elif result["state_error"] or result["errors"]:
                errors = result["errors"][:5]
                if result["state_error"]:
                    errors.insert(0, f'Failed to save processing state: {result["state_error"]}')
                showWarning("Audio loudness normalization encountered errors:\n\n" + "\n".join(errors))
        except Exception as exc:
            if progress is not None:
                progress.finish_processing(error=str(exc))
            elif mw.col is col:
                showWarning(f"Audio loudness normalization failed:\n\n{exc}")
        finally:
            if _pending_context is not None:
                QTimer.singleShot(0, _start_pending_worker)

    # Only the initial scan uses the collection executor. Conversions use the captured media directory.
    mw.taskman.run_in_background(task, done, uses_collection=False)


def stop_processing_on_close(_collection=None) -> None:
    global _pending_context, _processing_window
    _pending_context = None
    _pending_files.clear()
    _pending_manual_files.clear()
    if _active_batch is not None:
        _active_batch[1].cancel.set()
    if _processing_window is not None:
        _processing_window.hide()
        if _processing_window.finished_processing:
            _processing_window.deleteLater()
        _processing_window = None


def show_processing_progress() -> None:
    if _processing_window is None:
        tooltip("No active batch normalization progress to display.")
        return
    _processing_window.showNormal()
    _processing_window.raise_()
    _processing_window.activateWindow()


def enqueue_files(
    col: Collection, filenames: set[str], config: dict, *, manual_notification: bool = False
) -> None:
    global _pending_context
    if col is not mw.col or config != get_config():
        if manual_notification and col is mw.col:
            showInfo("Settings changed. Please start batch processing again.")
        return
    context = (col, config)
    if _pending_context != context:
        _pending_files.clear()
        _pending_manual_files.clear()
        _pending_context = context
    _pending_files.update(filenames)
    if manual_notification:
        _pending_manual_files.update(filenames)
    delay = 0 if manual_notification else max(0, config["delay_ms"])
    QTimer.singleShot(delay, _start_pending_worker)


def schedule_files_from_hook(col: Collection, filenames: set[str], config: dict) -> None:
    active_col = mw.col
    if filenames and active_col is not None and col == active_col:
        mw.taskman.run_on_main(lambda: enqueue_files(active_col, filenames, config))


def on_note_will_be_added(col: Collection, note, _deck_id) -> None:
    config = get_config()
    if col is not mw.col or not config["auto_process_new_audio"] or not processing_config_ready(config):
        return

    def collect():
        return audio_from_note(note, config) if mw.col is col and note.id else set()

    def done(future):
        if mw.col is not col:
            return
        try:
            files = future.result()
        except Exception as exc:
            showWarning(f"Could not read deck for new note:\n\n{exc}")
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


def audio_from_note_rules(note, rules: Iterable[dict], files: set[str]) -> None:
    for rule in rules:
        files.update(audio_from_fields(note, rule["field_names"]))


def audio_from_note(note, config: dict) -> set[str]:
    col = note.col
    matching = []
    rules = config["deck_rules"]
    for card in note.cards():
        rule = rule_for_deck(col.decks.name(card.did), rules)
        if rule is None and card.odid:
            rule = rule_for_deck(col.decks.name(card.odid), rules)
        if rule and rule not in matching:
            matching.append(rule)
    files: set[str] = set()
    audio_from_note_rules(note, matching, files)
    return files


def rules_by_matching_note(col: Collection, rules: dict) -> tuple[dict[int, list[dict]], int]:
    rules_by_id = {}
    for deck in col.decks.all_names_and_ids():
        rule = rule_for_deck(deck.name, rules)
        if rule:
            rules_by_id[deck.id] = rule
    if not rules_by_id:
        return {}, 0

    # Anki stores a filtered card's home deck in odid.
    deck_ids = ids2str(list(rules_by_id))
    cards = col.db.all(f"select nid, did, odid from cards where did in {deck_ids} or odid in {deck_ids}")
    rules_by_note = defaultdict(list)
    for nid, did, odid in cards:
        rule = rules_by_id.get(did) or rules_by_id[odid]
        if rule not in rules_by_note[nid]:
            rules_by_note[nid].append(rule)
    return rules_by_note, len(cards)


def collect_existing_audio(col: Collection, config: dict) -> dict:
    rules_by_note, card_count = rules_by_matching_note(col, config["deck_rules"])
    files: set[str] = set()
    for nid, rules in rules_by_note.items():
        audio_from_note_rules(col.get_note(nid), rules, files)

    return {"cards": card_count, "notes": len(rules_by_note), "files": files}


def pick_audio_samples(
    col: Collection, deck: str, field: str, count: int, previous: set[str], *, include_subdecks: bool = False
) -> list[Path]:
    rules = {deck: {"field_names": [field], "include_subdecks": include_subdecks}}
    rules_by_note, _ = rules_by_matching_note(col, rules)
    notes = list(rules_by_note)
    shuffle(notes)
    media_dir = Path(col.media.dir())
    seen = set()
    picked = []
    fallback = []
    for nid in notes:
        note = col.get_note(nid)
        files = list(audio_from_fields(note, (field,)))
        shuffle(files)
        for name in files:
            if name in seen:
                continue
            seen.add(name)
            path = media_dir / name
            if not path.is_file():
                continue
            if name in previous:
                fallback.append(path)
                continue
            picked.append(path)
            if len(picked) == count:
                return picked
    return picked + fallback[:count - len(picked)]


def process_existing_now() -> None:
    col = mw.col
    if col is None:
        showWarning("No Anki collection is currently open.")
        return
    if _processing_window is not None and not _processing_window.finished_processing:
        show_processing_progress()
        return
    if _pending_manual_files:
        tooltip("Batch normalization is queued and will start after the current run.", period=4000)
        return

    config = get_config()
    if not processing_config_ready(config):
        showWarning("Please configure at least one deck, audio field, and target LUFS in Settings.")
        return
    if not resolve_ffmpeg(config["ffmpeg_path"]):
        showWarning("FFmpeg not found. Install FFmpeg (e.g. `brew install ffmpeg` on macOS) and try again.")
        return

    def success(result: dict) -> None:
        if col is not mw.col:
            return
        if config != get_config():
            showInfo("Settings changed. Please start batch processing again.")
            return
        files = result["files"]
        if not files:
            showInfo(
                f'Scanned {result["cards"]} cards ({result["notes"]} notes).\n'
                "No audio files found in the selected fields."
            )
            return
        if not askUser(
            f"Found {len(files):,} audio files in the configured fields.\n"
            "Already-normalized files with matching settings will be skipped automatically.\n\n"
            "Start batch normalization?",
            parent=mw,
            defaultno=True,
            title="Normalize Existing Audio",
        ):
            return
        if _active_batch is not None:
            tooltip("Batch normalization is queued and will start after the current run.", period=4000)
        enqueue_files(col, files, config, manual_notification=True)

    QueryOp(
        parent=mw, op=lambda col: collect_existing_audio(col, config), success=success
    ).with_progress("Scanning configured decks…").run_in_background()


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


class HintLabel(QLabel):
    """Word-wrapped label that keeps its minimum height aligned with QFormLayout width."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(0)
        qconnect(self._relayout_timer.timeout, self._relayout_ancestors)

    def _relayout_ancestors(self) -> None:
        widget = self.parentWidget()
        while widget is not None:
            layout = widget.layout()
            if layout is not None:
                layout.invalidate()
                layout.activate()
            if widget.isWindow():
                break
            widget = widget.parentWidget()

    def _sync_minimum_height(self) -> None:
        width = self.width()
        if width <= 0:
            return
        needed = self.heightForWidth(width) if self.text() else 0
        if needed >= 0 and self.minimumHeight() != needed:
            self.setMinimumHeight(needed)
            self.updateGeometry()
            # Qt's QFormLayout caches row heights during resize; schedule a pass after resizeEvent.
            self._relayout_timer.start()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_minimum_height()

    def setText(self, text: str) -> None:
        super().setText(text)
        self._sync_minimum_height()


class FieldPickerDialog(QDialog):
    """Deck-aware field picker that surfaces only fields actually containing audio by default."""

    def __init__(
        self,
        deck_name: str,
        field_infos: list[DeckFieldInfo],
        selected: list[str],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Select Audio Fields — {deck_name}")
        self.resize(460, 360)
        self._field_infos = field_infos
        self._checked: set[str] = set(selected)

        layout = QVBoxLayout(self)
        audio_only = [info for info in field_infos if info.audio_notes > 0]
        if audio_only:
            subtitle = f"Found {len(audio_only)} field(s) with audio in \"{deck_name}\":"
        else:
            subtitle = f"No audio files detected yet in \"{deck_name}\". Showing all fields in this deck:"
        intro = QLabel(subtitle)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.list_widget = QListWidget()
        self.list_widget.setAccessibleName("Target audio fields")
        qconnect(self.list_widget.itemChanged, self._on_item_changed)
        layout.addWidget(self.list_widget, 1)

        self.show_all_checkbox = QCheckBox("Show fields without audio in this deck")
        self.show_all_checkbox.setChecked(not audio_only)
        self.show_all_checkbox.setVisible(bool(audio_only) and len(audio_only) < len(field_infos))
        qconnect(self.show_all_checkbox.toggled, lambda _checked: self._populate())
        layout.addWidget(self.show_all_checkbox)

        footer = QHBoxLayout()
        if audio_only:
            select_all_btn = QPushButton("Select All Audio Fields")
            select_all_btn.setAutoDefault(False)
            qconnect(select_all_btn.clicked, self._select_all_audio)
            footer.addWidget(select_all_btn)
        footer.addStretch()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        qconnect(buttons.accepted, self.accept)
        qconnect(buttons.rejected, self.reject)
        footer.addWidget(buttons)
        layout.addLayout(footer)

        self._populate()

    def _populate(self) -> None:
        show_all = self.show_all_checkbox.isChecked()
        known_names = {info.name for info in self._field_infos}
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            for info in self._field_infos:
                if not show_all and info.audio_notes == 0 and info.name not in self._checked:
                    continue
                if info.audio_notes > 0:
                    note_word = "note" if info.audio_notes == 1 else "notes"
                    meta = f"{info.audio_notes:,} {note_word} with audio"
                else:
                    meta = "no audio yet"
                if info.note_types:
                    types_str = ", ".join(info.note_types[:2])
                    if len(info.note_types) > 2:
                        types_str += ", …"
                    label = f"{info.name}   ({meta} · {types_str})"
                else:
                    label = f"{info.name}   ({meta})"
                item = QListWidgetItem(label, self.list_widget)
                item.setData(Qt.ItemDataRole.UserRole, info.name)
                item.setCheckState(
                    Qt.CheckState.Checked if info.name in self._checked else Qt.CheckState.Unchecked
                )
            # Preserve any previously saved field not currently found in this deck.
            for extra in sorted(self._checked - known_names, key=str.casefold):
                item = QListWidgetItem(f"{extra}   (saved)", self.list_widget)
                item.setData(Qt.ItemDataRole.UserRole, extra)
                item.setCheckState(Qt.CheckState.Checked)

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        name = item.data(Qt.ItemDataRole.UserRole)
        if not name:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._checked.add(name)
        else:
            self._checked.discard(name)

    def _select_all_audio(self) -> None:
        for info in self._field_infos:
            if info.audio_notes > 0:
                self._checked.add(info.name)
        self._populate()

    def selected_fields(self) -> list[str]:
        order = {info.name: idx for idx, info in enumerate(self._field_infos)}
        return sorted(self._checked, key=lambda name: (order.get(name, 10**9), name.casefold()))


@dataclass(frozen=True)
class PreviewSample:
    name: str
    snapshot: Path
    from_backup: bool


@dataclass(frozen=True)
class PreviewResult:
    settings: dict
    path: Path
    actual: float
    target: float


class AudioPreview(QWidget):
    def __init__(self, settings: SettingsDialog):
        super().__init__(settings)
        self.settings = settings
        self._collection = mw.col
        self._temp = None
        self._samples: list[PreviewSample] = []
        self._rendered: dict[Path, PreviewResult] = {}
        self._original_levels: dict[tuple[Path, str, bool], float | None] = {}
        self._busy = False
        self._closed = False
        self._legacy_playing = False

        layout = QVBoxLayout(self)
        intro = QLabel("Sample clips from a deck and compare original vs. normalized playback using your target loudness.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.target_summary = QLabel()
        layout.addWidget(self.target_summary)

        panel = QGroupBox("Sample Clips")
        panel_layout = QVBoxLayout(panel)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        panel_layout.addLayout(form)

        self.deck_choice = QComboBox()
        self.deck_choice.setPlaceholderText("Select deck")
        self.deck_choice.addItems(self.settings._deck_names)
        self.deck_choice.setCurrentIndex(-1)

        self.field_choice = QComboBox()
        self.field_choice.setPlaceholderText("Select audio field")
        for name, combo in (("Deck", self.deck_choice), ("Audio field", self.field_choice)):
            combo.setAccessibleName(name)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(14)
            form.addRow(name, combo)

        sample_row = QHBoxLayout()
        self.sample_count = QSpinBox()
        self.sample_count.setAccessibleName("Sample count")
        self.sample_count.setRange(1, 30)
        self.sample_count.setValue(3)
        sample_row.addWidget(self.sample_count)
        self.sample_button = QPushButton("Sample Clips")
        self.sample_button.setAutoDefault(False)
        qconnect(self.sample_button.clicked, self._pick_samples)
        sample_row.addWidget(self.sample_button)
        sample_row.addStretch()
        form.addRow("Samples", sample_row)

        self.results_label = QLabel("Samples")
        panel_layout.addWidget(self.results_label)
        self.sample_list = QListWidget()
        self.sample_list.setAccessibleName("Sampled audio clips")
        panel_layout.addWidget(self.sample_list, 1)
        self.sample_label = QLabel("Not sampled yet." if self._collection is not None else "Please open an Anki collection.")
        self.sample_label.setTextFormat(Qt.TextFormat.PlainText)
        panel_layout.addWidget(self.sample_label)
        layout.addWidget(panel, 1)

        playback = QHBoxLayout()
        self.original_button = QPushButton("Play Original")
        self.processed_button = QPushButton("Play Normalized")
        self.stop_button = QPushButton("Stop")
        for button in (self.original_button, self.processed_button, self.stop_button):
            button.setAutoDefault(False)
            playback.addWidget(button)
        playback.addStretch()
        qconnect(self.original_button.clicked, self._play_original)
        qconnect(self.processed_button.clicked, self._play_processed)
        qconnect(self.stop_button.clicked, self._stop)
        layout.addLayout(playback)

        self.original_level = QLabel("Original: —")
        layout.addWidget(self.original_level)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        qconnect(self.deck_choice.currentTextChanged, self._change_deck)
        qconnect(self.field_choice.currentTextChanged, lambda _field: self._clear_samples())
        qconnect(self.sample_list.currentRowChanged, lambda _row: self._change_sample())
        qconnect(self.settings.lufs_edit.textChanged, lambda _text: self._update_target_summary())
        self._update_target_summary()
        self._update_buttons()

    def _update_target_summary(self) -> None:
        raw = self.settings.lufs_edit.text().strip()
        try:
            lufs = float(raw)
            lufs_text = f"{lufs:.1f} LUFS" if -70.0 <= lufs <= -5.0 else "invalid"
        except ValueError:
            lufs_text = "not set"
        cfg = self.settings._config
        dual = "on" if cfg["dual_mono"] else "off"
        self.target_summary.setText(
            f"Active target: {lufs_text}  (Optimal defaults: True Peak {cfg['true_peak']:.1f} dBTP · "
            f"LRA {cfg['target_lra']:.1f} LU · Dual Mono {dual})"
        )
        self.refresh_result()

    def _current_rules(self) -> dict:
        try:
            return self.settings._read_deck_rules()
        except ValueError:
            return self.settings._config["deck_rules"]

    def _change_deck(self, deck: str) -> None:
        rule = rule_for_deck(deck, self._current_rules()) or {}
        preferred = rule.get("field_names", [])
        include_subdecks = bool(rule.get("include_subdecks", False))
        discovered = self.settings._deck_fields(deck, include_subdecks)
        audio_fields = [info.name for info in discovered if info.audio_notes > 0]
        if not audio_fields:
            audio_fields = [info.name for info in discovered]
        choices = list(dict.fromkeys([*preferred, *audio_fields]))
        with QSignalBlocker(self.field_choice):
            self.field_choice.clear()
            if deck and choices:
                self.field_choice.addItems(choices)
                self.field_choice.setCurrentIndex(0)
        self._clear_samples()

    def _selected_sample(self) -> PreviewSample | None:
        row = self.sample_list.currentRow()
        return self._samples[row] if 0 <= row < len(self._samples) else None

    def _change_sample(self) -> None:
        self._stop()
        sample = self._selected_sample()
        self.status.clear()
        if sample is not None:
            self.sample_label.setText("Source: Original backup" if sample.from_backup else "Source: Current media file")
            self.refresh_result()
        else:
            self.sample_label.setText("Not sampled yet." if self._collection is not None else "Please open an Anki collection.")
        self._update_buttons()
        self._update_original_level()

    def _update_buttons(self) -> None:
        available = self._collection is not None and self._collection is mw.col and not self._busy
        self.deck_choice.setEnabled(available)
        self.field_choice.setEnabled(available and bool(self.deck_choice.currentText()))
        self.sample_count.setEnabled(available)
        self.sample_button.setEnabled(available and bool(self.deck_choice.currentText() and self.field_choice.currentText()))
        self.sample_list.setEnabled(available)
        has_sample = self._selected_sample() is not None
        for button in (self.original_button, self.processed_button):
            button.setEnabled(available and has_sample)
        self.stop_button.setEnabled(has_sample)

    def _run_preview_task(self, task, success, message: str | None, *, uses_collection: bool) -> None:
        self._busy = True
        self._update_buttons()
        if message is not None:
            self.status.setText(message)

        def finished(future):
            self._busy = False
            if self._closed:
                self._clean_temp()
                return
            self._update_buttons()
            if self._collection is not mw.col:
                self.status.setText("Anki collection changed. Please reopen Settings.")
                return
            try:
                success(future.result())
            except Exception as exc:
                self.status.setText(f"Preview failed:\n{exc}")
            else:
                self._update_original_level()

        mw.taskman.run_in_background(task, finished, uses_collection=uses_collection)

    @staticmethod
    def _temporary_file(directory: str, suffix: str) -> Path:
        with tempfile.NamedTemporaryFile(dir=directory, suffix=suffix, delete=False) as temporary:
            return Path(temporary.name)

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _clear_samples(self) -> None:
        self.sample_list.setCurrentRow(-1)
        for sample in self._samples:
            self._discard(sample.snapshot)
        for result in self._rendered.values():
            self._discard(result.path)
        self._samples.clear()
        self._rendered.clear()
        self._original_levels.clear()
        self.sample_list.clear()
        self.results_label.setText("Samples")
        self.status.clear()
        self._update_buttons()

    def _pick_samples(self) -> None:
        try:
            if self._temp is None:
                self._temp = tempfile.TemporaryDirectory(prefix="sentenceaudio-preview-", ignore_cleanup_errors=True)
        except OSError as exc:
            self.status.setText(str(exc))
            return

        self._stop()
        deck = self.deck_choice.currentText()
        field = self.field_choice.currentText()
        rule = rule_for_deck(deck, self._current_rules()) or {}
        include_subdecks = bool(rule.get("include_subdecks", False))
        count = self.sample_count.value()
        previous = {sample.name for sample in self._samples}
        directory = self._temp.name
        col = self._collection
        store = self.settings.backups.store

        def task():
            samples = []
            try:
                for media in pick_audio_samples(col, deck, field, count, previous, include_subdecks=include_subdecks):
                    backup = store.original(media.name) if store is not None else None
                    snapshot = self._temporary_file(directory, media.suffix)
                    samples.append(PreviewSample(media.name, snapshot, backup is not None))
                    shutil.copyfile(backup or media, snapshot)
            except OSError:
                for sample in samples:
                    self._discard(sample.snapshot)
                raise
            return samples

        def success(result):
            self._clear_samples()
            self.results_label.setText(f"Samples ({len(result)} / {count})")
            if result:
                self._samples = result
                self.sample_list.addItems([sample.name for sample in result])
                self.sample_list.setCurrentRow(0)
            else:
                self.status.setText("No playable audio files found in the selected deck and field.")
            self._update_buttons()

        self._run_preview_task(task, success, "Sampling clips…", uses_collection=True)

    def _play_original(self) -> None:
        sample = self._selected_sample()
        if sample is not None:
            self._play(sample.snapshot)

    def _play_processed(self) -> None:
        sample = self._selected_sample()
        if sample is None or self._busy:
            return
        try:
            config = self.settings._audio_settings()
            ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
            if not ffmpeg:
                raise ValueError("FFmpeg not found. Install FFmpeg (e.g. `brew install ffmpeg` on macOS).")
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        source = sample.snapshot
        rendered = self._rendered.get(source)
        if rendered is not None and config == rendered.settings:
            self.refresh_result(play=True)
            return

        self._stop()

        def task():
            output = self._temporary_file(str(source.parent), source.suffix)
            try:
                actual = normalize_audio(ffmpeg, source, output, config)
                return PreviewResult(config, output, actual, config["target_lufs"])
            except Exception:
                self._discard(output)
                raise

        def success(result):
            if rendered is not None:
                self._discard(rendered.path)
            self._rendered[source] = result
            self.refresh_result(play=True)

        self._run_preview_task(task, success, "Normalizing preview clip…", uses_collection=False)

    def refresh_result(self, *, play: bool = False) -> None:
        sample = self._selected_sample()
        if self._busy or sample is None:
            return
        rendered = self._rendered.get(sample.snapshot)
        if rendered is None:
            return
        try:
            current = self.settings._audio_settings()
        except ValueError:
            current = None
        if current != rendered.settings:
            self.status.setText("Target loudness changed. Click \"Play Normalized\" to re-render.")
            return
        self.status.setText(f"Normalized: {rendered.actual:.1f} LUFS (target {rendered.target:.1f} LUFS)")
        if play and self.isVisible():
            self._play(rendered.path)

    def _update_original_level(self) -> None:
        sample = self._selected_sample()
        if sample is None:
            self.original_level.setText("Original: —")
            return
        if self._busy or self._closed or not self.isVisible():
            return
        cfg = self.settings._config
        ffmpeg = resolve_ffmpeg(cfg["ffmpeg_path"])
        if not ffmpeg:
            self.original_level.setText("Original: FFmpeg not found")
            return
        dual_mono = cfg["dual_mono"]
        key = sample.snapshot, ffmpeg, dual_mono
        if key in self._original_levels:
            level = self._original_levels[key]
            text = f"{level:.1f} LUFS" if level is not None else "unmeasurable"
            self.original_level.setText(f"Original: {text}")
            return

        self.original_level.setText("Original: measuring…")
        config = {
            "target_lufs": -18.0,
            "true_peak": cfg["true_peak"],
            "target_lra": cfg["target_lra"],
            "dual_mono": dual_mono,
        }

        def success(level):
            self._original_levels[key] = level

        self._run_preview_task(lambda: probe_loudness(ffmpeg, sample.snapshot, config), success, None, uses_collection=False)

    def _play(self, path: Path) -> None:
        try:
            av_player.stop_and_clear_queue()
            play_with_caller = getattr(av_player, "play_file_with_caller", None)
            if play_with_caller is not None:
                play_with_caller(str(path), self)
            else:
                av_player.play_file(str(path))
                self._legacy_playing = True
        except Exception as exc:
            self.status.setText(f"Playback failed:\n{exc}")

    def _stop(self) -> None:
        try:
            stop_for_caller = getattr(av_player, "stop_and_clear_queue_if_caller", None)
            if stop_for_caller is not None:
                stop_for_caller(self)
            elif self._legacy_playing:
                av_player.stop_and_clear_queue()
                self._legacy_playing = False
        except Exception:
            pass

    def tab_changed(self) -> None:
        if self.isVisible():
            self._update_target_summary()
            self._update_original_level()
        else:
            self._stop()

    def select_default_deck(self) -> None:
        for deck, rule in self.settings._config["deck_rules"].items():
            if self.deck_choice.findText(deck) >= 0:
                self.deck_choice.setCurrentText(deck)
                if rule["field_names"] and self.field_choice.findText(rule["field_names"][0]) >= 0:
                    self.field_choice.setCurrentText(rule["field_names"][0])
                break

    def _clean_temp(self) -> None:
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None

    def finish(self) -> None:
        self._closed = True
        self._stop()
        if not self._busy:
            self._clean_temp()


class BackupPage(QWidget):
    def __init__(self, settings: SettingsDialog):
        super().__init__(settings)
        self.settings = settings
        self._collection = mw.col
        self.store = backup_store_for(self._collection) if self._collection is not None else None
        self._closed = False
        self._restoring = False
        self._overview_request = 0

        layout = QVBoxLayout(self)

        overview = QGroupBox("Backup Overview")
        summary = QVBoxLayout(overview)
        metrics = QHBoxLayout()
        summary.addLayout(metrics)
        self.count, self.size, self.enabled_status = (
            self._add_metric(metrics, title) for title in ("Backed-up Files", "Disk Usage", "Status")
        )
        actions = QHBoxLayout()
        self.enabled = QCheckBox("Keep original audio backups (recommended)")
        qconnect(self.enabled.toggled, lambda enabled: self.enabled_status.setText("Enabled" if enabled else "Disabled"))
        actions.addWidget(self.enabled)
        actions.addStretch()
        self.open_folder = QPushButton("Open Folder")
        self.open_profile_backups = QPushButton("Open Profile Backups")
        self.link_legacy = QPushButton("Link Legacy Backups")
        qconnect(self.open_folder.clicked, lambda: self._open_directory(self.store.backup_dir))
        qconnect(self.open_profile_backups.clicked, lambda: self._open_directory(self.store.profile_backup_dir))
        qconnect(self.link_legacy.clicked, self._associate_legacy)
        for button in (self.open_folder, self.open_profile_backups, self.link_legacy):
            button.setAutoDefault(False)
            button.setEnabled(self.store is not None)
            actions.addWidget(button)
        self.open_profile_backups.hide()
        self.link_legacy.hide()
        summary.addLayout(actions)
        layout.addWidget(overview)

        restore = QGroupBox("Restore Originals")
        self.restore_options = QVBoxLayout(restore)
        hint = QLabel("Restored files are locked against automatic normalization, and can still be normalized manually.")
        hint.setWordWrap(True)
        self.restore_options.addWidget(hint)
        self.selected_scope = QRadioButton("Selected deck and field")
        self.configured_scope = QRadioButton("All configured decks and fields")
        self.profile_scope = QRadioButton("All backups in this profile")
        for option in (self.selected_scope, self.configured_scope, self.profile_scope):
            self.restore_options.addWidget(option)
        self.selected_scope.setChecked(True)

        self.scope_fields = QWidget()
        scope_layout = QVBoxLayout(self.scope_fields)
        scope_layout.setContentsMargins(0, 0, 0, 0)
        selectors = QHBoxLayout()
        scope_layout.addLayout(selectors)
        self.deck_choice = QComboBox()
        self.deck_choice.setPlaceholderText("Select deck")
        self.deck_choice.addItems(settings._deck_names)
        self.deck_choice.setCurrentIndex(-1)
        self.field_choice = QComboBox()
        self.field_choice.setPlaceholderText("Select audio field")
        for title, combo in (("Deck", self.deck_choice), ("Audio field", self.field_choice)):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)
            column = QVBoxLayout()
            label = QLabel(title)
            label.setBuddy(combo)
            column.addWidget(label)
            column.addWidget(combo)
            selectors.addLayout(column, 1)
        self.include_subdecks = QCheckBox("Include subdecks")
        scope_layout.addWidget(self.include_subdecks)
        qconnect(self.selected_scope.toggled, self.scope_fields.setEnabled)
        qconnect(self.deck_choice.currentTextChanged, self._refresh_fields_for_deck)
        qconnect(self.include_subdecks.toggled, lambda _checked: self._refresh_fields_for_deck(self.deck_choice.currentText()))
        self.restore_options.addWidget(self.scope_fields)

        self.restore_button = QPushButton("Restore Originals…")
        self.restore_button.setAutoDefault(False)
        self.restore_button.setEnabled(self.store is not None)
        qconnect(self.restore_button.clicked, self._start_restore)
        self.restore_options.addWidget(self.restore_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.restore_options.addWidget(self.status)
        layout.addWidget(restore)
        layout.addStretch()

    @staticmethod
    def _add_metric(row: QHBoxLayout, title: str) -> QLabel:
        column = QVBoxLayout()
        column.setSpacing(4)
        column.addWidget(QLabel(title))
        value = QLabel("—")
        font = value.font()
        font.setBold(True)
        value.setFont(font)
        column.addWidget(value)
        row.addLayout(column, 1)
        return value

    def _refresh_fields_for_deck(self, deck: str) -> None:
        current = self.field_choice.currentText()
        discovered = self.settings._deck_fields(deck, self.include_subdecks.isChecked())
        audio_fields = [info.name for info in discovered if info.audio_notes > 0]
        if not audio_fields:
            audio_fields = [info.name for info in discovered]
        rule = rule_for_deck(deck, self.settings._config["deck_rules"]) or {}
        choices = list(dict.fromkeys([*rule.get("field_names", []), *audio_fields]))
        with QSignalBlocker(self.field_choice):
            self.field_choice.clear()
            if deck and choices:
                self.field_choice.addItems(choices)
                idx = self.field_choice.findText(current)
                self.field_choice.setCurrentIndex(idx if idx >= 0 else 0)

    def select_default_scope(self) -> None:
        for deck, rule in self.settings._config["deck_rules"].items():
            if self.deck_choice.findText(deck) >= 0 and rule["field_names"]:
                self.include_subdecks.setChecked(rule["include_subdecks"])
                self.deck_choice.setCurrentText(deck)
                self._refresh_fields_for_deck(deck)
                idx = self.field_choice.findText(rule["field_names"][0])
                if idx >= 0:
                    self.field_choice.setCurrentIndex(idx)
                break

    def refresh(self) -> None:
        if self.store is None or self._closed:
            return
        self._overview_request += 1
        request = self._overview_request
        store = self.store
        self.enabled_status.setText("Enabled" if self.enabled.isChecked() else "Disabled")

        def task():
            files = store.inventory()
            size = sum(path.stat().st_size for path in files.values())
            extra_directory = store.owns_legacy() and store.profile_backup_dir.is_dir()
            return len(files), size, extra_directory, store.has_unassigned_legacy()

        def finished(future):
            if self._closed or request != self._overview_request:
                return
            try:
                count, size, extra_directory, unassigned = future.result()
            except OSError as exc:
                self.status.setText(f"Could not read backup overview:\n{exc}")
                return
            self.count.setText(f"{count:,} files")
            if size >= 1_000_000_000:
                self.size.setText(f"{size / 1_000_000_000:.2f} GB")
            elif size >= 1_000_000:
                self.size.setText(f"{size / 1_000_000:.2f} MB")
            elif size >= 1_000:
                self.size.setText(f"{size / 1_000:.1f} KB")
            else:
                self.size.setText(f"{size} B")
            self.open_profile_backups.setVisible(extra_directory)
            self.link_legacy.setVisible(unassigned)

        mw.taskman.run_in_background(task, finished, uses_collection=False)

    def _open_directory(self, directory: Path) -> None:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            showWarning(str(exc), parent=self)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _associate_legacy(self) -> None:
        profile = getattr(mw.pm, "name", None) or "current profile"
        if not askUser(
            f"Legacy backups do not record their profile. Confirm these backups belong to \"{profile}\" before linking.",
            parent=self, defaultno=True, title="Link Legacy Backups",
        ):
            return
        try:
            if not self.store.associate_legacy():
                raise OSError("Legacy backups are already linked to another profile.")
        except OSError as exc:
            showWarning(str(exc), parent=self)
            return
        self.refresh()

    def _start_restore(self) -> None:
        store, col = self.store, self._collection
        if store is None or col is not mw.col or self._restoring:
            return
        if self.selected_scope.isChecked():
            deck, field = self.deck_choice.currentText(), self.field_choice.currentText()
            if not (deck and field):
                self.status.setText("Please select a deck and audio field to restore.")
                return
            rules = {deck: {"field_names": [field], "include_subdecks": self.include_subdecks.isChecked()}}
            scope = f"{deck} / {field}"
        elif self.configured_scope.isChecked():
            try:
                rules = self.settings._read_deck_rules()
            except ValueError as exc:
                self.status.setText(str(exc))
                return
            scope = self.configured_scope.text()
        else:
            rules = None
            scope = self.profile_scope.text()

        self._restoring = True
        self.restore_button.setEnabled(False)
        self.status.setText("Scanning backups to restore…")

        def find():
            backups = store.inventory()
            if rules is None:
                return set(backups), 0
            rules_by_note, _ = rules_by_matching_note(col, rules)
            files: set[str] = set()
            for nid, note_rules in rules_by_note.items():
                audio_from_note_rules(col.get_note(nid), note_rules, files)
            names = {os.path.normcase(name): name for name in backups}
            matched = {names[os.path.normcase(name)] for name in files if os.path.normcase(name) in names}
            return matched, len(files) - len(matched)

        def found(future):
            if self._closed or col is not mw.col:
                self._restore_finished("")
                return
            try:
                matched, missing = future.result()
            except Exception as exc:
                self._restore_finished(f"Scan failed:\n{exc}")
                return
            if not matched:
                self._restore_finished("No matching original backups found in this scope.")
                return
            prompt = (
                f"Restore {len(matched):,} original audio file(s) ({scope})?\n\n"
                "Restored files will overwrite the normalized copies in Anki's media folder "
                "and be locked against automatic processing."
            )
            if missing:
                prompt += f"\n\n{missing:,} referenced file(s) have no backup and will be left unchanged."
            if not askUser(prompt, parent=self, defaultno=True, title="Restore Originals"):
                self._restore_finished("Restore cancelled.")
                return
            self.status.setText(f"Restoring {len(matched):,} original file(s)…")
            mw.taskman.run_in_background(lambda: store.restore(matched), restored, uses_collection=False)

        def restored(future):
            try:
                count, errors = future.result()
                message = f"Restored {count:,} original audio file(s)."
                if errors:
                    message += f"\n\nFailed ({len(errors)}):\n" + "\n".join(errors[:8])
            except Exception as exc:
                message = f"Restore failed:\n{exc}"
            if not self._closed:
                self._restore_finished(message.splitlines()[0])
                self.refresh()
            if col is mw.col:
                showInfo(message, parent=mw)

        mw.taskman.run_in_background(find, found)

    def _restore_finished(self, message: str) -> None:
        self._restoring = False
        self.restore_button.setEnabled(self._collection is mw.col)
        self.status.setText(message)

    def finish(self) -> None:
        self._closed = True


class SettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent or mw)
        self.setWindowTitle("Audio Loudness Normalizer")
        self.setMinimumWidth(680)
        self.resize(780, 520)
        self._config = get_config()
        self._deck_names = all_deck_names()
        self._deck_field_cache: dict[tuple[str, bool], list[DeckFieldInfo]] = {}
        self._build_ui()
        self._load_values()
        self.preview.select_default_deck()
        self.backups.select_default_scope()

    def _deck_fields(self, deck_name: str, include_subdecks: bool) -> list[DeckFieldInfo]:
        key = (deck_name, include_subdecks)
        if key not in self._deck_field_cache:
            self._deck_field_cache[key] = discover_deck_fields(mw.col, deck_name, include_subdecks)
        return self._deck_field_cache[key]

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        self.tabs.addTab(self._general_page(), "Settings")
        self.preview = AudioPreview(self)
        self.tabs.addTab(self.preview, "Preview")
        self.backups = BackupPage(self)
        self.tabs.addTab(self.backups, "Backups")
        qconnect(self.tabs.currentChanged, lambda _index: self._tab_changed())
        qconnect(self.finished, lambda _result: self.preview.finish())
        qconnect(self.finished, lambda _result: self.backups.finish())

        buttons = QHBoxLayout()
        buttons.addStretch()
        self.save_button = QPushButton("Save")
        self.save_reprocess_button = QPushButton("Save && Normalize Existing")
        self.apply_button = QPushButton("Apply")
        self.cancel_button = QPushButton("Cancel")
        for button in (self.save_button, self.save_reprocess_button, self.apply_button, self.cancel_button):
            button.setAutoDefault(button is self.save_button)
            buttons.addWidget(button)
        self.save_button.setDefault(True)
        self.apply_button.setToolTip("Save current settings without closing this window.")
        self.save_reprocess_button.setToolTip("Save settings and scan configured decks to normalize existing audio.")
        qconnect(self.save_button.clicked, self._save_only)
        qconnect(self.apply_button.clicked, self._save_config)
        qconnect(self.save_reprocess_button.clicked, self._save_and_process)
        qconnect(self.cancel_button.clicked, self.reject)
        outer.addLayout(buttons)

    def _tab_changed(self) -> None:
        self.preview.tab_changed()
        if self.tabs.currentWidget() is self.backups:
            self.backups.refresh()

    def _general_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        intro = QLabel("Select decks and audio fields to normalize to one consistent loudness. Field picker automatically filters to audio fields in each deck.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.rules_table = QTableWidget(0, 4)
        self.rules_table.setHorizontalHeaderLabels(["Deck", "Audio Fields", "Subdecks", ""])
        self.rules_table.verticalHeader().hide()
        self.rules_table.verticalHeader().setDefaultSectionSize(34)
        self.rules_table.setMinimumHeight(170)
        header = self.rules_table.horizontalHeader()
        for column in (0, 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        for column in (2, 3):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.rules_table, 1)

        add_deck = QPushButton("Add Deck")
        add_deck.setAutoDefault(False)
        qconnect(add_deck.clicked, lambda: self._add_deck_row())
        layout.addWidget(add_deck, alignment=Qt.AlignmentFlag.AlignLeft)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        layout.addLayout(form)

        self.lufs_edit = QLineEdit()
        self.lufs_edit.setPlaceholderText("e.g. -17")
        lufs_container = QWidget()
        lufs_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        lufs_box = QVBoxLayout(lufs_container)
        lufs_box.setContentsMargins(0, 0, 0, 0)
        lufs_box.setSpacing(4)
        lufs_box.addWidget(self.lufs_edit)
        lufs_box.addWidget(HintLabel(
            "Target loudness for all selected audio fields (higher is louder, e.g. -16 is louder than -20). "
            "Optimal True Peak (-1.5 dBTP), LRA (7.0 LU), Dual Mono, and parallel workers are applied automatically."
        ))
        form.addRow("Target Loudness (LUFS)", lufs_container)

        self.auto_process = QCheckBox("Automatically normalize newly added or updated audio")
        form.addRow("", self.auto_process)

        if not resolve_ffmpeg(self._config["ffmpeg_path"]):
            warning = HintLabel("FFmpeg not found. Install FFmpeg (e.g. `brew install ffmpeg` on macOS) before normalizing.")
            warning.setStyleSheet("color: #c0392b;")
            form.addRow("", warning)

        return page

    def _add_deck_row(self, deck: str = "", rule: dict | None = None) -> None:
        rule = rule or {}
        row = self.rules_table.rowCount()
        self.rules_table.insertRow(row)

        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        combo.addItem("")
        combo.addItems(self._deck_names)
        combo.setCurrentText(deck)
        combo.lineEdit().setPlaceholderText("Select deck")
        combo.setAccessibleName("Deck")
        self.rules_table.setCellWidget(row, 0, combo)

        fields = QPushButton()
        fields.setAutoDefault(False)
        fields.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        fields.setAccessibleName("Select audio fields")
        self._set_fields(fields, rule.get("field_names", []))
        self.rules_table.setCellWidget(row, 1, fields)

        subdecks = QTableWidgetItem()
        subdecks.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
        subdecks.setCheckState(Qt.CheckState.Checked if rule.get("include_subdecks") else Qt.CheckState.Unchecked)
        self.rules_table.setItem(row, 2, subdecks)

        qconnect(fields.clicked, lambda: self._choose_fields(combo, fields, subdecks))

        remove = QPushButton("Remove")
        remove.setAutoDefault(False)
        qconnect(remove.clicked, lambda: self.rules_table.removeRow(self.rules_table.row(subdecks)))
        self.rules_table.setCellWidget(row, 3, remove)

    @staticmethod
    def _set_fields(button: QPushButton, field_names: list[str]) -> None:
        summary = ", ".join(field_names)
        button.setProperty("field_names", field_names)
        button.setText(summary.replace("&", "&&") or "Select audio fields…")
        button.setToolTip(summary)
        button.setAccessibleDescription(summary)

    def _resolve_deck_name(self, raw: str) -> str | None:
        deck_names = {deck.casefold(): deck for deck in self._deck_names}
        return deck_names.get(raw.strip().casefold())

    def _choose_fields(self, deck_combo: QComboBox, button: QPushButton, subdecks_item: QTableWidgetItem) -> None:
        deck = self._resolve_deck_name(deck_combo.currentText())
        if not deck:
            showWarning("Please select a valid deck first so its audio fields can be detected.", parent=self)
            return
        include_subdecks = subdecks_item.checkState() == Qt.CheckState.Checked
        field_infos = self._deck_fields(deck, include_subdecks)
        selected = list(button.property("field_names") or [])
        dialog = FieldPickerDialog(deck, field_infos, selected, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._set_fields(button, dialog.selected_fields())
        dialog.deleteLater()

    def _load_values(self) -> None:
        for deck, rule in self._config["deck_rules"].items():
            self._add_deck_row(deck, rule)
        if not self.rules_table.rowCount():
            self._add_deck_row()
        if self._config["target_lufs"] is None:
            self.lufs_edit.setText("")
        else:
            self.lufs_edit.setText(str(self._config["target_lufs"]))
        self.auto_process.setChecked(self._config["auto_process_new_audio"])
        self.backups.enabled.setChecked(self._config["backup_originals"])

    def _read_deck_rules(self) -> dict:
        rules = {}
        for row in range(self.rules_table.rowCount()):
            deck_text = self.rules_table.cellWidget(row, 0).currentText().strip()
            field_names = list(self.rules_table.cellWidget(row, 1).property("field_names") or [])
            if not (deck_text or field_names):
                continue
            deck = self._resolve_deck_name(deck_text)
            if not deck or not field_names:
                raise ValueError(f"Row {row + 1}: please select a valid deck and at least one audio field.")
            if deck in rules:
                raise ValueError(f"Duplicate deck configured: {deck}")
            rules[deck] = {
                "field_names": field_names,
                "include_subdecks": self.rules_table.item(row, 2).checkState() == Qt.CheckState.Checked,
            }
        if not rules:
            raise ValueError("Please configure at least one deck and its audio fields.")
        return rules

    def _audio_settings(self) -> dict:
        try:
            target_lufs = float(self.lufs_edit.text().strip())
        except ValueError:
            raise ValueError("Please enter a target loudness between -70 and -5 LUFS.") from None
        if not -70.0 <= target_lufs <= -5.0:
            raise ValueError("Please enter a target loudness between -70 and -5 LUFS.")
        return {
            "target_lufs": target_lufs,
            "true_peak": self._config["true_peak"],
            "target_lra": self._config["target_lra"],
            "dual_mono": self._config["dual_mono"],
            "ffmpeg_path": self._config["ffmpeg_path"],
        }

    def _save_config(self) -> bool:
        try:
            rules = self._read_deck_rules()
            audio_settings = self._audio_settings()
        except ValueError as exc:
            self.tabs.setCurrentIndex(0)
            showWarning(str(exc), parent=self)
            return False
        config = {
            **self._config,
            **audio_settings,
            "deck_rules": rules,
            "auto_process_new_audio": self.auto_process.isChecked(),
            "backup_originals": self.backups.enabled.isChecked(),
        }
        write_config(config)
        self._config = config
        count = len(config["deck_rules"])
        tooltip(f'Saved settings for {count} {"deck" if count == 1 else "decks"}.', period=2500)
        return True

    def _save_only(self) -> None:
        if self._save_config():
            self.accept()

    def _save_and_process(self) -> None:
        if self._save_config():
            self.accept()
            QTimer.singleShot(0, process_existing_now)


def open_settings_dialog() -> None:
    global _settings_dialog
    dialog = SettingsDialog(mw)
    _settings_dialog = dialog
    try:
        dialog.exec()
    finally:
        _settings_dialog = None
        dialog.deleteLater()


def show_status() -> None:
    config = get_config()
    ffmpeg = resolve_ffmpeg(config["ffmpeg_path"])
    media_dir = mw.col.media.dir() if mw.col is not None else "(No collection open)"
    backup_dir = backup_store_for(mw.col).backup_dir if mw.col is not None else "(No collection open)"

    deck_rows = []
    for deck, rule in config["deck_rules"].items():
        name = deck or "(No deck selected)"
        if rule["include_subdecks"]:
            name += " (incl. subdecks)"
        fields = ", ".join(rule["field_names"]) or "(No fields selected)"
        deck_rows.append(f"{name}: {fields}")
    lufs_text = f'{config["target_lufs"]:.1f} LUFS' if config["target_lufs"] is not None else "Not set"

    showInfo(
        "Audio Loudness Normalizer\n\n"
        + ("\n".join(deck_rows) or "No decks configured")
        + f'\n\nTarget Loudness: {lufs_text}\n'
        f'Auto-normalize new audio: {"On" if config["auto_process_new_audio"] else "Off"}\n'
        f'FFmpeg: {ffmpeg or "Not found"}\n\n'
        f'Media folder: {media_dir}\n'
        f'Original backups: {backup_dir}'
    )


def setup_menu() -> None:
    menu = QMenu("Audio Loudness", mw)
    mw.form.menuTools.addMenu(menu)

    settings_action = QAction("Settings…", mw)
    qconnect(settings_action.triggered, open_settings_dialog)
    menu.addAction(settings_action)

    process_action = QAction("Normalize Existing Audio…", mw)
    qconnect(process_action.triggered, process_existing_now)
    menu.addAction(process_action)

    progress_action = QAction("Show Progress", mw)
    qconnect(progress_action.triggered, show_processing_progress)
    menu.addAction(progress_action)

    menu.addSeparator()

    status_action = QAction("Show Status", mw)
    qconnect(status_action.triggered, show_status)
    menu.addAction(status_action)


hooks.note_will_be_added.append(on_note_will_be_added)
hooks.note_will_flush.append(on_note_will_flush)
gui_hooks.profile_will_close.append(stop_processing_on_close)
temporary_close_hook = getattr(gui_hooks, "collection_will_temporarily_close", None)
if temporary_close_hook is not None:
    temporary_close_hook.append(stop_processing_on_close)
mw.addonManager.setConfigAction(__name__, open_settings_dialog)
setup_menu()
