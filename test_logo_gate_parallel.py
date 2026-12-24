#!/usr/bin/env python3
"""ゲート窓確認の並列化＋サムネイル再利用の単体テスト。

プロジェクト直下で
    python3 -m unittest test_logo_gate_parallel -v
で実行する。logo_threads.py は PySide6 を import するため、
LogoScanThread._run_logo_gate だけを AST で取り出して実行する。
ゲート補助関数は logo_mapping.py から直接 import する。
実動画・参照画像は不要（検出器は差し替える）。
"""
import ast
import logging
import os
import sys
import threading
import time
import types
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import logo_detection
from logo_detection import (LogoDetector, ThumbnailLogoResult,
                            check_thumbnail_consistency)
from logo_mapping import build_gate_hypotheses


def load_atx_parts():
    here = Path(__file__).resolve().parent
    for candidate in (here / "logo_threads.py", Path.cwd() / "logo_threads.py"):
        if candidate.exists():
            source = candidate.read_text(encoding="utf-8")
            break
    else:
        raise FileNotFoundError("logo_threads.py が見つかりません")
    tree = ast.parse(source)
    gate_method = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "LogoScanThread":
            for item in node.body:
                if (isinstance(item, ast.FunctionDef)
                        and item.name == "_run_logo_gate"):
                    gate_method = item
    if gate_method is None:
        raise AssertionError("LogoScanThread._run_logo_gate が見つかりません")
    from logo_mapping import (
        LOGO_GATE_THUMB_ENV,
        LOGO_MIN_CONFIDENCE,
        LOGO_GATE_WORKERS_ENV,
        LOGO_SCAN_AFTER,
        LOGO_SCAN_BEFORE,
        _logo_gate_thumb_enabled,
        _logo_gate_workers,
        _thumbnail_gate_hint,
        build_gate_hypotheses,
    )
    namespace = {
        "os": os,
        "threading": threading,
        "LOGO_LOG": logging.getLogger("test.atx.logo"),
        "LOGO_SCAN_BEFORE": LOGO_SCAN_BEFORE,
        "LOGO_SCAN_AFTER": LOGO_SCAN_AFTER,
        "LOGO_GATE_WORKERS_ENV": LOGO_GATE_WORKERS_ENV,
        "LOGO_GATE_THUMB_ENV": LOGO_GATE_THUMB_ENV,
        "LOGO_MIN_CONFIDENCE": LOGO_MIN_CONFIDENCE,
        "_logo_gate_workers": _logo_gate_workers,
        "_logo_gate_thumb_enabled": _logo_gate_thumb_enabled,
        "_thumbnail_gate_hint": _thumbnail_gate_hint,
        "build_gate_hypotheses": build_gate_hypotheses,
    }
    exec(compile(ast.Module(body=[gate_method], type_ignores=[]),
                 "logo_threads.py (extracted)", "exec"), namespace)
    return namespace


A = load_atx_parts()
logo_gate_workers = A["_logo_gate_workers"]
thumbnail_gate_hint = A["_thumbnail_gate_hint"]
run_logo_gate = A["_run_logo_gate"]


@dataclass
class FakePeak:
    time: float
    scale: float = 0.45


@dataclass
class FakeSegment:
    start: float
    end: float
    confidence: float = 1.0
    similarity: float = 0.95

    @property
    def peak(self):
        return FakePeak((self.start + self.end) / 2.0)


def segment_for(center):
    """予測開始 center に対して lead 2.5 秒のロゴ区間。"""
    return FakeSegment(start=center - 6.5, end=center - 2.5)


class Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.search_calls = []
        self.refine_calls = []
        self.active = 0
        self.max_active = 0

    def enter(self):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)

    def leave(self):
        with self.lock:
            self.active -= 1


