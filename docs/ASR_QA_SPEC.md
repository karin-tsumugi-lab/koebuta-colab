# Haas-ja-v1.0 誤出力検知（ASR QA ガードレール）仕様書

本書は、`Yomibuta-colab`（`Aratako/Drama-3-Japanese` 朗読・ASMR生成パイプライン）における自己回帰 TTS 特有の致命的破綻を自動検知・リトライ選別するための ASR 検品機構（`asr_qa.py`）の仕様を定める。

---

## 1. 目的と設計方針

1. **自己回帰 TTS 特有の大崩れの自動排除**
   - 秒数検査（`min_expected_sec` / `max_seconds`）だけでは捕捉できない以下の破綻を、音声認識結果との照合で検知し自動リトライする。
     - **無音崩壊（`empty_speech`）**：秒数はあるが吐息・ノイズのみで発話が成立していない。
     - **語尾切れ・早期 EOS（`tail_drop`）**：読点や文途中で終了し、後半が大きく欠落している。
     - **語頭欠落（`head_drop`）**：冒頭数モーラが飲み込まれている。
     - **反復暴走・呪文ループ（`repetition_loop`）**：同一フレーズのループや異常な長尺化。
     - **タグ・キャプション漏出（`prompt_leak`）**：`[囁き]`・`[耳元で]` などの演技タグや先頭 `[caption]` をそのまま音読してしまった事故。
     - **全体崩壊・幻覚（`high_cer`）**：原文と大きく乖離した発話。
2. **表記揺れに対する寛容性（過剰リトライ防止）**
   - ルビ展開済みの期待テキスト（「つめたい」）と ASR の漢字かな交じり出力（「冷たい」）を表層文字のまま比較せず、純 Python 形態素解析器（`janome`）と数値・仮名正規化によって **発音（カタカナ）列同士で DP アライメント**を行う。
   - 3モーラ以下の極短相槌（「うん。」「えっ？」等）は CER 閾値判定から免除し、誤検知による CU 浪費を防ぐ。
3. **全バックエンド共通・GPU VRAM 非干渉・T4 互換**
   - `nyosegawa/speech.cpp` `v0.11.2` 公式ポータブル Linux x64 CPU バイナリ（`speech-0.11.2-linux-x64-cpu.zip`、約 6.2 MiB、AVX2/FMA/F16C、AVX-512 非依存・SHA-256 固定検証）と、`sakasegawa/Haas-ja-v1.0-GGUF`（原モデル：`third-intelligence/Haas-ja-v1.0`, Apache-2.0, 約 616M）を使用する。
   - 既定デバイスを `cpu` とした独立常駐 `speech serve`（`POST /v1/audio/transcriptions`、異常時は `speech asr` 単発 CLI フォールバック）で駆動するため、T4（旧世代 AVX2 CPU）を含む全 Colab ランタイムで `SIGILL` なく動作し、`speech_cpp_gguf` / `llama_cpp_gguf` / `official` の全バックエンドで GPU VRAM を 1 MiB も圧迫しない（なお `device: "auto"` / `"gpu"` 指定時は GitHub Releases の AVX2 ポータブル CUDA 版 `speech` バイナリを使用する）。
   - ※ASR 側の `--keywords` ブーストには期待文を渡さない（崩れた音声から正解語を幻聴して誤出力を見逃すのを防ぐため）。

---

## 2. 設定スキーマ（`settings.json` の `qaOptions`）

`settings.json` で省略した場合は下記既定値（**標準で `enabled: true`**）が適用される。

```json
{
  "qaOptions": {
    "enabled": true,
    "asrQuant": "Q8_0",
    "device": "cpu",
    "maxAttempts": 4,
    "cerThreshold": 0.35,
    "tailDropRatio": 0.25,
    "strict": false,
    "asmrRelax": false,
    "autoRepairTailDrop": true
  }
}
```

