"""A card that is not here.

The reader's card lives in a card service somewhere on the LAN -- jCardSim
running the real Satochip or SeedKeeper applet, leased to this page -- and
every APDU travels to it over a *link*. The link is any object with

    call(op, **fields) -> dict          (synchronous; raises RemoteLinkError)

and nothing in this file knows what is on the other side of it. In the browser
the worker's JS channel is the link (``wallet-remote.js``: request out by
postMessage, reply back through shared memory). On a CPython host --
the Robot suites, a plain prompt -- ``remote_link.WebSocketLink`` is. Both
reach the same ``card_service`` protocol, so the tests exercise the transport
the wallet uses rather than a model of it.

What is deliberately different from ``simulated_card.py``: nothing is emulated.
The applet on the far side decides every status word, including the ones the
in-browser emulation avoids (the secure channel, PKI, encrypted export). What
is the same: the pyscard-shaped surface above it, so pysatochip and the wallet
run unmodified either way.
"""

import json

from smartcard.Exceptions import CardConnectionException

# Index of the remote slot in the tray: after the three simulated ones, so the
# tray's layout stays `INSERTED` in 0..CARD_COUNT-1 or this. Mirrored in
# wallet-cards.js (REMOTE_INDEX).
REMOTE_INDEX = 3
KIND_REMOTE = 2

APPLETS = {
    # type -> (AID the wallet selects, the name the tray prints)
    "satochip": ("5361746F4368697000", "Satochip"),
    "seedkeeper": ("536565644B656570657200", "SeedKeeper"),
}

INS_GET_STATUS = 0x3C


class RemoteLinkError(Exception):
    """The link refused or could not deliver: the message is the protocol's error code."""

    def __init__(self, code, **detail):
        super().__init__(code)
        self.code = code
        self.detail = detail


class JsLink:
    """The browser's link, from Python: js is wallet-remote.js's worker half,
    with request(text) -> reply text (both JSON, synchronous: it parks on
    shared memory for one round trip) and card() -> "id|type"."""

    def __init__(self, js):
        self._js = js

    def card(self):
        return self._js.card()

    def call(self, op, **fields):
        reply = json.loads(self._js.request(json.dumps({"op": op, **fields}, separators=(",", ":"))))
        if not reply.get("ok"):
            raise RemoteLinkError(reply.get("error", "unknown"),
                                  **{k: v for k, v in reply.items() if k not in ("ok", "id", "error")})
        return reply


