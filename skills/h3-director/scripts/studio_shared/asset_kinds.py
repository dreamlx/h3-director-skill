"""Shared asset kind, capability matrix, and image job constants (zero heavy dependencies)."""
from __future__ import annotations

ASSET_KIND_CHARACTER = "character"
ASSET_KIND_ENVIRONMENT = "environment"
ASSET_KIND_USER_REF = "user_ref"
ASSET_KIND_SHOT_KEYFRAME = "shot_keyframe"
ASSET_KIND_VOICE_REF = "voice_ref"
ASSET_KIND_BGM_AUDIO = "bgm_audio"
ASSET_KIND_REF_VIDEO = "ref_video"

ANCHOR_ASSET_KINDS = frozenset({ASSET_KIND_CHARACTER, ASSET_KIND_ENVIRONMENT})
PROTECTED_WORK_IMAGE_KINDS = frozenset(
    {ASSET_KIND_CHARACTER, ASSET_KIND_ENVIRONMENT, ASSET_KIND_SHOT_KEYFRAME}
)
USER_UPLOAD_CREATE_IMAGE_KINDS = frozenset(
    {ASSET_KIND_CHARACTER, ASSET_KIND_ENVIRONMENT, ASSET_KIND_USER_REF}
)
GENERAL_R2V_IMAGE_KINDS = frozenset(
    {ASSET_KIND_CHARACTER, ASSET_KIND_ENVIRONMENT, ASSET_KIND_USER_REF}
)
MEDIA_IMAGE_KINDS = frozenset(
    {
        ASSET_KIND_CHARACTER,
        ASSET_KIND_ENVIRONMENT,
        ASSET_KIND_USER_REF,
        ASSET_KIND_SHOT_KEYFRAME,
    }
)

# Kept equal to USER_UPLOAD_CREATE_IMAGE_KINDS in PR 0 so existing upload/bind endpoints
# cannot accidentally accept shot_keyframe before Worktree A wires slot ownership guards.
IMAGE_ASSET_KINDS = USER_UPLOAD_CREATE_IMAGE_KINDS

AUDIO_ASSET_KINDS = frozenset({ASSET_KIND_VOICE_REF, ASSET_KIND_BGM_AUDIO})
NON_IMAGE_ASSET_KINDS = frozenset({ASSET_KIND_VOICE_REF, ASSET_KIND_BGM_AUDIO, ASSET_KIND_REF_VIDEO})
REPLAN_PRESERVED_ASSET_KINDS = frozenset(
    {ASSET_KIND_USER_REF, ASSET_KIND_REF_VIDEO, ASSET_KIND_BGM_AUDIO}
)
ALL_ASSET_KINDS = MEDIA_IMAGE_KINDS | NON_IMAGE_ASSET_KINDS

VALID_SHOT_MODES = frozenset({"r2v", "i2v", "t2v"})
VALID_KEYFRAME_SLOTS = frozenset({"first_frame", "last_frame"})
VALID_IMAGE_OPERATIONS = frozenset({"generate", "edit", "keyframe_compose"})
VALID_IMAGE_JOB_OPERATIONS = frozenset(
    {"generate", "edit", "keyframe_compose", "inspect_vision"}
)
VALID_IMAGE_JOB_STATUSES = frozenset(
    {
        "queued",
        "submitting",
        "running",
        "downloading",
        "succeeded",
        "partial",
        "failed",
        "download_failed",
        "unknown_submit",
    }
)
INFLIGHT_IMAGE_JOB_STATUSES = frozenset({"queued", "submitting", "running", "downloading"})
VALID_ASSET_FORMATS = frozenset({"standard", "turnaround_4view"})
VALID_CASTING_PURPOSES = frozenset({"portrait", "full_body", "turnaround_4view"})
VALID_SELECTION_SOURCES = frozenset(
    {"auto_first_success", "user_selected", "agent_selected", "inherited"}
)
