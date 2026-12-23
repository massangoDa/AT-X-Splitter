#!/usr/bin/env python3
"""境界位置の純粋な計算ロジック。

GUIやffmpegには依存しない。周期推定、境界順序の保証、長尺変更の
連鎖、走査範囲の正規化など、入力値だけで決まる処理を置く。
"""

from __future__ import annotations

import math

COL_START = 3   # vals のキーにおける「開始」列
COL_END = 4     # vals のキーにおける「終了」列

__all__ = [
    "_median",
    "COL_START",
    "COL_END",
    "auto_period",
    "enforce_boundary_order",
    "enforce_cuts_order",
    "boundary_order_violations",
    "build_cuts",
    "recalc_cuts",
    "boundary_is_locked",
    "boundary_is_excluded",
    "normalize_scan_range",
    "sanitize_middle_end",
    "cap_prev_end_for_next_start",
    "logo_fallback_position",
    "last_end_logo_fallback_allowed",
    "seed_expected_values",
]


def _median(values):
    """有限な数値だけから中央値を求める（空ならNone）。"""
    nums = sorted(float(v) for v in values if math.isfinite(float(v)))
    n = len(nums)
    if not n:
        return None
    mid = n // 2
    if n % 2:
        return nums[mid]
    return (nums[mid - 1] + nums[mid]) / 2.0


def auto_period(D, N, e):
    """1話あたりの周期(秒)を推定。末尾の余り尺あり/なしの2通りのうち、2.5分刻みに近い方を採用"""
    if N == 1:
        return e
    p = min([(D - e) / (N - 1), D / N], key=lambda x: abs(x / 150 - round(x / 150)))
    g = round(p / 150) * 150
    return g if abs(p - g) < 20 else round(p)


def _weighted_median(pairs):
    """(値, 重み) の重み付き中央値を返す。"""
    ordered = sorted(pairs)
    threshold = sum(w for _v, w in ordered) / 2.0
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative > threshold:
            return value
    return ordered[-1][0]


def _isotonic_median(values, weights):
    """単調非減少で、重み付き絶対誤差が最小の近似列を返す（PAVA）。

    順序に反する区間は1つのブロックにまとめ、ブロック内の全境界を
    重み付き中央値へ寄せる。重い境界（信頼できる境界）は中央値に
    なりやすく、軽い境界の方が大きく動く。
    """
    pools = []          # [[index, ...], ...]
    for i in range(len(values)):
        pool = [i]
        while pools:
            prev = pools[-1]
            prev_median = _weighted_median(
                [(values[j], weights[j]) for j in prev])
            pool_median = _weighted_median(
                [(values[j], weights[j]) for j in pool])
            if prev_median <= pool_median:
                break
            pool = pools.pop() + pool
        pools.append(pool)
    result = list(values)
    for pool in pools:
        median = _weighted_median([(values[j], weights[j]) for j in pool])
        for j in pool:
            result[j] = median
    return result


