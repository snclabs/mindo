"""Bringing the schema of the database up to date.

Every change is a numbered SQL file in migrations/. They are applied in order, each in a
transaction of its own: one that fails leaves nothing behind, and the next start goes on
from there. There is no way back.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources

import psycopg

from mindo.redact import Redactor
from mindo.store.problems import StoreError, said

_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
_CONNECT_SECONDS = 10
_LOCK_SECONDS = 120.0
# Whoever brings the schema up to date holds this lock; any number that nobody else uses.
_LOCK = 0x6D696E646F


@dataclass(frozen=True)
class Migration:
    version: int
    sql: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


def migrations() -> list[Migration]:
    """The files that come with this version of mindo, in order."""
    found = []
    for file in resources.files("mindo.store").joinpath("migrations").iterdir():
        if name := _NAME.fullmatch(file.name):
            # Read as bytes and with one kind of line end: a checkout on Windows may
            # have changed them, and the file is the same one all the same.
            text = file.read_bytes().decode().replace("\r\n", "\n")
            found.append(Migration(int(name.group(1)), text))
    return sorted(found, key=lambda one: one.version)


def migrate(
    database_url: str,
    redactor: Redactor,
    *,
    files: Sequence[Migration] | None = None,
    lock_seconds: float = _LOCK_SECONDS,
) -> list[int]:
    """Bring the schema up to date; gives the versions that were applied.

    Several services start at once: one of them does it and the others wait. Raises
    StoreError, with the database as it was, when it is newer than this version of mindo or
    was made by files that are not the ones here.
    """
    known = migrations() if files is None else list(files)
    try:
        with psycopg.connect(
            database_url, autocommit=True, connect_timeout=_CONNECT_SECONDS
        ) as connection:
            limit = f"{round(lock_seconds * 1000)}ms"
            connection.execute("SELECT set_config('lock_timeout', %s, false)", (limit,))
            connection.execute("SELECT pg_advisory_lock(%s)", (_LOCK,))
            applied = _applied(connection)
            _check(applied, known)
            done = []
            for one in known:
                if one.version not in applied:
                    _apply(connection, one, redactor)
                    done.append(one.version)
            return done
    except psycopg.Error as error:
        problem = StoreError(
            f"the database cannot be used: {said(error, redactor, connecting=True)}"
        )
    # Raised out here, the error of the library does not go along with it.
    raise problem


def _applied(connection: psycopg.Connection) -> dict[int, str]:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version integer PRIMARY KEY,"
        " sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    return dict(connection.execute("SELECT version, sha256 FROM schema_migrations").fetchall())


def _check(applied: dict[int, str], known: Sequence[Migration]) -> None:
    newest = max((one.version for one in known), default=0)
    if applied and max(applied) > newest:
        raise StoreError(
            f"the database is of version {max(applied)} and this mindo knows {newest}."
            " Start the mindo that was used with it last, or a newer one."
        )
    for one in known:
        if one.version in applied and applied[one.version] != one.sha256:
            raise StoreError(
                f"the database was made with another migration {one.version:04} than the one"
                " that comes with this mindo. Nothing was changed."
            )
        if one.version not in applied and applied and one.version < max(applied):
            raise StoreError(f"migration {one.version:04} was left out of the database.")


def _apply(connection: psycopg.Connection, one: Migration, redactor: Redactor) -> None:
    try:
        with connection.transaction():
            connection.execute(one.sql.encode())
            connection.execute(
                "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                (one.version, one.sha256),
            )
        return
    except psycopg.OperationalError:
        raise  # the connection, not the file
    except psycopg.Error as error:
        problem = StoreError(
            f"migration {one.version:04} failed and was undone: {said(error, redactor)}"
        )
    raise problem
