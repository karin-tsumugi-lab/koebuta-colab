# 第三者のコード・バイナリ・モデルと利用条件

Yomibuta 独自部分の用途制限付きライセンス（[LICENSE](LICENSE)）は、第三者が別ライセンスで提供しているコード・バイナリ・モデルの許諾条件を変更しません。

Built with Fish Audio.

---

## 1. 事前ビルド済み推論バイナリ（GitHub Releases `yomibuta-runtime-v1`）およびパッチ（`spike/out_phase0/patches/`）

GitHub Releases（`yomibuta-runtime-v1`）に添付している事前ビルド済み推論バイナリ（`speech_cuda13_sm75_80_86_89_avx2.gz` / `llama_server_cuda13_sm80_89_avx2.gz`）およびスパイク検証記録内のパッチは、以下のオープンソースソフトウェアからビルド・構成されています。いずれも CUDA 共有ライブラリ（`libcudart.so.13` / `libcublas.so.13` / `libcuda.so.1` 等）は動的リンクであり、NVIDIA 製の共有ライブラリ自体は同梱していません。再配布時はそれぞれの著作権表示とライセンス全文を保持してください。

1. **`speech.cpp`（`v0.11.2`）および `ggml`**
   - 提供元: `nyosegawa/speech.cpp` (https://github.com/nyosegawa/speech.cpp), `ggml-org/ggml`
   - ライセンス: MIT License（全文: [LICENSES/speech.cpp-MIT.md](LICENSES/speech.cpp-MIT.md)）
2. **`drama3-speechcpp-fast.patch` / `drama3-small-speechcpp.patch`**
   - 提供元: `StudioYebisu-ship-it/Drama-3-Japanese-speech-cpp-gguf`
   - ベース `speech.cpp` 改変部: MIT License (`Copyright (c) 2026 Sakasegawa`、[LICENSES/speech.cpp-MIT.md](LICENSES/speech.cpp-MIT.md))
   - 無音フレーム制御 `expected_frames()` 移植部: `pentacoxian-dev/drama3-small-GGUF` (`drama3-small-audiocpp.patch`) を経由した `JarodMica/audio.cpp` (`Copyright 2026 ShugoAI LLC`) 由来であり、**Apache License 2.0**（全文: [LICENSES/Apache-2.0.txt](LICENSES/Apache-2.0.txt)）が適用されます。
3. **`llama.cpp`（commit `08dc1cea9e96f2f6fab5ba0dcb29d5f2b802090d`）**
   - 提供元: `ggml-org/llama.cpp` (https://github.com/ggml-org/llama.cpp)
   - バイナリ: `llama_server_cuda13_sm80_89_avx2.gz`（AVX2 ポータブル・CUDA `sm_80;89` 向けビルド）
   - ライセンス: MIT License（全文: [LICENSES/llama.cpp-MIT.txt](LICENSES/llama.cpp-MIT.txt)）

---

## 2. モデル重み（非同梱）および公式タグ定義

モデルの重みファイル（GGUF および Safetensors）は本リポジトリには含まれず、Colab 実行時に Hugging Face Hub から直接取得されます。`prompts/TAG_LIST.md` は `Aratako/Drama-3-Japanese` 公開の公式タグ一覧を参照用に同梱したものです。

- ベースモデル・日本語特化モデル:
  - `fishaudio/s2-pro` (39 AI, INC. / Fish Audio)
  - `Aratako/Drama-3-Japanese` (https://huggingface.co/Aratako/Drama-3-Japanese) — `prompts/TAG_LIST.md` を含む
- TTS GGUF 量子化モデル:
  - `StudioYebisu-ship-it/Drama-3-Japanese-speech-cpp-gguf` (https://huggingface.co/StudioYebisu-ship-it/Drama-3-Japanese-speech-cpp-gguf) — `speech_cpp_gguf` (`IQ3_XXS`) 用
  - `mradermacher/Drama-3-Japanese-GGUF` (https://huggingface.co/mradermacher/Drama-3-Japanese-GGUF) — `llama_cpp_gguf` (`Q4_K_M` + `mmproj-f16`) 用
- **TTS モデル適用ライセンス**: **Fish Audio Community License 1.0**（**非商用の研究および個人利用に限定**。商用利用には別途 39 AI, INC. とのライセンス契約が必要です）。
- 誤出力検知（ASR QA）用モデル（非同梱・Colab 実行時取得）:
  - 原モデル: `third-intelligence/Haas-ja-v1.0` (https://huggingface.co/third-intelligence/Haas-ja-v1.0) — **Apache License 2.0**
  - GGUF 変換モデル: `sakasegawa/Haas-ja-v1.0-GGUF` (https://huggingface.co/sakasegawa/Haas-ja-v1.0-GGUF) — **Apache License 2.0**

コード・バイナリ・モデル重み・生成音声を同一のライセンス条件と混同せず、必ず各配布元の最新の `LICENSE` および `NOTICE` を確認してください。
