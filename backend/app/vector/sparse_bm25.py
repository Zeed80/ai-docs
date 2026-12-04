"""Deterministic zero-GPU BM25 sparse vector encoding for Qdrant hybrid search."""

from __future__ import annotations

import re
import zlib
from collections import Counter

from qdrant_client.models import SparseVector

_WORD_RE = re.compile(r"[0-9a-zа-яё]+")
_COMPOUND_RE = re.compile(r"[0-9a-zа-яё]+(?:[-./xх×][0-9a-zа-яё]+)+")
_PREFIXED_DIGIT_RE = re.compile(r"(?<![0-9a-zа-яё])[døм]\s*([0-9])(?![0-9])")

_CYR_LOOKALIKES = "аеорсухкмнотв"
_LAT_HOMOGLYPHS = "aeopcyxkmhotb"
_CYR_LOOKALIKE_SET = frozenset(_CYR_LOOKALIKES)
_CYR_TO_LAT = str.maketrans(_CYR_LOOKALIKES, _LAT_HOMOGLYPHS)


def _tokenize_bm25(text: str) -> list[str]:
    lowered = text.lower()
    base_tokens: list[str] = [w for w in _WORD_RE.findall(lowered) if len(w) >= 2]

    for compound in _COMPOUND_RE.findall(lowered):
        if not _WORD_RE.fullmatch(compound):
            base_tokens.append(compound)

    for digit in _PREFIXED_DIGIT_RE.findall(lowered):
        base_tokens.append(digit)

    tokens: list[str] = []
    for tok in base_tokens:
        tokens.append(tok)
        if any(ch.isdigit() for ch in tok) and any(ch in _CYR_LOOKALIKE_SET for ch in tok):
            normalized = tok.translate(_CYR_TO_LAT)
            if normalized != tok:
                tokens.append(normalized)
    return tokens


def _token_index(token: str) -> int:
    idx = zlib.crc32(token.encode("utf-8")) & 0x7FFFFFFF
    return idx if idx > 0 else 1


def encode_sparse_bm25(
    text: str | None,
    *,
    k1: float = 1.2,
    b: float = 0.75,
    avgdl: float = 48.0,
) -> SparseVector | None:
    """Encode text into a deterministic BM25 TF-saturated Qdrant SparseVector.

    Server-side IDF weighting is applied by Qdrant via ``Modifier.IDF``.
    """
    if not text or not text.strip():
        return None

    tokens = _tokenize_bm25(text)
    if not tokens:
        return None

    dl = len(tokens)
    safe_avgdl = avgdl if avgdl > 0 else 48.0
    length_norm = k1 * (1.0 - b + b * dl / safe_avgdl)

    counts = Counter(_token_index(tok) for tok in tokens)
    indices = sorted(counts.keys())
    values = [(tf * (k1 + 1.0)) / (tf + length_norm) for tf in (counts[idx] for idx in indices)]
    return SparseVector(indices=indices, values=values)
