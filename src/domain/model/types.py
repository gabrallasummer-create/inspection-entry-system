"""Frozen value objects shared by the model recognizer.

Everything in this module is pure data: no IO, no configuration, no framework imports.
"""

from dataclasses import dataclass
from datetime import date
from enum import Enum


class RecognitionLevel(Enum):
    """Strategy level that produced a match."""

    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class CandidateSource(Enum):
    """Origin of one candidate."""

    ALIAS = "alias"
    PATTERN = "pattern"
    FUZZY = "fuzzy"
    LLM = "llm"


class ResolutionState(Enum):
    """Routing outcome for one detected model text."""

    AUTO = "auto"
    HUMAN_REVIEW = "human_review"
    PENDING_MODEL = "pending_model"


# Why a candidate cannot be adopted. None of these reasons ever removes the
# candidate from the result: invalid candidates keep their score and evidence so a
# human reviewer can see exactly what was rejected and why.
INVALID_UNRESOLVED_MODEL = "unresolved_model"
INVALID_DISABLED = "disabled"
INVALID_NOT_EFFECTIVE_FOR_DATE = "not_effective_for_detection_date"
INVALID_AMBIGUOUS_VERSIONS = "ambiguous_versions"
INVALID_BELOW_REVIEW = "below_review"
INVALID_NOT_BETTER_THAN_L2 = "not_better_than_l2"
INVALID_REASONS = (
    INVALID_UNRESOLVED_MODEL,
    INVALID_DISABLED,
    INVALID_NOT_EFFECTIVE_FOR_DATE,
    INVALID_AMBIGUOUS_VERSIONS,
    INVALID_BELOW_REVIEW,
    INVALID_NOT_BETTER_THAN_L2,
)


@dataclass(frozen=True, slots=True)
class ModelCandidate:
    """One possible model for a detected text.

    ``model_id`` is ``None`` when the candidate cannot be resolved to an existing,
    enabled model; such candidates must never be auto-accepted. Every invalid
    candidate (``model_id is None``) carries an ``invalid_reason``; the score and the
    evidence are always preserved so the rejection stays auditable.

    ``confirmed`` marks whether the recognizer established the candidate's *model
    identity* from a trusted source. Only a **canonical model_code exact hit** or a
    **canonical manual alias exact hit** may set it ``True``. Loose/separator-stripped
    alias hits, regex pattern hits, fuzzy (``difflib``) hits and L3 mock hits are
    *never* identity-confirmed (``False``), because they can match an out-of-catalog
    string to a similar catalog entry. Routing refuses to auto-adopt or pre-select any
    unconfirmed candidate (see ``routing.py``). The field defaults to ``False``
    (fail-closed): a candidate whose recognizer never explicitly set ``confirmed`` is
    treated as unconfirmed and can never be auto-adopted or pre-selected. Routing-contract
    tests and the intentionally-confirmed L3 cap pass ``confirmed=True`` explicitly; the
    real recognizers always set it explicitly too.
    """

    model_id: str | None
    model_code: str | None
    score: float
    source: CandidateSource
    evidence: str
    invalid_reason: str | None = None
    matched_model_id: str | None = None
    confirmed: bool = False

    @property
    def is_valid(self) -> bool:
        """A candidate is usable only when it resolves to an existing model."""
        return self.model_id is not None

    @property
    def identity(self) -> str | None:
        """The model identity the recognizer actually matched, before enablement checks.

        Verification may clear ``model_id`` (the candidate cannot be adopted) but never
        clears ``matched_model_id``: "we matched model X, but X is disabled / not
        effective on that date" must stay visible, otherwise a multi-model hit would be
        silently reduced to a single surviving model.
        """
        return self.matched_model_id or self.model_id


@dataclass(frozen=True, slots=True)
class ModelMatch:
    """Best match assembled from candidates of a single level."""

    model_id: str | None
    model_code: str | None
    confidence: float
    level: RecognitionLevel
    candidates: tuple[ModelCandidate, ...]
    evidence: str


@dataclass(frozen=True, slots=True)
class RecognitionPolicy:
    """Thresholds injected by the application layer; domain never reads config."""

    auto_accept: float
    review: float
    ambiguity_margin: float


@dataclass(frozen=True, slots=True)
class ModelCatalogEntry:
    """Immutable snapshot row of ``model_master`` plus its aliases."""

    model_id: str
    model_code: str
    status: str
    effective_from: date | None
    effective_to: date | None
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ModelPatternRule:
    """Immutable snapshot row of ``model_pattern``."""

    model_id: str
    pattern: str
    priority: int
    kind: str


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    """Immutable master-data snapshot handed to the recognizers."""

    entries: tuple[ModelCatalogEntry, ...]
    patterns: tuple[ModelPatternRule, ...]


@dataclass(frozen=True, slots=True)
class Resolution:
    """Final routing decision; always keeps the raw text, candidates and reason.

    Two different things live here and must not be confused:

    * ``match`` — the **raw recognizer output**. Its ``confidence`` / ``model_id`` may
      come from a candidate that routing did **not** adopt, even from an invalid one
      (``model_id is None``). It is kept for audit only and is **not** the decision.
    * ``selected_model_id`` / ``selected_model_code`` / ``effective_confidence`` /
      ``selected_source`` — what routing **actually adopted**: the best *valid*
      candidate. Consumers must read these, never ``match.confidence``.

    All four ``selected_*`` fields are ``None`` whenever routing did not adopt any
    candidate (every ``PENDING_MODEL`` outcome), so a consumer that only checks
    ``selected_model_id is not None`` can never mistake a rejected hit for a decision.
    """

    state: ResolutionState
    match: ModelMatch | None
    candidates: tuple[ModelCandidate, ...]
    raw_text: str
    normalized: str
    reason: str
    selected_model_id: str | None = None
    selected_model_code: str | None = None
    effective_confidence: float | None = None
    selected_source: CandidateSource | None = None
