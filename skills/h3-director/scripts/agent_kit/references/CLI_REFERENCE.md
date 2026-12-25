# ai4all-studio CLI Complete Reference

> Global options (accepted **before or after** any subcommand): `--base-url URL` (default `$STUDIO_BASE_URL`; standalone `h3_director.py` defaults to `https://studio.ai4all.me`, monorepo `studio_cli.py` defaults to `http://127.0.0.1:8090`), `--work-dir DIR` (default `$STUDIO_WORK_DIR` or `.studio-work`, resolved to an absolute path), `--allow-insecure-http`, `--json`.
> Auth: environment variable `STUDIO_API_KEY` only (never pass plaintext keys as flags).

---

## 1. Diagnostics, Billing & Offline Catalogs

- `studio doctor [--require-auth] [--json]` — Check server reachability, auth (`GET /api/style-presets` strict 401 probe), and local FFmpeg/ffprobe filter capabilities (`subtitles`, `drawtext`, `hstack`, CJK font). Exits `1` when key is set and auth fails, or when `--require-auth` is passed without `STUDIO_API_KEY`.
- `studio quota [--json]` — `$0` inspect tenant deduplicated storage usage, backend project cap (`30`), and inflight concurrency limits (`exports`/`image_jobs`/`video_runs`).
- `studio billing [--gateway-url URL] [--since EPOCH|ISO8601] [--limit N] [--all-types] [--raw] [--json]` — Query real gateway consumption via `Authorization: Bearer $STUDIO_API_KEY` `GET /api/log/token` (`500,000 quota = $1`, defaults to `type=2` only; redacts secrets and omits `ip`/`username` unless `--raw`). Note: the upstream gateway labels both `i2v` and `r2v` requests (`input_images >= 1`) as `image_to_video`; use `studio status` / `runs[].mode` to distinguish modes.
- `studio lexicon QUERY [--category NAME] [--json]` — `$0` offline visual-grammar lookup.
- `studio framing-catalog [--category NAME] [--online] [--json]` — `$0` 16-card no-text SVG camera framing catalog (offline YAML by default; `--online` queries server API).

## 2. Blueprints, Planning & Status

- `studio audit-plan TARGET [--offline] [--target-sec SEC] [--tolerance SEC] [--export-critic-context FILE] [--critic] [--json]` — `$0` schema/pacing audit; flags typos like `dialogue`/`speaker` -> `dialogue_text`/`dialogue_speaker`; `--export-critic-context` hands off context to local Agent; `--critic` invokes optional cloud 27B.
- `studio import-plan PROJECT FILE [--style ID] [--ratio RATIO] [--raw-story TEXT] [--director-notes TEXT] [--replace-mode auto|new_project] [--expected-version N] [--target-sec SEC] [--tolerance SEC] [--skip-audit] [--json]` — Validate & import YAML/JSON blueprint (`PROJECT` = `new` or existing ID; `--style` defaults to `none` when creating a new project — zero appended style phrase; warns when `replace_mode=auto` creates a new project instead of touching an existing non-empty project).
- `studio plan [PROJECT] [--retry-pass2 JOB_ID] [--planner-tier free_27b|fast_deepseek] [--budget-usd USD] [--story TEXT | --story-file FILE] [--director-notes TEXT] [--shots N] [--mode fast|director] [--target-total-sec SEC] [--style ID] [--ratio RATIO] [--title TITLE] [--replace-mode auto|new_project|overwrite] [--expected-version N] [--wait] [--poll-sec S] [--timeout-sec S] [--json]` — Optional cloud async storyboard draft (`free_27b` default `$0`; `--style` defaults to `none` when `PROJECT=new`; `fast_deepseek` paid tier with frozen config, no auto-retry, ledger reservation with `unknown_submit` guard, and `usage_summary`; `plan new` cleans up empty shell on definite failure/budget rejection, never on timeout/uncertain submit).
- `studio continuity (show|set) PROJECT [--constraints TEXT] [--handoff TEXT] [--tags A,B] [--confirm] [--expected-updated-at TS] [--json]` — Read or update slim `#34` continuity notes (`confirmed` resets unless `--confirm` is passed; unconfirmed notes never enter critic/revise).
- `studio create-sequel PROJECT [--title T] [--raw-story S] [--no-copy-assets] [--source-export-id ID] [--idempotency-key K] [--json]` — Single-transaction idempotent sequel sharing live `character`/`environment`/`user_ref` files (zero storage doubling; cross-parent/param key reuse returns `409`).
- `studio rewrite-intent PROJECT [--story TEXT | --story-file FILE] [--director-notes TEXT] [--apply] [--expected-updated-at TS] [--json]` — `$0` stateless 27B intent rewrite (`--apply` persists `director_brief` + `brief_source_digest`).
- `studio status PROJECT [--budget] [--resume] [--unlock-shot SHOT] [--json]` — Show shots, active runs, reconciled ledger (`operations` + `image_operations`), and escalate `unknown_submit`. Each shot includes `active_run_video_url`, `active_run_local_path` (when cached locally), `latest_succeeded_run_id`, `latest_succeeded_run_res`, `has_newer_unselected_run`, `newer_unselected_run_id`, and `newer_unselected_run_res` (text output prints the exact `studio select-run` command whenever a newer succeeded run such as a 768P upgrade is not yet active); note `video_asset_ids` lists uploaded `v2v` **input** references, not generated output videos. The local budget line (`scope: local_cli_estimated_usd_only`) excludes WebUI/other-device spend — use `studio billing` for true account total.

