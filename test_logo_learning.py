#!/usr/bin/env python3
"""logo_learning.py の単体テスト。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

import logo_learning


class FakeJob:
    C_S = 3
    C_E = 4

    def __init__(self, starts, *, duration=None, episode_length=1438.0,
                 src="/private/secret/example.mp4"):
        self.title = "example"
        self.season = 1
        self.first = 1
        self.N = len(starts)
        self.D = duration if duration is not None else starts[-1] + 1800.0
        self.src = Path(src)
        self.vals = {}
        for row, start in enumerate(starts):
            self.vals[(row, self.C_S)] = float(start)
            self.vals[(row, self.C_E)] = float(start) + episode_length
        self.checked = [True] * self.N
        self.long = [False] * self.N
        self.manual = set()
        self.locked = set()
        self.excluded = set()
        self.long_user = set()
        self.logo_long_rows = set()
        self.logo_occurrences = []
        self.logo_scan_info = {}
        self.snap_candidates = {}
        self.snap_report = []
        self.auto_snapshot = None
        self.anomaly_report = None

    def episode_label(self, row):
        return f"E{row + 1:02d}"


def regular_job():
    job = FakeJob([2.0 + row * 1800.0 for row in range(12)],
                  duration=21602.0)
    job.logo_occurrences = [
        {
            "row": row,
            "status": "first" if row == 0 else "assigned",
            "start": start - 5.5,
            "end": start - 2.0,
            "similarity": 0.95,
            "confidence": 1.0,
            "frames": 4,
        }
        for row, start in enumerate(
            job.vals[(row, job.C_S)] for row in range(job.N))
    ]
    job.logo_scan_info = {
        "state": "done",
        "mode": "full",
        "gate_mode": "skip",
        "segments": 12,
        "matched": 12,
        "assigned": 11,
        "extra": 0,
        "missing": 0,
        "weak": 0,
        "cache_hit": True,
        "cache_path": "/private/secret/cache.json",
        "scan_errors": 0,
        "refine_errors": 0,
        "gate": {
            "decision": "full",
            "reasons": ["probe_failed"],
            "gate_seconds": 24.25,
            "mode": "skip",
        },
    }
    return job


class LogoLearningTests(unittest.TestCase):
    def test_regular_event(self):
        job = regular_job()
        job.manual.add((2, job.C_S))
        job.locked.add((3, job.C_E))
        event = logo_learning.build_final_event(
            logo_learning.make_split_snapshot(job))

        self.assertEqual(event["event_type"], "final")
        self.assertEqual(event["label_source"], "split_completed")
        self.assertFalse(event["verified"])
        self.assertEqual(event["episodes"], 12)
        self.assertEqual(event["head"], 2.0)
        self.assertEqual(event["tail"], 21602.0 - (19802.0 + 1438.0))
        self.assertEqual(event["start_intervals"], [1800.0] * 11)
        self.assertEqual(event["interval_median"], 1800.0)
        self.assertTrue(event["episodes_detail"][2]["s_manual"])
        self.assertTrue(event["episodes_detail"][3]["e_locked"])
        self.assertIsNone(
            event["episodes_detail"][2]["manual_delta_start"])
        self.assertEqual(event["logo_stats"]["matched"], 12)
        self.assertEqual(event["logo_stats"]["extra"], 0)
        self.assertTrue(event["logo_stats"]["e01_logo"])
        self.assertEqual(event["gate"]["decision"], "full")
        self.assertEqual(event["gate"]["gate_seconds"], 24.25)
        self.assertEqual(event["lead_stats"]["median"], 2.0)
        encoded = json.dumps(event, ensure_ascii=False)
        self.assertNotIn("/private/secret", encoded)
        self.assertNotIn("cache_path", encoded)


    def test_auto_snapshot_diff_candidates_and_replay(self):
        job = regular_job()
        job.snap_candidates = {
            (1, job.C_S): [
                SimpleNamespace(
                    pos=1800.0, black=1.0, silence=1.0, audio=0.0,
                    scene=0.0, logo=1.0, thumb=0.0, evidence=104.0,
                    existing=False, manual=False, duration=False,
                    chosen=True),
                SimpleNamespace(
                    pos=1802.0, black=0.0, silence=0.0, audio=0.0,
                    scene=0.0, logo=0.0, thumb=0.0, evidence=0.0,
                    existing=True, manual=False, duration=False,
                    chosen=False),
            ],
        }
        job.snap_report = [
            SimpleNamespace(
                row=1, col=job.C_S, exp=1802.0, existing=1802.0,
                prev_end=1440.0, chosen=1800.0, source="snapper",
                reason="test", manual=False, locked=False,
                excluded=False, logo_expected=1802.0, logo_delta=0.0,
                candidates=[
                    SimpleNamespace(
                        pos=1800.0, black=1.0, silence=1.0, audio=0.0,
                        scene=0.0, logo=1.0, evidence=104.0, score=90.0,
                        existing=False, manual=False, duration=False,
                        chosen=True, reason=""),
                    SimpleNamespace(
                        pos=1802.0, black=0.0, silence=0.0, audio=0.0,
                        scene=0.0, logo=0.0, evidence=0.0, score=40.0,
                        existing=True, manual=False, duration=False,
                        chosen=False, reason=""),
                ]),
        ]
        job.auto_snapshot = logo_learning.make_auto_snapshot(
            job, scope_kind="full", hit=24)

        # 自動結果から開始を2秒、終了を3秒手直しした最終状態。
        job.vals[(1, job.C_S)] += 2.0
        job.vals[(1, job.C_E)] -= 3.0
        job.manual.add((1, job.C_S))
        job.manual.add((1, job.C_E))
        event = logo_learning.build_final_event(
            logo_learning.make_split_snapshot(job))

        detail = event["episodes_detail"][1]
        self.assertEqual(detail["auto_start"], 1802.0)
        self.assertEqual(detail["delta_start"], 2.0)
        self.assertEqual(detail["manual_delta_start"], 2.0)
        self.assertEqual(detail["delta_end"], -3.0)
        self.assertEqual(event["correction"]["boundaries"], 24)
        self.assertEqual(event["correction"]["changed_over_1"], 2)
        self.assertEqual(event["correction"]["max_abs"], 3.0)
        self.assertEqual(
            event["auto"]["candidates"][0]["items"][0]["pos"], 1800.0)
        self.assertTrue(
            event["auto"]["decisions"][0]["candidates"][0]["chosen"])

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            self.assertTrue(logo_learning.append_final_event(event, path))
            summary = logo_learning.summarize_events(path)
            self.assertEqual(summary["auto_events"], 1)
            self.assertEqual(summary["correction_boundaries"], 24)
            self.assertEqual(summary["correction_changed_over_1"], 2)
            self.assertEqual(summary["correction_max_abs"], 3.0)

            replay = logo_learning.replay_events(path)
            self.assertEqual(replay["decision_boundaries"], 1)
            self.assertEqual(
                replay["chosen_candidate_error"]["mean"], 4.0)
            self.assertEqual(
                replay["best_score_candidate_error"]["mean"], 4.0)
            self.assertEqual(
                replay["oracle_candidate_error"]["mean"], 2.0)
            self.assertEqual(replay["chosen_is_best_score"], 1)
            self.assertEqual(
                replay["oracle_better_than_chosen_over_1"], 1)
            latest = logo_learning.latest_event_detail(path)
            self.assertEqual(latest["rows"][1]["delta_start"], 2.0)
            self.assertEqual(latest["rows"][1]["auto_length"], 1438.0)
            self.assertEqual(latest["boundaries"][0]["kind"], "start")
            self.assertEqual(
                latest["boundaries"][0]["oracle_candidate"]["pos"], 1802.0)

    def test_gate_window_detections_produce_lead_and_e01(self):
        job = FakeJob([2.0, 1802.0], duration=3602.0)
        job.logo_scan_info = {
            "state": "done",
            "mode": "gate-window",
            "gate_mode": "skip",
            "segments": 2,
            "gate": {
                "decision": "skip",
                "reasons": ["regular_layout"],
                "gate_seconds": 10.0,
                "mode": "skip",
            },
            "detections": [
                {
                    "row": 0, "col": job.C_S, "start": -3.5,
                    "end": 0.0, "similarity": 0.95,
                    "confidence": 1.0, "frames": 4,
                    "cache_path": "/private/secret/cache.json",
                },
                {
                    "row": 1, "col": job.C_S, "start": 1796.5,
                    "end": 1800.0, "similarity": 0.95,
                    "confidence": 1.0, "frames": 4,
                },
            ],
        }
        event = logo_learning.build_final_event(job)
        self.assertTrue(event["logo_stats"]["e01_logo"])
        self.assertEqual(event["lead_stats"]["median"], 2.0)
        self.assertEqual(
            [item["status"] for item in event["logo_occurrences"]],
            ["gate_window", "gate_window"])
        self.assertNotIn(
            "/private/secret", json.dumps(event, ensure_ascii=False))

    def test_merge_auto_snapshot_replaces_partial_keys(self):
        job = regular_job()
        existing = logo_learning.make_auto_snapshot(job)
        job.vals[(2, job.C_S)] += 5.0
        partial = logo_learning.make_auto_snapshot(
            job, scope_kind="tail", start_row=2,
            keys=[(2, job.C_S)])
        merged = logo_learning.merge_auto_snapshot(existing, partial)
        bounds = {(item["row"], item["col"]): item["pos"]
                  for item in merged["boundaries"]}
        self.assertEqual(bounds[(2, job.C_S)], 3607.0)
        self.assertEqual(bounds[(1, job.C_S)], 1802.0)
        self.assertEqual(len(merged["scope_history"]), 2)

    def test_long_first_and_variable_period(self):
        starts = [2.0, 3302.0, 4982.0, 6662.0, 8342.0]
        job = FakeJob(starts, duration=10122.0)
        job.long[0] = True
        job.logo_long_rows.add(0)
        event = logo_learning.build_final_event(job)
        self.assertEqual(event["start_intervals"],
                         [3300.0, 1680.0, 1680.0, 1680.0])
        self.assertTrue(event["episodes_detail"][0]["long"])
        self.assertEqual(event["episodes_detail"][0]["long_source"], "logo")

        variable = FakeJob(
            [2.0, 782.0, 1562.0, 2342.0, 3122.0, 3962.0, 4802.0],
            duration=5702.0,
            episode_length=718.0,
        )
        variable_event = logo_learning.build_final_event(variable)
        self.assertEqual(variable_event["start_intervals"],
                         [780.0, 780.0, 780.0, 780.0, 840.0, 840.0])

    def test_source_fingerprint_is_deterministic_and_private(self):
        path = "/private/secret/does-not-exist.mp4"
        first = logo_learning.source_fingerprint(path)
        second = logo_learning.source_fingerprint(path)
        self.assertEqual(first, second)
        self.assertNotIn("private", first)
        self.assertNotIn("secret", first)
        self.assertEqual(len(first), 64)

    def test_gate_skip_unknown_logo_stats_are_null(self):
        job = regular_job()
        job.logo_occurrences = []
        job.logo_scan_info = {
            "state": "done",
            "mode": "gate-window",
            "gate_mode": "skip",
            "segments": 11,
            "gate": {
                "decision": "skip",
                "reasons": ["regular_layout"],
                "gate_seconds": 12.5,
                "mode": "skip",
            },
        }
        event = logo_learning.build_final_event(job)
        self.assertIsNone(event["logo_stats"]["e01_logo"])
        self.assertIsNone(event["logo_stats"]["matched"])
        self.assertIsNone(event["logo_stats"]["extra"])
        self.assertIsNone(event["logo_stats"]["missing"])
        self.assertIsNone(event["logo_stats"]["weak"])
        self.assertEqual(event["gate"]["decision"], "skip")

    def test_snapshot_is_isolated_from_later_job_changes(self):
        job = regular_job()
        snapshot = logo_learning.make_split_snapshot(job)
        job.vals[(1, job.C_S)] = 9999.0
        job.logo_scan_info["matched"] = 0
        event = logo_learning.build_final_event(snapshot)
        self.assertEqual(event["episodes_detail"][1]["start"], 1802.0)
        self.assertEqual(event["logo_stats"]["matched"], 12)

    def test_should_record_only_clean_complete_same_job(self):
        job = regular_job()
        snapshot = logo_learning.make_split_snapshot(job)
        self.assertTrue(
            logo_learning.should_record_final(snapshot, job, True))
        self.assertFalse(
            logo_learning.should_record_final(snapshot, job, False))

        partial = regular_job()
        partial.checked[-1] = False
        partial_snapshot = logo_learning.make_split_snapshot(partial)
        self.assertFalse(logo_learning.should_record_final(
            partial_snapshot, partial, True))
        self.assertFalse(logo_learning.should_record_final(
            snapshot, partial, True))

    def test_append_dedupes_and_boundary_change_records_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "events.jsonl"
            job = regular_job()
            event = logo_learning.build_final_event(job)
            self.assertTrue(logo_learning.append_final_event(event, path))
            self.assertFalse(logo_learning.append_final_event(event, path))
            self.assertEqual(len(path.read_text().splitlines()), 1)

            job.vals[(1, job.C_S)] += 1.0
            changed = logo_learning.build_final_event(job)
            self.assertTrue(logo_learning.append_final_event(changed, path))
            self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_append_respects_off_environment(self):
        event = logo_learning.build_final_event(regular_job())
        with mock.patch.dict(os.environ,
                             {"ATX_LOGO_GATE_LOG": "off"}):
            self.assertFalse(logo_learning.append_final_event(event))

    def test_summarize_old_and_final_events_without_double_counting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            final = logo_learning.build_final_event(regular_job())
            lines = [
                json.dumps({
                    "event_type": "decision",
                    "decision": "skip",
                    "gate_seconds": 10.0,
                }),
                json.dumps({
                    "event_type": "outcome",
                    "decision": "skip",
                    "gate_seconds": 10.0,
                    "outcome": {"false_skip_candidate": True},
                }),
                json.dumps({
                    "event_type": "decision",
                    "decision": "full",
                    "gate_seconds": 30.0,
                }),
                "{broken",
                json.dumps({"event_type": "final",
                            "episodes_detail": "broken"}),
                json.dumps(final, ensure_ascii=False),
                json.dumps(final, ensure_ascii=False),
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            summary = logo_learning.summarize_events(path)
            self.assertEqual(summary["final_events"], 1)
            self.assertEqual(summary["gate_decisions"],
                             {"skip": 1, "full": 1})
            self.assertEqual(summary["false_skip_candidates"], 1)
            self.assertEqual(summary["gate_seconds"]["median"], 20.0)
            self.assertEqual(summary["malformed_lines"], 1)
            self.assertEqual(summary["malformed_final_events"], 1)
            self.assertEqual(
                summary["interval_distribution_minutes"], {"30": 11})
            self.assertEqual(summary["lead"]["median"], 2.0)
            self.assertEqual(summary["e01_logo_ratio"], 1.0)
            self.assertEqual(summary["manual_ratio"], 0.0)

    def test_summarize_missing_file_has_stable_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = logo_learning.summarize_events(
                Path(tmp) / "missing.jsonl")
            self.assertEqual(summary["final_events"], 0)
            self.assertEqual(summary["gate_decisions"], {})
            self.assertIsNone(summary["manual_ratio"])
            self.assertIn("lead", summary)


if __name__ == "__main__":
    unittest.main()
