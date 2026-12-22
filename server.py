#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
اتاق صدا — Voice Room signaling server
======================================

A zero-dependency (Python standard library only) server for small group voice
calls. It does two jobs on a single port:

  1. Serves the static web client from ``public/``.
  2. Speaks WebSocket (RFC 6455) on ``/ws`` for room signaling: who is in the
     room, SDP offers/answers and ICE candidates are relayed between peers,
     while the actual audio flows peer-to-peer over WebRTC (encrypted with
     DTLS-SRTP). No media ever passes through this process.

Run:
    python server.py                 # http://127.0.0.1:8787
    python server.py --port 9000 --host 0.0.0.0

See README.md for HTTPS, TURN and deployment notes.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import hashlib
import json
import os
import posixpath
import re
import secrets
import ssl
import struct
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_PATH = "/ws"
MAX_MESSAGE_BYTES = 64 * 1024          # biggest accepted WebSocket message
MAX_SIGNAL_BYTES = 32 * 1024           # biggest relayed SDP/ICE payload
JOIN_TIMEOUT = 20.0                    # seconds to send the first "join"
HEARTBEAT_INTERVAL = 20.0              # server ping period
PEER_TIMEOUT = 70.0                    # drop peers silent for this long
ROOM_TTL = 60.0                        # keep empty rooms (and chat) this long
CHAT_HISTORY = 50
CHAT_MAX_LEN = 500
CHAT_BURST = 6                         # chat messages ...
CHAT_WINDOW = 4.0                      # ... per this many seconds
RATE_BURST = 120.0                     # WebSocket messages ...
RATE_PER_SEC = 40.0                    # ... refilled at this rate
MAX_ROOM_ID = 32
MAX_NAME_LEN = 24
MAX_PASSWORD_LEN = 64
PBKDF2_ROUNDS = 60_000

ROOM_RE = re.compile(r"^[\w\-\u200c]{2,32}$", re.UNICODE)
# Keep ZWNJ (U+200C) — it is essential for Persian spelling (e.g. «بچه‌ها»).
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u200b\u200d\u200e\u200f\u202a-\u202e\u2066-\u2069]+")

DEFAULT_STUN = ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"]

HTTP_REASONS = {
    200: "OK",
    204: "No Content",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    426: "Upgrade Required",
    500: "Internal Server Error",
}

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".txt": "text/plain; charset=utf-8",
    ".webmanifest": "application/manifest+json",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; media-src 'self' blob:; connect-src 'self' ws: wss:; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class Settings:
    def __init__(self, args: argparse.Namespace):
        self.host: str = args.host
        self.port: int = args.port
        self.cert: str | None = args.cert
        self.key: str | None = args.key
        self.max_room_size: int = max(2, min(16, args.max_room_size))
        self.max_rooms: int = max(1, args.max_rooms)
        self.quiet: bool = args.quiet
        self.ice_servers: list[dict] = build_ice_servers(args)


def build_ice_servers(args: argparse.Namespace) -> list[dict]:
    servers: list[dict] = []
    stuns = args.stun if args.stun else DEFAULT_STUN
    stuns = [s.strip() for s in stuns if s and s.strip() and s.strip().lower() != "none"]
    if stuns:
        servers.append({"urls": stuns})
    for raw in args.turn or []:
        parts = [p.strip() for p in str(raw).split(",")]
        url = parts[0]
        if not url:
            continue
        entry: dict = {"urls": [url]}
        if len(parts) >= 2 and parts[1]:
            entry["username"] = parts[1]
            if len(parts) >= 3 and parts[2]:
                entry["credential"] = parts[2]
        servers.append(entry)
    return servers


# ---------------------------------------------------------------------------
# WebSocket (RFC 6455) — server side, asyncio streams
# ---------------------------------------------------------------------------


class ProtocolError(Exception):
    def __init__(self, message: str, code: int = 1002):
        super().__init__(message)
        self.code = code


def encode_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header += struct.pack("!H", n)
    else:
        header.append(127)
        header += struct.pack("!Q", n)
    return bytes(header) + payload