## 3. Resource CRUD (`project`, `asset`, `preset`)

- `studio project list [--json]`
- `studio project create [--title T] [--story S | --story-file F] [--director-notes N] [--style ID] [--ratio R] [--json]` — `--style` defaults to `none` (zero appended style phrase; pass e.g. `modern_cn_urban` or `hk_cinema_noir` explicitly to style).
- `studio project rewrite-context PROJECT [--json]` — `$0` bundled raw story, presets, and allowed ratios for local Agent rewriting.
- `studio project update PROJECT [--title T] [--story S | --story-file F] [--director-notes N] [--director-brief TEXT|@FILE] [--brief-source-digest HEX] [--plan-source raw|brief] [--style ID] [--ratio R] [--expected-updated-at TS] [--json]`
- `studio project duplicate PROJECT [--json]`
- `studio project delete PROJECT --yes [--json]`

- `studio asset list PROJECT [--kind KIND] [--json]`
- `studio asset upload-image PROJECT IMAGE_PATH [--kind user_ref|character|environment] [--name N] [--role-note R] [--json]` — Upload an image asset into a project (if slow/interrupted, check `studio asset list` before retrying to avoid duplicate assets).
- `studio asset replace-image PROJECT ASSET IMAGE_PATH [--json]`
- `studio asset patch PROJECT ASSET [--name N] [--role-note R] [--prompt P] [--model M] [--json]`
- `studio asset delete PROJECT ASSET [--unbind-shots] [--json]`

- `studio preset list [--custom-only] [--json]`
- `studio preset create --name N --image-style S [--env-style E] [--video-style V] [--ratio R] [--json]`
- `studio preset update PRESET_ID [--name N] [--image-style S] [--env-style E] [--video-style V] [--ratio R] [--expected-revision N] [--json]`
- `studio preset delete PRESET_ID --yes [--json]`

## 4. Image-First Assets, Inspection, Vision & Cropping

