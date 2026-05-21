# -*- coding: utf-8 -*-
"""通行不能ポリゴンによるノード除外 (Phase 9).

PLUGIN_DESIGN §2.3.4 の簡易版。ポリゴン内に入る「ノード」を通行不可として
Router に渡し、そのノードを通る経路を除外する。

設計判断:
  - 厳密なエッジ-ポリゴン交差判定は 21M エッジのジオメトリ走査が必要で重い。
  - ノード座標 (gd.nodes_df の x/y) に対する点-内包判定は KDTree/ベクトル化で高速。
  - ポリゴン内ノードを「通行不可」にすれば、その地点を経由する経路は排除される。
  - 限界: 2 つの外側ノードを結ぶ長大エッジがポリゴンを「跨ぐ」場合は捕捉できない
    (DATA_SPEC §6.2 の最大 12km エッジ等)。通常の通行止めエリアでは実用上問題なし。
"""

from __future__ import annotations

from typing import List, Optional

import numpy as np


def nodes_in_polygons(
    graph_builder,
    polygon_shapes: List[object],
) -> np.ndarray:
    """ポリゴン (shapely geometry のリスト) の内部に入る局所ノード ID 配列を返す.

    Parameters
    ----------
    graph_builder : GraphBuilder (is_built=True)
    polygon_shapes : list[shapely.geometry.Polygon/MultiPolygon]
        既に EPSG:6668 に変換済みであること。

    Returns
    -------
    np.ndarray(int32) : ポリゴン内に入る局所ノード ID
    """
    if not graph_builder.is_built or graph_builder.nodes_df is None:
        return np.zeros(0, dtype=np.int32)
    if not polygon_shapes:
        return np.zeros(0, dtype=np.int32)

    from shapely.geometry import MultiPolygon
    from shapely.ops import unary_union
    from shapely.prepared import prep

    union = unary_union(polygon_shapes)
    if union.is_empty:
        return np.zeros(0, dtype=np.int32)

    coords = graph_builder.nodes_df[["x", "y"]].to_numpy()
    minx, miny, maxx, maxy = union.bounds

    # bbox で粗くプレフィルタ (ベクトル化、高速)
    in_bbox = (
        (coords[:, 0] >= minx) & (coords[:, 0] <= maxx)
        & (coords[:, 1] >= miny) & (coords[:, 1] <= maxy)
    )
    candidate_ids = np.where(in_bbox)[0]
    if len(candidate_ids) == 0:
        return np.zeros(0, dtype=np.int32)

    # 候補ノードだけ厳密に内包判定 (prepared geometry で高速化)
    prepared = prep(union)
    from shapely.geometry import Point
    inside = []
    for nid in candidate_ids:
        x, y = coords[nid, 0], coords[nid, 1]
        if prepared.contains(Point(x, y)):
            inside.append(nid)

    return np.array(inside, dtype=np.int32)


def extract_polygon_shapes_from_layer(
    qgis_layer,
    selected_only: bool = False,
    target_crs_authid: str = "EPSG:6668",
) -> List[object]:
    """QGIS ポリゴンレイヤから shapely ジオメトリのリストを取り出す.

    CRS をターゲット (EPSG:6668) に変換する。QGIS API を使うため、UI スレッド/
    プラグイン本体から呼ばれる想定 (core 層だが QGIS 依存を許容)。

    Returns
    -------
    list[shapely geometry]
    """
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
    )
    import shapely.wkb as swkb

    target_crs = QgsCoordinateReferenceSystem(target_crs_authid)
    src_crs = qgis_layer.crs()
    do_transform = src_crs.isValid() and src_crs != target_crs
    if do_transform:
        xform = QgsCoordinateTransform(src_crs, target_crs, QgsProject.instance())

    shapes = []
    if selected_only:
        features = qgis_layer.selectedFeatures()
    else:
        features = qgis_layer.getFeatures()

    for feat in features:
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            continue
        if do_transform:
            geom = QgsGeometry(geom)  # コピー
            geom.transform(xform)
        try:
            wkb = bytes(geom.asWkb())
            shp = swkb.loads(wkb)
            if not shp.is_empty:
                shapes.append(shp)
        except Exception:
            continue
    return shapes


# QgsGeometry を遅延 import (上の関数内でのみ使用)
try:
    from qgis.core import QgsGeometry  # noqa: E402
except Exception:  # pragma: no cover
    QgsGeometry = None  # type: ignore
