#!/usr/bin/env python3
"""秒数と HH:MM:SS.mmm 表記の相互変換。"""

from __future__ import annotations

__all__ = ["fmt", "parse"]


def fmt(t):
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def parse(s):
    p = [float(x) for x in s.strip().split(":")]
    while len(p) < 3:
        p.insert(0, 0)
    return p[0] * 3600 + p[1] * 60 + p[2]
