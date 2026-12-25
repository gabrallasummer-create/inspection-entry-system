"""The real candidate service and browser validator agree on synthetic data."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import seed_synthetic_model

from src.application.manual_review_candidate import ManualReviewCandidateService
from src.application.manual_scan_service import ManualScanService
from src.application.review_service import REVIEW_SHEETS
from tests.contract.test_manual_scan_draft import KEY, png
from tests.contract.test_manual_scan_fields import KEY_A, field, write


def test_real_backend_candidate_is_accepted_by_frontend(demo_db_path, demo_factory):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node 24 is required for the frontend TypeScript contract")
    demo_db_path.chmod(0o600)
    demo_db_path.parent.chmod(0o700)
    service = ManualScanService(demo_factory.kw["bind"], demo_factory)
    draft_id = service.create(actor="owner", trace_id="test", key=KEY, data=png())["draft_id"]
    seed_synthetic_model(demo_factory, model_id="model", model_code="DEMO-A-500")
    saved = write(service, draft_id, KEY_A, 0, field("surface", "0", "m²/g"))
    review = ManualReviewCandidateService(service)
    params = {
        "expected_revision": 1,
        "model_id": "model",
        "target_sheet": REVIEW_SHEETS[0],
        "detection_date": "2026-01-15",
        "production_date": "2026-01-12",
        "batch_no": "synthetic-batch",
        "package_no": "000123",
        "single_package_confirmed": True,
        "field_columns": {saved["field_id"]: "M"},
    }
    payload = {
        "draft": service.read(draft_id=draft_id, actor="owner")[0],
        "list": service.fields(draft_id=draft_id, actor="owner"),
        "catalog": review.catalog(draft_id=draft_id, actor="owner"),
        "candidate": review.preview(draft_id=draft_id, actor="owner", **params),
        "input": params,
    }
    script = """
import {parseManualCatalog,parseManualCandidate} from './web/src/manualCandidate.ts';
let input=''; for await (const chunk of process.stdin) input+=chunk;
const p=JSON.parse(input);
if (!parseManualCatalog(p.catalog,p.draft) ||
    !parseManualCandidate(p.candidate,p.draft,p.list,p.input,'owner',p.catalog)) process.exit(1);
"""
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=root,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
