"""Text normalisation for model recognition.

Rules (see docs/reports/M2-WorkBuddy实施范围.md §5.4):
* ``canonical`` keeps structural separators such as ``-`` and ``_``;
* ``loose`` additionally removes them and is only an extra L1/L2 channel;
* ambiguous character folding (``O/0``, ``I/1``, ``S/5``, ``B/8``, ``Z/2``) is
  opt-in and only applied next to a digit.

Pure logic: no IO, no configuration, no clock.
"""

import re
import unicodedata
from dataclasses import dataclass

_WHITESPACE = re.compile(r"\s+")
_AMBIGUOUS_TO_DIGIT = {"O": "0", "I": "1", "S": "5", "B": "8", "Z": "2"}


@dataclass(frozen=True, slots=True)
class NormalizedText:
    """Normalisation result plus the evidence string required for auditability."""

    canonical: str
    loose: str
    folded: bool
    evidence: str


def normalize_canonical(text: str) -> str:
    """Trim, NFKC-fold, upper-case and collapse inner whitespace, keeping separators."""
    folded = unicodedata.normalize("NFKC", text.strip())
    return _WHITESPACE.sub(" ", folded).upper()


def normalize_loose(text: str) -> str:
    """Remove ``-``, ``_`` and spaces from the canonical form (extra channel only)."""
    return normalize_canonical(text).replace("-", "").replace("_", "").replace(" ", "")


def fold_ambiguous(text: str, enabled: bool = False) -> str:
    """Fold OCR-prone characters, but only when ``enabled`` and next to a digit."""
    if not enabled:
        return text
    chars = list(text)
    for index, char in enumerate(chars):
        replacement = _AMBIGUOUS_TO_DIGIT.get(char)
        if replacement is None:
            continue
        previous = chars[index - 1] if index > 0 else ""
        following = chars[index + 1] if index + 1 < len(chars) else ""
        if previous.isdigit() or following.isdigit():
            chars[index] = replacement
    return "".join(chars)


def normalize_report(text: str, *, fold: bool = False) -> NormalizedText:
    """Return canonical/loose variants plus an ``原文 -> canonical`` evidence string."""
    canonical = normalize_canonical(text)
    folded_text = fold_ambiguous(canonical, enabled=fold)
    changed = folded_text != canonical
    evidence = f"原文 {text!r} -> canonical {folded_text!r}"
    if changed:
        evidence += "; folded ambiguous chars adjacent to digits"
    return NormalizedText(
        canonical=folded_text,
        loose=normalize_loose(folded_text),
        folded=changed,
        evidence=evidence,
    )
