"""Comprehensive unit and end-to-end tests for Windows Jianying 6.0.0 `win_engine`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SKILL_ROOT = Path(__file__).resolve().parents[1]
if str(_SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILL_ROOT))

from win_engine import bootstrap_paths, find_repo_root, resolve_jianying_paths
from win_engine.archive_bridge import (
    ArchiveBridgeError,
    build_plan_from_archive,
)
from win_engine.asset_catalog import (
    AssetNotFoundError,
    load_catalog,
    resolve_filter,
    resolve_lut,
    resolve_mix_mode,
    resolve_transition,
    sync_catalog,
)
from win_engine.draft_builder import build_draft, verify_draft
from win_engine.env_fix import (
    check_env_detect_state,
    repair_env_detect_state,
)
from win_engine.ffmpeg_exporter import (
    export_ffmpeg,
    probe_media,
    probe_nvenc_support,
)
from win_engine.plan_schema import (
    PLAN_SCHEMA,
    PlanValidationError,
    from_compiled,
    from_headless_v1,
    validate_plan,
)
from win_engine.ui_exporter import export_draft_via_ui


def _run_ffmpeg_fixture(args: list[str]) -> None:
    """Run an FFmpeg fixture synthesis command and raise clearly on failure."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg fixture generation failed: {proc.stderr}")


def _write_dummy_cube(path: Path) -> Path:
    """Write a minimal valid 2x2x2 3D `.cube` LUT file."""
    cube_text = (
        'TITLE "Test Warm 2x2x2"\n'
        "LUT_3D_SIZE 2\n"
        "0.000000 0.000000 0.000000\n"
        "1.000000 0.050000 0.000000\n"
        "0.000000 1.000000 0.000000\n"
        "1.000000 1.000000 0.000000\n"
        "0.000000 0.000000 0.900000\n"
        "1.000000 0.050000 0.900000\n"
        "0.000000 1.000000 0.900000\n"
        "1.000000 1.000000 0.950000\n"
    )
    path.write_text(cube_text, encoding="utf-8")
    return path


class _MediaFixtureMixin:
    """Shared synthesized FFmpeg media fixtures for `win_engine` tests."""

    _tmp_ctx: tempfile.TemporaryDirectory[str]
    tmp_dir: Path
    clip1: Path
    clip2: Path
    overlay_png: Path
    bgm_wav: Path
    sfx_wav: Path
    dummy_cube: Path

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        bootstrap_paths()
        cls._tmp_ctx = tempfile.TemporaryDirectory(prefix="win_engine_test_media_")
        cls.tmp_dir = Path(cls._tmp_ctx.name)
        cls.clip1 = cls.tmp_dir / "clip1.mp4"
        cls.clip2 = cls.tmp_dir / "clip2.mp4"
        cls.overlay_png = cls.tmp_dir / "overlay.png"
        cls.bgm_wav = cls.tmp_dir / "bgm.wav"
        cls.sfx_wav = cls.tmp_dir / "sfx_bo1.wav"
        cls.dummy_cube = _write_dummy_cube(cls.tmp_dir / "Test_Warm_LUT.cube")

        _run_ffmpeg_fixture(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=640x360:rate=30:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-shortest",
                str(cls.clip1),
            ]
        )
        _run_ffmpeg_fixture(
            [
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:size=640x360:rate=30:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=660:sample_rate=48000:duration=2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-shortest",
                str(cls.clip2),
            ]
        )
        _run_ffmpeg_fixture(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x180:rate=1:duration=1",
                "-frames:v",
                "1",
                str(cls.overlay_png),
            ]
        )
        _run_ffmpeg_fixture(
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=220:sample_rate=48000:duration=4",
                "-c:a",
                "pcm_s16le",
                str(cls.bgm_wav),
            ]
        )
        _run_ffmpeg_fixture(
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=880:sample_rate=48000:duration=0.3",
                "-c:a",
                "pcm_s16le",
                str(cls.sfx_wav),
            ]
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_ctx.cleanup()
        super().tearDownClass()


