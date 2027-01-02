"""改拍计划与影响确认（整镜重做）. Pure projections of a shot and its preflight snapshot."""

import math
import re

_TIME = re.compile(r"(?<![\d.])(-?\d+(?:\.\d+)?)\s*s?\s*[-–—]\s*(-?\d+(?:\.\d+)?)\s*s\s*[:：]", re.I)
_SLOT = re.compile(r"<(?:Picture|Video|Audio)\s+\d+>", re.I)
_EPS = 1e-6


def parse_action_beats(action_en):
    text = action_en or ""
    markers = list(_TIME.finditer(text))
    result = []
    for i, match in enumerate(markers):
        stop = markers[i + 1].start() if i + 1 < len(markers) else len(text)
        action = text[match.end() : stop].strip(" ;；\n\t")
        window = [float(n) if math.isfinite(float(n)) else n for n in match.groups()]
        result.append(
            dict(
                beat_id=f"beat_{i + 1}",
                target_window_sec=window,
                change="unchanged",
                summary_zh="",
                action_en=action,
            )
        )
    return result


def _beat_diff(base, candidate):
    before = parse_action_beats(base.get("action_en"))
    after = parse_action_beats(candidate.get("action_en"))
    for i, beat in enumerate(after):
        if i >= len(before):
            beat["change"] = "added"
        elif beat != before[i]:
            beat["change"] = "modified"
    return after + [dict(b, change="removed") for b in before[len(after) :]]


def render_beats_action_en(beats):
    parts = []
    for beat in beats:
        if beat.get("change") == "removed":
            continue
        start, end = beat["target_window_sec"]
        body = (beat.get("action_en") or "").strip()
        body = re.sub(r"^[;；\s]+|[;；\s]+$", "", body)
        while marker := _TIME.match(body):
            body = re.sub(r"^[;；\s]+", "", body[marker.end():])
        if body:
            parts.append(f"{float(start):g}-{float(end):g}s: {body}")
    return "; ".join(parts)


def validate_beats(beats, duration, *, complete=True):
    conflicts = []

    def block(code, zh, en, beat_id=None, end=None, limit=None):
        item = dict(code=code, blocking=True, message_zh=zh, message_en=en)
        if beat_id is not None:
            item["beat_id"] = beat_id
        if limit is not None:
            item.update(
                actual_end_sec=end,
                max_duration_sec=limit,
                overflow_sec=max(0, end - limit),
            )
        conflicts.append(item)

    if duration > 15:
        block(
            "duration_exceeds_limit",
            "单镜超过 15 秒",
            "Shot exceeds 15s",
            end=duration,
            limit=15,
        )
    elif duration < 4:
        block("duration_below_limit", "单镜不足 4 秒", "Shot shorter than 4s")
    previous = None
    seen = set()
    for beat in beats:
        bid = beat.get("beat_id")
        change = beat.get("change")
        if (
            not isinstance(bid, str)
            or not bid.strip()
            or bid in seen
            or change not in ("unchanged", "modified", "added", "removed")
            or not all(isinstance(beat.get(k), str) for k in ("summary_zh", "action_en"))
        ):
            block(
                "beat_invalid_fields",
                "节拍字段无效或编号重复",
                "Invalid beat fields or duplicate ID",
                bid,
            )
        else:
            seen.add(bid)
        if change == "removed":
            continue
        w = beat.get("target_window_sec")
        if (
            not isinstance(w, list)
            or len(w) != 2
            or not all(type(n) in (float, int) and abs(n) < math.inf for n in w)
            or not 0 <= w[0] < w[1]
        ):
            block("beat_invalid_window", "节拍时间区间无效", "Invalid beat window", bid)
            continue
        start, end = w
        if end > 15:
            block(
                "beat_exceeds_max_duration",
                f"节拍结束于 {end}s，超过 15s",
                f"Beat ends at {end}s beyond 15s",
                bid,
                end,
                15,
            )
        elif end > duration:
            block(
                "beat_exceeds_duration",
                "节拍超出镜头时长",
                "Beat exceeds shot duration",
                bid,
                end,
                duration,
            )
        if previous is not None and start < previous - _EPS:
            block(
                "beat_overlap",
                "节拍重叠或逆序",
                "Overlapping or out-of-order beats",
                bid,
            )
        previous = end
    if complete and previous is not None and previous < duration - _EPS:
        block(
            "duration_mismatch",
            "最后一拍未到镜头结束",
            "Last beat ends before shot duration",
            end=previous,
            limit=duration,
        )
    return conflicts


