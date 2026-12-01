"""Haas-ja-v1.0 ASR quality-assurance guardrail for Drama-3 narration synthesis.

Detects catastrophic autoregressive TTS failures (empty speech, early-EOS tail drop,
head drop, repetition loops, inline-tag / caption read-aloud leaks, and severe
transcript divergence) while tolerating benign kanji/kana orthographic differences
via katakana phonetic normalization.
"""
from __future__ import annotations

import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import IO, Callable

from .core import ASR_SPEECH_CPU_ZIP_SHA256, ASR_SPEECH_CPU_ZIP_URL, HAAS_ASR_SPECS, file_hash

DEFAULT_QA_OPTIONS: dict[str, object] = {
    "enabled": True,
    "asrQuant": "Q8_0",
    "device": "cpu",
    "maxAttempts": 4,
    "cerThreshold": 0.35,
    "tailDropRatio": 0.25,
    "strict": False,
    "asmrRelax": False,
    "autoRepairTailDrop": True,
}

ALLOWED_ASR_DEVICES: frozenset[str] = frozenset({"cpu", "auto", "gpu"})

# Keep only letters/digits/kana after reading conversion; strip punctuation, quotes, spaces, symbols
_KEEP_KANA_ALNUM_RE = re.compile(r"[^\u3041-\u3096\u30A1-\u30FA\u30FC0-9A-Z]+")
_MULTI_CHOON_RE = re.compile(r"ー{2,}")
_OU_LONG_VOWEL_RE = re.compile(r"([オコソトノホモヨロヲゴゾドボポォョ])ウ")
_EI_LONG_VOWEL_RE = re.compile(r"([エケセテネヘメレゲゼデベペェ])イ")
_INT_RUN_RE = re.compile(r"\d+")
_REPEATED_PHRASE_RE = re.compile(r"(.{4,12})\1{2,}")
_CLAUSE_SPLIT_RE = re.compile(r"[、。！？!?,.\s　/／・()（）「」『』［］\[\]…―\-]+")
# Punctuation/space-delimited non-lexical ASMR breath/lip/sigh fillers (stripped only when `asmrRelax=True`)
_ASMR_FILLER_TOKENS = (
    r"[んン]+[ぁァ]*[っッー]*",
    r"[ふフ][ぁぅァゥ]+[っッー]*",
    r"[はハ][ぁあァア]+[っッー]*",
    r"[あア][ぁっーァッ]+",
    r"(?:ちゅ|チュ)[ぷっーァプッ]*",
    r"(?:じゅる|ジュル)[っッー]*",
    r"(?:れろ|レロ)[っッー]*",
    r"(?:ぺろ|ペロ)[っッー]*",
    r"(?:くちゅ|クチュ)[っッー]*",
)
_ASMR_FILLER_RE = re.compile(
    r"(?:^|(?<=[、。！？!?,.\s　「」『』()（）…―\-]))"
    r"(?:" + "|".join(_ASMR_FILLER_TOKENS) + r")"
    r"(?=$|[、。！？!?,.\s　「」『』()（）…―\-])"
)


def strip_asmr_fillers(text: str) -> str:
    """Remove standalone punctuation/space-bounded ASMR breath/lip fillers while preserving real lexical words."""
    if not text:
        return ""
    prev = text
    for _ in range(4):
        nxt = _ASMR_FILLER_RE.sub("", prev)
        if nxt == prev:
            break
        prev = nxt
    return prev

_PHONETIC_EQUIV_TABLE = str.maketrans(
    {
        "ヅ": "ズ",
        "ヂ": "ジ",
        "ヲ": "オ",
        "ヮ": "ワ",
        "ヵ": "カ",
        "ヶ": "ケ",
        "ヴ": "ブ",
    }
)

_DIGIT_KANA = ("ゼロ", "イチ", "ニ", "サン", "ヨン", "ゴ", "ロク", "ナナ", "ハチ", "キュウ")
_SMALL_UNITS = (
    (1000, "セン", {1: "セン", 3: "サンゼン", 8: "ハッセン"}),
    (100, "ヒャク", {1: "ヒャク", 3: "サンビャク", 6: "ロッピャク", 8: "ハッピャク"}),
    (10, "ジュウ", {1: "ジュウ"}),
)
_LARGE_UNITS = (
    (10**12, "チョウ"),
    (10**8, "オク"),
    (10**4, "マン"),
)

