"""PyInstaller entry point for standalone Aether Pilot desktop bundles."""

from __future__ import annotations

import multiprocessing


def _entry() -> int:
    multiprocessing.freeze_support()
    from aether_pilot.__main__ import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_entry())
