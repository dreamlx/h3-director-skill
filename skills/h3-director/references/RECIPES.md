# High-Frequency CLI Recipes (`v0.9.5`)

Copy-ready primitive sequences for AI Agents (Codex / Claude Code / Hermes / Antigravity). The CLI stays strictly Unix-composable: state mutations (`patch-shot`, `asset select-run`) are separate from paid executions (`shot-gen`, `assets-gen`, `asset edit`). Chain them explicitly so every intermediate error (`409`, `429`, `unknown_submit`) stops cleanly without blind retries.

> In non-interactive agent subshells, replace `studio` with `.venv/bin/python <path-to-cli>`. Record `T0` via `studio billing --json` before paid steps and reconcile with `studio billing --since $T0 --json`.

---

## Recipe 1 · Single Image → Video (`i2v` / `I2VA`, Fixed Camera or Exact First Frame)

Use `i2v` when the opening frame must lock to the source image (fixed-camera acting, exact tail continuation, or static poster shot). It submits `ratio=adaptive` and follows the first frame's display aspect ratio for that shot.

```bash
studio asset upload-image PROJECT <image.png> --kind user_ref --name <name> --json
studio patch-shot PROJECT --shot SHOT --mode i2v --first-frame ASSET --audio-asset "" --video-asset-ids ""
studio compile-preview PROJECT --shot SHOT --mode i2v --raw-prompt --prompt-file <prompt.txt> --json
studio shot-gen PROJECT --shot SHOT --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <prompt.txt> --budget-usd 1.0 --wait
```

- Always clear `--audio-asset ""` and `--video-asset-ids ""` when switching a shot from `r2v` to `i2v` (avoids `409 mode_binding_conflict`).
- Run `shot-gen --dry-run` to check cost, `expected_output_ratio`, `effective_ratio`, and `final_prompt_sha256`. With `i2v`, the expected ratio is null until preflight can read the first frame's display dimensions.
- Cloud reel export sets the canvas width and height from the corresponding maxima of the selected clips, rounding each up to an even pixel count. It scales clips with their aspect ratio preserved and pads as needed. Exporting a single square clip produces a square reel even in a vertical project.

---

## Recipe 2 · Single Image → Video (`1-ref r2v` / `Ref2VA`, Moving Camera)

Use 1-ref `r2v` for push-in, pull-back, dolly, orbit, or over-the-shoulder reveals (avoids `i2v` ghosting/tearing during camera motion). `r2v` outputs at the **project ratio** (e.g., `9:16`).

```bash
studio patch-shot PROJECT --shot SHOT --mode r2v --assets ASSET --first-frame "" --last-frame ""
studio compile-preview PROJECT --shot SHOT --mode r2v --raw-prompt --prompt-file <prompt.txt> --json
studio shot-gen PROJECT --shot SHOT --mode r2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <prompt.txt> --budget-usd 1.0 --wait
```

- `r2v` supports `1..9` ready reference images. Never duplicate the same image twice just to hit 2 refs.

---

## Recipe 3 · Multi-Candidate Iteration, Targeted Edit & `$0` Promote-Run

Existing primary images are never overwritten automatically (`existing_primary_preserved`). Multiple candidate-producing `generate`/`edit` jobs may run concurrently on the same asset up to the tenant concurrency limit (default `7`).

```bash
studio assets-gen PROJECT --asset-id ASSET --n 2 --purpose full_body --budget-usd 1.0 --wait
studio asset inspect PROJECT ASSET --all-runs --thumb --json
studio asset edit PROJECT ASSET --source-image-run-id RUN_ID --prompt <instruction> --n 2 --budget-usd 1.0 --wait
studio asset select-run PROJECT ASSET --run RUN_ID --source agent_selected
studio asset promote-run PROJECT ASSET --run RUN_ID --kind user_ref --json
studio patch-shot PROJECT --shot SHOT --mode i2v --first-frame <promoted_asset_id>
```

- `--source-image-run-id RUN_ID` edits directly from any succeeded candidate of the **same** asset without switching the active primary first (incompatible with `--no-self`).
- `studio asset promote-run` copies any succeeded candidate into a new independent `user_ref` or `character` asset at `$0` (no download/re-upload round-trip, leaves the source primary untouched, and never copies operational `role_note` text into prompts).

---

## Recipe 4 · Multi-Shot Tail-Frame Continuation

Choose based on camera motion of the next shot:

```bash
# Option A: Moving camera next shot -> bind previous tail as clean r2v ref (does not switch mode)
studio continue-frame PROJECT --shot SHOT --as-ref --replace-refs --source-run RUN_ID --json

# Option B: Locked / exact-seam next shot -> bind previous tail as i2v first_frame
studio continue-frame PROJECT --shot SHOT --source-run RUN_ID --json
```