_JANOME_STATE: dict[str, object] = {"loaded": False, "tokenizer": None}


def _int_to_katakana(num_str: str) -> str:
    """Convert an integer string into standard Japanese katakana reading."""
    if len(num_str) > 16 or (len(num_str) > 1 and num_str.startswith("0")):
        return "".join(_DIGIT_KANA[int(ch)] for ch in num_str)
    val = int(num_str)
    if val == 0:
        return "ゼロ"

    def _under_10000(n: int) -> str:
        parts: list[str] = []
        rem = n
        for unit_val, unit_kana, specials in _SMALL_UNITS:
            d, rem = divmod(rem, unit_val)
            if d == 0:
                continue
            if d in specials:
                parts.append(specials[d])
            else:
                parts.append(_DIGIT_KANA[d] + unit_kana)
        if rem > 0:
            parts.append(_DIGIT_KANA[rem])
        return "".join(parts)

    out: list[str] = []
    rem = val
    for big_val, big_kana in _LARGE_UNITS:
        chunk, rem = divmod(rem, big_val)
        if chunk > 0:
            if big_val == 10**12 and chunk == 1:
                out.append("イッチョウ")
            else:
                out.append(_under_10000(chunk) + big_kana)
    if rem > 0:
        out.append(_under_10000(rem))
    return "".join(out)


def _hiragana_to_katakana(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x3041 <= code <= 0x3096:
            chars.append(chr(code + 0x60))
        else:
            chars.append(ch)
    return "".join(chars)


def get_janome_tokenizer(auto_load: bool = True):
    """Return cached `janome.tokenizer.Tokenizer` if installed, else `None`."""
    if not auto_load:
        return None
    if _JANOME_STATE["loaded"]:
        return _JANOME_STATE["tokenizer"]
    _JANOME_STATE["loaded"] = True
    try:
        from janome.tokenizer import Tokenizer  # type: ignore[import-not-found]

        _JANOME_STATE["tokenizer"] = Tokenizer()
    except Exception:
        _JANOME_STATE["tokenizer"] = None
    return _JANOME_STATE["tokenizer"]


def ensure_janome_installed(timeout_sec: float = 180.0) -> bool:
    """Install pure-Python `janome` wheel if missing in the Colab worker."""
    if get_janome_tokenizer() is not None:
        return True
    print("PROGRESS Installing pure-Python janome tokenizer for ASR QA...", flush=True)
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "--", "janome>=0.5.0,<0.6.0"],
            check=True,
            timeout=max(5.0, timeout_sec),
        )
        _JANOME_STATE["loaded"] = False
        return get_janome_tokenizer() is not None
    except Exception as exc:
        print(f"WARNING janome install failed ({exc}); falling back to surface kana normalization.", flush=True)
        return False


