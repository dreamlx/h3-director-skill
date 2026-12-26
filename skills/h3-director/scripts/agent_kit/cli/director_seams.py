"""CLI primitives for Phase 1B Director Co-Pilot platform seams (zero LLM calls)."""
from __future__ import annotations

import argparse
import uuid
from typing import Any

from agent_kit.cli import common
from agent_kit.client import StudioClientError


def cmd_director_state(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        data = client.get_director_state(args.project)
    lines = [
        f"Project {data.get('project_id')} director rev={data.get('rev')}",
        f"  viewing={len(data.get('viewing') or {})} selected={len(data.get('selected') or {})} "
        f"active_decisions={len(data.get('active_decisions') or [])} proposals={len(data.get('proposals') or [])}",
    ]
    common._emit(data, as_json=args.json, text="\n".join(lines))
    return 0


def cmd_decision(args: argparse.Namespace) -> int:
    note_val = getattr(args, "note", None)
    revoke_flag = bool(getattr(args, "revoke", False))
    if (note_val is not None) == revoke_flag:
        raise StudioClientError("Provide exactly one of --note <text> or --revoke.")

    with common.make_client(args) as client:
        shot_id: str | None = None
        if getattr(args, "shot", None) is not None:
            proj = client.get_project(args.project)
            shot = common._find_shot(proj, str(args.shot))
            shot_id = str(shot["id"])

        expected_rev = getattr(args, "expected_rev", None)
        if expected_rev is None:
            state = client.get_director_state(args.project)
            expected_rev = int(state.get("rev") or 0)

        event_id = (getattr(args, "event_id", None) or "").strip() or f"cli-dec-{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "event_id": event_id,
            "expected_rev": int(expected_rev),
            "op": "revoke_decision" if revoke_flag else "save_decision",
            "scope_type": args.scope,
            "decision_key": args.key,
        }
        if shot_id is not None:
            payload["shot_id"] = shot_id
        if not revoke_flag:
            payload["note"] = note_val
        res = client.apply_director_event(args.project, payload)

    text = (
        f"Decision {args.scope}/{args.key} {'revoked' if revoke_flag else 'saved'} "
        f"(event_id={res.get('event_id')}, rev={res.get('rev')}, replayed={bool(res.get('replayed'))})."
    )
    common._emit(res, as_json=args.json, text=text)
    return 0


def cmd_proposals(args: argparse.Namespace) -> int:
    with common.make_client(args) as client:
        shot_id: str | None = None
        if getattr(args, "shot", None) is not None:
            proj = client.get_project(args.project)
            shot = common._find_shot(proj, str(args.shot))
            shot_id = str(shot["id"])
        data = client.list_director_proposals(args.project, shot_id=shot_id)
    items = data.get("proposals") or []
    lines = [f"Proposals ({len(items)}):"]
    for p in items:
        inv_part = f" reason={p.get('invalid_reason')}" if p.get("invalid_reason") else ""
        lines.append(
            f"  - {p.get('id')} action={p.get('action')} status={p.get('status')} "
            f"submitted={p.get('submitted')} shot={p.get('shot_id') or '-'}{inv_part}"
        )
    common._emit(data, as_json=args.json, text="\n".join(lines))
    return 0


def register_subcommands(sub: Any, parent: argparse.ArgumentParser) -> None:
    ds = sub.add_parser(
        "director-state",
        parents=[parent],
        help="$0 read director event ledger state (rev, viewing, selected, active decisions, proposals).",
    )
    ds.add_argument("project")

    dec = sub.add_parser(
        "decision",
        parents=[parent],
        help="$0 save or revoke a scoped director decision (zero LLM calls).",
    )
    dec.add_argument("project")
    dec.add_argument(
        "--scope",
        required=True,
        choices=(
            "scene_identity",
            "project_fact",
            "required_onscreen_text",
            "shot_revision_note",
            "style_override",
        ),
    )
    dec.add_argument("--key", required=True)
    dec.add_argument("--note", default=None)
    dec.add_argument("--revoke", action="store_true")
    dec.add_argument("--shot", default=None, help="Shot index or ID (required for shot_revision_note / style_override).")
    dec.add_argument("--event-id", default=None, help="Optional idempotency event_id.")
    dec.add_argument("--expected-rev", type=int, default=None, help="Optional CAS expected_rev.")

    pr = sub.add_parser(
        "proposals",
        parents=[parent],
        help="$0 list director proposals (submitted=false drafts/invalids and transitions).",
    )
    pr.add_argument("project")
    pr.add_argument("--shot", default=None, help="Optional shot index or ID filter.")
