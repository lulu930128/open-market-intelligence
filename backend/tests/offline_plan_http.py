"""In-process HTTP harness shared by regional plan tests."""

import asyncio
import atexit
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

# Create the Windows event loop before the suite installs its network guard.
ASGI_LOOP = asyncio.new_event_loop()
atexit.register(ASGI_LOOP.close)


class OfflineClient:
    def __init__(self, app):
        self.app = app

    def request(self, method, path, body=None):
        messages = []
        address = urlsplit(path)

        async def run():
            async def receive():
                return {
                    "type": "http.request",
                    "body": json.dumps(body).encode() if body is not None else b"",
                    "more_body": False,
                }

            async def send(message):
                messages.append(message)

            await self.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "http",
                    "path": address.path,
                    "raw_path": address.path.encode(),
                    "query_string": address.query.encode(),
                    "headers": [(b"content-type", b"application/json")],
                    "client": ("offline", 1),
                    "server": ("offline", 80),
                },
                receive,
                send,
            )

        ASGI_LOOP.run_until_complete(run())
        return SimpleNamespace(
            status_code=messages[0]["status"],
            json=lambda: json.loads(b"".join(m.get("body", b"") for m in messages[1:])),
        )

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, *, json):
        return self.request("POST", path, json)