class TestAssetCatalog(unittest.TestCase):
    """Tests for `win_engine.asset_catalog` discovery and fuzzy resolution."""

    def test_mix_modes_10_entries_and_normal(self) -> None:
        """All 10 MixMode entries resolve accurately and `normal` returns None IDs."""
        cat = sync_catalog(write_cache=False)
        self.assertGreaterEqual(len(cat["mix_modes"]), 10)

        for alias in ("overlay", "over_lay", "疊加", "叠加"):
            mm = resolve_mix_mode(alias, catalog=cat)
            self.assertEqual(mm["effect_id"], "6758324989931295240")
            self.assertEqual(mm["resource_id"], "871340")

        normal = resolve_mix_mode("normal", catalog=cat)
        self.assertEqual(normal["name_id"], "normal")
        self.assertIsNone(normal["effect_id"])
        self.assertIsNone(normal["resource_id"])

        for entry in cat["mix_modes"]:
            resolved = resolve_mix_mode(entry["name_id"], catalog=cat)
            self.assertEqual(resolved["effect_id"], entry["effect_id"])
            self.assertEqual(resolved["resource_id"], entry["resource_id"])

    def test_local_luts_and_partial_query(self) -> None:
        """Local `LutImportCfg.json` exposes 6 LUTs and resolves partial `D-Log M` query."""
        paths = resolve_jianying_paths()
        lut_cfg = Path(paths["lut_import_cfg"])
        if not lut_cfg.is_file():
            self.skipTest(f"Local LutImportCfg.json not present at {lut_cfg}")

        cat = sync_catalog(write_cache=False)
        self.assertEqual(len(cat["luts"]), 6)

        lut = resolve_lut("D-Log M", catalog=cat)
        self.assertIn("D-Log M", lut["name"])
        self.assertTrue(lut["path"].endswith(".cube"))
        self.assertNotIn("\\", lut["path"])
        self.assertTrue(Path(lut["path"]).is_file())

    def test_isolated_lut_import_cfg_parsing(self) -> None:
        """Isolated `LutImportCfg.json` & `MixMode.json` parse cleanly without side effects."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            user_data = root / "User Data"
            mix_dir = user_data / "Resources" / "MixMode"
            lut_dir = user_data / "Resources" / "Lut"
            mix_dir.mkdir(parents=True)
            lut_dir.mkdir(parents=True)

            cube = _write_dummy_cube(lut_dir / "Sample_D-Log_M_Test.cube")
            (lut_dir / "LutImportCfg.json").write_text(
                json.dumps([{"title": cube.name, "path": str(cube)}]),
                encoding="utf-8",
            )
            (mix_dir / "MixMode.json").write_text(
                json.dumps(
                    {
                        "resourceList": [
                            {
                                "nameId": "over_lay",
                                "resourceId": "6758324989931295240",
                                "effectId": "871340",
                                "path": "hash_overlay",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            cat = sync_catalog(
                user_data_dir=user_data, draft_root=root / "drafts", write_cache=False
            )
            self.assertEqual(len(cat["luts"]), 1)
            resolved = resolve_lut("D-Log", catalog=cat)
            self.assertEqual(resolved["name"], cube.name)
            self.assertNotIn("\\", resolved["path"])

    def test_filters_transitions_and_not_found_suggestions(self) -> None:
        """Built-in filters/transitions resolve with SC/TC equivalence; unknown raises suggestions."""
        cat = load_catalog()
        flt = resolve_filter("黑金", catalog=cat)
        self.assertEqual(flt["name"], "黑金")
        self.assertTrue(flt["effect_id"])

        tr_sc = resolve_transition("闪黑", catalog=cat)
        tr_tc = resolve_transition("閃黑", catalog=cat)
        self.assertEqual(tr_sc["effect_id"], tr_tc["effect_id"])

        with self.assertRaises(AssetNotFoundError) as ctx_flt:
            resolve_filter("黑金_不存在", catalog=cat)
        self.assertTrue(ctx_flt.exception.suggestions)

        with self.assertRaises(AssetNotFoundError) as ctx_mm:
            resolve_mix_mode("over_lay_typo", catalog=cat)
        self.assertTrue(ctx_mm.exception.suggestions)


class TestPlanSchemaAndAdapters(_MediaFixtureMixin, unittest.TestCase):
    """Tests for `win_engine.plan_schema` invariants and plan adapters."""

    def _base_plan(self) -> dict:
        return {
            "schema": PLAN_SCHEMA,
            "name": "SchemaTest",
            "canvas": {"width": 640, "height": 360, "fps": 30},
            "tracks": [
                {
                    "type": "video",
                    "name": "VideoTrack",
                    "segments": [
                        {
                            "source": str(self.clip1),
                            "start_us": 0,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                        },
                        {
                            "source": str(self.clip2),
                            "start_us": 2_000_000,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                        },
                    ],
                }
            ],
        }

    def test_valid_plan_and_headless_v1_upgrade(self) -> None:
        """Validates `win-jianying-plan/v1` and upgrades `jy14-headless-plan/v1`."""
        plan = self._base_plan()
        normalized = validate_plan(plan)
        self.assertEqual(normalized["schema"], PLAN_SCHEMA)
        self.assertEqual(normalized["tracks"][0]["segments"][0]["opacity"], 1.0)

        v1 = self._base_plan()
        v1["schema"] = "jy14-headless-plan/v1"
        upgraded = from_headless_v1(v1)
        self.assertEqual(upgraded["schema"], PLAN_SCHEMA)
        self.assertEqual(upgraded["metadata"]["upgraded_from"], "jy14-headless-plan/v1")

    def test_rejects_out_of_range_intensity_opacity_and_alpha(self) -> None:
        """Out-of-range intensity, opacity, or keyframe value outside [0, 1] is rejected."""
        bad_cases = [
            (
                "opacity",
                lambda p: p["tracks"][0]["segments"][0].update({"opacity": 1.2}),
            ),
            (
                "negative_opacity",
                lambda p: p["tracks"][0]["segments"][0].update({"opacity": -0.1}),
            ),
            (
                "blend_opacity",
                lambda p: p["tracks"][0]["segments"][0].update(
                    {"blend_mode": {"mode": "overlay", "opacity": 1.5}}
                ),
            ),
            (
                "lut_intensity",
                lambda p: p["tracks"][0]["segments"][0].update(
                    {"lut": {"path": str(self.dummy_cube), "intensity": 80.0}}
                ),
            ),
            (
                "filter_intensity",
                lambda p: p["tracks"][0]["segments"][0].update(
                    {"filters": [{"name": "黑金", "intensity": -0.5}]}
                ),
            ),
            (
                "global_filter_intensity",
                lambda p: p["tracks"].append(
                    {
                        "type": "filter",
                        "name": "FilterTrack",
                        "segments": [
                            {
                                "name": "黑金",
                                "lut": None,
                                "start_us": 0,
                                "duration_us": 1_000_000,
                                "intensity": 1.5,
                            }
                        ],
                    }
                ),
            ),
            (
                "global_filter_keyframe_value",
                lambda p: p["tracks"].append(
                    {
                        "type": "filter",
                        "name": "FilterTrack",
                        "segments": [
                            {
                                "name": "黑金",
                                "lut": None,
                                "start_us": 0,
                                "duration_us": 1_000_000,
                                "intensity": 0.5,
                                "keyframes": [{"at_us": 0, "value": 1.2}],
                            }
                        ],
                    }
                ),
            ),
        ]
        for label, mutator in bad_cases:
            with self.subTest(case=label):
                plan = self._base_plan()
                mutator(plan)
                with self.assertRaises(PlanValidationError):
                    validate_plan(plan)

    def test_rejects_non_contiguous_main_track_and_invalid_transitions(self) -> None:
        """Rejects main-track gaps, transition on last segment, and transition across overlay gap."""
        # Gap on main track
        gap_plan = self._base_plan()
        gap_plan["tracks"][0]["segments"][1]["start_us"] = 2_500_000
        with self.assertRaises(PlanValidationError):
            validate_plan(gap_plan)

        # Transition on last segment
        last_tr_plan = self._base_plan()
        last_tr_plan["tracks"][0]["segments"][1]["transition_out"] = {
            "name": "闪黑",
            "duration_us": 500_000,
        }
        with self.assertRaises(PlanValidationError):
            validate_plan(last_tr_plan)

        # Transition across a gap on an overlay track
        ov_gap_plan = self._base_plan()
        ov_gap_plan["tracks"].append(
            {
                "type": "video",
                "name": "OverlayTrack",
                "segments": [
                    {
                        "source": str(self.overlay_png),
                        "start_us": 0,
                        "duration_us": 1_000_000,
                        "transition_out": {"name": "叠化", "duration_us": 300_000},
                    },
                    {
                        "source": str(self.overlay_png),
                        "start_us": 1_500_000,
                        "duration_us": 1_000_000,
                    },
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(ov_gap_plan)

    def test_rejects_invalid_global_filter_track_and_keyframes(self) -> None:
        """Global filter track must have exactly one of `name`/`lut` and strictly increasing keyframes."""
        # Both name and lut
        both_plan = self._base_plan()
        both_plan["tracks"].append(
            {
                "type": "filter",
                "name": "FilterTrack",
                "segments": [
                    {
                        "name": "黑金",
                        "lut": str(self.dummy_cube),
                        "start_us": 0,
                        "duration_us": 2_000_000,
                        "intensity": 0.5,
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(both_plan)

        # Neither name nor lut
        neither_plan = self._base_plan()
        neither_plan["tracks"].append(
            {
                "type": "filter",
                "name": "FilterTrack",
                "segments": [
                    {
                        "name": None,
                        "lut": None,
                        "start_us": 0,
                        "duration_us": 2_000_000,
                        "intensity": 0.5,
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(neither_plan)

        # Non-increasing keyframes
        kf_plan = self._base_plan()
        kf_plan["tracks"].append(
            {
                "type": "filter",
                "name": "FilterTrack",
                "segments": [
                    {
                        "name": "黑金",
                        "lut": None,
                        "start_us": 0,
                        "duration_us": 2_000_000,
                        "intensity": 0.8,
                        "keyframes": [
                            {"at_us": 500_000, "value": 0.2},
                            {"at_us": 500_000, "value": 0.8},
                        ],
                    }
                ],
            }
        )
        with self.assertRaises(PlanValidationError):
            validate_plan(kf_plan)

    def test_from_compiled_conversion_and_sfx_modes(self) -> None:
        """Converts `jianying-compiled-plan/v1` with ffprobe canvas, end_us->duration_us, and sfx modes."""
        compiled = {
            "schema": "jianying-compiled-plan/v1",
            "source": str(self.clip1),
            "source_sha256": "deadbeef",
            "fps": 30,
            "speed": 1.0,
            "voice_volume": 1.25,
            "ranges": [
                {
                    "source_start_us": 0,
                    "source_duration_us": 1_000_000,
                    "target_start_us": 0,
                    "target_duration_us": 1_000_000,
                },
                {
                    "source_start_us": 1_000_000,
                    "source_duration_us": 1_000_000,
                    "target_start_us": 1_000_000,
                    "target_duration_us": 1_000_000,
                },
            ],
            "subtitles": [
                {"start_us": 100_000, "end_us": 900_000, "text": "第一句台詞"},
                {"start_us": 1_100_000, "end_us": 1_800_000, "text": "第二句台詞"},
            ],
            "sfx": [
                {
                    "name": "啵1_missing_unit_test",
                    "start_us": 950_000,
                    "duration_us": 300_000,
                    "volume": 0.2,
                }
            ],
        }

        # Strict mode rejects unresolved SFX
        with self.assertRaises(PlanValidationError):
            from_compiled(
                compiled,
                allow_missing_sfx=False,
                sfx_resolver=lambda _cue: None,
            )

        # allow_missing_sfx=True warns and omits missing sfx
        plan_warn = from_compiled(
            compiled,
            name="CompiledDemo",
            allow_missing_sfx=True,
            sfx_resolver=lambda _cue: None,
        )
        self.assertEqual(plan_warn["canvas"], {"width": 640, "height": 360, "fps": 30})
        self.assertEqual(plan_warn["tracks"][0]["segments"][0]["volume"], 1.25)
        self.assertEqual(plan_warn["tracks"][1]["type"], "text")
        self.assertEqual(plan_warn["tracks"][1]["segments"][0]["duration_us"], 800_000)
        self.assertTrue(plan_warn["metadata"]["warnings"])

        # Custom sfx_resolver adds SfxTrack
        plan_with_sfx = from_compiled(
            compiled,
            sfx_resolver=lambda _cue: self.sfx_wav,
            allow_missing_sfx=False,
        )
        audio_tracks = [t for t in plan_with_sfx["tracks"] if t["type"] == "audio"]
        self.assertEqual(len(audio_tracks), 1)
        self.assertEqual(audio_tracks[0]["segments"][0]["source"], str(self.sfx_wav))


class TestArchiveBridge(_MediaFixtureMixin, unittest.TestCase):
    """Tests for `win_engine.archive_bridge` (`yichen-content-archive` bridge)."""

    def test_douyin_relative_path_sibling_fallback_and_failed_rejection(self) -> None:
        """Resolves Douyin relative `video_path`, sibling fallback, and rejects failed metadata."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dy_dir = root / "douyin"
            dy_dir.mkdir()

            # 1. Relative video_path
            rel_mp4 = dy_dir / "nested" / "clip_rel.mp4"
            rel_mp4.parent.mkdir()
            rel_mp4.write_bytes(self.clip1.read_bytes())
            rel_meta = dy_dir / "douyin_rel.mp4.metadata.json"
            rel_meta.write_text(
                json.dumps(
                    {
                        "aweme_id": "111",
                        "title": "Douyin Rel",
                        "download_status": "success",
                        "video_path": "nested/clip_rel.mp4",
                    }
                ),
                encoding="utf-8",
            )
            plan_rel = build_plan_from_archive(rel_meta)
            self.assertEqual(
                Path(plan_rel["tracks"][0]["segments"][0]["source"]).resolve(),
                rel_mp4.resolve(),
            )

            # 2. Sibling <stem> fallback when video_path points elsewhere
            sib_mp4 = dy_dir / "douyin_sib.mp4"
            sib_mp4.write_bytes(self.clip2.read_bytes())
            sib_meta = dy_dir / "douyin_sib.mp4.metadata.json"
            sib_meta.write_text(
                json.dumps(
                    {
                        "aweme_id": "222",
                        "title": "Douyin Sib",
                        "download_status": "success",
                        "video_path": "nonexistent/wrong.mp4",
                    }
                ),
                encoding="utf-8",
            )
            plan_sib = build_plan_from_archive(sib_meta)
            self.assertEqual(
                Path(plan_sib["tracks"][0]["segments"][0]["source"]).resolve(),
                sib_mp4.resolve(),
            )

            # 3. Reject download_status="failed" without local file
            fail_meta = dy_dir / "douyin_fail.mp4.metadata.json"
            fail_meta.write_text(
                json.dumps(
                    {
                        "aweme_id": "333",
                        "title": "Failed",
                        "download_status": "failed",
                        "video_path": "",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ArchiveBridgeError):
                build_plan_from_archive(fail_meta)

    def test_xiaohongshu_video_single_preferred_srt_and_image_note_sorting(
        self,
    ) -> None:
        """Selects single preferred SRT (`source_zh` over `en`) and numerically sorts XHS images."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. XHS Video note with multi-language SRTs
            xhs_vid_dir = root / "xhs_v1"
            xhs_vid_dir.mkdir()
            (xhs_vid_dir / "xhs_abc123.mp4").write_bytes(self.clip1.read_bytes())
            (xhs_vid_dir / "xhs_abc123.en.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,500\nEnglish Subtitle Should Not Stack\n",
                encoding="utf-8",
            )
            (xhs_vid_dir / "xhs_abc123.source_zh.srt").write_text(
                "1\n00:00:00,000 --> 00:00:01,500\n繁中優先字幕\n",
                encoding="utf-8",
            )
            vid_meta = xhs_vid_dir / "xhs_abc123.metadata.json"
            vid_meta.write_text(
                json.dumps(
                    {"note_id": "abc123", "title": "XHS Video", "type": "video"}
                ),
                encoding="utf-8",
            )

            plan_vid = build_plan_from_archive(vid_meta)
            text_tracks = [t for t in plan_vid["tracks"] if t["type"] == "text"]
            self.assertEqual(len(text_tracks), 1)
            self.assertEqual(len(text_tracks[0]["segments"]), 1)
            self.assertEqual(text_tracks[0]["segments"][0]["text"], "繁中優先字幕")

            # 2. XHS Image note numeric sorting (_1, _2, _10)
            xhs_img_dir = root / "xhs_img1"
            images_dir = xhs_img_dir / "images"
            images_dir.mkdir(parents=True)
            for idx in (10, 2, 1):
                (images_dir / f"xhs_img99_{idx}.png").write_bytes(
                    self.overlay_png.read_bytes()
                )
            img_meta = xhs_img_dir / "xhs_img99.metadata.json"
            img_meta.write_text(
                json.dumps(
                    {
                        "note_id": "img99",
                        "title": "XHS Images",
                        "type": "normal",
                        "image_count": 3,
                    }
                ),
                encoding="utf-8",
            )
            plan_img = build_plan_from_archive(img_meta, image_duration_us=1_500_000)
            seg_names = [
                Path(s["source"]).name for s in plan_img["tracks"][0]["segments"]
            ]
            self.assertEqual(
                seg_names,
                ["xhs_img99_1.png", "xhs_img99_2.png", "xhs_img99_10.png"],
            )

            # 3. Empty images/ in single-item mode raises ArchiveBridgeError
            empty_dir = root / "xhs_empty"
            (empty_dir / "images").mkdir(parents=True)
            empty_meta = empty_dir / "xhs_empty1.metadata.json"
            empty_meta.write_text(
                json.dumps({"note_id": "empty1", "title": "Empty", "type": "normal"}),
                encoding="utf-8",
            )
            with self.assertRaises(ArchiveBridgeError):
                build_plan_from_archive(empty_meta)

    def test_archive_manifest_jsonl_filtering_and_mixed_artifacts(self) -> None:
        """Archive root with `archive-manifest.jsonl` filters `status == 'success'` and mixed paths."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dy_mp4 = root / "douyin_ok.mp4"
            dy_mp4.write_bytes(self.clip1.read_bytes())
            dy_meta = root / "douyin_ok.mp4.metadata.json"
            dy_meta.write_text(
                json.dumps(
                    {
                        "aweme_id": "dy_ok",
                        "title": "DY OK",
                        "download_status": "success",
                        "video_path": "douyin_ok.mp4",
                    }
                ),
                encoding="utf-8",
            )

            xhs_dir = root / "xhs_item"
            xhs_dir.mkdir()
            (xhs_dir / "xhs_ok2.mp4").write_bytes(self.clip2.read_bytes())
            (xhs_dir / "xhs_ok2.metadata.json").write_text(
                json.dumps({"note_id": "ok2", "title": "XHS OK2", "type": "video"}),
                encoding="utf-8",
            )

            rows = [
                {
                    "item_ref": "row_fail",
                    "status": "failed",
                    "artifact_paths": ["missing.mp4"],
                },
                {
                    "item_ref": "row_dy",
                    "status": "success",
                    "artifact_paths": ["douyin_ok.mp4", "douyin_ok.mp4.metadata.json"],
                },
                {
                    "item_ref": "row_xhs_dir",
                    "status": "success",
                    "artifact_paths": ["xhs_item"],
                },
            ]
            (root / "archive-manifest.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n",
                encoding="utf-8",
            )

            plan = build_plan_from_archive(root, name="ArchiveBatch")
            segs = plan["tracks"][0]["segments"]
            self.assertEqual(len(segs), 2)
            self.assertEqual(Path(segs[0]["source"]).name, "douyin_ok.mp4")
            self.assertEqual(Path(segs[1]["source"]).name, "xhs_ok2.mp4")
            self.assertTrue(
                any(
                    "failed" in w
                    for w in (plan.get("metadata") or {}).get("warnings", [])
                )
            )


class TestDraftBuilderEnvFixAndUIExporter(_MediaFixtureMixin, unittest.TestCase):
    """Tests for Track 1 `draft_builder`, `env_fix`, and `ui_exporter` in isolated temp roots."""

    def _rich_plan(self, name: str = "UnitTest_Draft") -> dict:
        return {
            "schema": PLAN_SCHEMA,
            "name": name,
            "canvas": {"width": 640, "height": 360, "fps": 30},
            "tracks": [
                {
                    "type": "video",
                    "name": "VideoTrack",
                    "segments": [
                        {
                            "source": str(self.clip1),
                            "start_us": 0,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                            "lut": {"path": str(self.dummy_cube), "intensity": 0.75},
                            "filters": [{"name": "黑金", "intensity": 0.65}],
                            "transition_out": {"name": "闪黑", "duration_us": 500_000},
                        },
                        {
                            "source": str(self.clip2),
                            "start_us": 2_000_000,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                        },
                    ],
                },
                {
                    "type": "video",
                    "name": "OverlayTrack",
                    "segments": [
                        {
                            "source": str(self.overlay_png),
                            "start_us": 500_000,
                            "duration_us": 1_500_000,
                            "scale": 0.5,
                            "x": 0.2,
                            "y": 0.1,
                            "opacity": 0.8,
                            "blend_mode": {"mode": "overlay", "opacity": 0.8},
                        }
                    ],
                },
                {
                    "type": "filter",
                    "name": "GlobalFilterTrack",
                    "segments": [
                        {
                            "name": "黑金",
                            "lut": None,
                            "start_us": 0,
                            "duration_us": 4_000_000,
                            "intensity": 0.85,
                            "keyframes": [
                                {"at_us": 0, "value": 0.0},
                                {"at_us": 1_000_000, "value": 0.85},
                                {"at_us": 4_000_000, "value": 0.2},
                            ],
                        }
                    ],
                },
                {
                    "type": "text",
                    "name": "SubtitleTrack",
                    "segments": [
                        {
                            "text": "測試繁中字幕",
                            "start_us": 200_000,
                            "duration_us": 1_500_000,
                        }
                    ],
                },
                {
                    "type": "audio",
                    "name": "BgmTrack",
                    "segments": [
                        {
                            "source": str(self.bgm_wav),
                            "start_us": 0,
                            "duration_us": 4_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 4_000_000,
                            "volume": 0.15,
                            "fade_in_us": 300_000,
                            "fade_out_us": 300_000,
                        }
                    ],
                },
            ],
        }

    def test_build_native_draft_and_verify_structure(self) -> None:
        """Builds isolated 6.0.0 draft and verifies MixMode, LUT, Filter, Transition, and Metadata."""
        with tempfile.TemporaryDirectory() as td:
            draft_root = Path(td) / "drafts"
            plan = self._rich_plan("Native600_Rich")
            res = build_draft(plan, draft_root=draft_root)
            self.assertTrue(res["verification"]["valid"])
            self.assertEqual(res["verification"]["errors"], [])

            draft_dir = Path(res["draft_dir"])
            self.assertEqual(list(draft_dir.rglob("*.cube")), [])

            draft_info = json.loads(
                (draft_dir / "draft_info.json").read_text(encoding="utf-8")
            )
            self.assertEqual(draft_info["platform"]["os"], "windows")
            self.assertEqual(draft_info["last_modified_platform"]["os"], "windows")

            effects = draft_info["materials"]["effects"]
            mix_modes = [e for e in effects if e.get("type") == "mix_mode"]
            self.assertEqual(len(mix_modes), 1)
            self.assertEqual(mix_modes[0]["effect_id"], "6758324989931295240")
            self.assertEqual(mix_modes[0]["resource_id"], "871340")
            self.assertAlmostEqual(mix_modes[0]["value"], 0.8)

            lut_effs = [
                e for e in effects if str(e.get("path") or "").endswith(".cube")
            ]
            self.assertEqual(len(lut_effs), 1)
            self.assertNotIn("\\", lut_effs[0]["path"])
            self.assertAlmostEqual(lut_effs[0]["value"], 0.75)

            # Guard against 100x intensity trap: all effect values strictly in [0, 1]
            for eff in effects:
                self.assertGreaterEqual(eff["value"], 0.0)
                self.assertLessEqual(eff["value"], 1.0)

            # Global filter track check
            filter_tracks = [
                t for t in draft_info["tracks"] if t.get("type") == "filter"
            ]
            self.assertEqual(len(filter_tracks), 1)
            fseg = filter_tracks[0]["segments"][0]
            self.assertEqual(fseg["render_index"], 11000)
            self.assertTrue(fseg["enable_lut"])
            self.assertTrue(fseg["enable_adjust"])
            self.assertEqual(
                fseg["common_keyframes"][0]["property_type"], "KFTypeFilter"
            )

            # Transition attached to preceding segment extra_material_refs
            transitions = draft_info["materials"]["transitions"]
            self.assertEqual(len(transitions), 1)
            main_seg0_refs = draft_info["tracks"][0]["segments"][0][
                "extra_material_refs"
            ]
            self.assertIn(transitions[0]["id"], main_seg0_refs)

            # Metadata & draft_settings populated
            meta = json.loads(
                (draft_dir / "draft_meta_info.json").read_text(encoding="utf-8")
            )
            self.assertEqual(meta["draft_name"], "Native600_Rich")
            self.assertTrue(meta["draft_fold_path"])
            self.assertGreater(meta["tm_draft_create"], 0)
            self.assertGreater(meta["tm_draft_modified"], 0)

            ds = (draft_dir / "draft_settings").read_text(encoding="utf-8")
            self.assertIn("draft_create_time=", ds)
            self.assertIn("draft_last_edit_time=", ds)
            self.assertNotIn("draft_create_time=0\r", ds)

    def test_conflict_policies_and_overwrite_removes_stale_encrypted_files(
        self,
    ) -> None:
        """Tests `error`, `timestamp`, and `--overwrite` cleanup of stale encrypted artifacts."""
        with tempfile.TemporaryDirectory() as td:
            draft_root = Path(td) / "drafts"
            plan = self._rich_plan("Conflict_Target")

            first = build_draft(plan, draft_root=draft_root)
            first_dir = Path(first["draft_dir"])

            # on_conflict="error" raises FileExistsError
            with self.assertRaises(FileExistsError):
                build_draft(
                    plan, draft_root=draft_root, overwrite=False, on_conflict="error"
                )

            # on_conflict="timestamp" creates suffixed draft without touching original
            ts_res = build_draft(
                plan, draft_root=draft_root, overwrite=False, on_conflict="timestamp"
            )
            self.assertNotEqual(ts_res["name"], "Conflict_Target")
            self.assertTrue(Path(ts_res["draft_dir"]).is_dir())

            # Inject fake stale encrypted Jianying 6.0.0 files, then run overwrite=True
            (first_dir / "draft_content.json").write_bytes(b"\x00encrypted_stale")
            (first_dir / "draft_content.json.bak").write_bytes(b"\x00bak_stale")
            (first_dir / "crypto_key_store.dat").write_bytes(b"\x00key_stale")

            overwritten = build_draft(plan, draft_root=draft_root, overwrite=True)
            self.assertTrue(overwritten["overwritten"])
            self.assertFalse((first_dir / "draft_content.json").exists())
            self.assertFalse((first_dir / "draft_content.json.bak").exists())
            self.assertFalse((first_dir / "crypto_key_store.dat").exists())
            self.assertTrue(verify_draft(first_dir)["valid"])

    def test_env_fix_safety_and_non_clobber_backups_with_mocks(self) -> None:
        """`env_fix` aborts when processes run and repairs temp configs with non-clobbering .bak."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "User Data" / "Config"
            log_dir = root / "User Data" / "Log"
            cfg_dir.mkdir(parents=True)
            log_dir.mkdir(parents=True)

            env_json = cfg_dir / "EnvDetect.json"
            sim_json = cfg_dir / "EnvDetectSimulate.json"
            ini_file = cfg_dir / "commonSetting.ini"
            buried_cfg = cfg_dir / "buriedPointLogCfg"

            env_json.write_text(
                json.dumps(
                    {
                        "CheckAll": {
                            "sys_env": {
                                "graphics_card": [
                                    {
                                        "vendor_id": "10DE",
                                        "driver_version": "32.0.15.9579",
                                        "enable": True,
                                    }
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            sim_json.write_text(
                json.dumps(
                    {
                        "CheckAllSimulate": {
                            "sys_env": {
                                "graphics_card": [
                                    {
                                        "vendor_id": "10DE",
                                        "driver_version": "32.0.16.1692",
                                        "enable": True,
                                    }
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            ini_file.write_text(
                "[General]\r\nnv_driver_branch_version=595.79\r\nother_key=keep_me\r\n",
                encoding="utf-8",
            )
            buried_cfg.write_text(
                "[General]\r\nallowMultipleOpen=false\r\nopenLog=false\r\n",
                encoding="utf-8",
            )

            mock_paths = {
                "env_detect_json": env_json,
                "env_detect_simulate_json": sim_json,
                "common_setting_ini": ini_file,
                "buried_point_log_cfg": buried_cfg,
                "log_dir": log_dir,
            }

            # 1. Running process blocks repair
            with (
                mock.patch(
                    "win_engine.env_fix._list_running_target_processes",
                    return_value=[{"name": "JianyingPro.exe", "pid": 9999}],
                ),
                mock.patch(
                    "win_engine.env_fix._read_registry_values",
                    return_value={
                        "hive": "HKEY_CURRENT_USER",
                        "subkey": "Software\\Bytedance\\JianyingPro",
                        "exists": True,
                        "values": {"need_recheck": 1, "disable_env_detector": 0},
                        "types": {},
                    },
                ),
                self.assertRaises(RuntimeError),
            ):
                repair_env_detect_state(mock_paths, apply=True)

            # 2. Safe repair updates temp configs + mocks registry writes, keeps original .bak
            reg_state = {"need_recheck": 1, "disable_env_detector": 0}

            def _fake_read(_subkey: str = "") -> dict:
                return {
                    "hive": "HKEY_CURRENT_USER",
                    "subkey": "Software\\Bytedance\\JianyingPro",
                    "exists": True,
                    "values": dict(reg_state),
                    "types": {},
                }

            def _fake_write(_subkey: str, name: str, val: int) -> None:
                reg_state[name] = val

            with (
                mock.patch(
                    "win_engine.env_fix._list_running_target_processes",
                    return_value=[],
                ),
                mock.patch(
                    "win_engine.env_fix._detect_live_gpu_driver",
                    return_value={
                        "wddm_driver_version": "32.0.16.1692",
                        "nv_driver_branch_version": "616.92",
                        "simulate_driver_version": "32.0.16.1692",
                    },
                ),
                mock.patch(
                    "win_engine.env_fix._read_registry_values", side_effect=_fake_read
                ),
                mock.patch(
                    "win_engine.env_fix._write_registry_dword", side_effect=_fake_write
                ),
            ):
                diag = check_env_detect_state(mock_paths)
                self.assertFalse(diag["healthy"])

                rep1 = repair_env_detect_state(mock_paths, apply=True)
                self.assertTrue(rep1["verified_healthy"])
                self.assertEqual(reg_state["need_recheck"], 0)
                self.assertEqual(reg_state["disable_env_detector"], 1)

                # Verify buriedPointLogCfg has disable_env_detector=true and non-clobbering .bak
                bp_bak = Path(f"{buried_cfg}.bak")
                self.assertTrue(bp_bak.is_file())
                self.assertNotIn(
                    "disable_env_detector", bp_bak.read_text(encoding="utf-8")
                )
                bp_text = buried_cfg.read_text(encoding="utf-8")
                self.assertIn("disable_env_detector=true", bp_text)
                self.assertIn("allowMultipleOpen=false", bp_text)

                # Even if background CheckAllSimulate later flips need_recheck back to 1,
                # buriedPointLogCfg disable_env_detector=true keeps EnvDetect healthy.
                reg_state["need_recheck"] = 1
                after_sim = check_env_detect_state(mock_paths)
                self.assertTrue(after_sim["healthy"])
                self.assertTrue(after_sim["buried_point_log_cfg"]["disabled_effective"])

                # Verify original backup preserves 595.79 across repeated runs
                ini_bak = Path(f"{ini_file}.bak")
                self.assertTrue(ini_bak.is_file())
                self.assertIn("595.79", ini_bak.read_text(encoding="utf-8"))
                self.assertIn("616.92", ini_file.read_text(encoding="utf-8"))
                self.assertIn("other_key=keep_me", ini_file.read_text(encoding="utf-8"))

                # Second repair run must NOT clobber original .bak files
                rep2 = repair_env_detect_state(mock_paths, apply=True)
                self.assertTrue(rep2["verified_healthy"])
                self.assertIn("595.79", ini_bak.read_text(encoding="utf-8"))
                self.assertNotIn(
                    "disable_env_detector", bp_bak.read_text(encoding="utf-8")
                )

    def test_ui_exporter_topmost_release_and_missing_process_fallback(self) -> None:
        """`ui_exporter` releases topmost in `finally` on failure and falls back when process missing."""
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "ui_out.mp4"

            # 1. Missing JianyingPro.exe returns structured fallback
            with mock.patch(
                "win_engine.ui_exporter._list_running_target_processes",
                return_value=[],
            ):
                missing_res = export_draft_via_ui("AnyDraft", out_mp4)
            self.assertFalse(missing_res["success"])
            self.assertEqual(missing_res["fallback"], "ffmpeg")

            # 2. Mocked controller raises -> release_topmost() still called in finally
            released = {"count": 0}

            class _FailingController:
                def export_draft(self, *_args, **_kwargs) -> None:
                    raise RuntimeError("Simulated UI export failure")

                def release_topmost(self) -> None:
                    released["count"] += 1

            fail_res = export_draft_via_ui(
                "AnyDraft",
                out_mp4,
                controller_cls=_FailingController,
            )
            self.assertFalse(fail_res["success"])
            self.assertEqual(fail_res["fallback"], "ffmpeg")
            self.assertEqual(released["count"], 1)

            # 3. Mocked controller succeeds and still releases topmost
            ok_released = {"count": 0}
            sample_bytes = self.clip1.read_bytes()

            class _SuccessController:
                def export_draft(self, _name: str, output_path: str, **_kwargs) -> None:
                    Path(output_path).write_bytes(sample_bytes)

                def release_topmost(self) -> None:
                    ok_released["count"] += 1

            ok_res = export_draft_via_ui(
                "AnyDraft",
                out_mp4,
                resolution="1080",
                fps=30,
                controller_cls=_SuccessController,
            )
            self.assertTrue(ok_res["success"])
            self.assertEqual(ok_res["width"], 640)
            self.assertEqual(ok_res["height"], 360)
            self.assertEqual(ok_released["count"], 1)


class TestFFmpegExporterE2E(_MediaFixtureMixin, unittest.TestCase):
    """End-to-end Track 2 FFmpeg NVENC tests with synthesized fixtures and `ffprobe`."""

    def _e2e_plan(self) -> dict:
        return {
            "schema": PLAN_SCHEMA,
            "name": "Track2_E2E_Verify",
            "canvas": {"width": 640, "height": 360, "fps": 30},
            "tracks": [
                {
                    "type": "video",
                    "name": "VideoTrack",
                    "segments": [
                        {
                            "source": str(self.clip1),
                            "start_us": 0,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                            "lut": {"path": str(self.dummy_cube), "intensity": 0.8},
                            "transition_out": {"name": "闪黑", "duration_us": 500_000},
                        },
                        {
                            "source": str(self.clip2),
                            "start_us": 2_000_000,
                            "duration_us": 2_000_000,
                            "source_start_us": 0,
                            "source_duration_us": 2_000_000,
                        },
                    ],
                },
                {
                    "type": "video",
                    "name": "OverlayTrack",
                    "segments": [
                        {
                            "source": str(self.overlay_png),
                            "start_us": 300_000,
                            "duration_us": 1_500_000,
                            "scale": 0.4,
                            "x": 0.3,
                            "y": 0.2,
                            "opacity": 0.75,
                            "blend_mode": {"mode": "overlay", "opacity": 0.75},
                        }
                    ],
                },
                {
                    "type": "text",
                    "name": "SubtitleTrack",
                    "segments": [
                        {
                            "text": "雙軌渲染字幕測試",
                            "start_us": 100_000,
                            "duration_us": 2_000_000,
                        }
                    ],
                },
                {
                    "type": "audio",
                    "name": "BgmTrack",
                    "segments": [
                        {
                            "source": str(self.bgm_wav),
                            "start_us": 0,
                            "duration_us": 3_500_000,
                            "source_start_us": 0,
                            "source_duration_us": 3_500_000,
                            "volume": 0.15,
                            "fade_in_us": 300_000,
                            "fade_out_us": 300_000,
                        }
                    ],
                },
            ],
        }

    def test_ffmpeg_fast_h264_nvenc_and_high_hevc_nvenc(self) -> None:
        """Renders `fast` (`h264_nvenc` 10M) and `high` (`hevc_nvenc` 25M) and probes outputs."""
        plan = self._e2e_plan()
        has_h264_nvenc = probe_nvenc_support("ffmpeg", "h264_nvenc")
        has_hevc_nvenc = probe_nvenc_support("ffmpeg", "hevc_nvenc")

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            fast_mp4 = out_dir / "fast.mp4"
            fast_res = export_ffmpeg(plan, fast_mp4, preset="fast", overwrite=True)
            fast_probe = probe_media(fast_mp4)

            self.assertEqual(fast_res["target_bitrate"], "10M")
            self.assertEqual(fast_probe["width"], 640)
            self.assertEqual(fast_probe["height"], 360)
            self.assertEqual(fast_probe["audio_streams"], 1)
            self.assertEqual(fast_probe["video_codec"], "h264")
            self.assertAlmostEqual(fast_probe["duration_sec"], 3.5, delta=0.2)
            if has_h264_nvenc:
                self.assertEqual(fast_res["codec"], "h264_nvenc")

            high_mp4 = out_dir / "high.mp4"
            high_res = export_ffmpeg(plan, high_mp4, preset="high", overwrite=True)
            high_probe = probe_media(high_mp4)

            self.assertEqual(high_res["target_bitrate"], "25M")
            self.assertEqual(high_probe["width"], 640)
            self.assertEqual(high_probe["height"], 360)
            self.assertEqual(high_probe["audio_streams"], 1)
            self.assertAlmostEqual(high_probe["duration_sec"], 3.5, delta=0.2)
            if has_hevc_nvenc:
                self.assertEqual(high_res["codec"], "hevc_nvenc")
                self.assertEqual(high_probe["video_codec"], "hevc")


class TestCLIEntrypoints(_MediaFixtureMixin, unittest.TestCase):
    """Subprocess CLI tests for `win_jianying.py` and `headless_draft.py`."""

    @staticmethod
    def _run_cli(
        args: list[str], env_override: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        repo_root = find_repo_root()
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        if env_override:
            env.update(env_override)
        return subprocess.run(
            [sys.executable, *args],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_win_jianying_doctor_archive_build_verify_and_run(self) -> None:
        """Exercises `doctor`, `from-archive`, `build-draft`, `verify-draft`, and `run --mode both`."""
        win_cli = str(_SKILL_ROOT / "scripts" / "win_jianying.py")

        doc_proc = self._run_cli([win_cli, "doctor", "--json"])
        self.assertIn(doc_proc.returncode, (0, 1))
        doc_json = json.loads(doc_proc.stdout)
        self.assertGreaterEqual(doc_json["resources"]["mix_mode_count"], 10)
        self.assertTrue(doc_json["dependencies"]["pyJianYingDraft"]["available"])
        self.assertTrue(doc_json["dependencies"]["uiautomation"]["available"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive_dir = root / "archive"
            archive_dir.mkdir()
            mp4 = archive_dir / "douyin_cli.mp4"
            mp4.write_bytes(self.clip1.read_bytes())
            (archive_dir / "douyin_cli.mp4.metadata.json").write_text(
                json.dumps(
                    {
                        "aweme_id": "cli1",
                        "title": "CLI_Archive_Test",
                        "download_status": "success",
                        "video_path": "douyin_cli.mp4",
                    }
                ),
                encoding="utf-8",
            )

            plan_path = root / "plan.json"
            fa_proc = self._run_cli(
                [win_cli, "from-archive", str(archive_dir), "-o", str(plan_path)]
            )
            self.assertEqual(fa_proc.returncode, 0, msg=fa_proc.stderr)
            self.assertTrue(plan_path.is_file())

            draft_root = root / "drafts"
            bd_proc = self._run_cli(
                [
                    win_cli,
                    "build-draft",
                    str(plan_path),
                    "--draft-root",
                    str(draft_root),
                    "--name",
                    "CLI_Build_Test",
                    "--json",
                ]
            )
            self.assertEqual(bd_proc.returncode, 0, msg=bd_proc.stderr)
            bd_json = json.loads(bd_proc.stdout)

            vd_proc = self._run_cli(
                [win_cli, "verify-draft", bd_json["draft_dir"], "--json"]
            )
            self.assertEqual(vd_proc.returncode, 0, msg=vd_proc.stderr)
            self.assertTrue(json.loads(vd_proc.stdout)["valid"])

            run_out = root / "run_out"
            run_proc = self._run_cli(
                [
                    win_cli,
                    "run",
                    str(plan_path),
                    "--mode",
                    "both",
                    "--draft-root",
                    str(draft_root),
                    "--out-dir",
                    str(run_out),
                    "--name",
                    "CLI_Both_Test",
                ]
            )
            self.assertEqual(run_proc.returncode, 0, msg=run_proc.stderr)
            run_json = json.loads(run_proc.stdout)
            manifest = json.loads(
                Path(run_json["manifest"]).read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["schema"], "win-jianying-manifest/v1")
            self.assertTrue(manifest["draft"]["verified"])
            self.assertTrue(Path(manifest["outputs"]["ffmpeg"]["path"]).is_file())

    def test_headless_draft_windows_guidance_and_win_native_forwarding(self) -> None:
        """`headless_draft.py` prints Windows guidance cleanly and forwards `--win-native doctor`."""
        headless_cli = str(_SKILL_ROOT / "scripts" / "headless_draft.py")

        help_proc = self._run_cli(
            [headless_cli, "--help"],
            env_override={"JIANYING_HEADLESS_ROOT": ""},
        )
        self.assertEqual(help_proc.returncode, 2)
        self.assertIn("win_jianying.py", help_proc.stderr)
        self.assertIn("--win-native", help_proc.stderr)

        fwd_proc = self._run_cli([headless_cli, "--win-native", "doctor", "--json"])
        self.assertIn(fwd_proc.returncode, (0, 1))
        fwd_json = json.loads(fwd_proc.stdout)
        self.assertIn("jianying", fwd_json)
        self.assertIn("env_detect", fwd_json)


if __name__ == "__main__":
    unittest.main()
