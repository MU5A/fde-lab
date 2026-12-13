"""Install the database for a deployment without ever dropping anything.

`fde_lab.db.migrate.rebuild` drops the schema and loads it again. That is right for tests and
wrong for a deployment: run twice, it deletes every recorded review decision, and the second
deploy of the same release would be the one that loses data. `install` instead:

- creates the roles if they are missing and sets the application role's password to the
  deployment's generated secret (Day 3 used a fixed password in the source);
- creates and loads the schema in one transaction when there is none, and marks it, so a kill
  half way through leaves no schema rather than half of one;
- leaves a schema carrying this lab's mark exactly as it is;
- refuses a schema without the mark, or with another one, instead of guessing what it holds.

There is one schema version. Changing a table in place, with a release that still reads the old
shape running, is a migration problem this lab does not have yet, and `install` does not solve it.
This module runs only against a real Postgres, which this machine does not have: CI's
"One-command deploy" job is what proves it.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import psycopg
from psycopg import sql

from ..datagen import generate_all
from ..db.migrate import OWNER_ROLE, SCHEMA, ensure_roles, load_dataset, schema_sql

SCHEMA_VERSION = 1


class DatabaseRefused(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def mark(seed: int) -> str:
    return f"fde-lab schema {SCHEMA_VERSION}, seed {seed}"


def current_mark(conn: psycopg.Connection) -> tuple[bool, str | None]:
    row = conn.execute(
        "SELECT obj_description(oid, 'pg_namespace') FROM pg_namespace WHERE nspname = %s",
        (SCHEMA,),
    ).fetchone()
    return (row is not None, row[0] if row else None)


def install(admin_dsn: str, seed: int, app_password: str) -> str:
    """Returns "created" or "kept". Raises DatabaseRefused for a schema it does not recognise,
    or a database it cannot reach. The error never carries the connection string."""
    try:
        return _install(admin_dsn, seed, app_password)
    except psycopg.OperationalError as exc:
        raise DatabaseRefused("database_unreachable") from exc


def _install(admin_dsn: str, seed: int, app_password: str) -> str:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        exists, found = current_mark(conn)
        if exists and found != mark(seed):
            code = "schema_unrecognised" if found is None else "schema_other_version"
            raise DatabaseRefused(code)
        ensure_roles(conn, app_password)
        if exists:
            return "kept"
        with tempfile.TemporaryDirectory() as tmp:
            data = generate_all(seed, Path(tmp))
        with conn.transaction():
            conn.execute(
                sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(
                    sql.Identifier(SCHEMA), sql.Identifier(OWNER_ROLE)
                )
            )
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(OWNER_ROLE)))
            conn.execute(schema_sql())
            load_dataset(conn, data)
            conn.execute(
                sql.SQL("COMMENT ON SCHEMA {} IS {}").format(
                    sql.Identifier(SCHEMA), sql.Literal(mark(seed))
                )
            )
        return "created"
