"""Start a built Aether Pilot the way Claude Desktop does and check that it answers."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path


def main(program: str) -> int:
    app = subprocess.Popen(
        [str(Path(program).resolve()), "--mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    watchdog = threading.Timer(90, app.kill)
    watchdog.start()

    def ask(request_id: int, method: str, **params) -> dict:
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        app.stdin.write(json.dumps(request).encode() + b"\n")
        app.stdin.flush()
        reply = json.loads(app.stdout.readline())
        assert reply["id"] == request_id, reply
        return reply["result"]

    try:
        hello = ask(1, "initialize", protocolVersion="2025-11-25", clientInfo={"name": "check"})
        print("Connected to", hello["serverInfo"])
        print("Tools:", [tool["name"] for tool in ask(2, "tools/list")["tools"]])
        look = ask(3, "tools/call", name="look_at_screen", arguments={})
        for item in look["content"]:
            print(item["type"], len(item.get("data", "")), item.get("text", "")[:600])
        if sys.platform == "win32":  # the Linux build machine has no screen
            assert not look["isError"], "could not look at the screen"
        app.stdin.close()
        print("Exit code after disconnecting:", app.wait(timeout=20))
        return app.returncode
    finally:
        watchdog.cancel()
        app.kill()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
