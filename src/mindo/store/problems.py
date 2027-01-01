"""What can go wrong with the database, said without its password."""

import psycopg

from mindo.redact import Redactor


class StoreError(Exception):
    """The database could not do what was asked. Nothing was written, unless it is Unsure."""

    refused = False  # whether it was there and would not do it: it will not the next time


class Unsure(StoreError):
    """The connection was lost while the database was asked to keep what was written. It may
    have been kept or not; whoever writes has to look before writing it again."""


def said(error: Exception, redactor: Redactor, *, connecting: bool = False) -> str:
    """What the database or its library says went wrong, on one line."""
    if connecting and isinstance(error, psycopg.ProgrammingError) and error.sqlstate is None:
        # The library could not read the address. It says where, and shows the piece.
        return "database_url is not an address of a PostgreSQL database that can be read"
    words = error.diag.message_primary if isinstance(error, psycopg.Error) else None
    return " ".join(redactor.text(words or str(error)).split()) or type(error).__name__
