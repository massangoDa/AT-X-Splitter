"""AT-Xロゴ画像による境界検出（独立した検出処理）。

録画映像の序盤に登場するAT-Xロゴを、参照画像 `assets/opening_refs/atx_logo.png`
と画像照合して検出する。既存の境界検出（黒フレーム・無音・場面転換）とは
独立したモジュールとして実装し、結果を `LogoSegment` として返す。既存の
境界位置そのものは変更しない。

方針:
  - ピクセル完全一致には依存しない。正規化相互相関（NCC）を、
    輝度そのものではなく勾配（エッジ）マップ上で計算する。
    輝度・縮尺・圧縮・背景の違いに強く、位置と大きさも探索する。
  - 参照画像は 1 枚だけを使う。ロゴ領域だけを切り出してテンプレートにする。
  - アナモルフィック映像（例: 1440x1080 + SAR 4:3）は、SARを適用した
    表示アスペクト比へ直してから縮小し、ロゴの縦横比を保つ。
  - テンプレート幅は画面幅の 0.16〜0.75 を探索する。中央のAT-Xロゴ
    （識別映像）は4〜6割程度で、常時表示の小さなウォーターマーク
    （約0.10）は探索下限より小さいため対象外になる。
  - 処理速度: 動画全体を解析しない。指定した窓（エピソード開始位置付近）
    だけを粗いサンプリングで走査し、有望な箇所だけ細かく解析する。
    1回の探索の中で同じ時刻のフレームは二度と解析しない。

依存: numpy / Pillow / ffmpeg・ffprobe（外部コマンド）。
"""

from __future__ import annotations

import concurrent.futures
import gc
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass

import numpy as np
from PIL import Image

__all__ = [
    "FULL_SCAN_CHUNK_SECONDS",
    "FULL_SCAN_FPS",
    "FULL_SCAN_REFINE_PAD",
    "FULL_SCAN_SCALES",
    "FULL_SCAN_WIDTH",
    "REF_PATH",
    "DetectionCancelled",
    "LogoDetector",
    "LogoMatch",
    "LogoSegment",
    "ThumbnailBoundaryCheck",
    "ThumbnailLogoChecker",
    "ThumbnailLogoResult",
    "analyze_reference_image",
    "check_thumbnail_consistency",
    "config_ref_path",
    "default_ref_path",
    "detect_logo_bbox",
    "extract_reference_frame",
    "logo_ref_exists",
    "save_reference_frame",
]


class DetectionCancelled(Exception):
    """検出処理が中断された（スレッドのキャンセル要求など）。"""


_LOG = logging.getLogger("atx.logo")

_HERE = os.path.dirname(os.path.abspath(__file__))


def config_ref_path() -> str:
    """ユーザー設定ディレクトリ側のロゴ参照画像パスを返す。"""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = os.path.expanduser(xdg) if xdg else os.path.expanduser("~/.config")
    return os.path.join(base, "atx-splitter", "assets", "opening_refs",
                        "atx_logo.png")


def default_ref_path() -> str:
    """ロゴ参照画像の既定パスを返す。

    優先順位は環境変数、ソース配置、ユーザー設定ディレクトリ。
    AppImageではアプリ内へ書き込めないため、設定ディレクトリ側を使う。
    案内付き作成の保存先もこのパスに合わせる。起動時に決まる
    REF_PATH と同じ場所へ書くことで、再起動なしに検出へ使える。
    """
    env = os.environ.get("ATX_LOGO_REF", "").strip()
    if env:
        return os.path.expanduser(env)
    local = os.path.join(_HERE, "assets", "opening_refs", "atx_logo.png")
    if os.path.exists(local):
        return local
    return config_ref_path()


def logo_ref_exists(path: str | None = None) -> bool:
    """ロゴ参照画像が使える状態で存在するか。"""
    target = path or default_ref_path()
    try:
        return os.path.isfile(target) and os.path.getsize(target) > 0
    except OSError:
        return False


REF_PATH = default_ref_path()

# 参照画像のロゴ領域を切り出すときの余白（領域サイズに対する比率）。
BBOX_MARGIN_RATIO = 0.08
# 背景の微粒子ノイズを潰すための平滑化半径(px)。
BBOX_SMOOTH_RADIUS = 12
# ロゴ領域とみなす平滑化マスクの閾値（最大値に対する比率）。
BBOX_LEVEL = 0.15


# ---------------------------------------------------------------------------
# 参照画像の解析
# ---------------------------------------------------------------------------


def _luma(rgb: np.ndarray) -> np.ndarray:
    """RGB(0..1) を輝度(0..1)へ。"""
    return (0.299 * rgb[..., 0] + 0.587 * rgb[..., 1] + 0.114 * rgb[..., 2])


def _box_mean(a: np.ndarray, radius: int) -> np.ndarray:
    """2*r+1 窓の移動平均（端は範囲内へクランプ）。"""
    h, w = a.shape
    ii = np.zeros((h + 1, w + 1), dtype=np.float64)
    ii[1:, 1:] = a.astype(np.float64).cumsum(0).cumsum(1)
    y0 = np.clip(np.arange(h) - radius, 0, h)
    y1 = np.clip(np.arange(h) + radius + 1, 0, h)
    x0 = np.clip(np.arange(w) - radius, 0, w)
    x1 = np.clip(np.arange(w) + radius + 1, 0, w)
    s = (ii[y1][:, x1] - ii[y0][:, x1] - ii[y1][:, x0] + ii[y0][:, x0])
    return s / ((y1 - y0)[:, None] * (x1 - x0)[None, :])


def detect_logo_bbox(rgb: np.ndarray) -> tuple[int, int, int, int]:
    """参照画像からロゴ（文字・星・楕円）の領域を切り出す。

    背景は淡いグラデーションで、ロゴは赤い部分と黒い部分からなる。
    「暗いか、赤いか」をマスクにして平滑化し、塊の最大値に近い範囲を
    ロゴ領域とする。Return: (x0, y0, x1, y1)。

    """
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    lum = _luma(rgb)
    mask = ((lum < 0.45) | ((r - 0.5 * (g + b)) > 0.12)).astype(np.float64)
    sm = _box_mean(mask, BBOX_SMOOTH_RADIUS)
    peak = float(sm.max())
    if peak <= 0.0:
        h, w = mask.shape
        return 0, 0, w, h
    blob = sm > (BBOX_LEVEL * peak)
    ys, xs = np.nonzero(blob)
    if xs.size == 0:
        h, w = mask.shape
        return 0, 0, w, h
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    mx = round((x1 - x0) * BBOX_MARGIN_RATIO)
    my = round((y1 - y0) * BBOX_MARGIN_RATIO)
    h, w = mask.shape
    return (max(0, x0 - mx), max(0, y0 - my),
            min(w, x1 + mx), min(h, y1 + my))


def analyze_reference_image(rgb: np.ndarray) -> dict:
    """参照画像候補がAT-X識別映像のフレームらしいかを構造で判定する。

    テンプレートは候補自身から作るため、自己照合の類似度は常に高く
    なり、ロゴが写っている証拠にはならない。代わりに、淡い背景の
    中央に赤・黒の横長ロゴ領域があるかを見る。判定は警告用で、
    最終確認はプレビューを見たユーザーに委ねる。

    Args:
        rgb: RGB画像。0..1 の float でも 0..255 の整数でもよい。

    Returns:
        bbox・領域の大きさと中心・背景輝度・警告文・plausible を持つ dict。
    """
    arr = np.asarray(rgb, dtype=np.float64)
    if arr.ndim != 3 or arr.shape[2] < 3 or arr.size == 0:
        raise ValueError("RGB画像ではありません")
    arr = arr[..., :3]
    if float(arr.max()) > 1.5:
        arr = arr / 255.0
    h, w = arr.shape[:2]
    x0, y0, x1, y1 = detect_logo_bbox(arr)
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    width_ratio = bw / w
    height_ratio = bh / h
    center_x = (x0 + x1) / (2.0 * w)
    center_y = (y0 + y1) / (2.0 * h)
    aspect = bh / bw

    lum = _luma(arr)
    outside = np.ones((h, w), dtype=bool)
    outside[y0:y1, x0:x1] = False
    background_luma = float(lum[outside].mean()) if outside.any() else 0.0

    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    mask = (lum < 0.45) | ((r - 0.5 * (g + b)) > 0.12)
    mask_ratio = float(mask[y0:y1, x0:x1].mean())

    warnings = []
    if not 0.25 <= width_ratio <= 0.80:
        warnings.append(
            f"ロゴ領域の幅が画面の{width_ratio:.0%}です"
            "（識別映像では4〜6割程度）")
    if not 0.35 <= center_x <= 0.65 or not 0.30 <= center_y <= 0.70:
        warnings.append("ロゴ領域が画面中央にありません")
    if not 0.12 <= aspect <= 0.75:
        warnings.append("ロゴ領域が横長ではありません")
    if background_luma < 0.55:
        warnings.append(
            "背景が暗く、淡い背景の識別映像らしくありません")
    if not 0.03 <= mask_ratio <= 0.85:
        warnings.append("ロゴ領域内の赤・黒部分の割合が極端です")

    return {
        "bbox": (x0, y0, x1, y1),
        "width_ratio": width_ratio,
        "height_ratio": height_ratio,
        "center_x": center_x,
        "center_y": center_y,
        "aspect": aspect,
        "background_luma": background_luma,
        "mask_ratio": mask_ratio,
        "warnings": warnings,
        "plausible": not warnings,
    }


