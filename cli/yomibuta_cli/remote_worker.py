#!/usr/bin/env python3
"""Colab-side worker for Yomibuta Drama-3-Japanese narration synthesis.

Safety & recovery guarantees:
- Writes `status="started"` manifest with `job_id`, `nonce`, and `plan_signature` immediately at startup.
- Persists per-utterance completion (`takes_state.json`) incrementally and reuses verified WAVs on resume.
- Preserves `plan.json`, `manifest.json`, and generated utterance WAVs on failure for inspection/recovery.
- Enforces the host's deadline (`YOMIBUTA_REMOTE_TIMEOUT`) across downloads and synthesis calls.
"""
from __future__ import annotations

import base64
import gzip
import json
import math
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import IO

from yomibuta_cli.asr_qa import (
    DEFAULT_QA_OPTIONS,
    ResidentAsrServer,
    ensure_asr_speech_binary,
    ensure_haas_model,
    ensure_janome_installed,
    evaluate_qa,
    qa_take_rank_key,
    transcribe_cli,
)
from yomibuta_cli.audio import assemble_wavs, pack_segments_zip, wav_info
from yomibuta_cli.core import (
    CONTRACT,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_SGLANG_PIP_SPEC,
    GGUF_SPECS,
    LLAMA_GGUF_SPECS,
    LLAMA_SERVER_BINARY_NAME,
    LLAMA_SERVER_BINARY_SHA256,
    LLAMA_SERVER_BINARY_URL,
    PREBUILT_BINARY_NAME,
    PREBUILT_BINARY_SHA256,
    PREBUILT_BINARY_URL,
    atomic_json,
    digest,
    file_hash,
    load_json,
)
from yomibuta_cli.drama3_tags import (
    find_inline_brackets,
    strip_inline_tags,
    strip_mid_utterance_inline_tags,
)

OUT_CHUNK_BYTES = 40 * 1024 * 1024  # 40 MiB per download chunk
MAX_SAFE_SEED = 9007199254740991


class _DeadlineExceeded(RuntimeError):
    """Raised strictly when the overall job deadline (`YOMIBUTA_REMOTE_TIMEOUT`) is exhausted."""


def _remaining_sec(deadline: float, cap: float) -> float:
    rem = deadline - time.monotonic()
    if rem <= 1.0:
        raise _DeadlineExceeded("遠隔ワーカーの実行制限時間（timeout）を超過しました")
    return min(cap, rem)


def _reassemble_if_chunked(target_path: Path, num_parts: int) -> None:
    if num_parts <= 0:
        return
    target_path.parent.mkdir(parents=True, exist_ok=True)
    part_paths = [Path(f"{target_path}.part{idx:02d}") for idx in range(num_parts)]
    for part_path in part_paths:
        if not part_path.is_file():
            raise RuntimeError(f"アップロードチャンクが見つかりません: {part_path}")
    tmp_path = target_path.with_suffix(target_path.suffix + ".part_tmp")
    try:
        with tmp_path.open("wb") as dst:
            for part_path in part_paths:
                with part_path.open("rb") as src:
                    shutil.copyfileobj(src, dst)
        os.replace(tmp_path, target_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    for part_path in part_paths:
        part_path.unlink(missing_ok=True)


def _split_for_download(src_path: Path, remote_prefix: str) -> list[dict]:
    """Split output artifact into bounded chunks for reliable download (replacing only this job's chunks)."""
    for old in Path(remote_prefix).parent.glob(f"{Path(remote_prefix).name}.part*"):
        old.unlink(missing_ok=True)
    chunks: list[dict] = []
    idx = 0
    with src_path.open("rb") as src:
        while True:
            buf = src.read(OUT_CHUNK_BYTES)
            if not buf:
                break
            cpath = Path(f"{remote_prefix}.part{idx:03d}")
            cpath.write_bytes(buf)
            chunks.append({"remote": str(cpath), "bytes": len(buf), "sha256": file_hash(cpath)})
            idx += 1
    return chunks


def _download_url_to_file(
    url: str,
    dest: Path,
    timeout_sec: float,
    deadline: float | None = None,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".dl")
    req = urllib.request.Request(url, headers={"User-Agent": "Yomibuta-colab/1.0"})
    try:
        sock_timeout = _remaining_sec(deadline, timeout_sec) if deadline is not None else timeout_sec
        with urllib.request.urlopen(req, timeout=sock_timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"ダウンロードに失敗しました ({url}, HTTP {resp.status})")
            with tmp_path.open("wb") as out:
                while True:
                    if deadline is not None:
                        _remaining_sec(deadline, timeout_sec)
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _ensure_speech_binary(
    runtime_root: Path,
    bin_gz_path: Path,
    bin_parts: int,
    deadline: float | None = None,
) -> Path:
    bin_dir = runtime_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    speech_bin = bin_dir / "speech"
    stamp = bin_dir / "speech.sha256"

    if speech_bin.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == PREBUILT_BINARY_SHA256:
        for idx in range(bin_parts):
            Path(f"{bin_gz_path}.part{idx:02d}").unlink(missing_ok=True)
        print("PROGRESS Reusing verified prebuilt speech binary.", flush=True)
        return speech_bin

    if bin_parts > 0:
        print(f"PROGRESS Reassembling prebuilt binary from {bin_parts} chunks...", flush=True)
        _reassemble_if_chunked(bin_gz_path, bin_parts)

    if not bin_gz_path.is_file():
        print(f"PROGRESS Downloading prebuilt speech binary from GitHub Releases ({PREBUILT_BINARY_NAME})...", flush=True)
        dl_timeout = _remaining_sec(deadline, 300.0) if deadline is not None else 300.0
        _download_url_to_file(PREBUILT_BINARY_URL, bin_gz_path, dl_timeout, deadline=deadline)

    actual_gz_sha = file_hash(bin_gz_path)
    if actual_gz_sha != PREBUILT_BINARY_SHA256:
        bin_gz_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"事前ビルド済みバイナリのSHA256が一致しません "
            f"(期待={PREBUILT_BINARY_SHA256}, 実体={actual_gz_sha})"
        )

    print("PROGRESS Unpacking prebuilt speech binary...", flush=True)
    tmp_bin = bin_dir / "speech.tmp"
    try:
        with gzip.open(bin_gz_path, "rb") as src, tmp_bin.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        tmp_bin.chmod(tmp_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_bin, speech_bin)
        stamp.write_text(PREBUILT_BINARY_SHA256 + "\n", encoding="utf-8")
    finally:
        tmp_bin.unlink(missing_ok=True)
        bin_gz_path.unlink(missing_ok=True)
    return speech_bin


def _ensure_llama_server_binary(runtime_root: Path, deadline: float | None = None) -> Path:
    bin_dir = runtime_root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    llama_bin = bin_dir / "llama-server"
    stamp = bin_dir / "llama-server.sha256"

    if (
        llama_bin.is_file()
        and stamp.is_file()
        and LLAMA_SERVER_BINARY_SHA256
        and stamp.read_text(encoding="utf-8").strip() == LLAMA_SERVER_BINARY_SHA256
    ):
        print("PROGRESS Reusing verified prebuilt llama-server binary.", flush=True)
        return llama_bin

    if not LLAMA_SERVER_BINARY_SHA256:
        raise RuntimeError("LLAMA_SERVER_BINARY_SHA256 が未設定です（GitHub Releases バイナリの確定が必要です）")

    gz_path = bin_dir / LLAMA_SERVER_BINARY_NAME
    print(f"PROGRESS Downloading prebuilt llama-server binary from GitHub Releases ({LLAMA_SERVER_BINARY_NAME})...", flush=True)
    dl_timeout = _remaining_sec(deadline, 300.0) if deadline is not None else 300.0
    _download_url_to_file(LLAMA_SERVER_BINARY_URL, gz_path, dl_timeout, deadline=deadline)
    actual_sha = file_hash(gz_path)
    if actual_sha != LLAMA_SERVER_BINARY_SHA256:
        gz_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"llama-server バイナリのSHA256が一致しません "
            f"(期待={LLAMA_SERVER_BINARY_SHA256}, 実体={actual_sha})"
        )

    print("PROGRESS Unpacking prebuilt llama-server binary...", flush=True)
    tmp_bin = bin_dir / "llama-server.tmp"
    try:
        with gzip.open(gz_path, "rb") as src, tmp_bin.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        tmp_bin.chmod(tmp_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_bin, llama_bin)
        stamp.write_text(LLAMA_SERVER_BINARY_SHA256 + "\n", encoding="utf-8")
    finally:
        tmp_bin.unlink(missing_ok=True)
        gz_path.unlink(missing_ok=True)
    return llama_bin


