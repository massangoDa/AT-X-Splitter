#!/usr/bin/env python3
"""logo_learning.py の単体テスト。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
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
