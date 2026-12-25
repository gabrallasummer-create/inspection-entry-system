import json
import os
import stat
from pathlib import Path

import pytest

from scripts.wps_role_snapshot import main
from src.application.roles import Role
from src.infrastructure.wps_role_mapping import LocalWpsRoleMapping


def test_validate_csv_publish_atomically_and_inspect(tmp_path, capsys):
    source = tmp_path / "roles.csv"
    source.write_text(
        "company_id,user_id,role\r\n"
        'example-company,"sample,user",operator\r\n'
        "example-company,other,reviewer\r\n"
        "example-company,third,admin\r\n"
        "second-company,other,admin\r\n",
        encoding="utf-8-sig",
    )
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "snapshot.json"
    old = '[["example-company","departed","viewer"]]'
    target.write_text(old, encoding="utf-8")
    target.chmod(0o644)

    assert main(["validate", str(source)]) == 0
    assert target.read_text() == old
    with target.open() as old_snapshot:
        assert main(["publish", str(source), str(target)]) == 0
        assert old_snapshot.read() == old
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(private.iterdir()) == [target]
    mapping = LocalWpsRoleMapping(target)
    assert mapping.lookup(company_id="example-company", user_id="sample,user") is Role.OPERATOR
    assert mapping.lookup(company_id="example-company", user_id="departed") is None

    before = target.stat()
    assert main(["inspect", str(target)]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {"total": 4, "admin": 2, "operator": 1, "reviewer": 1, "viewer": 0}
    assert err == ""
    assert target.stat().st_mtime_ns == before.st_mtime_ns


def test_publish_empty_json_as_full_revocation(tmp_path, capsys):
    source = tmp_path / "source.json"
    source.write_text("[]", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "snapshot.json"
    assert main(["validate", str(source)]) == 0
    old_mask = os.umask(0o777)
    try:
        assert main(["publish", str(source), str(target)]) == 0
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert main(["inspect", str(target)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "total": 0,
        "admin": 0,
        "operator": 0,
        "reviewer": 0,
        "viewer": 0,
    }


@pytest.mark.parametrize(
    ("extension", "content"),
    [
        ("csv", b"company_id,user_id,role\ncompany,synthetic,admin\ncompany,synthetic,viewer\n"),
        ("csv", b"company_id,user_id,role,extra\n"),
        ("csv", b"company_id,user_id,role\ncompany,user,admin,extra\n"),
        ("csv", b'company_id,user_id,role\ncompany,"synthetic,admin\n'),
        ("json", b'[["company","synthetic","owner"]]'),
        ("json", b'[["","synthetic","operator"]]'),
        ("json", json.dumps([["company", "x" * 257, "operator"]]).encode()),
        ("json", b'[["company",5,"operator"]]'),
        ("json", rb'[["company","\ud800","operator"]]'),
        ("json", b'{"company":"synthetic"}'),
        ("json", b"\xff"),
    ],
)
def test_invalid_validate_and_publish_do_not_disclose_or_replace(
    tmp_path, capsys, extension, content
):
    source = tmp_path / f"source.{extension}"
    source.write_bytes(content)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "snapshot.json"
    prior = b'[["example-company","prior","operator"]]'
    target.write_bytes(prior)
    assert main(["validate", str(source)]) == 1
    assert main(["publish", str(source), str(target)]) == 1
    assert target.read_bytes() == prior
    assert list(private.iterdir()) == [target]
    out, err = capsys.readouterr()
    assert out == ""
    assert err.splitlines() == ["WPS_ROLE_SNAPSHOT_REJECTED"] * 2


def test_publish_refuses_public_or_symlinked_destination(tmp_path):
    source = tmp_path / "source.json"
    source.write_text("[]", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    public = tmp_path / "public"
    public.mkdir()
    public.chmod(0o755)
    assert main(["publish", str(source), str(public / "snapshot.json")]) == 1
    assert not list(public.iterdir())

    target = private / "snapshot.json"
    target.symlink_to(source)
    assert main(["publish", str(source), str(target)]) == 1
    assert target.is_symlink()
    parent_alias = tmp_path / "alias"
    parent_alias.symlink_to(private, target_is_directory=True)
    assert main(["publish", str(source), str(parent_alias / "new.json")]) == 1
    assert not (private / "new.json").exists()


def test_atomic_replace_failure_preserves_previous_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text("[]", encoding="utf-8")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    target = private / "snapshot.json"
    target.write_text('[["c","u","admin"]]', encoding="utf-8")
    prior = target.read_bytes()

    def refuse_replace(staged, destination):
        assert destination == target
        assert stat.S_IMODE(staged.stat().st_mode) == 0o600
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", refuse_replace)
    assert main(["publish", str(source), str(target)]) == 1
    assert target.read_bytes() == prior
    assert list(private.iterdir()) == [target]


@pytest.mark.parametrize("content", [None, '["synthetic-secret"]', '[["a","u","invalid-role"]]'])
def test_inspect_failure_is_nonzero_and_redacted(tmp_path, capsys, content):
    target = tmp_path / "snapshot.json"
    if content is not None:
        target.write_text(content, encoding="utf-8")
    assert main(["inspect", str(target)]) == 1
    assert capsys.readouterr() == ("", "WPS_ROLE_SNAPSHOT_REJECTED\n")