class FakeWorker:
    """clone_for_worker で作られるワーカー検出器の代わり。"""

    def __init__(self, recorder, *, search_impl=None, refine_impl=None):
        self.recorder = recorder
        self.search_impl = search_impl
        self.refine_impl = refine_impl
        self.cancel_check = None
        self.stats = {"windows": 0, "ffmpeg_calls": 0, "elapsed": 0.0}

    def search(self, path, windows, *, max_segments=8, **_kwargs):
        lo, hi = windows[0]
        center = (lo + hi) / 2.0
        self.recorder.enter()
        try:
            with self.recorder.lock:
                self.recorder.search_calls.append((lo, hi))
            time.sleep(0.05)
            self.stats["windows"] += 1
            self.stats["ffmpeg_calls"] += 2
            if self.search_impl is not None:
                return self.search_impl(lo, hi, self)
            return [segment_for(center)]
        finally:
            self.recorder.leave()

    def refine_at(self, path, t, *, scale=None, **_kwargs):
        self.recorder.enter()
        try:
            with self.recorder.lock:
                self.recorder.refine_calls.append((t, scale))
            time.sleep(0.05)
            self.stats["windows"] += 1
            self.stats["ffmpeg_calls"] += 1
            if self.refine_impl is not None:
                return self.refine_impl(t, scale, self)
            # サムネイル時刻 t = 開始-5 なので開始は t+5。
            return [segment_for(t + 5.0)]
        finally:
            self.recorder.leave()


class FakeDetector:
    def __init__(self, recorder=None, **worker_kwargs):
        self.recorder = recorder or Recorder()
        self.worker_kwargs = worker_kwargs
        self.cancel_check = None
        self.stats = {"windows": 0, "ffmpeg_calls": 0, "elapsed": 0.0}
        self.prepared = []

    def prepare_parallel(self, path):
        self.prepared.append(path)

    def clone_for_worker(self):
        worker = FakeWorker(self.recorder, **self.worker_kwargs)
        worker.cancel_check = self.cancel_check
        return worker


class FakeJob:
    def __init__(self, n=12, thumb_rows=()):
        self.title = "テスト作品"
        self.src = "dummy.mp4"
        self.N = n
        self.D = n * 1500.0 + 60.0
        self.checked = [True] * n
        self.long = [False] * n
        self.scan_range = None
        self.vals = {}
        for row in range(n):
            start = 2.0 + row * 1500.0
            self.vals[(row, 3)] = start
            self.vals[(row, 4)] = start + 1438.0
        self.expected = dict(self.vals)
        self.manual = set()
        self.locked = set()
        self.excluded = set()
        self.logo_long_rows = set()
        self.thumbnail_checks = {}
        for row in thumb_rows:
            start = self.vals[(row, 3)]
            self.thumbnail_checks[(row, 3)] = {
                "thumb_detected": True,
                "confidence": 1.0,
                "start": start,
                "thumbnail_time": start - 5.0,
                "thumb_scale": 0.45,
                "protected": "",
            }


class FakeProgress:
    def __init__(self):
        self.events = []

    def emit(self, done, total, label):
        self.events.append((done, total, label))


class FakeThread:
    def __init__(self, job):
        self.job = job
        self.before = 12.0
        self.after = 12.0
        self.max_segments = 3
        self.progress = FakeProgress()
        self.gate_hypotheses = {}

    def isInterruptionRequested(self):
        return False


def windows_for(job):
    return [((row, 3), (job.vals[(row, 3)] - 12.0,
                         job.vals[(row, 3)] + 12.0))
            for row in range(1, job.N)]


class WorkersEnvTest(unittest.TestCase):
    def test_env_override_and_cap(self):
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "3"}):
            self.assertEqual(logo_gate_workers(), 3)
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "999"}):
            self.assertEqual(logo_gate_workers(), 32)
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "0"}):
            self.assertEqual(logo_gate_workers(), 1)

    def test_default_is_bounded(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(1 <= logo_gate_workers() <= 8)


class ThumbnailHintTest(unittest.TestCase):
    def test_hit(self):
        job = FakeJob(thumb_rows=(5,))
        hint = thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)])
        self.assertEqual(hint, (job.vals[(5, 3)] - 5.0, 0.45))

    def test_no_check_no_hint(self):
        job = FakeJob()
        self.assertIsNone(thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)]))

    def test_stale_center_rejected(self):
        job = FakeJob(thumb_rows=(5,))
        self.assertIsNone(
            thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)] + 30.0))

    def test_small_center_shift_allowed(self):
        job = FakeJob(thumb_rows=(5,))
        self.assertIsNotNone(
            thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)] + 2.0))

    def test_weak_and_protected_rejected(self):
        job = FakeJob(thumb_rows=(5, 6))
        job.thumbnail_checks[(5, 3)]["confidence"] = 0.5
        job.thumbnail_checks[(6, 3)]["protected"] = "locked"
        self.assertIsNone(thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)]))
        self.assertIsNone(thumbnail_gate_hint(job, (6, 3), job.vals[(6, 3)]))

    def test_env_off(self):
        job = FakeJob(thumb_rows=(5,))
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_THUMB": "off"}):
            self.assertIsNone(
                thumbnail_gate_hint(job, (5, 3), job.vals[(5, 3)]))


