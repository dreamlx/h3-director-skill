"""CLI commands for shot patching, previewing, revising, asset/video generation, and selection."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from agent_kit.blueprint import TIER_MAP, estimate_shot_cost_usd
from agent_kit.client import StudioClientError
from agent_kit.ledger import LedgerError
from studio_shared.asset_kinds import (
    ASSET_KIND_VOICE_REF,
    GENERAL_R2V_IMAGE_KINDS,
    MEDIA_IMAGE_KINDS,
)
from studio_shared.pricing import estimate_image_operation_cost, resolve_keyframe_sizes

from . import common


def cmd_patch_shot(args: argparse.Namespace) -> int:
    patch: dict[str, Any] = {}
    if args.json_patch:
        raw_patch = common._load_json_object_file(args.json_patch, "--json-patch")
        unknown_keys = sorted(k for k in raw_patch.keys() if k not in common.ALLOWED_SHOT_PATCH_FIELDS)
        if unknown_keys:
            raise StudioClientError(
                f"Unknown shot patch field(s): {unknown_keys}. Allowed: {sorted(common.ALLOWED_SHOT_PATCH_FIELDS)}"
            )
        patch.update(raw_patch)

    framing_id = getattr(args, "framing", None)
    if framing_id and (args.camera is not None or args.action is not None):
        raise StudioClientError("Cannot combine --framing with --camera or --action.")

    clear_override = bool(getattr(args, "clear_override", False))
    expected_updated_at = getattr(args, "expected_updated_at", None)
    if expected_updated_at is not None:
        if not math.isfinite(float(expected_updated_at)):
            raise StudioClientError("--expected-updated-at must be a finite number.")
        patch["expected_updated_at"] = float(expected_updated_at)

    field_flags = {
        "title_zh": args.title,
        "story_beat_zh": args.beat,
        "duration": args.duration,
        "camera_zh": args.camera,
        "start_state_en": args.start,
        "action_en": args.action,
        "end_state_en": args.end,
        "handoff_from_prev": getattr(args, "handoff", None),
        "dialogue_speaker": args.speaker,
        "dialogue_text": args.dialogue,
        "audio_en": args.audio,
        "music_en": args.music,
        "mode": args.mode,
        "style_override_mode": getattr(args, "style_override", None),
        "style_override_en": getattr(args, "style_override_en", None),
    }
    for col, val in field_flags.items():
        if val is not None:
            patch[col] = val

    if clear_override:
        patch["prompt_override_en"] = ""

    warnings: list[str] = []
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        if framing_id:
            from studio_shared.framing_catalog import apply_framing_card_to_shot, load_framing_catalog

            cards = list(load_framing_catalog().get("cards") or [])
            card = next((c for c in cards if c.get("id") == framing_id), None)
            if card is None:
                valid_ids = ", ".join(str(c.get("id")) for c in cards)
                raise StudioClientError(
                    f"Unknown framing card id {framing_id!r}. Valid IDs: {valid_ids}"
                )
            effective_shot = {**shot, **patch}
            framing_res = apply_framing_card_to_shot(effective_shot, card)
            json_clears_override = (
                "prompt_override_en" in patch
                and not str(patch.get("prompt_override_en") or "").strip()
            )
            if framing_res["has_override"] and not clear_override and not json_clears_override:
                raise StudioClientError(
                    f"Shot #{shot['shot_index']} has prompt_override_en set; pass --clear-override to apply framing card {framing_id!r}."
                )
            patch["camera_zh"] = framing_res["camera_zh"]
            patch["action_en"] = framing_res["action_en"]
            if framing_res["conflicting_motion_hint"]:
                warnings.append("Existing action_en contains camera motion words; verify consistency with the new framing.")
            if framing_res["is_fixed_frame_i2v"]:
                warnings.append("Shot is i2v with fixed first/last frame; framing updates text directive only.")
            if framing_res["preserved_legacy_body"]:
                warnings.append("Legacy video_prompt_en body preserved below the new Camera: line.")
        if args.assets is not None:
            tokens = [t.strip() for t in args.assets.split(",") if t.strip()]
            assets = proj.get("assets") or []
            by_id = {str(a["id"]): str(a["id"]) for a in assets}
            by_name = {str(a["name"]): str(a["id"]) for a in assets}
            resolved_ids: list[str] = []
            for tok in tokens:
                if tok in by_id:
                    aid = by_id[tok]
                elif tok in by_name:
                    aid = by_name[tok]
                else:
                    raise StudioClientError(f"Unknown asset name or ID: {tok!r}")
                if aid not in resolved_ids:
                    resolved_ids.append(aid)
            patch["asset_ids"] = resolved_ids
        if getattr(args, "video_asset_ids", None) is not None:
            raw_v = args.video_asset_ids.strip()
            if not raw_v:
                patch["video_asset_ids"] = []
            else:
                v_tokens = [t.strip() for t in raw_v.split(",") if t.strip()]
                assets = proj.get("assets") or []
                rv_assets = [a for a in assets if a.get("kind") == "ref_video"]
                rv_by_id = {str(a["id"]): str(a["id"]) for a in rv_assets}
                rv_by_name = {str(a["name"]): str(a["id"]) for a in rv_assets}
                resolved_vids: list[str] = []
                for tok in v_tokens:
                    if tok in rv_by_id:
                        vid = rv_by_id[tok]
                    elif tok in rv_by_name:
                        vid = rv_by_name[tok]
                    else:
                        raise StudioClientError(
                            f"Unknown or non-ref_video asset name/ID: {tok!r}"
                        )
                    if vid not in resolved_vids:
                        resolved_vids.append(vid)
                patch["video_asset_ids"] = resolved_vids
        for flag_name, field_name in (
            ("first_frame", "first_frame_asset_id"),
            ("last_frame", "last_frame_asset_id"),
        ):
            raw_frame = getattr(args, flag_name, None)
            if raw_frame is not None:
                tok = str(raw_frame).strip()
                if not tok:
                    patch[field_name] = None
                else:
                    found_f = common._find_asset(proj, tok)
                    if found_f.get("kind") not in MEDIA_IMAGE_KINDS:
                        raise StudioClientError(
                            f"Asset {tok!r} has kind={found_f.get('kind')!r}; --{flag_name.replace('_', '-')} requires an image asset."
                        )
                    patch[field_name] = str(found_f["id"])
        raw_audio = getattr(args, "audio_asset", None)
        if raw_audio is not None:
            tok = str(raw_audio).strip()
            if not tok:
                patch["audio_asset_id"] = None
            else:
                found_au = common._find_asset(proj, tok)
                if found_au.get("kind") != ASSET_KIND_VOICE_REF:
                    raise StudioClientError(
                        f"Asset {tok!r} has kind={found_au.get('kind')!r}; --audio-asset requires a voice_ref asset."
                    )
                patch["audio_asset_id"] = str(found_au["id"])
        if not patch:
            raise StudioClientError("Provide at least one field flag, --framing, --clear-override, or --json-patch.")
        updated = client.update_shot(shot["id"], patch)

    out: dict[str, Any] = {
        "shot_id": updated["id"],
        "shot_index": updated["shot_index"],
        "patched_fields": sorted(patch.keys()),
        "depth_incremented": False,
        "shot": updated,
    }
    if warnings:
        out["warnings"] = warnings
    lines = [f"Patched shot #{updated['shot_index']} fields={out['patched_fields']} (depth unchanged)."]
    for w in warnings:
        lines.append(f"WARN: {w}")
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_compile_preview(args: argparse.Namespace) -> int:
    has_shot = bool(args.shot)
    has_asset = bool(args.asset)
    if has_shot == has_asset:
        raise StudioClientError("Provide exactly one of --shot or --asset.")
    raw_prompt_flag = bool(getattr(args, "raw_prompt", False))
    prompt_override = common._resolve_prompt_arg(
        getattr(args, "prompt", None), getattr(args, "prompt_file", None)
    )

    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        if has_shot:
            if prompt_override is not None and not raw_prompt_flag:
                raise StudioClientError(
                    "--prompt / --prompt-file on compile-preview --shot requires --raw-prompt."
                )
            shot = common._find_shot(proj, str(args.shot))
            payload: dict[str, Any] = {
                "model": args.model or "MiniMax-H3-Turbo4",
                "resolution": args.resolution or "480P",
                "duration": args.duration if args.duration is not None else int(shot.get("duration") or 5),
                "mode": args.mode or shot.get("mode") or "r2v",
            }
            if raw_prompt_flag:
                payload["raw_prompt"] = True
                if prompt_override is not None:
                    payload["raw_prompt_text"] = prompt_override
            pf = client.preflight_shot(shot["id"], payload)
            out = {
                "target": "shot",
                "shot_id": shot["id"],
                "shot_index": shot["shot_index"],
                "ok": pf.get("ok"),
                "prompt_source": pf.get("prompt_source"),
                "raw_prompt_mode": bool(pf.get("raw_prompt_mode")),
                "effective_ratio": pf.get("effective_ratio"),
                "expected_output_ratio": pf.get("expected_output_ratio"),
                "expected_output_ratio_source": pf.get("expected_output_ratio_source"),
                "expected_output_ratio_note_zh": pf.get("expected_output_ratio_note_zh"),
                "first_frame_dimensions": pf.get("first_frame_dimensions"),
                "hard_errors": pf.get("hard_errors") or [],
                "soft_warnings": pf.get("soft_warnings") or [],
                "estimated_cost_usd": pf.get("estimated_cost_usd"),
                "prehold_cost_usd": pf.get("prehold_cost_usd"),
                "ready_refs": pf.get("ready_refs") or [],
                "ready_videos": pf.get("ready_videos") or [],
                "ready_audios": pf.get("ready_audios") or [],
                "final_prompt": pf.get("final_prompt") or "",
                "applied_style_line": pf.get("applied_style_line") or "",
                "routing_advice": pf.get("routing_advice"),
            }
            common._emit(out, as_json=args.json, text=out["final_prompt"])
            return 0

        # Asset compile-preview
        token = str(args.asset).strip()
        assets = proj.get("assets") or []
        asset = next(
            (a for a in assets if str(a["id"]) == token or str(a["name"]) == token),
            None,
        )
        if not asset:
            raise StudioClientError(f"Asset not found in project: {token!r}")
        body: dict[str, Any] = {}
        if args.model:
            body["model"] = args.model
        if raw_prompt_flag:
            body["raw_prompt"] = True
        if prompt_override is not None:
            body["prompt_en"] = prompt_override
        if args.turnaround_json:
            body["turnaround_4view"] = common._load_json_object_file(
                args.turnaround_json, "--turnaround-json"
            )
        res = client.compile_preview_asset(asset["id"], body)
        out = {
            "target": "asset",
            "asset_id": asset["id"],
            "name": asset["name"],
            "model": res.get("model"),
            "asset_format": res.get("asset_format"),
            "effective_ratio": res.get("effective_ratio"),
            "raw_prompt_mode": bool(res.get("raw_prompt_mode")),
            "compiled_prompt": res.get("compiled_prompt") or "",
            "effective_params": res.get("effective_params") or {},
            "token_advisory": res.get("token_advisory"),
            "warnings": res.get("warnings") or [],
        }
        common._emit(out, as_json=args.json, text=out["compiled_prompt"])
        return 0


def _retake_plan_lines(plan: dict[str, Any]) -> list[str]:
    lines = ["改拍计划与影响确认（整镜重做）"]
    for beat in plan.get("beats", []):
        lines.append(
            f"Beat {beat.get('beat_id')} {beat.get('target_window_sec')}s "
            f"[{beat.get('change')}] {beat.get('summary_zh') or beat.get('action_en')}"
        )
    for conflict in plan.get("time_conflicts", []):
        level = "BLOCKING" if conflict.get("blocking") else "WARNING"
        lines.append(f"[{level}] {conflict['code']} {conflict['message_zh']}")
    for option in plan.get("resolutions", []):
        manual = "手动 " if option["manual_required"] else ""
        lines.append(f"{option['id']} {option['label_zh']} ({manual}{option['paid_generations']} 次付费生成)")
    for material in plan.get("materials", []):
        digest = (material.get("media_digest") or "-").removeprefix("sha256:")[:12]
        lines.append(
            f"{material.get('device_slot') or '-'} {material.get('subject_tag') or ''} "
            f"{material['asset_id']} [{material['diff_status']}] role={material.get('role')} digest={digest} "
            f"source={material.get('source_trim_sec')} target={material.get('target_active_window_sec')} "
            f"cut={material.get('final_cut_window_sec')}"
        )
    for warning in plan.get("warnings", []):
        lines.append(f"[{warning['severity'].upper()}] {warning['code']} {warning['message_zh']}")
        if warning.get("slot_mapping_diff"):
            lines.append(f"  {warning['slot_mapping_diff']}")
    for tier in ("guaranteed", "best_effort", "unsupported"):
        lines.append(f"{tier}:")
        for item in plan["guarantees"][tier]:
            lines.append(f"  {item['label_zh']} — {item['detail_zh']}")
    impact = plan["impact_and_cost"]
    lines.append(
        f"redo_scope={impact['redo_scope']} estimated_cost_usd={impact.get('estimated_cost_usd')} "
        f"prehold_cost_usd={impact.get('prehold_cost_usd')} "
        f"{impact.get('model', '')} {impact.get('resolution', '')}"
    )
    if impact.get("estimated_cost_range_usd") is not None:
        lines.append(f"estimated_cost_range_usd={impact['estimated_cost_range_usd']}")
    for stale in impact.get("downstream_stale_warnings", []):
        lines.append(
            f"下游 #{stale['shot_index']} {stale['shot_id']} {stale['title_zh']} "
            f"{stale['ref_field']}={stale['asset_id']} {stale['reason_zh']}"
        )
    return lines


def cmd_revise_shot(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        res = client.revise_shot(
            shot["id"],
            {
                "instruction": args.instruction,
                "dry_run": bool(args.dry_run),
                "clear_override": bool(getattr(args, "clear_override", False)),
            },
        )
    status = "DRY-RUN (not applied)" if not res.get("applied") else "APPLIED"
    proposed = res.get("proposed_patch") or {}
    lines = [
        f"Revise shot #{shot['shot_index']} [{status}]: {res.get('change_summary_zh')}",
        f"Proposed fields={sorted(proposed.keys())} duration={proposed.get('duration', shot.get('duration'))}s camera={proposed.get('camera_zh', shot.get('camera_zh'))}",
    ]
    if not args.json and res.get("retake_plan"):
        lines.extend(_retake_plan_lines(res["retake_plan"]))
    common._emit(res, as_json=args.json, text="\n".join(lines))
    return 0


def _enrich_asset_dry_run_preview(
    client: Any,
    asset_id: str,
    preview_body: dict[str, Any],
    raw_prompt_flag: bool,
    entry: dict[str, Any],
) -> None:
    try:
        prev = client.compile_preview_asset(asset_id, preview_body)
        if isinstance(prev, dict):
            cp_text = str(prev.get("compiled_prompt") or "")
            entry["raw_prompt_mode"] = bool(prev.get("raw_prompt_mode"))
            entry["compiled_prompt"] = cp_text
            entry["compiled_prompt_sha256"] = hashlib.sha256(
                cp_text.encode("utf-8")
            ).hexdigest()
            if prev.get("model") is not None:
                entry["model"] = prev.get("model")
            if prev.get("effective_ratio") is not None:
                entry["effective_ratio"] = prev.get("effective_ratio")
            eff_params = prev.get("effective_params") or {}
            if isinstance(eff_params, dict) and eff_params.get("size") is not None:
                entry["provider_size"] = eff_params.get("size")
            if prev.get("token_advisory") is not None:
                entry["token_advisory"] = prev.get("token_advisory")
    except StudioClientError as exc:
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            raise
    except Exception:
        pass
    if raw_prompt_flag:
        entry["note"] = "Raw passthrough strips leading/trailing whitespace (including final newline) and control chars."


def cmd_assets_gen(args: argparse.Namespace) -> int:
    prompt_arg = common._resolve_prompt_arg(
        getattr(args, "prompt", None), getattr(args, "prompt_file", None)
    )
    raw_prompt_flag = bool(getattr(args, "raw_prompt", False))
    seed_arg = getattr(args, "seed", None)
    turnaround_json_arg = getattr(args, "turnaround_json", None)
    n_arg = getattr(args, "n", None)
    output_format_arg = str(getattr(args, "output_format", None) or "png").strip().lower()
    purpose_arg = getattr(args, "purpose", None)
    wait_flag = bool(getattr(args, "wait", False))
    receipt_key = common.image_retry_key(args)
    if receipt_key is not None and (not args.asset_id or args.all):
        raise StudioClientError("Recovering an existing key requires --asset-id and cannot use --all or --dry-run.")
    poll_sec = float(getattr(args, "poll_sec", 2.0))
    timeout_sec = float(getattr(args, "timeout_sec", common.IMAGE_JOB_WAIT_SEC))

    if args.all and (turnaround_json_arg or prompt_arg is not None or seed_arg is not None or raw_prompt_flag):
        raise StudioClientError("Cannot combine --all with --turnaround-json, --prompt, --prompt-file, --raw-prompt, or --seed.")
    if turnaround_json_arg and (prompt_arg is not None or raw_prompt_flag):
        raise StudioClientError("Cannot combine --turnaround-json with --prompt/--prompt-file/--raw-prompt (turnaround compiles its own 4-view prompt).")
    if (turnaround_json_arg or prompt_arg is not None or raw_prompt_flag) and not args.asset_id:
        raise StudioClientError("--turnaround-json, --prompt, --prompt-file, and --raw-prompt require an explicit --asset-id.")

    turnaround_spec: dict[str, Any] | None = None
    if turnaround_json_arg:
        if purpose_arg not in (None, "turnaround_4view"):
            raise StudioClientError("--turnaround-json requires --purpose turnaround_4view when --purpose is set.")
        turnaround_spec = common._load_json_object_file(turnaround_json_arg, "--turnaround-json")

    legacy_sync_options = (
        n_arg is None and purpose_arg is None and output_format_arg == "png" and not wait_flag
        and getattr(args, "apply_policy", None) is None and receipt_key is None
        and (turnaround_spec is not None or prompt_arg is not None or seed_arg is not None)
    )
    eff_n = int(n_arg) if n_arg is not None else 1
    eff_purpose = purpose_arg or ("turnaround_4view" if turnaround_spec is not None else "portrait")
    apply_policy = getattr(args, "apply_policy", None)
    if eff_purpose == "turnaround_4view":
        if apply_policy not in (None, "replace_if_unmodified"):
            raise StudioClientError("Four-view turnarounds require --apply-policy replace_if_unmodified.")
        apply_policy = "replace_if_unmodified"
    apply_policy = apply_policy or "auto_if_empty"
    if apply_policy == "replace_if_unmodified" and not args.asset_id:
        raise StudioClientError("Replacing the primary image requires an explicit --asset-id.")

    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        anchors = [a for a in (proj.get("assets") or []) if a["kind"] in ("character", "environment")]
        ledger = common.get_ledger(args)
        if args.asset_id:
            found = common._find_asset(proj, args.asset_id)
            if found.get("kind") not in ("character", "environment"):
                raise StudioClientError(
                    f"Asset '{args.asset_id}' has kind={found.get('kind')!r}; assets-gen supports only character/environment."
                )
            targets = [found]
        elif not args.all:
            pending_ids = ledger.pending_image_asset_ids(proj["id"]) if not args.dry_run else set()
            targets = [a for a in anchors if not a.get("file_exists") or a["id"] in pending_ids]
        else:
            targets = anchors

        image_config = client.config() if targets else {}
        image_api_mode = common.get_image_api_mode(client, image_config)
        jobs_out: list[dict[str, Any]] = []
        has_error = False
        stopped_unknown_submit = False
        for a in targets:
            requested_model = args.model or ("MiniMax-H3-Image" if turnaround_spec is not None else None)
            image_model = common.resolve_asset_image_model(client, a, requested_model, image_config)
            legacy_sync = legacy_sync_options and image_model != "MiniMax-H3-Image"
            pricing = estimate_image_operation_cost(
                "generate",
                n=eff_n,
                image_api_mode=image_api_mode if image_model == "MiniMax-H3-Image" else "v1",
                model=image_model,
            )
            idem_key = receipt_key or f"cli-agen-{uuid.uuid4().hex[:12]}"
            job_payload: dict[str, Any] = {
                "idempotency_key": idem_key,
                "n": eff_n,
                "casting_purpose": eff_purpose,
                "apply_policy": apply_policy,
            }
            if apply_policy == "replace_if_unmodified":
                if a.get("updated_at") is None:
                    raise StudioClientError(f"Asset '{a['id']}' has no version for primary replacement.")
                job_payload["expected_asset_updated_at"] = float(a["updated_at"])
            elif a.get("updated_at") is not None:
                job_payload["expected_updated_at"] = float(a["updated_at"])
            if turnaround_spec is not None:
                job_payload["turnaround_4view"] = turnaround_spec
                job_payload["model"] = args.model or "MiniMax-H3-Image"
            elif args.model:
                job_payload["model"] = args.model
            if prompt_arg is not None:
                job_payload["prompt_en"] = prompt_arg
            if raw_prompt_flag:
                job_payload["raw_prompt"] = True
            if output_format_arg != "png":
                job_payload["output_format"] = output_format_arg
            if seed_arg is not None:
                job_payload["seed"] = int(seed_arg)

            if args.dry_run:
                entry: dict[str, Any] = {
                    "asset_id": a["id"],
                    "name": a["name"],
                    "kind": a["kind"],
                    "n": eff_n,
                    "output_format": output_format_arg,
                    "casting_purpose": eff_purpose,
                    "apply_policy": apply_policy,
                    "asset_format": "turnaround_4view" if eff_purpose == "turnaround_4view" else a.get("asset_format"),
                    "raw_prompt": raw_prompt_flag,
                    "pricing": pricing,
                    "estimate_status": pricing.get("estimate_status"),
                    "dry_run": True,
                }
                preview_body = {
                    k: job_payload[k]
                    for k in ("casting_purpose", "turnaround_4view", "model", "prompt_en", "raw_prompt", "seed")
                    if k in job_payload
                }
                _enrich_asset_dry_run_preview(client, a["id"], preview_body, raw_prompt_flag, entry)
                jobs_out.append(entry)
                continue

            if legacy_sync:
                intent = ledger.record_image_operation(
                    project_id=proj["id"], target_type="asset", target_id=str(a["id"]),
                    operation="generate_sync", idempotency_key=idem_key, requested_n=eff_n,
                    pricing=pricing, state="submitting", budget_usd=getattr(args, "budget_usd", None),
                    reuse_unbound_submission=True,
                )
                if intent["idempotency_key"] != idem_key:
                    resp = common.recover_unbound_image_job(
                        client, ledger, intent["idempotency_key"], expected_intent=intent,
                    )
                    resp = {**resp, "recovered": True}
                else:
                    payload_fields = ("turnaround_4view", "model", "prompt_en", "raw_prompt", "seed")
                    legacy_payload = {key: job_payload[key] for key in payload_fields if key in job_payload}
                    try:
                        updated = client.generate_asset(a["id"], legacy_payload)
                    except StudioClientError as exc:
                        uncertain = exc.uncertain_submit or exc.status_code in (None, 408) or exc.status_code >= 500
                        ledger.update_image_operation_status(
                            idem_key, "unknown_submit" if uncertain else "failed",
                            error_message=str(exc), only_unbound=True,
                        )
                        if not uncertain:
                            raise
                        raise StudioClientError(
                            f"Legacy asset generation submission UNCERTAIN for {a['id']}. Check Studio and upstream billing. {exc}",
                            status_code=exc.status_code, uncertain_submit=True, code=exc.code, context=exc.context,
                        ) from exc
                    ledger.update_image_operation_status(idem_key, "succeeded", only_unbound=True)
                    run = updated.get("current_image_run") or {}
                    jobs_out.append({
                        "asset_id": updated["id"],
                        "name": updated["name"],
                        "image_model": updated.get("image_model"),
                        "asset_format": updated.get("asset_format"),
                        "elapsed_sec": updated.get("elapsed_sec"),
                        "effective_params": run.get("effective_params"),
                        "image_url": updated.get("image_url"),
                    })
                    continue
            else:
                resp = common.submit_cli_image_job(
                    client, ledger, args, project_id=proj["id"], target_type="asset", target_id=str(a["id"]),
                    operation="generate", payload=job_payload, pricing=pricing,
                    submit=lambda body: client.submit_asset_generate_job(a["id"], body),
                    retry_command=("studio", "assets-gen", proj["id"], "--asset-id", a["id"]),
                )

            job_id = resp["job_id"]
            eff_pricing = resp.get("pricing") or pricing
            init_status = resp["status"]
            recovered = bool(resp.get("recovered"))

            entry: dict[str, Any] = {
                "asset_id": a["id"],
                "name": a["name"],
                "job_id": job_id,
                "status": init_status,
                "requested_n": eff_n,
                "casting_purpose": eff_purpose,
                "pricing": eff_pricing,
                "poll_url": resp.get("poll_url") or f"/api/image-jobs/{job_id}",
            }
            if recovered:
                entry.update(resp, recovered=True)
            if wait_flag and job_id:
                final_job, timed_out = common.poll_image_job(
                    client,
                    job_id,
                    timeout_sec=timeout_sec,
                    poll_sec=poll_sec,
                    initial_job=resp if init_status in common.TERMINAL_IMAGE_JOB_STATES else None,
                )
                entry.update(final_job)
                ledger.reconcile_image_job(final_job)
                if timed_out:
                    entry["timed_out"] = True
                    has_error = True
                else:
                    st = str(final_job.get("status") or "failed")
                    if st == "unknown_submit":
                        has_error = True
                        stopped_unknown_submit = True
                    elif st not in ("succeeded", "partial"):
                        has_error = True
            elif init_status == "unknown_submit":
                has_error = True
                stopped_unknown_submit = True
            elif recovered and init_status in ("failed", "download_failed"):
                has_error = True

            jobs_out.append(entry)
            if stopped_unknown_submit:
                break

    tip = "Tip: Do NOT chain-edit H3-Image anchors >10 times or reuse the same seed for i2i."
    lines = [f"Asset generate-jobs ({len(jobs_out)}):"]
    for item in jobs_out:
        if item.get("dry_run"):
            lines.append(
                f"  - DRY RUN {item['name']} ({item['asset_id']}): n={item['n']} purpose={item['casting_purpose']} "
                f"size={item.get('provider_size') or '-'} estimate_status={item.get('estimate_status') or '-'} "
                f"{common.format_pricing_note(item.get('pricing'))}"
            )
        elif "job_id" not in item:
            lines.append(f"  - {item['name']} ({item['asset_id']}): {item.get('image_model')} [{item.get('asset_format') or 'standard'}]")
        elif wait_flag or item.get("status") in common.TERMINAL_IMAGE_JOB_STATES:
            lines.append(f"  - {item['name']} ({item['asset_id']}):")
            for sub_line in common.format_image_job_summary_lines(item):
                lines.append(f"    {sub_line}")
            if item.get("timed_out"):
                lines.append(
                    f"    WAIT TIMEOUT: job {item.get('job_id')} NOT resubmitted. Check `studio image-job status {item.get('job_id')}`."
                )
        else:
            lines.append(
                f"  - {item['name']} ({item['asset_id']}): job={item.get('job_id')} status={item.get('status')} n={item.get('requested_n')} {common.format_pricing_note(item.get('pricing'))}"
            )
    if stopped_unknown_submit:
        lines.append("STOPPED: Encountered unknown_submit — remaining assets were NOT submitted.")
    lines.append(tip)
    common._emit(
        {
            "project_id": args.project,
            "jobs": jobs_out,
            "generated": jobs_out,
            "stopped_unknown_submit": stopped_unknown_submit,
            "tip": tip,
        },
        as_json=args.json,
        text="\n".join(lines),
    )
    return 1 if has_error else 0


def cmd_compose_keyframe(args: argparse.Namespace) -> int:
    common.image_retry_key(args)
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, str(args.shot))
        project_ratio = str(proj.get("ratio") or "")
        try:
            size_info = resolve_keyframe_sizes(project_ratio)
        except ValueError as exc:
            raise StudioClientError(
                f"Unsupported project ratio for keyframe compose: {project_ratio!r}"
            ) from exc

        refs_payload: list[dict[str, str]] | None = None
        if args.refs is not None:
            raw_refs = args.refs.strip()
            if not raw_refs:
                refs_payload = []
            else:
                refs_payload = []
                valid_roles = {"character", "environment", "prop", "style"}
                for tok in (t.strip() for t in raw_refs.split(",") if t.strip()):
                    if ":" in tok:
                        a_tok, role = tok.rsplit(":", 1)
                        role = role.strip().lower()
                        if role not in valid_roles:
                            raise StudioClientError(
                                f"Invalid reference role {role!r} in {tok!r}. Allowed: {sorted(valid_roles)}."
                            )
                    else:
                        a_tok, role = tok, ""
                    found_a = common._find_asset(proj, a_tok.strip())
                    if not role:
                        role = "environment" if found_a.get("kind") == "environment" else "character"
                    refs_payload.append({"asset_id": str(found_a["id"]), "role": role})
                if not refs_payload:
                    raise StudioClientError("--refs cannot be empty.")

        if refs_payload is not None and len(refs_payload) == 0:
            raise StudioClientError("--refs cannot be empty.")

        if refs_payload is not None:
            eff_ref_count = len(refs_payload)
        else:
            assets_by_id = {a["id"]: a for a in (proj.get("assets") or [])}
            eff_ref_count = sum(
                1
                for aid in (shot.get("asset_ids") or [])
                if (assets_by_id.get(aid) or {}).get("kind") in GENERAL_R2V_IMAGE_KINDS
            )

        pricing = estimate_image_operation_cost(
            "keyframe_compose", n=int(args.n), ref_image_count=eff_ref_count,
            image_api_mode=common.get_image_api_mode(client),
        )
        idem_key = f"cli-kf-{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "idempotency_key": idem_key,
            "slot": args.slot,
            "n": int(args.n),
            "expected_shot_updated_at": float(shot["updated_at"]),
            "references": refs_payload,
            "prompt_override_en": args.prompt,
            "auto_switch_i2v": bool(args.switch_i2v),
        }
        if getattr(args, "output_format", None) and args.output_format != "png":
            payload["output_format"] = args.output_format
        if args.dry_run:
            out = {
                "dry_run": True,
                "shot_id": shot["id"],
                "shot_index": shot.get("shot_index"),
                "request": payload,
                "ref_count": eff_ref_count,
                "keyframe_sizes": size_info,
                "pricing": pricing,
            }
            common._emit(
                out,
                as_json=args.json,
                text=(
                    f"DRY RUN compose-keyframe shot #{shot.get('shot_index')} slot={args.slot} "
                    f"n={args.n} refs={eff_ref_count} size={size_info['final_frame_size']} "
                    f"auto_switch_i2v={bool(args.switch_i2v)} {common.format_pricing_note(pricing)}"
                ),
            )
            return 0

        ledger = common.get_ledger(args)
        resp = common.submit_cli_image_job(
            client, ledger, args, project_id=proj["id"], target_type="shot_slot", target_id=str(shot["id"]),
            target_slot=args.slot, operation="keyframe_compose", payload=payload, pricing=pricing,
            submit=lambda body: client.compose_shot_keyframe(shot["id"], body),
            retry_command=("studio", "compose-keyframe", proj["id"], "--shot", shot["id"], "--slot", args.slot),
        )
        job_id = resp["job_id"]
        eff_pricing = resp.get("pricing") or pricing
        if args.wait and job_id:
            final_job, timed_out = common.poll_image_job(
                client,
                job_id,
                timeout_sec=float(args.timeout_sec),
                poll_sec=float(args.poll_sec),
                initial_job=resp if resp.get("status") in common.TERMINAL_IMAGE_JOB_STATES else None,
            )
            ledger.reconcile_image_job(final_job)
            if timed_out:
                common._emit(
                    {
                        "ok": False,
                        "timed_out": True,
                        "job_id": job_id,
                        "status": final_job.get("status"),
                        "pricing": eff_pricing,
                        "note": "Wait timed out; job was NOT resubmitted.",
                    },
                    as_json=args.json,
                    text=f"WAIT TIMEOUT for keyframe job {job_id} (NOT resubmitted). Check `studio image-job status {job_id}`.",
                )
                return 1
            lines = [
                *common.format_image_job_summary_lines(final_job),
                f"  {common.format_pricing_note(eff_pricing)}",
            ]
            common._emit(
                {**final_job, "pricing": eff_pricing},
                as_json=args.json,
                text="\n".join(lines),
            )
            return 0 if final_job.get("status") in ("succeeded", "partial") else 1

        common._emit(
            resp,
            as_json=args.json,
            text=(
                f"{'Recovered' if resp.get('recovered') else 'Submitted'} compose-keyframe job {job_id} (shot #{shot.get('shot_index')}, slot={args.slot}, "
                f"status={resp.get('status')}) {common.format_pricing_note(eff_pricing)}."
            ),
        )
        return 1 if resp.get("status") in ("failed", "unknown_submit", "download_failed") else 0


def cmd_image_job(args: argparse.Namespace) -> int:
    action = args.image_job_action
    with common.make_client(args) as client:
        ledger = common.get_ledger(args)
        if action in ("resume", "abandon"):
            if action == "abandon":
                if not args.confirm_billing_checked:
                    raise StudioClientError("Check upstream billing before passing --confirm-billing-checked.")
                job = client.abandon_image_job(args.job_id)
            else:
                job = client.resume_image_job(args.job_id)
            ledger.reconcile_image_job(job, resumed=action == "resume")
            common._emit(
                job,
                as_json=args.json,
                text="\n".join(common.format_image_job_summary_lines(job)),
            )
            return 0

        if action == "status":
            if args.idempotency_key is not None:
                expected_intent = ledger.get_image_operation_by_key(args.idempotency_key)
                if expected_intent is not None and expected_intent.get("state") in ("submitting", "unknown_submit"):
                    job = common.recover_unbound_image_job(
                        client, ledger, args.idempotency_key, expected_intent=expected_intent
                    )
                else:
                    try:
                        job = client.get_image_job_by_key(args.idempotency_key)
                    except StudioClientError as exc:
                        if exc.status_code == 404 or exc.code == "not_found":
                            next_step = (
                                f"Run `{common.cli_prog_name()} status PROJECT --json` to list known image jobs "
                                "for a project, or verify the idempotency key."
                            )
                            raise StudioClientError(
                                f"{exc} Next step: {next_step}",
                                status_code=404,
                                code="not_found",
                                context={
                                    "idempotency_key": args.idempotency_key,
                                    "next_step": next_step,
                                },
                                transport_status=exc.transport_status,
                                error_status=exc.error_status,
                            ) from exc
                        raise
                    if not common._usable_image_receipt(job):
                        raise StudioClientError(
                            f"Image job lookup did not return a usable receipt. Check `{common.image_job_lookup_command(args.idempotency_key)}`.",
                            uncertain_submit=True,
                            code="image_job_receipt_unconfirmed",
                            context={"idempotency_key": args.idempotency_key},
                        )
                    ledger.reconcile_image_job(job, idempotency_key=args.idempotency_key)
            else:
                job = client.get_image_job(args.job_id)
                ledger.reconcile_image_job(job)
            common._emit(
                job,
                as_json=args.json,
                text="\n".join(common.format_image_job_summary_lines(job)),
            )
            return 0 if job.get("status") != "unknown_submit" else 1

        if action == "wait":
            final_job, timed_out = common.poll_image_job(
                client,
                args.job_id,
                timeout_sec=float(args.timeout),
                poll_sec=float(args.poll_sec),
            )
            ledger.reconcile_image_job(final_job)
            if timed_out:
                out_to = {
                    **final_job,
                    "timed_out": True,
                    "note": "Wait timed out; job was NOT resubmitted. Poll again with `studio image-job status`.",
                }
                common._emit(
                    out_to,
                    as_json=args.json,
                    text=(
                        f"WAIT TIMEOUT for image job {args.job_id} (last status={final_job.get('status')}). "
                        "Stopped waiting without resubmitting any paid request."
                    ),
                )
                return 1
            common._emit(
                final_job,
                as_json=args.json,
                text="\n".join(common.format_image_job_summary_lines(final_job)),
            )
            return 0 if final_job.get("status") in ("succeeded", "partial") else 1

    raise StudioClientError(f"Unknown image-job action: {action}")


def _check_video_generation_gate(
    proj: dict[str, Any],
    shot: dict[str, Any],
    *,
    force_reroll: bool,
    expected_unknown_run_id: str | None,
) -> None:
    runs = [run for run in proj.get("runs") or [] if run["shot_id"] == shot["id"]]
    for statuses, code, hint in (
        (common.INFLIGHT_RUN_STATES, "video_run_inflight", "Wait for the active run to finish."),
        (
            {"download_failed"},
            "video_download_pending",
            f"Run `studio status {proj['id']} --resume` to retry the original task at no generation cost.",
        ),
    ):
        blocker = next((run for run in runs if run["status"] in statuses), None)
        if blocker:
            raise StudioClientError(
                f"Shot #{shot['shot_index']} has run {blocker['id']} in state '{blocker['status']}'. {hint}",
                code=code,
                context={"run_id": blocker["id"]},
            )

    unknown = max(
        (run for run in runs if run["status"] == "unknown_submit"),
        key=lambda run: (float(run.get("created_at") or 0.0), run["id"]),
        default=None,
    )
    if expected_unknown_run_id is not None and (
        not force_reroll or not unknown or unknown["id"] != expected_unknown_run_id
    ):
        raise StudioClientError(
            "The confirmed unknown run has changed or --force-reroll was omitted. Recheck the current shot status.",
            code="cas_conflict",
        )
    if unknown and expected_unknown_run_id is None:
        raise StudioClientError(
            f"Shot #{shot['shot_index']} has run {unknown['id']} in state 'unknown_submit'. "
            "Verify the upstream task and billing first. "
            f"If safe, pass --force-reroll --expected-unknown-run-id {unknown['id']}.",
            code="video_submit_unconfirmed",
            context={"run_id": unknown["id"]},
        )


def cmd_shot_gen(args: argparse.Namespace) -> int:
    model, resolution = TIER_MAP[args.tier]
    if getattr(args, "model", None):
        model = str(args.model).strip()
    if getattr(args, "resolution", None):
        resolution = str(args.resolution).strip()
    raw_prompt_flag = bool(getattr(args, "raw_prompt", False))
    raw_prompt_text = common._resolve_prompt_arg(
        getattr(args, "prompt", None), getattr(args, "prompt_file", None)
    )
    if raw_prompt_text is not None and not raw_prompt_flag:
        raise StudioClientError(
            "--prompt / --prompt-file on shot-gen requires --raw-prompt (or use patch-shot to update structured shot fields)."
        )
    ledger = common.get_ledger(args)
    with common.make_client(args) as client:
        cfg = client.config()
        proj = client.get_project(args.project)
        common._reconcile_ledger(ledger, proj)
        shot = common._find_shot(proj, args.shot)
        shot_id = shot["id"]
        duration = int(args.duration) if args.duration is not None else int(shot["duration"])
        mode = args.mode or shot["mode"]

        force_reroll = bool(getattr(args, "force_reroll", False))
        expected_unknown_run_id = getattr(args, "expected_unknown_run_id", None)
        _check_video_generation_gate(
            proj,
            shot,
            force_reroll=force_reroll,
            expected_unknown_run_id=expected_unknown_run_id,
        )

        # Draft-first gate for full-precision MiniMax-H3 768P/2K (never blocks $0 --dry-run preview; turbo8 bypasses draft gate)
        draft_gate_would_block = False
        needs_draft_gate = model == "MiniMax-H3" and resolution in ("768P", "2K")
        if needs_draft_gate and not args.force_skip_draft:
            has_draft = any(
                r["shot_id"] == shot_id and r["status"] == "succeeded" and r.get("resolution") == "480P"
                for r in (proj.get("runs") or [])
            )
            if not has_draft:
                draft_gate_would_block = True
                if not args.dry_run:
                    from studio_shared.pricing import estimate_video_cost

                    draft_cost = estimate_video_cost(
                        "MiniMax-H3-Turbo4",
                        "480P",
                        int(duration),
                        len(shot.get("asset_ids") or []) if mode == "r2v" else (1 if mode == "i2v" else 0),
                    )
                    skip_cost = estimate_video_cost(
                        model,
                        resolution,
                        int(duration),
                        len(shot.get("asset_ids") or []) if mode == "r2v" else (1 if mode == "i2v" else 0),
                    )
                    raise LedgerError(
                        f"Shot #{shot['shot_index']} has no succeeded 480P draft run yet. Choose one:\n"
                        f"  1) Run `--tier draft` first (est. ~${draft_cost:.3f}, recommended)\n"
                        f"  2) Pass `--tier {args.tier} --force-skip-draft` directly (est. ~${skip_cost:.3f})"
                    )

        gen_payload: dict[str, Any] = {
            "model": model,
            "resolution": resolution,
            "duration": duration,
            "mode": mode,
        }
        if force_reroll:
            gen_payload["force_reroll"] = True
        if expected_unknown_run_id is not None:
            gen_payload["expected_unknown_run_id"] = expected_unknown_run_id
        if raw_prompt_flag:
            gen_payload["raw_prompt"] = True
            if raw_prompt_text is not None:
                gen_payload["raw_prompt_text"] = raw_prompt_text
        expected_shot_updated_at = getattr(args, "expected_updated_at", None)
        if expected_shot_updated_at is None and expected_unknown_run_id is not None:
            expected_shot_updated_at = shot["updated_at"]
        if expected_shot_updated_at is not None:
            if not math.isfinite(float(expected_shot_updated_at)):
                raise StudioClientError("--expected-updated-at must be a finite number.")
            gen_payload["expected_shot_updated_at"] = float(expected_shot_updated_at)
        pf = client.preflight_shot(shot_id, gen_payload)
        if not pf.get("ok"):
            pf_errors = pf.get("hard_errors") or pf.get("errors") or []
            err_lines = []
            for e in pf_errors:
                if isinstance(e, dict):
                    msg = e.get("message_en") or e.get("message") or str(e)
                    code = e.get("code") or e.get("gate") or "error"
                    err_lines.append(f"ERROR [{code}]: {msg}")
                else:
                    err_lines.append(f"ERROR: {e}")
            common._emit(
                {"ok": False, "preflight": pf},
                as_json=args.json,
                text="Preflight failed:\n" + "\n".join(err_lines),
            )
            return 1

        est_cost = pf.get("estimated_cost_usd")
        if est_cost is None or float(est_cost) <= 0:
            # Cross-check with config pricing table; refuse unknown 0.0 pricing
            img_count = len(pf.get("ready_refs") or [])
            fallback_cost = estimate_shot_cost_usd(cfg, model, resolution, duration, img_count)
            if fallback_cost is None or fallback_cost <= 0:
                raise LedgerError(
                    f"Unknown pricing for {model} {resolution}; refusing to submit without a verifiable cost estimate."
                )
            est_cost = fallback_cost

        final_prompt_str = str(pf.get("final_prompt") or "")
        final_prompt_sha256 = hashlib.sha256(final_prompt_str.encode("utf-8")).hexdigest()
        if args.dry_run:
            pf_warnings = pf.get("soft_warnings") or pf.get("warnings") or []
            prehold_cost = float(pf.get("prehold_cost_usd") or est_cost)
            prehold_note = (
                f" (15s pre-hold=${prehold_cost:.4f})"
                if prehold_cost > float(est_cost) + 1e-6
                else ""
            )
            notes: list[str] = []
            if draft_gate_would_block:
                notes.append(
                    f"Draft gate would block live submit without --force-skip-draft (or use --tier turbo8 / run --tier draft first)."
                )
            if raw_prompt_flag:
                notes.append("Raw passthrough strips control chars and leading/trailing whitespace (including final newline).")
            ready_refs = list(pf.get("ready_refs") or [])
            refs_summary = (
                ",".join(
                    f"{r.get('role') or 'ref'}:{r.get('name') or '-'}({r.get('id') or '-'})"
                    for r in ready_refs
                )
                if ready_refs
                else "none"
            )
            common._emit(
                {
                    "dry_run": True,
                    "shot_id": shot_id,
                    "tier": args.tier,
                    "model": model,
                    "resolution": resolution,
                    "duration": duration,
                    "mode": mode,
                    "ready_refs": ready_refs,
                    "effective_ratio": pf.get("effective_ratio"),
                    "expected_output_ratio": pf.get("expected_output_ratio"),
                    "expected_output_ratio_source": pf.get("expected_output_ratio_source"),
                    "expected_output_ratio_note_zh": pf.get("expected_output_ratio_note_zh"),
                    "first_frame_dimensions": pf.get("first_frame_dimensions"),
                    "estimated_cost_usd": est_cost,
                    "prehold_cost_usd": prehold_cost,
                    "raw_prompt": raw_prompt_flag,
                    "raw_prompt_mode": bool(pf.get("raw_prompt_mode")),
                    "prompt_source": pf.get("prompt_source"),
                    "final_prompt": final_prompt_str,
                    "final_prompt_sha256": final_prompt_sha256,
                    "draft_gate_would_block": draft_gate_would_block,
                    "preflight_warnings": pf_warnings,
                    **({"note": " ".join(notes)} if notes else {}),
                },
                as_json=args.json,
                text=(
                    f"DRY RUN shot #{shot['shot_index']} ({shot_id}): {model} {resolution} {duration}s "
                    f"refs=[{refs_summary}] "
                    f"shot_ratio={pf.get('expected_output_ratio') or 'unknown'} ({pf.get('effective_ratio')}) "
                    f"est=${est_cost:.4f}{prehold_note} source={pf.get('prompt_source')} sha256={final_prompt_sha256[:12]}"
                    + (f"\nNOTE: {' '.join(notes)}" if notes else "")
                ),
            )
            return 0

        digest_src = json.dumps(
            {
                "shot_id": shot_id,
                "model": model,
                "resolution": resolution,
                "duration": duration,
                "mode": mode,
                "raw_prompt": raw_prompt_flag,
                "prompt": pf.get("final_prompt"),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        req_digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]

        if force_reroll and expected_unknown_run_id is None:
            ledger.unlock_uncertain_ops(proj["id"], shot_id, reason="explicit_force_reroll")

        prehold_cost = float(pf.get("prehold_cost_usd") or est_cost)
        budget_reserve_usd = max(float(est_cost), prehold_cost)
        op = ledger.reserve_generation(
            project_id=proj["id"],
            shot_id=shot_id,
            tier=args.tier,
            model=model,
            resolution=resolution,
            duration=duration,
            estimated_cost_usd=budget_reserve_usd,
            max_depth=args.max_depth,
            budget_usd=args.budget_usd,
            request_digest=req_digest,
            expected_unknown_run_id=expected_unknown_run_id,
        )

        gen_payload["idempotency_key"] = op["idempotency_key"]
        uncertain_ctx = {
            "operation_id": op["operation_id"],
            "idempotency_key": op["idempotency_key"],
            "project_id": proj["id"],
            "shot_id": shot_id,
            "shot_index": shot["shot_index"],
            "next_command": f"studio status {proj['id']} --resume --json",
        }
        ledger.mark_submitting(op["operation_id"])
        submit_timeout = 300.0 if (pf.get("ready_videos") or []) else 120.0
        try:
            resp = client.generate_shot(shot_id, gen_payload, timeout=submit_timeout)
        except StudioClientError as exc:
            uncertain = (
                bool(exc.uncertain_submit)
                or exc.status_code in (None, 408)
                or (exc.status_code is not None and exc.status_code >= 500)
            )
            if uncertain:
                ledger.mark_uncertain(op["operation_id"], str(exc))
                raise StudioClientError(
                    f"Submission status UNCERTAIN for op={op['operation_id']} (key={op['idempotency_key']}). "
                    "Do NOT resubmit blindly; run `status` to reconcile.",
                    status_code=exc.status_code,
                    uncertain_submit=True,
                    code=exc.code or "video_submit_uncertain",
                    transport_status=exc.transport_status,
                    context={**(exc.context or {}), **uncertain_ctx},
                ) from exc
            ledger.update_operation_status(op["operation_id"], "failed", error_message=str(exc))
            raise

        run = resp.get("run") if isinstance(resp, dict) else None
        if not isinstance(run, dict) or not run.get("id") or not run.get("status"):
            ledger.mark_uncertain(op["operation_id"], "malformed_generate_response: missing run receipt")
            raise StudioClientError(
                f"Submission receipt INCOMPLETE for op={op['operation_id']} (key={op['idempotency_key']}). "
                "Do NOT resubmit blindly; run `status` to reconcile.",
                status_code=200,
                uncertain_submit=True,
                code="video_submit_receipt_missing",
                context=uncertain_ctx,
            )
        dedup = bool(resp.get("deduplicated"))
        ledger.mark_acknowledged(op["operation_id"], run["id"], deduplicated=dedup)

        final_run = run
        latest_proj: dict[str, Any] | None = None
        timed_out = False
        if args.wait and run.get("status") not in common.TERMINAL_RUN_STATES:
            deadline = time.time() + max(5, args.timeout_sec)
            while time.time() < deadline:
                time.sleep(max(1.0, args.poll_sec))
                cur_proj = client.get_project(proj["id"])
                latest_proj = cur_proj
                found = next((r for r in (cur_proj.get("runs") or []) if r["id"] == run["id"]), None)
                if found:
                    final_run = found
                    if found["status"] in common.TERMINAL_RUN_STATES:
                        break
            if final_run.get("status") not in common.TERMINAL_RUN_STATES:
                timed_out = True

        stopped_needing_review = final_run["status"] in common.RECOVERY_RUN_STATES | {"superseded"}
        if latest_proj is None and not stopped_needing_review:
            try:
                latest_proj = client.get_project(proj["id"])
            except RuntimeError:
                pass
        if latest_proj is not None:
            common._reconcile_ledger(ledger, latest_proj)
        if final_run["status"] in common.TERMINAL_RUN_STATES:
            common._reconcile_ledger(ledger, {"id": proj["id"], "runs": [final_run]})

        selection_snapshot = latest_proj or (proj if stopped_needing_review else {})
        latest_shot = next(
            (s for s in selection_snapshot.get("shots") or [] if s.get("id") == shot_id),
            None,
        )
        active_run_id = latest_shot.get("active_run_id") if latest_shot else None
        selected = active_run_id == final_run["id"] if latest_shot else None

        newer_unselected = bool(selected is False and final_run.get("status") == "succeeded")
        if selected is True:
            selected_text = "selected=true"
        elif selected is False:
            selected_text = f"selected=false (active={active_run_id or 'none'})"
        else:
            selected_text = "selected=unknown"

        if timed_out:
            note = (
                f"Wait timed out; video generation was NOT resubmitted (last status={final_run['status']}). "
                f"Check progress with `studio status {proj['id']}`."
            )
        elif final_run["status"] == "download_failed":
            note = f"Retry the original download at no generation cost with `studio status {proj['id']} --resume`."
        elif final_run["status"] == "unknown_submit":
            note = f"Check `studio status {proj['id']} --resume` and verify upstream before attempting a reroll."
        elif final_run["status"] == "superseded":
            note = f"This run was replaced. See the current shot status with `studio status {proj['id']}`."
        elif newer_unselected:
            note = (
                f"WARNING: New succeeded run {final_run['id']} was NOT auto-selected; "
                f"shot #{shot['shot_index']} is still using active_run_id={active_run_id or 'none'}. "
                f"Export will use the old run until you run: "
                f"studio select-run {proj['id']} --shot {shot['shot_index']} --run {final_run['id']}"
            )
        else:
            note = (
                f"Remember: if you prefer this run over the currently selected one, run "
                f"`studio select-run {proj['id']} --shot {shot['shot_index']} --run {final_run['id']}`."
            )
        out = {
            "project_id": proj["id"],
            "shot_index": shot["shot_index"],
            "shot_id": shot_id,
            "operation_id": op["operation_id"],
            "depth": op["depth"],
            "deduplicated": dedup,
            "active_run_id": active_run_id,
            "selected": selected,
            "newer_unselected_candidate": newer_unselected,
            "prompt_source": pf.get("prompt_source"),
            "raw_prompt_mode": bool(pf.get("raw_prompt_mode")),
            "final_prompt_sha256": final_prompt_sha256,
            "run": {
                "id": final_run["id"],
                "status": final_run["status"],
                "model": final_run.get("model"),
                "resolution": final_run.get("resolution"),
                "elapsed_sec": final_run.get("elapsed_sec"),
                "estimated_cost_usd": final_run.get("estimated_cost_usd"),
                "error_message": final_run.get("error_message"),
            },
            "note": note,
        }
        if timed_out:
            out["timed_out"] = True
            text_out = (
                f"WAIT TIMEOUT for shot #{shot['shot_index']} run={final_run['id']} "
                f"(last status={final_run['status']}). Stopped waiting without resubmitting any paid request.\n{note}"
            )
        else:
            text_out = (
                f"Shot #{shot['shot_index']} run={final_run['id']} status={final_run['status']} "
                f"depth={op['depth']}/{args.max_depth} dedup={dedup} {selected_text}\n{note}"
            )
        common._emit(
            out,
            as_json=args.json,
            text=text_out,
        )
        if timed_out:
            return 1
        return 0 if final_run["status"] in common.INFLIGHT_RUN_STATES | {"succeeded"} else 1


def cmd_select_run(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        run = common._pick_run_for_shot(proj, shot, args.run)
        if not run or run["status"] != "succeeded":
            raise StudioClientError(f"Run '{args.run}' is not a succeeded run on shot #{shot['shot_index']}.")
        if not run.get("video_url"):
            raise StudioClientError(
                f"Run '{args.run}' has no playable media file (video_url missing) and cannot be selected."
            )
        updated = client.update_shot(shot["id"], {"active_run_id": run["id"]})
        warns = common._downstream_continuity_warnings(proj, shot)
    out = {"shot_id": shot["id"], "shot_index": shot["shot_index"], "active_run_id": updated["active_run_id"], "warnings": warns}
    lines = [f"Selected run {updated['active_run_id']} for shot #{shot['shot_index']} ({shot['id']})."] + [f"WARN: {w}" for w in warns]
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def _resolve_prev_frame_cas_payload(
    proj: dict[str, Any],
    shot: dict[str, Any],
    *,
    bind_as: str = "first_frame",
    replace_refs: bool = False,
    source_run_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if proj.get("plan_version") is not None:
        payload["expected_plan_version"] = int(proj["plan_version"])
    if shot.get("updated_at") is not None:
        payload["expected_shot_updated_at"] = float(shot["updated_at"])
    runs = proj.get("runs") or []
    explicit_rid = (source_run_id or "").strip()
    if explicit_rid:
        payload["source_run_id"] = explicit_rid
        found = next((r for r in runs if str(r.get("id") or "") == explicit_rid), None)
        if found:
            if found.get("shot_id"):
                payload["expected_source_shot_id"] = str(found["shot_id"])
            payload["expected_source_run_id"] = explicit_rid
    else:
        shots = sorted(proj.get("shots") or [], key=lambda s: int(s.get("shot_index") or 0))
        prev_shots = [
            s
            for s in shots
            if int(s.get("shot_index") or 0) < int(shot.get("shot_index") or 0)
            and s.get("included", True)
        ]
        if prev_shots:
            prev_shot = prev_shots[-1]
            runs_by_id = {r.get("id"): r for r in runs if r.get("id")}
            prev_run = runs_by_id.get(prev_shot.get("active_run_id"))
            if not prev_run or prev_run.get("status") != "succeeded" or not prev_run.get("media_path"):
                candidates = [
                    r
                    for r in runs
                    if r.get("shot_id") == prev_shot.get("id")
                    and r.get("status") == "succeeded"
                    and r.get("media_path")
                ]
                prev_run = candidates[0] if candidates else None
            if prev_shot.get("id"):
                payload["expected_source_shot_id"] = str(prev_shot["id"])
            if prev_run and prev_run.get("id"):
                payload["expected_source_run_id"] = str(prev_run["id"])
    if bind_as != "first_frame":
        payload["bind_as"] = bind_as
    if replace_refs:
        payload["replace_refs"] = True
    return payload


def cmd_extract_frame(args: argparse.Namespace) -> int:
    run_id = (getattr(args, "run", None) or "").strip()
    shot_tok = (getattr(args, "shot", None) or "").strip()
    if bool(run_id) == bool(shot_tok):
        raise StudioClientError("Specify exactly one of --run or --shot.")
    if not math.isfinite(args.at) or args.at < 0:
        raise StudioClientError("--at must be a finite, nonnegative timestamp in seconds.")
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = None
        if not run_id:
            shot = common._find_shot(proj, shot_tok)
            run_id = str(shot.get("active_run_id") or "").strip()
            if not run_id:
                raise StudioClientError(
                    f"Shot #{shot['shot_index']} has no active_run_id; pass --run explicitly or select a succeeded run first."
                )
        run = next((item for item in proj.get("runs") or [] if item.get("id") == run_id), None)
        if run is None or (shot is not None and run.get("shot_id") != shot["id"]):
            raise StudioClientError(f"Run {run_id!r} is not available for the selected project and shot.")
        if run.get("status") != "succeeded":
            raise StudioClientError(f"Run {run_id!r} has not succeeded; select a completed video run first.")
        resp = client.extract_run_frame(
            run_id,
            args.at,
            name=getattr(args, "name", None),
            role_note=getattr(args, "role_note", None),
        )
    asset = resp["asset"]
    common._emit(
        resp,
        as_json=args.json,
        text=(
            f"Extracted frame at {resp['timestamp_sec']:.3f}s from run {run_id} -> "
            f"asset {asset['id']} ({asset['name']}, $0)."
        ),
    )
    return 0


def cmd_continue_frame(args: argparse.Namespace) -> int:
    as_ref = bool(getattr(args, "as_ref", False))
    replace_refs = bool(getattr(args, "replace_refs", False))
    source_run_id = getattr(args, "source_run", None)
    if replace_refs and not as_ref:
        raise StudioClientError("--replace-refs requires --as-ref.")
    bind_as = "r2v_ref" if as_ref else "first_frame"
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        cas_payload = _resolve_prev_frame_cas_payload(
            proj,
            shot,
            bind_as=bind_as,
            replace_refs=replace_refs,
            source_run_id=source_run_id,
        )
        resp = client.use_prev_last_frame(shot["id"], cas_payload)
    if bind_as == "r2v_ref":
        msg = (
            f"Shot #{shot['shot_index']} bound extracted frame asset {resp['asset']['id']} "
            f"as r2v reference (mode={resp['shot'].get('mode') or 'unchanged'}, replace_refs={replace_refs})."
        )
    else:
        msg = f"Shot #{shot['shot_index']} switched to i2v with extracted frame asset {resp['asset']['id']}."
    common._emit(resp, as_json=args.json, text=msg)
    return 0


def cmd_upload_video(args: argparse.Namespace) -> int:
    vid_path = Path(args.video_path)
    if not vid_path.is_file():
        raise StudioClientError(f"Video file not found: {vid_path}")
    name = (args.name or "").strip() or vid_path.stem
    role_note = (args.role_note or "").strip()
    bound_shot_ids: list[str] = []
    with common.make_client(args) as client:
        asset = client.upload_video_asset(args.project, vid_path, name=name, role_note=role_note)
        if args.bind_shots:
            proj = client.get_project(args.project)
            tokens = [t.strip() for t in args.bind_shots.split(",") if t.strip()]
            for tok in tokens:
                shot = common._find_shot(proj, tok)
                cur_vids = list(shot.get("video_asset_ids") or [])
                if asset["id"] not in cur_vids:
                    cur_vids.append(asset["id"])
                client.update_shot(shot["id"], {"video_asset_ids": cur_vids})
                bound_shot_ids.append(shot["id"])
    out = {
        "asset": asset,
        "bound_shot_ids": bound_shot_ids,
    }
    bind_note = f", bound_shots={len(bound_shot_ids)}" if bound_shot_ids else ""
    common._emit(
        out,
        as_json=args.json,
        text=(
            f"Uploaded ref_video {asset['id']} ({asset.get('name')}, "
            f"dur={asset.get('duration_sec')}s{bind_note})."
        ),
    )
    return 0


def cmd_set_included(args: argparse.Namespace, value: bool) -> int:
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        shot = common._find_shot(proj, args.shot)
        updated = client.update_shot(shot["id"], {"included": value})
        warns = common._downstream_continuity_warnings(proj, shot) if not value else []
    out = {"shot_id": updated["id"], "shot_index": updated["shot_index"], "included": updated["included"], "warnings": warns}
    lines = [f"Shot #{updated['shot_index']} included={updated['included']}."] + [f"WARN: {w}" for w in warns]
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_shot(args: argparse.Namespace) -> int:
    action = args.shot_action
    with common.make_client(args) as client:
        if action == "add":
            payload: dict[str, Any] = {
                "duration": int(args.duration),
                "mode": args.mode,
            }
            if args.after is not None:
                payload["insert_after_index"] = int(args.after)
            if args.title is not None:
                payload["title_zh"] = args.title
            if args.expected_plan_version is not None:
                payload["expected_plan_version"] = int(args.expected_plan_version)
            if getattr(args, "excluded", False):
                payload["included"] = False
            res = client.create_shot(args.project, payload)
            sh = res.get("shot") or {}
            skip_tag = " [SKIP]" if sh.get("included") is False else ""
            common._emit(
                res,
                as_json=args.json,
                text=f"Added shot #{sh.get('shot_index')}{skip_tag} ({sh.get('id')}) to {args.project} (plan_v{res.get('plan_version')}).",
            )
            return 0

        if action == "delete":
            proj = client.get_project(args.project)
            target = common._find_shot(proj, args.shot)
            res = client.delete_shot(
                target["id"],
                force=bool(args.force),
                expected_plan_version=args.expected_plan_version,
            )
            common._emit(
                res,
                as_json=args.json,
                text=f"Deleted shot #{target['shot_index']} ({target['id']}) from {args.project}.",
            )
            return 0

        if action == "reorder":
            ordered = [x.strip() for x in str(args.shot_ids).split(",") if x.strip()]
            payload = {"ordered_shot_ids": ordered}
            if args.expected_plan_version is not None:
                payload["expected_plan_version"] = int(args.expected_plan_version)
            res = client.reorder_shots(args.project, payload)
            common._emit(
                res,
                as_json=args.json,
                text=f"Reordered {len(ordered)} shots in {args.project}. Check adjacent handoff notes.",
            )
            return 0

    raise StudioClientError(f"Unknown shot action: {action}")


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    ps = sub.add_parser("patch-shot", parents=[parent], help="$0 surgical field-level shot patch (no full blueprint re-import, depth unchanged).")
    ps.add_argument("project")
    ps.add_argument("--shot", required=True)
    ps.add_argument("--title", default=None)
    ps.add_argument("--beat", default=None)
    ps.add_argument("--duration", type=int, default=None)
    ps.add_argument("--camera", default=None)
    ps.add_argument("--start", default=None)
    ps.add_argument("--action", default=None)
    ps.add_argument("--end", default=None)
    ps.add_argument("--handoff", default=None, help="Continuity handoff from previous shot end frame.")
    ps.add_argument("--speaker", default=None)
    ps.add_argument("--dialogue", default=None)
    ps.add_argument("--audio", default=None)
    ps.add_argument("--music", default=None)
    ps.add_argument("--mode", choices=("r2v", "i2v", "t2v"), default=None)
    ps.add_argument("--style-override", choices=("inherit", "none", "custom"), default=None, help="Per-shot style override mode.")
    ps.add_argument("--style-override-en", default=None, help="English style fragment when --style-override custom.")
    ps.add_argument("--assets", default=None, help="Comma-separated asset names or IDs.")
    ps.add_argument(
        "--video-asset-ids",
        default=None,
        help="Comma-separated ref_video asset IDs or names (empty string clears).",
    )
    ps.add_argument(
        "--first-frame",
        default=None,
        help="Bind existing image asset ID or exact name as first_frame_asset_id (empty string clears).",
    )
    ps.add_argument(
        "--last-frame",
        default=None,
        help="Bind existing image asset ID or exact name as last_frame_asset_id (empty string clears).",
    )
    ps.add_argument(
        "--audio-asset",
        default=None,
        help="Bind voice_ref asset ID or exact name as audio_asset_id (empty string clears).",
    )
    ps.add_argument("--framing", default=None, help="Apply a framing card ID from framing-catalog (updates camera_zh and Camera: line).")
    ps.add_argument("--clear-override", action="store_true", help="Clear prompt_override_en (required when applying --framing over an override).")
    ps.add_argument("--expected-updated-at", type=float, default=None, help="CAS optimistic concurrency guard matching shot.updated_at.")
    ps.add_argument("--json-patch", default=None, help="JSON file path (NOT inline JSON) containing partial ShotUpdate fields.")

    cp = sub.add_parser(
        "compile-preview",
        parents=[parent],
        help="$0 dry-run preview of compiled prompt_sent (shot) or image prompt (asset).",
    )
    cp.add_argument("project")
    cp.add_argument("--shot", default=None, help="Shot index or ID to preflight.")
    cp.add_argument("--asset", default=None, help="Asset ID or name to compile-preview.")
    cp.add_argument("--model", default=None)
    cp.add_argument("--resolution", default=None)
    cp.add_argument("--duration", type=int, default=None)
    cp.add_argument("--mode", choices=("r2v", "i2v", "t2v"), default=None)
    cp.add_argument("--turnaround-json", default=None, help="Optional JSON file for turnaround_4view spec.")
    cp.add_argument("--raw-prompt", action="store_true", help="Unix passthrough: skip Studio suffixes, no_text_clause, legacy stripping, and H3-IR wrapping.")
    cp.add_argument("--prompt", default=None, help="Optional inline prompt override (for --shot requires --raw-prompt).")
    cp.add_argument("--prompt-file", default=None, help="Optional UTF-8 prompt file override (mutually exclusive with --prompt).")

    rs = sub.add_parser("revise-shot", parents=[parent], help="Optional cloud 27B single-shot rewrite from plain-language instruction.")
    rs.add_argument("project")
    rs.add_argument("--shot", required=True)
    rs.add_argument("--instruction", required=True)
    rs.add_argument("--dry-run", action="store_true", help="Preview proposed patch without modifying the project.")
    rs.add_argument("--clear-override", action="store_true", help="Clear existing prompt_override_en so the rewrite takes effect.")

    ag = sub.add_parser("assets-gen", parents=[parent], help="Generate anchor images via async generate-jobs (defaults to missing only).")
    ag.add_argument("project")
    ag.add_argument("--asset-id", default=None, help="Target asset ID or exact name.")
    ag.add_argument("--model", default=None)
    ag.add_argument("--idempotency-key", help="Recover a locally unconfirmed --asset-id generation using its original key and flags.")
    ag.add_argument("--prompt", default=None, help="Override prompt_en for the target asset (requires --asset-id).")
    ag.add_argument("--prompt-file", default=None, help="Read prompt_en from a UTF-8 file (mutually exclusive with --prompt; requires --asset-id).")
    ag.add_argument("--raw-prompt", action="store_true", help="Unix passthrough: skip style anchor, dialect suffix, no_text_clause, casting recipe, and legacy stripping (requires --asset-id).")
    ag.add_argument("--seed", type=int, default=None, help="Optional fixed seed (single/missing mode only).")
    ag.add_argument("--turnaround-json", default=None, help="JSON file for 16:9 4-view turnaround generation (requires --asset-id).")
    ag.add_argument("--n", type=int, choices=tuple(range(1, 11)), default=None, help="Candidate count for async generate-jobs (1..10; H3-Image only for n>1).")
    ag.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png", help="Output image format (default: png).")
    ag.add_argument("--purpose", choices=("portrait", "full_body", "turnaround_4view"), default=None, help="Casting purpose recipe for async generate-jobs.")
    ag.add_argument("--apply-policy", choices=("auto_if_empty", "candidate_only", "replace_if_unmodified"), default=None, help="How to apply the result. Four-view generations replace the primary only if its asset version still matches.")
    ag.add_argument("--budget-usd", type=float, default=None, help="Optional local cumulative project budget cap (video+image) in USD.")
    ag.add_argument("--wait", action="store_true", help="Poll submitted generate-jobs until terminal status or timeout.")
    ag.add_argument("--poll-sec", type=float, default=2.0)
    ag.add_argument("--timeout-sec", type=float, default=common.IMAGE_JOB_WAIT_SEC)
    ag.add_argument("--all", action="store_true")
    ag.add_argument("--dry-run", action="store_true")

    ck = sub.add_parser("compose-keyframe", parents=[parent], help="Compose a same-ratio shot keyframe (first_frame or last_frame) via async image job.")
    ck.add_argument("project")
    ck.add_argument("--shot", required=True, help="Shot index (1-based) or shot_id.")
    ck.add_argument("--slot", choices=("first_frame", "last_frame"), default="first_frame")
    ck.add_argument("--idempotency-key", help="Recover an unconfirmed keyframe composition using its original key and flags.")
    ck.add_argument("--refs", default=None, help="Comma-separated 'asset_id_or_name:role' entries (roles: character|environment|prop|style).")
    ck.add_argument("--prompt", default=None, help="Optional static prompt override (English).")
    ck.add_argument("--n", type=int, choices=tuple(range(1, 11)), default=1)
    ck.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png", help="Output image format (default: png).")
    ck.add_argument("--budget-usd", type=float, default=None, help="Optional local cumulative project budget cap (video+image) in USD.")
    ck.add_argument("--switch-i2v", action="store_true", help="Auto-switch shot to i2v after keyframe succeeds (fails fast with 409 if audio/video bound).")
    ck.add_argument("--dry-run", action="store_true", help="Print sanitized request, target size, and cost estimate without calling paid API.")
    ck.add_argument("--wait", action="store_true", help="Poll until terminal status or timeout.")
    ck.add_argument("--poll-sec", type=float, default=2.0)
    ck.add_argument("--timeout-sec", type=float, default=common.IMAGE_JOB_WAIT_SEC)

    ij = sub.add_parser("image-job", parents=[parent], help="Query, wait for, or recover an async image job.")
    ij_sub = ij.add_subparsers(dest="image_job_action", required=True)
    ij_st = ij_sub.add_parser("status", parents=[parent], help="Fetch current status of an image job.")
    ij_status_ref = ij_st.add_mutually_exclusive_group(required=True)
    ij_status_ref.add_argument("job_id", nargs="?")
    ij_status_ref.add_argument("--idempotency-key", help="Look up and reconcile an image job by its original submission key.")
    ij_wt = ij_sub.add_parser("wait", parents=[parent], help="Wait for an image job (stops on timeout without resubmitting).")
    ij_wt.add_argument("job_id")
    ij_wt.add_argument("--timeout", type=float, default=common.IMAGE_JOB_WAIT_SEC)
    ij_wt.add_argument("--poll-sec", type=float, default=2.0)
    ij_rs = ij_sub.add_parser("resume", parents=[parent], help="Resume polling or downloading the existing upstream task ($0).")
    ij_rs.add_argument("job_id")
    ij_ab = ij_sub.add_parser("abandon", parents=[parent], help="Release an unresolved image job after checking upstream billing.")
    ij_ab.add_argument("job_id")
    ij_ab.add_argument("--confirm-billing-checked", action="store_true")

    sg = sub.add_parser("shot-gen", parents=[parent], help="Submit a shot generation with budget, depth, and idempotency guards.")
    sg.add_argument("project")
    sg.add_argument("--shot", required=True, help="Shot index (1-based) or shot_id")
    sg.add_argument("--tier", choices=("draft", "turbo8", "final", "2k"), default="draft")
    sg.add_argument("--model", default=None, help="Explicit video model override (e.g. MiniMax-H3-Turbo8).")
    sg.add_argument("--resolution", default=None, help="Explicit video resolution override (e.g. 480P, 768P, 2K).")
    sg.add_argument("--duration", type=int, default=None)
    sg.add_argument("--mode", choices=("r2v", "i2v", "t2v"), default=None, help="Soft defaults: r2v for moving camera/reframing or project ratio; i2v for fixed camera/exact first-frame or FL2VA; t2v for text-only.")
    sg.add_argument("--max-depth", type=int, default=3)
    sg.add_argument("--budget-usd", type=float, default=5.0, help="Local cumulative estimated project budget cap in USD (NOT per-shot budget).")
    sg.add_argument("--force-skip-draft", action="store_true")
    sg.add_argument("--force-reroll", action="store_true", help="Force reroll after verifying upstream. For unknown_submit, also pass --expected-unknown-run-id.")
    sg.add_argument("--expected-unknown-run-id", default=None, help="Exact unknown_submit run ID confirmed for replacement. Requires --force-reroll.")
    sg.add_argument("--expected-updated-at", type=float, default=None, help="CAS guard matching shot.updated_at.")
    sg.add_argument("--raw-prompt", action="store_true", help="Unix passthrough: send raw_prompt_text (or shot prompt_override_en) verbatim without H3-IR wrapping.")
    sg.add_argument("--prompt", default=None, help="Inline raw video prompt text (requires --raw-prompt).")
    sg.add_argument("--prompt-file", default=None, help="UTF-8 file containing raw video prompt text (requires --raw-prompt; mutually exclusive with --prompt).")
    sg.add_argument("--wait", action="store_true", help="Poll until terminal state (omit for parallel shots or 10-15s clips; poll via 'studio status').")
    sg.add_argument("--poll-sec", type=float, default=5.0)
    sg.add_argument("--timeout-sec", type=float, default=360.0)
    sg.add_argument("--dry-run", action="store_true", help="Preview compiled/raw prompt, bound ready_refs (first_frame vs reference), expected ratio, warnings, and cost without spending.")

    sr = sub.add_parser("select-run", parents=[parent], help="Explicitly select active succeeded run for a shot.")
    sr.add_argument("project")
    sr.add_argument("--shot", required=True)
    sr.add_argument("--run", required=True)

    ef = sub.add_parser(
        "extract-frame",
        parents=[parent],
        help="$0 extract an arbitrary timestamp frame from a succeeded run as a clean user_ref asset.",
    )
    ef.add_argument("project")
    ef.add_argument("--run", default=None, help="Succeeded run ID belonging to PROJECT.")
    ef.add_argument("--shot", default=None, help="Shot index (1-based) or shot ID (uses active_run_id).")
    ef.add_argument("--at", type=float, required=True, help="Timestamp in seconds (>= 0).")
    ef.add_argument("--name", default=None, help="Optional asset name.")
    ef.add_argument("--role-note", default=None, help="Optional visual note (defaults to empty to avoid prompt pollution).")

    cf = sub.add_parser(
        "continue-frame",
        parents=[parent],
        help="Extract preceding shot tail frame and bind as i2v first_frame (default) or r2v reference (--as-ref).",
    )
    cf.add_argument("project")
    cf.add_argument("--shot", required=True)
    cf.add_argument(
        "--as-ref",
        action="store_true",
        help="Bind extracted tail frame as an r2v reference image without switching mode to i2v.",
    )
    cf.add_argument(
        "--replace-refs",
        action="store_true",
        help="With --as-ref, replace existing shot asset_ids with only the extracted tail frame (1-ref r2v).",
    )
    cf.add_argument(
        "--source-run",
        default=None,
        help="Extract tail frame from a specific succeeded run ID on a preceding shot instead of only the previous included shot's active run.",
    )

    uv = sub.add_parser("upload-video", parents=[parent], help="Upload a 2-15s motion/blocking reference video (ref_video) for H3 Ref2VA.")
    uv.add_argument("project")
    uv.add_argument("video_path")
    uv.add_argument("--name", default=None)
    uv.add_argument("--role-note", default="")
    uv.add_argument("--bind-shots", default=None, help="Comma-separated 1-based shot indices or shot IDs to attach video_asset_ids.")

    si = sub.add_parser("set-included", parents=[parent], help="Include or skip a shot in export/continuity.")
    si.add_argument("project")
    si.add_argument("--shot", required=True)
    si.add_argument("--value", choices=("true", "false"), required=True)

    sk = sub.add_parser("skip", parents=[parent], help="Alias for set-included --value false.")
    sk.add_argument("project")
    sk.add_argument("--shot", required=True)

    inc = sub.add_parser("include", parents=[parent], help="Alias for set-included --value true.")
    inc.add_argument("project")
    inc.add_argument("--shot", required=True)

    # studio shot <add|delete|reorder>
    sh_p = sub.add_parser("shot", parents=[parent], help="Atomic shot add/delete/reorder operations (INV-27).")
    sh_sub = sh_p.add_subparsers(dest="shot_action", required=True)

    sh_add = sh_sub.add_parser("add", parents=[parent], help="Insert a new shot atomically.")
    sh_add.add_argument("project")
    sh_add.add_argument("--after", type=int, default=None, help="Insert after 1-based shot index (0 inserts at start).")
    sh_add.add_argument("--title", default=None)
    sh_add.add_argument("--duration", type=int, default=5)
    sh_add.add_argument("--mode", choices=("r2v", "i2v", "t2v"), default="r2v")
    sh_add.add_argument("--excluded", action="store_true", help="Create shot with included=false so it is excluded from default exports.")
    sh_add.add_argument("--expected-plan-version", type=int, default=None)

    sh_del = sh_sub.add_parser("delete", parents=[parent], help="Atomically delete a shot with dependency checks.")
    sh_del.add_argument("project")
    sh_del.add_argument("shot", help="Shot index (1-based) or shot_id.")
    sh_del.add_argument("--force", action="store_true", help="Force delete when runs/keyframes exist (requires --expected-plan-version).")
    sh_del.add_argument("--expected-plan-version", type=int, default=None)

    sh_ro = sh_sub.add_parser("reorder", parents=[parent], help="Reorder shots via comma-separated full shot_id permutation.")
    sh_ro.add_argument("project")
    sh_ro.add_argument("shot_ids", help="Comma-separated ordered shot IDs.")
    sh_ro.add_argument("--expected-plan-version", type=int, default=None)
