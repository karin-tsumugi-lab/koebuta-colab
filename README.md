# Yomibuta（Drama-3-Japanese 対応版）

Yomibuta は、Koebuta v3 の朗読生成パイプラインを基盤に、**`Aratako/Drama-3-Japanese`**（Fish Audio Drama 3 日本語特化モデル）を Google Colab GPU 上で連続駆動・結合して朗読音声（**44.1 kHz / 1ch / 16bit PCM**）を制作するツール群です。

---

## バックエンドの使い分け

| モード | 設定 (`backend` / `quant`) | 推奨 Colab GPU | 特徴 |
|---|---|---|---|
| **CU 節約・テスト／声クローン軽量** | `speech_cpp_gguf` / `IQ3_XXS` | **T4 (16 GB)** / L4 | GitHub Releases（`yomibuta-runtime-v1`）の事前ビルド済み AVX2 ポータブル CUDA バイナリ（`speech_cuda13_sm75_80_86_89_avx2.gz`）を Colab 側で SHA-256 検証付き自動取得（**0 秒ビルド**）。常駐 `speech serve` で **T4 RTFx 1.07〜1.41**、**L4 約 1.9**。VoiceDesign / Voice Cloning 両対応（詳細は [実測ベンチマーク](docs/BENCHMARKS.md)） |
| **L4 高品位・VoiceDesign** | `llama_cpp_gguf` / `Q4_K_M` | **L4 (24 GB)** / A100 | GitHub Releases の事前ビルド済み `llama-server`（CUDA `sm_80;89` / AVX2）＋ `mradermacher/Drama-3-Japanese-GGUF`（`Q4_K_M` + `mmproj-f16`）を `--cpu-moe --moe-cache-mib 10240` で常駐駆動。**L4 で RTFx 1.03〜1.33**（実時間超え）、量子化ザラつき・間延びを抑えた高品位音声（現在 `voiceMode: "design"` 専用） |
| **本番・最高品質（公式重み）** | `official` / `none` | **G4 (96 GB)** / H100 等 (`sm_89+`) | `sglang-omni`（Python 3.12 分離 venv 自動構築）で `Aratako/Drama-3-Japanese` 公式重み（`bsgemm-moe` / `fp8e4nv`）を直接推論（※Ampere 世代の A100 `sm_80` は `fp8e4nv` 非対応のため GGUF 経路を使用） |

---

## 制作フロー（4 ステップ）

1. **声を用意する（`voice_kit/`）**
   - [voice_kit/README.md](voice_kit/README.md) の手順でシード違いの候補 WAV を試作し、`--adopt` で `transcript` 自動転記済みの `settings.json` を生成します（最大 3 クリップまで拡張可）。
2. **原稿を `schema_version: 2` シナリオ JSON にする（`prompts/`）**
   - [02_CHAT_PROMPT_DRAMA3.md](prompts/02_CHAT_PROMPT_DRAMA3.md) と原稿をチャット AI へ渡します。
   - 演技・非言語表現は [TAG_LIST.md](prompts/TAG_LIST.md) の公式タグを `tts_text` へ記述します（`schema_version: 1` シナリオも下位互換で読み込み可能）。
3. **HTML エディタで確認・調整する（任意）**
   - [Yomibuta_Scenario_Inspector_v4.html](Yomibuta_Scenario_Inspector_v4.html) をブラウザで開き、`schema_version: 1 / 2`、追加ルビ、`scene_caption`、3 クリップ参照音声＋`transcript` を編集します。
   - 話者欄で設定した `speakers[].reference_clips` は `settings.json` 側で `voices` を省略した場合に CLI がそのまま参照します。また「⚙ 生成設定」ダイアログの **「📤 CLI settings.json 出力」** から CLI 用の `settings.json` を直接書き出せます（シナリオ内の `koebuta_settings` 自体はエディタ／Notebook 用の保持項目であり、CLI 実行時は `--settings` の JSON が正となります）。
4. **CLI で朗読音声を検査・生成する（`cli/`）**
   ```bash
   # 事前検査（GPU 不使用：構文・未学習タグ・参照 transcript・ルビ確認）
   python3 cli/yomibuta_generate.py \
     --scenario examples/mvp_scenario_v2.json \
     --settings examples/mvp_settings_clone.json \
     --dry-run

   # Colab T4 で生成・回収・SHA-256 二重検証・ランタイム自動停止
   python3 cli/yomibuta_generate.py \
     --scenario examples/mvp_scenario_v2.json \
     --settings examples/mvp_settings_clone.json \
     --session work-sess --job run01 --out works/my_book/run01 \
     --new --gpu T4 --stop-after-download

   # 通信断などで回収前に中断した出力フォルダーからの回収専用リカバリ（推論実行中はランタイムを止めず待機案内）
   python3 cli/yomibuta_generate.py \
     --recover works/my_book/run01 --stop-after-download
   ```
   - 標準で **`Haas-ja-v1.0` による誤出力検知（ASR QA ガードレール）** が有効化されており、語尾切れ・無音崩壊・反復暴走・演出タグの誤読上げを自動検知してシードを変えながらリトライ選別します（詳細は [ASR QA 仕様書](docs/ASR_QA_SPEC.md)）。
   - 部分再生成は `--ids t0010,t0040` で発話単位指定が可能です。推論バイナリは Colab ランタイム内に自動キャッシュされるほか、`speech_cpp_gguf` で同一セッション上にチャプター分割や部分リテイクを連続実行する場合は `--skip-voice-upload` でキャッシュ済み `.voice.gguf` も再利用できます。
   - チャプター分割出力やリテイク出力の統合には [cli/yomibuta_merge.py](cli/yomibuta_merge.py) を使用します（`--policy best` で QA 合格テイクを自動選別し、`result.wav` / `segments.zip` / `manifest.json` / `plan.json` を再構築）。
   - 推論途中で中断したジョブを同一 `--session`・`--job` で途中再開する場合は、上書き保護のため新しい空の `--out` フォルダー（例：`works/my_book/run01_resume`）を指定してください（遠隔に残っている検証済み発話 WAV は自動再利用されます）。
   - 効果音・環境音のミキシングは [audio_mix/yomibuta_mix.py](audio_mix/yomibuta_mix.py)（44.1 kHz 標準対応）を使用します。

---

## 関連ドキュメント・ライセンス
- [移植・拡張設計書](docs/DRAMA3_PORTING_DESIGN.md) / [ASR 誤出力検知（QA）仕様書](docs/ASR_QA_SPEC.md) / [実測ベンチマーク記録](docs/BENCHMARKS.md)
- [シナリオ JSON 仕様書 v2](prompts/01_SPEC_SHEET_V2.md) / [公式タグ一覧](prompts/TAG_LIST.md)
- [参照音声作成キット](voice_kit/README.md) / [効果音・環境音ミキシングガイド](audio_mix/README.md) / [ASMR・バイノーラル制作ガイド](docs/ASMR_PRODUCTION_GUIDE.md)
- [ライセンス](LICENSE) / [第三者のコード・モデルと利用条件](THIRD_PARTY_NOTICES.md)（*Built with Fish Audio.* モデル重みは Fish Audio Community License 1.0 に従い非商用・個人／研究用途限定）