class ThumbnailScaleTest(unittest.TestCase):
    def test_scale_propagates_to_check(self):
        thumb = ThumbnailLogoResult(time=95.0, similarity=0.95,
                                    confidence=1.0, scale=0.52,
                                    zscore=12.0, gray_ncc=0.9)
        check = check_thumbnail_consistency(1, 100.0, 95.0, thumb, (),
                                            scan_state="running")
        self.assertTrue(check.thumb_detected)
        self.assertEqual(check.thumb_scale, 0.52)
        self.assertEqual(check.to_dict()["thumb_scale"], 0.52)


class CloneTest(unittest.TestCase):
    def make_detector(self):
        det = LogoDetector(coarse_width=160, fine_width=320,
                           coarse_fps=1.0)
        det._reference = {"aspect": 0.5}
        det._video_size = {"dummy.mp4": (1920, 1080, 1.0)}
        det._matchers = {("k",): object()}
        det.stats["windows"] = 7
        return det

    def test_clone_shares_caches_but_not_state(self):
        det = self.make_detector()
        clone = det.clone_for_worker()
        self.assertIs(clone._reference, det._reference)
        self.assertEqual(clone._video_size, det._video_size)
        self.assertIsNot(clone._video_size, det._video_size)
        self.assertEqual(clone._matchers, det._matchers)
        self.assertIsNot(clone._matchers, det._matchers)
        self.assertEqual(clone.coarse_width, 160)
        self.assertEqual(clone.fine_width, 320)
        self.assertEqual(clone.coarse_fps, 1.0)
        self.assertEqual(clone.stats["windows"], 0)
        clone._seen_times.add(("x", 1.0, 160))
        self.assertEqual(det._seen_times, set())


class RefineAtTest(unittest.TestCase):
    def make_detector(self):
        det = LogoDetector()
        det.cancel_check = None
        return det

    def test_refine_at_uses_asymmetric_limits(self):
        det = self.make_detector()
        captured = {}

        def fake_refine(path, cluster, *, pad, limits):
            captured["cluster"] = cluster
            captured["pad"] = pad
            captured["limits"] = limits
            return [logo_detection.LogoSegment(
                start=90.0, end=94.0,
                peak=logo_detection.LogoMatch(
                    time=92.0, similarity=0.95, confidence=1.0,
                    scale=0.52, center=(0.0, 0.0), zscore=12.0),
                mean_confidence=1.0, frames=40)]

        det._refine_cluster = fake_refine
        segs = det.refine_at("dummy.mp4", 95.0, scale=0.52)
        self.assertEqual(len(segs), 1)
        self.assertEqual(captured["cluster"], [(95.0, {"scale": 0.52})])
        self.assertEqual(captured["limits"], (91.0, 103.0))
        self.assertEqual(det.stats["windows"], 1)

    def test_refine_at_invalid_scale_falls_back(self):
        det = self.make_detector()
        captured = {}

        def fake_refine(path, cluster, **_kwargs):
            captured["cluster"] = cluster
            return []

        det._refine_cluster = fake_refine
        self.assertEqual(det.refine_at("dummy.mp4", 95.0, scale=9.0), [])
        self.assertEqual(captured["cluster"], [(95.0, {"scale": 0.45})])



class GateHypothesesTest(unittest.TestCase):
    def test_end_centers_follow_corrected_starts_not_period_grid(self):
        job = FakeJob(n=6)
        # 予測は30分周期・24分本編、実測開始は29分周期。
        job.D = 10488.143
        job.vals = {}
        for row in range(6):
            predicted_start = row * 1800.0
            job.vals[(row, 3)] = predicted_start
            job.vals[(row, 4)] = predicted_start + 1440.0
        job.expected = dict(job.vals)
        job.vals[(0, 3)] = 2.0
        results = {}
        for row in range(1, 6):
            actual_start = 2.0 + row * 1740.0
            results[(row, 3)] = [FakeSegment(
                start=actual_start - 6.0,
                end=actual_start - 2.5,
                confidence=1.0,
                similarity=0.95,
            )]
        hypotheses = build_gate_hypotheses(job, results)
        self.assertEqual(hypotheses[(5, 3)]["position"], 8702.0)
        self.assertEqual(hypotheses[(5, 4)]["position"], 10142.0)
        self.assertEqual(hypotheses[(0, 4)]["position"], 1442.0)
        self.assertEqual(hypotheses[(5, 4)]["delta"], -298.0)

