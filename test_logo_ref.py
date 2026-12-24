#!/usr/bin/env python3
"""ロゴ参照画像の案内付き作成（抽出・構造判定・保存）のテスト。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

from logo_detection import (
    analyze_reference_image,
    config_ref_path,
    extract_reference_frame,
    logo_ref_exists,
    save_reference_frame,
)


def ident_like_image(width=960, height=540):
    """淡い背景の中央に赤・黒の横長ロゴ領域がある合成フレーム。"""
    img = np.ones((height, width, 3)) * 0.92
    img[220:320, 240:720] = [0.85, 0.10, 0.10]
    img[240:300, 300:660] = [0.05, 0.05, 0.05]
    return img


class AnalyzeReferenceImageTest(unittest.TestCase):
    def test_ident_like_frame_is_plausible(self):
        result = analyze_reference_image(ident_like_image())
        self.assertTrue(result["plausible"], result["warnings"])
        self.assertAlmostEqual(result["center_x"], 0.5, places=2)
        self.assertTrue(0.4 < result["width_ratio"] < 0.7)

    def test_uint8_input_is_accepted(self):
        img = (ident_like_image() * 255).astype(np.uint8)
        self.assertTrue(analyze_reference_image(img)["plausible"])

    def test_dark_episode_frame_is_not_plausible(self):
        result = analyze_reference_image(np.ones((540, 960, 3)) * 0.10)
        self.assertFalse(result["plausible"])
        self.assertTrue(result["warnings"])

    def test_small_corner_logo_is_not_plausible(self):
        img = np.ones((540, 960, 3)) * 0.92
        img[470:510, 850:940] = [0.85, 0.10, 0.10]
        result = analyze_reference_image(img)
        self.assertFalse(result["plausible"])


class RefPathTest(unittest.TestCase):
    def test_config_ref_path_uses_xdg_config_home(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/tmp/xdg"}):
            self.assertEqual(
                config_ref_path(),
                "/tmp/xdg/atx-splitter/assets/opening_refs/atx_logo.png")

    def test_logo_ref_exists_requires_nonempty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "atx_logo.png"
            self.assertFalse(logo_ref_exists(str(path)))
            path.write_bytes(b"")
            self.assertFalse(logo_ref_exists(str(path)))
            path.write_bytes(b"png")
            self.assertTrue(logo_ref_exists(str(path)))


class SaveReferenceFrameTest(unittest.TestCase):
    def test_save_creates_parent_dirs_and_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = Path(tmp) / "frame.png"
            Image.fromarray(
                (ident_like_image() * 255).astype(np.uint8)).save(frame)
            dest = Path(tmp) / "config" / "assets" / "atx_logo.png"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"old")
            saved = save_reference_frame(frame, dest)
            self.assertEqual(saved, str(dest))
            with Image.open(dest) as im:
                self.assertEqual(im.size, (960, 540))

    def test_save_rejects_broken_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = Path(tmp) / "frame.png"
            frame.write_bytes(b"not a png")
            with self.assertRaises(Exception):
                save_reference_frame(frame, Path(tmp) / "atx_logo.png")


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg が必要")
class ExtractReferenceFrameTest(unittest.TestCase):
    def test_extract_frame_from_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "rec.mp4"
            # 淡い背景に赤い横長領域を描いた2秒の動画。
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi",
                 "-i", "color=c=0xEBEBEB:s=960x540:r=10:d=2",
                 "-vf", "drawbox=x=240:y=220:w=480:h=100:"
                        "color=0xD91A1A:t=fill,"
                        "drawbox=x=300:y=240:w=360:h=60:"
                        "color=0x0D0D0D:t=fill",
                 "-pix_fmt", "yuv420p", "-y", str(src)],
                check=True)
            dest = Path(tmp) / "candidate.png"
            result = extract_reference_frame(src, 1.0, dest)
            self.assertTrue(dest.is_file())
            self.assertEqual((result["width"], result["height"]),
                             (960, 540))
            self.assertTrue(result["plausible"], result["warnings"])

    def test_extract_rejects_missing_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                extract_reference_frame(
                    Path(tmp) / "none.mp4", 0.0, Path(tmp) / "out.png")


if __name__ == "__main__":
    unittest.main()
