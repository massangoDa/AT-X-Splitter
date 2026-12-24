#!/usr/bin/env python3
"""AT-X 連結アニメ分割ツール (ffmpeg + mpv / PySide6)

pacman -S pyside6 ffmpeg mpv
python atx.py [ファイル]   ← ウィンドウへドロップでもOK

GUI: フィルムの接ぎ台 (splice bench) をモチーフにした作業画面。
     話の並びをフィルム帯で見渡し、境界の補正と分割を一画面で行う。
"""
import logging
import os
import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
)

from job import Job
from job_manager import JobManager
from theme import (
    active_theme,
    apply_theme_palette,
    build_palette,
    build_qss,
    load_fonts,
    load_theme_pref,
    ui_font,
)
from thumbnail_service import ProbeSignals
from ui_widgets import brand_pixmap
from win_boundaries import WinBoundariesMixin
from win_common import VERSION, SnapRequest
from win_correction import WinCorrectionMixin
from win_jobs import WinJobsMixin
from win_logo_ref import WinLogoRefMixin
from win_reverify import WinReverifyMixin
from win_split import WinSplitMixin
from win_ui import WinUiMixin


class Win(
    WinUiMixin,
    WinJobsMixin,
    WinBoundariesMixin,
    WinReverifyMixin,
    WinCorrectionMixin,
    WinLogoRefMixin,
    WinSplitMixin,
    QMainWindow,
):
    C_CHK, C_EP, C_NAME, C_S, C_E, C_LEN, C_LONG = range(7)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setWindowTitle(f"AT-X Splitter {VERSION}")
        self.resize(1160, 840)
        self.setMinimumSize(1040, 800)
        self.setWindowIcon(QIcon(brand_pixmap(64)))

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
        self._logo_last_label = ""     # 直近のロゴ検出進捗ラベル
        self._logo_last_pct = 0        # 直近のロゴ検出進捗（%）
        self._logo_progress_timer = None  # 経過時間表示の更新タイマー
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
        self._refresh_job_list()
        self._wire()
        self._setup_shortcuts()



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
