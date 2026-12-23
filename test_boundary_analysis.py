#!/usr/bin/env python3
"""boundary_analysis.py / time_utils.py の単体テスト。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from boundary_analysis import (
    ReverifyPlan,
    SnapperProfile,
    analyze_anomalies,
    auto_long_allowed,
    build_reverify_plan,
    format_reverify_plan,
    make_reverify_profile,
    score_boundary_candidate,
    strong_end_rescue_candidate,
    strong_long_end_candidate,
)
from boundary_candidates import BoundaryCandidate
from time_utils import fmt, parse


def make_job():
    vals = {}
    for row in range(3):
        vals[(row, 3)] = 2.0 + row * 1800.0
        vals[(row, 4)] = 1440.0 + row * 1800.0
    return SimpleNamespace(
        N=3,
        D=5402.0,
        vals=vals,
        long=[False, False, False],
        long_user=set(),
        manual=set(),
        locked=set(),
        excluded=set(),
        episode_label=lambda row: f"E{row + 1:02d}",
    )


class BoundaryAnalysisTests(unittest.TestCase):
    def test_time_utils_round_trip(self):
        self.assertEqual(fmt(3723.456), "01:02:03.456")
        self.assertAlmostEqual(parse("1:02:03.456"), 3723.456)
        self.assertAlmostEqual(parse("02:03.5"), 123.5)

    def test_profile_and_reverify_profile(self):
        profile = SnapperProfile()
        self.assertEqual(profile.windows, (60.0, 240.0, 480.0))
        self.assertFalse(profile.collect_all_windows)

        reverify = make_reverify_profile(profile)
        self.assertTrue(reverify.collect_all_windows)
        self.assertIn(900.0, reverify.windows)
        self.assertGreaterEqual(reverify.refine_top, profile.refine_top)

    def test_candidate_score_prefers_evidence_at_prediction(self):
        profile = SnapperProfile()
        strong = BoundaryCandidate(pos=1802.0, black=1.0, silence=1.0)
        weak = BoundaryCandidate(pos=1900.0)
        self.assertGreater(
            score_boundary_candidate(strong, 1802.0, 3, 1440.0, profile),
            score_boundary_candidate(weak, 1802.0, 3, 1440.0, profile),
        )

    def test_strong_end_rescue_candidate(self):
        profile = SnapperProfile()
        existing = BoundaryCandidate(pos=15840.0, scene=1.0, existing=True)
        correct = BoundaryCandidate(pos=15901.788, silence=1.0)
        scene_only = BoundaryCandidate(pos=15842.0, scene=1.0)
        got = strong_end_rescue_candidate(
            [existing, scene_only, correct], 15839.85,
            profile.evidence(existing), profile)
        self.assertIs(got, correct)
        # 既存位置に十分な根拠がある場合は救済で上書きしない。
        self.assertIsNone(strong_end_rescue_candidate(
            [correct], 15839.85, profile.evidence_min, profile))
        # 予測から90秒を超える候補は対象外。
        far = BoundaryCandidate(pos=16000.0, black=1.0)
        self.assertIsNone(strong_end_rescue_candidate(
            [far], 15839.85, 0.0, profile))

    def test_strong_long_end_candidate(self):
        profile = SnapperProfile()
        cm_break = BoundaryCandidate(pos=2882.446, black=1.0, silence=0.06)
        actual = BoundaryCandidate(pos=3480.446, black=1.0, silence=1.0)
        got = strong_long_end_candidate(
            [cm_break, actual], 2878.05, 3602.8, profile)
        self.assertIs(got, actual)

    def test_auto_long_only_first_and_last(self):
        self.assertTrue(auto_long_allowed(0, 12))
        self.assertFalse(auto_long_allowed(5, 12))
        self.assertTrue(auto_long_allowed(11, 12))
        self.assertFalse(auto_long_allowed(12, 12))

    def test_regular_layout_has_no_anomaly_reviews(self):
        report = analyze_anomalies(make_job(), [], 1440.0, 1800.0, 2.0)
        self.assertEqual(report.review_count, 0)
        self.assertEqual(len(report.episodes), 3)
        self.assertIn("E01 [正常]", report.tooltip_text())

    def test_middle_episode_too_long_is_review(self):
        job = make_job()
        job.vals[(1, 4)] = job.vals[(1, 3)] + 2340.0
        report = analyze_anomalies(job, [], 1440.0, 1800.0, 2.0)
        self.assertGreaterEqual(report.review_count, 1)
        self.assertEqual(report.episodes[1].verdict, "review")

    def test_reverify_plan_keeps_regular_boundaries(self):
        plan = build_reverify_plan(
            make_job(), [], [1], e=1440.0, p=1800.0, skip=2.0)
        self.assertFalse(plan.has_changes)
        self.assertEqual(plan.proposed, plan.original)
        self.assertIn("E02", format_reverify_plan(plan))

    def test_format_empty_reverify_plan(self):
        text = format_reverify_plan(ReverifyPlan(e=1440.0, p=1800.0))
        self.assertIn("適用できる改善は見つかりませんでした", text)


if __name__ == "__main__":
    unittest.main()