class GateParallelTest(unittest.TestCase):
    def run_gate(self, job, detector):
        thread = FakeThread(job)
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "8"}):
            gate, results = run_logo_gate(thread, detector, windows_for(job))
        return thread, gate, results

    def test_parallel_and_thumbnail_reuse(self):
        # E14-E17 はサムネイルにロゴなし、E18-E24 はあり、という
        # 2026-12-22 の画面と同じ形。
        job = FakeJob(thumb_rows=tuple(range(5, 12)))
        recorder = Recorder()
        detector = FakeDetector(recorder)
        thread, gate, results = self.run_gate(job, detector)
        self.assertEqual(gate["decision"], "skip")
        self.assertEqual(gate["thumb_reused"], 7)
        self.assertEqual(gate["workers"], 8)
        self.assertEqual(len(results), 11)
        # 粗走査はサムネイルなしの4境界だけ。詳細解析は7境界。
        self.assertEqual(len(recorder.search_calls), 4)
        self.assertEqual(len(recorder.refine_calls), 7)
        # 並列に走っている（直列なら max_active は1）。
        self.assertGreater(recorder.max_active, 1)
        # 進捗は完了数で進み、最後は 11/11。
        self.assertEqual(thread.progress.events[-1], (11, 11, "窓確認 11/11"))
        # ワーカーの stats がメイン検出器へ合算されている。
        self.assertEqual(detector.stats["windows"], 11)
        self.assertEqual(detector.stats["ffmpeg_calls"], 4 * 2 + 7)
        # ゲート省略時も開始・終了の探索中心を作る。
        self.assertEqual(
            thread.gate_hypotheses[(11, 4)]["position"],
            job.vals[(11, 3)] + 1438.0)
        self.assertEqual(
            thread.gate_hypotheses[(11, 4)]["kind"], "gate_end")

    def test_refine_miss_falls_back_to_search(self):
        job = FakeJob(thumb_rows=tuple(range(1, 12)))
        recorder = Recorder()
        detector = FakeDetector(
            recorder, refine_impl=lambda t, scale, worker: [])
        _thread, gate, results = self.run_gate(job, detector)
        self.assertEqual(gate["decision"], "skip")
        self.assertEqual(gate["thumb_reused"], 0)
        self.assertEqual(len(recorder.refine_calls), 11)
        self.assertEqual(len(recorder.search_calls), 11)
        self.assertEqual(len(results), 11)

    def test_probe_failure_goes_full(self):
        job = FakeJob()
        recorder = Recorder()
        detector = FakeDetector(
            recorder, search_impl=lambda lo, hi, worker: [])
        fake_module = types.ModuleType("logo_detection")
        fake_module.LogoDetector = (
            lambda **_kwargs: FakeDetector(recorder,
                                           search_impl=lambda lo, hi, w: []))
        thread = FakeThread(job)
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "8"}), \
                mock.patch.dict(sys.modules, {"logo_detection": fake_module}):
            gate, _results = run_logo_gate(thread, detector, windows_for(job))
        self.assertEqual(gate["decision"], "full")
        self.assertIn("probe_failed", gate["reasons"])
        # 通常の窓確認2件＋周期確認2件で止まり、全境界は確認しない。
        self.assertEqual(len(recorder.search_calls), 4)

    def test_worker_error_propagates(self):
        job = FakeJob()

        def boom(lo, hi, worker):
            raise RuntimeError("ffmpeg failed")

        detector = FakeDetector(Recorder(), search_impl=boom)
        thread = FakeThread(job)
        with mock.patch.dict(os.environ, {"ATX_LOGO_GATE_WORKERS": "8"}):
            with self.assertRaises(RuntimeError):
                run_logo_gate(thread, detector, windows_for(job))


if __name__ == "__main__":
    unittest.main()