| キー | 型 | 既定値 | 許容範囲 | 説明 |
| :--- | :--- | :--- | :--- | :--- |
| `enabled` | `bool` | `true` | `true` / `false` | ASR 誤出力検知の有効／無効 |
| `asrQuant` | `str` | `"Q8_0"` | `"Q8_0"`, `"Q6_K"`, `"Q5_K"`, `"Q4_K"`, `"F16"` | `sakasegawa/Haas-ja-v1.0-GGUF` の量子化種別（SHA-256 固定検証） |
| `device` | `str` | `"cpu"` | `"cpu"`, `"auto"`, `"gpu"` | `speech serve` / `speech asr` の実行デバイス |
| `maxAttempts` | `int` | `4` | `1〜6` | QA 有効時の 1 発話あたり最大生成試行回数 |
| `cerThreshold` | `float` | `0.35` | `0.05〜1.0` | `high_cer` を発火させる正規化カタカナ読み CER 上限 |
| `tailDropRatio` | `float` | `0.25` | `0.10〜0.80` | `tail_drop` を発火させる末尾連続未一致率の下限（最低 4 モーラ以上） |
| `strict` | `bool` | `false` | `true` / `false` | 全試行不通過時にジョブを失敗終了させるか（`false` 時は最良テイク採用＋`W_ASR_QA_MISMATCH` 警告） |
| `asmrRelax` | `bool` | `false` | `true` / `false` | ASMR 向け緩和。句読点・空白区切りの独立した吐息・リップ音フィラー（`んっ` `ふぁっ` `はぁ` `ちゅぷ` 等）を除いた語彙コアで `head_drop` / `tail_drop` / CER を評価し、誤リトライを抑制する |
| `autoRepairTailDrop` | `bool` | `true` | `true` / `false` | Attempt 1・2 が連続して `tail_drop` になった際、Attempt 3 以降で自動的に文中 `[タグ]` を除去し CLI フォールバック時の `max_pause_frames` を `54` へ引き上げて自己修復を試みる |

---

## 3. 異常フラグ判定規則

期待読み列長を $N$、ASR 読み列長を $M$ とする。

| フラグ | 発火条件 |
| :--- | :--- |
| `empty_speech` | $N \ge 4$ かつ $M == 0$ |
| `tail_drop` | $N \ge 8$ かつ $M > 0$ かつ アライメント末尾の連続未一致文字数 $\ge \max(4, \lceil N \cdot \text{tailDropRatio} \rceil)$ |
| `head_drop` | $N \ge 8$ かつ $M > 0$ かつ アライメント先頭の連続未一致文字数 $\ge 4$ |
| `repetition_loop` | ($N \ge 6$ で $M > \max(N+8, \lceil 1.45 N \rceil)$) または ($N < 6$ で $M > \max(12, 3N)$) または 原文に無い 4〜12 文字フレーズの 3 連続反復 |
| `prompt_leak` | $M \ge 4$ かつ 原文読みに含まれないインラインタグ読み（4文字以上）または先頭 `[caption]` 由来フレーズ（6文字以上）が ASR 読みに出現 |
| `high_cer` | $N \ge 6$ で `reading_cer > cerThreshold`（$4 \le N \le 5$ の短文は `> max(cerThreshold, 0.50)`、$N \le 3$ は免除） |

---

## 4. リトライ制御とベストテイク選出順位

1. **即時採用条件**：
   - `seconds >= min_expected_sec` かつ `not hit_max` かつ `qa.passed == true`（全フラグ空）を満たした試行で即確定し、残りのリトライを省略する。
2. **全試行で何らかの警告が残った場合の選出キー（昇順＝小さいほど優先）**：
   1. **致命層**：`max_seconds` 到達、`empty_speech`、`prompt_leak` のいずれも無いこと
   2. **重度層**：`early_eos_suspected`、`tail_drop`、`head_drop`、`repetition_loop` のいずれも無いこと
   3. **QA 合否**：`qa.passed == true` であること
   4. **乖離度**：`reading_cer` が最小であること
   5. **発話長**：`-seconds`（同点時は途切れていない長めのテイクを優先）
3. **マニフェスト記録と部分再生成連携**：
   - 各 `manifest.takes[]` に `qa` オブジェクト（`passed`, `asr_text`, `reading_cer`, `flags`, `asr_elapsed_sec`）を記録する。
   - 不通過のまま採用された発話は `warnings[]` に `W_ASR_QA_MISMATCH` を出力するため、`--ids <発話ID>` でピンポイントに再生成できる。
