# -*- coding: utf-8 -*-
"""国土地理院 XYZ タイルを背景レイヤとしてプロジェクトに追加.

PLUGIN_DESIGN §2.7.3 に基づき、初回起動時に淡色地図 (標準地図 pale) を追加。
既に同名レイヤがある場合は二重追加しない。
"""

from __future__ import annotations

from typing import Optional

from qgis.core import QgsProject, QgsRasterLayer


GSI_PALE_URL = (
    "type=xyz&"
    "url=https://cyberjapandata.gsi.go.jp/xyz/pale/%7Bz%7D/%7Bx%7D/%7By%7D.png&"
    "zmax=18&zmin=0"
)
GSI_PALE_LAYER_NAME = "国土地理院標準地図 (淡色)"


def ensure_gsi_pale_background(project: Optional[QgsProject] = None) -> Optional[QgsRasterLayer]:
    """国土地理院標準地図 (淡色) をプロジェクトに追加 (重複判定あり).

    レイヤツリー上の最終的な位置は呼び出し側で renderer.reorder_plugin_layers()
    を呼んで正規化する想定。本関数は登録のみ行う。

    Returns
    -------
    QgsRasterLayer or None
        追加または既存のレイヤ。失敗時は None。
    """
    project = project or QgsProject.instance()

    # 既存判定: 同名レイヤがあれば再利用
    for lyr in project.mapLayers().values():
        if lyr.name() == GSI_PALE_LAYER_NAME:
            return lyr  # type: ignore[return-value]

    layer = QgsRasterLayer(GSI_PALE_URL, GSI_PALE_LAYER_NAME, "wms")
    if not layer.isValid():
        return None
    project.addMapLayer(layer)
    return layer
