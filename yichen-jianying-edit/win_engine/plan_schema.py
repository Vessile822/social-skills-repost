"""Schema validation and plan adapters for `win-jianying-plan/v1`.

Supports:
- Strict validation and default normalization for `win-jianying-plan/v1`.
- Seamless upgrade from `jy14-headless-plan/v1` (`from_headless_v1`).
- Conversion from `jianying-compiled-plan/v1` produced by `edit_plan.py` (`from_compiled`).
"""

from __future__ import annotations

import contextlib
import copy
import json
import math
import re
import subprocess
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import resolve_jianying_paths
from .asset_catalog import resolve_filter, resolve_lut, resolve_transition

PLAN_SCHEMA = "win-jianying-plan/v1"
HEADLESS_V1_SCHEMA = "jy14-headless-plan/v1"
COMPILED_SCHEMA = "jianying-compiled-plan/v1"

SUPPORTED_FPS = frozenset({24, 25, 30, 50, 60})
STATIC_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class PlanValidationError(ValueError):
    """Raised when a `win-jianying-plan/v1` or source plan violates schema invariants."""


def _require_non_neg_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PlanValidationError(
            f"{label} must be a non-negative integer, got {value!r}"
        )
    return value


def _require_pos_int(value: Any, label: str) -> int:
    val = _require_non_neg_int(value, label)
    if val <= 0:
        raise PlanValidationError(f"{label} must be > 0, got {value!r}")
    return val


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanValidationError(f"{label} must be a number, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise PlanValidationError(f"{label} must be finite, got {value!r}")
    return result


def _require_range(
    value: Any,
    low: float,
    high: float,
    label: str,
) -> float:
    num = _require_finite_float(value, label)
    if num < low or num > high:
        raise PlanValidationError(f"{label} must be in [{low}, {high}], got {num!r}")
    return num


def is_static_image_path(path: str | Path) -> bool:
    """Return True if `path` has a supported static image extension."""
    return Path(str(path)).suffix.lower() in STATIC_IMAGE_EXTENSIONS


def probe_media_info(media_path: str | Path) -> dict[str, Any]:
    """Probe media width, height, duration_us, and stream presence via `ffprobe`.

    Args:
        media_path: Path to an audio, video, or image file.

    Returns:
        Dictionary containing `width`, `height`, `duration_us`, `has_video`, `has_audio`.

    Raises:
        PlanValidationError: If the file does not exist or `ffprobe` fails.
    """
    target = Path(media_path)
    if not target.is_file():
        raise PlanValidationError(f"Media file does not exist: {target}")

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(target),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise PlanValidationError("ffprobe is not installed or not on PATH") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise PlanValidationError(f"ffprobe failed for {target}: {stderr}") from exc

    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise PlanValidationError(
            f"ffprobe returned invalid JSON for {target}"
        ) from exc

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    width = None
    height = None
    if video_streams:
        vs = video_streams[0]
        raw_w = vs.get("width")
        raw_h = vs.get("height")
        if (
            isinstance(raw_w, int)
            and isinstance(raw_h, int)
            and raw_w > 0
            and raw_h > 0
        ):
            width, height = raw_w, raw_h

    duration_us: int | None = None
    raw_dur = fmt.get("duration")
    if raw_dur is None and video_streams:
        raw_dur = video_streams[0].get("duration")
    if raw_dur is None and audio_streams:
        raw_dur = audio_streams[0].get("duration")
    if raw_dur is not None:
        try:
            dur_s = float(raw_dur)
            if math.isfinite(dur_s) and dur_s > 0:
                duration_us = round(dur_s * 1_000_000)
        except (TypeError, ValueError):
            pass

    return {
        "width": width,
        "height": height,
        "duration_us": duration_us,
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
    }


def _validate_canvas(canvas: Any) -> dict[str, int]:
    if not isinstance(canvas, dict):
        raise PlanValidationError("canvas must be an object")
    width = _require_pos_int(canvas.get("width"), "canvas.width")
    height = _require_pos_int(canvas.get("height"), "canvas.height")
    fps = canvas.get("fps", 30)
    if isinstance(fps, bool) or not isinstance(fps, int) or fps not in SUPPORTED_FPS:
        raise PlanValidationError(
            f"canvas.fps must be one of {sorted(SUPPORTED_FPS)}, got {fps!r}"
        )
    return {"width": width, "height": height, "fps": fps}


def _normalize_video_segment(
    seg: Any,
    idx: int,
    track_label: str,
) -> dict[str, Any]:
    if not isinstance(seg, dict):
        raise PlanValidationError(f"{track_label}.segments[{idx}] must be an object")
    prefix = f"{track_label}.segments[{idx}]"

    source = seg.get("source")
    if not isinstance(source, str) or not source.strip() or "\x00" in source:
        raise PlanValidationError(f"{prefix}.source must be a non-empty path string")
    source = source.strip()

    start_us = _require_non_neg_int(seg.get("start_us"), f"{prefix}.start_us")
    duration_us = _require_pos_int(seg.get("duration_us"), f"{prefix}.duration_us")
    source_start_us = _require_non_neg_int(
        seg.get("source_start_us", 0), f"{prefix}.source_start_us"
    )
    speed = _require_range(seg.get("speed", 1.0), 0.1, 8.0, f"{prefix}.speed")

    static_img = is_static_image_path(source)
    if static_img:
        if abs(speed - 1.0) > 1e-6:
            raise PlanValidationError(
                f"{prefix}.speed must be 1.0 for static image {source!r}, got {speed}"
            )
        source_duration_us = _require_pos_int(
            seg.get("source_duration_us", duration_us),
            f"{prefix}.source_duration_us",
        )
    else:
        default_src_dur = round(duration_us * speed)
        source_duration_us = _require_pos_int(
            seg.get("source_duration_us", default_src_dur),
            f"{prefix}.source_duration_us",
        )
        expected_dur = source_duration_us / speed
        if abs(expected_dur - duration_us) > 2.0:
            raise PlanValidationError(
                f"{prefix}: source_duration_us / speed ({expected_dur:.2f}) "
                f"differs from duration_us ({duration_us}) by > 2 us"
            )

    volume = _require_range(seg.get("volume", 1.0), 0.0, 4.0, f"{prefix}.volume")
    x = _require_finite_float(seg.get("x", 0.0), f"{prefix}.x")
    y = _require_finite_float(seg.get("y", 0.0), f"{prefix}.y")
    scale = _require_finite_float(seg.get("scale", 1.0), f"{prefix}.scale")
    if scale <= 0.0:
        raise PlanValidationError(f"{prefix}.scale must be > 0, got {scale!r}")
    rotation = _require_finite_float(seg.get("rotation", 0.0), f"{prefix}.rotation")
    opacity = _require_range(seg.get("opacity", 1.0), 0.0, 1.0, f"{prefix}.opacity")

    raw_blend = seg.get("blend_mode")
    blend_mode: dict[str, Any] | None = None
    if raw_blend is not None:
        if isinstance(raw_blend, str):
            raw_blend = {"mode": raw_blend, "opacity": opacity}
        if not isinstance(raw_blend, dict):
            raise PlanValidationError(
                f"{prefix}.blend_mode must be an object or string"
            )
        mode_name = raw_blend.get("mode")
        if not isinstance(mode_name, str) or not mode_name.strip():
            raise PlanValidationError(
                f"{prefix}.blend_mode.mode must be a non-empty string"
            )
        blend_opacity = _require_range(
            raw_blend.get("opacity", opacity),
            0.0,
            1.0,
            f"{prefix}.blend_mode.opacity",
        )
        blend_mode = {"mode": mode_name.strip(), "opacity": blend_opacity}

    raw_lut = seg.get("lut")
    lut: dict[str, Any] | None = None
    if raw_lut is not None:
        if isinstance(raw_lut, str):
            raw_lut = {"path": raw_lut, "intensity": 1.0}
        if not isinstance(raw_lut, dict):
            raise PlanValidationError(f"{prefix}.lut must be an object or path string")
        lut_path = raw_lut.get("path")
        if not isinstance(lut_path, str) or not lut_path.strip():
            raise PlanValidationError(f"{prefix}.lut.path must be a non-empty string")
        lut_intensity = _require_range(
            raw_lut.get("intensity", 1.0), 0.0, 1.0, f"{prefix}.lut.intensity"
        )
        lut = {"path": lut_path.strip(), "intensity": lut_intensity}

    raw_filters = seg.get("filters") or []
    if not isinstance(raw_filters, list):
        raise PlanValidationError(f"{prefix}.filters must be a list")
    filters: list[dict[str, Any]] = []
    for f_idx, item in enumerate(raw_filters):
        if isinstance(item, str):
            item = {"name": item, "intensity": 1.0}
        if not isinstance(item, dict):
            raise PlanValidationError(f"{prefix}.filters[{f_idx}] must be an object")
        f_name = item.get("name")
        if not isinstance(f_name, str) or not f_name.strip():
            raise PlanValidationError(
                f"{prefix}.filters[{f_idx}].name must be a non-empty string"
            )
        f_intensity = _require_range(
            item.get("intensity", 1.0),
            0.0,
            1.0,
            f"{prefix}.filters[{f_idx}].intensity",
        )
        filters.append({"name": f_name.strip(), "intensity": f_intensity})

    raw_tr = seg.get("transition_out")
    transition_out: dict[str, Any] | None = None
    if raw_tr is not None:
        if not isinstance(raw_tr, dict):
            raise PlanValidationError(f"{prefix}.transition_out must be an object")
        tr_name = raw_tr.get("name")
        if not isinstance(tr_name, str) or not tr_name.strip():
            raise PlanValidationError(
                f"{prefix}.transition_out.name must be a non-empty string"
            )
        tr_dur = _require_pos_int(
            raw_tr.get("duration_us"), f"{prefix}.transition_out.duration_us"
        )
        transition_out = {"name": tr_name.strip(), "duration_us": tr_dur}

    normalized: dict[str, Any] = {
        "source": source,
        "start_us": start_us,
        "duration_us": duration_us,
        "source_start_us": source_start_us,
        "source_duration_us": source_duration_us,
        "speed": speed,
        "volume": volume,
        "x": x,
        "y": y,
        "scale": scale,
        "rotation": rotation,
        "opacity": opacity,
    }
    if blend_mode is not None:
        normalized["blend_mode"] = blend_mode
    if lut is not None:
        normalized["lut"] = lut
    if filters:
        normalized["filters"] = filters
    if transition_out is not None:
        normalized["transition_out"] = transition_out
    return normalized


def _validate_video_track(
    track: dict[str, Any],
    track_idx: int,
    is_main: bool,
) -> dict[str, Any]:
    track_name = str(
        track.get("name") or ("VideoTrack" if is_main else f"OverlayTrack{track_idx}")
    )
    raw_segments = track.get("segments")
    if not isinstance(raw_segments, list):
        raise PlanValidationError(f"tracks[{track_idx}].segments must be a list")

    segments = [
        _normalize_video_segment(seg, i, f"tracks[{track_idx}]")
        for i, seg in enumerate(raw_segments)
    ]

    if is_main and segments:
        if segments[0]["start_us"] != 0:
            raise PlanValidationError(
                f"Main video track first segment must start at 0 us, got {segments[0]['start_us']}"
            )
        cursor = 0
        for i, seg in enumerate(segments):
            if seg["start_us"] != cursor:
                raise PlanValidationError(
                    f"Main video track must be contiguous without gaps or overlaps: "
                    f"segment[{i}] starts at {seg['start_us']}, expected {cursor}"
                )
            cursor += seg["duration_us"]
    else:
        cursor = 0
        for i, seg in enumerate(segments):
            if seg["start_us"] < cursor:
                raise PlanValidationError(
                    f"tracks[{track_idx}].segments[{i}] overlaps previous segment "
                    f"(start_us={seg['start_us']} < prev_end={cursor})"
                )
            cursor = seg["start_us"] + seg["duration_us"]

    # Validate transition_out contiguity & duration bounds on every video track
    for i, seg in enumerate(segments):
        tr = seg.get("transition_out")
        if tr is None:
            continue
        if i == len(segments) - 1:
            raise PlanValidationError(
                f"tracks[{track_idx}].segments[{i}].transition_out is forbidden on the last segment"
            )
        next_seg = segments[i + 1]
        seg_end = seg["start_us"] + seg["duration_us"]
        if next_seg["start_us"] != seg_end:
            raise PlanValidationError(
                f"tracks[{track_idx}].segments[{i}].transition_out requires strictly "
                f"contiguous next segment (expected start_us={seg_end}, got {next_seg['start_us']})"
            )
        max_tr = min(seg["duration_us"], next_seg["duration_us"])
        if tr["duration_us"] > max_tr:
            raise PlanValidationError(
                f"tracks[{track_idx}].segments[{i}].transition_out.duration_us "
                f"({tr['duration_us']}) exceeds adjacent segment min duration ({max_tr})"
            )

    return {"type": "video", "name": track_name, "segments": segments}


def _validate_filter_track(track: dict[str, Any], track_idx: int) -> dict[str, Any]:
    track_name = str(track.get("name") or "FilterTrack")
    raw_segments = track.get("segments")
    if not isinstance(raw_segments, list):
        raise PlanValidationError(f"tracks[{track_idx}].segments must be a list")

    segments: list[dict[str, Any]] = []
    cursor = 0
    for i, seg in enumerate(raw_segments):
        prefix = f"tracks[{track_idx}].segments[{i}]"
        if not isinstance(seg, dict):
            raise PlanValidationError(f"{prefix} must be an object")

        raw_name = seg.get("name")
        raw_lut = seg.get("lut")
        if isinstance(raw_lut, dict):
            raw_lut = raw_lut.get("path")

        has_name = isinstance(raw_name, str) and bool(raw_name.strip())
        has_lut = isinstance(raw_lut, str) and bool(raw_lut.strip())
        if raw_name is not None and not isinstance(raw_name, str):
            raise PlanValidationError(f"{prefix}.name must be a string or null")
        if raw_lut is not None and not isinstance(raw_lut, str):
            raise PlanValidationError(f"{prefix}.lut must be a string or null")
        if has_name == has_lut:
            raise PlanValidationError(
                f"{prefix} must specify exactly one of 'name' or 'lut' (mutually exclusive)"
            )

        start_us = _require_non_neg_int(seg.get("start_us"), f"{prefix}.start_us")
        duration_us = _require_pos_int(seg.get("duration_us"), f"{prefix}.duration_us")
        if start_us < cursor:
            raise PlanValidationError(
                f"{prefix} overlaps previous filter segment ({start_us} < {cursor})"
            )
        cursor = start_us + duration_us

        intensity = _require_range(
            seg.get("intensity", 1.0), 0.0, 1.0, f"{prefix}.intensity"
        )

        raw_kfs = seg.get("keyframes") or []
        if not isinstance(raw_kfs, list):
            raise PlanValidationError(f"{prefix}.keyframes must be a list")
        keyframes: list[dict[str, Any]] = []
        prev_at = -1
        for k_idx, kf in enumerate(raw_kfs):
            if not isinstance(kf, dict):
                raise PlanValidationError(
                    f"{prefix}.keyframes[{k_idx}] must be an object"
                )
            at_us = _require_non_neg_int(
                kf.get("at_us"), f"{prefix}.keyframes[{k_idx}].at_us"
            )
            if at_us > duration_us:
                raise PlanValidationError(
                    f"{prefix}.keyframes[{k_idx}].at_us ({at_us}) exceeds duration_us ({duration_us})"
                )
            if at_us <= prev_at:
                raise PlanValidationError(
                    f"{prefix}.keyframes[{k_idx}].at_us ({at_us}) must be strictly increasing"
                )
            prev_at = at_us
            val = _require_range(
                kf.get("value"), 0.0, 1.0, f"{prefix}.keyframes[{k_idx}].value"
            )
            keyframes.append({"at_us": at_us, "value": val})

        norm_seg: dict[str, Any] = {
            "name": raw_name.strip() if has_name else None,
            "lut": raw_lut.strip() if has_lut else None,
            "start_us": start_us,
            "duration_us": duration_us,
            "intensity": intensity,
        }
        if keyframes:
            norm_seg["keyframes"] = keyframes
        segments.append(norm_seg)

    return {"type": "filter", "name": track_name, "segments": segments}


def _validate_text_track(track: dict[str, Any], track_idx: int) -> dict[str, Any]:
    track_name = str(track.get("name") or "SubtitleTrack")
    raw_segments = track.get("segments")
    if not isinstance(raw_segments, list):
        raise PlanValidationError(f"tracks[{track_idx}].segments must be a list")

    segments: list[dict[str, Any]] = []
    cursor = 0
    for i, seg in enumerate(raw_segments):
        prefix = f"tracks[{track_idx}].segments[{i}]"
        if not isinstance(seg, dict):
            raise PlanValidationError(f"{prefix} must be an object")

        text = seg.get("text")
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise PlanValidationError(f"{prefix}.text must be a non-empty string")
        start_us = _require_non_neg_int(seg.get("start_us"), f"{prefix}.start_us")
        duration_us = _require_pos_int(seg.get("duration_us"), f"{prefix}.duration_us")
        if start_us < cursor:
            raise PlanValidationError(
                f"{prefix} overlaps previous text segment ({start_us} < {cursor})"
            )
        cursor = start_us + duration_us

        size = _require_finite_float(seg.get("size", 6.0), f"{prefix}.size")
        if size <= 0.0:
            raise PlanValidationError(f"{prefix}.size must be > 0, got {size!r}")
        x = _require_finite_float(seg.get("x", 0.0), f"{prefix}.x")
        y = _require_finite_float(seg.get("y", -0.78), f"{prefix}.y")

        color = str(seg.get("color") or "#FFFFFF")
        if not HEX_COLOR_RE.match(color):
            raise PlanValidationError(f"{prefix}.color must be #RRGGBB, got {color!r}")
        border_color = str(seg.get("border_color") or "#000000")
        if not HEX_COLOR_RE.match(border_color):
            raise PlanValidationError(
                f"{prefix}.border_color must be #RRGGBB, got {border_color!r}"
            )
        border_width = _require_finite_float(
            seg.get("border_width", 0.05), f"{prefix}.border_width"
        )
        if border_width < 0.0:
            raise PlanValidationError(
                f"{prefix}.border_width must be >= 0, got {border_width!r}"
            )

        font_path = seg.get("font_path")
        if font_path is not None and (
            not isinstance(font_path, str) or not font_path.strip()
        ):
            raise PlanValidationError(
                f"{prefix}.font_path must be a non-empty string or null"
            )

        segments.append(
            {
                "text": text.strip(),
                "start_us": start_us,
                "duration_us": duration_us,
                "size": size,
                "x": x,
                "y": y,
                "color": color,
                "border_color": border_color,
                "border_width": border_width,
                "font_path": font_path.strip() if isinstance(font_path, str) else None,
            }
        )

    return {"type": "text", "name": track_name, "segments": segments}


def _validate_audio_track(track: dict[str, Any], track_idx: int) -> dict[str, Any]:
    track_name = str(track.get("name") or "AudioTrack")
    raw_segments = track.get("segments")
    if not isinstance(raw_segments, list):
        raise PlanValidationError(f"tracks[{track_idx}].segments must be a list")

    segments: list[dict[str, Any]] = []
    cursor = 0
    for i, seg in enumerate(raw_segments):
        prefix = f"tracks[{track_idx}].segments[{i}]"
        if not isinstance(seg, dict):
            raise PlanValidationError(f"{prefix} must be an object")

        source = seg.get("source")
        if not isinstance(source, str) or not source.strip() or "\x00" in source:
            raise PlanValidationError(
                f"{prefix}.source must be a non-empty path string"
            )

        start_us = _require_non_neg_int(seg.get("start_us"), f"{prefix}.start_us")
        duration_us = _require_pos_int(seg.get("duration_us"), f"{prefix}.duration_us")
        if start_us < cursor:
            raise PlanValidationError(
                f"{prefix} overlaps previous audio segment ({start_us} < {cursor})"
            )
        cursor = start_us + duration_us

        source_start_us = _require_non_neg_int(
            seg.get("source_start_us", 0), f"{prefix}.source_start_us"
        )
        speed = _require_range(seg.get("speed", 1.0), 0.1, 8.0, f"{prefix}.speed")
        source_duration_us = _require_pos_int(
            seg.get("source_duration_us", round(duration_us * speed)),
            f"{prefix}.source_duration_us",
        )
        expected_dur = source_duration_us / speed
        if abs(expected_dur - duration_us) > 2.0:
            raise PlanValidationError(
                f"{prefix}: source_duration_us / speed ({expected_dur:.2f}) "
                f"differs from duration_us ({duration_us}) by > 2 us"
            )

        volume = _require_range(seg.get("volume", 1.0), 0.0, 4.0, f"{prefix}.volume")
        fade_in_us = _require_non_neg_int(
            seg.get("fade_in_us", 0), f"{prefix}.fade_in_us"
        )
        fade_out_us = _require_non_neg_int(
            seg.get("fade_out_us", 0), f"{prefix}.fade_out_us"
        )
        if fade_in_us > duration_us or fade_out_us > duration_us:
            raise PlanValidationError(
                f"{prefix}: fade_in_us/fade_out_us cannot exceed segment duration_us"
            )

        segments.append(
            {
                "source": source.strip(),
                "start_us": start_us,
                "duration_us": duration_us,
                "source_start_us": source_start_us,
                "source_duration_us": source_duration_us,
                "speed": speed,
                "volume": volume,
                "fade_in_us": fade_in_us,
                "fade_out_us": fade_out_us,
            }
        )

    return {"type": "audio", "name": track_name, "segments": segments}


def from_headless_v1(plan_json: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a `jy14-headless-plan/v1` dictionary to `win-jianying-plan/v1`.

    Args:
        plan_json: Parsed `jy14-headless-plan/v1` plan dictionary.

    Returns:
        Validated `win-jianying-plan/v1` dictionary.

    Raises:
        PlanValidationError: If `plan_json` is not a valid `jy14-headless-plan/v1` plan.
    """
    if not isinstance(plan_json, dict):
        raise PlanValidationError("Headless v1 plan must be a JSON object")
    if plan_json.get("schema") != HEADLESS_V1_SCHEMA:
        raise PlanValidationError(
            f"Expected schema {HEADLESS_V1_SCHEMA!r}, got {plan_json.get('schema')!r}"
        )

    upgraded = copy.deepcopy(plan_json)
    upgraded["schema"] = PLAN_SCHEMA
    metadata = dict(upgraded.get("metadata") or {})
    metadata.setdefault("upgraded_from", HEADLESS_V1_SCHEMA)
    upgraded["metadata"] = metadata
    return validate_plan(upgraded)


def validate_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a `win-jianying-plan/v1` (or `jy14-headless-plan/v1`) plan.

    Args:
        plan: Raw plan dictionary.

    Returns:
        Normalized `win-jianying-plan/v1` dictionary with all defaults populated
        and optional `metadata` preserved.

    Raises:
        PlanValidationError: If any schema invariant fails.
    """
    if not isinstance(plan, dict):
        raise PlanValidationError("Plan must be a JSON object")

    schema = plan.get("schema")
    if schema == HEADLESS_V1_SCHEMA:
        return from_headless_v1(plan)
    if schema != PLAN_SCHEMA:
        raise PlanValidationError(
            f"Unsupported plan schema {schema!r}; expected {PLAN_SCHEMA!r}"
        )

    name = plan.get("name")
    if not isinstance(name, str) or not name.strip() or "\x00" in name:
        raise PlanValidationError("Plan 'name' must be a non-empty string")

    canvas = _validate_canvas(plan.get("canvas"))

    raw_tracks = plan.get("tracks")
    if not isinstance(raw_tracks, list):
        raise PlanValidationError("Plan 'tracks' must be a list")

    tracks: list[dict[str, Any]] = []
    seen_main_video = False
    for idx, track in enumerate(raw_tracks):
        if not isinstance(track, dict):
            raise PlanValidationError(f"tracks[{idx}] must be an object")
        t_type = track.get("type")
        if t_type == "video":
            norm_track = _validate_video_track(track, idx, is_main=not seen_main_video)
            seen_main_video = True
        elif t_type == "filter":
            norm_track = _validate_filter_track(track, idx)
        elif t_type == "text":
            norm_track = _validate_text_track(track, idx)
        elif t_type == "audio":
            norm_track = _validate_audio_track(track, idx)
        else:
            raise PlanValidationError(
                f"tracks[{idx}].type must be one of video/filter/text/audio, got {t_type!r}"
            )
        tracks.append(norm_track)

    result: dict[str, Any] = {
        "schema": PLAN_SCHEMA,
        "name": name.strip(),
        "canvas": canvas,
        "tracks": tracks,
    }
    if "metadata" in plan and plan["metadata"] is not None:
        if not isinstance(plan["metadata"], dict):
            raise PlanValidationError("Plan 'metadata' must be an object when provided")
        result["metadata"] = copy.deepcopy(plan["metadata"])
    return result


def parse_canvas_spec(canvas_spec: str) -> tuple[int, int]:
    """Parse a `WIDTHxHEIGHT` string (e.g. `1920x1080` or `1080x1920`)."""
    match = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", canvas_spec)
    if not match:
        raise PlanValidationError(
            f"Invalid canvas specification {canvas_spec!r}; expected WIDTHxHEIGHT (e.g. 1920x1080)"
        )
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise PlanValidationError(
            f"Canvas dimensions must be > 0, got {width}x{height}"
        )
    return width, height


def _find_cached_sound(name: str) -> str | None:
    """Best-effort search for a local cached audio file matching `name` under Jianying User Data."""
    paths = resolve_jianying_paths()
    user_data = paths.get("user_data_dir")
    if not isinstance(user_data, Path) or not user_data.is_dir():
        return None
    cache_roots = [
        user_data / "Cache",
        user_data / "Resources" / "audio",
    ]
    audio_exts = {".wav", ".mp3", ".m4a", ".aac", ".flac"}
    for root in cache_roots:
        if not root.is_dir():
            continue
        for candidate in root.rglob("*"):
            if (
                candidate.is_file()
                and candidate.suffix.lower() in audio_exts
                and name in candidate.stem
            ):
                return str(candidate)
    return None


def _probe_audio_duration_us(audio_path: str | Path) -> int | None:
    """Probe audio file duration in microseconds via `ffprobe`, `pymediainfo`, or `wave`."""
    target = Path(audio_path)
    if not target.is_file():
        raise PlanValidationError(f"Resolved sfx audio file does not exist: {target}")

    try:
        info = probe_media_info(target)
        if info.get("duration_us") is not None:
            return int(info["duration_us"])
    except PlanValidationError:
        pass

    with contextlib.suppress(ImportError, OSError, ValueError, TypeError):
        import pymediainfo

        if pymediainfo.MediaInfo.can_parse():
            mi = pymediainfo.MediaInfo.parse(str(target))
            tracks = list(getattr(mi, "audio_tracks", []) or []) or list(
                getattr(mi, "general_tracks", []) or []
            )
            for tr in tracks:
                raw_ms = getattr(tr, "duration", None)
                if raw_ms is not None and str(raw_ms).strip():
                    dur_ms = float(str(raw_ms).strip())
                    if math.isfinite(dur_ms):
                        return round(dur_ms * 1000)

    if target.suffix.lower() == ".wav":
        with (
            contextlib.suppress(OSError, wave.Error, ZeroDivisionError),
            wave.open(str(target), "rb") as wf,
        ):
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0:
                return round(frames * 1_000_000 / rate)

    return None


def from_compiled(
    compiled_json: dict[str, Any],
    *,
    name: str | None = None,
    canvas: str | tuple[int, int] | None = None,
    lut: str | None = None,
    lut_intensity: float = 1.0,
    filter_name: str | None = None,
    filter_intensity: float = 1.0,
    transition: str | None = None,
    transition_duration_us: int | None = None,
    bgm: str | Path | None = None,
    bgm_volume: float = 0.15,
    allow_missing_sfx: bool = False,
    sfx_resolver: Callable[[dict[str, Any]], str | Path | None] | None = None,
) -> dict[str, Any]:
    """Convert `jianying-compiled-plan/v1` (from `edit_plan.py`) into `win-jianying-plan/v1`.

    Args:
        compiled_json: Parsed `jianying-compiled-plan/v1` dictionary.
        name: Draft project name. Defaults to source stem.
        canvas: Optional `(width, height)` tuple or `"WIDTHxHEIGHT"` string.
            If omitted, `ffprobe` inspects `compiled_json["source"]`.
        lut: Optional `.cube` LUT path or query from `LutImportCfg.json`.
        lut_intensity: LUT intensity in `[0.0, 1.0]`.
        filter_name: Optional built-in Jianying filter name.
        filter_intensity: Filter intensity in `[0.0, 1.0]`.
        transition: Optional transition name applied between consecutive video segments.
        transition_duration_us: Optional transition duration override in microseconds.
        bgm: Optional local BGM audio path.
        bgm_volume: BGM linear gain in `[0.0, 4.0]`.
        allow_missing_sfx: If True, warn and omit unresolved `sfx` cues instead of raising.
        sfx_resolver: Optional callable `(sfx_cue) -> path | None` for testing or custom caches.

    Returns:
        Validated `win-jianying-plan/v1` dictionary.
    """
    if (
        not isinstance(compiled_json, dict)
        or compiled_json.get("schema") != COMPILED_SCHEMA
    ):
        raise PlanValidationError(
            f"Expected {COMPILED_SCHEMA!r}, got {compiled_json.get('schema') if isinstance(compiled_json, dict) else type(compiled_json).__name__!r}"
        )

    source = compiled_json.get("source")
    if not isinstance(source, str) or not source.strip():
        raise PlanValidationError("Compiled plan missing 'source'")
    source_path = str(source).strip()

    fps = compiled_json.get("fps")
    if isinstance(fps, bool) or not isinstance(fps, int) or fps not in SUPPORTED_FPS:
        raise PlanValidationError(f"Unsupported compiled fps: {fps!r}")
    speed = _require_range(compiled_json.get("speed", 1.0), 0.1, 8.0, "compiled.speed")
    voice_volume = _require_range(
        compiled_json.get("voice_volume", 1.0), 0.0, 4.0, "compiled.voice_volume"
    )

    ranges = compiled_json.get("ranges")
    if not isinstance(ranges, list) or not ranges:
        raise PlanValidationError("Compiled plan must contain non-empty 'ranges'")

    if canvas is None:
        info = probe_media_info(source_path)
        if not info["width"] or not info["height"]:
            raise PlanValidationError(
                f"Could not detect video dimensions via ffprobe for {source_path}; pass --canvas WxH"
            )
        width, height = info["width"], info["height"]
    elif isinstance(canvas, str):
        width, height = parse_canvas_spec(canvas)
    else:
        width, height = int(canvas[0]), int(canvas[1])

    resolved_lut = resolve_lut(lut) if lut else None
    resolved_filter = resolve_filter(filter_name) if filter_name else None
    resolved_tr = resolve_transition(transition) if transition else None

    video_segments: list[dict[str, Any]] = []
    for idx, r in enumerate(ranges):
        if not isinstance(r, dict):
            raise PlanValidationError(f"compiled.ranges[{idx}] must be an object")
        seg: dict[str, Any] = {
            "source": source_path,
            "start_us": _require_non_neg_int(
                r.get("target_start_us"), f"ranges[{idx}].target_start_us"
            ),
            "duration_us": _require_pos_int(
                r.get("target_duration_us"), f"ranges[{idx}].target_duration_us"
            ),
            "source_start_us": _require_non_neg_int(
                r.get("source_start_us"), f"ranges[{idx}].source_start_us"
            ),
            "source_duration_us": _require_pos_int(
                r.get("source_duration_us"), f"ranges[{idx}].source_duration_us"
            ),
            "speed": speed,
            "volume": voice_volume,
        }
        if resolved_lut is not None:
            seg["lut"] = {
                "path": resolved_lut["path"],
                "intensity": _require_range(lut_intensity, 0.0, 1.0, "lut_intensity"),
            }
        if resolved_filter is not None:
            seg["filters"] = [
                {
                    "name": resolved_filter["name"],
                    "intensity": _require_range(
                        filter_intensity, 0.0, 1.0, "filter_intensity"
                    ),
                }
            ]
        video_segments.append(seg)

    if resolved_tr is not None and len(video_segments) >= 2:
        default_tr_dur = transition_duration_us or int(
            resolved_tr.get("default_duration_us") or 500_000
        )
        for i in range(len(video_segments) - 1):
            max_allowed = min(
                video_segments[i]["duration_us"],
                video_segments[i + 1]["duration_us"],
            )
            tr_dur = min(default_tr_dur, max_allowed)
            if tr_dur > 0:
                video_segments[i]["transition_out"] = {
                    "name": resolved_tr["name"],
                    "duration_us": tr_dur,
                }

    tracks: list[dict[str, Any]] = [
        {"type": "video", "name": "VideoTrack", "segments": video_segments}
    ]

    subtitles = compiled_json.get("subtitles") or []
    if subtitles:
        text_segments: list[dict[str, Any]] = []
        for idx, sub in enumerate(subtitles):
            start_us = _require_non_neg_int(
                sub.get("start_us"), f"subtitles[{idx}].start_us"
            )
            end_us = _require_pos_int(sub.get("end_us"), f"subtitles[{idx}].end_us")
            if end_us <= start_us:
                raise PlanValidationError(f"subtitles[{idx}] end_us <= start_us")
            text_segments.append(
                {
                    "text": str(sub.get("text") or "").strip(),
                    "start_us": start_us,
                    "duration_us": end_us - start_us,
                }
            )
        tracks.append(
            {"type": "text", "name": "SubtitleTrack", "segments": text_segments}
        )

    warnings: list[str] = []
    skipped_sfx: list[dict[str, Any]] = []
    sfx_tracks: list[list[dict[str, Any]]] = []
    for cue in compiled_json.get("sfx") or []:
        cue_name = str(cue.get("name") or "").strip()
        resolved_sfx_path = (
            sfx_resolver(cue)
            if sfx_resolver is not None
            else _find_cached_sound(cue_name)
        )
        if resolved_sfx_path:
            requested_dur_us = _require_pos_int(
                cue.get("duration_us"), "sfx.duration_us"
            )
            source_start_us = _require_non_neg_int(
                cue.get("source_start_us", 0), "sfx.source_start_us"
            )
            actual_dur_us = _probe_audio_duration_us(resolved_sfx_path)
            if actual_dur_us is not None:
                if actual_dur_us <= 0:
                    raise PlanValidationError(
                        f"Resolved sfx audio {resolved_sfx_path} has non-positive duration ({actual_dur_us} us)"
                    )
                available_us = actual_dur_us - source_start_us
                if available_us <= 0:
                    raise PlanValidationError(
                        f"Resolved sfx audio {resolved_sfx_path} is shorter ({actual_dur_us} us) "
                        f"than source_start_us ({source_start_us} us)"
                    )
                clamped_dur_us = min(requested_dur_us, available_us)
                if clamped_dur_us < requested_dur_us:
                    warnings.append(
                        f"Clamped sfx cue {cue_name!r} duration from {requested_dur_us} us "
                        f"to {clamped_dur_us} us to match {Path(resolved_sfx_path).name}"
                    )
            else:
                clamped_dur_us = requested_dur_us

            sfx_seg = {
                "source": str(resolved_sfx_path),
                "start_us": _require_non_neg_int(cue.get("start_us"), "sfx.start_us"),
                "duration_us": clamped_dur_us,
                "source_start_us": source_start_us,
                "source_duration_us": clamped_dur_us,
                "volume": _require_range(
                    cue.get("volume", 0.13), 0.0, 4.0, "sfx.volume"
                ),
            }
            # Place on non-overlapping sfx audio track
            placed = False
            for bucket in sfx_tracks:
                last = bucket[-1]
                if sfx_seg["start_us"] >= last["start_us"] + last["duration_us"]:
                    bucket.append(sfx_seg)
                    placed = True
                    break
            if not placed:
                sfx_tracks.append([sfx_seg])
        else:
            if not allow_missing_sfx:
                raise PlanValidationError(
                    f"Compiled plan references sfx {cue_name!r} which was not found in local audio cache. "
                    "Pass allow_missing_sfx=True (--allow-missing-sfx) to omit with warning."
                )
            warnings.append(
                f"Omitted unresolved sfx cue {cue_name!r} at {cue.get('start_us')} us"
            )
            skipped_sfx.append(dict(cue))

    for t_idx, bucket in enumerate(sfx_tracks, start=1):
        track_name = "SfxTrack" if t_idx == 1 else f"SfxTrack{t_idx}"
        tracks.append({"type": "audio", "name": track_name, "segments": bucket})

    if bgm is not None:
        bgm_path = Path(bgm)
        if not bgm_path.is_file():
            raise PlanValidationError(f"BGM audio file does not exist: {bgm_path}")
        total_video_us = sum(seg["duration_us"] for seg in video_segments)
        bgm_info = probe_media_info(bgm_path)
        bgm_dur = bgm_info["duration_us"] or total_video_us
        seg_dur = min(total_video_us, bgm_dur)
        fade = min(500_000, seg_dur // 4)
        tracks.append(
            {
                "type": "audio",
                "name": "BgmTrack",
                "segments": [
                    {
                        "source": str(bgm_path.resolve()),
                        "start_us": 0,
                        "duration_us": seg_dur,
                        "source_start_us": 0,
                        "source_duration_us": seg_dur,
                        "volume": _require_range(bgm_volume, 0.0, 4.0, "bgm_volume"),
                        "fade_in_us": fade,
                        "fade_out_us": fade,
                    }
                ],
            }
        )

    plan_name = (name or Path(source_path).stem or "Compiled_Project").strip()
    metadata: dict[str, Any] = {
        "source_schema": COMPILED_SCHEMA,
        "source_sha256": compiled_json.get("source_sha256"),
    }
    if warnings:
        metadata["warnings"] = warnings
    if skipped_sfx:
        metadata["skipped_sfx"] = skipped_sfx

    return validate_plan(
        {
            "schema": PLAN_SCHEMA,
            "name": plan_name,
            "canvas": {"width": width, "height": height, "fps": fps},
            "tracks": tracks,
            "metadata": metadata,
        }
    )


__all__ = [
    "COMPILED_SCHEMA",
    "HEADLESS_V1_SCHEMA",
    "PLAN_SCHEMA",
    "STATIC_IMAGE_EXTENSIONS",
    "SUPPORTED_FPS",
    "PlanValidationError",
    "from_compiled",
    "from_headless_v1",
    "is_static_image_path",
    "parse_canvas_spec",
    "probe_media_info",
    "validate_plan",
]
