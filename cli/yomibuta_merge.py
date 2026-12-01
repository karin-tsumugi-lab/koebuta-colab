#!/usr/bin/env python3
"""Merge multiple Yomibuta CLI run directories (chapters + partial retakes) into one master output.

Produces a complete, `audio_mix --init-plan`-compatible output directory containing:
- `plan.json` (master plan built from `--scenario` and `--settings`)
- `result.wav` (assembled with master `pause_after_ms` and `normalizeRmsDb`)
- `segments.zip` (verified raw utterance WAVs from the chosen runs)
- `manifest.json` (merged takes with `source_run` provenance and restored warnings)
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import zipfile
from pathlib import Path

CLI_DIR = Path(__file__).resolve().parent
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from yomibuta_cli.asr_qa import qa_take_rank_key
from yomibuta_cli.audio import assemble_wavs, pack_segments_zip, wav_info
from yomibuta_cli.core import CONTRACT, atomic_json, load_json
from yomibuta_cli.plan import PlanError, build_plan


def _collect_run_candidates(
    run_dirs: list[Path],
) -> dict[str, list[tuple[int, Path, Path, dict]]]:
    """Scan each run directory's `manifest.json` and `segments.zip` for verified take candidates."""
    by_sid: dict[str, list[tuple[int, Path, Path, dict]]] = {}
    for run_idx, raw_dir in enumerate(run_dirs):
        rdir = raw_dir.resolve()
        mf_path = rdir / "manifest.json"
        zip_path = rdir / "segments.zip"
        if not mf_path.is_file():
            raise FileNotFoundError(f"manifest.json が見つかりません: {mf_path}")
        if not zip_path.is_file():
            raise FileNotFoundError(f"segments.zip が見つかりません: {zip_path}")
        mf = load_json(mf_path)
        if not isinstance(mf, dict) or mf.get("contract") != CONTRACT:
            raise ValueError(f"契約バージョンが一致しません: {mf_path}")
        takes = mf.get("takes")
        if not isinstance(takes, list):
            raise ValueError(f"manifest.json に takes 配列がありません: {mf_path}")
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
        for rec in takes:
            if not isinstance(rec, dict):
                continue
            sid = rec.get("segment_id")
            fname = rec.get("filename")
            if not isinstance(sid, str) or not isinstance(fname, str):
                continue
            member = f"audio/{fname}"
            if member not in names:
                raise FileNotFoundError(f"segments.zip 内に音声ファイルが見つかりません: {zip_path} ({member})")
            by_sid.setdefault(sid, []).append((run_idx, rdir, zip_path, rec))
    return by_sid


def _candidate_rank(run_idx: int, rec: dict, policy: str) -> tuple:
    if policy == "latest":
        return (-run_idx,)
    qa_rec = rec.get("qa") if isinstance(rec.get("qa"), dict) else None
    meta = {"seconds": float(rec.get("seconds") or 0.0)}
    hit_max = bool(rec.get("max_seconds_truncated", False))
    min_exp = float(rec.get("min_expected_sec") or 0.0)
    base_rank = qa_take_rank_key(meta, hit_max=hit_max, min_expected_sec=min_exp, qa_result=qa_rec)
    # Break quality ties in favor of the later run directory (e.g. retry03 over ch01)
    return (*base_rank[:4], -run_idx, base_rank[4])


def _restore_warnings(rec: dict, warnings_out: list[dict]) -> None:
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


