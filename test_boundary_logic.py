#!/usr/bin/env python3
"""boundary_logic.py / boundary_candidates.py の単体テスト。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from boundary_candidates import (
    BoundaryCandidate,
    adjacent_candidate,
    merge_candidate_lists,
)
from boundary_logic import (
    auto_period,
    cap_prev_end_for_next_start,
    boundary_is_excluded,
    boundary_is_locked,
    boundary_order_violations,
    build_cuts,
    enforce_boundary_order,
    last_end_logo_fallback_allowed,
    logo_fallback_position,
    normalize_scan_range,
    recalc_cuts,
    sanitize_middle_end,
    seed_expected_values,
)


class BoundaryLogicTests(unittest.TestCase):
    def test_auto_period(self):
        self.assertEqual(auto_period(21600.0, 12, 1440.0), 1800)
        self.assertEqual(auto_period(1440.0, 1, 1440.0), 1440.0)

    def test_enforce_boundary_order_keeps_start_and_pulls_end_back(self):
        values = {
            (0, 3): 2.0,
            (0, 4): 1900.0,
            (1, 3): 1802.0,
            (1, 4): 3240.0,
        }
        fixed, changed = enforce_boundary_order(values, 3600.0)
        self.assertEqual(fixed[(1, 3)], 1802.0)
        self.assertLessEqual(fixed[(0, 4)], fixed[(1, 3)])
        self.assertIn((0, 4), changed)
        self.assertEqual(boundary_order_violations(fixed), [])

    def test_enforce_boundary_order_respects_hard_anchor(self):
        values = {(0, 3): 0.0, (0, 4): 2000.0, (1, 3): 1800.0}
        fixed, _changed = enforce_boundary_order(
            values, 3600.0, hard={(0, 4)})
        self.assertEqual(fixed[(0, 4)], 2000.0)
        self.assertGreaterEqual(fixed[(1, 3)], 2000.0)

    def test_build_and_recalc_cuts_with_long_episode(self):
        cuts = build_cuts(7200.0, 3, 1440.0, 1800.0, 2.0,
                          [True, False, False])
        self.assertEqual(cuts[0], (2.0, 2880.0))
        self.assertEqual(cuts[1][0], 3242.0)

        recalculated = recalc_cuts(
            [(2.0, 1440.0), (1802.0, 3240.0), (3602.0, 5040.0)],
            7200.0, 0, 1440.0)
        self.assertEqual(recalculated[0], (2.0, 2880.0))
        self.assertEqual(recalculated[1], (3242.0, 4680.0))
        self.assertEqual(recalculated[2], (5042.0, 6480.0))

    def test_locked_excluded_and_scan_range(self):
        job = SimpleNamespace(locked={(1, 3)}, excluded={(2, 4)})
        self.assertTrue(boundary_is_locked(job, 1, 3))
        self.assertFalse(boundary_is_locked(job, 1, 4))
        self.assertTrue(boundary_is_excluded(job, 2, 4))
        self.assertEqual(normalize_scan_range((-10.0, 4000.0), 3600.0),
                         (0.0, 3600.0))
        self.assertIsNone(normalize_scan_range((100.0, 100.0), 3600.0))
        self.assertIsNone(normalize_scan_range(None, 3600.0))

    def test_sanitize_middle_end(self):
        self.assertEqual(
            sanitize_middle_end(4, 11, 6662.0, 9001.0, 8102.0, 1440.0),
            8102.0)
        self.assertEqual(
            sanitize_middle_end(0, 11, 2.0, 2927.0, 2882.0, 1440.0),
            2927.0)

    def test_logo_fallback_and_prev_end_cap(self):
        # 『勇者刑に処す』E04 end / E05 start: the end search center was
        # 8372 and the next logo start 8402, exactly min_gap later. Using
        # 8372 as prev_end filtered the correct start candidate.
        self.assertAlmostEqual(
            cap_prev_end_for_next_start(8372.0, 8402.0, 30.0),
            8371.999)
        self.assertEqual(
            cap_prev_end_for_next_start(8300.0, 8402.0, 30.0), 8300.0)
        # No black/silence evidence must not leave the old 30-minute grid
        # when the logo sequence puts the boundary far away.
        self.assertEqual(logo_fallback_position(7202.0, 8372.0), 8372.0)
        self.assertEqual(logo_fallback_position(7202.0, 8402.0), 8402.0)
        self.assertIsNone(logo_fallback_position(8380.0, 8402.0))

    def test_last_end_logo_fallback_guard(self):
        # 『勇者刑に処す』E12: 現在値21240は開始19502.75から1737秒で、
        # 通常長1437秒の1.21倍。最終話として説明できるため倒さない。
        self.assertFalse(last_end_logo_fallback_allowed(
            21240.0, 19502.75, 1437.0))
        # 長さが破綻した古い格子ならフォールバックを許す。
        self.assertTrue(last_end_logo_fallback_allowed(
            10440.0, 9902.726, 1437.0))

    def test_seed_expected_values_prevents_zero_length_during_snap(self):
        vals = {(0, 3): 2.0, (0, 4): 1802.0,
                (1, 3): 1802.0, (1, 4): 3242.0,
                (2, 3): 3602.0, (2, 4): 5042.0}
        expected = {(0, 4): 2878.05, (1, 3): 3602.8,
                    (1, 4): 5040.05, (2, 3): 5402.8,
                    (2, 4): 6840.05}
        seed_expected_values(vals, expected, duration=21588.0)
        self.assertAlmostEqual(vals[(0, 4)] - vals[(0, 3)], 2876.05)
        self.assertAlmostEqual(vals[(1, 4)] - vals[(1, 3)], 1437.25)
        self.assertAlmostEqual(vals[(2, 4)] - vals[(2, 3)], 1437.25)

    def test_adjacent_candidate_for_end_arrow_keys(self):
        cands = [BoundaryCandidate(pos=100.0),
                 BoundaryCandidate(pos=120.0),
                 BoundaryCandidate(pos=145.0)]
        self.assertEqual(adjacent_candidate(cands, 120.0, -1).pos, 100.0)
        self.assertEqual(adjacent_candidate(cands, 120.0, 1).pos, 145.0)
        self.assertIsNone(adjacent_candidate(cands, 100.0, -1))
        self.assertIsNone(adjacent_candidate(cands, 145.0, 1))

    def test_candidate_merge_preserves_evidence(self):
        base = [BoundaryCandidate(pos=100.0, black=1.0)]
        extra = [BoundaryCandidate(pos=100.2, logo=1.0),
                 BoundaryCandidate(pos=200.0, silence=1.0)]
        merged = merge_candidate_lists(base, extra)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0].black, 1.0)
        self.assertEqual(merged[0].logo, 1.0)
        self.assertGreater(merged[0].evidence, 0.0)


if __name__ == "__main__":
    unittest.main()