- Omit `--source-run RUN_ID` to use the preceding included shot's active selected run.
- Re-run `continue-frame` whenever you change the preceding shot's `select-run`, `trim`, or `included` state.

---

## Recipe 5 · Same-Image A/B Comparison & Billing Reconciliation

Compare two prompts or modes on the same project with an explicit `T0` baseline:

```bash
studio billing --json
studio shot add PROJECT --after 1 --title <arm_b_title> --duration 5 --json
studio patch-shot PROJECT --shot SHOT --mode i2v --first-frame ASSET
studio shot-gen PROJECT --shot SHOT --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <arm_a.txt> --budget-usd 2.0 --dry-run --json
studio shot-gen PROJECT --shot SHOT --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <arm_a.txt> --budget-usd 2.0
studio shot-gen PROJECT --shot SHOT --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <arm_b.txt> --budget-usd 2.0
studio inspect-shot PROJECT --shot SHOT --dense 0.5 --out <output_dir>
studio billing --since $T0 --json
```

- Drop `--wait` to launch independent shots or `10–15s` clips concurrently without proxy timeouts; `shot-gen` returns `run_id` immediately and records the local ledger, then poll with `studio status PROJECT --json` (`active_run_video_url` / `active_run_local_path`) instead of resubmitting.
- Global flags (`--base-url`, `--work-dir`, `--allow-insecure-http`, `--json`) work both before and after subcommands; set `STUDIO_WORK_DIR` to pin an absolute cache/ledger directory across cwds.
- Selection rule: the first succeeded run on an empty shot auto-selects as `active_run_id`; subsequent runs never overwrite an existing `active_run_id`.
- Never share `studio billing --raw` output externally (contains account metadata).

---

## Recipe 6 · Multi-Angle Casting, Mid-Flow Reference Updates & Experimental Shot Isolation

Keep the WebUI lightweight and manage multi-angle casting or mid-flow reference swaps with CLI primitives:

```bash
studio asset upload-image PROJECT <clean_front_photo.png> --kind user_ref --name front_ref --json
studio asset edit PROJECT ASSET --refs <front_ref_asset_id> --prompt <side_view_instruction> --n 2 --budget-usd 1.5 --wait
studio asset promote-run PROJECT ASSET --run RUN_ID --kind user_ref --name side_anchor --json
studio shot add PROJECT --title <experiment> --duration 5 --mode r2v --excluded --json
studio status PROJECT --json
studio inspect-shot PROJECT --shot SHOT --dense 0.5 --out <output_dir>
```

- Review cropped front/side references separately before building multi-shot storyboards (storyboard sheets catch identity drift before video spend). Note: if you lack a real side photo, any generated side anchor is an inferred view rather than ground-truth geometry.
- Pass `--excluded` on `studio shot add` for A/B or scratch shots so they stay out of default reel exports (`included=false`).
- `studio status PROJECT --json` lists `inflight_runs` and pending or recoverable `image_jobs`. Use `studio image-job resume JOB_ID` for an image job marked `can_resume`.
- For a recoverable video, use `studio status PROJECT --resume --json` and read each entry in `recovery_actions`. A blocked run can appear alongside other successful recoveries. Both recovery calls use the existing task.
- Review the selected take with `studio inspect-shot`. To review an unselected candidate, pass `--run RUN_ID`. For seam review, recover or explicitly select a succeeded take before running `inspect-reel`. Bad cached clips are replaced with a fresh download of the same run.
- `studio inspect-shot --dense` automatically adjusts `effective_interval_sec` when a clip exceeds 24 panels so the final frame (`cut_tail`) is always included.
- Do **not** assume FL2VA short prompts beat full-control prompts, or that `3×5s` beats `1×15s` on wardrobe retention, until benchmark evidence confirms it.

---

## Recipe 7 · Local FL2VA Repair via Arbitrary Timestamp `extract-frame`

When a long clip drifts in wardrobe or camera motion mid-shot, pull clean start/end anchor frames at `$0` and regenerate just the drifting segment with FL2VA (`first_frame` + `last_frame`):

```bash
studio extract-frame PROJECT --run RUN_ID --at 6.5 --name f_start --json
studio extract-frame PROJECT --run RUN_ID --at 11.5 --name f_end --json
studio shot add PROJECT --title "FL2VA repair" --duration 5 --mode i2v --excluded --json
studio patch-shot PROJECT --shot <repair_shot> --mode i2v --first-frame <f_start_id> --last-frame <f_end_id> --audio-asset "" --video-asset-ids ""
studio shot-gen PROJECT --shot <repair_shot> --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <short_fl2va.txt> --budget-usd 1.0 --wait
```

- Use a succeeded run from `PROJECT`. Each `extract-frame` response reports the saved frame's presentation time. `role_note` defaults to empty.
- Projects allow up to `32` total shot slots (`included=true` capped at `16`), so `--excluded` repair/A-B shots do not block your main reel.
