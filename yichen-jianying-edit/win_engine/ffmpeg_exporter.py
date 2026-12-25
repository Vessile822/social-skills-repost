"""Track 2 FFmpeg NVENC renderer and `manifest.json` writer for `win_engine`.

Renders validated `win-jianying-plan/v1` (or upgraded `jy14-headless-plan/v1`)
timelines directly via FFmpeg with NVIDIA NVENC (`h264_nvenc` @ 10Mbps default
`fast`, `hevc_nvenc` @ 25Mbps `high`) and automatic `libx264` CPU fallback when
NVENC is unavailable or fails with `allow_cpu_fallback=True`.

Visual and audio parity features:
- Main video track with video clips and static images (`-loop 1`).
- Speed (`setpts` + chained `atempo` over `[0.1, 8.0]`), canvas scale/pad, fps/SAR
  normalization, and synthesized silent stereo audio (`anullsrc`) for silent or
  image clips.
- Transitions (`transition_out`) via `xfade` + `acrossfade` with warning fallback
  to `fade` for Jianying-exclusive transitions.
- Segment-level and global `filter`-track 3D `.cube` LUTs (`lut3d`) with
  intensity blending in `[0.0, 1.0]`, plus explicit warnings for built-in
  Jianying cloud/client filters that only run in Track 1.
- Overlay / PiP tracks with position (`x`/`y`), `scale`, `rotation`, `opacity`,
  and all 10 `MixMode.json` blend modes composited onto full-canvas `gbrp`
  layers via `blend` + `maskedmerge` (preserving transparent margins and alpha).
- UTF-8 `.ass` subtitle generation and burn-in (`ass`).
- Multi-track audio mixing (`amix` with `normalize=0`, `adelay`, `afade`).
- `ffprobe` output validation and `win-jianying-manifest/v1` writer.
"""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .asset_catalog import NORMAL_MIX_MODE, VERIFIED_MIX_MODES, _normalize_key
from .plan_schema import is_static_image_path, validate_plan

MANIFEST_SCHEMA = "win-jianying-manifest/v1"

PRESETS: dict[str, dict[str, Any]] = {
    "fast": {
        "codec": "h264_nvenc",
        "target_bitrate": "10M",
        "maxrate": "12M",
        "bufsize": "20M",
        "cq": 20,
        "video_args": [
            "-c:v",
            "h264_nvenc",
            "-rc",
            "vbr",
            "-cq",
            "20",
            "-b:v",
            "10M",
            "-maxrate",
            "12M",
            "-bufsize",
            "20M",
            "-pix_fmt",
            "yuv420p",
        ],
    },
    "high": {
        "codec": "hevc_nvenc",
        "target_bitrate": "25M",
        "maxrate": "30M",
        "bufsize": "50M",
        "cq": 18,
        "video_args": [
            "-c:v",
            "hevc_nvenc",
            "-rc",
            "vbr",
            "-cq",
            "18",
            "-b:v",
            "25M",
            "-maxrate",
            "30M",
            "-bufsize",
            "50M",
            "-pix_fmt",
            "yuv420p",
            "-tag:v",
            "hvc1",
        ],
    },
}

_CPU_FALLBACK_ARGS: dict[str, list[str]] = {
    "fast": [
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-b:v",
        "10M",
        "-maxrate",
        "12M",
        "-bufsize",
        "20M",
        "-pix_fmt",
        "yuv420p",
    ],
    "high": [
        "-c:v",
        "libx264",
        "-preset",
        "slow",
        "-b:v",
        "25M",
        "-maxrate",
        "30M",
        "-bufsize",
        "50M",
        "-pix_fmt",
        "yuv420p",
    ],
}

# Exact transition name mappings (keys normalized via _normalize_key)
_TRANSITION_XFADE_MAP: dict[str, str] = {
    "叠化": "fade",
    "dissolve": "fade",
    "淡入淡出": "fade",
    "fade": "fade",
    "闪黑": "fadeblack",
    "flashblack": "fadeblack",
    "fadeblack": "fadeblack",
    "黑场过渡": "fadeblack",
    "闪白": "fadewhite",
    "flashwhite": "fadewhite",
    "fadewhite": "fadewhite",
    "白场过渡": "fadewhite",
    "向左擦除": "wipeleft",
    "左擦除": "wipeleft",
    "擦除": "wipeleft",
    "wipeleft": "wipeleft",
    "向右擦除": "wiperight",
    "右擦除": "wiperight",
    "wiperight": "wiperight",
    "向上擦除": "wipeup",
    "上擦除": "wipeup",
    "wipeup": "wipeup",
    "向下擦除": "wipedown",
    "下擦除": "wipedown",
    "wipedown": "wipedown",
    "推拉": "slideleft",
    "向左推拉": "slideleft",
    "向左滑动": "slideleft",
    "左推拉": "slideleft",
    "slideleft": "slideleft",
    "向右推拉": "slideright",
    "向右滑动": "slideright",
    "右推拉": "slideright",
    "slideright": "slideright",
    "向上推拉": "slideup",
    "向上滑动": "slideup",
    "slideup": "slideup",
    "向下推拉": "slidedown",
    "向下滑动": "slidedown",
    "slidedown": "slidedown",
    "圆形扩展": "circleopen",
    "circleopen": "circleopen",
    "圆形收缩": "circleclose",
    "circleclose": "circleclose",
    "中心放大": "zoomin",
    "zoomin": "zoomin",
    "像素化": "pixelize",
    "pixelize": "pixelize",
}


class FFmpegExportError(RuntimeError):
    """Raised when Track 2 FFmpeg rendering or `ffprobe` validation fails."""


