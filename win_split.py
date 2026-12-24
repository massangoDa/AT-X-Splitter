#!/usr/bin/env python3
"""分割実行、片付け、初期化、終了処理。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from PySide6.QtCore import (
    QFile,
    Qt,
)
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)
from split_worker import Worker
from theme import (
    mono_font,
    ui_font,
)
from thumbnail_service import probe
from ui_widgets import ConfirmDialog
from win_common import (
    LOG,
    VERSION,
)


class WinSplitMixin:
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
        job.auto_snapshot = None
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
        if hasattr(self, "end_thumbs"):
            self.end_thumbs.clear()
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
        dlg.setFixedSize(540, 600)
        dlg.setAccessibleName("バージョン情報ダイアログ")
        dlg.setAccessibleDescription("アプリケーションのバージョン情報と著作権情報を表示します")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(10)

        title = QLabel("AT-X Splitter")
        title.setFont(ui_font(20, QFont.Weight.DemiBold))
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("aboutTitle")
        title.setAccessibleName("ブランド名")
        lay.addWidget(title)

        ver = QLabel(f"{VERSION}")
        ver.setFont(mono_font(11))
        ver.setAlignment(Qt.AlignCenter)
        ver.setObjectName("aboutVersion")
        ver.setAccessibleName("バージョン")
        lay.addWidget(ver)

        desc = QLabel(
            "AT-Xの一挙放送などを録画した長い動画ファイルを、"
            "話ごとに分割するためのツールです。")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignCenter)
        desc.setAccessibleName("アプリケーションの説明")
        lay.addWidget(desc)

        features = QLabel(
            "・話の冒頭に表示されるAT-Xロゴの列を、順序と間隔で各話へ対応付け\n"
            "・初回長尺、最終話長尺、周期混在、ロゴなし作品にも対応\n"
            "・黒フレーム、無音、場面転換、音声変化も境界の証拠として評価\n"
            "・自信が持てない話だけを「要確認」として、サムネイルで確認\n"
            "・分割はffmpegのストリームコピー。再エンコードはしません")
        features.setWordWrap(True)
        features.setAccessibleName("主な機能")
        lay.addWidget(features)

        usage = QLabel(
            "入力ファイル名は「作品名 - S02E01-E12.mp4」の形式にしてください。"
            "ロゴ検出に使う参照画像は同梱していないため、"
            "「ロゴ参照画像を作成」から自分の録画で作成してください。")
        usage.setWordWrap(True)
        usage.setAccessibleName("使い方の要点")
        lay.addWidget(usage)

        link = QLabel(
            '<a style="color:#e8b84b" '
            'href="https://github.com/massangoDa/AT-X-Splitter">'
            "github.com/massangoDa/AT-X-Splitter</a>")
        link.setAlignment(Qt.AlignCenter)
        link.setOpenExternalLinks(True)
        link.setAccessibleName("GitHubリポジトリ")
        lay.addWidget(link)

        note = QLabel(
            "AT-X公式のツールではありません。"
            "分割結果は、必ず分割前に確認してください。")
        note.setWordWrap(True)
        note.setAlignment(Qt.AlignCenter)
        note.setAccessibleName("注意")
        lay.addWidget(note)

        copyright = QLabel(
            "© 2026 massango\n"
            "MIT License\n"
            "PySide6 / Qt、NumPy、Pillow、ffmpeg、mpv を使用しています。"
            "各ライブラリはそれぞれのライセンスに従います。")
        copyright.setWordWrap(True)
        copyright.setAlignment(Qt.AlignCenter)
        copyright.setAccessibleName("著作権とライセンス情報")
        lay.addWidget(copyright, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("閉じる")
        close_btn.setObjectName("snapBtn")
        close_btn.setFixedHeight(34)
        close_btn.setMinimumWidth(110)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(close_btn)
        btn_row.addStretch(1)
        lay.addLayout(btn_row)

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
        if hasattr(self, "end_thumbs"):
            self.end_thumbs.shutdown()

        # クリーンな終了
        super().closeEvent(e)
