# -*- coding: utf-8 -*-
"""経路結果データクラス.

Router が生成し、RouteTask / Renderer / ResultTableModel / Exporter が消費する。
QGIS API には依存しない (geometry は Phase 6 で renderer が設定する)。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Dict


@dataclass
class Route:
    """単一経路.

    Attributes
    ----------
    objective : str
        "distance" または "time"
    rank : int
        1, 2, 3 (1 が最良)
    cost : float
        最適化された目的関数の値 (距離 m または時間 s)
    node_sequence : list[int]
        局所ノード ID 列 (src から dst まで)
    edge_indices : list[int]
        各セグメントの edges_df 行 idx 列 (len = len(node_sequence) - 1)
    total_length_m : float
    total_time_s : float
    length_by_class : dict[int, float]
        N13_003 (道路分類コード) → 距離合計 [m]
    under_3m_length_m : float
    under_3m_ratio : float
        全長に対する 3m 未満区間の比率
    """

    objective: str
    rank: int
    cost: float
    node_sequence: List[int]
    edge_indices: List[int]
    total_length_m: float = 0.0
    total_time_s: float = 0.0
    length_by_class: Dict[int, float] = field(default_factory=dict)
    under_3m_length_m: float = 0.0
    under_3m_ratio: float = 0.0
    # 描画用 QgsGeometry (Renderer が設定)。core 層からは Any 扱い。
    geometry: Optional[object] = None

    @property
    def n_edges(self) -> int:
        return len(self.edge_indices)

    @property
    def total_length_km(self) -> float:
        return self.total_length_m / 1000.0

    @property
    def total_time_min(self) -> float:
        return self.total_time_s / 60.0

    def label(self) -> str:
        """表示用ラベル。"""
        obj_label = "距離" if self.objective == "distance" else "時間"
        return "%s%d位" % (obj_label, self.rank)


@dataclass
class RouteCollection:
    """1 回の経路計算で得られた全ルートの集合.

    Attributes
    ----------
    distance_routes : list[Route]
        距離最小の上位 k 経路 (rank=1, 2, 3)
    time_routes : list[Route]
        時間最小の上位 k 経路 (rank=1, 2, 3)
    src_local, dst_local : int
        起点・終点の局所ノード ID
    src_lonlat, dst_lonlat : tuple[float, float]
        起点・終点の (経度, 緯度) — マーカー描画用
    bbox_used : tuple[float, float, float, float]
        実際に使われた検索 bbox (min_lon, min_lat, max_lon, max_lat)
    calc_time_s : float
        計算所要時間 (秒)
    """

    distance_routes: List[Route] = field(default_factory=list)
    time_routes: List[Route] = field(default_factory=list)
    src_local: int = -1
    dst_local: int = -1
    src_lonlat: tuple = (0.0, 0.0)
    dst_lonlat: tuple = (0.0, 0.0)
    bbox_used: tuple = (0.0, 0.0, 0.0, 0.0)
    calc_time_s: float = 0.0

    def all_routes(self) -> List[Route]:
        return list(self.distance_routes) + list(self.time_routes)

    def is_empty(self) -> bool:
        return not self.distance_routes and not self.time_routes


class NoRouteError(RuntimeError):
    """経路が存在しないとき投げられる。"""

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind  # 'different_component' / 'bbox_disconnected' / 'unreachable'
