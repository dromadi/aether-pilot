"""PyInstaller entry point for standalone Aether Pilot desktop bundles."""

from __future__ import annotations

import multiprocessing
import sys


def _entry() -> int:
    multiprocessing.freeze_support()
    if sys.stdout is None and len(sys.argv) > 1 and "--mcp" not in sys.argv:
        # A windowed .exe starts without stdout, even in `AetherPilot.exe --doctor > report.txt`
        from aether_pilot.mcp_server import _std_fd

        try:
            sys.stdout = open(_std_fd(1), "w", encoding="utf-8")  # noqa: SIM115
        except OSError:
            pass
    from aether_pilot.__main__ import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_entry())
