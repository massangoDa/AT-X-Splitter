"""Logo sequence-layout mapping tests (irregular layouts).

Uses the real logo segment ends measured on 2026-12-22 for
『佐々木とピーちゃん』 (first episode is a 1-hour special) and
『ニートくノ一となぜか同棲はじめました』 (12 episodes + Ex.01).
"""

import ast
import logging
import math
import unittest
from pathlib import Path
from types import SimpleNamespace


def load_mapper():
    src = Path(__file__).with_name("atx.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    wanted = {
        "logo_junction_times", "_logo_lead_prior", "_logo_match_score",
        "_logo_sequence_pairs", "map_logo_occurrences", "_median",
        "boundary_is_locked", "boundary_is_excluded",
        "sanitize_middle_end",
    }
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            nodes.append(node)
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            if names & {"COL_START", "COL_END"} or any(
                    name.startswith("LOGO_FIRST_") for name in names):
                nodes.append(node)
    namespace = {
        "math": math,
        "LOGO_LOG": logging.getLogger("test"),
        "LOGO_MIN_CONFIDENCE": 0.65,
    }
    # Constants first, then functions (order in file is fine, but
    # LOGO_FIRST_MIN_CONFIDENCE references LOGO_MIN_CONFIDENCE).
    code = compile(ast.Module(body=nodes, type_ignores=[]), "atx.py", "exec")
    exec(code, namespace)
    return namespace["map_logo_occurrences"]


def load_sanitize():
    src = Path(__file__).with_name("atx.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    nodes = [node for node in tree.body
             if isinstance(node, ast.FunctionDef)
             and node.name == "sanitize_middle_end"]
    namespace = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "atx.py", "exec"),
         namespace)
    return namespace["sanitize_middle_end"]


def make_job(n, duration, period, head=2.0):
    vals = {}
    expected = {}
    for row in range(n):
        vals[(row, 3)] = head + row * period
        vals[(row, 4)] = head + row * period + period - 360.0
        expected[(row, 3)] = head + row * period
        expected[(row, 4)] = head + row * period + period - 360.0
    return SimpleNamespace(
        title="test", N=n, D=duration, vals=vals, expected=expected,
        manual=set(), locked=set(), excluded=set(),
        long=[False] * n,
        episode_label=lambda row: f"E{row + 1:02d}")


def segments(ends):
    return [SimpleNamespace(start=end - 4.0, end=end, confidence=0.99,
                            similarity=0.95, frames=8,
                            peak=SimpleNamespace(time=end - 1.0))
            for end in ends]


SASAKI_ENDS = [0.6, 3300.6, 4980.6, 6660.6, 8340.6, 10020.6, 11700.6,
               13320.6, 14940.6, 16560.6, 18180.6, 19800.6]
NEET_ENDS = [780.0, 1560.0, 2340.0, 3120.0, 3900.0, 4740.0, 5580.0,
             6420.0, 7260.0, 8099.9, 8999.9, 9899.9]


