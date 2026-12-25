"""Registered synthetic PDF fixtures and the server-side source registry.

Mirrors ``src/infrastructure/ocr/synthetic_pages.py`` by design: an upload may only enter
the pipeline if its bytes are **registered here**. The registry is authoritative for what
a fixture *is* (page count, page geometry, rotation), so a client can never claim any of
those for itself.

The PDFs are written byte by byte with the standard library (no reportlab, per D9/B5),
with correct xref offsets, so the fixtures are reproducible and their digests are stable.
Rendering them is a different concern — see ``pdf_renderer``.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

# Bump whenever the byte construction of **any registered fixture** changes: digests change
# with it, so a stale fixture cannot be mistaken for a current one. This is a *generator*
# marker, not per-fixture — a fixture whose own bytes did not change still carries the new
# value, because what it records is "which generator produced it".
#
# History, so the rule is auditable: 1 -> 2 when the pages started declaring /F1 (D4).
# 2 -> 3 in the archival round: the encrypted fixture's bytes changed twice (real R2
# encryption, then the /Length + /P -4 dictionary fixes) while the version stayed at 2.
# That was a violation of this rule, caught in review, and bumped rather than excused by
# narrowing the rule — the four renderable fixtures are byte-identical throughout (measured:
# their digests never moved), but "no renderable fixture changed" is not what the constant
# says.
GENERATION_VERSION = "m3-b1-synthetic-pdf-3"

PDF_HEADER = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"

# A4 portrait in points; landscape is the same box with /Rotate applied by PDFium.
A4_PORTRAIT = "[0 0 595 842]"

# A standard-14 Type1 font, **declared** rather than embedded (review D4, closed in the
# R4.1 round). The content streams use ``/F1``, and until this object existed the fixtures
# were only valid because PDFium tolerates a font that no ``/Resources`` declares — which
# means a canonical fixture was leaning on a parser's fallback behaviour. Declaring
# ``/BaseFont /Helvetica`` needs no font file, so the fixtures stay pure standard library
# while becoming well-formed PDF.
FONT_OBJECT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"

# -- D7: a **real** R2 Standard Security Handler ---------------------------------------
#
# D7 was reopened in round 9 because the first version of this fixture was a look-alike:
# 20-byte ``/O`` / ``/U`` and a plaintext content stream. A reader handed those bytes has
# nothing to decrypt, so the fixture could not tell "the renderer classifies encryption
# correctly" apart from "the bytes merely say ``/Encrypt``". ISO 32000-1 §7.6.3.3 (and PDF
# 1.4 §3.5) for ``/V 1 /R 2``: 40-bit RC4, ``/O`` and ``/U`` are **32-byte** strings, and
# every string and stream is encrypted under a per-object key. Implemented literally:
#
#   Algorithm 3 (owner entry)   RC4( MD5(pad(owner))[:5], pad(user) )              -> /O
#   Algorithm 2 (encryption key) MD5( pad(user) || /O || P(4, signed LE) || ID[0] )[:5]
#   Algorithm 4 (user entry)    RC4( key, PADDING )                                -> /U
#   Algorithm 1 (object key)    MD5( key || objnum(3 LE) || gennum(2 LE) )[:10]
#
# How each piece is checked, since none of it can be checked by opening the file:
#
# * RC4 — pinned by a published test vector (``RC4("Key", "Plaintext")``), in the fixture's
#   own test file, so the cipher is not merely self-consistent.
# * the derivations and the dictionary — pinned *structurally*: ``/O`` and ``/U`` are 32
#   bytes, ``/Length`` is **absent** (it is defined only for V=2/3), ``/P`` is a legal R=2
#   bit pattern, and every stream is ciphertext under its object key.
#
# PDFium's refusal is deliberately **not** part of that evidence. Measured (log 126 §2.2):
# a real R=2 document, a look-alike with 32-byte ``/O``/``/U`` but a plaintext stream, and
# the round-9 version with 20-byte entries *all* answer ``FPDF_ERR_PASSWORD`` (4); only an
# unknown ``/Filter`` answers ``FPDF_ERR_SECURITY`` (5). The error code therefore proves
# "the handler parsed and authentication failed" and nothing about the bytes — which is
# exactly how the round-9 defect hid behind a green refusal test.
#
# ``ENCRYPTED_USER_PASSWORD`` is non-empty on purpose: with an empty user password a reader
# authenticates with ``""`` and *opens* the document, which is the exact opposite of what
# this fixture is for. Nothing in ``src/`` ever reads it — ``render_document`` has no
# password parameter at all, and a test asserts that stays true (§8.3: 永不验证解密).
_STANDARD_PADDING = bytes.fromhex(
    "28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A"
)
ENCRYPTED_OWNER_PASSWORD = b"m3b1-synthetic-owner"
ENCRYPTED_USER_PASSWORD = b"m3b1-synthetic-user"
# R2 permissions (PDF 1.7 Table 22): bits 1-2 are reserved and **must be 0**, and for R=2
# bits 7-32 are reserved and **must be 1**. ``-1`` is 0xFFFFFFFF, which sets the reserved
# zeros as well, so it is *not* a legal pattern even though every real reader tolerates it;
# "everything permitted" under R=2 is 0xFFFFFFFC == **-4**. It is also an input to the
# document key (Algorithm 2), so changing it re-derives /U and re-encrypts the streams.
ENCRYPTED_PERMISSIONS = -4
# The standard security handler requires /ID, and /ID is an *input to the key*, so it must
# be fixed rather than generated: a per-build ID would make the fixture unreproducible.
ENCRYPTED_DOCUMENT_ID = bytes.fromhex("00112233445566778899aabbccddeeff")


@dataclass(frozen=True, slots=True)
class _PageSpec:
    """The drawing recipe for one page of a fixture."""

    mediabox: str = A4_PORTRAIT
    rotate: int | None = None
    # Content stream: a caption plus a filled block, so the rendered bitmap is not blank
    # (a blank page cannot prove rotation or ordering).
    content: bytes = b""
    # Indices into ``build_pdf(extra_objects=...)``. They are *indices*, not object
    # numbers, so a caller never has to guess the numbering; ``build_pdf`` translates
    # them and emits ``/Annots`` only when at least one is given.
    annots_refs: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class SyntheticPdf:
    """A registered synthetic PDF: its ``source_digest`` plus what it is known to be."""

    key: str
    file_name: str
    source_digest: str
    page_count: int
    rotations: tuple[int, ...]
    generation_version: str


def _rc4(key: bytes, data: bytes) -> bytes:
    """RC4 with 40-bit keys (``/V 1`` is 40-bit by definition). Pinned by a test vector."""
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) % 256
        state[i], state[j] = state[j], state[i]
    out = bytearray(len(data))
    i = j = 0
    for position, byte in enumerate(data):
        i = (i + 1) % 256
        j = (j + state[i]) % 256
        state[i], state[j] = state[j], state[i]
        out[position] = byte ^ state[(state[i] + state[j]) % 256]
    return bytes(out)


def _pad_password(password: bytes) -> bytes:
    """ISO 32000-1 Algorithm 2 step 1: pad/truncate to exactly 32 bytes."""
    return (password + _STANDARD_PADDING)[:32]


def _owner_entry(owner_password: bytes, user_password: bytes) -> bytes:
    """Algorithm 3, revision 2 — the 32-byte ``/O`` entry.

    Revision 3 adds 50 MD5 rounds here; revision 2 does not, and this fixture is /R 2.
    """
    key = hashlib.md5(_pad_password(owner_password)).digest()[:5]
    return _rc4(key, _pad_password(user_password))


def _encryption_key(
    user_password: bytes, owner_entry: bytes, permissions: int, document_id: bytes
) -> bytes:
    """Algorithm 2 — the 5-byte (40-bit) document key.

    Every one of the four inputs is load-bearing: the padded user password, ``/O``, the
    permissions as a **signed 32-bit little-endian** integer, and the first element of
    ``/ID``. Dropping any of them changes the key, which is why a fixed ``/ID`` matters.
    """
    digest = hashlib.md5()
    digest.update(_pad_password(user_password))
    digest.update(owner_entry)
    digest.update(struct.pack("<i", permissions))
    digest.update(document_id)
    return digest.digest()[:5]


def _user_entry(key: bytes) -> bytes:
    """Algorithm 4, revision 2 — the 32-byte ``/U`` entry (revision 3 iterates 19x)."""
    return _rc4(key, _STANDARD_PADDING)


def _object_key(key: bytes, objnum: int, gennum: int) -> bytes:
    """Algorithm 1 — the per-object key: ``MD5(key || objnum || gennum)[: len(key) + 5]``.

    Capped at 16 bytes by the spec; for a 40-bit document key that is 10 bytes here.
    """
    digest = hashlib.md5()
    digest.update(key)
    digest.update(objnum.to_bytes(3, "little"))
    digest.update(gennum.to_bytes(2, "little"))
    return digest.digest()[: min(len(key) + 5, 16)]


def _encrypt_dict(owner_entry: bytes, user_entry: bytes) -> bytes:
    """The ``/Encrypt`` object. Its own contents are never encrypted (spec).

    **No ``/Length``**: that entry is defined *only when V is 2 or 3* (PDF 1.7 Table 20) —
    ``/V 1`` already means 40-bit RC4, so carrying ``/Length 40`` under ``/V 1`` is what
    made this dictionary non-conformant in round 10. ``/P`` is rendered from
    ``ENCRYPTED_PERMISSIONS`` rather than hard-coded, so the dictionary cannot drift away
    from the value the key was actually derived with.
    """
    return (
        b"<< /Filter /Standard /V 1 /R 2 "
        b"/O <" + owner_entry.hex().encode("ascii") + b"> "
        b"/U <" + user_entry.hex().encode("ascii") + b"> "
        b"/P " + str(ENCRYPTED_PERMISSIONS).encode("ascii") + b" >>"
    )


def _content_stream(body: bytes) -> bytes:
    return b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream"


def _page_object(
    parent: int,
    content_ref: int,
    mediabox: str,
    rotate: int | None,
    font_ref: int,
    annots: str = "",
) -> bytes:
    rotation = f" /Rotate {rotate}" if rotate is not None else ""
    resources = f" /Resources << /Font << /F1 {font_ref} 0 R >> >>"
    return (
        f"<< /Type /Page /Parent {parent} 0 R /MediaBox {mediabox}{rotation}"
        f"{resources} /Contents {content_ref} 0 R{annots} >>"
    ).encode("latin-1")


def extra_object_number(page_count: int, index: int) -> int:
    """Object number of ``extra_objects[index]`` in a document of ``page_count`` pages.

    ``build_pdf`` numbers 1 = catalog, 2 = page tree, 3..(2+n) = pages, (3+n)..(2+2n) =
    content streams, and appends the extra objects after those. Callers that need one
    extra object to reference another (an ``/AP`` appearance stream, say) therefore ask
    this function for the number instead of hard-coding it.
    """
    if page_count < 1:
        raise ValueError("a PDF needs at least one page")
    if index < 0:
        raise ValueError(f"extra object index must be >= 0, got {index}")
    return 3 + 2 * page_count + index


def build_pdf(
    pages: tuple[_PageSpec, ...],
    *,
    tree_rotate: int | None = None,
    extra_objects: tuple[bytes, ...] = (),
    encrypt: bool = False,
) -> bytes:
    """Assemble a multi-page PDF with a correct xref table (pure standard library).

    Object numbering is fixed: 1 = catalog, 2 = page tree, 3..(2+n) = pages, (3+n)..(2+2n)
    = one content stream per page in page order, then any ``extra_objects``, and finally
    the shared font object. ``/Count`` and ``/Kids`` are derived from ``pages``, so a
    fixture can never claim a page count that disagrees with its own page tree.

    The font is emitted **last** on purpose: it keeps ``extra_object_number`` — which
    callers already use to wire annotations together — pointing at the same objects as
    before, so adding the font cannot silently re-number anything else.

    All three keyword arguments are opt-in and **byte-neutral**: with the defaults the
    output is exactly what it was before they existed. (The one historical exception is the
    font object itself, D4, which is why ``GENERATION_VERSION`` moved to 2. The encrypted
    fixture is built *with* ``encrypt=True`` and does change; see that constant's comment
    for why the version moved to 3.)

    * ``tree_rotate`` puts ``/Rotate`` on the page *tree* (object 2). ``/Rotate`` is an
      inheritable entry, so PDFium applies it to every page that does not carry its own.
    * ``extra_objects`` appends free-form indirect objects (annotations, appearance
      streams) referenced by index from a page's ``annots_refs``.
    * ``encrypt=True`` builds a **real** R2 Standard Security Handler rather than a
      look-alike: 32-byte ``/O`` / ``/U`` derived per Algorithms 3 and 4, every content
      stream encrypted under its own object key (Algorithm 1), and ``/Encrypt`` + ``/ID``
      wired into the trailer. The handler object goes last, so every other object number
      is unchanged and the default ``False`` stays byte-neutral.

    RC4 is a stream cipher, so an encrypted stream keeps the byte length of the plaintext
    and ``/Length`` needs no adjustment. Strings would be keyed the same way; the
    fixtures built here contain none outside the streams, which a test asserts.
    """
    if not pages:
        raise ValueError("a PDF needs at least one page")

    owner_entry: bytes | None = None
    document_key: bytes | None = None
    if encrypt:
        owner_entry = _owner_entry(ENCRYPTED_OWNER_PASSWORD, ENCRYPTED_USER_PASSWORD)
        document_key = _encryption_key(
            ENCRYPTED_USER_PASSWORD, owner_entry, ENCRYPTED_PERMISSIONS, ENCRYPTED_DOCUMENT_ID
        )

    # 1 catalog, 2 page tree, 3..(2+n) pages, then n content streams, then extras, then font
    page_refs = list(range(3, 3 + len(pages)))
    content_refs = [3 + len(pages) + index for index in range(len(pages))]
    kids = " ".join(f"{ref} 0 R" for ref in page_refs)
    tree_rotation = f" /Rotate {tree_rotate}" if tree_rotate is not None else ""
    font_ref = extra_object_number(len(pages), len(extra_objects))

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages{tree_rotation} /Kids [{kids}] /Count {len(pages)} >>".encode("latin-1"),
    ]
    for index, spec in enumerate(pages):
        annots = ""
        if spec.annots_refs:
            refs = " ".join(
                f"{extra_object_number(len(pages), ref)} 0 R" for ref in spec.annots_refs
            )
            annots = f" /Annots [{refs}]"
        objects.append(
            _page_object(2, content_refs[index], spec.mediabox, spec.rotate, font_ref, annots)
        )
    for index, spec in enumerate(pages):
        body = spec.content
        if document_key is not None:
            body = _rc4(_object_key(document_key, content_refs[index], 0), body)
        objects.append(_content_stream(body))
    objects.extend(extra_objects)
    objects.append(FONT_OBJECT)
    encrypt_ref: int | None = None
    if document_key is not None and owner_entry is not None:
        objects.append(_encrypt_dict(owner_entry, _user_entry(document_key)))
        encrypt_ref = len(objects)  # object numbers are 1-based positions

    out = bytearray(PDF_HEADER)
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("latin-1") + body + b"\nendobj\n"

    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("latin-1")
    trailer = f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R"
    if encrypt_ref is not None:
        hex_id = ENCRYPTED_DOCUMENT_ID.hex()
        trailer += f" /Encrypt {encrypt_ref} 0 R /ID [<{hex_id}> <{hex_id}>]"
    out += (trailer + " >>\n").encode("latin-1")
    out += f"startxref\n{xref_at}\n".encode("latin-1") + b"%%EOF\n"
    return bytes(out)


def _caption(text: str) -> bytes:
    """A content stream that draws one line of text and a solid block below it."""
    return (
        b"BT /F1 18 Tf 48 760 Td (" + text.encode("latin-1") + b") Tj ET\n"
        b"0 0 0 rg 48 96 240 120 re f\n"
        b"q 1 0 0 RG 4 w 48 640 240 96 re S Q\n"
    )


def _with_no_op(content: bytes) -> bytes:
    """``content`` plus an operator sequence that provably draws nothing.

    §8.2:809 needs two sources that render to **identical** pixels. ``%`` starts a comment
    that runs to end-of-line (PDF 1.4 §3.2.4: skipped by the scanner), and ``q``/``Q``
    push and pop the graphics state without emitting any mark. The bytes differ, the
    drawing does not — which a test measures rather than assumes.
    """
    return content + b"% source-level no-op: comment + empty save/restore pair\nq Q\n"


# -- the registry ----------------------------------------------------------------------


_PDF_SPECS: dict[str, tuple[_PageSpec, ...]] = {
    # One page: the smallest fixture that can prove "PDF bytes -> one page".
    "SYNTHETIC-PDF-1": (_PageSpec(content=_caption("SYNTHETIC PDF 1")),),
    # Three pages, the middle one rotated: proves page order AND that /Rotate is honoured.
    "SYNTHETIC-PDF-3": (
        _PageSpec(content=_caption("SYNTHETIC PDF 3 - PAGE 1")),
        _PageSpec(content=_caption("SYNTHETIC PDF 3 - PAGE 2"), rotate=90),
        _PageSpec(content=_caption("SYNTHETIC PDF 3 - PAGE 3")),
    ),
    # §8.2:809. A pair that is *different at the source level* and *identical at the pixel
    # level*: B draws exactly what A draws, plus a no-op. Without such a pair, the
    # "different PDFs that render identically must still be two batches" case is
    # unreachable — the registry's other two documents share no page bitmap at all
    # (measured: 1 page vs 3 pages, and no overlap). This is the case where an identity
    # built from the *rendered* bytes instead of the *source* bytes would silently collide.
    "SYNTHETIC-PDF-TWIN-A": (_PageSpec(content=_caption("SYNTHETIC PDF TWIN")),),
    "SYNTHETIC-PDF-TWIN-B": (_PageSpec(content=_with_no_op(_caption("SYNTHETIC PDF TWIN"))),),
}

# D7. Deliberately **not** in ``_PDF_SPECS``: ``all_documents()`` is what the renderer
# tests iterate, and an encrypted document cannot be rendered — putting it there would
# turn five existing tests red for being handed a document that must fail. It is still a
# registered fixture (see ``_BY_KEY`` / ``_BY_DIGEST`` below), because the refusal that
# D7 is about happens *after* the registry gate, at the renderer.
_ENCRYPTED_PDF_SPECS: dict[str, tuple[_PageSpec, ...]] = {
    "SYNTHETIC-PDF-ENCRYPTED": (_PageSpec(content=_caption("SYNTHETIC PDF ENCRYPTED")),),
}

_BYTES_CACHE: dict[str, bytes] = {}


def build_bytes(key: str) -> bytes:
    """The bytes of a registered fixture; unknown key -> ``KeyError``."""
    spec = _PDF_SPECS.get(key)
    encrypt = False
    if spec is None:
        spec = _ENCRYPTED_PDF_SPECS.get(key)
        if spec is None:
            raise KeyError(key)
        encrypt = True
    cached = _BYTES_CACHE.get(key)
    if cached is None:
        cached = build_pdf(spec, encrypt=encrypt)
        _BYTES_CACHE[key] = cached
    return cached


def _build_document(key: str) -> SyntheticPdf:
    data = build_bytes(key)
    specs = _PDF_SPECS.get(key) or _ENCRYPTED_PDF_SPECS[key]
    return SyntheticPdf(
        key=key,
        file_name=f"{key.lower().replace('_', '-')}.pdf",
        source_digest=hashlib.sha256(data).hexdigest(),
        page_count=len(specs),
        rotations=tuple(spec.rotate or 0 for spec in specs),
        generation_version=GENERATION_VERSION,
    )


# Generated at import, so the digest always describes the very bytes handed out.
_DOCUMENTS: tuple[SyntheticPdf, ...] = tuple(_build_document(key) for key in _PDF_SPECS)
_ENCRYPTED: tuple[SyntheticPdf, ...] = tuple(_build_document(key) for key in _ENCRYPTED_PDF_SPECS)
_BY_KEY: dict[str, SyntheticPdf] = {doc.key: doc for doc in _DOCUMENTS + _ENCRYPTED}
_BY_DIGEST: dict[str, SyntheticPdf] = {doc.source_digest: doc for doc in _DOCUMENTS + _ENCRYPTED}


def all_documents() -> tuple[SyntheticPdf, ...]:
    """Every **renderable** registered synthetic PDF, in registry order.

    Excludes the encrypted fixture by design: it is registered (so it passes the registry
    gate and is refused later, at the renderer) but rendering it is exactly what must not
    happen. Iterate ``encrypted_documents()`` for it.
    """
    return _DOCUMENTS


def encrypted_documents() -> tuple[SyntheticPdf, ...]:
    """The registered fixtures a real reader refuses to open (D7)."""
    return _ENCRYPTED


def pdf_bytes(key: str) -> bytes:
    """The exact bytes registered under ``key``; unknown key -> ``KeyError``."""
    if key not in _BY_KEY:
        raise KeyError(key)
    return build_bytes(key)


def lookup_by_digest(source_digest: str) -> SyntheticPdf | None:
    """The registered document with this SHA-256 ``source_digest``, else ``None``."""
    return _BY_DIGEST.get(source_digest)


def is_registered_digest(source_digest: str) -> bool:
    """Whether these source bytes may enter the pipeline at all."""
    return source_digest in _BY_DIGEST


def digest_of(data: bytes) -> str:
    """SHA-256 of raw source bytes — the single hashing rule used here and upstream."""
    return hashlib.sha256(data).hexdigest()
