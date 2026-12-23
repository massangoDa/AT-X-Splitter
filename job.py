#!/usr/bin/env python3
"""Job model for AT-X Splitter.

This module defines the Job class that holds all information
for processing a single video file.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def format_episode_number(number: int | float) -> str:
    """話番号を表示用のラベル（E01 / E00 / E100 / E01.5）に変換する。

    整数の話番号は従来どおり2桁ゼロ詰めにする。小数の話番号
    （E01.5 などの特殊話数）は丸めて別の話にせず、小数部を残す。
    """
    if isinstance(number, int):
        return f"E{number:02d}"
    n = float(number)
    if n.is_integer():
        return f"E{int(n):02d}"
    # 小数部は最大3桁まで残し、末尾の0は付けない。
    text = f"{n:.3f}".rstrip("0").rstrip(".")
    whole, _, frac = text.partition(".")
    return f"E{int(whole):02d}" + (f".{frac}" if frac else "")


@dataclass
class Job:
    """1ファイル分の情報を保持するモデル。

    Window側の状態（self.src, self.title, self.seasonなど）を
    1つのオブジェクトにまとめたものです。

    Attributes:
        id: Jobの一意なID（登録時にJobManagerが設定）
        src: 入力動画ファイルへのパス
        title: 作品名（ファイル名から抽出）
        season: シーズン番号
        first: 最初の話番号（E01.5 などの特殊話数は小数も可）
        N: 総話数
        D: 動画の総再生時間（秒）
        checked: 各話が分割対象かどうかのフラグ
        long: 各話が「長尺」(2倍)かどうかのフラグ
        vals: 各話の開始時刻・終了時刻の辞書 {(行, 列): 時刻}
              列3=C_S(開始), 列4=C_E(終了)。隣接する話の終了と開始が
              同じ時刻でも、それぞれ独立した境界として別の値を持つ。
              一方を編集・固定しても、もう一方には影響しない。
        expected: 長尺変更時に設定値から計算した予測位置（補正完了でクリア）
        manual: ユーザーが手動修正した境界 {(行, 列), ...}
        locked: ユーザーが固定した境界 {(行, 列), ...}。ドラッグ・自動補正・
                長尺変更の再計算でも移動させない。隣接する同位置の境界へ
                固定状態を伝播させない
        excluded: 自動検出の対象から除外した境界 {(行, 列), ...}。
                自動補正・再検証・候補収集では解析せず、長尺変更などの
                自動再計算でも位置を変えない。手動編集は可能（固定とは
                異なり、ドラッグ・表編集を禁止しない）
        scan_range: 次に手動で実行する境界検出の対象時間範囲
                (開始秒, 終了秒)。None なら動画全体。範囲外の境界・
                手動編集・固定・除外状態には触れない
        snap_candidates: 境界ごとのスナップ候補
                {(行, 列): [BoundaryCandidate, ...]}。自動補正が実際に検出した
                黒フレーム・無音・場面転換・音声変化・既存位置などを保持する
        snap_report: 最後の境界補正の診断情報（atx.BoundaryDecision のリスト）。
                予測位置・候補・探索範囲・採否理由を保持する。UIには出さない
        snap_profile: このJob専用の境界検出条件（atx.SnapperProfile）。
                None ならSnapperの既定値を使う
        logo_scan_state: 読み込み後の自動ロゴ検出の状態。自動補正は
                Jobにつき1回だけ検出する（"none"→"running"→"done"/"failed"）。
                手動の再検出はこの状態に関係なく実行できる
        logo_scan_info: 最後のロゴ検出の実測情報（検出区間・信頼度・
                処理時間など）。表示とログ用で、境界判定には使わない
        logo_occurrences: 動画全体の低負荷探索で見つけたロゴ出現の一覧。
                各出現の時刻・類似度・対応した話・推定境界・既存境界との差・
                採用状況を保持する（表示・診断用）
        logo_hypotheses: ロゴ出現から推定した境界の探索中心
                {(行, 列): dict}。Snapperはこの位置を予測位置として探索し、
                現在値は既存候補として評価する。推定だけで境界を確定しない
        thumbnail_checks: 開始サムネイルとロゴの整合性判定
                {(行, 列): dict}。列は開始(3)。表示と診断用で、この判定
                だけでは vals を変更しない
        thumbnail_probe_results: サムネイル周辺の追加調査で見つけたロゴ区間
                {(行, 列): [dict, ...]}。通常のロゴ検出で見つからない場合だけ
                使う
        thumbnail_probe_done: 追加調査を完了した境界 {(行, 列), ...}。
                同じ境界を何度も再走査しないためのJob単位の記録
        long_user: ユーザーが長尺チェックを明示的に切り替えた話の index。
                long フラグが自動判定由来かユーザー設定由来かを区別する
        anomaly_report: 最後の境界補正後に計算した異常判定レポート
                （atx.AnomalyReport）。報告専用で、境界・長尺を変更しない
        reverify_plan: 手動の局所再検証（Phase 2）で作成した適用前の候補
                （atx.ReverifyPlan）。ユーザーが適用するまで vals / long には
                反映しない。キャンセル・破棄時はNoneへ戻す
        auto_snapshot: 自動補正直後の境界・候補・ロゴ情報の学習用
                スナップショット。最終境界との差分を測るためだけに保持し、
                境界判定には使わない
        status: 現在の処理状態
        last_jobs: 最後の分割結果（Workerから受け渡し用）
        clean: 全話の分割が失敗なく完了したか（一括片付けの可否判定用）
        cleanup_state: 元動画の片付け状態（"pending"/"done"/"failed"）
        cleanup_message: 最後の片付け結果の説明
        snapped: 境界補正が完了しているか（Job単位の表示状態）
        snap_hit: 最後の境界補正で補正した箇所数
        snap_done: 解析が終わった境界 {(行, 列), ...}（確定・未検出を問わない）
        snap_active: いま解析中の境界 (行, 列)。なければNone
        completed_count: 最後の分割で作成できた話数
        progress: 実行中（または最後）の処理の進捗（0-100）
        job_rows: 実行中の分割対象の行index
        job_index: 実行中の分割で処理済みの話数
    """

    id: Optional[str] = field(default=None, repr=False, compare=False)
    src: Optional[Path] = None
    title: str = ""
    season: int = 1
    first: int | float = 1
    N: int = 1
    D: float = 0.0
    checked: list[bool] = field(default_factory=lambda: [True])
    long: list[bool] = field(default_factory=lambda: [False])
    vals: dict[tuple[int, int], float] = field(default_factory=dict)
    # 長尺設定を変えたときに、設定値から計算した「予測位置」を保持する。
    # vals は画面上の現在値（再計算・検出結果）であり、両者を分けることで
    # 過去の検出誤差を予測位置へ累積させない。補正完了時にクリアする。
    expected: dict[tuple[int, int], float] = field(
        default_factory=dict, repr=False, compare=False)
    # ユーザーが手動で修正した境界。自動補正では明確な根拠が無い限り
    # 上書きしない（既存の手動修正を尊重する）。
    manual: set[tuple[int, int]] = field(
        default_factory=set, repr=False, compare=False)
    # 固定した境界。ユーザーが明示的に解除するまで、ドラッグ・自動補正・
    # 長尺設定変更による再計算のいずれでも位置を動かさない。
    locked: set[tuple[int, int]] = field(
        default_factory=set, repr=False, compare=False)
    # 自動検出の対象から除外した境界。固定と違い、手動編集（ドラッグ・
    # 表入力）は許可する。自動補正・再検証・長尺変更の再計算では動かさない。
    excluded: set[tuple[int, int]] = field(
        default_factory=set, repr=False, compare=False)
    # 次に手動実行する検出の対象範囲 (開始秒, 終了秒)。Job単位で保持し、
    # Jobを切り替えても設定中の範囲を復元できるようにする。
    scan_range: Optional[tuple[float, float]] = field(
        default=None, repr=False, compare=False)
    # 自動補正が検出したスナップ候補。atx.BoundaryCandidate を保持するが、
    # job.py から atx.py をimportしないよう型は緩くしておく。
    snap_candidates: dict[tuple[int, int], list] = field(
        default_factory=dict, repr=False, compare=False)
    status: str = "empty"  # "empty", "loaded", "snapping", "running", "completed"
    last_jobs: list[tuple[float, float, Path]] = field(default_factory=list)
    # 一括片付けは表示中のJobではなくJob単位の状態で判定する。
    clean: bool = field(default=False, repr=False, compare=False)
    cleanup_state: str = field(default="pending", repr=False, compare=False)
    cleanup_message: str = field(default="", repr=False, compare=False)
    # 表示・進捗の状態もJob単位で保持する。処理中に別のJobへ切り替えても、
    # 表示中のJobとバックグラウンド処理中のJobの状態を混同しないため。
    snapped: bool = field(default=False, repr=False, compare=False)
    snap_hit: int = field(default=0, repr=False, compare=False)
    # 境界補正の進行状態。確定した位置そのものは vals にだけ書き込み、
    # ここには「どの境界まで解析したか」だけを保持する。
    snap_done: set[tuple[int, int]] = field(default_factory=set, repr=False, compare=False)
    snap_active: Optional[tuple[int, int]] = field(default=None, repr=False, compare=False)
    # 最後の補正が対象にした開始行（None=全話）。長尺変更後の部分再検証で
    # チップの分母（対象境界数）を正しく表示するために使う。
    snap_scope_start: Optional[int] = field(default=None, repr=False, compare=False)
    # 部分再検証で実際に解析した境界数（先頭話の開始は対象外なので
    # 2*(N-start) とは一致しない）。
    snap_scope_total: Optional[int] = field(default=None, repr=False, compare=False)
    # 境界検出の診断情報（atx.BoundaryDecision）。UIには表示しない。
    # job.py から atx.py をimportしないよう型は緩くしておく。
    snap_report: list = field(default_factory=list, repr=False, compare=False)
    # Jobごとの検出条件（atx.SnapperProfile）。未設定ならSnapperの既定値。
    snap_profile: Optional[object] = field(default=None, repr=False, compare=False)
    # 読み込み後の自動ロゴ検出の状態。自動補正の開始前に1回だけ実行し、
    # 同じ動画を何度もスキャンしないためのJob単位の記録。
    logo_scan_state: str = field(default="none", repr=False, compare=False)
    # 最後のロゴ検出の実測情報（検出区間・信頼度・処理時間など）。
    # 表示とログ用で、境界判定そのものには使わない。
    logo_scan_info: dict = field(
        default_factory=dict, repr=False, compare=False)
    # 動画全体のロゴ探索で見つけた出現と、境界の推定（表示・診断用）。
    # 推定はSnapperの探索中心に使うが、これだけで境界を確定しない。
    logo_occurrences: list = field(
        default_factory=list, repr=False, compare=False)
    logo_hypotheses: dict = field(
        default_factory=dict, repr=False, compare=False)
    # ロゴ間隔から長尺と判定できた行（先頭・最終話のみ）。
    # 補正後の長さ実測でフラグを消さないための根拠として保持する。
    logo_long_rows: set = field(
        default_factory=set, repr=False, compare=False)
    # 開始サムネイルとAT-Xロゴの整合性判定（表示・診断用）。
    # 判定だけで境界位置を変更しない。
    thumbnail_checks: dict = field(
        default_factory=dict, repr=False, compare=False)
    # サムネイル周辺の追加調査の結果と完了記録。追加調査はロゴが
    # 見つからない境界だけを対象にし、通常のロゴ検出結果を置き換えない。
    thumbnail_probe_results: dict = field(
        default_factory=dict, repr=False, compare=False)
    thumbnail_probe_done: set = field(
        default_factory=set, repr=False, compare=False)
    # ユーザーが長尺チェックを切り替えた話。自動判定（on_snapped）と
    # ユーザー設定を区別するための出所情報で、判定結果そのものではない。
    long_user: set[int] = field(default_factory=set, repr=False, compare=False)
    # Phase 1の異常判定レポート（atx.AnomalyReport）。報告専用で、この
    # レポートを計算しても vals / long / manual / locked は変更しない。
    anomaly_report: Optional[object] = field(
        default=None, repr=False, compare=False)
    # Phase 2の局所再検証で作成した「適用前」の候補。ユーザーが確認して
    # 適用するまで、境界・長尺・補正状態には一切反映しない。Job単位で
    # 保持するため、別Jobへ切り替えても取り違えない。
    reverify_plan: Optional[object] = field(
        default=None, repr=False, compare=False)
    auto_snapshot: Optional[dict] = field(
        default=None, repr=False, compare=False)
    completed_count: int = field(default=0, repr=False, compare=False)
    progress: int = field(default=0, repr=False, compare=False)
    job_rows: list[int] = field(default_factory=list, repr=False, compare=False)
    job_index: int = field(default=0, repr=False, compare=False)

    # Column constants (matching Win class)
    C_S = 3  # Start time column
    C_E = 4  # End time column

    def __post_init__(self) -> None:
        """Initialize derived/default values after dataclass init."""
        # Ensure vals is properly initialized as empty dict
        if not isinstance(self.vals, dict):
            self.vals = {}
        # Ensure N >= 1 for default checked list size
        if self.N < 1:
            self.N = 1
        # Initialize checked and long lists based on N
        if len(self.checked) != self.N:
            self.checked = [True] * self.N
        if len(self.long) != self.N:
            self.long = [False] * self.N

    def reset_for_new_file(self) -> None:
        """Initialize or reset job for a new video file."""
        self.checked = [True] * self.N
        self.long = [False] * self.N
        self.vals = {}
        self.expected = {}
        self.manual = set()
        self.locked = set()
        self.excluded = set()
        self.scan_range = None
        self.snap_candidates = {}
        self.status = "loaded"
        self.last_jobs = []
        self.clean = False
        self.cleanup_state = "pending"
        self.cleanup_message = ""
        self.snapped = False
        self.snap_hit = 0
        self.snap_done = set()
        self.snap_active = None
        self.snap_scope_start = None
        self.snap_scope_total = None
        self.snap_report = []
        self.snap_profile = None
        self.logo_scan_state = "none"
        self.logo_scan_info = {}
        self.logo_occurrences = []
        self.logo_hypotheses = {}
        self.thumbnail_checks = {}
        self.thumbnail_probe_results = {}
        self.thumbnail_probe_done = set()
        self.long_user = set()
        self.anomaly_report = None
        self.reverify_plan = None
        self.auto_snapshot = None
        self.completed_count = 0
        self.progress = 0
        self.job_rows = []
        self.job_index = 0

    @property
    def out_dir(self) -> Path:
        """分割先ディレクトリのパス（srcの親ディレクトリ下の作品名フォルダ）"""
        if self.src is None:
            return Path(".")
        return self.src.parent / self.title

    def episode_number(self, index: int) -> int | float:
        """0始まりの行indexに対応する話番号を返す。

        話番号の計算元はファイル名から読み取った `first`。カット一覧の
        行index・FilmStripのカットindexはどちらもこの関数を経由する。
        """
        return self.first + index

    def episode_label(self, index: int) -> str:
        """0始まりの行indexに対応する表示用の話数ラベルを返す。"""
        return format_episode_number(self.episode_number(index))

    def output_name(self, index: int) -> str:
        """指定された話番号の出力ファイル名を生成"""
        return f"{self.title} - S{self.season:02d}{self.episode_label(index)}.mp4"

    def get_value(self, row: int, col: int, default: float = 0.0) -> float:
        """vals辞書から値を取得"""
        return self.vals.get((row, col), default)

    def set_value(self, row: int, col: int, value: float) -> None:
        """vals辞書に値を設定"""
        self.vals[(row, col)] = value

    def get_bounds_for_snapper(self) -> list[tuple[int, int, float]]:
        """Snapperへ渡すための境界データを取得

        Returns:
            [(行, 列(3=開始or4=終了), 時刻), ...]
            列3は開始時間、列4は終了時間
        """
        bounds = []
        for r in range(self.N):
            s = self.get_value(r, self.C_S)
            e = self.get_value(r, self.C_E)
            if s > 0 or e > 0:  # Only add if data exists
                if s > 0:
                    bounds.append((r, self.C_S, s))
                if e > 0:
                    bounds.append((r, self.C_E, e))
        return bounds

    def get_snapper_duration(self) -> float:
        """Snapperへ渡すための総再生時間"""
        return self.D

    def get_work_jobs(self, checked_only: bool = True) -> list[tuple[float, float, Path]]:
        """Workerへ渡すためのジョブリストを取得"""
        jobs = []
        for r in range(self.N):
            if checked_only and not self.checked[r]:
                continue
            s = self.get_value(r, self.C_S)
            e = self.get_value(r, self.C_E)
            if e > s:
                jobs.append((s, e, self.out_dir / self.output_name(r)))
        return jobs