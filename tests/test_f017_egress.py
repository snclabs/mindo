"""The allow-list proxy."""

import asyncio
import base64
import ssl
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes.postgres import Server, server

from mindo.egress import (
    Egress,
    Pass,
    _own_networks,
    close_grant,
    is_public,
    may_be_reached,
    open_grant,
    plain_host,
    registered_hosts,
    server_name,
)
from mindo.redact import Redactor
from mindo.store import Store, StoreError, migrate

HIDING = Redactor([])


def hello_for(name: str | None, **more: Any) -> bytes:
    """What a client sends first as it begins to encrypt."""
    context = ssl.create_default_context()
    if name is None:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    into, out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = context.wrap_bio(into, out, server_hostname=name)
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()
    return out.read()


def test_name_is_read_from_what_a_real_client_sends() -> None:
    assert server_name(hello_for("open.test")[5:]) == "open.test"
    assert server_name(hello_for(None)[5:]) is None


def test_what_is_no_beginning_of_tls_is_refused_and_never_breaks() -> None:
    whole = hello_for("open.test")[5:]
    for end in range(len(whole) - 1):
        cut = whole[:end]
        try:
            assert server_name(cut) in (None, "open.test")
        except ValueError:
            pass
    for place in range(len(whole)):
        broken = whole[:place] + bytes([whole[place] ^ 0xFF]) + whole[place + 1 :]
        try:
            server_name(broken)
        except ValueError:
            pass


@pytest.mark.parametrize(
    ("host", "plain"),
    [
        ("Open.Test.", "open.test"),
        ("[::1]", "::1"),
        ("bücher.example", "xn--bcher-kva.example"),
        ("a b", ""),
        ("a\r\nb", ""),
        ("", ""),
        ("-", ""),
        ("x" * 300, ""),
        ("0:0:0:0:0:0:0:1", "::1"),
        ("[::ffff:1.2.3.4]", "1.2.3.4"),
        ("::ffff:102:304", "1.2.3.4"),
    ],
)
def test_host_has_one_writing(host: str, plain: str) -> None:
    assert plain_host(host) == plain


