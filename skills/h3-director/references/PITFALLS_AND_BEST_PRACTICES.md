# Pitfalls & Best Practices (Empirical Field Notes)

> Treat model behaviors and license notes below as version-scoped empirical observations, not permanent facts. Re-verify when upgrading engines.

## 1. Image Anchor Generation
- **H3-Image chain-edit degradation**: Observed drift/collapse after repeated sequential edits (> ~10 rounds). Prefer regenerating cleanly from locked anchor prompts rather than chain-editing.
- **Same-seed i2i quirk**: Reusing the exact seed for image-to-image edits can lock unintended artifacts; allow fresh seeds for H3-Image edits.
- **`transparent background` prompt trap**: Triggers checkerboards or haloed cutouts in H3-Image / ZIT. Always describe a real physical environment or neutral seamless backdrop.
- **`21:9` aspect ratio mismatch across engines**: `MiniMax-H3-Image` uses exact `1344x576`; `ZIT`/`Chroma` fall back to `1344x768`, which causes widescreen cropping inside `21:9` video.

## 2. Storyboarding & Shot Language
- **Adjacent shot-size repeats**: Two consecutive `CU` or `MS` shots feel flat and expose identity/room drift. Alternate `ELS → CU → LS → ECU → MS`.
- **Raw vs cut duration**: H3 video API requires integer `raw duration` in `[5, 15]` seconds, billed on **raw seconds**, NOT trimmed seconds. Trim `0.3–0.5s` off the head when opening flash-cuts occur.
- **Action ceilings (no choreographed duels)**: Rapid multi-round sword fights, punches, or tangled grappling break anatomy. Shoot anticipation, reaction, aftermath, or cut-on-impact instead.
- **Dialogue pacing**: Target `<= 3.0` Chinese chars/sec (`2.5` EN words/sec) for comfortable delivery; `> 3.4` zh/s (`2.8` en/s) risks rushed or truncated speech. Also verify the line still fits inside the **trimmed** duration.
- **Solo Lock conflict**: Binding 2 character anchors in `r2v` while writing "alone / solo" causes ghosting or wrong identity. Remove extra character refs (single-image `r2v` is supported) or switch to `i2v`.
- **Camera-Motion Ghosting Rule (S3.4, 36-clip empirical result)**: On shots with obvious camera movement (push-in, pull-back, dolly, orbit, over-the-shoulder reveal), `i2v` first-frame locking suffered 12/12 ghosting/tearing vs 0/12 on single-image `r2v`. Prefer **1-ref `r2v`** for moving-camera shots (trade-off: looser opening composition); reserve `i2v` for fixed-camera acting or exact tail-frame continuity.
- **Unwanted Style Boilerplate**: Built-in presets append `video_style_en`; use `--style none` when you want pure custom prompt output and verify `applied_style_line` via `studio compile-preview --shot N --json`.
- **Music separation (default `music_en: ""`)**: Leave `music_en: ""` during H3 generation (pure diegetic audio) to avoid 10–35 dB cross-cut music jumps; mix a single continuous project-level score at export via `--bgm` or offline `studio mix-audio`.
- **No `director_notes` bloat**: Keep `director_notes` strictly for persistent Bible traits (wardrobe, lighting rules, recurring props), never single-shot directions.

## 3. Production & Recovery
- **Absolute `trim_end_sec`**: `trim_end_sec` is an absolute timestamp on the raw video (e.g., `[0.5, 4.0]` = `3.5s` clip), NOT retained duration. Minimum exportable segment is `0.10s`.
- **`unknown_submit` / 504**: Gateway timeouts can occur after upstream already accepted the job. Stop and reconcile via `status --resume`; never force-reroll blindly.
- **5-panel contact sheet limits**: Panels `[raw_head, cut_head, cut_mid, cut_tail, raw_tail]` catch flash cuts, wrong identity, and tail collapse—but cannot verify smooth mid-clip physics or audio lip-sync. Watch the final exported MP4 before publishing.
- **macOS Homebrew `ffmpeg` missing `subtitles` / `drawtext`**: Newer Homebrew default `ffmpeg` builds drop `libass`/`freetype`, while `ffmpeg-full` is keg-only. Contact sheets automatically fall back to **Pillow** timestamp labels when `drawtext` is missing. For hard-burned subtitles (`--burn-subtitles`), install `brew install ffmpeg-full` (auto-detected from `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` or override via `FFMPEG_BIN`), or export with `--soft-subtitles` for zero-filter MP4 `mov_text` captions.
- **Licensing note (internal R&D only)**: Check current upstream license terms before shipping outputs from non-API research weights (e.g., Ideogram 4.6 Dev).
