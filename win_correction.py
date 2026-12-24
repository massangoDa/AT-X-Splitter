#!/usr/bin/env python3
"""自動補正キュー、ロゴ検出、Snapper実行と結果反映。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

import time
from PySide6.QtCore import QTimer
from boundary_analysis import (
    AnomalyReport,
    analyze_anomalies,
    auto_long_allowed,
    boundary_before,
    make_reverify_profile,
    reverify_keys_for_rows,
    reverify_target_rows,
)
from boundary_candidates import merge_candidate_lists
from boundary_logic import (
    COL_END,
    COL_START,
    boundary_is_excluded,
    boundary_is_locked,
    normalize_scan_range,
    seed_expected_values,
)
from logo_mapping import (
    apply_logo_scan,
    confirmed_logo_starts,
    logo_scan_windows,
    map_logo_occurrences,
)
from logo_detection import logo_ref_exists
from logo_threads import LogoScanThread
from snapper import Snapper
from time_utils import fmt
from ui_widgets import AmberCheck
from win_common import (
    LOGO_LOG,
    SnapRequest,
)


class WinCorrectionMixin:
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
                and not snapper.result_sent
                and not snapper.failed_sent):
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
            occurrences = list(job.logo_occurrences)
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
                                        job.long_user
                                        or ())):
                                job.long[row] = True
                except Exception:  # noqa: BLE001 - 補正自体は止めない
                    LOGO_LOG.exception(
                        "logo remap before snap failed: job=%s",
                        job.title)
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
                          | set(job.logo_long_rows)),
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
        for key, cands in (job.snap_candidates).items():
            if key not in bound_keys:
                continue
            items = [(float(c.pos),
                      float(c.logo))
                     for c in (cands or ())
                     if float(c.logo) > 0.0]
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
        for key, hyp in (job.logo_hypotheses).items():
            if key not in bound_keys:
                continue
            if (key in (job.manual)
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
                            job.long_user):
                        job.long[row] = True
        if self._snap_scope_kind != "reverify":
            confirmed_starts = confirmed_logo_starts(
                job.logo_hypotheses, bound_keys,
                protected=(set(job.manual)
                           | locked | excluded))
            if confirmed_starts:
                snapper_kwargs["confirmed_starts"] = confirmed_starts
                LOGO_LOG.info(
                    "snapper skips logo-confirmed starts: job=%s count=%d",
                    self._job_label(job), len(confirmed_starts))
        if logo_expected:
            snapper_kwargs["logo_expected"] = logo_expected
            LOGO_LOG.info(
                "snapper receives logo-first search centers: job=%s "
                "boundaries=%d", self._job_label(job),
                len(logo_expected))
            if self._snap_scope_kind != "reverify":
                # boundsの既存候補は固定済み。表示・現在値だけをロゴ
                # 推定へ寄せ、補正途中で長尺話が30分・次話が0秒に
                # 見える状態を作らない。中止しても推定位置が残る。
                seeded = seed_expected_values(
                    job.vals, logo_expected, duration=job.D)
                if seeded and job is self.current_job:
                    self._enforce_job_boundary_order(job, sync_ui=True)
                    self.refresh_strip()
                    self._update_sel_info()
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
        profile = job.snap_profile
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
            candidates_sig = self.snapper.boundary_candidates
            if candidates_sig is not None:
                candidates_sig.connect(self.on_snap_candidates)
            self.snapper.finished.connect(self._on_snapper_finished)
            # テスト用のFakeなどfailedを持たないSnapperも許容する。
            failed = self.snapper.failed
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
        if job.logo_scan_state != "none":
            return False
        if not logo_ref_exists():
            # 参照画像が無ければロゴ検出は行わず、通常の境界補正へ進む。
            # 作成への案内は初回画面とサイドバーに出ている。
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
        self._logo_last_label = "開始しています"
        self._logo_last_pct = 0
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
        # 進捗が次の完了まで動かない間も、経過時間で生きていることが
        # 分かるようにする（窓確認や全体走査の1区画は数十秒かかる）。
        if self._logo_progress_timer is None:
            self._logo_progress_timer = QTimer(self)
            self._logo_progress_timer.setInterval(1000)
            self._logo_progress_timer.timeout.connect(
                self._tick_logo_progress)
        self._logo_progress_timer.start()
        try:
            thread.start()
        except Exception as ex:  # noqa: BLE001
            self.logo_scanning = False
            if self._logo_progress_timer is not None:
                self._logo_progress_timer.stop()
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
        if not logo_ref_exists():
            # 失敗させる代わりに、参照画像の作成へ案内する。
            # 作成できたら、そのまま検出を開始する。
            self.open_logo_ref_dialog()
            if not logo_ref_exists():
                self.set_status(
                    "ロゴ参照画像が未設定のため、AT-Xロゴ検出は"
                    "行いませんでした", "", "idle")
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
        self._logo_last_label = str(label)
        self._logo_last_pct = pct
        if job is not self.current_job:
            return
        self._render_logo_status()

    def _render_logo_status(self):
        """直近の進捗と経過時間をステータスへ表示する。"""
        pct = self._logo_last_pct
        label = self._logo_last_label
        elapsed = 0.0
        if self._logo_started_at:
            elapsed = max(0.0, time.monotonic() - self._logo_started_at)
        if elapsed >= 3.0:
            label = f"{label}・経過{int(elapsed)}秒"
        self.progress.setValue(pct)
        if self._logo_auto:
            text = f"AT-Xロゴを検出しています…（自動補正の準備・{label}）"
        else:
            text = f"AT-Xロゴを検出しています…（{label}）"
        self.set_status(text, f"{pct}%", "ok")
        self.update_chip()

    def _tick_logo_progress(self):
        """進捗が動かない間も経過時間だけを更新する。"""
        if not self.logo_scanning:
            if self._logo_progress_timer is not None:
                self._logo_progress_timer.stop()
            return
        if self._logo_job is not None and self._logo_job is self.current_job:
            self._render_logo_status()

    def on_logo_result(self, results, count):
        """検出結果を候補へ反映する（境界位置は変更しない）。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is None or job.src is None:
            # リセット済みのJobへ古い検出結果を書き込まない。
            return
        thread = self.logo_thread
        full = thread.effective_full
        gate = dict(thread.gate)
        occurrences = list(thread.occurrences)
        hypotheses = dict(thread.hypotheses)
        mapping = dict(thread.mapping)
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
                if job.snapped else [])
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
                if row in (job.long_user):
                    continue
                if not job.long[row]:
                    job.long[row] = True
                    LOGO_LOG.info(
                        "logo sequence long episode: job=%s row=%d",
                        job.title, row)
                    if job is self.current_job and row < len(
                            self.long_cells or ()):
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
            stats = dict(thread.scan_stats)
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
                    peak = seg.peak
                    details.append({
                        "row": int(key[0]), "col": int(key[1]),
                        "start": float(seg.start), "end": float(seg.end),
                        "similarity": float(seg.similarity),
                        "confidence": float(seg.confidence),
                        "frames": int(seg.frames),
                        # サムネイル整合性の診断用。古い保存形式には無い場合がある。
                        "peak_time": (float(peak.time)
                                      if peak is not None else None),
                        "scale": (float(peak.scale)
                                  if peak is not None else None),
                        "zscore": (float(peak.zscore)
                                   if peak is not None else None),
                    })
                    LOGO_LOG.info(
                        "logo detected: row=%d col=%d start=%.2f end=%.2f "
                        "similarity=%.3f confidence=%.3f frames=%d",
                        key[0], key[1], seg.start, seg.end,
                        seg.similarity,
                        seg.confidence,
                        seg.frames)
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
            detail = self.logo_thread.error_detail or ""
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
        sent = bool(thread.result_sent
                    or thread.failed_sent)
        # 自動補正を中止する意思でロゴ検出を止めた場合、終了後に
        # 自動Snapperへ進まない（補正全体を中止する）。
        skip_auto_snap = bool(auto and self._logo_skip_auto_snap_job is job)
        if self._logo_skip_auto_snap_job is job:
            self._logo_skip_auto_snap_job = None
        elapsed = float(thread.elapsed)
        if elapsed <= 0.0 and started:
            elapsed = max(0.0, time.monotonic() - started)
        stats = dict(thread.stats)
        if job is not None:
            if job.logo_scan_state == "running":
                # 結果も失敗も通知されずに終了した（中断を含む）。
                job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {},
                state=job.logo_scan_state,
                elapsed=round(elapsed, 3),
                stats=stats)
            detail = thread.error_detail or ""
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
        if self._logo_progress_timer is not None:
            self._logo_progress_timer.stop()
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
        # 全体補正の途中では、未処理境界の古い値へ確定済み境界を
        # 詰めない。順序保証は全結果を書き込むon_snappedで行う。
        # 範囲・部分補正だけは対象外アンカーを守るため途中で揃える。
        repaired = {}
        if extra_hard:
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
        cancelled = bool(snapper.cancelled_sent
                         or snapper._cancelled)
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
                elif r in (job.logo_long_rows):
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
            snapper_excluded = set(snapper.excluded)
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
        # 学習用に自動補正直後の境界・候補・ロゴ情報を固定する。
        # 最終境界との差分を測るためだけで、判定には使わない。
        # 記録失敗で補正結果やUI更新を止めない。
        try:
            import logo_learning
            auto_keys = None
            if scope_kind == "range":
                auto_keys = sorted(range_keys)
            elif start_row is not None:
                auto_keys = sorted(
                    key for key in job.vals if key[0] >= start_row)
            auto_snapshot = logo_learning.make_auto_snapshot(
                job,
                scope_kind=scope_kind,
                start_row=start_row,
                cancelled=cancelled,
                hit=hit,
                keys=auto_keys,
            )
            if scope_kind == "full" and not cancelled:
                job.auto_snapshot = auto_snapshot
            else:
                job.auto_snapshot = logo_learning.merge_auto_snapshot(
                    job.auto_snapshot, auto_snapshot)
        except Exception:  # noqa: BLE001
            LOGO_LOG.exception(
                "failed to capture auto learning snapshot: job=%s",
                job.title)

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
                snapper.excluded))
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