@pytest.mark.ac("AC-014-4")
@pytest.mark.parametrize(
    ("address", "good"),
    [
        ("93.184.216.34", True),
        ("2606:4700::1111", True),
        ("10.1.2.3", True),
        ("127.0.0.1", False),
        ("127.9.9.9", False),
        ("0.0.0.0", False),  # noqa: S104
        ("169.254.169.254", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("::", False),
        ("fe80::1%eth0", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:169.254.169.254", False),
        ("2002:7f00:1::", False),
    ],
)
def test_ac_014_4_name_that_stands_for_this_machine_is_kept_out(address: str, good: bool) -> None:
    assert may_be_reached(address) is good


@pytest.fixture(scope="module")
def postgres() -> Iterator[Server]:
    with server() as started:
        migrate(started.url("template1"), HIDING)
        yield started


class World:
    def __init__(self, store: Store) -> None:
        self.store = store
        self.names: dict[str, list[str]] = {}
        self.connected: list[tuple[str, int]] = []
        self.heard: list[bytes] = []
        self.says = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"
        self.reachable = lambda address: True
        self.public = lambda address: True
        self.port = 0
        self.idle = 5.0

    async def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.names:
            raise OSError("no such name")
        return self.names[host]

    async def connect(self, address: str, port: int) -> Any:
        self.connected.append((address, port))
        return await asyncio.open_connection("127.0.0.1", self.port)

    async def upstream(self, reader: Any, writer: Any) -> None:
        got = await reader.read(65536)
        self.heard.append(got)
        writer.write(self.says)
        await writer.drain()
        while b"Connection: close" not in got and (more := await reader.read(65536)):
            self.heard.append(more)
            writer.write(b"echo:" + more)
            await writer.drain()
        writer.close()

    async def rows(self, statement: str) -> list[tuple[Any, ...]]:
        async with self.store.transaction() as connection:
            found = await connection.execute(statement.encode())
            return await found.fetchall()

    async def log(self) -> list[tuple[Any, ...]]:
        return await self.rows("SELECT task_id, host, allowed FROM egress_log ORDER BY id")

    @asynccontextmanager
    async def proxy(self) -> AsyncIterator[int]:
        there = await asyncio.start_server(self.upstream, "127.0.0.1", 0)
        self.port = there.sockets[0].getsockname()[1]
        made = Egress(
            self.store,
            ["open.test", "Other.Test", "10.0.0.9"],
            ["api.test", "granted-api.test"],
            resolve=self.resolve,
            reachable=lambda address: self.reachable(address),
            public=lambda address: self.public(address),
            connect=self.connect,
            idle_seconds=self.idle,
        )
        running = await made.serve("127.0.0.1", 0)
        try:
            yield running.sockets[0].getsockname()[1]
        finally:
            running.close()
            there.close()


ACCESS = Pass("task1-a", "secret-1")


def auth(access: Pass = ACCESS) -> str:
    return base64.b64encode(f"{access.user}:{access.secret}".encode()).decode()


@pytest.fixture
async def world(postgres: Server) -> AsyncIterator[World]:
    store = Store(postgres.url(postgres.new_database()), HIDING)
    await store.open()
    made = World(store)
    made.names = {
        one: ["93.184.216.34"]
        for one in ("open.test", "other.test", "granted.test", "api.test", "granted-api.test")
    }
    made.names |= {"api.test": ["93.184.216.99"], "granted-api.test": ["93.184.216.98"]}
    made.names["10.0.0.9"] = ["10.0.0.9"]
    await made.rows(
        "INSERT INTO tasks (kind, requester_key, status) VALUES ('request', 'r1', 'running'),"
        " ('request', 'r1', 'running') RETURNING 1"
    )
    async with store.transaction() as connection:
        await connection.execute(
            "INSERT INTO sandboxes (task_id, proxy_user, proxy_secret_hash) VALUES (1, %s, %s)",
            (ACCESS.user, ACCESS.hash),
        )
    yield made
    await store.close()


async def ask(port: int, first: str, *headers: str, then: bytes = b"") -> bytes:
    """One connection to the proxy: what comes back until it ends."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write("\r\n".join([first, *headers, "", ""]).encode() + then)
    await writer.drain()
    try:
        async with asyncio.timeout(3):
            return await reader.read()
    except TimeoutError:
        return b"(open)"
    except ConnectionResetError:
        return b""
    finally:
        writer.close()


async def get(port: int, url: str, *headers: str, access: Pass = ACCESS) -> bytes:
    return await ask(
        port, f"GET {url} HTTP/1.1", f"Proxy-Authorization: Basic {auth(access)}", *headers
    )


async def tunnel(
    port: int, to: str, first: bytes, access: Pass = ACCESS
) -> tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"CONNECT {to} HTTP/1.1\r\nHost: {to}\r\n"
        f"Proxy-Authorization: Basic {auth(access)}\r\n\r\n".encode()
    )
    async with asyncio.timeout(3):
        answer = await reader.readuntil(b"\r\n\r\n")
        if b" 200 " in answer:
            writer.write(first)
            await writer.drain()
            answer = await reader.read(65536)
    return answer, reader, writer


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_allowed_host_is_reached_and_that_is_noted(world: World) -> None:
    async with world.proxy() as port:
        answer = await get(port, "http://open.test:8080/a?b=c", "Host: elsewhere.test", "X: 1")
    assert answer.endswith(b"hi")
    (heard,) = world.heard
    lines = heard.decode().split("\r\n")
    assert lines[0] == "GET /a?b=c HTTP/1.1"
    assert "Host: open.test:8080" in lines
    assert "X: 1" in lines
    assert "Connection: close" in lines
    assert "elsewhere" not in heard.decode()
    assert "Proxy" not in heard.decode()
    assert world.connected == [("93.184.216.34", 8080)]
    assert await world.log() == [(1, "open.test", True)]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
@pytest.mark.parametrize(
    ("host", "says"),
    [
        ("evil.test", "not an allowed host"),
        ("open.test.evil.test", "not an allowed host"),
        ("api.test", "registered"),
        ("API.Test.", "registered"),
        ("127.0.0.1", "not an allowed host"),
        ("2130706433", "not an allowed host"),
        ("0x7f.1", "not an allowed host"),
        ("[::1]", "not an allowed host"),
    ],
)
async def test_ac_014_4_every_other_host_is_refused_and_noted(
    world: World, host: str, says: str
) -> None:
    async with world.proxy() as port:
        plain = await get(port, f"http://{host}/")
        secure, _, writer = await tunnel(port, f"{host}:443", b"")
        writer.close()
    assert b" 403 " in plain
    assert says in plain.decode()
    assert b" 403 " in secure
    assert world.connected == []
    assert [(task, allowed) for task, _, allowed in await world.log()] == [(1, False)] * 2


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
@pytest.mark.parametrize(
    "headers",
    [
        [],
        ["Proxy-Authorization: Basic ???"],
        [f"Proxy-Authorization: Bearer {auth()}"],
        [f"Proxy-Authorization: Basic {auth(Pass('task1-a', 'wrong'))}"],
        [f"Proxy-Authorization: Basic {auth(Pass('nobody', 'secret-1'))}"],
        [f"Proxy-Authorization: Basic {auth()}"] * 2,
    ],
    ids=["none", "garbled", "other kind", "wrong secret", "unknown", "two"],
)
async def test_ac_014_4_who_is_not_known_gets_nowhere(world: World, headers: list[str]) -> None:
    async with world.proxy() as port:
        answer = await ask(port, "GET http://open.test/ HTTP/1.1", *headers)
    assert b" 407 " in answer
    assert world.connected == []
    assert await world.log() == [(None, "open.test", False)]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_workspace_that_was_removed_is_not_known_any_more(world: World) -> None:
    await world.rows("UPDATE sandboxes SET removed_at = now() RETURNING 1")
    async with world.proxy() as port:
        assert b" 407 " in await get(port, "http://open.test/")


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_encrypted_connection_goes_to_the_host_it_was_asked_for(
    world: World,
) -> None:
    world.says = b"server hello"
    async with world.proxy() as port:
        hello = hello_for("open.test")
        answer, reader, writer = await tunnel(port, "open.test:443", hello)
        assert answer == b"server hello"
        assert world.heard == [hello]
        writer.write(b"more")
        assert await reader.read(100) == b"echo:more"
        writer.close()
    assert await world.log() == [(1, "open.test", True)]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
@pytest.mark.parametrize("what", ["another name", "no name", "no tls", "cut off"])
async def test_ac_014_4_tunnel_for_something_else_is_closed_and_nothing_gets_out(
    world: World, what: str
) -> None:
    first = {
        "another name": hello_for("evil.test"),
        "no name": hello_for(None),
        "no tls": b"GET / HTTP/1.1\r\nHost: evil.test\r\n\r\n",
        "cut off": b"\x16\x03\x01\x00\x02\x01",
    }[what]
    async with world.proxy() as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            f"CONNECT open.test:443 HTTP/1.1\r\nProxy-Authorization: Basic {auth()}\r\n\r\n".encode()  # noqa: E501
        )
        await reader.readuntil(b"\r\n\r\n")
        writer.write(first)
        writer.write_eof()
        async with asyncio.timeout(3):
            assert await reader.read() == b""
        writer.close()
    assert b"".join(world.heard) == b""
    assert await world.log() == [(1, "open.test", False)]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_address_is_looked_at_and_that_one_is_used(world: World) -> None:
    world.reachable = lambda address: not address.startswith("127.")  # type: ignore[assignment]
    world.names["open.test"] = ["127.0.0.1"]
    world.names["other.test"] = ["127.0.0.1", "93.184.216.34"]
    async with world.proxy() as port:
        assert b" 403 " in await get(port, "http://open.test/")
        assert (await get(port, "http://other.test/")).endswith(b"hi")
    assert world.connected == [("93.184.216.34", 80)]


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
@pytest.mark.parametrize(
    "first",
    [
        "GET / HTTP/1.1",
        "GET https://open.test/ HTTP/1.1",
        "GET http://open.test/",
        "GET http://a@open.test/ HTTP/1.1",
        "GET http://open.test:99999/ HTTP/1.1",
        "G\tT http://open.test/ HTTP/1.1",
        "GET http://open.test/ HTTP/1.1\r\nX: a\nHost: evil.test",
        "GET http://open.test/ HTTP/1.1\r\nno colon",
        "GET http://open.test/ HTTP/1.1\r\n X: folded",
    ],
)
async def test_ac_014_4_odd_requests_are_refused(world: World, first: str) -> None:
    async with world.proxy() as port:
        answer = await ask(port, first, f"Proxy-Authorization: Basic {auth()}")
        assert b" 400 " in answer
        assert (await get(port, "http://open.test/")).endswith(b"hi")  # it goes on
    assert len(world.heard) == 1


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_nothing_gets_out_that_cannot_be_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with world.proxy() as port:

        @asynccontextmanager
        async def gone() -> AsyncIterator[Any]:
            raise StoreError("gone")
            yield

        with monkeypatch.context() as patched:
            patched.setattr(world.store, "transaction", gone)
            assert b" 503 " in await get(port, "http://open.test/")
        assert world.connected == []
        assert (await get(port, "http://open.test/")).endswith(b"hi")


@pytest.mark.docker
async def test_connection_in_which_nothing_happens_is_ended(world: World) -> None:
    world.idle, world.says = 0.3, b"x"
    async with world.proxy() as port:
        _, reader, writer = await tunnel(port, "open.test:443", hello_for("open.test"))
        async with asyncio.timeout(2):
            assert await reader.read() == b""
        writer.close()


async def approved(world: World, host: str, status: str = "approved") -> None:
    async with world.store.transaction() as connection:
        await connection.execute(
            "INSERT INTO approvals (kind, task_id, what, reversible, args_fingerprint, status,"
            " decided_at, decided_by)"
            " VALUES ('external_access', 1, 'x', 'no', 'f', %s, now(), 'a1')",
            (status,),
        )
        await connection.execute(
            "INSERT INTO egress_grants (task_id, host, command_fingerprint, approval_id)"
            " VALUES (1, %s, 'f', (SELECT max(id) FROM approvals))",
            (host,),
        )


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_approved_host_is_open_to_that_command_and_once(world: World) -> None:
    await approved(world, "Granted.Test")
    async with world.proxy() as port:
        assert b" 403 " in await get(port, "http://granted.test/")
        async with world.store.transaction() as connection:
            host, access = await open_grant(connection, 1, ["api.test"], 60)
        assert host == "Granted.Test"
        for _ in range(2):  # a command may need more than one connection
            assert (await get(port, "http://granted.test/", access=access)).endswith(b"hi")
        assert b" 403 " in await get(port, "http://evil.test/", access=access)
        assert b" 403 " in await get(port, "http://api.test/", access=access)
        assert b" 403 " in await get(port, "http://granted.test/")  # of any other command

        async with world.store.transaction() as connection:
            await close_grant(connection, 1)
        assert b" 407 " in await get(port, "http://granted.test/", access=access)
        async with world.store.transaction() as connection:
            with pytest.raises(ValueError, match="made already"):
                await open_grant(connection, 1, [], 60)


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_grant_ends_by_itself(world: World) -> None:
    await approved(world, "granted.test")
    async with world.store.transaction() as connection:
        _, access = await open_grant(connection, 1, [], 0.2)
    await asyncio.sleep(0.3)
    async with world.proxy() as port:
        assert b" 407 " in await get(port, "http://granted.test/", access=access)


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_no_grant_without_an_approval_nor_for_a_registered_host(
    world: World,
) -> None:
    await approved(world, "granted.test", "denied")
    await approved(world, "API.test.")
    async with world.store.transaction() as connection:
        for approval, why in ((1, "not approved"), (2, "tool calls"), (9, "not approved")):
            with pytest.raises(ValueError, match=why):
                await open_grant(connection, approval, ["api.test"], 60)


def test_registered_hosts_are_those_of_the_configuration() -> None:
    config: Any = SimpleNamespace(
        mcp_servers=[
            SimpleNamespace(url="https://MCP.example.com/x"),
            SimpleNamespace(url=None),
        ],
        apis=[SimpleNamespace(base_url="https://api.example.com:8443/v1")],
        llm=[SimpleNamespace(url="http://llm.example.com/v1")],
        emergency_webhook=SimpleNamespace(reveal=lambda: "https://hook.example.com/abc"),
    )
    assert registered_hosts(config) == {
        "mcp.example.com",
        "api.example.com",
        "llm.example.com",
        "hook.example.com",
    }


def test_client_that_hides_which_host_it_is_for_is_refused() -> None:
    whole = hello_for("open.test")[5:]
    place = 4 + 2 + 32
    place += 1 + whole[place]
    place += 2 + int.from_bytes(whole[place : place + 2])
    place += 1 + whole[place]
    size = int.from_bytes(whole[place : place + 2])
    hidden = (0xFE0D).to_bytes(2) + (4).to_bytes(2) + b"abcd"
    with_it = whole[:place] + (size + len(hidden)).to_bytes(2) + whole[place + 2 :] + hidden
    with pytest.raises(ValueError, match="hides"):
        server_name(with_it)


@pytest.mark.ac("AC-014-4")
def test_ac_014_4_networks_of_the_proxy_itself_are_kept_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As Linux writes them: 172.30.0.0/16 and 10.9.8.0/24 are its own, and there is a way
    out through 172.30.0.1."""
    routes = tmp_path / "route"
    routes.write_text(
        "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
        "eth0 00000000 01001EAC 0003 0 0 0 00000000 0 0 0\n"
        "eth0 00001EAC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
        "eth1 0008090A 00000000 0001 0 0 0 00FFFFFF 0 0 0\n"
    )
    own = _own_networks(routes)
    assert [str(one) for one in own] == ["172.30.0.0/16", "10.9.8.0/24"]
    monkeypatch.setattr("mindo.egress._own_networks", lambda: own)
    for address in ("172.30.0.5", "10.9.8.7", "::ffff:172.30.0.5"):
        assert not may_be_reached(address)
    for address in ("172.31.0.5", "10.9.9.7", "93.184.216.34"):
        assert may_be_reached(address)
    assert _own_networks(tmp_path / "none") == []


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("93.184.216.34", True),
        ("2606:4700::1111", True),
        ("10.9.9.9", False),
        ("172.18.0.1", False),
        ("192.168.0.1", False),
        ("100.64.0.1", False),
        ("fd00:ec2::254", False),
        ("::ffff:10.0.0.1", False),
        ("64:ff9b::a00:1", False),
        ("2002:a00:1::", False),
        ("fec0::1", False),
        ("224.0.0.1", False),
    ],
)
def test_public_address_is_one_of_the_internet(address: str, public: bool) -> None:
    assert is_public(address) is public


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_approved_name_leads_to_no_place_inside(world: World) -> None:
    """Whoever the name belongs to has it stand for an address inside, or for that of a
    registered API. What the operator has allowed by itself may be inside."""
    world.public = is_public  # type: ignore[assignment]
    world.names |= {"granted.test": ["10.9.9.9"], "open.test": ["10.9.9.9"]}
    await approved(world, "granted.test")
    async with world.store.transaction() as connection:
        _, access = await open_grant(connection, 1, ["api.test"], 60)
    async with world.proxy() as port:
        assert b" 403 " in await get(port, "http://granted.test/", access=access)
        for same in ("93.184.216.99", "::ffff:93.184.216.99", "64:ff9b::5db8:d863"):
            world.names["granted.test"] = [same]
            assert b" 403 " in await get(port, "http://granted.test/", access=access)
        world.names["granted.test"] = ["93.184.216.34"]
        there = world.names.pop("api.test")  # it cannot be looked up at the moment
        assert b" 502 " in await get(port, "http://granted.test/", access=access)
        assert (await get(port, "http://open.test/")).endswith(b"hi")
        world.names["api.test"] = there
        world.connected.clear()
        world.names["granted.test"] = ["10.9.9.9", "93.184.216.99", "93.184.216.34"]
        assert (await get(port, "http://granted.test/", access=access)).endswith(b"hi")
        assert (await get(port, "http://open.test/")).endswith(b"hi")
    assert world.connected == [("93.184.216.34", 80), ("10.9.9.9", 80)]
    assert [allowed for _, _, allowed in await world.log()] == [False] * 5 + [True] * 3


