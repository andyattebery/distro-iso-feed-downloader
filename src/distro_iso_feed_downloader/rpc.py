"""A JSON-RPC client for aria2, small enough to read in one sitting.

Only three methods are needed, which is the point: we are supervising a process, not
building an aria2 GUI.

The token is passed as the first parameter (`token:<secret>`), which is aria2's convention.
Everything is loopback-only.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)


class RpcError(Exception):
    pass


class Rpc:
    def __init__(self, port: int, secret: str, *, timeout: float = 10.0) -> None:
        self.url = f"http://127.0.0.1:{port}/jsonrpc"
        self.token = f"token:{secret}"
        self._client = httpx.Client(timeout=timeout)

    def call(self, method: str, *params: Any) -> Any:
        body = {
            "jsonrpc": "2.0",
            "id": "1",
            "method": method,
            "params": [self.token, *params],
        }
        try:
            r = self._client.post(self.url, json=body)
            r.raise_for_status()
            doc = r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise RpcError(f"{method}: {e}") from e
        if "error" in doc:
            raise RpcError(f"{method}: {doc['error']}")
        return doc.get("result")

    def tell_status(self, gid: str, keys: list[str] | None = None) -> dict:
        keys = keys or [
            "gid",
            "status",
            "errorCode",
            "errorMessage",
            "completedLength",
            "totalLength",
            "files",
        ]
        return self.call("aria2.tellStatus", gid, keys)

    def shutdown(self) -> None:
        self.call("aria2.shutdown")

    def close(self) -> None:
        self._client.close()
