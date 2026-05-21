# -*- coding: utf-8 -*-
"""アドレス・ベース・レジストリ (ABR) の段階選択 (Phase 11).

PLUGIN_DESIGN §2.2-3 に基づく 都道府県 → 市区町村 → 町字 のカスケード選択。
ABR CSV のカラム名はバージョン差があり得るため、複数候補から自動検出する。

データロード戦略:
  - mt_pref_all / mt_city_all: 起動時 (初回アクセス時) に全件ロード (軽量)
  - mt_town_all (~25万行): 初回アクセス時に全件ロード、lg_code でグループ化
  - mt_town_pos_pref{XX}: 都道府県選択時にオンデマンドロード + 簡易 LRU
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd


# カラム名候補 (左から優先)
_CANDIDATES = {
    "lg_code": ["lg_code", "全国地方公共団体コード"],
    "machiaza_id": ["machiaza_id", "町字id", "町字ID"],
    "pref": ["pref", "都道府県名", "都道府県"],
    "county": ["county", "郡名", "郡"],
    "city": ["city", "市区町村名", "市区町村"],
    "ward": ["ward", "政令市区名", "区名", "区"],
    "oaza": ["oaza_cho", "大字・町名", "大字町丁目名", "大字名"],
    "chome": ["chome", "丁目名", "丁目"],
    "koaza": ["koaza", "小字名", "小字"],
    "rep_lon": ["rep_pnt_lon", "rep_lon", "代表点_経度", "代表点経度", "経度", "lon", "longitude"],
    "rep_lat": ["rep_pnt_lat", "rep_lat", "代表点_緯度", "代表点緯度", "緯度", "lat", "latitude"],
}


def _detect_column(df: pd.DataFrame, key: str) -> Optional[str]:
    """候補から実在するカラム名を 1 つ返す。"""
    for cand in _CANDIDATES.get(key, []):
        if cand in df.columns:
            return cand
    return None


def _read_csv(path: Path) -> pd.DataFrame:
    """ABR CSV を読み込む (UTF-8, dtype=str で先頭ゼロを保持)。"""
    return pd.read_csv(path, dtype=str, encoding="utf-8", keep_default_na=False)


class AbrLookup:
    """ABR 住所マスターの段階選択を支援するクラス.

    Parameters
    ----------
    cache : DataCache
        ``pref_master`` / ``city_master`` / ``town_master`` のキーを持つこと。
    town_pos_dir : Path
        mt_town_pos_pref{XX}.csv が置かれたディレクトリ (= cache_dir)。
    town_pos_template : str
        例 "mt_town_pos_pref{:02d}.csv"。
    """

    def __init__(self, cache, town_pos_dir: Path, town_pos_template: str,
                 downloader=None, pos_rel_template: Optional[str] = None):
        self.cache = cache
        self.town_pos_dir = Path(town_pos_dir)
        self.town_pos_template = town_pos_template
        # オンデマンド取得用 (任意)
        self.downloader = downloader
        # サーバ上の相対パステンプレート (例 "abr/mt_town_pos_pref{:02d}.csv")
        self.pos_rel_template = pos_rel_template

        self._pref_df: Optional[pd.DataFrame] = None
        self._city_df: Optional[pd.DataFrame] = None
        self._town_df: Optional[pd.DataFrame] = None
        self._pos_cache: Dict[int, pd.DataFrame] = {}  # pref番号 → pos DF
        self._pos_cache_order: List[int] = []
        self._cols: Dict[str, Dict[str, Optional[str]]] = {}  # table → {key → colname}
        self._loaded = False
        self.last_error: Optional[str] = None

    # ------------------------------------------------------------------
    def is_available(self) -> bool:
        """必要な master CSV が揃っているか。"""
        try:
            return (
                self.cache.exists("pref_master")
                and self.cache.exists("city_master")
                and self.cache.exists("town_master")
            )
        except Exception:  # noqa: BLE001
            return False

    def ensure_loaded(self) -> bool:
        """master を読み込む (初回のみ)。成功なら True。"""
        if self._loaded:
            return True
        if not self.is_available():
            self.last_error = "ABR マスター CSV が未取得です (データ更新を実行してください)"
            return False
        try:
            self._pref_df = _read_csv(self.cache.path_for("pref_master"))
            self._city_df = _read_csv(self.cache.path_for("city_master"))
            self._town_df = _read_csv(self.cache.path_for("town_master"))

            self._cols["pref"] = {k: _detect_column(self._pref_df, k) for k in ("lg_code", "pref")}
            self._cols["city"] = {
                k: _detect_column(self._city_df, k)
                for k in ("lg_code", "pref", "county", "city", "ward")
            }
            self._cols["town"] = {
                k: _detect_column(self._town_df, k)
                for k in ("lg_code", "machiaza_id", "oaza", "chome", "koaza")
            }
            # 必須カラムチェック
            if not self._cols["pref"].get("lg_code") or not self._cols["pref"].get("pref"):
                self.last_error = "mt_pref_all.csv のカラム検出に失敗 (列: %s)" % list(self._pref_df.columns)[:10]
                return False
            if not self._cols["city"].get("lg_code"):
                self.last_error = "mt_city_all.csv の lg_code 検出に失敗"
                return False
            if not self._cols["town"].get("lg_code") or not self._cols["town"].get("machiaza_id"):
                self.last_error = "mt_town_all.csv のカラム検出に失敗"
                return False
            self._loaded = True
            return True
        except Exception as e:  # noqa: BLE001
            self.last_error = "ABR 読み込みエラー: %s" % e
            return False

    # ------------------------------------------------------------------
    def prefectures(self) -> List[Tuple[str, str]]:
        """[(lg_code, 都道府県名)] を返す。"""
        if not self.ensure_loaded():
            return []
        c = self._cols["pref"]
        df = self._pref_df
        out = []
        for _, row in df.iterrows():
            out.append((row[c["lg_code"]], row[c["pref"]]))
        return out

    def cities(self, pref_lg_code: str) -> List[Tuple[str, str]]:
        """指定都道府県の [(lg_code, 表示名)] を返す。"""
        if not self.ensure_loaded():
            return []
        c = self._cols["city"]
        df = self._city_df
        pref2 = str(pref_lg_code)[:2]
        lg_col = c["lg_code"]
        mask = df[lg_col].astype(str).str[:2] == pref2
        sub = df[mask]
        out = []
        for _, row in sub.iterrows():
            name = self._compose_city_name(row, c)
            out.append((row[lg_col], name))
        return out

    def towns(self, city_lg_code: str) -> List[Tuple[str, str]]:
        """指定市区町村の [(machiaza_id, 表示名)] を返す。"""
        if not self.ensure_loaded():
            return []
        c = self._cols["town"]
        df = self._town_df
        lg_col = c["lg_code"]
        mask = df[lg_col].astype(str) == str(city_lg_code)
        sub = df[mask]
        out = []
        for _, row in sub.iterrows():
            name = self._compose_town_name(row, c)
            out.append((row[c["machiaza_id"]], name))
        return out

    def representative_point(
        self, lg_code: str, machiaza_id: str
    ) -> Optional[Tuple[float, float]]:
        """(lg_code, machiaza_id) の代表点 (lon, lat) を返す。"""
        if not self.ensure_loaded():
            return None
        try:
            pref_num = int(str(lg_code)[:2])
        except ValueError:
            return None
        pos_df = self._load_pos(pref_num)
        if pos_df is None or pos_df.empty:
            return None

        lon_col = _detect_column(pos_df, "rep_lon")
        lat_col = _detect_column(pos_df, "rep_lat")
        lg_col = _detect_column(pos_df, "lg_code")
        maz_col = _detect_column(pos_df, "machiaza_id")
        if not (lon_col and lat_col and lg_col and maz_col):
            return None

        mask = (pos_df[lg_col].astype(str) == str(lg_code)) & (
            pos_df[maz_col].astype(str) == str(machiaza_id)
        )
        hit = pos_df[mask]
        if hit.empty:
            return None
        try:
            lon = float(hit.iloc[0][lon_col])
            lat = float(hit.iloc[0][lat_col])
            return (lon, lat)
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _compose_city_name(self, row, c) -> str:
        parts = []
        for key in ("county", "city", "ward"):
            col = c.get(key)
            if col and col in row and row[col]:
                parts.append(str(row[col]))
        return "".join(parts) if parts else "(名称不明)"

    def _compose_town_name(self, row, c) -> str:
        parts = []
        for key in ("oaza", "chome", "koaza"):
            col = c.get(key)
            if col and col in row and row[col]:
                parts.append(str(row[col]))
        return "".join(parts) if parts else "(名称不明)"

    def _load_pos(self, pref_num: int, max_cache: int = 5) -> Optional[pd.DataFrame]:
        """町字代表点 CSV をオンデマンドロード (簡易 LRU)。

        キャッシュに無く downloader が利用可能なら同期ダウンロードを試みる
        (1 県分のファイルは数 MB 程度)。
        """
        if pref_num in self._pos_cache:
            return self._pos_cache[pref_num]
        fname = self.town_pos_template.format(pref_num)
        path = self.town_pos_dir / Path(fname).name

        # 無ければオンデマンド取得を試みる
        if not path.exists() and self.downloader is not None and self.pos_rel_template:
            try:
                rel = self.pos_rel_template.format(pref_num)
                status, msg = self.downloader.download_one(
                    key="town_pos_pref%02d" % pref_num,
                    rel_path=rel,
                )
                # status: updated / cached / failed
            except Exception:  # noqa: BLE001
                pass

        if not path.exists():
            self.last_error = "代表点ファイルが見つかりません: %s" % path.name
            return None
        try:
            df = _read_csv(path)
        except Exception:  # noqa: BLE001
            return None
        self._pos_cache[pref_num] = df
        self._pos_cache_order.append(pref_num)
        while len(self._pos_cache_order) > max_cache:
            old = self._pos_cache_order.pop(0)
            self._pos_cache.pop(old, None)
        return df
