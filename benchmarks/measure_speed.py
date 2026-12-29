"""Measure how much time Aether Pilot itself adds to a task. Needs no API key.

    python benchmarks/measure_speed.py            # a real browser and a pretend model
    python benchmarks/measure_speed.py --mouse    # with the real mouse and keyboard

The pretend model thinks and writes at a fixed pace, so two versions of Aether Pilot can be
compared fairly. It says nothing about how clever or fast a real model is.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aether_pilot.agent import AetherAgent, EventKind  # noqa: E402
from aether_pilot.browser_bridge import BrowserCDPBridge  # noqa: E402
from aether_pilot.config import ActionSpeed, AetherConfig  # noqa: E402
from aether_pilot.providers.openai_provider import OpenAIProvider  # noqa: E402

FIELDS = ("Nama", "Kota", "Telepon", "Alamat", "Catatan")
FORM = "<title>Formulir</title><h1>Formulir</h1><form action=/kirim autocomplete=off>{}<button>Simpan</button></form>"
# What a model would see, sent again whenever it changes
REPORT = """<script>let last = ''; setInterval(() => {
  const at = Object.fromEntries([...document.querySelectorAll('input,button,a')].map(e => {
    const r = e.getBoundingClientRect(), k = devicePixelRatio;
    return [e.getAttribute('aria-label') || e.innerText, [
      k * (screenX + (outerWidth - innerWidth) / 2 + r.x + r.width / 2),
      k * (screenY + outerHeight - innerHeight + r.y + r.height / 2)]];
  }));
  const filled = [...document.querySelectorAll('input')].every(e => e.value);
  const now = JSON.stringify({page: document.title, filled, at});
  if (now !== last) fetch('/layar', {method: 'POST', body: last = now});
}, 30)</script>"""
DONE_PAGE = "<title>Terkirim</title><h1>Terkirim</h1><a href=/akhir>Lanjut</a>"


class PretendModel(BaseHTTPRequestHandler):
    """An OpenAI-compatible server plus the web pages of the task."""

    protocol_version = "HTTP/1.1"
    think_seconds = 1.0
    tokens_per_second = 80.0
    page_seconds = 0.3
    submitted: list[str] = []
    screen: dict = {}  # what the browser shows: page title, positions in pixels
    use_mouse = False
    asked = 0

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/favicon.ico":
            self._reply("image/x-icon", b"")
            return
        if self.path.startswith("/kirim"):
            self.submitted.append(self.path)
        time.sleep(self.page_seconds)
        fields = "".join(f"<label>{f}<input name={f} aria-label={f}></label><br>" for f in FIELDS)
        pages = {"/": FORM.format(fields), "/akhir": "<title>Akhir</title><h1>Tugas selesai</h1>"}
        page = pages.get(self.path, DONE_PAGE) + REPORT
        self._reply("text/html; charset=utf-8", page.encode())

    def do_POST(self) -> None:  # noqa: N802
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/layar":
            type(self).screen = request
            self._reply("text/plain", b"ok")
            return
        type(self).asked += 1
        prompt = request["messages"][1]["content"][0]["text"]
        # About four characters per token, as in real models
        text = json.dumps(self.plan(prompt), ensure_ascii=False)
        pieces = [text[i : i + 4] for i in range(0, len(text), 4)]
        time.sleep(self.think_seconds)
        if not request.get("stream"):
            time.sleep(len(pieces) / self.tokens_per_second)
            body = {"choices": [{"message": {"content": text}}]}
            self._reply("application/json", json.dumps(body).encode())
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        started = time.monotonic()
        try:
            for number, piece in enumerate([*pieces, None], start=1):
                event = json.dumps({"choices": [{"delta": {"content": piece}}]}) if piece else "[DONE]"
                data = f"data: {event}\n\n".encode()
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                time.sleep(max(0.0, started + number / self.tokens_per_second - time.monotonic()))
            self.wfile.write(b"0\r\n\r\n")
        except OSError:
            self.close_connection = True  # the agent had read enough

    def _reply(self, kind: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def plan(self, prompt: str) -> dict:
        """Decide like a model that sees the page as it is now."""
        page = self.screen.get("page")
        if not self.use_mouse and page is None:
            url = f"http://127.0.0.1:{self.server.server_address[1]}/"
            actions = [{"type": "browser_navigate", "url": url}]
            thought = "The page is not open yet, so I open it first."
        elif page == "Formulir" and not self.screen["filled"]:
            actions = [a for f in FIELDS for a in self.fill(prompt, f)] + [self.click(prompt, "Simpan")]
            thought = "The form is empty, so I fill in every field and save it."
        elif page == "Terkirim":
            actions, thought = [self.click(prompt, "Lanjut")], "The form was sent. One link goes on."
        elif page == "Akhir":
            actions = [{"type": "done", "summary": "Formulir terkirim."}]
            thought = "The last page is open, so the task is complete."
        else:
            actions = [{"type": "wait", "seconds": 0.5}]
            thought = "The form is filled in, but the next page is not here yet."
        return {"thought": thought, "spoken_reply": "Sebentar, saya kerjakan.", "actions": actions}

    @staticmethod
    def dom_id(prompt: str, label: str) -> int:
        found = re.search(rf'\[dom #(\d+)\] \S+ "{label}"', prompt)
        return int(found.group(1)) if found else 999  # a page that was already gone

    def fill(self, prompt: str, field: str) -> list[dict]:
        text = f"isi {field} contoh"
        if self.use_mouse:
            return [self.click(prompt, field), {"type": "type", "text": text}]
        target = {"dom_id": self.dom_id(prompt, field), "label": field}
        return [{"type": "browser_type", "text": text, **target}]

    def click(self, prompt: str, label: str) -> dict:
        if not self.use_mouse:
            return {"type": "browser_click", "dom_id": self.dom_id(prompt, label), "label": label}
        width, height = map(int, re.search(r"SCREEN RESOLUTION: (\d+)x(\d+)", prompt).groups())
        x, y = self.screen["at"][label]
        return {
            "type": "click",
            "x": round(x / width * 1000),
            "y": round(y / height * 1000),
            "label": label,
        }


async def run_once(port: int, cdp_port: int, speed: str) -> tuple[float, float, int, bool]:
    """Return (seconds, seconds until the first action, model calls, success)."""
    config = AetherConfig(
        cdp_port=cdp_port,
        action_speed=ActionSpeed(speed),
        enable_audit_log=False,
        enable_accessibility_tree=False,
        enable_ocr_context=False,
        confirm_risky_actions=False,
        enable_browser_bridge=not PretendModel.use_mouse,
    )
    acted: list[float] = []

    def on_event(event) -> None:
        if event.kind == EventKind.ACTION:
            acted.append(time.monotonic())

    provider = OpenAIProvider("none", "pretend", base_url=f"http://127.0.0.1:{port}/v1")
    agent = AetherAgent(config, provider=provider, on_event=on_event)
    PretendModel.submitted, PretendModel.asked, PretendModel.screen = [], 0, {}
    page = f"http://127.0.0.1:{port}/" if PretendModel.use_mouse else "about:blank"
    await agent.browser_bridge.navigate(page)
    if PretendModel.use_mouse:
        await asyncio.sleep(1.5)
    started = time.monotonic()
    await agent.run("Isi formulir lalu simpan.")
    seconds = time.monotonic() - started
    if getattr(agent, "timings", None):
        print("   ", {part: round(value, 2) for part, value in agent.timings.items()})
    await provider.aclose()
    sent = PretendModel.submitted
    ok = len(sent) == 1 and all(f"{f}=isi+{f}+contoh" in sent[0] for f in FIELDS)
    return seconds, acted[0] - started, PretendModel.asked, ok


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--speed", default="balanced", choices=[s.value for s in ActionSpeed])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--cdp-port", type=int, default=9555)
    parser.add_argument("--mouse", action="store_true")
    options = parser.parse_args()

    PretendModel.use_mouse = options.mouse
    server = ThreadingHTTPServer(("127.0.0.1", 0), PretendModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    results = []
    for _ in range(options.repeat):
        result = await run_once(server.server_address[1], options.cdp_port, options.speed)
        results.append(result)
        seconds, first, asked, ok = result
        print(f"{seconds:.2f} s, first action after {first:.2f} s, {asked} model calls, success: {ok}")
    totals = [r[0] for r in results]
    print(f"Median: {statistics.median(totals):.2f} s ({options.speed})")
    bridge = BrowserCDPBridge(port=options.cdp_port)
    page = await bridge.probe_active_page_ws()
    if page:
        await bridge._cdp_call(page, "Browser.close", {})
    server.shutdown()
    return 0 if all(r[3] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
