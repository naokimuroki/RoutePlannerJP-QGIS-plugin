# -*- coding: utf-8 -*-
"""座標直接入力ウィジェット.

緯度・経度の数値フィールド + 「適用」ボタン。形式チェック後、
pointEntered(lon, lat) シグナルで親に通知する。
"""

from __future__ import annotations

from typing import Optional

from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QDoubleValidator
from qgis.PyQt.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class CoordInputWidget(QWidget):
    """緯度・経度の手入力ウィジェット.

    Signals
    -------
    pointEntered(float, float) : (経度, 緯度) — EPSG:6668 想定
    """

    pointEntered = pyqtSignal(float, float)

    # 日本周辺の妥当性ガード (EPSG:6668 度)
    LON_MIN, LON_MAX = 122.0, 154.0
    LAT_MIN, LAT_MAX = 20.0, 46.0

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        row = QHBoxLayout()
        row.addWidget(QLabel("経度"))
        self.edit_lon = QLineEdit()
        self.edit_lon.setPlaceholderText("139.123456")
        v_lon = QDoubleValidator(self.LON_MIN, self.LON_MAX, 6, self.edit_lon)
        v_lon.setNotation(QDoubleValidator.StandardNotation)
        self.edit_lon.setValidator(v_lon)
        row.addWidget(self.edit_lon)

        row.addWidget(QLabel("緯度"))
        self.edit_lat = QLineEdit()
        self.edit_lat.setPlaceholderText("35.123456")
        v_lat = QDoubleValidator(self.LAT_MIN, self.LAT_MAX, 6, self.edit_lat)
        v_lat.setNotation(QDoubleValidator.StandardNotation)
        self.edit_lat.setValidator(v_lat)
        row.addWidget(self.edit_lat)

        self.btn_apply = QPushButton("適用")
        self.btn_apply.clicked.connect(self._on_apply)
        row.addWidget(self.btn_apply)

        outer.addLayout(row)

        self.message = QLabel("")
        self.message.setStyleSheet("color: #c0392b; font-size: 10pt;")
        self.message.setVisible(False)
        outer.addWidget(self.message)

    def _on_apply(self) -> None:
        lon_text = self.edit_lon.text().strip()
        lat_text = self.edit_lat.text().strip()
        if not lon_text or not lat_text:
            self._warn("経度・緯度の両方を入力してください")
            return
        try:
            lon = float(lon_text)
            lat = float(lat_text)
        except ValueError:
            self._warn("数値形式が不正です")
            return
        if not (self.LON_MIN <= lon <= self.LON_MAX):
            self._warn("経度は %g 〜 %g の範囲で指定してください" % (self.LON_MIN, self.LON_MAX))
            return
        if not (self.LAT_MIN <= lat <= self.LAT_MAX):
            self._warn("緯度は %g 〜 %g の範囲で指定してください" % (self.LAT_MIN, self.LAT_MAX))
            return
        self.message.setVisible(False)
        self.pointEntered.emit(lon, lat)

    def _warn(self, msg: str) -> None:
        self.message.setText(msg)
        self.message.setVisible(True)

    def set_value(self, lon: float, lat: float) -> None:
        """外部から値をセット (例: マップクリック後の表示同期)."""
        self.edit_lon.setText("%.6f" % lon)
        self.edit_lat.setText("%.6f" % lat)
        self.message.setVisible(False)

    def clear(self) -> None:
        self.edit_lon.clear()
        self.edit_lat.clear()
        self.message.setVisible(False)
