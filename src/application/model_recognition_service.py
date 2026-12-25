"""Application layer for model recognition.

This is the **only** place that reads configuration thresholds and touches the
database session. The domain receives an immutable :class:`ModelCatalog` snapshot and
numeric thresholds only. The service never writes master data and never creates a
model: it produces candidates and a routing decision.

Layering rules enforced here (M2 rework):

* L1 multi-hit (several distinct ``model_id``) suspends **immediately** — L2/L3 are
  never allowed to override it;
* L2 runs only when L1 produced no usable candidate, and L3 (mock) only when L2 is
  too weak to auto-accept (best score ``< auto_accept``);
* an unusable candidate is **marked** (``model_id=None`` + ``invalid_reason``), never
  filtered out, so the resolution always carries the full evidence.

Out of scope for M2 (belongs to M3/M4): persisting ``model_id`` / ``confirmed_by``
on the detection record and feeding the judgment engine.
"""

from dataclasses import dataclass, field, replace
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import Settings
from src.domain.model.catalog import select_effective
from src.domain.model.exact import ExactRecognizer
from src.domain.model.fuzzy import FuzzyRecognizer
from src.domain.model.normalize import NormalizedText, normalize_canonical, normalize_report
from src.domain.model.protocols import ModelExtractor, ModelRecognizer, build_match
from src.domain.model.routing import is_multi_hit, route
from src.domain.model.types import (
    INVALID_AMBIGUOUS_VERSIONS,
    INVALID_BELOW_REVIEW,
    INVALID_DISABLED,
    INVALID_NOT_BETTER_THAN_L2,
    INVALID_NOT_EFFECTIVE_FOR_DATE,
    INVALID_UNRESOLVED_MODEL,
    ModelCandidate,
    ModelCatalog,
    ModelCatalogEntry,
    ModelPatternRule,
    RecognitionLevel,
    RecognitionPolicy,
    Resolution,
)
from src.infrastructure.db.model_tables import ModelAlias, ModelMaster, ModelPattern

ENABLED_STATUS = "enabled"


def build_policy(settings: Settings) -> RecognitionPolicy:
    """Translate validated settings into the frozen policy the domain consumes."""
    return RecognitionPolicy(
        auto_accept=settings.model_confidence_auto_accept,
        review=settings.model_confidence_review,
        ambiguity_margin=settings.model_ambiguity_margin,
    )


def load_catalog(session: Session) -> ModelCatalog:
    """Assemble an immutable snapshot from the master, alias and pattern tables."""
    masters = tuple(
        session.scalars(select(ModelMaster).order_by(ModelMaster.model_code, ModelMaster.id)).all()
    )
    aliases = tuple(session.scalars(select(ModelAlias).order_by(ModelAlias.alias)).all())
    patterns = tuple(
        session.scalars(select(ModelPattern).order_by(ModelPattern.priority, ModelPattern.id)).all()
    )

    grouped: dict[str, list[str]] = {}
    for alias in aliases:
        grouped.setdefault(alias.model_id, []).append(alias.alias)

    entries = tuple(
        ModelCatalogEntry(
            model_id=row.id,
            model_code=row.model_code,
            status=row.status,
            effective_from=row.effective_from,
            effective_to=row.effective_to,
            aliases=tuple(sorted(grouped.get(row.id, ()))),
        )
        for row in masters
    )
    rules = tuple(
        ModelPatternRule(
            model_id=row.model_id,
            pattern=row.pattern,
            priority=row.priority,
            kind=row.kind,
        )
        for row in patterns
    )
    return ModelCatalog(entries=entries, patterns=rules)


