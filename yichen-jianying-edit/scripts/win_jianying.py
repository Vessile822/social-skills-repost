#!/usr/bin/env python3
"""Unified CLI for the Windows Jianying 6.0.0 Dual-Track Engine (`win_engine`)."""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any


def _ensure_utf8_stdio() -> None:
    """Force UTF-8 encoding on stdout/stderr so CJK paths and logs never garble on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _bootstrap_package_root() -> Path:
    """Insert `yichen-jianying-edit/` into `sys.path` before importing `win_engine`."""
    skill_root = Path(__file__).resolve().parents[1]
    skill_root_str = str(skill_root)
    norm_target = os.path.normcase(os.path.abspath(skill_root_str))
    existing = {os.path.normcase(os.path.abspath(p)) for p in sys.path if p}
    if norm_target not in existing:
        sys.path.insert(0, skill_root_str)
    return skill_root


_ensure_utf8_stdio()
_SKILL_ROOT = _bootstrap_package_root()

from win_engine import bootstrap_paths, resolve_jianying_paths
from win_engine.archive_bridge import ArchiveBridgeError, build_plan_from_archive
from win_engine.asset_catalog import (
    AssetNotFoundError,
    search_asset,
    sync_catalog,
)
from win_engine.draft_builder import build_draft, verify_draft
from win_engine.env_fix import check_env_detect_state, repair_env_detect_state
from win_engine.ffmpeg_exporter import (
    FFmpegExportError,
    detect_ffmpeg_encoders,
    export_ffmpeg,
    probe_nvenc_support,
    write_manifest,
)
from win_engine.plan_schema import (
    COMPILED_SCHEMA,
    PlanValidationError,
    from_compiled,
    validate_plan,
)
from win_engine.ui_exporter import export_draft_via_ui


def _read_json(path: Path) -> dict[str, Any]:
    """Load a UTF-8 JSON object from disk."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FileNotFoundError(f"Cannot read JSON file {path}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    """Write a UTF-8 JSON object to disk, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path.resolve()


def _safe_filename(name: str) -> str:
    """Convert an arbitrary project name into a filesystem-safe directory stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip()).strip(" .")
    return cleaned or "win_jianying_project"


def _module_info(mod_name: str) -> dict[str, Any]:
    """Inspect availability and origin of a Python module without mutating state."""
    spec = importlib.util.find_spec(mod_name)
    if spec is None:
        return {"available": False, "origin": None, "version": None}
    version = None
    try:
        version = importlib.metadata.version(mod_name)
    except importlib.metadata.PackageNotFoundError:
        try:
            mod = __import__(mod_name)
            version = getattr(mod, "__version__", None)
        except ImportError:
            version = None
    return {
        "available": True,
        "origin": spec.origin,
        "version": version,
    }