- `studio assets-gen PROJECT [--asset-id A] [--model M] [--prompt P | --prompt-file FILE] [--raw-prompt] [--seed S] [--turnaround-json FILE] [--n 1|2|4] [--purpose portrait|full_body|turnaround_4view] [--budget-usd USD] [--wait] [--poll-sec S] [--timeout-sec S] [--all] [--dry-run] [--json]` — Async `generate-jobs` for `character`/`environment` anchors (preserves existing primary when `n>1`). `--dry-run` reports `provider_size` and `estimate_status`. `--raw-prompt` enables Unix passthrough (skips style anchor, dialect suffix, `no_text_clause`, casting recipe, and legacy stripping; keeps model capability gates & `token_advisory`).
- `studio asset image-runs PROJECT ASSET [--limit N] [--offset N] [--json]` — Paginated candidate `image_runs`.
- `studio asset select-run PROJECT ASSET --run IMAGE_RUN_ID [--source user_selected|agent_selected] [--json]` — CAS switch active image to succeeded candidate.
- `studio asset promote-run PROJECT ASSET --run IMAGE_RUN_ID [--kind user_ref|character] [--name N] [--role-note NOTE] [--json]` — `$0` copy a succeeded candidate `image_run` into a new independent asset without modifying the source primary (skips operational `role_note` inheritance).
- `studio asset inspect PROJECT ASSET [--all-runs] [--limit N] [--thumb] [--out DIR] [--no-sheet] [--json]` — `$0` authenticated download of primary or all succeeded candidate runs locally (with stdlib image dimensions and optional FFmpeg contact sheet).
- `studio asset edit PROJECT ASSET (--prompt P | --prompt-file FILE) [--raw-prompt] [--refs A1,A2] [--format standard|turnaround_4view] [--n 1|2] [--ratio R] [--no-self] [--source-image-run-id RUN_ID] [--budget-usd USD] [--dry-run] [--wait] [--poll-sec S] [--timeout-sec S] [--json]` — Async `/v1/images/edits` (`--dry-run` reports `provider_size` and `estimate_status`; `--raw-prompt` allows up to 16,000 chars verbatim; `--source-image-run-id` edits from a specific succeeded candidate of this asset).
- `studio asset inspect-vision PROJECT ASSET [--engine default|fast] [--export-context [FILE|-]] [--wait] [--poll-sec S] [--timeout-sec S] [--json]` — Server-side vision card inspection, or `$0` `--export-context` metadata export.
- `studio asset confirm-vision PROJECT ASSET --card CARD_ID [--apply-role-note] [--summary-override TEXT] [--json]` — CAS-bound confirmation of current `vision_card`.
- `studio asset crop PROJECT ASSET --mode ratio_center|normalized_box [--ratio R] [--box x,y,w,h] [--replace] [--name N] [--replace-in-shot SHOT] [--json]` — `$0` server-side FFmpeg crop (`new_user_ref` by default, or `--replace` in place).
- `studio asset derive-portrait PROJECT PARENT_ASSET [--name N] [--prompt P] [--n 1|2] [--budget-usd USD] [--dry-run] [--wait] [--poll-sec S] [--timeout-sec S] [--json]` — Derive a unique close-up portrait child from a root `character` anchor (`INV-28`; nested derivation forbidden; O(1) `parent_stale_reason`).

## 5. Shots, Keyframes, Video Generation & Selection

- `studio shot add PROJECT [--after INDEX] [--title T] [--beat B] [--duration N] [--mode r2v|i2v|t2v] [--excluded] [--expected-plan-version N] [--json]` — Atomic shot insert (`included=true` capped at `16`; total slots incl. `--excluded` experimental shots capped at `32`).
- `studio shot delete PROJECT SHOT [--force] [--expected-plan-version N] [--json]` — Atomic shot delete (hard-blocks inflight exports/runs/image_jobs even with `--force`; never `unlink()`s files; preserves reused tail frames/voice refs and marks emptied `fact_bindings` as `needs_rebind`).
- `studio shot reorder PROJECT ID1,ID2,... [--expected-plan-version N] [--json]` — Atomic shot reorder with index compaction.

