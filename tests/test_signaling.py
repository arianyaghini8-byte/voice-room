#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Integration tests for the Voice Room signaling server (stdlib only).

Run from the voice-room directory:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import os
import struct
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


class WSClient:
    """Tiny WebSocket client used to exercise the server."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer
        self.close_code: int | None = None

    @classmethod
    async def connect(cls, port: int, path: str = "/ws") -> "WSClient":
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        writer.write(request.encode("ascii"))
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
        status_line = head.split(b"\r\n")[0]
        expected = base64.b64encode(hashlib.sha1((key + server.WS_GUID).encode()).digest()).decode("ascii")
        if b"101" not in status_line or expected.encode("ascii") not in head:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1)
            except Exception:
                pass
            raise AssertionError(f"websocket upgrade failed: {head!r}")
        return cls(reader, writer)

    async def close(self) -> None:
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), timeout=1.0)
        except Exception:
            pass

    async def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        self.writer.write(bytes(header) + mask + masked)
        await self.writer.drain()

    async def send_text(self, text: str) -> None:
        await self._send_frame(0x1, text.encode("utf-8"))

    async def send_json(self, obj: dict) -> None:
        await self.send_text(json.dumps(obj, ensure_ascii=False))

    async def _read_frame(self) -> tuple[bool, int, bytes]:
        head = await self.reader.readexactly(2)
        fin = bool(head[0] & 0x80)
        opcode = head[0] & 0x0F
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", await self.reader.readexactly(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
        payload = await self.reader.readexactly(length)
        return fin, opcode, payload

    async def recv_json(self, timeout: float = 2.0) -> dict:
        async def _recv() -> dict:
            fragments = bytearray()
            while True:
                fin, opcode, payload = await self._read_frame()
                if opcode == 0x9:  # ping
                    await self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode == 0x8:  # close
                    code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                    self.close_code = code
                    raise ConnectionError(f"closed:{code}")
                if opcode in (0x1, 0x0):
                    fragments.extend(payload)
                    if fin:
                        return json.loads(fragments.decode("utf-8"))

        try:
            return await asyncio.wait_for(_recv(), timeout)
        except asyncio.IncompleteReadError as exc:
            raise ConnectionError("eof") from exc

    async def expect(self, mtype: str, timeout: float = 2.0) -> dict:
        deadline = time.monotonic() + timeout
        seen = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"timed out waiting for '{mtype}', saw: {seen}")
            msg = await self.recv_json(remaining)
            if msg.get("type") == mtype:
                return msg
            seen.append(msg.get("type"))

    async def expect_silence(self, timeout: float = 0.25) -> None:
        try:
            msg = await self.recv_json(timeout)
        except asyncio.TimeoutError:
            return
        raise AssertionError(f"expected silence, got: {msg}")

    async def expect_closed(self, timeout: float = 2.0) -> int | None:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("connection was not closed in time")
            try:
                await self.recv_json(remaining)
            except ConnectionError as exc:
                if self.close_code is not None:
                    return self.close_code
                if "eof" in str(exc):
                    return None
                raise


async def http_request(port: int, request: str) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request.encode("ascii"))
    await writer.drain()
    try:
        raw = await asyncio.wait_for(reader.read(), timeout=3)
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), timeout=1)
        except Exception:
            pass
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


async def http_get(
    port: int, path: str, method: str = "GET", headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    return await http_request(
        port, f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{extra}Connection: close\r\n\r\n"
    )


# ---------------------------------------------------------------------------
# Base test case
# ---------------------------------------------------------------------------


class ServerTestCase(unittest.IsolatedAsyncioTestCase):
    max_room_size = 8
    max_rooms = 300

    async def asyncSetUp(self) -> None:
        args = server.parse_args([
            "--quiet", "--port", "0",
            "--max-room-size", str(self.max_room_size),
            "--max-rooms", str(self.max_rooms),
            "--stun", "stun:test.local:3478",
        ])
        self.settings = server.Settings(args)
        self.hub = server.Hub(self.settings)
        self.tcp = await asyncio.start_server(self.hub.handle_client, "127.0.0.1", 0)
        self.port = self.tcp.sockets[0].getsockname()[1]
        self.clients: list[WSClient] = []

    async def asyncTearDown(self) -> None:
        for client in self.clients:
            await client.close()
        await self.hub.stop()
        self.tcp.close()
        await self.tcp.wait_closed()

    async def ws(self) -> WSClient:
        client = await WSClient.connect(self.port)
        self.clients.append(client)
        return client

    async def join(self, room: str, name: str, password: str = "", resume: str = "") -> tuple[WSClient, dict]:
        client = await self.ws()
        payload = {"type": "join", "room": room, "name": name, "password": password}
        if resume:
            payload["resume"] = resume
        await client.send_json(payload)
        welcome = await client.expect("welcome")
        return client, welcome


# ---------------------------------------------------------------------------
# HTTP tests
# ---------------------------------------------------------------------------


class HttpTests(ServerTestCase):
    async def test_static_files_and_headers(self) -> None:
        status, headers, body = await http_get(self.port, "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        self.assertIn("اتاق صدا".encode("utf-8"), body)
        self.assertIn("content-security-policy", headers)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")

        status, headers, body = await http_get(self.port, "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertGreater(len(body), 1000)

        status, headers, _ = await http_get(self.port, "/style.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers["content-type"])

        status, headers, _ = await http_get(self.port, "/fonts/vazirmatn-arabic.woff2")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "font/woff2")

    async def test_config_endpoint(self) -> None:
        status, headers, body = await http_get(self.port, "/config")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["content-type"])
        cfg = json.loads(body)
        self.assertEqual(cfg["maxRoomSize"], self.max_room_size)
        self.assertEqual(cfg["iceServers"], [{"urls": ["stun:test.local:3478"]}])

    async def test_health_and_head(self) -> None:
        status, _, body = await http_get(self.port, "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"ok\n")

        status, headers, body = await http_get(self.port, "/", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(headers["content-length"]), 100)

    async def test_missing_and_forbidden_paths(self) -> None:
        for path in ("/nope.txt", "/../server.py", "/%2e%2e/server.py", "/fonts/../../server.py"):
            status, _, _ = await http_get(self.port, path)
            self.assertEqual(status, 404, msg=f"path {path!r} should not be served")
        # backslashes are rejected outright
        status, _, _ = await http_get(self.port, "/..%5cserver.py")
        self.assertIn(status, (400, 404))

        status, headers, _ = await http_get(self.port, "/", method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("allow"), "GET, HEAD")

    async def test_ws_path_requires_upgrade(self) -> None:
        status, _, _ = await http_get(self.port, "/ws")
        self.assertEqual(status, 404)

    async def test_gzip_and_etag_revalidation(self) -> None:
        # Without Accept-Encoding the body is sent as-is, with an ETag.
        status, raw_headers, raw_body = await http_get(self.port, "/app.js")
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", raw_headers)
        raw_etag = raw_headers["etag"]
        self.assertEqual(raw_headers["vary"], "Accept-Encoding")

        # With gzip accepted, text assets are compressed and get a distinct ETag.
        status, gz_headers, gz_body = await http_get(self.port, "/app.js", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(status, 200)
        self.assertEqual(gz_headers["content-encoding"], "gzip")
        gz_etag = gz_headers["etag"]
        self.assertNotEqual(gz_etag, raw_etag)
        self.assertLess(len(gz_body), len(raw_body) // 2)
        self.assertEqual(gzip.decompress(gz_body), raw_body)

        # Conditional requests (same encoding) revalidate cheaply with 304.
        status, headers, body = await http_get(
            self.port, "/app.js", headers={"Accept-Encoding": "gzip", "If-None-Match": gz_etag}
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers["etag"], gz_etag)

        status, _, body = await http_get(self.port, "/app.js", headers={"If-None-Match": raw_etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

        # A different encoding token (raw vs gzip) must not falsely match.
        status, _, _ = await http_get(self.port, "/app.js", headers={"If-None-Match": raw_etag, "Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)

        # JSON config stays readable; the HTML page is compressed too.
        status, headers, body = await http_get(self.port, "/config", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        cfg_bytes = gzip.decompress(body) if headers.get("content-encoding") == "gzip" else body
        self.assertEqual(json.loads(cfg_bytes)["maxRoomSize"], self.max_room_size)

        status, headers, body = await http_get(self.port, "/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-encoding"), "gzip")
        self.assertIn("اتاق صدا".encode("utf-8"), gzip.decompress(body))

        status, headers, body = await http_get(
            self.port, "/fonts/vazirmatn-arabic.woff2", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(status, 200)
        self.assertNotIn("content-encoding", headers)
        self.assertEqual(headers["content-type"], "font/woff2")


# ---------------------------------------------------------------------------
# Signaling tests
# ---------------------------------------------------------------------------


class JoinTests(ServerTestCase):
    async def test_welcome_contents(self) -> None:
        a, welcome = await self.join("Room-One", "Ali")
        self.assertEqual(welcome["room"]["id"], "room-one")
        self.assertEqual(welcome["room"]["host"], welcome["you"]["id"])
        self.assertTrue(welcome["you"]["host"])
        self.assertEqual(welcome["peers"], [])
        self.assertTrue(welcome["you"]["resume"])
        self.assertEqual(welcome["iceServers"], [{"urls": ["stun:test.local:3478"]}])
        self.assertEqual(welcome["maxPeers"], self.max_room_size)
        self.assertTrue(welcome["created"])

        _, welcome_b = await self.join("room-one", "Sara")
        self.assertFalse(welcome_b["created"])
        self.assertEqual(len(welcome_b["peers"]), 1)
        self.assertEqual(welcome_b["peers"][0]["name"], "Ali")
        self.assertNotIn("resume", welcome_b["peers"][0])

        joined = await a.expect("peer-joined")
        self.assertEqual(joined["peer"]["id"], welcome_b["you"]["id"])
        self.assertEqual(joined["peer"]["name"], "Sara")
        self.assertFalse(joined["peer"]["host"])

    async def test_name_sanitizing_and_uniqueness(self) -> None:
        _, w1 = await self.join("names", "  Ali\t\nReza  ")
        self.assertEqual(w1["you"]["name"], "Ali Reza")

        _, w2 = await self.join("names", "ali reza")
        self.assertEqual(w2["you"]["name"], "ali reza (2)")

        _, w3 = await self.join("names", "")
        self.assertEqual(w3["you"]["name"], "مهمان")

        _, w4 = await self.join("names", "x" * 60)
        self.assertEqual(len(w4["you"]["name"]), server.MAX_NAME_LEN)

    async def test_invalid_join_requests(self) -> None:
        client = await self.ws()

        await client.send_json({"type": "chat", "text": "hi"})
        err = await client.expect("error")
        self.assertEqual(err["code"], "not_joined")

        await client.send_text("{not json")
        err = await client.expect("error")
        self.assertEqual(err["code"], "bad_json")

        for bad_room in ("a", "has space", "x" * 40, "bad/slash", "semi;colon", ""):
            await client.send_json({"type": "join", "room": bad_room, "name": "Ali"})
            err = await client.expect("error")
            self.assertEqual(err["code"], "invalid_room", msg=f"room {bad_room!r}")

        # the connection is still usable after validation errors
        await client.send_json({"type": "join", "room": "ok-room", "name": "Ali"})
        welcome = await client.expect("welcome")
        self.assertEqual(welcome["room"]["id"], "ok-room")

    async def test_unknown_message_type(self) -> None:
        a, _ = await self.join("misc", "Ali")
        await a.send_json({"type": "does-not-exist"})
        err = await a.expect("error")
        self.assertEqual(err["code"], "unknown_type")

        await a.send_json({"type": "ping", "t": 5})
        pong = await a.expect("pong")
        self.assertEqual(pong["t"], 5)

    async def test_direct_ws_rejects_bad_path(self) -> None:
        with self.assertRaises(AssertionError):
            await WSClient.connect(self.port, path="/not-ws")


class PasswordAndCapacityTests(ServerTestCase):
    max_room_size = 2

    async def test_room_password(self) -> None:
        await self.join("secret", "Owner", password="pw1")

        b = await self.ws()
        await b.send_json({"type": "join", "room": "secret", "name": "Guest", "password": ""})
        err = await b.expect("error")
        self.assertEqual(err["code"], "bad_password")
        self.assertTrue(err.get("needPassword"))

        await b.send_json({"type": "join", "room": "secret", "name": "Guest", "password": "wrong"})
        err = await b.expect("error")
        self.assertEqual(err["code"], "bad_password")

        # same connection can retry with the right password
        await b.send_json({"type": "join", "room": "secret", "name": "Guest", "password": "pw1"})
        welcome = await b.expect("welcome")
        self.assertEqual(welcome["you"]["name"], "Guest")
        self.assertTrue(welcome["room"]["hasPassword"])

    async def test_room_capacity(self) -> None:
        a, _ = await self.join("tiny", "A")
        b, _ = await self.join("tiny", "B")
        await a.expect("peer-joined")

        c = await self.ws()
        await c.send_json({"type": "join", "room": "tiny", "name": "C"})
        err = await c.expect("error")
        self.assertEqual(err["code"], "room_full")
        self.assertEqual(err["maxPeers"], 2)

        # other rooms are unaffected
        _, w = await self.join("other", "D")
        self.assertEqual(w["room"]["id"], "other")

        # after someone leaves, a seat frees up
        await b.close()
        left = await a.expect("peer-left")
        self.assertEqual(left["reason"], "left")
        c2, wc = await self.join("tiny", "C")
        self.assertEqual(len(wc["peers"]), 1)
        await a.expect("peer-joined")

    async def test_max_rooms(self) -> None:
        self.hub.rooms.clear()
        # max_rooms is 300 by default in this subclass; shrink it for the test
        self.settings.max_rooms = 1
        await self.join("room-a", "A")
        b = await self.ws()
        await b.send_json({"type": "join", "room": "room-b", "name": "B"})
        err = await b.expect("error")
        self.assertEqual(err["code"], "server_busy")


class RelayTests(ServerTestCase):
    async def test_signal_relay(self) -> None:
        a, wa = await self.join("relay", "A")
        b, wb = await self.join("relay", "B")
        c, wc = await self.join("relay", "C")
        await a.expect("peer-joined")
        await b.expect("peer-joined")

        payload = {"description": {"type": "offer", "sdp": "v=0\r\nfake-sdp"}}
        await a.send_json({"type": "signal", "to": wb["you"]["id"], "data": payload})
        got = await b.expect("signal")
        self.assertEqual(got["from"], wa["you"]["id"])
        self.assertEqual(got["data"], payload)

        candidate = {"candidate": {"candidate": "candidate:1 1 udp 1 127.0.0.1 5000 typ host", "sdpMid": "0", "sdpMLineIndex": 0}}
        await b.send_json({"type": "signal", "to": wa["you"]["id"], "data": candidate})
        got = await a.expect("signal")
        self.assertEqual(got["from"], wb["you"]["id"])
        self.assertEqual(got["data"], candidate)

        # third peer did not receive any of it
        await c.expect_silence()

        # signaling to self or unknown peers is ignored
        await a.send_json({"type": "signal", "to": wa["you"]["id"], "data": payload})
        await a.send_json({"type": "signal", "to": "ghost", "data": payload})
        await a.send_json({"type": "signal", "to": wb["you"]["id"], "data": {"description": "x" * 40000}})
        err = await a.expect("error")
        self.assertEqual(err["code"], "signal_too_big")
        await b.expect_silence()
        await c.expect_silence()

    async def test_state_updates(self) -> None:
        a, wa = await self.join("state", "A")
        b, wb = await self.join("state", "B")
        await a.expect("peer-joined")

        await b.send_json({"type": "state", "muted": True, "deafened": True})
        upd = await a.expect("peer-update")
        self.assertEqual(upd["peer"]["id"], wb["you"]["id"])
        self.assertTrue(upd["peer"]["muted"])
        self.assertTrue(upd["peer"]["deafened"])
        self.assertFalse(upd["peer"]["serverMuted"])
        # sender gets the broadcast too
        own = await b.expect("peer-update")
        self.assertTrue(own["peer"]["muted"])

        # non-boolean values are ignored, not crashed on
        await b.send_json({"type": "state", "muted": "yes"})
        upd2 = await a.expect("peer-update")
        self.assertTrue(upd2["peer"]["muted"])

        # new joiners see the current state
        _, wc = await self.join("state", "C")
        b_info = [p for p in wc["peers"] if p["id"] == wb["you"]["id"]][0]
        self.assertTrue(b_info["muted"])
        self.assertTrue(b_info["deafened"])

    async def test_chat_and_history(self) -> None:
        a, wa = await self.join("chat", "A")
        b, wb = await self.join("chat", "B")
        await a.expect("peer-joined")

        await a.send_json({"type": "chat", "text": "  سلام   بچه‌ها  "})
        msg_a = await a.expect("chat")
        msg_b = await b.expect("chat")
        self.assertEqual(msg_b["text"], "سلام بچه‌ها")
        self.assertEqual(msg_b["from"], wa["you"]["id"])
        self.assertEqual(msg_b["name"], "A")
        self.assertEqual(msg_a["id"], msg_b["id"])
        self.assertIsInstance(msg_b["ts"], int)

        # empty messages are dropped
        await a.send_json({"type": "chat", "text": "   "})
        await b.expect_silence()

        # very long messages are truncated
        await a.send_json({"type": "chat", "text": "x" * 900})
        msg_b = await b.expect("chat")
        self.assertEqual(len(msg_b["text"]), server.CHAT_MAX_LEN)

        # history is sent to newcomers, bounded to CHAT_HISTORY entries
        _, wc = await self.join("chat", "C")
        self.assertEqual(len(wc["chat"]), 2)
        self.assertEqual(wc["chat"][0]["text"], "سلام بچه‌ها")

    async def test_chat_rate_limit(self) -> None:
        a, _ = await self.join("fast", "A")
        for i in range(server.CHAT_BURST):
            await a.send_json({"type": "chat", "text": f"m{i}"})
            await a.expect("chat")
        await a.send_json({"type": "chat", "text": "one too many"})
        err = await a.expect("error")
        self.assertEqual(err["code"], "slow_down")


class HostTests(ServerTestCase):
    async def test_host_actions(self) -> None:
        a, wa = await self.join("host", "Host")
        b, wb = await self.join("host", "Bob")
        c, wc = await self.join("host", "Cara")
        await a.expect("peer-joined")
        await a.expect("peer-joined")
        await b.expect("peer-joined")

        # non-host cannot moderate
        await b.send_json({"type": "host-action", "action": "kick", "target": wc["you"]["id"]})
        err = await b.expect("error")
        self.assertEqual(err["code"], "forbidden")

        # host mute (peer-update is broadcast first, then the target is told)
        await a.send_json({"type": "host-action", "action": "mute", "target": wb["you"]["id"]})
        upd_b = await b.expect("peer-update")
        self.assertTrue(upd_b["peer"]["serverMuted"])
        hm = await b.expect("host-mute")
        self.assertTrue(hm["muted"])
        upd_c = await c.expect("peer-update")
        self.assertTrue(upd_c["peer"]["serverMuted"])
        upd_a = await a.expect("peer-update")
        self.assertTrue(upd_a["peer"]["serverMuted"])

        # host cannot be tricked into unmuting by the target itself
        await b.send_json({"type": "state", "muted": False})
        await c.expect("peer-update")
        await a.expect("peer-update")
        await b.expect("peer-update")
        self.assertTrue(self.hub.rooms["host"].peers[wb["you"]["id"]].server_muted)

        # host unmute
        await a.send_json({"type": "host-action", "action": "unmute", "target": wb["you"]["id"]})
        upd_b = await b.expect("peer-update")
        self.assertFalse(upd_b["peer"]["serverMuted"])
        hm = await b.expect("host-mute")
        self.assertFalse(hm["muted"])
        await c.expect("peer-update")
        await a.expect("peer-update")

        # host kick
        await a.send_json({"type": "host-action", "action": "kick", "target": wb["you"]["id"]})
        kicked = await b.expect("kicked")
        self.assertEqual(kicked["type"], "kicked")
        code = await b.expect_closed()
        self.assertEqual(code, 4001)

        left_c = await c.expect("peer-left")
        self.assertEqual(left_c["id"], wb["you"]["id"])
        self.assertEqual(left_c["reason"], "kicked")
        left_a = await a.expect("peer-left")
        self.assertEqual(left_a["reason"], "kicked")

        # kicking yourself or unknown peers is ignored
        await a.send_json({"type": "host-action", "action": "kick", "target": wa["you"]["id"]})
        await a.send_json({"type": "host-action", "action": "kick", "target": "ghost"})
        await a.send_json({"type": "host-action", "action": "explode", "target": wc["you"]["id"]})
        err = await a.expect("error")
        self.assertEqual(err["code"], "unknown_action")
        self.assertTrue(wa["you"]["host"])

    async def test_host_handover_on_leave(self) -> None:
        a, wa = await self.join("handover", "First")
        b, wb = await self.join("handover", "Second")
        c, wc = await self.join("handover", "Third")
        await a.expect("peer-joined")
        await a.expect("peer-joined")
        await b.expect("peer-joined")

        await a.send_json({"type": "leave"})
        closed = await a.expect_closed()
        self.assertEqual(closed, 1000)

        left_b = await b.expect("peer-left")
        self.assertEqual(left_b["id"], wa["you"]["id"])
        changed = await b.expect("host-changed")
        self.assertEqual(changed["host"], wb["you"]["id"])
        self.assertEqual(changed["name"], "Second")

        left_c = await c.expect("peer-left")
        self.assertEqual(left_c["id"], wa["you"]["id"])
        changed_c = await c.expect("host-changed")
        self.assertEqual(changed_c["host"], wb["you"]["id"])

        self.assertTrue(self.hub.rooms["handover"].peers[wb["you"]["id"]].id == self.hub.rooms["handover"].host_id)

        # new host can moderate now
        await b.send_json({"type": "host-action", "action": "mute", "target": wc["you"]["id"]})
        hm = await c.expect("host-mute")
        self.assertTrue(hm["muted"])

    async def test_resume_replaces_stale_peer(self) -> None:
        a, wa = await self.join("resume", "Ali")
        b, wb = await self.join("resume", "Bob")
        await a.expect("peer-joined")
        old_id = wa["you"]["id"]
        token = wa["you"]["resume"]

        # Ali reconnects on a new socket with the resume token
        a2, wa2 = await self.join("resume", "Whatever", resume=token)
        self.assertNotEqual(wa2["you"]["id"], old_id)
        self.assertEqual(wa2["you"]["name"], "Ali")
        self.assertTrue(wa2["you"]["host"])
        self.assertTrue(wa2["replacedHost"])
        self.assertEqual(len(wa2["peers"]), 1)
        self.assertEqual(wa2["peers"][0]["id"], wb["you"]["id"])

        self.assertEqual(await a.expect_closed(), 4002)

        left_b = await b.expect("peer-left")
        self.assertEqual(left_b["id"], old_id)
        self.assertEqual(left_b["reason"], "replaced")
        joined_b = await b.expect("peer-joined")
        self.assertEqual(joined_b["peer"]["id"], wa2["you"]["id"])
        self.assertTrue(joined_b["peer"]["host"])
        host_b = await b.expect("host-changed")
        self.assertEqual(host_b["host"], wa2["you"]["id"])

        # an invalid resume token just behaves like a normal join
        c, wc = await self.join("resume", "Cara", resume="bogus-token")
        self.assertFalse(wc["you"]["host"])
        self.assertEqual(wc["you"]["name"], "Cara")

    async def test_resume_of_non_host_peer(self) -> None:
        a, wa = await self.join("resume2", "Host")
        b, wb = await self.join("resume2", "Bob")
        await a.expect("peer-joined")
        b2, wb2 = await self.join("resume2", "Bob", resume=wb["you"]["resume"])
        self.assertFalse(wb2["you"]["host"])
        self.assertFalse(wb2["replacedHost"])
        host = self.hub.rooms["resume2"].host_id
        self.assertEqual(host, wa["you"]["id"])

        left = await a.expect("peer-left")
        self.assertEqual(left["reason"], "replaced")
        joined = await a.expect("peer-joined")
        self.assertEqual(joined["peer"]["id"], wb2["you"]["id"])
        self.assertEqual(joined["peer"]["name"], "Bob")
        await b.expect_closed()

        # host can still moderate the resumed peer
        await a.send_json({"type": "host-action", "action": "mute", "target": wb2["you"]["id"]})
        hm = await b2.expect("host-mute")
        self.assertTrue(hm["muted"])


class HardeningTests(ServerTestCase):
    async def test_rate_limit_closes_flooder(self) -> None:
        a, _ = await self.join("flood", "Flood")
        for _ in range(int(server.RATE_BURST) + 20):
            try:
                await a.send_json({"type": "ping"})
            except (ConnectionError, RuntimeError):
                break
        # drain until the server closes the connection
        await a.expect_closed(timeout=3)
        self.assertIn(a.close_code, (1008, None))

    async def test_unmasked_frame_is_rejected(self) -> None:
        a = await self.ws()
        payload = json.dumps({"type": "join", "room": "x-room", "name": "A"}).encode()
        a.writer.write(bytes([0x81, len(payload)]) + payload)  # no mask bit, no mask key
        await a.writer.drain()
        code = await a.expect_closed()
        self.assertEqual(code, 1002)

    async def test_client_close_removes_peer(self) -> None:
        a, wa = await self.join("closing", "A")
        b, wb = await self.join("closing", "B")
        await a.expect("peer-joined")
        # send a proper close frame with code 1000 and masked payload
        await b._send_frame(0x8, struct.pack("!H", 1000))
        left = await a.expect("peer-left")
        self.assertEqual(left["id"], wb["you"]["id"])
        self.assertEqual(left["reason"], "left")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hub.rooms["closing"].peers), 1)

    async def test_empty_room_cleanup(self) -> None:
        a, _ = await self.join("ephemeral", "A")
        room = self.hub.rooms["ephemeral"]
        await a.send_json({"type": "leave"})
        await a.expect_closed()
        deadline = time.monotonic() + 2.0
        while room.peers and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        self.assertEqual(len(room.peers), 0)
        self.assertIsNotNone(room.empty_since)
        self.assertIsNone(room.host_id)
        # simulate the grace period having elapsed
        room.empty_since = time.monotonic() - server.ROOM_TTL - 5
        await self.hub._heartbeat_and_cleanup()
        self.assertNotIn("ephemeral", self.hub.rooms)


if __name__ == "__main__":
    unittest.main(verbosity=2)