def resolutions():
    return [
        dict(
            id=key,
            label_zh=zh,
            label_en=en,
            paid_generations=count,
            manual_required=count == 2,
        )
        for key, zh, en, count in (
            (
                "compress_earlier_beats",
                "压缩前段节拍保持单镜",
                "Compress earlier beats",
                1,
            ),
            (
                "reduce_delay",
                "减小延后量，保持总长 ≤15s",
                "Reduce delay to fit within 15s",
                1,
            ),
            (
                "split_two_shots_manual",
                "手动 shot add 拆成两镜并用尾帧接续，需 2 次独立付费生成",
                "Use shot add manually and connect via last frame. Requires 2 independent paid runs.",
                2,
            ),
        )
    ]


def references(shot):
    for key in (
        "asset_ids",
        "video_asset_ids",
        "first_frame_asset_id",
        "last_frame_asset_id",
        "audio_asset_id",
    ):
        values = shot.get(key)
        for aid in values if isinstance(values, list) else [values]:
            if aid:
                yield key, aid


def downstream_warnings(project, shot_id, assets):
    runs = {r["id"] for r in project["runs"] if r["shot_id"] == shot_id}
    warnings = []
    for other in project["shots"]:
        if other["id"] == shot_id:
            continue
        for field, aid in references(other):
            a = assets.get(aid, {})
            if a.get("source_run_id") in runs:
                warnings.append(
                    dict(
                        shot_id=other["id"],
                        shot_index=other["shot_index"],
                        title_zh=other["title_zh"],
                        ref_field=field,
                        asset_id=aid,
                        source_run_id=a["source_run_id"],
                        source_frame_kind=a.get("source_frame_kind"),
                        reason_zh="仍引用本镜旧成片，选用新成片后请手动检查接续。",
                        reason_en="References a previous take. Check continuity manually after switching takes.",
                    )
                )
    return warnings


def material_bindings(shot, pictures, videos, audios, subject_tags):
    """Keep missing files visible, but assign slots only from the compiler's ready lists."""
    bindings = []
    tags = iter(subject_tags)
    for kind, refs in (("Picture", pictures), ("Video", videos), ("Audio", audios)):
        for ref in refs:
            index = ref[kind.lower() + "_index"]
            bindings.append(
                dict(
                    asset_id=ref["asset_id"],
                    role=ref["role"],
                    device_slot=f"<{kind} {index}>",
                    subject_tag=next(tags) if kind == "Picture" and shot["mode"] == "r2v" else None,
                )
            )
    roles = {
        "r2v": {
            "asset_ids": "reference_image",
            "video_asset_ids": "reference_video",
            "audio_asset_id": "reference_audio",
        },
        "i2v": {"first_frame_asset_id": "first_frame", "last_frame_asset_id": "last_frame"},
    }.get(shot["mode"], {})
    ready = {(b["asset_id"], b["role"]) for b in bindings}
    for field, aid in dict.fromkeys(references(shot)):
        role = roles.get(field)
        if role and (aid, role) not in ready:
            bindings.append(dict(asset_id=aid, role=role, device_slot=None, subject_tag=None))
    return bindings


def _inventory(shot, assets, bindings):
    """Only preflight-ready bindings get ordinals. Target windows are notes, never masks."""
    start, end = shot.get("trim_start_sec") or 0, shot.get("trim_end_sec")
    cut = [start, end if end is not None else shot["duration"]] if start or end is not None else None
    rows = {}
    for binding in bindings:
        aid = binding["asset_id"]
        a = assets.get(aid, {})
        row = dict(
            binding,
            name=a.get("name"),
            kind=a.get("kind"),
            media_digest=a.get("media_digest"),
            image_run_id=a.get("current_image_run_id") or a.get("source_run_id"),
            source_trim_sec=a.get("source_trim_sec"),
            target_active_window_sec=a.get("target_active_window_sec"),
            final_cut_window_sec=cut,
        )
        rows[aid, binding["role"]] = row
    return rows


def material_diff(old, new):
    materials, diff = [], []
    for key in dict.fromkeys([*new, *old]):
        before, after = old.get(key), new.get(key)
        if not before:
            status = "add"
        elif not after:
            status = "remove"
        elif before["device_slot"] != after["device_slot"]:
            status = "reordered"
        elif any(
            before[k] != after[k]
            for k in (
                "source_trim_sec",
                "target_active_window_sec",
                "final_cut_window_sec",
            )
        ):
            status = "window_shifted"
        else:
            status = "keep"
        if status in ("add", "remove", "reordered"):
            diff.append(
                dict(
                    asset_id=key[0],
                    old_slot=(before or {}).get("device_slot"),
                    new_slot=(after or {}).get("device_slot"),
                )
            )
        materials.append(
            dict(
                after or before,
                diff_status=status,
                **({} if after else dict(device_slot=None, subject_tag=None)),
            )
        )
    return materials, diff


