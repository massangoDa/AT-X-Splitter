#!/usr/bin/env python3
"""動画の長さ取得と開始位置サムネイル取得。

ffprobe/ffmpegはGUIスレッド外で実行し、結果だけをQtシグナルで返す。
サムネイル取得は小さなワーカープールに制限し、NASへの同時アクセスと
Snapperとの競合を抑える。
"""

from __future__ import annotations

import io
import logging
import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

LOGO_LOG = logging.getLogger("atx.logo")


# ---------------------------------------------------------------- helpers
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