def _sobel_mag(gray: np.ndarray) -> np.ndarray:
    """輝度勾配の大きさ（Sobel）。"""
    p = np.pad(gray.astype(np.float64), 1, mode="edge")
    gx = ((p[:-2, 2:] + 2.0 * p[1:-1, 2:] + p[2:, 2:])
          - (p[:-2, :-2] + 2.0 * p[1:-1, :-2] + p[2:, :-2]))
    gy = ((p[2:, :-2] + 2.0 * p[2:, 1:-1] + p[2:, 2:])
          - (p[:-2, :-2] + 2.0 * p[:-2, 1:-1] + p[:-2, 2:]))
    return np.hypot(gx, gy)


def _resize_gray(gray: np.ndarray, w: int, h: int) -> np.ndarray:
    """0..1 の輝度画像を PIL でリサイズする。"""
    arr = np.clip(gray * 255.0, 0, 255).astype(np.uint8)
    im = Image.fromarray(arr, mode="L").resize((max(1, w), max(1, h)),
                                               Image.LANCZOS)
    return np.asarray(im).astype(np.float64) / 255.0


def _geometric_scales(lo: float, hi: float, count: int) -> tuple[float, ...]:
    """(lo, hi) を count 個の対数等間隔のスケールにする。"""
    if count <= 1 or hi <= lo:
        return (float(lo),)
    ratio = (hi / lo) ** (1.0 / (count - 1))
    return tuple(lo * (ratio ** i) for i in range(count))


# ---------------------------------------------------------------------------
# 結果の型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogoMatch:
    """1フレームの照合結果。"""

    time: float
    similarity: float       # NCC（0..1）。エッジマップ上の最大相関。
    confidence: float       # 0..1。信頼度。低いものは候補扱いに留める。
    scale: float            # テンプレート幅 / フレーム幅
    center: tuple[float, float]   # 原寸フレーム上のロゴ中心 (x, y)
    zscore: float           # ピークの突出度（背景相関からの離れ具合）

    @property
    def strong(self) -> bool:
        """信頼度が高く、境界の根拠として用いてよい水準か。"""
        return self.confidence >= LogoDetector.STRONG_CONFIDENCE


@dataclass(frozen=True)
class LogoSegment:
    """連続してロゴが見えている区間。"""

    start: float
    end: float
    peak: LogoMatch
    mean_confidence: float
    frames: int = 0

    @property
    def confidence(self) -> float:
        return self.peak.confidence

    @property
    def similarity(self) -> float:
        return self.peak.similarity

    @property
    def strong(self) -> bool:
        return self.peak.strong


# ---------------------------------------------------------------------------
# 開始サムネイルとロゴ区間の整合性
# ---------------------------------------------------------------------------
# 各話の開始位置 T の5秒前 F=max(0,T-5) に取得しているサムネイルを、
# ロゴ検出の結果と照合する。サムネイルは既に取得済みの画像を再利用し、
# 同じフレームの再デコードは行わない。
#
# 判定は「サムネイル1枚」「サムネイル前後のロゴ区間」「現在の境界位置」の
# 3つの関係で決める。ロゴが1フレームだけでは写らないことがあるため、
# サムネイル単体で弱くても、前後の区間で確認できれば整合とする。
# ロゴが見つからないことだけでは境界を変更せず、要確認として残す。

# サムネイル時刻とロゴ区間の「近い」とみなす余白（秒）。
THUMB_LOGO_NEAR_SECONDS = 2.5
# ロゴ終了から開始境界までの通常の範囲（秒）。実測では約2〜4秒。
THUMB_LOGO_LEAD_MIN = 0.0
THUMB_LOGO_LEAD_MAX = 10.0
# 開始境界がロゴ区間より前にある場合は明確な不整合。
THUMB_LOGO_LEAD_SHIFT_EARLY = -0.5
# ロゴ終了から開始境界までこれ以上離れていれば明確な不整合。
THUMB_LOGO_LEAD_SHIFT = 15.0

THUMB_LOGO_STATE_LABELS = {
    "ok": "整合",
    "check": "要確認",
    "shift": "境界ズレの疑い",
    "pending": "確認待ち",
}

# ---------------------------------------------------------------------------
# 動画全体の低負荷ロゴ探索（ロゴを主軸にした境界検出）
# ---------------------------------------------------------------------------
# 1fps・幅112px・5スケールの粗い照合で動画全体を1回だけ走査し、有望な
# フレームだけ10fps・幅384pxで詳細解析する。実測（6時間・22GB）では
# 走査 約229秒（NAS読み込み律速）、詳細解析 約13秒だった。
# 幅112pxでもロゴ時 similarity 0.92・背景フレーム 0.54 以下で分離できる。
FULL_SCAN_FPS = 1.0
FULL_SCAN_WIDTH = 112
FULL_SCAN_CHUNK_SECONDS = 600.0
FULL_SCAN_DECODE_THREADS = 4
FULL_SCAN_MAX_SEGMENTS = 32
FULL_SCAN_MAX_CLUSTERS = 64
FULL_SCAN_CLUSTER_GAP = 2.0
# 低負荷走査は1fpsなので、最後の当たりがロゴ終了の1〜2秒前になることが
# ある。詳細解析の窓を広めに取り、ロゴ区間の終端（直後の黒の開始）を
# 切り詰めないようにする。
FULL_SCAN_REFINE_PAD = 4.0
# 低解像度の粗い照合で詳細解析へ回す条件。単独の類似度に加え、
# 輝度相関と突出度が十分高い場合も候補にする（再現率の補助）。
FULL_SCAN_SIMILARITY = 0.60
FULL_SCAN_FALLBACK_SIMILARITY = 0.48
FULL_SCAN_FALLBACK_GRAY_NCC = 0.52
FULL_SCAN_FALLBACK_ZSCORE = 6.0
# 動画全体の走査で使うスケール（フレーム幅に対するテンプレート幅）。
FULL_SCAN_SCALES = (0.27, 0.63, 5)


def _logo_scan_workers() -> int:
    """粗走査チャンク抽出の並列数。

    実測（NAS上のmp4、600秒チャンク）では現行の直列抽出29.8秒に対し、
    16並列＋Bフレーム省略（threads=1×16）で9.5秒（3.12倍）だった。
    律速は読み込み（素読み111MB/s）ではなくデコードなので、プロセス
    並列が効く。環境変数 ATX_LOGO_SCAN_WORKERS で上書きできる。
    """
    raw = os.environ.get("ATX_LOGO_SCAN_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return min(16, max(1, (os.cpu_count() or 4) // 2))


def _logo_scan_skip() -> str | None:
    """粗走査で使う -skip_frame のモード（既定 "bidir"）。

    キーフレーム間隔が約25秒あるmp4では nokey だと3〜5秒のロゴを
    取りこぼすため使えない。bidir（Bフレーム省略）は参照フレームを
    残すので、合成動画（GOP25秒）でも1fps走査の検出時刻にずれが
    無いことを確認済み。ATX_LOGO_SCAN_SKIP=none で無効化できる。
    詳細解析（10fps）は時刻精度のため常に対象外。
    """
    raw = os.environ.get("ATX_LOGO_SCAN_SKIP", "bidir").strip().lower()
    if raw in ("", "none", "off"):
        return None
    return raw


@dataclass(frozen=True)
class ThumbnailLogoResult:
    """1枚の開始サムネイルに対するロゴ照合結果。"""

    time: float
    similarity: float
    confidence: float
    scale: float
    zscore: float
    gray_ncc: float
    elapsed: float = 0.0

    @property
    def detected(self) -> bool:
        """境界の根拠として使える信頼度か。"""
        return self.confidence >= LogoDetector.STRONG_CONFIDENCE

    @property
    def weak(self) -> bool:
        """候補として記録する価値のある信頼度か。"""
        return self.confidence >= LogoDetector.CANDIDATE_CONFIDENCE


@dataclass(frozen=True)
class ThumbnailBoundaryCheck:
    """1つの開始境界に対する、サムネイルとロゴの整合性判定。

    報告・表示用の診断情報。この判定だけで job.vals を変更しない。
    """

    row: int
    start: float
    thumbnail_time: float
    state: str                    # ok / check / shift / pending
    reason: str
    similarity: float = 0.0
    confidence: float = 0.0
    thumb_detected: bool = False
    thumb_weak: bool = False
    # サムネイル照合で得たロゴ幅の比。ゲートが粗走査を省略して
    # サムネイル周辺だけ詳細解析するときのスケール初期値に使う。
    thumb_scale: float = 0.0
    logo_time: float | None = None
    logo_start: float | None = None
    logo_end: float | None = None
    lead: float | None = None     # 開始境界 - ロゴ終了（秒）
    source: str = "none"          # thumbnail / scan / probe / 組み合わせ
    scan_state: str = "none"
    protected: str = ""           # locked / excluded / manual

    @property
    def label(self) -> str:
        return THUMB_LOGO_STATE_LABELS.get(self.state, self.state)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["label"] = self.label
        return data


def _segment_view(seg, *, probe=False) -> dict | None:
    """LogoSegment・保存用dict・BoundaryCandidate風の値を共通形式にする。"""
    if isinstance(seg, dict):
        start = seg.get("start")
        end = seg.get("end")
        if end is None:
            end = seg.get("pos")
        if start is None:
            start = end
        conf = seg.get("confidence", seg.get("logo", 0.0))
        sim = seg.get("similarity", 0.0)
        peak = seg.get("peak_time")
        probe = bool(seg.get("probe", probe))
    else:
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        if end is None:
            end = getattr(seg, "pos", None)
        if start is None:
            start = end
        conf = getattr(seg, "confidence", getattr(seg, "logo", 0.0))
        sim = getattr(seg, "similarity", 0.0)
        peak_obj = getattr(seg, "peak", None)
        peak = getattr(peak_obj, "time", None)
    try:
        start = float(start)
        end = float(end)
        conf = float(conf)
        sim = float(sim)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(start) and math.isfinite(end)
            and math.isfinite(conf) and math.isfinite(sim)):
        return None
    if start > end:
        start, end = end, start
    if peak is None:
        peak = (start + end) / 2.0
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        peak = (start + end) / 2.0
    if not math.isfinite(peak):
        peak = (start + end) / 2.0
    return {"start": start, "end": end, "confidence": conf,
            "similarity": sim, "peak_time": peak, "probe": bool(probe)}


