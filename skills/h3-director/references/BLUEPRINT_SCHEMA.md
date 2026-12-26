# Blueprint Schema (`YAML` / `JSON`)

Local CLI parses `.yaml`, `.yml`, or `.json` (`<= 256 KB`, max depth `16`, max nodes `5000`) and sends **JSON only** to `POST /api/projects/{project_id}/import-plan`.

- YAML anchors (`&`), aliases (`*`), merge keys (`<<`), duplicate keys, and non-standard tags are forbidden.
- Normal quoted/unquoted text containing `&` or `*` (e.g., `"A & B * 2"`) is allowed.
- Zero content censorship: prompts pass through strict protocol hygiene only (control chars & forged H3 tags stripped).

## Top-Level Fields

| Field | Required | Type | Notes |
|---|---|---|---|
| `project_title` | Yes | string | 1..120 chars |
| `intent_spec` | Yes | object | `{facts: string[], conflict: string, reveal_order: string[], ending_beat: string}` |
| `staging_block` | No | object | `{room_geography, camera_axis, character_blocking, prop_wardrobe_state}` |
| `assets` | No | list (0..30) | May be `[]` for pure `t2v` blueprints; unique case-insensitive `name` |
| `shots` | Yes | list (1..24) | Ordered storyboard shots |

## Asset Object

| Field | Required | Type | Notes |
|---|---|---|---|
| `kind` | Yes | `"character"` \| `"environment"` | Anchor type |
| `name` | Yes | string | Exact match key for `asset_names` (1..80 chars) |
| `role_note` | No | string | Short Chinese/English note (<= 300 chars) |
| `prompt_en` | Yes | string | Anchor image prompt (10..4000 chars) |

## Shot Object

| Field | Required | Type | Notes |
|---|---|---|---|
| `shot_id` | No | int >= 1 | Advisory index (persisted order follows list order) |
| `title_zh` | Yes | string | Short shot title |
| `story_beat_zh` | Yes | string | Dramatic beat summary |
| `duration` | Yes | int (`4..15`) | Strict integer raw generation seconds (billed basis) |
| `camera_zh` | No | string | Lens/framing/movement summary |
| `shot_size` | No | string | Optional (`ELS`, `LS`, `MS`, `MCU`, `CU`, `ECU`) |
| `mode` | No | `"r2v"` \| `"i2v"` \| `"t2v"` | Default `"r2v"` |
| `included` | No | bool | Default `true` |
| `asset_names` | No | string[] | Exact names in `assets`; no duplicates; `r2v <= 9` |
| `first_frame_name` | No | string \| null | Explicit `i2v` start frame asset name |
| `last_frame_name` | No | string \| null | Explicit `i2v` end frame asset name (may be used alone for `L2VA`) |
| `trim_start_sec` | No | number | Absolute in-point in `[0, duration)` |
| `trim_end_sec` | No | number \| null | Absolute out-point (`trim_end - trim_start >= 0.10s`) |
| `start_state_en` | Yes | string | Opening frame state (>= 5 chars) |
| `action_en` | Yes | string | Core action & camera motion (>= 5 chars) |
| `end_state_en` | Yes | string | Ending frame state (>= 5 chars) |
| `handoff_from_prev` | No | string | Visual continuity handoff from previous shot |
| `dialogue_speaker` | No | string | Speaker label |
| `dialogue_text` | No | string | Spoken line (<= 300 chars) |
| `audio_en` | No | string | Ambience / foley |
| `music_en` | No | string | Default `""` (pure diegetic audio; prefer project-level `--bgm` or `mix-audio` at export) |
| `prompt_override_en` | No | string \| null | Optional raw body override (H3 control tags stripped) |
| `style_override_mode` | No | `"inherit"` \| `"none"` \| `"custom"` | Optional per-shot style override (default `"inherit"`) |
| `style_override_en` | No | string \| null | Required non-empty English style fragment when `style_override_mode="custom"` |
