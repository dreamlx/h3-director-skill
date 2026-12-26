"""Bounded YAML/JSON blueprint loader and Gate 0 static auditor ($0)."""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

from studio_shared.asset_kinds import (
    ANCHOR_ASSET_KINDS,
    ASSET_KIND_CHARACTER,
    ASSET_KIND_USER_REF,
    IMAGE_ASSET_KINDS,
    VALID_SHOT_MODES,
)
from studio_shared.lexicon import (
    load_director_lexicon as _shared_load_director_lexicon,
    query_director_lexicon as _shared_query_director_lexicon,
)
from studio_shared.pricing import (
    estimate_shot_cost_usd,
    get_offline_config,
    lookup_video_pricing,
)
from studio_shared.shot_limits import MAX_INCLUDED_SHOTS, MAX_TOTAL_SHOTS
from studio_shared.storyboard_audit import (
    _SOLO_INTENT_RE,
    audit_project_storyboard as _shared_audit_project_storyboard,
    estimate_speech_seconds,
    extract_shot_size,
)

MAX_BLUEPRINT_BYTES = 262_144  # 256 KB
MAX_YAML_DEPTH = 16
MAX_YAML_NODES = 5000
MIN_TRIM_SEGMENT_SEC = 0.1

TIER_MAP: dict[str, tuple[str, str]] = {
    "draft": ("MiniMax-H3-Turbo4", "480P"),
    "turbo8": ("MiniMax-H3-Turbo8", "768P"),
    "final": ("MiniMax-H3", "768P"),
    "2k": ("MiniMax-H3", "2K"),
}

_OFFLINE_CONFIG: dict[str, Any] = get_offline_config()

_ALLOWED_SCALAR_TAGS = frozenset(
    {
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:str",
    }
)
_BOOL_TRUE = frozenset({"true", "True", "TRUE", "yes", "Yes", "YES", "on", "On", "ON"})
_BOOL_FALSE = frozenset({"false", "False", "FALSE", "no", "No", "NO", "off", "Off", "OFF"})
_NULL_VALUES = frozenset({"", "~", "null", "Null", "NULL"})

_HIGH_RISK_MOTION_RE = re.compile(
    r"(过招|连打|三十回合|乱斗|激战|急速对决|快速出拳|rapid\s+sword\s+duel|choreographed\s+fight|"
    r"multi[- ]round\s+exchange|frenzied\s+brawl)",
    re.IGNORECASE,
)
_TRANSPARENT_BG_RE = re.compile(r"transparent\s+background", re.IGNORECASE)


def load_local_lexicon() -> dict[str, Any]:
    """Load profiles/director_lexicon.yaml offline via studio_shared ($0, zero server dependency)."""
    return _shared_load_director_lexicon()


