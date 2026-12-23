"""Deterministic, side-effect-free shot routing advice for v0.6.0 (FL2VA vs Ref2VA)."""
from __future__ import annotations

from typing import Any, Literal

FirstFrameState = Literal["absent", "missing", "unknown_ratio", "matched", "drifted"]
RoutingMode = Literal["r2v", "i2v", "t2v"]
RoutingConfidence = Literal["strong", "suggested", "neutral"]


def compute_shot_routing_advice(
    *,
    current_mode: str,
    first_frame_state: FirstFrameState,
    character_ref_count: int,
    has_dialogue: bool,
    has_audio_ref: bool,
    has_ref_video: bool,
    first_frame_kind: str | None = None,
) -> dict[str, Any]:
    """Return JSON-serializable routing advice without mutating shot state."""
    mode = str(current_mode or "r2v").strip().lower()
    if mode not in ("r2v", "i2v", "t2v"):
        mode = "r2v"

    blocked_switch_reasons: list[str] = []
    if has_audio_ref:
        blocked_switch_reasons.append("voice_ref_bound")
    if has_ref_video:
        blocked_switch_reasons.append("ref_video_bound")

    # Priority 1: Audio/video reference locks require r2v (Ref2VA).
    if has_audio_ref or has_ref_video:
        return {
            "recommended_mode": "r2v",
            "confidence": "strong",
            "reason_code": "voice_or_video_ref_requires_r2v",
            "reason_zh": "当前镜头已绑定声线参考或动作参考视频，仅多图参考 (r2v) 模式生效。",
            "has_conflict_with_current": mode != "r2v",
            "blocked_switch_reasons": blocked_switch_reasons,
        }

    # Priority 1.5: Unpopulated environment first_frame on a character/dialogue shot
    # causes FL2VA identity loss & flying-arc artifacts (proven by 2026-12-23 A/B/D/E ablation).
    if (
        first_frame_kind == "environment"
        and (character_ref_count >= 1 or has_dialogue)
        and first_frame_state in ("matched", "drifted")
    ):
        return {
            "recommended_mode": "r2v",
            "confidence": "strong",
            "reason_code": "empty_env_first_frame_prefers_r2v",
            "reason_zh": "当前首帧为无人空镜，但本镜包含角色或对白，直接走 i2v 易丢人物身份并引发伪影；建议改用多图参考 (r2v)，或先准备人物已在位的首帧再做 i2v。",
            "has_conflict_with_current": mode != "r2v",
            "blocked_switch_reasons": [],
        }

    # Priority 2: Matched-aspect first frame prefers i2v (FL2VA).
    if first_frame_state == "matched":
        return {
            "recommended_mode": "i2v",
            "confidence": "suggested",
            "reason_code": "matched_first_frame_prefers_i2v",
            "reason_zh": "已有匹配画幅的首帧剧照，建议使用首尾画面 (i2v) 锁定构图与道具。",
            "has_conflict_with_current": mode != "i2v",
            "blocked_switch_reasons": [],
        }

    # Priority 3: First frame exists but aspect ratio drifts > 3%.
    if first_frame_state == "drifted":
        return {
            "recommended_mode": "i2v",
            "confidence": "suggested",
            "reason_code": "first_frame_aspect_drifted",
            "reason_zh": "首帧比例与项目画幅偏差超过 3%，建议先执行 $0 裁切对齐或重绘同比例首帧后再用 i2v。",
            "has_conflict_with_current": mode != "i2v",
            "blocked_switch_reasons": [],
        }

    # Priority 4: Character refs without matched first frame prefer r2v.
    if character_ref_count >= 2 and has_dialogue:
        return {
            "recommended_mode": "r2v",
            "confidence": "suggested",
            "reason_code": "multi_character_dialogue_r2v",
            "reason_zh": "多人对白且尚未合成首帧剧照，建议用多图参考 (r2v) 锚定人物与场景；若出现道具/招牌漂移再按需合成首帧。",
            "has_conflict_with_current": mode != "r2v",
            "blocked_switch_reasons": [],
        }

    if character_ref_count >= 1 and first_frame_state in ("absent", "missing", "unknown_ratio"):
        return {
            "recommended_mode": "r2v",
            "confidence": "suggested",
            "reason_code": "keep_current" if mode == "r2v" else "multi_character_dialogue_r2v",
            "reason_zh": "当前已绑定角色参考图且无匹配首帧，建议保持多图参考 (r2v)。",
            "has_conflict_with_current": mode != "r2v",
            "blocked_switch_reasons": [],
        }

    # Priority 5: Neutral fallback.
    return {
        "recommended_mode": mode,
        "confidence": "neutral",
        "reason_code": "keep_current",
        "reason_zh": "当前模式与已绑定素材相容。",
        "has_conflict_with_current": False,
        "blocked_switch_reasons": [],
    }
