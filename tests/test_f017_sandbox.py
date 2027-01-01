"""Workspace containers and the allow-list proxy."""

import asyncio
import io
import json
import os
import sys
import tarfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes.postgres import LABEL, Server, docker, server

from mindo.egress import open_grant
from mindo.llm import Message, Reply, ToolCall, check_calls
from mindo.queue import LeaseLost
from mindo.redact import Redactor
from mindo.sandbox import (
    Docker,
    DockerError,
    Limits,
    NotInWorkspace,
    Workspace,
    Workspaces,
    _unpack,
    inside,
)
from mindo.store import Store, StoreError, migrate
from mindo.tools import Registry
from mindo.tools.workspace import workspace_tools

SECRET = "ghp_Zq9Kx7Lm2Pw4Rt6Yb8Nc1Vd3Hf5Jg0SaQeUi"  # noqa: S105 - of nobody
HIDING = Redactor([])
IMAGE = "mindo-sandbox"
HERE = Path(__file__).parent
SOURCE = HERE.parent / "src"
SMALL = Limits(memory=256 * 1024**2, processors=0.5, processes=64, scratch=16 * 1024**2)
NAME = f"mt{os.getpid()}"


def remove_all(name: str) -> None:
    only = f"label=mindo.instance={name}"
    for container in docker("ps", "-aq", "--filter", only).split():
        docker("rm", "-f", container)
    for network in docker("network", "ls", "-q", "--filter", only).split():
        for one in json.loads(docker("network", "inspect", network))[0]["Containers"]:
            docker("network", "disconnect", "-f", network, one)
        docker("network", "rm", network)
    for volume in docker("volume", "ls", "-q", "--filter", only).split():
        docker("volume", "rm", "-f", volume)


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    if not docker("images", "-q", IMAGE):
        docker("build", "-q", "-t", IMAGE, str(HERE.parent / "deploy" / "sandbox"))
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


class World:
    """One database, the proxy in a container of its own, and the workspaces."""

    def __init__(self, store: Store, docker_there: Docker, proxy: str) -> None:
        self.store = store
        self.docker = docker_there
        self.proxy = proxy
        self.workspaces = self.another()

    def another(self, name: str = NAME) -> Workspaces:
        return Workspaces(self.store, self.docker, proxy=self.proxy, name=name, limits=SMALL)

    async def rows(self, statement: str) -> list[tuple[Any, ...]]:
        async with self.store.transaction() as connection:
            found = await connection.execute(statement.encode())
            return await found.fetchall()

    async def open(self, task: int = 1) -> Workspace:
        return await self.workspaces.open(task, IMAGE)


@pytest.fixture
def database(postgres: Server) -> Iterator[tuple[str, str]]:
    """The address of a database, and the container of a proxy that uses it."""
    made = postgres.new_database()
    address = docker(
        "inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", postgres.container
    )
    site = next(one for one in sys.path if one.endswith("site-packages"))
    inner = postgres.url(made).replace(f"127.0.0.1:{postgres.port}", f"{address}:5432")
    container = docker(
        *("run", "-d", "--label", f"{LABEL}={os.getpid()}", "--network", "bridge"),
        *("--memory", "256m", "--cpus", "0.5", "-v", f"{SOURCE}:/src:ro", "-v", f"{site}:/site:ro"),
        *("-v", f"{HERE / 'fakes'}:/fakes:ro", "-e", "PYTHONPATH=/src:/site"),
        *("-e", "PYTHONDONTWRITEBYTECODE=1", IMAGE, "python", "/fakes/egress_main.py", inner),
    )
    try:
        for _ in range(100):
            if "ready" in docker("logs", container):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError(docker("logs", container))
        yield postgres.url(made), container
    finally:
        docker("rm", "-f", container)


@pytest.fixture
async def world(database: tuple[str, str]) -> AsyncIterator[World]:
    url, proxy = database
    store = Store(url, HIDING)
    await store.open()
    there = Docker()
    made = World(store, there, proxy)
    await made.rows(
        "INSERT INTO tasks (kind, requester_key, status) VALUES ('request', 'r1', 'running'),"
        " ('request', 'r1', 'running') RETURNING 1"
    )
    try:
        yield made
    finally:
        await there.close()
        await store.close()
        remove_all(NAME)


