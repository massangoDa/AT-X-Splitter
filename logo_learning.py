#!/usr/bin/env python3
"""AT-Xロゴ学習: 最終分割結果・自動結果との差分記録と集計。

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

FINAL_SCHEMA = 3
AUTO_SCHEMA = 1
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
    "col",
    "status",
    "start",
    "end",
    "similarity",
    "confidence",
    "scale",
    "frames",
)
_DETECTION_KEYS = (
    "row",
    "col",
    "start",
    "end",
    "similarity",
    "confidence",
    "frames",
    "peak_time",
    "scale",
    "zscore",
    "status",
    "episode",
    "reason",
)
_CANDIDATE_LIMIT = 30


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
    detections = info.get("detections")
    if isinstance(detections, Sequence) and not isinstance(
            detections, (str, bytes)):
        result["detections"] = [
            {key: copy.deepcopy(item[key])
             for key in _DETECTION_KEYS if key in item}
            for item in detections if isinstance(item, Mapping)
        ]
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



def _serialize_candidate(candidate: Any) -> Optional[dict[str, Any]]:
    pos = _float_or_none(_get(candidate, "pos"))
    if pos is None:
        return None
    result: dict[str, Any] = {"pos": _rounded(pos)}
    for key in ("black", "silence", "audio", "scene", "logo", "thumb",
                "evidence", "score"):
        value = _float_or_none(_get(candidate, key))
        if value is not None:
            result[key] = _rounded(value, 6)
    for key in ("existing", "manual", "duration", "chosen"):
        result[key] = bool(_get(candidate, key, False))
    reason = _get(candidate, "reason")
    if reason:
        result["reason"] = str(reason)
    return result


def _serialize_candidates(candidates: Any) -> list[dict[str, Any]]:
    items = []
    for candidate in candidates or ():
        item = _serialize_candidate(candidate)
        if item is not None:
            items.append(item)
    # 採用候補と高スコア候補を優先して残し、位置順に戻す。
    items.sort(
        key=lambda item: (
            bool(item.get("chosen")),
            float(item.get("score", item.get("evidence", 0.0)) or 0.0),
        ),
        reverse=True,
    )
    items = items[:_CANDIDATE_LIMIT]
    items.sort(key=lambda item: item["pos"])
    return items


def _serialize_candidates_by_key(
        value: Any, keys: Optional[set[tuple[int, int]]] = None,
) -> list[dict[str, Any]]:
    result = []
    if not isinstance(value, Mapping):
        return result
    for key in sorted(value, key=lambda item: (str(type(item)), str(item))):
        try:
            row, col = int(key[0]), int(key[1])
        except (TypeError, ValueError, IndexError):
            continue
        if keys is not None and (row, col) not in keys:
            continue
        items = _serialize_candidates(value.get(key))
        if items:
            result.append({"row": row, "col": col, "items": items})
    result.sort(key=lambda item: (item["row"], item["col"]))
    return result


def _serialize_decisions(
        value: Any, keys: Optional[set[tuple[int, int]]] = None,
) -> list[dict[str, Any]]:
    result = []
    for decision in value or ():
        row = _int_or_none(_get(decision, "row"))
        col = _int_or_none(_get(decision, "col"))
        if row is None or col is None:
            continue
        if keys is not None and (row, col) not in keys:
            continue
        item: dict[str, Any] = {"row": row, "col": col}
        for key in ("exp", "existing", "prev_end", "chosen",
                    "logo_expected", "logo_delta"):
            item[key] = _rounded(_float_or_none(_get(decision, key)))
        for key in ("source", "reason"):
            value_text = _get(decision, key)
            item[key] = str(value_text) if value_text else None
        for key in ("manual", "locked", "excluded"):
            item[key] = bool(_get(decision, key, False))
        item["candidates"] = _serialize_candidates(
            _get(decision, "candidates"))
        result.append(item)
    result.sort(key=lambda item: (item["row"], item["col"]))
    return result


def _logo_detections(info: Any) -> list[dict[str, Any]]:
    clean = _whitelist_scan_info(info)
    detections = clean.get("detections")
    return copy.deepcopy(detections) if isinstance(detections, list) else []


def make_auto_snapshot(
        job: Any, *, scope_kind: str = "full",
        start_row: Optional[int] = None, cancelled: bool = False,
        hit: Optional[int] = None,
        keys: Optional[Sequence[tuple[int, int]]] = None,
) -> dict[str, Any]:
    """自動補正直後の境界・候補・ロゴ情報を学習用に固定する。

    境界判定には使わない。最終境界との差分と候補再生評価のため、
    Job全体ではなく必要な値だけをJSON化できる形でコピーする。
    """
    key_set = None
    if keys is not None:
        key_set = {(int(row), int(col)) for row, col in keys}
    vals = _get(job, "vals", {}) or {}
    manual = _key_set(_get(job, "manual"))
    locked = _key_set(_get(job, "locked"))
    excluded = _key_set(_get(job, "excluded"))
    boundaries = []
    if isinstance(vals, Mapping):
        for key in sorted(vals, key=lambda item: (str(type(item)), str(item))):
            try:
                row, col = int(key[0]), int(key[1])
            except (TypeError, ValueError, IndexError):
                continue
            if key_set is not None and (row, col) not in key_set:
                continue
            pos = _float_or_none(vals.get(key))
            if pos is None:
                continue
            boundaries.append({
                "row": row,
                "col": col,
                "pos": _rounded(pos),
                "manual": (row, col) in manual,
                "locked": (row, col) in locked,
                "excluded": (row, col) in excluded,
            })
    boundaries.sort(key=lambda item: (item["row"], item["col"]))

    anomaly = _get(job, "anomaly_report")
    anomaly_info = None
    if anomaly is not None:
        anomaly_info = {
            "review_count": _int_or_none(_get(anomaly, "review_count")),
            "global_issues": [
                str(item) for item in (_get(anomaly, "global_issues") or ())
            ],
        }

    return {
        "schema": AUTO_SCHEMA,
        "recorded_at": time.time(),
        "scope_kind": str(scope_kind or "full"),
        "start_row": start_row,
        "cancelled": bool(cancelled),
        "hit": _int_or_none(hit),
        "boundaries": boundaries,
        "long": [bool(item) for item in (_get(job, "long", []) or [])],
        "long_user": sorted(_row_set(_get(job, "long_user"))),
        "logo_long_rows": sorted(_row_set(_get(job, "logo_long_rows"))),
        "candidates": _serialize_candidates_by_key(
            _get(job, "snap_candidates"), key_set),
        "decisions": _serialize_decisions(
            _get(job, "snap_report"), key_set),
        "logo_occurrences": _normalize_occurrences(
            _get(job, "logo_occurrences")),
        "logo_detections": _logo_detections(_get(job, "logo_scan_info")),
        "logo_scan_info": _whitelist_scan_info(
            _get(job, "logo_scan_info")),
        "anomaly": anomaly_info,
        "scope_history": [{
            "scope_kind": str(scope_kind or "full"),
            "start_row": start_row,
            "cancelled": bool(cancelled),
            "hit": _int_or_none(hit),
            "keys": ([[row, col] for row, col in sorted(key_set)]
                     if key_set is not None else None),
        }],
    }


def merge_auto_snapshot(
        existing: Any, new: Mapping[str, Any],
) -> dict[str, Any]:
    """部分再検証の結果を既存の自動スナップショットへ重ねる。"""
    if not isinstance(existing, Mapping) or not existing:
        return copy.deepcopy(dict(new))
    result = copy.deepcopy(dict(existing))

    def merge_by_key(field: str) -> None:
        merged = {}
        for item in result.get(field) or ():
            if isinstance(item, Mapping):
                merged[(item.get("row"), item.get("col"))] = item
        for item in new.get(field) or ():
            if isinstance(item, Mapping):
                merged[(item.get("row"), item.get("col"))] = copy.deepcopy(item)
        result[field] = [merged[key] for key in sorted(
            merged, key=lambda key: (key[0] is None, key[0], key[1]))]

    merge_by_key("boundaries")
    merge_by_key("candidates")
    merge_by_key("decisions")
    for field in ("long", "long_user", "logo_long_rows",
                  "logo_occurrences", "logo_detections",
                  "logo_scan_info", "anomaly"):
        if new.get(field) not in (None, [], {}):
            result[field] = copy.deepcopy(new[field])
    result["recorded_at"] = new.get("recorded_at", result.get("recorded_at"))
    result["scope_kind"] = new.get("scope_kind", result.get("scope_kind"))
    result["start_row"] = new.get("start_row")
    result["cancelled"] = bool(new.get("cancelled"))
    result["hit"] = new.get("hit")
    history = list(result.get("scope_history") or ())
    history.extend(copy.deepcopy(list(new.get("scope_history") or ())))
    result["scope_history"] = history
    return result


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
        "auto_snapshot": copy.deepcopy(_get(job, "auto_snapshot")),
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
    auto_snapshot = _get(data, "auto_snapshot")
    if not isinstance(auto_snapshot, Mapping):
        auto_snapshot = None
    auto_bounds: dict[tuple[int, int], float] = {}
    if auto_snapshot:
        for item in auto_snapshot.get("boundaries") or ():
            if not isinstance(item, Mapping):
                continue
            row = _int_or_none(item.get("row"))
            col = _int_or_none(item.get("col"))
            pos = _float_or_none(item.get("pos"))
            if row is not None and col is not None and pos is not None:
                auto_bounds[(row, col)] = pos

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
        auto_start = auto_bounds.get((row, COL_START))
        auto_end = auto_bounds.get((row, COL_END))
        delta_start = (start - auto_start
                       if start is not None and auto_start is not None
                       else None)
        delta_end = (end - auto_end
                     if end is not None and auto_end is not None else None)
        details.append({
            "row": row,
            "label": labels[row] if row < len(labels) else f"E{row + 1:02d}",
            "start": _rounded(start),
            "end": _rounded(end),
            "auto_start": _rounded(auto_start),
            "auto_end": _rounded(auto_end),
            "delta_start": _rounded(delta_start),
            "delta_end": _rounded(delta_end),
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
            "manual_delta_start": (
                _rounded(delta_start)
                if (row, COL_START) in manual else None),
            "manual_delta_end": (
                _rounded(delta_end)
                if (row, COL_END) in manual else None),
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
    if not occurrences:
        detections = info.get("detections")
        if (not detections and auto_snapshot
                and isinstance(auto_snapshot.get("logo_detections"), list)):
            detections = auto_snapshot["logo_detections"]
        mode = str(info.get("mode") or "")
        status = "gate_window" if mode == "gate-window" else "window"
        for detection in detections or ():
            if not isinstance(detection, Mapping):
                continue
            occurrences.append({
                "row": detection.get("row"),
                "col": detection.get("col"),
                "status": detection.get("status") or status,
                "start": detection.get("start"),
                "end": detection.get("end"),
                "similarity": detection.get("similarity"),
                "confidence": detection.get("confidence"),
                "scale": detection.get("scale"),
                "frames": detection.get("frames"),
            })
    normalized_occurrences: list[dict[str, Any]] = []
    leads: list[float] = []
    for occurrence in occurrences:
        row = _int_or_none(occurrence.get("row"))
        col = _int_or_none(occurrence.get("col"))
        status = occurrence.get("status")
        start = _float_or_none(occurrence.get("start"))
        end = _float_or_none(occurrence.get("end"))
        lead = None
        if (row is not None and 0 <= row < n
                and col in (None, COL_START)
                and status in ("assigned", "first", "protected",
                               "gate_window", "window")
                and details[row]["start"] is not None and end is not None):
            lead = _rounded(details[row]["start"] - end)
            leads.append(lead)
        normalized_occurrences.append({
            "row": row,
            "col": col,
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
           and occ.get("col") in (None, COL_START)
           and occ["status"] in ("assigned", "first", "protected",
                                 "gate_window", "window")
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

    correction_deltas = []
    for detail in details:
        for key in ("delta_start", "delta_end"):
            value = _float_or_none(detail.get(key))
            if value is not None:
                correction_deltas.append(value)
    correction = {
        "available": bool(auto_snapshot and correction_deltas),
        "boundaries": len(correction_deltas),
        "changed_over_0_05": sum(
            1 for value in correction_deltas if abs(value) > 0.05),
        "changed_over_1": sum(
            1 for value in correction_deltas if abs(value) > 1.0),
        "changed_over_5": sum(
            1 for value in correction_deltas if abs(value) > 5.0),
        "mean_abs": (_rounded(statistics.fmean(
            abs(value) for value in correction_deltas))
            if correction_deltas else None),
        "median_abs": (_rounded(statistics.median(
            abs(value) for value in correction_deltas))
            if correction_deltas else None),
        "max_abs": (_rounded(max(abs(value) for value in correction_deltas))
                    if correction_deltas else None),
    }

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
        "auto": copy.deepcopy(auto_snapshot) if auto_snapshot else None,
        "correction": correction,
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
    auto = event.get("auto")
    auto_bounds = []
    auto_scope = None
    auto_cancelled = None
    if isinstance(auto, Mapping):
        auto_scope = auto.get("scope_kind")
        auto_cancelled = bool(auto.get("cancelled"))
        for item in auto.get("boundaries") or ():
            if isinstance(item, Mapping):
                auto_bounds.append({
                    "row": _int_or_none(item.get("row")),
                    "col": _int_or_none(item.get("col")),
                    "pos": _rounded(_float_or_none(item.get("pos"))),
                })
    payload = {
        "source_fingerprint": event.get("source_fingerprint"),
        "episodes": _int_or_none(event.get("episodes")),
        "bounds": bounds,
        "auto_bounds": auto_bounds,
        "auto_scope": auto_scope,
        "auto_cancelled": auto_cancelled,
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
        "auto_events": 0,
        "correction_boundaries": 0,
        "correction_changed_over_0_05": 0,
        "correction_changed_over_1": 0,
        "correction_changed_over_5": 0,
        "correction_abs": _median_iqr([]),
        "correction_start_abs": _median_iqr([]),
        "correction_end_abs": _median_iqr([]),
        "correction_max_abs": None,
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
    correction_abs: list[float] = []
    correction_start_abs: list[float] = []
    correction_end_abs: list[float] = []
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

        if isinstance(event.get("auto"), Mapping):
            summary["auto_events"] += 1
        episodes = _int_or_none(event.get("episodes")) or 0
        for detail in event.get("episodes_detail") or ():
            if not isinstance(detail, Mapping):
                continue
            summary["total_boundaries"] += 2
            if detail.get("s_manual"):
                summary["manual_boundaries"] += 1
            if detail.get("e_manual"):
                summary["manual_boundaries"] += 1
            for key, bucket in (
                    ("delta_start", correction_start_abs),
                    ("delta_end", correction_end_abs)):
                value = _float_or_none(detail.get(key))
                if value is not None:
                    correction_abs.append(abs(value))
                    bucket.append(abs(value))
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
    summary["correction_boundaries"] = len(correction_abs)
    summary["correction_changed_over_0_05"] = sum(
        1 for value in correction_abs if value > 0.05)
    summary["correction_changed_over_1"] = sum(
        1 for value in correction_abs if value > 1.0)
    summary["correction_changed_over_5"] = sum(
        1 for value in correction_abs if value > 5.0)
    summary["correction_abs"] = _median_iqr(correction_abs)
    summary["correction_start_abs"] = _median_iqr(correction_start_abs)
    summary["correction_end_abs"] = _median_iqr(correction_end_abs)
    summary["correction_max_abs"] = (
        _rounded(max(correction_abs)) if correction_abs else None)
    return summary


def _load_final_events(
        path: Optional[Path] = None,
) -> list[Mapping[str, Any]]:
    dest = path if path is not None else default_log_path()
    if dest is None or not dest.exists():
        return []
    finals: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    try:
        lines = dest.read_text(encoding="utf-8").splitlines()
    except OSError:
        LOG.exception("failed to read learning events: %s", dest)
        return []
    for line in lines:
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, Mapping):
            continue
        if event.get("event_type") != FINAL_EVENT_TYPE:
            continue
        details = event.get("episodes_detail")
        if not isinstance(details, list) or not details:
            continue
        fingerprint = event.get("fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            fingerprint = event_fingerprint(event)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        finals.append(event)
    return finals


def _error_stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "median": None, "max": None,
                "within_0_5": 0, "within_1": 0, "within_5": 0}
    return {
        "count": len(values),
        "mean": _rounded(statistics.fmean(values)),
        "median": _rounded(statistics.median(values)),
        "max": _rounded(max(values)),
        "within_0_5": sum(1 for value in values if value <= 0.5),
        "within_1": sum(1 for value in values if value <= 1.0),
        "within_5": sum(1 for value in values if value <= 5.0),
    }


def replay_events(path: Optional[Path] = None) -> dict[str, Any]:
    """記録済み候補を最終境界と比べ、採否の良し悪しを測る。

    検出を再実行するのではなく、自動補正時に記録した候補と
    スコアを再生する。重み調整前後の比較材料として使う。
    """
    finals = _load_final_events(path)
    auto_errors: list[float] = []
    chosen_errors: list[float] = []
    best_score_errors: list[float] = []
    oracle_errors: list[float] = []
    decision_boundaries = 0
    chosen_is_best = 0
    oracle_better_over_1 = 0
    middle_long_final = 0
    impossible_final = 0

    for event in finals:
        final_bounds: dict[tuple[int, int], float] = {}
        episodes = _int_or_none(event.get("episodes")) or 0
        for detail in event.get("episodes_detail") or ():
            if not isinstance(detail, Mapping):
                continue
            row = _int_or_none(detail.get("row"))
            if row is None:
                continue
            start = _float_or_none(detail.get("start"))
            end = _float_or_none(detail.get("end"))
            if start is not None:
                final_bounds[(row, COL_START)] = start
            if end is not None:
                final_bounds[(row, COL_END)] = end
            if start is not None and end is not None and end <= start:
                impossible_final += 1
            if (detail.get("long") and episodes > 2
                    and row not in (0, episodes - 1)):
                middle_long_final += 1
            for key in ("delta_start", "delta_end"):
                value = _float_or_none(detail.get(key))
                if value is not None:
                    auto_errors.append(abs(value))

        auto = event.get("auto")
        if not isinstance(auto, Mapping):
            continue
        for decision in auto.get("decisions") or ():
            if not isinstance(decision, Mapping):
                continue
            row = _int_or_none(decision.get("row"))
            col = _int_or_none(decision.get("col"))
            if row is None or col is None:
                continue
            final_pos = final_bounds.get((row, col))
            if final_pos is None:
                continue
            candidates = [
                item for item in decision.get("candidates") or ()
                if isinstance(item, Mapping)
                and _float_or_none(item.get("pos")) is not None
            ]
            if not candidates:
                continue
            decision_boundaries += 1
            chosen = next(
                (item for item in candidates if item.get("chosen")), None)
            if chosen is None:
                chosen_pos = _float_or_none(decision.get("chosen"))
                if chosen_pos is not None:
                    chosen = {"pos": chosen_pos}
            best = max(
                candidates,
                key=lambda item: float(
                    item.get("score", item.get("evidence", 0.0)) or 0.0))
            oracle = min(
                candidates,
                key=lambda item: abs(float(item["pos"]) - final_pos))
            if chosen is not None:
                chosen_error = abs(float(chosen["pos"]) - final_pos)
                chosen_errors.append(chosen_error)
                if abs(float(chosen["pos"]) - float(best["pos"])) <= 0.05:
                    chosen_is_best += 1
                oracle_error = abs(float(oracle["pos"]) - final_pos)
                if chosen_error - oracle_error > 1.0:
                    oracle_better_over_1 += 1
            best_score_errors.append(abs(float(best["pos"]) - final_pos))
            oracle_errors.append(abs(float(oracle["pos"]) - final_pos))

    return {
        "final_events": len(finals),
        "auto_boundary_error": _error_stats(auto_errors),
        "decision_boundaries": decision_boundaries,
        "chosen_candidate_error": _error_stats(chosen_errors),
        "best_score_candidate_error": _error_stats(best_score_errors),
        "oracle_candidate_error": _error_stats(oracle_errors),
        "chosen_is_best_score": chosen_is_best,
        "oracle_better_than_chosen_over_1": oracle_better_over_1,
        "middle_long_final": middle_long_final,
        "impossible_final": impossible_final,
    }



def latest_event_detail(
        path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """自動スナップショットを持つ最新finalイベントの境界別詳細。"""
    finals = _load_final_events(path)
    event = next(
        (item for item in reversed(finals)
         if isinstance(item.get("auto"), Mapping)),
        finals[-1] if finals else None,
    )
    if event is None:
        return None
    auto = event.get("auto") if isinstance(event.get("auto"), Mapping) else {}
    decisions = {}
    for decision in auto.get("decisions") or ():
        if isinstance(decision, Mapping):
            decisions[(decision.get("row"), decision.get("col"))] = decision

    rows = []
    for detail in event.get("episodes_detail") or ():
        if not isinstance(detail, Mapping):
            continue
        row = _int_or_none(detail.get("row"))
        auto_start = _float_or_none(detail.get("auto_start"))
        auto_end = _float_or_none(detail.get("auto_end"))
        rows.append({
            "row": row,
            "label": detail.get("label"),
            "long": bool(detail.get("long")),
            "start": detail.get("start"),
            "end": detail.get("end"),
            "auto_start": detail.get("auto_start"),
            "auto_end": detail.get("auto_end"),
            "delta_start": detail.get("delta_start"),
            "delta_end": detail.get("delta_end"),
            "length": detail.get("length"),
            "auto_length": (
                _rounded(auto_end - auto_start)
                if auto_start is not None and auto_end is not None else None),
            "s_manual": bool(detail.get("s_manual")),
            "e_manual": bool(detail.get("e_manual")),
        })

    boundary_details = []
    for (row, col), decision in sorted(
            decisions.items(),
            key=lambda item: (item[0][0] is None, item[0][0], item[0][1])):
        detail = next(
            (item for item in event.get("episodes_detail") or ()
             if isinstance(item, Mapping) and item.get("row") == row),
            {},
        )
        final_pos = _float_or_none(
            detail.get("start" if col == COL_START else "end"))
        candidates = []
        for candidate in decision.get("candidates") or ():
            if not isinstance(candidate, Mapping):
                continue
            pos = _float_or_none(candidate.get("pos"))
            if pos is None:
                continue
            item = dict(candidate)
            item["delta_final"] = (
                _rounded(final_pos - pos) if final_pos is not None else None)
            candidates.append(item)
        candidates.sort(
            key=lambda item: float(
                item.get("score", item.get("evidence", 0.0)) or 0.0),
            reverse=True,
        )
        oracle = None
        if final_pos is not None and candidates:
            oracle = min(
                candidates,
                key=lambda item: abs(float(item["pos"]) - final_pos))
        boundary_details.append({
            "row": row,
            "label": detail.get("label") or f"E{row + 1:02d}",
            "col": col,
            "kind": "start" if col == COL_START else "end",
            "final": _rounded(final_pos),
            "exp": decision.get("exp"),
            "existing": decision.get("existing"),
            "chosen": decision.get("chosen"),
            "source": decision.get("source"),
            "reason": decision.get("reason"),
            "logo_expected": decision.get("logo_expected"),
            "logo_delta": decision.get("logo_delta"),
            "top_candidates": candidates[:5],
            "oracle_candidate": oracle,
        })

    return {
        "title": event.get("title"),
        "episodes": event.get("episodes"),
        "duration": event.get("duration"),
        "head": event.get("head"),
        "tail": event.get("tail"),
        "gate": event.get("gate"),
        "logo_stats": event.get("logo_stats"),
        "correction": event.get("correction"),
        "auto_scope": auto.get("scope_kind"),
        "auto_cancelled": auto.get("cancelled"),
        "rows": rows,
        "boundaries": boundary_details,
    }


def _print_latest_detail(detail: Mapping[str, Any]) -> None:
    print("最新イベント詳細:")
    print(
        f"  {detail.get('title')} / {detail.get('episodes')}話 / "
        f"gate={detail.get('gate')} / auto_scope={detail.get('auto_scope')} "
        f"cancelled={detail.get('auto_cancelled')}")
    for row in detail.get("rows") or ():
        print(
            f"  {row.get('label')}: 長さ 自動={row.get('auto_length')} "
            f"最終={row.get('length')} / "
            f"開始差分={row.get('delta_start')} "
            f"終了差分={row.get('delta_end')} / "
            f"手動 開始={row.get('s_manual')} 終了={row.get('e_manual')} "
            f"長尺={row.get('long')}")
    for boundary in detail.get("boundaries") or ():
        delta_key = (
            "delta_start" if boundary.get("kind") == "start" else "delta_end")
        row_detail = next(
            (row for row in detail.get("rows") or ()
             if row.get("row") == boundary.get("row")), {})
        delta = _float_or_none(row_detail.get(delta_key))
        if boundary.get("kind") == "start" and (
                delta is None or abs(delta) <= 1.0):
            continue
        print(
            f"  {boundary.get('label')} {boundary['kind']}: "
            f"exp={boundary.get('exp')} existing={boundary.get('existing')} "
            f"chosen={boundary.get('chosen')} final={boundary.get('final')} "
            f"source={boundary.get('source')} reason={boundary.get('reason')} "
            f"logo_expected={boundary.get('logo_expected')}")
        for candidate in boundary.get("top_candidates") or ():
            flags = "".join(
                label for label, enabled in (
                    (" chosen", candidate.get("chosen")),
                    (" existing", candidate.get("existing")),
                    (" duration", candidate.get("duration")),
                    (" manual", candidate.get("manual")),
                ) if enabled)
            print(
                f"    cand pos={candidate.get('pos')} "
                f"delta_final={candidate.get('delta_final')} "
                f"score={candidate.get('score')} "
                f"evidence={candidate.get('evidence')} "
                f"black={candidate.get('black')} "
                f"silence={candidate.get('silence')} "
                f"audio={candidate.get('audio')} "
                f"scene={candidate.get('scene')} "
                f"logo={candidate.get('logo')}{flags} "
                f"reason={candidate.get('reason')}")
        oracle = boundary.get("oracle_candidate")
        if oracle:
            print(
                f"    oracle pos={oracle.get('pos')} "
                f"delta_final={oracle.get('delta_final')} "
                f"score={oracle.get('score')} "
                f"evidence={oracle.get('evidence')}")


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
    parser.add_argument("--replay", action="store_true",
                        help="記録済み候補と最終境界の再生評価も表示")
    parser.add_argument("--latest", action="store_true",
                        help="自動記録を持つ最新finalイベントの境界別詳細を表示")
    args = parser.parse_args(argv)

    summary = summarize_events(args.logpath)
    replay = replay_events(args.logpath) if args.replay else None
    latest = latest_event_detail(args.logpath) if args.latest else None
    if args.json:
        output = dict(summary)
        if replay is not None:
            output["replay"] = replay
        if latest is not None:
            output["latest"] = latest
        print(json.dumps(output, ensure_ascii=False, indent=2))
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
    if summary["correction_boundaries"]:
        print(
            "自動→最終の境界差分: "
            f"{summary['correction_boundaries']}境界 / "
            f"0.05秒超 {summary['correction_changed_over_0_05']} / "
            f"1秒超 {summary['correction_changed_over_1']} / "
            f"5秒超 {summary['correction_changed_over_5']} / "
            f"絶対値中央値 {summary['correction_abs']['median']}秒 / "
            f"最大 {summary['correction_max_abs']}秒")
        print(_format_stats("開始差分（絶対値）",
                            summary["correction_start_abs"]))
        print(_format_stats("終了差分（絶対値）",
                            summary["correction_end_abs"]))
    else:
        print("自動→最終の境界差分: データなし")
    if replay is not None:
        print("再生評価:")
        for label, key in (
                ("自動境界", "auto_boundary_error"),
                ("採用候補", "chosen_candidate_error"),
                ("最高スコア候補", "best_score_candidate_error"),
                ("候補内最良", "oracle_candidate_error")):
            stats = replay[key]
            if not stats["count"]:
                print(f"  {label}: データなし")
            else:
                print(
                    f"  {label}: {stats['count']}境界 / "
                    f"平均誤差 {stats['mean']}秒 / "
                    f"中央値 {stats['median']}秒 / 最大 {stats['max']}秒 / "
                    f"1秒以内 {stats['within_1']}/{stats['count']}")
        print(
            "  採用候補が最高スコア: "
            f"{replay['chosen_is_best_score']}/"
            f"{replay['decision_boundaries']}")
        print(
            "  候補内最良が採用候補より1秒超良い: "
            f"{replay['oracle_better_than_chosen_over_1']}境界")
        print(
            "  最終結果の中段長尺: "
            f"{replay['middle_long_final']} / "
            f"開始>=終了: {replay['impossible_final']}")
    if latest is not None:
        _print_latest_detail(latest)
    if summary["malformed_lines"] or summary["malformed_final_events"]:
        print(f"壊れた行: {summary['malformed_lines']}件 / "
              f"壊れたfinalイベント: "
              f"{summary['malformed_final_events']}件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
