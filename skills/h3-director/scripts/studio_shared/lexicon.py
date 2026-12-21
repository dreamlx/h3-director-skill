"""Single source of truth for Producer Vernacular -> H3 Visual Grammar lexicon."""
from __future__ import annotations

import copy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from .pricing import DEFAULT_PROFILES_DIR


def _resolve_profiles_dir(profiles_dir: Path | None = None) -> str:
    return str(Path(profiles_dir if profiles_dir is not None else DEFAULT_PROFILES_DIR).resolve())


@lru_cache(maxsize=4)
def _load_director_lexicon_cached(profiles_dir_key: str) -> dict[str, Any]:
    path = Path(profiles_dir_key) / "director_lexicon.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("motifs"), list):
        raise RuntimeError(f"Invalid director_lexicon.yaml at {path}")
    data.setdefault("version", "1.0.0")
    data.setdefault("untranslated_patterns", {})
    return data


def load_director_lexicon(profiles_dir: Path | None = None) -> dict[str, Any]:
    """Load versioned Producer Vernacular -> H3 Visual Grammar lexicon (profiles/director_lexicon.yaml)."""
    return copy.deepcopy(_load_director_lexicon_cached(_resolve_profiles_dir(profiles_dir)))


def query_director_lexicon(
    query: str = "",
    category: str | None = None,
    limit: int = 8,
    profiles_dir: Path | None = None,
    *,
    lexicon: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Search versioned director motifs by keyword/intent/title substring match (zero content censorship)."""
    lex = lexicon if lexicon is not None else load_director_lexicon(profiles_dir)
    all_motifs: list[dict[str, Any]] = list(lex.get("motifs") or [])
    cat_filter = (category or "").strip().lower()
    if cat_filter:
        all_motifs = [m for m in all_motifs if str(m.get("category") or "").lower() == cat_filter]

    q = (query or "").strip().lower()
    cap = max(1, min(50, int(limit or 8)))
    if not q:
        return {
            "version": str(lex.get("version") or "1.0.0"),
            "total_motifs": len(lex.get("motifs") or []),
            "matched_count": len(all_motifs),
            "motifs": copy.deepcopy(all_motifs[:cap]),
        }

    tokens = [tok for tok in q.replace("，", " ").replace(",", " ").replace("、", " ").split() if tok]
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, m in enumerate(all_motifs):
        title = str(m.get("title_zh") or "").lower()
        cat = str(m.get("category") or "").lower()
        kws = [str(k).lower() for k in (m.get("keywords") or [])]
        intents = " ".join(str(x).lower() for x in (m.get("producer_intents") or []))
        anti = " ".join(str(x).lower() for x in (m.get("anti_patterns") or []))
        proxies = " ".join(str(x).lower() for x in (m.get("visual_proxies") or []))
        blob = " ".join([title, cat, " ".join(kws), intents, anti, proxies])
        score = 0
        if q in title or any(q == k for k in kws):
            score += 10
        if q in blob:
            score += 5
        for tok in tokens:
            if any(tok in k or k in tok for k in kws):
                score += 4
            if tok in title:
                score += 3
            if tok in intents or tok in anti:
                score += 2
            elif tok in proxies:
                score += 1
        if score > 0:
            scored.append((score, -idx, m))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return {
        "version": str(lex.get("version") or "1.0.0"),
        "total_motifs": len(lex.get("motifs") or []),
        "matched_count": len(scored),
        "motifs": copy.deepcopy([item[2] for item in scored[:cap]]),
    }


def clear_lexicon_cache() -> None:
    _load_director_lexicon_cached.cache_clear()
