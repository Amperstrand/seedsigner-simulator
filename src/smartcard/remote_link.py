"""The link for CPython hosts: a synchronous WebSocket client of card_service.

Never imported in the browser, where the worker's JS channel is the link; this
is what the Robot suites and a plain Python prompt use to drive the very same
``RemoteCard`` over the very same protocol.

    from smartcard.remote_link import WebSocketLink
    link = WebSocketLink("ws://127.0.0.1:8765", token, origin="http://127.0.0.1:8771")
    link.open()                       # hello: refuses bad origin / token
    link.call("list")

Needs ``websockets`` >= 12 (its synchronous client). One request at a time,
which is also what the service allows.
"""

import hashlib
import json
import os

from smartcard.remote_card import RemoteLinkError

try:  # pragma: no cover - CPython only
    from websockets.sync.client import connect as _ws_connect
except ImportError:  # pragma: no cover
    _ws_connect = None


class WebSocketLink:
    def __init__(self, url, token, origin=None, timeout=15.0, log=None):
        if _ws_connect is None:
            raise RuntimeError("remote_link needs the 'websockets' package >= 12")
        self.url = url
        self._digest = hashlib.sha256(token.encode()).hexdigest() if token else None
        self._token = token
        self.origin = origin
        self.timeout = timeout
        self.log = log
        self.ws = None
        self._id = 0
        self.lease = None
        self.cards = []

    def open(self):
        headers = {"Origin": self.origin} if self.origin else {}
        self.ws = _ws_connect(self.url, additional_headers=headers, max_size=2 ** 20,
                              open_timeout=self.timeout, close_timeout=2)
        reply = self.call("hello", token=self._token)
        self.lease = reply.get("lease")
        self.cards = reply.get("cards", [])
        if self.log:
            self.log(f"[remote] lease {self.lease}: " + ", ".join(c["id"] for c in self.cards))
        return reply

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            finally:
                self.ws = None

    def call(self, op, **fields):
        if self.ws is None:
            raise RemoteLinkError("not_connected")
        self._id += 1
        fields.update(op=op, id=self._id)
        self.ws.send(json.dumps(fields, separators=(",", ":")))
        while True:
            raw = self.ws.recv(timeout=self.timeout)
            try:
                reply = json.loads(raw)
            except (TypeError, ValueError):
                raise RemoteLinkError("malformed_reply") from None
            if reply.get("id") != self._id:
                continue  # a stale reply to a request that already timed out
            if not reply.get("ok"):
                raise RemoteLinkError(reply.get("error", "unknown"),
                                      **{k: v for k, v in reply.items() if k not in ("ok", "id", "error")})
            return reply

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()


def token_from_env(env=None):
    """CARDSERVICE_TOKEN, or a file named by CARDSERVICE_TOKEN_FILE. Never logged."""
    env = env if env is not None else os.environ
    tok = env.get("CARDSERVICE_TOKEN")
    if tok:
        return tok.strip()
    path = env.get("CARDSERVICE_TOKEN_FILE")
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return None
