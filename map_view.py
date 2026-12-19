from __future__ import annotations

from datetime import datetime, timezone

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter, QPixmap, QTransform
from PyQt6.QtWidgets import (
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QLabel,
)


class RadarMapView(QGraphicsView):
    """Interactive map view with static overview/detail map and radar layers."""

    MIN_ZOOM = 0.5
    MAX_ZOOM = 25.0
    DETAIL_ZOOM_THRESHOLD = 2.5

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)

        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorUnderMouse
        )
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setBackgroundBrush(QBrush(QColor("#0b1d3a")))
        self.setMinimumSize(300, 200)
        self.setToolTip(
            "Scroll to zoom, drag to pan, double-click to reset view"
        )

        self._base_item = QGraphicsPixmapItem()
        self._base_item.setZValue(0)
        self._base_item.setTransformationMode(
            Qt.TransformationMode.SmoothTransformation
        )
        self._base_item.setVisible(False)
        self._scene.addItem(self._base_item)

        self._radar_item = QGraphicsPixmapItem()
        self._radar_item.setZValue(1)
        self._radar_item.setTransformationMode(
            Qt.TransformationMode.SmoothTransformation
        )
        self._radar_item.setVisible(False)
        self._scene.addItem(self._radar_item)

        self._base_key: str | None = None
        self._overview_pixmap = QPixmap()
        self._detail_pixmap = QPixmap()
        self._detail_key: str | None = None
        self._zoom = 1.0
        self._placeholder = "Radar image will appear here"

        self._timestamp_label = QLabel(self.viewport())
        self._timestamp_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._timestamp_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents,
            True,
        )
        self._timestamp_label.setStyleSheet(
            "QLabel {"
            " background-color: #08111a;"
            " color: #e6edf5;"
            " border: 1px solid #2b3b4e;"
            " border-radius: 8px;"
            " padding: 6px 10px;"
            " font-size: 12px;"
            " font-weight: 600;"
            "}"
        )
        self._timestamp_label.setVisible(False)

    @property
    def has_content(self) -> bool:
        return self._base_item.isVisible() or self._radar_item.isVisible()

    def set_timestamp(self, timestamp: datetime | str | None) -> None:
        if timestamp is None:
            self._timestamp_label.clear()
            self._timestamp_label.setVisible(False)
            return
        if isinstance(timestamp, datetime):
            value = timestamp
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            else:
                value = value.astimezone(timezone.utc)
            text = value.strftime("%Y-%m-%d %H:%M:%S UTC")
        else:
            text = str(timestamp)
        self._timestamp_label.setText(text)
        self._timestamp_label.adjustSize()
        self._timestamp_label.setVisible(True)
        self._timestamp_label.raise_()
        self._position_timestamp()

    def _position_timestamp(self) -> None:
        margin = 12
        viewport = self.viewport()
        x = max(
            margin,
            viewport.width() - self._timestamp_label.width() - margin,
        )
        self._timestamp_label.move(x, margin)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_timestamp()

    def set_base_map(self, image_path: str, key: str | None = None) -> bool:
        if (
            key is not None
            and key == self._base_key
            and not self._overview_pixmap.isNull()
        ):
            return True
        pixmap = QPixmap(image_path)
        if pixmap.isNull():
            return False

        self._overview_pixmap = pixmap
        self._detail_pixmap = QPixmap()
        self._detail_key = None
        self._apply_base_layer()
        self._base_item.setVisible(True)
        self._base_key = key
        self._scale_radar_to_base()
        self._sync_scene_rect(pixmap)
        self.reset_view()
        self.viewport().update()
        return True

    def set_detail_map(self, image_path: str, key: str | None = None) -> bool:
        if (
            key is not None
            and key == self._detail_key
            and not self._detail_pixmap.isNull()
        ):
            return True
        pixmap = QPixmap(image_path)
        if pixmap.isNull():
            return False
        self._detail_pixmap = pixmap
        self._detail_key = key
        self._apply_base_layer()
        self.viewport().update()
        return True

    def _apply_base_layer(self) -> None:
        use_detail = (
            not self._detail_pixmap.isNull()
            and self._zoom >= self.DETAIL_ZOOM_THRESHOLD
        )
        pixmap = self._detail_pixmap if use_detail else self._overview_pixmap
        if pixmap.isNull():
            return
        if self._base_item.pixmap().cacheKey() != pixmap.cacheKey():
            self._base_item.setPixmap(pixmap)
            self._scale_radar_to_base()

    def set_radar_frame(self, image_path: str) -> bool:
        pixmap = QPixmap(image_path)
        if pixmap.isNull():
            return False

        if self._base_item.pixmap().isNull():
            self._sync_scene_rect(pixmap)
        self._radar_item.setPixmap(pixmap)
        self._radar_item.setVisible(True)
        self._scale_radar_to_base()
        self.viewport().update()
        return True

    def clear_radar(self) -> None:
        self._radar_item.setPixmap(QPixmap())
        self._radar_item.setTransform(QTransform())
        self._radar_item.setVisible(False)
        self.viewport().update()

    def clear_all(self) -> None:
        self._radar_item.setPixmap(QPixmap())
        self._radar_item.setTransform(QTransform())
        self._radar_item.setVisible(False)
        self._base_item.setPixmap(QPixmap())
        self._base_item.setVisible(False)
        self._overview_pixmap = QPixmap()
        self._detail_pixmap = QPixmap()
        self._base_key = None
        self._detail_key = None
        self.set_timestamp(None)
        self.resetTransform()
        self._zoom = 1.0
        self._scene.setSceneRect(QRectF())
        self.viewport().update()

    def _scale_radar_to_base(self) -> None:
        base_pixmap = self._base_item.pixmap()
        radar_pixmap = self._radar_item.pixmap()
        if (
            base_pixmap.isNull()
            or radar_pixmap.isNull()
            or radar_pixmap.width() <= 0
            or radar_pixmap.height() <= 0
        ):
            self._radar_item.setTransform(QTransform())
            return
        scale_x = base_pixmap.width() / radar_pixmap.width()
        scale_y = base_pixmap.height() / radar_pixmap.height()
        if abs(scale_x - 1.0) < 1e-6 and abs(scale_y - 1.0) < 1e-6:
            self._radar_item.setTransform(QTransform())
        else:
            self._radar_item.setTransform(
                QTransform.fromScale(scale_x, scale_y)
            )

    def _sync_scene_rect(self, pixmap: QPixmap) -> None:
        rect = QRectF(pixmap.rect())
        if not rect.isValid() or rect.isEmpty():
            return
        current = self._scene.sceneRect()
        if not current.isValid() or current.isEmpty():
            self._scene.setSceneRect(rect)
        else:
            self._scene.setSceneRect(current.united(rect))

    def reset_view(self) -> None:
        self.resetTransform()
        self._zoom = 1.0
        rect = self._scene.sceneRect()
        if rect.isValid() and not rect.isEmpty():
            self.fitInView(
                rect,
                Qt.AspectRatioMode.KeepAspectRatio,
            )
        self._apply_base_layer()

    def zoom_in(self) -> None:
        self.zoom_by(1.25)

    def zoom_out(self) -> None:
        self.zoom_by(0.8)

    def zoom_by(self, factor: float) -> None:
        if not self.has_content or factor <= 0:
            return
        new_zoom = self._zoom * factor
        if not (self.MIN_ZOOM <= new_zoom <= self.MAX_ZOOM):
            return
        self._zoom = new_zoom
        previous_anchor = self.transformationAnchor()
        self.setTransformationAnchor(
            QGraphicsView.ViewportAnchor.AnchorViewCenter
        )
        self.scale(factor, factor)
        self.setTransformationAnchor(previous_anchor)
        self._apply_base_layer()

    def wheelEvent(self, event) -> None:
        if not self.has_content:
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return
        factor = 1.15 ** (delta / 120.0)
        new_zoom = self._zoom * factor
        if self.MIN_ZOOM <= new_zoom <= self.MAX_ZOOM:
            self._zoom = new_zoom
            self.scale(factor, factor)
            self._apply_base_layer()
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.has_content:
            self.reset_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.has_content:
            painter = QPainter(self.viewport())
            painter.setPen(QColor("#9fb3c8"))
            painter.drawText(
                self.viewport().rect(),
                Qt.AlignmentFlag.AlignCenter,
                self._placeholder,
            )
            painter.end()
