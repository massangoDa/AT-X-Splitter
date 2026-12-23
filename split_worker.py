#!/usr/bin/env python3
"""ffmpeg copy方式で話ごとに切り出すWorkerスレッド。"""

from __future__ import annotations

import subprocess

from PySide6.QtCore import QThread, Signal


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
