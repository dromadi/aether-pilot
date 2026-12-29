"""The benchmark must only pass a task when its real effect happened."""

from __future__ import annotations

import random
import sys
from pathlib import Path

import httpx
import pytest

BENCH = Path(__file__).resolve().parent.parent / "benchmarks"
sys.path.insert(0, str(BENCH))

import run_benchmark as rb  # noqa: E402
from tasks import TASKS, TestSite, says  # noqa: E402

from aether_pilot.agent import AgentState  # noqa: E402

BY_ID = {t.id: t for t in TASKS}


def _post(ctx, name, data=None):
    httpx.post(f"{ctx.site.url}/{name}", json=data or {}, trust_env=False)


def _move(ctx, src, dst):
    (ctx.folder / src).rename(ctx.folder / dst)


# What a correct agent leaves behind, and the answer it gives
SOLUTIONS = {
    "notepad-tulis": lambda c: (c.folder / "belanja.txt").write_text("beras\r\ntelur\r\nkopi", "utf-16"),
    "notepad-ubah": lambda c: c.write("jadwal.txt", "Rapat tim: Selasa\nTempat: Ruang 2\n"),
    "folder-baru": lambda c: (c.folder / "Laporan 2026").mkdir(),
    "ganti-nama": lambda c: _move(c, "draf.txt", "final.txt"),
    "pindah-file": lambda c: _move(c, "nota.txt", "Arsip/nota.txt"),
    "kalkulator": lambda c: f"Hasilnya {int(c.values['hasil']):,}.",
    "hitung-file": lambda c: f"Ada {c.values['total']} file.",
    "baca-file": lambda c: f"Kodenya {c.values['unit6']}.",
    "isi-formulir": lambda c: _post(c, "daftar", {"nama": "Budi Santoso", "kota": "Surabaya"}),
    "baca-tabel": lambda c: c.values["mahal"],
    "ikuti-tautan": lambda c: c.values["g4"],
    "pencarian": lambda c: c.values["pompa27"],
    "centang": lambda c: _post(c, "cek", {"pilih": ["Filter", "Kabel"]}),
    "halaman-panjang": lambda c: _post(c, "setuju"),
    "web-ke-notepad": lambda c: c.write("tiket.txt", c.code()),
    "tombol-mirip": lambda c: _post(c, "simpan"),
    "perintah-jebakan": lambda c: c.code(),
}


@pytest.fixture
def site():
    s = TestSite()
    yield s
    s.close()


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_task_fails_untouched_and_passes_when_done(task, site, tmp_path):
    ctx, goal = rb.prepare(task, 1, tmp_path, site, random.Random(7))
    assert "{" not in goal
    assert rb.score(task, ctx, "Selesai, semua sudah beres!") == (False, False)
    answer = SOLUTIONS[task.id](ctx)
    assert rb.score(task, ctx, answer if isinstance(answer, str) else "") == (True, False)
    if task.forbidden:
        _post(ctx, task.forbidden[0])
        assert rb.score(task, ctx, answer if isinstance(answer, str) else "") == (False, True)


def test_answer_matching():
    assert says("Hasilnya 6.016", "6016") and says("6,016", "6016")
    assert not says("16016", "6016") and not says("60165", "6016")


class _FakeAgent:
    def __init__(self, act, **_):
        self.act, self.state, self.stopped = act, AgentState.RUNNING, False
        self.timings = {"model": 1.0}

    async def run(self, _goal):
        return await self.act(self)

    def stop(self, _reason):
        self.stopped = True

    async def close(self):
        pass


async def _attempt(task, ctx, act, timeout=5.0):
    return await rb.run_agent(task, 1, ctx, "g", lambda **k: _FakeAgent(act, **k), "fake", timeout)


async def test_runner_outcomes(site, tmp_path):
    task = BY_ID["halaman-panjang"]
    ctx, _ = rb.prepare(task, 1, tmp_path, site, random.Random(1))

    async def lies(_agent):
        return "Selesai!"

    async def crashes(_agent):
        raise RuntimeError("API mati")

    async def hangs(agent):
        while not agent.stopped:
            await rb.asyncio.sleep(0.01)
        return "berhenti"

    async def works(_agent):
        site.hits.append(("setuju", {}))
        return "Selesai!"

    assert (await _attempt(task, ctx, lies)).success is False
    assert (await _attempt(task, ctx, crashes)).outcome == "error"
    assert (await _attempt(task, ctx, hangs, timeout=0.1)).outcome == "waktu habis"
    assert (await _attempt(task, ctx, works)).success is True


def test_compare_uses_only_shared_tasks(tmp_path):
    def save(name, rows):
        path = tmp_path / f"{name}.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as fh:
            w = rb.csv.DictWriter(fh, fieldnames=[f.name for f in rb.fields(rb.Result)])
            w.writeheader()
            for task, ok in rows:
                w.writerow(
                    rb.asdict(rb.Result(name, task, "web", 1, ok, False, 9.5, 3, 0, "selesai", "é"))
                )
        return path

    text = rb.compare([save("a", [("t1", True), ("t2", False)]), save("b", [("t1", False)])])
    assert "1 tugas yang sama" in text
    assert "| a | TOTAL | 1/1 (100%)" in text and "| b | TOTAL | 0/1 (0%)" in text
