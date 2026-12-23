#!/usr/bin/env python3
"""境界候補の評価、異常判定、局所再検証計画。

ffmpegやGUIには依存しない。Snapperが集めた候補・診断情報とJobの
現在値から、スコア、要確認判定、適用前プランを組み立てる。
境界値そのものはここでは変更しない。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace

from boundary_candidates import (
    AUDIO_CHANGE_WEIGHT,
    BLACK_WEIGHT,
    BoundaryCandidate,
    DURATION_WEIGHT,
    EVIDENCE_MIN,
    EXISTING_BONUS,
    LENGTH_PRIOR_WEIGHT,
    LOGO_MIN_CONFIDENCE,
    LOGO_WEIGHT,
    MANUAL_BONUS,
    MANUAL_OVERRIDE_EVIDENCE,
    MAX_WEAK_SHIFT,
    MOVE_EVIDENCE_MIN,
    PRIOR_SIGMA,
    PRIOR_WEIGHT,
    SCENE_CHANGE_WEIGHT,
    SILENCE_WEIGHT,
    STRONG_EVIDENCE_MIN,
    SWITCH_MARGIN,
    THUMB_LOGO_SUPPORT_WEIGHT,
)
from boundary_logic import _median, build_cuts
from job import format_episode_number
from time_utils import fmt


MIN_GAP = 30.0   # 前の話の終わりから、次の話の開始までの最低秒数
MIN_END_LEN = 15.0   # 1話の開始から終了までに必要な最低秒数（誤検出の暴走を防ぐ）
WINDOWS = (60.0, 240.0, 480.0)   # 検索範囲(前後秒)。開始境界は見つからなければ順に広げる
BLACK_RE = re.compile(r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)")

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


def strong_end_rescue_candidate(candidates, exp, existing_evidence, profile,
                                *, max_shift=90.0):
    """予測から少し離れた強い終了候補を救済する。

    終了位置は作品ごとに本編長が30〜60秒ずれることがあり、予測近さの
    priorだけで見ると、予測近くの場面転換だけの候補や根拠なし既存値が、
    黒フレーム満点・無音満点の正しい候補に勝ってしまう。既存値に根拠が
    無い場合に限り、予測から90秒以内で黒または無音がほぼ満点の候補を
    返す。最終話は特番・末尾余りの影響が大きいため呼び出し側で除外する。
    """
    if existing_evidence >= profile.evidence_min:
        return None
    pool = []
    for cand in candidates or ():
        if cand.existing or cand.manual or cand.duration:
            continue
        if abs(float(cand.pos) - float(exp)) > max_shift:
            continue
        if profile.evidence(cand) < profile.move_evidence_min:
            continue
        if cand.black < 0.95 and cand.silence < 0.95:
            continue
        pool.append(cand)
    if not pool:
        return None
    return max(pool, key=lambda c: (
        profile.evidence(c), -abs(float(c.pos) - float(exp))))


def strong_long_end_candidate(candidates, exp, next_start, profile):
    """長尺話の終了を、予測より後ろの強い候補から拾う。

    長尺は「通常話の2倍」とは限らない（1時間枠で本編58分など）。
    予測位置近くのCM暗転を採用してしまうため、次話開始の30秒前までに
    黒+無音で証拠70以上の候補があれば、最も強いものを返す。
    """
    if next_start is None:
        return None
    pool = []
    for cand in candidates or ():
        if cand.existing or cand.manual or cand.duration:
            continue
        if not (float(exp) + 120.0 < float(cand.pos)
                <= float(next_start) - 30.0):
            continue
        if cand.black <= 0.0 or cand.silence <= 0.0:
            continue
        if profile.evidence(cand) < profile.strong_evidence_min:
            continue
        pool.append(cand)
    if not pool:
        return None
    return max(pool, key=lambda c: (profile.evidence(c), float(c.pos)))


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
