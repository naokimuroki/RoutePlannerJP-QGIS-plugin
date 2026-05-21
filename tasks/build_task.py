# -*- coding: utf-8 -*-
"""グラフ構築用 QgsTask.

GraphBuilder.build() を QGIS のバックグラウンドスレッドで実行する。
進捗率と段階別ステータス文字列を Qt シグナルで UI スレッドに通知する。
"""

from __future__ import annotations

from typing import Optional

from qgis.PyQt.QtCore import pyqtSignal
from qgis.core import Qgis, QgsMessageLog, QgsTask

from ..core.filter import FilterSpec
from ..core.graph_builder import GraphBuilder


class BuildTask(QgsTask):
    """GraphBuilder.build() を非同期実行するタスク.

    Qt シグナル:
      - ``progressChanged(double)`` : QgsTask 標準。setProgress 連動。
      - ``statusMessage(str)`` : 段階別ステータス文字列 (例: 「CSR (距離) 構築中...」)。
      - ``taskCompleted`` / ``taskTerminated`` : QgsTask 標準。
    """

    LOG_TAG = "RoutePlannerJP"

    # 段階別ステータス通知用 (PyQt がスレッド境界を自動でハンドルする)
    statusMessage = pyqtSignal(str)

    def __init__(
        self,
        graph_builder: GraphBuilder,
        filter_spec: Optional[FilterSpec] = None,
    ):
        super().__init__("RoutePlannerJP グラフ構築", QgsTask.CanCancel)
        self.graph_builder = graph_builder
        self.filter_spec = filter_spec
        self.error_message: Optional[str] = None
        self.completed_ok: bool = False
        self._last_status: str = ""

    # ------------------------------------------------------------------
    # QgsTask フック
    # ------------------------------------------------------------------
    def run(self) -> bool:
        """ワーカースレッドで呼ばれる本処理。"""
        try:
            def progress_cb(pct: float, msg: str) -> None:
                # setProgress は QgsTask の標準 API、スレッド安全
                self.setProgress(pct)
                # ステータス文字列が変わったときだけ emit (シグナル抑制)
                if msg != self._last_status:
                    self._last_status = msg
                    self.statusMessage.emit(msg)

            ok = self.graph_builder.build(
                filter_spec=self.filter_spec,
                progress_cb=progress_cb,
                cancel_cb=self.isCanceled,
            )
            self.completed_ok = bool(ok)
            return self.completed_ok

        except Exception as e:  # noqa: BLE001
            self.error_message = "%s: %s" % (type(e).__name__, e)
            self._log(
                "グラフ構築エラー: %s" % self.error_message,
                level=Qgis.Critical,
            )
            # 中途状態を残さない
            try:
                self.graph_builder.reset()
            except Exception:  # noqa: BLE001
                pass
            return False

    def finished(self, ok: bool) -> None:
        """UI スレッドに戻った後に呼ばれる。ログ出力のみ (UI 更新はシグナル経由)。"""
        if ok and self.completed_ok:
            s = self.graph_builder.stats
            self._log(
                "グラフ構築完了: ノード %d / エッジ %d / 連結成分 %d / "
                "最大連結成分 %d (%.2f%%) / %.2fs"
                % (
                    s.n_nodes_used,
                    s.n_edges_kept,
                    s.n_components,
                    s.largest_component_size,
                    s.largest_component_ratio * 100.0,
                    s.build_time_s,
                ),
                level=Qgis.Success,
            )
            # 各ステージのタイミングも debug 用に出力
            if s.peak_stages:
                stage_str = ", ".join(
                    "%s=%.2fs" % (name, dt) for name, dt in s.peak_stages
                )
                self._log("ステージ別所要: %s" % stage_str, level=Qgis.Info)
        elif self.isCanceled():
            self._log("グラフ構築がキャンセルされました", level=Qgis.Warning)
        else:
            self._log(
                "グラフ構築失敗: %s" % (self.error_message or "(原因不明)"),
                level=Qgis.Warning,
            )

    # ------------------------------------------------------------------
    # ロギング
    # ------------------------------------------------------------------
    def _log(self, message: str, level: Optional[int] = None) -> None:
        if level is None:
            level = Qgis.Info
        QgsMessageLog.logMessage(message, self.LOG_TAG, level)
