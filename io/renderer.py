# -*- coding: utf-8 -*-
"""経路と起点・終点マーカーを QGIS メモリレイヤとして可視化.

- 距離 / 時間 各 3 経路 (最大 6 本) を別レイヤで追加
- 起点 (緑) / 終点 (赤) マーカーを別レイヤで追加
- 同一名の既存レイヤは上書き (再計算時にクリーンアップ)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional

from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QColor
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
)

from ..core.geom_cache import GeometryCache
from ..core.result import Route, RouteCollection


LOG_TAG = "RoutePlannerJP"
CRS_AUTHID = "EPSG:6668"


def _wkb_to_polylines(wkb_bytes) -> List[List[QgsPointXY]]:
    """WKB bytes → list[list[QgsPointXY]] を shapely 経由で堅牢に取り出す.

    QgsGeometry.fromWkb は PyQGIS バインディングの環境差で失敗することがある
    (実機で全件 fromwkb_fail を確認) ため、shapely.wkb.loads でパースして
    座標列を取り出し、QgsGeometry は座標から組み立てる。

    LineString / MultiLineString / GeometryCollection / 3D 座標に対応。
    """
    try:
        import shapely.wkb as _swkb
        geom = _swkb.loads(bytes(wkb_bytes))
    except Exception:
        return []

    parts: List[List[QgsPointXY]] = []
    gt = geom.geom_type
    if gt == "LineString":
        parts.append([QgsPointXY(c[0], c[1]) for c in geom.coords])
    elif gt == "MultiLineString":
        for line in geom.geoms:
            if len(line.coords) >= 2:
                parts.append([QgsPointXY(c[0], c[1]) for c in line.coords])
    elif gt == "GeometryCollection":
        for sub in geom.geoms:
            if sub.geom_type == "LineString":
                parts.append([QgsPointXY(c[0], c[1]) for c in sub.coords])
            elif sub.geom_type == "MultiLineString":
                for line in sub.geoms:
                    if len(line.coords) >= 2:
                        parts.append([QgsPointXY(c[0], c[1]) for c in line.coords])
    # 単点や空は除外
    return [p for p in parts if len(p) >= 2]

# レイヤ名規約 (再計算時の上書き判定に使用)
LAYER_GROUP_PREFIX = "RoutePlannerJP"
START_LAYER_NAME = f"{LAYER_GROUP_PREFIX} 起点"
END_LAYER_NAME = f"{LAYER_GROUP_PREFIX} 終点"


@dataclass
class _Style:
    color_hex: str
    width: float
    line_style: str = "solid"  # 'solid' / 'dash'


# 順位ごとのスタイル (PLUGIN_DESIGN §2.4.1 拡張)
# 距離は暖色、時間は寒色で区別。1 位太く、3 位細く。
_DISTANCE_STYLES = {
    1: _Style("#d62728", 1.2),   # 赤
    2: _Style("#ff7f0e", 0.9),   # 橙
    3: _Style("#ffbb78", 0.7),   # 薄橙
}
_TIME_STYLES = {
    1: _Style("#1f77b4", 1.2, "dash"),  # 濃青 (破線で距離と区別)
    2: _Style("#6baed6", 0.9, "dash"),
    3: _Style("#9ecae1", 0.7, "dash"),
}


def remove_route_layers(project: Optional[QgsProject] = None) -> int:
    """既存の RoutePlannerJP レイヤをすべて除去。"""
    project = project or QgsProject.instance()
    targets = [
        lyr for lyr in project.mapLayers().values()
        if lyr.name().startswith(LAYER_GROUP_PREFIX)
    ]
    for lyr in targets:
        project.removeMapLayer(lyr.id())
    return len(targets)


def render_route_collection(
    collection: RouteCollection,
    geom_cache: GeometryCache,
    project: Optional[QgsProject] = None,
) -> List[QgsVectorLayer]:
    """RouteCollection を QGIS プロジェクトに描画.

    Returns
    -------
    list[QgsVectorLayer] : 追加したレイヤの一覧 (上から順)
    """
    project = project or QgsProject.instance()
    # 既存を消去 (上書き運用)
    remove_route_layers(project)

    # GeometryCache を強制ロードして診断ログを出す (初回ロード時の情報を残す)
    try:
        _ = geom_cache.get_many([])
        diag = geom_cache.diagnostics()
        QgsMessageLog.logMessage(
            "GeometryCache 初期化: %s" % str(diag),
            LOG_TAG, Qgis.Info,
        )
    except Exception as e:  # noqa: BLE001
        QgsMessageLog.logMessage(
            "GeometryCache ロード失敗: %s" % e,
            LOG_TAG, Qgis.Critical,
        )

    added: List[QgsVectorLayer] = []

    # 正規順 (上→下) でレイヤを作成: 起点, 終点, 距離1-3, 時間1-3
    ordered: List[QgsVectorLayer] = []

    src_layer = _make_marker_layer(
        name=START_LAYER_NAME,
        lon=collection.src_lonlat[0],
        lat=collection.src_lonlat[1],
        color_hex="#2ca02c",  # 緑
        size_mm=4.5,
    )
    if src_layer is not None:
        ordered.append(src_layer)

    dst_layer = _make_marker_layer(
        name=END_LAYER_NAME,
        lon=collection.dst_lonlat[0],
        lat=collection.dst_lonlat[1],
        color_hex="#d62728",  # 赤
        size_mm=4.5,
    )
    if dst_layer is not None:
        ordered.append(dst_layer)

    for route in collection.distance_routes:
        lyr = _make_route_layer(route, geom_cache, _DISTANCE_STYLES.get(route.rank))
        if lyr is not None:
            ordered.append(lyr)
    for route in collection.time_routes:
        lyr = _make_route_layer(route, geom_cache, _TIME_STYLES.get(route.rank))
        if lyr is not None:
            ordered.append(lyr)

    # --- レイヤツリーへの安全な挿入 ---
    # clone/remove 方式はレジストリ同期ブリッジを誘発してレイヤを消すため使わない。
    # (1) addToLegend=False でレジストリにだけ登録、(2) insertLayer で所定位置に挿入。
    root = project.layerTreeRoot()
    for lyr in ordered:
        project.addMapLayer(lyr, False)  # ツリーには入れない
    for i, lyr in enumerate(ordered):
        root.insertLayer(i, lyr)  # 上から i 番目に挿入 (既存レイヤは下へ押し下げ)
        added.append(lyr)

    return added


# ---------------------------------------------------------------------
# 内部: レイヤ作成
# ---------------------------------------------------------------------
def _make_route_layer(
    route: Route,
    geom_cache: GeometryCache,
    style: Optional[_Style],
) -> Optional[QgsVectorLayer]:
    """1 経路を 1 つのメモリレイヤとして作成 (1 フィーチャ)."""
    if not route.edge_indices:
        QgsMessageLog.logMessage(
            "経路 %s: edge_indices が空" % route.label(),
            LOG_TAG, Qgis.Warning,
        )
        return None

    name = "%s %s" % (LAYER_GROUP_PREFIX, route.label())
    uri = "MultiLineString?crs=%s" % CRS_AUTHID
    layer = QgsVectorLayer(uri, name, "memory")
    if not layer.isValid():
        QgsMessageLog.logMessage(
            "%s レイヤ作成失敗" % name, LOG_TAG, Qgis.Critical,
        )
        return None

    pr = layer.dataProvider()
    pr.addAttributes([
        QgsField("rank", QVariant.Int),
        QgsField("objective", QVariant.String),
        QgsField("cost", QVariant.Double),
        QgsField("total_length_m", QVariant.Double),
        QgsField("total_time_s", QVariant.Double),
        QgsField("n_edges", QVariant.Int),
        QgsField("under_3m_ratio", QVariant.Double),
    ])
    layer.updateFields()

    # ジオメトリ収集 (各エッジ ← WKB → shapely → QgsPointXY)
    parts: list = []
    wkbs = geom_cache.get_many(route.edge_indices)

    # 診断カウンタ
    n_none = 0
    n_parse_fail = 0
    n_added = 0

    for wkb in wkbs:
        if wkb is None:
            n_none += 1
            continue
        sub_parts = _wkb_to_polylines(wkb)
        if not sub_parts:
            n_parse_fail += 1
            continue
        parts.extend(sub_parts)
        n_added += 1

    # 診断ログ (必ず出す → 問題発生時に追跡できる)
    QgsMessageLog.logMessage(
        "経路 %s: total=%d added=%d none=%d parse_fail=%d" % (
            route.label(), len(wkbs), n_added, n_none, n_parse_fail,
        ),
        LOG_TAG,
        Qgis.Warning if n_added == 0 else Qgis.Info,
    )

    if not parts:
        return None

    feat = QgsFeature(layer.fields())
    feat.setAttributes([
        int(route.rank),
        route.objective,
        float(route.cost),
        float(route.total_length_m),
        float(route.total_time_s),
        int(route.n_edges),
        float(route.under_3m_ratio),
    ])
    feat.setGeometry(QgsGeometry.fromMultiPolylineXY(parts))
    pr.addFeatures([feat])
    layer.updateExtents()

    if style is not None:
        _apply_line_style(layer, style)

    # 結果テーブルのクリックズーム用に geometry を保持
    route.geometry = feat.geometry()
    return layer


def _make_marker_layer(
    name: str,
    lon: float,
    lat: float,
    color_hex: str,
    size_mm: float = 4.0,
) -> Optional[QgsVectorLayer]:
    """単点マーカーのメモリレイヤ."""
    uri = "Point?crs=%s" % CRS_AUTHID
    layer = QgsVectorLayer(uri, name, "memory")
    if not layer.isValid():
        return None
    pr = layer.dataProvider()
    pr.addAttributes([QgsField("kind", QVariant.String)])
    layer.updateFields()

    feat = QgsFeature(layer.fields())
    feat.setAttributes([name])
    feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))
    pr.addFeatures([feat])
    layer.updateExtents()

    sym = QgsMarkerSymbol.createSimple({
        "name": "circle",
        "color": color_hex,
        "outline_color": "white",
        "outline_width": "0.6",
        "size": str(size_mm),
    })
    layer.setRenderer(QgsSingleSymbolRenderer(sym))
    return layer


def _apply_line_style(layer: QgsVectorLayer, style: _Style) -> None:
    """ラインレイヤにスタイルを適用."""
    props = {
        "color": style.color_hex,
        "width": str(style.width),
        "capstyle": "round",
        "joinstyle": "round",
    }
    if style.line_style == "dash":
        props["line_style"] = "dash"
    sym = QgsLineSymbol.createSimple(props)
    layer.setRenderer(QgsSingleSymbolRenderer(sym))
