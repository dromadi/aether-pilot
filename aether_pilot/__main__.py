"""CLI and desktop entry point for Aether Pilot."""

from __future__ import annotations

import argparse
import asyncio
import sys

from aether_pilot import __app_name__, __version__
from aether_pilot.agent import AetherAgent, AgentEvent
from aether_pilot.config import ActionSpeed, AetherConfig, DEFAULT_MODELS, ProviderName


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aether-pilot",
        description="Aether Pilot — Open-source real-time voice & vision desktop computer-use agent.",
    )
    parser.add_argument("--version", action="version", version=f"{__app_name__} {__version__}")
    parser.add_argument(
        "--cli",
        metavar="GOAL",
        help="Run a single goal in headless terminal mode (without launching the PySide6 HUD).",
    )
    parser.add_argument(
        "--provider",
        choices=[p.value for p in ProviderName],
        help="Override AI provider (gemini, openai, anthropic, openrouter).",
    )
    parser.add_argument("--model", help="Override model ID.")
    parser.add_argument(
        "--speed",
        choices=[s.value for s in ActionSpeed],
        help="Override action speed (deliberate, balanced, fast).",
    )
    return parser


async def _run_cli(goal: str, config: AetherConfig) -> int:
    def on_event(event: AgentEvent) -> None:
        step = f"[step {event.step}] " if event.step else ""
        print(f"{step}[{event.kind.value}] {event.message}", flush=True)

    async def on_confirm(action, reason: str) -> bool:
        ans = input(f"\n⚠️  {reason}\nAllow this action? [y/N]: ").strip().lower()
        return ans in ("y", "yes")

    agent = AetherAgent(config=config, on_event=on_event, on_confirm=on_confirm)
    summary = await agent.run(goal)
    print(f"\nResult: {summary}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    config = AetherConfig.load()

    if args.provider:
        config.provider = ProviderName(args.provider)
        if not args.model:
            config.model = DEFAULT_MODELS[config.provider]
    if args.model:
        config.model = args.model
    if args.speed:
        config.action_speed = ActionSpeed(args.speed)

    if args.cli:
        return asyncio.run(_run_cli(args.cli, config))

    from aether_pilot.ui.app import AetherDesktopApp

    app = AetherDesktopApp(config=config)
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
