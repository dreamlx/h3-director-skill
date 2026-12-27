"""Shared helpers, constants, and patch-safe client/ledger factories for studio_cli."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from agent_kit.client import StudioClient, StudioClientError
from agent_kit.ledger import StudioLedger, compute_namespace, ledger_db_path
from studio_shared.video_states import (
    VIDEO_INFLIGHT_STATUSES,
    VIDEO_RECOVERY_STATUSES,
    VIDEO_WAIT_STOP_STATUSES,
)

TERMINAL_RUN_STATES = VIDEO_WAIT_STOP_STATUSES
INFLIGHT_RUN_STATES = frozenset(VIDEO_INFLIGHT_STATUSES)
RECOVERY_RUN_STATES = frozenset(VIDEO_RECOVERY_STATUSES)
TERMINAL_IMAGE_JOB_STATES = frozenset({"succeeded", "partial", "failed", "download_failed", "unknown_submit"})
INFLIGHT_IMAGE_JOB_STATES = frozenset({"queued", "submitting", "downloading"})

ALLOWED_SHOT_PATCH_FIELDS = frozenset(
    {
        "title_zh",
        "story_beat_zh",
        "duration",
        "camera_zh",
        "start_state_en",
        "action_en",
        "end_state_en",
        "handoff_from_prev",
        "audio_en",
        "music_en",
        "dialogue_speaker",
        "dialogue_text",
        "prompt_override_en",
        "mode",
        "asset_ids",
        "video_asset_ids",
        "first_frame_asset_id",
        "last_frame_asset_id",
        "audio_asset_id",
        "active_run_id",
        "included",
        "trim_start_sec",
        "trim_end_sec",
        "expected_updated_at",
    }
)


def _emit(data: Any, *, as_json: bool, text: str | None = None) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif text is not None:
        print(text)
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def _project_work_dir(args: argparse.Namespace, project_id: str) -> Path:
    api_key = os.environ.get("STUDIO_API_KEY", "").strip()
    server_ns = compute_namespace(args.base_url.rstrip("/").lower())
    tenant_ns = compute_namespace(api_key or "anonymous")
    return Path(args.work_dir).expanduser().resolve() / server_ns / tenant_ns / project_id


def _default_get_ledger(args: argparse.Namespace) -> StudioLedger:
    api_key = os.environ.get("STUDIO_API_KEY", "").strip()
    return StudioLedger(ledger_db_path(Path(args.work_dir).expanduser().resolve(), args.base_url, api_key))


_get_ledger = _default_get_ledger


def get_ledger(args: argparse.Namespace) -> StudioLedger:
    """Resolve ledger while honoring unittest patches on either studio_cli or cli.common."""
    mod = sys.modules.get("agent_kit.studio_cli")
    fn = getattr(mod, "_get_ledger", None) if mod is not None else None
    if fn is not None and fn is not _default_get_ledger:
        return fn(args)
    return _get_ledger(args)


def _default_make_client(args: argparse.Namespace) -> StudioClient:
    api_key = os.environ.get("STUDIO_API_KEY", "").strip() or None
    return StudioClient(
        args.base_url,
        api_key=api_key,
        allow_insecure_http=bool(args.allow_insecure_http),
    )


_make_client = _default_make_client


def make_client(args: argparse.Namespace) -> StudioClient:
    """Resolve HTTP client while honoring unittest patches on either studio_cli or cli.common."""
    mod = sys.modules.get("agent_kit.studio_cli")
    fn = getattr(mod, "_make_client", None) if mod is not None else None
    if fn is not None and fn is not _default_make_client:
        return fn(args)
    return _make_client(args)


def _find_shot(proj: dict[str, Any], shot_ref: str) -> dict[str, Any]:
    for s in proj.get("shots") or []:
        if s["id"] == shot_ref:
            return s
    try:
        idx = int(shot_ref)
    except ValueError as exc:
        raise StudioClientError(f"Shot '{shot_ref}' not found in project {proj.get('id')}.") from exc
    for s in proj.get("shots") or []:
        if int(s["shot_index"]) == idx:
            return s
    raise StudioClientError(f"Shot index #{idx} not found in project {proj.get('id')}.")


def _find_asset(proj: dict[str, Any], asset_ref: str) -> dict[str, Any]:
    token = str(asset_ref or "").strip()
    assets = proj.get("assets") or []
    for a in assets:
        if str(a.get("id")) == token:
            return a
    exact_name_matches = [a for a in assets if str(a.get("name") or "") == token]
    if len(exact_name_matches) == 1:
        return exact_name_matches[0]
    if len(exact_name_matches) > 1:
        ids = [str(a.get("id")) for a in exact_name_matches]
        raise StudioClientError(
            f"Asset name {token!r} is ambiguous in project {proj.get('id')} (matches IDs: {ids}). Pass exact asset ID."
        )
    raise StudioClientError(f"Asset '{token}' not found in project {proj.get('id')}.")


def _load_json_object_file(path_str: str, flag_name: str) -> dict[str, Any]:
    tp = Path(path_str)
    if not tp.is_file():
        raise StudioClientError(f"{flag_name} file not found: {tp}")
    try:
        obj = json.loads(tp.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StudioClientError(
            f"{flag_name} must contain valid JSON (line {exc.lineno}, col {exc.colno})."
        ) from exc
    if not isinstance(obj, dict):
        raise StudioClientError(f"{flag_name} must contain a JSON object.")
    return obj


def _read_optional_story(story: str | None, story_file: str | None) -> str | None:
    if story is not None and story_file is not None:
        raise StudioClientError("Cannot combine --story with --story-file.")
    if story_file is not None:
        sf = Path(story_file)
        if not sf.is_file():
            raise StudioClientError(f"--story-file not found: {sf}")
        return sf.read_text(encoding="utf-8")
    return story


def _pick_run_for_shot(proj: dict[str, Any], shot: dict[str, Any], explicit_run_id: str | None = None) -> dict[str, Any] | None:
    runs = proj.get("runs") or []
    runs_by_id = {r["id"]: r for r in runs}
    if explicit_run_id:
        r = runs_by_id.get(explicit_run_id)
        if not r or r["shot_id"] != shot["id"]:
            raise StudioClientError(f"Run '{explicit_run_id}' does not belong to shot #{shot['shot_index']}.")
        return r
    active_id = shot.get("active_run_id")
    if active_id and active_id in runs_by_id and runs_by_id[active_id].get("status") == "succeeded":
        return runs_by_id[active_id]
    cands = [r for r in runs if r["shot_id"] == shot["id"] and r.get("status") == "succeeded" and r.get("video_url")]
    return cands[0] if cands else None


def _reconcile_ledger(ledger: StudioLedger, proj: dict[str, Any]) -> list[dict[str, Any]]:
    pid = proj["id"]
    runs = proj.get("runs") or []
    runs_by_id = {r["id"]: r for r in runs}
    runs_by_key = {r["idempotency_key"]: r for r in runs if r.get("idempotency_key")}
    updates: list[dict[str, Any]] = []

    for op in ledger.get_active_or_uncertain_ops(pid):
        matched = None
        if op.get("run_id") and op["run_id"] in runs_by_id:
            matched = runs_by_id[op["run_id"]]
        elif op.get("idempotency_key") and op["idempotency_key"] in runs_by_key:
            matched = runs_by_key[op["idempotency_key"]]

        if matched:
            r_status = matched.get("status")
            if r_status in TERMINAL_RUN_STATES and op["state"] != r_status:
                ledger.update_operation_status(
                    op["operation_id"],
                    r_status,
                    run_id=matched["id"],
                    error_message=matched.get("error_message"),
                )
                updates.append({"operation_id": op["operation_id"], "run_id": matched["id"], "state": r_status})
            elif r_status in INFLIGHT_RUN_STATES and op["state"] != "acknowledged":
                ledger.update_operation_status(op["operation_id"], "acknowledged", run_id=matched["id"])
                updates.append({"operation_id": op["operation_id"], "run_id": matched["id"], "state": "acknowledged"})
    return updates


def _downstream_continuity_warnings(proj: dict[str, Any], shot: dict[str, Any]) -> list[str]:
    target_run_ids = {r["id"] for r in (proj.get("runs") or []) if r["shot_id"] == shot["id"]}
    assets_by_id = {a["id"]: a for a in (proj.get("assets") or [])}
    warnings: list[str] = []
    for other in proj.get("shots") or []:
        if other["id"] == shot["id"]:
            continue
        ff_id = other.get("first_frame_asset_id")
        if ff_id and ff_id in assets_by_id:
            src_run = assets_by_id[ff_id].get("source_run_id")
            if src_run and src_run in target_run_ids:
                warnings.append(
                    f"Shot #{other['shot_index']} ({other['id']}) uses a tail frame extracted from shot #{shot['shot_index']}; "
                    "re-run `continue-frame` after changing selection/trim/skip."
                )
    return warnings


def _ensure_cached_video(client: StudioClient, args: argparse.Namespace, project_id: str, run: dict[str, Any]) -> Path:
    video_url = run.get("video_url")
    if not video_url:
        raise StudioClientError(f"Run {run['id']} has no downloadable video_url.")
    dest = _project_work_dir(args, project_id) / "media" / f"{run['id']}.mp4"
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    return client.download_studio_media(video_url, dest, verify_video=True)


def poll_image_job(
    client: StudioClient,
    job_id: str,
    *,
    timeout_sec: float = 180.0,
    poll_sec: float = 2.0,
    initial_job: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Poll GET /api/image-jobs/{job_id} until terminal state or timeout.
    Returns (job_dict, timed_out). Never resubmits any paid request on timeout.
    """
    if initial_job and initial_job.get("status") in TERMINAL_IMAGE_JOB_STATES:
        return initial_job, False
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    interval = max(0.0, float(poll_sec))
    last_job: dict[str, Any] = dict(initial_job or {"job_id": job_id, "status": "queued"})
    while True:
        cur = client.get_image_job(job_id)
        last_job = cur
        if cur.get("status") in TERMINAL_IMAGE_JOB_STATES:
            return cur, False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return last_job, True
        time.sleep(min(interval, remaining))


