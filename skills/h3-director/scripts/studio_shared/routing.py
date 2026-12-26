"""Deterministic, side-effect-free shot routing advice for v0.6.0 (FL2VA vs Ref2VA)."""
from __future__ import annotations

import re
from typing import Any, Literal

FirstFrameState = Literal["absent", "missing", "unknown_ratio", "matched", "drifted"]
RoutingMode = Literal["r2v", "i2v", "t2v"]
RoutingConfidence = Literal["strong", "suggested", "neutral"]

_CAMERA_MOTION_RE = re.compile(
    r"(?:"
    r"\b(?:push(?:es|ing)?[\s-]?in|pull(?:s|ing)?[\s-]?(?:back|out)|dolly(?:ing)?|"
    r"zoom(?:s|ing)?[\s-]?(?:in|out)|orbit(?:s|ing)?|arc(?:s|ing)?\s+around|"
    r"tracking\s+shot|pan(?:s|ning)?\s+(?:across|left|right|around)|"
    r"over[- ]the[- ]shoulder\s+reveal|crane\s+(?:up|down|shot)|steadicam\s+follow)\b"
    r"|推进|拉远|后退|环绕|横移|越肩|跟拍|摇镜|推镜头|拉镜头"
    r")",
    re.IGNORECASE,
)


def detect_significant_camera_motion(text: str) -> bool:
    """Detect obvious camera movement where FL2VA first-frame locking risks ghosting (S3.4)."""
    if not text:
        return False
    return bool(_CAMERA_MOTION_RE.search(text))


def compute_shot_routing_advice(
    *,
    current_mode: str,
    first_frame_state: FirstFrameState,
    character_ref_count: int,
    has_dialogue: bool,
    has_audio_ref: bool,
    has_ref_video: bool,
    first_frame_kind: str | None = None,
    has_last_frame: bool = False,
    has_camera_motion: bool = False,
    camera_text: str = "",
    action_text: str = "",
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

    # Priority 2: Matched-aspect first frame prefers i2v (FL2VA),
    # EXCEPT when obvious camera motion is detected (S3.4: 12/12 ghosting on i2v vs 0/12 on 1-ref r2v).
    if first_frame_state == "matched":
        combined_motion_text = f"{camera_text}\n{action_text}".strip()
        if has_camera_motion or detect_significant_camera_motion(combined_motion_text):
            return {
                "recommended_mode": "r2v",
                "confidence": "suggested",
                "reason_code": "camera_motion_prefers_r2v",
                "reason_zh": "检测到明显摄影机运动，首帧锁死 (i2v) 易出现重影或空间撕裂；实测建议改用单图参考 (r2v) 以获得干净运镜（开场构图自由度略高于首帧锁定）。",
                "has_conflict_with_current": mode != "r2v",
                "blocked_switch_reasons": [],
            }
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

    # Priority 3.5: L2VA (last_frame only without first_frame) keeps i2v intentionally.
    if mode == "i2v" and has_last_frame and first_frame_state == "absent":
        return {
            "recommended_mode": "i2v",
            "confidence": "suggested",
            "reason_code": "last_frame_only_l2va",
            "reason_zh": "已绑定尾帧 (L2VA)，将由尾帧反推开场并保持 i2v 模式。",
            "has_conflict_with_current": False,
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
