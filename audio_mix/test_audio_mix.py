#!/usr/bin/env python3
"""CPU-only unit tests for Yomibuta audio_mix (true peak, bounded TTS gain, trim/ID/category errors, fades & loops)."""
from __future__ import annotations

from array import array
import io
import json
import math
import struct
import sys
import tempfile
import unittest
from unittest import mock
import wave
import zipfile
from pathlib import Path

MIX_DIR = Path(__file__).resolve().parent
if str(MIX_DIR) not in sys.path:
    sys.path.insert(0, str(MIX_DIR))

import yomibuta_mix as ym


def _write_pcm16_wav(path: Path, samples_l: list[int], samples_r: list[int] | None = None, sr: int = 44100) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        if samples_r is None:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(struct.pack(f"<{len(samples_l)}h", *samples_l))
        else:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            interleaved = [v for pair in zip(samples_l, samples_r) for v in pair]
            wf.writeframes(struct.pack(f"<{len(interleaved)}h", *interleaved))


class TestAudioMix(unittest.TestCase):
    def test_measure_levels_detects_single_sample_impulse_at_any_offset(self):
        # Stride-3 subsampling previously missed impulses at index 1 or 2 completely.
        for impulse_idx in (1, 2, 5, 17):
            left = array("f", [0.0]) * 4410
            right = array("f", [0.0]) * 4410
            left[impulse_idx] = 0.5  # -6.02 dBFS
            stats = ym.measure_levels(left, right, 44100)
            self.assertAlmostEqual(stats["peak_db"], -6.02, delta=0.05)

    def test_tts_gain_is_power_weighted_and_capped(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Utterance 1: normal speech (~ -18 dBFS), Utterance 2: near-silent whisper (-75 dBFS)
            u1 = tmp / "u1.wav"
            u2 = tmp / "u2.wav"
            _write_pcm16_wav(u1, [4120, -4120] * 4410)  # ~ -18.0 dBFS
            _write_pcm16_wav(u2, [2, -2] * 4410)        # ~ -84 dBFS
            plan = tmp / "mix_plan.json"
            plan.write_text(
                json.dumps(
                    {
                        "target_tts_rms_db": -18.0,
                        "sample_rate": 44100,
                        "utterances": [
                            {"id": "t0010", "file": str(u1), "pause_after_ms": 100},
                            {"id": "t0020", "file": str(u2), "pause_after_ms": 100},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = ym.run_mix(plan, None, dry_run=True)
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            # Must NOT jump to +33 dB! Should stay ~0 dB because u1 is already -18 dBFS.
            self.assertLessEqual(abs(rep["applied_tts_gain_db"]), 1.0)

            # Even when ALL utterances are very quiet (-42 dBFS), boost is capped at +12.0 dB
            u_quiet = tmp / "quiet.wav"
            _write_pcm16_wav(u_quiet, [260, -260] * 4410)
            plan_q = tmp / "mix_quiet.json"
            plan_q.write_text(
                json.dumps(
                    {
                        "target_tts_rms_db": -18.0,
                        "sample_rate": 44100,
                        "utterances": [{"id": "t0010", "file": str(u_quiet), "pause_after_ms": 0}],
                    }
                ),
                encoding="utf-8",
            )
            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                ym.run_mix(plan_q, None, dry_run=True)
            rep2 = json.loads(buf2.getvalue())
            self.assertEqual(rep2["applied_tts_gain_db"], ym.MAX_TTS_GAIN_DB)
            self.assertTrue(rep2["tts_gain_capped"])

    def test_inverted_or_empty_trim_duplicate_id_unknown_category_and_bad_zip_raise_value_error(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            u1 = tmp / "u1.wav"
            se = tmp / "se.wav"
            _write_pcm16_wav(u1, [3000, -3000] * 4410)
            _write_pcm16_wav(se, [3000, -3000] * 4410)  # 200ms

            # 1. Duplicate utterance ID
            p_dup = tmp / "dup.json"
            p_dup.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {"id": "t0010", "file": str(u1)},
                            {"id": "t0010", "file": str(u1)},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "重複"):
                ym.run_mix(p_dup, None, dry_run=True)

            # 2. Inverted trim (start >= end)
            p_trim = tmp / "trim.json"
            p_trim.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {
                                "id": "t0010",
                                "file": str(u1),
                                "insert_after": [{"wav": str(se), "trim_start_ms": 150, "trim_end_ms": 100}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "trim_start_ms"):
                ym.run_mix(p_trim, None, dry_run=True)

            # 3. Trim beyond clip duration (empty slice)
            p_empty = tmp / "empty_trim.json"
            p_empty.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {
                                "id": "t0010",
                                "file": str(u1),
                                "insert_after": [{"wav": str(se), "trim_start_ms": 5000}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "トリム後の音声が空"):
                ym.run_mix(p_empty, None, dry_run=True)

            # 4. Unknown category raises ValueError with cue context (not KeyError)
            p_cat = tmp / "cat.json"
            p_cat.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {
                                "id": "t0010",
                                "file": str(u1),
                                "insert_after": [{"wav": str(se), "category": "explosion_unknown"}],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "t0010.*未対応のカテゴリ"):
                ym.run_mix(p_cat, None, dry_run=True)

            # 5. Corrupt segments.zip raises ValueError (not unhandled BadZipFile)
            bad_zip = tmp / "corrupt.zip"
            bad_zip.write_bytes(b"NOT_A_ZIP_FILE")
            p_zip = tmp / "badzip.json"
            p_zip.write_text(
                json.dumps(
                    {
                        "segments_zip": "corrupt.zip",
                        "utterances": [{"id": "t0010", "file": "audio/t0010.wav"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "破損"):
                ym.run_mix(p_zip, None, dry_run=True)

    def test_short_non_loop_overlay_fades_out_cleanly_and_loop_crossfades_without_step(self):
        # Verify loop crossfade on constant DC produces zero step/dip
        dc = array("f", [0.5]) * 4410
        loop_l, _ = ym.render_looped_stereo(dc, array("f", dc), 12000, 44100, crossfade_ms=15)
        self.assertEqual(len(loop_l), 12000)
        for v in loop_l:
            self.assertAlmostEqual(v, 0.5, places=5)

        # Verify non-loop short overlay fades out at the end of the clip (before trailing silence)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Silent 1.0s utterance so output contains only the short 0.2s non-loop overlay
            u_silent = tmp / "silent_utt.wav"
            _write_pcm16_wav(u_silent, [0] * 44100)
            ov_short = tmp / "short_ov.wav"
            _write_pcm16_wav(ov_short, [16000] * 8820)  # 200ms constant signal

            plan = tmp / "plan.json"
            plan.write_text(
                json.dumps(
                    {
                        "sample_rate": 44100,
                        "tts_gain_db": 0.0,
                        "utterances": [{"id": "t0010", "file": str(u_silent), "pause_after_ms": 0}],
                        "overlays": [
                            {
                                "wav": str(ov_short),
                                "category": "ambience",
                                "hpf_hz": 0.0,
                                "duck_db": 0.0,
                                "loop": False,
                                "fade_in_ms": 0,
                                "fade_out_ms": 50,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_wav = tmp / "mixed.wav"
            with mock.patch("sys.stdout", io.StringIO()):
                rc = ym.run_mix(plan, out_wav, dry_run=False)
            self.assertEqual(rc, 0)
            _, _, out_l, _, _ = ym.read_wav_file(out_wav)
            # Sample at 50ms (well before fade-out) should be non-zero, while sample 8819 (end of 200ms clip) must be near 0!
            self.assertGreater(abs(out_l[2205]), 0.005)
            self.assertLess(abs(out_l[8819]), 0.001)

    def test_init_plan_and_stereo_linked_limiter_preserve_balance(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_dir = tmp / "run01"
            run_dir.mkdir()
            u_wav = tmp / "t0010_abcdef123456.wav"
            _write_pcm16_wav(u_wav, [4000, -4000] * 2205)
            with zipfile.ZipFile(run_dir / "segments.zip", "w") as zf:
                zf.write(u_wav, "audio/t0010_abcdef123456.wav")
            (run_dir / "plan.json").write_text(
                json.dumps(
                    {
                        "settings": {"sampleRate": 44100},
                        "requests": [{"segment_id": "t0010", "pause_after_ms": 300}],
                    }
                ),
                encoding="utf-8",
            )
            mix_plan = tmp / "mix_plan.json"
            with mock.patch("sys.stdout", io.StringIO()):
                ym.init_plan(mix_plan, run_dir)
            doc = json.loads(mix_plan.read_text(encoding="utf-8"))
            self.assertEqual(doc["sample_rate"], 44100)
            self.assertEqual(doc["utterances"][0]["file"], "audio/t0010_abcdef123456.wav")

            # Check stereo-linked limiter preserves L/R ratio (2:1) when limiting loud transients
            lim_wav = tmp / "limited.wav"
            loud_l = array("f", [1.6]) * 100
            loud_r = array("f", [0.8]) * 100
            info = ym.write_stereo_wav16(lim_wav, loud_l, loud_r, 44100, ceiling_db=-1.0)
            self.assertGreater(info["limited_samples"], 0)
            _, _, rd_l, rd_r, _ = ym.read_wav_file(lim_wav)
            self.assertAlmostEqual(rd_l[10] / rd_r[10], 2.0, delta=0.01)

    def test_malformed_wav_bits_zero_strict_init_plan_and_antialias_phase_seam(self):
        # 1. bits=0 malformed WAV header must raise ValueError, never ZeroDivisionError
        bad_fmt = struct.pack("<HHIIHH", 1, 1, 44100, 0, 0, 0)
        bad_wav = b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + struct.pack("<I", 16) + bad_fmt + b"data" + struct.pack("<I", 4) + b"\x00\x00\x00\x00"
        with self.assertRaises(ValueError):
            ym.read_wav_bytes(bad_wav, "bits0.wav")

        # 2. Strict init_plan matching must not confuse `t001_part2_<hex>.wav` with `t001`
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_dir = tmp / "run_part"
            run_dir.mkdir()
            u_wav = tmp / "dummy.wav"
            _write_pcm16_wav(u_wav, [2000, -2000] * 1000)
            with zipfile.ZipFile(run_dir / "segments.zip", "w") as zf:
                zf.write(u_wav, "audio/t001_part2_abcdef123456.wav")
                zf.write(u_wav, "audio/t001_111111222222.wav")
            (run_dir / "plan.json").write_text(
                json.dumps(
                    {
                        "settings": {"sampleRate": 44100},
                        "requests": [{"segment_id": "t001", "pause_after_ms": 280}],
                    }
                ),
                encoding="utf-8",
            )
            out_plan = tmp / "mp.json"
            with mock.patch("sys.stdout", io.StringIO()):
                ym.init_plan(out_plan, run_dir)
            doc = json.loads(out_plan.read_text(encoding="utf-8"))
            self.assertEqual(doc["utterances"][0]["file"], "audio/t001_111111222222.wav")

        # 3. Downsampling 48kHz -> 44.1kHz attenuates near-Nyquist 23kHz tone
        hi_tone = array("f", [math.sin(2.0 * math.pi * 23000 * i / 48000) for i in range(4800)])
        down = ym.resample_channel(hi_tone, 48000, 44100)
        self.assertLess(max(abs(x) for x in down[100:]), 0.85)

        # 4. Out-of-phase sinusoidal loop seam eliminates hard step jump at seam
        # Construct clip ending at +0.8 and starting at -0.8 (worst-case 1.6 step without crossfade)
        n_clip = 4410
        clip = array("f", [-0.8 * math.cos(math.pi * i / (n_clip - 1)) for i in range(n_clip)])
        loop_l, _ = ym.render_looped_stereo(clip, array("f", clip), 10000, 44100, crossfade_ms=15)
        max_step = max(abs(loop_l[i] - loop_l[i - 1]) for i in range(1, len(loop_l)))
        self.assertLess(max_step, 0.02)

    def test_strict_types_truncated_wav_extensible_guid_and_local_override(self):
        # 1. Truncated WAV data chunk rejected
        fmt_chunk = struct.pack("<HHIIHH", 1, 1, 44100, 88200, 2, 16)
        trunc_wav = b"RIFF" + struct.pack("<I", 100) + b"WAVEfmt " + struct.pack("<I", 16) + fmt_chunk + b"data" + struct.pack("<I", 64) + b"\x00\x00" * 4
        with self.assertRaisesRegex(ValueError, "切断"):
            ym.read_wav_bytes(trunc_wav, "trunc.wav")

        # 2. Invalid WAVE_FORMAT_EXTENSIBLE GUID tail rejected
        ext_body = struct.pack("<HHIIHHHHI", 0xFFFE, 1, 44100, 88200, 2, 16, 22, 16, 4) + struct.pack("<I", 1) + b"\x99" * 12
        ext_wav = b"RIFF" + struct.pack("<I", 12 + len(ext_body) + 8) + b"WAVEfmt " + struct.pack("<I", len(ext_body)) + ext_body + b"data" + struct.pack("<I", 0)
        with self.assertRaisesRegex(ValueError, "GUID"):
            ym.read_wav_bytes(ext_wav, "bad_guid.wav")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            u1 = tmp / "u1.wav"
            _write_pcm16_wav(u1, [4000, -4000] * 2205)

            # 3. sample_rate=0, bools, NaN, and positive duck_db rejected with ValueError
            for bad_doc in (
                {"sample_rate": 0, "utterances": [{"id": "t1", "file": str(u1)}]},
                {"sample_rate": True, "utterances": [{"id": "t1", "file": str(u1)}]},
                {"utterances": [{"id": "t1", "file": str(u1), "pause_after_ms": True}]},
                {"utterances": [{"id": "t1", "file": str(u1)}], "overlays": [{"wav": str(u1), "loop": "false"}]},
                {"utterances": [{"id": "t1", "file": str(u1)}], "overlays": [{"wav": str(u1), "duck_db": 4.0}]},
            ):
                p = tmp / "bad.json"
                p.write_text(json.dumps(bad_doc), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ym.run_mix(p, None, dry_run=True)

            p_nan = tmp / "nan.json"
            p_nan.write_text(f'{{"tts_gain_db": NaN, "utterances": [{{"id": "t1", "file": {json.dumps(str(u1))}}}]}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                ym.run_mix(p_nan, None, dry_run=True)

            # 4. Local retake WAV overrides segments_zip cleanly
            with zipfile.ZipFile(tmp / "segments.zip", "w") as zf:
                zf.write(u1, "audio/t1_orig.wav")
            retake_dir = tmp / "retake"
            retake_dir.mkdir()
            _write_pcm16_wav(retake_dir / "t2_fixed.wav", [4000, -4000] * 2205)
            p_override = tmp / "override.json"
            p_override.write_text(
                json.dumps(
                    {
                        "segments_zip": "segments.zip",
                        "utterances": [
                            {"id": "t1", "file": "audio/t1_orig.wav"},
                            {"id": "t2", "file": "retake/t2_fixed.wav"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(ym.run_mix(p_override, None, dry_run=True), 0)

    def _make_sine_wav_bytes(self, sr: int, ch: int, duration_s: float, freq: float, amp: float) -> bytes:
        n = int(sr * duration_s)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(ch)
            w.setsampwidth(2)
            w.setframerate(sr)
            frames = bytearray()
            for i in range(n):
                val = int(round(math.sin(2.0 * math.pi * freq * i / sr) * amp * 32767.0))
                val = max(-32768, min(32767, val))
                for _ in range(ch):
                    frames += struct.pack("<h", val)
            w.writeframes(bytes(frames))
        return buf.getvalue()

    def test_binaural_spatial_creates_ild_itd_and_movement(self):
        sr = 44100
        raw = self._make_sine_wav_bytes(sr, 1, 0.2, 1000.0, 0.5)
        _, _, l_in, r_in, _ = ym.read_wav_bytes(raw, "tone.wav")

        l_rc, r_rc = ym.apply_binaural_spatial(l_in, r_in, sr, "right_close")
        rms_l = math.sqrt(sum(v * v for v in l_rc) / len(l_rc))
        rms_r = math.sqrt(sum(v * v for v in r_rc) / len(r_rc))
        self.assertGreater(ym.lin_to_db(rms_r) - ym.lin_to_db(rms_l), 8.0)

        l_mv, r_mv = ym.apply_binaural_spatial(l_in, r_in, sr, "move_left_to_right")
        q = len(l_mv) // 4
        self.assertGreater(sum(v * v for v in l_mv[:q]), sum(v * v for v in r_mv[:q]))
        self.assertGreater(sum(v * v for v in r_mv[-q:]), sum(v * v for v in l_mv[-q:]))

    def test_head_shadow_has_monotonic_rolloff_without_comb_notch(self):
        sr = 44100
        far_rms_by_freq: list[float] = []
        for freq in (400.0, 1500.0, 3200.0, 7000.0):
            raw = self._make_sine_wav_bytes(sr, 1, 0.15, freq, 0.5)
            _, _, l_in, r_in, _ = ym.read_wav_bytes(raw, f"{freq}.wav")
            _, r_far = ym.apply_binaural_spatial(
                l_in, r_in, sr, {"pan_start": -0.60, "pan_end": -0.60, "proximity": 0.0}
            )
            steady = r_far[200:]
            far_rms_by_freq.append(math.sqrt(sum(v * v for v in steady) / len(steady)))
        self.assertGreater(far_rms_by_freq[0], far_rms_by_freq[1])
        self.assertGreater(far_rms_by_freq[1], far_rms_by_freq[2])
        self.assertGreater(far_rms_by_freq[2], far_rms_by_freq[3])

    def test_equal_power_movement_has_no_center_loudness_bulge(self):
        sr = 44100
        raw = self._make_sine_wav_bytes(sr, 1, 0.4, 440.0, 0.5)
        _, _, l_in, r_in, _ = ym.read_wav_bytes(raw, "move440.wav")
        l_mv, r_mv = ym.apply_binaural_spatial(
            l_in, r_in, sr, {"pan_start": 0.85, "pan_end": -0.85, "proximity": 0.0}
        )
        n = len(l_mv)
        edge_slice = range(64, int(n * 0.15))
        center_slice = range(int(n * 0.45), int(n * 0.55))
        edge_power = sum(0.5 * (l_mv[i] ** 2 + r_mv[i] ** 2) for i in edge_slice) / len(edge_slice)
        center_power = sum(0.5 * (l_mv[i] ** 2 + r_mv[i] ** 2) for i in center_slice) / len(center_slice)
        self.assertLess(abs(10.0 * math.log10(center_power / edge_power)), 0.4)

    def test_true_stereo_input_preserves_phase_without_mono_collapse(self):
        sr = 44100
        n = int(sr * 0.1)
        l_in = array("f", (0.5 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(n)))
        r_in = array("f", (-v for v in l_in))
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            out_l, out_r = ym.apply_binaural_spatial(l_in, r_in, sr, "right_close")
        self.assertIn("WARNING", err_buf.getvalue())
        self.assertGreater(math.sqrt(sum(v * v for v in out_r) / n), 0.25)
        self.assertGreater(math.sqrt(sum(v * v for v in out_l) / n), 0.10)

    def test_strict_spatial_validation_idempotency_and_dry_run_reporting(self):
        with self.assertRaises(ValueError):
            ym.parse_spatial_spec("unknown_preset")
        with self.assertRaises(ValueError):
            ym.parse_spatial_spec({"pan_start": 0.5, "typo_key": 1.0})
        with self.assertRaises(ValueError):
            ym.parse_spatial_spec({"pan_start": True})

        cfg = ym.parse_spatial_spec({"pan_start": 0.75})
        self.assertEqual(cfg["pan_start"], 0.75)
        self.assertEqual(cfg["pan_end"], 0.75)

        for preset_name in ym.SPATIAL_PRESETS:
            once = ym.parse_spatial_spec(preset_name)
            self.assertEqual(once, ym.parse_spatial_spec(once))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wav_path = root / "u1.wav"
            se_path = root / "se1.wav"
            wav_path.write_bytes(self._make_sine_wav_bytes(44100, 1, 0.2, 440.0, 0.4))
            se_path.write_bytes(self._make_sine_wav_bytes(44100, 1, 0.15, 800.0, 0.3))
            bad_plan = root / "bad_plan.json"
            bad_plan.write_text(
                json.dumps({"utterances": [{"id": "t0010", "file": str(wav_path), "position": {"bad_key": 1}}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                ym.run_mix(bad_plan, None, dry_run=True)

            good_plan = root / "good_plan.json"
            good_plan.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {
                                "id": "t0010",
                                "file": str(wav_path),
                                "position": "right_close",
                                "insert_after": [{"wav": str(se_path), "category": "foley", "position": "left_mid"}],
                            },
                            {
                                "id": "t0020",
                                "file": str(wav_path),
                                "position": {"preset": "left_close", "pan_start": -0.80},
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            dry_buf = io.StringIO()
            with mock.patch("sys.stdout", dry_buf):
                self.assertEqual(ym.run_mix(good_plan, None, dry_run=True), 0)
            rep = json.loads(dry_buf.getvalue())
            self.assertEqual(
                rep["utterance_positions"],
                {"t0010": "right_close", "t0020": {"preset": "left_close", "pan_start": -0.80}},
            )
            out_wav = root / "spatial_mixed.wav"
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(ym.run_mix(good_plan, out_wav, dry_run=False), 0)
            self.assertTrue(out_wav.is_file())

    def test_close_preset_pinna_presence_micro_motion_and_twin_simultaneous_whispers(self):
        sr = 44100
        # 1. Near-ear 3.2 kHz frontal pinna presence boost & micro-motion
        _, _, l1, r1, _ = ym.read_wav_bytes(self._make_sine_wav_bytes(sr, 1, 0.2, 1000.0, 0.4), "1k.wav")
        _, _, l3, r3, _ = ym.read_wav_bytes(self._make_sine_wav_bytes(sr, 1, 0.2, 3200.0, 0.4), "3k2.wav")
        _, out_r1 = ym.apply_binaural_spatial(l1, r1, sr, "right_close")
        _, out_r3 = ym.apply_binaural_spatial(l3, r3, sr, "right_close")
        rms_1k = math.sqrt(sum(v * v for v in out_r1[400:]) / (len(out_r1) - 400))
        rms_3k2 = math.sqrt(sum(v * v for v in out_r3[400:]) / (len(out_r3) - 400))
        self.assertGreater(ym.lin_to_db(rms_3k2) - ym.lin_to_db(rms_1k), 1.5)

        _, _, ll, rl, _ = ym.read_wav_bytes(self._make_sine_wav_bytes(sr, 1, 1.2, 600.0, 0.4), "long.wav")
        ml, mr = ym.apply_binaural_spatial(ll, rl, sr, "right_close")
        sl, sr_fixed = ym.apply_binaural_spatial(ll, rl, sr, {"preset": "right_close", "micro_motion": 0.0})

        def ild_db_in(l_ch: array, r_ch: array, slc: slice) -> float:
            rl_v = math.sqrt(sum(v * v for v in l_ch[slc]) / (slc.stop - slc.start))
            rr_v = math.sqrt(sum(v * v for v in r_ch[slc]) / (slc.stop - slc.start))
            return ym.lin_to_db(rr_v) - ym.lin_to_db(rl_v)

        w_start = slice(int(sr * 0.05), int(sr * 0.20))
        w_peak = slice(int(sr * 0.82), int(sr * 0.97))
        self.assertGreater(abs(ild_db_in(ml, mr, w_peak) - ild_db_in(ml, mr, w_start)), 0.30)
        self.assertLess(abs(ild_db_in(sl, sr_fixed, w_peak) - ild_db_in(sl, sr_fixed, w_start)), 0.01)

        # 2. Simultaneous twin whispers with sync_with_id, frontier preservation & auto headroom
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "left.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 0.8, 400.0, 0.5))
            (root / "right.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 0.3, 900.0, 0.5))
            (root / "next.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 0.2, 600.0, 0.5))
            plan_path = root / "twin_plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "sample_rate": sr,
                        "target_tts_rms_db": -18.0,
                        "simultaneous_tts_atten_db": -2.0,
                        "utterances": [
                            {"id": "u_left", "file": "left.wav", "position": "left_close", "pause_after_ms": 200},
                            {
                                "id": "u_right",
                                "file": "right.wav",
                                "position": "right_close",
                                "sync_with_id": "u_left",
                                "start_offset_ms": 100,
                                "pause_after_ms": 200,
                            },
                            {"id": "u_next", "file": "next.wav", "position": "center", "pause_after_ms": 0},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            dry_buf = io.StringIO()
            with mock.patch("sys.stdout", dry_buf):
                self.assertEqual(ym.run_mix(plan_path, None, dry_run=True), 0)
            dry_rep = json.loads(dry_buf.getvalue())
            self.assertAlmostEqual(dry_rep["total_duration_seconds"], 1.2, delta=0.01)
            self.assertEqual(len(dry_rep["utterance_overlaps"]), 1)
            self.assertEqual(dry_rep["utterance_overlaps"][0]["id"], "u_right")

            out_wav = root / "twin_out.wav"
            with mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(ym.run_mix(plan_path, out_wav, dry_run=False), 0)
            _, _, out_l, out_r, _ = ym.read_wav_file(out_wav)
            ov_slice = slice(int(sr * 0.15), int(sr * 0.35))
            solo_slice = slice(int(sr * 0.55), int(sr * 0.75))
            self.assertGreater(math.sqrt(sum(v * v for v in out_l[ov_slice]) / (ov_slice.stop - ov_slice.start)), 0.08)
            self.assertGreater(math.sqrt(sum(v * v for v in out_r[ov_slice]) / (ov_slice.stop - ov_slice.start)), 0.08)
            rms_solo_l = math.sqrt(sum(v * v for v in out_l[solo_slice]) / (solo_slice.stop - solo_slice.start))
            rms_solo_r = math.sqrt(sum(v * v for v in out_r[solo_slice]) / (solo_slice.stop - solo_slice.start))
            self.assertGreater(rms_solo_l, rms_solo_r * 2.2)

            bad_sync = root / "bad_sync.json"
            bad_sync.write_text(
                json.dumps(
                    {
                        "utterances": [
                            {"id": "u1", "file": "left.wav", "sync_with_id": "u2"},
                            {"id": "u2", "file": "right.wav"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                ym.run_mix(bad_sync, None, dry_run=True)

    def test_negative_pause_frontier_and_strict_schema_keys(self):
        sr = 44100
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "u0_long.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 1.0, 440.0, 0.4))
            (root / "u1_short.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 0.2, 660.0, 0.4))
            (root / "u2_after.wav").write_bytes(self._make_sine_wav_bytes(sr, 1, 0.2, 880.0, 0.4))

            # u0: 0.0..1.0s, pause_after_ms=-700 -> u1: 0.3..0.5s, pause_after_ms=100
            # u2 must start at max(frontier=1.0s, 0.5+0.1=0.6s) = 1.0s -> total 1.2s, no collision with u0!
            neg_plan = root / "neg_frontier.json"
            neg_plan.write_text(
                json.dumps(
                    {
                        "sample_rate": sr,
                        "utterances": [
                            {"id": "u0", "file": "u0_long.wav", "pause_after_ms": -700},
                            {"id": "u1", "file": "u1_short.wav", "pause_after_ms": 100},
                            {"id": "u2", "file": "u2_after.wav", "pause_after_ms": 0},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            dry_buf = io.StringIO()
            with mock.patch("sys.stdout", dry_buf):
                self.assertEqual(ym.run_mix(neg_plan, None, dry_run=True), 0)
            rep = json.loads(dry_buf.getvalue())
            self.assertAlmostEqual(rep["total_duration_seconds"], 1.2, delta=0.01)
            self.assertEqual(len(rep["utterance_overlaps"]), 1)
            self.assertEqual(rep["utterance_overlaps"][0]["id"], "u1")

            # Strict schema key checks: typos in root, utterances, insert_after, overlays, and position+spatial conflict
            bad_cases = [
                {"typo_root": 1, "utterances": [{"id": "u0", "file": "u0_long.wav"}]},
                {"utterances": [{"id": "u0", "file": "u0_long.wav", "sync_id": "x"}]},
                {"utterances": [{"id": "u0", "file": "u0_long.wav", "position": "left", "spatial": "right"}]},
                {"utterances": [{"id": "u0", "file": "u0_long.wav", "insert_after": [{"wav": "u1_short.wav", "bad_k": 1}]}]},
                {"utterances": [{"id": "u0", "file": "u0_long.wav"}], "overlays": [{"wav": "u1_short.wav", "bad_ov": 1}]},
            ]
            for idx, bad_doc in enumerate(bad_cases):
                bad_p = root / f"bad_{idx}.json"
                bad_p.write_text(json.dumps(bad_doc), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ym.run_mix(bad_p, None, dry_run=True)


if __name__ == "__main__":
    unittest.main()