def detect_ffmpeg_encoders(ffmpeg_bin: str = "ffmpeg") -> set[str]:
    """Return the set of encoder names reported by `ffmpeg -hide_banner -encoders`.

    Args:
        ffmpeg_bin: Path or command name for the FFmpeg executable.

    Returns:
        Set of available encoder identifiers (e.g., `{"h264_nvenc", "hevc_nvenc", "libx264"}`).

    Raises:
        FFmpegExportError: If FFmpeg cannot be invoked.
    """
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except FileNotFoundError as exc:
        raise FFmpegExportError(f"FFmpeg executable not found: {ffmpeg_bin!r}") from exc
    except subprocess.CalledProcessError as exc:
        raise FFmpegExportError(
            f"Failed to query FFmpeg encoders: {(exc.stderr or '').strip()}"
        ) from exc

    encoders: set[str] = set()
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("-", "Encoders")):
            continue
        parts = stripped.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in {"V", "A", "S"}:
            encoders.add(parts[1])
    return encoders


def probe_nvenc_support(
    ffmpeg_bin: str = "ffmpeg",
    codec: str = "h264_nvenc",
) -> bool:
    """Verify whether an NVENC encoder is listed AND actually initializes on the GPU.

    Args:
        ffmpeg_bin: Path or command name for FFmpeg.
        codec: Target NVENC encoder name (`"h264_nvenc"` or `"hevc_nvenc"`).

    Returns:
        True if the encoder is present and encodes a 1-frame synthetic probe cleanly.
    """
    try:
        encoders = detect_ffmpeg_encoders(ffmpeg_bin)
    except FFmpegExportError:
        return False
    if codec not in encoders:
        return False

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=256x256:r=30:d=0.1",
        "-frames:v",
        "1",
        "-c:v",
        codec,
        "-pix_fmt",
        "yuv420p",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0


def probe_media(
    media_path: str | Path,
    ffprobe_bin: str = "ffprobe",
) -> dict[str, Any]:
    """Probe a media file with `ffprobe` and return normalized stream/format metadata.

    Args:
        media_path: Path to an audio, video, or image file.
        ffprobe_bin: Path or command name for `ffprobe`.

    Returns:
        Dictionary containing `duration_sec`, `width`, `height`, `video_codec`,
        `audio_streams`, `bit_rate`, `has_video`, and `has_audio`.

    Raises:
        FFmpegExportError: If the file does not exist or `ffprobe` fails.
    """
    target = Path(media_path)
    if not target.is_file():
        raise FFmpegExportError(f"Media file does not exist: {target}")

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(target),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except FileNotFoundError as exc:
        raise FFmpegExportError(
            f"ffprobe executable not found: {ffprobe_bin!r}"
        ) from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise FFmpegExportError(f"ffprobe failed for {target}: {stderr}") from exc

    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise FFmpegExportError(f"ffprobe returned invalid JSON for {target}") from exc

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    width: int | None = None
    height: int | None = None
    video_codec: str | None = None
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
        codec_name = vs.get("codec_name")
        if isinstance(codec_name, str) and codec_name:
            video_codec = codec_name

    duration_sec = 0.0
    raw_dur = fmt.get("duration")
    if raw_dur is None and video_streams:
        raw_dur = video_streams[0].get("duration")
    if raw_dur is None and audio_streams:
        raw_dur = audio_streams[0].get("duration")
    if raw_dur is not None:
        try:
            parsed_dur = float(raw_dur)
            if math.isfinite(parsed_dur) and parsed_dur >= 0.0:
                duration_sec = round(parsed_dur, 6)
        except (TypeError, ValueError):
            pass

    bit_rate: int | None = None
    raw_br = fmt.get("bit_rate")
    if raw_br is not None:
        try:
            parsed_br = int(raw_br)
            if parsed_br > 0:
                bit_rate = parsed_br
        except (TypeError, ValueError):
            pass

    return {
        "duration_sec": duration_sec,
        "width": width,
        "height": height,
        "video_codec": video_codec,
        "audio_streams": len(audio_streams),
        "bit_rate": bit_rate,
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
    }


def escape_ffmpeg_filter_path(path: str | Path) -> str:
    """Escape a filesystem path for single-quoted FFmpeg filtergraph options.

    Suitable for `lut3d=file='<escaped>'` and `ass='<escaped>'` inside
    `-filter_complex_script` on Windows and POSIX.

    Args:
        path: Input file path.

    Returns:
        Escaped path string with forward slashes and escaped colons/quotes.
    """
    raw = str(path).replace("\\", "/")
    raw = raw.replace("'", r"'\\\''")
    raw = raw.replace(":", r"\:")
    return raw


def build_atempo_chain(speed: float) -> str:
    """Build a chained FFmpeg `atempo` filter string for any speed in `[0.1, 8.0]`.

    Args:
        speed: Playback speed factor in `[0.1, 8.0]`.

    Returns:
        Comma-separated `atempo=...` chain, or `"anull"` when `speed == 1.0`.
    """
    if abs(speed - 1.0) <= 1e-6:
        return "anull"
    if speed < 0.1 or speed > 8.0:
        raise FFmpegExportError(f"Unsupported audio speed {speed}; expected [0.1, 8.0]")

    factors: list[float] = []
    remaining = float(speed)
    while remaining < 0.5 - 1e-9:
        factors.append(0.5)
        remaining /= 0.5
    while remaining > 2.0 + 1e-9:
        factors.append(2.0)
        remaining /= 2.0
    if abs(remaining - 1.0) > 1e-6:
        factors.append(remaining)
    if not factors:
        return "anull"
    return ",".join(f"atempo={f:.6f}" for f in factors)


