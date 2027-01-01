"""Shared helpers, constants, and patch-safe client/ledger factories for studio_cli."""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Literal

from agent_kit.client import StudioClient, StudioClientError
from agent_kit.ledger import StudioLedger, compute_namespace, ledger_db_path
from agent_kit.media_tools import _resolve_ffprobe_for, resolve_ffmpeg_binaries
from studio_shared.video_states import (
    VIDEO_INFLIGHT_STATUSES,
    VIDEO_RECOVERY_STATUSES,
    VIDEO_WAIT_STOP_STATUSES,
)

TERMINAL_RUN_STATES = VIDEO_WAIT_STOP_STATUSES


def cli_prog_name() -> str:
    """Return the active CLI entrypoint name for actionable next-step hints."""
    return "h3_director.py" if Path(sys.argv[0]).name == "h3_director.py" else "studio"
INFLIGHT_RUN_STATES = frozenset(VIDEO_INFLIGHT_STATUSES)
RECOVERY_RUN_STATES = frozenset(VIDEO_RECOVERY_STATUSES)
TERMINAL_IMAGE_JOB_STATES = frozenset({"succeeded", "partial", "failed", "download_failed", "unknown_submit"})
INFLIGHT_IMAGE_JOB_STATES = frozenset({"queued", "submitting", "running", "downloading"})
IMAGE_JOB_WAIT_SEC = 660.0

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
    runs_by_id = {run["id"]: run for run in proj.get("runs") or []}
    if explicit_run_id:
        run = runs_by_id.get(explicit_run_id)
        if not run or run["shot_id"] != shot["id"]:
            raise StudioClientError(f"Run '{explicit_run_id}' does not belong to shot #{shot['shot_index']}.")
        return run
    active_id = shot.get("active_run_id")
    if not active_id:
        return None
    selected = runs_by_id.get(active_id)
    if selected and selected["shot_id"] == shot["id"] and selected.get("status") == "succeeded":
        return selected
    raise StudioClientError(
        f"Selected run '{active_id}' is unavailable for shot #{shot['shot_index']}. "
        "Select a succeeded run or pass --run to inspect-shot or qa-shot.",
        code="selected_run_unavailable",
        context={"shot_id": shot["id"], "run_id": active_id},
    )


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
    if dest.is_file():
        # Probe metadata only. Skip the full FFmpeg filter discovery on the common path.
        ffprobe = _resolve_ffprobe_for(os.environ.get("FFMPEG_BIN")) or resolve_ffmpeg_binaries()["ffprobe_path"]
        if not ffprobe:
            raise StudioClientError("ffprobe is required to validate cached videos. Run studio doctor.")
        try:
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-select_streams", "V:0", "-show_entries",
                 "stream=width,height,duration:format=duration", "-of", "json", str(dest)],
                capture_output=True, text=True, timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise StudioClientError(f"Could not probe cached video {dest.name}: {exc}") from exc
        if probe.returncode == 0:
            try:
                metadata = json.loads(probe.stdout)
                stream = metadata["streams"][0]
                duration = float(stream.get("duration") or metadata["format"]["duration"])
                if int(stream["width"]) > 0 and int(stream["height"]) > 0 and math.isfinite(duration) and duration > 0:
                    return dest
            except (ValueError, TypeError, KeyError, IndexError):
                pass
        dest.unlink(missing_ok=True)
    return client.download_studio_media(video_url, dest, verify_video=True)


def get_image_api_mode(client: StudioClient, config: dict[str, Any] | None = None) -> Literal["v1", "v2"]:
    config = client.config() if config is None else config
    pricing = config.get("image_pricing")
    # Older Studio servers do not publish the protocol in /api/config.
    return "v2" if isinstance(pricing, dict) and pricing.get("image_api_mode") == "v2" else "v1"


def resolve_asset_image_model(
    client: StudioClient, asset: dict[str, Any], requested_model: str | None, config: dict[str, Any],
) -> str:
    """Mirror registered-model precedence and ask Studio to resolve a preset or server default."""
    models = config.get("image_models")
    registry = {
        entry["id"] for entry in models if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    } if isinstance(models, list) else set()
    known = registry or {"MiniMax-H3-Image", "z-image-turbo", "chroma1-hd"}
    for candidate in (requested_model, asset.get("image_model")):
        if isinstance(candidate, str) and candidate.strip() in known:
            return candidate.strip()
    if registry:
        preview = client.compile_preview_asset(
            asset["id"], {"model": requested_model} if requested_model else {},
        )
        resolved = preview.get("model")
        if isinstance(resolved, str) and resolved in registry:
            return resolved
        raise StudioClientError("Studio did not return a registered image model in its preview.")
    return "MiniMax-H3-Image"


