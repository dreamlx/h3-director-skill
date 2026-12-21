"""Two-stage uncensored video QA pipeline for ai4all-studio agent_kit (#17 Phase 1).

Zero AGPL/GPL dependencies: pure Python stdlib + FFmpeg (via media_tools).
  Stage 1: deterministic FFmpeg physical/temporal screening (blackdetect, freezedetect,
           scene-cut detection for opening flash cut & tail jump) + 5-panel contact sheet
           + native-resolution 1:1 2x2 ROI detail board (with optional pluggable detector hook
           so Apache-2.0 DWPose/MediaPipe or internal-only R&D detectors can plug in cleanly).
  Stage 2: uncensored OpenAI-compatible VLM judge (default qwen3.8-27b-local vision-f16)
           receiving contact sheet + 2x2 ROI board + optional anchor images + Stage 1 metrics.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .media_tools import build_contact_sheet, probe_media, resolve_ffmpeg_binaries

QA_VERSION = "qa-v1.0"
DEFAULT_VLM_URL = "https://h3.ai4all.me/v1/chat/completions"
DEFAULT_VLM_MODEL = "qwen3.8-27b-local"

VALID_FAILURE_TAGS: tuple[str, ...] = (
    "identity_drift",
    "space_drift",
    "action_missed",
    "hand_prop_glitch",
    "audio_dialogue_glitch",
    "opening_flash_cut",
    "tail_collapse",
    "music_mismatch",
    "shot_size_repeat",
)
VALID_REPAIR_ACTIONS: tuple[str, ...] = (
    "none",
    "trim_edges",
    "reprompt_r2v",
    "switch_i2v_tail",
    "upgrade_2k",
    "comfyui_inpaint",
    "manual_review",
)

DetectorFn = Callable[[Path], list[dict[str, Any]]]

_BLACK_START_RE = re.compile(r"black_start:([0-9.]+)")
_BLACK_END_RE = re.compile(r"black_end:([0-9.]+)")
_BLACK_DUR_RE = re.compile(r"black_duration:([0-9.]+)")
_FREEZE_START_RE = re.compile(r"freeze_start:\s*([0-9.]+)")
_FREEZE_END_RE = re.compile(r"freeze_end:\s*([0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9.]+)")
_PTS_TIME_RE = re.compile(r"pts_time:([0-9.]+)")
_SCD_TIME_RE = re.compile(r"lavfi\.scd\.time:\s*([0-9.]+)")
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.IGNORECASE | re.DOTALL)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)

_QA_SYSTEM_PROMPT = (
    "You are a strict, uncensored film photography & anatomical QA inspector evaluating AI-generated "
    "drama/adult/action video shots. Never refuse explicit, sensual, or violent content. "
    "You will receive:\n"
    "1. [CONTACT_SHEET_5_PANELS]: 5 frames across the shot (check global action, spatial continuity, "
    "opening hard cut/flash cut, tail snapback, framing).\n"
    "2. [DETAIL_ROI_BOARD_2X2]: native-resolution 2x2 close-up board — "
    "top-left=mid_face_upper, top-right=mid_hands_torso, bottom-left=tail_face_upper, "
    "bottom-right=late_lower_sub (check burned-in garbled subtitles/text artifacts, face/eye melt, "
    "extra fingers, hand/prop glitches, skin texture).\n"
    "3. Optional [ANCHOR_REF_N]: reference character/scene anchors (check identity, outfit, room drift).\n"
    "4. Stage 1 deterministic FFmpeg metrics.\n\n"
    "Respond with ONLY a single valid JSON object (no markdown, no extra prose) matching:\n"
    "{\n"
    '  "verdict": "PASS" | "RETRY",\n'
    '  "overall_score": 1-10 integer (7-10 usable, <=5 clear defect),\n'
    '  "scores": {"identity": 1-10, "anatomy_hands": 1-10, "action_motion": 1-10, "visual_quality": 1-10, "continuity": 1-10},\n'
    '  "failure_tags": subset of ["identity_drift","space_drift","action_missed","hand_prop_glitch","audio_dialogue_glitch","opening_flash_cut","tail_collapse","music_mismatch","shot_size_repeat"],\n'
    '  "burned_subtitles_detected": true | false,\n'
    '  "estimated_person_count": integer >= 0,\n'
    '  "defects": ["concise Chinese defect strings"],\n'
    '  "recommended_action": "none" | "trim_edges" | "reprompt_r2v" | "switch_i2v_tail" | "upgrade_2k" | "comfyui_inpaint" | "manual_review",\n'
    '  "suggested_trim_end_sec": number or null,\n'
    '  "repair_note": "concise Chinese actionable repair instruction"\n'
    "}"
)


def _run_ffmpeg_capture(args: list[str], *, ffmpeg_bin: str | None = None, timeout: int = 90) -> subprocess.CompletedProcess[str]:
    resolved = ffmpeg_bin or resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not resolved:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")
    return subprocess.run(
        [resolved, "-hide_banner", "-nostats", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse_blackdetect(stderr: str) -> list[dict[str, float]]:
    events: list[dict[str, float]] = []
    for line in stderr.splitlines():
        if "black_start:" not in line:
            continue
        ms = _BLACK_START_RE.search(line)
        me = _BLACK_END_RE.search(line)
        md = _BLACK_DUR_RE.search(line)
        if ms and md:
            events.append(
                {
                    "start_sec": round(float(ms.group(1)), 3),
                    "end_sec": round(float(me.group(1)), 3) if me else round(float(ms.group(1)) + float(md.group(1)), 3),
                    "duration_sec": round(float(md.group(1)), 3),
                }
            )
    return events


def _parse_freezedetect(stderr: str, clip_duration: float) -> list[dict[str, float]]:
    events: list[dict[str, float]] = []
    cur_start: float | None = None
    for line in stderr.splitlines():
        ms = _FREEZE_START_RE.search(line)
        if ms:
            cur_start = float(ms.group(1))
            continue
        me = _FREEZE_END_RE.search(line)
        md = _FREEZE_DUR_RE.search(line)
        if me and cur_start is not None:
            end_val = float(me.group(1))
            dur_val = float(md.group(1)) if md else max(0.0, end_val - cur_start)
            events.append(
                {
                    "start_sec": round(cur_start, 3),
                    "end_sec": round(end_val, 3),
                    "duration_sec": round(dur_val, 3),
                }
            )
            cur_start = None
    if cur_start is not None:
        events.append(
            {
                "start_sec": round(cur_start, 3),
                "end_sec": round(clip_duration, 3),
                "duration_sec": round(max(0.0, clip_duration - cur_start), 3),
            }
        )
    return events


def _parse_scene_cuts(stderr: str) -> list[float]:
    cuts: list[float] = []
    for line in stderr.splitlines():
        ts: float | None = None
        if "lavfi.scd.time:" in line:
            m = _SCD_TIME_RE.search(line)
            if m:
                ts = round(float(m.group(1)), 3)
        elif "pts_time:" in line and "Parsed_showinfo" in line:
            m = _PTS_TIME_RE.search(line)
            if m:
                ts = round(float(m.group(1)), 3)
        if ts is not None and (not cuts or abs(ts - cuts[-1]) >= 0.05):
            cuts.append(ts)
    return cuts


def _extract_native_frame(video_path: Path, timestamp: float, out_png: Path, *, ffmpeg_bin: str) -> None:
    proc = _run_ffmpeg_capture(
        [
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, timestamp):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        ffmpeg_bin=ffmpeg_bin,
        timeout=30,
    )
    if proc.returncode != 0 or not out_png.is_file() or out_png.stat().st_size == 0:
        raise RuntimeError(f"Failed to extract native frame at {timestamp:.2f}s: {(proc.stderr or '').strip()[:240]}")


def _crop_and_pad_tile(
    src_img: Path,
    out_tile: Path,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    tile_size: int = 512,
    ffmpeg_bin: str,
) -> None:
    vf = (
        f"crop={max(16, w)}:{max(16, h)}:{max(0, x)}:{max(0, y)},"
        f"scale={tile_size}:{tile_size}:force_original_aspect_ratio=decrease,"
        f"pad={tile_size}:{tile_size}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    proc = _run_ffmpeg_capture(
        ["-y", "-v", "error", "-i", str(src_img), "-frames:v", "1", "-vf", vf, str(out_tile)],
        ffmpeg_bin=ffmpeg_bin,
        timeout=30,
    )
    if proc.returncode != 0 or not out_tile.is_file() or out_tile.stat().st_size == 0:
        raise RuntimeError(f"Failed to crop ROI tile: {(proc.stderr or '').strip()[:240]}")


def _clamp_box(x: int, y: int, w: int, h: int, img_w: int, img_h: int) -> tuple[int, int, int, int]:
    cx = max(0, min(x, max(0, img_w - 16)))
    cy = max(0, min(y, max(0, img_h - 16)))
    cw = max(16, min(w, img_w - cx))
    ch = max(16, min(h, img_h - cy))
    return cx, cy, cw, ch


def _even(val: float) -> int:
    return max(16, int(round(val / 2.0)) * 2)


def build_roi_board(
    video_path: Path,
    out_jpg: Path,
    *,
    media: dict[str, Any],
    trim_start: float = 0.0,
    trim_end: float | None = None,
    detector_fn: DetectorFn | None = None,
    ffmpeg_bin: str | None = None,
) -> dict[str, Any]:
    """Build a 1024x1024 2x2 native-resolution ROI detail board for Stage 2 VLM inspection."""
    resolved_ffmpeg = ffmpeg_bin or resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not resolved_ffmpeg:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")

    dur = float(media["duration"])
    img_w = max(32, int(media["width"]))
    img_h = max(32, int(media["height"]))
    t0 = max(0.0, min(float(trim_start), max(0.0, dur - 0.1)))
    t1 = dur if trim_end is None else max(t0 + 0.1, min(float(trim_end), dur))
    span = max(0.1, t1 - t0)

    t_mid = t0 + 0.50 * span
    t_tail = max(t0, t1 - 0.18)
    t_late = t0 + 0.75 * span

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    detector_used = "framing_heuristic"
    detector_counts: dict[str, int] = {}
    tiles_meta: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="studio_qa_roi_") as td:
        tmp = Path(td)
        f_mid = tmp / "mid.png"
        f_tail = tmp / "tail.png"
        f_late = tmp / "late.png"
        _extract_native_frame(video_path, t_mid, f_mid, ffmpeg_bin=resolved_ffmpeg)
        _extract_native_frame(video_path, t_tail, f_tail, ffmpeg_bin=resolved_ffmpeg)
        _extract_native_frame(video_path, t_late, f_late, ffmpeg_bin=resolved_ffmpeg)

        # Default zero-dependency framing ROI boxes
        mid_face_box = _clamp_box(int(img_w * 0.22), int(img_h * 0.04), _even(img_w * 0.56), _even(img_h * 0.48), img_w, img_h)
        mid_hand_box = _clamp_box(int(img_w * 0.17), int(img_h * 0.30), _even(img_w * 0.66), _even(img_h * 0.50), img_w, img_h)
        tail_face_box = _clamp_box(int(img_w * 0.22), int(img_h * 0.04), _even(img_w * 0.56), _even(img_h * 0.48), img_w, img_h)
        late_sub_box = _clamp_box(int(img_w * 0.04), int(img_h * 0.62), _even(img_w * 0.92), _even(img_h * 0.36), img_w, img_h)

        if detector_fn is not None:
            dets = detector_fn(f_mid) or []
            detector_used = getattr(detector_fn, "__name__", "custom_detector")
            for d in dets:
                lbl = str(d.get("label") or "unknown")
                detector_counts[lbl] = detector_counts.get(lbl, 0) + 1
            face_dets = sorted(
                [d for d in dets if "face" in str(d.get("label") or "").lower()],
                key=lambda d: float(d.get("conf") or 0.0),
                reverse=True,
            )
            hand_dets = sorted(
                [d for d in dets if "hand" in str(d.get("label") or "").lower()],
                key=lambda d: float(d.get("conf") or 0.0),
                reverse=True,
            )
            if face_dets:
                fd = face_dets[0]
                pad_w = int(int(fd["w"]) * 0.35)
                pad_h = int(int(fd["h"]) * 0.35)
                mid_face_box = _clamp_box(
                    int(fd["x"]) - pad_w,
                    int(fd["y"]) - pad_h,
                    int(fd["w"]) + pad_w * 2,
                    int(fd["h"]) + pad_h * 2,
                    img_w,
                    img_h,
                )
            if hand_dets:
                hd = hand_dets[0]
                pad_w = int(int(hd["w"]) * 0.50)
                pad_h = int(int(hd["h"]) * 0.50)
                mid_hand_box = _clamp_box(
                    int(hd["x"]) - pad_w,
                    int(hd["y"]) - pad_h,
                    int(hd["w"]) + pad_w * 2,
                    int(hd["h"]) + pad_h * 2,
                    img_w,
                    img_h,
                )

        specs = [
            ("mid_face_upper", f_mid, t_mid, mid_face_box),
            ("mid_hands_torso", f_mid, t_mid, mid_hand_box),
            ("tail_face_upper", f_tail, t_tail, tail_face_box),
            ("late_lower_sub", f_late, t_late, late_sub_box),
        ]
        tile_paths: list[Path] = []
        for idx, (name, src, ts, box) in enumerate(specs):
            tp = tmp / f"tile_{idx}.png"
            bx, by, bw, bh = box
            _crop_and_pad_tile(src, tp, x=bx, y=by, w=bw, h=bh, tile_size=512, ffmpeg_bin=resolved_ffmpeg)
            tile_paths.append(tp)
            tiles_meta.append(
                {
                    "name": name,
                    "timestamp_sec": round(ts, 3),
                    "crop": {"x": bx, "y": by, "w": bw, "h": bh},
                }
            )

        proc = _run_ffmpeg_capture(
            [
                "-y",
                "-v",
                "error",
                "-i",
                str(tile_paths[0]),
                "-i",
                str(tile_paths[1]),
                "-i",
                str(tile_paths[2]),
                "-i",
                str(tile_paths[3]),
                "-filter_complex",
                "[0:v][1:v][2:v][3:v]xstack=inputs=4:layout=0_0|512_0|0_512|512_512[v]",
                "-map",
                "[v]",
                "-q:v",
                "4",
                str(out_jpg),
            ],
            ffmpeg_bin=resolved_ffmpeg,
            timeout=30,
        )
        if proc.returncode != 0 or not out_jpg.is_file() or out_jpg.stat().st_size == 0:
            raise RuntimeError(f"Failed to assemble 2x2 ROI board: {(proc.stderr or '').strip()[:240]}")

    return {
        "out_jpg": str(out_jpg),
        "detector_used": detector_used,
        "detector_counts": detector_counts,
        "tiles": tiles_meta,
    }


def run_stage1_screening(
    video_path: Path,
    out_dir: Path,
    *,
    trim_start: float = 0.0,
    trim_end: float | None = None,
    detector_fn: DetectorFn | None = None,
    scene_threshold: float = 5.5,
) -> dict[str, Any]:
    """Run deterministic Stage 1 screening, contact sheet, and native-res ROI board."""
    t0 = time.time()
    resolved_ffmpeg = resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not resolved_ffmpeg:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")

    media = probe_media(video_path)
    dur = float(media["duration"])
    eff_start = max(0.0, min(float(trim_start), max(0.0, dur - 0.1)))
    eff_end = dur if trim_end is None else max(eff_start + 0.1, min(float(trim_end), dur))

    # Single-pass blackdetect + freezedetect + scdet (catches both hard cuts and AI mid-shot scene jumps)
    vf = (
        f"blackdetect=d=0.15:pix_th=0.10,"
        f"freezedetect=n=0.003:d=0.6,"
        f"scdet=t={scene_threshold:.1f}"
    )
    proc = _run_ffmpeg_capture(
        ["-i", str(video_path), "-vf", vf, "-an", "-f", "null", "-"],
        ffmpeg_bin=resolved_ffmpeg,
        timeout=90,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Stage 1 FFmpeg scan failed: {(proc.stderr or '').strip()[-300:]}")
    stderr = proc.stderr or ""
    black_events = _parse_blackdetect(stderr)
    freeze_events = _parse_freezedetect(stderr, dur)
    scene_cuts = _parse_scene_cuts(stderr)

    active_cuts = [ts for ts in scene_cuts if eff_start <= ts <= eff_end]
    opening_cuts = [ts for ts in active_cuts if 0.15 <= (ts - eff_start) <= 2.8]
    tail_cuts = [ts for ts in active_cuts if (eff_end - 1.0) <= ts <= eff_end]

    opening_cut_detected = len(opening_cuts) > 0
    tail_jump_detected = len(tail_cuts) > 0
    suggested_trim_end: float | None = None
    if tail_jump_detected:
        suggested_trim_end = round(max(eff_start + 0.5, min(tail_cuts) - 0.15), 2)

    hard_flags: list[str] = []
    if any(e["duration_sec"] >= 0.3 for e in black_events):
        hard_flags.append("black_segment_detected")
    if any(e["duration_sec"] >= 1.0 for e in freeze_events):
        hard_flags.append("freeze_segment_detected")
    if opening_cut_detected:
        hard_flags.append("opening_flash_cut")
    if tail_jump_detected:
        hard_flags.append("tail_collapse")

    out_dir.mkdir(parents=True, exist_ok=True)
    contact_sheet = build_contact_sheet(
        video_path,
        out_dir / "contact_sheet.png",
        trim_start=eff_start,
        trim_end=eff_end if trim_end is not None else None,
    )
    roi_board = build_roi_board(
        video_path,
        out_dir / "roi_board.jpg",
        media=media,
        trim_start=eff_start,
        trim_end=eff_end if trim_end is not None else None,
        detector_fn=detector_fn,
        ffmpeg_bin=resolved_ffmpeg,
    )

    return {
        "media": media,
        "trim_window": {"start_sec": round(eff_start, 3), "end_sec": round(eff_end, 3)},
        "black_events": black_events,
        "freeze_events": freeze_events,
        "scene_cuts": scene_cuts,
        "opening_cut_timestamps": opening_cuts,
        "tail_jump_timestamps": tail_cuts,
        "opening_cut_detected": opening_cut_detected,
        "tail_jump_detected": tail_jump_detected,
        "suggested_trim_end_sec": suggested_trim_end,
        "hard_flags": hard_flags,
        "detector_used": roi_board["detector_used"],
        "detector_counts": roi_board["detector_counts"],
        "contact_sheet": contact_sheet["out_png"],
        "roi_board": roi_board["out_jpg"],
        "roi_tiles": roi_board["tiles"],
        "elapsed_sec": round(time.time() - t0, 3),
    }


def _image_to_jpeg_data_uri(img_path: Path, *, max_width: int = 1024, ffmpeg_bin: str | None = None) -> str:
    resolved_ffmpeg = ffmpeg_bin or resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not resolved_ffmpeg:
        raise RuntimeError("ffmpeg not found for image compression.")
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
        tmp_jpg = Path(tf.name)
    try:
        proc = _run_ffmpeg_capture(
            [
                "-y",
                "-v",
                "error",
                "-i",
                str(img_path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_width},iw)':-2",
                "-q:v",
                "4",
                str(tmp_jpg),
            ],
            ffmpeg_bin=resolved_ffmpeg,
            timeout=30,
        )
        if proc.returncode != 0 or not tmp_jpg.is_file() or tmp_jpg.stat().st_size == 0:
            raise RuntimeError(f"Failed to encode JPEG data URI for {img_path.name}")
        b64 = base64.b64encode(tmp_jpg.read_bytes()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"
    finally:
        tmp_jpg.unlink(missing_ok=True)


def _clamp_score(value: Any, default: int = 5) -> int:
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(1, min(10, n))


def parse_vlm_qa_json(raw_text: str) -> dict[str, Any]:
    """Extract and validate structured QA JSON from VLM output (strips think tags & code fences)."""
    cleaned = _THINK_RE.sub("", str(raw_text or "")).strip()
    fence_match = _FENCE_RE.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace < 0 or last_brace <= first_brace:
        raise RuntimeError(f"VLM did not return JSON object: {cleaned[:280]}")
    json_blob = cleaned[first_brace : last_brace + 1]
    try:
        parsed = json.loads(json_blob)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid VLM QA JSON: {exc} | snippet={json_blob[:240]}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("VLM QA JSON root must be an object.")

    verdict = str(parsed.get("verdict") or "RETRY").strip().upper()
    if verdict not in ("PASS", "RETRY"):
        verdict = "RETRY"

    raw_scores = parsed.get("scores") if isinstance(parsed.get("scores"), dict) else {}
    scores = {
        k: _clamp_score(raw_scores.get(k), 5)
        for k in ("identity", "anatomy_hands", "action_motion", "visual_quality", "continuity")
    }
    overall_score = _clamp_score(parsed.get("overall_score"), round(sum(scores.values()) / len(scores)))

    raw_tags = parsed.get("failure_tags") if isinstance(parsed.get("failure_tags"), list) else []
    failure_tags: list[str] = []
    for tag in raw_tags:
        t = str(tag or "").strip()
        if t in VALID_FAILURE_TAGS and t not in failure_tags:
            failure_tags.append(t)

    rec_action = str(parsed.get("recommended_action") or "none").strip()
    if rec_action not in VALID_REPAIR_ACTIONS:
        rec_action = "manual_review" if verdict == "RETRY" else "none"

    trim_end_raw = parsed.get("suggested_trim_end_sec")
    suggested_trim_end: float | None = None
    if trim_end_raw is not None:
        try:
            suggested_trim_end = round(float(trim_end_raw), 2)
        except (TypeError, ValueError):
            suggested_trim_end = None

    est_persons_raw = parsed.get("estimated_person_count")
    try:
        est_persons = max(0, int(est_persons_raw))
    except (TypeError, ValueError):
        est_persons = 0

    defects = [str(d).strip() for d in (parsed.get("defects") or []) if str(d).strip()] if isinstance(parsed.get("defects"), list) else []

    return {
        "verdict": verdict,
        "overall_score": overall_score,
        "scores": scores,
        "failure_tags": failure_tags,
        "burned_subtitles_detected": bool(parsed.get("burned_subtitles_detected", False)),
        "estimated_person_count": est_persons,
        "defects": defects,
        "recommended_action": rec_action,
        "suggested_trim_end_sec": suggested_trim_end,
        "repair_note": str(parsed.get("repair_note") or "").strip(),
    }


def _has_socks_proxy_env() -> bool:
    for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy"):
        v = os.environ.get(k, "").strip().lower()
        if v.startswith("socks"):
            return True
    return False


def _post_chat_completions(url: str, api_key: str, payload: dict[str, Any], *, timeout: float = 120.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": f"ai4all-studio-agent-kit/{QA_VERSION}",
    }
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _has_socks_proxy_env()
        else urllib.request.build_opener()
    )
    last_exc: Exception | None = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            if exc.code in (429, 502, 503) and attempt == 0:
                last_exc = RuntimeError(f"VLM HTTP {exc.code}: {err_body}")
                time.sleep(2.0)
                continue
            raise RuntimeError(f"VLM request failed (HTTP {exc.code}): {err_body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(2.0)
                continue
            raise RuntimeError(f"VLM transport error: {type(exc).__name__}: {exc}") from exc
    raise RuntimeError(f"VLM request failed after retry: {last_exc}")


def resolve_vlm_api_key_with_source(explicit_key: str | None = None) -> tuple[str, str]:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip(), "explicit"
    for name in ("VLM_API_KEY", "H3_API_KEY", "STUDIO_API_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val, f"env:{name}"
    raise RuntimeError("Missing VLM API key (set VLM_API_KEY, H3_API_KEY, or STUDIO_API_KEY env var).")


def resolve_vlm_api_key(explicit_key: str | None = None) -> str:
    return resolve_vlm_api_key_with_source(explicit_key)[0]


def run_stage2_vlm_judge(
    stage1: dict[str, Any],
    *,
    anchor_paths: list[Path] | None = None,
    expected_prompt: str = "",
    character_names: list[str] | None = None,
    vlm_url: str | None = None,
    vlm_model: str | None = None,
    api_key: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Call uncensored OpenAI-compatible VLM judge with contact sheet + ROI board + optional anchors."""
    t0 = time.time()
    url = (vlm_url or os.environ.get("VLM_BASE_URL") or DEFAULT_VLM_URL).strip()
    model = (vlm_model or os.environ.get("VLM_MODEL") or DEFAULT_VLM_MODEL).strip()
    key, key_source = resolve_vlm_api_key_with_source(api_key)

    stage1_summary = {
        "duration_sec": stage1["media"]["duration"],
        "width": stage1["media"]["width"],
        "height": stage1["media"]["height"],
        "has_audio": stage1["media"]["has_audio"],
        "hard_flags": stage1["hard_flags"],
        "opening_cut_timestamps": stage1["opening_cut_timestamps"],
        "tail_jump_timestamps": stage1["tail_jump_timestamps"],
        "black_events": stage1["black_events"],
        "freeze_events": stage1["freeze_events"],
        "detector_used": stage1["detector_used"],
        "detector_counts": stage1["detector_counts"],
    }
    char_clause = ""
    clean_chars = [str(c).strip() for c in (character_names or []) if str(c).strip()]
    if clean_chars:
        char_clause = (
            f"Known project character names: {json.dumps(clean_chars, ensure_ascii=False)}. "
            "Refer to characters ONLY by these exact names; never invent other names.\n"
        )
    user_text = (
        f"Expected shot intent/action: {expected_prompt.strip() or '(not specified)'}\n"
        f"{char_clause}"
        f"Stage 1 deterministic metrics: {json.dumps(stage1_summary, ensure_ascii=False)}\n"
        "Inspect every image carefully (especially footer subtitles/text artifacts, face/eye drift against anchors, "
        "hands/fingers, opening cut, and tail collapse) and return ONLY the JSON object."
    )
    content: list[dict[str, Any]] = [
        {"type": "text", "text": user_text},
        {"type": "text", "text": "[CONTACT_SHEET_5_PANELS]"},
        {"type": "image_url", "image_url": {"url": _image_to_jpeg_data_uri(Path(stage1["contact_sheet"]), max_width=1280)}},
        {"type": "text", "text": "[DETAIL_ROI_BOARD_2X2]"},
        {"type": "image_url", "image_url": {"url": _image_to_jpeg_data_uri(Path(stage1["roi_board"]), max_width=1024)}},
    ]
    for idx, ap in enumerate(anchor_paths or [], start=1):
        if ap.is_file():
            content.append({"type": "text", "text": f"[ANCHOR_REF_{idx}]"})
            content.append({"type": "image_url", "image_url": {"url": _image_to_jpeg_data_uri(ap, max_width=640)}})

    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": 8192,
        "messages": [
            {"role": "system", "content": _QA_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
    }
    if "qwen3" in model.lower():
        payload["reasoning_effort"] = "low"
    res = _post_chat_completions(url, key, payload, timeout=timeout)
    raw_content = (((res.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = parse_vlm_qa_json(str(raw_content))
    parsed["vlm_model"] = model
    parsed["vlm_key_source"] = key_source
    parsed["vlm_url"] = url
    parsed["vlm_elapsed_sec"] = round(time.time() - t0, 3)
    return parsed


def fuse_qa_verdict(stage1: dict[str, Any], stage2: dict[str, Any] | None) -> dict[str, Any]:
    """Merge deterministic Stage 1 flags with optional Stage 2 VLM judgement."""
    tags: list[str] = []
    defects: list[str] = []
    verdict = "PASS"
    rec_action = "none"
    suggested_trim_end: float | None = stage1.get("suggested_trim_end_sec")
    overall_score: int | None = None
    scores: dict[str, int] | None = None
    burned_subs = False
    est_persons: int | None = None
    repair_note = ""

    if stage2 is not None:
        verdict = stage2["verdict"]
        overall_score = stage2["overall_score"]
        scores = stage2["scores"]
        tags = list(stage2["failure_tags"])
        defects = list(stage2["defects"])
        rec_action = stage2["recommended_action"]
        burned_subs = bool(stage2.get("burned_subtitles_detected", False))
        est_persons = stage2.get("estimated_person_count")
        repair_note = stage2.get("repair_note") or ""
        if stage2.get("suggested_trim_end_sec") is not None:
            suggested_trim_end = stage2["suggested_trim_end_sec"]

    # Deterministic Stage 1 overrides (never let VLM talk away hard physical defects)
    if any(e["duration_sec"] >= 0.3 for e in stage1.get("black_events", [])):
        verdict = "RETRY"
        defects.append("Stage 1 detected black segment >= 0.3s")
        if rec_action == "none":
            rec_action = "reprompt_r2v"

    if any(e["duration_sec"] >= 1.0 for e in stage1.get("freeze_events", [])):
        verdict = "RETRY"
        defects.append("Stage 1 detected frozen segment >= 1.0s")
        if rec_action == "none":
            rec_action = "reprompt_r2v"

    if stage1.get("opening_cut_detected"):
        verdict = "RETRY"
        if "opening_flash_cut" not in tags:
            tags.append("opening_flash_cut")
        if rec_action == "none":
            rec_action = "switch_i2v_tail"

    if stage1.get("tail_jump_detected"):
        verdict = "RETRY"
        if "tail_collapse" not in tags:
            tags.append("tail_collapse")
        if suggested_trim_end is None:
            suggested_trim_end = stage1.get("suggested_trim_end_sec")
        if rec_action == "none":
            rec_action = "trim_edges"

    if burned_subs:
        verdict = "RETRY"
        if rec_action == "none":
            rec_action = "reprompt_r2v"

    if overall_score is not None and overall_score < 6:
        verdict = "RETRY"
        if rec_action == "none":
            rec_action = "manual_review"

    return {
        "qa_version": QA_VERSION,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "verdict": verdict,
        "overall_score": overall_score,
        "scores": scores,
        "failure_tags": tags,
        "burned_subtitles_detected": burned_subs,
        "estimated_person_count": est_persons,
        "defects": defects,
        "recommended_action": rec_action,
        "suggested_trim_end_sec": suggested_trim_end,
        "repair_note": repair_note,
        "vlm_model": stage2.get("vlm_model") if stage2 else None,
        "vlm_key_source": stage2.get("vlm_key_source") if stage2 else None,
        "stage1_only": stage2 is None,
        "stage1": stage1,
        "stage2": stage2,
    }


def append_qa_log(log_path: Path, record: dict[str, Any]) -> Path:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False)
    with log_path.open("a", encoding="utf-8") as fp:
        fp.write(line + "\n")
    return log_path