def _segment_gap(seg, time_value: float) -> float:
    """時刻とロゴ区間の距離（区間内なら0）。"""
    if seg["start"] <= time_value <= seg["end"]:
        return 0.0
    return min(abs(time_value - seg["start"]), abs(time_value - seg["end"]))


def check_thumbnail_consistency(
    row: int,
    start: float,
    thumbnail_time: float,
    thumb: ThumbnailLogoResult | None = None,
    segments: Iterable = (),
    *,
    scan_state: str = "none",
    locked: bool = False,
    excluded: bool = False,
    manual: bool = False,
    probe_segments: Iterable = (),
) -> ThumbnailBoundaryCheck:
    """サムネイルとロゴ区間から、開始境界の整合性を判定する。

    Args:
        row: 話数行。
        start: 現在の開始境界 T（秒）。
        thumbnail_time: サムネイル取得時刻 F=max(0,T-5)（秒）。
        thumb: サムネイル1枚の照合結果。未取得ならNone。
        segments: 既存のロゴ検出区間（LogoSegment / dict）。
        scan_state: Job.logo_scan_state（none/running/done/failed）。
        locked / excluded / manual: 変更禁止の境界か。
        probe_segments: サムネイル周辺の追加調査で得た区間。

    Returns:
        ThumbnailBoundaryCheck。状態は ok / check / shift / pending。
        この関数は job.vals などを変更しない。
    """
    start = float(start)
    thumbnail_time = float(thumbnail_time)
    views = []
    for seg in segments or ():
        view = _segment_view(seg)
        if view is not None:
            views.append(view)
    for seg in probe_segments or ():
        view = _segment_view(seg, probe=True)
        if view is not None:
            views.append(view)
    # 同じ区間が複数経路（検出結果とスナップ候補）で渡っても二重に数えない。
    deduped = []
    for view in sorted(views, key=lambda v: (v["start"], v["end"])):
        for kept in deduped:
            if (abs(kept["end"] - view["end"]) <= 0.6
                    and abs(kept["start"] - view["start"]) <= 1.5):
                kept["confidence"] = max(kept["confidence"],
                                         view["confidence"])
                kept["similarity"] = max(kept["similarity"],
                                         view["similarity"])
                kept["probe"] = kept["probe"] and view["probe"]
                break
        else:
            deduped.append(dict(view))
    views = deduped

    strong = [v for v in views
              if v["confidence"] >= LogoDetector.STRONG_CONFIDENCE]
    weak = [v for v in views
            if LogoDetector.CANDIDATE_CONFIDENCE
            <= v["confidence"] < LogoDetector.STRONG_CONFIDENCE]

    def _best(items):
        if not items:
            return None
        return max(items, key=lambda v: (v["confidence"],
                                         -_segment_gap(v, thumbnail_time)))

    near = _best([v for v in strong
                  if _segment_gap(v, thumbnail_time)
                  <= THUMB_LOGO_NEAR_SECONDS])
    best = _best(strong)

    thumb_detected = bool(thumb is not None and thumb.detected)
    thumb_weak = bool(thumb is not None and thumb.weak)
    similarity = float(thumb.similarity) if thumb is not None else 0.0
    confidence = float(thumb.confidence) if thumb is not None else 0.0
    thumb_scale = float(getattr(thumb, "scale", 0.0) or 0.0) \
        if thumb is not None else 0.0
    protected = ("locked" if locked else
                 "excluded" if excluded else
                 "manual" if manual else "")

    def _protected_note() -> str:
        if protected == "locked":
            return "（固定境界のため自動変更対象外）"
        if protected == "excluded":
            return "（除外境界のため自動変更対象外）"
        if protected == "manual":
            return "（手動境界のため自動変更対象外）"
        return ""

    def _result(state, reason, *, seg=None, source="none"):
        lead = None
        if seg is not None:
            lead = start - seg["end"]
        return ThumbnailBoundaryCheck(
            row=int(row), start=start, thumbnail_time=thumbnail_time,
            state=state, reason=reason + _protected_note(),
            similarity=similarity, confidence=confidence,
            thumb_detected=thumb_detected, thumb_weak=thumb_weak,
            thumb_scale=thumb_scale,
            logo_time=(seg["peak_time"] if seg is not None else None),
            logo_start=(seg["start"] if seg is not None else None),
            logo_end=(seg["end"] if seg is not None else None),
            lead=lead, source=source, scan_state=str(scan_state),
            protected=protected)

    def _relation_state(seg):
        lead = start - seg["end"]
        if lead < THUMB_LOGO_LEAD_SHIFT_EARLY:
            return "shift"
        if lead > THUMB_LOGO_LEAD_SHIFT:
            return "shift"
        if lead > THUMB_LOGO_LEAD_MAX:
            return "check"
        return "ok"

    def _lead_text(seg):
        lead = start - seg["end"]
        return f"ロゴ終了は開始境界の {lead:+.1f} 秒前"

    # 1. サムネイル付近のロゴ区間がある場合、その区間と現在の境界の
    #    関係を優先する（1枚のフレームより前後の区間の方が確実）。
    if near is not None:
        state = _relation_state(near)
        source = "probe" if near["probe"] else "scan"
        if thumb_detected:
            source = "thumbnail+" + source
        if state == "ok":
            reason = (f"サムネイル付近でロゴを確認（類似度 {similarity:.3f}）。"
                      f"{_lead_text(near)}")
            if not thumb_detected:
                reason = ("サムネイル1枚では弱いが、前後の区間でロゴを確認。"
                          f"{_lead_text(near)}")
            return _result("ok", reason, seg=near, source=source)
        if state == "shift":
            if start - near["end"] < THUMB_LOGO_LEAD_SHIFT_EARLY:
                reason = (f"ロゴ終了が開始境界より "
                          f"{near['end'] - start:.1f} 秒後にある"
                          "（開始位置がロゴより前の可能性）")
            else:
                reason = (f"ロゴ終了から開始境界まで "
                          f"{start - near['end']:.1f} 秒ある"
                          "（境界位置の再確認が必要）")
            return _result("shift", reason, seg=near, source=source)
        reason = (f"ロゴ終了から開始境界まで "
                  f"{start - near['end']:.1f} 秒あり、想定より長い")
        return _result("check", reason, seg=near, source=source)

    # 2. サムネイル付近ではないが、窓内に強いロゴ区間がある場合。
    if best is not None:
        state = _relation_state(best)
        source = "probe" if best["probe"] else "scan"
        if state == "ok":
            if thumb_detected:
                reason = ("サムネイルでもロゴを確認し、周辺のロゴ区間も"
                          f"境界と整合（{_lead_text(best)}）")
                source = "thumbnail+scan"
            else:
                reason = ("サムネイル時点ではロゴなし。周辺のロゴ区間は"
                          f"境界と整合（{_lead_text(best)}）")
            return _result("ok", reason, seg=best, source=source)
        if state == "shift":
            if start - best["end"] < THUMB_LOGO_LEAD_SHIFT_EARLY:
                reason = (f"周辺のロゴ終了が開始境界より "
                          f"{best['end'] - start:.1f} 秒後にある")
            else:
                reason = (f"周辺のロゴ終了から開始境界まで "
                          f"{start - best['end']:.1f} 秒ある")
            if thumb_detected:
                # サムネイル自体はロゴを確認している。サムネイル付近の
                # 区間ではないため別のロゴの可能性もあり、明確なズレとは
                # せず再確認に留める。
                return _result(
                    "check", "サムネイルではロゴを確認したが、" + reason,
                    seg=best, source="thumbnail+scan")
            return _result("shift", reason, seg=best, source=source)
        return _result(
            "check", f"ロゴ区間はあるが境界との関係が不明確（{_lead_text(best)}）",
            seg=best, source=source)

    # 3. ロゴ区間は見つからないが、サムネイル1枚では確認できた場合。
    if thumb_detected:
        if scan_state == "done":
            return _result(
                "check",
                f"サムネイルではロゴを確認（類似度 {similarity:.3f}）したが、"
                "周辺のロゴ区間を特定できない（ロゴ検出との不一致）",
                source="thumbnail")
        return _result(
            "ok",
            f"サムネイルでロゴを確認（類似度 {similarity:.3f}）。"
            "ロゴ終了位置は未確認",
            source="thumbnail")

    # 4. 弱い候補だけがある場合。
    if weak:
        seg = _best(weak)
        return _result(
            "check",
            f"ロゴ候補の信頼度が低い（信頼度 {seg['confidence']:.2f}）。"
            f"サムネイルの類似度 {similarity:.3f}",
            seg=seg, source="scan")

    # 5. 何も確認できない場合。ロゴ検出がまだなら確認待ち。
    if scan_state in ("none", "running"):
        return _result(
            "pending",
            f"ロゴ区間の情報がまだない（サムネイル信頼度 {confidence:.2f}）",
            source="none")
    if scan_state == "failed":
        return _result(
            "check",
            f"ロゴ検出に失敗しており、サムネイルでも確認できない"
            f"（信頼度 {confidence:.2f}）",
            source="none")
    return _result(
        "check",
        f"サムネイル付近でロゴを確認できない"
        f"（類似度 {similarity:.3f}・信頼度 {confidence:.2f}）",
        source="none")


