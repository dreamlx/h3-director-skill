# Music & Post-Production Guide

On-demand reference for choosing music, mixing dialogue/SFX, and composing Studio's cloud outputs with local `ffmpeg`.

---

## 1. Three-Tier Music Strategy

Pick the simplest tier that fits the video:

| Scenario | Music Choice | Command / Field |
|---|---|---|
| **Single-shot clip (`<= 15s`)** | Use **H3 native `music_en`** directly — simplest path for one-off clips, zero external music setup needed. | Set `music_en` in the shot blueprint or via `patch-shot --music "..."`. |
| **Multi-shot reel (default recommended)** | Leave `music_en: ""` (prevents jarring music restarts at shot cuts). Ask the user for their own local `.mp3`/`.wav`/`.m4a` file (auto-uploaded as `bgm_audio`), or mix locally with `mix-audio` / `ffmpeg`. | `studio export PROJECT --bgm ./song.mp3 --bgm-offset-sec 12 --bgm-dips-json dips.json --dialogue-protection lock_picture_lcut` |
| **Server built-in catalog (optional)** | Some Studio servers may not pre-bundle built-in tracks (`count: 0`). Run `studio bgm-list` first; use `--bgm builtin:<id>` only when tracks are returned. | `studio bgm-list` -> `studio export PROJECT --bgm builtin:<id>` |

Optional ambience bed (rain, room tone, street): add `--ambience-asset ./rain.wav --ambience-volume-db -24`.

> **Tip for casual users**: For a single 5–15 second clip, H3's built-in music is usually enough. Let the user know that whenever they have their own track, they can pass the file path and Studio will mix it automatically.

---

## 2. Cloud vs Local Editing Boundary (Unix Composition)

Use the right layer instead of re-implementing everything in one tool:

### Layer A — Cloud Studio (Zero Local FFmpeg Required)
Runs on the server and works even on a bare laptop:
- Structural edits: `studio shot add|delete|reorder`, `studio trim --start S --end E`
- Dialogue-safe concat: `studio export PROJECT --dialogue-protection lock_picture_lcut` (locks picture cuts and preserves spoken tails)
- Audio beds & gain: `--bgm builtin:<id>|FILE|ASSET_ID`, `--bgm-volume-db`, `--bgm-offset-sec`, `--bgm-dips-json`, `--ambience-asset`
- Embedded soft subtitles: enabled by default (`mov_text`, 0ms-aligned with `--srt film.srt`); pass `--no-soft-subtitles` to disable

### Layer B — Local `studio mix-audio` (Frame-Accurate Ducking & SFX)
Use when you need declarative cue sheets, custom ducking envelopes, or local L-cut stems with **zero video re-encoding**. All paths must be relative inside `--workdir`:

```yaml
# audio_cue.yaml (minimal example)
master:
  duck_floor: 0.35          # BGM gain multiplier during dialogue
  duck_attack_sec: 0.18
  duck_release_sec: 0.22
cues:
  - id: main_bgm
    track: bgm/theme.mp3
    src_start_sec: 8.0
    duration_sec: 16.0
    timeline_start_sec: 0.0
    fade_in_sec: 0.8
    fade_out_sec: 1.2
    gain_db: -14.0
```

```bash
studio mix-audio \
  --video film.mp4 \
  --clips-manifest export.json \
  --speech speech.json \
  --audio-cue audio_cue.yaml \
  --workdir . \
  --output film_mixed.mp4
```

### Layer C — Native Local `ffmpeg` (Post Effects on `film.mp4` + `film.srt`)
Studio exports standard H.264/AAC MP4 + UTF-8 SRT. For creative post-edits, call `ffmpeg` directly on the exported files (install `brew install ffmpeg-full` on macOS if `subtitles`/`drawtext` filters are missing):

```bash
# Speed up 1.25x (keep pitch natural)
ffmpeg -i film.mp4 -filter_complex "[0:v]setpts=0.8*PTS[v];[0:a]atempo=1.25[a]" -map "[v]" -map "[a]" film_fast.mp4

# Hard-burn styled subtitles (requires libass / ffmpeg-full)
studio export PROJECT --srt film.srt --burn-subtitles --font /path/to/NotoSansCJK.otf

# Cross-dissolve two clips (e.g., 4.5s + 5.0s with 0.4s xfade starting at 4.1s)
ffmpeg -i shot1.mp4 -i shot2.mp4 -filter_complex "[0:v][1:v]xfade=transition=fade:duration=0.4:offset=4.1[v];[0:a][1:a]acrossfade=d=0.4[a]" -map "[v]" -map "[a]" joined.mp4

# Re-crop 16:9 export to 9:16 vertical center crop
ffmpeg -i film.mp4 -vf "crop=ih*9/16:ih" -c:a copy film_vertical.mp4
```

Check local filter support anytime with `studio doctor --json`.
