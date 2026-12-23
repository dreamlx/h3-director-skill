"""Pure-Python shared single source of truth for ai4all-studio backend and agent_kit.

Hard constraint: stdlib + pyyaml only (zero FastAPI / httpx / numpy / onnxruntime).
"""
from __future__ import annotations

from .asset_kinds import (
    ALL_ASSET_KINDS,
    ANCHOR_ASSET_KINDS,
    ASSET_KIND_BGM_AUDIO,
    ASSET_KIND_CHARACTER,
    ASSET_KIND_ENVIRONMENT,
    ASSET_KIND_REF_VIDEO,
    ASSET_KIND_USER_REF,
    ASSET_KIND_VOICE_REF,
    AUDIO_ASSET_KINDS,
    IMAGE_ASSET_KINDS,
    NON_IMAGE_ASSET_KINDS,
    REPLAN_PRESERVED_ASSET_KINDS,
    VALID_SHOT_MODES,
)
from .audio_post import (
    build_bgm_dip_volume_expr,
    build_srt_from_manifest,
    format_srt_timestamp_ms,
)
from .framing_catalog import (
    clear_framing_catalog_cache,
    load_framing_catalog,
    validate_framing_catalog_data,
)
from .lexicon import (
    clear_lexicon_cache,
    load_director_lexicon,
    query_director_lexicon,
)
from .pricing import (
    DEFAULT_PROFILES_DIR,
    clear_pricing_cache,
    estimate_shot_cost_usd,
    estimate_video_cost,
    get_dialogue_rate_limits,
    get_offline_config,
    load_h3_profile,
    lookup_video_pricing,
)
from .storyboard_audit import (
    AUDIT_VERSION,
    audit_project_storyboard,
    compute_shots_digest,
    estimate_speech_seconds,
    extract_shot_size,
    extract_story_quoted_dialogues,
)


def clear_all_caches() -> None:
    clear_pricing_cache()
    clear_lexicon_cache()
    clear_framing_catalog_cache()


__all__ = [
    "ALL_ASSET_KINDS",
    "ANCHOR_ASSET_KINDS",
    "ASSET_KIND_BGM_AUDIO",
    "ASSET_KIND_CHARACTER",
    "ASSET_KIND_ENVIRONMENT",
    "ASSET_KIND_REF_VIDEO",
    "ASSET_KIND_USER_REF",
    "ASSET_KIND_VOICE_REF",
    "AUDIO_ASSET_KINDS",
    "AUDIT_VERSION",
    "DEFAULT_PROFILES_DIR",
    "IMAGE_ASSET_KINDS",
    "NON_IMAGE_ASSET_KINDS",
    "REPLAN_PRESERVED_ASSET_KINDS",
    "VALID_SHOT_MODES",
    "audit_project_storyboard",
    "build_bgm_dip_volume_expr",
    "build_srt_from_manifest",
    "clear_all_caches",
    "clear_framing_catalog_cache",
    "clear_lexicon_cache",
    "clear_pricing_cache",
    "compute_shots_digest",
    "estimate_shot_cost_usd",
    "estimate_speech_seconds",
    "estimate_video_cost",
    "extract_shot_size",
    "extract_story_quoted_dialogues",
    "format_srt_timestamp_ms",
    "get_dialogue_rate_limits",
    "get_offline_config",
    "load_director_lexicon",
    "load_framing_catalog",
    "load_h3_profile",
    "lookup_video_pricing",
    "query_director_lexicon",
    "validate_framing_catalog_data",
]
