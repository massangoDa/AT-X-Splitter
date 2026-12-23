#!/usr/bin/env python3
"""AT-Xロゴ学習Phase 1: 最終分割結果の記録と集計。

ここで記録するのは「分割が正常完了した時点の境界」であり、
ユーザーが全境界を確認済みという意味ではない。そのため
``verified`` は常に False とし、将来の事前分布・仮説順位付けの
材料としてだけ使う。検出や境界決定の挙動は変更しない。

保存先は既存のゲート学習イベントと同じ JSONL
（``logo-gate-events.jsonl``）で、``ATX_LOGO_GATE_LOG`` の
パス上書きと ``off`` を尊重する。元ファイルのフルパスは記録しない。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import math
import os
import statistics
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

LOG = logging.getLogger("atx.learning")

FINAL_SCHEMA = 2
FINAL_EVENT_TYPE = "final"
LEARNING_LOG_ENV = "ATX_LOGO_GATE_LOG"

COL_START = 3
COL_END = 4

# logo_scan_info から final イベントへ写してよい項目。
# cache_path のようなローカルパスを含む項目は意図的に含めない。
_SCAN_INFO_KEYS = (
    "state",
    "mode",
    "gate_mode",
    "segments",
    "matched",
    "assigned",
    "extra",
    "missing",
    "weak",
    "lead_prior",
    "lead_source",
    "scan_seconds",
    "refine_seconds",
    "scan_errors",
    "refine_errors",
    "cache_hit",
)
_GATE_KEYS = ("decision", "reasons", "gate_seconds", "mode")
_OCCURRENCE_KEYS = (
    "row",
    "status",
    "start",
    "end",
    "similarity",
    "confidence",
    "scale",
    "frames",
)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _float_or_none(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _rounded(value: Optional[float], digits: int = 3) -> Optional[float]:
    return round(value, digits) if value is not None else None


def _key_set(value: Any) -> set[tuple[int, int]]:
    result: set[tuple[int, int]] = set()
    for item in value or ():
        try:
            row, col = item
            result.add((int(row), int(col)))
        except (TypeError, ValueError):
            continue
    return result


def _row_set(value: Any) -> set[int]:
    result: set[int] = set()
    for item in value or ():
        row = _int_or_none(item)
        if row is not None:
            result.add(row)
    return result


def source_fingerprint(path: Any) -> str:
    """元ファイルを識別する決定的なハッシュを返す。

    パスそのものや現在時刻は含めない。statできない場合も、
    パス文字列をハッシュ化した決定的な値を返す。
    """
    if not path:
        payload = "atx-splitter:source:none"
    else:
        try:
            resolved = Path(path).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            resolved = Path(str(path))
        try:
            stat = resolved.stat()
            payload = (
                f"atx-splitter:source:{resolved}:"
                f"{stat.st_size}:{stat.st_mtime_ns}"
            )
        except OSError:
            payload = f"atx-splitter:source:{resolved}:statfail"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _whitelist_scan_info(info: Any) -> dict[str, Any]:
    if not isinstance(info, Mapping):
        return {}
    result = {key: copy.deepcopy(info[key])
              for key in _SCAN_INFO_KEYS if key in info}
    gate = info.get("gate")
    if isinstance(gate, Mapping):
        result["gate"] = {key: copy.deepcopy(gate[key])
                          for key in _GATE_KEYS if key in gate}
    return result


def _normalize_occurrences(value: Any) -> list[dict[str, Any]]:
    occurrences: list[dict[str, Any]] = []
    for item in value or ():
        if isinstance(item, Mapping):
            occurrences.append({
                key: copy.deepcopy(item[key])
                for key in _OCCURRENCE_KEYS if key in item
            })
        else:
            # LogoSegment相当のオブジェクトが渡された場合の保険。
            occurrences.append({
                "row": _get(item, "row"),
                "status": _get(item, "status"),
                "start": _get(item, "start"),
                "end": _get(item, "end"),
                "similarity": _get(item, "similarity"),
                "confidence": _get(item, "confidence"),
                "scale": _get(_get(item, "peak"), "scale"),
                "frames": _get(item, "frames"),
            })
    return occurrences


def make_split_snapshot(job: Any) -> dict[str, Any]:
    """分割開始直前の必要項目だけをコピーする。

    Job全体は複製しない。候補・診断レポート・Qt寄りの状態を
    持ち込まないため、finalイベントに必要な値だけを切り取る。
    """
    n = max(0, _int_or_none(_get(job, "N", 0)) or 0)
    labels: list[str] = []
    episode_label = _get(job, "episode_label")
    for row in range(n):
        label = None
        if callable(episode_label):
            try:
                label = str(episode_label(row))
            except Exception:  # noqa: BLE001 - 表示名で記録を止めない
                label = None
        labels.append(label or f"E{row + 1:02d}")

    vals = _get(job, "vals", {}) or {}
    data = {
        "title": str(_get(job, "title", "") or ""),
        "season": _get(job, "season"),
        "first": _get(job, "first"),
        "N": n,
        "D": _float_or_none(_get(job, "D")) or 0.0,
        "src": _get(job, "src"),
        "vals": {key: value for key, value in dict(vals).items()},
        "checked": list(_get(job, "checked", []) or []),
        "long": list(_get(job, "long", []) or []),
        "manual": _key_set(_get(job, "manual")),
        "locked": _key_set(_get(job, "locked")),
        "excluded": _key_set(_get(job, "excluded")),
        "long_user": _row_set(_get(job, "long_user")),
        "logo_long_rows": _row_set(_get(job, "logo_long_rows")),
        "episode_labels": labels,
        "logo_occurrences": _normalize_occurrences(
            _get(job, "logo_occurrences")),
        "logo_scan_info": _whitelist_scan_info(
            _get(job, "logo_scan_info")),
    }
    return {"job_token": id(job), "data": data}


def should_record_final(snapshot: Any, job: Any, clean: bool) -> bool:
    """finalイベントを記録してよい完了状態か判定する。"""
    if not clean or not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("job_token") != id(job):
        return False
    data = snapshot.get("data")
    if not isinstance(data, Mapping):
        return False
    n = _int_or_none(data.get("N")) or 0
    checked = data.get("checked") or []
    return n > 0 and len(checked) >= n and all(bool(checked[row])
                                                 for row in range(n))


def _median_iqr(values: Sequence[float]) -> dict[str, Optional[float]]:
    clean = [float(value) for value in values
             if _float_or_none(value) is not None]
    if not clean:
        return {"count": 0, "median": None, "q1": None,
                "q3": None, "iqr": None}
    ordered = sorted(clean)
    if len(ordered) == 1:
        q1 = q3 = ordered[0]
    else:
        # statistics.quantiles の排他的方式で四分位を取る。
        q1, _median, q3 = statistics.quantiles(
            ordered, n=4, method="exclusive")
    return {
        "count": len(ordered),
        "median": _rounded(statistics.median(ordered)),
        "q1": _rounded(q1),
        "q3": _rounded(q3),
        "iqr": _rounded(q3 - q1),
    }


def build_final_event(snapshot_or_job: Any) -> dict[str, Any]:
    """スナップショット（またはJob相当）からfinalイベントを作る。"""
    if (isinstance(snapshot_or_job, Mapping)
            and isinstance(snapshot_or_job.get("data"), Mapping)):
        data = snapshot_or_job["data"]
    elif isinstance(snapshot_or_job, Mapping) and "vals" in snapshot_or_job:
        data = snapshot_or_job
    else:
        data = make_split_snapshot(snapshot_or_job)["data"]

    n = max(0, _int_or_none(_get(data, "N", 0)) or 0)
    duration = _float_or_none(_get(data, "D")) or 0.0
    vals = _get(data, "vals", {}) or {}
    checked = list(_get(data, "checked", []) or [])
    long_flags = list(_get(data, "long", []) or [])
    manual = _key_set(_get(data, "manual"))
    locked = _key_set(_get(data, "locked"))
    excluded = _key_set(_get(data, "excluded"))
    long_user = _row_set(_get(data, "long_user"))
    logo_long_rows = _row_set(_get(data, "logo_long_rows"))
    labels = list(_get(data, "episode_labels", []) or [])

    details: list[dict[str, Any]] = []
    starts: list[float] = []
    ends: list[float] = []
    for row in range(n):
        start = _float_or_none(vals.get((row, COL_START)))
        end = _float_or_none(vals.get((row, COL_END)))
        if start is not None:
            starts.append(start)
        if end is not None:
            ends.append(end)
        is_long = bool(long_flags[row]) if row < len(long_flags) else False
        if not is_long:
            long_source = None
        elif row in long_user:
            long_source = "user"
        elif row in logo_long_rows:
            long_source = "logo"
        else:
            long_source = "unknown"
        details.append({
            "row": row,
            "label": labels[row] if row < len(labels) else f"E{row + 1:02d}",
            "start": _rounded(start),
            "end": _rounded(end),
            "length": (_rounded(end - start)
                       if start is not None and end is not None else None),
            "long": is_long,
            "long_source": long_source,
            "checked": bool(checked[row]) if row < len(checked) else False,
            "s_manual": (row, COL_START) in manual,
            "e_manual": (row, COL_END) in manual,
            "s_locked": (row, COL_START) in locked,
            "e_locked": (row, COL_END) in locked,
            "s_excluded": (row, COL_START) in excluded,
            "e_excluded": (row, COL_END) in excluded,
            # 自動補正直後の基準値を保持していないため、推測しない。
            "manual_delta_start": None,
            "manual_delta_end": None,
        })

    start_intervals = [
        _rounded(details[row + 1]["start"] - details[row]["start"])
        for row in range(n - 1)
        if details[row]["start"] is not None
        and details[row + 1]["start"] is not None
    ]
    end_to_next_start = [
        _rounded(details[row + 1]["start"] - details[row]["end"])
        for row in range(n - 1)
        if details[row]["end"] is not None
        and details[row + 1]["start"] is not None
    ]

    info = _whitelist_scan_info(_get(data, "logo_scan_info"))
    occurrences = _normalize_occurrences(_get(data, "logo_occurrences"))
    normalized_occurrences: list[dict[str, Any]] = []
    leads: list[float] = []
    for occurrence in occurrences:
        row = _int_or_none(occurrence.get("row"))
        status = occurrence.get("status")
        start = _float_or_none(occurrence.get("start"))
        end = _float_or_none(occurrence.get("end"))
        lead = None
        if (row is not None and 0 <= row < n
                and status in ("assigned", "first", "protected")
                and details[row]["start"] is not None and end is not None):
            lead = _rounded(details[row]["start"] - end)
            leads.append(lead)
        normalized_occurrences.append({
            "row": row,
            "status": status,
            "start": _rounded(start),
            "end": _rounded(end),
            "duration": (_rounded(end - start)
                         if start is not None and end is not None else None),
            "similarity": _rounded(
                _float_or_none(occurrence.get("similarity")), 6),
            "confidence": _rounded(
                _float_or_none(occurrence.get("confidence")), 6),
            "scale": _rounded(_float_or_none(occurrence.get("scale")), 6),
            "frames": _int_or_none(occurrence.get("frames")),
            "lead": lead,
        })

    if any(occ["row"] == 0
           and occ["status"] in ("assigned", "first", "protected")
           for occ in normalized_occurrences):
        e01_logo: Optional[bool] = True
    elif info.get("mode") == "full" and info.get("state") == "done":
        e01_logo = False
    else:
        # ゲート省略時など、全体走査していない場合は不明。
        e01_logo = None

    def info_int(key: str) -> Optional[int]:
        return _int_or_none(info[key]) if key in info else None

    def info_float(key: str) -> Optional[float]:
        return _rounded(_float_or_none(info[key])) if key in info else None

    gate_info = info.get("gate") if isinstance(info.get("gate"), Mapping) else None
    gate = None
    if gate_info:
        gate = {
            "decision": gate_info.get("decision"),
            "reasons": copy.deepcopy(gate_info.get("reasons")),
            "gate_seconds": _rounded(
                _float_or_none(gate_info.get("gate_seconds"))),
            "mode": gate_info.get("mode"),
        }

    event: dict[str, Any] = {
        "schema": FINAL_SCHEMA,
        "event_type": FINAL_EVENT_TYPE,
        "recorded_at": time.time(),
        "title": str(_get(data, "title", "") or ""),
        "season": _get(data, "season"),
        "first": _get(data, "first"),
        "episodes": n,
        "duration": _rounded(duration),
        "source_fingerprint": source_fingerprint(_get(data, "src")),
        "label_source": "split_completed",
        "verified": False,
        "episodes_detail": details,
        "head": _rounded(starts[0]) if starts else None,
        "tail": _rounded(duration - ends[-1]) if ends and duration > 0 else None,
        "start_intervals": start_intervals,
        "end_to_next_start": end_to_next_start,
        "interval_median": (_rounded(statistics.median(start_intervals))
                            if start_intervals else None),
        "interval_min": min(start_intervals) if start_intervals else None,
        "interval_max": max(start_intervals) if start_intervals else None,
        "logo_stats": {
            "state": info.get("state"),
            "mode": info.get("mode"),
            "gate_mode": info.get("gate_mode"),
            "occurrence_count": len(normalized_occurrences),
            "segment_count": info_int("segments"),
            "matched": info_int("matched"),
            "assigned": info_int("assigned"),
            "extra": info_int("extra"),
            "missing": info_int("missing"),
            "weak": info_int("weak"),
            "cache_hit": (bool(info["cache_hit"])
                          if "cache_hit" in info else None),
            "scan_errors": info_int("scan_errors"),
            "refine_errors": info_int("refine_errors"),
            "lead_prior": info_float("lead_prior"),
            "lead_source": info.get("lead_source"),
            "scan_seconds": info_float("scan_seconds"),
            "refine_seconds": info_float("refine_seconds"),
            "e01_logo": e01_logo,
        },
        "gate": gate,
        "logo_occurrences": normalized_occurrences,
        "lead_stats": _median_iqr(leads),
    }
    event["fingerprint"] = event_fingerprint(event)
    return event


def event_fingerprint(event: Mapping[str, Any]) -> str:
    """同じ元ファイル・同じ最終境界かどうかを判定する指紋。"""
    details = event.get("episodes_detail")
    if not isinstance(details, list):
        details = []
    bounds = []
    for detail in details:
        if not isinstance(detail, Mapping):
            continue
        bounds.append({
            "row": _int_or_none(detail.get("row")),
            "start": _rounded(_float_or_none(detail.get("start"))),
            "end": _rounded(_float_or_none(detail.get("end"))),
            "long": bool(detail.get("long")),
            "checked": bool(detail.get("checked")),
        })
    payload = {
        "source_fingerprint": event.get("source_fingerprint"),
        "episodes": _int_or_none(event.get("episodes")),
        "bounds": bounds,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def default_log_path() -> Optional[Path]:
    """既存ゲートイベントと同じ保存先を返す。offならNone。"""
    env = os.environ.get(LEARNING_LOG_ENV)
    if env:
        return None if env.strip().lower() == "off" else Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "atx-splitter" / "logo-gate-events.jsonl"


def append_final_event(event: Mapping[str, Any],
                       path: Optional[Path] = None) -> bool:
    """重複を避けてfinalイベントを追記する。追記したらTrue。"""
    dest = path if path is not None else default_log_path()
    if dest is None:
        return False
    try:
        fingerprint = event_fingerprint(event)
        if dest.exists():
            with dest.open("r", encoding="utf-8") as file:
                for line in file:
                    try:
                        existing = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(existing, Mapping):
                        continue
                    if existing.get("event_type") != FINAL_EVENT_TYPE:
                        continue
                    existing_fingerprint = existing.get("fingerprint")
                    if not isinstance(existing_fingerprint, str):
                        existing_fingerprint = event_fingerprint(existing)
                    if existing_fingerprint == fingerprint:
                        return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        record = dict(event)
        record["fingerprint"] = fingerprint
        with dest.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record, ensure_ascii=False,
                                  default=str) + "\n")
        return True
    except Exception:  # noqa: BLE001 - 記録失敗で分割を止めない
        LOG.exception("failed to append final learning event")
        return False


def _empty_summary() -> dict[str, Any]:
    return {
        "final_events": 0,
        "malformed_lines": 0,
        "malformed_final_events": 0,
        "gate_decisions": {},
        "false_skip_candidates": 0,
        "gate_seconds": _median_iqr([]),
        "interval_distribution_minutes": {},
        "head": _median_iqr([]),
        "tail": _median_iqr([]),
        "lead": _median_iqr([]),
        "e01_logo_known": 0,
        "e01_logo_count": 0,
        "e01_logo_ratio": None,
        "long_positions": {"first": 0, "middle": 0, "last": 0},
        "manual_boundaries": 0,
        "total_boundaries": 0,
        "manual_ratio": None,
    }


def summarize_events(path: Optional[Path] = None) -> dict[str, Any]:
    """JSONLを集計する。壊れた行や旧形式イベントでも落ちない。"""
    summary = _empty_summary()
    dest = path if path is not None else default_log_path()
    if dest is None or not dest.exists():
        return summary

    finals: list[Mapping[str, Any]] = []
    seen_fingerprints: set[str] = set()
    gate_seconds: list[float] = []

    try:
        lines = dest.read_text(encoding="utf-8").splitlines()
    except OSError:
        LOG.exception("failed to read learning events: %s", dest)
        return summary

    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            summary["malformed_lines"] += 1
            continue
        if not isinstance(event, Mapping):
            summary["malformed_lines"] += 1
            continue

        event_type = event.get("event_type")
        if event_type == "decision":
            decision = event.get("decision")
            if isinstance(decision, str) and decision:
                decisions = summary["gate_decisions"]
                decisions[decision] = decisions.get(decision, 0) + 1
            seconds = _float_or_none(event.get("gate_seconds"))
            if seconds is not None:
                gate_seconds.append(seconds)
        elif event_type == "outcome":
            outcome = event.get("outcome")
            if (isinstance(outcome, Mapping)
                    and outcome.get("false_skip_candidate") is True):
                summary["false_skip_candidates"] += 1
        elif event_type == FINAL_EVENT_TYPE:
            details = event.get("episodes_detail")
            if not isinstance(details, list) or not details:
                summary["malformed_final_events"] += 1
                continue
            fingerprint = event.get("fingerprint")
            if not isinstance(fingerprint, str) or not fingerprint:
                fingerprint = event_fingerprint(event)
            if fingerprint in seen_fingerprints:
                continue
            seen_fingerprints.add(fingerprint)
            finals.append(event)

    summary["final_events"] = len(finals)
    summary["gate_seconds"] = _median_iqr(gate_seconds)

    intervals: list[float] = []
    heads: list[float] = []
    tails: list[float] = []
    leads: list[float] = []
    for event in finals:
        for value in event.get("start_intervals") or ():
            interval = _float_or_none(value)
            if interval is not None:
                intervals.append(interval)
        head = _float_or_none(event.get("head"))
        if head is not None:
            heads.append(head)
        tail = _float_or_none(event.get("tail"))
        if tail is not None:
            tails.append(tail)
        for occurrence in event.get("logo_occurrences") or ():
            if isinstance(occurrence, Mapping):
                lead = _float_or_none(occurrence.get("lead"))
                if lead is not None:
                    leads.append(lead)

        logo_stats = event.get("logo_stats")
        if isinstance(logo_stats, Mapping):
            e01_logo = logo_stats.get("e01_logo")
            if isinstance(e01_logo, bool):
                summary["e01_logo_known"] += 1
                if e01_logo:
                    summary["e01_logo_count"] += 1

        episodes = _int_or_none(event.get("episodes")) or 0
        for detail in event.get("episodes_detail") or ():
            if not isinstance(detail, Mapping):
                continue
            summary["total_boundaries"] += 2
            if detail.get("s_manual"):
                summary["manual_boundaries"] += 1
            if detail.get("e_manual"):
                summary["manual_boundaries"] += 1
            if detail.get("long"):
                row = _int_or_none(detail.get("row"))
                if row == 0:
                    summary["long_positions"]["first"] += 1
                elif episodes > 0 and row == episodes - 1:
                    summary["long_positions"]["last"] += 1
                else:
                    summary["long_positions"]["middle"] += 1

    distribution: dict[str, int] = {}
    for interval in intervals:
        minute = str(int(round(interval / 60.0)))
        distribution[minute] = distribution.get(minute, 0) + 1
    summary["interval_distribution_minutes"] = dict(
        sorted(distribution.items(), key=lambda item: int(item[0])))
    summary["head"] = _median_iqr(heads)
    summary["tail"] = _median_iqr(tails)
    summary["lead"] = _median_iqr(leads)
    if summary["e01_logo_known"]:
        summary["e01_logo_ratio"] = round(
            summary["e01_logo_count"] / summary["e01_logo_known"], 3)
    if summary["total_boundaries"]:
        summary["manual_ratio"] = round(
            summary["manual_boundaries"] / summary["total_boundaries"], 3)
    return summary


def _format_stats(name: str, stats: Mapping[str, Any]) -> str:
    if not stats.get("count"):
        return f"{name}: データなし"
    return (
        f"{name}: 中央値 {stats['median']} / "
        f"Q1 {stats['q1']} / Q3 {stats['q3']} / "
        f"IQR {stats['iqr']}（{stats['count']}件）"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="AT-X Splitter ロゴ学習イベント集計")
    parser.add_argument("--json", action="store_true",
                        help="JSON形式で出力")
    parser.add_argument("--logpath", type=Path, default=None,
                        help="イベントJSONLのパス")
    args = parser.parse_args(argv)

    summary = summarize_events(args.logpath)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print(f"finalイベント: {summary['final_events']}件")
    print(f"gate判定: {summary['gate_decisions']}")
    print(f"false_skip_candidate: {summary['false_skip_candidates']}件")
    print(_format_stats("gate_seconds", summary["gate_seconds"]))
    print("開始間隔分布（分）: "
          f"{summary['interval_distribution_minutes']}")
    print(_format_stats("head", summary["head"]))
    print(_format_stats("tail", summary["tail"]))
    print(_format_stats("lead", summary["lead"]))
    if summary["e01_logo_ratio"] is None:
        print("E01ロゴ: データなし")
    else:
        print(f"E01ロゴ: {summary['e01_logo_count']}/"
              f"{summary['e01_logo_known']} "
              f"({summary['e01_logo_ratio']:.1%})")
    print(f"長尺位置: {summary['long_positions']}")
    if summary["manual_ratio"] is None:
        print("手動境界: データなし")
    else:
        print(f"手動境界: {summary['manual_boundaries']}/"
              f"{summary['total_boundaries']} "
              f"({summary['manual_ratio']:.1%})")
    if summary["malformed_lines"] or summary["malformed_final_events"]:
        print(f"壊れた行: {summary['malformed_lines']}件 / "
              f"壊れたfinalイベント: "
              f"{summary['malformed_final_events']}件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
