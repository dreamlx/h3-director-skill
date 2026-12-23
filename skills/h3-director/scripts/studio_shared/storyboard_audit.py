"""Single source of truth for deterministic $0 storyboard auditing."""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from pathlib import Path
from typing import Any

from .asset_kinds import ANCHOR_ASSET_KINDS, ASSET_KIND_CHARACTER
from .lexicon import load_director_lexicon
from .pricing import get_dialogue_rate_limits

AUDIT_VERSION = "1.0.0"

_SHOT_SIZE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ELS", re.compile(r"\bELS\b|大远景", re.IGNORECASE)),
    ("LS", re.compile(r"\bLS\b|(?<!大)远景|全景", re.IGNORECASE)),
    ("ECU", re.compile(r"\bECU\b|大特写|极近景", re.IGNORECASE)),
    ("MCU", re.compile(r"\bMCU\b|中近景", re.IGNORECASE)),
    ("CU", re.compile(r"\bCU\b|(?<!大)特写|(?<!中)近景", re.IGNORECASE)),
    ("MS", re.compile(r"\bMS\b|中景(?!近)", re.IGNORECASE)),
]
_SOLO_INTENT_RE = re.compile(
    r"(?:单人|独角|独自|一人|独处|空镜|无人|背影离|特写.*(?:眼|唇|手|背影)|\bsolo\b|\balone\b|"
    r"\bempty\s+room\b|\bno\s+other\s+person\b|"
    r"\b(?:only\s+(?:one|a\s+single)|single)\s+(?:character|person|subject|woman|man|figure|readable\s+face)\b)",
    re.IGNORECASE,
)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z]+)?")
_MULTI_SPEAKER_DELIM_RE = re.compile(r"[/|&、,，]")
_QUOTED_DIALOGUE_RE = re.compile(r"“([^”]+)”|「([^」]+)」|‘([^’]+)’")
_DIALOGUE_NORM_STRIP_RE = re.compile(r"[\s，。！？、；：,.!?;:…—\-「」“”\"'（）()]+")
_AUDIO_MULTI_VOICE_CUE_RE = re.compile(r"\b(?:voice|whisper)\s+speaking\b", re.IGNORECASE)
_AUDIO_POSSESSIVE_VOICE_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)'s\s+(?:[A-Za-z\-]+\s+){0,3}(?:voice|whisper)\b"
)
_NON_NAME_POSSESSIVES = frozenset({"his", "her", "their", "its", "the", "a", "an", "man", "woman"})


