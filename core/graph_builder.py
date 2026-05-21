# -*- coding: utf-8 -*-
"""グラフ構築モジュール (Parquet → CSR + cKDTree).

PLUGIN_DESIGN §5.2 の GraphBuilder。HANDOFF_v2 §3.1 で定義された Phase 3 の中核。

設計上の要点:
  - 双方向グラフ (N13 に通行方向属性なし) → CSR には (src→dst) と (dst→src) 両方
  - フィルタ後の局所ノード ID 再付番 (np.unique の return_inverse を利用)
  - 重み付き CSR を 2 本 (length_m, travel_time_s) 作って Phase 4 の Yen's 用に保持
  - 連結成分はフィルタ後の現実を反映するため再計算
  - 構築途中のピークメモリを抑えるため、中間配列は積極的に del + gc.collect
  - QGIS API には非依存 (BuildTask 経由で呼ばれる)
"""

from __future__ import annotations

import gc
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

from .cache import DataCache
from .filter import FilterSpec, apply_edge_filter


ProgressCb = Callable[[float, str], None]
CancelCb = Callable[[], bool]


@dataclass
class GraphStats:
    """構築されたグラフの統計情報."""

    n_edges_raw: int = 0              # フィルタ前のエッジ行数
    n_nodes_raw: int = 0              # 元の nodes ファイルの行数
    n_edges_kept: int = 0             # フィルタ後のエッジ数 (dedup 前)
    n_edges_unique: int = 0           # 無向 dedup 後のエッジ数 (= edges_df の行数)
    n_nodes_used: int = 0             # エッジに登場する局所ノード数
    n_directed_entries: int = 0       # CSR の非ゼロ要素数 (= n_edges_unique * 2 が多い)
    n_components: int = 0             # 連結成分数 (フィルタ後)
    largest_component_size: int = 0   # 最大連結成分のノード数
    largest_component_ratio: float = 0.0  # n_nodes_used に対する比率
    filter_summary: str = ""          # FilterSpec.describe() の結果
    build_time_s: float = 0.0
    peak_stages: list = field(default_factory=list)  # (stage_name, elapsed_s) のリスト

    def is_empty(self) -> bool:
        return self.n_nodes_used == 0


