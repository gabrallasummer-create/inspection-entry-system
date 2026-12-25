"""The M3-b1 ingestion identity: one stable key that decides whether an upload is new.

Why this exists: ``file_digest`` is the ``page-bundle-v1`` digest of whatever page bytes
were ingested. Once a PDF can be rendered into pages, two *different* sources can produce
the *same* rendered bundle, so the bundle digest can no longer answer "have I seen this
upload before". The identity below is therefore derived from the source, not from the
rendered bytes.

Two input modes share one NOT NULL column, distinguished by a prefix:

* image bundle : ``sha256("img\\x1f" + file_digest)``
* PDF render   : ``sha256("pdf\\x1f" + source_digest + "\\x1f" + render_params_digest)``

The prefix keeps a single unique constraint valid for both modes. A composite
``UNIQUE(source_digest, render_params_digest)`` would not work: the image path has no
source digest, and SQL UNIQUE does not treat NULL as conflicting with NULL, so the image
path would silently lose de-duplication entirely.

This module is pure and dependency-free so the HTTP layer (which assembles the PDF
request) and the application layer (which persists it) derive byte-identical keys.

Trusted values only
-------------------
Every digest that feeds an identity is **computed by the server** and is exactly 64
lowercase hex characters. Nothing here accepts a client-declared digest (review note N2).
That rule is enforced twice on purpose: once when the request object is built, and once
at derivation. The second check is not redundant — it is the one that protects a future
caller who bypasses the request object.
"""

from __future__ import annotations

import hashlib
import re

IMAGE_PREFIX = b"img\x1f"
PDF_PREFIX = b"pdf\x1f"

INGEST_IDENTITY_LENGTH = 64

# A trusted digest is exactly this: 64 lowercase hex characters. Anything else is either
# client-declared or mis-computed, and accepting it would fork one logical source into two
# identities (measured: "A"*64 and "a"*64 hash to different identities while describing the
# same bytes). Validating here means the request layer and the derivation layer cannot
# disagree about what is admissible.
_DIGEST_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _sha256_hex(parts: list[bytes]) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.hexdigest()


def is_trusted_digest(value: object) -> bool:
    """Whether ``value`` is a server-shaped digest: 64 lowercase hex characters."""
    return isinstance(value, str) and _DIGEST_RE.match(value) is not None


def require_trusted_digest(value: object, field: str) -> str:
    """Return ``value`` if it is a server-shaped digest, else raise ``ValueError``."""
    if not is_trusted_digest(value):
        shown = value if isinstance(value, str) else repr(value)
        raise ValueError(
            f"{field} must be a server-computed SHA-256 digest: exactly "
            f"{INGEST_IDENTITY_LENGTH} lowercase hex characters, got {shown!r}"
        )
    return str(value)


def image_ingest_identity(file_digest: str) -> str:
    """Identity of an image-mode upload, derived from its page-bundle digest.

    The old behaviour is preserved exactly: two image uploads with the same bundle digest
    still collide, because the identity is a bijective function of that digest.
    """
    require_trusted_digest(file_digest, "file_digest")
    return _sha256_hex([IMAGE_PREFIX, file_digest.encode("ascii")])


def pdf_ingest_identity(source_digest: str, render_params_digest: str) -> str:
    """Identity of a PDF-mode upload: the source plus the exact rendering parameters.

    The same PDF rendered at a different DPI is a *different* ingestion (different
    rendered bytes) while remaining traceable to one source.
    """
    require_trusted_digest(source_digest, "source_digest")
    require_trusted_digest(render_params_digest, "render_params_digest")
    return _sha256_hex(
        [
            PDF_PREFIX,
            source_digest.encode("ascii"),
            b"\x1f",
            render_params_digest.encode("ascii"),
        ]
    )


def ingest_identity(
    file_digest: str,
    source_digest: str | None,
    render_params_digest: str | None,
) -> str:
    """Dispatch on the provenance pair; image mode when both provenance fields are absent."""
    if source_digest is None and render_params_digest is None:
        return image_ingest_identity(file_digest)
    if source_digest is None or render_params_digest is None:
        raise ValueError(
            "incomplete PDF provenance: source_digest and render_params_digest must be "
            "supplied together"
        )
    return pdf_ingest_identity(source_digest, render_params_digest)