def _check_llama_gpu_compat() -> None:
    """Reject missing/incompatible GPUs BEFORE downloading 24.1 GB of Q4_K_M + mmproj."""
    vram_mib = 0
    cc_tuple: tuple[int, int] | None = None
    try:
        mem_out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,compute_cap", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if mem_out.returncode == 0 and mem_out.stdout.strip():
            first_row = [p.strip() for p in mem_out.stdout.strip().splitlines()[0].split(",")]
            if first_row and first_row[0]:
                vram_mib = int(first_row[0])
            if len(first_row) >= 2 and "." in first_row[1]:
                maj_s, min_s = first_row[1].split(".", 1)
                cc_tuple = (int(maj_s), int(min_s))
    except Exception:
        cc_tuple = None
    if cc_tuple is None:
        raise RuntimeError(
            "backend='llama_cpp_gguf' の実行には NVIDIA GPU (Colab L4 / A100 等) が必要です"
            "（GPU が検出されませんでした。ランタイムのハードウェアアクセラレータ設定を確認してください）。"
        )
    # Prebuilt `llama_server_cuda13_sm80_89_avx2.gz` is compiled for `sm_80;89` (A100 `8.0`, L4/G4 `8.9`, H100+ via compute_89 PTX);
    # `sm_86` (RTX 30xx / A10G) cannot execute `sm_80` SASS or forward-JIT `compute_89` PTX.
    if cc_tuple < (8, 0) or cc_tuple == (8, 6):
        raise RuntimeError(
            f"backend='llama_cpp_gguf' (Q4_K_M / sm_80;89 バイナリ) は検出された GPU "
            f"(sm_{cc_tuple[0]}{cc_tuple[1]}) に非対応です。Colab L4 (sm_89) / A100 (sm_80) / G4 等を使用するか、"
            "T4 / sm_86 環境では backend='speech_cpp_gguf' を使用してください。"
        )
    if 0 < vram_mib < 20000:
        raise RuntimeError(
            f"backend='llama_cpp_gguf' (Q4_K_M) には 22 GB 以上の VRAM (Colab L4 / A100 等) が必要です "
            f"(検出 VRAM: {vram_mib} MiB)。T4 等では backend='speech_cpp_gguf' を使用してください。"
        )


def _ensure_llama_model(runtime_root: Path, quant: str) -> tuple[Path, Path]:
    spec = LLAMA_GGUF_SPECS[quant]
    model_dir = runtime_root / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    gguf_link = model_dir / spec["gguf_file"]
    mmproj_link = model_dir / spec["mmproj_file"]
    gguf_stamp = model_dir / f"{spec['gguf_file']}.sha256"
    mmproj_stamp = model_dir / f"{spec['mmproj_file']}.sha256"
    expected_gguf_sha = spec.get("gguf_sha256")
    expected_mmproj_sha = spec.get("mmproj_sha256")
    revision = spec.get("revision")

    if (
        gguf_link.is_file()
        and mmproj_link.is_file()
        and expected_gguf_sha
        and expected_mmproj_sha
        and gguf_stamp.is_file()
        and gguf_stamp.read_text(encoding="utf-8").strip() == expected_gguf_sha
        and mmproj_stamp.is_file()
        and mmproj_stamp.read_text(encoding="utf-8").strip() == expected_mmproj_sha
    ):
        print(f"PROGRESS Reusing verified llama.cpp GGUF model: {spec['gguf_file']}", flush=True)
        return gguf_link, mmproj_link

    print(f"PROGRESS Downloading llama.cpp GGUF model ({quant}): {spec['gguf_file']} + {spec['mmproj_file']}...", flush=True)
    from huggingface_hub import hf_hub_download

    gguf_cached = Path(hf_hub_download(spec["repo"], spec["gguf_file"], revision=revision))
    mmproj_cached = Path(hf_hub_download(spec["repo"], spec["mmproj_file"], revision=revision))
    if expected_gguf_sha:
        print("PROGRESS Verifying Q4_K_M GGUF SHA-256...", flush=True)
        actual_sha = file_hash(gguf_cached)
        if actual_sha != expected_gguf_sha:
            raise RuntimeError(f"GGUFのSHA256が一致しません (期待={expected_gguf_sha}, 実体={actual_sha})")
        gguf_stamp.write_text(expected_gguf_sha + "\n", encoding="utf-8")
    if expected_mmproj_sha:
        print("PROGRESS Verifying mmproj SHA-256...", flush=True)
        actual_m_sha = file_hash(mmproj_cached)
        if actual_m_sha != expected_mmproj_sha:
            raise RuntimeError(f"mmprojのSHA256が一致しません (期待={expected_mmproj_sha}, 実体={actual_m_sha})")
        mmproj_stamp.write_text(expected_mmproj_sha + "\n", encoding="utf-8")

    for link, target in ((gguf_link, gguf_cached), (mmproj_link, mmproj_cached)):
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(target, link)
    return gguf_link, mmproj_link


def _ensure_gguf_model(runtime_root: Path, quant: str) -> Path:
    spec = GGUF_SPECS[quant]
    model_dir = runtime_root / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    gguf_link = model_dir / spec["gguf_file"]
    sidecar_link = model_dir / spec["sidecar_file"]
    stamp = model_dir / f"{spec['gguf_file']}.sha256"
    expected_sha = spec.get("gguf_sha256")

    if (
        gguf_link.is_file()
        and sidecar_link.is_file()
        and (not expected_sha or (stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == expected_sha))
    ):
        print(f"PROGRESS Reusing verified GGUF model: {spec['gguf_file']}", flush=True)
        return gguf_link

    print(f"PROGRESS Downloading GGUF model ({quant}): {spec['gguf_file']}...", flush=True)
    from huggingface_hub import hf_hub_download

    gguf_cached = Path(hf_hub_download(spec["repo"], spec["gguf_file"]))
    sidecar_cached = Path(hf_hub_download(spec["repo"], spec["sidecar_file"]))
    if not isinstance(load_json(sidecar_cached), dict):
        raise RuntimeError(f"GGUF sidecar JSON が不正です: {sidecar_cached}")
    if expected_sha:
        print("PROGRESS Verifying GGUF SHA-256...", flush=True)
        actual_sha = file_hash(gguf_cached)
        if actual_sha != expected_sha:
            raise RuntimeError(f"GGUFのSHA256が一致しません (期待={expected_sha}, 実体={actual_sha})")
        stamp.write_text(expected_sha + "\n", encoding="utf-8")

    if gguf_link.exists() or gguf_link.is_symlink():
        gguf_link.unlink()
    if sidecar_link.exists() or sidecar_link.is_symlink():
        sidecar_link.unlink()
    os.symlink(gguf_cached, gguf_link)
    os.symlink(sidecar_cached, sidecar_link)
    return gguf_link