def poll_image_job(
    client: StudioClient,
    job_id: str,
    *,
    timeout_sec: float = IMAGE_JOB_WAIT_SEC,
    poll_sec: float = 2.0,
    initial_job: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """
    Poll GET /api/image-jobs/{job_id} until terminal state or timeout.
    Retry up to five consecutive transient read failures. Never resubmit a paid request.
    A zero wait budget takes one snapshot with the client's normal request timeout.
    """
    if initial_job and initial_job.get("status") in TERMINAL_IMAGE_JOB_STATES:
        return initial_job, False
    wait_budget = max(0.0, float(timeout_sec))
    if wait_budget == 0:
        job = client.get_image_job(job_id)
        return job, job.get("status") not in TERMINAL_IMAGE_JOB_STATES

    deadline = time.monotonic() + wait_budget
    interval = max(0.0, float(poll_sec))
    last_job: dict[str, Any] = dict(initial_job or {"job_id": job_id, "status": "queued"})
    consecutive_failures = 0
    last_error: StudioClientError | None = None
    has_read = False
    min_read_budget = 0.5
    while (remaining := deadline - time.monotonic()) > 0:
        if has_read and remaining < min_read_budget:
            break
        try:
            last_job = client.get_image_job(job_id, timeout=remaining)
        except StudioClientError as exc:
            if not exc.is_transient_read_failure:
                raise
            if has_read and deadline - time.monotonic() < min_read_budget:
                return last_job, True
            last_error = exc
            consecutive_failures += 1
            if consecutive_failures > 5:
                break
            delay = min(10.0, interval * 2 ** (consecutive_failures - 1))
        else:
            if last_job.get("status") in TERMINAL_IMAGE_JOB_STATES:
                return last_job, False
            has_read = True
            last_error = None
            consecutive_failures = 0
            delay = interval
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
    if last_error is not None and not (has_read and remaining < min_read_budget):
        raise StudioClientError(
            f"Unable to read image job {job_id} after {consecutive_failures} consecutive GET failures: "
            f"{last_error}. Check the existing job with 'studio image-job status {job_id}'.",
            status_code=last_error.status_code,
            transport_status=last_error.transport_status,
            code=last_error.code,
            context=last_error.context,
        ) from last_error
    return last_job, True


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


def image_job_lookup_command(idempotency_key: str) -> str:
    import shlex

    return f"studio image-job status --idempotency-key {shlex.quote(idempotency_key)}"


def recover_unbound_image_job(
    client: StudioClient,
    ledger: StudioLedger,
    idempotency_key: str,
    *,
    expected_intent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        job = client.get_image_job_by_key(idempotency_key)
    except StudioClientError as exc:
        if exc.status_code != 404:
            raise
        raise StudioClientError(
            f"Image submission is still unconfirmed (key={idempotency_key}). "
            f"Check Studio and upstream billing, then run `{image_job_lookup_command(idempotency_key)}`. "
            "No new paid request was made.",
            status_code=404,
            uncertain_submit=True,
            code="image_job_receipt_unconfirmed",
            context={"idempotency_key": idempotency_key},
        ) from exc
    if expected_intent is None:
        expected_intent = ledger.get_image_operation_by_key(idempotency_key)
    if not _usable_image_receipt(job) or (expected_intent is not None and not _matches_image_receipt(job, expected_intent)):
        raise StudioClientError(
            f"Image job lookup did not return a usable receipt. Check `{image_job_lookup_command(idempotency_key)}`.",
            uncertain_submit=True,
            code="image_job_receipt_unconfirmed",
            context={"idempotency_key": idempotency_key},
        )
    ledger.reconcile_image_job(job, idempotency_key=idempotency_key)
    return job


def image_retry_key(args: argparse.Namespace) -> str | None:
    key = getattr(args, "idempotency_key", None)
    if key is not None and (not key.strip() or getattr(args, "dry_run", False)):
        raise StudioClientError("--idempotency-key requires the original key and cannot be used with --dry-run.")
    return key


def _usable_image_receipt(job: Any) -> bool:
    return (
        isinstance(job, dict)
        and isinstance(job.get("job_id"), str) and bool(job["job_id"].strip())
        and isinstance(job.get("status"), str)
        and job["status"] in TERMINAL_IMAGE_JOB_STATES | INFLIGHT_IMAGE_JOB_STATES
    )


def _matches_image_receipt(job: dict[str, Any], intent: dict[str, Any]) -> bool:
    derive = intent["operation"] == "derive_portrait"
    if derive:
        if not job.get("target_id") or job.get("target_id") == intent["target_id"]:
            return False
        if job.get("derived_asset_id", job["target_id"]) != job["target_id"]:
            return False
    elif job.get("parent_asset_id"):
        return False
    return (
        job.get("project_id") == intent["project_id"]
        and job.get("operation") == ("edit" if derive else intent["operation"])
        and job.get("target_type") == intent["target_type"]
        and job.get("parent_asset_id" if derive else "target_id") == intent["target_id"]
        and job.get("target_slot") == intent["target_slot"]
    )


def submit_cli_image_job(
    client: StudioClient,
    ledger: StudioLedger,
    args: argparse.Namespace,
    *,
    project_id: str,
    target_type: str,
    target_id: str,
    operation: str,
    target_slot: str | None = None,
    payload: dict[str, Any],
    pricing: dict[str, Any],
    submit: Callable[[dict[str, Any]], dict[str, Any]],
    retry_command: tuple[str, ...],
) -> dict[str, Any]:
    """Reserve one paid intent, recover its old receipt, or explicitly submit the same key."""
    import hashlib
    import re
    import shlex

    receipt_key = image_retry_key(args)
    body = {key: value for key, value in payload.items() if key != "idempotency_key"}
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()[:24]
    key = receipt_key or f"{payload['idempotency_key']}.d{digest}"
    intent = ledger.record_image_operation(
        project_id=project_id, target_type=target_type, target_id=target_id, target_slot=target_slot,
        operation=operation, idempotency_key=key, requested_n=int(payload["n"]),
        pricing=pricing, state="submitting", budget_usd=getattr(args, "budget_usd", None),
        reuse_unbound_submission=True, expected_unbound_key=receipt_key,
    )
    if receipt_key is not None or intent["idempotency_key"] != key:
        key = intent["idempotency_key"]
        try:
            job = recover_unbound_image_job(client, ledger, key, expected_intent=intent)
        except StudioClientError as exc:
            if exc.status_code != 404 or exc.code != "image_job_receipt_unconfirmed":
                raise
            if receipt_key is None:
                command = shlex.join((*retry_command, "--idempotency-key", key))
                raise StudioClientError(
                    f"{exc} After confirming the original request did not reach Studio, "
                    f"repeat `{command}` with the original flags.",
                    status_code=404, uncertain_submit=True, code=exc.code, context=exc.context,
                ) from exc
            stored_digest = re.search(r"\.d([0-9a-f]{24})$", key)
            if int(payload["n"]) != intent["requested_n"] or (stored_digest and stored_digest[1] != digest):
                raise StudioClientError(
                    "The original flags or target version do not match this key. "
                    f"Check `{image_job_lookup_command(key)}` without resubmitting.",
                    code="image_job_intent_mismatch", context={"idempotency_key": key},
                ) from exc
        else:
            return {**job, "recovered": True}

    try:
        job = submit({**body, "idempotency_key": key})
        if not _usable_image_receipt(job):
            raise StudioClientError("Studio did not return a usable image job receipt.", uncertain_submit=True)
    except StudioClientError as exc:
        uncertain = exc.uncertain_submit or exc.status_code in (None, 408) or exc.status_code >= 500
        if receipt_key is None or uncertain:
            ledger.update_image_operation_status(
                key, "unknown_submit" if uncertain else "failed", error_message=str(exc), only_unbound=True,
            )
        if not uncertain:
            raise
        raise StudioClientError(
            f"Image submission UNCERTAIN (key={key}). DO NOT automatically retry! "
            f"Check `{image_job_lookup_command(key)}` before retrying. {exc}",
            status_code=exc.status_code, uncertain_submit=True, code=exc.code,
            transport_status=exc.transport_status,
            context={**(exc.context or {}), "idempotency_key": key},
        ) from exc
    ledger.update_image_operation_status(
        key, job["status"], job_id=job["job_id"], error_message=job.get("error_message"), only_unbound=True,
    )
    return job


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
    if job.get("can_resume"):
        lines.append(f"  Resume the existing task ($0): studio image-job resume {jid}")
    if status == "unknown_submit" and job.get("generation_blocked"):
        lines.append(f"  After checking billing: studio image-job abandon {jid} --confirm-billing-checked")
    res = job.get("result")
    if isinstance(res, dict):
        if res.get("image_run_ids"):
            lines.append(f"  image_run_ids={res['image_run_ids']} current={res.get('current_image_run_id')}")
        for pe in res.get("partial_errors") or []:
            lines.append(f"  partial_error[{pe.get('index')}]: [{pe.get('code')}] {pe.get('message')}")
        if isinstance(res.get("routing_advice"), dict):
            ra = res["routing_advice"]
            lines.append(
                f"  routing_advice: recommended={ra.get('recommended_mode')} ({ra.get('reason_code')})"
            )
    return lines
