"""Windows Jianying 6.0.0 Dual-Track Automation Engine (`win_engine`).

Dependency & packaging notes (Python 3.14):
- Repo-local virtual environment (`.venv`) installs PyPI `pyJianYingDraft>=0.3.1`,
  `uiautomation>=2.0.20`, `pymediainfo`, `imageio`, `psutil`, and `ruff`, with
  `comtypes>=1.4.10,<1.5` pinned because `comtypes==1.5.1` raises
  `ImportError: cannot import name 'gen' from 'comtypes'` on Python 3.14.
- PyPI `pyJianYingDraft==0.3.1` includes expanded metadata (`FilterType`,
  `TransitionType`, `MixModeType`), whereas the read-only global skill vendor
  copy (`~/.gemini/config/skills/jianying-editor/scripts/vendor`)
  targets Jianying 5.9+ `draft_info.json` templates. `bootstrap_paths()`
  injects `.venv/Lib/site-packages` automatically when invoked under system
  `python` and falls back to the read-only vendor directory if `pyJianYingDraft`
  is not yet importable.
"""

from __future__ import annotations

import importlib.util
import os
import re
import site
import sys
from pathlib import Path
from typing import Any

__version__ = "0.1.0"

_LOCAL_APP_DATA = Path(
    os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
)
DEFAULT_JIANYING_APPS: Path = _LOCAL_APP_DATA / "JianyingPro" / "Apps"
DEFAULT_USER_DATA: Path = _LOCAL_APP_DATA / "JianyingPro" / "User Data"
DEFAULT_DRAFT_ROOT: Path = DEFAULT_USER_DATA / "Projects" / "com.lveditor.draft"
DEFAULT_VENDOR_DIR: Path = (
    Path.home()
    / ".gemini"
    / "config"
    / "skills"
    / "jianying-editor"
    / "scripts"
    / "vendor"
)


def find_repo_root(start: Path | None = None) -> Path:
    """Locate the repository root containing `.venv` or `.git`.

    Args:
        start: Optional starting path. Defaults to this package file.

    Returns:
        Resolved repository root `Path`.
    """
    origin = (start or Path(__file__)).resolve()
    for candidate in (origin, *origin.parents):
        if (candidate / ".venv").is_dir() or (candidate / ".git").exists():
            return candidate
    return Path(__file__).resolve().parents[2]


def _insert_before_external_site_packages(path_str: str) -> None:
    """Insert `path_str` ahead of system `site-packages` while keeping stdlib first."""
    norm_target = os.path.normcase(os.path.abspath(path_str))
    existing = {os.path.normcase(os.path.abspath(p)) for p in sys.path if p}
    if norm_target in existing:
        return
    insert_at = len(sys.path)
    for idx, entry in enumerate(sys.path):
        if not entry:
            continue
        low = entry.lower()
        if "site-packages" in low or "dist-packages" in low:
            insert_at = idx
            break
    sys.path.insert(insert_at, path_str)


def bootstrap_paths(repo_root: Path | None = None) -> dict[str, Any]:
    """Ensure `.venv` site-packages and read-only vendor fallback are on `sys.path`.

    Safe to call repeatedly and from system `python` without activating `.venv`.

    Args:
        repo_root: Optional explicit repository root path.

    Returns:
        Dictionary describing detected `repo_root`, `venv_site_packages`,
        `vendor_dir`, and `pyjianyingdraft_available`.
    """
    root = find_repo_root(repo_root)
    venv_site = root / ".venv" / "Lib" / "site-packages"
    if not venv_site.is_dir():
        # POSIX fallback layout if ever inspected off-Windows
        for candidate in (root / ".venv" / "lib").glob("python*/site-packages"):
            if candidate.is_dir():
                venv_site = candidate
                break

    if venv_site.is_dir():
        before = list(sys.path)
        site.addsitedir(str(venv_site))
        # Ensure venv_site itself sits ahead of external site-packages
        venv_str = str(venv_site)
        norm_venv = os.path.normcase(os.path.abspath(venv_str))
        sys.path[:] = [
            p for p in sys.path if os.path.normcase(os.path.abspath(p)) != norm_venv
        ]
        _insert_before_external_site_packages(venv_str)
        # Keep any .pth additions from addsitedir
        for added in sys.path[len(before) :]:
            if added and added not in sys.path:
                sys.path.append(added)

    if (
        importlib.util.find_spec("pyJianYingDraft") is None
        and DEFAULT_VENDOR_DIR.is_dir()
    ):
        vendor_str = str(DEFAULT_VENDOR_DIR)
        norm_vendor = os.path.normcase(os.path.abspath(vendor_str))
        existing = {os.path.normcase(os.path.abspath(p)) for p in sys.path if p}
        if norm_vendor not in existing:
            sys.path.append(vendor_str)

    spec = importlib.util.find_spec("pyJianYingDraft")
    return {
        "repo_root": str(root),
        "venv_site_packages": str(venv_site) if venv_site.is_dir() else None,
        "vendor_dir": str(DEFAULT_VENDOR_DIR) if DEFAULT_VENDOR_DIR.is_dir() else None,
        "pyjianyingdraft_available": spec is not None,
        "pyjianyingdraft_origin": spec.origin if spec else None,
    }