def _prepare_voice_profiles(
    runtime_root: Path,
    job_name: str,
    speech_bin: Path,
    model_path: Path,
    voices: dict[str, list[dict]],
    used_profiles: set[str],
    voice_parts_map: dict[str, int],
    deadline: float,
) -> dict[str, Path]:
    cache_dir = runtime_root / "voice_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    built: dict[str, Path] = {}

    for profile, clips in voices.items():
        if profile not in used_profiles:
            continue
        cache_key = digest(
            {
                "binary_sha256": PREBUILT_BINARY_SHA256,
                "model_file": model_path.name,
                "profile": profile,
                "clips": [{"sha256": c["wav_sha256"], "transcript": c["transcript"]} for c in clips],
            }
        )[:24]
        out_voice = cache_dir / f"{profile}_{cache_key}.voice.gguf"
        tmp_voice = cache_dir / f"{profile}_{cache_key}.tmp.voice.gguf"

        staged_wavs: list[Path] = []
        for idx, clip in enumerate(clips):
            key = f"{profile}_{idx}"
            flat_wav = Path(f"/content/yomibuta_{job_name}_voice_{key}.wav")
            parts = int(voice_parts_map.get(key, 0))
            if parts > 0:
                _reassemble_if_chunked(flat_wav, parts)
            staged_wavs.append(flat_wav)

        if out_voice.is_file() and out_voice.stat().st_size > 0:
            for w in staged_wavs:
                w.unlink(missing_ok=True)
            print(f"PROGRESS Reusing cached voice profile: {profile}", flush=True)
            built[profile] = out_voice
            continue

        cmd = [str(speech_bin), "voice", str(model_path)]
        for clip, local_wav in zip(clips, staged_wavs):
            if not local_wav.is_file():
                raise RuntimeError(f"アップロード済み参照WAVが見つかりません: {local_wav}")
            if file_hash(local_wav) != clip["wav_sha256"]:
                raise RuntimeError(f"参照WAVのSHA256が一致しません: {local_wav}")
            cmd.append(str(local_wav))
        cmd.append(str(tmp_voice))
        for clip in clips:
            cmd.extend(["--transcript", clip["transcript"]])

        print(f"PROGRESS Extracting voice profile '{profile}' ({len(clips)} clip(s))...", flush=True)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_remaining_sec(deadline, 300.0),
            )
            if proc.returncode != 0 or not tmp_voice.is_file() or tmp_voice.stat().st_size == 0:
                raise RuntimeError(f"speech voice 失敗 ({profile}): {proc.stderr[-1000:]}")
            os.replace(tmp_voice, out_voice)
        finally:
            tmp_voice.unlink(missing_ok=True)
            for w in staged_wavs:
                w.unlink(missing_ok=True)
        built[profile] = out_voice

    return built


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _ResidentSpeechServer:
    def __init__(
        self,
        speech_bin: Path,
        model_path: Path,
        voice_files: dict[str, Path],
        seed: int,
        eo: dict,
        log_path: Path,
    ):
        self.speech_bin = speech_bin
        self.model_path = model_path
        self.voice_files = voice_files
        self.seed = seed
        self.eo = eo
        self.log_path = log_path
        self.port = _find_free_port()
        self.proc: subprocess.Popen | None = None
        self._log_fh: IO[str] | None = None
        self.model_name = "Drama-3-Japanese"
        self.env = {
            **os.environ,
            "SPEECH_DRAMA3_MAX_PAUSE_FRAMES": str(eo["max_pause_frames"]),
        }

    def start(self, deadline: float, startup_timeout: float = 120.0) -> bool:
        self.stop()
        self.port = _find_free_port()
        cmd = [
            str(self.speech_bin), "serve", str(self.model_path),
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "--no-warmup",
            f"--experts-on-cpu={'true' if self.eo['experts_on_cpu'] else 'false'}",
            "--top-k", str(self.eo["top_k"]),
            "--top-p", str(self.eo["top_p"]),
            "--temperature", str(self.eo["temperature"]),
            "--max-seconds", str(self.eo["max_seconds"]),
            "--seed", str(self.seed),
        ]
        for name, vpath in self.voice_files.items():
            cmd.extend(["--add-voice", f"{name}={vpath}"])

        print(f"PROGRESS Starting resident speech server on 127.0.0.1:{self.port}...", flush=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL, stderr=self._log_fh, text=True)
        wait_until = time.monotonic() + _remaining_sec(deadline, startup_timeout)
        health_url = f"http://127.0.0.1:{self.port}/health"
        while time.monotonic() < wait_until:
            if self.proc.poll() is not None:
                self.stop()
                return False
            try:
                with urllib.request.urlopen(health_url, timeout=2) as resp:
                    if resp.status == 200:
                        try:
                            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/v1/models", timeout=5) as mr:
                                data = json.loads(mr.read().decode("utf-8"))
                                items = data.get("data") or []
                                if items and isinstance(items[0], dict) and items[0].get("id"):
                                    self.model_name = items[0]["id"]
                        except Exception:
                            pass
                        print(f"PROGRESS Resident server ready (model={self.model_name}).", flush=True)
                        return True
            except Exception:
                time.sleep(0.5)
        self.stop()
        return False

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def synthesize(self, prompt: str, voice_profile: str, out_wav: Path, seed: int, deadline: float) -> bool:
        if not self.is_alive():
            return False
        url = f"http://127.0.0.1:{self.port}/v1/audio/speech"
        payload = json.dumps(
            {
                "model": self.model_name,
                "input": prompt,
                "voice": voice_profile,
                "seed": int(seed),
                "response_format": "wav",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=_remaining_sec(deadline, 300.0)) as resp:
                if resp.status != 200:
                    return False
                raw = resp.read()
            if not raw.startswith(b"RIFF"):
                return False
            out_wav.write_bytes(raw)
            return True
        except _DeadlineExceeded:
            raise
        except Exception as exc:
            print(f"WARNING Resident server request failed ({exc}); falling back to CLI.", flush=True)
            return False

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
            self.proc = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None


class _OfficialSglangServer:
    """Resident SGLang-Omni server adapter for official unquantized Drama-3-Japanese on A100/G4."""

    def __init__(
        self,
        model_id: str,
        job_dir: Path,
        runtime_root: Path,
        seed: int,
        eo: dict,
        quant: str | None = None,
    ):
        self.model_id = model_id
        self.job_dir = job_dir
        self.pip_spec = str(eo.get("sglang_pip_spec") or DEFAULT_SGLANG_PIP_SPEC).strip()
        self.venv_dir = runtime_root / f"venv-sgl-{digest(self.pip_spec)[:12]}"
        self.log_path = job_dir / "sgl_omni_serve.log"
        self.seed = seed
        self.eo = eo
        self.quant = quant
        self.port = _find_free_port()
        self.proc: subprocess.Popen | None = None
        self._log_fh: IO[str] | None = None
        self._ref_uri_cache: dict[str, str] = {}

    def _ensure_installed(self, deadline: float) -> str:
        exe = self.venv_dir / "bin" / "sgl-omni"
        ready_marker = self.venv_dir / ".yomibuta_ready"
        if exe.is_file() and ready_marker.is_file():
            return str(exe)
        pip_spec = self.pip_spec
        print(f"PROGRESS Installing {pip_spec} for official Drama-3 backend...", flush=True)
        # sglang-omni (every published version) requires Python <3.13, while
        # the Colab host interpreter is Python 3.13, so installing into the
        # host fails with "No matching distribution found". Follow the
        # upstream install pattern instead: a uv-managed Python 3.12 venv,
        # and launch sgl-omni from that venv by absolute path.
        uv = shutil.which("uv")
        if not uv:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "--", "uv"],
                check=True,
                timeout=_remaining_sec(deadline, 300.0),
            )
            uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("uv のインストール後に実行ファイルが見つかりません")
        subprocess.run(
            [uv, "venv", "--clear", str(self.venv_dir), "-p", "3.12"],
            check=True,
            timeout=_remaining_sec(deadline, 600.0),
        )
        # Override descript-audiotools' legacy protobuf<3.20 pin so it coexists with sglang / nvidia-cutlass-dsl
        override_file = self.venv_dir / "sgl_override.txt"
        override_file.write_text("protobuf>=4.21.12\n", encoding="utf-8")
        subprocess.run(
            [
                uv, "pip", "install",
                "--python", str(self.venv_dir / "bin" / "python"),
                "--prerelease=allow",
                "--override", str(override_file),
                "--", pip_spec,
            ],
            check=True,
            timeout=_remaining_sec(deadline, 1200.0),
        )
        if not exe.is_file():
            raise RuntimeError("sgl-omni のインストール後に実行ファイルが見つかりません")
        ready_marker.write_text(pip_spec + "\n", encoding="utf-8")
        return str(exe)

    def installed_version(self) -> str:
        """Installed sglang-omni version, read from the Python 3.12 venv.

        The host interpreter never sees the package (it lives only in the
        venv), so the manifest's version record (R-08) must ask the venv's
        own Python instead of the host's importlib.metadata.
        """
        venv_python = self.venv_dir / "bin" / "python"
        if venv_python.is_file():
            try:
                out = subprocess.run(
                    [
                        str(venv_python), "-c",
                        "import importlib.metadata; print(importlib.metadata.version('sglang-omni'))",
                    ],
                    check=True, capture_output=True, text=True, timeout=60,
                )
                ver = out.stdout.strip()
                if ver:
                    return ver
            except Exception:
                pass
        return "unknown"

    def is_healthy(self) -> bool:
        if self.proc is None or self.proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    def start(self, deadline: float, startup_timeout: float = 900.0) -> bool:
        self.stop()
        vram_mib = 0
        cc_tuple: tuple[int, int] | None = None
        try:
            mem_out = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.total,compute_cap", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10,
            )
            if mem_out.returncode == 0 and mem_out.stdout.strip():
                first_row = [p.strip() for p in mem_out.stdout.strip().splitlines()[0].split(",")]
                if first_row and first_row[0]:
                    vram_mib = int(first_row[0])
                if len(first_row) >= 2 and "." in first_row[1]:
                    maj_s, min_s = first_row[1].split(".", 1)
                    cc_tuple = (int(maj_s), int(min_s))
        except Exception:
            vram_mib = 0
            cc_tuple = None
        if self.model_id == "Aratako/Drama-3-Japanese" and cc_tuple is not None and cc_tuple < (8, 9):
            raise RuntimeError(
                f"{self.model_id} (bsgemm-moe / fp8e4nv) の公式推論には Compute Capability 8.9 以上の GPU "
                f"(Colab G4 / H100 等) が必須です (検出: sm_{cc_tuple[0]}{cc_tuple[1]})。"
                "A100/L4 では backend='llama_cpp_gguf' (Q4_K_M) または 'speech_cpp_gguf'、T4 では backend='speech_cpp_gguf' を使用してください。"
            )
        exe = self._ensure_installed(deadline)
        self.port = _find_free_port()
        tight_40gb = (self.quant != "fp8") and (0 < vram_mib <= 45000)
        max_new_tokens = min(2048, max(1, int(math.ceil(float(self.eo["max_seconds"]) * 44100.0 / 2048.0))))
        if tight_40gb:
            max_new_tokens = min(max_new_tokens, 600)
        self._max_new_tokens = max_new_tokens
        cmd = [
            exe, "serve",
            "--model-path", self.model_id,
            "--host", "127.0.0.1",
            "--port", str(self.port),
            "--tts_engine.factory.max_new_tokens", str(max_new_tokens),
        ]
        if self.quant == "fp8":
            cmd.extend(["--tts_engine.engine.quantization", "fp8"])
        elif tight_40gb:
            cmd.extend([
                "--preprocessing.factory.device", "cpu",
                "--preprocessing.factory.reference_encode_dtype", "float32",
                "--preprocessing.total_reserve_bytes", "1048576",
                "--tts_engine.gpu_memory_fraction", "0.97",
                "--tts_engine.engine.disable_cuda_graph", "true",
                "--tts_engine.engine.max_running_requests", "1",
                "--tts_engine.engine.max_total_tokens", "2048",
                "--vocoder.factory.device", "cpu",
                "--vocoder.factory.decode_dtype", "float32",
                "--vocoder.gpu_memory_fraction", "0.01",
                "--vocoder.factory.window_cuda_graphs", "false",
            ])
        print(f"PROGRESS Starting official sgl-omni server ({self.model_id}) on 127.0.0.1:{self.port}...", flush=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        srv_env = {
            **os.environ,
            "PATH": f"{self.venv_dir / 'bin'}:{os.environ.get('PATH', '')}",
            "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
        }
        self.proc = subprocess.Popen(cmd, env=srv_env, stdout=subprocess.DEVNULL, stderr=self._log_fh, text=True)
        wait_until = time.monotonic() + _remaining_sec(deadline, startup_timeout)
        while time.monotonic() < wait_until:
            if self.proc.poll() is not None:
                self.stop()
                return False
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as resp:
                    if resp.status == 200:
                        print("PROGRESS Official sgl-omni server ready.", flush=True)
                        return True
            except Exception:
                time.sleep(1.0)
        self.stop()
        return False

    def synthesize(self, prompt: str, voice_clips: list[dict], out_wav: Path, seed: int, deadline: float) -> bool:
        if self.proc is None or self.proc.poll() is not None:
            return False
        body: dict = {
            "model": self.model_id,
            "input": prompt,
            "voice": "default",
            "response_format": "wav",
            "stream": False,
            "temperature": float(self.eo["temperature"]),
            "top_p": float(self.eo["top_p"]),
            "top_k": int(self.eo["top_k"]),
            "max_new_tokens": int(
                getattr(
                    self,
                    "_max_new_tokens",
                    min(2048, max(1, int(math.ceil(float(self.eo["max_seconds"]) * 44100.0 / 2048.0)))),
                )
            ),
        }
        if self.eo.get("repetition_penalty") is not None:
            body["repetition_penalty"] = float(self.eo["repetition_penalty"])
        if voice_clips:
            refs = []
            for clip in voice_clips:
                resolved = str(Path(clip["local_wav"]).resolve())
                uri = self._ref_uri_cache.get(resolved)
                if uri is None:
                    uri = "data:audio/wav;base64," + base64.b64encode(Path(resolved).read_bytes()).decode("ascii")
                    self._ref_uri_cache[resolved] = uri
                refs.append({"audio_path": uri, "text": clip["transcript"]})
            body["references"] = refs
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/audio/speech",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=_remaining_sec(deadline, 300.0)) as resp:
                if resp.status != 200:
                    return False
                raw = resp.read()
            if not raw.startswith(b"RIFF"):
                return False
            out_wav.write_bytes(raw)
            return True
        except _DeadlineExceeded:
            raise
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:800]
            except Exception:
                pass
            print(f"WARNING Official server HTTP {exc.code}: {err_body}", flush=True)
            return False
        except Exception as exc:
            print(f"WARNING Official server request failed ({exc}).", flush=True)
            return False

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
            self.proc = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None


