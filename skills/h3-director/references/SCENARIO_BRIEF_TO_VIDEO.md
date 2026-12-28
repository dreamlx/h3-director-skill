# Scenario: Turning a Markdown Production Brief into Short Video

> **Scope**: Use this guide when a user hands you a structured **Markdown production brief** (shot table, deliverable list, voiceover/subtitle plan, post-production notes, acceptance checklist) rather than a single-sentence story idea.  
> **Core boundary**: AI video generation produces **visual plates (拍摄底片)** — NOT finished commercial product films. Real UI screencasts, crisp CJK text/checkmarks, real notification screenshots, voiceover, licensed music, and brand endcards belong in **post-production** ([POST_PRODUCTION.md](POST_PRODUCTION.md)).

---

## 1. Detect Brief vs. Simple Story Prompt

Treat the input as a **production brief** (not a casual story) if it contains any of:

- A deliverable matrix (multiple clips, durations, aspect ratios, resolutions)
- A shot-by-shot breakdown table (e.g., `3 × 5s` per clip)
- Character/scene reference-image requirements (`first frame`, `casting anchor`, `i2v`)
- Explicit post-production notes (real screen replacement, UI overlay, checkmarks, subtitles, voiceover, licensed music, brand endcard)
- Acceptance rules or prohibitions ("no fake product UI", "no garbled text/logos")

Do **not** extract only the visual plot lines and silently feed them into a single prompt.

---

## 2. Step 0 · Mandatory Intake Decomposition (5 Items)

Before spending any money or collapsing shots, extract and state these 5 items from the brief:

1. **Deliverables & format**: How many clips, target duration per clip, aspect ratio (`9:16` / `16:9`), resolution (`480P` / `768P` / `2K`).
2. **Shot structure & mode**: Exact shot split (e.g., `3 × 5s`), and per-shot mode (`t2v` vs `i2v` / `r2v`). For a **fixed camera that only needs strict `9:16` / `16:9` lock** (no exact first/last frame required), prefer `r2v`. When **exact first/last frame continuity** is required, keep `i2v`, and first confirm the input frame ratio and `shot-gen --dry-run` `expected_output_ratio` (because `i2v` runs `ratio=adaptive`; crop/compose the frame to `9:16` / `16:9` beforehand if strict framing matters).
3. **Identity / reference anchors & style**: Which shots require confirmed character, prop, or location reference images before video generation. CLI `import-plan new` / `project create` defaults to `--style none` so international or commercial briefs are never silently tinted with a regional drama preset; pass `--style <id>` only when intentionally styling.
4. **Post-production items**: Every element assigned to post — real device screens, app screencasts, screenshots, checkmarks/badges, notification cards, subtitles, voiceover, licensed BGM, brand endcard/logo.
5. **Hard prohibitions**: What must **never** be faked by the video model (e.g., readable CJK/English product UI, fake brand logos, fake completion notifications).

---

## 3. Two Explicit Modes (Never Conflate Them)

State which mode you are executing **before** submitting runs and again in the final report:

| Mode | When to use | Shot split & checkpoints | Output label |
| --- | --- | --- | --- |
| **Mode A · Brief-Faithful Plate Production** *(default when user does not request hands-off)* | Standard commercial/product briefs where fidelity matters | Preserve the brief's shot split (`e.g., 3 × 5s`), run normal casting/draft checkpoints, keep screens/overlay zones clean for compositing | `Plate Package (Awaiting Post-Production)` |
| **Mode B · Hands-Off Visual Draft** *(only when user explicitly says "don't ask / just make a quick draft")* | Fast story-contour exploration with zero mid-run interruptions | Skip interactive checkpoints; you may optionally collapse multi-shot beats into a single `1 × 15s` timeline draft **only with an explicit deviation notice** | `Visual Draft (NOT Release-Ready)` |

**Hard rule**: Never present a **Mode B** visual draft as a completed production-brief deliverable. Even when asked to run hands-off, always hand back the **Post-Production Gap Table** alongside the draft videos.

---

## 4. Anti-Silent-Collapse & Continuity Rules

1. **Never silently merge shots**: If the brief asks for `3 × 5s`, keep `3 × 5s` in your plan. If you collapse it into `1 × 15s` for a Mode B quick draft, explicitly state what control was lost:
   - Per-shot reroll isolation (fixing one beat without regenerating the whole 15s clip)
   - Per-shot character/scene reference binding
   - Clean cut boundaries for screen replacement and UI overlays
