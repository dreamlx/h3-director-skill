"""Single source of truth for loading and validating camera_framing_catalog_v1.yaml."""
from __future__ import annotations

import copy
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .pricing import DEFAULT_PROFILES_DIR

_FRAMING_SVG_TYPES = frozenset({"rect", "ellipse", "line", "polyline", "polygon"})
_FRAMING_SVG_GEOMETRY: dict[str, frozenset[str]] = {
    "rect": frozenset({"x", "y", "width", "height"}),
    "ellipse": frozenset({"cx", "cy", "rx", "ry"}),
    "line": frozenset({"x1", "y1", "x2", "y2"}),
    "polyline": frozenset({"points"}),
    "polygon": frozenset({"points"}),
}
_FRAMING_SVG_STYLE_ATTRS = frozenset({"fill", "stroke", "stroke_width"})
_FRAMING_SVG_VERTICAL = frozenset({"y", "y1", "y2", "cy", "ry", "height"})
_FRAMING_SVG_COLOR_RE = re.compile(r"^(?:#[0-9a-fA-F]{6}|none)$")
_FRAMING_POINTS_PAIR_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?,[0-9]+(?:\.[0-9]+)?$")
_FRAMING_CONTROL_TAG_RE = re.compile(r"</?(?:subject|picture|audio|video)\s*\d+>", re.I)


def _resolve_profiles_dir(profiles_dir: Path | None = None) -> str:
    return str(Path(profiles_dir if profiles_dir is not None else DEFAULT_PROFILES_DIR).resolve())


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _validate_framing_svg_elements(
    card_id: str, elements: Any, width_max: int, height_max: int
) -> list[dict[str, Any]]:
    if not isinstance(elements, list) or not elements:
        raise RuntimeError(f"Framing card '{card_id}': svg_elements must be a non-empty list")
    cleaned: list[dict[str, Any]] = []
    for idx, el in enumerate(elements):
        if not isinstance(el, dict):
            raise RuntimeError(f"Framing card '{card_id}': svg_elements[{idx}] must be a mapping")
        etype = el.get("type")
        if etype not in _FRAMING_SVG_TYPES:
            raise RuntimeError(f"Framing card '{card_id}': unsupported SVG primitive {etype!r}")
        attrs = el.get("attrs")
        if not isinstance(attrs, dict):
            raise RuntimeError(f"Framing card '{card_id}': svg_elements[{idx}].attrs must be a mapping")
        req_geom = _FRAMING_SVG_GEOMETRY[etype]
        keys = set(attrs.keys())
        if not (req_geom <= keys <= (req_geom | _FRAMING_SVG_STYLE_ATTRS)):
            raise RuntimeError(f"Framing card '{card_id}': invalid attrs for {etype} at index {idx}")
        clean_attrs: dict[str, Any] = {}
        for k in req_geom - {"points"}:
            val = attrs[k]
            limit = height_max if k in _FRAMING_SVG_VERTICAL else width_max
            if not _is_finite_number(val) or not (0 <= float(val) <= limit):
                raise RuntimeError(f"Framing card '{card_id}': SVG attr {k}={val!r} outside viewBox")
            clean_attrs[k] = val
        if etype == "rect":
            if float(attrs["x"]) + float(attrs["width"]) > width_max or float(attrs["y"]) + float(attrs["height"]) > height_max:
                raise RuntimeError(f"Framing card '{card_id}': rect outside viewBox")
        elif etype == "ellipse":
            cx, cy, rx, ry = float(attrs["cx"]), float(attrs["cy"]), float(attrs["rx"]), float(attrs["ry"])
            if rx < 0 or ry < 0 or cx - rx < 0 or cx + rx > width_max or cy - ry < 0 or cy + ry > height_max:
                raise RuntimeError(f"Framing card '{card_id}': ellipse outside viewBox")
        elif etype in ("polyline", "polygon"):
            pts_raw = str(attrs["points"]).strip()
            pairs = pts_raw.split()
            if len(pairs) < 3 or not all(_FRAMING_POINTS_PAIR_RE.match(p) for p in pairs):
                raise RuntimeError(f"Framing card '{card_id}': {etype} requires >=3 valid numeric point pairs")
            for pair in pairs:
                xs, ys = pair.split(",", 1)
                xf, yf = float(xs), float(ys)
                if not (math.isfinite(xf) and math.isfinite(yf) and 0 <= xf <= width_max and 0 <= yf <= height_max):
                    raise RuntimeError(f"Framing card '{card_id}': {etype} point outside viewBox")
            clean_attrs["points"] = " ".join(pairs)
        for ck in keys & {"fill", "stroke"}:
            cval = str(attrs[ck])
            if not _FRAMING_SVG_COLOR_RE.match(cval):
                raise RuntimeError(f"Framing card '{card_id}': invalid color {cval!r}")
            clean_attrs[ck] = cval
        if "stroke_width" in keys:
            sw = attrs["stroke_width"]
            if not _is_finite_number(sw) or float(sw) <= 0:
                raise RuntimeError(f"Framing card '{card_id}': invalid stroke_width {sw!r}")
            clean_attrs["stroke_width"] = sw
        cleaned.append({"type": etype, "attrs": clean_attrs})
    return cleaned