- `studio patch-shot PROJECT --shot SHOT [--title T] [--beat B] [--duration N] [--camera C] [--start S] [--action A] [--end E] [--handoff H] [--speaker SPK] [--dialogue DLG] [--audio AU] [--music M] [--mode r2v|i2v|t2v] [--assets A1,A2] [--video-asset-ids V1,V2|""] [--first-frame IMG|""] [--last-frame IMG|""] [--audio-asset VOICE|""] [--framing CARD_ID] [--clear-override] [--expected-updated-at TS] [--json-patch FILE] [--json]` — `$0` surgical field edit (depth unchanged).
- `studio compile-preview PROJECT (--shot SHOT | --asset ASSET) [--model M] [--resolution R] [--duration N] [--mode r2v|i2v|t2v] [--turnaround-json FILE] [--raw-prompt] [--prompt P | --prompt-file FILE] [--json]` — `$0` preflight preview (`--shot` includes `applied_style_line`, `effective_ratio`, `expected_output_ratio`, `expected_output_ratio_source`, and `routing_advice`, incl. `camera_motion_prefers_r2v`). Note: `r2v` accepts `1..9` ready reference images; use built-in `--style none` for zero appended style phrase, or `--raw-prompt` for pure verbatim passthrough.
  - `expected_output_ratio` estimates the **shot** aspect ratio. If preflight cannot read the `i2v` first frame dimensions, it returns null and keeps `effective_ratio=adaptive`. Reel export uses the selected clips' maximum width and maximum height, each rounded up to an even pixel count, and preserves clip aspect ratios with padding as needed.
- `studio revise-shot PROJECT --shot SHOT --instruction TEXT [--dry-run] [--clear-override] [--json]` — Optional cloud 27B single-shot rewrite.
- `studio compose-keyframe PROJECT --shot SHOT [--slot first_frame|last_frame] [--refs A:role,...] [--prompt P] [--n 1|2] [--budget-usd USD] [--switch-i2v] [--dry-run] [--wait] [--poll-sec S] [--timeout-sec S] [--json]` — Compose dedicated shot keyframe via async `image_jobs`.
- `studio image-job (status|wait) JOB_ID [--timeout S] [--poll-sec S] [--json]` — Poll async image job (timeout stops cleanly; never resubmits).
- `studio upload-video PROJECT VIDEO_PATH [--name N] [--role-note R] [--bind-shots 1,2] [--json]` — Upload & normalize `2–15s` `ref_video` (`<=25MB` raw -> `<=15MB` H.264 MP4).
- `studio shot-gen PROJECT --shot SHOT [--tier draft|turbo8|final|2k] [--model M] [--resolution R] [--duration N] [--mode r2v|i2v|t2v] [--raw-prompt] [--prompt P | --prompt-file FILE] [--max-depth N] [--budget-usd USD] [--force-skip-draft] [--force-reroll] [--expected-updated-at TS] [--wait] [--poll-sec S] [--timeout-sec S] [--dry-run] [--json]` — Video generation with local SQLite ledger, draft/upgrade depth buckets, and `unknown_submit` guard (`--wait` defaults to `False`: omit `--wait` for parallel shots or `10–15s` clips to get `run_id` immediately and poll via `studio status`; first succeeded run on an empty shot auto-selects, subsequent runs do not overwrite `active_run_id`; `--tier turbo8` runs `MiniMax-H3-Turbo8 768P`; `--model`/`--resolution` override tier defaults; `--dry-run` always returns cost, bound `ready_refs` showing `first_frame`/`last_frame`/`reference` roles, `effective_ratio`, `expected_output_ratio`, and `final_prompt_sha256` without blocking on draft gate; `--raw-prompt` bypasses H3-IR wrapping, `prompt_override_format` checks, and irrelevant structured-slot warnings while enforcing 7,000-char limit, ref bindings, `INV-23` mutex, and budget guards).
- `studio select-run PROJECT --shot SHOT --run RUN_ID [--json]`
- `studio extract-frame PROJECT (--run RUN_ID | --shot SHOT) --at SEC [--name N] [--role-note R] [--json]` — `$0` save the frame displayed at the specified time from a succeeded run in `PROJECT` as a `user_ref` asset. `--shot` uses its selected run. `--at` must be finite and nonnegative. The response reports the saved frame's presentation time. `role_note` defaults to empty.
- `studio continue-frame PROJECT --shot SHOT [--as-ref] [--replace-refs] [--source-run RUN_ID] [--json]` — Extract tail frame from previous included shot's active run (or explicit `--source-run` on a preceding shot) and bind as `i2v` `first_frame` (default) or `r2v` reference image without changing mode (`--as-ref`, optional `--replace-refs` for 1-ref `r2v`). Automatically sends CAS fields (`plan_version`, target `updated_at`, source shot/run) to reject concurrent races with 409.
- `studio set-included PROJECT --shot SHOT --value true|false [--json]` / `studio skip PROJECT --shot SHOT [--json]` / `studio include PROJECT --shot SHOT [--json]`

