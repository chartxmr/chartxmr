# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 ChartXMR
"""Read Eigenwallet's makers the way its own app does.

Makers register at public rendezvous points. This asks those points who is registered, connects to
each maker and asks it for its current quote. Nothing is offered, reserved or traded, and no wallet
is involved: a quote request carries no data at all.

Every connection goes through Tor (a local SOCKS port), so neither a rendezvous point nor a maker
sees this machine's address. Without Tor nothing is read. Needs only the "cryptography" package.

It speaks the small part of libp2p that is needed: multistream-select, Noise XX, Yamux, the
rendezvous protocol's "discover", identify (for the maker's version) and Eigenwallet's quote.

  python3 eigenwallet_makers.py      look once and print what was found (sends nothing to the site)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import struct
import sys
import threading
import time
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

# Eigenwallet's own default rendezvous points (swap-env/src/defaults.rs), by their Tor addresses.
RENDEZVOUS_POINTS = (
    "/onion3/3xl2zfur4tpebogsrgn3l7l2illzkhwi3755jplmycmn4q77nxsrl6qd:8888/p2p/12D3KooWGRvf7qVQDrNR5nfYD6rKrbgeTi9x8RrbdxbmsPvxL4mw",
    "/onion3/m2iuwp3fvdlqtlqqaz3egrzjl5uehmdhjgmzhznvjoudljl2xzjaomyd:8890/p2p/12D3KooWMc39w7bZz4RLmJKuUiK9YkbKoEHACZWcL71XNns5dPuD",
    "/onion3/m6rboz5lv4wxldgybgox4pr4s6xci3h2exi5nogxaox762xji2gokuad:8891/p2p/12D3KooWGjcxdpsEWspGGwkQJ9BRJQjtBQFsLk36zJxrXSBPQWov",
    "/onion3/av2jauifny7dgpvzhsnhra3cwivf6ofaefxvwhhuh5y7hsolabehhaad:8888/p2p/12D3KooWA6cnqJpVnreBVnoro8midDL9Lpzmg8oJPoAGi7YYaamE",
    "/dns4/discovery.eigenwallet.org/tcp/443/wss/p2p/12D3KooWGRvf7qVQDrNR5nfYD6rKrbgeTi9x8RrbdxbmsPvxL4mw",
    "/dns4/rendezvous.atomicworld.fun/tcp/443/wss/p2p/12D3KooWMc39w7bZz4RLmJKuUiK9YkbKoEHACZWcL71XNns5dPuD",
    "/dns4/dht.stealthswap.ninja/tcp/443/wss/p2p/12D3KooWGjcxdpsEWspGGwkQJ9BRJQjtBQFsLk36zJxrXSBPQWov",
    "/dns4/discovery2.eigenwallet.org/tcp/443/wss/p2p/12D3KooWA6cnqJpVnreBVnoro8midDL9Lpzmg8oJPoAGi7YYaamE",
)
NAMESPACE = "xmr-btc-swap-mainnet"
RENDEZVOUS_PROTOCOL = "/rendezvous/1.0.0"
QUOTE_PROTOCOL = "/comit/xmr/btc/bid-quote/2.0.0"
IDENTIFY_PROTOCOL = "/ipfs/id/1.0.0"

CONNECT_TIMEOUT = 60.0  # Tor can need this long for an onion address
STEP_TIMEOUT = 30.0
TICK_SECONDS = 10.0
POINT_EVERY = 300.0  # how often the rendezvous points are asked who is registered
MAKER_EVERY = 90.0  # a maker with XMR to sell
EMPTY_EVERY = 600.0  # a maker with nothing to sell, or a version the app can't trade with
FAIL_FIRST, FAIL_MOST = 60.0, 1800.0  # a maker that doesn't answer: twice as long after each try
QUOTE_LIFETIME = 300.0  # a maker that stops answering is dropped after this
MAKER_LIFETIME = 3 * 3600.0  # how long to keep trying a maker no rendezvous point lists any more
MAX_MAKERS = 200
MAX_ADDRESSES = 6
MAX_ANSWER = 1 << 20
PARALLEL = 8


class PeerError(Exception):
    """A peer that can't be reached, or that answers with something unexpected."""