def _collect_doctor_report(*, fix_env_detect: bool = False) -> dict[str, Any]:
    """Run full environment diagnostics and optional EnvDetect repair."""
    boot = bootstrap_paths()
    paths = resolve_jianying_paths()

    env_repair_result: dict[str, Any] | None = None
    if fix_env_detect:
        env_repair_result = repair_env_detect_state(paths, apply=True)
    env_state = check_env_detect_state(paths)

    apps_dir = Path(paths["apps_dir"])
    jy_exe = Path(paths["jianying_exe"])
    draft_root = Path(paths["draft_root"])
    mix_mode_path = Path(paths["mix_mode_json"])
    lut_cfg_path = Path(paths["lut_import_cfg"])

    catalog = sync_catalog(write_cache=False)
    mix_modes = catalog.get("mix_modes", [])
    luts = catalog.get("luts", [])
    missing_luts = [entry["path"] for entry in luts if not entry.get("exists")]

    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    encoders: set[str] = set()
    h264_nvenc_ok = False
    hevc_nvenc_ok = False
    if ffmpeg_bin:
        try:
            encoders = detect_ffmpeg_encoders(ffmpeg_bin)
            h264_nvenc_ok = probe_nvenc_support(ffmpeg_bin, "h264_nvenc")
            hevc_nvenc_ok = probe_nvenc_support(ffmpeg_bin, "hevc_nvenc")
        except FFmpegExportError:
            pass

    pyjy_info = _module_info("pyJianYingDraft")
    uia_info = _module_info("uiautomation")

    critical_failures: list[str] = []
    warnings: list[str] = []

    if not jy_exe.is_file():
        critical_failures.append(f"JianyingPro.exe not found at {jy_exe}")
    if not draft_root.is_dir():
        critical_failures.append(f"Draft root directory not found at {draft_root}")
    if not mix_mode_path.is_file() or len(mix_modes) < 10:
        critical_failures.append(
            f"MixMode.json missing or incomplete (expected >=10 modes, found {len(mix_modes)})"
        )
    if not lut_cfg_path.is_file():
        warnings.append(f"LutImportCfg.json not found at {lut_cfg_path}")
    elif len(luts) < 6:
        warnings.append(
            f"LutImportCfg.json contains {len(luts)} LUTs (expected 6 configured LUTs)"
        )
    if missing_luts:
        critical_failures.append(
            f"Configured .cube LUT files missing on disk: {missing_luts}"
        )
    if not ffmpeg_bin or not ffprobe_bin:
        critical_failures.append("ffmpeg and/or ffprobe not found on PATH")
    if not h264_nvenc_ok or not hevc_nvenc_ok:
        warnings.append(
            f"NVENC hardware encoding check incomplete (h264_nvenc={h264_nvenc_ok}, hevc_nvenc={hevc_nvenc_ok}); Track 2 will use CPU fallback if needed"
        )
    if not pyjy_info["available"]:
        critical_failures.append("pyJianYingDraft is not importable")
    if not uia_info["available"]:
        critical_failures.append("uiautomation is not importable")
    if not env_state["healthy"]:
        critical_failures.extend(env_state["issues"])

    healthy = len(critical_failures) == 0

    return {
        "healthy": healthy,
        "critical_failures": critical_failures,
        "warnings": warnings,
        "python": {
            "executable": sys.executable,
            "version": sys.version.split()[0],
            "bootstrap": boot,
        },
        "jianying": {
            "apps_dir": str(apps_dir),
            "version": paths["version"],
            "exe": str(jy_exe),
            "exe_exists": jy_exe.is_file(),
            "draft_root": str(draft_root),
            "draft_root_exists": draft_root.is_dir(),
        },
        "resources": {
            "mix_mode_json": str(mix_mode_path),
            "mix_mode_exists": mix_mode_path.is_file(),
            "mix_mode_count": len(mix_modes),
            "lut_import_cfg": str(lut_cfg_path),
            "lut_cfg_exists": lut_cfg_path.is_file(),
            "lut_count": len(luts),
            "missing_luts": missing_luts,
            "catalog_filters": catalog["stats"]["filters"],
            "catalog_transitions": catalog["stats"]["transitions"],
            "drafts_scanned": catalog["stats"]["drafts_scanned"],
        },
        "ffmpeg": {
            "ffmpeg_path": ffmpeg_bin,
            "ffprobe_path": ffprobe_bin,
            "h264_nvenc": h264_nvenc_ok,
            "hevc_nvenc": hevc_nvenc_ok,
            "av1_nvenc": "av1_nvenc" in encoders,
        },
        "dependencies": {
            "pyJianYingDraft": pyjy_info,
            "uiautomation": uia_info,
        },
        "env_detect": env_state,
        "env_detect_repair": env_repair_result,
    }


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = _collect_doctor_report(fix_env_detect=args.fix_env_detect)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        jy = report["jianying"]
        res = report["resources"]
        ff = report["ffmpeg"]
        deps = report["dependencies"]
        env = report["env_detect"]

        print("=== win_engine Doctor ===")
        print(f"Status          : {'HEALTHY' if report['healthy'] else 'UNHEALTHY'}")
        print(
            f"Python          : {report['python']['version']} ({report['python']['executable']})"
        )
        print(
            f"Jianying 6.0    : version={jy['version']} exe_ok={jy['exe_exists']} ({jy['exe']})"
        )
        print(
            f"Draft Root      : exists={jy['draft_root_exists']} ({jy['draft_root']})"
        )
        print(
            f"MixMode.json    : exists={res['mix_mode_exists']} count={res['mix_mode_count']}"
        )
        print(
            f"LutImportCfg    : exists={res['lut_cfg_exists']} count={res['lut_count']} missing={len(res['missing_luts'])}"
        )
        print(
            f"FFmpeg / NVENC  : ffmpeg={'OK' if ff['ffmpeg_path'] else 'MISSING'} "
            f"ffprobe={'OK' if ff['ffprobe_path'] else 'MISSING'} "
            f"h264_nvenc={ff['h264_nvenc']} hevc_nvenc={ff['hevc_nvenc']}"
        )
        print(
            f"pyJianYingDraft : available={deps['pyJianYingDraft']['available']} "
            f"({deps['pyJianYingDraft']['origin']})"
        )
        print(
            f"uiautomation    : available={deps['uiautomation']['available']} "
            f"(version={deps['uiautomation']['version']})"
        )
        print(
            f"EnvDetect       : healthy={env['healthy']} "
            f"buriedPointLogCfg_disable={env['buried_point_log_cfg'].get('disable_env_detector')} "
            f"need_recheck={env['registry']['values'].get('need_recheck')}"
        )
        if report["env_detect_repair"] is not None:
            rep = report["env_detect_repair"]
            print(
                f"EnvDetect Fix   : applied={rep['applied']} changes={len(rep['changes'])} "
                f"verified_healthy={rep['verified_healthy']}"
            )
        for warn in report["warnings"]:
            print(f"[WARN] {warn}")
        for err in report["critical_failures"]:
            print(f"[FAIL] {err}")

    return 0 if report["healthy"] else 1


