"""The only way out of a workspace: a proxy that lets through to the allowed hosts.

Whoever connects says with a name and a secret which workspace it is. The registered MCP
servers, APIs and LLMs are never let through: those are reached by tool calls alone. Every
connection that is asked for is noted, with whether it was let through.

What is inside an encrypted connection cannot be seen. That it goes to the host it was
asked for is checked by the name the client gives when it begins to encrypt.
"""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import socket
import struct
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

from mindo.config import Config
from mindo.config.values import host_of
from mindo.store import Store, StoreError, storable

_LOG = logging.getLogger(__name__)
_LONGEST_HEAD = 64 * 1024
_HEAD_SECONDS = 15.0
_CONNECT_SECONDS = 20.0
_IDLE_SECONDS = 600.0
_CHUNK = 64 * 1024
_MOST_AT_ONCE = 64  # connections of one workspace
_MOST_FROM_ONE = 128  # and those from one address, also before it is known whose they are
_LONGEST_HOST = 255
_HOST = re.compile(r"[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?")
_HOW_TO_ASK = "If the task cannot be done without it, ask for it with request_external_access."


class _Refused(Exception):
    """The connection is not let through. The text is for whoever asked for it."""

    def __init__(self, status: str, text: str) -> None:
        super().__init__(text)
        self.status = status


@dataclass(frozen=True)
class Pass:
    """What a command says to the proxy to be known. The secret is kept nowhere else."""

    user: str
    secret: str

    @classmethod
    def new(cls, name: str) -> Pass:
        return cls(f"{name}-{secrets.token_hex(8)}", secrets.token_urlsafe(32))

    @property
    def hash(self) -> str:
        # It is as random as a key, so that one plain hash keeps it safe.
        return hashlib.sha256(self.secret.encode()).hexdigest()


@dataclass(frozen=True)
class _Known:
    task: int | None
    granted: str | None  # one more host, for this command alone


def registered_hosts(config: Config) -> frozenset[str]:
    """The hosts that only tool calls and mindo itself may reach."""
    found = {host_of(server.url) for server in config.mcp_servers if server.url}
    found |= {host_of(api.base_url) for api in config.apis}
    found |= {host_of(llm.url) for llm in config.llm}
    if config.emergency_webhook is not None:
        found.add(host_of(config.emergency_webhook.reveal()))
    return frozenset(found - {""})


_IN_IPV6 = ipaddress.IPv6Network("64:ff9b::/96")


