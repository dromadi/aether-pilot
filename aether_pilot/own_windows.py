"""Where Aether Pilot's own windows are, so the agent never presses its own buttons.

Settings can switch the safety rules off and Allow approves an action. Both belong to the user.
The app and an MCP server may run at the same time, so each copy also notes its windows in a
small file for the others.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from aether_pilot.audit_log import enforce_private_permissions
from aether_pilot.platform_utils import within

Rect = tuple[int, int, int, int]  # left, top, right, bottom in mouse coordinates

_NOTE_LIFETIME = 3.0  # seconds; a copy that crashed must not block that spot for ever


class OwnWindows:
    """Answers whether a spot on the screen, or the keyboard, belongs to Aether Pilot."""

    def __init__(self, folder: Optional[Path] = None) -> None:
        self._folder = folder
        # Set by the desktop app: asks the UI thread where its windows are at this moment
        self.ask_ui: Optional[Callable[[], concurrent.futures.Future[list[Rect]]]] = None
        self._noted: Optional[list[Rect]] = None

    @property
    def folder(self) -> Path:
        return self._folder or Path.home() / ".aether-pilot" / "windows"

    @property
    def _my_note(self) -> Path:
        return self.folder / f"{os.getpid()}.json"

    async def covers(self, points: list[tuple[int, int]]) -> bool:
        """Whether one of these mouse positions is on a window of Aether Pilot."""
        rects = [rect for copy in self._other_copies().values() for rect in copy]
        if self.ask_ui is not None:
            try:
                rects += await within(asyncio.wrap_future(self.ask_ui()), 2.0)
            except asyncio.TimeoutError:
                return True  # the window does not respond, so nobody could press Stop either
        return any(
            left <= x <= right and top <= y <= bottom
            for x, y in points
            for left, top, right, bottom in rects
        )

    def is_own_process(self, pid: int) -> bool:
        return pid != 0 and (pid == os.getpid() or pid in self._other_copies())

    def _other_copies(self) -> dict[int, list[Rect]]:
        found: dict[int, list[Rect]] = {}
        try:
            notes = list(self.folder.glob("*.json"))
        except OSError:
            return found
        for note in notes:
            try:
                pid = int(note.stem)
                if pid != os.getpid() and time.time() - note.stat().st_mtime < _NOTE_LIFETIME:
                    found[pid] = [
                        (int(a), int(b), int(c), int(d)) for a, b, c, d in json.loads(note.read_text())
                    ]
            except (OSError, ValueError, TypeError):
                continue  # being replaced or removed right now
        return found

    def note(self, rects: list[Rect]) -> None:
        """Tell the other copies where this one's windows are. Call it every second or so."""
        try:
            if not rects:
                self.forget()
            elif rects == self._noted and self._my_note.exists():
                os.utime(self._my_note)
            else:
                self.folder.mkdir(parents=True, exist_ok=True)
                enforce_private_permissions(self.folder, is_dir=True)
                draft = self._my_note.with_suffix(".tmp")
                draft.write_text(json.dumps(rects))
                os.replace(draft, self._my_note)
                self._noted = rects
        except OSError:
            self._noted = None  # try again next time

    def forget(self) -> None:
        self._noted = None
        try:
            self._my_note.unlink(missing_ok=True)
        except OSError:
            pass
