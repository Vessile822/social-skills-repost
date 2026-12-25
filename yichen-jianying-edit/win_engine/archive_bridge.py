"""Bridge `yichen-content-archive` outputs (Douyin / Xiaohongshu / archive root)
into validated `win-jianying-plan/v1` editing plans.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Any

from .asset_catalog import resolve_filter, resolve_lut, resolve_transition
from .plan_schema import (
    PLAN_SCHEMA,
    STATIC_IMAGE_EXTENSIONS,
    SUPPORTED_FPS,
    PlanValidationError,
    parse_canvas_spec,
    probe_media_info,
    validate_plan,
)

SRT_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
NUMERIC_SUFFIX_RE = re.compile(r"_(\d+)(?=\.[^.]+$)")


class ArchiveBridgeError(ValueError):
    """Raised when an archive input cannot be resolved into valid media items."""


def _parse_srt_timestamp_us(h: str, m: str, s: str, ms: str) -> int:
    ms_padded = ms.ljust(3, "0")[:3]
    total_ms = ((int(h) * 3600) + (int(m) * 60) + int(s)) * 1000 + int(ms_padded)
    return total_ms * 1000


def parse_srt_file(srt_path: Path) -> list[dict[str, Any]]:
    """Parse an `.srt` subtitle file into relative microsecond cues.

    Args:
        srt_path: Path to an `.srt` file.

    Returns:
        List of `{"start_us": int, "end_us": int, "text": str}` dicts.
    """
    raw = srt_path.read_text(encoding="utf-8", errors="ignore")
    blocks = re.split(r"\r?\n\s*\r?\n", raw.strip())
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        match = None
        time_idx = -1
        for idx, line in enumerate(lines):
            match = SRT_TIME_RE.search(line)
            if match:
                time_idx = idx
                break
        if match is None:
            continue
        start_us = _parse_srt_timestamp_us(*match.groups()[:4])
        end_us = _parse_srt_timestamp_us(*match.groups()[4:])
        text = " ".join(lines[time_idx + 1 :]).strip()
        if text and end_us > start_us:
            cues.append({"start_us": start_us, "end_us": end_us, "text": text})
    return cues


def select_preferred_srt(item_dir: Path, note_id: str | None = None) -> Path | None:
    """Select at most one preferred `.srt` file in priority: `source` > `zh*` > first sorted.

    Never stacks multiple language `.srt` tracks onto the same subtitle track.
    """
    pattern = f"xhs_{note_id}.*.srt" if note_id else "*.srt"
    candidates = sorted(p for p in item_dir.glob(pattern) if p.is_file())
    if not candidates and note_id:
        candidates = sorted(p for p in item_dir.glob("*.srt") if p.is_file())
    if not candidates:
        return None

    for p in candidates:
        if ".source_" in p.name.lower() or p.name.lower().endswith(".source.srt"):
            return p
    for p in candidates:
        lower = p.name.lower()
        if ".zh" in lower or "_zh" in lower:
            return p
    return candidates[0]


def _resolve_douyin_video(meta_path: Path, meta: dict[str, Any]) -> Path:
    """Resolve Douyin local MP4 in exact priority order from metadata + filesystem."""
    candidates: list[Path] = []
    raw_vp = meta.get("video_path")
    if isinstance(raw_vp, str) and raw_vp.strip():
        vp = Path(raw_vp.strip()).expanduser()
        if vp.is_absolute():
            candidates.append(vp)
        else:
            candidates.append(meta_path.parent / vp)
            candidates.append(Path.cwd() / vp)

    # Sibling <stem> without .metadata.json (e.g. douyin_123.mp4.metadata.json -> douyin_123.mp4)
    if meta_path.name.endswith(".metadata.json"):
        sibling = meta_path.with_name(meta_path.name[: -len(".metadata.json")])
        candidates.append(sibling)

    for candidate in candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate.resolve()

    status = meta.get("download_status")
    if status in ("failed", "metadata_only"):
        raise ArchiveBridgeError(
            f"Douyin metadata {meta_path.name} has download_status={status!r} and no valid local .mp4"
        )
    raise ArchiveBridgeError(
        f"Douyin metadata {meta_path.name} does not resolve to an existing local .mp4 file"
    )


def _load_douyin_item(meta_path: Path) -> dict[str, Any]:
    """Load a Douyin item from `*.mp4.metadata.json`."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveBridgeError(
            f"Failed to read Douyin metadata {meta_path}: {exc}"
        ) from exc

    video_file = _resolve_douyin_video(meta_path, meta)
    duration_us: int | None = None
    try:
        probed = probe_media_info(video_file)
        duration_us = probed.get("duration_us")
    except PlanValidationError:
        probed = {}

    if not duration_us:
        raw_ms = meta.get("duration_ms")
        if isinstance(raw_ms, (int, float)) and raw_ms > 0:
            duration_us = round(float(raw_ms) * 1000)
    if not duration_us:
        raise ArchiveBridgeError(
            f"Could not determine duration for Douyin video {video_file}"
        )

    return {
        "platform": "douyin",
        "kind": "video",
        "item_id": str(meta.get("aweme_id") or video_file.stem),
        "title": str(meta.get("title") or ""),
        "author": str(meta.get("author") or ""),
        "source_url": str(meta.get("source_url") or ""),
        "metadata_path": str(meta_path.resolve()),
        "media_paths": [str(video_file)],
        "duration_us": duration_us,
        "srt_path": None,
    }


