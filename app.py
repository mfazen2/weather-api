import multiprocessing
import os
import queue
import re
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtCore import QDateTime, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QDateTimeEdit,
    QFrame,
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

from fetch import DownloadedScan, FetchResult, FetchStatus
from map_view import RadarMapView
from services import IpLocationResolver, RadarService, render_overlay_job
from worker import FetchProgress, FetchWorker


ZIP_CODE_RE = re.compile(r"^\d{5}$")
PLAYBACK_INTERVAL_MS = 400
PLAYBACK_SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0)
DEFAULT_PLAYBACK_SPEED_INDEX = 2
FRAME_RENDER_WORKERS = max(1, min(3, os.cpu_count() or 1))

DARK_STYLESHEET = """
QMainWindow, QWidget#root {
    background-color: #0b1017;
}
QFrame#card {
    background-color: #121a24;
    border: 1px solid #223041;
    border-radius: 14px;
}
QFrame#playbackBar {
    background-color: #0f1620;
    border: 1px solid #223041;
    border-radius: 12px;
}
QLabel {
    color: #dbe4ef;
}
QLabel#title {
    color: #f8fafc;
    font-size: 26px;
    font-weight: 700;
}
QLabel#subtitle {
    color: #8193a8;
    font-size: 12px;
}
QLabel#sectionLabel {
    color: #67c7ee;
    font-size: 11px;
    font-weight: 700;
}
QLabel#hint {
    color: #8193a8;
    font-size: 11px;
}
QLabel#frameLabel {
    color: #a8b8ca;
    font-size: 12px;
    padding: 0 6px;
}
QLineEdit, QDateTimeEdit {
    background-color: #0a1119;
    color: #e6edf5;
    border: 1px solid #2b3b4e;
    border-radius: 8px;
    padding: 8px 10px;
    selection-background-color: #2563eb;
}
QLineEdit:focus, QDateTimeEdit:focus {
    border: 1px solid #38bdf8;
}
QPushButton {
    background-color: #1a2635;
    color: #e2e8f0;
    border: 1px solid #304157;
    border-radius: 8px;
    padding: 8px 14px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #243449;
    border-color: #4b6079;
}
QPushButton:pressed {
    background-color: #101a26;
}
QPushButton:disabled {
    background-color: #111923;
    color: #58687a;
    border-color: #1d2835;
}
QPushButton#primaryButton {
    background-color: #2563eb;
    border-color: #3b82f6;
    color: #ffffff;
}
QPushButton#primaryButton:hover {
    background-color: #1d4ed8;
}
QPushButton#dangerButton {
    background-color: #3b1d22;
    border-color: #6b2d36;
    color: #fecdd3;
}
QPushButton#dangerButton:hover {
    background-color: #4c242b;
}
QPushButton#iconButton {
    padding: 7px 11px;
    min-width: 34px;
}
QProgressBar {
    background-color: #0a1119;
    border: 1px solid #2b3b4e;
    border-radius: 7px;
    min-height: 14px;
    max-height: 14px;
    text-align: center;
    color: #dbe4ef;
    font-size: 10px;
}
QProgressBar::chunk {
    background-color: #38bdf8;
    border-radius: 6px;
}
QGraphicsView#mapView {
    border: 1px solid #223041;
    border-radius: 12px;
}
QToolTip {
    background-color: #0a1119;
    color: #e6edf5;
    border: 1px solid #2b3b4e;
    padding: 4px;
}
"""


def apply_dark_theme(app: QApplication) -> None:
    """Apply a modern dark palette and stylesheet using Qt's Fusion style."""
    app.setStyle("Fusion")

    palette = QPalette()
    window = QColor(11, 16, 23)
    base = QColor(10, 17, 25)
    alternate = QColor(18, 26, 36)
    text = QColor(230, 237, 245)
    disabled = QColor(88, 104, 122)
    highlight = QColor(37, 99, 235)

    palette.setColor(QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorRole.AlternateBase, alternate)
    palette.setColor(QPalette.ColorRole.ToolTipBase, base)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, QColor(26, 38, 53))
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
    palette.setColor(QPalette.ColorRole.Link, QColor(56, 189, 248))
    palette.setColor(QPalette.ColorRole.Highlight, highlight)
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))

    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.Text,
        disabled,
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.ButtonText,
        disabled,
    )
    palette.setColor(
        QPalette.ColorGroup.Disabled,
        QPalette.ColorRole.WindowText,
        disabled,
    )

    app.setPalette(palette)
    app.setStyleSheet(DARK_STYLESHEET)


