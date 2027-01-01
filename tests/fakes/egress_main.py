"""The proxy as it runs in a container of its own, for the tests of the workspaces.

"open.test", "granted.test" and "api.test" stand for a web server in this same container.
"""

import asyncio
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from mindo.egress import Egress
from mindo.redact import Redactor
from mindo.store import Store


class Web(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = f"web says hello to {self.headers['Host']}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


async def resolve(host: str, port: int) -> list[str]:
    return ["127.0.0.2"] if host == "api.test" else ["127.0.0.1"]


async def main(database: str) -> None:
    Thread(target=ThreadingHTTPServer(("127.0.0.1", 8080), Web).serve_forever, daemon=True).start()
    store = Store(database, Redactor([]))
    await store.open()
    proxy = Egress(
        store,
        ["open.test"],
        ["api.test"],
        resolve=resolve,
        reachable=lambda address: True,
        public=lambda address: True,
    )
    async with await proxy.serve("0.0.0.0", 3128) as server:  # noqa: S104 - of a container
        print("ready", flush=True)
        await server.serve_forever()


asyncio.run(main(sys.argv[1]))
