"""CLI commands for audio post mixing, voice locking, and reel export."""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any

from agent_kit.audio_mix import MixError, build_plan as build_audio_mix_plan, mix_audio as run_audio_mix
from agent_kit.client import StudioClientError
from agent_kit.media_tools import burn_subtitles, generate_srt, mux_soft_subtitles

from . import common


def cmd_mix_audio(args: argparse.Namespace) -> int:
    video_p = Path(args.video)
    manifest_p = Path(args.clips_manifest)
    speech_p = Path(args.speech)
    cue_p = Path(args.audio_cue) if args.audio_cue else None
    ss_p = Path(args.shot_sources) if args.shot_sources else None
    workdir_p = Path(args.workdir) if args.workdir else None
    if args.dry_run:
        plan = build_audio_mix_plan(
            video=video_p,
            clips_manifest_path=manifest_p,
            speech_path=speech_p,
            cue_path=cue_p,
            shot_sources_path=ss_p,
            workdir=workdir_p,
            allow_bgm_overlay=bool(args.allow_bgm_overlay),
        )
        out: dict[str, Any] = {
            "dry_run": True,
            "duration_sec": round(plan.output_duration_sec, 6),
            "bgm_cues": plan.bgm_count,
            "l_cuts": plan.lcut_count,
            "has_subtitle": plan.has_subtitle,
            "inputs": plan.command_inputs,
            "filter_graph": plan.filter_graph,
            "warnings": plan.warnings,
        }
        lines = [
            f"mix-audio dry-run OK: duration={out['duration_sec']}s bgm_cues={out['bgm_cues']} l_cuts={out['l_cuts']}"
        ]
        for w in plan.warnings:
            lines.append(f"WARN: {w}")
        common._emit(out, as_json=args.json, text="\n".join(lines))
        return 0
    if not args.output:
        raise MixError("--output is required unless --dry-run is specified")
    res = run_audio_mix(
        video=video_p,
        clips_manifest=manifest_p,
        speech=speech_p,
        audio_cue=cue_p,
        output=Path(args.output),
        shot_sources=ss_p,
        workdir=workdir_p,
        overwrite=bool(args.overwrite),
        allow_bgm_overlay=bool(args.allow_bgm_overlay),
    )
    lines = [
        f"mix-audio OK: {res['output']} ({res['duration_sec']}s, video_packets={res['video_packets']}, "
        f"bgm_cues={res['bgm_cues']}, l_cuts={res['l_cuts']}, loudnorm_bypassed={res['loudnorm_bypassed']})"
    ]
    for w in res.get("warnings") or []:
        lines.append(f"WARN: {w}")
    common._emit(res, as_json=args.json, text="\n".join(lines))
    return 0


