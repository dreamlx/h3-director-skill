"""Local FFmpeg inspection, contact sheet, seam sheet, SRT timeline, and safe subtitle burn-in."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

_COMMON_CJK_FONTS = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)
_HOMEBREW_FFMPEG_FULL_CANDIDATES = (
    "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
    "/usr/local/opt/ffmpeg-full/bin/ffmpeg",
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ASS_BRACE_RE = re.compile(r"\{\\[^}]*\}")


def _is_executable(path_str: str | None) -> str | None:
    if not path_str:
        return None
    raw = path_str.strip()
    if not raw:
        return None
    expanded = os.path.expanduser(raw)
    if os.path.sep not in expanded and (os.path.altsep is None or os.path.altsep not in expanded):
        return shutil.which(expanded)
    if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        return expanded
    return None


def _probe_ffmpeg_filters(ffmpeg_bin: str) -> dict[str, bool]:
    filters: dict[str, bool] = {"subtitles": False, "drawtext": False, "hstack": False}
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        txt = proc.stdout or ""
        for name in filters:
            filters[name] = bool(re.search(rf"\b{name}\b", txt))
    except Exception:
        pass
    return filters


def _ffmpeg_capability_score(filters: dict[str, bool]) -> int:
    return int(bool(filters.get("subtitles"))) * 2 + int(bool(filters.get("drawtext"))) * 2 + int(bool(filters.get("hstack")))


def _resolve_ffprobe_for(ffmpeg_path: str | None) -> str | None:
    env_ffprobe = _is_executable(os.environ.get("FFPROBE_BIN"))
    if env_ffprobe:
        return env_ffprobe
    if ffmpeg_path:
        sibling = str(Path(ffmpeg_path).with_name("ffprobe"))
        resolved_sibling = _is_executable(sibling)
        if resolved_sibling:
            return resolved_sibling
    return shutil.which("ffprobe")


def resolve_ffmpeg_binaries() -> dict[str, Any]:
    empty_filters = {"subtitles": False, "drawtext": False, "hstack": False}
    env_ffmpeg = _is_executable(os.environ.get("FFMPEG_BIN"))
    if env_ffmpeg:
        return {
            "ffmpeg_path": env_ffmpeg,
            "ffprobe_path": _resolve_ffprobe_for(env_ffmpeg),
            "filters": _probe_ffmpeg_filters(env_ffmpeg),
            "source": "env",
        }

    chosen_path: str | None = None
    chosen_filters: dict[str, bool] = dict(empty_filters)
    chosen_source: str | None = None
    chosen_score = -1
    seen_real: set[str] = set()

    path_ffmpeg = shutil.which("ffmpeg")
    if path_ffmpeg:
        seen_real.add(os.path.realpath(path_ffmpeg))
        path_filters = _probe_ffmpeg_filters(path_ffmpeg)
        chosen_path = path_ffmpeg
        chosen_filters = path_filters
        chosen_source = "path"
        chosen_score = _ffmpeg_capability_score(path_filters)
        if path_filters.get("subtitles") and path_filters.get("drawtext"):
            return {
                "ffmpeg_path": chosen_path,
                "ffprobe_path": _resolve_ffprobe_for(chosen_path),
                "filters": chosen_filters,
                "source": chosen_source,
            }

    for cand in _HOMEBREW_FFMPEG_FULL_CANDIDATES:
        resolved = _is_executable(cand)
        if not resolved:
            continue
        real = os.path.realpath(resolved)
        if real in seen_real:
            continue
        seen_real.add(real)
        cand_filters = _probe_ffmpeg_filters(resolved)
        cand_score = _ffmpeg_capability_score(cand_filters)
        if chosen_path is None or cand_score > chosen_score:
            chosen_path = resolved
            chosen_filters = cand_filters
            chosen_source = "homebrew-ffmpeg-full"
            chosen_score = cand_score

    return {
        "ffmpeg_path": chosen_path,
        "ffprobe_path": _resolve_ffprobe_for(chosen_path),
        "filters": chosen_filters,
        "source": chosen_source,
    }


def check_ffmpeg_capabilities() -> dict[str, Any]:
    resolved = resolve_ffmpeg_binaries()
    cjk_font = find_cjk_font()
    return {
        "ffmpeg": bool(resolved["ffmpeg_path"]),
        "ffprobe": bool(resolved["ffprobe_path"]),
        "ffmpeg_path": resolved["ffmpeg_path"],
        "ffprobe_path": resolved["ffprobe_path"],
        "source": resolved["source"],
        "filters": resolved["filters"],
        "cjk_font": str(cjk_font) if cjk_font else None,
    }


def find_cjk_font(explicit_font: str | None = None) -> Path | None:
    if explicit_font:
        p = Path(explicit_font).expanduser()
        return p if p.is_file() else None
    for cand in _COMMON_CJK_FONTS:
        p = Path(cand)
        if p.is_file():
            return p
    return None


def probe_media(path: Path, *, require_duration: bool = True) -> dict[str, Any]:
    if not path.is_file():
        raise RuntimeError(f"Media file not found: {path}")
    ffprobe_bin = resolve_ffmpeg_binaries()["ffprobe_path"]
    if not ffprobe_bin:
        raise RuntimeError("ffprobe not found (checked FFPROBE_BIN, PATH, and Homebrew ffmpeg-full).")
    proc = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {(proc.stderr or '').strip()[:300]}")
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid ffprobe output for {path.name}") from exc
    streams = info.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        raise RuntimeError(f"No valid video stream in {path.name}")
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    has_subtitles = any(s.get("codec_type") == "subtitle" for s in streams)
    duration = float(info.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    if require_duration and duration <= 0.0:
        raise RuntimeError(f"Invalid video duration ({duration}s) in {path.name}")
    return {
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "duration": round(duration, 3),
        "video_codec": v_stream.get("codec_name") or "",
        "audio_codec": (a_stream.get("codec_name") or "") if a_stream else None,
        "has_audio": a_stream is not None,
        "has_subtitles": has_subtitles,
        "size_bytes": path.stat().st_size,
    }


def _stamp_label_pillow(img_path: Path, label: str) -> bool:
    """Fallback label burner using Pillow when FFmpeg drawtext is unavailable."""
    safe = _CTRL_RE.sub("", str(label or "")).strip()
    if not safe or not img_path.is_file():
        return False
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    try:
        with Image.open(img_path) as im:
            rgba = im.convert("RGBA")
            overlay = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            font_path = find_cjk_font()
            font: Any
            try:
                font = ImageFont.truetype(str(font_path), 16) if font_path else ImageFont.load_default()
            except Exception:
                font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), safe, font=font)
            tw = max(1, bbox[2] - bbox[0])
            th = max(1, bbox[3] - bbox[1])
            pad_x, pad_y = 6, 4
            draw.rectangle(
                (6, 6, 6 + tw + pad_x * 2, 6 + th + pad_y * 2),
                fill=(0, 0, 0, 175),
            )
            draw.text((6 + pad_x, 6 + pad_y - bbox[1]), safe, fill=(255, 255, 255, 255), font=font)
            composed = Image.alpha_composite(rgba, overlay)
            if img_path.suffix.lower() in (".jpg", ".jpeg"):
                composed.convert("RGB").save(img_path, quality=92)
            else:
                composed.save(img_path)
        return True
    except Exception:
        return False


def _extract_scaled_frame(
    video_path: Path,
    timestamp: float,
    out_png: Path,
    *,
    box_w: int,
    box_h: int,
    label: str = "",
    use_drawtext: bool = False,
    ffmpeg_bin: str | None = None,
) -> None:
    resolved_ffmpeg = ffmpeg_bin or resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not resolved_ffmpeg:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")
    vf = (
        f"scale={box_w}:{box_h}:force_original_aspect_ratio=decrease,"
        f"pad={box_w}:{box_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    if use_drawtext and label:
        safe_label = re.sub(r"[^A-Za-z0-9_.:\- ]+", "_", label)
        vf += f",drawtext=text='{safe_label}':x=8:y=8:fontsize=18:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=4"

    proc = subprocess.run(
        [
            resolved_ffmpeg,
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, timestamp):.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            vf,
            str(out_png),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0 or not out_png.is_file() or out_png.stat().st_size == 0:
        if use_drawtext and label:
            # Graceful fallback without drawtext (e.g. missing fontconfig)
            _extract_scaled_frame(
                video_path,
                timestamp,
                out_png,
                box_w=box_w,
                box_h=box_h,
                label=label,
                use_drawtext=False,
                ffmpeg_bin=resolved_ffmpeg,
            )
            return
        raise RuntimeError(f"Failed to extract frame at {timestamp:.3f}s: {(proc.stderr or '').strip()[:300]}")
    if label and not use_drawtext:
        _stamp_label_pillow(out_png, label)


def build_contact_sheet(
    video_path: Path,
    out_png: Path,
    *,
    trim_start: float = 0.0,
    trim_end: float | None = None,
    box_size: int = 360,
    dense_interval_sec: float | None = None,
) -> dict[str, Any]:
    """
    Build a 5-panel semantic Contact Sheet ([raw_head, cut_head, cut_mid, cut_tail, raw_tail],
    merging duplicate rounded timestamps), or a dense multi-row timestamped grid when
    dense_interval_sec is provided.
    """
    meta = probe_media(video_path)
    dur = float(meta["duration"])
    safe_tail = max(0.0, dur - 0.05)
    eff_start = min(max(0.0, float(trim_start)), safe_tail)
    eff_end = min(float(trim_end), dur) if trim_end is not None else dur
    eff_end = max(eff_start, eff_end)
    cut_tail = max(eff_start, min(safe_tail, eff_end - 0.05))
    cut_mid = (eff_start + cut_tail) / 2.0

    duplicated = False
    effective_interval_sec: float | None = None
    if dense_interval_sec is not None:
        raw_interval = float(dense_interval_sec)
        if raw_interval <= 0:
            raise ValueError("--dense interval must be a positive number > 0.")
        step = max(0.2, min(2.0, raw_interval))
        max_panels = 24
        span = max(0.0, cut_tail - eff_start)
        if span <= 1e-6:
            panels = [(f"{eff_start:.2f}s", eff_start)]
            effective_interval_sec = step
        else:
            raw_samples: list[tuple[str, float]] = []
            t = eff_start
            while t <= cut_tail + 1e-6 and len(raw_samples) <= max_panels:
                clamped = min(t, safe_tail)
                raw_samples.append((f"{clamped:.2f}s", clamped))
                t += step
            if raw_samples and abs(raw_samples[-1][1] - cut_tail) > 0.05:
                raw_samples.append((f"{cut_tail:.2f}s", cut_tail))
            if len(raw_samples) <= max_panels:
                panels = raw_samples
                effective_interval_sec = step
            else:
                effective_interval_sec = span / float(max_panels - 1)
                panels = []
                for idx in range(max_panels - 1):
                    ts = min(eff_start + idx * effective_interval_sec, safe_tail)
                    panels.append((f"{ts:.2f}s", ts))
                panels.append((f"{cut_tail:.2f}s", cut_tail))
    else:
        raw_panels = [
            ("raw_head", min(0.05, safe_tail)),
            ("cut_head", eff_start),
            ("cut_mid", cut_mid),
            ("cut_tail", cut_tail),
            ("raw_tail", safe_tail),
        ]
        # Merge duplicate timestamps so identical frames aren't repeated side-by-side
        merged: list[tuple[str, float]] = []
        seen_idx: dict[float, int] = {}
        for name, ts in raw_panels:
            key = round(ts, 3)
            if key in seen_idx:
                duplicated = True
                idx_existing = seen_idx[key]
                prev_name, prev_ts = merged[idx_existing]
                merged[idx_existing] = (f"{prev_name}+{name}", prev_ts)
            else:
                seen_idx[key] = len(merged)
                merged.append((name, ts))
        panels = merged

    caps = check_ffmpeg_capabilities()
    ffmpeg_bin = caps.get("ffmpeg_path")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")
    use_dt = bool(caps["filters"].get("drawtext"))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_png.parent / f".{out_png.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.png"
    try:
        with tempfile.TemporaryDirectory(prefix="studio_cs_") as td:
            tmp_dir = Path(td)
            frame_files: list[Path] = []
            for idx, (name, ts) in enumerate(panels):
                fp = tmp_dir / f"p{idx}.png"
                lbl = name if dense_interval_sec is not None else f"{name} {ts:.2f}s"
                _extract_scaled_frame(
                    video_path,
                    ts,
                    fp,
                    box_w=box_size,
                    box_h=box_size,
                    label=lbl,
                    use_drawtext=use_dt,
                    ffmpeg_bin=ffmpeg_bin,
                )
                frame_files.append(fp)

            if dense_interval_sec is not None and len(frame_files) > 4:
                cols = 4
                rows = (len(frame_files) + cols - 1) // cols
                cmd = [ffmpeg_bin, "-y", "-v", "error"]
                for fp in frame_files:
                    cmd.extend(["-i", str(fp)])
                chains: list[str] = []
                row_tags: list[str] = []
                for r in range(rows):
                    chunk = [f"[{i}:v]" for i in range(r * cols, min(len(frame_files), (r + 1) * cols))]
                    while len(chunk) < cols:
                        pad_tag = f"[pad_{r}_{len(chunk)}]"
                        chains.append(f"color=c=0x16161a:s={box_size}x{box_size}:d=1{pad_tag}")
                        chunk.append(pad_tag)
                    rtag = f"[r{r}]"
                    chains.append(f"{''.join(chunk)}hstack=inputs={cols}{rtag}")
                    row_tags.append(rtag)
                chains.append(f"{''.join(row_tags)}vstack=inputs={rows}[outv]")
                cmd.extend(["-filter_complex", ";".join(chains), "-map", "[outv]", "-frames:v", "1", str(tmp_out)])
            elif len(frame_files) == 1:
                cmd = [ffmpeg_bin, "-y", "-v", "error", "-i", str(frame_files[0]), str(tmp_out)]
            else:
                cmd = [ffmpeg_bin, "-y", "-v", "error"]
                for fp in frame_files:
                    cmd.extend(["-i", str(fp)])
                cmd.extend(["-filter_complex", f"hstack=inputs={len(frame_files)}", str(tmp_out)])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
                raise RuntimeError(f"Failed to stitch contact sheet: {(proc.stderr or '').strip()[:300]}")
            os.replace(tmp_out, out_png)
    except Exception:
        tmp_out.unlink(missing_ok=True)
        raise

    return {
        "out_png": str(out_png),
        "mime_type": "image/png",
        "media": meta,
        "panels": [{"name": n, "timestamp_sec": round(t, 3)} for n, t in panels],
        "duplicated_panels": duplicated,
        "drawtext_enabled": use_dt,
        "dense_interval_sec": dense_interval_sec,
        "effective_interval_sec": (
            round(effective_interval_sec, 3) if effective_interval_sec is not None else None
        ),
    }


def build_seam_sheet(
    prev_video: Path,
    next_video: Path,
    out_png: Path,
    *,
    prev_trim_end: float | None = None,
    next_trim_start: float = 0.0,
    box_size: int = 480,
) -> dict[str, Any]:
    """Build side-by-side seam comparison PNG: prev trimmed tail vs next trimmed head."""
    prev_meta = probe_media(prev_video)
    next_meta = probe_media(next_video)
    prev_dur = float(prev_meta["duration"])
    next_dur = float(next_meta["duration"])
    prev_safe_tail = max(0.0, prev_dur - 0.05)
    prev_end = min(float(prev_trim_end), prev_dur) if prev_trim_end is not None else prev_dur
    prev_ts = max(0.0, min(prev_safe_tail, prev_end - 0.05))
    next_ts = max(0.0, min(max(0.0, next_dur - 0.05), float(next_trim_start)))

    caps = check_ffmpeg_capabilities()
    ffmpeg_bin = caps.get("ffmpeg_path")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")
    use_dt = bool(caps["filters"].get("drawtext"))

    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_png.parent / f".{out_png.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.png"
    with tempfile.TemporaryDirectory(prefix="studio_seam_") as td:
        tmp_dir = Path(td)
        p_left = tmp_dir / "left.png"
        p_right = tmp_dir / "right.png"
        _extract_scaled_frame(
            prev_video, prev_ts, p_left, box_w=box_size, box_h=box_size, label=f"PREV tail {prev_ts:.2f}s", use_drawtext=use_dt, ffmpeg_bin=ffmpeg_bin
        )
        _extract_scaled_frame(
            next_video, next_ts, p_right, box_w=box_size, box_h=box_size, label=f"NEXT head {next_ts:.2f}s", use_drawtext=use_dt, ffmpeg_bin=ffmpeg_bin
        )
        proc = subprocess.run(
            [ffmpeg_bin, "-y", "-v", "error", "-i", str(p_left), "-i", str(p_right), "-filter_complex", "hstack=inputs=2", str(tmp_out)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            tmp_out.unlink(missing_ok=True)
            raise RuntimeError(f"Failed to stitch seam sheet: {(proc.stderr or '').strip()[:300]}")
        os.replace(tmp_out, out_png)

    return {
        "out_png": str(out_png),
        "prev_timestamp_sec": round(prev_ts, 3),
        "next_timestamp_sec": round(next_ts, 3),
    }


def _fmt_srt_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def _sanitize_srt_text(text: str) -> str:
    s = _CTRL_RE.sub("", text or "")
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    s = s.replace("-->", "—")
    s = _ASS_BRACE_RE.sub("", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def generate_srt(
    clips_manifest: list[dict[str, Any]],
    out_srt: Path,
    *,
    fallback_dialogue_by_shot: dict[str, str] | None = None,
    total_reel_ms: int | None = None,
) -> dict[str, Any]:
    """
    Generate UTF-8 SRT using integer milliseconds strictly from clips_manifest.
    Supports v0.5.1 cross-shot rendered_speech_* cues without clamping to shot_end_ms,
    and enforces strict non-overlapping adjacency clamping across all sorted cues.
    """
    cursor_ms = 0
    max_manifest_end_ms = 0
    used_manifest_timings = True
    fallback_dialogue_by_shot = fallback_dialogue_by_shot or {}
    candidates: list[dict[str, Any]] = []

    for orig_idx, entry in enumerate(clips_manifest):
        raw_os = entry.get("output_start_ms")
        raw_oe = entry.get("output_end_ms")
        if (
            isinstance(raw_os, (int, float))
            and not isinstance(raw_os, bool)
            and isinstance(raw_oe, (int, float))
            and not isinstance(raw_oe, bool)
            and raw_os >= 0
            and raw_oe >= raw_os
        ):
            start_ms = round(raw_os)
            end_ms = round(raw_oe)
            seg_ms = max(0, end_ms - start_ms)
            cursor_ms = end_ms
        else:
            used_manifest_timings = False
            try:
                raw_ts = float(entry.get("effective_trim_start_sec", entry.get("trim_start_sec") or 0.0))
            except (TypeError, ValueError):
                raw_ts = 0.0
            raw_te_val = entry.get("effective_trim_end_sec", entry.get("trim_end_sec"))
            if raw_te_val is None:
                raw_te_val = entry.get("source_duration_sec") or entry.get("duration") or 5.0
            try:
                raw_te = float(raw_te_val)
            except (TypeError, ValueError):
                raw_te = raw_ts
            ts = raw_ts if math.isfinite(raw_ts) and raw_ts >= 0.0 else 0.0
            te = raw_te if math.isfinite(raw_te) and raw_te > ts else ts
            seg_ms = max(0, round((te - ts) * 1000))
            start_ms = cursor_ms
            end_ms = cursor_ms + seg_ms
            cursor_ms = end_ms

        if end_ms > max_manifest_end_ms:
            max_manifest_end_ms = end_ms

        raw_dialogue = entry.get("dialogue_text")
        if raw_dialogue is None:
            raw_dialogue = fallback_dialogue_by_shot.get(str(entry.get("shot_id") or ""), "")
        dialogue = _sanitize_srt_text(str(raw_dialogue or ""))
        if not dialogue or seg_ms <= 0:
            continue
        post_reason = str(entry.get("dialogue_post_reason") or "").strip()
        if post_reason in ("dialogue_trimmed_out", "no_audio_stream"):
            continue

        r_start = entry.get("rendered_speech_start_ms")
        r_end = entry.get("rendered_speech_end_ms")
        sp_start = entry.get("speech_start_ms")
        sp_end = entry.get("speech_end_ms")

        if (
            isinstance(r_start, int)
            and not isinstance(r_start, bool)
            and isinstance(r_end, int)
            and not isinstance(r_end, bool)
            and r_end > r_start
        ):
            # Exact 0ms alignment with studio_shared.audio_post.build_srt_from_manifest (mov_text)
            cue_start = max(0, r_start)
            cue_end = r_end
            candidates.append(
                {
                    "cue_start": cue_start,
                    "cue_end": cue_end,
                    "dialogue": dialogue,
                    "kind": "rendered",
                    "orig_idx": orig_idx,
                }
            )
        elif (
            isinstance(sp_start, int)
            and not isinstance(sp_start, bool)
            and isinstance(sp_end, int)
            and not isinstance(sp_end, bool)
            and sp_end > sp_start
            and sp_end > start_ms
            and sp_start < end_ms
        ):
            # Exact 0ms alignment with studio_shared.audio_post.build_srt_from_manifest (mov_text)
            cue_start = max(start_ms, min(end_ms, sp_start))
            cue_end = max(start_ms, min(end_ms, sp_end))
            min_dur = min(600, seg_ms)
            if cue_end - cue_start < min_dur:
                cue_end = min(end_ms, cue_start + min_dur)
                if cue_end - cue_start < min_dur:
                    cue_start = max(start_ms, cue_end - min_dur)
            candidates.append(
                {
                    "cue_start": cue_start,
                    "cue_end": cue_end,
                    "dialogue": dialogue,
                    "kind": "vad",
                    "orig_idx": orig_idx,
                }
            )
        elif seg_ms < 350:
            candidates.append(
                {
                    "cue_start": start_ms,
                    "cue_end": end_ms,
                    "dialogue": dialogue,
                    "kind": "manifest",
                    "orig_idx": orig_idx,
                }
            )
        else:
            cue_start = start_ms + 200
            cue_end = end_ms - 150
            if cue_end <= cue_start:
                cue_start = start_ms
                cue_end = end_ms
            candidates.append(
                {
                    "cue_start": cue_start,
                    "cue_end": cue_end,
                    "dialogue": dialogue,
                    "kind": "manifest",
                    "orig_idx": orig_idx,
                }
            )

    if isinstance(total_reel_ms, int) and not isinstance(total_reel_ms, bool) and total_reel_ms >= 0:
        reel_limit_ms: int | None = total_reel_ms
    elif max_manifest_end_ms > 0:
        reel_limit_ms = max_manifest_end_ms
    else:
        reel_limit_ms = None

    valid_cues: list[dict[str, Any]] = []
    for cand in candidates:
        c_start = int(cand["cue_start"])
        c_end = int(cand["cue_end"])
        if cand["kind"] == "rendered" and reel_limit_ms is not None:
            c_end = min(c_end, reel_limit_ms)
        if c_end > c_start:
            valid_cues.append({**cand, "cue_start": c_start, "cue_end": c_end})

    valid_cues.sort(key=lambda c: (c["cue_start"], c["cue_end"], c["orig_idx"]))

    # Hard adjacency clamp: cue_end <= next_cue_start (40ms gap & 200ms min duration are soft only)
    cues: list[str] = []
    vad_cue_count = 0
    manifest_cue_count = 0
    for i, cand in enumerate(valid_cues):
        c_start = cand["cue_start"]
        c_end = cand["cue_end"]
        if i + 1 < len(valid_cues):
            next_start = valid_cues[i + 1]["cue_start"]
            if c_end > next_start - 40:
                soft_end = next_start - 40
                c_end = min(next_start, max(soft_end, min(c_end, c_start + 200)))
        if c_end <= c_start:
            continue
        if cand["kind"] in ("rendered", "vad"):
            vad_cue_count += 1
        else:
            manifest_cue_count += 1
        cues.append(f"{len(cues) + 1}\n{_fmt_srt_time(c_start)} --> {_fmt_srt_time(c_end)}\n{cand['dialogue']}")

    out_srt.parent.mkdir(parents=True, exist_ok=True)
    tmp_srt = out_srt.with_suffix(".tmp.srt")
    tmp_srt.write_text("\n\n".join(cues) + ("\n" if cues else ""), encoding="utf-8")
    os.replace(tmp_srt, out_srt)

    if vad_cue_count > 0 and manifest_cue_count == 0:
        timing_source = "vad_speech"
    elif vad_cue_count > 0 and manifest_cue_count > 0:
        timing_source = "mixed"
    else:
        timing_source = "manifest" if used_manifest_timings else "estimated"

    return {
        "out_srt": str(out_srt),
        "cue_count": len(cues),
        "total_ms": cursor_ms,
        "timing_source": timing_source,
    }


def mux_soft_subtitles(
    input_mp4: Path,
    srt_path: Path,
    out_mp4: Path,
) -> dict[str, Any]:
    """
    Mux UTF-8 SRT subtitles into MP4 as a mov_text track (zero FFmpeg filter dependency).
    Skips cleanly if the SRT file is empty.
    """
    if not srt_path.is_file():
        raise RuntimeError(f"SRT file not found: {srt_path}")
    if not srt_path.read_text(encoding="utf-8").strip():
        return {"out_mp4": None, "skipped": True, "reason": "empty_srt"}

    ffmpeg_bin = resolve_ffmpeg_binaries()["ffmpeg_path"]
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")

    src_meta = probe_media(input_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="studio_softsub_") as td:
        work = Path(td)
        shutil.copy2(input_mp4, work / "input.mp4")
        shutil.copy2(srt_path, work / "subtitles.srt")

        cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-i",
            "input.mp4",
            "-i",
            "subtitles.srt",
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-map",
            "1:0",
            "-c:v",
            "copy",
            "-c:a",
            "copy",
            "-c:s",
            "mov_text",
            "-metadata:s:s:0",
            "language=zho",
            "-movflags",
            "+faststart",
            "output.mp4",
        ]
        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=180)
        out_tmp = work / "output.mp4"
        if proc.returncode != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
            raise RuntimeError(f"Soft subtitle muxing failed: {(proc.stderr or '').strip()[:400]}")

        out_meta = probe_media(out_tmp)
        if src_meta["has_audio"] and not out_meta["has_audio"]:
            raise RuntimeError("Soft-subtitled output lost audio track; aborting publish.")
        if abs(out_meta["duration"] - src_meta["duration"]) > 0.5:
            raise RuntimeError(
                f"Soft-subtitled output duration drifted ({out_meta['duration']}s vs {src_meta['duration']}s)."
            )
        if not out_meta.get("has_subtitles"):
            raise RuntimeError("Soft-subtitled output missing subtitle stream; aborting publish.")

        stage = out_mp4.with_suffix(".tmp.mp4")
        shutil.copy2(out_tmp, stage)
        os.replace(stage, out_mp4)

    return {
        "out_mp4": str(out_mp4),
        "codec": "mov_text",
        "media": out_meta,
    }


def burn_subtitles(
    input_mp4: Path,
    srt_path: Path,
    out_mp4: Path,
    *,
    font_path: str | None = None,
) -> dict[str, Any]:
    """
    Burn UTF-8 SRT subtitles using an isolated temp cwd with safe relative filenames (shell=False).
    Refuses to report success if subtitles filter or CJK font is missing.
    """
    caps = check_ffmpeg_capabilities()
    if not caps["filters"].get("subtitles"):
        raise RuntimeError(
            "FFmpeg 'subtitles' filter (libass) is not available on this host "
            "(checked PATH and Homebrew ffmpeg-full). Bare MP4 and SRT are already saved. "
            "On macOS run 'brew install ffmpeg-full' (auto-detected by studio CLI), "
            "or use --soft-subtitles for zero-filter MP4 soft subtitles."
        )

    resolved_font = find_cjk_font(font_path)
    if not resolved_font:
        raise RuntimeError(
            "No CJK font found for subtitle burn-in. SRT was saved; pass --font /path/to/font.ttc to burn."
        )

    if not srt_path.is_file():
        raise RuntimeError(f"SRT file not found: {srt_path}")
    if not srt_path.read_text(encoding="utf-8").strip():
        return {"out_mp4": None, "skipped": True, "reason": "empty_srt", "font": str(resolved_font)}

    ffmpeg_bin = caps.get("ffmpeg_path")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg not found (checked FFMPEG_BIN, PATH, and Homebrew ffmpeg-full).")

    src_meta = probe_media(input_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="studio_burn_") as td:
        work = Path(td)
        shutil.copy2(input_mp4, work / "input.mp4")
        shutil.copy2(srt_path, work / "subtitles.srt")
        fonts_dir = work / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resolved_font, fonts_dir / resolved_font.name)

        vf = "subtitles=subtitles.srt:fontsdir=fonts:force_style='FontSize=20,Outline=2,Shadow=1,MarginV=24'"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-i",
            "input.mp4",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            "output.mp4",
        ]
        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=300)
        out_tmp = work / "output.mp4"
        if proc.returncode != 0 or not out_tmp.is_file() or out_tmp.stat().st_size == 0:
            raise RuntimeError(f"Subtitle burn-in failed: {(proc.stderr or '').strip()[:400]}")

        out_meta = probe_media(out_tmp)
        if src_meta["has_audio"] and not out_meta["has_audio"]:
            raise RuntimeError("Burned output lost audio track; aborting publish.")
        if abs(out_meta["duration"] - src_meta["duration"]) > 0.5:
            raise RuntimeError(
                f"Burned output duration drifted ({out_meta['duration']}s vs {src_meta['duration']}s)."
            )

        stage = out_mp4.with_suffix(".tmp.mp4")
        shutil.copy2(out_tmp, stage)
        os.replace(stage, out_mp4)

    return {
        "out_mp4": str(out_mp4),
        "font": str(resolved_font),
        "media": out_meta,
    }


def read_image_dimensions(path: Path) -> tuple[int | None, int | None]:
    """Read (width, height) from PNG, JPEG, or WebP headers using stdlib only."""
    import struct

    try:
        data = path.read_bytes()
    except OSError:
        return None, None
    n = len(data)
    if n < 16:
        return None, None

    # PNG IHDR
    if data[:8] == b"\x89PNG\r\n\x1a\n" and n >= 24 and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)

    # JPEG SOF markers
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return int(w), int(h)
                break
            i += seg_len
        return None, None

    # WebP RIFF container (VP8 / VP8L / VP8X)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and n >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and n >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return w, h
        if chunk == b"VP8L" and n >= 25 and data[20] == 0x2F:
            b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return w, h
        if chunk == b"VP8 " and n >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", data[26:30])
            return int(w & 0x3FFF), int(h & 0x3FFF)

    return None, None


def _escape_drawtext(text: str) -> str:
    safe = _CTRL_RE.sub("", str(text or ""))
    for ch in ("\\", ":", "'", "%"):
        safe = safe.replace(ch, f"\\{ch}")
    return safe[:64]


def build_image_contact_sheet(
    labeled_images: list[tuple[str, Path]],
    out_path: Path,
    *,
    thumb_width: int = 360,
) -> Path | None:
    """Build a best-effort labeled JPEG grid from >=2 images using FFmpeg (returns None if unavailable)."""
    valid = [(lbl, p) for lbl, p in labeled_images if p.is_file()]
    if len(valid) < 2:
        return None
    resolved = resolve_ffmpeg_binaries()
    ffmpeg_bin = resolved.get("ffmpeg_path")
    if not ffmpeg_bin:
        return None
    filters = resolved.get("filters") or {}
    has_drawtext = bool(filters.get("drawtext"))
    font_path = find_cjk_font() if has_drawtext else None
    w = max(160, min(640, int(thumb_width)))
    cols = min(4, len(valid))
    rows = (len(valid) + cols - 1) // cols

    inputs: list[str] = []
    chains: list[str] = []
    cell_labels: list[str] = []
    cell_h = int(round(w * 4 / 3))
    for idx, (label, img_p) in enumerate(valid):
        inputs.extend(["-i", str(img_p)])
        parts = [
            f"scale={w}:{cell_h}:force_original_aspect_ratio=decrease",
            f"pad={w}:{cell_h}:(ow-iw)/2:(oh-ih)/2:color=0x16161a",
            "setsar=1",
        ]
        if has_drawtext:
            font_opt = f":fontfile='{_escape_drawtext(str(font_path))}'" if font_path else ""
            parts.append(
                f"drawtext=text='{_escape_drawtext(label)}'{font_opt}:fontsize=14:fontcolor=white"
                ":box=1:boxcolor=black@0.65:boxborderw=5:x=8:y=8"
            )
        out_lbl = f"c{idx}"
        chains.append(f"[{idx}:v]{','.join(parts)}[{out_lbl}]")
        cell_labels.append(f"[{out_lbl}]")

    if rows == 1:
        chains.append(f"{''.join(cell_labels)}hstack=inputs={len(valid)}[outv]")
    else:
        row_tags: list[str] = []
        for r in range(rows):
            chunk = cell_labels[r * cols : (r + 1) * cols]
            while len(chunk) < cols:
                pad_tag = f"[pad_{r}_{len(chunk)}]"
                chains.append(f"color=c=0x16161a:s={w}x{cell_h}:d=1{pad_tag}")
                chunk.append(pad_tag)
            rtag = f"[r{r}]"
            chains.append(f"{''.join(chunk)}hstack=inputs={cols}{rtag}")
            row_tags.append(rtag)
        chains.append(f"{''.join(row_tags)}vstack=inputs={rows}[outv]")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".tmp.jpg")
    cmd = [
        ffmpeg_bin,
        "-y",
        "-v",
        "error",
        *inputs,
        "-filter_complex",
        ";".join(chains),
        "-map",
        "[outv]",
        "-frames:v",
        "1",
        "-q:v",
        "4",
        str(tmp_out),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            tmp_out.unlink(missing_ok=True)
            return None
        if not has_drawtext:
            try:
                from PIL import Image, ImageDraw, ImageFont

                with Image.open(tmp_out) as im:
                    rgba = im.convert("RGBA")
                    overlay = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
                    draw = ImageDraw.Draw(overlay)
                    fp = find_cjk_font()
                    try:
                        font: Any = ImageFont.truetype(str(fp), 14) if fp else ImageFont.load_default()
                    except Exception:
                        font = ImageFont.load_default()
                    for idx, (label, _img_p) in enumerate(valid):
                        safe_lbl = _CTRL_RE.sub("", str(label or "")).strip()[:64]
                        if not safe_lbl:
                            continue
                        r_idx = idx // cols
                        c_idx = idx % cols
                        ox = c_idx * w + 8
                        oy = r_idx * cell_h + 8
                        bbox = draw.textbbox((0, 0), safe_lbl, font=font)
                        tw = max(1, bbox[2] - bbox[0])
                        th = max(1, bbox[3] - bbox[1])
                        draw.rectangle((ox, oy, ox + tw + 10, oy + th + 8), fill=(0, 0, 0, 175))
                        draw.text((ox + 5, oy + 4 - bbox[1]), safe_lbl, fill=(255, 255, 255, 255), font=font)
                    Image.alpha_composite(rgba, overlay).convert("RGB").save(tmp_out, quality=92)
            except Exception:
                pass
        os.replace(tmp_out, out_path)
        return out_path
    except Exception:
        tmp_out.unlink(missing_ok=True)
        return None
