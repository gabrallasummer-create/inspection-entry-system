"""Adapter for the v5d offline page-byte verifier (scope: v2 plan).

Purpose (per the reviewed v2 plan and Codex implementation notes):
- Imports the real ``local_storage.ManifestRead`` purely as a type/construction
  source. It NEVER calls ``LocalStorage.read_file`` / ``write_orig`` /
  ``read_manifest`` or any filesystem I/O.
- Callers (and the pure-fake tests) supply already-read in-memory ``bytes`` and
  real dataclasses. No private samples, network, OCR, Vision, compilation,
  business wiring, or landing.
- ``manifest_version`` is passed through UNCHANGED; no new version policy.
- Duplicate/conflict policy (the verifier's own, v3.1): records are grouped by
  ``rel_path``. A group with MORE THAN ONE distinct content_digest is rejected as
  manifest_conflict; with equal digests but divergent safe fields
  (manifest_version, page_no, role, byte_size, params_digest) it is rejected as
  manifest_duplicate_inconsistent; identical digest AND identical safe fields is a
  benign duplicate and is allowed. This rule is unchanged from the reviewed candidate.
"""

from __future__ import annotations

from src.infrastructure.storage.local_storage import ManifestRead
from src.infrastructure.storage.page_byte_verifier import ActualRead, ManifestInput, ManifestRecord


def manifest_read_to_input(manifest: ManifestRead) -> ManifestInput:
    """Map a real ``ManifestRead`` into the verifier's ``ManifestInput``.

    Each ``ManifestRecord`` is copied field-for-field; ``truncated_tail`` is
    passed through. ``manifest_version`` is passed through unchanged (no new
    policy is introduced by the adapter).
    """
    return ManifestInput(
        records=tuple(
            ManifestRecord(
                manifest_version=r.manifest_version,
                rel_path=r.rel_path,
                page_no=r.page_no,
                role=r.role,
                byte_size=r.byte_size,
                content_digest=r.content_digest,
                params_digest=r.params_digest,
                written_at=r.written_at,
            )
            for r in manifest.records
        ),
        truncated_tail=manifest.truncated_tail,
    )


def build_actual_from_read(rel_path: str, data: bytes) -> ActualRead:
    """Wrap already-obtained in-memory ``data`` into the verifier's ``ActualRead``.

    The adapter does NOT open files; the caller is responsible for having read
    the bytes (e.g. what ``LocalStorage.read_file`` would return). ``byte_length``
    is taken from ``len(data)``.
    """
    return ActualRead(rel_path=rel_path, data=data, byte_length=len(data))
