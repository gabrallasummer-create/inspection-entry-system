"""Register the WPS sync model's metadata for Alembic autogenerate (M5-b-1, P1).

Why a separate registration module
----------------------------------
``WpsSyncBase`` is declared in ``src.adapters.wps.sync_log``. Importing it straight into
``migrations/env.py`` would technically work, but every import site would then silently become
a place where "which metadata reaches ``target_metadata``" is decided, and a missing one would
look identical to a present one. Keeping registration in one named module beside its siblings
(``model_tables`` / ``extraction_tables`` / ``judgment_tables``) makes the requirement
assertable by name -- ``tests/contract/test_migrations_autogenerate.py`` parses exactly that
set out of ``env.py``.

What this module deliberately is NOT
------------------------------------
It defines **no table** and **no column**: ``WpsSyncOperation`` stays declared in
``sync_log.py``, which remains the single source of truth for that schema. Duplicating the
declaration here would create two definitions that can drift apart, and the drift would not be
visible to the reflection-based key-set tests (they compare the database against the ORM, not
the ORM against itself).

Why the separate ``MetaData`` matters here
------------------------------------------
``WpsSyncBase`` is intentionally **not** a subclass of ``src.infrastructure.db.base.Base``
(M5-a §11.6, guarded by G1). Because of that it is *absent* from ``Base.metadata``, so leaving
it unregistered would make autogenerate report the table as "in the database but not in the
model" -- i.e. propose a ``remove_table`` for it as soon as it exists anywhere.

M5-c: the same rule applies to the confirmation table
-----------------------------------------------------
``WpsConfirmationBase`` (declared in ``src.adapters.wps.confirmation_record``) is a **third**
independent ``MetaData``, neither ``Base`` nor ``WpsSyncBase``. It is re-exported from this one
named module for the same reason ``WpsSyncBase`` is: registration must be assertable by name,
and an unregistered independent metadata silently turns into a destructive ``remove_table``.
Re-exporting changes **no** identity -- ``WpsSyncBase`` stays the very class object defined in
``sync_log.py`` (G6 asserts exactly that), and this module still declares no table or column.
"""

from src.adapters.wps.confirmation_record import WpsConfirmationBase
from src.adapters.wps.sync_log import WpsSyncBase

__all__ = ["WpsConfirmationBase", "WpsSyncBase"]