def enforce_boundary_order(values, D, *, hard=(), manual=(), logo_starts=()):
    """境界列 0 <= S0 <= E0 <= S1 <= E1 <= ... <= D を必ず満たすよう直す。

    Args:
        values: {(行, 列): 時刻}。列3=開始、列4=終了。存在する境界
            だけを対象にし、それ以外のキーはそのまま返す。
        D: 動画の総時間（秒）。0以下なら上限なしとして扱う。
        hard: 絶対に動かさない境界（固定・自動検出の対象外）。
            hard同士が既に順序に反している場合だけは、順序を優先して
            開始側を残し、終了側を動かす（両立しないため）。
        manual: 手動で確定した境界。自動境界より優先して残す。
        logo_starts: AT-Xロゴで裏付けられた開始境界。手動境界より
            優先して残す（開始はほぼずれず、終了がずれるため）。

    優先順位は 固定・除外 > ロゴ確定開始 > 手動 > 自動 で、同じ
    優先順位なら開始を終了より優先する。したがって通常の重なり
    （前話の終了 > 次話の開始、開始 > 自話の終了）は、開始を動かさず
    終了側を詰めて解消する。

    Returns:
        (修正後の dict, {キー: (修正前, 修正後)})。入力は変更しない。
    """
    keys = sorted(
        (key for key in values
         if isinstance(key, tuple) and len(key) == 2
         and isinstance(key[0], int) and key[0] >= 0 and key[1] in (3, 4)),
        key=lambda key: (key[0], 0 if key[1] == 3 else 1))
    result = dict(values)
    if not keys:
        return result, {}
    limit = float(D) if D and float(D) > 0 else math.inf
    hard = set(hard or ())
    manual = set(manual or ())
    logo_starts = set(logo_starts or ())

    cleaned = []
    fallback = 0.0
    for key in keys:
        try:
            value = float(values[key])
        except (TypeError, ValueError):
            value = fallback
        if not math.isfinite(value):
            value = fallback
        value = min(max(value, 0.0), limit)
        cleaned.append(value)
        fallback = value

    def weight(key):
        if key in hard:
            base = 10_000_000.0
        elif key in logo_starts:
            base = 100_000.0
        elif key in manual:
            base = 10_000.0
        else:
            base = 1.0
        # 同じ優先順位では開始を残し、終了を動かす。
        return base * (10.0 if key[1] == 3 else 1.0)

    weights = [weight(key) for key in keys]
    hard_idx = [i for i, key in enumerate(keys) if key in hard]
    hard_ordered = all(cleaned[a] <= cleaned[b]
                       for a, b in zip(hard_idx, hard_idx[1:]))
    if hard_ordered:
        # 固定・除外境界を不動のアンカーとして区間ごとに直す。
        fixed = list(cleaned)
        anchors = [-1] + hard_idx + [len(keys)]
        for left, right in zip(anchors, anchors[1:]):
            segment = list(range(left + 1, right))
            if not segment:
                continue
            lo = cleaned[left] if left >= 0 else 0.0
            hi = cleaned[right] if right < len(keys) else limit
            adjusted = _isotonic_median(
                [cleaned[i] for i in segment],
                [weights[i] for i in segment])
            for i, value in zip(segment, adjusted):
                fixed[i] = min(max(value, lo), hi)
    else:
        # 固定同士が矛盾する既存状態では、順序そのものを優先する。
        fixed = [min(max(value, 0.0), limit)
                 for value in _isotonic_median(cleaned, weights)]

    changed = {}
    for key, value in zip(keys, fixed):
        result[key] = value
        try:
            old = float(values[key])
        except (TypeError, ValueError):
            old = None
        if old is None or not math.isfinite(old) or abs(value - old) > 1e-9:
            changed[key] = (old, value)
    return result, changed


def enforce_cuts_order(cuts, D, *, hard=(), manual=(), logo_starts=()):
    """[(開始, 終了), ...] に enforce_boundary_order を適用して返す。"""
    values = {}
    for row, (start, end) in enumerate(cuts):
        values[(row, 3)] = start
        values[(row, 4)] = end
    fixed, _changed = enforce_boundary_order(
        values, D, hard=hard, manual=manual, logo_starts=logo_starts)
    return [(fixed[(row, 3)], fixed[(row, 4)])
            for row in range(len(cuts))]


def boundary_order_violations(values):
    """順序に反する隣接境界の組 [(前キー, 後キー, 前値, 後値), ...] を返す。"""
    keys = sorted(
        (key for key in values
         if isinstance(key, tuple) and len(key) == 2
         and isinstance(key[0], int) and key[0] >= 0 and key[1] in (3, 4)
         and isinstance(values[key], (int, float))
         and math.isfinite(float(values[key]))),
        key=lambda key: (key[0], 0 if key[1] == 3 else 1))
    return [(a, b, float(values[a]), float(values[b]))
            for a, b in zip(keys, keys[1:])
            if float(values[a]) > float(values[b]) + 1e-9]


def build_cuts(D, N, e, p, skip, long=None):
    """long[k]=Trueの話は本編がe×2(例: 24分→48分)で、その分だけ以降の開始が後ろにずれる

    周期 p が本編長 e より短い設定などでも、前話の終了が次話の開始を
    越えないよう、開始位置の格子を残して終了側を詰める。
    """
    long = long or [False] * N
    cuts, slot = [], 0.0
    for k in range(N):
        L = e * 2 if long[k] else e
        cuts.append((slot + skip, min(slot + L, D)))
        slot += p + (e if long[k] else 0)
    return enforce_cuts_order(cuts, D)