def validate_framing_catalog_data(raw: Any) -> dict[str, Any]:
    """Validate and normalize camera_framing_catalog_v1.yaml (strictly A1 visual cards)."""
    if not isinstance(raw, dict):
        raise RuntimeError("Framing catalog root must be a mapping")
    if raw.get("schema") != "camera-framing-catalog/v1":
        raise RuntimeError(f"Unexpected framing catalog schema: {raw.get('schema')!r}")
    version = str(raw.get("catalog_version") or "").strip()
    language = str(raw.get("language") or "").strip()
    if not version or not language:
        raise RuntimeError("Framing catalog missing catalog_version or language")

    svg_contract = raw.get("svg_primitive_contract")
    if not isinstance(svg_contract, dict):
        raise RuntimeError("Framing catalog missing svg_primitive_contract")
    canvas = svg_contract.get("canvas")
    if not isinstance(canvas, dict) or canvas.get("width") != 320 or canvas.get("height") != 180 or canvas.get("viewBox") != "0 0 320 180":
        raise RuntimeError("Framing catalog canvas must be exactly 320x180 viewBox '0 0 320 180'")
    allowed_types = svg_contract.get("allowed_types")
    if not isinstance(allowed_types, list) or set(allowed_types) != _FRAMING_SVG_TYPES:
        raise RuntimeError("Framing catalog allowed_types drifted from SVG primitive whitelist")

    raw_cards = raw.get("catalog")
    if not isinstance(raw_cards, list) or len(raw_cards) != 16:
        raise RuntimeError(
            f"Framing catalog must contain exactly 16 cards, got {len(raw_cards) if isinstance(raw_cards, list) else type(raw_cards).__name__}"
        )

    seen_ids: set[str] = set()
    cards: list[dict[str, Any]] = []
    for item in raw_cards:
        if not isinstance(item, dict):
            raise RuntimeError("Framing catalog entry must be a mapping")
        cid = str(item.get("id") or "").strip()
        if not cid or cid in seen_ids:
            raise RuntimeError(f"Framing catalog missing or duplicate id: {cid!r}")
        seen_ids.add(cid)

        required_text = ("category_zh", "name_zh", "plain_name_zh", "emotional_use_zh", "shot_size_en", "angle_en")
        for field in required_text:
            if not str(item.get(field) or "").strip():
                raise RuntimeError(f"Framing card '{cid}': missing required field '{field}'")

        lens_mm = item.get("lens_mm")
        if type(lens_mm) is not int or lens_mm <= 0:
            raise RuntimeError(f"Framing card '{cid}': lens_mm must be a positive integer")

        raw_dir = str(item.get("camera_directive_en") or "").strip()
        if not raw_dir:
            raise RuntimeError(f"Framing card '{cid}': missing camera_directive_en")
        if "\n" in raw_dir or "\r" in raw_dir:
            raise RuntimeError(f"Framing card '{cid}': camera_directive_en must be a single line")
        if _FRAMING_CONTROL_TAG_RE.search(raw_dir):
            raise RuntimeError(f"Framing card '{cid}': camera_directive_en must not contain H3 control tags")
        if not raw_dir.startswith("Camera: "):
            raise RuntimeError(f"Framing card '{cid}': camera_directive_en must start with single 'Camera: ' prefix")
        if raw_dir.count("Camera:") != 1:
            raise RuntimeError(f"Framing card '{cid}': camera_directive_en must contain exactly one 'Camera:' prefix")

        svg_elements = _validate_framing_svg_elements(cid, item.get("svg_elements"), 320, 180)
        cards.append(
            {
                "id": cid,
                "category_zh": str(item["category_zh"]).strip(),
                "name_zh": str(item["name_zh"]).strip(),
                "plain_name_zh": str(item["plain_name_zh"]).strip(),
                "emotional_use_zh": str(item["emotional_use_zh"]).strip(),
                "lens_mm": lens_mm,
                "shot_size_en": str(item["shot_size_en"]).strip(),
                "angle_en": str(item["angle_en"]).strip(),
                "camera_directive_en": raw_dir,
                "svg_elements": svg_elements,
            }
        )

    return {
        "schema": "camera-framing-catalog/v1",
        "catalog_version": version,
        "language": language,
        "svg_primitive_contract": {
            "canvas": {"width": 320, "height": 180, "viewBox": "0 0 320 180"},
            "allowed_types": sorted(_FRAMING_SVG_TYPES),
        },
        "cards": cards,
    }


