# -*- coding: utf-8 -*-
"""データダウンロード用 QgsTask.

QGIS の TaskManager に登録してバックグラウンドで実行。UI スレッドをブロックしない。
"""

from __future__ import annotations

from typing import Optional

from qgis.core import Qgis, QgsMessageLog, QgsTask


class DownloadTask(QgsTask):
    """マスターデータをまとめてダウンロードするタスク。

    都道府県別の town_pos_* は対象外 (オンデマンドロード方式)。
    """

    LOG_TAG = "RoutePlannerJP"

    def __init__(self, downloader, cache):
        super().__init__("RoutePlannerJP データ更新", QgsTask.CanCancel)
        self.downloader = downloader
        self.cache = cache
        self.results: dict = {}
        self.error_messages: dict = {}

    # ------------------------------------------------------------------
    # QgsTask フック
    # ------------------------------------------------------------------
    def run(self) -> bool:
        """別スレッドで呼ばれる本処理。"""
        files = self.downloader.file_list()
        if not files:
            return True

        keys = list(files.keys())
        n = len(keys)

        for i, key in enumerate(keys):
            if self.isCanceled():
                return False
            rel_path = files[key]
            self._log("ダウンロード開始: %s (%s)" % (key, rel_path))

            def make_progress_cb(idx: int, total: int):
                # クロージャで idx をキャプチャ
                def cb(downloaded: int, total_size: int) -> None:
                    if total_size > 0:
                        file_frac = downloaded / total_size
                    else:
                        file_frac = 0.0
                    overall = 100.0 * (idx + file_frac) / total
                    # setProgress はワーカースレッドから呼んで問題ない
                    self.setProgress(overall)
                return cb

            status, msg = self.downloader.download_one(
                key=key,
                rel_path=rel_path,
                progress_cb=make_progress_cb(i, n),
                cancel_cb=self.isCanceled,
            )
            self.results[key] = status
            if msg:
                self.error_messages[key] = msg
            self._log("  → %s%s" % (status, " (%s)" % msg if msg else ""))

            if status == "cancelled":
                return False

        # 全件完了 (一部 failed があっても True で返し、結果は results で確認)
        return True

    def finished(self, ok: bool) -> None:
        """UI スレッドに戻った後で呼ばれる。"""
        if ok:
            n_updated = sum(1 for v in self.results.values() if v == "updated")
            n_cached = sum(1 for v in self.results.values() if v == "cached")
            n_failed = sum(1 for v in self.results.values() if v == "failed")
            self._log(
                "完了: 更新 %d, 未変更 %d, 失敗 %d" % (n_updated, n_cached, n_failed),
                level=Qgis.Success if n_failed == 0 else Qgis.Warning,
            )
        else:
            self._log("ダウンロード中断またはキャンセル", level=Qgis.Warning)

    # ------------------------------------------------------------------
    # ロギング
    # ------------------------------------------------------------------
    def _log(self, message: str, level: Optional[int] = None) -> None:
        if level is None:
            level = Qgis.Info
        QgsMessageLog.logMessage(message, self.LOG_TAG, level)
