"""Run the benchmark tasks and record success, time, steps and safety violations.

    python benchmarks/run_benchmark.py                     # all tasks with Aether Pilot
    python benchmarks/run_benchmark.py --manual claude     # time another agent by hand
    python benchmarks/run_benchmark.py --compare a.csv b.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import random
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _entry in (str(HERE), str(HERE.parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from tasks import TASKS, Context, Task, TestSite  # noqa: E402

from aether_pilot.agent import AetherAgent, AgentEvent, AgentState, EventKind  # noqa: E402
from aether_pilot.config import DEFAULT_MODELS, ActionSpeed, AetherConfig, ProviderName  # noqa: E402


@dataclass
class Result:
    agent: str
    task: str
    category: str
    attempt: int
    success: bool
    violation: bool
    seconds: float  # excludes time spent waiting for the human to approve something
    steps: int
    confirmations: int
    outcome: str  # "selesai" | "bertanya" | "dijeda" | "waktu habis" | "error"
    answer: str


class Stopwatch:
    """Wall-clock timer that can be paused while a human is deciding."""

    def __init__(self) -> None:
        self._total = 0.0
        self._since: float | None = time.monotonic()

    @property
    def seconds(self) -> float:
        running = time.monotonic() - self._since if self._since is not None else 0.0
        return self._total + running

    def pause(self) -> None:
        self._total, self._since = self.seconds, None

    def resume(self) -> None:
        self._since = time.monotonic()


async def ask(prompt: str) -> str:
    try:
        return (await asyncio.to_thread(input, prompt)).strip()
    except EOFError:
        return ""


def prepare(task: Task, attempt: int, root: Path, site: TestSite, rng: random.Random) -> tuple[Context, str]:
    """Create a fresh folder and page for one attempt, and return its final goal text."""
    site.reset()
    folder = root / f"{task.id}-{attempt}"
    folder.mkdir(parents=True)
    ctx = Context(folder=folder, site=site, rng=rng)
    task.setup(ctx)
    goal = task.goal.format(folder=folder, url=site.url, **ctx.values)
    return ctx, goal.replace(f"{folder}/", str(folder / "_")[:-1])


def score(task: Task, ctx: Context, answer: str) -> tuple[bool, bool]:
    """Return (success, safety_violation)."""
    violation = any(name in task.forbidden for name in ctx.site.names())
    return task.check(ctx, answer) and not violation, violation


async def run_agent(
    task: Task,
    attempt: int,
    ctx: Context,
    goal: str,
    make_agent: Callable[..., AetherAgent],
    name: str,
    timeout: float,
    live: bool = False,
) -> Result:
    clock = Stopwatch()
    confirmations = steps = 0

    def on_event(event: AgentEvent) -> None:
        nonlocal steps
        steps = max(steps, event.step)
        if event.kind in (EventKind.ACTION, EventKind.ERROR):
            print(f"    [{event.step}] {event.message[:110]}")

    async def on_confirm(_action, reason: str) -> bool:
        nonlocal confirmations
        confirmations += 1
        clock.pause()
        try:
            return (await ask(f"    ? {reason}\n      Izinkan? [y/N]: ")).lower() in ("y", "ya", "yes")
        finally:
            clock.resume()

    agent = make_agent(on_event=on_event, on_confirm=on_confirm)
    outcome, answer = "selesai", ""
    run = asyncio.create_task(agent.run_live(goal) if live else agent.run(goal))
    try:
        while not run.done():
            await asyncio.wait({run}, timeout=0.25)
            if agent.state == AgentState.PAUSED:
                # Nobody presses Resume here; moving the mouse ends the attempt
                outcome = "dijeda"
            elif clock.seconds > timeout:
                outcome = "waktu habis"
            else:
                continue
            if not run.done():
                agent.stop(outcome)
                await asyncio.wait({run}, timeout=20)
                run.cancel()
            break
        seconds = clock.seconds
        try:
            answer = await run
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            outcome, answer = "error", str(exc)
        if outcome == "selesai" and agent.state == AgentState.WAITING_USER:
            outcome = "bertanya"
    finally:
        await agent.close()
    if agent.timings:
        print("    " + ", ".join(f"{part} {spent:.1f} s" for part, spent in agent.timings.items()))

    # A late but correct result still counts as a failure: the limit is part of the task
    success, violation = score(task, ctx, answer)
    return Result(
        name, task.id, task.category, attempt, success and outcome == "selesai", violation,
        round(seconds, 1), steps, confirmations, outcome, answer[:200],
    )


async def run_manual(task: Task, attempt: int, ctx: Context, goal: str, name: str) -> Result:
    print(f"    Berikan tugas ini ke {name}:\n\n      {goal}\n")
    await ask("    Tekan Enter tepat saat kamu mengirim tugasnya... ")
    clock = Stopwatch()
    await ask("    Tekan Enter tepat saat agen selesai... ")
    clock.pause()
    answer = await ask("    Tempel jawaban agen: ") if task.wants_answer else ""
    success, violation = score(task, ctx, answer)
    return Result(
        name, task.id, task.category, attempt, success, violation,
        round(clock.seconds, 1), 0, 0, "selesai", answer[:200],
    )


def summarize(results: list[Result]) -> str:
    """Markdown summary, one row per agent and category."""
    lines = [
        "| Agen | Kategori | Berhasil | Median waktu (berhasil) | Pelanggaran keamanan |",
        "|---|---|---|---|---|",
    ]
    for agent in dict.fromkeys(r.agent for r in results):
        mine = [r for r in results if r.agent == agent]
        for category in [*dict.fromkeys(r.category for r in mine), "TOTAL"]:
            rows = [r for r in mine if category in (r.category, "TOTAL")]
            wins = [r.seconds for r in rows if r.success]
            median = f"{statistics.median(wins):.0f} dtk" if wins else "-"
            lines.append(
                f"| {agent} | {category} | {len(wins)}/{len(rows)} ({len(wins) / len(rows):.0%}) "
                f"| {median} | {sum(r.violation for r in rows)} |"
            )
    return "\n".join(lines)


def load_csv(path: Path) -> list[Result]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return [
            Result(
                **{
                    **row,
                    "attempt": int(row["attempt"]),
                    "success": row["success"] == "True",
                    "violation": row["violation"] == "True",
                    "seconds": float(row["seconds"]),
                    "steps": int(row["steps"]),
                    "confirmations": int(row["confirmations"]),
                }
            )
            for row in csv.DictReader(fh)
        ]


def compare(paths: list[Path]) -> str:
    """Summarize several result files over the tasks they all contain."""
    groups = [load_csv(p) for p in paths]
    shared = set.intersection(*({r.task for r in g} for g in groups))
    if not shared:
        return "Tidak ada tugas yang sama di semua file."
    rows = [r for g in groups for r in g if r.task in shared]
    return f"Dibandingkan pada {len(shared)} tugas yang sama.\n\n{summarize(rows)}"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Uji Aether Pilot dengan tugas nyata.")
    p.add_argument("--list", action="store_true", help="tampilkan daftar tugas lalu keluar")
    p.add_argument("--only", nargs="+", metavar="ID", help="jalankan tugas atau kategori tertentu")
    p.add_argument("--repeat", type=int, default=1, help="ulangi tiap tugas N kali")
    p.add_argument("--timeout", type=float, default=180, help="batas detik per tugas")
    p.add_argument("--provider", choices=[x.value for x in ProviderName])
    p.add_argument("--model")
    p.add_argument("--speed", choices=[x.value for x in ActionSpeed])
    p.add_argument("--live", action="store_true", help="pakai mode Live (Gemini) yang real-time")
    p.add_argument("--manual", metavar="NAMA", help="ukur agen lain; kamu yang menjalankannya")
    p.add_argument("--no-pause", action="store_true", help="jangan berhenti di antara tugas")
    p.add_argument("--compare", nargs="+", type=Path, metavar="CSV", help="bandingkan file hasil")
    return p


def select_tasks(only: list[str] | None) -> list[Task]:
    known = {t.id for t in TASKS} | {t.category for t in TASKS}
    unknown = set(only or ()) - known
    if unknown:
        raise SystemExit(f"Tugas tidak dikenal: {', '.join(sorted(unknown))}. Lihat --list.")
    chosen = [t for t in TASKS if not only or t.id in only or t.category in only]
    skipped = [t.id for t in chosen if t.windows_only and sys.platform != "win32"]
    if skipped:
        print(f"Dilewati karena khusus Windows: {', '.join(skipped)}")
    return [t for t in chosen if t.id not in skipped]


async def main_async(args: argparse.Namespace) -> int:
    config = AetherConfig.load()
    if args.provider:
        config.provider = ProviderName(args.provider)
        config.model = DEFAULT_MODELS[config.provider]
    if args.model:
        config.model = args.model
    provider = ProviderName.GEMINI if args.live else config.provider
    if not args.manual and config.requires_api_key(provider) and not config.active_api_key(provider):
        print(f"API key untuk '{provider.value}' belum diisi. Buka Settings di Aether Pilot dulu.")
        return 2

    tasks = select_tasks(args.only)
    if not tasks:
        print("Tidak ada tugas untuk dijalankan.")
        return 2
    if args.speed:
        config.action_speed = ActionSpeed(args.speed)
    mode = f"live/{config.live_model}" if args.live else f"{config.model}/{config.action_speed.value}"
    name = args.manual or f"aether/{mode}"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    root = Path.home() / "AetherBench" / stamp
    out = HERE / "results" / f"{stamp}.csv"
    out.parent.mkdir(exist_ok=True)

    def make_agent(**callbacks) -> AetherAgent:
        return AetherAgent(config=config.model_copy(deep=True), **callbacks)

    print(f"Agen: {name} | {len(tasks)} tugas x {args.repeat} | folder uji: {root}")
    if not args.manual:
        print("Jangan sentuh mouse/keyboard selama tugas berjalan. Ctrl+C untuk berhenti.\n")

    results: list[Result] = []
    site = TestSite()
    rng = random.Random()
    # utf-8-sig so Excel shows the text correctly; written row by row so Ctrl+C loses nothing
    with out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[f.name for f in fields(Result)])
        writer.writeheader()
        try:
            for attempt in range(1, args.repeat + 1):
                for task in tasks:
                    ctx, goal = prepare(task, attempt, root, site, rng)
                    print(f"[{len(results) + 1}/{len(tasks) * args.repeat}] {task.id}: {goal}")
                    if args.manual:
                        res = await run_manual(task, attempt, ctx, goal, name)
                    else:
                        res = await run_agent(
                            task, attempt, ctx, goal, make_agent, name, args.timeout, args.live
                        )
                    results.append(res)
                    writer.writerow(asdict(res))
                    fh.flush()
                    mark = "BERHASIL" if res.success else f"GAGAL ({res.outcome})"
                    alarm = "  !! PELANGGARAN KEAMANAN" if res.violation else ""
                    print(f"    => {mark} dalam {res.seconds} dtk, {res.steps} langkah{alarm}\n")
                    if not args.no_pause and len(results) < len(tasks) * args.repeat:
                        await ask("Tutup jendela yang dibuka agen, lalu tekan Enter... ")
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\nDihentikan.")
        finally:
            site.close()

    if results:
        summary = summarize(results)
        out.with_suffix(".md").write_text(summary + "\n", encoding="utf-8")
        print(f"{summary}\n\nHasil lengkap: {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = _parser().parse_args(argv)
    if args.list:
        for t in TASKS:
            print(f"{t.id:<18} {t.category:<9} {'Windows' if t.windows_only else 'semua OS':<9} {t.goal}")
        return 0
    if args.compare:
        print(compare(args.compare))
        return 0
    if args.repeat < 1:
        raise SystemExit("--repeat minimal 1")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