class RemoteCard:
    """One leased virtual card as pysatochip sees it.

    State the tray shows (blank / initialised / seeded, PIN tries left) is read
    from the card itself with SELECT + GET STATUS, which need no PIN, rather
    than tracked here: the applet is the only thing that knows.
    """

    APPLET = "Remote"
    KIND = KIND_REMOTE

    def __init__(self, link, card_id, card_type, log=None):
        self.link = link
        self._log = log
        self.card_id = card_id
        self._type = card_type
        self.aid, self.APPLET = APPLETS.get(card_type, (None, card_type or "Remote"))
        self.label = card_id
        self.index = REMOTE_INDEX
        self.atr = []
        self.setup_done = False
        self.is_seeded = False
        self.remaining_tries = [0, 0, 0, 0]
        self.attached = False
        self._cplc = None
        self._iin = b""
        self._cin = b""
        self._picked = None

    # -- transport ----------------------------------------------------------

    def _identity(self):
        """Adopt the card the user picked on the page, when the link knows it.

        The browser's link exposes card() -> "id|type" (wallet-remote.js); a
        CPython WebSocketLink does not, and the tests name the card up front.
        Cheap enough to ask at every mention: it is a read of shared memory."""
        if not hasattr(self.link, "card"):
            return
        picked = self.link.card()
        if picked and picked != self._picked:
            self._picked = picked
            card_id, _, card_type = picked.partition("|")
            self.card_id, self.label = card_id, card_id
            self.aid, self.APPLET = APPLETS.get(card_type, (None, card_type or "Remote"))

    def connect(self):
        """Attach through the link (exclusive on the service side)."""
        self._identity()
        try:
            info = self.link.call("connect", card=self.card_id)
        except RemoteLinkError as exc:
            self.attached = False
            raise CardConnectionException(f"remote card {self.card_id}: {exc.code}") from exc
        self.attached = True
        self.atr = list(bytes.fromhex(info.get("atr", "")))
        return info

    def disconnect(self):
        if self.attached:
            try:
                self.link.call("disconnect")
            except RemoteLinkError:
                pass
        self.attached = False

    def transmit(self, apdu):
        """One APDU, returning pyscard's (response, sw1, sw2)."""
        if len(apdu) < 4:
            raise CardConnectionException("malformed APDU")
        if not self.attached:
            self.connect()
        try:
            reply = self.link.call("transmit", apdu=bytes(apdu).hex())
        except RemoteLinkError as exc:
            self.attached = False
            raise CardConnectionException(f"remote card {self.card_id}: {exc.code}") from exc
        response = bytes.fromhex(reply["resp"])
        self._observe(apdu, response)
        return list(response[:-2]), response[-2], response[-1]

    def reset(self):
        return self.link.call("reset")

    # -- what the tray shows ----------------------------------------------------

    def _observe(self, apdu, response):
        """Read the card's state off replies the wallet itself asked for.

        Passive on purpose. The alternative -- asking the card for its status
        whenever the tray repaints -- would SELECT the applet, and a JavaCard
        applet loses its verified PIN when it is deselected: the repaint would
        log the wallet out of the card it was using.
        """
        # pysatochip sends GET DATA as a bare 4-byte header, so no Lc/Le is required here.
        if len(apdu) < 4 or len(response) < 2:
            return
        cla, ins, p1, p2 = apdu[0], apdu[1], apdu[2], apdu[3]
        body = response[:-2]
        if cla == 0x80 and ins == 0xCA:
            # The identity is whatever the card manager answered: the jCardSim
            # stand-in answers all three, the Oracle ISD answers CPLC and may
            # refuse IIN/CIN (6A88); pysatochip concatenates what it gets and
            # hashes that, so the same bytes are kept here, in the same order.
            if (p1, p2) == (0x9F, 0x7F):
                self._cplc, self._iin, self._cin = body if response[-2:] == b"\x90\x00" else b"", b"", b""
            elif (p1, p2) == (0x00, 0x42) and self._cplc is not None:
                self._iin = body if response[-2:] == b"\x90\x00" else b""
            elif (p1, p2) == (0x00, 0x45) and self._cplc is not None:
                self._cin = body if response[-2:] == b"\x90\x00" else b""
                if self._log is not None:
                    self._log(f"[card] {self.label} identity read off the wire: uid={self.uid_sha1}")
            return
        if response[-2:] != b"\x90\x00":
            return
        if cla == 0xB0 and ins == INS_GET_STATUS and len(body) >= 11:
            # [versions(4) | PIN0-PUK0-PIN1-PUK1 tries (4) | needs2FA | is_seeded |
            #  setupDone | needs_secure_channel (| nfc_policy on SeedKeeper)]
            self.remaining_tries = [body[4], body[5], body[6], body[7]]
            self.is_seeded = bool(body[9])
            self.setup_done = bool(body[10])

    @property
    def uid_sha1(self):
        """The identity pysatochip settles on, once the wallet has asked for it."""
        if self._cplc is None:
            return "unqueried"
        import hashlib
        return hashlib.sha1(self._cplc + self._iin + self._cin).hexdigest()


# ------------------------------------------------------------- the one slot

# The remote card, set by install_remote(). One per page: the tray has one
# remote slot, and a lease names the cards the user may put in it.
_remote = None
_log = None


def install_remote(link, card_id, card_type, log=None):
    """Give the reader its remote card. Called by the worker once the page has
    a link (a WebSocket to the card service, authenticated by a lease)."""
    global _remote, _log
    _remote = RemoteCard(link, card_id, card_type, log)
    _log = log
    return _remote


def remote_card():
    return _remote


def list_remote(link):
    """The cards the lease may use, as the service describes them."""
    reply = link.call("list")
    return reply.get("cards", [])
