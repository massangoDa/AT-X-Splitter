#!/usr/bin/env python3
"""境界表、サムネイル整合性、境界編集、範囲指定、長尺変更。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

import math
import time
from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QTableWidgetItem,
    QWidget,
)
from boundary_candidates import LOGO_MIN_CONFIDENCE
from boundary_logic import (
    boundary_is_excluded,
    boundary_is_locked,
    build_cuts,
    enforce_boundary_order,
    recalc_cuts,
)
from logo_mapping import (
    LOGO_FIRST_ADOPT_TOL,
    apply_logo_scan,
)
from logo_threads import ThumbnailLogoProbeThread
from theme import (
    mono_font,
    qcol,
    repolish,
    ui_font,
)
from thumbnail_service import (
    THUMB_LOGO_PROBE_AFTER,
    THUMB_LOGO_PROBE_BEFORE,
    THUMB_LOGO_PROBE_MAX,
    thumbnail_fetch_time,
)
from time_utils import (
    fmt,
    parse,
)
from ui_widgets import AmberCheck
from win_common import LOGO_LOG


class WinBoundariesMixin:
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
            if hasattr(self, "end_thumbs"):
                self.end_thumbs.clear()
            return
        # 境界検出・ロゴ検出中もサムネイル取得は止めない。同じNASを
        # 奪い合わないよう、取得の並列数だけを絞る。確定した開始位置から
        # 順次取得し、検出が終わったら通常の並列数へ戻す。
        busy = ((self.snapping and self._snap_job is job)
                or (self.logo_scanning and self._logo_job is job))
        self.thumbs.set_boundary_busy(busy)
        if hasattr(self, "end_thumbs"):
            self.end_thumbs.set_boundary_busy(busy)
        entries = []
        for r in range(self.table.rowCount()):
            t = job.vals.get((r, self.C_S))
            if t is None:
                continue
            entries.append((r, job.episode_label(r), float(t)))
        self.thumbs.set_episodes(
            job, job.src, entries, fetch_rows=self._thumb_settled_rows(job))
        if hasattr(self, "end_thumbs"):
            end_entries = []
            for r in range(self.table.rowCount()):
                t = job.vals.get((r, self.C_E))
                if t is not None:
                    end_entries.append(
                        (r, job.episode_label(r),
                         min(float(t), max(job.D - 0.1, 0.0))))
            self.end_thumbs.set_episodes(job, job.src, end_entries)
            detail = hasattr(self, "detail_btn") and self.detail_btn.isChecked()
            self.end_thumbs.setVisible(detail)
            self.end_thumbs.set_fetch_enabled(detail)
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
            if hasattr(self, "end_thumbs"):
                self.end_thumbs.set_selected(self.selected_row)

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