## 6. QA, Trimming, Audio Post & Export

- `studio inspect-shot PROJECT --shot SHOT [--out PATH_OR_DIR] [--dense [SEC]] [--json]` — Semantic contact sheet (`raw_head/cut_head/cut_mid/cut_tail/raw_tail` with duplicate timestamps merged; `--dense [SEC]` defaults to `0.5s`, auto-adjusts `effective_interval_sec` when >24 panels are needed so the final frame is always included; falls back to Pillow labels when FFmpeg `drawtext` is unavailable; `--out` accepts a PNG path or a directory, appends `.png` if an extensionless file path is given, and JSON reports `"mime_type": "image/png"`).
- `studio qa-shot [PROJECT --shot SHOT | --video FILE --anchor IMG] [--stage1-only] [--write-tags] [--json]` — 2-stage video QA (`--write-tags` persists `failure_tags` in project mode).
- `studio inspect-reel PROJECT [--json]` — Generate seam contact sheets across included shots.
- `studio trim PROJECT --shot SHOT [--start SEC] [--end SEC] [--json]` — Absolute seconds; does not increment retry depth.
- `studio lock-voice PROJECT --shot SHOT [--max-sec S] [--start-sec S] [--apply-all-r2v] [--to-shots 2,8] [--speaker NAME] [--json]` — Extract MP3 voice ref; `--speaker` matches `dialogue_speaker` strictly (fallback to `name:`/`name：` prefix only when empty; never binds by `asset_ids`).
- `studio bgm-list [--json]` — `$0` list free CC0/PD built-in BGM tracks usable via `studio export PROJECT --bgm builtin:<id>`.
- `studio export PROJECT [--draft] [--out FILE] [--srt FILE] [--soft-subtitles] [--no-soft-subtitles] [--burn-subtitles] [--font FILE] [--bgm FILE|ASSET_ID|builtin:ID] [--bgm-volume-db DB] [--bgm-offset-sec S] [--bgm-dips-json JSON_OR_FILE] [--ambience-asset FILE|ASSET_ID] [--ambience-volume-db DB] [--audio-fade-ms MS] [--no-loudnorm] [--dialogue-protection off|extend_picture|lock_picture_lcut] [--protect-dialogue] [--json]` — Export MP4 + optional SRT/subtitles (`lock_picture_lcut` keeps picture locked and preserves full dialogue across cuts; cloud `mov_text` soft subtitles default on unless `--no-soft-subtitles` is set; external SRT uses exact 0ms alignment with `mov_text`; JSON includes `selected_runs`, `newer_unselected_runs` warnings, and `draft_upgrade_hint` when 480P/mixed clips exist).
- `studio mix-audio --video MP4 --clips-manifest JSON --speech JSON [--audio-cue YAML|JSON] [--shot-sources JSON|YAML] [--workdir DIR] [--output MP4] [--overwrite] [--allow-bgm-overlay] [--dry-run] [--json]` — `$0` local declarative audio mixer (strict `--workdir` containment, zero video re-encoding, subtitle packet parity).
