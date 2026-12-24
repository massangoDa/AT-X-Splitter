#!/usr/bin/env python3
"""AT-Xロゴ全体走査の条件付き省略（ゲート）判定と学習イベント記録。

自動補正では、まずE02以降の予測開始位置±12秒だけを窓走査する。
全境界で強いロゴが予測どおりに並んでいれば全体走査を省略し、
少しでも説明できない要素があれば全体走査へ進む。

誤って省略すると境界ズレや余分なロゴを見逃すため、判定は保守的にする。
「分からない」は省略ではなく全体走査（full）か判定保留（abstain）にする。
abstain も呼び出し側では全体走査として扱う。

判定のたびに、特徴量と結果をJSON Linesへ追記する。これは将来の
作品をまたいだ学習（閾値較正）の材料であり、動画フレームは含まない。
記録はローカルのみで、失敗しても検出処理は止めない。
"""

from __future__ import annotations

import json
import os
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

GATE_MODE_ENV = "ATX_LOGO_GATE_MODE"   # skip（既定） / log / off
GATE_LOG_ENV = "ATX_LOGO_GATE_LOG"     # パス、または off
GATE_SCHEMA = 1


@dataclass(frozen=True)
class LogoGateConfig:
    """ゲート閾値。緩める変更は学習イベントの実測を見てから行う。"""

    min_episodes: int = 4
    min_eligible: int = 3
    strong_confidence: float = 0.65
    expected_lead: float = 2.5        # 予測開始 - ロゴ終了（秒）
    lead_median_min: float = -2.0
    lead_median_max: float = 8.0
    lead_range_max: float = 3.0       # lead の最大-最小
    lead_drift_max: float = 3.0       # 回帰直線で見た先頭→末尾の変化量
    segment_duration_min: float = 1.5
    segment_duration_max: float = 8.0


def gate_mode_from_env(default: str = "skip") -> str:
    mode = str(os.environ.get(GATE_MODE_ENV, default)).strip().lower()
    return mode if mode in ("skip", "log", "off") else default


def _median(values: Sequence[float]) -> Optional[float]:
    return float(statistics.median(values)) if values else None


def default_log_path() -> Optional[Path]:
    """ゲート・学習イベントの保存先。offならNone。"""
    env = os.environ.get(GATE_LOG_ENV)
    if env:
        return None if env.strip().lower() == "off" else Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "atx-splitter" / "logo-gate-events.jsonl"


def _slope_total(xs: Sequence[float], ys: Sequence[float]) -> float:
    """回帰直線の傾き × x範囲。累積ドリフトの大きさ（秒）。"""
    if len(xs) < 2:
        return 0.0
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 0:
        return 0.0
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    return float(slope * (max(xs) - min(xs)))


def evaluate_logo_gate(job: Any, windows: Sequence[Any],
                       results: Mapping[Any, Sequence[Any]],
                       config: LogoGateConfig = LogoGateConfig(),
                       predicted_starts: Optional[Mapping[Any, float]] = None) -> dict:
    """窓走査結果から全体走査を省略してよいか判定する。

    Args:
        job: N / D / vals / long / scan_range を持つJob。
        windows: logo_scan_windows の戻り値 [((row, col), (lo, hi)), ...]。
            skip_first=True で作ったもの（E01を含まない）を想定する。
        results: run_logo_scan の戻り値 {境界キー: [LogoSegment]}。

    Returns:
        JSON化できる dict。decision は "skip" / "full" / "abstain"。
        reasons は判定理由のコード一覧、features は学習用の特徴量。
    """
    vals = getattr(job, "vals", None) or {}
    n = int(getattr(job, "N", 0) or 0)
    duration = float(getattr(job, "D", 0.0) or 0.0)
    reasons: list[str] = []

    starts = [float(vals[(r, 3)]) for r in range(n) if (r, 3) in vals]
    intervals = [b - a for a, b in zip(starts, starts[1:])]
    last_end = float(vals[(n - 1, 4)]) if n > 0 and (n - 1, 4) in vals else None

    eligible_rows: list[int] = []
    strong_rows: list[int] = []
    missing_rows: list[int] = []
    weak_rows: list[int] = []
    extra_strong = 0
    leads: list[float] = []
    lead_rows: list[float] = []
    confidences: list[float] = []
    scales: list[float] = []
    seg_durations: list[float] = []

    for key, _window in windows:
        row = int(key[0])
        eligible_rows.append(row)
        predicted = (predicted_starts.get(key)
                     if predicted_starts is not None else vals.get(key))
        if predicted is None:
            missing_rows.append(row)
            continue
        segs = list(results.get(key) or ())
        strong = [s for s in segs
                  if float(getattr(s, "confidence", 0.0))
                  >= config.strong_confidence]
        if not segs:
            missing_rows.append(row)
            continue
        if not strong:
            weak_rows.append(row)
            continue
        # 予測leadに最も近い強い区間を本命とし、残りは余分として数える。
        best = min(
            strong,
            key=lambda s: abs((float(predicted) - float(s.end))
                              - config.expected_lead))
        extra_strong += len(strong) - 1
        strong_rows.append(row)
        leads.append(float(predicted) - float(best.end))
        lead_rows.append(float(row))
        confidences.append(float(best.confidence))
        peak = getattr(best, "peak", None)
        if peak is not None and getattr(peak, "scale", None) is not None:
            scales.append(float(peak.scale))
        seg_durations.append(float(best.end) - float(best.start))

    lead_median = _median(leads)
    lead_range = (max(leads) - min(leads)) if leads else None
    lead_drift = _slope_total(lead_rows, leads) if leads else 0.0

    features = {
        "episodes": n,
        "duration": duration,
        "eligible": len(eligible_rows),
        "strong": len(strong_rows),
        "missing_rows": missing_rows,
        "weak_rows": weak_rows,
        "extra_strong": extra_strong,
        "leads": [round(v, 3) for v in leads],
        "lead_median": lead_median,
        "lead_range": lead_range,
        "lead_drift": round(lead_drift, 3),
        "confidence_min": min(confidences) if confidences else None,
        "scale_median": _median(scales),
        "segment_duration_median": _median(seg_durations),
        "period_median": _median(intervals),
        "head": starts[0] if starts else None,
        "tail": (duration - last_end) if last_end is not None else None,
        "long_count": sum(1 for v in (getattr(job, "long", None) or ()) if v),
        "scan_range": bool(getattr(job, "scan_range", None)),
    }

    # 判定保留: ゲートの前提が成り立たない場合は全体走査へ回す。
    if features["scan_range"]:
        reasons.append("scan_range")
    if features["long_count"]:
        reasons.append("long_episode")
    if n < config.min_episodes:
        reasons.append("too_few_episodes")
    if len(eligible_rows) < config.min_eligible:
        reasons.append("too_few_eligible")
    if reasons:
        return {"schema": GATE_SCHEMA, "decision": "abstain",
                "reasons": reasons, "features": features}

    # 全体走査が必要な兆候。1つでもあれば省略しない。
    if missing_rows:
        reasons.append("missing_logo")
    if weak_rows:
        reasons.append("weak_logo")
    if extra_strong:
        reasons.append("extra_strong_logo")
    if lead_median is None or not (
            config.lead_median_min <= lead_median <= config.lead_median_max):
        reasons.append("lead_out_of_range")
    if lead_range is None or lead_range > config.lead_range_max:
        reasons.append("lead_scatter")
    if abs(lead_drift) > config.lead_drift_max:
        reasons.append("lead_drift")
    if any(not (config.segment_duration_min <= d
                <= config.segment_duration_max) for d in seg_durations):
        reasons.append("segment_duration")
    if reasons:
        return {"schema": GATE_SCHEMA, "decision": "full",
                "reasons": reasons, "features": features}

    return {"schema": GATE_SCHEMA, "decision": "skip",
            "reasons": ["regular_layout"], "features": features}


