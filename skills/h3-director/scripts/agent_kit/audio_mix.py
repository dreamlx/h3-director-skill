"""Offline, declarative audio post mixer for locked-picture Studio MP4 exports.

Security & contract guarantees (v0.4-B):
- Pure offline execution: media/cue/manifest paths MUST be relative and resolve
  strictly inside ``workdir`` (no ``..`` traversal, no absolute paths, no
  symlink escapes).
- FFmpeg runs via ``agent_kit.media_tools.resolve_ffmpeg_binaries()`` with
  explicit timeouts and ``-protocol_whitelist file,pipe``.
- ``output`` must end in ``.mp4``, must not alias any input file, and refuses to
  overwrite an existing file unless ``overwrite=True``.
- Single video stream MP4 only; atomic publish verifies encoded video stream
  SHA-256, packet-level (pts, dts, duration), video stream duration, and any
  soft-subtitle packet timeline before ``os.replace``.
- Plain BGM cue mixing runs standalone; L-cut requires exact ``run_id`` match
  (no fallback to ``shot_index``), local relative source file inside
  ``workdir``, source-clock ``raw_out``, and actual picture cut timing.
- Already-BGM-mixed base videos are rejected unless ``allow_bgm_overlay=True``.
- Pure silence cleanly bypasses EBU R128 ``loudnorm``.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from studio_shared.audio_post import compute_sentence_span, merge_source_segments

from .blueprint import BlueprintError, parse_bounded_yaml
from .media_tools import resolve_ffmpeg_binaries

MAX_CUE_BYTES = 262_144
PROBE_TIMEOUT_SEC = 30
HASH_TIMEOUT_SEC = 60
MEASURE_TIMEOUT_SEC = 180
RENDER_TIMEOUT_SEC = 300


class MixError(RuntimeError):
    """Raised for invalid input, boundary violation, or unsafe mix output."""


def _number(value: Any, name: str, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise MixError(f"{name} must be numeric, got boolean")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise MixError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(num):
        raise MixError(f"{name} must be finite, got {value!r}")
    return num


def _load_structured_file(path: Path, label: str) -> Any:
    if not path.is_file():
        raise MixError(f"{label} does not exist: {path}")
    with path.open("rb") as fh:
        raw = fh.read(MAX_CUE_BYTES + 1)
    if len(raw) > MAX_CUE_BYTES:
        raise MixError(f"{label} exceeds {MAX_CUE_BYTES} bytes: {path}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MixError(f"{label} must be valid UTF-8: {path}") from exc
    if path.suffix.lower() == ".json":
        def _no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            out: dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise MixError(f"duplicate JSON key {k!r} in {path}")
                out[k] = v
            return out
        try:
            return json.loads(text, object_pairs_hook=_no_dup)
        except json.JSONDecodeError as exc:
            raise MixError(f"invalid JSON in {label} {path}: {exc}") from exc
    try:
        return parse_bounded_yaml(text)
    except BlueprintError as exc:
        raise MixError(f"invalid YAML/JSON in {label} {path}: {exc}") from exc


def _resolve_path_in_workdir(
    raw_value: Any,
    workdir: Path,
    label: str,
    *,
    require_relative: bool = True,
    must_exist: bool = True,
) -> Path:
    if not raw_value or not isinstance(raw_value, (str, Path)):
        raise MixError(f"{label} must be a non-empty path string")
    raw_str = str(raw_value).strip()
    if not raw_str:
        raise MixError(f"{label} must be a non-empty path string")
    if "\x00" in raw_str:
        raise MixError(f"{label} contains NUL byte")
    if raw_str.startswith("~"):
        raise MixError(f"{label} must not use '~' expansion: {raw_str!r}")
    candidate = Path(raw_str)
    if require_relative and candidate.is_absolute():
        raise MixError(f"{label} must be a relative path inside workdir, got: {raw_str!r}")
    root = workdir.resolve()
    full = candidate if candidate.is_absolute() else (root / candidate)
    resolved = full.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise MixError(f"{label} escapes workdir boundary: {raw_str!r}") from exc
    if not must_exist:
        parent_resolved = full.parent.resolve()
        try:
            parent_resolved.relative_to(root)
        except ValueError as exc:
            raise MixError(f"{label} parent escapes workdir boundary: {raw_str!r}") from exc
        if full.is_symlink():
            target_resolved = full.resolve()
            try:
                target_resolved.relative_to(root)
            except ValueError as exc:
                raise MixError(f"{label} symlink target escapes workdir boundary: {raw_str!r}") from exc
    if must_exist and not resolved.is_file():
        raise MixError(f"{label} does not exist or is not a regular file: {raw_str!r}")
    return resolved


def _resolve_relative_inside_workdir(raw_value: Any, workdir: Path, label: str) -> Path:
    return _resolve_path_in_workdir(raw_value, workdir, label, require_relative=True, must_exist=True)


def _is_same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return a.resolve() == b.resolve()


def _ff(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _escape_expr(expr: str) -> str:
    return expr.replace("\\", "\\\\").replace(",", r"\,")


def _merge_intervals(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    ordered = sorted(intervals)
    merged: list[list[float]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [(s, e) for s, e in merged]


def _speech_interval(row: dict[str, Any]) -> tuple[float, float] | None:
    if row.get("speech_detected") is False:
        return None
    if row.get("speech_start_ms") is not None and row.get("speech_end_ms") is not None:
        s = _number(row["speech_start_ms"], "speech_start_ms")
        e = _number(row["speech_end_ms"], "speech_end_ms")
        assert s is not None and e is not None
        return (s / 1000.0, e / 1000.0) if e > s else None
    if row.get("start_sec") is not None and row.get("end_sec") is not None:
        s = _number(row["start_sec"], "start_sec")
        e = _number(row["end_sec"], "end_sec")
        assert s is not None and e is not None
        return (s, e) if e > s else None
    return None


def _extract_speech_rows(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        rows = raw.get("segments") or raw.get("items") or raw.get("speech") or []
    else:
        raise MixError("speech JSON must be a list or mapping")
    if not isinstance(rows, list):
        raise MixError("speech entries must be a list")
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            raise MixError(f"speech entry [{idx}] must be a mapping")
    return rows


def _extract_clips_manifest(raw: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if isinstance(raw, list):
        clips = raw
        meta: dict[str, Any] = {}
    elif isinstance(raw, dict):
        clips = raw.get("clips_manifest")
        if clips is None and isinstance(raw.get("clips"), list):
            clips = raw["clips"]
        meta = raw
    else:
        raise MixError("clips manifest must be a JSON/YAML object or list")
    if not isinstance(clips, list):
        raise MixError("clips manifest missing 'clips_manifest' list")
    for idx, row in enumerate(clips):
        if not isinstance(row, dict):
            raise MixError(f"clips_manifest[{idx}] must be a mapping")
    return clips, meta


def _has_existing_bgm(meta: dict[str, Any]) -> bool:
    audio_post = meta.get("audio_post")
    if isinstance(audio_post, dict) and bool(audio_post.get("bgm_applied")):
        return True
    return bool(meta.get("bgm_applied"))


def _speech_windows(speech_rows: Sequence[dict[str, Any]], cue: dict[str, Any]) -> list[tuple[float, float]]:
    windows: list[tuple[float, float]] = []
    for row in speech_rows:
        interval = _speech_interval(row)
        if interval is not None:
            windows.append(interval)
    if not windows:
        for row in cue.get("dialogue_windows_sec") or []:
            if not isinstance(row, dict):
                raise MixError("dialogue_windows_sec entries must be mappings")
            interval = _speech_interval(row)
            if interval is not None:
                windows.append(interval)
    return _merge_intervals(windows)


def duck_expression(
    windows: Sequence[tuple[float, float]],
    floor: float = 0.35,
    attack: float = 0.18,
    release: float = 0.18,
) -> str:
    if not 0 < floor <= 1:
        raise MixError("duck floor must be in (0, 1]")
    if attack < 0 or release < 0:
        raise MixError("duck attack/release must be >= 0")
    expr = "1"
    for start, end in windows:
        left = max(0.0, start - attack)
        right = end + release
        attack_expr = f"1-({1 - floor:.6f})*(t-{_ff(left)})/{_ff(attack)}" if attack else _ff(floor)
        release_expr = f"{floor:.6f}+({1 - floor:.6f})*(t-{_ff(end)})/{_ff(release)}" if release else "1"
        factor = (
            f"if(lt(t,{_ff(left)}),1,"
            f"if(lt(t,{_ff(start)}),{attack_expr},"
            f"if(lt(t,{_ff(end)}),{floor:.6f},"
            f"if(lt(t,{_ff(right)}),{release_expr},1))))"
        )
        expr = f"({expr})*({factor})"
    return _escape_expr(expr)


@dataclass(frozen=True)
class LCue:
    run_id: str
    path: Path
    source_start_sec: float
    timeline_start_sec: float
    duration_sec: float
    fade_out_sec: float
    gain_db: float


@dataclass
class MediaInfo:
    duration_sec: float
    video_duration_sec: float | None
    video_stream_count: int
    has_audio: bool
    has_subtitle: bool
    subtitle_stream_count: int = 0


def _require_bins() -> tuple[str, str]:
    bins = resolve_ffmpeg_binaries()
    ffmpeg_bin = bins.get("ffmpeg_path")
    ffprobe_bin = bins.get("ffprobe_path")
    if not ffmpeg_bin or not ffprobe_bin:
        raise MixError("ffmpeg and ffprobe are required for mix-audio (check PATH or FFMPEG_BIN/FFPROBE_BIN)")
    return str(ffmpeg_bin), str(ffprobe_bin)


def _probe_media(ffprobe_bin: str, path: Path) -> MediaInfo:
    cmd = [
        ffprobe_bin, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-show_streams", "-show_format", "-of", "json", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=PROBE_TIMEOUT_SEC)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MixError(f"ffprobe failed for {path}: {exc}") from exc
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MixError(f"ffprobe returned invalid JSON for {path}") from exc
    streams = data.get("streams") or []
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    s_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    has_subtitle = len(s_streams) > 0
    video_durations = [
        float(s["duration"])
        for s in v_streams
        if s.get("duration") is not None and _number(s["duration"], "video duration") is not None
    ]
    fmt_dur_raw = (data.get("format") or {}).get("duration")
    fmt_dur = _number(fmt_dur_raw, "format duration") if fmt_dur_raw is not None else None
    all_durs = video_durations or ([fmt_dur] if fmt_dur is not None and fmt_dur > 0 else [])
    if not all_durs:
        raise MixError(f"could not determine duration for {path}")
    return MediaInfo(
        duration_sec=max(all_durs),
        video_duration_sec=video_durations[0] if len(video_durations) == 1 else None,
        video_stream_count=len(v_streams),
        has_audio=has_audio,
        has_subtitle=has_subtitle,
        subtitle_stream_count=len(s_streams),
    )


def _video_stream_hash(ffmpeg_bin: str, path: Path) -> str:
    cmd = [
        ffmpeg_bin, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-i", str(path), "-map", "0:v:0", "-c", "copy",
        "-f", "hash", "-hash", "sha256", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=HASH_TIMEOUT_SEC)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MixError(f"could not hash video stream for {path}: {exc}") from exc
    m = re.search(r"SHA256=([0-9a-fA-F]{64})", proc.stdout)
    if not m:
        raise MixError(f"ffmpeg did not return SHA-256 stream hash for {path}")
    return m.group(1).lower()


def _packet_timeline(ffprobe_bin: str, path: Path, selector: str) -> list[tuple[Any, Any, Any]]:
    cmd = [
        ffprobe_bin, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", selector,
        "-show_entries", "packet=pts,dts,duration",
        "-of", "json", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=HASH_TIMEOUT_SEC)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise MixError(f"ffprobe packet inspection failed for {path} ({selector}): {exc}") from exc
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MixError(f"ffprobe packet JSON invalid for {path} ({selector})") from exc
    packets = data.get("packets") or []
    return [(p.get("pts"), p.get("dts"), p.get("duration")) for p in packets]


def _lcut_options(cue: dict[str, Any]) -> tuple[bool, float, float]:
    value = cue.get("l_cut", cue.get("lcut", {}))
    enabled = True
    handle = cue.get("l_cut_handle_sec", 0.35)
    fade_out = cue.get("l_cut_fade_out_sec", 0.12)
    if isinstance(value, bool):
        enabled = value
    elif isinstance(value, (int, float)):
        handle = value
    elif isinstance(value, dict):
        enabled = bool(value.get("enabled", True))
        handle = value.get("handle_sec", value.get("duration_sec", handle))
        fade_out = value.get("fade_out_sec", fade_out)
    elif value not in (None, ""):
        raise MixError("l_cut must be a mapping, number, or boolean")
    handle_f = _number(handle, "l_cut handle", default=0.35)
    fade_f = _number(fade_out, "l_cut fade_out", default=0.12)
    assert handle_f is not None and fade_f is not None
    if handle_f <= 0 or fade_f < 0:
        raise MixError("l_cut handle must be > 0 and fade_out must be >= 0")
    return enabled, handle_f, min(fade_f, handle_f)


def _derive_l_cues(
    clips: Sequence[dict[str, Any]],
    speech_rows: Sequence[dict[str, Any]],
    cue: dict[str, Any],
    *,
    workdir: Path,
    shot_sources: dict[str, str],
) -> tuple[list[LCue], list[str], list[Path]]:
    enabled, default_handle, default_fade = _lcut_options(cue)
    if not enabled:
        return [], [], []
    clips_by_instance_id: dict[str, dict[str, Any]] = {}
    clips_by_run_id: dict[str, list[dict[str, Any]]] = {}
    for r in clips:
        inst_id = str(r.get("clip_instance_id") or "").strip()
        if inst_id:
            clips_by_instance_id[inst_id] = r
        rid = str(r.get("run_id") or "").strip()
        if rid:
            clips_by_run_id.setdefault(rid, []).append(r)

    all_speech_intervals = sorted(
        iv for iv in (_speech_interval(r) for r in speech_rows) if iv is not None
    )
    output: list[LCue] = []
    warnings: list[str] = []
    source_paths: list[Path] = []

    for row in speech_rows:
        interval = _speech_interval(row)
        if interval is None:
            continue
        if row.get("l_cut") is False:
            continue
        explicit_lcut = row.get("l_cut_sec") is not None or row.get("l_cut") is True

        raw_out_val = row.get("raw_out", row.get("source_end_sec"))
        row_raw_segs = row.get("raw_speech_segments_sec")
        row_instance_id = str(row.get("clip_instance_id") or "").strip()
        run_id = str(row.get("run_id") or "").strip()
        if raw_out_val is None and not row_raw_segs and not explicit_lcut:
            # No source-clock tail metadata provided -> plain BGM mode skips L-cut safely
            continue

        # Strict clip_instance_id match when present; fallback to unique run_id only when absent.
        if row_instance_id:
            clip = clips_by_instance_id.get(row_instance_id)
            if clip is None:
                raise MixError(
                    f"L-cut clip_instance_id {row_instance_id!r} not found in clips_manifest"
                )
            clip_label = row_instance_id
            run_id = str(clip.get("run_id") or run_id).strip()
        else:
            if not run_id:
                raise MixError(
                    "L-cut requires exact clip_instance_id or run_id on speech row "
                    "(fallback to shot_index is forbidden)"
                )
            candidates = clips_by_run_id.get(run_id) or []
            if not candidates:
                raise MixError(f"L-cut run_id {run_id!r} not found in clips_manifest")
            if len(candidates) > 1:
                raise MixError(
                    f"L-cut run_id {run_id!r} appears {len(candidates)} times in clips_manifest; "
                    "provide clip_instance_id to disambiguate"
                )
            clip = candidates[0]
            clip_label = run_id

        # Refuse double-applying L-cut when the base manifest already applied one.
        if clip.get("l_cut_applied") is True:
            if explicit_lcut:
                raise MixError(
                    f"cannot double-apply L-cut for {clip_label}: base manifest already has l_cut_applied=true"
                )
            warnings.append(
                f"skipped L-cut for {clip_label}: base manifest already has l_cut_applied=true"
            )
            continue

        trim_start_f = _number(clip.get("effective_trim_start_sec", clip.get("trim_start_sec", 0.0)), "trim_start_sec", default=0.0)
        trim_end_f = _number(clip.get("effective_trim_end_sec", clip.get("trim_end_sec")), "trim_end_sec")
        assert trim_start_f is not None
        if trim_end_f is None:
            raise MixError(f"L-cut clip {clip_label!r} missing effective_trim_end_sec")

        derived_from_segments = False
        est_raw_dur = _number(clip.get("source_duration_sec"), "source_duration_sec")
        if raw_out_val is None:
            candidate_segs = row_raw_segs or clip.get("raw_speech_segments_sec")
            if candidate_segs:
                merged = merge_source_segments(candidate_segs)
                if merged:
                    raw_dur_val = (
                        float(est_raw_dur)
                        if est_raw_dur is not None and est_raw_dur > 0
                        else max(trim_end_f, merged[-1]["end_sec"] + 0.18)
                    )
                    span = compute_sentence_span(merged, trim_start_f, trim_end_f, raw_dur_val)
                    if span.desired_raw_end_sec is not None:
                        raw_out_val = span.desired_raw_end_sec
                        derived_from_segments = True
                    elif not explicit_lcut:
                        continue

        if raw_out_val is None:
            raise MixError(f"L-cut speech row for {clip_label!r} missing source-clock raw_out")
        raw_out_f = _number(raw_out_val, "raw_out")
        assert raw_out_f is not None

        if raw_out_f <= trim_end_f and not explicit_lcut:
            continue

        # Actual picture cut required (output_end_ms or output_start_ms)
        if clip.get("output_end_ms") is not None:
            out_end_ms = _number(clip["output_end_ms"], "output_end_ms")
            assert out_end_ms is not None
            timeline_cut = out_end_ms / 1000.0
        elif clip.get("output_start_ms") is not None:
            out_start_ms = _number(clip["output_start_ms"], "output_start_ms")
            assert out_start_ms is not None
            timeline_cut = out_start_ms / 1000.0 + (trim_end_f - trim_start_f)
        else:
            raise MixError(f"L-cut clip {clip_label!r} missing actual picture cut (output_end_ms/output_start_ms)")

        raw_src = shot_sources.get(row_instance_id or "") or shot_sources.get(run_id) or clip.get("source_path")
        if not raw_src:
            raise MixError(f"L-cut clip {clip_label!r} missing local source path (provide --shot-sources or relative source_path)")
        src_path = _resolve_relative_inside_workdir(raw_src, workdir, f"L-cut source ({clip_label})")

        handle = _number(row.get("l_cut_sec"), "l_cut_sec", default=default_handle)
        fade = _number(row.get("l_cut_fade_out_sec"), "l_cut_fade_out_sec", default=default_fade)
        gain_db = _number(row.get("l_cut_gain_db"), "l_cut_gain_db", default=0.0)
        assert handle is not None and fade is not None and gain_db is not None
        if handle <= 0 or fade < 0 or gain_db < -24.0 or gain_db > 12.0:
            raise MixError(f"invalid L-cut parameters for {clip_label!r}")
        if derived_from_segments:
            # compute_sentence_span already includes TAIL_PAD_SEC (0.18s); avoid double-adding handle
            tail_dur = raw_out_f - trim_end_f
            if est_raw_dur is not None and est_raw_dur > 0:
                tail_dur = min(tail_dur, max(0.0, float(est_raw_dur) - trim_end_f))
            if tail_dur <= 0.001:
                continue
        else:
            tail_dur = max(handle, raw_out_f - trim_end_f + handle)
        tail_end = timeline_cut + tail_dur

        # Skip by default if tail overlaps next dialogue interval
        overlap = any(
            (s > interval[0] + 1e-3 and s < tail_end - 1e-3)
            for s, _e in all_speech_intervals
        )
        if overlap:
            warnings.append(f"skipped L-cut for {clip_label}: tail [{timeline_cut:.3f}s..{tail_end:.3f}s] overlaps next dialogue")
            continue

        source_paths.append(src_path)
        output.append(LCue(clip_label, src_path, trim_end_f, timeline_cut, tail_dur, min(fade, tail_dur), gain_db))

    return output, warnings, source_paths


def _cue_entries(cue: dict[str, Any], workdir: Path) -> list[dict[str, Any]]:
    raw = cue.get("cues") or []
    if not isinstance(raw, list):
        raise MixError("audio cue 'cues' must be a list")
    entries: list[dict[str, Any]] = []
    for idx, row in enumerate(raw):
        if not isinstance(row, dict):
            raise MixError(f"audio cue entry [{idx}] must be a mapping")
        entry = dict(row)
        track = entry.get("track") or entry.get("source") or entry.get("path") or entry.get("file")
        if track is None:
            tracks = cue.get("bgm_tracks")
            if isinstance(tracks, list) and len(tracks) == len(raw):
                track = tracks[idx]
            else:
                track = cue.get("bgm_track")
        if track is None:
            raise MixError(f"BGM cue {entry.get('id', idx)!r} has no track")
        entry["_track_path"] = _resolve_relative_inside_workdir(track, workdir, f"BGM track ({entry.get('id', idx)})")
        entries.append(entry)
    return entries


@dataclass
class MixPlan:
    command_inputs: list[str]
    input_files: list[Path]
    filter_graph: str
    base_input_index: int
    output_duration_sec: float
    has_subtitle: bool
    lcut_count: int
    bgm_count: int
    warnings: list[str]


def build_plan(
    *,
    video: Path,
    clips_manifest_path: Path,
    speech_path: Path,
    cue_path: Path | None = None,
    shot_sources_path: Path | None = None,
    workdir: Path | None = None,
    allow_bgm_overlay: bool = False,
) -> MixPlan:
    ffmpeg_bin, ffprobe_bin = _require_bins()
    del ffmpeg_bin
    effective_workdir = (workdir or clips_manifest_path.parent).resolve()
    if not effective_workdir.is_dir():
        raise MixError(f"workdir does not exist: {effective_workdir}")
    video = _resolve_path_in_workdir(video, effective_workdir, "storyboard video", require_relative=False, must_exist=True)
    clips_manifest_path = _resolve_path_in_workdir(clips_manifest_path, effective_workdir, "clips_manifest", require_relative=False, must_exist=True)
    speech_path = _resolve_path_in_workdir(speech_path, effective_workdir, "speech JSON", require_relative=False, must_exist=True)
    if cue_path is not None:
        cue_path = _resolve_path_in_workdir(cue_path, effective_workdir, "audio_cue", require_relative=False, must_exist=True)
    if shot_sources_path is not None:
        shot_sources_path = _resolve_path_in_workdir(shot_sources_path, effective_workdir, "shot_sources", require_relative=False, must_exist=True)

    video_info = _probe_media(ffprobe_bin, video)
    if video_info.video_stream_count != 1:
        raise MixError(
            f"v0.4 mix-audio requires exactly 1 video stream, found {video_info.video_stream_count}"
        )

    clips_raw = _load_structured_file(clips_manifest_path, "clips_manifest")
    clips, manifest_meta = _extract_clips_manifest(clips_raw)
    if _has_existing_bgm(manifest_meta) and not allow_bgm_overlay:
        raise MixError(
            "clips_manifest indicates base video already has BGM mixed (bgm_applied=true); "
            "use an unmixed base reel or pass --allow-bgm-overlay explicitly"
        )

    speech_raw = _load_structured_file(speech_path, "speech")
    speech_rows = _extract_speech_rows(speech_raw)
    cue_raw = _load_structured_file(cue_path, "audio_cue") if cue_path is not None else {}
    if not isinstance(cue_raw, dict):
        raise MixError("audio cue root must be a mapping")

    shot_sources: dict[str, str] = {}
    if shot_sources_path is not None:
        ss_raw = _load_structured_file(shot_sources_path, "shot_sources")
        if not isinstance(ss_raw, dict):
            raise MixError("shot_sources must be a JSON/YAML object mapping run_id -> relative_path")
        for k, v in ss_raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise MixError("shot_sources entries must map string run_id to relative path string")
            shot_sources[k.strip()] = v.strip()

    lcuts, warnings, lcut_files = _derive_l_cues(
        clips, speech_rows, cue_raw, workdir=effective_workdir, shot_sources=shot_sources
    )
    bgm = _cue_entries(cue_raw, effective_workdir)
    duration = video_info.duration_sec

    for idx, entry in enumerate(bgm):
        t_info = _probe_media(ffprobe_bin, entry["_track_path"])
        if not t_info.has_audio:
            raise MixError(f"BGM track has no audio stream: {entry['_track_path']}")
        start = _number(entry.get("src_start_sec"), "src_start_sec", default=0.0) or 0.0
        cue_dur = _number(entry.get("duration_sec"), "duration_sec")
        tl_start = _number(entry.get("timeline_start_sec"), "timeline_start_sec", default=0.0) or 0.0
        if start < 0 or start >= t_info.duration_sec:
            raise MixError(f"BGM cue {entry.get('id', idx)!r} src_start_sec={start} out of range [0, {t_info.duration_sec:.3f})")
        if cue_dur is None or cue_dur <= 0:
            raise MixError(f"BGM cue {entry.get('id', idx)!r} needs duration_sec > 0")
        if start + cue_dur > t_info.duration_sec + 0.02:
            raise MixError(
                f"BGM cue {entry.get('id', idx)!r} exceeds track duration: "
                f"{start + cue_dur:.3f}s > {t_info.duration_sec:.3f}s"
            )
        if tl_start < 0 or tl_start + cue_dur > duration + 0.05:
            raise MixError(
                f"BGM cue {entry.get('id', idx)!r} exceeds video timeline: "
                f"[{tl_start:.3f}s..{tl_start + cue_dur:.3f}s] > {duration:.3f}s"
            )
        fade_in = _number(entry.get("fade_in_sec"), "fade_in_sec", default=0.0) or 0.0
        fade_out = _number(entry.get("fade_out_sec"), "fade_out_sec", default=0.0) or 0.0
        if fade_in < 0 or fade_out < 0 or fade_in + fade_out > cue_dur:
            raise MixError(f"invalid BGM fades in cue {entry.get('id', idx)!r}")

    for lcut in lcuts:
        s_info = _probe_media(ffprobe_bin, lcut.path)
        if not s_info.has_audio:
            raise MixError(f"L-cut source has no audio stream: {lcut.path}")
        if lcut.source_start_sec < 0 or lcut.source_start_sec + lcut.duration_sec > s_info.duration_sec + 0.02:
            raise MixError(
                f"L-cut source {lcut.run_id} shorter than requested tail: "
                f"needs {lcut.source_start_sec + lcut.duration_sec:.3f}s, has {s_info.duration_sec:.3f}s"
            )

    input_paths: list[str] = [str(video)]
    all_input_files: list[Path] = [video, clips_manifest_path, speech_path]
    if cue_path is not None:
        all_input_files.append(cue_path)
    if shot_sources_path is not None:
        all_input_files.append(shot_sources_path)
    all_input_files.extend(entry["_track_path"] for entry in bgm)
    all_input_files.extend(lcut_files)

    if video_info.has_audio:
        base_index = 0
    else:
        input_paths.append("anullsrc=r=48000:cl=stereo")
        base_index = 1
    for entry in bgm:
        input_paths.append(str(entry["_track_path"]))
    for lcut in lcuts:
        input_paths.append(str(lcut.path))

    filters: list[str] = [
        f"[{base_index}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"asetpts=PTS-STARTPTS,apad,atrim=duration={_ff(duration)}[base_raw]"
    ]
    if lcuts:
        replace_windows = [(lc.timeline_start_sec, lc.timeline_start_sec + lc.duration_sec) for lc in lcuts]
        base_expr = duck_expression(replace_windows, floor=0.05, attack=0.04, release=0.12)
        filters.append(f"[base_raw]volume={base_expr}:eval=frame[base]")
    else:
        filters.append("[base_raw]anull[base]")

    bgm_labels: list[str] = []
    first_extra_index = 1 if video_info.has_audio else 2
    for idx, entry in enumerate(bgm):
        input_idx = first_extra_index + idx
        start = _number(entry.get("src_start_sec"), "src_start_sec", default=0.0) or 0.0
        cue_dur = _number(entry.get("duration_sec"), "duration_sec")
        assert cue_dur is not None
        tl_start = _number(entry.get("timeline_start_sec"), "timeline_start_sec", default=0.0) or 0.0
        fade_in = _number(entry.get("fade_in_sec"), "fade_in_sec", default=0.0) or 0.0
        fade_out = _number(entry.get("fade_out_sec"), "fade_out_sec", default=0.0) or 0.0
        gain_db = _number(entry.get("gain_db"), "gain_db", default=0.0) or 0.0
        label = f"bgm{idx}"
        parts = [
            f"[{input_idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo",
            f"atrim=start={_ff(start)}:duration={_ff(cue_dur)},asetpts=PTS-STARTPTS",
        ]
        if fade_in:
            parts.append(f"afade=t=in:st=0:d={_ff(fade_in)}")
        if fade_out:
            parts.append(f"afade=t=out:st={_ff(cue_dur - fade_out)}:d={_ff(fade_out)}")
        if gain_db:
            parts.append(f"volume={_ff(10 ** (gain_db / 20.0))}")
        parts.append(
            f"asetpts=PTS+{_ff(max(0.0, tl_start))}/TB,"
            f"aresample=48000:async=1:first_pts=0:osf=fltp,"
            f"apad,atrim=duration={_ff(duration)}[{label}]"
        )
        filters.append(",".join(parts))
        bgm_labels.append(f"[{label}]")

    if bgm_labels:
        filters.append("".join(bgm_labels) + f"amix=inputs={len(bgm_labels)}:duration=longest:normalize=0[bgm_mix]")
        master = cue_raw.get("master") if isinstance(cue_raw.get("master"), dict) else {}
        floor = _number(master.get("duck_floor"), "duck_floor", default=0.35)
        attack = _number(master.get("duck_attack_sec"), "duck_attack_sec", default=0.18)
        release = _number(master.get("duck_release_sec"), "duck_release_sec", default=0.18)
        assert floor is not None and attack is not None and release is not None
        expr = duck_expression(_speech_windows(speech_rows, cue_raw), floor=floor, attack=attack, release=release)
        filters.append(f"[bgm_mix]volume={expr}:eval=frame[bgm_duck]")

    lcut_labels: list[str] = []
    lcut_base = first_extra_index + len(bgm)
    for idx, lc in enumerate(lcuts):
        input_idx = lcut_base + idx
        label = f"lcut{idx}"
        fade = min(lc.fade_out_sec, lc.duration_sec)
        parts = [
            f"[{input_idx}:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo",
            f"atrim=start={_ff(lc.source_start_sec)}:duration={_ff(lc.duration_sec)},asetpts=PTS-STARTPTS",
        ]
        if fade:
            parts.append(f"afade=t=out:st={_ff(lc.duration_sec - fade)}:d={_ff(fade)}")
        if lc.gain_db:
            parts.append(f"volume={_ff(10 ** (lc.gain_db / 20.0))}")
        parts.append(
            f"asetpts=PTS+{_ff(max(0.0, lc.timeline_start_sec))}/TB,"
            f"aresample=48000:async=1:first_pts=0:osf=fltp,"
            f"apad,atrim=duration={_ff(duration)}[{label}]"
        )
        filters.append(",".join(parts))
        lcut_labels.append(f"[{label}]")

    mix_labels = ["[base]"]
    if bgm_labels:
        mix_labels.append("[bgm_duck]")
    mix_labels.extend(lcut_labels)
    if len(mix_labels) == 1:
        filters.append("[base]anull[a_pre_norm]")
    else:
        filters.append("".join(mix_labels) + f"amix=inputs={len(mix_labels)}:duration=first:normalize=0[a_pre_norm]")
    filters.append("[a_pre_norm]aformat=sample_fmts=fltp:channel_layouts=stereo[a_mix]")

    return MixPlan(
        command_inputs=input_paths,
        input_files=all_input_files,
        filter_graph=";".join(filters),
        base_input_index=base_index,
        output_duration_sec=duration,
        has_subtitle=video_info.has_subtitle,
        lcut_count=len(lcuts),
        bgm_count=len(bgm),
        warnings=warnings,
    )


def _append_inputs(cmd: list[str], inputs: Sequence[str]) -> None:
    for idx, inp in enumerate(inputs):
        if idx == 1 and inp.startswith("anullsrc="):
            cmd.extend(["-f", "lavfi", "-i", inp])
        else:
            cmd.extend(["-protocol_whitelist", "file,pipe", "-i", inp])


def _loudnorm_measure(ffmpeg_bin: str, plan: MixPlan) -> dict[str, float] | None:
    """Return measured EBU R128 stats, or None when input is pure silence (bypass loudnorm)."""
    graph = plan.filter_graph + ";[a_mix]loudnorm=I=-20:TP=-1.5:LRA=11:print_format=json[a_norm]"
    cmd = [ffmpeg_bin, "-hide_banner", "-nostats", "-v", "info"]
    _append_inputs(cmd, plan.command_inputs)
    cmd.extend(["-filter_complex", graph, "-map", "[a_norm]", "-f", "null", "-"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=MEASURE_TIMEOUT_SEC)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or ""
        raise MixError(f"FFmpeg loudnorm measurement failed: {detail[-400:] or exc}") from exc
    objects = re.findall(r"\{[^{}]*\}", proc.stderr or "")
    for raw in reversed(objects):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if "input_i" in value and "target_offset" in value:
            raw_i = str(value.get("input_i", "")).strip().lower()
            if raw_i == "-inf":
                return None
            measured: dict[str, float] = {}
            for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"):
                num_str = str(value.get(key, "")).strip()
                try:
                    num = float(num_str)
                except ValueError as exc:
                    raise MixError(f"FFmpeg loudnorm measurement for {key} is non-numeric: {num_str!r}") from exc
                if not math.isfinite(num):
                    raise MixError(f"FFmpeg loudnorm measurement for {key} is non-finite: {num_str!r}")
                measured[key] = num
            return measured
    raise MixError("FFmpeg loudnorm measurement did not return JSON summary")


def _ffmpeg_render(
    ffmpeg_bin: str,
    plan: MixPlan,
    output_tmp: Path,
    measured: dict[str, float] | None,
) -> None:
    if measured is None:
        norm = "[a_mix]anull[a_out]"
    else:
        norm = (
            "[a_mix]loudnorm=I=-20:TP=-1.5:LRA=11:"
            f"measured_I={measured['input_i']:.3f}:measured_TP={measured['input_tp']:.3f}:"
            f"measured_LRA={measured['input_lra']:.3f}:measured_thresh={measured['input_thresh']:.3f}:"
            f"offset={measured['target_offset']:.3f}:linear=true:print_format=summary[a_out]"
        )
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-v", "error"]
    _append_inputs(cmd, plan.command_inputs)
    cmd.extend([
        "-filter_complex", plan.filter_graph + ";" + norm,
        "-map", "0:v:0", "-map", "[a_out]", "-map", "0:s?",
        "-map_metadata", "0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-c:s", "copy", "-movflags", "+faststart", str(output_tmp),
    ])
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=RENDER_TIMEOUT_SEC)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or ""
        raise MixError(f"FFmpeg audio render failed: {detail[-400:] or exc}") from exc


def mix_audio(
    *,
    video: Path,
    clips_manifest: Path,
    speech: Path,
    audio_cue: Path | None,
    output: Path,
    shot_sources: Path | None = None,
    workdir: Path | None = None,
    overwrite: bool = False,
    allow_bgm_overlay: bool = False,
) -> dict[str, Any]:
    effective_workdir = (workdir or clips_manifest.parent).resolve()
    if not effective_workdir.is_dir():
        raise MixError(f"workdir does not exist: {effective_workdir}")
    output = _resolve_path_in_workdir(output, effective_workdir, "output", require_relative=False, must_exist=False)
    if not output.parent.is_dir():
        raise MixError(f"output directory does not exist: {output.parent}")

    top_level_inputs = [p for p in (video, clips_manifest, speech, audio_cue, shot_sources) if p is not None]
    for inp_p in top_level_inputs:
        if _is_same_file(output, inp_p):
            raise MixError(f"output must not alias input file: {inp_p}")
    is_mp4 = output.suffix.lower() == ".mp4"
    if not is_mp4 and not output.exists():
        raise MixError(f"output path must end with .mp4: {output}")
    if is_mp4 and output.exists() and not overwrite:
        raise MixError(f"output already exists (pass --overwrite to replace): {output}")

    plan = build_plan(
        video=video,
        clips_manifest_path=clips_manifest,
        speech_path=speech,
        cue_path=audio_cue,
        shot_sources_path=shot_sources,
        workdir=effective_workdir,
        allow_bgm_overlay=allow_bgm_overlay,
    )
    resolved_video = Path(plan.command_inputs[0])
    for inp in plan.input_files:
        if _is_same_file(output, inp):
            raise MixError(f"output must not alias input file: {inp}")
    if not is_mp4:
        raise MixError(f"output path must end with .mp4: {output}")
    if output.exists() and not overwrite:
        raise MixError(f"output already exists (pass --overwrite to replace): {output}")

    ffmpeg_bin, ffprobe_bin = _require_bins()
    src_info = _probe_media(ffprobe_bin, resolved_video)
    source_hash = _video_stream_hash(ffmpeg_bin, resolved_video)
    source_v_packets = _packet_timeline(ffprobe_bin, resolved_video, "v:0")
    source_s_streams = [
        _packet_timeline(ffprobe_bin, resolved_video, f"s:{s_idx}")
        for s_idx in range(src_info.subtitle_stream_count)
    ]

    measured = _loudnorm_measure(ffmpeg_bin, plan)
    loudnorm_bypassed = measured is None
    if loudnorm_bypassed:
        plan.warnings.append("input audio is silent; bypassed EBU R128 loudnorm")

    temp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{output.stem}-", suffix=".tmp.mp4", dir=output.parent)
        os.close(fd)
        temp_path = Path(tmp_name)
        _ffmpeg_render(ffmpeg_bin, plan, temp_path, measured)

        rendered_info = _probe_media(ffprobe_bin, temp_path)
        rendered_hash = _video_stream_hash(ffmpeg_bin, temp_path)
        if rendered_hash != source_hash:
            raise MixError(f"video stream SHA-256 changed: source={source_hash} output={rendered_hash}")
        rendered_v_packets = _packet_timeline(ffprobe_bin, temp_path, "v:0")
        if rendered_v_packets != source_v_packets:
            raise MixError("video packet timeline (pts/dts/duration) changed after remux")
        if (
            src_info.video_duration_sec is not None
            and rendered_info.video_duration_sec is not None
            and abs(src_info.video_duration_sec - rendered_info.video_duration_sec) > 0.002
        ):
            raise MixError(
                f"video stream duration changed: source={src_info.video_duration_sec:.6f}s "
                f"output={rendered_info.video_duration_sec:.6f}s"
            )
        if rendered_info.subtitle_stream_count != src_info.subtitle_stream_count:
            raise MixError(
                f"soft subtitle stream count changed: source={src_info.subtitle_stream_count} "
                f"output={rendered_info.subtitle_stream_count}"
            )
        for s_idx, src_pkts in enumerate(source_s_streams):
            rendered_pkts = _packet_timeline(ffprobe_bin, temp_path, f"s:{s_idx}")
            if rendered_pkts != src_pkts:
                raise MixError(f"soft subtitle stream s:{s_idx} packet timeline changed after remux")

        if overwrite:
            os.replace(temp_path, output)
            temp_path = None
        else:
            # Atomic no-replace publish via POSIX hardlink (avoids check-then-replace TOCTOU).
            try:
                os.link(temp_path, output)
            except FileExistsError as exc:
                raise MixError(f"output already exists (atomic publish refused overwrite): {output}") from exc
            temp_path.unlink(missing_ok=True)
            temp_path = None
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    return {
        "output": str(output),
        "video_stream_sha256": source_hash,
        "video_packets": len(source_v_packets),
        "soft_subtitle_streams": src_info.subtitle_stream_count,
        "soft_subtitle_packets": sum(len(pkts) for pkts in source_s_streams),
        "duration_sec": round(plan.output_duration_sec, 6),
        "bgm_cues": plan.bgm_count,
        "l_cuts": plan.lcut_count,
        "loudnorm_bypassed": loudnorm_bypassed,
        "loudnorm": measured,
        "warnings": plan.warnings,
    }
