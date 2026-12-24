#!/usr/bin/env python3
"""AT-Xロゴ検出結果とエピソード境界の対応付け。

ロゴそのものの検出は logo_detection.py が担当する。ここでは検出結果を
どの境界の候補・探索中心として扱うか、全体走査結果を話へどう対応
付けるかだけを決める。検出結果だけで既存境界を直接動かさない。
"""

from __future__ import annotations

import logging
import math
import os

from boundary_candidates import (
    BoundaryCandidate,
    LOGO_MIN_CONFIDENCE,
    merge_candidate_lists,
)
from boundary_logic import (
    COL_END,
    COL_START,
    _median,
    boundary_is_excluded,
    boundary_is_locked,
    normalize_scan_range,
)

LOGO_LOG = logging.getLogger("atx.logo")


# ---------------------------------------------------------------------------
# AT-Xロゴ検出（logo_detection.py）と候補評価の統合
# ---------------------------------------------------------------------------
# ロゴ検出は独立した処理として実装し（logo_detection.py）、ここでは
# 「検出結果をどの境界の候補として扱うか」だけを決める。検出結果だけで
# 既存の境界位置（job.vals）を動かすことはしない。

LOGO_SCAN_BEFORE = 12.0   # 境界位置の何秒前まで探索するか
LOGO_SCAN_AFTER = 12.0    # 境界位置の何秒後まで探索するか
LOGO_SCAN_MAX_SEGMENTS = 3  # 1境界で保持するロゴ区間数の上限
# ゲート窓確認の並列数。窓は話数分だけ離れた場所へのランダムアクセス
# になるため、全体走査（最大16）より控えめにする。NAS/HDDで競合が
# 気になる場合は ATX_LOGO_GATE_WORKERS で下げる。
LOGO_GATE_WORKERS_ENV = "ATX_LOGO_GATE_WORKERS"
# 開始サムネイルでロゴ確認済みの境界は粗走査を省略し、サムネイル
# 周辺だけ詳細解析する。ATX_LOGO_GATE_THUMB=off で従来どおり全窓を
# 粗走査から確認する（窓内の余分なロゴまで見たい場合）。
LOGO_GATE_THUMB_ENV = "ATX_LOGO_GATE_THUMB"


