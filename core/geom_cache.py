# -*- coding: utf-8 -*-
"""Geometry 遅延ロード + キャッシュ.

GeoParquet からエッジ ジオメトリを WKB bytes として取り出してキャッシュする。
最新の geopandas は GeoParquet を WKB / GeoArrow native の 2 通りでエンコード
する可能性があるため、``geopandas.read_parquet`` → ``to_wkb()`` のルートで
読み込み、エンコーディング差を吸収する。

戦略:
  - 初回呼び出し時に geometry 列だけを読み込み (~30-60s, 数百 MB)
  - その後はメモリキャッシュで O(1) 取得
  - メモリを解放したい場合は clear()
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List, Optional, Union


class GeometryCache:
    """edges_df 行 idx → WKB bytes のキャッシュ.

    Notes
    -----
    edges_df の行 idx は GraphBuilder の dedup 後インデックス。
    `dedup_to_orig` 配列で「dedup 後行 idx → Parquet 上の元行 idx」を渡す。
    """

    def __init__(
        self,
        edges_parquet_path: Union[str, Path],
        dedup_to_orig: Optional[Iterable[int]] = None,
        geometry_column: str = "geometry",
    ):
        self.parquet_path = Path(edges_parquet_path)
        self.geometry_column = geometry_column
        self._dedup_to_orig: Optional[list] = (
            list(dedup_to_orig) if dedup_to_orig is not None else None
        )
        self._wkb_by_dedup_idx: Dict[int, bytes] = {}
        self._all_loaded: bool = False
        # 診断情報 (UI 側でログ表示するため)
        self._diag: Dict[str, object] = {}

    # ------------------------------------------------------------------
    # メイン API
    # ------------------------------------------------------------------
    def get(self, dedup_idx: int) -> Optional[bytes]:
        if dedup_idx in self._wkb_by_dedup_idx:
            return self._wkb_by_dedup_idx[dedup_idx]
        self._ensure_loaded()
        return self._wkb_by_dedup_idx.get(dedup_idx)

    def get_many(self, dedup_indices: Iterable[int]) -> List[Optional[bytes]]:
        self._ensure_loaded()
        return [self._wkb_by_dedup_idx.get(int(i)) for i in dedup_indices]

    def clear(self) -> None:
        self._wkb_by_dedup_idx.clear()
        self._all_loaded = False
        self._diag.clear()

    def n_cached(self) -> int:
        return len(self._wkb_by_dedup_idx)

    def diagnostics(self) -> Dict[str, object]:
        """直近のロード状況に関する診断情報。"""
        return dict(self._diag)

    # ------------------------------------------------------------------
    # 内部: 一括ロード (geopandas 経由)
    # ------------------------------------------------------------------
    def _ensure_loaded(self) -> None:
        if self._all_loaded:
            return

        wkbs, source = self._load_wkbs_robust()
        n_wkb = len(wkbs)
        self._diag = {
            "source": source,
            "n_wkb": n_wkb,
            "first_wkb_bytes": (
                len(wkbs[0]) if (n_wkb > 0 and isinstance(wkbs[0], (bytes, bytearray))) else None
            ),
            "first_wkb_type": (
                type(wkbs[0]).__name__ if n_wkb > 0 else None
            ),
        }

        if self._dedup_to_orig is None:
            for i, wkb in enumerate(wkbs):
                if isinstance(wkb, (bytes, bytearray)):
                    self._wkb_by_dedup_idx[i] = bytes(wkb)
        else:
            n_mapped = 0
            for dedup_idx, orig_row in enumerate(self._dedup_to_orig):
                orig_row = int(orig_row)
                if 0 <= orig_row < n_wkb:
                    wkb = wkbs[orig_row]
                    if isinstance(wkb, (bytes, bytearray)):
                        self._wkb_by_dedup_idx[dedup_idx] = bytes(wkb)
                        n_mapped += 1
            self._diag["n_mapped"] = n_mapped
            self._diag["n_dedup"] = len(self._dedup_to_orig)

        self._all_loaded = True

    def _load_wkbs_robust(self) -> tuple:
        """WKB bytes のリストを返す (encoding 差を吸収).

        Returns
        -------
        (wkbs, source) : (list[bytes-like], str)
            source は実際に使った読込ルート名 ("geopandas" / "pyarrow_binary" 等)。
        """
        # 1) まず geopandas (最も堅牢、WKB/GeoArrow 両対応)
        try:
            import geopandas as gpd
            gdf = gpd.read_parquet(self.parquet_path, columns=[self.geometry_column])
            # geopandas 0.13+ の GeoSeries.to_wkb(hex=False) は ndarray of bytes
            wkb_arr = gdf.geometry.to_wkb(hex=False)
            # Series か ndarray か pandas extension array で来るが tolist で list[bytes]
            try:
                wkbs = wkb_arr.tolist()
            except AttributeError:
                wkbs = list(wkb_arr)
            del gdf
            return wkbs, "geopandas"
        except Exception as e_gpd:
            last_err = e_gpd

        # 2) geopandas が落ちたら pyarrow 直接 (binary 列ならこれで十分)
        try:
            import pyarrow.parquet as pq
            table = pq.read_table(self.parquet_path, columns=[self.geometry_column])
            col = table.column(self.geometry_column)
            wkbs = col.to_pylist()
            del table
            return wkbs, "pyarrow"
        except Exception as e_pa:
            raise RuntimeError(
                "geometry 列の読み込みに失敗: geopandas=%s / pyarrow=%s"
                % (last_err, e_pa)
            )
