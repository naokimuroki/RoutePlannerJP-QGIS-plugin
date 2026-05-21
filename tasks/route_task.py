# -*- coding: utf-8 -*-
"""経路計算用 QgsTask.

Router.find_routes() をバックグラウンドスレッドで実行し、結果を Qt シグナル
で UI スレッドに通知する。
"""

from __future__ import annotations

from typing import Optional

from qgis.PyQt.QtCore import pyqtSignal
from qgis.core import Qgis, QgsMessageLog, QgsTask

from ..core.result import NoRouteError, RouteCollection
from ..core.router import Router


class RouteTask(QgsTask):
    """Router.find_routes() を非同期実行.

    Signals
    -------
    statusMessage(str) : 段階別メッセージ
    """

    LOG_TAG = "RoutePlannerJP"

    statusMessage = pyqtSignal(str)

    def __init__(self, router: Router, src_local: int, dst_local: int,
                 forbidden_nodes=None):
        super().__init__("RoutePlannerJP 経路計算", QgsTask.CanCancel)
        self.router = router
        self.src_local = int(src_local)
        self.dst_local = int(dst_local)
        self.forbidden_nodes = forbidden_nodes
        self.result: Optional[RouteCollection] = None
        self.error_message: Optional[str] = None
        self.error_kind: Optional[str] = None  # NoRouteError.kind
        self._last_status: str = ""

    def run(self) -> bool:
        try:
            def progress_cb(pct: float, msg: str) -> None:
                self.setProgress(pct)
                if msg != self._last_status:
                    self._last_status = msg
                    self.statusMessage.emit(msg)

            self.result = self.router.find_routes(
                src_local=self.src_local,
                dst_local=self.dst_local,
                forbidden_nodes_local=self.forbidden_nodes,
                progress_cb=progress_cb,
                cancel_cb=self.isCanceled,
            )
            return self.result is not None and not self.result.is_empty()
        except NoRouteError as e:
            self.error_message = str(e)
            self.error_kind = e.kind
            self._log("経路なし (%s): %s" % (e.kind, e), level=Qgis.Warning)
            return False
        except Exception as e:  # noqa: BLE001
            self.error_message = "%s: %s" % (type(e).__name__, e)
            self.error_kind = "unexpected"
            self._log("経路計算エラー: %s" % self.error_message, level=Qgis.Critical)
            return False

    def finished(self, ok: bool) -> None:
        if ok and self.result is not None:
            d = self.result.distance_routes
            t = self.result.time_routes
            self._log(
                "経路計算完了: 距離 %d 経路 / 時間 %d 経路 / %.2fs"
                % (len(d), len(t), self.result.calc_time_s),
                level=Qgis.Success,
            )
        elif self.isCanceled():
            self._log("経路計算キャンセル", level=Qgis.Warning)
        else:
            kind = self.error_kind or "unknown"
            self._log(
                "経路計算失敗 (%s): %s" % (kind, self.error_message or "(原因不明)"),
                level=Qgis.Warning,
            )

    def _log(self, message: str, level: Optional[int] = None) -> None:
        if level is None:
            level = Qgis.Info
        QgsMessageLog.logMessage(message, self.LOG_TAG, level)