def estimate_probe_layout(job: Any, probe_results: Mapping[Any, Sequence[Any]],
                          config: LogoGateConfig = LogoGateConfig()) -> Optional[dict]:
    """序盤2境界の広い探索結果から実際の周期と開始位置列を推定する。

    初期周期が系統的にずれている場合、±12秒の窓では全境界が外れる。
    E02/E03付近を広く探してロゴ間隔を求めれば、周期を補正して
    全境界を再確認できる。推定できなければ None。
    """
    vals = getattr(job, "vals", None) or {}
    rows = sorted(int(key[0]) for key in probe_results)
    if len(rows) < 2:
        return None
    row_a, row_b = rows[0], rows[1]
    if row_b <= row_a:
        return None
    predicted_period = None
    if (row_a, 3) in vals and (row_b, 3) in vals:
        predicted_period = ((float(vals[(row_b, 3)]) - float(vals[(row_a, 3)]))
                            / (row_b - row_a))

    def strong_segments(row):
        return [seg for seg in (probe_results.get((row, 3)) or ())
                if float(getattr(seg, "confidence", 0.0))
                >= config.strong_confidence
                and config.segment_duration_min
                <= float(seg.end) - float(seg.start)
                <= config.segment_duration_max]

    best = None
    for seg_a in strong_segments(row_a):
        for seg_b in strong_segments(row_b):
            period = (float(seg_b.end) - float(seg_a.end)) / (row_b - row_a)
            if period < 300.0 or period > 7200.0:
                continue
            # 初期周期から大きく外れた組み合わせは別ロゴの可能性が高い。
            if (predicted_period is not None
                    and abs(period - predicted_period) > 240.0):
                continue
            score = (abs(period - predicted_period)
                     if predicted_period is not None else 0.0)
            if best is None or score < best[0]:
                best = (score, period, seg_a, seg_b)
    if best is None:
        return None
    _score, period, seg_a, _seg_b = best
    base_start = float(seg_a.end) + config.expected_lead
    estimated = {
        (row, 3): base_start + (row - row_a) * period
        for row in range(int(getattr(job, "N", 0) or 0))
    }
    return {
        "period": float(period),
        "predicted_period": predicted_period,
        "base_row": row_a,
        "base_logo_end": float(seg_a.end),
        "estimated_starts": estimated,
    }


def default_gate_log_path() -> Optional[Path]:
    env = os.environ.get(GATE_LOG_ENV)
    if env:
        return None if env.strip().lower() == "off" else Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "atx-splitter" / "logo-gate-events.jsonl"


def append_gate_event(event: Mapping[str, Any],
                      path: Optional[Path] = None) -> Optional[Path]:
    """学習イベントを1行追記する。失敗しても例外にしない。"""
    dest = path if path is not None else default_gate_log_path()
    if dest is None:
        return None
    try:
        record = dict(event)
        record.setdefault("schema", GATE_SCHEMA)
        record.setdefault("recorded_at", time.time())
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False,
                               default=str) + "\n")
        return dest
    except Exception:  # noqa: BLE001 - 記録失敗で検出を止めない
        return None


__all__ = [
    "GATE_LOG_ENV",
    "GATE_MODE_ENV",
    "GATE_SCHEMA",
    "LogoGateConfig",
    "append_gate_event",
    "default_gate_log_path",
    "estimate_probe_layout",
    "evaluate_logo_gate",
    "gate_mode_from_env",
]
