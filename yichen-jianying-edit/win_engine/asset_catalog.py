"""Asset discovery, normalization, caching, and fuzzy resolution for `win_engine`.

Collects and resolves four Jianying 6.0.0 asset classes:
1. `mix_mode`: 10 verified native blend modes from `MixMode.json` (with built-in
   verified fallback table) plus `normal`.
2. `lut`: External `.cube` 3D LUTs from `LutImportCfg.json` or explicit `.cube`
   file paths (verified on disk, never copied into draft directories).
3. `filter`: Built-in filters scanned from local plaintext `draft_info.json`
   files and integrated with `pyJianYingDraft.FilterType`.
4. `transition`: Transitions scanned from local plaintext `draft_info.json`
   files and integrated with `pyJianYingDraft.TransitionType`.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

from . import find_repo_root, resolve_jianying_paths

CATALOG_SCHEMA = "win-jianying-catalog/v1"

# Verified 10-entry MixMode table from MixMode.json + Jianying 6.0.0 live drafts
VERIFIED_MIX_MODES: list[dict[str, Any]] = [
    {
        "name_id": "over_lay",
        "cn_name": "叠加",
        "cn_tc_name": "疊加",
        "aliases": ["overlay", "over_lay", "叠加", "疊加"],
        "effect_id": "6758324989931295240",
        "resource_id": "871340",
        "ffmpeg_mode": "overlay",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "multiply_blend_mode",
        "cn_name": "正片叠底",
        "cn_tc_name": "正片疊底",
        "aliases": ["multiply", "multiply_blend_mode", "正片叠底", "正片疊底"],
        "effect_id": "6758325895519277582",
        "resource_id": "871333",
        "ffmpeg_mode": "multiply",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "color_filter",
        "cn_name": "滤色",
        "cn_tc_name": "濾色",
        "aliases": ["screen", "color_filter", "滤色", "濾色"],
        "effect_id": "6758325170760323597",
        "resource_id": "871339",
        "ffmpeg_mode": "screen",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "soft_light",
        "cn_name": "柔光",
        "cn_tc_name": "柔光",
        "aliases": ["soft_light", "softlight", "柔光"],
        "effect_id": "6758325439212556814",
        "resource_id": "871337",
        "ffmpeg_mode": "softlight",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "glare_pc",
        "cn_name": "强光",
        "cn_tc_name": "強光",
        "aliases": ["hard_light", "hardlight", "glare_pc", "强光", "強光"],
        "effect_id": "6758325264670790152",
        "resource_id": "871338",
        "ffmpeg_mode": "hardlight",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "dark_en",
        "cn_name": "变暗",
        "cn_tc_name": "變暗",
        "aliases": ["darken", "dark_en", "变暗", "變暗"],
        "effect_id": "6758324839670354445",
        "resource_id": "871342",
        "ffmpeg_mode": "darken",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "bright_en",
        "cn_name": "变亮",
        "cn_tc_name": "變亮",
        "aliases": ["lighten", "bright_en", "变亮", "變亮"],
        "effect_id": "6758324919789949453",
        "resource_id": "871341",
        "ffmpeg_mode": "lighten",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "color_dodge",
        "cn_name": "颜色减淡",
        "cn_tc_name": "顏色減淡",
        "aliases": ["color_dodge", "dodge", "颜色减淡", "顏色減淡"],
        "effect_id": "6758325800031752712",
        "resource_id": "871334",
        "ffmpeg_mode": "dodge",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "linear_deepening",
        "cn_name": "线性加深",
        "cn_tc_name": "線性加深",
        "aliases": ["linear_burn", "linear_deepening", "线性加深", "線性加深"],
        "effect_id": "6758325619253056013",
        "resource_id": "871336",
        "ffmpeg_mode": "linear_burn",
        "approximate_ffmpeg": False,
    },
    {
        "name_id": "darken_color",
        "cn_name": "深色",
        "cn_tc_name": "深色",
        "aliases": [
            "darker_color",
            "darken_color",
            "深色",
            "颜色加深",
            "顏色加深",
        ],
        "effect_id": "6758325724848853518",
        "resource_id": "871335",
        "ffmpeg_mode": "darken",
        "approximate_ffmpeg": True,
    },
]

NORMAL_MIX_MODE: dict[str, Any] = {
    "kind": "mix_mode",
    "name_id": "normal",
    "cn_name": "正常",
    "cn_tc_name": "正常",
    "aliases": ["normal", "none", "正常"],
    "effect_id": None,
    "resource_id": None,
    "ffmpeg_mode": "normal",
    "approximate_ffmpeg": False,
    "source": "builtin",
}

# Lightweight TC -> SC folding table for common editing/filter/transition terms
_TC_TO_SC = str.maketrans(
    "疊濾閃強變線顏減深畫轉場膠復藍綠紅暖柔雲風電開門鏡動縮旋霧濃淺"
    "夢幻舊暖陽櫻歲月軌跡實簡約對比輕微閃黑疊化漸隱",
    "叠滤闪强变线颜减深画转场胶复蓝绿红暖柔云风电开门镜动缩旋雾浓浅"
    "梦幻旧暖阳樱岁月轨迹实简约对比轻微闪黑叠化渐隐",
)


class AssetNotFoundError(ValueError):
    """Raised when an asset lookup fails, carrying fuzzy candidate suggestions."""

    def __init__(
        self,
        kind: str,
        query: str,
        suggestions: list[str] | None = None,
        detail: str | None = None,
    ) -> None:
        self.kind = kind
        self.query = query
        self.suggestions = suggestions or []
        hint = (
            f" Did you mean: {', '.join(self.suggestions)}?" if self.suggestions else ""
        )
        extra = f" ({detail})" if detail else ""
        super().__init__(f"{kind} asset not found for {query!r}{extra}.{hint}")


def default_catalog_cache_path() -> Path:
    """Return the default non-Git catalog cache path under `yichen-jianying-edit/work/`."""
    return find_repo_root() / "yichen-jianying-edit" / "work" / "catalog.json"


def _normalize_key(text: str) -> str:
    """Normalize asset names for case-, whitespace-, underscore-, and SC/TC-insensitive lookup."""
    folded = text.strip().translate(_TC_TO_SC).lower()
    return "".join(ch for ch in folded if ch not in {" ", "_", "-"})


def _read_json_if_valid(path: Path) -> Any | None:
    """Read UTF-8 JSON file, returning None for missing, unreadable, or encrypted files."""
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    stripped = raw.lstrip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _collect_mix_modes(mix_mode_json: Path | None) -> list[dict[str, Any]]:
    """Load `MixMode.json` and merge with verified 10-entry metadata."""
    disk_by_name_id: dict[str, dict[str, Any]] = {}
    source_tag = "builtin"
    if mix_mode_json is not None:
        payload = _read_json_if_valid(mix_mode_json)
        if isinstance(payload, dict) and isinstance(payload.get("resourceList"), list):
            source_tag = str(mix_mode_json)
            for item in payload["resourceList"]:
                if isinstance(item, dict) and item.get("nameId"):
                    disk_by_name_id[str(item["nameId"])] = item

    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for base in VERIFIED_MIX_MODES:
        entry = dict(base)
        entry["kind"] = "mix_mode"
        disk = disk_by_name_id.get(base["name_id"])
        if disk:
            # MixMode.json stores resourceId -> draft_info effect_id, effectId -> resource_id
            entry["effect_id"] = str(disk.get("resourceId") or entry["effect_id"])
            entry["resource_id"] = str(disk.get("effectId") or entry["resource_id"])
            entry["path_hash"] = disk.get("path")
            entry["source"] = source_tag
        else:
            entry["source"] = "builtin"
        entries.append(entry)
        seen_ids.add(base["name_id"])

    for name_id, disk in disk_by_name_id.items():
        if name_id in seen_ids:
            continue
        entries.append(
            {
                "kind": "mix_mode",
                "name_id": name_id,
                "cn_name": name_id,
                "cn_tc_name": name_id,
                "aliases": [name_id],
                "effect_id": str(disk.get("resourceId", "")),
                "resource_id": str(disk.get("effectId", "")),
                "ffmpeg_mode": "overlay",
                "approximate_ffmpeg": True,
                "path_hash": disk.get("path"),
                "source": source_tag,
            }
        )
    return entries


def _collect_luts(lut_cfg_path: Path | None) -> list[dict[str, Any]]:
    """Parse `LutImportCfg.json` into normalized `.cube` LUT entries."""
    if lut_cfg_path is None:
        return []
    payload = _read_json_if_valid(lut_cfg_path)
    if not isinstance(payload, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path") or item.get("originPath")
        if not raw_path:
            continue
        cube_path = Path(str(raw_path))
        if not cube_path.is_file() and item.get("originPath"):
            alt = Path(str(item["originPath"]))
            if alt.is_file():
                cube_path = alt
        norm_path = str(cube_path).replace("\\", "/")
        digest = hashlib.md5(norm_path.encode("utf-8")).hexdigest()
        title = str(item.get("title") or cube_path.name)
        entries.append(
            {
                "kind": "lut",
                "name": cube_path.name,
                "stem": cube_path.stem,
                "title": title,
                "path": norm_path,
                "origin_path": str(item.get("originPath") or "").replace("\\", "/"),
                "exists": cube_path.is_file(),
                "effect_id": digest,
                "resource_id": digest,
                "source": str(lut_cfg_path),
            }
        )
    return entries


def _scan_local_drafts(
    draft_root: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], int]:
    """Read-only scan of plaintext `draft_info.json` files for verified filters & transitions."""
    filters: dict[str, dict[str, Any]] = {}
    transitions: dict[str, dict[str, Any]] = {}
    scanned = 0
    if draft_root is None or not draft_root.is_dir():
        return filters, transitions, scanned

    for draft_dir in sorted(draft_root.iterdir()):
        if not draft_dir.is_dir():
            continue
        info_path = draft_dir / "draft_info.json"
        data = _read_json_if_valid(info_path)
        if not isinstance(data, dict):
            continue
        scanned += 1
        materials = data.get("materials")
        if not isinstance(materials, dict):
            continue

        for eff in materials.get("effects") or []:
            if not isinstance(eff, dict) or eff.get("type") != "filter":
                continue
            name = str(eff.get("name") or "").strip()
            path_val = str(eff.get("path") or "").strip()
            # Skip .cube LUT entries in filter scan; those belong to LUT catalog
            if (
                not name
                or path_val.lower().endswith(".cube")
                or name.lower().endswith(".cube")
            ):
                continue
            effect_id = str(eff.get("effect_id") or "")
            resource_id = str(eff.get("resource_id") or effect_id)
            if not effect_id:
                continue
            key = _normalize_key(name)
            if key not in filters:
                filters[key] = {
                    "kind": "filter",
                    "name": name,
                    "effect_id": effect_id,
                    "resource_id": resource_id,
                    "source_platform": eff.get("source_platform", 1),
                    "sub_type": eff.get("sub_type", "none"),
                    "verified_in_draft": True,
                    "source": f"local_draft:{draft_dir.name}",
                }

        for tr in materials.get("transitions") or []:
            if not isinstance(tr, dict):
                continue
            name = str(tr.get("name") or "").strip()
            effect_id = str(tr.get("effect_id") or "")
            resource_id = str(tr.get("resource_id") or "")
            if not name or not (effect_id or resource_id):
                continue
            key = _normalize_key(name)
            if key not in transitions:
                transitions[key] = {
                    "kind": "transition",
                    "name": name,
                    "effect_id": effect_id,
                    "resource_id": resource_id,
                    "default_duration_us": int(tr.get("duration") or 500_000),
                    "is_overlap": bool(tr.get("is_overlap", False)),
                    "verified_in_draft": True,
                    "source": f"local_draft:{draft_dir.name}",
                }

    return filters, transitions, scanned


def _merge_pyjianyingdraft_metadata(
    filters: dict[str, dict[str, Any]],
    transitions: dict[str, dict[str, Any]],
) -> None:
    """Enrich filter & transition maps with `pyJianYingDraft` built-in metadata enums."""
    try:
        from pyJianYingDraft import FilterType, TransitionType
    except ImportError:
        return

    for member in FilterType:
        meta = member.value
        key = _normalize_key(meta.name)
        existing = filters.get(key)
        if existing is None:
            filters[key] = {
                "kind": "filter",
                "name": meta.name,
                "enum_name": member.name,
                "effect_id": str(meta.effect_id),
                "resource_id": str(meta.resource_id),
                "md5": meta.md5,
                "is_vip": bool(meta.is_vip),
                "verified_in_draft": False,
                "source": "pyJianYingDraft",
            }
        else:
            existing.setdefault("enum_name", member.name)
            existing.setdefault("md5", meta.md5)
            existing.setdefault("is_vip", bool(meta.is_vip))

    for member in TransitionType:
        meta = member.value
        key = _normalize_key(meta.name)
        existing = transitions.get(key)
        default_us = round(float(meta.default_duration))
        # pyJianYingDraft TransitionMeta stores default_duration in microseconds (e.g. 500000)
        # or seconds depending on version; normalize >1000 as us, <=1000 as seconds.
        if default_us <= 1000 and float(meta.default_duration) > 0:
            default_us = round(float(meta.default_duration) * 1_000_000)
        if existing is None:
            transitions[key] = {
                "kind": "transition",
                "name": meta.name,
                "enum_name": member.name,
                "effect_id": str(meta.effect_id),
                "resource_id": str(meta.resource_id),
                "md5": meta.md5,
                "is_vip": bool(meta.is_vip),
                "default_duration_us": default_us,
                "is_overlap": bool(meta.is_overlap),
                "verified_in_draft": False,
                "source": "pyJianYingDraft",
            }
        else:
            existing.setdefault("enum_name", member.name)
            existing.setdefault("md5", meta.md5)
            existing.setdefault("is_vip", bool(meta.is_vip))


def sync_catalog(
    cache_path: str | Path | None = None,
    *,
    draft_root: str | Path | None = None,
    user_data_dir: str | Path | None = None,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Scan local Jianying resources and drafts to build and optionally cache the asset catalog.

    Args:
        cache_path: Output JSON cache path. Defaults to `yichen-jianying-edit/work/catalog.json`.
        draft_root: Optional override for `com.lveditor.draft`.
        user_data_dir: Optional override for `JianyingPro/User Data`.
        write_cache: Whether to persist the catalog to `cache_path`.

    Returns:
        Normalized catalog dictionary containing `mix_modes`, `luts`, `filters`,
        `transitions`, and `stats`.
    """
    paths = resolve_jianying_paths(user_data_dir=user_data_dir, draft_root=draft_root)
    mix_mode_path = paths["mix_mode_json"]
    lut_cfg_path = paths["lut_import_cfg"]
    resolved_draft_root = paths["draft_root"]

    mix_modes = _collect_mix_modes(
        mix_mode_path if isinstance(mix_mode_path, Path) else None
    )
    luts = _collect_luts(lut_cfg_path if isinstance(lut_cfg_path, Path) else None)
    filters_map, transitions_map, drafts_scanned = _scan_local_drafts(
        resolved_draft_root if isinstance(resolved_draft_root, Path) else None
    )
    _merge_pyjianyingdraft_metadata(filters_map, transitions_map)

    filters_list = sorted(filters_map.values(), key=lambda x: x["name"])
    transitions_list = sorted(transitions_map.values(), key=lambda x: x["name"])

    catalog: dict[str, Any] = {
        "schema": CATALOG_SCHEMA,
        "stats": {
            "mix_modes": len(mix_modes),
            "luts": len(luts),
            "filters": len(filters_list),
            "transitions": len(transitions_list),
            "drafts_scanned": drafts_scanned,
        },
        "mix_modes": mix_modes,
        "luts": luts,
        "filters": filters_list,
        "transitions": transitions_list,
    }

    if write_cache:
        target = Path(cache_path) if cache_path else default_catalog_cache_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(catalog, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return catalog


def load_catalog(
    cache_path: str | Path | None = None,
    *,
    auto_sync: bool = True,
    draft_root: str | Path | None = None,
    user_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load the asset catalog from cache or synthesize it live.

    Args:
        cache_path: Cache file path; defaults to `yichen-jianying-edit/work/catalog.json`.
        auto_sync: When True and cache is absent/invalid, run `sync_catalog()`.
        draft_root: Optional override forwarded to `sync_catalog()` on cache miss.
        user_data_dir: Optional override forwarded to `sync_catalog()` on cache miss.

    Returns:
        Catalog dictionary.
    """
    if draft_root is None and user_data_dir is None:
        target = Path(cache_path) if cache_path else default_catalog_cache_path()
        cached = _read_json_if_valid(target)
        if isinstance(cached, dict) and cached.get("schema") == CATALOG_SCHEMA:
            return cached
    if not auto_sync:
        raise FileNotFoundError(
            f"Catalog cache not found at {cache_path or default_catalog_cache_path()}"
        )
    return sync_catalog(
        cache_path=cache_path,
        draft_root=draft_root,
        user_data_dir=user_data_dir,
        write_cache=(draft_root is None and user_data_dir is None),
    )


def _candidate_labels(entry: dict[str, Any]) -> list[str]:
    """Return searchable string labels for any catalog entry."""
    labels: list[str] = []
    for key in (
        "name",
        "title",
        "stem",
        "name_id",
        "cn_name",
        "cn_tc_name",
        "enum_name",
        "ffmpeg_mode",
    ):
        val = entry.get(key)
        if isinstance(val, str) and val and val not in labels:
            labels.append(val)
    for alias in entry.get("aliases") or []:
        if isinstance(alias, str) and alias and alias not in labels:
            labels.append(alias)
    return labels


def _suggest_candidates(
    query: str,
    entries: list[dict[str, Any]],
    limit: int = 5,
) -> list[str]:
    """Build ranked fuzzy candidate names for error messages."""
    norm_q = _normalize_key(query)
    display_map: dict[str, str] = {}
    for entry in entries:
        primary = str(
            entry.get("name") or entry.get("cn_name") or entry.get("title") or ""
        )
        for label in _candidate_labels(entry):
            display_map.setdefault(_normalize_key(label), primary or label)

    scored: list[tuple[float, str]] = []
    seen_primary: set[str] = set()
    for norm_label, primary in display_map.items():
        if norm_q and (norm_q in norm_label or norm_label in norm_q):
            ratio = 0.92 if norm_label.startswith(norm_q) else 0.82
        else:
            ratio = difflib.SequenceMatcher(None, norm_q, norm_label).ratio()
        if ratio >= 0.4 and primary not in seen_primary:
            seen_primary.add(primary)
            scored.append((ratio, primary))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [name for _, name in scored[:limit]]


def search_asset(
    query: str,
    kind: str | None = None,
    *,
    limit: int = 10,
    catalog: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Search catalog assets by query across `mix_mode`, `lut`, `filter`, and `transition`.

    Args:
        query: Search term (empty string returns top entries of the requested kind).
        kind: Optional asset kind (`"mix_mode"`, `"lut"`, `"filter"`, `"transition"`).
        limit: Maximum number of results to return.
        catalog: Pre-loaded catalog dictionary; auto-loaded if omitted.

    Returns:
        List of matching catalog entries ordered by relevance.
    """
    valid_kinds = {None, "mix_mode", "lut", "filter", "transition"}
    if kind not in valid_kinds:
        raise ValueError(
            f"Unsupported asset kind {kind!r}; expected one of {sorted(k for k in valid_kinds if k)}"
        )

    cat = catalog or load_catalog()
    pool: list[dict[str, Any]] = []
    if kind in (None, "mix_mode"):
        pool.extend([NORMAL_MIX_MODE, *cat.get("mix_modes", [])])
    if kind in (None, "lut"):
        pool.extend(cat.get("luts", []))
    if kind in (None, "filter"):
        pool.extend(cat.get("filters", []))
    if kind in (None, "transition"):
        pool.extend(cat.get("transitions", []))

    if not query or not query.strip():
        return pool[:limit]

    norm_q = _normalize_key(query)
    raw_q = query.strip().lower()
    scored: list[tuple[float, dict[str, Any]]] = []

    for entry in pool:
        best = 0.0
        for label in _candidate_labels(entry):
            norm_l = _normalize_key(label)
            raw_l = label.lower()
            if raw_l == raw_q or norm_l == norm_q:
                best = max(best, 1.0)
            elif norm_q and norm_l.startswith(norm_q):
                best = max(best, 0.9)
            elif norm_q and norm_q in norm_l:
                best = max(best, 0.8)
            else:
                ratio = difflib.SequenceMatcher(None, norm_q, norm_l).ratio()
                if ratio >= 0.52:
                    best = max(best, ratio * 0.75)
        if best > 0.0:
            if entry.get("verified_in_draft"):
                best += 0.01
            scored.append((best, entry))

    scored.sort(
        key=lambda item: (
            -item[0],
            str(item[1].get("name") or item[1].get("cn_name") or ""),
        )
    )
    return [entry for _, entry in scored[:limit]]


def resolve_mix_mode(
    name: str,
    *,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a blend/mix mode name (CN, TC, `nameId`, or EN alias) to Jianying IDs.

    Args:
        name: MixMode identifier such as `"overlay"`, `"over_lay"`, `"叠加"`, `"疊加"`, `"normal"`.
        catalog: Optional pre-loaded catalog.

    Returns:
        Dictionary with `effect_id`, `resource_id`, `name_id`, `cn_name`, and `ffmpeg_mode`.

    Raises:
        AssetNotFoundError: If `name` does not match any supported MixMode.
    """
    if not isinstance(name, str) or not name.strip():
        raise AssetNotFoundError(
            "mix_mode", str(name), ["normal", "overlay", "multiply", "screen"]
        )

    norm_q = _normalize_key(name)
    if norm_q in {_normalize_key(a) for a in NORMAL_MIX_MODE["aliases"]}:
        return dict(NORMAL_MIX_MODE)

    cat = catalog or load_catalog()
    modes = cat.get("mix_modes", [])
    for entry in modes:
        if any(_normalize_key(label) == norm_q for label in _candidate_labels(entry)):
            return dict(entry)

    suggestions = _suggest_candidates(name, [NORMAL_MIX_MODE, *modes])
    raise AssetNotFoundError("mix_mode", name, suggestions)


def resolve_lut(
    query: str,
    *,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a `.cube` LUT by filename, partial query, or explicit `.cube` disk path.

    Never copies `.cube` files; verifies the target `.cube` exists on disk.

    Args:
        query: LUT filename, partial query, or explicit `.cube` path.
        catalog: Optional pre-loaded catalog.

    Returns:
        Dictionary with `name`, `path` (forward slashes), `effect_id`, and `resource_id`.

    Raises:
        AssetNotFoundError: If no matching `.cube` file is found or query is ambiguous.
    """
    if not isinstance(query, str) or not query.strip():
        raise AssetNotFoundError("lut", str(query))

    raw = query.strip()
    candidate_path = Path(raw).expanduser()
    if candidate_path.is_file() and candidate_path.suffix.lower() == ".cube":
        norm_path = str(candidate_path.resolve()).replace("\\", "/")
        digest = hashlib.md5(norm_path.encode("utf-8")).hexdigest()
        return {
            "kind": "lut",
            "name": candidate_path.name,
            "stem": candidate_path.stem,
            "title": candidate_path.name,
            "path": norm_path,
            "exists": True,
            "effect_id": digest,
            "resource_id": digest,
            "source": "explicit_path",
        }

    cat = catalog or load_catalog()
    luts = cat.get("luts", [])
    norm_q = _normalize_key(Path(raw).name if raw.lower().endswith(".cube") else raw)

    # 1. Exact match on title, filename, stem, or path
    for entry in luts:
        labels = [
            entry.get("name", ""),
            entry.get("stem", ""),
            entry.get("title", ""),
            Path(entry.get("title", "")).stem,
        ]
        if any(_normalize_key(lbl) == norm_q for lbl in labels if lbl):
            if not Path(entry["path"]).is_file():
                raise AssetNotFoundError(
                    "lut",
                    query,
                    detail=f"configured LUT file missing on disk: {entry['path']}",
                )
            return dict(entry)

    # 2. Unambiguous partial match
    partials = [
        entry
        for entry in luts
        if norm_q
        and (
            norm_q in _normalize_key(entry.get("name", ""))
            or norm_q in _normalize_key(entry.get("title", ""))
        )
    ]
    if len(partials) == 1:
        match = partials[0]
        if not Path(match["path"]).is_file():
            raise AssetNotFoundError(
                "lut",
                query,
                detail=f"configured LUT file missing on disk: {match['path']}",
            )
        return dict(match)

    if len(partials) > 1:
        raise AssetNotFoundError(
            "lut",
            query,
            [p["name"] for p in partials[:5]],
            detail="ambiguous partial LUT query",
        )

    suggestions = _suggest_candidates(raw, luts)
    raise AssetNotFoundError("lut", query, suggestions)


def _resolve_named_catalog_item(
    kind: str,
    name: str,
    entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve a filter or transition by exact SC/TC/normalized name, else raise with suggestions."""
    if not isinstance(name, str) or not name.strip():
        raise AssetNotFoundError(kind, str(name))

    norm_q = _normalize_key(name)
    exact_matches = [
        entry
        for entry in entries
        if any(_normalize_key(lbl) == norm_q for lbl in _candidate_labels(entry))
    ]
    if exact_matches:
        exact_matches.sort(
            key=lambda e: (not bool(e.get("verified_in_draft")), e.get("name", ""))
        )
        return dict(exact_matches[0])

    suggestions = _suggest_candidates(name, entries)
    raise AssetNotFoundError(kind, name, suggestions)


def resolve_filter(
    name: str,
    *,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a built-in Jianying filter by name (supports SC/TC equivalence).

    Args:
        name: Filter name (e.g. `"黑金"`, `"富士CC I"`).
        catalog: Optional pre-loaded catalog.

    Returns:
        Dictionary with `name`, `effect_id`, `resource_id`, and metadata.

    Raises:
        AssetNotFoundError: If no matching filter exists, including fuzzy suggestions.
    """
    cat = catalog or load_catalog()
    return _resolve_named_catalog_item("filter", name, cat.get("filters", []))


def resolve_transition(
    name: str,
    *,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a built-in Jianying transition by name (supports SC/TC equivalence).

    Args:
        name: Transition name (e.g. `"闪黑"`, `"閃黑"`, `"叠化"`, `"疊化"`).
        catalog: Optional pre-loaded catalog.

    Returns:
        Dictionary with `name`, `effect_id`, `resource_id`, `default_duration_us`, `is_overlap`.

    Raises:
        AssetNotFoundError: If no matching transition exists, including fuzzy suggestions.
    """
    cat = catalog or load_catalog()
    return _resolve_named_catalog_item("transition", name, cat.get("transitions", []))


__all__ = [
    "CATALOG_SCHEMA",
    "NORMAL_MIX_MODE",
    "VERIFIED_MIX_MODES",
    "AssetNotFoundError",
    "default_catalog_cache_path",
    "load_catalog",
    "resolve_filter",
    "resolve_lut",
    "resolve_mix_mode",
    "resolve_transition",
    "search_asset",
    "sync_catalog",
]
