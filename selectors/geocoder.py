# -*- coding: utf-8 -*-
"""国土地理院ジオコーディング API クライアント (Phase 11).

PLUGIN_DESIGN §2.2-4 のエンドポイントを使用:
  https://msearch.gsi.go.jp/address-search/AddressSearch?q={住所}

- GET, 認証不要, 無料
- レスポンス: GeoJSON Feature 配列 (複数候補)
- 座標系: WGS84 互換 (EPSG:6668 と同等扱い可)
- レート制限: 明示なしだが過剰負荷を避ける → 1 秒 1 リクエスト程度の自主制限
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import List, Optional


GSI_ENDPOINT = "https://msearch.gsi.go.jp/address-search/AddressSearch"
USER_AGENT = "RoutePlannerJP/0.6.0 (+https://forestgeo.info/RoutePlannerJP)"


@dataclass
class GeocodeCandidate:
    """ジオコーディング候補。"""

    title: str          # 住所文字列
    lon: float          # 経度
    lat: float          # 緯度
    address_code: str = ""


class Geocoder:
    """国土地理院ジオコーディング API クライアント (自主レート制限付き)."""

    def __init__(self, min_interval_s: float = 1.0, timeout_s: float = 10.0):
        self.min_interval_s = float(min_interval_s)
        self.timeout_s = float(timeout_s)
        self._last_request_t = 0.0

    def search(self, query: str) -> List[GeocodeCandidate]:
        """住所文字列で検索し、候補リストを返す.

        Raises
        ------
        RuntimeError : 通信・パースエラー時
        """
        query = (query or "").strip()
        if not query:
            return []

        # 自主レート制限
        elapsed = time.time() - self._last_request_t
        if elapsed < self.min_interval_s:
            time.sleep(self.min_interval_s - elapsed)

        url = "%s?q=%s" % (GSI_ENDPOINT, urllib.parse.quote(query))
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read().decode("utf-8")
            self._last_request_t = time.time()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("ジオコーディング通信エラー: %s" % e)

        try:
            data = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("ジオコーディング応答のパースに失敗: %s" % e)

        candidates: List[GeocodeCandidate] = []
        # data は Feature の配列
        if not isinstance(data, list):
            return candidates
        for feat in data:
            try:
                geom = feat.get("geometry", {})
                coords = geom.get("coordinates", None)
                if not coords or len(coords) < 2:
                    continue
                lon, lat = float(coords[0]), float(coords[1])
                props = feat.get("properties", {})
                title = str(props.get("title", ""))
                addr_code = str(props.get("addressCode", ""))
                candidates.append(
                    GeocodeCandidate(title=title, lon=lon, lat=lat, address_code=addr_code)
                )
            except Exception:  # noqa: BLE001
                continue
        return candidates