class GraphBuilder:
    """Parquet → CSR + cKDTree のメモリ常駐型グラフを構築・保持する.

    Phase 3 の最小実装。Phase 4 (Router) が is_built==True を確認した上で
    csr_length / csr_time / kdtree / node_local_to_global を読み取って使う。

    Parameters
    ----------
    cache : DataCache
        ``edges`` と ``nodes`` のキー必須。

    Attributes
    ----------
    is_built : bool
    csr_length, csr_time : scipy.sparse.csr_matrix
        n_nodes_used × n_nodes_used の双方向 CSR。
    kdtree : scipy.spatial.cKDTree
        n_nodes_used 点を含む空間索引 (緯度経度のままユークリッド距離)。
    node_local_to_global : np.ndarray (int64)
        ローカル ID (KDTree / CSR 行列のインデックス) → 元の node_id。
    nodes_df : pd.DataFrame
        フィルタ後の使用ノードのみ。ローカル ID 順に並ぶ。
    edges_df : pd.DataFrame
        フィルタ後のエッジ。``from_local`` / ``to_local`` 列が追加され、
        重い列 (flag 列、元の from_node/to_node) は破棄済み。
    component_labels : np.ndarray (int32)
        各局所ノードの連結成分 ID (フィルタ後の現実を反映)。
    stats : GraphStats
    """

    # Parquet から読み込む列を限定してメモリを抑える
    # NOTE: geometry は Phase 3 では不要 (Phase 6 のレンダリング時に再考)
    EDGE_COLUMNS = [
        "from_node", "to_node",
        "length_m", "travel_time_s",
        "class_flag", "type_flag", "state_flag", "width_flag",
        "N13_003", "N13_006",
    ]
    NODE_COLUMNS = [
        "node_id", "x", "y",
        "n_layers", "is_layer_bridge", "degree",
    ]

    def __init__(self, cache: DataCache):
        self.cache = cache

        # 構築結果
        self.edges_df: Optional[pd.DataFrame] = None
        self.nodes_df: Optional[pd.DataFrame] = None
        self.node_local_to_global: Optional[np.ndarray] = None
        self.csr_length: Optional[csr_matrix] = None
        self.csr_time: Optional[csr_matrix] = None
        self.csr_edge_idx: Optional[csr_matrix] = None  # data = (edges_df 行 idx) + 1, 0 は no-edge
        self.kdtree: Optional[cKDTree] = None
        self.component_labels: Optional[np.ndarray] = None
        self.stats: GraphStats = GraphStats()
        self.is_built: bool = False

    # ------------------------------------------------------------------
    # メモリ解放
    # ------------------------------------------------------------------
    def reset(self) -> None:
        """全てを破棄してメモリを解放。"""
        self.edges_df = None
        self.nodes_df = None
        self.node_local_to_global = None
        self.csr_length = None
        self.csr_time = None
        self.csr_edge_idx = None
        self.kdtree = None
        self.component_labels = None
        self.stats = GraphStats()
        self.is_built = False
        gc.collect()

    # ------------------------------------------------------------------
    # 構築前提チェック
    # ------------------------------------------------------------------
    def can_build(self) -> bool:
        """ビルドに必要な Parquet がキャッシュに揃っているか。"""
        return self.cache.exists("edges") and self.cache.exists("nodes")

    # ------------------------------------------------------------------
    # メイン: build()
    # ------------------------------------------------------------------
    def build(
        self,
        filter_spec: Optional[FilterSpec] = None,
        progress_cb: Optional[ProgressCb] = None,
        cancel_cb: Optional[CancelCb] = None,
    ) -> bool:
        """グラフを構築する。

        Parameters
        ----------
        filter_spec : FilterSpec, optional
            None の場合は ``FilterSpec.all_inclusive()`` (全件) を使用。
        progress_cb : callable(float, str), optional
            (進捗率 0-100, ステータス文字列) を通知。
        cancel_cb : callable() -> bool, optional
            True を返すと中断 (部分状態は reset される)。

        Returns
        -------
        bool : 完了なら True、キャンセルなら False。例外時は raise。
        """
        # クリーンスタート
        self.reset()

        if filter_spec is None:
            filter_spec = FilterSpec.all_inclusive()

        def _emit(pct: float, msg: str) -> None:
            if progress_cb is not None:
                progress_cb(pct, msg)

        def _cancelled() -> bool:
            return cancel_cb is not None and cancel_cb()

        t0 = time.time()
        stages: list = []

        def _stage_done(name: str, since: float) -> None:
            stages.append((name, time.time() - since))

        # ----- Step 1: エッジ Parquet 読込 -----
        _emit(0.0, "エッジファイルを読み込み中...")
        t_stage = time.time()
        edges_path = self.cache.path_for("edges")
        if not edges_path.exists():
            raise FileNotFoundError(
                "エッジファイルがキャッシュにありません: %s" % edges_path
            )
        edges_df = pd.read_parquet(edges_path, columns=self.EDGE_COLUMNS)
        self.stats.n_edges_raw = len(edges_df)
        _stage_done("read_edges", t_stage)
        if _cancelled():
            self.reset(); return False
        _emit(35.0, "エッジ %s 行を読み込みました" % f"{len(edges_df):,}")

        # ----- Step 2: ノード Parquet 読込 -----
        t_stage = time.time()
        _emit(35.0, "ノードファイルを読み込み中...")
        nodes_path = self.cache.path_for("nodes")
        if not nodes_path.exists():
            raise FileNotFoundError(
                "ノードファイルがキャッシュにありません: %s" % nodes_path
            )
        nodes_df = pd.read_parquet(nodes_path, columns=self.NODE_COLUMNS)
        self.stats.n_nodes_raw = len(nodes_df)
        _stage_done("read_nodes", t_stage)
        if _cancelled():
            self.reset(); return False
        _emit(55.0, "ノード %s 行を読み込みました" % f"{len(nodes_df):,}")

        # ----- Step 3: フィルタ適用 -----
        t_stage = time.time()
        _emit(55.0, "フィルタを適用中...")
        mask = apply_edge_filter(edges_df, filter_spec)
        n_kept = int(mask.sum())
        if n_kept == 0:
            self.reset()
            raise RuntimeError("フィルタ適用後のエッジが 0 件です。設定を見直してください。")

        # 必要な列だけを取り出して、フィルタ後 DF として保持する
        # ローカル ID 化のために from_node / to_node を numpy 配列で抜き出す
        kept_orig_row = np.where(mask)[0].astype(np.int32, copy=False)  # Parquet 行 idx
        from_nodes_raw = edges_df.loc[mask, "from_node"].to_numpy(dtype=np.int64)
        to_nodes_raw = edges_df.loc[mask, "to_node"].to_numpy(dtype=np.int64)
        length_arr = edges_df.loc[mask, "length_m"].to_numpy(dtype=np.float32)
        time_arr = edges_df.loc[mask, "travel_time_s"].to_numpy(dtype=np.float32)
        n13_003_arr = edges_df.loc[mask, "N13_003"].to_numpy()
        n13_006_arr = edges_df.loc[mask, "N13_006"].to_numpy()
        # 元の重い DF はもう不要
        del edges_df, mask
        gc.collect()

        self.stats.n_edges_kept = n_kept
        self.stats.filter_summary = filter_spec.describe()
        _stage_done("apply_filter", t_stage)
        if _cancelled():
            self.reset(); return False
        _emit(63.0, "フィルタ後エッジ %s" % f"{n_kept:,}")

        # ----- Step 4: ノード ID リマップ (元 ID → 0-based local ID) -----
        t_stage = time.time()
        _emit(63.0, "ノード ID をリマップ中...")
        all_used = np.concatenate([from_nodes_raw, to_nodes_raw])
        # np.unique はソート済み uniques を返す → ローカル ID も元 node_id 昇順
        uniques, inverse = np.unique(all_used, return_inverse=True)
        del all_used
        gc.collect()

        n_used = len(uniques)
        # inverse は int64 か int32? np.unique は普通 int64。CSR 用に int32 へ
        # 16.7M ノードなら int32 で足りる (上限 ~21億)
        from_local = inverse[:n_kept].astype(np.int32, copy=False)
        to_local = inverse[n_kept:].astype(np.int32, copy=False)
        del inverse
        gc.collect()

        self.stats.n_nodes_used = n_used
        self.node_local_to_global = uniques.astype(np.int64, copy=False)
        # from_nodes_raw / to_nodes_raw はもう不要 (ローカル ID で代替済)
        del from_nodes_raw, to_nodes_raw
        gc.collect()
        _stage_done("remap_nodes", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 4.5: 無向 dedup -----
        # 同じ無向辺 (Type 1 重複) が複数あると CSR で sum_duplicates されて
        # length/time が破綻する。無向キー (min, max) で dedup し、各キーで最小 length の
        # 1 本だけを残す。これにより Phase 4 の Yen's で正しい最短コストが得られる。
        t_stage = time.time()
        _emit(67.0, "重複エッジを集約中...")
        lo = np.minimum(from_local, to_local)
        hi = np.maximum(from_local, to_local)
        combined_und = lo.astype(np.int64) * n_used + hi.astype(np.int64)
        # 同じ undirected キー内では length 昇順で並べる
        order = np.lexsort((length_arr, combined_und))
        _, first_in_sorted = np.unique(combined_und[order], return_index=True)
        unique_pos = order[first_in_sorted]
        del combined_und, order, first_in_sorted, lo, hi
        gc.collect()

        n_unique = len(unique_pos)
        if n_unique < n_kept:
            from_local = from_local[unique_pos]
            to_local = to_local[unique_pos]
            length_arr = length_arr[unique_pos]
            time_arr = time_arr[unique_pos]
            n13_003_arr = n13_003_arr[unique_pos]
            n13_006_arr = n13_006_arr[unique_pos]
            kept_orig_row = kept_orig_row[unique_pos]
        del unique_pos
        gc.collect()
        self.stats.n_edges_unique = n_unique
        _stage_done("dedup_undirected", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 5: ノード DF 整形 (ローカル ID 順に並べる) -----
        t_stage = time.time()
        _emit(70.0, "ノードテーブルを整形中...")
        # step 06 後の node_id は 0-based 連続を想定。検証して fast path を選ぶ
        nodes_df_sorted = nodes_df.sort_values("node_id", kind="mergesort").reset_index(drop=True)
        del nodes_df
        gc.collect()

        n_nodes_total = len(nodes_df_sorted)
        # 安価な検証: 先頭と末尾だけ確認
        node_id_arr = nodes_df_sorted["node_id"].to_numpy()
        contiguous = (
            n_nodes_total > 0
            and node_id_arr[0] == 0
            and node_id_arr[-1] == n_nodes_total - 1
            and n_nodes_total == int(node_id_arr[-1]) + 1
        )
        if contiguous:
            # uniques の各値が行インデックスと一致するので iloc が使える
            nodes_local = nodes_df_sorted.iloc[uniques].reset_index(drop=True)
        else:
            # 念のため辞書ルックアップに fallback
            nodes_local = (
                nodes_df_sorted.set_index("node_id")
                .loc[uniques]
                .reset_index()
            )
        del nodes_df_sorted, node_id_arr
        gc.collect()

        self.nodes_df = nodes_local
        _stage_done("reorder_nodes", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 6: 双方向 CSR (length) -----
        t_stage = time.time()
        _emit(75.0, "CSR (距離) を構築中...")
        # 行 = 出発、列 = 到着。双方向なので 2 倍に膨らむ
        rows = np.concatenate([from_local, to_local])
        cols = np.concatenate([to_local, from_local])
        data_l = np.concatenate([length_arr, length_arr])
        self.csr_length = csr_matrix(
            (data_l, (rows, cols)),
            shape=(n_used, n_used),
            dtype=np.float32,
        )
        del data_l
        gc.collect()
        _stage_done("csr_length", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 7: 双方向 CSR (travel_time) -----
        t_stage = time.time()
        _emit(80.0, "CSR (時間) を構築中...")
        data_t = np.concatenate([time_arr, time_arr])
        self.csr_time = csr_matrix(
            (data_t, (rows, cols)),
            shape=(n_used, n_used),
            dtype=np.float32,
        )
        del data_t
        gc.collect()
        _stage_done("csr_time", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 7.5: 双方向 CSR (edge_idx, edges_df への参照) -----
        # data には (edges_df 行 idx) + 1 を入れる。0 は「エッジなし」を表す。
        # lookup_edge_idx(u, v) は -1 して元 idx を返す。
        t_stage = time.time()
        _emit(84.0, "CSR (エッジ ID) を構築中...")
        n_unique_local = len(from_local)  # = stats.n_edges_unique (or n_kept if no dup)
        eidx = np.arange(n_unique_local, dtype=np.int32)
        data_e = np.concatenate([eidx, eidx]) + np.int32(1)
        self.csr_edge_idx = csr_matrix(
            (data_e, (rows, cols)),
            shape=(n_used, n_used),
            dtype=np.int32,
        )
        del data_e, eidx, rows, cols
        gc.collect()
        _stage_done("csr_edge_idx", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 8: 痩身化エッジ DF を最終構築 -----
        # Phase 4 (Router) の path 復元と Phase 6 (集計) で使う最小限の列
        t_stage = time.time()
        self.edges_df = pd.DataFrame({
            "from_local": from_local,
            "to_local": to_local,
            "length_m": length_arr,
            "travel_time_s": time_arr,
            "N13_003": pd.array(n13_003_arr, dtype="Int8"),
            "N13_006": pd.array(n13_006_arr, dtype="Int8"),
            "orig_edge_row": kept_orig_row,  # Parquet 上の元行 (geometry 取り出し用)
        })
        del from_local, to_local, length_arr, time_arr, n13_003_arr, n13_006_arr, kept_orig_row
        gc.collect()
        _stage_done("finalize_edges_df", t_stage)

        # ----- Step 9: cKDTree 構築 -----
        t_stage = time.time()
        _emit(89.0, "KDTree を構築中...")
        coords = nodes_local[["x", "y"]].to_numpy(dtype=np.float64)
        self.kdtree = cKDTree(coords)
        _stage_done("kdtree", t_stage)
        if _cancelled():
            self.reset(); return False

        # ----- Step 10: 連結成分 (フィルタ後の現実を反映) -----
        t_stage = time.time()
        _emit(95.0, "連結成分を計算中...")
        n_comp, labels = connected_components(
            self.csr_length, directed=False, return_labels=True
        )
        self.component_labels = labels.astype(np.int32, copy=False)
        # 最大成分のノード数
        if n_used > 0:
            counts = np.bincount(self.component_labels)
            largest = int(counts.max())
        else:
            largest = 0
        self.stats.n_components = int(n_comp)
        self.stats.largest_component_size = largest
        self.stats.largest_component_ratio = (
            largest / n_used if n_used > 0 else 0.0
        )
        self.stats.n_directed_entries = self.csr_length.nnz
        _stage_done("connected_components", t_stage)

        # ----- 完了 -----
        self.stats.build_time_s = time.time() - t0
        self.stats.peak_stages = stages
        self.is_built = True
        _emit(100.0, "完了")
        return True

    # ------------------------------------------------------------------
    # スナップ補助 (Phase 5 の snap.py から呼ばれる予定)
    # ------------------------------------------------------------------
    def nearest_node(self, lon: float, lat: float) -> tuple[int, float]:
        """指定座標に最も近い局所ノード ID を返す.

        Returns
        -------
        (local_id, distance_deg) : 距離は度 (緯度経度のユークリッド)
        """
        if not self.is_built or self.kdtree is None:
            raise RuntimeError("Graph not built yet")
        distance, idx = self.kdtree.query([lon, lat], k=1)
        return int(idx), float(distance)

    def lookup_edge_idx(self, u_local: int, v_local: int) -> int:
        """(u_local, v_local) → edges_df 行 idx を返す。なければ -1.

        Phase 4 で Dijkstra の経路復元時に呼ばれる。CSR の data 配列は
        (edges_df 行 idx) + 1 を保持しているので -1 して返す。

        計算量: O(deg(u_local)) (CSR の行スキャン)
        """
        if not self.is_built or self.csr_edge_idx is None:
            raise RuntimeError("Graph not built yet")
        m = self.csr_edge_idx
        start = m.indptr[u_local]
        end = m.indptr[u_local + 1]
        # m.indices[start:end] に v_local があるか
        row_cols = m.indices[start:end]
        # np.searchsorted は CSR の indices が必ずしもソート済とは限らないが、
        # scipy が内部で sort_indices() を呼んでいることが多い。安全に linear scan
        hits = np.where(row_cols == v_local)[0]
        if len(hits) == 0:
            return -1
        return int(m.data[start + hits[0]]) - 1
