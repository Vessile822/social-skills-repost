"""Diagnostics and safe idempotent repair for Jianying 6.0.0 EnvDetect startup loop.

Root cause documented for JianyingPro 6.0.0.11707:
- `VECreator.dll` checks `HKCU\\Software\\Bytedance\\JianyingPro` (`need_recheck`,
  `disable_env_detector`, `env_detector_version`, etc.). When `need_recheck == 1`
  and `disable_env_detector` is 0/absent, `JianyingPro.exe` launches `VEDetector.exe`.
- On newer NVIDIA drivers (e.g. `32.0.16.1692`), foreground `VEDetector.exe` (`CheckAll`)
  aborts inside `type:11` (`NvSettingsCheck` -> `updateDriver.cpp:1226`) before
  reaching `checkFinish`, leaving `need_recheck=1`, `EnvDetect.json` frozen at an
  older driver version, and `commonSetting.ini` `nv_driver_branch_version` out of sync.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from . import resolve_jianying_paths

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:
    psutil = None

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows guard
    winreg = None  # type: ignore[assignment]

REGISTRY_SUBKEY = r"Software\Bytedance\JianyingPro"
TARGET_PROCESSES = ("JianyingPro.exe", "VEDetector.exe")
INSPECTED_REGISTRY_VALUES = (
    "disable_env_detector",
    "need_recheck",
    "env_detector_version",
    "last_checked_version",
    "lastCheckVideoDriverEx",
    "checkDriverInterval",
)


def _list_running_target_processes() -> list[dict[str, Any]]:
    """Return running `JianyingPro.exe` / `VEDetector.exe` process entries."""
    targets_lower = {name.lower(): name for name in TARGET_PROCESSES}
    found: list[dict[str, Any]] = []

    if psutil is not None:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = proc.info.get("name") or ""
                key = pname.lower()
                if key in targets_lower:
                    found.append(
                        {"name": targets_lower[key], "pid": proc.info.get("pid")}
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return found

    if os.name != "nt":
        return found

    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        reader = csv.reader(io.StringIO(proc.stdout or ""))
        for row in reader:
            if not row:
                continue
            pname = row[0].strip()
            key = pname.lower()
            if key in targets_lower:
                pid_val: int | None = None
                if len(row) > 1:
                    try:
                        pid_val = int(row[1].strip())
                    except ValueError:
                        pid_val = None
                found.append({"name": targets_lower[key], "pid": pid_val})
    except OSError:
        pass
    return found


def _read_registry_values(subkey: str = REGISTRY_SUBKEY) -> dict[str, Any]:
    """Read inspected EnvDetect registry values under `HKCU\\Software\\Bytedance\\JianyingPro`."""
    result: dict[str, Any] = {
        "hive": "HKEY_CURRENT_USER",
        "subkey": subkey,
        "exists": False,
        "values": {k: None for k in INSPECTED_REGISTRY_VALUES},
        "types": {},
    }
    if winreg is None:
        return result

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ
        ) as key:
            result["exists"] = True
            for name in INSPECTED_REGISTRY_VALUES:
                try:
                    val, reg_type = winreg.QueryValueEx(key, name)
                    result["values"][name] = val
                    result["types"][name] = reg_type
                except FileNotFoundError:
                    result["values"][name] = None
    except FileNotFoundError:
        result["exists"] = False
    except OSError as exc:
        result["error"] = str(exc)
    return result


def _write_registry_dword(subkey: str, name: str, value: int) -> None:
    """Write a `REG_DWORD` value under `HKCU\\<subkey>`."""
    if winreg is None:
        raise RuntimeError("winreg is unavailable on this platform")
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value))


def _derive_nv_branch_version(driver_version: str | None) -> str | None:
    """Derive Jianying `nv_driver_branch_version` (e.g. `616.92`) from WDDM driver string."""
    if not driver_version:
        return None
    raw = str(driver_version).strip()
    if re.fullmatch(r"\d{3}\.\d{2}", raw):
        return raw
    digits = "".join(part for part in raw.split(".") if part.isdigit())
    if len(digits) >= 5:
        tail = digits[-5:]
        return f"{tail[:3]}.{tail[3:]}"
    return None


def _extract_nvidia_driver_from_env_json(payload: Any) -> str | None:
    """Extract NVIDIA (`10DE`) or primary `driver_version` from `EnvDetect*.json`."""
    if not isinstance(payload, dict):
        return None
    fallback: str | None = None
    for section in payload.values():
        if not isinstance(section, dict):
            continue
        cards = (section.get("sys_env") or {}).get("graphics_card")
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict):
                continue
            ver = str(card.get("driver_version") or "").strip()
            if not ver:
                continue
            vendor = str(card.get("vendor_id") or "").upper()
            if vendor == "10DE":
                return ver
            if fallback is None and card.get("enable"):
                fallback = ver
    return fallback


def _detect_live_gpu_driver(
    simulate_driver: str | None = None,
) -> dict[str, str | None]:
    """Detect current GPU WDDM driver version and NVIDIA branch version."""
    wddm_driver: str | None = None
    nv_branch: str | None = None

    # 1. Try nvidia-smi for exact branch version (e.g. 616.92)
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            first_line = (proc.stdout or "").strip().splitlines()[0].strip()
            if first_line:
                nv_branch = first_line
    except (OSError, IndexError, subprocess.SubprocessError):
        pass

    # 2. Try WMI/CIM for Windows WDDM version (e.g. 32.0.16.1692)
    if os.name == "nt":
        try:
            ps_cmd = (
                "Get-CimInstance Win32_VideoController | "
                "Where-Object { $_.PNPDeviceID -like '*VEN_10DE*' -or $_.Name -like '*NVIDIA*' } | "
                "Select-Object -First 1 -ExpandProperty DriverVersion"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                candidate = (proc.stdout or "").strip().splitlines()
                if candidate and candidate[0].strip():
                    wddm_driver = candidate[0].strip()
        except (OSError, subprocess.SubprocessError):
            pass

    if not wddm_driver and simulate_driver:
        wddm_driver = simulate_driver
    if not nv_branch and wddm_driver:
        nv_branch = _derive_nv_branch_version(wddm_driver)

    return {
        "wddm_driver_version": wddm_driver,
        "nv_driver_branch_version": nv_branch,
        "simulate_driver_version": simulate_driver,
    }


def _read_ini_general_key(ini_path: Path, key: str) -> tuple[bool, str | None]:
    """Read a key under `[General]` from a Qt INI file without altering binary escapes."""
    if not ini_path.is_file():
        return False, None
    raw_text = ini_path.read_bytes().decode("utf-8", errors="surrogateescape")
    in_general = False
    prefix = f"{key.lower()}="
    for line in raw_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_general = stripped.lower() == "[general]"
            continue
        if in_general and stripped.lower().startswith(prefix):
            return True, stripped.split("=", 1)[1].strip()
    return True, None


def _update_ini_general_key(ini_path: Path, key: str, value: str) -> bool:
    """Surgically update/add `key=value` under `[General]`, preserving all other lines verbatim."""
    if ini_path.is_file():
        raw_bytes = ini_path.read_bytes()
        newline = "\r\n" if b"\r\n" in raw_bytes else "\n"
        text = raw_bytes.decode("utf-8", errors="surrogateescape")
    else:
        ini_path.parent.mkdir(parents=True, exist_ok=True)
        newline = "\r\n"
        text = ""

    lines = text.splitlines(keepends=False)
    prefix = f"{key.lower()}="
    in_general = False
    general_idx: int | None = None
    replaced = False
    out_lines: list[str] = []

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_general and not replaced:
                out_lines.append(f"{key}={value}")
                replaced = True
            in_general = stripped.lower() == "[general]"
            if in_general:
                general_idx = idx
            out_lines.append(line)
            continue

        if in_general and stripped.lower().startswith(prefix):
            out_lines.append(f"{key}={value}")
            replaced = True
        else:
            out_lines.append(line)

    if not replaced:
        if general_idx is not None:
            out_lines.append(f"{key}={value}")
        else:
            out_lines.extend(["[General]", f"{key}={value}"])

    trailing = newline if (not text or text.endswith(("\n", "\r"))) else ""
    new_text = newline.join(out_lines) + trailing
    ini_path.write_bytes(new_text.encode("utf-8", errors="surrogateescape"))
    return True


def _is_qt_ini_truthy(val: str | None) -> bool:
    """Evaluate Qt `QVariant::toBool()` semantics for an INI string value."""
    if val is None:
        return False
    norm = val.strip().lower()
    if norm in {"true", "yes", "on"}:
        return True
    if norm in {"", "false", "no", "off", "0"}:
        return False
    try:
        return int(norm) != 0
    except ValueError:
        return True


def _read_ini_nv_branch(ini_path: Path) -> tuple[bool, str | None]:
    """Read `nv_driver_branch_version` from `commonSetting.ini` without altering Qt binary strings."""
    return _read_ini_general_key(ini_path, "nv_driver_branch_version")


def _update_ini_nv_branch(ini_path: Path, new_branch: str) -> bool:
    """Surgically update `nv_driver_branch_version` in `[General]`, preserving all other lines verbatim."""
    return _update_ini_general_key(ini_path, "nv_driver_branch_version", new_branch)


def _inspect_recent_vedetector_logs(
    log_dir: Path | None, limit: int = 10
) -> dict[str, Any]:
    """Inspect recent `VeDetector_*.log` files for foreground `CheckAll` abort (`finish=False`)."""
    summary: dict[str, Any] = {
        "log_dir": str(log_dir) if log_dir else None,
        "logs_inspected": 0,
        "latest_log": None,
        "foreground_checkall_count": 0,
        "foreground_checkall_aborted_count": 0,
        "foreground_checkall_aborted": False,
        "aborted_logs": [],
    }
    if log_dir is None or not log_dir.is_dir():
        return summary

    logs = sorted(
        log_dir.glob("VeDetector_*.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:limit]
    summary["logs_inspected"] = len(logs)
    if logs:
        summary["latest_log"] = logs[0].name

    for log_path in logs:
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        is_simulate = "CheckAllSimulate" in text
        is_checkall = (
            "DetectorManager::CheckAll)" in text or "checkall enter" in text.lower()
        ) and not is_simulate
        if not is_checkall:
            continue

        summary["foreground_checkall_count"] += 1
        has_finish_true = (
            "checkFinish" in text
            or "finish=True" in text
            or "finish:1" in text
            or "finish: 1" in text
        )
        has_explicit_finish_false = "finish=False" in text or "finish:0" in text
        if has_explicit_finish_false or not has_finish_true:
            summary["foreground_checkall_aborted_count"] += 1
            aborted_at_type11 = "type:11" in text
            summary["aborted_logs"].append(
                {
                    "file": log_path.name,
                    "finish": False,
                    "aborted_at_type11": aborted_at_type11,
                    "lines": len(text.splitlines()),
                }
            )

    summary["foreground_checkall_aborted"] = (
        summary["foreground_checkall_aborted_count"] > 0
    )
    return summary


def check_env_detect_state(paths: dict[str, Any] | None = None) -> dict[str, Any]:
    """Inspect Jianying 6.0.0 EnvDetect registry, config files, processes, and logs.

    Args:
        paths: Optional path dictionary (defaults to `resolve_jianying_paths()`).

    Returns:
        Structured diagnostic dictionary with `healthy`, `issues`, `processes`,
        `registry`, `env_detect_json`, `env_detect_simulate_json`,
        `common_setting_ini`, `detected_driver`, and `recent_logs`.
    """
    resolved = dict(paths or resolve_jianying_paths())
    env_json_path = Path(resolved["env_detect_json"])
    sim_json_path = Path(resolved["env_detect_simulate_json"])
    ini_path = Path(resolved["common_setting_ini"])
    buried_cfg_path = Path(
        resolved.get("buried_point_log_cfg")
        or (env_json_path.parent / "buriedPointLogCfg")
    )
    log_dir = Path(resolved["log_dir"]) if resolved.get("log_dir") else None

    running_procs = _list_running_target_processes()
    jianying_running = any(
        p["name"].lower() == "jianyingpro.exe" for p in running_procs
    )
    vedetector_running = any(
        p["name"].lower() == "vedetector.exe" for p in running_procs
    )

    registry = _read_registry_values()

    env_payload: Any = None
    env_driver: str | None = None
    if env_json_path.is_file():
        try:
            env_payload = json.loads(env_json_path.read_text(encoding="utf-8"))
            env_driver = _extract_nvidia_driver_from_env_json(env_payload)
        except (OSError, ValueError):
            pass

    sim_payload: Any = None
    sim_driver: str | None = None
    if sim_json_path.is_file():
        try:
            sim_payload = json.loads(sim_json_path.read_text(encoding="utf-8"))
            sim_driver = _extract_nvidia_driver_from_env_json(sim_payload)
        except (OSError, ValueError):
            pass

    detected_driver = _detect_live_gpu_driver(simulate_driver=sim_driver)
    ini_exists, ini_nv_branch = _read_ini_nv_branch(ini_path)
    buried_exists, buried_disable_raw = _read_ini_general_key(
        buried_cfg_path, "disable_env_detector"
    )
    buried_disabled_effective = _is_qt_ini_truthy(buried_disable_raw)
    recent_logs = _inspect_recent_vedetector_logs(log_dir)

    issues: list[str] = []
    reg_vals = registry.get("values") or {}
    need_recheck = reg_vals.get("need_recheck")

    # VECreator.dll (`CheckEnvDetectorTask::needStartVEDetectorUI` -> 0x7e2500) reads
    # `disable_env_detector` from `VEConfig::getBuriedPointLogCfgIni()`
    # (`Config/buriedPointLogCfg`), NOT from HKCU registry or `globalSetting`.
    # When true, it short-circuits before checking `need_recheck`.
    if not buried_disabled_effective:
        issues.append(
            "Config/buriedPointLogCfg [General] disable_env_detector is not true "
            "(read by VEConfig::getBuriedPointLogCfgIni before VEDetector UI check)"
        )
        if need_recheck == 1:
            issues.append(
                "Registry need_recheck is 1 (triggers VEDetector UI on startup when buriedPointLogCfg disable_env_detector is not true)"
            )

    expected_wddm = detected_driver.get("wddm_driver_version")
    if (
        env_json_path.is_file()
        and expected_wddm
        and env_driver
        and env_driver != expected_wddm
    ):
        issues.append(
            f"EnvDetect.json driver_version ({env_driver}) differs from installed GPU driver ({expected_wddm})"
        )

    expected_branch = detected_driver.get("nv_driver_branch_version")
    if (
        ini_exists
        and expected_branch
        and ini_nv_branch
        and ini_nv_branch != expected_branch
    ):
        issues.append(
            f"commonSetting.ini nv_driver_branch_version ({ini_nv_branch}) differs from current driver ({expected_branch})"
        )

    healthy = len(issues) == 0

    return {
        "healthy": healthy,
        "issues": issues,
        "processes": {
            "running": running_procs,
            "jianying_running": jianying_running,
            "vedetector_running": vedetector_running,
        },
        "registry": registry,
        "env_detect_json": {
            "path": str(env_json_path),
            "exists": env_json_path.is_file(),
            "driver_version": env_driver,
            "backup_exists": Path(f"{env_json_path}.bak").is_file(),
        },
        "env_detect_simulate_json": {
            "path": str(sim_json_path),
            "exists": sim_json_path.is_file(),
            "driver_version": sim_driver,
        },
        "common_setting_ini": {
            "path": str(ini_path),
            "exists": ini_exists,
            "nv_driver_branch_version": ini_nv_branch,
            "backup_exists": Path(f"{ini_path}.bak").is_file(),
        },
        "buried_point_log_cfg": {
            "path": str(buried_cfg_path),
            "exists": buried_exists,
            "disable_env_detector": buried_disable_raw,
            "disabled_effective": buried_disabled_effective,
            "backup_exists": Path(f"{buried_cfg_path}.bak").is_file(),
        },
        "detected_driver": detected_driver,
        "recent_logs": recent_logs,
    }


def _create_non_clobber_file_backup(path: Path) -> str | None:
    """Create `<path>.bak` only if it does not already exist. Returns backup path or None."""
    if not path.is_file():
        return None
    bak_path = Path(f"{path}.bak")
    if not bak_path.exists():
        shutil.copy2(path, bak_path)
    return str(bak_path)


def _sync_env_detect_driver(payload: dict[str, Any], target_driver: str) -> int:
    """Update NVIDIA/enabled `driver_version` fields inside `EnvDetect.json` preserving entries."""
    updates = 0
    for section in payload.values():
        if not isinstance(section, dict):
            continue
        cards = (section.get("sys_env") or {}).get("graphics_card")
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict):
                continue
            vendor = str(card.get("vendor_id") or "").upper()
            if (vendor == "10DE" or (vendor == "" and card.get("enable"))) and card.get(
                "driver_version"
            ) != target_driver:
                card["driver_version"] = target_driver
                updates += 1
    return updates


def repair_env_detect_state(
    paths: dict[str, Any] | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """Safely diagnose and repair Jianying 6.0.0 EnvDetect state with non-clobbering backups.

    Raises `RuntimeError` if `JianyingPro.exe` or `VEDetector.exe` is running (never kills processes).

    Args:
        paths: Optional path dictionary (defaults to `resolve_jianying_paths()`).
        apply: When True, persist registry and config updates; when False, return dry-run plan.

    Returns:
        Structured summary with backups, before/after state, applied changes, and verification.
    """
    resolved = dict(paths or resolve_jianying_paths())
    before = check_env_detect_state(resolved)

    running = before["processes"]["running"]
    if running:
        names = ", ".join(f"{p['name']} (PID {p['pid']})" for p in running)
        raise RuntimeError(
            f"Cannot repair EnvDetect state while Jianying processes are running: {names}. "
            "Please close JianyingPro completely from its window/tray and retry (win_engine will never force-kill processes)."
        )

    env_json_path = Path(resolved["env_detect_json"])
    ini_path = Path(resolved["common_setting_ini"])
    buried_cfg_path = Path(
        resolved.get("buried_point_log_cfg")
        or (env_json_path.parent / "buriedPointLogCfg")
    )
    reg_bak_path = env_json_path.parent / "hkcu_jianyingpro.envdetect.bak.json"

    target_wddm = before["detected_driver"].get("wddm_driver_version")
    target_branch = before["detected_driver"].get("nv_driver_branch_version")

    planned_changes: list[dict[str, Any]] = []
    reg_vals = before["registry"]["values"]
    if not before["buried_point_log_cfg"]["disabled_effective"]:
        planned_changes.append(
            {
                "target": f"{buried_cfg_path}::disable_env_detector",
                "before": before["buried_point_log_cfg"].get("disable_env_detector"),
                "after": "true",
            }
        )
    if reg_vals.get("need_recheck") != 0:
        planned_changes.append(
            {
                "target": f"HKCU\\{REGISTRY_SUBKEY}\\need_recheck",
                "before": reg_vals.get("need_recheck"),
                "after": 0,
            }
        )
    if reg_vals.get("disable_env_detector") != 1:
        planned_changes.append(
            {
                "target": f"HKCU\\{REGISTRY_SUBKEY}\\disable_env_detector",
                "before": reg_vals.get("disable_env_detector"),
                "after": 1,
            }
        )

    env_before_ver = before["env_detect_json"].get("driver_version")
    if env_json_path.is_file() and target_wddm and env_before_ver != target_wddm:
        planned_changes.append(
            {
                "target": f"{env_json_path}::driver_version",
                "before": env_before_ver,
                "after": target_wddm,
            }
        )

    ini_before_ver = before["common_setting_ini"].get("nv_driver_branch_version")
    if ini_path.is_file() and target_branch and ini_before_ver != target_branch:
        planned_changes.append(
            {
                "target": f"{ini_path}::nv_driver_branch_version",
                "before": ini_before_ver,
                "after": target_branch,
            }
        )

    if not apply:
        return {
            "applied": False,
            "backups": {},
            "changes": planned_changes,
            "before": before,
            "after": before,
            "verified_healthy": before["healthy"],
        }

    backups: dict[str, str | None] = {}
    env_json_path.parent.mkdir(parents=True, exist_ok=True)

    # Non-clobbering registry backup
    if not reg_bak_path.exists():
        snapshot = {
            "captured_at": dt.datetime.now(dt.UTC).isoformat(),
            "hive": "HKEY_CURRENT_USER",
            "subkey": REGISTRY_SUBKEY,
            "values": reg_vals,
            "types": before["registry"].get("types", {}),
        }
        reg_bak_path.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    backups["registry_backup"] = str(reg_bak_path)
    backups["env_detect_backup"] = _create_non_clobber_file_backup(env_json_path)
    backups["common_setting_backup"] = _create_non_clobber_file_backup(ini_path)
    backups["buried_point_log_cfg_backup"] = _create_non_clobber_file_backup(
        buried_cfg_path
    )

    # 1. Authoritative foreground VEDetector bypass in Config/buriedPointLogCfg
    if not before["buried_point_log_cfg"]["disabled_effective"]:
        _update_ini_general_key(buried_cfg_path, "disable_env_detector", "true")

    # 2. Registry reset (need_recheck=0)
    _write_registry_dword(REGISTRY_SUBKEY, "need_recheck", 0)
    _write_registry_dword(REGISTRY_SUBKEY, "disable_env_detector", 1)

    # 2. EnvDetect.json driver sync
    if env_json_path.is_file() and target_wddm:
        try:
            payload = json.loads(env_json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict):
            updated = _sync_env_detect_driver(payload, target_wddm)
            if updated > 0:
                env_json_path.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

    # 3. commonSetting.ini branch version sync
    if ini_path.is_file() and target_branch and ini_before_ver != target_branch:
        _update_ini_nv_branch(ini_path, target_branch)

    after = check_env_detect_state(resolved)
    return {
        "applied": True,
        "backups": backups,
        "changes": planned_changes,
        "before": before,
        "after": after,
        "verified_healthy": after["healthy"],
    }


__all__ = [
    "INSPECTED_REGISTRY_VALUES",
    "REGISTRY_SUBKEY",
    "TARGET_PROCESSES",
    "check_env_detect_state",
    "repair_env_detect_state",
]
