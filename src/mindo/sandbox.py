"""The workspaces: for every task a place of its own where commands run and files lie.

A workspace is a container without rights, in which nothing of mindo is to be found: no
secrets, no files of this machine, and no way out but the proxy. What a command does in it
cannot be foreseen, and need not be.

The files lie in a volume and stay until some time after the task is over. The container is
there only while somebody works on the task.
"""

import asyncio
import base64
import io
import json
import logging
import posixpath
import shutil
import struct
import tarfile
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg

from mindo.egress import Pass
from mindo.store import Store, StoreError
from mindo.tasks import UNFINISHED

_LOG = logging.getLogger(__name__)
_API = "/v1.48"
_SECONDS = 60.0
WORK = "/work"
_USER = 10001
_LONGEST_OUTPUT = 8_000  # of its beginning, and as much of its end
_MOST_OUTPUT = 100_000_000
_LONGEST_READ = 1_000_000
_LONGEST_WRITE = 10_000_000
_MOST_FILES = 10_000
_PROXY_NAME = "egress-proxy"
# How Docker writes what kind of file something is.
_DIRECTORY, _LINK, _NOT_A_FILE = 1 << 31, 1 << 27, 0x8F280000


Transaction = Callable[[], AbstractAsyncContextManager[psycopg.AsyncConnection]]


class DockerError(Exception):
    """Docker cannot be used, or has refused something."""


class NotInWorkspace(ValueError):
    """A path that is none of a file in the workspace."""


