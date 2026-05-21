# -*- coding: utf-8 -*-
"""RoutePlannerJP plugin entry point.

QGIS が起動時に classFactory(iface) を呼び出して、プラグインインスタンスを取得する。
"""

from __future__ import annotations


def classFactory(iface):  # noqa: N802 (QGIS API 規約により camelCase が必要)
    """Return a new plugin instance.

    Parameters
    ----------
    iface : qgis.gui.QgisInterface
        QGIS が提供するインタフェース。メニュー追加・ドック表示等に使う。
    """
    # plugin.py は実行時にのみインポート (起動時間短縮 + テスト容易)
    from .plugin import RoutePlannerJPPlugin

    return RoutePlannerJPPlugin(iface)
