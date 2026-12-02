#!/usr/bin/env python3
"""Comprehensive CPU-only unit tests for Yomibuta Drama-3 CLI, ruby, worker recovery, voice_kit, and Inspector."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import wave
from pathlib import Path

CLI_DIR = Path(__file__).resolve().parent
REPO_ROOT = CLI_DIR.parent
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

import yomibuta_generate
import yomibuta_merge
from yomibuta_cli import asr_qa
from yomibuta_cli.audio import assemble_wavs, pack_segments_zip, wav_info
from yomibuta_cli.core import CONTRACT, atomic_json, file_hash, load_json
from yomibuta_cli.plan import PlanError, build_plan
from yomibuta_cli import remote_worker
from yomibuta_cli.ruby import apply_added_ruby, expand_inline_ruby


def _make_wav(path: Path, frames: int = 4410, sr: int = 44100, channels: int = 1, sampwidth: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sr)
        sample = b"\x10\x00" if sampwidth == 2 else b"\x80"
        wf.writeframes(sample * frames * channels)


class TestYomibutaPlanAndValidation(unittest.TestCase):
    def _base_settings(self, **overrides):
        s = {
            "title": "テスト朗読",
            "ttsEngine": "drama3",
            "ttsModel": "Aratako/Drama-3-Japanese",
            "backend": "speech_cpp_gguf",
            "quant": "IQ3_XXS",
            "sampleRate": 44100,
            "reading": "shared",
            "voiceMode": "design",
            "baseCaption": "落ち着いた大人の女性。",
            "seed": 42,
            "pause": 0.28,
        }
        s.update(overrides)
        return s

    def test_schema_v2_basic_and_scene_caption_in_design_mode(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0010",
                    "speaker_id": "narrator",
                    "text": "井戸から冷い水をくんだ。",
                    "tts_text": "[囁き]井戸から｜冷い《つめたい》水をくんだ。[吐息]",
                    "scene_caption": "静かな部屋、耳元に近い距離感。",
                    "acting_description": "優しく語りかける",
                    "pause_after_ms": 350,
                }
            ],
        }
        plan = build_plan(scenario, self._base_settings())
        self.assertEqual(plan["schema_version"], 2)
        self.assertEqual(plan["diagnostics"], [])
        req = plan["requests"][0]
        self.assertEqual(req["pause_after_ms"], 350)
        self.assertIn("つめたい", req["request"]["spoken_text"])
        self.assertIn("[囁き]", req["request"]["spoken_text"])
        self.assertIn("静かな部屋", req["request"]["caption"])
        self.assertTrue(req["request"]["prompt"].startswith("["))

    def test_clone_mode_suppresses_freeform_caption_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _make_wav(tmp / "ref.wav")
            scenario = {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [
                    {
                        "id": "t0040",
                        "speaker_id": "narrator",
                        "text": "「明日には晴れるといいですね」",
                        "tts_text": "[笑いながら]明日には晴れるといいですね。",
                        "scene_caption": "静かな部屋",
                        "acting_description": "穏やかに微笑みながら",
                    }
                ],
            }
            plan = build_plan(
                scenario,
                self._base_settings(
                    voiceMode="clone",
                    voices={"narrator": [{"wav": "ref.wav", "transcript": "別の参照音声テキストです。"}]},
                ),
                base_dir=tmp,
            )
            req = plan["requests"][0]["request"]
            self.assertEqual(req["caption"], "")
            self.assertEqual(req["prompt"], "[笑いながら]明日には晴れるといいですね。")

    def test_clone_mode_bridges_inspector_speaker_reference_clips(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _make_wav(tmp / "voices" / "aoi.wav")
            scenario = {
                "schema_version": 2,
                "speakers": {
                    "aoi": {
                        "name": "葵",
                        "kind": "character",
                        "reference_clips": [{"wav": "voices/aoi.wav", "transcript": "参照の台詞です。"}],
                    }
                },
                "segments": [{"id": "t0010", "speaker_id": "aoi", "text": "本番の台詞です。"}],
            }
            plan = build_plan(
                scenario,
                self._base_settings(voiceMode="clone", reading="cast"),
                base_dir=tmp,
            )
            self.assertIn("aoi", plan["voices"])
            self.assertEqual(plan["requests"][0]["request"]["voice_profile"], "aoi")

    def test_unknown_inline_tag_and_duplicate_transcript_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _make_wav(tmp / "ref.wav")
            scenario = {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [
                    {
                        "id": "t0020",
                        "speaker_id": "narrator",
                        "text": "ねえ、そんなに急がないで。",
                        "tts_text": "[未学習の謎タグ][囁き]ねえ、そんなに急がないで。",
                    }
                ],
            }
            plan = build_plan(
                scenario,
                self._base_settings(
                    voiceMode="clone",
                    voices={"narrator": [{"wav": "ref.wav", "transcript": "ねえ、そんなに急がないで。"}]},
                ),
                base_dir=tmp,
            )
            codes = [d["code"] for d in plan["diagnostics"]]
            self.assertIn("W_UNKNOWN_INLINE_TAG", codes)
            self.assertIn("W_SAME_AS_REFERENCE_TRANSCRIPT", codes)

    def test_bool_rejected_where_int_expected(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {"id": "t0001", "speaker_id": "narrator", "text": "テストです。", "pause_after_ms": True}
            ],
        }
        with self.assertRaises(PlanError):
            build_plan(scenario, self._base_settings())
        with self.assertRaises(PlanError):
            build_plan(
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テストです。"}],
                },
                self._base_settings(seed=True),
            )

    def test_schema_v1_backward_compat_emoji_and_ruby_auto_deferred(self):
        scenario = {
            "schema_version": 1,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0001",
                    "speaker_id": "narrator",
                    "text": "😆井戸から冷い水をくんだ。",
                    "emotion": "whisper",
                    "koebuta_added_ruby": [
                        {"start": 5, "end": 7, "surface": "冷い", "reading": "つめたい", "selection": "auto"}
                    ],
                }
            ],
        }
        plan = build_plan(scenario, self._base_settings())
        req = plan["requests"][0]
        self.assertIn("[嬉しそうに]", req["request"]["spoken_text"])
        self.assertIn("冷い", req["request"]["spoken_text"])
        codes = [d["code"] for d in plan["diagnostics"]]
        self.assertIn("W_RUBY_AUTO_DEFERRED", codes)
        self.assertIn("W_V1_EMOJI_CONVERTED", codes)

    def test_non_dict_speaker_raises_plan_error_not_attribute_error(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": "not_a_dict"},
            "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テストです。"}],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings())
        self.assertIn("speakers", str(ctx.exception))

    def test_invalid_text_format_raises_e_settings_not_value_error(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {"id": "t0001", "speaker_id": "narrator", "text": "テスト。", "text_format": "markdown"}
            ],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings())
        self.assertIn("E_SETTINGS", str(ctx.exception))

        scenario2 = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テスト。"}],
        }
        with self.assertRaises(PlanError) as ctx2:
            build_plan(scenario2, self._base_settings(textOptions={"format": "html"}))
        self.assertIn("E_SETTINGS", str(ctx2.exception))

    def test_unknown_emotion_id_rejected(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {"id": "t0001", "speaker_id": "narrator", "text": "テストです。", "emotion": "super_happy"}
            ],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings())
        self.assertIn("E_EMOTION", str(ctx.exception))

    def test_forbidden_control_token_rejected_in_text_and_captions(self):
        for field_override in (
            {"tts_text": "<|speaker:0|>こんにちは。"},
            {"scene_caption": "静かな部屋 <|speaker:1|>"},
            {"acting_description": "<|im_end|>優しく"},
        ):
            seg = {"id": "t0001", "speaker_id": "narrator", "text": "こんにちは。", **field_override}
            scenario = {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [seg],
            }
            with self.assertRaises(PlanError) as ctx:
                build_plan(scenario, self._base_settings(reading="cast"))
            self.assertIn("E_FORBIDDEN_CONTROL_TOKEN", str(ctx.exception))

        scenario_vc = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator", "voice_caption": "女性 <|speaker:2|>"}},
            "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "こんにちは。"}],
        }
        with self.assertRaises(PlanError) as ctx_vc:
            build_plan(scenario_vc, self._base_settings(reading="cast"))
        self.assertIn("E_FORBIDDEN_CONTROL_TOKEN", str(ctx_vc.exception))

    def test_unknown_segment_key_typo_rejected(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {"id": "t0001", "speaker_id": "narrator", "text": "テストです。", "pause_after_mss": 500}
            ],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings())
        self.assertIn("pause_after_mss", str(ctx.exception))

    def test_added_ruby_validated_and_warned_when_tts_text_present(self):
        # Invalid out-of-range added_ruby must still fail even if tts_text is present
        bad_scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0001",
                    "speaker_id": "narrator",
                    "text": "短い文。",
                    "tts_text": "みじかいぶん。",
                    "koebuta_added_ruby": [
                        {"start": 0, "end": 99, "surface": "短い", "reading": "みじかい", "selection": "kana"}
                    ],
                }
            ],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(bad_scenario, self._base_settings())
        self.assertIn("E_RUBY", str(ctx.exception))

        # Valid added_ruby alongside tts_text emits W_ADDED_RUBY_IGNORED_BY_TTS_TEXT
        ok_scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0001",
                    "speaker_id": "narrator",
                    "text": "短い文。",
                    "tts_text": "みじかいぶん。",
                    "koebuta_added_ruby": [
                        {"start": 0, "end": 2, "surface": "短い", "reading": "みじかい", "selection": "kana"}
                    ],
                }
            ],
        }
        plan = build_plan(ok_scenario, self._base_settings())
        codes = [d["code"] for d in plan["diagnostics"]]
        self.assertIn("W_ADDED_RUBY_IGNORED_BY_TTS_TEXT", codes)

    def test_ruby_formats_narou_kakuyomu_pixiv_and_added_ruby_modes(self):
        narou_out, nw = expand_inline_ruby("彼は聖剣(エクス・カリバー)と｜（括弧）を抜いた。", "narou")
        self.assertEqual(narou_out, "彼はエクス・カリバーと（括弧）を抜いた。")
        self.assertEqual(nw, [])

        kaku_out, kw = expand_inline_ruby("《《強調》》と｜《聖剣》と｜硝子《ガラス》。", "kakuyomu")
        self.assertEqual(kaku_out, "強調と《聖剣》とガラス。")
        self.assertEqual(kw, [])

        aozora_compat, aw = expand_inline_ruby("神社《じんじゃ》と三ヵ月《さんかげつ》と屡〻《しばしば》。", "aozora")
        self.assertEqual(aozora_compat, "じんじゃとさんかげつとしばしば。")
        self.assertEqual(aw, [])

        pixiv_out, pw = expand_inline_ruby("これは[[rb:運命 > さだめ]]だ。", "pixiv")
        self.assertEqual(pixiv_out, "これはさだめだ。")
        self.assertEqual(pw, [])
        _, pw_bad = expand_inline_ruby("壊れた[[rb:記法", "pixiv")
        self.assertTrue(len(pw_bad) > 0)

        text = "風と硝子の音。"
        kana_res, diags_k = apply_added_ruby(
            text,
            [
                {"start": 0, "end": 1, "surface": "風", "reading": "かぜ", "selection": "surface"},
                {"start": 2, "end": 4, "surface": "硝子", "reading": "ガラス", "selection": "kana"},
            ],
            sid="t1",
            fmt="none",
        )
        self.assertEqual(kana_res, "風とガラスの音。")
        self.assertEqual(diags_k, [])

        with self.assertRaises(ValueError):
            apply_added_ruby(text, "not_a_list", sid="t1")

    def test_separator_pause_inheritance_blank_lines_and_ids_filter(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {"id": "t0010", "speaker_id": "narrator", "text": "第一段落です。"},
                {"id": "sep01", "segment_type": "separator", "pause_after_ms": 1500},
                {"id": "t0015", "speaker_id": "narrator", "text": "短い区切りです。"},
                {"id": "sep_short", "segment_type": "separator", "pause_after_ms": 100},
                {"id": "t0018", "speaker_id": "narrator", "text": "省略区切りです。"},
                {"id": "sep_default", "segment_type": "separator"},
                {"id": "t0020", "speaker_id": "narrator", "text": "第二段落です。", "blank_lines_after": 1},
                {"id": "t0030", "speaker_id": "narrator", "text": "第三段落です。"},
            ],
        }
        # Default (faithful.py strict compat): omitted separator & blank_lines_after stay 280ms; explicit short 100ms honored
        plan_default = build_plan(scenario, self._base_settings())
        pauses_def = {r["segment_id"]: r["pause_after_ms"] for r in plan_default["requests"]}
        self.assertEqual(pauses_def["t0010"], 1500)
        self.assertEqual(pauses_def["t0015"], 100)
        self.assertEqual(pauses_def["t0018"], 280)
        self.assertEqual(pauses_def["t0020"], 280)

        # Opt-in blankLinePauseMs activates blank_lines_after
        plan = build_plan(scenario, self._base_settings(blankLinePauseMs=1100))
        pauses_opt = {r["segment_id"]: r["pause_after_ms"] for r in plan["requests"]}
        self.assertEqual(pauses_opt["t0020"], 1100)
        self.assertEqual(pauses_opt["t0030"], 280)

        sub_plan = build_plan(scenario, self._base_settings(), selected_ids=["t0030"])
        self.assertEqual([r["segment_id"] for r in sub_plan["requests"]], ["t0030"])

        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings(), selected_ids=["missing_id"])
        self.assertIn("E_SELECTION", str(ctx.exception))

    def test_unhashable_speaker_id_temperature_upper_bound_and_shared_caption_warning(self):
        # R1: array/dict speaker_id or segment_type must raise PlanError, never TypeError
        for bad_seg in (
            {"id": "t0001", "speaker_id": ["arr"], "text": "テスト。"},
            {"id": "t0001", "speaker_id": "narrator", "segment_type": ["bad"], "text": "テスト。"},
        ):
            with self.assertRaises(PlanError):
                build_plan(
                    {
                        "schema_version": 2,
                        "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                        "segments": [bad_seg],
                    },
                    self._base_settings(),
                )

        # R3: temperature > 2.0 rejected
        with self.assertRaises(PlanError) as ctx_t:
            build_plan(
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テスト。"}],
                },
                self._base_settings(engineOptions={"temperature": 5.0}),
            )
        self.assertIn("temperature", str(ctx_t.exception))

        # F13: shared + design warns when speaker voice_caption is ignored
        plan_w = build_plan(
            {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator", "voice_caption": "固有の声"}},
                "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テスト。"}],
            },
            self._base_settings(reading="shared", voiceMode="design"),
        )
        self.assertIn("W_SPEAKER_VOICE_CAPTION_IGNORED", [d["code"] for d in plan_w["diagnostics"]])

    def test_cast_clone_without_speaker_voices_caption_brackets_empty_plan_and_official_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _make_wav(tmp / "narrator.wav")
            _make_wav(tmp / "aoi.wav")
            # C-2: reading='cast' + voices without explicit speakerVoices auto-maps spk_id -> voices[spk_id]
            plan_cast = build_plan(
                {
                    "schema_version": 2,
                    "speakers": {
                        "narrator": {"name": "語り手", "kind": "narrator"},
                        "aoi": {"name": "葵", "kind": "character"},
                    },
                    "segments": [
                        {"id": "t0010", "speaker_id": "narrator", "text": "地の文です。"},
                        {"id": "t0020", "speaker_id": "aoi", "text": "「🥤ありがとう👌」", "emotion": "joy"},
                    ],
                },
                self._base_settings(
                    reading="cast",
                    voiceMode="clone",
                    voices={
                        "narrator": [{"wav": "narrator.wav", "transcript": "参照1"}],
                        "aoi": [{"wav": "aoi.wav", "transcript": "参照2"}],
                    },
                ),
                base_dir=tmp,
            )
            self.assertEqual(plan_cast["requests"][0]["request"]["voice_profile"], "narrator")
            self.assertEqual(plan_cast["requests"][1]["request"]["voice_profile"], "aoi")
            # Emojis 🥤 and 👌 converted to official tags without double [嬉しそうに] after 「
            self.assertIn("[水音]", plan_cast["requests"][1]["request"]["spoken_text"])
            self.assertIn("[相槌]", plan_cast["requests"][1]["request"]["spoken_text"])

            # Reserved 'none' profile rejected
            with self.assertRaises(PlanError):
                build_plan(
                    {
                        "schema_version": 2,
                        "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                        "segments": [{"id": "t0010", "speaker_id": "narrator", "text": "テスト。"}],
                    },
                    self._base_settings(voiceMode="clone", voices={"none": [{"wav": "narrator.wav", "transcript": "参照"}]}),
                    base_dir=tmp,
                )

            # Non-WAV file rejected as reference clip at plan time
            (tmp / "not_a_wav.txt").write_text("plain text", encoding="utf-8")
            with self.assertRaises(PlanError):
                build_plan(
                    {
                        "schema_version": 2,
                        "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                        "segments": [{"id": "t0010", "speaker_id": "narrator", "text": "テスト。"}],
                    },
                    self._base_settings(voiceMode="clone", voices={"narrator": [{"wav": "not_a_wav.txt", "transcript": "参照"}]}),
                    base_dir=tmp,
                )

        # M-1: brackets inside acting_description must never leak internal `]` into prompt
        plan_cap = build_plan(
            {
                "schema_version": 2,
                "scene_caption": "静かな書斎",
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [
                    {"id": "t0010", "speaker_id": "narrator", "text": "こんにちは。", "acting_description": "[小声で] 優しく"}
                ],
            },
            self._base_settings(voiceMode="design"),
        )
        prompt_str = plan_cap["requests"][0]["request"]["prompt"]
        self.assertEqual(prompt_str.count("["), 1)
        self.assertEqual(prompt_str.count("]"), 1)
        self.assertTrue(prompt_str.endswith("] こんにちは。"))

        # M-3: separator-only scenario or empty --ids rejected at plan time
        with self.assertRaises(PlanError):
            build_plan(
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [{"id": "sep1", "segment_type": "separator"}],
                },
                self._base_settings(),
            )
        with self.assertRaises(PlanError):
            build_plan(
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [{"id": "t1", "speaker_id": "narrator", "text": "テスト。"}],
                },
                self._base_settings(),
                selected_ids=[],
            )

        # M-7: backend='official' defaults quant to 'none' when omitted and accepts repetition_penalty
        plan_off = build_plan(
            {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [{"id": "t1", "speaker_id": "narrator", "text": "テスト。"}],
            },
            {"ttsEngine": "drama3", "backend": "official", "engineOptions": {"repetition_penalty": 1.1}},
        )
        self.assertEqual(plan_off["settings"]["quant"], "none")
        self.assertEqual(plan_off["settings"]["engineOptions"]["repetition_penalty"], 1.1)

    def test_sglang_pip_spec_rejects_unpinned_git_branch(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "テストです。"}],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(
                scenario,
                self._base_settings(
                    backend="official",
                    quant="none",
                    engineOptions={"sglang_pip_spec": "git+https://github.com/sgl-project/sglang-omni.git@main"},
                ),
            )
        self.assertIn("sglang_pip_spec", str(ctx.exception))

        pinned_sha = "0123456789abcdef0123456789abcdef01234567"
        ok_plan = build_plan(
            scenario,
            self._base_settings(
                backend="official",
                quant="none",
                engineOptions={"sglang_pip_spec": f"git+https://github.com/sgl-project/sglang-omni.git@{pinned_sha}"},
            ),
        )
        self.assertIn(pinned_sha, ok_plan["settings"]["engineOptions"]["sglang_pip_spec"])

    def test_load_json_rejects_duplicate_keys_and_nan(self):
        with tempfile.TemporaryDirectory() as td:
            p_dup = Path(td) / "dup.json"
            p_dup.write_text('{"a": 1, "a": 2}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_json(p_dup)

            p_nan = Path(td) / "nan.json"
            p_nan.write_text('{"a": NaN}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_json(p_nan)

    def test_raw_bracket_warning_and_clone_max_3_clips(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for i in range(4):
                _make_wav(tmp / f"ref{i}.wav")
            scenario = {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [{"id": "t0001", "speaker_id": "narrator", "text": "これは[注]テストです。"}],
            }
            plan = build_plan(scenario, self._base_settings())
            self.assertIn("W_RAW_BRACKET_IN_TEXT", [d["code"] for d in plan["diagnostics"]])

            with self.assertRaises(PlanError) as ctx:
                build_plan(scenario, self._base_settings(voiceMode="clone", voices={"v1": "ref0.wav"}), base_dir=tmp)
            self.assertIn("E_REFERENCE_TRANSCRIPT_REQUIRED", str(ctx.exception))

            clips4 = [{"wav": f"ref{i}.wav", "transcript": f"台詞{i}"} for i in range(4)]
            with self.assertRaises(PlanError) as ctx2:
                build_plan(scenario, self._base_settings(voiceMode="clone", voices={"v1": clips4}), base_dir=tmp)
            self.assertIn("E_REFERENCE", str(ctx2.exception))

    def test_author_ruby_overlap_with_added_ruby_rejected(self):
        scenario = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0001",
                    "speaker_id": "narrator",
                    "text": "これは｜硝子《ガラス》の器だ。",
                    "koebuta_added_ruby": [
                        {"start": 4, "end": 6, "surface": "硝子", "reading": "しょうし", "selection": "kana"}
                    ],
                }
            ],
        }
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, self._base_settings())
        self.assertIn("E_RUBY", str(ctx.exception))

    def test_wav_assembly_rms_normalization_and_chunk_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            w_quiet = tmp / "quiet.wav"
            w_loud = tmp / "loud.wav"
            for path, amp in ((w_quiet, 1000), (w_loud, 16000)):
                with wave.open(str(path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(44100)
                    wf.writeframes((amp.to_bytes(2, "little", signed=True) + (-amp).to_bytes(2, "little", signed=True)) * 2205)
            takes = [
                {"segment_id": "t0001", "filename": "t0001.wav", "path": str(w_quiet), "pause_after_ms": 500},
                {"segment_id": "t0002", "filename": "t0002.wav", "path": str(w_loud), "pause_after_ms": 0},
            ]
            out_wav = tmp / "norm.wav"
            meta = assemble_wavs(takes, out_wav, expected_sample_rate=44100, normalize_rms_db=-18.0)
            self.assertGreater(meta["applied_gains_db"]["t0001"], 0.0)
            self.assertLess(meta["applied_gains_db"]["t0002"], 0.0)
            self.assertLessEqual(meta["peak_dbfs"], -0.9)
            zmeta = pack_segments_zip(takes, tmp / "segments.zip")
            self.assertGreater(zmeta["bytes"], 0)

            payload = b"ABCD1234" * 1024
            src = tmp / "orig.bin"
            src.write_bytes(payload)
            chunks = remote_worker._split_for_download(src, str(tmp / "dl"))
            self.assertEqual(len(chunks), 1)
            target = tmp / "restored.bin"
            (tmp / "restored.bin.part00").write_bytes(payload[:1000])
            (tmp / "restored.bin.part01").write_bytes(payload[1000:])
            remote_worker._reassemble_if_chunked(target, 2)
            self.assertEqual(target.read_bytes(), payload)


class TestCliRecoveryManifestAndStopSafety(unittest.TestCase):
    def _write_scenario_and_settings(self, tmp: Path) -> tuple[Path, Path]:
        sc = tmp / "scenario.json"
        st = tmp / "settings.json"
        atomic_json(
            sc,
            {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [{"id": "t0010", "speaker_id": "narrator", "text": "深夜の図書館は静かで、ページをめくる音が響く。"}],
            },
        )
        atomic_json(
            st,
            {
                "title": "テスト",
                "ttsEngine": "drama3",
                "backend": "speech_cpp_gguf",
                "quant": "IQ3_XXS",
                "sampleRate": 44100,
                "voiceMode": "design",
                "baseCaption": "落ち着いた女性。",
                "seed": 42,
                "pause": 0.28,
            },
        )
        return sc, st

    def test_cli_exit_code_2_on_bad_json_and_bad_identifier(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_json = tmp / "bad.json"
            bad_json.write_text("{broken json", encoding="utf-8")
            _, st = self._write_scenario_and_settings(tmp)
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                rc = yomibuta_generate.main(["--scenario", str(bad_json), "--settings", str(st), "--dry-run"])
            self.assertEqual(rc, 2)

            sc, st = self._write_scenario_and_settings(tmp)
            with mock.patch("sys.stderr", io.StringIO()):
                rc2 = yomibuta_generate.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st),
                        "--session", "../bad_session",
                        "--job", "run01",
                        "--out", str(tmp / "out"),
                    ]
                )
            self.assertEqual(rc2, 2)

    def test_verify_and_collect_rejects_stale_nonce_signature_and_wrong_wav_format(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            remote_dir = tmp / "remote"
            remote_dir.mkdir()
            valid_wav = remote_dir / "res.part000"
            _make_wav(valid_wav, frames=4410, sr=44100)
            seg_zip = remote_dir / "seg.part000"
            seg_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            w_meta = wav_info(valid_wav)
            base_manifest = {
                "contract": CONTRACT,
                "job_id": "run01",
                "nonce": "nonce_good",
                "plan_signature": "sig_good",
                "status": "complete",
                "warnings": [],
                "download_chunks": {
                    "result.wav": [{"remote": str(valid_wav), "bytes": w_meta["bytes"], "sha256": w_meta["sha256"]}],
                    "segments.zip": [{"remote": str(seg_zip), "bytes": seg_zip.stat().st_size, "sha256": file_hash(seg_zip)}],
                },
                "combined": {"file": "result.wav", **w_meta},
                "segments_zip": {"file": "segments.zip", "bytes": seg_zip.stat().st_size, "sha256": file_hash(seg_zip)},
            }
            manifest_remote = remote_dir / "manifest.json"

            def fake_colab(args, *, check=True, timeout=None):
                if args[0] == "download":
                    shutil.copy2(args[3], args[4])
                return subprocess.CompletedProcess(["colab", *args], 0)

            with mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab):
                # 1. Stale nonce rejected
                (tmp / "o1").mkdir()
                atomic_json(manifest_remote, {**base_manifest, "nonce": "nonce_stale"})
                with self.assertRaisesRegex(RuntimeError, "nonce"):
                    yomibuta_generate._verify_and_collect(
                        session="s1",
                        remote_manifest=str(manifest_remote),
                        out_dir=tmp / "o1",
                        expected_job="run01",
                        expected_plan_signature="sig_good",
                        expected_sample_rate=44100,
                        expected_nonce="nonce_good",
                    )

                # 2. Stale plan_signature rejected
                atomic_json(manifest_remote, {**base_manifest, "plan_signature": "sig_other"})
                (tmp / "o2").mkdir()
                with self.assertRaisesRegex(RuntimeError, "plan_signature"):
                    yomibuta_generate._verify_and_collect(
                        session="s1",
                        remote_manifest=str(manifest_remote),
                        out_dir=tmp / "o2",
                        expected_job="run01",
                        expected_plan_signature="sig_good",
                        expected_sample_rate=44100,
                        expected_nonce="nonce_good",
                    )

                # 3. Wrong WAV sample rate (48kHz instead of 44.1kHz) rejected
                bad_sr_wav = remote_dir / "res48k.part000"
                _make_wav(bad_sr_wav, frames=4800, sr=48000)
                bad_meta = wav_info(bad_sr_wav)
                atomic_json(
                    manifest_remote,
                    {
                        **base_manifest,
                        "download_chunks": {
                            **base_manifest["download_chunks"],
                            "result.wav": [{"remote": str(bad_sr_wav), "bytes": bad_meta["bytes"], "sha256": bad_meta["sha256"]}],
                        },
                        "combined": {"file": "result.wav", **bad_meta},
                    },
                )
                (tmp / "o3").mkdir()
                with self.assertRaisesRegex(RuntimeError, "result.wav"):
                    yomibuta_generate._verify_and_collect(
                        session="s1",
                        remote_manifest=str(manifest_remote),
                        out_dir=tmp / "o3",
                        expected_job="run01",
                        expected_plan_signature="sig_good",
                        expected_sample_rate=44100,
                        expected_nonce="nonce_good",
                    )

                # 4. Exact match succeeds
                atomic_json(manifest_remote, base_manifest)
                (tmp / "o4").mkdir()
                status_ok, _, _ = yomibuta_generate._verify_and_collect(
                    session="s1",
                    remote_manifest=str(manifest_remote),
                    out_dir=tmp / "o4",
                    expected_job="run01",
                    expected_plan_signature="sig_good",
                    expected_sample_rate=44100,
                    expected_nonce="nonce_good",
                )
                self.assertEqual(status_ok, "complete")

    def test_recover_mode_preserves_running_session_and_collects_completed_job(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc, st = self._write_scenario_and_settings(tmp)
            plan = build_plan(load_json(sc), load_json(st))
            out_dir = tmp / "rec_run"
            out_dir.mkdir()
            remote_dir = tmp / "remote"
            remote_dir.mkdir()
            manifest_remote = remote_dir / "manifest.json"
            atomic_json(out_dir / "plan.json", plan)
            atomic_json(
                out_dir / "invocation.json",
                {
                    "contract": CONTRACT,
                    "session": "sess_rec",
                    "job": "job_rec",
                    "nonce": "nonce_rec_1234",
                    "plan_signature": plan["plan_signature"],
                    "remote_manifest": str(manifest_remote),
                },
            )

            # Case A (C-1): Remote job is still "running" -> --recover --stop-after-download MUST NOT stop session!
            atomic_json(
                manifest_remote,
                {
                    "contract": CONTRACT,
                    "job_id": "job_rec",
                    "nonce": "nonce_rec_1234",
                    "plan_signature": plan["plan_signature"],
                    "status": "running",
                    "warnings": [],
                    "errors": [],
                },
            )
            calls: list[list[str]] = []

            def fake_colab(args, *, check=True, timeout=None):
                calls.append(args)
                if args[0] == "download":
                    shutil.copy2(args[3], args[4])
                return subprocess.CompletedProcess(["colab", *args], 0)

            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc_run = yomibuta_generate.main(["--recover", str(out_dir), "--stop-after-download"])
            self.assertEqual(rc_run, 1)
            self.assertFalse(any(c[0] == "stop" for c in calls))
            self.assertEqual(load_json(out_dir / "pipeline.json")["status"], "running")

            # Case B: Remote job finishes ("complete") -> --recover collects result.wav and stops session
            valid_wav = remote_dir / "res.part000"
            _make_wav(valid_wav, frames=4410, sr=44100)
            seg_zip = remote_dir / "seg.part000"
            seg_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            w_meta = wav_info(valid_wav)
            atomic_json(
                manifest_remote,
                {
                    "contract": CONTRACT,
                    "job_id": "job_rec",
                    "nonce": "nonce_rec_1234",
                    "plan_signature": plan["plan_signature"],
                    "status": "complete",
                    "warnings": [],
                    "errors": [],
                    "download_chunks": {
                        "result.wav": [{"remote": str(valid_wav), "bytes": w_meta["bytes"], "sha256": w_meta["sha256"]}],
                        "segments.zip": [{"remote": str(seg_zip), "bytes": seg_zip.stat().st_size, "sha256": file_hash(seg_zip)}],
                    },
                    "combined": {"file": "result.wav", **w_meta},
                    "segments_zip": {"file": "segments.zip", "bytes": seg_zip.stat().st_size, "sha256": file_hash(seg_zip)},
                },
            )
            calls.clear()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                rc_ok = yomibuta_generate.main(["--recover", str(out_dir), "--stop-after-download"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue((out_dir / "result.wav").is_file())
            self.assertTrue(any(c[0] == "stop" for c in calls))

    def test_stop_after_download_stops_session_on_worker_failure_and_recover_works(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc, st = self._write_scenario_and_settings(tmp)
            out_dir = tmp / "out_fail"
            calls: list[list[str]] = []

            def fake_colab_fail(args, *, check=True, timeout=None):
                calls.append(args)
                if args[0] == "exec":
                    return subprocess.CompletedProcess(["colab", *args], 1)
                if args[0] == "download":
                    # Simulate status='failed' manifest written by remote_worker
                    inv = load_json(out_dir / "invocation.json")
                    atomic_json(
                        Path(args[4]),
                        {
                            "contract": CONTRACT,
                            "job_id": inv["job"],
                            "nonce": inv["nonce"],
                            "plan_signature": inv["plan_signature"],
                            "status": "failed",
                            "warnings": [],
                        },
                    )
                return subprocess.CompletedProcess(["colab", *args], 0)

            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab_fail),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc = yomibuta_generate.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st),
                        "--session", "sess01",
                        "--job", "job01",
                        "--out", str(out_dir),
                        "--skip-binary-upload",
                        "--stop-after-download",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertTrue(any(c[0] == "stop" for c in calls))
            pipe = load_json(out_dir / "pipeline.json")
            self.assertTrue(pipe["session_stopped"])
            self.assertEqual(pipe["status"], "failed")

    def test_stop_timeout_is_caught_and_pipeline_json_is_still_written(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc, st = self._write_scenario_and_settings(tmp)
            out_dir = tmp / "out_stop_timeout"

            def fake_colab_stop_timeout(args, *, check=True, timeout=None):
                if args[0] == "stop":
                    raise subprocess.TimeoutExpired(cmd=["colab", *args], timeout=120)
                if args[0] == "exec":
                    return subprocess.CompletedProcess(["colab", *args], 1)
                if args[0] == "download":
                    inv = load_json(out_dir / "invocation.json")
                    atomic_json(
                        Path(args[4]),
                        {
                            "contract": CONTRACT,
                            "job_id": inv["job"],
                            "nonce": inv["nonce"],
                            "plan_signature": inv["plan_signature"],
                            "status": "failed",
                            "warnings": [],
                        },
                    )
                return subprocess.CompletedProcess(["colab", *args], 0)

            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab_stop_timeout),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc = yomibuta_generate.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st),
                        "--session", "sess01",
                        "--job", "job01",
                        "--out", str(out_dir),
                        "--skip-binary-upload",
                        "--stop-after-download",
                    ]
                )
            self.assertEqual(rc, 1)
            pipe = load_json(out_dir / "pipeline.json")
            self.assertTrue(pipe["stop_failed"])
            self.assertFalse(pipe["session_stopped"])

    def test_remote_worker_incremental_resume_and_early_eos_warning(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc, st = self._write_scenario_and_settings(tmp)
            st_doc = {**load_json(st), "qaOptions": {"enabled": False}}
            plan = build_plan(load_json(sc), st_doc)
            job_dir = tmp / "job"
            plan_file = tmp / "plan_in.json"
            manifest_out = tmp / "manifest_out.json"
            atomic_json(plan_file, plan)

            # Synthesize short WAV (0.1s < min_expected_sec) so early EOS warning is recorded
            def fake_cli_synth(speech_bin, model_path, voice_files, prompt, voice_profile, seed, eo, out_wav, deadline):
                _make_wav(out_wav, frames=4410, sr=44100)  # 0.10s for >20 spoken chars
                return True, False

            env_vars = {
                "YOMIBUTA_RUNTIME_ROOT": str(tmp / "rt"),
                "YOMIBUTA_REMOTE_JOB_DIR": str(job_dir),
                "YOMIBUTA_REMOTE_JOB_ID": "job_resume",
                "YOMIBUTA_REMOTE_NONCE": "nonce_123",
                "YOMIBUTA_REMOTE_PLAN": str(plan_file),
                "YOMIBUTA_REMOTE_MANIFEST": str(manifest_out),
                "YOMIBUTA_REMOTE_ARTIFACT_PREFIX": str(tmp / "dl_art"),
                "YOMIBUTA_REMOTE_TIMEOUT": "120",
            }
            # C-4: Verify that a socket TimeoutError inside urllib.request.urlopen falls back to CLI instead of crashing!
            srv_alive = {"v": False}

            def fake_srv_start(_self, _deadline, startup_timeout=120.0):
                srv_alive["v"] = True
                return True

            def fake_srv_stop(_self):
                srv_alive["v"] = False

            with (
                mock.patch.dict(os.environ, env_vars, clear=False),
                mock.patch.object(remote_worker, "_ensure_speech_binary", return_value=tmp / "speech"),
                mock.patch.object(remote_worker, "_ensure_gguf_model", return_value=tmp / "m.gguf"),
                mock.patch.object(remote_worker, "_prepare_voice_profiles", return_value={}),
                mock.patch.object(remote_worker._ResidentSpeechServer, "start", autospec=True, side_effect=fake_srv_start) as srv_start_mock,
                mock.patch.object(remote_worker._ResidentSpeechServer, "stop", autospec=True, side_effect=fake_srv_stop),
                mock.patch.object(remote_worker._ResidentSpeechServer, "is_alive", autospec=True, side_effect=lambda _s: srv_alive["v"]),
                mock.patch("urllib.request.urlopen", side_effect=TimeoutError("socket timed out")),
                mock.patch.object(remote_worker, "_synthesize_cli", side_effect=fake_cli_synth) as synth_mock,
            ):
                rc1 = remote_worker.main()
                self.assertEqual(rc1, 0)
                # Initial start (1) + at most 1 restart (1) = 2 total, never spinning per retry!
                self.assertEqual(srv_start_mock.call_count, 2)
                self.assertEqual(synth_mock.call_count, 3)  # Fell back to CLI & retried 3 times due to short audio
                mf1 = load_json(manifest_out)
                self.assertEqual(mf1["nonce"], "nonce_123")
                self.assertTrue(mf1["takes"][0]["early_eos_suspected"])
                self.assertEqual(mf1["warnings"][0]["code"], "W_EARLY_EOS_SUSPECTED")

                # Second run with same plan reuses takes_state.json with 0 synthesis calls AND preserves warnings!
                atomic_json(plan_file, plan)
                synth_mock.reset_mock()
                rc2 = remote_worker.main()
                self.assertEqual(rc2, 0)
                self.assertEqual(synth_mock.call_count, 0)
                mf2 = load_json(manifest_out)
                self.assertEqual(mf2["takes"][0]["mode"], "reused")
                self.assertEqual(mf2["warnings"][0]["code"], "W_EARLY_EOS_SUSPECTED")


class TestVoiceKitAndInspectorHygiene(unittest.TestCase):
    def test_voice_kit_adopt_atomic_precheck_when_settings_exists(self):
        vk_dir = REPO_ROOT / "voice_kit"
        if str(vk_dir) not in sys.path:
            sys.path.insert(0, str(vk_dir))
        import yomibuta_voice_kit as vk

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            try_dir = tmp / "try01"
            try_dir.mkdir()
            _make_wav(try_dir / "candidate_01_seed303.wav")
            atomic_json(
                try_dir / "candidates.json",
                {
                    "caption": "落ち着いた女性",
                    "text": "試聴用の参照セリフです。",
                    "candidates": [{"index": 1, "seed": 303, "file": "candidate_01_seed303.wav"}],
                },
            )
            save_wav = tmp / "work" / "voices" / "narrator.wav"
            settings_out = tmp / "work" / "settings.json"
            settings_out.parent.mkdir(parents=True, exist_ok=True)
            settings_out.write_text('{"existing": true, "pause": 0.45}\n', encoding="utf-8")

            # Must fail BEFORE copying save_wav or writing .voice_meta.json!
            with mock.patch("sys.stderr", io.StringIO()):
                rc_fail = vk.main(
                    [
                        "--from-out", str(try_dir),
                        "--adopt", "303",
                        "--save-to", str(save_wav),
                        "--write-settings", str(settings_out),
                    ]
                )
            self.assertEqual(rc_fail, 1)
            self.assertFalse(save_wav.exists())
            self.assertFalse(save_wav.with_suffix(".voice_meta.json").exists())

            # With --overwrite (or fresh settings), succeeds cleanly
            rc_ok = vk.main(
                [
                    "--from-out", str(try_dir),
                    "--adopt", "303",
                    "--save-to", str(save_wav),
                    "--write-settings", str(settings_out),
                    "--overwrite",
                ]
            )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(save_wav.is_file())
            written = load_json(settings_out)
            self.assertEqual(written["voices"]["narrator"][0]["transcript"], "試聴用の参照セリフです。")

            # Adopting a 2nd speaker with --overwrite switches to 'cast' AND writes speakerVoices so build_plan passes!
            save_wav2 = tmp / "work" / "voices" / "aoi.wav"
            rc_spk2 = vk.main(
                [
                    "--from-out", str(try_dir),
                    "--adopt", "303",
                    "--profile", "aoi",
                    "--save-to", str(save_wav2),
                    "--write-settings", str(settings_out),
                    "--overwrite",
                ]
            )
            self.assertEqual(rc_spk2, 0)
            written2 = load_json(settings_out)
            self.assertEqual(written2["reading"], "cast")
            self.assertEqual(written2["speakerVoices"], {"narrator": "narrator", "aoi": "aoi"})
            plan_vk = build_plan(
                {
                    "schema_version": 2,
                    "speakers": {
                        "narrator": {"name": "語り手", "kind": "narrator"},
                        "aoi": {"name": "葵", "kind": "character"},
                    },
                    "segments": [
                        {"id": "t0010", "speaker_id": "narrator", "text": "地の文。"},
                        {"id": "t0020", "speaker_id": "aoi", "text": "台詞。"},
                    ],
                },
                written2,
                base_dir=settings_out.parent,
            )
            self.assertEqual(len(plan_vk["requests"]), 2)

    def test_inspector_html_guards_and_cli_export_present(self):
        html_text = (REPO_ROOT / "Yomibuta_Scenario_Inspector_v4.html").read_text(encoding="utf-8")
        self.assertIn("if(Object.hasOwn(s,'koebuta_tts_parts'))throw Error", html_text)
        self.assertIn("function buildCliSettings(doc)", html_text)
        self.assertIn("exportCliSettingsBtn", html_text)

    def test_official_sglang_server_sm89_guard_venv_ready_marker_and_ref_cache(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            job_dir = tmp / "job"
            rt_root = tmp / "rt"
            eo = {
                "temperature": 0.7,
                "top_p": 0.8,
                "top_k": 30,
                "max_seconds": 10.0,
                "sglang_pip_spec": "sglang-omni[fishaudio]==0.2.0",
            }
            srv = remote_worker._OfficialSglangServer(
                "Aratako/Drama-3-Japanese", job_dir, rt_root, 42, eo, "none"
            )
            self.assertTrue(srv.venv_dir.name.startswith("venv-sgl-"))

            # 1. Compute capability < 8.9 (e.g. A100 sm_80) fails fast BEFORE _ensure_installed()
            sm80_res = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="40960, 8.0\n", stderr="")
            with (
                mock.patch("subprocess.run", return_value=sm80_res),
                mock.patch.object(srv, "_ensure_installed") as ensure_mock,
            ):
                with self.assertRaisesRegex(RuntimeError, "sm_80"):
                    srv.start(deadline=remote_worker.time.monotonic() + 60.0)
                ensure_mock.assert_not_called()

            # 2. Incomplete venv (exe present without .yomibuta_ready) is NOT reused; with marker it IS reused
            exe_path = srv.venv_dir / "bin" / "sgl-omni"
            exe_path.parent.mkdir(parents=True, exist_ok=True)
            exe_path.write_text("#!/bin/sh\n", encoding="utf-8")
            marker_path = srv.venv_dir / ".yomibuta_ready"
            marker_path.write_text(eo["sglang_pip_spec"] + "\n", encoding="utf-8")
            self.assertEqual(srv._ensure_installed(remote_worker.time.monotonic() + 60.0), str(exe_path))

            # 3. Base64 data URI cache reads reference WAV bytes once across repeated synthesize() calls
            ref_wav = tmp / "ref_voice.wav"
            _make_wav(ref_wav, frames=4410, sr=44100)
            wav_bytes = ref_wav.read_bytes()
            srv.proc = mock.Mock()
            srv.proc.poll.return_value = None

            class _FakeResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return wav_bytes

            captured_bodies: list[dict] = []

            def fake_urlopen(req, timeout=None):
                captured_bodies.append(json.loads(req.data.decode("utf-8")))
                return _FakeResp()

            clips = [{"local_wav": str(ref_wav), "transcript": "テスト参照"}]
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                self.assertTrue(srv.synthesize("一文目", clips, tmp / "o1.wav", 42, remote_worker.time.monotonic() + 60.0))
                ref_wav.unlink()  # Second call must succeed from in-memory URI cache without touching disk
                self.assertTrue(srv.synthesize("二文目", clips, tmp / "o2.wav", 43, remote_worker.time.monotonic() + 60.0))
            self.assertEqual(len(captured_bodies), 2)
            self.assertNotIn("seed", captured_bodies[0])
            self.assertTrue(captured_bodies[0]["references"][0]["audio_path"].startswith("data:audio/wav;base64,"))
            self.assertEqual(
                captured_bodies[0]["references"][0]["audio_path"],
                captured_bodies[1]["references"][0]["audio_path"],
            )


class TestHaasAsrQaGuardrail(unittest.TestCase):
    def _base_scenario(self) -> dict:
        return {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0010",
                    "speaker_id": "narrator",
                    "text": "窓の外では｜冷い《つめたい》雨が10分降り続いていた。",
                    "tts_text": "[耳元で][囁き]窓の外では｜冷い《つめたい》雨が10分降り続いていた。[吐息]",
                }
            ],
        }

    def test_qa_options_validation_and_official_binary_staging(self):
        sc = self._base_scenario()
        plan = build_plan(sc, {"ttsEngine": "drama3"})
        qa_cfg = plan["settings"]["qaOptions"]
        self.assertTrue(qa_cfg["enabled"])
        self.assertEqual(qa_cfg["asrQuant"], "Q8_0")
        self.assertEqual(qa_cfg["device"], "cpu")
        self.assertEqual(qa_cfg["maxAttempts"], 4)
        self.assertFalse(qa_cfg["strict"])
        row = plan["requests"][0]
        self.assertEqual(row["qa_expected_text"], "窓の外ではつめたい雨が10分降り続いていた。")
        self.assertEqual(row["qa_inline_tags"], ["[耳元で]", "[囁き]", "[吐息]"])

        bad_qa_cases = [
            {"unknownKey": 1},
            {"enabled": "yes"},
            {"strict": 1},
            {"asrQuant": "Q2_K"},
            {"device": "tpu"},
            {"maxAttempts": True},
            {"maxAttempts": 0},
            {"maxAttempts": 7},
            {"cerThreshold": 0.01},
            {"cerThreshold": 1.5},
            {"tailDropRatio": 0.05},
            {"tailDropRatio": 0.95},
        ]
        for bad_qa in bad_qa_cases:
            with self.assertRaises(PlanError) as ctx:
                build_plan(sc, {"ttsEngine": "drama3", "qaOptions": bad_qa})
            self.assertIn("E_SETTINGS", str(ctx.exception))

        # Verify yomibuta_generate skips uploading CUDA speech binary on backend='official' when QA device defaults to 'cpu'
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc_path = tmp / "sc.json"
            st_qa_on = tmp / "st_on.json"
            st_qa_off = tmp / "st_off.json"
            atomic_json(sc_path, sc)
            atomic_json(st_qa_on, {"ttsEngine": "drama3", "backend": "official", "qaOptions": {"enabled": True}})
            atomic_json(st_qa_off, {"ttsEngine": "drama3", "backend": "official", "qaOptions": {"enabled": False}})
            fake_bin = tmp / "fake_speech.gz"
            fake_bin.write_bytes(b"FAKE_GZ")

            uploaded_targets: list[str] = []

            def fake_upload(_sess, _local, remote_target, _work):
                uploaded_targets.append(remote_target)
                return 0

            def fake_colab(args, *, check=True, timeout=None):
                if args[0] == "download":
                    out_manifest = Path(args[4])
                    inv = load_json(out_manifest.parent / "invocation.json")
                    atomic_json(
                        out_manifest,
                        {
                            "contract": CONTRACT,
                            "job_id": inv["job"],
                            "nonce": inv["nonce"],
                            "plan_signature": inv["plan_signature"],
                            "status": "failed",
                            "warnings": [],
                        },
                    )
                if args[0] == "exec":
                    return subprocess.CompletedProcess(["colab", *args], 1)
                return subprocess.CompletedProcess(["colab", *args], 0)

            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "PREBUILT_BINARY_SHA256", file_hash(fake_bin)),
                mock.patch.object(yomibuta_generate, "_upload_file_or_chunked", side_effect=fake_upload),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                yomibuta_generate.main(
                    [
                        "--scenario", str(sc_path),
                        "--settings", str(st_qa_on),
                        "--session", "s1",
                        "--job", "j1",
                        "--out", str(tmp / "out_on"),
                        "--prebuilt-bin", str(fake_bin),
                    ]
                )
                # Official backend no longer needs the 81MB CUDA speech binary; ASR fetches its own 6MB portable CPU build
                self.assertFalse(any("speech_cuda" in t for t in uploaded_targets))

                uploaded_targets.clear()
                yomibuta_generate.main(
                    [
                        "--scenario", str(sc_path),
                        "--settings", str(st_qa_off),
                        "--session", "s1",
                        "--job", "j2",
                        "--out", str(tmp / "out_off"),
                        "--prebuilt-bin", str(fake_bin),
                    ]
                )
                self.assertFalse(any("speech_cuda" in t for t in uploaded_targets))

    def test_asr_qa_normalization_flags_and_short_utterance_exemption(self):
        # Simulated phonetic mapper for offline deterministic kanji->kana equivalence testing
        kanji_map = {
            "窓の外では": "マドノソトデワ",
            "冷たい": "ツメタイ",
            "雨が": "アメガ",
            "十分": "ジュウフン",
            "分": "フン",
            "降り続いていた": "フリツズイテイタ",
            "落ち着いた明瞭な声の成人女性": "オチツイタメイリョウナコエノセイジンジョセイ",
            "耳元で": "ミミモトデ",
            "囁き": "ササヤキ",
        }

        def fake_reading(s: str) -> str:
            out = s
            for k, v in kanji_map.items():
                out = out.replace(k, v)
            return out

        # 1. Kanji vs ruby-expanded kana + Arabic digits vs kanji numbers + punctuation differences -> 0.0 CER!
        ok_ev = asr_qa.evaluate_qa(
            "窓の外ではつめたい雨が10分降り続いていた。",
            "「窓の外では、冷たい雨が十分降り続いていた！」",
            inline_tags=["[耳元で]", "[囁き]"],
            caption="落ち着いた明瞭な声の成人女性",
            reading_fn=fake_reading,
            use_janome=False,
        )
        self.assertTrue(ok_ev["passed"])
        self.assertEqual(ok_ev["reading_cer"], 0.0)
        self.assertEqual(ok_ev["flags"], [])

        # 2. Empty speech
        emp_ev = asr_qa.evaluate_qa(
            "窓の外ではつめたい雨が10分降り続いていた。",
            "   ",
            reading_fn=fake_reading,
            use_janome=False,
        )
        self.assertIn("empty_speech", emp_ev["flags"])

        # 3. Tail drop (early EOS cutoff mid-sentence)
        tail_ev = asr_qa.evaluate_qa(
            "マドノソトデワツメタイアメガフリツズイテイタ",
            "マドノソトデワツメタイ",
            use_janome=False,
        )
        self.assertIn("tail_drop", tail_ev["flags"])

        # 4. Head drop (swallowed opening phrase)
        head_ev = asr_qa.evaluate_qa(
            "マドノソトデワツメタイアメガフリツズイテイタ",
            "ツメタイアメガフリツズイテイタ",
            use_janome=False,
        )
        self.assertIn("head_drop", head_ev["flags"])

        # 5. Repetition loop (3x consecutive phrase stutter)
        rep_ev = asr_qa.evaluate_qa(
            "マドノソトデワツメタイアメガフル",
            "マドノソトマドノソトマドノソトデワツメタイアメガフル",
            use_janome=False,
        )
        self.assertIn("repetition_loop", rep_ev["flags"])

        # 6. Prompt / inline-tag leak (speaking `[囁き]` or style caption aloud)
        leak_tag_ev = asr_qa.evaluate_qa(
            "マドノソトデワツメタイアメガフル",
            "ササヤキマドノソトデワツメタイアメガフル",
            inline_tags=["[囁き]"],
            reading_fn=fake_reading,
            use_janome=False,
        )
        self.assertIn("prompt_leak", leak_tag_ev["flags"])

        leak_cap_ev = asr_qa.evaluate_qa(
            "マドノソトデワツメタイアメガフル",
            "セイジンジョセイマドノソトデワツメタイアメガフル",
            caption="落ち着いた明瞭な声の成人女性",
            reading_fn=fake_reading,
            use_janome=False,
        )
        self.assertIn("prompt_leak", leak_cap_ev["flags"])

        # 7. Very short interjection (<= 3 moras) is exempt from CER / tail_drop false positives
        short_ev = asr_qa.evaluate_qa("うん。", "んー", use_janome=False)
        self.assertTrue(short_ev["passed"])
        self.assertEqual(short_ev["flags"], [])

        # 8. Long-vowel phonetic equivalence (とうきょう / トーキョー, せんせい / センセー) -> 0.0 CER
        lv_ev = asr_qa.evaluate_qa("とうきょうのせんせい", "トーキョーのセンセー", use_janome=False)
        self.assertTrue(lv_ev["passed"])
        self.assertEqual(lv_ev["reading_cer"], 0.0)

    def test_remote_worker_asr_qa_retry_best_take_warning_and_strict_mode(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            scenario = {
                "schema_version": 2,
                "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                "segments": [
                    {"id": "t0010", "speaker_id": "narrator", "text": "シンヤノトショカンワシズカデページヲメクルオトガヒビク"},
                    {"id": "t0020", "speaker_id": "narrator", "text": "マドノソトデワツメタイアメガフリツズイテイタ"},
                ],
            }
            settings = {
                "ttsEngine": "drama3",
                "backend": "speech_cpp_gguf",
                "quant": "IQ3_XXS",
                "voiceMode": "design",
                "baseCaption": "オチツイタメイリョウナコエノジョセイ",
                "seed": 100,
                "qaOptions": {"enabled": True, "maxAttempts": 4, "strict": False},
            }
            plan = build_plan(scenario, settings)
            job_dir = tmp / "job_qa"
            plan_file = tmp / "plan_qa.json"
            manifest_out = tmp / "manifest_qa.json"
            atomic_json(plan_file, plan)

            # Distinct frame counts per attempt so we can verify exact winning candidate WAV!
            attempt_frames: list[int] = []

            def fake_cli_synth(speech_bin, model_path, voice_files, prompt, voice_profile, seed, eo, out_wav, deadline):
                frames = 44100 * 5 + len(attempt_frames) * 100
                attempt_frames.append(frames)
                _make_wav(out_wav, frames=frames, sr=44100)
                return True, False

            # t0010: attempt 0 fails (tail_drop), attempt 1 passes cleanly!
            # t0020: all 4 attempts fail:
            #   attempt 0 (call idx 2): prompt_leak (fatal tier)
            #   attempt 1 (call idx 3): tail_drop (severe tier)
            #   attempt 2 (call idx 4): mild high_cer (~0.41, best candidate!)
            #   attempt 3 (call idx 5): worse high_cer (~0.77)
            asr_outputs = iter(
                [
                    "シンヤノトショカンワ",  # t0010 try 0 -> tail_drop
                    "シンヤノトショカンワシズカデページヲメクルオトガヒビク",  # t0010 try 1 -> pass!
                    "オチツイタメイリョウナコエノジョセイマドノソトデワツメタイアメガフリツズイテイタ",  # t0020 try 0 -> prompt_leak
                    "マドノソトデワ",  # t0020 try 1 -> tail_drop
                    "マドノソトニワシロイユキガシズカニツズイテイタ",  # t0020 try 2 -> high_cer (~0.45, no head/tail drop) -> WINNER
                    "ゼンゼンチガウデタラメナブンショウデスヨ",  # t0020 try 3 -> high_cer (~0.82)
                ]
            )

            env_vars = {
                "YOMIBUTA_RUNTIME_ROOT": str(tmp / "rt"),
                "YOMIBUTA_REMOTE_JOB_DIR": str(job_dir),
                "YOMIBUTA_REMOTE_JOB_ID": "job_qa",
                "YOMIBUTA_REMOTE_NONCE": "nonce_qa_1",
                "YOMIBUTA_REMOTE_PLAN": str(plan_file),
                "YOMIBUTA_REMOTE_MANIFEST": str(manifest_out),
                "YOMIBUTA_REMOTE_ARTIFACT_PREFIX": str(tmp / "dl_qa"),
                "YOMIBUTA_REMOTE_TIMEOUT": "120",
            }

            with (
                mock.patch.dict(os.environ, env_vars, clear=False),
                mock.patch.object(remote_worker, "_ensure_speech_binary", return_value=tmp / "speech"),
                mock.patch.object(remote_worker, "_ensure_gguf_model", return_value=tmp / "m.gguf"),
                mock.patch.object(remote_worker, "ensure_asr_speech_binary", return_value=tmp / "asr_speech"),
                mock.patch.object(remote_worker, "ensure_haas_model", return_value=tmp / "haas.gguf"),
                mock.patch.object(remote_worker, "ensure_janome_installed", return_value=False),
                mock.patch.object(remote_worker, "_prepare_voice_profiles", return_value={}),
                mock.patch.object(remote_worker._ResidentSpeechServer, "start", return_value=False),
                mock.patch.object(asr_qa.ResidentAsrServer, "start", return_value=True),
                mock.patch.object(asr_qa.ResidentAsrServer, "is_alive", return_value=True),
                mock.patch.object(asr_qa.ResidentAsrServer, "transcribe", side_effect=lambda *a, **k: next(asr_outputs)),
                mock.patch.object(remote_worker, "_synthesize_cli", side_effect=fake_cli_synth) as synth_mock,
            ):
                rc = remote_worker.main()
                self.assertEqual(rc, 0)
                self.assertEqual(synth_mock.call_count, 6)  # 2 for t0010 + 4 for t0020
                mf = load_json(manifest_out)
                self.assertEqual(mf["environment"]["asr_qa_model"], "haas.gguf")
                t1, t2 = mf["takes"]
                self.assertEqual(t1["attempts"], 2)
                self.assertTrue(t1["qa"]["passed"])
                self.assertEqual(t2["attempts"], 4)
                self.assertFalse(t2["qa"]["passed"])
                # Attempt 2 of t0020 (global call index 4 -> frames = 44100*5 + 400) must win!
                self.assertEqual(t2["frames"], 44100 * 5 + 400)
                self.assertEqual(len(mf["warnings"]), 1)
                self.assertEqual(mf["warnings"][0]["code"], "W_ASR_QA_MISMATCH")
                self.assertEqual(mf["warnings"][0]["segment_id"], "t0020")

                # Resume with strict=False reuses both takes (0 synthesis calls) and restores W_ASR_QA_MISMATCH!
                atomic_json(plan_file, plan)
                synth_mock.reset_mock()
                rc_resume = remote_worker.main()
                self.assertEqual(rc_resume, 0)
                self.assertEqual(synth_mock.call_count, 0)
                mf_resume = load_json(manifest_out)
                self.assertEqual(mf_resume["warnings"][0]["code"], "W_ASR_QA_MISMATCH")

            # Re-running with strict=True reuses passing t0010, re-synthesizes failed t0020, and fails the job if still unpassing!
            strict_plan = build_plan(
                scenario,
                {**settings, "qaOptions": {"enabled": True, "maxAttempts": 2, "strict": True}},
            )
            atomic_json(plan_file, strict_plan)
            strict_asr = iter(["マドノソト", "マドノソト"])
            with (
                mock.patch.dict(os.environ, env_vars, clear=False),
                mock.patch.object(remote_worker, "_ensure_speech_binary", return_value=tmp / "speech"),
                mock.patch.object(remote_worker, "_ensure_gguf_model", return_value=tmp / "m.gguf"),
                mock.patch.object(remote_worker, "ensure_asr_speech_binary", return_value=tmp / "asr_speech"),
                mock.patch.object(remote_worker, "ensure_haas_model", return_value=tmp / "haas.gguf"),
                mock.patch.object(remote_worker, "ensure_janome_installed", return_value=False),
                mock.patch.object(remote_worker, "_prepare_voice_profiles", return_value={}),
                mock.patch.object(remote_worker._ResidentSpeechServer, "start", return_value=False),
                mock.patch.object(asr_qa.ResidentAsrServer, "start", return_value=True),
                mock.patch.object(asr_qa.ResidentAsrServer, "is_alive", return_value=True),
                mock.patch.object(asr_qa.ResidentAsrServer, "transcribe", side_effect=lambda *a, **k: next(strict_asr)),
                mock.patch.object(remote_worker, "_synthesize_cli", side_effect=fake_cli_synth) as synth_strict,
            ):
                rc_strict = remote_worker.main()
                self.assertEqual(rc_strict, 1)
                self.assertEqual(synth_strict.call_count, 2)  # t0010 reused (0) + t0020 retried 2 times (2)
                mf_strict = load_json(manifest_out)
                self.assertEqual(mf_strict["status"], "failed")
                self.assertIn("ASR QA", mf_strict["errors"][0]["error"])

    def test_resident_asr_server_multipart_and_cli_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wav_p = tmp / "u.wav"
            _make_wav(wav_p, frames=4410, sr=44100)
            body, ctype = asr_qa._encode_multipart_wav(wav_p)
            self.assertIn("multipart/form-data; boundary=", ctype)
            self.assertIn(b'name="response_format"', body)
            self.assertIn(b'name="file"; filename="u.wav"', body)

            srv = asr_qa.ResidentAsrServer(tmp / "speech", tmp / "haas.gguf", "cpu", tmp / "asr.log")
            srv.proc = mock.Mock()
            srv.proc.poll.return_value = None

            class _Resp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return json.dumps({"text": "窓の外では冷たい雨が降っていた。"}, ensure_ascii=False).encode("utf-8")

            with mock.patch("urllib.request.urlopen", return_value=_Resp()):
                txt = srv.transcribe(wav_p, lambda cap: cap)
            self.assertEqual(txt, "窓の外では冷たい雨が降っていた。")

            # CLI fallback
            fake_cp = subprocess.CompletedProcess(["speech"], 0, stdout="CLI認識結果です。\n", stderr="")
            with mock.patch("subprocess.run", return_value=fake_cp):
                cli_txt = asr_qa.transcribe_cli(tmp / "speech", tmp / "haas.gguf", "cpu", wav_p, lambda cap: cap)
            self.assertEqual(cli_txt, "CLI認識結果です。")

    def test_ensure_haas_model_download_symlink_reuse_and_sha_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cached = tmp / "hf_cache" / "Haas-616M-ja-v1.0-Q8_0.gguf"
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_bytes(b"FAKE_HAAS_GGUF_WEIGHTS")
            good_sha = file_hash(cached)
            rt = tmp / "rt"
            fake_specs = {
                "Q8_0": {
                    "repo": "sakasegawa/Haas-ja-v1.0-GGUF",
                    "gguf_file": "Haas-616M-ja-v1.0-Q8_0.gguf",
                    "gguf_sha256": good_sha,
                }
            }
            fake_hf = mock.Mock()
            fake_hf.hf_hub_download.return_value = str(cached)
            with (
                mock.patch.object(asr_qa, "HAAS_ASR_SPECS", fake_specs),
                mock.patch.dict(sys.modules, {"huggingface_hub": fake_hf}),
            ):
                p1 = asr_qa.ensure_haas_model(rt, "Q8_0")
                self.assertTrue(p1.is_symlink())
                self.assertEqual(p1.read_bytes(), b"FAKE_HAAS_GGUF_WEIGHTS")
                self.assertEqual(fake_hf.hf_hub_download.call_count, 1)

                # Second call reuses verified symlink without re-downloading
                p2 = asr_qa.ensure_haas_model(rt, "Q8_0")
                self.assertEqual(p2, p1)
                self.assertEqual(fake_hf.hf_hub_download.call_count, 1)

            # Corrupted SHA-256 must raise RuntimeError
            bad_specs = {"Q8_0": {**fake_specs["Q8_0"], "gguf_sha256": "0" * 64}}
            with (
                mock.patch.object(asr_qa, "HAAS_ASR_SPECS", bad_specs),
                mock.patch.dict(sys.modules, {"huggingface_hub": fake_hf}),
            ):
                with self.assertRaisesRegex(RuntimeError, "SHA256"):
                    asr_qa.ensure_haas_model(tmp / "rt_bad", "Q8_0")

            # Also verify portable CPU speech binary download, SHA-256 check, extraction, and cache reuse
            import zipfile

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("speech-0.11.2/speech", b"#!/bin/sh\necho ok\n")
                zf.writestr("speech-0.11.2/libspeech.so", b"ELF_FAKE")
            zip_bytes = zip_buf.getvalue()
            zip_file = tmp / "cpu.zip"
            zip_file.write_bytes(zip_bytes)
            zip_sha = file_hash(zip_file)

            class _ZipResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self):
                    return zip_bytes

            with (
                mock.patch.object(asr_qa, "ASR_SPEECH_CPU_ZIP_SHA256", zip_sha),
                mock.patch("urllib.request.urlopen", return_value=_ZipResp()) as dl_mock,
            ):
                b1 = asr_qa.ensure_asr_speech_binary(rt, lambda cap: cap)
                self.assertTrue(b1.is_file())
                self.assertTrue((b1.parent / "libspeech.so").is_file())
                self.assertEqual(dl_mock.call_count, 1)
                b2 = asr_qa.ensure_asr_speech_binary(rt, lambda cap: cap)
                self.assertEqual(b2, b1)
                self.assertEqual(dl_mock.call_count, 1)


class TestProductionReportImprovements(unittest.TestCase):
    def test_mid_utterance_inline_tag_warning(self):
        base = {
            "schema_version": 2,
            "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
            "segments": [
                {
                    "id": "t0010",
                    "speaker_id": "narrator",
                    "text": "ねえ、少しだけ声を落として、今の話を続けよう。",
                    "tts_text": "[耳元で][囁き]ねえ、少しだけ声を落として、今の話を続けよう。",
                },
                {
                    "id": "t0020",
                    "speaker_id": "narrator",
                    "text": "前半のセリフ。後半のセリフ。",
                    "tts_text": "[耳元で][囁き]前半のセリフ。[吐息]後半のセリフ。",
                },
            ],
        }
        plan = build_plan(base, {"ttsEngine": "drama3"})
        mid_warns = [d for d in plan["diagnostics"] if d["code"] == "W_MID_UTTERANCE_INLINE_TAG"]
        self.assertEqual(len(mid_warns), 1)
        self.assertEqual(mid_warns[0]["segment_id"], "t0020")
        self.assertIn("[吐息]", mid_warns[0]["message"])

    def test_colab_exec_disconnect_hang_retry_and_skip_voice_upload(self):
        # 1. Pre-start WebSocket disconnect hang is killed and retried automatically
        py = sys.executable
        hang_script = (
            "import sys, time; "
            "sys.stderr.write('RuntimeError: Connection was lost.\\n'); sys.stderr.flush(); "
            "time.sleep(30)"
        )
        ok_script = "import sys; print('PROGRESS started'); print('YOMIBUTA_STATUS complete'); sys.exit(0)"
        mid_hang_script = (
            "import sys, time; "
            "print('PROGRESS [1/2] Synthesizing t0010...', flush=True); "
            "sys.stderr.write('RuntimeError: Connection was lost.\\n'); sys.stderr.flush(); "
            "time.sleep(30)"
        )
        calls = {"n": 0}
        real_popen = subprocess.Popen

        def fake_popen_prestart(_cmd, **kwargs):
            calls["n"] += 1
            code = hang_script if calls["n"] == 1 else ok_script
            return real_popen([py, "-c", code], **kwargs)

        with (
            mock.patch.object(yomibuta_generate.subprocess, "Popen", side_effect=fake_popen_prestart),
            mock.patch.object(yomibuta_generate.time, "sleep", return_value=None),
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            res = yomibuta_generate._run_colab_exec_monitored(["colab", "exec"], check=False, timeout=20, max_retries=2)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(calls["n"], 2)

        # 2. Mid-run disconnect kills hung process WITHOUT blindly retrying
        mid_calls = {"n": 0}

        def fake_popen_mid(_cmd, **kwargs):
            mid_calls["n"] += 1
            return real_popen([py, "-c", mid_hang_script], **kwargs)

        with (
            mock.patch.object(yomibuta_generate.subprocess, "Popen", side_effect=fake_popen_mid),
            mock.patch.object(yomibuta_generate.time, "sleep", return_value=None),
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            res_mid = yomibuta_generate._run_colab_exec_monitored(["colab", "exec"], check=False, timeout=20, max_retries=2)
        self.assertNotEqual(res_mid.returncode, 0)
        self.assertEqual(mid_calls["n"], 1)

        # 3. --skip-voice-upload skips reference WAV uploads on speech_cpp_gguf and rejects official backend
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ref_wav = tmp / "ref.wav"
            _make_wav(ref_wav, frames=4410, sr=44100)
            sc = tmp / "sc.json"
            st_gguf = tmp / "st_gguf.json"
            st_off = tmp / "st_off.json"
            atomic_json(
                sc,
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [{"id": "t0010", "speaker_id": "narrator", "text": "テスト発話です。"}],
                },
            )
            voices_cfg = {"narrator": [{"wav": "ref.wav", "transcript": "参照テキストです。"}]}
            atomic_json(st_gguf, {"ttsEngine": "drama3", "backend": "speech_cpp_gguf", "voiceMode": "clone", "voices": voices_cfg})
            atomic_json(st_off, {"ttsEngine": "drama3", "backend": "official", "voiceMode": "clone", "voices": voices_cfg})

            with mock.patch("sys.stderr", io.StringIO()):
                rc_bad = yomibuta_generate.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st_off),
                        "--session", "s1",
                        "--job", "j1",
                        "--out", str(tmp / "o_bad"),
                        "--skip-voice-upload",
                    ]
                )
            self.assertEqual(rc_bad, 2)

            uploaded: list[str] = []

            def fake_up(_sess, _local, remote_target, _work):
                uploaded.append(remote_target)
                return 0

            def fake_colab(args, *, check=True, timeout=None):
                if args[0] == "exec":
                    return subprocess.CompletedProcess(["colab", *args], 1)
                if args[0] == "download":
                    mf_p = Path(args[4])
                    inv = load_json(mf_p.parent / "invocation.json")
                    atomic_json(
                        mf_p,
                        {
                            "contract": CONTRACT,
                            "job_id": inv["job"],
                            "nonce": inv["nonce"],
                            "plan_signature": inv["plan_signature"],
                            "status": "failed",
                            "warnings": [],
                        },
                    )
                return subprocess.CompletedProcess(["colab", *args], 0)

            with (
                mock.patch("shutil.which", return_value="/usr/bin/colab"),
                mock.patch.object(yomibuta_generate, "_upload_file_or_chunked", side_effect=fake_up),
                mock.patch.object(yomibuta_generate, "_run_colab", side_effect=fake_colab),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                yomibuta_generate.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st_gguf),
                        "--session", "s1",
                        "--job", "j2",
                        "--out", str(tmp / "o_skip"),
                        "--skip-binary-upload",
                        "--skip-voice-upload",
                    ]
                )
            self.assertFalse(any("_voice_" in u for u in uploaded))

        # 4. _detect_gpu_name helper parses nvidia-smi output
        fake_smi = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="Tesla T4, 15360 MiB\n", stderr="")
        with mock.patch("subprocess.run", return_value=fake_smi):
            self.assertEqual(remote_worker._detect_gpu_name(), "Tesla T4, 15360 MiB")

    def test_yomibuta_merge_best_and_latest_policies_and_missing_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc = tmp / "scenario.json"
            st = tmp / "settings.json"
            atomic_json(
                sc,
                {
                    "schema_version": 2,
                    "speakers": {"narrator": {"name": "語り手", "kind": "narrator"}},
                    "segments": [
                        {"id": "t0010", "speaker_id": "narrator", "text": "第一の発話です。", "pause_after_ms": 300},
                        {"id": "t0020", "speaker_id": "narrator", "text": "第二の発話です。", "pause_after_ms": 500},
                        {"id": "t0030", "speaker_id": "narrator", "text": "第三の発話です。", "pause_after_ms": 200},
                    ],
                },
            )
            atomic_json(st, {"ttsEngine": "drama3", "backend": "speech_cpp_gguf", "quant": "IQ3_XXS", "voiceMode": "design"})

            def _make_run(name: str, items: list[tuple[str, int, dict]]) -> Path:
                rdir = tmp / name
                rdir.mkdir()
                takes_meta = []
                with zipfile.ZipFile(rdir / "segments.zip", "w") as zf:
                    for sid, frames, qa_dict in items:
                        fname = f"{sid}_{name}.wav"
                        w = tmp / f"_src_{name}_{sid}.wav"
                        _make_wav(w, frames=frames, sr=44100)
                        wi = wav_info(w)
                        zf.write(w, f"audio/{fname}")
                        takes_meta.append(
                            {
                                "segment_id": sid,
                                "filename": fname,
                                "pause_after_ms": 280,
                                "early_eos_suspected": False,
                                "max_seconds_truncated": False,
                                "min_expected_sec": 0.5,
                                "qa": qa_dict,
                                **wi,
                            }
                        )
                atomic_json(
                    rdir / "manifest.json",
                    {"contract": CONTRACT, "job_id": name, "status": "complete", "takes": takes_meta, "warnings": []},
                )
                return rdir

            import zipfile

            # ch01: t0010 passes, t0020 fails (tail_drop)
            # ch02: t0030 passes
            # retry01: t0020 passes, t0010 regressed (high_cer)
            ch01 = _make_run(
                "ch01",
                [
                    ("t0010", 44100, {"passed": True, "reading_cer": 0.0, "flags": [], "asr_text": "ダイイチ"}),
                    ("t0020", 22050, {"passed": False, "reading_cer": 0.6, "flags": ["tail_drop"], "asr_text": "ダイ"}),
                ],
            )
            ch02 = _make_run(
                "ch02",
                [("t0030", 44100, {"passed": True, "reading_cer": 0.0, "flags": [], "asr_text": "ダイサン"})],
            )
            retry01 = _make_run(
                "retry01",
                [
                    ("t0010", 44100, {"passed": False, "reading_cer": 0.5, "flags": ["high_cer"], "asr_text": "チガウ"}),
                    ("t0020", 44100, {"passed": True, "reading_cer": 0.0, "flags": [], "asr_text": "ダイニ"}),
                ],
            )

            # 1. Missing segment fails without --allow-missing
            with mock.patch("sys.stderr", io.StringIO()):
                rc_miss = yomibuta_merge.main(
                    ["--scenario", str(sc), "--settings", str(st), "--runs", str(ch01), "--out", str(tmp / "m_miss")]
                )
            self.assertEqual(rc_miss, 1)

            # 2. --policy best picks ch01/t0010, retry01/t0020, ch02/t0030 -> 0 warnings!
            out_best = tmp / "merged_best"
            with mock.patch("sys.stdout", io.StringIO()):
                rc_best = yomibuta_merge.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st),
                        "--runs", str(ch01), str(ch02), str(retry01),
                        "--out", str(out_best),
                        "--policy", "best",
                    ]
                )
            self.assertEqual(rc_best, 0)
            mf_best = load_json(out_best / "manifest.json")
            self.assertEqual([t["source_run_name"] for t in mf_best["takes"]], ["ch01", "retry01", "ch02"])
            self.assertEqual([t["pause_after_ms"] for t in mf_best["takes"]], [300, 500, 200])
            self.assertEqual(mf_best["warnings"], [])
            self.assertTrue((out_best / "result.wav").is_file())
            self.assertTrue((out_best / "segments.zip").is_file())
            self.assertTrue((out_best / "plan.json").is_file())

            # 3. --policy latest picks retry01/t0010 and restores W_ASR_QA_MISMATCH
            out_latest = tmp / "merged_latest"
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc_lat = yomibuta_merge.main(
                    [
                        "--scenario", str(sc),
                        "--settings", str(st),
                        "--runs", str(ch01), str(ch02), str(retry01),
                        "--out", str(out_latest),
                        "--policy", "latest",
                    ]
                )
            self.assertEqual(rc_lat, 0)
            mf_lat = load_json(out_latest / "manifest.json")
            self.assertEqual([t["source_run_name"] for t in mf_lat["takes"]], ["retry01", "retry01", "ch02"])
            self.assertEqual(mf_lat["warnings"][0]["code"], "W_ASR_QA_MISMATCH")
            self.assertEqual(mf_lat["warnings"][0]["segment_id"], "t0010")

    def test_asmr_filler_relaxation_and_tail_drop_auto_repair(self):
        # 1. strip_asmr_fillers removes standalone breath/lip fillers without corrupting real lexical words
        self.assertEqual(
            asr_qa.strip_asmr_fillers("んっ、ふぁっ、はぁっ……あんしんして、ふあんはないよ。"),
            "、、……あんしんして、ふあんはないよ。",
        )

        # 2. asmr_relax=True passes skipped or misheard breath fillers while still catching real tail_drop
        exp_text = "んっ、ふぁっ、はぁっ……みみたぶ、びくってしたね。"
        ev_strict = asr_qa.evaluate_qa(exp_text, "ミミタブビクッテシタネ", asmr_relax=False, use_janome=False)
        self.assertIn("head_drop", ev_strict["flags"])

        ev_skip = asr_qa.evaluate_qa(exp_text, "ミミタブビクッテシタネ", asmr_relax=True, use_janome=False)
        self.assertTrue(ev_skip["passed"])
        self.assertEqual(ev_skip["reading_cer"], 0.0)

        ev_misheard = asr_qa.evaluate_qa(exp_text, "コホンミミタブビクッテシタネ", asmr_relax=True, use_janome=False)
        self.assertTrue(ev_misheard["passed"])
        self.assertEqual(ev_misheard["reading_cer"], 0.0)

        ev_real_td = asr_qa.evaluate_qa(exp_text, "ミミタブ", asmr_relax=True, use_janome=False)
        self.assertIn("tail_drop", ev_real_td["flags"])

        # 3. strip_mid_utterance_inline_tags keeps leading caption/tags and trailing tags, strips only mid tags
        from yomibuta_cli.drama3_tags import strip_mid_utterance_inline_tags

        self.assertEqual(
            strip_mid_utterance_inline_tags("[落ち着いた女性] [耳元で][囁き]前半です。[優しく]後半です。[吐息]"),
            "[落ち着いた女性] [耳元で][囁き]前半です。後半です。[吐息]",
        )

        # 4. _run_utterance_with_retries activates autoRepairTailDrop on attempt 3 after 2 consecutive tail_drops
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            row = {
                "segment_id": "t0020",
                "fingerprint": "abcdef1234567890",
                "pause_after_ms": 400,
                "spoken_chars": 22,
                "qa_expected_text": "マドノソトデワツメタイアメガフリツズイテイタ",
                "qa_inline_tags": ["[耳元で]", "[囁き]", "[吐息]"],
                "request": {
                    "prompt": "[耳元で][囁き]マドノソトデワ。[吐息]ツメタイアメガフリツズイテイタ。",
                    "spoken_text": "[耳元で][囁き]マドノソトデワ。[吐息]ツメタイアメガフリツズイテイタ。",
                    "caption": "",
                    "voice_profile": "none",
                    "seed": 42,
                },
            }
            seen_hints: list[dict | None] = []

            def fake_attempt(_attempt, _seed, tmp_wav, repair_hint=None):
                seen_hints.append(repair_hint)
                _make_wav(tmp_wav, frames=44100 * 4, sr=44100)
                return "serve", False

            fake_asr = mock.Mock()
            fake_asr.inspect_wav.side_effect = [
                {"passed": False, "asr_text": "マドノソトデワ", "reading_cer": 0.68, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": False, "asr_text": "マドノソトデワ", "reading_cer": 0.68, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": True, "asr_text": "マドノソトデワツメタイアメガフリツズイテイタ", "reading_cer": 0.0, "flags": [], "asr_elapsed_sec": 0.1},
            ]
            qa_opts = {**asr_qa.DEFAULT_QA_OPTIONS, "enabled": True, "autoRepairTailDrop": True, "maxAttempts": 4}
            rec, warns = remote_worker._run_utterance_with_retries(
                idx=1,
                total=1,
                row=row,
                audio_dir=tmp,
                sample_rate=44100,
                max_seconds=47.55,
                attempt_fn=fake_attempt,
                asr_session=fake_asr,
                qa_opts=qa_opts,
                deadline=remote_worker.time.monotonic() + 60.0,
            )
            self.assertEqual(len(seen_hints), 3)
            self.assertIsNone(seen_hints[0])
            self.assertIsNone(seen_hints[1])
            self.assertIsNotNone(seen_hints[2])
            self.assertTrue(seen_hints[2]["stripped_mid_tags"])
            self.assertNotIn("[吐息]", seen_hints[2]["prompt"])
            self.assertTrue(seen_hints[2]["prompt"].startswith("[耳元で][囁き]"))
            self.assertEqual(seen_hints[2]["max_pause_frames"], 54)
            self.assertTrue(rec["qa"]["passed"])
            self.assertTrue(rec["qa"]["auto_repaired_tail_drop"])
            self.assertEqual(warns, [])


class TestReleaseDownloadAndLlamaCppBackend(unittest.TestCase):
    def test_ensure_speech_binary_downloads_from_release_and_verifies_sha256(self) -> None:
        import gzip
        import hashlib

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            runtime_root = tmp / "runtime"
            bin_gz_path = tmp / "speech.gz"
            payload = b"#!/bin/sh\necho fake-speech\n"
            gz_bytes = gzip.compress(payload)
            gz_sha = hashlib.sha256(gz_bytes).hexdigest()

            def fake_dl_bad(_url, dest, _timeout, deadline=None):
                Path(dest).write_bytes(gzip.compress(b"corrupted"))

            with mock.patch.object(remote_worker, "PREBUILT_BINARY_SHA256", gz_sha):
                with mock.patch.object(remote_worker, "_download_url_to_file", side_effect=fake_dl_bad):
                    with self.assertRaises(RuntimeError) as ctx:
                        remote_worker._ensure_speech_binary(runtime_root, bin_gz_path, 0)
                    self.assertIn("SHA256", str(ctx.exception))
                    self.assertFalse(bin_gz_path.exists())

                dl_calls: list[str] = []

                def fake_dl_ok(url, dest, _timeout, deadline=None):
                    dl_calls.append(url)
                    Path(dest).write_bytes(gz_bytes)

                with mock.patch.object(remote_worker, "_download_url_to_file", side_effect=fake_dl_ok):
                    exe = remote_worker._ensure_speech_binary(runtime_root, bin_gz_path, 0)
                    self.assertTrue(exe.is_file())
                    self.assertEqual(exe.read_bytes(), payload)
                    self.assertEqual(len(dl_calls), 1)
                    # Second call reuses cached unpacked binary without re-downloading
                    exe2 = remote_worker._ensure_speech_binary(runtime_root, bin_gz_path, 0)
                    self.assertEqual(exe2, exe)
                    self.assertEqual(len(dl_calls), 1)

    def test_llama_cpp_gguf_plan_validation_and_clone_rejection(self) -> None:
        scenario = {
            "schema_version": 2,
            "speakers": {"alice": {"name": "アリス", "kind": "character", "voice_caption": "落ち着いた声"}},
            "segments": [{"id": "s0010", "speaker_id": "alice", "text": "ご主人様、おはようございます。"}],
        }
        # Defaults to quant="Q4_K_M" and voiceMode="design"
        plan = build_plan(scenario, {"backend": "llama_cpp_gguf", "voiceMode": "design"})
        self.assertEqual(plan["settings"]["backend"], "llama_cpp_gguf")
        self.assertEqual(plan["settings"]["quant"], "Q4_K_M")
        self.assertEqual(plan["settings"]["engineOptions"]["moe_cache_mib"], 10240)
        self.assertIsNone(plan["settings"]["engineOptions"]["ncmoe"])

        # Rejects voiceMode="clone" cleanly on CPU
        with self.assertRaises(PlanError) as ctx:
            build_plan(scenario, {"backend": "llama_cpp_gguf", "voiceMode": "clone"})
        self.assertIn("voiceMode='design'", str(ctx.exception))

        # Rejects out-of-range moe_cache_mib / ncmoe
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"moe_cache_mib": -1}})
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"ncmoe": 99}})

        # Rejects moe_cache_mib / ncmoe (including null) on non-llama_cpp_gguf backends
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "speech_cpp_gguf", "engineOptions": {"moe_cache_mib": 8192}})
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "speech_cpp_gguf", "engineOptions": {"ncmoe": None}})
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "official", "engineOptions": {"ncmoe": 20}})

        # Rejects speech.cpp / official-only overrides on llama_cpp_gguf
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"experts_on_cpu": True}})
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"max_pause_frames": 60}})
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"ncmoe": 20, "moe_cache_mib": 8192}})

        # Round-trip `plan["settings"]` back into `build_plan()` across all 3 backends + ncmoe mode
        for st_in in (
            {"backend": "speech_cpp_gguf", "voiceMode": "design"},
            {"backend": "llama_cpp_gguf", "voiceMode": "design"},
            {"backend": "llama_cpp_gguf", "voiceMode": "design", "engineOptions": {"ncmoe": 20}},
            {"backend": "official", "voiceMode": "design"},
        ):
            p1 = build_plan(scenario, st_in)
            p2 = build_plan(scenario, p1["settings"])
            self.assertEqual(p1["plan_signature"], p2["plan_signature"])

        # Float vs int JSON representation produces identical plan_signature
        p_int = build_plan(
            scenario,
            {"backend": "llama_cpp_gguf", "pause": 1, "engineOptions": {"temperature": 1, "top_p": 1, "max_seconds": 10}},
        )
        p_flt = build_plan(
            scenario,
            {"backend": "llama_cpp_gguf", "pause": 1.0, "engineOptions": {"temperature": 1.0, "top_p": 1.0, "max_seconds": 10.0}},
        )
        self.assertEqual(p_int["plan_signature"], p_flt["plan_signature"])

        # Allows repetition_penalty on llama_cpp_gguf, rejects on speech_cpp_gguf
        plan_rp = build_plan(scenario, {"backend": "llama_cpp_gguf", "engineOptions": {"repetition_penalty": 1.15}})
        self.assertEqual(plan_rp["settings"]["engineOptions"]["repetition_penalty"], 1.15)
        with self.assertRaises(PlanError):
            build_plan(scenario, {"backend": "speech_cpp_gguf", "engineOptions": {"repetition_penalty": 1.15}})

    def test_llama_cpp_server_cmd_and_synthesize_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            eo = {
                "temperature": 0.8,
                "top_p": 0.85,
                "top_k": 30,
                "max_seconds": 47.55,
                "moe_cache_mib": 10240,
                "ncmoe": None,
                "repetition_penalty": 1.1,
            }
            srv = remote_worker._LlamaCppServer(
                tmp / "llama-server",
                tmp / "model.gguf",
                tmp / "mmproj.gguf",
                eo=eo,
                log_path=tmp / "srv.log",
            )
            cmd = srv.build_cmd(8099)
            self.assertIn("--load-mode", cmd)
            self.assertIn("--cpu-moe", cmd)
            self.assertIn("--moe-cache-mib", cmd)
            self.assertIn("10240", cmd)
            self.assertNotIn("-ncmoe", cmd)
            # Server seed must be -1 so per-request retry seeds control RNG without sticky server seed
            seed_idx = cmd.index("--seed")
            self.assertEqual(cmd[seed_idx + 1], "-1")
            # 47.55s * (44100 / 2048) = 1023.896 -> ceil = 1024 frames (exact Drama-3 codec rate)
            npred_idx = cmd.index("--n-predict")
            self.assertEqual(cmd[npred_idx + 1], "1024")

            # Short max_seconds=1.0 -> 22 frames (not clamped to 64); max_seconds=95.10 -> bounded at 2048
            srv_short = remote_worker._LlamaCppServer(tmp / "l", tmp / "m", tmp / "mm", eo={**eo, "max_seconds": 1.0}, log_path=tmp / "s.log")
            self.assertEqual(srv_short._max_frames(), 22)
            srv_max = remote_worker._LlamaCppServer(tmp / "l", tmp / "m", tmp / "mm", eo={**eo, "max_seconds": 95.1089}, log_path=tmp / "s.log")
            self.assertEqual(srv_max._max_frames(), 2048)

            # Explicit ncmoe replaces --cpu-moe / --moe-cache-mib
            srv_nc = remote_worker._LlamaCppServer(
                tmp / "llama-server",
                tmp / "model.gguf",
                tmp / "mmproj.gguf",
                eo={**eo, "ncmoe": 20},
                log_path=tmp / "srv2.log",
            )
            cmd_nc = srv_nc.build_cmd(8099)
            self.assertIn("-ncmoe", cmd_nc)
            self.assertIn("20", cmd_nc)
            self.assertNotIn("--cpu-moe", cmd_nc)

            # Verify synthesize prepends <|speaker:0|>, XOR-folds 53-bit seeds without high-bit collision, and forwards caps
            captured: list[dict] = []
            wav_sample = tmp / "sample.wav"
            _make_wav(wav_sample, frames=4410, sr=44100)
            wav_bytes = wav_sample.read_bytes()

            class _FakeResp:
                status = 200
                def read(self):
                    return wav_bytes
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            def fake_urlopen(req, timeout=None):
                captured.append(json.loads(req.data.decode("utf-8")))
                return _FakeResp()

            out_wav = tmp / "out.wav"
            big_seed = 9007199254740991  # 2^53 - 1
            with mock.patch.object(srv, "is_alive", return_value=True):
                with mock.patch.object(remote_worker.urllib.request, "urlopen", side_effect=fake_urlopen):
                    ok = srv.synthesize("[落ち着いた声] こんにちは", out_wav, big_seed, remote_worker.time.monotonic() + 60.0)
                    srv.synthesize("[落ち着いた声] こんにちは", out_wav, 1, remote_worker.time.monotonic() + 60.0)
                    srv.synthesize("[落ち着いた声] こんにちは", out_wav, 1 + (1 << 31), remote_worker.time.monotonic() + 60.0)
            self.assertTrue(ok)
            self.assertEqual(captured[0]["input"], "<|speaker:0|>[落ち着いた声] こんにちは")
            self.assertEqual(captured[0]["response_format"], "wav")
            self.assertEqual(captured[0]["seed"], (big_seed ^ (big_seed >> 31)) & 0x7FFFFFFF)
            self.assertGreaterEqual(captured[0]["seed"], 0)
            self.assertNotEqual(captured[1]["seed"], captured[2]["seed"])
            self.assertEqual(captured[0]["max_frames"], 1024)
            self.assertEqual(captured[0]["repetition_penalty"], 1.1)
            self.assertEqual(out_wav.read_bytes(), wav_bytes)

    def test_llama_cpp_gpu_preflight_guards_host_and_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sc = tmp / "sc.json"
            st = tmp / "st.json"
            sc.write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "speakers": {"alice": {"name": "アリス", "voice_caption": "落ち着いた声"}},
                        "segments": [{"id": "s1", "speaker_id": "alice", "text": "テストです。"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            st.write_text(
                json.dumps({"ttsEngine": "drama3", "backend": "llama_cpp_gguf", "voiceMode": "design"}, ensure_ascii=False),
                encoding="utf-8",
            )
            # Host CLI rejects `--new` with default `--gpu T4` or `--gpu A10G` on llama_cpp_gguf (exit code 2)
            rc = yomibuta_generate.main(
                ["--scenario", str(sc), "--settings", str(st), "--session", "s1", "--job", "j1", "--out", str(tmp / "out1"), "--new"]
            )
            self.assertEqual(rc, 2)
            rc_a10g = yomibuta_generate.main(
                ["--scenario", str(sc), "--settings", str(st), "--session", "s1", "--job", "j1", "--out", str(tmp / "out2"), "--new", "--gpu", "A10G"]
            )
            self.assertEqual(rc_a10g, 2)

        # Worker pre-flight check rejects CPU-only runtime, T4 (sm_75), A10G (sm_86), and <20GB VRAM; accepts A100 & L4
        cpu_out = subprocess.CompletedProcess(["nvidia-smi"], 9, stdout="", stderr="NVIDIA-SMI has failed")
        with mock.patch.object(remote_worker.subprocess, "run", return_value=cpu_out):
            with self.assertRaises(RuntimeError) as ctx_cpu:
                remote_worker._check_llama_gpu_compat()
            self.assertIn("GPU", str(ctx_cpu.exception))

        t4_out = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="15360, 7.5\n", stderr="")
        with mock.patch.object(remote_worker.subprocess, "run", return_value=t4_out):
            with self.assertRaises(RuntimeError) as ctx:
                remote_worker._check_llama_gpu_compat()
            self.assertIn("sm_75", str(ctx.exception))

        sm86_out = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="24576, 8.6\n", stderr="")
        with mock.patch.object(remote_worker.subprocess, "run", return_value=sm86_out):
            with self.assertRaises(RuntimeError) as ctx86:
                remote_worker._check_llama_gpu_compat()
            self.assertIn("sm_86", str(ctx86.exception))

        small_ada_out = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="16380, 8.9\n", stderr="")
        with mock.patch.object(remote_worker.subprocess, "run", return_value=small_ada_out):
            with self.assertRaises(RuntimeError) as ctx2:
                remote_worker._check_llama_gpu_compat()
            self.assertIn("VRAM", str(ctx2.exception))

        for ok_stdout in ("23034, 8.9\n", "40960, 8.0\n"):
            ok_out = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout=ok_stdout, stderr="")
            with mock.patch.object(remote_worker.subprocess, "run", return_value=ok_out):
                remote_worker._check_llama_gpu_compat()

    def test_long_caption_tail_drop_repair_and_atomic_chunk_reassembly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1. Atomic chunk reassembly leaves target untouched if a chunk is missing
            target = tmp / "speech.gz"
            (tmp / "speech.gz.part00").write_bytes(b"hello")
            with self.assertRaises(RuntimeError):
                remote_worker._reassemble_if_chunked(target, 2)
            self.assertFalse(target.exists())

            # 2. >120-char VoiceDesign caption preserves leading utterance tags `[耳元で][囁き]` while stripping mid `[吐息]`
            long_caption = "落ち着いた明瞭な声の成人女性。やや低めで、ゆったりと丁寧に話す。" * 6  # > 180 chars
            spoken = "[耳元で][囁き]窓の外では……[吐息]冷たい雨が降り続いていた。"
            row = {
                "segment_id": "s01",
                "fingerprint": "abcdef1234567890",
                "pause_after_ms": 300,
                "spoken_chars": 20,
                "qa_expected_text": "窓の外では冷たい雨が降り続いていた。",
                "qa_inline_tags": ["耳元で", "囁き", "吐息"],
                "request": {
                    "prompt": f"[{long_caption}] {spoken}",
                    "spoken_text": spoken,
                    "caption": long_caption,
                    "voice_profile": "none",
                    "seed": 42,
                },
            }
            seen_hints: list[dict | None] = []

            def fake_attempt(_attempt, _seed, tmp_wav, repair_hint=None):
                seen_hints.append(repair_hint)
                _make_wav(tmp_wav, frames=44100 * 4, sr=44100)
                return "llama_server", False

            fake_asr = mock.Mock()
            fake_asr.inspect_wav.side_effect = [
                {"passed": False, "asr_text": "マドノソト", "reading_cer": 0.7, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": False, "asr_text": "マドノソト", "reading_cer": 0.7, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": True, "asr_text": "マドノソトデワツメタイアメガフリツズイテイタ", "reading_cer": 0.0, "flags": [], "asr_elapsed_sec": 0.1},
            ]
            qa_opts = {**asr_qa.DEFAULT_QA_OPTIONS, "enabled": True, "autoRepairTailDrop": True, "maxAttempts": 4}
            rec, _ = remote_worker._run_utterance_with_retries(
                idx=1,
                total=1,
                row=row,
                audio_dir=tmp,
                sample_rate=44100,
                max_seconds=47.55,
                attempt_fn=fake_attempt,
                asr_session=fake_asr,
                qa_opts=qa_opts,
                deadline=remote_worker.time.monotonic() + 60.0,
                supports_pause_clamp=False,
            )
            self.assertIsNotNone(seen_hints[2])
            self.assertIn("[耳元で][囁き]窓の外では", seen_hints[2]["prompt"])
            self.assertNotIn("[吐息]", seen_hints[2]["prompt"])
            self.assertNotIn("max_pause_frames", seen_hints[2])
            self.assertTrue(rec["qa"]["auto_repaired_tail_drop"])

            # 3. When there are NO mid-utterance tags and `supports_pause_clamp=False`, no bogus repair_hint is emitted
            clean_spoken = "[耳元で][囁き]窓の外では冷たい雨が降り続いていた。"
            row_no_mid = {
                **row,
                "segment_id": "s02",
                "request": {**row["request"], "prompt": f"[{long_caption}] {clean_spoken}", "spoken_text": clean_spoken},
            }
            seen_hints2: list[dict | None] = []
            fake_asr.inspect_wav.side_effect = [
                {"passed": False, "asr_text": "マドノソト", "reading_cer": 0.7, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": False, "asr_text": "マドノソト", "reading_cer": 0.7, "flags": ["tail_drop", "high_cer"], "asr_elapsed_sec": 0.1},
                {"passed": True, "asr_text": "マドノソトデワツメタイアメガフリツズイテイタ", "reading_cer": 0.0, "flags": [], "asr_elapsed_sec": 0.1},
            ]
            rec2, _ = remote_worker._run_utterance_with_retries(
                idx=1,
                total=1,
                row=row_no_mid,
                audio_dir=tmp,
                sample_rate=44100,
                max_seconds=47.55,
                attempt_fn=lambda _a, _s, w, repair_hint=None: (seen_hints2.append(repair_hint), _make_wav(w, frames=44100 * 4, sr=44100), ("llama_server", False))[2],
                asr_session=fake_asr,
                qa_opts=qa_opts,
                deadline=remote_worker.time.monotonic() + 60.0,
                supports_pause_clamp=False,
            )
            self.assertEqual(seen_hints2, [None, None, None])
            self.assertNotIn("auto_repaired_tail_drop", rec2["qa"])

            # 4. Voice Kit `--adopt --write-settings --overwrite` onto an existing `llama_cpp_gguf` settings.json produces valid clone settings
            vk_dir = tmp / "vk_out"
            vk_dir.mkdir()
            cand_wav = vk_dir / "cand.wav"
            _make_wav(cand_wav, frames=44100, sr=44100)
            atomic_json(vk_dir / "candidates.json", {"caption": "落ち着いた声", "text": "テスト音声です。", "candidates": [{"seed": 101, "file": "cand.wav"}]})
            existing_st = tmp / "settings.json"
            atomic_json(existing_st, {"backend": "llama_cpp_gguf", "quant": "Q4_K_M", "voiceMode": "design", "engineOptions": {"moe_cache_mib": 10240}})
            import importlib.util
            vk_spec = importlib.util.spec_from_file_location("yomibuta_voice_kit", REPO_ROOT / "voice_kit" / "yomibuta_voice_kit.py")
            vk_mod = importlib.util.module_from_spec(vk_spec)
            vk_spec.loader.exec_module(vk_mod)
            rc_vk = vk_mod.main(
                ["--from-out", str(vk_dir), "--adopt", "101", "--save-to", str(tmp / "ref.wav"), "--write-settings", str(existing_st), "--profile", "alice", "--overwrite"]
            )
            self.assertEqual(rc_vk, 0)
            adopted_plan = build_plan(
                {"schema_version": 2, "speakers": {"alice": {"name": "アリス"}}, "segments": [{"id": "u1", "speaker_id": "alice", "text": "こんにちは。"}]},
                load_json(existing_st),
                base_dir=tmp,
            )
            self.assertEqual(adopted_plan["settings"]["backend"], "speech_cpp_gguf")
            self.assertEqual(adopted_plan["settings"]["voiceMode"], "clone")


if __name__ == "__main__":
    unittest.main()
