"""Single source of truth for MiniMax-H3 profile, pricing, and dialogue rate limits."""
from __future__ import annotations

import copy
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


def _resolve_profiles_dir(profiles_dir: Path | None = None) -> str:
    return str(Path(profiles_dir if profiles_dir is not None else DEFAULT_PROFILES_DIR).resolve())


@lru_cache(maxsize=4)
def _load_h3_profile_cached(profiles_dir_key: str) -> dict[str, Any]:
    path = Path(profiles_dir_key) / "minimax_h3.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("style_presets"):
        raise RuntimeError(f"Invalid minimax_h3.yaml profile at {path}")
    return data


def load_h3_profile(profiles_dir: Path | None = None) -> dict[str, Any]:
    return copy.deepcopy(_load_h3_profile_cached(_resolve_profiles_dir(profiles_dir)))


def get_dialogue_rate_limits(profiles_dir: Path | None = None) -> dict[str, float]:
    """Single source of truth for non-blocking dialogue pacing thresholds."""
    policy = load_h3_profile(profiles_dir).get("project_policy") or {}
    return {
        "soft_warn_zh_chars_per_sec": float(policy.get("soft_warn_zh_chars_per_sec", 3.0)),
        "max_zh_chars_per_sec": float(policy.get("max_zh_chars_per_sec", 3.4)),
        "soft_warn_en_words_per_sec": float(policy.get("soft_warn_en_words_per_sec", 2.5)),
        "max_en_words_per_sec": float(policy.get("max_en_words_per_sec", 2.8)),
    }


def get_offline_config(profiles_dir: Path | None = None) -> dict[str, Any]:
    """Build offline audit/pricing config directly from profiles/minimax_h3.yaml."""
    profile = load_h3_profile(profiles_dir)
    official = dict(profile.get("official_limits") or {})
    policy = dict(profile.get("project_policy") or {})
    pricing = policy.get("pricing_usd") or {}
    return {
        "official_limits": {
            "duration_sec": list(official.get("duration_sec") or [5, 15]),
            "reference_images_max": int(official.get("reference_images_max") or 9),
        },
        "dialogue_rate_limits": get_dialogue_rate_limits(profiles_dir),
        "project_policy": {
            "pricing_usd": pricing,
        },
    }


def lookup_video_pricing(
    config: dict[str, Any], model: str, resolution: str
) -> dict[str, float] | None:
    pricing = (config.get("project_policy") or {}).get("pricing_usd") or {}
    tier_cfg = (pricing.get(model) or {}).get(resolution)
    if not isinstance(tier_cfg, dict):
        return None
    per_sec = tier_cfg.get("per_sec")
    per_img = tier_cfg.get("per_image")
    if (
        isinstance(per_sec, (int, float))
        and not isinstance(per_sec, bool)
        and isinstance(per_img, (int, float))
        and not isinstance(per_img, bool)
        and math.isfinite(float(per_sec))
        and math.isfinite(float(per_img))
        and float(per_sec) > 0
        and float(per_img) >= 0
    ):
        return {"per_sec": float(per_sec), "per_image": float(per_img)}
    return None


def estimate_shot_cost_usd(
    config: dict[str, Any], model: str, resolution: str, raw_duration: int, image_count: int
) -> float | None:
    """Return estimated cost using RAW duration; returns None if pricing is missing/unknown."""
    tier_cfg = lookup_video_pricing(config, model, resolution)
    if tier_cfg is None:
        return None
    return round(tier_cfg["per_sec"] * raw_duration + tier_cfg["per_image"] * image_count, 4)


def estimate_video_cost(
    model: str,
    resolution: str,
    duration: int,
    image_count: int,
    input_video_seconds: float = 0.0,
    profiles_dir: Path | None = None,
) -> float:
    pricing = (load_h3_profile(profiles_dir).get("project_policy") or {}).get("pricing_usd") or {}
    model_prices = pricing.get(model, {})
    tier = model_prices.get(resolution)
    if not tier:
        return 0.0
    total_sec = float(duration) + max(0.0, float(input_video_seconds))
    return round(tier["per_sec"] * total_sec + tier["per_image"] * image_count, 4)


def clear_pricing_cache() -> None:
    _load_h3_profile_cached.cache_clear()
