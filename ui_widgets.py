#!/usr/bin/env python3
"""AT-X Splitterの再利用UIウィジェット。

フィルム帯、開始サムネイル帯、Jobタブ、確認ダイアログなど、
メインウィンドウから独立して描画・入力を担当する部品を置く。
"""

from __future__ import annotations

import html
import math
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QStyle,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QTableWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import theme
from boundary_candidates import BoundaryCandidate, adjacent_candidate
from job import Job, format_episode_number
from theme import DEFAULT_THEME, THEMES, mono_font, qcol, repolish, ui_font
from thumbnail_service import (
    THUMB_CACHE_LIMIT,
    THUMB_LOGO_CACHE_LIMIT,
    THUMB_MAX_WORKERS,
    THUMB_SNAP_WORKERS,
    ThumbnailService,
    thumbnail_fetch_time,
    thumbnail_key,
)
from time_utils import fmt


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
    p.setPen(QPen(QColor(color or theme.COL["faint"]), 1.0))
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
        line = QColor(theme.COL["line_strong"])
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
        p.setBrush(QColor(theme.COL["mute"]))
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
            p.setBrush(QColor(theme.COL["frame"]))
            p.setPen(QPen(qcol("line_strong"), 1))
            p.drawRect(r)
        elif self.kind == "gap":
            p.setBrush(QColor(theme.COL["film"]))
            p.setPen(QPen(qcol("line_soft"), 1))
            p.drawRect(r)
            p.setClipRect(r)
            p.setPen(QPen(qcol("film_ink", 40), 1))
            for x in range(-6, 16, 4):
                p.drawLine(QPointF(x, 9), QPointF(x + 9, 0))
        elif self.kind == "lock":
            p.setBrush(QColor(theme.COL["film"]))
            p.setPen(QPen(qcol("line_soft"), 1))
            p.drawRect(r)
            p.setPen(QPen(qcol("mute"), 1.4))
            p.drawLine(QPointF(4.5, 2.5), QPointF(4.5, 6.5))
            p.drawLine(QPointF(7.5, 2.5), QPointF(7.5, 6.5))
        elif self.kind == "exclude":
            p.setBrush(QColor(theme.COL["film"]))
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
            painter.setBrush(QColor(theme.COL["panel"]))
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
        self._color = QColor(color or theme.COL["dim"])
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
            "左右キーで選択中の話の終了位置を前後の候補へ移動できます。"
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
                        + ("\n左右キーで終了位置を前後の候補へ移動"
                           if col == 4 else "")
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

    def _move_selected_end_to_adjacent_candidate(self, direction):
        """選択中の話の終了位置を前後の吸着候補へ移動する。"""
        if not self.editable or not (0 <= self.selected < len(self.cuts)):
            return False
        row = self.selected
        col = 4
        if self._boundary_is_locked(row, col):
            self.boundary_drag_refused.emit(row, col)
            return True
        current = self.cuts[row][1]
        cand = adjacent_candidate(
            self._candidate_pool(row, col), current, direction,
            eps=self.CANDIDATE_EPS)
        if cand is None:
            return False
        self.boundary_moved.emit(
            row, col, float(cand.pos), self._candidate_label(row, col, cand))
        return True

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
        # 開始はロゴでほぼ確定するため、左右キーは選択話の終了位置を
        # 前後の吸着候補へ送る操作に使う。話の選択移動はHome/Endと
        # 表側の上下キーに任せる。
        if e.key() in (Qt.Key_Left, Qt.Key_Right):
            self._move_selected_end_to_adjacent_candidate(
                -1 if e.key() == Qt.Key_Left else 1)
            e.accept()
            return
        row = self.selected if self.selected >= 0 else 0
        if e.key() == Qt.Key_Home:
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
        p.fillRect(film, QColor(theme.COL["film"]))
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
            p.fillRect(r, QColor(theme.COL["film"]))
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
            fill = qcol("amber", 33) if selected else QColor(theme.COL["frame"])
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
            elif col == 4:
                # 終了境界は左右キー・ドラッグの主対象なので実線で出す。
                p.setPen(QPen(qcol("amber"), 1.6, Qt.SolidLine))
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
            pc = QColor(theme.COL["bone"])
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
                pc = QColor(theme.COL["mute"])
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

    def __init__(self, parent=None, kind="start"):
        super().__init__(parent)
        self.kind = kind
        self.position_label = "終了位置" if kind == "end" else "開始位置"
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
        if self.kind == "end":
            return max(0.0, round(float(self.time) - 2.0, 3))
        return thumbnail_fetch_time(self.time)

    @property
    def state(self):
        return self._state

    @property
    def image_key(self):
        return self._image_key

    def _refresh_meta(self):
        tip = f"{self.label} の{self.position_label} {fmt(self.time)}"
        tip += f"\n取得位置 {fmt(self.fetch_time)}"
        if self._state == self._FAILED:
            tip += "\nサムネイルを取得できませんでした"
            if self._error:
                tip += f"\n{self._error}"
        elif self._state == self._LOADING:
            tip += "\nサムネイルを取得しています…"
        elif self._state == self._WAITING:
            tip += f"\n{self.position_label}の確定を待っています…"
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
        self.setAccessibleName(f"{self.label} の{self.position_label}")
        desc = (f"{self.label} の{self.position_label} {fmt(self.time)}、"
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

    def __init__(self, parent=None, service=None, kind="start"):
        super().__init__(parent)
        self.kind = kind
        self.position_label = "終了位置" if kind == "end" else "開始位置"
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
        title = QLabel(self.position_label)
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
        self.setAccessibleName(f"{self.position_label}のサムネイル")
        self.setAccessibleDescription(
            f"各話の{self.position_label}付近のフレームを"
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
            fetch_time = (max(0.0, round(float(t) - 2.0, 3)) if self.kind == "end" else thumbnail_fetch_time(t))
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
        if self.kind != "start" or result is None:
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
            item = StartThumbItem(self._container, kind=self.kind)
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

        title = ElidedLabel(Qt.ElideRight, theme.COL["dim"])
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
            tab._title.set_color(theme.COL["bone"] if is_current else theme.COL["dim"])

    def refresh_theme(self):
        """テーマ切り替え時に、QSSでは変わらないタブの題名色を更新する。"""
        for tab in self._tabs:
            is_current = bool(tab.property("current"))
            tab._title.set_color(theme.COL["bone"] if is_current else theme.COL["dim"])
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
                f'<span style="color:{theme.COL["amber"]}; font-weight:600;">'
                f'移動するファイル（{len(moves)}件）</span></p>'
            )
            for src, dst in moves:
                parts.append(
                    '<div style="margin:3px 0;">'
                    f'<span style="color:{theme.COL["dim"]};">{html.escape(src)}</span>'
                    f'<span style="color:{theme.COL["mute"]};"> &nbsp;→&nbsp; </span>'
                    f'<span style="color:{theme.COL["bone"]};">{html.escape(dst)}</span>'
                    '</div>'
                )
        if deletes:
            if parts:
                parts.append(
                    '<div style="margin:12px 0 8px 0; border-top:1px solid '
                    f'{theme.COL["line"]};"></div>'
                )
            parts.append(
                '<p style="margin:0 0 6px 0;">'
                f'<span style="color:{theme.COL["red"]}; font-weight:600;">'
                '削除するファイル（元動画）</span></p>'
            )
            for path, label in deletes:
                parts.append(
                    '<div style="margin:3px 0;">'
                    f'<span style="color:{theme.COL["bone"]};">{html.escape(path)}</span>'
                    f'<span style="color:{theme.COL["mute"]};">'
                    f' &nbsp;（{html.escape(label)}）</span>'
                    '</div>'
                )
        box.setHtml(
            '<div style="font-family:\'' + theme.MONO_FONT + '\'; font-size:12.5px; line-height:1.45;">'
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
        p.fillRect(self.rect(), QColor(theme.COL["scrim"]))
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
        # ロゴ参照画像が無い初回だけ、作成への案内を出す。
        self.logo_ref_note = QLabel(
            "AT-Xロゴ検出に使う参照画像が未設定です。"
            "自分の録画から作成できます。")
        self.logo_ref_note.setObjectName("emptyDesc")
        self.logo_ref_note.setAlignment(Qt.AlignCenter)
        self.logo_ref_note.setWordWrap(True)
        self.logo_ref_note.setMaximumWidth(760)
        self.logo_ref_note.setMinimumHeight(38)
        self.logo_ref_note.hide()
        lay.addSpacing(12)
        lay.addWidget(self.logo_ref_note, 0, Qt.AlignHCenter)
        self.logo_ref_btn = QPushButton("ロゴ参照画像を作成")
        self.logo_ref_btn.setObjectName("chooseBtn")
        self.logo_ref_btn.setFixedHeight(36)
        self.logo_ref_btn.setMinimumWidth(190)
        self.logo_ref_btn.setCursor(Qt.PointingHandCursor)
        self.logo_ref_btn.hide()
        lay.addSpacing(8)
        lay.addWidget(self.logo_ref_btn, 0, Qt.AlignHCenter)
        lay.addStretch(1)

    def set_logo_ref_missing(self, missing):
        self.logo_ref_note.setVisible(bool(missing))
        self.logo_ref_btn.setVisible(bool(missing))

    def set_drag_active(self, on):
        self.card.set_drag_active(on)

    def set_error(self, text):
        self.error.setText(text)
        self.error.setVisible(bool(text))


# ---------------------------------------------------------------- main window
