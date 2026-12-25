"""Canonical render parameters and the digest that pins them.

Why these parameters need a digest at all: in M3-b1 the *same* PDF rendered at a
different DPI is a different ingestion (different page bytes) while remaining traceable
to one source. The ingestion identity is therefore derived from
``(source, render parameters)``, which means the parameter set has to be **canonical**:
two renders that are meant to be the same upload must produce the same digest, and any
change that alters the output bytes must alter the digest.

Scope §5.10 requires the PNG filter and compression level to be part of it: changing
either changes the bytes without changing a single pixel, and would otherwise let the
bundle digest drift silently.

The same reasoning governs the *encoder* and the zlib it links against (review Major,
round 4): a canonical page is a zlib stream, so the zlib that produced it is part of what
"these bytes" means. Both are folded in here — otherwise one ``ingest_identity`` could
legitimately point at two different ``file_digest`` values, which is exactly the semantic
fork the three-layer identity model exists to prevent.

And it governs the renderer *binary* (review Major, R4.2): what decides the pixels is
PDFium, not the Python wrapper around it. ``pypdfium2==5.13.0`` does not by itself pin
which PDFium is loaded — it can come from the bundled wheel, from a system install, or
from ``$PDFIUM_BINARY`` — so the wrapper version alone would let the same identity cover
two different pixel outputs.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from src.infrastructure.pdf import canonical_png

# Bump whenever a field is added, removed, or reinterpreted. The digest changes with it,
# so a stale identity can never be mistaken for a current one.
# v2: added ``png_encoder`` + ``zlib_runtime`` (the round-4 Major closure).
# v3: added ``pdfium_runtime`` (R4.2 — the binary, not just the wrapper).
CANONICAL_VERSION = "m3-b1-render-params-3"

# PNG filter type 0 ("None") is the only one this encoder implements; see
# ``canonical_png.encode_gray8_png``. It is in the digest because it is part of the bytes.
PNG_FILTER_NONE = 0
PNG_FILTER_TYPES = (PNG_FILTER_NONE,)

# Measured (evidence log 112, pypdfium2 smoke): PDFium applies a page's ``/Rotate`` to the
# rendered pixels by itself, so the renderer passes no extra rotation and only records
# what PDFium applied. The mode string is part of the digest because "who rotates" is part
# of the output contract.
ROTATION_MODE_NATIVE = "pdfium-native"

COLORSPACE_GRAY8 = "gray8"
BACKGROUND_WHITE = "white"

DEFAULT_DPI = 150


def _renderer_id() -> str:
    """Identify the **wrapper**. A pypdfium2 upgrade can change behaviour or bindings."""
    try:  # the dependency is present in the app environment; keep importing cheap
        import importlib.metadata as metadata

        return f"pypdfium2-{metadata.version('pypdfium2')}"
    except Exception:  # pragma: no cover - only when the dependency is absent
        return "pypdfium2-unknown"


def _pdfium_runtime_version() -> str:
    """Identify the **PDFium binary actually loaded** — the thing that draws the pixels.

    ``PDFIUM_INFO`` is built by pypdfium2 from the library it really loaded, so this
    changes when the binary changes (bundled / system / ``$PDFIUM_BINARY``). Its
    ``origin`` is deliberately *not* folded in: origin is *where* the binary came from,
    and two machines loading a byte-identical build from different places must not end up
    with different identities. The version (which carries the build number) is what
    separates one binary from another.
    """
    try:
        import pypdfium2 as pdfium

        return str(pdfium.PDFIUM_INFO.version)
    except Exception:  # pragma: no cover - only when the dependency is absent
        return "pdfium-unknown"


@dataclass(frozen=True, slots=True)
class RenderParams:
    """The complete set of inputs that determine the rendered page bytes."""

    dpi: int = DEFAULT_DPI
    colorspace: str = COLORSPACE_GRAY8
    background: str = BACKGROUND_WHITE
    png_filter: int = PNG_FILTER_NONE
    png_compress_level: int = 9
    rotation_mode: str = ROTATION_MODE_NATIVE

    def __post_init__(self) -> None:
        if self.dpi < 72:
            raise ValueError(f"dpi must be at least 72, got {self.dpi}")
        if self.png_filter not in PNG_FILTER_TYPES:
            raise ValueError(f"unsupported png_filter {self.png_filter!r}")
        if not 0 <= self.png_compress_level <= 9:
            raise ValueError(f"png_compress_level out of range: {self.png_compress_level}")
        if self.colorspace != COLORSPACE_GRAY8:
            raise ValueError(f"unsupported colorspace {self.colorspace!r}")
        if self.background != BACKGROUND_WHITE:
            raise ValueError(f"unsupported background {self.background!r}")
        if self.rotation_mode != ROTATION_MODE_NATIVE:
            raise ValueError(f"unsupported rotation_mode {self.rotation_mode!r}")

    @property
    def scale(self) -> float:
        """PDFium's ``scale`` is relative to 72 DPI."""
        return self.dpi / 72

    def canonical_text(self) -> str:
        """One stable, ordered text representation — the thing that gets hashed."""
        fields = (
            ("version", CANONICAL_VERSION),
            # Two layers, because there are two things that can change: the wrapper and
            # the binary it loaded. Neither is caller-supplied (see the note below).
            ("renderer", _renderer_id()),
            ("pdfium_runtime", _pdfium_runtime_version()),
            ("dpi", self.dpi),
            ("colorspace", self.colorspace),
            ("background", self.background),
            ("png_filter", self.png_filter),
            ("png_compress_level", self.png_compress_level),
            # Deliberately **not** dataclass fields: these describe the encoder that will
            # really run, so a caller must not be able to pass a different value and get a
            # digest that claims a different zlib than the one that wrote the bytes.
            ("png_encoder", canonical_png.PNG_ENCODER_ID),
            ("zlib_runtime", canonical_png.zlib_runtime_version()),
            ("rotation_mode", self.rotation_mode),
        )
        return "".join(f"{name}={value}\n" for name, value in fields)

    def digest(self) -> str:
        """``render_params_digest``: SHA-256 of the canonical parameter text."""
        return hashlib.sha256(self.canonical_text().encode("utf-8")).hexdigest()
