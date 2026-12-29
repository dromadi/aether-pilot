"""CLI and desktop entry point for Aether Pilot v2.0."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import multiprocessing
import os
import sys
from pathlib import Path

from aether_pilot import __app_name__, __version__
from aether_pilot.agent import AetherAgent, AgentEvent
from aether_pilot.audit_log import AuditLogger
from aether_pilot.browser_bridge import BrowserCDPBridge
from aether_pilot.config import (
    DEFAULT_MODELS,
    ActionSpeed,
    AetherConfig,
    ProviderName,
    STTBackend,
    TargetMode,
    TTSBackend,
)
from aether_pilot.doctor import format_doctor_report, run_doctor_checks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aether-pilot",
        description=f"{__app_name__} v{__version__} — Real-time voice, vision, Native Accessibility & Browser CDP agent.",
    )
    parser.add_argument("--version", action="version", version=f"{__app_name__} {__version__}")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run system & security self-audit and exit.",
    )
    parser.add_argument(
        "--onboarding",
        action="store_true",
        help="Open the 1-Click First-Run Setup Wizard on launch.",
    )
    parser.add_argument(
        "--audit-log",
        type=int,
        nargs="?",
        const=20,
        metavar="N",
        help="Print the last N security audit trail entries (default 20) and exit.",
    )
    parser.add_argument(
        "--launch-browser",
        nargs="?",
        const="https://www.google.com",
        metavar="URL",
        help="Launch or connect a CDP-enabled Chrome/Edge/Brave window before running.",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        help="Override Browser CDP remote debugging port (default 9222).",
    )
    parser.add_argument(
        "--no-ax",
        action="store_true",
        help="Disable Native OS / Android UI Accessibility Tree grounding.",
    )
    parser.add_argument(
        "--no-cdp",
        action="store_true",
        help="Disable Chromium Browser CDP Bridge.",
    )
    parser.add_argument(
        "--cli",
        metavar="GOAL",
        help="Run a single goal in headless terminal mode (without launching the PySide6 HUD).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use full-duplex Gemini Live WebSocket streaming mode.",
    )
    parser.add_argument(
        "--provider",
        choices=[p.value for p in ProviderName],
        help="Override AI provider (gemini, openai, anthropic, openrouter, ollama).",
    )
    parser.add_argument("--model", help="Override model ID.")
    parser.add_argument(
        "--speed",
        choices=[s.value for s in ActionSpeed],
        help="Override action speed (deliberate, balanced, fast).",
    )
    parser.add_argument(
        "--android",
        action="store_true",
        help="Control a connected Android phone via ADB instead of the local desktop.",
    )
    parser.add_argument(
        "--android-serial",
        default="",
        help="Optional ADB device serial when using --android.",
    )
    parser.add_argument(
        "--click-approval",
        action="store_true",
        help="Enable Strict Click Approval Mode (confirm every click before execution).",
    )
    parser.add_argument(
        "--stt",
        choices=[s.value for s in STTBackend],
        help="Override voice STT backend (auto, local_whisper, gemini, openai).",
    )
    parser.add_argument(
        "--tts",
        choices=[t.value for t in TTSBackend],
        help="Override Jarvis voice TTS output (off, system, openai).",
    )
    parser.add_argument(
        "--mcp",
        action="store_true",
        help="Serve this computer to an MCP client such as Claude Desktop or ChatGPT (started by the client).",
    )
    parser.add_argument(
        "--connect",
        choices=["claude", "chatgpt"],
        help="Add Aether Pilot to Claude Desktop or the ChatGPT desktop app and exit.",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="Disable local Screen OCR grounding.",
    )
    return parser


async def _prompt_cli_confirm(reason: str) -> bool:
    if not sys.stdin or not sys.stdin.isatty():
        print(f"\n[Non-interactive stdin] Auto-denying action: {reason}", flush=True)
        return False
    try:
        ans = await asyncio.to_thread(
            input,
            f"\n[Confirmation Required] {reason}\nAllow this action? [y/N]: ",
        )
        return ans.strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


async def _run_cli(
    goal: str,
    config: AetherConfig,
    live_mode: bool = False,
    launch_browser_url: str | None = None,
) -> int:
    def on_event(event: AgentEvent) -> None:
        lat = event.metadata.get("latency_ms")
        lat_tag = f" {lat}ms" if lat else ""
        step = f"[step {event.step}{lat_tag}] " if event.step else ""
        print(f"{step}[{event.kind.value}] {event.message}", flush=True)

    async def on_confirm(action, reason: str) -> bool:  # noqa: ARG001
        return await _prompt_cli_confirm(reason)

    agent = AetherAgent(config=config, on_event=on_event, on_confirm=on_confirm)
    try:
        if launch_browser_url:
            await agent.browser_bridge.launch_browser(start_url=launch_browser_url)
            print(f"[browser] Connected CDP Browser on port {config.cdp_port}", flush=True)
        if live_mode:
            summary = await agent.run_live(goal)
        else:
            summary = await agent.run(goal)
        print(f"\nResult: {summary}")
        return 0
    finally:
        await agent.close()


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    # An MCP client starts us in the folder the user opened there, which may be someone else's.
    # Windows also looks for programs (adb, npx, ...) in the current folder first.
    with contextlib.suppress(OSError):
        os.chdir(Path.home())
    mcp_streams = None
    if args.mcp:
        from aether_pilot.mcp_server import take_stdio

        mcp_streams = take_stdio()  # before anything can print into the protocol
    config = AetherConfig.load()

    if args.provider:
        config.provider = ProviderName(args.provider)
        if not args.model:
            config.model = DEFAULT_MODELS[config.provider]
    if args.model:
        config.model = args.model
    if args.speed:
        config.action_speed = ActionSpeed(args.speed)
    if args.android:
        config.target_mode = TargetMode.ANDROID
        if args.android_serial:
            config.android_serial = args.android_serial
    if args.click_approval:
        config.click_approval_mode = True
    if args.stt:
        config.stt_backend = STTBackend(args.stt)
    if args.tts:
        config.tts_backend = TTSBackend(args.tts)
    if args.no_ocr:
        config.enable_ocr_context = False
    if args.no_ax:
        config.enable_accessibility_tree = False
    if args.no_cdp:
        config.enable_browser_bridge = False
    if args.cdp_port:
        config.cdp_port = args.cdp_port

    if args.doctor:
        print(format_doctor_report(run_doctor_checks(config)))
        return 0

    if args.connect:
        from aether_pilot.mcp_setup import SetupError, connect_chatgpt, connect_claude

        try:
            paths = connect_claude() if args.connect == "claude" else connect_chatgpt()
        except (SetupError, OSError) as exc:
            print(exc)
            return 1
        print("Updated:", *paths, sep="\n  ")
        print("Quit the app completely and open it again to finish.")
        return 0

    if args.audit_log is not None:
        logger = AuditLogger(secrets=config.all_secrets())
        entries = logger.read_recent(limit=args.audit_log)
        if not entries:
            print("No audit log entries recorded yet.")
        else:
            for item in entries:
                print(json.dumps(item, ensure_ascii=False))
        return 0

    if args.launch_browser and not args.cli:
        bridge = BrowserCDPBridge(host=config.cdp_host, port=config.cdp_port)
        asyncio.run(bridge.launch_browser(start_url=args.launch_browser))
        print(f"Connected CDP Browser on {config.cdp_host}:{config.cdp_port}")

    if args.cli:
        return asyncio.run(
            _run_cli(
                args.cli,
                config,
                live_mode=args.live,
                launch_browser_url=args.launch_browser,
            )
        )

    mcp_server = None
    if mcp_streams is not None:
        from aether_pilot.mcp_server import McpServer

        mcp_server = McpServer(*mcp_streams, config.allow_shell_tool, tuple(config.all_secrets()))
        mcp_server.start()  # answer the client while the window still loads

    from aether_pilot.ui.app import AetherDesktopApp

    app = AetherDesktopApp(
        config=config,
        mcp_server=mcp_server,
        live_mode=args.live,
        force_onboarding=args.onboarding,
    )
    return app.run()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
