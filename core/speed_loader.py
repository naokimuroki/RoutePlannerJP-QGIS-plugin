# -*- coding: utf-8 -*-
"""road_speeds.yaml ローダ.

実際の speed_kmh / travel_time_s 値は step 08 で Parquet に焼き込み済みのため、
プラグイン実行時には再計算しない。本モジュールは主に UI 用ラベル
(class_labels, width_labels, state_labels) の取得経路を提供する。

Phase 6 以降 (結果テーブル、フィルタ UI) で利用される想定。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional, Union

import yaml


def load_speed_table(path: Union[str, Path]) -> dict:
    """YAML ファイルを辞書として読み込む。"""
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError("road_speeds.yaml のトップレベルは辞書である必要があります")
    return data


class SpeedTable:
    """road_speeds.yaml の薄いラッパー (ラベル取得が主目的)。"""

    def __init__(self, data: dict):
        self.data = data
        self._class_labels: Dict[int, str] = self._normalize_int_keys(
            data.get("class_labels", {})
        )
        self._width_labels: Dict[int, str] = self._normalize_int_keys(
            data.get("width_labels", {})
        )
        self._state_labels: Dict[int, str] = self._normalize_int_keys(
            data.get("state_labels", {})
        )
        self._base_speed: Dict[int, float] = {
            int(k): float(v) for k, v in data.get("base_speed_kmh", {}).items()
        }
        self._width_factor: Dict[int, float] = {
            int(k): float(v) for k, v in data.get("width_factor", {}).items()
        }

    @staticmethod
    def _normalize_int_keys(d: dict) -> Dict[int, str]:
        out: Dict[int, str] = {}
        for k, v in d.items():
            try:
                out[int(k)] = str(v)
            except (TypeError, ValueError):
                # 整数化できないキーはスキップ
                continue
        return out

    # ------------------------------------------------------------------
    # ラベル取得
    # ------------------------------------------------------------------
    def class_label(self, code: Optional[int]) -> str:
        if code is None:
            return ""
        return self._class_labels.get(int(code), str(code))

    def width_label(self, code: Optional[int]) -> str:
        if code is None:
            return ""
        return self._width_labels.get(int(code), str(code))

    def state_label(self, code: Optional[int]) -> str:
        if code is None:
            return ""
        return self._state_labels.get(int(code), str(code))

    # ------------------------------------------------------------------
    # 参考: 速度計算 (実行時に使うことは想定していない)
    # ------------------------------------------------------------------
    def compute_speed_kmh(self, n13_003: int, n13_006: int) -> float:
        """N13_003 × N13_006 から想定速度を計算 (参考用)。"""
        fallback = self.data.get("fallback", {})
        base = self._base_speed.get(
            int(n13_003),
            float(fallback.get("speed_kmh_when_missing", 20)),
        )
        factor = self._width_factor.get(
            int(n13_006),
            float(fallback.get("width_factor_when_missing", 0.7)),
        )
        return base * factor

    # ------------------------------------------------------------------
    # コンストラクタ
    # ------------------------------------------------------------------
    @classmethod
    def from_path(cls, path: Union[str, Path]) -> "SpeedTable":
        return cls(load_speed_table(path))
