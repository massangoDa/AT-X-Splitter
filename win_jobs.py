#!/usr/bin/env python3
"""Jobタブ、ファイル読み込み、表示Jobの復元と設定変更。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog
from boundary_logic import auto_period
from job import Job
from pathlib import Path
from thumbnail_service import ProbeTask
from win_common import NAME_RE


class WinJobsMixin:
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
