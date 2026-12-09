"""Matching a catalog entry to the company's canonical item list.

Э6 stage `canonical`. Deliberately conservative: an automatic mapping is only
written when the evidence is strong (an alias/name match, or a high lexical
score). Everything in the middle is recorded as a candidate for review, and
anything weak is left alone — a wrong canonical mapping silently corrupts price
history and consumption statistics, which is far more expensive than no mapping.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

AUTO_THRESHOLD = 0.75
REVIEW_THRESHOLD = 0.5


@dataclass
class CanonicalMatch:
    canonical_item_id: str | None
    canonical_name: str | None
    score: float
    decision: str  # "auto" | "review" | "none"


def _py_normalize(text: str | None) -> str:
    if not text:
        return ""
    lowered = text.lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9]+", " ", lowered).strip()


def normalize(text: str | None) -> str:
    if not text:
        return ""
    try:
        import aidocs_fastcore

        return aidocs_fastcore.canonical_normalize(text)
    except ImportError:
        return _py_normalize(text)


def tokens(text: str | None) -> set[str]:
    return {token for token in normalize(text).split() if len(token) > 1}


def _py_score_pair(entry_text: str, canonical_name: str, aliases: list | None) -> float:
    entry_tokens = {token for token in _py_normalize(entry_text).split() if len(token) > 1}
    if not entry_tokens:
        return 0.0
    best = 0.0
    for candidate in [canonical_name, *(aliases or [])]:
        candidate_tokens = {
            token for token in _py_normalize(str(candidate)).split() if len(token) > 1
        }
        if not candidate_tokens:
            continue
        overlap = len(entry_tokens & candidate_tokens)
        if not overlap:
            continue
        # Jaccard-style, but favouring full coverage of the canonical name:
        # "Фреза концевая Ø12 твердосплавная" should match canonical "Фреза
        # концевая" strongly even though the entry carries extra tokens.
        coverage = overlap / len(candidate_tokens)
        jaccard = overlap / len(entry_tokens | candidate_tokens)
        best = max(best, 0.7 * coverage + 0.3 * jaccard)
    return round(min(best, 1.0), 3)


def score_pair(entry_text: str, canonical_name: str, aliases: list | None) -> float:
    try:
        import aidocs_fastcore

        return aidocs_fastcore.canonical_score_pair(
            entry_text or "",
            canonical_name or "",
            [str(a) for a in (aliases or [])],
        )
    except ImportError:
        return _py_score_pair(entry_text, canonical_name, aliases)


def _py_best_match(
    entry_text: str,
    candidates: list[tuple[str, str, list | None]],
) -> CanonicalMatch:
    best = CanonicalMatch(None, None, 0.0, "none")
    for item_id, name, aliases in candidates:
        score = _py_score_pair(entry_text, name, aliases)
        if score > best.score:
            best = CanonicalMatch(item_id, name, score, "none")
    if best.score >= AUTO_THRESHOLD:
        best.decision = "auto"
    elif best.score >= REVIEW_THRESHOLD:
        best.decision = "review"
    else:
        best = CanonicalMatch(None, None, best.score, "none")
    return best


def best_match(
    entry_text: str,
    candidates: list[tuple[str, str, list | None]],
) -> CanonicalMatch:
    """candidates: (canonical_item_id, name, aliases)."""
    try:
        import aidocs_fastcore

        prepared = [
            (str(item_id), str(name), [str(a) for a in (aliases or [])])
            for item_id, name, aliases in candidates
        ]
        item_id, name, score, decision = aidocs_fastcore.canonical_best_match(
            entry_text or "",
            prepared,
            AUTO_THRESHOLD,
            REVIEW_THRESHOLD,
        )
        return CanonicalMatch(item_id, name, score, decision)
    except ImportError:
        return _py_best_match(entry_text, candidates)


def batch_best_match(
    entries: list[str],
    candidates: list[tuple[str, str, list | None]],
) -> list[CanonicalMatch]:
    """Match an entire batch of price-list entries against canonical candidates."""
    try:
        import aidocs_fastcore

        prepared = [
            (str(item_id), str(name), [str(a) for a in (aliases or [])])
            for item_id, name, aliases in candidates
        ]
        raw = aidocs_fastcore.canonical_batch_match(
            [e or "" for e in entries],
            prepared,
            AUTO_THRESHOLD,
            REVIEW_THRESHOLD,
        )
        return [
            CanonicalMatch(item_id, name, score, decision) for item_id, name, score, decision in raw
        ]
    except ImportError:
        return [_py_best_match(e, candidates) for e in entries]