def seen_as(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """The machine an address leads to. An address of the old kind can be written as one of
    the new kind in several ways: each of them is that same machine."""
    one = ipaddress.ip_address(address.partition("%")[0])
    if isinstance(one, ipaddress.IPv4Address):
        return one
    if one in _IN_IPV6:
        return ipaddress.IPv4Address(int(one) & 0xFFFFFFFF)
    return one.ipv4_mapped or one.sixtofour or one


def plain_host(host: str) -> str:
    """A host name as it is compared: one writing for each. Empty for what is none."""
    host = host.strip().rstrip(".").lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return str(seen_as(host))
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii") if not host.isascii() else host
    except UnicodeError:
        return ""
    return host if len(host) <= _LONGEST_HOST and _HOST.fullmatch(host) else ""


def _own_networks(routes: Path = Path("/proc/net/route")) -> list[ipaddress.IPv4Network]:
    """The networks this process is in itself: where the database is, and other workspaces."""
    found = []
    try:
        lines = routes.read_text().splitlines()[1:]
    except OSError:
        return []
    for line in lines:
        fields = line.split()
        if len(fields) > 7 and fields[2] == "00000000" and fields[7] != "00000000":
            address, mask = (
                socket.inet_ntoa(struct.pack("<L", int(fields[place], 16))) for place in (1, 7)
            )
            found.append(ipaddress.IPv4Network(f"{address}/{mask}", strict=False))
    return found


def may_be_reached(address: str) -> bool:
    """Whether an address that a name stands for is one out there, and not this machine, its
    neighbours, or the place where a cloud keeps the keys of its machines."""
    one = seen_as(address)
    if one.is_loopback or one.is_link_local or one.is_multicast or one.is_unspecified:
        return False
    if one.is_reserved:
        return False
    return not any(one in network for network in _own_networks() if one.version == 4)


def is_public(address: str) -> bool:
    """Whether an address is one of the internet, where everybody gets the same."""
    one = seen_as(address)
    if isinstance(one, ipaddress.IPv6Address) and one.is_site_local:
        return False
    return one.is_global and not one.is_multicast


def server_name(hello: bytes) -> str | None:
    """The host a client names as it begins to encrypt; None when it names none. Raises
    ValueError for what is no such beginning."""
    try:
        if hello[0] != 1:
            raise ValueError("no TLS")
        place = 4 + 2 + 32
        place += 1 + hello[place]
        place += 2 + int.from_bytes(hello[place : place + 2])
        place += 1 + hello[place]
        if place == len(hello):
            return None
        end = place + 2 + int.from_bytes(hello[place : place + 2])
        place += 2
        names = []
        while place + 4 <= end:
            kind, size = struct.unpack(">HH", hello[place : place + 4])
            if kind == 0xFE0D:
                raise ValueError("it hides which host it is for")
            if kind == 0:
                inside = hello[place + 4 : place + 4 + size]
                length = int.from_bytes(inside[3:5])
                if inside[2] != 0 or len(inside) != 5 + length:
                    raise ValueError("no name")
                names.append(inside[5 : 5 + length].decode("ascii"))
            place += 4 + size
    except IndexError, struct.error, UnicodeDecodeError:
        raise ValueError("no TLS") from None
    if len(names) > 1:
        raise ValueError("it names more than one host")
    return names[0] if names else None


async def _hello(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """The beginning of an encrypted connection: as it came, and the message in it."""
    raw = message = b""
    while len(message) < 4 or len(message) < 4 + int.from_bytes(message[1:4]):
        head = await reader.readexactly(5)
        size = int.from_bytes(head[3:5])
        if head[0] != 22 or head[1] != 3 or not size or len(raw) > _LONGEST_HEAD:
            raise ValueError("no TLS")
        body = await reader.readexactly(size)
        raw, message = raw + head + body, message + body
    return raw, message[: 4 + int.from_bytes(message[1:4])]


async def open_grant(
    connection: psycopg.AsyncConnection, approval: int, registered: Iterable[str], seconds: float
) -> tuple[str, Pass]:
    """Open what an approver has approved: one host, for one command, for so long at most.
    Gives the host, and what the command has to say to the proxy. Raises ValueError when
    there is no such approval, when it was used before, or for a registered host."""
    access = Pass.new(f"grant{approval}")
    found = await connection.execute(
        "UPDATE egress_grants g SET used_at = clock_timestamp(), proxy_user = %s,"
        " proxy_secret_hash = %s, ends_at = clock_timestamp() + make_interval(secs => %s)"
        " FROM approvals a WHERE a.id = g.approval_id AND g.approval_id = %s"
        " AND g.used_at IS NULL AND a.status = 'approved' AND a.kind = 'external_access'"
        " AND a.task_id = g.task_id RETURNING g.host",
        (access.user, access.hash, seconds, approval),
    )
    row = await found.fetchone()
    if row is None:
        raise ValueError("this transfer is not approved, or was made already")
    if plain_host(row[0]) in {plain_host(one) for one in registered}:
        raise ValueError(f"{row[0]} is reached by tool calls alone")
    return str(row[0]), access


async def close_grant(connection: psycopg.AsyncConnection, approval: int) -> None:
    await connection.execute(
        "UPDATE egress_grants SET ends_at = clock_timestamp() WHERE approval_id = %s"
        " AND ends_at > clock_timestamp()",
        (approval,),
    )


Resolve = Callable[[str, int], Awaitable[list[str]]]
Connect = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def _resolve(host: str, port: int) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(one[4][0]) for one in found))


