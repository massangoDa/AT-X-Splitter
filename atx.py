#!/usr/bin/env python3
"""AT-X 連結アニメ分割ツール (ffmpeg + mpv / PySide6)

pacman -S pyside6 ffmpeg mpv
python atx.py [ファイル]   ← ウィンドウへドロップでもOK

GUI: フィルムの接ぎ台 (splice bench) をモチーフにした作業画面。
     話の並びをフィルム帯で見渡し、境界の補正と分割を一画面で行う。
"""
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QFile, QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QFont, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import theme
from boundary_analysis import (
    AnomalyReport,
    _reverify_fingerprint,
    analyze_anomalies,
    auto_long_allowed,
    boundary_before,
    build_reverify_plan,
    format_reverify_plan,
    make_reverify_profile,
    reverify_keys_for_rows,
    reverify_target_rows,
)
from boundary_candidates import (
    LOGO_MIN_CONFIDENCE,
    BoundaryCandidate,
    merge_candidate_lists,
)
from boundary_logic import (
    COL_END,
    COL_START,
    auto_period,
    boundary_is_excluded,
    boundary_is_locked,
    build_cuts,
    enforce_boundary_order,
    normalize_scan_range,
    recalc_cuts,
)
from job import Job
from job_manager import JobManager
from logo_mapping import (
    LOGO_FIRST_ADOPT_TOL,
    apply_logo_scan,
    logo_scan_windows,
    map_logo_occurrences,
)
from logo_threads import LogoScanThread, ThumbnailLogoProbeThread
from snapper import Snapper
from split_worker import Worker
from theme import (
    THEMES,
    active_theme,
    apply_theme_palette,
    build_palette,
    build_qss,
    load_fonts,
    load_theme_pref,
    mono_font,
    qcol,
    repolish,
    save_theme_pref,
    ui_font,
)
from thumbnail_service import (
    THUMB_LOGO_PROBE_AFTER,
    THUMB_LOGO_PROBE_BEFORE,
    THUMB_LOGO_PROBE_MAX,
    ProbeSignals,
    ProbeTask,
    probe,
    thumbnail_fetch_time,
)
from time_utils import fmt, parse
from ui_widgets import (
    AmberCheck,
    BrandMark,
    CheckHeader,
    ConfirmDialog,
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
    brand_pixmap,
    make_icon,
    theme_icon,
)

VERSION = "v7.2"
# ロゴ検出の自動実行や、ロゴ候補が境界評価へどう寄与したかを追跡する
# ためのロガー。ハンドラは main() で環境変数 ATX_LOG_LEVEL がある場合だけ
# 設定する（通常起動の標準出力は変えない）。
LOG = logging.getLogger("atx")
LOGO_LOG = logging.getLogger("atx.logo")
GAP_A, GAP_B = 360.0, 60.0   # A: 分割放送(CM約6分) / B: 一挙放送(CM約1分)
NAME_RE = re.compile(r"^(.*?)\s*-\s*S(\d+)E(\d+)(?:\s*-\s*E?(\d+))?", re.I)

@dataclass
class SnapRequest:
    """境界補正の待機要求。

    Snapperは同時に1つしか動かさないため、補正中に追加されたJobの
    自動補正はこの要求としてキューへ積む。Jobと、要求時点の本編1話の
    長さ（秒）を固定して保持し、実行時点の current_job / length は
    参照しない。
    """

    job: Job
    e: float
    # 長尺変更後の再検証では「変更した話以降」だけを対象にする。
    # None なら全話（読み込み後の通常の自動補正）。
    start_row: int | None = None
    # 長尺チェックはユーザー設定なので、部分再検証では自動判定で
    # 上書きしない（読み込み後の通常補正では従来どおり自動判定する）。
    preserve_long: bool = False
    # Phase 2の局所再検証。対象境界のキー集合と、候補収集モードで
    # 実行することを示す。None/"full" なら従来の全話補正。
    keys: tuple[tuple[int, int], ...] | None = None
    scope_kind: str = "full"          # "full" / "tail" / "reverify"
    reverify_rows: tuple[int, ...] = ()


