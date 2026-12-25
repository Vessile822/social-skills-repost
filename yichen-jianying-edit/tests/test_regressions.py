"""Regression tests for Gate 2 empirical edge-case probes on `win_engine`."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_SKILL_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _SKILL_ROOT / "scripts"
for _p in (str(_SKILL_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import edit_plan as ep
from win_engine.draft_builder import build_draft
from win_engine.ffmpeg_exporter import export_ffmpeg, probe_media
from win_engine.plan_schema import PLAN_SCHEMA, from_compiled

from tests.test_win_engine import _MediaFixtureMixin, _write_dummy_cube


class TestGate2Regressions(_MediaFixtureMixin, unittest.TestCase):
    """Reproducible edge-case regressions discovered during Gate 2 adversarial probing."""

    def test_single_quote_in_cube_lut_path_ffmpeg(self) -> None:
        """`export_ffmpeg` must handle single quotes (`'`) in `.cube` LUT paths."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            quoted_dir = root / "dir'with_quote"
            quoted_dir.mkdir(parents=True)
            quoted_cube = _write_dummy_cube(quoted_dir / "my'lut.cube")
            out_mp4 = root / "quoted_lut.mp4"

            plan = {
                "schema": PLAN_SCHEMA,
                "name": "QuotedLutRegression",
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
                                "lut": {"path": str(quoted_cube), "intensity": 1.0},
                            }
                        ],
                    }
                ],
            }
            res = export_ffmpeg(plan, out_mp4, preset="fast", overwrite=True)
            self.assertTrue(Path(res["path"]).is_file())
            self.assertGreater(probe_media(out_mp4)["duration_sec"], 1.5)

    def test_overlay_zero_opacity_does_not_leave_unconnected_video_output(self) -> None:
        """Overlay segments with `opacity=0.0` must not leave dangling filtergraph pads."""
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "zero_opacity_overlay.mp4"
            plan = {
                "schema": PLAN_SCHEMA,
                "name": "ZeroOpacityOverlayRegression",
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
                            }
                        ],
                    },
                    {
                        "type": "video",
                        "name": "OverlayTrack",
                        "segments": [
                            {
                                "source": str(self.overlay_png),
                                "start_us": 200_000,
                                "duration_us": 1_000_000,
                                "opacity": 0.0,
                                "blend_mode": {"mode": "overlay", "opacity": 0.0},
                            }
                        ],
                    },
                ],
            }
            res = export_ffmpeg(plan, out_mp4, preset="fast", overwrite=True)
            self.assertTrue(Path(res["path"]).is_file())
            self.assertAlmostEqual(probe_media(out_mp4)["duration_sec"], 2.0, delta=0.2)

    def test_overlay_video_with_muted_volume_zero_does_not_leave_unconnected_audio(
        self,
    ) -> None:
        """Overlay video clips with audio stream and `volume=0.0` must render cleanly."""
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "muted_overlay_video.mp4"
            plan = {
                "schema": PLAN_SCHEMA,
                "name": "MutedOverlayVideoRegression",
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
                            }
                        ],
                    },
                    {
                        "type": "video",
                        "name": "OverlayTrack",
                        "segments": [
                            {
                                "source": str(self.clip2),
                                "start_us": 200_000,
                                "duration_us": 1_000_000,
                                "source_duration_us": 1_000_000,
                                "volume": 0.0,
                                "scale": 0.5,
                            }
                        ],
                    },
                ],
            }
            res = export_ffmpeg(plan, out_mp4, preset="fast", overwrite=True)
            self.assertTrue(Path(res["path"]).is_file())
            self.assertAlmostEqual(probe_media(out_mp4)["duration_sec"], 2.0, delta=0.2)

    def test_from_compiled_short_sfx_builds_draft_without_duration_overflow(
        self,
    ) -> None:
        """`from_compiled` must clamp `sfx` duration when resolved audio is shorter than 366666 us."""
        raw_edit_plan = {
            "schema": "jianying-edit-plan/v1",
            "source": str(self.clip1),
            "source_sha256": ep.digest(self.clip1),
            "source_duration": 2.0,
            "speed": 1.25,
            "fps": 30,
            "voice_volume": 1.1,
            "settings_confirmed": True,
            "check_decisions_pending": False,
            "bgm": False,
            "keeps": [
                {"start": 0.0, "end": 0.9, "protect": [[0.1, 0.5]], "reason": "k1"},
                {"start": 1.0, "end": 1.9, "protect": [[1.1, 1.5]], "reason": "k2"},
            ],
            "subtitles": [
                {"start": 0.1, "end": 0.6, "text": "第一句測試"},
                {"start": 1.1, "end": 1.6, "text": "第二句測試"},
            ],
            "sfx": [
                {
                    "name": "啵1",
                    "source_time": 0.95,
                    "snap": "next",
                    "volume": 0.2,
                    "reason": "cut",
                }
            ],
        }
        compiled = ep.compile_plan(raw_edit_plan)
        plan = from_compiled(
            compiled,
            name="CompiledShortSfxRegression",
            allow_missing_sfx=False,
            sfx_resolver=lambda _cue: self.sfx_wav,
        )
        with tempfile.TemporaryDirectory() as td:
            draft_res = build_draft(plan, draft_root=Path(td) / "drafts")
            self.assertTrue(draft_res["verification"]["valid"])


if __name__ == "__main__":
    unittest.main()