def _resolve_blend_spec(mode_name: str, warnings: list[str]) -> dict[str, Any]:
    """Resolve a blend mode string to its FFmpeg `blend` specification."""
    norm = _normalize_key(mode_name)
    if norm in {_normalize_key(a) for a in NORMAL_MIX_MODE["aliases"]}:
        return {"ffmpeg_mode": "normal", "is_normal": True}

    for entry in VERIFIED_MIX_MODES:
        labels = [
            entry["name_id"],
            entry["cn_name"],
            entry["cn_tc_name"],
            entry["ffmpeg_mode"],
            *entry["aliases"],
        ]
        if any(_normalize_key(lbl) == norm for lbl in labels):
            ff_mode = entry["ffmpeg_mode"]
            if entry["name_id"] == "darken_color":
                warnings.append(
                    f"Blend mode {mode_name!r} approximated with FFmpeg 'darken' in Track 2."
                )
            return {
                "ffmpeg_mode": ff_mode,
                "is_normal": False,
                "name_id": entry["name_id"],
            }

    warnings.append(
        f"Unknown blend mode {mode_name!r}; falling back to 'normal' in Track 2."
    )
    return {"ffmpeg_mode": "normal", "is_normal": True}


def _resolve_transition_xfade(name: str, warnings: list[str]) -> str:
    """Map a Jianying transition name to an FFmpeg `xfade` transition identifier."""
    norm = _normalize_key(name)
    mapped = _TRANSITION_XFADE_MAP.get(norm)
    if mapped:
        return mapped
    warnings.append(
        f"Transition {name!r} has no exact FFmpeg xfade equivalent; falling back to 'fade'."
    )
    return "fade"


def _hex_to_ass_bgr(hex_color: str) -> str:
    """Convert `#RRGGBB` to ASS `&H00BBGGRR` color format."""
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return "&H00FFFFFF"
    rr, gg, bb = cleaned[0:2], cleaned[2:4], cleaned[4:6]
    return f"&H00{bb.upper()}{gg.upper()}{rr.upper()}"


