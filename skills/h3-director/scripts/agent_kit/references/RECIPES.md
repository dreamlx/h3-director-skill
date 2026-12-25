# High-Frequency CLI Recipes (`v0.9.5`)

Copy-ready primitive sequences for AI Agents (Codex / Claude Code / Hermes / Antigravity). The CLI stays strictly Unix-composable: state mutations (`patch-shot`, `asset select-run`) are separate from paid executions (`shot-gen`, `assets-gen`, `asset edit`). Chain them explicitly so every intermediate error (`409`, `429`, `unknown_submit`) stops cleanly without blind retries.

> In non-interactive agent subshells, replace `studio` with `.venv/bin/python <path-to-cli>`. Record `T0` via `studio billing --json` before paid steps and reconcile with `studio billing --since $T0 --json`.

---

## Recipe 1 · Single Image → Video (`i2v` / `I2VA`, Fixed Camera or Exact First Frame)

Use `i2v` when the opening frame MUST lock to the source image (fixed-camera acting, exact tail continuation, or static poster shot). Note: `i2v` submits `ratio=adaptive`, so output aspect follows the first frame's natural ratio rather than the project ratio.

```bash
studio asset upload-image PROJECT <image.png> --kind user_ref --name <name> --json
studio patch-shot PROJECT --shot SHOT --mode i2v --first-frame ASSET --audio-asset "" --video-asset-ids ""
studio compile-preview PROJECT --shot SHOT --mode i2v --raw-prompt --prompt-file <prompt.txt> --json
studio shot-gen PROJECT --shot SHOT --mode i2v --tier turbo8 --duration 5 --raw-prompt --prompt-file <prompt.txt> --budget-usd 1.0 --wait
```

- Always clear `--audio-asset ""` and `--video-asset-ids ""` when switching a shot from `r2v` to `i2v` (avoids `409 mode_binding_conflict`).
- Keep `shot-gen --dry-run` first when exploring new prompts or checking cost + `final_prompt_sha256`.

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

## Recipe 3 · Multi-Candidate Iteration & Targeted Candidate Edit (`v0.9.5`)

Existing primary images are never overwritten automatically (`existing_primary_preserved`). Multiple candidate-producing `generate`/`edit` jobs may run concurrently on the same asset up to the tenant concurrency limit (default `7`).

```bash
studio assets-gen PROJECT --asset-id ASSET --n 2 --purpose full_body --budget-usd 1.0 --wait
studio asset inspect PROJECT ASSET --all-runs --thumb --json
studio asset edit PROJECT ASSET --source-image-run-id RUN_ID --prompt <instruction> --n 2 --budget-usd 1.0 --wait
studio asset select-run PROJECT ASSET --run RUN_ID --source agent_selected
```

- `--source-image-run-id RUN_ID` edits directly from any succeeded candidate of the **same** asset without switching the active primary first (incompatible with `--no-self`).
- To preserve the old primary while binding a **different** candidate as a shot's `first_frame`, download it via `asset inspect`, upload it as a new `user_ref` via `asset upload-image`, and bind via `patch-shot --first-frame`.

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

- Drop `--wait` to launch independent shots concurrently; poll each run with `studio status PROJECT --json` instead of resubmitting.
- Never share `studio billing --raw` output externally (contains account metadata).
