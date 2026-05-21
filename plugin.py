# -*- coding: utf-8 -*-
"""RoutePlannerJP メインプラグインクラス.

QGIS の iface 経由でメニュー登録・ドックウィジェット制御を担当。
"""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QMenu


class RoutePlannerJPPlugin:
    """RoutePlannerJP プラグイン本体。"""

    PLUGIN_NAME = "RoutePlannerJP"
    MENU_LABEL = "RoutePlannerJPを開く"

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = Path(__file__).parent
        self.action: QAction | None = None
        self.submenu: QMenu | None = None
        self.submenu_action: QAction | None = None
        self.dock_widget = None  # type: ignore[assignment]

    # ------------------------------------------------------------------
    # QGIS が呼ぶライフサイクルメソッド
    # ------------------------------------------------------------------
    def initGui(self):  # noqa: N802 (QGIS API)
        """QGIS 起動時 (もしくはプラグイン有効化時) に呼ばれる。"""
        icon_path = self.plugin_dir / "resources" / "plugin_icon.png"
        icon = QIcon(str(icon_path)) if icon_path.exists() else QIcon()

        self.action = QAction(icon, self.MENU_LABEL, self.iface.mainWindow())
        self.action.triggered.connect(self.run)

        # 「プラグイン」メニュー > RoutePlannerJP > ルート計算を開く
        # iface.pluginMenu() は QGIS の「プラグイン」トップメニューを返す
        self.submenu = QMenu(self.PLUGIN_NAME, self.iface.pluginMenu())
        if icon_path.exists():
            self.submenu.setIcon(icon)
        self.submenu_action = self.iface.pluginMenu().addMenu(self.submenu)
        self.submenu.addAction(self.action)

        # ツールバーアイコンも追加 (素早いアクセス用)
        self.iface.addToolBarIcon(self.action)

    def unload(self):
        """プラグイン無効化時に呼ばれる。リソース解放。"""
        if self.action is not None:
            self.iface.removeToolBarIcon(self.action)
        if self.submenu_action is not None and self.submenu is not None:
            self.iface.pluginMenu().removeAction(self.submenu_action)
            self.submenu.deleteLater()
            self.submenu = None
            self.submenu_action = None
        self.action = None
        if self.dock_widget is not None:
            self.iface.removeDockWidget(self.dock_widget)
            self.dock_widget.deleteLater()
            self.dock_widget = None

    # ------------------------------------------------------------------
    # アクション
    # ------------------------------------------------------------------
    def run(self):
        """メニュー/ツールバーアイコンがクリックされたとき。"""
        if self.dock_widget is None:
            # 遅延インポート: QGIS の Qt が初期化された後に実行される必要があるため
            from .ui.dock_widget import RoutePlannerDockWidget

            self.dock_widget = RoutePlannerDockWidget(
                iface=self.iface,
                plugin_dir=self.plugin_dir,
            )
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock_widget)
        self.dock_widget.show()
        self.dock_widget.raise_()
