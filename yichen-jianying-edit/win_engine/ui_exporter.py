"""Track 1 UI Exporter wrapping `pyJianYingDraft.JianyingController`.

Safely automates JianyingPro 6.0.0 desktop export with:
- Pre-flight running-process & window reachability checks (returns structured
  `{"success": False, "error": ..., "fallback": "ffmpeg"}` without damaging drafts)
- Safe parent directory creation and non-destructive `overwrite` handling
- Guaranteed topmost release inside `try/finally`
- Post-export `ffprobe` validation (decodable video stream, non-zero duration/size).
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from pyJianYingDraft import ExportFramerate, ExportResolution, JianyingController
from pyJianYingDraft.exceptions import AutomationError, DraftNotFound

from .env_fix import _list_running_target_processes
from .plan_schema import PlanValidationError, probe_media_info

_RESOLUTION_MAP: dict[str, ExportResolution] = {
    "480": ExportResolution.RES_480P,
    "480P": ExportResolution.RES_480P,
    "720": ExportResolution.RES_720P,
    "720P": ExportResolution.RES_720P,
    "1080": ExportResolution.RES_1080P,
    "1080P": ExportResolution.RES_1080P,
    "2K": ExportResolution.RES_2K,
    "1440": ExportResolution.RES_2K,
    "1440P": ExportResolution.RES_2K,
    "4K": ExportResolution.RES_4K,
    "2160": ExportResolution.RES_4K,
    "2160P": ExportResolution.RES_4K,
    "8K": ExportResolution.RES_8K,
}

_FPS_MAP: dict[int, ExportFramerate] = {
    24: ExportFramerate.FR_24,
    25: ExportFramerate.FR_25,
    30: ExportFramerate.FR_30,
    50: ExportFramerate.FR_50,
    60: ExportFramerate.FR_60,
}


def _normalize_resolution(resolution: str | int) -> ExportResolution:
    key = str(resolution).strip().upper()
    if key not in _RESOLUTION_MAP:
        raise ValueError(
            f"Unsupported UI export resolution {resolution!r}; expected one of 1080, 2K, 4K (or 480/720/8K)"
        )
    return _RESOLUTION_MAP[key]


def _normalize_fps(fps: int) -> ExportFramerate:
    if isinstance(fps, bool) or not isinstance(fps, int) or fps not in _FPS_MAP:
        raise ValueError(
            f"Unsupported UI export fps {fps!r}; expected one of {sorted(_FPS_MAP)}"
        )
    return _FPS_MAP[fps]


def _release_controller_topmost(controller: Any) -> None:
    """Release JianyingPro topmost flag safely even if window closed mid-export."""
    if controller is None:
        return
    try:
        if hasattr(controller, "release_topmost"):
            controller.release_topmost()
            return
        app = getattr(controller, "app", None)
        if (
            app is not None
            and hasattr(app, "SetTopmost")
            and (not hasattr(app, "Exists") or app.Exists(0))
        ):
            app.SetTopmost(False)
    except (OSError, RuntimeError, AttributeError):
        return


def export_draft_via_ui(
    draft_name: str,
    output_path: str | Path,
    *,
    resolution: str | int = "1080",
    fps: int = 30,
    timeout_sec: float = 1200.0,
    overwrite: bool = False,
    controller_cls: type[Any] | None = None,
) -> dict[str, Any]:
    """Export a Jianying draft via Windows UI Automation (`JianyingController`).

    Args:
        draft_name: Exact draft folder name shown on Jianying HomePage.
        output_path: Target MP4 file path.
        resolution: Export resolution (`"1080"`, `"2K"`, `"4K"`, etc.).
        fps: Export frame rate (`24`, `25`, `30`, `50`, `60`).
        timeout_sec: Maximum seconds to wait for Jianying export completion.
        overwrite: When False, fail cleanly if `output_path` already exists.
        controller_cls: Optional controller class override for testing.

    Returns:
        Structured dictionary with `success`, `output_path`, and media metadata
        on success, or `{"success": False, "error": ..., "fallback": "ffmpeg"}`
        on failure.
    """
    if not isinstance(draft_name, str) or not draft_name.strip():
        return {
            "success": False,
            "error": "draft_name must be a non-empty string",
            "fallback": "ffmpeg",
        }
    draft_name = draft_name.strip()

    try:
        res_enum = _normalize_resolution(resolution)
        fps_enum = _normalize_fps(fps)
    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc),
            "fallback": "ffmpeg",
            "draft_name": draft_name,
        }

    out = Path(output_path)
    if out.exists() and not overwrite:
        return {
            "success": False,
            "error": f"Output file already exists: {out} (pass overwrite=True to replace)",
            "fallback": "ffmpeg",
            "draft_name": draft_name,
            "output_path": str(out),
        }

    out.parent.mkdir(parents=True, exist_ok=True)

    # Check JianyingPro.exe is running before touching UIAutomation (unless mocked)
    if controller_cls is None:
        running = _list_running_target_processes()
        jy_running = any(p["name"].lower() == "jianyingpro.exe" for p in running)
        if not jy_running:
            return {
                "success": False,
                "error": (
                    "JianyingPro.exe is not running; open JianyingPro to HomePage "
                    "for Track 1 UI export or use Track 2 FFmpeg export."
                ),
                "fallback": "ffmpeg",
                "draft_name": draft_name,
                "output_path": str(out),
            }

    cls = controller_cls or JianyingController
    temp_out = out.with_name(
        f".{out.stem}_{uuid.uuid4().hex[:8]}_ui_tmp{out.suffix or '.mp4'}"
    )
    target_for_controller = temp_out if out.exists() else out

    controller: Any = None
    try:
        controller = cls()
        controller.export_draft(
            draft_name,
            output_path=str(target_for_controller),
            resolution=res_enum,
            framerate=fps_enum,
            timeout=float(timeout_sec),
        )
    except (
        AutomationError,
        DraftNotFound,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        TimeoutError,
    ) as exc:
        if temp_out.exists():
            try:
                temp_out.unlink()
            except OSError:
                pass
        return {
            "success": False,
            "error": f"Jianying UI export failed: {exc}",
            "fallback": "ffmpeg",
            "draft_name": draft_name,
            "output_path": str(out),
        }
    finally:
        _release_controller_topmost(controller)

    if not target_for_controller.is_file() or target_for_controller.stat().st_size == 0:
        if temp_out.exists():
            try:
                temp_out.unlink()
            except OSError:
                pass
        return {
            "success": False,
            "error": f"UI export produced missing or empty output file: {target_for_controller}",
            "fallback": "ffmpeg",
            "draft_name": draft_name,
            "output_path": str(out),
        }

    try:
        media_info = probe_media_info(target_for_controller)
    except PlanValidationError as exc:
        if temp_out.exists():
            try:
                temp_out.unlink()
            except OSError:
                pass
        return {
            "success": False,
            "error": f"Exported MP4 failed ffprobe validation: {exc}",
            "fallback": "ffmpeg",
            "draft_name": draft_name,
            "output_path": str(out),
        }

    if (
        not media_info.get("has_video")
        or not media_info.get("duration_us")
        or media_info["duration_us"] <= 0
    ):
        if temp_out.exists():
            try:
                temp_out.unlink()
            except OSError:
                pass
        return {
            "success": False,
            "error": f"Exported MP4 has no valid decodable video stream or zero duration: {media_info}",
            "fallback": "ffmpeg",
            "draft_name": draft_name,
            "output_path": str(out),
        }

    if target_for_controller != out:
        os.replace(target_for_controller, out)

    return {
        "success": True,
        "draft_name": draft_name,
        "output_path": str(out),
        "resolution": res_enum.value,
        "fps": fps,
        "duration_sec": round(media_info["duration_us"] / 1_000_000, 3),
        "width": media_info["width"],
        "height": media_info["height"],
        "has_audio": media_info["has_audio"],
        "size_bytes": out.stat().st_size,
    }


__all__ = ["export_draft_via_ui"]
