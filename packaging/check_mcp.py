"""Use a built Aether Pilot the way Claude Desktop does, and check what really happened.

The app opens a page of ours, fills it in through the browser connection, and again with the
real mouse and keyboard. The page itself reports what arrived.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = """<!doctype html><title>Aether check</title>
<style>input,button{display:block;width:400px;height:70px;margin:10px;font-size:24px}</style>
<input aria-label=Nama autocomplete=off><button onclick="send('result', field.value)">Lanjut</button>
<script>
const field = document.querySelector('input'), button = document.querySelector('button');
const send = (what, value) => fetch('/' + what, {method: 'POST', body: JSON.stringify(value)});
const middle = e => {
  const r = e.getBoundingClientRect();
  return [(screenX + (outerWidth - innerWidth) / 2 + r.x + r.width / 2) / screen.width * 1000,
          (screenY + outerHeight - innerHeight + r.y + r.height / 2) / screen.height * 1000];
};
let last = '';
setInterval(() => {
  const now = JSON.stringify([middle(field), middle(button)]);
  if (now !== last) send('positions', JSON.parse(last = now));
}, 100);
</script>"""


class Page(BaseHTTPRequestHandler):
    reports: dict = {}

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        self._reply(PAGE.encode())

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.reports[self.path[1:]] = json.loads(body)
        self._reply(b"")

    def _reply(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def expect_result(text: str) -> None:
    deadline = time.monotonic() + 5
    while Page.reports.get("result") != text:
        assert time.monotonic() < deadline, f"the page received {Page.reports}, not {text!r}"
        time.sleep(0.05)
    print("  the page received", repr(text))


def main(program: str) -> int:
    site = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    app = subprocess.Popen(
        [str(Path(program).resolve()), "--mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    watchdog = threading.Timer(180, app.kill)
    watchdog.start()
    request_id = 0

    def ask(method: str, **params) -> dict:
        nonlocal request_id
        request_id += 1
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        app.stdin.write(json.dumps(request).encode() + b"\n")
        app.stdin.flush()
        reply = json.loads(app.stdout.readline())
        assert reply["id"] == request_id, reply
        return reply["result"]

    def call(tool: str, *actions: dict) -> str:
        started = time.monotonic()
        result = ask("tools/call", name=tool, arguments={"actions": actions} if actions else {})
        text = "\n".join(item.get("text", "") for item in result["content"])
        print(f"{tool} {[a['type'] for a in actions]}: {time.monotonic() - started:.2f} s")
        assert not result["isError"], text
        assert any(item["type"] == "image" for item in result["content"]), "no screenshot"
        return text

    try:
        hello = ask("initialize", protocolVersion="2025-11-25", clientInfo={"name": "check"})
        print("Connected to", hello["serverInfo"])
        print("Tools:", [tool["name"] for tool in ask("tools/list")["tools"]])
        call("look_at_screen")

        url = f"http://127.0.0.1:{site.server_address[1]}/"
        text = call("use_computer", {"type": "browser_navigate", "url": url})
        ids = {name: int(n) for n, name in re.findall(r'\[dom #(\d+)\] \S+ "([^"]*)"', text)}
        assert {"Nama", "Lanjut"} <= set(ids), text[:1500]
        call(
            "use_computer",
            {"type": "browser_type", "dom_id": ids["Nama"], "text": "lewat browser", "label": "Nama"},
            {"type": "browser_click", "dom_id": ids["Lanjut"], "label": "Lanjut"},
        )
        expect_result("lewat browser")

        time.sleep(1)  # the browser may still show a message bar that moves the page
        field, button = (
            {"x": round(x), "y": round(y)} for x, y in Page.reports["positions"]
        )
        print("Positions:", field, button)
        call(
            "use_computer",
            {"type": "double_click", **field, "label": "Nama"},
            {"type": "hotkey", "keys": ["ctrl", "a"]},
            {"type": "type", "text": "lewat mouse 123"},
            {"type": "click", **button, "label": "Lanjut"},
        )
        expect_result("lewat mouse 123")

        app.stdin.close()
        print("Exit code after disconnecting:", app.wait(timeout=20))
        return app.returncode
    finally:
        watchdog.cancel()
        app.kill()
        site.shutdown()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