def normalize_reading(
    text: str,
    *,
    reading_fn: Callable[[str], str] | None = None,
    use_janome: bool = True,
) -> str:
    """Normalize Japanese text into comparable katakana phonetic form."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    if reading_fn is not None:
        norm = reading_fn(norm)
    else:
        tok = get_janome_tokenizer(auto_load=use_janome)
        if tok is not None:
            pieces: list[str] = []
            for token in tok.tokenize(norm):
                pos = str(getattr(token, "part_of_speech", ""))
                surf = getattr(token, "surface", "")
                read = getattr(token, "reading", "*")
                phon = getattr(token, "phonetic", "*")
                if pos.startswith("助詞,") and surf == "は":
                    pieces.append("ワ")
                elif pos.startswith("助詞,") and surf == "へ":
                    pieces.append("エ")
                elif read and read != "*":
                    pieces.append(read)
                elif phon and phon != "*":
                    pieces.append(phon)
                else:
                    pieces.append(surf)
            norm = "".join(pieces)

    norm = _INT_RUN_RE.sub(lambda m: _int_to_katakana(m.group(0)), norm)
    norm = _hiragana_to_katakana(norm.upper())
    norm = norm.translate(_PHONETIC_EQUIV_TABLE)
    norm = _KEEP_KANA_ALNUM_RE.sub("", norm)
    norm = _OU_LONG_VOWEL_RE.sub(r"\1ー", norm)
    norm = _EI_LONG_VOWEL_RE.sub(r"\1ー", norm)
    norm = _MULTI_CHOON_RE.sub("ー", norm)
    return norm


def align_readings(exp: str, hyp: str) -> dict[str, int]:
    """Compute exact Levenshtein alignment metrics between expected and ASR katakana strings."""
    n = len(exp)
    m = len(hyp)
    if n == 0:
        return {
            "distance": m,
            "substitutions": 0,
            "deletions": 0,
            "insertions": m,
            "head_unmatched": 0,
            "tail_unmatched": 0,
        }
    if m == 0:
        return {
            "distance": n,
            "substitutions": 0,
            "deletions": n,
            "insertions": 0,
            "head_unmatched": n,
            "tail_unmatched": n,
        }

    # Standard DP table (n+1) x (m+1)
    # Backpointer codes: 0=Match, 1=Sub, 2=Del(exp), 3=Ins(hyp)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    bt = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0] = i
        bt[i][0] = 2
    for j in range(1, m + 1):
        dp[0][j] = j
        bt[0][j] = 3

    for i in range(1, n + 1):
        ec = exp[i - 1]
        row_prev = dp[i - 1]
        row_cur = dp[i]
        bt_cur = bt[i]
        for j in range(1, m + 1):
            same = ec == hyp[j - 1]
            diag = row_prev[j - 1] + (0 if same else 1)
            dele = row_prev[j] + 1
            ins = row_cur[j - 1] + 1
            if diag <= dele and diag <= ins:
                row_cur[j] = diag
                bt_cur[j] = 0 if same else 1
            elif dele <= ins:
                row_cur[j] = dele
                bt_cur[j] = 2
            else:
                row_cur[j] = ins
                bt_cur[j] = 3

    subs = dels = inss = 0
    i, j = n, m
    while i > 0 or j > 0:
        op = bt[i][j]
        if op == 0:
            i -= 1
            j -= 1
        elif op == 1:
            subs += 1
            i -= 1
            j -= 1
        elif op == 2:
            dels += 1
            i -= 1
        else:
            inss += 1
            j -= 1

    total_dist = dp[n][m]
    # Exact tail truncation length: largest suffix `exp[k:]` whose removal decreases edit distance by `n - k`
    # (immune to stray single-vowel matches inside an unspoken suffix).
    k_min = n
    for k in range(n + 1):
        if dp[k][m] + (n - k) == total_dist:
            k_min = k
            break
    tail_unmatched = n - k_min

    # Symmetric reverse DP for exact head truncation length (`exp[:n - r_min]`)
    rev_prev = list(range(m + 1))
    r_min = n
    if rev_prev[m] + n == total_dist:
        r_min = 0
    else:
        for r in range(1, n + 1):
            ec_r = exp[n - r]
            rev_cur = [r] + [0] * m
            for j in range(1, m + 1):
                diag = rev_prev[j - 1] + (0 if ec_r == hyp[m - j] else 1)
                dele = rev_prev[j] + 1
                ins = rev_cur[j - 1] + 1
                rev_cur[j] = diag if (diag <= dele and diag <= ins) else (dele if dele <= ins else ins)
            rev_prev = rev_cur
            if rev_prev[m] + (n - r) == total_dist:
                r_min = r
                break
    head_unmatched = n - r_min

    return {
        "distance": total_dist,
        "substitutions": subs,
        "deletions": dels,
        "insertions": inss,
        "head_unmatched": head_unmatched,
        "tail_unmatched": tail_unmatched,
    }


def build_leak_phrases(
    inline_tags: list[str] | tuple[str, ...],
    caption: str,
    expected_reading: str,
    *,
    reading_fn: Callable[[str], str] | None = None,
    use_janome: bool = True,
) -> list[str]:
    """Extract normalized katakana phrases from inline tags and caption that must not be spoken aloud."""
    candidates: set[str] = set()
    for tag in inline_tags:
        inner = tag.strip().strip("[]［］")
        r = normalize_reading(inner, reading_fn=reading_fn, use_janome=use_janome)
        if len(r) >= 4 and r not in expected_reading:
            candidates.add(r)

    if caption:
        for clause in _CLAUSE_SPLIT_RE.split(caption):
            r = normalize_reading(clause, reading_fn=reading_fn, use_janome=use_janome)
            if len(r) < 6:
                continue
            if r not in expected_reading:
                candidates.add(r)
            # Also add 6-mora windows so partial read-aloud of long style captions is caught
            for start in range(0, len(r) - 5, 2):
                win = r[start : start + 6]
                if win not in expected_reading:
                    candidates.add(win)

    return sorted(candidates)


def _has_excessive_repetition(exp: str, hyp: str) -> bool:
    n = len(exp)
    m = len(hyp)
    if n >= 6 and m > max(n + 8, math.ceil(n * 1.45)):
        return True
    if n < 6 and m > max(12, n * 3):
        return True
    for match in _REPEATED_PHRASE_RE.finditer(hyp):
        unit = match.group(1)
        if unit * 3 not in exp:
            return True
    return False


def evaluate_qa(
    expected_text: str,
    asr_text: str,
    *,
    inline_tags: list[str] | tuple[str, ...] = (),
    caption: str = "",
    cer_threshold: float = 0.35,
    tail_drop_ratio: float = 0.25,
    asmr_relax: bool = False,
    reading_fn: Callable[[str], str] | None = None,
    use_janome: bool = True,
) -> dict[str, object]:
    """Evaluate an ASR transcription against the tag-stripped expected utterance."""
    exp = normalize_reading(expected_text, reading_fn=reading_fn, use_janome=use_janome)
    hyp = normalize_reading(asr_text, reading_fn=reading_fn, use_janome=use_janome)
    aln = align_readings(exp, hyp)
    n = len(exp)
    m = len(hyp)
    cer = round(aln["distance"] / n, 4) if n > 0 else 0.0

    # When `asmr_relax=True`, evaluate head/tail drop and CER against the lexical core (without breath/lip fillers),
    # crediting ASR insertions up to the removed filler length budget so misheard sighs don't cause false retries.
    eval_n = n
    eval_aln = aln
    eval_cer = cer
    if asmr_relax and n > 0:
        core_text = strip_asmr_fillers(expected_text)
        exp_core = normalize_reading(core_text, reading_fn=reading_fn, use_janome=use_janome)
        filler_budget = n - len(exp_core)
        if exp_core and filler_budget > 0:
            core_aln = align_readings(exp_core, hyp)
            adj_dist = max(0, core_aln["distance"] - min(core_aln["insertions"], filler_budget))
            core_cer = round(adj_dist / len(exp_core), 4)
            eval_n = len(exp_core)
            eval_aln = core_aln
            eval_cer = min(cer, core_cer)

    flags: list[str] = []
    if eval_n >= 4 and m == 0:
        flags.append("empty_speech")

    if eval_n >= 8 and m > 0:
        tail_min = max(4, math.ceil(eval_n * tail_drop_ratio))
        if eval_aln["tail_unmatched"] >= tail_min:
            flags.append("tail_drop")
        if eval_aln["head_unmatched"] >= 4:
            flags.append("head_drop")

    if _has_excessive_repetition(exp, hyp):
        flags.append("repetition_loop")

    if m >= 4:
        leak_phrases = build_leak_phrases(
            inline_tags,
            caption,
            exp,
            reading_fn=reading_fn,
            use_janome=use_janome,
        )
        if any(lp in hyp for lp in leak_phrases):
            flags.append("prompt_leak")

    # Short interjections (<= 3 moras, e.g. "うん", "えっ") are exempt from CER threshold
    if eval_n >= 6:
        if eval_cer > cer_threshold:
            flags.append("high_cer")
    elif 4 <= eval_n <= 5:
        if eval_cer > max(cer_threshold, 0.50):
            flags.append("high_cer")

    return {
        "passed": len(flags) == 0,
        "asr_text": asr_text.strip(),
        "expected_reading": exp,
        "asr_reading": hyp,
        "reading_cer": eval_cer,
        "substitutions": eval_aln["substitutions"],
        "deletions": eval_aln["deletions"],
        "insertions": eval_aln["insertions"],
        "head_unmatched": eval_aln["head_unmatched"],
        "tail_unmatched": eval_aln["tail_unmatched"],
        "flags": flags,
    }


def qa_take_rank_key(
    meta: dict,
    *,
    hit_max: bool,
    min_expected_sec: float,
    qa_result: dict | None,
) -> tuple[int, int, int, float, float]:
    """Smaller tuple is strictly better when ranking candidate takes across retries."""
    early_eos = min_expected_sec > 0 and float(meta["seconds"]) < min_expected_sec
    if qa_result is None:
        return (
            1 if hit_max else 0,
            1 if early_eos else 0,
            0,
            0.0,
            -float(meta["seconds"]),
        )
    flags = set(qa_result.get("flags") or ())
    fatal_tier = 1 if (hit_max or "empty_speech" in flags or "prompt_leak" in flags) else 0
    severe_tier = 1 if (early_eos or "tail_drop" in flags or "head_drop" in flags or "repetition_loop" in flags) else 0
    qa_failed = 0 if qa_result.get("passed") else 1
    cer_score = float(qa_result.get("reading_cer") or 0.0)
    return (fatal_tier, severe_tier, qa_failed, cer_score, -float(meta["seconds"]))


def ensure_asr_speech_binary(
    runtime_root: Path,
    remaining_sec_fn: Callable[[float], float],
) -> Path:
    """Download and SHA-256 verify official portable `speech.cpp` Linux x64 CPU binary (no AVX-512)."""
    bin_dir = runtime_root / "asr_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    speech_bin = bin_dir / "speech"
    stamp = bin_dir / "speech_cpu.sha256"

    if (
        speech_bin.is_file()
        and stamp.is_file()
        and stamp.read_text(encoding="utf-8").strip() == ASR_SPEECH_CPU_ZIP_SHA256
    ):
        print("PROGRESS Reusing verified portable speech.cpp CPU binary for ASR QA.", flush=True)
        return speech_bin

    zip_path = bin_dir / "speech_cpu.zip.tmp"
    print("PROGRESS Downloading portable speech.cpp CPU binary for Haas ASR QA...", flush=True)
    req = urllib.request.Request(ASR_SPEECH_CPU_ZIP_URL, headers={"User-Agent": "Yomibuta-colab/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=remaining_sec_fn(180.0)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"speech.cpp CPU バイナリ取得に失敗しました (HTTP {resp.status})")
            zip_path.write_bytes(resp.read())
        actual_sha = file_hash(zip_path)
        if actual_sha != ASR_SPEECH_CPU_ZIP_SHA256:
            raise RuntimeError(
                f"speech.cpp CPU バイナリのSHA256が一致しません "
                f"(期待={ASR_SPEECH_CPU_ZIP_SHA256}, 実体={actual_sha})"
            )
        found_speech = False
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                base = Path(info.filename).name
                if base == "speech" or base.endswith(".so") or ".so." in base:
                    tmp_out = bin_dir / f"{base}.tmp"
                    tmp_out.write_bytes(zf.read(info))
                    if base == "speech":
                        tmp_out.chmod(tmp_out.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                        found_speech = True
                    os.replace(tmp_out, bin_dir / base)
        if not found_speech or not speech_bin.is_file():
            raise RuntimeError("speech.cpp CPU アーカイブ内に speech 実行ファイルが見つかりません")
        stamp.write_text(ASR_SPEECH_CPU_ZIP_SHA256 + "\n", encoding="utf-8")
        return speech_bin
    finally:
        zip_path.unlink(missing_ok=True)


def ensure_haas_model(runtime_root: Path, asr_quant: str) -> Path:
    """Download and SHA-256 verify `sakasegawa/Haas-ja-v1.0-GGUF` into `runtime_root/models`."""
    spec = HAAS_ASR_SPECS[asr_quant]
    model_dir = runtime_root / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    gguf_link = model_dir / spec["gguf_file"]
    stamp = model_dir / f"{spec['gguf_file']}.sha256"
    expected_sha = spec["gguf_sha256"]

    if gguf_link.is_file() and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == expected_sha:
        print(f"PROGRESS Reusing verified Haas ASR model: {spec['gguf_file']}", flush=True)
        return gguf_link

    print(f"PROGRESS Downloading Haas ASR model ({asr_quant}): {spec['gguf_file']}...", flush=True)
    from huggingface_hub import hf_hub_download

    gguf_cached = Path(hf_hub_download(spec["repo"], spec["gguf_file"]))
    print("PROGRESS Verifying Haas ASR GGUF SHA-256...", flush=True)
    actual_sha = file_hash(gguf_cached)
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"Haas ASR GGUFのSHA256が一致しません (期待={expected_sha}, 実体={actual_sha})"
        )
    stamp.write_text(expected_sha + "\n", encoding="utf-8")
    if gguf_link.exists() or gguf_link.is_symlink():
        gguf_link.unlink()
    os.symlink(gguf_cached, gguf_link)
    return gguf_link


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _encode_multipart_wav(wav_path: Path) -> tuple[bytes, str]:
    boundary = f"----YomibutaAsrBoundary{uuid.uuid4().hex}"
    wav_bytes = wav_path.read_bytes()
    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="response_format"\r\n\r\n'
        f"json\r\n".encode("utf-8"),
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{wav_path.name}"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8"),
        wav_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class ResidentAsrServer:
    """Dedicated resident `speech serve` process for Haas-ja-v1.0 QA transcription."""

    def __init__(self, speech_bin: Path, model_path: Path, device: str, log_path: Path):
        self.speech_bin = speech_bin
        self.model_path = model_path
        self.device = device
        self.log_path = log_path
        self.port = _find_free_port()
        self.proc: subprocess.Popen | None = None
        self._log_fh: IO[str] | None = None

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, remaining_sec_fn: Callable[[float], float], startup_timeout: float = 90.0) -> bool:
        self.stop()
        self.port = _find_free_port()
        cmd = [
            str(self.speech_bin),
            "serve",
            str(self.model_path),
            "--device",
            self.device,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
        ]
        print(
            f"PROGRESS Starting resident Haas ASR server ({self.model_path.name}, device={self.device}) on 127.0.0.1:{self.port}...",
            flush=True,
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("a", encoding="utf-8")
        srv_env = {
            **os.environ,
            "LD_LIBRARY_PATH": f"{self.speech_bin.parent}:{os.environ.get('LD_LIBRARY_PATH', '')}",
        }
        self.proc = subprocess.Popen(cmd, env=srv_env, stdout=subprocess.DEVNULL, stderr=self._log_fh, text=True)

        wait_until = time.monotonic() + remaining_sec_fn(startup_timeout)
        while time.monotonic() < wait_until:
            if self.proc.poll() is not None:
                self.stop()
                return False
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2) as resp:
                    if resp.status == 200:
                        print("PROGRESS Resident Haas ASR server ready.", flush=True)
                        return True
            except Exception:
                time.sleep(0.3)
        self.stop()
        return False

    def transcribe(
        self,
        wav_path: Path,
        remaining_sec_fn: Callable[[float], float],
        *,
        reraise_exc_type: type[BaseException] = RuntimeError,
    ) -> str | None:
        if not self.is_alive():
            return None
        body, content_type = _encode_multipart_wav(wav_path)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/audio/transcriptions",
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=remaining_sec_fn(120.0)) as resp:
                if resp.status != 200:
                    return None
                raw = resp.read().decode("utf-8", errors="replace")
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict) and isinstance(doc.get("text"), str):
                    return doc["text"]
            except ValueError:
                return raw.strip()
            return None
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            print(f"WARNING Resident Haas ASR HTTP {exc.code}: {err_body}; falling back to CLI.", flush=True)
            return None
        except BaseException as exc:
            if isinstance(exc, reraise_exc_type):
                raise
            print(f"WARNING Resident Haas ASR request failed ({exc}); falling back to CLI.", flush=True)
            return None

    def stop(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=10)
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


def transcribe_cli(
    speech_bin: Path,
    model_path: Path,
    device: str,
    wav_path: Path,
    remaining_sec_fn: Callable[[float], float],
) -> str | None:
    """Single-shot `speech asr` fallback when resident ASR server is unavailable."""
    cmd = [
        str(speech_bin),
        "asr",
        "--device",
        device,
        str(model_path),
        "--",
        str(wav_path),
    ]
    cli_env = {
        **os.environ,
        "LD_LIBRARY_PATH": f"{speech_bin.parent}:{os.environ.get('LD_LIBRARY_PATH', '')}",
    }
    proc = subprocess.run(
        cmd,
        env=cli_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=remaining_sec_fn(180.0),
    )
    if proc.returncode == 0:
        return proc.stdout.strip()
    print(f"WARNING speech asr failed (rc={proc.returncode}): {proc.stderr[-300:]}", flush=True)
    return None