def _format_ass_time(us: int) -> str:
    """Format integer microseconds as ASS `H:MM:SS.cc` timestamp."""
    total_cs = max(0, round(us / 10_000))
    cs = total_cs % 100
    total_sec = total_cs // 100
    sec = total_sec % 60
    total_min = total_sec // 60
    minute = total_min % 60
    hour = total_min // 60
    return f"{hour}:{minute:02d}:{sec:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    """Escape text for ASS Dialogue payload while preserving explicit line breaks."""
    return (
        text.replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", r"\N")
        .replace("\n", r"\N")
    )


def generate_ass_subtitles(
    text_tracks: list[dict[str, Any]],
    width: int,
    height: int,
    ass_path: str | Path,
) -> Path | None:
    """Generate a UTF-8 `.ass` subtitle file from `win-jianying-plan/v1` `text` tracks.

    Args:
        text_tracks: List of validated `text` track dictionaries.
        width: Target canvas width (`PlayResX`).
        height: Target canvas height (`PlayResY`).
        ass_path: Output `.ass` file path.

    Returns:
        Path to the written `.ass` file, or `None` if there are no text segments.
    """
    segments: list[dict[str, Any]] = []
    for track in text_tracks:
        segments.extend(track.get("segments") or [])
    if not segments:
        return None

    default_font = "Microsoft JhengHei"
    default_size = max(18, round(6.0 * height / 135.0))
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Default,{default_font},{default_size},&H00FFFFFF,&H000000FF,"
            "&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2.5,0,5,20,20,20,1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for seg in sorted(segments, key=lambda s: int(s["start_us"])):
        start_str = _format_ass_time(int(seg["start_us"]))
        end_str = _format_ass_time(int(seg["start_us"]) + int(seg["duration_us"]))
        px = round((width / 2.0) * (1.0 + float(seg.get("x", 0.0))))
        py = round((height / 2.0) * (1.0 - float(seg.get("y", -0.78))))
        font_px = max(14, round(float(seg.get("size", 6.0)) * height / 135.0))
        bord_px = round(
            max(0.0, float(seg.get("border_width", 0.05)) * height / 20.0), 2
        )
        prim_c = _hex_to_ass_bgr(str(seg.get("color", "#FFFFFF")))
        bord_c = _hex_to_ass_bgr(str(seg.get("border_color", "#000000")))

        overrides = (
            f"\\pos({px},{py})\\an5\\fs{font_px}\\bord{bord_px}\\1c{prim_c}\\3c{bord_c}"
        )
        payload = _escape_ass_text(str(seg["text"]))
        lines.append(
            f"Dialogue: 0,{start_str},{end_str},Default,,0,0,0,,{{{overrides}}}{payload}"
        )

    out_path = Path(ass_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


class _FilterGraphBuilder:
    """Helper to compose FFmpeg inputs and filter_complex chains cleanly."""

    def __init__(self, width: int, height: int, fps: int) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self.inputs: list[list[str]] = []
        self.chains: list[str] = []
        self._label_seq = 0

    def next_label(self, prefix: str = "s") -> str:
        self._label_seq += 1
        return f"{prefix}_{self._label_seq}"

    def add_input(self, args: list[str]) -> int:
        idx = len(self.inputs)
        self.inputs.append(args)
        return idx

    def append_chain(self, expr: str) -> None:
        self.chains.append(expr)

    def render_script(self) -> str:
        return ";\n".join(self.chains)


def _apply_segment_lut_and_filters(
    fg: _FilterGraphBuilder,
    in_label: str,
    seg: dict[str, Any],
    warnings: list[str],
) -> str:
    """Apply segment-level built-in filter warnings and optional 3D `.cube` LUT."""
    for flt in seg.get("filters") or []:
        warnings.append(
            f"Built-in Jianying filter {flt['name']!r} applies in Track 1 Jianying only; "
            "skipped in Track 2 FFmpeg render."
        )

    lut = seg.get("lut")
    if not lut:
        return in_label

    cube_path = Path(str(lut["path"]))
    if not cube_path.is_file():
        raise FFmpegExportError(f"LUT .cube file does not exist: {cube_path}")
    intensity = float(lut.get("intensity", 1.0))
    if intensity <= 1e-6:
        return in_label

    esc_cube = escape_ffmpeg_filter_path(cube_path)
    if intensity >= 1.0 - 1e-6:
        out_label = fg.next_label("lut")
        fg.append_chain(
            f"[{in_label}]format=gbrp,lut3d=file='{esc_cube}',format=yuv420p[{out_label}]"
        )
        return out_label

    orig_g = fg.next_label("lut_orig")
    to_lut = fg.next_label("lut_in")
    graded = fg.next_label("lut_graded")
    out_label = fg.next_label("lut_mix")
    fg.append_chain(f"[{in_label}]format=gbrp,split=2[{orig_g}][{to_lut}]")
    fg.append_chain(f"[{to_lut}]lut3d=file='{esc_cube}'[{graded}]")
    # Verified empirically: blend(normal, all_opacity=w) yields w * A + (1-w) * B
    fg.append_chain(
        f"[{graded}][{orig_g}]blend=all_mode=normal:all_opacity={intensity:.6f},"
        f"format=yuv420p[{out_label}]"
    )
    return out_label


def _build_source_input_and_streams(
    fg: _FilterGraphBuilder,
    seg: dict[str, Any],
    *,
    is_overlay: bool,
    warnings: list[str],
    probe_cache: dict[str, dict[str, Any]],
    include_video: bool = True,
    include_audio: bool = True,
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Register input for a video/image segment and build normalized video/audio streams."""
    src_path = Path(str(seg["source"]))
    if not src_path.is_file():
        raise FFmpegExportError(f"Source media file does not exist: {src_path}")

    cache_key = str(src_path.resolve())
    info = probe_cache.get(cache_key)
    if info is None:
        info = probe_media(src_path)
        probe_cache[cache_key] = info

    static_img = is_static_image_path(src_path)
    src_start_sec = int(seg.get("source_start_us", 0)) / 1_000_000.0
    src_dur_sec = int(seg["source_duration_us"]) / 1_000_000.0
    seg_dur_sec = int(seg["duration_us"]) / 1_000_000.0
    speed = float(seg.get("speed", 1.0))
    volume = float(seg.get("volume", 1.0))

    has_audio_stream = (not static_img) and bool(info.get("has_audio"))
    need_audio = (
        include_audio and has_audio_stream and ((not is_overlay) or volume > 1e-6)
    )
    need_silent_main_audio = (
        include_audio and (not has_audio_stream) and (not is_overlay)
    )

    if not include_video and not need_audio:
        return None, None, info

    in_idx: int | None = None
    if include_video or need_audio:
        if static_img:
            in_idx = fg.add_input(
                ["-loop", "1", "-t", f"{seg_dur_sec:.6f}", "-i", str(src_path)]
            )
        else:
            in_args: list[str] = []
            if src_start_sec > 0.0:
                in_args.extend(["-ss", f"{src_start_sec:.6f}"])
            in_args.extend(["-t", f"{src_dur_sec:.6f}", "-i", str(src_path)])
            in_idx = fg.add_input(in_args)

    v_graded: str | None = None
    if include_video:
        assert in_idx is not None
        v_prep = fg.next_label("vp")
        pts_expr = (
            f"(PTS-STARTPTS)/{speed:.6f}" if abs(speed - 1.0) > 1e-6 else "PTS-STARTPTS"
        )
        if is_overlay:
            src_w = info.get("width") or fg.width
            src_h = info.get("height") or fg.height
            scale = float(seg.get("scale", 1.0))
            fit = min(fg.width / src_w, fg.height / src_h)
            target_w = max(2, round((src_w * fit * scale) / 2) * 2)
            target_h = max(2, round((src_h * fit * scale) / 2) * 2)
            fg.append_chain(
                f"[{in_idx}:v]setpts={pts_expr},trim=duration={seg_dur_sec:.6f},"
                f"setpts=PTS-STARTPTS,fps={fg.fps},settb=AVTB,"
                f"scale={target_w}:{target_h},setsar=1,format=yuv420p[{v_prep}]"
            )
        else:
            fg.append_chain(
                f"[{in_idx}:v]setpts={pts_expr},trim=duration={seg_dur_sec:.6f},"
                f"setpts=PTS-STARTPTS,fps={fg.fps},settb=AVTB,"
                f"scale={fg.width}:{fg.height}:force_original_aspect_ratio=decrease,"
                f"pad={fg.width}:{fg.height}:(ow-iw)/2:(oh-ih)/2:color=black,"
                f"setsar=1,format=yuv420p[{v_prep}]"
            )

        v_graded = _apply_segment_lut_and_filters(fg, v_prep, seg, warnings)

    # Audio stream construction
    a_label: str | None = None
    if need_audio:
        assert in_idx is not None
        a_label = fg.next_label("ap")
        tempo_filter = build_atempo_chain(speed)
        tempo_part = f"{tempo_filter}," if tempo_filter != "anull" else ""
        vol_part = f",volume={volume:.6f}" if abs(volume - 1.0) > 1e-6 else ""
        fg.append_chain(
            f"[{in_idx}:a]asetpts=PTS-STARTPTS,{tempo_part}"
            f"atrim=duration={seg_dur_sec:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
            f"{vol_part}[{a_label}]"
        )
    elif need_silent_main_audio:
        # Synthesize silent stereo audio for main track image/silent clips
        a_label = fg.next_label("asil")
        fg.append_chain(
            f"anullsrc=r=48000:cl=stereo,atrim=duration={seg_dur_sec:.6f},"
            f"asetpts=PTS-STARTPTS[{a_label}]"
        )

    return v_graded, a_label, info


