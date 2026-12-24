#!/usr/bin/env python3
"""ロゴ参照画像の案内付き作成ダイアログ。

参照画像（atx_logo.png）は放送映像から切り出した画像のため配布せず、
各自の録画から作る。録画と、AT-Xロゴが中央に大きく表示されている
時刻を指定してもらい、フレームをプレビューと構造判定で確認してから
保存する。候補を自動で探す機能は持たない。

Winクラスへmixinとして組み込まれる。単独では使わず、状態はWinの
属性を共有する。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PySide6.QtCore import (
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from logo_detection import (
    default_ref_path,
    extract_reference_frame,
    logo_ref_exists,
    save_reference_frame,
)
from theme import repolish
from time_utils import fmt, parse


class _FrameExtractThread(QThread):
    """ffmpegでのフレーム抽出をGUIスレッド外で行う。"""

    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, src, t, dest, parent=None):
        super().__init__(parent)
        self._src = src
        self._t = t
        self._dest = dest

    def run(self):
        try:
            self.done.emit(
                extract_reference_frame(self._src, self._t, self._dest))
        except Exception as ex:  # noqa: BLE001 - ダイアログへ理由を返す
            self.failed.emit(f"{type(ex).__name__}: {ex}")


class LogoRefDialog(QDialog):
    """録画と時刻を指定してロゴ参照画像を作成するダイアログ。"""

    def __init__(self, parent=None, initial_src="", initial_time=2.0):
        super().__init__(parent)
        self.setWindowTitle("ロゴ参照画像を作成")
        self.setModal(True)
        self.setMinimumSize(700, 760)
        self.saved_path = None
        self._dest = default_ref_path()
        self._thread = None
        self._preview_key = None      # (録画パス, 時刻) 確認済みの組み合わせ
        self._analysis = None
        self._warn_confirmed = False
        fd, self._preview_path = tempfile.mkstemp(
            prefix="atx-logo-ref-", suffix=".png")
        os.close(fd)
        os.remove(self._preview_path)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(10)

        title = QLabel("ロゴ参照画像を作成")
        title.setObjectName("dlgTitle")
        lay.addWidget(title)

        body = QLabel(
            "ロゴ検出に使う参照画像は配布していないため、自分の録画から"
            "作成します。AT-Xロゴが画面中央に大きく表示されている"
            "フレームの時刻を指定してください。各話の開始直前、ロゴが"
            "完全に出そろった瞬間が目安です。アニメーションの途中や、"
            "右下の小さなウォーターマークは使えません。")
        body.setObjectName("dlgBody")
        body.setWordWrap(True)
        lay.addWidget(body)

        file_row = QHBoxLayout()
        file_row.setSpacing(8)
        file_cap = QLabel("録画")
        file_cap.setObjectName("fieldCaption")
        file_row.addWidget(file_cap)
        self.src_edit = QLineEdit(str(initial_src or ""))
        self.src_edit.setPlaceholderText("AT-Xロゴが映っている録画ファイル")
        self.src_edit.setAccessibleName("録画ファイル")
        file_row.addWidget(self.src_edit, 1)
        choose_btn = QPushButton("選択")
        choose_btn.setObjectName("reverifyBtn")
        choose_btn.setFixedHeight(30)
        choose_btn.setCursor(Qt.PointingHandCursor)
        choose_btn.clicked.connect(self._choose_src)
        file_row.addWidget(choose_btn)
        lay.addLayout(file_row)

        time_row = QHBoxLayout()
        time_row.setSpacing(8)
        time_cap = QLabel("時刻")
        time_cap.setObjectName("fieldCaption")
        time_row.addWidget(time_cap)
        self.time_edit = QLineEdit(fmt(max(0.0, float(initial_time))))
        self.time_edit.setFixedWidth(110)
        self.time_edit.setAlignment(Qt.AlignCenter)
        self.time_edit.setAccessibleName("ロゴが表示されている時刻")
        time_row.addWidget(self.time_edit)
        for delta in (-5.0, -1.0, 1.0, 5.0):
            btn = QPushButton(f"{delta:+.0f}秒")
            btn.setObjectName("reverifyBtn")
            btn.setFixedHeight(30)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(
                lambda _checked=False, d=delta: self._shift_time(d))
            time_row.addWidget(btn)
        time_row.addStretch(1)
        self.preview_btn = QPushButton("フレームを確認")
        self.preview_btn.setObjectName("snapBtn")
        self.preview_btn.setFixedHeight(32)
        self.preview_btn.setCursor(Qt.PointingHandCursor)
        self.preview_btn.clicked.connect(self._start_preview)
        time_row.addWidget(self.preview_btn)
        lay.addLayout(time_row)

        self.preview_label = QLabel(
            "「フレームを確認」を押すと、指定時刻の画面がここに表示されます")
        self.preview_label.setObjectName("dlgNote")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setFixedHeight(360)
        lay.addWidget(self.preview_label)

        self.analysis_label = QLabel("")
        self.analysis_label.setObjectName("dlgBody")
        self.analysis_label.setWordWrap(True)
        self.analysis_label.setMinimumHeight(42)
        lay.addWidget(self.analysis_label)

        dest_note = QLabel(
            f"保存先: {self._dest}"
            + ("（既存の参照画像を上書きします）"
               if logo_ref_exists(self._dest) else ""))
        dest_note.setObjectName("dlgNote")
        dest_note.setWordWrap(True)
        dest_note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(dest_note)

        row = QHBoxLayout()
        row.setSpacing(9)
        row.addStretch(1)
        cancel_btn = QPushButton("やめる")
        cancel_btn.setObjectName("dlgCancel")
        cancel_btn.setFixedHeight(36)
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(cancel_btn)
        self.save_btn = QPushButton("このフレームを保存")
        self.save_btn.setObjectName("snapBtn")
        self.save_btn.setFixedHeight(36)
        self.save_btn.setCursor(Qt.PointingHandCursor)
        self.save_btn.setEnabled(False)
        self.save_btn.clicked.connect(self._save)
        row.addWidget(self.save_btn)
        lay.addLayout(row)

        self.src_edit.textChanged.connect(self._invalidate_preview)
        self.time_edit.textChanged.connect(self._invalidate_preview)

    # ---------- 入力 ----------
    def _choose_src(self):
        start = self.src_edit.text().strip()
        start_dir = str(Path(start).parent) if start else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, "AT-Xロゴが映っている録画を選ぶ", start_dir,
            "動画 (*.mp4 *.mkv *.ts *.m2ts *.mov *.avi);;"
            "すべてのファイル (*)")
        if path:
            self.src_edit.setText(path)

    def _current_time(self):
        return parse(self.time_edit.text())

    def _shift_time(self, delta):
        try:
            t = self._current_time()
        except (ValueError, IndexError):
            t = 0.0
        self.time_edit.setText(fmt(max(0.0, t + delta)))

    def _invalidate_preview(self, *_args):
        # 確認したフレームと入力がずれたら、そのまま保存させない。
        self._preview_key = None
        self._analysis = None
        self._warn_confirmed = False
        self.save_btn.setEnabled(False)

    # ---------- プレビュー ----------
    def _start_preview(self):
        if self._thread is not None and self._thread.isRunning():
            return
        src = self.src_edit.text().strip()
        if not src:
            self.analysis_label.setText("録画ファイルを指定してください。")
            return
        try:
            t = self._current_time()
        except (ValueError, IndexError):
            self.analysis_label.setText(
                "時刻は 00:00:05.000 のような形式で指定してください。")
            return
        if t < 0:
            self.analysis_label.setText("時刻は0以上で指定してください。")
            return
        self.preview_btn.setEnabled(False)
        self.save_btn.setEnabled(False)
        self.analysis_label.setText("フレームを取り出しています…")
        self._pending_key = (src, t)
        self._thread = _FrameExtractThread(
            src, t, self._preview_path, parent=self)
        self._thread.done.connect(self._on_preview_done)
        self._thread.failed.connect(self._on_preview_failed)
        self._thread.finished.connect(
            lambda: self.preview_btn.setEnabled(True))
        self._thread.start()

    def _on_preview_done(self, result):
        self._preview_key = self._pending_key
        self._analysis = result
        self._warn_confirmed = False
        pixmap = QPixmap(self._preview_path)
        if not pixmap.isNull():
            self.preview_label.setPixmap(pixmap.scaled(
                640, 360, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        width_pct = result["width_ratio"] * 100
        if result["plausible"]:
            text = (f"ロゴ領域は画面幅の約{width_pct:.0f}%で中央にあり、"
                    "識別映像のフレームらしく見えます。"
                    "プレビューでロゴが完全に出ているか確認して、"
                    "問題なければ保存してください。")
        else:
            text = ("ロゴらしくない可能性があります: "
                    + "／".join(result["warnings"])
                    + "。時刻をずらして確認し直してください。")
        self.analysis_label.setText(text)
        self.save_btn.setEnabled(True)

    def _on_preview_failed(self, message):
        self._preview_key = None
        self._analysis = None
        self.analysis_label.setText(f"フレームを取り出せませんでした: {message}")
        self.save_btn.setEnabled(False)

    # ---------- 保存 ----------
    def _save(self):
        if self._preview_key is None or self._analysis is None:
            return
        if not self._analysis["plausible"] and not self._warn_confirmed:
            # 構造判定で警告が出たフレームは、もう一度押したときだけ保存する。
            self._warn_confirmed = True
            self.analysis_label.setText(
                self.analysis_label.text()
                + " それでもこのフレームを使う場合は、もう一度"
                  "「このフレームを保存」を押してください。")
            return
        try:
            self.saved_path = save_reference_frame(
                self._preview_path, self._dest)
        except Exception as ex:  # noqa: BLE001 - 理由をその場で示す
            self.analysis_label.setText(
                f"保存できませんでした: {type(ex).__name__}: {ex}")
            return
        self.accept()

    def closeEvent(self, event):
        if self._thread is not None and self._thread.isRunning():
            self._thread.wait(5000)
        if os.path.exists(self._preview_path):
            os.remove(self._preview_path)
        super().closeEvent(event)


class WinLogoRefMixin:
    """ロゴ参照画像作成の入口と、未設定表示の更新。"""

    def _refresh_logo_ref_entry(self):
        missing = not logo_ref_exists()
        if hasattr(self, "empty_page"):
            self.empty_page.set_logo_ref_missing(missing)
        if hasattr(self, "logo_ref_btn"):
            self.logo_ref_btn.setText(
                "ロゴ参照画像を作成（未設定）" if missing
                else "ロゴ参照画像を作成し直す")
            self.logo_ref_btn.setProperty("attention", missing)
            repolish(self.logo_ref_btn)

    def open_logo_ref_dialog(self):
        job = self.current_job
        initial_src = str(job.src) if job is not None and job.src else ""
        initial_time = 2.0
        if job is not None and job.src:
            start = job.vals.get((self.selected_row, self.C_S))
            if start is not None:
                # 開始サムネイル（開始の5秒前）にロゴが写る位置を初期値にする。
                initial_time = max(0.0, float(start) - 5.0)
        dlg = LogoRefDialog(self, initial_src=initial_src,
                            initial_time=initial_time)
        if dlg.exec() == QDialog.Accepted and dlg.saved_path:
            self._refresh_logo_ref_entry()
            self.set_status(
                "ロゴ参照画像を保存しました。AT-Xロゴ検出が使えます",
                "", "ok")
