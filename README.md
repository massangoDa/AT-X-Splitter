# AT-X Splitter

AT-Xの一挙放送などを録画した長い動画ファイルを、話ごとに分割するためのデスクトップツールです。

黒フレーム・無音・場面転換・音声変化に加えて、話の冒頭に表示されるAT-Xロゴの位置を検出し、開始境界の推定に使います。初回長尺や話数が不規則な構成でも、ロゴ列の順序と間隔から対応付けを行います。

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

## 実行

```sh
python atx.py
```

## テスト

```sh
python -m unittest test_logo_sequence test_paint_guard test_logo_gate_parallel -v
```
