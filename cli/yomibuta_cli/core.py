"""Core utilities, pinned artifact constants, and deterministic hashing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

CONTRACT = "yomibuta-drama3-v1"

PREBUILT_BINARY_NAME = "speech_cuda13_sm75_80_86_89_avx2.gz"
PREBUILT_BINARY_URL = (
    "https://github.com/karin-tsumugi-lab/koebuta-colab/releases/download/"
    "yomibuta-runtime-v1/speech_cuda13_sm75_80_86_89_avx2.gz"
)
PREBUILT_BINARY_SHA256 = "7b5efcde5073801d532e48858c912e5f51e2f73a3f8d356ed8e0d1db145d5ddb"

LLAMA_SERVER_BINARY_NAME = "llama_server_cuda13_sm80_89_avx2.gz"
LLAMA_SERVER_BINARY_URL = (
    "https://github.com/karin-tsumugi-lab/koebuta-colab/releases/download/"
    "yomibuta-runtime-v1/llama_server_cuda13_sm80_89_avx2.gz"
)
LLAMA_SERVER_BINARY_SHA256 = "6794eff7844c932b071785daa28b99297357449a06f67726c21a8da95dc02f11"

DEFAULT_MODEL = "Aratako/Drama-3-Japanese"
DEFAULT_BACKEND = "speech_cpp_gguf"
DEFAULT_QUANT = "IQ3_XXS"
DEFAULT_SAMPLE_RATE = 44100

# Exact default PyPI spec for official backend reproducibility (override via engineOptions.sglang_pip_spec)
DEFAULT_SGLANG_PIP_SPEC = "sglang-omni[fishaudio]==0.2.0"

GGUF_SPECS = {
    "IQ3_XXS": {
        "repo": "StudioYebisu-ship-it/Drama-3-Japanese-speech-cpp-gguf",
        "gguf_file": "Drama-35B-A3B-Japanese-v3-small-IQ3_XXS.gguf",
        "gguf_sha256": "98edad9311a64ea07524f54f24d6d6db77055a3fe7233f24d3bd4351626d9338",
        "sidecar_file": "Drama-35B-A3B-Japanese-v3-small-IQ3_XXS.gguf.json",
    },
}

LLAMA_GGUF_SPECS = {
    "Q4_K_M": {
        "repo": "mradermacher/Drama-3-Japanese-GGUF",
        "revision": "727e8acaf85730ca91f284a02e0b754b34c36e91",
        "gguf_file": "Drama-3-Japanese.Q4_K_M.gguf",
        "gguf_sha256": "85adbd9367bfcf14f43fe608f6b98221d9a1b5929d8ed7a50cc55fff90d1199d",
        "mmproj_file": "Drama-3-Japanese.mmproj-f16.gguf",
        "mmproj_sha256": "e447a3564529f9592af27a6073babd224a5e2fd20dff10d1c71c795d51d652ca",
    },
}

# Pinned official portable Linux x64 CPU build (AVX2/FMA/F16C, no AVX-512) for Haas-ja-v1.0 ASR QA
ASR_SPEECH_CPU_ZIP_URL = (
    "https://github.com/nyosegawa/speech.cpp/releases/download/v0.11.2/speech-0.11.2-linux-x64-cpu.zip"
)
ASR_SPEECH_CPU_ZIP_SHA256 = "e04de4380d8a0f1bdd61b1c61b7075363a7cadc78d31d40f64187750b0c39a7d"

# Pinned Haas-ja-v1.0 GGUF specs matching speech.cpp 0.11.2 built-in catalog
HAAS_ASR_SPECS = {
    "Q8_0": {
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
        "gguf_file": "Haas-616M-ja-v1.0-Q8_0.gguf",
        "gguf_sha256": "cd5f60b2f1c411404b83fca4a65e3ce30a26d9e951b6a346529e65f22758afeb",
    },
    "Q6_K": {
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
        "gguf_file": "Haas-616M-ja-v1.0-Q6_K.gguf",
        "gguf_sha256": "19b33195b691abda293648a02702086754e1392728871d0dafcd3d50682f5dc3",
    },
    "Q5_K": {
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
        "gguf_file": "Haas-616M-ja-v1.0-Q5_K.gguf",
        "gguf_sha256": "880ee2d3068b98834d88cff5794442a7f36f1808a6b365a5f6188a060b689658",
    },
    "Q4_K": {
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
        "gguf_file": "Haas-616M-ja-v1.0-Q4_K.gguf",
        "gguf_sha256": "d24d53f29b75214a933ff482b0de1217e0a800f4118cca39ad6cf03609a89d6f",
    },
    "F16": {
        "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
        "gguf_file": "Haas-616M-ja-v1.0-F16.gguf",
        "gguf_sha256": "f752e02f68c1dfff795900e40aa82e5302976fb5360080fcbd330d8b3c992cd8",
    },
}

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def file_hash(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def identifier(value: object, label: str, max_len: int = 64) -> str:
    if not isinstance(value, str) or not value or len(value) > max_len or not _IDENT_RE.fullmatch(value):
        raise ValueError(f"{label} は1〜{max_len}文字の英数字・_・-で指定してください: {value!r}")
    return value


def load_json(path: str | Path, *, max_bytes: int = 32 * 1024 * 1024) -> object:
    def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        out: dict[str, object] = {}
        for k, v in items:
            if k in out:
                raise ValueError(f"重複したJSONキー: {k}")
            out[k] = v
        return out

    p = Path(path)
    if p.stat().st_size > max_bytes:
        raise ValueError(f"JSONは{max_bytes // (1024 * 1024)}MiB以内にしてください")
    return json.loads(
        p.read_text(encoding="utf-8-sig"),
        object_pairs_hook=_pairs,
        parse_constant=lambda v: (_ for _ in ()).throw(ValueError(f"非有限値: {v}")),
    )


def atomic_json(path: str | Path, value: object) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