class SequenceLayoutTest(unittest.TestCase):
    def test_sasaki_first_episode_long(self):
        mapper = load_mapper()
        job = make_job(12, 21589.533, 1800.0)
        result = mapper(job, segments(SASAKI_ENDS))
        # First gap is ~2x the median: long first episode is detected
        # from the logo sequence itself, no manual check needed.
        self.assertEqual(result["sequence_long_rows"], [0])
        self.assertEqual(result["matched_count"], 12)
        self.assertEqual(result["extra_count"], 0)
        self.assertEqual(result["missing_keys"], [])
        starts = {key[0]: hyp["position"]
                  for key, hyp in result["hypotheses"].items()
                  if key[1] == 3}
        # E02 starts after the long first episode, not at 30min.
        self.assertAlmostEqual(starts[1], 3303.1, delta=3.0)
        self.assertAlmostEqual(starts[11], 19803.1, delta=3.0)
        ends = {key[0]: hyp["position"]
                for key, hyp in result["hypotheses"].items()
                if key[1] == 4}
        # End search centers follow the logo starts, not the uniform
        # 30-minute prediction (E01 long = double length).
        self.assertEqual(sorted(ends), list(range(12)))
        self.assertAlmostEqual(ends[0], 2882.0, delta=5.0)
        self.assertAlmostEqual(ends[1], 4743.1, delta=5.0)
        self.assertAlmostEqual(ends[11], 21243.1, delta=5.0)

    def test_neet_thirteen_units_no_first_logo(self):
        mapper = load_mapper()
        job = make_job(13, 10788.977, 900.0)
        result = mapper(job, segments(NEET_ENDS))
        self.assertEqual(result["matched_count"], 12)
        self.assertEqual(result["extra_count"], 0)
        self.assertEqual(result["missing_keys"], [(0, 3)])
        starts = {key[0]: hyp["position"]
                  for key, hyp in result["hypotheses"].items()
                  if key[1] == 3}
        self.assertAlmostEqual(starts[4], 3122.5, delta=3.0)
        self.assertAlmostEqual(starts[12], 9902.4, delta=3.0)

    def test_neet_twelve_episodes_not_forced(self):
        # With N=12 the first logo is 13min in; sequence layout must
        # not pretend it is E01. DP result stands (extra/missing).
        mapper = load_mapper()
        job = make_job(12, 10788.977, 900.0)
        result = mapper(job, segments(NEET_ENDS))
        self.assertLess(result["matched_count"], 12)

    def test_sasaki_without_expected(self):
        # Re-correction after expected was cleared: end centers must
        # still be derived (from current lengths).
        mapper = load_mapper()
        job = make_job(12, 21589.533, 1800.0)
        job.expected = {}
        result = mapper(job, segments(SASAKI_ENDS))
        ends = {key[0]: hyp["position"]
                for key, hyp in result["hypotheses"].items()
                if key[1] == 4}
        self.assertEqual(sorted(ends), list(range(12)))

    def test_sanitize_middle_end(self):
        sanitize = load_sanitize()
        # 39min middle episode is impossible: fall back to prediction.
        self.assertEqual(
            sanitize(4, 11, 6662.0, 6662.0 + 2339.0, 6662.0 + 1440.0,
                     1440.0),
            6662.0 + 1440.0)
        # Normal length passes through; first/last are exempt.
        self.assertEqual(
            sanitize(4, 11, 6662.0, 6662.0 + 1438.0, 6662.0 + 1440.0,
                     1440.0),
            6662.0 + 1438.0)
        self.assertEqual(
            sanitize(0, 11, 2.0, 2.0 + 2925.0, 2.0 + 2880.0, 1440.0),
            2.0 + 2925.0)

    def test_sasaki_remap_after_long(self):
        # After E01 is marked long, expected starts shift; remapping the
        # saved occurrences must put the second logo on E02, not E03.
        mapper = load_mapper()
        job = make_job(12, 21589.533, 1800.0)
        job.long[0] = True
        for row in range(12):
            start = 2.0 + (row + (1 if row >= 1 else 0)) * 1620.0
            job.vals[(row, 3)] = start
            job.vals[(row, 4)] = start + 1440.0
            job.expected[(row, 3)] = start
            job.expected[(row, 4)] = start + 1440.0
        result = mapper(job, segments(SASAKI_ENDS))
        starts = {key[0]: hyp["position"]
                  for key, hyp in result["hypotheses"].items()
                  if key[1] == 3}
        self.assertAlmostEqual(starts[1], 3302.0, delta=5.0)
        ends = {key[0]: hyp["position"]
                for key, hyp in result["hypotheses"].items()
                if key[1] == 4}
        # Long first episode end center must be ~48min, not 24min.
        self.assertAlmostEqual(ends[0], 2882.0, delta=120.0)

    def test_regular_layout_unchanged(self):
        mapper = load_mapper()
        ends = [1.2 + row * 1500.0 for row in range(12)]
        job = make_job(12, 19788.902, 1500.0)
        result = mapper(job, segments(ends))
        self.assertEqual(result["matched_count"], 12)
        self.assertEqual(result["extra_count"], 0)
        self.assertEqual(result["missing_keys"], [])


if __name__ == "__main__":
    unittest.main()