@lru_cache(maxsize=4)
def _load_framing_catalog_cached(profiles_dir_key: str) -> dict[str, Any]:
    path = Path(profiles_dir_key) / "camera_framing_catalog_v1.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return validate_framing_catalog_data(data)


def load_framing_catalog(profiles_dir: Path | None = None) -> dict[str, Any]:
    """Load and strictly validate repo-bundled profiles/camera_framing_catalog_v1.yaml."""
    return copy.deepcopy(_load_framing_catalog_cached(_resolve_profiles_dir(profiles_dir)))


def clear_framing_catalog_cache() -> None:
    _load_framing_catalog_cached.cache_clear()


_CAMERA_LINE_RE = re.compile(r"^\s*camera\s*:\s*.*$", re.I)
_CAMERA_PREFIX_RE = re.compile(r"^(?:camera\s*:\s*)+", re.I)
_MOTION_HINT_RE = re.compile(
    r"\b(pan|tilt|zoom|dolly|track|crane|whip|orbit|push[- ]in|pull[- ]out|handheld|shake)\b",
    re.I,
)


def _normalize_camera_directive(raw: str) -> str:
    single_line = re.sub(r"[\r\n]+", " ", str(raw or "")).strip()
    body = _CAMERA_PREFIX_RE.sub("", single_line).strip()
    return f"Camera: {body}"


def apply_framing_card_to_shot(
    shot_like: dict[str, Any],
    card: dict[str, Any],
) -> dict[str, Any]:
    """Pure, idempotent helper mirroring frontend/src/utils/framing.ts.

    - Manages only the first standalone `Camera: ...` line in `action_en`.
    - Preserves legacy `video_prompt_en` when structured 3-part fields are all empty.
    - Never touches `start_state_en`, `end_state_en`, `dialogue_speaker`, or `dialogue_text`.
    """
    next_camera_zh = f"{card['name_zh']} · {card['lens_mm']}mm"
    directive = _normalize_camera_directive(card["camera_directive_en"])

    cur_action = str(shot_like.get("action_en") or "")
    cur_start = str(shot_like.get("start_state_en") or "")
    cur_end = str(shot_like.get("end_state_en") or "")
    legacy_prompt = str(shot_like.get("video_prompt_en") or "").strip()

    is_legacy_empty_shot = (
        not cur_start.strip()
        and not cur_action.strip()
        and not cur_end.strip()
        and len(legacy_prompt) > 0
    )

    replaced_existing_camera_line = False
    preserved_legacy_body = False
    conflicting_motion_hint = False

    if is_legacy_empty_shot:
        next_action_en = f"{directive}\n{legacy_prompt}"
        preserved_legacy_body = True
        conflicting_motion_hint = bool(_MOTION_HINT_RE.search(legacy_prompt))
    else:
        lines = re.split(r"\r?\n", cur_action)
        cam_idx = next((idx for idx, line in enumerate(lines) if _CAMERA_LINE_RE.match(line)), -1)
        if cam_idx >= 0:
            replaced_existing_camera_line = True
            lines[cam_idx] = directive
            next_action_en = "\n".join(lines)
            other_text = "\n".join(line for idx, line in enumerate(lines) if idx != cam_idx)
            conflicting_motion_hint = bool(_MOTION_HINT_RE.search(other_text))
        elif cur_action.strip():
            next_action_en = f"{directive}\n{cur_action}"
            conflicting_motion_hint = bool(_MOTION_HINT_RE.search(cur_action))
        else:
            next_action_en = directive

    changed = (next_camera_zh != str(shot_like.get("camera_zh") or "")) or (
        next_action_en != cur_action
    )
    has_override = bool(str(shot_like.get("prompt_override_en") or "").strip())
    is_fixed_frame_i2v = (
        shot_like.get("mode") == "i2v"
        and bool(shot_like.get("first_frame_asset_id") or shot_like.get("last_frame_asset_id"))
    )

    return {
        "camera_zh": next_camera_zh,
        "action_en": next_action_en,
        "changed": changed,
        "has_override": has_override,
        "is_fixed_frame_i2v": is_fixed_frame_i2v,
        "preserved_legacy_body": preserved_legacy_body,
        "replaced_existing_camera_line": replaced_existing_camera_line,
        "conflicting_motion_hint": conflicting_motion_hint,
    }
