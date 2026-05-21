# -*- coding: utf-8 -*-
"""経路結果を GeoPackage / Shapefile にエクスポート (Phase 10).

値は UI の結果テーブルと同じ整形で出力する:
  - 距離: km, 小数点2位の数値 (Double)
  - 時間: テキスト "時:分:秒" (String)
  - 3m未満率: %, 小数点1位の数値 (Double)
  - 道路分類別距離: km, 小数点2位 (Double)

各フィールドには UI 表示名と同じエイリアスを設定する (対応 GDAL/QGIS では
GeoPackage に書き出される)。Shapefile はフィールド名 10 文字制限のため短縮名。
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from qgis.PyQt.QtCore import QVariant
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransformContext,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsVectorFileWriter,
    QgsWkbTypes,
)

from ..core.geom_cache import GeometryCache
from ..core.result import Route, RouteCollection
from .renderer import _wkb_to_polylines


CRS_AUTHID = "EPSG:6668"

# (field_name<=10ascii, alias=UI表示名, QVariant型)
_FIELD_DEFS = [
    ("rank_label", "順位", QVariant.String),
    ("objective", "目的", QVariant.String),
    ("dist_km", "総距離 (km)", QVariant.Double),
    ("time_hms", "総時間", QVariant.String),
    ("kokudo_km", "国道 (km)", QVariant.Double),
    ("kendo_km", "都道府県道 (km)", QVariant.Double),
    ("shido_km", "市区町村道等 (km)", QVariant.Double),
    ("other_km", "その他 (km)", QVariant.Double),
    ("u3m_pct", "3m未満率 (%)", QVariant.Double),
]


def _fmt_hms(seconds: float) -> str:
    """秒 → "時:分:秒" テキスト (時間は常に表示)。"""
    s = int(round(seconds))
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    return "%d:%02d:%02d" % (h, m, sec)


def _km2(m: float) -> float:
    """メートル → km, 小数点2位に丸め。"""
    return round(m / 1000.0, 2)


def _build_fields() -> QgsFields:
    fields = QgsFields()
    for name, alias, typ in _FIELD_DEFS:
        f = QgsField(name, typ)
        try:
            f.setAlias(alias)  # 対応環境では GPKG に書き出される
        except Exception:  # noqa: BLE001
            pass
        fields.append(f)
    return fields


def export_routes(
    collection: RouteCollection,
    geom_cache: GeometryCache,
    out_path: str,
    fmt: str = "gpkg",
) -> Tuple[bool, str]:
    """経路を出力ファイルに書き出す。

    Returns
    -------
    (success, message)
    """
    routes = collection.all_routes()
    if not routes:
        return False, "出力対象の経路がありません"

    fields = _build_fields()
    crs = QgsCoordinateReferenceSystem(CRS_AUTHID)

    features = []
    for route in routes:
        geom = route.geometry
        if geom is None or (hasattr(geom, "isEmpty") and geom.isEmpty()):
            geom = _rebuild_geometry(route, geom_cache)
        if geom is None or geom.isEmpty():
            continue

        feat = QgsFeature(fields)
        feat.setAttributes([
            route.label(),                                  # rank_label "距離1位"
            route.objective,                                # objective
            _km2(route.total_length_m),                     # dist_km
            _fmt_hms(route.total_time_s),                   # time_hms
            _km2(route.length_by_class.get(1, 0.0)),        # kokudo_km
            _km2(route.length_by_class.get(2, 0.0)),        # kendo_km
            _km2(route.length_by_class.get(3, 0.0)),        # shido_km
            _km2(route.length_by_class.get(5, 0.0)),        # other_km
            round(route.under_3m_ratio * 100.0, 1),         # u3m_pct
        ])
        feat.setGeometry(geom)
        features.append(feat)

    if not features:
        return False, "ジオメトリを持つ経路がありませんでした"

    driver = "ESRI Shapefile" if fmt == "shp" else "GPKG"
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver
    options.fileEncoding = "UTF-8"
    if driver == "GPKG":
        options.layerName = "routes"

    try:
        writer = QgsVectorFileWriter.create(
            out_path,
            fields,
            QgsWkbTypes.MultiLineString,
            crs,
            QgsCoordinateTransformContext(),
            options,
        )
        if writer.hasError() != QgsVectorFileWriter.NoError:
            msg = writer.errorMessage()
            del writer
            return False, "書き出しエラー: %s" % msg
        for feat in features:
            writer.addFeature(feat)
        del writer  # フラッシュ
        return True, "%d 経路を書き出しました: %s" % (len(features), out_path)
    except Exception as e:  # noqa: BLE001
        return False, "エクスポート失敗: %s" % e


def _rebuild_geometry(route: Route, geom_cache: GeometryCache) -> Optional[QgsGeometry]:
    if not route.edge_indices:
        return None
    parts = []
    for wkb in geom_cache.get_many(route.edge_indices):
        if wkb is None:
            continue
        parts.extend(_wkb_to_polylines(wkb))
    if not parts:
        return None
    return QgsGeometry.fromMultiPolylineXY(parts)


def suggest_filename(fmt: str = "gpkg") -> str:
    ext = "shp" if fmt == "shp" else "gpkg"
    return "routeplannerjp_routes.%s" % ext
