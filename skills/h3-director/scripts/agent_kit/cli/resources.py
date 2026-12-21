"""Noun-grouped resource CLI commands: project, asset, and preset."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from agent_kit.client import StudioClientError

from . import common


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
            if args.style is not None:
                payload["style_preset"] = args.style
            if args.ratio is not None:
                payload["ratio"] = args.ratio
            created = client.create_project(payload)
            common._emit(
                created,
                as_json=args.json,
                text=f"Created project {created.get('id')} ({created.get('title')}).",
            )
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
            if args.style is not None:
                payload["style_preset"] = args.style
            if args.ratio is not None:
                payload["ratio"] = args.ratio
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
    pj_c.add_argument("--style", default=None)
    pj_c.add_argument("--ratio", default=None)

    pj_u = pj_sub.add_parser("update", parents=[parent], help="Update project metadata/story.")
    pj_u.add_argument("project")
    pj_u.add_argument("--title", default=None)
    pj_u.add_argument("--story", default=None)
    pj_u.add_argument("--story-file", default=None)
    pj_u.add_argument("--director-notes", default=None)
    pj_u.add_argument("--style", default=None)
    pj_u.add_argument("--ratio", default=None)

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
        choices=("character", "environment", "user_ref", "voice_ref", "bgm_audio", "ref_video"),
        default=None,
    )

    ast_up = ast_sub.add_parser("upload-image", parents=[parent], help="Upload an image asset into a project.")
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