class ThumbnailLogoChecker:
    """取得済みサムネイルのRGBからロゴ類似度を測る（スレッド安全）。

    LogoDetectorのテンプレート・動画ジオメトリのキャッシュを共有する。
    複数のワーカースレッドから呼ばれるため、照合だけをロックで直列化する。
    """

    def __init__(self, detector: LogoDetector | None = None):
        self.detector = detector if detector is not None else LogoDetector()
        self._lock = threading.Lock()
        self._measured = 0
        self._failed = 0
        self._seconds = 0.0
        self._max_seconds = 0.0

    def measure(self, path, rgb, time_value: float) -> ThumbnailLogoResult:
        """1枚のRGB画像を照合する。"""
        started = time.monotonic()
        try:
            with self._lock:
                result = self.detector.match_thumbnail(path, rgb, time_value)
        except Exception:
            with self._lock:
                self._failed += 1
            raise
        elapsed = max(float(result.elapsed),
                      time.monotonic() - started)
        with self._lock:
            self._measured += 1
            self._seconds += elapsed
            self._max_seconds = max(self._max_seconds, elapsed)
        return ThumbnailLogoResult(
            time=result.time, similarity=result.similarity,
            confidence=result.confidence, scale=result.scale,
            zscore=result.zscore, gray_ncc=result.gray_ncc,
            elapsed=elapsed)

    def stats(self) -> dict:
        with self._lock:
            return {"measured": self._measured,
                    "failed": self._failed,
                    "seconds": self._seconds,
                    "max_seconds": self._max_seconds}


# ---------------------------------------------------------------------------
# 照合の内部実装
# ---------------------------------------------------------------------------


class _Template:
    """1スケールのテンプレート（エッジマップ＋輝度）。"""

    __slots__ = (
        "edge",
        "edge_t0",
        "edge_tss",
        "gray",
        "gray_t0",
        "gray_tss",
        "h",
        "scale",
        "w",
    )

    def __init__(self, scale, w, h, edge, gray):
        self.scale = scale
        self.w = w
        self.h = h
        self.edge = edge
        self.gray = gray
        self.edge_t0 = edge - edge.mean()
        self.gray_t0 = gray - gray.mean()
        self.edge_tss = float((self.edge_t0 ** 2).sum())
        self.gray_tss = float((self.gray_t0 ** 2).sum())


def _window_ncc(win: np.ndarray, t0: np.ndarray, tss: float) -> float:
    """窓とテンプレートの正規化相互相関（-1..1）。"""
    if win.shape != t0.shape or tss <= 0.0:
        return 0.0
    num = float((win * t0).sum())
    var = max(float(win.var()), 1e-12)
    den = math.sqrt(var * win.size * tss)
    return num / den if den > 0.0 else 0.0


def _empty_result() -> dict:
    return {"similarity": 0.0, "scale": 0.0, "x": 0, "y": 0, "zscore": 0.0,
            "gray_ncc": 0.0, "w": 0, "h": 0}


class _Matcher:
    """作業解像度・スケール集合ごとのテンプレート群と NCC 計算。

    フレーム側の FFT は1回だけ計算して全スケールで使い回す。
    """

    def __init__(self, detector: LogoDetector, work_width: int,
                 work_height: int, scales: Sequence[float]):
        self.detector = detector
        self.width = work_width
        self.height = work_height
        self.aspect = detector.reference["aspect"]
        self.templates: list[_Template] = []
        for scale in scales:
            w = max(12, round(work_width * scale))
            h = max(12, round(w * self.aspect))
            if h > work_height or w > work_width:
                continue
            g = _resize_gray(detector.reference["gray"], w, h)
            e = _sobel_mag(g)
            self.templates.append(_Template(scale, w, h, e, g))
        # 読み出すのは「テンプレートがフレーム枠に完全に入る」位置だけ
        # （_ncc がその領域しかしない）。その範囲では lag が h/w-1 以上に
        # なるため巡回相関の巻き込みが起きず、線形相関と厳密に一致する
        # （実測差 1e-15）。よって最大テンプレート分だけ広く取る必要は
        # なく、フレームと同じ大きさでFFTしてよい。irfft2がテンプレート
        # ごとに走るため、ここが支配的だった（実測 26.5ms→6.5ms/320x180）。
        self.padded = (self.height, self.width)
        self._tmpl_fft: dict[int, np.ndarray] = {}

    def _template_fft(self, t: _Template) -> np.ndarray:
        f = self._tmpl_fft.get(id(t))
        if f is None:
            f = np.fft.rfft2(t.edge_t0[::-1, ::-1], s=self.padded)
            self._tmpl_fft[id(t)] = f
        return f

    def score(self, gray: np.ndarray, edge: np.ndarray) -> dict:
        """1フレームに対して最良の照合結果を返す。"""
        if not self.templates:
            return _empty_result()
        h, w = gray.shape
        # 積分画像はフレームだけで決まるので、スケールごとに作り直さない。
        ii = np.zeros((h + 1, w + 1), dtype=np.float64)
        ii[1:, 1:] = edge.cumsum(0).cumsum(1)
        ii2 = np.zeros((h + 1, w + 1), dtype=np.float64)
        ii2[1:, 1:] = (edge * edge).cumsum(0).cumsum(1)
        spec = np.fft.rfft2(edge, s=self.padded)
        best = None
        best_ncc = None
        for t in self.templates:
            corr = np.fft.irfft2(spec * self._template_fft(t), s=self.padded)
            corr = corr[t.h - 1:t.h - 1 + (h - t.h + 1),
                        t.w - 1:t.w - 1 + (w - t.w + 1)]
            ncc = self._ncc(corr, ii, ii2, t)
            if ncc.size == 0:
                continue
            val = float(ncc.max())
            if best is None or val > best[0]:
                idx = int(np.argmax(ncc))
                y, x = divmod(idx, ncc.shape[1])
                best = (val, t, int(x), int(y))
                best_ncc = ncc
        if best is None:
            return _empty_result()
        val, t, x, y = best
        med = float(np.median(best_ncc))
        std = float(best_ncc.std())
        z = (val - med) / (std + 1e-6)
        gwin = gray[y:y + t.h, x:x + t.w]
        gray_ncc = _window_ncc(gwin, t.gray_t0, t.gray_tss)
        return {"similarity": val, "scale": t.scale, "x": x, "y": y,
                "zscore": z, "gray_ncc": gray_ncc, "w": t.w, "h": t.h}

    def _ncc(self, corr: np.ndarray, ii: np.ndarray, ii2: np.ndarray,
             t: _Template) -> np.ndarray:
        """正規化相互相関マップ。"""
        hh, ww = t.h, t.w
        s1 = (ii[hh:, ww:] - ii[:-hh, ww:] - ii[hh:, :-ww] + ii[:-hh, :-ww])
        s2 = (ii2[hh:, ww:] - ii2[:-hh, ww:] - ii2[hh:, :-ww] + ii2[:-hh, :-ww])
        n = float(hh * ww)
        mean = s1 / n
        var = np.maximum(s2 / n - mean * mean, 0.0)
        # 正規化相互相関:
        #   sum((img-mean)*(t-mean_t)) / (sqrt(var*n) * sqrt(tss))
        # 分母に sqrt(n) が無いと値が sqrt(n) 倍になる。
        den = np.sqrt(var * n * max(t.edge_tss, 1e-12))
        out = np.zeros_like(corr)
        ok = den > 1e-12
        out[ok] = corr[ok] / den[ok]
        return out


# ---------------------------------------------------------------------------
# ffmpeg によるフレーム取り出し
# ---------------------------------------------------------------------------


def probe_video_geometry(path) -> tuple[int, int, float]:
    """動画の保存解像度と画素アスペクト比(SAR)を ffprobe で取得する。

    Returns:
        (幅, 高さ, SAR)。取得できない場合は (1920, 1080, 1.0)。
    """
    exe = shutil.which("ffprobe")
    if not exe:
        return 1920, 1080, 1.0
    cmd = [exe, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height,sample_aspect_ratio",
           "-of", "csv=p=0", os.fspath(path)]
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, check=False,
                             timeout=30).stdout.decode("utf-8", "replace").strip()
        parts = out.splitlines()[0].split(",")
        w, h = max(1, int(parts[0])), max(1, int(parts[1]))
        sar = 1.0
        if len(parts) > 2 and ":" in parts[2]:
            num, den = parts[2].split(":")[:2]
            num, den = float(num), float(den)
            if num > 0.0 and den > 0.0:
                sar = num / den
        return w, h, sar
    except Exception:  # noqa: BLE001 - 取得失敗は既定値で継続する
        return 1920, 1080, 1.0


def probe_video_size(path) -> tuple[int, int]:
    """動画の幅と高さを ffprobe で取得する。失敗時は (1920, 1080)。"""
    w, h, _sar = probe_video_geometry(path)
    return w, h