def _composite_overlay_segment(
    fg: _FilterGraphBuilder,
    base_label: str,
    ov_v_label: str,
    seg: dict[str, Any],
    timeline_dur_sec: float,
    warnings: list[str],
) -> str:
    """Composite an overlay/PiP segment onto `base_label`, supporting 10 MixModes."""
    seg_start_sec = int(seg["start_us"]) / 1_000_000.0
    seg_end_sec = (int(seg["start_us"]) + int(seg["duration_us"])) / 1_000_000.0
    x_norm = float(seg.get("x", 0.0))
    y_norm = float(seg.get("y", 0.0))
    rotation = float(seg.get("rotation", 0.0))
    seg_opacity = float(seg.get("opacity", 1.0))
    blend_cfg = seg.get("blend_mode")

    if blend_cfg:
        eff_opacity = float(blend_cfg.get("opacity", seg_opacity))
        blend_spec = _resolve_blend_spec(str(blend_cfg["mode"]), warnings)
    else:
        eff_opacity = seg_opacity
        blend_spec = {"ffmpeg_mode": "normal", "is_normal": True}

    if eff_opacity <= 1e-6:
        fg.append_chain(f"[{ov_v_label}]nullsink")
        return base_label

    ov_rgba = fg.next_label("ov_rgba")
    filters: list[str] = ["format=rgba"]
    if eff_opacity < 1.0 - 1e-6:
        filters.append(f"colorchannelmixer=aa={eff_opacity:.6f}")
    if abs(rotation) > 1e-6:
        rad = rotation * math.pi / 180.0
        filters.append(
            f"rotate={rad:.6f}:ow=rotw({rad:.6f}):oh=roth({rad:.6f}):fillcolor=black@0.0"
        )
    filters.append(f"setpts=PTS-STARTPTS+{seg_start_sec:.6f}/TB")
    fg.append_chain(f"[{ov_v_label}]{','.join(filters)}[{ov_rgba}]")

    pos_x = f"(W/2)*({1.0 + x_norm:.6f})-w/2"
    pos_y = f"(H/2)*({1.0 - y_norm:.6f})-h/2"
    enable_expr = f"between(t,{seg_start_sec:.6f},{seg_end_sec:.6f})"

    if blend_spec["is_normal"]:
        out_label = fg.next_label("ov_out")
        fg.append_chain(
            f"[{base_label}][{ov_rgba}]overlay=x='{pos_x}':y='{pos_y}':"
            f"eof_action=pass:enable='{enable_expr}',format=yuv420p[{out_label}]"
        )
        return out_label

    # Full-canvas transparent layer -> alphaextract mask + gbrp blend + maskedmerge
    tc = fg.next_label("tc")
    ov_canvas = fg.next_label("ov_c")
    ov_rgb = fg.next_label("ov_rgb")
    ov_alpha = fg.next_label("ov_a")
    ov_mask = fg.next_label("ov_mask")
    ov_gbrp = fg.next_label("ov_g")
    base_bg = fg.next_label("b_bg")
    base_in = fg.next_label("b_in")
    blended = fg.next_label("blended")
    out_label = fg.next_label("mix_out")

    fg.append_chain(
        f"color=c=black@0.0:s={fg.width}x{fg.height}:r={fg.fps}:d={timeline_dur_sec:.6f},"
        f"format=rgba,settb=AVTB[{tc}]"
    )
    fg.append_chain(
        f"[{tc}][{ov_rgba}]overlay=x='{pos_x}':y='{pos_y}':"
        f"eof_action=pass:enable='{enable_expr}'[{ov_canvas}]"
    )
    fg.append_chain(f"[{ov_canvas}]split=2[{ov_rgb}][{ov_alpha}]")
    fg.append_chain(f"[{ov_alpha}]alphaextract,format=gbrp[{ov_mask}]")
    fg.append_chain(f"[{ov_rgb}]format=gbrp[{ov_gbrp}]")
    fg.append_chain(f"[{base_label}]format=gbrp,split=2[{base_bg}][{base_in}]")

    ff_mode = blend_spec["ffmpeg_mode"]
    if ff_mode == "linear_burn":
        fg.append_chain(
            f"[{base_in}][{ov_gbrp}]blend=all_expr='max(0,A+B-255)'[{blended}]"
        )
    elif ff_mode == "dodge":
        # Empirically verified: FFmpeg blend(dodge) uses A=blend, B=base
        fg.append_chain(
            f"[{ov_gbrp}][{base_in}]blend=all_mode=dodge:all_opacity=1.0[{blended}]"
        )
    else:
        fg.append_chain(
            f"[{base_in}][{ov_gbrp}]blend=all_mode={ff_mode}:all_opacity=1.0[{blended}]"
        )

    fg.append_chain(
        f"[{base_bg}][{blended}][{ov_mask}]maskedmerge,format=yuv420p[{out_label}]"
    )
    return out_label


def _apply_global_filter_tracks(
    fg: _FilterGraphBuilder,
    base_label: str,
    filter_tracks: list[dict[str, Any]],
    warnings: list[str],
) -> str:
    """Apply global `filter` tracks (`.cube` LUT over time window; warn on built-in filters)."""
    cur = base_label
    for track in filter_tracks:
        for seg in track.get("segments") or []:
            if seg.get("name"):
                warnings.append(
                    f"Built-in Jianying filter {seg['name']!r} on global filter track "
                    "applies in Track 1 Jianying only; skipped in Track 2 FFmpeg render."
                )
                continue

            lut_path = seg.get("lut")
            if not lut_path:
                continue
            cube = Path(str(lut_path))
            if not cube.is_file():
                raise FFmpegExportError(
                    f"Global filter LUT .cube does not exist: {cube}"
                )

            intensity = float(seg.get("intensity", 1.0))
            if seg.get("keyframes"):
                warnings.append(
                    f"Global filter LUT {cube.name!r} keyframes approximated with static "
                    f"intensity={intensity:.2f} in Track 2 FFmpeg render."
                )
            if intensity <= 1e-6:
                continue

            start_sec = int(seg["start_us"]) / 1_000_000.0
            end_sec = (int(seg["start_us"]) + int(seg["duration_us"])) / 1_000_000.0
            enable_expr = f"between(t,{start_sec:.6f},{end_sec:.6f})"
            esc_cube = escape_ffmpeg_filter_path(cube)

            if intensity >= 1.0 - 1e-6:
                nxt = fg.next_label("gflt")
                fg.append_chain(
                    f"[{cur}]format=gbrp,lut3d=file='{esc_cube}':enable='{enable_expr}',"
                    f"format=yuv420p[{nxt}]"
                )
                cur = nxt
            else:
                orig_g = fg.next_label("gf_orig")
                to_lut = fg.next_label("gf_in")
                graded = fg.next_label("gf_lut")
                nxt = fg.next_label("gf_mix")
                fg.append_chain(f"[{cur}]format=gbrp,split=2[{orig_g}][{to_lut}]")
                fg.append_chain(
                    f"[{to_lut}]lut3d=file='{esc_cube}':enable='{enable_expr}'[{graded}]"
                )
                fg.append_chain(
                    f"[{graded}][{orig_g}]blend=all_mode=normal:all_opacity={intensity:.6f},"
                    f"format=yuv420p[{nxt}]"
                )
                cur = nxt
    return cur