def _is_finite_real(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def _norm_dialogue(text: str) -> str:
    return _DIALOGUE_NORM_STRIP_RE.sub("", text).lower()


def _extract_story_quoted_dialogues(raw_story: str) -> list[str]:
    found: list[str] = []
    seen_norm: set[str] = set()
    for m in _QUOTED_DIALOGUE_RE.finditer(raw_story or ""):
        span = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        norm = _norm_dialogue(span)
        if len(norm) < 2 or norm in seen_norm:
            continue
        seen_norm.add(norm)
        found.append(span)
    return found


extract_story_quoted_dialogues = _extract_story_quoted_dialogues


def _is_dialogue_covered(norm_quote: str, shot_norms: list[str]) -> bool:
    if not norm_quote:
        return True
    return any(bool(sn) and norm_quote in sn for sn in shot_norms)


def extract_shot_size(shot: dict[str, Any]) -> str | None:
    for field in ("shot_size", "camera_zh"):
        raw = str(shot.get(field) or "").strip()
        if not raw:
            continue
        for label, pat in _SHOT_SIZE_PATTERNS:
            if pat.search(raw):
                return label
    return None


def compute_shots_digest(project: dict[str, Any]) -> str:
    """Stable 16-char digest of all inputs consumed by Critic so any relevant edit flips critic_stale."""
    assets_sig = [
        {
            "id": a.get("id"),
            "kind": a.get("kind"),
            "name": a.get("name"),
            "role_note": a.get("role_note") or "",
        }
        for a in (project.get("assets") or [])
        if isinstance(a, dict)
    ]
    shots_sig = [
        {
            "id": s.get("id"),
            "shot_index": s.get("shot_index"),
            "included": bool(s.get("included", True)),
            "duration": s.get("duration"),
            "trim_start_sec": s.get("trim_start_sec", 0.0),
            "trim_end_sec": s.get("trim_end_sec"),
            "mode": s.get("mode", "r2v"),
            "camera_zh": s.get("camera_zh") or "",
            "story_beat_zh": s.get("story_beat_zh") or "",
            "start_state_en": s.get("start_state_en") or "",
            "action_en": s.get("action_en") or "",
            "end_state_en": s.get("end_state_en") or "",
            "handoff_from_prev": s.get("handoff_from_prev") or "",
            "dialogue_speaker": s.get("dialogue_speaker") or "",
            "dialogue_text": s.get("dialogue_text") or "",
            "audio_en": s.get("audio_en") or "",
            "music_en": s.get("music_en") or "",
            "asset_ids": list(s.get("asset_ids") or []),
            "asset_names": list(s.get("asset_names") or []),
        }
        for s in (project.get("shots") or [])
        if isinstance(s, dict)
    ]
    blob = json.dumps(
        {
            "raw_story": project.get("raw_story") or "",
            "director_notes": project.get("director_notes") or "",
            "style_preset": project.get("style_preset") or "",
            "ratio": project.get("ratio") or "",
            "intent_spec": project.get("intent_spec"),
            "staging_block": project.get("staging_block"),
            "assets": assets_sig,
            "shots": shots_sig,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def estimate_speech_seconds(dialogue_text: str, limits: dict[str, float]) -> tuple[float, float]:
    """Return (soft_required_sec, hard_required_sec) for mixed zh/en dialogue."""
    if not dialogue_text.strip():
        return 0.0, 0.0
    zh_chars = len(_CJK_CHAR_RE.findall(dialogue_text))
    en_words = len(_LATIN_WORD_RE.findall(_CJK_CHAR_RE.sub(" ", dialogue_text)))
    soft_sec = zh_chars / max(0.1, limits["soft_warn_zh_chars_per_sec"]) + en_words / max(
        0.1, limits["soft_warn_en_words_per_sec"]
    )
    hard_sec = zh_chars / max(0.1, limits["max_zh_chars_per_sec"]) + en_words / max(
        0.1, limits["max_en_words_per_sec"]
    )
    return soft_sec, hard_sec


_estimate_speech_seconds = estimate_speech_seconds


def _match_untranslated_phrases(text: str, patterns: dict[str, list[str]]) -> list[str]:
    hits: list[str] = []
    lowered = text.lower()
    for group, phrases in patterns.items():
        if not isinstance(phrases, list):
            continue
        is_en = group.endswith("_en")
        for phrase in phrases:
            p = str(phrase or "").strip()
            if not p:
                continue
            if is_en:
                if re.search(rf"\b{re.escape(p.lower())}\b", lowered):
                    if p not in hits:
                        hits.append(p)
            else:
                if p in text and p not in hits:
                    hits.append(p)
    return hits


def _safe_duration_pair(shot: dict[str, Any]) -> tuple[float, float] | None:
    """Return (raw_dur, cut_dur) or None when duration is missing/non-numeric/non-positive."""
    raw_in = shot.get("duration")
    if raw_in is None:
        raw_dur = 5.0
    elif _is_finite_real(raw_in) and float(raw_in) > 0:
        raw_dur = float(raw_in)
    else:
        return None
    ts_in = shot.get("trim_start_sec", 0.0)
    trim_start = max(0.0, float(ts_in)) if _is_finite_real(ts_in) else 0.0
    te_in = shot.get("trim_end_sec")
    trim_end = min(raw_dur, float(te_in)) if _is_finite_real(te_in) else raw_dur
    cut_dur = max(0.1, round(trim_end - trim_start, 3))
    return raw_dur, cut_dur


def audit_project_storyboard(
    project: dict[str, Any],
    *,
    profiles_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Deterministic $0 storyboard audit shared by WebUI Step 2 and CLI.
    Zero LLM calls, zero content censorship.
    Safely skips duration math on malformed blueprints so CLI --json never crashes.
    """
    lex = load_director_lexicon(profiles_dir)
    lex_version = str(lex.get("version") or "1.0.0")
    patterns = lex.get("untranslated_patterns") or {}
    rate_limits = get_dialogue_rate_limits(profiles_dir)

    assets = [a for a in (project.get("assets") or []) if isinstance(a, dict)]
    shots = [s for s in (project.get("shots") or []) if isinstance(s, dict)]
    asset_by_id = {str(a.get("id")): a for a in assets if a.get("id")}
    asset_by_name = {str(a.get("name")): a for a in assets if a.get("name")}

    issues: list[dict[str, Any]] = []
    counter = 0

    def _add(
        severity: str,
        category: str,
        code: str,
        shot_indices: list[int],
        summary_zh: str,
        fix_suggestion_zh: str,
    ) -> None:
        nonlocal counter
        counter += 1
        issues.append(
            {
                "id": f"rule_{counter:02d}",
                "severity": severity,  # "error" | "warning" | "tip"
                "category": category,
                "code": code,
                "shot_indices": shot_indices,
                "summary_zh": summary_zh,
                "fix_suggestion_zh": fix_suggestion_zh,
            }
        )

    # 1. IntentSpec & StagingBlock completeness
    intent = project.get("intent_spec")
    if (
        not isinstance(intent, dict)
        or not intent.get("facts")
        or not intent.get("conflict")
        or not intent.get("reveal_order")
        or not intent.get("ending_beat")
    ):
        _add(
            "warning",
            "adaptation_gap",
            "missing_intent_spec",
            [],
            "故事核心四要素（关键事实/冲突/推进顺序/结尾落点）不完整，容易拍丢戏。",
            "补齐关键事实与结尾可见动作后再定妆或出片。",
        )

    staging = project.get("staging_block")
    if not isinstance(staging, dict) or not any(
        str(staging.get(k) or "").strip()
        for k in ("room_geography", "camera_axis", "character_blocking", "prop_wardrobe_state")
    ):
        _add(
            "tip",
            "continuity_break",
            "missing_staging_block",
            [],
            "尚未建立空间机位与道具台账（StagingBlock），跨镜容易左右翻转或屋内下大雨。",
            "建议在审片或拆镜时锁定室内外边界、人物左右站位和手部道具。",
        )

    included_shots: list[dict[str, Any]] = []
    used_asset_keys: set[str] = set()
    raw_total_sec = 0.0
    cut_total_sec = 0.0
    eff_durations: list[float] = []
    music_shots = 0
    prev_size: str | None = None
    prev_idx: int | None = None

    def _normalize_shot_idx(shot_obj: dict[str, Any], fallback_seq: int) -> int:
        raw_idx = shot_obj.get("shot_index") if shot_obj.get("shot_index") is not None else shot_obj.get("shot_id")
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 1:
            return raw_idx
        return fallback_seq

    all_char_assets = [a for a in assets if str(a.get("kind") or "") == ASSET_KIND_CHARACTER]
    canonical_char_names = {
        str(a.get("name") or "").strip().lower()
        for a in all_char_assets
        if str(a.get("name") or "").strip()
    }

    for seq_i, shot in enumerate(shots, start=1):
        s_idx = _normalize_shot_idx(shot, seq_i)
        is_inc = bool(shot.get("included", True))
        mode = str(shot.get("mode") or "r2v")
        dur_pair = _safe_duration_pair(shot)

        # Resolve bound assets (supports both live DB asset_ids and blueprint asset_names)
        bound_assets: list[dict[str, Any]] = []
        if shot.get("asset_ids"):
            for aid in shot.get("asset_ids") or []:
                a = asset_by_id.get(str(aid))
                if a:
                    bound_assets.append(a)
                    if is_inc:
                        used_asset_keys.add(str(a.get("id") or a.get("name")))
        elif shot.get("asset_names"):
            for nm in shot.get("asset_names") or []:
                a = asset_by_name.get(str(nm))
                if a:
                    bound_assets.append(a)
                    if is_inc:
                        used_asset_keys.add(str(a.get("id") or a.get("name")))

        if not is_inc:
            continue

        included_shots.append(shot)
        if dur_pair is not None:
            raw_dur, cut_dur = dur_pair
            raw_total_sec += raw_dur
            cut_total_sec += cut_dur
            eff_durations.append(cut_dur)

        # 2. Untranslated psychology / vague outcome phrases
        combined_text = " ".join(
            str(shot.get(k) or "")
            for k in ("story_beat_zh", "start_state_en", "action_en", "end_state_en")
        )
        untranslated = _match_untranslated_phrases(combined_text, patterns)
        if untranslated:
            sample = "、".join(untranslated[:4])
            _add(
                "warning",
                "intent_translation_gap",
                "untranslated_intent",
                [s_idx],
                f"第 {s_idx} 镜含未转译的抽象心理词或空泛结果词：{sample}，模型容易自说自话拍成塑料摆拍。",
                "点击「大白话微调本镜」，将其改成具体的眼神、呼吸、手部抓握受力或按秒身体动作。",
            )

        # 3. Solo lock conflict
        char_assets = [a for a in bound_assets if a.get("kind") == ASSET_KIND_CHARACTER]
        visual_text = " ".join(
            str(shot.get(k) or "")
            for k in ("title_zh", "story_beat_zh", "camera_zh", "start_state_en", "action_en", "end_state_en")
        )
        if mode == "r2v" and len(char_assets) > 1 and _SOLO_INTENT_RE.search(visual_text):
            _add(
                "warning",
                "unfilmable_shot",
                "solo_lock_conflict",
                [s_idx],
                f"第 {s_idx} 镜偏向单人镜头，却绑定了 {len(char_assets)} 个角色参考图，易在背景克隆出多余人脸。",
                "只保留真正出镜的那 1 个角色参考图，或改为双人清晰可读中景。",
            )

        # 4. Dialogue rate & trim check + speaker binding check
        dialogue = str(shot.get("dialogue_text") or "").strip()
        speaker = str(shot.get("dialogue_speaker") or "").strip()
        if dialogue and dur_pair is not None:
            raw_dur, cut_dur = dur_pair
            soft_s, hard_s = estimate_speech_seconds(dialogue, rate_limits)
            if hard_s > raw_dur:
                _add(
                    "warning",
                    "unnatural_dialogue",
                    "dialogue_rate_high",
                    [s_idx],
                    f"第 {s_idx} 镜台词对 {int(raw_dur)}s 偏长（需约 {hard_s:.1f}s），极易吞字或截断。",
                    "精简台词到更短口语，或把镜头时长调长。",
                )
            elif soft_s > raw_dur:
                _add(
                    "tip",
                    "unnatural_dialogue",
                    "dialogue_rate_tight",
                    [s_idx],
                    f"第 {s_idx} 镜台词语速偏紧（舒适时长约 {soft_s:.1f}s，当前 {int(raw_dur)}s）。",
                    "可略微精简字数留出呼吸停顿。",
                )
            if cut_dur < raw_dur and hard_s > cut_dur:
                _add(
                    "warning",
                    "unnatural_dialogue",
                    "dialogue_trim_risk",
                    [s_idx],
                    f"第 {s_idx} 镜裁切后仅留 {cut_dur:.2f}s，可能切穿约 {hard_s:.1f}s 的对白尾音。",
                    "适当放宽出点裁切，或导出时开启对白尾音保护。",
                )
        if speaker and char_assets:
            spk_low = speaker.lower()
            matched_spk = any(
                spk_low == str(a.get("name") or "").strip().lower()
                or spk_low in str(a.get("name") or "").strip().lower()
                or str(a.get("name") or "").strip().lower() in spk_low
                for a in char_assets
            )
            if not matched_spk:
                _add(
                    "warning",
                    "continuity_break",
                    "speaker_unbound",
                    [s_idx],
                    f"第 {s_idx} 镜说话人「{speaker}」未出现在本镜绑定的角色参考中，易张冠李戴。",
                    "把说话人角色绑定到本镜，或修正说话人名称。",
                )

        # 4b. Multi-speaker crammed into a single shot
        speaker_parts = [
            p.strip().lower()
            for p in re.split(r"[/|&、,，]|(?:\s+(?:and|&)\s+)", speaker, flags=re.IGNORECASE)
            if p.strip()
        ]
        matched_exact_speakers = {p for p in speaker_parts if p in canonical_char_names}
        is_multi_speaker = False
        if speaker and (
            _MULTI_SPEAKER_DELIM_RE.search(speaker)
            or len(matched_exact_speakers) >= 2
        ):
            is_multi_speaker = True
        elif speaker and dialogue:
            beat_and_title = f"{shot.get('title_zh') or ''} {shot.get('story_beat_zh') or ''}"
            spk_low = speaker.lower()
            for a in all_char_assets:
                other_name = str(a.get("name") or "").strip()
                if len(other_name) < 2:
                    continue
                other_low = other_name.lower()
                if other_low == spk_low or other_low in spk_low or spk_low in other_low:
                    continue
                if re.search(
                    rf"{re.escape(other_name)}[^，。；！？,.;!?]{{0,10}}(?:说|答|回答|问道|轻声|低声|开口|回应|反问|回道)",
                    beat_and_title,
                ):
                    is_multi_speaker = True
                    break
            if not is_multi_speaker:
                audio_en = str(shot.get("audio_en") or "")
                if len(_AUDIO_MULTI_VOICE_CUE_RE.findall(audio_en)) >= 2:
                    is_multi_speaker = True
                else:
                    voiced_owners = {
                        m.group(1).strip().lower()
                        for m in _AUDIO_POSSESSIVE_VOICE_RE.finditer(audio_en)
                        if m.group(1).strip().lower() not in _NON_NAME_POSSESSIVES
                    }
                    if len(voiced_owners) >= 2:
                        is_multi_speaker = True
        if is_multi_speaker:
            _add(
                "warning",
                "unnatural_dialogue",
                "multi_speaker_in_single_shot",
                [s_idx],
                f"第 {s_idx} 镜疑似把两位角色的对白塞进同一镜（当前仅支持单说话人），锁声线后会导致另一句被念成同一音色或漏出字幕。",
                "将一问一答拆成正反打两镜，每镜只保留 1 位 dialogue_speaker 和 1 句 dialogue_text。",
            )

        # 5. Per-shot music_en separation warning
        music_val = str(shot.get("music_en") or "").strip().lower()
        if music_val and music_val not in ("none", "n/a"):
            music_shots += 1
            _add(
                "tip",
                "flat_cinematography",
                "per_shot_music",
                [s_idx],
                f"第 {s_idx} 镜设置了逐镜配乐，拼接后容易出现音乐突然启停断层。",
                "建议切为「纯写实无配乐」，导出成片时再统一铺一条贯穿全片的 BGM。",
            )

        # 6. Adjacent shot-size repeat
        sz = extract_shot_size(shot)
        if sz and prev_size and sz == prev_size and prev_idx is not None:
            _add(
                "tip",
                "flat_cinematography",
                "shot_size_repeat",
                [prev_idx, s_idx],
                f"第 {prev_idx} 镜与第 {s_idx} 镜景别重复（均为 {sz}），剪辑容易生硬像跳转。",
                "建议错开景别（如 MS 中景 → CU 特写 → ECU 细节），增强呼吸感。",
            )
        if sz:
            prev_size = sz
            prev_idx = s_idx

    # 7. Pacing monotony (REG-05 anti-5s-block)
    pacing_info: dict[str, Any] = {
        "min_sec": min(eff_durations) if eff_durations else 0.0,
        "max_sec": max(eff_durations) if eff_durations else 0.0,
        "std_sec": 0.0,
        "pct_in_block_bucket": 0.0,
        "max_consecutive_block_streak": 0,
    }
    if len(eff_durations) >= 4:
        lo, hi = 4.5, 6.2
        in_block = sum(1 for d in eff_durations if lo <= d <= hi)
        pct_block = round(in_block / len(eff_durations), 3)
        std_sec = round(statistics.pstdev(eff_durations), 3)
        max_streak = 0
        cur_streak = 0
        for d in eff_durations:
            if lo <= d <= hi:
                cur_streak += 1
                max_streak = max(max_streak, cur_streak)
            else:
                cur_streak = 0
        pacing_info = {
            "min_sec": round(min(eff_durations), 2),
            "max_sec": round(max(eff_durations), 2),
            "std_sec": std_sec,
            "pct_in_block_bucket": pct_block,
            "max_consecutive_block_streak": max_streak,
        }
        reasons = []
        if pct_block > 0.55:
            reasons.append(f"{int(pct_block * 100)}% 镜头集中在 4.5–6.2s")
        if std_sec < 1.2:
            reasons.append(f"镜长标准差仅 {std_sec:.2f}s")
        if max_streak >= 3:
            reasons.append(f"连续 {max_streak} 镜时长相近")
        if reasons:
            _add(
                "tip",
                "flat_cinematography",
                "pacing_monotony",
                [],
                f"节奏偏平（{'，'.join(reasons)}），成片容易像等效 5 秒幻灯片拼接。",
                "可在第 4 步将反应/细节镜裁短到 2–3s，或把意境空镜拉长到 7–8s 形成快慢反差。",
            )

    # 7.5 Handoff continuity chain ($0 static check)
    included_indices: set[int] = set()
    included_seq: list[tuple[int, dict[str, Any]]] = []
    for seq_i, s in enumerate(shots, start=1):
        if bool(s.get("included", True)):
            s_idx = _normalize_shot_idx(s, seq_i)
            included_indices.add(s_idx)
            included_seq.append((s_idx, s))

    if len(included_seq) >= 2:
        has_any_handoff = any(str(s.get("handoff_from_prev") or "").strip() for _i, s in included_seq)
        if not has_any_handoff:
            _add(
                "tip",
                "continuity_break",
                "no_handoff_chain",
                [],
                "尚未填写镜间承接状态（handoff_from_prev），跨镜容易出现手部道具或站位跳变。",
                "可在「精细导演」模式下自动生成，或在单镜「高级设置」中补充承接上一镜的状态。",
            )
        else:
            for pos, (s_idx, s) in enumerate(included_seq, start=1):
                if pos >= 2 and not str(s.get("handoff_from_prev") or "").strip():
                    _add(
                        "warning",
                        "continuity_break",
                        "missing_handoff",
                        [s_idx],
                        f"第 {s_idx} 镜缺失承接上一镜的状态说明（handoff_from_prev），衔接处容易穿帮。",
                        "点开本镜「高级设置」补齐承接上一镜结束帧的站位/手别/天气边界。",
                    )

    # 7.6 Fact-to-shot coverage contract ($0 static check, active when fact_bindings present)
    raw_bindings = intent.get("fact_bindings") if isinstance(intent, dict) else None
    if isinstance(raw_bindings, list) and len(raw_bindings) > 0:
        bound_by_fact: dict[str, list[int]] = {}
        for fb in raw_bindings:
            if not isinstance(fb, dict):
                continue
            f_text = str(fb.get("fact") or "").strip()
            raw_sids = fb.get("shot_ids")
            if not isinstance(raw_sids, list):
                raw_sids = []
            s_ids = [
                x for x in raw_sids
                if isinstance(x, int) and not isinstance(x, bool) and x >= 1
            ]
            if not f_text:
                continue
            bound_by_fact.setdefault(f_text, [])
            for x in s_ids:
                if x not in bound_by_fact[f_text]:
                    bound_by_fact[f_text].append(x)
        # Emit uncovered_fact only after aggregating all shot_ids per fact
        for f_text, agg_ids in bound_by_fact.items():
            if not any(x in included_indices for x in agg_ids):
                _add(
                    "warning",
                    "adaptation_gap",
                    "uncovered_fact",
                    agg_ids,
                    f"原文关键事实「{f_text}」尚未落到任何纳入出片的镜头中，容易拍丢戏。",
                    "恢复对应镜头为「纳入出片」，或把该事实补写到其他出片镜头中。",
                )
        for fact_raw in (intent.get("facts") or []):
            f_item = str(fact_raw or "").strip()
            if not f_item:
                continue
            matched_ids = bound_by_fact.get(f_item)
            if matched_ids is None:
                # Tight substring fallback matching (avoid short words like "钥匙" masking distinct facts)
                for bf_key, bf_ids in bound_by_fact.items():
                    if not bf_key:
                        continue
                    shorter = min(len(bf_key), len(f_item))
                    longer = max(len(bf_key), len(f_item))
                    if shorter >= 6 and (shorter / longer) >= 0.6 and (bf_key in f_item or f_item in bf_key):
                        matched_ids = bf_ids
                        break
            if matched_ids is None:
                _add(
                    "warning",
                    "adaptation_gap",
                    "uncovered_fact",
                    [],
                    f"原文关键事实「{f_item}」未绑定到任何镜头，容易拍丢戏。",
                    "在分镜事实绑定中为该事实指定目标镜号。",
                )

    # 7.7 Quoted dialogue coverage from raw_story ($0 static check — strict single-shot match)
    story_quotes = _extract_story_quoted_dialogues(str(project.get("raw_story") or ""))
    if story_quotes and included_shots:
        shot_norms = [_norm_dialogue(str(s.get("dialogue_text") or "")) for s in included_shots]
        missing_quotes = [
            q for q in story_quotes
            if not _is_dialogue_covered(_norm_dialogue(q), shot_norms)
        ]
        if missing_quotes:
            preview = "、".join(f"「{q}」" for q in missing_quotes[:4])
            _add(
                "warning",
                "adaptation_gap",
                "missing_story_dialogue",
                [],
                f"原文中有 {len(missing_quotes)} 句引号对白未落入纳入出片镜头的 dialogue_text：{preview}，字幕与声线绑定会漏掉这些台词。",
                "拆出独立镜头或补填对应镜头的 dialogue_speaker / dialogue_text（单镜仅放一句）。",
            )

    # 8. Unused character/environment assets
    for a in assets:
        kind = str(a.get("kind") or "")
        if kind not in ANCHOR_ASSET_KINDS:
            continue
        key = str(a.get("id") or a.get("name") or "")
        if key and key not in used_asset_keys:
            kind_zh = "角色" if kind == ASSET_KIND_CHARACTER else "场景"
            _add(
                "tip",
                "continuity_break",
                "unused_asset",
                [],
                f"已定义的{kind_zh}「{a.get('name')}」未被任何纳入出片的镜头引用。",
                "确认是否漏绑镜头，或忽略以节省定妆图费用。",
            )

    err_cnt = sum(1 for i in issues if i["severity"] == "error")
    warn_cnt = sum(1 for i in issues if i["severity"] == "warning")
    tip_cnt = sum(1 for i in issues if i["severity"] == "tip")
    score = max(0, min(100, 100 - err_cnt * 20 - warn_cnt * 8 - tip_cnt * 3))

    return {
        "version": AUDIT_VERSION,
        "lexicon_version": lex_version,
        "shots_digest": compute_shots_digest(project),
        "score": score,
        "summary": {
            "included_count": len(included_shots),
            "raw_total_sec": round(raw_total_sec, 3),
            "cut_total_sec": round(cut_total_sec, 3),
            "error_count": err_cnt,
            "warning_count": warn_cnt,
            "tip_count": tip_cnt,
            "music_shots": music_shots,
            "pacing": pacing_info,
        },
        "issues": issues,
    }