def recalc_cuts(cuts, D, row, delta, locked=None, manual=None):
    """長尺設定の変更を、変更した話から最終話まで連鎖的に反映する。

    `row` 話の長さが `delta` 秒だけ変わるものとして、その話の終了位置
    を動かす。以降の話は、変更前の「前の話の終了からの間隔」と
    「その話自身の長さ」をそのまま使い、前の話の新しい終了位置から
    順に開始・終了を計算し直す。固定の24分などで全話を並べ直すのでは
    なく、境界補正や手動修正で得た実際の境界情報を引き継ぐ。

    すべての境界は 0 <= 開始 <= 終了 <= D に収める。動画の終端 D を
    超える分は、最終話側の終了位置を D で切り詰める。

    固定された境界（`locked`）は位置を変えない。固定境界に到達したら
    その位置を起点に、以降の話の間隔・長さの連鎖を続ける。

    Args:
        cuts: 変更前の [(開始, 終了), ...]（秒）。長さは len(cuts) 話。
        D: 元動画の総時間（秒）。
        row: 長尺設定を変更した話の index。
        delta: 終了位置の変化量（秒）。長尺ONは +本編の長さ、OFFは負値。
        locked: 固定された境界 {(行, 列), ...}（列3=開始 / 列4=終了）。
            自動検出の対象外もここに含めて渡す。
        manual: 手動で確定した境界。順序の調整では自動境界より残す。

    Returns:
        再計算後の [(開始, 終了), ...]。cuts と同じ長さの新しいリスト。
    """
    n = len(cuts)
    if n == 0 or not (0 <= row < n):
        return enforce_cuts_order(cuts, D, hard=locked, manual=manual)
    limit = max(float(D), 0.0)
    locked = set(locked or ())
    C_S, C_E = 3, 4

    def clamp(t):
        return min(max(float(t), 0.0), limit)

    old = [(clamp(s), max(clamp(e), clamp(s))) for s, e in cuts]
    result = list(cuts)

    # 変更した話より前の境界はそのまま返す（一切書き換えない）。
    # prev_end_* は k > row の各反復の前に、直前の話の値で更新される。
    prev_end_old = prev_end_new = 0.0

    for k in range(row, n):
        s, e = old[k]
        length = e - s
        if k == row:
            # 1. 変更した話: 終了位置だけを delta 秒動かす（開始位置は保持）。
            new_s, new_e = s, clamp(e + delta)
        else:
            # 2. 以降の話: 変更前の間隔と長さを保ったまま連鎖させる。
            gap = s - prev_end_old
            new_s = clamp(prev_end_new + gap)
            new_e = clamp(new_s + length)

        # 固定された境界は元の位置を維持する。開始だけが固定された場合は、
        # 話の長さを保つため終了位置を固定開始から計算し直す。
        if (k, C_S) in locked:
            new_s = s
            if k > row and (k, C_E) not in locked:
                new_e = clamp(s + length)
        if (k, C_E) in locked:
            new_e = e
            if (k, C_S) not in locked and new_s > new_e:
                # 終了が固定されていれば、開始を終了までに収める。
                new_s = new_e

        new_s, new_e = clamp(new_s), clamp(new_e)

        result[k] = (new_s, new_e)
        prev_end_old, prev_end_new = e, new_e

    # 最後に全境界の順序を保証する。変更した話より前は通常そのまま
    # だが、既に順序に反していた場合だけはここで直す（開始を残し、
    # 終了側を詰める。固定・除外は動かさない）。
    return enforce_cuts_order(result, limit, hard=locked, manual=manual)


def boundary_is_locked(job, row, col):
    """指定した境界そのものが固定されているか。

    隣接する話の開始・終了と時刻が同じでも、別の境界として固定状態を
    個別に判定する。一方を固定しても、もう一方は固定されない。
    """
    return (row, col) in job.locked


def boundary_is_excluded(job, row, col):
    """指定した境界が自動検出の対象外になっているか。

    固定（locked）とは独立した状態で、時間的な位置の保護ではなく
    「自動補正・再検証で解析しない」ことを表す。隣接する同位置の
    境界へ状態を伝播させず、手動編集は禁止しない。
    """
    return (row, col) in (getattr(job, "excluded", None) or ())


