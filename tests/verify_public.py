#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke-test a deployed Voice Room URL (local or public via tunnel) with two
real headless browsers: loading, joining, WebSocket signaling through the
tunnel, WebRTC audio flow and text chat.

Usage (from the voice-room directory):
    python tests/verify_public.py                     # uses logs/public-url.txt
    python tests/verify_public.py https://host.example
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
for p in (str(TESTS), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from e2e_browser import Browser, find_browser, HELPERS, STATS_JS, log  # noqa: E402


async def scenario(base: str) -> None:
    edge = find_browser()
    if not edge:
        print("SKIP: no Chromium-based browser found.")
        return
    base = base.rstrip("/")
    room = "deploy-" + secrets.token_hex(3)
    print(f"Verifying {base}  (room {room})")

    b1 = await Browser.launch(edge)
    b2 = await Browser.launch(edge)
    try:
        p1, p2 = b1.cdp, b2.cdp
        log("opening the public page in two isolated browsers")
        await asyncio.gather(p1.goto(f"{base}/?room={room}", timeout=60), p2.goto(f"{base}/?room={room}", timeout=60))
        await asyncio.gather(p1.evaluate(HELPERS), p2.evaluate(HELPERS))

        secure = await p1.evaluate("window.isSecureContext")
        assert secure is True, "the public page is not a secure context (microphone would be blocked)"
        log("secure context confirmed (isSecureContext = true)")

        await p1.evaluate(f"window.__t.join('آرش', {json.dumps(room)})")
        await p1.wait("window.__voiceRoom.state.phase === 'call' && window.__voiceRoom.state.peers.size === 0", timeout=20, label="first browser in call")
        log("first browser joined and got 'welcome' over wss")

        await p2.evaluate(f"window.__t.join('نگار', {json.dumps(room)})")
        await p2.wait("window.__voiceRoom.state.phase === 'call' && window.__voiceRoom.state.peers.size === 1", timeout=20, label="second browser in call")
        await p1.wait("window.__voiceRoom.state.peers.size === 1", timeout=20, label="first browser sees second")
        log("second browser joined; peers visible to each other")

        await asyncio.gather(
            p1.wait("window.__t.peer() && window.__t.peer().pc.connectionState === 'connected'", timeout=30, label="browser 1 pc connected"),
            p2.wait("window.__t.peer() && window.__t.peer().pc.connectionState === 'connected'", timeout=30, label="browser 2 pc connected"),
        )
        await asyncio.sleep(1.5)
        s1 = await p1.eval_json(STATS_JS)
        s2 = await p2.eval_json(STATS_JS)
        for who, s in (("browser 1", s1), ("browser 2", s2)):
            assert s["conn"] == "connected", f"{who}: connection is {s['conn']}"
            assert s["inbound"] and s["inbound"]["bytes"] > 0, f"{who}: no inbound audio bytes"
            assert s["outbound"] and s["outbound"]["bytes"] > 0, f"{who}: no outbound audio bytes"
        log(f"WebRTC connected, audio flowing (in/out bytes: {s1['inbound']['bytes']}/{s1['outbound']['bytes']} and {s2['inbound']['bytes']}/{s2['outbound']['bytes']})")

        msg1 = f"سلام از تست استقرار {secrets.token_hex(2)}"
        await p1.evaluate(f"window.__t.chat({json.dumps(msg1)})")
        await p2.wait(
            f"Array.from(document.querySelectorAll('.chat-messages .msg-text')).some((n) => n.textContent === {json.dumps(msg1)})",
            timeout=10, label="chat message delivered through tunnel",
        )
        log("chat message delivered")

        for who, page in (("browser 1", p1), ("browser 2", p2)):
            errs = await page.eval_json("JSON.stringify(window.__pageErrors || [])")
            assert errs == [], f"{who} reported uncaught page errors: {errs}"
        print("PUBLIC DEPLOYMENT CHECK PASSED ✅")
    finally:
        for b in (b1, b2):
            try:
                if b.cdp:
                    await b.cdp.close()
            except Exception:
                pass
            b.kill()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    target = sys.argv[1] if len(sys.argv) > 1 else (ROOT / "logs" / "public-url.txt").read_text(encoding="ascii").strip()
    asyncio.run(scenario(target))