def _resolve_lock_voice_targets(
    proj: dict[str, Any],
    source_shot: dict[str, Any],
    *,
    to_shots_raw: str | None,
    speaker_raw: str | None,
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add(s: dict[str, Any]) -> None:
        sid = s["id"]
        if sid not in seen_ids:
            seen_ids.add(sid)
            targets.append(s)

    if to_shots_raw:
        tokens = [t.strip() for t in to_shots_raw.split(",") if t.strip()]
        for tok in tokens:
            _add(common._find_shot(proj, tok))

    if speaker_raw:
        spk = speaker_raw.strip().lower()
        for s in proj.get("shots") or []:
            if not s.get("included", True) or s.get("mode") != "r2v":
                continue
            raw_speaker = str(s.get("dialogue_speaker") or "").strip().lower()
            if raw_speaker:
                if raw_speaker == spk:
                    _add(s)
                continue
            dlg = str(s.get("dialogue_text") or "").strip().lower()
            if dlg.startswith(f"{spk}:") or dlg.startswith(f"{spk}："):
                _add(s)

    if (to_shots_raw or speaker_raw) and source_shot["id"] in seen_ids:
        pass
    return targets


def cmd_lock_voice(args: argparse.Namespace) -> int:
    to_shots_raw = getattr(args, "to_shots", None)
    speaker_raw = getattr(args, "speaker", None)
    if args.apply_all_r2v and (to_shots_raw or speaker_raw):
        raise StudioClientError("Cannot combine --apply-all-r2v with --to-shots or --speaker.")

    payload: dict[str, Any] = {
        "apply_to_other_shots": bool(args.apply_all_r2v),
        "max_sec": float(args.max_sec),
    }
    start_sec_arg = getattr(args, "start_sec", None)
    if start_sec_arg is not None:
        payload["start_sec"] = float(start_sec_arg)
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        targets = _resolve_lock_voice_targets(proj, shot, to_shots_raw=to_shots_raw, speaker_raw=speaker_raw)
        resp = client.extract_voice_ref(shot["id"], payload)
        applied_ids = list(resp.get("applied_shot_ids") or [])
        asset_id = (resp.get("asset") or {}).get("id")
        if targets and asset_id:
            for t in targets:
                client.update_shot(t["id"], {"audio_asset_id": asset_id})
                if t["id"] not in applied_ids:
                    applied_ids.append(t["id"])
            resp["applied_shot_ids"] = applied_ids
            resp["targeted_shot_indices"] = [t["shot_index"] for t in targets]
    win_note = ""
    if resp.get("start_sec") is not None:
        ws = float(resp["start_sec"])
        we = round(ws + float(resp["duration_sec"]), 2)
        win_note = f" window={ws:.2f}-{we:.2f}s auto={resp.get('speech_window_auto')}"
    metrics_note = ""
    if isinstance(resp.get("metrics"), dict):
        m = resp["metrics"]
        if m.get("detector") == "silero_vad_onnx":
            metrics_note = (
                f" detector={m.get('detector')}"
                f" speech={m.get('speech_duration_sec')}s"
                f" clamped={m.get('max_start_clamped')}"
            )
        elif m.get("auto_detected"):
            metrics_note = (
                f" detector={m.get('detector') or 'rms_fallback'}"
                f" peak={m.get('peak_band_rms_db')}dB"
                f" contrast={m.get('speech_contrast_ratio')}x"
                f" clamped={m.get('max_start_clamped')}"
            )
    lines = [
        f"Extracted voice ref {resp['asset']['id']} ({resp['duration_sec']}s{win_note}{metrics_note}), applied_shot_ids={resp['applied_shot_ids']}."
    ]
    if resp.get("warning"):
        lines.append(f"WARN: {resp['warning']}")
    common._emit(resp, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_bgm_list(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        data = client.list_builtin_bgm()
    tracks = data.get("tracks") or []
    lines = [f"Built-in free BGM catalog ({len(tracks)} track(s)):"]
    for t in tracks:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "").strip()
        title = str(t.get("title_zh") or tid).strip()
        dur = t.get("duration_sec")
        dur_str = f"{float(dur):.1f}s" if isinstance(dur, (int, float)) else "?"
        mood = str(t.get("mood_zh") or "").strip()
        lic = str(t.get("license") or "").strip()
        tags = ",".join(str(x).strip() for x in (t.get("scene_tags") or []) if str(x).strip())
        meta = " | ".join(part for part in (dur_str, mood, lic, tags) if part)
        lines.append(f"  builtin:{tid}  {title} ({meta})")
    if not tracks:
        lines.append("  (no built-in tracks configured on this server yet)")
        lines.append(
            "Tip: For single-shot clips (<=15s), use H3 native music_en. For multi-shot reels, "
            "pass your own audio file via: export PROJECT --bgm ./song.mp3 [--bgm-offset-sec S] "
            "[--bgm-volume-db DB] (or mix locally with mix-audio / ffmpeg)."
        )
    else:
        lines.append("Usage: studio export PROJECT --bgm builtin:<id> [--bgm-offset-sec S] [--bgm-volume-db DB]")
    common._emit(data, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    bgm_offset_sec = float(getattr(args, "bgm_offset_sec", 0.0))
    if not math.isfinite(bgm_offset_sec) or bgm_offset_sec < 0.0 or bgm_offset_sec > 3600.0:
        raise StudioClientError("--bgm-offset-sec must be a finite number between 0 and 3600.")
    bgm_volume_db = float(getattr(args, "bgm_volume_db", -16.0))
    if not math.isfinite(bgm_volume_db) or bgm_volume_db < -36.0 or bgm_volume_db > 0.0:
        raise StudioClientError("--bgm-volume-db must be a finite number between -36 and 0.")
    audio_fade_ms = int(getattr(args, "audio_fade_ms", 60))
    if audio_fade_ms < 0 or audio_fade_ms > 250:
        raise StudioClientError("--audio-fade-ms must be an integer between 0 and 250.")
    bgm_arg = getattr(args, "bgm", None)
    builtin_bgm_id: str | None = None
    if bgm_arg is not None:
        bgm_str = str(bgm_arg).strip()
        if bgm_str.startswith("builtin:"):
            builtin_bgm_id = bgm_str[len("builtin:"):].strip()
            if not builtin_bgm_id:
                raise StudioClientError(
                    "--bgm builtin:<id> requires a non-empty track ID (run 'studio bgm-list' to inspect tracks)."
                )
    if bgm_offset_sec > 0.0 and not bgm_arg:
        raise StudioClientError("--bgm-offset-sec > 0 requires --bgm.")
    bgm_dips_raw = getattr(args, "bgm_dips_json", None)
    bgm_dips_list: list[dict[str, Any]] | None = None
    if bgm_dips_raw:
        if not bgm_arg:
            raise StudioClientError("--bgm-dips-json requires --bgm.")
        import json as _json

        cand_path = Path(bgm_dips_raw)
        txt = cand_path.read_text(encoding="utf-8") if cand_path.is_file() else str(bgm_dips_raw)
        try:
            parsed_dips = _json.loads(txt)
        except _json.JSONDecodeError as exc:
            raise StudioClientError(f"Invalid --bgm-dips-json: {exc}") from exc
        if not isinstance(parsed_dips, list):
            raise StudioClientError("--bgm-dips-json must be a JSON array.")
        bgm_dips_list = parsed_dips
    ambience_arg = getattr(args, "ambience_asset", None)
    ambience_volume_db = float(getattr(args, "ambience_volume_db", -24.0))
    if not math.isfinite(ambience_volume_db) or ambience_volume_db < -48.0 or ambience_volume_db > 0.0:
        raise StudioClientError("--ambience-volume-db must be a finite number between -48 and 0.")
    dialogue_protection = getattr(args, "dialogue_protection", None)
    protect_flag = bool(getattr(args, "protect_dialogue", False))
    if dialogue_protection is not None and protect_flag and dialogue_protection != "extend_picture":
        raise StudioClientError(
            f"Conflicting flags: --dialogue-protection {dialogue_protection} cannot be combined with "
            "--protect-dialogue (which maps to extend_picture). Pass only one."
        )
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        export_payload: dict[str, Any] = {
            "allow_partial_draft": bool(args.draft),
            "audio_fade_ms": audio_fade_ms,
            "normalize_loudness": not bool(getattr(args, "no_loudnorm", False)),
            "bgm_volume_db": bgm_volume_db,
            "embed_soft_subtitles": not bool(getattr(args, "no_soft_subtitles", False)),
        }
        if dialogue_protection is not None:
            export_payload["dialogue_protection_mode"] = dialogue_protection
        elif protect_flag:
            export_payload["auto_protect_dialogue"] = True
        if bgm_arg:
            if builtin_bgm_id is not None:
                export_payload["builtin_bgm_id"] = builtin_bgm_id
            else:
                bgm_path = Path(bgm_arg)
                if bgm_path.is_file():
                    uploaded = client.upload_audio_asset(args.project, bgm_path, name=bgm_path.stem)
                    export_payload["bgm_asset_id"] = uploaded["id"]
                else:
                    export_payload["bgm_asset_id"] = str(bgm_arg).strip()
            if bgm_offset_sec > 0.0:
                export_payload["bgm_offset_sec"] = bgm_offset_sec
            if bgm_dips_list:
                export_payload["bgm_dips"] = bgm_dips_list
        if ambience_arg:
            amb_path = Path(ambience_arg)
            if amb_path.is_file():
                uploaded_amb = client.upload_audio_asset(args.project, amb_path, name=amb_path.stem)
                amb_id = uploaded_amb["id"]
            else:
                amb_id = str(ambience_arg).strip()
            export_payload["ambience_beds"] = [
                {"asset_id": amb_id, "volume_db": ambience_volume_db}
            ]
        exp = client.export_reel(args.project, export_payload)
        if args.out:
            raw_out = str(args.out)
            out_path = Path(raw_out)
            if (
                out_path.is_dir()
                or raw_out.endswith(("/", "\\"))
                or out_path.suffix.lower() != ".mp4"
            ):
                out_path.mkdir(parents=True, exist_ok=True)
                out_mp4 = out_path / f"{exp['id']}.mp4"
            else:
                out_mp4 = out_path
        else:
            out_mp4 = common._project_work_dir(args, args.project) / "exports" / f"{exp['id']}.mp4"
        client.download_studio_media(exp["video_url"], out_mp4, verify_video=True)

    runs_by_id = {r["id"]: r for r in (proj.get("runs") or [])}
    runs_by_shot: dict[str, list[dict[str, Any]]] = {}
    for r in proj.get("runs") or []:
        if r.get("shot_id"):
            runs_by_shot.setdefault(str(r["shot_id"]), []).append(r)
    res_map: dict[str, list[int]] = {}
    draft_upgrade_shots: list[int] = []
    draft_upgrade_est_usd = 0.0
    selected_runs: list[dict[str, Any]] = []
    newer_unselected_runs: list[dict[str, Any]] = []
    from studio_shared.pricing import estimate_video_cost

    for s in sorted(proj.get("shots") or [], key=lambda x: int(x.get("shot_index") or 0)):
        if not s.get("included", True):
            continue
        active_id = s.get("active_run_id") or ""
        ar = runs_by_id.get(active_id)
        if ar and ar.get("status") == "succeeded":
            selected_runs.append(
                {
                    "shot_index": int(s["shot_index"]),
                    "shot_id": s.get("id"),
                    "active_run_id": ar.get("id"),
                    "mode": ar.get("mode") or s.get("mode"),
                    "resolution": ar.get("resolution"),
                }
            )
            active_created = float(ar.get("created_at") or 0.0)
            newer = [
                r
                for r in runs_by_shot.get(str(s.get("id") or ""), [])
                if r.get("status") == "succeeded"
                and r.get("id") != ar.get("id")
                and float(r.get("created_at") or 0.0) > active_created
            ]
            if newer:
                newer.sort(key=lambda r: float(r.get("created_at") or 0.0), reverse=True)
                newer_unselected_runs.append(
                    {
                        "shot_index": int(s["shot_index"]),
                        "shot_id": s.get("id"),
                        "active_run_id": ar.get("id"),
                        "newer_run_ids": [str(r["id"]) for r in newer],
                    }
                )
        if ar and ar.get("status") == "succeeded" and ar.get("resolution"):
            res_key = str(ar["resolution"]).upper()
            res_map.setdefault(res_key, []).append(int(s["shot_index"]))
            if res_key == "480P":
                draft_upgrade_shots.append(int(s["shot_index"]))
                img_cnt = (
                    len(s.get("asset_ids") or [])
                    if str(ar.get("mode") or s.get("mode") or "") == "r2v"
                    else (1 if str(ar.get("mode") or s.get("mode") or "") == "i2v" else 0)
                )
                draft_upgrade_est_usd += float(
                    estimate_video_cost(
                        "MiniMax-H3",
                        "768P",
                        int(ar.get("duration") or s.get("duration") or 5),
                        img_cnt,
                    )
                )
    draft_upgrade_hint = (
        {
            "draft_shot_indices": sorted(draft_upgrade_shots),
            "target_resolution": "768P",
            "estimated_total_usd": round(draft_upgrade_est_usd, 4),
        }
        if draft_upgrade_shots
        else None
    )
    resolution_warnings: list[str] = []
    if len(res_map) > 1:
        detail = ", ".join(f"{k}=shots {sorted(v)}" for k, v in sorted(res_map.items()))
        resolution_warnings.append(
            f"Mixed active resolutions detected in export ({detail}); lower-res shots will be upscaled and may look softer."
        )

    result: dict[str, Any] = {
        "export_id": exp["id"],
        "is_draft": exp.get("is_draft"),
        "is_partial_export": exp.get("is_partial_export", exp.get("is_draft")),
        "has_draft_clips": exp.get("has_draft_clips"),
        "resolution_tier": exp.get("resolution_tier") or "unknown",
        "duration_sec": exp.get("duration_sec"),
        "width": exp.get("width"),
        "height": exp.get("height"),
        "out_mp4": str(out_mp4),
        "clips_manifest": exp.get("clips_manifest") or [],
        "resolution_warnings": resolution_warnings,
        "draft_upgrade_hint": draft_upgrade_hint,
        "selected_runs": selected_runs,
        "newer_unselected_runs": newer_unselected_runs,
        "audio_warnings": exp.get("audio_warnings") or [],
        "audio_post": exp.get("audio_post") or {},
        "effective_dialogue_protection_mode": exp.get("effective_dialogue_protection_mode"),
        "dialogue_post_summary": exp.get("dialogue_post_summary"),
        "has_soft_subtitles": bool(exp.get("has_soft_subtitles")),
    }

    if args.srt or args.burn_subtitles or args.soft_subtitles:
        srt_path = Path(args.srt) if args.srt else out_mp4.with_suffix(".srt")
        fb_dialogue = {s["id"]: (s.get("dialogue_text") or "") for s in (proj.get("shots") or [])}
        srt_info = generate_srt(result["clips_manifest"], srt_path, fallback_dialogue_by_shot=fb_dialogue)
        result["srt"] = srt_info
        if args.soft_subtitles:
            if srt_info["cue_count"] == 0:
                result["soft_subtitled"] = {"out_mp4": None, "skipped": True, "reason": "no_dialogue_cues"}
            else:
                soft_path = out_mp4.with_name(f"{out_mp4.stem}_softsub.mp4")
                result["soft_subtitled"] = mux_soft_subtitles(out_mp4, srt_path, soft_path)
        if args.burn_subtitles:
            if srt_info["cue_count"] == 0:
                result["burned"] = {"out_mp4": None, "skipped": True, "reason": "no_dialogue_cues"}
            else:
                burned_path = out_mp4.with_name(f"{out_mp4.stem}_sub.mp4")
                result["burned"] = burn_subtitles(out_mp4, srt_path, burned_path, font_path=args.font)

    lines = [
        f"Exported {out_mp4} ({result['width']}x{result['height']}, {result['duration_sec']}s, "
        f"partial_export={result['is_partial_export']}, has_draft_clips={result['has_draft_clips']}, "
        f"tier={result['resolution_tier']})."
    ]
    for rw in resolution_warnings:
        lines.append(f"WARN: {rw}")
    if selected_runs:
        sel_str = ", ".join(
            f"#{sr['shot_index']}={sr['active_run_id']}({sr.get('mode') or '?'}/{sr.get('resolution') or '?'})"
            for sr in selected_runs
        )
        lines.append(f"Selected runs: {sel_str}")
    for nu in newer_unselected_runs:
        lines.append(
            f"WARN: Shot #{nu['shot_index']} exported active_run_id={nu['active_run_id']}, "
            f"but newer succeeded run(s) {', '.join(nu['newer_run_ids'])} exist (run 'studio select-run' to switch)."
        )
    if draft_upgrade_hint:
        lines.append(
            f"TIP: Draft 480P shot(s) {draft_upgrade_hint['draft_shot_indices']} can be upgraded to 768P "
            f"(est. ~${draft_upgrade_hint['estimated_total_usd']:.3f} total)."
        )
    dp_summary = result.get("dialogue_post_summary")
    if isinstance(dp_summary, dict) and int(dp_summary.get("total_dialogue_clips") or 0) > 0:
        total_dlg = int(dp_summary["total_dialogue_clips"])
        ok_dlg = (
            int(dp_summary.get("preserved") or 0)
            + int(dp_summary.get("repaired_lcut") or 0)
            + int(dp_summary.get("repaired_extend_picture") or 0)
        )
        lines.append(
            f"Dialogue Post ({result.get('effective_dialogue_protection_mode') or 'off'}): "
            f"intact={ok_dlg}/{total_dlg} lcut={dp_summary.get('repaired_lcut') or 0} "
            f"extend={dp_summary.get('repaired_extend_picture') or 0} "
            f"unresolved={dp_summary.get('unresolved') or 0}"
        )
    for aw in result["audio_warnings"]:
        msg = aw.get("message") if isinstance(aw, dict) else str(aw)
        lines.append(f"AUDIO WARN: {msg}")
    if "srt" in result:
        lines.append(f"SRT: {result['srt']['out_srt']} (cues={result['srt']['cue_count']}, timing={result['srt']['timing_source']})")
    if "soft_subtitled" in result:
        ss = result["soft_subtitled"]
        if ss.get("skipped"):
            lines.append(f"Soft-subtitled: skipped ({ss.get('reason')})")
        else:
            lines.append(f"Soft-subtitled: {ss['out_mp4']} (codec={ss['codec']})")
    if "burned" in result:
        bd = result["burned"]
        if bd.get("skipped"):
            lines.append(f"Burned: skipped ({bd.get('reason')})")
        else:
            lines.append(f"Burned: {bd['out_mp4']} (font={bd['font']})")
    common._emit(result, as_json=args.json, text="\n".join(lines))
    return 0


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    ma = sub.add_parser("mix-audio", parents=[parent], help="$0 offline declarative audio post mixer (zero video re-encoding).")
    ma.add_argument("--video", required=True, help="Locked-picture single-video-stream MP4.")
    ma.add_argument("--clips-manifest", required=True, help="Export JSON containing clips_manifest.")
    ma.add_argument("--speech", required=True, help="speech.json with measured dialogue intervals.")
    ma.add_argument("--audio-cue", default=None, help="Optional local audio_cue.yaml/json.")
    ma.add_argument("--shot-sources", default=None, help="Optional JSON/YAML mapping run_id -> relative source MP4 path inside --workdir.")
    ma.add_argument("--workdir", default=None, help="Boundary directory for all relative media/cue paths (default: clips_manifest parent).")
    ma.add_argument("--output", default=None, help="Output .mp4 path (must not alias any input).")
    ma.add_argument("--overwrite", action="store_true", help="Allow atomically replacing an existing output file.")
    ma.add_argument("--allow-bgm-overlay", action="store_true", help="Allow mixing BGM onto a base video whose manifest says bgm_applied=true.")
    ma.add_argument("--dry-run", action="store_true", help="Validate inputs and print compiled FFmpeg filter plan without rendering.")

    lv = sub.add_parser("lock-voice", parents=[parent], help="Extract MP3 voice ref from shot (defaults to NOT overwriting other shots).")
    lv.add_argument("project")
    lv.add_argument("--shot", required=True)
    lv.add_argument("--max-sec", type=float, default=5.0)
    lv.add_argument("--start-sec", type=float, default=None, help="Optional explicit seek start in seconds (default: auto-seek vocal band window).")
    lv.add_argument("--apply-all-r2v", action="store_true")
    lv.add_argument("--to-shots", default=None, help="Comma-separated 1-based shot indices or shot IDs to bind audio_asset_id.")
    lv.add_argument(
        "--speaker",
        default=None,
        help="Bind extracted voice ref strictly to included r2v shots whose dialogue_speaker equals this name (falls back to explicit 'name:'/'name：' dialogue_text prefix only when dialogue_speaker is empty; never binds by asset_ids).",
    )

    sub.add_parser(
        "bgm-list",
        parents=[parent],
        help="$0 list free CC0/PD built-in BGM tracks usable via export --bgm builtin:<id>.",
    )

    ex = sub.add_parser("export", parents=[parent], help="Export reel MP4, optional UTF-8 SRT, and optional CJK subtitle burn-in.")
    ex.add_argument("project")
    ex.add_argument("--draft", action="store_true")
    ex.add_argument(
        "--out",
        default=None,
        metavar="FILE_OR_DIR",
        help="Output .mp4 file path or directory (when a directory is given, saves <dir>/<export_id>.mp4).",
    )
    ex.add_argument("--srt", default=None)
    ex.add_argument("--soft-subtitles", action="store_true", help="Mux UTF-8 SRT as MP4 mov_text soft subtitles (zero FFmpeg filter dependency).")
    ex.add_argument("--burn-subtitles", action="store_true")
    ex.add_argument("--font", default=None)
    ex.add_argument(
        "--bgm",
        default=None,
        help="Local audio file (auto-uploaded as bgm_audio), existing bgm_audio asset ID, or built-in track 'builtin:<id>' (see 'studio bgm-list').",
    )
    ex.add_argument("--bgm-volume-db", type=float, default=-16.0, help="Project BGM mix gain in dB (default: -16.0).")
    ex.add_argument("--bgm-offset-sec", type=float, default=0.0, help="Loop-safe BGM start offset in seconds (0..3600, requires --bgm).")
    ex.add_argument("--bgm-dips-json", default=None, help="JSON file or inline array of BGM dip cues (max 16, requires --bgm).")
    ex.add_argument("--ambience-asset", default=None, help="Local audio file (auto-uploaded as bgm_audio) or existing bgm_audio asset ID for continuous ambience bed.")
    ex.add_argument("--ambience-volume-db", type=float, default=-24.0, help="Ambience bed mix gain in dB (default: -24.0).")
    ex.add_argument("--no-soft-subtitles", action="store_true", help="Disable default server-side mov_text soft subtitle embedding.")
    ex.add_argument("--audio-fade-ms", type=int, default=60, help="Per-clip edge fade ms preserving 0ms A/V sync (default: 60).")
    ex.add_argument("--no-loudnorm", action="store_true", help="Disable EBU R128 loudness normalization (-20 LUFS / -1.5 dBTP).")
    ex.add_argument(
        "--dialogue-protection",
        choices=("off", "extend_picture", "lock_picture_lcut"),
        default=None,
        help="Dialogue protection strategy: off | extend_picture | lock_picture_lcut.",
    )
    ex.add_argument(
        "--protect-dialogue",
        action="store_true",
        help="Legacy alias mapping to --dialogue-protection extend_picture when --dialogue-protection is omitted.",
    )
