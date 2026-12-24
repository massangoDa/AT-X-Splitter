#!/usr/bin/env python3
"""配色テーマ、フォント、QSS、Qtパレット。

現在の配色は COL に保持する。テーマ切り替えでは辞書を空にせず、
辞書そのものを差し替える。描画中のコードが古い辞書を持っていても、
空・部分的な配色を見ないためである。利用側は ``theme.COL`` のように
モジュール経由で参照し、差し替え後の辞書を見ること。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette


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

QFrame#detailBar { background: @ACCENT_BG@; border-bottom: 1px solid @ACCENT_BORDER@; }
QPlainTextEdit#detailPanel { background: @PANEL@; border: 1px solid @ACCENT_BORDER@; color: @BONE@; selection-background-color: @SEL@; }
QTabWidget#detailTabs::pane { border: 1px solid @ACCENT_BORDER@; background: @PANEL@; }
QTabBar::tab { background: @PANEL@; color: @DIM@; border: 1px solid @LINE@; padding: 6px 14px; }
QTabBar::tab:selected { background: @ACCENT_BG@; color: @BONE@; border-color: @ACCENT_BORDER@; }
QLabel#detailSummary { color: @BONE@; font-size: 13px; line-height: 1.6; }
QPushButton#detailOpBtn { background: transparent; border: 1px solid @LINE@; color: @DIM@; border-radius: 3px; font-size: 10px; text-align: center; padding: 0 8px; }
QPushButton#detailOpBtn:hover { border-color: @ACCENT_LINE@; background: @ACCENT_BG@; color: @BONE@; }
QPushButton#detailOpBtn:disabled { color: @FAINT@; border-color: @LINE_SOFT@; }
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