def normalize_scan_range(scan_range, dur):
    """指定範囲を (開始秒, 終了秒) に正規化する。無効なら None（全体）。

    Win（GUI）とSnapperの両方から使い、同じ規則で範囲を解釈する。
    """
    if scan_range is None:
        return None
    try:
        lo, hi = float(scan_range[0]), float(scan_range[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return None
    limit = max(float(dur or 0.0), 0.0)
    lo = min(max(lo, 0.0), limit)
    hi = min(max(hi, 0.0), limit)
    if hi - lo <= 1e-6:
        return None
    return lo, hi


def sanitize_middle_end(row, last_row, start, end, exp, episode_len):
    """中段話の終了境界がアニメとしてあり得ない長さなら予測位置へ戻す。

    中段話は長尺にも短尺にもならない。検出結果が本編の長さの
    0.55倍未満か1.45倍超なら境界ミスなので、探索中心（ロゴ列から
    導いた終了推定など）が妥当な範囲にある場合だけそちらを採用する。
    先頭話と最終話は長尺があり得るため対象外。
    """
    if end is None or start is None or not episode_len:
        return end
    if row <= 0 or row >= last_row:
        return end
    length = float(end) - float(start)
    if 0.55 * episode_len <= length <= 1.45 * episode_len:
        return end
    exp_length = float(exp) - float(start)
    if 0.55 * episode_len <= exp_length <= 1.45 * episode_len:
        return float(exp)
    # 探索中心まで外れている場合は「開始＋本編の長さ」を候補として
    # 採用する。あり得ない長さのまま残すより、後で候補から直せる。
    return float(start) + float(episode_len)


def cap_prev_end_for_next_start(prev_end, next_start, min_gap):
    """次話開始の評価用に、前話終了の基準位置へ上限を付ける。

    終了境界を検出できなかった場合、探索中心をそのまま prev_end に
    すると、次話開始が探索中心+min_gap以内にある構成では正しい開始
    候補まで順序フィルタで除外される。境界値そのものではなく、次話
    開始を評価するための基準だけを少し手前へ戻す。
    """
    if prev_end is None or next_start is None:
        return prev_end
    return min(float(prev_end), float(next_start) - float(min_gap) - 0.001)


def logo_fallback_position(existing, logo_expected, *, min_shift=120.0):
    """証拠が無い境界で、古い予測格子よりロゴ由来位置を優先するか決める。

    ロゴ列から得た探索中心と現在値が大きく離れているのに黒・無音の
    根拠が見つからなかった場合、現在値を残すと数分〜数十分ずれた
    境界になる。近い場合は従来どおり現在値を維持し、大きく離れた
    場合だけロゴ由来の推定位置を返す。
    """
    if existing is None or logo_expected is None:
        return None
    if abs(float(logo_expected) - float(existing)) < float(min_shift):
        return None
    return float(logo_expected)


def last_end_logo_fallback_allowed(existing, start, episode_len, *,
                                   long_row=False):
    """最終話終了でロゴ推定位置へ倒してよいか。

    最終話は通常より長い特番や末尾構成があり得る。現在値の長さが
    本編長の0.55〜1.45倍（長尺ならその2倍基準）で説明できる場合は、
    根拠が読めなかっただけで開始+通常長へ戻さない。現在値が明らかな
    古い格子で長さが破綻している場合だけフォールバックを許す。
    """
    if existing is None or start is None or not episode_len:
        return True
    expected = float(episode_len) * (2.0 if long_row else 1.0)
    if expected <= 0.0:
        return True
    ratio = (float(existing) - float(start)) / expected
    return ratio < 0.55 or ratio > 1.45


def seed_expected_values(vals, expected, *, protected=(), duration=None):
    """補正開始前に表示・現在値をロゴ由来の推定位置へ寄せる。

    Snapperへ渡す既存候補は呼び出し側で先に固定するため、ここで
    valsを推定位置へ寄せても検出評価は変わらない。寄せないと、
    開始だけロゴ位置へ進み終了が古い周期格子に残って、補正途中で
    長尺話が30分・次話が0秒のように見える。順序調整で確定済み
    終了が未処理の古い開始へ詰められる問題も避けられる。
    """
    protected = set(protected or ())
    changed = {}
    for key, pos in (expected or {}).items():
        if key in protected or key not in vals:
            continue
        try:
            pos = float(pos)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pos):
            continue
        if duration is not None:
            pos = min(max(pos, 0.0), float(duration))
        if vals[key] != pos:
            changed[key] = (vals[key], pos)
            vals[key] = pos
    return changed