def _cmd_sync_catalog(args: argparse.Namespace) -> int:
    catalog = sync_catalog(cache_path=args.out)
    out_path = (
        str(Path(args.out).resolve()) if args.out else "default work/catalog.json"
    )
    if args.json:
        print(
            json.dumps(
                {
                    "cache_path": out_path,
                    "schema": catalog["schema"],
                    "stats": catalog["stats"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        stats = catalog["stats"]
        print(
            f"Synced catalog -> {out_path}\n"
            f"  mix_modes={stats['mix_modes']}, luts={stats['luts']}, "
            f"filters={stats['filters']}, transitions={stats['transitions']}, "
            f"drafts_scanned={stats['drafts_scanned']}"
        )
    return 0


def _cmd_search_asset(args: argparse.Namespace) -> int:
    matches = search_asset(args.query, kind=args.kind, limit=args.limit)
    if args.json:
        print(json.dumps(matches, ensure_ascii=False, indent=2))
        return 0

    if not matches:
        print(f"No assets matched query={args.query!r} kind={args.kind!r}.")
        return 1

    print(f"Found {len(matches)} match(es) for {args.query!r}:")
    for idx, entry in enumerate(matches, start=1):
        kind = entry.get("kind", "?")
        if kind == "mix_mode":
            print(
                f"  {idx}. [mix_mode] {entry.get('cn_tc_name') or entry.get('cn_name')} "
                f"({entry.get('name_id')}) effect_id={entry.get('effect_id')} "
                f"resource_id={entry.get('resource_id')} ffmpeg={entry.get('ffmpeg_mode')}"
            )
        elif kind == "lut":
            print(
                f"  {idx}. [lut] {entry.get('name')} exists={entry.get('exists')} "
                f"path={entry.get('path')}"
            )
        elif kind == "transition":
            print(
                f"  {idx}. [transition] {entry.get('name')} "
                f"effect_id={entry.get('effect_id')} resource_id={entry.get('resource_id')} "
                f"default_us={entry.get('default_duration_us')} source={entry.get('source')}"
            )
        else:
            print(
                f"  {idx}. [filter] {entry.get('name')} "
                f"effect_id={entry.get('effect_id')} resource_id={entry.get('resource_id')} "
                f"verified={entry.get('verified_in_draft')} source={entry.get('source')}"
            )
    return 0


def _cmd_from_compiled(args: argparse.Namespace) -> int:
    compiled = _read_json(args.compiled_json)
    if compiled.get("schema") != COMPILED_SCHEMA:
        raise PlanValidationError(
            f"Expected {COMPILED_SCHEMA!r} in {args.compiled_json}, got {compiled.get('schema')!r}"
        )

    plan = from_compiled(
        compiled,
        name=args.name,
        canvas=args.canvas,
        lut=args.lut,
        lut_intensity=args.lut_intensity,
        filter_name=args.filter,
        filter_intensity=args.filter_intensity,
        transition=args.transition,
        transition_duration_us=args.transition_duration_us,
        bgm=args.bgm,
        bgm_volume=args.bgm_volume,
        allow_missing_sfx=args.allow_missing_sfx,
    )
    out = _write_json(args.output, plan)
    print(
        json.dumps(
            {
                "plan_path": str(out),
                "schema": plan["schema"],
                "name": plan["name"],
                "canvas": plan["canvas"],
                "tracks": len(plan["tracks"]),
                "warnings": (plan.get("metadata") or {}).get("warnings", []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_from_archive(args: argparse.Namespace) -> int:
    plan = build_plan_from_archive(
        args.source_path,
        name=args.name,
        canvas=args.canvas,
        fps=args.fps,
        image_duration_us=args.image_duration_us,
        lut=args.lut,
        lut_intensity=args.lut_intensity,
        filter_name=args.filter,
        filter_intensity=args.filter_intensity,
        transition=args.transition,
        transition_duration_us=args.transition_duration_us,
        bgm=args.bgm,
        bgm_volume=args.bgm_volume,
        include_subtitles=not args.no_subtitles,
    )
    out = _write_json(args.output, plan)
    print(
        json.dumps(
            {
                "plan_path": str(out),
                "schema": plan["schema"],
                "name": plan["name"],
                "canvas": plan["canvas"],
                "tracks": len(plan["tracks"]),
                "items": len((plan.get("metadata") or {}).get("items", [])),
                "warnings": (plan.get("metadata") or {}).get("warnings", []),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _build_draft_manifest_entry(result: dict[str, Any]) -> dict[str, Any]:
    """Convert `build_draft()` return dictionary into `manifest.json` `draft` section."""
    return {
        "name": result["name"],
        "path": result["draft_dir"],
        "verified": bool(result["verification"]["valid"]),
        "overwritten": bool(result["overwritten"]),
    }


def _cmd_build_draft(args: argparse.Namespace) -> int:
    plan = _read_json(args.plan_json)
    if args.name:
        plan["name"] = args.name
    result = build_draft(
        plan,
        draft_root=args.draft_root,
        overwrite=args.overwrite,
        on_conflict=args.on_conflict,
    )
    if args.manifest:
        write_manifest(
            args.manifest,
            plan_name=result["name"],
            mode="draft",
            draft_info=_build_draft_manifest_entry(result),
            ffmpeg_info=None,
            ui_export_info=None,
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"Built & verified draft '{result['name']}' -> {result['draft_dir']} "
            f"(duration_us={result['duration_us']}, overwritten={result['overwritten']})"
        )
    return 0


def _cmd_verify_draft(args: argparse.Namespace) -> int:
    result = verify_draft(args.draft_dir, assert_valid=False)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "VALID" if result["valid"] else "INVALID"
        print(f"verify-draft [{status}]: {args.draft_dir}")
        if result["summary"]:
            print(f"  summary: {json.dumps(result['summary'], ensure_ascii=False)}")
        for warn in result["warnings"]:
            print(f"  [WARN] {warn}")
        for err in result["errors"]:
            print(f"  [ERR]  {err}")
    return 0 if result["valid"] else 1


def _cmd_export_ui(args: argparse.Namespace) -> int:
    result = export_draft_via_ui(
        args.draft_name,
        args.output,
        resolution=args.resolution,
        fps=args.fps,
        timeout_sec=args.timeout,
        overwrite=args.overwrite,
    )
    if args.manifest:
        write_manifest(
            args.manifest,
            plan_name=args.draft_name,
            mode="ui",
            draft_info=None,
            ffmpeg_info=None,
            ui_export_info=result,
        )
    if args.json or not result.get("success"):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"UI exported '{result['draft_name']}' -> {result['output_path']} "
            f"({result['width']}x{result['height']}, {result['duration_sec']}s)"
        )
    return 0 if result.get("success") else 1


def _cmd_export_ffmpeg(args: argparse.Namespace) -> int:
    plan = _read_json(args.plan_json)
    result = export_ffmpeg(
        plan,
        args.output,
        preset=args.preset,
        allow_cpu_fallback=args.allow_cpu_fallback,
        overwrite=args.overwrite,
        manifest_path=args.manifest,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"FFmpeg rendered ({result['preset']} / {result['codec']}) -> {result['path']} "
            f"({result['width']}x{result['height']}, {result['duration_sec']}s)"
        )
        for warn in result.get("warnings") or []:
            print(f"  [WARN] {warn}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    raw_plan = _read_json(args.plan_json)
    if args.name:
        raw_plan["name"] = args.name
    plan = validate_plan(raw_plan)

    mode: str = args.mode
    safe_name = _safe_filename(plan["name"])

    if args.out_dir:
        out_dir = Path(args.out_dir)
    elif args.output_mp4:
        out_dir = Path(args.output_mp4).parent
    else:
        out_dir = _SKILL_ROOT / "work" / "runs" / safe_name

    output_mp4 = Path(args.output_mp4) if args.output_mp4 else (out_dir / "render.mp4")
    manifest_path = (
        Path(args.manifest) if args.manifest else (out_dir / "manifest.json")
    )

    draft_res: dict[str, Any] | None = None
    draft_manifest_entry: dict[str, Any] | None = None
    ffmpeg_res: dict[str, Any] | None = None
    ui_res: dict[str, Any] | None = None

    if mode in ("draft", "ui", "both"):
        draft_res = build_draft(
            plan,
            draft_root=args.draft_root,
            overwrite=args.overwrite,
            on_conflict=args.on_conflict,
        )
        draft_manifest_entry = _build_draft_manifest_entry(draft_res)

    if mode in ("ffmpeg", "both"):
        ffmpeg_res = export_ffmpeg(
            plan,
            output_mp4,
            preset=args.preset,
            allow_cpu_fallback=args.allow_cpu_fallback,
            overwrite=args.overwrite,
            manifest_path=None,
        )

    if mode == "ui":
        assert draft_res is not None
        ui_res = export_draft_via_ui(
            draft_res["name"],
            output_mp4,
            resolution=args.resolution,
            fps=args.fps or int(plan["canvas"]["fps"]),
            timeout_sec=args.timeout,
            overwrite=args.overwrite,
        )

    written_manifest = write_manifest(
        manifest_path,
        plan_name=draft_res["name"] if draft_res else plan["name"],
        mode=mode,
        draft_info=draft_manifest_entry,
        ffmpeg_info=ffmpeg_res,
        ui_export_info=ui_res,
    )

    summary = {
        "mode": mode,
        "plan_name": draft_res["name"] if draft_res else plan["name"],
        "manifest": str(written_manifest),
        "draft": draft_manifest_entry,
        "ffmpeg": ffmpeg_res,
        "ui_export": ui_res,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if mode == "ui" and ui_res is not None and not ui_res.get("success"):
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser for `win_jianying.py`."""
    parser = argparse.ArgumentParser(
        prog="win_jianying.py",
        description=(
            "Windows Jianying 6.0.0 Dual-Track Automation Engine (`win_engine`). "
            "Supports native plaintext draft generation (Track 1A), optional UI export "
            "(Track 1B), and FFmpeg NVENC rendering (Track 2)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser(
        "doctor",
        help="Check Jianying 6.0.0 paths, MixMode/LUT resources, FFmpeg NVENC, dependencies, and EnvDetect state.",
    )
    p_doc.add_argument(
        "--fix-env-detect",
        action="store_true",
        help="Safely repair HKCU/EnvDetect.json/commonSetting.ini EnvDetect startup loop (requires Jianying closed).",
    )
    p_doc.add_argument("--json", action="store_true", help="Output JSON report.")
    p_doc.set_defaults(handler=_cmd_doctor)

    # sync-catalog
    p_sync = sub.add_parser(
        "sync-catalog",
        help="Scan MixMode.json, LutImportCfg.json, local drafts, and pyJianYingDraft metadata into catalog cache.",
    )
    p_sync.add_argument(
        "--out", type=Path, default=None, help="Output catalog JSON path."
    )
    p_sync.add_argument("--json", action="store_true", help="Output JSON summary.")
    p_sync.set_defaults(handler=_cmd_sync_catalog)

    # search-asset
    p_search = sub.add_parser(
        "search-asset",
        help="Search MixMode, LUT, Filter, or Transition assets in the catalog.",
    )
    p_search.add_argument(
        "query", help="Search query string (use '' to list top entries)."
    )
    p_search.add_argument(
        "--kind",
        choices=["mix_mode", "lut", "filter", "transition"],
        default=None,
        help="Restrict search to a single asset kind.",
    )
    p_search.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum results to return (default: 10).",
    )
    p_search.add_argument("--json", action="store_true", help="Output JSON matches.")
    p_search.set_defaults(handler=_cmd_search_asset)

    # from-compiled
    p_fc = sub.add_parser(
        "from-compiled",
        help="Convert edit_plan.py `jianying-compiled-plan/v1` JSON into `win-jianying-plan/v1`.",
    )
    p_fc.add_argument("compiled_json", type=Path, help="Input compiled.json path.")
    p_fc.add_argument(
        "-o", "--output", required=True, type=Path, help="Output plan JSON path."
    )
    p_fc.add_argument("--name", default=None, help="Override draft project name.")
    p_fc.add_argument(
        "--canvas", default=None, help="Override canvas size as WIDTHxHEIGHT."
    )
    p_fc.add_argument(
        "--lut", default=None, help="Optional .cube LUT path or catalog query."
    )
    p_fc.add_argument(
        "--lut-intensity", type=float, default=1.0, help="LUT intensity in [0.0, 1.0]."
    )
    p_fc.add_argument(
        "--filter", default=None, help="Optional built-in Jianying filter name."
    )
    p_fc.add_argument(
        "--filter-intensity",
        type=float,
        default=1.0,
        help="Filter intensity in [0.0, 1.0].",
    )
    p_fc.add_argument(
        "--transition", default=None, help="Optional transition between video segments."
    )
    p_fc.add_argument(
        "--transition-duration-us",
        type=int,
        default=None,
        help="Transition duration in microseconds.",
    )
    p_fc.add_argument(
        "--bgm", type=Path, default=None, help="Optional local BGM audio path."
    )
    p_fc.add_argument(
        "--bgm-volume",
        type=float,
        default=0.15,
        help="BGM linear gain (default: 0.15).",
    )
    p_fc.add_argument(
        "--allow-missing-sfx",
        action="store_true",
        help="Warn and omit unresolved sfx cues (e.g., 啵1) instead of failing.",
    )
    p_fc.set_defaults(handler=_cmd_from_compiled)

    # from-archive
    p_fa = sub.add_parser(
        "from-archive",
        help="Convert `yichen-content-archive` output path (Douyin/XHS/archive root) into `win-jianying-plan/v1`.",
    )
    p_fa.add_argument("source_path", type=Path, help="Archive file or directory path.")
    p_fa.add_argument(
        "-o", "--output", required=True, type=Path, help="Output plan JSON path."
    )
    p_fa.add_argument("--name", default=None, help="Override draft project name.")
    p_fa.add_argument(
        "--canvas", default=None, help="Override canvas size as WIDTHxHEIGHT."
    )
    p_fa.add_argument(
        "--fps",
        type=int,
        default=30,
        choices=[24, 25, 30, 50, 60],
        help="Timeline FPS (default: 30).",
    )
    p_fa.add_argument(
        "--image-duration-us",
        type=int,
        default=3_000_000,
        help="Duration per slide in microseconds for image notes (default: 3000000).",
    )
    p_fa.add_argument(
        "--lut", default=None, help="Optional .cube LUT path or catalog query."
    )
    p_fa.add_argument(
        "--lut-intensity", type=float, default=1.0, help="LUT intensity in [0.0, 1.0]."
    )
    p_fa.add_argument(
        "--filter", default=None, help="Optional built-in Jianying filter name."
    )
    p_fa.add_argument(
        "--filter-intensity",
        type=float,
        default=1.0,
        help="Filter intensity in [0.0, 1.0].",
    )
    p_fa.add_argument(
        "--transition", default=None, help="Optional transition between video segments."
    )
    p_fa.add_argument(
        "--transition-duration-us",
        type=int,
        default=None,
        help="Transition duration in microseconds.",
    )
    p_fa.add_argument(
        "--bgm", type=Path, default=None, help="Optional local BGM audio path."
    )
    p_fa.add_argument(
        "--bgm-volume",
        type=float,
        default=0.15,
        help="BGM linear gain (default: 0.15).",
    )
    p_fa.add_argument(
        "--no-subtitles",
        action="store_true",
        help="Do not import .srt subtitles from Xiaohongshu video items.",
    )
    p_fa.set_defaults(handler=_cmd_from_archive)

    # build-draft
    p_bd = sub.add_parser(
        "build-draft",
        help="Build and structurally verify a native Jianying 6.0.0 plaintext draft (Track 1A).",
    )
    p_bd.add_argument(
        "plan_json", type=Path, help="Input `win-jianying-plan/v1` JSON path."
    )
    p_bd.add_argument(
        "--draft-root",
        type=Path,
        default=None,
        help="Override com.lveditor.draft root.",
    )
    p_bd.add_argument("--name", default=None, help="Override draft name.")
    p_bd.add_argument(
        "--overwrite",
        action="store_true",
        help="Explicitly wipe existing target draft folder (including stale encrypted draft_content.json).",
    )
    p_bd.add_argument(
        "--on-conflict",
        choices=["error", "timestamp"],
        default="error",
        help="Behavior when draft exists and --overwrite is not set (default: error).",
    )
    p_bd.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional manifest.json output path.",
    )
    p_bd.add_argument("--json", action="store_true", help="Output JSON summary.")
    p_bd.set_defaults(handler=_cmd_build_draft)

    # verify-draft
    p_vd = sub.add_parser(
        "verify-draft",
        help="Structurally verify an existing Jianying 6.0.0 draft folder.",
    )
    p_vd.add_argument("draft_dir", type=Path, help="Path to the draft folder.")
    p_vd.add_argument(
        "--json", action="store_true", help="Output JSON verification result."
    )
    p_vd.set_defaults(handler=_cmd_verify_draft)

    # export-ui
    p_ui = sub.add_parser(
        "export-ui",
        help="Export a Jianying draft via Windows UI Automation (Track 1B).",
    )
    p_ui.add_argument(
        "draft_name", help="Exact draft folder name shown on Jianying HomePage."
    )
    p_ui.add_argument(
        "-o", "--output", required=True, type=Path, help="Output MP4 path."
    )
    p_ui.add_argument(
        "--resolution",
        default="1080",
        choices=["480", "720", "1080", "2K", "4K", "8K"],
        help="UI export resolution (default: 1080).",
    )
    p_ui.add_argument(
        "--fps",
        type=int,
        default=30,
        choices=[24, 25, 30, 50, 60],
        help="UI export FPS (default: 30).",
    )
    p_ui.add_argument(
        "--timeout",
        type=float,
        default=1200.0,
        help="Export timeout in seconds (default: 1200).",
    )
    p_ui.add_argument(
        "--overwrite", action="store_true", help="Overwrite existing output MP4."
    )
    p_ui.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional manifest.json output path.",
    )
    p_ui.add_argument("--json", action="store_true", help="Output JSON result.")
    p_ui.set_defaults(handler=_cmd_export_ui)

    # export-ffmpeg
    p_ff = sub.add_parser(
        "export-ffmpeg",
        help="Render a `win-jianying-plan/v1` plan directly via FFmpeg NVENC (Track 2).",
    )
    p_ff.add_argument(
        "plan_json", type=Path, help="Input `win-jianying-plan/v1` JSON path."
    )
    p_ff.add_argument(
        "-o", "--output", required=True, type=Path, help="Output MP4 path."
    )
    p_ff.add_argument(
        "--preset",
        choices=["fast", "high"],
        default="fast",
        help="fast=h264_nvenc 10Mbps (default), high=hevc_nvenc 25Mbps.",
    )
    p_ff.add_argument(
        "--overwrite", action="store_true", help="Overwrite existing output MP4."
    )
    p_ff.add_argument(
        "--allow-cpu-fallback",
        action="store_true",
        help="Fall back to libx264 if NVENC fails at runtime.",
    )
    p_ff.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional manifest.json output path.",
    )
    p_ff.add_argument("--json", action="store_true", help="Output JSON summary.")
    p_ff.set_defaults(handler=_cmd_export_ffmpeg)

    # run
    p_run = sub.add_parser(
        "run",
        help="Run dual-track workflow (Track 1A draft, Track 1B UI export, and/or Track 2 FFmpeg NVENC) and write manifest.json.",
    )
    p_run.add_argument(
        "plan_json", type=Path, help="Input `win-jianying-plan/v1` JSON path."
    )
    p_run.add_argument(
        "--mode",
        choices=["draft", "ffmpeg", "ui", "both"],
        default="both",
        help="Execution track(s): draft (1A), ffmpeg (2), ui (1A+1B), both (1A+2, default).",
    )
    p_run.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory for render.mp4 and manifest.json.",
    )
    p_run.add_argument(
        "--output-mp4", type=Path, default=None, help="Explicit output MP4 path."
    )
    p_run.add_argument(
        "--draft-root",
        type=Path,
        default=None,
        help="Override com.lveditor.draft root.",
    )
    p_run.add_argument("--name", default=None, help="Override project / draft name.")
    p_run.add_argument(
        "--preset",
        choices=["fast", "high"],
        default="fast",
        help="FFmpeg preset: fast=h264_nvenc 10Mbps (default), high=hevc_nvenc 25Mbps.",
    )
    p_run.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing draft and output MP4.",
    )
    p_run.add_argument(
        "--on-conflict",
        choices=["error", "timestamp"],
        default="error",
        help="Draft conflict policy when --overwrite is not set (default: error).",
    )
    p_run.add_argument(
        "--resolution",
        default="1080",
        choices=["480", "720", "1080", "2K", "4K", "8K"],
        help="UI export resolution when --mode ui (default: 1080).",
    )
    p_run.add_argument(
        "--fps",
        type=int,
        default=None,
        choices=[24, 25, 30, 50, 60],
        help="Optional UI export FPS override.",
    )
    p_run.add_argument(
        "--timeout",
        type=float,
        default=1200.0,
        help="UI export timeout in seconds (default: 1200).",
    )
    p_run.add_argument(
        "--allow-cpu-fallback",
        action="store_true",
        help="Fall back to libx264 if NVENC fails at runtime.",
    )
    p_run.add_argument(
        "--manifest", type=Path, default=None, help="Explicit manifest.json path."
    )
    p_run.add_argument(
        "--json", action="store_true", help="Output JSON summary (default behavior)."
    )
    p_run.set_defaults(handler=_cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `win_jianying.py`."""
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (
        AssetNotFoundError,
        ArchiveBridgeError,
        PlanValidationError,
        FFmpegExportError,
        FileNotFoundError,
        FileExistsError,
        PermissionError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
