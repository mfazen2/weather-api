import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtCore import QDateTime, Qt, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDateTimeEdit,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from fetch import FetchResult, FetchStatus
from services import RadarService
from worker import FetchProgress, FetchWorker


ZIP_CODE_RE = re.compile(r"^\d{5}$")


class MainWindow(QMainWindow):
    progressChanged = pyqtSignal(object)
    fetchFinished = pyqtSignal(object)
    fetchFailed = pyqtSignal(str)
    renderFinished = pyqtSignal(str)
    renderFailed = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("WeatherPy")
        self.resize(900, 620)

        self._service: RadarService | None = None
        self._worker: FetchWorker | None = None
        self._latest_result: FetchResult | None = None

        self._build_ui()
        self._connect_signals()

    def _build_ui(self) -> None:
        parent_layout = QHBoxLayout()
        parent_widget = QWidget()
        parent_widget.setLayout(parent_layout)
        parent_layout.setSpacing(10)
        parent_layout.setContentsMargins(5, 5, 5, 5)

        self.UILayout = QVBoxLayout()

        # ZIP code entry box
        self.zipBox = QLineEdit()
        self.zipBox.setPlaceholderText("Enter a 5-digit Zip Code")
        self.zipBox.setMaxLength(5)

        # Timeframe entry (past 1 hour minimum)
        self.timeBox = QLabel(
            "Enter the start and end time for the query.\n"
            "The default end time is now."
        )
        self.startTime = QDateTimeEdit()
        self.startTime.setDisplayFormat("MM/dd HH:mm")
        self.startTime.setDateTime(QDateTime.currentDateTime().addSecs(-3600))

        self.endTime = QDateTimeEdit()
        self.endTime.setDisplayFormat("MM/dd HH:mm")
        self.endTime.setDateTime(QDateTime.currentDateTime())
        self.endTime.setMaximumDateTime(QDateTime.currentDateTime())

        self.startTime.setMaximumDateTime(
            self.endTime.dateTime().addSecs(-3600)
        )
        self.endTime.setMinimumDateTime(
            self.startTime.dateTime().addSecs(3600)
        )
        self.endTime.dateTimeChanged.connect(self.update_start_limit)
        self.startTime.dateTimeChanged.connect(self.update_end_limit)

        # Submission / cancellation buttons
        self.zipSubmit = QPushButton("Submit")
        self.cancelButton = QPushButton("Cancel")
        self.cancelButton.setEnabled(False)
        self.cancelButton.clicked.connect(self.cancel_fetch)

        # Progress and status display
        self.statusLabel = QLabel("Ready")
        self.statusLabel.setWordWrap(True)
        self.progressBar = QProgressBar()
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)

        self.UILayout.addWidget(self.zipBox)
        self.UILayout.addWidget(self.timeBox)
        self.UILayout.addWidget(self.startTime)
        self.UILayout.addWidget(self.endTime)
        self.UILayout.addWidget(self.zipSubmit)
        self.UILayout.addWidget(self.cancelButton)
        self.UILayout.addWidget(self.progressBar)
        self.UILayout.addWidget(self.statusLabel)
        self.UILayout.addStretch()

        # Radar display area
        self.RadarDisplay = QLabel()
        self.RadarDisplay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.RadarDisplay.setMinimumWidth(300)
        self.RadarDisplay.setMinimumHeight(200)
        self.RadarDisplay.setStyleSheet(
            "background-color: darkblue; color: white; border-radius: 5px;"
        )
        self.RadarDisplay.setText("Radar image will appear here")

        # Assemble layout
        parent_layout.addLayout(self.UILayout, stretch=1)
        parent_layout.addWidget(self.RadarDisplay, stretch=2)

        self.setCentralWidget(parent_widget)

    def _connect_signals(self) -> None:
        self.zipSubmit.clicked.connect(self.submit_request)
        self.progressChanged.connect(self.on_progress)
        self.fetchFinished.connect(self.on_fetch_finished)
        self.fetchFailed.connect(self.on_fetch_failed)
        self.renderFinished.connect(self.on_render_finished)
        self.renderFailed.connect(self.on_render_failed)

    def get_service(self) -> RadarService:
        if self._service is None:
            cache_dir = Path.home() / ".cache" / "weatherpy" / "radar"
            self._service = RadarService(cache_dir=cache_dir)
        return self._service

    @staticmethod
    def _qdatetime_to_utc(value: QDateTime) -> datetime:
        py_dt = value.toUTC().toPyDateTime()
        if py_dt.tzinfo is None:
            py_dt = py_dt.replace(tzinfo=timezone.utc)
        return py_dt.astimezone(timezone.utc)

    def update_start_limit(self, newDateTime: QDateTime) -> None:
        self.startTime.setMaximumDateTime(newDateTime.addSecs(-3600))

    def update_end_limit(self, newDateTime: QDateTime) -> None:
        self.endTime.setMinimumDateTime(newDateTime.addSecs(3600))

    def submit_request(self) -> None:
        if self._worker is not None and self._worker.is_running:
            return

        zip_code = self.zipBox.text().strip()
        if not ZIP_CODE_RE.fullmatch(zip_code):
            QMessageBox.warning(
                self,
                "Invalid ZIP Code",
                "Please enter a valid 5-digit ZIP code.",
            )
            return

        start_utc = self._qdatetime_to_utc(self.startTime.dateTime())
        end_utc = self._qdatetime_to_utc(self.endTime.dateTime())
        if end_utc <= start_utc:
            QMessageBox.warning(
                self,
                "Invalid Time Range",
                "The end time must be later than the start time.",
            )
            return

        service = self.get_service()
        self._set_busy(True)
        self.statusLabel.setText("Resolving ZIP code to nearest radar...")
        self.progressBar.setRange(0, 0)

        self._worker = FetchWorker(
            service.fetcher,
            request_factory=lambda: service.create_request(
                zip_code,
                start_utc,
                end_utc,
            ),
            on_progress=self.progressChanged.emit,
            on_finished=self.fetchFinished.emit,
            on_error=lambda exc: self.fetchFailed.emit(str(exc)),
        )
        self._worker.start()

    def cancel_fetch(self) -> None:
        if self._worker is not None and self._worker.is_running:
            self.cancelButton.setEnabled(False)
            self.statusLabel.setText("Cancelling request...")
            self._worker.cancel()

    def _set_busy(self, busy: bool) -> None:
        self.zipSubmit.setEnabled(not busy)
        self.cancelButton.setEnabled(busy)

    def on_progress(self, progress: FetchProgress) -> None:
        self.statusLabel.setText(progress.message)
        if progress.total > 0:
            self.progressBar.setRange(0, progress.total)
            self.progressBar.setValue(progress.completed)
        elif progress.stage not in ("discovering", "discovered"):
            self.progressBar.setRange(0, 100)
            self.progressBar.setValue(0)

    def on_fetch_finished(self, result: FetchResult) -> None:
        self._set_busy(False)
        self._latest_result = result
        self.progressBar.setRange(0, 100)

        if result.status is FetchStatus.CANCELLED:
            self.progressBar.setValue(0)
            self.statusLabel.setText("Request cancelled.")
            return

        if result.status is FetchStatus.FAILED:
            self.progressBar.setValue(0)
            details = "; ".join(
                failure.message for failure in result.failures
            ) or "Unknown error"
            self.statusLabel.setText(f"Fetch failed: {details}")
            QMessageBox.warning(
                self,
                "Fetch Failed",
                f"No radar scans could be retrieved.\n\n{details}",
            )
            return

        self.progressBar.setValue(100)
        failure_count = len(result.failures)
        summary = f"Downloaded {len(result.scans)} scan(s) for {result.request.station}."
        if failure_count:
            summary += f" {failure_count} scan(s) failed."
        self.statusLabel.setText(f"{summary} Rendering latest scan...")

        latest = max(result.scans, key=lambda scan: scan.timestamp_utc)
        service = self.get_service()
        threading.Thread(
            target=self._render_worker,
            args=(service, latest.local_path),
            name="weather-api-render-worker",
            daemon=True,
        ).start()

    def _render_worker(self, service: RadarService, scan_path: Path) -> None:
        try:
            image_path = service.render_scan(scan_path)
        except Exception as exc:
            self.renderFailed.emit(str(exc))
            return
        self.renderFinished.emit(str(image_path))

    def on_render_finished(self, image_path: str) -> None:
        pixmap = QPixmap(image_path)
        if pixmap.isNull():
            self.on_render_failed(f"Could not load rendered image: {image_path}")
            return
        scaled = pixmap.scaled(
            self.RadarDisplay.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.RadarDisplay.setPixmap(scaled)
        self.statusLabel.setText(f"Rendered {Path(image_path).name}")

    def on_render_failed(self, message: str) -> None:
        self.statusLabel.setText(f"Render failed: {message}")
        QMessageBox.warning(
            self,
            "Render Failed",
            message,
        )

    def on_fetch_failed(self, message: str) -> None:
        self._set_busy(False)
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)
        self.statusLabel.setText(f"Error: {message}")
        QMessageBox.critical(self, "Error", message)

    def closeEvent(self, event) -> None:
        if self._worker is not None:
            self._worker.cancel()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