class MainWindow(QMainWindow):
    progressChanged = pyqtSignal(int, object)
    fetchFinished = pyqtSignal(int, object)
    fetchFailed = pyqtSignal(int, str)
    mapReady = pyqtSignal(int, str, str)
    detailMapReady = pyqtSignal(int, str, str)
    frameReady = pyqtSignal(int, str, object)
    renderFinished = pyqtSignal(int, int)
    renderFailed = pyqtSignal(int, str)
    zipInferred = pyqtSignal(str)
    zipInferenceFailed = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("WeatherPy")
        self.resize(1120, 720)
        self.setMinimumSize(920, 600)

        self._service: RadarService | None = None
        self._worker: FetchWorker | None = None
        self._latest_result: FetchResult | None = None

        self._frames: list[tuple[datetime, str]] = []
        self._frame_index = 0
        self._render_generation = 0
        self._completed_fetch_generation = -1
        self._render_cancel: threading.Event | None = None
        self._render_queue: queue.Queue | None = None
        self._render_station: str | None = None
        self._enqueued_scans: set[str] = set()
        self._ip_resolver = IpLocationResolver()
        self._ip_inference_running = False
        self._playback_speed_index = DEFAULT_PLAYBACK_SPEED_INDEX
        self._playback_speed = PLAYBACK_SPEEDS[self._playback_speed_index]

        self._playTimer = QTimer(self)
        self._playTimer.setInterval(self._playback_interval_ms())
        self._playTimer.timeout.connect(self._advance_frame)

        self._build_ui()
        self._connect_signals()
        self._update_speed_controls()
        QTimer.singleShot(0, self.infer_zip_from_ip)

    def _build_ui(self) -> None:
        root_widget = QWidget()
        root_widget.setObjectName("root")
        root_layout = QVBoxLayout(root_widget)
        root_layout.setContentsMargins(18, 16, 18, 18)
        root_layout.setSpacing(14)

        # Header
        header_layout = QHBoxLayout()
        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        title_label = QLabel("WeatherPy")
        title_label.setObjectName("title")
        subtitle_label = QLabel(
            "Live NEXRAD radar playback with a cached static map overlay"
        )
        subtitle_label.setObjectName("subtitle")
        title_layout.addWidget(title_label)
        title_layout.addWidget(subtitle_label)
        header_layout.addLayout(title_layout)
        header_layout.addStretch()
        root_layout.addLayout(header_layout)

        content_layout = QHBoxLayout()
        content_layout.setSpacing(14)

        # Left control card
        left_card = QFrame()
        left_card.setObjectName("card")
        left_card.setFixedWidth(340)
        self.UILayout = QVBoxLayout(left_card)
        self.UILayout.setContentsMargins(16, 16, 16, 16)
        self.UILayout.setSpacing(10)

        location_label = QLabel("LOCATION")
        location_label.setObjectName("sectionLabel")
        self.UILayout.addWidget(location_label)

        zip_row = QHBoxLayout()
        zip_row.setSpacing(8)
        self.zipBox = QLineEdit()
        self.zipBox.setPlaceholderText("5-digit ZIP code")
        self.zipBox.setMaxLength(5)
        self.ipButton = QPushButton("Use My IP")
        self.ipButton.setToolTip(
            "Infer your ZIP code from your public IP address"
        )
        self.ipButton.clicked.connect(lambda: self.infer_zip_from_ip())
        zip_row.addWidget(self.zipBox, stretch=1)
        zip_row.addWidget(self.ipButton)
        self.UILayout.addLayout(zip_row)

        time_label = QLabel("TIME RANGE")
        time_label.setObjectName("sectionLabel")
        self.UILayout.addSpacing(4)
        self.UILayout.addWidget(time_label)

        self.timeBox = QLabel(
            "Select a start and end time. Minimum window is one hour."
        )
        self.timeBox.setObjectName("hint")
        self.timeBox.setWordWrap(True)
        self.startTime = QDateTimeEdit()
        self.startTime.setDisplayFormat("MM/dd/yyyy HH:mm")
        self.startTime.setDateTime(QDateTime.currentDateTime().addSecs(-3600))

        self.endTime = QDateTimeEdit()
        self.endTime.setDisplayFormat("MM/dd/yyyy HH:mm")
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

        self.UILayout.addWidget(self.timeBox)
        self.UILayout.addWidget(self.startTime)
        self.UILayout.addWidget(self.endTime)

        action_label = QLabel("REQUEST")
        action_label.setObjectName("sectionLabel")
        self.UILayout.addSpacing(4)
        self.UILayout.addWidget(action_label)

        self.zipSubmit = QPushButton("Fetch Radar")
        self.zipSubmit.setObjectName("primaryButton")
        self.cancelButton = QPushButton("Cancel")
        self.cancelButton.setObjectName("dangerButton")
        self.cancelButton.setEnabled(False)
        self.cancelButton.clicked.connect(self.cancel_fetch)

        self.progressBar = QProgressBar()
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)
        self.statusLabel = QLabel("Ready")
        self.statusLabel.setObjectName("hint")
        self.statusLabel.setWordWrap(True)
        self.statusLabel.setMinimumHeight(34)

        self.UILayout.addWidget(self.zipSubmit)
        self.UILayout.addWidget(self.cancelButton)
        self.UILayout.addWidget(self.progressBar)
        self.UILayout.addWidget(self.statusLabel)
        self.UILayout.addStretch()

        # Right map card
        right_card = QFrame()
        right_card.setObjectName("card")
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(16, 16, 16, 16)
        right_layout.setSpacing(10)

        map_header = QHBoxLayout()
        map_title = QLabel("RADAR MAP")
        map_title.setObjectName("sectionLabel")
        map_hint = QLabel(
            "Scroll to zoom  -  Drag to pan  -  Double-click to reset"
        )
        map_hint.setObjectName("hint")
        map_header.addWidget(map_title)
        map_header.addStretch()
        map_header.addWidget(map_hint)
        right_layout.addLayout(map_header)

        self.mapView = RadarMapView()
        self.mapView.setObjectName("mapView")
        right_layout.addWidget(self.mapView, stretch=1)

        playback_bar = QFrame()
        playback_bar.setObjectName("playbackBar")
        playback_layout = QHBoxLayout(playback_bar)
        playback_layout.setContentsMargins(8, 7, 8, 7)
        playback_layout.setSpacing(6)

        self.prevButton = QPushButton("Previous")
        self.playButton = QPushButton("Play")
        self.nextButton = QPushButton("Next")
        self.frameLabel = QLabel("No frames")
        self.frameLabel.setObjectName("frameLabel")
        self.prevButton.setEnabled(False)
        self.playButton.setEnabled(False)
        self.nextButton.setEnabled(False)

        self.speedDownButton = QPushButton("-")
        self.speedLabel = QLabel("Speed 1.0x")
        self.speedLabel.setObjectName("frameLabel")
        self.speedLabel.setMinimumWidth(78)
        self.speedUpButton = QPushButton("+")
        self.speedDownButton.setObjectName("iconButton")
        self.speedUpButton.setObjectName("iconButton")
        self.speedDownButton.setToolTip("Decrease playback speed")
        self.speedUpButton.setToolTip("Increase playback speed")

        self.zoomOutButton = QPushButton("-")
        self.zoomResetButton = QPushButton("Reset View")
        self.zoomInButton = QPushButton("+")
        self.zoomOutButton.setObjectName("iconButton")
        self.zoomInButton.setObjectName("iconButton")
        self.zoomOutButton.setToolTip("Zoom out")
        self.zoomInButton.setToolTip("Zoom in")
        self.zoomResetButton.setToolTip("Reset pan and zoom")

        playback_layout.addWidget(self.prevButton)
        playback_layout.addWidget(self.playButton)
        playback_layout.addWidget(self.nextButton)
        playback_layout.addWidget(self.frameLabel)
        playback_layout.addSpacing(8)
        playback_layout.addWidget(self.speedDownButton)
        playback_layout.addWidget(self.speedLabel)
        playback_layout.addWidget(self.speedUpButton)
        playback_layout.addStretch()
        playback_layout.addWidget(self.zoomOutButton)
        playback_layout.addWidget(self.zoomResetButton)
        playback_layout.addWidget(self.zoomInButton)

        right_layout.addWidget(playback_bar)

        content_layout.addWidget(left_card)
        content_layout.addWidget(right_card, stretch=1)
        root_layout.addLayout(content_layout, stretch=1)

        self.setCentralWidget(root_widget)

    def _connect_signals(self) -> None:
        self.zipSubmit.clicked.connect(lambda: self.submit_request())
        self.progressChanged.connect(self.on_progress)
        self.fetchFinished.connect(self.on_fetch_finished)
        self.fetchFailed.connect(self.on_fetch_failed)
        self.mapReady.connect(self.on_map_ready)
        self.detailMapReady.connect(self.on_detail_map_ready)
        self.frameReady.connect(self.on_frame_ready)
        self.renderFinished.connect(self.on_render_finished)
        self.renderFailed.connect(self.on_render_failed)
        self.zipInferred.connect(self.on_zip_inferred)
        self.zipInferenceFailed.connect(self.on_zip_inference_failed)

        self.prevButton.clicked.connect(lambda: self._step_frame(-1))
        self.playButton.clicked.connect(lambda: self.toggle_playback())
        self.nextButton.clicked.connect(lambda: self._step_frame(1))
        self.speedDownButton.clicked.connect(
            lambda: self.change_playback_speed(-1)
        )
        self.speedUpButton.clicked.connect(
            lambda: self.change_playback_speed(1)
        )
        self.zoomOutButton.clicked.connect(lambda: self.mapView.zoom_out())
        self.zoomResetButton.clicked.connect(
            lambda: self.mapView.reset_view()
        )
        self.zoomInButton.clicked.connect(lambda: self.mapView.zoom_in())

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

    # --- IP-based ZIP inference -------------------------------------------

    def infer_zip_from_ip(self) -> None:
        if self._ip_inference_running:
            return
        self._ip_inference_running = True
        self.ipButton.setEnabled(False)
        if not self.cancelButton.isEnabled():
            self.statusLabel.setText("Inferring ZIP code from IP address...")
        threading.Thread(
            target=self._ip_inference_worker,
            name="weather-api-ip-worker",
            daemon=True,
        ).start()

    def _ip_inference_worker(self) -> None:
        try:
            zip_code = self._ip_resolver.resolve_zip()
        except Exception as exc:
            self.zipInferenceFailed.emit(str(exc))
            return
        self.zipInferred.emit(zip_code)

    def on_zip_inferred(self, zip_code: str) -> None:
        self._ip_inference_running = False
        self.ipButton.setEnabled(True)
        if not self.zipBox.text().strip():
            self.zipBox.setText(zip_code)
        if not self.cancelButton.isEnabled():
            self.statusLabel.setText(
                f"Inferred ZIP code {zip_code} from IP address."
            )

    def on_zip_inference_failed(self, message: str) -> None:
        self._ip_inference_running = False
        self.ipButton.setEnabled(True)
        if not self.cancelButton.isEnabled():
            self.statusLabel.setText(
                "Could not infer ZIP code from IP; enter one manually."
            )

    # --- Fetching ----------------------------------------------------------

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

        self._reset_playback()
        generation = self._render_generation
        self._completed_fetch_generation = -1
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
            on_progress=lambda progress: self.progressChanged.emit(
                generation,
                progress,
            ),
            on_finished=lambda result: self.fetchFinished.emit(
                generation,
                result,
            ),
            on_error=lambda exc: self.fetchFailed.emit(
                generation,
                str(exc),
            ),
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

    def on_progress(self, generation: int, progress: FetchProgress) -> None:
        if (
            generation != self._render_generation
            or generation == self._completed_fetch_generation
        ):
            return
        self.statusLabel.setText(progress.message)
        if progress.total > 0:
            self.progressBar.setRange(0, progress.total)
            self.progressBar.setValue(progress.completed)
        elif progress.stage not in ("discovering", "discovered"):
            self.progressBar.setRange(0, 100)
            self.progressBar.setValue(0)
        if progress.scan is not None:
            self._enqueue_scan(progress.scan)

    def on_fetch_finished(
        self,
        generation: int,
        result: FetchResult,
    ) -> None:
        if generation != self._render_generation:
            return
        self._completed_fetch_generation = generation
        self._set_busy(False)
        self._latest_result = result
        self.progressBar.setRange(0, 100)

        if result.status is FetchStatus.CANCELLED:
            self._reset_playback()
            self.progressBar.setValue(0)
            self.statusLabel.setText("Request cancelled.")
            return

        if result.status is FetchStatus.FAILED:
            self._reset_playback()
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
        summary = (
            f"Downloaded {len(result.scans)} scan(s) "
            f"for {result.request.station}."
        )
        if failure_count:
            summary += f" {failure_count} scan(s) failed."
        self.statusLabel.setText(f"{summary} Rendering frames...")

        scans = sorted(result.scans, key=lambda scan: scan.timestamp_utc)
        if not scans:
            self.statusLabel.setText(f"{summary} No scans to render.")
            return

        service = self.get_service()
        self._ensure_render_stream(
            service,
            result.request.station,
            generation,
        )
        for scan in scans:
            self._enqueue_scan(scan)
        if self._render_queue is not None:
            self._render_queue.put(None)

    def on_fetch_failed(self, generation: int, message: str) -> None:
        if generation != self._render_generation:
            return
        self._completed_fetch_generation = generation
        self._reset_playback()
        self._set_busy(False)
        self.progressBar.setRange(0, 100)
        self.progressBar.setValue(0)
        self.statusLabel.setText(f"Error: {message}")
        QMessageBox.critical(self, "Error", message)

    # --- Streaming render pipeline ----------------------------------------

    def _ensure_render_stream(
        self,
        service: RadarService,
        station_id: str,
        generation: int,
    ) -> None:
        if self._render_queue is not None:
            return
        cancel_event = threading.Event()
        render_queue: queue.Queue = queue.Queue()
        self._render_cancel = cancel_event
        self._render_queue = render_queue
        self._render_station = station_id
        threading.Thread(
            target=self._render_stream_worker,
            args=(
                service,
                station_id,
                generation,
                cancel_event,
                render_queue,
            ),
            name="weather-api-render-worker",
            daemon=True,
        ).start()

    def _enqueue_scan(self, scan: DownloadedScan) -> None:
        key = scan.s3_key
        if key in self._enqueued_scans:
            return
        if self._render_queue is None:
            self._ensure_render_stream(
                self.get_service(),
                scan.station,
                self._render_generation,
            )
        self._enqueued_scans.add(key)
        if self._render_queue is not None:
            self._render_queue.put(scan)

    def _render_stream_worker(
        self,
        service: RadarService,
        station_id: str,
        generation: int,
        cancel_event: threading.Event,
        scan_queue: queue.Queue,
    ) -> None:
        rendered = 0
        errors: list[str] = []
        map_spec = None

        try:
            map_spec = service.map_spec_for_station(station_id)
        except Exception as exc:
            errors.append(f"base map: {exc}")
        else:
            try:
                base_map_path = service.render_base_map(map_spec)
            except Exception as exc:
                errors.append(f"base map: {exc}")
            else:
                if cancel_event.is_set():
                    return
                self.mapReady.emit(
                    generation,
                    str(base_map_path),
                    map_spec.station,
                )

        executor = None
        if FRAME_RENDER_WORKERS > 1:
            try:
                executor = ProcessPoolExecutor(
                    max_workers=FRAME_RENDER_WORKERS,
                    mp_context=multiprocessing.get_context("spawn"),
                )
            except Exception:
                executor = None
        pending: dict[Future, DownloadedScan] = {}
        stream_done = False

        def submit_scan(scan: DownloadedScan) -> None:
            nonlocal rendered
            if cancel_event.is_set():
                return
            if executor is None:
                try:
                    image_path = service.render_scan(
                        scan.local_path,
                        map_spec=map_spec,
                    )
                except Exception as exc:
                    errors.append(str(exc))
                    return
                if cancel_event.is_set():
                    return
                rendered += 1
                self.frameReady.emit(
                    generation,
                    str(image_path),
                    scan.timestamp_utc,
                )
                return

            output_path = service.scan_render_path(
                scan.local_path,
                map_spec=map_spec,
            )
            if output_path.is_file() and output_path.stat().st_size > 0:
                if cancel_event.is_set():
                    return
                rendered += 1
                self.frameReady.emit(
                    generation,
                    str(output_path),
                    scan.timestamp_utc,
                )
                return
            future = executor.submit(
                render_overlay_job,
                str(scan.local_path),
                str(output_path),
                map_spec,
            )
            pending[future] = scan

        def collect_done(done) -> None:
            nonlocal rendered
            for future in done:
                scan = pending.pop(future)
                try:
                    image_path = future.result()
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                if cancel_event.is_set():
                    continue
                rendered += 1
                self.frameReady.emit(
                    generation,
                    str(image_path),
                    scan.timestamp_utc,
                )

        try:
            while not cancel_event.is_set():
                drained = False
                while True:
                    try:
                        item = scan_queue.get_nowait()
                    except queue.Empty:
                        break
                    drained = True
                    if item is None:
                        stream_done = True
                        break
                    submit_scan(item)

                if pending:
                    done, _ = wait(
                        list(pending),
                        timeout=0.05,
                        return_when=FIRST_COMPLETED,
                    )
                    if done:
                        collect_done(done)

                if stream_done and not pending:
                    break
                if not pending and not stream_done and not drained:
                    try:
                        item = scan_queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if item is None:
                        stream_done = True
                    else:
                        submit_scan(item)
        finally:
            if executor is not None:
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)

        if cancel_event.is_set():
            return
        if rendered == 0:
            detail = "; ".join(errors) if errors else "No frames were rendered."
            self.renderFailed.emit(generation, detail)
            return
        self.renderFinished.emit(generation, rendered)

        # Render the town-label detail layer after frames are available so it
        # never delays first radar display or playback.
        if map_spec is not None and not cancel_event.is_set():
            try:
                detail_map_path = service.render_detail_map(map_spec)
            except Exception:
                return
            if not cancel_event.is_set():
                self.detailMapReady.emit(
                    generation,
                    str(detail_map_path),
                    map_spec.station,
                )

    def on_map_ready(
        self,
        generation: int,
        image_path: str,
        key: str,
    ) -> None:
        if generation != self._render_generation:
            return
        self.mapView.set_base_map(image_path, key=key)

    def on_detail_map_ready(
        self,
        generation: int,
        image_path: str,
        key: str,
    ) -> None:
        if generation != self._render_generation:
            return
        self.mapView.set_detail_map(image_path, key=key)

    def on_frame_ready(
        self,
        generation: int,
        image_path: str,
        timestamp: datetime,
    ) -> None:
        if generation != self._render_generation:
            return
        current_timestamp = (
            self._frames[self._frame_index][0]
            if self._frames
            else None
        )
        self._frames.append((timestamp, image_path))
        self._frames.sort(key=lambda item: item[0])
        if current_timestamp is None:
            self._frame_index = 0
            self._show_frame()
        else:
            for index, (frame_timestamp, _) in enumerate(self._frames):
                if frame_timestamp == current_timestamp:
                    self._frame_index = index
                    break
        self._update_playback_controls()

    def on_render_finished(self, generation: int, count: int) -> None:
        if generation != self._render_generation:
            return
        self.statusLabel.setText(
            f"Ready - {count} frame(s) loaded. Press Play to animate."
        )
        self._update_playback_controls()
        if self._frames:
            self._show_frame()

    def on_render_failed(self, generation: int, message: str) -> None:
        if generation != self._render_generation:
            return
        self.statusLabel.setText(f"Render failed: {message}")
        QMessageBox.warning(self, "Render Failed", message)

    # --- Frame rendering / playback ---------------------------------------

    def _reset_playback(self) -> None:
        self._playTimer.stop()
        self.playButton.setText("Play")
        self._render_generation += 1
        if self._render_cancel is not None:
            self._render_cancel.set()
        if self._render_queue is not None:
            try:
                self._render_queue.put_nowait(None)
            except queue.Full:
                pass
        self._render_cancel = None
        self._render_queue = None
        self._render_station = None
        self._enqueued_scans = set()
        self._frames = []
        self._frame_index = 0
        self.frameLabel.setText("No frames")
        self.mapView.clear_all()
        self._update_playback_controls()

    def _update_playback_controls(self) -> None:
        has_frames = bool(self._frames)
        self.playButton.setEnabled(has_frames)
        self.prevButton.setEnabled(len(self._frames) > 1)
        self.nextButton.setEnabled(len(self._frames) > 1)
        if not has_frames:
            self._playTimer.stop()
            self.playButton.setText("Play")

    def _playback_interval_ms(self) -> int:
        return max(
            40,
            int(round(PLAYBACK_INTERVAL_MS / self._playback_speed)),
        )

    def _update_speed_controls(self) -> None:
        speed = self._playback_speed
        if speed == int(speed):
            text = f"{int(speed)}.0x"
        else:
            text = f"{speed:g}x"
        self.speedLabel.setText(f"Speed {text}")
        self._playTimer.setInterval(self._playback_interval_ms())
        self.speedDownButton.setEnabled(self._playback_speed_index > 0)
        self.speedUpButton.setEnabled(
            self._playback_speed_index < len(PLAYBACK_SPEEDS) - 1
        )

    def change_playback_speed(self, delta: int) -> None:
        new_index = max(
            0,
            min(
                len(PLAYBACK_SPEEDS) - 1,
                self._playback_speed_index + delta,
            ),
        )
        if new_index == self._playback_speed_index:
            return
        self._playback_speed_index = new_index
        self._playback_speed = PLAYBACK_SPEEDS[new_index]
        self._update_speed_controls()

    def _show_frame(self) -> None:
        if not self._frames:
            return
        self._frame_index %= len(self._frames)
        frame_timestamp, image_path = self._frames[self._frame_index]
        self.mapView.set_radar_frame(image_path)
        self.mapView.set_timestamp(frame_timestamp)
        self.frameLabel.setText(
            f"Frame {self._frame_index + 1}/{len(self._frames)}"
        )

    def _step_frame(self, delta: int) -> None:
        if not self._frames:
            return
        if self._playTimer.isActive():
            self._playTimer.stop()
            self.playButton.setText("Play")
        self._frame_index = (self._frame_index + delta) % len(self._frames)
        self._show_frame()

    def _advance_frame(self) -> None:
        if not self._frames:
            self._playTimer.stop()
            self.playButton.setText("Play")
            return
        self._frame_index = (self._frame_index + 1) % len(self._frames)
        self._show_frame()

    def toggle_playback(self) -> None:
        if not self._frames:
            return
        if self._playTimer.isActive():
            self._playTimer.stop()
            self.playButton.setText("Play")
        else:
            self._playTimer.start()
            self.playButton.setText("Pause")

    def closeEvent(self, event) -> None:
        self._playTimer.stop()
        if self._render_cancel is not None:
            self._render_cancel.set()
        if self._render_queue is not None:
            try:
                self._render_queue.put_nowait(None)
            except queue.Full:
                pass
        if self._worker is not None:
            self._worker.cancel()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
