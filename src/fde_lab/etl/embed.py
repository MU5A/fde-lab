"""A stand-in embedding. **Not a language model.**

The vector side of the store needs vectors, and this lab may not download a model. So a vector
here is a feature-hashed bag of lowercased words and character trigrams, 256 dimensions, scaled to
unit length. Two texts are close when they share words and spellings, not when they mean the same
thing. It is enough to build and test the plumbing a real embedding model also needs (versions,
staleness, deletes, the access filter), and it says nothing about semantic retrieval quality.

Hashing uses BLAKE2b, never Python's `hash`, so a vector does not depend on PYTHONHASHSEED.
`EMBEDDER` names this function. Every stored vector records it, and the reconciliation treats a
vector made by any other embedder as stale, because vectors from two models do not share a space.
"""

from __future__ import annotations

import hashlib
import math
import re
from array import array

EMBEDDER = "hash-ngram-256-v1"
DIMENSIONS = 256
_WORD = re.compile(r"[a-z0-9]+")


def _features(text: str) -> list[str]:
    words = _WORD.findall(text.lower())
    grams = [w[i : i + 3] for w in words for i in range(max(1, len(w) - 2))]
    return [f"w:{w}" for w in words] + [f"g:{g}" for g in grams]


def embed(text: str) -> array:
    vec = array("f", bytes(4 * DIMENSIONS))
    for feature in _features(text):
        h = int.from_bytes(hashlib.blake2b(feature.encode(), digest_size=8).digest(), "big")
        vec[h % DIMENSIONS] += 1.0 if (h >> 32) & 1 else -1.0
    norm = math.sqrt(sum(x * x for x in vec))
    if norm:
        for i in range(DIMENSIONS):
            vec[i] /= norm
    return vec


def to_blob(vec: array) -> bytes:
    return vec.tobytes()


def from_blob(blob: bytes) -> array:
    vec = array("f")
    vec.frombytes(blob)
    return vec


def cosine(a: array, b: array) -> float:
    """Both vectors are unit length or zero, so the dot product is the cosine."""
    return sum(x * y for x, y in zip(a, b, strict=True))