# ---- small encodings ----
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    n, out = int.from_bytes(raw, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        n, low = n >> 7, n & 0x7F
        out.append(low | (0x80 if n else 0))
        if not n:
            return bytes(out)


def read_varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if at >= len(data) or shift > 63:
            raise PeerError("bad number")
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7


def field(number: int, value: bytes | str | int) -> bytes:
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    raw = value.encode() if isinstance(value, str) else value
    return varint(number << 3 | 2) + varint(len(raw)) + raw


def fields(data: bytes) -> dict[int, list[Any]]:
    """A protobuf message as {field number: [values]}."""
    out: dict[int, list[Any]] = {}
    at = 0
    while at < len(data):
        tag, at = read_varint(data, at)
        kind = tag & 7
        value: Any
        if kind == 0:
            value, at = read_varint(data, at)
        elif kind in (1, 2, 5):
            size = 8 if kind == 1 else 4
            if kind == 2:
                size, at = read_varint(data, at)
            if at + size > len(data):
                raise PeerError("cut short")
            value, at = data[at : at + size], at + size
        else:
            raise PeerError("bad message")
        out.setdefault(tag >> 3, []).append(value)
    return out


def first(message: dict[int, list[Any]], number: int, kind: type, default: Any) -> Any:
    value = message.get(number, [default])[0]
    return value if isinstance(value, kind) else default


# ---- addresses ----
def address_text(raw: bytes) -> str | None:
    """A binary multiaddress as text, or None when it uses something that isn't needed here."""
    parts, at = [], 0
    try:
        while at < len(raw):
            code, at = read_varint(raw, at)
            if code == 4:
                parts.append("/ip4/" + ".".join(map(str, raw[at : at + 4])))
                at += 4
            elif code == 6:
                parts.append(f"/tcp/{struct.unpack('>H', raw[at:at + 2])[0]}")
                at += 2
            elif code == 445:
                host = base64.b32encode(raw[at : at + 35]).decode().lower()
                parts.append(f"/onion3/{host}:{struct.unpack('>H', raw[at + 35:at + 37])[0]}")
                at += 37
            elif code in (53, 54, 55, 421, 449):
                size, at = read_varint(raw, at)
                value = raw[at : at + size]
                at += size
                name = {53: "dns", 54: "dns4", 55: "dns6", 421: "p2p", 449: "sni"}[code]
                parts.append(f"/{name}/" + (b58encode(value) if code == 421 else value.decode("ascii")))
            elif code in (448, 477, 478):
                parts.append({448: "/tls", 477: "/ws", 478: "/wss"}[code])
            else:
                return None
    except (PeerError, struct.error, UnicodeDecodeError, IndexError):
        return None
    return "".join(parts)


_ADDRESS = re.compile(
    r"^(?:/onion3/(?P<onion>[a-z2-7]{56}):(?P<oport>\d{1,5})"
    r"|/(?:dns|dns4|ip4)/(?P<host>[A-Za-z0-9._-]{1,253})/tcp/(?P<port>\d{1,5})(?P<ws>/wss|/ws|/tls(?:/sni/[^/]+)?/ws)?)"
    r"(?:/p2p/(?P<peer>[1-9A-HJ-NP-Za-km-z]{40,60}))?$"
)


def parse_address(text: str) -> dict[str, Any] | None:
    m = _ADDRESS.match(text or "")
    if not m:
        return None
    port = int(m["oport"] or m["port"])
    if not 0 < port < 65536:
        return None
    ws = m["ws"] or ""
    return {
        "host": m["onion"] + ".onion" if m["onion"] else m["host"],
        "port": port,
        "ws": bool(ws),
        "tls": ws.startswith(("/wss", "/tls")),
        "peer": m["peer"],
    }


# ---- connection: Tor, then WebSocket when the address asks for it ----
def tor_port() -> tuple[str, int]:
    host, _, port = os.environ.get("TOR_SOCKS", "127.0.0.1:9050").rpartition(":")
    return host or "127.0.0.1", int(port)


async def through_tor(host: str, port: int, tls: bool):
    reader, writer = await asyncio.open_connection(*tor_port())
    try:
        # A name and password of its own gives each address its own Tor circuit.
        circuit = hashlib.sha256(host.encode()).hexdigest()[:16].encode()
        writer.write(b"\x05\x01\x02")
        if await reader.readexactly(2) != b"\x05\x02":
            raise PeerError("the Tor port did not answer as expected")
        writer.write(b"\x01" + bytes([len(circuit)]) + circuit + b"\x01x")
        if (await reader.readexactly(2))[1]:
            raise PeerError("the Tor port refused")
        name = host.encode("ascii")
        writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack(">H", port))
        head = await reader.readexactly(4)
        if head[1]:
            raise PeerError(f"not reachable over Tor (code {head[1]})")
        size = {1: 4, 4: 16}.get(head[3]) or (await reader.readexactly(1))[0]
        await reader.readexactly(size + 2)
        if tls:
            await writer.start_tls(ssl.create_default_context(), server_hostname=host)
        return reader, writer
    except BaseException:
        writer.close()
        raise


