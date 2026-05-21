# -*- coding: utf-8 -*-
"""座標 → 最寄り局所ノードへのスナップ.

GraphBuilder の cKDTree を使い、500m 閾値を超えるクリックには警告を返す。
緯度経度 (EPSG:6668 / WGS84) の度単位でクエリし、概算でメートル換算する。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np


# 緯度 35° 付近の 1 度あたりの距離 (m)。実用上 30-40° で大きく変わらない。
METERS_PER_DEG_LAT = 111_000.0


def deg_to_meters(distance_deg: float, lat_deg: float) -> float:
    """ユークリッド度距離をメートルに概算変換 (緯度 lat_deg 付近)."""
    cos_lat = float(np.cos(np.radians(lat_deg)))
    # 経度方向と緯度方向の平均係数で換算 (厳密性より UI 表示用)
    mpd_lon = METERS_PER_DEG_LAT * cos_lat
    mpd = (METERS_PER_DEG_LAT + mpd_lon) / 2.0
    return float(distance_deg) * mpd


@dataclass
class SnapResult:
    """スナップ結果。"""

    local_id: int           # 局所ノード ID (失敗時は -1)
    distance_m: float       # クエリ点から最寄りノードまでの距離 (概算 m)
    within_threshold: bool  # 閾値内かどうか
    query_lon: float
    query_lat: float
    snapped_lon: float
    snapped_lat: float

    @property
    def ok(self) -> bool:
        return self.local_id >= 0 and self.within_threshold


class Snapper:
    """GraphBuilder にぶら下がる薄いスナップヘルパ.

    Parameters
    ----------
    graph_builder : GraphBuilder
        is_built=True であること。
    threshold_m : float
        この距離を超えたクリックは警告 (デフォルト 500m, PLUGIN_DESIGN §2.2)。
    """

    DEFAULT_THRESHOLD_M = 500.0

    def __init__(self, graph_builder, threshold_m: float = DEFAULT_THRESHOLD_M):
        self.gb = graph_builder
        self.threshold_m = float(threshold_m)

    def snap(self, lon: float, lat: float) -> SnapResult:
        """指定座標を最寄り局所ノードにスナップ.

        Returns
        -------
        SnapResult
        """
        if not self.gb.is_built or self.gb.kdtree is None or self.gb.nodes_df is None:
            return SnapResult(-1, float("inf"), False, lon, lat, lon, lat)

        local_id, dist_deg = self.gb.nearest_node(lon, lat)
        # 緯度経度のユークリッド距離 → 概算 m に変換
        dist_m = deg_to_meters(dist_deg, lat)

        snapped_x = float(self.gb.nodes_df.iloc[local_id]["x"])
        snapped_y = float(self.gb.nodes_df.iloc[local_id]["y"])
        within = dist_m <= self.threshold_m
        return SnapResult(
            local_id=local_id,
            distance_m=dist_m,
            within_threshold=within,
            query_lon=lon,
            query_lat=lat,
            snapped_lon=snapped_x,
            snapped_lat=snapped_y,
        )

    def component_of(self, local_id: int) -> Optional[int]:
        """ノードの連結成分 ID を返す (グラフ未構築なら None)."""
        if not self.gb.is_built or self.gb.component_labels is None:
            return None
        if local_id < 0 or local_id >= len(self.gb.component_labels):
            return None
        return int(self.gb.component_labels[local_id])

    def reachable(self, src_local: int, dst_local: int) -> bool:
        """連結成分が同じか判定 (経路計算前のショートサーキット)."""
        sc = self.component_of(src_local)
        dc = self.component_of(dst_local)
        return sc is not None and dc is not None and sc == dc
