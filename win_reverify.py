#!/usr/bin/env python3
"""テーマ・状態表示・操作ロックと局所再検証。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

from PySide6.QtCore import QPoint
from PySide6.QtGui import (
    QBrush,
    QIcon,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from boundary_analysis import (
    _reverify_fingerprint,
    build_reverify_plan,
    format_reverify_plan,
    reverify_keys_for_rows,
    reverify_target_rows,
)
from boundary_candidates import (
    BoundaryCandidate,
    merge_candidate_lists,
)
from boundary_logic import boundary_is_locked
import theme
from theme import (
    THEMES,
    apply_theme_palette,
    build_palette,
    build_qss,
    mono_font,
    qcol,
    repolish,
    save_theme_pref,
)
from time_utils import fmt
from ui_widgets import (
    AmberCheck,
    brand_pixmap,
    make_icon,
    theme_icon,
)


class WinReverifyMixin:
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
        if hasattr(self, "review_prev_btn"):
            self.review_prev_btn.setEnabled(bool(review_rows))
            self.review_next_btn.setEnabled(bool(review_rows))
            label = f"要確認 {len(review_rows)}話" if review_rows else "要確認なし"
            self.review_prev_btn.setToolTip(
                f"{label}。前の要確認の話へ移動します（Shift+N）")
            self.review_next_btn.setToolTip(
                f"{label}。次の要確認の話へ移動します（N）")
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
