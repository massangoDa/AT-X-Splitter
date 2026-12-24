#!/usr/bin/env python3
"""AT-Xロゴ検出をバックグラウンドで実行するQtスレッド。"""

from __future__ import annotations

import logging
import threading
import time

from PySide6.QtCore import QThread, Signal

from logo_mapping import (
    LOGO_MIN_CONFIDENCE,
    LOGO_SCAN_AFTER,
    LOGO_SCAN_BEFORE,
    LOGO_SCAN_MAX_SEGMENTS,
    _logo_gate_workers,
    _thumbnail_gate_hint,
    build_gate_hypotheses,
    logo_scan_windows,
    run_logo_full_scan,
    run_logo_scan,
)

LOGO_LOG = logging.getLogger("atx.logo")

# 開始サムネイル周辺の追加調査で使う粗走査条件。
THUMB_LOGO_PROBE_FPS = 3.0        # 通常の粗走査（2.0fps）より少し細かく見る
THUMB_LOGO_PROBE_WIDTH = 320


class LogoScanThread(QThread):
    """AT-Xロゴ検出をバックグラウンドで行うスレッド。

    検出は独立した処理で、終了しても境界位置は変わらない。結果は
    「AT-Xロゴ」の根拠としてスナップ候補へ追加されるだけ。
    """

    progress = Signal(int, int, str)   # (処理済み窓, 全窓, 境界ラベル)
    result = Signal(object, int)       # ({境界キー: [LogoSegment]}, 検出数)
    failed = Signal(str)

    def __init__(self, job, *, before=LOGO_SCAN_BEFORE, after=LOGO_SCAN_AFTER,
                 max_segments=LOGO_SCAN_MAX_SEGMENTS, detector=None,
                 skip_first=False, full=False, scan_range=None,
                 read_cache=True, gate_mode="off"):
        super().__init__()
        self.job = job
        self.before = float(before)
        self.after = float(after)
        self.max_segments = int(max_segments)
        self.detector = detector
        # 先頭話の開始は設定値のまま動かさないため、旧方式では走査しない。
        self.skip_first = bool(skip_first)
        # Trueなら動画全体（または指定範囲）を低負荷で走査し、ロゴ出現を
        # エピソード境界へ対応付ける。Falseは従来の境界周辺だけの走査。
        self.full = bool(full)
        self.scan_range = scan_range
        self.read_cache = bool(read_cache)
        # 自動補正の条件付き全体走査。"skip"は規則的なら全体走査を省略、
        # "log"は判定だけ記録して全体走査も実行（監査・較正用）、
        # "off"は従来どおり常に全体走査。手動再検出では使わない。
        self.gate_mode = str(gate_mode or "off").lower()
        self.gate = {}
        self.gate_hypotheses = {}
        self.effective_full = bool(full)
        self.result_sent = False
        self.failed_sent = False
        # 検出器の実測値（ffmpeg回数・フレーム数・処理時間）。完了後に
        # Job.logo_scan_info とログへ記録する。
        self.stats = {}
        self.elapsed = 0.0
        # 動画全体探索の対応付け結果（旧方式では空）。
        self.occurrences = []
        self.hypotheses = {}
        self.mapping = {}
        self.scan_stats = {}
        # 予期しない例外の詳細（どの窓で何が起きたか）。UIには出さず、
        # Job.logo_scan_info とログへ残して再現調査に使う。
        self.error_detail = ""

    def _on_full_progress(self, fraction, phase, hits):
        pct = max(0, min(100, int(round(float(fraction) * 100.0))))
        if phase == "cache":
            label = f"キャッシュ利用・検出 {int(hits)}件"
        elif phase == "refine":
            label = f"詳細解析 {pct}%"
        else:
            label = f"全体 {pct}%・検出 {int(hits)}フレーム"
        self.progress.emit(pct, 100, label)

    def _record_gate_event(self, event_type, outcome):
        """ゲート判定と結果を学習イベントとして記録する（失敗しても続行）。"""
        try:
            from logo_gate import append_gate_event
            append_gate_event({
                "title": getattr(self.job, "title", ""),
                "season": getattr(self.job, "season", None),
                "first": getattr(self.job, "first", None),
                "episodes": getattr(self.job, "N", None),
                "event_type": event_type,
                "mode": self.gate_mode,
                "decision": self.gate.get("decision"),
                "reasons": self.gate.get("reasons"),
                "features": self.gate.get("features"),
                "gate_seconds": self.gate.get("gate_seconds"),
                "outcome": outcome,
            })
        except Exception:  # noqa: BLE001 - 記録失敗で検出を止めない
            pass

    def _run_logo_gate(self, det, windows):
        """窓確認→（必要なら）周期確認→再確認を行い (判定, 結果) を返す。

        最初に全境界を確認すると、周期がずれた作品では無駄な確認を
        払ったうえで再確認も必要になる。序盤2境界だけ先に見て、
        見つからなければ広く探して周期を推定し、残りは補正後の
        位置で1回だけ確認する。ズレていない作品の確認回数は従来どおり。

        窓確認は境界ごとに独立した検出器で並列に行う（直列だと
        1境界ごとに粗走査＋詳細解析のffmpegシークを払い、11境界で
        1分前後かかっていた）。開始サムネイルでロゴ確認済みの境界は
        粗走査を省略し、サムネイル周辺だけ詳細解析してロゴ終了位置を
        測る。詳細解析で強いロゴが取れなければ通常の窓確認へ戻る。
        """
        import concurrent.futures

        from logo_gate import estimate_probe_layout, evaluate_logo_gate

        def strong(segs):
            return [seg for seg in (segs or ())
                    if float(getattr(seg, "confidence", 0.0)) >= LOGO_MIN_CONFIDENCE]

        workers = _logo_gate_workers()
        thumb_reused = 0
        abort = threading.Event()

        def cancelled():
            return abort.is_set() or self.isInterruptionRequested()

        # 最初の窓確認が終わるまで無表示にしない。準備と窓確認の
        # 開始を先に知らせる（進捗は完了数なので0のまま）。
        self.progress.emit(0, max(1, len(windows)), "準備中")
        # 共有キャッシュ（参照画像・ジオメトリ・粗走査マッチャ）を
        # 先に温める。失敗してもワーカー側で個別に初期化される。
        prepare = getattr(det, "prepare_parallel", None)
        if prepare is not None:
            try:
                prepare(self.job.src)
            except Exception:  # noqa: BLE001 - 初期化はワーカー側でも可能
                LOGO_LOG.debug("logo gate prepare_parallel failed",
                               exc_info=True)

        def search_one(task):
            key, center, before, after, base, max_segments, use_thumb = task
            clone = getattr(base, "clone_for_worker", None)
            worker = clone() if clone is not None else base
            worker.cancel_check = cancelled
            try:
                if use_thumb:
                    hint = _thumbnail_gate_hint(self.job, key, center)
                    refine_at = getattr(worker, "refine_at", None)
                    if hint is not None and refine_at is not None:
                        thumb_time, scale = hint
                        segs = refine_at(self.job.src, thumb_time,
                                         scale=scale)
                        if strong(segs):
                            return key, segs, worker.stats, True
                        # サムネイル判定と食い違う場合は通常の窓確認へ
                        # 戻る（search が _seen_times をリセットする）。
                segs = worker.search(
                    self.job.src,
                    [(max(0.0, float(center) - before),
                      float(center) + after)],
                    max_segments=max_segments)
                return key, segs, worker.stats, False
            except BaseException:
                # 1件失敗したら残りのffmpegも止める（全体走査への
                # フォールバックや中止を待たせない）。
                abort.set()
                raise

        def run_batch(tasks, label, total, offset=0):
            """窓確認の束を並列実行し ({境界キー: 区間}, 再利用数) を返す。"""
            nonlocal thumb_reused
            results = {}
            if not tasks:
                return results
            done = int(offset)
            self.progress.emit(done, total, f"{label} {done}/{total}")
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(workers, len(tasks)),
                    thread_name_prefix="logo-gate") as pool:
                futures = [pool.submit(search_one, task) for task in tasks]
                try:
                    for fut in concurrent.futures.as_completed(futures):
                        key, segs, stats, reused = fut.result()
                        # ワーカー側の実測値をメイン検出器へ合算する
                        # （elapsed は run() 側で壁時計に置き換わる）。
                        for name, value in (stats or {}).items():
                            if isinstance(value, (int, float)):
                                det.stats[name] = \
                                    det.stats.get(name, 0) + value
                        if segs:
                            results[key] = segs
                        if reused:
                            thumb_reused += 1
                        done += 1
                        self.progress.emit(done, total,
                                           f"{label} {done}/{total}")
                except BaseException:
                    abort.set()
                    for fut in futures:
                        fut.cancel()
                    raise
            return results

        def finish(gate, results):
            gate["workers"] = workers
            gate["thumb_reused"] = thumb_reused
            if gate.get("decision") == "skip":
                # 規則的レイアウトでも周期予測が少しずつずれることがある。
                # ロゴで補正した開始位置から終了の探索中心も作り、
                # Snapperが古い周期グリッドの終了位置を探さないようにする。
                self.gate_hypotheses = build_gate_hypotheses(
                    self.job, results)
            else:
                self.gate_hypotheses = {}
            if thumb_reused:
                LOGO_LOG.info(
                    "logo gate thumbnail reuse: job=%s reused=%d/%d "
                    "workers=%d",
                    getattr(self.job, "title", ""), thumb_reused,
                    len(windows), workers)
            return gate, results

        def window_tasks(items, centers=None, base=None, before=None,
                         after=None, max_segments=None, use_thumb=True):
            return [
                (key,
                 float((centers or {}).get(key, self.job.vals[key])),
                 self.before if before is None else before,
                 self.after if after is None else after,
                 det if base is None else base,
                 self.max_segments if max_segments is None else max_segments,
                 use_thumb)
                for key, _w in items]

        results = {}
        first = windows[:2]
        results.update(run_batch(window_tasks(first), "窓確認",
                                 len(windows)))

        if len(first) == 2 and all(strong(results.get(key)) for key, _w in first):
            # 周期は合っている。残りの境界を通常どおり確認する。
            results.update(run_batch(window_tasks(windows[2:]), "窓確認",
                                     len(windows), offset=2))
            return finish(evaluate_logo_gate(self.job, windows, results),
                          results)

        if len(windows) < 3:
            return finish(evaluate_logo_gate(self.job, windows, results),
                          results)

        # 序盤で見つからない場合は周期の系統的なずれを疑い、広く探す。
        # 粗い走査は低fps・低解像度にして読み込み量を抑える。
        from logo_detection import LogoDetector
        probe_det = LogoDetector(coarse_fps=1.0, coarse_width=160,
                                 fine_width=320)
        probe_prepare = getattr(probe_det, "prepare_parallel", None)
        if probe_prepare is not None:
            try:
                probe_prepare(self.job.src)
            except Exception:  # noqa: BLE001 - ワーカー側でも初期化可能
                LOGO_LOG.debug("logo gate probe prepare failed",
                               exc_info=True)
        probe_results = run_batch(
            window_tasks(first, base=probe_det, before=240.0, after=30.0,
                         max_segments=8, use_thumb=False),
            "周期確認", len(first))
        # run_batch は空の結果を落とすため、見つからなかった境界も
        # estimate_probe_layout が扱えるよう空リストで補う。
        for key, _w in first:
            probe_results.setdefault(key, [])

        def _seg_summary(segs):
            return ",".join(
                f"{float(seg.start):.1f}-{float(seg.end):.1f}"
                f"/c{float(seg.confidence):.2f}"
                for seg in (segs or ())) or "-"

        # probe_failed の原因（見つからない／弱い／区間長が外れる／
        # 周期が合わない）を後から追えるよう、序盤の結果を残す。
        LOGO_LOG.info(
            "logo gate probe detail: job=%s first=%s probe=%s",
            getattr(self.job, "title", ""),
            {key[0] + 1: _seg_summary(results.get(key))
             for key, _w in first},
            {key[0] + 1: _seg_summary(probe_results.get(key))
             for key, _w in first})
        layout = estimate_probe_layout(self.job, probe_results)
        if layout is None:
            gate = evaluate_logo_gate(self.job, windows, results)
            gate["decision"] = "full"
            gate["reasons"] = list(gate.get("reasons") or ()) + ["probe_failed"]
            return finish(gate, results)

        estimated = layout["estimated_starts"]
        recheck_results = {}
        recheck_items = []
        for key, _w in windows:
            if key in probe_results and strong(probe_results[key]):
                # 周期確認で見つけた区間を再利用し、読み直さない。
                best = max(strong(probe_results[key]),
                           key=lambda seg: float(seg.confidence))
                recheck_results[key] = [best]
            else:
                recheck_items.append((key, _w))
        recheck_results.update(run_batch(
            window_tasks(recheck_items, centers=estimated),
            "再確認", len(windows),
            offset=len(windows) - len(recheck_items)))
        gate = evaluate_logo_gate(
            self.job, windows, recheck_results, predicted_starts=estimated)
        gate["probe"] = {
            "period": layout["period"],
            "predicted_period": layout["predicted_period"],
            "base_row": layout["base_row"],
        }
        if gate.get("decision") == "skip":
            return finish(gate, recheck_results)
        return finish(gate, results)

    def run(self):
        t0 = time.monotonic()
        try:
            from logo_detection import LogoDetector
            det = self.detector if self.detector is not None else LogoDetector()
            det.cancel_check = self.isInterruptionRequested
            if self.full:
                results = None
                if (self.read_cache and self.scan_range is None
                        and self.gate_mode in ("skip", "log")):
                    # 全体走査キャッシュがあるなら、ゲート窓確認を払う前に
                    # 使う。ロゴなし作品（segments=0）でも同じで、毎回の
                    # 窓確認・周期確認を繰り返さない。
                    cached_mapping = run_logo_full_scan(
                        self.job, detector=det, scan_range=None,
                        on_progress=self._on_full_progress,
                        read_cache=True, cache_only=True)
                    if cached_mapping is not None:
                        self.effective_full = True
                        self.mapping = cached_mapping
                        self.occurrences = list(
                            cached_mapping.get("occurrences") or ())
                        self.hypotheses = dict(
                            cached_mapping.get("hypotheses") or {})
                        self.scan_stats = dict(
                            cached_mapping.get("stats") or {})
                        results = dict(cached_mapping.get("assigned") or {})
                        segments = cached_mapping.get("segments") or []
                        self.gate = {
                            "decision": "cache_hit",
                            "reasons": (["logo_absent"] if not segments
                                        else ["cache_hit"]),
                            "features": {},
                            "mode": self.gate_mode,
                            "gate_seconds": 0.0,
                        }
                        LOGO_LOG.info(
                            "logo gate skipped by cache: job=%s segments=%d",
                            getattr(self.job, "title", ""), len(segments))
                if (results is None
                        and self.gate_mode in ("skip", "log")
                        and self.scan_range is None):
                    # 条件付き全体走査: E02以降の予測開始位置±12秒だけを
                    # 先に確認し、規則的レイアウトで説明できれば全体走査を
                    # 省略する。説明できなければ全体走査へ進み、Snapperは
                    # 最後に1回だけ実行される（従来の流れのまま）。
                    gate_t0 = time.monotonic()
                    try:
                        windows = logo_scan_windows(self.job, skip_first=True)
                        self.gate, gate_results = self._run_logo_gate(
                            det, windows)
                    except Exception as ex:  # noqa: BLE001
                        if type(ex).__name__ == "DetectionCancelled":
                            raise
                        LOGO_LOG.exception(
                            "logo gate failed; falling back to full scan: "
                            "job=%s", getattr(self.job, "title", ""))
                        self.gate = {"decision": "abstain",
                                     "reasons": ["gate_error"],
                                     "features": {}}
                        gate_results = None
                    self.gate["mode"] = self.gate_mode
                    self.gate["gate_seconds"] = time.monotonic() - gate_t0
                    LOGO_LOG.info(
                        "logo gate: job=%s mode=%s decision=%s reasons=%s "
                        "gate_seconds=%.2f",
                        getattr(self.job, "title", ""), self.gate_mode,
                        self.gate.get("decision"),
                        ",".join(self.gate.get("reasons") or ()),
                        self.gate["gate_seconds"])
                    # 全体走査は長いため、判定直後にまず記録する。
                    # 中止・失敗しても判定理由と特徴量が残る。
                    self._record_gate_event(
                        "decision", {"verified": False, "pending": True})
                    if (self.gate_mode == "skip"
                            and self.gate.get("decision") == "skip"
                            and gate_results is not None):
                        self.effective_full = False
                        self.mapping = {}
                        self.occurrences = []
                        self.hypotheses = dict(self.gate_hypotheses)
                        self.scan_stats = {
                            "gate_seconds": self.gate["gate_seconds"]}
                        results = gate_results
                        self._record_gate_event(
                            "outcome", {"verified": False})
                if results is None:
                    # 動画全体を低負荷で走査し、ロゴ出現を求める。
                    # 境界値は変更せず、対応付いた出現を Snapper の
                    # 検索中心・候補根拠として渡す。
                    self.effective_full = True
                    if self.gate:
                        # ゲートの「窓確認/周期確認 100%」表示が全体
                        # 走査の最初の進捗まで残ると止まって見えるため、
                        # 全体走査へ切り替わったことを先に表示する。
                        self.progress.emit(0, 100, "全体走査")
                    self.mapping = run_logo_full_scan(
                        self.job, detector=det, scan_range=self.scan_range,
                        on_progress=self._on_full_progress,
                        read_cache=self.read_cache)
                    self.occurrences = list(
                        self.mapping.get("occurrences") or ())
                    self.hypotheses = dict(
                        self.mapping.get("hypotheses") or {})
                    self.scan_stats = dict(self.mapping.get("stats") or {})
                    results = dict(self.mapping.get("assigned") or {})
                    if self.gate:
                        extra = int(self.mapping.get("extra_count", 0) or 0)
                        missing = len(self.mapping.get("missing_keys") or ())
                        self._record_gate_event("outcome", {
                            "verified": True,
                            "matched": int(
                                self.mapping.get("matched_count", 0) or 0),
                            "extra": extra,
                            "missing": missing,
                            "weak": int(self.mapping.get("weak_count", 0) or 0),
                            "cache_hit": bool(
                                (self.mapping.get("cache") or {}).get("hit")),
                            # logモードで「省略できたはずなのに全体走査で
                            # 余分・欠落が見つかった」= 誤省略候補。
                            "false_skip_candidate": bool(
                                self.gate.get("decision") == "skip"
                                and (extra > 0 or missing > 0)),
                        })
            else:
                def on_window(i, total, key):
                    self.progress.emit(i, total, f"{key[0] + 1}話")

                results = run_logo_scan(
                    self.job, detector=det, before=self.before,
                    after=self.after, max_segments=self.max_segments,
                    on_window=on_window, skip_first=self.skip_first)
        except Exception as ex:  # noqa: BLE001
            self.elapsed = time.monotonic() - t0
            if type(ex).__name__ == "DetectionCancelled":
                return
            import traceback
            self.error_detail = traceback.format_exc()
            LOGO_LOG.exception(
                "logo scan failed: job=%s elapsed=%.2fs",
                getattr(self.job, "title", ""), self.elapsed)
            self.failed_sent = True
            self.failed.emit(f"{type(ex).__name__}: {ex}")
            return
        self.elapsed = time.monotonic() - t0
        if det is not None:
            self.stats = dict(getattr(det, "stats", {}) or {})
        self.stats["elapsed"] = self.elapsed
        self.result_sent = True
        self.result.emit(results, len(results))