class _LlamaCppServer:
    """Resident `llama-server` for Drama-3-Japanese GGUF (Q4_K_M) VoiceDesign with MoE offload."""

    def __init__(
        self,
        llama_bin: Path,
        model_path: Path,
        mmproj_path: Path,
        eo: dict,
        log_path: Path,
    ):
        self.llama_bin = llama_bin
        self.model_path = model_path
        self.mmproj_path = mmproj_path
        self.eo = eo
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self._log_fh: IO[str] | None = None
        self.port: int = 0

    def _max_frames(self) -> int:
        # Drama-3 (44.1 kHz) codec produces 2048 PCM samples per frame (`44100 / 2048 = 21.5332` frames/s),
        # bounded by the 2048-frame maximum sequence length (`95.1089s`).
        max_sec = float(self.eo.get("max_seconds", 47.55))
        return min(2048, max(1, int(math.ceil(max_sec * 44100.0 / 2048.0))))

    def build_cmd(self, port: int) -> list[str]:
        cmd = [
            str(self.llama_bin),
            "-m", str(self.model_path),
            "-mm", str(self.mmproj_path),
            "--host", "127.0.0.1",
            "--port", str(port),
            "-ngl", "99",
            "--load-mode", "none",
            "--no-webui",
            "--n-predict", str(self._max_frames()),
            "--temp", str(self.eo["temperature"]),
            "--top-p", str(self.eo["top_p"]),
            "--top-k", str(self.eo["top_k"]),
            "--seed", "-1",
        ]
        ncmoe = self.eo.get("ncmoe")
        if ncmoe is not None:
            cmd.extend(["-ncmoe", str(int(ncmoe))])
        else:
            cmd.append("--cpu-moe")
            moe_cache = int(self.eo.get("moe_cache_mib", 10240))
            if moe_cache > 0:
                cmd.extend(["--moe-cache-mib", str(moe_cache)])
        return cmd

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def is_healthy(self) -> bool:
        if not self.is_alive():
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as resp:
                return resp.status == 200
        except Exception:
            return False

    def start(self, deadline: float, startup_timeout: float = 300.0) -> bool:
        self.stop()
        self.port = _find_free_port()
        cmd = self.build_cmd(self.port)
        print(f"PROGRESS Starting resident llama-server on 127.0.0.1:{self.port}...", flush=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=self._log_fh, text=True)
        wait_until = time.monotonic() + _remaining_sec(deadline, startup_timeout)
        while time.monotonic() < wait_until:
            if self.proc.poll() is not None:
                self.stop()
                return False
            if self.is_healthy():
                print("PROGRESS Resident llama-server is ready.", flush=True)
                return True
            time.sleep(0.5)
        self.stop()
        return False

    def synthesize(self, prompt: str, out_wav: Path, seed: int, deadline: float) -> bool:
        if not self.is_alive():
            return False
        llama_input = prompt if prompt.startswith("<|speaker:") else f"<|speaker:0|>{prompt}"
        # XOR-fold 53-bit seed into non-negative 31-bit int so upper-bit differences are preserved
        # and C++ JSON int32/uint32 parsing never overflows or hits -1.
        s_val = int(seed)
        safe_seed = (s_val ^ (s_val >> 31)) & 0x7FFFFFFF
        payload: dict[str, object] = {
            "input": llama_input,
            "response_format": "wav",
            "seed": safe_seed,
            "temperature": float(self.eo["temperature"]),
            "top_p": float(self.eo["top_p"]),
            "top_k": int(self.eo["top_k"]),
            "max_frames": self._max_frames(),
        }
        if self.eo.get("repetition_penalty") is not None:
            payload["repetition_penalty"] = float(self.eo["repetition_penalty"])
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/audio/speech",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=_remaining_sec(deadline, 300.0)) as resp:
                if resp.status != 200:
                    return False
                raw = resp.read()
            if not raw.startswith(b"RIFF"):
                return False
            out_wav.write_bytes(raw)
            return True
        except _DeadlineExceeded:
            raise
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:800]
            except Exception:
                pass
            print(f"WARNING llama-server HTTP {exc.code}: {err_body}", flush=True)
            return False
        except Exception as exc:
            print(f"WARNING llama-server request failed ({exc}).", flush=True)
            return False

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
            self.proc = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None


