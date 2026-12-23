#!/usr/bin/env python3
"""境界候補のモデルと評価重み。

Snapper、ロゴ対応付け、タイムラインの吸着候補で共有する。
候補そのものは位置と根拠だけを持ち、検出処理は行わない。
"""

from __future__ import annotations

from dataclasses import dataclass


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


def adjacent_candidate(candidates, current, direction, *, eps=1e-3):
    """現在位置から指定方向にある最も近い候補を返す。

    direction < 0 は前、direction > 0 は次の候補。候補が無ければ None。
    同位置の候補は現在位置として扱い、飛ばす。
    """
    current = float(current)
    if direction < 0:
        pool = [c for c in candidates or ()
                if float(c.pos) < current - eps]
        return max(pool, key=lambda c: float(c.pos)) if pool else None
    if direction > 0:
        pool = [c for c in candidates or ()
                if float(c.pos) > current + eps]
        return min(pool, key=lambda c: float(c.pos)) if pool else None
    return None