class ThumbnailLogoProbeThread(QThread):
    """開始サムネイル周辺の短い範囲だけを追加解析するスレッド。

    通常のロゴ検出（境界の前後12秒）でもロゴが見つからなかった境界に
    ついて、サムネイル時刻の前後を少し広く・細かく調べる。結果は診断と、
    整合が確認できた場合のスナップ候補追加にだけ使う。このスレッド
    だけでは境界位置を変更しない。
    """

    result = Signal(int, object)       # (行, [LogoSegment])
    failed = Signal(int, str)          # (行, message)

    def __init__(self, job, row, window, detector=None):
        super().__init__()
        self.job = job
        self.row = int(row)
        self.window = (float(window[0]), float(window[1]))
        self.detector = detector
        self.stats = {}
        self.elapsed = 0.0
        self.result_sent = False
        self.failed_sent = False

    def run(self):
        t0 = time.monotonic()
        det = self.detector
        try:
            if det is None:
                from logo_detection import LogoDetector
                det = LogoDetector(
                    coarse_fps=THUMB_LOGO_PROBE_FPS,
                    coarse_width=THUMB_LOGO_PROBE_WIDTH)
            det.cancel_check = self.isInterruptionRequested
            segs = det.search(self.job.src, [self.window],
                              max_segments=2)
        except Exception as ex:  # noqa: BLE001
            self.elapsed = time.monotonic() - t0
            if type(ex).__name__ == "DetectionCancelled":
                return
            self.failed_sent = True
            self.failed.emit(self.row, f"{type(ex).__name__}: {ex}")
            return
        self.elapsed = time.monotonic() - t0
        if det is not None:
            self.stats = dict(getattr(det, "stats", {}) or {})
        self.stats["elapsed"] = self.elapsed
        self.result_sent = True
        self.result.emit(self.row, segs)
