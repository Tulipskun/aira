"""An in-process vector index, so a room that remembers a lot still answers quickly.

Embeddings used to be read from SQLite as JSON and compared one row at a time: at twenty thousand
memories a single recall took nearly six seconds. The vectors now live in memory as packed floats,
and a 64-bit signature of each vector decides which rows are worth comparing exactly.

Small rooms are unaffected: below EXACT_SCAN_LIMIT every row is compared, so the answer is the same
as a full scan.
"""
from __future__ import annotations

import math
import operator
from array import array

EXACT_SCAN_LIMIT = 4096          # below this, compare everything and stay exact
CANDIDATE_LIMIT = 128            # above it, compare this many rows closest by signature
SIGNATURE_BITS = 64


def _sampled_dimensions(dimensions: int) -> list[int]:
    """Where the signature looks: the same places for the same size, on every run."""
    step = max(1, dimensions // SIGNATURE_BITS)
    return [(index * step) % dimensions for index in range(SIGNATURE_BITS)]


def _signature(vector: array, positions: list[int]) -> int:
    bits = 0
    for position, index in enumerate(positions):
        if vector[index] > 0:
            bits |= 1 << position
    return bits


def cosine(left: array, right: array) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(map(operator.mul, left, right))
    left_norm = sum(map(operator.mul, left, left))
    right_norm = sum(map(operator.mul, right, right))
    if not left_norm or not right_norm:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


class VectorIndex:
    """Vectors, their norms, their signatures and whatever else the caller wants back."""

    def __init__(self) -> None:
        self._ids: list[str] = []
        self._vectors: list[array] = []
        self._norms: list[float] = []
        self._signatures: list[int] = []
        self._payloads: list[dict] = []
        self._row_of: dict[str, int] = {}
        self._positions: list[int] = []
        self._dimensions = 0
        # row lists per (facet, value), so a filtered recall never walks the whole index
        self._facets: dict[str, dict[str, list[int]]] = {}

    def __len__(self) -> int:
        return len(self._ids)

    def clear(self) -> None:
        self._ids.clear()
        self._vectors.clear()
        self._norms.clear()
        self._signatures.clear()
        self._payloads.clear()
        self._row_of.clear()
        self._facets.clear()

    def add(self, ident: str, vector: list[float] | array, payload: dict,
            facets: dict[str, str] | None = None) -> None:
        packed = array("f", vector)
        if len(packed) != self._dimensions:
            self._dimensions = len(packed)
            self._positions = _sampled_dimensions(self._dimensions)
            self._signatures = [0] * len(self._signatures)
        norm = math.sqrt(sum(map(operator.mul, packed, packed)))
        if ident in self._row_of:
            row = self._row_of[ident]
            self._vectors[row] = packed
            self._norms[row] = norm
            self._signatures[row] = _signature(packed, self._positions)
            self._payloads[row] = payload
            return
        self._row_of[ident] = len(self._ids)
        self._ids.append(ident)
        self._vectors.append(packed)
        self._norms.append(norm)
        self._signatures.append(_signature(packed, self._positions))
        self._payloads.append(payload)
        for name, value in (facets or {}).items():
            self._facets.setdefault(name, {}).setdefault(str(value), []).append(
                self._row_of[ident])

    def search(self, query: list[float], predicate=None,
               facets: dict[str, str] | None = None) -> list[tuple[float, str, dict]]:
        """Scored matches, best first. ``predicate(payload)`` narrows the set before scoring."""
        packed = array("f", query)
        size = len(packed)
        if size != self._dimensions:
            return []
        query_norm = math.sqrt(sum(map(operator.mul, packed, packed)))
        if not query_norm:
            return []
        rows = None
        for name, value in (facets or {}).items():
            matching = set(self._facets.get(name, {}).get(str(value), ()))
            rows = matching if rows is None else (rows & matching)
            if not rows:
                return []
        if predicate is not None:
            if rows is None:
                rows = [row for row, payload in enumerate(self._payloads) if predicate(payload)]
            else:
                rows = [row for row in rows if predicate(self._payloads[row])]
        elif rows is None:
            rows = range(len(self._ids))
        if rows is None or len(rows) == 0:
            return []
        if len(rows) > EXACT_SCAN_LIMIT:
            query_bits = _signature(packed, self._positions)
            signatures = self._signatures
            rows = sorted(rows, key=lambda row: bin(signatures[row] ^ query_bits).count("1")
                          )[:CANDIDATE_LIMIT]
        vectors, norms, ids, payloads = self._vectors, self._norms, self._ids, self._payloads
        results = []
        for row in rows:
            dot = sum(map(operator.mul, packed, vectors[row]))
            results.append((dot / (norms[row] * query_norm), ids[row], payloads[row]))
        results.sort(key=lambda item: item[0], reverse=True)
        return results
