#!/usr/bin/env python3
"""メインウィンドウ各mixinで共有する定数と要求データ。"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from job import Job


VERSION = "v7.3"
# ロゴ検出の自動実行や、ロゴ候補が境界評価へどう寄与したかを追跡する
# ためのロガー。ハンドラは main() で環境変数 ATX_LOG_LEVEL がある場合だけ
# 設定する（通常起動の標準出力は変えない）。
LOG = logging.getLogger("atx")
LOGO_LOG = logging.getLogger("atx.logo")
GAP_A, GAP_B = 360.0, 60.0   # A: 分割放送(CM約6分) / B: 一挙放送(CM約1分)
NAME_RE = re.compile(r"^(.*?)\s*-\s*S(\d+)E(\d+)(?:\s*-\s*E?(\d+))?", re.I)


@dataclass
class SnapRequest:
    """境界補正の待機要求。

    Snapperは同時に1つしか動かさないため、補正中に追加されたJobの
    自動補正はこの要求としてキューへ積む。Jobと、要求時点の本編1話の
    長さ（秒）を固定して保持し、実行時点の current_job / length は
    参照しない。
    """

    job: Job
    e: float
    # 長尺変更後の再検証では「変更した話以降」だけを対象にする。
    # None なら全話（読み込み後の通常の自動補正）。
    start_row: int | None = None
    # 長尺チェックはユーザー設定なので、部分再検証では自動判定で
    # 上書きしない（読み込み後の通常補正では従来どおり自動判定する）。
    preserve_long: bool = False
    # Phase 2の局所再検証。対象境界のキー集合と、候補収集モードで
    # 実行することを示す。None/"full" なら従来の全話補正。
    keys: tuple[tuple[int, int], ...] | None = None
    scope_kind: str = "full"          # "full" / "tail" / "reverify"
    reverify_rows: tuple[int, ...] = ()