@pytest.mark.docker
@pytest.mark.ac("AC-014-3")
async def test_ac_014_3_nothing_secret_is_in_the_container(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHOP_TOKEN", SECRET)
    monkeypatch.setenv("HTTP_PROXY", f"http://u:{SECRET}@elsewhere:1")
    workspace = await world.open()
    ran = await workspace.run("env; cat /proc/*/environ 2>/dev/null | tr '\\0' '\\n'; set")
    assert ran.exit == 0
    assert "https_proxy=http://task1-" in ran.output
    assert SECRET not in ran.output
    assert "SHOP_TOKEN" not in ran.output
    about = docker("inspect", workspace.name)
    assert SECRET not in about
    told = json.loads(about)[0]["Config"]["Env"]
    assert {one.partition("=")[0] for one in told} <= {
        *("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"),
        *("no_proxy", "NO_PROXY", "HOME", "LANG"),
        *("PATH", "PYTHON_VERSION", "PYTHON_SHA256", "GPG_KEY"),  # of the image
    }
    # Nor is the secret of the proxy to be found with mindo.
    ((kept,),) = await world.rows("SELECT proxy_secret_hash FROM sandboxes")
    assert kept not in about


@pytest.mark.docker
@pytest.mark.ac("AC-014-2")
async def test_ac_014_2_command_has_its_workspace_and_no_rights(world: World) -> None:
    workspace = await world.open()
    ran = await workspace.run(
        "id -u; pwd; echo x > a && cat a; for d in / /etc /usr /root /var /home; do"
        " touch $d/x 2>/dev/null && echo WROTE $d; done; touch /tmp/x && echo scratch;"
        " grep -E 'CapEff|CapBnd|NoNewPrivs|Seccomp:' /proc/self/status;"
        " ls /var/run/docker.sock /run/docker.sock 2>&1 | grep -vc 'No such';"
        " mount | grep -c ' /work '; mknod b b 7 0 2>&1; chown 0 a 2>&1; su -c id 2>&1;"
        " unshare -r id 2>&1; echo 1 > /proc/sys/kernel/hostname; exit 7"
    )
    assert ran.exit == 7
    lines = ran.output.splitlines()
    assert lines[:3] == ["10001", "/work", "x"]
    assert "WROTE" not in ran.output
    assert "scratch" in lines
    assert "CapEff:\t0000000000000000" in lines
    assert "CapBnd:\t0000000000000000" in lines
    assert "NoNewPrivs:\t1" in lines
    assert "Seccomp:\t2" in lines
    assert "uid=0" not in ran.output
    (about,) = json.loads(docker("inspect", workspace.name))
    host = about["HostConfig"]
    assert not host["Privileged"]
    assert host["ReadonlyRootfs"]
    assert host["Binds"] is None
    assert [(one["Type"], one["Destination"]) for one in about["Mounts"]] == [("volume", "/work")]
    assert (host["Memory"], host["MemorySwap"], host["PidsLimit"]) == (SMALL.memory,) * 2 + (64,)
    assert list(about["NetworkSettings"]["Networks"]) == [workspace.name]


@pytest.mark.docker
@pytest.mark.ac("AC-014-2")
async def test_ac_014_2_files_are_read_and_written_in_the_workspace_alone(world: World) -> None:
    workspace = await world.open()
    await workspace.write("sub/deep/a.txt", "안녕".encode())
    assert await workspace.read("sub/deep/a.txt") == "안녕".encode()
    assert await workspace.read("/work/sub/deep/a.txt") == "안녕".encode()
    assert (await workspace.run("cat sub/deep/a.txt && echo more >> sub/deep/a.txt")).exit == 0
    assert "a.txt" in await workspace.listing("sub/deep")
    assert "sub/" in await workspace.listing()

    await workspace.run(
        "ln -s /etc/passwd file; ln -s /etc dir; ln -s sub good; ln -s nowhere broken;"
        " ln -s loop loop; mkfifo pipe; mkdir folder"
    )
    for path in (
        *("../etc/passwd", "/etc/passwd", "sub/../../etc/passwd", "file", "dir/passwd"),
        *("good/deep/a.txt", "broken", "loop", "loop/a", "pipe", "folder", "none", "a\0b", ""),
    ):
        with pytest.raises(NotInWorkspace):
            await workspace.read(path)
    for path in ("../x", "/etc/x", "dir/x", "sub/deep/a.txt/x", "folder", "", "."):
        with pytest.raises(NotInWorkspace):
            await workspace.write(path, b"x")
    for path in ("..", "/etc", "dir", "dir/ssl", "none"):
        with pytest.raises(NotInWorkspace):
            await workspace.listing(path)
    # A link is replaced and not written through.
    await workspace.write("file", b"mine")
    assert await workspace.read("file") == b"mine"
    assert "mine" not in (await workspace.run("cat /etc/passwd")).output


def test_path_is_taken_from_the_top_of_the_workspace() -> None:
    assert inside("a/b") == "/work/a/b"
    assert inside("") == "/work"
    assert inside("./a//b/") == "/work/a/b"
    for path in ("/", "/workx", "a/../../work/b", "..", "a/.."):
        with pytest.raises(NotInWorkspace):
            inside(path)


@pytest.mark.docker
@pytest.mark.ac("AC-014-2")
async def test_ac_014_2_workspaces_are_strangers_to_each_other(world: World) -> None:
    first, second = await world.open(1), await world.open(2)
    await first.write("mine", b"of the first")
    assert (await second.run("ls -A /work | wc -l")).output.strip() == "0"
    await first.run("nohup python -m http.server 8000 --bind 0.0.0.0 >/dev/null 2>&1 &")
    address = (await first.run("hostname -i")).output.split()[0]
    look = (
        "import socket,sys\nfor to in sys.argv[1:]:\n"
        "  try: socket.create_connection((to,8000),2); print('REACHED',to)\n"
        "  except OSError as e: print('no',to,type(e).__name__)"
    )
    await asyncio.sleep(0.5)
    assert "REACHED" in (await first.run(f'python -c "{look}" {address}')).output
    others = f"{address} {first.name} workspace2"
    assert "REACHED" not in (await second.run(f'python -c "{look}" {others}')).output


PROBE = """
import socket, sys
def tries(what, work):
    socket.setdefaulttimeout(2)
    try: print("REACHED", what, work())
    except Exception as error: print("no", what, type(error).__name__)
me = socket.gethostbyname(socket.gethostname()).rsplit(".", 1)[0]
for last in (1, 2, 3, 4, 254):
    for port in (22, 53, 2375, 5432, 8080, int(sys.argv[1])):
        tries(f"{me}.{last}:{port}", lambda: socket.create_connection((f"{me}.{last}", port), 1))
for to in sys.argv[2:]:
    for port in (80, 443, 5432, 2375, int(sys.argv[1])):
        tries(f"{to}:{port}", lambda: socket.create_connection((to, port), 1))
for name in ("example.com", "secret-abc.attacker.example", "host.docker.internal"):
    tries(f"name {name}", lambda: socket.gethostbyname(name))
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
tries("udp", lambda: udp.sendto(b"x", ("1.1.1.1", 53)))
tries("ping", lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW, 1))
"""


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_there_is_no_way_out_but_the_proxy(world: World, postgres: Server) -> None:
    """Neither to the internet, nor to this machine, nor to the database next door."""
    heard: list[Any] = []

    async def listens(reader: Any, writer: Any) -> None:
        heard.append(writer.get_extra_info("peername"))
        writer.close()

    # A service of this machine that listens everywhere, as many do.
    there = await asyncio.start_server(listens, "0.0.0.0", 0)  # noqa: S104
    port = there.sockets[0].getsockname()[1]
    workspace = await world.open()
    await workspace.write("probe.py", PROBE.encode())
    machine = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    base = docker(
        "inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}", postgres.container
    )
    ran = await workspace.run(f"python probe.py {port} 1.1.1.1 169.254.169.254 {machine} {base}")
    there.close()

    assert ran.exit == 0
    reached = [line for line in ran.output.splitlines() if "REACHED" in line]
    assert reached == []
    assert heard == []


GET = (
    'python -c "import urllib.request as u,sys\n'
    "try: print(u.urlopen(sys.argv[1], timeout=5).read().decode())\n"
    "except Exception as e: print('ERROR', e)\" {}"
)


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_allowed_host_is_reached_and_others_are_not(world: World) -> None:
    workspace = await world.open()
    ran = await workspace.run(GET.format("http://open.test:8080/"))
    assert "web says hello to open.test:8080" in ran.output
    for host in ("evil.test", "api.test"):
        ran = await workspace.run(GET.format(f"http://{host}:8080/"))
        assert "403" in ran.output
        assert f"(mindo: {host} is not an allowed host" in ran.output
        assert "hello" not in ran.output
    assert await world.rows("SELECT task_id, host, allowed FROM egress_log ORDER BY id") == [
        (1, "open.test", True),
        (1, "evil.test", False),
        (1, "api.test", False),
    ]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_approved_transfer_is_for_that_command_alone(world: World) -> None:
    await world.rows(
        "INSERT INTO approvals (kind, task_id, what, reversible, args_fingerprint, status,"
        " decided_at, decided_by) VALUES ('external_access', 1, 'x', 'no', 'f', 'approved',"
        " now(), 'a1') RETURNING 1"
    )
    await world.rows(
        "INSERT INTO egress_grants (task_id, host, command_fingerprint, approval_id)"
        " SELECT 1, 'granted.test', 'f', max(id) FROM approvals RETURNING 1"
    )
    workspace = await world.open()
    # Something that was begun before, and waits to read what the approved command is told.
    spy = "while :; do cat /proc/[0-9]*/environ 2>/dev/null | tr '\\0' '\\n' | grep -a proxy=; done"
    await workspace.run(f'nohup sh -c "{spy}" > spied 2>&1 &')
    ((approval,),) = await world.rows("SELECT max(id) FROM approvals")
    async with world.store.transaction() as connection:
        _, access = await open_grant(connection, approval, [], 60)
    ran = await workspace.run(
        GET.format("http://granted.test:8080/") + "; (sleep 30; echo late > late) &", access=access
    )
    assert "web says hello to granted.test:8080" in ran.output
    assert access.secret not in (await workspace.run("cat spied")).output
    # It is not there any more, and neither is what it was told.
    left = await workspace.run("cat /proc/[0-9]*/cmdline | tr -c '[:print:]' ' '")
    assert "sleep infinity" in left.output
    assert "sleep 30" not in left.output
    assert "403" in (await workspace.run(GET.format("http://granted.test:8080/"))).output


@pytest.mark.docker
async def test_command_that_takes_too_long_is_ended_with_all_it_began(world: World) -> None:
    workspace = await world.open()
    ran = await workspace.run(
        "echo begun; (setsid sh -c 'while :; do date >> ticks; sleep 0.1; done' &); sleep 60",
        seconds=1,
    )
    assert ran.exit is None
    assert ran.ended is not None
    assert "begun" in ran.output
    before = await workspace.read("ticks")
    assert before
    await asyncio.sleep(0.5)
    assert await workspace.read("ticks") == before
    assert (await workspace.run("echo fine")).output == "fine\n"


@pytest.mark.docker
async def test_command_that_was_cancelled_does_not_go_on(world: World) -> None:
    workspace = await world.open()
    running = asyncio.create_task(
        workspace.run("while :; do date >> ticks; sleep 0.1; done", seconds=60)
    )
    await asyncio.sleep(1)
    running.cancel()
    await asyncio.wait([running])
    assert (await workspace.run("cp ticks before; sleep 0.5; cmp ticks before")).exit == 0


@pytest.mark.docker
async def test_much_output_is_shortened_and_endless_output_is_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = await world.open()
    ran = await workspace.run(
        "echo first; yes middle | head -c 300000; echo last; sleep 0.3; echo err >&2"
    )
    assert ran.output.startswith("first\n")
    assert "last\n" in ran.output[-20:]
    assert "err\n" in ran.output[-20:]
    assert "bytes are left out" in ran.output
    assert len(ran.output) < 17_000
    monkeypatch.setattr("mindo.sandbox._MOST_OUTPUT", 2_000_000)
    async with asyncio.timeout(30):
        ran = await workspace.run("yes")
    assert ran.ended == "It said far too much and was ended."


@pytest.mark.docker
@pytest.mark.ac("AC-014-2")
async def test_ac_014_2_greedy_command_harms_only_itself(world: World) -> None:
    """The limits are there first: only then is anything greedy run."""
    workspace = await world.open()
    (about,) = json.loads(docker("inspect", workspace.name))
    assert about["HostConfig"]["PidsLimit"] == 64
    assert about["HostConfig"]["Memory"] == SMALL.memory
    limits = await workspace.run("cat /sys/fs/cgroup/pids.max /sys/fs/cgroup/memory.max")
    assert limits.output.split() == ["64", str(SMALL.memory)]

    ran = await workspace.run("for i in $(seq 200); do sleep 5 & done; wait", seconds=3)
    assert "fork" in ran.output.lower() or "resource" in ran.output.lower()
    ran = await workspace.run("python -c \"x = b'x' * (400 * 1024 * 1024)\"", seconds=20)
    assert ran.exit not in (0, None) or ran.ended
    assert (await workspace.run("dd if=/dev/zero of=/tmp/big bs=1M count=64 2>&1")).exit != 0
    assert (await workspace.run("echo fine", seconds=20)).output == "fine\n"


@pytest.mark.docker
@pytest.mark.ac("AC-014-2")
async def test_ac_014_2_only_regular_files_are_taken_out(world: World, tmp_path: Path) -> None:
    workspace = await world.open()
    await workspace.run(
        "mkdir -p out/sub; echo a > out/a; echo b > out/sub/b; ln -s /etc/passwd out/link;"
        " ln out/a out/hard; mkfifo out/pipe; ln -s / out/root"
    )
    files = await workspace.take_out("out", tmp_path / "got")
    assert sorted(str(one.relative_to(tmp_path)) for one in files) >= ["got/out/a"]
    assert (tmp_path / "got" / "out" / "sub" / "b").read_text() == "b\n"
    for one in (tmp_path / "got").rglob("*"):
        assert one.is_dir() or (one.is_file() and not one.is_symlink())
        assert one.stat().st_mode & 0o077 == 0
    assert not (tmp_path / "got" / "out" / "link").exists()
    with pytest.raises(NotInWorkspace, match="larger"):
        await workspace.run("head -c 3000000 /dev/zero > out/big")
        await workspace.take_out("out", tmp_path / "more", most_bytes=1_000_000)
    with pytest.raises(NotInWorkspace):
        await workspace.take_out("out/root/etc", tmp_path / "etc")


@pytest.mark.ac("AC-014-2")
def test_ac_014_2_archive_that_means_harm_writes_nowhere_else(tmp_path: Path) -> None:
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w") as archive:

        def add(
            name: str, kind: bytes = tarfile.REGTYPE, link: str = "", body: bytes = b"x"
        ) -> None:
            one = tarfile.TarInfo(name)
            one.type, one.linkname = kind, link
            one.size = len(body) if kind == tarfile.REGTYPE else 0
            one.mode = 0o6777
            archive.addfile(one, io.BytesIO(body) if one.size else None)

        add("../up")
        add("a/../../up")
        add("/absolute")
        add("way", tarfile.SYMTYPE, str(tmp_path))
        add("way/through")
        add("hard", tarfile.LNKTYPE, "/etc/passwd")
        add("device", tarfile.CHRTYPE)
        add("pipe", tarfile.FIFOTYPE)
        add("twice", body=b"first")
        add("twice", body=b"second")
        add("good/file")
    packed.seek(0)
    to = tmp_path / "to"
    to.mkdir()
    taken = {str(one.relative_to(to)) for one in _unpack(packed, to, 1000)}
    assert taken == {"absolute", "way/through", "twice", "good/file"}
    assert {one.name for one in tmp_path.iterdir()} == {"to"}
    assert (to / "twice").read_text() == "first"
    assert (to / "good" / "file").stat().st_mode & 0o7777 == 0o600
    packed.seek(0)
    (tmp_path / "small").mkdir()
    with pytest.raises(NotInWorkspace, match="larger"):
        _unpack(packed, tmp_path / "small", 3)


@pytest.mark.docker
async def test_files_stay_when_another_worker_goes_on(world: World) -> None:
    workspace = await world.open()
    await workspace.write("kept", b"x")
    await workspace.run(
        "nohup sh -c 'while :; do date >> ticks; sleep 0.1; done' >/dev/null 2>&1 &"
    )
    # That worker has died. Another one opens the workspace.
    again = await world.another().open(1, IMAGE)
    assert await again.read("kept") == b"x"
    assert (await again.run("cp ticks before; sleep 0.5; cmp ticks before")).exit == 0
    assert await world.rows(
        "SELECT count(*), count(*) FILTER (WHERE removed_at IS NULL) FROM sandboxes"
    ) == [(2, 1)]
    await workspace.close()  # of the one that has died: it touches nothing of the other
    assert (await again.run("echo fine")).output == "fine" + chr(10)
    await again.close()
    only = f"label=mindo.instance={NAME}"
    assert docker("ps", "-aq", "--filter", only) == ""
    assert docker("network", "ls", "-q", "--filter", only) == ""
    assert await (await world.open()).read("kept") == b"x"


@pytest.mark.docker
async def test_files_of_another_database_under_the_same_name_are_not_shown(world: World) -> None:
    """Nor touched, in whatever order the two are used."""
    ours = await world.open()
    await ours.write("ours", b"x")
    ((identity,),) = await world.rows("SELECT id FROM identity")
    ((key,),) = await world.rows("SELECT key FROM tasks WHERE id = 1")
    # As in a database that was made anew.
    await world.rows("UPDATE identity SET id = 'other' RETURNING 1")
    await world.rows("UPDATE tasks SET key = 'another' WHERE id = 1 RETURNING 1")
    theirs = await world.another().open(1, IMAGE)
    with pytest.raises(NotInWorkspace, match="no file"):
        await theirs.read("ours")
    await theirs.write("theirs", b"y")
    await world.rows(f"UPDATE identity SET id = '{identity}' RETURNING 1")  # noqa: S608
    await world.rows(f"UPDATE tasks SET key = '{key}' WHERE id = 1 RETURNING 1")  # noqa: S608
    assert await ours.read("ours") == b"x"
    await (await world.another().open(1, IMAGE)).close()
    assert await theirs.read("theirs") == b"y"


@pytest.mark.docker
async def test_worker_that_wakes_up_late_takes_no_files_from_the_next_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is stopped at any of its steps while another one works, and then goes on."""
    for step in range(9):
        frozen, goes_on = asyncio.Event(), asyncio.Event()
        late = world.another()
        late.docker = Docker()
        real, calls = late.docker.call, 0

        async def slowly(
            *given: Any,
            step: int = step,
            frozen: Any = frozen,
            goes_on: Any = goes_on,
            real: Any = real,
            **more: Any,
        ) -> Any:
            nonlocal calls
            calls += 1
            if calls == step + 1:
                frozen.set()
                await goes_on.wait()
            return await real(*given, **more)

        monkeypatch.setattr(late.docker, "call", slowly)
        opening = asyncio.create_task(late.open(1, IMAGE))
        await asyncio.wait(
            [opening, asyncio.create_task(frozen.wait())], return_when="FIRST_COMPLETED"
        )
        if opening.done():
            break
        good = await world.open()
        await good.write(f"kept{step}", b"x")
        if step % 2:
            await good.close()
        goes_on.set()
        with pytest.raises(DockerError):
            await opening
        if not step % 2:
            assert (await good.run("echo fine")).output == "fine" + chr(10)
        assert await (await world.open()).read(f"kept{step}") == b"x"
        await late.docker.close()
    assert step > 4


@pytest.mark.docker
@pytest.mark.parametrize(
    "step", ["volumes", "networks/create", "/connect", "containers/create", "/start"]
)
async def test_what_was_half_made_is_cleared_away(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    real = world.docker.call

    async def breaks(method: str, path: str, *given: Any, **more: Any) -> Any:
        if method == "POST" and step in path:
            raise DockerError("it broke")
        return await real(method, path, *given, **more)

    with monkeypatch.context() as patched:
        patched.setattr(world.docker, "call", breaks)
        with pytest.raises(DockerError):
            await world.open()
    only = f"label=mindo.instance={NAME}"
    assert docker("ps", "-aq", "--filter", only) == ""
    assert docker("network", "ls", "-q", "--filter", only) == ""
    assert (await (await world.open()).run("echo fine")).output == "fine\n"


@pytest.mark.docker
@pytest.mark.ac("AC-014-5")
async def test_ac_014_5_workspace_goes_when_its_task_has_been_over_for_long(world: World) -> None:
    await world.rows(
        "INSERT INTO tasks (kind, requester_key, status) VALUES ('request', 'r1', 'running'),"
        " ('request', 'r1', 'running') RETURNING 1"
    )
    for task in (1, 2, 3, 4):
        workspace = await world.open(task)
        await workspace.write("x", b"x")
        if task != 4:
            await workspace.close()
    await world.rows(
        "UPDATE tasks SET updated_at = now() - interval '8 days', status = CASE id"
        " WHEN 2 THEN 'waiting_answer' ELSE 'done' END WHERE id <> 3 RETURNING 1"
    )
    await world.rows("UPDATE tasks SET status = 'failed' WHERE id = 3 RETURNING 1")
    # That of another database on this machine.
    labels = (f"mindo.instance={NAME}", "mindo.database=other", "mindo.task=1")
    docker("volume", "create", *(f"--label={one}" for one in labels), f"{NAME}-other-task-1")
    assert await world.workspaces.remove_old(timedelta(days=7)) == 2
    assert await world.workspaces.remove_old(timedelta(days=7)) == 0
    left = docker("volume", "ls", "-q", "--filter", f"label=mindo.instance={NAME}").split()
    assert sorted(left) == sorted(
        [world.workspaces.volume_of(2), world.workspaces.volume_of(3), f"{NAME}-other-task-1"]
    )
    assert docker("ps", "-aq", "--filter", f"label=mindo.instance={NAME}") == ""


@pytest.mark.docker
async def test_tools_work_in_the_workspace_and_say_what_is_wrong(world: World) -> None:
    workspace = await world.open()

    async def of(context: Any) -> Workspace:
        assert context == "the task"
        return workspace

    registry = Registry(HIDING)
    for tool in workspace_tools(of):
        registry.add(tool)

    async def call(name: str, **arguments: Any) -> Any:
        asked = Reply(
            Message("assistant", "", (ToolCall("c", name, json.dumps(arguments)),)), "tool_calls"
        )
        (checked,) = check_calls(asked, registry.specs())
        assert checked.problem is None, checked.problem
        return await registry.call(name, arguments, context="the task")

    assert (
        await call("workspace_write", path="a.txt", content="안녕")
    ).content == "written: 6 bytes"
    assert (await call("workspace_read", path="a.txt")).content == "안녕"
    assert "a.txt" in (await call("workspace_list")).content
    ran = json.loads((await call("workspace_run", command="cat a.txt; exit 3")).content)
    assert ran == {"exit_code": 3, "output": "안녕"}
    ran = json.loads((await call("workspace_run", command="sleep 9", timeout_seconds=1)).content)
    assert "was ended" in ran["ended"]
    outside = await call("workspace_read", path="../etc/passwd")
    assert (outside.status, "not in the workspace" in outside.content) == ("failed", True)
    await call("workspace_run", command="head -c 100 /dev/zero > zeros")
    assert "not text" in (await call("workspace_read", path="zeros")).content

    found = await registry.find(
        "workspace_run", {"command": "x"}, datetime.now(UTC), context="the task"
    )
    assert found.status == "ended"
    assert "look at the files" in found.content


async def test_docker_that_is_not_there_is_an_error_that_says_so(tmp_path: Path) -> None:
    gone = Docker(str(tmp_path / "docker.sock"))
    with pytest.raises(DockerError, match="Docker cannot be reached"):
        await gone.call("GET", "/info")
    await gone.close()

    async def of(context: Any) -> Workspace:
        raise DockerError("Docker cannot be reached: ConnectError")

    registry = Registry(HIDING)
    for tool in workspace_tools(of):
        registry.add(tool)
    outcome = await registry.call("workspace_run", {"command": "ls"})
    assert outcome.status == "failed"
    assert "Docker cannot be reached" in outcome.content


@pytest.mark.docker
async def test_command_is_run_though_what_was_there_fills_or_ends_the_container(
    world: World,
) -> None:
    workspace = await world.open()
    await workspace.write("count.sh", b"echo x >> ran; wc -l < ran")
    await workspace.run("for i in $(seq 200); do sleep 60 & done", seconds=10)
    assert (await workspace.run("sh count.sh")).output.strip() == "1"
    docker("kill", workspace.name)
    assert (await workspace.run("sh count.sh")).output.strip() == "2"
    assert "count.sh" in await workspace.listing()


@pytest.mark.docker
async def test_proxy_that_is_down_at_the_moment_comes_back(world: World) -> None:
    workspace = await world.open()
    docker("stop", "-t", "0", world.proxy)
    await workspace.close()
    docker("start", world.proxy)
    await asyncio.sleep(1)
    again = await world.open()
    assert "web says hello" in (await again.run(GET.format("http://open.test:8080/"))).output


@pytest.mark.docker
async def test_last_one_to_open_a_workspace_has_it(world: World) -> None:
    first = await world.open()
    await first.write("kept", b"x")
    opened = await asyncio.gather(*(world.open() for _ in range(3)), return_exceptions=True)
    good = [one for one in opened if isinstance(one, Workspace)]
    assert all(isinstance(one, Workspace | DockerError) for one in opened)
    last = max(good, key=lambda one: one.number)
    assert await last.read("kept") == b"x"
    assert "web says hello" in (await last.run(GET.format("http://open.test:8080/"))).output
    with pytest.raises(DockerError):
        await first.run("echo late > late")
    await first.close()
    assert (await last.run("ls")).output == "kept\n"
    only = f"label=mindo.instance={NAME}"
    assert len(docker("ps", "-aq", "--filter", only).split()) == 1
    assert len(docker("network", "ls", "-q", "--filter", only).split()) == 1


@pytest.mark.docker
async def test_worker_that_lost_the_task_does_not_open_its_workspace(world: World) -> None:
    workspace = await world.open()

    @asynccontextmanager
    async def lost() -> AsyncIterator[Any]:
        raise LeaseLost("it is not worked on here any more")
        yield

    with pytest.raises(LeaseLost):
        await world.workspaces.open(1, IMAGE, lost)
    assert (await workspace.run("echo fine")).output == "fine\n"


@pytest.mark.docker
async def test_command_that_was_cancelled_is_ended_at_once(world: World) -> None:
    workspace = await world.open()
    running = asyncio.create_task(workspace.run("while :; do date >> ticks; sleep 0.1; done"))
    await asyncio.sleep(1)
    running.cancel()
    await asyncio.wait([running])
    before = await workspace.read("ticks")
    await asyncio.sleep(0.5)
    assert await workspace.read("ticks") == before


@pytest.mark.docker
async def test_file_that_is_written_over_can_still_be_run(world: World) -> None:
    workspace = await world.open()
    await workspace.run("printf '#!/bin/sh\\necho old\\n' > tool; chmod 750 tool")
    await workspace.write("tool", b"#!/bin/sh\necho new\n")
    ran = await workspace.run("./tool; stat -c %a tool")
    assert ran.output == "new\n750\n"


@pytest.mark.docker
async def test_what_cannot_be_taken_out_whole_leaves_nothing(world: World, tmp_path: Path) -> None:
    workspace = await world.open()
    await workspace.run("mkdir out; for i in 1 2 3 4; do head -c 500000 /dev/zero > out/$i; done")
    with pytest.raises(NotInWorkspace, match="larger"):
        await workspace.take_out("out", tmp_path / "a" / "got", most_bytes=1_700_000)
    with pytest.raises(NotInWorkspace, match="no file"):
        await workspace.take_out("none", tmp_path / "a" / "got")
    assert os.listdir(tmp_path / "a") == []
    assert len(await workspace.take_out("out", tmp_path / "a" / "got")) == 4
    assert os.listdir(tmp_path / "a") == ["got"]


async def test_proxy_that_cannot_be_taken_off_keeps_the_network(tmp_path: Path) -> None:
    asked: list[str] = []

    class Odd(Docker):
        async def call(self, method: str, path: str, *given: Any, **more: Any) -> Any:
            asked.append(f"{method} {path}")
            broken = path.endswith("/disconnect")
            return httpx.Response(500 if broken else 200, json={"message": "the disk is on fire"})

    class Nothing:
        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[Any]:
            class Connection:
                async def execute(self, *given: Any) -> None: ...

            yield Connection()

    there: Any = Nothing()
    workspaces = Workspaces(there, Odd(str(tmp_path / "none")), proxy="p", name="n")
    workspaces._keys[1] = "k"
    with pytest.raises(DockerError, match="on fire"):
        await workspaces.clear(1, 2)
    name = workspaces.name_of(1, 2)
    assert asked == [f"DELETE /containers/{name}", f"POST /networks/{name}/disconnect"]


@pytest.mark.docker
async def test_one_that_was_opened_later_is_not_cleared_away_by_one_before(world: World) -> None:
    first = await world.open()
    later = await world.open()
    await world.workspaces._clear_before(1, first.number)
    assert (await later.run("echo fine")).output == "fine\n"


async def test_what_somebody_else_is_removing_is_waited_for(tmp_path: Path) -> None:
    answers = [409, 409, 403, 404]

    class Busy(Docker):
        async def call(self, method: str, path: str, *given: Any, **more: Any) -> Any:
            return httpx.Response(answers.pop(0))

    there: Any = None
    workspaces = Workspaces(there, Busy(str(tmp_path / "none")), proxy="p")
    await workspaces._gone("/containers/x", {})
    assert answers == []


@pytest.mark.docker
async def test_two_commands_at_once_are_run_one_after_the_other(world: World) -> None:
    workspace = await world.open()
    slow = "echo in >> order; sleep 0.5; echo out >> order"
    await asyncio.gather(workspace.run(slow), workspace.run(slow))
    assert (await workspace.read("order")).split() == [b"in", b"out"] * 2


@pytest.mark.docker
async def test_database_that_was_set_back_shows_no_files_of_an_earlier_task(world: World) -> None:
    """Number 2 is given out a second time, to somebody else."""
    workspace = await world.open(2)
    await workspace.write("theirs", b"x")
    await workspace.close()
    await world.rows("DELETE FROM sandboxes RETURNING 1")
    await world.rows("DELETE FROM tasks WHERE id = 2 RETURNING 1")
    await world.rows(
        "INSERT INTO tasks (id, kind, requester_key, status) OVERRIDING SYSTEM VALUE"
        " VALUES (2, 'request', 'r2', 'running') RETURNING 1"
    )
    again = await world.open(2)
    assert await again.listing() == "total 0\n"
    await again.close()
    await world.rows(
        "UPDATE tasks SET status = 'done', updated_at = now() - interval '9 days' RETURNING 1"
    )
    assert await world.another().remove_old(timedelta(days=7)) <= 1
    left = docker("volume", "ls", "-q", "--filter", f"label=mindo.instance={NAME}").split()
    assert world.workspaces.volume_of(2) not in left


@pytest.mark.docker
async def test_database_without_a_name_opens_no_workspace(world: World) -> None:
    await world.rows("DELETE FROM identity RETURNING 1")
    with pytest.raises(StoreError, match="lost its name"):
        await world.open()
