"""Shared offline loader, retriever, and anti-copy method hint builder for golden prompt cases."""
from __future__ import annotations

import copy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .pricing import DEFAULT_PROFILES_DIR

_REQUIRED_STR_FIELDS = ("id", "title", "genre", "task_type", "mode", "tier_hint", "director_method", "original_intent", "why_it_works")
_REQUIRED_LIST_FIELDS = ("keywords", "must_preserve", "asset_roles", "director_additions", "when_not_to_use")
_REQUIRED_REQUEST_FIELDS = ("model", "mode", "prompt")
_REQUIRED_STARTER_STR_FIELDS = (
    "badge_zh",
    "badge_en",
    "title_zh",
    "title_en",
    "summary_zh",
    "summary_en",
    "why_short_zh",
    "why_short_en",
    "sample_story_zh",
    "sample_story_en",
    "cover_image",
    "recommended_style",
    "recommended_ratio",
)
_ALLOWED_STARTER_RATIOS = frozenset({"9:16", "16:9", "21:9", "1:1", "3:4", "4:3"})
_ALLOWED_COVER_EXTS = (".webp", ".png", ".jpg")


def _resolve_profiles_dir(profiles_dir: Path | None = None) -> str:
    return str(Path(profiles_dir if profiles_dir is not None else DEFAULT_PROFILES_DIR).resolve())


