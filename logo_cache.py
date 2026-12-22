#!/usr/bin/env python3
"""AT-Xロゴ全体走査結果（生のロゴ区間）の永続キャッシュ。

キャッシュするのは ``LogoDetector.search_full`` が返す ``segments`` だけである。
話への対応付け（``map_logo_occurrences``）は話数・境界値・固定/除外に依存し、
計算も安いため、毎回やり直す。こうすると、話数推定や境界を編集しても
高価な全体走査の結果は無効化されない。

設計上の約束:

- キーは「解決済み絶対パス + ファイルサイズ + mtime_ns + 走査範囲 +
  走査パラメータ指紋」。全ファイルハッシュは22GB読むので使わない。
- 不完全な走査（scan_errors / refine_errors > 0）は保存しない。
  件数判定を汚すためである。
- 読み込み失敗・破損・schema不一致は例外にせず、キャッシュなしとして扱う。
  キャッシュは最適化であり、失敗しても通常走査へフォールバックする。
- 書き込みは同一ディレクトリ内の一時ファイル + ``os.replace`` で原子的。
- 手動再検出は読み込みをバイパスし、結果でキャッシュを更新する
  （呼び出し側が ``load`` を呼ばずに ``store`` だけ呼ぶ）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

# 検出ロジックの意味が変わる変更を入れたら上げる。古いキャッシュは
# 指紋が変わるため自動的に使われなくなる（ファイル自体は残る）。
LOGO_CACHE_VERSION = 1
LOGO_CACHE_SCHEMA = 1
CACHE_DIR_ENV = "ATX_LOGO_CACHE_DIR"

# search_full へ渡され得る走査パラメータのうち、結果に影響するもの。
# decode_threads / chunk_seconds は速度だけに影響し結果は変わらないため含めない。
_SCAN_PARAM_KEYS = (
    "scan_fps",
    "scan_width",
    "max_segments",
    "max_clusters",
)


def default_cache_dir() -> Path:
    """キャッシュ置き場を返す（作成はしない）。

    ``ATX_LOGO_CACHE_DIR`` があればそれを優先する。無ければ
    ``$XDG_CACHE_HOME/atx-splitter/logo-scan``、さらに無ければ
    ``~/.cache/atx-splitter/logo-scan``。
    """
    env = os.environ.get(CACHE_DIR_ENV)
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "atx-splitter" / "logo-scan"


def _file_sha256(path: Path) -> str:
    """小さいファイル（参照ロゴ画像）用のハッシュ。読めなければ空文字。"""
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def scan_params_fingerprint(detector: Any = None,
                            scan_kwargs: Optional[Mapping[str, Any]] = None) -> str:
    """走査結果に影響するパラメータの指紋を作る。

    ``logo_detection`` の FULL_SCAN_* 定数と閾値、検出器の属性、
    参照ロゴ画像の内容ハッシュ、呼び出し側が上書きした走査パラメータを含む。
    """
    params: dict[str, Any] = {"cache_version": LOGO_CACHE_VERSION}
    try:
        import logo_detection as ld

        for name in (
            "FULL_SCAN_FPS",
            "FULL_SCAN_WIDTH",
            "FULL_SCAN_MAX_SEGMENTS",
            "FULL_SCAN_MAX_CLUSTERS",
            "FULL_SCAN_CLUSTER_GAP",
            "FULL_SCAN_SIMILARITY",
            "FULL_SCAN_FALLBACK_SIMILARITY",
            "FULL_SCAN_FALLBACK_GRAY_NCC",
            "FULL_SCAN_FALLBACK_ZSCORE",
            "FULL_SCAN_SCALES",
        ):
            value = getattr(ld, name, None)
            params[name] = list(value) if isinstance(value, tuple) else value
        params["segment_similarity"] = getattr(
            ld.LogoDetector, "SEGMENT_SIMILARITY", None)
        params["coarse_similarity"] = getattr(
            ld.LogoDetector, "COARSE_SIMILARITY", None)
        params["coarse_fallback_similarity"] = getattr(
            ld.LogoDetector, "COARSE_FALLBACK_SIMILARITY", None)
    except Exception:  # noqa: BLE001 - 指紋が作れなくても走査自体は止めない
        params["logo_detection"] = "unavailable"

    if detector is not None:
        for name in (
            "coarse_width",
            "fine_width",
            "coarse_fps",
            "fine_fps",
            "fine_span",
            "fine_scale_count",
        ):
            if hasattr(detector, name):
                params[f"detector.{name}"] = getattr(detector, name)
        scales = getattr(detector, "coarse_scales", None)
        if scales is not None:
            params["detector.coarse_scales"] = [float(s) for s in scales]
        ref_path = getattr(detector, "ref_path", None)
        if ref_path:
            params["detector.ref_sha256"] = _file_sha256(Path(ref_path))

    if scan_kwargs:
        for key in _SCAN_PARAM_KEYS:
            if key in scan_kwargs:
                params[f"scan.{key}"] = scan_kwargs[key]

    blob = json.dumps(params, sort_keys=True, ensure_ascii=False,
                      default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def segment_to_dict(seg: Any) -> dict[str, Any]:
    """LogoSegment を JSON 化できる dict にする。"""
    peak = seg.peak
    return {
        "start": float(seg.start),
        "end": float(seg.end),
        "mean_confidence": float(seg.mean_confidence),
        "frames": int(seg.frames),
        "peak": {
            "time": float(peak.time),
            "similarity": float(peak.similarity),
            "confidence": float(peak.confidence),
            "scale": float(peak.scale),
            "center": [float(peak.center[0]), float(peak.center[1])],
            "zscore": float(peak.zscore),
        },
    }


def segment_from_dict(data: Mapping[str, Any]):
    """dict から LogoSegment を復元する。不正なら ValueError。"""
    from logo_detection import LogoMatch, LogoSegment

    peak = data["peak"]
    center = peak["center"]
    seg = LogoSegment(
        start=float(data["start"]),
        end=float(data["end"]),
        peak=LogoMatch(
            time=float(peak["time"]),
            similarity=float(peak["similarity"]),
            confidence=float(peak["confidence"]),
            scale=float(peak["scale"]),
            center=(float(center[0]), float(center[1])),
            zscore=float(peak["zscore"]),
        ),
        mean_confidence=float(data["mean_confidence"]),
        frames=int(data.get("frames", 0)),
    )
    values = (
        seg.start, seg.end, seg.mean_confidence,
        seg.peak.time, seg.peak.similarity, seg.peak.confidence,
        seg.peak.scale, seg.peak.center[0], seg.peak.center[1],
        seg.peak.zscore,
    )
    if not all(math.isfinite(v) for v in values):
        raise ValueError("segment contains non-finite value")
    if seg.start < 0.0 or seg.end < seg.start:
        raise ValueError("segment range is invalid")
    return seg


@dataclass(frozen=True)
class CachedLogoScan:
    """キャッシュから復元した全体走査結果。"""

    segments: list
    stats: dict
    scan_range: tuple[float, float]
    created_at: float
    cache_path: Path
    key: str


class LogoScanCache:
    """生のロゴ区間だけを保存するファイルキャッシュ。"""

    def __init__(self, root: Optional[Path | str] = None):
        self.root = Path(root).expanduser() if root else default_cache_dir()

    # -- キー ---------------------------------------------------------------

    def _source_identity(self, src: Path | str) -> Optional[dict[str, Any]]:
        try:
            resolved = Path(src).expanduser().resolve()
            st = resolved.stat()
        except OSError:
            return None
        return {
            "path": str(resolved),
            "size": int(st.st_size),
            "mtime_ns": int(st.st_mtime_ns),
        }

    def cache_key(self, src: Path | str, lo: float, hi: float,
                  fingerprint: str) -> Optional[str]:
        identity = self._source_identity(src)
        if identity is None:
            return None
        payload = {
            "schema": LOGO_CACHE_SCHEMA,
            "source": identity,
            # 範囲はミリ秒単位に丸める。浮動小数点の微差でミスしないため。
            "range": [round(float(lo), 3), round(float(hi), 3)],
            "fingerprint": str(fingerprint),
        }
        blob = json.dumps(payload, sort_keys=True,
                          ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def cache_path(self, key: str) -> Path:
        return self.root / f"{key}.json"

    # -- 読み込み -------------------------------------------------------------

    def load(self, src: Path | str, lo: float, hi: float,
             fingerprint: str) -> Optional[CachedLogoScan]:
        """キャッシュがあれば復元して返す。無ければ None（例外は出さない）。"""
        key = self.cache_key(src, lo, hi, fingerprint)
        if key is None:
            return None
        path = self.cache_path(key)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if int(payload.get("schema", 0)) != LOGO_CACHE_SCHEMA:
                return None
            if not payload.get("complete"):
                return None
            if str(payload.get("fingerprint", "")) != str(fingerprint):
                return None
            # キーに含めたはずだが、念のため中身とも照合する。
            identity = self._source_identity(src)
            if identity is None or payload.get("source") != identity:
                return None
            rng = payload["range"]
            if (abs(float(rng[0]) - float(lo)) > 0.001
                    or abs(float(rng[1]) - float(hi)) > 0.001):
                return None
            segments = [segment_from_dict(s) for s in payload["segments"]]
            segments.sort(key=lambda s: s.start)
            stats = dict(payload.get("stats") or {})
            return CachedLogoScan(
                segments=segments,
                stats=stats,
                scan_range=(float(rng[0]), float(rng[1])),
                created_at=float(payload.get("created_at", 0.0)),
                cache_path=path,
                key=key,
            )
        except Exception:  # noqa: BLE001 - 破損キャッシュは通常走査へ戻す
            return None

    # -- 保存 -----------------------------------------------------------------

    @staticmethod
    def is_complete(stats: Optional[Mapping[str, Any]]) -> bool:
        """保存してよい完全な走査かどうか。"""
        stats = stats or {}
        try:
            return (int(stats.get("scan_errors", 0) or 0) == 0
                    and int(stats.get("refine_errors", 0) or 0) == 0)
        except (TypeError, ValueError):
            return False

    def store(self, src: Path | str, lo: float, hi: float,
              fingerprint: str, segments: Sequence[Any],
              stats: Optional[Mapping[str, Any]] = None) -> Optional[Path]:
        """完全な走査結果だけを保存する。保存したらパス、しなければ None。"""
        if not self.is_complete(stats):
            return None
        identity = self._source_identity(src)
        key = self.cache_key(src, lo, hi, fingerprint)
        if identity is None or key is None:
            return None
        payload = {
            "schema": LOGO_CACHE_SCHEMA,
            "complete": True,
            "created_at": time.time(),
            "source": identity,
            "range": [round(float(lo), 3), round(float(hi), 3)],
            "fingerprint": str(fingerprint),
            "stats": dict(stats or {}),
            "segments": [segment_to_dict(s) for s in segments],
        }
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            dest = self.cache_path(key)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{key}.", suffix=".tmp", dir=str(self.root))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False,
                              separators=(",", ":"))
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_name, dest)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return dest
        except Exception:  # noqa: BLE001 - 保存失敗で走査結果自体は捨てない
            return None

    # -- 管理 -----------------------------------------------------------------

    def clear(self) -> int:
        """このキャッシュディレクトリ内のJSONを全て消し、件数を返す。"""
        removed = 0
        try:
            entries = list(self.root.glob("*.json"))
        except OSError:
            return 0
        for path in entries:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        return removed


__all__ = [
    "CACHE_DIR_ENV",
    "LOGO_CACHE_SCHEMA",
    "LOGO_CACHE_VERSION",
    "CachedLogoScan",
    "LogoScanCache",
    "default_cache_dir",
    "scan_params_fingerprint",
    "segment_from_dict",
    "segment_to_dict",
]