def _synthesize_cli(
    speech_bin: Path,
    model_path: Path,
    voice_files: dict[str, Path],
    prompt: str,
    voice_profile: str,
    seed: int,
    eo: dict,
    out_wav: Path,
    deadline: float,
) -> tuple[bool, bool]:
    """Run single-shot `speech tts`. Returns `(ok, hit_max_seconds)`."""
    env = {**os.environ, "SPEECH_DRAMA3_MAX_PAUSE_FRAMES": str(eo["max_pause_frames"])}
    cmd = [
        str(speech_bin), "tts", str(model_path),
        f"--experts-on-cpu={'true' if eo['experts_on_cpu'] else 'false'}",
        "--top-k", str(eo["top_k"]),
        "--top-p", str(eo["top_p"]),
        "--temperature", str(eo["temperature"]),
        "--max-seconds", str(eo["max_seconds"]),
        "--seed", str(seed),
    ]
    if voice_profile != "none":
        cmd.extend(["--add-voice", f"{voice_profile}={voice_files[voice_profile]}"])
    # `--` prevents prompts starting with `-` from being parsed as CLI flags (`speech tts --help`).
    cmd.extend(["--voice", voice_profile, "-o", str(out_wav), "--", prompt])

    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_remaining_sec(deadline, 600.0),
    )
    if proc.returncode == 0 and out_wav.is_file():
        return True, False
    # `speech tts` exits with code 3 when generation hit `--max-seconds`
    if proc.returncode == 3 and out_wav.is_file():
        return True, True
    out_wav.unlink(missing_ok=True)
    print(f"WARNING speech tts failed (rc={proc.returncode}): {proc.stderr[-400:]}", flush=True)
    return False, False


def _restore_take_warnings(rec: dict, warnings_out: list[dict]) -> None:
    sid = rec.get("segment_id")
    if rec.get("early_eos_suspected"):
        warnings_out.append(
            {
                "code": "W_EARLY_EOS_SUSPECTED",
                "segment_id": sid,
                "seconds": rec.get("seconds"),
                "min_expected_sec": rec.get("min_expected_sec"),
            }
        )
    if rec.get("max_seconds_truncated"):
        warnings_out.append(
            {
                "code": "W_MAX_SECONDS_TRUNCATED",
                "segment_id": sid,
                "seconds": rec.get("seconds"),
                "max_seconds": rec.get("max_seconds"),
            }
        )
    qa_info = rec.get("qa")
    if isinstance(qa_info, dict) and not qa_info.get("passed", True):
        warnings_out.append(
            {
                "code": "W_ASR_QA_MISMATCH",
                "segment_id": sid,
                "flags": qa_info.get("flags", []),
                "reading_cer": qa_info.get("reading_cer"),
                "asr_text": qa_info.get("asr_text", ""),
            }
        )


class _AsrQaSession:
    """Manages Haas-ja-v1.0 resident ASR server with bounded restart and CLI fallback."""

    def __init__(self, speech_bin: Path, model_path: Path, qa_opts: dict, log_path: Path):
        self.speech_bin = speech_bin
        self.model_path = model_path
        self.qa_opts = qa_opts
        self.device = str(qa_opts["device"])
        self.server = ResidentAsrServer(speech_bin, model_path, self.device, log_path)
        self.serve_disabled = False
        self.restarts = 0

    def start(self, deadline: float) -> None:
        if not self.server.start(lambda cap: _remaining_sec(deadline, cap)):
            self.serve_disabled = True

    def stop(self) -> None:
        self.server.stop()

    def inspect_wav(self, row: dict, wav_path: Path, deadline: float) -> dict:
        t0 = time.monotonic()
        rem_fn = lambda cap: _remaining_sec(deadline, cap)
        asr_text: str | None = None
        if not self.serve_disabled and not self.server.is_alive():
            if self.restarts < 1:
                self.restarts += 1
                if not self.server.start(rem_fn):
                    self.serve_disabled = True
            else:
                self.serve_disabled = True
        if not self.serve_disabled and self.server.is_alive():
            asr_text = self.server.transcribe(wav_path, rem_fn, reraise_exc_type=_DeadlineExceeded)
            if asr_text is None:
                self.server.stop()
                if self.restarts >= 1:
                    self.serve_disabled = True
        if asr_text is None:
            asr_text = transcribe_cli(self.speech_bin, self.model_path, self.device, wav_path, rem_fn)
        asr_elapsed = round(time.monotonic() - t0, 3)
        if asr_text is None:
            return {
                "passed": False,
                "asr_text": "",
                "reading_cer": 1.0,
                "flags": ["asr_exec_error"],
                "asr_elapsed_sec": asr_elapsed,
            }
        req = row["request"]
        expected_text = row.get("qa_expected_text")
        if expected_text is None:
            expected_text = strip_inline_tags(req["spoken_text"])
        inline_tags = row.get("qa_inline_tags")
        if inline_tags is None:
            inline_tags = find_inline_brackets(req["spoken_text"])
        ev = evaluate_qa(
            str(expected_text),
            asr_text,
            inline_tags=inline_tags,
            caption=str(req.get("caption") or ""),
            cer_threshold=float(self.qa_opts["cerThreshold"]),
            tail_drop_ratio=float(self.qa_opts["tailDropRatio"]),
            asmr_relax=bool(self.qa_opts.get("asmrRelax", False)),
        )
        return {
            "passed": bool(ev["passed"]),
            "asr_text": str(ev["asr_text"]),
            "reading_cer": float(ev["reading_cer"]),
            "flags": list(ev["flags"]),
            "asr_elapsed_sec": asr_elapsed,
        }


def _run_utterance_with_retries(
    *,
    idx: int,
    total: int,
    row: dict,
    audio_dir: Path,
    sample_rate: int,
    max_seconds: float,
    attempt_fn,
    asr_session: _AsrQaSession | None = None,
    qa_opts: dict | None = None,
    deadline: float = 0.0,
    supports_pause_clamp: bool = True,
) -> tuple[dict, list[dict]]:
    """Shared retry + WAV format validation + early-EOS / max_seconds / Haas ASR QA across backends."""
    sid = row["segment_id"]
    filename = f"{sid}_{row['fingerprint'][:12]}.wav"
    out_wav = audio_dir / filename
    req = row["request"]
    spoken_chars = int(row["spoken_chars"])
    min_expected_sec = round(spoken_chars * 0.12, 3) if spoken_chars >= 6 else 0.0
    qa_enabled = asr_session is not None and bool((qa_opts or {}).get("enabled", False))
    auto_repair_td = qa_enabled and bool((qa_opts or {}).get("autoRepairTailDrop", True))
    max_attempts = int(qa_opts["maxAttempts"]) if (qa_enabled and qa_opts) else 3

    best_wav_bytes: bytes | None = None
    best_meta: dict | None = None
    best_mode = "serve"
    best_elapsed = 0.0
    best_hit_max = False
    best_qa: dict | None = None
    best_rank: tuple[int, int, int, float, float] | None = None
    attempts_used = 0
    tail_drop_streak = 0
    warnings: list[dict] = []

    for attempt in range(max_attempts):
        attempts_used = attempt + 1
        try_seed = (int(req["seed"]) + attempt * 9973) % (MAX_SAFE_SEED + 1)
        repair_hint: dict | None = None
        if auto_repair_td and tail_drop_streak >= 2:
            if "spoken_text" in req:
                repaired_spoken = strip_mid_utterance_inline_tags(str(req["spoken_text"]))
                stripped_mid = repaired_spoken != req["spoken_text"]
                cap_str = str(req.get("caption") or "")
                repaired_prompt = f"[{cap_str}] {repaired_spoken}" if cap_str else repaired_spoken
            else:
                repaired_prompt = strip_mid_utterance_inline_tags(str(req["prompt"]))
                stripped_mid = repaired_prompt != req["prompt"]
            if stripped_mid or supports_pause_clamp:
                repair_hint = {
                    "prompt": repaired_prompt if stripped_mid else req["prompt"],
                    "stripped_mid_tags": stripped_mid,
                }
                if supports_pause_clamp:
                    repair_hint["max_pause_frames"] = 54
                print(
                    f"PROGRESS [{idx}/{total}] Applying tail_drop auto-repair for {sid} "
                    f"(stripped_mid_tags={stripped_mid}, max_pause_frames={repair_hint.get('max_pause_frames')})...",
                    flush=True,
                )
        t0 = time.monotonic()
        if attempt == 0:
            print(f"PROGRESS [{idx}/{total}] Synthesizing {sid} ({spoken_chars} chars)...", flush=True)
        else:
            print(
                f"PROGRESS [{idx}/{total}] Retrying {sid} (attempt {attempts_used}/{max_attempts}, seed={try_seed})...",
                flush=True,
            )

        tmp_wav = audio_dir / f"{sid}_try{attempt}.wav"
        attempt_res = (
            attempt_fn(attempt, try_seed, tmp_wav, repair_hint)
            if repair_hint is not None
            else attempt_fn(attempt, try_seed, tmp_wav)
        )
        if isinstance(attempt_res, tuple):
            used_mode, cli_hit_max = attempt_res
        else:
            used_mode, cli_hit_max = attempt_res, False
        if used_mode is None:
            tmp_wav.unlink(missing_ok=True)
            continue

        elapsed = round(time.monotonic() - t0, 3)
        try:
            meta = wav_info(tmp_wav)
        except Exception as exc:
            tmp_wav.unlink(missing_ok=True)
            print(f"WARNING {sid}: invalid WAV output ({exc}); retrying.", flush=True)
            continue
        if meta["sample_rate"] != sample_rate or meta["channels"] != 1 or meta["sampwidth"] != 2:
            tmp_wav.unlink(missing_ok=True)
            raise RuntimeError(f"{sid}: 予期しないWAV形式 {meta}")

        hit_max = cli_hit_max or (max_seconds > 0 and meta["seconds"] >= max_seconds - 0.15)
        qa_res: dict | None = None
        if qa_enabled and asr_session is not None:
            qa_res = asr_session.inspect_wav(row, tmp_wav, deadline)
            if repair_hint is not None:
                qa_res["auto_repaired_tail_drop"] = True
            if "tail_drop" in (qa_res.get("flags") or ()):
                tail_drop_streak += 1
            else:
                tail_drop_streak = 0
            if not qa_res["passed"]:
                print(
                    f"WARNING {sid} (attempt {attempts_used}/{max_attempts}): "
                    f"ASR QA mismatch flags={qa_res['flags']} cer={qa_res['reading_cer']} asr={qa_res['asr_text']!r}",
                    flush=True,
                )

        cand_rank = qa_take_rank_key(
            meta,
            hit_max=hit_max,
            min_expected_sec=min_expected_sec,
            qa_result=qa_res,
        )
        if best_rank is None or cand_rank < best_rank:
            best_wav_bytes = tmp_wav.read_bytes()
            best_meta = meta
            best_mode = used_mode
            best_elapsed = elapsed
            best_hit_max = hit_max
            best_qa = qa_res
            best_rank = cand_rank
        tmp_wav.unlink(missing_ok=True)

        asr_ok_or_aborted = (
            (not qa_enabled)
            or (qa_res is not None and (qa_res["passed"] or "asr_exec_error" in qa_res["flags"]))
        )
        if meta["seconds"] >= min_expected_sec and not hit_max and asr_ok_or_aborted:
            break

    if best_wav_bytes is None or best_meta is None:
        raise RuntimeError(f"発話推論が全試行失敗しました: {sid}")

    if qa_enabled and qa_opts and qa_opts.get("strict") and best_qa is not None and not best_qa["passed"]:
        raise RuntimeError(
            f"{sid}: ASR QA 検証に全試行 ({attempts_used}回) 不合格でした "
            f"(flags={best_qa['flags']}, cer={best_qa['reading_cer']}, asr={best_qa['asr_text']!r})"
        )

    out_wav.write_bytes(best_wav_bytes)
    early_eos = min_expected_sec > 0 and best_meta["seconds"] < min_expected_sec
    rec_clean: dict = {
        "segment_id": sid,
        "filename": filename,
        "pause_after_ms": int(row["pause_after_ms"]),
        "spoken_chars": spoken_chars,
        "min_expected_sec": min_expected_sec,
        "max_seconds": max_seconds,
        "early_eos_suspected": early_eos,
        "max_seconds_truncated": best_hit_max,
        "mode": best_mode,
        "attempts": attempts_used,
        "elapsed_sec": best_elapsed,
        "rtfx": round(best_meta["seconds"] / best_elapsed, 3) if best_elapsed > 0 else 0.0,
        **best_meta,
    }
    if best_qa is not None:
        rec_clean["qa"] = best_qa
    _restore_take_warnings(rec_clean, warnings)
    return rec_clean, warnings