@pytest.mark.docker
@pytest.mark.ac("AC-014-4")
async def test_ac_014_4_only_the_request_that_was_looked_at_gets_out(world: World) -> None:
    second = b"GET / HTTP/1.1\r\nHost: evil.test\r\n\r\n"
    signed = f"Proxy-Authorization: Basic {auth()}"
    post = "POST http://open.test/ HTTP/1.1"
    async with world.proxy() as port:
        await ask(port, "GET http://open.test/ HTTP/1.1", signed, then=second)
        await ask(port, post, signed, "Content-Length: 4", then=b"body" + second)
        for odd in (
            ["Transfer-Encoding: chunked"],
            ["Content-Length: -1"],
            ["Content-Length: 1"] * 2,
        ):
            assert b" 4" in (await ask(port, post, signed, *odd, then=b"x"))[:13]
    heard = b"".join(world.heard)
    assert b"evil" not in heard
    assert b"\r\n\r\nbody" in heard
    assert b"Content-Length: 4" in heard


@pytest.mark.docker
async def test_one_workspace_does_not_take_the_room_of_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mindo.egress._MOST_FROM_ONE", 5)
    async with world.proxy() as port:
        silent = [await asyncio.open_connection("127.0.0.1", port) for _ in range(5)]
        assert await ask(port, "GET http://open.test/ HTTP/1.1") == b""
        for _, writer in silent:
            writer.close()
        await asyncio.sleep(0.1)
        assert (await get(port, "http://open.test/")).endswith(b"hi")


@pytest.mark.docker
async def test_client_that_has_gone_away_is_not_waited_for(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host that never answers, and a client that gives up on it."""
    monkeypatch.setattr("mindo.egress._MOST_AT_ONCE", 3)
    silent = asyncio.Event()

    async def never(reader: Any, writer: Any) -> None:
        await silent.wait()
        writer.close()

    world.upstream = never  # type: ignore[method-assign]
    async with world.proxy() as port:
        for _ in range(3):
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            signed = f"Proxy-Authorization: Basic {auth()}"
            writer.write(f"GET http://open.test/ HTTP/1.1\r\n{signed}\r\n\r\n".encode())
            await writer.drain()
            await asyncio.sleep(0.1)
            writer.close()
        await asyncio.sleep(0.2)
        last = asyncio.create_task(get(port, "http://open.test/"))
        await asyncio.sleep(0.2)
        silent.set()
        assert b" 429 " not in await last
