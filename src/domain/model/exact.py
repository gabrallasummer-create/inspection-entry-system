"""L1 exact recognition: alias lookup first, then anchored regex patterns.

Every hit is returned as its own candidate. When different ``model_id`` values are
hit the recognizer does **not** pick a winner; routing turns that into
``PENDING_MODEL`` (multi-hit).

Pure logic: no IO, no configuration, no clock.
"""

import re
from dataclasses import dataclass

from src.domain.model.normalize import (
    NormalizedText,
    normalize_canonical,
    normalize_loose,
    normalize_report,
)
from src.domain.model.types import (
    CandidateSource,
    ModelCandidate,
    ModelCatalog,
    ModelCatalogEntry,
)

EXACT_SCORE = 1.0
ENABLED_STATUS = "enabled"


@dataclass(frozen=True, slots=True)
class ExactRecognizer:
    """Level-1 recognizer over the immutable catalog snapshot."""

    fold_ambiguous_chars: bool = False

    def recognize(self, text: str, catalog: ModelCatalog) -> tuple[ModelCandidate, ...]:
        """Return every hit, one candidate per ``model_id``.

        Several sources may point at the same model (its code, several aliases, a
        rule); they collapse into one candidate so a duplicate source can never look
        like an ambiguous margin. Different ``model_id`` values are all kept.
        """
        normalized = normalize_report(text, fold=self.fold_ambiguous_chars)
        candidates = self._match_aliases(catalog, text, normalized)
        seen = {item.model_id for item in candidates if item.model_id is not None}
        candidates.extend(self._match_patterns(catalog, text, normalized, seen))
        return tuple(candidates)

    def _alias_index(
        self, catalog: ModelCatalog
    ) -> tuple[dict[str, tuple[ModelCatalogEntry, ...]], dict[str, tuple[ModelCatalogEntry, ...]]]:
        """Two separate indices.

        * ``canonical_index`` maps the kept-separator (canonical) form of every code /
          alias to its entries — only a hit here is identity-confirming;
        * ``loose_index`` maps the separator-stripped form — a hit here is *not*
          identity-confirming, because a separator-less input can match a catalog
          entry that was typed with separators (e.g. ``SYNTHETICABC100`` vs
          ``SYNTHETIC-ABC100``); collapsing the two indices would let a loose match
          masquerade as a canonical one.
        """
        canonical_index: dict[str, list[ModelCatalogEntry]] = {}
        loose_index: dict[str, list[ModelCatalogEntry]] = {}
        for entry in catalog.entries:
            if entry.status != ENABLED_STATUS:
                continue
            for key in (entry.model_code, *entry.aliases):
                canonical_key = normalize_canonical(key)
                loose_key = normalize_loose(key)
                for index, index_key in (
                    (canonical_index, canonical_key),
                    (loose_index, loose_key),
                ):
                    bucket = index.setdefault(index_key, [])
                    if entry not in bucket:
                        bucket.append(entry)
        return (
            {key: tuple(value) for key, value in canonical_index.items()},
            {key: tuple(value) for key, value in loose_index.items()},
        )

    def _match_aliases(
        self,
        catalog: ModelCatalog,
        raw_text: str,
        normalized: NormalizedText,
    ) -> list[ModelCandidate]:
        canonical_index, loose_index = self._alias_index(catalog)
        found: list[ModelCandidate] = []
        seen: set[str] = set()
        # Canonical channel: the input's kept-separator form equals the entry's
        # canonical form — this IS identity-confirming.
        for entry in canonical_index.get(normalized.canonical, ()):
            if entry.model_id in seen:
                continue
            seen.add(entry.model_id)
            found.append(
                ModelCandidate(
                    model_id=entry.model_id,
                    matched_model_id=entry.model_id,
                    model_code=entry.model_code,
                    score=EXACT_SCORE,
                    source=CandidateSource.ALIAS,
                    confirmed=True,
                    evidence=(
                        f"L1 alias[canonical] raw={raw_text!r} -> "
                        f"model_code={entry.model_code!r} model_id={entry.model_id!r}"
                    ),
                )
            )
        # Loose channel: separator-stripped match — NOT identity-confirming.
        for entry in loose_index.get(normalized.loose, ()):
            if entry.model_id in seen:
                continue
            seen.add(entry.model_id)
            found.append(
                ModelCandidate(
                    model_id=entry.model_id,
                    matched_model_id=entry.model_id,
                    model_code=entry.model_code,
                    score=EXACT_SCORE,
                    source=CandidateSource.ALIAS,
                    confirmed=False,
                    evidence=(
                        f"L1 alias[loose] raw={raw_text!r} -> "
                        f"model_code={entry.model_code!r} model_id={entry.model_id!r}"
                    ),
                )
            )
        return found

    def _match_patterns(
        self,
        catalog: ModelCatalog,
        raw_text: str,
        normalized: NormalizedText,
        seen: set[str],
    ) -> list[ModelCandidate]:
        """Anchored regex hits; the model code is filled in so verification still works."""
        codes = {entry.model_id: entry.model_code for entry in catalog.entries}
        found: list[ModelCandidate] = []
        for rule in catalog.patterns:
            if rule.model_id in seen:
                continue
            for channel, value in (
                ("canonical", normalized.canonical),
                ("loose", normalized.loose),
            ):
                if not _fullmatch(rule.pattern, value):
                    continue
                seen.add(rule.model_id)
                found.append(
                    ModelCandidate(
                        model_id=rule.model_id,
                        matched_model_id=rule.model_id,
                        model_code=codes.get(rule.model_id),
                        score=EXACT_SCORE,
                        source=CandidateSource.PATTERN,
                        # A regex pattern is not identity-confirming unless a future
                        # explicit authorization field marks it so (see ADR 0002 §3.1).
                        confirmed=False,
                        evidence=(
                            f"L1 pattern[{channel}] raw={raw_text!r} -> "
                            f"model_id={rule.model_id!r} kind={rule.kind!r} "
                            f"priority={rule.priority} pattern={rule.pattern!r}"
                        ),
                    )
                )
        return found


def _fullmatch(pattern: str, value: str) -> bool:
    """Compile-safe ``re.fullmatch``; an invalid pattern simply never matches."""
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:
        return False