class Docker:
    """The Docker that runs on this machine."""

    def __init__(self, path: str = "/var/run/docker.sock") -> None:
        transport = httpx.AsyncHTTPTransport(uds=path)
        # Whatever proxy this process is told to use is not for talking to Docker.
        self._http = httpx.AsyncClient(
            transport=transport, base_url="http://docker", timeout=_SECONDS, trust_env=False
        )
        logging.getLogger("httpx").setLevel(logging.WARNING)

    async def close(self) -> None:
        await self._http.aclose()

    async def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: Mapping[str, str] | None = None,
        content: bytes | None = None,
        fine: tuple[int, ...] = (),
    ) -> httpx.Response:
        """One request. Raises DockerError for every answer that is an error and not fine."""
        try:
            response = await self._http.request(
                method, _API + path, json=body, content=content, params=dict(query or {})
            )
        except httpx.HTTPError as error:
            raise DockerError(f"Docker cannot be reached: {type(error).__name__}") from None
        if response.status_code >= 400 and response.status_code not in fine:
            raise DockerError(f"Docker refuses {method} {path}: {_why(response)}")
        return response

    async def stream(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: Mapping[str, str] | None = None,
    ) -> AsyncIterator[bytes]:
        """What comes back, bit by bit, for as long as it takes."""
        try:
            async with self._http.stream(
                method,
                _API + path,
                json=body,
                params=dict(query or {}),
                timeout=httpx.Timeout(_SECONDS, read=None),
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    raise DockerError(f"Docker refuses {method} {path}: {_why(response)}")
                async for some in response.aiter_raw():
                    yield some
        except httpx.HTTPError as error:
            raise DockerError(f"Docker cannot be reached: {type(error).__name__}") from None


def _why(response: httpx.Response) -> str:
    try:
        return str(response.json()["message"])[:500]
    except ValueError, KeyError, TypeError:
        return f"status {response.status_code}"


@dataclass(frozen=True)
class Limits:
    memory: int = 2 * 1024**3
    processors: float = 2.0
    processes: int = 512
    scratch: int = 512 * 1024**2  # of /tmp, which is gone with the container


@dataclass(frozen=True)
class Ran:
    """What came of a command. exit is None when it was ended before it was done."""

    exit: int | None
    output: str
    ended: str | None = None


class _Output:
    """The beginning and the end of what a command says."""

    def __init__(self) -> None:
        self.size = 0
        self._head = bytearray()
        self._tail = bytearray()

    def add(self, some: bytes) -> None:
        self.size += len(some)
        room = _LONGEST_OUTPUT - len(self._head)
        self._head += some[:room]
        self._tail += some[room:] if room < len(some) else b""
        del self._tail[:-_LONGEST_OUTPUT]

    def text(self) -> str:
        left_out = self.size - len(self._head) - len(self._tail)
        middle = f"\n(… {left_out} bytes are left out …)\n".encode() if left_out else b""
        return (bytes(self._head) + middle + bytes(self._tail)).decode("utf-8", "replace")


def inside(path: str) -> str:
    """The path in the container of a file in the workspace, given from its top."""
    if "\0" in path:
        raise NotInWorkspace("a path cannot have a zero character in it")
    whole = posixpath.normpath(posixpath.join(WORK, path or "."))
    if ".." in path.split("/") or (whole != WORK and not whole.startswith(WORK + "/")):
        raise NotInWorkspace(f"{path[:200]} is not in the workspace")
    return whole


class Workspace:
    """The workspace of one task, while it is open."""

    def __init__(self, owner: Workspaces, task: int, number: int, container: str) -> None:
        """number is that of the sandbox, which is another one each time a workspace is
        opened. The container is known by its ID: should somebody else have opened this
        workspace meanwhile, nothing here touches theirs."""
        self.task = task
        self.number = number
        self.name = owner.name_of(task, number)
        self._owner = owner
        self._docker = owner.docker
        self._container = container
        # One command at a time: one that was approved shares the place with no other.
        self._one = asyncio.Lock()
        self._clean = True  # nothing runs in it that was not asked for just now

    async def run(self, command: str, *, seconds: float = 600.0, access: Pass | None = None) -> Ran:
        """Run a command in a shell. When its time is up it is ended, with all it has begun.

        With an access of its own the command reaches what was approved for it, and nothing
        else that runs here does, before it or after it.
        """
        async with self._one:
            return await self._run(command, seconds, access)

    async def _run(self, command: str, seconds: float, access: Pass | None) -> Ran:
        if access is not None or not self._clean:
            await self.end_everything()
        before = await self._last_refusal()
        env = [] if access is None else self._owner.ways_out(access)
        self._clean = False
        try:
            ran = await self._shell(["sh", "-c", command], env, seconds)
        except BaseException:  # also when it is cancelled: the command does not go on
            await asyncio.shield(self._end_if_possible())
            raise
        if ran.ended is not None or access is not None:
            await self.end_everything()
        self._clean = True
        said = ran.output
        for host in await self._refused_since(before):
            said += f"\n(mindo: {host} is not an allowed host, or cannot be reached from here)"
        return Ran(ran.exit, said, ran.ended)

    async def _shell(self, command: list[str], env: list[str], seconds: float) -> Ran:
        """Run a program in the container. Where it cannot even be begun, because something
        fills the container or has brought it down, all of that is ended first."""
        why = ""
        for last in (False, True):
            output = _Output()
            made = await self._docker.call(
                "POST",
                f"/containers/{self._container}/exec",
                {"AttachStdout": True, "AttachStderr": True, "Cmd": command, "Env": env},
                fine=(409,),  # the container does not run
            )
            if made.status_code == 409:
                why = _why(made)
            else:
                number = made.json()["Id"]
                try:
                    async with asyncio.timeout(seconds):
                        await self._listen(number, output)
                except TimeoutError:
                    ended = f"It was not done within {seconds:g} seconds and was ended."
                    return Ran(None, output.text(), ended)
                if output.size > _MOST_OUTPUT:
                    return Ran(None, output.text(), "It said far too much and was ended.")
                about = (await self._docker.call("GET", f"/exec/{number}/json")).json()
                if about["Pid"]:
                    return Ran(about["ExitCode"], output.text())
                why = output.text()
            # It never ran: to begin it once more does nothing twice.
            if not last:
                await self.end_everything()
        raise DockerError(f"no command can be begun in the workspace: {why[:300]}")

    async def _listen(self, number: str, output: _Output) -> None:
        """Take in what the command says; Docker sends it in pieces with a head each."""
        rest = b""
        left = 0
        start = self._docker.stream(
            "POST", f"/exec/{number}/start", {"Detach": False, "Tty": False}
        )
        async for some in start:
            rest += some
            while rest:
                if left:
                    output.add(rest[:left])
                    left, rest = left - len(rest[:left]), rest[left:]
                elif len(rest) >= 8:
                    (left,) = struct.unpack(">I", rest[4:8])
                    rest = rest[8:]
                else:
                    break
            if output.size > _MOST_OUTPUT:
                return

    async def _end_if_possible(self) -> None:
        try:
            await self.end_everything()
        except DockerError as error:  # it is done before the next command
            _LOG.warning("what runs for task %s is not ended: %s", self.task, error)

    async def close(self) -> None:
        """Nobody works on the task for now: only its files stay."""
        await self._owner.clear(self.task, self.number)

    async def end_everything(self) -> None:
        """End whatever runs in the workspace. Its files stay."""
        await self._docker.call("POST", f"/containers/{self._container}/restart", query={"t": "0"})
        self._clean = True

    async def _last_refusal(self) -> int:
        async with self._owner.store.transaction() as connection:
            found = await connection.execute(
                "SELECT coalesce(max(id), 0) FROM egress_log WHERE task_id = %s", (self.task,)
            )
            (number,) = await found.fetchone() or (0,)
            return int(number)

    async def _refused_since(self, number: int) -> list[str]:
        async with self._owner.store.transaction() as connection:
            found = await connection.execute(
                "SELECT DISTINCT host FROM egress_log WHERE task_id = %s AND id > %s"
                " AND NOT allowed ORDER BY host LIMIT 10",
                (self.task, number),
            )
            return [str(host) for (host,) in await found.fetchall()]

    async def _look(self, path: str) -> dict[str, Any] | None:
        """What is at a path in the container; None for nothing."""
        response = await self._docker.call(
            "HEAD",
            f"/containers/{self._container}/archive",
            query={"path": path},
            fine=(404, 500),
        )
        if response.status_code == 404:
            return None
        if response.status_code == 500:  # a link that leads back to itself
            raise NotInWorkspace(f"{path.removeprefix(WORK + '/')[:200]} cannot be looked at")
        told = base64.b64decode(response.headers["X-Docker-Container-Path-Stat"])
        found: dict[str, Any] = json.loads(told)
        return found

    async def _way_to(self, path: str) -> str:
        """The path in the container, when all on the way to it are folders and none is a
        link: that might lead out of the workspace."""
        whole = inside(path)
        way = WORK
        for step in posixpath.relpath(whole, WORK).split("/")[:-1]:
            way = f"{way}/{step}"
            found = await self._look(way)
            if found is None:
                break
            if not found["mode"] & _DIRECTORY:
                raise NotInWorkspace(f"{way.removeprefix(WORK + '/')} is not a folder")
        return whole

    async def read(self, path: str) -> bytes:
        whole = await self._way_to(path)
        found = await self._look(whole)
        if found is None:
            raise NotInWorkspace(f"there is no file {path[:200]}")
        if found["mode"] & _NOT_A_FILE:
            raise NotInWorkspace(f"{path[:200]} is not a regular file")
        if found["size"] > _LONGEST_READ:
            raise NotInWorkspace(
                f"{path[:200]} has {found['size']} bytes; no more than {_LONGEST_READ} are read."
                " Take a part of it with a command."
            )
        packed = b""
        async for some in self._docker.stream(
            "GET", f"/containers/{self._container}/archive", query={"path": whole}
        ):
            packed += some
            if len(packed) > _LONGEST_READ + 100_000:
                raise NotInWorkspace(f"{path[:200]} grows while it is read")
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
            one = archive.next()
            inner = archive.extractfile(one) if one is not None and one.isreg() else None
            if inner is None:
                raise NotInWorkspace(f"{path[:200]} is not a regular file")
            return inner.read()

    async def write(self, path: str, content: bytes) -> None:
        """Write a file, with the folders it lies in. What was there is replaced, and who
        may read or run it stays as it was."""
        whole = await self._way_to(path)
        if whole == WORK:
            raise NotInWorkspace("a name for the file is missing")
        if len(content) > _LONGEST_WRITE:
            raise NotInWorkspace(f"no more than {_LONGEST_WRITE} bytes are written at once")
        found = await self._look(whole)
        if found is not None and found["mode"] & _DIRECTORY:
            raise NotInWorkspace(f"{path[:200]} is a folder")
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w") as archive:
            steps = posixpath.relpath(whole, WORK).split("/")
            for count in range(1, len(steps)):
                folder = "/".join(steps[:count])
                if await self._look(f"{WORK}/{folder}") is None:
                    one = tarfile.TarInfo(folder)
                    one.type, one.mode, one.uid, one.gid = tarfile.DIRTYPE, 0o755, _USER, _USER
                    archive.addfile(one)
            one = tarfile.TarInfo("/".join(steps))
            regular = found is not None and not found["mode"] & _NOT_A_FILE
            mode = found["mode"] & 0o777 if found is not None and regular else 0o644
            one.size, one.mode, one.uid, one.gid = len(content), mode, _USER, _USER
            archive.addfile(one, io.BytesIO(content))
        await self._docker.call(
            "PUT",
            f"/containers/{self._container}/archive",
            query={"path": WORK},
            content=packed.getvalue(),
        )

    async def listing(self, path: str = "") -> str:
        whole = await self._way_to(path)
        found = await self._look(whole)
        if found is None:
            raise NotInWorkspace(f"there is no folder {path[:200]}")
        if found["mode"] & _LINK:
            raise NotInWorkspace(f"{path[:200]} is a link")
        return (await self._shell(["ls", "-lAp", "--", whole], [], _SECONDS)).output

    async def take_out(self, path: str, to: Path, *, most_bytes: int = 200_000_000) -> list[Path]:
        """Copy a file or a folder out of the workspace, into a new folder that is made for
        it. Only regular files come along: no links, no devices, and nothing that would lie
        anywhere else. Gives the files."""
        whole = await self._way_to(path)
        if await self._look(whole) is None:
            raise NotInWorkspace(f"there is no file {path[:200]}")
        with tempfile.TemporaryFile() as packed:
            size = 0
            async for some in self._docker.stream(
                "GET", f"/containers/{self._container}/archive", query={"path": whole}
            ):
                size += len(some)
                if size > most_bytes:
                    raise NotInWorkspace(f"{path[:200]} is larger than {most_bytes} bytes")
                packed.write(some)
            packed.seek(0)
            return await asyncio.to_thread(_unpack_all, packed, to, most_bytes)


def _unpack_all(packed: Any, to: Path, most_bytes: int) -> list[Path]:
    """All of it, or nothing."""
    to.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    aside = Path(tempfile.mkdtemp(prefix=".taking-", dir=to.parent))
    try:
        taken = _unpack(packed, aside, most_bytes)
        if to.exists():
            raise FileExistsError(f"{to} is there already")
        aside.rename(to)
    except BaseException:
        shutil.rmtree(aside, ignore_errors=True)
        raise
    return [to / one.relative_to(aside) for one in taken]


def _unpack(packed: Any, to: Path, most_bytes: int) -> list[Path]:
    taken: list[Path] = []
    size = 0
    with tarfile.open(fileobj=packed) as archive:
        for seen, one in enumerate(archive):
            if seen >= _MOST_FILES:
                raise NotInWorkspace(f"there are more than {_MOST_FILES} files")
            steps = [step for step in one.name.split("/") if step not in ("", ".")]
            if not one.isreg() or one.issparse() or ".." in steps or not steps:
                continue
            size += one.size
            if size > most_bytes:
                raise NotInWorkspace(f"it is larger than {most_bytes} bytes")
            target = to.joinpath(*steps)
            inner = archive.extractfile(one)
            if inner is None or target.exists():
                continue
            # Nothing but these folders and files is ever made here: there is no link that
            # one of them could go through.
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open("xb") as file:
                target.chmod(0o600)
                while some := inner.read(1 << 20):
                    file.write(some)
            taken.append(target)
    return taken


class Workspaces:
    """Makes the workspaces of the tasks, and clears them away."""

    def __init__(
        self,
        store: Store,
        docker: Docker,
        *,
        proxy: str,
        proxy_port: int = 3128,
        name: str = "mindo",
        limits: Limits | None = None,
    ) -> None:
        """proxy is the container the proxy runs in. name tells the workspaces of this
        mindo from those of another one on the same machine."""
        self.store = store
        self.docker = docker
        self._proxy = proxy
        self._port = proxy_port
        self._name = name
        self._database = ""
        self._keys: dict[int, str] = {}
        self._limits = limits or Limits()

    async def _know(self, *tasks: int) -> None:
        """Another database numbers its tasks from one on too, and one that was set back
        gives out a number twice. What is made here carries the name of the database and the
        key of the task, so that nobody comes by the files of another task."""
        async with self.store.transaction() as connection:
            found = await connection.execute("SELECT id FROM identity")
            row = await found.fetchone()
            if row is None or not row[0]:
                raise StoreError("this database has lost its name (the row in identity)")
            self._database = str(row[0])
            found = await connection.execute(
                "SELECT id, key FROM tasks WHERE id = ANY(%s)", (list(tasks),)
            )
            self._keys |= {int(task): str(key) for task, key in await found.fetchall()}

    def volume_of(self, task: int) -> str:
        return f"{self._name}-task-{task}-{self._keys[task][:16]}"

    def name_of(self, task: int, number: int) -> str:
        """Of the container and its network, which are made anew each time."""
        return f"{self.volume_of(task)}-{number}"

    def _labels(self, task: int, number: int | None = None) -> dict[str, str]:
        labels = {"mindo.instance": self._name, "mindo.database": self._database}
        labels["mindo.task"] = str(task)
        return labels if number is None else labels | {"mindo.sandbox": str(number)}

    def ways_out(self, access: Pass) -> list[str]:
        """What a command has to know to get out. This is all it is told by mindo."""
        proxy = f"http://{access.user}:{access.secret}@{_PROXY_NAME}:{self._port}"
        names = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        none = "localhost,127.0.0.1"
        return [*(f"{name}={proxy}" for name in names), f"no_proxy={none}", f"NO_PROXY={none}"]

    async def open(
        self, task: int, image: str, transaction: Transaction | None = None
    ) -> Workspace:
        """The workspace of a task, with the files that are in it already. Nothing runs in
        it: what a worker that died has begun there is ended.

        transaction is that of the lease of the task, so that only the worker that has the
        task opens its workspace, and takes it from one that had it before.
        """
        await self._know(task)
        access = Pass.new(f"task{task}")
        async with (transaction or self.store.transaction)() as connection:
            found = await connection.execute(
                "INSERT INTO sandboxes (task_id, proxy_user, proxy_secret_hash)"
                " VALUES (%s, %s, %s) RETURNING id",
                (task, access.user, access.hash),
            )
            (number,) = await found.fetchone() or (0,)
        try:
            await self._clear_before(task, number)
            container = await self._make(task, number, image, access)
            async with self.store.transaction() as connection:
                found = await connection.execute(
                    "UPDATE sandboxes SET container_id = %s WHERE id = %s"
                    " AND removed_at IS NULL RETURNING id",
                    (container, number),
                )
                if await found.fetchone() is None:
                    raise DockerError("somebody else has opened this workspace meanwhile")
        except BaseException:
            await asyncio.shield(self._clear_if_possible(task, number))
            raise
        return Workspace(self, task, number, container)

    async def _make(self, task: int, number: int, image: str, access: Pass) -> str:
        """Gives the ID of the container, which runs."""
        name, labels = self.name_of(task, number), self._labels(task, number)
        call = self.docker.call
        volume = {"Name": self.volume_of(task), "Labels": self._labels(task)}
        await call("POST", "/volumes/create", volume)
        # Isolated: in a network that is only internal this machine itself is still there,
        # with every service that listens on it.
        alone = "com.docker.network.bridge.gateway_mode_ipv"
        await call(
            "POST",
            "/networks/create",
            {
                "Name": name,
                "Internal": True,
                "Labels": labels,
                "Options": {f"{alone}4": "isolated", f"{alone}6": "isolated"},
            },
        )
        await call(
            "POST",
            f"/networks/{name}/connect",
            {"Container": self._proxy, "EndpointConfig": {"Aliases": [_PROXY_NAME]}},
        )
        made = await call(
            "POST",
            "/containers/create",
            self._container(task, number, image, access),
            query={"name": name},
        )
        container = str(made.json()["Id"])
        await call("POST", f"/containers/{container}/start")
        return container

    def _container(self, task: int, number: int, image: str, access: Pass) -> dict[str, Any]:
        limits = self._limits
        user = f"{_USER}:{_USER}"
        return {
            "Image": image,
            "Entrypoint": ["sleep"],
            "Cmd": ["infinity"],
            "User": user,
            "WorkingDir": WORK,
            "Hostname": "workspace",
            "Labels": self._labels(task, number),
            "Env": [*self.ways_out(access), f"HOME={WORK}", "LANG=C.UTF-8"],
            "HostConfig": {
                "NetworkMode": self.name_of(task, number),
                "Mounts": [{"Type": "volume", "Source": self.volume_of(task), "Target": WORK}],
                "Tmpfs": {"/tmp": f"rw,nosuid,nodev,size={limits.scratch}"},  # noqa: S108
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Privileged": False,
                "IpcMode": "private",
                "Init": True,
                "PidsLimit": limits.processes,
                "Memory": limits.memory,
                "MemorySwap": limits.memory,
                "NanoCpus": int(limits.processors * 1e9),
                "OomScoreAdj": 500,
                "RestartPolicy": {"Name": "no"},
                "LogConfig": {"Type": "none"},
            },
        }

    async def _clear_if_possible(self, task: int, number: int) -> None:
        try:
            await self.clear(task, number)
        except Exception as error:  # it is done before the next one is made
            _LOG.warning("the workspace of task %s is not cleared away: %s", task, error)

    async def _clear_before(self, task: int, number: int | None) -> None:
        """Clear away what was made for this task before the one with that number; without
        a number, all of it. One that was made later belongs to whoever has the task now."""
        # First of all nobody else is let out, or takes their own for the one that counts;
        # only then is looked what there is: what they make after that they clear themselves.
        async with self.store.transaction() as connection:
            await connection.execute(
                "UPDATE sandboxes SET removed_at = now() WHERE task_id = %s"
                " AND removed_at IS NULL AND id < coalesce(%s, id + 1)",
                (task, number),
            )
        label = [f"mindo.database={self._database}", f"mindo.task={task}"]
        query = {"filters": json.dumps({"label": label})}
        containers = await self.docker.call("GET", "/containers/json", query=query | {"all": "1"})
        networks = await self.docker.call("GET", "/networks", query=query)
        found = {one["Labels"]["mindo.sandbox"] for one in containers.json() + networks.json()}
        for one in sorted(int(found_one) for found_one in found):
            if number is None or one < number:
                await self.clear(task, one)

    async def clear(self, task: int, number: int) -> None:
        """Clear away one container and its network. The files stay."""
        name = self.name_of(task, number)
        async with self.store.transaction() as connection:
            await connection.execute(
                "UPDATE sandboxes SET removed_at = now() WHERE id = %s AND removed_at IS NULL",
                (number,),
            )
        await self._gone(f"/containers/{name}", {"force": "true"})
        # By its name: a proxy that does not run at the moment is not listed in the network,
        # and would not start again once a network it belongs to is gone.
        left = await self.docker.call(
            "POST",
            f"/networks/{name}/disconnect",
            {"Container": self._proxy, "Force": True},
            fine=(404, 500),
        )
        if left.status_code == 500 and "is not connected" not in _why(left):
            raise DockerError(f"the proxy stays in network {name}: {_why(left)}")
        await self._gone(f"/networks/{name}", {})

    async def _gone(self, path: str, query: Mapping[str, str]) -> None:
        """Remove it, and come back when it is not there any more. Somebody else may be
        removing the same thing, and Docker refuses to do that for two."""
        tries = 50
        for last in range(tries):
            busy = (403, 404, 409) if last < tries - 1 else (404,)
            answer = await self.docker.call("DELETE", path, query=query, fine=busy)
            if answer.status_code not in (403, 409):
                return
            await asyncio.sleep(0.2)

    async def remove_old(self, after: timedelta) -> int:
        """Remove the workspaces of the tasks that have been over for so long, files and
        all. Gives how many there were."""
        await self._know()
        only = json.dumps({"label": [f"mindo.database={self._database}"]})
        found = await self.docker.call("GET", "/volumes", query={"filters": only})
        # There may be two for one number, when the database was set back.
        volumes = {
            str(one["Name"]): int(one["Labels"]["mindo.task"])
            for one in found.json().get("Volumes") or []
        }
        async with self.store.transaction() as connection:
            rows = await connection.execute(
                "SELECT t.id FROM tasks t WHERE t.id = ANY(%s) AND NOT t.status = ANY(%s)"
                " AND t.updated_at <= now() - %s",
                (list(volumes.values()), [str(one) for one in UNFINISHED], after),
            )
            over = {int(number) for (number,) in await rows.fetchall()}
        await self._know(*over)
        removed = 0
        for task in sorted(over):
            if self.volume_of(task) not in volumes:
                continue
            try:
                await self._clear_before(task, None)
                await self.docker.call("DELETE", f"/volumes/{self.volume_of(task)}", fine=(404,))
                removed += 1
            except DockerError as error:  # the next time
                _LOG.warning("the workspace of task %s is not removed: %s", task, error)
        return removed