def _numeric_image_sort_key(path: Path) -> tuple[int, str]:
    match = NUMERIC_SUFFIX_RE.search(path.name)
    return (int(match.group(1)) if match else 10**9, path.name)


def _load_xhs_item(
    meta_path: Path,
    *,
    image_duration_us: int,
    include_subtitles: bool,
) -> dict[str, Any]:
    """Load a Xiaohongshu item from `xhs_<note_id>.metadata.json`."""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveBridgeError(
            f"Failed to read Xiaohongshu metadata {meta_path}: {exc}"
        ) from exc

    item_dir = meta_path.parent
    note_id = str(meta.get("note_id") or "").strip()
    if not note_id and meta_path.name.startswith("xhs_"):
        note_id = meta_path.name[4:].split(".", 1)[0]
    note_type = str(meta.get("type") or "").strip().lower()

    if note_type == "video":
        video_file = item_dir / f"xhs_{note_id}.mp4"
        if not video_file.is_file():
            mp4s = sorted(p for p in item_dir.glob("*.mp4") if p.is_file())
            if not mp4s:
                raise ArchiveBridgeError(
                    f"Xiaohongshu video note {note_id or meta_path.name} missing local .mp4 in {item_dir}"
                )
            video_file = mp4s[0]

        duration_us: int | None = None
        try:
            probed = probe_media_info(video_file)
            duration_us = probed.get("duration_us")
        except PlanValidationError:
            pass
        if not duration_us:
            raw_ms = meta.get("duration_ms")
            if isinstance(raw_ms, (int, float)) and raw_ms > 0:
                duration_us = round(float(raw_ms) * 1000)
        if not duration_us:
            raise ArchiveBridgeError(
                f"Could not determine duration for XHS video {video_file}"
            )

        srt_path = (
            select_preferred_srt(item_dir, note_id or None)
            if include_subtitles
            else None
        )
        return {
            "platform": "xiaohongshu",
            "kind": "video",
            "item_id": note_id or video_file.stem,
            "title": str(meta.get("title") or ""),
            "author": str(meta.get("author") or ""),
            "source_url": str(meta.get("source_url") or ""),
            "metadata_path": str(meta_path.resolve()),
            "media_paths": [str(video_file.resolve())],
            "duration_us": duration_us,
            "srt_path": str(srt_path.resolve()) if srt_path else None,
        }

    # Image note (or type != "video")
    images_dir = item_dir / "images"
    images: list[Path] = []
    if images_dir.is_dir():
        prefix_images = [
            p
            for p in images_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() in STATIC_IMAGE_EXTENSIONS
            and (not note_id or p.name.startswith(f"xhs_{note_id}_"))
        ]
        if not prefix_images:
            prefix_images = [
                p
                for p in images_dir.iterdir()
                if p.is_file() and p.suffix.lower() in STATIC_IMAGE_EXTENSIONS
            ]
        images = sorted(prefix_images, key=_numeric_image_sort_key)

    if not images:
        raise ArchiveBridgeError(
            f"Xiaohongshu image note {note_id or meta_path.name} has missing or empty images/ directory in {item_dir}"
        )

    return {
        "platform": "xiaohongshu",
        "kind": "images",
        "item_id": note_id or item_dir.name,
        "title": str(meta.get("title") or ""),
        "author": str(meta.get("author") or ""),
        "source_url": str(meta.get("source_url") or ""),
        "metadata_path": str(meta_path.resolve()),
        "media_paths": [str(p.resolve()) for p in images],
        "duration_us": len(images) * image_duration_us,
        "image_duration_us": image_duration_us,
        "srt_path": None,
    }


