#!/usr/bin/env python3
"""AT-X 連結アニメ分割ツール (ffmpeg + mpv / PySide6)

pacman -S pyside6 ffmpeg mpv
python atx.py [ファイル]   ← ウィンドウへドロップでもOK

GUI: フィルムの接ぎ台 (splice bench) をモチーフにした作業画面。
     話の並びをフィルム帯で見渡し、境界の補正と分割を一画面で行う。
"""
import html
import io
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path

from job import Job, format_episode_number
from job_manager import JobManager

from PySide6.QtCore import (QEvent, QFile, QObject, QPoint, QPointF, QRect, QRectF,
                            QSettings, QSize, Qt, QThread, QTimer, Signal)
from PySide6.QtGui import (QBrush, QColor, QCursor, QFont, QFontDatabase, QFontMetrics,
                           QIcon, QImage, QLinearGradient, QPainter, QPainterPath,
                           QPalette, QPen, QPixmap, QPolygonF, QKeySequence, QShortcut)
from PySide6.QtWidgets import (QAbstractItemView, QAbstractSpinBox, QApplication,
                               QCheckBox, QDialog, QDoubleSpinBox, QFileDialog,
                               QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                               QLabel, QLineEdit, QMainWindow, QMenu, QProgressBar,
                               QPushButton, QSizePolicy, QScrollArea, QSpinBox, QStackedWidget,
                               QStyle, QStyledItemDelegate, QStyleOptionButton, QStyleOptionViewItem,
                               QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget)

VERSION = "v7.2"
# ロゴ検出の自動実行や、ロゴ候補が境界評価へどう寄与したかを追跡する
# ためのロガー。ハンドラは main() で環境変数 ATX_LOG_LEVEL がある場合だけ
# 設定する（通常起動の標準出力は変えない）。
LOG = logging.getLogger("atx")
LOGO_LOG = logging.getLogger("atx.logo")
GAP_A, GAP_B = 360.0, 60.0   # A: 分割放送(CM約6分) / B: 一挙放送(CM約1分)
NAME_RE = re.compile(r"^(.*?)\s*-\s*S(\d+)E(\d+)(?:\s*-\s*E?(\d+))?", re.I)

# ---------------------------------------------------------------- 色 / フォント
# テーマ（配色）。COL は現在のテーマの色を持ち、切り替え時に中身を
# 置き換える。QSS と各所の描画は常に COL を参照するため、切り替えは
# 再構築ではなく再適用で行える。
# 文字色と背景のコントラストは WCAG 2.2 AA（本文 4.5:1 以上）を目安にする。
# 注: "amber" はアクセント色のキー名（既定テーマの琥珀に由来し、全テーマ共通）。
DEFAULT_THEME = "amber"

THEMES = {
    "amber": {
        "name": "琥珀",
        "mode": "dark",
        "desc": "暖かなアンバーと深いオリーブ",
        "colors": {
            "bg": "#0b0d08",
            "win": "#171911",
            "panel": "#1d1f15",
            "raise": "#24271a",
            "film": "#10120a",
            "line": "#34372a",
            "line_soft": "#272a1f",
            "line_strong": "#4b4e39",
            "bone": "#f9f5e5",      # Primary light text
            "dim": "#e0d8c0",       # Secondary text
            "mute": "#c8bfb0",      # Muted text
            "faint": "#ad9f78",     # Subtle text
            "amber": "#e8b84b",     # Accent
            "red": "#e0705a",
            "red_line": "#6f3f36",
            "sel": "#2a2818",
            "frame": "#202217",
            "frame_line": "#565a40",
            "accent_line": "#7a6a3e",
            "accent_bg": "#211f12",
            "accent_bg_hi": "#2a2716",
            "accent_border": "#5a4d28",
            "accent_deep": "#6a5a2f",
            "accent_light": "#f5ebdc",
            "check_line": "#5a5d45",
            "row_hover": "#1c1e14",
            "deck": "#15170f",
            "on_primary": "#16170f",
            "primary_hi": "#f5efdd",
            "on_accent": "#171309",
            "on_accent_dim": "#3d331c",
            "on_danger": "#171309",
            "danger_hi": "#ec806c",
            "danger_bg": "#211711",
            "frame_hover": "#7c7f60",
            "film_ink": "#ece6d3",
            "scrim": "#be080905",
        },
    },
    "blue": {
        "name": "群青",
        "mode": "dark",
        "desc": "夜の青とスカイブルー",
        "colors": {
            "bg": "#06080f",
            "win": "#0f1522",
            "panel": "#151d2e",
            "raise": "#1c2740",
            "film": "#0a101c",
            "line": "#2b3a56",
            "line_soft": "#1f2a40",
            "line_strong": "#41597f",
            "bone": "#f2f6ff",
            "dim": "#ccd7ea",
            "mute": "#a9b8d2",
            "faint": "#8ea2c4",
            "amber": "#74b9ff",
            "red": "#f0837a",
            "red_line": "#6d3f44",
            "sel": "#1b2d4a",
            "frame": "#1a2436",
            "frame_line": "#50688e",
            "accent_line": "#4a6f9f",
            "accent_bg": "#12203a",
            "accent_bg_hi": "#172a49",
            "accent_border": "#2f4f79",
            "accent_deep": "#3f6796",
            "accent_light": "#d8ecff",
            "check_line": "#3c557a",
            "row_hover": "#131c2d",
            "deck": "#0c1322",
            "on_primary": "#081120",
            "primary_hi": "#e0ebfb",
            "on_accent": "#071425",
            "on_accent_dim": "#16304d",
            "on_danger": "#1c0c0e",
            "danger_hi": "#f69790",
            "danger_bg": "#27161a",
            "frame_hover": "#5f7ea8",
            "film_ink": "#d9e6fa",
            "scrim": "#be05070d",
        },
    },
    "jade": {
        "name": "翠",
        "mode": "dark",
        "desc": "深い森とミントグリーン",
        "colors": {
            "bg": "#060d09",
            "win": "#0e1811",
            "panel": "#142019",
            "raise": "#1b2b21",
            "film": "#09120d",
            "line": "#2a3d30",
            "line_soft": "#1e2d24",
            "line_strong": "#3f5c4a",
            "bone": "#f0f8f1",
            "dim": "#cce2cf",
            "mute": "#a6c2ab",
            "faint": "#8bab94",
            "amber": "#5fd6a1",
            "red": "#ee8172",
            "red_line": "#6d3f3c",
            "sel": "#1a3528",
            "frame": "#182a20",
            "frame_line": "#4b6b57",
            "accent_line": "#3f7259",
            "accent_bg": "#102a1e",
            "accent_bg_hi": "#153526",
            "accent_border": "#2d5943",
            "accent_deep": "#3a6e53",
            "accent_light": "#d7f8e6",
            "check_line": "#3a5a48",
            "row_hover": "#121e17",
            "deck": "#0b1510",
            "on_primary": "#07130e",
            "primary_hi": "#e2f4e7",
            "on_accent": "#06150e",
            "on_accent_dim": "#173a29",
            "on_danger": "#1a0c0c",
            "danger_hi": "#f29688",
            "danger_bg": "#241615",
            "frame_hover": "#5d826b",
            "film_ink": "#d8ecdd",
            "scrim": "#be050b07",
        },
    },
    "violet": {
        "name": "菫",
        "mode": "dark",
        "desc": "夜色の紫とラベンダー",
        "colors": {
            "bg": "#0a0710",
            "win": "#141020",
            "panel": "#1b162c",
            "raise": "#241d39",
            "film": "#100b19",
            "line": "#372e50",
            "line_soft": "#251f38",
            "line_strong": "#514374",
            "bone": "#f7f2ff",
            "dim": "#ddd1f0",
            "mute": "#bdadd9",
            "faint": "#a697c6",
            "amber": "#b99bff",
            "red": "#f1838c",
            "red_line": "#6f3c47",
            "sel": "#2b2145",
            "frame": "#221a36",
            "frame_line": "#5b4b80",
            "accent_line": "#6b579e",
            "accent_bg": "#1f1638",
            "accent_bg_hi": "#291f48",
            "accent_border": "#4a3970",
            "accent_deep": "#5a4789",
            "accent_light": "#e9ddff",
            "check_line": "#574878",
            "row_hover": "#171126",
            "deck": "#110c1c",
            "on_primary": "#0f081a",
            "primary_hi": "#eee6fb",
            "on_accent": "#150a28",
            "on_accent_dim": "#33204f",
            "on_danger": "#180b10",
            "danger_hi": "#f59aa2",
            "danger_bg": "#26151c",
            "frame_hover": "#6d5b94",
            "film_ink": "#e5daf8",
            "scrim": "#be08050d",
        },
    },
    "sakura": {
        "name": "桜",
        "mode": "dark",
        "desc": "深いプラムと桜色",
        "colors": {
            "bg": "#0d070a",
            "win": "#190f14",
            "panel": "#21151b",
            "raise": "#2c1c24",
            "film": "#130a0f",
            "line": "#422a35",
            "line_soft": "#2e1e27",
            "line_strong": "#603d4c",
            "bone": "#fff2f5",
            "dim": "#f0cfd7",
            "mute": "#d3acb7",
            "faint": "#bd96a2",
            "amber": "#ff9eb5",
            "red": "#ff7f6e",
            "red_line": "#7c4038",
            "sel": "#39202b",
            "frame": "#2a1921",
            "frame_line": "#71495a",
            "accent_line": "#8a4a5f",
            "accent_bg": "#331521",
            "accent_bg_hi": "#401b2a",
            "accent_border": "#6b3547",
            "accent_deep": "#83455a",
            "accent_light": "#ffe1e9",
            "check_line": "#654050",
            "row_hover": "#1c1117",
            "deck": "#160c11",
            "on_primary": "#1c0910",
            "primary_hi": "#fbe4ea",
            "on_accent": "#210812",
            "on_accent_dim": "#502434",
            "on_danger": "#1f0a06",
            "danger_hi": "#ff9587",
            "danger_bg": "#30150f",
            "frame_hover": "#8a5a6b",
            "film_ink": "#f7dfe6",
            "scrim": "#be0c0508",
        },
    },
    "ink": {
        "name": "墨",
        "mode": "dark",
        "desc": "モノクロームの静かな配色",
        "colors": {
            "bg": "#08080a",
            "win": "#141417",
            "panel": "#1b1c1f",
            "raise": "#242529",
            "film": "#0e0f11",
            "line": "#35373c",
            "line_soft": "#27292d",
            "line_strong": "#4c4f56",
            "bone": "#f5f5f3",
            "dim": "#d6d7d4",
            "mute": "#b4b6b2",
            "faint": "#9b9e98",
            "amber": "#e6e6e2",
            "red": "#e87a6e",
            "red_line": "#6f403a",
            "sel": "#2c2d31",
            "frame": "#222327",
            "frame_line": "#5b5e64",
            "accent_line": "#6c6e73",
            "accent_bg": "#232428",
            "accent_bg_hi": "#2b2c30",
            "accent_border": "#4a4c50",
            "accent_deep": "#6a6c70",
            "accent_light": "#ffffff",
            "check_line": "#505256",
            "row_hover": "#1a1b1e",
            "deck": "#101114",
            "on_primary": "#101113",
            "primary_hi": "#e3e3df",
            "on_accent": "#101113",
            "on_accent_dim": "#3a3b3d",
            "on_danger": "#18100e",
            "danger_hi": "#f09288",
            "danger_bg": "#281715",
            "frame_hover": "#777a80",
            "film_ink": "#e8e8e5",
            "scrim": "#be050506",
        },
    },
    "paper": {
        "name": "紙",
        "mode": "light",
        "desc": "生成りの紙と焦茶のインク",
        "colors": {
            "bg": "#efe7d6",
            "win": "#f6f0e2",
            "panel": "#ebe3d1",
            "raise": "#e2d8c2",
            "film": "#e2d6bd",
            "line": "#c9bda3",
            "line_soft": "#ded3bc",
            "line_strong": "#a8976f",
            "bone": "#2c2418",
            "dim": "#4b4030",
            "mute": "#665942",
            "faint": "#6e5d3f",
            "amber": "#7a4e08",
            "red": "#b03a2e",
            "red_line": "#c98d80",
            "sel": "#ded1b2",
            "frame": "#f3ecdd",
            "frame_line": "#a8946d",
            "accent_line": "#a87f35",
            "accent_bg": "#f0e4c6",
            "accent_bg_hi": "#e8d9b4",
            "accent_border": "#b09050",
            "accent_deep": "#c7a55c",
            "accent_light": "#6f4a08",
            "check_line": "#a8986f",
            "row_hover": "#e5dcc8",
            "deck": "#eee6d4",
            "on_primary": "#fbf6ea",
            "primary_hi": "#453a29",
            "on_accent": "#fff8e9",
            "on_accent_dim": "#f7efd9",
            "on_danger": "#fff5ef",
            "danger_hi": "#c34c3d",
            "danger_bg": "#f3ded6",
            "frame_hover": "#8a7550",
            "film_ink": "#6b5940",
            "scrim": "#8c1a1408",
        },
    },
    "moon": {
        "name": "月白",
        "mode": "light",
        "desc": "月光色の軽やかな明るさ",
        "colors": {
            "bg": "#e8edf2",
            "win": "#f4f7fa",
            "panel": "#e9eef4",
            "raise": "#dfe6ee",
            "film": "#e0e7ee",
            "line": "#bcc8d6",
            "line_soft": "#d3dce6",
            "line_strong": "#94a6ba",
            "bone": "#1c2733",
            "dim": "#38485a",
            "mute": "#54687d",
            "faint": "#53677c",
            "amber": "#17679e",
            "red": "#b23c3c",
            "red_line": "#ce9a9a",
            "sel": "#d5e2ef",
            "frame": "#f1f5f9",
            "frame_line": "#8ea3b8",
            "accent_line": "#6f93b5",
            "accent_bg": "#e2edf7",
            "accent_bg_hi": "#d7e6f4",
            "accent_border": "#8aabc8",
            "accent_deep": "#a9c2d8",
            "accent_light": "#0f5a8c",
            "check_line": "#93a7b9",
            "row_hover": "#e2e9f0",
            "deck": "#eff3f7",
            "on_primary": "#f7fbff",
            "primary_hi": "#32455a",
            "on_accent": "#ffffff",
            "on_accent_dim": "#dce9f4",
            "on_danger": "#fff7f7",
            "danger_hi": "#c45252",
            "danger_bg": "#f2dede",
            "frame_hover": "#788fa5",
            "film_ink": "#45596e",
            "scrim": "#8c101820",
        },
    },
}

# 現在の配色。切り替え時はこの辞書の中身を置き換える。
COL = dict(THEMES[DEFAULT_THEME]["colors"])
_ACTIVE_THEME = [DEFAULT_THEME]


def active_theme():
    """現在選択中のテーマ名を返す。"""
    return _ACTIVE_THEME[0]


def apply_theme_palette(name):
    """COL を指定テーマの色で置き換える（適用済みウィジェットの更新は別途）。"""
    global COL
    key = name if name in THEMES else DEFAULT_THEME
    # clear()+update() だと、切り替えの途中で描画が走ったときに
    # 空・部分的な辞書を見て KeyError になり得る。辞書ごと差し替える。
    COL = dict(THEMES[key]["colors"])
    _ACTIVE_THEME[0] = key
    return key

FONT_DIR = Path(__file__).resolve().parent / "fonts"
UI_FONT = "Noto Sans JP"  # Standard font: Noto Sans JP
MONO_FONT = "IBM Plex Mono"

# Track font availability for reporting
_FONT_STATUS = {"UI_FONT_FOUND": False, "MONO_FONT_FOUND": False}


def load_fonts():
    """同梱フォントを読み込む。無ければシステムの日本語フォントへ。"""
    global UI_FONT, MONO_FONT
    families = set(QFontDatabase.families())
    if FONT_DIR.is_dir():
        for name in ("Murecho[wght].ttf", "IBMPlexMono-Regular.ttf",
                     "IBMPlexMono-Medium.ttf"):
            p = FONT_DIR / name
            if p.exists():
                QFontDatabase.addApplicationFont(str(p))
        families = set(QFontDatabase.families())

    # Check and set UI_FONT (Noto Sans JP as primary, with fallback chain)
    if UI_FONT in families:
        _FONT_STATUS["UI_FONT_FOUND"] = True
    else:
        # Try fallback fonts for Japanese UI text
        for cand in ("Noto Sans CJK JP", "Yu Gothic UI"):
            if cand in families:
                UI_FONT = cand
                break
        else:
            UI_FONT = "Sans Serif"
        # Report if preferred font not available
        if UI_FONT != "Noto Sans JP":
            print(f"注意: 'Noto Sans JP' が見つかりませんでした。代替フォント: {UI_FONT}", file=sys.stderr)

    # Check and set MONO_FONT
    if MONO_FONT in families:
        _FONT_STATUS["MONO_FONT_FOUND"] = True


def ui_font(px, weight=QFont.Weight.Normal):
    """Create UI font with Noto Sans JP (or fallback).

    Default weight: Normal (400) for regular text.
    Override with specific weights as needed:
    - Normal (400): 通常テキスト・補助テキスト
    - Medium (500): ラベル・テーブルヘッダー
    - DemiBold (600): 見出し・重要な数値
    """
    f = QFont(UI_FONT)
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def mono_font(px, weight=QFont.Weight.Medium):
    """Create monospace font for numerical values.

    Default weight: Medium (500) for better visibility of timestamps/numbers.
    """
    f = QFont(MONO_FONT)
    f.setPixelSize(px)
    f.setWeight(weight)
    return f


def qcol(name, alpha=None):
    # paintEvent の中で例外を出すと QPainter が閉じないまま残り、
    # その後の描画が連鎖的に壊れて落ちることがある。色が引けなくても
    # 代替色で描画を続ける。
    try:
        c = QColor(COL[name])
    except (KeyError, TypeError):
        c = QColor("#888888")
    if not c.isValid():
        c = QColor("#888888")
    if alpha is not None:
        c.setAlpha(alpha)
    return c


def repolish(w):
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


# ---------------------------------------------------------------- QSS
# Typography: Noto Sans JP (UI_FONT) as primary, IBM Plex Mono for numbers
# Font weights: Normal(400)=通常・補助, Medium(500)=ラベル・ヘッダー, DemiBold(600)=重要
QSS_TEMPLATE = """
* { font-family: "@UI@"; font-size: 13px; color: @DIM@; }
QMainWindow, QWidget#root { background: @WIN@; }
QWidget#topbar { background: @WIN@; border-bottom: 1px solid @LINE_SOFT@; }
QLabel { background: transparent; }
QLabel#brandName { color: @BONE@; font-size: 13px; font-weight: 600; }
QPushButton#ver { background: transparent; border: 1px solid @LINE@; color: @FAINT@; border-radius: 3px; font-size: 10px; padding: 0 8px; }
QPushButton#ver:hover { border-color: @LINE_STRONG@; color: @BONE@; }
QLabel#brandSub { color: @MUTE@; font-size: 10px; border-left: 1px solid @LINE@; padding-left: 11px; margin-left: 3px; }
QFrame#chip { background: transparent; border: 1px solid @LINE@; border-radius: 3px; }
QLabel#chipText { color: @DIM@; font-family: "@MONO@"; font-size: 10px; }

QLabel#fileName { color: @BONE@; font-size: 17px; font-weight: 500; }
QLabel#specCaption { color: @MUTE@; font-size: 10px; }
QLabel#specValue { color: @BONE@; font-family: "@MONO@"; font-size: 12px; }
QLabel#specUnit { color: @MUTE@; font-size: 10px; }
QFrame#specs { border-left: 1px solid @LINE_SOFT@; }
QPushButton#replaceBtn { background: transparent; border: 1px solid @LINE@; color: @DIM@; border-radius: 3px; font-size: 11px; padding: 0 14px; }
QPushButton#replaceBtn:hover { border-color: @LINE_STRONG@; color: @BONE@; }
QPushButton#replaceBtn:disabled { color: @FAINT@; border-color: @LINE_SOFT@; }

QLabel#tlTitle { color: @DIM@; font-size: 12px; font-weight: 500; }
QLabel#legendLabel { color: @MUTE@; font-size: 10px; }
QLabel#tlInfo { color: @MUTE@; font-size: 10px; }
QLabel#tlEp { color: @AMBER@; font-family: "@MONO@"; font-size: 10px; }
QLabel#tlTime { color: @DIM@; font-family: "@MONO@"; font-size: 11px; }
QLabel#tlArrow { color: @FAINT@; font-family: "@MONO@"; font-size: 10px; }
QLabel#tlLen { color: @FAINT@; font-family: "@MONO@"; font-size: 10px; }
QLabel#tlHint { color: @FAINT@; font-size: 10px; }

QLabel#setTitle, QLabel#finishTitle { color: @DIM@; font-size: 11px; font-weight: 500; }
QPushButton#linkBtn { background: transparent; border: none; color: @MUTE@; font-size: 10px; text-align: right; padding: 2px 0; }
QPushButton#linkBtn:hover { color: @BONE@; }
QPushButton#linkBtn:disabled { color: @FAINT@; }
QFrame#fieldBox { background: @PANEL@; border: 1px solid @LINE@; border-radius: 3px; }
QFrame#fieldBox[focus="true"] { border-color: @ACCENT_LINE@; background: @RAISE@; }
QDoubleSpinBox, QSpinBox { background: transparent; border: none; color: @BONE@; font-family: "@MONO@"; font-size: 11px; padding: 0; }
QDoubleSpinBox:disabled, QSpinBox:disabled { color: @FAINT@; }
QLabel#fieldUnit { color: @MUTE@; font-size: 10px; }
QLabel#fieldCaption { color: @MUTE@; font-size: 10px; }
QCheckBox { color: @DIM@; font-size: 11px; spacing: 9px; }
QCheckBox:disabled { color: @FAINT@; }
QCheckBox::indicator { width: 14px; height: 14px; background: @PANEL@; border: 1px solid @CHECK_LINE@; border-radius: 2px; }
QCheckBox::indicator:hover { border-color: @MUTE@; }
QCheckBox::indicator:checked { background: @AMBER@; border-color: @AMBER@; }
QCheckBox::indicator:disabled { background: @PANEL@; border-color: @LINE_SOFT@; }
QCheckBox::indicator:checked:disabled { background: @ACCENT_DEEP@; border-color: @ACCENT_DEEP@; }
QCheckBox:focus { color: @BONE@; }
QPushButton#snapBtn { background: transparent; border: 1px solid @LINE_STRONG@; color: @BONE@; border-radius: 3px; font-size: 11px; text-align: left; padding: 0 12px; }
QPushButton#snapBtn:hover { border-color: @ACCENT_LINE@; background: @ACCENT_BG@; }
QPushButton#snapBtn[attention="true"] { border-color: @ACCENT_LINE@; }
QPushButton#snapBtn:disabled { color: @MUTE@; border-color: @LINE@; background: transparent; }
QPushButton#reverifyBtn { background: transparent; border: 1px solid @LINE@; color: @DIM@; border-radius: 3px; font-size: 10px; text-align: left; padding: 0 11px; }
QPushButton#reverifyBtn:hover { border-color: @ACCENT_LINE@; background: @ACCENT_BG@; color: @BONE@; }
QPushButton#reverifyBtn[attention="true"] { border-color: @ACCENT_LINE@; color: @AMBER@; }
QPushButton#reverifyBtn:disabled { color: @FAINT@; border-color: @LINE_SOFT@; }
QPushButton#reverifyReviewBtn { background: @ACCENT_BG@; border: 1px solid @ACCENT_LINE@; color: @AMBER@; border-radius: 3px; font-size: 10px; text-align: left; padding: 0 11px; }
QPushButton#reverifyReviewBtn:hover { background: @ACCENT_BG_HI@; color: @BONE@; }
QPushButton#reverifyReviewBtn:disabled { color: @FAINT@; border-color: @LINE_SOFT@; background: transparent; }
QPushButton#reverifyApplyBtn { background: @BONE@; border: none; color: @ON_PRIMARY@; font-size: 12px; font-weight: 600; padding: 0 20px; border-radius: 3px; }
QPushButton#reverifyApplyBtn:hover { background: @PRIMARY_HI@; color: @ON_PRIMARY@; }
QPushButton#reverifyApplyBtn:disabled { background: @RAISE@; color: @MUTE@; }
QLabel#snapNote { color: @FAINT@; font-size: 10px; }
QFrame#finishRule { background: @LINE_SOFT@; border: none; }
QLabel#finishText { color: @MUTE@; font-size: 10px; }
QPushButton#cleanupBtn { background: transparent; border: 1px solid @LINE@; color: @RED@; border-radius: 3px; font-size: 10px; text-align: left; padding: 0 11px; }
QPushButton#cleanupBtn:hover { border-color: @RED_LINE@; background: @DANGER_BG@; }
QPushButton#cleanupBtn:disabled { color: @FAINT@; border-color: @LINE_SOFT@; }
QLabel#cleanupNote { color: @FAINT@; font-size: 10px; }

QLabel#cueTitle { color: @DIM@; font-size: 12px; font-weight: 500; }
QLabel#cueCount { color: @MUTE@; font-family: "@MONO@"; font-size: 10px; }
QLabel#thumbTitle { color: @MUTE@; font-size: 10px; font-weight: 500; }
QLabel#thumbHint { color: @FAINT@; font-size: 10px; }
QFrame#thumbRule { background: @LINE_SOFT@; border: none; }
QScrollArea#thumbsScroll { background: transparent; border: none; }
QWidget#thumbsContainer { background: transparent; }
QTableWidget { background: transparent; border: 1px solid transparent; outline: 0; gridline-color: transparent; selection-background-color: @SEL@; selection-color: @BONE@; }
QTableWidget:focus { border: 1px solid @AMBER@; }
QTableWidget::item { border-bottom: 1px solid @LINE_SOFT@; padding: 0 8px; }
QTableWidget::item:selected { background: @SEL@; }
QTableWidget::item:hover { background: @ROW_HOVER@; }
QHeaderView { background: transparent; }
QHeaderView::section { background: transparent; color: @MUTE@; border: none; border-bottom: 1px solid @LINE@; padding: 2px 8px; font-size: 10px; font-weight: 500; }
QHeaderView::section:hover { color: @DIM@; }
QTableCornerButton::section { background: transparent; border: none; }
QWidget#checkCell, QWidget#longCell { background: transparent; border-bottom: 1px solid @LINE_SOFT@; }
QWidget#checkCell[selected="true"] { background: @SEL@; border-left: 2px solid @AMBER@; border-bottom: 1px solid @LINE_SOFT@; }
QWidget#longCell[selected="true"] { background: @SEL@; }

QFrame#pendingBar { background: @ACCENT_BG@; border: 1px solid @ACCENT_BORDER@; border-radius: 3px; }
QLabel#pendingText { color: @DIM@; font-size: 11px; }
QPushButton#applyBtn { background: transparent; border: 1px solid @ACCENT_LINE@; color: @AMBER@; border-radius: 2px; font-size: 10px; padding: 4px 10px; }
QPushButton#applyBtn:hover { background: @ACCENT_BG_HI@; }

QFrame#deck { background: @DECK@; border-top: 1px solid @LINE@; }
QLabel#statusText { color: @DIM@; font-size: 11px; }
QLabel#statusMeta { color: @FAINT@; font-family: "@MONO@"; font-size: 10px; border-left: 1px solid @LINE_SOFT@; padding-left: 10px; }
QProgressBar#deckProgress { background: @LINE_SOFT@; border: none; }
QProgressBar#deckProgress::chunk { background: @AMBER@; }
QPushButton { background: transparent; border: 1px solid transparent; border-radius: 3px; color: @DIM@; font-size: 11px; padding: 0 14px; }
QPushButton:hover { background: @RAISE@; color: @BONE@; }
QPushButton:focus { border-color: @AMBER@; color: @BONE@; }
QPushButton:disabled { color: @MUTE@; background: transparent; }
QPushButton#openBtn { border: 1px solid @LINE@; }
QPushButton#openBtn:hover { border-color: @LINE_STRONG@; color: @BONE@; background: transparent; }
QPushButton#splitBtn[role="primary"] { background: @BONE@; border: none; color: @ON_PRIMARY@; font-weight: 600; padding: 0 22px; }
QPushButton#splitBtn[role="primary"]:hover { background: @PRIMARY_HI@; color: @ON_PRIMARY@; }
QPushButton#splitBtn[role="primary"]:disabled { background: @RAISE@; color: @MUTE@; }
QPushButton#splitBtn[role="danger"] { border: 1px solid @RED_LINE@; color: @RED@; background: transparent; padding: 0 24px; }
QPushButton#splitBtn[role="danger"]:hover { background: @DANGER_BG@; border-color: @RED@; color: @RED@; }
QPushButton#chooseBtn { background: @BONE@; border: none; color: @ON_PRIMARY@; font-weight: 600; font-size: 12px; padding: 0 22px; }
QPushButton#chooseBtn:hover { background: @PRIMARY_HI@; color: @ON_PRIMARY@; }

QLabel#emptyTitle { color: @BONE@; font-size: 25px; font-weight: 500; }
QLabel#emptyDesc { color: @MUTE@; font-size: 12px; }
QLabel#emptyNote { color: @FAINT@; font-size: 10px; }
QLabel#emptyError { color: @RED@; font-size: 11px; }
QFrame#exampleChip { background: @PANEL@; border: 1px solid @LINE@; border-radius: 3px; }
QLabel#exampleName { color: @MUTE@; font-family: "@MONO@"; font-size: 10px; }

QFrame#jobItem { background: transparent; border: 1px solid transparent; border-radius: 3px; }
QFrame#jobItem:hover { background: @RAISE@; border-color: @LINE_SOFT@; }
QFrame#jobItem[current="true"] { background: @SEL@; border-left: 2px solid @AMBER@; }

QFrame#jobTab { background: transparent; border: 1px solid transparent; border-bottom: 2px solid transparent; border-radius: 4px 4px 0 0; }
QFrame#jobTab:hover { background: @RAISE@; }
QFrame#jobTab[current="true"] { background: @SEL@; border-bottom: 2px solid @AMBER@; }
QLabel#jobTabStatus { color: @MUTE@; font-size: 10px; }
QFrame#jobTab[current="true"] QLabel#jobTabStatus { color: @BONE@; }
QScrollArea#jobTabsScroll { background: transparent; border: none; }
QWidget#jobTabsContainer { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 8px; margin: 0; }
QScrollBar::handle:horizontal { background: @LINE@; min-width: 24px; border-radius: 4px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }

QFrame#dialogCard { background: @PANEL@; border: 1px solid @LINE_STRONG@; border-radius: 4px; }
QLabel#dlgTitle { color: @BONE@; font-size: 19px; font-weight: 500; }
QLabel#dlgBody { color: @DIM@; font-size: 13px; }
QLabel#dlgTarget { color: @MUTE@; font-family: "@MONO@"; font-size: 12px; background: @WIN@; border: 1px solid @LINE_SOFT@; padding: 10px 12px; }
QLabel#dlgNote { color: @FAINT@; font-size: 11px; }
QTextEdit#dlgList { background: @WIN@; border: 1px solid @LINE_SOFT@; padding: 10px 12px; }
QPushButton#dlgCancel { border: 1px solid @LINE@; background: transparent; color: @DIM@; font-size: 13px; padding: 0 18px; }
QPushButton#dlgCancel:hover { border-color: @LINE_STRONG@; color: @BONE@; }
QPushButton#dlgConfirm { background: @RED@; border: none; color: @ON_DANGER@; font-size: 13px; padding: 0 20px; }
QPushButton#dlgConfirm:hover { background: @DANGER_HI@; color: @ON_DANGER@; }

QLineEdit { background: @PANEL@; color: @BONE@; border: 1px solid @LINE@; border-radius: 2px; padding: 0 4px; font-family: "@MONO@"; font-size: 11px; }
QLineEdit:focus { border-color: @AMBER@; }
QScrollBar:vertical { background: transparent; width: 8px; margin: 0; }
QScrollBar::handle:vertical { background: @LINE@; min-height: 24px; border-radius: 4px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QToolTip { background: @RAISE@; color: @BONE@; border: 1px solid @LINE_STRONG@; padding: 5px 8px; }

QFrame#themeRule { background: @LINE_SOFT@; border: none; }

QMenu { background: @PANEL@; border: 1px solid @LINE_STRONG@; padding: 4px; }
QMenu::item { padding: 6px 22px 6px 10px; border-radius: 3px; }
QMenu::item:selected { background: @SEL@; color: @BONE@; }
QMenu::separator { height: 1px; background: @LINE_SOFT@; margin: 5px 8px; }
"""


def build_qss():
    q = QSS_TEMPLATE
    for key, val in COL.items():
        q = q.replace("@" + key.upper() + "@", val)
    q = q.replace("@UI@", UI_FONT).replace("@MONO@", MONO_FONT)
    return q


def build_palette():
    """QSS で覆えない部分（ネイティブ描画・ダイアログ）用のパレット。"""
    pal = QPalette()
    pal.setColor(QPalette.Window, qcol("win"))
    pal.setColor(QPalette.WindowText, qcol("bone"))
    pal.setColor(QPalette.Base, qcol("panel"))
    pal.setColor(QPalette.AlternateBase, qcol("raise"))
    pal.setColor(QPalette.Text, qcol("bone"))
    pal.setColor(QPalette.Button, qcol("panel"))
    pal.setColor(QPalette.ButtonText, qcol("bone"))
    pal.setColor(QPalette.Highlight, qcol("sel"))
    pal.setColor(QPalette.HighlightedText, qcol("bone"))
    pal.setColor(QPalette.ToolTipBase, qcol("raise"))
    pal.setColor(QPalette.ToolTipText, qcol("bone"))
    return pal


SETTINGS_ORG = "atx-splitter"
SETTINGS_APP = "AT-X Splitter"
THEME_SETTING_KEY = "appearance/theme"


def load_theme_pref():
    """保存されたテーマ名を返す（不明・未保存なら既定テーマ）。"""
    name = QSettings(SETTINGS_ORG, SETTINGS_APP).value(THEME_SETTING_KEY, DEFAULT_THEME)
    return name if isinstance(name, str) and name in THEMES else DEFAULT_THEME


def save_theme_pref(name):
    QSettings(SETTINGS_ORG, SETTINGS_APP).setValue(THEME_SETTING_KEY, name)


# ---------------------------------------------------------------- helpers
def fmt(t):
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def parse(s):
    p = [float(x) for x in s.strip().split(":")]
    while len(p) < 3:
        p.insert(0, 0)
    return p[0] * 3600 + p[1] * 60 + p[2]


def probe(path):
    # ffprobe/ffmpeg の出力には、TSのサービス名などARIB系の非UTF-8バイトが
    # 混ざることがある。厳密デコードで例外にすると呼び出し側のスレッドが
    # 落ちるため、置換して読み続ける。
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)], text=True,
        encoding="utf-8", errors="replace")
    return float(out.strip())


# ---------------------------------------------------------------- thumbnails
# 開始位置サムネイルの取得条件。表示用より少し大きめに取り、縮小して描く。
THUMB_FETCH_WIDTH = 160
THUMB_FETCH_TIMEOUT = 20.0
THUMB_CACHE_LIMIT = 240
# 開始サムネイルは開始時刻ちょうどではなく、開始直前の映像を見せるために
# 5秒前のフレームを取得する。
THUMB_LEAD_SECONDS = 5.0
# 同時に取得するffmpegの数。NASへの同時アクセスを抑えるため上限を設ける。
# 境界検出中はSnapperのCPU・NASアクセスを妨げないよう1件に絞り、検出
# 終了後に通常の並列数へ戻す（取得自体は止めない）。
THUMB_MAX_WORKERS = 3
THUMB_SNAP_WORKERS = 1
# 完了直後の結果を覚えておく件数。GUIが結果を受け取る前に同じキーを
# 再要求しても、ffmpegをもう一度起動しないための短い記憶。
THUMB_RESULT_MEMORY = 128
# 取得済みサムネイルを使ったAT-Xロゴ類似度の評価。同じフレームを
# 再デコードせず、取得ワーカー内で照合する（GUIスレッドを止めない）。
THUMB_LOGO_CHECK = True
THUMB_LOGO_CACHE_LIMIT = 256
# サムネイル周辺の追加調査。ロゴが見つからない境界だけ、短い範囲を
# 低い並列数で追加解析する。通常は既存のロゴ検出（境界の前後12秒）が
# サムネイル時刻も含むため、この調査は走らない。
THUMB_LOGO_PROBE_MAX = 3          # 一度に予約する追加調査の上限（完了後に次を探す）
THUMB_LOGO_PROBE_BEFORE = 20.0    # サムネイル時刻より前を調べる秒数
THUMB_LOGO_PROBE_AFTER = 10.0     # サムネイル時刻より後を調べる秒数
THUMB_LOGO_PROBE_FPS = 3.0        # 追加調査の粗い走査fps（通常は2.0）
THUMB_LOGO_PROBE_WIDTH = 320


def thumbnail_fetch_time(start_time):
    """開始時刻から、サムネイルを取得する動画内時刻を返す。

    開始の5秒前を取得し、動画の先頭より前には移動しない（0秒が下限）。
    キャッシュキーと取得要求で同じ値を使うため、ミリ秒精度に丸める。
    """
    return max(0.0, round(float(start_time) - THUMB_LEAD_SECONDS, 3))


def thumbnail_key(job_id, path, t):
    """サムネイルキャッシュのキー。

    Job ID・元動画・取得時刻をすべて含める。Jobが切り替わったときや開始
    境界が変わって取得時刻が変わったときに、古い画像を再利用しない。
    """
    return (str(job_id), os.path.abspath(os.fspath(path)),
            round(float(t), 3))


def _thumbnail_command(path, t, width):
    """1フレームだけを取り出すffmpegコマンド。

    `-ss` を入力より前に置き、目的の位置の近くまでシークしてからデコード
    する。NAS上の長い動画でも先頭から読み直さないための指定。
    """
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        # -threads は入力側（デコーダ）にも指定する。出力側だけに指定すると
        # デコードが自動スレッド数（実測3〜4コア）で動き、並列取得や
        # Snapperの検出とCPUを奪い合ってしまう。
        "-threads", "1", "-filter_threads", "1",
        "-ss", f"{max(0.0, float(t)):.3f}",
        "-i", os.fspath(path),
        "-map", "0:v:0", "-frames:v", "1", "-an", "-sn", "-dn",
        "-threads", "1",
        "-vf", f"scale={max(1, int(width))}:-2:flags=lanczos",
        "-f", "image2pipe", "-c:v", "png", "-",
    ]


def extract_thumbnail_frame(path, t, width=THUMB_FETCH_WIDTH,
                            timeout=THUMB_FETCH_TIMEOUT, on_process=None,
                            return_rgb=False):
    """動画の指定時刻のフレームをQImageとして返す（GUIスレッド外で使う）。

    Args:
        path: 元動画のパス。
        t: 取得する時刻（秒）。0未満は0として扱う。
        width: 出力画像の幅（px）。高さはアスペクト比から決まる。
        timeout: ffmpegの実行時間上限（秒）。
        on_process: 起動したPopenを通知するコールバック。終了時はNoneで
            呼ぶ。呼び出し側が終了時にプロセスを止められるようにするため。
        return_rgb: Trueなら ``(QImage, RGB ndarray)`` を返す。RGB配列は
            PNGをPillowでデコードしたもので、ロゴ照合に再利用する。
            同じフレームをもう一度ffmpegで取り直さないための指定。

    Raises:
        RuntimeError: ffmpegを起動できない、失敗した、画像が得られない場合。
    """
    cmd = _thumbnail_command(path, t, width)
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as ex:
        raise RuntimeError(f"ffmpeg を起動できません: {ex}") from ex
    if on_process is not None:
        on_process(proc)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as ex:
            proc.kill()
            try:
                out, err = proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                out, err = b"", b""
            raise RuntimeError("サムネイル取得がタイムアウトしました") from ex
    finally:
        if on_process is not None:
            on_process(None)
    if proc.returncode != 0:
        detail = " ".join(
            (err or b"").decode("utf-8", "replace").split())
        if len(detail) > 300:
            detail = detail[:300] + "…"
        raise RuntimeError(
            detail or f"ffmpeg が終了コード {proc.returncode} で失敗しました")
    if not out:
        raise RuntimeError("サムネイルの画像データが空です")
    image = QImage.fromData(out, "PNG")
    if image.isNull():
        raise RuntimeError("取得した画像を読み込めません")
    if not return_rgb:
        return image
    # QImage.constBits() は環境によって寿命が安定しないため、同じPNGを
    # Pillowでデコードして照合用の配列を作る（ffmpegの再実行はしない）。
    rgb = None
    try:
        import numpy as np
        from PIL import Image
        with Image.open(io.BytesIO(out)) as decoded:
            rgb = np.asarray(decoded.convert("RGB"))
    except Exception:  # noqa: BLE001 - 照合できない場合も表示は継続する
        rgb = None
    return image, rgb


class ThumbnailService(QObject):
    """開始位置サムネイルを小さなワーカープールで取得する。

    - 同時に動かすffmpegは max_workers 件までに制限し、NASへの同時
      アクセスを抑える。境界検出中は呼び出し側が1件へ絞る。
    - 同じキーの要求は実行中・待機中を問わず重複させない。
    - Job切り替え時は generation を進め、古いJob向けの待機中・実行中の
      取得をすべて破棄する。結果はキー（Job ID＋ファイルパス＋取得時刻）
      付きで返すため、表示側が現在のJobの要求と照合できる。
    - 境界変更で不要になったキーは cancel_stale() で打ち切れる。
    """

    done = Signal(object, object)    # key, QImage
    failed = Signal(object, str)     # key, message
    # 取得した画像を使ったロゴ照合の結果（key, ThumbnailLogoResult）。
    # 照合できなかった場合は通知しない（done側の画像表示は継続する）。
    assessed = Signal(object, object)

    _RETIRE = object()               # 余剰ワーカーを終了させる合図

    def __init__(self, parent=None, max_workers=THUMB_MAX_WORKERS,
                 logo_check=THUMB_LOGO_CHECK, logo_checker=None):
        super().__init__(parent)
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._pending = set()        # (generation, key)
        self._generation = 0
        self._max_workers = max(1, int(max_workers))
        self._stop = threading.Event()
        self._workers = []           # 生存中のワーカースレッド
        self._worker_seq = 0
        self._procs = {}             # (generation, key) -> Popen（実行中）
        # 完了した結果の短い記憶（GUIへ届く前の再要求を抑止する）。
        self._completed = OrderedDict()
        # 取得済みサムネイルのロゴ照合。同じフレームを再デコードしない。
        self._logo_check = bool(logo_check)
        self._logo_checker = logo_checker
        # 取得数・処理時間・打ち切り数を確認できるようにする。
        self._stats = {
            "requested": 0,      # request() が呼ばれた数
            "accepted": 0,       # 実際にキューへ積んだ数
            "deduped": 0,        # 待機中・完了済みと同じキーで抑止した数
            "ignored": 0,        # 停止中・古い世代で受け付けなかった数
            "started": 0,        # ffmpeg起動まで進んだ数
            "completed": 0,      # 画像を取得できた数
            "failed": 0,         # 取得に失敗した数
            "canceled": 0,       # 打ち切った数（待機・実行中）
            "fetch_seconds": 0.0,   # 取得に要した時間の合計
            "max_fetch_seconds": 0.0,   # 1件あたりの最大取得時間
            "logo_checked": 0,   # ロゴ照合まで進んだ数
            "logo_failed": 0,    # ロゴ照合に失敗した数
            "logo_seconds": 0.0,  # ロゴ照合に要した時間の合計
            "max_logo_seconds": 0.0,  # 1件あたりの最大照合時間
        }

    def stats(self):
        """取得状況のスナップショットを返す（GUIスレッドから呼ぶ）。"""
        with self._lock:
            data = dict(self._stats)
            data.update({
                "pending": len(self._pending),
                "running": len(self._procs),
                "workers": len([t for t in self._workers if t.is_alive()]),
                "max_workers": self._max_workers,
            })
        return data

    def _note_completed_locked(self, pending_key):
        """完了したキーを短時間記憶する（ロック保持中に呼ぶ）。"""
        self._completed[pending_key] = None
        self._completed.move_to_end(pending_key)
        while len(self._completed) > THUMB_RESULT_MEMORY:
            self._completed.popitem(last=False)

    def set_generation(self, generation):
        """対象Jobの世代を更新し、古い世代の取得をすべて打ち切る。"""
        generation = int(generation)
        with self._lock:
            if generation == self._generation:
                return
            self._generation = generation
            stale = {pk for pk in self._pending if pk[0] != generation}
            self._pending -= stale
            for pk in list(self._completed):
                if pk[0] != generation:
                    del self._completed[pk]
            stale_procs = [proc for (gen, _key), proc in self._procs.items()
                           if gen != generation]
            # 実行中の取得も _pending に含まれているため、重複して数えない。
            self._stats["canceled"] += len(stale)
        self._terminate_all(stale_procs)

    def set_max_workers(self, count):
        """同時に取得するffmpegの数を変更する（GUIスレッドから呼ぶ）。

        増やした場合はワーカーを追加し、減らした場合は実行中の1件を
        終えた余剰ワーカーから順に終了する。待機中の要求は破棄しない。
        """
        count = max(1, int(count))
        with self._lock:
            if count == self._max_workers or self._stop.is_set():
                return
            old = self._max_workers
            self._max_workers = count
            self._workers = [t for t in self._workers if t.is_alive()]
            if count > old:
                while len(self._workers) < count:
                    if not self._spawn_worker_locked():
                        break
            else:
                # 実際に生きている余剰ワーカーだけを終了させる。ワーカーが
                # まだ居ないときに合図を積むと、後から入った要求より先に
                # 消費されて取得が取り残されるため。
                for _ in range(max(0, len(self._workers) - count)):
                    self._queue.put(self._RETIRE)

    def request(self, generation, key, path, t):
        """サムネイル取得を予約する（GUIスレッドから呼ぶ）。"""
        generation = int(generation)
        pending_key = (generation, key)
        with self._lock:
            self._stats["requested"] += 1
            if self._stop.is_set() or generation != self._generation:
                self._stats["ignored"] += 1
                return
            if pending_key in self._pending or pending_key in self._completed:
                # 同じ位置の取得が待機中・実行中・完了直後なら重複させない。
                self._stats["deduped"] += 1
                return
            self._pending.add(pending_key)
            self._stats["accepted"] += 1
            self._spawn_worker_locked()
        self._queue.put(
            (generation, pending_key, key, os.fspath(path), float(t)))

    def cancel_stale(self, keys):
        """指定したキー以外の待機中・実行中の取得を打ち切る。

        境界が変わって開始時刻が更新されたとき、古い位置のffmpegが
        ワーカーを占有し続けないようにする。打ち切った取得の結果は
        通知しないため、古い位置の画像が後から表示されることもない。
        """
        keep = set(keys)
        with self._lock:
            if self._stop.is_set():
                return
            stale_procs = []
            for pending_key in list(self._pending):
                if pending_key[0] != self._generation:
                    continue
                if pending_key[1] in keep:
                    continue
                self._pending.discard(pending_key)
                self._stats["canceled"] += 1
                proc = self._procs.pop(pending_key, None)
                if proc is not None:
                    stale_procs.append(proc)
        self._terminate_all(stale_procs)

    def stop(self):
        """待機中の要求を破棄し、実行中のffmpegを止めてスレッドを終了する。"""
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            self._generation += 1
            self._stats["canceled"] += len(self._pending)
            self._pending.clear()
            self._completed.clear()
            procs = [proc for _gen, proc in self._procs.items()]
            self._procs.clear()
            workers = list(self._workers)
            self._workers = []
        self._terminate_all(procs)
        for _ in workers:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        deadline = time.monotonic() + 2.0
        for thread in workers:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        # terminateで止まらないプロセスが残っていても、終了だけは待たない。
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    # ---------- workers ----------
    def _spawn_worker_locked(self):
        """空きがあればワーカーを1本起動する（ロック保持中に呼ぶ）。

        Returns:
            起動した場合はTrue、上限に達していて起動しなかった場合はFalse。
        """
        self._workers = [t for t in self._workers if t.is_alive()]
        if len(self._workers) >= self._max_workers:
            return False
        self._worker_seq += 1
        thread = threading.Thread(
            target=self._run, daemon=True,
            name=f"atx-thumbnail-{self._worker_seq}")
        self._workers.append(thread)
        thread.start()
        return True

    def _retire_if_surplus_locked(self, thread):
        """並列数が上限を超えていれば、このワーカーを一覧から外す。

        ロック保持中に呼ぶ。上限を下回るワーカーは残すため、全員が
        同時に終了して取得が止まることはない。
        """
        self._workers = [t for t in self._workers if t.is_alive()]
        if len(self._workers) <= self._max_workers:
            return False
        try:
            self._workers.remove(thread)
        except ValueError:
            return False
        return True

    @staticmethod
    def _terminate_all(procs):
        for proc in procs:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def _process_callback(self, pending_key):
        """ffmpegの起動・終了をサービスへ登録するコールバックを作る。"""
        def register(proc):
            kill = False
            with self._lock:
                if proc is None:
                    self._procs.pop(pending_key, None)
                elif (self._stop.is_set()
                      or pending_key[0] != self._generation
                      or pending_key not in self._pending):
                    # 起動と取り消しが競合した。この場で止める。
                    kill = True
                else:
                    self._procs[pending_key] = proc
            if kill:
                self._terminate_all((proc,))
        return register

    def _get_logo_checker(self):
        """ロゴ照合器を必要になった時点で1つ作る（ワーカー間で共有）。"""
        with self._lock:
            if self._logo_checker is None:
                from logo_detection import ThumbnailLogoChecker
                self._logo_checker = ThumbnailLogoChecker()
            return self._logo_checker

    def _fetch_with_logo_rgb(self, path, t, pending_key):
        """サムネイルを取得し、照合用のRGBも同じデコード結果から返す。

        テストなどで ``extract_thumbnail_frame`` が ``return_rgb`` を
        受け付けない実装に差し替えられている場合は、従来の呼び出しへ
        戻る（その場合はロゴ照合を行わない）。
        """
        callback = self._process_callback(pending_key)
        if not self._logo_check:
            return extract_thumbnail_frame(
                path, t, on_process=callback), None
        try:
            fetched = extract_thumbnail_frame(
                path, t, on_process=callback, return_rgb=True)
        except TypeError:
            fetched = extract_thumbnail_frame(
                path, t, on_process=callback)
        if isinstance(fetched, tuple):
            image = fetched[0] if fetched else None
            rgb = fetched[1] if len(fetched) > 1 else None
            return image, rgb
        return fetched, None

    def _task_active(self, generation, pending_key):
        with self._lock:
            return (not self._stop.is_set()
                    and generation == self._generation
                    and pending_key in self._pending)

    def _run(self):
        me = threading.current_thread()
        while True:
            with self._lock:
                if self._stop.is_set():
                    return
                # 並列数が引き下げられていたら、このワーカーは役目を終える。
                if self._retire_if_surplus_locked(me):
                    return
            task = self._queue.get()
            if task is None:
                return
            if task is self._RETIRE:
                # 余剰なら次周回の判定で終了する。余剰でなければ
                # 合図だけを消費して、次の要求を待つ。
                continue
            generation, pending_key, key, path, t = task
            with self._lock:
                stale = (self._stop.is_set()
                         or generation != self._generation
                         or pending_key not in self._pending)
                if stale:
                    self._pending.discard(pending_key)
            if stale:
                continue
            with self._lock:
                self._stats["started"] += 1
            image = None
            rgb = None
            error = None
            assessment = None
            logo_failed = False
            logo_elapsed = 0.0
            started_at = time.monotonic()
            try:
                image, rgb = self._fetch_with_logo_rgb(
                    path, t, pending_key)
            except Exception as ex:  # noqa: BLE001 - 取得失敗は表示だけに留める
                error = str(ex) or type(ex).__name__
            elapsed = time.monotonic() - started_at
            # 取得が打ち切られていない場合だけ、同じフレームを使って
            # ロゴ類似度を評価する（ffmpegの再実行はしない）。
            if (error is None and image is not None and rgb is not None
                    and self._logo_check
                    and self._task_active(generation, pending_key)):
                logo_started = time.monotonic()
                try:
                    assessment = self._get_logo_checker().measure(
                        path, rgb, t)
                except Exception as ex:  # noqa: BLE001 - 照合失敗は表示を妨げない
                    logo_failed = True
                    LOGO_LOG.info(
                        "thumbnail logo check failed: key=%s error=%s",
                        key, f"{type(ex).__name__}: {ex}")
                logo_elapsed = time.monotonic() - logo_started
            with self._lock:
                revoked = pending_key not in self._pending
                self._pending.discard(pending_key)
                stale = (self._stop.is_set()
                         or generation != self._generation
                         or revoked)
                if not stale:
                    if error is not None:
                        self._stats["failed"] += 1
                    else:
                        self._stats["completed"] += 1
                    self._stats["fetch_seconds"] += elapsed
                    self._stats["max_fetch_seconds"] = max(
                        self._stats["max_fetch_seconds"], elapsed)
                    if assessment is not None:
                        self._stats["logo_checked"] += 1
                        self._stats["logo_seconds"] += logo_elapsed
                        self._stats["max_logo_seconds"] = max(
                            self._stats["max_logo_seconds"], logo_elapsed)
                    elif logo_failed:
                        self._stats["logo_failed"] += 1
                    # シグナル配送前の再要求でもffmpegを再起動しない。
                    self._note_completed_locked(pending_key)
            if stale:
                continue
            if error is not None:
                self.failed.emit(key, error)
            else:
                self.done.emit(key, image)
                if assessment is not None:
                    self.assessed.emit(key, assessment)


class ProbeSignals(QObject):
    """バックグラウンドで実行した ffprobe の結果をGUIスレッドへ返す。"""

    done = Signal(int, object, float)   # seq, path, duration
    failed = Signal(int, str)           # seq, message


class ProbeTask:
    """probe() をGUIスレッド外（デーモンスレッド）で実行する。

    Snapper が並列で ffmpeg を動かしている間は、ffprobe の応答が遅れたり
    止まったりすることがある。GUIスレッドで同期実行するとイベントループが
    停止し、ウィンドウが固まったように見えるため、バックグラウンドで実行して
    結果だけをQtシグナルで返す。戻り値の反映先は呼び出し側が seq で判定する。
    """

    def __init__(self, seq, path, signals):
        self.seq = seq
        self.path = path
        self._signals = signals
        self._thread = threading.Thread(
            target=self._run, name=f"atx-probe-{seq}", daemon=True)

    def start(self):
        self._thread.start()

    def _run(self):
        try:
            dur = probe(self.path)
        except Exception as ex:  # noqa: BLE001
            self._signals.failed.emit(self.seq, str(ex))
        else:
            self._signals.done.emit(self.seq, self.path, float(dur))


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


def auto_period(D, N, e):
    """1話あたりの周期(秒)を推定。末尾の余り尺あり/なしの2通りのうち、2.5分刻みに近い方を採用"""
    if N == 1:
        return e
    p = min([(D - e) / (N - 1), D / N], key=lambda x: abs(x / 150 - round(x / 150)))
    g = round(p / 150) * 150
    return g if abs(p - g) < 20 else round(p)


def _weighted_median(pairs):
    """(値, 重み) の重み付き中央値を返す。"""
    ordered = sorted(pairs)
    threshold = sum(w for _v, w in ordered) / 2.0
    cumulative = 0.0
    for value, weight in ordered:
        cumulative += weight
        if cumulative > threshold:
            return value
    return ordered[-1][0]


def _isotonic_median(values, weights):
    """単調非減少で、重み付き絶対誤差が最小の近似列を返す（PAVA）。

    順序に反する区間は1つのブロックにまとめ、ブロック内の全境界を
    重み付き中央値へ寄せる。重い境界（信頼できる境界）は中央値に
    なりやすく、軽い境界の方が大きく動く。
    """
    pools = []          # [[index, ...], ...]
    for i in range(len(values)):
        pool = [i]
        while pools:
            prev = pools[-1]
            prev_median = _weighted_median(
                [(values[j], weights[j]) for j in prev])
            pool_median = _weighted_median(
                [(values[j], weights[j]) for j in pool])
            if prev_median <= pool_median:
                break
            pool = pools.pop() + pool
        pools.append(pool)
    result = list(values)
    for pool in pools:
        median = _weighted_median([(values[j], weights[j]) for j in pool])
        for j in pool:
            result[j] = median
    return result


def enforce_boundary_order(values, D, *, hard=(), manual=(), logo_starts=()):
    """境界列 0 <= S0 <= E0 <= S1 <= E1 <= ... <= D を必ず満たすよう直す。

    Args:
        values: {(行, 列): 時刻}。列3=開始、列4=終了。存在する境界
            だけを対象にし、それ以外のキーはそのまま返す。
        D: 動画の総時間（秒）。0以下なら上限なしとして扱う。
        hard: 絶対に動かさない境界（固定・自動検出の対象外）。
            hard同士が既に順序に反している場合だけは、順序を優先して
            開始側を残し、終了側を動かす（両立しないため）。
        manual: 手動で確定した境界。自動境界より優先して残す。
        logo_starts: AT-Xロゴで裏付けられた開始境界。手動境界より
            優先して残す（開始はほぼずれず、終了がずれるため）。

    優先順位は 固定・除外 > ロゴ確定開始 > 手動 > 自動 で、同じ
    優先順位なら開始を終了より優先する。したがって通常の重なり
    （前話の終了 > 次話の開始、開始 > 自話の終了）は、開始を動かさず
    終了側を詰めて解消する。

    Returns:
        (修正後の dict, {キー: (修正前, 修正後)})。入力は変更しない。
    """
    keys = sorted(
        (key for key in values
         if isinstance(key, tuple) and len(key) == 2
         and isinstance(key[0], int) and key[0] >= 0 and key[1] in (3, 4)),
        key=lambda key: (key[0], 0 if key[1] == 3 else 1))
    result = dict(values)
    if not keys:
        return result, {}
    limit = float(D) if D and float(D) > 0 else math.inf
    hard = set(hard or ())
    manual = set(manual or ())
    logo_starts = set(logo_starts or ())

    cleaned = []
    fallback = 0.0
    for key in keys:
        try:
            value = float(values[key])
        except (TypeError, ValueError):
            value = fallback
        if not math.isfinite(value):
            value = fallback
        value = min(max(value, 0.0), limit)
        cleaned.append(value)
        fallback = value

    def weight(key):
        if key in hard:
            base = 10_000_000.0
        elif key in logo_starts:
            base = 100_000.0
        elif key in manual:
            base = 10_000.0
        else:
            base = 1.0
        # 同じ優先順位では開始を残し、終了を動かす。
        return base * (10.0 if key[1] == 3 else 1.0)

    weights = [weight(key) for key in keys]
    hard_idx = [i for i, key in enumerate(keys) if key in hard]
    hard_ordered = all(cleaned[a] <= cleaned[b]
                       for a, b in zip(hard_idx, hard_idx[1:]))
    if hard_ordered:
        # 固定・除外境界を不動のアンカーとして区間ごとに直す。
        fixed = list(cleaned)
        anchors = [-1] + hard_idx + [len(keys)]
        for left, right in zip(anchors, anchors[1:]):
            segment = list(range(left + 1, right))
            if not segment:
                continue
            lo = cleaned[left] if left >= 0 else 0.0
            hi = cleaned[right] if right < len(keys) else limit
            adjusted = _isotonic_median(
                [cleaned[i] for i in segment],
                [weights[i] for i in segment])
            for i, value in zip(segment, adjusted):
                fixed[i] = min(max(value, lo), hi)
    else:
        # 固定同士が矛盾する既存状態では、順序そのものを優先する。
        fixed = [min(max(value, 0.0), limit)
                 for value in _isotonic_median(cleaned, weights)]

    changed = {}
    for key, value in zip(keys, fixed):
        result[key] = value
        try:
            old = float(values[key])
        except (TypeError, ValueError):
            old = None
        if old is None or not math.isfinite(old) or abs(value - old) > 1e-9:
            changed[key] = (old, value)
    return result, changed


def enforce_cuts_order(cuts, D, *, hard=(), manual=(), logo_starts=()):
    """[(開始, 終了), ...] に enforce_boundary_order を適用して返す。"""
    values = {}
    for row, (start, end) in enumerate(cuts):
        values[(row, 3)] = start
        values[(row, 4)] = end
    fixed, _changed = enforce_boundary_order(
        values, D, hard=hard, manual=manual, logo_starts=logo_starts)
    return [(fixed[(row, 3)], fixed[(row, 4)])
            for row in range(len(cuts))]


def boundary_order_violations(values):
    """順序に反する隣接境界の組 [(前キー, 後キー, 前値, 後値), ...] を返す。"""
    keys = sorted(
        (key for key in values
         if isinstance(key, tuple) and len(key) == 2
         and isinstance(key[0], int) and key[0] >= 0 and key[1] in (3, 4)
         and isinstance(values[key], (int, float))
         and math.isfinite(float(values[key]))),
        key=lambda key: (key[0], 0 if key[1] == 3 else 1))
    return [(a, b, float(values[a]), float(values[b]))
            for a, b in zip(keys, keys[1:])
            if float(values[a]) > float(values[b]) + 1e-9]


def build_cuts(D, N, e, p, skip, long=None):
    """long[k]=Trueの話は本編がe×2(例: 24分→48分)で、その分だけ以降の開始が後ろにずれる

    周期 p が本編長 e より短い設定などでも、前話の終了が次話の開始を
    越えないよう、開始位置の格子を残して終了側を詰める。
    """
    long = long or [False] * N
    cuts, slot = [], 0.0
    for k in range(N):
        L = e * 2 if long[k] else e
        cuts.append((slot + skip, min(slot + L, D)))
        slot += p + (e if long[k] else 0)
    return enforce_cuts_order(cuts, D)


def recalc_cuts(cuts, D, row, delta, locked=None, manual=None):
    """長尺設定の変更を、変更した話から最終話まで連鎖的に反映する。

    `row` 話の長さが `delta` 秒だけ変わるものとして、その話の終了位置
    を動かす。以降の話は、変更前の「前の話の終了からの間隔」と
    「その話自身の長さ」をそのまま使い、前の話の新しい終了位置から
    順に開始・終了を計算し直す。固定の24分などで全話を並べ直すのでは
    なく、境界補正や手動修正で得た実際の境界情報を引き継ぐ。

    すべての境界は 0 <= 開始 <= 終了 <= D に収める。動画の終端 D を
    超える分は、最終話側の終了位置を D で切り詰める。

    固定された境界（`locked`）は位置を変えない。固定境界に到達したら
    その位置を起点に、以降の話の間隔・長さの連鎖を続ける。

    Args:
        cuts: 変更前の [(開始, 終了), ...]（秒）。長さは len(cuts) 話。
        D: 元動画の総時間（秒）。
        row: 長尺設定を変更した話の index。
        delta: 終了位置の変化量（秒）。長尺ONは +本編の長さ、OFFは負値。
        locked: 固定された境界 {(行, 列), ...}（列3=開始 / 列4=終了）。
            自動検出の対象外もここに含めて渡す。
        manual: 手動で確定した境界。順序の調整では自動境界より残す。

    Returns:
        再計算後の [(開始, 終了), ...]。cuts と同じ長さの新しいリスト。
    """
    n = len(cuts)
    if n == 0 or not (0 <= row < n):
        return enforce_cuts_order(cuts, D, hard=locked, manual=manual)
    limit = max(float(D), 0.0)
    locked = set(locked or ())
    C_S, C_E = 3, 4

    def clamp(t):
        return min(max(float(t), 0.0), limit)

    old = [(clamp(s), max(clamp(e), clamp(s))) for s, e in cuts]
    result = list(cuts)

    # 変更した話より前の境界はそのまま返す（一切書き換えない）。
    # prev_end_* は k > row の各反復の前に、直前の話の値で更新される。
    prev_end_old = prev_end_new = 0.0

    for k in range(row, n):
        s, e = old[k]
        length = e - s
        if k == row:
            # 1. 変更した話: 終了位置だけを delta 秒動かす（開始位置は保持）。
            new_s, new_e = s, clamp(e + delta)
        else:
            # 2. 以降の話: 変更前の間隔と長さを保ったまま連鎖させる。
            gap = s - prev_end_old
            new_s = clamp(prev_end_new + gap)
            new_e = clamp(new_s + length)

        # 固定された境界は元の位置を維持する。開始だけが固定された場合は、
        # 話の長さを保つため終了位置を固定開始から計算し直す。
        if (k, C_S) in locked:
            new_s = s
            if k > row and (k, C_E) not in locked:
                new_e = clamp(s + length)
        if (k, C_E) in locked:
            new_e = e
            if (k, C_S) not in locked and new_s > new_e:
                # 終了が固定されていれば、開始を終了までに収める。
                new_s = new_e

        new_s, new_e = clamp(new_s), clamp(new_e)

        result[k] = (new_s, new_e)
        prev_end_old, prev_end_new = e, new_e

    # 最後に全境界の順序を保証する。変更した話より前は通常そのまま
    # だが、既に順序に反していた場合だけはここで直す（開始を残し、
    # 終了側を詰める。固定・除外は動かさない）。
    return enforce_cuts_order(result, limit, hard=locked, manual=manual)


def boundary_is_locked(job, row, col):
    """指定した境界そのものが固定されているか。

    隣接する話の開始・終了と時刻が同じでも、別の境界として固定状態を
    個別に判定する。一方を固定しても、もう一方は固定されない。
    """
    return (row, col) in job.locked


def boundary_is_excluded(job, row, col):
    """指定した境界が自動検出の対象外になっているか。

    固定（locked）とは独立した状態で、時間的な位置の保護ではなく
    「自動補正・再検証で解析しない」ことを表す。隣接する同位置の
    境界へ状態を伝播させず、手動編集は禁止しない。
    """
    return (row, col) in (getattr(job, "excluded", None) or ())


def normalize_scan_range(scan_range, dur):
    """指定範囲を (開始秒, 終了秒) に正規化する。無効なら None（全体）。

    Win（GUI）とSnapperの両方から使い、同じ規則で範囲を解釈する。
    """
    if scan_range is None:
        return None
    try:
        lo, hi = float(scan_range[0]), float(scan_range[1])
    except (TypeError, ValueError, IndexError):
        return None
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return None
    limit = max(float(dur or 0.0), 0.0)
    lo = min(max(lo, 0.0), limit)
    hi = min(max(hi, 0.0), limit)
    if hi - lo <= 1e-6:
        return None
    return lo, hi


MIN_GAP = 30.0   # 前の話の終わりから、次の話の開始までの最低秒数
MIN_END_LEN = 15.0   # 1話の開始から終了までに必要な最低秒数（誤検出の暴走を防ぐ）
WINDOWS = (60.0, 240.0, 480.0)   # 検索範囲(前後秒)。開始境界は見つからなければ順に広げる
BLACK_RE = re.compile(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)")

# --- 境界候補の評価 ---
# 予測位置からの距離を優先度として使い、黒フレーム・無音・音声変化・
# 場面転換の裏付けを加点する。既存の境界位置も常に候補に含め、
# 明確に良い候補が見つからない限り動かさない（累積ズレ防止）。
PRIOR_SIGMA = 20.0           # 予測位置の優先度が半分になる距離(秒)
PRIOR_WEIGHT = 40.0
LENGTH_PRIOR_WEIGHT = 18.0   # 予測した話の長さ・間隔からの外れ具合
BLACK_WEIGHT = 50.0
SILENCE_WEIGHT = 40.0
AUDIO_CHANGE_WEIGHT = 12.0
SCENE_CHANGE_WEIGHT = 12.0
# AT-Xロゴの検出結果による加点。実測（アルネの事件簿 S01E01-E12）では
# 真の開始位置のロゴが similarity 0.947〜0.948・confidence 1.000 で
# 検出され、非境界の対照窓では検出0件だった。重みは confidence=1.0 でも
# EVIDENCE_MIN(15) を単独で満たさない 14.0 とし、黒フレーム・無音などの
# 既存証拠と組み合わさったときだけ採否を後押しする。ロゴ候補だけでは
# 既存境界を動かさず、ロゴが無ければ従来どおり動作する。
LOGO_WEIGHT = 14.0
# 境界評価に使うロゴ候補の最低信頼度。LogoDetectorのSTRONG_CONFIDENCEと
# 同じ水準。弱い候補は表示用に保存だけして採点には使わない。
LOGO_MIN_CONFIDENCE = 0.65
# 開始サムネイルでもロゴを確認できた場合の、現在の境界を支持する加点。
# 新しい候補位置は作らず、既存の境界候補にだけ加える。ロゴ候補と同じ
# ロゴを別経路で確認したものなので、単独で閾値を超えない小さな重みにする。
THUMB_LOGO_SUPPORT_WEIGHT = 4.0
EXISTING_BONUS = 8.0         # 既存位置を候補として評価するときの下駄
MANUAL_BONUS = 60.0          # 手動修正は明確な根拠がない限り維持する
SWITCH_MARGIN = 5.0          # 既存位置から動かすのに必要な点差
MAX_WEAK_SHIFT = 20.0        # 黒+無音の両方が揃わない候補を許す最大移動量(秒)
EVIDENCE_MIN = 15.0          # 境界として採用する最低証拠点
MOVE_EVIDENCE_MIN = 40.0     # 根拠の無い既存位置から動かす最低証拠点
STRONG_EVIDENCE_MIN = 70.0   # 根拠のある既存位置を動かすのに必要な証拠点
MANUAL_OVERRIDE_EVIDENCE = 90.0  # 手動修正を動かすのに必要な証拠点
DURATION_WEIGHT = 12.0       # 最終話の終端(D)を候補にするときの加点


@dataclass
class BoundaryCandidate:
    """1つの境界候補と、その根拠（各0..1）。

    自動補正で見つかった候補は、そのまま Job.snap_candidates へ保存し、
    タイムラインのドラッグ時に吸着先として再利用する。
    """

    pos: float
    black: float = 0.0
    silence: float = 0.0
    audio: float = 0.0
    scene: float = 0.0
    logo: float = 0.0
    # 開始サムネイルでもロゴを確認できた証拠（0..1）。既存の境界を支持
    # するだけに使い、新しい位置や移動の根拠にはしない。
    thumb: float = 0.0
    existing: bool = False
    manual: bool = False
    duration: bool = False
    # 自動補正が最終的に選んだ境界かどうか（検出済み候補として表示する）。
    chosen: bool = False

    @property
    def evidence(self):
        """位置そのものの裏付け（予測位置への近さは含めない）。"""
        return (self.black * BLACK_WEIGHT + self.silence * SILENCE_WEIGHT
                + self.audio * AUDIO_CHANGE_WEIGHT + self.scene * SCENE_CHANGE_WEIGHT
                + self.logo * LOGO_WEIGHT
                + self.thumb * THUMB_LOGO_SUPPORT_WEIGHT)

    @property
    def source_label(self):
        """吸着理由の表示用ラベル。複数の根拠は「・」でつなぐ。"""
        parts = []
        if self.black > 0.0:
            parts.append("黒フレーム")
        if self.silence > 0.0:
            parts.append("無音")
        if self.scene > 0.0:
            parts.append("場面転換")
        if self.audio > 0.0:
            parts.append("音声変化")
        if self.logo > 0.0:
            parts.append("AT-Xロゴ")
        if self.thumb > 0.0:
            parts.append("開始サムネイルのロゴ")
        if self.duration:
            parts.append("動画終端")
        if not parts:
            if self.manual:
                parts.append("手動境界")
            elif self.existing:
                parts.append("現在の境界")
            elif self.chosen:
                parts.append("検出済み境界")
            else:
                parts.append("検出候補")
        return "・".join(dict.fromkeys(parts))

    def copy(self):
        """スレッド間で共有しないよう、同じ内容の候補を作る。"""
        return BoundaryCandidate(
            pos=self.pos, black=self.black, silence=self.silence,
            audio=self.audio, scene=self.scene, logo=self.logo,
            thumb=self.thumb, existing=self.existing,
            manual=self.manual, duration=self.duration, chosen=self.chosen)

    def merge(self, other, tol=0.3):
        """近い位置の候補を1つにまとめ、根拠を統合する。

        Returns:
            統合した場合はTrue、位置が離れていて統合しなかった場合はFalse。
        """
        if abs(self.pos - other.pos) > tol:
            return False
        self.black = max(self.black, other.black)
        self.silence = max(self.silence, other.silence)
        self.audio = max(self.audio, other.audio)
        self.scene = max(self.scene, other.scene)
        self.logo = max(self.logo, other.logo)
        self.thumb = max(self.thumb, getattr(other, "thumb", 0.0))
        self.existing = self.existing or other.existing
        self.manual = self.manual or other.manual
        self.duration = self.duration or other.duration
        self.chosen = self.chosen or other.chosen
        return True


def merge_candidate_lists(base, extra, tol=0.3):
    """候補リストを位置の近さで統合する（既存の根拠を失わない）。

    保存済み候補（base）へ新しく検出した候補（extra）を加える。同じ
    位置に別の根拠（黒＋無音など）があれば1つの候補にまとめる。
    """
    out = [c.copy() for c in (base or ())]
    for c in extra or ():
        item = c.copy() if isinstance(c, BoundaryCandidate) else c
        for m in out:
            if m.merge(item, tol=tol):
                break
        else:
            out.append(item)
    out.sort(key=lambda x: x.pos)
    return out


def pick(cands, col, exp, lo=1.9, hi=2.1):
    """開始(col3)は黒の終わり、終了(col4)は黒の始まりに合わせる。AT-Xのロゴ後の約2秒の黒を優先"""
    key = (lambda c: c[1]) if col == 3 else (lambda c: c[0])
    pool = [c for c in cands if lo <= c[2] <= hi] or cands
    return key(min(pool, key=lambda c: abs(key(c) - exp)))


# ---------------------------------------------------------------------------
# AT-Xロゴ検出（logo_detection.py）と候補評価の統合
# ---------------------------------------------------------------------------
# ロゴ検出は独立した処理として実装し（logo_detection.py）、ここでは
# 「検出結果をどの境界の候補として扱うか」だけを決める。検出結果だけで
# 既存の境界位置（job.vals）を動かすことはしない。

COL_START = 3   # vals のキーにおける「開始」列
COL_END = 4     # vals のキーにおける「終了」列

LOGO_SCAN_BEFORE = 12.0   # 境界位置の何秒前まで探索するか
LOGO_SCAN_AFTER = 12.0    # 境界位置の何秒後まで探索するか
LOGO_SCAN_MAX_SEGMENTS = 3  # 1境界で保持するロゴ区間数の上限
# ゲート窓確認の並列数。窓は話数分だけ離れた場所へのランダムアクセス
# になるため、全体走査（最大16）より控えめにする。NAS/HDDで競合が
# 気になる場合は ATX_LOGO_GATE_WORKERS で下げる。
LOGO_GATE_WORKERS_ENV = "ATX_LOGO_GATE_WORKERS"
# 開始サムネイルでロゴ確認済みの境界は粗走査を省略し、サムネイル
# 周辺だけ詳細解析する。ATX_LOGO_GATE_THUMB=off で従来どおり全窓を
# 粗走査から確認する（窓内の余分なロゴまで見たい場合）。
LOGO_GATE_THUMB_ENV = "ATX_LOGO_GATE_THUMB"


def _logo_gate_workers():
    """ゲート窓確認の並列数を返す（既定は最大8）。"""
    raw = os.environ.get(LOGO_GATE_WORKERS_ENV, "").strip()
    if raw:
        try:
            return max(1, min(32, int(raw)))
        except ValueError:
            pass
    return min(8, max(1, (os.cpu_count() or 4) // 4))


def _logo_gate_thumb_enabled():
    """サムネイル結果のゲート再利用が有効か。"""
    raw = os.environ.get(LOGO_GATE_THUMB_ENV, "").strip().lower()
    return raw not in ("0", "off", "none", "false")


def _thumbnail_gate_hint(job, key, center):
    """サムネイルでロゴ確認済みなら (サムネイル時刻, スケール) を返す。

    開始サムネイル（開始-5秒）の照合結果が強い境界では、ゲートの
    粗走査（±12秒）を省略してサムネイル周辺だけ詳細解析できる。
    境界が動いた後の古い判定や、探索中心から離れた判定は使わない。
    使えない場合は None（通常の窓確認へ進む）。
    """
    if not _logo_gate_thumb_enabled():
        return None
    check = (getattr(job, "thumbnail_checks", None) or {}).get(key) or {}
    if not check.get("thumb_detected") or check.get("protected"):
        return None
    try:
        confidence = float(check.get("confidence", 0.0) or 0.0)
        start = float(check.get("start"))
        thumb_time = float(check.get("thumbnail_time"))
        center = float(center)
    except (TypeError, ValueError):
        return None
    if confidence < 0.65:
        return None
    # 周期確認後の再確認では中心が数秒動くことがあるため、少しだけ
    # 許容する。大きくずれた判定は別境界のものとして使わない。
    if abs(start - center) > 3.0:
        return None
    if not (center - LOGO_SCAN_BEFORE <= thumb_time <= center + 2.0):
        return None
    try:
        scale = float(check.get("thumb_scale") or 0.0) or None
    except (TypeError, ValueError):
        scale = None
    return (thumb_time, scale)


# ---------------------------------------------------------------------------
# 動画全体のロゴ探索 → エピソード対応 → 境界探索の中心（ロゴ主軸）
# ---------------------------------------------------------------------------
# ロゴ終了から開始境界までの初期推定（秒）。実測（盾の勇者）では
# 1.97〜3.28秒だった。既存の境界値から中央値を推定できる場合はそれを使う。
LOGO_FIRST_LEAD_SECONDS = 2.5
LOGO_FIRST_LEAD_MIN = 0.5
LOGO_FIRST_LEAD_MAX = 5.0
# 出現と開始境界の対応付け。予測が大きくずれても順序で対応できるよう
# 広めの許容を取り、明らかに遠い組み合わせだけを除外する。
LOGO_FIRST_MAP_SIGMA = 300.0
LOGO_FIRST_GAP_SIGMA = 120.0
LOGO_FIRST_MAP_MAX_ERROR = 900.0
LOGO_FIRST_MATCH_MIN = 1.0
LOGO_FIRST_EXTRA_PENALTY = 0.6
LOGO_FIRST_MISSING_PENALTY = 0.8
# 前話終了と次話開始がほぼ同じ切り替え点にある場合（CMを挟まない形式）
# だけ、同じロゴを前話終了の根拠にも使う。
LOGO_FIRST_ADJACENT_GAP = 20.0
# 対応付け・境界探索に使うロゴの最低信頼度。
LOGO_FIRST_MIN_CONFIDENCE = LOGO_MIN_CONFIDENCE
# 推定境界とSnapperの最終位置がこの範囲なら「推定を採用」と記録する。
LOGO_FIRST_ADOPT_TOL = 5.0


def logo_scan_windows(job, before=LOGO_SCAN_BEFORE, after=LOGO_SCAN_AFTER,
                      *, skip_first=False):
    """ロゴを探す窓を作る。

    各話の開始境界（C_S）の前後だけを探索する。動画全体を走査しない。
    固定・除外・手動編集の境界は探索対象から外す。

    Args:
        skip_first: 先頭話の開始位置を探索しない。先頭は設定された
            先頭スキップがそのまま使われ、Snapperも動かさないため、
            読み込み後の自動検出ではデコードを節約する。

    Returns:
        [((row, col), (開始秒, 終了秒)), ...]
    """
    out = []
    if job is None:
        return out
    dur = float(getattr(job, "D", 0.0) or 0.0)
    for row in range(len(getattr(job, "checked", ()) or ())):
        if skip_first and row == 0:
            continue
        key = (row, COL_START)
        t = (getattr(job, "vals", None) or {}).get(key)
        if t is None:
            continue
        if boundary_is_locked(job, row, COL_START):
            continue
        if boundary_is_excluded(job, row, COL_START):
            continue
        if key in (getattr(job, "manual", None) or ()):
            continue
        lo = max(0.0, float(t) - float(before))
        hi = float(t) + float(after)
        if dur > 0.0:
            hi = min(hi, dur)
        if hi - lo < 0.5:
            continue
        out.append((key, (lo, hi)))
    return out


def run_logo_scan(job, detector=None, before=LOGO_SCAN_BEFORE,
                  after=LOGO_SCAN_AFTER, max_segments=LOGO_SCAN_MAX_SEGMENTS,
                  on_window=None, *, skip_first=False):
    """窓ごとにAT-Xロゴを検出して、{境界キー: [LogoSegment]} を返す。

    Args:
        job: 対象Job。
        detector: 使う検出器。Noneなら既定の LogoDetector を作る。
        on_window: 窓ごとに呼ばれる進捗コールバック。

    """
    src = getattr(job, "src", None)
    if job is None or not src:
        return {}
    from logo_detection import LogoDetector
    det = detector if detector is not None else LogoDetector()
    results = {}
    windows = logo_scan_windows(job, before, after, skip_first=skip_first)
    for i, (key, (lo, hi)) in enumerate(windows):
        if on_window is not None:
            on_window(i, len(windows), key)
        segs = det.search(src, [(lo, hi)], max_segments=max_segments)
        if segs:
            results[key] = segs
    return results


def apply_logo_scan(job, results, adjacent=True, tol=1.0):
    """ロゴ検出結果をスナップ候補へ反映する（境界位置は動かさない）。

    ロゴ区間の「終了位置」へ「AT-Xロゴ」の根拠を持つ候補を追加する。
    実測（アルネの事件簿）ではロゴの直後（ロゴ消失と同時）に約3.4秒の
    黒区間があり、開始境界はその黒の終わり、終了境界は黒の始まりに
    一致する。ロゴ区間の終了はこの黒区間の開始なので、Snapper側で
    直後の黒区間へ割り当てて実際の境界（黒の端）の根拠にする。
    既存の候補とは同じ位置なら根拠を統合する。固定・除外・手動編集の
    境界には反映しない。job.vals は変更しない。

    ロゴの根拠は SnapperProfile.logo_weight（既定 LOGO_WEIGHT）で採点に
    寄与する。confidence=1.0 でも EVIDENCE_MIN を単独では満たさないため、
    黒フレーム・無音などの既存証拠と組み合わさったときだけ後押しになる。
    ロゴが検出されなかった場合は従来と同じ候補評価になる。

    Returns:
        反映した境界キーの数。
    """
    if job is None or not results:
        return 0
    applied = 0
    for key, segs in (results or {}).items():
        row, col = key
        if boundary_is_locked(job, row, col):
            continue
        if boundary_is_excluded(job, row, col):
            continue
        if key in (getattr(job, "manual", None) or ()):
            continue
        extra = []
        for seg in segs or ():
            conf = float(getattr(seg, "confidence", 0.0))
            if conf <= 0.0:
                continue
            # ロゴの終了＝直後の黒区間の開始。Snapperが開始境界
            # （黒の終わり）・終了境界（黒の始まり）へ割り当てる。
            extra.append(BoundaryCandidate(pos=float(seg.end), logo=conf))
        if not extra:
            continue
        base = job.snap_candidates.get(key, ())
        job.snap_candidates[key] = merge_candidate_lists(base, extra, tol=tol)
        applied += 1
        if not adjacent:
            continue
        # 同じ切り替え点を表す直前の話の終了境界にも根拠を渡す。
        if col != COL_START:
            continue
        prev = (row - 1, COL_END)
        if prev not in (getattr(job, "vals", None) or {}):
            continue
        if boundary_is_locked(job, prev[0], prev[1]):
            continue
        if boundary_is_excluded(job, prev[0], prev[1]):
            continue
        if prev in (getattr(job, "manual", None) or ()):
            continue
        job.snap_candidates[prev] = merge_candidate_lists(
            job.snap_candidates.get(prev, ()), extra, tol=tol)
    return applied



def logo_junction_times(job):
    """開始境界ごとの予測時刻・現在値・保護状態を返す（ロゴ対応付け用）。"""
    vals = getattr(job, "vals", None) or {}
    expected = getattr(job, "expected", None) or {}
    manual = getattr(job, "manual", None) or set()
    out = []
    for row in range(int(getattr(job, "N", 0) or 0)):
        key = (row, COL_START)
        if key not in vals:
            continue
        try:
            current = float(vals[key])
            predicted = float(expected.get(key, current))
        except (TypeError, ValueError):
            continue
        if boundary_is_locked(job, row, COL_START):
            protected = "locked"
        elif boundary_is_excluded(job, row, COL_START):
            protected = "excluded"
        elif key in manual:
            protected = "manual"
        else:
            protected = ""
        out.append({"row": row, "key": key, "current": current,
                    "expected": predicted, "protected": protected,
                    "first": row == 0})
    return out


def _logo_lead_prior(junctions, segments):
    """ロゴ終了から開始境界までの初期推定値を決める。

    現在の境界値が既に補正済みなら、その中央値を優先する。予測が
    大きく外れている場合は既定値（2.5秒）を使う。
    """
    leads = []
    for seg in segments:
        if float(getattr(seg, "confidence", 0.0)) < LOGO_FIRST_MIN_CONFIDENCE:
            continue
        if not junctions:
            break
        best = min(
            junctions,
            key=lambda j: abs((float(seg.end) + LOGO_FIRST_LEAD_SECONDS)
                              - j["expected"]))
        lead = best["expected"] - float(seg.end)
        if 0.0 <= lead <= 8.0:
            leads.append(lead)
    source = "default"
    lead = LOGO_FIRST_LEAD_SECONDS
    if len(leads) >= 3:
        median = _median(leads)
        if median is not None:
            lead = float(median)
            source = "observed"
    lead = min(max(lead, LOGO_FIRST_LEAD_MIN), LOGO_FIRST_LEAD_MAX)
    return lead, source, leads


def _logo_match_score(strong, junctions, i, j, lead):
    """出現iと開始境界jの対応スコア。Noneなら対応不可。"""
    seg = strong[i]
    junction = junctions[j]
    error = (float(seg.end) + lead) - junction["expected"]
    if abs(error) > LOGO_FIRST_MAP_MAX_ERROR:
        return None
    time_score = math.exp(-0.5 * (error / LOGO_FIRST_MAP_SIGMA) ** 2)
    gap_score = 0.0
    if i > 0 and j > 0:
        obs_gap = float(seg.end) - float(strong[i - 1].end)
        exp_gap = (junction["expected"]
                   - junctions[j - 1]["expected"])
        if obs_gap > 0.0 and exp_gap > 0.0:
            gap_score = math.exp(
                -0.5 * ((obs_gap - exp_gap) / LOGO_FIRST_GAP_SIGMA) ** 2)
    score = (2.0 * time_score
             + 0.5 * float(getattr(seg, "confidence", 0.0))
             + 0.4 * gap_score)
    if score < LOGO_FIRST_MATCH_MIN:
        return None
    return score


def _logo_sequence_pairs(job, strong, junctions, lead):
    """ロゴ列そのものが話の並びを表している場合の順序対応を返す。

    初回長尺（例: 第1話だけ1時間SP）のように予測周期から大きく外れる
    構成では、予測位置との差で評価するDPが正しいロゴを余分・欠落に
    してしまう。一方、強いロゴの数が話数か話数-1（第1話ロゴなし）で、
    先頭ロゴが先頭境界の近くにあり、間隔が話として妥当な範囲に収まり、
    末尾も動画長と整合するなら、ロゴ列の順序そのものが最も素直な
    対応付けになる。条件を満たさなければ None（従来DPを使う）。
    """
    n = len(junctions)
    m = len(strong)
    if n < 3 or m not in (n, n - 1):
        return None
    offset = n - m  # ロゴなしの先頭話の数（0か1）
    first_est = float(strong[0].end) + lead
    if abs(first_est - junctions[offset]["expected"]) > 180.0:
        return None
    gaps = [float(strong[i].end) - float(strong[i - 1].end)
            for i in range(1, m)]
    if not gaps:
        return None
    median_gap = _median(gaps)
    if not median_gap or median_gap < 240.0:
        return None
    if any(gap < 0.45 * median_gap or gap > 2.2 * median_gap
           for gap in gaps):
        return None
    duration = float(getattr(job, "D", 0.0) or 0.0)
    if duration > 0.0:
        tail = duration - (float(strong[-1].end) + lead)
        if not 0.5 * median_gap <= tail <= 1.8 * median_gap:
            return None
    return [(i, i + offset, 2.0) for i in range(m)]


def map_logo_occurrences(job, segments, *, scan_range=None,
                         lead_prior=None) -> dict:
    """動画全体で見つけたロゴ出現を、エピソードの開始境界へ対応付ける。

    出現の順序を保つ動的計画法（対応・余分・欠落の3択）で、検出数を
    エピソード数に無理やり合わせずに対応付ける。対応した出現だけを
    境界候補・検索中心に使い、余分な出現・見つからない境界は診断に残す。

    Returns:
        {
          "assigned": {(行, 列): [LogoSegment]},
          "hypotheses": {(行, 列): dict},
          "occurrences": [dict],
          "missing_keys": [(行, 列)],
          "lead_prior": float, "lead_source": str, "observed_leads": [...],
          "assigned_count": int, "extra_count": int, "weak_count": int,
        }
    """
    segments = sorted(list(segments or ()),
                      key=lambda s: float(getattr(s, "start", 0.0)))
    junctions = logo_junction_times(job)
    if scan_range is not None:
        lo, hi = float(scan_range[0]), float(scan_range[1])
        junctions = [j for j in junctions
                     if lo - 1e-6 <= j["expected"] <= hi + 1e-6]
    if lead_prior is None:
        lead, lead_source, observed_leads = _logo_lead_prior(
            junctions, segments)
    else:
        lead = min(max(float(lead_prior), LOGO_FIRST_LEAD_MIN),
                   LOGO_FIRST_LEAD_MAX)
        lead_source = "given"
        observed_leads = []

    def conf_of(seg):
        return float(getattr(seg, "confidence", 0.0))

    strong = [s for s in segments if conf_of(s) >= LOGO_FIRST_MIN_CONFIDENCE]
    weak = [s for s in segments if conf_of(s) < LOGO_FIRST_MIN_CONFIDENCE]
    m, n = len(strong), len(junctions)

    NEG = float("-inf")
    dp = [[NEG] * (n + 1) for _ in range(m + 1)]
    choice = [[0] * (n + 1) for _ in range(m + 1)]  # 0=extra,1=missing,2=match
    dp[0][0] = 0.0
    for i in range(1, m + 1):
        dp[i][0] = dp[i - 1][0] - LOGO_FIRST_EXTRA_PENALTY
        choice[i][0] = 0
    for j in range(1, n + 1):
        dp[0][j] = dp[0][j - 1] - LOGO_FIRST_MISSING_PENALTY
        choice[0][j] = 1
    for i in range(1, m + 1):
        for j in range(1, n + 1):
            best = dp[i - 1][j] - LOGO_FIRST_EXTRA_PENALTY
            pick = 0
            missing = dp[i][j - 1] - LOGO_FIRST_MISSING_PENALTY
            if missing > best:
                best, pick = missing, 1
            score = _logo_match_score(strong, junctions, i - 1, j - 1, lead)
            if score is not None and dp[i - 1][j - 1] + score > best:
                best = dp[i - 1][j - 1] + score
                pick = 2
            dp[i][j] = best
            choice[i][j] = pick

    pairs = []
    i, j = m, n
    while i > 0 or j > 0:
        pick = choice[i][j]
        if pick == 2 and i > 0 and j > 0:
            score = _logo_match_score(
                strong, junctions, i - 1, j - 1, lead)
            pairs.append((i - 1, j - 1, float(score or 0.0)))
            i -= 1
            j -= 1
        elif pick == 1 and j > 0:
            j -= 1
        elif i > 0:
            i -= 1
        else:
            j -= 1
    pairs.reverse()

    # DPがロゴを取りこぼしているのに、ロゴ列の順序・間隔・末尾が
    # 話の並びとして整合する場合は、そちらを採用する（初回長尺など
    # 予測周期から大きく外れる構成への対応）。
    sequence_adopted = False
    if scan_range is None and len(pairs) < m:
        sequence = _logo_sequence_pairs(job, strong, junctions, lead)
        if sequence is not None:
            LOGO_LOG.info(
                "logo sequence layout adopted: job=%s logos=%d episodes=%d",
                getattr(job, "title", ""), m, n)
            pairs = sequence
            sequence_adopted = True

    vals = getattr(job, "vals", None) or {}
    expected = getattr(job, "expected", None) or {}
    assigned = {}
    hypotheses = {}
    occurrence_records = []
    matched_strong = set()
    matched_junctions = set()

    def add_assigned(key, seg):
        assigned.setdefault(key, []).append(seg)

    def add_hypothesis(key, position, seg, kind, junction):
        try:
            existing = float(vals.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            existing = 0.0
        hypotheses[key] = {
            "position": float(position),
            "kind": kind,
            "row": int(key[0]), "col": int(key[1]),
            "existing": existing,
            "delta": float(position) - existing,
            "logo_start": float(seg.start),
            "logo_end": float(seg.end),
            "peak_time": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "occurrence": len(occurrence_records),  # filled later
            "lead_prior": float(lead),
        }

    for i, j, score in pairs:
        seg = strong[i]
        junction = junctions[j]
        matched_strong.add(i)
        matched_junctions.add(j)
        est_start = float(seg.end) + lead
        existing = junction["current"]
        delta = est_start - existing
        status = ("first" if junction["first"] else
                  "protected" if junction["protected"] else "assigned")
        record = {
            "index": -1,
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": int(junction["row"]),
            "episode": (job.episode_label(junction["row"])
                        if hasattr(job, "episode_label") else
                        f"E{junction['row'] + 1:02d}"),
            "key": [int(junction["key"][0]), int(junction["key"][1])],
            "status": status,
            "protected": junction["protected"],
            "estimated_start": est_start,
            "estimated_end": float(seg.end),
            "existing_start": existing,
            "delta": delta,
            "time_error": est_start - junction["expected"],
            "match_score": float(score),
            "reason": ("先頭話の開始は設定値のため位置を変更しない"
                       if status == "first" else
                       "固定・除外・手動の境界のため位置を変更しない"
                       if status == "protected" else
                       "開始境界の直前のロゴ"),
        }
        # 前話終了と次話開始がほぼ同じ切り替え点にある形式だけ、
        # 同じロゴを前話終了の根拠にも使う。CMを挟む形式では使わない。
        prev_key = (junction["row"] - 1, COL_END)
        if junction["row"] > 0 and prev_key in vals:
            try:
                prev_current = float(vals[prev_key])
                prev_pred = float(expected.get(prev_key, prev_current))
            except (TypeError, ValueError):
                prev_current = None
            if prev_current is not None:
                gap = junction["expected"] - prev_pred
                if 0.0 <= gap <= LOGO_FIRST_ADJACENT_GAP:
                    prev_protected = ""
                    if boundary_is_locked(job, prev_key[0], prev_key[1]):
                        prev_protected = "locked"
                    elif boundary_is_excluded(job, prev_key[0], prev_key[1]):
                        prev_protected = "excluded"
                    elif prev_key in (getattr(job, "manual", None) or ()):
                        prev_protected = "manual"
                    record["previous_key"] = [int(prev_key[0]),
                                              int(prev_key[1])]
                    record["previous_gap"] = gap
                    record["previous_estimated"] = float(seg.end)
                    record["previous_existing"] = prev_current
                    record["previous_status"] = (
                        "protected" if prev_protected else "assigned")
                    if not prev_protected:
                        add_assigned(prev_key, seg)
                        add_hypothesis(prev_key, float(seg.end), seg,
                                       "prev_end", junction)
                    record["previous_protected"] = prev_protected
        record["index"] = len(occurrence_records)
        occurrence_records.append(record)
        if status == "assigned":
            add_assigned(junction["key"], seg)
            add_hypothesis(junction["key"], est_start, seg,
                           "start", junction)
        elif status in ("first", "protected"):
            # 対応は記録するが、候補・検索中心には使わない。
            pass

    sequence_long_rows = []
    # 終了の探索中心と長尺判定は、ロゴ列採用時だけでなく対応付けが
    # ほぼ全話に付いた場合も作る。再補正でDPが全て対応付けると
    # ロゴ列採用にならず、長尺話の終了が通常話の位置に残るため。
    if sequence_adopted or (pairs and len(pairs) >= max(3, n - 1)):
        # ロゴ間隔が中央値の1.6倍以上ある先頭・最終話は長尺と判定
        # できる（初回1時間SPなど）。外部データベースに頼らず、実測
        # したロゴ列そのものが根拠になる。中段話は対象にしない。
        gaps = [float(strong[i].end) - float(strong[i - 1].end)
                for i in range(1, m)]
        median_gap = _median(gaps) if gaps else None
        if median_gap:
            offset = n - m
            if gaps and gaps[0] >= 1.6 * median_gap and offset == 0:
                sequence_long_rows.append(junctions[0]["row"])
            duration = float(getattr(job, "D", 0.0) or 0.0)
            tail = duration - (float(strong[-1].end) + lead)
            if duration > 0.0 and tail >= 1.6 * median_gap:
                sequence_long_rows.append(junctions[-1]["row"])
        # 開始だけロゴ列に合わせても、終了の探索中心が均一周期の
        # 予測のままだと終了境界が大きくずれ、順序制約で開始まで
        # 引きずられる。ロゴ列から得た開始位置に本編の長さ（長尺は
        # 2倍）を足した位置を、終了境界の探索中心として渡す。
        long_flags = getattr(job, "long", None) or ()
        lengths = []
        for junction in junctions:
            row = junction["row"]
            if row < len(long_flags) and long_flags[row]:
                continue
            try:
                length = (float(expected.get((row, COL_END), 0.0))
                          - float(expected.get((row, COL_START), 0.0)))
            except (TypeError, ValueError):
                continue
            if length > 0.0:
                lengths.append(length)
        if not lengths:
            # 予測が消去済みの再補正では現在値の長さから推定する。
            # ロゴ間隔を大きく超える値は境界ミスとして除く。
            for junction in junctions:
                row = junction["row"]
                if row < len(long_flags) and long_flags[row]:
                    continue
                try:
                    length = (float(vals.get((row, COL_END), 0.0))
                              - float(vals.get((row, COL_START), 0.0)))
                except (TypeError, ValueError):
                    continue
                if 300.0 < length and (
                        not median_gap or length < 1.4 * median_gap):
                    lengths.append(length)
        episode_len = _median(lengths) if lengths else None
        if episode_len:
            starts = {}
            seg_by_row = {}
            for i, j, _score in pairs:
                row = junctions[j]["row"]
                starts[row] = float(strong[i].end) + lead
                seg_by_row[row] = strong[i]
            manual_keys = getattr(job, "manual", None) or ()
            for junction in junctions:
                row = junction["row"]
                start = starts.get(row, junction["expected"])
                factor = (2.0 if row in sequence_long_rows
                          or (row < len(long_flags) and long_flags[row])
                          else 1.0)
                end_est = start + episode_len * factor
                next_start = starts.get(row + 1)
                if next_start is not None:
                    end_est = min(end_est, next_start - 30.0)
                duration = float(getattr(job, "D", 0.0) or 0.0)
                if duration > 0.0:
                    end_est = min(end_est, duration)
                key = (row, COL_END)
                if (key in hypotheses or key in manual_keys
                        or boundary_is_locked(job, row, COL_END)
                        or boundary_is_excluded(job, row, COL_END)):
                    continue
                seg = seg_by_row.get(row) or strong[0]
                add_hypothesis(key, end_est, seg, "sequence_end", junction)

    # 強いが対応しなかった出現（余分なロゴ）。
    for i, seg in enumerate(strong):
        if i in matched_strong:
            continue
        record = {
            "index": len(occurrence_records),
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": None, "episode": None, "key": None,
            "status": "extra", "protected": "",
            "estimated_start": float(seg.end) + lead,
            "estimated_end": float(seg.end),
            "existing_start": None, "delta": None, "time_error": None,
            "match_score": None,
            "reason": "対応する開始境界がない（余分なロゴ）",
        }
        occurrence_records.append(record)
    # 弱い出現（対応付けには使わない）。
    for seg in weak:
        occurrence_records.append({
            "index": len(occurrence_records),
            "start": float(seg.start), "end": float(seg.end),
            "peak": float(getattr(seg.peak, "time", seg.end)),
            "similarity": float(getattr(seg, "similarity", 0.0)),
            "confidence": float(getattr(seg, "confidence", 0.0)),
            "frames": int(getattr(seg, "frames", 0)),
            "row": None, "episode": None, "key": None,
            "status": "weak", "protected": "",
            "estimated_start": float(seg.end) + lead,
            "estimated_end": float(seg.end),
            "existing_start": None, "delta": None, "time_error": None,
            "match_score": None,
            "reason": f"信頼度が低い（{conf_of(seg):.2f}）",
        })
    occurrence_records.sort(key=lambda o: (o["start"], o["status"]))
    for idx, record in enumerate(occurrence_records):
        record["index"] = idx
    # 対応付けの仮番号を、出現レコードの最終indexへ合わせる。
    by_start = {(round(o["start"], 3), round(o["end"], 3)): o["index"]
                for o in occurrence_records}
    for hyp in hypotheses.values():
        hyp["occurrence"] = by_start.get(
            (round(hyp["logo_start"], 3), round(hyp["logo_end"], 3)),
            hyp.get("occurrence"))

    missing_keys = [junctions[j]["key"] for j in range(n)
                    if j not in matched_junctions]
    return {
        "assigned": assigned,
        "hypotheses": hypotheses,
        "occurrences": occurrence_records,
        "missing_keys": missing_keys,
        "lead_prior": float(lead),
        "lead_source": lead_source,
        "observed_leads": [float(x) for x in observed_leads],
        "assigned_count": sum(1 for o in occurrence_records
                              if o["status"] == "assigned"),
        "matched_count": len(pairs),
        "extra_count": sum(1 for o in occurrence_records
                           if o["status"] == "extra"),
        "weak_count": len(weak),
        "sequence_long_rows": sequence_long_rows,
    }


def run_logo_full_scan(job, detector=None, scan_range=None, on_progress=None,
                       *, read_cache=True, write_cache=True, cache=None,
                       **scan_kwargs) -> dict:
    """動画全体（または指定範囲）を低負荷で走査し、境界対応まで行う。

    境界値は変更しない。検出した出現を開始境界へ対応付け、対応した
    出現だけを ``assigned`` と ``hypotheses`` に返す。Snapperは
    hypotheses を探索の中心に使い、黒・無音・音声変化で最終位置を決める。
    """
    empty = {"assigned": {}, "hypotheses": {}, "occurrences": [],
             "missing_keys": [], "lead_prior": LOGO_FIRST_LEAD_SECONDS,
             "lead_source": "default", "observed_leads": [],
             "assigned_count": 0, "matched_count": 0,
             "extra_count": 0, "weak_count": 0,
             "segments": [], "stats": {}, "range": None,
             "cache": {"hit": False, "key": None, "path": None}}
    if job is None or not getattr(job, "src", None):
        return empty
    src = job.src
    dur = float(getattr(job, "D", 0.0) or 0.0)
    if scan_range is None:
        scan_range = getattr(job, "scan_range", None)
    if scan_range is not None:
        rng = normalize_scan_range(scan_range, dur)
        if rng is None:
            return empty
        lo, hi = rng
    else:
        lo, hi = 0.0, max(0.0, dur)
    if hi - lo < 0.5:
        return empty
    from logo_detection import LogoDetector
    det = detector if detector is not None else LogoDetector()

    def progress(fraction, phase, hits):
        if on_progress is not None:
            on_progress(float(fraction), str(phase), int(hits))

    from logo_cache import LogoScanCache, scan_params_fingerprint
    cache = cache if cache is not None else LogoScanCache()
    fingerprint = scan_params_fingerprint(det, scan_kwargs)
    cache_info = {"hit": False, "key": None, "path": None}

    cached = cache.load(src, lo, hi, fingerprint) if read_cache else None
    if cached is not None:
        segments = cached.segments
        stats = dict(cached.stats)
        stats["cached_scan_seconds"] = float(
            stats.get("scan_seconds", 0.0) or 0.0)
        stats["cached_refine_seconds"] = float(
            stats.get("refine_seconds", 0.0) or 0.0)
        stats["scan_seconds"] = 0.0
        stats["refine_seconds"] = 0.0
        stats["cache_hit"] = True
        cache_info = {"hit": True, "key": cached.key,
                      "path": str(cached.cache_path)}
        progress(1.0, "cache", len(segments))
        LOGO_LOG.info("logo full scan cache hit: job=%s segments=%d",
                      getattr(job, "title", ""), len(segments))
    else:
        segments = det.search_full(src, lo, hi, on_progress=progress,
                                   **scan_kwargs)
        stats = dict(getattr(det, "stats", {}) or {})
        stats["cache_hit"] = False
        if write_cache:
            stored = cache.store(src, lo, hi, fingerprint, segments, stats)
            cache_info["path"] = str(stored) if stored else None
            if stored:
                LOGO_LOG.info("logo full scan cached: job=%s path=%s",
                              getattr(job, "title", ""), stored)

    mapped = map_logo_occurrences(job, segments, scan_range=(lo, hi))
    mapped["segments"] = list(segments)
    mapped["stats"] = stats
    mapped["range"] = (float(lo), float(hi))
    mapped["cache"] = cache_info
    return mapped


CHUNK, OVERLAP = 60.0, 8.0              # 映像(粗い検索)の区切り秒 / 重ね秒
FWD = 5400.0                            # 先送り検索の最大秒(1話だけ長い話に対応)
ACH, AOV = 300.0, 30.0                  # 音声の区切り秒 / 重ね秒
SIL_RE_S = re.compile(r"silence_start: (-?[\d.]+)")
SIL_RE_E = re.compile(r"silence_end: ([\d.]+)")


@dataclass(frozen=True)
class SnapperProfile:
    """Snapperの境界検出条件を1インスタンス分にまとめたプロファイル。

    Phase 0では既定値を従来のモジュール定数・メソッド内リテラルと完全に
    一致させ、検出アルゴリズム・探索順序・採用条件を一切変えない。
    Job.snap_profile に別のプロファイルを設定すると、そのJobの補正だけ
    異なる条件で実行できる（未設定なら従来どおり既定値）。
    """

    # --- 探索範囲・境界間隔 ---
    windows: tuple[float, ...] = WINDOWS
    fwd: float = FWD
    min_gap: float = MIN_GAP
    min_end_len: float = MIN_END_LEN

    # --- ffmpegの検出器・チャンク ---
    blackdetect: str = "blackdetect=d=0.2:pix_th=0.10"
    silencedetect: str = "silencedetect=n=-50dB:d=1.5"
    scdet: str = "scdet=threshold=10"
    video_chunk: float = CHUNK
    video_overlap: float = OVERLAP
    audio_chunk: float = ACH
    audio_overlap: float = AOV
    coarse_merge_tol: float = 1.0
    silence_merge_tol: float = 0.3

    # --- 候補位置の精密化 ---
    fine_scan_radius: float = 4.0
    black_start_tol: float = 2.0
    black_end_tol: float = 1.0
    refine_top: int = 3
    refine_existing_silence_min: float = 0.3
    refine_existing_black_max: float = 0.1

    # --- 候補生成 ---
    candidate_merge_tol: float = 0.4
    existing_match_tol: float = 0.25
    start_silence_min: float = 1.4
    start_silence_max: float = 6.5
    end_silence_min: float = 2.5
    last_end_window: float = 120.0
    dedup_tol: float = 0.3

    # --- スコアの重み ---
    prior_sigma: float = PRIOR_SIGMA
    prior_weight: float = PRIOR_WEIGHT
    length_prior_weight: float = LENGTH_PRIOR_WEIGHT
    length_prior_min_sigma: float = 45.0
    length_prior_sigma_ratio: float = 0.15
    length_prior_max_sigma: float = 600.0
    black_weight: float = BLACK_WEIGHT
    silence_weight: float = SILENCE_WEIGHT
    audio_change_weight: float = AUDIO_CHANGE_WEIGHT
    scene_change_weight: float = SCENE_CHANGE_WEIGHT
    # AT-Xロゴ検出の加点。既定値でも、confidence=1.0 のロゴ単独では
    # EVIDENCE_MIN を満たさない（既存証拠との組み合わせ専用）。
    logo_weight: float = LOGO_WEIGHT
    # 開始サムネイルでロゴを確認できたときの、既存境界への支持加点。
    # 新しい候補位置は作らず、現在の境界候補だけに加える。
    thumb_logo_weight: float = THUMB_LOGO_SUPPORT_WEIGHT
    # 採点に使うロゴ候補の最低信頼度。弱い候補は候補一覧には残すが、
    # 境界の採否には寄与させない。
    logo_min_confidence: float = LOGO_MIN_CONFIDENCE
    # ロゴ終了位置と直後の黒区間開始の対応を許すずれ(秒)。実測では
    # ロゴ終了 1500.85 / 黒開始 1500.90（差0.05秒）。
    logo_black_anchor_tol: float = 1.0
    # 直後にロゴがある黒区間は、prev_end との間隔フィルタで除外されて
    # いても境目として復活させる。False にすると、ロゴは既存候補への
    # 加点だけに使われ、候補の復活は行わない。
    logo_confirm_filtered_black: bool = True
    existing_bonus: float = EXISTING_BONUS
    manual_bonus: float = MANUAL_BONUS
    duration_weight: float = DURATION_WEIGHT

    # --- 黒フレームの証拠カーブ ---
    black_align_tol: float = 1.25
    black_short_dur: float = 0.2
    black_ramp_dur: float = 1.5
    black_ideal_max: float = 3.5
    black_long_floor: float = 0.35
    black_long_scale: float = 20.0

    # --- 無音の証拠カーブ ---
    silence_align_tol: float = 1.5
    silence_start_ideal_min: float = 1.7
    silence_start_ideal_max: float = 4.0
    silence_start_weak_min: float = 1.4
    silence_start_weak_max: float = 6.5
    silence_start_weak_q: float = 0.6
    silence_start_off_q: float = 0.25
    silence_end_strong: float = 4.0
    silence_end_weak: float = 2.5
    silence_end_base_q: float = 0.6
    silence_end_scale: float = 10.0
    silence_end_weak_q: float = 0.35
    silence_end_off_q: float = 0.15

    # --- 音声変化・場面転換の証拠 ---
    audio_change_scale: float = 12.0
    scene_align_tol: float = 1.5
    scene_search_radius: float = 15.0
    scene_min_span: float = 0.5
    scene_boundary_tol: float = 0.5

    # --- 音声レベルの補助解析 ---
    astats_filter: str = "astats=metadata=1:reset=1:length=0.5"
    audio_radius: float = 2.5
    audio_min_span: float = 1.0
    audio_mid_margin: float = 0.2

    # --- 採否の閾値・ガード ---
    evidence_min: float = EVIDENCE_MIN
    move_evidence_min: float = MOVE_EVIDENCE_MIN
    strong_evidence_min: float = STRONG_EVIDENCE_MIN
    manual_override_evidence: float = MANUAL_OVERRIDE_EVIDENCE
    switch_margin: float = SWITCH_MARGIN
    over_existing_margin: float = 35.0
    max_weak_shift: float = MAX_WEAK_SHIFT
    tie_break_margin: float = 15.0
    scene_refine_top: int = 3
    scene_refine_black_max: float = 0.5
    audio_refine_top: int = 2
    audio_refine_silence_max: float = 0.5

    # --- 先送り検索 ---
    forward_start_silence_min: float = 1.7
    forward_start_silence_max: float = 4.0
    forward_start_checks: int = 6
    forward_end_silence_min: float = 4.0
    forward_end_guard: float = 300.0

    # --- 補正結果の記録（検出そのものには影響しない） ---
    jump_threshold: float = 20.0
    correction_threshold: float = 0.5

    # --- 局所再検証（Phase 2） ---
    # collect_all_windows=True のときだけ候補収集モードで動く。通常の
    # 補正経路（find/find_near）はこの値を見ないため、既定値のまま
    # 検出結果は変わらない。
    collect_all_windows: bool = False
    # 近傍候補を集める窓。通常の windows に追加して使う。早期returnせず
    # すべての窓を比較するため、通常より広めに取る。
    reverify_windows: tuple[float, ...] = (900.0,)
    # 近傍窓より先（1話分程度）を先送り探索で収集する上限(秒)。
    reverify_forward_span: float = 1800.0
    # 局所収集で位置を精密化する候補数（通常は3件）。
    reverify_refine_top: int = 8
    # 局所収集で保持する候補数の上限（現在位置は必ず含める）。
    reverify_max_candidates: int = 12
    # 局所収集で音声レベルを追加評価する候補数。
    reverify_audio_top: int = 3
    # 場面転換を追加評価する範囲（予測位置の前後秒）。
    reverify_scene_radius: float = 90.0

    def evidence(self, cand):
        """候補の根拠点をプロファイルの重みで計算する。"""
        return (cand.black * self.black_weight
                + cand.silence * self.silence_weight
                + cand.audio * self.audio_change_weight
                + cand.scene * self.scene_change_weight
                + getattr(cand, "logo", 0.0) * self.logo_weight
                + getattr(cand, "thumb", 0.0) * self.thumb_logo_weight)


def make_reverify_profile(base=None):
    """局所再検証（候補収集モード）用のプロファイルを作る。

    元のプロファイル（Job専用設定または既定値）の検出器・重み・採否
    閾値はそのまま引き継ぎ、探索範囲と候補保持数だけを広げる。既定の
    プロファイルを使う通常補正の結果には影響しない。
    """
    prof = base if isinstance(base, SnapperProfile) else SnapperProfile()
    windows = tuple(sorted(set(prof.windows) | set(prof.reverify_windows)))
    return replace(
        prof,
        windows=windows,
        refine_top=max(prof.refine_top, prof.reverify_refine_top),
        collect_all_windows=True,
    )


# ---------------------------------------------------------------------------
# 候補スコアの純粋関数（通常補正と局所再検証で同じ基準を使う）
# ---------------------------------------------------------------------------


def candidate_prior(pos, exp, profile):
    """予測位置への近さ (0..1)。"""
    return math.exp(-0.5 * (abs(pos - exp)
                            / max(profile.prior_sigma, 1e-6)) ** 2)


def candidate_length_prior(pos, exp, prev_end, profile):
    """予測した「間隔」または「話の長さ」からの外れ具合 (0..1)。

    固定の24分ではなく、その時点の予測位置から導いた値を基準にする。
    """
    if prev_end is None:
        return 0.0
    expected = exp - prev_end
    actual = pos - prev_end
    if expected <= 1.0 or actual <= 0.0:
        return 0.0
    sigma = max(profile.length_prior_min_sigma,
                min(abs(expected) * profile.length_prior_sigma_ratio,
                    profile.length_prior_max_sigma))
    return math.exp(-0.5 * ((actual - expected) / sigma) ** 2)


def score_boundary_candidate(cand, exp, col, prev_end, profile):
    """1候補のスコア。予測近さ・長さ事前分布・既存/手動/終端ボーナス。"""
    score = profile.evidence(cand)
    score += profile.prior_weight * candidate_prior(cand.pos, exp, profile)
    score += profile.length_prior_weight * candidate_length_prior(
        cand.pos, exp, prev_end, profile)
    if cand.existing:
        score += profile.existing_bonus
    if cand.manual:
        score += profile.manual_bonus
    if cand.duration:
        score += profile.duration_weight
    return score


@dataclass
class CandidateDiagnostic:
    """1つの候補について記録する診断情報（UIには表示しない）。"""

    pos: float
    black: float = 0.0
    silence: float = 0.0
    audio: float = 0.0
    scene: float = 0.0
    logo: float = 0.0
    evidence: float = 0.0
    score: float = 0.0
    existing: bool = False
    manual: bool = False
    duration: bool = False
    chosen: bool = False
    reason: str = ""


@dataclass
class SearchAttempt:
    """1回の探索（近傍の1窓・全フレーム確認・先送り検索）の記録。"""

    phase: str                         # "near" / "fine" / "forward"
    lo: float
    hi: float
    window: float | None = None
    result: float | None = None
    reason: str = ""
    near_evidence: bool = False
    candidates: list[CandidateDiagnostic] = field(default_factory=list)
    exclusions: list[dict] = field(default_factory=list)
    details: dict = field(default_factory=dict)


@dataclass
class BoundaryDecision:
    """1境界についての診断情報。

    Snapper.decisions に解析順で追加し、完了時に Job.snap_report へ
    保存する。通常のUI・検出結果には影響しない。
    """

    row: int
    col: int
    exp: float
    existing: float | None
    prev_end: float | None
    chosen: float | None
    source: str
    reason: str
    searches: list[SearchAttempt] = field(default_factory=list)
    candidates: list[CandidateDiagnostic] = field(default_factory=list)
    prev_end_exclusions: list[dict] = field(default_factory=list)
    manual: bool = False
    locked: bool = False
    # 自動検出の対象外として解析しなかった境界（現在値を維持）。
    excluded: bool = False
    # ロゴ主軸探索で使った検索中心（推定境界）と、現在値との差。
    # 候補が無い・ロゴ未対応の境界ではNone。
    logo_expected: float | None = None
    logo_delta: float | None = None


# ---------------------------------------------------------------------------
# Phase 1: 異常エピソードの検出（報告のみ）
# ---------------------------------------------------------------------------
# 判定は固定の24分ではなく、設定された本編長 e・周期 p・実測値を組み合わせる。
# しきい値は「異常と断定する」ためではなく「要確認として報告する」ために使う。
# この節のコードは job.vals / job.long / job.manual / job.locked を書き換えない。
ANOMALY_LEN_MIN_DEV = 120.0        # 話長のずれを要確認とする最低秒数
ANOMALY_LEN_DEV_RATIO = 0.20       # 話長のずれ / 本編長 e
ANOMALY_GAP_MIN_DEV = 120.0        # 間隔のずれを要確認とする最低秒数
ANOMALY_GAP_DEV_RATIO = 0.35       # 間隔のずれ / 基準間隔
ANOMALY_MARGIN_STRONG = 5.0        # 候補スコア差がこれ以下なら判断困難
ANOMALY_MARGIN_WEAK = 15.0         # 候補スコア差がこれ未満なら注意
ANOMALY_MARGIN_POSITION = 10.0     # スコア差を比べる候補同士の最低距離(秒)
ANOMALY_LONG_RATIO = 1.5           # 長尺判定と同じ境界（on_snapped）
ANOMALY_EXTREME_RATIO = 2.5        # 第1話/最終話で単独でも要確認にする長さ
ANOMALY_TAIL_RATIO = 0.75          # 末尾の未使用区間 / 周期
ANOMALY_PREV_END_SPAN_RATIO = 0.05
ANOMALY_PREV_END_MIN_SPAN = 60.0


def auto_long_allowed(row, n):
    """自動で長尺と判定してよい話か。

    アニメで長尺になるのは第1話（初回拡大）と最終話（最終回拡大）
    だけで、中段話（12話構成なら2〜11話）が長尺になることはない。
    中段話の実測が長く見えたら、長尺ではなく境界（終了／次話開始）
    のずれとして扱う。ユーザーが手動で付けた長尺は対象外で、
    ここでは自動判定の可否だけを決める。
    """
    return 0 <= row < n and (row == 0 or row == n - 1)


# 要約で優先して表示する理由（上ほど重要）。
_ANOMALY_REASON_PRIORITY = (
    "bounds_missing",
    "boundary_undetected",
    "long_boundary_shift_suspect",
    "gap_overlap",
    "long_missed_suspect",
    "long_flag_length_mismatch",
    "long_user_off_conflict",
    "length_deviation",
    "length_neighbor_deviation",
    "gap_deviation",
    "start_without_black",
    "weak_boundary_evidence",
    "ambiguous_candidates",
    "prev_end_excluded",
    "low_candidate_score",
    "first_start_shift",
    "first_episode_length_variation",
    "last_episode_length_variation",
    "long_evidence_weak",
)


def _median(values):
    """有限な数値だけから中央値を求める（空ならNone）。"""
    nums = sorted(float(v) for v in values if math.isfinite(float(v)))
    n = len(nums)
    if not n:
        return None
    mid = n // 2
    if n % 2:
        return nums[mid]
    return (nums[mid - 1] + nums[mid]) / 2.0


def _fmt_span(sec):
    """秒数を「8分20秒」のような短い表記にする（絶対値）。"""
    total = round(abs(float(sec)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}時間{m}分" if m else f"{h}時間"
    if m:
        return f"{m}分{s}秒" if s else f"{m}分"
    return f"{s}秒"


@dataclass(frozen=True)
class BoundaryAssessment:
    """1境界の評価結果（報告専用。Snapperの判断は変更しない）。"""

    row: int
    col: int
    present: bool
    position: float | None          # 現在の画面上の値
    detected: float | None          # 検出結果（未検出ならNone）
    source: str
    reason: str
    evidence: float = 0.0
    black: float = 0.0
    silence: float = 0.0
    audio: float = 0.0
    scene: float = 0.0
    score: float = 0.0
    margin: float | None = None     # 採用候補と次点候補のスコア差
    competitor_evidence: float = 0.0
    candidate_count: int = 0
    confidence: float = 0.0
    manual: bool = False
    locked: bool = False
    excluded: bool = False
    undetected: bool = False
    weak: bool = False
    prev_end_exclusions: tuple = ()
    suspicious_prev_end: dict | None = None


@dataclass(frozen=True)
class EpisodeAssessment:
    """1話分の異常判定結果（報告専用）。"""

    row: int
    label: str
    start: float | None
    end: float | None
    length: float | None
    nominal_length: float
    gap_before: float | None
    nominal_gap: float | None
    verdict: str                       # "normal" / "review"
    reasons: tuple[str, ...]           # 機械可読な理由コード
    notes: tuple[str, ...]             # 人間向けの判定理由
    confidence: float                  # 判定の確信度 0..1
    anomaly_score: float               # 異常とみなす根拠の合成スコア
    long_flag: bool
    long_source: str                   # "auto" / "user"
    start_boundary: BoundaryAssessment | None = None
    end_boundary: BoundaryAssessment | None = None
    neighbor_lengths: tuple[float, ...] = ()

    def has(self, code):
        return code in self.reasons

    def reason_note(self, code):
        try:
            return self.notes[self.reasons.index(code)]
        except ValueError:
            return ""

    def primary_reason(self):
        for code in _ANOMALY_REASON_PRIORITY:
            if code in self.reasons:
                return self.reason_note(code)
        return self.notes[0] if self.notes else ""


@dataclass(frozen=True)
class AnomalyReport:
    """Phase 1の異常判定レポート。境界・長尺を変更しない。"""

    episodes: tuple[EpisodeAssessment, ...] = ()
    global_issues: tuple[str, ...] = ()
    global_notes: tuple[str, ...] = ()
    e: float = 0.0
    p: float = 0.0
    skip: float = 0.0
    evaluated_boundaries: int = 0
    review_count: int = 0

    def reviews(self):
        return tuple(ep for ep in self.episodes if ep.verdict == "review")

    def summary_text(self, max_items=3):
        if self.review_count:
            parts = [
                f"{ep.label}（{ep.primary_reason() or '要確認'}）"
                for ep in self.reviews()[:max_items]
            ]
            text = "要確認: " + "、".join(parts)
            if self.review_count > max_items:
                text += f" ほか{self.review_count - max_items}話"
            return text
        if self.global_issues and self.global_notes:
            return f"要確認: {self.global_notes[0]}"
        if not self.evaluated_boundaries:
            return "異常判定: 境界診断の記録なし"
        return "境界の異常は検出されませんでした"

    def tooltip_text(self):
        lines = ["異常判定（報告のみ・境界は変更していません）"]
        lines.append(
            f"本編の長さ {_fmt_span(self.e)} / 周期 {_fmt_span(self.p)}"
            f" / 先頭スキップ {_fmt_span(self.skip)}")
        if self.global_notes:
            lines.append("")
            lines.append("全体:")
            for note in self.global_notes:
                lines.append(f"  - {note}")
        if self.episodes:
            lines.append("")
        for ep in self.episodes:
            mark = "要確認" if ep.verdict == "review" else "正常"
            if ep.start is None or ep.end is None:
                span = "開始・終了が未設定"
            else:
                span = f"{fmt(ep.start)} - {fmt(ep.end)}"
            length = ("長さ " + _fmt_span(ep.length)
                      if ep.length is not None else "長さ不明")
            long_text = "長尺" if ep.long_flag else "通常"
            source = ("ユーザー設定" if ep.long_source == "user"
                      else "自動判定")
            lines.append(
                f"{ep.label} [{mark}] {span} / {length} / {long_text}"
                f"（{source}） / 確信度 {ep.confidence:.2f}")
            if ep.reasons:
                lines.append("  理由: " + " / ".join(ep.notes))
            for side, ba in (("開始", ep.start_boundary),
                             ("終了", ep.end_boundary)):
                if ba is None or not ba.present:
                    continue
                if ba.manual or ba.locked or ba.excluded:
                    if ba.excluded:
                        state = "除外（自動検出の対象外）"
                    else:
                        state = "手動" if ba.manual else "固定"
                    lines.append(
                        f"  {side}境界: {state}（証拠評価の対象外）")
                    continue
                if ba.undetected:
                    lines.append(
                        f"  {side}境界: 未検出（{ba.reason}）")
                    continue
                margin = ("-" if ba.margin is None else f"{ba.margin:.0f}")
                lines.append(
                    f"  {side}境界: {ba.source}/{ba.reason} / 証拠 "
                    f"{ba.evidence:.0f}（黒{ba.black:.2f}・無音"
                    f"{ba.silence:.2f}） / スコア差 {margin}"
                    f"（次点の証拠 {ba.competitor_evidence:.0f}）"
                    f" / 候補 {ba.candidate_count}")
        return "\n".join(lines)

    def log_lines(self):
        """診断ログ用の行リスト（全エピソード）。"""
        return self.tooltip_text().splitlines()


def analyze_anomalies(job, decisions, e, p, skip, *, profile=None):
    """境界補正の結果から、異常なエピソードを検出する（報告のみ）。

    `job` と `decisions` は読み取るだけで、境界位置・長尺設定・手動/固定
    情報のいずれも変更しない。戻り値は新しい `AnomalyReport` で、判定の
    理由・現在の開始/終了位置・話長・候補評価・確信度を保持する。

    Args:
        job: 対象Job（vals / long / long_user / manual / locked / N / D）。
        decisions: Snapperの診断情報（BoundaryDecisionのリスト）。
        e: 本編1話の長さ（秒）。
        p: CMを含めた1話の周期（秒）。
        skip: 第1話先頭のスキップ秒。
        profile: しきい値に使うSnapperProfile。NoneならJob設定か既定値。

    Returns:
        AnomalyReport。判定が難しい場合は verdict="review"（要確認）になる。
    """
    prof = profile if profile is not None else getattr(job, "snap_profile", None)
    if prof is None or not hasattr(prof, "evidence_min"):
        prof = SnapperProfile()

    try:
        N = max(int(getattr(job, "N", 0) or 0), 0)
    except (TypeError, ValueError):
        N = 0
    try:
        D = float(getattr(job, "D", 0.0) or 0.0)
    except (TypeError, ValueError):
        D = 0.0
    e = float(e or 0.0)
    p = float(p or 0.0)
    skip = float(skip or 0.0)
    vals = getattr(job, "vals", None) or {}
    if not isinstance(vals, dict):
        vals = {}
    longs = list(getattr(job, "long", None) or [])
    longs += [False] * max(0, N - len(longs))
    long_user = set(getattr(job, "long_user", None) or ())
    manual = set(getattr(job, "manual", None) or ())
    locked = set(getattr(job, "locked", None) or ())
    excluded = set(getattr(job, "excluded", None) or ())
    first = getattr(job, "first", 1)

    decisions_by_key = {}
    for d in decisions or ():
        try:
            key = (int(getattr(d, "row")), int(getattr(d, "col")))  # noqa: B009
        except (TypeError, ValueError):
            continue
        if key[1] in (3, 4):
            decisions_by_key[key] = d

    def _chosen_diag(cands, det):
        chosen = [c for c in cands if bool(getattr(c, "chosen", False))]
        if chosen:
            return min(chosen, key=lambda c: abs(
                float(getattr(c, "pos", 0.0) or 0.0) - det))
        if det is None:
            return None
        near = [c for c in cands
                if abs(float(getattr(c, "pos", -1e18) or 0.0) - det) <= 1e-6]
        return near[0] if near else None

    def _score_margin(cands, chosen_pos, chosen_score):
        if chosen_pos is None or chosen_score <= 0.0:
            return None, 0.0
        others = []
        for c in cands:
            if str(getattr(c, "reason", "")) == "auxiliary_candidate":
                continue
            try:
                score = float(getattr(c, "score", 0.0) or 0.0)
                pos = float(getattr(c, "pos", 0.0) or 0.0)
                ev = float(getattr(c, "evidence", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if score <= 0.0:
                continue
            if abs(pos - chosen_pos) < ANOMALY_MARGIN_POSITION:
                continue
            others.append((score, ev))
        if not others:
            return None, 0.0
        best_score, best_ev = max(others)
        return chosen_score - best_score, best_ev

    def _assess(key):
        row, col = key
        raw_pos = vals.get(key)
        try:
            pos = float(raw_pos) if raw_pos is not None else None
        except (TypeError, ValueError):
            pos = None
        d = decisions_by_key.get(key)
        if d is None:
            return BoundaryAssessment(
                row=row, col=col, present=False, position=pos,
                detected=None, source="unknown", reason="no_decision",
                manual=key in manual, locked=key in locked,
                excluded=key in excluded)
        det_raw = getattr(d, "chosen", None)
        try:
            det = float(det_raw) if det_raw is not None else None
        except (TypeError, ValueError):
            det = None
        source = str(getattr(d, "source", "") or "unknown")
        reason = str(getattr(d, "reason", "") or "")
        is_manual = bool(getattr(d, "manual", False)) or key in manual
        is_locked = bool(getattr(d, "locked", False)) or key in locked
        is_excluded = bool(getattr(d, "excluded", False)) or key in excluded
        exclusions = tuple(
            dict(x) for x in (getattr(d, "prev_end_exclusions", None) or ())
            if isinstance(x, dict))
        if is_manual or is_locked or is_excluded:
            return BoundaryAssessment(
                row=row, col=col, present=True, position=pos, detected=det,
                source=source, reason=reason, confidence=1.0,
                manual=is_manual, locked=is_locked, excluded=is_excluded,
                prev_end_exclusions=exclusions)
        if det is None:
            return BoundaryAssessment(
                row=row, col=col, present=True, position=pos, detected=None,
                source=source, reason=reason, confidence=0.0,
                weak=True, undetected=True,
                prev_end_exclusions=exclusions)

        cands = list(getattr(d, "candidates", None) or ())
        diag = _chosen_diag(cands, det)
        evidence = float(getattr(diag, "evidence", 0.0) or 0.0) if diag else 0.0
        black = float(getattr(diag, "black", 0.0) or 0.0) if diag else 0.0
        silence = float(getattr(diag, "silence", 0.0) or 0.0) if diag else 0.0
        audio = float(getattr(diag, "audio", 0.0) or 0.0) if diag else 0.0
        scene = float(getattr(diag, "scene", 0.0) or 0.0) if diag else 0.0
        score = float(getattr(diag, "score", 0.0) or 0.0) if diag else 0.0
        weak = False
        if source in ("near", "fine"):
            margin, comp_ev = _score_margin(cands, det, score)
            ev_conf = min(1.0, evidence / max(prof.strong_evidence_min, 1.0))
            margin_conf = (
                0.5 if margin is None else
                max(0.0, min(1.0, margin / max(prof.tie_break_margin, 1.0))))
            confidence = 0.7 * ev_conf + 0.3 * margin_conf
            weak = evidence < prof.evidence_min
            if col == 3 and black <= 0.0:
                weak = True
                confidence *= 0.7
        elif source == "forward":
            margin, comp_ev = None, 0.0
            confidence = 0.65 if "black" in reason else 0.55
        elif source == "first_start":
            margin, comp_ev = None, 0.0
            confidence = 0.5
        else:
            margin, comp_ev = _score_margin(cands, det, score)
            confidence = 0.5
            weak = 0.0 < evidence < prof.evidence_min

        # prev_endの制約で、予測位置に近い有効そうな候補が除外されていないか。
        suspicious = None
        span = max(ANOMALY_PREV_END_MIN_SPAN,
                   ANOMALY_PREV_END_SPAN_RATIO * max(e, 1.0))
        exp_raw = getattr(d, "exp", None)
        try:
            exp = float(exp_raw) if exp_raw is not None else None
        except (TypeError, ValueError):
            exp = None
        prev_raw = getattr(d, "prev_end", None)
        try:
            prev = float(prev_raw) if prev_raw is not None else None
        except (TypeError, ValueError):
            prev = None
        if exclusions and exp is not None:
            for item in exclusions:
                try:
                    xpos = float(item.get("pos"))
                except (TypeError, ValueError):
                    continue
                if abs(xpos - exp) > span:
                    continue
                # 前の話の終わりの証拠（prev_endの近く）は、この境界の
                # 候補ではない。除外されていても判断材料にしない。
                if prev is not None and abs(xpos - prev) < abs(xpos - exp):
                    continue
                # 次のいずれかなら、prev_endの制約が有効候補を抑えた
                # 可能性がある:
                # ・境界が未検出
                # ・除外候補の方が予測位置に近い
                # ・予測位置の既存値を「既存だから」という理由だけで維持した
                kept_existing = (det is not None
                                 and abs(det - exp) <= 1.0
                                 and reason == "existing_kept")
                if (det is None or abs(xpos - exp) + 5.0 < abs(det - exp)
                        or kept_existing):
                    suspicious = item
                    break
        return BoundaryAssessment(
            row=row, col=col, present=True, position=pos, detected=det,
            source=source, reason=reason, evidence=evidence, black=black,
            silence=silence, audio=audio, scene=scene, score=score,
            margin=margin, competitor_evidence=comp_ev,
            candidate_count=len(cands),
            confidence=max(0.0, min(1.0, confidence)),
            weak=weak, prev_end_exclusions=exclusions,
            suspicious_prev_end=suspicious)

    boundary = {(r, c): _assess((r, c))
                for r in range(N) for c in (3, 4)}

    # ---- 実測値と基準 ----
    starts, ends, lengths = {}, {}, {}
    for r in range(N):
        s_raw, en_raw = vals.get((r, 3)), vals.get((r, 4))
        try:
            s, en = float(s_raw), float(en_raw)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(s) and math.isfinite(en)):
            continue
        starts[r], ends[r], lengths[r] = s, en, en - s

    gaps = {}
    for r in range(1, N):
        if r in starts and (r - 1) in ends:
            g = starts[r] - ends[r - 1]
            if math.isfinite(g):
                gaps[r] = g
    valid_gaps = list(gaps.values())
    nominal_gap = (p - e) if (p > 0.0 and e > 0.0) else None
    # 中央値は3つ以上ないと1本の異常で引きずられる（N=3では2本の
    # 中央値が両方の中間になり、正常な間隔まで異常に見える）。3本未満
    # では設定値 p-e を基準にする。
    observed_gap = _median(valid_gaps) if len(valid_gaps) >= 3 else None
    gap_baseline = observed_gap
    if gap_baseline is None or gap_baseline <= 0.0:
        gap_baseline = (nominal_gap if nominal_gap is not None
                        and nominal_gap > 0.0 else None)

    def _len_threshold(nom):
        return max(ANOMALY_LEN_MIN_DEV,
                   ANOMALY_LEN_DEV_RATIO * max(abs(float(nom)), 1.0))

    def _gap_threshold(base):
        return max(ANOMALY_GAP_MIN_DEV,
                   ANOMALY_GAP_DEV_RATIO * max(abs(float(base)), 1.0))

    episodes = []
    for r in range(N):
        try:
            label = job.episode_label(r)
        except Exception:  # noqa: BLE001 - 表示用ラベルの失敗で判定を止めない
            label = (format_episode_number(first + r)
                     if isinstance(first, (int, float))
                     else f"E{r + 1:02d}")
        reasons, notes, severities, confs = [], [], [], []

        # ループ変数のリストを明示的に束縛する（イテレーションごとに
        # 新しいリストを使うことをlintにも分かるようにする）。
        def add(code, severity, note, conf, reasons=reasons, notes=notes,
                severities=severities, confs=confs):
            if code in reasons:
                idx = reasons.index(code)
                if severity == "strong":
                    severities[idx] = "strong"
                confs[idx] = max(confs[idx], conf)
                if note and note not in notes[idx]:
                    notes[idx] = (f"{notes[idx]} / {note}"
                                  if notes[idx] else note)
                return
            reasons.append(code)
            notes.append(note)
            severities.append(severity)
            confs.append(conf)

        start, end = starts.get(r), ends.get(r)
        length = lengths.get(r)
        long_flag = bool(longs[r]) if r < len(longs) else False
        long_source = "user" if r in long_user else "auto"
        nominal = ((2.0 if long_flag else 1.0) * e) if e > 0.0 else 0.0
        is_first, is_last = (r == 0), (r == N - 1)

        if start is None or end is None:
            add("bounds_missing", "strong",
                "開始・終了位置が揃っていないため話長を確認できません", 0.8)

        # 1) 話の長さ（想定値・前後の話との比較）
        if length is not None and e > 0.0:
            dev = abs(length - nominal)
            thr = _len_threshold(nominal)
            if is_first or is_last:
                where = "第1話" if is_first else "最終話"
                extreme = (dev > max(0.5 * nominal, thr)
                           or length < 0.4 * e
                           or length > ANOMALY_EXTREME_RATIO * e)
                code = ("first_episode_length_variation" if is_first
                        else "last_episode_length_variation")
                if extreme:
                    add(code, "strong",
                        f"{where}の長さが想定（{_fmt_span(nominal)}）から"
                        f"{_fmt_span(dev)}ずれています", 0.55)
                elif dev > thr:
                    add(code, "weak",
                        f"{where}の長さが想定より{_fmt_span(dev)}"
                        f"{'長い' if length > nominal else '短い'}です"
                        f"（第1話・最終話は変動しやすいため参考情報）", 0.3)
            elif dev > thr:
                conf = 0.45 + 0.5 * min(
                    1.0, (dev - thr) / max(2 * thr, 1.0))
                add("length_deviation", "strong",
                    f"話長が想定（{_fmt_span(nominal)}）より"
                    f"{_fmt_span(dev)}"
                    f"{'長い' if length > nominal else '短い'}です", conf)
            elif dev > 0.5 * thr:
                add("length_deviation", "weak",
                    f"話長が想定より{_fmt_span(dev)}"
                    f"{'長い' if length > nominal else '短い'}です", 0.3)

        # 前後の話（通常話）との比較。設定値ではなく実測同士でも確認する。
        neighbors = []
        for nr in (r - 1, r + 1):
            if nr == r or nr < 0 or nr >= N or nr not in lengths:
                continue
            if not (longs[nr] if nr < len(longs) else False):
                neighbors.append(lengths[nr])
        if (length is not None and not long_flag and neighbors
                and not is_first and not is_last and e > 0.0):
            neighbor_med = _median(neighbors)
            if neighbor_med is not None:
                n_dev = abs(length - neighbor_med)
                if (n_dev > _len_threshold(neighbor_med)
                        and n_dev > _len_threshold(nominal)):
                    add("length_neighbor_deviation", "strong",
                        f"前後の話（{_fmt_span(neighbor_med)}）と比べて"
                        f"{_fmt_span(n_dev)}"
                        f"{'長い' if length > neighbor_med else '短い'}です",
                        0.5)

        # 2) 前話との間隔
        gap = gaps.get(r)
        if gap is not None:
            if gap < -1.0:
                add("gap_overlap", "strong",
                    f"前の話の終了より{_fmt_span(-gap)}早く始まっています",
                    0.9)
            elif gap_baseline is not None:
                g_thr = _gap_threshold(gap_baseline)
                g_dev = abs(gap - gap_baseline)
                if g_dev > g_thr:
                    conf = 0.5 + 0.4 * min(
                        1.0, (g_dev - g_thr) / max(2 * g_thr, 1.0))
                    add("gap_deviation", "strong",
                        f"前話との間隔が{_fmt_span(gap)}で、基準"
                        f"（{_fmt_span(gap_baseline)}）から"
                        f"{_fmt_span(g_dev)}ずれています", conf)

        # 3) 境界の証拠・候補の曖昧さ・prev_end除外
        for side, col, ba in (("開始", 3, boundary[(r, 3)]),
                              ("終了", 4, boundary[(r, 4)])):
            if (ba is None or not ba.present or ba.manual or ba.locked
                    or ba.excluded):
                continue
            if ba.undetected:
                add("boundary_undetected", "strong",
                    f"{side}境界を検出できませんでした"
                    f"（{ba.reason or '根拠なし'}）", 0.9)
                continue
            if ba.weak:
                # 境界証拠が不足・開始に黒が無い場合は、位置が正しいと
                # 断定できないため単独でも「要確認」にする。
                if col == 3 and ba.black <= 0.0 and ba.source != "first_start":
                    add("start_without_black", "strong",
                        f"開始境界に黒フレームの裏付けがありません"
                        f"（証拠 {ba.evidence:.0f}）", 0.5)
                else:
                    add("weak_boundary_evidence", "strong",
                        f"{side}境界の証拠が弱いです"
                        f"（証拠 {ba.evidence:.0f}）", 0.45)
            if (ba.margin is not None
                    and ba.competitor_evidence >= prof.evidence_min):
                if (ba.margin <= ANOMALY_MARGIN_STRONG
                        and ba.competitor_evidence >= 30.0):
                    add("ambiguous_candidates", "strong",
                        f"{side}境界は上位候補とのスコア差が"
                        f"{ba.margin:.0f}点しかありません", 0.5)
                elif ba.margin < ANOMALY_MARGIN_WEAK:
                    add("ambiguous_candidates", "strong",
                        f"{side}境界は上位候補とのスコア差が"
                        f"小さいです（{ba.margin:.0f}点）", 0.35)
            if ba.suspicious_prev_end is not None:
                item = ba.suspicious_prev_end
                add("prev_end_excluded", "strong",
                    f"prev_endの制約で、予測位置に近い候補"
                    f"（{fmt(float(item.get('pos', 0.0)))}）が"
                    f"除外されています（{item.get('reason', '')}）", 0.45)
            low_limit = max(20.0, prof.evidence_min * 1.5)
            if (0.0 < ba.score < low_limit
                    and ba.evidence < prof.strong_evidence_min):
                add("low_candidate_score", "weak",
                    f"{side}境界の候補スコアが低いです"
                    f"（{ba.score:.0f}点）", 0.25)

        # 第1話の開始だけは「先頭スキップ」との比較も行う。
        if r == 0 and 0 in starts and (0, 3) in decisions_by_key:
            ba = boundary[(0, 3)]
            if not ba.manual and not ba.locked and not ba.excluded:
                first_dev = abs(starts[0] - skip)
                if first_dev > max(120.0, 0.5 * e):
                    add("first_start_shift", "weak",
                        f"第1話の開始が先頭スキップ設定"
                        f"（{_fmt_span(skip)}）から"
                        f"{_fmt_span(first_dev)}ずれています", 0.3)

        # 4) 長尺設定の妥当性（自動判定とユーザー設定を区別）
        if length is not None and e > 0.0:
            if long_flag:
                if length < ANOMALY_LONG_RATIO * e:
                    # 第1話・最終話でも「長尺」と「実測」の食い違いは
                    # 要確認として提示する（フラグ自体は変更しない）。
                    add("long_flag_length_mismatch", "strong",
                        f"長尺設定ですが、実測の長さは"
                        f"{_fmt_span(length)}で通常話"
                        f"（{_fmt_span(e)}）に近いです", 0.6)
                if (not is_first and not is_last
                        and length > ANOMALY_LONG_RATIO * e):
                    if r not in long_user:
                        # 中段話の自動長尺判定はあり得ない。次話との
                        # 整合が取れていても判定自体が誤りで、終了境界
                        # が次話側へずれているとみなす。
                        add("long_boundary_shift_suspect", "strong",
                            "中段話が長尺になることはないため、この長尺"
                            "判定は誤りです。終了境界が次話側へずれて"
                            "いる可能性があります", 0.85)
                    else:
                        next_gap_bad = False
                        if (r + 1) in gaps and gap_baseline is not None:
                            ng = gaps[r + 1]
                            next_gap_bad = (ng < -1.0 or abs(
                                ng - gap_baseline) > _gap_threshold(
                                    gap_baseline))
                        next_short = (
                            (r + 1) in lengths
                            and not (longs[r + 1]
                                     if r + 1 < len(longs) else False)
                            and lengths[r + 1] < 0.75 * e)
                        if next_gap_bad or next_short:
                            add("long_boundary_shift_suspect", "strong",
                                "長尺判定ですが、次の話との間隔または次の話の"
                                "長さに不整合があり、終了境界が次話側へずれて"
                                "いる可能性があります", 0.75)
                if boundary[(r, 3)].weak or boundary[(r, 4)].weak:
                    add("long_evidence_weak", "weak",
                        "長尺の境界証拠が弱いため、実際の長さを確認して"
                        "ください", 0.3)
            elif length > ANOMALY_LONG_RATIO * e:
                if not is_first and not is_last:
                    # 中段話は長尺にならないので「長尺の見落とし」では
                    # なく境界ずれとして報告する。
                    add("long_boundary_shift_suspect", "strong",
                        f"実測の長さが{_fmt_span(length)}ありますが、"
                        f"中段話が長尺になることはないため、終了境界が"
                        f"次話側へずれている可能性があります", 0.85)
                elif r in long_user:
                    add("long_user_off_conflict", "strong",
                        f"ユーザーが通常話に設定していますが、実測の長さは"
                        f"{_fmt_span(length)}で長尺相当です", 0.6)
                else:
                    add("long_missed_suspect", "strong",
                        f"実測の長さが{_fmt_span(length)}で長尺の可能性が"
                        f"ありますが、長尺設定になっていません", 0.7)

        # 総合判定: 強い根拠が1つでもあれば要確認。弱い根拠は複数で要確認。
        combined = 1.0
        for conf in confs:
            combined *= (1.0 - max(0.0, min(1.0, conf)))
        combined = 1.0 - combined
        if (any(sev == "strong" for sev in severities)
                or (len(reasons) >= 2 and combined >= 0.4)):
            verdict = "review"
            confidence = max(0.5, min(0.99, combined))
        else:
            verdict = "normal"
            confidence = max(0.5, min(0.99, 1.0 - combined))
        # 境界の診断情報が無い話を「正常」と強く言わない。
        if verdict == "normal" and not (
                boundary[(r, 3)].present and boundary[(r, 4)].present):
            confidence = min(confidence, 0.5)

        episodes.append(EpisodeAssessment(
            row=r, label=label, start=start, end=end, length=length,
            nominal_length=nominal, gap_before=gap, nominal_gap=nominal_gap,
            verdict=verdict, reasons=tuple(reasons), notes=tuple(notes),
            confidence=confidence, anomaly_score=combined,
            long_flag=long_flag, long_source=long_source,
            start_boundary=boundary[(r, 3)],
            end_boundary=boundary[(r, 4)],
            neighbor_lengths=tuple(neighbors)))

    # ---- 動画全体の整合性（補助材料。単独では境界を変更しない） ----
    global_issues, global_notes = [], []

    def gissue(code, note):
        if code not in global_issues:
            global_issues.append(code)
            global_notes.append(note)

    if N <= 0:
        gissue("invalid_episode_count",
               "話数が0のためエピソード構成を確認できません")
    if e <= 0.0:
        gissue("invalid_nominal_length",
               "本編の長さが0のため話長を評価できません")
    if D <= 0.0 and N > 0:
        gissue("invalid_duration",
               "動画の総時間が不明なため全体尺を確認できません")

    if lengths:
        total_len = sum(lengths.values())
        available = D - skip
        tol = max(60.0, 0.05 * max(e, 1.0))
        if D > 0.0 and total_len > available + tol:
            gissue("total_length_exceeds_video",
                   f"各話の長さの合計（{_fmt_span(total_len)}）が"
                   f"動画の使用可能時間（{_fmt_span(max(available, 0.0))}）を"
                   f"超えています。境界の重なりや検出誤差の可能性があります")
        last_row = max(ends) if ends else None
        if last_row is not None and D > 0.0:
            tail = D - ends[last_row]
            tail_thr = max(ANOMALY_TAIL_RATIO * max(p, 0.0),
                           max(e, 1.0))
            if tail > tail_thr:
                gissue("tail_unexplained",
                       f"最終話の終了から動画の末尾まで"
                       f"{_fmt_span(tail)}あります。話数または長尺設定が"
                       f"不足している可能性があります")

    if (nominal_gap is not None and observed_gap is not None
            and abs(observed_gap - nominal_gap)
            > _gap_threshold(nominal_gap)):
        gissue("gap_config_mismatch",
               f"設定した周期から想定される間隔"
               f"（{_fmt_span(nominal_gap)}）と実際の間隔の中央値"
               f"（{_fmt_span(observed_gap)}）が一致しません")

    if (N >= 2 and e > 0.0 and D > 0.0 and gap_baseline is not None
            and gap_baseline >= 0.0 and lengths):
        # D ≈ skip + N*e + k*e + (N-1)*gap + 末尾の余白。
        # 末尾の余白はほぼ1周期分とみなして長尺話数を概算する（ソフト制約）。
        estimate = (D - skip - N * e - N * gap_baseline) / e
        k_est = max(0, math.floor(estimate + 0.5))
        k_actual = sum(1 for value in longs[:N] if value)
        if k_est != k_actual:
            gissue("long_count_mismatch",
                   f"動画の長さから推定した長尺話数は{k_est}話ですが、"
                   f"長尺設定は{k_actual}話です")

    evaluated = sum(1 for ba in boundary.values() if ba.present)
    if 0 < evaluated < N * 2:
        global_notes.append(
            f"境界診断は{evaluated}/{N * 2}箇所分のみ記録されています"
            f"（部分再検証など）。記録のない境界は判定していません")
    elif evaluated == 0:
        global_notes.append(
            "境界診断の記録がないため、境界証拠の評価は行っていません")

    review_count = sum(1 for ep in episodes if ep.verdict == "review")
    return AnomalyReport(
        episodes=tuple(episodes), global_issues=tuple(global_issues),
        global_notes=tuple(global_notes), e=e, p=p, skip=skip,
        evaluated_boundaries=evaluated, review_count=review_count)


# ---------------------------------------------------------------------------
# Phase 2: 手動の局所境界再検証（候補収集・比較・適用前プラン）
# ---------------------------------------------------------------------------
# この節は Job の vals / long / manual / locked / snapped / snap_hit を
# 変更しない。作成する ReverifyPlan は「適用前」の一時データであり、
# ユーザーが明示的に適用したときだけ Win 側が Job へ反映する。
REVERIFY_MAX_CANDIDATES = 6          # 1境界あたりの比較候補数
REVERIFY_MAX_COMBOS = 4096           # 組み合わせ評価の上限
REVERIFY_MIN_IMPROVEMENT = 0.12      # 採用に必要なコスト改善量
REVERIFY_MIN_MARGIN = 0.03           # 最良と次点の最低コスト差（僅差なら採用しない）
REVERIFY_COST_LEN = 1.0              # 話長のずれの重み
REVERIFY_COST_GAP = 0.6              # 前話との間隔のずれの重み
REVERIFY_COST_EVIDENCE = 0.35        # 境界証拠の弱さの重み
REVERIFY_COST_MOVE = 0.10            # 境界を1本動かすペナルティ
REVERIFY_COST_LONG = 0.10            # 長尺設定を変えるペナルティ
REVERIFY_EVIDENCE_KEEP_RATIO = 0.75  # 現在位置より弱すぎる候補へは動かさない
REVERIFY_NOMINAL_BONUS = 10.0        # 予測位置付近の候補を候補一覧に残す加点


@dataclass(frozen=True)
class ReverifyCandidateInfo:
    """局所再検証で比較する1候補（表示・比較用の不変データ）。"""

    pos: float
    black: float = 0.0
    silence: float = 0.0
    audio: float = 0.0
    scene: float = 0.0
    logo: float = 0.0
    evidence: float = 0.0
    score: float = 0.0
    existing: bool = False
    manual: bool = False
    duration: bool = False
    origins: tuple[str, ...] = ()

    @property
    def source_label(self):
        """候補の根拠を表示用にまとめる。"""
        parts = []
        if self.black > 0.0:
            parts.append("黒フレーム")
        if self.silence > 0.0:
            parts.append("無音")
        if self.scene > 0.0:
            parts.append("場面転換")
        if self.audio > 0.0:
            parts.append("音声変化")
        if self.logo > 0.0:
            parts.append("AT-Xロゴ")
        if self.duration:
            parts.append("動画終端")
        if not parts:
            parts.append("現在の境界" if self.existing else "検出候補")
        return "・".join(dict.fromkeys(parts))

    @property
    def origin_label(self):
        return "＋".join(self.origins)


@dataclass(frozen=True)
class ReverifyBoundaryPlan:
    """1境界分の比較結果。proposed == original なら変更しない。"""

    key: tuple[int, int]
    label: str
    original: float
    proposed: float
    changed: bool
    anchor: bool
    anchor_reason: str
    candidates: tuple[ReverifyCandidateInfo, ...] = ()
    reason: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def delta(self):
        return self.proposed - self.original


@dataclass(frozen=True)
class ReverifyEpisodeStat:
    """再検証前後の話の長さ・間隔（確認ダイアログ用）。"""

    row: int
    label: str
    start: float | None
    end: float | None
    length: float | None
    gap_before: float | None
    nominal_length: float
    long_flag: bool
    changed: bool = False


@dataclass
class ReverifyPlan:
    """手動の局所再検証で作成した「適用前」のプラン。

    Jobにはこのオブジェクトを保持するだけで、ユーザーが適用するまで
    vals / long は変更しない。fingerprint は作成時点の境界・手動/固定
    状態・設定を表し、適用時に一致しなければ破棄する（古いプランを
    現在のデータへ誤適用しない）。
    """

    rows: tuple[int, ...] = ()
    keys: tuple[tuple[int, int], ...] = ()
    e: float = 0.0
    p: float = 0.0
    skip: float = 0.0
    original: dict = field(default_factory=dict)
    proposed: dict = field(default_factory=dict)
    proposed_long: dict = field(default_factory=dict)
    # 長尺の変更前後を比較するための記録（表示用・適用判定用）。
    original_long: dict = field(default_factory=dict, repr=False)
    boundaries: dict = field(default_factory=dict)
    before: tuple[ReverifyEpisodeStat, ...] = ()
    after: tuple[ReverifyEpisodeStat, ...] = ()
    cost_before: float = 0.0
    cost_after: float = 0.0
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    error: str = ""
    job_id: str | None = None
    fingerprint: tuple = ()

    @property
    def changed_keys(self):
        return tuple(k for k in self.keys
                     if abs(self.proposed.get(k, self.original.get(k, 0.0))
                            - self.original.get(k, 0.0)) > 1e-6)

    @property
    def long_changes(self):
        return {r: v for r, v in self.proposed_long.items()
                if bool(v) != bool(self.original_long.get(r, False))}

    @property
    def has_changes(self):
        return bool(self.changed_keys or self.long_changes or self.error)


def _reverify_key_label(job, key):
    row, col = key
    try:
        label = job.episode_label(row)
    except Exception:  # noqa: BLE001
        label = f"E{row + 1:02d}"
    return f"{label} の{'開始' if col == 3 else '終了'}"


def reverify_anchor_reason(job, key):
    """固定・手動・除外で保護されている境界なら、その理由を返す。

    判定はその境界自身の状態だけを見る。隣接する話の開始・終了が同じ
    時刻でも、保護状態は伝播しない。
    """
    row, col = key
    if (row, col) in (getattr(job, "excluded", None) or ()):
        return "自動検出の対象外"
    if (row, col) in job.locked:
        return "固定境界"
    if (row, col) in job.manual:
        return "手動修正された境界"
    return ""


def reverify_target_rows(job, rows):
    """選択した話から、局所評価に含める話を決める。

    対象話の前後で Phase 1 が「要確認」とした話は、間隔の整合性を
    保って一緒に評価する。対象外の話の境界は評価対象に含めない。
    """
    N = max(int(getattr(job, "N", 0) or 0), 0)
    selected = {int(r) for r in rows if 0 <= int(r) < N}
    report = getattr(job, "anomaly_report", None)
    review_rows = set()
    if report is not None:
        try:
            review_rows = {int(ep.row) for ep in report.reviews()}
        except Exception:  # noqa: BLE001 - 表示/判定用の失敗で処理を止めない
            review_rows = set()
    changed = True
    while changed:
        changed = False
        for r in list(selected):
            for nr in (r - 1, r + 1):
                if nr in review_rows and nr not in selected:
                    selected.add(nr)
                    changed = True
    return tuple(sorted(selected))


def reverify_keys_for_rows(job, rows):
    """話の一覧から、実在する開始・終了境界のキーを返す。"""
    keys = []
    for r in sorted({int(x) for x in rows}):
        for c in (3, 4):
            if (r, c) in job.vals:
                keys.append((r, c))
    return tuple(keys)


def boundary_before(job, key):
    """タイムライン上で指定境界の直前にあたる境界値を返す（無ければNone）。"""
    row, col = key
    if col == 3:
        return job.vals.get((row - 1, 4)) if row > 0 else None
    if (row, 3) in job.vals:
        return job.vals.get((row, 3))
    return job.vals.get((row - 1, 4)) if row > 0 else None


def _reverify_interval_values(job, positions):
    """positions（キー→位置）と現在値から、全話の境界値を組み立てる。"""
    vals = {}
    for r in range(max(int(getattr(job, "N", 0) or 0), 0)):
        for c in (3, 4):
            key = (r, c)
            if key in positions:
                vals[key] = float(positions[key])
            elif key in job.vals:
                vals[key] = float(job.vals[key])
    return vals


def _reverify_stats(job, values, longs, rows, e):
    """指定した話の開始・終了・長さ・前話との間隔をまとめる。"""
    out = []
    for r in sorted(set(rows)):
        s_raw, e_raw = values.get((r, 3)), values.get((r, 4))
        try:
            s = float(s_raw) if s_raw is not None else None
            en = float(e_raw) if e_raw is not None else None
        except (TypeError, ValueError):
            s = en = None
        length = (en - s) if s is not None and en is not None else None
        gap = None
        if s is not None and r > 0:
            prev = values.get((r - 1, 4))
            try:
                if prev is not None:
                    gap = s - float(prev)
            except (TypeError, ValueError):
                gap = None
        long_flag = bool(longs[r]) if r < len(longs) else False
        try:
            label = job.episode_label(r)
        except Exception:  # noqa: BLE001
            label = f"E{r + 1:02d}"
        out.append(ReverifyEpisodeStat(
            row=r, label=label, start=s, end=en, length=length,
            gap_before=gap,
            nominal_length=(2.0 if long_flag else 1.0) * max(e, 0.0),
            long_flag=long_flag))
    return tuple(out)


def _reverify_fingerprint(job, keys, *, e, p, skip):
    """適用時にプランが古くなっていないか確認するための指紋。

    対象境界そのものだけを記録する。同じ時刻の隣接境界は別の値なので、
    相手側の変更はこの指紋に含めない。
    """
    mentions = sorted(set(keys))
    try:
        vals = tuple((r, c, round(float(job.vals.get((r, c), 0.0)), 3))
                     for r, c in mentions)
    except (TypeError, ValueError):
        vals = ()
    return (
        getattr(job, "id", None),
        round(float(e or 0.0), 3),
        round(float(p or 0.0), 3),
        round(float(skip or 0.0), 3),
        tuple(bool(x) for x in (getattr(job, "long", None) or [])),
        vals,
        tuple(sorted(k for k in mentions
                     if k in (getattr(job, "manual", None) or ()))),
        tuple(sorted(k for k in mentions
                     if k in (getattr(job, "locked", None) or ()))),
        tuple(sorted(k for k in mentions
                     if k in (getattr(job, "excluded", None) or ()))),
    )


def build_reverify_plan(job, decisions, rows, *, e, p, skip, profile=None):
    """局所再検証の候補を比較し、適用前のプランを作る（Jobは変更しない）。

    1境界ずつ最初の候補を選ぶのではなく、対象区間の開始・終了の候補の
    組み合わせを評価する。話長・前話との間隔・境界証拠・変更量のコスト
    を計算し、現状より明確に良く、かつ僅差でない場合だけ変更を提案する。
    各境界は独立した値として扱い、隣接話と時刻が同じでもまとめない。

    Args:
        job: 対象Job（vals / long / long_user / manual / locked / N / D）。
        decisions: Snapper（候補収集モード）の BoundaryDecision リスト。
        rows: ユーザーが選択した要確認エピソードの行。
        e/p/skip: 再検証開始時点の設定値。
        profile: 候補評価に使うSnapperProfile。NoneならJob設定か既定値。

    Returns:
        ReverifyPlan。適用できる改善が無い場合は proposed == original。
    """
    prof = profile if isinstance(profile, SnapperProfile) else getattr(
        job, "snap_profile", None)
    if not isinstance(prof, SnapperProfile):
        prof = SnapperProfile()
    prof = make_reverify_profile(prof)

    N = max(int(getattr(job, "N", 0) or 0), 0)
    D = float(getattr(job, "D", 0.0) or 0.0)
    e = float(e or 0.0)
    p = float(p or 0.0)
    skip = float(skip or 0.0)
    selected_rows = tuple(sorted({int(r) for r in rows
                                  if 0 <= int(r) < N}))
    target_rows = reverify_target_rows(job, selected_rows)
    plan = ReverifyPlan(
        rows=target_rows, e=e, p=p, skip=skip,
        job_id=getattr(job, "id", None),
        original_long={r: bool(job.long[r])
                       for r in range(N) if r < len(job.long)})
    if not selected_rows:
        plan.error = "再検証する話が選択されていません"
        return plan

    keys = list(reverify_keys_for_rows(job, target_rows))
    if not keys:
        plan.error = "再検証できる境界がありません"
        return plan
    keys = tuple(sorted(keys))
    plan.keys = keys

    decision_map = {}
    for d in decisions or ():
        try:
            key = (int(getattr(d, "row")), int(getattr(d, "col")))
        except (TypeError, ValueError):
            continue
        if key[1] in (3, 4):
            decision_map[key] = d

    # ---- 境界ごとの候補プール ----
    def add_candidate(pool, pos, *, black=0.0, silence=0.0, audio=0.0,
                      scene=0.0, logo=0.0, existing=False, manual=False,
                      duration=False, origin=""):
        """候補を位置の近さで統合し、根拠と出所を合わせて保持する。"""
        try:
            pos = float(pos)
        except (TypeError, ValueError):
            return
        pos = min(max(pos, 0.0), D if D > 0.0 else max(pos, 0.0))
        for item in pool:
            if abs(item["pos"] - pos) <= 0.4:
                item["black"] = max(item["black"], float(black or 0.0))
                item["silence"] = max(item["silence"],
                                      float(silence or 0.0))
                item["audio"] = max(item["audio"], float(audio or 0.0))
                item["scene"] = max(item["scene"], float(scene or 0.0))
                item["logo"] = max(item["logo"], float(logo or 0.0))
                item["existing"] = item["existing"] or existing
                item["manual"] = item["manual"] or manual
                item["duration"] = item["duration"] or duration
                if origin:
                    item["origins"].add(origin)
                return
        pool.append({
            "pos": pos, "black": float(black or 0.0),
            "silence": float(silence or 0.0),
            "audio": float(audio or 0.0),
            "scene": float(scene or 0.0),
            "logo": float(logo or 0.0),
            "existing": existing, "manual": manual,
            "duration": duration,
            "origins": {origin} if origin else set(),
        })

    pools = {}
    exp_refs = {}
    prev_refs = {}
    for key in keys:
        row, col = key
        original = float(job.vals.get(key, 0.0))
        d = decision_map.get(key)
        try:
            exp_ref = float(getattr(d, "exp")) if d is not None else original
        except (TypeError, ValueError):
            exp_ref = original
        exp_refs[key] = exp_ref
        try:
            prev_ref = (float(getattr(d, "prev_end"))
                        if d is not None and getattr(d, "prev_end", None)
                        is not None else None)
        except (TypeError, ValueError):
            prev_ref = None
        prev_refs[key] = prev_ref
        pool = []

        if d is not None:
            for cd in getattr(d, "candidates", None) or ():
                try:
                    add_candidate(
                        pool, getattr(cd, "pos"),
                        black=getattr(cd, "black", 0.0),
                        silence=getattr(cd, "silence", 0.0),
                        audio=getattr(cd, "audio", 0.0),
                        scene=getattr(cd, "scene", 0.0),
                        logo=getattr(cd, "logo", 0.0),
                        existing=bool(getattr(cd, "existing", False)),
                        manual=bool(getattr(cd, "manual", False)),
                        duration=bool(getattr(cd, "duration", False)),
                        origin="局所収集")
                except Exception:  # noqa: BLE001 - 診断情報の不備で停止しない
                    continue
        # 1回目の補正で見つかった候補（既存候補）も必ず比較対象にする。
        for cand in getattr(job, "snap_candidates", {}).get(key, ()) or ():
            add_candidate(
                pool, getattr(cand, "pos", original),
                black=getattr(cand, "black", 0.0),
                silence=getattr(cand, "silence", 0.0),
                audio=getattr(cand, "audio", 0.0),
                scene=getattr(cand, "scene", 0.0),
                logo=getattr(cand, "logo", 0.0),
                existing=bool(getattr(cand, "existing", False)),
                manual=bool(getattr(cand, "manual", False)),
                duration=bool(getattr(cand, "duration", False)),
                origin="前回の補正")
        # 現在値は必ず候補に含める。
        add_candidate(pool, original, existing=True,
                      manual=key in (getattr(job, "manual", None) or ()),
                      origin="現在位置")

        # 証拠・スコアを同じ基準（収集時の予測位置）で計算し直す。
        candidates = []
        for item in pool:
            cand = BoundaryCandidate(
                pos=item["pos"], black=item["black"],
                silence=item["silence"], audio=item["audio"],
                scene=item["scene"], logo=item["logo"], existing=item["existing"],
                manual=item["manual"], duration=item["duration"])
            candidates.append(ReverifyCandidateInfo(
                pos=item["pos"], black=item["black"],
                silence=item["silence"], audio=item["audio"],
                scene=item["scene"], logo=item["logo"], evidence=prof.evidence(cand),
                score=score_boundary_candidate(
                    cand, exp_ref, col, prev_refs[key], prof),
                existing=item["existing"], manual=item["manual"],
                duration=item["duration"],
                origins=tuple(sorted(item["origins"]))))
        pools[key] = candidates

    # ---- 候補の絞り込み（現在位置・最強候補・予測位置付近を残す） ----
    nominal_sets = {}
    nominal_long_user = set(getattr(job, "long_user", None) or ())
    for key in keys:
        row = key[0]
        nominal_sets[key] = set()
        base_long = list(getattr(job, "long", None) or [])
        base_long += [False] * max(0, N - len(base_long))
        # 中段話の長尺位置を予測位置として候補を残さない（自動長尺は
        # 第1話・最終話のみ。ユーザー設定はそのまま尊重する）。
        if row in nominal_long_user:
            flag_options = (bool(base_long[row]),) \
                if 0 <= row < N else (False,)
        elif auto_long_allowed(row, N):
            flag_options = (False, True)
        else:
            flag_options = (False,)
        for flag in flag_options:
            if not (0 <= row < N):
                continue
            longs = list(base_long)
            longs[row] = flag
            try:
                cuts = build_cuts(D, N, e, p, skip, longs)
                if 0 <= row < len(cuts):
                    nominal_sets[key].add(cuts[row][0 if key[1] == 3 else 1])
            except Exception:  # noqa: BLE001
                continue

    shortlists = {}
    for key in keys:
        pool = list(pools[key])
        anchor = bool(reverify_anchor_reason(job, key))
        if anchor:
            original = float(job.vals.get(key, 0.0))
            near = [c for c in pool if abs(c.pos - original) <= 0.4]
            chosen = (near[0] if near else ReverifyCandidateInfo(
                pos=original, existing=True, origins=("現在位置",)))
            shortlists[key] = [chosen]
            continue

        def shortlist_key(c, _nominal=nominal_sets[key]):
            bonus = 0.0
            if any(abs(c.pos - t) <= 5.0 for t in _nominal):
                bonus = REVERIFY_NOMINAL_BONUS
            return c.score + bonus

        ordered = sorted(pool, key=shortlist_key, reverse=True)
        keep = ordered[:max(1, REVERIFY_MAX_CANDIDATES)]
        original = float(job.vals.get(key, 0.0))
        must = [c for c in pool if abs(c.pos - original) <= 0.4]
        if pool:
            must.append(max(pool, key=lambda c: c.evidence))
        for item in must:
            if item not in keep:
                keep.append(item)
        keep.sort(key=lambda c: c.pos)
        shortlists[key] = keep

    # 組み合わせ数が上限を超える場合は候補数を減らす（現在位置は残る）。
    def combo_count(limit):
        total = 1
        for key in keys:
            total *= min(len(shortlists[key]), limit)
        return total

    limit = REVERIFY_MAX_CANDIDATES
    while combo_count(limit) > REVERIFY_MAX_COMBOS and limit > 2:
        limit -= 1
    if combo_count(limit) > REVERIFY_MAX_COMBOS:
        limit = 2
    for key in keys:
        if len(shortlists[key]) > limit:
            original = float(job.vals.get(key, 0.0))
            keep = shortlists[key][:limit]
            must = [c for c in shortlists[key]
                    if abs(c.pos - original) <= 0.4]
            for item in must:
                if item not in keep:
                    keep[-1] = item
                    break
            keep.sort(key=lambda c: c.pos)
            shortlists[key] = keep

    # ---- 長尺仮説（第1話・最終話のみ。ユーザー設定は変更しない） ----
    # 中段話（12話構成なら2〜11話）が長尺になることはないので、
    # 中段話を長尺にする仮説は立てない。既に付いている中段話の
    # 自動長尺は、誤判定として解除する仮説だけを許す。
    base_long = list(getattr(job, "long", None) or [])
    base_long += [False] * max(0, N - len(base_long))
    long_user = set(getattr(job, "long_user", None) or ())
    long_options = {}
    for r in target_rows:
        options = [bool(base_long[r])]
        if (r not in long_user and e > 0.0
                and (r, 3) in job.vals and (r, 4) in job.vals):
            if auto_long_allowed(r, N):
                options.append(not options[0])
            elif options[0]:
                options.append(False)
        long_options[r] = options

    def evaluate(values, longs):
        """レイアウトのコスト。小さいほど自然な構成。"""
        cost = 0.0
        affected = set(target_rows) | {key[0] for key in keys}
        for r in target_rows:
            if r + 1 < N:
                affected.add(r + 1)
        for r in sorted(affected):
            s, en = values.get((r, 3)), values.get((r, 4))
            if s is None or en is None:
                continue
            length = en - s
            # 中段話の自動長尺は誤判定なので、長さの想定値を2倍にして
            # 境界ずれを「長尺だから」で説明できるようにしない。
            long_nominal = bool(longs[r]) and (
                auto_long_allowed(r, N) or r in long_user)
            nominal = (2.0 if long_nominal else 1.0) * e if e > 0.0 else 0.0
            if longs[r] and not long_nominal:
                cost += 1.0
            weight = REVERIFY_COST_LEN
            if r in (0, N - 1):
                # 第1話・最終話は尺が変動しやすいが、再検証では無視しない。
                # 通常話より弱めに評価する（0.5では「開始だけ動かす」等の
                # 中途半端な配置が僅差で残るため）。
                weight *= 0.75
            if nominal > 0.0:
                cost += weight * abs(length - nominal) / max(e, 60.0)
            if r > 0:
                prev = values.get((r - 1, 4))
                if prev is not None:
                    gap = s - prev
                    nominal_gap = p - e if p > e else None
                    if nominal_gap is not None and nominal_gap > 0.0:
                        cost += REVERIFY_COST_GAP * (
                            abs(gap - nominal_gap)
                            / max(nominal_gap, 60.0))
        for key in keys:
            if reverify_anchor_reason(job, key):
                continue
            info = next((c for c in pools[key]
                         if abs(c.pos - values.get(key, -1e18)) <= 1e-6),
                        None)
            evidence = info.evidence if info is not None else 0.0
            cost += REVERIFY_COST_EVIDENCE * max(
                0.0, 1.0 - evidence / max(prof.strong_evidence_min, 1.0))
        moves = sum(1 for key in keys
                    if abs(values.get(key, 0.0)
                           - float(job.vals.get(key, 0.0))) > 1e-6)
        cost += REVERIFY_COST_MOVE * moves
        changes = sum(1 for r in target_rows
                      if bool(longs[r]) != bool(base_long[r]))
        cost += REVERIFY_COST_LONG * changes
        return cost

    def combo_valid(values, longs, changed_keys):
        """変更する境界と区間の順序・証拠ガードを満たすか。"""
        for r in target_rows:
            s, en = values.get((r, 3)), values.get((r, 4))
            for key in ((r, 3), (r, 4)):
                if key in changed_keys and values.get(key) is not None:
                    pos = values[key]
                    if pos < 0.0 or (D > 0.0 and pos > D + 1.0):
                        return False
            if s is None or en is None:
                continue
            if en < s:
                return False
            if (r, 3) in changed_keys or (r, 4) in changed_keys:
                if en - s < prof.min_end_len:
                    return False
            if r > 0:
                prev = values.get((r - 1, 4))
                if prev is not None and s < prev:
                    return False
            if r + 1 < N:
                nxt = values.get((r + 1, 3))
                if nxt is not None and en > nxt:
                    return False
        for key in changed_keys:
            original = float(job.vals.get(key, 0.0))
            info = next((c for c in pools[key]
                         if abs(c.pos - values[key]) <= 1e-6), None)
            if info is None:
                return False
            if info.evidence < prof.evidence_min:
                return False
            if key[1] == 3 and info.black <= 0.0:
                # 開始境界は黒フレームの裏付けを必須にする。
                return False
            if (abs(info.pos - original) > prof.max_weak_shift
                    and not (info.black > 0.0 and info.silence > 0.0)):
                return False
            orig_info = next(
                (c for c in pools[key] if abs(c.pos - original) <= 0.4),
                None)
            orig_ev = orig_info.evidence if orig_info is not None else 0.0
            if orig_ev > 0.0 and info.evidence < (
                    REVERIFY_EVIDENCE_KEEP_RATIO * orig_ev):
                return False
        return True

    # 現状のコスト（比較の基準）。制約違反でも基準として必ず計算する。
    baseline_values = _reverify_interval_values(job, {})
    cost_before = evaluate(baseline_values, list(base_long))
    # 以降の評価では長尺仮説を反映したリストを使う。
    def longs_for(choices):
        longs = list(base_long)
        for r, flag in choices.items():
            if 0 <= r < len(longs):
                longs[r] = flag
        return longs

    def changed_keys_for(values):
        return {key for key in keys
                if abs(values.get(key, 0.0)
                       - float(job.vals.get(key, 0.0))) > 1e-6}

    best = None          # (cost, values, long_choices)
    evaluated = []
    # 長尺仮説の組み合わせ
    rows_for_hyp = [r for r in target_rows if len(long_options[r]) > 1]
    hyp_combos = [{}]
    for r in rows_for_hyp:
        hyp_combos = [{**h, r: flag} for h in hyp_combos
                      for flag in long_options[r]]

    for long_choices in hyp_combos:
        longs = longs_for(long_choices)
        for combo in _product_shortlists(keys, shortlists):
            values = _reverify_interval_values(job, combo)
            changed_keys = changed_keys_for(values)
            if not combo_valid(values, longs, changed_keys):
                continue
            cost = evaluate(values, longs)
            entry = (cost, values, dict(long_choices))
            evaluated.append(entry)
            if best is None or cost < best[0] - 1e-9:
                best = entry

    if best is None:
        plan.error = "制約を満たす候補の組み合わせが見つかりませんでした"
        return plan

    # 次点は「実質的に別の配置」だけを比較する。数秒だけ違う候補は
    # 同じ境界とみなし、僅差判定で正しい修正を抑制しない。
    def _materially_different(entry):
        _cost, values, choices = entry
        for r in rows_for_hyp:
            if (bool(choices.get(r, base_long[r]))
                    != bool((best[2] or {}).get(r, base_long[r]))):
                return True
        return any(abs(values.get(key, 0.0)
                       - best[1].get(key, 0.0)) > 10.0 for key in keys)

    second_cost = None
    for entry in evaluated:
        if entry is best or not _materially_different(entry):
            continue
        if second_cost is None or entry[0] < second_cost:
            second_cost = entry[0]

    best_cost, best_values, best_long_choices = best
    baseline_long_full = list(base_long)
    baseline_ok = combo_valid(
        baseline_values, baseline_long_full, set())
    improvement = cost_before - best_cost
    margin = (second_cost - best_cost
              if second_cost is not None else float("inf"))
    best_long_changes = {r for r, flag in best_long_choices.items()
                         if bool(flag) != bool(base_long[r])}
    adopt = bool(
        baseline_ok
        and improvement >= REVERIFY_MIN_IMPROVEMENT
        and margin >= REVERIFY_MIN_MARGIN
        and (changed_keys_for(best_values) or best_long_changes))
    if not adopt:
        proposed_values = dict(baseline_values)
        best_long_choices = {r: bool(base_long[r]) for r in target_rows}
    else:
        proposed_values = dict(best_values)

    # 変更前後の統計（対象話と、間隔が変わる次話）。
    stat_rows = set(target_rows)
    stat_rows |= {r + 1 for r in target_rows if r + 1 < N}
    stat_rows |= {k[0] for k in keys}
    proposed_longs = list(base_long)
    for r, flag in best_long_choices.items():
        if 0 <= r < len(proposed_longs):
            proposed_longs[r] = bool(flag)
    before_stats = _reverify_stats(
        job, baseline_values, base_long, sorted(stat_rows), e)
    after_stats = _reverify_stats(
        job, proposed_values, proposed_longs, sorted(stat_rows), e)

    changed_keys = changed_keys_for(proposed_values)
    plan.original = {key: float(job.vals.get(key, 0.0)) for key in keys}
    plan.proposed = {key: float(proposed_values.get(
        key, job.vals.get(key, 0.0))) for key in keys}
    plan.proposed_long = {
        r: bool(proposed_longs[r]) for r in target_rows}
    plan.before = before_stats
    plan.after = after_stats
    plan.cost_before = cost_before
    plan.cost_after = best_cost if adopt else cost_before
    plan.fingerprint = _reverify_fingerprint(job, keys, e=e, p=p, skip=skip)

    # ---- 境界ごとの比較結果と理由 ----
    warnings = []
    for key in keys:
        pool = pools[key]
        original = float(job.vals.get(key, 0.0))
        proposed = float(proposed_values.get(key, original))
        changed = key in changed_keys
        anchor_reason = reverify_anchor_reason(job, key)
        anchor = bool(anchor_reason)
        chosen_info = next(
            (c for c in pool if abs(c.pos - proposed) <= 1e-6), None)
        orig_info = next(
            (c for c in pool if abs(c.pos - original) <= 0.4), None)
        reasons = []
        bwarnings = []
        if anchor:
            reasons.append(f"{anchor_reason}のため変更しません")
        elif changed:
            label = chosen_info.source_label if chosen_info else "検出候補"
            ev = chosen_info.evidence if chosen_info else 0.0
            reasons.append(f"{label}（証拠 {ev:.0f}）")
            if orig_info is not None and orig_info.score > 0.0 \
                    and chosen_info is not None:
                if chosen_info.score + 5.0 < orig_info.score:
                    bwarnings.append(
                        "現在位置より候補スコアが低いため、位置を確認してください")
            if abs(proposed - original) > 20.0:
                bwarnings.append(
                    f"現在位置から{abs(proposed - original):.0f}秒動きます")
        else:
            if orig_info is not None and orig_info.evidence > 0.0:
                reasons.append(
                    f"現在の境界を維持します（証拠 {orig_info.evidence:.0f}）")
            else:
                reasons.append("現在の境界を維持します")
        # 上位2候補のスコア差が小さい場合は判断材料として警告する。
        ranked = sorted(pool, key=lambda c: c.score, reverse=True)
        if len(ranked) >= 2 and abs(ranked[0].pos - ranked[1].pos) >= 2.0:
            if ranked[0].score - ranked[1].score <= 5.0:
                bwarnings.append(
                    "候補のスコア差が小さく、判断が難しい状態です")
        plan.boundaries[key] = ReverifyBoundaryPlan(
            key=key, label=_reverify_key_label(job, key),
            original=original, proposed=proposed, changed=changed,
            anchor=anchor, anchor_reason=anchor_reason,
            candidates=tuple(pool), reason=" / ".join(reasons),
            warnings=tuple(dict.fromkeys(bwarnings)))
        warnings.extend(bwarnings)

    # ---- 全体の説明（話長・間隔・長尺の変化） ----
    notes = []
    before_by_row = {s.row: s for s in before_stats}
    after_by_row = {s.row: s for s in after_stats}
    for r in target_rows:
        b, a = before_by_row.get(r), after_by_row.get(r)
        if b is None or a is None:
            continue
        if b.length is not None and a.length is not None \
                and abs(a.length - b.length) > 0.5:
            notes.append(
                f"{a.label} の長さ: {_fmt_span(b.length)} → "
                f"{_fmt_span(a.length)}")
        if b.gap_before is not None and a.gap_before is not None \
                and abs(a.gap_before - b.gap_before) > 0.5:
            notes.append(
                f"{a.label} の前話との間隔: {_fmt_span(b.gap_before)} → "
                f"{_fmt_span(a.gap_before)}")
        if bool(a.long_flag) != bool(b.long_flag):
            notes.append(
                f"{a.label} の長尺設定: "
                f"{'長尺' if b.long_flag else '通常'} → "
                f"{'長尺' if a.long_flag else '通常'}")
        if (not auto_long_allowed(r, N) and r not in long_user
                and a.length is not None and e > 0.0
                and a.length > ANOMALY_LONG_RATIO * e):
            warnings.append(
                f"{a.label} は実測が長尺相当ですが、中段話が長尺に"
                f"なることはないため長尺とは判定しません。"
                f"境界ずれとして確認してください")
    if adopt:
        notes.append(
            f"構成コスト {cost_before:.2f} → {best_cost:.2f}"
            f"（改善 {improvement:.2f}）")
    elif best_cost < cost_before - 1e-9:
        notes.append(
            "改善量または候補の優劣が十分でないため、"
            "現在の境界を維持します")
    else:
        notes.append("現在の境界が最も自然な配置です")
    if second_cost is not None and margin < REVERIFY_MIN_MARGIN:
        warnings.append(
            "候補の組み合わせが僅差のため、変更を提案しません")
    if not baseline_ok:
        warnings.append(
            "現在の区間は順序制約を満たしていないため、修正案は参考情報です")
    plan.notes = tuple(dict.fromkeys(notes))
    plan.warnings = tuple(dict.fromkeys(warnings))
    plan.fingerprint = _reverify_fingerprint(job, keys, e=e, p=p, skip=skip)
    return plan


def _product_shortlists(keys, shortlists):
    """各境界の候補から組み合わせを作る（件数は呼び出し側で制限済み）。"""
    combos = [{}]
    for key in keys:
        options = shortlists.get(key) or ()
        combos = [{**base, key: cand.pos}
                  for base in combos for cand in options]
        if len(combos) > REVERIFY_MAX_COMBOS * 4:
            # 安全弁。通常は組み合わせ数制限でここへ来ない。
            combos = combos[:REVERIFY_MAX_COMBOS * 4]
    return combos


def format_reverify_plan(plan):
    """確認ダイアログ用のテキストを生成する（純粋関数）。"""
    if plan is None:
        return ""
    lines = []
    if plan.error:
        lines.append(f"再検証できませんでした: {plan.error}")
        return "\n".join(lines)
    rows = ", ".join(s.label for s in plan.before if s.row in plan.rows)
    lines.append(f"対象: {rows or 'なし'}")
    lines.append(
        f"本編 {_fmt_span(plan.e)} / 周期 {_fmt_span(plan.p)}")
    lines.append("")
    for key in plan.keys:
        bp = plan.boundaries.get(key)
        if bp is None:
            continue
        state = "変更" if bp.changed else (
            "保護" if bp.anchor else "維持")
        delta = ""
        if bp.changed:
            delta = f"（{bp.delta:+.1f}秒）"
        lines.append(
            f"[{state}] {bp.label}: {fmt(bp.original)} → "
            f"{fmt(bp.proposed)}{delta}")
        lines.append(f"   根拠: {bp.reason}")
        for cand in bp.candidates[:REVERIFY_MAX_CANDIDATES]:
            mark = "★" if abs(cand.pos - bp.proposed) <= 1e-6 else " "
            lines.append(
                f"   {mark} {fmt(cand.pos)} 証拠 {cand.evidence:.0f}"
                f" / スコア {cand.score:.0f} / {cand.source_label}"
                f" [{cand.origin_label}]")
        for warning in bp.warnings:
            lines.append(f"   注意: {warning}")
    lines.append("")
    if plan.notes:
        lines.append("構成の変化:")
        lines.extend(f"  - {note}" for note in plan.notes)
    if plan.warnings:
        lines.append("")
        lines.append("注意:")
        lines.extend(f"  - {warning}" for warning in plan.warnings)
    if not plan.has_changes:
        lines.append("")
        lines.append("適用できる改善は見つかりませんでした。現在の境界を維持します。")
    return "\n".join(lines)


class LogoScanThread(QThread):
    """AT-Xロゴ検出をバックグラウンドで行うスレッド。

    検出は独立した処理で、終了しても境界位置は変わらない。結果は
    「AT-Xロゴ」の根拠としてスナップ候補へ追加されるだけ。
    """

    progress = Signal(int, int, str)   # (処理済み窓, 全窓, 境界ラベル)
    result = Signal(object, int)       # ({境界キー: [LogoSegment]}, 検出数)
    failed = Signal(str)

    def __init__(self, job, *, before=LOGO_SCAN_BEFORE, after=LOGO_SCAN_AFTER,
                 max_segments=LOGO_SCAN_MAX_SEGMENTS, detector=None,
                 skip_first=False, full=False, scan_range=None,
                 read_cache=True, gate_mode="off"):
        super().__init__()
        self.job = job
        self.before = float(before)
        self.after = float(after)
        self.max_segments = int(max_segments)
        self.detector = detector
        # 先頭話の開始は設定値のまま動かさないため、旧方式では走査しない。
        self.skip_first = bool(skip_first)
        # Trueなら動画全体（または指定範囲）を低負荷で走査し、ロゴ出現を
        # エピソード境界へ対応付ける。Falseは従来の境界周辺だけの走査。
        self.full = bool(full)
        self.scan_range = scan_range
        self.read_cache = bool(read_cache)
        # 自動補正の条件付き全体走査。"skip"は規則的なら全体走査を省略、
        # "log"は判定だけ記録して全体走査も実行（監査・較正用）、
        # "off"は従来どおり常に全体走査。手動再検出では使わない。
        self.gate_mode = str(gate_mode or "off").lower()
        self.gate = {}
        self.gate_hypotheses = {}
        self.effective_full = bool(full)
        self.result_sent = False
        self.failed_sent = False
        # 検出器の実測値（ffmpeg回数・フレーム数・処理時間）。完了後に
        # Job.logo_scan_info とログへ記録する。
        self.stats = {}
        self.elapsed = 0.0
        # 動画全体探索の対応付け結果（旧方式では空）。
        self.occurrences = []
        self.hypotheses = {}
        self.mapping = {}
        self.scan_stats = {}
        # 予期しない例外の詳細（どの窓で何が起きたか）。UIには出さず、
        # Job.logo_scan_info とログへ残して再現調査に使う。
        self.error_detail = ""

    def _on_full_progress(self, fraction, phase, hits):
        pct = max(0, min(100, int(round(float(fraction) * 100.0))))
        if phase == "cache":
            label = f"キャッシュ利用・検出 {int(hits)}件"
        elif phase == "refine":
            label = f"詳細解析 {pct}%"
        else:
            label = f"全体 {pct}%・検出 {int(hits)}フレーム"
        self.progress.emit(pct, 100, label)

    def _record_gate_event(self, event_type, outcome):
        """ゲート判定と結果を学習イベントとして記録する（失敗しても続行）。"""
        try:
            from logo_gate import append_gate_event
            append_gate_event({
                "title": getattr(self.job, "title", ""),
                "season": getattr(self.job, "season", None),
                "first": getattr(self.job, "first", None),
                "episodes": getattr(self.job, "N", None),
                "event_type": event_type,
                "mode": self.gate_mode,
                "decision": self.gate.get("decision"),
                "reasons": self.gate.get("reasons"),
                "features": self.gate.get("features"),
                "gate_seconds": self.gate.get("gate_seconds"),
                "outcome": outcome,
            })
        except Exception:  # noqa: BLE001 - 記録失敗で検出を止めない
            pass

    def _run_logo_gate(self, det, windows):
        """窓確認→（必要なら）周期確認→再確認を行い (判定, 結果) を返す。

        最初に全境界を確認すると、周期がずれた作品では無駄な確認を
        払ったうえで再確認も必要になる。序盤2境界だけ先に見て、
        見つからなければ広く探して周期を推定し、残りは補正後の
        位置で1回だけ確認する。ズレていない作品の確認回数は従来どおり。

        窓確認は境界ごとに独立した検出器で並列に行う（直列だと
        1境界ごとに粗走査＋詳細解析のffmpegシークを払い、11境界で
        1分前後かかっていた）。開始サムネイルでロゴ確認済みの境界は
        粗走査を省略し、サムネイル周辺だけ詳細解析してロゴ終了位置を
        測る。詳細解析で強いロゴが取れなければ通常の窓確認へ戻る。
        """
        import concurrent.futures

        from logo_gate import estimate_probe_layout, evaluate_logo_gate

        def strong(segs):
            return [seg for seg in (segs or ())
                    if float(getattr(seg, "confidence", 0.0)) >= 0.65]

        workers = _logo_gate_workers()
        thumb_reused = 0
        abort = threading.Event()

        def cancelled():
            return abort.is_set() or self.isInterruptionRequested()

        # 共有キャッシュ（参照画像・ジオメトリ・粗走査マッチャ）を
        # 先に温める。失敗してもワーカー側で個別に初期化される。
        prepare = getattr(det, "prepare_parallel", None)
        if prepare is not None:
            try:
                prepare(self.job.src)
            except Exception:  # noqa: BLE001 - 初期化はワーカー側でも可能
                LOGO_LOG.debug("logo gate prepare_parallel failed",
                               exc_info=True)

        def search_one(task):
            key, center, before, after, base, max_segments, use_thumb = task
            clone = getattr(base, "clone_for_worker", None)
            worker = clone() if clone is not None else base
            worker.cancel_check = cancelled
            try:
                if use_thumb:
                    hint = _thumbnail_gate_hint(self.job, key, center)
                    refine_at = getattr(worker, "refine_at", None)
                    if hint is not None and refine_at is not None:
                        thumb_time, scale = hint
                        segs = refine_at(self.job.src, thumb_time,
                                         scale=scale)
                        if strong(segs):
                            return key, segs, worker.stats, True
                        # サムネイル判定と食い違う場合は通常の窓確認へ
                        # 戻る（search が _seen_times をリセットする）。
                segs = worker.search(
                    self.job.src,
                    [(max(0.0, float(center) - before),
                      float(center) + after)],
                    max_segments=max_segments)
                return key, segs, worker.stats, False
            except BaseException:
                # 1件失敗したら残りのffmpegも止める（全体走査への
                # フォールバックや中止を待たせない）。
                abort.set()
                raise

        def run_batch(tasks, label, total, offset=0):
            """窓確認の束を並列実行し ({境界キー: 区間}, 再利用数) を返す。"""
            nonlocal thumb_reused
            results = {}
            if not tasks:
                return results
            done = int(offset)
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(workers, len(tasks)),
                    thread_name_prefix="logo-gate") as pool:
                futures = [pool.submit(search_one, task) for task in tasks]
                try:
                    for fut in concurrent.futures.as_completed(futures):
                        key, segs, stats, reused = fut.result()
                        # ワーカー側の実測値をメイン検出器へ合算する
                        # （elapsed は run() 側で壁時計に置き換わる）。
                        for name, value in (stats or {}).items():
                            if isinstance(value, (int, float)):
                                det.stats[name] = \
                                    det.stats.get(name, 0) + value
                        if segs:
                            results[key] = segs
                        if reused:
                            thumb_reused += 1
                        done += 1
                        self.progress.emit(done, total,
                                           f"{label} {done}/{total}")
                except BaseException:
                    abort.set()
                    for fut in futures:
                        fut.cancel()
                    raise
            return results

        def finish(gate, results):
            gate["workers"] = workers
            gate["thumb_reused"] = thumb_reused
            if thumb_reused:
                LOGO_LOG.info(
                    "logo gate thumbnail reuse: job=%s reused=%d/%d "
                    "workers=%d",
                    getattr(self.job, "title", ""), thumb_reused,
                    len(windows), workers)
            return gate, results

        def window_tasks(items, centers=None, base=None, before=None,
                         after=None, max_segments=None, use_thumb=True):
            return [
                (key,
                 float((centers or {}).get(key, self.job.vals[key])),
                 self.before if before is None else before,
                 self.after if after is None else after,
                 det if base is None else base,
                 self.max_segments if max_segments is None else max_segments,
                 use_thumb)
                for key, _w in items]

        results = {}
        first = windows[:2]
        results.update(run_batch(window_tasks(first), "窓確認",
                                 len(windows)))

        if len(first) == 2 and all(strong(results.get(key)) for key, _w in first):
            # 周期は合っている。残りの境界を通常どおり確認する。
            results.update(run_batch(window_tasks(windows[2:]), "窓確認",
                                     len(windows), offset=2))
            return finish(evaluate_logo_gate(self.job, windows, results),
                          results)

        if len(windows) < 3:
            return finish(evaluate_logo_gate(self.job, windows, results),
                          results)

        # 序盤で見つからない場合は周期の系統的なずれを疑い、広く探す。
        # 粗い走査は低fps・低解像度にして読み込み量を抑える。
        from logo_detection import LogoDetector
        probe_det = LogoDetector(coarse_fps=1.0, coarse_width=160,
                                 fine_width=320)
        probe_prepare = getattr(probe_det, "prepare_parallel", None)
        if probe_prepare is not None:
            try:
                probe_prepare(self.job.src)
            except Exception:  # noqa: BLE001 - ワーカー側でも初期化可能
                LOGO_LOG.debug("logo gate probe prepare failed",
                               exc_info=True)
        probe_results = run_batch(
            window_tasks(first, base=probe_det, before=240.0, after=30.0,
                         max_segments=8, use_thumb=False),
            "周期確認", len(first))
        # run_batch は空の結果を落とすため、見つからなかった境界も
        # estimate_probe_layout が扱えるよう空リストで補う。
        for key, _w in first:
            probe_results.setdefault(key, [])

        def _seg_summary(segs):
            return ",".join(
                f"{float(seg.start):.1f}-{float(seg.end):.1f}"
                f"/c{float(seg.confidence):.2f}"
                for seg in (segs or ())) or "-"

        # probe_failed の原因（見つからない／弱い／区間長が外れる／
        # 周期が合わない）を後から追えるよう、序盤の結果を残す。
        LOGO_LOG.info(
            "logo gate probe detail: job=%s first=%s probe=%s",
            getattr(self.job, "title", ""),
            {key[0] + 1: _seg_summary(results.get(key))
             for key, _w in first},
            {key[0] + 1: _seg_summary(probe_results.get(key))
             for key, _w in first})
        layout = estimate_probe_layout(self.job, probe_results)
        if layout is None:
            gate = evaluate_logo_gate(self.job, windows, results)
            gate["decision"] = "full"
            gate["reasons"] = list(gate.get("reasons") or ()) + ["probe_failed"]
            return finish(gate, results)

        estimated = layout["estimated_starts"]
        recheck_results = {}
        recheck_items = []
        for key, _w in windows:
            if key in probe_results and strong(probe_results[key]):
                # 周期確認で見つけた区間を再利用し、読み直さない。
                best = max(strong(probe_results[key]),
                           key=lambda seg: float(seg.confidence))
                recheck_results[key] = [best]
            else:
                recheck_items.append((key, _w))
        recheck_results.update(run_batch(
            window_tasks(recheck_items, centers=estimated),
            "再確認", len(windows),
            offset=len(windows) - len(recheck_items)))
        gate = evaluate_logo_gate(
            self.job, windows, recheck_results, predicted_starts=estimated)
        gate["probe"] = {
            "period": layout["period"],
            "predicted_period": layout["predicted_period"],
            "base_row": layout["base_row"],
        }
        if gate.get("decision") == "skip":
            # Snapperの探索中心を補正後の開始位置へ移す。
            self.gate_hypotheses = {}
            for key, segs in recheck_results.items():
                seg = max(segs, key=lambda x: float(x.confidence))
                position = float(seg.end) + 2.5
                existing = float(self.job.vals.get(key, 0.0) or 0.0)
                self.gate_hypotheses[key] = {
                    "position": position,
                    "kind": "gate_probe",
                    "row": int(key[0]),
                    "col": int(key[1]),
                    "existing": existing,
                    "delta": position - existing,
                    "logo_start": float(seg.start),
                    "logo_end": float(seg.end),
                    "peak_time": float(seg.peak.time),
                    "similarity": float(seg.similarity),
                    "confidence": float(seg.confidence),
                    "occurrence": -1,
                    "lead_prior": 2.5,
                }
            return finish(gate, recheck_results)
        return finish(gate, results)

    def run(self):
        t0 = time.monotonic()
        try:
            from logo_detection import LogoDetector
            det = self.detector if self.detector is not None else LogoDetector()
            det.cancel_check = self.isInterruptionRequested
            if self.full:
                results = None
                if self.gate_mode in ("skip", "log") and self.scan_range is None:
                    # 条件付き全体走査: E02以降の予測開始位置±12秒だけを
                    # 先に確認し、規則的レイアウトで説明できれば全体走査を
                    # 省略する。説明できなければ全体走査へ進み、Snapperは
                    # 最後に1回だけ実行される（従来の流れのまま）。
                    gate_t0 = time.monotonic()
                    try:
                        windows = logo_scan_windows(self.job, skip_first=True)
                        self.gate, gate_results = self._run_logo_gate(
                            det, windows)
                    except Exception as ex:  # noqa: BLE001
                        if type(ex).__name__ == "DetectionCancelled":
                            raise
                        LOGO_LOG.exception(
                            "logo gate failed; falling back to full scan: "
                            "job=%s", getattr(self.job, "title", ""))
                        self.gate = {"decision": "abstain",
                                     "reasons": ["gate_error"],
                                     "features": {}}
                        gate_results = None
                    self.gate["mode"] = self.gate_mode
                    self.gate["gate_seconds"] = time.monotonic() - gate_t0
                    LOGO_LOG.info(
                        "logo gate: job=%s mode=%s decision=%s reasons=%s "
                        "gate_seconds=%.2f",
                        getattr(self.job, "title", ""), self.gate_mode,
                        self.gate.get("decision"),
                        ",".join(self.gate.get("reasons") or ()),
                        self.gate["gate_seconds"])
                    # 全体走査は長いため、判定直後にまず記録する。
                    # 中止・失敗しても判定理由と特徴量が残る。
                    self._record_gate_event(
                        "decision", {"verified": False, "pending": True})
                    if (self.gate_mode == "skip"
                            and self.gate.get("decision") == "skip"
                            and gate_results is not None):
                        self.effective_full = False
                        self.mapping = {}
                        self.occurrences = []
                        self.hypotheses = dict(self.gate_hypotheses)
                        self.scan_stats = {
                            "gate_seconds": self.gate["gate_seconds"]}
                        results = gate_results
                        self._record_gate_event(
                            "outcome", {"verified": False})
                if results is None:
                    # 動画全体を低負荷で走査し、ロゴ出現を求める。
                    # 境界値は変更せず、対応付いた出現を Snapper の
                    # 検索中心・候補根拠として渡す。
                    self.effective_full = True
                    if self.gate:
                        # ゲートの「窓確認/周期確認 100%」表示が全体
                        # 走査の最初の進捗まで残ると止まって見えるため、
                        # 全体走査へ切り替わったことを先に表示する。
                        self.progress.emit(0, 100, "全体走査")
                    self.mapping = run_logo_full_scan(
                        self.job, detector=det, scan_range=self.scan_range,
                        on_progress=self._on_full_progress,
                        read_cache=self.read_cache)
                    self.occurrences = list(
                        self.mapping.get("occurrences") or ())
                    self.hypotheses = dict(
                        self.mapping.get("hypotheses") or {})
                    self.scan_stats = dict(self.mapping.get("stats") or {})
                    results = dict(self.mapping.get("assigned") or {})
                    if self.gate:
                        extra = int(self.mapping.get("extra_count", 0) or 0)
                        missing = len(self.mapping.get("missing_keys") or ())
                        self._record_gate_event("outcome", {
                            "verified": True,
                            "matched": int(
                                self.mapping.get("matched_count", 0) or 0),
                            "extra": extra,
                            "missing": missing,
                            "weak": int(self.mapping.get("weak_count", 0) or 0),
                            "cache_hit": bool(
                                (self.mapping.get("cache") or {}).get("hit")),
                            # logモードで「省略できたはずなのに全体走査で
                            # 余分・欠落が見つかった」= 誤省略候補。
                            "false_skip_candidate": bool(
                                self.gate.get("decision") == "skip"
                                and (extra > 0 or missing > 0)),
                        })
            else:
                def on_window(i, total, key):
                    self.progress.emit(i, total, f"{key[0] + 1}話")

                results = run_logo_scan(
                    self.job, detector=det, before=self.before,
                    after=self.after, max_segments=self.max_segments,
                    on_window=on_window, skip_first=self.skip_first)
        except Exception as ex:  # noqa: BLE001
            self.elapsed = time.monotonic() - t0
            if type(ex).__name__ == "DetectionCancelled":
                return
            import traceback
            self.error_detail = traceback.format_exc()
            LOGO_LOG.exception(
                "logo scan failed: job=%s elapsed=%.2fs",
                getattr(self.job, "title", ""), self.elapsed)
            self.failed_sent = True
            self.failed.emit(f"{type(ex).__name__}: {ex}")
            return
        self.elapsed = time.monotonic() - t0
        if det is not None:
            self.stats = dict(getattr(det, "stats", {}) or {})
        self.stats["elapsed"] = self.elapsed
        self.result_sent = True
        self.result.emit(results, len(results))


class ThumbnailLogoProbeThread(QThread):
    """開始サムネイル周辺の短い範囲だけを追加解析するスレッド。

    通常のロゴ検出（境界の前後12秒）でもロゴが見つからなかった境界に
    ついて、サムネイル時刻の前後を少し広く・細かく調べる。結果は診断と、
    整合が確認できた場合のスナップ候補追加にだけ使う。このスレッド
    だけでは境界位置を変更しない。
    """

    result = Signal(int, object)       # (行, [LogoSegment])
    failed = Signal(int, str)          # (行, message)

    def __init__(self, job, row, window, detector=None):
        super().__init__()
        self.job = job
        self.row = int(row)
        self.window = (float(window[0]), float(window[1]))
        self.detector = detector
        self.stats = {}
        self.elapsed = 0.0
        self.result_sent = False
        self.failed_sent = False

    def run(self):
        t0 = time.monotonic()
        det = self.detector
        try:
            if det is None:
                from logo_detection import LogoDetector
                det = LogoDetector(
                    coarse_fps=THUMB_LOGO_PROBE_FPS,
                    coarse_width=THUMB_LOGO_PROBE_WIDTH)
            det.cancel_check = self.isInterruptionRequested
            segs = det.search(self.job.src, [self.window],
                              max_segments=2)
        except Exception as ex:  # noqa: BLE001
            self.elapsed = time.monotonic() - t0
            if type(ex).__name__ == "DetectionCancelled":
                return
            self.failed_sent = True
            self.failed.emit(self.row, f"{type(ex).__name__}: {ex}")
            return
        self.elapsed = time.monotonic() - t0
        if det is not None:
            self.stats = dict(getattr(det, "stats", {}) or {})
        self.stats["elapsed"] = self.elapsed
        self.result_sent = True
        self.result.emit(self.row, segs)


def sanitize_middle_end(row, last_row, start, end, exp, episode_len):
    """中段話の終了境界がアニメとしてあり得ない長さなら予測位置へ戻す。

    中段話は長尺にも短尺にもならない。検出結果が本編の長さの
    0.55倍未満か1.45倍超なら境界ミスなので、探索中心（ロゴ列から
    導いた終了推定など）が妥当な範囲にある場合だけそちらを採用する。
    先頭話と最終話は長尺があり得るため対象外。
    """
    if end is None or start is None or not episode_len:
        return end
    if row <= 0 or row >= last_row:
        return end
    length = float(end) - float(start)
    if 0.55 * episode_len <= length <= 1.45 * episode_len:
        return end
    exp_length = float(exp) - float(start)
    if 0.55 * episode_len <= exp_length <= 1.45 * episode_len:
        return float(exp)
    # 探索中心まで外れている場合は「開始＋本編の長さ」を候補として
    # 採用する。あり得ない長さのまま残すより、後で候補から直せる。
    return float(start) + float(episode_len)


class Snapper(QThread):
    """境界候補の検出・収集をバックグラウンドで行うスレッド。"""

    progress = Signal(int, str)
    result = Signal(list, int)
    cancelled = Signal()
    # 予期しない例外で解析を継続できなかったときの通知。GUI側はこれを受けて
    # 「補正中」のロックを必ず解除する（resultは送らない）。
    failed = Signal(str)
    # 境界ごとの途中経過。UIスレッド側で受け取り、確定した位置だけを
    # Job・画面へ順次反映する（解析アルゴリズム自体は変更しない）。
    boundary_started = Signal(int, int)        # (行, 列) この境界の解析を開始
    boundary = Signal(int, int, float)         # (行, 列, 確定位置) 位置が確定
    boundary_done = Signal(int, int)           # (行, 列) 解析終了（未検出を含む）
    # この境界で実際に見つかったスナップ候補（BoundaryCandidateのリスト）。
    # タイムラインのドラッグ時に、新たな検出をせずこの結果を再利用する。
    boundary_candidates = Signal(int, int, object)

    def __init__(self, src, bounds, dur, *, prev_end=None, manual=None,
                 expected=None, locked=None, profile=None,
                 collect_only=False, episode_len=0.0, excluded=None,
                 scan_range=None, logo_candidates=None,
                 thumbnail_support=None, logo_expected=None,
                 long_rows=None):
        super().__init__()
        self.src, self.bounds, self.dur = src, bounds, dur   # bounds=[(row, col, t)] 行順・開始→終了
        # 検出条件はプロファイル単位で保持する。未指定なら既定値を使う。
        # ロゴ候補が無ければ従来と同じ候補評価になる。
        self.profile = profile if profile is not None else SnapperProfile()
        # AT-Xロゴ検出の結果（境界キー -> [(ロゴ終了位置, 信頼度), ...]）。
        # Snapperが直後の黒区間へ割り当て、profile.logo_weight で採点に
        # 寄与する。ロゴ単独では EVIDENCE_MIN を満たさない。
        self.logo_candidates = {
            key: [(float(pos), float(conf)) for pos, conf in items]
            for key, items in (logo_candidates or {}).items()
            if items}
        # 開始サムネイルでもロゴを確認できた境界（キー -> [(位置, 信頼度)]）。
        # 既存の境界候補に支持加点するだけで、新しい候補位置は作らない。
        self.thumbnail_support = {
            key: [(float(pos), float(conf)) for pos, conf in items]
            for key, items in (thumbnail_support or {}).items()
            if items}
        # ロゴ主軸探索の検索中心（境界キー -> 推定境界秒）。ロゴ出現から
        # 推定した位置を、Snapperの探索窓・予測近さの基準に使う。
        # 値が無い境界は従来どおり expected / 現在値で探索する。
        self.logo_expected = {
            key: float(pos) for key, pos in (logo_expected or {}).items()
            if pos is not None}
        # Phase 2の局所再検証では、結果を確定せず候補だけを収集する。
        # 既定のFalseでは従来の検出経路（find/find_near）をそのまま使う。
        self.collect_only = bool(collect_only)
        # 先送り収集の範囲を1話分に合わせるための本編長（0なら既定上限）。
        self.episode_len = float(episode_len or 0.0)
        # 長尺と分かっている行。終了が通常話の長さで確定したら棄却する。
        self.long_rows = {int(r) for r in (long_rows or ())}
        # 部分再検証（長尺変更後の「変更した話以降」）では、先頭境界の
        # 直前の確定位置を prev_end として渡す。None なら先頭から全区間。
        self.initial_prev_end = prev_end
        # 手動修正された境界。明確な根拠がない限り位置を維持する。
        self.manual = set(manual or ())
        # ユーザーが固定した境界。解析そのものを行わず、現在値を維持する。
        self.locked = set(locked or ())
        # 自動検出の対象外にした境界。固定と同様に解析せず、現在値を
        # 前後の境界を評価する基準としてだけ使う。手動編集はGUI側の
        # 別経路（ドラッグ・表入力）で行うため、ここでは常に「解析しない」。
        self.excluded = set(excluded or ())
        # 指定範囲スキャン。None なら動画全体（従来動作）。指定時は
        # ffmpegへ要求する範囲と採用位置をこの範囲内に制限する。
        self.scan_range = self._normalize_scan_range(scan_range, dur)
        # 設定値から計算した予測位置。bounds の t は画面上の現在値であり、
        # 予測と現在値を分けることで過去の検出誤差を後続へ累積させない。
        self.expected = dict(expected or {})
        self.jumps = []                       # [(row, 予測位置とのズレ秒)]
        # 補正前後の比較用: 画面上の値(t)から確定値へ動かした量。
        self.corrections = []                 # [(row, col, 変化秒)]
        self.cache = {}                       # 映像の粗い検索 {区切り番号: 黒のリスト}
        self.acache = {}                      # 音声の無音検索 {区切り番号: 無音のリスト}
        self.scache = {}                      # 場面転換の検索 {(開始, 終了): 時刻リスト}
        self.lcache = {}                      # 音声レベルの検索 {(時刻, 半径): (前, 後)}
        self.bcache = {}                      # 黒フレーム近傍の検索 {(時刻, 列): 区間}
        self.stats = {"audio": 0, "coarse": 0, "full": 0}
        self.elapsed = 0.0
        # 今の境界で「近傍に何らかの根拠があったか」。find_forward を
        # むやみに広い範囲へ広げないための判定に使う。
        self._near_evidence = False
        self._current_row = -1
        self._current_col = -1
        self._current_existing = None
        # 直近の境界評価で作った候補。確定通知と一緒にUIへ公開する。
        self._last_candidates = []
        # 診断情報（境界ごとの予測・候補・探索範囲・採否理由）。
        # シグナルやUIには流さず、完了時にJob.snap_reportへ保存する。
        self.decisions = []
        self._search_attempts = []
        self._last_exclusions = []
        self._last_candidate_diags = []
        self._last_decision_reason = ""
        self._find_source = None
        self._find_reason = None
        # ロゴ候補の採用・寄与をログへ出すための記録（同じ候補の重複出力を防ぐ）。
        self._logo_logged = set()
        self._last_row = max((r for r, _c, _t in bounds), default=-1)
        self._cancelled = False
        # スレッド終了時に「result/failedのどちらを送ったか」をGUI側が判定する。
        # resultのqueued通知よりfinishedが先に届いても、誤って失敗扱いにしない。
        self.result_sent = False
        self.failed_sent = False
        # キャンセル時は部分結果を確定せず破棄できるよう、GUI側が判定する。
        self.cancelled_sent = False
        # プロセス管理用
        self._processes = set()               # 実行中のsubprocessを追跡（set for O(1) removal）
        self._proc_lock = threading.Lock()   # 競合防止用ロック
        self._stopping = set()               # 停止中のプロセスを追跡
        self._shutdown_mode = False          # 完全停止モード（新規プロセス追加を拒否）

    @staticmethod
    def _normalize_scan_range(scan_range, dur):
        """指定範囲を (開始秒, 終了秒) に正規化する。無効なら None（全体）。"""
        return normalize_scan_range(scan_range, dur)

    def _clip_scan_range(self, lo, hi):
        """メディア解析を要求する範囲を、指定範囲内へ切り詰める。

        scan_range が None のときは、従来どおり 0..dur に収めるだけ。
        """
        lo = max(float(lo), 0.0)
        hi = min(float(hi), self.dur)
        if self.scan_range is not None:
            lo = max(lo, self.scan_range[0])
            hi = min(hi, self.scan_range[1])
        return lo, hi

    def _clamp_result(self, t):
        """検出した境界位置を、指定範囲の外へ出さない。"""
        if t is None or self.scan_range is None:
            return t
        return min(max(float(t), self.scan_range[0]), self.scan_range[1])

    def _search_exp(self, row, col, t):
        """探索の中心（予測位置）を返す。

        ロゴ主軸探索で対応付いた境界は、ロゴ出現から推定した位置を
        優先する。無い場合は従来どおり設定値由来の expected、次に現在値。
        先頭話の開始だけは設定値（先頭スキップ）を尊重する。
        """
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            return float(t)
        pos = self.logo_expected.get((row, col))
        if pos is None:
            pos = self.expected.get((row, col), t)
        return float(pos)

    def requestCancel(self):
        """キャンセル要求を送る（協調的停止）"""
        self._cancelled = True
        self.requestInterruption()
        # 実行中のプロセスに停止要求を送る（ロック外でterminate）
        procs_to_stop = []
        with self._proc_lock:
            procs_to_stop = [p for p in self._processes if p.poll() is None]
        for proc in procs_to_stop:
            self._terminate_process(proc)

    def _add_process(self, proc):
        """追跡対象のプロセスを追加。キャンセル状態を確認し、必要なら停止する。"""
        should_skip = False
        with self._proc_lock:
            # シャットダウンモード、キャンセル状態、または停止中の場合は追加せず、ロック解放後に停止する
            if self._shutdown_mode or self._cancelled or self.isInterruptionRequested() or proc in self._stopping:
                should_skip = True
            else:
                self._processes.add(proc)
                return True

        # ロック外でプロセス停止処理を行う（ブロック防止）
        if should_skip:
            self._terminate_process(proc)
            return False
        return True

    def _remove_process(self, proc):
        """追跡対象のプロセスを除外"""
        with self._proc_lock:
            self._processes.discard(proc)
            # 停止中のセットからも除外
            self._stopping.discard(proc)

    def _terminate_process(self, proc):
        """単一のプロセスをterminate/wait/killで停止して回収する（ロック外で呼ぶ想定）"""
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            except Exception:
                pass

    def _stop_all_processes(self):
        """全ての実行中プロセスを停止・回収。ロック外でのwait()を避ける。"""
        procs_to_stop = []
        # ロック内で短時間の処理だけ行い、ロック外でstop処理を行く
        with self._proc_lock:
            # シャットダウンモードを有効化（新規プロセス追加を拒否）
            self._shutdown_mode = True
            # 停止中のプロセスとしてマーク
            for proc in list(self._processes):
                if proc.poll() is None:
                    self._stopping.add(proc)
            # 停止対象のプロセスリストを取得
            procs_to_stop = list(self._stopping)

        # ロック外でプロセスの停止処理を行う
        for proc in procs_to_stop:
            self._terminate_process(proc)

        # 最後に全体のクリーンアップ
        with self._proc_lock:
            self._processes.clear()
            self._stopping.clear()

    # ---------- 映像(黒フレーム) ----------
    def scan(self, exp, w, coarse=False, hw=False):
        """黒フレーム検出用のffmpeg実行（キャンセル対応）"""
        if self._cancelled or self.isInterruptionRequested():
            return []
        lo = max(0.0, exp - w)
        span = w * 2
        if self.scan_range is not None:
            # 指定範囲スキャンでは、範囲外のフレームを読まない。
            lo = max(lo, self.scan_range[0])
            hi = min(exp + w, self.scan_range[1])
            span = hi - lo
            if span <= 1e-3:
                return []
        cmd = ["ffmpeg", "-hide_banner", "-nostats"]
        if coarse:                      # キーフレームだけ読むので桁違いに速い(位置は粗い)
            cmd += ["-skip_frame", "nokey"]
        elif hw:                        # 長い範囲の全フレーム読みはGPUデコードを試す
            cmd += ["-hwaccel", "cuda"]
        cmd += ["-ss", f"{lo:.3f}", "-t", f"{span:.3f}", "-i", str(self.src), "-an",
                "-vf", self.profile.blackdetect, "-f", "null", "-"]

        # stdoutは不要なのでDEVNULL、stderrのみPIPE
        # stdout=DEVNULL でPIPEデッドロックを回避
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace")
        if not self._add_process(proc):
            # キャンセル中だったのでプロセスを停止して空リストを返す
            return []

        try:
            # キャンセルチェックをしながら待機
            while proc.poll() is None:
                if self._cancelled or self.isInterruptionRequested():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    return []
                time.sleep(0.05)

            # プロセス終了後、stderrを取得
            # communicate()はブロックせず（process終了済みなので）
            _, stderr = proc.communicate()

            if hw and proc.returncode != 0:    # GPUデコードが使えなければCPUでやり直す
                return self.scan(exp, w, False, False)
            return [(lo + float(m.group(1)), lo + float(m.group(2)), float(m.group(3)))
                    for m in BLACK_RE.finditer(stderr)]
        finally:
            self._remove_process(proc)

    def chunk(self, i):
        if i not in self.cache:
            chunk, overlap = self.profile.video_chunk, self.profile.video_overlap
            half = (chunk + overlap) / 2
            self.cache[i] = self.scan(i * chunk + half, half, coarse=True)
        return self.cache[i]

    def coarse_range(self, lo, hi):
        # 並列化：chunk単位で探索
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
            if hi < lo:
                return []
        chunk = self.profile.video_chunk
        indices = list(range(int(max(lo, 0) // chunk), int(hi // chunk) + 1))
        todo = [i for i in indices if i not in self.cache]
        if todo:
            import concurrent.futures, threading
            workers = min(4, (os.cpu_count() or 4))
            lock = threading.Lock()
            def ensure_chunk(i):
                # chunk()はスレッド非安全なのでロック
                with lock:
                    return self.chunk(i)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(ensure_chunk, todo))
        allc = []
        for i in indices:
            allc += self.cache[i]
        merged = []
        for c in sorted(allc):          # 区切りの重なりで二重に出た黒を1つにまとめる
            if merged and c[0] - merged[-1][0] < self.profile.coarse_merge_tol:
                if c[2] > merged[-1][2]:
                    merged[-1] = c
            else:
                merged.append(c)
        return [c for c in merged if c[1] >= lo and c[0] <= hi]

    # ---------- 音声(無音) ----------
    def achunk(self, i):
        """音声の無音検出（キャンセル対応）"""
        if i not in self.acache:
            # キャンセルチェック
            if self._cancelled or self.isInterruptionRequested():
                self.acache[i] = []
                return self.acache[i]

            lo = i * self.profile.audio_chunk
            length = self.profile.audio_chunk + self.profile.audio_overlap
            cmd = [
                "ffmpeg", "-hide_banner", "-nostats", "-vn",
                "-ss", f"{lo:.3f}", "-t", f"{length:.1f}",
                "-i", str(self.src), "-map", "0:a:0", "-af", self.profile.silencedetect,
                "-f", "null", "-"
            ]

            # stdoutは不要なのでDEVNULL、stderrのみPIPE
            # stdout=DEVNULL でPIPEデッドロックを回避
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
            if not self._add_process(proc):
                # キャンセル中だったのでプロセスを停止して空リストを返す
                self.acache[i] = []
                return self.acache[i]

            try:
                # キャンセルチェックをしながら待機
                while proc.poll() is None:
                    if self._cancelled or self.isInterruptionRequested():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        self.acache[i] = []
                        return self.acache[i]
                    time.sleep(0.05)

                # プロセス終了後、stderrを取得
                # communicate()はブロックせず（process終了済みなので）
                _, stderr = proc.communicate()

                out, start = [], None
                for line in stderr.splitlines():
                    m = SIL_RE_S.search(line)
                    if m:
                        start = max(float(m.group(1)), 0.0)
                        continue
                    m = SIL_RE_E.search(line)
                    if m and start is not None:
                        out.append((lo + start, lo + float(m.group(1))))
                        start = None
                if start is not None:       # 区切りの終わりまで無音が続いた場合
                    out.append((lo + start, lo + length))
                self.acache[i] = out
            finally:
                self._remove_process(proc)
        return self.acache[i]

    def silences(self, lo, hi):
        """[lo, hi] に重なる音声チャンクだけを読み、無音区間を返す。

        必要なチャンクは `achunk()` が初回だけffmpegを起動してキャッシュする。
        全ファイルの先読みは行わない。
        並列化: achunk()を4スレッドまで同時に呼ぶ
        """
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
            if hi < lo:
                return []
        ach = self.profile.audio_chunk
        indices = list(range(int(max(lo, 0) // ach), int(hi // ach) + 1))
        todo = [i for i in indices if i not in self.acache]
        if todo:
            import concurrent.futures, threading, os
            workers = min(4, (os.cpu_count() or 4))
            lock = threading.Lock()
            def ensure_achunk(i):
                with lock:
                    return self.achunk(i)
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(ensure_achunk, todo))
        allc = []
        for i in indices:
            if i * ach > self.dur:
                break
            allc += self.acache[i]
        merged = []
        for s_, e_ in sorted(allc):     # 区切りの重なり部分を1つの無音にまとめる
            if merged and s_ <= merged[-1][1] + self.profile.silence_merge_tol:
                merged[-1][1] = max(merged[-1][1], e_)
            else:
                merged.append([s_, e_])
        return [(a, b, b - a) for a, b in merged if b >= lo and a <= hi]

    def black_near_info(self, t, col):
        """候補の前後を全フレームで読み、最寄りの黒フレーム区間を返す。

        Returns:
            (黒の開始, 黒の終了, 長さ)。裏付けが無ければ None。
        """
        key = (round(t, 1), col)
        if key in self.bcache:
            return self.bcache[key]
        fine = self.scan(t, self.profile.fine_scan_radius, False)
        if col == 3:
            c = [x for x in fine if abs(x[1] - t) <= self.profile.black_end_tol]
            pick = lambda x: abs(x[1] - t)
        else:
            c = [x for x in fine if abs(x[0] - t) <= self.profile.black_start_tol]
            pick = lambda x: abs(x[0] - t)
        info = min(c, key=pick) if c else None
        self.bcache[key] = info
        return info

    def black_near(self, t, col):
        """候補の前後だけ映像を読み、黒フレームで裏付けが取れれば正確な位置を返す"""
        info = self.black_near_info(t, col)
        if info is None:
            return None
        return info[1] if col == 3 else info[0]

    def logo_black_info(self, anchor):
        """ロゴ終了（＝直後の黒区間の開始）の直後だけを全フレームで確認する。

        粗いキーフレーム走査は3秒程度の短い黒を見落とすことがある。
        ±60秒の全フレーム確認は重いため、ロゴがある境界ではアンカー
        周辺の数秒だけを読み、直後の黒区間 (start, end, dur) を返す。
        """
        key = ("logo", round(float(anchor), 1))
        if key in self.bcache:
            return self.bcache[key]
        # [anchor-2秒, anchor+10秒] を全フレームで読む。ロゴ直後の黒は
        # 数秒で終わるが、長めの黒も捉えられる範囲にする。
        fine = self.scan(float(anchor) + 4.0, 6.0, False)
        tol = self.profile.logo_black_anchor_tol
        matches = [x for x in fine
                   if abs(float(x[0]) - float(anchor)) <= tol]
        info = (min(matches, key=lambda x: abs(float(x[0]) - float(anchor)))
                if matches else None)
        self.bcache[key] = info
        return info

    # ---------- 境界候補の評価 ----------
    def _capture(self, cmd, *, use_stdout=False):
        """補助解析用のffmpeg実行。キャンセルとプロセス回収を共通化する。

        ffmpegのログはパイプではなく一時ファイルへ出す。astatsやscdetは
        1フレームごとに多数の行を出力するため、パイプを読まずに待つと
        バッファ詰まりで止まることがある。
        """
        if self._cancelled or self.isInterruptionRequested():
            return None
        sink = tempfile.TemporaryFile(mode="w+", encoding="utf-8",
                                      errors="replace")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=sink if use_stdout else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL if use_stdout else sink)
            if not self._add_process(proc):
                return None
            try:
                while proc.poll() is None:
                    if self._cancelled or self.isInterruptionRequested():
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        return None
                    time.sleep(0.05)
                proc.wait()
                if proc.returncode != 0:
                    return None
                sink.seek(0)
                return sink.read()
            finally:
                self._remove_process(proc)
        finally:
            sink.close()

    def scene_changes(self, lo, hi):
        """[lo, hi] の映像から場面転換（ハードカット）の時刻を返す。

        黒フレームが取れない境界でも、映像が切り替わる位置を裏付けに
        使えるようにする。結果は範囲単位でキャッシュする。
        """
        lo = max(float(lo), 0.0)
        hi = min(float(hi), self.dur)
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
        if hi - lo < self.profile.scene_min_span:
            return []
        key = (round(lo, 1), round(hi, 1))
        if key in self.scache:
            return self.scache[key]
        cmd = ["ffmpeg", "-hide_banner", "-nostats",
               "-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}",
               "-i", str(self.src), "-an", "-vf", self.profile.scdet,
               "-f", "null", "-"]
        text = self._capture(cmd) or ""
        out = []
        for m in re.finditer(r"lavfi\.scd\.time:\s*([\d.]+)", text):
            t = lo + float(m.group(1))
            if lo - self.profile.scene_boundary_tol <= t <= hi + self.profile.scene_boundary_tol:
                out.append(t)
        self.scache[key] = out
        return out

    def audio_levels(self, t, radius=None):
        """t の前後 radius 秒の平均音声レベル(dB)を返す。無音の有無だけでなく
        音声が「始まる/終わる」変化も境界の根拠に使う。"""
        if radius is None:
            radius = self.profile.audio_radius
        lo = max(float(t) - radius, 0.0)
        hi = min(float(t) + radius, self.dur)
        if self.scan_range is not None:
            lo, hi = self._clip_scan_range(lo, hi)
        if hi - lo < self.profile.audio_min_span:
            return None
        key = (round(t * 10), round(radius * 10))
        if key in self.lcache:
            return self.lcache[key]
        # astatsのメタデータは1音声フレームごとに出力されるため、パイプが
        # 詰まらないよう一時ファイルへ書き出してから読む。
        fd, path = tempfile.mkstemp(prefix="atx_astats_", suffix=".txt")
        os.close(fd)
        text = None
        try:
            cmd = ["ffmpeg", "-hide_banner", "-nostats",
                   "-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}",
                   "-i", str(self.src), "-map", "0:a:0",
                   "-af", (f"{self.profile.astats_filter},"
                           "ametadata=mode=print:"
                           "key=lavfi.astats.Overall.RMS_level:"
                           f"file={path}"),
                   "-f", "null", "-"]
            if self._capture(cmd, use_stdout=True) is not None:
                try:
                    text = Path(path).read_text(encoding="utf-8",
                                                errors="replace")
                except OSError:
                    text = None
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        result = None
        if text:
            times, levels, cur = [], [], None
            for line in text.splitlines():
                if line.startswith("frame:"):
                    m = re.search(r"pts_time:([\d.]+)", line)
                    cur = lo + float(m.group(1)) if m else None
                elif cur is not None and "lavfi.astats.Overall.RMS_level=" in line:
                    m = re.search(r"=\s*(-?[\d.]+|-?inf|nan)", line, re.I)
                    if m:
                        val = m.group(1).lower()
                        if val.endswith("inf"):
                            v = -120.0
                        elif val == "nan":
                            v = None
                        else:
                            v = float(val)
                        if v is not None and math.isfinite(v):
                            times.append(cur)
                            levels.append(v)
                    cur = None
            mid = (lo + hi) / 2.0
            margin = self.profile.audio_mid_margin
            before = [v for tt, v in zip(times, levels) if tt < mid - margin]
            after = [v for tt, v in zip(times, levels) if tt >= mid + margin]
            if before and after:
                result = (sum(before) / len(before), sum(after) / len(after))
        self.lcache[key] = result
        return result

    def _prior(self, pos, exp):
        """予測位置への近さ (0..1)。広い検索でも近い候補を優先する。"""
        return candidate_prior(pos, exp, self.profile)

    def _length_prior(self, pos, exp, prev_end):
        """予測した「間隔」または「話の長さ」からの外れ具合 (0..1)。

        固定の24分ではなく、その時点の予測位置から導いた値を基準にする。
        """
        return candidate_length_prior(pos, exp, prev_end, self.profile)

    def _black_evidence(self, pos, col, blacks):
        """黒フレームの端が候補位置に一致するか (0..1)。境界は約2秒の黒を優先。"""
        p = self.profile
        best = 0.0
        for start, end, dur in blacks:
            edge = end if col == 3 else start   # 開始=黒の終わり / 終了=黒の始まり
            align = 1.0 - abs(edge - pos) / p.black_align_tol
            if align <= 0.0:
                continue
            if dur < p.black_short_dur:
                q = 0.0
            elif dur < p.black_ramp_dur:
                q = dur / p.black_ramp_dur
            elif dur <= p.black_ideal_max:
                q = 1.0
            else:
                q = max(p.black_long_floor,
                        1.0 - (dur - p.black_ideal_max) / p.black_long_scale)
            best = max(best, q * align)
        return min(best, 1.0)

    def _silence_evidence(self, pos, col, sils):
        """無音区間の端が候補位置に一致するか (0..1)。

        長い無音ほど高得点にするが上限を設け、単に最長の無音を選ぶ
        判定にならないようにする。
        """
        p = self.profile
        best = 0.0
        for start, end, dur in sils:
            edge = end if col == 3 else start
            align = 1.0 - abs(edge - pos) / p.silence_align_tol
            if align <= 0.0:
                continue
            if col == 3:   # 開始: 暗転の2秒ほどの無音の終わり
                if p.silence_start_ideal_min <= dur <= p.silence_start_ideal_max:
                    q = 1.0
                elif (p.silence_start_weak_min <= dur < p.silence_start_ideal_min
                      or p.silence_start_ideal_max < dur <= p.silence_start_weak_max):
                    q = p.silence_start_weak_q
                else:
                    q = p.silence_start_off_q
            else:          # 終了: 話の終わりの長い無音(4秒以上)の始まり
                if dur >= p.silence_end_strong:
                    q = min(1.0, p.silence_end_base_q
                            + (dur - p.silence_end_strong) / p.silence_end_scale)
                elif dur >= p.silence_end_weak:
                    q = p.silence_end_weak_q
                else:
                    q = p.silence_end_off_q
            best = max(best, q * align)
        return min(best, 1.0)

    def _audio_evidence(self, col, levels):
        """境界前後で音声レベルが変化しているか (0..1)。"""
        if not levels:
            return 0.0
        before, after = levels
        delta = (after - before) if col == 3 else (before - after)
        return max(0.0, min(1.0, delta / self.profile.audio_change_scale))

    def _scene_evidence(self, pos, scenes):
        if not scenes:
            return 0.0
        return max(0.0, 1.0 - min(abs(t - pos) for t in scenes)
                   / self.profile.scene_align_tol)

    def _score_candidate(self, cand, exp, col, prev_end):
        return score_boundary_candidate(
            cand, exp, col, prev_end, self.profile)

    def _near_evidence_score(self, cand):
        """探索を打ち切ってよい根拠か（ロゴ単独では打ち切らない）。

        ロゴは補助的な根拠なので、これだけで近傍に証拠があると判定して
        全フレーム確認や先送り検索を止めない。黒フレーム・無音などの
        既存証拠が閾値を満たす場合だけ探索を打ち切る。
        """
        p = self.profile
        # ロゴ・サムネイル支持は補助的な根拠なので、これだけで探索を
        # 打ち切らない（黒・無音などの既存証拠だけで判定する）。
        return (p.evidence(cand)
                - getattr(cand, "logo", 0.0) * p.logo_weight
                - getattr(cand, "thumb", 0.0) * p.thumb_logo_weight)

    def _usable_logo_anchor(self, col):
        """この境界で、採点に使えるロゴ候補があるか。"""
        p = self.profile
        return any(
            conf >= p.logo_min_confidence
            for _pos, conf in self.logo_candidates.get(
                (self._current_row, col), ()))

    def _logo_conf_for_black_start(self, black_start, col):
        """指定した黒区間開始の直前にロゴがある場合、その信頼度を返す。

        全フレーム確認で候補を追加・精密化したときにも、ロゴの根拠を
        同じ候補へ統合するために使う（新しい探索は行わない）。
        """
        p = self.profile
        best = 0.0
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if (conf >= p.logo_min_confidence
                    and abs(float(pos) - float(black_start))
                    <= p.logo_black_anchor_tol):
                best = max(best, conf)
        return best

    def _attach_logo_evidence(self, cands, col, sils, blacks):
        """最終候補へ、ロゴ直後の黒区間の根拠を統合する。

        候補が粗い黒・全フレーム精密化・無音のどの経路で作られても、
        ロゴ終了の直後に黒区間があれば、その境界端（開始＝黒の終わり /
        終了＝黒の始まり）の候補へロゴ信頼度を統合する。対応する候補が
        無い場合は、黒・無音の根拠とロゴを合わせた候補を追加する。
        既に読み込んだ黒区間を優先し、無い場合だけロゴ直後を追加で読む。
        """
        p = self.profile
        tol = p.logo_black_anchor_tol
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if conf < p.logo_min_confidence or not (0.0 <= pos <= self.dur):
                continue
            info = None
            for b_start, b_end, b_dur in blacks:
                if abs(float(b_start) - float(pos)) <= tol:
                    info = (float(b_start), float(b_end), float(b_dur))
                    break
            if info is None:
                info = self.logo_black_info(pos)
            if info is None:
                continue
            target = info[1] if col == 3 else info[0]
            target = min(max(float(target), 0.0), self.dur)
            for c in cands:
                if abs(c.pos - target) <= p.candidate_merge_tol:
                    c.logo = max(c.logo, conf)
                    break
            else:
                cands.append(BoundaryCandidate(
                    pos=target,
                    black=self._black_evidence(target, col, [info]),
                    silence=self._silence_evidence(target, col, sils),
                    logo=conf))
        return cands

    def _make_candidates(self, exp, col, prev_end, blacks, sils, *,
                         last_end=False, apply_gap_filters=True):
        """黒フレーム・無音・既存位置・（最終話なら）動画終端から候補を作る。

        apply_gap_filters=False は局所再検証の候補収集用。prev_end に
        基づく下限フィルタを外し、疑わしい直前境界に正しい候補が除外
        されないようにする。順序制約は適用前の組み合わせ評価で行う。
        """
        p = self.profile
        manual = (self._current_row, col) in self.manual
        cands = []
        # prev_end などの制約で候補にしなかった位置を、診断用に記録する。
        self._last_exclusions = []

        def note_exclusion(source, edge, reason, limit=None):
            item = {"source": source, "pos": float(edge), "reason": reason}
            if prev_end is not None:
                item["prev_end"] = float(prev_end)
            if limit is not None:
                item["limit"] = float(limit)
            self._last_exclusions.append(item)

        def add(pos, *, black=0.0, silence=0.0, duration=False, logo=0.0):
            pos = min(max(float(pos), 0.0), self.dur)
            for c in cands:
                if abs(c.pos - pos) <= p.candidate_merge_tol:
                    c.black = max(c.black, black)
                    c.silence = max(c.silence, silence)
                    c.duration = c.duration or duration
                    c.logo = max(c.logo, logo)
                    return c
            c = BoundaryCandidate(pos=pos, black=black, silence=silence,
                                  duration=duration, logo=logo)
            cands.append(c)
            return c

        # フィルタを通って実際に候補になった黒区間の端。ロゴ候補を
        # ここへ割り当てることで、既存の順序制約を破らずに根拠を統合する。
        valid_black_edges = []
        # 順序制約で除外した黒区間。直前にAT-Xロゴがあれば、この黒は
        # 次話との境目（ロゴ直後の黒）だと確認できるため、候補へ戻す。
        filtered_black_edges = []
        for start, end, _dur in blacks:
            edge = end if col == 3 else start
            if (apply_gap_filters and col == 3 and prev_end is not None
                    and edge <= prev_end + p.min_gap):
                # 前の話の終わりの黒を次の開始と取り違えない
                note_exclusion("black", edge, "prev_end_min_gap",
                               prev_end + p.min_gap)
                filtered_black_edges.append(
                    (float(start), float(end), "prev_end_min_gap"))
                continue
            if (apply_gap_filters and col == 4 and prev_end is not None
                    and edge <= prev_end + p.min_end_len):
                note_exclusion("black", edge, "prev_end_min_end_len",
                               prev_end + p.min_end_len)
                filtered_black_edges.append(
                    (float(start), float(end), "prev_end_min_end_len"))
                continue
            if 0.0 <= edge <= self.dur:
                add(edge, black=self._black_evidence(edge, col, blacks))
                valid_black_edges.append(
                    (float(start), float(end), float(edge)))
            else:
                note_exclusion("black", edge, "out_of_range")

        for start, end, dur in sils:
            edge = end if col == 3 else start
            if (apply_gap_filters and col == 3 and prev_end is not None
                    and edge <= prev_end + p.min_gap):
                note_exclusion("silence", edge, "prev_end_min_gap",
                               prev_end + p.min_gap)
                continue
            if (apply_gap_filters and col == 4 and prev_end is not None
                    and edge <= prev_end + p.min_end_len):
                note_exclusion("silence", edge, "prev_end_min_end_len",
                               prev_end + p.min_end_len)
                continue
            if not (0.0 <= edge <= self.dur):
                note_exclusion("silence", edge, "out_of_range")
                continue
            if col == 3 and not (p.start_silence_min <= dur <= p.start_silence_max):
                note_exclusion("silence", edge, "start_silence_duration")
                continue
            if col == 4 and dur < p.end_silence_min:
                note_exclusion("silence", edge, "end_silence_duration")
                continue
            add(edge, silence=self._silence_evidence(edge, col, sils))

        # AT-Xロゴ検出の候補。独立した検出処理（logo_detection.py）が
        # 見つけたロゴ終了位置（＝直後の黒区間の開始）を、実際の境界へ
        # 割り当てる。開始境界は直後の黒の終わり、終了境界は黒の始まり。
        # profile.logo_weight で採点に寄与する。信頼度が低い候補は保存
        # だけして採点には使わない（誤検出で既存の判定を揺らさない）。
        for pos, conf in self.logo_candidates.get((self._current_row, col), ()):
            if not (0.0 <= pos <= self.dur) or conf <= 0.0:
                continue
            if conf < p.logo_min_confidence:
                LOGO_LOG.debug(
                    "logo candidate ignored (low confidence): row=%d col=%d "
                    "pos=%.3f conf=%.3f min=%.3f",
                    self._current_row, col, pos, conf,
                    p.logo_min_confidence)
                continue
            # ロゴ終了と同時に始まる黒区間を探し、その黒の端へ根拠を移す。
            # まず順序制約を通った黒へ割り当てる。見つからない場合は、
            # 順序制約で除外された黒でも直後にロゴがあれば境目だと確認
            # できるため、その黒の根拠も含めて候補へ戻す（ロゴ単独では
            # EVIDENCE_MIN 未満なので、黒の裏付けが無ければ採否は変わらない）。
            target = float(pos)
            anchor = None
            revived = False
            for b_start, b_end, b_edge in valid_black_edges:
                dist = abs(b_start - float(pos))
                if dist <= p.logo_black_anchor_tol:
                    if anchor is None or dist < anchor[0]:
                        anchor = (dist, b_start, b_end, b_edge)
            if anchor is None and p.logo_confirm_filtered_black:
                for b_start, b_end, _reason in filtered_black_edges:
                    dist = abs(b_start - float(pos))
                    if dist <= p.logo_black_anchor_tol:
                        if anchor is None or dist < anchor[0]:
                            anchor = (dist, b_start, b_end, None)
                            revived = True
            if anchor is not None:
                if anchor[3] is not None:
                    target = anchor[3]
                else:
                    target = anchor[2] if col == 3 else anchor[1]
                if revived:
                    add(target, black=self._black_evidence(target, col, blacks),
                        logo=conf)
                else:
                    add(target, logo=conf)
            else:
                add(target, logo=conf)
            log_key = (self._current_row, col, round(float(pos), 2),
                       round(target, 2))
            if log_key not in self._logo_logged:
                self._logo_logged.add(log_key)
                LOGO_LOG.info(
                    "logo candidate: row=%d col=%d anchor=%.3f "
                    "target=%.3f conf=%.3f weight=%.1f "
                    "black_anchor=%s revived_filtered_black=%s",
                    self._current_row, col, pos, target, conf,
                    p.logo_weight, anchor is not None, revived)

        # 既存の境界位置も必ず候補にする。再計算の結果が予測からずれていても、
        # 根拠が無ければ既存位置を維持できるようにする。
        existing_pos = (self._current_existing
                        if self._current_existing is not None else exp)
        existing = BoundaryCandidate(pos=existing_pos, existing=True,
                                     manual=manual)
        existing.black = self._black_evidence(existing_pos, col, blacks)
        existing.silence = self._silence_evidence(existing_pos, col, sils)
        # 開始サムネイルでもロゴを確認できた場合は、現在の境界位置を
        # 支持する小さな根拠として加える。位置を動かす候補ではないため、
        # 固定・除外・手動の境界や、位置が一致しない場合は適用しない。
        key = (self._current_row, col)
        if (key not in self.manual
                and (self._current_row, col) not in self.locked
                and (self._current_row, col) not in self.excluded):
            for pos, conf in self.thumbnail_support.get(key, ()):
                if abs(float(pos) - existing_pos) <= p.existing_match_tol:
                    existing.thumb = max(existing.thumb, float(conf))
        for c in list(cands):
            if abs(c.pos - existing_pos) <= p.existing_match_tol:
                existing.black = max(existing.black, c.black)
                existing.silence = max(existing.silence, c.silence)
                existing.logo = max(existing.logo, c.logo)
                cands.remove(c)
        cands.append(existing)

        # 最終話は動画の総時間を考慮し、終端Dも候補にする。
        # 短い特別編でも終端を正しく扱えるよう、最低話長の制約は課さない。
        if last_end and abs(self.dur - exp) <= p.last_end_window and self.dur > 0.0:
            if prev_end is None or self.dur > prev_end:
                if abs(self.dur - existing_pos) <= p.existing_match_tol:
                    existing.duration = True
                else:
                    add(self.dur,
                        black=self._black_evidence(self.dur, col, blacks),
                        duration=True)
        return cands

    def _refine_candidates(self, cands, exp, col, prev_end, blacks, sils):
        """粗い黒検出の候補を、前後の全フレーム読みで正確な位置に直す。"""
        p = self.profile
        targets = [c for c in cands if not c.existing and not c.duration]
        targets.sort(key=lambda c: self._score_candidate(c, exp, col, prev_end),
                     reverse=True)
        for c in targets[:p.refine_top]:
            if c.black <= 0.0 and c.silence <= 0.0:
                continue
            info = self.black_near_info(c.pos, col)
            if info is not None:
                b = info[1] if col == 3 else info[0]
                c.pos = b
                # 黒の長さも再評価する（0.3秒の黒を2秒の境界と
                # 同じ強さで扱わない）。
                c.black = self._black_evidence(b, col, [info])
                c.silence = self._silence_evidence(b, col, sils)
                # この黒区間の直前にロゴがあれば、精密化後の候補にも
                # ロゴの根拠を統合する。
                c.logo = max(
                    c.logo, self._logo_conf_for_black_start(info[0], col))

        # 既存位置に無音の裏付けがあるのに黒が取れていない場合は、
        # 既存位置の周辺だけ全フレームで確認する。
        for c in cands:
            if (c.existing
                    and c.silence >= p.refine_existing_silence_min
                    and c.black < p.refine_existing_black_max):
                info = self.black_near_info(c.pos, col)
                if info is not None:
                    b = info[1] if col == 3 else info[0]
                    black = self._black_evidence(b, col, [info])
                    logo = self._logo_conf_for_black_start(info[0], col)
                    if abs(b - c.pos) <= p.existing_match_tol:
                        c.black = black
                        c.logo = max(c.logo, logo)
                    else:
                        cands.append(BoundaryCandidate(
                            pos=b, black=black,
                            silence=self._silence_evidence(b, col, sils),
                            logo=logo))
                break
        return self._dedup_candidates(cands)

    def _dedup_candidates(self, cands):
        p = self.profile
        merged = []
        # 既存位置を先に残し、同じ位置の根拠を統合する。
        for c in sorted(cands, key=lambda x: (not x.existing, x.pos)):
            for m in merged:
                if abs(m.pos - c.pos) <= p.dedup_tol:
                    m.black = max(m.black, c.black)
                    m.silence = max(m.silence, c.silence)
                    m.audio = max(m.audio, c.audio)
                    m.scene = max(m.scene, c.scene)
                    m.logo = max(m.logo, c.logo)
                    m.thumb = max(m.thumb, getattr(c, "thumb", 0.0))
                    m.duration = m.duration or c.duration
                    m.manual = m.manual or c.manual
                    break
            else:
                merged.append(c)
        return merged

    def _select_boundary(self, exp, col, prev_end, blacks, sils, *, last_end=False):
        """候補を総合評価し、既存位置を悪化させない境界を選ぶ。

        採用・不採用の判断理由と各候補のスコアは `_last_decision_reason` /
        `_last_candidate_diags` に記録する（検出結果には影響しない）。

        Returns:
            選んだ位置。根拠が無く既存位置も維持できない場合は None。
        """
        p = self.profile
        cands = self._make_candidates(exp, col, prev_end, blacks, sils,
                                      last_end=last_end)
        cands = self._refine_candidates(cands, exp, col, prev_end, blacks, sils)
        # どの経路で作られた候補でも、ロゴ直後の黒区間の根拠を統合する。
        cands = self._attach_logo_evidence(cands, col, sils, blacks)
        # 後段の評価で候補を追加した場合も含め、UIへ公開する候補を保持する。
        self._last_candidates = list(cands)
        scores = [self._score_candidate(c, exp, col, prev_end) for c in cands]
        ranked = sorted(zip(scores, cands), key=lambda x: x[0], reverse=True)
        self._near_evidence = any(
            self._near_evidence_score(c) >= p.evidence_min for c in cands)

        # 上位候補が僅差のときだけ、場面転換と音声レベルの変化を追加で調べる。
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < p.tie_break_margin:
            scenes = self.scene_changes(exp - p.scene_search_radius,
                                        exp + p.scene_search_radius)
            if scenes:
                for _s, c in ranked[:p.scene_refine_top]:
                    if c.black < p.scene_refine_black_max:
                        c.scene = self._scene_evidence(c.pos, scenes)
                # 場面転換そのものも吸着候補として公開する。境界の選定
                # （ranked）には加えず、既存アルゴリズムの判断を変えない。
                for t in scenes:
                    c = BoundaryCandidate(pos=t, scene=1.0)
                    for m in cands:
                        if m.merge(c):
                            break
                    else:
                        cands.append(c)
            for _s, c in ranked[:p.audio_refine_top]:
                if c.silence < p.audio_refine_silence_max and not c.existing:
                    c.audio = self._audio_evidence(
                        col, self.audio_levels(c.pos))
            ranked = sorted(
                ((self._score_candidate(c, exp, col, prev_end), c)
                 for _s, c in ranked),
                key=lambda x: x[0], reverse=True)
            self._near_evidence = any(
                self._near_evidence_score(c) >= p.evidence_min
                for _s, c in ranked)
        self._last_candidates = list(cands)

        best_score, best = ranked[0]
        existing = next((c for c in cands if c.existing), None)
        existing_score = (self._score_candidate(existing, exp, col, prev_end)
                          if existing is not None else float("-inf"))

        # ごく僅かな揺れでは既存値を動かさない。
        if existing is not None and abs(best.pos - existing.pos) <= p.existing_match_tol:
            best = existing
            best_score = existing_score

        ranked_ids = {id(c) for _s, c in ranked}

        def decide(result, reason):
            """判断を記録して返す。戻り値そのものは従来と同じ。"""
            self._last_decision_reason = reason
            diags = []
            for c in cands:
                is_best = c is best
                chosen = (result is not None and is_best
                          and abs(c.pos - result) <= 1e-9)
                if chosen or is_best:
                    cand_reason = reason
                elif id(c) not in ranked_ids:
                    cand_reason = "auxiliary_candidate"
                elif c.existing:
                    cand_reason = "existing_not_selected"
                elif p.evidence(c) < p.evidence_min:
                    cand_reason = "below_evidence_min"
                else:
                    cand_reason = "ranked_below_best"
                diags.append(CandidateDiagnostic(
                    pos=c.pos, black=c.black, silence=c.silence,
                    audio=c.audio, scene=c.scene,
                    logo=getattr(c, "logo", 0.0),
                    evidence=p.evidence(c),
                    score=self._score_candidate(c, exp, col, prev_end),
                    existing=c.existing, manual=c.manual,
                    duration=c.duration, chosen=chosen,
                    reason=cand_reason))
            self._last_candidate_diags = diags
            # ロゴ候補が境界評価へ実際に寄与した内容をログへ残す
            # （採否アルゴリズム自体には影響しない）。採用された場合や
            # ロゴが選ばれた場合は INFO、それ以外の探索途中は DEBUG。
            logo_cands = [c for c in cands if getattr(c, "logo", 0.0) > 0.0]
            if logo_cands:
                strongest = max(logo_cands, key=lambda c: c.logo)
                chosen_logo = (result is not None and any(
                    abs(c.pos - result) <= 1e-9 and c.logo > 0.0
                    for c in logo_cands))
                log_fn = (LOGO_LOG.info
                          if (result is not None or chosen_logo)
                          else LOGO_LOG.debug)
                log_fn(
                    "logo evaluation: row=%d col=%d strongest_pos=%.3f "
                    "conf=%.3f contribution=%.1f / best_pos=%.3f "
                    "best_evidence=%.1f best_black=%.3f best_silence=%.3f "
                    "reason=%s chosen_has_logo=%s",
                    self._current_row, col, strongest.pos, strongest.logo,
                    strongest.logo * p.logo_weight, best.pos,
                    p.evidence(best), best.black, best.silence,
                    reason, chosen_logo)
            return result

        if best.existing:
            # 既存位置に根拠がある、手動修正、または動画終端なら維持する。
            if best.manual or best.duration or p.evidence(best) >= p.evidence_min:
                return decide(existing.pos, "existing_kept")
            return decide(None, "existing_insufficient_evidence")

        # 新しい候補を採用するには最低限の根拠が必要。
        if p.evidence(best) < p.evidence_min:
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "existing_kept")
            return decide(None, "insufficient_evidence")

        # 開始境界はAT-Xのロゴ後の黒フレームを必須にする。無音だけの
        # 偶然の一致（台詞の間など）へ開始位置を動かさない。
        if col == 3 and best.black <= 0.0:
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "start_requires_black_existing")
            return decide(None, "start_requires_black")

        dist = abs(best.pos - exp)
        # 予測から大きく離れた候補は、黒と無音の両方が揃っているときだけ採用。
        if dist > p.max_weak_shift and not (best.black > 0.0 and best.silence > 0.0):
            if existing is not None and p.evidence(existing) >= p.evidence_min:
                return decide(existing.pos, "weak_shift_existing")
            return decide(None, "weak_shift")

        if existing is not None and not existing.manual:
            if p.evidence(existing) > 0.0:
                # 既存位置に根拠がある場合、明確に強い候補だけ動かす。
                if p.evidence(best) >= max(p.strong_evidence_min,
                                           p.evidence(existing)
                                           + p.over_existing_margin):
                    return decide(best.pos, "switched_to_strong")
                if existing_score + p.switch_margin >= best_score:
                    return decide(existing.pos, "existing_margin")
            else:
                # 既存位置が「予測値そのもの」で根拠が無い場合、
                # 単独の弱い根拠だけでは動かさない。
                if p.evidence(best) < p.move_evidence_min:
                    return decide(None, "below_move_min")
        elif existing is not None and existing.manual:
            # 手動修正は、非常にはっきりした根拠がある場合だけ動かす。
            if p.evidence(best) < max(p.manual_override_evidence,
                                      p.evidence(existing)
                                      + p.over_existing_margin):
                return decide(existing.pos, "manual_protected")

        if last_end:
            best.pos = min(best.pos, self.dur)
        return decide(best.pos, "adopted")

    def export_candidates(self, chosen=None):
        """直近の境界評価で見つかった候補を、UIへ渡せる形で返す。

        ここで返すのは実際の検出結果（黒フレームの端・無音の端・場面転換・
        音声変化の根拠・既存位置・動画終端）だけである。候補が無ければ
        現在の境界位置だけを含むリストを返し、架空の候補は作らない。
        """
        out = []
        for c in self._last_candidates:
            out.append(c.copy())
        # 現在の境界位置は常に候補に含める。
        if self._current_existing is not None:
            item = BoundaryCandidate(pos=self._current_existing, existing=True,
                                     manual=(self._current_row,
                                             self._current_col)
                                     in self.manual)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        if chosen is not None:
            item = BoundaryCandidate(
                pos=min(max(float(chosen), 0.0), self.dur), chosen=True)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        # 境界を読み取れなかった場合の修正候補として、ロゴ列から導いた
        # 推定位置と「開始＋本編の長さ」も候補に自動で追加する。
        # 長さが明らかに合わない話でも、候補へ吸着して直せるようにする。
        extra_positions = []
        logo_pos = self.logo_expected.get(
            (self._current_row, self._current_col))
        if logo_pos is not None:
            extra_positions.append(float(logo_pos))
        if (self._current_col == COL_END and self.episode_len > 0.0
                and self._current_existing is not None):
            start_pos = self.logo_expected.get(
                (self._current_row, COL_START))
            if start_pos is not None:
                extra_positions.append(
                    float(start_pos) + self.episode_len)
        for pos in extra_positions:
            if not (0.0 <= pos <= self.dur):
                continue
            item = BoundaryCandidate(pos=pos, duration=True)
            for m in out:
                if m.merge(item):
                    break
            else:
                out.append(item)
        # 位置の近い候補を統合して並べる。
        merged = []
        for c in sorted(out, key=lambda x: x.pos):
            for m in merged:
                if m.merge(c):
                    break
            else:
                merged.append(c)
        return merged

    def find_forward(self, exp, col, prev_end):
        """予想位置の近くに無ければ、前の話の終わり(または予想位置)より先を順に探す。
        1話だけ長い(48分など)ときに、以降の話が1話分ずれるのを防ぐ"""
        p = self.profile
        if col == 3:
            if prev_end is None:        # 第1話の開始は設定値（先頭スキップ）を尊重する
                self._search_attempts.append(SearchAttempt(
                    phase="forward", lo=exp, hi=exp,
                    reason="no_prev_end"))
                return None
            lo = prev_end + p.min_gap
            hi = min(lo + p.fwd, self.dur)
            sil = [x for x in self.silences(lo, hi)
                   if (p.forward_start_silence_min <= x[2]
                       <= p.forward_start_silence_max) and x[1] > lo]
            # 先頭から順に、黒フレームの裏付けがあるものを採用
            ordered = sorted(sil, key=lambda x: x[1])[:p.forward_start_checks]
            chosen = None
            for x in ordered:
                b = self.black_near(x[1], 3)
                if b is not None:
                    chosen = b
                    break
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=lo, hi=hi, result=chosen,
                reason=("forward_start_black" if chosen is not None
                        else "forward_start_no_black"),
                details={"considered_silence_starts": [x[1] for x in ordered]}))
            return chosen
        if prev_end is not None and exp - prev_end < p.min_end_len:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=exp, hi=exp,
                reason="prev_end_min_end_len",
                exclusions=[{
                    "source": "forward", "pos": float(exp),
                    "reason": "prev_end_min_end_len",
                    "prev_end": float(prev_end),
                    "limit": float(prev_end + p.min_end_len)}]))
            return None
        lo = exp + p.windows[1]
        hi = min(lo + p.fwd, self.dur)
        sil = [x for x in self.silences(lo, hi)
               if x[2] >= p.forward_end_silence_min and x[0] > lo]
        if not sil:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=lo, hi=hi,
                reason="no_forward_silence"))
            return None
        t = min(sil, key=lambda x: x[0])[0]
        b = self.black_near(t, 4)
        result = b if b is not None else t
        self._search_attempts.append(SearchAttempt(
            phase="forward", lo=lo, hi=hi, result=result,
            reason=("forward_end_black" if b is not None
                    else "forward_end_silence"),
            details={"silence_start": t}))
        return result

    def _set_find_outcome(self, result):
        """成立した探索の種類と理由を診断用に記録する。"""
        if self._search_attempts:
            last = self._search_attempts[-1]
            self._find_source = last.phase
            self._find_reason = last.reason
        else:
            self._find_source = "near"
            self._find_reason = "adopted" if result is not None else "no_candidate"

    def find(self, exp, col, prev_end):
        p = self.profile
        self._find_source = None
        self._find_reason = None
        # 第1話の開始には「前の話の終わり」が無い。設定された先頭スキップを
        # そのまま境界として採用し、後方の黒・無音（本編中の暗転など）を
        # 開始位置と取り違えない。
        if col == 3 and prev_end is None:
            self._search_attempts = []
            self._find_source = "first_start"
            self._find_reason = "configured_start"
            return exp
        r = self.find_near(exp, col, prev_end)
        if r is not None:
            self._set_find_outcome(r)
            return r
        # 近傍に根拠が無いときだけ、大きく外れた境界を探す。
        # 動画終端の直前では先へ探さない。
        if not self._near_evidence:
            if col == 4 and self.dur - exp <= p.forward_end_guard:
                self._find_source = "none"
                self._find_reason = "near_duration_guard"
                return None
            r = self.find_forward(exp, col, prev_end)
            if r is not None:
                self.stats["audio"] += 1
                self._set_find_outcome(r)
                return r
        self._find_source = "none"
        self._find_reason = (self._search_attempts[-1].reason
                             if self._search_attempts else "no_candidate")
        return None

    def find_near(self, exp, col, prev_end):
        """予測位置の周辺を、黒フレーム・無音・場面転換で評価する。

        走査範囲は狭い方から順に広げるが、各候補の評価は常に同じ
        予測位置 exp を基準にする。前の境界の検出誤差を次の予測へ
        引き継がないため、1話の誤検出が後続へ累積しない。
        """
        p = self.profile
        self._near_evidence = False
        self._search_attempts = []
        windows = p.windows if col == 3 else p.windows[:2]
        last_end = (col == 4 and self._current_row == self._last_row)
        for w in windows:
            lo, hi = exp - w, exp + w
            blacks = self.coarse_range(lo, hi)
            sils = self.silences(lo, hi)
            best = self._select_boundary(exp, col, prev_end, blacks, sils,
                                         last_end=last_end)
            self._search_attempts.append(SearchAttempt(
                phase="near", lo=lo, hi=hi, window=w, result=best,
                reason=self._last_decision_reason,
                near_evidence=self._near_evidence,
                candidates=list(self._last_candidate_diags),
                exclusions=list(self._last_exclusions),
                details={"black_intervals": len(blacks),
                         "silence_intervals": len(sils)}))
            if best is not None:
                cand_ev = (self._silence_evidence(best, col, sils)
                           if best != exp else 0.0)
                self.stats["audio" if cand_ev > 0 else "coarse"] += 1
                return best
            if self._near_evidence:
                if self._usable_logo_anchor(col):
                    # ロゴ直後の黒は短く、キーフレームの粗い走査では
                    # 見落とすことがある。ロゴがある境界だけ、ロゴ直後
                    # の数秒を全フレームで確認して黒区間を評価する
                    # （±60秒の全フレーム確認は行わない）。
                    logo_blacks = []
                    for pos, conf in self.logo_candidates.get(
                            (self._current_row, col), ()):
                        if conf < p.logo_min_confidence:
                            continue
                        info = self.logo_black_info(pos)
                        if info is not None:
                            logo_blacks.append(info)
                    if logo_blacks:
                        nb = self._merge_intervals(
                            logo_blacks, tol=p.coarse_merge_tol)
                        best = self._select_boundary(
                            exp, col, prev_end, nb, sils, last_end=last_end)
                        self._search_attempts.append(SearchAttempt(
                            phase="logo_black", lo=lo, hi=hi, window=w,
                            result=best, reason=self._last_decision_reason,
                            near_evidence=self._near_evidence,
                            candidates=list(self._last_candidate_diags),
                            exclusions=list(self._last_exclusions),
                            details={"black_intervals": len(nb)}))
                        if best is not None:
                            self.stats["full"] += 1
                            return best
                    # ロゴ直後の黒が無い/採用できない場合は、従来どおり
                    # 既存位置を維持する（±60秒の全フレーム確認はしない）。
                    return None
                # 近傍に根拠はあるが、既存位置を維持する判断をした。
                return None

        # キーフレーム検索で短い黒を見落とした場合に備え、全フレームで確認する。
        fine_lo, fine_hi = exp - p.windows[0], exp + p.windows[0]
        fine = self.scan(exp, p.windows[0], False, hw=True)
        if fine:
            sils = self.silences(fine_lo, fine_hi)
            best = self._select_boundary(exp, col, prev_end, fine, sils,
                                        last_end=last_end)
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi, window=p.windows[0],
                result=best, reason=self._last_decision_reason,
                near_evidence=self._near_evidence,
                candidates=list(self._last_candidate_diags),
                exclusions=list(self._last_exclusions),
                details={"black_intervals": len(fine),
                         "silence_intervals": len(sils)}))
            if best is not None:
                self.stats["full"] += 1
                return best
        else:
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi, window=p.windows[0],
                reason="fine_scan_empty"))
        return None

    @staticmethod
    def _merge_intervals(intervals, tol=0.3):
        """重複した黒・無音区間を1つにまとめる（範囲の重なりを統合）。"""
        merged = []
        for start, end, _dur in sorted(
                (float(a), float(b), float(d))
                for a, b, d in intervals):
            if merged and start <= merged[-1][1] + tol:
                if end > merged[-1][1]:
                    merged[-1][1] = end
            else:
                merged.append([start, end])
        return [(a, b, b - a) for a, b in merged]

    def _collect_forward_silences(self, exp):
        """予測位置より先の無音を、1話分程度まで収集する。

        通常の find_forward は最初に見つかった候補で打ち切るため、
        近くの弱い候補があると遠くの正しい境界を比較できない。ここでは
        範囲内の無音をすべて返し、採否は局所レイアウト評価に任せる。
        """
        p = self.profile
        near_edge = max(p.windows) if p.windows else 0.0
        lo = min(self.dur, exp + near_edge)
        span = self._collect_extra_span(near_edge)
        hi = min(self.dur, lo + span)
        if hi <= lo + 1.0:
            return [], (lo, hi)
        return self.silences(lo, hi), (lo, hi)

    def _collect_backward_silences(self, exp):
        """予測位置より手前の無音を、1話分程度まで収集する。

        現在の境界が後ろへずれている場合、正しい候補は近傍窓より
        手前にあり得る（長尺の終端を次話側と誤認した等）。前方向と
        同じ範囲を後ろ向きにも集め、比較対象に含める。
        """
        p = self.profile
        near_edge = max(p.windows) if p.windows else 0.0
        hi = max(0.0, exp - near_edge)
        span = self._collect_extra_span(near_edge)
        lo = max(0.0, hi - span)
        if hi <= lo + 1.0:
            return [], (lo, hi)
        return self.silences(lo, hi), (lo, hi)

    def _collect_extra_span(self, near_edge):
        """近傍窓の外側を収集する秒数（見落とした長尺1話分を目安）。"""
        p = self.profile
        first_window = p.windows[0] if p.windows else 60.0
        span = p.reverify_forward_span
        if self.episode_len > 0.0:
            span = min(span, max(600.0,
                                 self.episode_len + first_window - near_edge))
        return max(span, 0.0)

    def collect_candidates(self, exp, col, prev_end, existing):
        """局所再検証用に、早期returnせず候補をすべて収集する。

        近傍の全窓・全フレーム確認・先送り範囲の無音をまとめてから、
        黒フレーム・無音・音声変化・場面転換の証拠を評価する。prev_end
        に基づく下限フィルタは外し（順序制約は適用前の組み合わせ評価で
        行う）、現在位置は必ず候補に含める。

        Returns:
            (候補リスト, SearchAttemptリスト)
        """
        p = self.profile
        self._search_attempts = []
        self._last_exclusions = []
        self._last_candidate_diags = []
        self._last_decision_reason = "collected"
        self._near_evidence = False
        blacks, sils = [], []

        # 1) 近傍の全窓。狭い窓で見つかっても打ち切らず、広い窓まで比較する。
        for w in p.windows:
            lo, hi = max(0.0, exp - w), min(self.dur, exp + w)
            if hi <= lo:
                continue
            wb = self.coarse_range(lo, hi)
            ws = self.silences(lo, hi)
            blacks += wb
            sils += ws
            self._search_attempts.append(SearchAttempt(
                phase="near", lo=lo, hi=hi, window=w, result=None,
                reason="collected", details={
                    "black_intervals": len(wb),
                    "silence_intervals": len(ws)}))

        # 2) 最小窓の全フレーム確認（短い黒の取りこぼし対策）。
        fine_lo = max(0.0, exp - p.windows[0]) if p.windows else max(0.0, exp)
        fine_hi = min(self.dur, exp + p.windows[0]) if p.windows else exp
        fine = self.scan(exp, p.windows[0], False, hw=True) if p.windows else []
        if fine:
            blacks += fine
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi,
                window=p.windows[0] if p.windows else None, result=None,
                reason="collected",
                details={"black_intervals": len(fine)}))
        else:
            self._search_attempts.append(SearchAttempt(
                phase="fine", lo=fine_lo, hi=fine_hi,
                window=p.windows[0] if p.windows else None,
                reason="fine_scan_empty"))

        # 3) 先送り探索。無音だけを読み、黒は精密化で個別に確認する
        #    （広い範囲のキーフレーム走査を避け、NASの読み込みを抑える）。
        fwd_sils, (fwd_lo, fwd_hi) = self._collect_forward_silences(exp)
        sils += fwd_sils
        if fwd_hi > fwd_lo + 1.0:
            self._search_attempts.append(SearchAttempt(
                phase="forward", lo=fwd_lo, hi=fwd_hi, result=None,
                reason="collected",
                details={"silence_intervals": len(fwd_sils)}))

        # 4) 後方探索。現在位置が後ろへずれている場合に備え、同じ範囲を
        #    手前側にも集める（前方向だけでは正しい候補に届かない）。
        back_sils, (back_lo, back_hi) = self._collect_backward_silences(exp)
        sils += back_sils
        if back_hi > back_lo + 1.0:
            self._search_attempts.append(SearchAttempt(
                phase="backward", lo=back_lo, hi=back_hi, result=None,
                reason="collected",
                details={"silence_intervals": len(back_sils)}))

        blacks = self._merge_intervals(blacks, tol=p.coarse_merge_tol)
        sils = self._merge_intervals(sils, tol=p.silence_merge_tol)
        cands = self._make_candidates(
            exp, col, prev_end, blacks, sils,
            last_end=(col == 4 and self._current_row == self._last_row),
            apply_gap_filters=False)
        cands = self._refine_candidates(
            cands, exp, col, prev_end, blacks, sils)
        cands = self._attach_logo_evidence(cands, col, sils, blacks)

        # 5) 場面転換は予測位置の前後だけを1回で調べる（候補ごとの実行を避ける）。
        radius = p.reverify_scene_radius
        scenes = self.scene_changes(max(0.0, exp - radius),
                                    min(self.dur, exp + radius))
        if scenes:
            for c in cands:
                if (c.black < p.scene_refine_black_max
                        and abs(c.pos - exp) <= radius):
                    c.scene = max(c.scene, self._scene_evidence(c.pos, scenes))

        # 5) 音声レベルは証拠の強い上位候補だけ（候補ごとにffmpegを起動するため）。
        checked = 0
        for c in sorted(cands, key=lambda x: p.evidence(x), reverse=True):
            if checked >= p.reverify_audio_top:
                break
            if c.existing or c.silence >= p.audio_refine_silence_max:
                continue
            levels = self.audio_levels(c.pos)
            if levels is not None:
                c.audio = max(c.audio, self._audio_evidence(col, levels))
            checked += 1

        # 6) 候補数を制限する。現在位置と最強候補は必ず残す。
        scored = sorted(cands,
                        key=lambda x: self._score_candidate(
                            x, exp, col, prev_end),
                        reverse=True)
        kept = scored[:max(1, p.reverify_max_candidates)]
        existing_cand = next((c for c in cands if c.existing), None)
        for must in (existing_cand,
                     max(cands, key=lambda x: p.evidence(x)) if cands else None):
            if must is not None and must not in kept:
                kept.append(must)
        kept.sort(key=lambda x: x.pos)
        self._last_candidates = list(kept)
        self._near_evidence = any(
            self._near_evidence_score(c) >= p.evidence_min for c in kept)
        return kept, list(self._search_attempts)

    def _build_collect_decision(self, row, col, exp, prev_end, existing,
                                cands, attempts):
        """候補収集モードの診断情報を作る（検出結果は確定しない）。"""
        p = self.profile
        manual = (row, col) in self.manual
        locked = (row, col) in self.locked
        diags = []
        for c in cands:
            ev = p.evidence(c)
            if c.existing:
                reason = "existing_candidate"
            elif ev < p.evidence_min:
                reason = "below_evidence_min"
            else:
                reason = "collected"
            diags.append(CandidateDiagnostic(
                pos=c.pos, black=c.black, silence=c.silence,
                audio=c.audio, scene=c.scene,
                logo=getattr(c, "logo", 0.0), evidence=ev,
                score=self._score_candidate(c, exp, col, prev_end),
                existing=c.existing, manual=c.manual or manual,
                duration=c.duration, chosen=False, reason=reason))
        logo_pos = self.logo_expected.get((row, col))
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            logo_pos = None
        logo_delta = (float(existing) - float(logo_pos)
                      if (logo_pos is not None and existing is not None)
                      else None)
        return BoundaryDecision(
            row=row, col=col, exp=exp, existing=existing, prev_end=prev_end,
            chosen=None, source="collect", reason="collected",
            searches=list(attempts), candidates=diags,
            prev_end_exclusions=[], manual=manual, locked=locked,
            excluded=(row, col) in self.excluded,
            logo_expected=logo_pos, logo_delta=logo_delta)

    def _run_collect(self):
        """候補収集モードの実行。Jobの境界値は一切変更しない。

        result は空リストを返し、GUI側は decisions から適用前の候補
        （ReverifyPlan）を組み立てる。キャンセル時も部分結果を返さない。
        """
        t0 = time.time()
        failure = None
        prev_end = self.initial_prev_end
        try:
            for i, (row, col, t) in enumerate(self.bounds):
                if self.isInterruptionRequested() or self._cancelled:
                    break
                self._current_row = row
                self._current_col = col
                self._current_existing = t
                self._last_candidates = []
                self._search_attempts = []
                self._last_exclusions = []
                self._last_candidate_diags = []
                self._last_decision_reason = "collected"
                self._find_source = None
                self._find_reason = None
                exp = self._search_exp(row, col, t)
                key = (row, col)
                if (key in self.manual or key in self.locked
                        or key in self.excluded):
                    # 手動・固定・自動検出の対象外はアンカー。
                    # 解析そのものを行わない。
                    cands, attempts = [], []
                else:
                    cands, attempts = self.collect_candidates(
                        exp, col, prev_end, t)
                self.decisions.append(self._build_collect_decision(
                    row, col, exp, prev_end, t, cands, attempts))
                # 暫定選択を次の境界の評価へ伝播させない（カスケード防止）。
                prev_end = t
                self.progress.emit(
                    int((i + 1) / len(self.bounds) * 100),
                    f"再検証の候補を収集中 {i + 1}/{len(self.bounds)}")
        except Exception as ex:  # noqa: BLE001
            failure = f"{type(ex).__name__}: {ex}"
        finally:
            self.elapsed = time.time() - t0
            self._stop_all_processes()
        if failure is not None:
            self.failed_sent = True
            self.failed.emit(failure)
            return
        if self._cancelled or self.isInterruptionRequested():
            self.cancelled_sent = True
            self.cancelled.emit()
        self.result_sent = True
        # 候補収集では確定値を返さない（GUIが適用前データとして保持する）。
        self.result.emit([], 0)

    def _build_decision(self, row, col, exp, prev_end, existing, chosen,
                        source, reason):
        """1境界分の診断情報をまとめる（UI・検出結果には影響しない）。"""
        searches = list(self._search_attempts)
        candidates = []
        for attempt in reversed(searches):
            if attempt.candidates:
                candidates = list(attempt.candidates)
                break
        # 先送り検索・手動・固定など、候補一覧を持たない経路で採用した
        # 位置も診断上は1件の候補として追えるようにする（UIには出さない）。
        if chosen is not None and not any(c.chosen for c in candidates):
            candidates.append(CandidateDiagnostic(
                pos=float(chosen), chosen=True,
                existing=(existing is not None and abs(chosen - existing) <= 1e-9),
                manual=(row, col) in self.manual,
                reason=f"{source}:{reason}"))
        exclusions = []
        for attempt in searches:
            for item in attempt.exclusions:
                rec = dict(item)
                rec["phase"] = attempt.phase
                exclusions.append(rec)
        logo_pos = self.logo_expected.get((row, col))
        if col == COL_START and row == 0 and self.initial_prev_end is None:
            # 先頭話の開始は設定値を尊重する（ロゴ推定は使わない）。
            logo_pos = None
        logo_delta = (float(existing) - float(logo_pos)
                      if (logo_pos is not None and existing is not None)
                      else None)
        return BoundaryDecision(
            row=row, col=col, exp=exp, existing=existing,
            prev_end=prev_end, chosen=chosen, source=source, reason=reason,
            searches=searches, candidates=candidates,
            prev_end_exclusions=[
                e for e in exclusions
                if str(e.get("reason", "")).startswith("prev_end")],
            manual=(row, col) in self.manual,
            locked=(row, col) in self.locked,
            excluded=(row, col) in self.excluded,
            logo_expected=logo_pos, logo_delta=logo_delta)

    def run(self):
        """境界を先頭から順に解析する。

        音声の無音解析は、以前のようにファイル全体を先読みせず、各境界の
        検索範囲が要求したチャンクだけを `silences()` → `achunk()` が
        オンデマンドで読み込む。チャンクのコマンド・境界・マージ規則は
        先読み版と同一なので、検出結果は変わらない。

        collect_only=True（Phase 2の局所再検証）では、境界を確定せず
        候補だけを収集する `_run_collect()` へ分岐する。
        """
        if self.collect_only:
            self._run_collect()
            return
        t0 = time.time()
        out, hit, prev_end = [], 0, self.initial_prev_end
        failure = None
        try:
            for i, (row, col, t) in enumerate(self.bounds):
                # 各反復の開始時にキャンセルをチェック
                if self.isInterruptionRequested() or self._cancelled:
                    break
                self._current_row = row
                self._current_col = col
                self._current_existing = t
                # 直前の境界の候補を引き継がない（候補の取り違え防止）。
                self._last_candidates = []
                # 診断情報も境界ごとに作り直す（前の境界の記録を混ぜない）。
                self._search_attempts = []
                self._last_exclusions = []
                self._last_candidate_diags = []
                self._last_decision_reason = ""
                self._find_source = None
                self._find_reason = None
                # 予測位置は各話で独立に決める。前の境界で検出したズレを
                # 次へ引き継がないため、1話の誤検出が後続へ累積しない。
                # 長尺変更後は設定値から計算した予測(expected)を使い、
                # 画面上の現在値(t)は「既存候補」として評価する。
                # ロゴ主軸探索で対応付いた境界は、ロゴ由来の推定位置を
                # 探索の中心にする（現在値は既存候補のまま）。
                exp = self._search_exp(row, col, t)
                key = (row, col)
                if key in self.excluded:
                    # 自動検出の対象外。メディア解析は行わず、現在値を
                    # そのまま維持する。位置は前後の境界を評価する基準
                    # （prev_end）としてだけ使い、検出結果にも数えない。
                    self.decisions.append(self._build_decision(
                        row, col, exp, prev_end, t, t,
                        "excluded", "excluded"))
                    prev_end = t
                    self.progress.emit(
                        int((i + 1) / len(self.bounds) * 100),
                        f"境界を検出中 {i + 1}/{len(self.bounds)}")
                    continue
                # 解析開始を先に通知し、画面ではこの境界を「解析中」として示す。
                self.boundary_started.emit(row, col)
                if key in self.manual or key in self.locked:
                    # 手動修正・固定された境界は自動補正で上書きしない。
                    best = t
                    source = "manual" if key in self.manual else "locked"
                    reason = "protected"
                else:
                    best = self.find(exp, col, prev_end)
                    source = self._find_source or "custom"
                    reason = self._find_reason or (
                        "adopted" if best is not None else "no_candidate")
                    if col == COL_END and best is not None:
                        sane = sanitize_middle_end(
                            row, self._last_row, prev_end, best, exp,
                            self.episode_len)
                        if sane != best:
                            LOGO_LOG.info(
                                "middle end sanitized: row=%d %.2f -> %.2f",
                                row, best, sane)
                            best = sane
                            source = "sanity"
                            reason = "middle_end_length"
                        elif (row in self.long_rows
                                and self.episode_len > 0.0
                                and prev_end is not None
                                and best - prev_end
                                < 1.45 * self.episode_len):
                            # 長尺話の終了が通常話の長さで確定したら
                            # 境界ミス。探索中心か開始+2話分へ戻す。
                            sane = (exp if exp - prev_end
                                    >= 1.45 * self.episode_len
                                    else prev_end + 2.0 * self.episode_len)
                            LOGO_LOG.info(
                                "long end sanitized: row=%d %.2f -> %.2f",
                                row, best, sane)
                            best = sane
                            source = "sanity"
                            reason = "long_end_length"
                # 指定範囲スキャンでは、検出位置が範囲外へ漏れないようにする。
                best = self._clamp_result(best)
                # 採用・不採用の理由を、検出結果とは独立に記録する。
                self.decisions.append(self._build_decision(
                    row, col, exp, prev_end, t, best, source, reason))
                if col == 3:
                    # 以降の終了境界の評価基準を、この話の開始位置にする。
                    prev_end = best if best is not None else t
                else:
                    # 検出できなければ予測終了位置を次の開始位置の基準にする。
                    prev_end = exp
                if best is not None:
                    out.append((row, col, best))
                    hit += 1
                    if col == 4:
                        prev_end = best
                    # 予測位置から大きく外れた境界は、後から確認できるよう残す。
                    if abs(best - exp) > self.profile.jump_threshold:
                        self.jumps.append((row, best - exp))
                    # 補正前後の比較（画面上の値からどれだけ動いたか）。
                    if abs(best - t) >= self.profile.correction_threshold:
                        self.corrections.append((row, col, best - t))
                    # 確定した境界だけを即座に通知する（未確定値は送らない）。
                    self.boundary.emit(row, col, best)
                if key not in self.manual and key not in self.locked:
                    # 解析済みの境界について、実際に見つかった候補を公開する。
                    # 手動・固定境界は以前の候補をそのまま残す（上書きしない）。
                    self.boundary_candidates.emit(
                        row, col, self.export_candidates(best))
                self.boundary_done.emit(row, col)
                self.progress.emit(int((i + 1) / len(self.bounds) * 100),
                                   f"境界を検出中 {i + 1}/{len(self.bounds)}")
        except Exception as ex:  # noqa: BLE001
            # 1境界の例外でQThreadを落とすと、GUIが「補正中」のまま
            # ロックされる。失敗を通知し、GUI側で必ず解除できるようにする。
            failure = f"{type(ex).__name__}: {ex}"
        finally:
            self.elapsed = time.time() - t0
            # 走抜け・例外・キャンセルのいずれでもプロセスを回収する。
            self._stop_all_processes()
        if failure is not None:
            self.failed_sent = True
            self.failed.emit(failure)
            return
        if self._cancelled or self.isInterruptionRequested():
            self.cancelled_sent = True
            self.cancelled.emit()
        self.result_sent = True
        self.result.emit(out, hit)


class Worker(QThread):
    """copy方式で切り出す(再エンコードなし)"""
    progress = Signal(int, str)
    done = Signal(str, int, int, int)   # 文言, 作成数, スキップ数, 失敗数

    def __init__(self, src, jobs, overwrite):
        super().__init__()
        self.src, self.jobs, self.overwrite = src, jobs, overwrite
        self.proc = None
        self.cancelled = False
        self._stopped = False

    def requestCancel(self):
        """キャンセル要求を送る（協調的停止）"""
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            # プロセスが実行中なら terminate (SIGTERM)
            self.proc.terminate()

    def cancel(self):
        """安全な停止処理（closeEvent用）"""
        self.requestCancel()
        if self.proc and self.proc.poll() is None:
            # 3秒以内に終了しなければ kill (SIGKILL)
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    def run(self):
        total = len(self.jobs)
        ok = skip = fail = 0
        for i, (s, e, out) in enumerate(self.jobs):
            # 各作業の開始前にキャンセルをチェック
            if self.cancelled or self.isInterruptionRequested():
                break
            if not self.overwrite and out.exists():
                skip += 1
                continue
            dur = e - s
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                   "-progress", "pipe:1", "-ss", f"{s:.3f}", "-i", str(self.src),
                   "-t", f"{dur:.3f}", "-map", "0:v", "-map", "0:a?", "-c", "copy", str(out)]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True,
                                         encoding="utf-8", errors="replace")
            for line in self.proc.stdout:
                # 出力読み取り中もキャンセルをチェック
                if self.cancelled or self.isInterruptionRequested():
                    break
                if line.startswith("out_time_us="):
                    try:
                        cur = min(max(int(line.split("=")[1]) / 1e6, 0), dur)
                    except ValueError:
                        continue
                    self.progress.emit(int((i + cur / dur) / total * 100),
                                       f"({i + 1}/{total}) {out.name}")
            # プロセスの終了を必ず回収
            try:
                if self.cancelled or self.isInterruptionRequested():
                    if self.proc.poll() is None:
                        # まだ走っていれば安全に終了させる
                        try:
                            self.proc.terminate()
                            self.proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            self.proc.kill()
                            self.proc.wait()
                else:
                    self.proc.wait()
                rc = self.proc.returncode
            except Exception:
                rc = -1
            if self.cancelled or self.isInterruptionRequested():
                break
            if rc == 0:
                ok += 1
            else:
                fail += 1
        self._stopped = self.cancelled or self.isInterruptionRequested()
        head = "中止しました" if self._stopped else "完了しました"
        self.done.emit(f"{head}  ({ok}話作成 / {skip}スキップ / {fail}失敗)", ok, skip, fail)


# ---------------------------------------------------------------- painting widgets
def draw_tick(p, rect, color, width=1.7):
    r = QRectF(rect)
    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(QPen(color, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    x, y, w, h = r.x(), r.y(), r.width(), r.height()
    p.drawPolyline(QPolygonF([
        QPointF(x + w * 0.18, y + h * 0.52),
        QPointF(x + w * 0.42, y + h * 0.76),
        QPointF(x + w * 0.84, y + h * 0.26),
    ]))
    p.restore()


def brand_pixmap(size):
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    s = size
    rect = QRectF(s * 0.10, s * 0.21, s * 0.80, s * 0.60)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(qcol("bone"), max(1.0, s * 0.065)))
    p.drawRoundedRect(rect, s * 0.05, s * 0.05)
    p.setPen(QPen(qcol("amber"), max(1.2, s * 0.085), Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(s * 0.62, s * 0.04), QPointF(s * 0.38, s * 0.96))
    p.end()
    return pm


def theme_icon(name, size=16):
    """テーマの雰囲気を示す小さな見本アイコン（背景色＋アクセント色）。"""
    colors = THEMES.get(name, THEMES[DEFAULT_THEME])["colors"]
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    r = QRectF(1.0, 1.0, size - 2.0, size - 2.0)
    path = QPainterPath()
    path.addRoundedRect(r, 4, 4)
    p.save()
    p.setClipPath(path)
    p.fillRect(r, QColor(colors["win"]))
    p.fillRect(QRectF(r.center().x(), r.top(), r.width() / 2, r.height()),
               QColor(colors["amber"]))
    p.restore()
    p.setPen(QPen(QColor(colors["line_strong"]), 1))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(r, 4, 4)
    p.end()
    return QIcon(pm)


def make_icon(kind, color, size=14):
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    c = QColor(color)
    if kind == "snap":
        p.setPen(QPen(c, 1.15))
        m, L = 1.6, 4.5
        p.drawPolyline(QPolygonF([QPointF(m, m + L), QPointF(m, m), QPointF(m + L, m)]))
        p.drawPolyline(QPolygonF([QPointF(size - m - L, m), QPointF(size - m, m), QPointF(size - m, m + L)]))
        p.drawPolyline(QPolygonF([QPointF(size - m, size - m - L), QPointF(size - m, size - m), QPointF(size - m - L, size - m)]))
        p.drawPolyline(QPolygonF([QPointF(m + L, size - m), QPointF(m, size - m), QPointF(m, size - m - L)]))
        p.setPen(QPen(QColor(c.red(), c.green(), c.blue(), 170), 1.0))
        p.drawEllipse(QPointF(size / 2, size / 2), 2.4, 2.4)
    p.end()
    return QIcon(pm)


def file_glyph(w=12, h=14, color=None):
    pm = QPixmap(w * 2, h * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(QPen(QColor(color or COL["faint"]), 1.0))
    p.setBrush(Qt.NoBrush)
    p.drawPolyline(QPolygonF([QPointF(2.5, 1.5), QPointF(7, 1.5), QPointF(10, 4.5),
                              QPointF(10, 12.5), QPointF(2.5, 12.5), QPointF(2.5, 1.5)]))
    p.drawPolyline(QPolygonF([QPointF(7, 1.5), QPointF(7, 4.5), QPointF(10, 4.5)]))
    p.end()
    return pm


class Dot(QWidget):
    def __init__(self, tone="ok", parent=None):
        super().__init__(parent)
        self._tone = tone
        self.setFixedSize(7, 7)

    def set_tone(self, tone):
        if tone != self._tone:
            self._tone = tone
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if self._tone == "idle":
            p.setPen(QPen(qcol("mute"), 1.0))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(1.5, 1.5, 4, 4))
        elif self._tone == "alert":
            p.setPen(Qt.NoPen)
            p.setBrush(qcol("red"))
            p.drawEllipse(QRectF(1, 1, 5, 5))
        else:
            p.setPen(Qt.NoPen)
            p.setBrush(qcol("amber"))
            p.drawEllipse(QRectF(1, 1, 5, 5))


class StatusChip(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chip")
        self.setFixedHeight(24)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 0, 9, 0)
        lay.setSpacing(7)
        self.dot = Dot("ok")
        self.label = QLabel("")
        self.label.setObjectName("chipText")
        lay.addWidget(self.dot)
        lay.addWidget(self.label)
        self.tone = "ok"

    def set_state(self, text, tone="ok"):
        self.label.setText(text)
        self.dot.set_tone(tone)
        self.tone = tone


class BrandMark(QWidget):
    def __init__(self, size=18, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._size = size

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        s = self._size
        rect = QRectF(s * 0.10, s * 0.21, s * 0.80, s * 0.60)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(qcol("bone"), max(1.0, s * 0.065)))
        p.drawRoundedRect(rect, s * 0.05, s * 0.05)
        p.setPen(QPen(qcol("amber"), max(1.2, s * 0.085), Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(s * 0.62, s * 0.04), QPointF(s * 0.38, s * 0.96))


class LeaderDial(QWidget):
    def __init__(self, size=200, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._size = size

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        s = self._size
        cx = cy = s / 2
        line = QColor(COL["line_strong"])
        for r, a in ((0.87, 140), (0.69, 76), (0.38, 72)):
            p.setPen(QPen(QColor(line.red(), line.green(), line.blue(), a), 1.0))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(cx, cy), s * r / 2, s * r / 2)
        p.setPen(QPen(QColor(line.red(), line.green(), line.blue(), 140), 1.0))
        p.drawLine(QPointF(cx, s * 0.04), QPointF(cx, s * 0.16))
        p.drawLine(QPointF(cx, s * 0.84), QPointF(cx, s * 0.96))
        p.drawLine(QPointF(s * 0.04, cy), QPointF(s * 0.16, cy))
        p.drawLine(QPointF(s * 0.84, cy), QPointF(s * 0.96, cy))
        p.setPen(QPen(QColor(line.red(), line.green(), line.blue(), 42), 1.0))
        p.drawLine(QPointF(cx, s * 0.30), QPointF(cx, s * 0.70))
        p.drawLine(QPointF(s * 0.30, cy), QPointF(s * 0.70, cy))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(COL["mute"]))
        p.drawEllipse(QPointF(cx, cy), 1.6, 1.6)
        # center: spliced film mark
        w = s * 0.15
        rect = QRectF(cx - w, cy - w * 0.7, w * 2, w * 1.4)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(qcol("amber", 150), 1.0))
        p.drawRoundedRect(rect, 1.5, 1.5)
        p.setPen(QPen(qcol("amber"), 1.7, Qt.SolidLine, Qt.RoundCap))
        p.drawLine(QPointF(cx + w * 0.4, cy - w * 1.05), QPointF(cx - w * 0.4, cy + w * 1.05))


class Swatch(QWidget):
    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setFixedSize(12, 8)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        r = QRectF(0.5, 0.5, 11, 7)
        if self.kind == "frame":
            p.setBrush(QColor(COL["frame"]))
            p.setPen(QPen(qcol("line_strong"), 1))
            p.drawRect(r)
        elif self.kind == "gap":
            p.setBrush(QColor(COL["film"]))
            p.setPen(QPen(qcol("line_soft"), 1))
            p.drawRect(r)
            p.setClipRect(r)
            p.setPen(QPen(qcol("film_ink", 40), 1))
            for x in range(-6, 16, 4):
                p.drawLine(QPointF(x, 9), QPointF(x + 9, 0))
        elif self.kind == "lock":
            p.setBrush(QColor(COL["film"]))
            p.setPen(QPen(qcol("line_soft"), 1))
            p.drawRect(r)
            p.setPen(QPen(qcol("mute"), 1.4))
            p.drawLine(QPointF(4.5, 2.5), QPointF(4.5, 6.5))
            p.drawLine(QPointF(7.5, 2.5), QPointF(7.5, 6.5))
        elif self.kind == "exclude":
            p.setBrush(QColor(COL["film"]))
            p.setPen(QPen(qcol("faint"), 1))
            p.drawRect(r)
            p.setPen(QPen(qcol("faint"), 1.4))
            p.drawLine(QPointF(4.0, 2.0), QPointF(8.0, 6.0))
            p.drawLine(QPointF(4.0, 6.0), QPointF(8.0, 2.0))
        else:
            p.setBrush(qcol("amber", 28))
            p.setPen(QPen(qcol("amber"), 1))
            p.drawRect(r)


class AmberCheck(QCheckBox):
    """QSSで四角を作り、チェック/ダッシュを自前で描く。"""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, e):
        super().paintEvent(e)
        st = self.checkState()
        if st == Qt.Unchecked:
            return
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        rect = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, opt, self)
        if rect.isNull() or not rect.isValid():
            rect = QRect(0, 0, 14, 14)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        if st == Qt.PartiallyChecked:
            p.setPen(QPen(qcol("on_accent"), 1.8, Qt.SolidLine, Qt.RoundCap))
            cy = rect.center().y()
            p.drawLine(QPointF(rect.left() + 3.5, cy), QPointF(rect.right() - 3.5, cy))
        else:
            draw_tick(p, QRectF(rect).adjusted(1.5, 1.5, -1.5, -1.5),
                      qcol("on_accent") if self.isEnabled() else qcol("on_accent_dim"), 1.7)
        p.end()


class CheckHeader(QHeaderView):
    toggle_all = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(Qt.Horizontal, parent)
        self._checked = True
        self._partial = False
        self._interactive = True
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setFixedHeight(32)

    def set_state(self, checked, partial):
        self._checked = checked
        self._partial = partial
        self.update()

    def set_interactive(self, on):
        self._interactive = on
        self.update()

    def paintSection(self, painter, rect, logicalIndex):
        super().paintSection(painter, rect, logicalIndex)
        if logicalIndex != 0:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        box = QRectF(rect.center().x() - 7, rect.center().y() - 7, 14, 14)
        if self._checked or self._partial:
            painter.setBrush(qcol("amber") if self._interactive else qcol("accent_deep"))
            painter.setPen(QPen(qcol("amber") if self._interactive else qcol("accent_deep"), 1))
            painter.drawRoundedRect(box, 2, 2)
            if self._partial:
                painter.setPen(QPen(qcol("on_accent"), 1.8, Qt.SolidLine, Qt.RoundCap))
                painter.drawLine(QPointF(box.left() + 3.5, box.center().y()),
                                 QPointF(box.right() - 3.5, box.center().y()))
            else:
                draw_tick(painter, box.adjusted(1.5, 1.5, -1.5, -1.5), qcol("on_accent"), 1.7)
        else:
            painter.setBrush(QColor(COL["panel"]))
            painter.setPen(QPen(qcol("line_strong"), 1))
            painter.drawRoundedRect(box, 2, 2)
        painter.restore()

    def mousePressEvent(self, e):
        if self._interactive and self.logicalIndexAt(e.pos()) == 0:
            new = True if self._partial else not self._checked
            self.toggle_all.emit(new)
            e.accept()
            return
        super().mousePressEvent(e)


class CueTable(QTableWidget):
    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self.viewport())
        p.setPen(QPen(qcol("line_soft"), 1))
        w = self.viewport().width()
        for r in range(self.rowCount()):
            y = self.rowViewportPosition(r) + self.rowHeight(r) - 1
            p.drawLine(0, y, w, y)
        p.end()


class ElidedLabel(QLabel):
    def __init__(self, elide=Qt.ElideRight, color=None, parent=None):
        super().__init__(parent)
        self._elide = elide
        self._color = QColor(color or COL["dim"])
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.setTextInteractionFlags(Qt.NoTextInteraction)

    def set_color(self, color):
        self._color = QColor(color)
        self.update()

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(min(640, fm.horizontalAdvance(self.text()) + 4), fm.height() + 2)

    def minimumSizeHint(self):
        return QSize(60, QFontMetrics(self.font()).height() + 2)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(self._color)
        fm = QFontMetrics(self.font())
        text = fm.elidedText(self.text(), self._elide, max(0, self.width()))
        p.drawText(self.rect(), int(self.alignment() | Qt.AlignVCenter), text)


class FilmStrip(QWidget):
    row_selected = Signal(int)
    # 境界マーカーのドラッグ確定 (行, 列, 時刻, 吸着理由)
    boundary_moved = Signal(int, int, float, str)
    # 右クリックメニューで固定/解除を要求 (行, 列)
    boundary_lock_toggled = Signal(int, int)
    # 右クリックメニューで自動検出の除外/解除を要求 (行, 列)
    boundary_exclusion_toggled = Signal(int, int)
    # 固定中の境界をドラッグしようとした (行, 列)
    boundary_drag_refused = Signal(int, int)
    # ルーラーのドラッグで検出範囲を選択した (開始秒, 終了秒)
    range_selected = Signal(float, float)
    # ルーラーの右クリックメニューで検出範囲の解除を要求
    range_cleared = Signal()

    RULER_H = 20
    FILM_H = 72
    PERF_H = 10
    # 境界マーカーのつかめる画面上の距離(px)。秒へは現在の表示幅（拡大率）
    # から変換するため、ウィンドウ幅や将来のズームに応じて自動的に変わる。
    GRAB_PX = 7.0
    # 同じ時刻に開始・終了の2つの境界がある場合に、ハンドルを左右へ
    # ずらす距離(px)。重なって片方しか操作できない状態を避ける。
    OVERLAP_OFFSET_PX = 8.0
    # スナップを開始する画面上の距離(px)。候補の妥当性も加味して選ぶ。
    SNAP_PX = 9.0
    # 候補の近さをスコアへ加える重み。根拠(evidence)より小さくし、
    # 「近いだけの弱い候補」が強い候補に勝ちすぎないようにする。
    SNAP_PROXIMITY_WEIGHT = 22.0
    # 同じ位置の候補とみなす許容誤差(秒)。重複候補の整理にも使う。
    CANDIDATE_EPS = 1e-3

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(self.RULER_H + self.FILM_H)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.ArrowCursor)
        self.setAccessibleName("話の並び")
        self.setAccessibleDescription(
            "選択中の話の開始・終了マーカーをドラッグして境界を調整できます。"
            "右クリックで固定・自動検出の除外を切り替えられます。"
            "ルーラーをドラッグすると検出範囲を指定できます。")
        self.cuts = []
        self.D = 0.0
        self.checked = []
        self.longs = []
        # 話数ラベルの生成元。Job.episode_label を渡すことで、
        # CueTable と同じ first 由来の話数を表示する。
        self._episode_label = None
        self.selected = -1
        self.hover = -1
        self.written = set()
        self.active_row = None
        self.playhead_t = None
        # 境界補正の解析状態（解析済み/解析中/未解析）を境界ごとに表示する。
        # 要素は (行, 列) で、列は 3=開始 / 4=終了。
        self.snap_done = set()
        self.snap_active = None
        self.scanning = False
        self._scan_phase = 0.0
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(33)
        self._scan_timer.timeout.connect(self._tick_scan)
        # 境界の固定状態とスナップ候補（Jobから渡される）。
        self.locked = set()
        self.excluded = set()
        self.candidates = {}
        # 指定範囲スキャンの対象範囲 (開始秒, 終了秒)。None なら全体。
        self.scan_range = None
        # ルーラー上でドラッグ中の範囲 (アンカー秒, 現在秒)。
        self._range_drag = None
        # 単体で使う場合（テスト・プレビュー）は編集可能を既定にし、
        # Win側が処理中だけ set_editable(False) で止める。
        self.editable = True
        self.hover_boundary = None
        # ドラッグ中の状態。確定はマウスを離した時点で行う。
        self._drag = None            # (行, 列)
        self._drag_raw_t = 0.0       # マウス位置の時刻
        self._drag_t = 0.0           # スナップ適用後の時刻
        self._drag_candidate = None  # 吸着中の候補
        self._drag_snapped = False   # マウスが候補の吸着範囲内にあるか
        self._drag_moved = False

    # ---------- data ----------
    def set_data(self, cuts, D, checked, longs, episode_label=None):
        cuts = list(cuts)
        if len(cuts) != len(self.cuts):
            self._cancel_drag(update=False)
            self.hover_boundary = None
        elif self._drag is not None and cuts != self.cuts:
            # 表示中のJobが切り替わるなど、ドラッグ対象の値が外部から
            # 変わった場合は、古い位置のまま確定しないよう中止する。
            self._cancel_drag(update=False)
        self.cuts = cuts
        self.D = max(float(D), 0.0)
        self.checked = list(checked)
        self.longs = list(longs)
        self._episode_label = episode_label
        if self.selected >= len(self.cuts):
            self.selected = len(self.cuts) - 1
        if self.selected < -1:
            self.selected = -1
        self.update()

    def set_boundary_state(self, locked=None, candidates=None, excluded=None):
        """境界の固定・除外状態とスナップ候補を更新する。

        Args:
            locked: 固定された境界 {(行, 列), ...}（列3=開始 / 4=終了）
            candidates: {(行, 列): [BoundaryCandidate, ...]} 自動補正が
                見つけた候補。Job単位で保持されているものを渡す。
            excluded: 自動検出の対象外にした境界 {(行, 列), ...}
        """
        locked = set(locked or ())
        candidates = dict(candidates or {})
        excluded = set(excluded or ())
        if (locked != self.locked or candidates != self.candidates
                or excluded != self.excluded):
            self.locked = locked
            self.candidates = candidates
            self.excluded = excluded
            if self._drag is not None and self._boundary_is_locked(*self._drag):
                self._cancel_drag()
            self.update()

    def set_scan_range(self, scan_range):
        """検出対象の時間範囲を設定する（None なら全体）。

        実行前からタイムライン上で対象範囲を確認できるよう、範囲外を
        暗くして境界線と時刻を描く。描画のみで検出処理は開始しない。
        """
        rng = None
        if scan_range is not None:
            try:
                lo, hi = float(scan_range[0]), float(scan_range[1])
            except (TypeError, ValueError, IndexError):
                rng = None
            else:
                if math.isfinite(lo) and math.isfinite(hi) and hi > lo:
                    rng = (lo, hi)
        if rng != self.scan_range:
            self.scan_range = rng
            self.update()

    def set_editable(self, editable):
        """境界のドラッグ・固定操作を許可する（処理中は無効化）。"""
        editable = bool(editable)
        if editable != self.editable:
            self.editable = editable
            if not editable:
                self._cancel_drag()
                self._range_drag = None
            self.update()

    def episode_label(self, index):
        """カットindexに対応する話数ラベルを返す。

        Jobから渡された生成関数（Job.episode_label）を優先する。
        未設定時は従来どおり1始まりの行番号を使う。
        """
        if self._episode_label is not None:
            return self._episode_label(index)
        return format_episode_number(index + 1)

    def set_selected(self, row):
        if row != self.selected:
            if self._drag is not None and self._drag[0] != row:
                self._cancel_drag(update=False)
            self.selected = row
            self.update()

    def set_progress(self, fraction, jobs):
        jobs = list(jobs or [])
        if not jobs:
            self.clear_progress()
            return
        fraction = min(1.0, max(0.0, float(fraction)))
        n = len(jobs)
        f = fraction * n
        idx = min(n, int(f))
        self.written = set(jobs[:idx])
        if idx >= n:
            self.active_row = None
            self.playhead_t = None
        else:
            row = jobs[idx]
            within = f - idx
            self.active_row = row
            if 0 <= row < len(self.cuts):
                s, e = self.cuts[row]
                self.playhead_t = s + (e - s) * within
            else:
                self.playhead_t = None
        self.update()

    def finish_progress(self, jobs):
        self.written = set(jobs or [])
        self.active_row = None
        self.playhead_t = None
        self.update()

    def clear_progress(self):
        self.written = set()
        self.active_row = None
        self.playhead_t = None
        self.update()

    def start_scan(self):
        self.scanning = True
        self._scan_phase = 0.0
        self._scan_timer.start()
        self.update()

    def stop_scan(self):
        self.scanning = False
        self._scan_timer.stop()
        self.update()

    def _tick_scan(self):
        self._scan_phase = (self._scan_phase + 0.018) % 1.0
        self.update()

    def set_snap_state(self, done, active):
        """境界補正の解析状態を更新する。

        Args:
            done: 解析が終わった境界の集合 {(行, 列), ...}
            active: いま解析中の境界 (行, 列)。なければ None
        """
        done = set(done or ())
        active = tuple(active) if active is not None else None
        if done != self.snap_done or active != self.snap_active:
            self.snap_done = done
            self.snap_active = active
            self.update()

    def clear_snap_state(self):
        """境界補正の解析状態を消す（補正終了・別Job表示時）。"""
        self.set_snap_state((), None)

    # ---------- geometry ----------
    def _x(self, t):
        if self.D <= 0:
            return 0.0
        return min(max(t / self.D, 0.0), 1.0) * self.width()

    def _film_rect(self):
        return QRectF(0.5, self.RULER_H, max(0, self.width() - 1), self.FILM_H)

    def _frame_top(self):
        return self.RULER_H + self.PERF_H + 4

    def _frame_h(self):
        return self.FILM_H - 2 * self.PERF_H - 8

    def _frame_rects(self):
        rects = []
        for s, e in self.cuts:
            x1, x2 = self._x(s), self._x(e)
            rects.append(QRectF(x1, self._frame_top(), max(0.0, x2 - x1), self._frame_h()))
        return rects

    def _hit(self, pos):
        if not (self.RULER_H <= pos.y() <= self.RULER_H + self.FILM_H):
            return -1
        for i, r in enumerate(self._frame_rects()):
            if r.left() <= pos.x() <= r.right():
                return i
        return -1

    def _boundary_hit(self, pos):
        """選択中の話の開始/終了マーカー上なら (行, 列) を返す。

        マーカーの当たり判定は画面上の距離で行い、線の太さに依存しない。
        選択中の話の2本（開始・終了）に加え、同じ時刻にある隣接話の
        境界も左右へずらしたハンドルとして個別に判定する。
        """
        if not (0 <= self.selected < len(self.cuts)) or self.D <= 0:
            return None
        if not (0 <= pos.y() <= self.height()):
            return None
        best = None
        for row, col, hx, _secondary in self._selected_handles():
            dx = abs(hx - pos.x())
            if dx <= self.GRAB_PX and (best is None or dx < best[0]):
                best = (dx, row, col)
        return best[1:] if best is not None else None

    def _boundary_is_locked(self, row, col):
        """その境界自身が固定されているか。

        隣接する話の開始・終了と時刻が同じでも、固定状態は共有しない。
        片方を固定しても、もう片方は編集できる。
        """
        return (row, col) in self.locked

    def _boundary_is_excluded(self, row, col):
        """その境界が自動検出の対象外か（固定とは独立）。"""
        return (row, col) in self.excluded

    def _range_marker_x(self):
        """ルーラー上で検出範囲の境界に置く目盛りのx座標を返す。"""
        if self.scan_range is None or self.D <= 0:
            return None
        return self._x(self.scan_range[0]), self._x(self.scan_range[1])

    def _px_per_sec(self):
        if self.D <= 0 or self.width() <= 0:
            return 0.0
        return self.width() / self.D

    def _time_from_x(self, x):
        if self.D <= 0 or self.width() <= 0:
            return 0.0
        return min(max(x / self.width(), 0.0), 1.0) * self.D

    def _selected_handles(self):
        """選択中の話の境界と、同位置にある隣接境界のハンドル一覧。

        Returns:
            [(行, 列, x座標, 隣接境界か), ...]
        """
        if not (0 <= self.selected < len(self.cuts)):
            return []
        row = self.selected
        s, e = self.cuts[row]
        eps = self.CANDIDATE_EPS
        handles = [
            (row, 3, self._x(s), False),
            (row, 4, self._x(e), False),
        ]
        if row > 0 and abs(s - self.cuts[row - 1][1]) <= eps:
            handles.append((row - 1, 4,
                            self._x(s) - self.OVERLAP_OFFSET_PX, True))
        if row + 1 < len(self.cuts) and abs(e - self.cuts[row + 1][0]) <= eps:
            handles.append((row + 1, 3,
                            self._x(e) + self.OVERLAP_OFFSET_PX, True))
        return handles

    def _drag_limits(self, row, col):
        """マーカーをドラッグできる時刻範囲を返す。

        Win側の on_boundary_moved と同じ規則で計算し、ドラッグ中の表示と
        確定値が食い違わないようにする。開始は前話の終了より前へ、
        終了は次話の開始より後へは動かせない。同位置にある隣接境界も
        越えられない（相手を動かしたい場合は相手のハンドルを使う）。
        既に順序に反した状態で範囲が空になる場合だけ、直せる向きへ
        動かせるよう下限と上限の間を許す（確定時に全体を直す）。
        """
        if not (0 <= row < len(self.cuts)):
            return 0.0, self.D
        s, e = self.cuts[row]
        lo, hi = 0.0, self.D
        if col == 3:
            if row > 0:
                lo = max(lo, self.cuts[row - 1][1])
            hi = min(hi, e)
        else:
            lo = max(lo, s)
            if row + 1 < len(self.cuts):
                hi = min(hi, self.cuts[row + 1][0])
        return min(lo, hi), max(lo, hi)

    def _candidate_pool(self, row, col, lo=None, hi=None):
        """ドラッグ先として選べる候補を、重複を整理して返す。

        自動補正が実際に検出した黒フレーム・無音・場面転換・音声変化の
        候補と、現在の境界位置を使う。動画範囲外や隣接話を追い越す
        候補は「境界として不適切」なので除外する。候補はその境界自身の
        ものだけを使い、同位置の隣接境界の候補は混ぜない。
        """
        if not (0 <= row < len(self.cuts)):
            return []
        if lo is None or hi is None:
            lo, hi = self._drag_limits(row, col)
        items = list(self.candidates.get((row, col), ()) or ())
        # 現在の境界位置も常に候補にする（候補が無い境界でも元へ戻せる）。
        items.append(BoundaryCandidate(
            pos=self.cuts[row][0 if col == 3 else 1], existing=True))
        eps = self.CANDIDATE_EPS
        valid = []
        for c in items:
            try:
                pos = float(getattr(c, "pos", float("nan")))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(pos):
                continue
            if pos < -eps or pos > self.D + eps:
                continue
            if pos < lo - eps or pos > hi + eps:
                continue
            pos = min(max(pos, lo), hi)
            item = c.copy() if isinstance(c, BoundaryCandidate) else \
                BoundaryCandidate(pos=pos)
            item.pos = pos
            valid.append(item)
        valid.sort(key=lambda c: c.pos)
        merged = []
        for c in valid:
            for m in merged:
                if abs(m.pos - c.pos) <= eps:
                    m.merge(c, tol=eps)
                    break
            else:
                merged.append(c)
        return merged

    def _movable_candidates(self, row, col):
        """現在位置以外へドラッグできる候補を返す（ホバー時の案内用）。"""
        if not (0 <= row < len(self.cuts)):
            return []
        cur = self.cuts[row][0 if col == 3 else 1]
        return [c for c in self._candidate_pool(row, col)
                if abs(c.pos - cur) > self.CANDIDATE_EPS]

    def _candidate_score(self, cand, dist_px):
        """候補の総合スコア。検出根拠に近さと状態ボーナスを加える。"""
        pos = float(cand.pos)
        evidence = float(getattr(cand, "evidence", 0.0))
        bonus = 0.0
        if getattr(cand, "chosen", False):
            bonus += 12.0
        if getattr(cand, "existing", False):
            bonus += 8.0
        if getattr(cand, "manual", False):
            bonus += 6.0
        if getattr(cand, "duration", False):
            bonus += 6.0
        # いま吸着している候補には少しだけ残りやすくして、境界付近での
        # ちらつき（候補間の往復）を抑える。
        if self._drag_candidate is not None and abs(
                float(getattr(self._drag_candidate, "pos", -1e9)) - pos) <= 0.3:
            bonus += 6.0
        return evidence + bonus + self.SNAP_PROXIMITY_WEIGHT * (
            1.0 - dist_px / self.SNAP_PX)

    def _candidate_label(self, row, col, cand):
        """吸着理由の表示ラベルを返す。

        以前の自動補正で保存された候補が現在位置と離れている場合、
        「現在の境界」と誤って表示しないようにする。
        """
        label = cand.source_label
        if label == "現在の境界" and 0 <= row < len(self.cuts):
            cur = self.cuts[row][0 if col == 3 else 1]
            if abs(cand.pos - cur) > self.CANDIDATE_EPS:
                return "検出済み候補"
        return label

    def _snap_candidate(self, row, col, raw_t, lo=0.0, hi=None):
        """生のドラッグ位置に最も適した候補を返す。

        画面上の距離（SNAP_PX）以内にある候補だけを対象にし、近さだけで
        なく黒フレーム・無音・場面転換などの根拠(evidence)も加味する。
        範囲内に候補が無い場合は、直前まで吸着していた候補を維持する。
        候補以外の自由な時刻へは移動させない。

        Returns:
            (吸着後の時刻, 吸着した候補)。移動できる候補が無い場合は
            現在の境界位置と None。
        """
        if hi is None:
            hi = self.D
        pps = self._px_per_sec()
        if pps <= 0.0:
            return raw_t, None
        pool = self._candidate_pool(row, col, lo, hi)
        if not pool:
            cur = (self.cuts[row][0 if col == 3 else 1]
                   if 0 <= row < len(self.cuts) else raw_t)
            return cur, None
        radius = self.SNAP_PX
        best = None
        for c in pool:
            dist_px = abs(c.pos - raw_t) * pps
            if dist_px > radius:
                continue
            score = self._candidate_score(c, dist_px)
            if best is None or score > best[0]:
                best = (score, c)
        if best is not None:
            return best[1].pos, best[1]

        # マウスが候補から離れている間は、直前まで吸着していた候補に
        # 留める。これにより、マウスを離した位置が候補以外になることはない。
        last = self._drag_candidate
        if last is not None:
            try:
                last_pos = float(last.pos)
            except (TypeError, ValueError):
                last_pos = None
            if last_pos is not None:
                for c in pool:
                    if abs(c.pos - last_pos) <= self.CANDIDATE_EPS:
                        return c.pos, c
        # 直前の吸着先が無い場合は、現在の境界位置に最も近い候補へ戻す。
        cur = self.cuts[row][0 if col == 3 else 1]
        base = min(pool, key=lambda c: abs(c.pos - cur))
        return base.pos, base

    # ---------- boundary drag ----------
    def _start_drag(self, row, col, pos):
        if not self.editable or self.D <= 0:
            return False
        if self._boundary_is_locked(row, col):
            self.boundary_drag_refused.emit(row, col)
            return False
        if not (0 <= row < len(self.cuts)):
            return False
        self.setFocus(Qt.MouseFocusReason)
        self._drag = (row, col)
        lo, hi = self._drag_limits(row, col)
        self._drag_raw_t = min(max(self._time_from_x(pos.x()), lo), hi)
        self._drag_t = self._drag_raw_t
        self._drag_candidate = None
        self._drag_snapped = False
        self._drag_moved = False
        self._update_drag(pos)
        self.update()
        return True

    def _update_drag(self, pos):
        if self._drag is None:
            return
        row, col = self._drag
        lo, hi = self._drag_limits(row, col)
        raw = min(max(self._time_from_x(pos.x()), lo), hi)
        origin = self.cuts[row][0 if col == 3 else 1]
        snapped_t, cand = self._snap_candidate(row, col, raw, lo, hi)
        pps = self._px_per_sec()
        self._drag_raw_t = raw
        if cand is None:
            # 移動できる候補が無い場合は、現在位置から動かさない。
            # （マウスを離しても確定しない）
            self._drag_t = origin
            self._drag_candidate = None
            self._drag_snapped = False
            self._drag_moved = False
        else:
            self._drag_t = snapped_t
            self._drag_candidate = cand
            # マウスが候補の吸着範囲内にあるか（吸着表示の切り替えに使う）。
            self._drag_snapped = (
                pps > 0.0
                and abs(snapped_t - raw) * pps <= self.SNAP_PX + 1e-6)
            # 元の位置から候補へ移った場合だけ「変更あり」とする。
            self._drag_moved = abs(snapped_t - origin) > 1e-3
        self.update()

    def _finish_drag(self, commit=True):
        if self._drag is None:
            return
        row, col = self._drag
        t = self._drag_t
        moved = self._drag_moved
        cand = self._drag_candidate
        label = self._candidate_label(row, col, cand) if cand is not None else ""
        self._drag = None
        self._drag_candidate = None
        self._drag_snapped = False
        self._drag_moved = False
        self.update()
        # 候補が無い（=自由な時刻しかない）場合は確定しない。
        if commit and moved and cand is not None:
            self.boundary_moved.emit(row, col, t, label)

    def _cancel_drag(self, update=True):
        if self._drag is None:
            return
        self._drag = None
        self._drag_candidate = None
        self._drag_snapped = False
        self._drag_moved = False
        if update:
            self.update()

    # ---------- scan range drag (ruler) ----------
    def _start_range_drag(self, pos):
        """ルーラーのドラッグで検出範囲の選択を開始する。"""
        if not self.editable or self.D <= 0:
            return False
        self.setFocus(Qt.MouseFocusReason)
        t = self._time_from_x(pos.x())
        self._range_drag = (t, t)
        self.setCursor(Qt.CrossCursor)
        self.update()
        return True

    def _update_range_drag(self, pos):
        if self._range_drag is None:
            return
        anchor, _current = self._range_drag
        self._range_drag = (anchor, self._time_from_x(pos.x()))
        self.update()

    def _finish_range_drag(self):
        if self._range_drag is None:
            return
        a, b = self._range_drag
        self._range_drag = None
        lo, hi = min(a, b), max(a, b)
        self.unsetCursor()
        self.update()
        # 1秒未満のクリックは範囲指定として扱わない（誤操作防止）。
        if hi - lo >= 1.0:
            self.range_selected.emit(lo, hi)

    def _cancel_range_drag(self, update=True):
        if self._range_drag is None:
            return
        self._range_drag = None
        self.unsetCursor()
        if update:
            self.update()

    # ---------- events ----------
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            hit = self._boundary_hit(e.position())
            if hit is not None:
                row, col = hit
                if self.editable and not self._boundary_is_locked(row, col):
                    # 同位置にある隣接境界のハンドルをつかんだ場合は、
                    # その話へ選択を移してから編集する（どちらの境界を
                    # 操作しているか分かるようにする）。
                    if row != self.selected:
                        self.row_selected.emit(row)
                    self._start_drag(row, col, e.position())
                    e.accept()
                    return
                if self.editable:
                    # 固定中の境界: ドラッグは開始せず、理由を通知する。
                    self.boundary_drag_refused.emit(row, col)
                    e.accept()
                    return
            if (self.editable and self.D > 0
                    and e.position().y() <= self.RULER_H):
                # ルーラー上は検出範囲のドラッグ選択に使う。
                self._start_range_drag(e.position())
                e.accept()
                return
            i = self._hit(e.position())
            if i >= 0:
                self.setFocus(Qt.MouseFocusReason)
                self.row_selected.emit(i)
                e.accept()
                return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._range_drag is not None:
            if not (e.buttons() & Qt.LeftButton):
                self._finish_range_drag()
                return
            self._update_range_drag(e.position())
            e.accept()
            return
        if self._drag is not None:
            if not (e.buttons() & Qt.LeftButton):
                # ウィンドウ外などでリリースを取りこぼした場合も確定する。
                self._finish_drag(commit=True)
                return
            self._update_drag(e.position())
            # 吸着中はハンドカーソルにして、候補に載っていることを示す。
            self.setCursor(Qt.PointingHandCursor if self._drag_snapped
                           else Qt.SizeHorCursor)
            e.accept()
            return
        hit = self._boundary_hit(e.position())
        if hit != self.hover_boundary:
            self.hover_boundary = hit
            self.update()
        if hit is not None:
            row, col = hit
            t = self.cuts[row][0 if col == 3 else 1]
            part = "開始" if col == 3 else "終了"
            head = f"{self.episode_label(row)} の{part} {fmt(t)}"
            if row != self.selected:
                # 同じ時刻にある隣接話の境界を独立したハンドルとして表示。
                head += "（同位置の別境界）"
            locked = self._boundary_is_locked(row, col)
            excluded = self._boundary_is_excluded(row, col)
            if locked:
                self.setToolTip(head + "\n固定中の境界です（右クリックで固定を解除）")
                self.setCursor(Qt.ForbiddenCursor if self.editable else Qt.ArrowCursor)
            else:
                movable = self._movable_candidates(row, col)
                suffix = (" / 自動検出の対象外（右クリックで解除）"
                          if excluded else " / 右クリックで固定")
                if movable:
                    self.setToolTip(
                        head + f"\nドラッグで候補へ移動（{len(movable)}箇所）"
                        + suffix)
                    self.setCursor(Qt.SizeHorCursor if self.editable
                                   else Qt.ArrowCursor)
                else:
                    self.setToolTip(
                        head + "\n移動先の候補がありません"
                        "（自動補正の候補が必要です）" + suffix)
                    self.setCursor(Qt.ArrowCursor)
            self.hover = -1
            super().mouseMoveEvent(e)
            return
        if (self.D > 0 and e.position().y() <= self.RULER_H):
            # ルーラー上では検出範囲を選択できる。
            hint = "ドラッグで検出対象の範囲を選択"
            if self.scan_range is not None:
                hint += "（右クリックで範囲指定を解除）"
            self.setToolTip(hint)
            self.setCursor(Qt.CrossCursor if self.editable else Qt.ArrowCursor)
            self.hover = -1
            super().mouseMoveEvent(e)
            return
        i = self._hit(e.position())
        if i != self.hover:
            self.hover = i
            if i >= 0 and i < len(self.cuts):
                s, e_ = self.cuts[i]
                self.setToolTip(f"{self.episode_label(i)}  {fmt(s)}  →  {fmt(e_)}")
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setToolTip("")
                self.setCursor(Qt.ArrowCursor)
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._range_drag is not None:
            self._finish_range_drag()
            e.accept()
            return
        if e.button() == Qt.LeftButton and self._drag is not None:
            self._finish_drag(commit=True)
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def contextMenuEvent(self, e):
        """選択中の境界マーカー、またはルーラーのメニューを開く。"""
        if self._drag is not None:
            self._cancel_drag()
        if self._range_drag is not None:
            self._cancel_range_drag()
        hit = self._boundary_hit(e.pos())
        if hit is None:
            if (self.editable and self.D > 0
                    and e.pos().y() <= self.RULER_H):
                menu = QMenu(self)
                if self.scan_range is not None:
                    act = menu.addAction("検出範囲の指定を解除")
                    act.triggered.connect(
                        lambda _checked=False: self.range_cleared.emit())
                else:
                    act = menu.addAction(
                        "ルーラーをドラッグして検出範囲を指定")
                    act.setEnabled(False)
                menu.exec(e.globalPos())
                e.accept()
                return
            super().contextMenuEvent(e)
            return
        if not self.editable:
            super().contextMenuEvent(e)
            return
        row, col = hit
        t = self.cuts[row][0 if col == 3 else 1]
        part = "開始" if col == 3 else "終了"
        menu = QMenu(self)
        label = f"{self.episode_label(row)} の{part} {fmt(t)}"
        if self._boundary_is_locked(row, col):
            act = menu.addAction(f"{label} の固定を解除")
        else:
            act = menu.addAction(f"{label} を固定")
        act.setEnabled(self.editable)
        act.triggered.connect(
            lambda _checked=False, r=row, c=col:
            self.boundary_lock_toggled.emit(r, c))
        menu.addSeparator()
        if self._boundary_is_excluded(row, col):
            act = menu.addAction("自動検出の対象外を解除")
        else:
            act = menu.addAction("自動検出の対象から除外")
        act.setToolTip(
            "除外した境界は自動補正・再検証・長尺変更の再計算で"
            "変更しません（手動編集はできます）")
        act.setEnabled(self.editable)
        act.triggered.connect(
            lambda _checked=False, r=row, c=col:
            self.boundary_exclusion_toggled.emit(r, c))
        menu.exec(e.globalPos())
        e.accept()

    def leaveEvent(self, e):
        if self.hover != -1 or self.hover_boundary is not None:
            self.hover = -1
            self.hover_boundary = None
            self.update()
        super().leaveEvent(e)

    def keyPressEvent(self, e):
        if self._range_drag is not None:
            if e.key() == Qt.Key_Escape:
                self._cancel_range_drag()
                e.accept()
                return
        if self._drag is not None:
            if e.key() == Qt.Key_Escape:
                self._cancel_drag()
                e.accept()
                return
            # ドラッグ中は選択移動を抑止する（マウス操作を優先）。
            if e.key() in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Home, Qt.Key_End):
                e.accept()
                return
        if not self.cuts:
            return super().keyPressEvent(e)
        row = self.selected if self.selected >= 0 else 0
        if e.key() == Qt.Key_Left:
            row = max(0, row - 1)
        elif e.key() == Qt.Key_Right:
            row = min(len(self.cuts) - 1, row + 1)
        elif e.key() == Qt.Key_Home:
            row = 0
        elif e.key() == Qt.Key_End:
            row = len(self.cuts) - 1
        else:
            return super().keyPressEvent(e)
        self.row_selected.emit(row)
        e.accept()

    def focusInEvent(self, e):
        self.update()
        super().focusInEvent(e)

    def focusOutEvent(self, e):
        # ドラッグ中にフォーカスが外れた場合も、最後の位置で確定する。
        if self._drag is not None:
            self._finish_drag(commit=True)
        # 範囲選択は誤確定を避けるため破棄する。
        if self._range_drag is not None:
            self._cancel_range_drag(update=False)
        self.update()
        super().focusOutEvent(e)

    # ---------- paint ----------
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w = self.width()
        if w <= 2:
            return
        self._paint_ruler(p, w)
        film = self._film_rect()
        path = QPainterPath()
        path.addRoundedRect(film, 2, 2)
        p.save()
        p.setClipPath(path)
        p.fillRect(film, QColor(COL["film"]))
        self._paint_perf(p, film)
        self._paint_hour_grid(p, film)
        self._paint_gaps(p, film)
        self._paint_frames(p)
        self._paint_reg_marks(p, film)
        self._paint_scan_range(p, film)
        self._paint_cuts(p, film)
        self._paint_boundary_candidates(p, film)
        self._paint_scan(p, film)
        self._paint_snap_marks(p, film)
        self._paint_exclusions(p, film)
        self._paint_playhead(p, film)
        self._paint_locks(p, film)
        p.restore()
        self._paint_carets(p, film)
        self._paint_drag_overlay(p, film)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(qcol("line"), 1))
        p.drawRoundedRect(film, 2, 2)
        if self.hasFocus():
            p.setPen(QPen(qcol("amber", 110), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(film.adjusted(-1.5, -1.5, 1.5, 1.5), 3, 3)
        p.end()

    def _paint_ruler(self, p, w):
        if self.D <= 0:
            return
        f = mono_font(10)
        p.setFont(f)
        fm = QFontMetrics(f)
        step = self._ruler_step(w)
        t = 0
        while t <= self.D + 0.001:
            x = self._x(t)
            label = f"{int(t // 3600)}:{int(t % 3600 // 60):02d}"
            tw = fm.horizontalAdvance(label)
            if t == 0:
                tx = x
            elif x + tw / 2 > w - 2:
                tx = w - tw - 2
            else:
                tx = x - tw / 2
            p.setPen(qcol("mute"))
            p.drawText(QPointF(tx, 12), label)
            p.setPen(QPen(qcol("line_strong"), 1))
            p.drawLine(QPointF(x, self.RULER_H - 5), QPointF(x, self.RULER_H - 1))
            t += step
        # end tick
        x = self._x(self.D)
        p.setPen(QPen(qcol("line_strong"), 1))
        p.drawLine(QPointF(x - 0.5, self.RULER_H - 5), QPointF(x - 0.5, self.RULER_H - 1))

    def _ruler_step(self, w):
        cands = (300, 600, 900, 1800, 3600, 7200, 14400, 28800, 57600)
        for c in cands:
            if self.D <= 0 or w * c / self.D >= 105:
                return c
        return cands[-1]

    def _paint_perf(self, p, film):
        hole = qcol("film_ink", 42)
        p.setPen(Qt.NoPen)
        p.setBrush(hole)
        x = 6.0
        while x < self.width() - 4:
            p.drawRoundedRect(QRectF(x, film.top() + 3, 6, 4), 1.5, 1.5)
            p.drawRoundedRect(QRectF(x, film.bottom() - 7, 6, 4), 1.5, 1.5)
            x += 19
        p.setPen(QPen(qcol("film_ink", 18), 1))
        p.drawLine(QPointF(film.left(), film.top() + self.PERF_H - 0.5),
                   QPointF(film.right(), film.top() + self.PERF_H - 0.5))
        p.drawLine(QPointF(film.left(), film.bottom() - self.PERF_H + 0.5),
                   QPointF(film.right(), film.bottom() - self.PERF_H + 0.5))

    def _paint_hour_grid(self, p, film):
        if self.D <= 0:
            return
        p.setPen(QPen(qcol("line_soft"), 1))
        step = self._ruler_step(self.width())
        t = step
        while t < self.D:
            x = self._x(t)
            p.drawLine(QPointF(x, film.top() + self.PERF_H),
                       QPointF(x, film.bottom() - self.PERF_H))
            t += step

    def _paint_gaps(self, p, film):
        rects = []
        if not self.cuts:
            rects.append((0.0, self.D, True))
        else:
            if self.cuts[0][0] > 0.05:
                rects.append((0.0, self.cuts[0][0], False))
            for i in range(len(self.cuts) - 1):
                e = self.cuts[i][1]
                s = self.cuts[i + 1][0]
                if s > e + 0.05:
                    rects.append((e, s, False))
            last = self.cuts[-1][1]
            if self.D > last + 0.05:
                rects.append((last, self.D, True))
        for s, e, tail in rects:
            x1, x2 = self._x(s), self._x(e)
            if x2 - x1 < 0.4:
                continue
            r = QRectF(x1, self._frame_top(), x2 - x1, self._frame_h())
            p.save()
            p.setClipRect(r)
            p.fillRect(r, QColor(COL["film"]))
            p.setPen(QPen(qcol("film_ink", 15 if tail else 20), 1))
            step = 5
            y0 = r.top() - r.width()
            y = y0
            while y < r.bottom():
                p.drawLine(QPointF(r.left(), y), QPointF(r.left() + r.width(), y + r.width()))
                y += step
            p.restore()

    def _paint_frames(self, p):
        for i, (s, e_) in enumerate(self.cuts):
            if e_ <= s:
                continue
            r = self._frame_rects()[i]
            if r.width() < 0.4:
                continue
            selected = (i == self.selected)
            off = not (i < len(self.checked) and self.checked[i])
            p.save()
            if off:
                p.setOpacity(0.40)
            fill = qcol("amber", 33) if selected else QColor(COL["frame"])
            border = qcol("amber") if selected else (
                qcol("frame_hover") if i == self.hover else qcol("frame_line"))
            p.setBrush(fill)
            p.setPen(QPen(border, 1))
            p.drawRoundedRect(r, 1, 1)
            if off:
                p.setOpacity(1.0)
            if r.width() >= 22:
                p.setFont(mono_font(10.5))
                p.setPen(qcol("bone" if selected else "dim"))
                label = self.episode_label(i)
                fm = QFontMetrics(p.font())
                long_flag = i < len(self.longs) and self.longs[i]
                lw = fm.horizontalAdvance(label)
                ew = fm.horizontalAdvance("長尺") if long_flag and r.width() > 58 else 0
                total = lw + (6 + ew if ew else 0)
                x = r.center().x() - total / 2
                p.drawText(QPointF(x, r.center().y() + fm.ascent() / 2 - 1), label)
                if ew:
                    p.setFont(mono_font(8.5))
                    p.setPen(qcol("amber", 190) if selected else qcol("mute"))
                    p.drawText(QPointF(x + lw + 6, r.center().y() + fm.ascent() / 2 - 2), "長尺")
            if i in self.written:
                p.setPen(Qt.NoPen)
                p.setBrush(qcol("amber"))
                p.drawRect(QRectF(r.left() + 1, r.bottom() - 2, max(0.0, r.width() - 2), 2))
            p.restore()

    def _paint_reg_marks(self, p, film):
        p.setPen(QPen(qcol("amber", 88), 1))
        for i, (s, _e) in enumerate(self.cuts):
            if i == 0:
                continue
            x = self._x(s)
            p.drawLine(QPointF(x, film.top()), QPointF(x, film.top() + 7))

    def _paint_cuts(self, p, film):
        for row, col, _hx, _secondary in self._selected_handles():
            if self._drag is not None and self._drag == (row, col):
                continue    # ドラッグ中の線はオーバーレイで描く
            # ハンドルは左右へずれていても、境界線そのものは実際の時刻に描く。
            x = self._x(self.cuts[row][0 if col == 3 else 1])
            locked = self._boundary_is_locked(row, col)
            excluded = self._boundary_is_excluded(row, col)
            hovered = self.hover_boundary == (row, col)
            if locked:
                p.setPen(QPen(qcol("mute", 225), 1.2))
            elif excluded:
                # 自動検出の対象外は、固定（実線の灰色）とも通常の
                # 黄色破線とも違う点線で示す。
                p.setPen(QPen(qcol("faint", 210), 1.1, Qt.DashDotLine))
            elif hovered:
                p.setPen(QPen(qcol("bone", 230), 1.2, Qt.DashLine))
            else:
                p.setPen(QPen(qcol("amber", 185), 1, Qt.DashLine))
            p.drawLine(QPointF(x, film.top()), QPointF(x, film.bottom()))

    def _paint_carets(self, p, film):
        for row, col, x, secondary in self._selected_handles():
            if self._drag is not None and self._drag == (row, col):
                continue
            locked = self._boundary_is_locked(row, col)
            excluded = self._boundary_is_excluded(row, col)
            hovered = self.hover_boundary == (row, col)
            color = qcol("mute") if locked else (
                qcol("faint") if excluded else (
                    qcol("amber") if (secondary and hovered)
                    else qcol("bone") if secondary else qcol("amber")))
            if secondary:
                # 実際の境界線（x）とずらしたハンドル（hx）をつなぎ、
                # 同じ時刻の別境界であることを示す。
                bx = self._x(self.cuts[row][0 if col == 3 else 1])
                p.setPen(QPen(color, 1, Qt.DotLine))
                p.drawLine(QPointF(bx, film.top() - 2.5),
                           QPointF(x, film.top() - 2.5))
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(color, 1.2))
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(color)
            p.drawPolygon(QPolygonF([QPointF(x - 4, film.top() - 6),
                                     QPointF(x + 4, film.top() - 6),
                                     QPointF(x, film.top())]))
            self._draw_marker_grip(
                p, film, x, color, locked, hovered, secondary=secondary,
                excluded=excluded)

    def _draw_marker_grip(self, p, film, x, color, locked, hovered,
                          secondary=False, excluded=False):
        """境界マーカー下端のつまみ。固定中はロック模様にする。

        secondary=True は同じ時刻にある隣接話の境界ハンドル。実線では
        なく破線の枠にして、選択中の話の境界と区別する。
        excluded=True は自動検出の対象外。×印で示す（手動編集は可能）。
        """
        w = 9.0 if hovered else 7.0
        h = 12.0
        r = QRectF(x - w / 2, film.bottom() - self.PERF_H - h + 1, w, h)
        p.setPen(QPen(color, 1, Qt.DashLine if secondary else Qt.SolidLine))
        p.setBrush(qcol("panel") if not locked else qcol("film"))
        p.drawRoundedRect(r, 2, 2)
        p.setPen(QPen(color, 1.2, Qt.SolidLine, Qt.RoundCap))
        if locked:
            self._draw_lock(p, x, r.center().y(), color)
        elif excluded:
            self._draw_exclude(p, x, r.center().y(), color)
        else:
            cy = r.center().y()
            p.drawLine(QPointF(r.left() + 2, cy - 2),
                       QPointF(r.right() - 2, cy - 2))
            p.drawLine(QPointF(r.left() + 2, cy + 2),
                       QPointF(r.right() - 2, cy + 2))

    @staticmethod
    def _draw_exclude(p, x, y, color):
        """小さな×印を描く（自動検出の対象外の視覚表示）。"""
        p.save()
        p.setPen(QPen(color, 1.3))
        p.drawLine(QPointF(x - 2.3, y - 2.3), QPointF(x + 2.3, y + 2.3))
        p.drawLine(QPointF(x - 2.3, y + 2.3), QPointF(x + 2.3, y - 2.3))
        p.restore()

    @staticmethod
    def _draw_lock(p, x, y, color):
        """小さな錠前を描く（固定状態の視覚表示）。"""
        p.save()
        p.setPen(QPen(color, 1.3))
        p.setBrush(Qt.NoBrush)
        p.drawArc(QRectF(x - 2.4, y - 5.0, 4.8, 4.8), 0, 180 * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(x - 3.2, y - 1.2, 6.4, 5.2), 1.2, 1.2)
        p.restore()

    def _paint_locks(self, p, film):
        """固定されたすべての境界にロック印を表示する。

        同じ時刻に複数の境界がある場合も、固定状態はそれぞれ独立して
        いるため、錠前を左右へずらして別々に表示する。
        """
        if not self.locked or not self.cuts:
            return
        groups = {}
        for (row, col) in sorted(self.locked):
            if not (0 <= row < len(self.cuts)) or col not in (3, 4):
                continue
            t = self.cuts[row][0 if col == 3 else 1]
            x = self._x(t)
            groups.setdefault(round(x, 1), []).append((row, col, x))
        for _x_key, entries in groups.items():
            x = entries[0][2]
            # 固定された境界は、選択中でなくても点線と錠前で分かるようにする。
            p.setPen(QPen(qcol("mute", 80), 1, Qt.DotLine))
            p.drawLine(QPointF(x, film.top() + self.PERF_H),
                       QPointF(x, film.bottom() - self.PERF_H))
            if len(entries) == 1:
                positions = [x]
            else:
                # 左から順に並べる。前話の終了が左、次話の開始が右に来る。
                spacing = 8.0
                start = x - spacing * (len(entries) - 1) / 2.0
                positions = [start + spacing * i
                             for i in range(len(entries))]
            for lx in positions:
                self._draw_lock(p, lx, film.top() + self.PERF_H + 9.5,
                                qcol("mute", 220))

    def _paint_exclusions(self, p, film):
        """自動検出の対象外にした境界を、選択中でなくても×印で示す。

        固定（錠前）とは独立した状態のため、固定中の境界にも別の印を
        付ける（両方の状態を識別できるようにする）。
        """
        if not self.excluded or not self.cuts:
            return
        groups = {}
        for (row, col) in sorted(self.excluded):
            if not (0 <= row < len(self.cuts)) or col not in (3, 4):
                continue
            t = self.cuts[row][0 if col == 3 else 1]
            x = self._x(t)
            groups.setdefault(round(x, 1), []).append((row, col, x))
        for _x_key, entries in groups.items():
            x = entries[0][2]
            p.setPen(QPen(qcol("faint", 95), 1, Qt.DashDotLine))
            p.drawLine(QPointF(x, film.top() + self.PERF_H),
                       QPointF(x, film.bottom() - self.PERF_H))
            if len(entries) == 1:
                positions = [x]
            else:
                spacing = 8.0
                start = x - spacing * (len(entries) - 1) / 2.0
                positions = [start + spacing * i
                             for i in range(len(entries))]
            for ex in positions:
                self._draw_exclude(
                    p, ex, film.top() + self.PERF_H + 9.5, qcol("faint", 220))

    def _paint_scan_range(self, p, film):
        """指定範囲スキャンの対象範囲をタイムライン上に示す。

        範囲外を暗くし、開始・終了に線と時刻を描く。ルーラーをドラッグ
        している間は、その選択中の範囲をプレビューする。描画のみで、
        自動補正は開始しない（実行前に範囲を確認するため）。
        """
        if self.D <= 0:
            return
        rng = self.scan_range
        if self._range_drag is not None:
            a, b = self._range_drag
            rng = (min(a, b), max(a, b))
        if rng is None:
            return
        lo = min(max(float(rng[0]), 0.0), self.D)
        hi = min(max(float(rng[1]), 0.0), self.D)
        if hi <= lo:
            return
        x1, x2 = self._x(lo), self._x(hi)
        # 範囲外を暗くする（範囲が検出対象であることを実行前に示す）。
        shade = qcol("bg", 165)
        if x1 > film.left():
            p.fillRect(QRectF(film.left(), film.top(),
                              x1 - film.left(), film.height()), shade)
        if x2 < film.right():
            p.fillRect(QRectF(x2, film.top(),
                              film.right() - x2, film.height()), shade)
        # 範囲内の上端に帯を置き、境界線を点線で引く。
        p.fillRect(QRectF(x1, film.top(), max(0.0, x2 - x1), 3.0),
                   qcol("amber", 110))
        p.setPen(QPen(qcol("amber", 210), 1.2, Qt.DashLine))
        p.drawLine(QPointF(x1, film.top()), QPointF(x1, film.bottom()))
        p.drawLine(QPointF(x2, film.top()), QPointF(x2, film.bottom()))
        # 範囲内に時刻を出す（重ならないよう内側へ寄せる）。
        label = f"検出範囲 {fmt(lo)[:8]}–{fmt(hi)[:8]}"
        f = mono_font(9)
        p.setFont(f)
        fm = QFontMetrics(f)
        tw = fm.horizontalAdvance(label)
        tx = min(max((x1 + x2 - tw) / 2.0, 2.0),
                 max(2.0, self.width() - tw - 2))
        ty = film.top() + 13.0
        p.setPen(Qt.NoPen)
        p.setBrush(qcol("panel", 215))
        p.drawRoundedRect(QRectF(tx - 4, ty - 9, tw + 8, 12), 2, 2)
        p.setPen(qcol("amber", 230))
        p.drawText(QPointF(tx, ty), label)

    def _paint_boundary_candidates(self, p, film):
        """ドラッグ中、移動先として選べる候補をタイムライン上に示す。

        実際に吸着できる候補（範囲内・重複整理済み）だけを描く。
        吸着中の候補はリングで強調し、候補に載ったことが分かるようにする。
        """
        if self._drag is None:
            return
        row, col = self._drag
        cands = self._candidate_pool(row, col)
        if not cands:
            return
        cur = self.cuts[row][0 if col == 3 else 1]
        top = self._frame_top()
        active = self._drag_candidate
        for c in cands:
            x = self._x(float(c.pos))
            is_current = abs(c.pos - cur) <= self.CANDIDATE_EPS
            if not is_current:
                # 現在位置はマーカー自体が示すため、そこには候補の印を
                # 重ねず、移動先になり得る候補だけを目立たせる。
                p.setPen(QPen(qcol("amber", 95), 1))
                p.drawLine(QPointF(x, top), QPointF(x, top + 6))
                p.setPen(Qt.NoPen)
                p.setBrush(qcol("amber", 110))
                p.drawEllipse(QPointF(x, top + 9), 1.6, 1.6)
            if active is not None and abs(active.pos - c.pos) <= self.CANDIDATE_EPS:
                # 吸着中の候補はハローで強調する。
                p.setPen(Qt.NoPen)
                p.setBrush(qcol("amber", 45))
                p.drawEllipse(QPointF(x, top + 9), 7.0, 7.0)
                p.setBrush(qcol("amber"))
                p.drawEllipse(QPointF(x, top + 9), 3.2, 3.2)

    def _paint_drag_overlay(self, p, film):
        """ドラッグ中の現在時刻・吸着理由をマーカー上に表示する。"""
        if self._drag is None:
            return
        x_raw = self._x(self._drag_raw_t)
        x = self._x(self._drag_t)
        # マウス位置そのもの（薄い点線）と、実際に確定する位置（実線）。
        p.setPen(QPen(qcol("bone", 90), 1, Qt.DashLine))
        p.drawLine(QPointF(x_raw, film.top()), QPointF(x_raw, film.bottom()))
        p.setPen(QPen(qcol("amber"), 2))
        p.drawLine(QPointF(x, film.top() - 2), QPointF(x, film.bottom()))
        p.setPen(Qt.NoPen)
        p.setBrush(qcol("amber"))
        p.drawPolygon(QPolygonF([QPointF(x - 4, film.top() - 6),
                                 QPointF(x + 4, film.top() - 6),
                                 QPointF(x, film.top())]))
        self._draw_marker_grip(p, film, x, qcol("amber"), False, True)

        row, col = self._drag
        label = (f"{self.episode_label(row)} "
                 f"{'開始' if col == 3 else '終了'}  {fmt(self._drag_t)}")
        if self._drag_candidate is not None:
            source = self._candidate_label(row, col, self._drag_candidate)
            if self._drag_snapped:
                label += "  吸着: " + source
            else:
                # マウスは候補から離れているが、確定位置は候補で保持中。
                label += "  候補で保持: " + source
        f = mono_font(10)
        p.setFont(f)
        fm = QFontMetrics(f)
        w = fm.horizontalAdvance(label) + 14
        bx = min(max(x - w / 2, 1.0), max(1.0, self.width() - w - 1))
        box = QRectF(bx, 1.0, w, 16.0)
        p.setPen(QPen(qcol("amber" if self._drag_snapped else "mute"), 1))
        p.setBrush(qcol("panel"))
        p.drawRoundedRect(box, 3, 3)
        p.setPen(qcol("amber" if self._drag_snapped else "bone"))
        p.drawText(box.adjusted(7, 0, -7, 0),
                   int(Qt.AlignVCenter | Qt.AlignLeft), label)

    def _paint_scan(self, p, film):
        if not self.scanning:
            return
        x = film.left() + self._scan_phase * film.width()
        grad = QLinearGradient(x - 90, 0, x, 0)
        grad.setColorAt(0.0, qcol("amber", 0))
        grad.setColorAt(0.75, qcol("amber", 20))
        grad.setColorAt(1.0, qcol("amber", 72))
        p.fillRect(QRectF(max(film.left(), x - 90), film.top(), min(90, x - film.left()), film.height()), grad)
        p.setPen(QPen(qcol("amber"), 1))
        p.drawLine(QPointF(x, film.top()), QPointF(x, film.bottom()))

    def _paint_snap_marks(self, p, film):
        """境界補正の進み具合を、境界位置の点で示す。

        解析済み=アンバーの点、解析中=脈動するリング、未解析=淡い点。
        補正中でないときは何も描かない（snap_done / snap_active が空）。
        """
        if not self.cuts or (not self.snap_done and self.snap_active is None):
            return
        y = self._frame_top() + 5.0
        # 同じ時刻の開始・終了は別々の境界だが、表示位置が同じになる。
        # 点やリングを重ねて描かないよう、座標ごとに表示状態を1つに
        # まとめる（データ上の状態は統合しない）。
        marks = {}
        for r in range(len(self.cuts)):
            s, e_ = self.cuts[r]
            for col, t in ((3, s), (4, e_)):
                if self._boundary_is_excluded(r, col):
                    # 自動検出の対象外は解析しないため、進行点を描かない。
                    continue
                x = round(self._x(t), 3)
                if self.snap_active == (r, col):
                    state = 2
                elif (r, col) in self.snap_done:
                    state = 1
                else:
                    state = 0
                if state > marks.get(x, -1):
                    marks[x] = state
        for x, state in marks.items():
            if state == 1:
                p.setPen(Qt.NoPen)
                p.setBrush(qcol("amber"))
                p.drawEllipse(QPointF(x, y), 2.3, 2.3)
            elif state == 2:
                # 0→1→0 の三角波でリングの明滅を表現する。
                pulse = abs(((self._scan_phase * 2.0) % 2.0) - 1.0)
                p.setPen(QPen(qcol("amber", int(110 + 130 * pulse)), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(QPointF(x, y), 3.6, 3.6)
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(qcol("film_ink", 48))
                p.drawEllipse(QPointF(x, y), 1.5, 1.5)

    def _paint_playhead(self, p, film):
        if self.playhead_t is None or self.D <= 0:
            return
        x = self._x(self.playhead_t)
        p.setPen(QPen(qcol("bone"), 1))
        p.drawLine(QPointF(x, film.top()), QPointF(x, film.bottom()))
        p.setPen(Qt.NoPen)
        p.setBrush(qcol("bone"))
        p.drawPolygon(QPolygonF([QPointF(x - 3.5, film.top()),
                                 QPointF(x + 3.5, film.top()),
                                 QPointF(x, film.top() + 5)]))


class TimeDelegate(QStyledItemDelegate):
    preview_requested = Signal(int, int)

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text or ""
        opt.text = ""
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        selected = bool(opt.state & QStyle.State_Selected)
        enabled = bool(opt.state & QStyle.State_Enabled)
        base = qcol("bone" if selected else ("dim" if enabled else "faint"))
        ms = qcol("mute" if selected else "faint")
        painter.save()
        painter.setClipRect(opt.rect)
        painter.setFont(mono_font(11.5))
        fm = QFontMetrics(painter.font())
        x = opt.rect.left() + 8
        cy = opt.rect.center().y()
        base_text = text[:8]
        ms_text = text[8:]
        painter.setPen(base)
        painter.drawText(QRectF(x, opt.rect.top(), 80, opt.rect.height()),
                         int(Qt.AlignLeft | Qt.AlignVCenter), base_text)
        painter.setFont(mono_font(10.5))
        painter.setPen(ms)
        painter.drawText(QRectF(x + fm.horizontalAdvance(base_text), opt.rect.top(), 40, opt.rect.height()),
                         int(Qt.AlignLeft | Qt.AlignVCenter), ms_text)
        # play triangle button on the right
        tri_x = opt.rect.right() - 20
        tri_h = 5.5
        tri_w = 8.5
        tri = QPolygonF([QPointF(tri_x, cy - tri_h), QPointF(tri_x + tri_w, cy), QPointF(tri_x, cy + tri_h)])
        # ensure minimum 28px clickable area
        click_x = opt.rect.right() - 48
        if click_x < opt.rect.left() + 28:
            click_x = opt.rect.right() - 48
        tri_x = click_x + 20
        tri = QPolygonF([QPointF(tri_x, cy - tri_h), QPointF(tri_x + tri_w, cy), QPointF(tri_x, cy + tri_h)])
        # hover detection for play button
        hover_grad = None
        if opt.state & QStyle.State_Selected:
            pc = QColor(COL["bone"])
            alpha = 230
        else:
            mouse_pos = QCursor.pos()
            viewport_pos = opt.widget.viewport().mapToGlobal(opt.widget.viewport().rect().topLeft()) if opt.widget else QPoint(0, 0)
            local_mouse = mouse_pos - viewport_pos
            over_button = (local_mouse.x() > opt.rect.left() + click_x and
                           local_mouse.x() < opt.rect.right() and
                           local_mouse.y() > opt.rect.top() and
                           local_mouse.y() < opt.rect.bottom())
            if over_button:
                # hover state - brighter/more vibrant with subtle gradient background
                pc = qcol("accent_light")  # theme hover accent
                alpha = 200
                # subtle glow effect
                hover_grad = QLinearGradient(tri_x - 4, cy - tri_h - 2, tri_x + tri_w + 4, cy + tri_h + 2)
                hover_grad.setColorAt(0.0, qcol("accent_light", 5))
                hover_grad.setColorAt(0.5, qcol("accent_light", 35))
                hover_grad.setColorAt(1.0, qcol("accent_light", 5))
            else:
                pc = QColor(COL["mute"])
                alpha = 150
        pc.setAlpha(alpha)
        # draw hover background (subtle glow behind triangle)
        if hover_grad:
            painter.setPen(Qt.NoPen)
            painter.setBrush(hover_grad)
            painter.drawEllipse(QPointF(tri_x + tri_w / 2, cy), 12, 11)
        painter.setPen(Qt.NoPen)
        painter.setBrush(pc)
        painter.drawPolygon(tri)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        if event.type() == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            opt = QStyleOptionViewItem(option)
            self.initStyleOption(opt, index)
            # クリック可能領域を48px確保（プレビューボタンの視認性向上）
            if opt.rect.contains(event.position().toPoint()) and event.position().x() > opt.rect.right() - 48:
                self.preview_requested.emit(index.row(), index.column())
                return True
        return super().editorEvent(event, model, option, index)


class HTabScrollArea(QScrollArea):
    """横向きスクロールだけを担うスクロール領域。

    タブが増えて溢れたときはホイールで横へ動かせるようにする。
    """

    def wheelEvent(self, e):
        hbar = self.horizontalScrollBar()
        if hbar.maximum() > 0:
            delta = e.angleDelta().y() or e.angleDelta().x()
            if delta:
                hbar.setValue(hbar.value() - delta)
                e.accept()
                return
        super().wheelEvent(e)


class StartThumbItem(QWidget):
    """1話分の開始位置サムネイル。

    画像には開始時刻の5秒前（動画先頭より前にはしない）のフレームを表示する。
    画像の下に話数ラベルを表示する。選択中の話はアンバーの枠で強調し、
    クリックでその話を選べる。取得中・失敗時も枠とラベルは描画するため、
    カット一覧の操作を妨げない。
    """

    clicked = Signal(int)

    IMG_W = 96
    IMG_H = 54
    LABEL_H = 15
    PAD = 2
    WIDTH = IMG_W + PAD * 2
    HEIGHT = PAD * 2 + IMG_H + LABEL_H

    # 表示状態。loading 中も古い画像は薄く残し、更新中であることを示す。
    # waiting は「開始位置がまだ確定していないので取得を待っている」状態。
    _IDLE, _LOADING, _READY, _FAILED, _WAITING = (
        "idle", "loading", "ready", "failed", "waiting")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.row = -1
        self.label = ""
        self.time = 0.0
        self.key = None
        # 境界検出中は、開始位置が確定した話だけ取得を許可する。
        self.fetch_allowed = True
        self._image = None
        self._image_key = None
        self._state = self._IDLE
        self._error = ""
        self._hover = False
        self._selected = False
        # 取得済みサムネイルのロゴ照合結果と、境界との整合性判定。
        # どちらも表示・診断用で、境界位置を変更しない。
        self.logo_result = None
        self.boundary_check = None
        self._label_font = mono_font(9)
        self._msg_font = ui_font(9)
        self._badge_font = ui_font(8)

    # ---------- data ----------
    def set_episode(self, row, label, time_value, key):
        """話数・開始時刻・キャッシュキーを設定する。位置が変われば再取得待ち。"""
        self.row = int(row)
        self.label = str(label)
        self.time = float(time_value)
        if self.key != key:
            self.key = key
            self._state = self._LOADING if self.fetch_allowed else self._WAITING
            self._error = ""
        elif self._state == self._IDLE:
            self._state = self._LOADING if self.fetch_allowed else self._WAITING
        self._refresh_meta()
        self.update()

    def set_fetch_allowed(self, allowed):
        """開始位置が確定するまで取得を待たせる（確定したら再開する）。

        待機中でも、以前の位置の画像は薄く残して一覧の見た目を保つ。
        ここで状態を変えるだけで、キー（取得位置）は変更しない。
        """
        allowed = bool(allowed)
        if allowed == self.fetch_allowed:
            return
        self.fetch_allowed = allowed
        if allowed and self._state == self._WAITING:
            self._state = self._LOADING
        elif not allowed and self._state == self._LOADING:
            self._state = self._WAITING
        self._refresh_meta()
        self.update()

    def set_image(self, pixmap, key):
        """取得済み画像を反映する（現在のキーと一致する場合だけ）。"""
        if key != self.key:
            return
        self._image = pixmap
        self._image_key = key
        self._state = self._READY
        self._error = ""
        self._refresh_meta()
        self.update()

    def set_failed(self, key, message=""):
        """取得失敗を表示する。古い位置の画像は残さない。"""
        if key != self.key:
            return
        self._image = None
        self._image_key = None
        self._state = self._FAILED
        self._error = str(message or "")
        self._refresh_meta()
        self.update()

    def set_logo_result(self, result):
        """取得済みサムネイルのロゴ照合結果を表示へ反映する。"""
        self.logo_result = result
        self._refresh_meta()
        self.update()

    def set_boundary_check(self, check):
        """サムネイルとロゴの整合性判定を表示へ反映する（境界は変えない）。"""
        self.boundary_check = dict(check) if check else None
        self._refresh_meta()
        self.update()

    def set_selected(self, selected):
        selected = bool(selected)
        if selected != self._selected:
            self._selected = selected
            self._refresh_meta()
            self.update()

    @property
    def needs_fetch(self):
        return self._state == self._LOADING

    @property
    def fetch_time(self):
        """この話のサムネイルを取得する動画内時刻（開始の5秒前）。"""
        return thumbnail_fetch_time(self.time)

    @property
    def state(self):
        return self._state

    @property
    def image_key(self):
        return self._image_key

    def _refresh_meta(self):
        tip = f"{self.label} の開始位置 {fmt(self.time)}"
        tip += f"\n取得位置 {fmt(self.fetch_time)}"
        if self._state == self._FAILED:
            tip += "\nサムネイルを取得できませんでした"
            if self._error:
                tip += f"\n{self._error}"
        elif self._state == self._LOADING:
            tip += "\nサムネイルを取得しています…"
        elif self._state == self._WAITING:
            tip += "\n開始位置の確定を待っています…"
        logo = self.logo_result
        if logo is not None:
            level = "検出" if logo.detected else "弱い"
            tip += (f"\nAT-Xロゴ: 類似度 {logo.similarity:.3f}・"
                    f"信頼度 {logo.confidence:.2f}（{level}）")
        check = self.boundary_check
        if check:
            tip += f"\n整合性: {check.get('label', check.get('state', ''))}"
            reason = str(check.get("reason") or "")
            if reason:
                tip += f" — {reason}"
            logo_time = check.get("logo_time")
            if logo_time is not None:
                tip += f"\nロゴ検出時刻 {fmt(logo_time)}"
            end = check.get("logo_end")
            if end is not None:
                lead = check.get("lead")
                tip += f"\nロゴ終了 {fmt(end)}"
                if lead is not None:
                    tip += f"（開始との差 {float(lead):+.1f} 秒）"
        self.setToolTip(tip)
        self.setAccessibleName(f"{self.label} の開始位置")
        desc = (f"{self.label} の開始位置 {fmt(self.time)}、"
                f"取得位置 {fmt(self.fetch_time)} のサムネイル。")
        if check:
            desc += f"ロゴ整合性: {check.get('label', '')}。"
        if self._selected:
            desc += "選択中。"
        self.setAccessibleDescription(desc + "クリックでこの話を選択します。")

    # ---------- events ----------
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.row)
            e.accept()
            return
        super().mousePressEvent(e)

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def focusInEvent(self, e):
        super().focusInEvent(e)
        self.update()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.update()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit(self.row)
            e.accept()
            return
        super().keyPressEvent(e)

    # ---------- painting ----------
    def paintEvent(self, _e):
        p = QPainter(self)
        try:
            self._paint_card(p)
        finally:
            # 例外時も必ず閉じる。開いたまま残ると backing store が
            # 壊れ、以後の描画で落ちる。
            p.end()

    def _paint_card(self, p):
        p.setRenderHint(QPainter.Antialiasing, True)
        card = QPainterPath()
        card.addRoundedRect(
            QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 4, 4)
        p.fillPath(card, qcol("sel" if self._selected else "panel"))

        img_rect = QRectF(self.PAD, self.PAD, self.IMG_W, self.IMG_H)
        well = QPainterPath()
        well.addRoundedRect(img_rect, 2, 2)
        p.fillPath(well, qcol("film"))

        p.save()
        p.setClipPath(well)
        if self._image is not None and not self._image.isNull():
            scaled = self._image.scaled(
                int(img_rect.width()), int(img_rect.height()),
                Qt.KeepAspectRatio, Qt.SmoothTransformation)
            x = int(img_rect.left() + (img_rect.width() - scaled.width()) / 2)
            y = int(img_rect.top() + (img_rect.height() - scaled.height()) / 2)
            if self._state in (self._LOADING, self._WAITING):
                # 新しい位置の画像を待つ間、古い画像は薄く残す。
                p.setOpacity(0.35)
            p.drawPixmap(x, y, scaled)
            p.setOpacity(1.0)

        # サムネイルとロゴの整合性を小さなバッジで示す。詳細はツールチップ。
        check = self.boundary_check
        state = str(check.get("state", "")) if check else ""
        if state in ("ok", "check", "shift"):
            text = {"ok": "ロゴ✓", "check": "要確認", "shift": "ズレ?"}[state]
            color = {"ok": "amber", "check": "amber", "shift": "red"}[state]
            fm = QFontMetrics(self._badge_font)
            chip = QRectF(img_rect.left() + 3, img_rect.top() + 3,
                          fm.horizontalAdvance(text) + 8, 13)
            bg = QColor(qcol("win"))
            bg.setAlpha(215)
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(chip, 3, 3)
            p.setFont(self._badge_font)
            p.setPen(qcol(color))
            p.drawText(chip, Qt.AlignCenter, text)

        if self._state == self._WAITING:
            p.setFont(self._msg_font)
            p.setPen(qcol("mute"))
            p.drawText(img_rect, Qt.AlignCenter, "確定待ち")
        elif self._state == self._LOADING:
            if self._image is not None:
                chip = QRectF(img_rect.right() - 44, img_rect.bottom() - 16,
                              40, 13)
                bg = QColor(qcol("win"))
                bg.setAlpha(190)
                p.setPen(Qt.NoPen)
                p.setBrush(bg)
                p.drawRoundedRect(chip, 3, 3)
                p.setFont(self._msg_font)
                p.setPen(qcol("amber"))
                p.drawText(chip, Qt.AlignCenter, "更新中")
            else:
                p.setFont(self._msg_font)
                p.setPen(qcol("mute"))
                p.drawText(img_rect, Qt.AlignCenter, "取得中")
        elif self._state == self._FAILED:
            p.setFont(self._msg_font)
            p.setPen(qcol("faint"))
            p.drawText(img_rect, Qt.AlignCenter, "取得できません")
        elif self._state == self._IDLE:
            p.setFont(self._msg_font)
            p.setPen(qcol("faint"))
            p.drawText(img_rect, Qt.AlignCenter, "—")
        p.restore()

        label_rect = QRect(4, self.PAD + self.IMG_H + 2,
                           self.IMG_W - 4, self.LABEL_H - 2)
        p.setFont(self._label_font)
        p.setPen(qcol("amber" if self._selected else "dim"))
        fm = QFontMetrics(self._label_font)
        text = fm.elidedText(self.label, Qt.ElideRight, label_rect.width())
        p.drawText(label_rect, Qt.AlignLeft | Qt.AlignVCenter, text)

        if self._selected:
            pen = QPen(qcol("amber"), 2.0)
        elif self.hasFocus():
            pen = QPen(qcol("bone"), 1.0, Qt.DotLine)
        elif self._hover:
            pen = QPen(qcol("line_strong"), 1.0)
        else:
            pen = QPen(qcol("line"), 1.0)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(card)


class StartThumbnailStrip(QWidget):
    """カット一覧の下に置く、各話の開始位置サムネイル。

    表示中のJobの `vals[(行, C_S)]` だけを参照し、境界検出は行わない。
    画像は開始時刻の5秒前（動画先頭より前にはしない）から取得し、
    「Job ID＋ファイルパス＋取得時刻」をキーにキャッシュする。取得は
    ThumbnailService がGUIスレッド外で、少数のワーカーにより並列に行う。
    境界検出中も取得は止めず、Snapperと競合しないようワーカー数を絞り、
    開始位置が確定した話から順に取得する。開始時刻が変わった話だけを
    再取得し、Jobが切り替わったら古い取得を打ち切る。取得数・処理時間・
    キャッシュヒット数はヘッダーとツールチップで確認できる。
    """

    episode_clicked = Signal(int)
    # 取得済みサムネイルのロゴ照合結果（key, ThumbnailLogoResult）。
    logo_assessed = Signal(object, object)

    FETCH_DELAY_MS = 280

    def __init__(self, parent=None, service=None):
        super().__init__(parent)
        self._job = None
        self._job_id = None
        self._src = None
        self._entries = []          # [(行, 話数ラベル, 開始秒), ...]
        self._items = []
        self._selected = -1
        self._generation = 0
        self._fetch_enabled = True
        self._boundary_busy = False
        # 取得数・時間・キャッシュ効率を確認するための累計値。
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache = OrderedDict()  # key -> QPixmap（LRU）
        # ロゴ照合結果と整合性判定。キー（Job・パス・取得時刻）単位で
        # 保持し、境界が変わってキーが変わったら古い結果を使わない。
        self._logo_results = OrderedDict()  # key -> ThumbnailLogoResult
        self._logo_checks = {}              # row -> 判定dict
        self._service = service or ThumbnailService()
        self._service.done.connect(self._on_thumb_done)
        self._service.failed.connect(self._on_thumb_failed)
        assessed = getattr(self._service, "assessed", None)
        if assessed is not None:
            assessed.connect(self._on_thumb_assessed)
        self._fetch_timer = QTimer(self)
        self._fetch_timer.setSingleShot(True)
        self._fetch_timer.setInterval(self.FETCH_DELAY_MS)
        self._fetch_timer.timeout.connect(self._request_visible)
        self._build_ui()
        self.hide()

    # ---------- construction ----------
    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        rule = QFrame()
        rule.setObjectName("thumbRule")
        rule.setFixedHeight(1)
        outer.addWidget(rule)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = QLabel("開始位置")
        title.setObjectName("thumbTitle")
        self._title = title
        head.addWidget(title)
        head.addStretch(1)
        # 取得数・平均時間・キャッシュヒットを常時確認できる小さな表示。
        self._stats_label = QLabel("")
        self._stats_label.setObjectName("thumbHint")
        head.addWidget(self._stats_label)
        hint = QLabel("クリックで話を選択")
        hint.setObjectName("thumbHint")
        head.addWidget(hint)
        outer.addLayout(head)

        self._scroll = HTabScrollArea()
        self._scroll.setObjectName("thumbsScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(StartThumbItem.HEIGHT + 10)
        self._container = QWidget()
        self._container.setObjectName("thumbsContainer")
        self._row = QHBoxLayout(self._container)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(6)
        self._row.addStretch(1)
        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName("開始位置のサムネイル")
        self.setAccessibleDescription(
            "各話の開始位置の5秒前（動画先頭は0秒）のフレームを"
            "横並びで表示します。"
            "サムネイルをクリックすると、その話を選択します。")

    # ---------- data ----------
    def set_episodes(self, job, src, entries, fetch_rows=None):
        """表示する話と開始時刻を更新する。

        サムネイルは各開始時刻の5秒前（動画先頭は0秒が下限）のフレームを
        取得する。開始時刻が変わった話だけが再取得の対象になる。

        Args:
            job: 表示中のJob。同一性が変わったら別Jobとして扱う。
            src: 元動画のパス。
            entries: [(行, 話数ラベル, 開始秒), ...]。
            fetch_rows: 取得を許可する行の集合。Noneなら全話。
                境界検出中は、開始位置が確定した話だけを取得対象にする
                （予測位置の画像を取得して、確定後に取り直す無駄を避ける）。
        """
        entries = [(int(r), str(label), float(t)) for r, label, t in entries]
        if job is None or src is None or not entries:
            self.clear()
            return
        allowed = (None if fetch_rows is None
                   else {int(r) for r in fetch_rows})
        src = Path(src)
        # Job IDが変わった場合も別Jobとして扱う（登録し直したJobなどを
        # 古いキャッシュと混同しない）。
        job_id = job.id if job.id is not None else f"obj:{id(job)}"
        if job is not self._job or job_id != self._job_id:
            self._generation += 1
            self._call_set_generation()
            self._job = job
            self._job_id = job_id
            self._src = src
            self._fetch_timer.stop()
            self._rebuild_items(len(entries))
        elif len(entries) != len(self._items):
            self._fetch_timer.stop()
            self._rebuild_items(len(entries))
        self._entries = entries

        for item, (row, label, t) in zip(self._items, entries):
            fetch_time = thumbnail_fetch_time(t)
            key = thumbnail_key(self._job_id, self._src, fetch_time)
            old_key = item.key
            was_loading = item.needs_fetch
            # 開始位置が未確定の間は取得を待たせる（以前の画像は残す）。
            item.set_fetch_allowed(allowed is None or row in allowed)
            item.set_episode(row, label, t, key)
            if key != old_key:
                # 取得位置が変わったため、以前の整合性判定は使わない。
                item.set_boundary_check(None)
            item.set_logo_result(self._logo_results.get(key))
            cached = self._cached(key)
            if cached is not None:
                if key != old_key or was_loading:
                    self._cache_hits += 1
                item.set_image(cached, key)
        self._selected = max(-1, min(self._selected, len(self._items) - 1))
        self._apply_selection()
        self._update_container_width()
        self._update_stats_tip()
        self.show()
        # 開始位置が変わった話の古い取得を残さない（新しい位置だけ取得する）。
        self._cancel_unwanted()
        if self._fetch_enabled and any(
                item.needs_fetch for item in self._items):
            # 境界検出中は、確定通知のたびにタイマーを再スタートしない。
            # 再スタートを繰り返すと、検出が続く間ずっと取得が始まらない
            # ため、予約済みの周期で取得を実行し、以降の確定は次の周期で
            # 拾う。手動編集では従来どおり変更が落ち着いてから取得する。
            if not (self._boundary_busy and self._fetch_timer.isActive()):
                self._fetch_timer.start()
        else:
            self._fetch_timer.stop()

    def set_fetch_enabled(self, enabled):
        """サムネイル取得を一時停止・再開する。

        通常の境界検出中は取得を止めず、set_boundary_busy() でワーカー数
        だけを絞る。このメソッドは明示的な一時停止が必要な場合に使う。
        """
        enabled = bool(enabled)
        if enabled == self._fetch_enabled:
            return
        self._fetch_enabled = enabled
        if not enabled:
            self._fetch_timer.stop()
        elif any(item.needs_fetch for item in self._items):
            self._fetch_timer.start()

    def set_boundary_busy(self, busy):
        """境界検出中かどうかを伝え、取得の並列数だけを調整する。

        取得自体は止めない。SnapperがffmpegでNASを読んでいる間は
        ワーカーを1件に絞り、検出終了後に通常の並列数へ戻す。確定した
        開始位置のサムネイルから順に取得を進められる。
        """
        busy = bool(busy)
        if busy == self._boundary_busy:
            return
        self._boundary_busy = busy
        self._call_set_max_workers(
            THUMB_SNAP_WORKERS if busy else THUMB_MAX_WORKERS)
        self._update_stats_tip()

    def set_selected(self, row):
        """選択中の話を強調し、必要なら見える位置まで横スクロールする。"""
        row = int(row)
        if row == self._selected:
            return
        self._selected = row
        self._apply_selection()
        target = next((it for it in self._items if it.row == row), None)
        if target is not None:
            QTimer.singleShot(0, lambda it=target: self._reveal(it))

    def clear(self):
        """サムネイルを消す（Job未読み込み時）。"""
        self._fetch_timer.stop()
        self._generation += 1
        self._call_set_generation()
        self._job = None
        self._job_id = None
        self._src = None
        self._entries = []
        self._selected = -1
        self._logo_results.clear()
        self._logo_checks = {}
        self._rebuild_items(0)
        self._update_stats_tip()
        self.hide()

    def pause_fetching(self):
        """新しい取得を止める。"""
        self._fetch_timer.stop()

    def cancel_pending(self):
        """待機中・実行中の取得をすべて破棄する（明示的な中断用）。

        開始位置が変わる場合は set_episodes() が変わった話の取得だけを
        打ち切るため、通常はこちらを呼ぶ必要はない。
        """
        self._fetch_timer.stop()
        self._generation += 1
        self._call_set_generation()

    def shutdown(self):
        """バックグラウンドの取得を止める。"""
        self._fetch_timer.stop()
        self._service.stop()

    # ---------- service / cache ----------
    def _call_set_generation(self):
        set_generation = getattr(self._service, "set_generation", None)
        if callable(set_generation):
            set_generation(self._generation)

    def _call_set_max_workers(self, count):
        set_max_workers = getattr(self._service, "set_max_workers", None)
        if callable(set_max_workers):
            set_max_workers(int(count))

    def _call_cancel_stale(self, keys):
        cancel_stale = getattr(self._service, "cancel_stale", None)
        if callable(cancel_stale):
            cancel_stale(keys)

    def _cancel_unwanted(self):
        """現在の表示で使わないキーの取得を打ち切る。

        開始位置が未確定で取得を待たせている話のキーも対象外にし、
        予測位置のffmpegがワーカーを占有しないようにする。
        """
        wanted = [item.key for item in self._items
                  if item.key is not None and item.fetch_allowed]
        self._call_cancel_stale(wanted)

    def _remember(self, key, pixmap):
        self._cache[key] = pixmap
        self._cache.move_to_end(key)
        while len(self._cache) > THUMB_CACHE_LIMIT:
            self._cache.popitem(last=False)

    def _cached(self, key):
        """LRU順を更新しつつ、取得済み画像を取り出す。"""
        pixmap = self._cache.get(key)
        if pixmap is not None:
            self._cache.move_to_end(key)
        return pixmap

    def _request_visible(self):
        if not self._fetch_enabled or not self._items or self._src is None:
            return
        seen = set()
        for item in self._items:
            if not item.needs_fetch:
                continue
            key = item.key
            if key is None or key in self._cache or key in seen:
                continue
            seen.add(key)
            self._cache_misses += 1
            self._service.request(
                self._generation, key, self._src, item.fetch_time)
        self._update_stats_tip()

    def _on_thumb_done(self, key, image):
        if isinstance(image, QPixmap):
            pixmap = image
        elif isinstance(image, QImage):
            pixmap = QPixmap.fromImage(image)
        else:
            return
        if pixmap.isNull():
            self._on_thumb_failed(key, "画像を読み込めません")
            return
        self._remember(key, pixmap)
        for item in self._items:
            if item.key == key:
                item.set_image(pixmap, key)
        self._update_stats_tip()

    def _on_thumb_failed(self, key, message):
        for item in self._items:
            if item.key == key:
                item.set_failed(key, message)
        self._update_stats_tip()

    def _on_thumb_assessed(self, key, result):
        """取得済み画像のロゴ照合結果を受け取り、表示中の話へ反映する。"""
        if result is None:
            return
        self._logo_results[key] = result
        self._logo_results.move_to_end(key)
        while len(self._logo_results) > THUMB_LOGO_CACHE_LIMIT:
            self._logo_results.popitem(last=False)
        for item in self._items:
            if item.key == key:
                item.set_logo_result(result)
        self._update_stats_tip()
        self.logo_assessed.emit(key, result)

    def assessment_for(self, key):
        """指定キーのロゴ照合結果を返す（未取得ならNone）。"""
        if key is None:
            return None
        return self._logo_results.get(key)

    def item_for_row(self, row):
        """指定した話の表示項目を返す（無ければNone）。"""
        row = int(row)
        for item in self._items:
            if item.row == row:
                return item
        return None

    def set_logo_checks(self, checks):
        """行ごとの整合性判定を表示へ反映する（境界位置は変更しない）。

        Args:
            checks: {行: 判定dict}。Noneや空dictは「判定なし」。
        """
        self._logo_checks = {
            int(row): dict(check) for row, check in (checks or {}).items()
            if check}
        for item in self._items:
            item.set_boundary_check(self._logo_checks.get(item.row))
        self._update_stats_tip()

    # ---------- stats ----------
    def stats(self):
        """取得数・処理時間・キャッシュヒット数を返す。

        サービスが統計を持たない実装（テスト用Fakeなど）でも、キャッシュ
        と表示状態の統計は返す。
        """
        getter = getattr(self._service, "stats", None)
        service = getter() if callable(getter) else {}
        states = [item.state for item in self._items]
        checks = list(self._logo_checks.values())
        check_states = [str(c.get("state", "")) for c in checks]
        data = dict(service)
        data.update({
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
            "cache_size": len(self._cache),
            "cache_limit": THUMB_CACHE_LIMIT,
            "items": len(self._items),
            "ready": states.count(StartThumbItem._READY),
            "waiting": states.count(StartThumbItem._WAITING),
            "loading": states.count(StartThumbItem._LOADING),
            "item_failed": states.count(StartThumbItem._FAILED),
            "logo_assessed": len(self._logo_results),
            "logo_checks": len(checks),
            "logo_ok": check_states.count("ok"),
            "logo_check": check_states.count("check"),
            "logo_shift": check_states.count("shift"),
            "logo_pending": check_states.count("pending"),
        })
        return data

    def stats_text(self):
        """統計を1つの文字列にまとめる（ツールチップ・調査用）。"""
        s = self.stats()
        completed = int(s.get("completed", 0))
        finished = completed + int(s.get("failed", 0))
        fetch_seconds = float(s.get("fetch_seconds", 0.0))
        avg = (fetch_seconds / finished) if finished else 0.0
        return (
            f"要求 {int(s.get('requested', 0))}"
            f" / 受付 {int(s.get('accepted', 0))}"
            f" / 重複抑止 {int(s.get('deduped', 0))}"
            f" / 対象外 {int(s.get('ignored', 0))}\n"
            f"開始 {int(s.get('started', 0))}"
            f" / 完了 {completed}"
            f" / 失敗 {int(s.get('failed', 0))}"
            f" / 打切 {int(s.get('canceled', 0))}\n"
            f"キャッシュ ヒット {s['cache_hits']}"
            f" / ミス {s['cache_misses']}"
            f" / 保持 {s['cache_size']}/{s['cache_limit']}\n"
            f"ロゴ照合 {int(s.get('logo_checked', 0))}件"
            f" / 平均 {float(s.get('logo_seconds', 0.0)) / max(1, int(s.get('logo_checked', 0))):.2f}秒"
            f" / 判定 整合 {s['logo_ok']}・要確認 {s['logo_check']}"
            f"・ズレ疑い {s['logo_shift']}・確認待ち {s['logo_pending']}\n"
            f"表示 {s['ready']}枚"
            f"（確定待ち {s['waiting']}・取得中 {s['loading']}"
            f"・失敗 {s['item_failed']}）\n"
            f"処理時間 合計 {fetch_seconds:.2f}秒"
            f" / 平均 {avg:.2f}秒"
            f" / 最大 {float(s.get('max_fetch_seconds', 0.0)):.2f}秒\n"
            f"並列 {int(s.get('workers', 0))}"
            f"/{int(s.get('max_workers', THUMB_MAX_WORKERS))}"
            f"（境界検出中は {THUMB_SNAP_WORKERS}）"
        )

    def _checks_text(self):
        """全話の整合性判定を、1つのツールチップ用テキストにまとめる。"""
        lines = []
        for row, check in sorted(self._logo_checks.items()):
            item = self.item_for_row(row)
            name = item.label if item is not None else f"E{row + 1:02d}"
            text = f"{name}: {check.get('label', check.get('state', ''))}"
            sim = float(check.get("similarity", 0.0) or 0.0)
            conf = float(check.get("confidence", 0.0) or 0.0)
            text += f"（類似度 {sim:.3f}・信頼度 {conf:.2f}）"
            end = check.get("logo_end")
            if end is not None:
                text += f" ロゴ終了 {fmt(end)}"
                lead = check.get("lead")
                if lead is not None:
                    text += f" / 開始との差 {float(lead):+.1f}秒"
            reason = str(check.get("reason") or "")
            if reason:
                text += f" — {reason}"
            lines.append(text)
        return "整合性:\n" + "\n".join(lines) if lines else ""

    def _update_stats_tip(self):
        """取得統計をヘッダーとツールチップに表示する。"""
        text = self.stats_text()
        checks = self._checks_text()
        full = text + ("\n\n" + checks if checks else "")
        if hasattr(self, "_title"):
            self._title.setToolTip(full)
        label = getattr(self, "_stats_label", None)
        if label is None:
            return
        s = self.stats()
        compact = f"取得 {s['ready']}/{s['items']}"
        finished = int(s.get("completed", 0)) + int(s.get("failed", 0))
        if finished:
            compact += (f"・平均 "
                        f"{float(s.get('fetch_seconds', 0.0)) / finished:.2f}秒")
        if s["cache_hits"]:
            compact += f"・ヒット {s['cache_hits']}"
        if int(s.get("canceled", 0)):
            compact += f"・打切 {int(s['canceled'])}"
        if s.get("logo_checks"):
            if s.get("logo_shift"):
                compact += f"・ロゴズレ疑い {s['logo_shift']}"
            elif s.get("logo_check"):
                compact += f"・ロゴ要確認 {s['logo_check']}"
            else:
                compact += f"・ロゴ整合 {s['logo_ok']}"
        label.setText(compact)
        label.setToolTip(full)

    # ---------- internal ----------
    def _rebuild_items(self, count):
        while self._row.count() > 1:
            entry = self._row.takeAt(0)
            widget = entry.widget()
            if widget is not None:
                widget.setParent(None)
        self._items = []
        for _ in range(count):
            item = StartThumbItem(self._container)
            item.clicked.connect(self.episode_clicked)
            self._row.insertWidget(self._row.count() - 1, item)
            self._items.append(item)
        self._update_container_width()

    def _update_container_width(self):
        if not self._items:
            self._container.setMinimumWidth(0)
            return
        width = sum(item.width() for item in self._items)
        width += self._row.spacing() * (len(self._items) - 1)
        self._container.setMinimumWidth(width)

    def _apply_selection(self):
        for item in self._items:
            item.set_selected(item.row == self._selected)

    def _reveal(self, item):
        if not self.isVisible():
            return
        self._scroll.ensureWidgetVisible(item, 8, 0)


class JobTabBar(QWidget):
    """画面上部のジョブタブバー。

    ジョブごとにタブを横並びで表示する。タブには作品名（なければ
    ファイル名）と処理状態を表示し、クリックで対象のJobへ切り替える。
    選択中のタブはアンバーの下線で強調し、ジョブが増えた場合は
    横スクロールで対応する。
    """

    tab_clicked = Signal(object)  # クリックされたJob

    TAB_H = 32  # タブの高さ

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("jobTabs")
        self._jobs: list[Job] = []
        self._tabs: list[QFrame] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._scroll = HTabScrollArea()
        self._scroll.setObjectName("jobTabsScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(self.TAB_H + 8)

        self._container = QWidget()
        self._container.setObjectName("jobTabsContainer")
        self._row = QHBoxLayout(self._container)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(6)
        self._row.addStretch(1)

        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)

        rule = QFrame()
        rule.setObjectName("themeRule")
        rule.setFixedHeight(1)
        outer.addWidget(rule)

    # ---------- 表示更新 ----------
    def update_jobs(self, jobs: list[Job], current_job: Job):
        """Job一覧をタブとして再構築する。"""
        self._jobs = list(jobs)
        self._tabs = []

        # 既存タブを全削除（末尾のstretchは残す）
        while self._row.count() > 1:
            item = self._row.takeAt(0)
            if item.widget():
                item.widget().setParent(None)

        current_tab = None
        for job in self._jobs:
            tab = self._create_tab(job)
            self._row.insertWidget(self._row.count() - 1, tab, 0, Qt.AlignVCenter)
            self._tabs.append(tab)
            if job is current_job:
                current_tab = tab

        self._apply_current(current_job)

        # タブの自然幅の合計をコンテナの最小幅に設定し、溢れたら横スクロールを有効にする。
        # スクロール領域に管理されたレイアウトの sizeHint() は確定前 0 を返すため、
        # 各タブの sizeHint()（同期で有効）から合算する。
        self._container.setMinimumWidth(self._natural_width())

        if current_tab is not None:
            QTimer.singleShot(0, lambda: self._reveal_tab(current_tab))

    def _natural_width(self) -> int:
        if not self._tabs:
            return 0
        width = sum(t.sizeHint().width() for t in self._tabs)
        width += self._row.spacing() * (len(self._tabs) - 1)
        return width

    def _reveal_tab(self, tab):
        """現在のタブが見える位置まで横スクロールする。

        スクロール範囲はレイアウト確定後に決まる。確定前でも自然幅が
        ビューポートを超えていれば、範囲の反映を待って次回のイベントループで
        再試行する。
        """
        hbar = self._scroll.horizontalScrollBar()
        if hbar.maximum() > 0:
            self._scroll.ensureWidgetVisible(tab, 8, 0)
            return
        if self._natural_width() > self._scroll.viewport().width():
            QTimer.singleShot(0, lambda: self._reveal_tab(tab))

    def update_status(self, job: Job, status: str):
        """指定Jobのタブ表示（状態ドット・ラベル）だけを更新する。"""
        for tab in self._tabs:
            if getattr(tab, "_job", None) is job:
                self._paint_tab_state(tab, job, status)
                break

    # ---------- 内部 ----------
    def _create_tab(self, job: Job) -> QFrame:
        tab = QFrame()
        tab.setObjectName("jobTab")
        tab.setCursor(Qt.PointingHandCursor)
        tab.setFixedHeight(self.TAB_H)

        h = QHBoxLayout(tab)
        h.setContentsMargins(12, 0, 12, 0)
        h.setSpacing(8)

        dot = Dot("ok")
        dot.setFixedSize(7, 7)
        h.addWidget(dot, 0, Qt.AlignVCenter)

        title = ElidedLabel(Qt.ElideRight, COL["dim"])
        title.setFont(ui_font(12, QFont.Weight.Medium))
        title.setMaximumWidth(220)
        h.addWidget(title, 0, Qt.AlignVCenter)

        status = QLabel("")
        status.setObjectName("jobTabStatus")
        status.setFont(ui_font(10))
        h.addWidget(status, 0, Qt.AlignVCenter)

        # 子ウィジェットにマウスイベントを奪わせない
        for child in (dot, title, status):
            child.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        tab._job = job
        tab._dot = dot
        tab._title = title
        tab._status = status

        self._paint_tab_state(tab, job, job.status)
        tab.mousePressEvent = lambda e, j=job: self._on_tab_press(e, j)

        return tab

    def _paint_tab_state(self, tab, job, status):
        display = self._display_title(job)
        tab._title.setText(display)
        tab._title.setToolTip(display)
        tab._status.setText(self._format_status(status))
        tab._dot.set_tone(self._tone_for(status))
        tab.setToolTip(f"{display} — {self._format_status(status)}")

    def _on_tab_press(self, e, job):
        if e.button() == Qt.LeftButton:
            self.tab_clicked.emit(job)
            e.accept()

    def _apply_current(self, current_job):
        for tab in self._tabs:
            is_current = getattr(tab, "_job", None) is current_job
            tab.setProperty("current", is_current)
            repolish(tab)
            tab._title.set_color(COL["bone"] if is_current else COL["dim"])

    def refresh_theme(self):
        """テーマ切り替え時に、QSSでは変わらないタブの題名色を更新する。"""
        for tab in self._tabs:
            is_current = bool(tab.property("current"))
            tab._title.set_color(COL["bone"] if is_current else COL["dim"])
        self.update()

    def _display_title(self, job: Job) -> str:
        if job.title:
            return job.title
        if job.src:
            return job.src.name
        return "Unknown Job"

    @staticmethod
    def _format_status(status: str) -> str:
        if not status:
            return "未設定"
        status_map = {
            "empty": "未ロード",
            "loaded": "読み込み済み",
            "snap_pending": "補正待ち",
            "snapping": "補正中",
            "reverify": "再検証中",
            "running": "分割中",
            "completed": "完了",
        }
        return status_map.get(status, status)

    @staticmethod
    def _tone_for(status: str) -> str:
        if status in ("snapping", "reverify", "running", "completed"):
            return "ok"
        return "idle"


class FieldBox(QFrame):
    def __init__(self, spin, unit, parent=None):
        super().__init__(parent)
        self.setObjectName("fieldBox")
        self.setFixedHeight(32)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 0, 8, 0)
        lay.setSpacing(4)
        spin.setFrame(False)
        spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        spin.setFont(mono_font(11))
        spin.setAlignment(Qt.AlignLeft)
        self.spin = spin
        spin.installEventFilter(self)
        lay.addWidget(spin, 1)
        u = QLabel(unit)
        u.setObjectName("fieldUnit")
        lay.addWidget(u)

    def eventFilter(self, obj, e):
        if getattr(self, "spin", None) is obj and e.type() in (QEvent.FocusIn, QEvent.FocusOut):
            self.setProperty("focus", e.type() == QEvent.FocusIn)
            repolish(self)
        return super().eventFilter(obj, e)


class ConfirmDialog(QDialog):
    """ウィンドウ全体を暗くする面をかぶせ、中央に確認カードを出す。"""

    def __init__(self, parent, title, body, target, note="", confirm="移動して削除",
                 moves=None, deletes=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setModal(True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._card = QFrame(self)
        self._card.setObjectName("dialogCard")
        self._card.setFixedWidth(660)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.addStretch(1)
        lay.addWidget(self._card, 0, Qt.AlignCenter)
        lay.addStretch(1)
        c = QVBoxLayout(self._card)
        c.setContentsMargins(24, 22, 24, 20)
        c.setSpacing(10)
        t = QLabel(title)
        t.setObjectName("dlgTitle")
        b = QLabel(body)
        b.setObjectName("dlgBody")
        b.setWordWrap(True)
        c.addWidget(t)
        c.addWidget(b)
        if moves is not None or deletes is not None:
            c.addWidget(self._build_list(moves or [], deletes or []))
        else:
            tg = QLabel(target)
            tg.setObjectName("dlgTarget")
            tg.setWordWrap(True)
            tg.setTextInteractionFlags(Qt.TextSelectableByMouse)
            c.addWidget(tg)
        if note:
            n = QLabel(note)
            n.setObjectName("dlgNote")
            n.setWordWrap(True)
            c.addWidget(n)
        row = QHBoxLayout()
        row.setSpacing(9)
        row.addStretch(1)
        self.cancel_btn = QPushButton("やめる")
        self.cancel_btn.setObjectName("dlgCancel")
        self.cancel_btn.setFixedHeight(36)
        self.cancel_btn.clicked.connect(self.reject)
        self.confirm_btn = QPushButton(confirm)
        self.confirm_btn.setObjectName("dlgConfirm")
        self.confirm_btn.setFixedHeight(36)
        self.confirm_btn.clicked.connect(self.accept)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.confirm_btn)
        c.addSpacing(6)
        c.addLayout(row)
        self.cancel_btn.setDefault(False)
        self.cancel_btn.setAutoDefault(False)
        self.confirm_btn.setAutoDefault(False)

    def _build_list(self, moves, deletes):
        """移動・削除のファイル一覧を、選択・コピー可能なスクロール表示で作る。

        moves:  [(元パス, 移動先パス), ...]
        deletes: [(削除対象パス, 補足ラベル), ...]
        """
        box = QTextEdit()
        box.setObjectName("dlgList")
        box.setReadOnly(True)
        box.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        box.setFrameShape(QFrame.NoFrame)
        parts = []
        if moves:
            parts.append(
                '<p style="margin:0 0 6px 0;">'
                f'<span style="color:{COL["amber"]}; font-weight:600;">'
                f'移動するファイル（{len(moves)}件）</span></p>'
            )
            for src, dst in moves:
                parts.append(
                    '<div style="margin:3px 0;">'
                    f'<span style="color:{COL["dim"]};">{html.escape(src)}</span>'
                    f'<span style="color:{COL["mute"]};"> &nbsp;→&nbsp; </span>'
                    f'<span style="color:{COL["bone"]};">{html.escape(dst)}</span>'
                    '</div>'
                )
        if deletes:
            if parts:
                parts.append(
                    '<div style="margin:12px 0 8px 0; border-top:1px solid '
                    f'{COL["line"]};"></div>'
                )
            parts.append(
                '<p style="margin:0 0 6px 0;">'
                f'<span style="color:{COL["red"]}; font-weight:600;">'
                '削除するファイル（元動画）</span></p>'
            )
            for path, label in deletes:
                parts.append(
                    '<div style="margin:3px 0;">'
                    f'<span style="color:{COL["bone"]};">{html.escape(path)}</span>'
                    f'<span style="color:{COL["mute"]};">'
                    f' &nbsp;（{html.escape(label)}）</span>'
                    '</div>'
                )
        box.setHtml(
            '<div style="font-family:\'' + MONO_FONT + '\'; font-size:12.5px; line-height:1.45;">'
            + ''.join(parts) + '</div>'
        )
        # 高さは件数に応じて伸ばし、上限を超えたらスクロールさせる。
        n_headers = (1 if moves else 0) + (1 if deletes else 0)
        lines = len(moves) + len(deletes) + n_headers
        box.setFixedHeight(min(340, max(120, lines * 22 + 28)))
        return box

    def showEvent(self, e):
        parent = self.parentWidget()
        if parent:
            top = parent.window()
            self.setGeometry(QRect(top.mapToGlobal(QPoint(0, 0)), top.size()))
        avail = QApplication.primaryScreen().availableGeometry()
        self._card.setFixedWidth(min(660, max(360, avail.width() - 80)))
        super().showEvent(e)
        self.cancel_btn.setFocus(Qt.OtherFocusReason)

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(COL["scrim"]))
        p.end()

    def mousePressEvent(self, e):
        if not self._card.geometry().contains(e.position().toPoint()):
            self.reject()
        super().mousePressEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.reject()
            return
        super().keyPressEvent(e)


class DropCard(QWidget):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(720, 560)
        self.setCursor(Qt.PointingHandCursor)
        self._drag = False
        self.setAttribute(Qt.WA_Hover, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(48, 34, 48, 30)
        lay.setSpacing(0)
        lay.addStretch(1)
        self.dial = LeaderDial(200)
        lay.addWidget(self.dial, 0, Qt.AlignHCenter)
        lay.addSpacing(14)
        title = QLabel("連結録画をドロップ")
        title.setObjectName("emptyTitle")
        title.setAlignment(Qt.AlignCenter)
        lay.addWidget(title)
        lay.addSpacing(10)
        desc = QLabel("ファイル名の「S02E01-E12」から話数を読み取り、話ごとの切れ目を探します。")
        desc.setObjectName("emptyDesc")
        desc.setAlignment(Qt.AlignCenter)
        desc.setWordWrap(True)
        desc.setFixedWidth(520)
        lay.addWidget(desc, 0, Qt.AlignHCenter)
        lay.addSpacing(18)
        chip = QFrame()
        chip.setObjectName("exampleChip")
        ch = QHBoxLayout(chip)
        ch.setContentsMargins(11, 7, 11, 7)
        ch.setSpacing(8)
        self.icon = QLabel()
        self.icon.setPixmap(file_glyph())
        name = QLabel("ゴブリンスレイヤー - S02E01-E12.mp4")
        name.setObjectName("exampleName")
        ch.addWidget(self.icon)
        ch.addWidget(name)
        lay.addWidget(chip, 0, Qt.AlignHCenter)
        lay.addSpacing(20)
        self.choose_btn = QPushButton("ファイルを選ぶ")
        self.choose_btn.setObjectName("chooseBtn")
        self.choose_btn.setFixedHeight(36)
        self.choose_btn.setMinimumWidth(150)
        self.choose_btn.setCursor(Qt.PointingHandCursor)
        lay.addWidget(self.choose_btn, 0, Qt.AlignHCenter)
        lay.addSpacing(10)
        note = QLabel("MP4/MKV/TS 対応　ピークタィング")
        note.setObjectName("emptyNote")
        note.setAlignment(Qt.AlignCenter)
        lay.addWidget(note)
        lay.addStretch(1)

    def set_drag_active(self, on):
        if self._drag != on:
            self._drag = on
            self.update()

    def refresh_theme(self):
        """テーマ切り替え時に、描画済みのファイルアイコンを作り直す。"""
        self.icon.setPixmap(file_glyph())
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and not self.choose_btn.geometry().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mousePressEvent(e)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        r = self.rect().adjusted(0, 0, -1, -1)
        if self._drag or self.underMouse():
            p.fillRect(r, qcol("film_ink", 4))
        c = qcol("amber") if self._drag else qcol("line_strong")
        c.setAlpha(190 if self._drag else 255)
        p.setPen(QPen(c, 1))
        L = 26
        x0, y0, x1, y1 = r.left(), r.top(), r.right(), r.bottom()
        p.drawLine(x0, y0, x0 + L, y0); p.drawLine(x0, y0, x0, y0 + L)
        p.drawLine(x1, y0, x1 - L, y0); p.drawLine(x1, y0, x1, y0 + L)
        p.drawLine(x0, y1, x0 + L, y1); p.drawLine(x0, y1, x0, y1 - L)
        p.drawLine(x1, y1, x1 - L, y1); p.drawLine(x1, y1, x1, y1 - L)
        p.end()


class EmptyPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 24)
        lay.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        self.card = DropCard()
        row.addWidget(self.card)
        row.addStretch(1)
        lay.addLayout(row)
        self.error = QLabel("")
        self.error.setObjectName("emptyError")
        self.error.setAlignment(Qt.AlignCenter)
        self.error.setWordWrap(True)
        self.error.setMaximumWidth(760)
        self.error.hide()
        lay.addSpacing(8)
        lay.addWidget(self.error, 0, Qt.AlignHCenter)
        lay.addStretch(1)

    def set_drag_active(self, on):
        self.card.set_drag_active(on)

    def set_error(self, text):
        self.error.setText(text)
        self.error.setVisible(bool(text))


# ---------------------------------------------------------------- main window
class Win(QMainWindow):
    C_CHK, C_EP, C_NAME, C_S, C_E, C_LEN, C_LONG = range(7)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setWindowTitle(f"AT-X Splitter {VERSION}")
        self.resize(1160, 840)
        self.setMinimumSize(1040, 800)
        self.setWindowIcon(QIcon(brand_pixmap(64)))

        # Job model: current file's state is now held in current_job
        self.job_manager = JobManager()
        self.current_job: Job = Job()
        # 配色テーマ。実際の COL は main() で起動時に適用済み。
        self.theme_key = active_theme()
        self._status_tone = "ok"

        self.pending = None
        self.selected_row = 0
        self.last_clean = False
        self.worker = None
        self.snapper = None
        # AT-Xロゴ検出（独立処理）の実行状態。Snapperとは別に保持する。
        # 検出中も境界値は変更せず、結果はスナップ候補への追加だけを行う。
        self.logo_thread = None
        self._logo_job = None
        self.logo_scanning = False
        # 読み込み後の自動補正で、ロゴ検出待ちになっているJobと本編長。
        # ロゴ検出とSnapperは同時実行せず、1件ずつ順番に処理する。
        self._logo_queue: list[tuple[Job, float]] = []
        self._logo_auto = False        # 実行中のロゴ検出が自動補正用か
        self._logo_snap_e = 0.0        # 自動補正へ引き継ぐ本編1話の長さ
        self._logo_started_at = 0.0    # ロゴ検出の開始時刻（処理時間の記録用）
        # 自動ロゴ検出を中止したとき、後続の自動Snapperを開始しないための
        # 対象Job。ロゴ検出だけを止めてSnapperへ進むと「補正の中止」に
        # ならないため、自動補正全体を止める目印として使う。
        self._logo_skip_auto_snap_job = None
        # サムネイル周辺の追加調査（ロゴが見つからない境界だけ）。
        # 追加調査はアイドル時だけ1件ずつ実行し、通常の検出と重ねない。
        self._thumb_probe_thread = None
        self._thumb_probe_job = None
        self._thumb_probe_queue: list[tuple[Job, int, tuple[float, float]]] = []
        self._thumb_probe_attempts = {}   # (job id, row, start) -> 回数
        # 整合性判定のログを、状態が変わったときだけ出すための記憶。
        self._thumb_check_states = {}
        self._thumb_check_seconds = 0.0
        # 実行中の処理の対象Jobを固定するための参照。
        # 処理中に別のJobを読み込んで current_job が変わっても、
        # 結果の保存先・進捗表示の対象を取り違えないようにする。
        self._snap_job = None       # 実行中Snapperの対象Job
        self._snap_e = 0.0          # 補正開始時の本編1話の長さ（秒）
        # 異常判定は補正開始時点の設定で行う。補正中に表示中の別Jobの
        # 設定を変更しても、対象Jobの判定へ混入させない。
        self._snap_p = 0.0          # 補正開始時の周期（秒）
        self._snap_skip = 0.0       # 補正開始時の先頭スキップ（秒）
        self._snap_start_row = None     # 部分再検証の開始行（None=全話）
        self._snap_preserve_long = False  # 長尺設定を自動判定で上書きしない
        self._snap_scope_label = None     # 部分再検証の表示用ラベル
        # 指定範囲スキャンの対象範囲と、対象にした境界キー。
        # 範囲外の境界・予測位置・スナップ結果には書き込まない。
        self._snap_range = None
        self._snap_range_keys = set()
        # 実行中の補正の種類（"full" / "tail" / "reverify"）。局所再検証
        # では確定値をJobへ書かず、候補だけを適用前プランとして保持する。
        self._snap_scope_kind = "full"
        self._reverify_job = None          # 局所再検証の対象Job
        self._reverify_rows = ()           # ユーザーが選んだ要確認の話
        # 局所再検証の開始前状態。キャンセル・失敗時に完全に復元する。
        self._reverify_prev_status = None
        self._reverify_prev_done = set()
        self._reverify_prev_active = None
        self._reverify_prev_report = []
        self._reverify_prev_progress = 0
        self._reverify_prev_scope_start = None
        self._reverify_prev_scope_total = None
        # 補正中に追加されたJobの自動補正を、追加順に1件ずつ実行する。
        # 同じJobは同一性（is）で判定し、二重登録・二重実行を防ぐ。
        self._snap_queue: list[SnapRequest] = []
        # 「補正を中止して分割」で、補正の停止後に開始する分割の対象Job。
        # 補正がすでに停止している場合は即座に分割を開始する。
        self._split_after_cancel_job = None
        # 分割開始直前の境界スナップショット（学習イベント記録用）。
        self._split_snapshot = None
        self._work_job = None       # 実行中Workerの対象Job
        self.running = False
        self.snapping = False
        self.snapped = False
        self.snap_hit = 0
        self.completed_count = 0
        self.job_rows = []
        self.job_index = 0
        # 一括片付けの二重実行防止と、片付け中のJob追加・削除・切り替え防止用。
        self._cleanup_running = False
        self.last_cleanup_results = []
        self._is_shutting_down = False
        # load() の ffprobe は GUI を止めないようバックグラウンドで実行する。
        # 結果は最新の読み込み要求（_load_seq）にだけ反映する。
        self._probe_signals = ProbeSignals()
        self._probe_signals.done.connect(self._on_probe_done)
        self._probe_signals.failed.connect(self._on_probe_failed)
        self._probe_tasks = {}   # seq -> ProbeTask（実行中の参照を保持）
        self._load_seq = 0
        # Snapperからの境界確定通知は、短時間に連続した場合にまとめて
        # 画面へ反映する（Snapper側を待たせず、再描画も抑える）。
        self._snap_ui_pending = {}   # (行, 列) -> 確定位置
        self._snap_ui_job = None     # 保留中の更新が対象とするJob
        self._snap_ui_timer = QTimer(self)
        self._snap_ui_timer.setSingleShot(True)
        self._snap_ui_timer.setInterval(50)
        self._snap_ui_timer.timeout.connect(self._flush_snap_ui)
        # 長尺チェックの連続操作をまとめてから、変更した話以降の境界を
        # 実際の映像・音声で再検証する（設定値の時間加算だけにしない）。
        self._long_reverify = None      # (job, 開始行, 本編長e)
        self._long_reverify_timer = QTimer(self)
        self._long_reverify_timer.setSingleShot(True)
        self._long_reverify_timer.setInterval(700)
        self._long_reverify_timer.timeout.connect(self._on_long_reverify_timeout)

        self._build_ui()
        # Initialize job list with empty list (will be updated when files are loaded)
        self._refresh_job_list()
        self._wire()
        self._setup_shortcuts()

    # ---------- construction ----------
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # topbar
        top = QWidget()
        top.setObjectName("topbar")
        top.setFixedHeight(52)
        t = QHBoxLayout(top)
        t.setContentsMargins(22, 0, 22, 0)
        t.setSpacing(9)
        t.addWidget(BrandMark(18))
        brand = QLabel("AT-X Splitter")
        brand.setObjectName("brandName")
        brand.setFont(ui_font(13, QFont.Weight.DemiBold))
        brand.setAccessibleName("ブランドロゴ")
        brand.setAccessibleDescription("AT-X Splitter のブランド名です")
        t.addWidget(brand)
        self.about_btn = QPushButton("?", self)
        self.about_btn.setObjectName("ver")
        self.about_btn.setFixedSize(32, 32)
        self.about_btn.setCursor(Qt.PointingHandCursor)
        self.about_btn.setToolTip(f"AT-X Splitter {VERSION} - About")
        self.about_btn.setAccessibleName("バージョン情報")
        self.about_btn.setAccessibleDescription(f"アプリケーションのバージョン情報を表示します。{VERSION}")
        t.addWidget(self.about_btn)
        sub = QLabel("連結録画の分割")
        sub.setObjectName("brandSub")
        t.addWidget(sub)
        t.addStretch(1)
        self.chip = StatusChip()
        self.chip.hide()
        t.addWidget(self.chip)
        self.theme_btn = QPushButton("配色 ▾", self)
        self.theme_btn.setObjectName("ver")
        self.theme_btn.setFixedHeight(32)
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setIcon(theme_icon(self.theme_key, 14))
        self.theme_btn.setIconSize(QSize(14, 14))
        self.theme_btn.setToolTip(
            f"テーマ（配色）: {THEMES[self.theme_key]['name']}")
        self.theme_btn.setAccessibleName("配色を変更")
        self.theme_btn.setAccessibleDescription("アプリケーションの配色テーマを選択します")
        t.addWidget(self.theme_btn)
        outer.addWidget(top)

        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)

        self.empty_page = EmptyPage()
        self.stack.addWidget(self.empty_page)

        self.loaded_page = QWidget()
        self.stack.addWidget(self.loaded_page)
        lp = QVBoxLayout(self.loaded_page)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(0)
        self.main = QWidget()
        lp.addWidget(self.main, 1)
        ml = QVBoxLayout(self.main)
        ml.setContentsMargins(18, 22, 14, 22)
        ml.setSpacing(14)

        # Job tabs (画面上部のタブ)
        self.job_list = JobTabBar()
        ml.addWidget(self.job_list)

        # file row
        file_row = QWidget()
        file_row.setMinimumHeight(64)
        fr = QHBoxLayout(file_row)
        fr.setContentsMargins(0, 0, 0, 0)
        fr.setSpacing(26)
        self.file_name = ElidedLabel(Qt.ElideMiddle, COL["bone"])
        self.file_name.setObjectName("fileName")
        self.file_name.setFont(ui_font(17, QFont.Weight.Medium))
        self.file_name.setMinimumWidth(120)
        self.file_name.setAccessibleName("選択中のファイル名")
        self.file_name.setAccessibleDescription("処理対象の動画ファイル名を表示しています")
        fr.addWidget(self.file_name, 1)
        specs = QFrame()
        specs.setObjectName("specs")
        sh = QHBoxLayout(specs)
        sh.setContentsMargins(0, 0, 0, 0)
        sh.setSpacing(0)
        self.spec_len = self._spec("全長")
        self.spec_n = self._spec("話数", "話")
        self.spec_period = self._spec("1話の周期", "分")
        self.spec_gap = self._spec("CM・間隔", "分")
        for s in (self.spec_len, self.spec_n, self.spec_period, self.spec_gap):
            sh.addWidget(s)
        fr.addWidget(specs)
        self.replace_btn = QPushButton("ファイルを差し替え")
        self.replace_btn.setObjectName("replaceBtn")
        self.replace_btn.setFixedHeight(30)
        self.replace_btn.setCursor(Qt.PointingHandCursor)
        self.replace_btn.setToolTip("別の動画ファイルに差し替えます（Ctrl+O）")
        self.replace_btn.setAccessibleName("ファイルを差し替える")
        self.replace_btn.setAccessibleDescription("処理対象の動画ファイルを差し替えます")
        fr.addWidget(self.replace_btn)
        ml.addWidget(file_row)

        # timeline
        tl = QWidget()
        tv = QVBoxLayout(tl)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(0)
        tl_head = QHBoxLayout()
        tl_head.setContentsMargins(0, 0, 0, 0)
        tl_head.setSpacing(14)
        tl_title = QLabel("話の並び")
        tl_title.setObjectName("tlTitle")
        tl_head.addWidget(tl_title)
        tl_head.addStretch(1)
        for kind, text in (("frame", "本編"), ("gap", "CM・間隔"),
                           ("sel", "選択中の話"), ("lock", "固定"),
                           ("exclude", "検出除外")):
            tl_head.addSpacing(10)
            tl_head.addWidget(Swatch(kind))
            lab = QLabel(text)
            lab.setObjectName("legendLabel")
            lab.setToolTip({"frame": "本編の区間（書き出す部分）",
                            "gap": "CMなどの間隔（書き出さない部分）",
                            "sel": "いま選択している話",
                            "lock": "固定した境界（右クリックで解除）",
                            "exclude": "自動検出の対象外にした境界"
                                       "（手動編集は可能・右クリックで解除）"}[kind])
            tl_head.addWidget(lab)
        tv.addLayout(tl_head)
        tv.addSpacing(6)
        self.strip = FilmStrip()
        tv.addWidget(self.strip)
        tl_foot = QHBoxLayout()
        tl_foot.setContentsMargins(0, 0, 0, 0)
        tl_foot.setSpacing(14)
        self.tl_info = QWidget()
        ti = QHBoxLayout(self.tl_info)
        ti.setContentsMargins(0, 0, 0, 0)
        ti.setSpacing(9)
        self.tl_ep = QLabel("")
        self.tl_ep.setObjectName("tlEp")
        self.tl_ep.setFont(mono_font(10))
        self.tl_ep.setAccessibleName("選択中の話数")
        self.tl_start = QLabel("")
        self.tl_start.setObjectName("tlTime")
        self.tl_start.setFont(mono_font(11))
        self.tl_start.setAccessibleName("開始時刻")
        self.tl_arrow = QLabel("→")
        self.tl_arrow.setObjectName("tlArrow")
        self.tl_arrow.setFont(mono_font(10))
        self.tl_end = QLabel("")
        self.tl_end.setObjectName("tlTime")
        self.tl_end.setFont(mono_font(11))
        self.tl_end.setAccessibleName("終了時刻")
        self.tl_len = QLabel("")
        self.tl_len.setObjectName("tlLen")
        self.tl_len.setFont(mono_font(10))
        self.tl_len.setAccessibleName("再生時間")
        for w in (self.tl_ep, self.tl_start, self.tl_arrow, self.tl_end):
            ti.addWidget(w)
        ti.addSpacing(2)
        ti.addWidget(self.tl_len)
        tl_foot.addWidget(self.tl_info)
        tl_foot.addStretch(1)
        hint = QLabel(
            "話を選ぶと表の該当行が選択されます ／ "
            "黄色の境界をドラッグで調整（候補へ吸着） ／ "
            "右クリックで固定・検出除外")
        hint.setObjectName("tlHint")
        tl_foot.addWidget(hint)
        tv.addSpacing(7)
        tv.addLayout(tl_foot)
        ml.addWidget(tl)

        # body: settings | rule | cue
        body = QWidget()
        bh = QHBoxLayout(body)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(26)
        self.sidebar = self._build_sidebar()
        bh.addWidget(self.sidebar)
        rule = QFrame()
        rule.setObjectName("themeRule")
        rule.setFixedWidth(1)
        bh.addWidget(rule)
        cue = self._build_cue()
        bh.addWidget(cue, 1)
        ml.addWidget(body, 1)

        # deck
        self.deck = self._build_deck()
        lp.addWidget(self.deck)

        self.stack.setCurrentWidget(self.empty_page)

    def _spec(self, caption, unit=""):
        w = QWidget()
        w.setMinimumWidth(96)
        v = QVBoxLayout(w)
        v.setContentsMargins(12, 0, 12, 0)
        v.setSpacing(5)
        c = QLabel(caption)
        c.setObjectName("specCaption")
        v.addWidget(c)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        val = QLabel("—")
        val.setObjectName("specValue")
        val.setFont(mono_font(12))
        row.addWidget(val)
        if unit:
            u = QLabel(unit)
            u.setObjectName("specUnit")
            row.addWidget(u)
        else:
            u = None
        row.addStretch(1)
        v.addLayout(row)
        w.value = val
        w.unit = u
        return w

    def _field_group(self, caption, spin, unit):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        c = QLabel(caption)
        c.setObjectName("fieldCaption")
        c.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        h.addWidget(c, 0)
        box = FieldBox(spin, unit)
        h.addWidget(box, 1)
        h.addStretch(1)
        w.box = box
        return w

    def _build_sidebar(self):
        pane = QWidget()
        pane.setObjectName("settingsPane")
        pane.setFixedWidth(268)
        v = QVBoxLayout(pane)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = QLabel("分割の設定")
        title.setObjectName("setTitle")
        head.addWidget(title)
        head.addStretch(1)
        self.reset_link = QPushButton("周期を自動で計算")
        self.reset_link.setObjectName("linkBtn")
        self.reset_link.setCursor(Qt.PointingHandCursor)
        f = ui_font(10)
        f.setUnderline(True)
        self.reset_link.setFont(f)
        head.addWidget(self.reset_link)
        v.addLayout(head)
        v.addSpacing(9)
        rule = QFrame()
        rule.setObjectName("themeRule")
        rule.setFixedHeight(1)
        v.addWidget(rule)
        v.addSpacing(12)

        self.period = QDoubleSpinBox()
        self.period.setRange(10, 90)
        self.period.setDecimals(2)
        self.period.setSingleStep(0.5)
        self.period.setValue(30.0)
        self.length = QDoubleSpinBox()
        self.length.setRange(10, 60)
        self.length.setDecimals(2)
        self.length.setSingleStep(0.25)
        self.length.setValue(24.0)
        self.skip = QDoubleSpinBox()
        self.skip.setRange(0, 30)
        self.skip.setDecimals(1)
        self.skip.setSingleStep(0.5)
        self.skip.setValue(2.0)
        self.preview_spin = QSpinBox()
        self.preview_spin.setRange(1, 30)
        self.preview_spin.setValue(5)

        self.period.setToolTip("CMを含めた1話あたりの長さ（分）。自動で計算した値から調整します。")
        self.period.setAccessibleName("1話の周期")
        self.period.setAccessibleDescription("CMを含めた1話あたりの長さを指定します（分単位）")
        self.length.setToolTip("本編1話の長さ（分）。境界の基準になります。")
        self.length.setAccessibleName("本編の長さ")
        self.length.setAccessibleDescription("本編の各話の長さを指定します（分単位）")
        self.skip.setToolTip("1話目の先頭にあるCMを、書き出しの起点から差し引く秒数。")
        self.skip.setAccessibleName("先頭スキップ")
        self.skip.setAccessibleDescription("1話目の先頭にあるCMの長さを、書き出しの起点から差し引く秒数")
        self.preview_spin.setToolTip("▶を押したときのプレビューで、前後に何秒見るか。")
        self.preview_spin.setAccessibleName("プレビュー前後")
        self.preview_spin.setAccessibleDescription("プレビュー時に前後に何秒見るかを指定します（秒単位）")

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(12)
        grid.addWidget(self._field_group("1話の周期", self.period, "分"), 0, 0)
        grid.addWidget(self._field_group("本編の長さ", self.length, "分"), 0, 1)
        grid.addWidget(self._field_group("先頭スキップ", self.skip, "秒"), 1, 0)
        grid.addWidget(self._field_group("プレビュー前後", self.preview_spin, "秒"), 1, 1)
        v.addLayout(grid)
        v.addSpacing(14)

        self.noover = AmberCheck("既存ファイルは上書きしない")
        self.noover.setChecked(True)
        self.noover.setAccessibleName("既存ファイルは上書きしない")
        self.noover.setAccessibleDescription("分割先に既存ファイルがある場合は上書きしません")
        self.autosnap = AmberCheck("読み込み後・長尺変更後に自動補正する")
        self.autosnap.setChecked(True)
        self.autosnap.setAccessibleName("読み込み後・長尺変更後に自動補正する")
        self.autosnap.setAccessibleDescription(
            "ファイルを読み込んだ後と長尺設定を変更した後に、境界を自動的に補正します")
        v.addWidget(self.noover)
        v.addSpacing(8)
        v.addWidget(self.autosnap)
        v.addSpacing(15)

        self.snap_btn = QPushButton("境界を自動で補正")
        self.snap_btn.setObjectName("snapBtn")
        self.snap_btn.setFixedHeight(36)
        self.snap_btn.setCursor(Qt.PointingHandCursor)
        self.snap_btn.setIcon(make_icon("snap", COL["mute"]))
        self.snap_btn.setIconSize(QSize(14, 14))
        self.snap_btn.setToolTip(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を探します（Ctrl+R）")
        self.snap_btn.setAccessibleName("境界を自動で補正")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を自動的に検出します")
        v.addWidget(self.snap_btn)
        v.addSpacing(7)
        note = QLabel("黒・無音・音の変化・場面転換から、各話の切れ目を探します。")
        note.setObjectName("snapNote")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addSpacing(8)
        # AT-Xロゴ検出。独立した処理で、終了しても境界位置は変わらない。
        # 検出結果は候補の根拠（吸着理由）としてだけ使われる。
        self.logo_btn = QPushButton("AT-Xロゴを検出")
        self.logo_btn.setObjectName("reverifyBtn")
        self.logo_btn.setFixedHeight(32)
        self.logo_btn.setCursor(Qt.PointingHandCursor)
        self.logo_btn.setToolTip(
            "動画全体（指定範囲がある場合はその範囲）を低負荷で走査し、"
            "AT-Xロゴの出現を各話の開始境界へ対応付けます。"
            "検出結果は境界候補・探索中心として使われ、固定・除外・"
            "手動の境界やロゴだけでは位置を確定しません。")
        self.logo_btn.setAccessibleName("AT-Xロゴを検出")
        self.logo_btn.setAccessibleDescription(
            "動画全体をAT-Xロゴの画像照合で調べ、出現を各話の開始境界へ"
            "対応付けます。検出結果は境界候補として使われます")
        v.addWidget(self.logo_btn)
        v.addSpacing(7)
        # 開始位置がロゴで確定している作品では、終了位置は本編の長さから
        # 決まることが多い。終了だけ大きく外れた話を一括で揃える。
        self.align_ends_btn = QPushButton("終了位置を揃える")
        self.align_ends_btn.setObjectName("reverifyBtn")
        self.align_ends_btn.setFixedHeight(32)
        self.align_ends_btn.setCursor(Qt.PointingHandCursor)
        self.align_ends_btn.setToolTip(
            "各話の終了位置を、開始位置＋本編の長さ−2秒に揃えます"
            "（本編24分なら23分58秒）。固定・除外した終了位置は"
            "変更しません。特別MVなどで実際に長い話も短くなるため、"
            "適用前に変更内容を確認します。")
        self.align_ends_btn.setAccessibleName("終了位置を揃える")
        self.align_ends_btn.setAccessibleDescription(
            "各話の終了位置を開始位置と本編の長さから計算して揃えます")
        v.addWidget(self.align_ends_btn)
        v.addSpacing(10)
        # 指定範囲スキャン。範囲内の既存境界だけを検出対象にし、範囲外の
        # 境界・手動編集・固定・除外状態には触れない。範囲はJob単位で保持し、
        # ルーラーのドラッグからも指定できる。
        self.range_check = AmberCheck("検出範囲を指定")
        self.range_check.setToolTip(
            "オンにすると、指定した時間範囲内の境界だけを自動補正します。"
            "範囲外の境界は変更しません。タイムラインのルーラーを"
            "ドラッグして指定することもできます。")
        self.range_check.setAccessibleName("検出範囲を指定")
        self.range_check.setAccessibleDescription(
            "自動補正の対象を開始・終了時刻で指定した範囲内に限定します")
        v.addWidget(self.range_check)
        v.addSpacing(6)
        range_row = QWidget()
        rl = QHBoxLayout(range_row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(5)
        start_cap = QLabel("開始")
        start_cap.setObjectName("fieldCaption")
        self.range_start_edit = QLineEdit()
        self.range_start_edit.setPlaceholderText("30:00")
        self.range_start_edit.setFixedWidth(62)
        self.range_start_edit.setAlignment(Qt.AlignCenter)
        self.range_start_edit.setToolTip("検出を開始する時刻（例: 30:00）")
        self.range_start_edit.setAccessibleName("検出範囲の開始時刻")
        dash = QLabel("–")
        dash.setObjectName("fieldCaption")
        end_cap = QLabel("終了")
        end_cap.setObjectName("fieldCaption")
        self.range_end_edit = QLineEdit()
        self.range_end_edit.setPlaceholderText("45:00")
        self.range_end_edit.setFixedWidth(62)
        self.range_end_edit.setAlignment(Qt.AlignCenter)
        self.range_end_edit.setToolTip("検出を終了する時刻（例: 45:00）")
        self.range_end_edit.setAccessibleName("検出範囲の終了時刻")
        self.range_clear_btn = QPushButton("全体")
        self.range_clear_btn.setObjectName("linkBtn")
        self.range_clear_btn.setCursor(Qt.PointingHandCursor)
        self.range_clear_btn.setFixedHeight(24)
        self.range_clear_btn.setToolTip(
            "範囲指定を解除して、従来どおり動画全体を対象に戻します")
        self.range_clear_btn.setAccessibleName("検出範囲の指定を解除")
        for w in (start_cap, self.range_start_edit, dash, end_cap,
                  self.range_end_edit, self.range_clear_btn):
            rl.addWidget(w)
        rl.addStretch(1)
        v.addWidget(range_row)
        self.range_note = QLabel(
            "範囲内の境界だけを検出します。範囲外・固定・除外の境界は"
            "変更しません。")
        self.range_note.setObjectName("snapNote")
        self.range_note.setWordWrap(True)
        v.addWidget(self.range_note)
        v.addSpacing(8)
        # Phase 2: 要確認と判定された話だけを、手動で局所再検証する。
        self.reverify_btn = QPushButton("要確認の区間を再検証")
        self.reverify_btn.setObjectName("reverifyBtn")
        self.reverify_btn.setFixedHeight(32)
        self.reverify_btn.setCursor(Qt.PointingHandCursor)
        self.reverify_btn.setToolTip(
            "異常判定で「要確認」になった話を選び、その区間だけ境界候補を"
            "集め直して比較します。結果は確認してから適用できます。")
        self.reverify_btn.setAccessibleName("要確認の区間を再検証")
        self.reverify_btn.setAccessibleDescription(
            "異常判定で要確認になった話の境界候補を収集し直し、"
            "現在の境界と比較します。適用前に結果を確認できます")
        self.reverify_btn.hide()
        v.addWidget(self.reverify_btn)
        self.reverify_result_btn = QPushButton("再検証結果を確認")
        self.reverify_result_btn.setObjectName("reverifyReviewBtn")
        self.reverify_result_btn.setFixedHeight(32)
        self.reverify_result_btn.setCursor(Qt.PointingHandCursor)
        self.reverify_result_btn.setToolTip(
            "局所再検証の候補と現在の境界を比較し、適用するか選びます")
        self.reverify_result_btn.setAccessibleName("再検証結果を確認")
        self.reverify_result_btn.setAccessibleDescription(
            "局所再検証の結果を確認し、問題なければ境界へ適用します")
        self.reverify_result_btn.hide()
        v.addWidget(self.reverify_result_btn)
        v.addStretch(1)

        sep = QFrame()
        sep.setObjectName("finishRule")
        sep.setFixedHeight(1)
        v.addWidget(sep)
        v.addSpacing(14)
        ft = QLabel("仕上げ")
        ft.setObjectName("finishTitle")
        v.addWidget(ft)
        v.addSpacing(7)
        ftext = QLabel("全ジョブの全話を書き出せたら、分割ファイルを録画フォルダへ移し、元動画をゴミ箱に入れます。")
        ftext.setObjectName("finishText")
        ftext.setWordWrap(True)
        v.addWidget(ftext)
        v.addSpacing(10)
        self.cleanup_btn = QPushButton("元動画を移動して削除")
        self.cleanup_btn.setObjectName("cleanupBtn")
        self.cleanup_btn.setFixedHeight(32)
        self.cleanup_btn.setEnabled(False)
        self.cleanup_btn.setCursor(Qt.PointingHandCursor)
        self.cleanup_btn.setToolTip("全ジョブの分割が終わったあと、分割ファイルを録画フォルダへ移し、"
                                    "元動画をゴミ箱へ入れます。")
        self.cleanup_btn.setAccessibleName("元動画を移動して削除")
        self.cleanup_btn.setAccessibleDescription("全ジョブの分割が完了した後、分割ファイルを録画フォルダへ移し、元動画をゴミ箱へ削除します")
        v.addWidget(self.cleanup_btn)
        v.addSpacing(7)
        self.cleanup_note = QLabel("全話の分割後に使えます")
        self.cleanup_note.setObjectName("cleanupNote")
        v.addWidget(self.cleanup_note)
        return pane

    def _build_cue(self):
        cue = QWidget()
        v = QVBoxLayout(cue)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        t = QLabel("カット一覧")
        t.setObjectName("cueTitle")
        head.addWidget(t)
        head.addStretch(1)
        self.cue_count = QLabel("")
        self.cue_count.setObjectName("cueCount")
        head.addWidget(self.cue_count)
        v.addLayout(head)
        v.addSpacing(8)

        self.pending_bar = QFrame()
        self.pending_bar.setObjectName("pendingBar")
        self.pending_bar.setFixedHeight(34)
        self.pending_bar.hide()
        ph = QHBoxLayout(self.pending_bar)
        ph.setContentsMargins(10, 0, 8, 0)
        ph.setSpacing(10)
        self.pending_text = QLabel("")
        self.pending_text.setObjectName("pendingText")
        ph.addWidget(self.pending_text)
        ph.addStretch(1)
        self.apply_btn = QPushButton("以降の話に反映")
        self.apply_btn.setObjectName("applyBtn")
        self.apply_btn.setFixedHeight(24)
        self.apply_btn.setCursor(Qt.PointingHandCursor)
        ph.addWidget(self.apply_btn)
        v.addWidget(self.pending_bar)
        self.pending_gap = QWidget()
        self.pending_gap.setFixedHeight(0)
        v.addWidget(self.pending_gap)

        self.table = CueTable(0, 7)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.table.setFocusPolicy(Qt.StrongFocus)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(False)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setAccessibleName("カット一覧テーブル")
        self.table.setAccessibleDescription("分割される各話の境界情報と出力ファイル名を編集します")
        self.header = CheckHeader(self.table)
        self.table.setHorizontalHeader(self.header)
        self.header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.header.setStretchLastSection(False)
        self.header.setFixedHeight(32)
        labels = ["", "話数", "出力ファイル名", "開始", "終了", "長さ", "長尺"]
        tips = {
            self.C_CHK: "分割に含める話を選ぶ。ヘッダーを押すと全選択 / 全解除。",
            self.C_EP: "元ファイルの放送順の話数（E01, E02…）。",
            self.C_NAME: "書き出すファイル名。出力先フォルダの中に作られます。",
            self.C_S: "書き出しの開始位置。ダブルクリックで修正、▶で前後にプレビュー。",
            self.C_E: "書き出しの終了位置。ダブルクリックで修正、▶で前後にプレビュー。",
            self.C_LEN: "この話の長さ。",
            self.C_LONG: "本編が通常の2倍ある話（例: 24分→48分）。",
        }
        for i, text in enumerate(labels):
            item = QTableWidgetItem(text)
            item.setToolTip(tips.get(i, ""))
            if i == self.C_LONG:
                item.setTextAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
            self.table.setHorizontalHeaderItem(i, item)
        for c, w in ((self.C_CHK, 34), (self.C_EP, 48), (self.C_S, 150),
                     (self.C_E, 150), (self.C_LEN, 78), (self.C_LONG, 46)):
            self.header.setSectionResizeMode(c, QHeaderView.Fixed)
            self.table.setColumnWidth(c, w)
        self.header.setSectionResizeMode(self.C_NAME, QHeaderView.Stretch)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.time_delegate = TimeDelegate(self.table)
        self.table.setItemDelegateForColumn(self.C_S, self.time_delegate)
        self.table.setItemDelegateForColumn(self.C_E, self.time_delegate)
        v.addWidget(self.table, 1)
        v.addSpacing(8)
        # 開始位置のサムネイルはテーブルの行には埋め込まず、下部に別領域で置く。
        # 取得は非同期なので、NASが遅くても一覧の操作を止めない。
        self.thumbs = StartThumbnailStrip()
        self.thumbs.episode_clicked.connect(self.select_row)
        self.thumbs.logo_assessed.connect(self.on_thumbnail_logo_assessed)
        v.addWidget(self.thumbs)
        return cue

    def _build_deck(self):
        deck = QFrame()
        deck.setObjectName("deck")
        deck.setFixedHeight(58)
        dv = QVBoxLayout(deck)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(0)
        self.progress = QProgressBar()
        self.progress.setObjectName("deckProgress")
        self.progress.setRange(0, 100)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(2)
        self.progress.hide()
        dv.addWidget(self.progress)
        row = QWidget()
        rh = QHBoxLayout(row)
        rh.setContentsMargins(22, 0, 22, 0)
        rh.setSpacing(9)
        self.status_dot = Dot("ok")
        rh.addWidget(self.status_dot)
        self.status_text = ElidedLabel(Qt.ElideRight, COL["dim"])
        self.status_text.setObjectName("statusText")
        self.status_text.setFont(ui_font(11))
        self.status_text.setAccessibleName("ステータスメッセージ")
        self.status_text.setAccessibleDescription("操作の進行状況を表示します")
        rh.addWidget(self.status_text)
        self.status_meta = QLabel("")
        self.status_meta.setObjectName("statusMeta")
        self.status_meta.setAccessibleName("ステータスメタ情報")
        rh.addWidget(self.status_meta)
        rh.addStretch(1)
        self.open_btn = QPushButton("出力フォルダを開く")
        self.open_btn.setObjectName("openBtn")
        self.open_btn.setFixedHeight(32)
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setToolTip("分割ファイルが保存されるフォルダを開きます")
        self.open_btn.setAccessibleName("出力フォルダを開く")
        self.open_btn.setAccessibleDescription("分割されたファイルが保存されたフォルダを開きます")
        rh.addWidget(self.open_btn)
        self.split_btn = QPushButton("選択した話を分割")
        self.split_btn.setObjectName("splitBtn")
        self.split_btn.setFixedHeight(36)
        self.split_btn.setCursor(Qt.PointingHandCursor)
        self.split_btn.setProperty("role", "primary")
        self.split_btn.setToolTip("チェックした話だけを書き出します（Ctrl+S）")
        self.split_btn.setAccessibleName("選択した話を分割")
        self.split_btn.setAccessibleDescription("チェックした話だけを分割して書き出します")
        rh.addWidget(self.split_btn)
        dv.addWidget(row, 1)
        self._set_progress_visible(False)
        return deck

    # ---------- wiring ----------
    def _wire(self):
        self.empty_page.card.clicked.connect(self.choose_file)
        self.empty_page.card.choose_btn.clicked.connect(self.choose_file)
        self.replace_btn.clicked.connect(self.choose_file)
        self.period.valueChanged.connect(self.on_settings)
        self.length.valueChanged.connect(self.on_settings)
        self.skip.valueChanged.connect(self.on_settings)
        self.preview_spin.valueChanged.connect(lambda _v: None)
        self.reset_link.clicked.connect(self.reset_period)
        self.snap_btn.clicked.connect(self.snap)
        self.logo_btn.clicked.connect(self.logo_scan)
        self.align_ends_btn.clicked.connect(self.align_episode_ends)
        self.reverify_btn.clicked.connect(self._open_reverify_menu)
        self.reverify_result_btn.clicked.connect(
            self._show_reverify_plan_dialog)
        self.split_btn.clicked.connect(self.toggle_run)
        self.open_btn.clicked.connect(self.open_dir)
        self.cleanup_btn.clicked.connect(self.move_and_delete)
        self.apply_btn.clicked.connect(self.apply_pending)
        self.table.itemChanged.connect(self.on_item_changed)
        self.table.itemSelectionChanged.connect(self.on_selection_changed)
        self.strip.row_selected.connect(self.select_row)
        self.strip.boundary_moved.connect(self.on_boundary_moved)
        self.strip.boundary_lock_toggled.connect(self.toggle_boundary_lock)
        self.strip.boundary_exclusion_toggled.connect(
            self.toggle_boundary_exclusion)
        self.strip.boundary_drag_refused.connect(self.on_boundary_drag_refused)
        self.strip.range_selected.connect(self._on_strip_range_selected)
        self.strip.range_cleared.connect(self.clear_scan_range)
        self.range_check.toggled.connect(self._on_range_toggled)
        self.range_start_edit.editingFinished.connect(
            self._on_range_edited)
        self.range_end_edit.editingFinished.connect(
            self._on_range_edited)
        self.range_clear_btn.clicked.connect(self.clear_scan_range)
        self.header.toggle_all.connect(self.set_all_checked)
        self.time_delegate.preview_requested.connect(self.preview)
        self.about_btn.clicked.connect(self.show_about)
        self.theme_btn.clicked.connect(self._open_theme_menu)
        # Job tabs: クリックで選択したJobへ切り替える
        self.job_list.tab_clicked.connect(self._on_job_tab_clicked)

    # ---------- shortcuts ----------
    def _setup_shortcuts(self):
        sc = QShortcut(QKeySequence("Ctrl+O"), self)
        sc.activated.connect(self.choose_file)

        sc = QShortcut(QKeySequence("Ctrl+R"), self)
        sc.activated.connect(self.snap)

        sc = QShortcut(QKeySequence("Ctrl+S"), self)
        sc.activated.connect(self.toggle_run)

        sc = QShortcut(QKeySequence("Escape"), self)
        sc.activated.connect(self._cancel_operation)

    def _cancel_operation(self):
        # 補正を中止して分割する予約が残っていれば、まずそれを取り消す。
        if self._split_after_cancel_job is not None:
            self._split_after_cancel_job = None
            self.set_status("分割の開始を取り消しました", "", "idle")
            self._update_lock()
            return
        job = self.current_job
        # 表示中のJobの補正（自動ロゴ検出・Snapper）が実行中・待機中なら、
        # 補正全体を中止する。ほかのJobの処理は勝手に止めない。
        if self._job_correction_pending(job):
            self._cancel_correction_for_job(job)
            return
        if self.running:
            self.toggle_run()
            return
        if (self.snapper is not None and self.snapper.isRunning()
                and not self.snapping):
            # 結果通知直後の終了待ち。新しい補正は始まらないため、待つ。
            self.set_status("境界の補正の終了を待っています…", "", "idle")

    # ---------- job tabs ----------
    # 表示・進捗の状態はJob単位で保持する。Snapper/Workerで処理中のJobから
    # 別のJobへ表示を切り替えても、状態を混同しないためのプロキシ。
    @property
    def snapped(self) -> bool:
        return self.current_job.snapped

    @snapped.setter
    def snapped(self, value: bool) -> None:
        self.current_job.snapped = bool(value)

    @property
    def snap_hit(self) -> int:
        return self.current_job.snap_hit

    @snap_hit.setter
    def snap_hit(self, value: int) -> None:
        self.current_job.snap_hit = int(value)

    @property
    def completed_count(self) -> int:
        return self.current_job.completed_count

    @completed_count.setter
    def completed_count(self, value: int) -> None:
        self.current_job.completed_count = int(value)

    @property
    def job_rows(self) -> list[int]:
        return self.current_job.job_rows

    @job_rows.setter
    def job_rows(self, value: list[int]) -> None:
        self.current_job.job_rows = list(value)

    @property
    def job_index(self) -> int:
        return self.current_job.job_index

    @job_index.setter
    def job_index(self, value: int) -> None:
        self.current_job.job_index = int(value)

    def _on_job_tab_clicked(self, job):
        """Job tab clicked - switch the editing screen to the selected Job."""
        self.switch_job(job)

    def _refresh_job_list(self):
        """JobManagerのジョブ一覧を表示に反映（空Jobは除外）。"""
        jobs = [j for j in self.job_manager.all() if j.src is not None]
        self.job_list.update_jobs(jobs, self.current_job)
        self._refresh_cleanup_state()

    def _sync_job_tab(self):
        """現在のJobの処理状態をタブに反映する。"""
        self.job_list.update_status(self.current_job, self.current_job.status)

    def _op_targets_current(self) -> bool:
        """実行中の処理の対象Jobが、現在表示中のJobかどうかを返す。

        Snapper/Workerは開始時に対象Jobを `_snap_job` / `_work_job` へ
        固定する。そのため、処理中に別のJobを読み込んで current_job が
        変わっても、表示更新・キャンセル表示の対象を正しく判定できる。
        固定情報がない場合（旧来の状態フラグのみ）は、現在のJobが
        対象であるとみなす。
        """
        if self.logo_scanning:
            return self._logo_job is None or self._logo_job is self.current_job
        if self.snapping:
            return self._snap_job is None or self._snap_job is self.current_job
        if self.running:
            return self._work_job is None or self._work_job is self.current_job
        return False

    def switch_job(self, job: Job) -> bool:
        """既存Jobへ切り替える。

        編集データ（vals/checked/long）はJob側に保持されているため、
        current_jobの置き換えとUI復元のみで切り替えられる。
        Snapper/Workerの実行中でも表示だけを切り替え、実行中の処理は
        停止しない。処理対象は開始時に固定したJob（_snap_job/_work_job）
        のままなので、結果が切り替え先のJobへ混入することはない。
        一括片付け中のみ、対象を固定している間は切り替えを禁止する。

        Returns:
            切り替えに成功した場合はTrue、許可されなかった場合はFalse。
        """
        if job is None:
            return False
        if job is self.current_job:
            return True
        if self._cleanup_running:
            self.set_status("片付け処理中はジョブを切り替えられません", "", "idle")
            return False
        if not job.src:
            self.set_status("空のジョブには切り替えられません", "", "idle")
            return False

        # 表示中のJobへの保留更新を取りこぼさず反映してから切り替える。
        self._flush_snap_ui()
        self.current_job = job
        self._restore_job_ui(job)
        self._refresh_job_list()
        return True

    def _restore_progress_ui(self, job: Job):
        """表示中Jobの進捗表示をJob側の状態から復元する。

        Snapper/Workerの対象Jobを表示している場合だけ、そのJobの最新の
        進捗を表示する。別Jobを表示中は進捗を表示しない。
        """
        if self.running and self._work_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.set_progress(job.progress / 100.0, job.job_rows)
        elif self.logo_scanning and self._logo_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.clear_progress()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
        elif self.snapping and self._snap_job is job:
            self.progress.setRange(0, 100)
            self.progress.setValue(job.progress)
            self.progress.show()
            self.strip.start_scan()
            # 解析済み/解析中の境界表示もJobの状態から復元する。
            self.strip.set_snap_state(job.snap_done, job.snap_active)
        else:
            self.strip.clear_progress()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self.progress.hide()

    def _restore_job_ui(self, job: Job):
        """Jobのデータから画面を復元する。

        Snapper/Workerの実行状態（running/snapping）と対象Jobの参照は
        変更しない。処理中に切り替えても元のJobの処理を継続させるため。
        """
        # 一時状態のリセット（Job固有の編集データは保持する）
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)
        self.selected_row = 0
        self.last_clean = bool(job.clean)
        self.last_jobs = None

        # 全話の分割が正常完了しているJobは、切り替え後も完了状態を維持する。
        # ただし実行中（snapping/running/snap_pending）の状態は上書きしない。
        if job.status not in ("snapping", "reverify", "running", "snap_pending"):
            job.status = "completed" if job.clean else "loaded"

        # ファイル情報
        self.file_name.setText(job.src.name)
        self.file_name.setToolTip(job.src.name)

        # 表示ページ切り替え
        self.empty_page.set_error("")
        self.chip.show()
        self.stack.setCurrentWidget(self.loaded_page)

        # CueTable / FilmStrip をJobデータから再構築（vals/checked/longを保持）。
        # 切り替えだけで分割結果（last_jobs / clean）を捨てない。
        self.rebuild(initial=False, invalidate=False)

        # 進捗は表示中Jobのものだけを復元する。
        self._restore_progress_ui(job)
        # 検出範囲（指定範囲スキャン）もJob単位で復元する。
        self._sync_range_ui(job)
        self._update_lock()
        self.open_btn.setEnabled(True)
        self.update_chip()
        if self.running and self._work_job is job:
            n = len(job.job_rows)
            self.set_status(
                f"{job.src.name} を分割中です（{min(job.job_index, n)}/{n}）",
                f"{job.progress}%", "ok")
        elif self.snapping and self._snap_job is job:
            if self._snap_scope_kind == "reverify":
                self.set_status(f"{job.src.name} の境界を再検証中です",
                                f"{job.progress}%", "ok")
            else:
                self.set_status(f"{job.src.name} の境界を補正中です",
                                f"{job.progress}%", "ok")
        elif job.status == "snap_pending":
            if self._auto_logo_needed(job):
                self.set_status(
                    f"{job.src.name} はAT-Xロゴ検出の待ち状態です", "", "idle")
            else:
                self.set_status(
                    f"{job.src.name} は境界補正の待ち状態です", "", "idle")
        else:
            report = getattr(job, "anomaly_report", None)
            if report is not None:
                # 補正済みJobへ戻ったとき、異常判定の要約と詳細を
                # 再度確認できるようにする（報告のみ・境界は変更しない）。
                needs_review = bool(getattr(report, "review_count", 0)
                                    or getattr(report, "global_issues", ()))
                self.set_status(
                    f"{job.src.name} に切り替えました / "
                    f"{report.summary_text()}", "",
                    "idle" if needs_review else "ok")
                self.status_text.setToolTip(report.tooltip_text())
                if getattr(job, "reverify_plan", None) is not None:
                    self.set_status(
                        f"{job.src.name} の再検証結果を確認できます", "", "ok")
            else:
                self.set_status(f"{job.src.name} に切り替えました", "", "ok")

    # ---------- drag & drop ----------
    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            if self.stack.currentWidget() is self.empty_page:
                self.empty_page.set_drag_active(True)
        else:
            ev.ignore()

    def dragLeaveEvent(self, ev):
        self.empty_page.set_drag_active(False)
        super().dragLeaveEvent(ev)

    def dropEvent(self, ev):
        self.empty_page.set_drag_active(False)
        if ev.mimeData().hasUrls():
            self.load(Path(ev.mimeData().urls()[0].toLocalFile()))

    # ---------- file ----------
    def choose_file(self):
        if self._cleanup_running:
            # 一括片付けの対象を固定している間はJobを追加しない。
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        start = str(self.current_job.src.parent) if self.current_job.src else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, "連結録画を選ぶ", start,
            "動画 (*.mp4 *.mkv *.ts *.m2ts *.mov *.avi);;すべてのファイル (*)")
        if path:
            self.load(Path(path))

    def show_error(self, text):
        if self.stack.currentWidget() is self.empty_page:
            self.empty_page.set_error(text)
        else:
            self.set_status(text, "", "alert")

    def load(self, path):
        """動画ファイルを読み込み、Jobとして追加する。

        ffprobe はバックグラウンドで実行し、完了後に `_finish_load()` で
        Jobを作成する。Snapper実行中でもGUIを止めずに追加できる。
        """
        if self._cleanup_running:
            # 一括片付けの対象を固定している間はJobを追加しない。
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        if self.running:
            # Workerによる分割中は、単一Workerの制約を守るため追加を受け付けない。
            # 境界補正中（Snapper実行中）は、Snapperが対象Jobに固定されているため
            # 別Jobの追加・読み込みを許可する。
            self.set_status("分割中はファイルを差し替えられません", "", "idle")
            return
        m = NAME_RE.match(path.stem)
        if not m:
            self.show_error(f"ファイル名を解釈できません: {path.name}\n"
                            "「作品名 - S02E01-E12.mp4」の形式にしてください。")
            return

        # ffprobe はGUIスレッドで待たず、バックグラウンドで実行する。
        # SnapperがI/Oを占有している間もイベントループを止めない。
        # 連続してファイルを追加した場合は、最新の要求の結果だけを反映する。
        self._load_seq += 1
        task = ProbeTask(self._load_seq, path, self._probe_signals)
        self._probe_tasks[task.seq] = task
        task.start()
        if not self.snapping:
            self.set_status(f"{path.name} の長さを確認しています…", "", "ok")

    def _on_probe_done(self, seq, path, dur):
        self._probe_tasks.pop(seq, None)
        if seq != self._load_seq or self._is_shutting_down:
            # 新しい読み込み要求に追い越された、または終了処理中。
            return
        # probe 中に状態が変わった場合は、load() 開始時と同じ条件で拒否する。
        if self._cleanup_running:
            self.set_status("片付け処理中はファイルを追加できません", "", "idle")
            return
        if self.running:
            self.set_status("分割中はファイルを差し替えられません", "", "idle")
            return
        m = NAME_RE.match(path.stem)
        if not m:
            self.show_error(f"ファイル名を解釈できません: {path.name}\n"
                            "「作品名 - S02E01-E12.mp4」の形式にしてください。")
            return
        self._finish_load(path, m, dur)

    def _on_probe_failed(self, seq, message):
        self._probe_tasks.pop(seq, None)
        if seq != self._load_seq or self._is_shutting_down:
            return
        self.show_error(f"ffprobe で長さを読めません: {message}")

    def _finish_load(self, path, m, dur):
        """ffprobe の結果を受けて Job を生成し、画面へ反映する。"""
        title = m.group(1).strip()
        season = int(m.group(2))
        first = int(m.group(3))
        last = int(m.group(4)) if m.group(4) else first
        # Create Job instance for this file
        self.current_job = Job(
            src=path,
            title=title,
            season=season,
            first=first,
            N=last - first + 1,
            D=dur,
        )
        self.current_job.checked = [True] * self.current_job.N
        self.current_job.long = [False] * self.current_job.N
        self.current_job.status = "loaded"

        # Register the Job with JobManager
        job_id = self.job_manager.add(self.current_job)

        # Update job list display
        self._refresh_job_list()

        self.empty_page.set_error("")
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)
        self.selected_row = 0
        # 実行中の処理状態（running/snapping）と _snap_job は変更しない。
        # 表示を新しいJobへ切り替えても、Snapperは元のJobへ結果を書き込む。
        # self.running は上のガードでFalseの場合のみここへ来る。
        self.snapped = False
        self.snap_hit = 0
        self.job_rows = []
        self.completed_count = 0
        self.strip.clear_progress()
        self.strip.stop_scan()
        # 表示を新しいJobへ切り替えるため、前のJobの解析状態は持ち込まない。
        self.strip.clear_snap_state()
        self._clear_snap_ui_pending()
        self.progress.hide()
        self.file_name.setText(path.name)
        self.file_name.setToolTip(path.name)
        self.length.blockSignals(True)
        self.length.setValue(24.0)
        self.length.blockSignals(False)
        self.chip.show()
        self.update_chip()
        self.stack.setCurrentWidget(self.loaded_page)
        self.reset_period(rebuild=False)
        self.rebuild(initial=True)
        # 新しいJobでは検出範囲・除外状態を引き継がない。
        self._sync_range_ui(self.current_job)
        self._update_lock()
        self.open_btn.setEnabled(True)
        self.progress.hide()
        if self.autosnap.isChecked() and self.current_job.N > 1:
            # 補正の対象と本編長をこの時点で固定する。待機後に開始する
            # 場合も、そのとき表示・変更されている別Jobの値は使わない。
            job = self.current_job
            e = self.length.value() * 60
            # 読み込み後の自動補正は「ロゴ検出→Snapper」の順で行う。
            # 他の処理が実行中なら、その終了後に同じ順序で開始する。
            busy = (self._snap_busy() or self._logo_busy()
                    or bool(self._logo_queue))
            if self._auto_logo_needed(job):
                self.set_status(
                    "読み込みました。AT-Xロゴを検出してから境界を補正します…",
                    "ロゴ検出待ち", "ok")
            elif busy:
                self.set_status(
                    "読み込みました。現在の補正が終わると、このJobの境界を自動補正します",
                    "補正待ち", "idle")
            else:
                self.set_status("境界を検出します…", "", "ok")
            if busy:
                # 実行中の処理がある場合は、待機キューへ登録してから
                # 現在の処理の終了を待つ（起動直後の遅延を挟まない）。
                self._request_auto_snap_for_job(job, e)
            else:
                QTimer.singleShot(
                    80, lambda: self._request_auto_snap_for_job(job, e))
        else:
            self.snapped = False
            self.update_chip()
            if self.snapping:
                self.set_status("読み込みました。ほかのJobの境界補正が終わるまでお待ちください",
                                "補正中", "idle")
            else:
                self.set_status("▶を押して境界を補正してください", "未補正", "ok")

    def reset_period(self, rebuild=True):
        if not self.current_job.src:
            return
        p = auto_period(self.current_job.D, self.current_job.N, self.length.value() * 60)
        self.period.blockSignals(True)
        self.period.setValue(p / 60)
        self.period.blockSignals(False)
        if rebuild:
            self.rebuild()
            self.current_job.expected.clear()
            self._invalidate_reverify_plan(self.current_job)
            self.set_status("設定を変更しました。境界を補正してください。", "未補正", "idle")

    def on_settings(self, _v=None):
        if not self.current_job.src:
            return
        self.rebuild()
        # 設定値が変わったので、長尺変更時に作った予測位置は使わない。
        self.current_job.expected.clear()
        # 本編長・周期が変わったため、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        self.set_status("設定を変更しました。境界を補正してください。", "未補正", "idle")

    # ---------- table / values ----------
    def _output_name(self, i):
        return self.current_job.output_name(i)

    def _enforce_job_boundary_order(self, job, *, sync_ui=True, extra_hard=()):
        """Jobの全境界の順序を保証し、直した境界を返す。

        固定・自動検出の対象外は動かさず、ロゴ確定開始 > 手動 > 自動、
        同順位では開始 > 終了 の優先で、信頼度の低い側を詰める。
        境界を書き換える経路はすべて最後にここを通すこと。
        sync_ui=True なら表示中Jobの表セルと話長も合わせる
        （FilmStripの再描画は呼び出し側の refresh_strip に任せる）。
        """
        hard = {(r, c) for (r, c) in job.vals
                if boundary_is_locked(job, r, c)
                or boundary_is_excluded(job, r, c)}
        # 指定範囲・部分再検証では、対象外の境界をアンカーにして
        # 対象内の境界側を詰める（対象外を変更しない約束を守る）。
        hard |= set(extra_hard or ())
        fixed, changed = enforce_boundary_order(
            job.vals, job.D, hard=hard,
            manual=getattr(job, "manual", None) or (),
            logo_starts=(getattr(job, "logo_confirmed_starts", None)
                         or {}).keys())
        if not changed:
            return changed
        for key, (_old, new) in changed.items():
            job.vals[key] = new
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        if sync_ui and job is self.current_job:
            self.table.blockSignals(True)
            try:
                for (r, c), (_old, new) in changed.items():
                    if 0 <= r < self.table.rowCount():
                        it = self.table.item(r, c)
                        if it is not None:
                            it.setText(fmt(new))
            finally:
                self.table.blockSignals(False)
            for r in sorted({r for r, _c in changed}):
                self.update_len(r)
        return changed

    def rebuild(self, initial=False, invalidate=True):
        if not self.current_job.src:
            return
        e = self.length.value() * 60
        p = self.period.value() * 60
        job = self.current_job
        if len(job.long) != job.N:
            job.long = [False] * job.N
        if len(job.checked) != job.N:
            job.checked = [True] * job.N
        cuts = build_cuts(job.D, job.N, e, p, self.skip.value(), job.long)
        # Only reset vals for initial file load (new Job).
        # For UI rebuild (initial=False), preserve existing vals to retain user edits.
        if initial:
            job.vals = {}
            job.expected = {}
            job.manual = set()
            job.locked = set()
            job.excluded = set()
            job.scan_range = None
            job.snap_candidates = {}
            job.anomaly_report = None
            job.reverify_plan = None
        # 既存値と予測値の混在（欠けた境界だけ予測で補う場合）でも
        # 順序が崩れないよう、表を作る前に全境界を揃えておく。
        for i, (s_, en) in enumerate(cuts):
            if initial or (i, self.C_S) not in job.vals:
                job.vals[(i, self.C_S)] = s_
            if initial or (i, self.C_E) not in job.vals:
                job.vals[(i, self.C_E)] = en
        self._enforce_job_boundary_order(job, sync_ui=False)
        self.pending = None
        self.pending_bar.hide()
        self.table.blockSignals(True)
        self.table.clearContents()
        self.table.setRowCount(len(cuts))
        self.check_cells = []
        self.long_cells = []
        for i, (s_, en) in enumerate(cuts):
            # Preserve user-edited values on non-initial rebuilds: only fill in
            # keys that are not yet present (a fresh Job on initial load).
            if initial or (i, self.C_S) not in job.vals:
                job.vals[(i, self.C_S)] = s_
            if initial or (i, self.C_E) not in job.vals:
                job.vals[(i, self.C_E)] = en
            # checkbox
            cb = AmberCheck()
            cb.setChecked(job.checked[i])
            cb.setToolTip(f"{job.episode_label(i)} を分割に含める")
            cb.toggled.connect(lambda on, r=i: self.set_checked(r, on))
            cell = QWidget()
            cell.setObjectName("checkCell")
            cl = QHBoxLayout(cell)
            cl.setContentsMargins(0, 0, 0, 0)
            cl.setAlignment(Qt.AlignCenter)
            cl.addWidget(cb)
            self.table.setCellWidget(i, self.C_CHK, cell)
            self.check_cells.append(cell)
            # ep
            ep = QTableWidgetItem(job.episode_label(i))
            ep.setFlags(Qt.ItemIsEnabled)
            ep.setFont(mono_font(10.5))
            ep.setForeground(QBrush(qcol("mute")))
            self.table.setItem(i, self.C_EP, ep)
            # name
            nm = QTableWidgetItem(job.output_name(i))
            nm.setFlags(Qt.ItemIsEnabled)
            nm.setFont(ui_font(12))
            nm.setForeground(QBrush(qcol("dim")))
            nm.setToolTip(job.output_name(i))
            self.table.setItem(i, self.C_NAME, nm)
            # start/end
            for c in (self.C_S, self.C_E):
                it = QTableWidgetItem(fmt(job.vals[(i, c)]))
                if boundary_is_locked(job, i, c):
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    it.setToolTip("固定中の境界です（タイムラインで右クリックして解除）")
                else:
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
                    if boundary_is_excluded(job, i, c):
                        it.setToolTip(
                            "自動検出の対象外です（手動編集はできます / "
                            "タイムラインで右クリックして解除）")
                    else:
                        it.setToolTip("ダブルクリックで時刻を修正 / ▶ でプレビュー")
                it.setFont(mono_font(11.5))
                it.setForeground(QBrush(qcol("dim")))
                self.table.setItem(i, c, it)
            ln = QTableWidgetItem(fmt(job.vals[(i, self.C_E)] - job.vals[(i, self.C_S)])[:8])
            ln.setFlags(Qt.ItemIsEnabled)
            ln.setFont(mono_font(11))
            ln.setForeground(QBrush(qcol("mute")))
            self.table.setItem(i, self.C_LEN, ln)
            # long checkbox
            lcb = AmberCheck()
            lcb.setChecked(job.long[i])
            lcb.setToolTip(f"{job.episode_label(i)} を長尺（2倍）として扱う")
            lcb.toggled.connect(lambda on, r=i: self.set_long(r, on))
            lcell = QWidget()
            lcell.setObjectName("longCell")
            ll = QHBoxLayout(lcell)
            ll.setContentsMargins(0, 0, 0, 0)
            ll.setAlignment(Qt.AlignCenter)
            ll.addWidget(lcb)
            self.table.setCellWidget(i, self.C_LONG, lcell)
            self.long_cells.append(lcell)
            self.table.setRowHeight(i, 32)
        self.table.blockSignals(False)
        self.selected_row = min(self.selected_row, max(0, len(cuts) - 1))
        self.table.setCurrentCell(self.selected_row, self.C_NAME)
        self.table.selectRow(self.selected_row)
        self.update_specs()
        self.refresh_strip()
        self.sync_counts()
        self.update_row_visuals()
        self._update_sel_info()
        if not initial:
            # 表示切り替え（invalidate=False）では補正済み状態を保持する。
            if invalidate:
                self.snapped = False
                self.invalidate_result()
            self.hide_pending()
            self.update_chip()
            self._update_lock()

    def update_specs(self):
        if not self.current_job.src:
            return
        p = self.period.value() * 60
        e = self.length.value() * 60
        self.spec_len.value.setText(fmt(self.current_job.D)[:8])
        self.spec_n.value.setText(str(self.current_job.N))
        self.spec_period.value.setText(f"{p / 60:.2f}")
        self.spec_gap.value.setText(f"{max(p - e, 0) / 60:.2f}")

    def refresh_strip(self):
        job = self.current_job
        cuts = [(job.vals.get((r, self.C_S), 0.0), job.vals.get((r, self.C_E), 0.0))
                for r in range(self.table.rowCount())]
        self.strip.set_data(cuts, job.D, job.checked, job.long, job.episode_label)
        # 境界の固定状態と、自動補正が見つけたスナップ候補もJobから復元する。
        self.strip.set_boundary_state(
            job.locked, job.snap_candidates, job.excluded)
        # 指定範囲スキャンの対象範囲もJobから復元する（実行前に確認できる）。
        self.strip.set_scan_range(job.scan_range)
        self.strip.set_selected(self.selected_row)
        # 開始時刻が変わった話のサムネイルだけを更新対象にする。
        self._sync_start_thumbs()

    def _thumb_settled_rows(self, job):
        """サムネイル取得を開始してよい開始行を返す（None=全行）。

        境界検出中は、まだ検出されていない開始位置（予測値）で画像を
        取得すると、確定後に同じ話をもう一度取得することになる。開始
        境界が確定した話・手動修正された話・固定された話・今回の検出
        対象より前の話だけを取得対象にする。検出終了後は全行。
        """
        if not (self.snapping and self._snap_job is job):
            return None
        if self._snap_scope_kind == "reverify":
            # 局所再検証は現在値を変更しないため、全行を取得してよい。
            return None
        if self._snap_scope_kind == "range":
            # 指定範囲スキャンでは、対象外の行（範囲外・除外）の開始位置は
            # 変更されないため、そのまま取得を開始してよい。対象行だけ
            # 検出完了を待たせる。
            targets = {r for (r, c) in self._snap_range_keys
                       if c == self.C_S and (r, c) not in job.excluded}
            rows = {r for r in range(self.table.rowCount())
                    if r not in targets}
            rows.update(r for (r, c) in job.snap_done if c == self.C_S)
            return rows
        rows = {r for (r, c) in job.snap_done if c == self.C_S}
        rows.update(r for (r, c) in job.manual if c == self.C_S)
        rows.update(r for (r, c) in job.locked if c == self.C_S)
        # 自動検出の対象外にした開始位置も現在値のまま確定している。
        rows.update(r for (r, c) in job.excluded if c == self.C_S)
        if self._snap_start_row is not None:
            # 部分再検証より前の開始位置は確定済みとして扱う。
            rows.update(range(0, min(int(self._snap_start_row),
                                     self.table.rowCount())))
        return rows

    def _sync_start_thumbs(self):
        """Jobの現在の開始時刻をサムネイル表示へ渡す。

        境界検出や動画の再解析は行わない。表示中のJobの vals を読むだけ
        なので、自動補正・手動修正・長尺変更のどの経路でも同じ値を使う。
        境界検出中は、開始位置が確定した話から順に取得を開始する。
        """
        job = self.current_job
        if not job.src:
            self.thumbs.clear()
            return
        # 境界検出・ロゴ検出中もサムネイル取得は止めない。同じNASを
        # 奪い合わないよう、取得の並列数だけを絞る。確定した開始位置から
        # 順次取得し、検出が終わったら通常の並列数へ戻す。
        busy = ((self.snapping and self._snap_job is job)
                or (self.logo_scanning and self._logo_job is job))
        self.thumbs.set_boundary_busy(busy)
        entries = []
        for r in range(self.table.rowCount()):
            t = job.vals.get((r, self.C_S))
            if t is None:
                continue
            entries.append((r, job.episode_label(r), float(t)))
        self.thumbs.set_episodes(
            job, job.src, entries, fetch_rows=self._thumb_settled_rows(job))
        # 表示中のJobについて、取得済みサムネイルとロゴ区間の整合性を更新する。
        self._update_thumbnail_checks(job)

    # ---------- サムネイルとロゴの整合性 ----------
    def _job_cache_id(self, job):
        """サムネイルのキーに使うJob識別子（StartThumbnailStripと同じ規則）。"""
        if job is None:
            return None
        return job.id if job.id is not None else f"obj:{id(job)}"

    def _thumbnail_scan_segments(self, job, row):
        """開始境界に対するロゴ区間を、保存済みの検出結果から集める。

        新しいデコードは行わない。通常のロゴ検出結果に、サムネイル周辺の
        追加調査結果と、スナップ候補に残っているロゴ位置を加える。
        """
        key = (row, self.C_S)
        out = []
        info = getattr(job, "logo_scan_info", None) or {}
        for item in info.get("detections", ()) or ():
            try:
                if (int(item.get("row", -1)) == row
                        and int(item.get("col", -1)) == self.C_S):
                    out.append(dict(item))
            except (TypeError, ValueError):
                continue
        for item in ((getattr(job, "thumbnail_probe_results", None) or {})
                     .get(key, ()) or ()):
            data = dict(item)
            data["probe"] = True
            out.append(data)
        # 検出結果が残っていない場合（古いJob・失敗時）の予備。
        for cand in ((getattr(job, "snap_candidates", None) or {})
                     .get(key, ()) or ()):
            conf = float(getattr(cand, "logo", 0.0) or 0.0)
            if conf <= 0.0:
                continue
            pos = float(getattr(cand, "pos", 0.0) or 0.0)
            out.append({"start": pos, "end": pos, "confidence": conf,
                        "similarity": 0.0, "peak_time": pos})
        return out

    def _update_thumbnail_checks(self, job):
        """開始サムネイルとロゴ区間の整合性判定を更新する（報告のみ）。

        サムネイル画像・ロゴ検出結果・現在の境界値だけを読み、境界値や
        固定・除外・手動の状態は変更しない。
        """
        if job is None or job is not self.current_job or not job.src:
            return
        try:
            from logo_detection import check_thumbnail_consistency
        except Exception:  # noqa: BLE001 - 照合できない環境でもUIを止めない
            return
        started = time.monotonic()
        scan_state = str(getattr(job, "logo_scan_state", "none") or "none")
        job_id = self._job_cache_id(job)
        checks = {}
        per_row = {}
        logged = {}
        for r in range(self.table.rowCount()):
            t = job.vals.get((r, self.C_S))
            if t is None:
                continue
            item = self.thumbs.item_for_row(r)
            fetch_time = thumbnail_fetch_time(t)
            thumb = None
            if (item is not None
                    and abs(float(item.fetch_time) - fetch_time) <= 1e-6):
                thumb = self.thumbs.assessment_for(item.key)
            check = check_thumbnail_consistency(
                r, t, fetch_time, thumb,
                self._thumbnail_scan_segments(job, r),
                scan_state=scan_state,
                locked=boundary_is_locked(job, r, self.C_S),
                excluded=boundary_is_excluded(job, r, self.C_S),
                manual=(r, self.C_S) in (getattr(job, "manual", None) or ()))
            data = check.to_dict()
            if r == 0:
                # 先頭話の開始は設定値（先頭スキップ）をそのまま使うため、
                # 判定は表示するが自動変更の対象外であることを明示する。
                data["reason"] = (str(data.get("reason") or "")
                                  + "（先頭話の開始は設定値のため自動変更対象外）")
                data["protected"] = data.get("protected") or "first"
            checks[(r, self.C_S)] = data
            per_row[r] = data
            log_key = (job_id, r, round(float(t), 3))
            logged[log_key] = check.state
            if self._thumb_check_states.get(log_key) != check.state:
                LOGO_LOG.info(
                    "thumbnail consistency: job=%s row=%d start=%.3f "
                    "thumb_time=%.3f state=%s sim=%.3f conf=%.3f "
                    "logo_end=%s lead=%s source=%s reason=%s",
                    self._job_label(job), r + 1, float(t),
                    fetch_time, check.state,
                    check.similarity, check.confidence,
                    ("" if check.logo_end is None else f"{check.logo_end:.2f}"),
                    ("" if check.lead is None else f"{check.lead:+.2f}"),
                    check.source, check.reason)
        job.thumbnail_checks = checks
        self._thumb_check_states = logged
        self._thumb_check_seconds = time.monotonic() - started
        self.thumbs.set_logo_checks(per_row)
        self._update_logo_tooltip(job)

    def on_thumbnail_logo_assessed(self, key, result):
        """サムネイルのロゴ照合結果を受けて、整合性判定を更新する。"""
        job = self.current_job
        if job is None or not job.src or result is None:
            return
        if not key or key[0] != self._job_cache_id(job):
            return
        self._update_thumbnail_checks(job)
        self._maybe_schedule_thumbnail_probes(job)

    def _thumbnail_support_for(self, job, bound_keys):
        """Snapperへ渡す、開始サムネイルで確認できたロゴの支持情報。

        整合判定が ok で、サムネイル自体がロゴを検出した境界だけを返す。
        既存の境界候補を支持する加点に使い、新しい候補位置は作らない。
        固定・除外・手動の境界は対象外。
        """
        support = {}
        if job is None:
            return support
        for (r, c), check in (getattr(job, "thumbnail_checks", None) or {}).items():
            if c != self.C_S or (r, c) not in bound_keys:
                continue
            if check.get("state") != "ok" or not check.get("thumb_detected"):
                continue
            conf = float(check.get("confidence", 0.0) or 0.0)
            if conf < LOGO_MIN_CONFIDENCE:
                continue
            if ((r, c) in (getattr(job, "manual", None) or ())
                    or boundary_is_locked(job, r, c)
                    or boundary_is_excluded(job, r, c)):
                continue
            t = job.vals.get((r, c))
            if t is None:
                continue
            if abs(float(check.get("start", -1e9)) - float(t)) > 1e-3:
                # 表示後に境界が変わった古い判定は使わない。
                continue
            support[(r, c)] = [(float(t), conf)]
        return support

    # ---------- ロゴ主軸探索の診断 ----------
    def _update_logo_tooltip(self, job):
        """ロゴ検出数・出現時刻・対応エピソード・推定境界をツールチップに示す。"""
        if not hasattr(self, "logo_btn"):
            return
        job = job if job is not None else self.current_job
        if job is None:
            return
        occurrences = list(getattr(job, "logo_occurrences", None) or ())
        hypotheses = dict(getattr(job, "logo_hypotheses", None) or {})
        info = dict(getattr(job, "logo_scan_info", None) or {})
        if str(info.get("mode", "")) != "full" and not occurrences:
            self.logo_btn.setToolTip(
                "動画全体を低負荷で走査し、AT-Xロゴの出現を各話の"
                "開始境界へ対応付けます。検出結果は境界候補・探索中心と"
                "して使われ、固定・除外・手動の境界は変更しません。")
            return
        scan_s = float(info.get("scan_seconds", 0.0) or 0.0)
        refine_s = float(info.get("refine_seconds", 0.0) or 0.0)
        lead = float(info.get("lead_prior", 0.0) or 0.0)
        lead_src = str(info.get("lead_source", ""))
        lines = [
            f"検出 {len(occurrences)}件 / 対応 {int(info.get('matched', 0) or 0)}"
            f" / 余分 {int(info.get('extra', 0) or 0)}"
            f" / 欠落 {int(info.get('missing', 0) or 0)}",
            f"探索 {scan_s:.1f}秒・詳細解析 {refine_s:.1f}秒"
            f" / ロゴ終了→開始の推定 {lead:.2f}秒"
            f"（{'実測' if lead_src == 'observed' else '既定'}）",
        ]
        scan_errors = int(info.get("scan_errors", 0) or 0)
        refine_errors = int(info.get("refine_errors", 0) or 0)
        if scan_errors or refine_errors:
            lines.append(
                f"一部の解析に失敗: 走査 {scan_errors}件・詳細 {refine_errors}件")
        for occ in occurrences:
            episode = occ.get("episode") or "—"
            status = str(occ.get("status", ""))
            line = (f"#{int(occ.get('index', 0)) + 1:02d} "
                    f"{fmt(float(occ.get('start', 0.0)))}–"
                    f"{fmt(float(occ.get('end', 0.0)))} "
                    f"類似度 {float(occ.get('similarity', 0.0)):.3f}・"
                    f"信頼度 {float(occ.get('confidence', 0.0)):.2f}"
                    f" → {episode} [{status}]")
            if occ.get("estimated_start") is not None:
                line += f" 推定境界 {fmt(float(occ['estimated_start']))}"
                if occ.get("delta") is not None:
                    line += f"（現行から {float(occ['delta']):+.1f}秒）"
            lines.append(line)
            reason = str(occ.get("reason") or "")
            if reason:
                lines.append(f"    {reason}")
        if hypotheses:
            lines.append("境界ごとの推定と結果:")
            for key, hyp in sorted(hypotheses.items()):
                kind = "開始" if hyp.get("kind") == "start" else "前話終了"
                line = (f"  {job.episode_label(int(key[0]))}{kind} "
                        f"推定 {fmt(float(hyp.get('position', 0.0)))}"
                        f"（現行 {float(hyp.get('delta', 0.0)):+.1f}秒）")
                if hyp.get("final") is not None:
                    line += f" → 結果 {fmt(float(hyp['final']))}"
                if hyp.get("decision_reason"):
                    line += f" [{hyp.get('decision_reason')}]"
                lines.append(line)
        self.logo_btn.setToolTip("\n".join(lines))

    def _update_logo_hypothesis_results(self, job):
        """Snapperの結果を、ロゴ対応付けの診断へ反映する（表示のみ）。"""
        if job is None:
            return
        decisions = {}
        for decision in (getattr(job, "snap_report", None) or ()):
            try:
                decisions[(int(decision.row), int(decision.col))] = decision
            except (AttributeError, TypeError, ValueError):
                continue
        for key, hyp in (getattr(job, "logo_hypotheses", None) or {}).items():
            position = hyp.get("position")
            decision = decisions.get(key)
            if decision is None:
                # 今回のSnapperで解析されていない境界（範囲外など）は、
                # 最終結果として記録しない。
                hyp["final"] = None
                hyp["final_delta"] = None
                hyp["adopted"] = None
                continue
            final = job.vals.get(key)
            hyp["final"] = final
            hyp["final_delta"] = (
                float(final) - float(position)
                if (final is not None and position is not None) else None)
            hyp["decision_source"] = str(getattr(decision, "source", ""))
            hyp["decision_reason"] = str(getattr(decision, "reason", ""))
            chosen = getattr(decision, "chosen", None)
            hyp["chosen"] = chosen
            hyp["adopted"] = bool(
                chosen is not None and position is not None
                and abs(float(chosen) - float(position))
                <= LOGO_FIRST_ADOPT_TOL)
        for occ in (getattr(job, "logo_occurrences", None) or ()):
            key = occ.get("key")
            if not key or tuple(key) not in decisions:
                continue
            final = job.vals.get(tuple(key))
            occ["final_start"] = final
            if final is not None and occ.get("estimated_start") is not None:
                occ["final_delta"] = (float(final)
                                      - float(occ["estimated_start"]))
        if job is self.current_job:
            self._update_logo_tooltip(job)

    # ---------- サムネイル周辺の追加調査 ----------
    def _maybe_schedule_thumbnail_probes(self, job):
        """ロゴが見つからない開始境界だけ、サムネイル周辺の追加調査を予約する。

        通常のロゴ検出（境界の前後12秒）が完了していること、ほかの重い
        処理が動いていないことを条件にする。追加調査は一度に
        THUMB_LOGO_PROBE_MAX 件まで予約し、1件終わるたびに次の対象を
        探す（通常の補正を遅らせない）。
        """
        if self._is_shutting_down or job is None or job is not self.current_job:
            return
        if self._thumb_probe_thread is not None or self._thumb_probe_queue:
            return
        if (self.snapping or self.logo_scanning or self.running
                or self._cleanup_running or self._logo_busy()
                or self._snap_busy()):
            return
        scan_state = str(getattr(job, "logo_scan_state", "none") or "none")
        if scan_state not in ("done", "failed"):
            # ロゴ検出の対象外（自動補正オフ）や実行中は追加調査しない。
            return
        done = set(getattr(job, "thumbnail_probe_done", set()) or ())
        job_id = self._job_cache_id(job)
        for (r, c), check in sorted(
                (getattr(job, "thumbnail_checks", None) or {}).items()):
            if c != self.C_S or r == 0:
                continue
            if check.get("state") != "check" or check.get("protected"):
                continue
            if check.get("logo_end") is not None:
                # ロゴ区間は既に分かっている。位置の矛盾は判定側で報告する。
                continue
            if (r, c) in done:
                continue
            t = job.vals.get((r, c))
            if t is None:
                continue
            attempt_key = (job_id, r, round(float(t), 3))
            if self._thumb_probe_attempts.get(attempt_key, 0) >= 2:
                continue
            f = thumbnail_fetch_time(t)
            lo = max(0.0, f - THUMB_LOGO_PROBE_BEFORE)
            hi = min(float(job.D or (f + THUMB_LOGO_PROBE_AFTER)),
                     f + THUMB_LOGO_PROBE_AFTER)
            if hi - lo < 1.0:
                continue
            self._thumb_probe_queue.append(
                (job, r, (lo, hi), float(t)))
            if len(self._thumb_probe_queue) >= THUMB_LOGO_PROBE_MAX:
                break
        if self._thumb_probe_queue:
            self._start_next_thumbnail_probe()

    def _start_next_thumbnail_probe(self):
        """予約済みの追加調査を1件開始する（開始できたらTrue）。"""
        if (self._is_shutting_down or self._thumb_probe_thread is not None):
            return False
        if (self.snapping or self.logo_scanning or self.running
                or self._cleanup_running or self._logo_busy()
                or self._snap_busy()):
            return False
        while self._thumb_probe_queue:
            job, row, window, start = self._thumb_probe_queue.pop(0)
            if job is None or not job.src:
                continue
            t = job.vals.get((row, self.C_S))
            if t is None or abs(float(t) - float(start)) > 1e-3:
                continue
            check = ((getattr(job, "thumbnail_checks", None) or {})
                     .get((row, self.C_S)))
            if not check or check.get("state") != "check":
                continue
            if check.get("logo_end") is not None:
                continue
            attempt_key = (self._job_cache_id(job), row,
                           round(float(start), 3))
            self._thumb_probe_attempts[attempt_key] = (
                self._thumb_probe_attempts.get(attempt_key, 0) + 1)
            try:
                thread = ThumbnailLogoProbeThread(job, row, window)
                thread.result.connect(self.on_thumbnail_logo_probe_result)
                thread.failed.connect(self.on_thumbnail_logo_probe_failed)
                thread.finished.connect(self._on_thumbnail_logo_probe_finished)
            except Exception as ex:  # noqa: BLE001
                LOGO_LOG.info(
                    "thumbnail logo probe unavailable: job=%s row=%d error=%s",
                    self._job_label(job), row + 1,
                    f"{type(ex).__name__}: {ex}")
                continue
            self._thumb_probe_thread = thread
            self._thumb_probe_job = job
            if job is self.current_job:
                self.set_status(
                    f"{job.episode_label(row)} のサムネイル周辺を"
                    "追加調査しています…", "追加調査", "idle")
            thread.start()
            return True
        return False

    def _abort_thumbnail_probes(self, wait=0.0):
        """実行中・待機中の追加調査を中断する（重い処理を優先する）。"""
        self._thumb_probe_queue.clear()
        thread = self._thumb_probe_thread
        # 結果の反映先を外し、終了後の通知を現在の処理へ混ぜない。
        self._thumb_probe_job = None
        if thread is not None and thread.isRunning():
            thread.requestInterruption()
            if wait > 0.0:
                thread.wait(int(wait * 1000.0))

    def on_thumbnail_logo_probe_result(self, row, segments):
        """追加調査の結果を診断へ反映し、整合する場合だけ候補へ加える。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        job = self._thumb_probe_job
        if job is None or not job.src:
            return
        key = (int(row), self.C_S)
        infos = []
        for seg in segments or ():
            peak = getattr(seg, "peak", None)
            infos.append({
                "row": int(row), "col": self.C_S,
                "start": float(getattr(seg, "start", 0.0)),
                "end": float(getattr(seg, "end", 0.0)),
                "similarity": float(getattr(seg, "similarity", 0.0)),
                "confidence": float(getattr(seg, "confidence", 0.0)),
                "frames": int(getattr(seg, "frames", 0)),
                "peak_time": (float(getattr(peak, "time", 0.0))
                              if peak is not None else None),
                "scale": (float(getattr(peak, "scale", 0.0))
                          if peak is not None else None),
                "zscore": (float(getattr(peak, "zscore", 0.0))
                           if peak is not None else None),
                "probe": True,
            })
        job.thumbnail_probe_results[key] = infos
        job.thumbnail_probe_done.add(key)
        applied = 0
        if infos and not boundary_is_locked(job, row, self.C_S):
            t = job.vals.get(key)
            consistent = []
            if t is not None:
                for seg in segments or ():
                    conf = float(getattr(seg, "confidence", 0.0))
                    if conf < LOGO_MIN_CONFIDENCE:
                        continue
                    lead = float(t) - float(getattr(seg, "end", 0.0))
                    # 開始境界と矛盾しないロゴだけを候補へ渡す。矛盾する
                    # 場合は再確認として報告し、境界は変更しない。
                    if 0.0 <= lead <= 10.0:
                        consistent.append(seg)
            if consistent:
                applied = apply_logo_scan(job, {key: consistent})
        LOGO_LOG.info(
            "thumbnail logo probe: job=%s row=%d window=%.1f-%.1f "
            "segments=%d applied=%d elapsed=%.2fs",
            self._job_label(job), row + 1, float(thread.window[0]),
            float(thread.window[1]), len(infos), applied,
            float(getattr(thread, "elapsed", 0.0)))
        self._update_thumbnail_checks(job)
        if job is not self.current_job:
            return
        check = (getattr(job, "thumbnail_checks", None) or {}).get(key) or {}
        state = str(check.get("state", ""))
        if state == "shift":
            self.set_status(
                f"{job.episode_label(row)} の周辺でロゴを検出しましたが、"
                "開始境界と一致しません（境界は変更していません）",
                "要確認", "alert")
        elif applied:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺でロゴを検出し、"
                "境界候補に追加しました（境界位置は変更していません）",
                "", "ok")
        elif infos:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺でロゴを検出しましたが、"
                "境界との関係を確認できません（境界は変更していません）",
                "要確認", "idle")
        else:
            self.set_status(
                f"{job.episode_label(row)} のサムネイル周辺を追加調査しましたが、"
                "ロゴは見つかりませんでした", "", "idle")

    def on_thumbnail_logo_probe_failed(self, row, message):
        """追加調査の失敗を記録する（境界位置は変更しない）。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        job = self._thumb_probe_job
        if job is not None:
            key = (int(row), self.C_S)
            job.thumbnail_probe_done.add(key)
            LOGO_LOG.info(
                "thumbnail logo probe failed: job=%s row=%d error=%s",
                self._job_label(job), row + 1, message)
            self._update_thumbnail_checks(job)
            if job is self.current_job:
                self.set_status(
                    f"{job.episode_label(row)} のサムネイル周辺の追加調査に"
                    f"失敗しました: {message}", "", "alert")

    def _on_thumbnail_logo_probe_finished(self):
        """追加調査スレッドの後片付けと、次の調査の開始。"""
        thread = self.sender()
        if thread is not None and thread is not self._thumb_probe_thread:
            return
        thread = thread or self._thumb_probe_thread
        if thread is None:
            return
        self._thumb_probe_thread = None
        self._thumb_probe_job = None
        thread.deleteLater()
        if self._is_shutting_down:
            self._thumb_probe_queue.clear()
            return
        if not self._start_next_thumbnail_probe():
            # 追加調査が終わったら、新しい判定結果で次の対象を探す。
            self._maybe_schedule_thumbnail_probes(self.current_job)

    def _update_sel_info(self):
        r = self.selected_row
        job = self.current_job
        if not job.src or r < 0 or (r, self.C_S) not in job.vals:
            self.tl_ep.setText("")
            self.tl_start.setText("")
            self.tl_end.setText("")
            self.tl_len.setText("")
            return
        s, e = job.vals[(r, self.C_S)], job.vals[(r, self.C_E)]
        self.tl_ep.setText(job.episode_label(r))
        self.tl_start.setText(fmt(s))
        self.tl_end.setText(fmt(e))
        self.tl_len.setText(fmt(e - s)[:8])

    def update_row_visuals(self):
        rsel = self.selected_row
        for r in range(self.table.rowCount()):
            selected = r == rsel
            if r < len(getattr(self, "check_cells", [])):
                c1 = self.check_cells[r]
                c1.setProperty("selected", selected)
                repolish(c1)
                c2 = self.long_cells[r]
                c2.setProperty("selected", selected)
                repolish(c2)
            ep = self.table.item(r, self.C_EP)
            if ep:
                ep.setForeground(QBrush(qcol("amber" if selected else "mute")))
            nm = self.table.item(r, self.C_NAME)
            if nm:
                nm.setForeground(QBrush(qcol("bone" if selected else "dim")))
        if hasattr(self, "thumbs"):
            self.thumbs.set_selected(self.selected_row)

    def on_selection_changed(self):
        r = self.table.currentRow()
        if r < 0:
            return
        self.selected_row = r
        self.update_row_visuals()
        self.strip.set_selected(r)
        self._update_sel_info()

    def select_row(self, r):
        if r < 0 or r >= self.table.rowCount():
            return
        self.table.setCurrentCell(r, self.C_NAME)
        self.table.selectRow(r)
        self.table.scrollToItem(self.table.item(r, self.C_NAME),
                                QAbstractItemView.PositionAtCenter)
        self.selected_row = r
        self.update_row_visuals()
        self.strip.set_selected(r)
        self._update_sel_info()

    def sync_counts(self):
        n = sum(1 for x in self.current_job.checked if x)
        total = self.table.rowCount()
        self.cue_count.setText(f"{total}話中 {n}話を選択")
        self.header.set_state(n == total and total > 0, 0 < n < total)
        if self.running and self._op_targets_current():
            self.split_btn.setText("中止")
            self.split_btn.setEnabled(True)
            return
        self.split_btn.setText(f"選択した{n}話を分割" if n else "話を選んでください")
        self.split_btn.setEnabled(n > 0 and not (self.running or self.snapping))

    def set_checked(self, row, on):
        if not (0 <= row < len(self.current_job.checked)):
            return
        was_done = self.completed_count > 0
        self.invalidate_result()
        self.current_job.checked[row] = bool(on)
        self.sync_counts()
        self.refresh_strip()
        self.select_row(row)
        self.update_chip()
        if was_done:
            self.set_status("話の選択を変更しました。もう一度分割してください。", "", "idle")

    def set_all_checked(self, on):
        if self.table.rowCount() == 0:
            return
        was_done = self.completed_count > 0
        self.invalidate_result()
        self.current_job.checked = [bool(on)] * self.table.rowCount()
        for r in range(self.table.rowCount()):
            cell = self.check_cells[r]
            cb = cell.findChild(AmberCheck)
            if cb:
                cb.blockSignals(True)
                cb.setChecked(bool(on))
                cb.blockSignals(False)
        self.sync_counts()
        self.refresh_strip()
        self.update_chip()
        if was_done:
            self.set_status("話の選択を変更しました。もう一度分割してください。", "", "idle")

    def set_time(self, r, c, t, force=False):
        # 固定された境界は、明示的な解除なしには動かさない。
        if not force and boundary_is_locked(self.current_job, r, c):
            return False
        # 前後の境界を越える位置には置けない。
        lo, hi = self._boundary_limits(r, c)
        t = min(max(float(t), lo), hi)
        self.current_job.vals[(r, c)] = t
        self._enforce_job_boundary_order(self.current_job)
        t = self.current_job.vals[(r, c)]
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        it = self.table.item(r, c)
        if it:
            self.table.blockSignals(True)
            it.setText(fmt(t))
            self.table.blockSignals(False)
        self.update_len(r)
        if hasattr(self, "strip") and hasattr(self, "tl_ep"):
            self.refresh_strip()
            self._update_sel_info()
        return True

    def update_len(self, r):
        try:
            d = max(self.current_job.vals[(r, self.C_E)] - self.current_job.vals[(r, self.C_S)], 0)
        except KeyError:
            return
        it = self.table.item(r, self.C_LEN)
        if it:
            self.table.blockSignals(True)
            it.setText(fmt(d)[:8])
            self.table.blockSignals(False)

    def shift_after(self, r, delta):
        """指定行より後を delta 秒ずらす（固定・除外境界は動かさない）。

        固定された境界と自動検出の対象外にした境界は動かさず、その間にある
        境界だけを範囲内でずらす。
        各境界は独立した値として更新する。前話の終了と次話の開始が同じ
        時刻でも、それぞれ別の境界として同じ delta だけ動かす。
        """
        job = self.current_job
        n = self.table.rowCount()
        keys = [(j, c) for j in range(r + 1, n)
                for c in (self.C_S, self.C_E) if (j, c) in job.vals]
        if not keys:
            return
        moving = {key for key in keys
                  if not boundary_is_locked(job, *key)
                  and not boundary_is_excluded(job, *key)}
        # 動かさない境界（固定・対象外）をアンカーにする。移動する境界は
        # すべて同じ delta だけ動くため、アンカー間へ収めれば順序を保った
        # まま、固定境界を越えずに反映できる。
        anchors = [job.vals.get((r, self.C_E), 0.0)]
        anchors.extend(job.vals[key] for key in keys if key not in moving)
        anchors.append(job.D)
        anchors.sort()
        changed = False
        self.table.blockSignals(True)
        try:
            for key in keys:
                if key not in moving:
                    continue
                old = job.vals[key]
                lo = max((a for a in anchors if a <= old), default=0.0)
                hi = min((a for a in anchors if a >= old), default=job.D)
                target = min(max(old + delta, lo), hi)
                if job.vals.get(key) == target:
                    continue
                job.vals[key] = target
                changed = True
                it = self.table.item(*key)
                if it is not None:
                    it.setText(fmt(target))
        finally:
            self.table.blockSignals(False)
        # アンカー間の詰め方でも順序が崩れる既存状態に備え、最後に
        # 全境界の順序を保証する（固定・除外は動かさない）。
        repaired = self._enforce_job_boundary_order(job)
        if not changed and not repaired:
            return
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        for j in range(r + 1, n):
            self.update_len(j)

    def on_item_changed(self, item):
        r, c = item.row(), item.column()
        if c not in (self.C_S, self.C_E):
            return
        if boundary_is_locked(self.current_job, r, c):
            # 固定中の境界は表からも編集できない。表示を元の値へ戻す。
            old_locked = self.current_job.vals.get((r, c), 0.0)
            self.table.blockSignals(True)
            item.setText(fmt(old_locked))
            self.table.blockSignals(False)
            self.set_status(
                f"{self.current_job.episode_label(r)} の"
                f"{'開始' if c == self.C_S else '終了'}位置は固定されています",
                "固定中", "idle")
            return
        old = self.current_job.vals.get((r, c))
        try:
            new = parse(item.text())
        except ValueError:
            self.table.blockSignals(True)
            item.setText(fmt(old if old is not None else 0.0))
            self.table.blockSignals(False)
            self.set_status("時刻の形式が正しくありません（例: 00:12:34.000）", "", "alert")
            return
        typed = min(max(new, 0.0), self.current_job.D)
        # 前話の終了・次話の開始・自分の話の反対側の境界を越える時刻は
        # 受け付けず、越えられない位置まで詰める。相手側は動かさない。
        lo, hi = self._boundary_limits(r, c)
        new = min(max(typed, lo), hi)
        clamped = abs(new - typed) > 0.0005
        if old is not None and abs(new - old) <= 0.0005:
            # 表示の正規化だけ（フラグ・色変更など）の通知は編集扱いしない。
            self.table.blockSignals(True)
            item.setText(fmt(new))
            self.table.blockSignals(False)
            if clamped:
                self.set_status(
                    "前後の境界を越えられないため、"
                    f"{fmt(new)} までしか動かせません", "", "alert")
            return
        self.current_job.vals[(r, c)] = new
        # 手動修正として記録し、以降の自動補正で根拠なく上書きしない。
        self.current_job.manual.add((r, c))
        self._enforce_job_boundary_order(self.current_job)
        new = self.current_job.vals[(r, c)]
        self.current_job.expected.clear()
        # 境界が変わったので、前回の異常判定レポートは古くなる。
        self.current_job.anomaly_report = None
        self._invalidate_reverify_plan(self.current_job)
        self.table.blockSignals(True)
        try:
            item.setText(fmt(new))
        finally:
            self.table.blockSignals(False)
        self.update_len(r)
        self.refresh_strip()
        self._update_sel_info()
        if old is not None and abs(new - old) > 0.0005:
            prev = self.pending[1] if self.pending and self.pending[0] == r else 0.0
            self.pending = (r, prev + new - old)
            self.show_pending()
            self.snapped = False
            self.invalidate_result()
            self.update_chip()
            job = self.current_job
            note = ("（前後の境界を越えられないため詰めました）"
                    if clamped else "")
            self.set_status(
                f"時刻を変更しました{note}。確認して、以降の話に反映できます。",
                job.episode_label(r), "idle")

    # ---------- boundary drag / lock ----------
    def _boundary_limits(self, row, col):
        """ドラッグ・時刻編集で動かせる範囲 (下限, 上限) を返す。

        開始は前話の終了から自話の終了まで、終了は自話の開始から
        次話の開始まで。隣接話と時刻が同じでも越えられない。
        既に順序に反した状態で範囲が空になる場合だけ、直せる向きへ
        動かせるよう下限と上限の間を許す（確定時に全体を直す）。
        """
        job = self.current_job
        lo, hi = 0.0, job.D
        if col == self.C_S:
            if row > 0:
                lo = max(lo, job.vals.get((row - 1, self.C_E), 0.0))
            hi = min(hi, job.vals.get((row, self.C_E), job.D))
        else:
            lo = max(lo, job.vals.get((row, self.C_S), 0.0))
            if row + 1 < job.N:
                hi = min(hi, job.vals.get((row + 1, self.C_S), job.D))
        return min(lo, hi), max(lo, hi)

    def on_boundary_moved(self, row, col, t, snap_label=""):
        """FilmStripのドラッグ確定をJob・CueTable・FilmStripへ反映する。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N):
            return
        # 別Jobの処理中は表示中Jobを編集できる。表示中Job自身の処理中と
        # 一括片付け中だけを拒否する。
        if self._op_targets_current() or self._cleanup_running:
            return
        if job.cleanup_state == "done":
            return
        if boundary_is_locked(job, row, col):
            # 固定されているのはこの境界だけ。隣接する同位置の境界が
            # 固定されていても、こちらは動かせる。
            self.set_status("固定中の境界は移動できません", "固定中", "idle")
            return
        lo, hi = self._boundary_limits(row, col)
        t = min(max(float(t), lo), hi)
        # 変更するのはドラッグした境界だけ。同位置の隣接境界は動かさない。
        job.vals[(row, col)] = t
        # 手動で確定した境界として記録し、自動補正で根拠なく
        # 上書きされないようにする。
        job.manual.add((row, col))
        self._enforce_job_boundary_order(job)
        t = job.vals[(row, col)]
        self.table.blockSignals(True)
        try:
            it = self.table.item(row, col)
            if it is not None:
                it.setText(fmt(t))
        finally:
            self.table.blockSignals(False)
        self.update_len(row)
        # 手動の変更後は、長尺変更時の予測位置を使わない。
        job.expected.clear()
        self._invalidate_reverify_plan(job)
        self.hide_pending()
        self.snapped = False
        self.invalidate_result()
        self.refresh_strip()
        self._update_sel_info()
        self.update_chip()
        part = "開始" if col == self.C_S else "終了"
        snap_text = f"（吸着: {snap_label}）" if snap_label else ""
        self.set_status(
            f"{job.episode_label(row)} の{part}位置を {fmt(t)} に変更しました"
            f"{snap_text}", "手動", "ok")

    def align_episode_ends(self):
        """終了位置を「開始＋本編の長さ−2秒」に一括で揃える。

        開始位置はAT-Xロゴでほぼ確定する一方、終了位置はCMや次話開始との
        位置関係で大きく外れることがある。通常話の本編長が一定なら、
        終了位置は開始位置から決まる。特別MVなどで実際に長い話も
        短くなってしまうため、適用前に変更一覧を確認する。
        固定・除外した終了位置は変更しない。長尺話は2倍の長さにする。
        """
        job = self.current_job
        if not job.src:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は終了位置を変更できません", "処理中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは変更できません", "", "idle")
            return
        base_duration = max(60.0, self.length.value() * 60.0 - 2.0)
        changes = []
        skipped = 0
        capped = 0
        for row in range(job.N):
            start_key = (row, self.C_S)
            end_key = (row, self.C_E)
            if start_key not in job.vals or end_key not in job.vals:
                continue
            if (boundary_is_locked(job, row, self.C_E)
                    or boundary_is_excluded(job, row, self.C_E)):
                skipped += 1
                continue
            duration = base_duration * (2.0 if job.long[row] else 1.0)
            if job.long[row]:
                duration += 2.0
            start = float(job.vals[start_key])
            current = float(job.vals[end_key])
            # 次話の開始を越えて終了を置くことはできない。開始が
            # 次話開始より後にある既存の矛盾は、ここでは触らない。
            cap = float(job.D)
            if row + 1 < job.N and (row + 1, self.C_S) in job.vals:
                cap = min(cap, float(job.vals[(row + 1, self.C_S)]))
            if cap < start:
                skipped += 1
                continue
            raw_target = start + duration
            target = min(cap, raw_target)
            if abs(target - current) < 0.05:
                continue
            if target < raw_target - 0.05:
                capped += 1
            changes.append((row, current, target))
        if not changes:
            self.set_status(
                "終了位置はすでに揃っています"
                + (f"（対象外 {skipped}件）" if skipped else ""),
                "", "idle")
            return
        lines = []
        for row, current, target in changes:
            start = float(job.vals[(row, self.C_S)])
            lines.append(
                f"{job.episode_label(row)}: "
                f"{fmt(current - start)[:8]} → {fmt(target - start)[:8]}"
                f"（{target - current:+.1f}秒）")
        body = (
            f"{len(changes)}話の終了位置を、開始＋{fmt(base_duration)[:8]}"
            "（長尺話はその2倍）に揃えます。"
            "特別MVなどで実際に長い話も短くなります。")
        if skipped:
            body += f"対象外の{skipped}件（固定・除外など）は変更しません。"
        if capped:
            body += (f"{capped}件は次話の開始を越えられないため、"
                     "そこまでで止めます。")
        if not self.confirm("終了位置を揃えますか？", body,
                            "\n".join(lines), confirm="揃える"):
            return
        self.table.blockSignals(True)
        try:
            for row, _current, target in changes:
                job.vals[(row, self.C_E)] = target
                # 手動確定として記録し、自動補正で根拠なく戻されないようにする。
                job.manual.add((row, self.C_E))
                item = self.table.item(row, self.C_E)
                if item is not None:
                    item.setText(fmt(target))
        finally:
            self.table.blockSignals(False)
        for row, _current, _target in changes:
            self.update_len(row)
        repaired = self._enforce_job_boundary_order(job)
        job.expected.clear()
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        self.hide_pending()
        self.invalidate_result()
        self.refresh_strip()
        self._update_sel_info()
        self.update_chip()
        self._update_lock()
        self.set_status(
            f"{len(changes)}話の終了位置を揃えました"
            + (f"（対象外 {skipped}件は変更なし）" if skipped else "")
            + (f"（順序の調整 {len(repaired)}件）" if repaired else ""),
            "手動", "ok")

    def _remember_logo_confirmed_starts(self, job, results):
        """強いロゴが対応付いた開始境界を、固定候補としてJobへ残す。

        ロゴ検出直後はまだ開始位置が予測値のことがあるため、ここでは
        固定しない。Snapperが黒フレーム等で開始位置を確定した後、
        _lock_logo_confirmed_starts が固定する。すでに補正済みのJobで
        手動ロゴ検出した場合は、呼び出し側ですぐ固定できる。
        """
        confirmed = {}
        for key, segs in (results or {}).items():
            try:
                row, col = int(key[0]), int(key[1])
            except (TypeError, ValueError, IndexError):
                continue
            if row <= 0 or col != self.C_S:
                continue
            current = float(job.vals.get((row, col), 0.0) or 0.0)
            candidates = []
            for seg in segs or ():
                conf = float(getattr(seg, "confidence", 0.0) or 0.0)
                if conf < LOGO_MIN_CONFIDENCE:
                    continue
                logo_end = float(getattr(seg, "end", 0.0) or 0.0)
                candidates.append((conf, -abs((current - logo_end) - 2.0),
                                   logo_end))
            if not candidates:
                continue
            conf, _score, logo_end = max(candidates)
            confirmed[(row, col)] = {
                "logo_end": logo_end,
                "confidence": conf,
            }
        job.logo_confirmed_starts = confirmed
        return confirmed

    def _lock_logo_confirmed_starts(self, job, eligible_keys=None):
        """ロゴで裏付けられた開始境界を固定する。

        最終開始位置がロゴ終了の-2〜8秒後にある場合だけ固定する。
        手動・除外した開始位置は、ユーザーの指定を優先して固定しない。
        eligible_keys を渡すと、その境界だけを対象にする（Snapperが
        実際に確定した開始位置だけを固定するため）。
        """
        confirmed = getattr(job, "logo_confirmed_starts", None) or {}
        newly_locked = []
        for key, info in confirmed.items():
            if eligible_keys is not None and key not in eligible_keys:
                continue
            row, col = key
            if col != self.C_S or key not in job.vals:
                continue
            if boundary_is_locked(job, row, col):
                continue
            if boundary_is_excluded(job, row, col):
                continue
            if key in (getattr(job, "manual", None) or ()):
                continue
            lead = float(job.vals[key]) - float(info.get("logo_end", 0.0))
            if not (-2.0 <= lead <= 8.0):
                continue
            job.locked.add(key)
            newly_locked.append(key)
        if newly_locked:
            LOGO_LOG.info(
                "logo confirmed starts locked: job=%s count=%d rows=%s",
                self._job_label(job), len(newly_locked),
                [row + 1 for row, _col in newly_locked])
            if job is self.current_job:
                for row, col in newly_locked:
                    self._refresh_boundary_item(row, col)
                self.strip.set_boundary_state(
                    job.locked, job.snap_candidates, job.excluded)
        return newly_locked

    def _refresh_boundary_item(self, row, col):
        """固定・除外状態に合わせてCueTableセルの編集可否と説明を更新する。"""
        it = self.table.item(row, col)
        if it is None:
            return
        # setFlags/setToolTip は itemChanged を発火するため、時刻編集として
        # 扱われないよう更新中はシグナルを止める。
        self.table.blockSignals(True)
        try:
            if boundary_is_locked(self.current_job, row, col):
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                it.setToolTip("固定中の境界です（タイムラインで右クリックして解除）")
            else:
                it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable
                            | Qt.ItemIsEditable)
                if boundary_is_excluded(self.current_job, row, col):
                    it.setToolTip(
                        "自動検出の対象外です（手動編集はできます / "
                        "タイムラインで右クリックして解除）")
                else:
                    it.setToolTip("ダブルクリックで時刻を修正 / ▶ でプレビュー")
        finally:
            self.table.blockSignals(False)

    def toggle_boundary_lock(self, row, col):
        """境界の固定/解除を切り替える（Job単位で保持される）。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N) or (row, col) not in job.vals:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は境界の固定を変更できません", "固定中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは固定を変更できません", "固定中", "idle")
            return
        part = "開始" if col == self.C_S else "終了"
        label = f"{job.episode_label(row)} の{part}位置"
        # 固定/解除はこの境界だけに適用する。隣接する話の開始・終了と
        # 時刻が同じでも、相手の固定状態は変更しない。
        if (row, col) in job.locked:
            job.locked.discard((row, col))
            # 固定を解除した境界は、ユーザーが明示的に保護を外したものと
            # みなし、手動保護も解除して自動補正の対象へ戻す。
            job.manual.discard((row, col))
            # ロゴ確定による自動固定も解除し、次の補正で勝手に戻さない。
            confirmed = getattr(job, "logo_confirmed_starts", None)
            if isinstance(confirmed, dict):
                confirmed.pop((row, col), None)
            self._refresh_boundary_item(row, col)
            self.set_status(
                f"{label}の固定を解除しました。再び編集・自動補正できます。",
                "", "ok")
        else:
            job.locked.add((row, col))
            self._refresh_boundary_item(row, col)
            self.set_status(
                f"{label}を固定しました。ドラッグ・自動補正・長尺変更でも"
                "移動しません。", "固定", "ok")
        # 固定状態が変わると、適用前プランの保護判定も変わる。
        self._invalidate_reverify_plan(job)
        self.refresh_strip()

    def toggle_boundary_exclusion(self, row, col):
        """境界を自動検出の対象から除外/復帰させる（Job単位で保持）。"""
        job = self.current_job
        if not job.src or col not in (self.C_S, self.C_E):
            return
        if not (0 <= row < job.N) or (row, col) not in job.vals:
            return
        if self._op_targets_current() or self._cleanup_running:
            self.set_status("処理中は境界の除外を変更できません", "処理中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status(
                "片付け済みのジョブは除外を変更できません", "処理中", "idle")
            return
        part = "開始" if col == self.C_S else "終了"
        label = f"{job.episode_label(row)} の{part}位置"
        if (row, col) in job.excluded:
            job.excluded.discard((row, col))
            self.set_status(
                f"{label}の自動検出の除外を解除しました。"
                "次回の自動補正・再検証の対象に戻ります。", "", "ok")
        else:
            job.excluded.add((row, col))
            self.set_status(
                f"{label}を自動検出の対象外にしました。"
                "自動補正・再検証・長尺変更の再計算では動かしません"
                "（手動編集はできます）。", "除外", "ok")
        self._refresh_boundary_item(row, col)
        self._invalidate_reverify_plan(job)
        self.refresh_strip()

    # ---------- scan range ----------
    @staticmethod
    def _fmt_range_edit(t):
        """範囲入力欄に表示する時刻（秒精度）。"""
        return fmt(float(t))[:8]

    def _range_target_keys(self, job, rng):
        """指定範囲内にある既存境界のキーを返す。"""
        if rng is None:
            return []
        lo, hi = rng
        return [(r, c) for r in range(job.N)
                for c in (self.C_S, self.C_E)
                if (r, c) in job.vals
                and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6]

    def _update_range_visuals(self):
        """検出範囲の表示（タイムライン・ボタン・注記）を更新する。"""
        job = self.current_job
        rng = getattr(job, "scan_range", None)
        active = rng is not None
        if hasattr(self, "strip"):
            self.strip.set_scan_range(rng)
        self.range_note.setVisible(active)
        if active:
            lo, hi = rng
            self.range_note.setText(
                f"対象: {self._fmt_range_edit(lo)}–{self._fmt_range_edit(hi)}"
                "（範囲外・固定・除外の境界は変更しません）")
            self.snap_btn.setText("指定範囲を自動で補正")
            self.snap_btn.setToolTip(
                f"検出範囲 {self._fmt_range_edit(lo)}–"
                f"{self._fmt_range_edit(hi)} の既存境界だけを補正します"
                "（Ctrl+R）。範囲外の境界は変更しません。")
        else:
            self.snap_btn.setText("境界を自動で補正")
            self.snap_btn.setToolTip(
                "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
                "探します（Ctrl+R）")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
            "自動的に検出します"
            + ("（指定範囲内の境界のみ）" if active else ""))

    def _sync_range_ui(self, job=None):
        """Jobの検出範囲を入力欄・タイムラインへ復元する（シグナル停止）。"""
        job = job or self.current_job
        rng = getattr(job, "scan_range", None)
        self.range_check.blockSignals(True)
        try:
            self.range_check.setChecked(rng is not None)
        finally:
            self.range_check.blockSignals(False)
        self.range_start_edit.blockSignals(True)
        self.range_end_edit.blockSignals(True)
        try:
            if rng is not None:
                self.range_start_edit.setText(self._fmt_range_edit(rng[0]))
                self.range_end_edit.setText(self._fmt_range_edit(rng[1]))
            else:
                self.range_start_edit.clear()
                self.range_end_edit.clear()
        finally:
            self.range_start_edit.blockSignals(False)
            self.range_end_edit.blockSignals(False)
        self._update_range_visuals()

    def _fill_range_defaults(self, job):
        """範囲指定をオンにしたとき、空の入力欄を選択中の話で埋める。"""
        if self.range_start_edit.text().strip() and \
                self.range_end_edit.text().strip():
            return
        r = self.selected_row
        s = job.vals.get((r, self.C_S))
        e = job.vals.get((r, self.C_E))
        if s is None or e is None:
            return
        if not self.range_start_edit.text().strip():
            self.range_start_edit.setText(self._fmt_range_edit(s))
        if not self.range_end_edit.text().strip():
            self.range_end_edit.setText(self._fmt_range_edit(e))

    def _apply_range_from_edits(self, *, show_errors=True):
        """入力欄の範囲をJobへ反映する。成功したらTrueを返す。"""
        job = self.current_job
        if not job.src:
            return False
        if not self.range_check.isChecked():
            job.scan_range = None
            self._update_range_visuals()
            return True
        try:
            lo = parse(self.range_start_edit.text())
            hi = parse(self.range_end_edit.text())
        except (TypeError, ValueError):
            if show_errors:
                self.set_status(
                    "検出範囲の時刻を正しく入力してください（例: 30:00）",
                    "", "alert")
            return False
        if not (math.isfinite(lo) and math.isfinite(hi)):
            if show_errors:
                self.set_status("検出範囲の時刻が正しくありません", "", "alert")
            return False
        limit = max(float(job.D), 0.0)
        lo = min(max(lo, 0.0), limit)
        hi = min(max(hi, 0.0), limit)
        if hi - lo < 1.0:
            if show_errors:
                self.set_status(
                    "検出範囲は「開始 < 終了」になるように指定してください",
                    "", "alert")
            return False
        job.scan_range = (lo, hi)
        # 動画長で切り詰めた場合は、入力欄も実際の対象範囲に合わせる。
        self.range_start_edit.setText(self._fmt_range_edit(lo))
        self.range_end_edit.setText(self._fmt_range_edit(hi))
        self._update_range_visuals()
        if show_errors:
            count = len([k for k in self._range_target_keys(
                job, job.scan_range) if k not in job.excluded])
            if count:
                self.set_status(
                    f"検出範囲を {self._fmt_range_edit(lo)}–"
                    f"{self._fmt_range_edit(hi)} に設定しました"
                    f"（検出対象の境界 {count} 箇所）。"
                    "範囲外の境界は変更しません。", "", "ok")
            else:
                self.set_status(
                    "指定範囲内に検出対象の境界がありません。"
                    "範囲を広げるか解除してください。", "", "idle")
        return True

    def _on_range_toggled(self, on):
        """検出範囲チェックの切替。"""
        job = self.current_job
        if not job.src:
            self.range_check.blockSignals(True)
            self.range_check.setChecked(False)
            self.range_check.blockSignals(False)
            return
        if on:
            self._fill_range_defaults(job)
            if not self._apply_range_from_edits(show_errors=True):
                # 入力が不正なままオンにしない（全体スキャンと混同しない）。
                self.range_check.blockSignals(True)
                self.range_check.setChecked(False)
                self.range_check.blockSignals(False)
                job.scan_range = None
                self._update_range_visuals()
        else:
            job.scan_range = None
            self._update_range_visuals()
            self.set_status(
                "検出範囲を解除しました。全体を対象に補正できます。", "", "ok")
        self._update_lock()

    def _on_range_edited(self):
        """範囲入力欄の編集確定。オンのときだけJobへ反映する。"""
        if self.range_check.isChecked():
            self._apply_range_from_edits(show_errors=True)
            self._update_lock()

    def _on_strip_range_selected(self, lo, hi):
        """タイムラインのルーラーで選択した範囲を検出範囲として設定する。"""
        job = self.current_job
        if not job.src:
            return
        limit = max(float(job.D), 0.0)
        lo = min(max(float(lo), 0.0), limit)
        hi = min(max(float(hi), 0.0), limit)
        if hi - lo < 1.0:
            return
        job.scan_range = (lo, hi)
        self.range_check.blockSignals(True)
        self.range_check.setChecked(True)
        self.range_check.blockSignals(False)
        self.range_start_edit.setText(self._fmt_range_edit(lo))
        self.range_end_edit.setText(self._fmt_range_edit(hi))
        self._update_range_visuals()
        count = len([k for k in self._range_target_keys(
            job, job.scan_range) if k not in job.excluded])
        self.set_status(
            f"検出範囲を {self._fmt_range_edit(lo)}–"
            f"{self._fmt_range_edit(hi)} に設定しました"
            + (f"（検出対象の境界 {count} 箇所）" if count else
               "（範囲内に検出対象の境界がありません）")
            + "。範囲外の境界は変更しません。", "", "ok")
        self._update_lock()

    def clear_scan_range(self):
        """検出範囲を解除し、従来どおり全体を対象に戻す。"""
        job = self.current_job
        if not job.src:
            return
        had = job.scan_range is not None
        job.scan_range = None
        self.range_check.blockSignals(True)
        self.range_check.setChecked(False)
        self.range_check.blockSignals(False)
        self._update_range_visuals()
        self._update_lock()
        if had:
            self.set_status(
                "検出範囲の指定を解除しました。全体を対象に補正できます。",
                "", "ok")

    def on_boundary_drag_refused(self, row, col):
        """固定中の境界をドラッグしようとしたときの案内。"""
        job = self.current_job
        part = "開始" if col == self.C_S else "終了"
        self.set_status(
            f"{job.episode_label(row)} の{part}位置は固定されています。"
            "右クリックで固定を解除できます。", "固定中", "idle")

    def hide_pending(self):
        self.pending = None
        self.pending_bar.hide()
        self.pending_gap.setFixedHeight(0)

    def show_pending(self):
        if not self.pending:
            self.pending_bar.hide()
            self.pending_gap.setFixedHeight(0)
            return
        r, d = self.pending
        job = self.current_job
        self.pending_text.setText(f"{job.episode_label(r)} の変更（{d:+.1f}秒）")
        self.pending_bar.show()
        self.pending_gap.setFixedHeight(8)

    def apply_pending(self):
        if not self.pending:
            return
        r, d = self.pending
        self.invalidate_result()
        self.snapped = False
        # 手動の移動を以降へ反映したため、長尺変更時の予測位置は破棄する。
        self.current_job.expected.clear()
        self.shift_after(r, d)
        self.refresh_strip()
        self._update_sel_info()
        self.hide_pending()
        job = self.current_job
        self.set_status(f"{job.episode_label(r)} の変更（{d:+.1f}秒）を、以降の話に反映しました。",
                        "", "idle")

    def _apply_recalculated_cuts(self, job, new_cuts):
        """再計算した境界をJob内部のデータと画面へ反映する。

        Job.vals を先に更新し、CueTable は選択中の行に限らず全行を
        順に更新する。FilmStrip は最後に一度だけ現在の vals から作り直す。
        表示中のJob以外には書き込まない（呼び出し元は current_job のみ）。
        """
        for i, (s, e) in enumerate(new_cuts):
            job.set_value(i, self.C_S, s)
            job.set_value(i, self.C_E, e)
        # recalc_cuts 側でも保証しているが、反映側でも順序を守る。
        self._enforce_job_boundary_order(job, sync_ui=False)
        on_screen = job is self.current_job
        if on_screen:
            self.table.blockSignals(True)
            try:
                for i in range(len(new_cuts)):
                    for c in (self.C_S, self.C_E):
                        it = self.table.item(i, c)
                        if it is not None:
                            it.setText(fmt(job.vals[(i, c)]))
            finally:
                self.table.blockSignals(False)
        if not on_screen:
            return
        for i in range(len(new_cuts)):
            self.update_len(i)
        self.refresh_strip()
        self._update_sel_info()

    def set_long(self, r, flag):
        """長尺のON/OFFを、変更した話から最終話まで連鎖的に再計算する。

        変更した話の長さを本編の長さ e だけ増減し、以降の話は「前の話と
        の間隔」と「各話自身の長さ」を保ったまま順に並べ直す。元動画の
        総時間 D を超える分は切り詰める。境界補正で得た実際の値や手動修
        正は、変更した話の開始位置と後続話の長さ・間隔として引き継ぐ。
        """
        job = self.current_job
        if not job.src:
            return
        if not (0 <= r < len(job.long)) or job.long[r] == flag:
            return
        job.long[r] = flag
        # 長尺フラグの出所を記録する（自動判定とユーザー設定の区別）。
        job.long_user.add(r)
        # 境界を並べ直したため、前回の異常判定レポートは古くなる。
        job.anomaly_report = None
        self._invalidate_reverify_plan(job)
        # プログラムから set_long を呼んだ場合も、表示中のチェック状態を合わせる。
        cells = getattr(self, "long_cells", [])
        if 0 <= r < len(cells):
            cb = cells[r].findChild(AmberCheck)
            if cb is not None and cb.isChecked() != flag:
                cb.blockSignals(True)
                cb.setChecked(flag)
                cb.blockSignals(False)
        self.invalidate_result()
        e = self.length.value() * 60
        p = self.period.value() * 60
        delta = e if flag else -e
        cuts = [(job.get_value(i, self.C_S), job.get_value(i, self.C_E))
                for i in range(job.N)]
        locked = {(i, c) for i in range(job.N)
                  for c in (self.C_S, self.C_E)
                  if boundary_is_locked(job, i, c)
                  or boundary_is_excluded(job, i, c)}
        new_cuts = recalc_cuts(cuts, job.D, r, delta, locked=locked,
                               manual=set(job.manual))
        self._apply_recalculated_cuts(job, new_cuts)
        applied = new_cuts[r][1] - cuts[r][1] if r < len(new_cuts) else 0.0
        # 検出の予測位置は、現在値を連鎖加算せず、設定値から独立に計算する。
        # 画面上の現在値は「既存候補」として別途評価するため、過去の
        # 検出誤差が長尺変更のたびに後続へ累積しない。
        predicted = build_cuts(job.D, job.N, e, p, self.skip.value(), job.long)
        # 変更した話の開始・終了が手動修正されている場合は、その修正量を
        # 後続の予測へ反映する。手動で確定した位置を基準にした相対配置を
        # 保つため。（手動でない検出値は、過去の誤差を累積させないため
        # 予測の基準にしない。）
        start_offset = 0.0
        if (r, self.C_S) in job.manual:
            start_offset = (job.vals.get((r, self.C_S), predicted[r][0])
                            - predicted[r][0])
        end_offset = None
        if (r, self.C_E) in job.manual:
            end_offset = (job.vals.get((r, self.C_E), predicted[r][1])
                          - predicted[r][1])

        def expected_at(i, idx):
            if i == r:
                if idx == 0 and (r, self.C_S) in job.manual:
                    return job.vals.get((r, self.C_S), predicted[r][0])
                if idx == 1 and end_offset is not None:
                    return job.vals.get((r, self.C_E), predicted[r][1])
                return predicted[i][idx] + start_offset
            offset = end_offset if end_offset is not None else start_offset
            return predicted[i][idx] + offset

        job.expected = {
            (i, c): expected_at(i, 0 if c == self.C_S else 1)
            for i in range(r, job.N) for c in (self.C_S, self.C_E)
        }
        job.snap_scope_start = None
        job.snap_scope_total = None
        self.snapped = False
        self.update_chip()
        label = job.episode_label(r)
        count = max(len(new_cuts) - r, 0)
        note = ""
        tail_over = bool(cuts) and cuts[-1][1] + applied > job.D + 0.05
        if applied < delta - 0.05 or tail_over:
            note = "（動画の終端に合わせて調整）"
        elif applied > delta + 0.05:
            note = "（開始位置に合わせて調整）"
        if flag:
            msg = f"{label} を長尺に設定し、{label}以降の{count}話を再計算しました{note}。"
        else:
            msg = f"{label} の長尺を解除し、{label}以降の{count}話を再計算しました{note}。"
        if self._schedule_long_reverify(job, r, e):
            self.set_status(msg + " 変更した話以降を再検証します…",
                            "検証待ち", "idle")
        else:
            self.set_status(msg + " 境界を補正してください。", "未補正", "idle")
        # 再検証待ちの間は「補正を中止」として取り消せることを表示へ反映する。
        self._update_lock()

    def _schedule_long_reverify(self, job, row, e):
        """長尺変更後、変更した話以降の境界をメディア解析で再検証する。

        自動補正が無効なときは何もせず、通常の「境界を補正」操作に任せる
        （job.expected に予測位置を残すので、手動補正でも安定した予測を使う）。
        連続して長尺を切り替えた場合は、最も早い変更行から1回だけ実行する。
        """
        if not self.autosnap.isChecked() or self._is_shutting_down:
            return False
        if not self._snap_request_valid(job):
            return False
        if self._long_reverify is not None and self._long_reverify[0] is job:
            row = min(row, self._long_reverify[1])
        self._long_reverify = (job, row, e)
        self._long_reverify_timer.start()
        return True

    def _on_long_reverify_timeout(self):
        """予約した長尺変更後の部分再検証を開始する。"""
        req = self._long_reverify
        self._long_reverify = None
        if req is None or self._is_shutting_down:
            return
        job, row, e = req
        if not self._snap_request_valid(job) or job.src is None:
            return
        started = self._request_snap_for_job(
            job, e, start_row=row, preserve_long=True)
        if not started:
            self.set_status(
                "長尺設定を再計算しました。現在の処理が終わったら境界を補正してください。",
                "未補正", "idle")

    def invalidate_result(self, job=None):
        """前回の分割結果を無効にする（設定・時刻・選択の変更時）。

        job を指定すると、表示中でないJobの結果も無効にできる
        （待機中の自動補正を開始するときに使う）。省略時は current_job。
        """
        if job is None:
            job = self.current_job
        on_screen = job is self.current_job
        # 完了話数・進捗もJob単位で無効化する（表示中の別Jobへは波及させない）。
        job.completed_count = 0
        job.progress = 0
        if on_screen:
            self.last_clean = False
            self.last_jobs = None
        job.last_jobs = []
        # 分割結果が変わったため、一括片付けの対象として扱わない。
        job.clean = False
        self._refresh_cleanup_state()
        if on_screen:
            if hasattr(self, "strip"):
                self.strip.clear_progress()
            if not self.running and not self.snapping:
                self.progress.hide()

    # ---------- theme ----------
    def _open_theme_menu(self):
        """配色テーマの選択メニューを開く。"""
        menu = self._build_theme_menu()
        menu.exec(self.theme_btn.mapToGlobal(
            QPoint(0, self.theme_btn.height() + 4)))

    def _build_theme_menu(self):
        menu = QMenu(self)
        menu.setObjectName("themeMenu")
        menu.setToolTipsVisible(True)
        first = True
        for mode, label in (("dark", "ダーク"), ("light", "ライト")):
            entries = [(key, t) for key, t in THEMES.items() if t["mode"] == mode]
            if not entries:
                continue
            if not first:
                menu.addSeparator()
            first = False
            header = menu.addAction(label)
            header.setEnabled(False)
            for key, theme in entries:
                current = key == self.theme_key
                text = f"✓ {theme['name']}" if current else theme["name"]
                act = menu.addAction(theme_icon(key, 16), text)
                act.setToolTip(f'{theme["desc"]}（{label}）')
                act.setData(key)
                act.triggered.connect(
                    lambda _checked=False, k=key: self.set_theme(k))
        return menu

    def set_theme(self, name, persist=True):
        """配色テーマを切り替え、QSS・パレット・描画済みの色を再適用する。"""
        key = apply_theme_palette(name)
        if key == self.theme_key and persist:
            return
        self.theme_key = key
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_qss())
            app.setPalette(build_palette())
        self.setWindowIcon(QIcon(brand_pixmap(64)))
        self.theme_btn.setIcon(theme_icon(key, 14))
        self.theme_btn.setToolTip(f"テーマ（配色）: {THEMES[key]['name']}")
        self._apply_theme_colors()
        if persist:
            save_theme_pref(key)

    def _apply_theme_colors(self):
        """生成時に固定された色・アイコン・テーブル文字色を更新する。"""
        self.file_name.set_color(COL["bone"])
        self._refresh_status_color()
        self.snap_btn.setIcon(make_icon("snap", COL["mute"]))
        self.job_list.refresh_theme()
        self.empty_page.card.refresh_theme()
        self._refresh_table_colors()
        # 自前描画のウィジェットを再描画する。
        for w in self.findChildren(QWidget):
            w.update()
        self.update()

    def _refresh_status_color(self):
        tone = self._status_tone
        self.status_text.set_color(
            COL["red"] if tone == "alert"
            else (COL["mute"] if tone == "idle" else COL["dim"]))

    def _refresh_table_colors(self):
        """テーマ変更時に、テーブル内アイテムの文字色を引き直す。

        文字色の変更でも itemChanged が発火し、時刻編集として扱われて
        しまうため、更新中はテーブルのシグナルを止める。
        """
        self.table.blockSignals(True)
        try:
            for r in range(self.table.rowCount()):
                selected = r == self.selected_row
                colors = {
                    self.C_EP: "amber" if selected else "mute",
                    self.C_NAME: "bone" if selected else "dim",
                    self.C_S: "dim",
                    self.C_E: "dim",
                    self.C_LEN: "mute",
                }
                for c, token in colors.items():
                    item = self.table.item(r, c)
                    if item is not None:
                        item.setForeground(QBrush(qcol(token)))
        finally:
            self.table.blockSignals(False)

    # ---------- status / chip ----------
    def set_status(self, text, meta="", tone="ok"):
        self.status_text.setText(text)
        self.status_text.setToolTip(text)
        self._status_tone = tone
        self._refresh_status_color()
        self.status_meta.setText(meta or "")
        self.status_meta.setVisible(bool(meta))
        self.status_dot.set_tone(tone)

    def update_chip(self):
        if not self.current_job.src:
            self.chip.hide()
            return
        self.chip.show()
        # 長尺変更後の部分再検証では、実際に解析した境界数を分母にする。
        total = self.current_job.snap_scope_total
        if total is None:
            total = self.table.rowCount() * 2
        total = max(total, 0)
        active_here = self._op_targets_current()
        if self.running and active_here:
            n = len(self.job_rows)
            self.chip.set_state(f"分割中 {min(self.job_index, n)}/{n}", "ok")
        elif self.logo_scanning and active_here:
            self.chip.set_state(
                f"ロゴ検出中 {self.current_job.progress}%", "ok")
        elif self.snapping and active_here:
            if self._snap_scope_kind == "reverify":
                self.chip.set_state(
                    f"再検証中 {self.current_job.progress}%", "ok")
            else:
                self.chip.set_state(
                    f"境界補正中 {self.current_job.progress}%", "ok")
        elif self.current_job.status == "snap_pending":
            if self._auto_logo_needed(self.current_job):
                self.chip.set_state("ロゴ検出待ち", "idle")
            else:
                self.chip.set_state("補正待ち", "idle")
        elif self.completed_count:
            self.chip.set_state(f"完了 {self.completed_count}話", "ok")
        elif self.snapped:
            tone = "ok" if total and self.snap_hit >= total else "idle"
            self.chip.set_state(f"補正済み {self.snap_hit}/{total}", tone)
        else:
            self.chip.set_state("境界 未補正", "idle")

    def _set_progress_visible(self, on):
        self.progress.setVisible(on)

    def _sync_snap_button(self, cancel_mode):
        """「境界を自動で補正」ボタンの表示を、中止/開始に合わせる。

        表示中のJobの補正が実行中・待機中のときは、新たな補正の開始では
        なく中止の操作であることを明示する（Escapeでも中止できる）。
        """
        if cancel_mode:
            self.snap_btn.setText("補正を中止")
            self.snap_btn.setToolTip(
                "実行中・待機中の境界補正を中止します（Escape）")
            self.snap_btn.setAccessibleName("境界補正を中止")
            self.snap_btn.setAccessibleDescription(
                "実行中または待機中の境界補正を中止します。"
                "確定済みの境界位置は保持されます")
            return
        rng = getattr(self.current_job, "scan_range", None)
        if rng is not None:
            lo, hi = rng
            self.snap_btn.setText("指定範囲を自動で補正")
            self.snap_btn.setToolTip(
                f"検出範囲 {self._fmt_range_edit(lo)}–"
                f"{self._fmt_range_edit(hi)} の既存境界だけを補正します"
                "（Ctrl+R）。範囲外の境界は変更しません。")
        else:
            self.snap_btn.setText("境界を自動で補正")
            self.snap_btn.setToolTip(
                "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
                "探します（Ctrl+R）")
        self.snap_btn.setAccessibleName("境界を自動で補正")
        self.snap_btn.setAccessibleDescription(
            "黒フレーム・無音・音声変化・場面転換から各話の切れ目を"
            "自動的に検出します"
            + ("（指定範囲内の境界のみ）" if rng is not None else ""))

    def _update_lock(self):
        any_busy = (self.running or self.snapping or self.logo_scanning
                    or self._cleanup_running or bool(self._snap_queue)
                    or bool(self._logo_queue))
        # 片付け済みのJobは元動画が無いため、編集・再分割・再補正を禁止する。
        cleaned = self.current_job.cleanup_state == "done"
        # 編集をロックするのは、表示中のJob自身が処理されている場合だけ。
        # 別Jobの処理中でも、表示中のJobの境界値は編集できる。
        # 一括片付け中はJobの状態を変えないよう全編集をロックする。
        lock = cleaned or (any_busy and (self._op_targets_current() or self._cleanup_running))
        for w in (self.period, self.length, self.skip, self.preview_spin,
                  self.noover, self.autosnap, self.reset_link):
            w.setEnabled(not lock)
        # 検出範囲はSnapper/Workerの実行中（別Jobの処理中も含む）に
        # 変更しない。範囲の有効/無効はチェック状態に従う。
        range_busy = (any_busy or self._cleanup_running or cleaned)
        self.range_check.setEnabled(not range_busy)
        range_active = self.range_check.isChecked() and not range_busy
        for w in (self.range_start_edit, self.range_end_edit,
                  self.range_clear_btn):
            w.setEnabled(range_active)
        # ファイル差し替え＝新しいJobの追加。分割中（Worker）と一括片付け中は
        # 受け付けないが、境界補正中は別Jobを追加できるよう許可する。
        self.replace_btn.setEnabled(not self.running and not self._cleanup_running)
        # Snapper/Workerは同時に1つだけ実行できる。表示中のJobの補正が
        # 実行中・待機中なら、同じボタンを「補正を中止」として使える。
        own_correction = self._job_correction_pending(self.current_job)
        self._sync_snap_button(cancel_mode=own_correction)
        self.snap_btn.setEnabled(
            not cleaned and (own_correction
                             or (not any_busy and bool(self.current_job.src))))
        # AT-Xロゴ検出は独立した処理。他の処理中と片付け済みは開始しない。
        self.logo_btn.setEnabled(not any_busy and bool(self.current_job.src)
                                 and not cleaned)
        self.align_ends_btn.setEnabled(
            bool(self.current_job.src) and not lock and not cleaned)
        # Phase 2: 要確認の話がある場合だけ再検証を開始できる。結果が
        # ステージされている場合は「確認」ボタンを有効にする。
        review_rows = self._review_rows(self.current_job)
        plan = getattr(self.current_job, "reverify_plan", None)
        self.reverify_btn.setVisible(bool(review_rows) and not cleaned)
        self.reverify_btn.setEnabled(
            not any_busy and bool(self.current_job.src)
            and not cleaned and bool(review_rows))
        self.reverify_btn.setProperty("attention", bool(review_rows))
        repolish(self.reverify_btn)
        self.reverify_result_btn.setVisible(plan is not None and not cleaned)
        self.reverify_result_btn.setEnabled(
            plan is not None and not any_busy and not cleaned)
        self.open_btn.setEnabled(not self.running and not self._cleanup_running
                                 and self.current_job.src is not None)
        if self.running and lock:
            self.split_btn.setProperty("role", "danger")
            self.split_btn.setText("中止")
            self.split_btn.setEnabled(True)
        elif cleaned:
            self.split_btn.setProperty("role", "primary")
            self.split_btn.setText("片付け済み")
            self.split_btn.setEnabled(False)
        else:
            self.split_btn.setProperty("role", "primary")
            n = sum(1 for x in self.current_job.checked if x)
            if own_correction and not self.running:
                # 補正の完了を待たず、補正を中止して分割できる。
                self.split_btn.setText(
                    f"補正を中止して{n}話を分割" if n else "話を選んでください")
                self.split_btn.setToolTip(
                    "実行中・待機中の境界補正を中止して、選択した話を分割します")
                self.split_btn.setAccessibleName("補正を中止して分割")
                self.split_btn.setAccessibleDescription(
                    "実行中または待機中の境界補正を中止し、チェックした話を"
                    "分割して書き出します")
                self.split_btn.setEnabled(n > 0 and not self._cleanup_running)
            else:
                self.split_btn.setText(
                    f"選択した{n}話を分割" if n else "話を選んでください")
                self.split_btn.setToolTip("チェックした話だけを書き出します（Ctrl+S）")
                self.split_btn.setAccessibleName("選択した話を分割")
                self.split_btn.setAccessibleDescription(
                    "チェックした話だけを分割して書き出します")
                self.split_btn.setEnabled(n > 0 and not any_busy)
        repolish(self.split_btn)
        self.snap_btn.setProperty(
            "attention", (not any_busy and not own_correction
                          and bool(self.current_job.src)
                          and not self.snapped and not cleaned))
        repolish(self.snap_btn)
        # table interactions
        self.table.setEditTriggers(
            QAbstractItemView.NoEditTriggers if lock else
            (QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed))
        self.header.set_interactive(not lock)
        # 境界マーカーのドラッグ・固定操作も、表示中Jobの処理中は止める。
        if hasattr(self, "strip"):
            self.strip.set_editable(not lock)
        for cells, name in ((getattr(self, "check_cells", []), "check"),
                            (getattr(self, "long_cells", []), "long")):
            for cell in cells:
                cb = cell.findChild(AmberCheck)
                if cb:
                    cb.setEnabled(not lock)
        # 一括片付けボタンは、表示中のJobではなくJobManager全体の状態で決める。
        self._refresh_cleanup_state()
        if any_busy and lock:
            self.progress.show()
        elif self.completed_count and not any_busy:
            self.progress.setValue(100)
            self.progress.show()
        else:
            self.progress.hide()

    # ---------- snap ----------
    # ---------- local reverify (Phase 2) ----------
    def _review_rows(self, job):
        """異常判定で「要確認」になった話の行indexを返す。"""
        report = getattr(job, "anomaly_report", None)
        if report is None:
            return ()
        try:
            return tuple(int(ep.row) for ep in report.reviews())
        except Exception:  # noqa: BLE001 - 表示用情報の不備で操作を止めない
            return ()

    def _invalidate_reverify_plan(self, job=None):
        """境界・設定が変わったとき、適用前の再検証プランを破棄する。

        プラン適用時の fingerprint でも古いプランは拒否するが、画面に
        古い結果を残さないよう、変更時点で明示的に破棄する。
        """
        job = job or self.current_job
        if getattr(job, "reverify_plan", None) is None:
            return
        job.reverify_plan = None
        if job is self.current_job:
            self._update_lock()
            self.update_chip()

    def _open_reverify_menu(self):
        """要確認の話を選び、局所再検証を開始するメニューを開く。"""
        job = self.current_job
        rows = self._review_rows(job)
        if not rows:
            self.set_status("再検証できる要確認の話がありません", "", "idle")
            return
        if self._snap_busy() or self.running or self._cleanup_running:
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return
        report = getattr(job, "anomaly_report", None)
        episodes = {}
        try:
            episodes = {int(ep.row): ep for ep in report.episodes}
        except Exception:  # noqa: BLE001
            episodes = {}
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for row in rows:
            ep = episodes.get(row)
            label = ep.label if ep is not None else job.episode_label(row)
            reason = (ep.primary_reason() if ep is not None else "") or "要確認"
            act = menu.addAction(f"{label} を再検証（{reason}）")
            act.setToolTip(
                f"{label}: {reason}\n"
                "この話の開始・終了だけを再検証します。"
                "前後で要確認の話がある場合は、1つの区間として一緒に評価します。")
            act.triggered.connect(
                lambda _checked=False, r=row: self.start_reverify(r))
        menu.exec(self.reverify_btn.mapToGlobal(
            QPoint(0, self.reverify_btn.height() + 4)))

    def start_reverify(self, row):
        """指定した要確認エピソードの局所再検証を開始する。"""
        job = self.current_job
        if (not job.src or job.cleanup_state == "done"
                or not self._snap_request_valid(job)):
            self.set_status("再検証できるジョブではありません", "", "idle")
            return False
        if self._logo_busy():
            self.set_status("AT-Xロゴ検出中は再検証できません", "検出中", "idle")
            return False
        if any(j is job for j, _e in self._logo_queue):
            self.set_status(
                "読み込み後の自動処理を待っています", "待機中", "idle")
            return False
        if self.running or self._cleanup_running:
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return False
        if int(row) not in self._review_rows(job):
            self.set_status(
                "要確認と判定された話だけを再検証できます", "", "idle")
            return False
        target_rows = reverify_target_rows(job, (row,))
        keys = reverify_keys_for_rows(job, target_rows)
        if not keys:
            self.set_status("再検証できる境界がありません", "", "idle")
            return False
        e = self.length.value() * 60.0
        if self._snap_busy():
            # 既存の補正と同じ待機キューに積む。実行中の補正が終わると
            # _start_next_queued_snap() がこのJobの再検証を開始する。
            if self._enqueue_snap(
                    job, e, keys=keys, scope_kind="reverify",
                    reverify_rows=(row,)):
                self.set_status(
                    "現在の補正が終わると、この区間を再検証します",
                    "再検証待ち", "idle")
                self._update_lock()
                return True
            self.set_status("処理中は再検証を開始できません", "処理中", "idle")
            return False
        self._start_snap(job, e, keys=keys, scope_kind="reverify",
                         reverify_rows=(row,))
        return True

    def _clear_reverify_run_state(self):
        """局所再検証の実行時状態を初期化する（Jobのデータは触らない）。"""
        self._reverify_job = None
        self._reverify_rows = ()
        self._reverify_prev_status = None
        self._reverify_prev_done = set()
        self._reverify_prev_active = None
        self._reverify_prev_report = []
        self._reverify_prev_progress = 0
        self._reverify_prev_scope_start = None
        self._reverify_prev_scope_total = None
        self._snap_scope_kind = "full"

    def _restore_reverify_job_state(self, job):
        """再検証開始前の補正状態へ戻す（境界値・snapped・snap_hitは不変）。"""
        job.snap_done = set(self._reverify_prev_done)
        job.snap_active = self._reverify_prev_active
        job.snap_report = list(self._reverify_prev_report)
        job.progress = self._reverify_prev_progress
        job.snap_scope_start = self._reverify_prev_scope_start
        job.snap_scope_total = self._reverify_prev_scope_total
        status = self._reverify_prev_status
        if status in (None, "snapping", "reverify", "snap_pending"):
            status = ("completed" if job.clean
                      else ("loaded" if job.src else "empty"))
        job.status = status

    def _finish_reverify_result(self, job, snapper, e, p, skip):
        """Snapperの候補収集結果から適用前プランを作る。"""
        cancelled = bool(getattr(snapper, "cancelled_sent", False)
                         or getattr(snapper, "_cancelled", False))
        rows = self._reverify_rows
        self._restore_reverify_job_state(job)
        self._clear_reverify_run_state()
        job.reverify_plan = None
        if cancelled:
            message = "再検証を中止しました。現在の境界を維持します"
            self._finish_reverify_notify(job, message, "idle")
            return
        try:
            plan = build_reverify_plan(
                job, getattr(snapper, "decisions", None), rows,
                e=e, p=p, skip=skip,
                profile=getattr(snapper, "profile", None))
        except Exception as ex:  # noqa: BLE001 - 失敗時は元の境界を維持
            self._finish_reverify_notify(
                job, f"再検証に失敗しました。現在の境界を維持します"
                     f"（{type(ex).__name__}: {ex}）", "alert")
            return
        job.reverify_plan = plan
        if plan.error:
            self._finish_reverify_notify(
                job, f"再検証できませんでした。現在の境界を維持します"
                     f"（{plan.error}）", "alert")
        elif plan.has_changes:
            count = len(plan.changed_keys) + len(plan.long_changes)
            self._finish_reverify_notify(
                job,
                f"再検証が完了しました。現在の境界と比較して、"
                f"{count}箇所の変更を確認できます（まだ適用していません）",
                "ok")
        else:
            self._finish_reverify_notify(
                job, "再検証しましたが、現在の境界を維持します", "idle")

    def _finish_reverify_notify(self, job, message, tone):
        """再検証終了後の画面・タブ・ロックを更新する。"""
        on_screen = job is self.current_job
        if on_screen:
            self.progress.hide()
            self.set_status(message, "", tone)
            self.refresh_strip()
            self.update_chip()
            self._sync_job_tab()
            self._update_lock()
        else:
            self.job_list.update_status(job, job.status)
            self._update_lock()
        self._start_next_queued_snap()

    def _handle_reverify_failure(self, job, message):
        """局所再検証の失敗時、元の補正状態を維持してロックを解除する。"""
        self._restore_reverify_job_state(job)
        self._clear_reverify_run_state()
        job.reverify_plan = None
        self._finish_reverify_notify(
            job, f"再検証に失敗しました。現在の境界を維持します: {message}",
            "alert")

    def _show_reverify_plan_dialog(self):
        """適用前の再検証プランを確認するダイアログを開く。"""
        job = self.current_job
        plan = getattr(job, "reverify_plan", None)
        if plan is None:
            self.set_status("確認できる再検証結果がありません", "", "idle")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("局所再検証の結果")
        dlg.setModal(True)
        dlg.resize(820, 600)
        dlg.setAccessibleName("局所再検証の結果")
        dlg.setAccessibleDescription(
            "現在の境界と再検証で見つかった候補を比較し、適用するか選びます")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)
        title = QLabel("局所再検証の結果")
        title.setObjectName("dlgTitle")
        lay.addWidget(title)
        body = QLabel(
            "現在の境界と、収集し直した候補を比較しました。"
            "「適用」を押すまで、Jobの境界・長尺・補正状態は変更しません。")
        body.setObjectName("dlgBody")
        body.setWordWrap(True)
        lay.addWidget(body)
        box = QTextEdit()
        box.setReadOnly(True)
        box.setObjectName("dlgList")
        box.setFrameShape(QFrame.NoFrame)
        box.setFont(mono_font(10.5))
        box.setPlainText(format_reverify_plan(plan))
        lay.addWidget(box, 1)
        row = QHBoxLayout()
        row.setSpacing(9)
        row.addStretch(1)
        discard_btn = QPushButton("破棄")
        discard_btn.setObjectName("dlgCancel")
        discard_btn.setFixedHeight(34)
        discard_btn.setToolTip("この候補を捨て、現在の境界を維持します")
        keep_btn = QPushButton("閉じる")
        keep_btn.setObjectName("dlgCancel")
        keep_btn.setFixedHeight(34)
        keep_btn.setToolTip("確認だけして閉じます（結果は保持されます）")
        apply_btn = QPushButton("適用")
        apply_btn.setObjectName("reverifyApplyBtn")
        apply_btn.setFixedHeight(34)
        apply_btn.setEnabled(bool(plan.has_changes and not plan.error))
        apply_btn.setDefault(True)
        row.addWidget(discard_btn)
        row.addWidget(keep_btn)
        row.addWidget(apply_btn)
        lay.addLayout(row)
        dlg._discard_requested = False

        def _discard():
            dlg._discard_requested = True
            dlg.reject()

        discard_btn.clicked.connect(_discard)
        keep_btn.clicked.connect(dlg.reject)
        apply_btn.clicked.connect(dlg.accept)
        if dlg.exec() == QDialog.Accepted:
            self.apply_reverify_plan(job)
        elif dlg._discard_requested:
            self.discard_reverify_plan(job)

    def apply_reverify_plan(self, job=None):
        """確認済みの再検証プランをJob・CueTable・FilmStripへ適用する。"""
        job = job or self.current_job
        plan = getattr(job, "reverify_plan", None)
        if plan is None:
            return False
        if (self._is_shutting_down or self._cleanup_running
                or self._snap_busy() or self.running):
            self.set_status("処理中は再検証結果を適用できません", "処理中", "idle")
            return False
        if job.cleanup_state == "done" or not self._snap_request_valid(job):
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status(
                "片付け済み、または登録されていないJobには適用できません",
                "", "idle")
            return False
        if plan.error or not plan.has_changes:
            self.discard_reverify_plan(job)
            return False
        fingerprint = _reverify_fingerprint(
            job, plan.keys, e=plan.e, p=plan.p, skip=plan.skip)
        if fingerprint != plan.fingerprint:
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status(
                "再検証の後に境界または設定が変わったため、結果を破棄しました。"
                "もう一度再検証してください", "", "idle")
            return False

        proposed = dict(plan.proposed)

        changed_keys = []
        for key, pos in proposed.items():
            old = job.vals.get(key)
            if old is None or abs(float(pos) - float(old)) <= 1e-6:
                continue
            if boundary_is_locked(job, key[0], key[1]) or key in job.manual:
                continue
            if key in (getattr(job, "excluded", None) or ()):
                # 自動検出の対象外にした境界は、適用時にも動かさない。
                continue
            job.vals[key] = min(max(float(pos), 0.0), job.D)
            job.manual.add(key)
            changed_keys.append(key)
            job.snap_candidates[key] = merge_candidate_lists(
                job.snap_candidates.get(key, ()),
                [BoundaryCandidate(pos=job.vals[key], chosen=True)])
        # プラン作成後に隣接境界が変わっていた場合などでも、適用後の
        # 順序を保証する。直した隣接境界も変更として画面へ反映する。
        repaired = self._enforce_job_boundary_order(job, sync_ui=False)
        for key in repaired:
            if key not in changed_keys:
                changed_keys.append(key)
            else:
                job.snap_candidates[key] = merge_candidate_lists(
                    job.snap_candidates.get(key, ()),
                    [BoundaryCandidate(pos=job.vals[key], chosen=True)])
        long_changed = []
        for r, flag in plan.long_changes.items():
            if 0 <= r < len(job.long) and bool(job.long[r]) != bool(flag):
                job.long[r] = bool(flag)
                job.long_user.add(r)
                long_changed.append(r)
        if not changed_keys and not long_changed:
            job.reverify_plan = None
            self._update_lock()
            self.update_chip()
            self.set_status("適用できる変更がありませんでした", "", "idle")
            return False
        job.reverify_plan = None
        # 適用で境界が変わったため、前回の異常判定・予測位置・分割結果は古い。
        job.anomaly_report = None
        job.expected.clear()
        self.invalidate_result(job)
        job.status = "loaded" if job.src else "empty"
        on_screen = job is self.current_job
        if on_screen:
            self._apply_reverify_ui(job, changed_keys, long_changed)
            self.set_status(
                f"再検証の結果を適用しました（{len(changed_keys)}箇所の境界"
                f"{'・' + str(len(long_changed)) + '話の長尺設定' if long_changed else ''}）。"
                "もう一度分割してください", "", "ok")
            self._sync_job_tab()
        else:
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self.update_chip()
        return True

    def _apply_reverify_ui(self, job, changed_keys, long_changed):
        """適用した境界・長尺をCueTableとFilmStripへ同期する。"""
        self.table.blockSignals(True)
        try:
            for r, c in changed_keys:
                if not (0 <= r < self.table.rowCount()):
                    continue
                it = self.table.item(r, c)
                if it is not None:
                    it.setText(fmt(job.vals[(r, c)]))
            for r in long_changed:
                if 0 <= r < len(getattr(self, "long_cells", [])):
                    cb = self.long_cells[r].findChild(AmberCheck)
                    if cb is not None:
                        cb.blockSignals(True)
                        cb.setChecked(bool(job.long[r]))
                        cb.blockSignals(False)
        finally:
            self.table.blockSignals(False)
        for r in sorted({r for r, _c in changed_keys} | set(long_changed)):
            self.update_len(r)
        self.refresh_strip()
        self.update_specs()
        self._update_sel_info()

    def discard_reverify_plan(self, job=None):
        """適用前の再検証プランを破棄し、現在の境界を維持する。"""
        job = job or self.current_job
        had_plan = getattr(job, "reverify_plan", None) is not None
        job.reverify_plan = None
        if had_plan and job is self.current_job:
            self.set_status(
                "再検証結果を破棄しました。現在の境界を維持します", "", "idle")
        self._update_lock()
        self.update_chip()
        return had_plan

    def _snap_busy(self):
        """Snapperが実行中、または自動補正の待機要求があるか。"""
        return (self.snapping or bool(self._snap_queue)
                or (self.snapper is not None and self.snapper.isRunning()))

    def _job_correction_pending(self, job):
        """指定Jobを対象とする補正が実行中・待機中か。

        ロゴ検出（自動補正の前段）とSnapperの待機要求を含む。ほかのJobの
        補正は対象にしない。
        """
        if job is None:
            return False
        if self.snapping and self._snap_job is job:
            return True
        if self.logo_scanning and self._logo_job is job:
            return True
        if any(req.job is job for req in self._snap_queue):
            return True
        if (self._long_reverify is not None
                and self._long_reverify[0] is job
                and self._long_reverify_timer.isActive()):
            # 長尺変更後の部分再検証がタイマー待ちになっている。
            return True
        return any(j is job for j, _e in self._logo_queue)

    def _other_processing_busy(self, job):
        """表示中のJob以外を対象とする処理が残っているか。

        Snapper/Worker/ロゴ検出は同時に1つだけ実行する。表示中のJob自身の
        補正は中止して分割へ置き換えられるため、ここでは数えない。
        待機中の要求も、ほかのJobのものは処理順を守るため対象に含める。
        """
        if self.running and self._work_job is not job:
            return True
        if self._cleanup_running:
            return True
        if self.snapping and self._snap_job is not job:
            return True
        if self.logo_scanning and self._logo_job is not job:
            return True
        if (self.snapper is not None and self.snapper.isRunning()
                and not self.snapping):
            # 結果通知直後でスレッドの終了を待っている状態。対象Jobを
            # 特定できないため、処理が終わるまで分割は開始しない。
            return True
        if any(req.job is not job for req in self._snap_queue):
            return True
        return any(j is not job for j, _e in self._logo_queue)

    def _cancel_correction_for_job(self, job, *, for_split=False):
        """指定Jobの補正（ロゴ検出・Snapper）を実行中・待機中とも中止する。

        待機中の要求は即座に取り除き、実行中の処理は協調的停止を要求する。
        自動ロゴ検出を中止した場合は、その後に予定されている自動Snapperも
        開始しない（補正全体を中止する）。ほかのJobの処理には触れない。

        Args:
            job: 中止する補正の対象Job。
            for_split: 補正を止めたあと分割を開始する意思があるか
                （画面の案内文だけが変わる）。

        Returns:
            中止した（または停止を要求した）場合はTrue。
        """
        if job is None:
            return False
        cancelled = False
        queued_logo = any(j is job for j, _e in self._logo_queue)
        if queued_logo:
            self._remove_queued_auto_logo(job)
            cancelled = True
        if self._queue_contains(job):
            self._remove_queued_snap(job)
            cancelled = True
        if (self._long_reverify is not None
                and self._long_reverify[0] is job):
            # 長尺変更後の部分再検証も、実行前なら予約を取り消す。
            self._long_reverify = None
            self._long_reverify_timer.stop()
            cancelled = True
        snap_active = self.snapping and self._snap_job is job
        logo_active = self.logo_scanning and self._logo_job is job
        if logo_active:
            if self._logo_auto:
                # ロゴ検出だけ止めると、終了時に自動Snapperが始まって
                # しまうため、後続の自動補正も抑止する。
                self._logo_skip_auto_snap_job = job
            if self.logo_thread is not None:
                self.logo_thread.requestInterruption()
            cancelled = True
        if snap_active:
            if self.snapper is not None:
                self.snapper.requestCancel()
            cancelled = True
        if snap_active:
            text = ("境界の補正を中止しています。中止後に分割します…"
                    if for_split else "境界の補正を中止しています…")
        elif logo_active:
            text = ("AT-Xロゴ検出を中止しています。中止後に分割します…"
                    if for_split else "AT-Xロゴ検出を中止しています…")
        elif cancelled:
            text = ("自動補正を中止しました。分割を開始します"
                    if for_split else "自動補正を中止しました")
        else:
            return False
        if job is self.current_job:
            self.set_status(
                text, "中止中" if (snap_active or logo_active) else "", "ok")
            self._update_lock()
            self.update_chip()
            self._sync_job_tab()
        else:
            self.job_list.update_status(job, job.status)
            self._update_lock()
        return True

    def _try_start_deferred_split(self):
        """補正の中止後に予約された分割を、処理が空いた時点で開始する。"""
        job = self._split_after_cancel_job
        if job is None:
            return False
        if self._is_shutting_down:
            self._split_after_cancel_job = None
            return False
        if (self.running or self.snapping or self._logo_busy()
                or self._cleanup_running
                or (self.snapper is not None and self.snapper.isRunning())):
            return False
        self._split_after_cancel_job = None
        if (job is not self.current_job or job.src is None
                or job.cleanup_state == "done"):
            return False
        return self._start_split(job)

    def _snap_request_valid(self, job):
        """Jobが補正対象として有効か（登録済み・srcあり・未片付け）。"""
        if job is None or job.src is None:
            return False
        if job.cleanup_state == "done":
            return False
        return self.job_manager.get_id(job) is not None

    def _queue_contains(self, job):
        """同じJobインスタンスが待機キューにあるか（同一性で判定）。"""
        return any(req.job is job for req in self._snap_queue)

    def _remove_queued_snap(self, job):
        """指定Jobの待機要求をキューから取り除く。

        Jobの削除・リセット時に呼び、実行されない要求を残さない。
        """
        if not self._queue_contains(job):
            return
        self._snap_queue = [req for req in self._snap_queue if req.job is not job]
        if job.status == "snap_pending":
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)

    def _enqueue_snap(self, job, e, start_row=None, preserve_long=False,
                      keys=None, scope_kind="full", reverify_rows=()):
        """補正待ちのJobを待機キューへ追加する（二重登録しない）。

        既に同じJobの要求がある場合は、対象範囲と長尺設定の扱いを
        統合する（全話補正が優先、長尺設定の保持は一度でも要求されたら維持）。
        局所再検証は対象キーを和集合でまとめる。全話補正が既にある場合は
        そちらを優先し、再検証は追加しない。
        """
        if job is self._snap_job:
            return False
        if self._queue_contains(job):
            for req in self._snap_queue:
                if req.job is job:
                    if req.scope_kind == "reverify" and scope_kind == "reverify":
                        req.keys = tuple(sorted(
                            set(req.keys or ()) | set(keys or ())))
                        req.reverify_rows = tuple(sorted(
                            set(req.reverify_rows or ())
                            | set(reverify_rows or ())))
                        req.preserve_long = req.preserve_long or preserve_long
                        return True
                    if scope_kind == "reverify":
                        # 既存の全話・末尾補正の方が広い範囲を対象にする。
                        return False
                    # 新しい全話・末尾補正が、待機中の再検証を置き換える。
                    req.preserve_long = req.preserve_long or preserve_long
                    req.scope_kind = "full" if start_row is None else "tail"
                    req.start_row = start_row
                    req.keys = None
                    req.reverify_rows = ()
                    return True
            return False
        if not self._snap_request_valid(job):
            return False
        self._snap_queue.append(
            SnapRequest(job, e, start_row=start_row,
                        preserve_long=preserve_long, keys=keys,
                        scope_kind=scope_kind,
                        reverify_rows=tuple(reverify_rows or ())))
        job.status = "snap_pending"
        self.job_list.update_status(job, job.status)
        return True

    def _request_snap_for_job(self, job, e, start_row=None, preserve_long=False,
                              *, keys=None, scope_kind="full",
                              reverify_rows=()):
        """対象Jobを明示して境界補正を要求する。

        Snapperは同時に1つだけ実行する。ほかの補正が実行中なら待機
        キューへ積み、終了時に `_start_next_queued_snap()` が開始する。
        start_row を指定すると、その話以降だけを再検証する。
        """
        if self._is_shutting_down or not self._snap_request_valid(job):
            return False
        if job is self._snap_job:
            return False
        if self._logo_busy():
            # ロゴ検出の完了後に、待機キューから自動補正を開始する。
            return self._enqueue_snap(
                job, e, start_row, preserve_long, keys=keys,
                scope_kind=scope_kind, reverify_rows=reverify_rows)
        if self._snap_busy():
            queued = self._enqueue_snap(
                job, e, start_row, preserve_long, keys=keys,
                scope_kind=scope_kind, reverify_rows=reverify_rows)
            # 実行中ではなく待機要求だけが残っている状態なら、順番に開始する。
            if queued and not self.snapping and not (
                    self.snapper is not None and self.snapper.isRunning()):
                self._start_next_queued_snap()
            return queued
        self._start_snap(job, e, start_row=start_row,
                         preserve_long=preserve_long)
        return True

    def _start_next_queued_snap(self):
        """待機キューから次の有効なJobを1件だけ開始する。

        削除済み・空・片付け済みのJobはキューから捨てる（実行しない）。
        """
        if self._is_shutting_down:
            self._clear_snap_queue()
            self._update_lock()
            return False
        if self.snapping or self.running or self._logo_busy() or (
                self.snapper is not None and self.snapper.isRunning()):
            return False
        # 「補正を中止して分割」が予約されていれば、待機中の補正より先に
        # 分割を開始する（ユーザーの明示操作を優先する）。
        if self._try_start_deferred_split():
            return True
        while self._snap_queue:
            req = self._snap_queue.pop(0)
            if not self._snap_request_valid(req.job):
                if req.job.status == "snap_pending":
                    req.job.status = "loaded" if req.job.src else "empty"
                    self.job_list.update_status(req.job, req.job.status)
                continue
            self._start_snap(req.job, req.e, start_row=req.start_row,
                             preserve_long=req.preserve_long,
                             keys=req.keys, scope_kind=req.scope_kind,
                             reverify_rows=req.reverify_rows)
            return True
        # Snapperの待機が無くなったら、読み込み後の自動ロゴ検出を進める。
        if self._start_next_auto_logo():
            return True
        # 無効な要求を捨てた結果キューが空になった場合は、操作ロックを戻す。
        self._update_lock()
        return False

    def _clear_snap_queue(self):
        """待機中の要求をすべて破棄する（終了処理用）。"""
        while self._snap_queue:
            req = self._snap_queue.pop(0)
            if req.job.status == "snap_pending":
                req.job.status = "loaded" if req.job.src else "empty"
                self.job_list.update_status(req.job, req.job.status)

    def _on_snapper_finished(self):
        """Snapperスレッド終了後に、待機中の補正を開始する。

        通常は result シグナルの `on_snapped()` が状態を解除する。結果も
        失敗も通知されずにスレッドだけ終了した場合（予期しない例外など）に
        も、GUIが「補正中」のまま固まらないよう失敗として解除する。
        """
        snapper = self.sender()
        if (snapper is self.snapper and self.snapping
                and self._snap_job is not None
                and not getattr(snapper, "result_sent", False)
                and not getattr(snapper, "failed_sent", False)):
            self._handle_snap_failure(
                snapper, "Snapperが結果を返さずに終了しました")
            self._maybe_schedule_thumbnail_probes(self.current_job)
            return
        self._start_next_queued_snap()
        # 補正が終わってアイドルになったら、ロゴが見つからなかった境界の
        # サムネイル周辺を追加調査する（最大数件、通常の補正を妨げない）。
        self._maybe_schedule_thumbnail_probes(self.current_job)

    def on_snap_failed(self, message):
        """Snapperの失敗通知を受け、GUI状態を解除する。"""
        self._handle_snap_failure(self.sender(), message)

    def _handle_snap_failure(self, snapper, message):
        """Snapperの失敗で「補正中」の状態とロックを解除する。

        Args:
            snapper: 失敗を通知したSnapper。開始前の失敗はNone。
            message: 画面に出す失敗理由。
        """
        if snapper is not None and snapper is not self.snapper:
            # 古いSnapperからの遅延通知。現在の補正状態には触れない。
            return
        job = self._snap_job
        if not self.snapping or job is None:
            return
        if self._snap_scope_kind == "reverify":
            # 局所再検証の失敗。境界・snapped・snap_hit・補正状態は
            # 開始前のまま維持し、実行状態だけを解除する。
            self._flush_snap_ui()
            self.snapping = False
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self._snap_start_row = None
            self._snap_preserve_long = False
            self._snap_scope_label = None
            self._snap_range = None
            self._snap_range_keys = set()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self._handle_reverify_failure(job, message)
            return
        # 失敗しても、そこまでに得られた診断情報は調査用に残す。
        if snapper is not None and hasattr(snapper, "decisions"):
            job.snap_report = list(snapper.decisions)
        self._flush_snap_ui()
        self.snapping = False
        self._snap_job = None
        self._snap_e = 0.0
        self._snap_p = 0.0
        self._snap_skip = 0.0
        self._snap_start_row = None
        self._snap_preserve_long = False
        self._snap_scope_label = None
        self._snap_range = None
        self._snap_range_keys = set()
        self.strip.stop_scan()
        self.strip.clear_snap_state()
        job.snap_active = None
        job.snap_done = set()
        job.snapped = False
        job.snap_hit = 0
        job.snap_scope_start = None
        job.snap_scope_total = None
        job.progress = 0
        job.status = "loaded" if job.src else "empty"
        on_screen = job is self.current_job
        if on_screen:
            self.progress.hide()
            self.set_status(f"境界の検出に失敗しました: {message}", "", "alert")
            self.update_chip()
            self._sync_job_tab()
            # 失敗しても、確定済みの境界に対するサムネイル取得は再開する。
            self.refresh_strip()
        else:
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self._start_next_queued_snap()

    def _start_snap(self, job, e, *, start_row=None, preserve_long=False,
                    keys=None, scope_kind="full", reverify_rows=(),
                    scan_range=None):
        """対象Jobを明示してSnapperを1件開始する。

        start_row を指定すると、その話の開始位置は変更せず、終了位置
        以降だけを再検証する（長尺変更後の部分再検証）。
        ただし scan_range を指定した場合は範囲スキャンを優先し、start_row
        と長尺の自動判定は使わない（範囲外の結果を変えないため）。

        scope_kind="reverify" では、対象境界の候補だけを収集する
        モードでSnapperを動かす。Jobの vals / snapped / snap_hit は
        開始時点から変更せず、完了後に適用前プランを作る。
        """
        # 同じJobが待機中なら要求を取り消してから開始する（二重実行防止）。
        self._remove_queued_snap(job)
        # 追加調査より境界補正を優先する。実行中の調査は協調的に中断し、
        # 結果は現在の補正へ混ぜない（候補は次回以降に使える）。
        self._abort_thumbnail_probes()
        self._clear_reverify_run_state()
        if scan_range is not None and scope_kind != "reverify":
            scan_range = normalize_scan_range(scan_range, job.D)
            if scan_range is None:
                self.set_status(
                    "検出範囲の指定が正しくありません（開始＜終了）", "", "alert")
                return
            # 範囲スキャンでは長尺の自動判定・予測位置の全消去を行わない。
            start_row = None
            preserve_long = True
        else:
            scan_range = None
        if start_row is not None:
            start_row = max(0, min(int(start_row), job.N - 1))
        if scope_kind not in ("full", "tail", "reverify"):
            scope_kind = "full"
        if scope_kind == "reverify":
            target_rows = reverify_target_rows(job, reverify_rows)
            keys = tuple(sorted(set(keys or reverify_keys_for_rows(
                job, target_rows))))
            # 自動検出の対象外にした境界は再検証でも動かさない。
            keys = tuple(k for k in keys
                         if k in job.vals and k not in job.excluded)
            if not keys:
                self.set_status("再検証できる境界がありません", "", "idle")
                return
            self._snap_scope_kind = "reverify"
            self._reverify_job = job
            self._reverify_rows = tuple(reverify_rows)
            self._reverify_prev_status = job.status
            self._reverify_prev_done = set(job.snap_done)
            self._reverify_prev_active = job.snap_active
            self._reverify_prev_report = list(job.snap_report)
            self._reverify_prev_progress = job.progress
            self._reverify_prev_scope_start = job.snap_scope_start
            self._reverify_prev_scope_total = job.snap_scope_total
            # 新しい検証が古い適用前プランを置き換える（古いプランの
            # 適用は fingerprint でも防ぐが、混同しないよう破棄する）。
            job.reverify_plan = None
        elif scan_range is not None:
            self._snap_scope_kind = "range"
        elif start_row is not None:
            self._snap_scope_kind = "tail"
        else:
            self._snap_scope_kind = "full"

        # 保存済みのロゴ出現がある場合は、現在の予測・長尺設定で
        # 対応付けをやり直す。長尺を付け直した後の再補正で、古い
        # 対応付け（2話目のロゴが3話目に付く等）を引き継がないため。
        if self._snap_scope_kind in ("full", "tail"):
            occurrences = list(getattr(job, "logo_occurrences", None) or ())
            if occurrences:
                try:
                    from types import SimpleNamespace
                    segments = [
                        SimpleNamespace(
                            start=float(o.get("start", 0.0)),
                            end=float(o.get("end", 0.0)),
                            confidence=float(o.get("confidence", 0.0)),
                            similarity=float(o.get("similarity", 0.0)),
                            frames=int(o.get("frames", 0)),
                            peak=float(o.get("peak", o.get("end", 0.0))))
                        for o in occurrences if isinstance(o, dict)]
                    mapping = map_logo_occurrences(job, segments)
                    if mapping.get("hypotheses"):
                        job.logo_hypotheses = mapping["hypotheses"]
                        job.logo_occurrences = mapping["occurrences"]
                        job.logo_long_rows = {
                            int(r) for r in
                            mapping.get("sequence_long_rows") or ()}
                        for row in job.logo_long_rows:
                            if (0 <= row < len(job.long)
                                    and row not in (
                                        getattr(job, "long_user", None)
                                        or ())):
                                job.long[row] = True
                except Exception:  # noqa: BLE001 - 補正自体は止めない
                    LOGO_LOG.exception(
                        "logo remap before snap failed: job=%s",
                        getattr(job, "title", ""))
        self._snap_job = job
        self._snap_e = e
        # 判定用の周期・先頭スキップも開始時点で固定する。
        self._snap_p = self.period.value() * 60.0
        self._snap_skip = self.skip.value()
        self._snap_start_row = start_row
        self._snap_preserve_long = bool(preserve_long)
        self._snap_range = scan_range
        self._snap_range_keys = set()
        if scan_range is not None:
            # サムネイル取得の可否判定より前に、範囲内の対象キーを確定する。
            lo, hi = scan_range
            self._snap_range_keys = {
                (r, c) for r in range(job.N)
                for c in (self.C_S, self.C_E)
                if (r, c) in job.vals
                and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6}
        scope_label = (job.episode_label(start_row)
                       if start_row is not None else None)
        if self._snap_scope_kind == "range":
            lo, hi = scan_range
            scope_label = f"指定範囲 {fmt(lo)[:8]}–{fmt(hi)[:8]}"
        if self._snap_scope_kind == "reverify":
            rows = reverify_target_rows(job, reverify_rows)
            if rows:
                scope_label = "・".join(job.episode_label(r) for r in rows)
            else:
                scope_label = None
        self._snap_scope_label = scope_label
        if self._snap_scope_kind != "reverify":
            # 通常の補正では、前回の解析済み表示・診断情報を残さない。
            job.snap_done = set()
            job.snap_active = None
            job.snap_report = []
            job.anomaly_report = None
            # 新しい補正結果が適用前プランより優先される。
            job.reverify_plan = None
        # 局所再検証では、キャンセル・失敗時に元の状態へ戻せるよう
        # snap_done / snap_active / snap_report / progress を変更しない。
        self._clear_snap_ui_pending()
        self.snapping = True
        job.status = "reverify" if self._snap_scope_kind == "reverify" \
            else "snapping"
        if self._snap_scope_kind != "reverify":
            self.invalidate_result(job)
        else:
            job.progress = 0
        on_screen = job is self.current_job
        if on_screen:
            self.hide_pending()
            # 補正中も、確定済みの開始位置に対するサムネイル取得は続ける。
            # SnapperのCPU・NASアクセスを妨げないよう並列数だけを絞り、
            # 検出終了後のrefresh_stripで通常の並列数へ戻す。開始位置が
            # 未確定の話は予測位置で取得せず、確定を待たせる。
            self.thumbs.set_boundary_busy(True)
            self._sync_start_thumbs()
        self._update_lock()
        if on_screen:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self._set_progress_visible(True)
            self.progress.show()
            self.strip.start_scan()
            if self._snap_scope_kind == "reverify":
                self.strip.set_snap_state(job.snap_done, None)
                scope = scope_label or job.episode_label(0)
                self.set_status(
                    f"{scope} の境界候補を集め直しています…", "", "ok")
            else:
                self.strip.set_snap_state((), None)
                if self._snap_scope_kind == "range":
                    self.set_status(
                        f"{scope_label}の境界を検出しています…", "", "ok")
                elif scope_label:
                    self.set_status(f"{scope_label}以降の境界を再検証しています…",
                                    "", "ok")
                else:
                    self.set_status("音声と黒フレームを照合しています…", "", "ok")
            self.update_chip()
            self._sync_job_tab()
        else:
            # 表示中でないJobの補正は、画面の進捗・ステータスを変えず、
            # そのJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)

        prev_end = None
        manual = set()
        expected = {}
        locked = set()
        excluded = set()
        if self._snap_scope_kind == "reverify":
            # 対象境界だけを、行・列順に処理する。グループ先頭の直前に
            # ある境界値を prev_end として渡し、疑わしい境界を伝播させない。
            bounds = [(r, c, job.vals[(r, c)]) for r, c in keys
                      if (r, c) in job.vals]
            if bounds:
                prev_end = boundary_before(job, (bounds[0][0], bounds[0][1]))
            # 手動・固定・除外の保護も、その境界自身の状態だけを見る。
            manual = {k for k in keys if k in job.manual}
            locked = {k for k in keys if boundary_is_locked(job, k[0], k[1])}
            excluded = {k for k in keys if k in job.excluded}
        elif self._snap_scope_kind == "range":
            # 指定範囲内にある既存の境界だけを対象にする。範囲外の境界は
            # bounds に含めないため、解析も更新も行われない。範囲の直前の
            # 既存境界は prev_end として使い、検出位置の連続性を保つ。
            lo, hi = scan_range
            keys = [(r, c) for r in range(job.N)
                    for c in (self.C_S, self.C_E)
                    if (r, c) in job.vals
                    and lo - 1e-6 <= job.vals[(r, c)] <= hi + 1e-6]
            bounds = [(r, c, job.vals[(r, c)]) for r, c in keys]
            if bounds:
                prev_end = boundary_before(job, (bounds[0][0], bounds[0][1]))
            manual = {k for k in keys if k in job.manual}
            locked = {k for k in keys
                      if boundary_is_locked(job, k[0], k[1])}
            excluded = {k for k in keys if k in job.excluded}
            # 予測位置が範囲外にある場合は使わない（範囲の端で検索して
            # 実際の境界を見落とさないため）。現在値を予測として扱う。
            range_keys = set(keys)
            expected = {k: v for k, v in job.expected.items()
                        if k in range_keys and lo - 1e-6 <= v <= hi + 1e-6}
            self._snap_range_keys = set(range_keys)
        elif start_row is None:
            bounds = [(r, c, job.vals[(r, c)])
                      for r in range(job.N)
                      for c in (self.C_S, self.C_E) if (r, c) in job.vals]
            manual = set(job.manual)
            locked = {(r, c) for r in range(job.N)
                      for c in (self.C_S, self.C_E)
                      if boundary_is_locked(job, r, c)}
            excluded = {(r, c) for r, c, _t in bounds
                        if (r, c) in job.excluded}
            expected = dict(job.expected)
        else:
            # 変更した話の開始位置はそのままに、終了位置から最終話までを
            # 対象にする。直前の開始位置を prev_end として渡し、開始境界の
            # 制約（前の話との間隔）を正しく評価できるようにする。
            bounds = [(r, c, job.vals[(r, c)])
                      for r in range(start_row, job.N)
                      for c in (self.C_S, self.C_E)
                      if (r, c) in job.vals
                      and not (r == start_row and c == self.C_S)]
            prev_end = job.vals.get((start_row, self.C_S))
            manual = {(r, c) for (r, c) in job.manual if r >= start_row}
            locked = {(r, c) for r in range(start_row, job.N)
                      for c in (self.C_S, self.C_E)
                      if boundary_is_locked(job, r, c)}
            excluded = {(r, c) for r, c, _t in bounds
                        if (r, c) in job.excluded}
            expected = {k: v for k, v in job.expected.items()
                        if k[0] >= start_row}
        if not bounds:
            if self._snap_scope_kind == "range":
                self._handle_snap_failure(
                    None, "指定範囲内に検出対象の境界がありません")
            else:
                self._handle_snap_failure(None, "対象の境界がありません")
            return
        snapper_kwargs = {
            "episode_len": float(e or 0.0),
            "long_rows": ({r for r in range(job.N) if job.long[r]}
                          | set(getattr(job, "logo_long_rows", None) or ())),
        }
        if prev_end is not None:
            snapper_kwargs["prev_end"] = prev_end
        if manual:
            snapper_kwargs["manual"] = manual
        if locked:
            snapper_kwargs["locked"] = locked
        if excluded:
            snapper_kwargs["excluded"] = excluded
        if expected:
            snapper_kwargs["expected"] = expected
        if scan_range is not None:
            snapper_kwargs["scan_range"] = scan_range
        # AT-Xロゴ検出で保存した候補（logo>0）を、この境界の候補評価へ
        # 渡す。位置だけで、境界値そのものは変更しない。Snapper側で
        # profile.logo_weight と logo_min_confidence に従って採点する。
        bound_keys = {(r, c) for r, c, _t in bounds}
        logo_candidates = {}
        for key, cands in (getattr(job, "snap_candidates", None) or {}).items():
            if key not in bound_keys:
                continue
            items = [(float(getattr(c, "pos", 0.0)),
                      float(getattr(c, "logo", 0.0)))
                     for c in (cands or ())
                     if float(getattr(c, "logo", 0.0)) > 0.0]
            if items:
                logo_candidates[key] = items
        if logo_candidates:
            snapper_kwargs["logo_candidates"] = logo_candidates
            LOGO_LOG.info(
                "snapper receives logo candidates: job=%s boundaries=%d "
                "positions=%d",
                self._job_label(job), len(logo_candidates),
                sum(len(v) for v in logo_candidates.values()))
        # ロゴ主軸探索で対応付いた出現の推定境界を、Snapperの探索中心
        # （予測位置）として渡す。現在値は既存候補として残るため、
        # ロゴだけで境界を無条件に上書きしない。固定・除外・手動は対象外。
        logo_expected = {}
        for key, hyp in (getattr(job, "logo_hypotheses", None) or {}).items():
            if key not in bound_keys:
                continue
            if (key in (getattr(job, "manual", None) or ())
                    or key in locked or key in excluded):
                continue
            pos = hyp.get("position")
            if pos is None:
                continue
            pos = min(max(float(pos), 0.0), float(job.D))
            logo_expected[key] = pos
        # 保存済みのロゴ仮説からも長尺を復元する（全体走査をやり直さない
        # 再補正でも、終了推定が本編の1.5倍を超える先頭・最終話は長尺）。
        if e and e > 0.0:
            for (row, col), pos in logo_expected.items():
                if col != COL_END or not auto_long_allowed(row, job.N):
                    continue
                start_pos = logo_expected.get((row, COL_START))
                if start_pos is None:
                    start_pos = job.vals.get((row, COL_START))
                if start_pos is None:
                    continue
                if pos - float(start_pos) > 1.5 * e:
                    job.logo_long_rows.add(row)
                    if row < len(job.long) and row not in (
                            getattr(job, "long_user", None) or ()):
                        job.long[row] = True
        if logo_expected:
            snapper_kwargs["logo_expected"] = logo_expected
            LOGO_LOG.info(
                "snapper receives logo-first search centers: job=%s "
                "boundaries=%d", self._job_label(job),
                len(logo_expected))
        # 開始サムネイルでもロゴを確認できた境界は、現在の境界位置を
        # 支持する小さな加点として渡す。新しい候補位置は作らない。
        thumbnail_support = self._thumbnail_support_for(job, bound_keys)
        if thumbnail_support:
            snapper_kwargs["thumbnail_support"] = thumbnail_support
            LOGO_LOG.info(
                "snapper receives thumbnail logo support: job=%s "
                "boundaries=%d", self._job_label(job),
                len(thumbnail_support))
        # Job専用の検出条件が設定されている場合だけ渡す。未設定時は
        # Snapper内部の既定プロファイルを使い、従来と同じ結果にする。
        profile = getattr(job, "snap_profile", None)
        if self._snap_scope_kind == "reverify":
            # 局所再検証では探索範囲を広げ、早期returnせず候補を集める。
            profile = make_reverify_profile(profile)
            snapper_kwargs["collect_only"] = True
            snapper_kwargs["episode_len"] = float(e or 0.0)
        if profile is not None:
            snapper_kwargs["profile"] = profile
        try:
            self.snapper = Snapper(job.src, bounds, job.D, **snapper_kwargs)
            self.snapper.progress.connect(self.on_snap_progress)
            self.snapper.result.connect(self.on_snapped)
            self.snapper.boundary_started.connect(self.on_snap_boundary_started)
            self.snapper.boundary.connect(self.on_snap_boundary)
            self.snapper.boundary_done.connect(self.on_snap_boundary_done)
            # テスト用のFakeなど候補通知を持たないSnapperも許容する。
            candidates_sig = getattr(self.snapper, "boundary_candidates", None)
            if candidates_sig is not None:
                candidates_sig.connect(self.on_snap_candidates)
            self.snapper.finished.connect(self._on_snapper_finished)
            # テスト用のFakeなどfailedを持たないSnapperも許容する。
            failed = getattr(self.snapper, "failed", None)
            if failed is not None:
                failed.connect(self.on_snap_failed)
            self.snapper.start()
        except Exception as ex:  # noqa: BLE001
            # スレッドを起動できなかった場合も、GUIをロックしたままにしない。
            if self.snapper is not None and self.snapper.isRunning():
                self.snapper.requestCancel()
            self._handle_snap_failure(
                None, f"検出を開始できませんでした: {type(ex).__name__}: {ex}")

    # ---------- AT-Xロゴ検出 ----------
    def _logo_busy(self) -> bool:
        """AT-Xロゴ検出が実行中か（終了直後の遅延通知を含む）。"""
        return bool(self.logo_scanning
                    or (self.logo_thread is not None
                        and self.logo_thread.isRunning()))

    def _auto_logo_needed(self, job) -> bool:
        """読み込み後の自動補正で、まだロゴ検出を行っていないJobか。"""
        if job is None or job.src is None:
            return False
        if getattr(job, "logo_scan_state", "none") != "none":
            return False
        return bool(logo_scan_windows(job, skip_first=True))

    def _remove_queued_auto_logo(self, job) -> None:
        """待機中の自動ロゴ検出から、指定Jobの要求を取り除く。"""
        if not self._logo_queue:
            return
        before = len(self._logo_queue)
        self._logo_queue = [(j, e) for (j, e) in self._logo_queue
                            if j is not job]
        if len(self._logo_queue) == before:
            return
        # このJobの自動補正は実行されないため、待機表示を解除する。
        if job.status == "snap_pending":
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)

    def _request_auto_snap_for_job(self, job, e):
        """読み込み後の自動補正を、ロゴ検出→境界補正の順で要求する。

        ロゴ検出はJobにつき1回だけ実行する。すでに検出済み（手動実行を
        含む）なら、従来どおりSnapperだけを開始する。他のSnapperや
        ロゴ検出が実行中なら、現在の排他制御を守って順番を待つ。
        """
        if self._is_shutting_down or not self._snap_request_valid(job):
            return False
        if self.running and self._work_job is job:
            # このJobを分割している間に境界を変えると、出力と食い違う。
            # 読み込み直後の遅延要求が分割開始後に届いた場合も開始しない。
            return False
        if not self._auto_logo_needed(job):
            return self._request_snap_for_job(job, e)
        self._remove_queued_auto_logo(job)
        self._logo_queue.append((job, float(e)))
        # 自動補正の待機状態としてJobへ記録する（タブの表示用）。
        job.status = "snap_pending"
        self.job_list.update_status(job, job.status)
        LOGO_LOG.info(
            "auto logo requested: job=%s windows=%d",
            self._job_label(job),
            len(logo_scan_windows(job, skip_first=True)))
        if self._start_next_auto_logo():
            return True
        if job is self.current_job:
            self.set_status(
                "読み込みました。現在の処理が終わるとAT-Xロゴを検出し、"
                "続けて境界を補正します", "ロゴ・補正待ち", "idle")
        return True

    def _start_next_auto_logo(self) -> bool:
        """待機中の自動ロゴ検出を1件だけ開始する。

        ロゴ検出とSnapperは同時に実行しない。開始できない場合は待機を
        維持し、Snapperの終了後に再度呼ばれる。
        """
        if self._is_shutting_down:
            self._logo_queue.clear()
            return False
        if (self._logo_busy() or self.running or self.snapping
                or self._cleanup_running or self._snap_busy()):
            return False
        while self._logo_queue:
            job, e = self._logo_queue.pop(0)
            if not self._snap_request_valid(job):
                if job.status == "snap_pending":
                    job.status = "loaded" if job.src else "empty"
                    self.job_list.update_status(job, job.status)
                continue
            if not self._auto_logo_needed(job):
                # 待機中に手動で検出済みになった場合は、その結果を使って
                # そのまま境界補正へ進む（二重実行しない）。
                self._request_snap_for_job(job, e)
                return True
            if self._start_logo_scan(job, auto=True, snap_e=e):
                return True
            # ロゴ検出を開始できなくても、従来の境界補正は継続する。
            job.logo_scan_state = "failed"
            LOGO_LOG.info("auto logo unavailable: job=%s", self._job_label(job))
            self._request_snap_for_job(job, e)
            return True
        return False

    def _start_logo_scan(self, job, *, auto=False, snap_e=0.0) -> bool:
        """指定JobのAT-Xロゴ検出を開始する（成功したらTrue）。

        手動実行（auto=False）は再検出・再確認用で、自動処理の待機要求が
        同じJobに残っていれば取り除く（重複実行しない）。
        """
        if self._is_shutting_down or job is None or not job.src:
            return False
        # ロゴ検出を優先し、追加調査は中断する（結果は次回以降に使える）。
        self._abort_thumbnail_probes()
        if job.cleanup_state == "done":
            if not auto and job is self.current_job:
                self.set_status("片付け済みのジョブはロゴを検出できません", "", "idle")
            return False
        if self._logo_busy():
            if not auto and job is self.current_job:
                self.set_status("AT-Xロゴを検出中です", "検出中", "idle")
            return False
        if (self.running or self.snapping or self._cleanup_running
                or self._snap_busy()):
            if not auto and job is self.current_job:
                self.set_status(
                    "ほかの処理中はAT-Xロゴを検出できません", "処理中", "idle")
            return False
        windows = logo_scan_windows(job, skip_first=auto)
        if not windows:
            if not auto and job is self.current_job:
                self.set_status(
                    "ロゴを探索できる開始境界がありません"
                    "（固定・除外・手動は対象外）", "", "idle")
            return False
        if not auto:
            # 手動の再検出は、同じJobの自動検出待ちを置き換える。
            self._remove_queued_auto_logo(job)
        try:
            # 通常の自動検出も手動も、まず動画全体を低負荷で走査して
            # ロゴ出現を求め、対応付いた出現を境界探索の中心にする。
            # 条件付き全体走査は自動補正だけ。手動再検出は全体走査を
            # 明示的に要求する操作なので、ゲートで省略しない。
            from logo_gate import gate_mode_from_env
            gate_mode = gate_mode_from_env() if auto else "off"
            thread = LogoScanThread(job, skip_first=auto, full=True,
                                    scan_range=job.scan_range,
                                    read_cache=auto, gate_mode=gate_mode)
            thread.progress.connect(self.on_logo_progress)
            thread.result.connect(self.on_logo_result)
            thread.failed.connect(self.on_logo_failed)
            thread.finished.connect(self._on_logo_finished)
        except Exception as ex:  # noqa: BLE001 - 起動失敗でUIをロックしない
            if not auto and job is self.current_job:
                self.set_status(
                    f"AT-Xロゴ検出を開始できませんでした: "
                    f"{type(ex).__name__}: {ex}", "", "alert")
            return False
        self.logo_thread = thread
        self._logo_job = job
        self._logo_auto = bool(auto)
        self._logo_snap_e = float(snap_e or 0.0)
        self._logo_started_at = time.monotonic()
        self.logo_scanning = True
        # Job単位の自動検出状態。結果・失敗のどちらでも「検出済み」として
        # 扱い、同じ動画を自動補正のたびに再スキャンしない。
        job.logo_scan_state = "running"
        job.logo_scan_info = {
            "auto": bool(auto),
            "mode": "full",
            "gate_mode": gate_mode,
            "windows": len(windows),          # 探索対象になり得る境界数
            "scan_range": (list(job.scan_range)
                           if job.scan_range is not None else None),
            "started_at": time.time(),
        }
        job.progress = 0
        if job is self.current_job:
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress.show()
            # ロゴ検出中はサムネイル取得の並列数を絞り、NASを奪い合わない。
            self._sync_start_thumbs()
            if auto:
                self.set_status(
                    "AT-Xロゴを検出しています…（自動補正の準備）", "0%", "ok")
            else:
                self.set_status("AT-Xロゴを検出しています…", "0%", "ok")
        self._update_lock()
        self.update_chip()
        try:
            thread.start()
        except Exception as ex:  # noqa: BLE001
            self.logo_scanning = False
            self.logo_thread = None
            self._logo_job = None
            self._logo_auto = False
            self._logo_snap_e = 0.0
            job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="failed",
                error=f"{type(ex).__name__}: {ex}")
            thread.deleteLater()
            if job is self.current_job:
                self.progress.hide()
                self.set_status(
                    f"AT-Xロゴ検出を開始できませんでした: "
                    f"{type(ex).__name__}: {ex}", "", "alert")
            self._update_lock()
            return False
        LOGO_LOG.info(
            "logo full scan start: job=%s auto=%s eligible=%d range=%s",
            self._job_label(job), bool(auto), len(windows),
            (tuple(round(x, 1) for x in job.scan_range)
             if job.scan_range is not None
             else (0.0, round(float(job.D), 1))))
        return True

    def logo_scan(self):
        """動画全体（または指定範囲）を低負荷で走査してAT-Xロゴを検出する。

        ロゴ出現を順序でエピソードの開始境界へ対応付け、対応した出現を
        スナップ候補としてJobへ追加する。境界値（vals）はこの操作では
        変更せず、対応付け結果は次の境界補正の探索中心として使う。
        固定・除外・手動編集された境界は探索対象から外す。自動補正の
        待機中に押した場合は、そのJobの自動検出をこの手動実行で置き換える。
        """
        if self._is_shutting_down:
            return
        job = self.current_job
        if not job.src:
            return
        self._start_logo_scan(job, auto=False)

    def on_logo_progress(self, done, total, label):
        """ロゴ検出の窓ごとの進捗を表示する。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is None:
            return
        total = max(total, 1)
        pct = int(round(100.0 * min(max(int(done), 0), total) / total))
        job.progress = pct
        if job is not self.current_job:
            return
        self.progress.setValue(pct)
        if self._logo_auto:
            text = f"AT-Xロゴを検出しています…（自動補正の準備・{label}）"
        else:
            text = f"AT-Xロゴを検出しています…（{label}）"
        self.set_status(text, f"{pct}%", "ok")
        self.update_chip()

    def on_logo_result(self, results, count):
        """検出結果を候補へ反映する（境界位置は変更しない）。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is None or job.src is None:
            # リセット済みのJobへ古い検出結果を書き込まない。
            return
        thread = self.logo_thread
        full = bool(getattr(thread, "effective_full",
                            getattr(thread, "full", False)))
        gate = dict(getattr(thread, "gate", None) or {})
        occurrences = list(getattr(thread, "occurrences", None) or ())
        hypotheses = dict(getattr(thread, "hypotheses", None) or {})
        mapping = dict(getattr(thread, "mapping", None) or {})
        results = dict(results or {})
        try:
            # 動画全体の走査では、対応付けた開始境界と（隣接形式のみ）
            # 前話終了を明示的に渡す。旧方式は従来どおり前話終了へも
            # 同じ根拠を渡す。
            applied = apply_logo_scan(
                job, results, adjacent=(not full and not gate))
            self._remember_logo_confirmed_starts(job, results)
            logo_locked = (
                self._lock_logo_confirmed_starts(job)
                if getattr(job, "snapped", False) else [])
        except Exception as ex:  # noqa: BLE001 - UIスレッドを落とさない
            job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {},
                state="failed", error=f"{type(ex).__name__}: {ex}")
            if job is self.current_job:
                self.set_status(
                    "AT-Xロゴの検出結果を候補へ反映できませんでした"
                    f"（{type(ex).__name__}: {ex}）", "", "alert")
            return
        details = []
        if full:
            # 出現ごとの対応付け（推定境界・既存境界との差・理由）を
            # Jobへ保存し、表示・ログ・Snapperの検索中心に使う。
            job.logo_occurrences = occurrences
            job.logo_hypotheses = hypotheses
            # ロゴ間隔から長尺と判定できた先頭・最終話は、補正を
            # 中止して手でチェックし直さなくて済むよう自動で立てる。
            # ユーザーが明示的に切り替えた行は尊重する。
            job.logo_long_rows = {
                int(r) for r in mapping.get("sequence_long_rows") or ()}
            for row in mapping.get("sequence_long_rows") or ():
                row = int(row)
                if not (0 <= row < len(job.long)):
                    continue
                if row in (getattr(job, "long_user", None) or ()):
                    continue
                if not job.long[row]:
                    job.long[row] = True
                    LOGO_LOG.info(
                        "logo sequence long episode: job=%s row=%d",
                        getattr(job, "title", ""), row)
                    if job is self.current_job and row < len(
                            getattr(self, "long_cells", ()) or ()):
                        cb = self.long_cells[row].findChild(AmberCheck)
                        if cb:
                            cb.blockSignals(True)
                            cb.setChecked(True)
                            cb.blockSignals(False)
            segments = len(occurrences)
            for occ in occurrences:
                key = occ.get("key")
                if not key:
                    continue
                row, col = int(key[0]), int(key[1])
                details.append({
                    "row": row, "col": col,
                    "start": float(occ.get("start", 0.0)),
                    "end": float(occ.get("end", 0.0)),
                    "similarity": float(occ.get("similarity", 0.0)),
                    "confidence": float(occ.get("confidence", 0.0)),
                    "frames": int(occ.get("frames", 0)),
                    "peak_time": float(occ.get("peak", 0.0)),
                    "estimated": occ.get("estimated_start"),
                    "existing": occ.get("existing_start"),
                    "delta": occ.get("delta"),
                    "status": occ.get("status"),
                    "episode": occ.get("episode"),
                    "reason": occ.get("reason"),
                })
                LOGO_LOG.info(
                    "logo occurrence: index=%d start=%.2f end=%.2f "
                    "sim=%.3f conf=%.3f mapped=%s status=%s "
                    "estimated=%s delta=%s reason=%s",
                    int(occ.get("index", -1)), float(occ.get("start", 0.0)),
                    float(occ.get("end", 0.0)),
                    float(occ.get("similarity", 0.0)),
                    float(occ.get("confidence", 0.0)),
                    ("" if occ.get("episode") is None
                     else str(occ.get("episode"))),
                    str(occ.get("status", "")),
                    ("" if occ.get("estimated_start") is None
                     else f"{float(occ['estimated_start']):.2f}"),
                    ("" if occ.get("delta") is None
                     else f"{float(occ['delta']):+.2f}"),
                    str(occ.get("reason", "")))
            stats = dict(getattr(thread, "scan_stats", None) or {})
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="done", mode="full",
                segments=segments,
                matched=int(mapping.get("matched_count", 0) or 0),
                assigned=int(mapping.get("assigned_count", 0) or 0),
                extra=int(mapping.get("extra_count", 0) or 0),
                weak=int(mapping.get("weak_count", 0) or 0),
                missing=len(mapping.get("missing_keys") or ()),
                lead_prior=float(mapping.get("lead_prior", 0.0) or 0.0),
                lead_source=str(mapping.get("lead_source", "")),
                scan_seconds=float(stats.get("scan_seconds", 0.0) or 0.0),
                refine_seconds=float(stats.get("refine_seconds", 0.0) or 0.0),
                scan_errors=int(stats.get("scan_errors", 0) or 0),
                refine_errors=int(stats.get("refine_errors", 0) or 0),
                occurrences=segments,
                cache_hit=bool((mapping.get("cache") or {}).get("hit")),
                cache_path=(mapping.get("cache") or {}).get("path"),
                gate=gate,
                applied=applied, detections=details)
        else:
            segments = sum(len(segs or ()) for segs in results.values())
            # 検出の実測値（区間・類似度・信頼度）をJobとログへ残す。
            for key, segs in sorted(results.items()):
                for seg in segs or ():
                    peak = getattr(seg, "peak", None)
                    details.append({
                        "row": int(key[0]), "col": int(key[1]),
                        "start": float(seg.start), "end": float(seg.end),
                        "similarity": float(getattr(seg, "similarity", 0.0)),
                        "confidence": float(getattr(seg, "confidence", 0.0)),
                        "frames": int(getattr(seg, "frames", 0)),
                        # サムネイル整合性の診断用。古い保存形式には無い場合がある。
                        "peak_time": (float(getattr(peak, "time", 0.0))
                                      if peak is not None else None),
                        "scale": (float(getattr(peak, "scale", 0.0))
                                  if peak is not None else None),
                        "zscore": (float(getattr(peak, "zscore", 0.0))
                                   if peak is not None else None),
                    })
                    LOGO_LOG.info(
                        "logo detected: row=%d col=%d start=%.2f end=%.2f "
                        "similarity=%.3f confidence=%.3f frames=%d",
                        key[0], key[1], seg.start, seg.end,
                        getattr(seg, "similarity", 0.0),
                        getattr(seg, "confidence", 0.0),
                        getattr(seg, "frames", 0))
            if gate:
                # ゲート省略時は全体走査の出現が無い。周期補正で得た
                # 仮説だけをSnapperの検索中心として残す。
                job.logo_occurrences = []
                job.logo_hypotheses = hypotheses
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="done",
                mode="gate-window" if gate else "window",
                segments=segments, gate=gate,
                applied=applied, detections=details)
        job.logo_scan_state = "done"
        job.progress = 100
        # 検出区間がそろったので、開始サムネイルとの整合性を再判定する。
        self._update_thumbnail_checks(job)
        if job is not self.current_job:
            return
        self.progress.setValue(100)
        self.strip.set_boundary_state(
            job.locked, job.snap_candidates, job.excluded)
        if full:
            extra = int(job.logo_scan_info.get("extra", 0) or 0)
            missing = int(job.logo_scan_info.get("missing", 0) or 0)
            matched = int(job.logo_scan_info.get("matched", 0) or 0)
            scan_s = float(job.logo_scan_info.get("scan_seconds", 0.0) or 0.0)
            refine_s = float(job.logo_scan_info.get("refine_seconds", 0.0) or 0.0)
            if segments:
                text = (f"AT-Xロゴを{segments}件検出し、"
                        f"{matched}境界に対応付けました")
                if extra:
                    text += f"（余分 {extra}件）"
                if missing:
                    text += f"（欠落 {missing}件）"
                if job.logo_scan_info.get("cache_hit"):
                    text += " / キャッシュ利用"
                else:
                    text += (f" / 探索 {scan_s:.0f}秒・詳細 {refine_s:.0f}秒")
                if applied:
                    text += ("。境界候補として追加しました"
                             "（境界位置は変更していません）")
                else:
                    text += ("（固定・除外・手動のため候補には"
                             "追加していません）")
                self.set_status(text, "", "ok" if applied else "idle")
            else:
                self.set_status(
                    "AT-Xロゴは検出されませんでした"
                    f"（探索 {scan_s:.0f}秒。境界位置は変更していません）",
                    "", "idle")
        elif gate.get("decision") == "skip" and segments:
            self.set_status(
                f"規則的なレイアウトのため全体走査を省略し、"
                f"AT-Xロゴを{segments}件検出しました"
                "（境界位置は変更していません）",
                "", "ok")
        elif segments and applied:
            self.set_status(
                f"AT-Xロゴを{segments}件検出し、{applied}件の境界に"
                "候補として追加しました（境界位置は変更していません）",
                "", "ok")
        elif segments:
            self.set_status(
                f"AT-Xロゴを{segments}件検出しましたが、対象の境界は"
                "固定・除外・手動のため候補には追加していません",
                "", "idle")
        else:
            self.set_status(
                "AT-Xロゴは検出されませんでした（境界位置は変更していません）",
                "", "idle")
        if logo_locked:
            self.set_status(
                f"ロゴで確定した開始位置{len(logo_locked)}件を固定しました",
                "固定", "ok")
        self._update_logo_tooltip(job)
        self.update_chip()

    def on_logo_failed(self, message):
        """ロゴ検出の失敗を表示し、処理中のロックを解除する。"""
        if self.sender() is not self.logo_thread:
            return
        job = self._logo_job
        if job is not None:
            job.logo_scan_state = "failed"
            detail = getattr(self.logo_thread, "error_detail", "") or ""
            job.logo_scan_info = dict(
                job.logo_scan_info or {}, state="failed", error=message)
            if detail:
                job.logo_scan_info["error_detail"] = detail
            LOGO_LOG.info("logo scan failed: job=%s error=%s",
                          self._job_label(job), message)
        if job is not None and job is self.current_job:
            # 失敗後も、取得済みサムネイルとの整合性は「ロゴ検出に失敗」
            # として更新する（境界位置は変更しない）。
            self._update_thumbnail_checks(job)
            if self._logo_auto:
                self.set_status(
                    f"AT-Xロゴの検出に失敗しました"
                    f"（従来の方法で境界を補正します）: {message}",
                    "", "alert")
            else:
                self.set_status(
                    f"AT-Xロゴの検出に失敗しました: {message}", "", "alert")
        self._update_lock()

    def _on_logo_finished(self):
        """ロゴ検出スレッドの終了状態を片付ける。

        自動補正のために開始した検出は、成功・失敗の場合は続けて従来の
        Snapperによる境界補正を実行する（ロゴ検出の失敗で自動補正全体を
        止めない）。利用者が補正の中止を要求した場合はSnapperへ進まない。
        """
        thread = self.sender()
        if thread is not self.logo_thread:
            return
        job = self._logo_job
        auto = self._logo_auto
        snap_e = self._logo_snap_e
        started = self._logo_started_at
        interrupted = bool(thread.isInterruptionRequested())
        sent = bool(getattr(thread, "result_sent", False)
                    or getattr(thread, "failed_sent", False))
        # 自動補正を中止する意思でロゴ検出を止めた場合、終了後に
        # 自動Snapperへ進まない（補正全体を中止する）。
        skip_auto_snap = bool(auto and self._logo_skip_auto_snap_job is job)
        if self._logo_skip_auto_snap_job is job:
            self._logo_skip_auto_snap_job = None
        elapsed = float(getattr(thread, "elapsed", 0.0) or 0.0)
        if elapsed <= 0.0 and started:
            elapsed = max(0.0, time.monotonic() - started)
        stats = dict(getattr(thread, "stats", {}) or {})
        if job is not None:
            if job.logo_scan_state == "running":
                # 結果も失敗も通知されずに終了した（中断を含む）。
                job.logo_scan_state = "failed"
            job.logo_scan_info = dict(
                job.logo_scan_info or {},
                state=job.logo_scan_state,
                elapsed=round(elapsed, 3),
                stats=stats)
            detail = getattr(thread, "error_detail", "") or ""
            if detail:
                job.logo_scan_info["error_detail"] = detail
            LOGO_LOG.info(
                "logo scan finished: job=%s auto=%s state=%s elapsed=%.2fs "
                "ffmpeg_calls=%d scan_chunks=%d scan_frames=%d "
                "fine_frames=%d occurrences=%d scan_seconds=%.2f "
                "refine_seconds=%.2f",
                self._job_label(job), auto, job.logo_scan_state, elapsed,
                int(stats.get("ffmpeg_calls", 0)),
                int(stats.get("scan_chunks", stats.get("windows", 0))),
                int(stats.get("scan_frames", stats.get("coarse_frames", 0))),
                int(stats.get("fine_frames", 0)),
                int(stats.get("occurrences", 0)),
                float(stats.get("scan_seconds", 0.0)),
                float(stats.get("refine_seconds", 0.0)))
        self.logo_scanning = False
        self.logo_thread = None
        self._logo_job = None
        self._logo_auto = False
        self._logo_snap_e = 0.0
        self._logo_started_at = 0.0
        thread.deleteLater()
        if skip_auto_snap and job is not None and job.status == "snap_pending":
            # 自動補正を中止したため、タブの「補正待ち」表示も解除する。
            job.status = "loaded" if job.src else "empty"
            self.job_list.update_status(job, job.status)
        if job is not None and job is self.current_job:
            if skip_auto_snap:
                self.set_status(
                    "自動補正を中止しました（境界位置は変更していません）",
                    "", "idle")
            elif interrupted and not sent:
                self.set_status(
                    "AT-Xロゴ検出を中止しました（境界位置は変更していません）",
                    "", "idle")
        if job is not None and job is self.current_job:
            if not (self.running or self.snapping):
                self.progress.hide()
            # ロゴ検出終了後、サムネイル取得の並列数を通常へ戻す
            # （続けてSnapperが始まる場合は _start_snap が再度絞る）。
            self._sync_start_thumbs()
        self._update_lock()
        self.update_chip()
        if not self._is_shutting_down:
            if (auto and job is not None and not skip_auto_snap
                    and job.logo_scan_state in ("done", "failed")):
                # ロゴ検出結果（または失敗）を確定してから、通常の
                # 境界補正を開始する。ロゴ候補はこのSnapperへ渡される。
                LOGO_LOG.info(
                    "auto snap continues after logo: job=%s state=%s",
                    self._job_label(job), job.logo_scan_state)
                self._request_snap_for_job(job, snap_e)
            self._start_next_queued_snap()
            self._start_next_auto_logo()
        # 手動のロゴ検出でも、区間が見つからなかった境界はサムネイル周辺を
        # 追加調査する（自動補正中は _on_snapper_finished で再試行される）。
        if job is not None and job is self.current_job:
            self._maybe_schedule_thumbnail_probes(job)

    def snap(self):
        """表示中のJobの境界補正を開始する（手動操作）。

        このJobの補正が実行中・待機中のときは、ボタンの表示に合わせて
        新たな補正を始めず、実行中・待機中の補正をまとめて中止する。
        """
        job = self.current_job
        if not job.src:
            return
        if self._job_correction_pending(job):
            self._cancel_correction_for_job(job)
            return
        if self._logo_busy():
            self.set_status("AT-Xロゴ検出中は境界を補正できません", "検出中", "idle")
            return
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは補正できません", "", "idle")
            return
        snapper_running = self.snapper is not None and self.snapper.isRunning()
        if self.running or self.snapping or snapper_running or self._snap_queue:
            # 複数Snapper/Workerの同時実行は行わない。
            if self.snapping or snapper_running or self._snap_queue:
                self.set_status("境界の補正中は別の補正を開始できません", "補正中", "idle")
            else:
                self.set_status("分割中は境界を補正できません", "", "idle")
            return
        # 手動の補正は、このJobに残っている自動ロゴ検出待ちを置き換える
        # （ロゴ検出を待たずに、保存済みの候補だけで補正する）。
        self._remove_queued_auto_logo(job)
        # 検出範囲が指定されている場合は、範囲内の既存境界だけを対象に
        # スキャンする。全体スキャンや長尺変更後の部分再検証とは排他。
        if (self.range_check.isChecked()
                and not self._apply_range_from_edits(show_errors=True)):
            return
        if job.scan_range is not None:
            detectable = [k for k in self._range_target_keys(
                job, job.scan_range) if k not in job.excluded]
            if not detectable:
                self.set_status(
                    "指定範囲内に検出対象の境界がありません"
                    "（固定・除外・範囲外は変更しません）", "", "idle")
                return
            self._start_snap(job, self.length.value() * 60,
                             scan_range=job.scan_range)
            return
        # 長尺変更後に予測位置が残っている場合は、変更した話以降だけを
        # 再検証する（変更前の境界を巻き込まない）。設定はユーザーの
        # 指定なので自動判定で上書きしない。
        start_row = None
        preserve_long = False
        if job.expected:
            start_row = min(r for r, _c in job.expected)
            preserve_long = True
        self._start_snap(job, self.length.value() * 60,
                         start_row=start_row, preserve_long=preserve_long)

    def on_snap_progress(self, pct, text):
        job = self._snap_job
        if not self.snapping or job is None:
            return
        # 古いSnapperからの遅延通知で、現在のJobの進捗を壊さない。
        snapper = self.sender()
        if snapper is not None and snapper is not self.snapper:
            return
        # 進捗は対象Jobへ保存し、表示中でない場合は画面を変更しない。
        job.progress = pct
        if self._snap_scope_kind == "reverify":
            text = f"再検証の候補を収集中（{pct}%）"
        if job is not self.current_job:
            # 別のJobを表示中。現在の表示・ステータスは変更しない
            # （結果はSnapper終了時にjobへ保存される）。
            return
        self.progress.setValue(pct)
        self.progress.show()
        self.set_status(text, f"{pct}%", "ok")
        self.update_chip()

    def _snap_signal_target(self):
        """境界途中経過の通知が、現在実行中のSnapperからのものか判定する。

        古いSnapperからの遅延シグナルや、補正対象でないJobへの通知を
        取り違えないよう、送信元と対象Jobを確認する。
        """
        job = self._snap_job
        if not self.snapping or job is None:
            return None
        snapper = self.sender()
        if snapper is not None and snapper is not self.snapper:
            return None
        return job

    def on_snap_boundary_started(self, row, col):
        """境界の解析開始をJobとFilmStripへ反映する（解析中の表示）。"""
        if self._snap_scope_kind == "reverify":
            # 局所再検証は候補収集のみ。Jobの解析済み表示は変更しない。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        job.snap_active = (row, col)
        if job is self.current_job:
            self.strip.set_snap_state(job.snap_done, job.snap_active)

    def on_snap_boundary(self, row, col, t):
        """確定した境界位置をJobへ保存し、表示中ならUI更新を予約する。

        Jobへの保存は即時に行うため、直後に別Jobへ切り替えたり
        キャンセルしても確定済みの値は失われない。UI更新だけをまとめる。
        """
        if self._snap_scope_kind == "reverify":
            # 局所再検証では確定値をJobへ書かない（適用前プランに保持）。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        if boundary_is_locked(job, row, col):
            # 固定された境界は確定通知でも動かさない（隣接境界は別扱い）。
            return
        if boundary_is_excluded(job, row, col):
            # 自動検出の対象外。遅延した確定通知でも動かさない。
            return
        # 確定値を書き込み、途中経過の状態でも順序が崩れないよう
        # 全境界を揃える。未確定の隣接境界を詰めた場合は、最終結果の
        # 一括書き込みで本来の確定値に戻る。指定範囲・部分再検証では
        # 対象外の境界をアンカーにして、そちらは動かさない。
        t = min(max(float(t), 0.0), job.D)
        job.vals[(row, col)] = t
        extra_hard = ()
        if self._snap_scope_kind == "range":
            extra_hard = {key for key in job.vals
                          if key not in self._snap_range_keys}
        elif self._snap_start_row is not None:
            extra_hard = {key for key in job.vals
                          if key[0] < self._snap_start_row
                          or key == (self._snap_start_row, self.C_S)}
        repaired = self._enforce_job_boundary_order(
            job, sync_ui=False, extra_hard=extra_hard)
        if job is self.current_job:
            self._queue_snap_ui_update(
                job, row, col, job.vals[(row, col)])
            for (r, c), (_old, new) in repaired.items():
                self._queue_snap_ui_update(job, r, c, new)

    def on_snap_boundary_done(self, row, col):
        """解析終了を解析済み状態として反映する（未検出でも状態は進める）。"""
        if self._snap_scope_kind == "reverify":
            return
        job = self._snap_signal_target()
        if job is None:
            return
        job.snap_done.add((row, col))
        if job.snap_active == (row, col):
            job.snap_active = None
        if job is self.current_job:
            self.strip.set_snap_state(job.snap_done, job.snap_active)
            if col == self.C_S:
                # 開始位置が確定した話のサムネイル取得をすぐに開始する。
                self._sync_start_thumbs()

    def on_snap_candidates(self, row, col, candidates):
        """自動補正が見つけたスナップ候補をJobへ保存し、FilmStripへ渡す。

        Snapperは既存の解析（黒フレーム・無音・場面転換・音声変化・
        既存位置）で得た候補をそのまま通知する。ここで新たな検出は
        行わず、Job単位で保持して別Jobへ切り替えても再利用できるように
        する。同じ境界を再補正した場合は、近い候補の根拠を統合する。
        """
        if self._snap_scope_kind == "reverify":
            # 局所再検証の候補はReverifyPlanへ保存する。既存のスナップ
            # 候補（1回目の結果）は比較入力として残す。
            return
        job = self._snap_signal_target()
        if job is None:
            return
        if boundary_is_excluded(job, row, col):
            # 除外境界は解析していないため、以前の候補をそのまま残す。
            return
        # 「既存位置」「今回選んだ位置」は今回の解析結果で置き換わる。
        # 過去のスナップ時の印を残すと、現在位置と誤認されるため外す。
        base = [c.copy() for c in job.snap_candidates.get((row, col), [])]
        for c in base:
            c.existing = False
            c.chosen = False
        job.snap_candidates[(row, col)] = merge_candidate_lists(
            base, list(candidates or ()))
        if job is self.current_job:
            self.strip.set_boundary_state(
                job.locked, job.snap_candidates, job.excluded)

    def _queue_snap_ui_update(self, job, row, col, t):
        """確定値を短い間隔でまとめて画面へ出すためのバッファ。"""
        if self._snap_ui_job is not job:
            self._snap_ui_pending.clear()
            self._snap_ui_job = job
        self._snap_ui_pending[(row, col)] = t
        if not self._snap_ui_timer.isActive():
            self._snap_ui_timer.start()

    def _flush_snap_ui(self):
        """バッファした確定値をCueTableとFilmStripへ一度に反映する。

        画面全体の再構築（rebuild）はせず、変更されたセルと
        FilmStripのデータだけを更新する。
        """
        self._snap_ui_timer.stop()
        job = self._snap_ui_job
        pending = self._snap_ui_pending
        self._snap_ui_pending = {}
        self._snap_ui_job = None
        if job is None or not pending or job is not self.current_job:
            return
        rows = set()
        self.table.blockSignals(True)
        try:
            for (r, c), t in pending.items():
                if not (0 <= r < self.table.rowCount()):
                    continue
                # 予約後に順序調整で値が変わっていることがあるため、
                # 予約時の値ではなく現在の vals を表示する。
                it = self.table.item(r, c)
                if it is not None:
                    it.setText(fmt(job.vals.get((r, c), t)))
                rows.add(r)
        finally:
            self.table.blockSignals(False)
        for r in rows:
            self.update_len(r)
        self.refresh_strip()
        self._update_sel_info()

    def _clear_snap_ui_pending(self):
        """保留中の確定値更新を破棄する（新しい補正・リセット時）。"""
        self._snap_ui_timer.stop()
        self._snap_ui_pending = {}
        self._snap_ui_job = None

    def on_snapped(self, results, hit):
        job = self._snap_job
        if not self.snapping or job is None:
            return
        # 古いSnapperからの遅延したresultで、現在のJobを書き換えない。
        sender = self.sender()
        if sender is not None and sender is not self.snapper:
            return
        snapper = self.snapper
        cancelled = bool(getattr(snapper, "cancelled_sent", False)
                         or getattr(snapper, "_cancelled", False))
        e = self._snap_e
        p = self._snap_p
        skip = self._snap_skip
        start_row = self._snap_start_row
        preserve_long = self._snap_preserve_long
        scope_label = self._snap_scope_label
        scope_kind = self._snap_scope_kind
        range_keys = set(self._snap_range_keys)
        if scope_kind == "reverify":
            # 局所再検証は、結果をJobへ確定せず適用前プランを作る。
            # キャンセル時も含め、開始前の補正状態を維持する。
            self._flush_snap_ui()
            self.snapping = False
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self._snap_start_row = None
            self._snap_preserve_long = False
            self._snap_scope_label = None
            self._snap_range = None
            self._snap_range_keys = set()
            self.strip.stop_scan()
            self.strip.clear_snap_state()
            self._finish_reverify_result(job, snapper, e, p, skip)
            return
        self._flush_snap_ui()
        self.snapping = False
        self._snap_job = None
        self._snap_e = 0.0
        self._snap_p = 0.0
        self._snap_skip = 0.0
        self._snap_start_row = None
        self._snap_preserve_long = False
        self._snap_scope_label = None
        self._snap_range = None
        self._snap_range_keys = set()
        self.strip.stop_scan()
        self.strip.clear_snap_state()
        # 補正が終わったので、途中経過の解析状態はクリアする。
        # 確定済みの位置そのものは job.vals に残る。
        job.snap_active = None
        job.snap_done = set()

        on_screen = job is self.current_job
        # 補正結果は、Snapper開始時に固定したJobへ必ず書き込む。
        # current_job を参照すると、補正中に別Jobを読み込んだ場合に
        # 結果が別Jobへ混入する。1境界ずつ隣接境界で詰めると、まだ
        # 更新していない隣接境界の古い値に引きずられるため、まず
        # 全結果を書き込んでから順序を保証する。長尺判定・ロゴ固定・
        # 異常判定は、その後の最終値で行う。
        written = []
        for row, col, t in results:
            if scope_kind == "range" and (row, col) not in range_keys:
                # 指定範囲スキャンは範囲内の境界だけを書き換える。
                continue
            if (boundary_is_locked(job, row, col)
                    or boundary_is_excluded(job, row, col)):
                continue
            job.vals[(row, col)] = min(max(float(t), 0.0), job.D)
            written.append((row, col))
        extra_hard = ()
        if scope_kind == "range":
            extra_hard = {key for key in job.vals
                          if key not in range_keys}
        elif start_row is not None:
            extra_hard = {key for key in job.vals
                          if key[0] < start_row
                          or key == (start_row, self.C_S)}
        order_repaired = self._enforce_job_boundary_order(
            job, sync_ui=on_screen, extra_hard=extra_hard)
        if on_screen:
            self.table.blockSignals(True)
            try:
                for row, col in written:
                    if 0 <= row < self.table.rowCount():
                        it = self.table.item(row, col)
                        if it is not None:
                            it.setText(fmt(job.vals[(row, col)]))
            finally:
                self.table.blockSignals(False)
            for row in sorted({row for row, _col in written}):
                self.update_len(row)

        # 長尺設定はユーザーの指定でもある。長尺変更後の部分再検証では
        # 自動判定でフラグを上書きしない。通常の補正（読み込み後）は
        # 従来どおり、検出した話の長さから長尺を判定する。
        longs = []
        long_suspects = []
        if preserve_long:
            longs = [job.episode_label(r) for r in range(job.N) if job.long[r]]
            if on_screen:
                for r in range(job.N):
                    self.update_len(r)
        else:
            # 通常の補正では長尺フラグを検出結果から決め直すため、以降の
            # フラグは自動判定由来になる（ユーザー設定の出所を引き継がない）。
            # ただし中段話のユーザー設定だけは残す。自動判定では中段話を
            # 長尺にできないため、例外として手動で付けた設定を補正の
            # たびに消してしまうと付け直しが必要になる。
            manual_middle = {r for r in job.long_user
                             if not auto_long_allowed(r, job.N)}
            job.long_user.clear()
            job.long_user.update(manual_middle)
            if on_screen:
                self.table.blockSignals(True)
            for r in range(job.N):
                if on_screen:
                    self.update_len(r)
                measured_long = (job.vals.get((r, self.C_E), 0)
                                 - job.vals.get((r, self.C_S), 0)) > e * 1.5
                if r in manual_middle:
                    flag = bool(job.long[r])
                elif r in (getattr(job, "logo_long_rows", None) or ()):
                    # ロゴ間隔で長尺と分かっている話は、終了境界の
                    # 実測が短く出てもフラグを消さない。
                    flag = True
                elif measured_long and auto_long_allowed(r, job.N):
                    flag = True
                else:
                    flag = False
                    if measured_long:
                        # 中段話が長く見えたら長尺ではなく境界ずれ疑い。
                        long_suspects.append(job.episode_label(r))
                job.long[r] = flag
                if on_screen:
                    cell = self.long_cells[r]
                    cb = cell.findChild(AmberCheck)
                    if cb:
                        cb.blockSignals(True)
                        cb.setChecked(flag)
                        cb.blockSignals(False)
                if flag:
                    longs.append(job.episode_label(r))
            if on_screen:
                self.table.blockSignals(False)
        # ロゴで裏付けられた開始位置は、Snapperが確定した値を固定する。
        # ロゴ検出直後の予測値を固定すると、周期ずれを凍結してしまうため。
        logo_locked = self._lock_logo_confirmed_starts(
            job, eligible_keys={(row, col) for row, col, _t in results})
        job.status = "loaded"
        # 診断情報は検出結果とは独立に保存する（UIには表示しない）。
        # FakeSnapperなどdecisionsを持たない実装では何もしない。
        if snapper is not None and hasattr(snapper, "decisions"):
            job.snap_report = list(snapper.decisions)
        # ロゴ対応付けの推定境界と、Snapperの最終結果を診断へ反映する。
        self._update_logo_hypothesis_results(job)
        # Phase 1: 補正結果の異常判定は「報告のみ」。
        # analyze_anomalies は vals / long / manual / locked を変更しない。
        if p <= 0.0:
            # _start_snap を経ないテスト等のフォールバック。
            p = self.period.value() * 60.0
            skip = self.skip.value()
        try:
            job.anomaly_report = analyze_anomalies(
                job, job.snap_report, e, p, skip)
        except Exception as ex:  # noqa: BLE001 - 判定失敗で補正を壊さない
            job.anomaly_report = AnomalyReport(
                global_issues=("analysis_error",),
                global_notes=(
                    f"異常判定を実行できませんでした: {type(ex).__name__}: {ex}",),
                e=float(e or 0.0), p=float(p or 0.0),
                skip=float(skip or 0.0))
        # 補正済み状態・補正箇所数も対象Jobへ保存する（表示中のJobではない）。
        job.snapped = True
        job.snap_hit = hit
        job.snap_scope_start = start_row
        if snapper is not None and hasattr(snapper, "bounds"):
            # 自動検出の対象外にした境界は分母から除く。
            snapper_excluded = set(getattr(snapper, "excluded", None) or ())
            job.snap_scope_total = sum(
                1 for r, c, _t in snapper.bounds
                if (r, c) not in snapper_excluded)
        else:
            job.snap_scope_total = None
        # 安定した予測位置は補正で実際の境界に置き換わったため、
        # 次回以降は現在値を候補として評価すればよい。部分再検証では
        # 対象より前の予測（未処理の長尺変更など）を残す。指定範囲
        # スキャンでは、範囲外の予測位置をそのまま残す。
        if scope_kind == "range":
            job.expected = {k: v for k, v in job.expected.items()
                            if k not in range_keys}
        elif start_row is None:
            job.expected.clear()
        else:
            job.expected = {k: v for k, v in job.expected.items()
                            if k[0] < start_row}
        job.completed_count = 0
        job.progress = 100

        if on_screen:
            self.hide_pending()
            self.snapped = True
            self.snap_hit = hit
            self.completed_count = 0
            self.refresh_strip()
            self.update_specs()
            self._update_sel_info()
            self.progress.setValue(100)
            QTimer.singleShot(350, self.progress.hide)
            jumps = "".join(f" / {job.episode_label(r)}は予測より{d:+.0f}秒ずれていました"
                            for r, d in (snapper.jumps if snapper else []))
            lg = (f" / 長尺と判定: {', '.join(longs)}"
                  if longs and not preserve_long else "")
            if long_suspects and not preserve_long:
                lg += (f" / 長尺とは判定せず境界ずれ疑い: "
                       f"{', '.join(long_suspects)}")
            corrections = (snapper.corrections
                           if snapper is not None
                           and hasattr(snapper, "corrections") else [])
            if corrections:
                worst = max(abs(d) for _r, _c, d in corrections)
                cmp_text = f" / 変更前から{len(corrections)}箇所・最大{worst:.1f}秒調整"
            else:
                cmp_text = ""
            st = snapper.stats if snapper else {"audio": 0, "coarse": 0, "full": 0}
            elapsed = snapper.elapsed if snapper else 0.0
            excluded_here = len(set(
                getattr(snapper, "excluded", None) or ()))
            excl_text = (f" / 除外{excluded_here}箇所" if excluded_here else "")
            order_text = (f" / 順序調整{len(order_repaired)}箇所"
                          if order_repaired else "")
            total = job.snap_scope_total or 0
            if scope_kind == "range":
                scope = scope_label or "指定範囲"
                text = (f"{scope}の{hit}/{total} 箇所を検出しました"
                        f"{cmp_text}{excl_text}{order_text}{jumps}。"
                        "範囲外の境界は変更していません")
            elif start_row is not None:
                if not total:
                    total = max(job.N - start_row, 0) * 2
                scope = scope_label or job.episode_label(start_row)
                text = (f"{scope}以降の{hit}/{total} 箇所を再検証しました"
                        f"{cmp_text}{lg}{order_text}{jumps}。"
                        "▶で前後を確認してください")
            else:
                total = total or job.N * 2
                text = (f"{hit}/{total} 箇所を補正しました{cmp_text}"
                        f"{excl_text}{lg}{order_text}{jumps}。"
                        "▶で前後を確認してください")
            if logo_locked:
                text += f" / ロゴ確定した開始{len(logo_locked)}件を固定"
            report = job.anomaly_report
            if report is not None:
                # 判定の詳細（各話の位置・長さ・候補評価）はツールチップに出す。
                text += f" / {report.summary_text()}"
            needs_review = (report is not None
                            and (report.review_count or report.global_issues))
            if cancelled:
                # 中止時も、確定済みの境界（job.vals）はそのまま保持する。
                # 完了した補正として誤解させない案内にする。
                text = ("境界の補正を中止しました"
                        "（確定済みの境界はそのまま保持しています）")
                needs_review = False
                self.status_text.setToolTip("")
            self.set_status(
                text,
                f"音声{st['audio']}・映像{st['coarse'] + st['full']} / "
                f"{elapsed:.0f}秒",
                "ok" if not (needs_review or cancelled) else "idle")
            if report is not None and not cancelled:
                self.status_text.setToolTip(report.tooltip_text())
        else:
            # 表示中のJob（別Job）のUI・ステータスは変更せず、
            # 補正したJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)
        self._update_lock()
        self.update_chip()
        if on_screen:
            self._sync_job_tab()
        # 現在の補正が終わったので、補正中に追加されたJobの自動補正を開始する。
        self._start_next_queued_snap()
        # 確定した開始位置で、サムネイルとロゴの整合性を更新する。
        if on_screen:
            self._update_thumbnail_checks(job)

    # ---------- split ----------
    def out_dir(self):
        return self.current_job.out_dir

    def open_dir(self):
        if not self.current_job.src:
            return
        d = self.current_job.out_dir
        subprocess.Popen(["xdg-open", str(d if d.exists() else self.current_job.src.parent)])

    def toggle_run(self):
        if self.worker and self.worker.isRunning():
            # 表示中のJobの分割なら中止。別Jobの分割中は開始も中止もできない。
            if self._work_job is None or self._work_job is self.current_job:
                self.worker.cancel()
            else:
                self.set_status("ほかのJobを分割中です。完了までお待ちください", "", "idle")
            return
        if self.running:
            return
        job = self.current_job
        if job.cleanup_state == "done":
            self.set_status("片付け済みのジョブは分割できません", "", "idle")
            return
        # このJobの補正（自動ロゴ検出・Snapper）が実行中・待機中なら、
        # 補正の完了を待たず、中止して分割を優先する（補正をしなくても
        # 分割できるようにするための経路）。
        own_correction = self._job_correction_pending(job)
        if own_correction:
            self._cancel_correction_for_job(job, for_split=True)
            if self._job_correction_pending(job):
                # 実行中の補正は協調的に停止する。停止後に分割を開始する。
                self._split_after_cancel_job = job
                self.set_status(
                    "補正を中止しています。中止後に分割します…", "中止中", "ok")
                self._update_lock()
                return
        if self._other_processing_busy(job):
            if own_correction:
                # このJobの補正は取り消した。ほかのJobの処理が終わり次第
                # 分割を開始する。
                self._split_after_cancel_job = job
                self.set_status(
                    "補正を中止しました。ほかのJobの処理が終わると分割します",
                    "分割待ち", "idle")
                self._update_lock()
                # 待機中の要求だけが残っている場合は、ここで分割を開始できる。
                self._start_next_queued_snap()
                return
            self.set_status(
                "ほかのJobの処理中は分割を開始できません。完了までお待ちください",
                "", "idle")
            return
        self._start_split(job)

    def _start_split(self, job=None):
        """選択した話の分割を開始する。

        補正の中止・排他制御は呼び出し側で済ませている。開始できない
        場合（話が選ばれていない・時刻が不正など）はFalseを返す。
        """
        job = job or self.current_job
        if (self._long_reverify is not None
                and self._long_reverify[0] is job):
            # 分割開始後に境界を変える予約は残さない。
            self._long_reverify = None
            self._long_reverify_timer.stop()
        if (self.running or self.snapping or self._logo_busy()
                or self._cleanup_running
                or (self.snapper is not None and self.snapper.isRunning())):
            self.set_status("処理中は分割を開始できません", "", "idle")
            return False
        jobs = job.get_work_jobs()
        if not jobs:
            self.set_status("分割する話が選択されていません", "", "idle")
            return False
        # Validate job times
        for r in range(job.N):
            if not job.checked[r]:
                continue
            s_, e_ = job.vals.get((r, self.C_S), 0.0), job.vals.get((r, self.C_E), 0.0)
            if e_ <= s_:
                self.set_status(
                    f"{job.episode_label(r)}: 終了が開始より前です",
                    "", "alert")
                return False
            if r + 1 < job.N and job.checked[r + 1]:
                next_s = job.vals.get((r + 1, self.C_S), 0.0)
                if e_ > next_s:
                    self.set_status(
                        f"{job.episode_label(r)} の終了が"
                        f"{job.episode_label(r + 1)} の開始より後です",
                        "", "alert")
                    return False
        job.out_dir.mkdir(exist_ok=True)
        # 実行対象・進捗はJob側へ固定し、表示を切り替えても参照先を変えない。
        job.job_rows = [r for r in range(job.N) if job.checked[r]]
        job.job_index = 0
        job.progress = 0
        self._work_job = job
        job.last_jobs = jobs
        self.running = True
        job.status = "running"
        job.completed_count = 0
        self.hide_pending()
        self.invalidate_result()
        self._update_lock()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.show()
        self._set_progress_visible(True)
        self.strip.set_progress(0.0, job.job_rows)
        self.set_status(f"(1/{len(jobs)}) {jobs[0][2].name}", "0%", "ok")
        self.update_chip()
        self._sync_job_tab()
        # 実際に分割する境界を、完了時の学習イベント用に固定する。
        # 記録の失敗で分割自体を止めない。
        try:
            import logo_learning
            self._split_snapshot = logo_learning.make_split_snapshot(job)
        except Exception:  # noqa: BLE001
            LOG.exception("failed to create split learning snapshot")
            self._split_snapshot = None
        self.worker = Worker(job.src, jobs, not self.noover.isChecked())
        self.worker.progress.connect(self.on_progress)
        self.worker.done.connect(self.on_done)
        self.worker.start()
        return True

    def on_progress(self, pct, text):
        """Workerの進捗を、実行対象Jobへ保存し、表示中の場合だけUIへ反映する。"""
        job = self._work_job
        if job is None or not self.running:
            return
        job.progress = pct
        m = re.match(r"^\((\d+)/(\d+)\)", text)
        if m:
            job.job_index = int(m.group(1))
        if job is not self.current_job:
            # 別Jobを表示中は、表示中の進捗・ステータスを変更しない。
            return
        self.progress.setValue(pct)
        self.progress.show()
        self.set_status(text, f"{pct}%", "ok")
        self.strip.set_progress(pct / 100.0, job.job_rows)
        self.update_chip()

    def on_done(self, text, ok, skip, fail):
        # 保留スナップショットは最初に取り出し、どの経路でも残さない。
        split_snapshot = self._split_snapshot
        self._split_snapshot = None
        # 結果の保存先は実行開始時に固定したJob（current_jobに依存しない）。
        job = self._work_job or self.current_job
        worker = self.worker
        jobs = worker.jobs if worker is not None else []
        self.running = False
        job.last_jobs = jobs
        clean = (worker is not None and not worker.cancelled and fail == 0
                 and ok + skip == len(jobs) == job.N)
        self.last_clean = clean
        job.clean = clean
        # 全話が失敗なく分割できた場合だけ、最終境界を学習イベントへ残す。
        # 一部分割・キャンセル・失敗では記録しない。
        try:
            import logo_learning
            if logo_learning.should_record_final(
                    split_snapshot, job, clean):
                event = logo_learning.build_final_event(split_snapshot)
                logo_learning.append_final_event(event)
        except Exception:  # noqa: BLE001 - 記録失敗で完了処理を止めない
            LOG.exception("failed to record final learning event")
        job.completed_count = ok if text.startswith("完了") else 0
        job.progress = 100 if text.startswith("完了") else 0
        job.status = "completed" if text.startswith("完了") else "loaded"
        on_screen = job is self.current_job
        if on_screen:
            # 表示中のJobの完了・中止だけを画面へ反映する。
            self.progress.setValue(job.progress)
            if not text.startswith("完了"):
                self._set_progress_visible(False)
                self.progress.hide()
                self.strip.clear_progress()
            else:
                self.strip.finish_progress(job.job_rows)
        else:
            # 別Jobを表示中は、その画面の進捗・ステータスを変更せず、
            # 完了したJobのタブ状態だけを更新する。
            self.job_list.update_status(job, job.status)
        self._work_job = None
        self._update_lock()
        if on_screen:
            self.set_status(text, f"{job.title}/ に出力",
                            "ok" if text.startswith("完了") else "idle")
        self.update_chip()
        self._sync_job_tab()
        # Worker終了後に、待機中の自動補正があれば開始する（通常は空）。
        self._start_next_queued_snap()
        try:
            name = job.title or (job.src.name if job.src else "Job")
            subprocess.Popen(["notify-send", f"AT-X Splitter — {name}", text])
        except OSError:
            pass

    # ---------- manual edit / selection ----------
    def preview(self, row, col):
        if not self.current_job.src or row not in range(self.table.rowCount()):
            return
        self.select_row(row)
        pv = self.preview_spin.value()
        t = self.current_job.vals.get((row, col), 0.0)
        subprocess.Popen(["mpv", f"--start={max(0, t - pv):.3f}", f"--length={pv * 2}",
                          "--hwdec=auto", "--osd-level=3", "--osd-fractions", str(self.current_job.src)])

    # ---------- cleanup ----------
    def _cleanup_pending_jobs(self):
        """片付け対象のJob（元動画が登録され、まだ片付けていないJob）。"""
        return [j for j in self.job_manager.all()
                if j.src is not None and j.cleanup_state != "done"]

    @staticmethod
    def _job_label(job):
        """結果表示用のJob名。"""
        if job.title:
            return job.title
        if job.src:
            return job.src.name
        return "不明なジョブ"

    def _cleanup_readiness(self):
        """一括片付けの実行可否と、ボタンに表示する説明を返す。

        current_job は参照せず、JobManagerに登録されている全Jobの状態で
        判定する。全Jobの分割が正常完了していない場合は実行できない。
        """
        if self._cleanup_running:
            return False, "片付け処理中です"
        loaded = [j for j in self.job_manager.all() if j.src is not None]
        if not loaded:
            return False, "片付けるジョブがありません"
        pending = self._cleanup_pending_jobs()
        if not pending:
            return False, "すべてのジョブを片付け済みです"
        # Worker/Snapperの状態フラグとJobの状態で判定する。QThread の終了
        # 直後は isRunning() が一時的に True のままになるため、ここでは
        # 使わない（分割終了直後にボタンが誤って無効にならないようにする）。
        if (self.running or self.snapping or self._snap_queue
                or self._logo_busy() or self._logo_queue):
            return False, "処理中のジョブがあるため実行できません"
        if any(j.status in ("snapping", "reverify", "running", "snap_pending")
               for j in pending):
            return False, "処理中のジョブがあるため実行できません"
        if any(getattr(j, "reverify_plan", None) is not None for j in pending):
            return False, "再検証結果が未確認のジョブがあります"
        if any(not j.clean or not j.last_jobs for j in pending):
            return False, "全話の分割が完了していないジョブがあります"
        return True, f"{len(pending)}件のジョブをまとめて片付けられます"

    def _refresh_cleanup_state(self):
        """一括片付けボタンの有効・無効と注記をJobの状態から更新する。"""
        ready, note = self._cleanup_readiness()
        self.cleanup_btn.setEnabled(ready)
        self.cleanup_note.setText(note)

    def _validate_cleanup_job(self, job):
        """1件のJobの分割結果を検証し、移動計画を返す。

        Returns:
            (moves, error): moves は [(出力Path, 移動先Path), ...]。
            検証に失敗した場合は moves=None と理由を返す。
        """
        if job.src is None or not job.last_jobs:
            return None, "分割結果がありません"
        dst_dir = job.src.parent
        moves = []
        seen = set()
        for s_, e_, out in job.last_jobs:
            if not out.exists() or out.stat().st_size == 0:
                return None, f"出力が見つかりません: {out.name}"
            try:
                if abs(probe(out) - (e_ - s_)) > 10:
                    return None, f"{out.name} の長さが想定と違います"
            except Exception:
                return None, f"{out.name} を読み取れません"
            dst = dst_dir / out.name
            if dst in seen:
                return None, f"移動先の名前が重複しています: {out.name}"
            if dst.exists():
                return None, f"移動先に同名のファイルがあるため中止: {out.name}"
            seen.add(dst)
            moves.append((out, dst))
        return moves, ""

    def _execute_cleanup_job(self, job, moves):
        """1件のJobの分割ファイルを移動し、成功時のみ元動画をゴミ箱へ移す。

        ほかのJobの結果に影響しないよう、例外は呼び出し側へ漏らさず
        Job単位の結果として返す。
        """
        moved = 0
        try:
            for out, dst in moves:
                shutil.move(str(out), str(dst))
                moved += 1
        except Exception as ex:
            return False, f"{moved}/{len(moves)}件の移動に失敗: {ex}"
        try:
            out_dir = job.out_dir
            if out_dir.exists() and not any(out_dir.iterdir()):
                out_dir.rmdir()
        except OSError:
            pass
        try:
            src = job.src
            if not src.exists():
                return True, f"{moved}件移動しました（元動画は既に存在しません）"
            trashed = QFile(str(src)).moveToTrash()
        except Exception as ex:
            return False, f"{moved}件移動しましたが、元動画を削除できません: {ex}"
        if not trashed:
            return False, (f"{moved}件移動しましたが、元動画をゴミ箱へ移せませんでした"
                           "（元動画は残しました）")
        return True, f"{moved}件移動し、元動画をゴミ箱へ入れました"

    @staticmethod
    def _record_precheck_results(results):
        """事前確認で失敗したJobの結果をJobへ記録する。"""
        for r in results:
            r["job"].cleanup_state = "failed"
            r["job"].cleanup_message = r["message"]

    def _show_cleanup_results(self, results):
        """全ジョブの片付け結果を、成功・失敗を区別して表示する。"""
        ok = [r for r in results if r["ok"]]
        ng = [r for r in results if not r["ok"]]
        lines = ["【成功】"]
        if ok:
            lines.extend(f"・{self._job_label(r['job'])}: {r['message']}" for r in ok)
        else:
            lines.append("・なし")
        lines.append("")
        lines.append("【失敗】")
        if ng:
            lines.extend(f"・{self._job_label(r['job'])}: {r['message']}" for r in ng)
        else:
            lines.append("・なし")
        dlg = ConfirmDialog(self, "片付け結果",
                            f"成功 {len(ok)}件 / 失敗 {len(ng)}件",
                            "\n".join(lines), confirm="閉じる")
        dlg.cancel_btn.hide()
        dlg.exec()

    def move_and_delete(self):
        """JobManagerに登録されている全ジョブを対象に片付けを行う。

        表示中のJob（current_job）は対象の決定に使用しない。対象は開始時に
        固定し、1件の失敗で残りの結果が失われないようJob単位で処理する。
        """
        if self._cleanup_running:
            self.set_status("片付け処理は実行中です", "", "idle")
            return
        ready, note = self._cleanup_readiness()
        if not ready:
            self.set_status(note, "", "idle")
            self._refresh_cleanup_state()
            return

        targets = self._cleanup_pending_jobs()
        results = []
        self._cleanup_running = True
        try:
            self._update_lock()
            validated = []
            planned = {}
            for job in targets:
                try:
                    moves, error = self._validate_cleanup_job(job)
                except Exception as ex:
                    moves, error = None, f"事前確認に失敗: {ex}"
                if moves is None:
                    results.append({"job": job, "ok": False, "message": error})
                    continue
                conflict = ""
                for _out, dst in moves:
                    if dst in planned:
                        conflict = f"移動先が他のジョブと重複しています: {dst.name}"
                        break
                if conflict:
                    results.append({"job": job, "ok": False, "message": conflict})
                    continue
                for _out, dst in moves:
                    planned[dst] = job
                validated.append((job, moves))

            if validated:
                total_moves = sum(len(m) for _, m in validated)
                moves_ui = [(str(out), str(dst))
                            for _, moves in validated for out, dst in moves]
                deletes_ui = [(str(job.src), "ゴミ箱へ") for job, _ in validated]
                extra = ""
                if results:
                    extra = (f"{len(results)}件のジョブは事前確認で失敗したため、"
                             "今回の移動・削除の対象外です。")
                dlg = ConfirmDialog(
                    self, "全ジョブの元動画を片づけますか？",
                    f"{len(validated)}件のジョブの分割ファイル{total_moves}個を録画フォルダへ移し、"
                    f"元動画{len(validated)}個をゴミ箱へ入れます。",
                    "", note=extra, moves=moves_ui, deletes=deletes_ui)
                if dlg.exec() != QDialog.Accepted:
                    self.set_status("片付けを中止しました", "", "idle")
                    return
                self._record_precheck_results(results)
                for job, moves in validated:
                    try:
                        ok, message = self._execute_cleanup_job(job, moves)
                    except Exception as ex:
                        ok, message = False, f"予期しないエラー: {ex}"
                    job.cleanup_state = "done" if ok else "failed"
                    job.cleanup_message = message
                    results.append({"job": job, "ok": ok, "message": message})
            else:
                # 移動できるJobがない場合も、事前確認の失敗結果を記録する。
                self._record_precheck_results(results)
        finally:
            self._cleanup_running = False
            self._update_lock()

        self.last_cleanup_results = results
        ok_n = sum(1 for r in results if r["ok"])
        ng_n = len(results) - ok_n
        self.set_status(f"片付け完了: 成功 {ok_n}件 / 失敗 {ng_n}件",
                        f"{len(results)}件のジョブ",
                        "ok" if ng_n == 0 else "alert")
        self._show_cleanup_results(results)

    def _reset_to_empty(self, note=""):
        # Reset the Job's data in place while preserving its identity, its ID,
        # and its registration in JobManager. The Job must not be removed or
        # have its ID cleared here, or references held by JobManager (and the
        # job list) would be lost.
        job = self.current_job
        # このJobが補正待ちなら、リセット後に実行されないようキューから外す。
        self._remove_queued_snap(job)
        # 自動ロゴ検出の待機・実行も、このJobが対象なら中止する。
        self._remove_queued_auto_logo(job)
        if self._logo_skip_auto_snap_job is job:
            self._logo_skip_auto_snap_job = None
        if self._split_after_cancel_job is job:
            self._split_after_cancel_job = None
        if self._logo_job is job:
            if self.logo_thread is not None and self.logo_thread.isRunning():
                self.logo_thread.requestInterruption()
            self._logo_auto = False
            self._logo_snap_e = 0.0
        self._clear_snap_ui_pending()

        job.src = None
        job.title = ""
        job.season = 1
        job.first = 1
        job.N = 1
        job.D = 0.0
        job.checked = [True]
        job.long = [False]
        job.vals = {}
        job.expected = {}
        job.manual = set()
        job.locked = set()
        job.excluded = set()
        job.scan_range = None
        job.snap_candidates = {}
        job.status = "empty"
        job.last_jobs = []
        job.clean = False
        job.cleanup_state = "pending"
        job.cleanup_message = ""
        job.snapped = False
        job.snap_hit = 0
        job.snap_done = set()
        job.snap_active = None
        job.snap_scope_start = None
        job.snap_scope_total = None
        job.snap_report = []
        job.snap_profile = None
        job.logo_scan_state = "none"
        job.logo_scan_info = {}
        job.logo_occurrences = []
        job.logo_hypotheses = {}
        job.logo_confirmed_starts = {}
        job.thumbnail_checks = {}
        job.thumbnail_probe_results = {}
        job.thumbnail_probe_done = set()
        job.long_user = set()
        job.anomaly_report = None
        job.reverify_plan = None
        job.completed_count = 0
        job.progress = 0
        job.job_rows = []
        job.job_index = 0
        if self._long_reverify is not None and self._long_reverify[0] is job:
            self._long_reverify = None
            self._long_reverify_timer.stop()

        self.table.clearContents()
        self.table.setRowCount(0)
        self.check_cells = []
        self.long_cells = []
        self.pending = None
        self.completed_count = 0
        self.snapped = False
        self.snap_hit = 0
        # 実行中処理の状態は、対象がこのJobのときだけ解除する。
        # ほかのJobの補正・分割中にこのJobをリセットしても継続させる。
        if self._snap_job is job:
            self._snap_job = None
            self._snap_e = 0.0
            self._snap_p = 0.0
            self._snap_skip = 0.0
            self.snapping = False
            self._clear_reverify_run_state()
            if self.snapper is not None and self.snapper.isRunning():
                self.snapper.requestCancel()
        if self._work_job is job:
            self._work_job = None
            self.running = False
        self.last_jobs = None
        self.last_clean = False
        self.chip.hide()
        self.empty_page.set_error("")
        self.stack.setCurrentWidget(self.empty_page)
        self.progress.hide()
        self.strip.clear_snap_state()
        # リセットしたJobのサムネイル取得・追加調査を止め、表示も残さない。
        self._abort_thumbnail_probes()
        self.thumbs.clear()
        self.setWindowTitle(f"AT-X Splitter {VERSION}")
        self.set_empty_note(note or "mp4 / mkv / ts　ドラッグ＆ドロップ対応")
        self._refresh_job_list()
        # リセットで実行中スレッドが解放された場合に備え、待機中の補正を進める。
        self._start_next_queued_snap()

    def set_empty_note(self, text):
        # DropCard の注記行を一時的なメッセージに使う
        note = self.empty_page.card.findChildren(QLabel, "emptyNote")
        if note:
            note[0].setText(text)

    def confirm(self, title, body, target, confirm="実行"):
        dlg = ConfirmDialog(self, title, body, target, confirm=confirm)
        return dlg.exec() == QDialog.Accepted

    def show_about(self):
        """バージョン情報と著作権情報を表示するダイアログ"""
        dlg = QDialog(self)
        dlg.setWindowTitle("About")
        dlg.setModal(True)
        dlg.setFixedSize(360, 240)
        dlg.setAccessibleName("バージョン情報ダイアログ")
        dlg.setAccessibleDescription("アプリケーションのバージョン情報と著作権情報を表示します")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(12)

        # タイトル
        title = QLabel("AT-X Splitter")
        title.setFont(ui_font(16, QFont.Weight.DemiBold))
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("aboutTitle")
        title.setAccessibleName("ブランド名")
        lay.addWidget(title)

        # バージョン
        ver = QLabel(f"{VERSION}")
        ver.setFont(mono_font(11))
        ver.setAlignment(Qt.AlignCenter)
        ver.setObjectName("aboutVersion")
        ver.setAccessibleName("バージョン")
        lay.addWidget(ver)

        # 説明
        desc = QLabel("連結録画のアニメを自動的に分割するツール\nffmpeg + mpv / PySide6 製")
        desc.setWordWrap(True)
        desc.setAlignment(Qt.AlignCenter)
        desc.setAccessibleName("アプリケーションの説明")
        lay.addWidget(desc)

        # 著作権
        copyright = QLabel("© 2026 massango")
        copyright.setAlignment(Qt.AlignCenter)
        copyright.setAccessibleName("著作権情報")
        lay.addWidget(copyright, stretch=1)

        dlg.setLayout(lay)
        dlg.exec()

    def closeEvent(self, e):
        """安全な終了処理"""
        # 既に終了処理中なら無視
        if self._is_shutting_down:
            e.ignore()
            return
        self._is_shutting_down = True
        # 長尺変更後の再検証予約と、画面更新の保留分を破棄する。
        self._long_reverify = None
        self._long_reverify_timer.stop()
        self._snap_ui_timer.stop()
        # 待機中の自動ロゴ検出・自動補正は開始しない（終了処理を優先）。
        self._logo_queue.clear()
        self._logo_skip_auto_snap_job = None
        self._split_after_cancel_job = None

        # 新しい処理を開始できないようにロック
        self._update_lock()

        # Workerの中止要求
        if self.worker and self.worker.isRunning():
            self.set_status("中止を開始しています…", "", "ok")
            self.worker.cancel()
            if not self.worker.wait(4000):  # 4秒待機
                # Workerのcancel()は内部でterminate/killを行う
                pass

        # Snapperの中止要求（協調的停止 + プロセスのterminate）
        if self.snapper and self.snapper.isRunning():
            self.set_status("境界検出の中止を開始しています…", "", "ok")
            self.snapper.requestCancel()  # これで内部のプロセスもterminateされる
            if not self.snapper.wait(6000):  # 6秒待機（プロセスのクリーンアップに少し余裕）
                # 協調的停止が不十分だった場合
                # Snapperのrun()内で_stop_all_processes()が呼ばれるので、
                # ここでは単なる報告に留める
                pass

        # AT-Xロゴ検出の中止要求（ffmpegは中止要求後0.2秒以内に停止する）
        if self.logo_thread is not None and self.logo_thread.isRunning():
            self.set_status("AT-Xロゴ検出の中止を開始しています…", "", "ok")
            self.logo_thread.requestInterruption()
            self.logo_thread.wait(5000)

        # サムネイル周辺の追加調査も中止する（待機中の予約は破棄する）。
        self._abort_thumbnail_probes(wait=5.0)

        # すべてのスレッドが終了したか確認
        if self.worker and self.worker.isRunning():
            self.set_status("Workerが終了できませんでした", "", "alert")
        if self.snapper and self.snapper.isRunning():
            self.set_status("Snapperが終了できませんでした", "", "alert")
        if self.logo_thread is not None and self.logo_thread.isRunning():
            self.set_status("AT-Xロゴ検出が終了できませんでした", "", "alert")
        probe_running = (self._thumb_probe_thread is not None
                         and self._thumb_probe_thread.isRunning())
        if probe_running:
            self.set_status("サムネイル周辺の追加調査が終了できませんでした",
                            "", "alert")

        # スレッドがまだ走っていれば、強制的に終了はせずウィンドウは閉じない
        if (self.worker and self.worker.isRunning()) or \
           (self.snapper and self.snapper.isRunning()) or \
           (self.logo_thread is not None and self.logo_thread.isRunning()) or \
           probe_running:
            self._is_shutting_down = False
            e.ignore()
            return

        # サムネイル取得スレッドとffmpegを止める。
        self.thumbs.shutdown()

        # クリーンな終了
        super().closeEvent(e)


def main():
    import signal

    # ロゴ検出の自動実行・評価への寄与を確認したい場合は、環境変数
    # ATX_LOG_LEVEL=INFO（または DEBUG）で標準エラーへログを出す。
    log_level = os.environ.get("ATX_LOG_LEVEL", "").strip().upper()
    if log_level:
        logging.basicConfig(
            level=getattr(logging, log_level, logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # シグナルハンドラ用のコンテナ（クロージャーのため）
    sigint_window = [None]
    sigint_app = [None]

    def handle_sigint(signum, frame):
        """SIGINT（Ctrl+C）を遅延処理としてキューに入れる"""
        # 信号ハンドラ内ではQt処理を直接行わない
        # メインスレッドのイベントループで処理させるため timer をセット
        app = sigint_app[0]
        win = sigint_window[0]
        if app and win:
            QTimer.singleShot(0, lambda: win.close() if not win._is_shutting_down else None)

    app = QApplication(sys.argv)
    sigint_app[0] = app
    app.setStyle("Fusion")
    load_fonts()
    app.setFont(ui_font(13))
    apply_theme_palette(load_theme_pref())
    app.setStyleSheet(build_qss())
    app.setPalette(build_palette())

    w = Win()
    sigint_window[0] = w
    w.show()
    if len(sys.argv) > 1:
        w.load(Path(sys.argv[1]))

    # SIGINTハンドラの設定（ウィンドウ作成後）
    signal.signal(signal.SIGINT, handle_sigint)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
