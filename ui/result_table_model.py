# -*- coding: utf-8 -*-
"""経路比較テーブル用 Qt モデル.

行: 距離1〜3 / 時間1〜3 (経路の有無に応じて可変)
列: 順位 / 総距離 / 総時間 / 国道 / 都道府県道 / 市区町村道等 / その他 / 3m未満率

PLUGIN_DESIGN §2.4.2 に準拠。
"""

from __future__ import annotations

from typing import List, Optional

from qgis.PyQt.QtCore import QAbstractTableModel, QModelIndex, Qt
from qgis.PyQt.QtGui import QColor, QBrush

from ..core.result import Route, RouteCollection


# 表示する N13_003 クラス (0 列目 = 順位、1列目 = 距離、2列目 = 時間、3-6 列目 = 分類別、7列目 = 3m未満率)
_CLASS_COLUMNS = [
    (1, "国道"),
    (2, "都道府県道"),
    (3, "市区町村道等"),
    (5, "その他"),
]

_HEADER_LABELS = [
    "順位",
    "総距離",
    "総時間",
    "国道",
    "都道府県道",
    "市区町村道等",
    "その他",
    "3m未満率",
]


# 順位ごとの強調色 (renderer.py の色と統一)
_DISTANCE_COLORS = {
    1: QColor("#d62728"),
    2: QColor("#ff7f0e"),
    3: QColor("#ffbb78"),
}
_TIME_COLORS = {
    1: QColor("#1f77b4"),
    2: QColor("#6baed6"),
    3: QColor("#9ecae1"),
}


def _row_color(route: Route) -> QColor:
    if route.objective == "distance":
        return _DISTANCE_COLORS.get(route.rank, QColor("#888"))
    return _TIME_COLORS.get(route.rank, QColor("#888"))


def _fmt_km(m: float) -> str:
    if m >= 1000.0:
        return "%.2f km" % (m / 1000.0)
    return "%.0f m" % m


def _fmt_time(s: float) -> str:
    s = int(round(s))
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    if h > 0:
        return "%d:%02d:%02d" % (h, m, sec)
    return "%d:%02d" % (m, sec)


def _fmt_pct(r: float) -> str:
    return "%.1f%%" % (r * 100.0)


class RouteTableModel(QAbstractTableModel):
    """RouteCollection を行に展開するテーブルモデル."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._routes: List[Route] = []

    # ------------------------------------------------------------------
    # データ更新
    # ------------------------------------------------------------------
    def set_collection(self, collection: Optional[RouteCollection]) -> None:
        self.beginResetModel()
        if collection is None:
            self._routes = []
        else:
            self._routes = list(collection.distance_routes) + list(collection.time_routes)
        self.endResetModel()

    def route_at(self, row: int) -> Optional[Route]:
        if 0 <= row < len(self._routes):
            return self._routes[row]
        return None

    # ------------------------------------------------------------------
    # QAbstractTableModel
    # ------------------------------------------------------------------
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._routes)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(_HEADER_LABELS)

    def headerData(self, section: int, orientation, role: int = Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            if 0 <= section < len(_HEADER_LABELS):
                return _HEADER_LABELS[section]
        else:
            return str(section + 1)
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        if row < 0 or row >= len(self._routes):
            return None
        route = self._routes[row]

        if role == Qt.DisplayRole:
            return self._cell_display(route, col)
        if role == Qt.TextAlignmentRole:
            return Qt.AlignRight | Qt.AlignVCenter if col > 0 else Qt.AlignCenter | Qt.AlignVCenter
        if role == Qt.ForegroundRole and col == 0:
            return QBrush(_row_color(route))
        if role == Qt.ToolTipRole and col == 0:
            return "目的: %s / 順位: %d / cost: %.2f" % (route.objective, route.rank, route.cost)
        return None

    @staticmethod
    def _cell_display(route: Route, col: int) -> str:
        if col == 0:
            return route.label()
        if col == 1:
            return _fmt_km(route.total_length_m)
        if col == 2:
            return _fmt_time(route.total_time_s)
        # 3..6: クラス別距離
        cls_index = col - 3
        if 0 <= cls_index < len(_CLASS_COLUMNS):
            cls_code, _ = _CLASS_COLUMNS[cls_index]
            v = route.length_by_class.get(cls_code, 0.0)
            return _fmt_km(v)
        if col == 7:
            return _fmt_pct(route.under_3m_ratio)
        return ""