class Raw:
    """A plain connection."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def receive(self) -> bytes:
        data = await self.reader.read(65536)
        if not data:
            raise PeerError("closed")
        return data

    async def send(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    def close(self) -> None:
        self.writer.close()


class WebSocket(Raw):
    async def open(self, host: str, port: int) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        await super().send(
            f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
        )
        head = await self.reader.readuntil(b"\r\n\r\n")
        want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        if b" 101 " not in head.split(b"\r\n", 1)[0] or want not in head:
            raise PeerError("no WebSocket there")

    async def frame(self, kind: int, data: bytes) -> None:
        n = len(data)
        size = bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n) if n < 65536 else b"\xff" + struct.pack(">Q", n)
        mask = os.urandom(4)
        body = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        await super().send(bytes([0x80 | kind]) + size + mask + body)

    async def send(self, data: bytes) -> None:
        await self.frame(2, data)

    async def receive(self) -> bytes:
        while True:
            a, b = await self.reader.readexactly(2)
            n = b & 0x7F
            if n > 125:
                n = int.from_bytes(await self.reader.readexactly(2 if n == 126 else 8), "big")
            if n > MAX_ANSWER or b & 0x80:
                raise PeerError("bad WebSocket frame")
            data = await self.reader.readexactly(n)
            kind = a & 0x0F
            if kind == 8:
                raise PeerError("closed")
            if kind == 9:
                await self.frame(10, data)
            elif kind in (0, 1, 2) and data:
                return data


class Buffered:
    """Exact reads on top of anything with receive()."""

    def __init__(self, inner):
        self.inner, self.held = inner, b""

    async def exactly(self, n: int) -> bytes:
        while len(self.held) < n:
            self.held += await self.inner.receive()
        out, self.held = self.held[:n], self.held[n:]
        return out

    async def send(self, data: bytes) -> None:
        await self.inner.send(data)

    async def number(self) -> int:
        raw = b""
        while True:
            raw += await self.exactly(1)
            if not raw[-1] & 0x80:
                return read_varint(raw, 0)[0]
            if len(raw) > 9:
                raise PeerError("bad number")

    async def message(self) -> bytes:
        n = await self.number()
        if n > MAX_ANSWER:
            raise PeerError("answer too long")
        return await self.exactly(n)

    async def choose(self, protocol: str) -> None:
        """multistream-select: agree on one protocol."""
        line = lambda s: varint(len(s) + 1) + s.encode() + b"\n"
        await self.send(line("/multistream/1.0.0") + line(protocol))
        for want in ("/multistream/1.0.0", protocol):
            got = (await self.message()).decode("utf-8", "replace").strip()
            if got != want:
                raise PeerError(f"does not offer {protocol}")


# ---- Noise XX (25519, ChaChaPoly, SHA256), as libp2p uses it ----
class Cipher:
    def __init__(self, key: bytes):
        self.box, self.n = ChaCha20Poly1305(key), 0

    def _nonce(self) -> bytes:
        self.n += 1
        return b"\0\0\0\0" + struct.pack("<Q", self.n - 1)

    def seal(self, data: bytes, extra: bytes = b"") -> bytes:
        return self.box.encrypt(self._nonce(), data, extra)

    def open(self, data: bytes, extra: bytes = b"") -> bytes:
        return self.box.decrypt(self._nonce(), data, extra)


def public_bytes(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


class Noise:
    def __init__(self, stream: Buffered):
        self.stream = stream

    async def _read(self) -> bytes:
        return await self.stream.exactly(struct.unpack(">H", await self.stream.exactly(2))[0])

    async def handshake(self, expected_peer: str | None) -> str:
        name = b"Noise_XX_25519_ChaChaPoly_SHA256"
        h = ck = name
        h = hashlib.sha256(h).digest()
        cipher: Cipher | None = None

        def mix_key(secret: bytes) -> None:
            nonlocal ck, cipher
            temp = hmac.digest(ck, secret, "sha256")
            ck = hmac.digest(temp, b"\x01", "sha256")
            cipher = Cipher(hmac.digest(temp, ck + b"\x02", "sha256"))

        def mix_hash(data: bytes) -> None:
            nonlocal h
            h = hashlib.sha256(h + data).digest()

        def seal(data: bytes) -> bytes:
            out = cipher.seal(data, h)
            mix_hash(out)
            return out

        def unseal(data: bytes) -> bytes:
            out = cipher.open(data, h)
            mix_hash(data)
            return out

        identity, static, mine = Ed25519PrivateKey.generate(), X25519PrivateKey.generate(), X25519PrivateKey.generate()
        dh = lambda a, b: a.exchange(X25519PublicKey.from_public_bytes(b))
        # -> e
        e = public_bytes(mine)
        mix_hash(e)
        mix_hash(b"")
        await self.stream.send(struct.pack(">H", len(e)) + e)
        # <- e, ee, s, es
        got = await self._read()
        if len(got) < 96:
            raise PeerError("handshake cut short")
        re_ = got[:32]
        mix_hash(re_)
        mix_key(dh(mine, re_))
        rs = unseal(got[32:80])
        mix_key(dh(mine, rs))
        payload = fields(unseal(got[80:]))
        peer = self.check(first(payload, 1, bytes, b""), first(payload, 2, bytes, b""), rs)
        if expected_peer and peer != expected_peer:
            raise PeerError("a different peer answered")
        # -> s, se
        s = seal(public_bytes(static))
        mix_key(dh(static, re_))
        proof = field(1, field(1, 1) + field(2, public_bytes(identity))) + field(
            2, identity.sign(b"noise-libp2p-static-key:" + public_bytes(static))
        )
        out = s + seal(proof)
        await self.stream.send(struct.pack(">H", len(out)) + out)
        temp = hmac.digest(ck, b"", "sha256")
        k1 = hmac.digest(temp, b"\x01", "sha256")
        self.outgoing, self.incoming = Cipher(k1), Cipher(hmac.digest(temp, k1 + b"\x02", "sha256"))
        return peer

    @staticmethod
    def check(identity: bytes, signature: bytes, static: bytes) -> str:
        """The peer id behind this connection. The signature ties it to the key just used."""
        key = fields(identity)
        if first(key, 1, int, -1) != 1:
            raise PeerError("unknown key type")
        Ed25519PublicKey.from_public_bytes(first(key, 2, bytes, b"")).verify(signature, b"noise-libp2p-static-key:" + static)
        return b58encode(b"\x00" + bytes([len(identity)]) + identity)

    async def send(self, data: bytes) -> None:
        for i in range(0, len(data), 65000):
            sealed = self.outgoing.seal(data[i : i + 65000])
            await self.stream.send(struct.pack(">H", len(sealed)) + sealed)

    async def receive(self) -> bytes:
        return self.incoming.open(await self._read())


# ---- Yamux: several streams over one connection ----
class Stream:
    def __init__(self, mux: "Yamux", number: int):
        self.mux, self.number, self.queue, self.opened = mux, number, asyncio.Queue(), False
        self.taken = 0

    async def send(self, data: bytes, last: bool = False) -> None:
        flags = (0 if self.opened else 1) | (4 if last else 0)
        self.opened = True
        await self.mux.write(0, flags, self.number, data)

    async def receive(self) -> bytes:
        data = await self.queue.get()
        if data is None:
            self.queue.put_nowait(None)
            raise PeerError("closed")
        return data


class Yamux:
    def __init__(self, noise: Noise, held: bytes = b""):
        self.stream = Buffered(noise)
        self.stream.held = held
        self.streams: dict[int, Stream] = {}
        self.next = 1
        self.lock = asyncio.Lock()
        self.task = asyncio.create_task(self.run())

    async def write(self, kind: int, flags: int, number: int, data: bytes = b"", length: int | None = None) -> None:
        async with self.lock:
            await self.stream.send(struct.pack(">BBHII", 0, kind, flags, number, len(data) if length is None else length) + data)

    async def run(self) -> None:
        try:
            while True:
                version, kind, flags, number, length = struct.unpack(">BBHII", await self.stream.exactly(12))
                if version or kind > 3:
                    raise PeerError("bad stream header")
                if kind == 3:
                    raise PeerError("closed")
                if kind == 2:
                    if flags & 1:
                        await self.write(2, 2, 0, length=length)
                    continue
                if kind == 0 and length > MAX_ANSWER:
                    raise PeerError("answer too long")
                data = await self.stream.exactly(length) if kind == 0 else b""
                mine = self.streams.get(number)
                if mine is None:
                    if flags & 1:  # the peer opens streams of its own; none are served here
                        await self.write(1, 8, number, length=0)
                    continue
                if data:
                    mine.taken += len(data)
                    if mine.taken > MAX_ANSWER:
                        raise PeerError("answer too long")
                    mine.queue.put_nowait(data)
                    await self.write(1, 0, number, length=len(data))
                if flags & 12:
                    mine.queue.put_nowait(None)
        except Exception:
            pass
        finally:
            for s in self.streams.values():
                s.queue.put_nowait(None)

    async def open(self, protocol: str) -> Buffered:
        if self.task.done():
            raise PeerError("closed")
        s = Stream(self, self.next)
        self.streams[self.next] = s
        self.next += 2
        out = Buffered(s)
        await out.choose(protocol)
        return out


class Peer:
    """One connection to one peer, closed on exit."""

    def __init__(self, address: str, expected: str | None):
        self.address, self.expected = address, expected

    async def __aenter__(self) -> "Peer":
        to = parse_address(self.address)
        if not to:
            raise PeerError("address not supported")
        self.wire = None
        self.mux = None
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                reader, writer = await through_tor(to["host"], to["port"], to["tls"])
                self.wire = WebSocket(reader, writer) if to["ws"] else Raw(reader, writer)
                if to["ws"]:
                    await self.wire.open(to["host"], to["port"])
                plain = Buffered(self.wire)
                await plain.choose("/noise")
                noise = Noise(plain)
                self.id = await noise.handshake(self.expected or to["peer"])
                inner = Buffered(noise)
                await inner.choose("/yamux/1.0.0")
                self.mux = Yamux(noise, inner.held)
            return self
        except BaseException:
            await self.__aexit__()
            raise

    async def __aexit__(self, *_: Any) -> None:
        if self.mux:
            self.mux.task.cancel()
        if self.wire:
            self.wire.close()

    async def discover(self) -> list[tuple[str, list[str]]]:
        """(peer id, addresses) of every maker registered at this rendezvous point."""
        async with asyncio.timeout(STEP_TIMEOUT):
            s = await self.mux.open(RENDEZVOUS_PROTOCOL)
            ask = field(1, 3) + field(5, field(1, NAMESPACE))
            await s.send(varint(len(ask)) + ask)
            answer = fields(first(fields(await s.message()), 6, bytes, b""))
        if first(answer, 3, int, 0):
            raise PeerError("the rendezvous point refused")
        found = []
        for registration in answer.get(1, [])[:MAX_MAKERS]:
            try:
                record = fields(first(fields(first(fields(registration), 2, bytes, b"")), 3, bytes, b""))
                peer = b58encode(first(record, 1, bytes, b""))
                texts = [address_text(first(fields(a), 1, bytes, b"")) for a in record.get(3, [])]
                usable = [t for t in texts if t and parse_address(t)]
                if peer and usable:
                    found.append((peer, usable))
            except (PeerError, TypeError):
                continue
        return found

    async def quote(self) -> dict[str, Any]:
        async with asyncio.timeout(STEP_TIMEOUT):
            s = await self.mux.open(QUOTE_PROTOCOL)
            await s.inner.send(b"null", last=True)
            raw = s.held
            while True:
                try:
                    raw += await s.inner.receive()
                except PeerError:
                    break
        try:
            answer = json.loads(raw)
            out = {k: answer[k] for k in ("price", "min_quantity", "max_quantity")}
        except (ValueError, KeyError, TypeError):
            raise PeerError("no quote") from None
        if not all(type(v) is int and 0 <= v < 1 << 53 for v in out.values()):
            raise PeerError("no quote")
        return out

    async def version(self) -> str | None:
        async with asyncio.timeout(STEP_TIMEOUT):
            s = await self.mux.open(IDENTIFY_PROTOCOL)
            agent = first(fields(await s.message()), 6, bytes, b"").decode("utf-8", "replace")
        m = re.search(r"\d+\.\d+\.\d+[0-9A-Za-z.+-]*", agent)
        return m[0] if m else None


# ---- the maker list ----
def usable(maker: dict[str, Any]) -> bool:
    major = str(maker.get("version") or "").split(".", 1)[0]
    return maker["price"] > 0 and maker["maxSwapAmount"] > 0 and not (major.isdigit() and int(major) < 5)


class Makers:
    """Keeps a current list of makers and their quotes."""

    def __init__(self, points=RENDEZVOUS_POINTS, log=lambda text: None):
        self.points, self.log = points, log
        self.known: dict[str, dict[str, Any]] = {}  # peer id -> {"addresses", "seen"}
        self.quotes: dict[str, dict[str, Any]] = {}  # peer id -> {"at", "maker"}
        self.points_answered = 0
        self.gate: asyncio.Semaphore | None = None

    def add(self, peer: str, addresses: list[str]) -> None:
        if peer not in self.known and len(self.known) >= MAX_MAKERS:
            return
        # Tor addresses first: they need no exit.
        order = sorted(dict.fromkeys(addresses), key=lambda a: not a.startswith("/onion3/"))
        before = self.known.get(peer) or {"due": 0.0, "fails": 0}
        good = [a for a in before.get("addresses", [])[:1] if a in order]  # the address that worked stays first
        order = (good + [a for a in order if a not in good])[:MAX_ADDRESSES]
        self.known[peer] = {**before, "addresses": order, "seen": time.monotonic()}

    async def ask_point(self, peer: str, addresses: list[str]) -> bool:
        for address in addresses:
            try:
                async with self.gate, Peer(address, peer) as p:
                    for maker, at in await p.discover():
                        self.add(maker, at)
                return True
            except Exception:
                continue
        return False

    async def ask_maker(self, peer: str) -> None:
        maker = self.known[peer]
        maker["due"] = float("inf")  # being asked
        good = await self.quote_from(peer)
        maker = self.known.get(peer, maker)
        if good:
            maker["fails"], wait = 0, MAKER_EVERY if usable(self.quotes[peer]["maker"]) else EMPTY_EVERY
        else:
            maker["fails"] += 1
            # One that answered lately is tried again soon, before its quote runs out.
            wait = FAIL_FIRST if peer in self.quotes else min(FAIL_MOST, FAIL_FIRST * 2 ** (maker["fails"] - 1))
        maker["due"] = time.monotonic() + wait

    async def quote_from(self, peer: str) -> bool:
        for address in list(self.known[peer]["addresses"]):
            try:
                async with self.gate, Peer(address, peer) as p:
                    quote = await p.quote()
                    try:
                        version = await p.version()
                    except Exception:
                        version = None
                before = (self.quotes.get(peer) or {}).get("maker", {}).get("version")
                # The names the public list uses, so both are read by the same rule.
                self.quotes[peer] = {"at": time.monotonic(), "maker": {
                    "peerId": peer, "price": quote["price"], "minSwapAmount": quote["min_quantity"],
                    "maxSwapAmount": quote["max_quantity"], "version": version or before, "testnet": False}}
                # The address that worked is tried first next time.
                at = self.known[peer]["addresses"]
                at.sort(key=lambda a: a != address)
                return True
            except Exception:
                continue
        return False

    async def ask_points(self) -> None:
        self.gate = self.gate or asyncio.Semaphore(PARALLEL)
        by_peer: dict[str, list[str]] = {}
        for address in self.points:
            by_peer.setdefault((parse_address(address) or {}).get("peer") or address, []).append(address)
        self.points_answered = sum(await asyncio.gather(*(self.ask_point(p, a) for p, a in by_peer.items())))

    def due(self) -> list[str]:
        now = time.monotonic()
        return [m for m, k in list(self.known.items()) if k["due"] <= now]

    def tidy(self) -> None:
        now = time.monotonic()
        self.quotes = {m: q for m, q in list(self.quotes.items()) if now - q["at"] <= QUOTE_LIFETIME}
        self.known = {m: k for m, k in list(self.known.items()) if now - k["seen"] <= MAKER_LIFETIME}

    async def round(self) -> None:
        """Everything once."""
        await self.ask_points()
        await asyncio.gather(*(self.ask_maker(m) for m in list(self.known)))
        self.tidy()

    def current(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [dict(q["maker"]) for q in list(self.quotes.values()) if now - q["at"] <= QUOTE_LIFETIME]


class Reader(threading.Thread):
    """Looks all the time in the background. makers() is the latest list, empty when nothing answers."""

    def __init__(self, log):
        super().__init__(name="eigenwallet-makers", daemon=True)
        self.log = log
        self.list = Makers(log=log)

    def makers(self) -> list[dict[str, Any]]:
        return self.list.current()

    def also(self, listed: list[dict[str, Any]]) -> None:
        """Makers from the public list are asked too, at the addresses it gives."""
        for m in listed:
            peer, address = m.get("peerId"), m.get("multiAddr")
            if isinstance(peer, str) and isinstance(address, str) and parse_address(address) and peer not in self.list.known:
                self.list.add(peer, [address])

    def run(self) -> None:
        asyncio.run(self.loop())

    async def loop(self) -> None:
        said, points_due = time.monotonic() - 720, 0.0
        running: set[asyncio.Task] = set()

        def start(work) -> None:
            task = asyncio.create_task(work)
            running.add(task)
            task.add_done_callback(running.discard)

        self.list.gate = asyncio.Semaphore(PARALLEL)
        while True:
            try:
                if time.monotonic() >= points_due:
                    points_due = time.monotonic() + POINT_EVERY
                    start(self.list.ask_points())
                for maker in self.list.due():
                    self.list.known[maker]["due"] = float("inf")
                    start(self.list.ask_maker(maker))
                self.list.tidy()
            except Exception as exc:
                self.log(f"Eigenwallet makers: {type(exc).__name__}: {exc}")
            if time.monotonic() - said > 900:
                said = time.monotonic()
                self.log(
                    f"Eigenwallet: {self.list.points_answered} rendezvous points answered, "
                    f"{len(self.list.known)} makers known, {len(self.list.current())} gave a quote, "
                    f"{sum(usable(m) for m in self.list.current())} have XMR to sell"
                )
            await asyncio.sleep(TICK_SECONDS)


async def look_once() -> int:
    makers = Makers()
    try:
        _, writer = await asyncio.open_connection(*tor_port())
        writer.close()
    except OSError:
        print("Tor is not running here, so nothing was read.")
        return 1
    print("Looking (this can take two minutes)...")
    await makers.round()
    print(f"{makers.points_answered} of 4 rendezvous points answered, {len(makers.known)} makers registered, {len(makers.quotes)} gave a quote")
    for m in sorted(makers.current(), key=lambda m: m["price"]):
        size = m["maxSwapAmount"] / m["price"] if m["price"] else 0
        print(f"  {m['price'] / 1e8:.8f} BTC per XMR, up to {size:.1f} XMR, version {m['version'] or 'unknown'}")
    return 0 if makers.quotes else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(look_once()))
