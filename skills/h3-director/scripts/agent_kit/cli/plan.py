"""CLI commands for diagnostics, auditing, catalogs, blueprint import, and status."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from agent_kit.blueprint import (
    audit_blueprint,
    load_blueprint_file,
    query_local_lexicon,
    run_director_static_audit,
)
from agent_kit.client import StudioClientError, compute_brief_source_digest
from agent_kit.media_tools import check_ffmpeg_capabilities
from studio_shared.video_states import compute_shot_video_affordances

from . import common


def _parse_since_ts(raw: str | None) -> float | None:
    if raw is None or not str(raw).strip():
        return None
    val = str(raw).strip()
    try:
        return float(val)
    except ValueError:
        pass
    from datetime import datetime, timezone

    iso = val[:-1] + "+00:00" if val.endswith("Z") else val
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise StudioClientError(
            f"Invalid --since value {val!r}; pass Unix epoch seconds or ISO-8601 timestamp."
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def cmd_billing(args: argparse.Namespace) -> int:
    since_ts = _parse_since_ts(getattr(args, "since", None))
    gateway_url = str(getattr(args, "gateway_url", "") or "").strip() or "https://h3.ai4all.me"
    with common.make_client(args) as client:
        report = client.fetch_gateway_billing_logs(
            gateway_url,
            since_ts=since_ts,
            only_consumption=not bool(getattr(args, "all_types", False)),
            limit=int(getattr(args, "limit", 100)),
            include_raw=bool(getattr(args, "raw", False)),
            allow_insecure_http=bool(getattr(args, "allow_insecure_http", False)),
        )
    lines = [
        f"Gateway billing ({report['gateway_url']}) | rows={report['row_count']} total=${report['total_usd']:.6f} ({report['total_quota']} quota)"
    ]
    if report.get("refund_count"):
        lines.append(
            f"  gross=${report['gross_usd']:.6f} - refunded=${report['refunded_usd']:.6f} = net=${report['net_usd']:.6f}"
        )
    for model_name, stats in sorted((report.get("by_model") or {}).items()):
        lines.append(
            f"  - {model_name}: {stats['count']} row(s), ${stats['usd']:.6f} ({stats['quota']} quota)"
        )
    if report.get("latest_created_at") is not None:
        lines.append(f"  latest_created_at: {int(report['latest_created_at'])}")
    common._emit(report, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    ff = check_ffmpeg_capabilities()
    raw_key = os.environ.get("STUDIO_API_KEY", "").strip()
    has_key = bool(raw_key)
    key_fingerprint = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12] if raw_key else None
    require_auth = bool(getattr(args, "require_auth", False))
    auth_failed = False
    result: dict[str, Any] = {
        "base_url": args.base_url,
        "has_studio_api_key": has_key,
        "key_fingerprint": key_fingerprint,
        "ffmpeg": ff,
        "server": None,
        "auth_check": None,
        "warnings": [],
    }
    if not ff["ffmpeg"] or not ff["ffprobe"]:
        result["warnings"].append(
            "ffmpeg/ffprobe missing on PATH. Cloud video generation and cloud MP4 export with mov_text soft subtitles "
            "still work without local FFmpeg. For contact sheets (inspect-shot), local audio mixing (mix-audio), or hard "
            "subtitle burn-in on macOS, install 'brew install ffmpeg-full' (or 'brew install ffmpeg' plus Pillow)."
        )
    if not ff["filters"].get("subtitles"):
        result["warnings"].append(
            "FFmpeg 'subtitles' filter (libass) unavailable; SRT export and --soft-subtitles work, "
            "or install Homebrew 'brew install ffmpeg-full' on macOS (auto-detected) for hard burn-in."
        )
    if not ff["cjk_font"]:
        result["warnings"].append("No common CJK font detected; pass --font when burning Chinese subtitles.")

    with common.make_client(args) as client:
        health = client.health()
        cfg = client.config()
        result["server"] = {
            "health": health,
            "duration_sec": (cfg.get("official_limits") or {}).get("duration_sec"),
            "dialogue_rate_limits": cfg.get("dialogue_rate_limits"),
            "pricing_usd": (cfg.get("project_policy") or {}).get("pricing_usd"),
        }
        if health.get("has_server_h3_key"):
            result["warnings"].append("Server has_server_h3_key=true (production redline expects false / BYOK).")
        if has_key:
            try:
                projects = client.list_projects()
                presets = client.list_style_presets()
                custom_count = sum(1 for p in presets if p.get("is_custom"))
                tenant_id: str | None = None
                try:
                    quota = client.get_tenant_quota()
                    if isinstance(quota, dict) and quota.get("tenant_id"):
                        tenant_id = str(quota["tenant_id"])
                except Exception:
                    tenant_id = None
                result["auth_check"] = {
                    "studio_tenant_ok": True,
                    "tenant_id": tenant_id,
                    "key_fingerprint": key_fingerprint,
                    "project_count": len(projects),
                    "custom_style_count": custom_count,
                    "note": "Tenant access verified; upstream H3 billing key validity is only verified during generation.",
                }
            except Exception as exc:
                auth_failed = True
                result["auth_check"] = {
                    "studio_tenant_ok": False,
                    "tenant_id": None,
                    "key_fingerprint": key_fingerprint,
                    "error": str(exc),
                }
                result["warnings"].append(f"Tenant auth check failed: {exc}")
        else:
            result["auth_check"] = {
                "studio_tenant_ok": False,
                "tenant_id": None,
                "key_fingerprint": None,
                "note": "Set STUDIO_API_KEY to verify tenant access.",
            }
            if require_auth:
                auth_failed = True
                result["warnings"].append("STUDIO_API_KEY is missing (--require-auth).")

    lines = [
        f"Studio: {args.base_url} (ok={bool(result['server'])})",
        f"FFmpeg: ffmpeg={ff['ffmpeg']} ffprobe={ff['ffprobe']} path={ff.get('ffmpeg_path') or 'none'} source={ff.get('source') or 'none'} filters={ff['filters']} cjk_font={ff['cjk_font'] or 'none'}",
        f"Auth: {result['auth_check']}",
    ]
    for w in result["warnings"]:
        lines.append(f"WARN: {w}")
    common._emit(result, as_json=args.json, text="\n".join(lines))
    return 1 if auth_failed else 0


def cmd_audit_plan(args: argparse.Namespace) -> int:
    target = args.target
    p = Path(target)
    server_cfg: dict[str, Any] | None = None
    if p.is_file():
        plan, fmt = load_blueprint_file(p)
        ratio = args.ratio
        if not args.offline:
            try:
                with common.make_client(args) as client:
                    server_cfg = client.config()
            except Exception:
                server_cfg = None
    elif (
        args.offline
        or "/" in target
        or "\\" in target
        or p.suffix.lower() in {".yaml", ".yml", ".json"}
        or p.exists()
    ):
        raise StudioClientError(
            f"Blueprint file not found: {target}. Run `prompt-cases --list-templates` to see bundled template paths.",
            code="blueprint_not_found",
            context={"target": target},
        )
    else:
        with common.make_client(args) as client:
            server_cfg = client.config()
            proj = client.get_project(target)
        assets_by_id = {a["id"]: a for a in (proj.get("assets") or [])}
        plan = {
            "project_title": proj["title"],
            "intent_spec": proj.get("intent_spec") or {},
            "staging_block": proj.get("staging_block"),
            "assets": [
                {"kind": a["kind"], "name": a["name"], "role_note": a.get("role_note", ""), "prompt_en": a.get("prompt_en", "")}
                for a in (proj.get("assets") or [])
                if a["kind"] in ("character", "environment", "user_ref")
            ],
            "shots": [
                {
                    **s,
                    "asset_names": [assets_by_id[aid]["name"] for aid in (s.get("asset_ids") or []) if aid in assets_by_id],
                }
                for s in (proj.get("shots") or [])
            ],
        }
        ratio = args.ratio or proj.get("ratio")
        fmt = "project"

    report = audit_blueprint(
        plan,
        server_config=server_cfg,
        target_sec=args.target_sec,
        tolerance_sec=args.tolerance,
        tier=args.tier,
        ratio=ratio,
        allow_user_ref=(fmt == "project"),
    )
    report["format"] = fmt
    if fmt == "project" and not args.offline:
        with common.make_client(args) as client:
            director_audit = client.get_storyboard_audit(target)["static_audit"]
    else:
        director_audit = run_director_static_audit(plan)
    report["director_audit"] = director_audit

    export_ctx_arg = getattr(args, "export_critic_context", None)
    if export_ctx_arg is not None:
        if fmt == "project" and not args.offline:
            with common.make_client(args) as client:
                ctx_payload = client.get_critic_context(target)
        else:
            query_blob = " ".join(
                str(s.get("story_beat_zh") or "") for s in (plan.get("shots") or [])[:6]
            )
            ctx_payload = {
                "format": fmt,
                "project_title": plan.get("project_title") or "",
                "intent_spec": plan.get("intent_spec"),
                "staging_block": plan.get("staging_block"),
                "assets": plan.get("assets") or [],
                "shots": plan.get("shots") or [],
                "static_audit": report,
                "director_audit": director_audit,
                "matched_lexicon_motifs": query_local_lexicon(query_blob, limit=6)["motifs"],
            }
        if export_ctx_arg and export_ctx_arg != "-":
            out_ctx = Path(export_ctx_arg)
            out_ctx.parent.mkdir(parents=True, exist_ok=True)
            out_ctx.write_text(json.dumps(ctx_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            common._emit(
                {"ok": True, "critic_context_path": str(out_ctx), "shot_count": len(plan.get("shots") or [])},
                as_json=args.json,
                text=f"Exported critic context ($0) to {out_ctx}.",
            )
            return 0
        print(json.dumps(ctx_payload, ensure_ascii=False, indent=2))
        return 0

    critic_res = None
    if getattr(args, "critic", False):
        if fmt != "project":
            raise StudioClientError("--critic requires a Studio project_id (for local blueprints, use --export-critic-context).")
        with common.make_client(args) as client:
            critic_res = client.run_project_critic(target)
        report["critic"] = critic_res.get("critic_report")

    s = report["summary"]
    lines = [
        f"Audit ({fmt}): ok={report['ok']} | shots={s['included_count']}/{s['shot_count']} | raw={s['raw_total_sec']}s cut={s['cut_total_sec']}s",
        f"Est cost ({s['pricing_source']}): draft_480P=${s['estimated_draft_480p_usd']} final_768P=${s['estimated_final_768p_usd']} selected({s['selected_tier']})=${s['estimated_selected_tier_usd']}",
    ]
    for err in report["hard_errors"]:
        lines.append(f"ERROR: {err}")
    for w in report["warnings"]:
        lines.append(f"WARN: {w}")
    for di in director_audit.get("issues") or []:
        lines.append(f"DIRECTOR [{di['severity']}]: {di['summary_zh']}")
    if critic_res and critic_res.get("critic_report"):
        cr = critic_res["critic_report"]
        lines.append(
            f"CRITIC: score={cr['overall_score']} verdict={cr['verdict']} — {cr['summary_zh']}"
        )
        for ci in cr.get("issues") or []:
            lines.append(
                f"  [{ci['severity']}] {ci['category']} shots={ci['shot_indices']}: {ci['summary_zh']} -> {ci['fix_suggestion_zh']}"
            )
    common._emit(report, as_json=args.json, text="\n".join(lines))
    return 0 if report["ok"] else 1


def cmd_lexicon(args: argparse.Namespace) -> int:
    res = query_local_lexicon(
        query=args.query or "",
        category=args.category,
        limit=args.limit,
    )
    lines = [
        f"Director Lexicon v{res['version']} (matched {res['matched_count']}/{res['total_motifs']}):"
    ]
    for m in res["motifs"]:
        lines.append(f"- [{m['category']}] {m['id']}: {m['title_zh']}")
        lines.append(f"  shot_grammar: {m['shot_grammar']}")
        if m.get("visual_proxies"):
            lines.append(f"  visual_proxies: {'; '.join(m['visual_proxies'][:2])}")
        if m.get("h3_substitutions"):
            lines.append(f"  h3_note: {m['h3_substitutions'][0]}")
    common._emit(res, as_json=args.json, text="\n".join(lines))
    return 0


def _resolve_template_path_for_cwd(raw_tpl: str) -> str:
    raw = str(raw_tpl or "").strip()
    if not raw:
        return raw
    if Path(raw).is_file():
        return raw
    fname = Path(raw).name
    plan_file = Path(__file__).resolve()
    candidates = [
        plan_file.parents[3] / "templates" / fname if len(plan_file.parents) > 3 else None,
        plan_file.parents[1] / "templates" / fname if len(plan_file.parents) > 1 else None,
    ]
    cwd_resolved = Path.cwd().resolve()
    for cand in candidates:
        if cand is not None and cand.is_file():
            resolved = cand.resolve()
            try:
                return str(resolved.relative_to(cwd_resolved))
            except ValueError:
                return str(resolved)
    return raw


def cmd_prompt_cases(args: argparse.Namespace) -> int:
    from studio_shared.prompt_cases import query_golden_prompt_cases

    res = copy.deepcopy(
        query_golden_prompt_cases(
            query=args.query or "",
            genre=args.genre,
            mode=args.mode,
            task_type=args.task,
            case_id=args.id,
            limit=args.limit,
        )
    )
    res["available_templates"] = [
        _resolve_template_path_for_cwd(tpl) for tpl in (res.get("available_templates") or [])
    ]
    for c in res.get("cases") or []:
        if isinstance(c, dict):
            c.pop("starter", None)
            if c.get("template_file"):
                c["template_file"] = _resolve_template_path_for_cwd(c["template_file"])
    if args.list_templates:
        payload = {
            "version": res["version"],
            "templates": res["available_templates"],
        }
        lines = [f"Available blueprint templates ({len(payload['templates'])}):"]
        for tpl in payload["templates"]:
            lines.append(f"- {tpl}")
        common._emit(payload, as_json=args.json, text="\n".join(lines))
        return 0

    lines = [
        f"Golden Prompt Cases v{res['version']} (matched {res['matched_count']}/{res['total_cases']}, showing {len(res['cases'])}):"
    ]
    if not res["cases"]:
        lines.append(res["fallback_guidance"])
    for c in res["cases"]:
        lines.append(f"\n[{c['id']}] {c['title']} ({c['genre']} | {c['task_type']} | {c['tier_hint']})")
        lines.append(f"  original_intent: {c['original_intent']}")
        lines.append(f"  must_preserve: {'; '.join(c['must_preserve'])}")
        role_parts = [f"{r['slot']}={r['role']}" for r in (c.get("asset_roles") or []) if isinstance(r, dict)]
        if role_parts:
            lines.append(f"  asset_roles: {'; '.join(role_parts)}")
        lines.append(f"  why_it_works: {' '.join(str(c['why_it_works']).split())}")
        lines.append(f"  when_not_to_use: {'; '.join(c['when_not_to_use'])}")
        req = c["final_device_request"]
        lines.append(f"  final_device_request ({req['model']} / {req['mode']}): {' '.join(str(req['prompt']).split())}")
        if c.get("template_file"):
            lines.append(f"  template_file: {c['template_file']}")
    common._emit(res, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_framing_catalog(args: argparse.Namespace) -> int:
    if args.online:
        with common.make_client(args) as client:
            catalog = client.get_framing_catalog()
    else:
        from studio_shared.framing_catalog import load_framing_catalog

        catalog = load_framing_catalog()
    cards = list(catalog.get("cards") or [])
    if args.category:
        cat_f = args.category.strip()
        cards = [c for c in cards if str(c.get("category_zh") or "") == cat_f]
    out = {**catalog, "cards": cards, "count": len(cards)}
    lines = [f"Framing Catalog v{out.get('catalog_version')} ({len(cards)} cards):"]
    for c in cards:
        lines.append(
            f"  - [{c['id']}] {c['name_zh']} ({c['category_zh']}, {c['lens_mm']}mm): {c['plain_name_zh']}"
        )
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_import_plan(args: argparse.Namespace) -> int:
    bp_path = Path(args.blueprint)
    plan, fmt = load_blueprint_file(bp_path)
    server_cfg: dict[str, Any] | None = None
    with common.make_client(args) as client:
        try:
            server_cfg = client.config()
        except Exception:
            server_cfg = None

        audit = audit_blueprint(
            plan,
            server_config=server_cfg,
            target_sec=args.target_sec,
            tolerance_sec=args.tolerance,
            ratio=args.ratio,
        )
        # Hard structural errors are NEVER bypassable by --skip-audit
        if not audit["ok"]:
            common._emit(
                {"ok": False, "hard_errors": audit["hard_errors"], "warnings": audit["warnings"]},
                as_json=args.json,
                text="Import aborted due to structural errors:\n" + "\n".join(f"ERROR: {e}" for e in audit["hard_errors"]),
            )
            return 1
        if audit["warnings"] and not args.skip_audit and not args.json:
            for w in audit["warnings"]:
                print(f"WARN: {w}", file=sys.stderr)

        created_shell_pid: str | None = None
        target_pid = args.project
        replace_mode = args.replace_mode
        title_override = str(args.title).strip() if args.title is not None else ""
        if target_pid == "new":
            create_payload: dict[str, Any] = {
                "title": title_override or plan.get("project_title") or "Untitled Short Film",
                "style_preset": args.style or "none",
                "ratio": args.ratio or "9:16",
            }
            created = client.create_project(create_payload)
            target_pid = created["id"]
            created_shell_pid = target_pid
            replace_mode = "auto"

        plan_payload = {**plan, "project_title": title_override} if title_override else plan
        body: dict[str, Any] = {
            "plan": plan_payload,
            "replace_mode": replace_mode,
        }
        if args.raw_story is not None:
            body["raw_story"] = args.raw_story
        if args.director_notes is not None:
            body["director_notes"] = args.director_notes
        if args.style is not None:
            body["style_preset"] = args.style
        if args.ratio is not None:
            body["ratio"] = args.ratio
        if args.expected_version is not None:
            body["expected_version"] = args.expected_version

        try:
            resp = client.import_plan(target_pid, body)
        except Exception:
            if created_shell_pid:
                try:
                    shell = client.get_project(created_shell_pid)
                    if not shell.get("shots") and not shell.get("assets") and not shell.get("runs"):
                        client.delete_project(created_shell_pid)
                except Exception:
                    pass
            raise

    proj = resp["project"]
    ledger = common.get_ledger(args)
    ledger.record_project(proj["id"], proj["title"], str(bp_path.resolve()))
    created_new_project = bool(created_shell_pid) or bool(resp.get("created_new_project"))
    forked_from = args.project if (args.project != "new" and created_new_project) else None
    fork_note = (
        f"Project {args.project} already contained assets/shots/runs, so replace_mode={replace_mode} "
        f"kept it untouched and created a new project {proj['id']}. "
        f"Note: import-plan intentionally only allows replace_mode=auto|new_project to protect existing work."
        if forked_from
        else ""
    )
    out = {
        "project_id": proj["id"],
        "title": proj["title"],
        "created_new_project": created_new_project,
        "style_preset": resp.get("style_preset"),
        "style_fell_back": resp.get("style_fell_back"),
        "import_meta": resp.get("import_meta"),
        "source_format": fmt,
        "audit_warnings": audit["warnings"],
        **({"forked_from_project_id": forked_from, "note": fork_note} if forked_from else {}),
    }
    if fork_note and not args.json:
        print(f"WARNING: {fork_note}", file=sys.stderr)
    common._emit(
        out,
        as_json=args.json,
        text=f"Imported {fmt} -> project {proj['id']} ({proj['title']}), shots={resp['import_meta']['shot_count']}, assets={resp['import_meta']['asset_count']}, created_new={created_new_project}, style={resp.get('style_preset')}",
    )
    return 0



_VIDEO_RECOVERY_ACTIONS = ("retry_download", "resume")


def _select_status_recovery_targets(proj: dict[str, Any]) -> list[dict[str, Any]]:
    """Select at most one $0 recovery target per shot.

    New servers expose an authoritative video_affordances.action_targets map.
    Its presence (including an empty map) disables the legacy client-side
    selection for that shot. Older servers have no map, so we retain a
    deterministic status-based fallback.
    """
    runs = list(proj.get("runs") or [])
    runs_by_id = {str(run.get("id")): run for run in runs if run.get("id")}
    targets: list[dict[str, Any]] = []

    for shot in proj.get("shots") or []:
        shot_id = str(shot.get("id") or "")
        affordances = shot.get("video_affordances")
        if isinstance(affordances, dict) and "action_targets" in affordances:
            action_map = affordances.get("action_targets")
            selected: tuple[str, str] | None = None
            if isinstance(action_map, dict):
                for action in _VIDEO_RECOVERY_ACTIONS:
                    raw_run_id = action_map.get(action)
                    # The server contract is a scalar run id. Do not infer a
                    # nested target shape that an older server never emitted.
                    if isinstance(raw_run_id, str) and raw_run_id.strip():
                        selected = (action, raw_run_id.strip())
                        break
            if selected is None:
                # action_targets={} is authoritative: do not retry a legacy
                # candidate. cmd_status still reports every missing task_id
                # below for compatibility with the old manual_required field.
                continue
            action, run_id = selected
            run = runs_by_id.get(run_id)
            targets.append(
                {
                    "shot_id": shot_id,
                    "action": action,
                    "run_id": run_id,
                    "run": run,
                    "authoritative": True,
                }
            )
            continue

        # Compatibility path for pre-action-target servers. Reuse the
        # shared state projection instead of maintaining a second ordering rule.
        shot_runs = [
            {**run, "created_at": run.get("created_at") or 0.0}
            for run in runs
            if str(run.get("shot_id") or "") == shot_id
        ]
        if not shot_runs:
            continue
        action_map = compute_shot_video_affordances(shot_runs).get("action_targets") or {}
        selected = next(
            (
                (action, str(action_map[action]))
                for action in _VIDEO_RECOVERY_ACTIONS
                if isinstance(action_map.get(action), str) and action_map.get(action).strip()
            ),
            None,
        )
        if selected is None:
            continue
        action, run_id = selected
        targets.append(
            {
                "shot_id": shot_id,
                "action": action,
                "run_id": run_id,
                "run": runs_by_id.get(run_id),
                "authoritative": False,
            }
        )
    return targets


def _pending_status_image_jobs(proj: dict[str, Any]) -> list[dict[str, Any]]:
    """Return pending/recoverable image jobs for status display only.

    Image recovery is deliberately not triggered by studio status --resume:
    the image-job command owns that explicit action and this release must not
    create an implicit paid POST.
    """
    displayed: list[dict[str, Any]] = []
    for raw_job in proj.get("image_jobs") or []:
        if not isinstance(raw_job, dict):
            continue
        status = str(raw_job.get("status") or "")
        if (
            status in common.INFLIGHT_IMAGE_JOB_STATES
            or status in {"unknown_submit", "download_failed"}
            or bool(raw_job.get("can_resume"))
            or (status == "partial" and raw_job.get("error_code") == "download_failed")
        ):
            displayed.append(dict(raw_job))
    return displayed


def _recovery_error_payload(exc: StudioClientError) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": str(exc)}
    if exc.status_code is not None:
        payload["status_code"] = exc.status_code
    if exc.code:
        payload["code"] = exc.code
    if exc.context:
        payload["context"] = exc.context
    return payload




def _status_recovery_result(
    item: dict[str, Any],
    classification: str,
    reason: str,
    status: str | None = None,
    **extra: Any,
) -> tuple[None, dict[str, Any]]:
    result = {
        **item,
        "classification": classification,
        "reason": reason,
        **extra,
    }
    if status is not None:
        result["status"] = status
    return None, result


def _resume_status_target(
    client: Any, target: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    run = target.get("run")
    run_id = str(target.get("run_id") or (run or {}).get("id") or "")
    shot_id = target.get("shot_id")
    action = str(target.get("action") or "resume")
    item: dict[str, Any] = {
        "run_id": run_id,
        "shot_id": shot_id,
        "action": action,
        "authoritative": bool(target.get("authoritative")),
    }
    if not run:
        return _status_recovery_result(item, "blocked", "target_run_missing")
    run_status = str(run.get("status") or "")
    if not run_id:
        return _status_recovery_result(item, "blocked", "missing_run_id", run_status)
    if str(run.get("shot_id") or "") != str(shot_id or ""):
        return _status_recovery_result(item, "blocked", "target_shot_mismatch", run_status)
    if run_status not in common.INFLIGHT_RUN_STATES | common.RECOVERY_RUN_STATES:
        return _status_recovery_result(item, "skipped", "run_not_recoverable", run_status)
    if not run.get("task_id"):
        return _status_recovery_result(item, "blocked", "missing_task_id", run_status)
    try:
        res = client.resume_run(run_id)
    except StudioClientError as exc:
        return _status_recovery_result(
            item,
            "blocked",
            "resume_request_failed",
            run_status,
            **_recovery_error_payload(exc),
        )
    current = res.get("run") or {}
    if current:
        run.update(current)
    return (
        {
            "run_id": run_id,
            "resumed": res.get("resumed"),
            "status": run_status,
            "current_status": current.get("status", run_status),
        },
        {
            **item,
            "classification": "resumed" if res.get("resumed") else "skipped",
            "status": run_status,
            "current_status": current.get("status", run_status),
        },
    )


def cmd_status(args: argparse.Namespace) -> int:
    ledger = common.get_ledger(args)
    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        reconciled = common._reconcile_ledger(ledger, proj)
        unlocked_ops = 0
        if getattr(args, "unlock_shot", None):
            target_shot = common._find_shot(proj, args.unlock_shot)
            unlocked_ops = ledger.unlock_uncertain_ops(proj["id"], target_shot["id"], reason="manual_unlock")
        resumed: list[dict[str, Any]] = []
        manual_required: list[dict[str, Any]] = []
        recovery_actions: list[dict[str, Any]] = []

        if args.resume:
            manual_required = [
                {
                    "run_id": str(run.get("id") or ""),
                    "shot_id": run.get("shot_id"),
                    "status": run.get("status"),
                    "note": "Missing upstream task_id; verify the original task with the upstream provider.",
                }
                for run in proj.get("runs") or []
                if (
                    run.get("status") in common.INFLIGHT_RUN_STATES | common.RECOVERY_RUN_STATES
                    and not run.get("task_id")
                )
            ]
            for target in _select_status_recovery_targets(proj):
                resumed_item, action_item = _resume_status_target(client, target)
                recovery_actions.append(action_item)
                if resumed_item:
                    resumed.append(resumed_item)
            if resumed:
                reconciled.extend(common._reconcile_ledger(ledger, proj))

    summary = ledger.get_budget_summary(proj["id"])
    tier_depths_map = summary.get("shot_tier_depths") or {}
    shot_rows = []
    runs_list = list(proj.get("runs") or [])
    runs_by_id = {r["id"]: r for r in runs_list}
    shots_by_id = {s["id"]: s for s in (proj.get("shots") or [])}
    inflight_statuses = common.INFLIGHT_RUN_STATES | common.RECOVERY_RUN_STATES
    inflight_runs: list[dict[str, Any]] = []
    inflight_by_shot: dict[str, dict[str, Any]] = {}
    for r in sorted(
        runs_list,
        key=lambda item: (
            int((shots_by_id.get(item.get("shot_id")) or {}).get("shot_index") or 0),
            float(item.get("created_at") or 0.0),
        ),
    ):
        if r.get("status") not in inflight_statuses:
            continue
        shot_obj = shots_by_id.get(r.get("shot_id")) or {}
        info = {
            "run_id": r["id"],
            "shot_id": r.get("shot_id"),
            "shot_index": shot_obj.get("shot_index"),
            "status": r.get("status"),
            "mode": r.get("mode"),
            "resolution": r.get("resolution"),
            "duration": r.get("duration"),
            "task_id": r.get("task_id"),
        }
        inflight_runs.append(info)
        if r.get("shot_id"):
            inflight_by_shot[str(r["shot_id"])] = info

    for s in proj.get("shots") or []:
        active_run = runs_by_id.get(s.get("active_run_id") or "")
        inflight_run = inflight_by_shot.get(str(s["id"]))
        succ_runs = sorted(
            (
                r
                for r in runs_list
                if r.get("shot_id") == s["id"]
                and r.get("status") == "succeeded"
                and bool(r.get("video_url"))
            ),
            key=lambda item: (float(item.get("created_at") or 0.0), str(item.get("id") or "")),
            reverse=True,
        )
        latest_succ = succ_runs[0] if succ_runs else None
        active_playable = bool(
            active_run
            and active_run.get("status") == "succeeded"
            and active_run.get("video_url")
        )
        has_newer_unselected = bool(
            latest_succ
            and (
                not active_playable
                or (
                    latest_succ["id"] != active_run["id"]
                    and float(latest_succ.get("created_at") or 0.0)
                    > float(active_run.get("created_at") or 0.0)
                )
            )
        )
        td = tier_depths_map.get(s["id"]) or {"draft": 0, "upgrade": 0}
        active_video_url = active_run.get("video_url") if active_run else None
        active_local_path: str | None = None
        if active_run and active_video_url:
            cached = common._project_work_dir(args, proj["id"]) / "media" / f"{active_run['id']}.mp4"
            if cached.is_file() and cached.stat().st_size > 0:
                active_local_path = str(cached)
        shot_rows.append(
            {
                "shot_index": s["shot_index"],
                "shot_id": s["id"],
                "title": s.get("title_zh"),
                "title_zh": s.get("title_zh"),
                "mode": s["mode"],
                "included": bool(s.get("included", True)),
                "duration": s["duration"],
                "trim_start_sec": s.get("trim_start_sec", 0.0),
                "trim_end_sec": s.get("trim_end_sec"),
                "depth": summary["shot_depths"].get(s["id"], 0),
                "draft_depth": td.get("draft", 0),
                "upgrade_depth": td.get("upgrade", 0),
                "active_run_id": s.get("active_run_id"),
                "active_run_status": active_run.get("status") if active_run else None,
                "active_run_res": active_run.get("resolution") if active_run else None,
                "active_run_video_url": active_video_url,
                "active_run_local_path": active_local_path,
                "latest_succeeded_run_id": latest_succ["id"] if latest_succ else None,
                "latest_succeeded_run_res": latest_succ.get("resolution") if latest_succ else None,
                "has_newer_unselected_run": has_newer_unselected,
                "newer_unselected_run_id": latest_succ["id"] if (has_newer_unselected and latest_succ) else None,
                "newer_unselected_run_res": latest_succ.get("resolution") if (has_newer_unselected and latest_succ) else None,
                "inflight_run_id": inflight_run["run_id"] if inflight_run else None,
                "inflight_run_status": inflight_run["status"] if inflight_run else None,
                "updated_at": s.get("updated_at"),
                "prompt_override_en": s.get("prompt_override_en"),
                "camera_zh": s.get("camera_zh"),
                "action_en": s.get("action_en"),
                "asset_ids": list(s.get("asset_ids") or []),
                "first_frame_asset_id": s.get("first_frame_asset_id"),
                "last_frame_asset_id": s.get("last_frame_asset_id"),
                "video_asset_ids": list(s.get("video_asset_ids") or []),
                "audio_asset_id": s.get("audio_asset_id"),
            }
        )

    image_jobs = _pending_status_image_jobs(proj)
    out: dict[str, Any] = {
        "project_id": proj["id"],
        "title": proj["title"],
        "ratio": proj["ratio"],
        "style_preset": proj["style_preset"],
        "plan_version": proj.get("plan_version"),
        "shots": shot_rows,
        "inflight_runs": inflight_runs,
        "reconciled": reconciled,
        "image_jobs": image_jobs,
    }
    if args.budget:
        out["budget"] = summary
    if getattr(args, "unlock_shot", None):
        out["unlocked_ops"] = unlocked_ops
    if args.resume:
        out["resumed"] = resumed
        out["manual_required"] = manual_required
        out["recovery_actions"] = recovery_actions

    lines = [
        f"Project {proj['id']} ({proj['title']}) | ratio={proj['ratio']} style={proj['style_preset']} v{proj.get('plan_version')}",
        f"Local CLI committed estimate: ${summary['committed_usd']:.4f} (scope: local_cli_estimated_usd_only; WebUI/other-device spend excluded — use 'studio billing' for true account total)",
    ]
    if summary.get("image_committed_usd", 0.0) > 0 or summary.get("image_has_unverified"):
        unv = " [contains unverified]" if summary.get("image_has_unverified") else ""
        lines.append(
            f"Local CLI image estimate: ${summary.get('image_committed_usd', 0.0):.4f}{unv} "
            f"(combined=${summary.get('total_estimated_usd', summary['committed_usd']):.4f})"
        )
    for sr in shot_rows:
        mark = "ON" if sr["included"] else "SKIP"
        inflight_note = (
            f" inflight={sr['inflight_run_id']} ({sr['inflight_run_status']})"
            if sr["inflight_run_id"]
            else ""
        )
        newer_note = (
            f" newer_unselected={sr['newer_unselected_run_id']} ({sr['newer_unselected_run_res'] or '-'}) "
            f"[run: studio select-run {proj['id']} --shot {sr['shot_index']} --run {sr['newer_unselected_run_id']}]"
            if sr["has_newer_unselected_run"]
            else ""
        )
        lines.append(
            f"  #{sr['shot_index']:02d} [{mark}] {sr['mode']} {sr['duration']}s trim=[{sr['trim_start_sec']},{sr['trim_end_sec']}] depth={sr['draft_depth']}d/{sr['upgrade_depth']}u active={sr['active_run_id'] or '-'} ({sr['active_run_res'] or '-'}){inflight_note}{newer_note}"
        )
    if inflight_runs:
        summary_items = ", ".join(
            f"#{r['shot_index']}:{r['run_id']}({r['status']})" for r in inflight_runs
        )
        label = "Inflight/recovery" if any(r["status"] == "download_failed" for r in inflight_runs) else "Inflight/unknown"
        lines.append(f"{label} runs ({len(inflight_runs)}): {summary_items}")
    if image_jobs:
        lines.append(f"Image pending/recoverable jobs ({len(image_jobs)}):")
        for job in image_jobs:
            jid = job.get("job_id") or job.get("id") or "?"
            status = job.get("status") or "unknown"
            if job.get("can_resume"):
                next_command = f"studio image-job resume {jid}"
            else:
                next_command = f"studio image-job status {jid}"
            lines.append(
                f"  {jid} ({job.get('operation') or '-'}, {status}) -> {next_command}"
            )
    for r in resumed:
        action = "resumed" if r["resumed"] else "already stopped"
        lines.append(f"  Run {r['run_id']} {action} ({r['current_status']})")
    for item in recovery_actions:
        detail = item.get("reason") or item.get("code") or item.get("current_status") or item.get("status") or ""
        lines.append(
            f"  Recovery {item['run_id']} ({item['action']}): {item['classification']}"
            + (f" [{detail}]" if detail else "")
        )
    if args.resume and (
        manual_required
        or any(item["classification"] == "blocked" for item in recovery_actions)
    ):
        lines.append(f"Next step: studio status {proj['id']} --resume --json")
    for m in manual_required:
        lines.append(f"MANUAL_CHECK: run={m['run_id']} status={m['status']} - {m['note']}")
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    retry_job_id = getattr(args, "retry_pass2", None)
    story_text = common._read_optional_story(
        getattr(args, "story", None), getattr(args, "story_file", None)
    )
    if retry_job_id:
        disallowed = []
        if args.project:
            disallowed.append("project")
        if story_text is not None:
            disallowed.append("--story/--story-file")
        for attr, flag in (
            ("director_notes", "--director-notes"),
            ("shots", "--shots"),
            ("mode", "--mode"),
            ("planner_tier", "--planner-tier"),
            ("target_total_sec", "--target-total-sec"),
            ("style", "--style"),
            ("ratio", "--ratio"),
            ("title", "--title"),
            ("replace_mode", "--replace-mode"),
            ("expected_version", "--expected-version"),
        ):
            if getattr(args, attr, None) is not None:
                disallowed.append(flag)
        if disallowed:
            raise StudioClientError(
                f"Cannot combine --retry-pass2 with: {', '.join(disallowed)}."
            )
    elif not args.project:
        raise StudioClientError("Provide <project|new> or --retry-pass2 <job_id>.")

    eff_shots = int(args.shots) if args.shots is not None else 3
    if not (1 <= eff_shots <= 16):
        raise StudioClientError("--shots must be an integer between 1 and 16.")
    eff_mode = args.mode if args.mode is not None else "fast"
    eff_tier = getattr(args, "planner_tier", None) or "fast_deepseek"
    eff_replace_mode = args.replace_mode if args.replace_mode is not None else "auto"
    reserved_idem_key: str | None = None
    reserved_ledger: Any = None

    def _cleanup_empty_shell(client: Any, shell_pid: str | None) -> None:
        if not shell_pid:
            return
        try:
            shell = client.get_project(shell_pid)
            if not shell.get("shots") and not shell.get("assets") and not shell.get("runs"):
                client.delete_project(shell_pid)
        except Exception:
            pass

    created_shell_pid: str | None = None
    with common.make_client(args) as client:
        if retry_job_id:
            started = client.retry_plan_pass2(retry_job_id)
            target_pid = ""
        else:
            target_pid = args.project
            replace_mode = eff_replace_mode
            if target_pid == "new":
                create_payload: dict[str, Any] = {
                    "title": args.title or "Untitled Short Film",
                    "raw_story": story_text or "",
                    "director_notes": args.director_notes or "",
                    "style_preset": args.style or "none",
                    "ratio": args.ratio or "9:16",
                }
                created = client.create_project(create_payload)
                target_pid = created["id"]
                created_shell_pid = target_pid
                replace_mode = "auto"

            payload: dict[str, Any] = {
                "shot_count": eff_shots,
                "plan_mode": eff_mode,
                "planner_tier": eff_tier,
                "replace_mode": replace_mode,
            }
            if args.target_total_sec is not None:
                payload["target_total_sec"] = int(args.target_total_sec)
            if story_text is not None:
                payload["raw_story"] = story_text
            if args.director_notes is not None:
                payload["director_notes"] = args.director_notes
            if args.style is not None:
                payload["style_preset"] = args.style
            if args.ratio is not None:
                payload["ratio"] = args.ratio
            if args.expected_version is not None:
                payload["expected_version"] = int(args.expected_version)

            try:
                if eff_tier == "fast_deepseek":
                    import uuid as _uuid

                    reserved_ledger = common.get_ledger(args)
                    reserved_ledger.record_project(target_pid, str(args.title or ""), "cloud_plan")
                    reserved_idem_key = f"plan_{_uuid.uuid4().hex[:12]}"
                    reserved_ledger.record_image_operation(
                        project_id=target_pid,
                        target_type="project",
                        target_id=target_pid,
                        operation="plan_fast_deepseek",
                        idempotency_key=reserved_idem_key,
                        requested_n=1,
                        pricing={
                            "estimated_cost_usd": 0.03,
                            "estimated_cost_min_usd": 0.03,
                            "estimate_status": "estimated",
                        },
                        state="queued",
                        budget_usd=getattr(args, "budget_usd", None),
                    )
                started = client.start_plan_job(target_pid, payload)
                if reserved_ledger and reserved_idem_key:
                    reserved_ledger.update_image_operation_status(
                        reserved_idem_key,
                        "running",
                        job_id=str(started.get("job_id") or "") or None,
                    )
            except Exception as exc:
                is_uncertain = isinstance(exc, StudioClientError) and bool(
                    getattr(exc, "uncertain_submit", False)
                )
                if reserved_ledger and reserved_idem_key:
                    reserved_ledger.update_image_operation_status(
                        reserved_idem_key,
                        "unknown_submit" if is_uncertain else "failed",
                        error_message=str(exc),
                    )
                if not is_uncertain:
                    _cleanup_empty_shell(client, created_shell_pid)
                raise

        job_id = str(started.get("job_id") or "")
        if not job_id:
            if not (reserved_ledger and reserved_idem_key):
                _cleanup_empty_shell(client, created_shell_pid)
            raise StudioClientError("Plan job response missing job_id.")

        if not args.wait:
            out: dict[str, Any] = {
                "job_id": job_id,
                "status": started.get("status") or "queued",
                "plan_mode": started.get("plan_mode") or eff_mode,
                "planner_tier": started.get("planner_tier") or eff_tier,
                "model": started.get("model"),
                "stage": started.get("stage"),
                "stage_label": started.get("stage_label") or "",
                "project_id": target_pid or None,
                "created_new_project": bool(created_shell_pid),
            }
            common._emit(
                out,
                as_json=args.json,
                text=(
                    f"Started plan job {job_id} (mode={out['plan_mode']}, status={out['status']}, "
                    f"stage={out['stage_label'] or out['stage']})."
                ),
            )
            return 0

        deadline = time.monotonic() + max(5.0, float(args.timeout_sec))
        poll_sec = max(0.0, float(args.poll_sec))
        job: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            cur = client.get_plan_job(job_id)
            st = cur.get("status")
            if st in ("succeeded", "failed"):
                job = cur
                break
            time.sleep(poll_sec)

        if job is None:
            # Never delete the shell project on timeout: the server job is still running and may incur cost.
            raise StudioClientError(
                f"Plan job {job_id} (project={target_pid}) is still running after {args.timeout_sec}s; "
                f"check GET /api/plan-jobs/{job_id}."
            )

        if job.get("status") == "failed":
            usage_summary = job.get("usage_summary")
            has_billed_usage = False
            if isinstance(usage_summary, dict):
                if int(usage_summary.get("total_tokens") or 0) > 0:
                    has_billed_usage = True
                elif any(usage_summary.get(k) is not None for k in ("pass1", "pass2", "repair")):
                    has_billed_usage = True
            if reserved_ledger and reserved_idem_key:
                reserved_ledger.update_image_operation_status(
                    reserved_idem_key,
                    "unknown_submit" if has_billed_usage else "failed",
                    job_id=job_id,
                    error_message=str(job.get("error_message") or "AI storyboard planning failed"),
                )
            if not has_billed_usage:
                _cleanup_empty_shell(client, created_shell_pid)
            fail_out = {
                "ok": False,
                "job_id": job_id,
                "status": "failed",
                "stage": job.get("stage"),
                "stage_label": job.get("stage_label") or "",
                "can_retry_pass2": bool(job.get("can_retry_pass2")),
                "error_message": job.get("error_message") or "AI storyboard planning failed",
                "usage_summary": usage_summary,
            }
            retry_hint = f" (run `studio plan --retry-pass2 {job_id}`)" if fail_out["can_retry_pass2"] else ""
            common._emit(
                fail_out,
                as_json=args.json,
                text=f"Plan job {job_id} failed: {fail_out['error_message']}{retry_hint}",
            )
            return 1

    proj = job.get("project") or {}
    pid_out = proj.get("id") or job.get("result_project_id") or target_pid
    if reserved_ledger and reserved_idem_key:
        reserved_ledger.update_image_operation_status(
            reserved_idem_key,
            "succeeded",
            job_id=job_id,
        )
    if pid_out:
        ledger = common.get_ledger(args)
        ledger.record_project(pid_out, str(proj.get("title") or ""), "cloud_plan")
    out_ok: dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "status": "succeeded",
        "project_id": pid_out,
        "title": proj.get("title"),
        "plan_mode": job.get("plan_mode") or eff_mode,
        "planner_tier": job.get("planner_tier") or eff_tier,
        "usage_summary": job.get("usage_summary"),
        "created_new_project": bool(created_shell_pid) or bool(job.get("created_new_project")),
        "shot_count": len(proj.get("shots") or []),
        "asset_count": len(proj.get("assets") or []),
        "elapsed_sec": job.get("elapsed_sec"),
        "model": job.get("model"),
    }
    common._emit(
        out_ok,
        as_json=args.json,
        text=(
            f"Plan job {job_id} succeeded -> project {out_ok['project_id']} ({out_ok['title']}), "
            f"shots={out_ok['shot_count']}, assets={out_ok['asset_count']}, created_new={out_ok['created_new_project']}, "
            f"elapsed={out_ok['elapsed_sec']}s"
        ),
    )
    return 0


def cmd_rewrite_intent(args: argparse.Namespace) -> int:
    story_override = common._read_optional_story(
        getattr(args, "story", None), getattr(args, "story_file", None)
    )
    notes_override = getattr(args, "director_notes", None)
    apply_changes = bool(getattr(args, "apply", False))
    expected_updated_at = getattr(args, "expected_updated_at", None)

    with common.make_client(args) as client:
        proj = client.get_project(args.project)
        raw_story = story_override if story_override is not None else str(proj.get("raw_story") or "")
        director_notes = (
            notes_override if notes_override is not None else str(proj.get("director_notes") or "")
        )
        rewrite_payload = {"raw_story": raw_story, "director_notes": director_notes}
        if args.output_language is not None:
            rewrite_payload["output_language"] = args.output_language
        res = client.rewrite_project_intent(args.project, rewrite_payload)
        digest = str(res.get("brief_source_digest") or compute_brief_source_digest(raw_story))
        director_brief = str(res.get("director_brief") or "")
        intent_hints = res.get("intent_hints")
        applied = False
        updated_project = None
        if apply_changes:
            patch_payload: dict[str, Any] = {
                "director_brief": director_brief,
                "brief_source_digest": digest,
            }
            if intent_hints is not None:
                patch_payload["intent_hints"] = intent_hints
            if expected_updated_at is not None:
                patch_payload["expected_updated_at"] = float(expected_updated_at)
            updated_project = client.update_project(args.project, patch_payload)
            applied = True

    out: dict[str, Any] = {
        "project_id": args.project,
        "applied": applied,
        "director_brief": director_brief,
        "brief_source_digest": digest,
        "intent_hints": intent_hints,
        "model": res.get("model"),
        "elapsed_sec": res.get("elapsed_sec"),
    }
    if updated_project is not None:
        out["updated_at"] = updated_project.get("updated_at")
    mode_tag = "APPLIED" if applied else "PREVIEW (pass --apply to write back)"
    lines = [
        f"Rewrite intent {args.project} [{mode_tag}] digest={digest} model={res.get('model')}",
        f"Brief: {director_brief}",
    ]
    if isinstance(intent_hints, dict):
        lines.append(
            f"Hints: genre={intent_hints.get('genre_zh')} style={intent_hints.get('recommended_style')} "
            f"ratio={intent_hints.get('recommended_ratio')} shots={intent_hints.get('suggested_shot_count')}"
        )
    common._emit(out, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_quota(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        q = client.get_tenant_quota()
    used_mb = float(q.get("used_bytes") or 0) / (1024 * 1024)
    max_mb = float(q.get("max_storage_bytes") or 0) / (1024 * 1024)
    pct = min(100.0, float(q.get("usage_ratio") or 0.0) * 100.0)
    inflight = q.get("inflight") or {}
    limits = q.get("limits") or {}
    text = (
        f"Storage: {used_mb:.1f} / {max_mb:.1f} MiB ({pct:.1f}%) | "
        f"Projects: {q.get('project_count', 0)}/{q.get('max_projects', 0)} | "
        f"Inflight: exports={inflight.get('exports', 0)}/{limits.get('max_inflight_exports', 0)} "
        f"images={inflight.get('image_jobs', 0)}/{limits.get('max_inflight_image_jobs', 0)} "
        f"videos={inflight.get('video_runs', 0)}/{limits.get('max_inflight_video_runs', 0)}"
    )
    common._emit(q, as_json=args.json, text=text)
    return 0


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    p_doc = sub.add_parser("doctor", parents=[parent], help="Check Studio connectivity, FFmpeg capabilities, and auth.")
    p_doc.add_argument("--require-auth", action="store_true", help="Exit 1 if STUDIO_API_KEY is missing or auth fails.")
    sub.add_parser(
        "quota",
        parents=[parent],
        help="$0 inspect tenant storage usage, backend project cap, and inflight concurrency.",
    )

    ap = sub.add_parser("audit-plan", parents=[parent], help="$0 Gate 0 static auditor for YAML/JSON blueprints or projects.")
    ap.add_argument("target")
    ap.add_argument(
        "--target-sec",
        type=float,
        default=0.0,
        help="Optional target total duration in seconds (0 disables duration mismatch warning).",
    )
    ap.add_argument("--tolerance", type=float, default=4.0)
    ap.add_argument("--tier", choices=("draft", "final", "2k"), default="draft")
    ap.add_argument("--ratio", default=None)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--export-critic-context", nargs="?", const="-", default=None, help="Export $0 storyboard + matched lexicon JSON for local Agent critique ('-' for stdout).")
    ap.add_argument("--critic", action="store_true", help="Invoke optional cloud 27B Storyboard Critic on a Studio project_id.")

    lx = sub.add_parser("lexicon", parents=[parent], help="$0 offline query of Producer Vernacular -> H3 Visual Grammar lexicon.")
    lx.add_argument("query", nargs="?", default="")
    lx.add_argument("--category", choices=("urban_subtext", "action_wuxia", "adult_explicit_tension"), default=None)
    lx.add_argument("--limit", type=int, default=8)

    pc = sub.add_parser(
        "prompt-cases",
        parents=[parent],
        help="$0 offline query of shared Web+CLI golden prompt breakdown cases (returns 1..5, default 2).",
    )
    pc.add_argument("query", nargs="?", default="")
    pc.add_argument("--genre", default=None, help="Filter by genre id (e.g. action_drama, modern_drama, hk_noir).")
    pc.add_argument("--mode", default=None, help="Filter by mode (r2v, i2v, image_gen, image_edit).")
    pc.add_argument("--task", default=None, help="Filter by task_type (video_r2v, video_fl2va, image_gen, image_edit).")
    pc.add_argument("--id", default=None, help="Fetch a single case by exact id.")
    pc.add_argument("--limit", type=int, default=2, help="Max cases to return (clamped 1..5, default: 2).")
    pc.add_argument("--list-templates", action="store_true", help="List bundled blueprint YAML templates.")

    fc = sub.add_parser("framing-catalog", parents=[parent], help="$0 list of 16 plain-Chinese SVG camera framing cards.")
    fc.add_argument("--category", default=None, help="Filter by Chinese category name (category_zh).")
    fc.add_argument("--online", action="store_true", help="Fetch from Studio GET /api/framing-catalog instead of bundled YAML.")

    ip = sub.add_parser("import-plan", parents=[parent], help="Validate YAML/JSON locally and send bounded JSON to Studio.")
    ip.add_argument("project", help="'new' or existing project_id")
    ip.add_argument("blueprint", help="Path to .yaml/.yml/.json blueprint")
    ip.add_argument("--title", default=None)
    ip.add_argument(
        "--style",
        default=None,
        help="Style preset ID (default: none — zero appended style phrase; e.g. modern_cn_urban, hk_cinema_noir).",
    )
    ip.add_argument("--ratio", default=None)
    ip.add_argument("--raw-story", default=None)
    ip.add_argument("--director-notes", default=None)
    ip.add_argument("--replace-mode", choices=("auto", "new_project"), default="auto")
    ip.add_argument("--expected-version", type=int, default=None)
    ip.add_argument(
        "--target-sec",
        type=float,
        default=0.0,
        help="Optional target total duration in seconds (0 disables duration mismatch warning).",
    )
    ip.add_argument("--tolerance", type=float, default=4.0)
    ip.add_argument("--skip-audit", action="store_true", help="Skip creative warnings only (never skips schema checks).")

    st = sub.add_parser("status", parents=[parent], help="Inspect project shots, active runs, local ledger, and optional resume.")
    st.add_argument("project")
    st.add_argument("--budget", action="store_true")
    st.add_argument("--resume", action="store_true", help="Resume polling or retry downloads for runs with a known upstream task ID.")
    st.add_argument("--unlock-shot", default=None, help="Explicitly unlock stuck uncertain/unknown_submit local intents for a shot.")

    pl = sub.add_parser("plan", parents=[parent], help="Cloud async storyboard planning via DS Flash (or --retry-pass2 checkpoint resume).")
    pl.add_argument("project", nargs="?", default=None, help="'new' or existing project_id (omit with --retry-pass2).")
    pl.add_argument("--retry-pass2", default=None, help="Resume a failed director-mode plan job from its Pass 1 checkpoint.")
    pl.add_argument("--story", default=None, help="Raw story text.")
    pl.add_argument("--story-file", default=None, help="UTF-8 file containing raw story text.")
    pl.add_argument("--director-notes", default=None, help="Optional director notes.")
    pl.add_argument("--shots", type=int, default=None, help="Target shot count (1..16, default: 3).")
    pl.add_argument("--mode", choices=("fast", "director"), default=None, help="Planning mode (default: fast).")
    pl.add_argument("--planner-tier", choices=("free_27b", "fast_deepseek"), default=None, help="Planner model tier (default: fast_deepseek).")
    pl.add_argument("--budget-usd", type=float, default=None, help="Optional local cumulative project budget cap in USD (enforced for fast_deepseek).")
    pl.add_argument("--target-total-sec", type=int, default=None, help="Optional total runtime budget (10..240s).")
    pl.add_argument(
        "--style",
        default=None,
        help="Style preset ID (default: none — zero appended style phrase; e.g. modern_cn_urban, hk_cinema_noir).",
    )
    pl.add_argument("--ratio", default=None, help="Aspect ratio (e.g. 9:16, 16:9).")
    pl.add_argument("--title", default=None, help="Initial title when project='new'.")
    pl.add_argument("--replace-mode", choices=("auto", "new_project", "overwrite"), default=None)
    pl.add_argument("--expected-version", type=int, default=None)
    pl.add_argument("--wait", action="store_true", help="Poll until the plan job finishes.")
    pl.add_argument("--poll-sec", type=float, default=2.5)
    pl.add_argument("--timeout-sec", type=float, default=720.0)

    ri = sub.add_parser(
        "rewrite-intent",
        parents=[parent],
        help="$0 stateless 27B intent recognition & visualizable brief rewrite (pass --apply to save).",
    )
    ri.add_argument("project")
    ri.add_argument("--story", default=None, help="Optional raw story override.")
    ri.add_argument("--story-file", default=None, help="Optional UTF-8 file containing raw story override.")
    ri.add_argument("--director-notes", default=None, help="Optional director notes override.")
    ri.add_argument("--output-language", choices=("zh", "en"), help="Language of the rewritten brief (server default: zh).")
    ri.add_argument("--apply", action="store_true", help="Persist director_brief, brief_source_digest, and intent_hints via PATCH /api/projects/{id}.")
    ri.add_argument("--expected-updated-at", type=float, default=None, help="Optional CAS guard when --apply is set.")

    bl = sub.add_parser(
        "billing",
        parents=[parent],
        help="Reconcile gateway consumption and refunds via GET /api/log/token (500,000 quota = $1).",
        description="Reconcile gateway consumption and refunds via Authorization: Bearer GET /api/log/token (500,000 quota = $1).",
        epilog="Older gateway rows may label both frame and reference video requests image_to_video. "
        "Use 'studio status' to distinguish shot modes.",
    )
    bl.add_argument(
        "--gateway-url",
        default=os.environ.get("H3_GATEWAY_URL", "https://h3.ai4all.me"),
        help="H3 gateway base URL (default: $H3_GATEWAY_URL or https://h3.ai4all.me).",
    )
    bl.add_argument("--since", default=None, help="Filter rows strictly after Unix epoch seconds or ISO-8601 timestamp.")
    bl.add_argument("--limit", type=int, default=100, help="Max detail rows returned (1..1000, default: 100).")
    bl.add_argument("--all-types", action="store_true", help="Show all log types; totals always use consumption (2) and refunds (6).")
    bl.add_argument("--raw", action="store_true", help="Include full redacted raw row objects.")
