# -*- coding: utf-8 -*-
"""ローカルキャッシュ管理.

~/.routeplannerjp/data/ 配下に Parquet/CSV ファイルを保存し、ファイルの
存在・サイズ・最終更新日時を確認できる。
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Dict, Union


class DataCache:
    """キャッシュディレクトリを管理するクラス。

    Parameters
    ----------
    cache_dir : Path or str
        キャッシュ用ディレクトリ。``~`` は展開される。
    file_map : dict[str, str]
        キー → ローカルファイル名 (basename) の対応表。
        例: ``{"edges": "edges_with_travel_time.parquet", ...}``
    """

    def __init__(self, cache_dir: Union[str, Path], file_map: Dict[str, str]):
        if isinstance(cache_dir, str):
            cache_dir = Path(os.path.expanduser(cache_dir))
        else:
            cache_dir = Path(os.path.expanduser(str(cache_dir)))
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.file_map = dict(file_map)

    # ------------------------------------------------------------------
    # パス取得
    # ------------------------------------------------------------------
    def path_for(self, key: str) -> Path:
        """キーに対応するキャッシュファイルのパスを返す (存在しなくても返す)。"""
        if key not in self.file_map:
            raise KeyError("Unknown cache key: %s" % key)
        return self.cache_dir / self.file_map[key]

    def exists(self, key: str) -> bool:
        return self.path_for(key).exists()

    # ------------------------------------------------------------------
    # 状態取得
    # ------------------------------------------------------------------
    def summary(self) -> Dict[str, dict]:
        """各ファイルの存在情報を辞書で返す。"""
        result: Dict[str, dict] = {}
        for key, fname in self.file_map.items():
            p = self.cache_dir / fname
            if p.exists():
                stat = p.stat()
                result[key] = {
                    "exists": True,
                    "filename": fname,
                    "size_bytes": stat.st_size,
                    "size_mb": stat.st_size / (1024.0 * 1024.0),
                    "mtime_iso": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                }
            else:
                result[key] = {
                    "exists": False,
                    "filename": fname,
                }
        return result

    def total_size_bytes(self) -> int:
        """キャッシュ済みファイルの総容量 [bytes]."""
        total = 0
        for key in self.file_map:
            p = self.path_for(key)
            if p.exists():
                total += p.stat().st_size
        return total

    def total_size_mb(self) -> float:
        return self.total_size_bytes() / (1024.0 * 1024.0)

    def is_complete(self) -> bool:
        """全ファイルがキャッシュに揃っているか。"""
        return all(self.exists(k) for k in self.file_map)