def _logo_gate_workers():
    """ゲート窓確認の並列数を返す（既定は最大8）。"""
    raw = os.environ.get(LOGO_GATE_WORKERS_ENV, "").strip()
    if raw:
        try:
            return max(1, min(32, int(raw)))
        except ValueError:
            pass
    return min(8, max(1, (os.cpu_count() or 4) // 4))


def _logo_gate_thumb_enabled():
    """サムネイル結果のゲート再利用が有効か。"""
    raw = os.environ.get(LOGO_GATE_THUMB_ENV, "").strip().lower()
    return raw not in ("0", "off", "none", "false")


def _thumbnail_gate_hint(job, key, center):
    """サムネイルでロゴ確認済みなら (サムネイル時刻, スケール) を返す。

    開始サムネイル（開始-5秒）の照合結果が強い境界では、ゲートの
    粗走査（±12秒）を省略してサムネイル周辺だけ詳細解析できる。
    境界が動いた後の古い判定や、探索中心から離れた判定は使わない。
    使えない場合は None（通常の窓確認へ進む）。
    """
    if not _logo_gate_thumb_enabled():
        return None
    check = (getattr(job, "thumbnail_checks", None) or {}).get(key) or {}
    if not check.get("thumb_detected") or check.get("protected"):
        return None
    try:
        confidence = float(check.get("confidence", 0.0) or 0.0)
        start = float(check.get("start"))
        thumb_time = float(check.get("thumbnail_time"))
        center = float(center)
    except (TypeError, ValueError):
        return None
    if confidence < 0.65:
        return None
    # 周期確認後の再確認では中心が数秒動くことがあるため、少しだけ
    # 許容する。大きくずれた判定は別境界のものとして使わない。
    if abs(start - center) > 3.0:
        return None
    if not (center - LOGO_SCAN_BEFORE <= thumb_time <= center + 2.0):
        return None
    try:
        scale = float(check.get("thumb_scale") or 0.0) or None
    except (TypeError, ValueError):
        scale = None
    return (thumb_time, scale)


# ---------------------------------------------------------------------------
# 動画全体のロゴ探索 → エピソード対応 → 境界探索の中心（ロゴ主軸）
# ---------------------------------------------------------------------------
# ロゴ終了から開始境界までの初期推定（秒）。実測（盾の勇者）では
# 1.97〜3.28秒だった。既存の境界値から中央値を推定できる場合はそれを使う。
LOGO_FIRST_LEAD_SECONDS = 2.5
LOGO_FIRST_LEAD_MIN = 0.5
LOGO_FIRST_LEAD_MAX = 5.0
# 出現と開始境界の対応付け。予測が大きくずれても順序で対応できるよう
# 広めの許容を取り、明らかに遠い組み合わせだけを除外する。
LOGO_FIRST_MAP_SIGMA = 300.0
LOGO_FIRST_GAP_SIGMA = 120.0
LOGO_FIRST_MAP_MAX_ERROR = 900.0
LOGO_FIRST_MATCH_MIN = 1.0
LOGO_FIRST_EXTRA_PENALTY = 0.6
LOGO_FIRST_MISSING_PENALTY = 0.8
# 前話終了と次話開始がほぼ同じ切り替え点にある場合（CMを挟まない形式）
# だけ、同じロゴを前話終了の根拠にも使う。
LOGO_FIRST_ADJACENT_GAP = 20.0
# 対応付け・境界探索に使うロゴの最低信頼度。
LOGO_FIRST_MIN_CONFIDENCE = LOGO_MIN_CONFIDENCE
# 推定境界とSnapperの最終位置がこの範囲なら「推定を採用」と記録する。
LOGO_FIRST_ADOPT_TOL = 5.0



def build_gate_hypotheses(job, results, *, lead=LOGO_FIRST_LEAD_SECONDS):
    """ゲート省略時の開始・終了探索中心を作る。

    窓確認で得たロゴから各話の開始位置を補正し、終了位置は
    「補正後の開始＋本編の長さ」にする。周期予測が1話ごとに
    ずれていても、終了の探索中心へ累積ずれを持ち込まない。
    境界値そのものは変更せず、Snapperの探索中心だけを返す。
    """
    if job is None:
        return {}
    n = int(getattr(job, "N", 0) or 0)
    vals = getattr(job, "vals", None) or {}
    expected = getattr(job, "expected", None) or {}
    long_flags = getattr(job, "long", None) or ()
    logo_long_rows = set(getattr(job, "logo_long_rows", None) or ())
    manual = set(getattr(job, "manual", None) or ())

    def protected(row, col):
        return ((row, col) in manual
                or boundary_is_locked(job, row, col)
                or boundary_is_excluded(job, row, col))

    def strongest(row):
        segs = [
            seg for seg in (results or {}).get((row, COL_START), ())
            if float(getattr(seg, "confidence", 0.0) or 0.0)
            >= LOGO_FIRST_MIN_CONFIDENCE
        ]
        return max(segs, key=lambda seg: float(seg.confidence)) if segs else None

    starts = {}
    segments = {}
    for row in range(n):
        seg = strongest(row)
        segments[row] = seg
        if seg is not None:
            starts[row] = float(seg.end) + float(lead)
        elif (row, COL_START) in vals:
            starts[row] = float(vals[(row, COL_START)])

    lengths = []
    for source in (expected, vals):
        lengths = []
        for row in range(n):
            if row < len(long_flags) and long_flags[row]:
                continue
            if row in logo_long_rows:
                continue
            try:
                length = (float(source[(row, COL_END)])
                          - float(source[(row, COL_START)]))
            except (KeyError, TypeError, ValueError):
                continue
            if length > 0.0:
                lengths.append(length)
        if lengths:
            break
    episode_len = _median(lengths) if lengths else None
    duration = float(getattr(job, "D", 0.0) or 0.0)

    hypotheses = {}

    def add(row, col, position, kind):
        if protected(row, col):
            return
        position = min(max(float(position), 0.0), duration or float(position))
        existing = float(vals.get((row, col), 0.0) or 0.0)
        seg = segments.get(row)
        peak = getattr(seg, "peak", None) if seg is not None else None
        hypotheses[(row, col)] = {
            "position": position,
            "kind": kind,
            "row": int(row),
            "col": int(col),
            "existing": existing,
            "delta": position - existing,
            "logo_start": float(seg.start) if seg is not None else None,
            "logo_end": float(seg.end) if seg is not None else None,
            "peak_time": (float(getattr(peak, "time", seg.end))
                          if seg is not None else None),
            "similarity": (float(getattr(seg, "similarity", 0.0))
                           if seg is not None else 0.0),
            "confidence": (float(getattr(seg, "confidence", 0.0))
                           if seg is not None else 0.0),
            "occurrence": -1,
            "lead_prior": float(lead),
        }

    for row in range(n):
        if segments.get(row) is not None and row in starts:
            add(row, COL_START, starts[row], "gate_start")
        if episode_len and row in starts:
            factor = (2.0 if row in logo_long_rows
                      or (row < len(long_flags) and long_flags[row])
                      else 1.0)
            end = starts[row] + episode_len * factor
            next_start = starts.get(row + 1)
            if next_start is not None:
                end = min(end, next_start - 30.0)
            if duration > 0.0:
                end = min(end, duration)
            add(row, COL_END, end, "gate_end")
    return hypotheses


def confirmed_logo_starts(hypotheses, bound_keys=None, protected=()):
    """Snapper解析を省略してよい開始境界を返す。

    強いロゴが対応付き、推定開始がロゴ終了の0.5〜5秒後にある開始だけ。
    ロゴが無い・弱い・対応が曖昧な開始は含めず、従来どおりSnapperで探す。
    E01開始は設定値優先のため対象外。
    """
    protected = set(protected or ())
    out = {}
    for key, hyp in (hypotheses or {}).items():
        try:
            row, col = int(key[0]), int(key[1])
        except (TypeError, ValueError, IndexError):
            continue
        if row <= 0 or col != COL_START:
            continue
        if bound_keys is not None and key not in bound_keys:
            continue
        if key in protected:
            continue
        try:
            pos = float(hyp.get("position"))
            logo_end = float(hyp.get("logo_end"))
            conf = float(hyp.get("confidence") or 0.0)
        except (TypeError, ValueError, AttributeError):
            continue
        if conf < 0.65:
            continue
        if not (0.5 <= pos - logo_end <= 5.0):
            continue
        out[key] = pos
    return out


def logo_scan_windows(job, before=LOGO_SCAN_BEFORE, after=LOGO_SCAN_AFTER,
                      *, skip_first=False):
    """ロゴを探す窓を作る。

    各話の開始境界（C_S）の前後だけを探索する。動画全体を走査しない。
    固定・除外・手動編集の境界は探索対象から外す。

    Args:
        skip_first: 先頭話の開始位置を探索しない。先頭は設定された
            先頭スキップがそのまま使われ、Snapperも動かさないため、
            読み込み後の自動検出ではデコードを節約する。

    Returns:
        [((row, col), (開始秒, 終了秒)), ...]
    """
    out = []
    if job is None:
        return out
    dur = float(getattr(job, "D", 0.0) or 0.0)
    for row in range(len(getattr(job, "checked", ()) or ())):
        if skip_first and row == 0:
            continue
        key = (row, COL_START)
        t = (getattr(job, "vals", None) or {}).get(key)
        if t is None:
            continue
        if boundary_is_locked(job, row, COL_START):
            continue
        if boundary_is_excluded(job, row, COL_START):
            continue
        if key in (getattr(job, "manual", None) or ()):
            continue
        lo = max(0.0, float(t) - float(before))
        hi = float(t) + float(after)
        if dur > 0.0:
            hi = min(hi, dur)
        if hi - lo < 0.5:
            continue
        out.append((key, (lo, hi)))
    return out


def run_logo_scan(job, detector=None, before=LOGO_SCAN_BEFORE,
                  after=LOGO_SCAN_AFTER, max_segments=LOGO_SCAN_MAX_SEGMENTS,
                  on_window=None, *, skip_first=False):
    """窓ごとにAT-Xロゴを検出して、{境界キー: [LogoSegment]} を返す。

    Args:
        job: 対象Job。
        detector: 使う検出器。Noneなら既定の LogoDetector を作る。
        on_window: 窓ごとに呼ばれる進捗コールバック。

    """
    src = getattr(job, "src", None)
    if job is None or not src:
        return {}
    from logo_detection import LogoDetector
    det = detector if detector is not None else LogoDetector()
    results = {}
    windows = logo_scan_windows(job, before, after, skip_first=skip_first)
    for i, (key, (lo, hi)) in enumerate(windows):
        if on_window is not None:
            on_window(i, len(windows), key)
        segs = det.search(src, [(lo, hi)], max_segments=max_segments)
        if segs:
            results[key] = segs
    return results


def apply_logo_scan(job, results, adjacent=True, tol=1.0):
    """ロゴ検出結果をスナップ候補へ反映する（境界位置は動かさない）。

    ロゴ区間の「終了位置」へ「AT-Xロゴ」の根拠を持つ候補を追加する。
    実測（アルネの事件簿）ではロゴの直後（ロゴ消失と同時）に約3.4秒の
    黒区間があり、開始境界はその黒の終わり、終了境界は黒の始まりに
    一致する。ロゴ区間の終了はこの黒区間の開始なので、Snapper側で
    直後の黒区間へ割り当てて実際の境界（黒の端）の根拠にする。
    既存の候補とは同じ位置なら根拠を統合する。固定・除外・手動編集の
    境界には反映しない。job.vals は変更しない。

    ロゴの根拠は SnapperProfile.logo_weight（既定 LOGO_WEIGHT）で採点に
    寄与する。confidence=1.0 でも EVIDENCE_MIN を単独では満たさないため、
    黒フレーム・無音などの既存証拠と組み合わさったときだけ後押しになる。
    ロゴが検出されなかった場合は従来と同じ候補評価になる。

    Returns:
        反映した境界キーの数。
    """
    if job is None or not results:
        return 0
    applied = 0
    for key, segs in (results or {}).items():
        row, col = key
        if boundary_is_locked(job, row, col):
            continue
        if boundary_is_excluded(job, row, col):
            continue
        if key in (getattr(job, "manual", None) or ()):
            continue
        extra = []
        for seg in segs or ():
            conf = float(getattr(seg, "confidence", 0.0))
            if conf <= 0.0:
                continue
            # ロゴの終了＝直後の黒区間の開始。Snapperが開始境界
            # （黒の終わり）・終了境界（黒の始まり）へ割り当てる。
            extra.append(BoundaryCandidate(pos=float(seg.end), logo=conf))
        if not extra:
            continue
        base = job.snap_candidates.get(key, ())
        job.snap_candidates[key] = merge_candidate_lists(base, extra, tol=tol)
        applied += 1
        if not adjacent:
            continue
        # 同じ切り替え点を表す直前の話の終了境界にも根拠を渡す。
        if col != COL_START:
            continue
        prev = (row - 1, COL_END)
        if prev not in (getattr(job, "vals", None) or {}):
            continue
        if boundary_is_locked(job, prev[0], prev[1]):
            continue
        if boundary_is_excluded(job, prev[0], prev[1]):
            continue
        if prev in (getattr(job, "manual", None) or ()):
            continue
        job.snap_candidates[prev] = merge_candidate_lists(
            job.snap_candidates.get(prev, ()), extra, tol=tol)
    return applied



def logo_junction_times(job):
    """開始境界ごとの予測時刻・現在値・保護状態を返す（ロゴ対応付け用）。"""
    vals = getattr(job, "vals", None) or {}
    expected = getattr(job, "expected", None) or {}
    manual = getattr(job, "manual", None) or set()
    out = []
    for row in range(int(getattr(job, "N", 0) or 0)):
        key = (row, COL_START)
        if key not in vals:
            continue
        try:
            current = float(vals[key])
            predicted = float(expected.get(key, current))
        except (TypeError, ValueError):
            continue
        if boundary_is_locked(job, row, COL_START):
            protected = "locked"
        elif boundary_is_excluded(job, row, COL_START):
            protected = "excluded"
        elif key in manual:
            protected = "manual"
        else:
            protected = ""
        out.append({"row": row, "key": key, "current": current,
                    "expected": predicted, "protected": protected,
                    "first": row == 0})
    return out


def _logo_lead_prior(junctions, segments):
    """ロゴ終了から開始境界までの初期推定値を決める。

    現在の境界値が既に補正済みなら、その中央値を優先する。予測が
    大きく外れている場合は既定値（2.5秒）を使う。
    """
    leads = []
    for seg in segments:
        if float(getattr(seg, "confidence", 0.0)) < LOGO_FIRST_MIN_CONFIDENCE:
            continue
        if not junctions:
            break
        best = min(
            junctions,
            key=lambda j: abs((float(seg.end) + LOGO_FIRST_LEAD_SECONDS)
                              - j["expected"]))
        lead = best["expected"] - float(seg.end)
        if 0.0 <= lead <= 8.0:
            leads.append(lead)
    source = "default"
    lead = LOGO_FIRST_LEAD_SECONDS
    if len(leads) >= 3:
        median = _median(leads)
        if median is not None:
            lead = float(median)
            source = "observed"
    lead = min(max(lead, LOGO_FIRST_LEAD_MIN), LOGO_FIRST_LEAD_MAX)
    return lead, source, leads


def _logo_match_score(strong, junctions, i, j, lead):
    """出現iと開始境界jの対応スコア。Noneなら対応不可。"""
    seg = strong[i]
    junction = junctions[j]
    error = (float(seg.end) + lead) - junction["expected"]
    if abs(error) > LOGO_FIRST_MAP_MAX_ERROR:
        return None
    time_score = math.exp(-0.5 * (error / LOGO_FIRST_MAP_SIGMA) ** 2)
    gap_score = 0.0
    if i > 0 and j > 0:
        obs_gap = float(seg.end) - float(strong[i - 1].end)
        exp_gap = (junction["expected"]
                   - junctions[j - 1]["expected"])
        if obs_gap > 0.0 and exp_gap > 0.0:
            gap_score = math.exp(
                -0.5 * ((obs_gap - exp_gap) / LOGO_FIRST_GAP_SIGMA) ** 2)
    score = (2.0 * time_score
             + 0.5 * float(getattr(seg, "confidence", 0.0))
             + 0.4 * gap_score)
    if score < LOGO_FIRST_MATCH_MIN:
        return None
    return score


def _logo_sequence_pairs(job, strong, junctions, lead):
    """ロゴ列そのものが話の並びを表している場合の順序対応を返す。

    初回長尺（例: 第1話だけ1時間SP）のように予測周期から大きく外れる
    構成では、予測位置との差で評価するDPが正しいロゴを余分・欠落に
    してしまう。一方、強いロゴの数が話数か話数-1（第1話ロゴなし）で、
    先頭ロゴが先頭境界の近くにあり、間隔が話として妥当な範囲に収まり、
    末尾も動画長と整合するなら、ロゴ列の順序そのものが最も素直な
    対応付けになる。条件を満たさなければ None（従来DPを使う）。
    """
    n = len(junctions)
    m = len(strong)
    if n < 3 or m not in (n, n - 1):
        return None
    offset = n - m  # ロゴなしの先頭話の数（0か1）
    first_est = float(strong[0].end) + lead
    if abs(first_est - junctions[offset]["expected"]) > 180.0:
        return None
    gaps = [float(strong[i].end) - float(strong[i - 1].end)
            for i in range(1, m)]
    if not gaps:
        return None
    median_gap = _median(gaps)
    if not median_gap or median_gap < 240.0:
        return None
    for index, gap in enumerate(gaps):
        # 先頭話だけは長尺があり得る。後続の周期が25分へ寄ると、
        # 1時間枠の初回は中央値の2.4倍になり、通常上限2.2倍では
        # 正しいロゴ列まで弾いてしまう。中段話の長尺はあり得ないため、
        # 緩めるのはE01ロゴ直後の間隔だけに限る。
        max_ratio = 3.0 if index == 0 and offset == 0 else 2.2
        if gap < 0.45 * median_gap or gap > max_ratio * median_gap:
            return None
        if index == 0 and offset == 0 and gap > 4500.0:
            return None
    duration = float(getattr(job, "D", 0.0) or 0.0)
    if duration > 0.0:
        tail = duration - (float(strong[-1].end) + lead)
        # 最終話が長尺だとtailは中央値の2倍を超える（例: 25分周期で
        # 最終話52分）。ここで弾くと正しいロゴ列全体がDPへ落ち、
        # 予測周期との差で後半が欠落扱いになる。
        if not 0.5 * median_gap <= tail <= 2.8 * median_gap:
            return None
    return [(i, i + offset, 2.0) for i in range(m)]


def map_logo_occurrences(job, segments, *, scan_range=None,
                         lead_prior=None) -> dict:
    """動画全体で見つけたロゴ出現を、エピソードの開始境界へ対応付ける。

    出現の順序を保つ動的計画法（対応・余分・欠落の3択）で、検出数を
    エピソード数に無理やり合わせずに対応付ける。対応した出現だけを
    境界候補・検索中心に使い、余分な出現・見つからない境界は診断に残す。

    Returns:
        {
          "assigned": {(行, 列): [LogoSegment]},
          "hypotheses": {(行, 列): dict},
          "occurrences": [dict],
          "missing_keys": [(行, 列)],
          "lead_prior": float, "lead_source": str, "observed_leads": [...],
          "assigned_count": int, "extra_count": int, "weak_count": int,
        }
    """
    segments = sorted(list(segments or ()),
                      key=lambda s: float(getattr(s, "start", 0.0)))
    junctions = logo_junction_times(job)
    if scan_range is not None:
        lo, hi = float(scan_range[0]), float(scan_range[1])
        junctions = [j for j in junctions
                     if lo - 1e-6 <= j["expected"] <= hi + 1e-6]
    if lead_prior is None:
        lead, lead_source, observed_leads = _logo_lead_prior(
            junctions, segments)
    else:
        lead = min(max(float(lead_prior), LOGO_FIRST_LEAD_MIN),
                   LOGO_FIRST_LEAD_MAX)
        lead_source = "given"
        observed_leads = []

    def conf_of(seg):
        return float(getattr(seg, "confidence", 0.0))

    strong = [s for s in segments if conf_of(s) >= LOGO_FIRST_MIN_CONFIDENCE]
    weak = [s for s in segments if conf_of(s) < LOGO_FIRST_MIN_CONFIDENCE]
    m, n = len(strong), len(junctions)

    NEG = float("-inf")
    dp = [[NEG] * (n + 1) for _ in range(m + 1)]
    choice = [[0] * (n + 1) for _ in range(m + 1)]  # 0=extra,1=missing,2=match
    dp[0][0] = 0.0
    for i in range(1, m + 1):
        dp[i][0] = dp[i - 1][0] - LOGO_FIRST_EXTRA_PENALTY
        choice[i][0] = 0
    for j in range(1, n + 1):
        dp[0][j] = dp[0][j - 1] - LOGO_FIRST_MISSING_PENALTY
        choice[0][j] = 1
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            best = dp[i - 1][j] - LOGO_FIRST_EXTRA_PENALTY
            pick = 0
            missing = dp[i][j - 1] - LOGO_FIRST_MISSING_PENALTY
            if missing > best:
                best, pick = missing, 1
            score = _logo_match_score(strong, junctions, i - 1, j - 1, lead)
            if score is not None and dp[i - 1][j - 1] + score > best:
                best = dp[i - 1][j - 1] + score
                pick = 2
            dp[i][j] = best
            choice[i][j] = pick

    pairs = []
    i, j = m, n
    while i > 0 or j > 0:
        pick = choice[i][j]
        if pick == 2 and i > 0 and j > 0:
            score = _logo_match_score(
                strong, junctions, i - 1, j - 1, lead)
            pairs.append((i - 1, j - 1, float(score or 0.0)))
            i -= 1
            j -= 1
        elif pick == 1 and j > 0:
            j -= 1
        elif i > 0:
            i -= 1
        else:
            j -= 1
    pairs.reverse()

    # DPがロゴを取りこぼしているのに、ロゴ列の順序・間隔・末尾が
    # 話の並びとして整合する場合は、そちらを採用する（初回長尺など
    # 予測周期から大きく外れる構成への対応）。
    sequence_adopted = False
    if scan_range is None and len(pairs) < m:
        sequence = _logo_sequence_pairs(job, strong, junctions, lead)
        if sequence is not None:
            LOGO_LOG.info(
                "logo sequence layout adopted: job=%s logos=%d episodes=%d",
                getattr(job, "title", ""), m, n)
            pairs = sequence
            sequence_adopted = True

    vals = getattr(job, "vals", None) or {}
    expected = getattr(job, "expected", None) or {}
    assigned = {}
    hypotheses = {}
    occurrence_records = []
    matched_strong = set()
    matched_junctions = set()

    def add_assigned(key, seg):
        assigned.setdefault(key, []).append(seg)

    def add_hypothesis(key, position, seg, kind, junction):
        try:
            existing = float(vals.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            existing = 0.0
        hypotheses[key] = {
            "position": float(position),
            "kind": kind,
            "row": int(key[0]), "col": int(key[1]),
            "existing": existing,
            "delta": float(position) - existing,
            "logo_start": float(seg.start),
            "logo_end": float(seg.end),
            "peak_time": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "occurrence": len(occurrence_records),  # filled later
            "lead_prior": float(lead),
        }

    for i, j, score in pairs:
        seg = strong[i]
        junction = junctions[j]
        matched_strong.add(i)
        matched_junctions.add(j)
        est_start = float(seg.end) + lead
        existing = junction["current"]
        delta = est_start - existing
        status = ("first" if junction["first"] else
                  "protected" if junction["protected"] else "assigned")
        record = {
            "index": -1,
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": int(junction["row"]),
            "episode": (job.episode_label(junction["row"])
                        if hasattr(job, "episode_label") else
                        f"E{junction['row'] + 1:02d}"),
            "key": [int(junction["key"][0]), int(junction["key"][1])],
            "status": status,
            "protected": junction["protected"],
            "estimated_start": est_start,
            "estimated_end": float(seg.end),
            "existing_start": existing,
            "delta": delta,
            "time_error": est_start - junction["expected"],
            "match_score": float(score),
            "reason": ("先頭話の開始は設定値のため位置を変更しない"
                       if status == "first" else
                       "固定・除外・手動の境界のため位置を変更しない"
                       if status == "protected" else
                       "開始境界の直前のロゴ"),
        }
        # 前話終了と次話開始がほぼ同じ切り替え点にある形式だけ、
        # 同じロゴを前話終了の根拠にも使う。CMを挟む形式では使わない。
        prev_key = (junction["row"] - 1, COL_END)
        if junction["row"] > 0 and prev_key in vals:
            try:
                prev_current = float(vals[prev_key])
                prev_pred = float(expected.get(prev_key, prev_current))
            except (TypeError, ValueError):
                prev_current = None
            if prev_current is not None:
                gap = junction["expected"] - prev_pred
                if 0.0 <= gap <= LOGO_FIRST_ADJACENT_GAP:
                    prev_protected = ""
                    if boundary_is_locked(job, prev_key[0], prev_key[1]):
                        prev_protected = "locked"
                    elif boundary_is_excluded(job, prev_key[0], prev_key[1]):
                        prev_protected = "excluded"
                    elif prev_key in (getattr(job, "manual", None) or ()):
                        prev_protected = "manual"
                    record["previous_key"] = [int(prev_key[0]),
                                              int(prev_key[1])]
                    record["previous_gap"] = gap
                    record["previous_estimated"] = float(seg.end)
                    record["previous_existing"] = prev_current
                    record["previous_status"] = (
                        "protected" if prev_protected else "assigned")
                    if not prev_protected:
                        add_assigned(prev_key, seg)
                        add_hypothesis(prev_key, float(seg.end), seg,
                                       "prev_end", junction)
                    record["previous_protected"] = prev_protected
        record["index"] = len(occurrence_records)
        occurrence_records.append(record)
        if status == "assigned":
            add_assigned(junction["key"], seg)
            add_hypothesis(junction["key"], est_start, seg,
                           "start", junction)
        elif status in ("first", "protected"):
            # 対応は記録するが、候補・検索中心には使わない。
            pass

    sequence_long_rows = []
    # 終了の探索中心と長尺判定は、ロゴ列採用時だけでなく対応付けが
    # ほぼ全話に付いた場合も作る。再補正でDPが全て対応付けると
    # ロゴ列採用にならず、長尺話の終了が通常話の位置に残るため。
    if sequence_adopted or (pairs and len(pairs) >= max(3, n - 1)):
        # ロゴ間隔が中央値の1.6倍以上ある先頭・最終話は長尺と判定
        # できる（初回1時間SPなど）。外部データベースに頼らず、実測
        # したロゴ列そのものが根拠になる。中段話は対象にしない。
        gaps = [float(strong[i].end) - float(strong[i - 1].end)
                for i in range(1, m)]
        median_gap = _median(gaps) if gaps else None
        if median_gap:
            offset = n - m
            if gaps and gaps[0] >= 1.6 * median_gap and offset == 0:
                sequence_long_rows.append(junctions[0]["row"])
            duration = float(getattr(job, "D", 0.0) or 0.0)
            tail = duration - (float(strong[-1].end) + lead)
            if duration > 0.0 and tail >= 1.6 * median_gap:
                sequence_long_rows.append(junctions[-1]["row"])
        # 開始だけロゴ列に合わせても、終了の探索中心が均一周期の
        # 予測のままだと終了境界が大きくずれ、順序制約で開始まで
        # 引きずられる。ロゴ列から得た開始位置に本編の長さ（長尺は
        # 2倍）を足した位置を、終了境界の探索中心として渡す。
        long_flags = getattr(job, "long", None) or ()
        lengths = []
        for junction in junctions:
            row = junction["row"]
            if row < len(long_flags) and long_flags[row]:
                continue
            try:
                length = (float(expected.get((row, COL_END), 0.0))
                          - float(expected.get((row, COL_START), 0.0)))
            except (TypeError, ValueError):
                continue
            if length > 0.0:
                lengths.append(length)
        if not lengths:
            # 予測が消去済みの再補正では現在値の長さから推定する。
            # ロゴ間隔を大きく超える値は境界ミスとして除く。
            for junction in junctions:
                row = junction["row"]
                if row < len(long_flags) and long_flags[row]:
                    continue
                try:
                    length = (float(vals.get((row, COL_END), 0.0))
                              - float(vals.get((row, COL_START), 0.0)))
                except (TypeError, ValueError):
                    continue
                if 300.0 < length and (
                        not median_gap or length < 1.4 * median_gap):
                    lengths.append(length)
        episode_len = _median(lengths) if lengths else None
        if episode_len:
            starts = {}
            seg_by_row = {}
            for i, j, _score in pairs:
                row = junctions[j]["row"]
                starts[row] = float(strong[i].end) + lead
                seg_by_row[row] = strong[i]
            manual_keys = getattr(job, "manual", None) or ()
            for junction in junctions:
                row = junction["row"]
                start = starts.get(row, junction["expected"])
                factor = (2.0 if row in sequence_long_rows
                          or (row < len(long_flags) and long_flags[row])
                          else 1.0)
                end_est = start + episode_len * factor
                next_start = starts.get(row + 1)
                if next_start is not None:
                    end_est = min(end_est, next_start - 30.0)
                duration = float(getattr(job, "D", 0.0) or 0.0)
                if duration > 0.0:
                    end_est = min(end_est, duration)
                key = (row, COL_END)
                if (key in hypotheses or key in manual_keys
                        or boundary_is_locked(job, row, COL_END)
                        or boundary_is_excluded(job, row, COL_END)):
                    continue
                seg = seg_by_row.get(row) or strong[0]
                add_hypothesis(key, end_est, seg, "sequence_end", junction)

    # 強いが対応しなかった出現（余分なロゴ）。
    for i, seg in enumerate(strong):
        if i in matched_strong:
            continue
        record = {
            "index": len(occurrence_records),
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": None, "episode": None, "key": None,
            "status": "extra", "protected": "",
            "estimated_start": float(seg.end) + lead,
            "estimated_end": float(seg.end),
            "existing_start": None, "delta": None, "time_error": None,
            "match_score": None,
            "reason": "対応する開始境界がない（余分なロゴ）",
        }
        occurrence_records.append(record)
    # 弱い出現（対応付けには使わない）。
    for seg in weak:
        occurrence_records.append({
            "index": len(occurrence_records),
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": None, "episode": None, "key": None,
            "status": "weak", "protected": "",
            "estimated_start": float(seg.end) + lead,
            "estimated_end": float(seg.end),
            "existing_start": None, "delta": None, "time_error": None,
            "match_score": None,
            "reason": f"信頼度が低い（{conf_of(seg):.2f}）",
        })
    occurrence_records.sort(key=lambda o: (o["start"], o["status"]))
    for idx, record in enumerate(occurrence_records):
        record["index"] = idx
    # 対応付けの仮番号を、出現レコードの最終indexへ合わせる。
    by_start = {(round(o["start"], 3), round(o["end"], 3)): o["index"]
                for o in occurrence_records}
    for hyp in hypotheses.values():
        hyp["occurrence"] = by_start.get(
            (round(hyp["logo_start"], 3), round(hyp["logo_end"], 3)),
            hyp.get("occurrence"))

    missing_keys = [junctions[j]["key"] for j in range(n)
                    if j not in matched_junctions]
    return {
        "assigned": assigned,
        "hypotheses": hypotheses,
        "occurrences": occurrence_records,
        "missing_keys": missing_keys,
        "lead_prior": float(lead),
        "lead_source": lead_source,
        "observed_leads": [float(x) for x in observed_leads],
        "assigned_count": sum(1 for o in occurrence_records
                              if o["status"] == "assigned"),
        "matched_count": len(pairs),
        "extra_count": sum(1 for o in occurrence_records
                           if o["status"] == "extra"),
        "weak_count": len(weak),
        "sequence_long_rows": sequence_long_rows,
    }


def run_logo_full_scan(job, detector=None, scan_range=None, on_progress=None,
                       *, read_cache=True, write_cache=True, cache=None,
                       cache_only=False,
                       **scan_kwargs) -> dict:
    """動画全体（または指定範囲）を低負荷で走査し、境界対応まで行う。

    境界値は変更しない。検出した出現を開始境界へ対応付け、対応した
    出現だけを ``assigned`` と ``hypotheses`` に返す。Snapperは
    hypotheses を探索の中心に使い、黒・無音・音声変化で最終位置を決める。
    """
    empty = {"assigned": {}, "hypotheses": {}, "occurrences": [],
             "missing_keys": [], "lead_prior": LOGO_FIRST_LEAD_SECONDS,
             "lead_source": "default", "observed_leads": [],
             "assigned_count": 0, "matched_count": 0,
             "extra_count": 0, "weak_count": 0,
             "segments": [], "stats": {}, "range": None,
             "cache": {"hit": False, "key": None, "path": None}}
    if job is None or not getattr(job, "src", None):
        return empty
    src = job.src
    dur = float(getattr(job, "D", 0.0) or 0.0)
    if scan_range is None:
        scan_range = getattr(job, "scan_range", None)
    if scan_range is not None:
        rng = normalize_scan_range(scan_range, dur)
        if rng is None:
            return empty
        lo, hi = rng
    else:
        lo, hi = 0.0, max(0.0, dur)
    if hi - lo < 0.5:
        return empty
    from logo_detection import LogoDetector
    det = detector if detector is not None else LogoDetector()

    def progress(fraction, phase, hits):
        if on_progress is not None:
            on_progress(float(fraction), str(phase), int(hits))

    from logo_cache import LogoScanCache, scan_params_fingerprint
    cache = cache if cache is not None else LogoScanCache()
    fingerprint = scan_params_fingerprint(det, scan_kwargs)
    cache_info = {"hit": False, "key": None, "path": None}

    cached = cache.load(src, lo, hi, fingerprint) if read_cache else None
    if cached is None and cache_only:
        return None
    if cached is not None:
        segments = cached.segments
        stats = dict(cached.stats)
        stats["cached_scan_seconds"] = float(
            stats.get("scan_seconds", 0.0) or 0.0)
        stats["cached_refine_seconds"] = float(
            stats.get("refine_seconds", 0.0) or 0.0)
        stats["scan_seconds"] = 0.0
        stats["refine_seconds"] = 0.0
        stats["cache_hit"] = True
        cache_info = {"hit": True, "key": cached.key,
                      "path": str(cached.cache_path)}
        progress(1.0, "cache", len(segments))
        LOGO_LOG.info("logo full scan cache hit: job=%s segments=%d",
                      getattr(job, "title", ""), len(segments))
    else:
        segments = det.search_full(src, lo, hi, on_progress=progress,
                                   **scan_kwargs)
        stats = dict(getattr(det, "stats", {}) or {})
        stats["cache_hit"] = False
        if write_cache:
            stored = cache.store(src, lo, hi, fingerprint, segments, stats)
            cache_info["path"] = str(stored) if stored else None
            if stored:
                LOGO_LOG.info("logo full scan cached: job=%s path=%s",
                              getattr(job, "title", ""), stored)

    mapped = map_logo_occurrences(job, segments, scan_range=(lo, hi))
    mapped["segments"] = list(segments)
    mapped["stats"] = stats
    mapped["range"] = (float(lo), float(hi))
    mapped["cache"] = cache_info
    return mapped
