# -*- coding: utf-8 -*-
"""マップクリックによる起点・終点選択.

QgsMapToolEmitPoint を継承し、クリックすると EPSG:6668 に変換した
(lon, lat) を pointSelected シグナルで発火する。
"""

from __future__ import annotations

from typing import Optional

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QCursor
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsPointXY,
    QgsProject,
)
from qgis.gui import QgsMapToolEmitPoint


# プラグイン内部座標系 (N13/ABR と同一)
INTERNAL_CRS_AUTHID = "EPSG:6668"


class MapClickSelector(QgsMapToolEmitPoint):
    """マップキャンバスをクリック → (lon, lat) を発火.

    Signals
    -------
    pointSelected(float, float) : (経度, 緯度) — EPSG:6668
    """

    pointSelected = pyqtSignal(float, float)

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.setCursor(QCursor(Qt.CrossCursor))
        self._target_crs = QgsCoordinateReferenceSystem(INTERNAL_CRS_AUTHID)

    def canvasReleaseEvent(self, event):
        """マウスリリース時に座標を取り出して emit."""
        # toMapCoordinates は canvas の destinationCrs() 系で点を返す
        map_pt: QgsPointXY = self.toMapCoordinates(event.pos())
        src_crs = self.canvas.mapSettings().destinationCrs()

        if src_crs.isValid() and src_crs != self._target_crs:
            try:
                tr = QgsCoordinateTransform(src_crs, self._target_crs, QgsProject.instance())
                transformed = tr.transform(map_pt)
                lon, lat = transformed.x(), transformed.y()
            except Exception:
                # 変換失敗時は元値を使う (緊急回避)
                lon, lat = map_pt.x(), map_pt.y()
        else:
            lon, lat = map_pt.x(), map_pt.y()

        self.pointSelected.emit(float(lon), float(lat))

    def deactivate(self):
        """ツール非アクティブ化時にカーソルを戻す."""
        super().deactivate()
