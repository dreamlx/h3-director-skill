"""Pure-Python shared dialogue post-production logic for backend, agent_kit, and tests.

Hard constraint: stdlib only (zero FastAPI / httpx / numpy / onnxruntime / yaml).
Single source of truth for:
- Dialogue protection mode resolution (`off` | `extend_picture` | `lock_picture_lcut`)
- Stable clip instance identity (`clip_XX_<run_id>`)
- Source speech segment merging & intra-sentence pause merging (`<= 1500ms`)
- Lock-picture L-cut planning with absolute-timeline collision checks
- Dialogue post summary derivation for exports & reload persistence
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping, Sequence, TypedDict

DialogueProtectionMode = Literal["off", "extend_picture", "lock_picture_lcut"]
DialoguePostStatus = Literal[
    "not_applicable",
    "preserved",
    "repaired_lcut",
    "repaired_extend_picture",
    "unresolved",
]
DialoguePostReason = Literal[
    "source_tail_insufficient",
    "overlap_next_dialogue",
    "end_of_reel_boundary",
    "vad_unavailable",
    "no_speech_detected",
    "dialogue_trimmed_out",
    "multi_segment_ambiguous",
    "no_audio_stream",
    "tail_cut_risk_unprotected",
]

VALID_DIALOGUE_PROTECTION_MODES: frozenset[str] = frozenset(
    {"off", "extend_picture", "lock_picture_lcut"}
)

LOCK_PICTURE_FPS = 24
TAIL_SAFETY_MARGIN_SEC = 0.15
TAIL_BODY_MARGIN_SEC = 0.05
TAIL_PAD_SEC = 0.18
MAX_INTRA_SENTENCE_PAUSE_MS = 1500
MAX_INTRA_SENTENCE_PAUSE_SEC = MAX_INTRA_SENTENCE_PAUSE_MS / 1000.0
NEXT_DIALOGUE_GUARD_MS = 80
NEXT_DIALOGUE_GUARD_SEC = NEXT_DIALOGUE_GUARD_MS / 1000.0
LCUT_FADE_IN_SEC = 0.03
LCUT_FADE_OUT_SEC = 0.08
LCUT_SHORT_TAIL_THRESHOLD_SEC = 0.04


class SpeechSegmentSec(TypedDict):
    start_sec: float
    end_sec: float


class SpeechSegmentMs(TypedDict):
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class LCutSegment:
    clip_instance_id: str
    run_id: str
    clip_index: int
    src_start_sec: float
    src_end_sec: float
    timeline_start_ms: int
    fade_in_sec: float
    fade_out_sec: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_instance_id": self.clip_instance_id,
            "run_id": self.run_id,
            "clip_index": self.clip_index,
            "src_start_sec": round(self.src_start_sec, 3),
            "src_end_sec": round(self.src_end_sec, 3),
            "timeline_start_ms": int(self.timeline_start_ms),
            "fade_in_sec": round(self.fade_in_sec, 3),
            "fade_out_sec": round(self.fade_out_sec, 3),
        }


@dataclass(frozen=True)
class SentenceSpanResult:
    status: Literal["preserved", "needs_extension", "source_tail_insufficient", "dialogue_trimmed_out", "no_speech_detected"]
    merged_segments: list[SpeechSegmentSec]
    in_picture_segments: list[SpeechSegmentSec]
    sentence_segments: list[SpeechSegmentSec]
    anchor_index: int | None
    sentence_end_sec: float | None
    desired_raw_end_sec: float | None
    ambiguous_after: bool
    source_tail_insufficient: bool
    needs_extension: bool
    reason: str | None


@dataclass(frozen=True)
class ClipDialoguePostResult:
    clip_instance_id: str
    raw_speech_segments_sec: list[SpeechSegmentSec]
    rendered_speech_segments_ms: list[SpeechSegmentMs]
    rendered_speech_start_ms: int | None
    rendered_speech_end_ms: int | None
    dialogue_post_status: DialoguePostStatus
    dialogue_post_reason: str | None
    l_cut_applied: bool
    l_cut_source_end_sec: float | None

    def to_manifest_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "clip_instance_id": self.clip_instance_id,
            "raw_speech_segments_sec": list(self.raw_speech_segments_sec),
            "rendered_speech_segments_ms": list(self.rendered_speech_segments_ms),
            "dialogue_post_status": self.dialogue_post_status,
            "dialogue_post_reason": self.dialogue_post_reason,
            "l_cut_applied": bool(self.l_cut_applied),
            "l_cut_source_end_sec": (
                round(self.l_cut_source_end_sec, 3)
                if self.l_cut_source_end_sec is not None
                else None
            ),
        }
        if self.rendered_speech_start_ms is not None and self.rendered_speech_end_ms is not None:
            fields["rendered_speech_start_ms"] = int(self.rendered_speech_start_ms)
            fields["rendered_speech_end_ms"] = int(self.rendered_speech_end_ms)
        return fields


@dataclass(frozen=True)
class ReelDialoguePostPlan:
    effective_dialogue_protection_mode: DialogueProtectionMode
    clip_results: list[ClipDialoguePostResult]
    l_cut_segments: list[LCutSegment]
    dialogue_post_summary: dict[str, Any]


def resolve_dialogue_protection_mode(
    mode: str | None = None,
    legacy_auto_protect: bool | None = None,
) -> DialogueProtectionMode:
    """Resolve explicit mode with strict priority over legacy boolean flag."""
    if mode is not None:
        normalized = str(mode).strip()
        if normalized not in VALID_DIALOGUE_PROTECTION_MODES:
            raise ValueError(
                f"Invalid dialogue_protection_mode: {mode!r} "
                f"(expected one of {sorted(VALID_DIALOGUE_PROTECTION_MODES)})"
            )
        return normalized  # type: ignore[return-value]
    if legacy_auto_protect is True:
        return "extend_picture"
    return "off"


def make_clip_instance_id(order_idx_1based: int, run_id: str) -> str:
    """Create a deterministic, unique clip instance ID even when the same run_id repeats."""
    idx = int(order_idx_1based)
    if idx < 1:
        raise ValueError(f"order_idx_1based must be >= 1, got {order_idx_1based!r}")
    rid = str(run_id or "").strip()
    if not rid:
        raise ValueError("run_id must be non-empty")
    return f"clip_{idx:02d}_{rid}"


def compute_locked_clip_frames(
    eff_start_sec: float,
    eff_end_sec: float,
    fps: int = LOCK_PICTURE_FPS,
) -> int:
    """Compute exact frame count for a trimmed clip at locked fps (minimum 1 frame)."""
    dur = max(0.0, float(eff_end_sec) - float(eff_start_sec))
    return max(1, round(dur * int(fps)))


def compute_frame_aligned_timings(
    clips: Sequence[Mapping[str, Any]],
    fps: int = LOCK_PICTURE_FPS,
) -> list[dict[str, Any]]:
    """Compute cumulative 24fps frame-aligned clip timings matching ffmpeg concat PTS."""
    timings: list[dict[str, Any]] = []
    cum_frames = 0
    for clip in clips:
        raw_dur = max(0.0, float(clip.get("raw_dur") or clip.get("source_duration_sec") or 0.0))
        eff_start = max(0.0, float(clip.get("eff_start", clip.get("trim_start_sec") or 0.0)))
        raw_end_val = clip.get("eff_end", clip.get("trim_end_sec"))
        eff_end = raw_dur if raw_end_val is None else min(raw_dur, float(raw_end_val))
        frames = compute_locked_clip_frames(eff_start, eff_end, fps=fps)
        out_start_ms = round(cum_frames * 1000 / fps)
        cum_frames += frames
        out_end_ms = round(cum_frames * 1000 / fps)
        timings.append(
            {
                "source_duration_sec": round(raw_dur, 3),
                "effective_trim_start_sec": round(eff_start, 3),
                "effective_trim_end_sec": round(eff_end, 3),
                "frames": frames,
                "output_start_ms": out_start_ms,
                "output_end_ms": out_end_ms,
            }
        )
    return timings


def timeline_ms_for_source(src_sec: float, eff_start_sec: float, output_start_ms: int) -> int:
    """Map a source-clock timestamp (sec) to reel timeline (integer ms)."""
    return int(output_start_ms) + round((float(src_sec) - float(eff_start_sec)) * 1000)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def merge_source_segments(
    segments: Sequence[Mapping[str, Any]] | None,
) -> list[SpeechSegmentSec]:
    """Sort by start_sec, drop zero/negative durations, and merge overlapping/touching segments."""
    parsed: list[tuple[float, float]] = []
    for seg in segments or []:
        if not isinstance(seg, Mapping):
            continue
        s = _finite_float(seg.get("start_sec"))
        e = _finite_float(seg.get("end_sec"))
        if s is None or e is None:
            continue
        s = max(0.0, s)
        if e <= s:
            continue
        parsed.append((s, e))
    if not parsed:
        return []
    parsed.sort(key=lambda item: (item[0], item[1]))
    merged: list[list[float]] = []
    for s, e in parsed:
        if not merged:
            merged.append([s, e])
            continue
        prev_e = merged[-1][1]
        if s <= prev_e + 1e-9 or round(s * 1000) <= round(prev_e * 1000):
            if e > prev_e:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    return [{"start_sec": round(s, 3), "end_sec": round(e, 3)} for s, e in merged]


def _clamp_lcut_fades(tail_dur_sec: float) -> tuple[float, float]:
    """Clamp L-cut fade-in/out safely for short tails so syllables are never eaten."""
    dur = max(0.001, float(tail_dur_sec))
    if dur <= LCUT_SHORT_TAIL_THRESHOLD_SEC:
        fade_in = min(0.008, dur * 0.25)
        fade_out = min(0.02, dur * 0.5)
    else:
        fade_in = min(LCUT_FADE_IN_SEC, dur * 0.25)
        fade_out = min(LCUT_FADE_OUT_SEC, dur * 0.5)
    return round(fade_in, 3), round(fade_out, 3)


def compute_sentence_span(
    raw_segments: Sequence[Mapping[str, Any]] | None,
    eff_start: float,
    eff_end: float,
    raw_dur: float,
    max_pause_ms: int = MAX_INTRA_SENTENCE_PAUSE_MS,
) -> SentenceSpanResult:
    """Compute the active sentence span anchored on the last segment overlapping [eff_start, eff_end).

    Walks forward across intra-sentence pauses using integer milliseconds (`gap_ms <= max_pause_ms`),
    preserving every individual segment and internal pause. Stops and flags `ambiguous_after=True`
    when `gap_ms > max_pause_ms`.
    """
    merged = merge_source_segments(raw_segments)
    eff_s = max(0.0, float(eff_start))
    dur = max(0.0, float(raw_dur))
    eff_e = min(dur, float(eff_end)) if dur > 0 else float(eff_end)

    if not merged:
        return SentenceSpanResult(
            status="no_speech_detected",
            merged_segments=[],
            in_picture_segments=[],
            sentence_segments=[],
            anchor_index=None,
            sentence_end_sec=None,
            desired_raw_end_sec=None,
            ambiguous_after=False,
            source_tail_insufficient=False,
            needs_extension=False,
            reason="no_speech_detected",
        )

    # Strict positive overlap with [eff_start, eff_end) — never use eff_start + 0.05!
    overlapping_indices = [
        idx
        for idx, seg in enumerate(merged)
        if seg["end_sec"] > eff_s and seg["start_sec"] < eff_e
    ]
    if not overlapping_indices:
        return SentenceSpanResult(
            status="dialogue_trimmed_out",
            merged_segments=merged,
            in_picture_segments=[],
            sentence_segments=[],
            anchor_index=None,
            sentence_end_sec=None,
            desired_raw_end_sec=None,
            ambiguous_after=False,
            source_tail_insufficient=False,
            needs_extension=False,
            reason="dialogue_trimmed_out",
        )

    in_pic = [merged[i] for i in overlapping_indices]
    anchor_idx = overlapping_indices[-1]
    sentence_segs: list[SpeechSegmentSec] = [merged[anchor_idx]]
    cur = merged[anchor_idx]
    ambiguous_after = False

    for j in range(anchor_idx + 1, len(merged)):
        nxt = merged[j]
        gap_ms = round(nxt["start_sec"] * 1000) - round(cur["end_sec"] * 1000)
        if gap_ms <= max_pause_ms:
            sentence_segs.append(nxt)
            cur = nxt
        else:
            ambiguous_after = True
            break

    sentence_end_sec = cur["end_sec"]
    desired_raw_end = round(min(dur, sentence_end_sec + TAIL_PAD_SEC), 3)
    source_tail_insufficient = dur < sentence_end_sec + TAIL_BODY_MARGIN_SEC
    at_eof = eff_e >= dur - 0.02

    if source_tail_insufficient:
        needs_ext = desired_raw_end > eff_e + 1e-3
        return SentenceSpanResult(
            status="source_tail_insufficient",
            merged_segments=merged,
            in_picture_segments=in_pic,
            sentence_segments=sentence_segs,
            anchor_index=anchor_idx,
            sentence_end_sec=sentence_end_sec,
            desired_raw_end_sec=desired_raw_end,
            ambiguous_after=ambiguous_after,
            source_tail_insufficient=True,
            needs_extension=needs_ext,
            reason="source_tail_insufficient",
        )

    if eff_e >= sentence_end_sec + TAIL_SAFETY_MARGIN_SEC or at_eof:
        return SentenceSpanResult(
            status="preserved",
            merged_segments=merged,
            in_picture_segments=in_pic,
            sentence_segments=sentence_segs,
            anchor_index=anchor_idx,
            sentence_end_sec=sentence_end_sec,
            desired_raw_end_sec=desired_raw_end,
            ambiguous_after=ambiguous_after,
            source_tail_insufficient=False,
            needs_extension=False,
            reason="multi_segment_ambiguous" if ambiguous_after else None,
        )

    needs_ext = desired_raw_end > eff_e + 1e-3
    return SentenceSpanResult(
        status="needs_extension" if needs_ext else "preserved",
        merged_segments=merged,
        in_picture_segments=in_pic,
        sentence_segments=sentence_segs,
        anchor_index=anchor_idx,
        sentence_end_sec=sentence_end_sec,
        desired_raw_end_sec=desired_raw_end,
        ambiguous_after=ambiguous_after,
        source_tail_insufficient=False,
        needs_extension=needs_ext,
        reason="multi_segment_ambiguous" if ambiguous_after else None,
    )


def _project_segments_ms(
    segments: Sequence[SpeechSegmentSec],
    *,
    eff_start: float,
    window_end: float,
    output_start_ms: int,
    max_end_ms: int | None = None,
) -> list[SpeechSegmentMs]:
    out: list[SpeechSegmentMs] = []
    for seg in segments:
        lo = max(eff_start, seg["start_sec"])
        hi = min(window_end, seg["end_sec"])
        if hi <= lo:
            continue
        s_ms = max(output_start_ms, timeline_ms_for_source(lo, eff_start, output_start_ms))
        e_ms = timeline_ms_for_source(hi, eff_start, output_start_ms)
        if max_end_ms is not None:
            e_ms = min(e_ms, max_end_ms)
        if e_ms > s_ms:
            out.append({"start_ms": s_ms, "end_ms": e_ms})
    return out


def _collect_audible_segments_for_clip(
    span: SentenceSpanResult,
    *,
    eff_start: float,
    actual_raw_end: float,
    output_start_ms: int,
    max_end_ms: int | None = None,
) -> list[SpeechSegmentMs]:
    """Project all in-picture segments plus merged intra-sentence tail segments preserving pauses."""
    combined_by_key: dict[tuple[float, float], SpeechSegmentSec] = {}
    for seg in span.in_picture_segments:
        combined_by_key[(seg["start_sec"], seg["end_sec"])] = seg
    for seg in span.sentence_segments:
        combined_by_key[(seg["start_sec"], seg["end_sec"])] = seg
    ordered = [combined_by_key[k] for k in sorted(combined_by_key)]
    return _project_segments_ms(
        ordered,
        eff_start=eff_start,
        window_end=actual_raw_end,
        output_start_ms=output_start_ms,
        max_end_ms=max_end_ms,
    )


def plan_reel_dialogue_post(
    clips: Sequence[Mapping[str, Any]],
    mode: DialogueProtectionMode,
    *,
    max_pause_ms: int = MAX_INTRA_SENTENCE_PAUSE_MS,
) -> ReelDialoguePostPlan:
    """Plan dialogue protection across a reel of ordered clips.

    Required per-clip keys (flexible defaults for convenience):
    - `run_id`: str (or `clip_instance_id`)
    - `has_dialogue`: bool (or non-empty `dialogue_text`)
    - `has_audio`: bool (default True)
    - `detector`: str | None (`"silero_vad_onnx"` | `"rms_fallback"` | `"no_audio"` | None)
    - `raw_speech_segments_sec` (or `raw_segments` / `segments`): list of `{start_sec, end_sec}`
    - `raw_dur` (or `source_duration_sec`): float
    - `eff_start` (or `effective_trim_start_sec` / `trim_start_sec`): float
    - `eff_end` (or `effective_trim_end_sec` / `trim_end_sec`): float | None
    - `output_start_ms`: int
    - `output_end_ms`: int
    Optional for `extend_picture` legacy mode:
    - `auto_extended`: bool
    - `rms_risk`: bool
    """
    if mode not in VALID_DIALOGUE_PROTECTION_MODES:
        raise ValueError(f"Invalid mode: {mode!r}")

    normalized: list[dict[str, Any]] = []
    for idx, clip in enumerate(clips):
        run_id = str(clip.get("run_id") or f"unknown_{idx + 1}").strip()
        instance_id = str(
            clip.get("clip_instance_id") or make_clip_instance_id(idx + 1, run_id)
        ).strip()
        has_dialogue = (
            bool(clip["has_dialogue"])
            if "has_dialogue" in clip
            else bool(str(clip.get("dialogue_text") or "").strip())
        )
        has_audio = bool(clip.get("has_audio", True))
        detector = clip.get("detector") or clip.get("speech_detector")
        if not has_audio:
            detector = "no_audio"
        raw_dur = max(
            0.0,
            float(clip.get("raw_dur") or clip.get("source_duration_sec") or 0.0),
        )
        eff_start = max(
            0.0,
            float(
                clip.get(
                    "eff_start",
                    clip.get("effective_trim_start_sec", clip.get("trim_start_sec") or 0.0),
                )
            ),
        )
        raw_eff_end = clip.get(
            "eff_end",
            clip.get("effective_trim_end_sec", clip.get("trim_end_sec")),
        )
        eff_end = raw_dur if raw_eff_end is None else min(raw_dur, float(raw_eff_end))
        out_start_ms = int(clip.get("output_start_ms") or 0)
        out_end_ms = int(clip.get("output_end_ms") or out_start_ms)
        raw_segs_in = (
            clip.get("raw_speech_segments_sec")
            if "raw_speech_segments_sec" in clip
            else (
                clip.get("raw_segments")
                if "raw_segments" in clip
                else clip.get("segments")
            )
        )
        merged_segs = merge_source_segments(raw_segs_in)
        span: SentenceSpanResult | None = None
        if has_dialogue and has_audio and detector == "silero_vad_onnx":
            span = compute_sentence_span(
                merged_segs,
                eff_start,
                eff_end,
                raw_dur,
                max_pause_ms=max_pause_ms,
            )
        normalized.append(
            {
                "clip_index": int(clip.get("clip_index", idx)),
                "run_id": run_id,
                "clip_instance_id": instance_id,
                "has_dialogue": has_dialogue,
                "has_audio": has_audio,
                "detector": detector,
                "raw_dur": raw_dur,
                "eff_start": eff_start,
                "eff_end": eff_end,
                "output_start_ms": out_start_ms,
                "output_end_ms": out_end_ms,
                "merged_segs": merged_segs,
                "span": span,
                "auto_extended": bool(
                    clip.get("auto_extended") or clip.get("auto_protected_dialogue")
                ),
                "rms_risk": bool(clip.get("rms_risk") or clip.get("tail_cut_risk")),
            }
        )

    total_reel_ms = max((c["output_end_ms"] for c in normalized), default=0)

    # Precompute conservative subsequent dialogue obstacle start timestamps on the reel timeline.
    # Includes:
    # 1) Effective in-picture dialogue intervals from Silero-VAD clips
    # 2) Conservative unknown-dialogue clip boundaries (VAD unavailable with audio)
    obstacles: list[tuple[int, int]] = []  # (clip_pos, start_ms)
    for pos, c in enumerate(normalized):
        if not c["has_dialogue"] or not c["has_audio"]:
            continue
        if c["detector"] == "silero_vad_onnx":
            span = c["span"]
            if span is not None and span.in_picture_segments:
                proj = _project_segments_ms(
                    span.in_picture_segments,
                    eff_start=c["eff_start"],
                    window_end=c["eff_end"],
                    output_start_ms=c["output_start_ms"],
                    max_end_ms=c["output_end_ms"],
                )
                for seg_ms in proj:
                    obstacles.append((pos, seg_ms["start_ms"]))
        else:
            # Conservative unknown-dialogue clip boundary = clip output_start_ms
            obstacles.append((pos, c["output_start_ms"]))

    clip_results: list[ClipDialoguePostResult] = []
    l_cut_segments: list[LCutSegment] = []
    accepted_lcut_intervals: list[tuple[int, int]] = []

    for pos, c in enumerate(normalized):
        instance_id = c["clip_instance_id"]
        merged_segs = c["merged_segs"]
        out_start_ms = c["output_start_ms"]
        out_end_ms = c["output_end_ms"]
        eff_start = c["eff_start"]
        eff_end = c["eff_end"]
        raw_dur = c["raw_dur"]
        span = c["span"]

        if not c["has_dialogue"]:
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=[],
                    rendered_speech_start_ms=None,
                    rendered_speech_end_ms=None,
                    dialogue_post_status="not_applicable",
                    dialogue_post_reason=None,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        if not c["has_audio"]:
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=[],
                    rendered_speech_segments_ms=[],
                    rendered_speech_start_ms=None,
                    rendered_speech_end_ms=None,
                    dialogue_post_status="unresolved",
                    dialogue_post_reason="no_audio_stream",
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        if c["detector"] != "silero_vad_onnx":
            # Lock-picture NEVER auto-extends from RMS-only fallback.
            if mode == "extend_picture" and c["auto_extended"]:
                status: DialoguePostStatus = "repaired_extend_picture"
                reason: str | None = None
            elif mode == "off" and c["rms_risk"]:
                status = "unresolved"
                reason = "tail_cut_risk_unprotected"
            else:
                status = "unresolved"
                reason = "vad_unavailable"
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=[],
                    rendered_speech_start_ms=None,
                    rendered_speech_end_ms=None,
                    dialogue_post_status=status,
                    dialogue_post_reason=reason,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        assert span is not None
        if span.status == "no_speech_detected":
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=[],
                    rendered_speech_segments_ms=[],
                    rendered_speech_start_ms=None,
                    rendered_speech_end_ms=None,
                    dialogue_post_status="unresolved",
                    dialogue_post_reason="no_speech_detected",
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        if span.status == "dialogue_trimmed_out":
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=[],
                    rendered_speech_start_ms=None,
                    rendered_speech_end_ms=None,
                    dialogue_post_status="unresolved",
                    dialogue_post_reason="dialogue_trimmed_out",
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        base_rendered = _collect_audible_segments_for_clip(
            span,
            eff_start=eff_start,
            actual_raw_end=eff_end,
            output_start_ms=out_start_ms,
            max_end_ms=out_end_ms,
        )

        # Case: mode == "extend_picture" (preserve legacy extension semantics)
        if mode == "extend_picture":
            if c["auto_extended"]:
                status = "repaired_extend_picture"
                reason = "source_tail_insufficient" if span.source_tail_insufficient else ("multi_segment_ambiguous" if span.ambiguous_after else None)
            elif span.source_tail_insufficient:
                status = "unresolved"
                reason = "source_tail_insufficient"
            elif span.ambiguous_after:
                status = "unresolved"
                reason = "multi_segment_ambiguous"
            elif span.needs_extension:
                status = "unresolved"
                reason = "tail_cut_risk_unprotected"
            else:
                status = "preserved"
                reason = None
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=base_rendered,
                    rendered_speech_start_ms=base_rendered[0]["start_ms"] if base_rendered else None,
                    rendered_speech_end_ms=base_rendered[-1]["end_ms"] if base_rendered else None,
                    dialogue_post_status=status,
                    dialogue_post_reason=reason,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        # Case: mode == "off"
        if mode == "off":
            if span.source_tail_insufficient:
                status = "unresolved"
                reason = "source_tail_insufficient"
            elif span.needs_extension or c["rms_risk"]:
                status = "unresolved"
                reason = "tail_cut_risk_unprotected"
            elif span.ambiguous_after:
                status = "unresolved"
                reason = "multi_segment_ambiguous"
            else:
                status = "preserved"
                reason = None
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=base_rendered,
                    rendered_speech_start_ms=base_rendered[0]["start_ms"] if base_rendered else None,
                    rendered_speech_end_ms=base_rendered[-1]["end_ms"] if base_rendered else None,
                    dialogue_post_status=status,
                    dialogue_post_reason=reason,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        # Case: mode == "lock_picture_lcut"
        if not span.needs_extension:
            if span.source_tail_insufficient:
                status = "unresolved"
                reason = "source_tail_insufficient"
            elif span.ambiguous_after:
                status = "unresolved"
                reason = "multi_segment_ambiguous"
            else:
                status = "preserved"
                reason = None
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=base_rendered,
                    rendered_speech_start_ms=base_rendered[0]["start_ms"] if base_rendered else None,
                    rendered_speech_end_ms=base_rendered[-1]["end_ms"] if base_rendered else None,
                    dialogue_post_status=status,
                    dialogue_post_reason=reason,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        assert span.sentence_end_sec is not None and span.desired_raw_end_sec is not None
        tail_start_ms = out_end_ms
        body_end_raw = min(raw_dur, span.sentence_end_sec)
        body_end_ms = timeline_ms_for_source(body_end_raw, eff_start, out_start_ms)
        desired_end_ms = timeline_ms_for_source(span.desired_raw_end_sec, eff_start, out_start_ms)

        is_last_clip = pos == len(normalized) - 1
        collision_reason: str | None = None
        candidate_end_ms = desired_end_ms

        # 1) End-of-reel boundary check
        if is_last_clip or tail_start_ms >= total_reel_ms:
            collision_reason = "end_of_reel_boundary"
        elif body_end_ms > total_reel_ms:
            collision_reason = "end_of_reel_boundary"
        elif candidate_end_ms > total_reel_ms:
            candidate_end_ms = total_reel_ms

        # 2) Already-accepted L-cut tails collision check
        if collision_reason is None:
            for lc_s, lc_e in accepted_lcut_intervals:
                if lc_s <= tail_start_ms < lc_e or (lc_s > tail_start_ms and lc_s < body_end_ms):
                    collision_reason = "overlap_next_dialogue"
                    break
                if tail_start_ms < lc_s < candidate_end_ms:
                    candidate_end_ms = lc_s

        # 3) Subsequent effective dialogue & conservative unknown-dialogue clip boundaries
        if collision_reason is None:
            for obs_pos, obs_start_ms in obstacles:
                if obs_pos <= pos:
                    continue
                if obs_start_ms < body_end_ms:
                    collision_reason = "overlap_next_dialogue"
                    break
                safe_ceiling = obs_start_ms - NEXT_DIALOGUE_GUARD_MS
                if safe_ceiling >= body_end_ms:
                    candidate_end_ms = min(candidate_end_ms, safe_ceiling)
                else:
                    # Speech body fits before obs_start_ms without actual overlap; trim tail pad to body_end_ms
                    candidate_end_ms = min(candidate_end_ms, max(body_end_ms, safe_ceiling))

        if collision_reason is None and candidate_end_ms <= tail_start_ms:
            collision_reason = "end_of_reel_boundary" if is_last_clip else "overlap_next_dialogue"

        if collision_reason is not None:
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=base_rendered,
                    rendered_speech_start_ms=base_rendered[0]["start_ms"] if base_rendered else None,
                    rendered_speech_end_ms=base_rendered[-1]["end_ms"] if base_rendered else None,
                    dialogue_post_status="unresolved",
                    dialogue_post_reason=collision_reason,
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        actual_raw_end = round(
            min(raw_dur, eff_start + (candidate_end_ms - out_start_ms) / 1000.0),
            3,
        )
        # Snap L-cut source start to the exact 24fps frame seam played by main clip [a{i}]
        # so non-frame-multiple cuts never duplicate or drop up to ~20.8ms at the seam.
        seam_src_sec = round(
            min(raw_dur, eff_start + (out_end_ms - out_start_ms) / 1000.0),
            3,
        )
        tail_dur_sec = actual_raw_end - seam_src_sec
        if tail_dur_sec <= 0.001:
            clip_results.append(
                ClipDialoguePostResult(
                    clip_instance_id=instance_id,
                    raw_speech_segments_sec=merged_segs,
                    rendered_speech_segments_ms=base_rendered,
                    rendered_speech_start_ms=base_rendered[0]["start_ms"] if base_rendered else None,
                    rendered_speech_end_ms=base_rendered[-1]["end_ms"] if base_rendered else None,
                    dialogue_post_status="unresolved",
                    dialogue_post_reason="end_of_reel_boundary" if is_last_clip else "overlap_next_dialogue",
                    l_cut_applied=False,
                    l_cut_source_end_sec=None,
                )
            )
            continue

        fade_in, fade_out = _clamp_lcut_fades(tail_dur_sec)
        l_cut_segments.append(
            LCutSegment(
                clip_instance_id=instance_id,
                run_id=c["run_id"],
                clip_index=c["clip_index"],
                src_start_sec=seam_src_sec,
                src_end_sec=actual_raw_end,
                timeline_start_ms=tail_start_ms,
                fade_in_sec=fade_in,
                fade_out_sec=fade_out,
            )
        )
        accepted_lcut_intervals.append((tail_start_ms, candidate_end_ms))

        rendered_segs = _collect_audible_segments_for_clip(
            span,
            eff_start=eff_start,
            actual_raw_end=actual_raw_end,
            output_start_ms=out_start_ms,
            max_end_ms=candidate_end_ms,
        )
        repaired_reason: str | None = None
        if span.source_tail_insufficient:
            repaired_reason = "source_tail_insufficient"
        elif span.ambiguous_after:
            repaired_reason = "multi_segment_ambiguous"

        clip_results.append(
            ClipDialoguePostResult(
                clip_instance_id=instance_id,
                raw_speech_segments_sec=merged_segs,
                rendered_speech_segments_ms=rendered_segs,
                rendered_speech_start_ms=rendered_segs[0]["start_ms"] if rendered_segs else None,
                rendered_speech_end_ms=rendered_segs[-1]["end_ms"] if rendered_segs else None,
                dialogue_post_status="repaired_lcut",
                dialogue_post_reason=repaired_reason,
                l_cut_applied=True,
                l_cut_source_end_sec=actual_raw_end,
            )
        )

    summary = _build_summary_from_results(clip_results, picture_locked=(mode == "lock_picture_lcut"))
    return ReelDialoguePostPlan(
        effective_dialogue_protection_mode=mode,
        clip_results=clip_results,
        l_cut_segments=l_cut_segments,
        dialogue_post_summary=summary,
    )


def _build_summary_from_results(
    results: Sequence[ClipDialoguePostResult],
    *,
    picture_locked: bool,
) -> dict[str, Any]:
    total = 0
    preserved = 0
    repaired_lcut = 0
    repaired_extend = 0
    unresolved = 0
    for r in results:
        if r.dialogue_post_status == "not_applicable":
            continue
        total += 1
        if r.dialogue_post_status == "preserved":
            preserved += 1
        elif r.dialogue_post_status == "repaired_lcut":
            repaired_lcut += 1
        elif r.dialogue_post_status == "repaired_extend_picture":
            repaired_extend += 1
        elif r.dialogue_post_status == "unresolved":
            unresolved += 1
    return {
        "total_dialogue_clips": total,
        "preserved": preserved,
        "repaired_lcut": repaired_lcut,
        "repaired_extend_picture": repaired_extend,
        "unresolved": unresolved,
        "picture_locked": bool(picture_locked),
    }


def derive_dialogue_post_summary(
    clips_manifest: Sequence[Mapping[str, Any]] | None,
    *,
    picture_locked: bool | None = None,
) -> dict[str, Any] | None:
    """Derive dialogue_post_summary from a persisted clips_manifest (returns None for legacy manifests)."""
    entries = list(clips_manifest or [])
    if not any("dialogue_post_status" in e for e in entries):
        return None
    total = 0
    preserved = 0
    repaired_lcut = 0
    repaired_extend = 0
    unresolved = 0
    saw_lcut = False
    for e in entries:
        status = e.get("dialogue_post_status")
        if not status or status == "not_applicable":
            continue
        total += 1
        if status == "preserved":
            preserved += 1
        elif status == "repaired_lcut":
            repaired_lcut += 1
            saw_lcut = True
        elif status == "repaired_extend_picture":
            repaired_extend += 1
        elif status == "unresolved":
            unresolved += 1
    return {
        "total_dialogue_clips": total,
        "preserved": preserved,
        "repaired_lcut": repaired_lcut,
        "repaired_extend_picture": repaired_extend,
        "unresolved": unresolved,
        "picture_locked": saw_lcut if picture_locked is None else bool(picture_locked),
    }


_ASS_OVERRIDE_TAG_RE = re.compile(r"\{\\[^}]*\}")
_SRT_MIN_GAP_MS = 40
_MAX_BGM_DIP_CUES = 16


def _strip_ass_tags(text: str) -> str:
    return _ASS_OVERRIDE_TAG_RE.sub("", str(text or "")).strip()


def format_srt_timestamp_ms(ms: int) -> str:
    """Format non-negative integer milliseconds as SRT timestamp HH:MM:SS,mmm."""
    clamped = max(0, int(round(ms)))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def build_srt_from_manifest(
    clips_manifest: list[dict[str, Any]],
    *,
    fallback_dialogue_by_shot: dict[str, str] | None = None,
) -> str:
    """
    Shared pure-Python SRT builder consuming export clips_manifest.
    Skips dialogue_trimmed_out / no_audio_stream / speech_detected=False entries so
    ghost cues never truncate prior L-cut dialogue tails. Clamps adjacent overlaps.
    """
    fb = fallback_dialogue_by_shot or {}
    raw_cues: list[dict[str, Any]] = []
    for entry in clips_manifest or []:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("dialogue_post_status") or "").strip()
        if status in ("dialogue_trimmed_out", "no_audio_stream"):
            continue
        if entry.get("speech_detected") is False and not entry.get("l_cut_applied"):
            continue
        shot_id = str(entry.get("shot_id") or "")
        text_raw = entry.get("dialogue_text")
        if not text_raw:
            text_raw = fb.get(shot_id, "")
        text = _strip_ass_tags(text_raw).replace("\r\n", " ").replace("\n", " ").strip()
        if not text:
            continue

        out_start = entry.get("output_start_ms")
        out_end = entry.get("output_end_ms")
        if out_start is None or out_end is None:
            continue
        out_start_ms = int(round(float(out_start)))
        out_end_ms = int(round(float(out_end)))

        r_start = entry.get("rendered_speech_start_ms")
        r_end = entry.get("rendered_speech_end_ms")
        s_start = entry.get("speech_start_ms")
        s_end = entry.get("speech_end_ms")
        if r_start is not None and r_end is not None:
            cue_start_ms = int(round(float(r_start)))
            cue_end_ms = int(round(float(r_end)))
        elif s_start is not None and s_end is not None:
            cue_start_ms = int(round(float(s_start)))
            cue_end_ms = int(round(float(s_end)))
        else:
            cue_start_ms = out_start_ms
            cue_end_ms = out_end_ms

        cue_start_ms = max(0, cue_start_ms)
        cue_end_ms = max(cue_start_ms, cue_end_ms)
        if cue_end_ms <= cue_start_ms:
            continue
        raw_cues.append({"start_ms": cue_start_ms, "end_ms": cue_end_ms, "text": text})

    raw_cues.sort(key=lambda c: (c["start_ms"], c["end_ms"]))
    for i in range(len(raw_cues) - 1):
        max_end = raw_cues[i + 1]["start_ms"] - _SRT_MIN_GAP_MS
        if raw_cues[i]["end_ms"] > max_end:
            raw_cues[i]["end_ms"] = max_end

    blocks: list[str] = []
    idx = 0
    for c in raw_cues:
        if c["end_ms"] <= c["start_ms"]:
            continue
        idx += 1
        blocks.append(
            f"{idx}\n{format_srt_timestamp_ms(c['start_ms'])} --> {format_srt_timestamp_ms(c['end_ms'])}\n{c['text']}"
        )
    return ("\n\n".join(blocks) + "\n") if blocks else ""


def build_bgm_dip_volume_expr(
    dips: list[dict[str, Any]],
    base_volume_db: float = -16.0,
) -> str:
    """
    Returns an FFmpeg volume expression (for eval=frame) composing base_volume_db
    with up to 16 piecewise-linear dip/silence cues (min gain across overlapping cues).
    """
    base_db = float(base_volume_db)
    if not math.isfinite(base_db):
        raise ValueError("base_volume_db must be finite")
    base_lin = 10.0 ** (base_db / 20.0)
    if not dips:
        return f"{base_lin:.6f}"
    if len(dips) > _MAX_BGM_DIP_CUES:
        raise ValueError(f"Too many bgm_dips cues (max {_MAX_BGM_DIP_CUES})")

    factor_terms: list[str] = []
    for raw in dips:
        start_s = float(raw["start_sec"])
        end_s = float(raw["end_sec"])
        duck_db = float(raw.get("duck_db", -18.0))
        fade_out = float(raw.get("fade_out_sec", 0.5))
        fade_in = float(raw.get("fade_in_sec", 0.6))
        for val, label in (
            (start_s, "start_sec"),
            (end_s, "end_sec"),
            (duck_db, "duck_db"),
            (fade_out, "fade_out_sec"),
            (fade_in, "fade_in_sec"),
        ):
            if not math.isfinite(val):
                raise ValueError(f"bgm_dips {label} must be finite")
        if start_s < 0.0 or end_s <= start_s:
            raise ValueError("bgm_dips requires 0 <= start_sec < end_sec")
        if fade_out < 0.0 or fade_out > 10.0 or fade_in < 0.0 or fade_in > 10.0:
            raise ValueError("bgm_dips fade durations must be within [0, 10] seconds")
        if duck_db > 0.0 or duck_db < -60.0:
            raise ValueError("bgm_dips duck_db must be within [-60, 0] dB")

        dip_lin = 10.0 ** (duck_db / 20.0)
        drop = 1.0 - dip_lin
        t0 = max(0.0, start_s - fade_out)
        t1 = start_s
        t2 = end_s
        t3 = end_s + fade_in
        if drop <= 1e-6:
            continue

        # Build piecewise gain factor in [dip_lin, 1.0]
        if t1 > t0 and t3 > t2:
            env = (
                f"if(lt(t,{t0:.3f}),1,"
                f"if(lt(t,{t1:.3f}),1-{drop:.6f}*(t-{t0:.3f})/{(t1 - t0):.3f},"
                f"if(lte(t,{t2:.3f}),{dip_lin:.6f},"
                f"if(lt(t,{t3:.3f}),{dip_lin:.6f}+{drop:.6f}*(t-{t2:.3f})/{(t3 - t2):.3f},1))))"
            )
        elif t1 > t0:
            env = (
                f"if(lt(t,{t0:.3f}),1,"
                f"if(lt(t,{t1:.3f}),1-{drop:.6f}*(t-{t0:.3f})/{(t1 - t0):.3f},"
                f"if(lte(t,{t2:.3f}),{dip_lin:.6f},1)))"
            )
        elif t3 > t2:
            env = (
                f"if(lt(t,{t1:.3f}),1,"
                f"if(lte(t,{t2:.3f}),{dip_lin:.6f},"
                f"if(lt(t,{t3:.3f}),{dip_lin:.6f}+{drop:.6f}*(t-{t2:.3f})/{(t3 - t2):.3f},1)))"
            )
        else:
            env = f"if(between(t,{t1:.3f},{t2:.3f}),{dip_lin:.6f},1)"
        factor_terms.append(env)

    if not factor_terms:
        return f"{base_lin:.6f}"
    combined = factor_terms[0]
    for term in factor_terms[1:]:
        combined = f"min({combined},{term})"
    return f"{base_lin:.6f}*({combined})"


__all__ = [
    "DialoguePostReason",
    "DialoguePostStatus",
    "DialogueProtectionMode",
    "LCUT_FADE_IN_SEC",
    "LCUT_FADE_OUT_SEC",
    "LCutSegment",
    "LOCK_PICTURE_FPS",
    "MAX_INTRA_SENTENCE_PAUSE_MS",
    "MAX_INTRA_SENTENCE_PAUSE_SEC",
    "NEXT_DIALOGUE_GUARD_MS",
    "NEXT_DIALOGUE_GUARD_SEC",
    "ReelDialoguePostPlan",
    "SentenceSpanResult",
    "SpeechSegmentMs",
    "SpeechSegmentSec",
    "TAIL_BODY_MARGIN_SEC",
    "TAIL_PAD_SEC",
    "TAIL_SAFETY_MARGIN_SEC",
    "VALID_DIALOGUE_PROTECTION_MODES",
    "ClipDialoguePostResult",
    "build_bgm_dip_volume_expr",
    "build_srt_from_manifest",
    "compute_frame_aligned_timings",
    "compute_locked_clip_frames",
    "compute_sentence_span",
    "derive_dialogue_post_summary",
    "format_srt_timestamp_ms",
    "make_clip_instance_id",
    "merge_source_segments",
    "plan_reel_dialogue_post",
    "resolve_dialogue_protection_mode",
    "timeline_ms_for_source",
]
