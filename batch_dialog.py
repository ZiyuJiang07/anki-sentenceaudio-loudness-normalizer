from __future__ import annotations

from aqt.qt import QDialog, QLabel, QPlainTextEdit, QProgressBar, QPushButton, Qt, QTimer, QVBoxLayout, QWidget
from aqt.utils import qconnect

from .processing import BatchControl


class BatchProgressDialog(QDialog):
    def __init__(self, parent: QWidget, control: BatchControl, workers: int):
        super().__init__(parent)
        self.setWindowTitle("音频批量处理")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(490, 175)
        self.control = control
        self.workers = workers
        self.finished_processing = False

        layout = QVBoxLayout(self)
        self.status = QLabel(f"正在后台处理 · {workers} 路并行")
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
        self.details.setAccessibleName("处理结果详情")
        self.details.hide()
        layout.addWidget(self.details)

        self.cancel_button = QPushButton("取消处理")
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
        self.counts.setText(f"已处理 {progress.done}   跳过 {progress.skipped}   失败 {progress.failed}")
        if progress.last_file:
            self.filename.setText(f"最近检查 · {progress.last_file}")
        else:
            self.filename.setText("正在准备文件…")

    def _cancel_or_close(self) -> None:
        if self.finished_processing:
            self.close()
        else:
            self.control.cancel.set()
            self.status.setText("正在取消并保存已完成的记录…")
            self.cancel_button.setEnabled(False)

    def finish_processing(self, result: dict | None = None, *, error: str | None = None) -> None:
        self.poll.stop()
        self._refresh_progress()
        self.finished_processing = True
        self.cancel_button.setText("关闭")
        self.cancel_button.setEnabled(True)

        details = []
        if error is not None:
            self.status.setText("处理失败")
            details.append(error)
        elif result is not None:
            self.status.setText("处理已停止" if result["state_error"] else "已取消" if result["cancelled"] else "处理完成")
            remaining = result["total"] - result["completed"]
            self.filename.setText(f"剩余 {remaining} 个文件" if remaining else "")
            for key, title in (
                ("matched", "按参考响度处理"), ("skipped", "已有相同处理记录"), ("missing", "找不到文件"),
                ("protected", "作为参考的音频已跳过"), ("locked", "自动处理已跳过还原锁定"),
            ):
                if result[key]:
                    details.append(f"{title} · {result[key]}")
            if result["state_error"]:
                details.append(f'保存处理记录失败\n{result["state_error"]}')
            if result["deviations"]:
                details.append(f'与目标相差超过 1 LU · {len(result["deviations"])}\n' + "\n".join(result["deviations"][:8]))
            if result["errors"]:
                details.append(f'失败 · {len(result["errors"])}\n' + "\n".join(result["errors"][:8]))
        if details:
            self.details.setPlainText("\n\n".join(details))
            self.details.show()

    def reject(self) -> None:
        if self.finished_processing:
            super().reject()
        else:
            self.hide()
