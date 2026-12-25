"""Role snapshots import explicit assignments and refuse invalid persisted data."""

import pytest

from src.application.roles import Role, RoleMappingUnavailable
from src.infrastructure.wps_role_mapping import DirectoryRole, LocalWpsRoleMapping


def test_replace_directory_snapshot_and_remove_assignments(tmp_path):
    path = tmp_path / "roles.json"
    mapping = LocalWpsRoleMapping(path)
    mapping.replace_snapshot(
        [
            DirectoryRole("company-a", "active", "operator"),
            DirectoryRole("company-a", "departed", "reviewer"),
            DirectoryRole("company-b", "active", "admin"),
        ]
    )
    reopened = LocalWpsRoleMapping(path)
    assert reopened.lookup(company_id="company-a", user_id="active") is Role.OPERATOR
    assert reopened.lookup(company_id="company-b", user_id="active") is Role.ADMIN

    mapping.replace_snapshot([DirectoryRole("company-a", "active", "viewer")])
    assert reopened.lookup(company_id="company-a", user_id="active") is Role.VIEWER
    assert reopened.lookup(company_id="company-a", user_id="departed") is None
    assert reopened.lookup(company_id="company-b", user_id="active") is None
    mapping.replace_snapshot([])
    assert reopened.lookup(company_id="company-a", user_id="active") is None


@pytest.mark.parametrize(
    "invalid",
    [
        DirectoryRole("company", "user", "admin"),  # duplicate identity
        DirectoryRole("company", "other", "owner"),
        DirectoryRole("company", "", "viewer"),
    ],
)
def test_rejected_import_leaves_current_snapshot(tmp_path, invalid):
    path = tmp_path / "roles.json"
    mapping = LocalWpsRoleMapping(path)
    active = DirectoryRole("company", "user", "viewer")
    mapping.replace_snapshot([active])
    with pytest.raises(ValueError):
        mapping.replace_snapshot([active, invalid])
    assert mapping.lookup(company_id="company", user_id="user") is Role.VIEWER


@pytest.mark.parametrize(
    "content",
    [
        None,
        b"\xff",
        b'{"company": "user"}',
        b'[["company", "user", "admin"], ["company", "user", "viewer"]]',
        b'[["company", "user", "admin"], ["company", "other", "unknown"]]',
        b'[["company", "user", null]]',
    ],
)
def test_unavailable_or_malformed_snapshot_fails_closed(tmp_path, content):
    path = tmp_path / "roles.json"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(RoleMappingUnavailable):
        LocalWpsRoleMapping(path).lookup(company_id="company", user_id="user")
