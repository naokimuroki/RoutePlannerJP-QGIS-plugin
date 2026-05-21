# -*- coding: utf-8 -*-
"""エッジフィルタ仕様と適用ロジック.

PLUGIN_DESIGN §2.3 に基づくフィルタ。UI からの接続は Phase 8 で行うが、
内部 API はここで提供しておき、GraphBuilder が利用する。

実データに基づく考慮事項 (DATA_SPEC §5.5):
  - class_flag: default 99.932% / other 0.068% / unknown 0件
  - type_flag : default 100% (UI 表示なし)
  - state_flag: default 100% (UI 表示なし)
  - width_flag: vehicle 53.5% / under_3m 46.5% / unknown 237件

UI 非表示のフラグ列も内部では走らせ続けることで、将来 N13 が更新されて
値域が広がった際の備えとする。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class FilterSpec:
    """エッジフィルタ仕様.

    各フラグについて「除外可能な値を含めるかどうか」のフラグ。
    UI 上のチェックボックスに 1:1 で対応する想定 (Phase 8 で接続)。
    """

    # class_flag (UI 表示)
    include_other_class: bool = True       # N13_003 = 5 (その他)

    # width_flag (UI 表示)
    include_under_3m: bool = True          # N13_006 = 1 (3m未満)
    include_unknown_width: bool = True     # N13_006 = 6 (不明、237件)

    # type_flag / state_flag (UI 非表示、実データに 'default' 以外なし)
    # 将来データ拡張時に備えて API は残すが、現状はオプション扱い
    include_other_state: bool = True       # state_flag == 'other'
    include_unknown_state: bool = True     # state_flag == 'unknown'
    include_unknown_type: bool = True      # type_flag == 'unknown'

    @classmethod
    def all_inclusive(cls) -> "FilterSpec":
        """全エッジを残す (Phase 3 デフォルト)。

        統計値が DATA_SPEC §4.3 の値 (21,416,503 エッジ等) と一致するか
        ユーザーが目視確認できる。
        """
        return cls()

    @classmethod
    def ui_default(cls) -> "FilterSpec":
        """UI のチェックボックス全 OFF に相当 (Phase 8 で使用)。

        車両走行可能な広め道路のみ。林業ユースケースでは「3m未満を含める」
        トグルを入れる用途が多い見込み。
        """
        return cls(
            include_other_class=False,
            include_under_3m=False,
            include_unknown_width=False,
            include_other_state=False,
            include_unknown_state=False,
            include_unknown_type=False,
        )

    def describe(self) -> str:
        """フィルタ状態を 1 行で要約 (ログ表示用)。"""
        parts = []
        if self.include_other_class:
            parts.append("class:other可")
        if self.include_under_3m:
            parts.append("3m未満可")
        if self.include_unknown_width:
            parts.append("幅員不明可")
        if not parts:
            return "標準 (UI default)"
        return " / ".join(parts)


def apply_edge_filter(edges_df: pd.DataFrame, spec: FilterSpec) -> np.ndarray:
    """フィルタを適用してブール mask を返す.

    Parameters
    ----------
    edges_df : pd.DataFrame
        少なくとも class_flag / type_flag / state_flag / width_flag を含むこと。
    spec : FilterSpec

    Returns
    -------
    np.ndarray (dtype=bool, shape=(len(edges_df),))
        True のエッジが残る。
    """
    n = len(edges_df)
    if n == 0:
        return np.zeros(0, dtype=bool)

    # class_flag: 'default' は常に残す。'other' は spec 次第。'unknown' は常に除外
    class_flag = edges_df["class_flag"].to_numpy()
    keep_class = (class_flag == "default")
    if spec.include_other_class:
        keep_class |= (class_flag == "other")

    # type_flag: 'default' は常に残す
    type_flag = edges_df["type_flag"].to_numpy()
    keep_type = (type_flag == "default")
    if spec.include_unknown_type:
        keep_type |= (type_flag == "unknown")

    # state_flag: 'default' は常に残す
    state_flag = edges_df["state_flag"].to_numpy()
    keep_state = (state_flag == "default")
    if spec.include_other_state:
        keep_state |= (state_flag == "other")
    if spec.include_unknown_state:
        keep_state |= (state_flag == "unknown")

    # width_flag: 'vehicle' は常に残す
    width_flag = edges_df["width_flag"].to_numpy()
    keep_width = (width_flag == "vehicle")
    if spec.include_under_3m:
        keep_width |= (width_flag == "under_3m")
    if spec.include_unknown_width:
        keep_width |= (width_flag == "unknown")

    return keep_class & keep_type & keep_state & keep_width
