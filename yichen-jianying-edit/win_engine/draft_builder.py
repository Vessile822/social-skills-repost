"""Track 1 Draft Builder & Structural Verifier for Windows Jianying 6.0.0.

Builds plaintext `draft_info.json`, `draft_meta_info.json`, and `draft_settings`
inside the target draft folder using `pyJianYingDraft` for base timeline
assembly and direct Jianying 6.0.0 JSON injections for:
- 10 verified `mix_mode` entries (`type="mix_mode"`, `value` in `[0.0, 1.0]`,
  `clip.alpha = opacity`)
- External 3D `.cube` LUTs (referenced via forward-slash paths, NEVER copied)
- Segment-level and global `filter` track built-in filters with strict `[0.0, 1.0]`
  intensity normalization (guarding against `pyJianYingDraft` 100x scaling trap)
  and `KFTypeFilter` keyframes + `render_index: 11000`
- Transitions (`materials.transitions` + `extra_material_refs`)
- Windows platform metadata (`platform.os = "windows"`) without mutating `root_meta_info.json`.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import pyJianYingDraft as jy
from pyJianYingDraft import (
    AudioMaterial,
    AudioSegment,
    ClipSettings,
    ScriptFile,
    TextBorder,
    TextSegment,
    TextStyle,
    Timerange,
    TrackSpec,
    TrackType,
    VideoMaterial,
    VideoSegment,
)

from . import resolve_jianying_paths
from .asset_catalog import (
    load_catalog,
    resolve_filter,
    resolve_lut,
    resolve_mix_mode,
    resolve_transition,
)
from .plan_schema import SUPPORTED_FPS, validate_plan

STALE_DRAFT_PATTERNS = (
    "draft_content.json",
    "draft_content.json.bak",
    "crypto_key_store.dat",
    "crypto_key_store.dat.bak",
    "template.tmp",
    "template-2.tmp",
)


def _sanitize_draft_name(name: str) -> str:
    """Sanitize draft folder name for Windows filesystem safety."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip()).strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "_")
    if not cleaned:
        raise ValueError("Draft name is empty after sanitization")
    return cleaned


def _hex_to_rgb_tuple(hex_color: str) -> tuple[float, float, float]:
    """Convert `#RRGGBB` string to normalized `(r, g, b)` tuple in `[0.0, 1.0]`."""
    raw = hex_color.lstrip("#")
    return (
        int(raw[0:2], 16) / 255.0,
        int(raw[2:4], 16) / 255.0,
        int(raw[4:6], 16) / 255.0,
    )


def _resolve_target_draft_dir(
    root: Path,
    base_name: str,
    *,
    overwrite: bool,
    on_conflict: str,
) -> tuple[Path, str, bool]:
    """Resolve target draft directory according to `overwrite` and `on_conflict`."""
    if on_conflict not in {"error", "timestamp"}:
        raise ValueError(
            f"Unsupported on_conflict policy {on_conflict!r}; expected 'error' or 'timestamp'"
        )

    candidate = root / base_name
    if not candidate.exists():
        return candidate, base_name, False

    if overwrite:
        return candidate, base_name, True

    if on_conflict == "error":
        raise FileExistsError(
            f"Draft folder already exists: {candidate}. "
            "Pass overwrite=True (--overwrite) or on_conflict='timestamp'."
        )

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_name = f"{base_name}_{stamp}"
    ts_dir = root / ts_name
    counter = 1
    while ts_dir.exists():
        ts_name = f"{base_name}_{stamp}_{counter}"
        ts_dir = root / ts_name
        counter += 1
    return ts_dir, ts_name, False


def _clean_existing_draft_dir(target_dir: Path, root: Path) -> None:
    """Wipe stale Jianying 6.0.0 encrypted/temp files and folder contents safely."""
    abs_target = target_dir.resolve()
    abs_root = root.resolve()
    if abs_target == abs_root or abs_root not in abs_target.parents:
        raise ValueError(f"Refusing to clean unsafe draft path: {abs_target}")

    try:
        for pattern in (
            "draft_content.json",
            "draft_content.json.bak",
            "crypto_key_store.dat*",
            "template*.tmp",
        ):
            for stale in target_dir.glob(pattern):
                if stale.is_file():
                    stale.unlink()
        shutil.rmtree(target_dir)
    except PermissionError as exc:
        raise PermissionError(
            f"Draft '{target_dir.name}' is locked (likely open in JianyingPro). "
            "Close the draft / switch JianyingPro to HomePage and retry; win_engine will never kill JianyingPro.exe."
        ) from exc