def _resolve_artifact_to_item(
    artifact: Path,
    *,
    image_duration_us: int,
    include_subtitles: bool,
) -> dict[str, Any] | None:
    """Resolve one file or directory artifact path into a normalized item dict, or None if non-media."""
    if artifact.is_file():
        name = artifact.name
        if name.endswith(".mp4.metadata.json"):
            return _load_douyin_item(artifact)
        if name.startswith("xhs_") and name.endswith(".metadata.json"):
            return _load_xhs_item(
                artifact,
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        if artifact.suffix.lower() == ".mp4":
            meta_sibling = artifact.with_name(f"{artifact.name}.metadata.json")
            if meta_sibling.is_file():
                return _load_douyin_item(meta_sibling)
            probed = probe_media_info(artifact)
            if not probed.get("duration_us"):
                raise ArchiveBridgeError(f"Cannot probe duration for {artifact}")
            return {
                "platform": "generic",
                "kind": "video",
                "item_id": artifact.stem,
                "title": artifact.stem,
                "author": "",
                "source_url": "",
                "metadata_path": None,
                "media_paths": [str(artifact.resolve())],
                "duration_us": probed["duration_us"],
                "srt_path": None,
            }
        return None

    if artifact.is_dir():
        xhs_metas = sorted(artifact.glob("xhs_*.metadata.json"))
        if xhs_metas:
            return _load_xhs_item(
                xhs_metas[0],
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        dy_metas = sorted(artifact.glob("*.mp4.metadata.json"))
        if dy_metas:
            return _load_douyin_item(dy_metas[0])
        mp4s = sorted(artifact.glob("*.mp4"))
        if mp4s:
            return _resolve_artifact_to_item(
                mp4s[0],
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
    return None


def _collect_from_manifest(
    manifest_path: Path,
    *,
    image_duration_us: int,
    include_subtitles: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse `archive-manifest.jsonl` filtering `status == 'success'` and mixed `artifact_paths`."""
    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_keys: set[str] = set()

    for line_no, raw_line in enumerate(
        manifest_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            warnings.append(
                f"Skipped invalid JSONL line {line_no} in {manifest_path.name}"
            )
            continue

        status = row.get("status")
        if status != "success":
            warnings.append(
                f"Skipped manifest row {row.get('item_ref') or line_no} with status={status!r}"
            )
            continue

        raw_paths = row.get("artifact_paths") or []
        if not isinstance(raw_paths, list):
            continue

        # Prefer metadata / directory paths first so metadata + subtitles bind cleanly
        resolved_candidates: list[Path] = []
        for raw_p in raw_paths:
            if not isinstance(raw_p, str) or not raw_p.strip():
                continue
            p = Path(raw_p.strip()).expanduser()
            if not p.is_absolute():
                p = (manifest_path.parent / p).resolve()
            resolved_candidates.append(p)
        resolved_candidates.sort(
            key=lambda p: (
                0 if p.name.endswith(".metadata.json") else (1 if p.is_dir() else 2),
                str(p),
            )
        )

        row_resolved = False
        for candidate in resolved_candidates:
            try:
                item = _resolve_artifact_to_item(
                    candidate,
                    image_duration_us=image_duration_us,
                    include_subtitles=include_subtitles,
                )
            except ArchiveBridgeError as exc:
                warnings.append(
                    f"Skipped item in manifest row {row.get('item_ref') or line_no}: {exc}"
                )
                row_resolved = True
                break
            if item is not None:
                dedup_key = "|".join(item["media_paths"])
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    items.append(item)
                row_resolved = True
                break

        if not row_resolved:
            warnings.append(
                f"Skipped non-media manifest row {row.get('item_ref') or line_no}"
            )

    return items, warnings


def _discover_archive_items(
    source_path: Path,
    *,
    image_duration_us: int,
    include_subtitles: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Discover items from single metadata, item dir, manifest JSONL, handoff.json, or archive root."""
    if not source_path.exists():
        raise ArchiveBridgeError(f"Archive source path does not exist: {source_path}")

    # Single metadata / manifest / handoff file
    if source_path.is_file():
        if source_path.name.endswith(".mp4.metadata.json"):
            return [_load_douyin_item(source_path)], []
        if source_path.name.startswith("xhs_") and source_path.name.endswith(
            ".metadata.json"
        ):
            return [
                _load_xhs_item(
                    source_path,
                    image_duration_us=image_duration_us,
                    include_subtitles=include_subtitles,
                )
            ], []
        if source_path.name == "archive-manifest.jsonl":
            return _collect_from_manifest(
                source_path,
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        if source_path.name == "handoff.json":
            return _load_from_handoff(
                source_path,
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        raise ArchiveBridgeError(f"Unsupported archive source file: {source_path}")

    # Directory modes
    manifest_file = source_path / "archive-manifest.jsonl"
    if manifest_file.is_file():
        return _collect_from_manifest(
            manifest_file,
            image_duration_us=image_duration_us,
            include_subtitles=include_subtitles,
        )

    handoff_file = source_path / "handoff.json"
    if handoff_file.is_file():
        return _load_from_handoff(
            handoff_file,
            image_duration_us=image_duration_us,
            include_subtitles=include_subtitles,
        )

    # Single Xiaohongshu item directory?
    direct_xhs_metas = sorted(source_path.glob("xhs_*.metadata.json"))
    if len(direct_xhs_metas) == 1 and not any(
        d.is_dir() and d.name.startswith("xhs_") for d in source_path.iterdir()
    ):
        return [
            _load_xhs_item(
                direct_xhs_metas[0],
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        ], []

    # Multi-item directory discovery (douyin metadata, xhs item subdirs, loose douyin_*.mp4)
    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_media: set[str] = set()

    # 1. Douyin metadata files (direct or nested)
    for dy_meta in sorted(source_path.rglob("*.mp4.metadata.json")):
        try:
            item = _load_douyin_item(dy_meta)
        except ArchiveBridgeError as exc:
            warnings.append(f"Skipped {dy_meta.name}: {exc}")
            continue
        key = "|".join(item["media_paths"])
        if key not in seen_media:
            seen_media.add(key)
            items.append(item)

    # 2. Xiaohongshu metadata files (direct or nested)
    for xhs_meta in sorted(source_path.rglob("xhs_*.metadata.json")):
        try:
            item = _load_xhs_item(
                xhs_meta,
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
        except ArchiveBridgeError as exc:
            warnings.append(f"Skipped {xhs_meta.name}: {exc}")
            continue
        key = "|".join(item["media_paths"])
        if key not in seen_media:
            seen_media.add(key)
            items.append(item)

    # 3. Loose douyin_*.mp4 / xhs_*.mp4 without metadata
    for mp4 in sorted(source_path.rglob("*.mp4")):
        resolved = str(mp4.resolve())
        if resolved in seen_media:
            continue
        if mp4.with_name(f"{mp4.name}.metadata.json").is_file():
            continue
        try:
            probed = probe_media_info(mp4)
        except PlanValidationError as exc:
            warnings.append(f"Skipped {mp4.name}: {exc}")
            continue
        if not probed.get("duration_us"):
            warnings.append(f"Skipped {mp4.name}: duration unavailable")
            continue
        seen_media.add(resolved)
        items.append(
            {
                "platform": "douyin" if mp4.name.startswith("douyin_") else "generic",
                "kind": "video",
                "item_id": mp4.stem,
                "title": mp4.stem,
                "author": "",
                "source_url": "",
                "metadata_path": None,
                "media_paths": [resolved],
                "duration_us": probed["duration_us"],
                "srt_path": None,
            }
        )

    if not items and warnings:
        raise ArchiveBridgeError(
            f"No usable media items found in {source_path}; warnings: {'; '.join(warnings)}"
        )
    return items, warnings


def _load_from_handoff(
    handoff_path: Path,
    *,
    image_duration_us: int,
    include_subtitles: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve `yichen-content-handoff/v1` `handoff.json` into archive items."""
    try:
        handoff = json.loads(handoff_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ArchiveBridgeError(
            f"Failed to read handoff.json {handoff_path}: {exc}"
        ) from exc

    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    for artifact in handoff.get("artifacts") or []:
        if not isinstance(artifact, dict) or not artifact.get("path"):
            continue
        target = Path(str(artifact["path"]))
        if not target.is_absolute():
            target = (handoff_path.parent / target).resolve()
        if artifact.get("kind") == "archive_manifest" and target.is_file():
            sub_items, sub_warnings = _collect_from_manifest(
                target,
                image_duration_us=image_duration_us,
                include_subtitles=include_subtitles,
            )
            items.extend(sub_items)
            warnings.extend(sub_warnings)
        elif target.exists():
            try:
                sub_items, sub_warnings = _discover_archive_items(
                    target,
                    image_duration_us=image_duration_us,
                    include_subtitles=include_subtitles,
                )
                items.extend(sub_items)
                warnings.extend(sub_warnings)
            except ArchiveBridgeError as exc:
                warnings.append(str(exc))
    return items, warnings


def _detect_canvas(items: list[dict[str, Any]]) -> tuple[int, int]:
    """Detect `(width, height)` from the first media file, falling back to `1080x1920`."""
    for item in items:
        for media_path in item["media_paths"]:
            try:
                info = probe_media_info(media_path)
                if info["width"] and info["height"]:
                    return int(info["width"]), int(info["height"])
            except PlanValidationError:
                pass
            # Pillow fallback for static images if ffprobe fails
            if Path(media_path).suffix.lower() in STATIC_IMAGE_EXTENSIONS:
                with contextlib.suppress(OSError, ImportError, ValueError):
                    from PIL import Image

                    with Image.open(media_path) as img:
                        return int(img.width), int(img.height)
    return 1080, 1920


def build_plan_from_archive(
    source_path: str | Path,
    *,
    name: str | None = None,
    canvas: str | tuple[int, int] | None = None,
    fps: int = 30,
    image_duration_us: int = 3_000_000,
    lut: str | None = None,
    lut_intensity: float = 1.0,
    filter_name: str | None = None,
    filter_intensity: float = 1.0,
    transition: str | None = None,
    transition_duration_us: int | None = None,
    bgm: str | Path | None = None,
    bgm_volume: float = 0.15,
    include_subtitles: bool = True,
) -> dict[str, Any]:
    """Convert a `yichen-content-archive` output path into a validated `win-jianying-plan/v1`.

    Supports:
    - Douyin `*.mp4.metadata.json` or directory containing Douyin downloads.
    - Xiaohongshu `xhs_<note_id>.metadata.json` or item directory (video + single
      preferred `.srt` subtitle, or sorted image-note slides).
    - Archive root directory containing `archive-manifest.jsonl`, `handoff.json`,
      or platform subdirectories.

    Args:
        source_path: Archive file or directory path.
        name: Output draft name. Defaults to first item title/ID or folder name.
        canvas: Optional `(width, height)` or `"WIDTHxHEIGHT"`; auto-detected if omitted.
        fps: Timeline frame rate (one of `{24, 25, 30, 50, 60}`).
        image_duration_us: Duration per slide in microseconds for image notes.
        lut: Optional `.cube` LUT path or catalog query.
        lut_intensity: LUT intensity in `[0.0, 1.0]`.
        filter_name: Optional built-in filter name.
        filter_intensity: Filter intensity in `[0.0, 1.0]`.
        transition: Optional transition name between consecutive video segments.
        transition_duration_us: Optional transition duration override in microseconds.
        bgm: Optional local BGM audio path.
        bgm_volume: BGM linear gain in `[0.0, 4.0]`.
        include_subtitles: Whether to include a single preferred `.srt` track per video item.

    Returns:
        Validated `win-jianying-plan/v1` dictionary with archive provenance in `metadata`.

    Raises:
        ArchiveBridgeError: If no usable media items can be resolved.
        PlanValidationError: If options violate `win-jianying-plan/v1` invariants.
    """
    if fps not in SUPPORTED_FPS:
        raise PlanValidationError(
            f"Unsupported fps {fps!r}; expected one of {sorted(SUPPORTED_FPS)}"
        )
    if image_duration_us <= 0:
        raise PlanValidationError(
            f"image_duration_us must be > 0, got {image_duration_us!r}"
        )

    src = Path(source_path).expanduser().resolve()
    items, warnings = _discover_archive_items(
        src,
        image_duration_us=image_duration_us,
        include_subtitles=include_subtitles,
    )
    if not items:
        raise ArchiveBridgeError(
            f"No usable media items found in archive source: {src}"
        )

    if canvas is None:
        width, height = _detect_canvas(items)
    elif isinstance(canvas, str):
        width, height = parse_canvas_spec(canvas)
    else:
        width, height = int(canvas[0]), int(canvas[1])

    resolved_lut = resolve_lut(lut) if lut else None
    resolved_filter = resolve_filter(filter_name) if filter_name else None
    resolved_tr = resolve_transition(transition) if transition else None

    video_segments: list[dict[str, Any]] = []
    text_segments: list[dict[str, Any]] = []
    cursor_us = 0
    sub_cursor_us = 0

    for item in items:
        if item["kind"] == "video":
            media_path = item["media_paths"][0]
            dur_us = int(item["duration_us"])
            seg: dict[str, Any] = {
                "source": media_path,
                "start_us": cursor_us,
                "duration_us": dur_us,
                "source_start_us": 0,
                "source_duration_us": dur_us,
                "speed": 1.0,
                "volume": 1.0,
            }
            if resolved_lut is not None:
                seg["lut"] = {"path": resolved_lut["path"], "intensity": lut_intensity}
            if resolved_filter is not None:
                seg["filters"] = [
                    {"name": resolved_filter["name"], "intensity": filter_intensity}
                ]
            video_segments.append(seg)

            if include_subtitles and item.get("srt_path"):
                cues = parse_srt_file(Path(item["srt_path"]))
                for cue in cues:
                    abs_start = max(cursor_us + cue["start_us"], sub_cursor_us)
                    abs_end = min(cursor_us + cue["end_us"], cursor_us + dur_us)
                    if abs_end > abs_start:
                        text_segments.append(
                            {
                                "text": cue["text"],
                                "start_us": abs_start,
                                "duration_us": abs_end - abs_start,
                            }
                        )
                        sub_cursor_us = abs_end

            cursor_us += dur_us
        else:
            slide_dur = int(item.get("image_duration_us") or image_duration_us)
            for img_path in item["media_paths"]:
                seg = {
                    "source": img_path,
                    "start_us": cursor_us,
                    "duration_us": slide_dur,
                    "source_start_us": 0,
                    "source_duration_us": slide_dur,
                    "speed": 1.0,
                    "volume": 0.0,
                }
                if resolved_lut is not None:
                    seg["lut"] = {
                        "path": resolved_lut["path"],
                        "intensity": lut_intensity,
                    }
                if resolved_filter is not None:
                    seg["filters"] = [
                        {"name": resolved_filter["name"], "intensity": filter_intensity}
                    ]
                video_segments.append(seg)
                cursor_us += slide_dur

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
    if text_segments:
        tracks.append(
            {"type": "text", "name": "SubtitleTrack", "segments": text_segments}
        )

    if bgm is not None:
        bgm_path = Path(bgm)
        if not bgm_path.is_file():
            raise PlanValidationError(f"BGM audio file does not exist: {bgm_path}")
        bgm_info = probe_media_info(bgm_path)
        bgm_dur = bgm_info["duration_us"] or cursor_us
        seg_dur = min(cursor_us, bgm_dur)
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
                        "volume": bgm_volume,
                        "fade_in_us": fade,
                        "fade_out_us": fade,
                    }
                ],
            }
        )

    default_name = (
        items[0].get("title")
        or items[0].get("item_id")
        or src.stem
        or "Archive_Project"
    )
    # Sanitize filesystem-unsafe characters from auto-derived project names
    raw_name = (name or default_name).strip()
    safe_project_name = (
        re.sub(r'[<>:"/\\|?*\x00]+', "_", raw_name).strip(" ._") or "Archive_Project"
    )

    metadata: dict[str, Any] = {
        "source_archive": str(src),
        "items": items,
    }
    if warnings:
        metadata["warnings"] = warnings

    return validate_plan(
        {
            "schema": PLAN_SCHEMA,
            "name": safe_project_name,
            "canvas": {"width": width, "height": height, "fps": fps},
            "tracks": tracks,
            "metadata": metadata,
        }
    )


__all__ = [
    "ArchiveBridgeError",
    "build_plan_from_archive",
    "parse_srt_file",
    "select_preferred_srt",
]
