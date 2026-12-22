#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Real-browser end-to-end test for Voice Room using headless Edge/Chrome.

It starts the signaling server in-process, launches two isolated headless
browser profiles with fake microphone devices, joins both to the same room and
verifies that:

  * both peers reach WebRTC connectionState "connected",
  * audio RTP packets actually flow in both directions (getStats),
  * the speaking indicator lights up from the real microphone signal,
  * text chat, mute, deafen, host-mute and leaving all work end to end.

Run from the voice-room directory:
    python tests/e2e_browser.py            (skips cleanly if no browser found)
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import server  # noqa: E402
from test_signaling import WSClient  # noqa: E402

BROWSER_CANDIDATES = [
    os.environ.get("VOICE_ROOM_BROWSER", ""),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_browser() -> str | None:
    for candidate in BROWSER_CANDIDATES:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class CDP:
    """Minimal Chrome DevTools Protocol client (Page + Runtime)."""

    def __init__(self, ws: WSClient):
        self.ws = ws
        self._id = 0

    @classmethod
    async def attach(cls, port: int) -> "CDP":
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            raise RuntimeError("no page target in headless browser")
        url = page["webSocketDebuggerUrl"]
        ws_path = "/" + url.split("/", 3)[3]
        ws = await WSClient.connect(port, path=ws_path)
        client = cls(ws)
        await client.call("Page.enable")
        await client.call("Runtime.enable")
        return client

    async def call(self, method: str, params: dict | None = None, timeout: float = 15.0):
        self._id += 1
        msg_id = self._id
        await self.ws.send_json({"id": msg_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            msg = await self.ws.recv_json(remaining)
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                return msg.get("result", {})

    async def evaluate(self, script: str, await_promise: bool = True):
        result = await self.call(
            "Runtime.evaluate",
            {"expression": script, "awaitPromise": await_promise, "returnByValue": True},
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text")
            raise RuntimeError(f"page script threw: {text}\n--- script ---\n{script[:600]}")
        return result.get("result", {}).get("value")

    async def eval_json(self, script: str):
        value = await self.evaluate(script)
        if value is None:
            return None
        if isinstance(value, str):
            return json.loads(value)
        return value

    async def goto(self, url: str, timeout: float = 15.0) -> None:
        await self.call(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": (
                    "window.__pageErrors = [];"
                    "window.addEventListener('error', (e) => window.__pageErrors.push('error: ' + (e.message || e.type)));"
                    "window.addEventListener('unhandledrejection', (e) => window.__pageErrors.push('rejection: ' + String(e.reason)));"
                )
            },
        )
        await self.call("Page.navigate", {"url": url})
        await self.wait("document.readyState === 'complete' && !!window.__voiceRoom", timeout=timeout)

    async def wait(self, condition_js: str, timeout: float = 15.0, label: str | None = None):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                value = await self.evaluate(condition_js)
                if value:
                    return value
            except Exception as exc:  # navigation in progress etc.
                last_error = exc
            await asyncio.sleep(0.12)
        raise AssertionError(f"timeout waiting for: {label or condition_js} ({last_error or 'condition stayed falsy'})")

    async def close(self) -> None:
        await self.ws.close()


class Browser:
    def __init__(self, exe: str, port: int, profile: str, proc: subprocess.Popen):
        self.exe = exe
        self.port = port
        self.profile = profile
        self.proc = proc
        self.cdp: CDP | None = None

    @classmethod
    async def launch(cls, exe: str) -> "Browser":
        port = free_port()
        profile = tempfile.mkdtemp(prefix="voice-room-e2e-")
        args = [
            exe,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--window-size=1280,860",
            *os.environ.get("VOICE_ROOM_EDGE_ARGS", "").split(),
            "about:blank",
        ]
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        browser = cls(exe, port, profile, proc)
        deadline = time.monotonic() + 20
        last = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"browser exited early with code {proc.returncode}")
            try:
                browser.cdp = await CDP.attach(port)
                break
            except Exception as exc:
                last = exc
                await asyncio.sleep(0.25)
        if browser.cdp is None:
            browser.kill()
            raise RuntimeError(f"could not attach to browser on port {port}: {last}")
        return browser

    def kill(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass
        shutil.rmtree(self.profile, ignore_errors=True)


# ---------------------------------------------------------------------------
# Page-side helpers (evaluated in the browser)
# ---------------------------------------------------------------------------

HELPERS = r"""
window.__t = {
  q: (s) => document.querySelector(s),
  setValue(el, v) {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    setter.call(el, v);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  },
  join(name, room) {
    this.setValue(this.q('#input-name'), name);
    this.setValue(this.q('#input-room'), room);
    this.q('#btn-join').click();
    return true;
  },
  peer() { return Array.from(window.__voiceRoom.state.peers.values())[0] || null; },
  card(name) {
    return Array.from(document.querySelectorAll('.p-card')).find((c) => c.querySelector('.p-name').textContent === name) || null;
  },
  tags(name) {
    const c = this.card(name);
    return c ? Array.from(c.querySelectorAll('.tag')).map((t) => t.textContent) : null;
  },
  chat(text) {
    this.setValue(this.q('#chat-input'), text);
    this.q('#chat-form').requestSubmit();
    return true;
  },
  key(code) {
    document.dispatchEvent(new KeyboardEvent('keydown', { code, key: code.replace('Key', '').toLowerCase(), bubbles: true }));
    return true;
  },
  hostAction(name, act) {
    const c = this.card(name);
    if (!c) return false;
    const b = c.querySelector(`button[data-act="${act}"]`);
    if (!b) return false;
    b.click();
    return true;
  },
};
true
"""

STATS_JS = r"""
(async () => {
  const p = window.__t.peer();
  if (!p || !p.pc) return 'null';
  const stats = await p.pc.getStats();
  let inbound = null, outbound = null, pair = null;
  stats.forEach((r) => {
    if (r.type === 'inbound-rtp' && r.kind === 'audio') {
      inbound = { bytes: r.bytesReceived || 0, packets: r.packetsReceived || 0, energy: r.totalAudioEnergy || 0, level: r.audioLevel || 0 };
    }
    if (r.type === 'outbound-rtp' && r.kind === 'audio') {
      outbound = { bytes: r.bytesSent || 0, packets: r.packetsSent || 0 };
    }
    if (r.type === 'candidate-pair' && r.nominated && r.state === 'succeeded') {
      pair = { local: r.localCandidateId, remote: r.remoteCandidateId, rtt: r.currentRoundTripTime };
    }
  });
  const track = p.stream ? p.stream.getAudioTracks()[0] : null;
  return JSON.stringify({
    conn: p.pc.connectionState,
    ice: p.pc.iceConnectionState,
    signaling: p.pc.signalingState,
    inbound, outbound, pair,
    remoteTrackState: track ? track.readyState : null,
    remoteTrackMuted: track ? track.muted : null,
    hasAudioEl: !!p.audioEl,
    audioPaused: p.audioEl ? p.audioEl.paused : null,
    audioCurrentTime: p.audioEl ? p.audioEl.currentTime : null,
    smooth: p.smooth,
    speaking: p.speaking,
  });
})()
"""


def log(step: str) -> None:
    print(f"  [{time.strftime('%H:%M:%S')}] {step}", flush=True)


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------


async def scenario(port: int) -> None:
    edge = find_browser()
    if not edge:
        print("SKIP: no Chromium-based browser found for the end-to-end test.")
        return
    print(f"Using browser: {edge}")

    args = server.parse_args(["--quiet", "--port", "0"])
    settings = server.Settings(args)
    hub = server.Hub(settings)
    tcp = await asyncio.start_server(hub.handle_client, "127.0.0.1", 0)
    app_port = tcp.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{app_port}"
    room = "e2e-room"

    b1 = await Browser.launch(edge)
    b2 = await Browser.launch(edge)
    try:
        p1, p2 = b1.cdp, b2.cdp
        log("browsers launched, opening the app")
        await asyncio.gather(p1.goto(f"{base}/?room={room}"), p2.goto(f"{base}/?room={room}"))
        await asyncio.gather(p1.evaluate(HELPERS), p2.evaluate(HELPERS))

        # --- join -----------------------------------------------------------
        log("Ali joins with the fake microphone")
        await p1.evaluate("window.__t.join('Ali', 'e2e-room')")
        await p1.wait("window.__voiceRoom.state.phase === 'call'", label="Ali in call view")
        a1 = await p1.eval_json("JSON.stringify({ id: window.__voiceRoom.state.myId, hasTrack: !!window.__voiceRoom.state.localTrack, host: window.__voiceRoom.state.hostId === window.__voiceRoom.state.myId, micClass: document.getElementById('btn-mic').className, title: document.title })")
        assert a1["hasTrack"], "Ali should have a local microphone track (fake device)"
        assert a1["host"], "first joiner must be host"
        assert "off" not in a1["micClass"], f"mic button should look active: {a1['micClass']}"

        log("Sara joins with the fake microphone")
        await p2.evaluate("window.__t.join('Sara', 'e2e-room')")
        await p2.wait("window.__voiceRoom.state.phase === 'call'", label="Sara in call view")
        a2 = await p2.eval_json("JSON.stringify({ id: window.__voiceRoom.state.myId, hasTrack: !!window.__voiceRoom.state.localTrack, host: window.__voiceRoom.state.hostId === window.__voiceRoom.state.myId })")
        assert a2["hasTrack"], "Sara should have a local microphone track"
        assert not a2["host"], "second joiner must not be host"
        assert a1["id"] != a2["id"]

        # --- WebRTC connectivity + media flow --------------------------------
        log("waiting for both WebRTC connections to reach 'connected'")
        await asyncio.gather(
            p1.wait("window.__t.peer() && window.__t.peer().pc.connectionState === 'connected'", timeout=25, label="Ali pc connected"),
            p2.wait("window.__t.peer() && window.__t.peer().pc.connectionState === 'connected'", timeout=25, label="Sara pc connected"),
        )
        s1 = await p1.eval_json(STATS_JS)
        s2 = await p2.eval_json(STATS_JS)
        print("   Ali stats :", json.dumps(s1, ensure_ascii=False))
        print("   Sara stats:", json.dumps(s2, ensure_ascii=False))
        for who, s in (("Ali", s1), ("Sara", s2)):
            assert s["inbound"] and s["inbound"]["bytes"] > 0, f"{who}: no inbound audio bytes"
            assert s["inbound"]["packets"] > 0, f"{who}: no inbound audio packets"
            assert s["outbound"] and s["outbound"]["bytes"] > 0, f"{who}: no outbound audio bytes"
            assert s["remoteTrackState"] == "live", f"{who}: remote track not live ({s['remoteTrackState']})"
            assert s["remoteTrackMuted"] is False, f"{who}: remote track still muted"
            assert s["hasAudioEl"] and s["audioPaused"] is False, f"{who}: remote audio element is not playing"

        # re-check after a moment to make sure counters keep growing (real flow)
        await asyncio.sleep(1.5)
        s1b = await p1.eval_json(STATS_JS)
        s2b = await p2.eval_json(STATS_JS)
        assert s1b["inbound"]["bytes"] > s1["inbound"]["bytes"], "Ali's inbound audio is not growing"
        assert s2b["inbound"]["bytes"] > s2["inbound"]["bytes"], "Sara's inbound audio is not growing"

        # only one audio m-line each (no duplicate transceivers)
        ml = await p1.eval_json("JSON.stringify({ local: (window.__t.peer().pc.localDescription.sdp.match(/m=audio/g) || []).length, remote: (window.__t.peer().pc.remoteDescription.sdp.match(/m=audio/g) || []).length })")
        assert ml == {"local": 1, "remote": 1}, f"unexpected m-line count: {ml}"

        # --- speaking indicator from real audio levels -----------------------
        log("checking speaking indicators driven by the fake microphone")
        await asyncio.gather(
            p1.wait("document.querySelectorAll('.p-card.speaking').length >= 1 && window.__voiceRoom.state.localLevel > 0.01", timeout=10, label="Ali sees speaking"),
            p2.wait("document.querySelectorAll('.p-card.speaking').length >= 1", timeout=10, label="Sara sees speaking"),
        )
        lvl1 = await p1.eval_json("JSON.stringify({ local: window.__voiceRoom.state.localLevel, remoteSmooth: window.__t.peer().smooth, peerAnalyser: !!window.__t.peer().analyser })")
        lvl2 = await p2.eval_json("JSON.stringify({ local: window.__voiceRoom.state.localLevel, peerAnalyser: !!window.__t.peer().analyser })")
        print("   levels:", lvl1, lvl2)
        assert lvl1["peerAnalyser"] and lvl2["peerAnalyser"], "remote analyser must be attached"

        # --- text chat -------------------------------------------------------
        log("sending chat messages both ways")
        await p2.evaluate("window.__t.chat('سلام علی! صدا میاد؟')")
        await p1.wait("Array.from(document.querySelectorAll('.chat-messages .msg-text')).some((n) => n.textContent === 'سلام علی! صدا میاد؟')", timeout=5, label="Ali receives chat")
        await p1.evaluate("window.__t.chat('سلام سارا، واضح و بلند!')")
        await p2.wait("Array.from(document.querySelectorAll('.chat-messages .msg-text')).some((n) => n.textContent === 'سلام سارا، واضح و بلند!')", timeout=5, label="Sara receives chat")
        own1 = await p1.evaluate("document.querySelectorAll('.chat-messages .msg.own').length")
        assert own1 == 1, f"Ali should have exactly one own message bubble, got {own1}"
        names = await p2.evaluate("JSON.stringify(Array.from(document.querySelectorAll('.msg-meta .msg-name')).map((n) => n.textContent))")
        assert "شما" in json.loads(names), f"Sara should see her message marked as 'شما': {names}"

        # --- mute ------------------------------------------------------------
        log("Sara mutes her microphone")
        u0 = (await p2.eval_json(STATS_JS))["outbound"]["bytes"]
        await asyncio.sleep(1.2)
        active_rate = (await p2.eval_json(STATS_JS))["outbound"]["bytes"] - u0
        await p2.evaluate("window.__t.key('KeyM')")
        await p2.wait("window.__voiceRoom.state.micMuted === true && window.__voiceRoom.state.localTrack.enabled === false", timeout=3, label="Sara mic muted locally")
        await p1.wait("window.__t.tags('Sara') && window.__t.tags('Sara').includes('بی‌صدا')", timeout=4, label="Ali sees Sara muted")
        muted_stats = await p2.eval_json(STATS_JS)
        tx0 = muted_stats["outbound"]["bytes"]
        await asyncio.sleep(1.2)
        tx1 = (await p2.eval_json(STATS_JS))["outbound"]["bytes"]
        muted_rate = tx1 - tx0
        print(f"   Sara outbound bytes: {active_rate} B/1.2s live vs {muted_rate} B/1.2s muted")
        # a disabled track still emits sparse silence packets, but far fewer bytes
        assert muted_rate * 3 < active_rate, f"muted mic still sends real audio ({active_rate} -> {muted_rate} bytes/1.2s)"
        await p2.evaluate("window.__t.key('KeyM')")
        await p2.wait("window.__voiceRoom.state.micMuted === false && window.__voiceRoom.state.localTrack.enabled === true", timeout=3, label="Sara mic unmuted")
        await p1.wait("window.__t.tags('Sara') && !window.__t.tags('Sara').includes('بی‌صدا')", timeout=4, label="Ali sees Sara unmuted")

        # --- deafen ----------------------------------------------------------
        log("Sara deafens the room")
        await p2.evaluate("window.__t.key('KeyD')")
        await p2.wait("window.__voiceRoom.state.deafened === true && window.__t.peer().audioEl.muted === true", timeout=3, label="Sara deafened")
        await p1.wait("window.__t.tags('Sara') && window.__t.tags('Sara').includes('ناشنوا')", timeout=4, label="Ali sees Sara deafened")
        await p2.evaluate("window.__t.key('KeyD')")
        await p2.wait("window.__voiceRoom.state.deafened === false && window.__t.peer().audioEl.muted === false", timeout=3, label="Sara undeafened")

        # --- host moderation -------------------------------------------------
        log("Ali (host) force-mutes Sara, then lifts it")
        acted = await p1.evaluate("window.__t.hostAction('Sara', 'mute')")
        assert acted, "host mute button should exist for Ali"
        await p2.wait("window.__voiceRoom.state.forcedMute === true && window.__voiceRoom.state.localTrack.enabled === false && true", timeout=4, label="Sara force-muted")
        note_visible = await p2.evaluate("!document.getElementById('forced-mute-note').hidden")
        assert note_visible, "forced-mute note should be visible for Sara"
        await p1.wait("window.__t.tags('Sara') && window.__t.tags('Sara').includes('بی‌صدا توسط میزبان')", timeout=4, label="Ali sees server-mute tag")
        # Sara cannot unmute herself while the host holds the mute
        await p2.evaluate("window.__t.key('KeyM')")
        await asyncio.sleep(0.3)
        still = await p2.evaluate("window.__voiceRoom.state.forcedMute === true && window.__voiceRoom.state.localTrack.enabled === false")
        assert still, "Sara must not be able to unmute herself while host-muted"
        acted = await p1.evaluate("window.__t.hostAction('Sara', 'mute')")  # toggles to unmute
        assert acted, "host unmute button should exist"
        await p2.wait("window.__voiceRoom.state.forcedMute === false && document.getElementById('forced-mute-note').hidden === true", timeout=4, label="Sara unmuted by host")
        await p2.wait("window.__voiceRoom.state.localTrack.enabled === true", timeout=3, label="Sara track live again")

        # --- kick ------------------------------------------------------------
        log("Ali kicks Sara")
        acted = await p1.evaluate("window.__t.hostAction('Sara', 'kick')")
        assert acted, "host kick button should exist"
        await p2.wait("window.__voiceRoom.state.phase === 'lobby' && document.getElementById('view-call').hidden === true", timeout=6, label="Sara back in lobby")
        kick_msg = await p2.evaluate("document.getElementById('lobby-error').textContent")
        assert "اخراج" in kick_msg, f"expected kick message in lobby, got: {kick_msg!r}"
        await p1.wait("window.__voiceRoom.state.peers.size === 0 && document.querySelectorAll('.p-card').length === 1", timeout=5, label="Ali alone again")
        gone = await p1.eval_json("JSON.stringify({ tabs: Array.from(document.querySelectorAll('.p-card .tag')).map((t) => t.textContent) })")
        print("   Ali tags after kick:", gone)

        # --- rejoin + host handover + resume on reconnect ---------------------
        log("Sara rejoins; Ali leaves; Sara becomes host")
        await p2.evaluate("window.__t.join('Sara', 'e2e-room')")
        await p2.wait("window.__voiceRoom.state.phase === 'call' && window.__voiceRoom.state.peers.size === 1", timeout=8, label="Sara rejoined")
        await p1.wait("window.__voiceRoom.state.peers.size === 1 && document.querySelectorAll('.p-card').length === 2", timeout=6, label="Ali sees Sara again")
        await asyncio.gather(
            p1.wait("window.__t.peer().pc.connectionState === 'connected'", timeout=25, label="reconnected pc (Ali)"),
            p2.wait("window.__t.peer().pc.connectionState === 'connected'", timeout=25, label="reconnected pc (Sara)"),
        )
        await asyncio.sleep(1.2)
        s2c = await p2.eval_json(STATS_JS)
        assert s2c["inbound"]["bytes"] > 0 and s2c["outbound"]["bytes"] > 0, "audio should flow again after rejoin"

        await p1.evaluate("document.getElementById('btn-leave').click()")
        await p2.wait("window.__voiceRoom.state.hostId === window.__voiceRoom.state.myId", timeout=6, label="Sara becomes host")
        tags_sara = await p2.eval_json("JSON.stringify(window.__t.tags('Sara'))")
        assert "میزبان" in tags_sara, f"Sara should now be host: {tags_sara}"
        host_note = await p2.evaluate("Array.from(document.querySelectorAll('.toast')).map((t) => t.textContent).join('|')")
        assert "میزبان" in host_note, f"expected a host-change toast for Sara, got: {host_note!r}"

        # --- server restart -> automatic reconnect (resume) --------------------
        log("restarting the signaling server to test automatic reconnect")
        # kick every live socket so clients notice the outage, then stop listening
        for room_obj in list(hub.rooms.values()):
            for peer in list(room_obj.peers.values()):
                await peer.ws.close(1001, "server restart")
        tcp.close()
        try:
            await asyncio.wait_for(tcp.wait_closed(), 5)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(0.4)
        await p2.wait("window.__voiceRoom.state.phase === 'reconnecting' && !document.getElementById('reconnect-banner').hidden", timeout=5, label="Sara sees reconnect banner")

        # bring the server back on the same port
        tcp = await asyncio.start_server(hub.handle_client, "127.0.0.1", app_port)
        await p2.wait("window.__voiceRoom.state.phase === 'call' && window.__voiceRoom.state.hostId === window.__voiceRoom.state.myId && document.getElementById('reconnect-banner').hidden", timeout=15, label="Sara reconnected as host")
        after = await p2.eval_json("JSON.stringify({ me: window.__voiceRoom.state.myName, peers: window.__voiceRoom.state.peers.size, cards: document.querySelectorAll('.p-card').length, host: window.__voiceRoom.state.hostId === window.__voiceRoom.state.myId })")
        print("   after reconnect:", after)
        assert after == {"me": "Sara", "peers": 0, "cards": 1, "host": True}, f"unexpected state after reconnect: {after}"

        # --- browser console must be clean -------------------------------------
        for who, page in (("Ali", p1), ("Sara", p2)):
            errs = await page.eval_json("JSON.stringify(window.__pageErrors || [])")
            assert errs == [], f"{who} page reported uncaught errors: {errs}"
        print("ALL END-TO-END CHECKS PASSED ✅")
    finally:
        for b in (b1, b2):
            try:
                if b.cdp:
                    await b.cdp.close()
            except Exception:
                pass
            b.kill()
        tcp.close()
        try:
            await asyncio.wait_for(tcp.wait_closed(), 5)
        except Exception:
            pass
        await hub.stop()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    asyncio.run(scenario(free_port()))