class Egress:
    """The proxy. serve() it where the workspaces can reach it."""

    def __init__(
        self,
        store: Store,
        allowed: Iterable[str],
        registered: Iterable[str],
        *,
        resolve: Resolve = _resolve,
        reachable: Callable[[str], bool] = may_be_reached,
        public: Callable[[str], bool] = is_public,
        connect: Connect = asyncio.open_connection,
        idle_seconds: float = _IDLE_SECONDS,
    ) -> None:
        self._store = store
        self._allowed = {plain_host(one) for one in allowed} - {""}
        self._registered = {plain_host(one) for one in registered} - {""}
        self._resolve = resolve
        self._reachable = reachable
        self._public = public
        self._connect = connect
        self._idle = idle_seconds
        self._open: dict[int | None, int] = {}
        self._from: dict[str, int] = {}

    async def serve(self, host: str, port: int) -> asyncio.Server:
        return await asyncio.start_server(self._one, host, port, limit=_LONGEST_HEAD)

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = str((writer.get_extra_info("peername") or ("",))[0])
        if self._from.get(peer, 0) >= _MOST_FROM_ONE:
            writer.close()  # so that nobody takes up the room of the others
            return
        self._from[peer] = self._from.get(peer, 0) + 1
        try:
            await self._serve_one(reader, writer)
        finally:
            self._from[peer] -= 1
            if not self._from[peer]:
                del self._from[peer]

    async def _serve_one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                await self._handle(reader, writer)
            except _Refused as error:
                await self._answer(writer, error.status, str(error))
        except (OSError, EOFError, TimeoutError, asyncio.LimitOverrunError, ValueError) as error:
            _LOG.debug("a connection ended: %s", type(error).__name__)
        except StoreError as error:
            # Who it is cannot be told, or not noted: nothing is let through.
            _LOG.error("nothing is let out: %s", error)
            with contextlib.suppress(OSError):
                await self._answer(writer, "503 Service Unavailable", "mindo cannot check this.")
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    @staticmethod
    async def _answer(writer: asyncio.StreamWriter, status: str, text: str) -> None:
        body = f"{text}\n".encode()
        more = 'Proxy-Authenticate: Basic realm="mindo"\r\n' if status.startswith("407") else ""
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n{more}"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        async with asyncio.timeout(_HEAD_SECONDS):
            await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(_HEAD_SECONDS):
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        first, *lines = head[:-4].split("\r\n")
        try:
            method, target, version = first.split(" ")
            if not method.isalpha() or version not in ("HTTP/1.1", "HTTP/1.0"):
                raise ValueError("no HTTP")
        except ValueError:
            raise _Refused("400 Bad Request", "This is no request to a proxy.") from None
        headers = []
        for line in lines:
            name, colon, value = line.partition(":")
            if not colon or not name or name != name.strip() or not line.isprintable():
                raise _Refused("400 Bad Request", "A header cannot be read.")
            headers.append((name, value.strip()))
        tunnel = method == "CONNECT"
        try:
            parts = urlsplit(f"//{target}" if tunnel else target)
            asked, port = parts.hostname or "", parts.port or (443 if tunnel else 80)
        except ValueError:
            raise _Refused("400 Bad Request", "The address cannot be read.") from None
        if not asked or (not tunnel and parts.scheme != "http") or "@" in parts.netloc:
            raise _Refused("400 Bad Request", "The address cannot be read.")
        known = await self._who(headers)
        host = plain_host(asked)
        if known is None:
            await self._note(None, host or asked, False)
            raise _Refused("407 Proxy Authentication Required", "Only workspaces get out here.")
        problem = self._problem(host, known)
        if problem:
            await self._note(known.task, host or asked, False)
            raise _Refused("403 Forbidden", problem)
        body = None if tunnel else _length_of_body(headers)
        if self._open.get(known.task, 0) >= _MOST_AT_ONCE:
            raise _Refused("429 Too Many Requests", "Too many connections at the same time.")
        self._open[known.task] = self._open.get(known.task, 0) + 1
        try:
            out_reader, out_writer = await self._reach(host, port, known)
            try:
                if tunnel:
                    await self._begin_tunnel(host, known, reader, writer, out_writer)
                else:
                    await self._note(known.task, host, True)
                    path = parts.path or "/"
                    path += f"?{parts.query}" if parts.query else ""
                    self._pass_on(method, path, version, parts.netloc, headers, out_writer)
                await self._relay(reader, writer, out_reader, out_writer, body)
            finally:
                out_writer.close()
                with contextlib.suppress(OSError):
                    await out_writer.wait_closed()
        finally:
            self._open[known.task] -= 1

    async def _begin_tunnel(
        self,
        host: str,
        known: _Known,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        out_writer: asyncio.StreamWriter,
    ) -> None:
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        try:
            async with asyncio.timeout(_HEAD_SECONDS):
                raw, message = await _hello(reader)
            named = server_name(message)
            # A client gives no name where the host is an address and not a name.
            fits = plain_host(named) == host if named else _is_address(host)
        except ValueError, EOFError, TimeoutError:
            fits = False
        await self._note(known.task, host, fits)
        if not fits:
            raise ValueError("what was begun is not an encrypted connection to that host")
        out_writer.write(raw)

    @staticmethod
    def _pass_on(
        method: str,
        path: str,
        version: str,
        netloc: str,
        headers: list[tuple[str, str]],
        out_writer: asyncio.StreamWriter,
    ) -> None:
        """The request as the host gets it. It is for that host, whatever else it says, and
        the only one on its connection."""
        own = {"host", "connection", "keep-alive", "upgrade"}
        kept = [
            f"{name}: {value}"
            for name, value in headers
            if name.lower() not in own and not name.lower().startswith("proxy-")
        ]
        lines = [f"{method} {path} {version}", f"Host: {netloc}", *kept, "Connection: close"]
        out_writer.write("\r\n".join([*lines, "", ""]).encode("latin-1"))

    async def _who(self, headers: list[tuple[str, str]]) -> _Known | None:
        given = [value for name, value in headers if name.lower() == "proxy-authorization"]
        kind, _, encoded = given[0].partition(" ") if len(given) == 1 else ("", "", "")
        if kind.lower() != "basic":
            return None
        try:
            user, _, secret = base64.b64decode(encoded, validate=True).decode().partition(":")
        except ValueError:
            return None
        async with self._store.transaction() as connection:
            found = await connection.execute(
                "SELECT task_id, NULL, proxy_secret_hash FROM sandboxes"
                " WHERE proxy_user = %(user)s AND removed_at IS NULL"
                " UNION ALL SELECT task_id, host, proxy_secret_hash FROM egress_grants"
                " WHERE proxy_user = %(user)s AND ends_at > clock_timestamp()",
                {"user": storable(user)},
            )
            row = await found.fetchone()
        if row is None or not hmac.compare_digest(row[2], Pass(user, secret).hash):
            return None
        return _Known(row[0], None if row[1] is None else plain_host(row[1]))

    def _problem(self, host: str, known: _Known) -> str | None:
        if not host:
            return "This is no name of a host."
        if host in self._registered:
            return (
                f"{host} is a registered MCP server, API or LLM. It is not reached from a"
                " workspace: use the tools that are there for it."
            )
        if host in self._allowed or host == known.granted:
            return None
        return f"{host} is not an allowed host. {_HOW_TO_ASK}"

    async def _reach(
        self, host: str, port: int, known: _Known
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """A connection to the host: to an address that was looked at, not to its name, which
        might stand for another one the next time."""
        try:
            async with asyncio.timeout(_CONNECT_SECONDS):
                addresses = await self._resolve(host, port)
        except OSError, TimeoutError, UnicodeError:
            raise _Refused("502 Bad Gateway", f"{host} is not found.") from None
        good = [one for one in addresses if self._reachable(one)]
        if host not in self._allowed:
            # The approver has seen a name. Whoever that name belongs to may have it stand
            # for a place inside, or for what is registered here: neither was approved.
            registered = await self._registered_addresses(port, host, known)
            good = [one for one in good if self._public(one) and seen_as(one) not in registered]
        if not good:
            await self._note(known.task, host, False)
            raise _Refused("403 Forbidden", f"{host} stands for an address that is kept from you.")
        for address in good[:4]:
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(_CONNECT_SECONDS):
                    return await self._connect(address, port)
        raise _Refused("502 Bad Gateway", f"{host} does not answer.")

    async def _registered_addresses(
        self, port: int, asked: str, known: _Known
    ) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
        found: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
        for host in sorted(self._registered):
            try:
                async with asyncio.timeout(_CONNECT_SECONDS):
                    found.update(seen_as(one) for one in await self._resolve(host, port))
            except OSError, TimeoutError, UnicodeError:
                _LOG.warning("no approved transfer is made: %s is not found", host)
                await self._note(known.task, asked, False)
                raise _Refused(
                    "502 Bad Gateway", "It cannot be told whether this leads to a registered host."
                ) from None
        return found

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        out_reader: asyncio.StreamReader,
        out_writer: asyncio.StreamWriter,
        most: int | None,
    ) -> None:
        """Pass on what comes, both ways. most is how much of what the client says belongs
        to its request: what comes after that is another one, which nobody has looked at, and
        goes nowhere."""
        loop = asyncio.get_running_loop()
        heard = loop.time()

        async def one_way(
            source: asyncio.StreamReader, sink: asyncio.StreamWriter, left: int | None
        ) -> None:
            nonlocal heard
            while left != 0 and (some := await source.read(min(_CHUNK, left or _CHUNK))):
                heard = loop.time()
                left = None if left is None else left - len(some)
                sink.write(some)
                await sink.drain()
            while left == 0 and await source.read(_CHUNK):
                pass
            if left is None and sink.can_write_eof():
                sink.write_eof()

        ways = [
            asyncio.create_task(one_way(reader, out_writer, most)),
            asyncio.create_task(one_way(out_reader, writer, None)),
        ]
        try:
            # What the host says is the end of it, or an error on either side.
            # A client that has gone away after its request waits for no answer either.
            while not ways[1].done() and not (
                ways[0].done() and (most is not None or ways[0].exception())
            ):
                left = heard + self._idle - loop.time()
                if left <= 0:
                    return
                waiting = [one for one in ways if not one.done()]
                await asyncio.wait(waiting, timeout=left, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for one in ways:
                one.cancel()
            await asyncio.gather(*ways, return_exceptions=True)

    async def _note(self, task: int | None, host: str, allowed: bool) -> None:
        async with self._store.transaction() as connection:
            await connection.execute(
                "INSERT INTO egress_log (task_id, host, allowed) VALUES (%s, %s, %s)",
                (task, storable(host[:_LONGEST_HOST]), allowed),
            )


def _length_of_body(headers: list[tuple[str, str]]) -> int:
    """How long the body of a request is that is not encrypted."""
    lengths = [value for name, value in headers if name.lower() == "content-length"]
    if any(name.lower() == "transfer-encoding" for name, _ in headers):
        raise _Refused("411 Length Required", "Say how long the request is.")
    if not lengths:
        return 0
    if len(lengths) > 1 or not (lengths[0].isascii() and lengths[0].isdigit()):
        raise _Refused("400 Bad Request", "The length cannot be read.")
    return int(lengths[0])


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
