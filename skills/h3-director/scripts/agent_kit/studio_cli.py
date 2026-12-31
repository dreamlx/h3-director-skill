#!/usr/bin/env python3
"""Director CLI for ai4all-studio (Issue #15).

Reads STUDIO_API_KEY from environment only (never accepts plaintext --api-key on CLI).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Support running directly as `python3 agent_kit/studio_cli.py` or `python3 -m agent_kit.studio_cli`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_kit.audio_mix import MixError
from agent_kit.blueprint import BlueprintError
from agent_kit.cli import common, director_seams, export_audio, media_qa, plan, resources, shots
from agent_kit.cli.common import (  # noqa: F401
    ALLOWED_SHOT_PATCH_FIELDS,
    INFLIGHT_RUN_STATES,
    TERMINAL_RUN_STATES,
    _downstream_continuity_warnings,
    _emit,
    _ensure_cached_video,
    _find_shot,
    _get_ledger,
    _make_client,
    _pick_run_for_shot,
    _project_work_dir,
    _reconcile_ledger,
)
from agent_kit.cli.director_seams import (  # noqa: F401
    cmd_decision,
    cmd_director_state,
    cmd_proposals,
)
from agent_kit.cli.export_audio import (  # noqa: F401
    _resolve_lock_voice_targets,
    cmd_bgm_list,
    cmd_export,
    cmd_lock_voice,
    cmd_mix_audio,
)
from agent_kit.cli.media_qa import (  # noqa: F401
    cmd_inspect_reel,
    cmd_inspect_shot,
    cmd_qa_shot,
    cmd_trim,
)
from agent_kit.cli.plan import (  # noqa: F401
    cmd_audit_plan,
    cmd_billing,
    cmd_doctor,
    cmd_framing_catalog,
    cmd_import_plan,
    cmd_lexicon,
    cmd_plan,
    cmd_prompt_cases,
    cmd_quota,
    cmd_rewrite_intent,
    cmd_status,
)
from agent_kit.cli.resources import (  # noqa: F401
    cmd_asset,
    cmd_continuity,
    cmd_create_sequel,
    cmd_preset,
    cmd_project,
)
from agent_kit.cli.shots import (  # noqa: F401
    cmd_assets_gen,
    cmd_compile_preview,
    cmd_compose_keyframe,
    cmd_continue_frame,
    cmd_extract_frame,
    cmd_image_job,
    cmd_patch_shot,
    cmd_revise_shot,
    cmd_select_run,
    cmd_set_included,
    cmd_shot,
    cmd_shot_gen,
    cmd_upload_video,
)
from agent_kit.client import StudioClient, StudioClientError, redact_secret  # noqa: F401
from agent_kit.ledger import LedgerError, StudioLedger  # noqa: F401


def build_parser() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--base-url", default=argparse.SUPPRESS)
    parent.add_argument("--work-dir", default=argparse.SUPPRESS)
    parent.add_argument("--allow-insecure-http", action="store_true", default=argparse.SUPPRESS)
    parent.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(prog="studio", description="ai4all-studio Director CLI")
    p.add_argument("--base-url", default=os.environ.get("STUDIO_BASE_URL", "http://127.0.0.1:8090"))
    p.add_argument("--work-dir", default=os.environ.get("STUDIO_WORK_DIR", ".studio-work"))
    p.add_argument("--allow-insecure-http", action="store_true")
    p.add_argument("--json", action="store_true", default=False)

    sub = p.add_subparsers(dest="command", required=True)
    plan.register_subcommands(sub, parent)
    resources.register_subcommands(sub, parent)
    export_audio.register_subcommands(sub, parent)
    shots.register_subcommands(sub, parent)
    media_qa.register_subcommands(sub, parent)
    director_seams.register_subcommands(sub, parent)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "doctor": cmd_doctor,
        "quota": cmd_quota,
        "billing": cmd_billing,
        "audit-plan": cmd_audit_plan,
        "lexicon": cmd_lexicon,
        "prompt-cases": cmd_prompt_cases,
        "framing-catalog": cmd_framing_catalog,
        "mix-audio": cmd_mix_audio,
        "patch-shot": cmd_patch_shot,
        "compile-preview": cmd_compile_preview,
        "revise-shot": cmd_revise_shot,
        "import-plan": cmd_import_plan,
        "plan": cmd_plan,
        "rewrite-intent": cmd_rewrite_intent,
        "project": cmd_project,
        "shot": cmd_shot,
        "continuity": cmd_continuity,
        "create-sequel": cmd_create_sequel,
        "asset": cmd_asset,
        "preset": cmd_preset,
        "status": cmd_status,
        "assets-gen": cmd_assets_gen,
        "compose-keyframe": cmd_compose_keyframe,
        "image-job": cmd_image_job,
        "shot-gen": cmd_shot_gen,
        "select-run": cmd_select_run,
        "inspect-shot": cmd_inspect_shot,
        "qa-shot": cmd_qa_shot,
        "inspect-reel": cmd_inspect_reel,
        "trim": cmd_trim,
        "continue-frame": cmd_continue_frame,
        "extract-frame": cmd_extract_frame,
        "lock-voice": cmd_lock_voice,
        "upload-video": cmd_upload_video,
        "set-included": lambda a: cmd_set_included(a, a.value == "true"),
        "skip": lambda a: cmd_set_included(a, False),
        "include": lambda a: cmd_set_included(a, True),
        "bgm-list": cmd_bgm_list,
        "export": cmd_export,
        "director-state": cmd_director_state,
        "decision": cmd_decision,
        "proposals": cmd_proposals,
    }
    try:
        handler = handlers.get(args.command)
        if handler is None:
            parser.error(f"Unknown command: {args.command}")
        return handler(args)
    except (BlueprintError, LedgerError, MixError, StudioClientError, RuntimeError) as exc:
        api_key = os.environ.get("STUDIO_API_KEY", "").strip() or None
        msg = redact_secret(str(exc), api_key)
        if args.json:
            err_payload: dict[str, object] = {"ok": False, "error": msg}
            if isinstance(exc, StudioClientError):
                if exc.code:
                    err_payload["code"] = exc.code
                if exc.context:
                    err_payload["context"] = exc.context
            print(json.dumps(err_payload, ensure_ascii=False))
            print(f"ERROR: {msg}", file=sys.stderr)
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