@dataclass(frozen=True, slots=True)
class ModelRecognitionService:
    """Drives L1 -> L2 -> (optional L3 mock) and routes the result."""

    policy: RecognitionPolicy
    catalog: ModelCatalog
    extractor: ModelExtractor | None = None
    exact: ModelRecognizer = field(default_factory=ExactRecognizer)
    fuzzy: ModelRecognizer = field(default_factory=FuzzyRecognizer)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        catalog: ModelCatalog,
        extractor: ModelExtractor | None = None,
    ) -> "ModelRecognitionService":
        """Build a service from validated settings plus an already loaded snapshot."""
        return cls(policy=build_policy(settings), catalog=catalog, extractor=extractor)

    def resolve(self, raw_text: str, detection_date: date | None = None) -> Resolution:
        """Resolve one detected model text; never writes and never guesses."""
        normalized = normalize_report(raw_text)

        level = RecognitionLevel.L1
        level_one = self._verify(self.exact.recognize(raw_text, self.catalog), detection_date)
        # Multi-hit is judged on the identities the recognizer actually matched, so a
        # disabled / not-yet-effective second model still suspends the record instead of
        # being dropped and leaving one "obvious" model to auto-accept.
        if is_multi_hit(level_one) or any(item.is_valid for item in level_one):
            # A multi-hit suspends at once; a usable L1 hit is never overridden by L2/L3.
            return self._route(level_one, level, raw_text, normalized)

        # L1 had nothing usable -> L2; the L1 findings stay in the result for audit.
        level = RecognitionLevel.L2
        candidates = self._verify(self.fuzzy.recognize(raw_text, self.catalog), detection_date)
        best = _best_score(candidates)
        if best is None or best < self.policy.auto_accept:
            candidates, level = self._try_level_three(candidates, best, raw_text, detection_date)
        return self._route(candidates, level, raw_text, normalized, extra=level_one)

    def _try_level_three(
        self,
        candidates: tuple[ModelCandidate, ...],
        best_l2: float | None,
        raw_text: str,
        detection_date: date | None,
    ) -> tuple[tuple[ModelCandidate, ...], RecognitionLevel]:
        """Call the L3 mock only when L2 was too weak to auto-accept.

        The mock result is adopted only when it beats the L2 best score; otherwise it
        is kept as an invalid candidate so the evidence survives.
        """
        if self.extractor is None:
            return candidates, RecognitionLevel.L2
        level_three = self._verify(self.extractor.extract(raw_text), detection_date)
        if not level_three:
            return candidates, RecognitionLevel.L2
        best_l3 = _best_score(level_three)
        if best_l3 is None or best_l3 < self.policy.review:
            return candidates + _reject(level_three, INVALID_BELOW_REVIEW), RecognitionLevel.L2
        if best_l2 is not None and best_l3 <= best_l2:
            rejected = _reject(level_three, INVALID_NOT_BETTER_THAN_L2)
            return candidates + rejected, RecognitionLevel.L2
        return level_three + candidates, RecognitionLevel.L3

    def _route(
        self,
        candidates: tuple[ModelCandidate, ...],
        level: RecognitionLevel,
        raw_text: str,
        normalized: NormalizedText,
        extra: tuple[ModelCandidate, ...] = (),
    ) -> Resolution:
        """Build the match from this layer, but report every candidate we ever saw.

        The resolution is produced by ``route()`` and returned unchanged, so the
        ``selected_model_id`` / ``effective_confidence`` it carries are always the ones
        routing adopted (never ``match.confidence``, which can come from a rejected
        candidate). Callers must consume ``selected_*``.
        """
        reported = candidates + tuple(item for item in extra if item not in candidates)
        # Decide on this layer, or on the previous one when this layer found nothing;
        # every candidate we ever saw is still reported.
        match = build_match(candidates or extra, level)
        return route(
            match,
            self.policy,
            raw_text=raw_text,
            normalized=normalized.canonical,
            all_candidates=reported,
        )

    def _verify(
        self,
        candidates: tuple[ModelCandidate, ...],
        detection_date: date | None,
    ) -> tuple[ModelCandidate, ...]:
        """Mark unusable candidates instead of dropping them.

        A candidate that cannot be tied to one enabled model version effective on the
        detection date keeps its score, its evidence and its ``matched_model_id``, and
        gains an ``invalid_reason``; only ``model_id`` is cleared. Keeping the matched
        identity is what lets the router still see "two models were hit".
        """
        return tuple(
            item
            if (reason := self._invalid_reason(item, detection_date)) is None
            else replace(item, model_id=None, invalid_reason=reason)
            for item in candidates
        )

    def _invalid_reason(
        self,
        candidate: ModelCandidate,
        detection_date: date | None,
    ) -> str | None:
        """Return ``None`` when the candidate is usable, otherwise the rejection reason."""
        if candidate.model_code is None:
            return INVALID_UNRESOLVED_MODEL
        usable = select_effective(self.catalog, candidate.model_code, detection_date)
        if not usable:
            return self._rejection_without_effective_version(candidate, detection_date)
        if len(usable) >= 2:
            return INVALID_AMBIGUOUS_VERSIONS
        entry = usable[0]
        if candidate.model_id is not None and entry.model_id != candidate.model_id:
            return INVALID_NOT_EFFECTIVE_FOR_DATE
        return None

    def _rejection_without_effective_version(
        self,
        candidate: ModelCandidate,
        detection_date: date | None,
    ) -> str:
        known = [
            entry
            for entry in self.catalog.entries
            if _same_code(entry.model_code, candidate.model_code)
        ]
        if not known:
            return INVALID_UNRESOLVED_MODEL
        if all(entry.status != ENABLED_STATUS for entry in known):
            return INVALID_DISABLED
        # Enabled versions exist, so the only possible cause is the detection date.
        return INVALID_NOT_EFFECTIVE_FOR_DATE


def _same_code(left: str, right: str | None) -> bool:
    """Compare two model codes on their normalised form; ``None`` never matches."""
    return right is not None and normalize_canonical(left) == normalize_canonical(right)


def _reject(candidates: tuple[ModelCandidate, ...], reason: str) -> tuple[ModelCandidate, ...]:
    """Turn candidates into invalid ones: no model id, but score and evidence intact.

    A candidate that is already invalid keeps its original (more precise) reason.
    """
    return tuple(
        replace(item, model_id=None, invalid_reason=item.invalid_reason or reason)
        for item in candidates
    )


def _best_score(candidates: tuple[ModelCandidate, ...]) -> float | None:
    """Best score among candidates that resolve to a model, ``None`` when there is none."""
    scores = [item.score for item in candidates if item.is_valid]
    return max(scores) if scores else None
