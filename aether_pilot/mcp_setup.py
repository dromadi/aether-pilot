"""Adds Aether Pilot to the MCP server lists of Claude Desktop, ChatGPT / Codex and Antigravity."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

from aether_pilot.mcp_server import ACT_TOOL, LOOK_TOOL
from aether_pilot.platform_utils import is_frozen_app

SERVER_NAME = "aether-pilot"


class SetupError(RuntimeError):
    """Raised with an explanation the user can act on."""


def server_command() -> tuple[str, list[str]]:
    """The command that starts this installation as an MCP server."""
    if os.getenv("APPIMAGE"):  # sys.executable is a temporary mount there
        return os.environ["APPIMAGE"], ["--mcp"]
    if is_frozen_app():
        return sys.executable, ["--mcp"]
    # The client starts this in the folder the user opened there. Python would import modules
    # from it first, so a downloaded project with its own "json.py" could run code.
    if sys.version_info >= (3, 11):
        return sys.executable, ["-P", "-m", "aether_pilot", "--mcp"]
    start = (
        "import sys; sys.path[:] = filter(None, sys.path); "
        "from aether_pilot.__main__ import main; sys.exit(main())"
    )
    return sys.executable, ["-c", start, "--mcp"]


def claude_config_paths() -> list[Path]:
    """Config files of the Claude Desktop installations found on this computer."""
    if sys.platform == "win32":
        folders = [Path(os.getenv("APPDATA", str(Path.home() / "AppData/Roaming"))) / "Claude"]
        # The Microsoft Store style package reads its own private copy of that folder
        packages = Path(os.getenv("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "Packages"
        folders += sorted(packages.glob("Claude_*/LocalCache/Roaming/Claude"))
    elif sys.platform == "darwin":
        folders = [Path.home() / "Library/Application Support/Claude"]
    else:
        folders = [Path(os.getenv("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "Claude"]
    return [folder / "claude_desktop_config.json" for folder in folders if folder.is_dir()]


def codex_config_path() -> Path:
    """Shared by the ChatGPT desktop app and the Codex tools."""
    return Path(os.getenv("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"


def antigravity_config_path() -> Optional[Path]:
    """Shared by the Antigravity app, IDE and CLI; None if none of them was ever opened."""
    root = Path.home() / ".gemini"  # Gemini CLI uses this folder too, so look inside it
    if any((root / name).is_dir() for name in ("config", "antigravity", "antigravity-cli")):
        return root / "config" / "mcp_config.json"
    return None


def _replace(path: Path, text: str) -> None:
    """Write atomically, keeping a copy of what was there before the first change."""
    path = path.resolve()  # keep a symlinked config a symlink
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name(path.name + ".before-aether")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".aether-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _add_to_json(paths: list[Path], **defaults: Any) -> list[Path]:
    """Add our entry to `mcpServers`, keeping what the user set in it (such as disabled tools)."""
    command, args = server_command()
    updates = []
    for path in paths:
        raw = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        try:
            data = json.loads(raw) if raw.strip() else {}
            servers = data.setdefault("mcpServers", {})
            entry = {**defaults, **servers.get(SERVER_NAME, {}), "command": command, "args": args}
            entry.pop("disabled", None)  # pressing Connect means that it should work
            servers[SERVER_NAME] = entry
        except (ValueError, AttributeError, TypeError) as exc:
            raise SetupError(f"{path} is not valid, so it was left unchanged: {exc}") from exc
        updates.append((path, json.dumps(data, indent=2, ensure_ascii=False) + "\n"))
    for path, text in updates:
        _replace(path, text)
    return paths


def connect_claude() -> list[Path]:
    paths = claude_config_paths()
    if not paths:
        raise SetupError("Claude Desktop was not found. Install it and open it once, then try again.")
    return _add_to_json(paths)


def connect_antigravity() -> list[Path]:
    path = antigravity_config_path()
    if path is None:
        raise SetupError("Antigravity was not found. Install it and open it once, then try again.")
    # Otherwise its model has to find and read the tools' descriptions before it can use them
    ready = {tool: {"eager": True} for tool in (LOOK_TOOL, ACT_TOOL)}
    return _add_to_json([path], tools=ready)


# Our own table as written below. Subtables (e.g. the user's approval settings) are kept.
_CODEX_BLOCK = re.compile(
    rf'^\[mcp_servers\.(?:{SERVER_NAME}|"{SERVER_NAME}")\][^\n]*(?:\n[^\[\n#][^\n]*)*\n?',
    re.MULTILINE,
)


def _check_codex(old: str, new: str) -> None:
    """Make sure that nothing but our own entry changed."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        return

    def others(text: str) -> dict:
        data = tomllib.loads(text)
        servers = data.get("mcp_servers", {})
        servers.pop(SERVER_NAME, None)
        return {**data, "mcp_servers": servers}

    if others(old) != others(new):
        raise ValueError(f"it has an {SERVER_NAME} entry in an unexpected form; remove it first")


def connect_chatgpt() -> list[Path]:
    path = codex_config_path()
    if not path.parent.is_dir():
        raise SetupError(
            "The ChatGPT desktop app's settings folder was not found. Open ChatGPT (or Codex) once, "
            "then try again."
        )
    raw = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    command, args = server_command()
    # JSON strings are valid TOML strings, including escaped Windows backslashes
    block = (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {json.dumps(command, ensure_ascii=False)}\n"
        f"args = {json.dumps(args)}\n"
        "startup_timeout_sec = 60\n"
        "tool_timeout_sec = 120\n"
    )
    rest = _CODEX_BLOCK.sub("", raw).rstrip()
    text = f"{rest}\n\n{block}" if rest else block
    try:
        _check_codex(raw, text)
    except (ValueError, AttributeError) as exc:
        raise SetupError(f"{path} could not be updated, so it was left unchanged: {exc}") from exc
    _replace(path, text)
    return [path]


# What `--connect` accepts: the app's name and how to connect it
APPS = {
    "claude": ("Claude", connect_claude),
    "chatgpt": ("ChatGPT", connect_chatgpt),
    "antigravity": ("Antigravity", connect_antigravity),
}
