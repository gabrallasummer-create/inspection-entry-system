"""Explicit offline local authority maintenance; never starts a server.

operator_label is an administrator's audit declaration, not authenticated identity.
No command can insert authentication observations. Actual deployment is separate.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from src.application.wps_confirmation_record import ConfirmationAction, ConfirmationDomain
from src.application.wps_local_authority_sources import AuthoritySourcesConfig
from src.application.wps_local_roster_actor import RosterGrant
from src.infrastructure.wps_authentication_archive import SQLiteAuthenticationArchive
from src.infrastructure.wps_roster_sqlite_store import (
    AuthorityStoreUnavailable,
    SQLiteRosterStore,
    _parse,
)


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError("nonfinite JSON")


def _load_grants(path: Path) -> tuple[RosterGrant, ...]:
    # Bounded read, not stat-then-unbounded-read.
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("input too large")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    if not isinstance(data, list) or len(data) > 1000:
        raise ValueError("invalid grant list")
    fields = {
        "company_id",
        "actor_id",
        "actor_source",
        "action",
        "domain",
        "subject_digest",
        "scope",
        "enabled",
        "not_before",
        "expires_at",
    }
    grants = []
    for item in data:
        if not isinstance(item, dict) or set(item) != fields:
            raise ValueError("invalid grant fields")
        scope = item["scope"]
        if (
            not isinstance(scope, list)
            or any(not isinstance(x, str) for x in scope)
            or len(set(scope)) != len(scope)
        ):
            raise ValueError("invalid scope")
        grants.append(
            RosterGrant(
                item["company_id"],
                item["actor_id"],
                item["actor_source"],
                ConfirmationAction(item["action"]),
                ConfirmationDomain(item["domain"]),
                item["subject_digest"],
                frozenset(scope),
                item["enabled"],
                _parse(item["not_before"]),
                _parse(item["expires_at"]),
            )
        )
    return tuple(grants)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["init-roster", "init-archive", "publish-roster", "check"]
    )
    for key in ["roster", "archive", "company-id", "app-id", "origin", "redirect-uri"]:
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--grants")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--operator-label")
    parser.add_argument("--reason")
    parser.add_argument("--published-at")
    args = parser.parse_args(argv)
    try:
        config = AuthoritySourcesConfig(
            company_id=args.company_id,
            app_id=args.app_id,
            origin=args.origin,
            redirect_uri=args.redirect_uri,
        )
        roster_path, archive_path = Path(args.roster), Path(args.archive)
        if roster_path == archive_path:
            raise ValueError("stores must differ")
        # Validate both path shapes without touching either file.
        SQLiteRosterStore(roster_path, config.namespace)
        SQLiteAuthenticationArchive(archive_path, config.namespace)
        if args.command == "init-roster":
            SQLiteRosterStore.initialize_new(roster_path, config.namespace)
        elif args.command == "init-archive":
            SQLiteAuthenticationArchive.initialize_new(archive_path, config.namespace)
        elif args.command == "publish-roster":
            if any(
                x is None
                for x in [
                    args.grants,
                    args.expected_revision,
                    args.operator_label,
                    args.reason,
                    args.published_at,
                ]
            ):
                raise ValueError("missing publish arguments")
            grants = _load_grants(Path(args.grants))
            store = SQLiteRosterStore.open_existing(roster_path, config.namespace)
            revision = store.publish(
                expected_revision=args.expected_revision,
                new_grants=grants,
                operator_label=args.operator_label,
                reason=args.reason,
                published_at=_parse(args.published_at),
            )
            # Return only revision and a self-consistency digest; never roster entries.
            with store._transaction(write=False) as c:
                digest = c.execute(
                    "SELECT content_digest FROM revision WHERE revision=?", (revision,)
                ).fetchone()[0]
            print(json.dumps({"revision": revision, "content_digest": digest}))
        else:
            roster = SQLiteRosterStore.open_existing(roster_path, config.namespace)
            with roster._transaction(write=False) as c:
                roster._current(c)
            SQLiteAuthenticationArchive.open_existing(archive_path, config.namespace)
        return 0
    except (AuthorityStoreUnavailable, ValueError, TypeError, OSError, OverflowError, KeyError):
        print("LOCAL_AUTHORITY_COMMAND_REJECTED")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