def _load_saved_takes(
    state_path: Path,
    audio_dir: Path,
    sample_rate: int,
    *,
    qa_enabled: bool = False,
    qa_strict: bool = False,
) -> dict[str, dict]:
    if not state_path.is_file():
        return {}
    try:
        raw = load_json(state_path)
        if not isinstance(raw, dict):
            return {}
        reusable: dict[str, dict] = {}
        for filename, rec in raw.items():
            if not isinstance(rec, dict):
                continue
            if qa_enabled:
                qa_rec = rec.get("qa")
                if not isinstance(qa_rec, dict):
                    continue
                if qa_strict and not qa_rec.get("passed", False):
                    continue
            wav_path = audio_dir / filename
            if not wav_path.is_file():
                continue
            actual = wav_info(wav_path)
            if (
                actual["sha256"] == rec.get("sha256")
                and actual["frames"] == rec.get("frames")
                and actual["sample_rate"] == sample_rate
                and actual["channels"] == 1
                and actual["sampwidth"] == 2
            ):
                reusable[filename] = rec
        return reusable
    except Exception:
        return {}


def _detect_gpu_name() -> str | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    return None


def main() -> int:
    started_all = time.monotonic()
    remote_timeout = float(os.environ.get("YOMIBUTA_REMOTE_TIMEOUT", "1800") or "1800")
    deadline = started_all + remote_timeout

    runtime_root = Path(os.environ.get("YOMIBUTA_RUNTIME_ROOT", "/content/yomibuta_runtime"))
    job_dir = Path(os.environ.get("YOMIBUTA_REMOTE_JOB_DIR", "/content/yomibuta_job"))
    job_id = os.environ.get("YOMIBUTA_REMOTE_JOB_ID", job_dir.name)
    nonce = os.environ.get("YOMIBUTA_REMOTE_NONCE", "")
    plan_path = Path(os.environ.get("YOMIBUTA_REMOTE_PLAN", str(job_dir / "plan.json")))
    plan_parts = int(os.environ.get("YOMIBUTA_REMOTE_PLAN_PARTS", "0") or "0")
    bin_gz_path = Path(os.environ.get("YOMIBUTA_REMOTE_BIN_GZ", str(runtime_root / PREBUILT_BINARY_NAME)))
    bin_parts = int(os.environ.get("YOMIBUTA_REMOTE_BIN_PARTS", "0") or "0")
    voice_parts_map = json.loads(os.environ.get("YOMIBUTA_REMOTE_VOICE_PARTS", "{}") or "{}")
    manifest_remote = Path(os.environ.get("YOMIBUTA_REMOTE_MANIFEST", f"/content/yomibuta_{job_id}_manifest.json"))
    artifact_prefix = os.environ.get("YOMIBUTA_REMOTE_ARTIFACT_PREFIX", f"/content/yomibuta_{job_id}")

    job_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = job_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    takes_state_path = job_dir / "takes_state.json"

    manifest: dict = {
        "contract": CONTRACT,
        "job_id": job_id,
        "nonce": nonce,
        "plan_signature": None,
        "status": "started",
        "takes": [],
        "warnings": [],
        "errors": [],
        "download_chunks": {},
    }

    def _flush_manifest() -> None:
        atomic_json(job_dir / "manifest.json", manifest)
        atomic_json(manifest_remote, manifest)

    # CRITICAL (Review #1): Immediately overwrite any stale `complete` manifest before doing work
    _flush_manifest()

    try:
        if plan_parts > 0:
            _reassemble_if_chunked(plan_path, plan_parts)
        plan = load_json(plan_path)
        if not isinstance(plan, dict) or plan.get("contract") != CONTRACT:
            raise ValueError("無効な実行計画契約です")
        # Persist a copy inside job_dir so failed/interrupted jobs retain their exact plan
        atomic_json(job_dir / "plan.json", plan)

        manifest["plan_signature"] = plan["plan_signature"]
        manifest["environment"] = {
            "python": platform.python_version(),
            "backend": plan["settings"].get("backend", "speech_cpp_gguf"),
        }
        gpu_name = _detect_gpu_name()
        if gpu_name:
            manifest["environment"]["gpu"] = gpu_name
        manifest["status"] = "running"
        _flush_manifest()

        settings = plan["settings"]
        requests = plan["requests"]
        sample_rate = int(settings.get("sampleRate", DEFAULT_SAMPLE_RATE))
        eo = settings["engineOptions"]
        qa_opts = {**DEFAULT_QA_OPTIONS, **(settings.get("qaOptions") or {})}
        qa_enabled = bool(qa_opts.get("enabled", True))
        qa_strict = bool(qa_opts.get("strict", False))
        max_seconds = float(eo["max_seconds"])
        seed = int(settings["seed"])
        backend = settings.get("backend", "speech_cpp_gguf")
        used_profiles = {
            r["request"]["voice_profile"]
            for r in requests
            if r["request"].get("voice_profile") and r["request"]["voice_profile"] != "none"
        }

        saved_takes = _load_saved_takes(
            takes_state_path,
            audio_dir,
            sample_rate,
            qa_enabled=qa_enabled,
            qa_strict=qa_strict,
        )
        takes: list[dict] = []

        # Determine whether all requested utterances are already cached from a prior interrupted run
        need_synthesis = any(f"{r['segment_id']}_{r['fingerprint'][:12]}.wav" not in saved_takes for r in requests)

        if not need_synthesis:
            print("PROGRESS All utterances already synthesized and verified; reusing cached takes.", flush=True)
            bin_gz_path.unlink(missing_ok=True)
            for idx_b in range(bin_parts):
                Path(f"{bin_gz_path}.part{idx_b:02d}").unlink(missing_ok=True)
            for stale_v in Path("/content").glob(f"yomibuta_{job_id}_voice_*.wav*"):
                stale_v.unlink(missing_ok=True)
            for row in requests:
                sid = row["segment_id"]
                filename = f"{sid}_{row['fingerprint'][:12]}.wav"
                rec = {**saved_takes[filename], "mode": "reused", "pause_after_ms": int(row["pause_after_ms"])}
                _restore_take_warnings(rec, manifest["warnings"])
                takes.append({**rec, "path": str(audio_dir / filename)})
                manifest["takes"].append(rec)
        elif backend == "official":
            staged_refs: dict[str, list[dict]] = {}
            official_srv = _OfficialSglangServer(
                settings["ttsModel"], job_dir, runtime_root, seed, eo, settings.get("quant")
            )
            asr_session: _AsrQaSession | None = None
            try:
                for profile, clips in (plan.get("voices") or {}).items():
                    if profile not in used_profiles:
                        continue
                    staged_refs[profile] = []
                    for idx_c, clip in enumerate(clips):
                        key = f"{profile}_{idx_c}"
                        flat_wav = Path(f"/content/yomibuta_{job_id}_voice_{key}.wav")
                        parts = int(voice_parts_map.get(key, 0))
                        if parts > 0:
                            _reassemble_if_chunked(flat_wav, parts)
                        if not flat_wav.is_file() or file_hash(flat_wav) != clip["wav_sha256"]:
                            raise RuntimeError(f"参照WAVの検証に失敗しました: {flat_wav}")
                        staged_refs[profile].append({"local_wav": str(flat_wav), "transcript": clip["transcript"]})

                if not official_srv.start(deadline):
                    tail = ""
                    if official_srv.log_path.is_file():
                        tail = "\n" + official_srv.log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                    raise RuntimeError(f"公式推論サーバーの起動に失敗しました（ログ: {official_srv.log_path}）{tail}")
                sgl_ver = official_srv.installed_version()
                manifest["environment"]["sglang_omni_version"] = sgl_ver
                manifest["environment"]["sglang_pip_spec"] = eo.get("sglang_pip_spec")
                if qa_enabled:
                    if str(qa_opts["device"]) in ("auto", "gpu"):
                        asr_bin = _ensure_speech_binary(runtime_root, bin_gz_path, bin_parts, deadline)
                    else:
                        asr_bin = ensure_asr_speech_binary(runtime_root, lambda cap: _remaining_sec(deadline, cap))
                    asr_model = ensure_haas_model(runtime_root, str(qa_opts["asrQuant"]))
                    ensure_janome_installed(_remaining_sec(deadline, 180.0))
                    manifest["environment"]["asr_qa_model"] = asr_model.name
                    manifest["environment"]["asr_qa_device"] = str(qa_opts["device"])
                    asr_session = _AsrQaSession(asr_bin, asr_model, qa_opts, job_dir / "haas_asr_serve.log")
                    asr_session.start(deadline)
                _flush_manifest()

                official_restarts = 0
                official_dead = False
                total = len(requests)
                for idx, row in enumerate(requests, 1):
                    sid = row["segment_id"]
                    filename = f"{sid}_{row['fingerprint'][:12]}.wav"
                    out_wav = audio_dir / filename
                    if filename in saved_takes:
                        print(f"PROGRESS [{idx}/{total}] Reusing verified {sid}.", flush=True)
                        rec = {**saved_takes[filename], "mode": "reused", "pause_after_ms": int(row["pause_after_ms"])}
                        _restore_take_warnings(rec, manifest["warnings"])
                        takes.append({**rec, "path": str(out_wav)})
                        manifest["takes"].append(rec)
                        continue

                    req = row["request"]
                    clips_for_req = staged_refs.get(req["voice_profile"], []) if req["voice_profile"] != "none" else []

                    def _official_attempt(
                        _attempt: int,
                        try_seed: int,
                        tmp_wav: Path,
                        repair_hint: dict | None = None,
                    ) -> tuple[str | None, bool]:
                        nonlocal official_restarts, official_dead
                        if official_dead:
                            raise RuntimeError("公式推論サーバーが異常終了し、再起動にも失敗しました")
                        if official_srv.proc is None or official_srv.proc.poll() is not None:
                            if official_restarts < 1:
                                official_restarts += 1
                                if not official_srv.start(deadline):
                                    official_dead = True
                                    raise RuntimeError("公式推論サーバーの再起動に失敗しました")
                            else:
                                official_dead = True
                                raise RuntimeError("公式推論サーバーが再度異常終了しました")
                        use_prompt = str(repair_hint["prompt"]) if repair_hint and repair_hint.get("prompt") else req["prompt"]
                        if official_srv.synthesize(use_prompt, clips_for_req, tmp_wav, try_seed, deadline):
                            return "official", False
                        if (official_srv.proc is None or official_srv.proc.poll() is not None) and official_restarts < 1:
                            official_restarts += 1
                            if official_srv.start(deadline):
                                if official_srv.synthesize(use_prompt, clips_for_req, tmp_wav, try_seed, deadline):
                                    return "official", False
                            else:
                                official_dead = True
                        return None, False

                    rec_clean, utt_warns = _run_utterance_with_retries(
                        idx=idx,
                        total=total,
                        row=row,
                        audio_dir=audio_dir,
                        sample_rate=sample_rate,
                        max_seconds=max_seconds,
                        attempt_fn=_official_attempt,
                        asr_session=asr_session,
                        qa_opts=qa_opts,
                        deadline=deadline,
                        supports_pause_clamp=False,
                    )
                    manifest["warnings"].extend(utt_warns)
                    saved_takes[filename] = rec_clean
                    atomic_json(takes_state_path, saved_takes)
                    takes.append({**rec_clean, "path": str(out_wav)})
                    manifest["takes"].append(rec_clean)
                    _flush_manifest()
            finally:
                official_srv.stop()
                if asr_session is not None:
                    asr_session.stop()
                for clips in staged_refs.values():
                    for c in clips:
                        Path(c["local_wav"]).unlink(missing_ok=True)
                for leftover in Path("/content").glob(f"yomibuta_{job_id}_voice_*.wav*"):
                    leftover.unlink(missing_ok=True)
        elif backend == "llama_cpp_gguf":
            _check_llama_gpu_compat()
            llama_bin = _ensure_llama_server_binary(runtime_root, deadline)
            llama_spec = LLAMA_GGUF_SPECS[settings["quant"]]
            model_path, mmproj_path = _ensure_llama_model(runtime_root, settings["quant"])
            manifest["environment"]["llama_server_binary_sha256"] = LLAMA_SERVER_BINARY_SHA256
            manifest["environment"]["gguf_file"] = model_path.name
            manifest["environment"]["gguf_sha256"] = llama_spec.get("gguf_sha256")
            manifest["environment"]["mmproj_file"] = mmproj_path.name
            manifest["environment"]["mmproj_sha256"] = llama_spec.get("mmproj_sha256")
            manifest["environment"]["gguf_revision"] = llama_spec.get("revision")
            llama_srv = _LlamaCppServer(llama_bin, model_path, mmproj_path, eo, job_dir / "llama_server.log")
            asr_session = None
            try:
                if not llama_srv.start(deadline):
                    tail = ""
                    if llama_srv.log_path.is_file():
                        tail = "\n" + llama_srv.log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
                    raise RuntimeError(f"llama-server の起動に失敗しました（ログ: {llama_srv.log_path}）{tail}")
                if qa_enabled:
                    if str(qa_opts["device"]) in ("auto", "gpu"):
                        asr_bin = _ensure_speech_binary(runtime_root, bin_gz_path, bin_parts, deadline)
                    else:
                        asr_bin = ensure_asr_speech_binary(runtime_root, lambda cap: _remaining_sec(deadline, cap))
                    asr_model = ensure_haas_model(runtime_root, str(qa_opts["asrQuant"]))
                    ensure_janome_installed(_remaining_sec(deadline, 180.0))
                    manifest["environment"]["asr_qa_model"] = asr_model.name
                    manifest["environment"]["asr_qa_device"] = str(qa_opts["device"])
                    asr_session = _AsrQaSession(asr_bin, asr_model, qa_opts, job_dir / "haas_asr_serve.log")
                    asr_session.start(deadline)
                _flush_manifest()

                llama_restarts = 0
                llama_dead = False
                total = len(requests)
                for idx, row in enumerate(requests, 1):
                    sid = row["segment_id"]
                    filename = f"{sid}_{row['fingerprint'][:12]}.wav"
                    out_wav = audio_dir / filename
                    if filename in saved_takes:
                        print(f"PROGRESS [{idx}/{total}] Reusing verified {sid}.", flush=True)
                        rec = {**saved_takes[filename], "mode": "reused", "pause_after_ms": int(row["pause_after_ms"])}
                        _restore_take_warnings(rec, manifest["warnings"])
                        takes.append({**rec, "path": str(out_wav)})
                        manifest["takes"].append(rec)
                        continue

                    req = row["request"]

                    def _llama_attempt(
                        _attempt: int,
                        try_seed: int,
                        tmp_wav: Path,
                        repair_hint: dict | None = None,
                    ) -> tuple[str | None, bool]:
                        nonlocal llama_restarts, llama_dead
                        if llama_dead:
                            raise RuntimeError("llama-server が異常終了し、再起動にも失敗しました")
                        if not llama_srv.is_alive():
                            if llama_restarts < 1:
                                llama_restarts += 1
                                if not llama_srv.start(deadline):
                                    llama_dead = True
                                    raise RuntimeError("llama-server の再起動に失敗しました")
                            else:
                                llama_dead = True
                                raise RuntimeError("llama-server が再度異常終了しました")
                        use_prompt = str(repair_hint["prompt"]) if repair_hint and repair_hint.get("prompt") else req["prompt"]
                        if llama_srv.synthesize(use_prompt, tmp_wav, try_seed, deadline):
                            return "llama_server", False
                        if not llama_srv.is_alive() and llama_restarts < 1:
                            llama_restarts += 1
                            if llama_srv.start(deadline):
                                if llama_srv.synthesize(use_prompt, tmp_wav, try_seed, deadline):
                                    return "llama_server", False
                            else:
                                llama_dead = True
                        return None, False

                    rec_clean, utt_warns = _run_utterance_with_retries(
                        idx=idx,
                        total=total,
                        row=row,
                        audio_dir=audio_dir,
                        sample_rate=sample_rate,
                        max_seconds=max_seconds,
                        attempt_fn=_llama_attempt,
                        asr_session=asr_session,
                        qa_opts=qa_opts,
                        deadline=deadline,
                        supports_pause_clamp=False,
                    )
                    manifest["warnings"].extend(utt_warns)
                    saved_takes[filename] = rec_clean
                    atomic_json(takes_state_path, saved_takes)
                    takes.append({**rec_clean, "path": str(out_wav)})
                    manifest["takes"].append(rec_clean)
                    _flush_manifest()
            finally:
                llama_srv.stop()
                if asr_session is not None:
                    asr_session.stop()
        else:
            speech_bin = _ensure_speech_binary(runtime_root, bin_gz_path, bin_parts, deadline)
            model_path = _ensure_gguf_model(runtime_root, settings["quant"])
            manifest["environment"]["speech_binary_sha256"] = PREBUILT_BINARY_SHA256
            manifest["environment"]["gguf_file"] = model_path.name
            asr_session = None
            if qa_enabled:
                if str(qa_opts["device"]) in ("auto", "gpu"):
                    asr_bin = speech_bin
                else:
                    asr_bin = ensure_asr_speech_binary(runtime_root, lambda cap: _remaining_sec(deadline, cap))
                asr_model = ensure_haas_model(runtime_root, str(qa_opts["asrQuant"]))
                ensure_janome_installed(_remaining_sec(deadline, 180.0))
                manifest["environment"]["asr_qa_model"] = asr_model.name
                manifest["environment"]["asr_qa_device"] = str(qa_opts["device"])
                asr_session = _AsrQaSession(asr_bin, asr_model, qa_opts, job_dir / "haas_asr_serve.log")
            _flush_manifest()

            voice_files = _prepare_voice_profiles(
                runtime_root,
                job_id,
                speech_bin,
                model_path,
                plan.get("voices") or {},
                used_profiles,
                voice_parts_map,
                deadline,
            )

            server = _ResidentSpeechServer(speech_bin, model_path, voice_files, seed, eo, job_dir / "speech_serve.log")
            # Review N-01: Bound server startup attempts so an unstartable/hung server never spins 120s per retry!
            serve_disabled = False
            serve_restarts = 0

            try:
                serve_disabled = not server.start(deadline)
                if asr_session is not None:
                    asr_session.start(deadline)
                total = len(requests)
                for idx, row in enumerate(requests, 1):
                    sid = row["segment_id"]
                    filename = f"{sid}_{row['fingerprint'][:12]}.wav"
                    out_wav = audio_dir / filename
                    if filename in saved_takes:
                        print(f"PROGRESS [{idx}/{total}] Reusing verified {sid}.", flush=True)
                        rec = {**saved_takes[filename], "mode": "reused", "pause_after_ms": int(row["pause_after_ms"])}
                        _restore_take_warnings(rec, manifest["warnings"])
                        takes.append({**rec, "path": str(out_wav)})
                        manifest["takes"].append(rec)
                        continue

                    req = row["request"]
                    req_eo = req.get("engine_options") or eo

                    def _gguf_attempt(
                        _attempt: int,
                        try_seed: int,
                        tmp_wav: Path,
                        repair_hint: dict | None = None,
                    ) -> tuple[str | None, bool]:
                        nonlocal serve_disabled, serve_restarts
                        use_prompt = str(repair_hint["prompt"]) if repair_hint and repair_hint.get("prompt") else req["prompt"]
                        use_eo = req_eo
                        if repair_hint and repair_hint.get("max_pause_frames"):
                            use_eo = {
                                **req_eo,
                                "max_pause_frames": max(int(req_eo["max_pause_frames"]), int(repair_hint["max_pause_frames"])),
                            }
                        if not serve_disabled and not server.is_alive():
                            if serve_restarts < 1:
                                serve_restarts += 1
                                if not server.start(deadline):
                                    serve_disabled = True
                            else:
                                serve_disabled = True
                        if not serve_disabled and server.is_alive():
                            if server.synthesize(use_prompt, req["voice_profile"], tmp_wav, try_seed, deadline):
                                return "serve", False
                            # Server failed mid-request; stop it to free VRAM before CLI fallback
                            server.stop()
                            if serve_restarts >= 1:
                                serve_disabled = True
                        ok_cli, hit_max_cli = _synthesize_cli(
                            speech_bin,
                            model_path,
                            voice_files,
                            use_prompt,
                            req["voice_profile"],
                            try_seed,
                            use_eo,
                            tmp_wav,
                            deadline,
                        )
                        return ("cli" if ok_cli else None), hit_max_cli

                    rec_clean, utt_warns = _run_utterance_with_retries(
                        idx=idx,
                        total=total,
                        row=row,
                        audio_dir=audio_dir,
                        sample_rate=sample_rate,
                        max_seconds=max_seconds,
                        attempt_fn=_gguf_attempt,
                        asr_session=asr_session,
                        qa_opts=qa_opts,
                        deadline=deadline,
                    )
                    manifest["warnings"].extend(utt_warns)
                    saved_takes[filename] = rec_clean
                    atomic_json(takes_state_path, saved_takes)
                    takes.append({**rec_clean, "path": str(out_wav)})
                    manifest["takes"].append(rec_clean)
                    _flush_manifest()
            finally:
                server.stop()
                if asr_session is not None:
                    asr_session.stop()

        result_wav = job_dir / "result.wav"
        segments_zip = job_dir / "segments.zip"
        norm_rms_db = settings.get("normalizeRmsDb")
        combined_meta = assemble_wavs(
            takes,
            result_wav,
            expected_sample_rate=sample_rate,
            normalize_rms_db=norm_rms_db,
        )
        zip_meta = pack_segments_zip(takes, segments_zip)

        manifest["download_chunks"] = {
            "result.wav": _split_for_download(result_wav, f"{artifact_prefix}_result"),
            "segments.zip": _split_for_download(segments_zip, f"{artifact_prefix}_segments"),
        }
        manifest["status"] = "complete"
        manifest["combined"] = {"file": "result.wav", **combined_meta}
        manifest["segments_zip"] = zip_meta
        manifest["elapsed_total_sec"] = round(time.monotonic() - started_all, 3)
        plan_path.unlink(missing_ok=True)

    except Exception as exc:
        manifest["status"] = "failed"
        manifest["elapsed_total_sec"] = round(time.monotonic() - started_all, 3)
        manifest["errors"].append({"error": str(exc), "traceback": traceback.format_exc()})
    finally:
        for idx_b in range(bin_parts):
            Path(f"{bin_gz_path}.part{idx_b:02d}").unlink(missing_ok=True)
        _flush_manifest()
        print(f"YOMIBUTA_STATUS {manifest['status']}", flush=True)
        print(f"YOMIBUTA_MANIFEST {manifest_remote}", flush=True)

    return 0 if manifest["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
