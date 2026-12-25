"""CLI commands for contact sheets, two-stage QA, seam inspection, and shot trimming."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from agent_kit.client import StudioClientError
from agent_kit.media_tools import build_contact_sheet, build_seam_sheet
from agent_kit.qa_tools import (
    DEFAULT_VLM_MODEL,
    DEFAULT_VLM_URL,
    append_qa_log,
    fuse_qa_verdict,
    run_stage1_screening,
    run_stage2_vlm_judge,
)

from . import common


def cmd_inspect_shot(args: argparse.Namespace) -> int:
    dense_interval = getattr(args, "dense", None)
    if dense_interval is not None and dense_interval <= 0:
        raise StudioClientError("--dense interval must be > 0 (e.g. --dense 0.5).")
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        run = common._pick_run_for_shot(proj, shot, args.run)
        if not run:
            raise StudioClientError(f"No succeeded run found for shot #{shot['shot_index']}.")
        video_path = common._ensure_cached_video(client, args, proj["id"], run)

    default_name = f"shot_{shot['shot_index']:02d}_{run['id']}.png"
    if args.out:
        raw_out = str(args.out)
        cand = Path(raw_out)
        if cand.is_dir() or raw_out.endswith(("/", "\\")):
            out_png = cand / default_name
        elif not cand.suffix:
            out_png = cand.with_suffix(".png")
        else:
            out_png = cand
    else:
        out_png = common._project_work_dir(args, proj["id"]) / "inspections" / default_name
    sheet = build_contact_sheet(
        video_path,
        out_png,
        trim_start=float(shot.get("trim_start_sec") or 0.0),
        trim_end=shot.get("trim_end_sec"),
        dense_interval_sec=dense_interval,
    )
    out = {
        "project_id": proj["id"],
        "shot_index": shot["shot_index"],
        "shot_id": shot["id"],
        "run_id": run["id"],
        "is_active_run": shot.get("active_run_id") == run["id"],
        "video_path": str(video_path),
        **sheet,
    }
    lines = [
        f"Contact sheet: {sheet['out_png']} (run={run['id']}, active={out['is_active_run']}, dur={sheet['media']['duration']}s, audio={sheet['media']['has_audio']})",
        f"Panels: {[(p['name'], p['timestamp_sec']) for p in sheet['panels']]} (duplicated={sheet['duplicated_panels']})",
    ]
    eff_step = sheet.get("effective_interval_sec")
    if dense_interval is not None and eff_step is not None and abs(float(eff_step) - float(dense_interval)) > 0.01:
        lines.append(
            f"Note: dense interval auto-adjusted from {dense_interval}s to {eff_step}s to cover through the final frame within 24 panels."
        )
    lines.append(
        "Note: 5-panel sheet cannot verify full motion fluency or lip-sync; watch exported MP4 for final Gate 4."
    )
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_qa_shot(args: argparse.Namespace) -> int:
    if not args.video and not args.project:
        raise StudioClientError("Provide either --video <path.mp4> or <project> --shot <index|id>.")
    if args.video and args.project:
        raise StudioClientError("Pass either --video OR <project>, not both.")
    if args.project and not args.shot:
        raise StudioClientError("--shot is required when inspecting a Studio project shot.")
    write_tags = bool(getattr(args, "write_tags", False))
    if write_tags and args.video:
        raise StudioClientError("--write-tags requires project mode (<project> --shot ...), not standalone --video.")

    anchor_paths: list[Path] = [Path(p) for p in (args.anchor or [])]
    expected_prompt = (args.expected or "").strip()
    character_names: list[str] = []
    meta: dict[str, Any] = {}

    if args.video:
        video_path = Path(args.video)
        if not video_path.is_file():
            raise StudioClientError(f"Video file not found: {video_path}")
        out_dir = Path(args.out_dir) if args.out_dir else (video_path.parent / f"qa_{video_path.stem}")
        trim_start = float(args.trim_start) if args.trim_start is not None else 0.0
        trim_end = float(args.trim_end) if args.trim_end is not None else None
        log_path = Path(args.log_jsonl) if args.log_jsonl else (out_dir / "qa_log.jsonl")
        meta = {"mode": "standalone", "video_path": str(video_path)}
    else:
        with common.make_client(args) as client:
            proj = client.get_project(args.project)
            shot = common._find_shot(proj, args.shot)
            run = common._pick_run_for_shot(proj, shot, args.run)
            if not run:
                raise StudioClientError(f"No succeeded run found for shot #{shot['shot_index']}.")
            video_path = common._ensure_cached_video(client, args, proj["id"], run)
            work_dir = common._project_work_dir(args, proj["id"])
            out_dir = Path(args.out_dir) if args.out_dir else (work_dir / "qa" / f"shot_{shot['shot_index']:02d}_{run['id']}")
            trim_start = float(args.trim_start) if args.trim_start is not None else float(shot.get("trim_start_sec") or 0.0)
            trim_end = float(args.trim_end) if args.trim_end is not None else shot.get("trim_end_sec")
            log_path = Path(args.log_jsonl) if args.log_jsonl else (work_dir / "qa" / "qa_log.jsonl")

            if not expected_prompt:
                parts = [
                    shot.get("start_state_en") or "",
                    shot.get("action_en") or "",
                    shot.get("end_state_en") or "",
                ]
                dlg = (shot.get("dialogue_text") or "").strip()
                if dlg:
                    parts.append(f"Dialogue: {dlg}")
                expected_prompt = " | ".join(p.strip() for p in parts if p and p.strip())

            if not anchor_paths:
                asset_map = {a["id"]: a for a in (proj.get("assets") or [])}
                bound_ids: list[str] = []
                for field in ("first_frame_asset_id", "last_frame_asset_id"):
                    aid = shot.get(field)
                    if aid and aid not in bound_ids:
                        bound_ids.append(aid)
                for aid in (shot.get("asset_ids") or []):
                    if aid and aid not in bound_ids:
                        bound_ids.append(aid)
                anchor_dir = out_dir / "anchors"
                for aid in bound_ids[:2]:
                    asset = asset_map.get(aid)
                    if not asset or not asset.get("image_url"):
                        continue
                    ext = Path(str(asset["image_url"]).split("?")[0]).suffix or ".png"
                    dest = anchor_dir / f"{aid}{ext}"
                    try:
                        client.download_studio_media(asset["image_url"], dest, verify_video=False)
                        if dest.is_file():
                            anchor_paths.append(dest)
                    except Exception:
                        continue

            character_names = [
                str(a["name"]).strip()
                for a in (proj.get("assets") or [])
                if a.get("kind") == "character" and str(a.get("name") or "").strip()
            ]
            meta = {
                "mode": "project",
                "project_id": proj["id"],
                "shot_id": shot["id"],
                "shot_index": shot["shot_index"],
                "run_id": run["id"],
                "video_path": str(video_path),
            }

    stage1 = run_stage1_screening(
        video_path,
        out_dir,
        trim_start=trim_start,
        trim_end=trim_end,
    )
    stage2 = None
    if not args.stage1_only:
        stage2 = run_stage2_vlm_judge(
            stage1,
            anchor_paths=anchor_paths,
            expected_prompt=expected_prompt,
            character_names=character_names,
            vlm_url=args.vlm_url,
            vlm_model=args.vlm_model,
        )

    fused = fuse_qa_verdict(stage1, stage2)
    result = {**meta, **fused}
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = out_dir / "qa_result.json"

    if write_tags:
        with common.make_client(args) as client:
            client.update_run_tags(
                meta["run_id"],
                result["failure_tags"],
                qa_verdict=str(result.get("verdict") or ""),
            )
        result["tags_written"] = True

    result_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    append_qa_log(log_path, result)
    result["result_json"] = str(result_path)
    result["log_jsonl"] = str(log_path)

    vlm_note = (
        f"vlm={result.get('vlm_model')} ({result.get('vlm_key_source')})"
        if not result["stage1_only"]
        else "stage1_only=True"
    )
    tags_note = " (written to server)" if result.get("tags_written") else ""
    lines = [
        f"QA Verdict: {result['verdict']} (score={result['overall_score']}, {vlm_note})",
        f"Failure tags: {result['failure_tags']}{tags_note} | hard_flags={stage1['hard_flags']}",
        f"Burned subs: {result['burned_subtitles_detected']} | recommended_action={result['recommended_action']} | suggested_trim_end={result['suggested_trim_end_sec']}",
        f"Artifacts: sheet={stage1['contact_sheet']} | roi={stage1['roi_board']} | json={result_path}",
    ]
    if result.get("defects"):
        lines.append("Defects: " + "; ".join(result["defects"][:5]))
    if result.get("repair_note"):
        lines.append("Repair: " + result["repair_note"])
    common._emit(result, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_inspect_reel(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir) if args.out_dir else (common._project_work_dir(args, args.project) / "inspections" / "seams")
    seams: list[dict[str, Any]] = []
    breaks: list[dict[str, Any]] = []
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        included = [s for s in (proj.get("shots") or []) if s.get("included", True)]
        cached: dict[str, tuple[dict[str, Any], dict[str, Any], Path]] = {}
        for s in included:
            run = common._pick_run_for_shot(proj, s)
            if not run:
                breaks.append({"shot_index": s["shot_index"], "shot_id": s["id"], "reason": "missing_succeeded_run"})
                continue
            vp = common._ensure_cached_video(client, args, proj["id"], run)
            cached[s["id"]] = (s, run, vp)

    for prev_s, next_s in zip(included, included[1:]):
        if prev_s["id"] not in cached or next_s["id"] not in cached:
            breaks.append(
                {
                    "from_shot": prev_s["shot_index"],
                    "to_shot": next_s["shot_index"],
                    "reason": "adjacent_included_shot_missing_video",
                }
            )
            continue
        _, prev_run, prev_vp = cached[prev_s["id"]]
        _, next_run, next_vp = cached[next_s["id"]]
        out_png = out_dir / f"seam_{prev_s['shot_index']:02d}_to_{next_s['shot_index']:02d}.png"
        info = build_seam_sheet(
            prev_vp,
            next_vp,
            out_png,
            prev_trim_end=prev_s.get("trim_end_sec"),
            next_trim_start=float(next_s.get("trim_start_sec") or 0.0),
        )
        seams.append(
            {
                "from_shot": prev_s["shot_index"],
                "to_shot": next_s["shot_index"],
                "from_run": prev_run["id"],
                "to_run": next_run["id"],
                **info,
            }
        )

    lines = [f"Built {len(seams)} seam sheet(s), {len(breaks)} break(s)."]
    for sm in seams:
        lines.append(f"  #{sm['from_shot']:02d} -> #{sm['to_shot']:02d}: {sm['out_png']}")
    for br in breaks:
        lines.append(f"BREAK: {br}")
    common._emit({"seams": seams, "breaks": breaks}, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_trim(args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {}
    if args.start is not None:
        payload["trim_start_sec"] = args.start
    if args.clear_end:
        payload["trim_end_sec"] = None
    elif args.end is not None:
        payload["trim_end_sec"] = args.end
    if not payload:
        raise StudioClientError("Provide --start, --end, or --clear-end.")

    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        updated = client.update_shot(shot["id"], payload)
        warns = common._downstream_continuity_warnings(proj, shot)

    out = {
        "shot_id": updated["id"],
        "shot_index": updated["shot_index"],
        "trim_start_sec": updated.get("trim_start_sec", 0.0),
        "trim_end_sec": updated.get("trim_end_sec"),
        "depth_incremented": False,
        "warnings": warns,
    }
    lines = [
        f"Trimmed shot #{updated['shot_index']} (absolute range): [{out['trim_start_sec']}, {out['trim_end_sec']}] (depth unchanged)."
    ] + [f"WARN: {w}" for w in warns]
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    ins = sub.add_parser("inspect-shot", parents=[parent], help="Download video and build 5-panel semantic Contact Sheet PNG.")
    ins.add_argument("project")
    ins.add_argument("--shot", required=True)
    ins.add_argument("--run", default=None)
    ins.add_argument("--out", default=None)
    ins.add_argument(
        "--dense",
        nargs="?",
        const=0.5,
        type=float,
        default=None,
        help="Sample dense timestamped grid every N seconds (default 0.5s when flag passed without value).",
    )

    inr = sub.add_parser("inspect-reel", parents=[parent], help="Build adjacent seam comparison PNGs and report missing breaks.")
    inr.add_argument("project")
    inr.add_argument("--out-dir", default=None)

    qa = sub.add_parser(
        "qa-shot",
        parents=[parent],
        help="Two-stage uncensored video QA (Stage 1 FFmpeg+ROI board, Stage 2 VLM judge -> 9 failure_tags).",
    )
    qa.add_argument("project", nargs="?", default=None, help="Optional project_id (omit when passing --video).")
    qa.add_argument("--shot", default=None, help="Shot index (1-based) or shot_id (required with project).")
    qa.add_argument("--run", default=None, help="Optional run_id override.")
    qa.add_argument("--video", default=None, help="Standalone local MP4 path (no STUDIO_API_KEY needed).")
    qa.add_argument("--anchor", action="append", default=[], help="Repeatable local anchor image path for identity/scene checks.")
    qa.add_argument("--expected", default=None, help="Expected shot action/dialogue/characters text.")
    qa.add_argument("--trim-start", type=float, default=None)
    qa.add_argument("--trim-end", type=float, default=None)
    qa.add_argument("--out-dir", default=None)
    qa.add_argument("--log-jsonl", default=None)
    qa.add_argument("--stage1-only", action="store_true", help="Run deterministic Stage 1 screening only (no VLM call).")
    qa.add_argument("--write-tags", action="store_true", help="Persist detected failure_tags onto the Studio video run (project mode only).")
    qa.add_argument("--vlm-url", default=DEFAULT_VLM_URL)
    qa.add_argument("--vlm-model", default=DEFAULT_VLM_MODEL)

    tr = sub.add_parser("trim", parents=[parent], help="Update absolute trim_start_sec / trim_end_sec (does NOT increment depth).")
    tr.add_argument("project")
    tr.add_argument("--shot", required=True)
    tr.add_argument("--start", type=float, default=None)
    tr.add_argument("--end", type=float, default=None)
    tr.add_argument("--clear-end", action="store_true")