2. **Do not claim unverified superiority**: Neither `1 × 15s t2v` nor `3 × 5s + reference image` is proven universally better across all scenes. Treat shot-structure choice as a trade-off to benchmark with A/B evidence (see [RECIPES.md](RECIPES.md) Recipe 5).
3. **Identity continuity honesty**:
   - Follow the brief when it asks for confirmed character reference images before `i2v`/`r2v`.
   - In Mode B without user-supplied references, explicitly mark **character identity unlocked**.
   - Never claim identity continuity is verified from over-the-shoulder, back-view, or silhouette frames where the face is not clearly visible.
4. **Never pretend post-production happened in the prompt**: Writing "leave phone screen dark / no readable UI / no checkmark" prevents hallucinated fake UI — it does **not** fulfill the brief's real screencast or overlay requirement. Track every omitted item in the gap table.
5. **Respect style neutrality and framing/ratio trade-offs**: Keep `--style none` (the CLI default on `import-plan new` / `project create`) unless the brief explicitly requests a house style preset. Use `r2v` when a fixed-camera shot only needs strict `9:16` / `16:9` lock; keep `i2v` when exact first/last frame continuity matters, and verify input frame ratio and `expected_output_ratio` via `shot-gen --dry-run` before generating.

---

## 5. Where to Look (Prompts, Case Studies & Commands)

Use these exact references — load only what you need:

- **H3 prompt grammar & `--raw-prompt`**: [H3_PROMPT_GUIDE.md](H3_PROMPT_GUIDE.md)
- **External 15s timeline case patterns (MIT)**: [`ZeroLu/awesome-minimax-h3`](https://github.com/ZeroLu/awesome-minimax-h3) — useful for learning timestamped `0-3s / 3-7s / 7-12s / 12-15s` pacing when running a Mode B visual draft. *Caveats*: third-party X source video licensing is separate from the MIT repo text (do not reuse source footage directly), and never let a 15s case template silently override a multi-shot brief.
- **Parallel submission & editing recipes**: [RECIPES.md](RECIPES.md)
  - For multiple independent shots or `10–15s` clips, **omit `--wait`** on `studio shot-gen` (returns `run_id` immediately and writes the local ledger), then poll via `studio status PROJECT --json`.
  - Use **Recipe 7 (`extract-frame`)** to pull `$0` timestamp anchor frames when repairing a drifting segment with FL2VA.
- **Audio mix, subtitles & local compositing boundaries**: [POST_PRODUCTION.md](POST_PRODUCTION.md)
- **All CLI flags & output fields**: [CLI_REFERENCE.md](CLI_REFERENCE.md)

---

## 6. Mandatory Deliverable Checklist & Gap Table Template

Every brief-to-video run must deliver these 6 artifacts:

1. **Brief intake breakdown** (the 5 items from Section 2)
2. **Actual executed structure & deviation notice** (exact shots, modes, prompts, and any collapse/skipped checkpoints)
3. **Generated clips & contact sheets** (`studio inspect-shot ... --dense 0.5`; note audio is unverified unless actually listened to)
4. **Post-production gap table** (template below)
5. **Actual billing spend** (`T0` baseline -> `studio billing --since $T0 --json`, `net_usd` after refunds; never share `--raw`)
6. **Explicit status label** (`Visual Draft (NOT Release-Ready)` or `Plate Package (Awaiting Post-Production)`)

### Post-Production Gap Table Template

| Clip / Shot | Required Element | Brief Rule | Current Status | Needed Real Asset / Owner |
| --- | --- | --- | --- | --- |
| e.g., B03 | Phone screen content | Replace with B02 final clip | `MISSING` (screen left dark/clean) | Post-production composite from B02 |
| e.g., C02 | Product usage overlay | Real UI screencast overlay | `MISSING` (no fake UI generated) | Record real app screencast |
| e.g., C03 | Completion checkmark & endcard | Crisp checkmark + brand slogan | `MISSING` | Design SVG/PNG overlay + endcard |
| All | Subtitles, VO, licensed BGM | Real voice preferred; licensed music | `MISSING` / `PENDING` | Human VO / licensed audio file (`--bgm`) |

---

## 7. Relationship to Existing Checkpoints

- **No hands-off instruction**: Keep the default Human-on-the-Loop Checkpoints in [SKILL.md](../SKILL.md) (blueprint/budget -> casting confirmation -> draft reel review).
- **Explicit hands-off instruction ("no mid-run prompts")**: Do **not** stall waiting for approval. Execute Mode B within the budget cap, keep any requested references if provided, and report all skipped checkpoints + post-production gaps clearly in the final deliverable.