def _item(key, zh, en, dzh, den, **extra):
    return dict(id=key, label_zh=zh, label_en=en, detail_zh=dzh, detail_en=den, **extra)


def _guarantees(shot, locked, conflicts, no_music):
    active = shot.get("active_run_id")
    hard = [
        _item(
            "media_digest",
            "保留素材版本",
            "Retained media",
            "本次修改不改写已列素材摘要",
            "This edit preserves the listed digests",
            asset_digests=locked,
        ),
        _item(
            "duration",
            "时长校验",
            "Duration check",
            "时间冲突，禁止保存" if conflicts else "时长符合 4–15s",
            "Blocked by timing conflicts" if conflicts else "Duration within 4–15s",
            valid=not conflicts,
        ),
        _item(
            "active_run_id",
            "保留旧选片",
            "Keep selected take",
            "保存不会更换或清空 active_run_id",
            "Saving preserves active_run_id",
            active_run_id=active,
        ),
    ]
    best = [
        _item(
            "timing",
            "节拍时间",
            "Beat timing",
            "Ref2VA 15s 实出可能偏移 ±1–2s",
            "Ref2VA 15s output may drift ±1–2s",
        )
    ]
    if no_music:
        hard.append(
            _item(
                "no_music",
                "无配乐指令",
                "No music instruction",
                'music_en == ""，已编译无配乐条款',
                'music_en == "" and a no-music instruction was compiled',
            )
        )
        best.append(
            _item(
                "music_bleed",
                "无乐音",
                "Music suppression",
                "音视频联合生成偶有微弱乐音渗入",
                "Joint generation may introduce faint music",
            )
        )
    return dict(
        guaranteed=hard,
        best_effort=best,
        unsupported=[
            _item(
                "full_shot",
                "整镜重做",
                "Full-shot redo",
                "不支持冻结前半段只重算后半段",
                "Cannot freeze the first half and regenerate only the second half",
                redo_scope="full_shot",
            ),
            _item(
                "camera_replay",
                "旧运镜复刻",
                "Camera replay",
                "不支持像素级复刻旧运镜",
                "Pixel-exact camera replay is unsupported",
            ),
        ],
    )


def build_retake_plan(
    project,
    base,
    shot,
    preflight,
    *,
    base_assets,
    old_bindings,
    bindings,
    no_music,
    beats=None,
    raw_prompt_text=None,
):
    assets = {a["id"]: a for a in project["assets"]}
    original = {a["id"]: a for a in base_assets}
    old = _inventory(base, original, old_bindings)
    new = _inventory(shot, assets, bindings)
    materials, diff = material_diff(old, new)
    ids = {aid for s in (base, shot) for _, aid in references(s)}
    digests = {
        aid: original[aid]["media_digest"] for aid in sorted(ids) if original.get(aid, {}).get("media_digest")
    }
    locked = {
        aid: digests[aid]
        for aid, role in new
        if (aid, role) in old and aid in digests and new[aid, role]["media_digest"] == digests[aid]
    }
    slots = list(
        dict.fromkeys(_SLOT.findall((raw_prompt_text or "") + " " + (shot.get("prompt_override_en") or "")))
    )
    warnings = []
    if diff and (slots or preflight["raw_prompt_mode"]):
        warnings.append(
            dict(
                code="raw_prompt_ordinal_shifted",
                severity="high",
                referenced_slots=slots,
                slot_mapping_diff=diff,
                message_zh="素材顺序或绑定已变，手写编号可能指向错误素材，请逐项核对。",
                message_en="Bindings changed. Verify handwritten reference numbers before generating.",
            )
        )
    if beats is None:
        # Legacy prose may time only part of the shot.
        beats = _beat_diff(base, shot)
        conflicts = validate_beats(beats, shot["duration"], complete=False)
    else:
        conflicts = validate_beats(beats, shot["duration"])
    impact = dict(
        redo_scope="full_shot",
        estimated_cost_usd=preflight["estimated_cost_usd"],
        prehold_cost_usd=preflight["prehold_cost_usd"],
        downstream_stale_warnings=downstream_warnings(project, shot["id"], assets),
    )
    return dict(
        redo_scope="full_shot",
        base_updated_at=base["updated_at"],
        base_asset_digests=digests,
        beats=beats,
        time_conflicts=conflicts,
        resolutions=resolutions() if conflicts else [],
        materials=materials,
        warnings=warnings,
        guarantees=_guarantees(shot, locked, conflicts, no_music),
        impact_and_cost=impact,
    )
