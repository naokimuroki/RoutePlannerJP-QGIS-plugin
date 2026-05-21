# -*- coding: utf-8 -*-
"""HTTP ダウンロード + ETag/Last-Modified による更新判定.

QGIS の Python 標準ライブラリだけで完結させる (requests に依存しない)。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urljoin
import urllib.error
import urllib.request

import yaml


# ----------------------------------------------------------------------
# 設定ロード
# ----------------------------------------------------------------------
def load_paths_config(path: Path) -> dict:
    """default_paths.yaml を読み込み、cache_dir などを正規化して返す。"""
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    # cache_dir のチルダ展開
    cache_dir = cfg.get("cache_dir", "~/.routeplannerjp/data")
    cfg["cache_dir"] = os.path.expanduser(cache_dir)

    if "base_url" not in cfg:
        raise ValueError("default_paths.yaml に base_url がありません")
    if "data_files" not in cfg or not cfg["data_files"]:
        raise ValueError("default_paths.yaml に data_files がありません")

    return cfg


def file_map_from_config(config: dict) -> Dict[str, str]:
    """data_files の値 (相対パス) からローカル basename を抽出。

    例: ``"abr/mt_pref_all.csv"`` → ``"mt_pref_all.csv"``
    """
    out: Dict[str, str] = {}
    for key, rel_path in config["data_files"].items():
        out[key] = Path(rel_path).name
    return out


# ----------------------------------------------------------------------
# ダウンローダ本体
# ----------------------------------------------------------------------
class DataDownloader:
    """Web サーバからファイルをダウンロード。

    - HTTPS 経由で base_url + 相対パス を GET。
    - ETag / Last-Modified を ``.etag.json`` に保存し、未変更なら 304 で済ませる。
    - 一時ファイル (``.tmp``) に書いてから rename することで中断時の不整合を防ぐ。
    """

    ETAG_FILENAME = ".etag.json"

    def __init__(self, config: dict):
        self.config = config
        self.base_url = config["base_url"].rstrip("/") + "/"
        self.cache_dir = Path(config["cache_dir"])
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.etag_file = self.cache_dir / self.ETAG_FILENAME

        dl = config.get("download", {})
        self.timeout = int(dl.get("timeout_seconds", 120))
        self.chunk_size = int(dl.get("chunk_size_bytes", 1024 * 1024))
        self.user_agent = dl.get("user_agent", "RoutePlannerJP/0.6.0")

    # ------------------------------------------------------------------
    # ETag 永続化
    # ------------------------------------------------------------------
    def _load_etags(self) -> dict:
        if not self.etag_file.exists():
            return {}
        try:
            with open(self.etag_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
        return {}

    def _save_etags(self, etags: dict) -> None:
        try:
            with open(self.etag_file, "w", encoding="utf-8") as f:
                json.dump(etags, f, indent=2, ensure_ascii=False)
        except OSError:
            # キャッシュメタデータの書き込み失敗は致命的ではない (次回は再 DL するだけ)
            pass

    # ------------------------------------------------------------------
    # ファイル一覧
    # ------------------------------------------------------------------
    def file_list(self) -> Dict[str, str]:
        """ダウンロード対象 (キー → サーバ上の相対パス)。"""
        return dict(self.config["data_files"])

    # ------------------------------------------------------------------
    # 1ファイル DL
    # ------------------------------------------------------------------
    def download_one(
        self,
        key: str,
        rel_path: str,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_cb: Optional[Callable[[], bool]] = None,
    ) -> Tuple[str, Optional[str]]:
        """1ファイルをダウンロードする。

        Returns
        -------
        (status, message) : tuple
            status は ``"updated"`` / ``"cached"`` / ``"cancelled"`` / ``"failed"``
            message は失敗時の説明 (成功時は None)
        """
        url = urljoin(self.base_url, rel_path)
        local_path = self.cache_dir / Path(rel_path).name

        etags = self._load_etags()
        stored_etag = etags.get(key)

        headers = {"User-Agent": self.user_agent}
        if stored_etag and local_path.exists():
            headers["If-None-Match"] = stored_etag

        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                new_etag = resp.headers.get("ETag", "")
                total_size_str = resp.headers.get("Content-Length", "0")
                try:
                    total_size = int(total_size_str)
                except (TypeError, ValueError):
                    total_size = 0

                tmp_path = local_path.with_suffix(local_path.suffix + ".tmp")
                downloaded = 0
                try:
                    with open(tmp_path, "wb") as f:
                        while True:
                            if cancel_cb is not None and cancel_cb():
                                tmp_path.unlink()
                                return ("cancelled", None)
                            chunk = resp.read(self.chunk_size)
                            if not chunk:
                                break
                            f.write(chunk)
                            downloaded += len(chunk)
                            if progress_cb is not None:
                                progress_cb(downloaded, total_size)
                except Exception as e:  # noqa: BLE001
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    return ("failed", "write error: %s" % e)

                # 原子的に rename
                tmp_path.replace(local_path)

                if new_etag:
                    etags[key] = new_etag
                    self._save_etags(etags)

                return ("updated", None)

        except urllib.error.HTTPError as e:
            if e.code == 304:
                return ("cached", None)
            return ("failed", "HTTP %d %s" % (e.code, e.reason))
        except urllib.error.URLError as e:
            return ("failed", "URL error: %s" % e.reason)
        except OSError as e:
            return ("failed", "OS error: %s" % e)
