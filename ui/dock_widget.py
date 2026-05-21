# -*- coding: utf-8 -*-
"""RoutePlannerJP ドックウィジェット (v0.3.0).

v0.2.0 までの「データ状態」「グラフ構築」セクションを保持しつつ、
Phase 4-6 (ルート計算 + 結果可視化) の UI を追加。

UI 構造:
  1. データ状態 (Phase 2)
  2. グラフ構築 (Phase 3)
  3. ルート計算 (Phase 4-6)
     - 起点入力 (タブ: マップから / 座標 / [ABR placeholder] / [住所検索 placeholder])
     - 終点入力 (同上)
     - 計算開始 / キャンセル / クリア
     - 結果テーブル
     - 背景タイル追加ボタン
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qgis.gui import QgsMapLayerComboBox

from qgis.core import (
    QgsApplication,
    QgsMapLayerProxyModel,
    QgsProject,
    QgsRectangle,
)

from ..core.cache import DataCache
from ..core.downloader import DataDownloader, file_map_from_config, load_paths_config
from ..core.filter import FilterSpec
from ..core.geom_cache import GeometryCache
from ..core.graph_builder import GraphBuilder
from ..core.polygon_filter import extract_polygon_shapes_from_layer, nodes_in_polygons
from ..core.result import RouteCollection
from ..core.router import Router
from ..core.snap import SnapResult, Snapper
from ..io.exporter import export_routes, suggest_filename
from ..io.renderer import remove_route_layers, render_route_collection
from ..selectors.abr_lookup import AbrLookup
from ..selectors.coord_input import CoordInputWidget
from ..selectors.geocoder import Geocoder
from ..selectors.map_click import MapClickSelector
from ..tasks.build_task import BuildTask
from ..tasks.download_task import DownloadTask
from ..tasks.route_task import RouteTask
from .result_table_model import RouteTableModel


class RoutePlannerDockWidget(QDockWidget):
    """RoutePlannerJP のドックウィジェット (v0.3.0)."""

    DOCK_TITLE = "RoutePlannerJP"
    FOOTER_TEXT = "RoutePlannerJP v0.6.0"

    def __init__(self, iface, plugin_dir: Path, parent: Optional[QWidget] = None):
        super().__init__(self.DOCK_TITLE, parent)
        self.iface = iface
        self.plugin_dir = plugin_dir

        # 設定ロード
        try:
            self.config = load_paths_config(plugin_dir / "config" / "default_paths.yaml")
        except Exception as e:  # noqa: BLE001
            self.iface.messageBar().pushCritical(
                "RoutePlannerJP",
                "設定ファイル読み込み失敗: %s" % e,
            )
            self.config = {
                "base_url": "",
                "data_files": {},
                "cache_dir": "~/.routeplannerjp/data",
            }

        # データ層
        file_map = file_map_from_config(self.config) if self.config["data_files"] else {}
        self.cache = DataCache(self.config["cache_dir"], file_map)
        self.downloader = DataDownloader(self.config) if self.config["data_files"] else None
        self.graph_builder = GraphBuilder(self.cache)

        # ルート計算層 (グラフ未構築では None)
        self.snapper: Optional[Snapper] = None
        self.router: Optional[Router] = None
        self.geom_cache: Optional[GeometryCache] = None
        self.current_result: Optional[RouteCollection] = None

        # Phase 11: ABR + ジオコーダ
        town_pos_template = self.config.get(
            "town_pos_template", "abr/mt_town_pos_pref{:02d}.csv"
        )
        self.abr = AbrLookup(
            cache=self.cache,
            town_pos_dir=self.cache.cache_dir,
            town_pos_template=Path(town_pos_template).name,
            downloader=self.downloader,
            pos_rel_template=town_pos_template,
        )
        self.geocoder = Geocoder()

        # 起点・終点 (lon, lat) と SnapResult
        self.start_snap: Optional[SnapResult] = None
        self.end_snap: Optional[SnapResult] = None

        # 実行中タスク
        self.current_download_task: Optional[DownloadTask] = None
        self.current_build_task: Optional[BuildTask] = None
        self.current_route_task: Optional[RouteTask] = None

        # マップツール管理
        self._map_tool: Optional[MapClickSelector] = None
        self._map_tool_owner: Optional[str] = None  # 'start' / 'end' / None
        self._prev_map_tool = None

        # UI 構築
        self._build_ui()
        self._refresh_cache_status()
        self._refresh_graph_status()
        self._refresh_route_panel()
        self._update_buttons()

    # ==================================================================
    # UI 構築
    # ==================================================================
    def _build_ui(self) -> None:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        self.setWidget(scroll)

        container = QWidget(scroll)
        scroll.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        layout.addWidget(self._build_data_section())
        layout.addWidget(self._build_graph_section())
        layout.addWidget(self._build_route_section())
        layout.addStretch()
        layout.addWidget(self._build_footer())

    # ------------------------------------------------------------------
    # データ状態セクション
    # ------------------------------------------------------------------
    def _display_base_url(self) -> str:
        """配信元表示用にスキーム + ホスト + "/" だけを返す (配下パスは伏せる)。"""
        base = self.config.get("base_url", "")
        if not base:
            return "(未設定)"
        try:
            from urllib.parse import urlparse
            p = urlparse(base)
            if p.scheme and p.netloc:
                return "%s://%s/" % (p.scheme, p.netloc)
        except Exception:  # noqa: BLE001
            pass
        return base

    def _build_data_section(self) -> QGroupBox:
        box = QGroupBox("データ状態")
        v = QVBoxLayout(box)

        url_label = QLabel("配信元: %s" % self._display_base_url())
        url_label.setWordWrap(True)
        v.addWidget(url_label)

        cache_path_text = str(self.cache.cache_dir)
        cache_label = QLabel("キャッシュ場所: <code>%s</code>" % cache_path_text)
        cache_label.setWordWrap(True)
        cache_label.setTextFormat(Qt.RichText)
        cache_label.setStyleSheet("color: #555;")
        cache_label.setToolTip(cache_path_text)
        v.addWidget(cache_label)

        self.status_label = QLabel("確認中...")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.RichText)
        v.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.btn_update = QPushButton("データ更新")
        self.btn_update.setToolTip(
            "配信元 Web サーバから最新データを取得します (初回は数分〜数十分かかります)"
        )
        self.btn_update.clicked.connect(self._on_update_clicked)
        btn_row.addWidget(self.btn_update)

        self.btn_dl_cancel = QPushButton("キャンセル")
        self.btn_dl_cancel.setEnabled(False)
        self.btn_dl_cancel.clicked.connect(self._on_dl_cancel_clicked)
        btn_row.addWidget(self.btn_dl_cancel)

        self.btn_refresh = QPushButton("状態再表示")
        self.btn_refresh.clicked.connect(self._on_refresh_clicked)
        btn_row.addWidget(self.btn_refresh)

        self.btn_open_folder = QPushButton("フォルダを開く")
        self.btn_open_folder.setToolTip("キャッシュ場所をファイルマネージャで開く")
        self.btn_open_folder.clicked.connect(self._on_open_folder_clicked)
        btn_row.addWidget(self.btn_open_folder)

        btn_row.addStretch()
        v.addLayout(btn_row)

        self.dl_progress = QProgressBar()
        self.dl_progress.setRange(0, 100)
        self.dl_progress.setValue(0)
        self.dl_progress.setVisible(False)
        v.addWidget(self.dl_progress)

        return box

    # ------------------------------------------------------------------
    # グラフ構築セクション
    # ------------------------------------------------------------------
    def _build_graph_section(self) -> QGroupBox:
        box = QGroupBox("グラフ構築")
        v = QVBoxLayout(box)

        desc = QLabel(
            "<i>キャッシュ済の道路データから経路計算用グラフを構築。"
            "全国で2,100万エッジあるため、初回に限り、最大5分、"
            "ピーク時数GBメモリを消費します。</i>"
        )
        desc.setWordWrap(True)
        desc.setTextFormat(Qt.RichText)
        desc.setStyleSheet("color: #555;")
        v.addWidget(desc)

        self.graph_status_label = QLabel("未構築")
        self.graph_status_label.setWordWrap(True)
        self.graph_status_label.setTextFormat(Qt.RichText)
        v.addWidget(self.graph_status_label)

        # フィルタ (Phase 8): グラフ構築時に適用される
        filt_box = QGroupBox("構築フィルタ")
        fl = QVBoxLayout(filt_box)
        fl.setSpacing(2)
        self.chk_other_class = QCheckBox("道路分類「その他」を含める")
        self.chk_other_class.setChecked(True)
        self.chk_under_3m = QCheckBox("幅員「3m未満」を含める")
        self.chk_under_3m.setChecked(True)
        self.chk_under_3m.setToolTip(
            "林業現場の作業道・林道はこの区分に多く含まれます。通常は ON を推奨。"
        )
        self.chk_unknown_width = QCheckBox("幅員「不明」を含める")
        self.chk_unknown_width.setChecked(True)
        fl.addWidget(self.chk_other_class)
        fl.addWidget(self.chk_under_3m)
        fl.addWidget(self.chk_unknown_width)
        filt_note = QLabel(
            "<i style='color:#888;'>フィルタを変えたら「グラフ構築」を押し直してください "
            "(再構築されます)。</i>"
        )
        filt_note.setTextFormat(Qt.RichText)
        filt_note.setWordWrap(True)
        fl.addWidget(filt_note)
        v.addWidget(filt_box)

        btn_row = QHBoxLayout()
        self.btn_build = QPushButton("グラフ構築")
        self.btn_build.clicked.connect(self._on_build_clicked)
        btn_row.addWidget(self.btn_build)

        self.btn_build_cancel = QPushButton("キャンセル")
        self.btn_build_cancel.setEnabled(False)
        self.btn_build_cancel.clicked.connect(self._on_build_cancel_clicked)
        btn_row.addWidget(self.btn_build_cancel)

        self.btn_reset_graph = QPushButton("グラフ破棄")
        self.btn_reset_graph.setEnabled(False)
        self.btn_reset_graph.clicked.connect(self._on_reset_graph_clicked)
        btn_row.addWidget(self.btn_reset_graph)

        btn_row.addStretch()
        v.addLayout(btn_row)

        self.build_progress = QProgressBar()
        self.build_progress.setRange(0, 100)
        self.build_progress.setValue(0)
        self.build_progress.setVisible(False)
        v.addWidget(self.build_progress)

        self.build_message_label = QLabel("")
        self.build_message_label.setStyleSheet("color: #555; font-style: italic;")
        self.build_message_label.setVisible(False)
        self.build_message_label.setWordWrap(True)
        v.addWidget(self.build_message_label)

        return box

    # ------------------------------------------------------------------
    # ルート計算セクション (Phase 4-6)
    # ------------------------------------------------------------------
    def _build_route_section(self) -> QGroupBox:
        box = QGroupBox("ルート計算")
        v = QVBoxLayout(box)

        # bbox マージン設定
        margin_row = QHBoxLayout()
        margin_label = QLabel("検索範囲マージン (km):")
        margin_label.setToolTip(
            "起点・終点を囲む矩形に加えるマージン。実際の値は max(この値, 0.3×直線距離)。\n"
            "大きいほど迂回路を取りこぼしにくいが、計算時間とメモリが増えます。"
        )
        margin_row.addWidget(margin_label)
        self.spin_margin = QDoubleSpinBox()
        self.spin_margin.setRange(1.0, 300.0)
        self.spin_margin.setSingleStep(5.0)
        self.spin_margin.setValue(20.0)
        self.spin_margin.setSuffix(" km")
        margin_row.addWidget(self.spin_margin)
        margin_row.addStretch()
        v.addLayout(margin_row)

        # 通行不能ポリゴン (Phase 9)
        poly_box = QGroupBox("通行不能ポリゴン (任意)")
        pl = QVBoxLayout(poly_box)
        pl.setSpacing(3)
        poly_desc = QLabel(
            "<i style='color:#888;'>指定したポリゴンレイヤの内部に入るノードを通行不可にします。</i>"
        )
        poly_desc.setTextFormat(Qt.RichText)
        poly_desc.setWordWrap(True)
        pl.addWidget(poly_desc)
        prow = QHBoxLayout()
        prow.addWidget(QLabel("レイヤ:"))
        self.cmb_poly_layer = QgsMapLayerComboBox()
        self.cmb_poly_layer.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        self.cmb_poly_layer.setAllowEmptyLayer(True)
        self.cmb_poly_layer.setCurrentIndex(0)
        prow.addWidget(self.cmb_poly_layer, 1)
        pl.addLayout(prow)
        self.chk_poly_selected_only = QCheckBox("選択中の地物のみ使う")
        pl.addWidget(self.chk_poly_selected_only)
        v.addWidget(poly_box)

        # 起点・終点入力
        v.addWidget(self._build_point_input("起点", "start"))
        v.addWidget(self._build_point_input("終点", "end"))

        # 計算ボタン + 進捗
        calc_row = QHBoxLayout()
        self.btn_calc = QPushButton("計算開始")
        self.btn_calc.setToolTip("距離・時間それぞれ上位3経路を計算します")
        self.btn_calc.clicked.connect(self._on_calc_clicked)
        calc_row.addWidget(self.btn_calc)

        self.btn_calc_cancel = QPushButton("キャンセル")
        self.btn_calc_cancel.setEnabled(False)
        self.btn_calc_cancel.clicked.connect(self._on_calc_cancel_clicked)
        calc_row.addWidget(self.btn_calc_cancel)

        self.btn_clear_routes = QPushButton("結果クリア")
        self.btn_clear_routes.clicked.connect(self._on_clear_routes_clicked)
        calc_row.addWidget(self.btn_clear_routes)

        calc_row.addStretch()
        v.addLayout(calc_row)

        self.calc_progress = QProgressBar()
        self.calc_progress.setRange(0, 100)
        self.calc_progress.setVisible(False)
        v.addWidget(self.calc_progress)

        self.calc_message_label = QLabel("")
        self.calc_message_label.setStyleSheet("color: #555; font-style: italic;")
        self.calc_message_label.setVisible(False)
        self.calc_message_label.setWordWrap(True)
        v.addWidget(self.calc_message_label)

        # 結果テーブル
        v.addWidget(self._build_result_table())

        return box

    def _build_point_input(self, label: str, kind: str) -> QGroupBox:
        """起点または終点の入力ウィジェット (kind = 'start' / 'end')."""
        box = QGroupBox(label)
        v = QVBoxLayout(box)
        v.setSpacing(4)

        tabs = QTabWidget()
        tabs.setTabPosition(QTabWidget.North)

        # タブ 1: マップから
        map_tab = QWidget()
        ml = QVBoxLayout(map_tab)
        ml.setContentsMargins(6, 6, 6, 6)
        instr = QLabel(
            "<i>「マップから取得」ボタンを押した後、マップキャンバスの任意の場所を"
            "1 回クリックしてください。最寄りノード (500m 以内) にスナップされます。</i>"
        )
        instr.setWordWrap(True)
        instr.setTextFormat(Qt.RichText)
        ml.addWidget(instr)
        btn_pick = QPushButton("マップから取得")
        btn_pick.clicked.connect(lambda checked, k=kind: self._on_map_pick_clicked(k))
        ml.addWidget(btn_pick)
        ml.addStretch()
        tabs.addTab(map_tab, "マップから")

        # タブ 2: 座標
        coord_tab = QWidget()
        cl = QVBoxLayout(coord_tab)
        cl.setContentsMargins(6, 6, 6, 6)
        coord_widget = CoordInputWidget()
        coord_widget.pointEntered.connect(
            lambda lon, lat, k=kind: self._on_coord_entered(k, lon, lat)
        )
        cl.addWidget(coord_widget)
        cl.addStretch()
        tabs.addTab(coord_tab, "座標指定")

        # タブ 3: ABR
        abr_tab = self._build_abr_tab(kind)
        tabs.addTab(abr_tab, "町字検索")

        # タブ 4: 住所検索 (ジオコーダ)
        geo_tab = self._build_geocoder_tab(kind)
        tabs.addTab(geo_tab, "住所検索")

        v.addWidget(tabs)

        # 選択中の表示
        sel_row = QHBoxLayout()
        sel_label = QLabel("選択中:")
        sel_label.setStyleSheet("font-weight: bold;")
        sel_row.addWidget(sel_label)
        info = QLabel("(未選択)")
        info.setWordWrap(True)
        info.setTextFormat(Qt.RichText)
        sel_row.addWidget(info, 1)
        btn_clear = QPushButton("クリア")
        btn_clear.clicked.connect(lambda checked, k=kind: self._on_clear_point(k))
        sel_row.addWidget(btn_clear)
        v.addLayout(sel_row)

        # ハンドルを self に保存
        setattr(self, "_%s_tabs" % kind, tabs)
        setattr(self, "_%s_info_label" % kind, info)
        setattr(self, "_%s_btn_pick" % kind, btn_pick)
        setattr(self, "_%s_coord_widget" % kind, coord_widget)
        setattr(self, "_%s_btn_clear" % kind, btn_clear)

        return box

    @staticmethod
    def _placeholder_label(name: str, phase: str) -> QLabel:
        lbl = QLabel(
            "<i>%s は <b>%s</b> で実装予定です。</i>" % (name, phase)
        )
        lbl.setTextFormat(Qt.RichText)
        lbl.setWordWrap(True)
        lbl.setStyleSheet("color: #888;")
        return lbl

    # ------------------------------------------------------------------
    # ABR タブ (Phase 11)
    # ------------------------------------------------------------------
    def _build_abr_tab(self, kind: str) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(3)

        info = QLabel(
            "<i style='color:#888;'>都道府県・市区町村はリストから選択。"
            "町字は入力して絞り込み (候補に一致したものだけ適用可)。"
            "（デジタル庁アドレスベースレジストリによる。）</i>"
        )
        info.setTextFormat(Qt.RichText)
        info.setWordWrap(True)
        lay.addWidget(info)

        cmb_pref = QComboBox()
        cmb_city = QComboBox()
        cmb_pref.addItem("(都道府県を選択)", None)
        cmb_city.addItem("(市区町村)", None)
        lay.addWidget(cmb_pref)
        lay.addWidget(cmb_city)

        # 町字: 編集可能 (検索ボックス) + 部分一致オートコンプリート
        town_label = QLabel("町字 (入力して絞り込み):")
        lay.addWidget(town_label)
        cmb_town = QComboBox()
        cmb_town.setEditable(True)
        cmb_town.setInsertPolicy(QComboBox.NoInsert)  # 入力値を勝手に項目追加しない
        cmb_town.lineEdit().setPlaceholderText("町字名の一部を入力")
        cmb_town.addItem("", None)  # 空の先頭項目 (未選択)
        # 部分一致・大文字小文字無視の補完
        completer = cmb_town.completer()
        if completer is not None:
            completer.setFilterMode(Qt.MatchContains)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setCompletionMode(QCompleter.PopupCompletion)
        lay.addWidget(cmb_town)

        self._town_count_label = getattr(self, "_town_count_label", None)
        town_count = QLabel("")
        town_count.setStyleSheet("color: #888;")
        lay.addWidget(town_count)

        btn_apply = QPushButton("適用")
        lay.addWidget(btn_apply)
        lay.addStretch()

        # シグナル
        cmb_pref.currentIndexChanged.connect(
            lambda idx, k=kind: self._on_abr_pref_changed(k)
        )
        cmb_city.currentIndexChanged.connect(
            lambda idx, k=kind: self._on_abr_city_changed(k)
        )
        btn_apply.clicked.connect(lambda checked, k=kind: self._on_abr_apply(k))
        # Enter キーでも適用
        cmb_town.lineEdit().returnPressed.connect(
            lambda k=kind: self._on_abr_apply(k)
        )

        setattr(self, "_%s_abr_pref" % kind, cmb_pref)
        setattr(self, "_%s_abr_city" % kind, cmb_city)
        setattr(self, "_%s_abr_town" % kind, cmb_town)
        setattr(self, "_%s_abr_town_count" % kind, town_count)
        setattr(self, "_%s_abr_loaded" % kind, False)
        return tab

    def _ensure_abr_pref_loaded(self, kind: str) -> None:
        """都道府県プルダウンを初回だけ埋める。"""
        if getattr(self, "_%s_abr_loaded" % kind):
            return
        cmb_pref: QComboBox = getattr(self, "_%s_abr_pref" % kind)
        prefs = self.abr.prefectures()
        if not prefs:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "ABR 読み込み失敗: %s" % (self.abr.last_error or "")
            )
            return
        cmb_pref.blockSignals(True)
        cmb_pref.clear()
        cmb_pref.addItem("(都道府県を選択)", None)
        for lg_code, name in prefs:
            cmb_pref.addItem(name, lg_code)
        cmb_pref.blockSignals(False)
        setattr(self, "_%s_abr_loaded" % kind, True)

    def _on_abr_pref_changed(self, kind: str) -> None:
        cmb_pref: QComboBox = getattr(self, "_%s_abr_pref" % kind)
        cmb_city: QComboBox = getattr(self, "_%s_abr_city" % kind)
        cmb_town: QComboBox = getattr(self, "_%s_abr_town" % kind)
        town_count: QLabel = getattr(self, "_%s_abr_town_count" % kind)
        cmb_city.clear(); cmb_city.addItem("(市区町村)", None)
        self._reset_town_combo(cmb_town)
        town_count.setText("")
        lg_code = cmb_pref.currentData()
        if not lg_code:
            return
        for code, name in self.abr.cities(lg_code):
            cmb_city.addItem(name, code)

    def _on_abr_city_changed(self, kind: str) -> None:
        cmb_city: QComboBox = getattr(self, "_%s_abr_city" % kind)
        cmb_town: QComboBox = getattr(self, "_%s_abr_town" % kind)
        town_count: QLabel = getattr(self, "_%s_abr_town_count" % kind)
        self._reset_town_combo(cmb_town)
        lg_code = cmb_city.currentData()
        if not lg_code:
            town_count.setText("")
            return
        towns = self.abr.towns(lg_code)
        cmb_town.blockSignals(True)
        for maz_id, name in towns:
            cmb_town.addItem(name, (lg_code, maz_id))
        cmb_town.setCurrentIndex(0)  # 空の先頭に戻す
        cmb_town.blockSignals(False)
        cmb_town.lineEdit().clear()
        town_count.setText("候補 %d 件 (入力して絞り込み)" % len(towns))

    @staticmethod
    def _reset_town_combo(cmb_town: QComboBox) -> None:
        """町字コンボを空に戻す (先頭の空項目だけ残す)。"""
        cmb_town.blockSignals(True)
        cmb_town.clear()
        cmb_town.addItem("", None)
        cmb_town.setCurrentIndex(0)
        cmb_town.blockSignals(False)
        if cmb_town.lineEdit() is not None:
            cmb_town.lineEdit().clear()

    def _on_abr_apply(self, kind: str) -> None:
        if not self.graph_builder.is_built:
            self.iface.messageBar().pushWarning("RoutePlannerJP", "先にグラフを構築してください")
            return
        cmb_town: QComboBox = getattr(self, "_%s_abr_town" % kind)
        text = cmb_town.currentText().strip()
        if not text:
            self.iface.messageBar().pushInfo(
                "RoutePlannerJP", "町字名を入力するか候補から選択してください"
            )
            return

        # 入力テキストが候補に厳密一致するか (大文字小文字無視)
        idx = cmb_town.findText(text, Qt.MatchFixedString)
        if idx < 0:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP",
                "「%s」に一致する町字が候補にありません。候補から選択してください。" % text,
            )
            return
        data = cmb_town.itemData(idx)
        if not data:
            self.iface.messageBar().pushInfo(
                "RoutePlannerJP", "町字を選択してください"
            )
            return
        lg_code, maz_id = data
        pt = self.abr.representative_point(lg_code, maz_id)
        if pt is None:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP",
                "代表点を取得できませんでした: %s" % (self.abr.last_error or ""),
            )
            return
        lon, lat = pt
        self._apply_point_selection(kind, lon, lat)
        self.iface.messageBar().pushSuccess(
            "RoutePlannerJP", "%s を%sに設定しました" % (text, "起点" if kind == "start" else "終点")
        )
        self._update_buttons()

    # ------------------------------------------------------------------
    # ジオコーダタブ (Phase 11)
    # ------------------------------------------------------------------
    def _build_geocoder_tab(self, kind: str) -> QWidget:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(3)

        info = QLabel(
            "<i style='color:#888;'>住所・施設名で検索 (国土地理院 API)。"
            "候補をクリックで選択。</i>"
        )
        info.setTextFormat(Qt.RichText)
        info.setWordWrap(True)
        lay.addWidget(info)

        row = QHBoxLayout()
        edit = QLineEdit()
        edit.setPlaceholderText("例: 東京都千代田区霞が関")
        row.addWidget(edit, 1)
        btn = QPushButton("検索")
        row.addWidget(btn)
        lay.addLayout(row)

        result_list = QListWidget()
        result_list.setMaximumHeight(120)
        lay.addWidget(result_list)
        lay.addStretch()

        edit.returnPressed.connect(lambda k=kind: self._on_geocode_search(k))
        btn.clicked.connect(lambda checked, k=kind: self._on_geocode_search(k))
        result_list.itemClicked.connect(
            lambda item, k=kind: self._on_geocode_pick(k, item)
        )

        setattr(self, "_%s_geo_edit" % kind, edit)
        setattr(self, "_%s_geo_list" % kind, result_list)
        return tab

    def _on_geocode_search(self, kind: str) -> None:
        edit: QLineEdit = getattr(self, "_%s_geo_edit" % kind)
        result_list: QListWidget = getattr(self, "_%s_geo_list" % kind)
        query = edit.text().strip()
        if not query:
            return
        result_list.clear()
        try:
            candidates = self.geocoder.search(query)
        except Exception as e:  # noqa: BLE001
            self.iface.messageBar().pushWarning("RoutePlannerJP", "検索失敗: %s" % e)
            return
        if not candidates:
            result_list.addItem("(候補なし)")
            return
        for cand in candidates:
            item = QListWidgetItem("%s  (%.5f, %.5f)" % (cand.title, cand.lon, cand.lat))
            item.setData(Qt.UserRole, (cand.lon, cand.lat))
            result_list.addItem(item)

    def _on_geocode_pick(self, kind: str, item) -> None:
        if not self.graph_builder.is_built:
            self.iface.messageBar().pushWarning("RoutePlannerJP", "先にグラフを構築してください")
            return
        data = item.data(Qt.UserRole)
        if not data:
            return
        lon, lat = data
        self._apply_point_selection(kind, lon, lat)
        self._update_buttons()

    def _build_result_table(self) -> QGroupBox:
        box = QGroupBox("結果")
        v = QVBoxLayout(box)
        self.result_model = RouteTableModel()
        self.result_view = QTableView()
        self.result_view.setModel(self.result_model)
        self.result_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.result_view.setSelectionMode(QAbstractItemView.SingleSelection)
        self.result_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.result_view.setAlternatingRowColors(True)
        self.result_view.verticalHeader().setVisible(False)
        self.result_view.horizontalHeader().setStretchLastSection(True)
        self.result_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.result_view.setMinimumHeight(200)
        # 行クリックで該当経路にズーム
        self.result_view.clicked.connect(self._on_result_row_clicked)
        v.addWidget(self.result_view)

        self.result_summary_label = QLabel("")
        self.result_summary_label.setStyleSheet("color: #555;")
        self.result_summary_label.setWordWrap(True)
        v.addWidget(self.result_summary_label)

        # エクスポート (Phase 10)
        exp_row = QHBoxLayout()
        exp_label = QLabel("エクスポート:")
        exp_row.addWidget(exp_label)
        self.btn_export_gpkg = QPushButton("GeoPackage 出力")
        self.btn_export_gpkg.clicked.connect(lambda: self._on_export_clicked("gpkg"))
        exp_row.addWidget(self.btn_export_gpkg)
        self.btn_export_shp = QPushButton("Shapefile 出力")
        self.btn_export_shp.clicked.connect(lambda: self._on_export_clicked("shp"))
        exp_row.addWidget(self.btn_export_shp)
        exp_row.addStretch()
        v.addLayout(exp_row)
        return box

    def _build_footer(self) -> QLabel:
        footer = QLabel(self.FOOTER_TEXT)
        footer.setAlignment(Qt.AlignRight)
        footer.setStyleSheet("color: gray;")
        return footer

    # ==================================================================
    # 状態表示の更新
    # ==================================================================
    def _refresh_cache_status(self) -> None:
        summary = self.cache.summary()
        if not summary:
            self.status_label.setText("<span style='color:gray;'>キャッシュ対象なし</span>")
            return
        lines = []
        for key, info in summary.items():
            fname = info.get("filename", key)
            if info.get("exists"):
                size_mb = info["size_mb"]
                mtime = info["mtime_iso"]
                lines.append(
                    "<span style='color:green;'>✓</span> %s "
                    "<span style='color:gray;'>(%.1f MB / %s)</span>"
                    % (fname, size_mb, mtime)
                )
            else:
                lines.append(
                    "<span style='color:#c0392b;'>✗</span> %s "
                    "<span style='color:gray;'>(未取得)</span>" % fname
                )
        total = self.cache.total_size_mb()
        lines.append("")
        lines.append("<b>合計キャッシュ:</b> %.1f MB" % total)
        self.status_label.setText("<br>".join(lines))

    def _refresh_graph_status(self) -> None:
        gb = self.graph_builder
        if gb.is_built:
            s = gb.stats
            uniq_note = (
                " <span style='color:gray;'>(dedup 後 %s)</span>"
                % f"{s.n_edges_unique:,}"
                if s.n_edges_unique != s.n_edges_kept else ""
            )
            html = (
                "<span style='color:green;'>✓ 構築済</span><br>"
                "<b>ノード:</b> %s<br>"
                "<b>エッジ:</b> %s%s<br>"
                "<b>連結成分:</b> %d 個<br>"
                "<b>最大連結成分:</b> %s ノード (%.2f%%)<br>"
                "<b>構築時間:</b> %.1f 秒"
                % (
                    f"{s.n_nodes_used:,}",
                    f"{s.n_edges_kept:,}",
                    uniq_note,
                    s.n_components,
                    f"{s.largest_component_size:,}",
                    s.largest_component_ratio * 100.0,
                    s.build_time_s,
                )
            )
            self.graph_status_label.setText(html)
        elif not gb.can_build():
            self.graph_status_label.setText(
                "<span style='color:#888;'>未構築 "
                "<span style='color:#c0392b;'>(必要なキャッシュ未取得: edges / nodes)</span></span>"
            )
        else:
            self.graph_status_label.setText("<span style='color:#888;'>未構築</span>")

    def _refresh_route_panel(self) -> None:
        """起点・終点ラベル、テーブル概要などを最新化."""
        # 起点・終点表示
        self._refresh_point_label("start")
        self._refresh_point_label("end")
        # サマリ
        if self.current_result is None:
            self.result_summary_label.setText("")
        else:
            c = self.current_result
            self.result_summary_label.setText(
                "<b>結果サマリ:</b> 距離 %d 経路 / 時間 %d 経路 / 計算 %.1fs"
                % (len(c.distance_routes), len(c.time_routes), c.calc_time_s)
            )

    def _refresh_point_label(self, kind: str) -> None:
        info_label: QLabel = getattr(self, "_%s_info_label" % kind)
        snap: Optional[SnapResult] = getattr(self, "%s_snap" % kind)
        if snap is None:
            info_label.setText("<i style='color:#888;'>(未選択)</i>")
            return
        if not snap.within_threshold:
            info_label.setText(
                "<span style='color:#c0392b;'>"
                "経度 %.6f, 緯度 %.6f<br>"
                "最寄りノードが %.0f m 離れています (閾値 500m 超)。再選択してください。"
                "</span>"
                % (snap.query_lon, snap.query_lat, snap.distance_m)
            )
        else:
            info_label.setText(
                "経度 %.6f, 緯度 %.6f<br>"
                "<span style='color:gray;'>スナップ距離 %.1f m / 連結成分 %s</span>"
                % (
                    snap.snapped_lon, snap.snapped_lat,
                    snap.distance_m,
                    self.snapper.component_of(snap.local_id) if self.snapper else "?",
                )
            )

    def _update_buttons(self) -> None:
        downloading = self.current_download_task is not None
        building = self.current_build_task is not None
        routing = self.current_route_task is not None
        busy = downloading or building or routing
        graph_built = self.graph_builder.is_built

        # ダウンロード
        self.btn_update.setEnabled(not busy and self.downloader is not None)
        self.btn_dl_cancel.setEnabled(downloading)
        self.btn_refresh.setEnabled(not busy)

        # グラフ
        self.btn_build.setEnabled(not busy and self.graph_builder.can_build())
        self.btn_build_cancel.setEnabled(building)
        self.btn_reset_graph.setEnabled(not busy and graph_built)

        # ルート計算
        ready_for_calc = (
            graph_built
            and self.start_snap is not None and self.start_snap.ok
            and self.end_snap is not None and self.end_snap.ok
            and self.start_snap.local_id != self.end_snap.local_id
        )
        self.btn_calc.setEnabled(not busy and ready_for_calc)
        self.btn_calc_cancel.setEnabled(routing)
        self.btn_clear_routes.setEnabled(not busy and self.current_result is not None)

        # エクスポート
        has_result = self.current_result is not None and not self.current_result.is_empty()
        self.btn_export_gpkg.setEnabled(not busy and has_result)
        self.btn_export_shp.setEnabled(not busy and has_result)

        # ポイント入力ボタン (マップピック中は他方を無効化)
        for k in ("start", "end"):
            btn_pick: QPushButton = getattr(self, "_%s_btn_pick" % k)
            btn_clear: QPushButton = getattr(self, "_%s_btn_clear" % k)
            tabs: QTabWidget = getattr(self, "_%s_tabs" % k)
            coord_widget: CoordInputWidget = getattr(self, "_%s_coord_widget" % k)

            tool_active_self = (self._map_tool_owner == k)
            tool_active_other = (self._map_tool_owner is not None and self._map_tool_owner != k)

            btn_pick.setEnabled(graph_built and not tool_active_other and not busy)
            btn_pick.setText("クリック待ち... (キャンセル)" if tool_active_self else "マップから取得")
            btn_clear.setEnabled(not busy and getattr(self, "%s_snap" % k) is not None)
            coord_widget.setEnabled(graph_built and not busy and not tool_active_other)

    # ==================================================================
    # ダウンロード制御
    # ==================================================================
    def _on_refresh_clicked(self) -> None:
        self._refresh_cache_status()
        self._refresh_graph_status()
        self._update_buttons()

    def _on_update_clicked(self) -> None:
        if self.downloader is None:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "設定ファイル未読込のためダウンロードできません"
            )
            return
        if self.current_download_task is not None:
            return

        self.dl_progress.setValue(0)
        self.dl_progress.setVisible(True)

        task = DownloadTask(downloader=self.downloader, cache=self.cache)
        task.progressChanged.connect(self._on_dl_progress)
        task.taskCompleted.connect(self._on_dl_task_completed)
        task.taskTerminated.connect(self._on_dl_task_terminated)
        self.current_download_task = task

        QgsApplication.taskManager().addTask(task)
        self._update_buttons()
        self.iface.messageBar().pushInfo(
            "RoutePlannerJP", "ダウンロード開始 (バックグラウンド処理)"
        )

    def _on_dl_cancel_clicked(self) -> None:
        if self.current_download_task is not None:
            self.current_download_task.cancel()

    def _on_open_folder_clicked(self) -> None:
        cache_dir = self.cache.cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        url = QUrl.fromLocalFile(str(cache_dir))
        ok = QDesktopServices.openUrl(url)
        if not ok:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP",
                "フォルダを開けませんでした: %s" % cache_dir,
            )

    def _on_dl_progress(self, value: float) -> None:
        self.dl_progress.setValue(int(value))

    def _on_dl_task_completed(self) -> None:
        self._finish_dl_task("ダウンロード完了", success=True)

    def _on_dl_task_terminated(self) -> None:
        self._finish_dl_task("ダウンロードが中断されました", success=False)

    def _finish_dl_task(self, msg: str, success: bool) -> None:
        self.dl_progress.setVisible(False)
        self.current_download_task = None
        if success and self.graph_builder.is_built:
            self.iface.messageBar().pushInfo(
                "RoutePlannerJP",
                "データが更新されました。グラフを再構築してください。",
            )
        self._refresh_cache_status()
        self._refresh_graph_status()
        self._update_buttons()
        bar = self.iface.messageBar()
        if success:
            bar.pushSuccess("RoutePlannerJP", msg)
        else:
            bar.pushWarning("RoutePlannerJP", msg)

    # ==================================================================
    # グラフ構築制御
    # ==================================================================
    def _on_build_clicked(self) -> None:
        if not self.graph_builder.can_build():
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP",
                "道路データ (edges / nodes) がキャッシュにありません。"
                "まず「データ更新」を実行してください。",
            )
            return
        if self.current_build_task is not None:
            return
        # 既存グラフ破棄 + 結果クリア
        if self.graph_builder.is_built:
            self._discard_graph_and_routes()

        self.build_progress.setValue(0)
        self.build_progress.setVisible(True)
        self.build_message_label.setText("開始しています...")
        self.build_message_label.setVisible(True)

        # チェックボックスから FilterSpec を構築
        filter_spec = FilterSpec(
            include_other_class=self.chk_other_class.isChecked(),
            include_under_3m=self.chk_under_3m.isChecked(),
            include_unknown_width=self.chk_unknown_width.isChecked(),
        )

        task = BuildTask(graph_builder=self.graph_builder, filter_spec=filter_spec)
        task.progressChanged.connect(self._on_build_progress)
        task.statusMessage.connect(self._on_build_status)
        task.taskCompleted.connect(self._on_build_task_completed)
        task.taskTerminated.connect(self._on_build_task_terminated)
        self.current_build_task = task

        QgsApplication.taskManager().addTask(task)
        self._update_buttons()
        self.iface.messageBar().pushInfo(
            "RoutePlannerJP", "グラフ構築を開始しました (バックグラウンド処理)"
        )

    def _on_build_cancel_clicked(self) -> None:
        if self.current_build_task is not None:
            self.current_build_task.cancel()

    def _on_reset_graph_clicked(self) -> None:
        if self.graph_builder.is_built:
            self._discard_graph_and_routes()
            self.iface.messageBar().pushInfo("RoutePlannerJP", "グラフを破棄しました")

    def _on_build_progress(self, value: float) -> None:
        self.build_progress.setValue(int(value))

    def _on_build_status(self, message: str) -> None:
        self.build_message_label.setText(message)

    def _on_build_task_completed(self) -> None:
        self._finish_build_task(success=True)

    def _on_build_task_terminated(self) -> None:
        self._finish_build_task(success=False)

    def _finish_build_task(self, success: bool) -> None:
        task = self.current_build_task
        self.current_build_task = None
        self.build_progress.setVisible(False)
        self.build_message_label.setVisible(False)
        self.build_message_label.setText("")

        bar = self.iface.messageBar()
        if success and self.graph_builder.is_built:
            # ルート計算層を初期化
            self.snapper = Snapper(self.graph_builder)
            self.router = Router(self.graph_builder)
            # GeometryCache は edges_df.orig_edge_row を渡す
            try:
                dedup_to_orig = self.graph_builder.edges_df["orig_edge_row"].to_numpy().tolist()
            except Exception:
                dedup_to_orig = None
            self.geom_cache = GeometryCache(
                edges_parquet_path=self.cache.path_for("edges"),
                dedup_to_orig=dedup_to_orig,
            )
            s = self.graph_builder.stats
            bar.pushSuccess(
                "RoutePlannerJP",
                "グラフ構築完了: %s ノード / %s エッジ / 最大連結成分 %.2f%%" % (
                    f"{s.n_nodes_used:,}",
                    f"{s.n_edges_kept:,}",
                    s.largest_component_ratio * 100.0,
                ),
            )
            # ABR 都道府県プルダウンを (利用可能なら) 読み込む
            if self.abr.is_available():
                self._ensure_abr_pref_loaded("start")
                self._ensure_abr_pref_loaded("end")
        else:
            self.snapper = None
            self.router = None
            self.geom_cache = None
            if task is not None and task.error_message:
                bar.pushWarning("RoutePlannerJP", "グラフ構築失敗: %s" % task.error_message)
            else:
                bar.pushWarning("RoutePlannerJP", "グラフ構築が中断されました")
        self._refresh_graph_status()
        self._update_buttons()

    def _discard_graph_and_routes(self) -> None:
        """グラフと結果を全部捨てる."""
        self._cancel_map_tool_if_any()
        self.graph_builder.reset()
        self.snapper = None
        self.router = None
        if self.geom_cache is not None:
            self.geom_cache.clear()
        self.geom_cache = None
        self.start_snap = None
        self.end_snap = None
        self.current_result = None
        self.result_model.set_collection(None)
        remove_route_layers()
        self._refresh_graph_status()
        self._refresh_route_panel()
        self._update_buttons()

    # ==================================================================
    # 起点・終点入力制御 (Phase 5)
    # ==================================================================
    def _on_map_pick_clicked(self, kind: str) -> None:
        """「マップから取得」ボタンクリック."""
        if self._map_tool_owner == kind:
            # トグル: もう一度押されたらキャンセル
            self._cancel_map_tool_if_any()
            self._update_buttons()
            return
        if not self.graph_builder.is_built:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "先にグラフを構築してください"
            )
            return
        canvas = self.iface.mapCanvas()
        self._prev_map_tool = canvas.mapTool()
        self._map_tool = MapClickSelector(canvas)
        self._map_tool.pointSelected.connect(
            lambda lon, lat, k=kind: self._on_map_clicked_at(k, lon, lat)
        )
        canvas.setMapTool(self._map_tool)
        self._map_tool_owner = kind
        self._update_buttons()
        self.iface.messageBar().pushInfo(
            "RoutePlannerJP",
            "マップキャンバスをクリックして%s地点を選択してください" % ("起点" if kind == "start" else "終点"),
        )

    def _on_map_clicked_at(self, kind: str, lon: float, lat: float) -> None:
        self._apply_point_selection(kind, lon, lat)
        self._cancel_map_tool_if_any()
        self._update_buttons()

    def _on_coord_entered(self, kind: str, lon: float, lat: float) -> None:
        if not self.graph_builder.is_built:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "先にグラフを構築してください"
            )
            return
        self._apply_point_selection(kind, lon, lat)
        self._update_buttons()

    def _apply_point_selection(self, kind: str, lon: float, lat: float) -> None:
        """共通ロジック: snap + UI 反映."""
        if self.snapper is None:
            return
        snap = self.snapper.snap(lon, lat)
        setattr(self, "%s_snap" % kind, snap)
        # 座標タブにも表示同期
        coord_widget: CoordInputWidget = getattr(self, "_%s_coord_widget" % kind)
        coord_widget.set_value(snap.query_lon, snap.query_lat)
        self._refresh_point_label(kind)

        if not snap.within_threshold:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP",
                "最寄りノードまでの距離が %.0f m あります (閾値 500m)。別の地点を選んでください。"
                % snap.distance_m,
            )

    def _on_clear_point(self, kind: str) -> None:
        setattr(self, "%s_snap" % kind, None)
        coord_widget: CoordInputWidget = getattr(self, "_%s_coord_widget" % kind)
        coord_widget.clear()
        self._refresh_point_label(kind)
        self._update_buttons()

    def _cancel_map_tool_if_any(self) -> None:
        if self._map_tool is None:
            return
        canvas = self.iface.mapCanvas()
        try:
            if self._prev_map_tool is not None:
                canvas.setMapTool(self._prev_map_tool)
            else:
                canvas.unsetMapTool(self._map_tool)
        except Exception:
            pass
        self._map_tool = None
        self._map_tool_owner = None
        self._prev_map_tool = None

    # ==================================================================
    # 経路計算 (Phase 4-6)
    # ==================================================================
    def _on_calc_clicked(self) -> None:
        if self.current_route_task is not None:
            return
        if self.router is None or self.start_snap is None or self.end_snap is None:
            return
        if not (self.start_snap.ok and self.end_snap.ok):
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "起点・終点を正しく選択してください"
            )
            return
        if self.start_snap.local_id == self.end_snap.local_id:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "起点と終点が同じノードにスナップされています"
            )
            return

        # 連結成分の高速チェック
        if self.snapper is not None and not self.snapper.reachable(
            self.start_snap.local_id, self.end_snap.local_id
        ):
            self.iface.messageBar().pushCritical(
                "RoutePlannerJP",
                "起点と終点が異なる連結成分にあります (到達不可能)",
            )
            return

        # bbox マージンを UI から反映
        self.router.bbox_margin_km = float(self.spin_margin.value())

        # 通行不能ポリゴン → 通行不可ノードを計算
        forbidden_nodes = None
        layer = self.cmb_poly_layer.currentLayer()
        if layer is not None:
            try:
                shapes = extract_polygon_shapes_from_layer(
                    layer,
                    selected_only=self.chk_poly_selected_only.isChecked(),
                )
                if shapes:
                    forbidden_nodes = nodes_in_polygons(self.graph_builder, shapes)
                    n_forbidden = len(forbidden_nodes) if forbidden_nodes is not None else 0
                    self.iface.messageBar().pushInfo(
                        "RoutePlannerJP",
                        "通行不能ポリゴン: %d ノードを除外します" % n_forbidden,
                    )
            except Exception as e:  # noqa: BLE001
                self.iface.messageBar().pushWarning(
                    "RoutePlannerJP", "通行不能ポリゴンの処理に失敗: %s" % e
                )
                forbidden_nodes = None

        self.calc_progress.setValue(0)
        self.calc_progress.setVisible(True)
        self.calc_message_label.setText("経路探索の準備中...")
        self.calc_message_label.setVisible(True)

        task = RouteTask(
            router=self.router,
            src_local=self.start_snap.local_id,
            dst_local=self.end_snap.local_id,
            forbidden_nodes=forbidden_nodes,
        )
        task.progressChanged.connect(self._on_calc_progress)
        task.statusMessage.connect(self._on_calc_status)
        task.taskCompleted.connect(self._on_calc_task_completed)
        task.taskTerminated.connect(self._on_calc_task_terminated)
        self.current_route_task = task

        QgsApplication.taskManager().addTask(task)
        self._update_buttons()

    def _on_calc_cancel_clicked(self) -> None:
        if self.current_route_task is not None:
            self.current_route_task.cancel()

    def _on_calc_progress(self, value: float) -> None:
        self.calc_progress.setValue(int(value))

    def _on_calc_status(self, message: str) -> None:
        self.calc_message_label.setText(message)

    def _on_calc_task_completed(self) -> None:
        self._finish_calc_task(success=True)

    def _on_calc_task_terminated(self) -> None:
        self._finish_calc_task(success=False)

    def _finish_calc_task(self, success: bool) -> None:
        task = self.current_route_task
        self.current_route_task = None
        self.calc_progress.setVisible(False)
        self.calc_message_label.setVisible(False)
        self.calc_message_label.setText("")

        bar = self.iface.messageBar()
        if success and task is not None and task.result is not None:
            self.current_result = task.result
            self.result_model.set_collection(task.result)
            self._refresh_route_panel()
            # 描画
            try:
                if self.geom_cache is not None:
                    render_route_collection(task.result, self.geom_cache)
            except Exception as e:  # noqa: BLE001
                bar.pushCritical("RoutePlannerJP", "描画エラー: %s" % e)
            d = len(task.result.distance_routes)
            t = len(task.result.time_routes)
            bar.pushSuccess(
                "RoutePlannerJP",
                "経路計算完了 (距離 %d / 時間 %d / %.1fs)" % (d, t, task.result.calc_time_s),
            )
        else:
            if task is not None and task.error_kind == "different_component":
                bar.pushCritical("RoutePlannerJP", "経路なし: " + (task.error_message or ""))
            elif task is not None and task.error_message:
                bar.pushWarning("RoutePlannerJP", "経路計算失敗: %s" % task.error_message)
            else:
                bar.pushWarning("RoutePlannerJP", "経路計算が中断されました")

        self._update_buttons()

    def _on_clear_routes_clicked(self) -> None:
        remove_route_layers()
        self.current_result = None
        self.result_model.set_collection(None)
        self._refresh_route_panel()
        self._update_buttons()
        self.iface.messageBar().pushInfo("RoutePlannerJP", "結果をクリアしました")

    def _on_result_row_clicked(self, index) -> None:
        if not index.isValid():
            return
        route = self.result_model.route_at(index.row())
        if route is None or route.geometry is None:
            return
        # geometry の bounding box にキャンバスをズーム
        try:
            bbox = route.geometry.boundingBox()
            if bbox is None or bbox.isEmpty():
                return
            # 少しマージン
            bbox = QgsRectangle(
                bbox.xMinimum() - 0.001, bbox.yMinimum() - 0.001,
                bbox.xMaximum() + 0.001, bbox.yMaximum() + 0.001,
            )
            canvas = self.iface.mapCanvas()
            # 描画は EPSG:6668 のレイヤなので、canvas の CRS によっては transform が必要
            # QGIS の zoom は内部で CRS を扱うので setExtent + 再描画でいける
            from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
            target_crs = canvas.mapSettings().destinationCrs()
            src_crs = QgsCoordinateReferenceSystem("EPSG:6668")
            if src_crs != target_crs:
                tr = QgsCoordinateTransform(src_crs, target_crs, QgsProject.instance())
                bbox = tr.transformBoundingBox(bbox)
            canvas.setExtent(bbox)
            canvas.refresh()
        except Exception:
            pass

    # ==================================================================
    # その他
    # ==================================================================
    def _on_export_clicked(self, fmt: str) -> None:
        """結果を GeoPackage / Shapefile にエクスポート."""
        if self.current_result is None or self.current_result.is_empty():
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "エクスポートする結果がありません"
            )
            return
        if self.geom_cache is None:
            self.iface.messageBar().pushWarning(
                "RoutePlannerJP", "ジオメトリキャッシュが未初期化です"
            )
            return

        if fmt == "shp":
            caption = "Shapefile として保存"
            filt = "Shapefile (*.shp)"
        else:
            caption = "GeoPackage として保存"
            filt = "GeoPackage (*.gpkg)"

        default_name = suggest_filename(fmt)
        path, _ = QFileDialog.getSaveFileName(self, caption, default_name, filt)
        if not path:
            return  # キャンセル

        # 拡張子補完
        ext = ".shp" if fmt == "shp" else ".gpkg"
        if not path.lower().endswith(ext):
            path += ext

        ok, msg = export_routes(
            self.current_result, self.geom_cache, path, fmt=fmt
        )
        bar = self.iface.messageBar()
        if ok:
            bar.pushSuccess("RoutePlannerJP", msg)
        else:
            bar.pushCritical("RoutePlannerJP", msg)

    def closeEvent(self, event):  # noqa: N802 (Qt API)
        """ドックが閉じられるとき、マップツールを片付ける."""
        self._cancel_map_tool_if_any()
        super().closeEvent(event)
