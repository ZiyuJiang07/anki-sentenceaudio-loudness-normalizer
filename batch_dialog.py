from __future__ import annotations

from aqt.qt import QDialog, QLabel, QPlainTextEdit, QProgressBar, QPushButton, Qt, QTimer, QVBoxLayout, QWidget
from aqt.utils import qconnect

from .processing import BatchControl


class BatchProgressDialog(QDialog):
    def __init__(self, parent: QWidget, control: BatchControl, workers: int):
        super().__init__(parent)
        self.setWindowTitle("Audio Normalization Progress")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(490, 175)
        self.control = control
        self.workers = workers
        self.finished_processing = False

        layout = QVBoxLayout(self)
        worker_label = "1 worker" if workers == 1 else f"{workers} parallel workers"
        self.status = QLabel(f"Processing in background · {worker_label}")
        layout.addWidget(self.status)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFormat("%v / %m  (%p%)")
        layout.addWidget(self.progress_bar)
        self.counts = QLabel()
        layout.addWidget(self.counts)
        self.filename = QLabel()
        self.filename.setTextFormat(Qt.TextFormat.PlainText)
        self.filename.setWordWrap(True)
        layout.addWidget(self.filename)

        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("Batch processing summary")
        self.details.hide()
        layout.addWidget(self.details)

        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setAutoDefault(False)
        qconnect(self.cancel_button.clicked, self._cancel_or_close)
        layout.addWidget(self.cancel_button, alignment=Qt.AlignmentFlag.AlignRight)

        self.poll = QTimer(self)
        self.poll.setInterval(200)
        qconnect(self.poll.timeout, self._refresh_progress)
        self.poll.start()
        self._refresh_progress()

    def _refresh_progress(self) -> None:
        progress = self.control.progress()
        self.progress_bar.setRange(0, max(1, progress.total))
        self.progress_bar.setValue(progress.completed)
        self.counts.setText(
            f"Normalized: {progress.done}   Skipped: {progress.skipped}   Failed: {progress.failed}"
        )
        if progress.last_file:
            self.filename.setText(f"Latest: {progress.last_file}")
        else:
            self.filename.setText("Preparing files…")

    def _cancel_or_close(self) -> None:
        if self.finished_processing:
            self.close()
        else:
            self.control.cancel.set()
            self.status.setText("Cancelling and saving completed progress…")
            self.cancel_button.setEnabled(False)

    def finish_processing(self, result: dict | None = None, *, error: str | None = None) -> None:
        self.poll.stop()
        self._refresh_progress()
        self.finished_processing = True
        self.cancel_button.setText("Close")
        self.cancel_button.setEnabled(True)

        details = []
        if error is not None:
            self.status.setText("Processing failed")
            details.append(error)
        elif result is not None:
            self.status.setText(
                "Stopped" if result["state_error"] else "Cancelled" if result["cancelled"] else "Completed"
            )
            remaining = result["total"] - result["completed"]
            self.filename.setText(f"{remaining} files remaining" if remaining else "")
            for key, title in (
                ("skipped", "Already normalized (skipped)"),
                ("missing", "Missing media files"),
                ("locked", "Skipped (restored & locked)"),
            ):
                if result[key]:
                    details.append(f"{title}: {result[key]}")
            if result["state_error"]:
                details.append(f'Failed to save processing state:\n{result["state_error"]}')
            if result["deviations"]:
                details.append(
                    f'Deviated from target by > 1 LU ({len(result["deviations"])}):\n'
                    + "\n".join(result["deviations"][:8])
                )
            if result["errors"]:
                details.append(f'Errors ({len(result["errors"])}):\n' + "\n".join(result["errors"][:8]))
        if details:
            self.details.setPlainText("\n\n".join(details))
            self.details.show()

    def reject(self) -> None:
        if self.finished_processing:
            super().reject()
        else:
            self.hide()
