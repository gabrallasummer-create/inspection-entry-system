from datetime import datetime

import pytest
from sqlalchemy import select

from src.application.audit_service import AuditEvent, AuditService
from src.infrastructure.db.audit_tables import AuditLog


def test_audit_summary_drops_unapproved_keys_nested_values_and_unknown_unit(demo_factory):
    with demo_factory.begin() as session:
        AuditService.append(
            session,
            event=AuditEvent.FIELD_EDIT,
            resource_type="field",
            resource_id="field-1",
            actor="operator",
            before={"normalized_value": "2.5E-8", "unit": "ppm", "qualifier": "<"},
            after={
                "normalized_value": {"secret": "nested-fixture"},
                "unit": "fixture-cookie",
                "raw_text": "fixture-access",
                "edited_by_human": True,
            },
        )
    with demo_factory() as session:
        event = session.scalars(select(AuditLog)).one()
        assert event.before == {"normalized_value": "2.5E-8", "unit": "ppm", "qualifier": "<"}
        assert event.after == {"unit": "[redacted]", "edited_by_human": True}


def test_append_uses_callers_transaction_and_list_validates_bounds(demo_factory):
    with demo_factory() as session:
        AuditService.append(
            session,
            event=AuditEvent.LOGIN,
            resource_type="user",
            resource_id="operator",
            actor="operator",
            company_id="test-company",
            after={"action": "signed_in"},
        )
        session.flush()
        session.rollback()

    service = AuditService(demo_factory)
    scope = {"owner_user_id": "operator", "company_id": "test-company"}
    assert service.list_events(**scope) == []
    with pytest.raises(ValueError, match="pagination"):
        service.list_events(**scope, limit=101)
    with pytest.raises(ValueError, match="time zone"):
        service.list_events(**scope, from_time=datetime(2026, 1, 1))
