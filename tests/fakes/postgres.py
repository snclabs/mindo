"""A PostgreSQL server for the tests, in a container of its own on this machine."""

import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

# The version that deploy/compose.yaml uses, down to the build.
IMAGE = "postgres@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5"
LABEL = "mindo.test.process"
_MOST_DATABASES = 8
PASSWORD = "Pg7Kx9Lm2Zq4Rt6Y"  # noqa: S105 - of a server that lives as long as the tests


def docker(*arguments: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["docker", *arguments],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"docker {arguments[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def _alive(process: str) -> bool:
    try:
        os.kill(int(process), 0)
    except ProcessLookupError:
        return False
    except ValueError, PermissionError:
        return True
    return True


def remove_what_was_left() -> None:
    """Remove the servers of test runs that were cut off. Only those carry the label."""
    listed = docker("ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.ID}}")
    for container in listed.split():
        process = docker(
            "inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', container
        )
        if not _alive(process):
            docker("rm", "-f", container)


class Server:
    def __init__(self, port: int, container: str) -> None:
        self.port = port
        self.container = container
        self._made: list[str] = []

    @contextmanager
    def silent(self) -> Iterator[None]:
        """Meanwhile the server is there and does nothing at all."""
        docker("pause", self.container)
        try:
            yield
        finally:
            docker("unpause", self.container)

    def url(self, database: str, password: str = PASSWORD) -> str:
        return f"postgresql://mindo:{password}@127.0.0.1:{self.port}/{database}"

    def run(self, statement: str) -> None:
        with psycopg.connect(self.url("postgres"), autocommit=True) as connection:
            connection.execute(statement.encode())

    def new_database(self, template: str = "template1") -> str:
        # It all lies in memory. Those of tests that are long over make room.
        while len(self._made) >= _MOST_DATABASES:
            self.run(f"DROP DATABASE IF EXISTS {self._made.pop(0)} WITH (FORCE)")
        name = f"t_{uuid.uuid4().hex}"
        self._made.append(name)
        self.run(f"CREATE DATABASE {name} TEMPLATE {template}")
        return name

    def break_connections(self, database: str) -> None:
        """End every connection to it, as a restart of the server does."""
        self.run(
            f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{database}'"  # noqa: S608
        )


@contextmanager
def server() -> Iterator[Server]:
    remove_what_was_left()
    # fsync is off: what is in there does not have to outlive anything.
    container = docker(
        *("run", "-d", "--rm", "--label", f"{LABEL}={os.getpid()}"),
        *("--publish", "127.0.0.1::5432", "--tmpfs", "/var/lib/postgresql"),
        *("--memory", "512m", "--cpus", "1"),
        *("-e", "POSTGRES_USER=mindo", "-e", f"POSTGRES_PASSWORD={PASSWORD}"),
        *(IMAGE, "-c", "fsync=off", "-c", "max_connections=50", "-c", "max_wal_size=64MB"),
    )
    try:
        port = int(docker("port", container, "5432/tcp").splitlines()[0].rpartition(":")[2])
        started = Server(port, container)
        for _ in range(300):
            try:
                started.run("SELECT 1")
                break
            except psycopg.OperationalError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"PostgreSQL did not start: {docker('logs', container)}")
        yield started
    finally:
        docker("rm", "-f", container)