class Win(QMainWindow):
    C_CHK, C_EP, C_NAME, C_S, C_E, C_LEN, C_LONG = range(7)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setWindowTitle(f"AT-X Splitter {VERSION}")
        self.resize(1160, 840)
        self.setMinimumSize(1040, 800)
        self.setWindowIcon(QIcon(brand_pixmap(64)))

        # Job model: current file's state is now held in current_job
        self.job_manager = JobManager()
        self.current_job: Job = Job()
        # 配色テーマ。実際の COL は main() で起動時に適用済み。
        self.theme_key = active_theme()
        self._status_tone = "ok"

        self.pending = None
        self.selected_row = 0
        self.last_clean = False
        self.worker = None
        self.snapper = None
        # AT-Xロゴ検出（独立処理）の実行状態。Snapperとは別に保持する。
        # 検出中も境界値は変更せず、結果はスナップ候補への追加だけを行う。
        self.logo_thread = None
        self._logo_job = None
        self.logo_scanning = False
        # 読み込み後の自動補正で、ロゴ検出待ちになっているJobと本編長。
        # ロゴ検出とSnapperは同時実行せず、1件ずつ順番に処理する。
        self._logo_queue: list[tuple[Job, float]] = []
        self._logo_auto = False        # 実行中のロゴ検出が自動補正用か
        self._logo_snap_e = 0.0        # 自動補正へ引き継ぐ本編1話の長さ
        self._logo_started_at = 0.0    # ロゴ検出の開始時刻（処理時間の記録用）
        # 自動ロゴ検出を中止したとき、後続の自動Snapperを開始しないための
        # 対象Job。ロゴ検出だけを止めてSnapperへ進むと「補正の中止」に
        # ならないため、自動補正全体を止める目印として使う。
        self._logo_skip_auto_snap_job = None
        # サムネイル周辺の追加調査（ロゴが見つからない境界だけ）。
        # 追加調査はアイドル時だけ1件ずつ実行し、通常の検出と重ねない。
        self._thumb_probe_thread = None
        self._thumb_probe_job = None
        self._thumb_probe_queue: list[tuple[Job, int, tuple[float, float]]] = []
        self._thumb_probe_attempts = {}   # (job id, row, start) -> 回数
        # 整合性判定のログを、状態が変わったときだけ出すための記憶。
        self._thumb_check_states = {}
        self._thumb_check_seconds = 0.0
        # 実行中の処理の対象Jobを固定するための参照。
        # 処理中に別のJobを読み込んで current_job が変わっても、
        # 結果の保存先・進捗表示の対象を取り違えないようにする。
        self._snap_job = None       # 実行中Snapperの対象Job
        self._snap_e = 0.0          # 補正開始時の本編1話の長さ（秒）
        # 異常判定は補正開始時点の設定で行う。補正中に表示中の別Jobの
        # 設定を変更しても、対象Jobの判定へ混入させない。
        self._snap_p = 0.0          # 補正開始時の周期（秒）
        self._snap_skip = 0.0       # 補正開始時の先頭スキップ（秒）
        self._snap_start_row = None     # 部分再検証の開始行（None=全話）
        self._snap_preserve_long = False  # 長尺設定を自動判定で上書きしない
        self._snap_scope_label = None     # 部分再検証の表示用ラベル
        # 指定範囲スキャンの対象範囲と、対象にした境界キー。
        # 範囲外の境界・予測位置・スナップ結果には書き込まない。
        self._snap_range = None
        self._snap_range_keys = set()
        # 実行中の補正の種類（"full" / "tail" / "reverify"）。局所再検証
        # では確定値をJobへ書かず、候補だけを適用前プランとして保持する。
        self._snap_scope_kind = "full"
        self._reverify_job = None          # 局所再検証の対象Job
        self._reverify_rows = ()           # ユーザーが選んだ要確認の話
        # 局所再検証の開始前状態。キャンセル・失敗時に完全に復元する。
        self._reverify_prev_status = None
        self._reverify_prev_done = set()
        self._reverify_prev_active = None
        self._reverify_prev_report = []
        self._reverify_prev_progress = 0
        self._reverify_prev_scope_start = None
        self._reverify_prev_scope_total = None
        # 補正中に追加されたJobの自動補正を、追加順に1件ずつ実行する。
        # 同じJobは同一性（is）で判定し、二重登録・二重実行を防ぐ。
        self._snap_queue: list[SnapRequest] = []
        # 「補正を中止して分割」で、補正の停止後に開始する分割の対象Job。
        # 補正がすでに停止している場合は即座に分割を開始する。
        self._split_after_cancel_job = None
        # 分割開始直前の境界スナップショット（学習イベント記録用）。
        self._split_snapshot = None
        self._work_job = None       # 実行中Workerの対象Job
        self.running = False
        self.snapping = False
        self.snapped = False
        self.snap_hit = 0
        self.completed_count = 0
        self.job_rows = []
        self.job_index = 0
        # 一括片付けの二重実行防止と、片付け中のJob追加・削除・切り替え防止用。
        self._cleanup_running = False
        self.last_cleanup_results = []
        self._is_shutting_down = False
        # load() の ffprobe は GUI を止めないようバックグラウンドで実行する。
        # 結果は最新の読み込み要求（_load_seq）にだけ反映する。
        self._probe_signals = ProbeSignals()
        self._probe_signals.done.connect(self._on_probe_done)
        self._probe_signals.failed.connect(self._on_probe_failed)
        self._probe_tasks = {}   # seq -> ProbeTask（実行中の参照を保持）
        self._load_seq = 0
        # Snapperからの境界確定通知は、短時間に連続した場合にまとめて
        # 画面へ反映する（Snapper側を待たせず、再描画も抑える）。
        self._snap_ui_pending = {}   # (行, 列) -> 確定位置
        self._snap_ui_job = None     # 保留中の更新が対象とするJob
        self._snap_ui_timer = QTimer(self)
        self._snap_ui_timer.setSingleShot(True)
        self._snap_ui_timer.setInterval(50)
        self._snap_ui_timer.timeout.connect(self._flush_snap_ui)
        # 長尺チェックの連続操作をまとめてから、変更した話以降の境界を
        # 実際の映像・音声で再検証する（設定値の時間加算だけにしない）。
        self._long_reverify = None      # (job, 開始行, 本編長e)
        self._long_reverify_timer = QTimer(self)
        self._long_reverify_timer.setSingleShot(True)
        self._long_reverify_timer.setInterval(700)
        self._long_reverify_timer.timeout.connect(self._on_long_reverify_timeout)

        self._build_ui()
        # Initialize job list with empty list (will be updated when files are loaded)
        self._refresh_job_list()
        self._wire()
        self._setup_shortcuts()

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
        self.time_delegate.preview_requested.connect(self.preview)
        self.about_btn.clicked.connect(self.show_about)
        self.theme_btn.clicked.connect(self._open_theme_menu)
        # Job tabs: クリックで選択したJobへ切り替える
        self.job_list.tab_clicked.connect(self._on_job_tab_clicked)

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

    def _cancel_operation(self):
        # 補正を中止して分割する予約が残っていれば、まずそれを取り消す。
        if self._split_after_cancel_job is not None:
            self._split_after_cancel_job = None
            self.set_status("分割の開始を取り消しました", "", "idle")
            self._update_lock()
            return
        job = self.current_job
        # 表示中のJobの補正（自動ロゴ検出・Snapper）が実行中・待機中なら、
        # 補正全体を中止する。ほかのJobの処理は勝手に止めない。
        if self._job_correction_pending(job):
            self._cancel_correction_for_job(job)
            return
        if self.running:
            self.toggle_run()
            return
        if (self.snapper is not None and self.snapper.isRunning()
                and not self.snapping):
            # 結果通知直後の終了待ち。新しい補正は始まらないため、待つ。
            self.set_status("境界の補正の終了を待っています…", "", "idle")

    # ---------- job tabs ----------
    # 表示・進捗の状態はJob単位で保持する。Snapper/Workerで処理中のJobから
    # 別のJobへ表示を切り替えても、状態を混同しないためのプロキシ。
    @property
    def snapped(self) -> bool:
        return self.current_job.snapped

    @snapped.setter
    def snapped(self, value: bool) -> None:
        self.current_job.snapped = bool(value)

    @property
    def snap_hit(self) -> int:
        return self.current_job.snap_hit

    @snap_hit.setter
    def snap_hit(self, value: int) -> None:
        self.current_job.snap_hit = int(value)

    @property
    def completed_count(self) -> int:
        return self.current_job.completed_count

    @completed_count.setter
    def completed_count(self, value: int) -> None:
        self.current_job.completed_count = int(value)

    @property
    def job_rows(self) -> list[int]:
        return self.current_job.job_rows

    @job_rows.setter
    def job_rows(self, value: list[int]) -> None:
        self.current_job.job_rows = list(value)

    @property
    def job_index(self) -> int:
        return self.current_job.job_index

    @job_index.setter
    def job_index(self, value: int) -> None:
        self.current_job.job_index = int(value)

    def _on_job_tab_clicked(self, job):
        """Job tab clicked - switch the editing screen to the selected Job."""
        self.switch_job(job)

    def _refresh_job_list(self):
        """JobManagerのジョブ一覧を表示に反映（空Jobは除外）。"""
        jobs = [j for j in self.job_manager.all() if j.src is not None]
        self.job_list.update_jobs(jobs, self.current_job)
        self._refresh_cleanup_state()

    def _sync_job_tab(self):
        """現在のJobの処理状態をタブに反映する。"""
        self.job_list.update_status(self.current_job, self.current_job.status)

    def _op_targets_current(self) -> bool:
        """実行中の処理の対象Jobが、現在表示中のJobかどうかを返す。

        Snapper/Workerは開始時に対象Jobを `_snap_job` / `_work_job` へ
        固定する。そのため、処理中に別のJobを読み込んで current_job が
        変わっても、表示更新・キャンセル表示の対象を正しく判定できる。
        固定情報がない場合（旧来の状態フラグのみ）は、現在のJobが
        対象であるとみなす。
        """
        if self.logo_scanning:
            return self._logo_job is None or self._logo_job is self.current_job
        if self.snapping:
            return self._snap_job is None or self._snap_job is self.current_job
        if self.running:
            return self._work_job is None or self._work_job is self.current_job
        return False

    def switch_job(self, job: Job) -> bool:
        """既存Jobへ切り替える。

        編集データ（vals/checked/long）はJob側に保持されているため、
        current_jobの置き換えとUI復元のみで切り替えられる。
        Snapper/Workerの実行中でも表示だけを切り替え、実行中の処理は
        停止しない。処理対象は開始時に固定したJob（_snap_job/_work_job）
        のままなので、結果が切り替え先のJobへ混入することはない。
        一括片付け中のみ、対象を固定している間は切り替えを禁止する。

        Returns:
            切り替えに成功した場合はTrue、許可されなかった場合はFalse。
        """
        if job is None:
            return False
        if job is self.current_job:
            return True
        if self._cleanup_running:
            self.set_status("片付け処理中はジョブを切り替えられません", "", "idle")
            return False
        if not job.src:
            self.set_status("空のジョブには切り替えられません", "", "idle")
            return False

        # 表示中のJobへの保留更新を取りこぼさず反映してから切り替える。
        self._flush_snap_ui()
        self.current_job = job
        self._restore_job_ui(job)
        self._refresh_job_list()
        return True

    def _restore_progress_ui(self, job: Job):
        """表示中Jobの進捗表示をJob側の状態から復元する。

        Snapper/Workerの対象Jobを表示している場合だけ、そのJobの最新の
        進捗を表示する。別Jobを表示中は進捗を表示しない。
        """
        if self.running and self._work_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.set_progress(job.progress / 100.0, job.job_rows)
        elif self.logo_scanning and self._logo_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.clear_progress()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
        elif self.snapping and self._snap_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.start_scan()
            # 解析済み/解析中の境界表示もJobの状態から復元する。
            self.strip.set_snap_state(job.snap_done, job.snap_active)
        else:
            self.strip.clear_progress()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self.progress.hide()

    def _restore_job_ui(self, job: Job):
        """Jobのデータから画面を復元する。

        Snapper/Workerの実行状態（running/snapping）と対象Jobの参照は
        変更しない。処理中に切り替えても元のJobの処理を継続させるため。
        """
        # 一時状態のリセット（Job固有の編集データは保持する）
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)
        self.selected_row = 0
        self.last_clean = bool(job.clean)
        self.last_jobs = None

        # 全話の分割が正常完了しているJobは、切り替え後も完了状態を維持する。
        # ただし実行中（snapping/running/snap_pending）の状態は上書きしない。
        if job.status not in ("snapping", "reverify", "running", "snap_pending"):
            job.status = "completed" if job.clean else "loaded"

        # ファイル情報
        self.file_name.setText(job.src.name)
        self.file_name.setToolTip(job.src.name)

        # 表示ページ切り替え
        self.empty_page.set_error("")
        self.chip.show()
        self.stack.setCurrentWidget(self.loaded_page)

        # CueTable / FilmStrip をJobデータから再構築（vals/checked/longを保持）。
        # 切り替えだけで分割結果（last_jobs / clean）を捨てない。
        self.rebuild(initial=False, invalidate=False)

        # 進捗は表示中Jobのものだけを復元する。
        self._restore_progress_ui(job)
        # 検出範囲（指定範囲スキャン）もJob単位で復元する。
        self._sync_range_ui(job)
        self._update_lock()
        self.open_btn.setEnabled(True)
        self.update_chip()
        if self.running and self._work_job is job:
            n = len(job.job_rows)
            self.set_status(
                f"{job.src.name} を分割中です（{min(job.job_index, n)}/{n}）",
                f"{job.progress}%", "ok")
        elif self.snapping and self._snap_job is job:
            if self._snap_scope_kind == "reverify":
                self.set_status(f"{job.src.name} の境界を再検証中です",
                                f"{job.progress}%", "ok")
            else:
                self.set_status(f"{job.src.name} の境界を補正中です",
                                f"{job.progress}%", "ok")
        elif job.status == "snap_pending":
            if self._auto_logo_needed(job):
                self.set_status(
                    f"{job.src.name} はAT-Xロゴ検出の待ち状態です", "", "idle")
            else:
                self.set_status(
                    f"{job.src.name} は境界補正の待ち状態です", "", "idle")
        else:
            report = getattr(job, "anomaly_report", None)
            if report is not None:
                # 補正済みJobへ戻ったとき、異常判定の要約と詳細を
                # 再度確認できるようにする（報告のみ・境界は変更しない）。
                needs_review = bool(getattr(report, "review_count", 0)
                                    or getattr(report, "global_issues", ()))
                self.set_status(
                    f"{job.src.name} に切り替えました / "
                    f"{report.summary_text()}", "",
                    "idle" if needs_review else "ok")
                self.status_text.setToolTip(report.tooltip_text())
                if getattr(job, "reverify_plan", None) is not None:
                    self.set_status(
                        f"{job.src.name} の再検証結果を確認できます", "", "ok")
            else:
                self.set_status(f"{job.src.name} に切り替えました", "", "ok")

    # ---------- drag & drop ----------
    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            if self.stack.currentWidget() is self.empty_page:
                self.empty_page.set_drag_active(True)
        else:
            ev.ignore()

    def dragLeaveEvent(self, ev):
        self.empty_page.set_drag_active(False)
        super().dragLeaveEvent(ev)

    def dropEvent(self, ev):
        self.empty_page.set_drag_active(False)
        if ev.mimeData().hasUrls():
            self.load(Path(ev.mimeData().urls()[0].toLocalFile()))

    # ---------- file ----------
    def choose_file(self):
        if self._cleanup_running:
            # 一括片付けの対象を固定している間はJobを追加しない。
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        start = str(self.current_job.src.parent) if self.current_job.src else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, "連結録画を選ぶ", start,
            "動画 (*.mp4 *.mkv *.ts *.m2ts *.mov *.avi);;すべてのファイル (*)")
        if path:
            self.load(Path(path))

    def show_error(self, text):
        if self.stack.currentWidget() is self.empty_page:
            self.empty_page.set_error(text)
        else:
            self.set_status(text, "", "alert")

    def load(self, path):
        """動画ファイルを読み込み、Jobとして追加する。

        ffprobe はバックグラウンドで実行し、完了後に `_finish_load()` で
        Jobを作成する。Snapper実行中でもGUIを止めずに追加できる。
        """
        if self._cleanup_running:
            # 一括片付けの対象を固定している間はJobを追加しない。
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        if self.running:
            # Workerによる分割中は、単一Workerの制約を守るため追加を受け付けない。
            # 境界補正中（Snapper実行中）は、Snapperが対象Jobに固定されているため
            # 別Jobの追加・読み込みを許可する。
            self.set_status("分割中はファイルを差し替えられません", "", "idle")
            return
        m = NAME_RE.match(path.stem)
        if not m:
            self.show_error(f"ファイル名を解釈できません: {path.name}\n"
                            "「作品名 - S02E01-E12.mp4」の形式にしてください。")
            return

        # ffprobe はGUIスレッドで待たず、バックグラウンドで実行する。
        # SnapperがI/Oを占有している間もイベントループを止めない。
        # 連続してファイルを追加した場合は、最新の要求の結果だけを反映する。
        self._load_seq += 1
        task = ProbeTask(self._load_seq, path, self._probe_signals)
        self._probe_tasks[task.seq] = task
        task.start()
        if not self.snapping:
            self.set_status(f"{path.name} の長さを確認しています…", "", "ok")

    def _on_probe_done(self, seq, path, dur):
        self._probe_tasks.pop(seq, None)
        if seq != self._load_seq or self._is_shutting_down:
            # 新しい読み込み要求に追い越された、または終了処理中。
            return
        # probe 中に状態が変わった場合は、load() 開始時と同じ条件で拒否する。
        if self._cleanup_running:
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        if self.running:
            self.set_status("分割中はファイルを差し替えられません", "", "idle")
            return
        m = NAME_RE.match(path.stem)
        if not m:
            self.show_error(f"ファイル名を解釈できません: {path.name}\n"
                            "「作品名 - S02E01-E12.mp4」の形式にしてください。")
            return
        self._finish_load(path, m, dur)

    def _on_probe_failed(self, seq, message):
        self._probe_tasks.pop(seq, None)
        if seq != self._load_seq or self._is_shutting_down:
            return
        self.show_error(f"ffprobe で長さを読めません: {message}")

    def _finish_load(self, path, m, dur):
        """ffprobe の結果を受けて Job を生成し、画面へ反映する。"""
        title = m.group(1).strip()
        season = int(m.group(2))
        first = int(m.group(3))
        last = int(m.group(4)) if m.group(4) else first
        # Create Job instance for this file
        self.current_job = Job(
            src=path,
            title=title,
            season=season,
            first=first,
            N=last - first + 1,
            D=dur,
        )
        self.current_job.checked = [True] * self.current_job.N
        self.current_job.long = [False] * self.current_job.N
        self.current_job.status = "loaded"

        # Register the Job with JobManager
        job_id = self.job_manager.add(self.current_job)

        # Update job list display
        self._refresh_job_list()

        self.empty_page.set_error("")
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)
        self.selected_row = 0
        # 実行中の処理状態（running/snapping）と _snap_job は変更しない。
        # 表示を新しいJobへ切り替えても、Snapperは元のJobへ結果を書き込む。
        # self.running は上のガードでFalseの場合のみここへ来る。
        self.snapped = False
        self.snap_hit = 0
        self.job_rows = []
        self.completed_count = 0
        self.strip.clear_progress()
        self.strip.stop_scan()
        # 表示を新しいJobへ切り替えるため、前のJobの解析状態は持ち込まない。
        self.strip.clear_snap_state()
        self._clear_snap_ui_pending()
        self.progress.hide()
        self.file_name.setText(path.name)
        self.file_name.setToolTip(path.name)
        self.length.blockSignals(True)
        self.length.setValue(24.0)
        self.length.blockSignals(False)
        self.chip.show()
        self.update_chip()
        self.stack.setCurrentWidget(self.loaded_page)
        self.reset_period(rebuild=False)
        self.rebuild(initial=True)
        # 新しいJobでは検出範囲・除外状態を引き継がない。
        self._sync_range_ui(self.current_job)
        self._update_lock()
        self.open_btn.setEnabled(True)
        self.progress.hide()
        if self.autosnap.isChecked() and self.current_job.N > 1:
            # 補正の対象と本編長をこの時点で固定する。待機後に開始する
            # 場合も、そのとき表示・変更されている別Jobの値は使わない。
            job = self.current_job
            e = self.length.value() * 60
            # 読み込み後の自動補正は「ロゴ検出→Snapper」の順で行う。
            # 他の処理が実行中なら、その終了後に同じ順序で開始する。
            busy = (self._snap_busy() or self._logo_busy()
                    or bool(self._logo_queue))
            if self._auto_logo_needed(job):
                self.set_status(
                    "読み込みました。AT-Xロゴを検出してから境界を補正します…",
                    "ロゴ検出待ち", "ok")
            elif busy:
                self.set_status(
                    "読み込みました。現在の補正が終わると、このJobの境界を自動補正します",
                    "補正待ち", "idle")
            else:
                self.set_status("境界を検出します…", "", "ok")
            if busy:
                # 実行中の処理がある場合は、待機キューへ登録してから
                # 現在の処理の終了を待つ（起動直後の遅延を挟まない）。
                self._request_auto_snap_for_job(job, e)
            else:
                QTimer.singleShot(
                    80, lambda: self._request_auto_snap_for_job(job, e))
        else:
            self.snapped = False
            self.update_chip()
            if self.snapping:
                self.set_status("読み込みました。ほかのJobの境界補正が終わるまでお待ちください",
                                "補正中", "idle")
            else:
                self.set_status("▶を押して境界を補正してください", "未補正", "ok")

    def reset_period(self, rebuild=True):
        if not self.current_job.src:
            return
        p = auto_period(self.current_job.D, self.current_job.N, self.length.value() * 60)
        self.period.blockSignals(True)
        self.period.setValue(p / 60)
        self.period.blockSignals(False)
        if rebuild:
            self.rebuild()
            self.current_job.expected.clear()
            self._invalidate_reverify_plan(self.current_job)
            self.set_status("設定を変更しました。境界を補正してください。", "未補正", "idle")

    def on_settings(self, _v=None):
        if not self.current_job.src:
            return
        self.rebuild()
        # 設定値が変わったので、長尺変更時に作った予測位置は使わない。
        self.current_job.expected.clear()
        # 本編長・周期が変わったため、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        self.set_status("設定を変更しました。境界を補正してください。", "未補正", "idle")

    # ---------- table / values ----------
    def _output_name(self, i):
        return self.current_job.output_name(i)

    def _enforce_job_boundary_order(self, job, *, sync_ui=True, extra_hard=()):
        """Jobの全境界の順序を保証し、直した境界を返す。

        固定・自動検出の対象外は動かさず、ロゴ確定開始 > 手動 > 自動、
        同順位では開始 > 終了 の優先で、信頼度の低い側を詰める。
        境界を書き換える経路はすべて最後にここを通すこと。
        sync_ui=True なら表示中Jobの表セルと話長も合わせる
        （FilmStripの再描画は呼び出し側の refresh_strip に任せる）。
        """
        hard = {(r, c) for (r, c) in job.vals
                if boundary_is_locked(job, r, c)
                or boundary_is_excluded(job, r, c)}
        # 指定範囲・部分再検証では、対象外の境界をアンカーにして
        # 対象内の境界側を詰める（対象外を変更しない約束を守る）。
        hard |= set(extra_hard or ())
        fixed, changed = enforce_boundary_order(
            job.vals, job.D, hard=hard,
            manual=getattr(job, "manual", None) or (),
            logo_starts=(getattr(job, "logo_confirmed_starts", None)
                         or {}).keys())
        if not changed:
            return changed
        for key, (_old, new) in changed.items():
            job.vals[key] = new
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        if sync_ui and job is self.current_job:
            self.table.blockSignals(True)
            try:
                for (r, c), (_old, new) in changed.items():
                    if 0 <= r < self.table.rowCount():
                        it = self.table.item(r, c)
                        if it is not None:
                            it.setText(fmt(new))
            finally:
                self.table.blockSignals(False)
            for r in sorted({r for r, _c in changed}):
                self.update_len(r)
        return changed

    def rebuild(self, initial=False, invalidate=True):
        if not self.current_job.src:
            return
        e = self.length.value() * 60
        p = self.period.value() * 60
        job = self.current_job
        if len(job.long) != job.N:
            job.long = [False] * job.N
        if len(job.checked) != job.N:
            job.checked = [True] * job.N
        cuts = build_cuts(job.D, job.N, e, p, self.skip.value(), job.long)
        # Only reset vals for initial file load (new Job).
        # For UI rebuild (initial=False), preserve existing vals to retain user edits.
        if initial:
            job.vals = {}
            job.expected = {}
            job.manual = set()
            job.locked = set()
            job.excluded = set()
            job.scan_range = None
            job.snap_candidates = {}
            job.anomaly_report = None
            job.reverify_plan = None
        # 既存値と予測値の混在（欠けた境界だけ予測で補う場合）でも
        # 順序が崩れないよう、表を作る前に全境界を揃えておく。
        for i, (s_, en) in enumerate(cuts):
            if initial or (i, self.C_S) not in job.vals:
                job.vals[(i, self.C_S)] = s_
            if initial or (i, self.C_E) not in job.vals:
                job.vals[(i, self.C_E)] = en
        self._enforce_job_boundary_order(job, sync_ui=False)
        self.pending = None
        self.pending_bar.hide()
        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(cuts))
        self.check_cells = []
        self.long_cells = []
        for i, (s_, en) in enumerate(cuts):
            # Preserve user-edited values on non-initial rebuilds: only fill in
            # keys that are not yet present (a fresh Job on initial load).
            if initial or (i, self.C_S) not in job.vals:
                job.vals[(i, self.C_S)] = s_
            if initial or (i, self.C_E) not in job.vals:
                job.vals[(i, self.C_E)] = en
            # checkbox
            cb = AmberCheck()
            cb.setChecked(job.checked[i])
            cb.setToolTip(f"{job.episode_label(i)} を分割に含める")
            cb.toggled.connect(lambda on, r=i: self.set_checked(r, on))
            cell = QWidget()
            cell.setObjectName("checkCell")
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setAlignment(Qt.AlignCenter)
            cl.addWidget(cb)
            self.table.setCellWidget(i, self.C_CHK, cell)
            self.check_cells.append(cell)
            # ep
            ep = QTableWidgetItem(job.episode_label(i))
            ep.setFlags(Qt.ItemIsEnabled)
            ep.setFont(mono_font(10.5))
            ep.setForeground(QBrush(qcol("mute")))
            self.table.setItem(i, self.C_EP, ep)
            # name
            nm = QTableWidgetItem(job.output_name(i))
            nm.setFlags(Qt.ItemIsEnabled)
            nm.setFont(ui_font(12))
            nm.setForeground(QBrush(qcol("dim")))
            nm.setToolTip(job.output_name(i))
            self.table.setItem(i, self.C_NAME, nm)
            # start/end
            for c in (self.C_S, self.C_E):
                it = QTableWidgetItem(fmt(job.vals[(i, c)]))
                if boundary_is_locked(job, i, c):
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    it.setToolTip("固定中の境界です（タイムラインで右クリックして解除）")
                else:
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
                    if boundary_is_excluded(job, i, c):
                        it.setToolTip(
                            "自動検出の対象外です（手動編集はできます / "
                            "タイムラインで右クリックして解除）")
                    else:
                        it.setToolTip("ダブルクリックで時刻を修正 / ▶ でプレビュー")
                it.setFont(mono_font(11.5))
                it.setForeground(QBrush(qcol("dim")))
                self.table.setItem(i, c, it)
            ln = QTableWidgetItem(fmt(job.vals[(i, self.C_E)] - job.vals[(i, self.C_S)])[:8])
            ln.setFlags(Qt.ItemIsEnabled)
            ln.setFont(mono_font(11))
            ln.setForeground(QBrush(qcol("mute")))
            self.table.setItem(i, self.C_LEN, ln)
            # long checkbox
            lcb = AmberCheck()
            lcb.setChecked(job.long[i])
            lcb.setToolTip(f"{job.episode_label(i)} を長尺（2倍）として扱う")
            lcb.toggled.connect(lambda on, r=i: self.set_long(r, on))
            lcell = QWidget()
            lcell.setObjectName("longCell")
            ll = QHBoxLayout(lcell)
            ll.setContentsMargins(0, 0, 0, 0)
            ll.setAlignment(Qt.AlignCenter)
            ll.addWidget(lcb)
            self.table.setCellWidget(i, self.C_LONG, lcell)
            self.long_cells.append(lcell)
            self.table.setRowHeight(i, 32)
        self.table.blockSignals(False)
        self.selected_row = min(self.selected_row, max(0, len(cuts) - 1))
        self.table.setCurrentCell(self.selected_row, self.C_NAME)
        self.table.selectRow(self.selected_row)
        self.update_specs()
        self.refresh_strip()
        self.sync_counts()
        self.update_row_visuals()
        self._update_sel_info()
        if not initial:
            # 表示切り替え（invalidate=False）では補正済み状態を保持する。
            if invalidate:
                self.snapped = False
                self.invalidate_result()
            self.hide_pending()
            self.update_chip()
            self._update_lock()

    def update_specs(self):
        if not self.current_job.src:
            return
        p = self.period.value() * 60
        e = self.length.value() * 60
        self.spec_len.value.setText(fmt(self.current_job.D)[:8])
        self.spec_n.value.setText(str(self.current_job.N))
        self.spec_period.value.setText(f"{p / 60:.2f}")
        self.spec_gap.value.setText(f"{max(p - e, 0) / 60:.2f}")

    def refresh_strip(self):
        job = self.current_job
        cuts = [(job.vals.get((r, self.C_S), 0.0), job.vals.get((r, self.C_E), 0.0))
                for r in range(self.table.rowCount())]
        self.strip.set_data(cuts, job.D, job.checked, job.long, job.episode_label)
        # 境界の固定状態と、自動補正が見つけたスナップ候補もJobから復元する。
        self.strip.set_boundary_state(
            job.locked, job.snap_candidates, job.excluded)
        # 指定範囲スキャンの対象範囲もJobから復元する（実行前に確認できる）。
        self.strip.set_scan_range(job.scan_range)
        self.strip.set_selected(self.selected_row)
        # 開始時刻が変わった話のサムネイルだけを更新対象にする。
        self._sync_start_thumbs()

    def _thumb_settled_rows(self, job):
        """サムネイル取得を開始してよい開始行を返す（None=全行）。

        境界検出中は、まだ検出されていない開始位置（予測値）で画像を
        取得すると、確定後に同じ話をもう一度取得することになる。開始
        境界が確定した話・手動修正された話・固定された話・今回の検出
        対象より前の話だけを取得対象にする。検出終了後は全行。
        """
        if not (self.snapping and self._snap_job is job):
            return None
        if self._snap_scope_kind == "reverify":
            # 局所再検証は現在値を変更しないため、全行を取得してよい。
            return None
        if self._snap_scope_kind == "range":
            # 指定範囲スキャンでは、対象外の行（範囲外・除外）の開始位置は
            # 変更されないため、そのまま取得を開始してよい。対象行だけ
            # 検出完了を待たせる。
            targets = {r for (r, c) in self._snap_range_keys
                       if c == self.C_S and (r, c) not in job.excluded}
            rows = {r for r in range(self.table.rowCount())
                    if r not in targets}
            rows.update(r for (r, c) in job.snap_done if c == self.C_S)
            return rows
        rows = {r for (r, c) in job.snap_done if c == self.C_S}
        rows.update(r for (r, c) in job.manual if c == self.C_S)
        rows.update(r for (r, c) in job.locked if c == self.C_S)
        # 自動検出の対象外にした開始位置も現在値のまま確定している。
        rows.update(r for (r, c) in job.excluded if c == self.C_S)
        if self._snap_start_row is not None:
            # 部分再検証より前の開始位置は確定済みとして扱う。
            rows.update(range(0, min(int(self._snap_start_row),
                                     self.table.rowCount())))
        return rows

    def _sync_start_thumbs(self):
        """Jobの現在の開始時刻をサムネイル表示へ渡す。

        境界検出や動画の再解析は行わない。表示中のJobの vals を読むだけ
        なので、自動補正・手動修正・長尺変更のどの経路でも同じ値を使う。
        境界検出中は、開始位置が確定した話から順に取得を開始する。
        """
        job = self.current_job
        if not job.src:
            self.thumbs.clear()
            return
        # 境界検出・ロゴ検出中もサムネイル取得は止めない。同じNASを
        # 奪い合わないよう、取得の並列数だけを絞る。確定した開始位置から
        # 順次取得し、検出が終わったら通常の並列数へ戻す。
        busy = ((self.snapping and self._snap_job is job)
                or (self.logo_scanning and self._logo_job is job))
        self.thumbs.set_boundary_busy(busy)
        entries = []
        for r in range(self.table.rowCount()):
            t = job.vals.get((r, self.C_S))
            if t is None:
                continue
            entries.append((r, job.episode_label(r), float(t)))
        self.thumbs.set_episodes(
            job, job.src, entries, fetch_rows=self._thumb_settled_rows(job))
        # 表示中のJobについて、取得済みサムネイルとロゴ区間の整合性を更新する。
        self._update_thumbnail_checks(job)

    # ---------- サムネイルとロゴの整合性 ----------
    def _job_cache_id(self, job):
        """サムネイルのキーに使うJob識別子（StartThumbnailStripと同じ規則）。"""
        if job is None:
            return None
        return job.id if job.id is not None else f"obj:{id(job)}"

    def _thumbnail_scan_segments(self, job, row):
        """開始境界に対するロゴ区間を、保存済みの検出結果から集める。

        新しいデコードは行わない。通常のロゴ検出結果に、サムネイル周辺の
        追加調査結果と、スナップ候補に残っているロゴ位置を加える。
        """
        key = (row, self.C_S)
        out = []
        info = getattr(job, "logo_scan_info", None) or {}
        for item in info.get("detections", ()) or ():
            try:
                if (int(item.get("row", -1)) == row
                        and int(item.get("col", -1)) == self.C_S):
                    out.append(dict(item))
            except (TypeError, ValueError):
                continue
        for item in ((getattr(job, "thumbnail_probe_results", None) or {})
                     .get(key, ()) or ()):
            data = dict(item)
            data["probe"] = True
            out.append(data)
        # 検出結果が残っていない場合（古いJob・失敗時）の予備。
        for cand in ((getattr(job, "snap_candidates", None) or {})
                     .get(key, ()) or ()):
            conf = float(getattr(cand, "logo", 0.0) or 0.0)
            if conf <= 0.0:
                continue
            pos = float(getattr(cand, "pos", 0.0) or 0.0)
            out.append({"start": pos, "end": pos, "confidence": conf,
                        "similarity": 0.0, "peak_time": pos})
        return out

    def _update_thumbnail_checks(self, job):
        """開始サムネイルとロゴ区間の整合性判定を更新する（報告のみ）。

        サムネイル画像・ロゴ検出結果・現在の境界値だけを読み、境界値や
        固定・除外・手動の状態は変更しない。
        """
        if job is None or job is not self.current_job or not job.src:
            return
        try:
            from logo_detection import check_thumbnail_consistency
        except Exception:  # noqa: BLE001 - 照合できない環境でもUIを止めない
            return
        started = time.monotonic()
        scan_state = str(getattr(job, "logo_scan_state", "none") or "none")
        job_id = self._job_cache_id(job)
        checks = {}
        per_row = {}
        logged = {}
        for r in range(self.table.rowCount()):
            t = job.vals.get((r, self.C_S))
            if t is None:
                continue
            item = self.thumbs.item_for_row(r)
            fetch_time = thumbnail_fetch_time(t)
            thumb = None
            if (item is not None
                    and abs(float(item.fetch_time) - fetch_time) <= 1e-6):
                thumb = self.thumbs.assessment_for(item.key)
            check = check_thumbnail_consistency(
                r, t, fetch_time, thumb,
                self._thumbnail_scan_segments(job, r),
                scan_state=scan_state,
                locked=boundary_is_locked(job, r, self.C_S),
                excluded=boundary_is_excluded(job, r, self.C_S),
                manual=(r, self.C_S) in (getattr(job, "manual", None) or ()))
            data = check.to_dict()
            if r == 0:
                # 先頭話の開始は設定値（先頭スキップ）をそのまま使うため、
                # 判定は表示するが自動変更の対象外であることを明示する。
                data["reason"] = (str(data.get("reason") or "")
                                  + "（先頭話の開始は設定値のため自動変更対象外）")
                data["protected"] = data.get("protected") or "first"
            checks[(r, self.C_S)] = data
            per_row[r] = data
            log_key = (job_id, r, round(float(t), 3))
            logged[log_key] = check.state
            if self._thumb_check_states.get(log_key) != check.state:
                LOGO_LOG.info(
                    "thumbnail consistency: job=%s row=%d start=%.3f "
                    "thumb_time=%.3f state=%s sim=%.3f conf=%.3f "
                    "logo_end=%s lead=%s source=%s reason=%s",
                    self._job_label(job), r + 1, float(t),
                    fetch_time, check.state,
                    check.similarity, check.confidence,
                    ("" if check.logo_end is None else f"{check.logo_end:.2f}"),
                    ("" if check.lead is None else f"{check.lead:+.2f}"),
                    check.source, check.reason)
        job.thumbnail_checks = checks
        self._thumb_check_states = logged
        self._thumb_check_seconds = time.monotonic() - started
        self.thumbs.set_logo_checks(per_row)
        self._update_logo_tooltip(job)

    def on_thumbnail_logo_assessed(self, key, result):
        """サムネイルのロゴ照合結果を受けて、整合性判定を更新する。"""
        job = self.current_job
        if job is None or not job.src or result is None:
            return
        if not key or key[0] != self._job_cache_id(job):
            return
        self._update_thumbnail_checks(job)
        self._maybe_schedule_thumbnail_probes(job)

    def _thumbnail_support_for(self, job, bound_keys):
        """Snapperへ渡す、開始サムネイルで確認できたロゴの支持情報。

        整合判定が ok で、サムネイル自体がロゴを検出した境界だけを返す。
        既存の境界候補を支持する加点に使い、新しい候補位置は作らない。
        固定・除外・手動の境界は対象外。
        """
        support = {}
        if job is None:
            return support
        for (r, c), check in (getattr(job, "thumbnail_checks", None) or {}).items():
            if c != self.C_S or (r, c) not in bound_keys:
                continue
            if check.get("state") != "ok" or not check.get("thumb_detected"):
                continue
            conf = float(check.get("confidence", 0.0) or 0.0)
            if conf < LOGO_MIN_CONFIDENCE:
                continue
            if ((r, c) in (getattr(job, "manual", None) or ())
                    or boundary_is_locked(job, r, c)
                    or boundary_is_excluded(job, r, c)):
                continue
            t = job.vals.get((r, c))
            if t is None:
                continue
            if abs(float(check.get("start", -1e9)) - float(t)) > 1e-3:
                # 表示後に境界が変わった古い判定は使わない。
                continue
            support[(r, c)] = [(float(t), conf)]
        return support

    # ---------- ロゴ主軸探索の診断 ----------
    def _update_logo_tooltip(self, job):
        """ロゴ検出数・出現時刻・対応エピソード・推定境界をツールチップに示す。"""
        if not hasattr(self, "logo_btn"):
            return
        job = job if job is not None else self.current_job
        if job is None:
            return
        occurrences = list(getattr(job, "logo_occurrences", None) or ())
        hypotheses = dict(getattr(job, "logo_hypotheses", None) or {})
        info = dict(getattr(job, "logo_scan_info", None) or {})
        if str(info.get("mode", "")) != "full" and not occurrences:
            self.logo_btn.setToolTip(
                "動画全体を低負荷で走査し、AT-Xロゴの出現を各話の"
                "開始境界へ対応付けます。検出結果は境界候補・探索中心と"
                "して使われ、固定・除外・手動の境界は変更しません。")
            return
        scan_s = float(info.get("scan_seconds", 0.0) or 0.0)
        refine_s = float(info.get("refine_seconds", 0.0) or 0.0)
        lead = float(info.get("lead_prior", 0.0) or 0.0)
        lead_src = str(info.get("lead_source", ""))
        lines = [
            f"検出 {len(occurrences)}件 / 対応 {int(info.get('matched', 0) or 0)}"
            f" / 余分 {int(info.get('extra', 0) or 0)}"
            f" / 欠落 {int(info.get('missing', 0) or 0)}",
            f"探索 {scan_s:.1f}秒・詳細解析 {refine_s:.1f}秒"
            f" / ロゴ終了→開始の推定 {lead:.2f}秒"
            f"（{'実測' if lead_src == 'observed' else '既定'}）",
        ]
        scan_errors = int(info.get("scan_errors", 0) or 0)
        refine_errors = int(info.get("refine_errors", 0) or 0)
        if scan_errors or refine_errors:
            lines.append(
                f"一部の解析に失敗: 走査 {scan_errors}件・詳細 {refine_errors}件")
        for occ in occurrences:
            episode = occ.get("episode") or "—"
            status = str(occ.get("status", ""))
            line = (f"#{int(occ.get('index', 0)) + 1:02d} "
                    f"{fmt(float(occ.get('start', 0.0)))}–"
                    f"{fmt(float(occ.get('end', 0.0)))} "
                    f"類似度 {float(occ.get('similarity', 0.0)):.3f}・"
                    f"信頼度 {float(occ.get('confidence', 0.0)):.2f}"
                    f" → {episode} [{status}]")
            if occ.get("estimated_start") is not None:
                line += f" 推定境界 {fmt(float(occ['estimated_start']))}"
                if occ.get("delta") is not None:
                    line += f"（現行から {float(occ['delta']):+.1f}秒）"
            lines.append(line)
            reason = str(occ.get("reason") or "")
            if reason:
                lines.append(f"    {reason}")
        if hypotheses:
            lines.append("境界ごとの推定と結果:")
            for key, hyp in sorted(hypotheses.items()):
                kind = "開始" if hyp.get("kind") == "start" else "前話終了"
                line = (f"  {job.episode_label(int(key[0]))}{kind} "
                        f"推定 {fmt(float(hyp.get('position', 0.0)))}"
                        f"（現行 {float(hyp.get('delta', 0.0)):+.1f}秒）")
                if hyp.get("final") is not None:
                    line += f" → 結果 {fmt(float(hyp['final']))}"
                if hyp.get("decision_reason"):
                    line += f" [{hyp.get('decision_reason')}]"
                lines.append(line)
        self.logo_btn.setToolTip("\n".join(lines))

    def _update_logo_hypothesis_results(self, job):
        """Snapperの結果を、ロゴ対応付けの診断へ反映する（表示のみ）。"""
        if job is None:
            return
        decisions = {}
        for decision in (getattr(job, "snap_report", None) or ()):
            try:
                decisions[(int(decision.row), int(decision.col))] = decision
            except (AttributeError, TypeError, ValueError):
                continue
        for key, hyp in (getattr(job, "logo_hypotheses", None) or {}).items():
            position = hyp.get("position")
            decision = decisions.get(key)
            if decision is None:
                # 今回のSnapperで解析されていない境界（範囲外など）は、
                # 最終結果として記録しない。
                hyp["final"] = None
                hyp["final_delta"] = None
                hyp["adopted"] = None
                continue
            final = job.vals.get(key)
            hyp["final"] = final
            hyp["final_delta"] = (
                float(final) - float(position)
                if (final is not None and position is not None) else None)
            hyp["decision_source"] = str(getattr(decision, "source", ""))
            hyp["decision_reason"] = str(getattr(decision, "reason", ""))
            chosen = getattr(decision, "chosen", None)
            hyp["chosen"] = chosen
            hyp["adopted"] = bool(
                chosen is not None and position is not None
                and abs(float(chosen) - float(position))
                <= LOGO_FIRST_ADOPT_TOL)
        for occ in (getattr(job, "logo_occurrences", None) or ()):
            key = occ.get("key")
            if not key or tuple(key) not in decisions:
                continue
            final = job.vals.get(tuple(key))
            occ["final_start"] = final
            if final is not None and occ.get("estimated_start") is not None:
                occ["final_delta"] = (float(final)
                                      - float(occ["estimated_start"]))
        if job is self.current_job:
            self._update_logo_tooltip(job)

    # ---------- サムネイル周辺の追加調査 ----------
    def _maybe_schedule_thumbnail_probes(self, job):
        """ロゴが見つからない開始境界だけ、サムネイル周辺の追加調査を予約する。

        通常のロゴ検出（境界の前後12秒）が完了していること、ほかの重い
        処理が動いていないことを条件にする。追加調査は一度に
        THUMB_LOGO_PROBE_MAX 件まで予約し、1件終わるたびに次の対象を
        探す（通常の補正を遅らせない）。
        """
        if self._is_shutting_down or job is None or job is not self.current_job:
            return
        if self._thumb_probe_thread is not None or self._thumb_probe_queue:
            return
        if (self.snapping or self.logo_scanning or self.running
                or self._cleanup_running or self._logo_busy()
                or self._snap_busy()):
            return
        scan_state = str(getattr(job, "logo_scan_state", "none") or "none")
        if scan_state not in ("done", "failed"):
            # ロゴ検出の対象外（自動補正オフ）や実行中は追加調査しない。
            return
        done = set(getattr(job, "thumbnail_probe_done", set()) or ())
        job_id = self._job_cache_id(job)
        for (r, c), check in sorted(
                (getattr(job, "thumbnail_checks", None) or {}).items()):
            if c != self.C_S or r == 0:
                continue
            if check.get("state") != "check" or check.get("protected"):
                continue
            if check.get("logo_end") is not None:
                # ロゴ区間は既に分かっている。位置の矛盾は判定側で報告する。
                continue
            if (r, c) in done:
                continue
            t = job.vals.get((r, c))
            if t is None:
                continue
            attempt_key = (job_id, r, round(float(t), 3))
            if self._thumb_probe_attempts.get(attempt_key, 0) >= 2:
                continue
            f = thumbnail_fetch_time(t)
            lo = max(0.0, f - THUMB_LOGO_PROBE_BEFORE)
            hi = min(float(job.D or (f + THUMB_LOGO_PROBE_AFTER)),
                     f + THUMB_LOGO_PROBE_AFTER)
            if hi - lo < 1.0:
                continue
            self._thumb_probe_queue.append(
                (job, r, (lo, hi), float(t)))
            if len(self._thumb_probe_queue) >= THUMB_LOGO_PROBE_MAX:
                break
        if self._thumb_probe_queue:
            self._start_next_thumbnail_probe()

    def _start_next_thumbnail_probe(self):
        """予約済みの追加調査を1件開始する（開始できたらTrue）。"""
        if (self._is_shutting_down or self._thumb_probe_thread is not None):
            return False
        if (self.snapping or self.logo_scanning or self.running
                or self._cleanup_running or self._logo_busy()
                or self._snap_busy()):
            return False
        while self._thumb_probe_queue:
            job, row, window, start = self._thumb_probe_queue.pop(0)
            if job is None or not job.src:
                continue
            t = job.vals.get((row, self.C_S))
            if t is None or abs(float(t) - float(start)) > 1e-3:
                continue
            check = ((getattr(job, "thumbnail_checks", None) or {})
                     .get((row, self.C_S)))
            if not check or check.get("state") != "check":
                continue
            if check.get("logo_end") is not None:
                continue
            attempt_key = (self._job_cache_id(job), row,
                           round(float(start), 3))
            self._thumb_probe_attempts[attempt_key] = (
                self._thumb_probe_attempts.get(attempt_key, 0) + 1)
            try:
                thread = ThumbnailLogoProbeThread(job, row, window)
                thread.result.connect(self.on_thumbnail_logo_probe_result)
                thread.failed.connect(self.on_thumbnail_logo_probe_failed)
                thread.finished.connect(self._on_thumbnail_logo_probe_finished)
            except Exception as ex:  # noqa: BLE001
                LOGO_LOG.info(
                    "thumbnail logo probe unavailable: job=%s row=%d error=%s",
                    self._job_label(job), row + 1,
                    f"{type(ex).__name__}: {ex}")
                continue
            self._thumb_probe_thread = thread
            self._thumb_probe_job = job
            if job is self.current_job:
                self.set_status(
                    f"{job.episode_label(row)} のサムネイル周辺を"
                    "追加調査しています…", "追加調査", "idle")
            thread.start()
            return True
        return False

    def _abort_thumbnail_probes(self, wait=0.0):
        """実行中・待機中の追加調査を中断する（重い処理を優先する）。"""
        self._thumb_probe_queue.clear()
        thread = self._thumb_probe_thread
        # 結果の反映先を外し、終了後の通知を現在の処理へ混ぜない。
        self._thumb_probe_job = None
        if thread is not None and thread.isRunning():
            thread.requestInterruption()
            if wait > 0.0:
                thread.wait(int(wait * 1000.0))

    def on_thumbnail_logo_probe_result(self, row, segments):
        """追加調査の結果を診断へ反映し、整合する場合だけ候補へ加える。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        job = self._thumb_probe_job
        if job is None or not job.src:
            return
        key = (int(row), self.C_S)
        infos = []
        for seg in segments or ():
            peak = getattr(seg, "peak", None)
            infos.append({
                "row": int(row), "col": self.C_S,
                "start": float(getattr(seg, "start", 0.0)),
                "end": float(getattr(seg, "end", 0.0)),
                "similarity": float(getattr(seg, "similarity", 0.0)),
                "confidence": float(getattr(seg, "confidence", 0.0)),
                "frames": int(getattr(seg, "frames", 0)),
                "peak_time": (float(getattr(peak, "time", 0.0))
                              if peak is not None else None),
                "scale": (float(getattr(peak, "scale", 0.0))
                          if peak is not None else None),
                "zscore": (float(getattr(peak, "zscore", 0.0))
                           if peak is not None else None),
                "probe": True,
            })
        job.thumbnail_probe_results[key] = infos
        job.thumbnail_probe_done.add(key)
        applied = 0
        if infos and not boundary_is_locked(job, row, self.C_S):
            t = job.vals.get(key)
            consistent = []
            if t is not None:
                for seg in segments or ():
                    conf = float(getattr(seg, "confidence", 0.0))
                    if conf < LOGO_MIN_CONFIDENCE:
                        continue
                    lead = float(t) - float(getattr(seg, "end", 0.0))
                    # 開始境界と矛盾しないロゴだけを候補へ渡す。矛盾する
                    # 場合は再確認として報告し、境界は変更しない。
                    if 0.0 <= lead <= 10.0:
                        consistent.append(seg)
            if consistent:
                applied = apply_logo_scan(job, {key: consistent})
        LOGO_LOG.info(
            "thumbnail logo probe: job=%s row=%d window=%.1f-%.1f "
            "segments=%d applied=%d elapsed=%.2fs",
            self._job_label(job), row + 1, float(thread.window[0]),
            float(thread.window[1]), len(infos), applied,
            float(getattr(thread, "elapsed", 0.0)))
        self._update_thumbnail_checks(job)
        if job is not self.current_job:
            return
        check = (getattr(job, "thumbnail_checks", None) or {}).get(key) or {}
        state = str(check.get("state", ""))
        if state == "shift":
            self.set_status(
                f"{job.episode_label(row)} の周辺でロゴを検出しましたが、"
                "開始境界と一致しません（境界は変更していません）",
                "要確認", "alert")
        elif applied:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺でロゴを検出し、"
                "境界候補に追加しました（境界位置は変更していません）",
                "", "ok")
        elif infos:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺でロゴを検出しましたが、"
                "境界との関係を確認できません（境界は変更していません）",
                "要確認", "idle")
        else:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺を追加調査しましたが、"
                "ロゴは見つかりませんでした", "", "idle")

    def on_thumbnail_logo_probe_failed(self, row, message):
        """追加調査の失敗を記録する（境界位置は変更しない）。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        job = self._thumb_probe_job
        if job is not None:
            key = (int(row), self.C_S)
            job.thumbnail_probe_done.add(key)
            LOGO_LOG.info(
                "thumbnail logo probe failed: job=%s row=%d error=%s",
                self._job_label(job), row + 1, message)
            self._update_thumbnail_checks(job)
            if job is self.current_job:
                self.set_status(
                    f"{job.episode_label(row)} のサムネイル周辺の追加調査に"
                    f"失敗しました: {message}", "", "alert")

    def _on_thumbnail_logo_probe_finished(self):
        """追加調査スレッドの後片付けと、次の調査の開始。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        self._thumb_probe_thread = None
        self._thumb_probe_job = None
        thread.deleteLater()
        if self._is_shutting_down:
            self._thumb_probe_queue.clear()
            return
        if not self._start_next_thumbnail_probe():
            # 追加調査が終わったら、新しい判定結果で次の対象を探す。
            self._maybe_schedule_thumbnail_probes(self.current_job)

    def _update_sel_info(self):
        r = self.selected_row
        job = self.current_job
        if not job.src or r < 0 or (r, self.C_S) not in job.vals:
            self.tl_ep.setText("")
            self.tl_start.setText("")
            self.tl_end.setText("")
            self.tl_len.setText("")
            return
        s, e = job.vals[(r, self.C_S)], job.vals[(r, self.C_E)]
        self.tl_ep.setText(job.episode_label(r))
        self.tl_start.setText(fmt(s))
        self.tl_end.setText(fmt(e))
        self.tl_len.setText(fmt(e - s)[:8])

    def update_row_visuals(self):
        rsel = self.selected_row
        for r in range(self.table.rowCount()):
            selected = r == rsel
            if r < len(getattr(self, "check_cells", [])):
                c1 = self.check_cells[r]
                c1.setProperty("selected", selected)
                repolish(c1)
                c2 = self.long_cells[r]
                c2.setProperty("selected", selected)
                repolish(c2)
            ep = self.table.item(r, self.C_EP)
            if ep:
                ep.setForeground(QBrush(qcol("amber" if selected else "mute")))
            nm = self.table.item(r, self.C_NAME)
            if nm:
                nm.setForeground(QBrush(qcol("bone" if selected else "dim")))
        if hasattr(self, "thumbs"):
            self.thumbs.set_selected(self.selected_row)

    def on_selection_changed(self):
        r = self.table.currentRow()
        if r < 0:
            return
        self.selected_row = r
        self.update_row_visuals()
        self.strip.set_selected(r)
        self._update_sel_info()

    def select_row(self, r):
        if r < 0 or r >= self.table.rowCount():
            return
        self.table.setCurrentCell(r, self.C_NAME)
        self.table.selectRow(r)
        self.table.scrollToItem(self.table.item(r, self.C_NAME),
                                QAbstractItemView.PositionAtCenter)
        self.selected_row = r
        self.update_row_visuals()
        self.strip.set_selected(r)
        self._update_sel_info()

    def sync_counts(self):
        n = sum(1 for x in self.current_job.checked if x)
        total = self.table.rowCount()
        self.cue_count.setText(f"{total}話中 {n}話を選択")
        self.header.set_state(n == total and total > 0, 0 < n < total)
        if self.running and self._op_targets_current():
            self.split_btn.setText("中止")
            self.split_btn.setEnabled(True)
            return
        self.split_btn.setText(f"選択した{n}話を分割" if n else "話を選んでください")
        self.split_btn.setEnabled(n > 0 and not (self.running or self.snapping))

    def set_checked(self, row, on):
        if not (0 <= row < len(self.current_job.checked)):
            return
        was_done = self.completed_count > 0
        self.invalidate_result()
        self.current_job.checked[row] = bool(on)
        self.sync_counts()
        self.refresh_strip()
        self.select_row(row)
        self.update_chip()
        if was_done:
            self.set_status("話の選択を変更しました。もう一度分割してください。", "", "idle")

    def set_all_checked(self, on):
        if self.table.rowCount() == 0:
            return
        was_done = self.completed_count > 0
        self.invalidate_result()
        self.current_job.checked = [bool(on)] * self.table.rowCount()
        for r in range(self.table.rowCount()):
            cell = self.check_cells[r]
            cb = cell.findChild(AmberCheck)
            if cb:
                cb.blockSignals(True)
                cb.setChecked(bool(on))
                cb.blockSignals(False)
        self.sync_counts()
        self.refresh_strip()
        self.update_chip()
        if was_done:
            self.set_status("話の選択を変更しました。もう一度分割してください。", "", "idle")

    def set_time(self, r, c, t, force=False):
        # 固定された境界は、明示的な解除なしには動かさない。
        if not force and boundary_is_locked(self.current_job, r, c):
            return False
        # 前後の境界を越える位置には置けない。
        lo, hi = self._boundary_limits(r, c)
        t = min(max(float(t), lo), hi)
        self.current_job.vals[(r, c)] = t
        self._enforce_job_boundary_order(self.current_job)
        t = self.current_job.vals[(r, c)]
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        it = self.table.item(r, c)
        if it:
            self.table.blockSignals(True)
            it.setText(fmt(t))
            self.table.blockSignals(False)
        self.update_len(r)
        if hasattr(self, "strip") and hasattr(self, "tl_ep"):
            self.refresh_strip()
            self._update_sel_info()
        return True

    def update_len(self, r):
        try:
            d = max(self.current_job.vals[(r, self.C_E)] - self.current_job.vals[(r, self.C_S)], 0)
        except KeyError:
            return
        it = self.table.item(r, self.C_LEN)
        if it:
            self.table.blockSignals(True)
            it.setText(fmt(d)[:8])
            self.table.blockSignals(False)

    def shift_after(self, r, delta):
        """指定行より後を delta 秒ずらす（固定・除外境界は動かさない）。

        固定された境界と自動検出の対象外にした境界は動かさず、その間にある
        境界だけを範囲内でずらす。
        各境界は独立した値として更新する。前話の終了と次話の開始が同じ
        時刻でも、それぞれ別の境界として同じ delta だけ動かす。
        """
        job = self.current_job
        n = self.table.rowCount()
        keys = [(j, c) for j in range(r + 1, n)
                for c in (self.C_S, self.C_E) if (j, c) in job.vals]
        if not keys:
            return
        moving = {key for key in keys
                  if not boundary_is_locked(job, *key)
                  and not boundary_is_excluded(job, *key)}
        # 動かさない境界（固定・対象外）をアンカーにする。移動する境界は
        # すべて同じ delta だけ動くため、アンカー間へ収めれば順序を保った
        # まま、固定境界を越えずに反映できる。
        anchors = [job.vals.get((r, self.C_E), 0.0)]
        anchors.extend(job.vals[key] for key in keys if key not in moving)
        anchors.append(job.D)
        anchors.sort()
        changed = False
        self.table.blockSignals(True)
        try:
            for key in keys:
                if key not in moving:
                    continue
                old = job.vals[key]
                lo = max((a for a in anchors if a <= old), default=0.0)
                hi = min((a for a in anchors if a >= old), default=job.D)
                target = min(max(old + delta, lo), hi)
                if job.vals.get(key) == target:
                    continue
                job.vals[key] = target
                changed = True
                it = self.table.item(*key)
                if it is not None:
                    it.setText(fmt(target))
        finally:
            self.table.blockSignals(False)
        # アンカー間の詰め方でも順序が崩れる既存状態に備え、最後に
        # 全境界の順序を保証する（固定・除外は動かさない）。
        repaired = self._enforce_job_boundary_order(job)
        if not changed and not repaired:
            return
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        for j in range(r + 1, n):
            self.update_len(j)

    def on_item_changed(self, item):
        r, c = item.row(), item.column()
        if c not in (self.C_S, self.C_E):
            return
        if boundary_is_locked(self.current_job, r, c):
            # 固定中の境界は表からも編集できない。表示を元の値へ戻す。
            old_locked = self.current_job.vals.get((r, c), 0.0)
            self.table.blockSignals(True)
            item.setText(fmt(old_locked))
            self.table.blockSignals(False)
            self.set_status(
                f"{self.current_job.episode_label(r)} の"
                f"{'開始' if c == self.C_S else '終了'}位置は固定されています",
                "固定中", "idle")
            return
        old = self.current_job.vals.get((r, c))
        try:
            new = parse(item.text())
        except ValueError:
            self.table.blockSignals(True)
            item.setText(fmt(old if old is not None else 0.0))
            self.table.blockSignals(False)
            self.set_status("時刻の形式が正しくありません（例: 00:12:34.000）", "", "alert")
            return
        typed = min(max(new, 0.0), self.current_job.D)
        # 前話の終了・次話の開始・自分の話の反対側の境界を越える時刻は
        # 受け付けず、越えられない位置まで詰める。相手側は動かさない。
        lo, hi = self._boundary_limits(r, c)
        new = min(max(typed, lo), hi)
        clamped = abs(new - typed) > 0.0005
        if old is not None and abs(new - old) <= 0.0005:
            # 表示の正規化だけ（フラグ・色変更など）の通知は編集扱いしない。
            self.table.blockSignals(True)
            item.setText(fmt(new))
            self.table.blockSignals(False)
            if clamped:
                self.set_status(
                    "前後の境界を越えられないため、"
                    f"{fmt(new)} までしか動かせません", "", "alert")
            return
        self.current_job.vals[(r, c)] = new
        # 手動修正として記録し、以降の自動補正で根拠なく上書きしない。
        self.current_job.manual.add((r, c))
        self._enforce_job_boundary_order(self.current_job)
        new = self.current_job.vals[(r, c)]
        self.current_job.expected.clear()
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        self.table.blockSignals(True)
        try:
            item.setText(fmt(new))
        finally:
            self.table.blockSignals(False)
        self.update_len(r)
        self.refresh_strip()
        self._update_sel_info()
        if old is not None and abs(new - old) > 0.0005:
            prev = self.pending[1] if self.pending and self.pending[0] == r else 0.0
            self.pending = (r, prev + new - old)
            self.show_pending()
            self.snapped = False
            self.invalidate_result()
            self.update_chip()
            job = self.current_job
            note = ("（前後の境界を越えられないため詰めました）"
                    if clamped else "")
            self.set_status(
                f"時刻を変更しました{note}。確認して、以降の話に反映できます。",
                job.episode_label(r), "idle")

    # ---------- boundary drag / lock ----------
    def _boundary_limits(self, row, col):
        """ドラッグ・時刻編集で動かせる範囲 (下限, 上限) を返す。

        開始は前話の終了から自話の終了まで、終了は自話の開始から
        次話の開始まで。隣接話と時刻が同じでも越えられない。
        既に順序に反した状態で範囲が空になる場合だけ、直せる向きへ
        動かせるよう下限と上限の間を許す（確定時に全体を直す）。
        """
        job = self.current_job
        lo, hi = 0.0, job.D
        if col == self.C_S:
            if row > 0:
                lo = max(lo, job.vals.get((row - 1, self.C_E), 0.0))
            hi = min(hi, job.vals.get((row, self.C_E), job.D))
        else:
            lo = max(lo, job.vals.get((row, self.C_S), 0.0))
            if row + 1 < job.N:
                hi = min(hi, job.vals.get((row + 1, self.C_S), job.D))
        return min(lo, hi), max(lo, hi)

    def on_boundary_moved(self, row, col, t, snap_label=""):
        """FilmStripのドラッグ確定をJob・CueTable・FilmStripへ反映する。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N):
            return
        # 別Jobの処理中は表示中Jobを編集できる。表示中Job自身の処理中と
        # 一括片付け中だけを拒否する。
        if self._op_targets_current() or self._cleanup_running:
            return
        if job.cleanup_state == "done":
            return
        if boundary_is_locked(job, row, col):
            # 固定されているのはこの境界だけ。隣接する同位置の境界が
            # 固定されていても、こちらは動かせる。
            self.set_status("固定中の境界は移動できません", "固定中", "idle")
            return
        lo, hi = self._boundary_limits(row, col)
        t = min(max(float(t), lo), hi)
        # 変更するのはドラッグした境界だけ。同位置の隣接境界は動かさない。
        job.vals[(row, col)] = t
        # 手動で確定した境界として記録し、自動補正で根拠なく
        # 上書きされないようにする。
        job.manual.add((row, col))
        self._enforce_job_boundary_order(job)
        t = job.vals[(row, col)]
        self.table.blockSignals(True)
        try:
            it = self.table.item(row, col)
            if it is not None:
                it.setText(fmt(t))
        finally:
            self.table.blockSignals(False)
        self.update_len(row)
        # 手動の変更後は、長尺変更時の予測位置を使わない。
        job.expected.clear()
        self._invalidate_reverify_plan(job)
        self.hide_pending()
        self.snapped = False
        self.invalidate_result()
        self.refresh_strip()
        self._update_sel_info()
        self.update_chip()
        part = "開始" if col == self.C_S else "終了"
        snap_text = f"（吸着: {snap_label}）" if snap_label else ""
        self.set_status(
            f"{job.episode_label(row)} の{part}位置を {fmt(t)} に変更しました"
            f"{snap_text}", "手動", "ok")

    def align_episode_ends(self):
        """終了位置を「開始＋本編の長さ−2秒」に一括で揃える。

        開始位置はAT-Xロゴでほぼ確定する一方、終了位置はCMや次話開始との
        位置関係で大きく外れることがある。通常話の本編長が一定なら、
        終了位置は開始位置から決まる。特別MVなどで実際に長い話も
        短くなってしまうため、適用前に変更一覧を確認する。
        固定・除外した終了位置は変更しない。長尺話は2倍の長さにする。
        """
        job = self.current_job
        if not job.src:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は終了位置を変更できません", "処理中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは変更できません", "", "idle")
            return
        base_duration = max(60.0, self.length.value() * 60.0 - 2.0)
        changes = []
        skipped = 0
        capped = 0
        for row in range(job.N):
            start_key = (row, self.C_S)
            end_key = (row, self.C_E)
            if start_key not in job.vals or end_key not in job.vals:
                continue
            if (boundary_is_locked(job, row, self.C_E)
                    or boundary_is_excluded(job, row, self.C_E)):
                skipped += 1
                continue
            duration = base_duration * (2.0 if job.long[row] else 1.0)
            if job.long[row]:
                duration += 2.0
            start = float(job.vals[start_key])
            current = float(job.vals[end_key])
            # 次話の開始を越えて終了を置くことはできない。開始が
            # 次話開始より後にある既存の矛盾は、ここでは触らない。
            cap = float(job.D)
            if row + 1 < job.N and (row + 1, self.C_S) in job.vals:
                cap = min(cap, float(job.vals[(row + 1, self.C_S)]))
            if cap < start:
                skipped += 1
                continue
            raw_target = start + duration
            target = min(cap, raw_target)
            if abs(target - current) < 0.05:
                continue
            if target < raw_target - 0.05:
                capped += 1
            changes.append((row, current, target))
        if not changes:
            self.set_status(
                "終了位置はすでに揃っています"
                + (f"（対象外 {skipped}件）" if skipped else ""),
                "", "idle")
            return
        lines = []
        for row, current, target in changes:
            start = float(job.vals[(row, self.C_S)])
            lines.append(
                f"{job.episode_label(row)}: "
                f"{fmt(current - start)[:8]} → {fmt(target - start)[:8]}"
                f"（{target - current:+.1f}秒）")
        body = (
            f"{len(changes)}話の終了位置を、開始＋{fmt(base_duration)[:8]}"
            "（長尺話はその2倍）に揃えます。"
            "特別MVなどで実際に長い話も短くなります。")
        if skipped:
            body += f"対象外の{skipped}件（固定・除外など）は変更しません。"
        if capped:
            body += (f"{capped}件は次話の開始を越えられないため、"
                     "そこまでで止めます。")
        if not self.confirm("終了位置を揃えますか？", body,
                            "\n".join(lines), confirm="揃える"):
            return
        self.table.blockSignals(True)
        try:
            for row, _current, target in changes:
                job.vals[(row, self.C_E)] = target
                # 手動確定として記録し、自動補正で根拠なく戻されないようにする。
                job.manual.add((row, self.C_E))
                item = self.table.item(row, self.C_E)
                if item is not None:
                    item.setText(fmt(target))
        finally:
            self.table.blockSignals(False)
        for row, _current, _target in changes:
            self.update_len(row)
        repaired = self._enforce_job_boundary_order(job)
        job.expected.clear()
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        self.hide_pending()
        self.invalidate_result()
        self.refresh_strip()
        self._update_sel_info()
        self.update_chip()
        self._update_lock()
        self.set_status(
            f"{len(changes)}話の終了位置を揃えました"
            + (f"（対象外 {skipped}件は変更なし）" if skipped else "")
            + (f"（順序の調整 {len(repaired)}件）" if repaired else ""),
            "手動", "ok")

    def _remember_logo_confirmed_starts(self, job, results):
        """強いロゴが対応付いた開始境界を、固定候補としてJobへ残す。

        ロゴ検出直後はまだ開始位置が予測値のことがあるため、ここでは
        固定しない。Snapperが黒フレーム等で開始位置を確定した後、
        _lock_logo_confirmed_starts が固定する。すでに補正済みのJobで
        手動ロゴ検出した場合は、呼び出し側ですぐ固定できる。
        """
        confirmed = {}
        for key, segs in (results or {}).items():
            try:
                row, col = int(key[0]), int(key[1])
            except (TypeError, ValueError, IndexError):
                continue
            if row <= 0 or col != self.C_S:
                continue
            current = float(job.vals.get((row, col), 0.0) or 0.0)
            candidates = []
            for seg in segs or ():
                conf = float(getattr(seg, "confidence", 0.0) or 0.0)
                if conf < LOGO_MIN_CONFIDENCE:
                    continue
                logo_end = float(getattr(seg, "end", 0.0) or 0.0)
                candidates.append((conf, -abs((current - logo_end) - 2.0),
                                   logo_end))
            if not candidates:
                continue
            conf, _score, logo_end = max(candidates)
            confirmed[(row, col)] = {
                "logo_end": logo_end,
                "confidence": conf,
            }
        job.logo_confirmed_starts = confirmed
        return confirmed

    def _lock_logo_confirmed_starts(self, job, eligible_keys=None):
        """ロゴで裏付けられた開始境界を固定する。

        最終開始位置がロゴ終了の-2〜8秒後にある場合だけ固定する。
        手動・除外した開始位置は、ユーザーの指定を優先して固定しない。
        eligible_keys を渡すと、その境界だけを対象にする（Snapperが
        実際に確定した開始位置だけを固定するため）。
        """
        confirmed = getattr(job, "logo_confirmed_starts", None) or {}
        newly_locked = []
        for key, info in confirmed.items():
            if eligible_keys is not None and key not in eligible_keys:
                continue
            row, col = key
            if col != self.C_S or key not in job.vals:
                continue
            if boundary_is_locked(job, row, col):
                continue
            if boundary_is_excluded(job, row, col):
                continue
            if key in (getattr(job, "manual", None) or ()):
                continue
            lead = float(job.vals[key]) - float(info.get("logo_end", 0.0))
            if not (-2.0 <= lead <= 8.0):
                continue
            job.locked.add(key)
            newly_locked.append(key)
        if newly_locked:
            LOGO_LOG.info(
                "logo confirmed starts locked: job=%s count=%d rows=%s",
                self._job_label(job), len(newly_locked),
                [row + 1 for row, _col in newly_locked])
            if job is self.current_job:
                for row, col in newly_locked:
                    self._refresh_boundary_item(row, col)
                self.strip.set_boundary_state(
                    job.locked, job.snap_candidates, job.excluded)
        return newly_locked

    def _refresh_boundary_item(self, row, col):
        """固定・除外状態に合わせてCueTableセルの編集可否と説明を更新する。"""
        it = self.table.item(row, col)
        if it is None:
            return
        # setFlags/setToolTip は itemChanged を発火するため、時刻編集として
        # 扱われないよう更新中はシグナルを止める。
        self.table.blockSignals(True)
        try:
            if boundary_is_locked(self.current_job, row, col):
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                it.setToolTip("固定中の境界です（タイムラインで右クリックして解除）")
            else:
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable
                            | Qt.ItemIsEditable)
                if boundary_is_excluded(self.current_job, row, col):
                    it.setToolTip(
                        "自動検出の対象外です（手動編集はできます / "
                        "タイムラインで右クリックして解除）")
                else:
                    it.setToolTip("ダブルクリックで時刻を修正 / ▶ でプレビュー")
        finally:
            self.table.blockSignals(False)

    def toggle_boundary_lock(self, row, col):
        """境界の固定/解除を切り替える（Job単位で保持される）。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N) or (row, col) not in job.vals:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は境界の固定を変更できません", "固定中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは固定を変更できません", "固定中", "idle")
            return
        part = "開始" if col == self.C_S else "終了"
        label = f"{job.episode_label(row)} の{part}位置"
        # 固定/解除はこの境界だけに適用する。隣接する話の開始・終了と
        # 時刻が同じでも、相手の固定状態は変更しない。
        if (row, col) in job.locked:
            job.locked.discard((row, col))
            # 固定を解除した境界は、ユーザーが明示的に保護を外したものと
            # みなし、手動保護も解除して自動補正の対象へ戻す。
            job.manual.discard((row, col))
            # ロゴ確定による自動固定も解除し、次の補正で勝手に戻さない。
            confirmed = getattr(job, "logo_confirmed_starts", None)
            if isinstance(confirmed, dict):
                confirmed.pop((row, col), None)
            self._refresh_boundary_item(row, col)
            self.set_status(
                f"{label}の固定を解除しました。再び編集・自動補正できます。",
                "", "ok")
        else:
            job.locked.add((row, col))
            self._refresh_boundary_item(row, col)
            self.set_status(
                f"{label}を固定しました。ドラッグ・自動補正・長尺変更でも"
                "移動しません。", "固定", "ok")
        # 固定状態が変わると、適用前プランの保護判定も変わる。
        self._invalidate_reverify_plan(job)
        self.refresh_strip()

    def toggle_boundary_exclusion(self, row, col):
        """境界を自動検出の対象から除外/復帰させる（Job単位で保持）。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N) or (row, col) not in job.vals:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は境界の除外を変更できません", "処理中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status(
                "片付け済みのジョブは除外を変更できません", "処理中", "idle")
            return
        part = "開始" if col == self.C_S else "終了"
        label = f"{job.episode_label(row)} の{part}位置"
        if (row, col) in job.excluded:
            job.excluded.discard((row, col))
            self.set_status(
                f"{label}の自動検出の除外を解除しました。"
                "次回の自動補正・再検証の対象に戻ります。", "", "ok")
        else:
            job.excluded.add((row, col))
            self.set_status(
                f"{label}を自動検出の対象外にしました。"
                "自動補正・再検証・長尺変更の再計算では動かしません"
                "（手動編集はできます）。", "除外", "ok")
        self._refresh_boundary_item(row, col)
        self._invalidate_reverify_plan(job)
        self.refresh_strip()

    # ---------- scan range ----------
    @staticmethod
    def _fmt_range_edit(t):
        """範囲入力欄に表示する時刻（秒精度）。"""
        return fmt(float(t))[:8]

    def _range_target_keys(self, job, rng):
        """指定範囲内にある既存境界のキーを返す。"""
        if rng is None:
            return []
        lo, hi = rng
        return [(r, c) for r in range(job.N)
                for c in (self.C_S, self.C_E)
                if (r, c) in job.vals
                and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6]

    def _update_range_visuals(self):
        """検出範囲の表示（タイムライン・ボタン・注記）を更新する。"""
        job = self.current_job
        rng = getattr(job, "scan_range", None)
        active = rng is not None
        if hasattr(self, "strip"):
            self.strip.set_scan_range(rng)
        self.range_note.setVisible(active)
        if active:
            lo, hi = rng
            self.range_note.setText(
                f"対象: {self._fmt_range_edit(lo)}–{self._fmt_range_edit(hi)}"
                "（範囲外・固定・除外の境界は変更しません）")
            self.snap_btn.setText("指定範囲を自動で補正")
            self.snap_btn.setToolTip(
                f"検出範囲 {self._fmt_range_edit(lo)}–"
                f"{self._fmt_range_edit(hi)} の既存境界だけを補正します"
                "（Ctrl+R）。範囲外の境界は変更しません。")
        else:
            self.snap_btn.setText("境界を自動で補正")
            self.snap_btn.setToolTip(
                "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
                "探します（Ctrl+R）")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
            "自動的に検出します"
            + ("（指定範囲内の境界のみ）" if active else ""))

    def _sync_range_ui(self, job=None):
        """Jobの検出範囲を入力欄・タイムラインへ復元する（シグナル停止）。"""
        job = job or self.current_job
        rng = getattr(job, "scan_range", None)
        self.range_check.blockSignals(True)
        try:
            self.range_check.setChecked(rng is not None)
        finally:
            self.range_check.blockSignals(False)
        self.range_start_edit.blockSignals(True)
        self.range_end_edit.blockSignals(True)
        try:
            if rng is not None:
                self.range_start_edit.setText(self._fmt_range_edit(rng[0]))
                self.range_end_edit.setText(self._fmt_range_edit(rng[1]))
            else:
                self.range_start_edit.clear()
                self.range_end_edit.clear()
        finally:
            self.range_start_edit.blockSignals(False)
            self.range_end_edit.blockSignals(False)
        self._update_range_visuals()

    def _fill_range_defaults(self, job):
        """範囲指定をオンにしたとき、空の入力欄を選択中の話で埋める。"""
        if self.range_start_edit.text().strip() and \
                self.range_end_edit.text().strip():
            return
        r = self.selected_row
        s = job.vals.get((r, self.C_S))
        e = job.vals.get((r, self.C_E))
        if s is None or e is None:
            return
        if not self.range_start_edit.text().strip():
            self.range_start_edit.setText(self._fmt_range_edit(s))
        if not self.range_end_edit.text().strip():
            self.range_end_edit.setText(self._fmt_range_edit(e))

    def _apply_range_from_edits(self, *, show_errors=True):
        """入力欄の範囲をJobへ反映する。成功したらTrueを返す。"""
        job = self.current_job
        if not job.src:
            return False
        if not self.range_check.isChecked():
            job.scan_range = None
            self._update_range_visuals()
            return True
        try:
            lo = parse(self.range_start_edit.text())
            hi = parse(self.range_end_edit.text())
        except (TypeError, ValueError):
            if show_errors:
                self.set_status(
                    "検出範囲の時刻を正しく入力してください（例: 30:00）",
                    "", "alert")
            return False
        if not (math.isfinite(lo) and math.isfinite(hi)):
            if show_errors:
                self.set_status("検出範囲の時刻が正しくありません", "", "alert")
            return False
        limit = max(float(job.D), 0.0)
        lo = min(max(lo, 0.0), limit)
        hi = min(max(hi, 0.0), limit)
        if hi - lo < 1.0:
            if show_errors:
                self.set_status(
                    "検出範囲は「開始 < 終了」になるように指定してください",
                    "", "alert")
            return False
        job.scan_range = (lo, hi)
        # 動画長で切り詰めた場合は、入力欄も実際の対象範囲に合わせる。
        self.range_start_edit.setText(self._fmt_range_edit(lo))
        self.range_end_edit.setText(self._fmt_range_edit(hi))
        self._update_range_visuals()
        if show_errors:
            count = len([k for k in self._range_target_keys(
                job, job.scan_range) if k not in job.excluded])
            if count:
                self.set_status(
                    f"検出範囲を {self._fmt_range_edit(lo)}–"
                    f"{self._fmt_range_edit(hi)} に設定しました"
                    f"（検出対象の境界 {count} 箇所）。"
                    "範囲外の境界は変更しません。", "", "ok")
            else:
                self.set_status(
                    "指定範囲内に検出対象の境界がありません。"
                    "範囲を広げるか解除してください。", "", "idle")
        return True

    def _on_range_toggled(self, on):
        """検出範囲チェックの切替。"""
        job = self.current_job
        if not job.src:
            self.range_check.blockSignals(True)
            self.range_check.setChecked(False)
            self.range_check.blockSignals(False)
            return
        if on:
            self._fill_range_defaults(job)
            if not self._apply_range_from_edits(show_errors=True):
                # 入力が不正なままオンにしない（全体スキャンと混同しない）。
                self.range_check.blockSignals(True)
                self.range_check.setChecked(False)
                self.range_check.blockSignals(False)
                job.scan_range = None
                self._update_range_visuals()
        else:
            job.scan_range = None
            self._update_range_visuals()
            self.set_status(
                "検出範囲を解除しました。全体を対象に補正できます。", "", "ok")
        self._update_lock()

    def _on_range_edited(self):
        """範囲入力欄の編集確定。オンのときだけJobへ反映する。"""
        if self.range_check.isChecked():
            self._apply_range_from_edits(show_errors=True)
            self._update_lock()

    def _on_strip_range_selected(self, lo, hi):
        """タイムラインのルーラーで選択した範囲を検出範囲として設定する。"""
        job = self.current_job
        if not job.src:
            return
        limit = max(float(job.D), 0.0)
        lo = min(max(float(lo), 0.0), limit)
        hi = min(max(float(hi), 0.0), limit)
        if hi - lo < 1.0:
            return
        job.scan_range = (lo, hi)
        self.range_check.blockSignals(True)
        self.range_check.setChecked(True)
        self.range_check.blockSignals(False)
        self.range_start_edit.setText(self._fmt_range_edit(lo))
        self.range_end_edit.setText(self._fmt_range_edit(hi))
        self._update_range_visuals()
        count = len([k for k in self._range_target_keys(
            job, job.scan_range) if k not in job.excluded])
        self.set_status(
            f"検出範囲を {self._fmt_range_edit(lo)}–"
            f"{self._fmt_range_edit(hi)} に設定しました"
            + (f"（検出対象の境界 {count} 箇所）" if count else
               "（範囲内に検出対象の境界がありません）")
            + "。範囲外の境界は変更しません。", "", "ok")
        self._update_lock()

    def clear_scan_range(self):
        """検出範囲を解除し、従来どおり全体を対象に戻す。"""
        job = self.current_job
        if not job.src:
            return
        had = job.scan_range is not None
        job.scan_range = None
        self.range_check.blockSignals(True)
        self.range_check.setChecked(False)
        self.range_check.blockSignals(False)
        self._update_range_visuals()
        self._update_lock()
        if had:
            self.set_status(
                "検出範囲の指定を解除しました。全体を対象に補正できます。",
                "", "ok")

    def on_boundary_drag_refused(self, row, col):
        """固定中の境界をドラッグしようとしたときの案内。"""
        job = self.current_job
        part = "開始" if col == self.C_S else "終了"
        self.set_status(
            f"{job.episode_label(row)} の{part}位置は固定されています。"
            "右クリックで固定を解除できます。", "固定中", "idle")

    def hide_pending(self):
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)

    def show_pending(self):
        if not self.pending:
            self.pending_bar.hide()
            self.pending_gap.setFixedHeight(0)
            return
        r, d = self.pending
        job = self.current_job
        self.pending_text.setText(f"{job.episode_label(r)} の変更（{d:+.1f}秒）")
        self.pending_bar.show()
        self.pending_gap.setFixedHeight(8)

    def apply_pending(self):
        if not self.pending:
            return
        r, d = self.pending
        self.invalidate_result()
        self.snapped = False
        # 手動の移動を以降へ反映したため、長尺変更時の予測位置は破棄する。
        self.current_job.expected.clear()
        self.shift_after(r, d)
        self.refresh_strip()
        self._update_sel_info()
        self.hide_pending()
        job = self.current_job
        self.set_status(f"{job.episode_label(r)} の変更（{d:+.1f}秒）を、以降の話に反映しました。",
                        "", "idle")

    def _apply_recalculated_cuts(self, job, new_cuts):
        """再計算した境界をJob内部のデータと画面へ反映する。

        Job.vals を先に更新し、CueTable は選択中の行に限らず全行を
        順に更新する。FilmStrip は最後に一度だけ現在の vals から作り直す。
        表示中のJob以外には書き込まない（呼び出し元は current_job のみ）。
        """
        for i, (s, e) in enumerate(new_cuts):
            job.set_value(i, self.C_S, s)
            job.set_value(i, self.C_E, e)
        # recalc_cuts 側でも保証しているが、反映側でも順序を守る。
        self._enforce_job_boundary_order(job, sync_ui=False)
        on_screen = job is self.current_job
        if on_screen:
            self.table.blockSignals(True)
            try:
                for i in range(len(new_cuts)):
                    for c in (self.C_S, self.C_E):
                        it = self.table.item(i, c)
                        if it is not None:
                            it.setText(fmt(job.vals[(i, c)]))
            finally:
                self.table.blockSignals(False)
        if not on_screen:
            return
        for i in range(len(new_cuts)):
            self.update_len(i)
        self.refresh_strip()
        self._update_sel_info()

    def set_long(self, r, flag):
        """長尺のON/OFFを、変更した話から最終話まで連鎖的に再計算する。

        変更した話の長さを本編の長さ e だけ増減し、以降の話は「前の話と
        の間隔」と「各話自身の長さ」を保ったまま順に並べ直す。元動画の
        総時間 D を超える分は切り詰める。境界補正で得た実際の値や手動修
        正は、変更した話の開始位置と後続話の長さ・間隔として引き継ぐ。
        """
        job = self.current_job
        if not job.src:
            return
        if not (0 <= r < len(job.long)) or job.long[r] == flag:
            return
        job.long[r] = flag
        # 長尺フラグの出所を記録する（自動判定とユーザー設定の区別）。
        job.long_user.add(r)
        # 境界を並べ直したため、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        # プログラムから set_long を呼んだ場合も、表示中のチェック状態を合わせる。
        cells = getattr(self, "long_cells", [])
        if 0 <= r < len(cells):
            cb = cells[r].findChild(AmberCheck)
            if cb is not None and cb.isChecked() != flag:
                cb.blockSignals(True)
                cb.setChecked(flag)
                cb.blockSignals(False)
        self.invalidate_result()
        e = self.length.value() * 60
        p = self.period.value() * 60
        delta = e if flag else -e
        cuts = [(job.get_value(i, self.C_S), job.get_value(i, self.C_E))
                for i in range(job.N)]
        locked = {(i, c) for i in range(job.N)
                  for c in (self.C_S, self.C_E)
                  if boundary_is_locked(job, i, c)
                  or boundary_is_excluded(job, i, c)}
        new_cuts = recalc_cuts(cuts, job.D, r, delta, locked=locked,
                               manual=set(job.manual))
        self._apply_recalculated_cuts(job, new_cuts)
        applied = new_cuts[r][1] - cuts[r][1] if r < len(new_cuts) else 0.0
        # 検出の予測位置は、現在値を連鎖加算せず、設定値から独立に計算する。
        # 画面上の現在値は「既存候補」として別途評価するため、過去の
        # 検出誤差が長尺変更のたびに後続へ累積しない。
        predicted = build_cuts(job.D, job.N, e, p, self.skip.value(), job.long)
        # 変更した話の開始・終了が手動修正されている場合は、その修正量を
        # 後続の予測へ反映する。手動で確定した位置を基準にした相対配置を
        # 保つため。（手動でない検出値は、過去の誤差を累積させないため
        # 予測の基準にしない。）
        start_offset = 0.0
        if (r, self.C_S) in job.manual:
            start_offset = (job.vals.get((r, self.C_S), predicted[r][0])
                            - predicted[r][0])
        end_offset = None
        if (r, self.C_E) in job.manual:
            end_offset = (job.vals.get((r, self.C_E), predicted[r][1])
                          - predicted[r][1])

        def expected_at(i, idx):
            if i == r:
                if idx == 0 and (r, self.C_S) in job.manual:
                    return job.vals.get((r, self.C_S), predicted[r][0])
                if idx == 1 and end_offset is not None:
                    return job.vals.get((r, self.C_E), predicted[r][1])
                return predicted[i][idx] + start_offset
            offset = end_offset if end_offset is not None else start_offset
            return predicted[i][idx] + offset

        job.expected = {
            (i, c): expected_at(i, 0 if c == self.C_S else 1)
            for i in range(r, job.N) for c in (self.C_S, self.C_E)
        }
        job.snap_scope_start = None
        job.snap_scope_total = None
        self.snapped = False
        self.update_chip()
        label = job.episode_label(r)
        count = max(len(new_cuts) - r, 0)
        note = ""
        tail_over = bool(cuts) and cuts[-1][1] + applied > job.D + 0.05
        if applied < delta - 0.05 or tail_over:
            note = "（動画の終端に合わせて調整）"
        elif applied > delta + 0.05:
            note = "（開始位置に合わせて調整）"
        if flag:
            msg = f"{label} を長尺に設定し、{label}以降の{count}話を再計算しました{note}。"
        else:
            msg = f"{label} の長尺を解除し、{label}以降の{count}話を再計算しました{note}。"
        if self._schedule_long_reverify(job, r, e):
            self.set_status(msg + " 変更した話以降を再検証します…",
                            "検証待ち", "idle")
        else:
            self.set_status(msg + " 境界を補正してください。", "未補正", "idle")
        # 再検証待ちの間は「補正を中止」として取り消せることを表示へ反映する。
        self._update_lock()

    def _schedule_long_reverify(self, job, row, e):
        """長尺変更後、変更した話以降の境界をメディア解析で再検証する。

        自動補正が無効なときは何もせず、通常の「境界を補正」操作に任せる
        （job.expected に予測位置を残すので、手動補正でも安定した予測を使う）。
        連続して長尺を切り替えた場合は、最も早い変更行から1回だけ実行する。
        """
        if not self.autosnap.isChecked() or self._is_shutting_down:
            return False
        if not self._snap_request_valid(job):
            return False
        if self._long_reverify is not None and self._long_reverify[0] is job:
            row = min(row, self._long_reverify[1])
        self._long_reverify = (job, row, e)
        self._long_reverify_timer.start()
        return True

    def _on_long_reverify_timeout(self):
        """予約した長尺変更後の部分再検証を開始する。"""
        req = self._long_reverify
        self._long_reverify = None
        if req is None or self._is_shutting_down:
            return
        job, row, e = req
        if not self._snap_request_valid(job) or job.src is None:
            return
        started = self._request_snap_for_job(
            job, e, start_row=row, preserve_long=True)
        if not started:
            self.set_status(
                "長尺設定を再計算しました。現在の処理が終わったら境界を補正してください。",
                "未補正", "idle")

    def invalidate_result(self, job=None):
        """前回の分割結果を無効にする（設定・時刻・選択の変更時）。

        job を指定すると、表示中でないJobの結果も無効にできる
        （待機中の自動補正を開始するときに使う）。省略時は current_job。
        """
        if job is None:
            job = self.current_job
        on_screen = job is self.current_job
        # 完了話数・進捗もJob単位で無効化する（表示中の別Jobへは波及させない）。
        job.completed_count = 0
        job.progress = 0
        if on_screen:
            self.last_clean = False
            self.last_jobs = None
        job.last_jobs = []
        # 分割結果が変わったため、一括片付けの対象として扱わない。
        job.clean = False
        self._refresh_cleanup_state()
        if on_screen:
            if hasattr(self, "strip"):
                self.strip.clear_progress()
            if not self.running and not self.snapping:
                self.progress.hide()

    # ---------- theme ----------
    def _open_theme_menu(self):
        """配色テーマの選択メニューを開く。"""
        menu = self._build_theme_menu()
        menu.exec(self.theme_btn.mapToGlobal(
            QPoint(0, self.theme_btn.height() + 4)))

    def _build_theme_menu(self):
        menu = QMenu(self)
        menu.setObjectName("themeMenu")
        menu.setToolTipsVisible(True)
        first = True
        for mode, label in (("dark", "ダーク"), ("light", "ライト")):
            entries = [(key, t) for key, t in THEMES.items() if t["mode"] == mode]
            if not entries:
                continue
            if not first:
                menu.addSeparator()
            first = False
            header = menu.addAction(label)
            header.setEnabled(False)
            for key, theme in entries:
                current = key == self.theme_key
                text = f"✓ {theme['name']}" if current else theme["name"]
                act = menu.addAction(theme_icon(key, 16), text)
                act.setToolTip(f'{theme["desc"]}（{label}）')
                act.setData(key)
                act.triggered.connect(
                    lambda _checked=False, k=key: self.set_theme(k))
        return menu

    def set_theme(self, name, persist=True):
        """配色テーマを切り替え、QSS・パレット・描画済みの色を再適用する。"""
        key = apply_theme_palette(name)
        if key == self.theme_key and persist:
            return
        self.theme_key = key
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_qss())
            app.setPalette(build_palette())
        self.setWindowIcon(QIcon(brand_pixmap(64)))
        self.theme_btn.setIcon(theme_icon(key, 14))
        self.theme_btn.setToolTip(f"テーマ（配色）: {THEMES[key]['name']}")
        self._apply_theme_colors()
        if persist:
            save_theme_pref(key)

    def _apply_theme_colors(self):
        """生成時に固定された色・アイコン・テーブル文字色を更新する。"""
        self.file_name.set_color(theme.COL["bone"])
        self._refresh_status_color()
        self.snap_btn.setIcon(make_icon("snap", theme.COL["mute"]))
        self.job_list.refresh_theme()
        self.empty_page.card.refresh_theme()
        self._refresh_table_colors()
        # 自前描画のウィジェットを再描画する。
        for w in self.findChildren(QWidget):
            w.update()
        self.update()

    def _refresh_status_color(self):
        tone = self._status_tone
        self.status_text.set_color(
            theme.COL["red"] if tone == "alert"
            else (theme.COL["mute"] if tone == "idle" else theme.COL["dim"]))

    def _refresh_table_colors(self):
        """テーマ変更時に、テーブル内アイテムの文字色を引き直す。

        文字色の変更でも itemChanged が発火し、時刻編集として扱われて
        しまうため、更新中はテーブルのシグナルを止める。
        """
        self.table.blockSignals(True)
        try:
            for r in range(self.table.rowCount()):
                selected = r == self.selected_row
                colors = {
                    self.C_EP: "amber" if selected else "mute",
                    self.C_NAME: "bone" if selected else "dim",
                    self.C_S: "dim",
                    self.C_E: "dim",
                    self.C_LEN: "mute",
                }
                for c, token in colors.items():
                    item = self.table.item(r, c)
                    if item is not None:
                        item.setForeground(QBrush(qcol(token)))
        finally:
            self.table.blockSignals(False)

    # ---------- status / chip ----------
    def set_status(self, text, meta="", tone="ok"):
        self.status_text.setText(text)
        self.status_text.setToolTip(text)
        self._status_tone = tone
        self._refresh_status_color()
        self.status_meta.setText(meta or "")
        self.status_meta.setVisible(bool(meta))
        self.status_dot.set_tone(tone)

    def update_chip(self):
        if not self.current_job.src:
            self.chip.hide()
            return
        self.chip.show()
        # 長尺変更後の部分再検証では、実際に解析した境界数を分母にする。
        total = self.current_job.snap_scope_total
        if total is None:
            total = self.table.rowCount() * 2
        total = max(total, 0)
        active_here = self._op_targets_current()
        if self.running and active_here:
            n = len(self.job_rows)
            self.chip.set_state(f"分割中 {min(self.job_index, n)}/{n}", "ok")
        elif self.logo_scanning and active_here:
            self.chip.set_state(
                f"ロゴ検出中 {self.current_job.progress}%", "ok")
        elif self.snapping and active_here:
            if self._snap_scope_kind == "reverify":
                self.chip.set_state(
                    f"再検証中 {self.current_job.progress}%", "ok")
            else:
                self.chip.set_state(
                    f"境界補正中 {self.current_job.progress}%", "ok")
        elif self.current_job.status == "snap_pending":
            if self._auto_logo_needed(self.current_job):
                self.chip.set_state("ロゴ検出待ち", "idle")
            else:
                self.chip.set_state("補正待ち", "idle")
        elif self.completed_count:
            self.chip.set_state(f"完了 {self.completed_count}話", "ok")
        elif self.snapped:
            tone = "ok" if total and self.snap_hit >= total else "idle"
            self.chip.set_state(f"補正済み {self.snap_hit}/{total}", tone)
        else:
            self.chip.set_state("境界 未補正", "idle")

    def _set_progress_visible(self, on):
        self.progress.setVisible(on)

    def _sync_snap_button(self, cancel_mode):
        """「境界を自動で補正」ボタンの表示を、中止/開始に合わせる。

        表示中のJobの補正が実行中・待機中のときは、新たな補正の開始では
        なく中止の操作であることを明示する（Escapeでも中止できる）。
        """
        if cancel_mode:
            self.snap_btn.setText("補正を中止")
            self.snap_btn.setToolTip(
                "実行中・待機中の境界補正を中止します（Escape）")
            self.snap_btn.setAccessibleName("境界補正を中止")
            self.snap_btn.setAccessibleDescription(
                "実行中または待機中の境界補正を中止します。"
                "確定済みの境界位置は保持されます")
            return
        rng = getattr(self.current_job, "scan_range", None)
        if rng is not None:
            lo, hi = rng
            self.snap_btn.setText("指定範囲を自動で補正")
            self.snap_btn.setToolTip(
                f"検出範囲 {self._fmt_range_edit(lo)}–"
                f"{self._fmt_range_edit(hi)} の既存境界だけを補正します"
                "（Ctrl+R）。範囲外の境界は変更しません。")
        else:
            self.snap_btn.setText("境界を自動で補正")
            self.snap_btn.setToolTip(
                "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
                "探します（Ctrl+R）")
        self.snap_btn.setAccessibleName("境界を自動で補正")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
            "自動的に検出します"
            + ("（指定範囲内の境界のみ）" if rng is not None else ""))

    def _update_lock(self):
        any_busy = (self.running or self.snapping or self.logo_scanning
                    or self._cleanup_running or bool(self._snap_queue)
                    or bool(self._logo_queue))
        # 片付け済みのJobは元動画が無いため、編集・再分割・再補正を禁止する。
        cleaned = self.current_job.cleanup_state == "done"
        # 編集をロックするのは、表示中のJob自身が処理されている場合だけ。
        # 別Jobの処理中でも、表示中のJobの境界値は編集できる。
        # 一括片付け中はJobの状態を変えないよう全編集をロックする。
        lock = cleaned or (any_busy and (self._op_targets_current() or self._cleanup_running))
        for w in (self.period, self.length, self.skip, self.preview_spin,
                  self.noover, self.autosnap, self.reset_link):
            w.setEnabled(not lock)
        # 検出範囲はSnapper/Workerの実行中（別Jobの処理中も含む）に
        # 変更しない。範囲の有効/無効はチェック状態に従う。
        range_busy = (any_busy or self._cleanup_running or cleaned)
        self.range_check.setEnabled(not range_busy)
        range_active = self.range_check.isChecked() and not range_busy
        for w in (self.range_start_edit, self.range_end_edit,
                  self.range_clear_btn):
            w.setEnabled(range_active)
        # ファイル差し替え＝新しいJobの追加。分割中（Worker）と一括片付け中は
        # 受け付けないが、境界補正中は別Jobを追加できるよう許可する。
        self.replace_btn.setEnabled(not self.running and not self._cleanup_running)
        # Snapper/Workerは同時に1つだけ実行できる。表示中のJobの補正が
        # 実行中・待機中なら、同じボタンを「補正を中止」として使える。
        own_correction = self._job_correction_pending(self.current_job)
        self._sync_snap_button(cancel_mode=own_correction)
        self.snap_btn.setEnabled(
            not cleaned and (own_correction
                             or (not any_busy and bool(self.current_job.src))))
        # AT-Xロゴ検出は独立した処理。他の処理中と片付け済みは開始しない。
        self.logo_btn.setEnabled(not any_busy and bool(self.current_job.src)
                                 and not cleaned)
        self.align_ends_btn.setEnabled(
            bool(self.current_job.src) and not lock and not cleaned)
        # Phase 2: 要確認の話がある場合だけ再検証を開始できる。結果が
        # ステージされている場合は「確認」ボタンを有効にする。
        review_rows = self._review_rows(self.current_job)
        plan = getattr(self.current_job, "reverify_plan", None)
        self.reverify_btn.setVisible(bool(review_rows) and not cleaned)
        self.reverify_btn.setEnabled(
            not any_busy and bool(self.current_job.src)
            and not cleaned and bool(review_rows))
        self.reverify_btn.setProperty("attention", bool(review_rows))
        repolish(self.reverify_btn)
        self.reverify_result_btn.setVisible(plan is not None and not cleaned)
        self.reverify_result_btn.setEnabled(
            plan is not None and not any_busy and not cleaned)
        self.open_btn.setEnabled(not self.running and not self._cleanup_running
                                 and self.current_job.src is not None)
        if self.running and lock:
            self.split_btn.setProperty("role", "danger")
            self.split_btn.setText("中止")
            self.split_btn.setEnabled(True)
        elif cleaned:
            self.split_btn.setProperty("role", "primary")
            self.split_btn.setText("片付け済み")
            self.split_btn.setEnabled(False)
        else:
            self.split_btn.setProperty("role", "primary")
            n = sum(1 for x in self.current_job.checked if x)
            if own_correction and not self.running:
                # 補正の完了を待たず、補正を中止して分割できる。
                self.split_btn.setText(
                    f"補正を中止して{n}話を分割" if n else "話を選んでください")
                self.split_btn.setToolTip(
                    "実行中・待機中の境界補正を中止して、選択した話を分割します")
                self.split_btn.setAccessibleName("補正を中止して分割")
                self.split_btn.setAccessibleDescription(
                    "実行中または待機中の境界補正を中止し、チェックした話を"
                    "分割して書き出します")
                self.split_btn.setEnabled(n > 0 and not self._cleanup_running)
            else:
                self.split_btn.setText(
                    f"選択した{n}話を分割" if n else "話を選んでください")
                self.split_btn.setToolTip("チェックした話だけを書き出します（Ctrl+S）")
                self.split_btn.setAccessibleName("選択した話を分割")
                self.split_btn.setAccessibleDescription(
                    "チェックした話だけを分割して書き出します")
                self.split_btn.setEnabled(n > 0 and not any_busy)
        repolish(self.split_btn)
        self.snap_btn.setProperty(
            "attention", (not any_busy and not own_correction
                          and bool(self.current_job.src)
                          and not self.snapped and not cleaned))
        repolish(self.snap_btn)
        # table interactions
        self.table.setEditTriggers(
            QAbstractItemView.NoEditTriggers if lock else
            (QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed))
        self.header.set_interactive(not lock)
        # 境界マーカーのドラッグ・固定操作も、表示中Jobの処理中は止める。
        if hasattr(self, "strip"):
            self.strip.set_editable(not lock)
        for cells, name in ((getattr(self, "check_cells", []), "check"),
                            (getattr(self, "long_cells", []), "long")):
            for cell in cells:
                cb = cell.findChild(AmberCheck)
                if cb:
                    cb.setEnabled(not lock)
        # 一括片付けボタンは、表示中のJobではなくJobManager全体の状態で決める。
        self._refresh_cleanup_state()
        if any_busy and lock:
            self.progress.show()
        elif self.completed_count and not any_busy:
            self.progress.setValue(100)
            self.progress.show()
        else:
            self.progress.hide()

    # ---------- snap ----------
    # ---------- local reverify (Phase 2) ----------
    def _review_rows(self, job):
        """異常判定で「要確認」になった話の行indexを返す。"""
        report = getattr(job, "anomaly_report", None)
        if report is None:
            return ()
        try:
            return tuple(int(ep.row) for ep in report.reviews())
        except Exception:  # noqa: BLE001 - 表示用情報の不備で操作を止めない
            return ()

    def _invalidate_reverify_plan(self, job=None):
        """境界・設定が変わったとき、適用前の再検証プランを破棄する。

        プラン適用時の fingerprint でも古いプランは拒否するが、画面に
        古い結果を残さないよう、変更時点で明示的に破棄する。
        """
        job = job or self.current_job
        if getattr(job, "reverify_plan", None) is None:
            return
        job.reverify_plan = None
        if job is self.current_job:
            self._update_lock()
            self.update_chip()

    def _open_reverify_menu(self):
        """要確認の話を選び、局所再検証を開始するメニューを開く。"""
        job = self.current_job
        rows = self._review_rows(job)
        if not rows:
            self.set_status("再検証できる要確認の話がありません", "", "idle")
            return
        if self._snap_busy() or self.running or self._cleanup_running:
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return
        report = getattr(job, "anomaly_report", None)
        episodes = {}
        try:
            episodes = {int(ep.row): ep for ep in report.episodes}
        except Exception:  # noqa: BLE001
            episodes = {}
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for row in rows:
            ep = episodes.get(row)
            label = ep.label if ep is not None else job.episode_label(row)
            reason = (ep.primary_reason() if ep is not None else "") or "要確認"
            act = menu.addAction(f"{label} を再検証（{reason}）")
            act.setToolTip(
                f"{label}: {reason}\n"
                "この話の開始・終了だけを再検証します。"
                "前後で要確認の話がある場合は、1つの区間として一緒に評価します。")
            act.triggered.connect(
                lambda _checked=False, r=row: self.start_reverify(r))
        menu.exec(self.reverify_btn.mapToGlobal(
            QPoint(0, self.reverify_btn.height() + 4)))

    def start_reverify(self, row):
        """指定した要確認エピソードの局所再検証を開始する。"""
        job = self.current_job
        if (not job.src or job.cleanup_state == "done"
                or not self._snap_request_valid(job)):
            self.set_status("再検証できるジョブではありません", "", "idle")
            return False
        if self._logo_busy():
            self.set_status("AT-Xロゴ検出中は再検証できません", "検出中", "idle")
            return False
        if any(j is job for j, _e in self._logo_queue):
            self.set_status(
                "読み込み後の自動処理を待っています", "待機中", "idle")
            return False
        if self.running or self._cleanup_running:
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return False
        if int(row) not in self._review_rows(job):
            self.set_status(
                "要確認と判定された話だけを再検証できます", "", "idle")
            return False
        target_rows = reverify_target_rows(job, (row,))
        keys = reverify_keys_for_rows(job, target_rows)
        if not keys:
            self.set_status("再検証できる境界がありません", "", "idle")
            return False
        e = self.length.value() * 60.0
        if self._snap_busy():
            # 既存の補正と同じ待機キューに積む。実行中の補正が終わると
            # _start_next_queued_snap() がこのJobの再検証を開始する。
            if self._enqueue_snap(
                    job, e, keys=keys, scope_kind="reverify",
                    reverify_rows=(row,)):
                self.set_status(
                    "現在の補正が終わると、この区間を再検証します",
                    "再検証待ち", "idle")
                self._update_lock()
                return True
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return False
        self._start_snap(job, e, keys=keys, scope_kind="reverify",
                         reverify_rows=(row,))
        return True

    def _clear_reverify_run_state(self):
        """局所再検証の実行時状態を初期化する（Jobのデータは触らない）。"""
        self._reverify_job = None
        self._reverify_rows = ()
        self._reverify_prev_status = None
        self._reverify_prev_done = set()
        self._reverify_prev_active = None
        self._reverify_prev_report = []
        self._reverify_prev_progress = 0
        self._reverify_prev_scope_start = None
        self._reverify_prev_scope_total = None
        self._snap_scope_kind = "full"

    def _restore_reverify_job_state(self, job):
        """再検証開始前の補正状態へ戻す（境界値・snapped・snap_hitは不変）。"""
        job.snap_done = set(self._reverify_prev_done)
        job.snap_active = self._reverify_prev_active
        job.snap_report = list(self._reverify_prev_report)
        job.progress = self._reverify_prev_progress
        job.snap_scope_start = self._reverify_prev_scope_start
        job.snap_scope_total = self._reverify_prev_scope_total
        status = self._reverify_prev_status
        if status in (None, "snapping", "reverify", "snap_pending"):
            status = ("completed" if job.clean
                      else ("loaded" if job.src else "empty"))
        job.status = status

    def _finish_reverify_result(self, job, snapper, e, p, skip):
        """Snapperの候補収集結果から適用前プランを作る。"""
        cancelled = bool(getattr(snapper, "cancelled_sent", False)
                         or getattr(snapper, "_cancelled", False))
        rows = self._reverify_rows
        self._restore_reverify_job_state(job)
        self._clear_reverify_run_state()
        job.reverify_plan = None
        if cancelled:
            message = "再検証を中止しました。現在の境界を維持します"
            self._finish_reverify_notify(job, message, "idle")
            return
        try:
            plan = build_reverify_plan(
                job, getattr(snapper, "decisions", None), rows,
                e=e, p=p, skip=skip,
                profile=getattr(snapper, "profile", None))
        except Exception as ex:  # noqa: BLE001 - 失敗時は元の境界を維持
            self._finish_reverify_notify(
                job, f"再検証に失敗しました。現在の境界を維持します"
                     f"（{type(ex).__name__}: {ex}）", "alert")
            return
        job.reverify_plan = plan
        if plan.error:
            self._finish_reverify_notify(
                job, f"再検証できませんでした。現在の境界を維持します"
                     f"（{plan.error}）", "alert")
        elif plan.has_changes:
            count = len(plan.changed_keys) + len(plan.long_changes)
            self._finish_reverify_notify(
                job,
                f"再検証が完了しました。現在の境界と比較して、"
                f"{count}箇所の変更を確認できます（まだ適用していません）",
                "ok")
        else:
            self._finish_reverify_notify(
                job, "再検証しましたが、現在の境界を維持します", "idle")

    def _finish_reverify_notify(self, job, message, tone):
        """再検証終了後の画面・タブ・ロックを更新する。"""
        on_screen = job is self.current_job
        if on_screen:
            self.progress.hide()
            self.set_status(message, "", tone)
            self.refresh_strip()
            self.update_chip()
            self._sync_job_tab()
            self._update_lock()
        else:
            self.job_list.update_status(job, job.status)
            self._update_lock()
        self._start_next_queued_snap()

    def _handle_reverify_failure(self, job, message):
        """局所再検証の失敗時、元の補正状態を維持してロックを解除する。"""
        self._restore_reverify_job_state(job)
        self._clear_reverify_run_state()
        job.reverify_plan = None
        self._finish_reverify_notify(
            job, f"再検証に失敗しました。現在の境界を維持します: {message}",
            "alert")

    def _show_reverify_plan_dialog(self):
        """適用前の再検証プランを確認するダイアログを開く。"""
        job = self.current_job
        plan = getattr(job, "reverify_plan", None)
        if plan is None:
            self.set_status("確認できる再検証結果がありません", "", "idle")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("局所再検証の結果")
        dlg.setModal(True)
        dlg.resize(820, 600)
        dlg.setAccessibleName("局所再検証の結果")
        dlg.setAccessibleDescription(
            "現在の境界と再検証で見つかった候補を比較し、適用するか選びます")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)
        title = QLabel("局所再検証の結果")
        title.setObjectName("dlgTitle")
        lay.addWidget(title)
        body = QLabel(
            "現在の境界と、収集し直した候補を比較しました。"
            "「適用」を押すまで、Jobの境界・長尺・補正状態は変更しません。")
        body.setObjectName("dlgBody")
        body.setWordWrap(True)
        lay.addWidget(body)
        box = QTextEdit()
        box.setReadOnly(True)
        box.setObjectName("dlgList")
        box.setFrameShape(QFrame.NoFrame)
        box.setFont(mono_font(10.5))
        box.setPlainText(format_reverify_plan(plan))
        lay.addWidget(box, 1)
        row = QHBoxLayout()
        row.setSpacing(9)
        row.addStretch(1)
        discard_btn = QPushButton("破棄")
        discard_btn.setObjectName("dlgCancel")
        discard_btn.setFixedHeight(34)
        discard_btn.setToolTip("この候補を捨て、現在の境界を維持します")
        keep_btn = QPushButton("閉じる")
        keep_btn.setObjectName("dlgCancel")
        keep_btn.setFixedHeight(34)
        keep_btn.setToolTip("確認だけして閉じます（結果は保持されます）")
        apply_btn = QPushButton("適用")
        apply_btn.setObjectName("reverifyApplyBtn")
        apply_btn.setFixedHeight(34)
        apply_btn.setEnabled(bool(plan.has_changes and not plan.error))
        apply_btn.setDefault(True)
        row.addWidget(discard_btn)
        row.addWidget(keep_btn)
        row.addWidget(apply_btn)
        lay.addLayout(row)
        dlg._discard_requested = False

        def _discard():
            dlg._discard_requested = True
            dlg.reject()

        discard_btn.clicked.connect(_discard)
        keep_btn.clicked.connect(dlg.reject)
        apply_btn.clicked.connect(dlg.accept)
        if dlg.exec() == QDialog.Accepted:
            self.apply_reverify_plan(job)
        elif dlg._discard_requested:
            self.discard_reverify_plan(job)

    def apply_reverify_plan(self, job=None):
        """確認済みの再検証プランをJob・CueTable・FilmStripへ適用する。"""
        job = job or self.current_job
        plan = getattr(job, "reverify_plan", None)
        if plan is None:
            return False
        if (self._is_shutting_down or self._cleanup_running
                or self._snap_busy() or self.running):
            self.set_status("処理中は再検証結果を適用できません", "処理中", "idle")
            return False
        if job.cleanup_state == "done" or not self._snap_request_valid(job):
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status(
                "片付け済み、または登録されていないJobには適用できません",
                "", "idle")
            return False
        if plan.error or not plan.has_changes:
            self.discard_reverify_plan(job)
            return False
        fingerprint = _reverify_fingerprint(
            job, plan.keys, e=plan.e, p=plan.p, skip=plan.skip)
        if fingerprint != plan.fingerprint:
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status(
                "再検証の後に境界または設定が変わったため、結果を破棄しました。"
                "もう一度再検証してください", "", "idle")
            return False

        proposed = dict(plan.proposed)

        changed_keys = []
        for key, pos in proposed.items():
            old = job.vals.get(key)
            if old is None or abs(float(pos) - float(old)) <= 1e-6:
                continue
            if boundary_is_locked(job, key[0], key[1]) or key in job.manual:
                continue
            if key in (getattr(job, "excluded", None) or ()):
                # 自動検出の対象外にした境界は、適用時にも動かさない。
                continue
            job.vals[key] = min(max(float(pos), 0.0), job.D)
            job.manual.add(key)
            changed_keys.append(key)
            job.snap_candidates[key] = merge_candidate_lists(
                job.snap_candidates.get(key, ()),
                [BoundaryCandidate(pos=job.vals[key], chosen=True)])
        # プラン作成後に隣接境界が変わっていた場合などでも、適用後の
        # 順序を保証する。直した隣接境界も変更として画面へ反映する。
        repaired = self._enforce_job_boundary_order(job, sync_ui=False)
        for key in repaired:
            if key not in changed_keys:
                changed_keys.append(key)
            else:
                job.snap_candidates[key] = merge_candidate_lists(
                    job.snap_candidates.get(key, ()),
                    [BoundaryCandidate(pos=job.vals[key], chosen=True)])
        long_changed = []
        for r, flag in plan.long_changes.items():
            if 0 <= r < len(job.long) and bool(job.long[r]) != bool(flag):
                job.long[r] = bool(flag)
                job.long_user.add(r)
                long_changed.append(r)
        if not changed_keys and not long_changed:
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status("適用できる変更がありませんでした", "", "idle")
            return False
        job.reverify_plan = None
        # 適用で境界が変わったため、前回の異常判定・予測位置・分割結果は古い。
        job.anomaly_report = None
        job.expected.clear()
        self.invalidate_result(job)
        job.status = "loaded" if job.src else "empty"
        on_screen = job is self.current_job
        if on_screen:
            self._apply_reverify_ui(job, changed_keys, long_changed)
            self.set_status(
                f"再検証の結果を適用しました（{len(changed_keys)}箇所の境界"
                f"{'・' + str(len(long_changed)) + '話の長尺設定' if long_changed else ''}）。"
                "もう一度分割してください", "", "ok")
            self._sync_job_tab()
        else:
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self.update_chip()
        return True

    def _apply_reverify_ui(self, job, changed_keys, long_changed):
        """適用した境界・長尺をCueTableとFilmStripへ同期する。"""
        self.table.blockSignals(True)
        try:
            for r, c in changed_keys:
                if not (0 <= r < self.table.rowCount()):
                    continue
                it = self.table.item(r, c)
                if it is not None:
                    it.setText(fmt(job.vals[(r, c)]))
            for r in long_changed:
                if 0 <= r < len(getattr(self, "long_cells", [])):
                    cb = self.long_cells[r].findChild(AmberCheck)
                    if cb is not None:
                        cb.blockSignals(True)
                        cb.setChecked(bool(job.long[r]))
                        cb.blockSignals(False)
        finally:
            self.table.blockSignals(False)
        for r in sorted({r for r, _c in changed_keys} | set(long_changed)):
            self.update_len(r)
        self.refresh_strip()
        self.update_specs()
        self._update_sel_info()

    def discard_reverify_plan(self, job=None):
        """適用前の再検証プランを破棄し、現在の境界を維持する。"""
        job = job or self.current_job
        had_plan = getattr(job, "reverify_plan", None) is not None
        job.reverify_plan = None
        if had_plan and job is self.current_job:
            self.set_status(
                "再検証結果を破棄しました。現在の境界を維持します", "", "idle")
        self._update_lock()
        self.update_chip()
        return had_plan

    def _snap_busy(self):
        """Snapperが実行中、または自動補正の待機要求があるか。"""
        return (self.snapping or bool(self._snap_queue)
                or (self.snapper is not None and self.snapper.isRunning()))

    def _job_correction_pending(self, job):
        """指定Jobを対象とする補正が実行中・待機中か。

        ロゴ検出（自動補正の前段）とSnapperの待機要求を含む。ほかのJobの
        補正は対象にしない。
        """
        if job is None:
            return False
        if self.snapping and self._snap_job is job:
            return True
        if self.logo_scanning and self._logo_job is job:
            return True
        if any(req.job is job for req in self._snap_queue):
            return True
        if (self._long_reverify is not None
                and self._long_reverify[0] is job
                and self._long_reverify_timer.isActive()):
            # 長尺変更後の部分再検証がタイマー待ちになっている。
            return True
        return any(j is job for j, _e in self._logo_queue)

    def _other_processing_busy(self, job):
        """表示中のJob以外を対象とする処理が残っているか。

        Snapper/Worker/ロゴ検出は同時に1つだけ実行する。表示中のJob自身の
        補正は中止して分割へ置き換えられるため、ここでは数えない。
        待機中の要求も、ほかのJobのものは処理順を守るため対象に含める。
        """
        if self.running and self._work_job is not job:
            return True
        if self._cleanup_running:
            return True
        if self.snapping and self._snap_job is not job:
            return True
        if self.logo_scanning and self._logo_job is not job:
            return True
        if (self.snapper is not None and self.snapper.isRunning()
                and not self.snapping):
            # 結果通知直後でスレッドの終了を待っている状態。対象Jobを
            # 特定できないため、処理が終わるまで分割は開始しない。
            return True
        if any(req.job is not job for req in self._snap_queue):
            return True
        return any(j is not job for j, _e in self._logo_queue)

    def _cancel_correction_for_job(self, job, *, for_split=False):
        """指定Jobの補正（ロゴ検出・Snapper）を実行中・待機中とも中止する。

        待機中の要求は即座に取り除き、実行中の処理は協調的停止を要求する。
        自動ロゴ検出を中止した場合は、その後に予定されている自動Snapperも
        開始しない（補正全体を中止する）。ほかのJobの処理には触れない。

        Args:
            job: 中止する補正の対象Job。
            for_split: 補正を止めたあと分割を開始する意思があるか
                （画面の案内文だけが変わる）。

        Returns:
            中止した（または停止を要求した）場合はTrue。
        """
        if job is None:
            return False
        cancelled = False
        queued_logo = any(j is job for j, _e in self._logo_queue)
        if queued_logo:
            self._remove_queued_auto_logo(job)
            cancelled = True
        if self._queue_contains(job):
            self._remove_queued_snap(job)
            cancelled = True
        if (self._long_reverify is not None
                and self._long_reverify[0] is job):
            # 長尺変更後の部分再検証も、実行前なら予約を取り消す。
            self._long_reverify = None
            self._long_reverify_timer.stop()
            cancelled = True
        snap_active = self.snapping and self._snap_job is job
        logo_active = self.logo_scanning and self._logo_job is job
        if logo_active:
            if self._logo_auto:
                # ロゴ検出だけ止めると、終了時に自動Snapperが始まって
                # しまうため、後続の自動補正も抑止する。
                self._logo_skip_auto_snap_job = job
            if self.logo_thread is not None:
                self.logo_thread.requestInterruption()
            cancelled = True
        if snap_active:
            if self.snapper is not None:
                self.snapper.requestCancel()
            cancelled = True
        if snap_active:
            text = ("境界の補正を中止しています。中止後に分割します…"
                    if for_split else "境界の補正を中止しています…")
        elif logo_active:
            text = ("AT-Xロゴ検出を中止しています。中止後に分割します…"
                    if for_split else "AT-Xロゴ検出を中止しています…")
        elif cancelled:
            text = ("自動補正を中止しました。分割を開始します"
                    if for_split else "自動補正を中止しました")
        else:
            return False
        if job is self.current_job:
            self.set_status(
                text, "中止中" if (snap_active or logo_active) else "", "ok")
            self._update_lock()
            self.update_chip()
            self._sync_job_tab()
        else:
            self.job_list.update_status(job, job.status)
            self._update_lock()
        return True

    def _try_start_deferred_split(self):
        """補正の中止後に予約された分割を、処理が空いた時点で開始する。"""
        job = self._split_after_cancel_job
        if job is None:
            return False
        if self._is_shutting_down:
            self._split_after_cancel_job = None
            return False
        if (self.running or self.snapping or self._logo_busy()
                or self._cleanup_running
                or (self.snapper is not None and self.snapper.isRunning())):
            return False
        self._split_after_cancel_job = None
        if (job is not self.current_job or job.src is None
                or job.cleanup_state == "done"):
            return False
        return self._start_split(job)

    def _snap_request_valid(self, job):
        """Jobが補正対象として有効か（登録済み・srcあり・未片付け）。"""
        if job is None or job.src is None:
            return False
        if job.cleanup_state == "done":
            return False
        return self.job_manager.get_id(job) is not None

    def _queue_contains(self, job):
        """同じJobインスタンスが待機キューにあるか（同一性で判定）。"""
        return any(req.job is job for req in self._snap_queue)

    def _remove_queued_snap(self, job):
        """指定Jobの待機要求をキューから取り除く。

        Jobの削除・リセット時に呼び、実行されない要求を残さない。
        """
        if not self._queue_contains(job):
            return
        self._snap_queue = [req for req in self._snap_queue if req.job is not job]
        if job.status == "snap_pending":
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)

    def _enqueue_snap(self, job, e, start_row=None, preserve_long=False,
                      keys=None, scope_kind="full", reverify_rows=()):
        """補正待ちのJobを待機キューへ追加する（二重登録しない）。

        既に同じJobの要求がある場合は、対象範囲と長尺設定の扱いを
        統合する（全話補正が優先、長尺設定の保持は一度でも要求されたら維持）。
        局所再検証は対象キーを和集合でまとめる。全話補正が既にある場合は
        そちらを優先し、再検証は追加しない。
        """
        if job is self._snap_job:
            return False
        if self._queue_contains(job):
            for req in self._snap_queue:
                if req.job is job:
                    if req.scope_kind == "reverify" and scope_kind == "reverify":
                        req.keys = tuple(sorted(
                            set(req.keys or ()) | set(keys or ())))
                        req.reverify_rows = tuple(sorted(
                            set(req.reverify_rows or ())
                            | set(reverify_rows or ())))
                        req.preserve_long = req.preserve_long or preserve_long
                        return True
                    if scope_kind == "reverify":
                        # 既存の全話・末尾補正の方が広い範囲を対象にする。
                        return False
                    # 新しい全話・末尾補正が、待機中の再検証を置き換える。
                    req.preserve_long = req.preserve_long or preserve_long
                    req.scope_kind = "full" if start_row is None else "tail"
                    req.start_row = start_row
                    req.keys = None
                    req.reverify_rows = ()
                    return True
            return False
        if not self._snap_request_valid(job):
            return False
        self._snap_queue.append(
            SnapRequest(job, e, start_row=start_row,
                        preserve_long=preserve_long, keys=keys,
                        scope_kind=scope_kind,
                        reverify_rows=tuple(reverify_rows or ())))
        job.status = "snap_pending"
        self.job_list.update_status(job, job.status)
        return True

    def _request_snap_for_job(self, job, e, start_row=None, preserve_long=False,
                              *, keys=None, scope_kind="full",
                              reverify_rows=()):
        """対象Jobを明示して境界補正を要求する。

        Snapperは同時に1つだけ実行する。ほかの補正が実行中なら待機
        キューへ積み、終了時に `_start_next_queued_snap()` が開始する。
        start_row を指定すると、その話以降だけを再検証する。
        """
        if self._is_shutting_down or not self._snap_request_valid(job):
            return False
        if job is self._snap_job:
            return False
        if self._logo_busy():
            # ロゴ検出の完了後に、待機キューから自動補正を開始する。
            return self._enqueue_snap(
                job, e, start_row, preserve_long, keys=keys,
                scope_kind=scope_kind, reverify_rows=reverify_rows)
        if self._snap_busy():
            queued = self._enqueue_snap(
                job, e, start_row, preserve_long, keys=keys,
                scope_kind=scope_kind, reverify_rows=reverify_rows)
            # 実行中ではなく待機要求だけが残っている状態なら、順番に開始する。
            if queued and not self.snapping and not (
                    self.snapper is not None and self.snapper.isRunning()):
                self._start_next_queued_snap()
            return queued
        self._start_snap(job, e, start_row=start_row,
                         preserve_long=preserve_long)
        return True

    def _start_next_queued_snap(self):
        """待機キューから次の有効なJobを1件だけ開始する。

        削除済み・空・片付け済みのJobはキューから捨てる（実行しない）。
        """
        if self._is_shutting_down:
            self._clear_snap_queue()
            self._update_lock()
            return False
        if self.snapping or self.running or self._logo_busy() or (
                self.snapper is not None and self.snapper.isRunning()):
            return False
        # 「補正を中止して分割」が予約されていれば、待機中の補正より先に
        # 分割を開始する（ユーザーの明示操作を優先する）。
        if self._try_start_deferred_split():
            return True
        while self._snap_queue:
            req = self._snap_queue.pop(0)
            if not self._snap_request_valid(req.job):
                if req.job.status == "snap_pending":
                    req.job.status = "loaded" if req.job.src else "empty"
                    self.job_list.update_status(req.job, req.job.status)
                continue
            self._start_snap(req.job, req.e, start_row=req.start_row,
                             preserve_long=req.preserve_long,
                             keys=req.keys, scope_kind=req.scope_kind,
                             reverify_rows=req.reverify_rows)
            return True
        # Snapperの待機が無くなったら、読み込み後の自動ロゴ検出を進める。
        if self._start_next_auto_logo():
            return True
        # 無効な要求を捨てた結果キューが空になった場合は、操作ロックを戻す。
        self._update_lock()
        return False

    def _clear_snap_queue(self):
        """待機中の要求をすべて破棄する（終了処理用）。"""
        while self._snap_queue:
            req = self._snap_queue.pop(0)
            if req.job.status == "snap_pending":
                req.job.status = "loaded" if req.job.src else "empty"
                self.job_list.update_status(req.job, req.job.status)

    def _on_snapper_finished(self):
        """Snapperスレッド終了後に、待機中の補正を開始する。

        通常は result シグナルの `on_snapped()` が状態を解除する。結果も
        失敗も通知されずにスレッドだけ終了した場合（予期しない例外など）に
        も、GUIが「補正中」のまま固まらないよう失敗として解除する。
        """
        snapper = self.sender()
        if (snapper is self.snapper and self.snapping
                and self._snap_job is not None
                and not getattr(snapper, "result_sent", False)
                and not getattr(snapper, "failed_sent", False)):
            self._handle_snap_failure(
                snapper, "Snapperが結果を返さずに終了しました")
            self._maybe_schedule_thumbnail_probes(self.current_job)
            return
        self._start_next_queued_snap()
        # 補正が終わってアイドルになったら、ロゴが見つからなかった境界の
        # サムネイル周辺を追加調査する（最大数件、通常の補正を妨げない）。
        self._maybe_schedule_thumbnail_probes(self.current_job)

    def on_snap_failed(self, message):
        """Snapperの失敗通知を受け、GUI状態を解除する。"""
        self._handle_snap_failure(self.sender(), message)

    def _handle_snap_failure(self, snapper, message):
        """Snapperの失敗で「補正中」の状態とロックを解除する。

        Args:
            snapper: 失敗を通知したSnapper。開始前の失敗はNone。
            message: 画面に出す失敗理由。
        """
        if snapper is not None and snapper is not self.snapper:
            # 古いSnapperからの遅延通知。現在の補正状態には触れない。
            return
        job = self._snap_job
        if not self.snapping or job is None:
            return
        if self._snap_scope_kind == "reverify":
            # 局所再検証の失敗。境界・snapped・snap_hit・補正状態は
            # 開始前のまま維持し、実行状態だけを解除する。
            self._flush_snap_ui()
            self.snapping = False
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self._snap_start_row = None
            self._snap_preserve_long = False
            self._snap_scope_label = None
            self._snap_range = None
            self._snap_range_keys = set()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self._handle_reverify_failure(job, message)
            return
        # 失敗しても、そこまでに得られた診断情報は調査用に残す。
        if snapper is not None and hasattr(snapper, "decisions"):
            job.snap_report = list(snapper.decisions)
        self._flush_snap_ui()
        self.snapping = False
        self._snap_job = None
        self._snap_e = 0.0
        self._snap_p = 0.0
        self._snap_skip = 0.0
        self._snap_start_row = None
        self._snap_preserve_long = False
        self._snap_scope_label = None
        self._snap_range = None
        self._snap_range_keys = set()
        self.strip.stop_scan()
        self.strip.clear_snap_state()
        job.snap_active = None
        job.snap_done = set()
        job.snapped = False
        job.snap_hit = 0
        job.snap_scope_start = None
        job.snap_scope_total = None
        job.progress = 0
        job.status = "loaded" if job.src else "empty"
        on_screen = job is self.current_job
        if on_screen:
            self.progress.hide()
            self.set_status(f"境界の検出に失敗しました: {message}", "", "alert")
            self.update_chip()
            self._sync_job_tab()
            # 失敗しても、確定済みの境界に対するサムネイル取得は再開する。
            self.refresh_strip()
        else:
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self._start_next_queued_snap()

    def _start_snap(self, job, e, *, start_row=None, preserve_long=False,
                    keys=None, scope_kind="full", reverify_rows=(),
                    scan_range=None):
        """対象Jobを明示してSnapperを1件開始する。

        start_row を指定すると、その話の開始位置は変更せず、終了位置
        以降だけを再検証する（長尺変更後の部分再検証）。
        ただし scan_range を指定した場合は範囲スキャンを優先し、start_row
        と長尺の自動判定は使わない（範囲外の結果を変えないため）。

        scope_kind="reverify" では、対象境界の候補だけを収集する
        モードでSnapperを動かす。Jobの vals / snapped / snap_hit は
        開始時点から変更せず、完了後に適用前プランを作る。
        """
        # 同じJobが待機中なら要求を取り消してから開始する（二重実行防止）。
        self._remove_queued_snap(job)
        # 追加調査より境界補正を優先する。実行中の調査は協調的に中断し、
        # 結果は現在の補正へ混ぜない（候補は次回以降に使える）。
        self._abort_thumbnail_probes()
        self._clear_reverify_run_state()
        if scan_range is not None and scope_kind != "reverify":
            scan_range = normalize_scan_range(scan_range, job.D)
            if scan_range is None:
                self.set_status(
                    "検出範囲の指定が正しくありません（開始＜終了）", "", "alert")
                return
            # 範囲スキャンでは長尺の自動判定・予測位置の全消去を行わない。
            start_row = None
            preserve_long = True
        else:
            scan_range = None
        if start_row is not None:
            start_row = max(0, min(int(start_row), job.N - 1))
        if scope_kind not in ("full", "tail", "reverify"):
            scope_kind = "full"
        if scope_kind == "reverify":
            target_rows = reverify_target_rows(job, reverify_rows)
            keys = tuple(sorted(set(keys or reverify_keys_for_rows(
                job, target_rows))))
            # 自動検出の対象外にした境界は再検証でも動かさない。
            keys = tuple(k for k in keys
                         if k in job.vals and k not in job.excluded)
            if not keys:
                self.set_status("再検証できる境界がありません", "", "idle")
                return
            self._snap_scope_kind = "reverify"
            self._reverify_job = job
            self._reverify_rows = tuple(reverify_rows)
            self._reverify_prev_status = job.status
            self._reverify_prev_done = set(job.snap_done)
            self._reverify_prev_active = job.snap_active
            self._reverify_prev_report = list(job.snap_report)
            self._reverify_prev_progress = job.progress
            self._reverify_prev_scope_start = job.snap_scope_start
            self._reverify_prev_scope_total = job.snap_scope_total
            # 新しい検証が古い適用前プランを置き換える（古いプランの
            # 適用は fingerprint でも防ぐが、混同しないよう破棄する）。
            job.reverify_plan = None
        elif scan_range is not None:
            self._snap_scope_kind = "range"
        elif start_row is not None:
            self._snap_scope_kind = "tail"
        else:
            self._snap_scope_kind = "full"

        # 保存済みのロゴ出現がある場合は、現在の予測・長尺設定で
        # 対応付けをやり直す。長尺を付け直した後の再補正で、古い
        # 対応付け（2話目のロゴが3話目に付く等）を引き継がないため。
        if self._snap_scope_kind in ("full", "tail"):
            occurrences = list(getattr(job, "logo_occurrences", None) or ())
            if occurrences:
                try:
                    from types import SimpleNamespace
                    segments = [
                        SimpleNamespace(
                            start=float(o.get("start", 0.0)),
                            end=float(o.get("end", 0.0)),
                            confidence=float(o.get("confidence", 0.0)),
                            similarity=float(o.get("similarity", 0.0)),
                            frames=int(o.get("frames", 0)),
                            peak=float(o.get("peak", o.get("end", 0.0))))
                        for o in occurrences if isinstance(o, dict)]
                    mapping = map_logo_occurrences(job, segments)
                    if mapping.get("hypotheses"):
                        job.logo_hypotheses = mapping["hypotheses"]
                        job.logo_occurrences = mapping["occurrences"]
                        job.logo_long_rows = {
                            int(r) for r in
                            mapping.get("sequence_long_rows") or ()}
                        for row in job.logo_long_rows:
                            if (0 <= row < len(job.long)
                                    and row not in (
                                        getattr(job, "long_user", None)
                                        or ())):
                                job.long[row] = True
                except Exception:  # noqa: BLE001 - 補正自体は止めない
                    LOGO_LOG.exception(
                        "logo remap before snap failed: job=%s",
                        getattr(job, "title", ""))
        self._snap_job = job
        self._snap_e = e
        # 判定用の周期・先頭スキップも開始時点で固定する。
        self._snap_p = self.period.value() * 60.0
        self._snap_skip = self.skip.value()
        self._snap_start_row = start_row
        self._snap_preserve_long = bool(preserve_long)
        self._snap_range = scan_range
        self._snap_range_keys = set()
        if scan_range is not None:
            # サムネイル取得の可否判定より前に、範囲内の対象キーを確定する。
            lo, hi = scan_range
            self._snap_range_keys = {
                (r, c) for r in range(job.N)
                for c in (self.C_S, self.C_E)
                if (r, c) in job.vals
                and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6}
        scope_label = (job.episode_label(start_row)
                       if start_row is not None else None)
        if self._snap_scope_kind == "range":
            lo, hi = scan_range
            scope_label = f"指定範囲 {fmt(lo)[:8]}–{fmt(hi)[:8]}"
        if self._snap_scope_kind == "reverify":
            rows = reverify_target_rows(job, reverify_rows)
            if rows:
                scope_label = "・".join(job.episode_label(r) for r in rows)
            else:
                scope_label = None
        self._snap_scope_label = scope_label
        if self._snap_scope_kind != "reverify":
            # 通常の補正では、前回の解析済み表示・診断情報を残さない。
            job.snap_done = set()
            job.snap_active = None
            job.snap_report = []
            job.anomaly_report = None
            # 新しい補正結果が適用前プランより優先される。
            job.reverify_plan = None
        # 局所再検証では、キャンセル・失敗時に元の状態へ戻せるよう
        # snap_done / snap_active / snap_report / progress を変更しない。
        self._clear_snap_ui_pending()
        self.snapping = True
        job.status = "reverify" if self._snap_scope_kind == "reverify" \
            else "snapping"
        if self._snap_scope_kind != "reverify":
            self.invalidate_result(job)
        else:
            job.progress = 0
        on_screen = job is self.current_job
        if on_screen:
            self.hide_pending()
            # 補正中も、確定済みの開始位置に対するサムネイル取得は続ける。
            # SnapperのCPU・NASアクセスを妨げないよう並列数だけを絞り、
            # 検出終了後のrefresh_stripで通常の並列数へ戻す。開始位置が
            # 未確定の話は予測位置で取得せず、確定を待たせる。
            self.thumbs.set_boundary_busy(True)
            self._sync_start_thumbs()
        self._update_lock()
        if on_screen:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self._set_progress_visible(True)
            self.progress.show()
            self.strip.start_scan()
            if self._snap_scope_kind == "reverify":
                self.strip.set_snap_state(job.snap_done, None)
                scope = scope_label or job.episode_label(0)
                self.set_status(
                    f"{scope} の境界候補を集め直しています…", "", "ok")
            else:
                self.strip.set_snap_state((), None)
                if self._snap_scope_kind == "range":
                    self.set_status(
                        f"{scope_label}の境界を検出しています…", "", "ok")
                elif scope_label:
                    self.set_status(f"{scope_label}以降の境界を再検証しています…",
                                    "", "ok")
                else:
                    self.set_status("音声と黒フレームを照合しています…", "", "ok")
            self.update_chip()
            self._sync_job_tab()
        else:
            # 表示中でないJobの補正は、画面の進捗・ステータスを変えず、
            # そのJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)

        prev_end = None
        manual = set()
        expected = {}
        locked = set()
        excluded = set()
        if self._snap_scope_kind == "reverify":
            # 対象境界だけを、行・列順に処理する。グループ先頭の直前に
            # ある境界値を prev_end として渡し、疑わしい境界を伝播させない。
            bounds = [(r, c, job.vals[(r, c)]) for r, c in keys
                      if (r, c) in job.vals]
            if bounds:
                prev_end = boundary_before(job, (bounds[0][0], bounds[0][1]))
            # 手動・固定・除外の保護も、その境界自身の状態だけを見る。
            manual = {k for k in keys if k in job.manual}
            locked = {k for k in keys if boundary_is_locked(job, k[0], k[1])}
            excluded = {k for k in keys if k in job.excluded}
        elif self._snap_scope_kind == "range":
            # 指定範囲内にある既存の境界だけを対象にする。範囲外の境界は
            # bounds に含めないため、解析も更新も行われない。範囲の直前の
            # 既存境界は prev_end として使い、検出位置の連続性を保つ。
            lo, hi = scan_range
            keys = [(r, c) for r in range(job.N)
                    for c in (self.C_S, self.C_E)
                    if (r, c) in job.vals
                    and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6]
            bounds = [(r, c, job.vals[(r, c)]) for r, c in keys]
            if bounds:
                prev_end = boundary_before(job, (bounds[0][0], bounds[0][1]))
            manual = {k for k in keys if k in job.manual}
            locked = {k for k in keys
                      if boundary_is_locked(job, k[0], k[1])}
            excluded = {k for k in keys if k in job.excluded}
            # 予測位置が範囲外にある場合は使わない（範囲の端で検索して
            # 実際の境界を見落とさないため）。現在値を予測として扱う。
            range_keys = set(keys)
            expected = {k: v for k, v in job.expected.items()
                        if k in range_keys and lo - 1e-6 <= v <= hi + 1e-6}
            self._snap_range_keys = set(range_keys)
        elif start_row is None:
            bounds = [(r, c, job.vals[(r, c)])
                      for r in range(job.N)
                      for c in (self.C_S, self.C_E) if (r, c) in job.vals]
            manual = set(job.manual)
            locked = {(r, c) for r in range(job.N)
                      for c in (self.C_S, self.C_E)
                      if boundary_is_locked(job, r, c)}
            excluded = {(r, c) for r, c, _t in bounds
                        if (r, c) in job.excluded}
            expected = dict(job.expected)
        else:
            # 変更した話の開始位置はそのままに、終了位置から最終話までを
            # 対象にする。直前の開始位置を prev_end として渡し、開始境界の
            # 制約（前の話との間隔）を正しく評価できるようにする。
            bounds = [(r, c, job.vals[(r, c)])
                      for r in range(start_row, job.N)
                      for c in (self.C_S, self.C_E)
                      if (r, c) in job.vals
                      and not (r == start_row and c == self.C_S)]
            prev_end = job.vals.get((start_row, self.C_S))
            manual = {(r, c) for (r, c) in job.manual if r >= start_row}
            locked = {(r, c) for r in range(start_row, job.N)
                      for c in (self.C_S, self.C_E)
                      if boundary_is_locked(job, r, c)}
            excluded = {(r, c) for r, c, _t in bounds
                        if (r, c) in job.excluded}
            expected = {k: v for k, v in job.expected.items()
                        if k[0] >= start_row}
        if not bounds:
            if self._snap_scope_kind == "range":
                self._handle_snap_failure(
                    None, "指定範囲内に検出対象の境界がありません")
            else:
                self._handle_snap_failure(None, "対象の境界がありません")
            return
        snapper_kwargs = {
            "episode_len": float(e or 0.0),
            "long_rows": ({r for r in range(job.N) if job.long[r]}
                          | set(getattr(job, "logo_long_rows", None) or ())),
        }
        if prev_end is not None:
            snapper_kwargs["prev_end"] = prev_end
        if manual:
            snapper_kwargs["manual"] = manual
        if locked:
            snapper_kwargs["locked"] = locked
        if excluded:
            snapper_kwargs["excluded"] = excluded
        if expected:
            snapper_kwargs["expected"] = expected
        if scan_range is not None:
            snapper_kwargs["scan_range"] = scan_range
        # AT-Xロゴ検出で保存した候補（logo>0）を、この境界の候補評価へ
        # 渡す。位置だけで、境界値そのものは変更しない。Snapper側で
        # profile.logo_weight と logo_min_confidence に従って採点する。
        bound_keys = {(r, c) for r, c, _t in bounds}
        logo_candidates = {}
        for key, cands in (getattr(job, "snap_candidates", None) or {}).items():
            if key not in bound_keys:
                continue
            items = [(float(getattr(c, "pos", 0.0)),
                      float(getattr(c, "logo", 0.0)))
                     for c in (cands or ())
                     if float(getattr(c, "logo", 0.0)) > 0.0]
            if items:
                logo_candidates[key] = items
        if logo_candidates:
            snapper_kwargs["logo_candidates"] = logo_candidates
            LOGO_LOG.info(
                "snapper receives logo candidates: job=%s boundaries=%d "
                "positions=%d",
                self._job_label(job), len(logo_candidates),
                sum(len(v) for v in logo_candidates.values()))
        # ロゴ主軸探索で対応付いた出現の推定境界を、Snapperの探索中心
        # （予測位置）として渡す。現在値は既存候補として残るため、
        # ロゴだけで境界を無条件に上書きしない。固定・除外・手動は対象外。
        logo_expected = {}
        for key, hyp in (getattr(job, "logo_hypotheses", None) or {}).items():
            if key not in bound_keys:
                continue
            if (key in (getattr(job, "manual", None) or ())
                    or key in locked or key in excluded):
                continue
            pos = hyp.get("position")
            if pos is None:
                continue
            pos = min(max(float(pos), 0.0), float(job.D))
            logo_expected[key] = pos
        # 保存済みのロゴ仮説からも長尺を復元する（全体走査をやり直さない
        # 再補正でも、終了推定が本編の1.5倍を超える先頭・最終話は長尺）。
        if e and e > 0.0:
            for (row, col), pos in logo_expected.items():
                if col != COL_END or not auto_long_allowed(row, job.N):
                    continue
                start_pos = logo_expected.get((row, COL_START))
                if start_pos is None:
                    start_pos = job.vals.get((row, COL_START))
                if start_pos is None:
                    continue
                if pos - float(start_pos) > 1.5 * e:
                    job.logo_long_rows.add(row)
                    if row < len(job.long) and row not in (
                            getattr(job, "long_user", None) or ()):
                        job.long[row] = True
        if logo_expected:
            snapper_kwargs["logo_expected"] = logo_expected
            LOGO_LOG.info(
                "snapper receives logo-first search centers: job=%s "
                "boundaries=%d", self._job_label(job),
                len(logo_expected))
        # 開始サムネイルでもロゴを確認できた境界は、現在の境界位置を
        # 支持する小さな加点として渡す。新しい候補位置は作らない。
        thumbnail_support = self._thumbnail_support_for(job, bound_keys)
        if thumbnail_support:
            snapper_kwargs["thumbnail_support"] = thumbnail_support
            LOGO_LOG.info(
                "snapper receives thumbnail logo support: job=%s "
                "boundaries=%d", self._job_label(job),
                len(thumbnail_support))
        # Job専用の検出条件が設定されている場合だけ渡す。未設定時は
        # Snapper内部の既定プロファイルを使い、従来と同じ結果にする。
        profile = getattr(job, "snap_profile", None)
        if self._snap_scope_kind == "reverify":
            # 局所再検証では探索範囲を広げ、早期returnせず候補を集める。
            profile = make_reverify_profile(profile)
            snapper_kwargs["collect_only"] = True
            snapper_kwargs["episode_len"] = float(e or 0.0)
        if profile is not None:
            snapper_kwargs["profile"] = profile
        try:
            self.snapper = Snapper(job.src, bounds, job.D, **snapper_kwargs)
            self.snapper.progress.connect(self.on_snap_progress)
            self.snapper.result.connect(self.on_snapped)
            self.snapper.boundary_started.connect(self.on_snap_boundary_started)
            self.snapper.boundary.connect(self.on_snap_boundary)
            self.snapper.boundary_done.connect(self.on_snap_boundary_done)
            # テスト用のFakeなど候補通知を持たないSnapperも許容する。
            candidates_sig = getattr(self.snapper, "boundary_candidates", None)
            if candidates_sig is not None:
                candidates_sig.connect(self.on_snap_candidates)
            self.snapper.finished.connect(self._on_snapper_finished)
            # テスト用のFakeなどfailedを持たないSnapperも許容する。
            failed = getattr(self.snapper, "failed", None)
            if failed is not None:
                failed.connect(self.on_snap_failed)
            self.snapper.start()
        except Exception as ex:  # noqa: BLE001
            # スレッドを起動できなかった場合も、GUIをロックしたままにしない。
            if self.snapper is not None and self.snapper.isRunning():
                self.snapper.requestCancel()
            self._handle_snap_failure(
                None, f"検出を開始できませんでした: {type(ex).__name__}: {ex}")

    # ---------- AT-Xロゴ検出 ----------
    def _logo_busy(self) -> bool:
        """AT-Xロゴ検出が実行中か（終了直後の遅延通知を含む）。"""
        return bool(self.logo_scanning
                    or (self.logo_thread is not None
                        and self.logo_thread.isRunning()))

    def _auto_logo_needed(self, job) -> bool:
        """読み込み後の自動補正で、まだロゴ検出を行っていないJobか。"""
        if job is None or job.src is None:
            return False
        if getattr(job, "logo_scan_state", "none") != "none":
            return False
        return bool(logo_scan_windows(job, skip_first=True))

    def _remove_queued_auto_logo(self, job) -> None:
        """待機中の自動ロゴ検出から、指定Jobの要求を取り除く。"""
        if not self._logo_queue:
            return
        before = len(self._logo_queue)
        self._logo_queue = [(j, e) for (j, e) in self._logo_queue
                            if j is not job]
        if len(self._logo_queue) == before:
            return
        # このJobの自動補正は実行されないため、待機表示を解除する。
        if job.status == "snap_pending":
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)

    def _request_auto_snap_for_job(self, job, e):
        """読み込み後の自動補正を、ロゴ検出→境界補正の順で要求する。

        ロゴ検出はJobにつき1回だけ実行する。すでに検出済み（手動実行を
        含む）なら、従来どおりSnapperだけを開始する。他のSnapperや
        ロゴ検出が実行中なら、現在の排他制御を守って順番を待つ。
        """
        if self._is_shutting_down or not self._snap_request_valid(job):
            return False
        if self.running and self._work_job is job:
            # このJobを分割している間に境界を変えると、出力と食い違う。
            # 読み込み直後の遅延要求が分割開始後に届いた場合も開始しない。
            return False
        if not self._auto_logo_needed(job):
            return self._request_snap_for_job(job, e)
        self._remove_queued_auto_logo(job)
        self._logo_queue.append((job, float(e)))
        # 自動補正の待機状態としてJobへ記録する（タブの表示用）。
        job.status = "snap_pending"
        self.job_list.update_status(job, job.status)
        LOGO_LOG.info(
            "auto logo requested: job=%s windows=%d",
            self._job_label(job),
            len(logo_scan_windows(job, skip_first=True)))
        if self._start_next_auto_logo():
            return True
        if job is self.current_job:
            self.set_status(
                "読み込みました。現在の処理が終わるとAT-Xロゴを検出し、"
                "続けて境界を補正します", "ロゴ・補正待ち", "idle")
        return True

    def _start_next_auto_logo(self) -> bool:
        """待機中の自動ロゴ検出を1件だけ開始する。

        ロゴ検出とSnapperは同時に実行しない。開始できない場合は待機を
        維持し、Snapperの終了後に再度呼ばれる。
        """
        if self._is_shutting_down:
            self._logo_queue.clear()
            return False
        if (self._logo_busy() or self.running or self.snapping
                or self._cleanup_running or self._snap_busy()):
            return False
        while self._logo_queue:
            job, e = self._logo_queue.pop(0)
            if not self._snap_request_valid(job):
                if job.status == "snap_pending":
                    job.status = "loaded" if job.src else "empty"
                    self.job_list.update_status(job, job.status)
                continue
            if not self._auto_logo_needed(job):
                # 待機中に手動で検出済みになった場合は、その結果を使って
                # そのまま境界補正へ進む（二重実行しない）。
                self._request_snap_for_job(job, e)
                return True
            if self._start_logo_scan(job, auto=True, snap_e=e):
                return True
            # ロゴ検出を開始できなくても、従来の境界補正は継続する。
            job.logo_scan_state = "failed"
            LOGO_LOG.info("auto logo unavailable: job=%s", self._job_label(job))
            self._request_snap_for_job(job, e)
            return True
        return False

    def _start_logo_scan(self, job, *, auto=False, snap_e=0.0) -> bool:
        """指定JobのAT-Xロゴ検出を開始する（成功したらTrue）。

        手動実行（auto=False）は再検出・再確認用で、自動処理の待機要求が
        同じJobに残っていれば取り除く（重複実行しない）。
        """
        if self._is_shutting_down or job is None or not job.src:
            return False
        # ロゴ検出を優先し、追加調査は中断する（結果は次回以降に使える）。
        self._abort_thumbnail_probes()
        if job.cleanup_state == "done":
            if not auto and job is self.current_job:
                self.set_status("片付け済みのジョブはロゴを検出できません", "", "idle")
            return False
        if self._logo_busy():
            if not auto and job is self.current_job:
                self.set_status("AT-Xロゴを検出中です", "検出中", "idle")
            return False
        if (self.running or self.snapping or self._cleanup_running
                or self._snap_busy()):
            if not auto and job is self.current_job:
                self.set_status(
                    "ほかの処理中はAT-Xロゴを検出できません", "処理中", "idle")
            return False
        windows = logo_scan_windows(job, skip_first=auto)
        if not windows:
            if not auto and job is self.current_job:
                self.set_status(
                    "ロゴを探索できる開始境界がありません"
                    "（固定・除外・手動は対象外）", "", "idle")
            return False
        if not auto:
            # 手動の再検出は、同じJobの自動検出待ちを置き換える。
            self._remove_queued_auto_logo(job)
        try:
            # 通常の自動検出も手動も、まず動画全体を低負荷で走査して
            # ロゴ出現を求め、対応付いた出現を境界探索の中心にする。
            # 条件付き全体走査は自動補正だけ。手動再検出は全体走査を
            # 明示的に要求する操作なので、ゲートで省略しない。
            from logo_gate import gate_mode_from_env
            gate_mode = gate_mode_from_env() if auto else "off"
            thread = LogoScanThread(job, skip_first=auto, full=True,
                                    scan_range=job.scan_range,
                                    read_cache=auto, gate_mode=gate_mode)
            thread.progress.connect(self.on_logo_progress)
            thread.result.connect(self.on_logo_result)
            thread.failed.connect(self.on_logo_failed)
            thread.finished.connect(self._on_logo_finished)
        except Exception as ex:  # noqa: BLE001 - 起動失敗でUIをロックしない
            if not auto and job is self.current_job:
                self.set_status(
                    f"AT-Xロゴ検出を開始できませんでした: "
                    f"{type(ex).__name__}: {ex}", "", "alert")
            return False
        self.logo_thread = thread
        self._logo_job = job
        self._logo_auto = bool(auto)
        self._logo_snap_e = float(snap_e or 0.0)
        self._logo_started_at = time.monotonic()
        self.logo_scanning = True
        # Job単位の自動検出状態。結果・失敗のどちらでも「検出済み」として
        # 扱い、同じ動画を自動補正のたびに再スキャンしない。
        job.logo_scan_state = "running"
        job.logo_scan_info = {
            "auto": bool(auto),
            "mode": "full",
            "gate_mode": gate_mode,
            "windows": len(windows),          # 探索対象になり得る境界数
            "scan_range": (list(job.scan_range)
                           if job.scan_range is not None else None),
            "started_at": time.time(),
        }
        job.progress = 0
        if job is self.current_job:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress.show()
            # ロゴ検出中はサムネイル取得の並列数を絞り、NASを奪い合わない。
            self._sync_start_thumbs()
            if auto:
                self.set_status(
                    "AT-Xロゴを検出しています…（自動補正の準備）", "0%", "ok")
            else:
                self.set_status("AT-Xロゴを検出しています…", "0%", "ok")
        self._update_lock()
        self.update_chip()
        try:
            thread.start()
        except Exception as ex:  # noqa: BLE001
            self.logo_scanning = False
            self.logo_thread = None
            self._logo_job = None
            self._logo_auto = False
            self._logo_snap_e = 0.0
            job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="failed",
                error=f"{type(ex).__name__}: {ex}")
            thread.deleteLater()
            if job is self.current_job:
                self.progress.hide()
                self.set_status(
                    f"AT-Xロゴ検出を開始できませんでした: "
                    f"{type(ex).__name__}: {ex}", "", "alert")
            self._update_lock()
            return False
        LOGO_LOG.info(
            "logo full scan start: job=%s auto=%s eligible=%d range=%s",
            self._job_label(job), bool(auto), len(windows),
            (tuple(round(x, 1) for x in job.scan_range)
             if job.scan_range is not None
             else (0.0, round(float(job.D), 1))))
        return True

    def logo_scan(self):
        """動画全体（または指定範囲）を低負荷で走査してAT-Xロゴを検出する。

        ロゴ出現を順序でエピソードの開始境界へ対応付け、対応した出現を
        スナップ候補としてJobへ追加する。境界値（vals）はこの操作では
        変更せず、対応付け結果は次の境界補正の探索中心として使う。
        固定・除外・手動編集された境界は探索対象から外す。自動補正の
        待機中に押した場合は、そのJobの自動検出をこの手動実行で置き換える。
        """
        if self._is_shutting_down:
            return
        job = self.current_job
        if not job.src:
            return
        self._start_logo_scan(job, auto=False)

    def on_logo_progress(self, done, total, label):
        """ロゴ検出の窓ごとの進捗を表示する。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is None:
            return
        total = max(total, 1)
        pct = int(round(100.0 * min(max(int(done), 0), total) / total))
        job.progress = pct
        if job is not self.current_job:
            return
        self.progress.setValue(pct)
        if self._logo_auto:
            text = f"AT-Xロゴを検出しています…（自動補正の準備・{label}）"
        else:
            text = f"AT-Xロゴを検出しています…（{label}）"
        self.set_status(text, f"{pct}%", "ok")
        self.update_chip()

    def on_logo_result(self, results, count):
        """検出結果を候補へ反映する（境界位置は変更しない）。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is None or job.src is None:
            # リセット済みのJobへ古い検出結果を書き込まない。
            return
        thread = self.logo_thread
        full = bool(getattr(thread, "effective_full",
                            getattr(thread, "full", False)))
        gate = dict(getattr(thread, "gate", None) or {})
        occurrences = list(getattr(thread, "occurrences", None) or ())
        hypotheses = dict(getattr(thread, "hypotheses", None) or {})
        mapping = dict(getattr(thread, "mapping", None) or {})
        results = dict(results or {})
        try:
            # 動画全体の走査では、対応付けた開始境界と（隣接形式のみ）
            # 前話終了を明示的に渡す。旧方式は従来どおり前話終了へも
            # 同じ根拠を渡す。
            applied = apply_logo_scan(
                job, results, adjacent=(not full and not gate))
            self._remember_logo_confirmed_starts(job, results)
            logo_locked = (
                self._lock_logo_confirmed_starts(job)
                if getattr(job, "snapped", False) else [])
        except Exception as ex:  # noqa: BLE001 - UIスレッドを落とさない
            job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {},
                state="failed", error=f"{type(ex).__name__}: {ex}")
            if job is self.current_job:
                self.set_status(
                    "AT-Xロゴの検出結果を候補へ反映できませんでした"
                    f"（{type(ex).__name__}: {ex}）", "", "alert")
            return
        details = []
        if full:
            # 出現ごとの対応付け（推定境界・既存境界との差・理由）を
            # Jobへ保存し、表示・ログ・Snapperの検索中心に使う。
            job.logo_occurrences = occurrences
            job.logo_hypotheses = hypotheses
            # ロゴ間隔から長尺と判定できた先頭・最終話は、補正を
            # 中止して手でチェックし直さなくて済むよう自動で立てる。
            # ユーザーが明示的に切り替えた行は尊重する。
            job.logo_long_rows = {
                int(r) for r in mapping.get("sequence_long_rows") or ()}
            for row in mapping.get("sequence_long_rows") or ():
                row = int(row)
                if not (0 <= row < len(job.long)):
                    continue
                if row in (getattr(job, "long_user", None) or ()):
                    continue
                if not job.long[row]:
                    job.long[row] = True
                    LOGO_LOG.info(
                        "logo sequence long episode: job=%s row=%d",
                        getattr(job, "title", ""), row)
                    if job is self.current_job and row < len(
                            getattr(self, "long_cells", ()) or ()):
                        cb = self.long_cells[row].findChild(AmberCheck)
                        if cb:
                            cb.blockSignals(True)
                            cb.setChecked(True)
                            cb.blockSignals(False)
            segments = len(occurrences)
            for occ in occurrences:
                key = occ.get("key")
                if not key:
                    continue
                row, col = int(key[0]), int(key[1])
                details.append({
                    "row": row, "col": col,
                    "start": float(occ.get("start", 0.0)),
                    "end": float(occ.get("end", 0.0)),
                    "similarity": float(occ.get("similarity", 0.0)),
                    "confidence": float(occ.get("confidence", 0.0)),
                    "frames": int(occ.get("frames", 0)),
                    "peak_time": float(occ.get("peak", 0.0)),
                    "estimated": occ.get("estimated_start"),
                    "existing": occ.get("existing_start"),
                    "delta": occ.get("delta"),
                    "status": occ.get("status"),
                    "episode": occ.get("episode"),
                    "reason": occ.get("reason"),
                })
                LOGO_LOG.info(
                    "logo occurrence: index=%d start=%.2f end=%.2f "
                    "sim=%.3f conf=%.3f mapped=%s status=%s "
                    "estimated=%s delta=%s reason=%s",
                    int(occ.get("index", -1)), float(occ.get("start", 0.0)),
                    float(occ.get("end", 0.0)),
                    float(occ.get("similarity", 0.0)),
                    float(occ.get("confidence", 0.0)),
                    ("" if occ.get("episode") is None
                     else str(occ.get("episode"))),
                    str(occ.get("status", "")),
                    ("" if occ.get("estimated_start") is None
                     else f"{float(occ['estimated_start']):.2f}"),
                    ("" if occ.get("delta") is None
                     else f"{float(occ['delta']):+.2f}"),
                    str(occ.get("reason", "")))
            stats = dict(getattr(thread, "scan_stats", None) or {})
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="done", mode="full",
                segments=segments,
                matched=int(mapping.get("matched_count", 0) or 0),
                assigned=int(mapping.get("assigned_count", 0) or 0),
                extra=int(mapping.get("extra_count", 0) or 0),
                weak=int(mapping.get("weak_count", 0) or 0),
                missing=len(mapping.get("missing_keys") or ()),
                lead_prior=float(mapping.get("lead_prior", 0.0) or 0.0),
                lead_source=str(mapping.get("lead_source", "")),
                scan_seconds=float(stats.get("scan_seconds", 0.0) or 0.0),
                refine_seconds=float(stats.get("refine_seconds", 0.0) or 0.0),
                scan_errors=int(stats.get("scan_errors", 0) or 0),
                refine_errors=int(stats.get("refine_errors", 0) or 0),
                occurrences=segments,
                cache_hit=bool((mapping.get("cache") or {}).get("hit")),
                cache_path=(mapping.get("cache") or {}).get("path"),
                gate=gate,
                applied=applied, detections=details)
        else:
            segments = sum(len(segs or ()) for segs in results.values())
            # 検出の実測値（区間・類似度・信頼度）をJobとログへ残す。
            for key, segs in sorted(results.items()):
                for seg in segs or ():
                    peak = getattr(seg, "peak", None)
                    details.append({
                        "row": int(key[0]), "col": int(key[1]),
                        "start": float(seg.start), "end": float(seg.end),
                        "similarity": float(getattr(seg, "similarity", 0.0)),
                        "confidence": float(getattr(seg, "confidence", 0.0)),
                        "frames": int(getattr(seg, "frames", 0)),
                        # サムネイル整合性の診断用。古い保存形式には無い場合がある。
                        "peak_time": (float(getattr(peak, "time", 0.0))
                                      if peak is not None else None),
                        "scale": (float(getattr(peak, "scale", 0.0))
                                  if peak is not None else None),
                        "zscore": (float(getattr(peak, "zscore", 0.0))
                                   if peak is not None else None),
                    })
                    LOGO_LOG.info(
                        "logo detected: row=%d col=%d start=%.2f end=%.2f "
                        "similarity=%.3f confidence=%.3f frames=%d",
                        key[0], key[1], seg.start, seg.end,
                        getattr(seg, "similarity", 0.0),
                        getattr(seg, "confidence", 0.0),
                        getattr(seg, "frames", 0))
            if gate:
                # ゲート省略時は全体走査の出現が無い。周期補正で得た
                # 仮説だけをSnapperの検索中心として残す。
                job.logo_occurrences = []
                job.logo_hypotheses = hypotheses
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="done",
                mode="gate-window" if gate else "window",
                segments=segments, gate=gate,
                applied=applied, detections=details)
        job.logo_scan_state = "done"
        job.progress = 100
        # 検出区間がそろったので、開始サムネイルとの整合性を再判定する。
        self._update_thumbnail_checks(job)
        if job is not self.current_job:
            return
        self.progress.setValue(100)
        self.strip.set_boundary_state(
            job.locked, job.snap_candidates, job.excluded)
        if full:
            extra = int(job.logo_scan_info.get("extra", 0) or 0)
            missing = int(job.logo_scan_info.get("missing", 0) or 0)
            matched = int(job.logo_scan_info.get("matched", 0) or 0)
            scan_s = float(job.logo_scan_info.get("scan_seconds", 0.0) or 0.0)
            refine_s = float(job.logo_scan_info.get("refine_seconds", 0.0) or 0.0)
            if segments:
                text = (f"AT-Xロゴを{segments}件検出し、"
                        f"{matched}境界に対応付けました")
                if extra:
                    text += f"（余分 {extra}件）"
                if missing:
                    text += f"（欠落 {missing}件）"
                if job.logo_scan_info.get("cache_hit"):
                    text += " / キャッシュ利用"
                else:
                    text += (f" / 探索 {scan_s:.0f}秒・詳細 {refine_s:.0f}秒")
                if applied:
                    text += ("。境界候補として追加しました"
                             "（境界位置は変更していません）")
                else:
                    text += ("（固定・除外・手動のため候補には"
                             "追加していません）")
                self.set_status(text, "", "ok" if applied else "idle")
            else:
                self.set_status(
                    "AT-Xロゴは検出されませんでした"
                    f"（探索 {scan_s:.0f}秒。境界位置は変更していません）",
                    "", "idle")
        elif gate.get("decision") == "skip" and segments:
            self.set_status(
                f"規則的なレイアウトのため全体走査を省略し、"
                f"AT-Xロゴを{segments}件検出しました"
                "（境界位置は変更していません）",
                "", "ok")
        elif segments and applied:
            self.set_status(
                f"AT-Xロゴを{segments}件検出し、{applied}件の境界に"
                "候補として追加しました（境界位置は変更していません）",
                "", "ok")
        elif segments:
            self.set_status(
                f"AT-Xロゴを{segments}件検出しましたが、対象の境界は"
                "固定・除外・手動のため候補には追加していません",
                "", "idle")
        else:
            self.set_status(
                "AT-Xロゴは検出されませんでした（境界位置は変更していません）",
                "", "idle")
        if logo_locked:
            self.set_status(
                f"ロゴで確定した開始位置{len(logo_locked)}件を固定しました",
                "固定", "ok")
        self._update_logo_tooltip(job)
        self.update_chip()

    def on_logo_failed(self, message):
        """ロゴ検出の失敗を表示し、処理中のロックを解除する。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is not None:
            job.logo_scan_state = "failed"
            detail = getattr(self.logo_thread, "error_detail", "") or ""
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="failed", error=message)
            if detail:
                job.logo_scan_info["error_detail"] = detail
            LOGO_LOG.info("logo scan failed: job=%s error=%s",
                          self._job_label(job), message)
        if job is not None and job is self.current_job:
            # 失敗後も、取得済みサムネイルとの整合性は「ロゴ検出に失敗」
            # として更新する（境界位置は変更しない）。
            self._update_thumbnail_checks(job)
            if self._logo_auto:
                self.set_status(
                    f"AT-Xロゴの検出に失敗しました"
                    f"（従来の方法で境界を補正します）: {message}",
                    "", "alert")
            else:
                self.set_status(
                    f"AT-Xロゴの検出に失敗しました: {message}", "", "alert")
        self._update_lock()

    def _on_logo_finished(self):
        """ロゴ検出スレッドの終了状態を片付ける。

        自動補正のために開始した検出は、成功・失敗の場合は続けて従来の
        Snapperによる境界補正を実行する（ロゴ検出の失敗で自動補正全体を
        止めない）。利用者が補正の中止を要求した場合はSnapperへ進まない。
        """
        thread = self.sender()
        if thread is not self.logo_thread:
            return
        job = self._logo_job
        auto = self._logo_auto
        snap_e = self._logo_snap_e
        started = self._logo_started_at
        interrupted = bool(thread.isInterruptionRequested())
        sent = bool(getattr(thread, "result_sent", False)
                    or getattr(thread, "failed_sent", False))
        # 自動補正を中止する意思でロゴ検出を止めた場合、終了後に
        # 自動Snapperへ進まない（補正全体を中止する）。
        skip_auto_snap = bool(auto and self._logo_skip_auto_snap_job is job)
        if self._logo_skip_auto_snap_job is job:
            self._logo_skip_auto_snap_job = None
        elapsed = float(getattr(thread, "elapsed", 0.0) or 0.0)
        if elapsed <= 0.0 and started:
            elapsed = max(0.0, time.monotonic() - started)
        stats = dict(getattr(thread, "stats", {}) or {})
        if job is not None:
            if job.logo_scan_state == "running":
                # 結果も失敗も通知されずに終了した（中断を含む）。
                job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {},
                state=job.logo_scan_state,
                elapsed=round(elapsed, 3),
                stats=stats)
            detail = getattr(thread, "error_detail", "") or ""
            if detail:
                job.logo_scan_info["error_detail"] = detail
            LOGO_LOG.info(
                "logo scan finished: job=%s auto=%s state=%s elapsed=%.2fs "
                "ffmpeg_calls=%d scan_chunks=%d scan_frames=%d "
                "fine_frames=%d occurrences=%d scan_seconds=%.2f "
                "refine_seconds=%.2f",
                self._job_label(job), auto, job.logo_scan_state, elapsed,
                int(stats.get("ffmpeg_calls", 0)),
                int(stats.get("scan_chunks", stats.get("windows", 0))),
                int(stats.get("scan_frames", stats.get("coarse_frames", 0))),
                int(stats.get("fine_frames", 0)),
                int(stats.get("occurrences", 0)),
                float(stats.get("scan_seconds", 0.0)),
                float(stats.get("refine_seconds", 0.0)))
        self.logo_scanning = False
        self.logo_thread = None
        self._logo_job = None
        self._logo_auto = False
        self._logo_snap_e = 0.0
        self._logo_started_at = 0.0
        thread.deleteLater()
        if skip_auto_snap and job is not None and job.status == "snap_pending":
            # 自動補正を中止したため、タブの「補正待ち」表示も解除する。
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)
        if job is not None and job is self.current_job:
            if skip_auto_snap:
                self.set_status(
                    "自動補正を中止しました（境界位置は変更していません）",
                    "", "idle")
            elif interrupted and not sent:
                self.set_status(
                    "AT-Xロゴ検出を中止しました（境界位置は変更していません）",
                    "", "idle")
        if job is not None and job is self.current_job:
            if not (self.running or self.snapping):
                self.progress.hide()
            # ロゴ検出終了後、サムネイル取得の並列数を通常へ戻す
            # （続けてSnapperが始まる場合は _start_snap が再度絞る）。
            self._sync_start_thumbs()
        self._update_lock()
        self.update_chip()
        if not self._is_shutting_down:
            if (auto and job is not None and not skip_auto_snap
                    and job.logo_scan_state in ("done", "failed")):
                # ロゴ検出結果（または失敗）を確定してから、通常の
                # 境界補正を開始する。ロゴ候補はこのSnapperへ渡される。
                LOGO_LOG.info(
                    "auto snap continues after logo: job=%s state=%s",
                    self._job_label(job), job.logo_scan_state)
                self._request_snap_for_job(job, snap_e)
            self._start_next_queued_snap()
            self._start_next_auto_logo()
        # 手動のロゴ検出でも、区間が見つからなかった境界はサムネイル周辺を
        # 追加調査する（自動補正中は _on_snapper_finished で再試行される）。
        if job is not None and job is self.current_job:
            self._maybe_schedule_thumbnail_probes(job)

    def snap(self):
        """表示中のJobの境界補正を開始する（手動操作）。

        このJobの補正が実行中・待機中のときは、ボタンの表示に合わせて
        新たな補正を始めず、実行中・待機中の補正をまとめて中止する。
        """
        job = self.current_job
        if not job.src:
            return
        if self._job_correction_pending(job):
            self._cancel_correction_for_job(job)
            return
        if self._logo_busy():
            self.set_status("AT-Xロゴ検出中は境界を補正できません", "検出中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは補正できません", "", "idle")
            return
        snapper_running = self.snapper is not None and self.snapper.isRunning()
        if self.running or self.snapping or snapper_running or self._snap_queue:
            # 複数Snapper/Workerの同時実行は行わない。
            if self.snapping or snapper_running or self._snap_queue:
                self.set_status("境界の補正中は別の補正を開始できません", "補正中", "idle")
            else:
                self.set_status("分割中は境界を補正できません", "", "idle")
            return
        # 手動の補正は、このJobに残っている自動ロゴ検出待ちを置き換える
        # （ロゴ検出を待たずに、保存済みの候補だけで補正する）。
        self._remove_queued_auto_logo(job)
        # 検出範囲が指定されている場合は、範囲内の既存境界だけを対象に
        # スキャンする。全体スキャンや長尺変更後の部分再検証とは排他。
        if (self.range_check.isChecked()
                and not self._apply_range_from_edits(show_errors=True)):
            return
        if job.scan_range is not None:
            detectable = [k for k in self._range_target_keys(
                job, job.scan_range) if k not in job.excluded]
            if not detectable:
                self.set_status(
                    "指定範囲内に検出対象の境界がありません"
                    "（固定・除外・範囲外は変更しません）", "", "idle")
                return
            self._start_snap(job, self.length.value() * 60,
                             scan_range=job.scan_range)
            return
        # 長尺変更後に予測位置が残っている場合は、変更した話以降だけを
        # 再検証する（変更前の境界を巻き込まない）。設定はユーザーの
        # 指定なので自動判定で上書きしない。
        start_row = None
        preserve_long = False
        if job.expected:
            start_row = min(r for r, _c in job.expected)
            preserve_long = True
        self._start_snap(job, self.length.value() * 60,
                         start_row=start_row, preserve_long=preserve_long)

    def on_snap_progress(self, pct, text):
        job = self._snap_job
        if not self.snapping or job is None:
            return
        # 古いSnapperからの遅延通知で、現在のJobの進捗を壊さない。
        snapper = self.sender()
        if snapper is not None and snapper is not self.snapper:
            return
        # 進捗は対象Jobへ保存し、表示中でない場合は画面を変更しない。
        job.progress = pct
        if self._snap_scope_kind == "reverify":
            text = f"再検証の候補を収集中（{pct}%）"
        if job is not self.current_job:
            # 別のJobを表示中。現在の表示・ステータスは変更しない
            # （結果はSnapper終了時にjobへ保存される）。
            return
        self.progress.setValue(pct)
        self.progress.show()
        self.set_status(text, f"{pct}%", "ok")
        self.update_chip()

    def _snap_signal_target(self):
        """境界途中経過の通知が、現在実行中のSnapperからのものか判定する。

        古いSnapperからの遅延シグナルや、補正対象でないJobへの通知を
        取り違えないよう、送信元と対象Jobを確認する。
        """
        job = self._snap_job
        if not self.snapping or job is None:
            return None
        snapper = self.sender()
        if snapper is not None and snapper is not self.snapper:
            return None
        return job

    def on_snap_boundary_started(self, row, col):
        """境界の解析開始をJobとFilmStripへ反映する（解析中の表示）。"""
        if self._snap_scope_kind == "reverify":
            # 局所再検証は候補収集のみ。Jobの解析済み表示は変更しない。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        job.snap_active = (row, col)
        if job is self.current_job:
            self.strip.set_snap_state(job.snap_done, job.snap_active)

    def on_snap_boundary(self, row, col, t):
        """確定した境界位置をJobへ保存し、表示中ならUI更新を予約する。

        Jobへの保存は即時に行うため、直後に別Jobへ切り替えたり
        キャンセルしても確定済みの値は失われない。UI更新だけをまとめる。
        """
        if self._snap_scope_kind == "reverify":
            # 局所再検証では確定値をJobへ書かない（適用前プランに保持）。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        if boundary_is_locked(job, row, col):
            # 固定された境界は確定通知でも動かさない（隣接境界は別扱い）。
            return
        if boundary_is_excluded(job, row, col):
            # 自動検出の対象外。遅延した確定通知でも動かさない。
            return
        # 確定値を書き込み、途中経過の状態でも順序が崩れないよう
        # 全境界を揃える。未確定の隣接境界を詰めた場合は、最終結果の
        # 一括書き込みで本来の確定値に戻る。指定範囲・部分再検証では
        # 対象外の境界をアンカーにして、そちらは動かさない。
        t = min(max(float(t), 0.0), job.D)
        job.vals[(row, col)] = t
        extra_hard = ()
        if self._snap_scope_kind == "range":
            extra_hard = {key for key in job.vals
                          if key not in self._snap_range_keys}
        elif self._snap_start_row is not None:
            extra_hard = {key for key in job.vals
                          if key[0] < self._snap_start_row
                          or key == (self._snap_start_row, self.C_S)}
        repaired = self._enforce_job_boundary_order(
            job, sync_ui=False, extra_hard=extra_hard)
        if job is self.current_job:
            self._queue_snap_ui_update(
                job, row, col, job.vals[(row, col)])
            for (r, c), (_old, new) in repaired.items():
                self._queue_snap_ui_update(job, r, c, new)

    def on_snap_boundary_done(self, row, col):
        """解析終了を解析済み状態として反映する（未検出でも状態は進める）。"""
        if self._snap_scope_kind == "reverify":
            return
        job = self._snap_signal_target()
        if job is None:
            return
        job.snap_done.add((row, col))
        if job.snap_active == (row, col):
            job.snap_active = None
        if job is self.current_job:
            self.strip.set_snap_state(job.snap_done, job.snap_active)
            if col == self.C_S:
                # 開始位置が確定した話のサムネイル取得をすぐに開始する。
                self._sync_start_thumbs()

    def on_snap_candidates(self, row, col, candidates):
        """自動補正が見つけたスナップ候補をJobへ保存し、FilmStripへ渡す。

        Snapperは既存の解析（黒フレーム・無音・場面転換・音声変化・
        既存位置）で得た候補をそのまま通知する。ここで新たな検出は
        行わず、Job単位で保持して別Jobへ切り替えても再利用できるように
        する。同じ境界を再補正した場合は、近い候補の根拠を統合する。
        """
        if self._snap_scope_kind == "reverify":
            # 局所再検証の候補はReverifyPlanへ保存する。既存のスナップ
            # 候補（1回目の結果）は比較入力として残す。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        if boundary_is_excluded(job, row, col):
            # 除外境界は解析していないため、以前の候補をそのまま残す。
            return
        # 「既存位置」「今回選んだ位置」は今回の解析結果で置き換わる。
        # 過去のスナップ時の印を残すと、現在位置と誤認されるため外す。
        base = [c.copy() for c in job.snap_candidates.get((row, col), [])]
        for c in base:
            c.existing = False
            c.chosen = False
        job.snap_candidates[(row, col)] = merge_candidate_lists(
            base, list(candidates or ()))
        if job is self.current_job:
            self.strip.set_boundary_state(
                job.locked, job.snap_candidates, job.excluded)

    def _queue_snap_ui_update(self, job, row, col, t):
        """確定値を短い間隔でまとめて画面へ出すためのバッファ。"""
        if self._snap_ui_job is not job:
            self._snap_ui_pending.clear()
            self._snap_ui_job = job
        self._snap_ui_pending[(row, col)] = t
        if not self._snap_ui_timer.isActive():
            self._snap_ui_timer.start()

    def _flush_snap_ui(self):
        """バッファした確定値をCueTableとFilmStripへ一度に反映する。

        画面全体の再構築（rebuild）はせず、変更されたセルと
        FilmStripのデータだけを更新する。
        """
        self._snap_ui_timer.stop()
        job = self._snap_ui_job
        pending = self._snap_ui_pending
        self._snap_ui_pending = {}
        self._snap_ui_job = None
        if job is None or not pending or job is not self.current_job:
            return
        rows = set()
        self.table.blockSignals(True)
        try:
            for (r, c), t in pending.items():
                if not (0 <= r < self.table.rowCount()):
                    continue
                # 予約後に順序調整で値が変わっていることがあるため、
                # 予約時の値ではなく現在の vals を表示する。
                it = self.table.item(r, c)
                if it is not None:
                    it.setText(fmt(job.vals.get((r, c), t)))
                rows.add(r)
        finally:
            self.table.blockSignals(False)
        for r in rows:
            self.update_len(r)
        self.refresh_strip()
        self._update_sel_info()

    def _clear_snap_ui_pending(self):
        """保留中の確定値更新を破棄する（新しい補正・リセット時）。"""
        self._snap_ui_timer.stop()
        self._snap_ui_pending = {}
        self._snap_ui_job = None

    def on_snapped(self, results, hit):
        job = self._snap_job
        if not self.snapping or job is None:
            return
        # 古いSnapperからの遅延したresultで、現在のJobを書き換えない。
        sender = self.sender()
        if sender is not None and sender is not self.snapper:
            return
        snapper = self.snapper
        cancelled = bool(getattr(snapper, "cancelled_sent", False)
                         or getattr(snapper, "_cancelled", False))
        e = self._snap_e
        p = self._snap_p
        skip = self._snap_skip
        start_row = self._snap_start_row
        preserve_long = self._snap_preserve_long
        scope_label = self._snap_scope_label
        scope_kind = self._snap_scope_kind
        range_keys = set(self._snap_range_keys)
        if scope_kind == "reverify":
            # 局所再検証は、結果をJobへ確定せず適用前プランを作る。
            # キャンセル時も含め、開始前の補正状態を維持する。
            self._flush_snap_ui()
            self.snapping = False
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self._snap_start_row = None
            self._snap_preserve_long = False
            self._snap_scope_label = None
            self._snap_range = None
            self._snap_range_keys = set()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self._finish_reverify_result(job, snapper, e, p, skip)
            return
        self._flush_snap_ui()
        self.snapping = False
        self._snap_job = None
        self._snap_e = 0.0
        self._snap_p = 0.0
        self._snap_skip = 0.0
        self._snap_start_row = None
        self._snap_preserve_long = False
        self._snap_scope_label = None
        self._snap_range = None
        self._snap_range_keys = set()
        self.strip.stop_scan()
        self.strip.clear_snap_state()
        # 補正が終わったので、途中経過の解析状態はクリアする。
        # 確定済みの位置そのものは job.vals に残る。
        job.snap_active = None
        job.snap_done = set()

        on_screen = job is self.current_job
        # 補正結果は、Snapper開始時に固定したJobへ必ず書き込む。
        # current_job を参照すると、補正中に別Jobを読み込んだ場合に
        # 結果が別Jobへ混入する。1境界ずつ隣接境界で詰めると、まだ
        # 更新していない隣接境界の古い値に引きずられるため、まず
        # 全結果を書き込んでから順序を保証する。長尺判定・ロゴ固定・
        # 異常判定は、その後の最終値で行う。
        written = []
        for row, col, t in results:
            if scope_kind == "range" and (row, col) not in range_keys:
                # 指定範囲スキャンは範囲内の境界だけを書き換える。
                continue
            if (boundary_is_locked(job, row, col)
                    or boundary_is_excluded(job, row, col)):
                continue
            job.vals[(row, col)] = min(max(float(t), 0.0), job.D)
            written.append((row, col))
        extra_hard = ()
        if scope_kind == "range":
            extra_hard = {key for key in job.vals
                          if key not in range_keys}
        elif start_row is not None:
            extra_hard = {key for key in job.vals
                          if key[0] < start_row
                          or key == (start_row, self.C_S)}
        order_repaired = self._enforce_job_boundary_order(
            job, sync_ui=on_screen, extra_hard=extra_hard)
        if on_screen:
            self.table.blockSignals(True)
            try:
                for row, col in written:
                    if 0 <= row < self.table.rowCount():
                        it = self.table.item(row, col)
                        if it is not None:
                            it.setText(fmt(job.vals[(row, col)]))
            finally:
                self.table.blockSignals(False)
            for row in sorted({row for row, _col in written}):
                self.update_len(row)

        # 長尺設定はユーザーの指定でもある。長尺変更後の部分再検証では
        # 自動判定でフラグを上書きしない。通常の補正（読み込み後）は
        # 従来どおり、検出した話の長さから長尺を判定する。
        longs = []
        long_suspects = []
        if preserve_long:
            longs = [job.episode_label(r) for r in range(job.N) if job.long[r]]
            if on_screen:
                for r in range(job.N):
                    self.update_len(r)
        else:
            # 通常の補正では長尺フラグを検出結果から決め直すため、以降の
            # フラグは自動判定由来になる（ユーザー設定の出所を引き継がない）。
            # ただし中段話のユーザー設定だけは残す。自動判定では中段話を
            # 長尺にできないため、例外として手動で付けた設定を補正の
            # たびに消してしまうと付け直しが必要になる。
            manual_middle = {r for r in job.long_user
                             if not auto_long_allowed(r, job.N)}
            job.long_user.clear()
            job.long_user.update(manual_middle)
            if on_screen:
                self.table.blockSignals(True)
            for r in range(job.N):
                if on_screen:
                    self.update_len(r)
                measured_long = (job.vals.get((r, self.C_E), 0)
                                 - job.vals.get((r, self.C_S), 0)) > e * 1.5
                if r in manual_middle:
                    flag = bool(job.long[r])
                elif r in (getattr(job, "logo_long_rows", None) or ()):
                    # ロゴ間隔で長尺と分かっている話は、終了境界の
                    # 実測が短く出てもフラグを消さない。
                    flag = True
                elif measured_long and auto_long_allowed(r, job.N):
                    flag = True
                else:
                    flag = False
                    if measured_long:
                        # 中段話が長く見えたら長尺ではなく境界ずれ疑い。
                        long_suspects.append(job.episode_label(r))
                job.long[r] = flag
                if on_screen:
                    cell = self.long_cells[r]
                    cb = cell.findChild(AmberCheck)
                    if cb:
                        cb.blockSignals(True)
                        cb.setChecked(flag)
                        cb.blockSignals(False)
                if flag:
                    longs.append(job.episode_label(r))
            if on_screen:
                self.table.blockSignals(False)
        # ロゴで裏付けられた開始位置は、Snapperが確定した値を固定する。
        # ロゴ検出直後の予測値を固定すると、周期ずれを凍結してしまうため。
        logo_locked = self._lock_logo_confirmed_starts(
            job, eligible_keys={(row, col) for row, col, _t in results})
        job.status = "loaded"
        # 診断情報は検出結果とは独立に保存する（UIには表示しない）。
        # FakeSnapperなどdecisionsを持たない実装では何もしない。
        if snapper is not None and hasattr(snapper, "decisions"):
            job.snap_report = list(snapper.decisions)
        # ロゴ対応付けの推定境界と、Snapperの最終結果を診断へ反映する。
        self._update_logo_hypothesis_results(job)
        # Phase 1: 補正結果の異常判定は「報告のみ」。
        # analyze_anomalies は vals / long / manual / locked を変更しない。
        if p <= 0.0:
            # _start_snap を経ないテスト等のフォールバック。
            p = self.period.value() * 60.0
            skip = self.skip.value()
        try:
            job.anomaly_report = analyze_anomalies(
                job, job.snap_report, e, p, skip)
        except Exception as ex:  # noqa: BLE001 - 判定失敗で補正を壊さない
            job.anomaly_report = AnomalyReport(
                global_issues=("analysis_error",),
                global_notes=(
                    f"異常判定を実行できませんでした: {type(ex).__name__}: {ex}",),
                e=float(e or 0.0), p=float(p or 0.0),
                skip=float(skip or 0.0))
        # 補正済み状態・補正箇所数も対象Jobへ保存する（表示中のJobではない）。
        job.snapped = True
        job.snap_hit = hit
        job.snap_scope_start = start_row
        if snapper is not None and hasattr(snapper, "bounds"):
            # 自動検出の対象外にした境界は分母から除く。
            snapper_excluded = set(getattr(snapper, "excluded", None) or ())
            job.snap_scope_total = sum(
                1 for r, c, _t in snapper.bounds
                if (r, c) not in snapper_excluded)
        else:
            job.snap_scope_total = None
        # 安定した予測位置は補正で実際の境界に置き換わったため、
        # 次回以降は現在値を候補として評価すればよい。部分再検証では
        # 対象より前の予測（未処理の長尺変更など）を残す。指定範囲
        # スキャンでは、範囲外の予測位置をそのまま残す。
        if scope_kind == "range":
            job.expected = {k: v for k, v in job.expected.items()
                            if k not in range_keys}
        elif start_row is None:
            job.expected.clear()
        else:
            job.expected = {k: v for k, v in job.expected.items()
                            if k[0] < start_row}
        job.completed_count = 0
        job.progress = 100

        if on_screen:
            self.hide_pending()
            self.snapped = True
            self.snap_hit = hit
            self.completed_count = 0
            self.refresh_strip()
            self.update_specs()
            self._update_sel_info()
            self.progress.setValue(100)
            QTimer.singleShot(350, self.progress.hide)
            jumps = "".join(f" / {job.episode_label(r)}は予測より{d:+.0f}秒ずれていました"
                            for r, d in (snapper.jumps if snapper else []))
            lg = (f" / 長尺と判定: {', '.join(longs)}"
                  if longs and not preserve_long else "")
            if long_suspects and not preserve_long:
                lg += (f" / 長尺とは判定せず境界ずれ疑い: "
                       f"{', '.join(long_suspects)}")
            corrections = (snapper.corrections
                           if snapper is not None
                           and hasattr(snapper, "corrections") else [])
            if corrections:
                worst = max(abs(d) for _r, _c, d in corrections)
                cmp_text = f" / 変更前から{len(corrections)}箇所・最大{worst:.1f}秒調整"
            else:
                cmp_text = ""
            st = snapper.stats if snapper else {"audio": 0, "coarse": 0, "full": 0}
            elapsed = snapper.elapsed if snapper else 0.0
            excluded_here = len(set(
                getattr(snapper, "excluded", None) or ()))
            excl_text = (f" / 除外{excluded_here}箇所" if excluded_here else "")
            order_text = (f" / 順序調整{len(order_repaired)}箇所"
                          if order_repaired else "")
            total = job.snap_scope_total or 0
            if scope_kind == "range":
                scope = scope_label or "指定範囲"
                text = (f"{scope}の{hit}/{total} 箇所を検出しました"
                        f"{cmp_text}{excl_text}{order_text}{jumps}。"
                        "範囲外の境界は変更していません")
            elif start_row is not None:
                if not total:
                    total = max(job.N - start_row, 0) * 2
                scope = scope_label or job.episode_label(start_row)
                text = (f"{scope}以降の{hit}/{total} 箇所を再検証しました"
                        f"{cmp_text}{lg}{order_text}{jumps}。"
                        "▶で前後を確認してください")
            else:
                total = total or job.N * 2
                text = (f"{hit}/{total} 箇所を補正しました{cmp_text}"
                        f"{excl_text}{lg}{order_text}{jumps}。"
                        "▶で前後を確認してください")
            if logo_locked:
                text += f" / ロゴ確定した開始{len(logo_locked)}件を固定"
            report = job.anomaly_report
            if report is not None:
                # 判定の詳細（各話の位置・長さ・候補評価）はツールチップに出す。
                text += f" / {report.summary_text()}"
            needs_review = (report is not None
                            and (report.review_count or report.global_issues))
            if cancelled:
                # 中止時も、確定済みの境界（job.vals）はそのまま保持する。
                # 完了した補正として誤解させない案内にする。
                text = ("境界の補正を中止しました"
                        "（確定済みの境界はそのまま保持しています）")
                needs_review = False
                self.status_text.setToolTip("")
            self.set_status(
                text,
                f"音声{st['audio']}・映像{st['coarse'] + st['full']} / "
                f"{elapsed:.0f}秒",
                "ok" if not (needs_review or cancelled) else "idle")
            if report is not None and not cancelled:
                self.status_text.setToolTip(report.tooltip_text())
        else:
            # 表示中のJob（別Job）のUI・ステータスは変更せず、
            # 補正したJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self.update_chip()
        if on_screen:
            self._sync_job_tab()
        # 現在の補正が終わったので、補正中に追加されたJobの自動補正を開始する。
        self._start_next_queued_snap()
        # 確定した開始位置で、サムネイルとロゴの整合性を更新する。
        if on_screen:
            self._update_thumbnail_checks(job)

    # ---------- split ----------
    def out_dir(self):
        return self.current_job.out_dir

    def open_dir(self):
        if not self.current_job.src:
            return
        d = self.current_job.out_dir
        subprocess.Popen(["xdg-open", str(d if d.exists() else self.current_job.src.parent)])

    def toggle_run(self):
        if self.worker and self.worker.isRunning():
            # 表示中のJobの分割なら中止。別Jobの分割中は開始も中止もできない。
            if self._work_job is None or self._work_job is self.current_job:
                self.worker.cancel()
            else:
                self.set_status("ほかのJobを分割中です。完了までお待ちください", "", "idle")
            return
        if self.running:
            return
        job = self.current_job
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは分割できません", "", "idle")
            return
        # このJobの補正（自動ロゴ検出・Snapper）が実行中・待機中なら、
        # 補正の完了を待たず、中止して分割を優先する（補正をしなくても
        # 分割できるようにするための経路）。
        own_correction = self._job_correction_pending(job)
        if own_correction:
            self._cancel_correction_for_job(job, for_split=True)
            if self._job_correction_pending(job):
                # 実行中の補正は協調的に停止する。停止後に分割を開始する。
                self._split_after_cancel_job = job
                self.set_status(
                    "補正を中止しています。中止後に分割します…", "中止中", "ok")
                self._update_lock()
                return
        if self._other_processing_busy(job):
            if own_correction:
                # このJobの補正は取り消した。ほかのJobの処理が終わり次第
                # 分割を開始する。
                self._split_after_cancel_job = job
                self.set_status(
                    "補正を中止しました。ほかのJobの処理が終わると分割します",
                    "分割待ち", "idle")
                self._update_lock()
                # 待機中の要求だけが残っている場合は、ここで分割を開始できる。
                self._start_next_queued_snap()
                return
            self.set_status(
                "ほかのJobの処理中は分割を開始できません。完了までお待ちください",
                "", "idle")
            return
        self._start_split(job)

    def _start_split(self, job=None):
        """選択した話の分割を開始する。

        補正の中止・排他制御は呼び出し側で済ませている。開始できない
        場合（話が選ばれていない・時刻が不正など）はFalseを返す。
        """
        job = job or self.current_job
        if (self._long_reverify is not None
                and self._long_reverify[0] is job):
            # 分割開始後に境界を変える予約は残さない。
            self._long_reverify = None
            self._long_reverify_timer.stop()
        if (self.running or self.snapping or self._logo_busy()
                or self._cleanup_running
                or (self.snapper is not None and self.snapper.isRunning())):
            self.set_status("処理中は分割を開始できません", "", "idle")
            return False
        jobs = job.get_work_jobs()
        if not jobs:
            self.set_status("分割する話が選択されていません", "", "idle")
            return False
        # Validate job times
        for r in range(job.N):
            if not job.checked[r]:
                continue
            s_, e_ = job.vals.get((r, self.C_S), 0.0), job.vals.get((r, self.C_E), 0.0)
            if e_ <= s_:
                self.set_status(
                    f"{job.episode_label(r)}: 終了が開始より前です",
                    "", "alert")
                return False
            if r + 1 < job.N and job.checked[r + 1]:
                next_s = job.vals.get((r + 1, self.C_S), 0.0)
                if e_ > next_s:
                    self.set_status(
                        f"{job.episode_label(r)} の終了が"
                        f"{job.episode_label(r + 1)} の開始より後です",
                        "", "alert")
                    return False
        job.out_dir.mkdir(exist_ok=True)
        # 実行対象・進捗はJob側へ固定し、表示を切り替えても参照先を変えない。
        job.job_rows = [r for r in range(job.N) if job.checked[r]]
        job.job_index = 0
        job.progress = 0
        self._work_job = job
        job.last_jobs = jobs
        self.running = True
        job.status = "running"
        job.completed_count = 0
        self.hide_pending()
        self.invalidate_result()
        self._update_lock()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.show()
        self._set_progress_visible(True)
        self.strip.set_progress(0.0, job.job_rows)
        self.set_status(f"(1/{len(jobs)}) {jobs[0][2].name}", "0%", "ok")
        self.update_chip()
        self._sync_job_tab()
        # 実際に分割する境界を、完了時の学習イベント用に固定する。
        # 記録の失敗で分割自体を止めない。
        try:
            import logo_learning
            self._split_snapshot = logo_learning.make_split_snapshot(job)
        except Exception:  # noqa: BLE001
            LOG.exception("failed to create split learning snapshot")
            self._split_snapshot = None
        self.worker = Worker(job.src, jobs, not self.noover.isChecked())
        self.worker.progress.connect(self.on_progress)
        self.worker.done.connect(self.on_done)
        self.worker.start()
        return True

    def on_progress(self, pct, text):
        """Workerの進捗を、実行対象Jobへ保存し、表示中の場合だけUIへ反映する。"""
        job = self._work_job
        if job is None or not self.running:
            return
        job.progress = pct
        m = re.match(r"^\((\d+)/(\d+)\)", text)
        if m:
            job.job_index = int(m.group(1))
        if job is not self.current_job:
            # 別Jobを表示中は、表示中の進捗・ステータスを変更しない。
            return
        self.progress.setValue(pct)
        self.progress.show()
        self.set_status(text, f"{pct}%", "ok")
        self.strip.set_progress(pct / 100.0, job.job_rows)
        self.update_chip()

    def on_done(self, text, ok, skip, fail):
        # 保留スナップショットは最初に取り出し、どの経路でも残さない。
        split_snapshot = self._split_snapshot
        self._split_snapshot = None
        # 結果の保存先は実行開始時に固定したJob（current_jobに依存しない）。
        job = self._work_job or self.current_job
        worker = self.worker
        jobs = worker.jobs if worker is not None else []
        self.running = False
        job.last_jobs = jobs
        clean = (worker is not None and not worker.cancelled and fail == 0
                 and ok + skip == len(jobs) == job.N)
        self.last_clean = clean
        job.clean = clean
        # 全話が失敗なく分割できた場合だけ、最終境界を学習イベントへ残す。
        # 一部分割・キャンセル・失敗では記録しない。
        try:
            import logo_learning
            if logo_learning.should_record_final(
                    split_snapshot, job, clean):
                event = logo_learning.build_final_event(split_snapshot)
                logo_learning.append_final_event(event)
        except Exception:  # noqa: BLE001 - 記録失敗で完了処理を止めない
            LOG.exception("failed to record final learning event")
        job.completed_count = ok if text.startswith("完了") else 0
        job.progress = 100 if text.startswith("完了") else 0
        job.status = "completed" if text.startswith("完了") else "loaded"
        on_screen = job is self.current_job
        if on_screen:
            # 表示中のJobの完了・中止だけを画面へ反映する。
            self.progress.setValue(job.progress)
            if not text.startswith("完了"):
                self._set_progress_visible(False)
                self.progress.hide()
                self.strip.clear_progress()
            else:
                self.strip.finish_progress(job.job_rows)
        else:
            # 別Jobを表示中は、その画面の進捗・ステータスを変更せず、
            # 完了したJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)
        self._work_job = None
        self._update_lock()
        if on_screen:
            self.set_status(text, f"{job.title}/ に出力",
                            "ok" if text.startswith("完了") else "idle")
        self.update_chip()
        self._sync_job_tab()
        # Worker終了後に、待機中の自動補正があれば開始する（通常は空）。
        self._start_next_queued_snap()
        try:
            name = job.title or (job.src.name if job.src else "Job")
            subprocess.Popen(["notify-send", f"AT-X Splitter — {name}", text])
        except OSError:
            pass

    # ---------- manual edit / selection ----------
    def preview(self, row, col):
        if not self.current_job.src or row not in range(self.table.rowCount()):
            return
        self.select_row(row)
        pv = self.preview_spin.value()
        t = self.current_job.vals.get((row, col), 0.0)
        subprocess.Popen(["mpv", f"--start={max(0, t - pv):.3f}", f"--length={pv * 2}",
                          "--hwdec=auto", "--osd-level=3", "--osd-fractions", str(self.current_job.src)])

    # ---------- cleanup ----------
    def _cleanup_pending_jobs(self):
        """片付け対象のJob（元動画が登録され、まだ片付けていないJob）。"""
        return [j for j in self.job_manager.all()
                if j.src is not None and j.cleanup_state != "done"]

    @staticmethod
    def _job_label(job):
        """結果表示用のJob名。"""
        if job.title:
            return job.title
        if job.src:
            return job.src.name
        return "不明なジョブ"

    def _cleanup_readiness(self):
        """一括片付けの実行可否と、ボタンに表示する説明を返す。

        current_job は参照せず、JobManagerに登録されている全Jobの状態で
        判定する。全Jobの分割が正常完了していない場合は実行できない。
        """
        if self._cleanup_running:
            return False, "片付け処理中です"
        loaded = [j for j in self.job_manager.all() if j.src is not None]
        if not loaded:
            return False, "片付けるジョブがありません"
        pending = self._cleanup_pending_jobs()
        if not pending:
            return False, "すべてのジョブを片付け済みです"
        # Worker/Snapperの状態フラグとJobの状態で判定する。QThread の終了
        # 直後は isRunning() が一時的に True のままになるため、ここでは
        # 使わない（分割終了直後にボタンが誤って無効にならないようにする）。
        if (self.running or self.snapping or self._snap_queue
                or self._logo_busy() or self._logo_queue):
            return False, "処理中のジョブがあるため実行できません"
        if any(j.status in ("snapping", "reverify", "running", "snap_pending")
               for j in pending):
            return False, "処理中のジョブがあるため実行できません"
        if any(getattr(j, "reverify_plan", None) is not None for j in pending):
            return False, "再検証結果が未確認のジョブがあります"
        if any(not j.clean or not j.last_jobs for j in pending):
            return False, "全話の分割が完了していないジョブがあります"
        return True, f"{len(pending)}件のジョブをまとめて片付けられます"

    def _refresh_cleanup_state(self):
        """一括片付けボタンの有効・無効と注記をJobの状態から更新する。"""
        ready, note = self._cleanup_readiness()
        self.cleanup_btn.setEnabled(ready)
        self.cleanup_note.setText(note)

    def _validate_cleanup_job(self, job):
        """1件のJobの分割結果を検証し、移動計画を返す。

        Returns:
            (moves, error): moves は [(出力Path, 移動先Path), ...]。
            検証に失敗した場合は moves=None と理由を返す。
        """
        if job.src is None or not job.last_jobs:
            return None, "分割結果がありません"
        dst_dir = job.src.parent
        moves = []
        seen = set()
        for s_, e_, out in job.last_jobs:
            if not out.exists() or out.stat().st_size == 0:
                return None, f"出力が見つかりません: {out.name}"
            try:
                if abs(probe(out) - (e_ - s_)) > 10:
                    return None, f"{out.name} の長さが想定と違います"
            except Exception:
                return None, f"{out.name} を読み取れません"
            dst = dst_dir / out.name
            if dst in seen:
                return None, f"移動先の名前が重複しています: {out.name}"
            if dst.exists():
                return None, f"移動先に同名のファイルがあるため中止: {out.name}"
            seen.add(dst)
            moves.append((out, dst))
        return moves, ""

    def _execute_cleanup_job(self, job, moves):
        """1件のJobの分割ファイルを移動し、成功時のみ元動画をゴミ箱へ移す。

        ほかのJobの結果に影響しないよう、例外は呼び出し側へ漏らさず
        Job単位の結果として返す。
        """
        moved = 0
        try:
            for out, dst in moves:
                shutil.move(str(out), str(dst))
                moved += 1
        except Exception as ex:
            return False, f"{moved}/{len(moves)}件の移動に失敗: {ex}"
        try:
            out_dir = job.out_dir
            if out_dir.exists() and not any(out_dir.iterdir()):
                out_dir.rmdir()
        except OSError:
            pass
        try:
            src = job.src
            if not src.exists():
                return True, f"{moved}件移動しました（元動画は既に存在しません）"
            trashed = QFile(str(src)).moveToTrash()
        except Exception as ex:
            return False, f"{moved}件移動しましたが、元動画を削除できません: {ex}"
        if not trashed:
            return False, (f"{moved}件移動しましたが、元動画をゴミ箱へ移せませんでした"
                           "（元動画は残しました）")
        return True, f"{moved}件移動し、元動画をゴミ箱へ入れました"

    @staticmethod
    def _record_precheck_results(results):
        """事前確認で失敗したJobの結果をJobへ記録する。"""
        for r in results:
            r["job"].cleanup_state = "failed"
            r["job"].cleanup_message = r["message"]

    def _show_cleanup_results(self, results):
        """全ジョブの片付け結果を、成功・失敗を区別して表示する。"""
        ok = [r for r in results if r["ok"]]
        ng = [r for r in results if not r["ok"]]
        lines = ["【成功】"]
        if ok:
            lines.extend(f"・{self._job_label(r['job'])}: {r['message']}" for r in ok)
        else:
            lines.append("・なし")
        lines.append("")
        lines.append("【失敗】")
        if ng:
            lines.extend(f"・{self._job_label(r['job'])}: {r['message']}" for r in ng)
        else:
            lines.append("・なし")
        dlg = ConfirmDialog(self, "片付け結果",
                            f"成功 {len(ok)}件 / 失敗 {len(ng)}件",
                            "\n".join(lines), confirm="閉じる")
        dlg.cancel_btn.hide()
        dlg.exec()

    def move_and_delete(self):
        """JobManagerに登録されている全ジョブを対象に片付けを行う。

        表示中のJob（current_job）は対象の決定に使用しない。対象は開始時に
        固定し、1件の失敗で残りの結果が失われないようJob単位で処理する。
        """
        if self._cleanup_running:
            self.set_status("片付け処理は実行中です", "", "idle")
            return
        ready, note = self._cleanup_readiness()
        if not ready:
            self.set_status(note, "", "idle")
            self._refresh_cleanup_state()
            return

        targets = self._cleanup_pending_jobs()
        results = []
        self._cleanup_running = True
        try:
            self._update_lock()
            validated = []
            planned = {}
            for job in targets:
                try:
                    moves, error = self._validate_cleanup_job(job)
                except Exception as ex:
                    moves, error = None, f"事前確認に失敗: {ex}"
                if moves is None:
                    results.append({"job": job, "ok": False, "message": error})
                    continue
                conflict = ""
                for _out, dst in moves:
                    if dst in planned:
                        conflict = f"移動先が他のジョブと重複しています: {dst.name}"
                        break
                if conflict:
                    results.append({"job": job, "ok": False, "message": conflict})
                    continue
                for _out, dst in moves:
                    planned[dst] = job
                validated.append((job, moves))

            if validated:
                total_moves = sum(len(m) for _, m in validated)
                moves_ui = [(str(out), str(dst))
                            for _, moves in validated for out, dst in moves]
                deletes_ui = [(str(job.src), "ゴミ箱へ") for job, _ in validated]
                extra = ""
                if results:
                    extra = (f"{len(results)}件のジョブは事前確認で失敗したため、"
                             "今回の移動・削除の対象外です。")
                dlg = ConfirmDialog(
                    self, "全ジョブの元動画を片づけますか？",
                    f"{len(validated)}件のジョブの分割ファイル{total_moves}個を録画フォルダへ移し、"
                    f"元動画{len(validated)}個をゴミ箱へ入れます。",
                    "", note=extra, moves=moves_ui, deletes=deletes_ui)
                if dlg.exec() != QDialog.Accepted:
                    self.set_status("片付けを中止しました", "", "idle")
                    return
                self._record_precheck_results(results)
                for job, moves in validated:
                    try:
                        ok, message = self._execute_cleanup_job(job, moves)
                    except Exception as ex:
                        ok, message = False, f"予期しないエラー: {ex}"
                    job.cleanup_state = "done" if ok else "failed"
                    job.cleanup_message = message
                    results.append({"job": job, "ok": ok, "message": message})
            else:
                # 移動できるJobがない場合も、事前確認の失敗結果を記録する。
                self._record_precheck_results(results)
        finally:
            self._cleanup_running = False
            self._update_lock()

        self.last_cleanup_results = results
        ok_n = sum(1 for r in results if r["ok"])
        ng_n = len(results) - ok_n
        self.set_status(f"片付け完了: 成功 {ok_n}件 / 失敗 {ng_n}件",
                        f"{len(results)}件のジョブ",
                        "ok" if ng_n == 0 else "alert")
        self._show_cleanup_results(results)

    def _reset_to_empty(self, note=""):
        # Reset the Job's data in place while preserving its identity, its ID,
        # and its registration in JobManager. The Job must not be removed or
        # have its ID cleared here, or references held by JobManager (and the
        # job list) would be lost.
        job = self.current_job
        # このJobが補正待ちなら、リセット後に実行されないようキューから外す。
        self._remove_queued_snap(job)
        # 自動ロゴ検出の待機・実行も、このJobが対象なら中止する。
        self._remove_queued_auto_logo(job)
        if self._logo_skip_auto_snap_job is job:
            self._logo_skip_auto_snap_job = None
        if self._split_after_cancel_job is job:
            self._split_after_cancel_job = None
        if self._logo_job is job:
            if self.logo_thread is not None and self.logo_thread.isRunning():
                self.logo_thread.requestInterruption()
            self._logo_auto = False
            self._logo_snap_e = 0.0
        self._clear_snap_ui_pending()

        job.src = None
        job.title = ""
        job.season = 1
        job.first = 1
        job.N = 1
        job.D = 0.0
        job.checked = [True]
        job.long = [False]
        job.vals = {}
        job.expected = {}
        job.manual = set()
        job.locked = set()
        job.excluded = set()
        job.scan_range = None
        job.snap_candidates = {}
        job.status = "empty"
        job.last_jobs = []
        job.clean = False
        job.cleanup_state = "pending"
        job.cleanup_message = ""
        job.snapped = False
        job.snap_hit = 0
        job.snap_done = set()
        job.snap_active = None
        job.snap_scope_start = None
        job.snap_scope_total = None
        job.snap_report = []
        job.snap_profile = None
        job.logo_scan_state = "none"
        job.logo_scan_info = {}
        job.logo_occurrences = []
        job.logo_hypotheses = {}
        job.logo_confirmed_starts = {}
        job.thumbnail_checks = {}
        job.thumbnail_probe_results = {}
        job.thumbnail_probe_done = set()
        job.long_user = set()
        job.anomaly_report = None
        job.reverify_plan = None
        job.completed_count = 0
        job.progress = 0
        job.job_rows = []
        job.job_index = 0
        if self._long_reverify is not None and self._long_reverify[0] is job:
            self._long_reverify = None
            self._long_reverify_timer.stop()

        self.table.clearContents()
        self.table.setRowCount(0)
        self.check_cells = []
        self.long_cells = []
        self.pending = None
        self.completed_count = 0
        self.snapped = False
        self.snap_hit = 0
        # 実行中処理の状態は、対象がこのJobのときだけ解除する。
        # ほかのJobの補正・分割中にこのJobをリセットしても継続させる。
        if self._snap_job is job:
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self.snapping = False
            self._clear_reverify_run_state()
            if self.snapper is not None and self.snapper.isRunning():
                self.snapper.requestCancel()
        if self._work_job is job:
            self._work_job = None
            self.running = False
        self.last_jobs = None
        self.last_clean = False
        self.chip.hide()
        self.empty_page.set_error("")
        self.stack.setCurrentWidget(self.empty_page)
        self.progress.hide()
        self.strip.clear_snap_state()
        # リセットしたJobのサムネイル取得・追加調査を止め、表示も残さない。
        self._abort_thumbnail_probes()
        self.thumbs.clear()
        self.setWindowTitle(f"AT-X Splitter {VERSION}")
        self.set_empty_note(note or "mp4 / mkv / ts　ドラッグ＆ドロップ対応")
        self._refresh_job_list()
        # リセットで実行中スレッドが解放された場合に備え、待機中の補正を進める。
        self._start_next_queued_snap()

    def set_empty_note(self, text):
        # DropCard の注記行を一時的なメッセージに使う
        note = self.empty_page.card.findChildren(QLabel, "emptyNote")
        if note:
            note[0].setText(text)

    def confirm(self, title, body, target, confirm="実行"):
        dlg = ConfirmDialog(self, title, body, target, confirm=confirm)
        return dlg.exec() == QDialog.Accepted

    def show_about(self):
        """バージョン情報と著作権情報を表示するダイアログ"""
        dlg = QDialog(self)
        dlg.setWindowTitle("About")
        dlg.setModal(True)
        dlg.setFixedSize(360, 240)
        dlg.setAccessibleName("バージョン情報ダイアログ")
        dlg.setAccessibleDescription("アプリケーションのバージョン情報と著作権情報を表示します")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(12)

        # タイトル
        title = QLabel("AT-X Splitter")
        title.setFont(ui_font(16, QFont.Weight.DemiBold))
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("aboutTitle")
        title.setAccessibleName("ブランド名")
        lay.addWidget(title)

        # バージョン
        ver = QLabel(f"{VERSION}")
        ver.setFont(mono_font(11))
        ver.setAlignment(Qt.AlignCenter)
        ver.setObjectName("aboutVersion")
        ver.setAccessibleName("バージョン")
        lay.addWidget(ver)

        # 説明
        desc = QLabel("連結録画のアニメを自動的に分割するツール\nffmpeg + mpv / PySide6 製")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignCenter)
        desc.setAccessibleName("アプリケーションの説明")
        lay.addWidget(desc)

        # 著作権
        copyright = QLabel("© 2026 massango")
        copyright.setAlignment(Qt.AlignCenter)
        copyright.setAccessibleName("著作権情報")
        lay.addWidget(copyright, stretch=1)

        dlg.setLayout(lay)
        dlg.exec()

    def closeEvent(self, e):
        """安全な終了処理"""
        # 既に終了処理中なら無視
        if self._is_shutting_down:
            e.ignore()
            return
        self._is_shutting_down = True
        # 長尺変更後の再検証予約と、画面更新の保留分を破棄する。
        self._long_reverify = None
        self._long_reverify_timer.stop()
        self._snap_ui_timer.stop()
        # 待機中の自動ロゴ検出・自動補正は開始しない（終了処理を優先）。
        self._logo_queue.clear()
        self._logo_skip_auto_snap_job = None
        self._split_after_cancel_job = None

        # 新しい処理を開始できないようにロック
        self._update_lock()

        # Workerの中止要求
        if self.worker and self.worker.isRunning():
            self.set_status("中止を開始しています…", "", "ok")
            self.worker.cancel()
            if not self.worker.wait(4000):  # 4秒待機
                # Workerのcancel()は内部でterminate/killを行う
                pass

        # Snapperの中止要求（協調的停止 + プロセスのterminate）
        if self.snapper and self.snapper.isRunning():
            self.set_status("境界検出の中止を開始しています…", "", "ok")
            self.snapper.requestCancel()  # これで内部のプロセスもterminateされる
            if not self.snapper.wait(6000):  # 6秒待機（プロセスのクリーンアップに少し余裕）
                # 協調的停止が不十分だった場合
                # Snapperのrun()内で_stop_all_processes()が呼ばれるので、
                # ここでは単なる報告に留める
                pass

        # AT-Xロゴ検出の中止要求（ffmpegは中止要求後0.2秒以内に停止する）
        if self.logo_thread is not None and self.logo_thread.isRunning():
            self.set_status("AT-Xロゴ検出の中止を開始しています…", "", "ok")
            self.logo_thread.requestInterruption()
            self.logo_thread.wait(5000)

        # サムネイル周辺の追加調査も中止する（待機中の予約は破棄する）。
        self._abort_thumbnail_probes(wait=5.0)

        # すべてのスレッドが終了したか確認
        if self.worker and self.worker.isRunning():
            self.set_status("Workerが終了できませんでした", "", "alert")
        if self.snapper and self.snapper.isRunning():
            self.set_status("Snapperが終了できませんでした", "", "alert")
        if self.logo_thread is not None and self.logo_thread.isRunning():
            self.set_status("AT-Xロゴ検出が終了できませんでした", "", "alert")
        probe_running = (self._thumb_probe_thread is not None
                         and self._thumb_probe_thread.isRunning())
        if probe_running:
            self.set_status("サムネイル周辺の追加調査が終了できませんでした",
                            "", "alert")

        # スレッドがまだ走っていれば、強制的に終了はせずウィンドウは閉じない
        if (self.worker and self.worker.isRunning()) or \
           (self.snapper and self.snapper.isRunning()) or \
           (self.logo_thread is not None and self.logo_thread.isRunning()) or \
           probe_running:
            self._is_shutting_down = False
            e.ignore()
            return

        # サムネイル取得スレッドとffmpegを止める。
        self.thumbs.shutdown()

        # クリーンな終了
        super().closeEvent(e)


def main():
    import signal

    # ロゴ検出の自動実行・評価への寄与を確認したい場合は、環境変数
    # ATX_LOG_LEVEL=INFO（または DEBUG）で標準エラーへログを出す。
    log_level = os.environ.get("ATX_LOG_LEVEL", "").strip().upper()
    if log_level:
        logging.basicConfig(
            level=getattr(logging, log_level, logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # シグナルハンドラ用のコンテナ（クロージャーのため）
    sigint_window = [None]
    sigint_app = [None]

    def handle_sigint(signum, frame):
        """SIGINT（Ctrl+C）を遅延処理としてキューに入れる"""
        # 信号ハンドラ内ではQt処理を直接行わない
        # メインスレッドのイベントループで処理させるため timer をセット
        app = sigint_app[0]
        win = sigint_window[0]
        if app and win:
            QTimer.singleShot(0, lambda: win.close() if not win._is_shutting_down else None)

    app = QApplication(sys.argv)
    sigint_app[0] = app
    app.setStyle("Fusion")
    load_fonts()
    app.setFont(ui_font(13))
    apply_theme_palette(load_theme_pref())
    app.setStyleSheet(build_qss())
    app.setPalette(build_palette())

    w = Win()
    sigint_window[0] = w
    w.show()
    if len(sys.argv) > 1:
        w.load(Path(sys.argv[1]))

    # SIGINTハンドラの設定（ウィンドウ作成後）
    signal.signal(signal.SIGINT, handle_sigint)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