def query_local_lexicon(
    query: str = "",
    *,
    category: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Query the shared director visual motif lexicon offline via studio_shared ($0)."""
    return _shared_query_director_lexicon(query=query, category=category, limit=limit)


def run_director_static_audit(plan: dict[str, Any]) -> dict[str, Any]:
    """Offline $0 director-level audit delegated directly to studio_shared.storyboard_audit."""
    res = _shared_audit_project_storyboard(plan)
    return {
        **res,
        "issue_count": len(res["issues"]),
    }


class BlueprintError(ValueError):
    """Raised when a blueprint file fails bounded parsing or format validation."""


def _reject_non_finite(val: str) -> Any:
    raise BlueprintError(f"Non-finite numeric constant is not allowed: {val}")


def _check_depth_and_nodes(obj: Any, *, max_depth: int = MAX_YAML_DEPTH, max_nodes: int = MAX_YAML_NODES) -> None:
    nodes = 0
    stack: list[tuple[Any, int]] = [(obj, 1)]
    while stack:
        cur, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes:
            raise BlueprintError(f"Blueprint exceeds maximum node limit ({max_nodes}).")
        if depth > max_depth:
            raise BlueprintError(f"Blueprint exceeds maximum nesting depth ({max_depth}).")
        if isinstance(cur, dict):
            for k, v in cur.items():
                if not isinstance(k, str):
                    raise BlueprintError("Mapping keys must be strings.")
                stack.append((v, depth + 1))
        elif isinstance(cur, list):
            for item in cur:
                stack.append((item, depth + 1))


def _json_no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise BlueprintError(f"Duplicate JSON key: {k}")
        out[k] = v
    return out


def _decode_yaml_scalar(event: yaml.ScalarEvent) -> Any:
    if event.anchor is not None:
        raise BlueprintError("YAML anchors are forbidden in blueprints.")
    val = event.value
    tag = event.tag
    if tag is not None and tag != "!":
        if tag not in _ALLOWED_SCALAR_TAGS:
            raise BlueprintError(f"Disallowed YAML scalar tag: {tag}")
        if tag == "tag:yaml.org,2002:null":
            return None
        if tag == "tag:yaml.org,2002:bool":
            if val in _BOOL_TRUE:
                return True
            if val in _BOOL_FALSE:
                return False
            raise BlueprintError(f"Invalid YAML bool value at line {event.start_mark.line + 1}.")
        if tag == "tag:yaml.org,2002:int":
            return int(val.replace("_", ""), 0)
        if tag == "tag:yaml.org,2002:float":
            f = float(val.replace("_", ""))
            if not math.isfinite(f):
                raise BlueprintError("Non-finite float value is not allowed in YAML.")
            return f
        return val

    # Quoted scalars are always strings (safe for "A & B * 2", "true", "5", etc.)
    if event.style in ("'", '"', "|", ">"):
        return val

    # Plain unquoted scalar inference (strict JSON subset)
    if val in _NULL_VALUES:
        return None
    if val in _BOOL_TRUE:
        return True
    if val in _BOOL_FALSE:
        return False
    if val == "<<":
        raise BlueprintError("YAML merge key '<<' is forbidden in blueprints.")
    if re.fullmatch(r"[+-]?(\.inf|\.Inf|\.INF|\.nan|\.NaN|\.NAN)", val):
        raise BlueprintError("Non-finite float value is not allowed in YAML.")
    if re.fullmatch(r"[+-]?[0-9]+", val):
        return int(val, 10)
    if re.fullmatch(r"[+-]?([0-9]+\.[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?", val) or re.fullmatch(
        r"[+-]?[0-9]+[eE][+-]?[0-9]+", val
    ):
        f = float(val)
        if not math.isfinite(f):
            raise BlueprintError("Non-finite float value is not allowed in YAML.")
        return f
    return val


def parse_bounded_yaml(text: str) -> Any:
    """
    Parse YAML from the token/event stream BEFORE building Python objects:
    - Forbids anchors, aliases, merge keys ('<<'), duplicate keys, non-standard tags
    - Enforces max nesting depth and max node count
    - Allows normal strings containing '&' or '*' (e.g., "A & B * 2")
    """
    node_count = 0
    # Each stack frame: ["seq", list] or ["map", dict, expecting_key(bool), pending_key]
    stack: list[list[Any]] = []
    root_done = False
    root_val: Any = None
    has_doc = False

    def _attach(val: Any) -> None:
        nonlocal root_done, root_val
        if not stack:
            if root_done:
                raise BlueprintError("Multiple YAML documents are not allowed.")
            root_val = val
            root_done = True
            return
        frame = stack[-1]
        if frame[0] == "seq":
            frame[1].append(val)
        else:
            if frame[2]:  # expecting key
                if not isinstance(val, str):
                    raise BlueprintError("YAML mapping keys must be strings.")
                if val in frame[1]:
                    raise BlueprintError(f"Duplicate YAML key: {val}")
                frame[3] = val
                frame[2] = False
            else:
                frame[1][frame[3]] = val
                frame[3] = None
                frame[2] = True

    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, (yaml.StreamStartEvent, yaml.StreamEndEvent)):
                continue
            if isinstance(event, yaml.DocumentStartEvent):
                if has_doc:
                    raise BlueprintError("Multiple YAML documents are not allowed.")
                has_doc = True
                continue
            if isinstance(event, yaml.DocumentEndEvent):
                continue
            if isinstance(event, yaml.AliasEvent):
                raise BlueprintError(
                    f"YAML aliases are forbidden (line {event.start_mark.line + 1})."
                )
            if isinstance(event, yaml.ScalarEvent):
                node_count += 1
                if node_count > MAX_YAML_NODES:
                    raise BlueprintError(f"YAML exceeds maximum node limit ({MAX_YAML_NODES}).")
                if event.tag == "tag:yaml.org,2002:merge":
                    raise BlueprintError(
                        f"YAML merge keys are forbidden (line {event.start_mark.line + 1})."
                    )
                if stack and stack[-1][0] == "map" and stack[-1][2] and event.value == "<<" and event.style is None:
                    raise BlueprintError(
                        f"YAML merge key '<<' is forbidden (line {event.start_mark.line + 1})."
                    )
                val = _decode_yaml_scalar(event)
                _attach(val)
            elif isinstance(event, yaml.SequenceStartEvent):
                if event.anchor is not None:
                    raise BlueprintError(
                        f"YAML anchors are forbidden (line {event.start_mark.line + 1})."
                    )
                if event.tag is not None and event.tag not in ("tag:yaml.org,2002:seq", "!"):
                    raise BlueprintError(f"Disallowed YAML sequence tag: {event.tag}")
                node_count += 1
                if node_count > MAX_YAML_NODES:
                    raise BlueprintError(f"YAML exceeds maximum node limit ({MAX_YAML_NODES}).")
                if len(stack) + 1 > MAX_YAML_DEPTH:
                    raise BlueprintError(f"YAML exceeds maximum nesting depth ({MAX_YAML_DEPTH}).")
                stack.append(["seq", []])
            elif isinstance(event, yaml.MappingStartEvent):
                if event.anchor is not None:
                    raise BlueprintError(
                        f"YAML anchors are forbidden (line {event.start_mark.line + 1})."
                    )
                if event.tag is not None and event.tag not in ("tag:yaml.org,2002:map", "!"):
                    raise BlueprintError(f"Disallowed YAML mapping tag: {event.tag}")
                node_count += 1
                if node_count > MAX_YAML_NODES:
                    raise BlueprintError(f"YAML exceeds maximum node limit ({MAX_YAML_NODES}).")
                if len(stack) + 1 > MAX_YAML_DEPTH:
                    raise BlueprintError(f"YAML exceeds maximum nesting depth ({MAX_YAML_DEPTH}).")
                stack.append(["map", {}, True, None])
            elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                if not stack:
                    raise BlueprintError("Unexpected YAML container end.")
                frame = stack.pop()
                if frame[0] == "map" and not frame[2]:
                    raise BlueprintError("Incomplete YAML mapping entry.")
                _attach(frame[1])
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        loc = f" (line {mark.line + 1}, col {mark.column + 1})" if mark else ""
        raise BlueprintError(f"YAML syntax error{loc}.") from exc

    if not root_done or not isinstance(root_val, dict):
        raise BlueprintError("Blueprint root must be a JSON/YAML object.")
    return root_val


def load_blueprint_file(path: Path) -> tuple[dict[str, Any], str]:
    """Load a local YAML or JSON blueprint with strict byte, depth, node, and key checks."""
    if not path.is_file():
        raise BlueprintError(f"Blueprint file not found: {path}")
    with path.open("rb") as f:
        raw = f.read(MAX_BLUEPRINT_BYTES + 1)
    if len(raw) > MAX_BLUEPRINT_BYTES:
        raise BlueprintError(f"Blueprint file exceeds {MAX_BLUEPRINT_BYTES // 1024} KB limit.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlueprintError("Blueprint file must be valid UTF-8.") from exc

    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(
                text,
                parse_constant=_reject_non_finite,
                object_pairs_hook=_json_no_dup_pairs,
            )
        except json.JSONDecodeError as exc:
            raise BlueprintError(f"JSON syntax error (line {exc.lineno}, col {exc.colno}).") from exc
        if not isinstance(data, dict):
            raise BlueprintError("Blueprint root must be a JSON object.")
        _check_depth_and_nodes(data)
        return data, "json"
    if suffix in (".yaml", ".yml"):
        return parse_bounded_yaml(text), "yaml"
    raise BlueprintError("Unsupported blueprint extension (use .yaml, .yml, or .json).")


def audit_blueprint(
    plan: dict[str, Any],
    *,
    server_config: dict[str, Any] | None = None,
    target_sec: float = 60.0,
    tolerance_sec: float = 4.0,
    tier: str = "draft",
    ratio: str | None = None,
    allow_user_ref: bool = False,
) -> dict[str, Any]:
    """
    $0 Gate 0 auditor separating hard structural errors from creative/operational warnings.
    Never performs moral/content censorship.
    """
    cfg = server_config if isinstance(server_config, dict) and server_config.get("project_policy") else _OFFLINE_CONFIG
    pricing_source = "server" if cfg is server_config else "offline_estimate"
    limits = cfg.get("official_limits") or _OFFLINE_CONFIG["official_limits"]
    dur_bounds = limits.get("duration_sec") or [4, 15]
    min_dur, max_dur = int(dur_bounds[0]), int(dur_bounds[1])
    max_refs = int(limits.get("reference_images_max") or 9)
    dialogue_limits = cfg.get("dialogue_rate_limits") or _OFFLINE_CONFIG["dialogue_rate_limits"]

    hard_errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(plan.get("project_title"), str) or not plan["project_title"].strip():
        hard_errors.append("Missing required project_title.")
    if not isinstance(plan.get("intent_spec"), dict):
        hard_errors.append(
            "Missing required intent_spec object. Example:\n"
            "intent_spec:\n"
            "  facts:\n"
            "    - '关键事实 1'\n"
            "  conflict: '核心冲突'\n"
            "  reveal_order:\n"
            "    - '揭示顺序 1'\n"
            "  ending_beat: '收束节拍'"
        )
    elif plan["intent_spec"].get("fact_bindings") is not None:
        fbs = plan["intent_spec"].get("fact_bindings")
        shots_list = plan.get("shots") if isinstance(plan.get("shots"), list) else []
        valid_shot_ids = {
            (s.get("shot_index") if isinstance(s.get("shot_index"), int) and not isinstance(s.get("shot_index"), bool) else s.get("shot_id"))
            if isinstance(s, dict)
            else None
            for s in shots_list
        }
        valid_shot_ids = {x for x in valid_shot_ids if isinstance(x, int) and not isinstance(x, bool) and x >= 1}
        max_shots_len = len(shots_list)
        if not isinstance(fbs, list):
            hard_errors.append("intent_spec.fact_bindings must be a list.")
        else:
            for b_i, fb in enumerate(fbs, start=1):
                if not isinstance(fb, dict):
                    hard_errors.append(f"intent_spec.fact_bindings[{b_i}] must be an object.")
                    continue
                if not isinstance(fb.get("fact"), str) or not fb["fact"].strip():
                    hard_errors.append(f"intent_spec.fact_bindings[{b_i}].fact must be a non-empty string.")
                sids = fb.get("shot_ids")
                if not isinstance(sids, list) or not sids:
                    hard_errors.append(f"intent_spec.fact_bindings[{b_i}].shot_ids must be a non-empty list.")
                else:
                    for sid in sids:
                        in_range = (
                            (sid in valid_shot_ids)
                            if valid_shot_ids
                            else (not max_shots_len or sid <= max_shots_len)
                        )
                        if isinstance(sid, bool) or not isinstance(sid, int) or sid < 1 or not in_range:
                            hard_errors.append(
                                f"intent_spec.fact_bindings[{b_i}].shot_ids contains out-of-range shot id {sid!r}."
                            )

    assets = plan.get("assets")
    if assets is None:
        assets = []
    if not isinstance(assets, list):
        hard_errors.append("assets must be a list.")
        assets = []
    if len(assets) > 30:
        hard_errors.append(f"assets count ({len(assets)}) exceeds limit 30.")

    asset_map: dict[str, dict[str, Any]] = {}
    asset_lower: set[str] = set()
    for i, a in enumerate(assets, start=1):
        if not isinstance(a, dict):
            hard_errors.append(f"assets[{i}] must be an object.")
            continue
        name = str(a.get("name") or "").strip()
        kind = a.get("kind")
        allowed_kinds = IMAGE_ASSET_KINDS if allow_user_ref else ANCHOR_ASSET_KINDS
        allowed_labels = ("character", "environment", "user_ref") if allow_user_ref else ("character", "environment")
        if kind not in allowed_kinds:
            hard_errors.append(
                f"assets[{i}].kind must be {' or '.join(repr(k) for k in allowed_labels)}."
            )
        if not name:
            hard_errors.append(f"assets[{i}].name is empty.")
            continue
        if name.lower() in asset_lower:
            hard_errors.append(f"Duplicate asset name (case-insensitive): {name}")
        else:
            asset_lower.add(name.lower())
            asset_map[name] = a
        prompt_en = str(a.get("prompt_en") or "").strip()
        if kind != ASSET_KIND_USER_REF and len(prompt_en) < 10:
            hard_errors.append(f"assets[{i}] ({name}) prompt_en must be at least 10 chars.")
        if _TRANSPARENT_BG_RE.search(prompt_en):
            warnings.append(f"Asset '{name}' requests 'transparent background' (causes artifacts in H3-Image/ZIT).")

    shots = plan.get("shots")
    if not isinstance(shots, list) or not shots:
        hard_errors.append("shots must be a non-empty list.")
        shots = []
    if len(shots) > MAX_TOTAL_SHOTS:
        hard_errors.append(f"Total shots ({len(shots)}) exceeds the {MAX_TOTAL_SHOTS}-slot limit.")

    raw_total_sec = 0.0
    cut_total_sec = 0.0
    included_count = 0
    music_count = 0
    prev_size: str | None = None
    prev_shot_num: int | None = None

    draft_model, draft_res = TIER_MAP["draft"]
    final_model, final_res = TIER_MAP["final"]
    sel_model, sel_res = TIER_MAP.get(tier, TIER_MAP["draft"])
    est_draft_usd = 0.0
    est_final_usd = 0.0
    est_selected_usd = 0.0
    pricing_unknown = False

    for idx, s in enumerate(shots, start=1):
        if not isinstance(s, dict):
            hard_errors.append(f"shots[{idx}] must be an object.")
            continue
        dur = s.get("duration")
        if isinstance(dur, bool) or not isinstance(dur, int) or dur < min_dur or dur > max_dur:
            hard_errors.append(f"Shot #{idx}: duration must be an integer in [{min_dur}, {max_dur}] (got {dur!r}).")
            dur_val = 5
        else:
            dur_val = dur

        mode = s.get("mode", "r2v")
        if mode not in VALID_SHOT_MODES:
            hard_errors.append(f"Shot #{idx}: invalid mode {mode!r}.")
            mode = "r2v"

        included = s.get("included", True)
        if not isinstance(included, bool):
            hard_errors.append(f"Shot #{idx}: included must be boolean.")
            included = True

        trim_start_raw = s.get("trim_start_sec", 0.0)
        trim_end_raw = s.get("trim_end_sec")
        eff_start = 0.0
        eff_end = float(dur_val)
        if isinstance(trim_start_raw, bool) or not isinstance(trim_start_raw, (int, float)) or not math.isfinite(float(trim_start_raw)) or float(trim_start_raw) < 0:
            hard_errors.append(f"Shot #{idx}: invalid trim_start_sec {trim_start_raw!r}.")
        else:
            eff_start = round(float(trim_start_raw), 3)
        if trim_end_raw is not None:
            if isinstance(trim_end_raw, bool) or not isinstance(trim_end_raw, (int, float)) or not math.isfinite(float(trim_end_raw)) or float(trim_end_raw) <= 0:
                hard_errors.append(f"Shot #{idx}: invalid trim_end_sec {trim_end_raw!r}.")
            else:
                eff_end = round(float(trim_end_raw), 3)
        if eff_start >= dur_val:
            hard_errors.append(f"Shot #{idx}: trim_start_sec ({eff_start}s) must be < duration ({dur_val}s).")
        if eff_end > dur_val + 0.05:
            hard_errors.append(f"Shot #{idx}: trim_end_sec ({eff_end}s) exceeds duration ({dur_val}s).")
        if eff_end <= eff_start:
            hard_errors.append(f"Shot #{idx}: trim_end_sec ({eff_end}s) must be > trim_start_sec ({eff_start}s).")
        elif round((min(eff_end, dur_val) - eff_start) * 1000) < round(MIN_TRIM_SEGMENT_SEC * 1000):
            hard_errors.append(f"Shot #{idx}: trimmed duration must be >= {MIN_TRIM_SEGMENT_SEC:.2f}s.")
        cut_dur = max(0.0, round(min(eff_end, float(dur_val)) - eff_start, 3))

        refs = s.get("asset_names", [])
        if not isinstance(refs, list):
            hard_errors.append(f"Shot #{idx}: asset_names must be a list.")
            refs = []
        seen_refs: set[str] = set()
        for rn in refs:
            if not isinstance(rn, str) or rn not in asset_map:
                hard_errors.append(f"Shot #{idx}: unknown asset reference {rn!r}.")
            elif rn in seen_refs:
                hard_errors.append(f"Shot #{idx}: duplicate asset reference {rn!r}.")
            else:
                seen_refs.add(rn)
        if mode == "r2v" and len(refs) > max_refs:
            hard_errors.append(f"Shot #{idx}: r2v references ({len(refs)}) exceed limit {max_refs}.")
        if mode == "r2v" and len(refs) < 1 and included:
            warnings.append(f"Shot #{idx}: r2v has {len(refs)} reference(s); import works as draft but preflight requires >= 1.")

        for frame_key in ("first_frame_name", "last_frame_name"):
            fname = s.get(frame_key)
            if fname is not None and (not isinstance(fname, str) or fname not in asset_map):
                hard_errors.append(f"Shot #{idx}: unknown {frame_key} {fname!r}.")

        for field_key in ("title_zh", "story_beat_zh", "start_state_en", "action_en", "end_state_en"):
            val = str(s.get(field_key) or "").strip()
            if not val:
                hard_errors.append(f"Shot #{idx}: missing required field '{field_key}'.")

        if s.get("handoff_from_prev") is not None and not isinstance(s.get("handoff_from_prev"), str):
            hard_errors.append(f"Shot #{idx}: handoff_from_prev must be a string.")

        visual_text = " ".join(
            str(s.get(k) or "") for k in ("camera_zh", "start_state_en", "action_en", "end_state_en")
        )
        if _HIGH_RISK_MOTION_RE.search(visual_text):
            warnings.append(f"Shot #{idx}: high-risk rapid combat motion detected; prefer stillness, aftermath, or cut-on-impact.")

        char_refs = [rn for rn in refs if rn in asset_map and asset_map[rn].get("kind") == ASSET_KIND_CHARACTER]
        if mode == "r2v" and len(char_refs) > 1 and _SOLO_INTENT_RE.search(visual_text):
            warnings.append(
                f"Shot #{idx}: solo intent phrasing with {len(char_refs)} character refs bound in r2v; consider removing extra character ref or using i2v."
            )

        if "dialogue" in s:
            warnings.append(
                f"Shot #{idx}: unexpected field 'dialogue' — did you mean 'dialogue_text'? (ignored by server)"
            )
        if "speaker" in s:
            warnings.append(
                f"Shot #{idx}: unexpected field 'speaker' — did you mean 'dialogue_speaker'? (ignored by server)"
            )

        dialogue = str(s.get("dialogue_text") or "").strip()
        if dialogue:
            soft_s, hard_s = estimate_speech_seconds(dialogue, dialogue_limits)
            if hard_s > dur_val:
                warnings.append(
                    f"Shot #{idx}: dialogue exceeds raw {dur_val}s high-risk pace (needs ~{hard_s:.1f}s)."
                )
            elif soft_s > dur_val:
                warnings.append(
                    f"Shot #{idx}: dialogue is slightly tight for raw {dur_val}s (comfortable ~{soft_s:.1f}s)."
                )
            if cut_dur < dur_val and hard_s > cut_dur:
                warnings.append(
                    f"Shot #{idx}: dialogue may be truncated by trim ({cut_dur:.2f}s retained vs ~{hard_s:.1f}s speech)."
                )

        if included:
            included_count += 1
            raw_total_sec += dur_val
            cut_total_sec += cut_dur
            music_val = str(s.get("music_en") or "").strip().lower()
            if music_val and music_val not in ("none", "n/a"):
                music_count += 1

            shot_size = extract_shot_size(s)
            if shot_size and prev_size and shot_size == prev_size:
                warnings.append(
                    f"Shots #{prev_shot_num} & #{idx}: adjacent shot-size repeat ({shot_size})."
                )
            if shot_size:
                prev_size = shot_size
                prev_shot_num = idx

            img_count = len(refs) if mode == "r2v" else (1 if mode == "i2v" else 0)
            c_d = estimate_shot_cost_usd(cfg, draft_model, draft_res, dur_val, img_count)
            c_f = estimate_shot_cost_usd(cfg, final_model, final_res, dur_val, img_count)
            c_s = estimate_shot_cost_usd(cfg, sel_model, sel_res, dur_val, img_count)
            if c_d is None or c_f is None or c_s is None:
                pricing_unknown = True
            else:
                est_draft_usd += c_d
                est_final_usd += c_f
                est_selected_usd += c_s

    if included_count > MAX_INCLUDED_SHOTS:
        hard_errors.append(
            f"Included shots ({included_count}) exceeds the limit of {MAX_INCLUDED_SHOTS}. "
            "Set included=false for experimental shots."
        )

    if included_count > 0:
        if target_sec > 0 and abs(cut_total_sec - target_sec) > tolerance_sec:
            warnings.append(
                f"Cut total {cut_total_sec:.2f}s is outside target {target_sec:.1f}s ± {tolerance_sec:.1f}s."
            )
        if music_count > 0:
            warnings.append(
                f"Per-shot music_en is set on {music_count}/{included_count} shot(s); recommend leaving music_en empty during H3 generation (pure diegetic audio) and mixing a single project-level BGM at export to avoid cross-cut music jumps."
            )

    if ratio == "21:9":
        warnings.append(
            "21:9 note: MiniMax-H3-Image uses exact 1344x576; ZIT/Chroma fall back to 1344x768 (widescreen crop in video)."
        )

    return {
        "ok": len(hard_errors) == 0,
        "hard_errors": hard_errors,
        "warnings": warnings,
        "director_audit": run_director_static_audit(plan),
        "summary": {
            "asset_count": len(assets),
            "shot_count": len(shots),
            "included_count": included_count,
            "raw_total_sec": round(raw_total_sec, 3),
            "cut_total_sec": round(cut_total_sec, 3),
            "music_shots": music_count,
            "pricing_source": pricing_source,
            "pricing_unknown": pricing_unknown,
            "estimated_draft_480p_usd": None if pricing_unknown else round(est_draft_usd, 4),
            "estimated_final_768p_usd": None if pricing_unknown else round(est_final_usd, 4),
            "estimated_selected_tier_usd": None if pricing_unknown else round(est_selected_usd, 4),
            "selected_tier": tier,
        },
    }
