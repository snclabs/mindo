"""A stand-in for a registered API, and for whatever host a redirect leads to.

Every request that arrives is kept, with its headers, so a test can see where a request
went and what it carried. The API reads a path as a lenient server does: escapes are
undone before the endpoint is looked for, so "/orders/5%2Frefund" is the refund of order 5.
"""

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

HOST = "api.example.com"
ELSEWHERE = "elsewhere.example.com"


@dataclass
class Seen:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes


@dataclass
class RecordingApi:
    """Answers as the API for its own address (with or without the prefix /v2), and as
    some other host for every other address."""

    scheme: str = "https"
    port: int | None = None
    seen: list[Seen] = field(default_factory=list)
    back_to: str = ""
    # What "/page" answers with, refusing the call: an API that repeats what it was sent.
    page: bytes = b""
    page_kind: str = "text/html; charset=utf-8"

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(
            Seen(request.method, str(request.url), dict(request.headers), request.content)
        )
        url = request.url
        if (url.scheme, url.host, url.port) != (self.scheme, HOST, self.port):
            return httpx.Response(200, json={"reached": str(url)})
        return self._answer(request, url.path.removeprefix("/v2"))

    def _answer(self, request: httpx.Request, path: str) -> httpx.Response:
        method = request.method
        if path == "/admin/back":
            # Sends the call back in, to a path that is chosen out here.
            return httpx.Response(307, headers={"Location": self.back_to})
        if path.startswith("/moved/"):
            return self._moved(request, path.removeprefix("/moved/"))
        if path == "/orders" and method == "POST":
            return httpx.Response(201, json={"created": json.loads(request.content)})
        if path.startswith("/orders/") and path.endswith("/refund") and method == "POST":
            return httpx.Response(200, json={"did": "refund", "order": path.split("/")[2]})
        if path.startswith("/orders/"):
            order = path.removeprefix("/orders/")
            if order == "missing":
                return httpx.Response(404, json={"error": "no such order"})
            if method == "DELETE":
                return httpx.Response(204)
            return httpx.Response(200, json={"id": order, "state": "paid"})
        if path == "/search":
            return httpx.Response(200, json={"query": dict(request.url.params.multi_items())})
        if path == "/echo":
            return httpx.Response(200, json={"headers": dict(request.headers)})
        if path == "/anything":
            said = {"args": dict(request.url.params), "headers": dict(request.headers)}
            return httpx.Response(200, json=said)
        if path == "/login":
            cookies = [
                ("Set-Cookie", "session=of-the-api; Path=/"),
                ("Set-Cookie", "sso=of-the-api; Domain=example.com; Path=/"),
            ]
            return httpx.Response(200, headers=cookies, json={"logged": "in"})
        if path == "/plans":
            said = {"token_type": "Bearer", "plan": "Basic", "note": "Basically fine. mindo may."}
            return httpx.Response(200, json=said)
        if path == "/rows":
            rows = [{"id": number, "state": "paid", "note": "ok"} for number in range(60_000)]
            return httpx.Response(200, json=rows)
        if path == "/page":
            return httpx.Response(401, content=self.page, headers={"Content-Type": self.page_kind})
        if path == "/boom":
            return httpx.Response(500, text="internal error\n  at handler line 7")
        if path == "/binary":
            raw = bytes(range(256)) * 4
            return httpx.Response(200, content=raw, headers={"Content-Type": "image/png"})
        if path == "/korean":
            kind = {"Content-Type": "text/plain; charset=euc-kr"}
            return httpx.Response(200, content="주문 완료".encode("euc-kr"), headers=kind)
        if path == "/large":
            return httpx.Response(200, text="0123456789" * 30_000)
        if path == "/slow":
            raise httpx.ReadTimeout("the API did not answer", request=request)
        if path == "/down":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(404, json={"error": f"no route {method} {path}"})

    def _moved(self, request: httpx.Request, where: str) -> httpx.Response:
        prefix = "/v2" if request.url.path.startswith("/v2") else ""
        here = f"{self.scheme}://{HOST}" + (f":{self.port}" if self.port else "")
        self.back_to = f"{here}{prefix}/orders/chosen-elsewhere"
        places: dict[str, tuple[int, str]] = {
            "same": (302, f"{prefix}/orders/1"),
            "moved-for-good": (301, f"{prefix}/orders/1"),
            "kept-for-good": (308, f"{prefix}/orders"),
            "away": (302, f"https://{ELSEWHERE}/landing"),
            "port": (302, f"https://{HOST}:8443/orders/1"),
            "plain": (302, f"http://{HOST}/orders/1"),
            "other-scheme": (302, f"http://{HOST}:{self.port}/orders/1"),
            "outside": (302, "/admin/keys"),
            "sibling": (302, f"{prefix}-old/orders/1"),
            "prefix-itself": (302, prefix or "/"),
            "dots": (302, f"{prefix}/orders/../../admin/keys"),
            "escaped-dots": (302, f"{prefix}/%2e%2e/admin/keys"),
            "escaped-slash": (302, f"{prefix}/..%2fadmin/keys"),
            "twice-escaped": (302, f"{prefix}/%252e%252e%252fadmin/keys"),
            "semicolon": (302, f"{prefix}/..;/admin/keys"),
            "backslash": (302, f"{prefix}/..%5cadmin%5ckeys"),
            "back": (302, "/admin/back"),
            "with-key": (
                302,
                f"https://{ELSEWHERE}/?key={request.headers.get('authorization', '')[7:]}",
            ),
            "loop": (302, f"{prefix}/moved/loop"),
            "see-other": (303, f"{prefix}/orders/1"),
            "kept": (307, f"{prefix}/orders"),
            "nowhere": (302, ""),
            "file": (302, "file:///etc/hostname"),
        }
        status, location = places[where]
        headers: dict[str, Any] = {"Location": location} if location else {}
        return httpx.Response(status, headers=headers)