def _build_audio_track_segment(
    fg: _FilterGraphBuilder,
    seg: dict[str, Any],
    probe_cache: dict[str, dict[str, Any]],
) -> str | None:
    """Register an `audio` track segment input and return its delayed/faded stream label."""
    src_path = Path(str(seg["source"]))
    if not src_path.is_file():
        raise FFmpegExportError(f"Audio file does not exist: {src_path}")

    cache_key = str(src_path.resolve())
    info = probe_cache.get(cache_key)
    if info is None:
        info = probe_media(src_path)
        probe_cache[cache_key] = info
    if not info.get("has_audio"):
        return None

    src_start_sec = int(seg.get("source_start_us", 0)) / 1_000_000.0
    src_dur_sec = int(seg["source_duration_us"]) / 1_000_000.0
    seg_dur_sec = int(seg["duration_us"]) / 1_000_000.0
    speed = float(seg.get("speed", 1.0))
    volume = float(seg.get("volume", 1.0))
    if volume <= 1e-6:
        return None

    in_args: list[str] = []
    if src_start_sec > 0.0:
        in_args.extend(["-ss", f"{src_start_sec:.6f}"])
    in_args.extend(["-t", f"{src_dur_sec:.6f}", "-i", str(src_path)])
    in_idx = fg.add_input(in_args)

    parts = ["asetpts=PTS-STARTPTS"]
    tempo = build_atempo_chain(speed)
    if tempo != "anull":
        parts.append(tempo)
    parts.append(f"atrim=duration={seg_dur_sec:.6f}")
    parts.append("asetpts=PTS-STARTPTS")
    parts.append("aresample=48000")
    parts.append("aformat=sample_fmts=fltp:channel_layouts=stereo")

    fade_in_sec = int(seg.get("fade_in_us", 0)) / 1_000_000.0
    fade_out_sec = int(seg.get("fade_out_us", 0)) / 1_000_000.0
    if fade_in_sec > 0.0:
        parts.append(f"afade=t=in:st=0:d={fade_in_sec:.6f}")
    if fade_out_sec > 0.0:
        fade_out_start = max(0.0, seg_dur_sec - fade_out_sec)
        parts.append(f"afade=t=out:st={fade_out_start:.6f}:d={fade_out_sec:.6f}")
    if abs(volume - 1.0) > 1e-6:
        parts.append(f"volume={volume:.6f}")

    delay_ms = round(int(seg["start_us"]) / 1000.0)
    if delay_ms > 0:
        parts.append(f"adelay={delay_ms}:all=1")

    out_label = fg.next_label("aud")
    fg.append_chain(f"[{in_idx}:a]{','.join(parts)}[{out_label}]")
    return out_label