def format_pricing_note(pricing: dict[str, Any] | None) -> str:
    if not isinstance(pricing, dict):
        return "pricing=unknown"
    status = str(pricing.get("estimate_status") or "unverified")
    cost = pricing.get("estimated_cost_usd")
    min_c = pricing.get("estimated_cost_min_usd")
    if cost is not None:
        return f"est=${float(cost):.4f} ({status})"
    if min_c is not None:
        return f"est>=${float(min_c):.4f} ({status}, unverified upper bound)"
    return f"est=unknown ({status})"


def _resolve_prompt_arg(prompt: str | None, prompt_file: str | None) -> str | None:
    """Resolve mutually exclusive --prompt vs --prompt-file (regular UTF-8 file, <=64 KiB)."""
    if prompt is not None and prompt_file is not None:
        raise StudioClientError("Cannot combine --prompt with --prompt-file.")
    if prompt_file is None:
        return prompt
    path = Path(prompt_file)
    if path.is_symlink() or not path.exists() or not path.is_file():
        raise StudioClientError(
            f"--prompt-file must point to an existing regular UTF-8 file: {prompt_file!r}"
        )
    data = path.read_bytes()
    if len(data) > 65536:
        raise StudioClientError(
            f"--prompt-file exceeds 64 KiB limit ({len(data)} bytes): {prompt_file!r}"
        )
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StudioClientError(f"--prompt-file must be valid UTF-8: {exc}") from exc