def merge_runs(
    *,
    scenario_path: Path,
    settings_path: Path,
    run_dirs: list[Path],
    out_dir: Path | None,
    policy: str = "best",
    allow_missing: bool = False,
    overwrite: bool = False,
    dry_run: bool = False,
) -> dict:
    scenario = load_json(scenario_path)
    settings = load_json(settings_path)
    plan = build_plan(
        scenario,
        settings,
        base_dir=settings_path.resolve().parent,
        scenario_base_dir=scenario_path.resolve().parent,
    )
    sample_rate = int(plan["settings"]["sampleRate"])
    norm_rms_db = plan["settings"].get("normalizeRmsDb")

    candidates = _collect_run_candidates(run_dirs)
    selected: list[tuple[dict, int, Path, Path, dict]] = []
    missing_ids: list[str] = []

    for row in plan["requests"]:
        sid = row["segment_id"]
        cands = candidates.get(sid) or []
        if not cands:
            missing_ids.append(sid)
            continue
        best = min(cands, key=lambda item: _candidate_rank(item[0], item[3], policy))
        selected.append((row, *best))

    if missing_ids and not allow_missing:
        raise RuntimeError(
            f"指定された --runs に不足している発話IDがあります ({len(missing_ids)}件): {missing_ids}"
        )
    if not selected:
        raise RuntimeError("マージ対象の発話が1件も見つかりませんでした")

    selection_summary = [
        {
            "segment_id": row["segment_id"],
            "source_run": rdir.name,
            "filename": rec["filename"],
            "pause_after_ms": int(row["pause_after_ms"]),
            "qa_passed": rec.get("qa", {}).get("passed") if isinstance(rec.get("qa"), dict) else None,
            "reading_cer": rec.get("qa", {}).get("reading_cer") if isinstance(rec.get("qa"), dict) else None,
        }
        for row, _, rdir, _, rec in selected
    ]

    if dry_run:
        return {
            "dry_run": True,
            "policy": policy,
            "total_expected": len(plan["requests"]),
            "merged_count": len(selected),
            "missing_ids": missing_ids,
            "selections": selection_summary,
        }

    if out_dir is None:
        raise ValueError("--out 出力フォルダーを指定してください")
    out_resolved = out_dir.resolve()
    if out_resolved.exists():
        if not out_resolved.is_dir():
            raise FileExistsError(f"出力先パスに通常のファイルが存在します: {out_resolved}")
        if any(out_resolved.iterdir()) and not overwrite:
            raise FileExistsError(
                f"出力先フォルダーは既に存在し空ではありません（--overwrite で上書き可）: {out_resolved}"
            )
    out_resolved.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="yomibuta_merge_") as td:
        tmp_audio = Path(td)
        takes_for_build: list[dict] = []
        manifest_takes: list[dict] = []
        warnings_out: list[dict] = []
        zip_cache: dict[Path, zipfile.ZipFile] = {}
        try:
            for row, _, rdir, zip_path, rec in selected:
                sid = row["segment_id"]
                fname = rec["filename"]
                zf = zip_cache.get(zip_path)
                if zf is None:
                    zf = zipfile.ZipFile(zip_path, "r")
                    zip_cache[zip_path] = zf
                dst_wav = tmp_audio / f"{sid}_{fname}"
                dst_wav.write_bytes(zf.read(f"audio/{fname}"))
                actual = wav_info(dst_wav)
                if (
                    actual["sample_rate"] != sample_rate
                    or actual["channels"] != 1
                    or actual["sampwidth"] != 2
                ):
                    raise RuntimeError(f"{sid} ({rdir.name}): 予期しないWAV形式 {actual}")
                expected_sha = rec.get("sha256")
                if expected_sha and actual["sha256"] != expected_sha:
                    raise RuntimeError(
                        f"{sid} ({rdir.name}): segments.zip 内WAVのSHA256が manifest.json と一致しません"
                    )
                merged_rec = {
                    **rec,
                    "pause_after_ms": int(row["pause_after_ms"]),
                    "source_run": str(rdir),
                    "source_run_name": rdir.name,
                }
                _restore_warnings(merged_rec, warnings_out)
                manifest_takes.append(merged_rec)
                takes_for_build.append({**merged_rec, "path": str(dst_wav)})
        finally:
            for zf in zip_cache.values():
                zf.close()

        result_wav = out_resolved / "result.wav"
        segments_zip = out_resolved / "segments.zip"
        combined_meta = assemble_wavs(
            takes_for_build,
            result_wav,
            expected_sample_rate=sample_rate,
            normalize_rms_db=norm_rms_db,
        )
        zip_meta = pack_segments_zip(takes_for_build, segments_zip)

    merged_plan = {
        **plan,
        "requests": [row for row, _, _, _, _ in selected],
    }
    atomic_json(out_resolved / "plan.json", merged_plan)

    manifest = {
        "contract": CONTRACT,
        "job_id": out_resolved.name,
        "plan_signature": plan["plan_signature"],
        "status": "complete",
        "merge": {
            "policy": policy,
            "runs": [str(r.resolve()) for r in run_dirs],
            "missing_ids": missing_ids,
        },
        "takes": manifest_takes,
        "warnings": warnings_out,
        "errors": [],
        "combined": {"file": "result.wav", **combined_meta},
        "segments_zip": zip_meta,
    }
    atomic_json(out_resolved / "manifest.json", manifest)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Merge multiple Yomibuta run directories (chapters / partial retakes) into one master output."
    )
    parser.add_argument("--scenario", type=Path, required=True, help="Master scenario.json")
    parser.add_argument("--settings", type=Path, required=True, help="Master settings.json")
    parser.add_argument("--runs", type=Path, nargs="+", required=True, help="Input run directories in order")
    parser.add_argument("--out", type=Path, help="Output directory for merged result.wav / segments.zip / manifest.json")
    parser.add_argument(
        "--policy",
        choices=("best", "latest"),
        default="best",
        help="Take selection policy when the same segment_id exists in multiple runs (default: best)",
    )
    parser.add_argument("--allow-missing", action="store_true", help="Allow missing segment IDs instead of failing")
    parser.add_argument("--overwrite", action="store_true", help="Allow writing into a non-empty --out directory")
    parser.add_argument("--dry-run", action="store_true", help="Print merge plan without writing files")
    args = parser.parse_args(argv)

    try:
        res = merge_runs(
            scenario_path=args.scenario,
            settings_path=args.settings,
            run_dirs=args.runs,
            out_dir=args.out,
            policy=args.policy,
            allow_missing=args.allow_missing,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
        )
    except PlanError as exc:
        print(f"PLAN_ERROR:\n{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f"INPUT_ERROR: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    for w in res.get("warnings", []):
        print(f"[WARNING] {w.get('code')} ({w.get('segment_id')}): {w}", file=sys.stderr)
    print(f"MERGE_READY {args.out.resolve() / 'result.wav'} ({len(res['takes'])} takes)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
