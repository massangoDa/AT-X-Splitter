#!/usr/bin/env python3
"""境界候補をffmpegで検出・収集するSnapperスレッド。

黒フレーム、無音、音声変化、場面転換、AT-Xロゴの根拠を集め、
boundary_analysis.py のスコア基準で境界位置を決める。
"""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from boundary_analysis import (
    BLACK_RE,
    BoundaryDecision,
    CandidateDiagnostic,
    SIL_RE_E,
    SIL_RE_S,
    SearchAttempt,
    SnapperProfile,
    candidate_length_prior,
    candidate_prior,
    score_boundary_candidate,
    strong_end_rescue_candidate,
    strong_long_end_candidate,
)
from boundary_candidates import BoundaryCandidate
from boundary_logic import (
    COL_END,
    COL_START,
    cap_prev_end_for_next_start,
    last_end_logo_fallback_allowed,
    logo_fallback_position,
    normalize_scan_range,
    sanitize_middle_end,
)

LOGO_LOG = logging.getLogger("atx.logo")


class Snapper(QThread):
    """境界候補の検出・収集をバックグラウンドで行うスレッド。"""

    progress = Signal(int, str)
    result = Signal(list, int)
    cancelled = Signal()
    # 予期しない例外で解析を継続できなかったときの通知。GUI側はこれを受けて
    # 「補正中」のロックを必ず解除する（resultは送らない）。
    failed = Signal(str)
    # 境界ごとの途中経過。UIスレッド側で受け取り、確定した位置だけを
    # Job・画面へ順次反映する（解析アルゴリズム自体は変更しない）。
    boundary_started = Signal(int, int)        # (行, 列) この境界の解析を開始
    boundary = Signal(int, int, float)         # (行, 列, 確定位置) 位置が確定
    boundary_done = Signal(int, int)           # (行, 列) 解析終了（未検出を含む）
    # この境界で実際に見つかったスナップ候補（BoundaryCandidateのリスト）。
    # タイムラインのドラッグ時に、新たな検出をせずこの結果を再利用する。
    boundary_candidates = Signal(int, int, object)

    def __init__(self, src, bounds, dur, *, prev_end=None, manual=None,
                 expected=None, locked=None, profile=None,
                 collect_only=False, episode_len=0.0, excluded=None,
                 scan_range=None, logo_candidates=None,
                 thumbnail_support=None, logo_expected=None,
                 long_rows=None, confirmed_starts=None):
        super().__init__()
        self.src, self.bounds, self.dur = src, bounds, dur   # bounds=[(row, col, t)] 行順・開始→終了
        # 検出条件はプロファイル単位で保持する。未指定なら既定値を使う。
        # ロゴ候補が無ければ従来と同じ候補評価になる。
        self.profile = profile if profile is not None else SnapperProfile()
        # AT-Xロゴ検出の結果（境界キー -> [(ロゴ終了位置, 信頼度), ...]）。
        # Snapperが直後の黒区間へ割り当て、profile.logo_weight で採点に
        # 寄与する。ロゴ単独では EVIDENCE_MIN を満たさない。
        self.logo_candidates = {
            key: [(float(pos), float(conf)) for pos, conf in items]
            for key, items in (logo_candidates or {}).items()
            if items}
        # 開始サムネイルでもロゴを確認できた境界（キー -> [(位置, 信頼度)]）。
        # 既存の境界候補に支持加点するだけで、新しい候補位置は作らない。
        self.thumbnail_support = {
            key: [(float(pos), float(conf)) for pos, conf in items]
            for key, items in (thumbnail_support or {}).items()
            if items}
        # ロゴ主軸探索の検索中心（境界キー -> 推定境界秒）。ロゴ出現から
        # 推定した位置を、Snapperの探索窓・予測近さの基準に使う。
        # 値が無い境界は従来どおり expected / 現在値で探索する。
        self.logo_expected = {
            key: float(pos) for key, pos in (logo_expected or {}).items()
            if pos is not None}
        # Phase 2の局所再検証では、結果を確定せず候補だけを収集する。
        # 既定のFalseでは従来の検出経路（find/find_near）をそのまま使う。
        self.collect_only = bool(collect_only)
        # 先送り収集の範囲を1話分に合わせるための本編長（0なら既定上限）。
        self.episode_len = float(episode_len or 0.0)
        # 長尺と分かっている行。終了が通常話の長さで確定したら棄却する。
        self.long_rows = {int(r) for r in (long_rows or ())}
        # 強いロゴで確定した開始境界。黒・無音解析を省略し、その位置を
        # そのまま採用する。ロゴが無い開始はここに入らず通常解析する。
        self.confirmed_starts = {
            key: float(pos) for key, pos in (confirmed_starts or {}).items()
            if pos is not None}
        # 部分再検証（長尺変更後の「変更した話以降」）では、先頭境界の
        # 直前の確定位置を prev_end として渡す。None なら先頭から全区間。
        self.initial_prev_end = prev_end
        # 手動修正された境界。明確な根拠がない限り位置を維持する。
        self.manual = set(manual or ())
        # ユーザーが固定した境界。解析そのものを行わず、現在値を維持する。
        self.locked = set(locked or ())
        # 自動検出の対象外にした境界。固定と同様に解析せず、現在値を
        # 前後の境界を評価する基準としてだけ使う。手動編集はGUI側の
        # 別経路（ドラッグ・表入力）で行うため、ここでは常に「解析しない」。
        self.excluded = set(excluded or ())
        # 指定範囲スキャン。None なら動画全体（従来動作）。指定時は
        # ffmpegへ要求する範囲と採用位置をこの範囲内に制限する。
        self.scan_range = self._normalize_scan_range(scan_range, dur)
        # 設定値から計算した予測位置。bounds の t は画面上の現在値であり、
        # 予測と現在値を分けることで過去の検出誤差を後続へ累積させない。
        self.expected = dict(expected or {})
        self.jumps = []                       # [(row, 予測位置とのズレ秒)]
        # 補正前後の比較用: 画面上の値(t)から確定値へ動かした量。
        self.corrections = []                 # [(row, col, 変化秒)]
        self.cache = {}                       # 映像の粗い検索 {区切り番号: 黒のリスト}
        self.acache = {}                      # 音声の無音検索 {区切り番号: 無音のリスト}
        self.scache = {}                      # 場面転換の検索 {(開始, 終了): 時刻リスト}
        self.lcache = {}                      # 音声レベルの検索 {(時刻, 半径): (前, 後)}
        self.bcache = {}                      # 黒フレーム近傍の検索 {(時刻, 列): 区間}
        self.stats = {"audio": 0, "coarse": 0, "full": 0}
        self.elapsed = 0.0
        # 今の境界で「近傍に何らかの根拠があったか」。find_forward を
        # むやみに広い範囲へ広げないための判定に使う。
        self._near_evidence = False
        self._current_row = -1
        self._current_col = -1
        self._current_existing = None
        # 直近の境界評価で作った候補。確定通知と一緒にUIへ公開する。
        self._last_candidates = []
        # 診断情報（境界ごとの予測・候補・探索範囲・採否理由）。
        # シグナルやUIには流さず、完了時にJob.snap_reportへ保存する。
        self.decisions = []
        self._search_attempts = []
        self._last_exclusions = []
        self._last_candidate_diags = []
        self._last_decision_reason = ""
        self._find_source = None
        self._find_reason = None
        # ロゴ候補の採用・寄与をログへ出すための記録（同じ候補の重複出力を防ぐ）。
        self._logo_logged = set()
        self._last_row = max((r for r, _c, _t in bounds), default=-1)
        self._cancelled = False
        # スレッド終了時に「result/failedのどちらを送ったか」をGUI側が判定する。
        # resultのqueued通知よりfinishedが先に届いても、誤って失敗扱いにしない。
        self.result_sent = False
        self.failed_sent = False
        # キャンセル時は部分結果を確定せず破棄できるよう、GUI側が判定する。
        self.cancelled_sent = False
        # プロセス管理用
        self._processes = set()               # 実行中のsubprocessを追跡（set for O(1) removal）
        self._proc_lock = threading.Lock()   # 競合防止用ロック
        self._stopping = set()               # 停止中のプロセスを追跡
        self._shutdown_mode = False          # 完全停止モード（新規プロセス追加を拒否）

    @staticmethod
    def _normalize_scan_range(scan_range, dur):
        """指定範囲を (開始秒, 終了秒) に正規化する。無効なら None（全体）。"""
        return normalize_scan_range(scan_range, dur)

    def _clip_scan_range(self, lo, hi):
        """メディア解析を要求する範囲を、指定範囲内へ切り詰める。

        scan_range が None のときは、従来どおり 0..dur に収めるだけ。
        """
        lo = max(float(lo), 0.0)
        hi = min(float(hi), self.dur)
        if self.scan_range is not None:
            lo = max(lo, self.scan_range[0])
            hi = min(hi, self.scan_range[1])
        return lo, hi

    def _clamp_result(self, t):
        """検出した境界位置を、指定範囲の外へ出さない。"""
        if t is None or self.scan_range is None:
            return t
        return min(max(float(t), self.scan_range[0]), self.scan_range[1])

    def _search_exp(self, row, col, t):
        """探索の中心（予測位置）を返す。

        ロゴ主軸探索で対応付いた境界は、ロゴ出現から推定した位置を
        優先する。無い場合は従来どおり設定値由来の expected、次に現在値。
        先頭話の開始だけは設定値（先頭スキップ）を尊重する。
        """
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            return float(t)
        pos = self.logo_expected.get((row, col))
        if pos is None:
            pos = self.expected.get((row, col), t)
        return float(pos)

    def requestCancel(self):
        """キャンセル要求を送る（協調的停止）"""
        self._cancelled = True
        self.requestInterruption()
        # 実行中のプロセスに停止要求を送る（ロック外でterminate）
        procs_to_stop = []
        with self._proc_lock:
            procs_to_stop = [p for p in self._processes if p.poll() is None]
        for proc in procs_to_stop:
            self._terminate_process(proc)

    def _add_process(self, proc):
        """追跡対象のプロセスを追加。キャンセル状態を確認し、必要なら停止する。"""
        should_skip = False
        with self._proc_lock:
            # シャットダウンモード、キャンセル状態、または停止中の場合は追加せず、ロック解放後に停止する
            if self._shutdown_mode or self._cancelled or self.isInterruptionRequested() or proc in self._stopping:
                should_skip = True
            else:
                self._processes.add(proc)
                return True

        # ロック外でプロセス停止処理を行う（ブロック防止）
        if should_skip:
            self._terminate_process(proc)
            return False
        return True

    def _remove_process(self, proc):
        """追跡対象のプロセスを除外"""
        with self._proc_lock:
            self._processes.discard(proc)
            # 停止中のセットからも除外
            self._stopping.discard(proc)

    def _terminate_process(self, proc):
        """単一のプロセスをterminate/wait/killで停止して回収する（ロック外で呼ぶ想定）"""
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass

    def _stop_all_processes(self):
        """全ての実行中プロセスを停止・回収。ロック外でのwait()を避ける。"""
        procs_to_stop = []
        # ロック内で短時間の処理だけ行い、ロック外でstop処理を行く
        with self._proc_lock:
            # シャットダウンモードを有効化（新規プロセス追加を拒否）
            self._shutdown_mode = True
            # 停止中のプロセスとしてマーク
            for proc in list(self._processes):
                if proc.poll() is None:
                    self._stopping.add(proc)
            # 停止対象のプロセスリストを取得
            procs_to_stop = list(self._stopping)

        # ロック外でプロセスの停止処理を行う
        for proc in procs_to_stop:
            self._terminate_process(proc)

        # 最後に全体のクリーンアップ
        with self._proc_lock:
            self._processes.clear()
            self._stopping.clear()

    # ---------- 映像(黒フレーム) ----------
    def scan(self, exp, w, coarse=False, hw=False):
        """黒フレーム検出用のffmpeg実行（キャンセル対応）"""
        if self._cancelled or self.isInterruptionRequested():
            return []
        lo = max(0.0, exp - w)
        span = w * 2
        if self.scan_range is not None:
            # 指定範囲スキャンでは、範囲外のフレームを読まない。
            lo = max(lo, self.scan_range[0])
            hi = min(exp + w, self.scan_range[1])
            span = hi - lo
            if span <= 1e-3:
                return []
        cmd = ["ffmpeg", "-hide_banner", "-nostats"]
        if coarse:                      # キーフレームだけ読むので桁違いに速い(位置は粗い)
            cmd += ["-skip_frame", "nokey"]
        elif hw:                        # 長い範囲の全フレーム読みはGPUデコードを試す
            cmd += ["-hwaccel", "cuda"]
        cmd += ["-ss", f"{lo:.3f}", "-t", f"{span:.3f}", "-i", str(self.src), "-an",
                "-vf", self.profile.blackdetect, "-f", "null", "-"]

        # stdoutは不要なのでDEVNULL、stderrのみPIPE
        # stdout=DEVNULL でPIPEデッドロックを回避
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace")
        if not self._add_process(proc):
            # キャンセル中だったのでプロセスを停止して空リストを返す
            return []

        try:
            # キャンセルチェックをしながら待機
            while proc.poll() is None:
                if self._cancelled or self.isInterruptionRequested():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    return []
                time.sleep(0.05)

            # プロセス終了後、stderrを取得
            # communicate()はブロックせず（process終了済みなので）
            _, stderr = proc.communicate()

            if hw and proc.returncode != 0:    # GPUデコードが使えなければCPUでやり直す
                return self.scan(exp, w, False, False)
            return [(lo + float(m.group(1)), lo + float(m.group(2)), float(m.group(3)))
                    for m in BLACK_RE.finditer(stderr)]
        finally:
            self._remove_process(proc)

    def chunk(self, i):
        if i not in self.cache:
            chunk, overlap = self.profile.video_chunk, self.profile.video_overlap
            half = (chunk + overlap) / 2
            self.cache[i] = self.scan(i * chunk + half, half, coarse=True)
        return self.cache[i]

    def coarse_range(self, lo, hi):
        # 並列化：chunk単位で探索
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
            if hi < lo:
                return []
        chunk = self.profile.video_chunk
        indices = list(range(int(max(lo, 0) // chunk), int(hi // chunk) + 1))
        todo = [i for i in indices if i not in self.cache]
        if todo:
            import concurrent.futures
            workers = min(4, (os.cpu_count() or 4))
            # todoは重複しないchunk番号だけなので、ffmpeg実行まで
            # ロックで直列化しない。プロセス管理は_add_process側で同期する。
            def ensure_chunk(i):
                return self.chunk(i)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(ensure_chunk, todo))
        allc = []
        for i in indices:
            allc += self.cache[i]
        merged = []
        for c in sorted(allc):          # 区切りの重なりで二重に出た黒を1つにまとめる
            if merged and c[0] - merged[-1][0] < self.profile.coarse_merge_tol:
                if c[2] > merged[-1][2]:
                    merged[-1] = c
            else:
                merged.append(c)
        return [c for c in merged if c[1] >= lo and c[0] <= hi]

    # ---------- 音声(無音) ----------
    def achunk(self, i):
        """音声の無音検出（キャンセル対応）"""
        if i not in self.acache:
            # キャンセルチェック
            if self._cancelled or self.isInterruptionRequested():
                self.acache[i] = []
                return self.acache[i]

            lo = i * self.profile.audio_chunk
            length = self.profile.audio_chunk + self.profile.audio_overlap
            cmd = [
                "ffmpeg", "-hide_banner", "-nostats", "-vn",
                "-ss", f"{lo:.3f}", "-t", f"{length:.1f}",
                "-i", str(self.src), "-map", "0:a:0", "-af", self.profile.silencedetect,
                "-f", "null", "-"
            ]

            # stdoutは不要なのでDEVNULL、stderrのみPIPE
            # stdout=DEVNULL でPIPEデッドロックを回避
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
            if not self._add_process(proc):
                # キャンセル中だったのでプロセスを停止して空リストを返す
                self.acache[i] = []
                return self.acache[i]

            try:
                # キャンセルチェックをしながら待機
                while proc.poll() is None:
                    if self._cancelled or self.isInterruptionRequested():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        self.acache[i] = []
                        return self.acache[i]
                    time.sleep(0.05)

                # プロセス終了後、stderrを取得
                # communicate()はブロックせず（process終了済みなので）
                _, stderr = proc.communicate()

                out, start = [], None
                for line in stderr.splitlines():
                    m = SIL_RE_S.search(line)
                    if m:
                        start = max(float(m.group(1)), 0.0)
                        continue
                    m = SIL_RE_E.search(line)
                    if m and start is not None:
                        out.append((lo + start, lo + float(m.group(1))))
                        start = None
                if start is not None:       # 区切りの終わりまで無音が続いた場合
                    out.append((lo + start, lo + length))
                self.acache[i] = out
            finally:
                self._remove_process(proc)
        return self.acache[i]

    def silences(self, lo, hi):
        """[lo, hi] に重なる音声チャンクだけを読み、無音区間を返す。

        必要なチャンクは `achunk()` が初回だけffmpegを起動してキャッシュする。
        全ファイルの先読みは行わない。
        並列化: achunk()を4スレッドまで同時に呼ぶ
        """
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
            if hi < lo:
                return []
        ach = self.profile.audio_chunk
        indices = list(range(int(max(lo, 0) // ach), int(hi // ach) + 1))
        todo = [i for i in indices if i not in self.acache]
        if todo:
            import concurrent.futures, os
            workers = min(4, (os.cpu_count() or 4))
            def ensure_achunk(i):
                return self.achunk(i)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(ensure_achunk, todo))
        allc = []
        for i in indices:
            if i * ach > self.dur:
                break
            allc += self.acache[i]
        merged = []
        for s_, e_ in sorted(allc):     # 区切りの重なり部分を1つの無音にまとめる
            if merged and s_ <= merged[-1][1] + self.profile.silence_merge_tol:
                merged[-1][1] = max(merged[-1][1], e_)
            else:
                merged.append([s_, e_])
        return [(a, b, b - a) for a, b in merged if b >= lo and a <= hi]

    def black_near_info(self, t, col):
        """候補の前後を全フレームで読み、最寄りの黒フレーム区間を返す。

        Returns:
            (黒の開始, 黒の終了, 長さ)。裏付けが無ければ None。
        """
        key = (round(t, 1), col)
        if key in self.bcache:
            return self.bcache[key]
        fine = self.scan(t, self.profile.fine_scan_radius, False)
        if col == 3:
            c = [x for x in fine if abs(x[1] - t) <= self.profile.black_end_tol]
            pick = lambda x: abs(x[1] - t)
        else:
            c = [x for x in fine if abs(x[0] - t) <= self.profile.black_start_tol]
            pick = lambda x: abs(x[0] - t)
        info = min(c, key=pick) if c else None
        self.bcache[key] = info
        return info

    def black_near(self, t, col):
        """候補の前後だけ映像を読み、黒フレームで裏付けが取れれば正確な位置を返す"""
        info = self.black_near_info(t, col)
        if info is None:
            return None
        return info[1] if col == 3 else info[0]

    def logo_black_info(self, anchor):
        """ロゴ終了（＝直後の黒区間の開始）の直後だけを全フレームで確認する。

        粗いキーフレーム走査は3秒程度の短い黒を見落とすことがある。
        ±60秒の全フレーム確認は重いため、ロゴがある境界ではアンカー
        周辺の数秒だけを読み、直後の黒区間 (start, end, dur) を返す。
        """
        key = ("logo", round(float(anchor), 1))
        if key in self.bcache:
            return self.bcache[key]
        # [anchor-2秒, anchor+10秒] を全フレームで読む。ロゴ直後の黒は
        # 数秒で終わるが、長めの黒も捉えられる範囲にする。
        fine = self.scan(float(anchor) + 4.0, 6.0, False)
        tol = self.profile.logo_black_anchor_tol
        matches = [x for x in fine
                   if abs(float(x[0]) - float(anchor)) <= tol]
        info = (min(matches, key=lambda x: abs(float(x[0]) - float(anchor)))
                if matches else None)
        self.bcache[key] = info
        return info

    # ---------- 境界候補の評価 ----------
    def _capture(self, cmd, *, use_stdout=False):
        """補助解析用のffmpeg実行。キャンセルとプロセス回収を共通化する。

        ffmpegのログはパイプではなく一時ファイルへ出す。astatsやscdetは
        1フレームごとに多数の行を出力するため、パイプを読まずに待つと
        バッファ詰まりで止まることがある。
        """
        if self._cancelled or self.isInterruptionRequested():
            return None
        sink = tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                      errors="replace")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=sink if use_stdout else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL if use_stdout else sink)
            if not self._add_process(proc):
                return None
            try:
                while proc.poll() is None:
                    if self._cancelled or self.isInterruptionRequested():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        return None
                    time.sleep(0.05)
                proc.wait()
                if proc.returncode != 0:
                    return None
                sink.seek(0)
                return sink.read()
            finally:
                self._remove_process(proc)
        finally:
            sink.close()

    def scene_changes(self, lo, hi):
        """[lo, hi] の映像から場面転換（ハードカット）の時刻を返す。

        黒フレームが取れない境界でも、映像が切り替わる位置を裏付けに
        使えるようにする。結果は範囲単位でキャッシュする。
        """
        lo = max(float(lo), 0.0)
        hi = min(float(hi), self.dur)
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
        if hi - lo < self.profile.scene_min_span:
            return []
        key = (round(lo, 1), round(hi, 1))
        if key in self.scache:
            return self.scache[key]
        cmd = ["ffmpeg", "-hide_banner", "-nostats",
               "-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}",
               "-i", str(self.src), "-an", "-vf", self.profile.scdet,
               "-f", "null", "-"]
        text = self._capture(cmd) or ""
        out = []
        for m in re.finditer(r"lavfi\.scd\.time:\s*([\d.]+)", text):
            t = lo + float(m.group(1))
            if lo - self.profile.scene_boundary_tol <= t <= hi + self.profile.scene_boundary_tol:
                out.append(t)
        self.scache[key] = out
        return out

    def audio_levels(self, t, radius=None):
        """t の前後 radius 秒の平均音声レベル(dB)を返す。無音の有無だけでなく
        音声が「始まる/終わる」変化も境界の根拠に使う。"""
        if radius is None:
            radius = self.profile.audio_radius
        lo = max(float(t) - radius, 0.0)
        hi = min(float(t) + radius, self.dur)
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
        if hi - lo < self.profile.audio_min_span:
            return None
        key = (round(t * 10), round(radius * 10))
        if key in self.lcache:
            return self.lcache[key]
        # astatsのメタデータは1音声フレームごとに出力されるため、パイプが
        # 詰まらないよう一時ファイルへ書き出してから読む。
        fd, path = tempfile.mkstemp(prefix="atx_astats_", suffix=".txt")
        os.close(fd)
        text = None
        try:
            cmd = ["ffmpeg", "-hide_banner", "-nostats",
                   "-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}",
                   "-i", str(self.src), "-map", "0:a:0",
                   "-af", (f"{self.profile.astats_filter},"
                           "ametadata=mode=print:"
                           "key=lavfi.astats.Overall.RMS_level:"
                           f"file={path}"),
                   "-f", "null", "-"]
            if self._capture(cmd, use_stdout=True) is not None:
                try:
                    text = Path(path).read_text(encoding="utf-8",
                                                errors="replace")
                except OSError:
                    text = None
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        result = None
        if text:
            times, levels, cur = [], [], None
            for line in text.splitlines():
                if line.startswith("frame:"):
                    m = re.search(r"pts_time:([\d.]+)", line)
                    cur = lo + float(m.group(1)) if m else None
                elif cur is not None and "lavfi.astats.Overall.RMS_level=" in line:
                    m = re.search(r"=\s*(-?[\d.]+|-?inf|nan)", line, re.I)
                    if m:
                        val = m.group(1).lower()
                        if val.endswith("inf"):
                            v = -120.0
                        elif val == "nan":
                            v = None
                        else:
                            v = float(val)
                        if v is not None and math.isfinite(v):
                            times.append(cur)
                            levels.append(v)
                    cur = None
            mid = (lo + hi) / 2.0
            margin = self.profile.audio_mid_margin
            before = [v for tt, v in zip(times, levels) if tt < mid - margin]
            after = [v for tt, v in zip(times, levels) if tt >= mid + margin]
            if before and after:
                result = (sum(before) / len(before), sum(after) / len(after))
        self.lcache[key] = result
        return result

    def _prior(self, pos, exp):
        """予測位置への近さ (0..1)。広い検索でも近い候補を優先する。"""
        return candidate_prior(pos, exp, self.profile)

    def _length_prior(self, pos, exp, prev_end):
        """予測した「間隔」または「話の長さ」からの外れ具合 (0..1)。

        固定の24分ではなく、その時点の予測位置から導いた値を基準にする。
        """
        return candidate_length_prior(pos, exp, prev_end, self.profile)

    def _black_evidence(self, pos, col, blacks):
        """黒フレームの端が候補位置に一致するか (0..1)。境界は約2秒の黒を優先。"""
        p = self.profile
        best = 0.0
        for start, end, dur in blacks:
            edge = end if col == 3 else start   # 開始=黒の終わり / 終了=黒の始まり
            align = 1.0 - abs(edge - pos) / p.black_align_tol
            if align <= 0.0:
                continue
            if dur < p.black_short_dur:
                q = 0.0
            elif dur < p.black_ramp_dur:
                q = dur / p.black_ramp_dur
            elif dur <= p.black_ideal_max:
                q = 1.0
            else:
                q = max(p.black_long_floor,
                        1.0 - (dur - p.black_ideal_max) / p.black_long_scale)
            best = max(best, q * align)
        return min(best, 1.0)

    def _silence_evidence(self, pos, col, sils):
        """無音区間の端が候補位置に一致するか (0..1)。

        長い無音ほど高得点にするが上限を設け、単に最長の無音を選ぶ
        判定にならないようにする。
        """
        p = self.profile
        best = 0.0
        for start, end, dur in sils:
            edge = end if col == 3 else start
            align = 1.0 - abs(edge - pos) / p.silence_align_tol
            if align <= 0.0:
                continue
            if col == 3:   # 開始: 暗転の2秒ほどの無音の終わり
                if p.silence_start_ideal_min <= dur <= p.silence_start_ideal_max:
                    q = 1.0
                elif (p.silence_start_weak_min <= dur < p.silence_start_ideal_min
                      or p.silence_start_ideal_max < dur <= p.silence_start_weak_max):
                    q = p.silence_start_weak_q
                else:
                    q = p.silence_start_off_q
            else:          # 終了: 話の終わりの長い無音(4秒以上)の始まり
                if dur >= p.silence_end_strong:
                    q = min(1.0, p.silence_end_base_q
                            + (dur - p.silence_end_strong) / p.silence_end_scale)
                elif dur >= p.silence_end_weak:
                    q = p.silence_end_weak_q
                else:
                    q = p.silence_end_off_q
            best = max(best, q * align)
        return min(best, 1.0)

    def _audio_evidence(self, col, levels):
        """境界前後で音声レベルが変化しているか (0..1)。"""
        if not levels:
            return 0.0
        before, after = levels
        delta = (after - before) if col == 3 else (before - after)
        return max(0.0, min(1.0, delta / self.profile.audio_change_scale))

    def _scene_evidence(self, pos, scenes):
        if not scenes:
            return 0.0
        return max(0.0, 1.0 - min(abs(t - pos) for t in scenes)
                   / self.profile.scene_align_tol)

    def _score_candidate(self, cand, exp, col, prev_end):
        return score_boundary_candidate(
            cand, exp, col, prev_end, self.profile)

    def _near_evidence_score(self, cand):
        """探索を打ち切ってよい根拠か（ロゴ単独では打ち切らない）。

        ロゴは補助的な根拠なので、これだけで近傍に証拠があると判定して
        全フレーム確認や先送り検索を止めない。黒フレーム・無音などの
        既存証拠が閾値を満たす場合だけ探索を打ち切る。
        """
        p = self.profile
        # ロゴ・サムネイル支持は補助的な根拠なので、これだけで探索を
        # 打ち切らない（黒・無音などの既存証拠だけで判定する）。
        return (p.evidence(cand)
                - getattr(cand, "logo", 0.0) * p.logo_weight
                - getattr(cand, "thumb", 0.0) * p.thumb_logo_weight)

    def _usable_logo_anchor(self, col):
        """この境界で、採点に使えるロゴ候補があるか。"""
        p = self.profile
        return any(
            conf >= p.logo_min_confidence
            for _pos, conf in self.logo_candidates.get(
                (self._current_row, col), ()))

    def _logo_conf_for_black_start(self, black_start, col):
        """指定した黒区間開始の直前にロゴがある場合、その信頼度を返す。

        全フレーム確認で候補を追加・精密化したときにも、ロゴの根拠を
        同じ候補へ統合するために使う（新しい探索は行わない）。
        """
        p = self.profile
        best = 0.0
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if (conf >= p.logo_min_confidence
                    and abs(float(pos) - float(black_start))
                    <= p.logo_black_anchor_tol):
                best = max(best, conf)
        return best

    def _attach_logo_evidence(self, cands, col, sils, blacks):
        """最終候補へ、ロゴ直後の黒区間の根拠を統合する。

        候補が粗い黒・全フレーム精密化・無音のどの経路で作られても、
        ロゴ終了の直後に黒区間があれば、その境界端（開始＝黒の終わり /
        終了＝黒の始まり）の候補へロゴ信頼度を統合する。対応する候補が
        無い場合は、黒・無音の根拠とロゴを合わせた候補を追加する。
        既に読み込んだ黒区間を優先し、無い場合だけロゴ直後を追加で読む。
        """
        p = self.profile
        tol = p.logo_black_anchor_tol
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if conf < p.logo_min_confidence or not (0.0 <= pos <= self.dur):
                continue
            info = None
            for b_start, b_end, b_dur in blacks:
                if abs(float(b_start) - float(pos)) <= tol:
                    info = (float(b_start), float(b_end), float(b_dur))
                    break
            if info is None:
                info = self.logo_black_info(pos)
            if info is None:
                continue
            target = info[1] if col == 3 else info[0]
            target = min(max(float(target), 0.0), self.dur)
            for c in cands:
                if abs(c.pos - target) <= p.candidate_merge_tol:
                    c.logo = max(c.logo, conf)
                    break
            else:
                cands.append(BoundaryCandidate(
                    pos=target,
                    black=self._black_evidence(target, col, [info]),
                    silence=self._silence_evidence(target, col, sils),
                    logo=conf))
        return cands

    def _make_candidates(self, exp, col, prev_end, blacks, sils, *,
                         last_end=False, apply_gap_filters=True):
        """黒フレーム・無音・既存位置・（最終話なら）動画終端から候補を作る。

        apply_gap_filters=False は局所再検証の候補収集用。prev_end に
        基づく下限フィルタを外し、疑わしい直前境界に正しい候補が除外
        されないようにする。順序制約は適用前の組み合わせ評価で行う。
        """
        p = self.profile
        manual = (self._current_row, col) in self.manual
        cands = []
        # prev_end などの制約で候補にしなかった位置を、診断用に記録する。
        self._last_exclusions = []

        def note_exclusion(source, edge, reason, limit=None):
            item = {"source": source, "pos": float(edge), "reason": reason}
            if prev_end is not None:
                item["prev_end"] = float(prev_end)
            if limit is not None:
                item["limit"] = float(limit)
            self._last_exclusions.append(item)

        def add(pos, *, black=0.0, silence=0.0, duration=False, logo=0.0):
            pos = min(max(float(pos), 0.0), self.dur)
            for c in cands:
                if abs(c.pos - pos) <= p.candidate_merge_tol:
                    c.black = max(c.black, black)
                    c.silence = max(c.silence, silence)
                    c.duration = c.duration or duration
                    c.logo = max(c.logo, logo)
                    return c
            c = BoundaryCandidate(pos=pos, black=black, silence=silence,
                                  duration=duration, logo=logo)
            cands.append(c)
            return c

        # フィルタを通って実際に候補になった黒区間の端。ロゴ候補を
        # ここへ割り当てることで、既存の順序制約を破らずに根拠を統合する。
        valid_black_edges = []
        # 順序制約で除外した黒区間。直前にAT-Xロゴがあれば、この黒は
        # 次話との境目（ロゴ直後の黒）だと確認できるため、候補へ戻す。
        filtered_black_edges = []
        for start, end, _dur in blacks:
            edge = end if col == 3 else start
            if (apply_gap_filters and col == 3 and prev_end is not None
                    and edge <= prev_end + p.min_gap):
                # 前の話の終わりの黒を次の開始と取り違えない
                note_exclusion("black", edge, "prev_end_min_gap",
                               prev_end + p.min_gap)
                filtered_black_edges.append(
                    (float(start), float(end), "prev_end_min_gap"))
                continue
            if (apply_gap_filters and col == 4 and prev_end is not None
                    and edge <= prev_end + p.min_end_len):
                note_exclusion("black", edge, "prev_end_min_end_len",
                               prev_end + p.min_end_len)
                filtered_black_edges.append(
                    (float(start), float(end), "prev_end_min_end_len"))
                continue
            if 0.0 <= edge <= self.dur:
                add(edge, black=self._black_evidence(edge, col, blacks))
                valid_black_edges.append(
                    (float(start), float(end), float(edge)))
            else:
                note_exclusion("black", edge, "out_of_range")

        for start, end, dur in sils:
            edge = end if col == 3 else start
            if (apply_gap_filters and col == 3 and prev_end is not None
                    and edge <= prev_end + p.min_gap):
                note_exclusion("silence", edge, "prev_end_min_gap",
                               prev_end + p.min_gap)
                continue
            if (apply_gap_filters and col == 4 and prev_end is not None
                    and edge <= prev_end + p.min_end_len):
                note_exclusion("silence", edge, "prev_end_min_end_len",
                               prev_end + p.min_end_len)
                continue
            if not (0.0 <= edge <= self.dur):
                note_exclusion("silence", edge, "out_of_range")
                continue
            if col == 3 and not (p.start_silence_min <= dur <= p.start_silence_max):
                note_exclusion("silence", edge, "start_silence_duration")
                continue
            if col == 4 and dur < p.end_silence_min:
                note_exclusion("silence", edge, "end_silence_duration")
                continue
            add(edge, silence=self._silence_evidence(edge, col, sils))

        # AT-Xロゴ検出の候補。独立した検出処理（logo_detection.py）が
        # 見つけたロゴ終了位置（＝直後の黒区間の開始）を、実際の境界へ
        # 割り当てる。開始境界は直後の黒の終わり、終了境界は黒の始まり。
        # profile.logo_weight で採点に寄与する。信頼度が低い候補は保存
        # だけして採点には使わない（誤検出で既存の判定を揺らさない）。
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if not (0.0 <= pos <= self.dur) or conf <= 0.0:
                continue
            if conf < p.logo_min_confidence:
                LOGO_LOG.debug(
                    "logo candidate ignored (low confidence): row=%d col=%d "
                    "pos=%.3f conf=%.3f min=%.3f",
                    self._current_row, col, pos, conf,
                    p.logo_min_confidence)
                continue
            # ロゴ終了と同時に始まる黒区間を探し、その黒の端へ根拠を移す。
            # まず順序制約を通った黒へ割り当てる。見つからない場合は、
            # 順序制約で除外された黒でも直後にロゴがあれば境目だと確認
            # できるため、その黒の根拠も含めて候補へ戻す（ロゴ単独では
            # EVIDENCE_MIN 未満なので、黒の裏付けが無ければ採否は変わらない）。
            target = float(pos)
            anchor = None
            revived = False
            for b_start, b_end, b_edge in valid_black_edges:
                dist = abs(b_start - float(pos))
                if dist <= p.logo_black_anchor_tol:
                    if anchor is None or dist < anchor[0]:
                        anchor = (dist, b_start, b_end, b_edge)
            if anchor is None and p.logo_confirm_filtered_black:
                for b_start, b_end, _reason in filtered_black_edges:
                    dist = abs(b_start - float(pos))
                    if dist <= p.logo_black_anchor_tol:
                        if anchor is None or dist < anchor[0]:
                            anchor = (dist, b_start, b_end, None)
                            revived = True
            if anchor is not None:
                if anchor[3] is not None:
                    target = anchor[3]
                else:
                    target = anchor[2] if col == 3 else anchor[1]
                if revived:
                    add(target, black=self._black_evidence(target, col, blacks),
                        logo=conf)
                else:
                    add(target, logo=conf)
            else:
                add(target, logo=conf)
            log_key = (self._current_row, col, round(float(pos), 2),
                       round(target, 2))
            if log_key not in self._logo_logged:
                self._logo_logged.add(log_key)
                LOGO_LOG.info(
                    "logo candidate: row=%d col=%d anchor=%.3f "
                    "target=%.3f conf=%.3f weight=%.1f "
                    "black_anchor=%s revived_filtered_black=%s",
                    self._current_row, col, pos, target, conf,
                    p.logo_weight, anchor is not None, revived)

        # 既存の境界位置も必ず候補にする。再計算の結果が予測からずれていても、
        # 根拠が無ければ既存位置を維持できるようにする。
        existing_pos = (self._current_existing
                        if self._current_existing is not None else exp)
        existing = BoundaryCandidate(pos=existing_pos, existing=True,
                                     manual=manual)
        existing.black = self._black_evidence(existing_pos, col, blacks)
        existing.silence = self._silence_evidence(existing_pos, col, sils)
        # 開始サムネイルでもロゴを確認できた場合は、現在の境界位置を
        # 支持する小さな根拠として加える。位置を動かす候補ではないため、
        # 固定・除外・手動の境界や、位置が一致しない場合は適用しない。
        key = (self._current_row, col)
        if (key not in self.manual
                and (self._current_row, col) not in self.locked
                and (self._current_row, col) not in self.excluded):
            for pos, conf in self.thumbnail_support.get(key, ()):
                if abs(float(pos) - existing_pos) <= p.existing_match_tol:
                    existing.thumb = max(existing.thumb, float(conf))
        for c in list(cands):
            if abs(c.pos - existing_pos) <= p.existing_match_tol:
                existing.black = max(existing.black, c.black)
                existing.silence = max(existing.silence, c.silence)
                existing.logo = max(existing.logo, c.logo)
                cands.remove(c)
        cands.append(existing)

        # 最終話は動画の総時間を考慮し、終端Dも候補にする。
        # 短い特別編でも終端を正しく扱えるよう、最低話長の制約は課さない。
        if last_end and abs(self.dur - exp) <= p.last_end_window and self.dur > 0.0:
            if prev_end is None or self.dur > prev_end:
                if abs(self.dur - existing_pos) <= p.existing_match_tol:
                    existing.duration = True
                else:
                    add(self.dur,
                        black=self._black_evidence(self.dur, col, blacks),
                        duration=True)
        return cands

    def _refine_candidates(self, cands, exp, col, prev_end, blacks, sils):
        """粗い黒検出の候補を、前後の全フレーム読みで正確な位置に直す。"""
        p = self.profile
        targets = [c for c in cands if not c.existing and not c.duration]
        targets.sort(key=lambda c: self._score_candidate(c, exp, col, prev_end),
                     reverse=True)
        for c in targets[:p.refine_top]:
            if c.black <= 0.0 and c.silence <= 0.0:
                continue
            info = self.black_near_info(c.pos, col)
            if info is not None:
                b = info[1] if col == 3 else info[0]
                c.pos = b
                # 黒の長さも再評価する（0.3秒の黒を2秒の境界と
                # 同じ強さで扱わない）。
                c.black = self._black_evidence(b, col, [info])
                c.silence = self._silence_evidence(b, col, sils)
                # この黒区間の直前にロゴがあれば、精密化後の候補にも
                # ロゴの根拠を統合する。
                c.logo = max(
                    c.logo, self._logo_conf_for_black_start(info[0], col))

        # 既存位置に無音の裏付けがあるのに黒が取れていない場合は、
        # 既存位置の周辺だけ全フレームで確認する。
        for c in cands:
            if (c.existing
                    and c.silence >= p.refine_existing_silence_min
                    and c.black < p.refine_existing_black_max):
                info = self.black_near_info(c.pos, col)
                if info is not None:
                    b = info[1] if col == 3 else info[0]
                    black = self._black_evidence(b, col, [info])
                    logo = self._logo_conf_for_black_start(info[0], col)
                    if abs(b - c.pos) <= p.existing_match_tol:
                        c.black = black
                        c.logo = max(c.logo, logo)
                    else:
                        cands.append(BoundaryCandidate(
                            pos=b, black=black,
                            silence=self._silence_evidence(b, col, sils),
                            logo=logo))
                break
        return self._dedup_candidates(cands)

    def _dedup_candidates(self, cands):
        p = self.profile
        merged = []
        # 既存位置を先に残し、同じ位置の根拠を統合する。
        for c in sorted(cands, key=lambda x: (not x.existing, x.pos)):
            for m in merged:
                if abs(m.pos - c.pos) <= p.dedup_tol:
                    m.black = max(m.black, c.black)
                    m.silence = max(m.silence, c.silence)
                    m.audio = max(m.audio, c.audio)
                    m.scene = max(m.scene, c.scene)
                    m.logo = max(m.logo, c.logo)
                    m.thumb = max(m.thumb, getattr(c, "thumb", 0.0))
                    m.duration = m.duration or c.duration
                    m.manual = m.manual or c.manual
                    break
            else:
                merged.append(c)
        return merged

    def _select_boundary(self, exp, col, prev_end, blacks, sils, *, last_end=False):
        """候補を総合評価し、既存位置を悪化させない境界を選ぶ。

        採用・不採用の判断理由と各候補のスコアは `_last_decision_reason` /
        `_last_candidate_diags` に記録する（検出結果には影響しない）。

        Returns:
            選んだ位置。根拠が無く既存位置も維持できない場合は None。
        """
        p = self.profile
        cands = self._make_candidates(exp, col, prev_end, blacks, sils,
                                      last_end=last_end)
        cands = self._refine_candidates(cands, exp, col, prev_end, blacks, sils)
        # どの経路で作られた候補でも、ロゴ直後の黒区間の根拠を統合する。
        cands = self._attach_logo_evidence(cands, col, sils, blacks)
        # 後段の評価で候補を追加した場合も含め、UIへ公開する候補を保持する。
        self._last_candidates = list(cands)
        scores = [self._score_candidate(c, exp, col, prev_end) for c in cands]
        ranked = sorted(zip(scores, cands), key=lambda x: x[0], reverse=True)
        self._near_evidence = any(
            self._near_evidence_score(c) >= p.evidence_min for c in cands)

        # 上位候補が僅差のときだけ、場面転換と音声レベルの変化を追加で調べる。
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < p.tie_break_margin:
            scenes = self.scene_changes(exp - p.scene_search_radius,
                                        exp + p.scene_search_radius)
            if scenes:
                for _s, c in ranked[:p.scene_refine_top]:
                    if c.black < p.scene_refine_black_max:
                        c.scene = self._scene_evidence(c.pos, scenes)
                # 場面転換そのものも吸着候補として公開する。境界の選定
                # （ranked）には加えず、既存アルゴリズムの判断を変えない。
                for t in scenes:
                    c = BoundaryCandidate(pos=t, scene=1.0)
                    for m in cands:
                        if m.merge(c):
                            break
                    else:
                        cands.append(c)
            for _s, c in ranked[:p.audio_refine_top]:
                if c.silence < p.audio_refine_silence_max and not c.existing:
                    c.audio = self._audio_evidence(
                        col, self.audio_levels(c.pos))
            ranked = sorted(
                ((self._score_candidate(c, exp, col, prev_end), c)
                 for _s, c in ranked),
                key=lambda x: x[0], reverse=True)
            self._near_evidence = any(
                self._near_evidence_score(c) >= p.evidence_min
                for _s, c in ranked)
        self._last_candidates = list(cands)

        best_score, best = ranked[0]
        existing = next((c for c in cands if c.existing), None)
        existing_score = (self._score_candidate(existing, exp, col, prev_end)
                          if existing is not None else float("-inf"))
        rescue = None
        if col == 4 and self._current_row != self._last_row:
            rescue = strong_end_rescue_candidate(
                cands,
                exp,
                p.evidence(existing) if existing is not None else 0.0,
                p)
            if rescue is not None and rescue is not best:
                best_dist = abs(best.pos - exp)
                best_weak = (
                    best_dist > p.max_weak_shift
                    and not (best.black > 0.0 and best.silence > 0.0))
                if best.existing or best_dist > 90.0 or best_weak:
                    best = rescue
                    best_score = self._score_candidate(
                        best, exp, col, prev_end)
                else:
                    rescue = None
            elif rescue is best:
                pass
            else:
                rescue = None
        if col == 4 and self._current_row in self.long_rows:
            long_cand = strong_long_end_candidate(
                cands, exp,
                self.logo_expected.get((self._current_row + 1, 3)), p)
            if long_cand is not None and long_cand is not best:
                best = long_cand
                best_score = self._score_candidate(best, exp, col, prev_end)
                rescue = long_cand

        # ごく僅かな揺れでは既存値を動かさない。
        if existing is not None and abs(best.pos - existing.pos) <= p.existing_match_tol:
            best = existing
            best_score = existing_score

        ranked_ids = {id(c) for _s, c in ranked}

        def decide(result, reason):
            """判断を記録して返す。戻り値そのものは従来と同じ。"""
            self._last_decision_reason = reason
            diags = []
            for c in cands:
                is_best = c is best
                chosen = (result is not None and is_best
                          and abs(c.pos - result) <= 1e-9)
                if chosen or is_best:
                    cand_reason = reason
                elif id(c) not in ranked_ids:
                    cand_reason = "auxiliary_candidate"
                elif c.existing:
                    cand_reason = "existing_not_selected"
                elif p.evidence(c) < p.evidence_min:
                    cand_reason = "below_evidence_min"
                else:
                    cand_reason = "ranked_below_best"
                diags.append(CandidateDiagnostic(
                    pos=c.pos, black=c.black, silence=c.silence,
                    audio=c.audio, scene=c.scene,
                    logo=getattr(c, "logo", 0.0),
                    evidence=p.evidence(c),
                    score=self._score_candidate(c, exp, col, prev_end),
                    existing=c.existing, manual=c.manual,
                    duration=c.duration, chosen=chosen,
                    reason=cand_reason))
            self._last_candidate_diags = diags
            # ロゴ候補が境界評価へ実際に寄与した内容をログへ残す
            # （採否アルゴリズム自体には影響しない）。採用された場合や
            # ロゴが選ばれた場合は INFO、それ以外の探索途中は DEBUG。
            logo_cands = [c for c in cands if getattr(c, "logo", 0.0) > 0.0]
            if logo_cands:
                strongest = max(logo_cands, key=lambda c: c.logo)
                chosen_logo = (result is not None and any(
                    abs(c.pos - result) <= 1e-9 and c.logo > 0.0
                    for c in logo_cands))
                log_fn = (LOGO_LOG.info
                          if (result is not None or chosen_logo)
                          else LOGO_LOG.debug)
                log_fn(
                    "logo evaluation: row=%d col=%d strongest_pos=%.3f "
                    "conf=%.3f contribution=%.1f / best_pos=%.3f "
                    "best_evidence=%.1f best_black=%.3f best_silence=%.3f "
                    "reason=%s chosen_has_logo=%s",
                    self._current_row, col, strongest.pos, strongest.logo,
                    strongest.logo * p.logo_weight, best.pos,
                    p.evidence(best), best.black, best.silence,
                    reason, chosen_logo)
            return result

        if best.existing:
            # 既存位置に根拠がある、手動修正、または動画終端なら維持する。
            if best.manual or best.duration or p.evidence(best) >= p.evidence_min:
                return decide(existing.pos, "existing_kept")
            return decide(None, "existing_insufficient_evidence")

        # 新しい候補を採用するには最低限の根拠が必要。
        if p.evidence(best) < p.evidence_min:
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "existing_kept")
            return decide(None, "insufficient_evidence")

        # 開始境界はAT-Xのロゴ後の黒フレームを必須にする。無音だけの
        # 偶然の一致（台詞の間など）へ開始位置を動かさない。
        if col == 3 and best.black <= 0.0:
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "start_requires_black_existing")
            return decide(None, "start_requires_black")

        dist = abs(best.pos - exp)
        # 予測から大きく離れた候補は、黒と無音の両方が揃っているときだけ採用。
        if (best is not rescue and dist > p.max_weak_shift
                and not (best.black > 0.0 and best.silence > 0.0)):
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "weak_shift_existing")
            return decide(None, "weak_shift")

        if best is rescue:
            pass
        elif existing is not None and not existing.manual:
            if p.evidence(existing) > 0.0:
                # 既存位置に根拠がある場合、明確に強い候補だけ動かす。
                if p.evidence(best) >= max(p.strong_evidence_min,
                                           p.evidence(existing)
                                           + p.over_existing_margin):
                    return decide(best.pos, "switched_to_strong")
                if existing_score + p.switch_margin >= best_score:
                    return decide(existing.pos, "existing_margin")
            else:
                # 既存位置が「予測値そのもの」で根拠が無い場合、
                # 単独の弱い根拠だけでは動かさない。
                if p.evidence(best) < p.move_evidence_min:
                    return decide(None, "below_move_min")
        elif existing is not None and existing.manual:
            # 手動修正は、非常にはっきりした根拠がある場合だけ動かす。
            if p.evidence(best) < max(p.manual_override_evidence,
                                      p.evidence(existing)
                                      + p.over_existing_margin):
                return decide(existing.pos, "manual_protected")

        if last_end:
            best.pos = min(best.pos, self.dur)
        return decide(best.pos,
                      "strong_end_rescue" if best is rescue else "adopted")

    def export_candidates(self, chosen=None):
        """直近の境界評価で見つかった候補を、UIへ渡せる形で返す。

        ここで返すのは実際の検出結果（黒フレームの端・無音の端・場面転換・
        音声変化の根拠・既存位置・動画終端）だけである。候補が無ければ
        現在の境界位置だけを含むリストを返し、架空の候補は作らない。
        """
        out = []
        for c in self._last_candidates:
            out.append(c.copy())
        # 現在の境界位置は常に候補に含める。
        if self._current_existing is not None:
            item = BoundaryCandidate(pos=self._current_existing, existing=True,
                                     manual=(self._current_row,
                                             self._current_col)
                                     in self.manual)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        if chosen is not None:
            item = BoundaryCandidate(
                pos=min(max(float(chosen), 0.0), self.dur), chosen=True)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        # 境界を読み取れなかった場合の修正候補として、ロゴ列から導いた
        # 推定位置と「開始＋本編の長さ」も候補に自動で追加する。
        # 長さが明らかに合わない話でも、候補へ吸着して直せるようにする。
        extra_positions = []
        logo_pos = self.logo_expected.get(
            (self._current_row, self._current_col))
        if logo_pos is not None:
            extra_positions.append(float(logo_pos))
        if (self._current_col == COL_END and self.episode_len > 0.0
                and self._current_existing is not None):
            start_pos = self.logo_expected.get(
                (self._current_row, COL_START))
            if start_pos is not None:
                extra_positions.append(
                    float(start_pos) + self.episode_len)
        for pos in extra_positions:
            if not (0.0 <= pos <= self.dur):
                continue
            item = BoundaryCandidate(pos=pos, duration=True)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        # 位置の近い候補を統合して並べる。
        merged = []
        for c in sorted(out, key=lambda x: x.pos):
            for m in merged:
                if m.merge(c):
                    break
            else:
                merged.append(c)
        return merged

    def find_forward(self, exp, col, prev_end):
        """予想位置の近くに無ければ、前の話の終わり(または予想位置)より先を順に探す。
        1話だけ長い(48分など)ときに、以降の話が1話分ずれるのを防ぐ"""
        p = self.profile
        if col == 3:
            if prev_end is None:        # 第1話の開始は設定値（先頭スキップ）を尊重する
                self._search_attempts.append(SearchAttempt(
                    phase="forward", lo=exp, hi=exp,
                    reason="no_prev_end"))
                return None
            lo = prev_end + p.min_gap
            hi = min(lo + p.fwd, self.dur)
            sil = [x for x in self.silences(lo, hi)
                   if (p.forward_start_silence_min <= x[2]
                       <= p.forward_start_silence_max) and x[1] > lo]
            # 先頭から順に、黒フレームの裏付けがあるものを採用
            ordered = sorted(sil, key=lambda x: x[1])[:p.forward_start_checks]
            chosen = None
            for x in ordered:
                b = self.black_near(x[1], 3)
                if b is not None:
                    chosen = b
                    break
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=lo, hi=hi, result=chosen,
                reason=("forward_start_black" if chosen is not None
                        else "forward_start_no_black"),
                details={"considered_silence_starts": [x[1] for x in ordered]}))
            return chosen
        if prev_end is not None and exp - prev_end < p.min_end_len:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=exp, hi=exp,
                reason="prev_end_min_end_len",
                exclusions=[{
                    "source": "forward", "pos": float(exp),
                    "reason": "prev_end_min_end_len",
                    "prev_end": float(prev_end),
                    "limit": float(prev_end + p.min_end_len)}]))
            return None
        lo = exp + p.windows[1]
        hi = min(lo + p.fwd, self.dur)
        sil = [x for x in self.silences(lo, hi)
               if x[2] >= p.forward_end_silence_min and x[0] > lo]
        if not sil:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=lo, hi=hi,
                reason="no_forward_silence"))
            return None
        t = min(sil, key=lambda x: x[0])[0]
        b = self.black_near(t, 4)
        result = b if b is not None else t
        self._search_attempts.append(SearchAttempt(
            phase="forward", lo=lo, hi=hi, result=result,
            reason=("forward_end_black" if b is not None
                    else "forward_end_silence"),
            details={"silence_start": t}))
        return result

    def _set_find_outcome(self, result):
        """成立した探索の種類と理由を診断用に記録する。"""
        if self._search_attempts:
            last = self._search_attempts[-1]
            self._find_source = last.phase
            self._find_reason = last.reason
        else:
            self._find_source = "near"
            self._find_reason = "adopted" if result is not None else "no_candidate"

    def find(self, exp, col, prev_end):
        p = self.profile
        self._find_source = None
        self._find_reason = None
        # 第1話の開始には「前の話の終わり」が無い。設定された先頭スキップを
        # そのまま境界として採用し、後方の黒・無音（本編中の暗転など）を
        # 開始位置と取り違えない。
        if col == 3 and prev_end is None:
            self._search_attempts = []
            self._find_source = "first_start"
            self._find_reason = "configured_start"
            return exp
        r = self.find_near(exp, col, prev_end)
        if r is not None:
            self._set_find_outcome(r)
            return r
        # 近傍に根拠が無いときだけ、大きく外れた境界を探す。
        # 動画終端の直前では先へ探さない。
        if not self._near_evidence:
            if col == 4 and self.dur - exp <= p.forward_end_guard:
                self._find_source = "none"
                self._find_reason = "near_duration_guard"
                return None
            r = self.find_forward(exp, col, prev_end)
            if r is not None:
                self.stats["audio"] += 1
                self._set_find_outcome(r)
                return r
        self._find_source = "none"
        self._find_reason = (self._search_attempts[-1].reason
                             if self._search_attempts else "no_candidate")
        return None

    def find_near(self, exp, col, prev_end):
        """予測位置の周辺を、黒フレーム・無音・場面転換で評価する。

        走査範囲は狭い方から順に広げるが、各候補の評価は常に同じ
        予測位置 exp を基準にする。前の境界の検出誤差を次の予測へ
        引き継がないため、1話の誤検出が後続へ累積しない。
        """
        p = self.profile
        self._near_evidence = False
        self._search_attempts = []
        if col == 4 and self._current_row in self.long_rows:
            # 長尺終了は通常話2倍の予測から大きく外れることがあるため、
            # 最初から広い窓で比較する（狭い窓のCM暗転で打ち切らない）。
            windows = (720.0,)
        else:
            windows = p.windows if col == 3 else p.windows[:2]
        last_end = (col == 4 and self._current_row == self._last_row)
        for w in windows:
            lo, hi = exp - w, exp + w
            blacks = self.coarse_range(lo, hi)
            sils = self.silences(lo, hi)
            best = self._select_boundary(exp, col, prev_end, blacks, sils,
                                         last_end=last_end)
            self._search_attempts.append(SearchAttempt(
                phase="near", lo=lo, hi=hi, window=w, result=best,
                reason=self._last_decision_reason,
                near_evidence=self._near_evidence,
                candidates=list(self._last_candidate_diags),
                exclusions=list(self._last_exclusions),
                details={"black_intervals": len(blacks),
                         "silence_intervals": len(sils)}))
            if best is not None:
                cand_ev = (self._silence_evidence(best, col, sils)
                           if best != exp else 0.0)
                self.stats["audio" if cand_ev > 0 else "coarse"] += 1
                return best
            if self._near_evidence:
                if self._usable_logo_anchor(col):
                    # ロゴ直後の黒は短く、キーフレームの粗い走査では
                    # 見落とすことがある。ロゴがある境界だけ、ロゴ直後
                    # の数秒を全フレームで確認して黒区間を評価する
                    # （±60秒の全フレーム確認は行わない）。
                    logo_blacks = []
                    for pos, conf in self.logo_candidates.get(
                            (self._current_row, col), ()):
                        if conf < p.logo_min_confidence:
                            continue
                        info = self.logo_black_info(pos)
                        if info is not None:
                            logo_blacks.append(info)
                    if logo_blacks:
                        nb = self._merge_intervals(
                            logo_blacks, tol=p.coarse_merge_tol)
                        best = self._select_boundary(
                            exp, col, prev_end, nb, sils, last_end=last_end)
                        self._search_attempts.append(SearchAttempt(
                            phase="logo_black", lo=lo, hi=hi, window=w,
                            result=best, reason=self._last_decision_reason,
                            near_evidence=self._near_evidence,
                            candidates=list(self._last_candidate_diags),
                            exclusions=list(self._last_exclusions),
                            details={"black_intervals": len(nb)}))
                        if best is not None:
                            self.stats["full"] += 1
                            return best
                    # ロゴ直後の黒が無い/採用できない場合は、従来どおり
                    # 既存位置を維持する（±60秒の全フレーム確認はしない）。
                    return None
                # 近傍に根拠はあるが、既存位置を維持する判断をした。
                return None

        # キーフレーム検索で短い黒を見落とした場合に備え、全フレームで確認する。
        fine_lo, fine_hi = exp - p.windows[0], exp + p.windows[0]
        fine = self.scan(exp, p.windows[0], False, hw=True)
        if fine:
            sils = self.silences(fine_lo, fine_hi)
            best = self._select_boundary(exp, col, prev_end, fine, sils,
                                        last_end=last_end)
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi, window=p.windows[0],
                result=best, reason=self._last_decision_reason,
                near_evidence=self._near_evidence,
                candidates=list(self._last_candidate_diags),
                exclusions=list(self._last_exclusions),
                details={"black_intervals": len(fine),
                         "silence_intervals": len(sils)}))
            if best is not None:
                self.stats["full"] += 1
                return best
        else:
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi, window=p.windows[0],
                reason="fine_scan_empty"))
        return None

    @staticmethod
    def _merge_intervals(intervals, tol=0.3):
        """重複した黒・無音区間を1つにまとめる（範囲の重なりを統合）。"""
        merged = []
        for start, end, _dur in sorted(
                (float(a), float(b), float(d))
                for a, b, d in intervals):
            if merged and start <= merged[-1][1] + tol:
                if end > merged[-1][1]:
                    merged[-1][1] = end
            else:
                merged.append([start, end])
        return [(a, b, b - a) for a, b in merged]

    def _collect_forward_silences(self, exp):
        """予測位置より先の無音を、1話分程度まで収集する。

        通常の find_forward は最初に見つかった候補で打ち切るため、
        近くの弱い候補があると遠くの正しい境界を比較できない。ここでは
        範囲内の無音をすべて返し、採否は局所レイアウト評価に任せる。
        """
        p = self.profile
        near_edge = max(p.windows) if p.windows else 0.0
        lo = min(self.dur, exp + near_edge)
        span = self._collect_extra_span(near_edge)
        hi = min(self.dur, lo + span)
        if hi <= lo + 1.0:
            return [], (lo, hi)
        return self.silences(lo, hi), (lo, hi)

    def _collect_backward_silences(self, exp):
        """予測位置より手前の無音を、1話分程度まで収集する。

        現在の境界が後ろへずれている場合、正しい候補は近傍窓より
        手前にあり得る（長尺の終端を次話側と誤認した等）。前方向と
        同じ範囲を後ろ向きにも集め、比較対象に含める。
        """
        p = self.profile
        near_edge = max(p.windows) if p.windows else 0.0
        hi = max(0.0, exp - near_edge)
        span = self._collect_extra_span(near_edge)
        lo = max(0.0, hi - span)
        if hi <= lo + 1.0:
            return [], (lo, hi)
        return self.silences(lo, hi), (lo, hi)

    def _collect_extra_span(self, near_edge):
        """近傍窓の外側を収集する秒数（見落とした長尺1話分を目安）。"""
        p = self.profile
        first_window = p.windows[0] if p.windows else 60.0
        span = p.reverify_forward_span
        if self.episode_len > 0.0:
            span = min(span, max(600.0,
                                 self.episode_len + first_window - near_edge))
        return max(span, 0.0)

    def collect_candidates(self, exp, col, prev_end, existing):
        """局所再検証用に、早期returnせず候補をすべて収集する。

        近傍の全窓・全フレーム確認・先送り範囲の無音をまとめてから、
        黒フレーム・無音・音声変化・場面転換の証拠を評価する。prev_end
        に基づく下限フィルタは外し（順序制約は適用前の組み合わせ評価で
        行う）、現在位置は必ず候補に含める。

        Returns:
            (候補リスト, SearchAttemptリスト)
        """
        p = self.profile
        self._search_attempts = []
        self._last_exclusions = []
        self._last_candidate_diags = []
        self._last_decision_reason = "collected"
        self._near_evidence = False
        blacks, sils = [], []

        # 1) 近傍の全窓。狭い窓で見つかっても打ち切らず、広い窓まで比較する。
        for w in p.windows:
            lo, hi = max(0.0, exp - w), min(self.dur, exp + w)
            if hi <= lo:
                continue
            wb = self.coarse_range(lo, hi)
            ws = self.silences(lo, hi)
            blacks += wb
            sils += ws
            self._search_attempts.append(SearchAttempt(
                phase="near", lo=lo, hi=hi, window=w, result=None,
                reason="collected", details={
                    "black_intervals": len(wb),
                    "silence_intervals": len(ws)}))

        # 2) 最小窓の全フレーム確認（短い黒の取りこぼし対策）。
        fine_lo = max(0.0, exp - p.windows[0]) if p.windows else max(0.0, exp)
        fine_hi = min(self.dur, exp + p.windows[0]) if p.windows else exp
        fine = self.scan(exp, p.windows[0], False, hw=True) if p.windows else []
        if fine:
            blacks += fine
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi,
                window=p.windows[0] if p.windows else None, result=None,
                reason="collected",
                details={"black_intervals": len(fine)}))
        else:
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi,
                window=p.windows[0] if p.windows else None,
                reason="fine_scan_empty"))

        # 3) 先送り探索。無音だけを読み、黒は精密化で個別に確認する
        #    （広い範囲のキーフレーム走査を避け、NASの読み込みを抑える）。
        fwd_sils, (fwd_lo, fwd_hi) = self._collect_forward_silences(exp)
        sils += fwd_sils
        if fwd_hi > fwd_lo + 1.0:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=fwd_lo, hi=fwd_hi, result=None,
                reason="collected",
                details={"silence_intervals": len(fwd_sils)}))

        # 4) 後方探索。現在位置が後ろへずれている場合に備え、同じ範囲を
        #    手前側にも集める（前方向だけでは正しい候補に届かない）。
        back_sils, (back_lo, back_hi) = self._collect_backward_silences(exp)
        sils += back_sils
        if back_hi > back_lo + 1.0:
            self._search_attempts.append(SearchAttempt(
                phase="backward", lo=back_lo, hi=back_hi, result=None,
                reason="collected",
                details={"silence_intervals": len(back_sils)}))

        blacks = self._merge_intervals(blacks, tol=p.coarse_merge_tol)
        sils = self._merge_intervals(sils, tol=p.silence_merge_tol)
        cands = self._make_candidates(
            exp, col, prev_end, blacks, sils,
            last_end=(col == 4 and self._current_row == self._last_row),
            apply_gap_filters=False)
        cands = self._refine_candidates(
            cands, exp, col, prev_end, blacks, sils)
        cands = self._attach_logo_evidence(cands, col, sils, blacks)

        # 5) 場面転換は予測位置の前後だけを1回で調べる（候補ごとの実行を避ける）。
        radius = p.reverify_scene_radius
        scenes = self.scene_changes(max(0.0, exp - radius),
                                    min(self.dur, exp + radius))
        if scenes:
            for c in cands:
                if (c.black < p.scene_refine_black_max
                        and abs(c.pos - exp) <= radius):
                    c.scene = max(c.scene, self._scene_evidence(c.pos, scenes))

        # 5) 音声レベルは証拠の強い上位候補だけ（候補ごとにffmpegを起動するため）。
        checked = 0
        for c in sorted(cands, key=lambda x: p.evidence(x), reverse=True):
            if checked >= p.reverify_audio_top:
                break
            if c.existing or c.silence >= p.audio_refine_silence_max:
                continue
            levels = self.audio_levels(c.pos)
            if levels is not None:
                c.audio = max(c.audio, self._audio_evidence(col, levels))
            checked += 1

        # 6) 候補数を制限する。現在位置と最強候補は必ず残す。
        scored = sorted(cands,
                        key=lambda x: self._score_candidate(
                            x, exp, col, prev_end),
                        reverse=True)
        kept = scored[:max(1, p.reverify_max_candidates)]
        existing_cand = next((c for c in cands if c.existing), None)
        for must in (existing_cand,
                     max(cands, key=lambda x: p.evidence(x)) if cands else None):
            if must is not None and must not in kept:
                kept.append(must)
        kept.sort(key=lambda x: x.pos)
        self._last_candidates = list(kept)
        self._near_evidence = any(
            self._near_evidence_score(c) >= p.evidence_min for c in kept)
        return kept, list(self._search_attempts)

    def _build_collect_decision(self, row, col, exp, prev_end, existing,
                                cands, attempts):
        """候補収集モードの診断情報を作る（検出結果は確定しない）。"""
        p = self.profile
        manual = (row, col) in self.manual
        locked = (row, col) in self.locked
        diags = []
        for c in cands:
            ev = p.evidence(c)
            if c.existing:
                reason = "existing_candidate"
            elif ev < p.evidence_min:
                reason = "below_evidence_min"
            else:
                reason = "collected"
            diags.append(CandidateDiagnostic(
                pos=c.pos, black=c.black, silence=c.silence,
                audio=c.audio, scene=c.scene,
                logo=getattr(c, "logo", 0.0), evidence=ev,
                score=self._score_candidate(c, exp, col, prev_end),
                existing=c.existing, manual=c.manual or manual,
                duration=c.duration, chosen=False, reason=reason))
        logo_pos = self.logo_expected.get((row, col))
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            logo_pos = None
        logo_delta = (float(existing) - float(logo_pos)
                      if (logo_pos is not None and existing is not None)
                      else None)
        return BoundaryDecision(
            row=row, col=col, exp=exp, existing=existing, prev_end=prev_end,
            chosen=None, source="collect", reason="collected",
            searches=list(attempts), candidates=diags,
            prev_end_exclusions=[], manual=manual, locked=locked,
            excluded=(row, col) in self.excluded,
            logo_expected=logo_pos, logo_delta=logo_delta)

    def _run_collect(self):
        """候補収集モードの実行。Jobの境界値は一切変更しない。

        result は空リストを返し、GUI側は decisions から適用前の候補
        （ReverifyPlan）を組み立てる。キャンセル時も部分結果を返さない。
        """
        t0 = time.time()
        failure = None
        prev_end = self.initial_prev_end
        try:
            for i, (row, col, t) in enumerate(self.bounds):
                if self.isInterruptionRequested() or self._cancelled:
                    break
                self._current_row = row
                self._current_col = col
                self._current_existing = t
                self._last_candidates = []
                self._search_attempts = []
                self._last_exclusions = []
                self._last_candidate_diags = []
                self._last_decision_reason = "collected"
                self._find_source = None
                self._find_reason = None
                exp = self._search_exp(row, col, t)
                key = (row, col)
                if (key in self.manual or key in self.locked
                        or key in self.excluded):
                    # 手動・固定・自動検出の対象外はアンカー。
                    # 解析そのものを行わない。
                    cands, attempts = [], []
                else:
                    cands, attempts = self.collect_candidates(
                        exp, col, prev_end, t)
                self.decisions.append(self._build_collect_decision(
                    row, col, exp, prev_end, t, cands, attempts))
                # 暫定選択を次の境界の評価へ伝播させない（カスケード防止）。
                prev_end = t
                self.progress.emit(
                    int((i + 1) / len(self.bounds) * 100),
                    f"再検証の候補を収集中 {i + 1}/{len(self.bounds)}")
        except Exception as ex:  # noqa: BLE001
            failure = f"{type(ex).__name__}: {ex}"
        finally:
            self.elapsed = time.time() - t0
            self._stop_all_processes()
        if failure is not None:
            self.failed_sent = True
            self.failed.emit(failure)
            return
        if self._cancelled or self.isInterruptionRequested():
            self.cancelled_sent = True
            self.cancelled.emit()
        self.result_sent = True
        # 候補収集では確定値を返さない（GUIが適用前データとして保持する）。
        self.result.emit([], 0)

    def _build_decision(self, row, col, exp, prev_end, existing, chosen,
                        source, reason):
        """1境界分の診断情報をまとめる（UI・検出結果には影響しない）。"""
        searches = list(self._search_attempts)
        candidates = []
        for attempt in reversed(searches):
            if attempt.candidates:
                candidates = list(attempt.candidates)
                break
        # 先送り検索・手動・固定など、候補一覧を持たない経路で採用した
        # 位置も診断上は1件の候補として追えるようにする（UIには出さない）。
        if chosen is not None and not any(c.chosen for c in candidates):
            candidates.append(CandidateDiagnostic(
                pos=float(chosen), chosen=True,
                existing=(existing is not None and abs(chosen - existing) <= 1e-9),
                manual=(row, col) in self.manual,
                reason=f"{source}:{reason}"))
        exclusions = []
        for attempt in searches:
            for item in attempt.exclusions:
                rec = dict(item)
                rec["phase"] = attempt.phase
                exclusions.append(rec)
        logo_pos = self.logo_expected.get((row, col))
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            # 先頭話の開始は設定値を尊重する（ロゴ推定は使わない）。
            logo_pos = None
        logo_delta = (float(existing) - float(logo_pos)
                      if (logo_pos is not None and existing is not None)
                      else None)
        return BoundaryDecision(
            row=row, col=col, exp=exp, existing=existing,
            prev_end=prev_end, chosen=chosen, source=source, reason=reason,
            searches=searches, candidates=candidates,
            prev_end_exclusions=[
                e for e in exclusions
                if str(e.get("reason", "")).startswith("prev_end")],
            manual=(row, col) in self.manual,
            locked=(row, col) in self.locked,
            excluded=(row, col) in self.excluded,
            logo_expected=logo_pos, logo_delta=logo_delta)

    def run(self):
        """境界を先頭から順に解析する。

        音声の無音解析は、以前のようにファイル全体を先読みせず、各境界の
        検索範囲が要求したチャンクだけを `silences()` → `achunk()` が
        オンデマンドで読み込む。チャンクのコマンド・境界・マージ規則は
        先読み版と同一なので、検出結果は変わらない。

        collect_only=True（Phase 2の局所再検証）では、境界を確定せず
        候補だけを収集する `_run_collect()` へ分岐する。
        """
        if self.collect_only:
            self._run_collect()
            return
        t0 = time.time()
        out, hit, prev_end = [], 0, self.initial_prev_end
        failure = None
        try:
            for i, (row, col, t) in enumerate(self.bounds):
                # 各反復の開始時にキャンセルをチェック
                if self.isInterruptionRequested() or self._cancelled:
                    break
                self._current_row = row
                self._current_col = col
                self._current_existing = t
                # 直前の境界の候補を引き継がない（候補の取り違え防止）。
                self._last_candidates = []
                # 診断情報も境界ごとに作り直す（前の境界の記録を混ぜない）。
                self._search_attempts = []
                self._last_exclusions = []
                self._last_candidate_diags = []
                self._last_decision_reason = ""
                self._find_source = None
                self._find_reason = None
                # 予測位置は各話で独立に決める。前の境界で検出したズレを
                # 次へ引き継がないため、1話の誤検出が後続へ累積しない。
                # 長尺変更後は設定値から計算した予測(expected)を使い、
                # 画面上の現在値(t)は「既存候補」として評価する。
                # ロゴ主軸探索で対応付いた境界は、ロゴ由来の推定位置を
                # 探索の中心にする（現在値は既存候補のまま）。
                exp = self._search_exp(row, col, t)
                key = (row, col)
                if key in self.excluded:
                    # 自動検出の対象外。メディア解析は行わず、現在値を
                    # そのまま維持する。位置は前後の境界を評価する基準
                    # （prev_end）としてだけ使い、検出結果にも数えない。
                    self.decisions.append(self._build_decision(
                        row, col, exp, prev_end, t, t,
                        "excluded", "excluded"))
                    prev_end = t
                    self.progress.emit(
                        int((i + 1) / len(self.bounds) * 100),
                        f"境界を検出中 {i + 1}/{len(self.bounds)}")
                    continue
                # 解析開始を先に通知し、画面ではこの境界を「解析中」として示す。
                self.boundary_started.emit(row, col)
                if key in self.manual or key in self.locked:
                    # 手動修正・固定された境界は自動補正で上書きしない。
                    best = t
                    source = "manual" if key in self.manual else "locked"
                    reason = "protected"
                elif key in self.confirmed_starts:
                    best = self.confirmed_starts[key]
                    source = "logo_confirmed"
                    reason = "strong_logo_skip_snapper"
                else:
                    best = self.find(exp, col, prev_end)
                    source = self._find_source or "custom"
                    reason = self._find_reason or (
                        "adopted" if best is not None else "no_candidate")
                    if best is None:
                        fallback = logo_fallback_position(
                            t, self.logo_expected.get(key))
                        if (col == COL_END and row == self._last_row
                                and not last_end_logo_fallback_allowed(
                                    t, prev_end, self.episode_len,
                                    long_row=row in self.long_rows)):
                            fallback = None
                        if fallback is not None:
                            # 黒・無音を読めなくても、ロゴ列から得た位置が
                            # 古い予測格子よりはるかに正しい。未検出として
                            # 数十分ずれた現在値を残さない。
                            best = fallback
                            source = "logo_fallback"
                            reason = "logo_expected_no_evidence"
                    if col == COL_END and best is not None:
                        sane = sanitize_middle_end(
                            row, self._last_row, prev_end, best, exp,
                            self.episode_len)
                        if sane != best:
                            LOGO_LOG.info(
                                "middle end sanitized: row=%d %.2f -> %.2f",
                                row, best, sane)
                            best = sane
                            source = "sanity"
                            reason = "middle_end_length"
                        elif (row in self.long_rows
                                and self.episode_len > 0.0
                                and prev_end is not None
                                and best - prev_end
                                < 1.45 * self.episode_len):
                            # 長尺話の終了が通常話の長さで確定したら
                            # 境界ミス。探索中心か開始+2話分へ戻す。
                            sane = (exp if exp - prev_end
                                    >= 1.45 * self.episode_len
                                    else prev_end + 2.0 * self.episode_len)
                            LOGO_LOG.info(
                                "long end sanitized: row=%d %.2f -> %.2f",
                                row, best, sane)
                            best = sane
                            source = "sanity"
                            reason = "long_end_length"
                # 指定範囲スキャンでは、検出位置が範囲外へ漏れないようにする。
                best = self._clamp_result(best)
                # 採用・不採用の理由を、検出結果とは独立に記録する。
                self.decisions.append(self._build_decision(
                    row, col, exp, prev_end, t, best, source, reason))
                if col == 3:
                    # 以降の終了境界の評価基準を、この話の開始位置にする。
                    prev_end = best if best is not None else t
                else:
                    # 検出できなければ予測終了位置を次の開始位置の基準にする。
                    # ただし次話開始がその直後にある場合、基準が近すぎて
                    # 正しい開始候補を順序フィルタで消してしまうため、
                    # 評価用基準だけを次話開始-min_gapの手前へ戻す。
                    prev_end = best if best is not None else exp
                    prev_end = cap_prev_end_for_next_start(
                        prev_end,
                        self.logo_expected.get((row + 1, COL_START)),
                        self.profile.min_gap)
                if best is not None:
                    out.append((row, col, best))
                    hit += 1
                    # 予測位置から大きく外れた境界は、後から確認できるよう残す。
                    if abs(best - exp) > self.profile.jump_threshold:
                        self.jumps.append((row, best - exp))
                    # 補正前後の比較（画面上の値からどれだけ動いたか）。
                    if abs(best - t) >= self.profile.correction_threshold:
                        self.corrections.append((row, col, best - t))
                    # 確定した境界だけを即座に通知する（未確定値は送らない）。
                    self.boundary.emit(row, col, best)
                if (key not in self.manual and key not in self.locked
                        and key not in self.confirmed_starts):
                    # 解析済みの境界について、実際に見つかった候補を公開する。
                    # 手動・固定境界は以前の候補をそのまま残す（上書きしない）。
                    self.boundary_candidates.emit(
                        row, col, self.export_candidates(best))
                self.boundary_done.emit(row, col)
                self.progress.emit(int((i + 1) / len(self.bounds) * 100),
                                   f"境界を検出中 {i + 1}/{len(self.bounds)}")
        except Exception as ex:  # noqa: BLE001
            # 1境界の例外でQThreadを落とすと、GUIが「補正中」のまま
            # ロックされる。失敗を通知し、GUI側で必ず解除できるようにする。
            failure = f"{type(ex).__name__}: {ex}"
        finally:
            self.elapsed = time.time() - t0
            # 走抜け・例外・キャンセルのいずれでもプロセスを回収する。
            self._stop_all_processes()
        if failure is not None:
            self.failed_sent = True
            self.failed.emit(failure)
            return
        if self._cancelled or self.isInterruptionRequested():
            self.cancelled_sent = True
            self.cancelled.emit()
        self.result_sent = True
        self.result.emit(out, hit)
