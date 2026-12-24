# AT-X Splitter

AT-Xの一挙放送などを録画した長い動画ファイルを、話ごとに分割するためのデスクトップツールです。

黒フレーム・無音・場面転換・音声変化に加えて、話の冒頭に表示されるAT-Xロゴの位置を検出し、開始境界の推定に使います。初回長尺や話数が不規則な構成でも、ロゴ列の順序と間隔から対応付けを行います。

![AT-X Splitterの画面](docs/screenshot.png)

最終話だけ長尺の例。ロゴ列から開始位置を対応付け、E12を長尺として分割しています。

![最終話が長尺の画面](docs/screenshot-long-final.png)

初回が1時間スペシャル（本編約48分）で第2話以降が約24分の構成でも、ロゴ間隔から長尺を自動判定して境界を揃えた例です。

## 必要なもの

- Python 3
- PySide6
- NumPy
- Pillow
- ffmpeg / ffprobe
- mpv（プレビュー用）

## ロゴ参照画像

ロゴ検出には参照画像 `assets/opening_refs/atx_logo.png` が必要です。
放送映像から切り出した画像のため、このリポジトリには含めていません。
自分の録画からAT-Xロゴが表示されているフレームを切り出して、上記のパスに配置してください。

## 開始位置サムネイルの見方

開始位置のサムネイルは、各話の開始境界の5秒前を表示しています。
AT-Xロゴは本編開始の直前に表示されるため、サムネイルにロゴが写っているのが正常で、開始位置が合っている証拠です。ズレているわけではありません。

逆に、サムネイルにアニメの本編映像が写っている場合は、開始境界が後ろにズレている可能性があります。「ロゴ✓」の表示もあわせて確認してください。
なお、第1話は録画開始直後でロゴが写らない場合があります。

## 実行

```sh
python atx.py
```

## テスト

```sh
python -m unittest test_module_imports test_boundary_logic test_boundary_analysis test_logo_learning test_logo_sequence test_paint_guard test_logo_gate_parallel -v
```