def _load_draft_meta_template() -> dict[str, Any]:
    """Load `pyJianYingDraft`'s `draft_meta_info.json` template or fallback dict."""
    try:
        tmpl_path = Path(jy.assets.get_asset_path("DRAFT_META_TEMPLATE"))
        if tmpl_path.is_file():
            return json.loads(tmpl_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return _default_draft_meta()
    return _default_draft_meta()


def _default_draft_meta() -> dict[str, Any]:
    return {
        "cloud_package_completed_time": "",
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_materials": [],
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {
            "draft_enterprise_extra": "",
            "draft_enterprise_id": "",
            "draft_enterprise_name": "",
            "enterprise_material": [],
        },
        "draft_fold_path": "",
        "draft_id": "",
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_ai_translate": False,
        "draft_is_article_video_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_invisible": False,
        "draft_materials": [{"type": t, "value": []} for t in (0, 1, 2, 3, 6, 7, 8)],
        "draft_materials_copied_info": [],
        "draft_name": "",
        "draft_new_version": "",
        "draft_removable_storage_device": "",
        "draft_root_path": "",
        "draft_segment_extra_info": [],
        "draft_type": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_modified": 0,
        "tm_draft_removed": 0,
        "tm_duration": 0,
    }


def _make_filter_effect_entry(
    *,
    effect_id: str,
    resource_id: str,
    name: str,
    intensity: float,
    apply_target_type: int,
    source_platform: int,
    sub_type: str = "none",
    lut_path: str | None = None,
) -> dict[str, Any]:
    """Create a Jianying 6.0.0 `materials.effects` entry of `type="filter"`."""
    entry: dict[str, Any] = {
        "adjust_params": [],
        "algorithm_artifact_path": "",
        "apply_target_type": apply_target_type,
        "bloom_params": None,
        "category_id": "",
        "category_name": "",
        "color_match_info": {
            "source_feature_path": "",
            "target_feature_path": "",
            "target_image_path": "",
        },
        "effect_id": str(effect_id),
        "enable_skin_tone_correction": False,
        "exclusion_group": [],
        "face_adjust_params": [],
        "formula_id": "",
        "id": uuid.uuid4().hex,
        "intensity_key": "",
        "multi_language_current": "",
        "name": name,
        "panel_id": "",
        "platform": "all",
        "resource_id": str(resource_id),
        "source_platform": source_platform,
        "sub_type": sub_type,
        "time_range": None,
        "type": "filter",
        "value": float(intensity),
        "version": "",
    }
    if lut_path is not None:
        entry["path"] = lut_path.replace("\\", "/")
    return entry


def _make_mix_mode_entry(mode_info: dict[str, Any], opacity: float) -> dict[str, Any]:
    """Create a Jianying 6.0.0 `materials.effects` entry of `type="mix_mode"`."""
    return {
        "apply_target_type": 0,
        "category_id": "",
        "category_name": "",
        "effect_id": str(mode_info["effect_id"]),
        "formula_id": "",
        "id": f"mix_mode_{uuid.uuid4().hex[:12]}",
        "name": str(mode_info.get("cn_name") or mode_info["name_id"]),
        "platform": "all",
        "resource_id": str(mode_info["resource_id"]),
        "source_platform": 0,
        "sub_type": "none",
        "time_range": None,
        "type": "mix_mode",
        "value": float(opacity),
    }


def _make_transition_entry(tr_info: dict[str, Any], duration_us: int) -> dict[str, Any]:
    """Create a Jianying 6.0.0 `materials.transitions` entry."""
    return {
        "category_id": "",
        "category_name": "",
        "duration": int(duration_us),
        "effect_id": str(tr_info["effect_id"]),
        "id": uuid.uuid4().hex,
        "is_overlap": bool(tr_info.get("is_overlap", False)),
        "name": str(tr_info["name"]),
        "platform": "all",
        "resource_id": str(tr_info["resource_id"]),
        "type": "transition",
    }


def build_draft(
    plan: dict[str, Any],
    draft_root: str | Path | None = None,
    *,
    overwrite: bool = False,
    on_conflict: str = "error",
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a Windows Jianying 6.0.0 plaintext draft from a `win-jianying-plan/v1` plan.

    Args:
        plan: Validated (or validatable) `win-jianying-plan/v1` dictionary.
        draft_root: Target drafts root folder (defaults to `com.lveditor.draft`).
        overwrite: When True, remove existing target folder and stale encrypted files first.
        on_conflict: `"error"` (raise `FileExistsError`) or `"timestamp"` (append timestamp).
        catalog: Optional pre-loaded asset catalog.

    Returns:
        Summary dictionary with `name`, `draft_dir`, `draft_info_path`, `overwritten`,
        `duration_us`, `canvas`, and `verification` (`verify_draft` result).
    """
    validated = validate_plan(plan)
    cat = catalog or load_catalog()

    # Pre-validate all media files and resolve all assets before touching disk
    resolved_video_injections: dict[tuple[int, int], dict[str, Any]] = {}
    resolved_filter_tracks: list[dict[str, Any]] = []

    for t_idx, track in enumerate(validated["tracks"]):
        t_type = track["type"]
        if t_type == "video":
            for s_idx, seg in enumerate(track["segments"]):
                src = Path(seg["source"])
                if not src.is_file():
                    raise FileNotFoundError(f"Video/image source file not found: {src}")
                inj: dict[str, Any] = {}
                if seg.get("blend_mode") is not None:
                    bm = seg["blend_mode"]
                    inj["mix_mode"] = {
                        "info": resolve_mix_mode(bm["mode"], catalog=cat),
                        "opacity": float(bm["opacity"]),
                    }
                if seg.get("lut") is not None:
                    lut_spec = seg["lut"]
                    inj["lut"] = {
                        "info": resolve_lut(lut_spec["path"], catalog=cat),
                        "intensity": float(lut_spec["intensity"]),
                    }
                if seg.get("filters"):
                    inj["filters"] = [
                        {
                            "info": resolve_filter(f["name"], catalog=cat),
                            "intensity": float(f["intensity"]),
                        }
                        for f in seg["filters"]
                    ]
                if seg.get("transition_out") is not None:
                    tr_spec = seg["transition_out"]
                    inj["transition_out"] = {
                        "info": resolve_transition(tr_spec["name"], catalog=cat),
                        "duration_us": int(tr_spec["duration_us"]),
                    }
                if inj:
                    resolved_video_injections[(t_idx, s_idx)] = inj
        elif t_type == "audio":
            for seg in track["segments"]:
                src = Path(seg["source"])
                if not src.is_file():
                    raise FileNotFoundError(f"Audio source file not found: {src}")
        elif t_type == "text":
            for seg in track["segments"]:
                if seg.get("font_path") and not Path(seg["font_path"]).is_file():
                    raise FileNotFoundError(
                        f"Text font_path not found: {seg['font_path']}"
                    )
        elif t_type == "filter":
            resolved_segs: list[dict[str, Any]] = []
            for seg in track["segments"]:
                if seg.get("lut"):
                    resolved_segs.append(
                        {
                            "kind": "lut",
                            "info": resolve_lut(seg["lut"], catalog=cat),
                            "seg": seg,
                        }
                    )
                else:
                    resolved_segs.append(
                        {
                            "kind": "filter",
                            "info": resolve_filter(seg["name"], catalog=cat),
                            "seg": seg,
                        }
                    )
            resolved_filter_tracks.append(
                {
                    "track_idx": t_idx,
                    "name": track["name"],
                    "segments": resolved_segs,
                }
            )

    paths = resolve_jianying_paths(draft_root=draft_root)
    root = Path(paths["draft_root"])
    root.mkdir(parents=True, exist_ok=True)

    safe_name = _sanitize_draft_name(validated["name"])
    target_dir, final_name, did_overwrite = _resolve_target_draft_dir(
        root, safe_name, overwrite=overwrite, on_conflict=on_conflict
    )

    if did_overwrite and target_dir.exists():
        _clean_existing_draft_dir(target_dir, root)

    target_dir.mkdir(parents=True, exist_ok=True)

    canvas = validated["canvas"]
    script = ScriptFile(
        canvas["width"], canvas["height"], canvas["fps"], maintrack_adsorb=True
    )

    video_mat_cache: dict[str, VideoMaterial] = {}
    audio_mat_cache: dict[str, AudioMaterial] = {}
    used_track_names: set[str] = set()
    # Map (script_track_name, seg_index) -> (plan_track_idx, plan_seg_idx)
    video_seg_mapping: dict[tuple[str, int], tuple[int, int]] = {}
    # Map text material id -> font_path if specified
    text_font_overrides: dict[str, str] = {}

    def _unique_track_name(raw_name: str) -> str:
        candidate = raw_name
        idx = 1
        while candidate in used_track_names:
            candidate = f"{raw_name}_{idx}"
            idx += 1
        used_track_names.add(candidate)
        return candidate

    for t_idx, track in enumerate(validated["tracks"]):
        t_type = track["type"]
        if t_type == "filter":
            # Injected directly onto draft_info.json after ScriptFile.dumps()
            continue

        t_name = _unique_track_name(track["name"])
        if t_type == "video":
            script.append_track(TrackSpec(TrackType.video, t_name))
            for s_idx, seg in enumerate(track["segments"]):
                resolved_src = str(Path(seg["source"]).resolve())
                mat = video_mat_cache.get(resolved_src)
                if mat is None:
                    mat = VideoMaterial(resolved_src)
                    video_mat_cache[resolved_src] = mat
                else:
                    mat = copy.deepcopy(mat)

                req_end = seg["source_start_us"] + seg["source_duration_us"]
                if req_end > mat.duration and req_end - mat.duration <= 50_000:
                    mat.duration = req_end

                effective_alpha = (
                    float(seg["blend_mode"]["opacity"])
                    if seg.get("blend_mode") is not None
                    else float(seg["opacity"])
                )
                clip = ClipSettings(
                    alpha=effective_alpha,
                    rotation=float(seg["rotation"]),
                    scale_x=float(seg["scale"]),
                    scale_y=float(seg["scale"]),
                    transform_x=float(seg["x"]),
                    transform_y=float(seg["y"]),
                )
                src_tr = Timerange(seg["source_start_us"], seg["source_duration_us"])
                tgt_tr = Timerange(seg["start_us"], seg["duration_us"])
                vseg = VideoSegment(
                    mat,
                    tgt_tr,
                    source_timerange=src_tr,
                    speed=None,
                    volume=float(seg["volume"]),
                    clip_settings=clip,
                )
                # Keep exact speed value if within rounding tolerance
                vseg.speed.speed = float(seg["speed"])
                script.add_segment(vseg, t_name)
                video_seg_mapping[(t_name, s_idx)] = (t_idx, s_idx)

        elif t_type == "audio":
            script.append_track(TrackSpec(TrackType.audio, t_name))
            for seg in track["segments"]:
                resolved_src = str(Path(seg["source"]).resolve())
                mat = audio_mat_cache.get(resolved_src)
                if mat is None:
                    mat = AudioMaterial(resolved_src)
                    audio_mat_cache[resolved_src] = mat
                else:
                    mat = copy.deepcopy(mat)

                req_end = seg["source_start_us"] + seg["source_duration_us"]
                if req_end > mat.duration and req_end - mat.duration <= 50_000:
                    mat.duration = req_end

                src_tr = Timerange(seg["source_start_us"], seg["source_duration_us"])
                tgt_tr = Timerange(seg["start_us"], seg["duration_us"])
                aseg = AudioSegment(
                    mat,
                    tgt_tr,
                    source_timerange=src_tr,
                    speed=None,
                    volume=float(seg["volume"]),
                )
                aseg.speed.speed = float(seg["speed"])
                if seg["fade_in_us"] > 0 or seg["fade_out_us"] > 0:
                    aseg.add_fade(seg["fade_in_us"], seg["fade_out_us"])
                script.add_segment(aseg, t_name)

        elif t_type == "text":
            script.append_track(TrackSpec(TrackType.text, t_name))
            for seg in track["segments"]:
                style = TextStyle(
                    size=float(seg["size"]),
                    color=_hex_to_rgb_tuple(seg["color"]),
                    align=1,
                    auto_wrapping=True,
                )
                border = None
                if seg["border_width"] > 0.0:
                    border = TextBorder(
                        color=_hex_to_rgb_tuple(seg["border_color"]),
                        width=float(seg["border_width"]) * 500.0,
                    )
                clip = ClipSettings(
                    transform_x=float(seg["x"]),
                    transform_y=float(seg["y"]),
                )
                tseg = TextSegment(
                    seg["text"],
                    Timerange(seg["start_us"], seg["duration_us"]),
                    style=style,
                    clip_settings=clip,
                    border=border,
                )
                # Guard against pyJianYingDraft dangling speed ref on TextSegment
                tseg.extra_material_refs = [
                    ref
                    for ref in tseg.extra_material_refs
                    if ref != tseg.speed.global_id
                ]
                script.add_segment(tseg, t_name)
                if seg.get("font_path"):
                    text_font_overrides[tseg.material_id] = str(
                        Path(seg["font_path"]).resolve()
                    ).replace("\\", "/")

    draft_data: dict[str, Any] = json.loads(script.dumps())
    draft_data["name"] = final_name

    # Force Windows platform fields
    for plat_key in ("platform", "last_modified_platform"):
        plat = draft_data.get(plat_key)
        if not isinstance(plat, dict):
            plat = {"app_id": 3704, "app_source": "lv", "app_version": "6.0.0"}
            draft_data[plat_key] = plat
        plat["os"] = "windows"

    # Inject font_path overrides if supplied
    if text_font_overrides:
        for txt_mat in draft_data.get("materials", {}).get("texts", []):
            mid = txt_mat.get("id")
            if mid in text_font_overrides:
                try:
                    content_obj = json.loads(txt_mat.get("content", "{}"))
                    styles = content_obj.get("styles") or []
                    if styles:
                        styles[0]["font"] = {
                            "id": "",
                            "path": text_font_overrides[mid],
                        }
                        txt_mat["content"] = json.dumps(content_obj, ensure_ascii=False)
                except ValueError:
                    pass

    effects_list: list[dict[str, Any]] = draft_data["materials"].setdefault(
        "effects", []
    )
    transitions_list: list[dict[str, Any]] = draft_data["materials"].setdefault(
        "transitions", []
    )

    # Inject MixMode, LUT, Segment Filters, and Transitions onto video track segments
    for track_json in draft_data.get("tracks", []):
        if track_json.get("type") != "video":
            continue
        t_name = track_json.get("name", "")
        for s_idx, seg_json in enumerate(track_json.get("segments", [])):
            key = video_seg_mapping.get((t_name, s_idx))
            if key is None:
                continue
            inj = resolved_video_injections.get(key)
            if not inj:
                continue
            refs: list[str] = seg_json.setdefault("extra_material_refs", [])

            if "mix_mode" in inj:
                mm = inj["mix_mode"]
                opacity = float(mm["opacity"])
                seg_json.setdefault("clip", {})["alpha"] = opacity
                if mm["info"]["name_id"] != "normal":
                    mm_entry = _make_mix_mode_entry(mm["info"], opacity)
                    effects_list.append(mm_entry)
                    refs.append(mm_entry["id"])

            if "lut" in inj:
                lut_inj = inj["lut"]
                lut_entry = _make_filter_effect_entry(
                    effect_id=lut_inj["info"]["effect_id"],
                    resource_id=lut_inj["info"]["resource_id"],
                    name=lut_inj["info"]["name"],
                    intensity=lut_inj["intensity"],
                    apply_target_type=0,
                    source_platform=0,
                    lut_path=lut_inj["info"]["path"],
                )
                effects_list.append(lut_entry)
                refs.append(lut_entry["id"])
                seg_json["enable_lut"] = True
                seg_json["enable_adjust"] = True

            for filt in inj.get("filters", []):
                f_info = filt["info"]
                f_entry = _make_filter_effect_entry(
                    effect_id=f_info["effect_id"],
                    resource_id=f_info["resource_id"],
                    name=f_info["name"],
                    intensity=filt["intensity"],
                    apply_target_type=0,
                    source_platform=int(f_info.get("source_platform", 1)),
                    sub_type=str(f_info.get("sub_type", "none")),
                )
                effects_list.append(f_entry)
                refs.append(f_entry["id"])

            if "transition_out" in inj:
                tr_inj = inj["transition_out"]
                tr_entry = _make_transition_entry(tr_inj["info"], tr_inj["duration_us"])
                transitions_list.append(tr_entry)
                refs.append(tr_entry["id"])

    # Inject global filter tracks with render_index=11000 and KFTypeFilter keyframes
    for ftrack in resolved_filter_tracks:
        f_track_name = _unique_track_name(ftrack["name"])
        f_segments_json: list[dict[str, Any]] = []
        for item in ftrack["segments"]:
            seg = item["seg"]
            info = item["info"]
            if item["kind"] == "lut":
                eff_entry = _make_filter_effect_entry(
                    effect_id=info["effect_id"],
                    resource_id=info["resource_id"],
                    name=info["name"],
                    intensity=float(seg["intensity"]),
                    apply_target_type=2,
                    source_platform=0,
                    lut_path=info["path"],
                )
            else:
                eff_entry = _make_filter_effect_entry(
                    effect_id=info["effect_id"],
                    resource_id=info["resource_id"],
                    name=info["name"],
                    intensity=float(seg["intensity"]),
                    apply_target_type=2,
                    source_platform=int(info.get("source_platform", 1)),
                    sub_type=str(info.get("sub_type", "none")),
                )
            effects_list.append(eff_entry)

            common_kfs: list[dict[str, Any]] = []
            if seg.get("keyframes"):
                common_kfs.append(
                    {
                        "id": str(uuid.uuid4()).upper(),
                        "keyframe_list": [
                            {
                                "curveType": "Line",
                                "graphID": "",
                                "id": str(uuid.uuid4()).upper(),
                                "left_control": {"x": 0.0, "y": 0.0},
                                "right_control": {"x": 0.0, "y": 0.0},
                                "time_offset": int(kf["at_us"]),
                                "values": [float(kf["value"])],
                            }
                            for kf in seg["keyframes"]
                        ],
                        "material_id": "",
                        "property_type": "KFTypeFilter",
                    }
                )

            f_segments_json.append(
                {
                    "enable_adjust": True,
                    "enable_color_correct_adjust": False,
                    "enable_color_curves": True,
                    "enable_color_match_adjust": False,
                    "enable_color_wheels": True,
                    "enable_lut": True,
                    "enable_smart_color_adjust": False,
                    "last_nonzero_volume": 1.0,
                    "reverse": False,
                    "track_attribute": 0,
                    "track_render_index": 0,
                    "visible": True,
                    "id": uuid.uuid4().hex,
                    "material_id": eff_entry["id"],
                    "target_timerange": {
                        "start": int(seg["start_us"]),
                        "duration": int(seg["duration_us"]),
                    },
                    "common_keyframes": common_kfs,
                    "keyframe_refs": [],
                    "render_index": 11000,
                }
            )
            draft_data["duration"] = max(
                int(draft_data.get("duration", 0)),
                int(seg["start_us"]) + int(seg["duration_us"]),
            )

        draft_data["tracks"].append(
            {
                "attribute": 0,
                "flag": 0,
                "id": uuid.uuid4().hex,
                "is_default_name": False,
                "name": f_track_name,
                "segments": f_segments_json,
                "type": "filter",
            }
        )

    # Guard: strictly normalize any effect values to [0.0, 1.0]
    for eff in effects_list:
        if "value" in eff and isinstance(eff["value"], (int, float)):
            eff["value"] = max(0.0, min(1.0, float(eff["value"])))

    # Write draft_info.json (NO draft_content.json, NO .cube copy, NO root_meta_info.json mutation)
    draft_info_path = target_dir / "draft_info.json"
    draft_info_path.write_text(
        json.dumps(draft_data, ensure_ascii=False, indent=4),
        encoding="utf-8",
    )

    now_sec = int(time.time())
    now_us = int(time.time() * 1_000_000)

    meta = _load_draft_meta_template()
    meta["draft_id"] = str(uuid.uuid4()).upper()
    meta["draft_name"] = final_name
    meta["draft_fold_path"] = str(target_dir).replace("\\", "/")
    meta["draft_root_path"] = str(root).replace("\\", "/")
    meta["tm_draft_create"] = now_us
    meta["tm_draft_modified"] = now_us
    meta["tm_duration"] = int(draft_data.get("duration", 0))
    meta["draft_cover"] = (
        "draft_cover.jpg" if (target_dir / "draft_cover.jpg").is_file() else ""
    )
    (target_dir / "draft_meta_info.json").write_text(
        json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    draft_settings_content = (
        "[General]\r\n"
        f"draft_create_time={now_sec}\r\n"
        f"draft_last_edit_time={now_sec}\r\n"
        "real_edit_keys=1\r\n"
        "real_edit_seconds=0\r\n"
        "cloud_last_modify_platform=windows\r\n"
    )
    (target_dir / "draft_settings").write_bytes(draft_settings_content.encode("utf-8"))

    verification = verify_draft(target_dir, assert_valid=True)

    return {
        "name": final_name,
        "draft_dir": str(target_dir),
        "draft_info_path": str(draft_info_path),
        "overwritten": did_overwrite,
        "duration_us": int(draft_data.get("duration", 0)),
        "canvas": canvas,
        "verification": verification,
    }


def _index_materials(
    materials: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]]]:
    """Build lookup maps of material_id -> material dict and bucket -> set of ids."""
    by_id: dict[str, dict[str, Any]] = {}
    by_bucket: dict[str, set[str]] = {}
    for bucket, items in materials.items():
        if not isinstance(items, list):
            continue
        id_set: set[str] = set()
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                mid = item["id"]
                by_id[mid] = item
                id_set.add(mid)
        by_bucket[bucket] = id_set
    return by_id, by_bucket


def verify_draft(
    draft_dir: str | Path,
    *,
    assert_valid: bool = False,
) -> dict[str, Any]:
    """Structurally verify a built Jianying 6.0.0 draft folder.

    Args:
        draft_dir: Path to the target draft folder.
        assert_valid: When True, raise `ValueError` if any errors are found.

    Returns:
        Dictionary `{"valid": bool, "errors": list[str], "warnings": list[str], "summary": dict}`.
    """
    target = Path(draft_dir)
    errors: list[str] = []
    warnings: list[str] = []

    if not target.is_dir():
        errors.append(f"Draft directory does not exist: {target}")
        result = {"valid": False, "errors": errors, "warnings": warnings, "summary": {}}
        if assert_valid:
            raise ValueError("; ".join(errors))
        return result

    # 1. Stale encrypted / temp files check
    content_file = target / "draft_content.json"
    if content_file.exists():
        errors.append(
            "Stale draft_content.json present in newly built plaintext draft directory"
        )
    for stale_pat in (
        "draft_content.json.bak",
        "crypto_key_store.dat*",
        "template*.tmp",
    ):
        for match in target.glob(stale_pat):
            errors.append(f"Stale Jianying artifact present: {match.name}")

    # 2. Check no .cube LUT copied inside draft directory
    copied_cubes = list(target.rglob("*.cube"))
    if copied_cubes:
        errors.append(
            f".cube LUT file(s) must NEVER be copied into draft dir: {[p.name for p in copied_cubes]}"
        )

    # 3. Read & validate draft_info.json
    info_path = target / "draft_info.json"
    draft_info: dict[str, Any] | None = None
    if not info_path.is_file():
        errors.append("Missing draft_info.json")
    else:
        try:
            draft_info = json.loads(info_path.read_text(encoding="utf-8"))
            if not isinstance(draft_info, dict):
                errors.append("draft_info.json root must be a JSON object")
                draft_info = None
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            errors.append(f"draft_info.json is unreadable or invalid JSON: {exc}")

    # 4. Read & validate draft_meta_info.json
    meta_path = target / "draft_meta_info.json"
    if not meta_path.is_file():
        errors.append("Missing draft_meta_info.json")
    else:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                errors.append("draft_meta_info.json must be a JSON object")
            else:
                for req_str in (
                    "draft_id",
                    "draft_name",
                    "draft_fold_path",
                    "draft_root_path",
                ):
                    if not str(meta.get(req_str) or "").strip():
                        errors.append(
                            f"draft_meta_info.json missing non-empty '{req_str}'"
                        )
                for req_num in ("tm_draft_create", "tm_draft_modified"):
                    val = meta.get(req_num)
                    if not isinstance(val, int) or val <= 0:
                        errors.append(f"draft_meta_info.json '{req_num}' must be > 0")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            errors.append(f"draft_meta_info.json invalid: {exc}")

    # 5. Read & validate draft_settings
    settings_path = target / "draft_settings"
    if not settings_path.is_file():
        errors.append("Missing draft_settings")
    else:
        try:
            ds_text = settings_path.read_text(encoding="utf-8")
            if "[General]" not in ds_text:
                errors.append("draft_settings missing [General] section")
            kv: dict[str, str] = {}
            for line in ds_text.splitlines():
                if "=" in line and not line.strip().startswith("["):
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
            for tkey in ("draft_create_time", "draft_last_edit_time"):
                if not kv.get(tkey) or int(kv[tkey]) <= 0:
                    errors.append(f"draft_settings '{tkey}' must be > 0")
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            errors.append(f"draft_settings unreadable or invalid: {exc}")

    summary: dict[str, Any] = {}
    if draft_info is not None:
        # Platform check
        for plat_key in ("platform", "last_modified_platform"):
            plat = draft_info.get(plat_key)
            if not isinstance(plat, dict) or plat.get("os") != "windows":
                errors.append(f"{plat_key}.os must be 'windows'")

        # Canvas & FPS check
        canvas = draft_info.get("canvas_config") or {}
        cw, ch = canvas.get("width"), canvas.get("height")
        fps = draft_info.get("fps")
        if not isinstance(cw, int) or cw <= 0 or not isinstance(ch, int) or ch <= 0:
            errors.append(f"Invalid canvas_config dimensions: {canvas!r}")
        if fps not in SUPPORTED_FPS:
            errors.append(
                f"Unsupported fps {fps!r}; expected one of {sorted(SUPPORTED_FPS)}"
            )

        materials = draft_info.get("materials") or {}
        by_id, by_bucket = _index_materials(materials)
        transitions_by_id = {
            t["id"]: t
            for t in (materials.get("transitions") or [])
            if isinstance(t, dict) and "id" in t
        }

        # Check all local media & LUT files exist and effect values in [0, 1]
        for vid in materials.get("videos") or []:
            vpath = Path(str(vid.get("path") or ""))
            if not vpath.is_file():
                errors.append(f"Referenced video/image file missing on disk: {vpath}")
        for aud in materials.get("audios") or []:
            apath = Path(str(aud.get("path") or ""))
            if not apath.is_file():
                errors.append(f"Referenced audio file missing on disk: {apath}")

        for eff in materials.get("effects") or []:
            if not isinstance(eff, dict):
                continue
            val = eff.get("value")
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not (0.0 <= float(val) <= 1.0)
            ):
                errors.append(
                    f"materials.effects[{eff.get('id')}] value={val!r} out of [0.0, 1.0]"
                )
            epath = str(eff.get("path") or "")
            if epath.lower().endswith(".cube") or str(
                eff.get("name") or ""
            ).lower().endswith(".cube"):
                if "\\" in epath:
                    errors.append(f"LUT path must use forward slashes: {epath!r}")
                cube_file = Path(epath)
                if not cube_file.is_file():
                    errors.append(f"Referenced .cube LUT missing on disk: {epath}")

        # Verify tracks & segment references
        tracks = draft_info.get("tracks") or []
        expected_bucket = {
            "video": "videos",
            "audio": "audios",
            "text": "texts",
            "filter": "effects",
            "sticker": "stickers",
        }

        for t_idx, track in enumerate(tracks):
            t_type = track.get("type")
            segs = track.get("segments") or []
            bucket = expected_bucket.get(t_type)

            for s_idx, seg in enumerate(segs):
                mid = seg.get("material_id")
                if not mid or mid not in by_id:
                    errors.append(
                        f"tracks[{t_idx}].segments[{s_idx}].material_id {mid!r} does not resolve"
                    )
                elif bucket and mid not in by_bucket.get(bucket, set()):
                    errors.append(
                        f"tracks[{t_idx}].segments[{s_idx}].material_id {mid!r} not in materials.{bucket}"
                    )

                for ref in seg.get("extra_material_refs") or []:
                    if ref not in by_id:
                        errors.append(
                            f"tracks[{t_idx}].segments[{s_idx}].extra_material_refs {ref!r} does not resolve"
                        )
                    if ref in transitions_by_id:
                        tr_obj = transitions_by_id[ref]
                        tr_dur = tr_obj.get("duration")
                        if s_idx == len(segs) - 1:
                            errors.append(
                                f"tracks[{t_idx}].segments[{s_idx}] has transition on last segment"
                            )
                        else:
                            next_seg = segs[s_idx + 1]
                            s_tr = seg.get("target_timerange") or {}
                            n_tr = next_seg.get("target_timerange") or {}
                            s_end = int(s_tr.get("start", 0)) + int(
                                s_tr.get("duration", 0)
                            )
                            if int(n_tr.get("start", -1)) != s_end:
                                errors.append(
                                    f"tracks[{t_idx}].segments[{s_idx}] transition requires contiguous next segment"
                                )
                            max_d = min(
                                int(s_tr.get("duration", 0)),
                                int(n_tr.get("duration", 0)),
                            )
                            if (
                                not isinstance(tr_dur, int)
                                or tr_dur <= 0
                                or tr_dur > max_d
                            ):
                                errors.append(
                                    f"tracks[{t_idx}].segments[{s_idx}] transition duration {tr_dur} invalid for adjacent segments (max {max_d})"
                                )

                clip = seg.get("clip")
                if isinstance(clip, dict) and "alpha" in clip:
                    alpha = clip["alpha"]
                    if (
                        isinstance(alpha, bool)
                        or not isinstance(alpha, (int, float))
                        or not (0.0 <= float(alpha) <= 1.0)
                    ):
                        errors.append(
                            f"tracks[{t_idx}].segments[{s_idx}].clip.alpha={alpha!r} out of [0.0, 1.0]"
                        )

                if t_type == "filter":
                    if seg.get("render_index") != 11000:
                        errors.append(
                            f"tracks[{t_idx}].segments[{s_idx}] filter segment render_index={seg.get('render_index')!r} != 11000"
                        )
                    if (
                        seg.get("enable_lut") is not True
                        or seg.get("enable_adjust") is not True
                    ):
                        errors.append(
                            f"tracks[{t_idx}].segments[{s_idx}] filter segment must set enable_lut=true and enable_adjust=true"
                        )
                    for kf_group in seg.get("common_keyframes") or []:
                        if kf_group.get("property_type") == "KFTypeFilter":
                            for kf in kf_group.get("keyframe_list") or []:
                                for kv in kf.get("values") or []:
                                    if not (0.0 <= float(kv) <= 1.0):
                                        errors.append(
                                            f"tracks[{t_idx}].segments[{s_idx}] KFTypeFilter value {kv!r} out of [0.0, 1.0]"
                                        )

        summary = {
            "draft_name": draft_info.get("name"),
            "duration_us": draft_info.get("duration"),
            "canvas": {"width": cw, "height": ch, "fps": fps},
            "track_count": len(tracks),
            "material_counts": {
                k: len(v) for k, v in materials.items() if isinstance(v, list) and v
            },
        }

    result = {
        "valid": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "summary": summary,
    }
    if assert_valid and errors:
        raise ValueError("Draft verification failed: " + "; ".join(errors))
    return result


__all__ = [
    "STALE_DRAFT_PATTERNS",
    "build_draft",
    "verify_draft",
]