def export_ffmpeg(
    plan: dict[str, Any],
    output_path: str | Path,
    *,
    preset: str = "fast",
    allow_cpu_fallback: bool = True,
    overwrite: bool = True,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    manifest_path: str | Path | None = None,
    plan_name_override: str | None = None,
) -> dict[str, Any]:
    """Render a `win-jianying-plan/v1` plan to MP4 using FFmpeg NVENC (Track 2).

    Args:
        plan: Validated (or raw) `win-jianying-plan/v1` / `jy14-headless-plan/v1` dict.
        output_path: Destination `.mp4` path.
        preset: `"fast"` (`h264_nvenc` @ 10Mbps) or `"high"` (`hevc_nvenc` @ 25Mbps).
        allow_cpu_fallback: Fall back to `libx264` if NVENC fails at runtime.
            Note: If NVENC is unavailable on the host, automatic `libx264` fallback
            is used with a warning recorded in `warnings`.
        overwrite: Whether to overwrite an existing `output_path`.
        ffmpeg_bin: Path or name of FFmpeg executable.
        ffprobe_bin: Path or name of FFprobe executable.
        manifest_path: Optional path to write a standalone `win-jianying-manifest/v1`.
        plan_name_override: Optional plan name override for manifest metadata.

    Returns:
        Dictionary matching `SPEC.md` §4.4 `outputs.ffmpeg` schema:
        `path`, `preset`, `codec`, `target_bitrate`, `duration_sec`, `width`,
        `height`, `audio_streams`, `bit_rate`, `warnings`.

    Raises:
        FFmpegExportError: On invalid preset, missing source media, FFmpeg failure,
            or `ffprobe` validation failure.
    """
    if preset not in PRESETS:
        raise FFmpegExportError(
            f"Unsupported preset {preset!r}; expected one of {sorted(PRESETS)}"
        )

    validated = validate_plan(plan)
    out_file = Path(output_path)
    if out_file.exists() and not overwrite:
        raise FileExistsError(f"Output file already exists: {out_file}")
    out_file.parent.mkdir(parents=True, exist_ok=True)

    canvas = validated["canvas"]
    width = int(canvas["width"])
    height = int(canvas["height"])
    fps = int(canvas["fps"])

    tracks = validated["tracks"]
    video_tracks = [t for t in tracks if t["type"] == "video"]
    filter_tracks = [t for t in tracks if t["type"] == "filter"]
    text_tracks = [t for t in tracks if t["type"] == "text"]
    audio_tracks = [t for t in tracks if t["type"] == "audio"]

    if not video_tracks or not video_tracks[0]["segments"]:
        raise FFmpegExportError("Plan contains no main video segments to render")

    main_track = video_tracks[0]
    overlay_tracks = video_tracks[1:]

    warnings: list[str] = []
    probe_cache: dict[str, dict[str, Any]] = {}
    fg = _FilterGraphBuilder(width, height, fps)

    # 1. Main video track segments + transitions
    main_segs = main_track["segments"]
    seg_outputs: list[tuple[str, str, float]] = []
    for seg in main_segs:
        v_lbl, a_lbl, _ = _build_source_input_and_streams(
            fg, seg, is_overlay=False, warnings=warnings, probe_cache=probe_cache
        )
        assert v_lbl is not None and a_lbl is not None
        seg_outputs.append((v_lbl, a_lbl, int(seg["duration_us"]) / 1_000_000.0))

    cur_v, cur_a, running_dur_sec = seg_outputs[0]
    for idx in range(1, len(seg_outputs)):
        prev_seg = main_segs[idx - 1]
        next_v, next_a, next_dur_sec = seg_outputs[idx]
        tr = prev_seg.get("transition_out")
        if tr:
            xfade_name = _resolve_transition_xfade(str(tr["name"]), warnings)
            tr_dur_sec = int(tr["duration_us"]) / 1_000_000.0
            max_safe = min(running_dur_sec, next_dur_sec) - 0.002
            if max_safe <= 0.02:
                warnings.append(
                    f"Transition {tr['name']!r} skipped between segment {idx - 1} and {idx} "
                    "because remaining clip duration is too short."
                )
                tr = None
            elif tr_dur_sec > max_safe:
                warnings.append(
                    f"Transition {tr['name']!r} duration clamped from {tr_dur_sec:.3f}s "
                    f"to {max_safe:.3f}s to fit adjacent clips."
                )
                tr_dur_sec = max_safe

        if tr:
            offset_sec = max(0.0, running_dur_sec - tr_dur_sec)
            joined_v = fg.next_label("xv")
            joined_a = fg.next_label("xa")
            fg.append_chain(
                f"[{cur_v}][{next_v}]xfade=transition={xfade_name}:"
                f"duration={tr_dur_sec:.6f}:offset={offset_sec:.6f},"
                f"settb=AVTB,setpts=PTS-STARTPTS[{joined_v}]"
            )
            fg.append_chain(
                f"[{cur_a}][{next_a}]acrossfade=d={tr_dur_sec:.6f}:c1=tri:c2=tri,"
                f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[{joined_a}]"
            )
            cur_v, cur_a = joined_v, joined_a
            running_dur_sec = running_dur_sec + next_dur_sec - tr_dur_sec
        else:
            joined_v = fg.next_label("cv")
            joined_a = fg.next_label("ca")
            fg.append_chain(
                f"[{cur_v}][{next_v}]concat=n=2:v=1:a=0,"
                f"settb=AVTB,setpts=PTS-STARTPTS[{joined_v}]"
            )
            fg.append_chain(
                f"[{cur_a}][{next_a}]concat=n=2:v=0:a=1,"
                f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[{joined_a}]"
            )
            cur_v, cur_a = joined_v, joined_a
            running_dur_sec += next_dur_sec

    # 2. Overlay / PiP tracks
    extra_audio_labels: list[str] = []
    for track in overlay_tracks:
        for seg in track.get("segments") or []:
            if seg.get("transition_out"):
                warnings.append(
                    f"Overlay transition_out {seg['transition_out']['name']!r} "
                    "not composited on overlay track in Track 2 FFmpeg render."
                )
            blend_cfg = seg.get("blend_mode")
            seg_opacity = float(seg.get("opacity", 1.0))
            eff_opacity = (
                float(blend_cfg.get("opacity", seg_opacity))
                if blend_cfg
                else seg_opacity
            )
            include_video = eff_opacity > 1e-6
            include_audio = float(seg.get("volume", 1.0)) > 1e-6
            ov_v, ov_a, _ = _build_source_input_and_streams(
                fg,
                seg,
                is_overlay=True,
                warnings=warnings,
                probe_cache=probe_cache,
                include_video=include_video,
                include_audio=include_audio,
            )
            if ov_v is not None:
                cur_v = _composite_overlay_segment(
                    fg, cur_v, ov_v, seg, running_dur_sec, warnings
                )
            if ov_a is not None:
                delay_ms = round(int(seg["start_us"]) / 1000.0)
                if delay_ms > 0:
                    ov_a_delayed = fg.next_label("ova_d")
                    fg.append_chain(f"[{ov_a}]adelay={delay_ms}:all=1[{ov_a_delayed}]")
                    extra_audio_labels.append(ov_a_delayed)
                else:
                    extra_audio_labels.append(ov_a)

    # 3. Global filter tracks
    cur_v = _apply_global_filter_tracks(fg, cur_v, filter_tracks, warnings)

    # 4. Audio tracks (BGM / SFX)
    for track in audio_tracks:
        for seg in track.get("segments") or []:
            aud_lbl = _build_audio_track_segment(fg, seg, probe_cache)
            if aud_lbl is not None:
                extra_audio_labels.append(aud_lbl)

    if extra_audio_labels:
        all_a = [cur_a, *extra_audio_labels]
        mixed_a = fg.next_label("amix")
        inputs_str = "".join(f"[{lbl}]" for lbl in all_a)
        fg.append_chain(
            f"{inputs_str}amix=inputs={len(all_a)}:duration=first:"
            f"dropout_transition=0:normalize=0[{mixed_a}]"
        )
        cur_a = mixed_a

    # 5. Temporary workspace for .ass subtitles and -filter_complex_script
    preset_cfg = PRESETS[preset]
    target_codec = str(preset_cfg["codec"])
    target_bitrate = str(preset_cfg["target_bitrate"])

    nvenc_ready = probe_nvenc_support(ffmpeg_bin, target_codec)
    if nvenc_ready:
        actual_codec = target_codec
        video_encode_args = list(preset_cfg["video_args"])
    else:
        actual_codec = "libx264"
        video_encode_args = list(_CPU_FALLBACK_ARGS[preset])
        warnings.append(
            f"NVENC encoder {target_codec!r} is unavailable; fell back to CPU 'libx264'."
        )

    with tempfile.TemporaryDirectory(prefix="win_engine_ff_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        ass_file = generate_ass_subtitles(
            text_tracks, width, height, tmp_dir / f"subs_{uuid.uuid4().hex[:8]}.ass"
        )
        if ass_file is not None:
            esc_ass = escape_ffmpeg_filter_path(ass_file)
            sub_v = fg.next_label("sub")
            fg.append_chain(f"[{cur_v}]ass='{esc_ass}'[{sub_v}]")
            cur_v = sub_v

        script_path = tmp_dir / "filter_complex.txt"
        script_path.write_text(fg.render_script(), encoding="utf-8")

        def _build_cmd(enc_args: list[str]) -> list[str]:
            cmd = [ffmpeg_bin, "-hide_banner", "-y" if overwrite else "-n"]
            for inp in fg.inputs:
                cmd.extend(inp)
            cmd.extend(
                [
                    "-filter_complex_script",
                    str(script_path),
                    "-map",
                    f"[{cur_v}]",
                    "-map",
                    f"[{cur_a}]",
                    *enc_args,
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-ar",
                    "48000",
                    "-ac",
                    "2",
                    "-movflags",
                    "+faststart",
                    str(out_file),
                ]
            )
            return cmd

        proc = subprocess.run(
            _build_cmd(video_encode_args),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0 and actual_codec != "libx264" and allow_cpu_fallback:
            err_tail = (proc.stderr or "").strip().splitlines()[-3:]
            warnings.append(
                f"NVENC runtime encode with {actual_codec!r} failed "
                f"({' | '.join(err_tail)}); fell back to CPU 'libx264'."
            )
            actual_codec = "libx264"
            proc = subprocess.run(
                _build_cmd(list(_CPU_FALLBACK_ARGS[preset])),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

        if proc.returncode != 0:
            raise FFmpegExportError(
                f"FFmpeg render failed (rc={proc.returncode}):\n"
                f"{(proc.stderr or '').strip()[-1500:]}"
            )

    probed = probe_media(out_file, ffprobe_bin=ffprobe_bin)
    if not out_file.is_file() or out_file.stat().st_size == 0:
        raise FFmpegExportError(f"FFmpeg produced an empty or missing file: {out_file}")
    if not probed["has_video"] or probed["duration_sec"] <= 0.0:
        raise FFmpegExportError(
            f"FFmpeg output failed ffprobe validation: {out_file} -> {probed}"
        )

    ffmpeg_summary: dict[str, Any] = {
        "path": str(out_file.resolve()),
        "preset": preset,
        "codec": actual_codec,
        "target_bitrate": target_bitrate,
        "duration_sec": probed["duration_sec"],
        "width": probed["width"],
        "height": probed["height"],
        "audio_streams": probed["audio_streams"],
        "bit_rate": probed["bit_rate"],
        "warnings": warnings,
    }

    if manifest_path is not None:
        write_manifest(
            manifest_path,
            plan_name=plan_name_override or validated["name"],
            mode="ffmpeg",
            draft_info=None,
            ffmpeg_info=ffmpeg_summary,
            ui_export_info=None,
        )

    return ffmpeg_summary


def write_manifest(
    manifest_path: str | Path,
    *,
    plan_name: str,
    mode: str,
    draft_info: dict[str, Any] | None = None,
    ffmpeg_info: dict[str, Any] | None = None,
    ui_export_info: dict[str, Any] | None = None,
    created_at: str | None = None,
) -> Path:
    """Write a `win-jianying-manifest/v1` JSON artifact matching `SPEC.md` §4.4.

    Args:
        manifest_path: Destination JSON path.
        plan_name: Name of the editing plan / draft.
        mode: Execution mode (`"draft"`, `"ui"`, `"ffmpeg"`, or `"both"`).
        draft_info: Track 1 draft summary dict or `None`.
        ffmpeg_info: Track 2 FFmpeg render summary dict or `None`.
        ui_export_info: Track 1 UI export summary dict or `None`.
        created_at: Optional ISO-8601 timestamp; defaults to current UTC time.

    Returns:
        Resolved `Path` to the written manifest JSON file.
    """
    target = Path(manifest_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "created_at": created_at or datetime.now(UTC).isoformat(),
        "plan_name": plan_name,
        "mode": mode,
        "draft": draft_info,
        "outputs": {
            "ffmpeg": ffmpeg_info,
            "ui_export": ui_export_info,
        },
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target.resolve()


__all__ = [
    "MANIFEST_SCHEMA",
    "PRESETS",
    "FFmpegExportError",
    "build_atempo_chain",
    "detect_ffmpeg_encoders",
    "escape_ffmpeg_filter_path",
    "export_ffmpeg",
    "generate_ass_subtitles",
    "probe_media",
    "probe_nvenc_support",
    "write_manifest",
]
