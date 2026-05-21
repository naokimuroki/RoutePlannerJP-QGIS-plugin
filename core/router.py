# -*- coding: utf-8 -*-
"""Yen's K-Shortest Paths.

設計上の要点:
  - 21M エッジ全体で素朴に Dijkstra を回すと k=3 で数時間。
    起点・終点の bbox + マージンで subgraph を切り出し、scipy の C 実装
    Dijkstra をそこで走らせる
  - 禁止エッジ (Yen's の spur 探索で必要) は CSR の data 配列の該当エントリを
    一時的に ∞ に書き換え、Dijkstra 後に元に戻すトリックで実現 (copy 不要)
  - 禁止ノード (root_path の中間ノード) も同様: そのノードの全 outgoing edge を
    ∞ にすれば、Dijkstra は通過できなくなる
  - 進捗報告: 各 k の各 spur node 処理時にコールバック

参考: D. Eppstein 系の高速化は実装の複雑さに見合わないため採用しない。
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from .result import NoRouteError, Route, RouteCollection


# 1 度あたりのメートル換算 (緯度 35° 付近)
DEG_PER_KM_LAT = 1.0 / 111.0
DEG_PER_KM_LON_35 = 1.0 / 91.0  # cos(35°) ≈ 0.819 → 111 * 0.819 ≈ 91 km/deg

# 禁止エッジ表現に使う「擬似 ∞」。Dijkstra 内で加算されても float32 で表現可能な範囲
PSEUDO_INF = np.float32(1e15)


ProgressCb = Callable[[float, str], None]
CancelCb = Callable[[], bool]


@dataclass
class _SubGraph:
    """bbox 内のサブグラフと、ローカル idx ↔ サブ idx の対応."""

    csr_length: csr_matrix       # サブグラフでの距離重み CSR (mutable)
    csr_time: csr_matrix         # サブグラフでの時間重み CSR (mutable)
    sub_to_local: np.ndarray     # 長さ n_sub の int32, サブ idx → 元 local idx
    local_to_sub: dict           # local idx → サブ idx (該当外は不在)
    n_sub: int

    def lookup_csr_data_idx(self, csr: csr_matrix, u_sub: int, v_sub: int) -> int:
        """CSR の data 配列で (u_sub, v_sub) エントリの index を返す。なければ -1。"""
        start = int(csr.indptr[u_sub])
        end = int(csr.indptr[u_sub + 1])
        cols = csr.indices[start:end]
        hits = np.where(cols == v_sub)[0]
        if len(hits) == 0:
            return -1
        return start + int(hits[0])


class Router:
    """K-Shortest Paths ルータ.

    Parameters
    ----------
    graph_builder : GraphBuilder
        is_built=True であること。
    bbox_margin_km : float
        起点・終点を覆う bbox にこの距離だけマージンを追加 (デフォルト 20km)。
        大きいほど最適解を見落としにくくなるが、計算時間が増える。
    k : int
        各目的で求める経路数 (デフォルト 3)。
    max_spur_per_iter : int
        Yen's の各 k ループで spur node を試す上限。これを超える経路長の場合は
        間引かれる。デフォルト 80。
    """

    def __init__(
        self,
        graph_builder,
        bbox_margin_km: float = 30.0,
        bbox_margin_ratio: float = 0.3,
        k: int = 3,
        max_spur_per_iter: int = 80,
    ):
        self.gb = graph_builder
        self.bbox_margin_km = float(bbox_margin_km)
        # 起点・終点の直線距離に対する追加マージン比率。
        # 実マージン = max(bbox_margin_km, bbox_margin_ratio × 直線距離)
        self.bbox_margin_ratio = float(bbox_margin_ratio)
        self.k = int(k)
        self.max_spur_per_iter = int(max_spur_per_iter)

    # ------------------------------------------------------------------
    # メイン API
    # ------------------------------------------------------------------
    def find_routes(
        self,
        src_local: int,
        dst_local: int,
        forbidden_nodes_local: Optional[object] = None,
        progress_cb: Optional[ProgressCb] = None,
        cancel_cb: Optional[CancelCb] = None,
    ) -> RouteCollection:
        """距離・時間それぞれの上位 k 経路を計算.

        Parameters
        ----------
        forbidden_nodes_local : array-like of int, optional
            通行不可ノード (局所 ID)。通行不能ポリゴン由来。これらのノードを
            経由する経路は探索から除外される。

        Raises
        ------
        NoRouteError
            起点と終点が異なる連結成分にある等で経路が無い場合。
        """
        gb = self.gb
        if not gb.is_built:
            raise NoRouteError("グラフ未構築です", kind="not_built")
        if src_local == dst_local:
            raise NoRouteError("起点と終点が同一ノードです", kind="same_node")

        # 通行不可ノードに起点・終点が含まれていたら不可
        forbidden_set = set()
        if forbidden_nodes_local is not None:
            forbidden_set = set(int(n) for n in forbidden_nodes_local)
            if src_local in forbidden_set:
                raise NoRouteError("起点が通行不能エリア内にあります", kind="src_blocked")
            if dst_local in forbidden_set:
                raise NoRouteError("終点が通行不能エリア内にあります", kind="dst_blocked")

        # 連結成分チェック (高速ショートサーキット)
        if gb.component_labels is not None:
            sc = int(gb.component_labels[src_local])
            dc = int(gb.component_labels[dst_local])
            if sc != dc:
                raise NoRouteError(
                    "起点と終点が異なる連結成分にあります", kind="different_component"
                )

        def _emit(pct: float, msg: str) -> None:
            if progress_cb is not None:
                progress_cb(pct, msg)

        def _cancelled() -> bool:
            return cancel_cb is not None and cancel_cb()

        t0 = time.time()

        # ----- Step 1: bbox サブグラフを切り出す -----
        _emit(2.0, "検索範囲 (bbox サブグラフ) を準備中...")
        sub = self._build_subgraph(src_local, dst_local)
        if _cancelled():
            raise NoRouteError("キャンセル", kind="cancelled")

        if src_local not in sub.local_to_sub or dst_local not in sub.local_to_sub:
            # 通常起こらないが、bbox 計算でズレた場合の安全弁
            raise NoRouteError(
                "起点・終点が bbox 内に含まれません。margin を広げてください",
                kind="bbox_disconnected",
            )
        sub_src = sub.local_to_sub[src_local]
        sub_dst = sub.local_to_sub[dst_local]

        # 通行不可ノードをサブグラフ内で恒久的に ∞ 化 (両 CSR)
        if forbidden_set:
            self._apply_forbidden_nodes(sub, forbidden_set)

        _emit(8.0, "サブグラフ: ノード %d" % sub.n_sub)

        # ----- Step 2: Yen's を 2 回 (距離, 時間) -----
        # 進捗 8-54%: 距離、54-100%: 時間
        def make_prog(base, span, label):
            def cb(local_pct, msg):
                _emit(base + local_pct * span / 100.0, "%s: %s" % (label, msg))
            return cb

        distance_paths = self._yens(
            sub, sub.csr_length, sub_src, sub_dst,
            progress_cb=make_prog(8.0, 46.0, "距離"),
            cancel_cb=cancel_cb,
        )
        if _cancelled():
            raise NoRouteError("キャンセル", kind="cancelled")

        time_paths = self._yens(
            sub, sub.csr_time, sub_src, sub_dst,
            progress_cb=make_prog(54.0, 44.0, "時間"),
            cancel_cb=cancel_cb,
        )

        # 距離・時間とも経路ゼロなら到達不能 (通行不能ポリゴンで分断された等)
        if not distance_paths and not time_paths:
            raise NoRouteError(
                "経路が見つかりませんでした (通行不能エリアや bbox 範囲で分断された可能性)",
                kind="no_route",
            )

        # ----- Step 3: サブ idx → 元 local idx に戻して Route オブジェクトを構築 -----
        _emit(98.0, "結果集計中...")
        distance_routes = [
            self._build_route_object(
                p, p_cost, "distance", rank, sub,
            )
            for rank, (p_cost, p) in enumerate(distance_paths, start=1)
        ]
        time_routes = [
            self._build_route_object(
                p, p_cost, "time", rank, sub,
            )
            for rank, (p_cost, p) in enumerate(time_paths, start=1)
        ]

        src_lon = float(gb.nodes_df.iloc[src_local]["x"])
        src_lat = float(gb.nodes_df.iloc[src_local]["y"])
        dst_lon = float(gb.nodes_df.iloc[dst_local]["x"])
        dst_lat = float(gb.nodes_df.iloc[dst_local]["y"])

        collection = RouteCollection(
            distance_routes=distance_routes,
            time_routes=time_routes,
            src_local=src_local,
            dst_local=dst_local,
            src_lonlat=(src_lon, src_lat),
            dst_lonlat=(dst_lon, dst_lat),
            calc_time_s=time.time() - t0,
        )
        _emit(100.0, "完了")
        return collection

    # ------------------------------------------------------------------
    # bbox サブグラフ
    # ------------------------------------------------------------------
    def _apply_forbidden_nodes(self, sub: _SubGraph, forbidden_local: set) -> None:
        """通行不可ノードのサブグラフ内 outgoing edge をすべて ∞ 化する.

        双方向グラフなので outgoing を ∞ にすれば、そのノードを「通過」できなくなる
        (入れるが出られない = 経路上で使われない)。
        """
        for local_id in forbidden_local:
            sub_idx = sub.local_to_sub.get(int(local_id))
            if sub_idx is None:
                continue
            for csr in (sub.csr_length, sub.csr_time):
                start = int(csr.indptr[sub_idx])
                end = int(csr.indptr[sub_idx + 1])
                if end > start:
                    csr.data[start:end] = PSEUDO_INF

    def _build_subgraph(self, src_local: int, dst_local: int) -> _SubGraph:
        gb = self.gb
        coords = gb.nodes_df[["x", "y"]].to_numpy()
        src_lon, src_lat = float(coords[src_local, 0]), float(coords[src_local, 1])
        dst_lon, dst_lat = float(coords[dst_local, 0]), float(coords[dst_local, 1])

        # 起点・終点の直線距離 (km) を概算
        mid_lat = (src_lat + dst_lat) / 2.0
        dlon_km = abs(src_lon - dst_lon) / DEG_PER_KM_LON_35
        dlat_km = abs(src_lat - dst_lat) / DEG_PER_KM_LAT
        straight_km = float(np.hypot(dlon_km, dlat_km))

        # 実マージン = max(固定マージン, 比率 × 直線距離)
        # 例: 直線 100km・ratio 0.3 → 30km。固定 30km と同等以上を保証
        effective_margin_km = max(
            self.bbox_margin_km, self.bbox_margin_ratio * straight_km
        )

        margin_deg_lat = effective_margin_km * DEG_PER_KM_LAT
        margin_deg_lon = effective_margin_km * DEG_PER_KM_LON_35

        lon_min = min(src_lon, dst_lon) - margin_deg_lon
        lon_max = max(src_lon, dst_lon) + margin_deg_lon
        lat_min = min(src_lat, dst_lat) - margin_deg_lat
        lat_max = max(src_lat, dst_lat) + margin_deg_lat

        in_bbox = (
            (coords[:, 0] >= lon_min) & (coords[:, 0] <= lon_max)
            & (coords[:, 1] >= lat_min) & (coords[:, 1] <= lat_max)
        )
        sub_local_ids = np.where(in_bbox)[0].astype(np.int32, copy=False)

        # scipy のサブセット選択: csr[rows][:, cols] が標準的だが大きいと遅いので
        # 直接 mask を作って構築する手も。ここは標準的方法で。
        csr_len_full = gb.csr_length
        csr_tm_full = gb.csr_time
        # subset via fancy indexing
        csr_len_sub = csr_len_full[sub_local_ids][:, sub_local_ids].astype(np.float32)
        csr_tm_sub = csr_tm_full[sub_local_ids][:, sub_local_ids].astype(np.float32)
        # CSR を新しいコピーにして data の書き換えが副作用しないようにする
        csr_len_sub = csr_len_sub.tocsr(copy=True)
        csr_tm_sub = csr_tm_sub.tocsr(copy=True)
        # data が write-protected な場合があるので writable に
        csr_len_sub.data = np.ascontiguousarray(csr_len_sub.data, dtype=np.float32)
        csr_tm_sub.data = np.ascontiguousarray(csr_tm_sub.data, dtype=np.float32)

        local_to_sub = {int(local): sub for sub, local in enumerate(sub_local_ids)}

        return _SubGraph(
            csr_length=csr_len_sub,
            csr_time=csr_tm_sub,
            sub_to_local=sub_local_ids,
            local_to_sub=local_to_sub,
            n_sub=len(sub_local_ids),
        )

    # ------------------------------------------------------------------
    # Yen's algorithm
    # ------------------------------------------------------------------
    def _yens(
        self,
        sub: _SubGraph,
        csr: csr_matrix,
        sub_src: int,
        sub_dst: int,
        progress_cb: Optional[ProgressCb] = None,
        cancel_cb: Optional[CancelCb] = None,
    ) -> List[Tuple[float, List[int]]]:
        """Yen's K-Shortest を実行。サブグラフ idx で経路を返す.

        Returns
        -------
        list[(cost, [sub_idx, ...])]
            cost 昇順。最大 k 個。経路が無い場合は空リスト。
        """
        def _cb(pct, msg):
            if progress_cb is not None:
                progress_cb(pct, msg)

        def _cancelled() -> bool:
            return cancel_cb is not None and cancel_cb()

        # A: 確定経路 (cost, path)
        A: List[Tuple[float, List[int]]] = []
        # B: 候補 heap. heapq は最小ヒープなので cost 昇順
        # ヒープ要素: (cost, tiebreaker, path)。tiebreaker は同コスト時の安定化用
        B: List[Tuple[float, int, List[int]]] = []
        tiebreaker = 0

        # ----- 1 位: 単純 Dijkstra -----
        _cb(0.0, "1 位を計算中...")
        path1, cost1 = self._dijkstra_path(csr, sub_src, sub_dst)
        if path1 is None:
            return A
        A.append((cost1, path1))

        for k_idx in range(1, self.k):
            if _cancelled():
                break
            _cb(
                100.0 * k_idx / self.k,
                "%d 位を計算中..." % (k_idx + 1),
            )

            prev_path = A[-1][1]
            # spur 候補は prev_path の最後のノード「以外」
            n_spurs = max(0, len(prev_path) - 1)
            # 長すぎる経路は間引く
            if n_spurs > self.max_spur_per_iter:
                # 等間隔サンプリング
                spur_indices = np.linspace(
                    0, n_spurs - 1, num=self.max_spur_per_iter, dtype=np.int32
                )
            else:
                spur_indices = np.arange(n_spurs, dtype=np.int32)

            for spur_count, i in enumerate(spur_indices):
                if _cancelled():
                    break
                i = int(i)
                spur_node = prev_path[i]
                root_path = prev_path[: i + 1]

                # 禁止対象を集める
                forbidden_edges: List[Tuple[int, int]] = []
                for _, pa in A:
                    if len(pa) > i + 1 and pa[: i + 1] == root_path:
                        forbidden_edges.append((pa[i], pa[i + 1]))
                forbidden_nodes = list(root_path[:-1])  # spur_node を除く

                spur_path, spur_cost = self._dijkstra_path_avoiding(
                    csr, spur_node, sub_dst, forbidden_edges, forbidden_nodes
                )
                if spur_path is None:
                    continue

                # 経路結合: root_path + spur_path[1:]
                total_path = root_path + spur_path[1:]
                root_cost = self._path_cost(csr, root_path)
                total_cost = root_cost + spur_cost

                # B に重複が無いことを確認 (O(|B|) だが |B| は小さい)
                if not any(p == total_path for _, _, p in B):
                    # A にも重複が無いことを確認
                    if not any(p == total_path for _, p in A):
                        heapq.heappush(B, (total_cost, tiebreaker, total_path))
                        tiebreaker += 1

                # 進捗を spur 単位で更新 (10 個に 1 回程度)
                if (spur_count + 1) % 10 == 0:
                    spur_pct = 100.0 * (k_idx + spur_count / max(1, len(spur_indices))) / self.k
                    _cb(spur_pct, "%d 位を計算中... spur %d/%d" % (k_idx + 1, spur_count + 1, len(spur_indices)))

            if not B:
                break
            # B から最小コストを取り出して A へ
            best_cost, _, best_path = heapq.heappop(B)
            A.append((best_cost, best_path))

        return A

    # ------------------------------------------------------------------
    # Dijkstra (1 対 全, scipy)
    # ------------------------------------------------------------------
    def _dijkstra_path(
        self,
        csr: csr_matrix,
        src: int,
        dst: int,
    ) -> Tuple[Optional[List[int]], float]:
        """scipy Dijkstra で src から dst への最短経路 (経路リスト, コスト).

        到達不能なら (None, inf)。
        """
        dist, pred = dijkstra(
            csr,
            indices=src,
            return_predecessors=True,
            directed=True,
        )
        cost = float(dist[dst])
        if not np.isfinite(cost) or cost >= float(PSEUDO_INF):
            return None, float("inf")
        path = self._reconstruct_path(pred, src, dst)
        if path is None:
            return None, float("inf")
        return path, cost

    def _dijkstra_path_avoiding(
        self,
        csr: csr_matrix,
        src: int,
        dst: int,
        forbidden_edges: List[Tuple[int, int]],
        forbidden_nodes: List[int],
    ) -> Tuple[Optional[List[int]], float]:
        """CSR の data 配列を一時的に書き換えて禁止を表現し、Dijkstra を呼ぶ.

        終了後に元の値を必ず復元する (try-finally)。
        """
        saved: List[Tuple[int, np.float32]] = []
        try:
            # 禁止エッジ (両方向) を ∞ に
            for u, v in forbidden_edges:
                for a, b in ((u, v), (v, u)):
                    di = self._find_csr_data_idx(csr, a, b)
                    if di >= 0:
                        saved.append((di, csr.data[di]))
                        csr.data[di] = PSEUDO_INF

            # 禁止ノードの outgoing edge をすべて ∞ に
            for n in forbidden_nodes:
                start = int(csr.indptr[n])
                end = int(csr.indptr[n + 1])
                for di in range(start, end):
                    saved.append((di, csr.data[di]))
                    csr.data[di] = PSEUDO_INF

            return self._dijkstra_path(csr, src, dst)
        finally:
            for di, val in saved:
                csr.data[di] = val

    @staticmethod
    def _find_csr_data_idx(csr: csr_matrix, u: int, v: int) -> int:
        """CSR の (u, v) エントリの data 配列内 index を返す (-1 なら無し)."""
        start = int(csr.indptr[u])
        end = int(csr.indptr[u + 1])
        cols = csr.indices[start:end]
        hits = np.where(cols == v)[0]
        if len(hits) == 0:
            return -1
        return start + int(hits[0])

    @staticmethod
    def _reconstruct_path(pred: np.ndarray, src: int, dst: int) -> Optional[List[int]]:
        """予測子配列から src → dst の経路を復元."""
        if dst == src:
            return [src]
        if pred[dst] < 0:
            return None
        path = [dst]
        cur = dst
        max_iter = len(pred) + 1
        while cur != src:
            cur = int(pred[cur])
            if cur < 0:
                return None
            path.append(cur)
            max_iter -= 1
            if max_iter <= 0:
                return None
        path.reverse()
        return path

    @staticmethod
    def _path_cost(csr: csr_matrix, path: List[int]) -> float:
        """与えられたパスのコスト合計を CSR から計算."""
        total = 0.0
        for u, v in zip(path[:-1], path[1:]):
            start = int(csr.indptr[u])
            end = int(csr.indptr[u + 1])
            cols = csr.indices[start:end]
            hits = np.where(cols == v)[0]
            if len(hits) == 0:
                return float("inf")
            total += float(csr.data[start + int(hits[0])])
        return total

    # ------------------------------------------------------------------
    # Route オブジェクト構築 (集計込み)
    # ------------------------------------------------------------------
    def _build_route_object(
        self,
        sub_path: List[int],
        cost: float,
        objective: str,
        rank: int,
        sub: _SubGraph,
    ) -> Route:
        """サブ idx の経路 → 元 local idx に戻し、edges_df を引いて集計."""
        gb = self.gb
        node_seq_local = [int(sub.sub_to_local[i]) for i in sub_path]

        edge_indices: List[int] = []
        total_length_m = 0.0
        total_time_s = 0.0
        length_by_class: dict = {}
        under_3m_length = 0.0

        for u, v in zip(node_seq_local[:-1], node_seq_local[1:]):
            eidx = gb.lookup_edge_idx(u, v)
            if eidx < 0:
                # 想定外: サブグラフでつながっていたのに元グラフで見つからない
                continue
            edge_indices.append(eidx)
            row = gb.edges_df.iloc[eidx]
            edge_len = float(row["length_m"])
            edge_time = float(row["travel_time_s"])
            total_length_m += edge_len
            total_time_s += edge_time
            n13_003 = row["N13_003"]
            n13_006 = row["N13_006"]
            if pd_is_na(n13_003):
                cls_key = -1
            else:
                cls_key = int(n13_003)
            length_by_class[cls_key] = length_by_class.get(cls_key, 0.0) + edge_len
            if not pd_is_na(n13_006) and int(n13_006) == 1:
                under_3m_length += edge_len

        ratio = under_3m_length / total_length_m if total_length_m > 0 else 0.0
        return Route(
            objective=objective,
            rank=rank,
            cost=float(cost),
            node_sequence=node_seq_local,
            edge_indices=edge_indices,
            total_length_m=total_length_m,
            total_time_s=total_time_s,
            length_by_class=length_by_class,
            under_3m_length_m=under_3m_length,
            under_3m_ratio=ratio,
        )


def pd_is_na(value) -> bool:
    """pandas/numpy の NA を吸収する判定ヘルパ."""
    try:
        import pandas as pd
        return bool(pd.isna(value))
    except Exception:
        return value is None