def format_image_job_summary_lines(job: dict[str, Any]) -> list[str]:
    jid = job.get("job_id") or job.get("id") or "?"
    status = job.get("status") or "unknown"
    lines = [
        f"Image job {jid}: status={status} succeeded={job.get('succeeded_count', 0)}/{job.get('requested_n', 1)} "
        f"failed={job.get('failed_count', 0)} applied={job.get('applied', False)}"
    ]
    if job.get("apply_reason"):
        lines.append(f"  apply_reason={job['apply_reason']}")
    if job.get("error_code") or job.get("error_message"):
        lines.append(f"  error: [{job.get('error_code') or 'error'}] {job.get('error_message') or ''}")
    if status == "unknown_submit":
        lines.append(
            "  CRITICAL: job is unknown_submit — DO NOT automatically retry! Verify upstream status/billing manually first."
        )
    res = job.get("result")
    if isinstance(res, dict):
        if res.get("image_run_ids"):
            lines.append(f"  image_run_ids={res['image_run_ids']} current={res.get('current_image_run_id')}")
        for pe in res.get("partial_errors") or []:
            lines.append(f"  partial_error[{pe.get('index')}]: [{pe.get('code')}] {pe.get('message')}")
        if isinstance(res.get("routing_advice"), dict):
            ra = res["routing_advice"]
            lines.append(
                f"  routing_advice: recommended={ra.get('recommended_mode')} ({ra.get('reason_code')}) — {ra.get('reason_zh')}"
            )
    return lines
