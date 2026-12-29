// The remote card channel, loaded by both the page and the worker.
//
// The fourth slot in the tray is not a card in the worker's Python but one on
// the other side of the LAN: a virtual JavaCard (the real applet in jCardSim)
// leased by a card service and reached over a WebSocket. The page owns that
// socket, because only the page has an event loop: the worker is blocked inside
// SeedSigner's controller for its whole life (see wallet-camera.js for why
// every other input crosses on shared memory instead of a postMessage).
//
// So one request goes: worker writes the request into shared memory and posts
// one message to the page (worker -> page works); the page sends it on the
// socket and, when the answer arrives, writes it back into shared memory and
// Atomics.notify's the worker, which was parked in Atomics.wait on the sequence
// slot. The page never blocks; the worker blocks only for the one round trip.
//
// Both halves live in this file because they have to agree byte-for-byte on the
// layout, and a layout written down twice drifts (the rule wallet-cards.js
// follows too). The page loads this with a script tag, the worker with
// importScripts.
//
// The protocol is card_service's (v1): JSON frames, one request in flight per
// connection, {"op":"hello","token":...} first. The lease token is typed by the
// user into the tray and lives in this page's memory only: not in the URL, not
// in storage, never logged.

(function (scope) {
  "use strict";

  // Int32 header slots.
  var SEQ = 0;       // page bumps when a reply is in the buffer. Page -> worker.
  var LEN = 1;       // reply length in bytes.
  var ERR = 2;       // nonzero when the page could not deliver (offline, refused).
  var CARD_SEQ = 3;  // page bumps when the card id / type below change.
  var CARD_LEN = 4;  // bytes of "id|type" text at CARD_OFF.

  var HEADER_BYTES = 32;
  var CARD_OFF = HEADER_BYTES;          // 256 B: "<card id>|<type>"
  var CARD_BYTES = 256;
  var REQ_OFF = CARD_OFF + CARD_BYTES;  // 8 KB: request text, UTF-8 JSON
  var REQ_BYTES = 8192;
  var RESP_OFF = REQ_OFF + REQ_BYTES;   // 128 KB: reply text (SeedKeeper exports are long)
  var RESP_BYTES = 131072;
  var TOTAL_BYTES = RESP_OFF + RESP_BYTES;

  // Longer than the service's own request timeout (10 s) plus a LAN round trip,
  // so a slow card is the service's "timeout" and not ours.
  var REQUEST_TIMEOUT_MS = 15000;

  var encoder = new TextEncoder();
  var decoder = new TextDecoder();

  function header(sab) {
    return new Int32Array(sab, 0, HEADER_BYTES / 4);
  }

  function createBuffer() {
    var sab = new SharedArrayBuffer(TOTAL_BYTES);
    var hdr = header(sab);
    Atomics.store(hdr, LEN, 0);
    Atomics.store(hdr, ERR, 0);
    return sab;
  }

  function writeText(sab, off, max, text) {
    var bytes = encoder.encode(text);
    if (bytes.length > max) throw new Error("remote: text too long (" + bytes.length + " > " + max + ")");
    new Uint8Array(sab, off, max).fill(0);
    new Uint8Array(sab, off).set(bytes);
    return bytes.length;
  }

  function readText(sab, off, len) {
    // TextDecoder refuses a view over shared memory, so the bytes are copied
    // into an ordinary array first; it is at most one reply at a time.
    var copy = new Uint8Array(len);
    copy.set(new Uint8Array(sab, off, len));
    return decoder.decode(copy);
  }

  // Which card the user picked from the lease: "satochip-1|satochip", or "".
  function cardText(sab) {
    var hdr = header(sab);
    var len = Atomics.load(hdr, CARD_LEN);
    return len ? readText(sab, CARD_OFF, len) : "";
  }

  // -------------------------------------------------------------- worker half

  function forWorker(sab) {
    var hdr = header(sab);

    // request(text) -> reply text. Blocks the worker for one round trip.
    function request(text) {
      var bytes = encoder.encode(text);
      if (bytes.length > REQ_BYTES) return JSON.stringify({ ok: false, error: "too_large" });
      new Uint8Array(sab, REQ_OFF, REQ_BYTES).fill(0);
      new Uint8Array(sab, REQ_OFF).set(bytes);
      Atomics.store(hdr, LEN, 0);
      Atomics.store(hdr, ERR, 0);
      self.postMessage({ type: "remote-request", length: bytes.length });
      var seq = Atomics.load(hdr, SEQ);
      var result = Atomics.wait(hdr, SEQ, seq, REQUEST_TIMEOUT_MS);
      if (result === "timed-out") return JSON.stringify({ ok: false, error: "timeout" });
      if (Atomics.load(hdr, ERR) !== 0) {
        return JSON.stringify({ ok: false, error: readText(sab, RESP_OFF, Atomics.load(hdr, LEN)) || "link_down" });
      }
      return readText(sab, RESP_OFF, Atomics.load(hdr, LEN));
    }

    return {
      // What Python's RemoteCard calls: one JSON string in, one out.
      request: request,
      // The card the page picked, as "id|type".
      card: function () { return cardText(sab); },
    };
  }

  // ---------------------------------------------------------------- page half

  function runPage(sab, hooks) {
    var hdr = header(sab);
    hooks = hooks || {};
    var ws = null;
    var state = "offline";   // offline | connecting | ready
    var lease = null;
    var cards = [];
    var expires = null;
    var pending = 0;         // requests in flight (0 or 1)
    var helloWaiters = [];
    var lastRefusal = null;  // why the last attempt was closed, in words
    var stats = { sent: 0, received: 0, refused: 0 };

    function notify() {
      if (hooks.onStatus) hooks.onStatus(api.status());
    }

    function fail(text) {
      // Tell the worker why, through the buffer: it is parked on SEQ.
      var len = writeText(sab, RESP_OFF, RESP_BYTES, String(text));
      Atomics.store(hdr, LEN, len);
      Atomics.store(hdr, ERR, 1);
      Atomics.add(hdr, SEQ, 1);
      Atomics.notify(hdr, SEQ);
    }

    function connect(url, token) {
      if (ws && (state === "ready" || state === "connecting")) return Promise.resolve(state === "ready");
      state = "connecting";
      lastRefusal = null;
      notify();
      return new Promise(function (resolve) {
        var settled = false;
        var done = function (ok) {
          if (settled) return;
          settled = true;
          resolve(ok);
        };
        var socket;
        try {
          // Same-origin wss:// or ws:// only; the service checks Origin anyway.
          socket = new WebSocket(url);
        } catch (error) {
          state = "offline";
          notify();
          return done(false);
        }
        ws = socket;
        var timer = setTimeout(function () {
          if (state === "connecting") { try { socket.close(); } catch (e) { /* already gone */ } }
        }, 10000);
        socket.onopen = function () {
          socket.send(JSON.stringify({ op: "hello", token: token, id: 1 }));
        };
        socket.onmessage = function (event) {
          var msg;
          try { msg = JSON.parse(event.data); } catch (e) { return; }
          stats.received++;
          if (state === "connecting") {
            clearTimeout(timer);
            if (!msg.ok) {
              stats.refused++;
              state = "offline";
              lease = null;
              try { socket.close(); } catch (e) { /* already gone */ }
              notify();
              return done(false);
            }
            state = "ready";
            lease = msg.lease;
            cards = msg.cards || [];
            expires = msg.expires || null;
            notify();
            helloWaiters.forEach(function (w) { w(true); });
            helloWaiters = [];
            return done(true);
          }
          if (pending) {
            pending = 0;
            var len = writeText(sab, RESP_OFF, RESP_BYTES, event.data);
            Atomics.store(hdr, LEN, len);
            Atomics.store(hdr, ERR, 0);
            Atomics.add(hdr, SEQ, 1);
            Atomics.notify(hdr, SEQ);
          }
        };
        socket.onclose = function (event) {
          if (pending) { pending = 0; fail("link_down"); }
          if (ws === socket) ws = null;
          // A refusal arrives as a close frame with a 44xx code, not as a
          // message: the service never talks to a client it has not accepted.
          if (state === "connecting") {
            stats.refused++;
            lastRefusal = event.code === 4403 ? "origin not allowed"
                        : event.code === 4401 ? "lease refused"
                        : event.code === 4429 ? "too many connections for this lease"
                        : "closed (" + event.code + (event.reason ? ": " + event.reason : "") + ")";
          }
          state = "offline";
          lease = null;
          notify();
          helloWaiters.forEach(function (w) { w(false); });
          helloWaiters = [];
          done(false);
        };
        socket.onerror = function () { /* onclose follows */ };
      });
    }

    function disconnect() {
      if (ws) { try { ws.close(); } catch (e) { /* already gone */ } }
      ws = null;
      state = "offline";
      lease = null;
      notify();
    }

    // The worker posted {type: "remote-request"}: send it, or refuse it at once
    // so the worker never waits a timeout it could have skipped.
    function onRequest(length) {
      if (!ws || state !== "ready" || pending) {
        fail(!ws || state !== "ready" ? "offline" : "busy");
        return;
      }
      pending = 1;
      stats.sent++;
      ws.send(readText(sab, REQ_OFF, length));
    }

    function setCard(id, type) {
      var len = writeText(sab, CARD_OFF, CARD_BYTES, id ? id + "|" + (type || "") : "");
      Atomics.store(hdr, CARD_LEN, len);
      Atomics.add(hdr, CARD_SEQ, 1);
      notify();
    }

    var api = {
      connect: connect,
      disconnect: disconnect,
      setCard: setCard,
      onRequest: onRequest,
      status: function () {
        return { state: state, lease: lease, cards: cards, expires: expires, card: cardText(sab), stats: stats,
                 refusal: lastRefusal };
      }
    };
    return api;
  }

  scope.RemoteChannel = {
    createBuffer: createBuffer,
    forWorker: forWorker,
    runPage: runPage,
    REMOTE_INDEX: 3
  };
})(typeof self !== "undefined" ? self : this);