def _detect_version_dir(apps_dir: Path) -> Path | None:
    """Find the active versioned JianyingPro directory under `apps_dir`."""
    if not apps_dir.is_dir():
        return None
    version_re = re.compile(r"^(\d+(?:\.\d+)+)$")
    candidates: list[tuple[tuple[int, ...], Path]] = []
    for child in apps_dir.iterdir():
        if child.is_dir() and version_re.match(child.name):
            parts = tuple(int(x) for x in child.name.split("."))
            candidates.append((parts, child))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def resolve_jianying_paths(
    apps_dir: str | Path | None = None,
    user_data_dir: str | Path | None = None,
    draft_root: str | Path | None = None,
) -> dict[str, Path | str | None]:
    """Resolve standard JianyingPro 6.0.0 directories and config file paths.

    Respects optional explicit arguments and environment overrides
    (`JIANYING_APPS_DIR`, `JIANYING_USER_DATA`, `JIANYING_DRAFT_ROOT`).

    Args:
        apps_dir: Override for `JianyingPro/Apps`.
        user_data_dir: Override for `JianyingPro/User Data`.
        draft_root: Override for `com.lveditor.draft`.

    Returns:
        Dictionary of resolved `Path` objects and detected version string.
    """
    resolved_apps = Path(
        apps_dir or os.environ.get("JIANYING_APPS_DIR") or DEFAULT_JIANYING_APPS
    )
    resolved_user_data = Path(
        user_data_dir or os.environ.get("JIANYING_USER_DATA") or DEFAULT_USER_DATA
    )
    resolved_draft_root = Path(
        draft_root
        or os.environ.get("JIANYING_DRAFT_ROOT")
        or (resolved_user_data / "Projects" / "com.lveditor.draft")
    )
    version_dir = _detect_version_dir(resolved_apps)
    exe_launcher = resolved_apps / "JianyingPro.exe"
    exe_versioned = (version_dir / "JianyingPro.exe") if version_dir else None
    vedetector = (version_dir / "VEDetector.exe") if version_dir else None

    return {
        "apps_dir": resolved_apps,
        "version": version_dir.name if version_dir else None,
        "version_dir": version_dir,
        "jianying_exe": exe_versioned
        if (exe_versioned and exe_versioned.is_file())
        else exe_launcher,
        "jianying_launcher": exe_launcher,
        "vedetector_exe": vedetector,
        "user_data_dir": resolved_user_data,
        "draft_root": resolved_draft_root,
        "root_meta_info": resolved_draft_root / "root_meta_info.json",
        "mix_mode_json": resolved_user_data / "Resources" / "MixMode" / "MixMode.json",
        "lut_import_cfg": resolved_user_data
        / "Resources"
        / "Lut"
        / "LutImportCfg.json",
        "env_detect_json": resolved_user_data / "Config" / "EnvDetect.json",
        "env_detect_simulate_json": resolved_user_data
        / "Config"
        / "EnvDetectSimulate.json",
        "common_setting_ini": resolved_user_data / "Config" / "commonSetting.ini",
        "buried_point_log_cfg": resolved_user_data / "Config" / "buriedPointLogCfg",
        "log_dir": resolved_user_data / "Log",
        "vendor_dir": DEFAULT_VENDOR_DIR,
    }


bootstrap_paths()

__all__ = [
    "DEFAULT_DRAFT_ROOT",
    "DEFAULT_JIANYING_APPS",
    "DEFAULT_USER_DATA",
    "DEFAULT_VENDOR_DIR",
    "__version__",
    "bootstrap_paths",
    "find_repo_root",
    "resolve_jianying_paths",
]
