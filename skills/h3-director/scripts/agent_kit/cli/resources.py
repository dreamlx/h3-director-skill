"""Noun-grouped resource CLI commands: project, asset, and preset."""
from __future__ import annotations

import argparse
import json
import math
import os
import stat
import uuid
from pathlib import Path
from typing import Any

from agent_kit.client import StudioClientError
from agent_kit.media_tools import build_image_contact_sheet, read_image_dimensions
from studio_shared.pricing import estimate_image_operation_cost, resolve_keyframe_sizes

from . import common

MAX_BRIEF_FILE_BYTES = 64 * 1024  # 64 KB cap for explicit --director-brief @file


def _read_director_brief_arg(raw_val: str) -> str:
    """Resolve --director-brief <text|@file> with strict regular-file, <=64 KB, and UTF-8 checks."""
    if not raw_val.startswith("@"):
        return raw_val
    file_part = raw_val[1:]
    if not file_part:
        raise StudioClientError("--director-brief @file requires a non-empty file path.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(file_part, flags)
    except OSError as exc:
        raise StudioClientError(
            f"Cannot open --director-brief file {file_part!r} (must be an existing regular file, not a symlink): {exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StudioClientError(
                f"--director-brief file {file_part!r} must be a regular file."
            )
        if st.st_size > MAX_BRIEF_FILE_BYTES:
            raise StudioClientError(
                f"--director-brief file {file_part!r} exceeds {MAX_BRIEF_FILE_BYTES} bytes limit ({st.st_size} bytes)."
            )
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_BRIEF_FILE_BYTES:
            chunk = os.read(fd, 8192)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_BRIEF_FILE_BYTES:
            raise StudioClientError(
                f"--director-brief file {file_part!r} exceeds {MAX_BRIEF_FILE_BYTES} bytes limit."
            )
        data = b"".join(chunks)
    finally:
        os.close(fd)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StudioClientError(
            f"--director-brief file {file_part!r} must be valid UTF-8: {exc}"
        ) from exc


def _find_bound_shots_for_asset(proj: dict[str, Any], asset_id: str) -> list[dict[str, Any]]:
    """Scan all 5 shot reference columns matching backend DELETE /api/assets/{id}."""
    bound: list[dict[str, Any]] = []
    for s in proj.get("shots") or []:
        a_ids = s.get("asset_ids") or []
        v_ids = s.get("video_asset_ids") or []
        if (
            asset_id in a_ids
            or asset_id in v_ids
            or s.get("audio_asset_id") == asset_id
            or s.get("first_frame_asset_id") == asset_id
            or s.get("last_frame_asset_id") == asset_id
        ):
            bound.append(s)
    return bound


def cmd_project(args: argparse.Namespace) -> int:
    action = args.project_action
    with common.make_client(args) as client:
        if action == "list":
            projects = client.list_projects()
            out = {"projects": projects, "count": len(projects)}
            lines = [f"Projects ({len(projects)}):"]
            for p in projects:
                lines.append(
                    f"  - {p.get('id')} | {p.get('title')} | ratio={p.get('ratio')} style={p.get('style_preset')} shots={p.get('shot_count', '-')}"
                )
            common._emit(out, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "create":
            story = common._read_optional_story(args.story, args.story_file)
            payload: dict[str, Any] = {}
            if args.title is not None:
                payload["title"] = args.title
            if story is not None:
                payload["raw_story"] = story
            if args.director_notes is not None:
                payload["director_notes"] = args.director_notes
            payload["style_preset"] = args.style if args.style is not None else "none"
            if args.ratio is not None:
                payload["ratio"] = args.ratio
            created = client.create_project(payload)
            common._emit(
                created,
                as_json=args.json,
                text=f"Created project {created.get('id')} ({created.get('title')}).",
            )
            return 0

        if action == "rewrite-context":
            ctx = client.get_project_rewrite_context(args.project)
            lines = [
                f"Rewrite context for {ctx.get('project_id')} (updated_at={ctx.get('updated_at')})",
                f"  plan_source={ctx.get('plan_source')} brief_is_stale={ctx.get('brief_is_stale')}",
                f"  current_raw_story_digest={ctx.get('current_raw_story_digest')} brief_source_digest={ctx.get('brief_source_digest')}",
                f"  style_presets={len(ctx.get('style_presets') or [])} allowed_ratios={ctx.get('allowed_ratios')}",
            ]
            common._emit(ctx, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "update":
            story = common._read_optional_story(args.story, args.story_file)
            payload = {}
            if args.title is not None:
                payload["title"] = args.title
            if story is not None:
                payload["raw_story"] = story
            if args.director_notes is not None:
                payload["director_notes"] = args.director_notes
            if args.director_brief is not None:
                payload["director_brief"] = _read_director_brief_arg(args.director_brief)
            if args.brief_source_digest is not None:
                payload["brief_source_digest"] = args.brief_source_digest or None
            if args.plan_source is not None:
                payload["plan_source"] = args.plan_source
            if args.style is not None:
                payload["style_preset"] = args.style
            if args.ratio is not None:
                payload["ratio"] = args.ratio
            if args.expected_updated_at is not None:
                payload["expected_updated_at"] = args.expected_updated_at
            if not payload:
                raise StudioClientError("Provide at least one field to update on the project.")
            updated = client.update_project(args.project, payload)
            common._emit(
                updated,
                as_json=args.json,
                text=f"Updated project {updated.get('id')} ({updated.get('title')}).",
            )
            return 0

        if action == "duplicate":
            cloned = client.duplicate_project(args.project)
            common._emit(
                cloned,
                as_json=args.json,
                text=f"Duplicated {args.project} -> {cloned.get('id')} ({cloned.get('title')}).",
            )
            return 0

        if action == "delete":
            if not args.yes:
                raise StudioClientError("Refusing to delete project without --yes.")
            res = client.delete_project(args.project)
            out = {"project_id": args.project, **res}
            common._emit(out, as_json=args.json, text=f"Deleted project {args.project}.")
            return 0

    raise StudioClientError(f"Unknown project action: {action}")


def cmd_asset(args: argparse.Namespace) -> int:
    action = args.asset_action
    with common.make_client(args) as client:
        if action == "list":
            proj = client.get_project(args.project)
            assets = list(proj.get("assets") or [])
            if args.kind:
                assets = [a for a in assets if a.get("kind") == args.kind]
            out = {"project_id": proj["id"], "assets": assets, "count": len(assets)}
            lines = [f"Assets in {proj['id']} ({len(assets)}):"]
            for a in assets:
                ready = "ready" if a.get("file_exists") else "missing"
                fmt = a.get("asset_format") or "standard"
                lines.append(
                    f"  - {a.get('id')} | [{a.get('kind')}] {a.get('name')} | {ready} | fmt={fmt}"
                )
            common._emit(out, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "upload-image":
            img_path = Path(args.image_path)
            if not img_path.is_file():
                raise StudioClientError(f"Image file not found: {img_path}")
            name = (args.name or "").strip() or img_path.stem
            asset = client.upload_image_asset(
                args.project,
                img_path,
                kind=args.kind,
                name=name,
                role_note=args.role_note or "",
            )
            common._emit(
                asset,
                as_json=args.json,
                text=f"Uploaded image asset {asset.get('id')} ({asset.get('kind')}: {asset.get('name')}).",
            )
            return 0

        if action == "replace-image":
            img_path = Path(args.image_path)
            if not img_path.is_file():
                raise StudioClientError(f"Image file not found: {img_path}")
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            updated = client.replace_asset_image(target["id"], img_path)
            common._emit(
                updated,
                as_json=args.json,
                text=f"Replaced image on asset {updated.get('id')} ({updated.get('name')}, fmt={updated.get('asset_format')}).",
            )
            return 0

        if action == "patch":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            patch: dict[str, Any] = {}
            if args.name is not None:
                patch["name"] = args.name
            if args.role_note is not None:
                patch["role_note"] = args.role_note
            if args.prompt is not None:
                patch["prompt_en"] = args.prompt
            if args.model is not None:
                patch["image_model"] = args.model
            if not patch:
                raise StudioClientError("Provide at least one field (--name/--role-note/--prompt/--model) to patch.")
            updated = client.update_asset(target["id"], patch)
            common._emit(
                updated,
                as_json=args.json,
                text=f"Updated asset {updated.get('id')} fields={sorted(patch.keys())}.",
            )
            return 0

        if action == "delete":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            bound_shots = _find_bound_shots_for_asset(proj, target["id"])
            if bound_shots and not args.unbind_shots:
                shot_nums = ", ".join(f"#{s.get('shot_index')}" for s in bound_shots)
                raise StudioClientError(
                    f"Asset {target['id']} ({target.get('name')}) is bound to shot(s) [{shot_nums}]. "
                    "Pass --unbind-shots to atomically unbind and delete."
                )
            expected_ids = [str(s["id"]) for s in bound_shots]
            res = client.delete_asset(target["id"], expected_shot_ids=expected_ids)
            out = {"asset_id": target["id"], "name": target.get("name"), **res}
            unbound = res.get("unbound_shot_indices") or []
            note = f" (unbound shots: {unbound})" if unbound else ""
            common._emit(out, as_json=args.json, text=f"Deleted asset {target['id']}{note}.")
            return 0

        if action == "image-runs":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            res = client.list_asset_image_runs(
                target["id"], limit=int(args.limit), offset=int(args.offset)
            )
            items = res.get("items") or []
            lines = [f"Image runs for {target['id']} ({len(items)}/{res.get('total', len(items))}):"]
            for ir in items:
                lines.append(
                    f"  - {ir.get('id')} | {ir.get('status')} | op={ir.get('operation')} fmt={ir.get('asset_format')} sel={ir.get('selection_source') or '-'}"
                )
            common._emit(res, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "select-run":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            exp_ts = target.get("updated_at")
            if exp_ts is None:
                raise StudioClientError(f"Asset {target['id']} is missing updated_at for CAS.")
            updated = client.select_asset_image_run(
                target["id"],
                {
                    "image_run_id": args.run,
                    "expected_updated_at": float(exp_ts),
                    "selection_source": args.source,
                },
            )
            common._emit(
                updated,
                as_json=args.json,
                text=(
                    f"Selected image run {args.run} for asset {updated.get('id')} "
                    f"(fmt={updated.get('asset_format')}, vision_confirmed={updated.get('vision_confirmed')})."
                ),
            )
            return 0

        if action == "promote-run":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            payload: dict[str, Any] = {"kind": args.kind}
            if args.name is not None:
                payload["name"] = args.name
            if args.role_note is not None:
                payload["role_note"] = args.role_note
            res = client.promote_asset_image_run(target["id"], str(args.run), payload)
            promoted = res.get("asset") or {}
            common._emit(
                res,
                as_json=args.json,
                text=(
                    f"Promoted image run {res.get('source_image_run_id')} from {res.get('source_asset_id')} "
                    f"-> new asset {promoted.get('id')} ({promoted.get('kind')}: {promoted.get('name')})."
                ),
            )
            return 0

        if action == "derive-portrait":
            proj = client.get_project(args.project)
            parent = common._find_asset(proj, args.asset)
            if parent.get("kind") != "character":
                raise StudioClientError("derive-portrait only supports character root assets.")
            if parent.get("is_derived_portrait"):
                raise StudioClientError("Refusing nested derivation: target asset is already a derived portrait.")
            pricing = estimate_image_operation_cost("edit", n=int(args.n), ref_image_count=1)
            idem_key = f"cli-derive-{parent['id']}-{uuid.uuid4().hex[:12]}"
            payload: dict[str, Any] = {
                "idempotency_key": idem_key,
                "n": int(args.n),
                "expected_updated_at": float(parent["updated_at"]),
            }
            if getattr(args, "output_format", None) and args.output_format != "png":
                payload["output_format"] = args.output_format
            if args.name is not None:
                payload["name"] = args.name
            if args.prompt is not None:
                payload["prompt_en"] = args.prompt
            if args.dry_run:
                out = {
                    "dry_run": True,
                    "parent_asset_id": parent["id"],
                    "request": payload,
                    "pricing": pricing,
                }
                common._emit(
                    out,
                    as_json=args.json,
                    text=(
                        f"DRY RUN asset derive-portrait {parent['id']}: n={args.n} "
                        f"{common.format_pricing_note(pricing)}"
                    ),
                )
                return 0

            ledger = common.get_ledger(args)
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(parent["id"]),
                operation="derive_portrait",
                idempotency_key=idem_key,
                requested_n=int(args.n),
                pricing=pricing,
                state="submitting",
                budget_usd=getattr(args, "budget_usd", None),
            )
            try:
                resp = client.derive_portrait(parent["id"], payload)
            except StudioClientError as exc:
                if exc.uncertain_submit:
                    ledger.update_image_operation_status(
                        idem_key, "unknown_submit", error_message=str(exc)
                    )
                    raise StudioClientError(
                        f"Asset derive-portrait submit UNCERTAIN (key={idem_key}). DO NOT automatically retry! {exc}",
                        status_code=exc.status_code,
                        uncertain_submit=True,
                        code=exc.code,
                        context=exc.context,
                    ) from exc
                ledger.update_image_operation_status(idem_key, "failed", error_message=str(exc))
                raise

            job_id = str(resp.get("job_id") or "")
            eff_pricing = resp.get("pricing") or pricing
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(resp.get("derived_asset_id") or parent["id"]),
                operation="derive_portrait",
                idempotency_key=idem_key,
                requested_n=int(args.n),
                pricing=eff_pricing,
                job_id=job_id or None,
                state=str(resp.get("status") or "queued"),
            )
            if args.wait and job_id:
                final_job, timed_out = common.poll_image_job(
                    client,
                    job_id,
                    timeout_sec=float(args.timeout_sec),
                    poll_sec=float(args.poll_sec),
                    initial_job=resp if resp.get("status") in common.TERMINAL_IMAGE_JOB_STATES else None,
                )
                if timed_out:
                    ledger.update_image_operation_status(idem_key, "unknown_submit", job_id=job_id)
                    common._emit(
                        {**final_job, "derived_asset_id": resp.get("derived_asset_id"), "timed_out": True},
                        as_json=args.json,
                        text=f"Derive portrait job {job_id} timed out; check `studio image-job status {job_id}`.",
                    )
                    return 1
                ledger.update_image_operation_status(idem_key, str(final_job.get("status") or "failed"), job_id=job_id)
                out_done = {**final_job, "derived_asset_id": resp.get("derived_asset_id"), "parent_asset_id": parent["id"]}
                common._emit(
                    out_done,
                    as_json=args.json,
                    text=f"Derive portrait job {job_id} finished: status={final_job.get('status')} derived_asset_id={resp.get('derived_asset_id')}",
                )
                return 0 if final_job.get("status") in ("succeeded", "partial") else 1
            common._emit(
                resp,
                as_json=args.json,
                text=f"Queued derive-portrait job {job_id} for {parent['id']} -> {resp.get('derived_asset_id')} (n={args.n}).",
            )
            return 0

        if action == "edit":
            resolved_prompt = common._resolve_prompt_arg(
                getattr(args, "prompt", None), getattr(args, "prompt_file", None)
            )
            if not resolved_prompt or not resolved_prompt.strip():
                raise StudioClientError("Provide a non-empty --prompt or --prompt-file for asset edit.")
            raw_prompt_flag = bool(getattr(args, "raw_prompt", False))
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            include_self = not bool(args.no_self)
            ref_ids: list[str] | None = None
            if args.refs is not None:
                raw_refs = args.refs.strip()
                if not raw_refs:
                    ref_ids = []
                else:
                    ref_ids = []
                    for tok in (t.strip() for t in raw_refs.split(",") if t.strip()):
                        found_ref = common._find_asset(proj, tok)
                        if found_ref["id"] not in ref_ids:
                            ref_ids.append(str(found_ref["id"]))
            source_run_id = (getattr(args, "source_image_run_id", None) or "").strip() or None
            if source_run_id and not include_self:
                raise StudioClientError(
                    "--source-image-run-id cannot be combined with --no-self."
                )
            if not include_self and (ref_ids is None or len(ref_ids) == 0):
                raise StudioClientError(
                    "Refusing empty reference set: pass --refs when --no-self is set."
                )
            ordered_ids: list[str] = []
            if include_self:
                ordered_ids.append(str(target["id"]))
            for rid in ref_ids or []:
                if rid not in ordered_ids:
                    ordered_ids.append(rid)
            ratio_val = args.ratio or proj.get("ratio")
            pricing = estimate_image_operation_cost(
                "edit", n=int(args.n), ref_image_count=len(ordered_ids)
            )
            idem_key = f"cli-edit-{target['id']}-{uuid.uuid4().hex[:12]}"
            payload: dict[str, Any] = {
                "idempotency_key": idem_key,
                "prompt_en": resolved_prompt,
                "n": int(args.n),
                "expected_updated_at": float(target["updated_at"]),
                "include_self_as_primary": include_self,
                "reference_asset_ids": ref_ids,
                "target_format": args.format,
                "ratio": ratio_val,
            }
            if getattr(args, "output_format", None) and args.output_format != "png":
                payload["output_format"] = args.output_format
            if raw_prompt_flag:
                payload["raw_prompt"] = True
            if source_run_id:
                payload["source_image_run_id"] = source_run_id
            if args.dry_run:
                import hashlib

                try:
                    provider_size: str | None = resolve_keyframe_sizes(str(ratio_val or ""))[
                        "provider_generation_size"
                    ]
                except ValueError:
                    provider_size = None
                prompt_sha = hashlib.sha256(resolved_prompt.strip().encode("utf-8")).hexdigest()
                out = {
                    "dry_run": True,
                    "asset_id": target["id"],
                    "raw_prompt_mode": raw_prompt_flag,
                    "prompt_sha256": prompt_sha,
                    "provider_size": provider_size,
                    "estimate_status": pricing.get("estimate_status"),
                    "request": payload,
                    "resolved_reference_ids": ordered_ids,
                    "pricing": pricing,
                    "note": (
                        "Raw passthrough strips control chars and leading/trailing whitespace (including final newline)."
                        if raw_prompt_flag
                        else ""
                    ),
                }
                common._emit(
                    out,
                    as_json=args.json,
                    text=(
                        f"DRY RUN asset edit {target['id']}: n={args.n} refs={len(ordered_ids)} "
                        f"format={args.format} ratio={ratio_val} size={provider_size or '-'} "
                        f"raw={raw_prompt_flag} estimate_status={pricing.get('estimate_status') or '-'} "
                        f"sha256={prompt_sha[:12]} {common.format_pricing_note(pricing)}"
                    ),
                )
                return 0

            ledger = common.get_ledger(args)
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(target["id"]),
                operation="edit",
                idempotency_key=idem_key,
                requested_n=int(args.n),
                pricing=pricing,
                state="submitting",
                budget_usd=getattr(args, "budget_usd", None),
            )
            try:
                resp = client.submit_asset_edit_image(target["id"], payload)
            except StudioClientError as exc:
                if exc.uncertain_submit:
                    ledger.update_image_operation_status(
                        idem_key, "unknown_submit", error_message=str(exc)
                    )
                    raise StudioClientError(
                        f"Asset edit submit UNCERTAIN (key={idem_key}). DO NOT automatically retry! {exc}",
                        status_code=exc.status_code,
                        uncertain_submit=True,
                        code=exc.code,
                        context=exc.context,
                    ) from exc
                ledger.update_image_operation_status(idem_key, "failed", error_message=str(exc))
                raise

            job_id = str(resp.get("job_id") or "")
            eff_pricing = resp.get("pricing") or pricing
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(target["id"]),
                operation="edit",
                idempotency_key=idem_key,
                requested_n=int(args.n),
                pricing=eff_pricing,
                job_id=job_id or None,
                state=str(resp.get("status") or "queued"),
            )
            if args.wait and job_id:
                final_job, timed_out = common.poll_image_job(
                    client,
                    job_id,
                    timeout_sec=float(args.timeout_sec),
                    poll_sec=float(args.poll_sec),
                    initial_job=resp if resp.get("status") in common.TERMINAL_IMAGE_JOB_STATES else None,
                )
                if timed_out:
                    ledger.update_image_operation_status(
                        idem_key, str(final_job.get("status") or "queued"), job_id=job_id
                    )
                    out_to = {
                        "ok": False,
                        "timed_out": True,
                        "job_id": job_id,
                        "status": final_job.get("status"),
                        "pricing": eff_pricing,
                        "note": "Wait timed out; job was NOT resubmitted. Poll with `studio image-job status`.",
                    }
                    common._emit(
                        out_to,
                        as_json=args.json,
                        text=f"WAIT TIMEOUT for edit job {job_id} (NOT resubmitted). Check `studio image-job status {job_id}`.",
                    )
                    return 1
                ledger.update_image_operation_status(
                    idem_key,
                    str(final_job.get("status") or "failed"),
                    job_id=job_id,
                    error_message=final_job.get("error_message"),
                )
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

            lines = [
                f"Submitted edit job {job_id} (status={resp.get('status')}) {common.format_pricing_note(eff_pricing)}.",
                f"Poll with: studio image-job wait {job_id}",
            ]
            common._emit(resp, as_json=args.json, text="\n".join(lines))
            return 0 if resp.get("status") != "unknown_submit" else 1

        if action == "inspect-vision":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            export_ctx = getattr(args, "export_context", None)
            if export_ctx is not None:
                ctx_payload: dict[str, Any] = {
                    "cost_usd": 0.0,
                    "upstream_called": False,
                    "project_id": proj["id"],
                    "target_ratio": proj.get("ratio"),
                    "asset": {
                        "id": target.get("id"),
                        "name": target.get("name"),
                        "kind": target.get("kind"),
                        "asset_format": target.get("asset_format") or "standard",
                        "role_note": target.get("role_note") or "",
                        "updated_at": target.get("updated_at"),
                        "media_path": target.get("media_path"),
                        "image_url": target.get("image_url"),
                        "file_exists": bool(target.get("file_exists")),
                        "current_image_run_id": target.get("current_image_run_id"),
                        "vision_confirmed": bool(target.get("vision_confirmed")),
                        "vision_card": target.get("vision_card"),
                    },
                }
                if export_ctx and export_ctx != "-":
                    out_path = Path(export_ctx)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_text(
                        json.dumps(ctx_payload, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    common._emit(
                        {
                            "ok": True,
                            "cost_usd": 0.0,
                            "upstream_called": False,
                            "context_path": str(out_path),
                            "asset_id": target.get("id"),
                        },
                        as_json=args.json,
                        text=f"Exported $0 vision context for {target.get('id')} to {out_path}.",
                    )
                    return 0
                common._emit(ctx_payload, as_json=True)
                return 0

            pricing = estimate_image_operation_cost(
                "inspect_vision", n=1, vision_engine=args.engine
            )
            idem_key = f"cli-vis-{target['id']}-{uuid.uuid4().hex[:12]}"
            payload = {
                "idempotency_key": idem_key,
                "engine": args.engine,
                "expected_updated_at": float(target["updated_at"])
                if target.get("updated_at") is not None
                else None,
            }
            ledger = common.get_ledger(args)
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(target["id"]),
                operation="inspect_vision",
                idempotency_key=idem_key,
                requested_n=1,
                pricing=pricing,
                state="submitting",
            )
            try:
                resp = client.submit_asset_inspect_vision(target["id"], payload)
            except StudioClientError as exc:
                if exc.uncertain_submit:
                    ledger.update_image_operation_status(
                        idem_key, "unknown_submit", error_message=str(exc)
                    )
                    raise StudioClientError(
                        f"Vision inspect submit UNCERTAIN (key={idem_key}). DO NOT automatically retry! {exc}",
                        status_code=exc.status_code,
                        uncertain_submit=True,
                        code=exc.code,
                        context=exc.context,
                    ) from exc
                ledger.update_image_operation_status(idem_key, "failed", error_message=str(exc))
                raise

            job_id = str(resp.get("job_id") or "")
            eff_pricing = resp.get("pricing") or pricing
            ledger.record_image_operation(
                project_id=proj["id"],
                target_type="asset",
                target_id=str(target["id"]),
                operation="inspect_vision",
                idempotency_key=idem_key,
                requested_n=1,
                pricing=eff_pricing,
                job_id=job_id or None,
                state=str(resp.get("status") or "queued"),
            )
            if args.wait and job_id:
                final_job, timed_out = common.poll_image_job(
                    client,
                    job_id,
                    timeout_sec=float(args.timeout_sec),
                    poll_sec=float(args.poll_sec),
                    initial_job=resp if resp.get("status") in common.TERMINAL_IMAGE_JOB_STATES else None,
                )
                if timed_out:
                    ledger.update_image_operation_status(
                        idem_key, str(final_job.get("status") or "queued"), job_id=job_id
                    )
                    common._emit(
                        {
                            "ok": False,
                            "timed_out": True,
                            "job_id": job_id,
                            "status": final_job.get("status"),
                            "note": "Wait timed out; job was NOT resubmitted.",
                        },
                        as_json=args.json,
                        text=f"WAIT TIMEOUT for vision job {job_id} (NOT resubmitted). Check `studio image-job status {job_id}`.",
                    )
                    return 1
                ledger.update_image_operation_status(
                    idem_key,
                    str(final_job.get("status") or "failed"),
                    job_id=job_id,
                    error_message=final_job.get("error_message"),
                )
                common._emit(
                    {**final_job, "pricing": eff_pricing},
                    as_json=args.json,
                    text="\n".join(common.format_image_job_summary_lines(final_job)),
                )
                return 0 if final_job.get("status") == "succeeded" else 1

            common._emit(
                resp,
                as_json=args.json,
                text=(
                    f"Submitted vision inspect job {job_id} (engine={args.engine}, status={resp.get('status')}) "
                    f"{common.format_pricing_note(eff_pricing)}."
                ),
            )
            return 0 if resp.get("status") != "unknown_submit" else 1

        if action == "confirm-vision":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            payload = {
                "card_id": args.card,
                "expected_updated_at": float(target["updated_at"]),
                "apply_to_role_note": bool(args.apply_role_note),
                "appearance_summary_override": args.summary_override,
            }
            updated = client.confirm_asset_vision(target["id"], payload)
            common._emit(
                updated,
                as_json=args.json,
                text=f"Confirmed vision card {args.card} for asset {updated.get('id')} (vision_confirmed={updated.get('vision_confirmed')}).",
            )
            return 0

        if action == "inspect":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            out_dir = (
                Path(args.out)
                if args.out
                else common._project_work_dir(args, proj["id"]) / "assets" / str(target["id"])
            )
            out_dir.mkdir(parents=True, exist_ok=True)
            use_thumb = bool(getattr(args, "thumb", False))
            all_runs = bool(getattr(args, "all_runs", False))
            cur_run_id = target.get("current_image_run_id")

            entries: list[dict[str, Any]] = []
            if all_runs:
                page = client.list_asset_image_runs(
                    str(target["id"]), limit=max(1, min(20, int(args.limit))), offset=0
                )
                for r in page.get("items") or []:
                    if r.get("status") != "succeeded" or not r.get("image_url"):
                        continue
                    rid = str(r.get("id") or "")
                    raw_url = str(r.get("image_url") or "")
                    dl_url = f"{raw_url}{'&' if '?' in raw_url else '?'}thumb=360" if (use_thumb and raw_url.startswith("/api/media/")) else raw_url
                    ext = ".jpg" if use_thumb else (Path(str(r.get("media_path") or "")).suffix or ".png")
                    dest = out_dir / f"{rid or 'run'}{ext}"
                    client.download_studio_media(dl_url, dest, verify_video=False)
                    w, h = read_image_dimensions(dest)
                    entries.append(
                        {
                            "image_run_id": rid or None,
                            "is_current": bool(cur_run_id and rid == cur_run_id),
                            "media_path": r.get("media_path"),
                            "local_path": str(dest),
                            "width": w,
                            "height": h,
                            "bytes": dest.stat().st_size,
                        }
                    )

            if not entries:
                raw_url = str(target.get("image_url") or "")
                if not raw_url:
                    raise StudioClientError(
                        f"Asset {target['id']} ({target.get('name')}) has no generated or uploaded image yet."
                    )
                dl_url = f"{raw_url}{'&' if '?' in raw_url else '?'}thumb=360" if (use_thumb and raw_url.startswith("/api/media/")) else raw_url
                ext = ".jpg" if use_thumb else (Path(str(target.get("media_path") or "")).suffix or ".png")
                dest = out_dir / f"{cur_run_id or 'primary'}{ext}"
                client.download_studio_media(dl_url, dest, verify_video=False)
                w, h = read_image_dimensions(dest)
                entries.append(
                    {
                        "image_run_id": cur_run_id,
                        "is_current": True,
                        "media_path": target.get("media_path"),
                        "local_path": str(dest),
                        "width": w,
                        "height": h,
                        "bytes": dest.stat().st_size,
                    }
                )

            sheet_path_str: str | None = None
            if len(entries) >= 2 and not bool(getattr(args, "no_sheet", False)):
                labeled = [
                    (
                        f"{'* ' if e['is_current'] else ''}{e['image_run_id'] or 'primary'}",
                        Path(e["local_path"]),
                    )
                    for e in entries
                ]
                sheet_out = build_image_contact_sheet(labeled, out_dir / "candidates_sheet.jpg")
                if sheet_out is not None:
                    sheet_path_str = str(sheet_out)

            res = {
                "ok": True,
                "cost_usd": 0.0,
                "project_id": proj["id"],
                "asset_id": target["id"],
                "asset_name": target.get("name"),
                "current_image_run_id": cur_run_id,
                "files": entries,
                "contact_sheet_path": sheet_path_str,
                "ffmpeg_sheet_built": sheet_path_str is not None,
            }
            lines = [
                f"Inspected asset {target.get('name')} ({target['id']}) | {len(entries)} file(s) ($0):"
            ]
            for e in entries:
                cur_tag = " [CURRENT]" if e["is_current"] else ""
                dims = f"{e['width']}x{e['height']}" if e["width"] and e["height"] else "unknown"
                lines.append(f"  - {e['image_run_id'] or 'primary'}{cur_tag}: {e['local_path']} ({dims}, {e['bytes']}B)")
            if sheet_path_str:
                lines.append(f"  Sheet: {sheet_path_str}")
            common._emit(res, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "crop":
            proj = client.get_project(args.project)
            target = common._find_asset(proj, args.asset)
            box_obj: dict[str, float] | None = None
            if args.mode == "ratio_center":
                if not args.ratio:
                    raise StudioClientError("--mode ratio_center requires --ratio.")
            elif args.mode == "normalized_box":
                if not args.box:
                    raise StudioClientError("--mode normalized_box requires --box x,y,w,h.")
                parts = [p.strip() for p in str(args.box).split(",")]
                if len(parts) != 4:
                    raise StudioClientError("--box must have exactly 4 comma-separated floats: x,y,w,h.")
                try:
                    nums = [float(p) for p in parts]
                except ValueError as exc:
                    raise StudioClientError("--box coordinates must be valid numbers.") from exc
                if not all(math.isfinite(n) for n in nums):
                    raise StudioClientError("--box coordinates must be finite numbers.")
                box_obj = {"x": nums[0], "y": nums[1], "w": nums[2], "h": nums[3]}
            replace_shot_id: str | None = None
            if args.replace_in_shot:
                replace_shot_id = str(common._find_shot(proj, args.replace_in_shot)["id"])
            payload = {
                "mode": args.mode,
                "save_as": "replace" if args.replace else "new_user_ref",
                "target_ratio": args.ratio,
                "box": box_obj,
                "expected_updated_at": float(target["updated_at"]),
                "name": args.name,
                "replace_in_shot_id": replace_shot_id,
            }
            res = client.crop_asset(target["id"], payload)
            new_a = res.get("asset") or {}
            common._emit(
                res,
                as_json=args.json,
                text=(
                    f"Cropped asset {target['id']} -> {new_a.get('id')} "
                    f"({res.get('output_size')}, mode={args.mode}, save_as={payload['save_as']})."
                ),
            )
            return 0

    raise StudioClientError(f"Unknown asset action: {action}")


def cmd_preset(args: argparse.Namespace) -> int:
    action = args.preset_action
    with common.make_client(args) as client:
        if action == "list":
            custom = client.list_style_presets()
            if args.custom_only:
                out = {
                    "presets": custom,
                    "custom_count": len(custom),
                    "builtin_count": 0,
                }
            else:
                cfg = client.config()
                builtins = list(cfg.get("style_presets") or [])
                out = {
                    "presets": [*builtins, *custom],
                    "builtin_count": len(builtins),
                    "custom_count": len(custom),
                }
            lines = [
                f"Style presets (builtin={out['builtin_count']}, custom={out['custom_count']}):"
            ]
            for p in out["presets"]:
                tag = "custom" if p.get("is_custom") else "builtin"
                lines.append(f"  - [{tag}] {p.get('id')} | {p.get('name')}")
            common._emit(out, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "create":
            payload: dict[str, Any] = {
                "name": args.name,
                "image_style_en": args.image_style,
                "environment_style_en": args.env_style or "",
                "video_style_en": args.video_style or "",
            }
            if args.ratio is not None:
                payload["recommended_ratio"] = args.ratio
            created = client.create_style_preset(payload)
            common._emit(
                created,
                as_json=args.json,
                text=f"Created custom preset {created.get('id')} ({created.get('name')}).",
            )
            return 0

        if action == "update":
            payload = {}
            if args.name is not None:
                payload["name"] = args.name
            if args.image_style is not None:
                payload["image_style_en"] = args.image_style
            if args.env_style is not None:
                payload["environment_style_en"] = args.env_style
            if args.video_style is not None:
                payload["video_style_en"] = args.video_style
            if args.ratio is not None:
                payload["recommended_ratio"] = args.ratio
            if not payload:
                raise StudioClientError("Provide at least one field to update on the preset.")
            if args.expected_revision is not None:
                payload["expected_revision"] = int(args.expected_revision)
            updated = client.update_style_preset(args.preset_id, payload)
            common._emit(
                updated,
                as_json=args.json,
                text=f"Updated preset {updated.get('id')} (rev={updated.get('revision')}).",
            )
            return 0

        if action == "delete":
            if not args.yes:
                raise StudioClientError("Refusing to delete preset without --yes.")
            res = client.delete_style_preset(args.preset_id)
            common._emit(
                res,
                as_json=args.json,
                text=f"Deleted preset {args.preset_id} (affected_projects={res.get('affected_projects', 0)}).",
            )
            return 0

    raise StudioClientError(f"Unknown preset action: {action}")


def cmd_continuity(args: argparse.Namespace) -> int:
    action = args.continuity_action
    with common.make_client(args) as client:
        if action == "show":
            proj = client.get_project(args.project)
            notes = proj.get("continuity_notes") or {}
            out = {
                "project_id": proj["id"],
                "continuity_notes": proj.get("continuity_notes"),
            }
            status = "confirmed" if notes.get("confirmed") else ("draft" if notes else "empty")
            lines = [
                f"Continuity notes for {proj['id']} ({status}, v{notes.get('version', 0)}):",
                f"  constraints: {notes.get('scene_constraints') or '(empty)'}",
                f"  handoff: {notes.get('next_episode_handoff') or '(empty)'}",
                f"  tags: {', '.join(notes.get('tags') or []) or '(none)'}",
            ]
            common._emit(out, as_json=args.json, text="\n".join(lines))
            return 0

        if action == "set":
            proj = client.get_project(args.project)
            existing = proj.get("continuity_notes") or {}
            constraints = (
                args.constraints
                if args.constraints is not None
                else str(existing.get("scene_constraints") or "")
            )
            handoff = (
                args.handoff
                if args.handoff is not None
                else str(existing.get("next_episode_handoff") or "")
            )
            if args.tags is not None:
                tags = [t.strip() for t in args.tags.replace("，", ",").split(",") if t.strip()]
            else:
                tags = list(existing.get("tags") or [])
            payload: dict[str, Any] = {
                "continuity_notes": {
                    "scene_constraints": constraints,
                    "next_episode_handoff": handoff,
                    "tags": tags,
                    "confirmed": bool(args.confirm),
                }
            }
            if args.expected_updated_at is not None:
                payload["expected_updated_at"] = args.expected_updated_at
            elif proj.get("updated_at") is not None:
                payload["expected_updated_at"] = proj["updated_at"]
            updated = client.update_project(args.project, payload)
            notes = updated.get("continuity_notes") or {}
            out = {
                "project_id": updated["id"],
                "continuity_notes": updated.get("continuity_notes"),
                "updated_at": updated.get("updated_at"),
            }
            status = "confirmed" if notes.get("confirmed") else "draft"
            common._emit(
                out,
                as_json=args.json,
                text=f"Saved continuity notes for {updated['id']} ({status}, v{notes.get('version', 1)}).",
            )
            return 0

    raise StudioClientError(f"Unknown continuity action: {action}")


def cmd_create_sequel(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        payload: dict[str, Any] = {
            "copy_assets": not bool(args.no_copy_assets),
        }
        if args.title is not None:
            payload["title"] = args.title
        story = common._read_optional_story(args.story, args.story_file)
        if story is not None:
            payload["raw_story"] = story
        if args.idempotency_key:
            payload["idempotency_key"] = args.idempotency_key
        if getattr(args, "source_export_id", None):
            payload["source_export_id"] = args.source_export_id
        res = client.create_sequel(args.project, payload)
        seq_proj = res.get("project") or {}
        text = (
            f"Created sequel {seq_proj.get('id')} ({seq_proj.get('title')}) from {args.project} | "
            f"assets={res.get('inherited_asset_count', 0)} confirmed={res.get('inherited_confirmed')}"
        )
        common._emit(res, as_json=args.json, text=text)
        return 0


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    # studio project <list|create|update|duplicate|delete>
    pj = sub.add_parser("project", parents=[parent], help="Manage Studio projects (list/create/update/duplicate/delete).")
    pj_sub = pj.add_subparsers(dest="project_action", required=True)

    pj_sub.add_parser("list", parents=[parent], help="List tenant projects.")

    pj_c = pj_sub.add_parser("create", parents=[parent], help="Create a new project.")
    pj_c.add_argument("--title", default=None)
    pj_c.add_argument("--story", default=None)
    pj_c.add_argument("--story-file", default=None)
    pj_c.add_argument("--director-notes", default=None)
    pj_c.add_argument(
        "--style",
        default=None,
        help="Style preset ID (default: none — zero appended style phrase; e.g. modern_cn_urban, hk_cinema_noir).",
    )
    pj_c.add_argument("--ratio", default=None)

    pj_rc = pj_sub.add_parser("rewrite-context", parents=[parent], help="Read $0 rewrite context (digest, styles, ratios, updated_at).")
    pj_rc.add_argument("project")

    pj_u = pj_sub.add_parser("update", parents=[parent], help="Update project metadata/story/dual-draft fields.")
    pj_u.add_argument("project")
    pj_u.add_argument("--title", default=None)
    pj_u.add_argument("--story", default=None)
    pj_u.add_argument("--story-file", default=None)
    pj_u.add_argument("--director-notes", default=None)
    pj_u.add_argument("--director-brief", default=None, help="Director intent brief text or @path (regular UTF-8 file <= 64 KB).")
    pj_u.add_argument("--brief-source-digest", default=None)
    pj_u.add_argument("--plan-source", choices=("raw", "brief"), default=None)
    pj_u.add_argument("--style", default=None)
    pj_u.add_argument("--ratio", default=None)
    pj_u.add_argument("--expected-updated-at", type=float, default=None)

    pj_dup = pj_sub.add_parser("duplicate", parents=[parent], help="Duplicate project preserving ready anchors.")
    pj_dup.add_argument("project")

    pj_d = pj_sub.add_parser("delete", parents=[parent], help="Delete a project (requires --yes).")
    pj_d.add_argument("project")
    pj_d.add_argument("--yes", action="store_true")

    # studio asset <list|upload-image|replace-image|patch|delete>
    ast_p = sub.add_parser("asset", parents=[parent], help="Manage project assets (list/upload-image/replace-image/patch/delete).")
    ast_sub = ast_p.add_subparsers(dest="asset_action", required=True)

    ast_l = ast_sub.add_parser("list", parents=[parent], help="List project assets.")
    ast_l.add_argument("project")
    ast_l.add_argument(
        "--kind",
        choices=("character", "environment", "user_ref", "shot_keyframe", "voice_ref", "bgm_audio", "ref_video"),
        default=None,
    )

    ast_up = ast_sub.add_parser(
        "upload-image",
        parents=[parent],
        help="Upload an image asset into a project (if slow/interrupted, check 'studio asset list' before retrying to avoid duplicates).",
        description="Upload an image asset into a project (if slow/interrupted, check 'studio asset list' before retrying to avoid duplicates).",
    )
    ast_up.add_argument("project")
    ast_up.add_argument("image_path")
    ast_up.add_argument("--kind", choices=("user_ref", "character", "environment"), default="user_ref")
    ast_up.add_argument("--name", default=None)
    ast_up.add_argument("--role-note", default="")

    ast_rp = ast_sub.add_parser("replace-image", parents=[parent], help="Replace an existing image asset file (e.g. ComfyUI output).")
    ast_rp.add_argument("project")
    ast_rp.add_argument("asset", help="Asset ID or exact name.")
    ast_rp.add_argument("image_path")

    ast_pt = ast_sub.add_parser("patch", parents=[parent], help="Patch asset metadata/prompt/model.")
    ast_pt.add_argument("project")
    ast_pt.add_argument("asset", help="Asset ID or exact name.")
    ast_pt.add_argument("--name", default=None)
    ast_pt.add_argument("--role-note", default=None)
    ast_pt.add_argument("--prompt", default=None)
    ast_pt.add_argument("--model", default=None)

    ast_dl = ast_sub.add_parser("delete", parents=[parent], help="Atomically delete an asset (pass --unbind-shots if referenced).")
    ast_dl.add_argument("project")
    ast_dl.add_argument("asset", help="Asset ID or exact name.")
    ast_dl.add_argument("--unbind-shots", action="store_true")

    ast_ir = ast_sub.add_parser("image-runs", parents=[parent], help="List paginated candidate image_runs for an asset.")
    ast_ir.add_argument("project")
    ast_ir.add_argument("asset", help="Asset ID or exact name.")
    ast_ir.add_argument("--limit", type=int, default=20)
    ast_ir.add_argument("--offset", type=int, default=0)

    ast_sr = ast_sub.add_parser("select-run", parents=[parent], help="CAS-switch an asset's active image to a succeeded candidate image_run.")
    ast_sr.add_argument("project")
    ast_sr.add_argument("asset", help="Asset ID or exact name.")
    ast_sr.add_argument("--run", required=True, help="Target image_run_id.")
    ast_sr.add_argument("--source", choices=("user_selected", "agent_selected"), default="agent_selected")

    ast_pr = ast_sub.add_parser("promote-run", parents=[parent], help="$0 copy a succeeded candidate image_run into a new independent asset (preserves source primary).")
    ast_pr.add_argument("project")
    ast_pr.add_argument("asset", help="Source asset ID or exact name.")
    ast_pr.add_argument("--run", required=True, help="Succeeded image_run_id belonging to the source asset.")
    ast_pr.add_argument("--kind", choices=("user_ref", "character"), default="user_ref")
    ast_pr.add_argument("--name", default=None, help="Optional name for the promoted asset.")
    ast_pr.add_argument("--role-note", default=None, help="Optional role note (defaults to inheriting non-operational source note).")

    ast_ed = ast_sub.add_parser("edit", parents=[parent], help="Async /v1/images/edits image edit job (supports multi-ref & --dry-run).")
    ast_ed.add_argument("project")
    ast_ed.add_argument("asset", help="Target asset ID or exact name.")
    ast_ed.add_argument("--prompt", default=None, help="Edit instruction prompt (mutually exclusive with --prompt-file).")
    ast_ed.add_argument("--prompt-file", default=None, help="Read edit prompt from a UTF-8 file (mutually exclusive with --prompt).")
    ast_ed.add_argument("--raw-prompt", action="store_true", help="Unix passthrough mode (allows up to 16,000 chars and preserves exact whitespace/newlines).")
    ast_ed.add_argument("--refs", default=None, help="Comma-separated reference asset IDs or exact names.")
    ast_ed.add_argument("--format", choices=("standard", "turnaround_4view"), default="standard")
    ast_ed.add_argument("--n", type=int, choices=tuple(range(1, 11)), default=1)
    ast_ed.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png", help="Output image format (default: png).")
    ast_ed.add_argument("--ratio", default=None, help="Target ratio override (defaults to project ratio).")
    ast_ed.add_argument("--no-self", action="store_true", help="Do not prepend the target asset itself as primary image.")
    ast_ed.add_argument("--source-image-run-id", default=None, help="Edit from a specific succeeded candidate image_run_id of this asset instead of its current primary (incompatible with --no-self).")
    ast_ed.add_argument("--budget-usd", type=float, default=None, help="Optional local cumulative project budget cap (video+image) in USD.")
    ast_ed.add_argument("--dry-run", action="store_true", help="Print sanitized request and cost estimate without calling paid API.")
    ast_ed.add_argument("--wait", action="store_true", help="Poll image job until terminal status or timeout.")
    ast_ed.add_argument("--poll-sec", type=float, default=2.0)
    ast_ed.add_argument("--timeout-sec", type=float, default=180.0)

    ast_dp = ast_sub.add_parser("derive-portrait", parents=[parent], help="Derive a close-up portrait child asset from a root character anchor (INV-28).")
    ast_dp.add_argument("project")
    ast_dp.add_argument("asset", help="Root character asset ID or exact name.")
    ast_dp.add_argument("--name", default=None)
    ast_dp.add_argument("--prompt", default=None)
    ast_dp.add_argument("--n", type=int, choices=tuple(range(1, 11)), default=1)
    ast_dp.add_argument("--output-format", choices=("png", "jpeg", "webp"), default="png", help="Output image format (default: png).")
    ast_dp.add_argument("--budget-usd", type=float, default=None)
    ast_dp.add_argument("--dry-run", action="store_true")
    ast_dp.add_argument("--wait", action="store_true")
    ast_dp.add_argument("--poll-sec", type=float, default=2.0)
    ast_dp.add_argument("--timeout-sec", type=float, default=180.0)

    ast_ins = ast_sub.add_parser("inspect", parents=[parent], help="$0 download primary or candidate images locally (optional FFmpeg contact sheet).")
    ast_ins.add_argument("project")
    ast_ins.add_argument("asset", help="Asset ID or exact name.")
    ast_ins.add_argument("--all-runs", action="store_true", help="Download succeeded candidate image_runs and optionally build a contact sheet.")
    ast_ins.add_argument("--limit", type=int, default=8, help="Max candidate runs to download when --all-runs is set (default: 8).")
    ast_ins.add_argument("--thumb", action="store_true", help="Download cached 360px JPEG thumbnails instead of full-size images.")
    ast_ins.add_argument("--out", default=None, help="Optional output directory.")
    ast_ins.add_argument("--no-sheet", action="store_true", help="Skip optional FFmpeg contact sheet generation.")

    ast_iv = ast_sub.add_parser("inspect-vision", parents=[parent], help="Run vision card inspection or $0 --export-context for local Agent reading.")
    ast_iv.add_argument("project")
    ast_iv.add_argument("asset", help="Asset ID or exact name.")
    ast_iv.add_argument("--engine", choices=("default", "fast"), default="default")
    ast_iv.add_argument(
        "--export-context",
        nargs="?",
        const="-",
        default=None,
        help="Zero-cost export of asset image metadata/path for local Agent vision reading ('-' for stdout).",
    )
    ast_iv.add_argument("--wait", action="store_true")
    ast_iv.add_argument("--poll-sec", type=float, default=2.0)
    ast_iv.add_argument("--timeout-sec", type=float, default=180.0)

    ast_cv = ast_sub.add_parser("confirm-vision", parents=[parent], help="Confirm an asset's latest vision card with CAS card_id binding.")
    ast_cv.add_argument("project")
    ast_cv.add_argument("asset", help="Asset ID or exact name.")
    ast_cv.add_argument("--card", required=True, help="card_id from the asset's current vision_card.")
    ast_cv.add_argument("--apply-role-note", action="store_true", help="Write summary into asset role_note.")
    ast_cv.add_argument("--summary-override", default=None, help="Optional summary override when --apply-role-note is set.")

    ast_cr = ast_sub.add_parser("crop", parents=[parent], help="$0 local FFmpeg image crop (ratio_center or normalized_box).")
    ast_cr.add_argument("project")
    ast_cr.add_argument("asset", help="Asset ID or exact name.")
    ast_cr.add_argument("--mode", choices=("ratio_center", "normalized_box"), required=True)
    ast_cr.add_argument("--ratio", default=None, help="Target ratio for ratio_center (e.g. 9:16, 3:4, 16:9).")
    ast_cr.add_argument("--box", default=None, help="Normalized crop box 'x,y,w,h' for normalized_box mode.")
    ast_cr.add_argument("--replace", action="store_true", help="Replace source asset in place (default creates new user_ref).")
    ast_cr.add_argument("--name", default=None, help="Optional name for new cropped user_ref asset.")
    ast_cr.add_argument("--replace-in-shot", default=None, help="Shot index or ID in which to replace the source asset ref.")

    # studio preset <list|create|update|delete>
    pr = sub.add_parser("preset", parents=[parent], help="Manage built-in and custom style presets.")
    pr_sub = pr.add_subparsers(dest="preset_action", required=True)

    pr_l = pr_sub.add_parser("list", parents=[parent], help="List style presets.")
    pr_l.add_argument("--custom-only", action="store_true")

    pr_c = pr_sub.add_parser("create", parents=[parent], help="Create a custom style preset.")
    pr_c.add_argument("--name", required=True)
    pr_c.add_argument("--image-style", required=True)
    pr_c.add_argument("--env-style", default="")
    pr_c.add_argument("--video-style", default="")
    pr_c.add_argument("--ratio", default=None)

    pr_u = pr_sub.add_parser("update", parents=[parent], help="Update a custom style preset.")
    pr_u.add_argument("preset_id")
    pr_u.add_argument("--name", default=None)
    pr_u.add_argument("--image-style", default=None)
    pr_u.add_argument("--env-style", default=None)
    pr_u.add_argument("--video-style", default=None)
    pr_u.add_argument("--ratio", default=None)
    pr_u.add_argument("--expected-revision", type=int, default=None)

    pr_d = pr_sub.add_parser("delete", parents=[parent], help="Delete a custom style preset (requires --yes).")
    pr_d.add_argument("preset_id")
    pr_d.add_argument("--yes", action="store_true")

    # studio continuity <show|set>
    cn = sub.add_parser("continuity", parents=[parent], help="Read or update slim #34 continuity notes.")
    cn_sub = cn.add_subparsers(dest="continuity_action", required=True)

    cn_s = cn_sub.add_parser("show", parents=[parent], help="Show project continuity notes.")
    cn_s.add_argument("project")

    cn_set = cn_sub.add_parser("set", parents=[parent], help="Update project continuity notes.")
    cn_set.add_argument("project")
    cn_set.add_argument("--constraints", default=None, help="Scene/wardrobe/axis constraints text.")
    cn_set.add_argument("--handoff", default=None, help="Next-episode handoff notes.")
    cn_set.add_argument("--tags", default=None, help="Comma-separated tags (max 12).")
    cn_set.add_argument("--confirm", action="store_true", help="Mark continuity notes as manually confirmed.")
    cn_set.add_argument("--expected-updated-at", type=float, default=None)

    # studio create-sequel PROJECT
    sq = sub.add_parser("create-sequel", parents=[parent], help="Create a sequel project sharing live parent assets.")
    sq.add_argument("project")
    sq.add_argument("--title", default=None)
    sq.add_argument("--story", default=None)
    sq.add_argument("--story-file", default=None)
    sq.add_argument("--idempotency-key", default=None)
    sq.add_argument("--source-export-id", default=None)
    sq.add_argument("--no-copy-assets", action="store_true")