class WebSocket:
    """Minimal server-side WebSocket connection."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peername):
        self.reader = reader
        self.writer = writer
        self.peername = peername
        self.closed = False
        self.close_sent = False
        self.last_recv = time.monotonic()
        self._wlock = asyncio.Lock()
        self.tokens = RATE_BURST
        self._refill_at = time.monotonic()

    # -- rate limiting ------------------------------------------------------
    def allow_message(self) -> bool:
        now = time.monotonic()
        self.tokens = min(RATE_BURST, self.tokens + (now - self._refill_at) * RATE_PER_SEC)
        self._refill_at = now
        if self.tokens < 1.0:
            return False
        self.tokens -= 1.0
        return True

    # -- sending ------------------------------------------------------------
    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self.closed:
            raise ConnectionError("socket closed")
        data = encode_frame(opcode, payload)
        async with self._wlock:
            if self.closed:
                raise ConnectionError("socket closed")
            self.writer.write(data)
            await self.writer.drain()

    async def send_json(self, obj: dict) -> None:
        await self._send_frame(0x1, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    async def ping(self) -> None:
        await self._send_frame(0x9, b"hb")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        if not self.close_sent:
            self.close_sent = True
            try:
                payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
                self.writer.write(encode_frame(0x8, payload))
                await asyncio.wait_for(self.writer.drain(), timeout=1.0)
            except Exception:
                pass
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), timeout=1.0)
        except Exception:
            pass

    # -- receiving ----------------------------------------------------------
    async def _read_frame(self) -> tuple[bool, int, bytes]:
        try:
            head = await self.reader.readexactly(2)
        except asyncio.IncompleteReadError as exc:
            raise ConnectionError("eof") from exc
        b1, b2 = head[0], head[1]
        fin = bool(b1 & 0x80)
        if b1 & 0x70:
            raise ProtocolError("reserved bits set", 1002)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        try:
            if length == 126:
                length = struct.unpack("!H", await self.reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
            if opcode >= 0x8:
                if not fin or length > 125:
                    raise ProtocolError("bad control frame", 1002)
            elif length > MAX_MESSAGE_BYTES:
                raise ProtocolError("message too big", 1009)
            if not masked:
                raise ProtocolError("client frames must be masked", 1002)
            mask = await self.reader.readexactly(4)
            payload = await self.reader.readexactly(length)
        except asyncio.IncompleteReadError as exc:
            raise ConnectionError("eof") from exc
        if length:
            key = (mask * ((length + 3) // 4))[:length]
            payload = (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(length, "big")
        return fin, opcode, payload

    async def recv(self) -> str | None:
        """Return the next text message, or None when the peer closed."""
        fragments: bytearray | None = None
        while True:
            try:
                fin, opcode, payload = await self._read_frame()
            except (ConnectionError, ConnectionResetError, BrokenPipeError, OSError):
                return None
            self.last_recv = time.monotonic()

            if opcode == 0x8:  # close
                if not self.close_sent:
                    self.close_sent = True
                    try:
                        self.writer.write(encode_frame(0x8, payload[:2]))
                        await asyncio.wait_for(self.writer.drain(), timeout=1.0)
                    except Exception:
                        pass
                self.closed = True
                return None
            if opcode == 0x9:  # ping -> pong
                await self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x1:  # text
                if fragments is not None:
                    raise ProtocolError("unexpected data frame", 1002)
                fragments = bytearray(payload)
            elif opcode == 0x0:  # continuation
                if fragments is None:
                    raise ProtocolError("unexpected continuation", 1002)
                fragments.extend(payload)
                if len(fragments) > MAX_MESSAGE_BYTES:
                    raise ProtocolError("message too big", 1009)
            elif opcode == 0x2:  # binary is not part of the protocol
                raise ProtocolError("binary frames are not supported", 1003)
            else:
                raise ProtocolError("unknown opcode", 1002)

            if fin and fragments is not None:
                try:
                    return fragments.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ProtocolError("invalid utf-8", 1007) from exc


# ---------------------------------------------------------------------------
# Room model
# ---------------------------------------------------------------------------


class Peer:
    __slots__ = (
        "id", "name", "room", "ws", "muted", "deafened", "server_muted",
        "joined_at", "chat_times", "resume",
    )

    def __init__(self, peer_id: str, name: str, ws: WebSocket):
        self.id = peer_id
        self.name = name
        self.room: Room | None = None
        self.ws = ws
        self.muted = False
        self.deafened = False
        self.server_muted = False
        self.joined_at = time.monotonic()
        self.chat_times: deque[float] = deque()
        self.resume = secrets.token_hex(12)


class Room:
    def __init__(self, room_id: str, password_hash: bytes | None = None, salt: bytes | None = None):
        self.id = room_id
        self.password_hash = password_hash
        self.salt = salt
        self.peers: dict[str, Peer] = {}
        self.host_id: str | None = None
        self.chat: deque[dict] = deque(maxlen=CHAT_HISTORY)
        self.created_at = time.time()
        self.empty_since: float | None = time.monotonic()


def hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)


def clean_text(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    value = CONTROL_RE.sub(" ", value)
    value = " ".join(value.split())
    return value[:limit].strip()


# ---------------------------------------------------------------------------
# Hub — rooms + signaling logic
# ---------------------------------------------------------------------------


class Hub:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.rooms: dict[str, Room] = {}
        self._bg_tasks: list[asyncio.Task] = []
        self._stopping = False

    # -- logging ------------------------------------------------------------
    def log(self, message: str) -> None:
        if not self.settings.quiet:
            stamp = time.strftime("%H:%M:%S")
            print(f"[{stamp}] {message}", flush=True)

    # -- lifecycle ----------------------------------------------------------
    def start_background(self) -> None:
        if not self._bg_tasks:
            self._bg_tasks.append(asyncio.create_task(self._maintenance_loop(), name="voice-room-maintenance"))

    async def stop(self) -> None:
        self._stopping = True
        for task in self._bg_tasks:
            task.cancel()
        for task in self._bg_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._bg_tasks.clear()
        for room in list(self.rooms.values()):
            for peer in list(room.peers.values()):
                await peer.ws.close(1001, "server shutdown")
        self.rooms.clear()

    async def _maintenance_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(HEARTBEAT_INTERVAL / 2)
            try:
                await self._heartbeat_and_cleanup()
            except Exception as exc:  # keep the loop alive no matter what
                self.log(f"maintenance error: {exc!r}")

    async def _heartbeat_and_cleanup(self) -> None:
        now = time.monotonic()
        for room in list(self.rooms.values()):
            for peer in list(room.peers.values()):
                idle = now - peer.ws.last_recv
                if idle > PEER_TIMEOUT:
                    self.log(f"timeout: {peer.name} in '{room.id}'")
                    await peer.ws.close(1001, "timeout")
                    await self._remove_peer(peer, "timeout")
                elif idle > HEARTBEAT_INTERVAL / 2:
                    try:
                        await peer.ws.ping()
                    except Exception:
                        await self._remove_peer(peer, "timeout")
            if not room.peers and room.empty_since is not None and now - room.empty_since > ROOM_TTL:
                self.rooms.pop(room.id, None)
                self.log(f"room closed: '{room.id}'")

    # -- helpers ------------------------------------------------------------
    def _public_peer(self, room: Room, peer: Peer) -> dict:
        return {
            "id": peer.id,
            "name": peer.name,
            "muted": peer.muted,
            "deafened": peer.deafened,
            "serverMuted": peer.server_muted,
            "host": room.host_id == peer.id,
        }

    async def _send(self, ws: WebSocket, obj: dict) -> bool:
        try:
            await ws.send_json(obj)
            return True
        except Exception:
            return False

    async def _broadcast(self, room: Room, obj: dict, exclude: str | None = None) -> None:
        targets = [p.ws for p in room.peers.values() if p.id != exclude]
        if targets:
            await asyncio.gather(*(self._send(ws, obj) for ws in targets), return_exceptions=True)

    async def _error(self, ws: WebSocket, code: str, message: str, **extra) -> None:
        payload = {"type": "error", "code": code, "message": message}
        payload.update(extra)
        await self._send(ws, payload)

    def _unique_name(self, room: Room, base: str) -> str:
        taken = {p.name.casefold() for p in room.peers.values()}
        if base.casefold() not in taken:
            return base
        for n in range(2, 100):
            suffix = f" ({n})"
            candidate = base[: MAX_NAME_LEN - len(suffix)] + suffix
            if candidate.casefold() not in taken:
                return candidate
        return base[: MAX_NAME_LEN - 8] + " " + secrets.token_hex(2)

    # -- HTTP + WS entry point ---------------------------------------------
    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peername = writer.get_extra_info("peername")
        try:
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
            except Exception:
                return
            try:
                head = raw.decode("latin-1")
            except UnicodeDecodeError:
                await send_http(writer, 400, b"Bad Request")
                return
            lines = head.split("\r\n")
            try:
                method, target, _version = lines[0].split(" ", 2)
            except ValueError:
                await send_http(writer, 400, b"Bad Request")
                return
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            parsed = urlparse(target)
            path = parsed.path
            query = parse_qs(parsed.query)

            if headers.get("upgrade", "").lower() == "websocket":
                await self._handle_upgrade(reader, writer, path, headers, peername)
                return

            method = method.upper()
            if method not in ("GET", "HEAD"):
                await send_http(writer, 405, b"Method Not Allowed", extra_headers={"Allow": "GET, HEAD"})
                return
            await self._serve_http(writer, method, path, query, headers)
        except (ConnectionError, ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError, OSError):
            pass
        except Exception as exc:  # never let one bad request kill the server
            self.log(f"request error: {exc!r}")
            try:
                await send_http(writer, 500, b"Internal Server Error")
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:
                pass

    async def _handle_upgrade(self, reader, writer, path: str, headers: dict, peername) -> None:
        if path != WS_PATH:
            await send_http(writer, 404, b"Not Found")
            return
        key = headers.get("sec-websocket-key", "")
        if not key:
            await send_http(writer, 400, b"Bad Request")
            return
        if headers.get("sec-websocket-version") != "13":
            await send_http(writer, 426, b"Upgrade Required", extra_headers={"Sec-WebSocket-Version": "13"})
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        )
        writer.write(response.encode("ascii"))
        await writer.drain()
        ws = WebSocket(reader, writer, peername)
        await self._ws_session(ws)

    # -- HTTP ---------------------------------------------------------------
    async def _serve_http(self, writer, method: str, path: str, query: dict, headers: dict[str, str]) -> None:
        accept_encoding = headers.get("accept-encoding", "")
        if_none_match = headers.get("if-none-match", "")
        if path == "/healthz":
            await send_http(writer, 200, b"ok\n", content_type="text/plain; charset=utf-8", head=method == "HEAD")
            return
        if path == "/config":
            config = {
                "version": VERSION,
                "iceServers": self.settings.ice_servers,
                "maxRoomSize": self.settings.max_room_size,
            }
            body = json.dumps(config, ensure_ascii=False).encode("utf-8")
            await send_http(
                writer, 200, body, content_type="application/json; charset=utf-8", head=method == "HEAD",
                compressible=True, accept_encoding=accept_encoding, if_none_match=if_none_match,
            )
            return

        rel = unquote(path)
        if "\x00" in rel or "\\" in rel:
            await send_http(writer, 400, b"Bad Request")
            return
        rel = posixpath.normpath(rel).lstrip("/")
        if rel in ("", "."):
            rel = "index.html"
        public_root = PUBLIC_DIR.resolve()
        try:
            candidate = (public_root / rel).resolve()
        except OSError:
            await send_http(writer, 404, b"Not Found")
            return
        if not candidate.is_relative_to(public_root):
            await send_http(writer, 404, b"Not Found")
            return
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            await send_http(writer, 404, b"Not Found", content_type="text/plain; charset=utf-8")
            return

        suffix = candidate.suffix.lower()
        content_type = CONTENT_TYPES.get(suffix) or "application/octet-stream"
        try:
            body = await asyncio.to_thread(candidate.read_bytes)
        except OSError:
            await send_http(writer, 500, b"Internal Server Error")
            return
        extra = {"Cache-Control": "no-cache"}
        if suffix in (".html", ".js", ".css", ".svg", ".json"):
            extra["Content-Security-Policy"] = CSP
        await send_http(
            writer, 200, body, content_type=content_type, head=method == "HEAD", extra_headers=extra,
            compressible=suffix in (".html", ".js", ".css", ".svg", ".json", ".txt",
                                    ".woff", ".ttf", ".otf", ".ico", ".png", ".jpg", ".jpeg", ".webp"),
            accept_encoding=accept_encoding, if_none_match=if_none_match,
        )

    # -- WebSocket session --------------------------------------------------
    async def _ws_session(self, ws: WebSocket) -> None:
        peer: Peer | None = None
        try:
            while True:
                if peer is None:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=JOIN_TIMEOUT)
                    except asyncio.TimeoutError:
                        await self._error(ws, "join_timeout", "زمان ورود به اتاق به پایان رسید")
                        break
                else:
                    raw = await ws.recv()
                if raw is None:
                    break
                if not ws.allow_message():
                    await ws.close(1008, "rate limit")
                    break
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    await self._error(ws, "bad_json", "پیام نامعتبر است")
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")

                if peer is None:
                    if mtype == "join":
                        peer = await self._handle_join(ws, msg)
                    else:
                        await self._error(ws, "not_joined", "ابتدا باید وارد اتاق شوید")
                    continue

                if mtype == "leave":
                    await ws.close(1000, "bye")
                    break
                if mtype == "signal":
                    await self._handle_signal(peer, msg)
                elif mtype == "state":
                    await self._handle_state(peer, msg)
                elif mtype == "chat":
                    await self._handle_chat(peer, msg)
                elif mtype == "host-action":
                    await self._handle_host_action(peer, msg)
                elif mtype == "ping":
                    await self._send(ws, {"type": "pong", "t": msg.get("t")})
                else:
                    await self._error(ws, "unknown_type", "نوع پیام پشتیبانی نمی‌شود")

            # leaving normally
            if peer is not None and peer.room is not None:
                await self._remove_peer(peer, "left")
        except ProtocolError as exc:
            await ws.close(exc.code, str(exc)[:100])
        except (ConnectionError, ConnectionResetError, BrokenPipeError, OSError):
            pass
        except Exception as exc:
            self.log(f"session error: {exc!r}")
        finally:
            if peer is not None:
                await self._remove_peer(peer, "left")
            await ws.close()

    # -- message handlers ---------------------------------------------------
    async def _handle_join(self, ws: WebSocket, msg: dict) -> Peer | None:
        room_key = msg.get("room")
        if not isinstance(room_key, str):
            await self._error(ws, "invalid_room", "کد اتاق نامعتبر است")
            return None
        room_key = room_key.strip().lower()
        if not ROOM_RE.match(room_key):
            await self._error(ws, "invalid_room", "کد اتاق باید ۲ تا ۳۲ نویسه و شامل حروف، ارقام، خط تیره یا _ باشد")
            return None

        name = clean_text(msg.get("name"), MAX_NAME_LEN) or "مهمان"
        password = msg.get("password")
        if not isinstance(password, str):
            password = ""
        password = password[:MAX_PASSWORD_LEN]

        room = self.rooms.get(room_key)
        created = False
        if room is None:
            if len(self.rooms) >= self.settings.max_rooms:
                await self._error(ws, "server_busy", "سرور در حال حاضر پر است؛ کمی بعد دوباره تلاش کنید")
                return None
            if password:
                salt = secrets.token_bytes(16)
                room = Room(room_key, hash_password(password, salt), salt)
            else:
                room = Room(room_key)
            self.rooms[room_key] = room
            created = True
        else:
            if room.password_hash is not None:
                if not password:
                    await self._error(ws, "bad_password", "این اتاق رمز دارد؛ لطفاً رمز را وارد کنید", needPassword=True)
                    return None
                candidate_hash = hash_password(password, room.salt or b"")
                if not secrets.compare_digest(candidate_hash, room.password_hash):
                    await self._error(ws, "bad_password", "رمز اتاق نادرست است", needPassword=True)
                    return None

        # Fast reconnect: if the client presents a valid resume token, the stale
        # peer (from the dropped connection) is replaced instead of duplicated.
        resume = msg.get("resume") if isinstance(msg.get("resume"), str) else ""
        old_peer: Peer | None = None
        if resume:
            for candidate in room.peers.values():
                if secrets.compare_digest(candidate.resume, resume):
                    old_peer = candidate
                    break

        if old_peer is None and len(room.peers) >= self.settings.max_room_size:
            if created and not room.peers:
                self.rooms.pop(room_key, None)
            await self._error(
                ws, "room_full",
                f"اتاق پر است (حداکثر {self.settings.max_room_size} نفر)",
                maxPeers=self.settings.max_room_size,
            )
            return None

        was_host = False
        if old_peer is not None:
            was_host = room.host_id == old_peer.id
            self.log(f"resume: {old_peer.name} ({old_peer.id}) -> '{room.id}'")
            await self._drop_for_resume(room, old_peer)
            name = old_peer.name

        peer = Peer(secrets.token_hex(6), self._unique_name(room, name), ws)
        peer.room = room
        if old_peer is not None:
            peer.server_muted = old_peer.server_muted
        room.peers[peer.id] = peer
        room.empty_since = None
        if room.host_id is None or room.host_id not in room.peers:
            room.host_id = peer.id
        elif was_host:
            room.host_id = peer.id

        others = [self._public_peer(room, p) for p in room.peers.values() if p.id != peer.id]
        you = self._public_peer(room, peer)
        you["resume"] = peer.resume
        welcome = {
            "type": "welcome",
            "you": you,
            "room": {"id": room.id, "host": room.host_id, "hasPassword": room.password_hash is not None},
            "peers": others,
            "chat": list(room.chat),
            "iceServers": self.settings.ice_servers,
            "maxPeers": self.settings.max_room_size,
            "created": created,
            "replacedHost": was_host and room.host_id == peer.id,
        }
        if not await self._send(ws, welcome):
            await self._remove_peer(peer, "left")
            return None

        await self._broadcast(room, {"type": "peer-joined", "peer": self._public_peer(room, peer)}, exclude=peer.id)
        if was_host and room.host_id == peer.id:
            # Others may have seen the host vanish for a moment; confirm the host again.
            await self._broadcast(room, {"type": "host-changed", "host": peer.id, "name": peer.name}, exclude=peer.id)
        self.log(
            f"join: {peer.name} ({peer.id}) -> '{room.id}' "
            f"[{len(room.peers)}/{self.settings.max_room_size}]{' (new room)' if created else ''}"
        )
        return peer

    async def _drop_for_resume(self, room: Room, old: Peer) -> None:
        """Silently detach a stale peer (same person reconnecting), then close it."""
        old.room = None
        if room.peers.pop(old.id, None) is None:
            return
        if room.host_id == old.id:
            room.host_id = None
        await self._broadcast(room, {"type": "peer-left", "id": old.id, "reason": "replaced", "name": old.name})
        await old.ws.close(4002, "replaced")

    async def _handle_signal(self, peer: Peer, msg: dict) -> None:
        room = peer.room
        if room is None:
            return
        target_id = msg.get("to")
        data = msg.get("data")
        if not isinstance(target_id, str) or not isinstance(data, dict):
            return
        if target_id == peer.id:
            return
        target = room.peers.get(target_id)
        if target is None:
            return
        payload = {"type": "signal", "from": peer.id, "data": data}
        if len(json.dumps(payload, separators=(",", ":"))) > MAX_SIGNAL_BYTES:
            await self._error(peer.ws, "signal_too_big", "حجم دادهٔ سیگنالینگ بیش از حد مجاز است")
            return
        await self._send(target.ws, payload)

    async def _handle_state(self, peer: Peer, msg: dict) -> None:
        room = peer.room
        if room is None:
            return
        if isinstance(msg.get("muted"), bool):
            peer.muted = msg["muted"]
        if isinstance(msg.get("deafened"), bool):
            peer.deafened = msg["deafened"]
        await self._broadcast(room, {"type": "peer-update", "peer": self._public_peer(room, peer)})

    async def _handle_chat(self, peer: Peer, msg: dict) -> None:
        room = peer.room
        if room is None:
            return
        text = clean_text(msg.get("text"), CHAT_MAX_LEN)
        if not text:
            return
        now = time.monotonic()
        while peer.chat_times and now - peer.chat_times[0] > CHAT_WINDOW:
            peer.chat_times.popleft()
        if len(peer.chat_times) >= CHAT_BURST:
            await self._error(peer.ws, "slow_down", "کمی آرام‌تر پیام بفرستید")
            return
        peer.chat_times.append(now)

        entry = {
            "id": secrets.token_hex(4),
            "from": peer.id,
            "name": peer.name,
            "text": text,
            "ts": int(time.time() * 1000),
        }
        room.chat.append(entry)
        await self._broadcast(room, {"type": "chat", **entry})

    async def _handle_host_action(self, peer: Peer, msg: dict) -> None:
        room = peer.room
        if room is None:
            return
        if room.host_id != peer.id:
            await self._error(peer.ws, "forbidden", "فقط میزبان اتاق می‌تواند این کار را انجام دهد")
            return
        action = msg.get("action")
        target_id = msg.get("target")
        if not isinstance(target_id, str) or target_id == peer.id:
            return
        target = room.peers.get(target_id)
        if target is None:
            return

        if action == "mute":
            target.server_muted = True
            await self._broadcast(room, {"type": "peer-update", "peer": self._public_peer(room, target)})
            await self._send(target.ws, {"type": "host-mute", "muted": True})
            self.log(f"host mute: {peer.name} muted {target.name} in '{room.id}'")
        elif action == "unmute":
            target.server_muted = False
            await self._broadcast(room, {"type": "peer-update", "peer": self._public_peer(room, target)})
            await self._send(target.ws, {"type": "host-mute", "muted": False})
            self.log(f"host unmute: {peer.name} unmuted {target.name} in '{room.id}'")
        elif action == "kick":
            self.log(f"host kick: {peer.name} kicked {target.name} from '{room.id}'")
            await self._send(target.ws, {"type": "kicked"})
            await self._remove_peer(target, "kicked")
            await target.ws.close(4001, "kicked")
        else:
            await self._error(peer.ws, "unknown_action", "عملیات ناشناخته")

    async def _remove_peer(self, peer: Peer, reason: str = "left") -> None:
        room = peer.room
        if room is None:
            return
        peer.room = None
        if room.peers.pop(peer.id, None) is None:
            return
        self.log(f"leave: {peer.name} ({peer.id}) <- '{room.id}' [{len(room.peers)}/{self.settings.max_room_size}] reason={reason}")
        await self._broadcast(room, {"type": "peer-left", "id": peer.id, "reason": reason, "name": peer.name})
        if room.peers:
            if room.host_id == peer.id:
                new_host = min(room.peers.values(), key=lambda p: p.joined_at)
                room.host_id = new_host.id
                await self._broadcast(room, {"type": "host-changed", "host": new_host.id, "name": new_host.name})
                self.log(f"host changed: {new_host.name} is now host of '{room.id}'")
        else:
            room.host_id = None
            room.empty_since = time.monotonic()


# ---------------------------------------------------------------------------
# HTTP response helpers
# ---------------------------------------------------------------------------


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """Weak comparison of an If-None-Match header against our ETag."""
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate.startswith(("W/", "w/")):
            candidate = candidate[2:].strip()
        if candidate == "*" or candidate == etag:
            return True
    return False


async def send_http(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes,
    *,
    content_type: str = "text/plain; charset=utf-8",
    head: bool = False,
    extra_headers: dict[str, str] | None = None,
    compressible: bool = False,
    accept_encoding: str = "",
    if_none_match: str = "",
) -> None:
    reason = HTTP_REASONS.get(status, "OK")
    headers: dict[str, str] = {
        "Content-Type": content_type,
        "Connection": "close",
        **SECURITY_HEADERS,
    }
    payload = body
    if compressible:
        use_gzip = len(body) >= 512 and "gzip" in accept_encoding.lower()
        etag = f'"{hashlib.sha1(body).hexdigest()[:20]}-{"gz" if use_gzip else "raw"}"'
        headers["ETag"] = etag
        headers["Vary"] = "Accept-Encoding"
        if if_none_match and _etag_matches(if_none_match, etag):
            headers["Content-Length"] = "0"
            lines = [f"HTTP/1.1 304 Not Modified"]
            lines += [f"{k}: {v}" for k, v in headers.items()]
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            try:
                await writer.drain()
            except (ConnectionError, OSError):
                pass
            return
        if use_gzip:
            payload = gzip.compress(body, compresslevel=6)
            headers["Content-Encoding"] = "gzip"
    headers["Content-Length"] = str(len(payload))
    if extra_headers:
        headers.update(extra_headers)
    lines = [f"HTTP/1.1 {status} {reason}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    writer.write(raw if head else raw + payload)
    try:
        await writer.drain()
    except (ConnectionError, OSError):
        pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="voice-room",
        description="سرور بدون وابستگی اتاق مکالمهٔ صوتی گروهی (WebRTC + WebSocket)",
    )
    parser.add_argument("--host", default=os.environ.get("VOICE_ROOM_HOST", "0.0.0.0"), help="نشانی شنود (پیش‌فرض: 0.0.0.0)")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT") or os.environ.get("VOICE_ROOM_PORT") or "8787"),
        help="پورت سرور (پیش‌فرض: 8787؛ متغیر PORT برای سرویس‌های میزبانی مثل Railway هم پذیرفته می‌شود)",
    )
    parser.add_argument("--cert", default=os.environ.get("VOICE_ROOM_CERT"), help="مسیر فایل گواهی TLS (PEM) برای HTTPS/WSS")
    parser.add_argument("--key", default=os.environ.get("VOICE_ROOM_KEY"), help="مسیر فایل کلید خصوصی TLS (PEM)")
    parser.add_argument(
        "--tls-port", type=int, default=(int(os.environ["VOICE_ROOM_TLS_PORT"]) if os.environ.get("VOICE_ROOM_TLS_PORT") else None),
        help="پورت HTTPS مجزا: HTTP روی --port فقط برای 127.0.0.1 می‌ماند و HTTPS روی --host:--tls-port برای شبکه سرو می‌شود (نیازمند --cert و --key)",
    )
    parser.add_argument("--stun", action="append", metavar="URL", help="نشانی سرور STUN (قابل تکرار؛ برای حذف کامل: --stun none)")
    parser.add_argument(
        "--turn", action="append", metavar="URL,USER,PASS",
        help="سرور TURN به شکل turn:host:port,user,pass (قابل تکرار)",
    )
    parser.add_argument("--max-room-size", type=int, default=int(os.environ.get("VOICE_ROOM_MAX_SIZE", "8")), help="حداکثر نفرات هر اتاق (۲ تا ۱۶، پیش‌فرض: ۸)")
    parser.add_argument("--max-rooms", type=int, default=300, help="حداکثر اتاق‌های هم‌زمان (پیش‌فرض: ۳۰۰)")
    parser.add_argument("--quiet", action="store_true", help="بدون چاپ گزارش در خروجی")
    parser.add_argument("--version", action="version", version=f"voice-room {VERSION}")
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> None:
    settings = Settings(args)
    hub = Hub(settings)
    ssl_ctx = None
    if args.cert or args.key:
        if not (args.cert and args.key):
            raise SystemExit("خطا: برای HTTPS باید هر دو گزینهٔ --cert و --key را بدهید.")
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_ctx.load_cert_chain(certfile=args.cert, keyfile=args.key)

    if args.tls_port and not ssl_ctx:
        raise SystemExit("خطا: برای --tls-port باید --cert و --key را هم بدهید.")

    plain_server: asyncio.AbstractServer | None = None
    if ssl_ctx and args.tls_port:
        # Dual mode: plain HTTP on 127.0.0.1:--port so localhost needs no
        # certificate warning, plus HTTPS on --host:--tls-port for the network.
        # Both listeners share the same Hub, so rooms and chats are common.
        plain_server = await asyncio.start_server(hub.handle_client, "127.0.0.1", settings.port)
        server = await asyncio.start_server(hub.handle_client, settings.host, args.tls_port, ssl=ssl_ctx)
    else:
        server = await asyncio.start_server(hub.handle_client, settings.host, settings.port, ssl=ssl_ctx)
    hub.start_background()

    scheme = "https" if ssl_ctx else "http"
    if plain_server is not None:
        addresses = [f"http://127.0.0.1:{settings.port}", f"https://<this-device-ip>:{args.tls_port}"]
    else:
        addresses = []
        for sock in server.sockets or []:
            addr = sock.getsockname()
            addresses.append(f"{scheme}://{addr[0]}:{addr[1]}")

    if not settings.quiet:
        print(f"[voice-room {VERSION}] server listening", flush=True)
        if plain_server is not None:
            print(f"   local:   http://127.0.0.1:{settings.port}", flush=True)
            print(f"   network: https://<this-device-ip>:{args.tls_port}", flush=True)
        else:
            print(f"   local:   {scheme}://127.0.0.1:{settings.port}", flush=True)
            if settings.host in ("0.0.0.0", "::"):
                print(f"   network: {scheme}://<this-device-ip>:{settings.port}", flush=True)
        print(f"   ICE:     {json.dumps(settings.ice_servers, ensure_ascii=False)}", flush=True)
        print(f"   rooms:   up to {settings.max_room_size} people per room", flush=True)
        if not ssl_ctx:
            print("   note:    microphones work in browsers only on localhost or HTTPS.", flush=True)
        print("   press Ctrl+C to stop.", flush=True)

    try:
        if plain_server is not None:
            async with plain_server, server:
                await asyncio.gather(plain_server.serve_forever(), server.serve_forever())
        else:
            async with server:
                await server.serve_forever()
    except asyncio.CancelledError:
        pass
    finally:
        await hub.stop()


def main(argv: list[str] | None = None) -> int:
    # Windows consoles often default to a legacy code page (cp1252/cp437) that
    # cannot encode Persian log lines. Force UTF-8 with replacement characters.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = parse_args(argv)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nbye!", flush=True)
    except OSError as exc:
        print(f"failed to start server: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
