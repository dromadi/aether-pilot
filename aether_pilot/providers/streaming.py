"""Use a model's plan while it is still being written."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from aether_pilot.actions import AgentPlan, parse_action

_DECODER = json.JSONDecoder()
_SPACE = " \t\r\n"


class PlanReader:
    """Finds complete actions in a JSON plan of which only the beginning has arrived.

    It reads strictly from the first brace. On anything unusual it stops looking ahead, and
    `finish` reads the whole answer with the lenient parser instead.
    """

    def __init__(self) -> None:
        self.text = ""
        self.fields: dict[str, Any] = {}  # finished values other than "actions"
        self._pos = 0
        self._state = "start"
        self._key = ""
        self._raw: list[dict[str, Any]] = []

    def feed(self, text: str) -> list[dict[str, Any]]:
        """Add text and return the actions it completed."""
        self.text += text
        known = len(self._raw)
        while self._advance():
            pass
        return self._raw[known:]

    def finish(self, whole: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the actions that `feed` did not, given the fully parsed answer."""
        actions = [item for item in whole.get("actions") or [] if isinstance(item, dict)]
        if actions[: len(self._raw)] != self._raw:
            raise ValueError("The answer contains more than one plan.")
        return actions[len(self._raw) :]

    def _next(self) -> str:
        """The next character that is not whitespace, or "" when it has not arrived."""
        while self._pos < len(self.text) and self.text[self._pos] in _SPACE:
            self._pos += 1
        return self.text[self._pos : self._pos + 1]

    def _value(self) -> tuple[bool, Any]:
        """Read one JSON value if all of it is here."""
        try:
            value, end = _DECODER.raw_decode(self.text, self._pos)
        except json.JSONDecodeError:
            return False, None
        if not isinstance(value, (dict, list, str)) and end == len(self.text):
            return False, None  # "12" may still become "123"
        self._pos = end
        return True, value

    def _advance(self) -> bool:
        """Take one step; False when more text is needed or the format is unusual."""
        state = self._state
        if state == "start":
            brace = self.text.find("{", self._pos)
            self._pos = len(self.text) if brace < 0 else brace + 1
            if brace >= 0:
                self._state = "key"
            return brace >= 0
        char = self._next()
        if not char or state == "end":
            return False
        if state in ("key", "action") and char == ",":
            self._pos += 1
            return True
        if state == "key" and char == '"':
            complete, self._key = self._value()
            self._state = "colon" if complete else "key"
            return complete
        if state == "colon" and char == ":":
            self._pos += 1
            self._state = "value"
            return True
        if state == "value":
            if self._key == "actions" and char == "[":
                self._pos += 1
                self._state = "action"
                return True
            complete, value = self._value()
            if complete:
                self.fields[self._key] = value
                self._state = "key"
            return complete
        if state == "action" and char == "{":
            complete, value = self._value()
            if complete:
                self._raw.append(value)
            return complete
        if state == "action" and char == "]":
            self._pos += 1
            self._state = "key"
            return True
        self._state = "end"
        return False


class PlanStream:
    """An `AgentPlan` that fills up while the model writes it.

    `produce` runs in the background, so a slow action never makes the connection time out.
    """

    def __init__(self, produce: Callable[[PlanStream], Awaitable[None]]) -> None:
        self.plan = AgentPlan()
        self.error: Optional[Exception] = None  # why the plan ends early, if it does
        self._news = asyncio.Event()
        self._task = asyncio.create_task(self._run(produce))

    async def _run(self, produce: Callable[[PlanStream], Awaitable[None]]) -> None:
        try:
            await produce(self)
        except Exception as exc:
            self.error = exc
        finally:
            self._news.set()

    @property
    def complete(self) -> bool:
        return self._task.done()

    def describe(self, fields: dict[str, Any]) -> None:
        self.plan.thought = str(fields.get("thought") or self.plan.thought)
        self.plan.spoken_reply = str(fields.get("spoken_reply") or self.plan.spoken_reply)

    def add(self, raw_actions: list[dict[str, Any]]) -> None:
        for raw in raw_actions:
            self.plan.actions.append(parse_action(raw))
            self._news.set()

    async def has(self, index: int) -> bool:
        """Wait until action number `index` is there; False if the plan ends before it."""
        while len(self.plan.actions) <= index and not self._task.done():
            self._news.clear()
            news = asyncio.create_task(self._news.wait())
            try:
                await asyncio.wait({news, self._task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                news.cancel()
        return len(self.plan.actions) > index

    async def finished(self) -> None:
        await asyncio.wait({self._task})

    async def aclose(self) -> None:
        """Stop the model if it is still writing."""
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