def _validate_case(case: Any, idx: int, path: Path) -> dict[str, Any]:
    if not isinstance(case, dict):
        raise RuntimeError(f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: expected mapping")
    for field in _REQUIRED_STR_FIELDS:
        val = case.get(field)
        if not isinstance(val, str) or not val.strip():
            raise RuntimeError(f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: missing '{field}'")
    for field in _REQUIRED_LIST_FIELDS:
        val = case.get(field)
        if not isinstance(val, list) or not val:
            raise RuntimeError(f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: '{field}' must be non-empty list")
    req = case.get("final_device_request")
    if not isinstance(req, dict):
        raise RuntimeError(
            f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: missing 'final_device_request' mapping"
        )
    for field in _REQUIRED_REQUEST_FIELDS:
        val = req.get(field)
        if not isinstance(val, str) or not val.strip():
            raise RuntimeError(
                f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: missing 'final_device_request.{field}'"
            )
    if "starter" in case and case["starter"] is not None:
        starter = case["starter"]
        if not isinstance(starter, dict):
            raise RuntimeError(
                f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: 'starter' must be mapping"
            )
        for field in _REQUIRED_STARTER_STR_FIELDS:
            val = starter.get(field)
            if not isinstance(val, str) or not val.strip():
                raise RuntimeError(
                    f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: missing 'starter.{field}'"
                )
        cover = starter["cover_image"].strip()
        if not cover.startswith("/cases/") or not cover.lower().endswith(_ALLOWED_COVER_EXTS) or ".." in cover:
            raise RuntimeError(
                f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: invalid 'starter.cover_image' ({cover})"
            )
        ratio = starter["recommended_ratio"].strip()
        if ratio not in _ALLOWED_STARTER_RATIOS:
            raise RuntimeError(
                f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: invalid 'starter.recommended_ratio' ({ratio})"
            )
        shots = starter.get("recommended_shots")
        if isinstance(shots, bool) or not isinstance(shots, int) or not (1 <= shots <= 16):
            raise RuntimeError(
                f"Invalid golden_prompt_cases.yaml entry #{idx} at {path}: 'starter.recommended_shots' must be int 1..16"
            )
    return case


@lru_cache(maxsize=4)
def _load_golden_prompt_cases_cached(profiles_dir_key: str) -> dict[str, Any]:
    path = Path(profiles_dir_key) / "golden_prompt_cases.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list) or not data.get("cases"):
        raise RuntimeError(f"Invalid golden_prompt_cases.yaml at {path}")
    seen_ids: set[str] = set()
    for idx, entry in enumerate(data["cases"]):
        validated = _validate_case(entry, idx, path)
        cid = validated["id"].strip()
        if cid in seen_ids:
            raise RuntimeError(f"Duplicate case id '{cid}' in {path}")
        seen_ids.add(cid)
    data.setdefault("version", "1.0.0")
    data.setdefault(
        "fallback_guidance",
        "No matching golden case was found. Proceed normally from first principles while preserving the user's explicit intent, dialogue, shot count, and asset roles.",
    )
    return data


def load_golden_prompt_cases(profiles_dir: Path | None = None) -> dict[str, Any]:
    """Load versioned shared Web + CLI golden prompt breakdown cases (profiles/golden_prompt_cases.yaml)."""
    return copy.deepcopy(_load_golden_prompt_cases_cached(_resolve_profiles_dir(profiles_dir)))


def clear_prompt_cases_cache() -> None:
    _load_golden_prompt_cases_cached.cache_clear()


def _list_available_templates(all_cases: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    templates: list[str] = []
    for c in all_cases:
        tpl = str(c.get("template_file") or "").strip()
        if tpl and tpl not in seen:
            seen.add(tpl)
            templates.append(tpl)
    return templates


def query_golden_prompt_cases(
    query: str = "",
    genre: str | None = None,
    mode: str | None = None,
    task_type: str | None = None,
    case_id: str | None = None,
    limit: int = 2,
    profiles_dir: Path | None = None,
    *,
    starter_only: bool = False,
    corpus: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Offline $0 retrieval of 1..5 golden prompt breakdown cases (default 2 to avoid context stuffing)."""
    data = corpus if corpus is not None else load_golden_prompt_cases(profiles_dir)
    all_cases: list[dict[str, Any]] = list(data.get("cases") or [])
    templates = _list_available_templates(all_cases)
    fallback = str(data.get("fallback_guidance") or "").strip()

    filtered = all_cases
    if starter_only:
        filtered = [c for c in filtered if isinstance(c.get("starter"), dict)]
    if (case_id or "").strip():
        target_id = str(case_id).strip().lower()
        filtered = [c for c in filtered if str(c.get("id") or "").strip().lower() == target_id]
    if (genre or "").strip():
        g = str(genre).strip().lower()
        filtered = [c for c in filtered if str(c.get("genre") or "").strip().lower() == g]
    if (mode or "").strip():
        m = str(mode).strip().lower()
        filtered = [c for c in filtered if str(c.get("mode") or "").strip().lower() == m]
    if (task_type or "").strip():
        t = str(task_type).strip().lower()
        filtered = [c for c in filtered if str(c.get("task_type") or "").strip().lower() == t]

    cap = max(1, min(5, int(limit or 2)))
    q = (query or "").strip().lower()

    if not q:
        matched = filtered[:cap]
        return {
            "version": str(data.get("version") or "1.0.0"),
            "total_cases": len(all_cases),
            "matched_count": len(filtered),
            "cases": copy.deepcopy(matched),
            "available_templates": templates,
            "fallback_guidance": fallback if not filtered else "",
        }

    tokens = [tok for tok in q.replace("，", " ").replace(",", " ").replace("、", " ").split() if tok]
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, c in enumerate(filtered):
        cid = str(c.get("id") or "").lower()
        title = str(c.get("title") or "").lower()
        c_genre = str(c.get("genre") or "").lower()
        c_mode = str(c.get("mode") or "").lower()
        c_task = str(c.get("task_type") or "").lower()
        kws = [str(k).lower() for k in (c.get("keywords") or [])]
        intent = str(c.get("original_intent") or "").lower()
        why = str(c.get("why_it_works") or "").lower()
        blob = " ".join([cid, title, c_genre, c_mode, c_task, " ".join(kws), intent, why])

        score = 0
        if q == cid or q in title or any(q == k for k in kws):
            score += 12
        if q in blob:
            score += 6
        for tok in tokens:
            if tok == cid or tok == c_genre or tok == c_mode or tok == c_task:
                score += 6
            elif any(tok in k or k in tok for k in kws):
                score += 4
            elif tok in title:
                score += 3
            elif tok in intent or tok in why:
                score += 2
        if score > 0:
            scored.append((score, -idx, c))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    matched = [item[2] for item in scored[:cap]]
    return {
        "version": str(data.get("version") or "1.0.0"),
        "total_cases": len(all_cases),
        "matched_count": len(scored),
        "cases": copy.deepcopy(matched),
        "available_templates": templates,
        "fallback_guidance": fallback if not scored else "",
    }


def build_director_method_reference_block(
    raw_story: str,
    *,
    shot_count: int,
    has_user_refs: bool = False,
    style_preset: str = "",
    limit: int = 2,
    profiles_dir: Path | None = None,
) -> str:
    """
    Build a concise, anti-copy structural method reference block for WebUI DS Flash planning.

    Explicitly omits example character names, plot text, and literal example prompts so the planner
    borrows ONLY camera pacing, asset-role discipline, and device-tier heuristics.
    Returns '' when no structural hint matches cleanly.
    """
    data = load_golden_prompt_cases(profiles_dir)
    all_cases: list[dict[str, Any]] = list(data.get("cases") or [])
    if not all_cases:
        return ""

    by_id = {str(c.get("id") or ""): c for c in all_cases}
    story_low = (raw_story or "").lower()
    style_low = (style_preset or "").lower()

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _pick(cid: str) -> None:
        if len(selected) >= max(1, min(2, int(limit or 2))):
            return
        case = by_id.get(cid)
        if case and cid not in seen:
            seen.add(cid)
            selected.append(case)

    # Prefer structural archetype by shot count & reference presence
    if shot_count == 1:
        _pick("single_shot_15s_climax")
    elif 2 <= shot_count <= 4:
        _pick("three_shot_mini_drama")

    if has_user_refs:
        if any(tok in story_low for tok in ("道具", "prop", "场景", "多图", "换装", "同时")):
            _pick("multi_ref_role_split")
        else:
            _pick("single_ref_r2v_camera_move")

    if "hk_cinema_noir" in style_low or any(tok in story_low for tok in ("港风", "霓虹", "noir")):
        _pick("hk_noir_dialogue_subtext")

    if not selected:
        # Lightweight keyword fallback only for clear video archetypes
        res = query_golden_prompt_cases(query=raw_story[:240], limit=limit, corpus=data)
        for c in res.get("cases") or []:
            if str(c.get("mode") or "") in ("r2v", "i2v"):
                cid = str(c.get("id") or "")
                if cid and cid not in seen:
                    seen.add(cid)
                    selected.append(c)
            if len(selected) >= max(1, min(2, int(limit or 2))):
                break

    if not selected:
        return ""

    lines = [
        "Reusable director method hints (METHOD ONLY — borrow pacing, framing, and asset-role structure only; "
        "preserve explicit user dialogue, shot counts, and technical instructions verbatim):"
    ]
    for c in selected:
        roles_summary = "; ".join(
            f"{str(r.get('slot') or '')}: {str(r.get('role') or '')}"
            for r in (c.get("asset_roles") or [])[:3]
            if isinstance(r, dict)
        )
        lines.append(
            f"- [{c.get('id')}] ({c.get('tier_hint')}) {' '.join(str(c.get('director_method') or '').split())} "
            f"| roles: {roles_summary}"
        )
    return "\n".join(lines)
