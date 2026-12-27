"""Single source of truth for MiniMax-H3 profile, pricing, and dialogue rate limits."""
from __future__ import annotations

import copy
import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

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
            "duration_sec": list(official.get("duration_sec") or [4, 15]),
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


# --- v0.6.0 Image-First Pricing & Dual-Layer Keyframe Size Table ---

IMAGE_PRICING_VERSION_V1 = "img-pricing-2026.12.23.1"
IMAGE_PRICING_VERSION = "img-pricing-2026.12.27.1"
_H3_IMAGE_V2_PER_OUTPUT_USD = 0.02
_H3_IMAGE_V2_PER_INPUT_USD = 0.005

# Provider generation sizes satisfy MiniMax-H3-Image V1 >= 655,360 px floor.
# Final frame sizes strictly match video target ratios (3:4 and 4:3 require $0 center-crop).
PROVIDER_GENERATION_SIZES: dict[str, str] = {
    "9:16": "768x1344",
    "16:9": "1344x768",
    "1:1": "1024x1024",
    "21:9": "1344x576",
    "3:4": "896x1152",
    "4:3": "1152x896",
}

FINAL_FRAME_SIZES: dict[str, str] = {
    "9:16": "768x1344",
    "16:9": "1344x768",
    "1:1": "1024x1024",
    "21:9": "1344x576",
    "3:4": "864x1152",
    "4:3": "1152x864",
}


def resolve_keyframe_sizes(ratio: str) -> dict[str, Any]:
    """Return provider generation size, final keyframe size, and crop flag; raise ValueError on unknown ratio."""
    key = str(ratio or "").strip()
    if key not in PROVIDER_GENERATION_SIZES or key not in FINAL_FRAME_SIZES:
        raise ValueError(f"unsupported_ratio: {ratio!r}")
    gen_size = PROVIDER_GENERATION_SIZES[key]
    final_size = FINAL_FRAME_SIZES[key]
    return {
        "ratio": key,
        "provider_generation_size": gen_size,
        "final_frame_size": final_size,
        "needs_center_crop": gen_size != final_size,
    }


def estimate_image_operation_cost(
    operation: str,
    *,
    n: int = 1,
    ref_image_count: int = 0,
    vision_engine: str = "default",
    image_api_mode: Literal["v1", "v2"] = "v1",
) -> dict[str, Any]:
    """Estimate an image operation using its selected API route or historic v1 defaults."""
    op = str(operation or "").strip()
    qty = max(1, int(n))
    refs = max(0, int(ref_image_count))

    if op == "inspect_vision":
        if vision_engine == "fast":
            return {
                "estimated_cost_usd": 0.004,
                "estimated_cost_min_usd": 0.0028,
                "estimated_cost_max_usd": 0.0053,
                "estimate_status": "estimated",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        return {
            "estimated_cost_usd": 0.0,
            "estimated_cost_min_usd": 0.0,
            "estimated_cost_max_usd": 0.0,
            "estimate_status": "measured",
            "pricing_version": IMAGE_PRICING_VERSION_V1,
        }

    if image_api_mode == "v2" and op in ("generate", "edit", "keyframe_compose"):
        input_count = 0 if op == "generate" else refs
        cost = round(_H3_IMAGE_V2_PER_OUTPUT_USD * qty + _H3_IMAGE_V2_PER_INPUT_USD * input_count, 4)
        return {
            "estimated_cost_usd": cost,
            "estimated_cost_min_usd": cost,
            "estimated_cost_max_usd": cost,
            "estimate_status": "measured",
            "pricing_version": IMAGE_PRICING_VERSION,
        }

    if op == "generate":
        return {
            "estimated_cost_usd": round(0.096 * qty, 4),
            "estimated_cost_min_usd": round(0.090 * qty, 4),
            "estimated_cost_max_usd": round(0.100 * qty, 4),
            "estimate_status": "measured",
            "pricing_version": IMAGE_PRICING_VERSION_V1,
        }

    if op in ("edit", "keyframe_compose"):
        # Calibrated against v0.6.0 Gate B real gateway billing (2026-12-23, estimate >= actual):
        # 1r/n1=$0.212, 2r/n1=$0.348-$0.360, 2r/n2=$0.696, 4r/n1=$0.617.
        if qty == 1 and refs == 1:
            return {
                "estimated_cost_usd": 0.215,
                "estimated_cost_min_usd": 0.21,
                "estimated_cost_max_usd": 0.215,
                "estimate_status": "measured",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if qty == 1 and refs == 2:
            return {
                "estimated_cost_usd": 0.36,
                "estimated_cost_min_usd": 0.346,
                "estimated_cost_max_usd": 0.365,
                "estimate_status": "measured",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if qty == 2 and refs == 2:
            return {
                "estimated_cost_usd": 0.7,
                "estimated_cost_min_usd": 0.695,
                "estimated_cost_max_usd": 0.72,
                "estimate_status": "measured",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if qty == 1 and refs == 4:
            return {
                "estimated_cost_usd": 0.62,
                "estimated_cost_min_usd": 0.615,
                "estimated_cost_max_usd": 0.63,
                "estimate_status": "measured",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if qty == 2 and refs == 1:
            return {
                "estimated_cost_usd": 0.43,
                "estimated_cost_min_usd": 0.42,
                "estimated_cost_max_usd": 0.44,
                "estimate_status": "estimated",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if refs == 3 and qty in (1, 2):
            return {
                "estimated_cost_usd": round(0.49 * qty, 4),
                "estimated_cost_min_usd": round(0.47 * qty, 4),
                "estimated_cost_max_usd": round(0.51 * qty, 4),
                "estimate_status": "estimated",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        if qty == 2 and refs == 4:
            return {
                "estimated_cost_usd": 1.24,
                "estimated_cost_min_usd": 1.23,
                "estimated_cost_max_usd": 1.26,
                "estimate_status": "estimated",
                "pricing_version": IMAGE_PRICING_VERSION_V1,
            }
        base_min = 0.62 if refs >= 5 else (0.215 if refs <= 1 else 0.36)
        return {
            "estimated_cost_usd": None,
            "estimated_cost_min_usd": round(base_min * qty, 4),
            "estimated_cost_max_usd": None,
            "estimate_status": "unverified",
            "pricing_version": IMAGE_PRICING_VERSION_V1,
        }

    raise ValueError(f"Unsupported image operation for pricing: {operation!r}")


def get_image_pricing_config(image_api_mode: Literal["v1", "v2"]) -> dict[str, Any]:
    """Expose server-authoritative image prices for client-side quotes before submission."""
    if image_api_mode == "v2":
        return {
            "image_api_mode": image_api_mode,
            "pricing_version": IMAGE_PRICING_VERSION,
            "per_output_image_usd": _H3_IMAGE_V2_PER_OUTPUT_USD,
            "per_input_image_usd": _H3_IMAGE_V2_PER_INPUT_USD,
        }
    return {
        "image_api_mode": "v1",
        "pricing_version": IMAGE_PRICING_VERSION_V1,
        "per_output_image_usd": None,
        "per_input_image_usd": None,
        "estimates": {
            "generate": {str(n): estimate_image_operation_cost("generate", n=n) for n in range(1, 11)},
            "edit": {
                f"{n}:{refs}": estimate_image_operation_cost("edit", n=n, ref_image_count=refs)
                for n in range(1, 11)
                for refs in range(1, 17)
            },
        },
    }