def _run(cmd: Sequence[str], timeout: float, cancel_check=None) -> bytes:
    """外部コマンドを実行し、標準出力を返す。

    cancel_check がTrueを返したら子プロセスを停止して DetectionCancelled
    を送出する。GUIの終了・中止操作でffmpegの完了を待ち続けないため、
    subprocess.run ではなく Popen を短い間隔で監視する。
    """
    proc = subprocess.Popen(list(cmd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    deadline = time.monotonic() + max(0.1, float(timeout))
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if cancel_check is not None and cancel_check():
                    proc.kill()
                    proc.communicate()
                    raise DetectionCancelled() from None
                if time.monotonic() >= deadline:
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError("ffmpeg timed out")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    if proc.returncode != 0:
        detail = " ".join(err.decode("utf-8", "replace").split())
        raise RuntimeError(detail[:300] or "ffmpeg failed")
    return out


_GPU_DECODE_DISABLED = False


def _gpu_decode_enabled() -> bool:
    """ATX_GPU_DECODE=1 のときだけNVDECを試す。"""
    if _GPU_DECODE_DISABLED:
        return False
    return os.environ.get("ATX_GPU_DECODE", "").strip().lower() in (
        "1", "on", "true", "cuda", "nvdec")


def extract_frames(path, start: float, duration: float, fps: float,
                   width: int, height: int, timeout: float = 120.0,
                   cancel_check=None, sar: float = 1.0,
                   decode_threads: int = 1,
                   skip_frame: str | None = None
                   ) -> list[tuple[float, np.ndarray]]:
    """[start, start+duration) の範囲から一定間隔のフレームを取り出す。

    1回の ffmpeg 実行でまとめて取り出すため、NAS への読み込み回数を
    抑えられる。アナモルフィック映像（1440x1080 + SAR 4:3 など）は
    表示アスペクト比に直してから縮小し、ロゴの縦横比を保つ。
    skip_frame を指定すると入力オプション -skip_frame <mode> を渡す
    （粗走査の "bidir" 用。既定 None では従来どおり全フレーム）。
    Return: [(時刻, RGB ndarray), ...]
    """
    duration = max(0.05, float(duration))
    if abs(float(sar) - 1.0) <= 1e-6:
        # 正方形画素の映像はそのまま縮小する（余分な再サンプルを避ける）。
        vf = f"fps={fps:.6f},scale={width}:{height}:flags=lanczos"
    else:
        # 保存画素を SAR 倍して正方形画素へ直してから、指定サイズへ縮小する。
        vf = (f"fps={fps:.6f},"
              f"scale='trunc(iw*{max(float(sar), 1e-6):.6f}/2)*2':ih,"
              f"setsar=1,scale={width}:{height}:flags=lanczos")
    threads = max(1, int(decode_threads))

    def build_cmd(use_gpu):
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-threads", str(threads), "-filter_threads", "1",
        ]
        if use_gpu:
            cmd += ["-hwaccel", "cuda"]
        if skip_frame:
            cmd += ["-skip_frame", str(skip_frame)]
        cmd += [
            "-ss", f"{max(0.0, float(start)):.3f}",
            "-i", os.fspath(path),
            "-t", f"{duration:.3f}",
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-threads", str(threads),
            "-vf", vf,
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
        ]
        return cmd

    use_gpu = _gpu_decode_enabled()
    try:
        data = _run(build_cmd(use_gpu), timeout, cancel_check=cancel_check)
    except RuntimeError:
        if not use_gpu:
            raise
        # NVDECが使えない環境・コーデックでは一度だけCPUへ戻し、
        # 以後の抽出で失敗を繰り返さない。
        global _GPU_DECODE_DISABLED
        _GPU_DECODE_DISABLED = True
        data = _run(build_cmd(False), timeout, cancel_check=cancel_check)
    fsize = width * height * 3
    count = len(data) // fsize
    out = []
    for i in range(count):
        chunk = data[i * fsize:(i + 1) * fsize]
        frame = np.frombuffer(chunk, dtype=np.uint8).reshape(height, width, 3)
        out.append((float(start) + i / float(fps), frame))
    return out


def extract_reference_frame(src, t: float, dest,
                            timeout: float = 60.0) -> dict:
    """録画の指定時刻のフレームを参照画像候補としてPNGへ書き出す。

    切り抜かず画面全体を保存する（ロゴ領域の切り出しは参照読み込み
    側の detect_logo_bbox が行う）。アナモルフィック映像は表示
    アスペクト比へ直してから保存し、ロゴの縦横比を保つ。

    Returns:
        analyze_reference_image の結果に path・width・height を足した dict。
    """
    src_path = os.fspath(src)
    dest_path = os.fspath(dest)
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"録画ファイルがありません: {src_path}")
    if float(t) < 0:
        raise ValueError("時刻は0以上で指定してください")
    _vw, _vh, sar = probe_video_geometry(src_path)
    if abs(float(sar) - 1.0) <= 1e-6:
        vf = "setsar=1"
    else:
        vf = (f"scale='trunc(iw*{max(float(sar), 1e-6):.6f}/2)*2':ih,"
              "setsar=1")
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = dest_path + f".tmp-{os.getpid()}.png"
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-ss", f"{float(t):.3f}", "-i", src_path,
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-frames:v", "1", "-vf", vf, "-y", tmp_path,
    ]
    try:
        _run(cmd, timeout)
        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) == 0:
            raise RuntimeError(
                "フレームを取り出せませんでした。時刻が動画の範囲内か"
                "確認してください")
        with Image.open(tmp_path) as im:
            rgb = np.asarray(im.convert("RGB"))
        os.replace(tmp_path, dest_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    result = analyze_reference_image(rgb)
    result.update({
        "path": dest_path,
        "width": int(rgb.shape[1]),
        "height": int(rgb.shape[0]),
    })
    return result


def save_reference_frame(frame_path, dest) -> str:
    """確認済みフレームを参照画像の保存先へ原子的に配置する。"""
    src_path = os.fspath(frame_path)
    dest_path = os.fspath(dest)
    if not os.path.isfile(src_path) or os.path.getsize(src_path) == 0:
        raise FileNotFoundError(f"フレーム画像がありません: {src_path}")
    # 壊れた画像を参照画像として置かないよう、配置前に開けるか見る。
    with Image.open(src_path) as im:
        im.verify()
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    if os.path.abspath(src_path) == os.path.abspath(dest_path):
        return dest_path
    tmp_path = dest_path + f".tmp-{os.getpid()}"
    try:
        shutil.copyfile(src_path, tmp_path)
        os.replace(tmp_path, dest_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return dest_path


# ---------------------------------------------------------------------------
# 検出器
# ---------------------------------------------------------------------------


class LogoDetector:
    """AT-Xロゴの検出器。

    Attributes:
        coarse_scales: 粗い走査で調べるスケール（フレーム幅に対する
            テンプレート幅の比）。小さい順に並べる。
        fine_span: 詳細解析で粗い結果のスケール周围をどれだけ広げるか。
    """

    # 信頼度の区分。信頼度が高い候補だけを境界の根拠として使える。
    CANDIDATE_CONFIDENCE = 0.35
    STRONG_CONFIDENCE = 0.65
    # 粗い走査でこれ以上の類似度があれば詳細解析する。
    COARSE_SIMILARITY = 0.55
    # 類似度だけでは縮尺の量子化で落ちることがあるため、輝度相関と
    # 突出度が十分高い場合も詳細解析へ回す（再現率の補助）。
    COARSE_FALLBACK_SIMILARITY = 0.42
    COARSE_FALLBACK_GRAY_NCC = 0.45
    COARSE_FALLBACK_ZSCORE = 8.0
    # 連続区間の区切りに用いる類似度。
    SEGMENT_SIMILARITY = 0.60

    def __init__(self, ref_path: str = REF_PATH, *,
                 coarse_scales: Sequence[float] | None = None,
                 coarse_width: int = 320,
                 fine_width: int = 384,
                 coarse_fps: float = 2.0,
                 fine_fps: float = 10.0,
                 fine_span: float = 0.15,
                 fine_scale_count: int = 7,
                 frame_timeout: float = 120.0):
        self.ref_path = ref_path
        # 画面に占めるロゴ幅の比。常時表示される小さなコーナー
        # ウォーターマーク（約0.10）を拾わないよう下限は 0.16 とする。
        # 中央のAT-Xロゴ（識別映像）は画面幅の4〜6割程度。
        self.coarse_scales = tuple(coarse_scales or _geometric_scales(
            0.16, 0.75, 15))
        self.coarse_width = int(coarse_width)
        self.fine_width = int(fine_width)
        self.coarse_fps = float(coarse_fps)
        self.fine_fps = float(fine_fps)
        self.fine_span = float(fine_span)
        self.fine_scale_count = int(fine_scale_count)
        self.frame_timeout = float(frame_timeout)
        self._reference = None
        self._matchers: dict[tuple, _Matcher] = {}
        self._video_size: dict[str, tuple[int, int, float]] = {}
        # 解析済みの時刻（動画・解像度ごと）。同じフレームの二度目の
        # 解析を防ぐ。動画が変わっても時刻だけで衝突しないようパスを含める。
        self._seen_times: set[tuple[str, float, int]] = set()
        # キャンセル判定用の呼び出し可能。True を返したら中断する。
        self.cancel_check = None
        self.stats = {"windows": 0, "coarse_frames": 0, "fine_frames": 0,
                      "ffmpeg_calls": 0, "elapsed": 0.0,
                      # 動画全体の低負荷探索（search_full）の実測値。
                      "scan_frames": 0, "scan_chunks": 0,
                      "scan_seconds": 0.0, "refine_seconds": 0.0,
                      "hits": 0, "clusters": 0, "refine_clusters": 0,
                      "occurrences": 0, "scan_errors": 0,
                      "refine_errors": 0}

    def cancelled(self) -> bool:
        cb = self.cancel_check
        if cb is None:
            return False
        try:
            return bool(cb())
        except Exception:  # noqa: BLE001 - 判定失敗では中断しない
            return False

    def _check_cancel(self) -> None:
        if self.cancelled():
            raise DetectionCancelled()

    # -- 参照画像 --
    @property
    def reference(self) -> dict:
        if self._reference is None:
            with Image.open(self.ref_path) as im:
                rgb = np.asarray(im.convert("RGB")).astype(np.float64) / 255.0
            x0, y0, x1, y1 = detect_logo_bbox(rgb)
            crop = rgb[y0:y1, x0:x1]
            gray = _luma(crop)
            self._reference = {
                "bbox": (x0, y0, x1, y1),
                "gray": gray,
                "edge": _sobel_mag(gray),
                "aspect": float(crop.shape[0]) / float(crop.shape[1]),
            }
        return self._reference

    def video_geometry(self, path) -> tuple[int, int, float]:
        """保存解像度とSARを返す（動画ごとにキャッシュ）。"""
        key = os.fspath(path)
        if key not in self._video_size:
            self._video_size[key] = probe_video_geometry(path)
        return self._video_size[key]

    def video_size(self, path) -> tuple[int, int]:
        w, h, _sar = self.video_geometry(path)
        return w, h

    def work_shape(self, path, width: int) -> tuple[int, int, float]:
        """作業解像度を、表示アスペクト比（SAR適用後）から決める。

        Returns:
            (幅, 高さ, 抽出時のSAR)
        """
        vw, vh, sar = self.video_geometry(path)
        # 正方形画素に直したときの 高さ/幅。
        aspect = vh / max(vw * sar, 1e-6)
        h = round(int(width) * aspect)
        return int(width), max(2, h - (h % 2)), sar

    def work_height(self, width: int, aspect: float | None = None) -> int:
        """作業幅から作業高を動画の表示アスペクト比で決める。"""
        if aspect is None:
            _w, h, _sar = self.work_shape(
                getattr(self, "_current_path", ""), width)
            return h
        h = round(width * float(aspect))
        return max(2, h - (h % 2))

    def matcher(self, work_width: int, work_height: int,
                scales: Sequence[float]) -> _Matcher:
        key = (work_width, work_height, tuple(round(float(s), 4)
                                              for s in scales))
        m = self._matchers.get(key)
        if m is None:
            m = _Matcher(self, work_width, work_height, scales)
            self._matchers[key] = m
        return m

    def prepare_parallel(self, path) -> None:
        """並列ワーカーへ渡す前に共有キャッシュを温める。

        参照画像・動画ジオメトリ・粗走査マッチャ（テンプレートFFT含む）を
        メインスレッドで用意しておくと、ワーカー側で同じ初期化を
        競合しながら繰り返さずに済む。失敗しても並列化自体は続行できる
        よう、例外は呼び出し側で握る想定（ここでは投げる）。
        """
        _ = self.reference
        cw, ch, _sar = self.work_shape(path, self.coarse_width)
        matcher = self.matcher(cw, ch, self.coarse_scales)
        for template in matcher.templates:
            matcher._template_fft(template)

    def clone_for_worker(self) -> "LogoDetector":
        """並列ワーカー用の検出器を返す。

        LogoDetector 自体はスレッド安全ではない（_seen_times / stats /
        _current_path を探索ごとに書き換える）ため、ワーカーごとに
        分ける。参照画像と動画ジオメトリ、マッチャのキャッシュは
        読み取り専用として引き継ぎ、初期化コストを払い直さない。
        stats はワーカー側で数え直し、呼び出し側で合算する。
        """
        clone = LogoDetector(
            self.ref_path,
            coarse_scales=self.coarse_scales,
            coarse_width=self.coarse_width,
            fine_width=self.fine_width,
            coarse_fps=self.coarse_fps,
            fine_fps=self.fine_fps,
            fine_span=self.fine_span,
            fine_scale_count=self.fine_scale_count,
            frame_timeout=self.frame_timeout)
        clone._reference = self._reference
        clone._video_size = dict(self._video_size)
        clone._matchers = dict(self._matchers)
        clone.cancel_check = self.cancel_check
        return clone

    # -- 1フレームの照合 --
    def match_frame(self, frame: np.ndarray, work_width: int) -> dict:
        """RGB フレームを照合する。"""
        rgb = frame.astype(np.float64) / 255.0
        gray = _luma(rgb)
        edge = _sobel_mag(gray)
        return self.matcher(work_width, gray.shape[0],
                            self.coarse_scales).score(gray, edge)

    def _coarse_hit(self, res: dict) -> bool:
        """粗い走査の結果を詳細解析へ回すか判定する。"""
        sim = float(res.get("similarity", 0.0))
        if sim >= self.COARSE_SIMILARITY:
            return True
        return (sim >= self.COARSE_FALLBACK_SIMILARITY
                and float(res.get("gray_ncc", 0.0))
                >= self.COARSE_FALLBACK_GRAY_NCC
                and float(res.get("zscore", 0.0))
                >= self.COARSE_FALLBACK_ZSCORE)

    def _confidence(self, res: dict) -> float:
        """類似度・突出度・輝度整合から信頼度(0..1)を求める。"""
        sim = float(res.get("similarity", 0.0))
        z = float(res.get("zscore", 0.0))
        gncc = float(res.get("gray_ncc", 0.0))
        sim_term = _clamp01((sim - 0.45) / 0.40)
        z_term = _clamp01((z - 5.0) / 8.0)
        g_term = _clamp01((gncc - 0.05) / 0.55)
        return _clamp01(0.50 * sim_term + 0.30 * z_term + 0.20 * g_term)

    def _to_match(self, time: float, res: dict, frame_w: int, frame_h: int
                  ) -> LogoMatch:
        vw, vh = self.video_size(self._current_path)
        sx = vw / float(frame_w)
        sy = vh / float(frame_h)
        cx = (res["x"] + res["w"] / 2.0) * sx
        cy = (res["y"] + res["h"] / 2.0) * sy
        return LogoMatch(time=time, similarity=float(res["similarity"]),
                         confidence=self._confidence(res),
                         scale=float(res["scale"]), center=(cx, cy),
                         zscore=float(res["zscore"]))

    # -- 探索 --
    def search(self, path, windows: Iterable[tuple[float, float]],
               *, max_segments: int = 8) -> list[LogoSegment]:
        """指定した窓からロゴ区間を検出する。

        Args:
            path: 動画のパス。
            windows: (開始秒, 終了秒) の窓の列。エピソード開始位置付近を
                指定する。窓の外は一切デコードしない。
            max_segments: 返す区間数の上限。

        Returns:
            LogoSegment のリスト（信頼度の高い順）。
        """
        t_start = time.monotonic()
        self._current_path = path
        # この探索（search呼び出し）の中で同じフレームを二度解析しない。
        # 手動で再実行したときは新しい探索として解析し直せるよう、
        # 探索単位でリセットする。
        self._seen_times.clear()
        segments: list[LogoSegment] = []
        for (lo, hi) in windows:
            self._check_cancel()
            lo = max(0.0, float(lo))
            hi = max(lo + 0.1, float(hi))
            self.stats["windows"] += 1
            segments.extend(self._search_window(path, lo, hi))
        segments = self._merge_segments(segments)
        segments.sort(key=lambda s: (-s.confidence, s.start))
        segments = segments[:max_segments]
        self.stats["elapsed"] += time.monotonic() - t_start
        return segments

    def refine_at(self, path, t: float, *, scale: float | None = None,
                  before: float = 4.0, after: float = 8.0
                  ) -> list[LogoSegment]:
        """ロゴがあると分かっている時刻の周辺だけ詳細解析する。

        開始サムネイル（開始-5秒）でロゴを確認済みの境界用。粗走査
        （±12秒）を省略し、サムネイル時刻の前後だけを細かく解析して
        ロゴ区間（特に終了位置）を測る。ffmpeg は1回で済む。
        窓は非対称で、終了位置の測定を優先して後ろを広く取る。
        区間の開始側が窓の外にある場合は開始位置が切り詰められる
        ことがあるが、終了位置には影響しない。

        Returns:
            LogoSegment のリスト（信頼度の高い順）。見つからなければ空。
        """
        t_start = time.monotonic()
        self._current_path = path
        self._seen_times.clear()
        self._check_cancel()
        self.stats["windows"] += 1
        center = max(0.0, float(t))
        base_scale = float(scale) if scale else 0.45
        if not (0.05 < base_scale < 0.95):
            base_scale = 0.45
        cluster = [(center, {"scale": base_scale})]
        segments = self._refine_cluster(
            path, cluster,
            pad=max(float(before), float(after)),
            limits=(max(0.0, center - float(before)),
                    center + float(after)))
        segments = self._merge_segments(segments)
        segments.sort(key=lambda s: (-s.confidence, s.start))
        self.stats["elapsed"] += time.monotonic() - t_start
        return segments

    def search_full(self, path, start: float = 0.0, end: float | None = None,
                    *, scan_fps: float = FULL_SCAN_FPS,
                    scan_width: int = FULL_SCAN_WIDTH,
                    chunk_seconds: float = FULL_SCAN_CHUNK_SECONDS,
                    decode_threads: int = FULL_SCAN_DECODE_THREADS,
                    max_segments: int = FULL_SCAN_MAX_SEGMENTS,
                    max_clusters: int = FULL_SCAN_MAX_CLUSTERS,
                    on_progress=None) -> list[LogoSegment]:
        """動画全体を低負荷で走査し、ロゴの出現区間を返す。

        1回の連続デコードではなく、長い範囲をチャンクに分けて少しずつ
        デコードする（メモリを一定に保つ）。各チャンクは低解像度・低fpsで
        照合し、有望なフレームだけ周辺を高解像度・高fpsで詳細解析する。
        同じフレームを同じ解像度で二度解析しない。

        Args:
            path: 動画のパス。
            start: 探索開始秒。
            end: 探索終了秒。None なら0〜動画長は呼び出し側で指定する。
            scan_fps: 低負荷走査のfps（既定1.0）。
            scan_width: 低負荷走査の作業幅（既定112px）。
            chunk_seconds: 1回のデコードで扱う秒数（既定600秒）。
            decode_threads: ワーカー数1のときにデコードへ使う
                スレッド数（既定4）。並列時は1ワーカー1スレッドで、
                ワーカー数は環境変数 ATX_LOGO_SCAN_WORKERS か
                CPU数から決まる（最大16）。粗走査は既定で
                Bフレーム省略（ATX_LOGO_SCAN_SKIP=none で無効）。
            max_segments: 返すロゴ区間数の上限。
            max_clusters: 詳細解析する候補クラスタ数の上限。
            on_progress: ``(fraction, phase, hits)`` を呼ぶ進捗コールバック。
                fraction は0..1、phase は "scan" / "refine"。

        Returns:
            LogoSegment のリスト（時刻順）。ロゴが無ければ空。
        """
        if end is None:
            raise ValueError("search_full には探索終了秒(end)が必要です")
        t_all = time.monotonic()
        start = max(0.0, float(start))
        end = max(start, float(end))
        if end - start < 0.1:
            return []
        self._current_path = path
        # この探索の中で同じ時刻・同じ解像度のフレームを二度解析しない。
        self._seen_times.clear()
        cw, ch, sar = self.work_shape(path, scan_width)
        scales = _geometric_scales(*FULL_SCAN_SCALES)
        matcher = self.matcher(cw, ch, scales)
        hits: list[tuple[float, dict]] = []
        # チャンク抽出（ffmpegデコード）を並列化し、照合はメイン
        # スレッドで直列に行う。実測では600秒チャンクが現行29.8秒に
        # 対し16並列＋Bフレーム省略で9.5秒（3.12倍）だった。
        chunk_len = max(0.1, float(chunk_seconds))
        chunk_ranges: list[tuple[float, float]] = []
        lo = start
        while lo < end - 1e-6:
            hi = min(lo + chunk_len, end)
            chunk_ranges.append((lo, hi))
            lo = hi
        workers = _logo_scan_workers()
        skip = _logo_scan_skip()
        if on_progress is not None:
            # 最初のチャンクが終わるまで進捗が出ないと止まって見える
            # ため、開始時点でも一度通知する。
            on_progress(0.0, "scan", 0)
        # 並列時は1ワーカー1スレッド（プロセス並列の方が効く）。
        # workers=1 のときは従来どおり decode_threads を使う。
        worker_threads = (1 if workers > 1
                          else max(1, int(decode_threads)))
        abort = threading.Event()

        def extract_cancelled() -> bool:
            return abort.is_set() or self.cancelled()

        def extract_chunk(lo: float, hi: float):
            return extract_frames(
                path, lo, hi - lo, scan_fps, cw, ch,
                timeout=max(120.0, chunk_len * 2.0),
                cancel_check=extract_cancelled, sar=sar,
                decode_threads=worker_threads, skip_frame=skip)

        scan_started = time.monotonic()
        completed = 0
        try:
            self._check_cancel()
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix="logo-scan") as pool:
                pending: dict[concurrent.futures.Future,
                              tuple[float, float]] = {}
                next_index = 0

                def submit_next() -> None:
                    nonlocal next_index
                    if next_index >= len(chunk_ranges):
                        return
                    lo, hi = chunk_ranges[next_index]
                    next_index += 1
                    self.stats["ffmpeg_calls"] += 1
                    pending[pool.submit(extract_chunk, lo, hi)] = (lo, hi)

                # 同時投入をワーカー数の2倍までに制限し、照合待ちの
                # フレームでメモリが膨らまないようにする。
                for _ in range(min(len(chunk_ranges), workers * 2)):
                    submit_next()
                try:
                    while pending:
                        done, _ = concurrent.futures.wait(
                            pending, timeout=0.5,
                            return_when=concurrent.futures.FIRST_COMPLETED)
                        if not done:
                            self._check_cancel()
                            continue
                        for fut in done:
                            lo, hi = pending.pop(fut)
                            try:
                                frames = fut.result()
                            except DetectionCancelled:
                                raise
                            except Exception as ex:  # 1チャンクの失敗で全体を諦めない
                                self.stats["scan_errors"] += 1
                                _LOG.warning(
                                    "full logo scan chunk failed: "
                                    "%.1f-%.1f: %s",
                                    lo, hi, f"{type(ex).__name__}: {ex}")
                                completed += 1
                                if (self.stats["scan_errors"] >= 3
                                        and not hits):
                                    raise
                            else:
                                self.stats["scan_chunks"] += 1
                                completed += 1
                                for (t, frame) in frames:
                                    self._check_cancel()
                                    rgb = frame.astype(np.float64) / 255.0
                                    gray = _luma(rgb)
                                    edge = _sobel_mag(gray)
                                    res = matcher.score(gray, edge)
                                    self.stats["scan_frames"] += 1
                                    self.stats["coarse_frames"] += 1
                                    sim = float(res.get("similarity", 0.0))
                                    gray_ncc = float(
                                        res.get("gray_ncc", 0.0))
                                    zscore = float(res.get("zscore", 0.0))
                                    if (sim >= FULL_SCAN_SIMILARITY
                                            or (sim >= FULL_SCAN_FALLBACK_SIMILARITY
                                                and gray_ncc >= FULL_SCAN_FALLBACK_GRAY_NCC
                                                and zscore >= FULL_SCAN_FALLBACK_ZSCORE)):
                                        hits.append((float(t), dict(res)))
                                # 低解像度フレームを明示的に解放する。
                                frames.clear()
                                del frames
                                frame = None
                            if on_progress is not None:
                                on_progress(
                                    0.9 * completed / len(chunk_ranges),
                                    "scan", len(hits))
                            if completed % 6 == 0:
                                gc.collect()
                            submit_next()
                except BaseException:
                    # 実行中ffmpegは cancel_check のポーリングで止まる。
                    abort.set()
                    for fut in pending:
                        fut.cancel()
                    raise
        finally:
            # 並列化後はチャンク別デコード時間の合計ではなく、
            # 走査全体の壁時計時間を記録する。
            self.stats["scan_seconds"] += time.monotonic() - scan_started
        self.stats["hits"] += len(hits)
        if not hits:
            self.stats["elapsed"] += time.monotonic() - t_all
            if on_progress is not None:
                on_progress(1.0, "scan", 0)
            return []

        # 連続した当たりをまとめる。低負荷走査は1秒間隔なので、2秒までの
        # 途切れは同じロゴ出現として扱う。
        hits.sort(key=lambda item: item[0])
        clusters: list[list[tuple[float, dict]]] = []
        for t, res in hits:
            if (clusters
                    and t - clusters[-1][-1][0] <= FULL_SCAN_CLUSTER_GAP):
                clusters[-1].append((t, res))
            else:
                clusters.append([(t, res)])
        self.stats["clusters"] += len(clusters)
        # 候補が多い場合も、詳細解析は有望なクラスタに限定する。
        if len(clusters) > max_clusters:
            clusters = sorted(
                clusters,
                key=lambda c: max(r[1].get("similarity", 0.0) for r in c),
                reverse=True)[:max_clusters]
            clusters.sort(key=lambda c: c[0][0])

        refine_started = time.monotonic()
        segments: list[LogoSegment] = []
        for i, cluster in enumerate(clusters):
            self._check_cancel()
            # DetectionCancelled はそのまま呼び出し側（スレッド）へ伝える。
            try:
                refined = self._refine_cluster(
                    path, cluster, pad=FULL_SCAN_REFINE_PAD,
                    limits=(start, end))
            except DetectionCancelled:
                raise
            except Exception as ex:  # noqa: BLE001 - 他の出現の解析を続ける
                self.stats["refine_errors"] += 1
                _LOG.warning(
                    "full logo refine failed: %.1f-%.1f: %s",
                    cluster[0][0], cluster[-1][0],
                    f"{type(ex).__name__}: {ex}")
            else:
                segments.extend(refined)
            self.stats["refine_clusters"] += 1
            if on_progress is not None:
                frac = 0.9 + 0.1 * ((i + 1) / max(1, len(clusters)))
                on_progress(min(1.0, frac), "refine", len(hits))
        refine_seconds = time.monotonic() - refine_started
        self.stats["refine_seconds"] += refine_seconds
        segments = self._merge_segments(segments)
        segments.sort(key=lambda s: (-s.confidence, s.start))
        segments = segments[:max_segments]
        segments.sort(key=lambda s: s.start)
        self.stats["occurrences"] += len(segments)
        self.stats["elapsed"] += time.monotonic() - t_all
        if on_progress is not None:
            on_progress(1.0, "refine", len(hits))
        return segments

    def _search_window(self, path, lo: float, hi: float) -> list[LogoSegment]:
        cw, ch, sar = self.work_shape(path, self.coarse_width)
        # 粗走査なので全体走査と同じくBフレーム省略で速くする
        # （ゲート窓確認の高速化）。詳細解析は全フレームのまま。
        frames = extract_frames(path, lo, hi - lo, self.coarse_fps, cw, ch,
                                self.frame_timeout,
                                cancel_check=self.cancelled, sar=sar,
                                skip_frame=_logo_scan_skip())
        self.stats["ffmpeg_calls"] += 1
        matcher = self.matcher(cw, ch, self.coarse_scales)
        scored = []
        for (t, frame) in frames:
            self._check_cancel()
            if self._already_seen(t, cw):
                continue
            res = self._score_frame(frame, matcher)
            self.stats["coarse_frames"] += 1
            scored.append((t, res))
        hits = [(t, res) for (t, res) in scored
                if self._coarse_hit(res)]
        if not hits:
            return []
        # 連続したヒットをまとめる（粗い走査の間隔の半分を許容）
        clusters: list[list[tuple[float, dict]]] = []
        for t, res in sorted(hits, key=lambda r: r[0]):
            if (clusters and t - clusters[-1][-1][0]
                    <= 1.0 / self.coarse_fps + 0.05):
                clusters[-1].append((t, res))
            else:
                clusters.append([(t, res)])
        out = []
        for cluster in clusters[:8]:
            out.extend(self._refine_cluster(path, cluster))
        return out

    def _refine_cluster(self, path, cluster: list[tuple[float, dict]],
                        *, pad: float = 1.5,
                        limits: tuple[float, float] | None = None
                        ) -> list[LogoSegment]:
        """粗い走査で当たりの前後を細かく解析して区間を求める。

        limits が指定された場合は、その範囲の外をデコードしない
        （指定範囲スキャンで範囲外のロゴを拾わないため）。
        """
        fw, fh, sar = self.work_shape(path, self.fine_width)
        base_scale = max(r["scale"] for (_t, r) in cluster)
        scales = _geometric_scales(max(0.12, base_scale * (1.0 - self.fine_span)),
                                   base_scale * (1.0 + self.fine_span),
                                   self.fine_scale_count)
        pad = max(0.1, float(pad))
        lo = max(0.0, cluster[0][0] - pad)
        hi = cluster[-1][0] + pad
        if limits is not None:
            lo = max(lo, float(limits[0]))
            hi = min(hi, float(limits[1]))
        if hi - lo < 0.05:
            return []
        frames = extract_frames(path, lo, hi - lo, self.fine_fps, fw, fh,
                                self.frame_timeout,
                                cancel_check=self.cancelled, sar=sar)
        self.stats["ffmpeg_calls"] += 1
        matcher = self.matcher(fw, fh, scales)
        rows = []
        for (t, frame) in frames:
            self._check_cancel()
            if self._already_seen(t, fw):
                continue
            res = self._score_frame(frame, matcher)
            self.stats["fine_frames"] += 1
            rows.append((t, res))
        if not rows:
            return []
        segs = []
        run = []
        for (t, res) in rows:
            if res["similarity"] >= self.SEGMENT_SIMILARITY:
                run.append((t, res))
            else:
                if run:
                    segs.append(run)
                run = []
        if run:
            segs.append(run)
        out = []
        for group in segs:
            peak_t, peak_res = max(group, key=lambda r: r[1]["similarity"])
            peak = self._to_match(peak_t, peak_res, fw, fh)
            confs = [self._confidence(r) for (_t, r) in group]
            start = group[0][0] - 0.5 / self.fine_fps
            end = group[-1][0] + 1.0 / self.fine_fps
            out.append(LogoSegment(start=max(0.0, start), end=end, peak=peak,
                                   mean_confidence=float(sum(confs) / len(confs)),
                                   frames=len(group)))
        return out

    def _score_frame(self, frame: np.ndarray, matcher: _Matcher) -> dict:
        rgb = frame.astype(np.float64) / 255.0
        gray = _luma(rgb)
        edge = _sobel_mag(gray)
        return matcher.score(gray, edge)

    def _already_seen(self, t: float, work_width: int) -> bool:
        """同じ動画・解像度で同じ時刻のフレームを二度解析しない。"""
        key = (os.fspath(getattr(self, "_current_path", "")),
               round(float(t), 2), int(work_width))
        if key in self._seen_times:
            return True
        self._seen_times.add(key)
        return False

    @staticmethod
    def _merge_segments(segments: list[LogoSegment]) -> list[LogoSegment]:
        """重なり合う区間をまとめる。"""
        if not segments:
            return []
        segments = sorted(segments, key=lambda s: s.start)
        out = [segments[0]]
        for seg in segments[1:]:
            last = out[-1]
            if seg.start <= last.end + 0.5:
                peak = (seg.peak if seg.peak.similarity > last.peak.similarity
                        else last.peak)
                out[-1] = LogoSegment(
                    start=min(last.start, seg.start), end=max(last.end, seg.end),
                    peak=peak,
                    mean_confidence=max(last.mean_confidence, seg.mean_confidence),
                    frames=last.frames + seg.frames)
            else:
                out.append(seg)
        return out

    # -- 簡易 API --
    def detect_at(self, path, t: float) -> LogoMatch | None:
        """指定時刻の1フレームだけ照合する（検証・単体テスト用）。"""
        self._current_path = path
        fw, fh, sar = self.work_shape(path, self.fine_width)
        frames = extract_frames(path, max(0.0, float(t)), 0.2, 5.0, fw, fh,
                                self.frame_timeout,
                                cancel_check=self.cancelled, sar=sar)
        self.stats["ffmpeg_calls"] += 1
        if not frames:
            return None
        t0, frame = frames[0]
        res = self.match_frame(frame, fw)
        return self._to_match(t0, res, fw, fh)

    def match_thumbnail(self, path, rgb, time_value: float, *,
                        coarse_width: int = 320,
                        fine_width: int = 384) -> ThumbnailLogoResult:
        """取得済みサムネイルのRGB画像を照合する（再デコードなし）。

        サムネイルは保存解像度のアスペクト比のまま取得されているため、
        SARを適用した表示アスペクト比へ引き伸ばしてから照合する。
        粗いスケールで当たりを探し、有望ならその周辺を細かく調べる
        （logo_detection.search の粗走査→詳細解析と同じ考え方）。

        Args:
            path: 元動画のパス（SAR・解像度の取得に使う）。
            rgb: (H, W, 3) の uint8 RGB配列。PILでデコードした画像。
            time_value: このフレームの動画内時刻（秒）。

        Returns:
            ThumbnailLogoResult。ロゴが無ければ confidence が低くなる。
        """
        started = time.monotonic()
        self._current_path = path
        arr = np.asarray(rgb)
        if arr.ndim != 3 or arr.shape[2] < 3:
            raise ValueError("RGB画像(高さ×幅×3)が必要です")
        arr = np.ascontiguousarray(arr[..., :3])

        def _gray_edge(width: int):
            w, h, _sar = self.work_shape(path, width)
            image = Image.fromarray(arr).resize((w, h), Image.LANCZOS)
            gray = _luma(np.asarray(image).astype(np.float64) / 255.0)
            return gray, _sobel_mag(gray)

        cw, ch, _sar = self.work_shape(path, coarse_width)
        gray, edge = _gray_edge(coarse_width)
        coarse = self.matcher(cw, ch, self.coarse_scales).score(gray, edge)
        res = coarse
        if float(coarse.get("similarity", 0.0)) >= self.COARSE_FALLBACK_SIMILARITY:
            base = max(0.12, float(coarse.get("scale", 0.16)))
            scales = _geometric_scales(
                max(0.12, base * (1.0 - self.fine_span)),
                base * (1.0 + self.fine_span), self.fine_scale_count)
            fw, fh, _sar = self.work_shape(path, fine_width)
            gray, edge = _gray_edge(fine_width)
            res = self.matcher(fw, fh, scales).score(gray, edge)
        return ThumbnailLogoResult(
            time=float(time_value),
            similarity=float(res.get("similarity", 0.0)),
            confidence=self._confidence(res),
            scale=float(res.get("scale", 0.0)),
            zscore=float(res.get("zscore", 0.0)),
            gray_ncc=float(res.get("gray_ncc", 0.0)),
            elapsed=time.monotonic() - started)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else float(v))


# ---------------------------------------------------------------------------
# コマンドラインからの単体検証
# ---------------------------------------------------------------------------


def _main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="AT-Xロゴを検出する")
    ap.add_argument("video")
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--duration", type=float, default=60.0)
    ap.add_argument("--ref", default=REF_PATH)
    args = ap.parse_args()
    det = LogoDetector(args.ref)
    segs = det.search(args.video,
                      [(args.start, args.start + args.duration)])
    for s in segs:
        print(f"[{s.start:8.3f} - {s.end:8.3f}] sim={s.similarity:.3f} "
              f"conf={s.confidence:.3f} scale={s.peak.scale:.3f} "
              f"z={s.peak.zscore:.1f} strong={s.strong}")
    print(det.stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(__import__("sys").argv[1:]))
