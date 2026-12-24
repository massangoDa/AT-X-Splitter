#!/usr/bin/env python3
"""メインウィンドウの画面構築とショートカット。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import theme
from PySide6.QtCore import (
    QSettings,
    QSize,
    QUrl,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QDesktopServices,
    QFont,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from theme import (
    THEMES,
    mono_font,
    ui_font,
)
from ui_widgets import (
    AmberCheck,
    BrandMark,
    CheckHeader,
    CueTable,
    Dot,
    ElidedLabel,
    EmptyPage,
    FieldBox,
    FilmStrip,
    JobTabBar,
    StartThumbnailStrip,
    StatusChip,
    Swatch,
    TimeDelegate,
    make_icon,
    theme_icon,
)
from time_utils import fmt
from win_common import VERSION


class WinUiMixin:
    # ---------- construction ----------
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # topbar
        top = QWidget()
        top.setObjectName("topbar")
        top.setFixedHeight(52)
        t = QHBoxLayout(top)
        t.setContentsMargins(22, 0, 22, 0)
        t.setSpacing(9)
        t.addWidget(BrandMark(18))
        brand = QLabel("AT-X Splitter")
        brand.setObjectName("brandName")
        brand.setFont(ui_font(13, QFont.Weight.DemiBold))
        brand.setAccessibleName("ブランドロゴ")
        brand.setAccessibleDescription("AT-X Splitter のブランド名です")
        t.addWidget(brand)
        self.about_btn = QPushButton("?", self)
        self.about_btn.setObjectName("ver")
        self.about_btn.setFixedSize(32, 32)
        self.about_btn.setCursor(Qt.PointingHandCursor)
        self.about_btn.setToolTip(f"AT-X Splitter {VERSION} - About")
        self.about_btn.setAccessibleName("バージョン情報")
        self.about_btn.setAccessibleDescription(f"アプリケーションのバージョン情報を表示します。{VERSION}")
        t.addWidget(self.about_btn)
        sub = QLabel("連結録画の分割")
        sub.setObjectName("brandSub")
        t.addWidget(sub)
        t.addStretch(1)
        self.chip = StatusChip()
        self.chip.hide()
        t.addWidget(self.chip)
        self.detail_btn = QPushButton("超詳細", self)
        self.detail_btn.setObjectName("ver")
        self.detail_btn.setFixedHeight(32)
        self.detail_btn.setCheckable(True)
        self.detail_btn.setCursor(Qt.PointingHandCursor)
        self.detail_btn.setToolTip(
            "候補・証拠・ロゴ・判定理由などの詳細情報を表示します。"
            "状態は保存され、次回起動時も維持されます。")
        self.detail_btn.setAccessibleName("超詳細モード")
        t.addWidget(self.detail_btn)
        self.theme_btn = QPushButton("配色 ▾", self)
        self.theme_btn.setObjectName("ver")
        self.theme_btn.setFixedHeight(32)
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setIcon(theme_icon(self.theme_key, 14))
        self.theme_btn.setIconSize(QSize(14, 14))
        self.theme_btn.setToolTip(
            f"テーマ（配色）: {THEMES[self.theme_key]['name']}")
        self.theme_btn.setAccessibleName("配色を変更")
        self.theme_btn.setAccessibleDescription("アプリケーションの配色テーマを選択します")
        t.addWidget(self.theme_btn)
        outer.addWidget(top)
        self.detail_bar = self._build_detail_bar()
        self.detail_bar.hide()
        outer.addWidget(self.detail_bar)

        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)

        self.empty_page = EmptyPage()
        self.stack.addWidget(self.empty_page)

        self.loaded_page = QWidget()
        self.stack.addWidget(self.loaded_page)
        lp = QVBoxLayout(self.loaded_page)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(0)
        self.main = QWidget()
        lp.addWidget(self.main, 1)
        ml = QVBoxLayout(self.main)
        ml.setContentsMargins(18, 22, 14, 22)
        ml.setSpacing(14)

        # Job tabs (画面上部のタブ)
        self.job_list = JobTabBar()
        ml.addWidget(self.job_list)

        # file row
        file_row = QWidget()
        file_row.setMinimumHeight(64)
        fr = QHBoxLayout(file_row)
        fr.setContentsMargins(0, 0, 0, 0)
        fr.setSpacing(26)
        self.file_name = ElidedLabel(Qt.ElideMiddle, theme.COL["bone"])
        self.file_name.setObjectName("fileName")
        self.file_name.setFont(ui_font(17, QFont.Weight.Medium))
        self.file_name.setMinimumWidth(120)
        self.file_name.setAccessibleName("選択中のファイル名")
        self.file_name.setAccessibleDescription("処理対象の動画ファイル名を表示しています")
        fr.addWidget(self.file_name, 1)
        specs = QFrame()
        specs.setObjectName("specs")
        sh = QHBoxLayout(specs)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(0)
        self.spec_len = self._spec("全長")
        self.spec_n = self._spec("話数", "話")
        self.spec_period = self._spec("1話の周期", "分")
        self.spec_gap = self._spec("CM・間隔", "分")
        for s in (self.spec_len, self.spec_n, self.spec_period, self.spec_gap):
            sh.addWidget(s)
        fr.addWidget(specs)
        self.replace_btn = QPushButton("ファイルを差し替え")
        self.replace_btn.setObjectName("replaceBtn")
        self.replace_btn.setFixedHeight(30)
        self.replace_btn.setCursor(Qt.PointingHandCursor)
        self.replace_btn.setToolTip("別の動画ファイルに差し替えます（Ctrl+O）")
        self.replace_btn.setAccessibleName("ファイルを差し替える")
        self.replace_btn.setAccessibleDescription("処理対象の動画ファイルを差し替えます")
        fr.addWidget(self.replace_btn)
        ml.addWidget(file_row)

        # timeline
        tl = QWidget()
        tv = QVBoxLayout(tl)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(0)
        tl_head = QHBoxLayout()
        tl_head.setContentsMargins(0, 0, 0, 0)
        tl_head.setSpacing(14)
        tl_title = QLabel("話の並び")
        tl_title.setObjectName("tlTitle")
        tl_head.addWidget(tl_title)
        tl_head.addStretch(1)
        for kind, text in (("frame", "本編"), ("gap", "CM・間隔"),
                           ("sel", "選択中の話"), ("lock", "固定"),
                           ("exclude", "検出除外")):
            tl_head.addSpacing(10)
            tl_head.addWidget(Swatch(kind))
            lab = QLabel(text)
            lab.setObjectName("legendLabel")
            lab.setToolTip({"frame": "本編の区間（書き出す部分）",
                            "gap": "CMなどの間隔（書き出さない部分）",
                            "sel": "いま選択している話",
                            "lock": "固定した境界（右クリックで解除）",
                            "exclude": "自動検出の対象外にした境界"
                                       "（手動編集は可能・右クリックで解除）"}[kind])
            tl_head.addWidget(lab)
        tv.addLayout(tl_head)
        tv.addSpacing(6)
        self.strip = FilmStrip()
        tv.addWidget(self.strip)
        tl_foot = QHBoxLayout()
        tl_foot.setContentsMargins(0, 0, 0, 0)
        tl_foot.setSpacing(14)
        self.tl_info = QWidget()
        ti = QHBoxLayout(self.tl_info)
        ti.setContentsMargins(0, 0, 0, 0)
        ti.setSpacing(9)
        self.tl_ep = QLabel("")
        self.tl_ep.setObjectName("tlEp")
        self.tl_ep.setFont(mono_font(10))
        self.tl_ep.setAccessibleName("選択中の話数")
        self.tl_start = QLabel("")
        self.tl_start.setObjectName("tlTime")
        self.tl_start.setFont(mono_font(11))
        self.tl_start.setAccessibleName("開始時刻")
        self.tl_arrow = QLabel("→")
        self.tl_arrow.setObjectName("tlArrow")
        self.tl_arrow.setFont(mono_font(10))
        self.tl_end = QLabel("")
        self.tl_end.setObjectName("tlTime")
        self.tl_end.setFont(mono_font(11))
        self.tl_end.setAccessibleName("終了時刻")
        self.tl_len = QLabel("")
        self.tl_len.setObjectName("tlLen")
        self.tl_len.setFont(mono_font(10))
        self.tl_len.setAccessibleName("再生時間")
        for w in (self.tl_ep, self.tl_start, self.tl_arrow, self.tl_end):
            ti.addWidget(w)
        ti.addSpacing(2)
        ti.addWidget(self.tl_len)
        tl_foot.addWidget(self.tl_info)
        tl_foot.addStretch(1)
        hint = QLabel(
            "話を選ぶと表の該当行が選択されます ／ "
            "黄色の境界をドラッグで調整（候補へ吸着） ／ "
            "←→で選択話の終了を前後の候補へ ／ Nで次の要確認 ／ Pで終了をプレビュー ／ "
            "右クリックで固定・検出除外")
        hint.setObjectName("tlHint")
        tl_foot.addWidget(hint)
        tv.addSpacing(7)
        tv.addLayout(tl_foot)
        ml.addWidget(tl)

        # body: settings | rule | cue
        body = QWidget()
        bh = QHBoxLayout(body)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(26)
        self.sidebar = self._build_sidebar()
        bh.addWidget(self.sidebar)
        rule = QFrame()
        rule.setObjectName("themeRule")
        rule.setFixedWidth(1)
        bh.addWidget(rule)
        cue = self._build_cue()
        bh.addWidget(cue, 1)
        ml.addWidget(body, 1)

        # deck
        self.deck = self._build_deck()
        lp.addWidget(self.deck)

        self.stack.setCurrentWidget(self.empty_page)

    def _build_detail_bar(self):
        bar = QFrame()
        bar.setObjectName("detailBar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(18, 7, 18, 7)
        row.setSpacing(10)
        title = QLabel("超詳細")
        title.setObjectName("cueTitle")
        row.addWidget(title)
        self.detail_summary_label = QLabel("選択中の話をインスペクタで確認")
        self.detail_summary_label.setObjectName("snapNote")
        row.addWidget(self.detail_summary_label, 1)
        self.detail_buttons = {}
        for key, text in (("snap", "境界を自動補正"),):
            btn = QPushButton(text)
            btn.setObjectName("snapBtn")
            btn.setFixedHeight(32)
            btn.setCursor(Qt.PointingHandCursor)
            row.addWidget(btn)
            self.detail_buttons[key] = btn
        return bar

    def _build_detail_tabs(self):
        tabs = QTabWidget()
        tabs.setObjectName("detailTabs")
        tabs.setFixedHeight(240)
        self.detail_summary = QLabel()
        self.detail_summary.setObjectName("detailSummary")
        self.detail_summary.setWordWrap(True)
        self.detail_summary.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.detail_summary.setContentsMargins(14, 12, 14, 12)
        tabs.addTab(self.detail_summary, "概要")
        self.detail_candidates = QPlainTextEdit()
        self.detail_logo = QPlainTextEdit()
        self.detail_learning = QPlainTextEdit()
        self.detail_panel = QPlainTextEdit()
        for edit in (self.detail_candidates, self.detail_logo,
                     self.detail_learning, self.detail_panel):
            edit.setObjectName("detailPanel")
            edit.setReadOnly(True)
            edit.setLineWrapMode(QPlainTextEdit.NoWrap)
            edit.setFont(mono_font(10))
        tabs.addTab(self.detail_candidates, "候補")
        tabs.addTab(self.detail_logo, "ロゴ")
        self.detail_learning.setPlainText(
            "「操作」タブから学習集計・学習リプレイ・最新学習イベントを選ぶと、ここに表示されます。")
        tabs.addTab(self.detail_learning, "学習")
        ops = QWidget()
        grid = QGridLayout(ops)
        grid.setContentsMargins(14, 12, 14, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        groups = [
            ("ファイル", [("open_file", "ファイルを開く／差し替え"),
                          ("open_dir", "出力フォルダ"),
                          ("theme", "配色"), ("about", "バージョン情報")]),
            ("検出・補正", [("logo", "AT-Xロゴ検出"),
                            ("logo_ref", "ロゴ参照画像を作成"),
                            ("align", "終了位置を揃える"),
                            ("reverify", "要確認を再検証"),
                            ("reverify_result", "再検証結果を確認"),
                            ("range_clear", "検出範囲を全体へ")]),
            ("確認", [("review_prev", "前の要確認"),
                      ("review_next", "次の要確認"),
                      ("preview_start", "開始をプレビュー"),
                      ("preview_end", "終了をプレビュー"),
                      ("prev_episode", "前の話"),
                      ("next_episode", "次の話")]),
            ("編集", [("check_all", "全話を選択"),
                      ("check_none", "全話を解除"),
                      ("toggle_long", "選択話の長尺を切替"),
                      ("end_prev", "終了を前の候補へ"),
                      ("end_next", "終了を次の候補へ")]),
            ("実行", [("cleanup", "元動画を移動して削除")]),
            ("診断", [("detail_current", "現在話の詳細"),
                      ("copy_detail", "診断をコピー"),
                      ("save_detail", "診断を保存"),
                      ("learning_summary", "学習集計"),
                      ("learning_replay", "学習リプレイ"),
                      ("learning_latest", "最新学習イベント"),
                      ("open_cache", "キャッシュを開く"),
                      ("open_logs", "記録フォルダを開く"),
                      ("open_config", "設定フォルダを開く")]),
        ]
        row = 0
        for group_name, actions in groups:
            label = QLabel(group_name)
            label.setObjectName("fieldCaption")
            grid.addWidget(label, row, 0)
            for col, (key, text) in enumerate(actions, 1):
                btn = QPushButton(text)
                btn.setObjectName("detailOpBtn")
                btn.setFixedHeight(30)
                btn.setCursor(Qt.PointingHandCursor)
                grid.addWidget(btn, row + (col - 1) // 3,
                               1 + (col - 1) % 3)
                self.detail_buttons[key] = btn
            row += (len(actions) + 2) // 3
        grid.setColumnStretch(4, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(ops)
        tabs.addTab(scroll, "操作")
        tabs.addTab(self.detail_panel, "生データ")
        return tabs

    def _spec(self, caption, unit=""):
        w = QWidget()
        w.setMinimumWidth(96)
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 0, 12, 0)
        v.setSpacing(5)
        c = QLabel(caption)
        c.setObjectName("specCaption")
        v.addWidget(c)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        val = QLabel("—")
        val.setObjectName("specValue")
        val.setFont(mono_font(12))
        row.addWidget(val)
        if unit:
            u = QLabel(unit)
            u.setObjectName("specUnit")
            row.addWidget(u)
        else:
            u = None
        row.addStretch(1)
        v.addLayout(row)
        w.value = val
        w.unit = u
        return w

    def _field_group(self, caption, spin, unit):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        c = QLabel(caption)
        c.setObjectName("fieldCaption")
        c.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        h.addWidget(c, 0)
        box = FieldBox(spin, unit)
        h.addWidget(box, 1)
        h.addStretch(1)
        w.box = box
        return w

    def _build_sidebar(self):
        pane = QWidget()
        pane.setObjectName("settingsPane")
        pane.setFixedWidth(268)
        v = QVBoxLayout(pane)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = QLabel("分割の設定")
        title.setObjectName("setTitle")
        head.addWidget(title)
        head.addStretch(1)
        self.reset_link = QPushButton("周期を自動で計算")
        self.reset_link.setObjectName("linkBtn")
        self.reset_link.setCursor(Qt.PointingHandCursor)
        f = ui_font(10)
        f.setUnderline(True)
        self.reset_link.setFont(f)
        head.addWidget(self.reset_link)
        v.addLayout(head)
        v.addSpacing(9)
        rule = QFrame()
        rule.setObjectName("themeRule")
        rule.setFixedHeight(1)
        v.addWidget(rule)
        v.addSpacing(12)

        self.period = QDoubleSpinBox()
        self.period.setRange(10, 90)
        self.period.setDecimals(2)
        self.period.setSingleStep(0.5)
        self.period.setValue(30.0)
        self.length = QDoubleSpinBox()
        self.length.setRange(10, 60)
        self.length.setDecimals(2)
        self.length.setSingleStep(0.25)
        self.length.setValue(24.0)
        self.skip = QDoubleSpinBox()
        self.skip.setRange(0, 30)
        self.skip.setDecimals(1)
        self.skip.setSingleStep(0.5)
        self.skip.setValue(2.0)
        self.preview_spin = QSpinBox()
        self.preview_spin.setRange(1, 30)
        self.preview_spin.setValue(5)

        self.period.setToolTip("CMを含めた1話あたりの長さ（分）。自動で計算した値から調整します。")
        self.period.setAccessibleName("1話の周期")
        self.period.setAccessibleDescription("CMを含めた1話あたりの長さを指定します（分単位）")
        self.length.setToolTip("本編1話の長さ（分）。境界の基準になります。")
        self.length.setAccessibleName("本編の長さ")
        self.length.setAccessibleDescription("本編の各話の長さを指定します（分単位）")
        self.skip.setToolTip("1話目の先頭にあるCMを、書き出しの起点から差し引く秒数。")
        self.skip.setAccessibleName("先頭スキップ")
        self.skip.setAccessibleDescription("1話目の先頭にあるCMの長さを、書き出しの起点から差し引く秒数")
        self.preview_spin.setToolTip("▶を押したときのプレビューで、前後に何秒見るか。")
        self.preview_spin.setAccessibleName("プレビュー前後")
        self.preview_spin.setAccessibleDescription("プレビュー時に前後に何秒見るかを指定します（秒単位）")

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(12)
        grid.addWidget(self._field_group("1話の周期", self.period, "分"), 0, 0)
        grid.addWidget(self._field_group("本編の長さ", self.length, "分"), 0, 1)
        grid.addWidget(self._field_group("先頭スキップ", self.skip, "秒"), 1, 0)
        grid.addWidget(self._field_group("プレビュー前後", self.preview_spin, "秒"), 1, 1)
        v.addLayout(grid)
        v.addSpacing(14)

        self.noover = AmberCheck("既存ファイルは上書きしない")
        self.noover.setChecked(True)
        self.noover.setAccessibleName("既存ファイルは上書きしない")
        self.noover.setAccessibleDescription("分割先に既存ファイルがある場合は上書きしません")
        self.autosnap = AmberCheck("読み込み後・長尺変更後に自動補正する")
        self.autosnap.setChecked(True)
        self.autosnap.setAccessibleName("読み込み後・長尺変更後に自動補正する")
        self.autosnap.setAccessibleDescription(
            "ファイルを読み込んだ後と長尺設定を変更した後に、境界を自動的に補正します")
        v.addWidget(self.noover)
        v.addSpacing(8)
        v.addWidget(self.autosnap)
        v.addSpacing(15)

        self.snap_btn = QPushButton("境界を自動で補正")
        self.snap_btn.setObjectName("snapBtn")
        self.snap_btn.setFixedHeight(36)
        self.snap_btn.setCursor(Qt.PointingHandCursor)
        self.snap_btn.setIcon(make_icon("snap", theme.COL["mute"]))
        self.snap_btn.setIconSize(QSize(14, 14))
        self.snap_btn.setToolTip(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を探します（Ctrl+R）")
        self.snap_btn.setAccessibleName("境界を自動で補正")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を自動的に検出します")
        v.addWidget(self.snap_btn)
        v.addSpacing(7)
        note = QLabel("黒・無音・音の変化・場面転換から、各話の切れ目を探します。")
        note.setObjectName("snapNote")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addSpacing(8)
        # AT-Xロゴ検出。独立した処理で、終了しても境界位置は変わらない。
        # 検出結果は候補の根拠（吸着理由）としてだけ使われる。
        self.logo_btn = QPushButton("AT-Xロゴを検出")
        self.logo_btn.setObjectName("reverifyBtn")
        self.logo_btn.setFixedHeight(32)
        self.logo_btn.setCursor(Qt.PointingHandCursor)
        self.logo_btn.setToolTip(
            "動画全体（指定範囲がある場合はその範囲）を低負荷で走査し、"
            "AT-Xロゴの出現を各話の開始境界へ対応付けます。"
            "検出結果は境界候補・探索中心として使われ、固定・除外・"
            "手動の境界やロゴだけでは位置を確定しません。")
        self.logo_btn.setAccessibleName("AT-Xロゴを検出")
        self.logo_btn.setAccessibleDescription(
            "動画全体をAT-Xロゴの画像照合で調べ、出現を各話の開始境界へ"
            "対応付けます。検出結果は境界候補として使われます")
        v.addWidget(self.logo_btn)
        v.addSpacing(7)
        # ロゴ参照画像は配布しないため、各自の録画から作る入口を常設する。
        self.logo_ref_btn = QPushButton("ロゴ参照画像を作成")
        self.logo_ref_btn.setObjectName("reverifyBtn")
        self.logo_ref_btn.setFixedHeight(32)
        self.logo_ref_btn.setCursor(Qt.PointingHandCursor)
        self.logo_ref_btn.setToolTip(
            "AT-Xロゴが中央に大きく表示されている録画のフレームから、"
            "ロゴ検出用の参照画像を作成します")
        self.logo_ref_btn.setAccessibleName("ロゴ参照画像を作成")
        self.logo_ref_btn.setAccessibleDescription(
            "録画と時刻を指定して、ロゴ検出用の参照画像を作成します")
        v.addWidget(self.logo_ref_btn)
        v.addSpacing(7)
        # 開始位置がロゴで確定している作品では、終了位置は本編の長さから
        # 決まることが多い。終了だけ大きく外れた話を一括で揃える。
        self.align_ends_btn = QPushButton("終了位置を揃える")
        self.align_ends_btn.setObjectName("reverifyBtn")
        self.align_ends_btn.setFixedHeight(32)
        self.align_ends_btn.setCursor(Qt.PointingHandCursor)
        self.align_ends_btn.setToolTip(
            "各話の終了位置を、開始位置＋本編の長さ−2秒に揃えます"
            "（本編24分なら23分58秒）。固定・除外した終了位置は"
            "変更しません。特別MVなどで実際に長い話も短くなるため、"
            "適用前に変更内容を確認します。")
        self.align_ends_btn.setAccessibleName("終了位置を揃える")
        self.align_ends_btn.setAccessibleDescription(
            "各話の終了位置を開始位置と本編の長さから計算して揃えます")
        v.addWidget(self.align_ends_btn)
        v.addSpacing(10)
        # 指定範囲スキャン。範囲内の既存境界だけを検出対象にし、範囲外の
        # 境界・手動編集・固定・除外状態には触れない。範囲はJob単位で保持し、
        # ルーラーのドラッグからも指定できる。
        self.range_check = AmberCheck("検出範囲を指定")
        self.range_check.setToolTip(
            "オンにすると、指定した時間範囲内の境界だけを自動補正します。"
            "範囲外の境界は変更しません。タイムラインのルーラーを"
            "ドラッグして指定することもできます。")
        self.range_check.setAccessibleName("検出範囲を指定")
        self.range_check.setAccessibleDescription(
            "自動補正の対象を開始・終了時刻で指定した範囲内に限定します")
        v.addWidget(self.range_check)
        v.addSpacing(6)
        range_row = QWidget()
        rl = QHBoxLayout(range_row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(5)
        start_cap = QLabel("開始")
        start_cap.setObjectName("fieldCaption")
        self.range_start_edit = QLineEdit()
        self.range_start_edit.setPlaceholderText("30:00")
        self.range_start_edit.setFixedWidth(62)
        self.range_start_edit.setAlignment(Qt.AlignCenter)
        self.range_start_edit.setToolTip("検出を開始する時刻（例: 30:00）")
        self.range_start_edit.setAccessibleName("検出範囲の開始時刻")
        dash = QLabel("–")
        dash.setObjectName("fieldCaption")
        end_cap = QLabel("終了")
        end_cap.setObjectName("fieldCaption")
        self.range_end_edit = QLineEdit()
        self.range_end_edit.setPlaceholderText("45:00")
        self.range_end_edit.setFixedWidth(62)
        self.range_end_edit.setAlignment(Qt.AlignCenter)
        self.range_end_edit.setToolTip("検出を終了する時刻（例: 45:00）")
        self.range_end_edit.setAccessibleName("検出範囲の終了時刻")
        self.range_clear_btn = QPushButton("全体")
        self.range_clear_btn.setObjectName("linkBtn")
        self.range_clear_btn.setCursor(Qt.PointingHandCursor)
        self.range_clear_btn.setFixedHeight(24)
        self.range_clear_btn.setToolTip(
            "範囲指定を解除して、従来どおり動画全体を対象に戻します")
        self.range_clear_btn.setAccessibleName("検出範囲の指定を解除")
        for w in (start_cap, self.range_start_edit, dash, end_cap,
                  self.range_end_edit, self.range_clear_btn):
            rl.addWidget(w)
        rl.addStretch(1)
        v.addWidget(range_row)
        self.range_note = QLabel(
            "範囲内の境界だけを検出します。範囲外・固定・除外の境界は"
            "変更しません。")
        self.range_note.setObjectName("snapNote")
        self.range_note.setWordWrap(True)
        v.addWidget(self.range_note)
        v.addSpacing(8)
        # Phase 2: 要確認と判定された話だけを、手動で局所再検証する。
        self.reverify_btn = QPushButton("要確認の区間を再検証")
        self.reverify_btn.setObjectName("reverifyBtn")
        self.reverify_btn.setFixedHeight(32)
        self.reverify_btn.setCursor(Qt.PointingHandCursor)
        self.reverify_btn.setToolTip(
            "異常判定で「要確認」になった話を選び、その区間だけ境界候補を"
            "集め直して比較します。結果は確認してから適用できます。")
        self.reverify_btn.setAccessibleName("要確認の区間を再検証")
        self.reverify_btn.setAccessibleDescription(
            "異常判定で要確認になった話の境界候補を収集し直し、"
            "現在の境界と比較します。適用前に結果を確認できます")
        self.reverify_btn.hide()
        v.addWidget(self.reverify_btn)
        self.reverify_result_btn = QPushButton("再検証結果を確認")
        self.reverify_result_btn.setObjectName("reverifyReviewBtn")
        self.reverify_result_btn.setFixedHeight(32)
        self.reverify_result_btn.setCursor(Qt.PointingHandCursor)
        self.reverify_result_btn.setToolTip(
            "局所再検証の候補と現在の境界を比較し、適用するか選びます")
        self.reverify_result_btn.setAccessibleName("再検証結果を確認")
        self.reverify_result_btn.setAccessibleDescription(
            "局所再検証の結果を確認し、問題なければ境界へ適用します")
        self.reverify_result_btn.hide()
        v.addWidget(self.reverify_result_btn)
        v.addStretch(1)

        sep = QFrame()
        sep.setObjectName("finishRule")
        sep.setFixedHeight(1)
        v.addWidget(sep)
        v.addSpacing(14)
        ft = QLabel("仕上げ")
        ft.setObjectName("finishTitle")
        v.addWidget(ft)
        v.addSpacing(7)
        ftext = QLabel("全ジョブの全話を書き出せたら、分割ファイルを録画フォルダへ移し、元動画をゴミ箱に入れます。")
        ftext.setObjectName("finishText")
        ftext.setWordWrap(True)
        v.addWidget(ftext)
        v.addSpacing(10)
        self.cleanup_btn = QPushButton("元動画を移動して削除")
        self.cleanup_btn.setObjectName("cleanupBtn")
        self.cleanup_btn.setFixedHeight(32)
        self.cleanup_btn.setEnabled(False)
        self.cleanup_btn.setCursor(Qt.PointingHandCursor)
        self.cleanup_btn.setToolTip("全ジョブの分割が終わったあと、分割ファイルを録画フォルダへ移し、"
                                    "元動画をゴミ箱へ入れます。")
        self.cleanup_btn.setAccessibleName("元動画を移動して削除")
        self.cleanup_btn.setAccessibleDescription("全ジョブの分割が完了した後、分割ファイルを録画フォルダへ移し、元動画をゴミ箱へ削除します")
        v.addWidget(self.cleanup_btn)
        v.addSpacing(7)
        self.cleanup_note = QLabel("全話の分割後に使えます")
        self.cleanup_note.setObjectName("cleanupNote")
        v.addWidget(self.cleanup_note)
        return pane

    def _build_cue(self):
        cue = QWidget()
        v = QVBoxLayout(cue)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        t = QLabel("カット一覧")
        t.setObjectName("cueTitle")
        head.addWidget(t)
        head.addStretch(1)
        self.cue_count = QLabel("")
        self.cue_count.setObjectName("cueCount")
        head.addWidget(self.cue_count)
        self.review_prev_btn = QPushButton("前の要確認")
        self.review_prev_btn.setObjectName("linkBtn")
        self.review_prev_btn.setFixedHeight(24)
        self.review_prev_btn.setCursor(Qt.PointingHandCursor)
        self.review_prev_btn.setToolTip("前の要確認の話へ移動します（Shift+N）")
        self.review_prev_btn.setEnabled(False)
        head.addWidget(self.review_prev_btn)
        self.review_next_btn = QPushButton("次の要確認")
        self.review_next_btn.setObjectName("linkBtn")
        self.review_next_btn.setFixedHeight(24)
        self.review_next_btn.setCursor(Qt.PointingHandCursor)
        self.review_next_btn.setToolTip("次の要確認の話へ移動します（N）")
        self.review_next_btn.setEnabled(False)
        head.addWidget(self.review_next_btn)
        v.addLayout(head)
        v.addSpacing(8)

        self.pending_bar = QFrame()
        self.pending_bar.setObjectName("pendingBar")
        self.pending_bar.setFixedHeight(34)
        self.pending_bar.hide()
        ph = QHBoxLayout(self.pending_bar)
        ph.setContentsMargins(10, 0, 8, 0)
        ph.setSpacing(10)
        self.pending_text = QLabel("")
        self.pending_text.setObjectName("pendingText")
        ph.addWidget(self.pending_text)
        ph.addStretch(1)
        self.apply_btn = QPushButton("以降の話に反映")
        self.apply_btn.setObjectName("applyBtn")
        self.apply_btn.setFixedHeight(24)
        self.apply_btn.setCursor(Qt.PointingHandCursor)
        ph.addWidget(self.apply_btn)
        v.addWidget(self.pending_bar)
        self.pending_gap = QWidget()
        self.pending_gap.setFixedHeight(0)
        v.addWidget(self.pending_gap)

        self.table = CueTable(0, 7)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.table.setFocusPolicy(Qt.StrongFocus)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(False)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setAccessibleName("カット一覧テーブル")
        self.table.setAccessibleDescription("分割される各話の境界情報と出力ファイル名を編集します")
        self.header = CheckHeader(self.table)
        self.table.setHorizontalHeader(self.header)
        self.header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.header.setStretchLastSection(False)
        self.header.setFixedHeight(32)
        labels = ["", "話数", "出力ファイル名", "開始", "終了", "長さ", "長尺"]
        tips = {
            self.C_CHK: "分割に含める話を選ぶ。ヘッダーを押すと全選択 / 全解除。",
            self.C_EP: "元ファイルの放送順の話数（E01, E02…）。",
            self.C_NAME: "書き出すファイル名。出力先フォルダの中に作られます。",
            self.C_S: "書き出しの開始位置。ダブルクリックで修正、▶で前後にプレビュー。",
            self.C_E: "書き出しの終了位置。ダブルクリックで修正、▶で前後にプレビュー。",
            self.C_LEN: "この話の長さ。",
            self.C_LONG: "本編が通常の2倍ある話（例: 24分→48分）。",
        }
        for i, text in enumerate(labels):
            item = QTableWidgetItem(text)
            item.setToolTip(tips.get(i, ""))
            if i == self.C_LONG:
                item.setTextAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
            self.table.setHorizontalHeaderItem(i, item)
        for c, w in ((self.C_CHK, 34), (self.C_EP, 48), (self.C_S, 150),
                     (self.C_E, 150), (self.C_LEN, 78), (self.C_LONG, 46)):
            self.header.setSectionResizeMode(c, QHeaderView.Fixed)
            self.table.setColumnWidth(c, w)
        self.header.setSectionResizeMode(self.C_NAME, QHeaderView.Stretch)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.time_delegate = TimeDelegate(self.table)
        self.table.setItemDelegateForColumn(self.C_S, self.time_delegate)
        self.table.setItemDelegateForColumn(self.C_E, self.time_delegate)
        v.addWidget(self.table, 1)
        v.addSpacing(8)
        # 開始位置のサムネイルはテーブルの行には埋め込まず、下部に別領域で置く。
        # 取得は非同期なので、NASが遅くても一覧の操作を止めない。
        self.thumbs = StartThumbnailStrip()
        self.thumbs.episode_clicked.connect(self.select_row)
        self.thumbs.logo_assessed.connect(self.on_thumbnail_logo_assessed)
        v.addWidget(self.thumbs)
        self.end_thumbs = StartThumbnailStrip(kind="end")
        self.end_thumbs.episode_clicked.connect(self.select_row)
        v.addWidget(self.end_thumbs)
        self.detail_tabs = self._build_detail_tabs()
        self.detail_tabs.hide()
        v.addSpacing(8)
        v.addWidget(self.detail_tabs)
        return cue

    def _build_deck(self):
        deck = QFrame()
        deck.setObjectName("deck")
        deck.setFixedHeight(58)
        dv = QVBoxLayout(deck)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(0)
        self.progress = QProgressBar()
        self.progress.setObjectName("deckProgress")
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(2)
        self.progress.hide()
        dv.addWidget(self.progress)
        row = QWidget()
        rh = QHBoxLayout(row)
        rh.setContentsMargins(22, 0, 22, 0)
        rh.setSpacing(9)
        self.status_dot = Dot("ok")
        rh.addWidget(self.status_dot)
        self.status_text = ElidedLabel(Qt.ElideRight, theme.COL["dim"])
        self.status_text.setObjectName("statusText")
        self.status_text.setFont(ui_font(11))
        self.status_text.setAccessibleName("ステータスメッセージ")
        self.status_text.setAccessibleDescription("操作の進行状況を表示します")
        rh.addWidget(self.status_text)
        self.status_meta = QLabel("")
        self.status_meta.setObjectName("statusMeta")
        self.status_meta.setAccessibleName("ステータスメタ情報")
        rh.addWidget(self.status_meta)
        rh.addStretch(1)
        self.open_btn = QPushButton("出力フォルダを開く")
        self.open_btn.setObjectName("openBtn")
        self.open_btn.setFixedHeight(32)
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setToolTip("分割ファイルが保存されるフォルダを開きます")
        self.open_btn.setAccessibleName("出力フォルダを開く")
        self.open_btn.setAccessibleDescription("分割されたファイルが保存されたフォルダを開きます")
        rh.addWidget(self.open_btn)
        self.split_btn = QPushButton("選択した話を分割")
        self.split_btn.setObjectName("splitBtn")
        self.split_btn.setFixedHeight(36)
        self.split_btn.setCursor(Qt.PointingHandCursor)
        self.split_btn.setProperty("role", "primary")
        self.split_btn.setToolTip("チェックした話だけを書き出します（Ctrl+S）")
        self.split_btn.setAccessibleName("選択した話を分割")
        self.split_btn.setAccessibleDescription("チェックした話だけを分割して書き出します")
        rh.addWidget(self.split_btn)
        dv.addWidget(row, 1)
        self._set_progress_visible(False)
        return deck

    # ---------- wiring ----------
    def _wire(self):
        self.empty_page.card.clicked.connect(self.choose_file)
        self.empty_page.card.choose_btn.clicked.connect(self.choose_file)
        self.replace_btn.clicked.connect(self.choose_file)
        self.period.valueChanged.connect(self.on_settings)
        self.length.valueChanged.connect(self.on_settings)
        self.skip.valueChanged.connect(self.on_settings)
        self.preview_spin.valueChanged.connect(lambda _v: None)
        self.reset_link.clicked.connect(self.reset_period)
        self.snap_btn.clicked.connect(self.snap)
        self.logo_btn.clicked.connect(self.logo_scan)
        self.logo_ref_btn.clicked.connect(self.open_logo_ref_dialog)
        self.empty_page.logo_ref_btn.clicked.connect(
            self.open_logo_ref_dialog)
        self.align_ends_btn.clicked.connect(self.align_episode_ends)
        self.reverify_btn.clicked.connect(self._open_reverify_menu)
        self.reverify_result_btn.clicked.connect(
            self._show_reverify_plan_dialog)
        self.split_btn.clicked.connect(self.toggle_run)
        self.open_btn.clicked.connect(self.open_dir)
        self.cleanup_btn.clicked.connect(self.move_and_delete)
        self.apply_btn.clicked.connect(self.apply_pending)
        self.table.itemChanged.connect(self.on_item_changed)
        self.table.itemSelectionChanged.connect(self.on_selection_changed)
        self.strip.row_selected.connect(self.select_row)
        self.strip.boundary_moved.connect(self.on_boundary_moved)
        self.strip.boundary_lock_toggled.connect(self.toggle_boundary_lock)
        self.strip.boundary_exclusion_toggled.connect(
            self.toggle_boundary_exclusion)
        self.strip.boundary_drag_refused.connect(self.on_boundary_drag_refused)
        self.strip.range_selected.connect(self._on_strip_range_selected)
        self.strip.range_cleared.connect(self.clear_scan_range)
        self.range_check.toggled.connect(self._on_range_toggled)
        self.range_start_edit.editingFinished.connect(
            self._on_range_edited)
        self.range_end_edit.editingFinished.connect(
            self._on_range_edited)
        self.range_clear_btn.clicked.connect(self.clear_scan_range)
        self.header.toggle_all.connect(self.set_all_checked)
        self.review_prev_btn.clicked.connect(
            lambda: self._move_to_review(-1))
        self.review_next_btn.clicked.connect(
            lambda: self._move_to_review(1))
        self.time_delegate.preview_requested.connect(self.preview)
        self.about_btn.clicked.connect(self.show_about)
        self.theme_btn.clicked.connect(self._open_theme_menu)
        # Job tabs: クリックで選択したJobへ切り替える
        self.job_list.tab_clicked.connect(self._on_job_tab_clicked)
        self.detail_btn.toggled.connect(self._set_detail_mode)
        actions = {
            "open_file": self.choose_file,
            "open_dir": self.open_dir,
            "theme": self._open_theme_menu,
            "about": self.show_about,
            "snap": self.snap,
            "logo": self.logo_scan,
            "logo_ref": self.open_logo_ref_dialog,
            "align": self.align_episode_ends,
            "reverify": self._open_reverify_menu,
            "reverify_result": self._show_reverify_plan_dialog,
            "range_clear": self.clear_scan_range,
            "review_prev": lambda: self._move_to_review(-1),
            "review_next": lambda: self._move_to_review(1),
            "preview_start": lambda: self._preview_selected(self.C_S),
            "preview_end": lambda: self._preview_selected(self.C_E),
            "prev_episode": lambda: self._move_selected_episode(-1),
            "next_episode": lambda: self._move_selected_episode(1),
            "check_all": lambda: self.set_all_checked(True),
            "check_none": lambda: self.set_all_checked(False),
            "toggle_long": self._toggle_selected_long,
            "end_prev": lambda: self._move_selected_end_arrow(-1),
            "end_next": lambda: self._move_selected_end_arrow(1),
            "split": self.toggle_run,
            "cleanup": self.move_and_delete,
            "detail_current": self._show_current_detail,
            "copy_detail": self._copy_detail,
            "save_detail": self._save_detail,
            "learning_summary": lambda: self._show_learning("summary"),
            "learning_replay": lambda: self._show_learning("replay"),
            "learning_latest": lambda: self._show_learning("latest"),
            "open_cache": lambda: self._open_path(
                Path.home() / ".cache" / "atx-splitter" / "logo-scan"),
            "open_logs": lambda: self._open_path(
                Path.home() / ".local" / "share" / "atx-splitter"),
            "open_config": lambda: self._open_path(
                Path.home() / ".config" / "atx-splitter"),
        }
        for key, action in actions.items():
            if key in self.detail_buttons:
                self.detail_buttons[key].clicked.connect(action)
        self._detail_timer = QTimer(self)
        self._detail_timer.setInterval(500)
        self._detail_timer.timeout.connect(self._refresh_detail_panel)
        saved = QSettings("atx-splitter", "AT-X Splitter").value(
            "ui/detail_mode", False)
        enabled = saved is True or str(saved).lower() in ("1", "true", "yes")
        self.detail_btn.setChecked(enabled)
        self._set_detail_mode(enabled, persist=False)
        self._refresh_logo_ref_entry()

    # ---------- shortcuts ----------
    def _setup_shortcuts(self):
        sc = QShortcut(QKeySequence("Ctrl+O"), self)
        sc.activated.connect(self.choose_file)

        sc = QShortcut(QKeySequence("Ctrl+R"), self)
        sc.activated.connect(self.snap)

        sc = QShortcut(QKeySequence("Ctrl+S"), self)
        sc.activated.connect(self.toggle_run)

        sc = QShortcut(QKeySequence("Escape"), self)
        sc.activated.connect(self._cancel_operation)

        # 選択中の話の終了位置を前後の吸着候補へ送る。開始はロゴで
        # ほぼ確定するため、微妙にずれる終了側だけを対象にする。
        sc = QShortcut(QKeySequence("Left"), self)
        sc.activated.connect(lambda: self._move_selected_end_arrow(-1))
        sc = QShortcut(QKeySequence("Right"), self)
        sc.activated.connect(lambda: self._move_selected_end_arrow(1))

        for key, direction in (("Up", -1), ("Down", 1),
                               ("J", 1), ("K", -1)):
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(
                lambda direction=direction:
                self._move_selected_episode(direction))
        sc = QShortcut(QKeySequence("N"), self)
        sc.activated.connect(lambda: self._move_to_review(1))
        sc = QShortcut(QKeySequence("Shift+N"), self)
        sc.activated.connect(lambda: self._move_to_review(-1))
        sc = QShortcut(QKeySequence("P"), self)
        sc.activated.connect(lambda: self._preview_selected(self.C_E))
        sc = QShortcut(QKeySequence("Shift+P"), self)
        sc.activated.connect(lambda: self._preview_selected(self.C_S))

    def _move_selected_end_arrow(self, direction):
        focus = self.focusWidget()
        # 文字・数値入力中と表のセル編集中は、カーソル移動を優先する。
        if isinstance(focus, (QLineEdit, QSpinBox, QDoubleSpinBox)):
            return
        if self.table.state() == QAbstractItemView.EditingState:
            return
        # QShortcutはFilmStripのkeyPressEventより先にキーを取るため、
        # タイムラインにフォーカスがある場合もここで直接動かす。
        if not self.current_job.src:
            return
        self.strip.set_selected(self.selected_row)
        if not self.strip._move_selected_end_to_adjacent_candidate(direction):
            side = "前" if direction < 0 else "次"
            self.set_status(
                f"{self.current_job.episode_label(self.selected_row)} の"
                f"終了位置に{side}の候補がありません", "", "idle")


    def _shortcut_blocked(self, letter=False):
        focus = self.focusWidget()
        if (isinstance(focus, (QLineEdit, QSpinBox, QDoubleSpinBox))
                or self.table.state() == QAbstractItemView.EditingState):
            return True
        # ボタン操作直後のJ/K/N/P誤爆を避ける。文字キーは表・タイムライン・
        # サムネイル・詳細タブにフォーカスがあるときだけ効かせる。
        if letter and focus is not None and not (
                focus is self.table or focus is self.strip
                or self.thumbs.isAncestorOf(focus)
                or self.end_thumbs.isAncestorOf(focus)
                or self.detail_tabs.isAncestorOf(focus)):
            return True
        return False

    def _move_selected_episode(self, direction):
        if self._shortcut_blocked(letter=True) or not self.current_job.src:
            return
        row = min(max(self.selected_row + direction, 0),
                  max(self.table.rowCount() - 1, 0))
        self.select_row(row)

    def _move_to_review(self, direction):
        if self._shortcut_blocked(letter=True) or not self.current_job.src:
            return
        rows = self._review_rows(self.current_job)
        if not rows:
            self.set_status("要確認の話はありません", "", "idle")
            return
        if direction > 0:
            row = next((r for r in rows if r > self.selected_row), rows[0])
        else:
            row = next((r for r in reversed(rows)
                        if r < self.selected_row), rows[-1])
        self.select_row(row)
        report = self.current_job.anomaly_report
        reason = ""
        if report is not None:
            ep = next((e for e in report.episodes if e.row == row), None)
            if ep is not None:
                reason = ep.primary_reason() or ""
        label = self.current_job.episode_label(row)
        self.set_status(
            f"要確認 {rows.index(row) + 1}/{len(rows)}: {label}"
            + (f"（{reason}）" if reason else ""), "", "alert")

    def _preview_selected(self, col):
        if self._shortcut_blocked(letter=True) or not self.current_job.src:
            return
        self.preview(self.selected_row, col)


    def _set_detail_mode(self, enabled, persist=True):
        enabled = bool(enabled)
        self.detail_btn.setText("超詳細 ON" if enabled else "超詳細")
        if hasattr(self, "detail_tabs"):
            self.detail_tabs.setVisible(enabled)
        if hasattr(self, "detail_bar"):
            self.detail_bar.setVisible(enabled)
        if hasattr(self, "sidebar"):
            self.sidebar.setFixedWidth(268)

        if hasattr(self, "table"):
            self.table.verticalHeader().setDefaultSectionSize(
                28 if enabled else 32)
        if persist:
            QSettings("atx-splitter", "AT-X Splitter").setValue(
                "ui/detail_mode", enabled)
        if hasattr(self, "end_thumbs"):
            self.end_thumbs.set_fetch_enabled(True)
            if self.current_job.src:
                self._sync_start_thumbs()
        if enabled:
            self._refresh_detail_panel(force=True)
            self._detail_timer.start()
        elif hasattr(self, "_detail_timer"):
            self._detail_timer.stop()

    def _refresh_detail_panel(self, force=False):
        if not hasattr(self, "detail_tabs") or not self.detail_tabs.isVisible():
            return
        text = getattr(self, "_detail_override", None) or self._detail_text()
        self._sync_detail_buttons()
        self._refresh_detail_views()
        if force or text != self.detail_panel.toPlainText():
            bar = self.detail_panel.verticalScrollBar()
            pos = bar.value()
            self.detail_panel.setPlainText(text)
            bar.setValue(pos)

    def _detail_text(self):
        job = self.current_job
        row = min(max(self.selected_row, 0), max(job.N - 1, 0))
        lines = ["超詳細モード"]
        if not job.src:
            lines.append("ファイル未選択")
            return "\n".join(lines)
        start = job.vals.get((row, self.C_S))
        end = job.vals.get((row, self.C_E))
        lines += [
            f"file: {job.src}",
            f"title: {job.title}  season: {job.season}  episodes: {job.N}  duration: {fmt(job.D)} ({job.D:.3f}s)",
            f"selected: {job.episode_label(row)}  start: {fmt(start or 0)}  end: {fmt(end or 0)}  length: {fmt((end or 0) - (start or 0))}",
            f"checked: {job.checked[row] if row < len(job.checked) else '-'}  long: {job.long[row] if row < len(job.long) else '-'}  long_user: {row in job.long_user}",
            f"manual: {sorted(job.manual)}",
            f"locked: {sorted(job.locked)}  excluded: {sorted(job.excluded)}",
            f"settings: period={self.period.value():.2f}min length={self.length.value():.2f}min skip={self.skip.value():.1f}s preview=±{self.preview_spin.value()}s",
            f"gpu_decode_env: {os.environ.get('ATX_GPU_DECODE', '(unset)')}",
            f"logo_state: {job.logo_scan_state}  logo_info: {job.logo_scan_info}",
            f"logo_occurrences: {len(job.logo_occurrences)}  logo_long_rows: {sorted(job.logo_long_rows)}",
        ]
        for occ in job.logo_occurrences:
            lines.append(f"  logo: {occ}")
        report = job.anomaly_report
        if report is not None:
            lines.append(f"anomaly: {report.summary_text()}")
            ep = next((e for e in report.episodes if e.row == row), None)
            if ep is not None:
                lines.append(
                    f"  verdict={ep.verdict} confidence={ep.confidence:.3f} "
                    f"anomaly_score={ep.anomaly_score:.3f} reasons={ep.reasons}")
        decisions = {(d.row, d.col): d for d in job.snap_report}
        for col, name in ((self.C_S, "start"), (self.C_E, "end")):
            key = (row, col)
            lines.append(f"[{name}] value={fmt(job.vals.get(key, 0))} ({job.vals.get(key, 0):.3f}s)")
            hyp = job.logo_hypotheses.get(key)
            if hyp:
                lines.append(f"  logo_hypothesis: {hyp}")
            decision = decisions.get(key)
            if decision is not None:
                lines.append(
                    f"  decision: source={decision.source} reason={decision.reason} "
                    f"expected={decision.exp:.3f} existing={decision.existing} "
                    f"chosen={decision.chosen} logo_expected={decision.logo_expected} "
                    f"logo_delta={decision.logo_delta}")
                for attempt in decision.searches:
                    lines.append(
                        f"    search {attempt.phase}: {attempt.lo:.3f}-{attempt.hi:.3f} "
                        f"window={attempt.window} result={attempt.result} reason={attempt.reason}")
            candidates = sorted(job.snap_candidates.get(key, ()),
                                key=lambda c: c.evidence, reverse=True)
            if not candidates:
                lines.append("  candidates: none")
            for cand in candidates:
                lines.append(
                    f"  cand {fmt(cand.pos)} ({cand.pos:.3f}s) evidence={cand.evidence:.1f} "
                    f"black={cand.black:.3f} silence={cand.silence:.3f} "
                    f"audio={cand.audio:.3f} scene={cand.scene:.3f} "
                    f"logo={cand.logo:.3f} thumb={cand.thumb:.3f} "
                    f"chosen={cand.chosen} existing={cand.existing} manual={cand.manual} "
                    f"label={cand.source_label}")
        thumb = job.thumbnail_checks.get((row, self.C_S))
        if thumb:
            lines.append(f"thumbnail_check: {thumb}")
        return "\n".join(lines)


    def _sync_detail_buttons(self):
        if not hasattr(self, "detail_buttons"):
            return
        mirrors = {
            "snap": self.snap_btn, "logo": self.logo_btn,
            "align": self.align_ends_btn, "reverify": self.reverify_btn,
            "reverify_result": self.reverify_result_btn,
            "cleanup": self.cleanup_btn,
            "open_dir": self.open_btn,
        }
        for key, source in mirrors.items():
            self.detail_buttons[key].setEnabled(source.isEnabled())
        self.detail_buttons["snap"].setText(self.snap_btn.text())

    def _toggle_selected_long(self):
        row = self.selected_row
        if self.current_job.src and row < len(self.current_job.long):
            self.set_long(row, not self.current_job.long[row])

    def _show_current_detail(self):
        self._detail_override = None
        self._refresh_detail_panel(force=True)

    def _copy_detail(self):
        QApplication.clipboard().setText(self.detail_panel.toPlainText())
        self.set_status("超詳細の診断内容をコピーしました", "", "ok")

    def _save_detail(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "診断内容を保存", "atx-splitter-detail.txt",
            "Text (*.txt);;All files (*)")
        if path:
            Path(path).write_text(
                self.detail_panel.toPlainText(), encoding="utf-8")
            self.set_status(f"診断内容を保存しました: {path}", "", "ok")

    def _show_learning(self, kind):
        try:
            import logo_learning
            if kind == "summary":
                data = logo_learning.summarize_events()
            elif kind == "replay":
                data = logo_learning.replay_events()
            else:
                data = logo_learning.latest_event_detail()
            text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        except Exception as exc:
            text = f"学習情報の取得に失敗しました: {exc}"
        self.detail_learning.setPlainText(text)
        self.detail_tabs.setCurrentWidget(self.detail_learning)

    def _open_path(self, path):
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


    def _refresh_detail_views(self):
        if not hasattr(self, "detail_summary"):
            return
        job = self.current_job
        if not job.src:
            self.detail_summary.setText("ファイルを選択してください。")
            return
        row = min(max(self.selected_row, 0), max(job.N - 1, 0))
        start = job.vals.get((row, self.C_S), 0.0)
        end = job.vals.get((row, self.C_E), 0.0)
        report = job.anomaly_report
        verdict = "未判定"
        reason = ""
        if report is not None:
            ep = next((e for e in report.episodes if e.row == row), None)
            if ep is not None:
                verdict = "要確認" if ep.verdict == "review" else "正常"
                reason = ep.primary_reason() or ""
        self.detail_summary_label.setText(
            f"{job.episode_label(row)}　{fmt(start)} → {fmt(end)}　"
            f"長さ {fmt(end - start)}　{verdict}")
        self.detail_summary.setText(
            f"<h2>{job.episode_label(row)}　{verdict}</h2>"
            f"<table cellspacing='10'>"
            f"<tr><td>開始</td><td><b>{fmt(start)}</b></td>"
            f"<td>終了</td><td><b>{fmt(end)}</b></td>"
            f"<td>長さ</td><td><b>{fmt(end - start)}</b></td></tr>"
            f"<tr><td>長尺</td><td>{'はい' if row < len(job.long) and job.long[row] else 'いいえ'}</td>"
            f"<td>ロゴ出現</td><td>{len(job.logo_occurrences)}件</td>"
            f"<td>候補</td><td>開始 {len(job.snap_candidates.get((row, self.C_S), ()))}件 / "
            f"終了 {len(job.snap_candidates.get((row, self.C_E), ()))}件</td></tr></table>"
            + (f"<p>要確認の理由：{reason}</p>" if reason else
               "<p>この話に要確認の理由はありません。</p>"))
        cand_lines = []
        for col, name in ((self.C_S, "開始"), (self.C_E, "終了")):
            cand_lines.append(f"[{name}] 現在 {fmt(job.vals.get((row, col), 0))}")
            for cand in sorted(job.snap_candidates.get((row, col), ()),
                               key=lambda c: c.evidence, reverse=True):
                cand_lines.append(
                    f"  {fmt(cand.pos)}  {'█' * min(20, int(cand.evidence / 5)):<20} {cand.evidence:.0f}  "
                    f"{cand.source_label}" + ("  採用" if cand.chosen else ""))
        self.detail_candidates.setPlainText("\n".join(cand_lines))
        logo_lines = [f"状態: {job.logo_scan_state}",
                      f"情報: {job.logo_scan_info}", ""]
        logo_lines += [str(occ) for occ in job.logo_occurrences]
        self.detail_logo.setPlainText("\n".join(logo_lines))
